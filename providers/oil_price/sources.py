"""油价数据源：外部取数与纯解析函数。

所有主动外联均经 hub.netguard.guarded_request；解析函数只接收文本并返回
dataclass / 元组列表，便于用本地 fixture 离线测试。解析失败抛 SourceError
子类，不猜测缺失值。
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import html as html_lib
import json
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from astrbot.api import logger

from ...hub.netguard import NetGuardError, guarded_request
from ...hub.state import FetchShareCache
from .params import (
    MAX_FUEL_PRICE,
    MAX_INSTITUTION_PER_TON,
    MAX_INSTITUTION_RATE_PCT,
    MAX_OFFICIAL_PER_TON,
    MIN_NONZERO_INSTITUTION_PER_TON,
)

DEFAULT_TIMEOUT = 15.0
DEFAULT_RETRIES = 1
# 取数工作线程上限：单次构建最多同时占用 5 个工作线程。取值理由：一轮油价构建涉及
# 本地宝官方时间表 / ShowAPI / 本地宝机构文章 / 卓创 / 金联创 / 隆众等外联，5 个线程
# 足以覆盖多省与多类型变体并发，又不会无限开线程。
FETCH_MAX_WORKERS = 5
# 一次构建的取数总预算（秒）：超时按「取数失败」降级，避免构建无限挂住。
FETCH_TOTAL_TIMEOUT_SECONDS = 60.0
# 「明确不可重试」失败结果在共享缓存中的 TTL（秒）：60 秒。
# 取值理由：远短于成功结果 TTL（FETCH_SHARE_TTL_SECONDS=300 秒），既让同轮与紧邻
# 的 tick（30 秒周期）不再重复发起必然失败的请求（如出网守卫拒绝 / 解析失败），
# 又在外部原因（DNS 恢复 / 页面改版修复）消除后最多 1 分钟即可重新探测；
# 超时 / 网络 / HTTP 错误与空数据不缓存，避免把可恢复失败固化下来。
FETCH_FAILURE_TTL_SECONDS = 60.0
_FETCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=FETCH_MAX_WORKERS, thread_name_prefix="oil-fetch"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

SHOWAPI_HOST = "route.showapi.com"
NDRC_HOST = "www.ndrc.gov.cn"
BENDIBAO_HOST = "m.bendibao.com"
SCI99_HOST = "energy.sci99.com"
JLC_HOST = "oil.315i.com"

SHOWAPI_FUEL_FIELDS: dict[str, str] = {
    "92": "p92",
    "95": "p95",
    "98": "p98",
    "0": "p0",
    "89": "p89",
}


class SourceError(RuntimeError):
    """数据源错误基类。"""


class SourceRequestError(SourceError):
    """网络请求 / 出网守卫 / HTTP 状态错误。"""


class SourceGuardError(SourceRequestError):
    """出网守卫拒绝（解析失败 / 非公网地址 / 无可用公网结果）。

    与普通 SourceRequestError（HTTP 状态 / 网络抖动 / 超时）区分：守卫拒绝在
    同轮取数内不会自行恢复，可由 fetch_shared 按不可重试失败短时缓存；
    继承 SourceRequestError 保持调用方捕获类型与降级行为不变。
    """


class SourceParseError(SourceError):
    """响应内容解析失败或关键字段缺失。"""


class SourceEmptyError(SourceParseError):
    """响应成功但未给出有效数据（空页 / 无有效行 / 无有效字段）。

    继承 SourceParseError 保持调用方降级口径不变；按「返回空数据不缓存」约定，
    fetch_shared 不对该异常做失败缓存。
    """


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


@dataclass
class LongzhongQuote:
    """隆众资讯价格中心调价预测（getRollBar 接口）。"""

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


_PREDICTION_TEXT_RE = re.compile(
    r"(上调|下调|搁浅|不作调整|不调整)\s*(?:约|幅度)?\s*"
    r"(\d+(?:\.\d+)?)?\s*(元/吨|元/升)?"
)


def _validate_institution_rate(rate: float, label: str) -> float:
    """机构原油变化率合理区间守卫（%），越界抛 SourceParseError。"""
    if abs(rate) > MAX_INSTITUTION_RATE_PCT:
        raise SourceParseError(f"{label}原油变化率超出合理范围: {rate}%")
    return rate


def _validate_institution_per_ton(value: float, label: str = "机构") -> float:
    """机构预测幅度合理区间守卫（元/吨），越界或疑似单位错误抛 SourceParseError。"""
    magnitude = abs(value)
    if magnitude > MAX_INSTITUTION_PER_TON:
        raise SourceParseError(f"{label}预测幅度超出合理范围: {value} 元/吨")
    if 0 < magnitude < MIN_NONZERO_INSTITUTION_PER_TON:
        raise SourceParseError(f"{label}预测幅度疑似单位错误（应为元/吨，实得 {value}）")
    return value


def _parse_prediction_text(text: str) -> tuple[str | None, float | None]:
    """解析「上调/下调/搁浅 + N元/吨」为 (direction, signed per_ton)。

    单位与量级守卫：只接受元/吨（或无单位数字且量级合理）；出现「元/升」、
    幅度超过 MAX_INSTITUTION_PER_TON 或落在 (0, 1) 的疑似升价数值时抛
    SourceParseError，不猜测换算。
    """
    if not text:
        return None, None
    matched = _PREDICTION_TEXT_RE.search(text)
    if not matched:
        return None, None
    word = matched.group(1)
    unit = (matched.group(3) or "").strip()
    if unit and unit != "元/吨":
        raise SourceParseError(f"预测幅度单位不支持: {unit}（仅接受元/吨）")
    number = _to_float(matched.group(2))
    if word in ("搁浅", "不作调整", "不调整"):
        if number is not None and abs(number) > 0:
            raise SourceParseError(f"搁浅幅度应接近 0，实得: {number}")
        return "flat", 0.0
    if number is None:
        return ("up" if word == "上调" else "down"), None
    _validate_institution_per_ton(number, word)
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
            last_error = SourceGuardError(f"出网守卫拒绝 {host}: {exc}")
        except SourceError as exc:
            last_error = exc
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 请求 {host} 异常: {exc}")
            last_error = SourceRequestError(f"请求 {host} 失败: {exc}")
        if attempt < attempts - 1:
            time.sleep(0.3)
    raise last_error or SourceRequestError(f"请求 {host} 失败")


# ======================== 异步取数辅助（事件循环不被同步 I/O 阻塞） ========================


async def run_fetch(
    fetcher: Any,
    *args: Any,
    wait_timeout: float | None = None,
    **kwargs: Any,
) -> Any:
    """在工作线程执行同步取数函数并返回其结果。

    - 线程来自模块级固定大小线程池（FETCH_MAX_WORKERS），占用有上限；
    - 同步 fetch_* 内部仍经 hub.netguard.guarded_request（校验在工作线程内照常生效）；
    - wait_timeout 只限制事件循环等待时间：超时抛 SourceRequestError（视为取数失败，
      由调用方降级），不会强制终止已提交到线程池的请求（其仍受 HTTP socket 超时约束）。
    """
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(
        _FETCH_EXECUTOR, functools.partial(fetcher, *args, **kwargs)
    )
    if wait_timeout is None:
        return await future
    try:
        return await asyncio.wait_for(future, timeout=wait_timeout)
    except asyncio.TimeoutError as exc:
        raise SourceRequestError(
            f"取数超时（剩余预算 {max(float(wait_timeout), 0.0):.1f} 秒内未完成）"
        ) from exc


def share_key(source: str, day: date, *parts: Any) -> tuple:
    """共享取数缓存键：(数据源, 日期, 关键参数...)；日期使缓存跨天自然失效。"""
    return (str(source), day.isoformat(), *(str(part) for part in parts))


def showapi_share_key(day: date, province: str, app_key: str) -> tuple:
    """ShowAPI 按省取数键：省份相关不可跨省共享；app_key 只存短指纹避免明文落键。"""
    fingerprint = hashlib.sha1(str(app_key or "").encode("utf-8")).hexdigest()[:10]
    return share_key("showapi", day, province, fingerprint)


@dataclass(frozen=True)
class _SharedFailure:
    """共享缓存中的失败占位：命中时按原异常类型 / 消息重新抛出，不吞成返回值。"""

    error: BaseException


def _is_cacheable_failure(exc: BaseException) -> bool:
    """失败是否属于「明确不可重试」可缓存类别；判断不清一律不缓存。

    缓存：SourceGuardError / NetGuardError（出网守卫拒绝）、SourceParseError
    （解析失败 / 关键字段缺失 / 接口业务错误，同轮内同一响应不会自行恢复）。
    不缓存：超时（asyncio.TimeoutError / TimeoutError）、SourceEmptyError（空数据）、
    SourceRequestError（HTTP 状态 / 网络抖动 / 超时 / 缺配置）及其它异常。
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return False
    if isinstance(exc, (SourceGuardError, NetGuardError)):
        return True
    if isinstance(exc, SourceEmptyError):
        return False
    if isinstance(exc, SourceParseError):
        return True
    return False


