"""Web API：统计概览。"""

from __future__ import annotations

from astrbot.api.web import json_response, request

from ..hub import insights
from .common import _web_endpoint


class WebStatsMixin:
    @_web_endpoint
    async def _web_stats_overview(self):
        """统计概览（只读）：总量 / 内容源 / 近 N 天趋势 / 错误 / 最近失败。"""
        days = self._query_int(request.query.get("days", 7), 7)
        days = max(1, min(days, 30))
        try:
            result = insights.overview_stats(
                self.db, self.registry, days=days, prefs=self.prefs
            )
        except Exception as exc:
            return self._server_error("读取统计概览失败", exc)
        return json_response({"ok": True, **result})
