"""Web API 公共件：关停栅栏、JSON 读取、错误响应、图片 data URI 等。"""

from __future__ import annotations

import base64
import functools
import os
from typing import Any

from astrbot.api import logger
from astrbot.api.web import error_response, request

from ..hub import audit
from ..hub.permissions import Actor

# db.close() 后 Web API 入口统一返回的错误说明
CLOSED_ERROR_MESSAGE = "插件已停止，无法处理请求"
# 投递日志图片快照：内联为 data URL 的大小上限与支持的扩展名（其余按 image/png 处理）
LOG_IMAGE_MAX_BYTES = 512 * 1024
LOG_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _read_data_uri(path: str, *, max_bytes: int, mime: str = "") -> str:
    """把本地文件转成 data URI；不存在 / 为空 / 超限 / 读取失败返回空字符串。"""
    if not path:
        return ""
    try:
        if not os.path.isfile(path):
            return ""
        size = os.path.getsize(path)
        if size <= 0 or size > max_bytes:
            return ""
        with open(path, "rb") as fp:
            data = fp.read(max_bytes + 1)
    except OSError:
        return ""
    if not data or len(data) > max_bytes:
        return ""
    resolved_mime = mime or LOG_IMAGE_MIME_TYPES.get(
        os.path.splitext(path)[1].lower(), "image/png"
    )
    return f"data:{resolved_mime};base64,{base64.b64encode(data).decode('ascii')}"


def _image_data_url(path: str) -> str:
    """投递日志图片快照 data URL（不存在 / 超限 / 读取失败返回空字符串）。"""
    return _read_data_uri(path, max_bytes=LOG_IMAGE_MAX_BYTES)


def _web_endpoint(fn):
    """Web API 入口装饰：db.close() 后（_closed）拒绝在途/后续请求，返回 503。"""

    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        if getattr(self, "_closed", False):
            return error_response(CLOSED_ERROR_MESSAGE, status_code=503)
        return await fn(self, *args, **kwargs)

    return wrapper


class WebApiCommonMixin:
    def _audit_config_change(self, action: str, target: str, detail: dict) -> None:
        actor_id = getattr(request, "username", None)
        try:
            with self.db.transaction() as conn:
                audit.record(
                    conn,
                    action=action,
                    actor_id=actor_id,
                    target=target,
                    detail=detail,
                )
        except Exception as exc:
            logger.warning(f"[推送中心][audit] 写入配置审计失败: {exc}")

    @staticmethod
    async def _read_json_object(invalid_message: str = "无效的请求数据"):
        """读取 JSON 请求体并要求为对象；失败返回 (None, 400 响应)。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return None, error_response(invalid_message, status_code=400)
        return payload, None

    def _provider_or_error(
        self, raw_provider_id: Any, missing_message: str = "缺少 provider_id"
    ):
        """解析内容源 id；返回 (provider, provider_id, 错误响应)。"""
        provider_id = str(raw_provider_id or "").strip()
        if not provider_id:
            return None, "", error_response(missing_message, status_code=400)
        provider = self.registry.get(provider_id)
        if provider is None:
            return (
                None,
                provider_id,
                error_response(f"内容源不存在: {provider_id}", status_code=404),
            )
        return provider, provider_id, None

    @staticmethod
    def _server_error(message: str, exc: BaseException):
        """Web API 500 统一出口：记 error 日志并返回固定错误说明。"""
        logger.error(f"[推送中心][web] {message}: {exc}")
        return error_response(message, status_code=500)

    @staticmethod
    def _is_int(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    @classmethod
    def _parse_int_list(cls, raw: Any) -> list[int] | None:
        if not isinstance(raw, list) or not raw:
            return None
        if not all(cls._is_int(entry) for entry in raw):
            return None
        return list(raw)

    @staticmethod
    def _query_int(value: Any, default: int) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _web_actor(subscription: Any, username: Any) -> Actor:
        umo = (
            str(getattr(subscription, "umo", None) or "[webui]")
            if subscription is not None
            else "[webui]"
        )
        scope = (
            str(getattr(subscription, "scope", None) or "group")
            if subscription is not None
            else "group"
        )
        return Actor(umo=umo, sender_id=str(username or "webui"), scope=scope)

    def _web_batch_actor(self, item_ids: list[int]) -> Actor:
        username = getattr(request, "username", None)
        for item_id in item_ids:
            item = self.service.get_item(item_id)
            if item is None or item.cancelled_at:
                continue
            subscription = self.service.get_subscription(item.subscription_id)
            return self._web_actor(subscription, username)
        return self._web_actor(None, username)

    def _web_purge_actor(self, item_ids: list[int]) -> Actor:
        """物理删除的审计操作者：取第一个存在的项（含已退订项）所属订阅主体。"""
        username = getattr(request, "username", None)
        for item_id in item_ids:
            item = self.service.get_item(item_id)
            if item is None:
                continue
            subscription = self.service.get_subscription(item.subscription_id)
            return self._web_actor(subscription, username)
        return self._web_actor(None, username)