def _is_cacheable_value(value: Any) -> bool:
    """成功结果是否可缓存：空数据（None / 空容器 / 空串）一律不缓存。"""
    if value is None:
        return False
    if (
        isinstance(value, (str, bytes, list, tuple, dict, set, frozenset))
        and len(value) == 0
    ):
        return False
    return True


def _reraise_cached_failure(failure: _SharedFailure) -> None:
    """按缓存中的失败类型与消息重新抛出（新建实例，避免复用对象累积 traceback）。"""
    error = failure.error
    try:
        clone: BaseException = type(error)(*error.args)
    except Exception:
        clone = error
    raise clone


async def fetch_shared(
    fetch_share: Any,
    key: Any,
    fetcher: Any,
    *args: Any,
    wait_timeout: float | None = None,
    **kwargs: Any,
) -> Any:
    """经「共享取数缓存」取数：命中直接返回 / 重抛缓存失败，未命中在工作线程执行。

    fetch_share 为 None 时等价于直接 run_fetch（不缓存，行为与未引入共享缓存一致）；
    - 成功且非空的结果按默认 TTL 缓存；
    - 仅「明确不可重试」的失败（解析失败 / 出网守卫拒绝）按更短的
      FETCH_FAILURE_TTL_SECONDS 缓存，命中时抛出同类型同消息异常，不吞成返回值；
    - 超时、网络 / HTTP 错误、空数据与其它判断不清的失败不缓存。
    """
    if fetch_share is not None:
        cached = fetch_share.get(key)
        if cached is not FetchShareCache.MISSING:
            if isinstance(cached, _SharedFailure):
                _reraise_cached_failure(cached)
            return cached
    try:
        value = await run_fetch(fetcher, *args, wait_timeout=wait_timeout, **kwargs)
    except Exception as exc:
        if fetch_share is not None and _is_cacheable_failure(exc):
            fetch_share.put(key, _SharedFailure(exc), ttl_seconds=FETCH_FAILURE_TTL_SECONDS)
        raise
    if fetch_share is not None and _is_cacheable_value(value):
        fetch_share.put(key, value)
    return value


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
        raw_price = node.get("price")
        price = _to_float(raw_price)
        if price is None:
            if raw_price is not None and str(raw_price).strip() not in (
                "",
                "--",
                "-",
                "null",
                "None",
            ):
                raise SourceParseError(f"ShowAPI 油价字段非法: {fuel}={raw_price!r}")
            continue
        if price <= 0 or price > MAX_FUEL_PRICE:
            raise SourceParseError(f"ShowAPI 油价超出合理范围: {fuel}={price}")
        fuels[fuel] = FuelQuote(
            price=price,
            before=_to_float(node.get("before_change_price")),
            change=_to_float(node.get("change")),
            pct=_to_float(node.get("change_percent")),
        )
    if not fuels:
        raise SourceEmptyError("ShowAPI 未返回有效油价字段")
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
        if rate is None:
            raise SourceParseError(f"本地宝机构块解析失败: {name}")
        _validate_institution_rate(rate, f"本地宝 {name} ")
        try:
            direction, per_ton = _parse_prediction_text(pred_match.group(1))
        except SourceParseError as exc:
            raise SourceParseError(f"本地宝机构块解析失败: {name}（{exc}）") from exc
        if direction is None or per_ton is None:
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
        raise SourceEmptyError("本地宝文章未解析出机构预测")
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


