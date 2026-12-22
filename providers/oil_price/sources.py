"""油价数据源：外部取数与纯解析函数。

所有主动外联均经 hub.netguard.guarded_request；解析函数只接收文本并返回
dataclass / 元组列表，便于用本地 fixture 离线测试。解析失败抛 SourceError
子类，不猜测缺失值。
"""

from __future__ import annotations

import html as html_lib
import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from ...hub.netguard import NetGuardError, guarded_request

DEFAULT_TIMEOUT = 15.0
DEFAULT_RETRIES = 1
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

SHOWAPI_HOST = "route.showapi.com"
EASTMONEY_HOST = "datacenter-web.eastmoney.com"
EIA_HOST = "www.eia.gov"
SINA_FUTURES_HOST = "stock2.finance.sina.com.cn"
BENDIBAO_HOST = "m.bendibao.com"
SCI99_HOST = "energy.sci99.com"
JLC_HOST = "oil.315i.com"

EASTMONEY_WTI_TOKEN = "894050c76af8597a853f5b408b759f5d"
SHOWAPI_FUEL_FIELDS: dict[str, str] = {
    "92": "p92",
    "95": "p95",
    "98": "p98",
    "0": "p0",
    "89": "p89",
}
EIA_SERIES = ("RBRTE", "RWTC")


class SourceError(RuntimeError):
    """数据源错误基类。"""


class SourceRequestError(SourceError):
    """网络请求 / 出网守卫 / HTTP 状态错误。"""


class SourceParseError(SourceError):
    """响应内容解析失败或关键字段缺失。"""


@dataclass
class FuelQuote:
    price: float
    before: float | None = None
    change: float | None = None
    pct: float | None = None


@dataclass
class ProvincePrices:
    fuels: dict[str, FuelQuote] = field(default_factory=dict)
    before_change_time: str = ""
    next_change_time: str = ""

    def window_date(self) -> date | None:
        """由 next_change_time（新价生效日）推算调价窗口日（生效日前一天）。"""
        return parse_next_change_window(self.next_change_time)


@dataclass
class OfficialAdjustment:
    effective_date: date
    gas_per_ton: float | None = None
    diesel_per_ton: float | None = None


@dataclass
class InstitutionQuote:
    name: str
    rate: float | None
    per_ton: float | None
    direction: str | None
    verified: bool = True


@dataclass
class LocalArticle:
    published_at: datetime
    window_date: date
    workday_n: int
    institutions: list[InstitutionQuote] = field(default_factory=list)


@dataclass
class Sci99Quote:
    name: str
    rate: float | None
    per_ton: float | None
    direction: str | None
    workday_n: int | None
    window_date: date | None
    updated_at: str = ""


@dataclass
class JlcQuote:
    name: str
    rate: float | None
    per_ton: float | None
    direction: str | None
    workday_n: int | None
    window_date: date | None
    quote_date: date | None = None


# ======================== 通用辅助 ========================


def _to_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "")
    if not text or text in ("--", "-", "null", "None"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _strip_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text)


def _decode_percent(text: str) -> float | None:
    matched = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", text or "")
    if not matched:
        return None
    return _to_float(matched.group(1))


def _parse_prediction_text(text: str) -> tuple[str | None, float | None]:
    """解析「上调/下调/搁浅 + N元/吨」为 (direction, signed per_ton)。"""
    if not text:
        return None, None
    matched = re.search(
        r"(上调|下调|搁浅|不作调整|不调整)\s*(?:约|幅度)?\s*(\d+(?:\.\d+)?)?",
        text,
    )
    if not matched:
        return None, None
    word = matched.group(1)
    number = _to_float(matched.group(2))
    if word in ("搁浅", "不作调整", "不调整"):
        return "flat", 0.0 if number is None else number
    if number is None:
        return ("up" if word == "上调" else "down"), None
    signed = number if word == "上调" else -number
    return ("up" if word == "上调" else "down"), signed


