"""生肖运势数据源：ShowAPI 2219-1 取数、两层成功判定与纯解析函数。

- 一次调用取回 今日 / 明日 / 本月 三段（needTomorrow=1&needMonth=1，计费 1 次）；
- 成功判定看两层：showapi_res_code 与 showapi_res_body.ret_code 都必须为 0；
- 所有主动外联均经 hub.netguard.guarded_request；解析函数只接收文本，便于离线测试；
- appKey 不落日志明文，共享 / 内容缓存键只用短指纹；
- 取数串行 + 最小间隔；识别频控（-1009 / 错误信息含「频繁」）按 5s / 15s / 45s 退避重试，
  最多 3 次，重试耗尽抛频控错误；频控、超时与空数据不缓存。
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
from datetime import date, datetime
from typing import Any

from astrbot.api import logger

from ...hub.netguard import NetGuardError, guarded_request
from ...hub.state import FetchShareCache
from . import schedule_rules
from .params import (
    ANIMAL_CODES,
    FETCH_MIN_INTERVAL_SECONDS,
    RATE_LIMIT_BACKOFF_SECONDS,
    RATE_LIMIT_MAX_RETRIES,
    SHOWAPI_2219_PATH,
    SHOWAPI_HOST,
)

DEFAULT_TIMEOUT = 15.0
DEFAULT_RETRIES = 1
# 取数工作线程上限：生肖单次构建最多 1 次外联，3 个线程足以覆盖并发构建。
FETCH_MAX_WORKERS = 3
# 「明确不可重试」失败结果在共享缓存中的 TTL（秒）：60 秒（同星座 / 油价口径）。
FETCH_FAILURE_TTL_SECONDS = 60.0
_FETCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=FETCH_MAX_WORKERS, thread_name_prefix="zodiac-fetch"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_SECTION_KEYS: tuple[str, ...] = (
    schedule_rules.SECTION_DAY,
    schedule_rules.SECTION_TOMORROW,
    schedule_rules.SECTION_MONTH,
)

# 字段白名单（按段落）：仅解析接口实有字段，且按月 / 明日段不接收幸运项与星级。
_SECTION_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    schedule_rules.SECTION_DAY: (
        "time",
        "career_txt",
        "money_txt",
        "love_txt",
        "lucky_color",
        "lucky_num",
        "lucky_direction",
        "lucky_jewelry",
        "lucky_noble",
    ),
    schedule_rules.SECTION_TOMORROW: (
        "time",
        "career_txt",
        "money_txt",
        "love_txt",
    ),
    schedule_rules.SECTION_MONTH: (
        "time",
        "total_txt",
        "summary_txt",
        "love_txt",
        "career_txt",
        "money_txt",
        "health_txt",
        "advice_txt",
    ),
}
_SECTION_STAR_FIELDS: dict[str, tuple[str, ...]] = {
    schedule_rules.SECTION_DAY: ("career_star", "money_star", "love_star"),
    schedule_rules.SECTION_TOMORROW: ("career_star", "money_star", "love_star"),
    schedule_rules.SECTION_MONTH: (),
}

# 全局串行锁与上次请求时间戳：串行取数并保证最小调用间隔
_FETCH_LOCK = threading.Lock()
_LAST_REQUEST_AT: float | None = None


class SourceError(RuntimeError):
    """数据源错误基类。"""


class SourceRequestError(SourceError):
    """网络请求 / 出网守卫 / HTTP 状态 / 参数 / 接口业务错误。"""


class SourceGuardError(SourceRequestError):
    """出网守卫拒绝（解析失败 / 非公网地址 / 无可用公网结果）。"""


class SourceAuthError(SourceError):
    """鉴权失败（未配置 appKey / appKey 无效）：提示检查 appKey 配置。"""


class SourceParseError(SourceError):
    """响应内容解析失败或关键字段缺失。"""


class SourceEmptyError(SourceParseError):
    """响应成功但未给出有效运势数据。"""


class SourceRateLimitError(SourceError):
    """ShowAPI 调用频控（-1009 member-limit 等），退避重试耗尽后抛出。"""


@dataclass
class ZodiacSection:
    """单段运势（今日 / 明日 / 本月），字段名与 ShowAPI 2219-1 一致。"""

    time: str = ""
    career_star: int | None = None
    money_star: int | None = None
    love_star: int | None = None
    career_txt: str = ""
    money_txt: str = ""
    love_txt: str = ""
    lucky_color: str = ""
    lucky_num: str = ""
    lucky_direction: str = ""
    lucky_jewelry: str = ""
    lucky_noble: str = ""
    total_txt: str = ""
    summary_txt: str = ""
    health_txt: str = ""
    advice_txt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {item.name: getattr(self, item.name) for item in fields(self)}

    @classmethod
    def from_dict(cls, data: Any) -> "ZodiacSection":
        if not isinstance(data, dict):
            return cls()
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass
class ZodiacData:
    """一次调用取回的三段运势（未开启 / 缺段的段为 None）。"""

    sx: str = ""
    date: str = ""
    shenxiao: str = ""
    day: ZodiacSection | None = None
    tomorrow: ZodiacSection | None = None
    month: ZodiacSection | None = None

    def section(self, key: str) -> ZodiacSection | None:
        if key not in _SECTION_KEYS:
            return None
        section = getattr(self, key, None)
        return section if isinstance(section, ZodiacSection) else None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sx": self.sx,
            "date": self.date,
            "shenxiao": self.shenxiao,
        }
        for key in _SECTION_KEYS:
            section = self.section(key)
            payload[key] = section.to_dict() if section is not None else None
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> "ZodiacData":
        if not isinstance(data, dict):
            return cls()
        payload: dict[str, Any] = {
            "sx": str(data.get("sx") or ""),
            "date": str(data.get("date") or ""),
            "shenxiao": str(data.get("shenxiao") or ""),
        }
        for key in _SECTION_KEYS:
            raw = data.get(key)
            payload[key] = _parse_section(key, raw) if isinstance(raw, dict) else None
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


def _parse_section(key: str, raw: Any) -> ZodiacSection | None:
    if key not in _SECTION_TEXT_FIELDS:
        return None
    if not isinstance(raw, dict) or not raw:
        return None
    section = ZodiacSection()
    text_fields = _SECTION_TEXT_FIELDS[key]
    star_fields = _SECTION_STAR_FIELDS[key]
    for name in text_fields:
        if name in raw:
            setattr(section, name, _text(raw.get(name)))
    for name in star_fields:
        if name in raw:
            setattr(section, name, _star_value(raw.get(name), name))
    if not any(getattr(section, name) for name in text_fields) and not any(
        getattr(section, name) is not None for name in star_fields
    ):
        return None
    return section


def _is_auth_error(code: Any, message: str) -> bool:
    text = str(message or "").lower()
    if "appkey" in text or "app key" in text:
        return True
    return str(code).strip() == "-1003"


def _is_rate_limit(code: Any, message: str) -> bool:
    text = str(message or "")
    if str(code).strip() == "-1009":
        return True
    if "频繁" in text:
        return True
    return "member-limit" in text.lower()


def parse_showapi_2219_1(text: str, *, sx: str = "") -> ZodiacData:
    """解析 ShowAPI 2219-1 响应文本为三段生肖运势数据。

    两层成功判定：showapi_res_code 与 showapi_res_body.ret_code 都必须为 0；
    缺 sx / 非法 sx / 频控 / 鉴权失败均判失败。不依赖 remark / showapi_fee_code 一定存在。
    """
    try:
        root = json.loads(str(text or ""))
    except (TypeError, ValueError) as exc:
        raise SourceParseError(f"ShowAPI 响应非合法 JSON: {exc}") from exc
    if not isinstance(root, dict):
        raise SourceParseError("ShowAPI 响应结构非法")
    res_code = root.get("showapi_res_code")
    if res_code != 0:
        error = _text(root.get("showapi_res_error"))
        if _is_rate_limit(res_code, error):
            raise SourceRateLimitError(
                f"ShowAPI 调用频控（{res_code}）：{error or '调用过于频繁'}"
            )
        if _is_auth_error(res_code, error):
            raise SourceAuthError(
                f"ShowAPI 鉴权失败（{res_code} {error}），请检查 appKey 配置"
            )
        raise SourceRequestError(f"ShowAPI 请求失败（{res_code}）：{error or '未知错误'}")
    body = root.get("showapi_res_body")
    if not isinstance(body, dict):
        raise SourceParseError("ShowAPI 缺少 showapi_res_body")
    ret_code = body.get("ret_code")
    if ret_code not in (0, None):
        remark = _text(body.get("remark")) or _text(body.get("msg"))
        error = _text(body.get("showapi_res_error"))
        detail = " ".join(part for part in (error, remark) if part) or "未知错误"
        raise SourceRequestError(f"ShowAPI 业务错误（{ret_code}）：{detail}")
    data = ZodiacData(
        sx=_text(body.get("sx")) or _text(sx),
        date=_text(body.get("date")),
        shenxiao=_text(body.get("shenxiao")),
    )
    for key in _SECTION_KEYS:
        setattr(data, key, _parse_section(key, body.get(key)))
    if all(data.section(key) is None for key in _SECTION_KEYS):
        raise SourceEmptyError("ShowAPI 未返回有效生肖运势数据")
    return data


# ======================== 请求 ========================


def build_request_query(
    app_key: str,
    sx: str,
    *,
    need_tomorrow: bool = True,
    need_month: bool = True,
) -> str:
    """构造 2219-1 查询串：默认一次取回 今日 / 明日 / 本月 三段。"""
    return urllib.parse.urlencode(
        {
            "appKey": app_key,
            "sx": sx,
            "needTomorrow": "1" if need_tomorrow else "0",
            "needMonth": "1" if need_month else "0",
        }
    )


def build_request_path(
    app_key: str,
    sx: str,
    *,
    need_tomorrow: bool = True,
    need_month: bool = True,
) -> str:
    return (
        f"{SHOWAPI_2219_PATH}?"
        f"{build_request_query(app_key, sx, need_tomorrow=need_tomorrow, need_month=need_month)}"
    )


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
            logger.warning(f"[推送中心][zodiac] 请求 {host} 异常: {exc}")
            last_error = SourceRequestError(f"请求 {host} 失败: {exc}")
        if attempt < attempts - 1:
            time.sleep(0.3)
    raise last_error or SourceRequestError(f"请求 {host} 失败")


# ======================== 频控（串行 + 最小间隔 + 退避重试） ========================


def _monotonic() -> float:
    """单调时钟（测试可替换）。"""
    return time.monotonic()


def _sleep(seconds: float) -> None:
    """休眠（测试可替换，避免真实等待）。"""
    time.sleep(seconds)


def _wait_min_interval_locked() -> None:
    """在已持有 _FETCH_LOCK 的前提下保证两次请求的最小间隔。"""
    global _LAST_REQUEST_AT
    now = _monotonic()
    if _LAST_REQUEST_AT is not None:
        wait = FETCH_MIN_INTERVAL_SECONDS - (now - _LAST_REQUEST_AT)
        if wait > 0:
            _sleep(wait)
            now = _LAST_REQUEST_AT + FETCH_MIN_INTERVAL_SECONDS
    _LAST_REQUEST_AT = now


def _fetch_once(
    app_key: str,
    sx_code: str,
    *,
    timeout: float,
    retries: int,
) -> ZodiacData:
    path = build_request_path(app_key, sx_code)
    _wait_min_interval_locked()
    text = _http_get(SHOWAPI_HOST, path, timeout=timeout, retries=retries)
    return parse_showapi_2219_1(text, sx=sx_code)


def _fetch_with_rate_limit_locked(
    app_key: str,
    sx_code: str,
    *,
    timeout: float,
    retries: int,
) -> ZodiacData:
    """已持有 _FETCH_LOCK 时调用：频控按 5s / 15s / 45s 退避重试，最多 3 次。"""
    retries_limit = max(0, int(RATE_LIMIT_MAX_RETRIES))
    attempts = retries_limit + 1
    last_error: SourceRateLimitError | None = None
    for attempt in range(attempts):
        try:
            return _fetch_once(app_key, sx_code, timeout=timeout, retries=retries)
        except SourceRateLimitError as exc:
            last_error = exc
            if attempt >= retries_limit:
                break
            delay = RATE_LIMIT_BACKOFF_SECONDS[
                min(attempt, len(RATE_LIMIT_BACKOFF_SECONDS) - 1)
            ]
            logger.warning(
                f"[推送中心][zodiac] ShowAPI 频控，{delay:.0f}s 后重试"
                f"（第 {attempt + 1}/{retries_limit} 次）"
            )
            _sleep(delay)
    raise last_error or SourceRateLimitError("ShowAPI 调用频控，重试耗尽")


# ======================== 共享取数缓存 ========================


def app_key_fingerprint(app_key: str) -> str:
    """appKey 短指纹（用于缓存键，避免明文落键）。"""
    return hashlib.sha1(str(app_key or "").encode("utf-8")).hexdigest()[:10]


def share_key(day: date, sx_code: str, app_key: str, slot: str = "") -> tuple:
    """共享取数缓存键：(数据源, 日期, 生肖编码, appKey 指纹, 刷新点)。

    刷新点参与键，跨刷新点不会复用旧 slot 的共享缓存结果。
    """
    return (
        "zodiac",
        day.isoformat(),
        str(sx_code),
        app_key_fingerprint(app_key),
        str(slot or ""),
    )


@dataclass(frozen=True)
class _SharedFailure:
    error: BaseException


# 进程内共享取数缓存（跨 tick 复用）：成功值保留至下一个刷新点，失败 TTL 60 秒
_SHARE_CACHE = FetchShareCache(ttl_seconds=FETCH_FAILURE_TTL_SECONDS)


def _is_cacheable_failure(exc: BaseException) -> bool:
    """失败缓存分类：频控 / 超时 / 空数据不缓存；鉴权 / 解析 / 守卫失败缓存 60 秒。"""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return False
    if isinstance(exc, SourceRateLimitError):
        return False
    if isinstance(exc, SourceEmptyError):
        return False
    if isinstance(exc, (SourceGuardError, NetGuardError)):
        return True
    if isinstance(exc, (SourceParseError, SourceAuthError)):
        return True
    return False


def _is_cacheable_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (str, bytes, list, tuple, dict, set, frozenset)):
        return len(value) > 0
    return True


def _success_ttl_seconds(now: datetime) -> float:
    """成功值缓存到下一个刷新点（至少 1 秒）。"""
    delta = (schedule_rules.next_refresh_at(now) - now).total_seconds()
    return max(1.0, delta)


def reset_fetch_state() -> None:
    """清空共享取数缓存与频控计时（测试 / 配置变更时使用）。"""
    global _LAST_REQUEST_AT
    _SHARE_CACHE.clear()
    _LAST_REQUEST_AT = None


def fetch_sx(
    app_key: str,
    sx: str,
    *,
    now: datetime | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> ZodiacData:
    """按生肖编码取 2219-1 今日 / 明日 / 本月三段运势。

    串行 + 最小间隔 + 频控退避重试；命中共享取数缓存直接返回（失败重抛克隆异常），
    缓存键为 (日期, sx, appKey 短指纹, 刷新点 slot)，slot 由 schedule_rules.slot_key(now) 给出。
    """
    key = _text(app_key)
    if not key:
        raise SourceAuthError("未配置 ShowAPI appKey")
    code = _text(sx)
    if code not in ANIMAL_CODES.values():
        raise SourceRequestError(f"不支持的生肖编码: {sx}")
    moment = now or datetime.now()
    slot = schedule_rules.slot_key(moment)
    cache_key = share_key(moment.date(), code, key, slot)
    with _FETCH_LOCK:
        cached = _SHARE_CACHE.get(cache_key)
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
            value = _fetch_with_rate_limit_locked(
                key, code, timeout=timeout, retries=retries
            )
        except Exception as exc:
            if _is_cacheable_failure(exc):
                _SHARE_CACHE.put(
                    cache_key, _SharedFailure(exc), ttl_seconds=FETCH_FAILURE_TTL_SECONDS
                )
            raise
        if _is_cacheable_value(value):
            _SHARE_CACHE.put(
                cache_key, value, ttl_seconds=_success_ttl_seconds(moment)
            )
        return value


async def fetch_sx_async(
    app_key: str,
    sx: str,
    *,
    now: datetime | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
) -> ZodiacData:
    """在工作线程执行 fetch_sx，避免同步取数与退避休眠阻塞事件循环。"""
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(
        _FETCH_EXECUTOR,
        functools.partial(fetch_sx, app_key, sx, now=now, timeout=timeout, retries=retries),
    )
    return await future