# 本地宝固定发现入口（真实页面，不使用写死文章 ID）：
# - 查油价页：列出最新一期调价文章（m.bendibao.com/showXXXX.html）
BENDIBAO_INDEX_PATH = "/news/youjiachaxun/"
_ANCHOR_RE = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.S | re.I)
_BENDI_SHOW_PATH_RE = re.compile(r"/show\d+\.html$")
_BENDI_SHOW_ID_RE = re.compile(r"/show(\d+)\.html$")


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


def _bendibao_show_id(url: str) -> int:
    """取本地宝 show 文章 ID（同站文章 ID 随发布时间递增），无法解析返回 -1。"""
    path = urllib.parse.urlsplit(str(url or "")).path or ""
    matched = _BENDI_SHOW_ID_RE.search(path)
    return int(matched.group(1)) if matched else -1


def _latest_bendibao_link(links: list[str]) -> str:
    """从候选中取最新一条（show ID 最大）；同 ID 时保留页面原有先后顺序。"""
    return max(links, key=_bendibao_show_id)


def discover_bendibao_url(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> str | None:
    """自动发现本地宝当轮油价调整趋势预测文章链接；失败返回 None。

    探测入口（真实页面，不依赖写死的文章 ID）：
      1. 查油价页 https://m.bendibao.com/news/youjiachaxun/ → 页面中直接给出的
         当轮「油价调整趋势预测」链接，或最新一期调价文章（取 show ID 最大者，
         m.bendibao.com/showXXXX.html）；
      2. 最新调价文章页：查找「油价调整趋势预测」链接，并收集「油价调整日历 /
         油价调整时间表」页面继续查找；
      3. 上一步动态发现的日历 / 时间表页面 → 相关推荐中的当轮趋势预测文章。
    任一步失败不抛错，继续下一入口；全部失败返回 None（调用方走卓创 / 金联创降级）。
    """

    def fetch(path: str) -> str:
        try:
            return _http_get(BENDIBAO_HOST, path, timeout=timeout, retries=retries)
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 本地宝页面获取失败 {path}: {exc}")
            return ""

    pending: list[str] = []
    index_html = fetch(BENDIBAO_INDEX_PATH)
    if index_html:
        found = parse_bendibao_predict_links(index_html)
        if found:
            return _latest_bendibao_link(found)
        article_links = parse_bendibao_article_links(index_html)
        if article_links:
            latest_article = _latest_bendibao_link(article_links)
            pending.append(urllib.parse.urlsplit(latest_article).path)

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
            return _latest_bendibao_link(found)
        for keyword in ("油价调整日历", "油价调整时间表"):
            for url in parse_bendibao_article_links(html, keyword=keyword):
                link_path = urllib.parse.urlsplit(url).path
                if link_path not in scanned and link_path not in queue:
                    queue.append(link_path)
    return None


# ======================== 国家发改委官方调价公告（首选源） ========================
# 列表页：https://www.ndrc.gov.cn/xwdt/xwfb/ （新闻发布栏目，静态 HTML）。
# 标题只认「YYYY年M月D日国内成品油价格调整 / 不作调整」两种，href 为相对路径
# ./YYYYMM/tYYYYMMDD_<数字>.html；正文关键句形如「自12月24日24时起，国内
# 汽、柴油（标准品）价格每吨分别下调275元、270元。」（正文日期不带年份，取标题年份）。

NDRC_LIST_PATH = "/xwdt/xwfb/"
NDRC_ARTICLE_LIMIT = 3
_NDRC_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)
_NDRC_HREF_ATTR_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_NDRC_TITLE_ATTR_RE = re.compile(r"""title\s*=\s*["']([^"']+)["']""", re.I)
_NDRC_TITLE_RE = re.compile(
    r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*国内成品油价格\s*(不作调整|调整)"
)
_NDRC_EFFECTIVE_DATE_RE = re.compile(
    r"自\s*(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*24\s*时起"
)
_NDRC_NO_ADJUST_BODY_RE = re.compile(r"本次调价[^。]{0,40}?不作调整")
_NDRC_DETAIL_PATH_RE = re.compile(r"/t\d+_\d+\.html$")


def _absolute_ndrc_url(href: str) -> str:
    """把列表页相对 href 补全为发改委 https 详情页 URL；非本站 / 非详情路径返回空串。"""
    text = html_lib.unescape(str(href or "")).strip()
    if not text:
        return ""
    try:
        resolved = urllib.parse.urljoin(f"https://{NDRC_HOST}{NDRC_LIST_PATH}", text)
        parsed = urllib.parse.urlsplit(resolved)
    except ValueError:
        return ""
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != NDRC_HOST:
        return ""
    if not parsed.path.startswith(NDRC_LIST_PATH):
        return ""
    if not _NDRC_DETAIL_PATH_RE.search(parsed.path):
        return ""
    return f"https://{NDRC_HOST}{parsed.path}"


