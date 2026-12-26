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

import logging
from typing import Any

try:
    from astrbot.api import logger as _logger
except Exception:  # 离线单测 / 无 AstrBot 环境
    _logger = logging.getLogger(__name__)

_PATCH_FLAG = "_hub_card_frame_patched"
_UNHANDLED_FLAG = "_hub_unhandled_event_patched"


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
