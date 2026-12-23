"""审计日志（audit_log）写入与查询。

写操作必须与业务变更处于同一事务：调用方在自己的 transaction 内调用 record(conn, ...)。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import now_iso

ACTION_SUBSCRIBE = "subscription_create"
ACTION_UPDATE = "subscription_update"
ACTION_DELETE = "subscription_delete"
ACTION_PURGE = "subscription_purge"
ACTION_PAUSE = "subscription_pause"
ACTION_RESUME = "subscription_resume"
ACTION_MERGE = "subscription_merge"
ACTION_RENAME = "subscription_rename"
ACTION_SETTINGS_UPDATE = "settings_update"
ACTION_PROVIDER_CONFIG_UPDATE = "provider_config_update"
ACTION_PROVIDER_TOGGLE = "provider_toggle"
ACTION_PROVIDER_TEST_SEND = "provider_test_send"
ACTION_DELIVERY_RETRY = "delivery_retry"


def record(
    conn: sqlite3.Connection,
    *,
    action: str,
    actor_umo: str | None = None,
    actor_id: str | None = None,
    target: str | None = None,
    detail: Any = None,
    ts: str | None = None,
) -> int:
    """写入一条审计记录并返回自增 id（不自行提交事务）。"""
    if not action:
        raise ValueError("audit action 不能为空")
    detail_json = (
        None if detail is None else json.dumps(detail, ensure_ascii=False, default=str)
    )
    cur = conn.execute(
        "INSERT INTO audit_log (ts, actor_umo, actor_id, action, target, detail_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ts or now_iso(), actor_umo, actor_id, action, target, detail_json),
    )
    return int(cur.lastrowid or 0)


def list_recent(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """按时间倒序返回最近审计记录。"""
    rows = conn.execute(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (int(limit),)
    ).fetchall()
    return [dict(row) for row in rows]