def parse_ndrc_oil_price_list(
    html: str, *, limit: int = NDRC_ARTICLE_LIMIT
) -> list[tuple[date, str]]:
    """解析发改委新闻发布列表页的油价调整公告，返回 (公告日期, 详情页 URL)。

    仅认「YYYY年M月D日国内成品油价格调整 / 不作调整」两种标题（其它新闻跳过），
    按公告日期倒序，默认只取最近 NDRC_ARTICLE_LIMIT 条。
    """
    entries: list[tuple[date, str]] = []
    seen: set[str] = set()
    for attrs, inner in _NDRC_ANCHOR_RE.findall(str(html or "")):
        href_match = _NDRC_HREF_ATTR_RE.search(attrs)
        if not href_match:
            continue
        title_match = _NDRC_TITLE_ATTR_RE.search(attrs)
        raw_label = title_match.group(1) if title_match else inner
        label = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(raw_label))).strip()
        matched = _NDRC_TITLE_RE.fullmatch(label)
        if not matched:
            continue
        url = _absolute_ndrc_url(href_match.group(1))
        if not url or url in seen:
            continue
        seen.add(url)
        try:
            announced = date(
                int(matched.group(1)),
                int(matched.group(2)),
                int(matched.group(3)),
            )
        except ValueError:
            continue
        entries.append((announced, url))
    entries.sort(key=lambda item: item[0], reverse=True)
    return entries[: max(0, int(limit))]


def _ndrc_detail_title(html: str) -> str:
    meta_title = _meta_content(html, "ArticleTitle")
    if meta_title:
        return meta_title
    matched = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    if not matched:
        return ""
    return re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(matched.group(1)))).strip()


def parse_ndrc_oil_price_detail(html: str) -> OfficialAdjustment | None:
    """解析发改委调价公告详情页为一条官方记录。

    - 年份取标题；正文「自[M月D日]24时起」给出公告日期，生效日 = 日期 + 1 天
      （24 时即次日零时，12 月 31 日自然跨年）；
    - 「不作调整」公告幅度按 (0.0, 0.0)；其它公告复用 _parse_schedule_result
      （已容忍「（标准品）」等括注）并保留 MAX_OFFICIAL_PER_TON 上限；
    - 解析不出标题 / 生效日 / 幅度返回 None，不猜值。
    """
    source_html = str(html or "")
    if not source_html.strip():
        return None
    title_match = _NDRC_TITLE_RE.search(_ndrc_detail_title(source_html))
    if not title_match:
        return None
    token = title_match.group(4)
    title_year = int(title_match.group(1))
    text = re.sub(r"\s+", " ", html_lib.unescape(_html_to_text(source_html))).strip()
    date_match = _NDRC_EFFECTIVE_DATE_RE.search(text)
    if not date_match:
        return None
    year = int(date_match.group(1)) if date_match.group(1) else title_year
    try:
        announced = date(year, int(date_match.group(2)), int(date_match.group(3)))
    except ValueError:
        return None
    effective = announced + timedelta(days=1)
    if token == "不作调整" or _NDRC_NO_ADJUST_BODY_RE.search(text):
        return OfficialAdjustment(
            effective_date=effective, gas_per_ton=0.0, diesel_per_ton=0.0
        )
    parsed = _parse_schedule_result(text)
    if parsed is None:
        return None
    gas_value, diesel_value = parsed
    return OfficialAdjustment(
        effective_date=effective,
        gas_per_ton=gas_value,
        diesel_per_ton=diesel_value,
    )


def fetch_ndrc_oil_price_adjustments(
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    limit: int = NDRC_ARTICLE_LIMIT,
) -> list[OfficialAdjustment]:
    """抓取发改委新闻发布列表页最近 N 条调价公告并逐条抓详情解析（生效日倒序）。"""
    list_html = _http_get(NDRC_HOST, NDRC_LIST_PATH, timeout=timeout, retries=retries)
    entries = parse_ndrc_oil_price_list(list_html, limit=limit)
    by_date: dict[date, OfficialAdjustment] = {}
    for _announced, url in entries:
        path = urllib.parse.urlsplit(url).path or "/"
        try:
            html = _http_get(NDRC_HOST, path, timeout=timeout, retries=retries)
        except SourceError as exc:
            logger.warning(f"[推送中心][oil_price] 发改委调价公告获取失败 {path}: {exc}")
            continue
        record = parse_ndrc_oil_price_detail(html)
        if record is None:
            continue
        by_date.setdefault(record.effective_date, record)
    return sorted(by_date.values(), key=lambda r: r.effective_date, reverse=True)


# ======================== 本地宝官方调价时间表 ========================
# 官方调价记录主数据来源：本地宝移动版「国内油价调整时间表」页面表格
# （列：月份 | 调价时间 | 调整结果）。页面链接按锚文字动态发现（不写死 show ID），
# 页面里的全国级调价 / 不调价公告文章只作人工交叉校验参考，不参与解析。

_BENDI_SCHEDULE_ROW_TIME_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*24\s*时")
_BENDI_SCHEDULE_TABLE_YEAR_RE = re.compile(r"(\d{4})\s*年?[^<>]{0,10}调整时间表")
_BENDI_SCHEDULE_PAGE_YEAR_RE = re.compile(r"(\d{4})\s*年国内[^<>]{0,10}调整时间表")
_BENDI_SCHEDULE_LINK_RE = re.compile(
    r"(\d{4})\s*年国内(?:汽柴油|成品油|油价)(?:价格)?调整时间表"
)
_BENDI_SCHEDULE_LINK_NO_YEAR_RE = re.compile(
    r"国内(?:汽柴油|成品油|油价)(?:价格)?调整时间表"
)
_BENDI_UNCHANGED_RE = re.compile(r"不作调整|不调整")
_BENDI_SPEC_NOTE_RE = r"(?:\s*[（(][^）)]{0,10}[）)])?"
_BENDI_BOTH_SAME_RE = re.compile(
    r"汽\s*[、,，]?\s*柴油"
    + _BENDI_SPEC_NOTE_RE
    + r"(?:价格)?每吨\s*均?\s*(上调|下调)\s*(\d+(?:\.\d+)?)\s*元"
)
_BENDI_SEPARATE_RE = re.compile(
    r"汽油"
    + _BENDI_SPEC_NOTE_RE
    + r"每吨\s*(上调|下调)\s*(\d+(?:\.\d+)?)\s*元\s*[，,、;；]?\s*"
    r"柴油" + _BENDI_SPEC_NOTE_RE + r"每吨\s*(上调|下调)\s*(\d+(?:\.\d+)?)\s*元"
)
_BENDI_RESPECTIVELY_RE = re.compile(
    r"汽\s*[、,，]?\s*柴油"
    + _BENDI_SPEC_NOTE_RE
    + r"(?:价格)?每吨分别\s*(上调|下调)\s*(\d+(?:\.\d+)?)\s*元\s*"
    r"[、,，和及]?\s*(?:(上调|下调)\s*)?(\d+(?:\.\d+)?)\s*元"
)
_BENDI_PENDING_TOKENS = ("", "—", "-", "--", "待定", "暂无", "未公布", "未调整")


