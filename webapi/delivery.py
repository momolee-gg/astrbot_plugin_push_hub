"""Web API：投递日志查询与手动重试。"""

from __future__ import annotations

import re

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from ..hub import audit, insights
from .common import _image_data_url, _web_endpoint

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class WebDeliveryMixin:
    @_web_endpoint
    async def _web_delivery_logs(self):
        """投递日志（只读）：日期区间 / 内容源 / 状态 / 搜索 + 分页 + 汇总。"""
        date_from = str(request.query.get("date_from", "") or "").strip()
        date_to = str(request.query.get("date_to", "") or "").strip()
        provider_id = str(request.query.get("provider_id", "") or "").strip()
        status = str(request.query.get("status", "all") or "all").strip().lower()
        search = str(request.query.get("search", "") or "").strip()
        if date_from and not _DATE_RE.match(date_from):
            return error_response("日期格式应为 YYYY-MM-DD", status_code=400)
        if date_to and not _DATE_RE.match(date_to):
            return error_response("日期格式应为 YYYY-MM-DD", status_code=400)
        if date_from and date_to and date_from > date_to:
            return error_response("开始日期不能晚于结束日期", status_code=400)
        if status not in ("all", "sent", "failed", "pending"):
            return error_response("无效的状态筛选", status_code=400)
        page = self._query_int(request.query.get("page", 1), 1)
        page_size = self._query_int(request.query.get("page_size", 20), 20)
        include_image = str(
            request.query.get("include_image", "") or ""
        ).strip().lower() in (
            "1",
            "true",
        )
        try:
            result = insights.query_delivery_logs(
                self.db,
                self.registry,
                date_from=date_from,
                date_to=date_to,
                provider_id=provider_id,
                status=status,
                search=search,
                page=page,
                page_size=page_size,
            )
        except Exception as exc:
            return self._server_error("读取投递日志失败", exc)
        logs = result.get("logs")
        if isinstance(logs, list):
            for entry in logs:
                if not isinstance(entry, dict):
                    continue
                image_path = entry.pop("content_image_path", "")
                entry["content_image"] = (
                    _image_data_url(str(image_path or "")) if include_image else ""
                )
        return json_response({"ok": True, **result})

    @_web_endpoint
    async def _web_delivery_log_image(self):
        """单条投递日志的图片快照（按需拉取）：GET ?id=<日志id>。"""
        raw_id = request.query.get("id")
        if raw_id is None or str(raw_id).strip() == "":
            raw_id = request.query.get("log_id")
        raw_text = str(raw_id if raw_id is not None else "").strip()
        if not re.fullmatch(r"[0-9]+", raw_text):
            return error_response("缺少有效的日志 id", status_code=400)
        log_id = int(raw_text)
        try:
            rows = self.db.query(
                "SELECT dl.*, cc.payload_json AS cache_payload_json "
                "FROM delivery_log dl "
                "LEFT JOIN content_cache cc ON cc.content_key = dl.content_key "
                "WHERE dl.id = ?",
                (log_id,),
            )
        except Exception as exc:
            return self._server_error("读取投递日志图片失败", exc)
        if not rows:
            return error_response("记录不存在", status_code=404)
        try:
            fields = insights._delivery_content_fields(rows[0])
        except Exception as exc:
            return self._server_error("读取投递日志图片失败", exc)
        image_path = str(fields.get("content_image_path") or "")
        return json_response(
            {
                "ok": True,
                "id": log_id,
                "content_image": _image_data_url(image_path),
            }
        )

    @_web_endpoint
    async def _web_delivery_retry(self):
        """手动重试单条失败投递：立即执行一次投递并写审计。"""
        payload, invalid = await self._read_json_object("缺少有效的日志 id")
        if invalid is not None:
            return invalid
        raw_id = payload.get("id")
        if raw_id is None:
            raw_id = payload.get("log_id")
        if not self._is_int(raw_id):
            return error_response("缺少有效的日志 id", status_code=400)
        log_id = raw_id
        rows = self.db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))
        provider_id = str(rows[0]["provider_id"] or "") if rows else ""
        try:
            result = await self.scheduler.retry_log(log_id)
        except Exception as exc:
            logger.error(f"[推送中心][web] 手动重试投递失败 log_id={log_id}: {exc}")
            return error_response("操作失败", status_code=500)
        code = result.get("code")
        if code == 404:
            return error_response(str(result.get("error") or "记录不存在"), status_code=404)
        if code == 400:
            return error_response(str(result.get("error") or "无法重试"), status_code=400)
        sent = bool(result.get("sent"))
        error_text = str(result.get("error") or "")
        self._audit_config_change(
            audit.ACTION_DELIVERY_RETRY,
            f"log:{log_id}",
            {
                "provider_id": provider_id,
                "sent": sent,
                "error": error_text[:200],
            },
        )
        return json_response(
            {
                "ok": True,
                "id": log_id,
                "sent": sent,
                "status": str(result.get("status") or ""),
                "attempts": int(result.get("attempts") or 0),
                "error": error_text,
            }
        )
