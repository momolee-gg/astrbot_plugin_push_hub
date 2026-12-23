"""会话选择器数据：聚合 AstrBot UMO 发送者与会话别名。

数据来源（由 main 的 Web handler 采集后传入，本模块保持纯函数、便于单测）：
  - AstrBot 数据库的 UMO 发送者记录（context.get_db().get_umo_senders）与会话别名；
  - 本插件 seen_sessions 表（补充历史会话标签）。

会话列表仅服务于黑名单选择，不输出管理员标记。
"""

from __future__ import annotations

import re
from typing import Any

from .permissions import scope_from_umo


def _platform(umo: str) -> str:
    return umo.split(":", 1)[0] if ":" in umo else umo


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
    alias_records: Any = None,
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
    # UMO 级别名表（get_umo_aliases 按 UMO 精确返回，不受 sender 去重影响）
    for alias in alias_records or []:
        try:
            if isinstance(alias, dict):
                umo = str(alias.get("umo") or "").strip()
            else:
                umo = str(getattr(alias, "umo", "") or "").strip()
            label = _alias_label(alias).strip()
        except Exception:
            continue
        if not umo or not label:
            continue
        entry = sessions.setdefault(umo, {"umo": umo, "alias": "", "senders": []})
        if not _is_id_like(label, umo):
            entry["alias"] = label
    query = str(search or "").strip().lower()
    result: list[dict] = []
    for umo, entry in sessions.items():
        senders = entry["senders"]
        label = entry["alias"] or (senders[0]["sender_name"] if senders else "") or umo
        item = {
            "umo": umo,
            "platform": _platform(umo),
            "scope": scope_from_umo(umo),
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


_MAX_SESSION_MEMBERS = 8
_ID_LIKE_RE = re.compile(r"(?:ou|oc|cli|om|on|chat|user|group)_[0-9a-z]+", re.I)


def _is_id_like(value: str, umo: str) -> bool:
    """名称是否只是 ID 片段（如 `ou_fd57d`）：这类值不能当会话名或成员名展示。"""
    text = str(value or "").strip()
    if not text:
        return True
    lowered = text.lower()
    if lowered in umo.lower():
        return True
    if _ID_LIKE_RE.fullmatch(lowered):
        return True
    return lowered.isdigit()


def resolve_session_names(
    sender_records: Any,
    seen_rows: Any = None,
    alias_records: Any = None,
) -> dict[str, dict]:
    """解析会话显示名（纯函数、容错）：{umo: {name, source, members, member_count, scope}}。

    名称优先级（subscriptions.display_name 由调用方按最高优先级覆盖，不在此处理）：
      1. 群聊：seen_sessions.group_name；
      2. 群聊 / 私聊：会话别名（user_alias / auto_name，来自 sender_records 与 alias_records）；
      3. 仅私聊：UMO 发送者 sender_name，其次 seen_sessions.label；
      4. 群聊均缺失时名称为空（不拿成员昵称当群名，避免误导）。
    alias_records 为 AstrBot get_umo_aliases 返回的按 UMO 别名行，用于补齐
    get_umo_senders 按发送者去重后缺失的其他会话（如同一发送者的多个群）。
    members 为去重后的成员昵称（sender_name，可再补 seen_sessions.label），列表截断到前 8 个，
    member_count 为去重后的成员总数。损坏 / 缺字段 / 空 umo 的记录一律跳过。
    """
    entries: dict[str, dict] = {}

    def ensure(umo: str) -> dict:
        entry = entries.get(umo)
        if entry is None:
            entry = {
                "alias": "",
                "sender_names": [],
                "seen_label": "",
                "group_name": "",
            }
            entries[umo] = entry
        return entry

    for record in sender_records or []:
        try:
            sender, alias = record
            umo = str(getattr(sender, "umo", "") or "").strip()
        except Exception:
            continue
        if not umo:
            continue
        entry = ensure(umo)
        try:
            sender_name = str(getattr(sender, "sender_name", "") or "").strip()
        except Exception:
            sender_name = ""
        if (
            sender_name
            and not _is_id_like(sender_name, umo)
            and sender_name not in entry["sender_names"]
        ):
            entry["sender_names"].append(sender_name)
        if not entry["alias"]:
            try:
                alias_text = _alias_label(alias).strip()
            except Exception:
                alias_text = ""
            entry["alias"] = "" if _is_id_like(alias_text, umo) else alias_text

    for alias in alias_records or []:
        try:
            if isinstance(alias, dict):
                umo = str(alias.get("umo") or "").strip()
            else:
                umo = str(getattr(alias, "umo", "") or "").strip()
            alias_text = _alias_label(alias).strip()
        except Exception:
            continue
        if not umo or not alias_text:
            continue
        entry = ensure(umo)
        if not _is_id_like(alias_text, umo):
            entry["alias"] = alias_text

    for row in seen_rows or []:
        try:
            data = row if isinstance(row, dict) else dict(row)
            umo = str(data.get("umo") or "").strip()
        except Exception:
            continue
        if not umo:
            continue
        entry = ensure(umo)
        try:
            label = str(data.get("label") or "").strip()
            group_name = str(data.get("group_name") or "").strip()
        except Exception:
            label, group_name = "", ""
        if label and not _is_id_like(label, umo) and not entry["seen_label"]:
            entry["seen_label"] = label
        if group_name and not _is_id_like(group_name, umo) and not entry["group_name"]:
            entry["group_name"] = group_name

    result: dict[str, dict] = {}
    for umo, entry in entries.items():
        scope = scope_from_umo(umo)
        members: list[str] = list(entry["sender_names"])
        if entry["seen_label"] and entry["seen_label"] not in members:
            members.append(entry["seen_label"])
        alias = entry["alias"]
        if scope == "group":
            if entry["group_name"]:
                name, source = entry["group_name"], "group"
            elif alias:
                name, source = alias, "alias"
            else:
                name, source = "", ""
        elif alias:
            name, source = alias, "alias"
        elif entry["sender_names"]:
            name, source = entry["sender_names"][0], "sender"
        elif entry["seen_label"]:
            name, source = entry["seen_label"], "sender"
        else:
            name, source = "", ""
        result[umo] = {
            "name": name,
            "source": source,
            "members": members[:_MAX_SESSION_MEMBERS],
            "member_count": len(members),
            "scope": scope,
        }
    return result