def _schedule_cells(row_html: str) -> list[str]:
    cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S | re.I)
    return [
        re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(cell))).strip() for cell in cells
    ]


def _parse_schedule_result(text: str) -> tuple[float, float] | None:
    """解析表格「调整结果」单元为 (汽油元/吨, 柴油元/吨)；解析不出或超限返回 None。"""
    raw = re.sub(r"\s+", "", text or "")
    if raw in _BENDI_PENDING_TOKENS:
        return None
    if _BENDI_UNCHANGED_RE.search(raw) and len(raw) <= 12:
        return 0.0, 0.0
    gas_value: float | None = None
    diesel_value: float | None = None
    matched = _BENDI_BOTH_SAME_RE.search(raw)
    if matched:
        number = _to_float(matched.group(2))
        if number is None:
            return None
        signed = number if matched.group(1) == "上调" else -number
        gas_value = diesel_value = signed
    else:
        matched = _BENDI_SEPARATE_RE.search(raw)
        if matched:
            gas_number = _to_float(matched.group(2))
            diesel_number = _to_float(matched.group(4))
            if gas_number is None or diesel_number is None:
                return None
            gas_value = gas_number if matched.group(1) == "上调" else -gas_number
            diesel_value = diesel_number if matched.group(3) == "上调" else -diesel_number
        else:
            matched = _BENDI_RESPECTIVELY_RE.search(raw)
            if not matched:
                return None
            gas_number = _to_float(matched.group(2))
            diesel_number = _to_float(matched.group(4))
            if gas_number is None or diesel_number is None:
                return None
            gas_value = gas_number if matched.group(1) == "上调" else -gas_number
            diesel_direction = matched.group(3) or matched.group(1)
            diesel_value = diesel_number if diesel_direction == "上调" else -diesel_number
    if abs(gas_value) > MAX_OFFICIAL_PER_TON or abs(diesel_value) > MAX_OFFICIAL_PER_TON:
        return None
    return gas_value, diesel_value


def _schedule_page_year(html: str) -> int | None:
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    for candidate in (title_match.group(1) if title_match else "", html):
        text = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(candidate)))
        matched = _BENDI_SCHEDULE_PAGE_YEAR_RE.search(text)
        if matched:
            return int(matched.group(1))
    return None


def _schedule_table_year(table_html: str, page_year: int | None) -> int | None:
    text = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(table_html)))
    matched = _BENDI_SCHEDULE_TABLE_YEAR_RE.search(text)
    if matched:
        return int(matched.group(1))
    return page_year


def parse_bendibao_schedule(html: str) -> list[OfficialAdjustment]:
    """解析本地宝「国内油价调整时间表」页面表格为官方调价记录（按生效日倒序）。

    - 生效日 = 表格「调价时间」的日期 + 1 天（NN月NN日24时即次日零时生效），
      12 月 31 日 24 时经 timedelta 自然跨年落到次年 1 月 1 日；
    - 表格年份取自表格内「YYYY汽柴油价格调整时间表」标题，缺失时回退页面标题年份；
    - 未公布结果（待定 / 空 / — 等）与解析不出、幅度超限的行跳过；
    - 整页找不到调价表格抛 SourceParseError，表格存在但无有效行抛 SourceEmptyError。
    """
    source_html = str(html or "")
    page_year = _schedule_page_year(source_html)
    tables = re.findall(r"<table[^>]*>(.*?)</table>", source_html, re.S | re.I)
    by_date: dict[date, OfficialAdjustment] = {}
    schedule_tables = 0
    for table_html in tables:
        table_text = re.sub(r"\s+", "", html_lib.unescape(_strip_tags(table_html)))
        if "调价时间" not in table_text or "调整结果" not in table_text:
            continue
        schedule_tables += 1
        year = _schedule_table_year(table_html, page_year)
        if year is None:
            raise SourceParseError("本地宝调价时间表缺少年份")
        time_idx, result_idx = 1, 2
        header_found = False
        for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, re.S | re.I):
            cells = _schedule_cells(row_html)
            if not header_found and (
                any("调价时间" in cell for cell in cells)
                and any("调整结果" in cell for cell in cells)
            ):
                time_idx = next(idx for idx, cell in enumerate(cells) if "调价时间" in cell)
                result_idx = next(
                    idx for idx, cell in enumerate(cells) if "调整结果" in cell
                )
                header_found = True
                continue
            if len(cells) <= max(time_idx, result_idx):
                continue
            time_matched = _BENDI_SCHEDULE_ROW_TIME_RE.search(cells[time_idx])
            if not time_matched:
                continue
            parsed = _parse_schedule_result(cells[result_idx])
            if parsed is None:
                continue
            try:
                announced = date(
                    year, int(time_matched.group(1)), int(time_matched.group(2))
                )
            except ValueError:
                continue
            effective = announced + timedelta(days=1)
            gas_value, diesel_value = parsed
            by_date[effective] = OfficialAdjustment(
                effective_date=effective,
                gas_per_ton=gas_value,
                diesel_per_ton=diesel_value,
            )
    if schedule_tables == 0:
        raise SourceParseError("本地宝页面缺少调价时间表")
    if not by_date:
        raise SourceEmptyError("本地宝调价时间表无有效行")
    return sorted(by_date.values(), key=lambda r: r.effective_date, reverse=True)


