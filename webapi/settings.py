"""Web API：平台设置读取 / 保存。"""

from __future__ import annotations

from astrbot.api.web import error_response, json_response

from ..hub import audit, settings
from .common import _web_endpoint


class WebSettingsMixin:
    @_web_endpoint
    async def _web_settings_get(self):
        """平台设置读取：字段元信息 + 当前 hub.* 值（含平台下拉候选）。"""
        return json_response(settings.hub_payload(self.prefs, self.platform_options))

    @_web_endpoint
    async def _web_settings_save(self):
        """平台设置保存：校验失败返回 400，成功热更新 Prefs 并写审计。"""
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        values = payload.get("values", payload)
        try:
            new_prefs, errors, changed = settings.apply_hub_update(
                self.config, values, self.platform_options
            )
        except Exception as exc:
            return self._server_error("保存平台设置失败", exc)
        if errors:
            return error_response("；".join(errors), status_code=400)
        assert new_prefs is not None
        self.prefs = new_prefs
        self.guard.prefs = new_prefs
        self.renderer.image_settings = new_prefs.image_settings()
        self.delivery.prefs = new_prefs
        self.service.prefs = new_prefs
        self.flow.prefs = new_prefs
        self.commands.prefs = new_prefs
        self.scheduler.prefs = new_prefs
        if changed:
            self._audit_config_change(
                audit.ACTION_SETTINGS_UPDATE, "hub", {"fields": changed}
            )
        return json_response(
            {"ok": True, "values": new_prefs.hub_values(), "changed": changed}
        )
