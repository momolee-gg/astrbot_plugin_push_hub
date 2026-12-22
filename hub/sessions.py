"""会话选择器数据：聚合 AstrBot UMO 发送者与会话别名。

数据来源（由 main 的 Web handler 采集后传入，本模块保持纯函数、便于单测）：
  - AstrBot 数据库的 UMO 发送者记录（context.get_db().get_umo_senders）与会话别名；
  - 本插件 seen_sessions 表（补充历史会话标签）。

会话列表仅服务于黑名单选择，不输出管理员标记。
"""

from __future__ import annotations

from typing import Any


def _platform(umo: str) -> str:
    return umo.split(":", 1)[0] if ":" in umo else umo


def _scope(umo: str) -> str:
    """与 permissions.scope_from_umo 一致：含 :GroupMessage:（不区分大小写）视为群聊。"""
    return "group" if ":groupmessage:" in (umo or "").lower() else "private"


def _alias_label(alias: Any) -> str:
    if alias is None:
        return ""
    for attr in ("user_alias", "auto_name"):
        value = getattr(alias, attr, "")
        if value:
            return str(value)
    if isinstance(alias, dict):
        for key in ("user_alias", "auto_name"):
            if alias.get(key):
                return str(alias[key])
    return ""


def build_sessions(
    sender_records: Any,
    seen_rows: Any = None,
    search: str = "",
) -> list[dict]:
    """聚合会话列表；返回按「名称 + UMO」排序的字典列表。

    每项：umo / platform / scope / label / senders[{sender_id, sender_name}]。
    """
    sessions: dict[str, dict] = {}
    for record in sender_records or []:
        try:
            sender, alias = record
        except (TypeError, ValueError):
            continue
        umo = str(getattr(sender, "umo", "") or "")
        if not umo:
            continue
        entry = sessions.setdefault(umo, {"umo": umo, "alias": "", "senders": []})
        sender_id = str(getattr(sender, "sender_id", "") or "")
        sender_name = str(getattr(sender, "sender_name", "") or "")
        entry["senders"].append(
            {
                "sender_id": sender_id,
                "sender_name": sender_name,
            }
        )
        if not entry["alias"]:
            entry["alias"] = _alias_label(alias)
    for row in seen_rows or []:
        data = row if isinstance(row, dict) else dict(row)
        umo = str(data.get("umo") or "")
        if not umo:
            continue
        entry = sessions.setdefault(umo, {"umo": umo, "alias": "", "senders": []})
        if not entry["alias"] and data.get("label"):
            entry["alias"] = str(data["label"])
    query = str(search or "").strip().lower()
    result: list[dict] = []
    for umo, entry in sessions.items():
        senders = entry["senders"]
        label = entry["alias"] or (senders[0]["sender_name"] if senders else "") or umo
        item = {
            "umo": umo,
            "platform": _platform(umo),
            "scope": _scope(umo),
            "label": label,
            "senders": senders,
        }
        if query:
            haystack = " ".join(
                [
                    umo,
                    label,
                    item["platform"],
                    item["scope"],
                    *[f"{s['sender_id']} {s['sender_name']}" for s in senders],
                ]
            ).lower()
            if query not in haystack:
                continue
        result.append(item)
    result.sort(key=lambda item: (item["label"], item["umo"]))
    return result