def _bendibao_schedule_link_entries(html: str, current_year: int) -> list[tuple[int, str]]:
    """锚文字匹配「(YYYY年)?国内油价调整时间表」的链接 (年份, url)。

    优先级：带年份且等于当前年份 > 带年份的其它年份（倒序） > 无年份；同优先级按
    页面出现顺序。无年份锚文本（如「国内油价调整时间表一览（持续更新）」）按当前
    年份处理，避免被当成非当前年份。
    """
    entries: list[tuple[int, int, int, int, str]] = []
    seen: set[str] = set()
    for index, (href, inner) in enumerate(_ANCHOR_RE.findall(str(html or ""))):
        label = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(inner))).strip()
        matched = _BENDI_SCHEDULE_LINK_RE.search(label)
        if matched:
            link_year = int(matched.group(1))
            rank = 0 if link_year == current_year else 1
            sort_year = -link_year
        elif _BENDI_SCHEDULE_LINK_NO_YEAR_RE.search(label):
            link_year = current_year
            rank = 2
            sort_year = 0
        else:
            continue
        url = _absolute_bendibao_show(href)
        if not url or url in seen:
            continue
        seen.add(url)
        entries.append((rank, sort_year, index, link_year, url))
    entries.sort(key=lambda item: (item[0], item[1], item[2]))
    return [(item[3], item[4]) for item in entries]


def parse_bendibao_schedule_links(
    html: str, *, current_year: int | None = None
) -> list[str]:
    """从本地宝页面解析「(YYYY年)?国内油价调整时间表」链接（当前年份优先）。"""
    year = current_year if current_year is not None else date.today().year
    return [
        url for _link_year, url in _bendibao_schedule_link_entries(str(html or ""), year)
    ]


def discover_bendibao_schedule_url(
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    current_year: int | None = None,
) -> str | None:
    """动态发现本地宝「国内油价调整时间表」页面链接；找不到返回 None 并记 warning。

    发现路径（真实页面，不写死文章 ID）：
      1. 查油价页 https://m.bendibao.com/news/youjiachaxun/ 直接给出的时间表链接；
      2. 查油价页最新一篇文章（show ID 最大）正文 / 相关推荐中的时间表链接。
    锚文字按「(YYYY年)?国内油价调整时间表」匹配（无年份按当前年份处理），
    优先年份等于当前年份的页面；当前年份缺失时回退到候选中最新年份并记 warning。
    """
    year = current_year if current_year is not None else date.today().year

    def fetch(path: str) -> str:
        try:
            return _http_get(BENDIBAO_HOST, path, timeout=timeout, retries=retries)
        except Exception as exc:
            logger.warning(
                f"[推送中心][oil_price] 本地宝时间表发现页面获取失败 {path}: {exc}"
            )
            return ""

    def entries_from(html: str) -> list[tuple[int, str]]:
        return _bendibao_schedule_link_entries(html, year) if html else []

    index_html = fetch(BENDIBAO_INDEX_PATH)
    entries = entries_from(index_html)
    if not entries:
        article_links = parse_bendibao_article_links(index_html)
        if article_links:
            latest_path = urllib.parse.urlsplit(_latest_bendibao_link(article_links)).path
            if latest_path and latest_path != BENDIBAO_INDEX_PATH:
                entries = entries_from(fetch(latest_path))
    if not entries:
        logger.warning("[推送中心][oil_price] 本地宝页面未发现油价调整时间表链接")
        return None
    link_year, url = entries[0]
    if link_year != year:
        logger.warning(
            f"[推送中心][oil_price] 本地宝未发现 {year} 年油价调整时间表，"
            f"回退使用 {link_year} 年页面"
        )
    return url


# ======================== 本地宝调价文章官方记录兜底 ========================
# 时间表页链接改版 / 年份切换 / 当页缺当前年份记录时的兜底数据源：
# 从查油价页取最近若干篇调价文章（标题含「成品油价格上调/下调/不作调整」），
# 从正文提取生效日与汽柴油每吨幅度；预测 / 新闻类文章返回 None。

BENDIBAO_ADJUSTMENT_ARTICLE_LIMIT = 6
_BENDI_ADJUST_TITLE_RE = re.compile(
    r"成品油价格\s*(?:按机制)?\s*(上调|下调|不作调整|不调整)"
)
_BENDI_ADJUST_DECISION_DATE_RE = re.compile(
    r"国家发展改革委决定[，,]?\s*自\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
    r"\s*24\s*时起"
)
_BENDI_ADJUST_ANY_DATE_RE = re.compile(
    r"自\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*24\s*时起(执行)?"
)


def _bendibao_adjust_title(html: str) -> str:
    for pattern in (r"<h1[^>]*>(.*?)</h1>", r"<title[^>]*>(.*?)</title>"):
        matched = re.search(pattern, html, re.S | re.I)
        if not matched:
            continue
        text = re.sub(r"\s+", " ", html_lib.unescape(_strip_tags(matched.group(1)))).strip()
        if text:
            return text
    return ""


def _bendibao_adjust_effective_date(text: str) -> date | None:
    """生效日 = 正文「自 YYYY年M月D日24时起」的日期 + 1 天。

    以「国家发展改革委决定自…起」的日期为准；否则取正文中非价格表
    「（自…起执行）」的表述；解析不到返回 None。
    """
    year = month = day = None
    decision = _BENDI_ADJUST_DECISION_DATE_RE.search(text)
    if decision:
        year, month, day = (int(decision.group(idx)) for idx in (1, 2, 3))
    else:
        candidates = [
            (
                bool(matched.group(4)),
                int(matched.group(1)),
                int(matched.group(2)),
                int(matched.group(3)),
            )
            for matched in _BENDI_ADJUST_ANY_DATE_RE.finditer(text)
        ]
        body_candidates = [item for item in candidates if not item[0]]
        chosen = (
            body_candidates[0]
            if body_candidates
            else (candidates[0] if candidates else None)
        )
        if chosen is None:
            return None
        _, year, month, day = chosen
    try:
        announced = date(year, month, day)
    except ValueError:
        return None
    return announced + timedelta(days=1)


