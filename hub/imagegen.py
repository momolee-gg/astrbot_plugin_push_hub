"""平台公共生图能力（hub 内核）。

职责边界：
  - 经平台注入的生图服务（astrbot_plugin_gemini_image_generation）生成图片；
  - 服务解析优先 context.service.probe/require，回退旧 API（弃用条件见 _resolve_legacy）；
  - 结果优先复制 image_paths 本地文件，否则经 hub.netguard.guarded_request 下载
    image_urls（仅 https、最多 3 次重定向、校验最小字节数）；
  - 生成结果落盘到临时目录 push_hub_posters，新建前清理超过保留期的旧文件；
  - 任何失败返回 None 并记 warning，不抛错。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import tempfile
import time
import uuid
from typing import Any
from urllib.parse import urljoin, urlsplit

from astrbot.api import logger

from .netguard import guarded_request

# ---------- 平台生图服务约定（参考旧 genservice.py） ----------
TARGET_PLUGIN = "astrbot_plugin_gemini_image_generation"
SERVICE_PROVIDER = "piexian/astrbot_plugin_gemini_image_generation"
SERVICE_ID = "image-generation"
API_VERSION = 1
PLUGIN_ID = "astrbot_plugin_push_hub"
PLUGIN_NAME = "推送中心"
READY_TIMEOUT = 10
POSTER_DIR_NAME = "push_hub_posters"
CACHE_MIN_BYTES = 1024
MAX_REDIRECTS = 3
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# 生图默认参数与超时（render.py 的 DEFAULT_IMAGE_SETTINGS 与此同源）
DEFAULT_ASPECT_RATIO = "3:4"
DEFAULT_TIMEOUT = 120
WAIT_TIMEOUT_GRACE_SECONDS = 2.0
# 临时海报文件保留期：超过后在下一次出图时清理（含中断残留的 .tmp）
POSTER_MAX_AGE_SECONDS = 24 * 3600


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _service_candidates(service_hint: str) -> list[tuple[str, str]]:
    hint = str(service_hint or "").strip()
    if not hint:
        return [(SERVICE_PROVIDER, SERVICE_ID)]
    if "/" in hint:
        return [(hint, SERVICE_ID)]
    candidates = [(SERVICE_PROVIDER, hint), (SERVICE_PROVIDER, SERVICE_ID)]
    out: list[tuple[str, str]] = []
    for item in candidates:
        if item not in out:
            out.append(item)
    return out


def _find_star_meta(context: Any, plugin_name: str) -> Any:
    getter = getattr(context, "get_registered_star", None)
    if callable(getter):
        try:
            meta = getter(plugin_name)
        except Exception as exc:
            logger.warning(f"[推送中心][imagegen] 读取生图插件注册信息失败: {exc}")
            meta = None
        if meta is not None:
            return meta
    try:
        stars = context.get_all_stars() or []
    except Exception:
        stars = []
    for star in stars:
        if str(getattr(star, "name", "") or "") == plugin_name:
            return star
    return None


def _resolve_legacy(context: Any, plugin_name: str) -> Any:
    """旧接口回退：get_registered_star / get_all_stars → star_cls.get_service(api_version=1)。

    弃用条件：仅在 context.service（probe / require）缺失或全部候选不可用时回退本路径；
    当目标 AstrBot 版本（及生图插件最低支持版本）保证提供 context.service.require 后，
    可整体删除 _find_star_meta / _resolve_legacy 与 image_available 中的旧接口探测分支。
    """
    meta = _find_star_meta(context, plugin_name)
    if meta is None:
        return None
    if not getattr(meta, "activated", True):
        return None
    star_cls = getattr(meta, "star_cls", None)
    get_service = getattr(star_cls, "get_service", None) if star_cls else None
    if not callable(get_service):
        return None
    try:
        return get_service(api_version=API_VERSION)
    except Exception as exc:
        logger.warning(f"[推送中心][imagegen] 获取生图插件服务失败: {exc}")
        return None


async def _resolve_service(context: Any, service_hint: str = "") -> Any:
    if context is None:
        return None
    hint = str(service_hint or "").strip()
    registry = getattr(context, "service", None)
    if registry is not None:
        probe = getattr(registry, "probe", None)
        require = getattr(registry, "require", None)
        if callable(require):
            for provider, service_id in _service_candidates(hint):
                if callable(probe):
                    try:
                        available = await _maybe_await(probe(provider, service_id))
                    except Exception:
                        available = False
                    if not available:
                        continue
                try:
                    service = await _maybe_await(
                        require(provider, service_id, timeout=READY_TIMEOUT)
                    )
                except Exception as exc:
                    logger.debug(f"[推送中心][imagegen] 生图服务不可用: {exc}")
                    continue
                if service is not None:
                    return service
    plugin_name = hint if hint and "/" not in hint else TARGET_PLUGIN
    service = _resolve_legacy(context, plugin_name)
    if service is None and plugin_name != TARGET_PLUGIN:
        service = _resolve_legacy(context, TARGET_PLUGIN)
    return service


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "code", "") or "")


async def _cancel_task(service: Any, task_id: str) -> None:
    cancel = getattr(service, "cancel_task", None)
    if not callable(cancel):
        return
    try:
        await _maybe_await(cancel(task_id, plugin_id=PLUGIN_ID))
    except Exception as exc:
        logger.warning(f"[推送中心][imagegen] 取消生图任务失败 ({task_id}): {exc}")


def _prune_old_posters(
    out_dir: str, *, max_age_seconds: int = POSTER_MAX_AGE_SECONDS
) -> None:
    """清理临时海报目录中超过保留期的旧文件（poster-*.png / poster-*.tmp），失败只告警。"""
    try:
        cutoff = time.time() - float(max_age_seconds)
        for name in os.listdir(out_dir):
            if not name.startswith("poster-"):
                continue
            if not (name.endswith(".png") or name.endswith(".tmp")):
                continue
            path = os.path.join(out_dir, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                continue
    except Exception as exc:
        logger.warning(f"[推送中心][imagegen] 清理旧海报文件失败: {exc}")


def _poster_target_path() -> str:
    out_dir = os.path.join(tempfile.gettempdir(), POSTER_DIR_NAME)
    os.makedirs(out_dir, exist_ok=True)
    _prune_old_posters(out_dir)
    return os.path.join(out_dir, f"poster-{uuid.uuid4().hex}.png")


def _copy_record_image(record: dict) -> str | None:
    raw_paths = record.get("image_paths")
    if raw_paths is None:
        raw_paths = record.get("image_path")
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    if not isinstance(raw_paths, (list, tuple)):
        return None
    for item in raw_paths:
        path = str(item or "").strip()
        if not path or not os.path.isfile(path):
            continue
        try:
            target = _poster_target_path()
            tmp = target + ".tmp"
            shutil.copyfile(path, tmp)
            os.replace(tmp, target)
            return target
        except Exception as exc:
            logger.warning(f"[推送中心][imagegen] 复制生图结果失败: {exc}")
            continue
    return None


def _fetch_https(url: str, timeout: float) -> bytes | None:
    current = url
    for hop in range(MAX_REDIRECTS + 1):
        parts = urlsplit(current)
        if parts.scheme != "https" or not parts.hostname:
            logger.warning(f"[推送中心][imagegen] 拒绝非 https 图片地址: {current}")
            return None
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        resp_headers: dict[str, str] = {}
        try:
            status, raw = guarded_request(
                parts.hostname,
                "GET",
                path,
                port=parts.port or 443,
                timeout=timeout,
                headers={"User-Agent": "astrbot-plugin-push-hub"},
                resp_headers=resp_headers,
            )
        except Exception as exc:
            logger.warning(f"[推送中心][imagegen] 下载图片失败: {exc}")
            return None
        if status in REDIRECT_STATUSES:
            if hop >= MAX_REDIRECTS:
                logger.warning(f"[推送中心][imagegen] 图片地址重定向次数过多: {url}")
                return None
            location = str(resp_headers.get("location") or "").strip()
            if not location:
                logger.warning(f"[推送中心][imagegen] 图片重定向缺少 Location: {current}")
                return None
            current = urljoin(current, location)
            continue
        if status != 200:
            logger.warning(f"[推送中心][imagegen] 图片下载返回状态 {status}: {current}")
            return None
        if len(raw) < CACHE_MIN_BYTES:
            logger.warning(
                f"[推送中心][imagegen] 图片内容过小（{len(raw)} 字节）: {current}"
            )
            return None
        return raw
    return None


async def _download_record_image(record: dict, timeout: float) -> str | None:
    raw_urls = record.get("image_urls")
    if raw_urls is None:
        raw_urls = record.get("image_url")
    if isinstance(raw_urls, str):
        raw_urls = [raw_urls]
    if not isinstance(raw_urls, (list, tuple)):
        return None
    for item in raw_urls:
        url = str(item or "").strip()
        if not url:
            continue
        data = await asyncio.to_thread(_fetch_https, url, timeout)
        if not data:
            continue
        try:
            target = _poster_target_path()
            tmp = target + ".tmp"
            with open(tmp, "wb") as handle:
                handle.write(data)
            os.replace(tmp, target)
            return target
        except Exception as exc:
            logger.warning(f"[推送中心][imagegen] 保存下载图片失败: {exc}")
            continue
    return None


def _submit_kwargs(prompt: str, aspect_ratio: str, umo: Any) -> dict[str, Any]:
    return {
        "plugin_id": PLUGIN_ID,
        "plugin_name": PLUGIN_NAME,
        "prompt": prompt,
        "image_count": 1,
        "aspect_ratio": str(aspect_ratio or DEFAULT_ASPECT_RATIO),
        "use_rate_limit": False,
        "umo": umo,
    }


def _coerce_timeout(timeout: Any) -> int:
    try:
        value = int(float(timeout))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


async def _generate_with_service(
    service: Any,
    prompt: str,
    *,
    aspect_ratio: str,
    timeout: int,
    umo: Any = None,
) -> str | None:
    timeout_value = _coerce_timeout(timeout)
    try:
        res = await _maybe_await(
            service.submit(**_submit_kwargs(prompt, aspect_ratio, umo))
        )
    except Exception as exc:
        if _error_code(exc) != "not_ready":
            raise
        wait_ready = getattr(service, "wait_ready", None)
        if callable(wait_ready):
            await _maybe_await(wait_ready(timeout=READY_TIMEOUT))
        res = await _maybe_await(
            service.submit(**_submit_kwargs(prompt, aspect_ratio, umo))
        )
    if isinstance(res, dict):
        task_id = str(res.get("task_id") or "")
    else:
        task_id = str(getattr(res, "task_id", "") or "")
    if not task_id:
        logger.warning("[推送中心][imagegen] 生图服务未返回 task_id")
        return None

    wait_task = getattr(service, "wait_task", None)
    if not callable(wait_task):
        logger.warning("[推送中心][imagegen] 生图服务缺少 wait_task")
        await _cancel_task(service, task_id)
        return None
    wait_timeout = float(timeout_value) + WAIT_TIMEOUT_GRACE_SECONDS
    try:
        record = await asyncio.wait_for(
            _maybe_await(wait_task(task_id, plugin_id=PLUGIN_ID, timeout=timeout_value)),
            timeout=wait_timeout,
        )
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning(f"[推送中心][imagegen] 生图任务超时，已取消: {task_id}")
        await _cancel_task(service, task_id)
        return None
    except Exception as exc:
        logger.warning(f"[推送中心][imagegen] 等待生图任务失败，已取消: {exc}")
        await _cancel_task(service, task_id)
        return None
    record = record if isinstance(record, dict) else {}
    status = str(record.get("status") or "")
    if status not in ("succeeded", "partial_success"):
        logger.warning(f"[推送中心][imagegen] 生图任务未成功: status={status!r}")
        return None
    path = _copy_record_image(record)
    if path is None:
        path = await _download_record_image(record, float(timeout_value))
    if path is None:
        logger.warning("[推送中心][imagegen] 生图任务成功但未取得图片")
    return path


async def generate_image(
    context: Any,
    prompt: str,
    *,
    aspect_ratio: str = DEFAULT_ASPECT_RATIO,
    timeout: int = DEFAULT_TIMEOUT,
    service_hint: str = "",
    umo: Any = None,
) -> str | None:
    """经注入的平台生图服务生成图片，返回本地图片路径；任何失败返回 None。"""
    body = str(prompt or "").strip()
    if not body or context is None:
        return None
    try:
        service = await _resolve_service(context, service_hint)
        if service is None:
            logger.warning("[推送中心][imagegen] 未找到平台生图服务，无法生成图片")
            return None
        return await _generate_with_service(
            service, body, aspect_ratio=aspect_ratio, timeout=timeout, umo=umo
        )
    except Exception as exc:
        logger.warning(f"[推送中心][imagegen] 图片生成失败: {exc}")
        return None


def _discard_awaitable(result: Any) -> None:
    """丢弃同步探测无法等待的可等待对象（关闭协程，避免未 await 告警）。"""
    close = getattr(result, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:
            logger.warning(f"[推送中心][imagegen] 关闭异步探测结果失败: {exc}")


def image_available(context: Any, service_hint: str = "") -> bool:
    """同步廉价探测：当前是否存在可用的平台生图服务（不发起真实调用）。

    判定取 _resolve_service 的保守子集，避免误报可用：
      - 新接口 context.service：仅当 probe 可调用且同步返回真值时视为可用；
        probe 返回可等待对象（异步 probe）时同步上下文无法得到结果，关闭协程后
        按不可用处理并继续尝试其它候选；probe 不存在时不再仅凭 require 可调用
        就返回 True（require 是异步且失败才抛错，同步无法判定）；
      - 旧接口回退（弃用条件见 _resolve_legacy）：插件已注册、已激活且提供
        star_cls.get_service 时按可用处理（与 _resolve_legacy 的静态前提一致）。
    """
    if context is None:
        return False
    try:
        registry = getattr(context, "service", None)
        if registry is not None:
            probe = getattr(registry, "probe", None)
            if callable(probe):
                for provider, service_id in _service_candidates(service_hint):
                    try:
                        result = probe(provider, service_id)
                    except Exception:
                        continue
                    if inspect.isawaitable(result):
                        _discard_awaitable(result)
                        continue
                    if result:
                        return True
        hint = str(service_hint or "").strip()
        plugin_name = hint if hint and "/" not in hint else TARGET_PLUGIN
        names = [plugin_name]
        if TARGET_PLUGIN not in names:
            names.append(TARGET_PLUGIN)
        for name in names:
            meta = _find_star_meta(context, name)
            if meta is None or not getattr(meta, "activated", True):
                continue
            star_cls = getattr(meta, "star_cls", None)
            if star_cls is not None and callable(getattr(star_cls, "get_service", None)):
                return True
        return False
    except Exception:
        return False
