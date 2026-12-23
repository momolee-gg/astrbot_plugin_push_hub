"""Web API：会话选择器数据。"""

from __future__ import annotations

from astrbot.api import logger
from astrbot.api.web import json_response, request

from ..hub.sessions import build_sessions
from .common import _web_endpoint


class WebSessionsMixin:
    @_web_endpoint
    async def _web_sessions_list(self):
        """会话选择器数据：活跃 UMO + 发送者（供会话黑名单选择）。"""
        search = str(request.query.get("search", "") or "").strip()
        raw_limit = request.query.get("limit", "200")
        try:
            limit = max(1, min(int(raw_limit), 500))
        except (TypeError, ValueError):
            limit = 200
        records: list = []
        db = None
        try:
            db = self.context.get_db()
        except Exception as exc:
            logger.warning(f"[推送中心][sessions] 获取 AstrBot 数据库失败: {exc}")
        if db is not None and hasattr(db, "get_umo_senders"):
            try:
                records = await db.get_umo_senders(search, limit)
            except Exception as exc:
                logger.warning(f"[推送中心][sessions] 读取 UMO 发送者失败: {exc}")
                records = []
        alias_records: list = []
        if db is not None and hasattr(db, "get_umo_aliases"):
            try:
                alias_records = list(await db.get_umo_aliases() or [])
            except Exception as exc:
                logger.warning(f"[推送中心][sessions] 读取 UMO 别名失败: {exc}")
                alias_records = []
        seen_rows: list = []
        try:
            seen_rows = [
                dict(row)
                for row in self.db.query(
                    "SELECT umo, label, kind FROM seen_sessions "
                    "ORDER BY last_seen DESC LIMIT ?",
                    (limit,),
                )
            ]
        except Exception as exc:
            logger.warning(f"[推送中心][sessions] 读取 seen_sessions 失败: {exc}")
        sessions = build_sessions(records, seen_rows, search, alias_records=alias_records)
        return json_response(
            {
                "ok": True,
                "sessions": sessions,
                "search": search,
            }
        )
