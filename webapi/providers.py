"""Web API：内容源列表 / 配置 / 启停 / 测试发送。"""

from __future__ import annotations

from astrbot.api.web import error_response, json_response, request

from ..hub import audit, settings
from ..hub.subscription import default_params, normalize_params
from ..hub.targets import mask_target, resolve_target
from .common import _web_endpoint


class WebProvidersMixin:
    @_web_endpoint
    async def _web_providers_list(self):
        """内容源列表：启用状态、健康状态、能力标签与描述。"""
        try:
            providers = settings.list_providers(self.registry, self.config)
        except Exception as exc:
            return self._server_error("读取内容源列表失败", exc)
        return json_response({"ok": True, "providers": providers})

    @_web_endpoint
    async def _web_provider_config_get(self):
        """单个内容源配置：ConfigField schema + 当前值（secret 掩码）+ 默认值 + health。"""
        provider, _provider_id, invalid = self._provider_or_error(
            request.query.get("provider_id", "")
        )
        if invalid is not None:
            return invalid
        return json_response(settings.provider_config_payload(provider, self.config))

    @_web_endpoint
    async def _web_provider_config_save(self):
        """保存单个内容源配置：服务端校验、secret 留空保留原值、写审计。"""
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        provider, provider_id, invalid = self._provider_or_error(payload.get("provider_id"))
        if invalid is not None:
            return invalid
        values = payload.get("values")
        if not isinstance(values, dict):
            return error_response("无效的请求数据：values 必须是对象", status_code=400)
        try:
            _final, errors, changed = settings.apply_provider_update(
                self.config, provider, values
            )
        except Exception as exc:
            return self._server_error("保存内容源配置失败", exc)
        if errors:
            return error_response("；".join(errors), status_code=400)
        if changed:
            self._audit_config_change(
                audit.ACTION_PROVIDER_CONFIG_UPDATE,
                provider_id,
                {"fields": changed},
            )
        return json_response(
            {
                "ok": True,
                "provider_id": provider_id,
                "changed": changed,
                "values": settings.provider_values_masked(provider, self.config),
            }
        )

    @_web_endpoint
    async def _web_provider_toggle(self):
        """快速启用 / 停用内容源。"""
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        provider, provider_id, invalid = self._provider_or_error(payload.get("provider_id"))
        if invalid is not None:
            return invalid
        try:
            desc, errors, changed = settings.toggle_provider(
                self.config, provider, payload.get("enabled")
            )
        except Exception as exc:
            return self._server_error("切换内容源状态失败", exc)
        if errors:
            return error_response("；".join(errors), status_code=400)
        if changed:
            self._audit_config_change(
                audit.ACTION_PROVIDER_TOGGLE, provider_id, {"fields": changed}
            )
        return json_response({"ok": True, "provider": desc, "changed": changed})

    @_web_endpoint
    async def _web_provider_test_send(self):
        """向所选会话立即推送一条测试消息（按默认参数生成，不写投递日志）。"""
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        provider, provider_id, invalid = self._provider_or_error(payload.get("provider_id"))
        if invalid is not None:
            return invalid
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            return error_response("无效会话：缺少 umo", status_code=400)
        target, target_error = resolve_target(umo)
        if target is None:
            return error_response(f"无效会话：{target_error}", status_code=400)
        config_values = settings.provider_values(provider, self.config)
        if not config_values.get("enable", True):
            return error_response("内容源已停用，请先启用", status_code=400)
        try:
            params, _key = normalize_params(provider, default_params(provider))
        except Exception:
            params = {}
        frequency, time_hhmm, weekdays = self._provider_default_schedule(
            provider, config_values
        )
        sent = False
        degraded = False
        error = ""
        rendered, build_error = await self._build_and_render(
            provider, params, frequency, time_hhmm, weekdays
        )
        if rendered is None:
            error = build_error
        else:
            result = await self.delivery.send_now(target=target, rendered=rendered)
            sent = bool(result.ok)
            degraded = bool(result.degraded)
            if not sent:
                error = str(result.error or "发送失败")
        audit_umo = mask_target(target)
        self._audit_config_change(
            audit.ACTION_PROVIDER_TEST_SEND,
            provider_id,
            {"umo": audit_umo, "sent": sent, "error": error[:200]},
        )
        return json_response(
            {
                "ok": True,
                "provider_id": provider_id,
                "umo": umo,
                "sent": sent,
                "degraded": degraded,
                "error": error,
            }
        )
