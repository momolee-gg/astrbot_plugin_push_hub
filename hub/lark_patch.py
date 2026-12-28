"""lark-oapi WebSocket 客户端 CARD 帧兼容补丁。

lark-oapi 1.7.5 的 ``lark_oapi.ws.client.Client._handle_data_frame`` 对
``MessageType.CARD`` 数据帧直接 return，导致长连接（socket）模式下飞书
``card.action.trigger`` 卡片回调被静默丢弃：用户点击卡片按钮后事件到不了
AstrBot，客户端等待回调超时并提示「操作太频繁了，请稍后重试」。

这里补丁的做法与上游修复（larksuite/oapi-sdk-python#177）等价：让
``MessageType("card")`` 解析为 ``EVENT`` 成员，SDK 现有分发逻辑就会把
卡片回调交给事件处理器（AstrBot 已注册 ``card.action.trigger``），并按
原请求头（type=card）回写响应帧。

- 只依赖 lark_oapi 的 MessageType 枚举，未安装 / 结构变化时静默跳过；
- 标记在类上，重复调用（热重载）不会重复处理。
"""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Any

try:
    from astrbot.api import logger as _logger
except Exception:  # 离线单测 / 无 AstrBot 环境
    _logger = logging.getLogger(__name__)

_PATCH_FLAG = "_hub_card_frame_patched"
_UNHANDLED_FLAG = "_hub_unhandled_event_patched"
_FORM_VALUE_PATCH_FLAG = "_hub_form_value_bridge_patched"
# 只在当前卡片回调处理链路（convert_card_action → decode）内暂存表单值
_FORM_VALUE_CTX: ContextVar[dict[str, Any] | None] = ContextVar(
    "push_hub_lark_form_value", default=None
)


def patch_unhandled_events(dispatcher_cls: Any = None) -> bool:
    """对未注册处理器的事件（如表情回应）返回成功并记录，停止飞书重试。

    lark-oapi 的 EVENT 分发遇到没有注册处理器的 event_type 会抛
    ``processor not found``，WS 客户端随之回 500，飞书会每隔约 15 秒重试
    同一条事件。这里对这类事件打印一条日志后返回 None（即 ACK 成功）。
    """
    if dispatcher_cls is None:
        return False
    if getattr(dispatcher_cls, _UNHANDLED_FLAG, False):
        return True
    original = getattr(dispatcher_cls, "_do_without_validation", None)
    if not callable(original):
        return False

    def _patched(self: Any, payload: Any) -> Any:
        try:
            return original(self, payload)
        except Exception as exc:
            if "processor not found" not in str(exc):
                raise
            try:
                text = (
                    payload.decode("utf-8", "replace")
                    if isinstance(payload, (bytes, bytearray))
                    else str(payload)
                )
                _logger.info(
                    f"[推送中心][lark] 忽略未注册事件并返回成功: {text[:500]}"
                )
            except Exception:
                pass
            return None

    try:
        dispatcher_cls._do_without_validation = _patched
        setattr(dispatcher_cls, _UNHANDLED_FLAG, True)
    except Exception:
        return False
    return True


def patch_client_class(client_cls: Any, message_type_cls: Any = None) -> bool:
    """让 ws.Client 把 CARD 数据帧走 EVENT 分支；返回是否已生效（幂等）。"""
    if client_cls is None:
        return False
    if getattr(client_cls, _PATCH_FLAG, False):
        return True
    if not callable(getattr(client_cls, "_handle_data_frame", None)):
        return False
    if message_type_cls is None:
        return False
    try:
        mapping = getattr(message_type_cls, "_value2member_map_", None)
        if not isinstance(mapping, dict):
            return False
        card = getattr(message_type_cls, "CARD", None)
        event = getattr(message_type_cls, "EVENT", None)
        if card is None or event is None:
            return False
        mapping[card.value] = event
        setattr(client_cls, _PATCH_FLAG, True)
    except Exception:
        return False
    return True


def install() -> bool:
    """在当前运行环境中安装补丁；lark_oapi 不可用时返回 False。"""
    try:
        from lark_oapi.ws import client as ws_client
        from lark_oapi.ws.enum import MessageType
        from lark_oapi.event.dispatcher_handler import EventDispatcherHandler

        ok = patch_client_class(getattr(ws_client, "Client", None), MessageType)
        try:
            patch_unhandled_events(EventDispatcherHandler)
        except Exception:
            pass
    except Exception:
        return False
    if ok:
        _logger.info("[推送中心][lark] 已启用卡片回调 CARD 帧兼容补丁")
    return ok


