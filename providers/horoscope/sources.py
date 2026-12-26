"""星座运势数据源：ShowAPI 872-1 取数与纯解析函数。

- 一次调用取回 日 / 明日 / 周 / 月 四段（needTomorrow/needWeek/needMonth=1，计费 1 次）；
- 所有主动外联均经 hub.netguard.guarded_request；解析函数只接收文本，便于离线测试；
- appKey 不落日志明文，共享 / 内容缓存键只用短指纹；
- 解析失败或接口业务错误抛 SourceError 子类，不猜测缺失值。
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
from datetime import date
from typing import Any

from astrbot.api import logger

from ...hub.netguard import NetGuardError, guarded_request
from ...hub.state import FetchShareCache
from .params import SHOWAPI_872_PATH, SHOWAPI_HOST, STAR_CODES

DEFAULT_TIMEOUT = 15.0
DEFAULT_RETRIES = 1
# 取数工作线程上限：星座单次构建最多 1 次外联，3 个线程足以覆盖并发构建。
FETCH_MAX_WORKERS = 3
# 「明确不可重试」失败结果在共享缓存中的 TTL（秒）：60 秒（同油价口径）。
FETCH_FAILURE_TTL_SECONDS = 60.0
_FETCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=FETCH_MAX_WORKERS, thread_name_prefix="horoscope-fetch"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_SECTION_KEYS: tuple[str, ...] = ("day", "tomorrow", "week", "month")
_TEXT_FIELDS: tuple[str, ...] = (
    "time",
    "general_txt",
    "love_txt",
    "work_txt",
    "money_txt",
    "day_notice",
    "week_notice",
    "grxz",
    "xrxz",
    "lucky_color",
    "lucky_num",
    "lucky_direction",
    "lucky_time",
    "lucky_day",
    "month_advantage",
    "month_weakness",
    "yfxz",
    "health_txt",
)
_STAR_FIELDS: tuple[str, ...] = (
    "summary_star",
    "love_star",
    "money_star",
    "work_star",
)


class SourceError(RuntimeError):
    """数据源错误基类。"""


class SourceRequestError(SourceError):
    """网络请求 / 出网守卫 / HTTP 状态 / 参数错误。"""


class SourceGuardError(SourceRequestError):
    """出网守卫拒绝（解析失败 / 非公网地址 / 无可用公网结果）。"""


class SourceAuthError(SourceError):
    """鉴权失败（未配置 appKey / appKey 无效）：提示检查 appKey 配置。"""


class SourceParseError(SourceError):
    """响应内容解析失败或关键字段缺失。"""


class SourceEmptyError(SourceParseError):
    """响应成功但未给出有效运势数据。"""


@dataclass
class HoroscopeSection:
    """单段运势（日 / 明日 / 周 / 月），字段名与 ShowAPI 872-1 一致。"""

    time: str = ""
    summary_star: int | None = None
    love_star: int | None = None
    money_star: int | None = None
    work_star: int | None = None
    general_txt: str = ""
    love_txt: str = ""
    work_txt: str = ""
    money_txt: str = ""
    day_notice: str = ""
    week_notice: str = ""
    grxz: str = ""
    xrxz: str = ""
    lucky_color: str = ""
    lucky_num: str = ""
    lucky_direction: str = ""
    lucky_time: str = ""
    lucky_day: str = ""
    month_advantage: str = ""
    month_weakness: str = ""
    yfxz: str = ""
    health_txt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {item.name: getattr(self, item.name) for item in fields(self)}

    @classmethod
    def from_dict(cls, data: Any) -> "HoroscopeSection":
        if not isinstance(data, dict):
            return cls()
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass
class HoroscopeData:
    """一次调用取回的四段运势（未开启的段为 None）。"""

    star: str = ""
    day: HoroscopeSection | None = None
    tomorrow: HoroscopeSection | None = None
    week: HoroscopeSection | None = None
    month: HoroscopeSection | None = None

    def section(self, key: str) -> HoroscopeSection | None:
        if key not in _SECTION_KEYS:
            return None
        section = getattr(self, key, None)
        return section if isinstance(section, HoroscopeSection) else None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"star": self.star}
        for key in _SECTION_KEYS:
            section = self.section(key)
            payload[key] = section.to_dict() if section is not None else None
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> "HoroscopeData":
        if not isinstance(data, dict):
            return cls()
        payload: dict[str, Any] = {"star": str(data.get("star") or "")}
        for key in _SECTION_KEYS:
            raw = data.get(key)
            payload[key] = _parse_section(raw) if isinstance(raw, dict) else None
        return cls(**payload)


# ======================== 解析 ========================


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _star_value(value: Any, field_name: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise SourceParseError(f"ShowAPI 星级字段非法: {field_name}={value!r}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise SourceParseError(f"ShowAPI 星级字段非法: {field_name}={value!r}")
    if number < 1 or number > 5:
        raise SourceParseError(f"ShowAPI 星级超出范围: {field_name}={number}")
    return number


def _parse_section(raw: Any) -> HoroscopeSection | None:
    if not isinstance(raw, dict) or not raw:
        return None
    section = HoroscopeSection()
    for name in _TEXT_FIELDS:
        if name in raw:
            setattr(section, name, _text(raw.get(name)))
    for name in _STAR_FIELDS:
        if name in raw:
            setattr(section, name, _star_value(raw.get(name), name))
    if not any(getattr(section, name) for name in _TEXT_FIELDS) and not any(
        getattr(section, name) is not None for name in _STAR_FIELDS
    ):
        return None
    return section


def _is_auth_error(code: Any, message: str) -> bool:
    text = str(message or "").lower()
    if "appkey" in text or "app key" in text:
        return True
    return str(code).strip() == "-1003"


def parse_showapi_872_1(text: str, *, star: str = "") -> HoroscopeData:
    """解析 ShowAPI 872-1 响应文本为四段运势数据。"""
    try:
        root = json.loads(str(text or ""))
    except (TypeError, ValueError) as exc:
        raise SourceParseError(f"ShowAPI 响应非合法 JSON: {exc}") from exc
    if not isinstance(root, dict):
        raise SourceParseError("ShowAPI 响应结构非法")
    res_code = root.get("showapi_res_code")
    if res_code != 0:
        error = _text(root.get("showapi_res_error"))
        if _is_auth_error(res_code, error):
            raise SourceAuthError(
                f"ShowAPI 鉴权失败（{res_code} {error}），请检查 appKey 配置"
            )
        raise SourceParseError(f"ShowAPI 错误（{res_code}）：{error or '未知错误'}")
    body = root.get("showapi_res_body")
    if not isinstance(body, dict):
        raise SourceParseError("ShowAPI 缺少 showapi_res_body")
    ret_code = body.get("ret_code")
    if ret_code not in (0, None):
        remark = _text(body.get("remark")) or _text(body.get("msg"))
        error = _text(body.get("showapi_res_error"))
        detail = " ".join(part for part in (error, remark) if part) or "未知错误"
        if _is_auth_error(ret_code, detail):
            raise SourceAuthError(
                f"ShowAPI 鉴权失败（{ret_code} {detail}），请检查 appKey 配置"
            )
        raise SourceParseError(f"ShowAPI 业务错误（{ret_code}）：{detail}")
    data = HoroscopeData(star=_text(body.get("star")) or _text(star))
    for key in _SECTION_KEYS:
        setattr(data, key, _parse_section(body.get(key)))
    if all(data.section(key) is None for key in _SECTION_KEYS):
        raise SourceEmptyError("ShowAPI 未返回有效星座运势数据")
    return data


# ======================== 请求 ========================


def build_request_query(app_key: str, star_code: str) -> str:
    """构造 872-1 查询串：一次取回 日 / 明日 / 周 / 月 四段（年运取 0）。"""
    return urllib.parse.urlencode(
        {
            "appKey": app_key,
            "star": star_code,
            "needTomorrow": "1",
            "needWeek": "1",
            "needMonth": "1",
            "needYear": "0",
        }
    )


def build_request_path(app_key: str, star_code: str) -> str:
    return f"{SHOWAPI_872_PATH}?{build_request_query(app_key, star_code)}"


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
            logger.warning(f"[推送中心][horoscope] 请求 {host} 异常: {exc}")
            last_error = SourceRequestError(f"请求 {host} 失败: {exc}")
        if attempt < attempts - 1:
            time.sleep(0.3)
    raise last_error or SourceRequestError(f"请求 {host} 失败")


def fetch_star(
    app_key: str,
    star_code: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> HoroscopeData:
    """按星座编码调用 ShowAPI 872-1 并解析四段运势。"""
    key = _text(app_key)
    if not key:
        raise SourceAuthError("未配置 ShowAPI appKey")
    code = _text(star_code)
    if code not in STAR_CODES.values():
        raise SourceRequestError(f"不支持的星座编码: {star_code}")
    path = build_request_path(key, code)
    text = _http_get(SHOWAPI_HOST, path, timeout=timeout, retries=retries)
    return parse_showapi_872_1(text, star=code)


# ======================== 共享取数缓存 ========================


def app_key_fingerprint(app_key: str) -> str:
    """appKey 短指纹（用于缓存键，避免明文落键）。"""
    return hashlib.sha1(str(app_key or "").encode("utf-8")).hexdigest()[:10]


def share_key(day: date, star_code: str, app_key: str, slot: str = "") -> tuple:
    """共享取数缓存键：(数据源, 日期, 星座编码, appKey 指纹, 刷新点)。

    刷新点参与键，跨刷新点不会复用旧 slot 的共享缓存结果。
    """
    return (
        "horoscope",
        day.isoformat(),
        str(star_code),
        app_key_fingerprint(app_key),
        str(slot or ""),
    )


@dataclass(frozen=True)
class _SharedFailure:
    error: BaseException


def _is_cacheable_failure(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return False
    if isinstance(exc, (SourceGuardError, NetGuardError)):
        return True
    if isinstance(exc, SourceEmptyError):
        return False
    if isinstance(exc, (SourceParseError, SourceAuthError)):
        return True
    return False


def _is_cacheable_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (str, bytes, list, tuple, dict, set, frozenset)):
        return len(value) > 0
    return True


async def _run_fetch(fetcher: Any, *args: Any, **kwargs: Any) -> Any:
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(
        _FETCH_EXECUTOR, functools.partial(fetcher, *args, **kwargs)
    )
    return await future


async def fetch_shared(
    fetch_share: Any,
    key: Any,
    fetcher: Any,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """经「共享取数缓存」取数：命中直接返回 / 重抛缓存失败，未命中在工作线程执行。"""
    if fetch_share is not None:
        cached = fetch_share.get(key)
        if cached is not FetchShareCache.MISSING:
            if isinstance(cached, _SharedFailure):
                error = cached.error
                try:
                    clone: BaseException = type(error)(*error.args)
                except Exception:
                    clone = error
                raise clone
            return cached
    try:
        value = await _run_fetch(fetcher, *args, **kwargs)
    except Exception as exc:
        if fetch_share is not None and _is_cacheable_failure(exc):
            fetch_share.put(key, _SharedFailure(exc), ttl_seconds=FETCH_FAILURE_TTL_SECONDS)
        raise
    if fetch_share is not None and _is_cacheable_value(value):
        fetch_share.put(key, value)
    return value
