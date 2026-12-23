"""飞书群管理判定探针。

优先读取 AstrBot 飞书适配器在提交消息事件前写入的群信息（message_obj.group）；
按钮回调等事件不带群信息时，改用事件自带的 get_group() 按需查询（复用适配器
自身的群信息缓存与超时保护），本模块不自行缓存、不新增配置项。
"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import logger

from .models import PLATFORM_LARK

_ENRICH_TIMEOUT = 3.0


def _extract_id(value: Any) -> str:
    """兼容 str / dict / 对象属性形态的飞书 ID 取值。

    适配器可能返回字符串 open_id，也可能返回 {open_id: ...} 或带属性
    open_id / user_id / sender_id 的对象；统一取出字符串 ID，无法识别返回空串。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("open_id", "user_id", "sender_id"):
            raw = value.get(key)
            if raw:
                return str(raw).strip()
        return str(value).strip()
    for attr in ("open_id", "user_id", "sender_id"):
        raw = getattr(value, attr, None)
        if raw:
            return str(raw).strip()
    return str(value).strip()


def _group_roles(group: Any) -> tuple[str, list[str]]:
    """从群对象取出 (群主 open_id, 群管理员 open_id 列表)。"""
    owner = _extract_id(getattr(group, "group_owner", None))
    admins = getattr(group, "group_admins", None) or []
    if isinstance(admins, (str, dict)):
        admins = [admins]
    admin_ids = [sid for item in admins if (sid := _extract_id(item))]
    return owner, admin_ids


async def _enrich_group(event: Any) -> Any | None:
    """事件未带群主/管理员时，按需查询群信息；不可用或失败返回 None。"""
    getter = getattr(event, "get_group", None)
    if not callable(getter):
        return None
    try:
        return await asyncio.wait_for(getter(), timeout=_ENRICH_TIMEOUT)
    except Exception as exc:
        logger.debug(f"[推送中心][lark_probe] 按需查询群信息失败: {exc}")
        return None


class LarkGroupAdminProbe:
    """从事件携带（或按需查询）的飞书群信息判定发送人是否为群主 / 群管理员。"""

    async def is_group_admin(self, event: Any) -> bool | None:
        try:
            platform_fn = getattr(event, "get_platform_name", None)
            platform = str(platform_fn() or "") if callable(platform_fn) else ""
            if platform.strip().lower() != PLATFORM_LARK:
                return None
            message_obj = getattr(event, "message_obj", None)
            group = getattr(message_obj, "group", None) if message_obj is not None else None
            owner, admin_ids = _group_roles(group) if group is not None else ("", [])
            if not owner and not admin_ids:
                enriched = await _enrich_group(event)
                if enriched is not None:
                    owner, admin_ids = _group_roles(enriched)
            if not owner and not admin_ids:
                return None
            sender_fn = getattr(event, "get_sender_id", None)
            sender = _extract_id(sender_fn()) if callable(sender_fn) else ""
            if not sender:
                return False
            if owner and sender == owner:
                return True
            return sender in admin_ids
        except Exception as exc:
            logger.debug(f"[推送中心][lark_probe] 群管理判定异常，按不可用处理: {exc}")
            return None
