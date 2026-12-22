"""飞书群管理判定探针。

优先读取 AstrBot 飞书适配器在提交消息事件前写入的群信息（message_obj.group）；
按钮回调等事件不带群信息时，改用事件自带的 get_group() 按需查询（复用适配器
自身的群信息缓存与超时保护），本模块不自行缓存、不新增配置项。
"""

from __future__ import annotations

import asyncio
from typing import Any

_ENRICH_TIMEOUT = 3.0


def _group_roles(group: Any) -> tuple[str, list[str]]:
    """从群对象取出 (群主 open_id, 群管理员 open_id 列表)。"""
    owner_raw = getattr(group, "group_owner", None)
    owner = str(owner_raw).strip() if owner_raw else ""
    admins = getattr(group, "group_admins", None) or []
    admin_ids = [str(item).strip() for item in admins if item]
    return owner, admin_ids


async def _enrich_group(event: Any) -> Any | None:
    """事件未带群主/管理员时，按需查询群信息；不可用或失败返回 None。"""
    getter = getattr(event, "get_group", None)
    if not callable(getter):
        return None
    try:
        return await asyncio.wait_for(getter(), timeout=_ENRICH_TIMEOUT)
    except Exception:
        return None


class LarkGroupAdminProbe:
    """从事件携带（或按需查询）的飞书群信息判定发送人是否为群主 / 群管理员。"""

    async def is_group_admin(self, event: Any) -> bool | None:
        try:
            platform_fn = getattr(event, "get_platform_name", None)
            platform = str(platform_fn() or "") if callable(platform_fn) else ""
            if platform.strip().lower() != "lark":
                return None
            message_obj = getattr(event, "message_obj", None)
            group = (
                getattr(message_obj, "group", None) if message_obj is not None else None
            )
            owner, admin_ids = _group_roles(group) if group is not None else ("", [])
            if not owner and not admin_ids:
                enriched = await _enrich_group(event)
                if enriched is not None:
                    owner, admin_ids = _group_roles(enriched)
            if not owner and not admin_ids:
                return None
            sender_fn = getattr(event, "get_sender_id", None)
            sender = str(sender_fn() or "").strip() if callable(sender_fn) else ""
            if not sender:
                return False
            if owner and sender == owner:
                return True
            return sender in admin_ids
        except Exception:
            return None