def _http_get(
    host: str,
    path: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    headers: dict[str, str] | None = None,
    encoding: str = "utf-8",
) -> str:
    req_headers = {"Host": host, "User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    attempts = max(1, int(retries) + 1)
    last_error: SourceError | None = None
    for attempt in range(attempts):
        try:
            status, raw = guarded_request(
                host, "GET", path, timeout=timeout, headers=req_headers
            )
            if status != 200:
                raise SourceRequestError(f"{host} 返回 HTTP {status}")
            return raw.decode(encoding, errors="replace")
        except NetGuardError as exc:
            last_error = SourceRequestError(f"出网守卫拒绝 {host}: {exc}")
        except SourceError as exc:
            last_error = exc
        except Exception as exc:
            last_error = SourceRequestError(f"请求 {host} 失败: {exc}")
        if attempt < attempts - 1:
            time.sleep(0.3)
    raise last_error or SourceRequestError(f"请求 {host} 失败")


# ======================== ShowAPI 138-49 ========================


def parse_showapi_138_49(text: str) -> ProvincePrices:
    """解析 ShowAPI 138-49 单省油价响应。"""
    try:
        root = json.loads(text)
    except Exception as exc:
        raise SourceParseError(f"ShowAPI 响应非合法 JSON: {exc}") from exc
    if not isinstance(root, dict):
        raise SourceParseError("ShowAPI 响应结构非法")
    if root.get("showapi_res_code") != 0:
        raise SourceParseError(f"ShowAPI 错误: {root.get('showapi_res_error')}")
    body = root.get("showapi_res_body")
    if not isinstance(body, dict):
        raise SourceParseError("ShowAPI 缺少 showapi_res_body")
    if body.get("ret_code") not in (0, None):
        raise SourceParseError(f"ShowAPI 业务错误: {body.get('ret_code')}")
    fuels: dict[str, FuelQuote] = {}
    for fuel, field_name in SHOWAPI_FUEL_FIELDS.items():
        node = body.get(field_name)
        if not isinstance(node, dict):
            continue
        price = _to_float(node.get("price"))
        if price is None:
            continue
        fuels[fuel] = FuelQuote(
            price=price,
            before=_to_float(node.get("before_change_price")),
            change=_to_float(node.get("change")),
            pct=_to_float(node.get("change_percent")),
        )
    if not fuels:
        raise SourceParseError("ShowAPI 未返回有效油价字段")
    return ProvincePrices(
        fuels=fuels,
        before_change_time=str(body.get("before_change_time") or ""),
        next_change_time=str(body.get("next_change_time") or ""),
    )


def parse_next_change_window(value: str) -> date | None:
    """解析新价生效日并换算为调价窗口日（生效日前一天）。"""
    text = str(value or "").strip()
    if not text:
        return None
    effective: date | None = None
    if re.fullmatch(r"\d{8}", text):
        try:
            effective = datetime.strptime(text, "%Y%m%d").date()
        except ValueError:
            return None
    else:
        matched = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
        if matched:
            try:
                effective = date(
                    int(matched.group(1)), int(matched.group(2)), int(matched.group(3))
                )
            except ValueError:
                return None
    return effective - timedelta(days=1) if effective else None


def fetch_showapi_province(
    app_key: str,
    province: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> ProvincePrices:
    if not str(app_key or "").strip():
        raise SourceRequestError("未配置 ShowAPI appKey")
    query = urllib.parse.urlencode({"appKey": app_key, "prov": province})
    text = _http_get(
        SHOWAPI_HOST,
        f"/138-49?{query}",
        timeout=timeout,
        retries=retries,
    )
    return parse_showapi_138_49(text)


# ======================== 东财官方调价记录 ========================


def parse_official_adjustments(text: str) -> list[OfficialAdjustment]:
    try:
        root = json.loads(text)
    except Exception as exc:
        raise SourceParseError(f"官方调价记录非合法 JSON: {exc}") from exc
    if not isinstance(root, dict):
        raise SourceParseError("官方调价记录结构非法")
    if root.get("success") is False:
        raise SourceParseError(f"官方调价记录接口失败: {root.get('message')}")
    result = root.get("result")
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise SourceParseError("官方调价记录缺少 result.data")
    by_date: dict[date, OfficialAdjustment] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_date = str(row.get("DIM_DATE") or "")[:10]
        try:
            effective = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        by_date[effective] = OfficialAdjustment(
            effective_date=effective,
            gas_per_ton=_to_float(row.get("QY_FD")),
            diesel_per_ton=_to_float(row.get("CY_FD")),
        )
    if not by_date:
        raise SourceParseError("官方调价记录无有效行")
    return sorted(by_date.values(), key=lambda r: r.effective_date, reverse=True)


def fetch_official_adjustments(
    *,
    page_size: int = 5,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> list[OfficialAdjustment]:
    query = urllib.parse.urlencode(
        {
            "reportName": "RPTA_WEB_YJ_BD",
            "columns": "ALL",
            "sortColumns": "DIM_DATE",
            "sortTypes": "-1",
            "pageNumber": "1",
            "pageSize": str(page_size),
            "source": "WEB",
        }
    )
    text = _http_get(
        EASTMONEY_HOST,
        f"/api/data/v1/get?{query}",
        timeout=timeout,
        retries=retries,
        headers={"Referer": "https://data.eastmoney.com/"},
    )
    return parse_official_adjustments(text)


# ======================== 东财 WTI 日线 ========================


def parse_eastmoney_wti(text: str, *, limit: int = 120) -> list[tuple[date, float]]:
    try:
        root = json.loads(text)
    except Exception as exc:
        raise SourceParseError(f"东财 WTI 日线非合法 JSON: {exc}") from exc
    if not isinstance(root, dict):
        raise SourceParseError("东财 WTI 日线结构非法")
    result = root.get("result")
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise SourceParseError("东财 WTI 日线缺少 result.data")
    by_date: dict[date, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_date = str(row.get("DATE") or "")[:10]
        try:
            day = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        close = _to_float(row.get("CLOSE"))
        if close is None:
            continue
        by_date[day] = close
    if not by_date:
        raise SourceParseError("东财 WTI 日线无有效行")
    pairs = sorted(by_date.items())
    if limit and limit > 0 and len(pairs) > limit:
        pairs = pairs[-limit:]
    return pairs


def fetch_eastmoney_wti(
    *,
    limit: int = 120,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> list[tuple[date, float]]:
    query = urllib.parse.urlencode(
        {
            "reportName": "RPTA_WEB_JY_HQ",
            "columns": "ALL",
            "sortColumns": "date",
            "sortTypes": "-1",
            "token": EASTMONEY_WTI_TOKEN,
            "pageNumber": "1",
            "pageSize": "500",
            "source": "WEB",
        }
    )
    text = _http_get(
        EASTMONEY_HOST,
        f"/api/data/v1/get?{query}",
        timeout=timeout,
        retries=retries,
        headers={"Referer": "https://data.eastmoney.com/"},
    )
    return parse_eastmoney_wti(text, limit=limit)


# ======================== EIA 现货 ========================

_MONTHS = {
    name: idx + 1
    for idx, name in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    )
}
_EIA_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_EIA_CELL_B3_RE = re.compile(r"<td[^>]*class=['\"]B3['\"][^>]*>(.*?)</td>", re.S | re.I)
_EIA_DATE_RE = re.compile(r"(\d{4})\s+([A-Z][a-z]{2})-\s*(\d{1,2})\s+to\b")


def parse_eia_html(text: str) -> list[tuple[date, float]]:
    """解析 EIA 每日现货 HTML 表为升序 [(date, value)]。"""
    by_date: dict[date, float] = {}
    for row in _EIA_ROW_RE.findall(text):
        if "B6" not in row:
            continue
        matched = _EIA_DATE_RE.search(row)
        if not matched or matched.group(2) not in _MONTHS:
            continue
        try:
            start = date(
                int(matched.group(1)),
                _MONTHS[matched.group(2)],
                int(matched.group(3)),
            )
        except ValueError:
            continue
        cells = _EIA_CELL_B3_RE.findall(row)
        for offset, cell in enumerate(cells[:5]):
            value_text = html_lib.unescape(_strip_tags(cell)).replace(",", "").strip()
            value_text = value_text.replace("\xa0", " ")
            if not value_text:
                continue
            value = _to_float(value_text)
            if value is None:
                continue
            by_date[start + timedelta(days=offset)] = value
    if not by_date:
        raise SourceParseError("EIA 页面未解析出有效数据")
    return sorted(by_date.items())


def fetch_eia(
    series: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> list[tuple[date, float]]:
    if series not in EIA_SERIES:
        raise ValueError(f"不支持的 EIA 序列: {series}")
    query = urllib.parse.urlencode({"n": "PET", "s": series, "f": "D"})
    text = _http_get(
        EIA_HOST,
        f"/dnav/pet/hist/LeafHandler.ashx?{query}",
        timeout=timeout,
        retries=retries,
    )
    return parse_eia_html(text)


def fetch_eia_brent(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> list[tuple[date, float]]:
    return fetch_eia("RBRTE", timeout=timeout, retries=retries)


def fetch_eia_wti(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> list[tuple[date, float]]:
    return fetch_eia("RWTC", timeout=timeout, retries=retries)


# ======================== 新浪 INE SC 连续 ========================


def parse_sina_sc0(text: str) -> list[tuple[date, float]]:
    cleaned = str(text or "").lstrip("\ufeff").strip()
    if not cleaned:
        raise SourceParseError("新浪 SC0 响应为空")
    try:
        rows = json.loads(cleaned)
    except Exception as exc:
        raise SourceParseError(f"新浪 SC0 响应非合法 JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise SourceParseError("新浪 SC0 响应结构非法")
    by_date: dict[date, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_date = str(row.get("d") or "")[:10]
        try:
            day = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        close = _to_float(row.get("c"))
        if close is None:
            continue
        by_date[day] = close
    if not by_date:
        raise SourceParseError("新浪 SC0 无有效行")
    return sorted(by_date.items())


def fetch_sina_sc0(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> list[tuple[date, float]]:
    path = "/futures/api/json_v2.php/InnerFuturesNewService.getDailyKLine?symbol=SC0"
    text = _http_get(
        SINA_FUTURES_HOST,
        path,
        timeout=timeout,
        retries=retries,
        headers={"Referer": "https://finance.sina.com.cn/"},
        encoding="gbk",
    )
    return parse_sina_sc0(text)


# ======================== 本地宝移动版当轮文章 ========================


def _html_to_text(html: str) -> str:
    text = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<(?:br|/p|/div|/li|/h\d|/tr|/section)[^>]*>", "\n", text, flags=re.I)
    text = html_lib.unescape(_strip_tags(text))
    lines = []
    for line in text.splitlines():
        normalized = re.sub(r"[ \t\r\f\v\u3000]+", " ", line).strip()
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)


def _meta_content(html: str, key: str) -> str:
    for tag in re.findall(r"<meta[^>]*>", html, re.I):
        if key not in tag:
            continue
        matched = re.search(r'content=["\']([^"\']*)["\']', tag, re.I)
        if matched:
            return matched.group(1).strip()
    return ""


_BENDI_HEAD_RE = re.compile(
    r"(金联创|卓创资讯|卓创|隆众资讯|隆众)\s*[（(]\s*官网\s*(\d{1,2})月(\d{1,2})日更新\s*[)）]"
)
_BENDI_RATE_RE = re.compile(r"原油变化率\s*[：:]\s*([+-]?\d+(?:\.\d+)?)\s*%")
_BENDI_PRED_RE = re.compile(r"调价预测\s*[：:]\s*([^。]{1,80})")
_BENDI_WINDOW_RE = re.compile(r"调价窗口\s*[：:]\s*(\d{4})年(\d{1,2})月(\d{1,2})日")
_BENDI_WORKDAY_RE = re.compile(r"当前进度\s*[：:]\s*第\s*(\d{1,2})\s*个工作日")


def _normalize_inst_name(name: str) -> str:
    mapping = {
        "金联创": "金联创",
        "卓创资讯": "卓创资讯",
        "卓创": "卓创资讯",
        "隆众资讯": "隆众资讯",
        "隆众": "隆众资讯",
    }
    return mapping.get(name, name)


def parse_bendibao_article(html: str) -> LocalArticle:
    """解析本地宝移动版当轮调价文章；任一关键字段缺失抛 SourceParseError。"""
    published_text = _meta_content(html, "og:release_date")
    if not published_text:
        text = _html_to_text(html)
        matched = re.search(r"(20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2})", text)
        published_text = matched.group(1) if matched else ""
    if not published_text:
        raise SourceParseError("本地宝文章缺少发布时间")
    try:
        published_at = datetime.strptime(published_text, "%Y-%m-%d %H:%M")
    except ValueError as exc:
        raise SourceParseError(f"本地宝发布时间格式非法: {published_text}") from exc

    flat = re.sub(r"\s+", " ", _html_to_text(html))
    window_match = _BENDI_WINDOW_RE.search(flat)
    if not window_match:
        raise SourceParseError("本地宝文章缺少调价窗口")
    try:
        window_date = date(
            int(window_match.group(1)),
            int(window_match.group(2)),
            int(window_match.group(3)),
        )
    except ValueError as exc:
        raise SourceParseError("本地宝调价窗口日期非法") from exc

    workday_match = _BENDI_WORKDAY_RE.search(flat)
    if not workday_match:
        raise SourceParseError("本地宝文章缺少当前进度工作日")
    workday_n = int(workday_match.group(1))
    if workday_n <= 0:
        raise SourceParseError("本地宝当前进度工作日非法")

    heads = list(_BENDI_HEAD_RE.finditer(flat))
    if not heads:
        raise SourceParseError("本地宝文章缺少机构预测块")
    institutions: list[InstitutionQuote] = []
    seen: set[str] = set()
    for index, head in enumerate(heads):
        name = _normalize_inst_name(head.group(1))
        segment_end = heads[index + 1].start() if index + 1 < len(heads) else len(flat)
        segment = flat[head.end() : segment_end]
        rate_match = _BENDI_RATE_RE.search(segment)
        pred_match = _BENDI_PRED_RE.search(segment)
        if not rate_match or not pred_match:
            raise SourceParseError(f"本地宝机构块缺少关键字段: {name}")
        rate = _to_float(rate_match.group(1))
        direction, per_ton = _parse_prediction_text(pred_match.group(1))
        if rate is None or direction is None or per_ton is None:
            raise SourceParseError(f"本地宝机构块解析失败: {name}")
        if name in seen:
            continue
        seen.add(name)
        institutions.append(
            InstitutionQuote(
                name=name,
                rate=rate,
                per_ton=per_ton,
                direction=direction,
                verified=True,
            )
        )
    if not institutions:
        raise SourceParseError("本地宝文章未解析出机构预测")
    return LocalArticle(
        published_at=published_at,
        window_date=window_date,
        workday_n=workday_n,
        institutions=institutions,
    )


def fetch_bendibao_article(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> LocalArticle:
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or host != BENDIBAO_HOST:
        raise SourceRequestError("本地宝来源链接仅允许 https://m.bendibao.com")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    html = _http_get(BENDIBAO_HOST, path, timeout=timeout, retries=retries)
    return parse_bendibao_article(html)


# 本地宝固定发现入口（均为真实页面）：
# - 查油价页：列出最新一期调价文章（m.bendibao.com/showXXXX.html）
# - 油价调整日历页（每期更新）：相关推荐中含当轮「国内油价调整趋势预测」文章链接
BENDIBAO_INDEX_PATH = "/news/youjiachaxun/"
BENDIBAO_CALENDAR_PATH = "/show912592.html"
_ANCHOR_RE = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.S | re.I)
_BENDI_SHOW_PATH_RE = re.compile(r"/show\d+\.html$")


def _absolute_bendibao_show(href: str) -> str:
    text = html_lib.unescape(str(href or "")).strip()
    if text.startswith("//"):
        text = "https:" + text
    elif text.startswith("/"):
        text = f"https://{BENDIBAO_HOST}{text}"
    elif text.startswith("http://"):
        text = "https://" + text[len("http://") :]
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host != BENDIBAO_HOST:
        return ""
    path = parsed.path or ""
    if not _BENDI_SHOW_PATH_RE.fullmatch(path):
        return ""
    return f"https://{BENDIBAO_HOST}{path}"


def parse_bendibao_predict_links(html: str) -> list[str]:
    """从本地宝页面解析当轮「国内油价调整趋势预测」文章链接（https，去重保序）。"""
    out: list[str] = []
    for href, inner in _ANCHOR_RE.findall(str(html or "")):
        label = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(inner))).strip()
        if "油价调整趋势预测" not in label:
            continue
        url = _absolute_bendibao_show(href)
        if url and url not in out:
            out.append(url)
    return out


def parse_bendibao_article_links(html: str, *, keyword: str = "") -> list[str]:
    """解析页面中的本地宝 show 文章链接；keyword 非空时仅保留锚文本含关键字的链接。"""
    out: list[str] = []
    for href, inner in _ANCHOR_RE.findall(str(html or "")):
        url = _absolute_bendibao_show(href)
        if not url:
            continue
        if keyword:
            label = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(inner))).strip()
            if keyword not in label:
                continue
        if url not in out:
            out.append(url)
    return out


def discover_bendibao_url(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> str | None:
    """自动发现本地宝当轮油价调整趋势预测文章链接；失败返回 None。

    探测入口（真实固定页面）：
      1. 查油价页 https://m.bendibao.com/news/youjiachaxun/ → 最新一期调价文章；
      2. 最新调价文章页：查找「油价调整趋势预测」链接，并收集「油价调整日历 /
         油价调整时间表」页面继续查找；
      3. 油价调整日历页 https://m.bendibao.com/show912592.html（每期更新）→
         相关推荐中的当轮趋势预测文章。
    任一步失败不抛错，继续下一入口；全部失败返回 None（调用方走卓创 / 金联创降级）。
    """

    def fetch(path: str) -> str:
        try:
            return _http_get(BENDIBAO_HOST, path, timeout=timeout, retries=retries)
        except Exception:
            return ""

    pending: list[str] = []
    index_html = fetch(BENDIBAO_INDEX_PATH)
    if index_html:
        found = parse_bendibao_predict_links(index_html)
        if found:
            return found[0]
        article_links = parse_bendibao_article_links(index_html)
        if article_links:
            pending.append(urllib.parse.urlsplit(article_links[0]).path)
    pending.append(BENDIBAO_CALENDAR_PATH)

    scanned: set[str] = set()
    queue = list(pending)
    while queue:
        path = queue.pop(0)
        if not path or path in scanned:
            continue
        scanned.add(path)
        html = fetch(path)
        if not html:
            continue
        found = parse_bendibao_predict_links(html)
        if found:
            return found[0]
        for keyword in ("油价调整日历", "油价调整时间表"):
            for url in parse_bendibao_article_links(html, keyword=keyword):
                link_path = urllib.parse.urlsplit(url).path
                if link_path not in scanned and link_path not in queue:
                    queue.append(link_path)
    return None


# ======================== 卓创官网 ========================

_SCI_ITEM_RE = re.compile(
    r"oil-info-item-title[^>]*>\s*([^<]+?)\s*</span>\s*"
    r"<span[^>]*class=[\"'][^\"']*oil-info-item-content[^\"']*[\"'][^>]*>\s*([^<]*?)\s*</span>",
    re.S,
)


def parse_sci99_refined_oil(html: str) -> Sci99Quote:
    items: dict[str, str] = {}
    for title, value in _SCI_ITEM_RE.findall(html):
        key = title.strip().rstrip("：:").strip()
        items[key] = re.sub(r"\s+", " ", html_lib.unescape(value)).strip()
    if not items:
        raise SourceParseError("卓创页面缺少调价专栏字段")
    if "原油变化率" not in items:
        raise SourceParseError("卓创页面缺少原油变化率")
    rate = _decode_percent(items["原油变化率"])
    if rate is None:
        raise SourceParseError(f"卓创原油变化率非法: {items['原油变化率']}")
    if "预测幅度" not in items:
        raise SourceParseError("卓创页面缺少预测幅度")
    direction, per_ton = _parse_prediction_text(items["预测幅度"])
    if direction is None or per_ton is None:
        raise SourceParseError(f"卓创预测幅度非法: {items['预测幅度']}")
    workday_match = re.search(r"第\s*(\d{1,2})\s*个工作日", items.get("监测日期", ""))
    if not workday_match:
        raise SourceParseError(f"卓创监测日期非法: {items.get('监测日期', '')}")
    workday_n = int(workday_match.group(1))
    updated_at = items.get("更新时间", "")
    updated_date = None
    date_match = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})", updated_at)
    if date_match:
        try:
            updated_date = date(
                int(date_match.group(1)),
                int(date_match.group(2)),
                int(date_match.group(3)),
            )
        except ValueError:
            updated_date = None
    window_text = items.get("调价窗口", "")
    window_match = re.search(r"(?:(\d{4})年\s*)?(\d{1,2})月(\d{1,2})日", window_text)
    if not window_match:
        raise SourceParseError(f"卓创调价窗口非法: {window_text}")
    year = int(window_match.group(1)) if window_match.group(1) else None
    month = int(window_match.group(2))
    day = int(window_match.group(3))
    if year is None:
        if updated_date is None:
            raise SourceParseError("卓创缺少更新时间，无法确定调价窗口年份")
        year = updated_date.year
        try:
            window_date = date(year, month, day)
        except ValueError as exc:
            raise SourceParseError("卓创调价窗口日期非法") from exc
        if window_date < updated_date:
            try:
                window_date = date(year + 1, month, day)
            except ValueError as exc:
                raise SourceParseError("卓创调价窗口日期非法") from exc
    else:
        try:
            window_date = date(year, month, day)
        except ValueError as exc:
            raise SourceParseError("卓创调价窗口日期非法") from exc
    return Sci99Quote(
        name="卓创资讯",
        rate=rate,
        per_ton=per_ton,
        direction=direction,
        workday_n=workday_n,
        window_date=window_date,
        updated_at=updated_at,
    )


def fetch_sci99_refined_oil(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> Sci99Quote:
    html = _http_get(
        SCI99_HOST,
        "/product/refined_oil",
        timeout=timeout,
        retries=retries,
    )
    return parse_sci99_refined_oil(html)


# ======================== 金联创官网 ========================


def parse_jlc_chengpy(html: str) -> JlcQuote:
    tables = re.findall(r"<table[^>]*>(.*?)</table>", html, re.S | re.I)
    target = next(
        (tb for tb in tables if "对应幅度" in tb and "变化率" in tb),
        None,
    )
    if target is None:
        raise SourceParseError("金联创页面缺少数据查询表")
    rate_text = date_text = amount_text = None
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", target, re.S | re.I)
    for row in rows:
        cells = [
            re.sub(r"\s+", " ", _strip_tags(cell)).strip()
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
        ]
        for idx, cell in enumerate(cells):
            if re.fullmatch(r"[+-]?\d+(?:\.\d+)?\s*%", cell):
                rate_text = cell
                if idx > 0:
                    date_text = cells[idx - 1]
                for tail in cells[idx + 1 :]:
                    if "元/吨" in tail or re.search(r"上调|下调|搁浅|不作调整", tail):
                        amount_text = tail
                        break
                break
        if rate_text is not None:
            break
    if rate_text is None or amount_text is None:
        raise SourceParseError("金联创数据查询表缺少变化率或对应幅度")
    rate = _decode_percent(rate_text)
    direction, per_ton = _parse_prediction_text(amount_text)
    if rate is None or direction is None or per_ton is None:
        raise SourceParseError("金联创变化率或对应幅度解析失败")

    table_text = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(target)))
    workday_match = re.search(r"工作日\s*[：:]\s*(\d{1,2})", table_text)
    if not workday_match:
        raise SourceParseError("金联创页面缺少工作日")
    window_match = re.search(
        r"窗口期\s*[：:]\s*(\d{4})年(\d{1,2})月(\d{1,2})日", table_text
    )
    if not window_match:
        raise SourceParseError("金联创页面缺少窗口期")
    try:
        window_date = date(
            int(window_match.group(1)),
            int(window_match.group(2)),
            int(window_match.group(3)),
        )
    except ValueError as exc:
        raise SourceParseError("金联创窗口期日期非法") from exc

    quote_date = None
    date_match = re.search(r"(\d{1,2})月(\d{1,2})日", date_text or "")
    if date_match:
        q_month, q_day = int(date_match.group(1)), int(date_match.group(2))
        try:
            quote_date = date(window_date.year, q_month, q_day)
        except ValueError:
            quote_date = None
        if quote_date is not None and quote_date > window_date:
            try:
                quote_date = date(window_date.year - 1, q_month, q_day)
            except ValueError:
                quote_date = None
    return JlcQuote(
        name="金联创",
        rate=rate,
        per_ton=per_ton,
        direction=direction,
        workday_n=int(workday_match.group(1)),
        window_date=window_date,
        quote_date=quote_date,
    )


def fetch_jlc_chengpy(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> JlcQuote:
    html = _http_get(
        JLC_HOST,
        "/chengpy.html",
        timeout=timeout,
        retries=retries,
    )
    return parse_jlc_chengpy(html)
