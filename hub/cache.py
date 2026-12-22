"""内容缓存（content_cache）读写：命中 / 写入 / 删除 / 过期清理。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from astrbot.api import logger

from .db import now_iso


class ContentCache:
    """content_cache 表访问；db 缺失时安全降级（get 返回 None、写入为空操作）。"""

    def __init__(self, db: Any = None) -> None:
        self.db = db

    def get(self, content_key: str) -> dict | None:
        if self.db is None or not content_key:
            return None
        rows = self.db.query(
            "SELECT payload_json, expires_at FROM content_cache WHERE content_key = ?",
            (content_key,),
        )
        if not rows:
            return None
        row = rows[0]
        expires_at = row["expires_at"]
        if expires_at and str(expires_at) < now_iso():
            self.delete(content_key)
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            logger.warning(
                f"[推送中心][cache] 内容缓存 payload 非法，已忽略: {content_key}"
            )
            return None
        return payload if isinstance(payload, dict) else None

    def put(
        self,
        content_key: str,
        provider_id: str,
        payload: dict,
        expires_at: str | None = None,
    ) -> None:
        if self.db is None or not content_key:
            return
        payload_json = json.dumps(payload, ensure_ascii=False, default=str)
        self.db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(content_key) DO UPDATE SET "
            "provider_id = excluded.provider_id, "
            "payload_json = excluded.payload_json, "
            "created_at = excluded.created_at, "
            "expires_at = excluded.expires_at",
            (content_key, provider_id, payload_json, now_iso(), expires_at),
        )

    def delete(self, content_key: str) -> None:
        if self.db is None or not content_key:
            return
        self.db.execute("DELETE FROM content_cache WHERE content_key = ?", (content_key,))

    def purge_expired(self, now: str | datetime | None = None) -> int:
        if self.db is None:
            return 0
        if now is None:
            cutoff = now_iso()
        elif isinstance(now, datetime):
            cutoff = now.isoformat(timespec="seconds")
        else:
            cutoff = str(now)
        cursor = self.db.execute(
            "DELETE FROM content_cache WHERE expires_at IS NOT NULL AND expires_at < ?",
            (cutoff,),
        )
        return max(int(cursor.rowcount or 0), 0)