def parse_bendibao_adjustment_article(html: str) -> OfficialAdjustment | None:
    """从本地宝「成品油价格上调/下调/不作调整」调价文章解析一条官方记录。

    - 生效日取正文「自 YYYY年M月D日24时起」日期 + 1 天（24 时即次日零时生效）；
      正文「国家发展改革委决定自…起」优先于价格表「（自…起执行）」；
    - 幅度复用 _parse_schedule_result 的三个口径并保留 MAX_OFFICIAL_PER_TON 上限；
      「不作调整 / 不调整」返回 (0.0, 0.0)；
    - 非调价文章、缺少生效日或幅度解析失败返回 None（不猜值）。
    """
    source_html = str(html or "")
    if not source_html.strip():
        return None
    matched_title = _BENDI_ADJUST_TITLE_RE.search(_bendibao_adjust_title(source_html))
    if not matched_title:
        return None
    text = re.sub(r"\s+", " ", html_lib.unescape(_html_to_text(source_html))).strip()
    effective = _bendibao_adjust_effective_date(text)
    if effective is None:
        return None
    if matched_title.group(1) in ("不作调整", "不调整"):
        return OfficialAdjustment(
            effective_date=effective, gas_per_ton=0.0, diesel_per_ton=0.0
        )
    parsed = _parse_schedule_result(text)
    if parsed is None:
        return None
    gas_value, diesel_value = parsed
    return OfficialAdjustment(
        effective_date=effective,
        gas_per_ton=gas_value,
        diesel_per_ton=diesel_value,
    )


def fetch_bendibao_adjustment_articles(
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    limit: int = BENDIBAO_ADJUSTMENT_ARTICLE_LIMIT,
) -> list[OfficialAdjustment]:
    """从查油价页取最近若干篇调价文章并解析为官方记录（生效日倒序）。"""
    index_html = _http_get(
        BENDIBAO_HOST, BENDIBAO_INDEX_PATH, timeout=timeout, retries=retries
    )
    links = parse_bendibao_article_links(index_html)
    ordered = sorted(links, key=_bendibao_show_id, reverse=True)[: max(0, int(limit))]
    by_date: dict[date, OfficialAdjustment] = {}
    for url in ordered:
        path = urllib.parse.urlsplit(url).path or "/"
        try:
            html = _http_get(BENDIBAO_HOST, path, timeout=timeout, retries=retries)
        except SourceError as exc:
            logger.warning(f"[推送中心][oil_price] 本地宝调价文章获取失败 {path}: {exc}")
            continue
        record = parse_bendibao_adjustment_article(html)
        if record is None:
            continue
        by_date.setdefault(record.effective_date, record)
    return sorted(by_date.values(), key=lambda r: r.effective_date, reverse=True)


def _merge_official_adjustments(
    *sources: list[OfficialAdjustment],
) -> list[OfficialAdjustment]:
    """按生效日合并去重（入参按优先级从高到低，前者覆盖后者）。"""
    merged: dict[date, OfficialAdjustment] = {}
    for records in sources:
        for record in records:
            merged.setdefault(record.effective_date, record)
    return sorted(merged.values(), key=lambda r: r.effective_date, reverse=True)