def _callback_to_dict(callback: Any) -> dict[str, Any] | None:
    """把飞书卡片回调（SDK 对象或 dict）转换为 dict，失败返回 None。"""
    if isinstance(callback, dict):
        return callback
    try:
        import lark_oapi

        marshal = getattr(getattr(lark_oapi, "JSON", None), "marshal", None)
        if callable(marshal):
            data = json.loads(marshal(callback))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    try:
        # lark_oapi 不可用或结构变化时的兜底：尝试直接读取事件对象字段
        event = getattr(callback, "event", None)
        action = getattr(event, "action", None)
        form_value = getattr(action, "form_value", None)
        if isinstance(form_value, dict):
            return {"event": {"action": {"form_value": form_value}}}
    except Exception:
        pass
    return None


def _extract_form_value(callback: Any) -> dict[str, Any] | None:
    """读取 card.action.trigger 回调里的 event.action.form_value。"""
    data = _callback_to_dict(callback)
    if not isinstance(data, dict):
        return None
    event = data.get("event")
    if not isinstance(event, dict):
        return None
    action = event.get("action")
    if not isinstance(action, dict):
        return None
    form_value = action.get("form_value")
    return form_value if isinstance(form_value, dict) else None


def _find_adapter_class(adapter_module: Any) -> Any:
    """在 lark_adapter 模块中查找实现了 convert_card_action 的适配器类。"""
    try:
        for value in vars(adapter_module).values():
            if isinstance(value, type) and callable(
                getattr(value, "convert_card_action", None)
            ):
                return value
    except Exception:
        pass
    return None


def patch_form_value_bridge(
    adapter_cls: Any = None, adapter_module: Any = None
) -> bool:
    """把飞书卡片表单 form_value 并入按钮回调 data（幂等）。

    AstrBot 的 ``LarkPlatformAdapter.convert_card_action`` 只读取
    ``action.value``，丢弃 ``action.form_value``；这里在回调处理期间用
    ``ContextVar`` 暂存表单值，并包装 ``lark_adapter`` 模块级
    ``decode_button_callback_async``，把表单值以 ``__form__`` 键合入
    解码出的按钮 data（返回新 dict，不修改原 data）。

    依赖缺失、导入失败或结构变化时返回 False，不抛异常。
    """
    try:
        if adapter_module is None:
            from astrbot.core.platform.sources.lark import lark_adapter as adapter_module
        if adapter_cls is None:
            adapter_cls = _find_adapter_class(adapter_module)
        if adapter_cls is None:
            return False
        if getattr(adapter_cls, _FORM_VALUE_PATCH_FLAG, False):
            return True
        original_convert = getattr(adapter_cls, "convert_card_action", None)
        original_decode = getattr(adapter_module, "decode_button_callback_async", None)
        if not callable(original_convert) or not callable(original_decode):
            return False

        async def _patched_convert(self: Any, callback: Any) -> Any:
            form_value = _extract_form_value(callback)
            token = None
            if isinstance(form_value, dict):
                token = _FORM_VALUE_CTX.set(form_value)
            try:
                return await original_convert(self, callback)
            finally:
                if token is not None:
                    _FORM_VALUE_CTX.reset(token)

        async def _patched_decode(payload: Any, *args: Any, **kwargs: Any) -> Any:
            action_id, data = await original_decode(payload, *args, **kwargs)
            form_value = _FORM_VALUE_CTX.get()
            if isinstance(form_value, dict) and isinstance(data, dict):
                return action_id, {**data, "__form__": form_value}
            return action_id, data

        adapter_module.decode_button_callback_async = _patched_decode
        adapter_cls.convert_card_action = _patched_convert
        setattr(adapter_cls, _FORM_VALUE_PATCH_FLAG, True)
        return True
    except Exception as exc:
        _logger.warning(f"[推送中心][lark] 安装表单值回调补丁失败，已跳过: {exc}")
        return False


def install_form_value_bridge() -> bool:
    """在当前运行环境中安装 form_value 透传补丁；适配器不可用时安全跳过。"""
    try:
        from astrbot.core.platform.sources.lark import lark_adapter

        ok = patch_form_value_bridge(adapter_module=lark_adapter)
    except Exception as exc:
        _logger.info(f"[推送中心][lark] 未安装表单值回调补丁（跳过）: {exc}")
        return False
    if ok:
        _logger.info("[推送中心][lark] 已启用飞书卡片表单 form_value 透传补丁")
    return ok
