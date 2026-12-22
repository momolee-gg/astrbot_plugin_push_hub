"""平台公共生图能力（hub 内核）。

职责边界：
  - 经平台注入的生图服务（astrbot_plugin_gemini_image_generation）生成图片；
  - 服务解析优先 context.service.probe/require，回退旧 API
    （get_registered_star / get_all_stars → star_cls.get_service(api_version=1)）；
  - 结果优先复制 image_paths 本地文件，否则经 hub.netguard.guarded_request 下载
    image_urls（仅 https、最多 3 次重定向、校验最小字节数）；
  - 任何失败返回 None 并记 warning，不抛错。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import tempfile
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


def _poster_target_path() -> str:
    out_dir = os.path.join(tempfile.gettempdir(), POSTER_DIR_NAME)
    os.makedirs(out_dir, exist_ok=True)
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
        "aspect_ratio": str(aspect_ratio or "3:4"),
        "use_rate_limit": False,
        "umo": umo,
    }


def _coerce_timeout(timeout: Any) -> int:
    try:
        value = int(float(timeout))
    except (TypeError, ValueError):
        return 120
    return value if value > 0 else 120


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
    wait_timeout = float(timeout_value) + 2.0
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
    aspect_ratio: str = "3:4",
    timeout: int = 120,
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


def image_available(context: Any, service_hint: str = "") -> bool:
    """同步廉价探测：当前是否存在可用的平台生图服务（不发起真实调用）。"""
    if context is None:
        return False
    try:
        registry = getattr(context, "service", None)
        if registry is not None:
            probe = getattr(registry, "probe", None)
            require = getattr(registry, "require", None)
            if callable(probe):
                for provider, service_id in _service_candidates(service_hint):
                    try:
                        result = probe(provider, service_id)
                    except Exception:
                        continue
                    if inspect.isawaitable(result):
                        close = getattr(result, "close", None)
                        if callable(close):
                            try:
                                close()
                            except Exception:
                                pass
                        return True
                    if result:
                        return True
            elif callable(require):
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