def fetch_official_adjustments(
    today: date | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> list[OfficialAdjustment]:
    """抓取官方调价记录（生效日倒序）。

    来源优先级：发改委官网公告 > 本地宝「国内油价调整时间表」> 本地宝调价文章。
    三者分别取数（单个来源失败/为空不影响其它来源），按生效日合并去重，优先级
    高的覆盖低的；本地宝调价文章仅在时间表页发现不到链接、解析失败 / 无有效行，
    或解析结果中没有当前年份记录时启用。三者都拿不到有效记录才抛 SourceEmptyError。

    `today` 为判断「当前年份」的参照日期（调用方传入的查询日期）；缺省取真实当天，
    避免调用方按指定日期构建时（如回放历史日期 / 跨年边界）混用真实时钟。
    """
    current_year = (today if today is not None else date.today()).year
    ndrc_records: list[OfficialAdjustment] = []
    try:
        ndrc_records = fetch_ndrc_oil_price_adjustments(timeout=timeout, retries=retries)
    except SourceError as exc:
        logger.warning(
            f"[推送中心][oil_price] 发改委调价公告获取失败，改用本地宝兜底: {exc}"
        )
        ndrc_records = []
    schedule_records: list[OfficialAdjustment] = []
    try:
        url = discover_bendibao_schedule_url(
            timeout=timeout, retries=retries, current_year=current_year
        )
        if url:
            path = urllib.parse.urlsplit(url).path or "/"
            html = _http_get(BENDIBAO_HOST, path, timeout=timeout, retries=retries)
            schedule_records = parse_bendibao_schedule(html)
    except SourceParseError as exc:
        logger.warning(
            f"[推送中心][oil_price] 本地宝调价时间表解析失败，改用调价文章兜底: {exc}"
        )
        schedule_records = []
    has_current_year = any(
        record.effective_date.year == current_year for record in schedule_records
    )
    article_records: list[OfficialAdjustment] = []
    if not schedule_records or not has_current_year:
        try:
            article_records = fetch_bendibao_adjustment_articles(
                timeout=timeout, retries=retries
            )
        except SourceError as exc:
            logger.warning(f"[推送中心][oil_price] 本地宝调价文章兜底失败: {exc}")
            article_records = []
    if ndrc_records:
        # 以发改委官网为准：发改委已成功取数时，本地宝来源只补历史，不得提供比
        # 发改委最新公告更新的调价记录（避免第三方先于发改委给出未经确认的幅度）。
        latest_ndrc = max(record.effective_date for record in ndrc_records)
        schedule_records = [
            record for record in schedule_records if record.effective_date <= latest_ndrc
        ]
        article_records = [
            record for record in article_records if record.effective_date <= latest_ndrc
        ]
    merged = _merge_official_adjustments(ndrc_records, schedule_records, article_records)
    if not merged:
        raise SourceEmptyError("发改委公告与本地宝调价数据均无有效记录")
    return merged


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
    _validate_institution_rate(rate, "卓创 ")
    if "预测幅度" not in items:
        raise SourceParseError("卓创页面缺少预测幅度")
    try:
        direction, per_ton = _parse_prediction_text(items["预测幅度"])
    except SourceParseError as exc:
        raise SourceParseError(f"卓创预测幅度非法: {items['预测幅度']}（{exc}）") from exc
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
    rows = [
        [
            re.sub(r"\s+", " ", _strip_tags(cell)).strip()
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
        ]
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", target, re.S | re.I)
    ]
    rows = [cells for cells in rows if any(cells)]
    # 按表头列名定位「日期 / 变化率 / 对应幅度」列，避免列序变化时把其它
    # 百分数（如涨跌幅）误当变化率。
    rate_idx = amount_idx = date_idx = None
    header_index = None
    for row_index, cells in enumerate(rows):
        for col_index, cell in enumerate(cells):
            if "变化率" in cell and rate_idx is None:
                rate_idx = col_index
                header_index = row_index
            if "对应幅度" in cell and amount_idx is None:
                amount_idx = col_index
                if header_index is None:
                    header_index = row_index
            if "日期" in cell and date_idx is None:
                date_idx = col_index
        if rate_idx is not None and amount_idx is not None:
            break
    if rate_idx is None or amount_idx is None:
        raise SourceParseError("金联创数据查询表缺少变化率或对应幅度列")
    rate_text = date_text = amount_text = None
    for cells in rows:
        if max(rate_idx, amount_idx) >= len(cells):
            continue
        candidate = cells[rate_idx]
        if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?\s*%", candidate):
            continue
        rate_text = candidate
        amount_text = cells[amount_idx]
        if date_idx is not None and date_idx < len(cells):
            date_text = cells[date_idx]
        break
    if rate_text is None or amount_text is None:
        raise SourceParseError("金联创数据查询表缺少变化率或对应幅度")
    rate = _decode_percent(rate_text)
    if rate is None:
        raise SourceParseError("金联创变化率解析失败")
    _validate_institution_rate(rate, "金联创 ")
    try:
        direction, per_ton = _parse_prediction_text(amount_text)
    except SourceParseError as exc:
        raise SourceParseError(f"金联创对应幅度解析失败: {amount_text}（{exc}）") from exc
    if direction is None or per_ton is None:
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


# ======================== 隆众资讯价格中心 ========================

OILCHEM_HOST = "dc.oilchem.net"
OILCHEM_ROLLBAR_PATH = "/ndc/common/getRollBar"
_CN_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def _parse_cn_date(value: Any) -> date | None:
    matched = _CN_DATE_RE.search(str(value or ""))
    if not matched:
        return None
    try:
        return date(int(matched.group(1)), int(matched.group(2)), int(matched.group(3)))
    except ValueError:
        return None


def parse_longzhong_rollbar(text: str) -> LongzhongQuote:
    """解析隆众价格中心顶栏接口 getRollBar 的返回 JSON。

    接口字段：oilChangeRate（原油变化率 %）、monitorDay（本周期第几个工作日）、
    adjustmentRange（调价幅度绝对值，元/吨；方向由变化率正负决定）、
    nextPriceTime（新价生效日，窗口日 = 生效日前一天）、closingDate（数据日期）。
    """
    try:
        payload = json.loads(str(text or ""))
    except (TypeError, ValueError) as exc:
        raise SourceParseError("隆众接口返回非 JSON") from exc
    if not isinstance(payload, dict) or str(payload.get("status") or "") != "200":
        message = payload.get("message") if isinstance(payload, dict) else ""
        raise SourceParseError(f"隆众接口返回异常: {message or '未知错误'}")
    data = payload.get("response")
    if not isinstance(data, dict):
        raise SourceParseError("隆众接口缺少 response")
    rate = _to_float(data.get("oilChangeRate"))
    if rate is None:
        raise SourceParseError("隆众缺少原油变化率")
    _validate_institution_rate(rate, "隆众")
    raw_amount = _to_float(data.get("adjustmentRange"))
    if raw_amount is None:
        raise SourceParseError("隆众缺少调价幅度")
    amount = abs(float(raw_amount))
    _validate_institution_per_ton(amount, "隆众")
    if amount < 1e-9:
        direction, per_ton = "flat", 0.0
    elif rate < 0:
        direction, per_ton = "down", -amount
    elif rate > 0:
        direction, per_ton = "up", amount
    else:
        raise SourceParseError("隆众变化率为 0 但有调价幅度，方向无法判定")
    try:
        workday_n = int(data.get("monitorDay"))
    except (TypeError, ValueError) as exc:
        raise SourceParseError("隆众缺少监测工作日") from exc
    if workday_n <= 0 or workday_n > 31:
        raise SourceParseError(f"隆众监测工作日非法: {workday_n}")
    effective = _parse_cn_date(data.get("nextPriceTime"))
    window_date = effective - timedelta(days=1) if effective is not None else None
    return LongzhongQuote(
        name="隆众资讯",
        rate=rate,
        per_ton=per_ton,
        direction=direction,
        workday_n=workday_n,
        window_date=window_date,
        quote_date=_parse_cn_date(data.get("closingDate")),
    )


def fetch_longzhong(
    *, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES
) -> LongzhongQuote:
    text = _http_get(
        OILCHEM_HOST,
        OILCHEM_ROLLBAR_PATH,
        timeout=timeout,
        retries=retries,
        headers={"Referer": "https://dc.oilchem.net/page/"},
    )
    return parse_longzhong_rollbar(text)
