"""指令 / 按钮 / Web API 共用的事件与推送助手。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Plain

from ..hub import settings
from ..hub.config import Prefs, normalize_hhmm
from ..hub.db import now_iso
from ..hub.models import FREQUENCIES
from ..hub.permissions import Actor, is_blocked, scope_from_umo
from ..hub.provider import BuildContext
from ..hub.state import ProviderState, ensure_provider_data_dir
from ..hub.subscription import default_params, normalize_params
from ..hub.targets import resolve_target

DEFAULT_FREQUENCY = "daily"
DEFAULT_TIME_HHMM = "08:00"


def _extract_group_name(event: Any) -> str:
    """尽力从事件群对象提取群名（属性 / 字典键 group_name → name → title）。

    取不到或字段异常一律返回空串，不影响其他会话记录逻辑。
    """
    try:
        group = getattr(getattr(event, "message_obj", None), "group", None)
    except Exception:
        return ""
    if group is None:
        return ""
    for key in ("group_name", "name", "title"):
        try:
            if isinstance(group, dict):
                value = group.get(key)
            else:
                value = getattr(group, key, None)
                if value is None and hasattr(group, "get"):
                    value = group.get(key)
        except Exception:
            value = None
        if value:
            text = str(value).strip()
            if text:
                return text
    return ""


class HandlerCommonMixin:
    def _touch_seen_session(self, event: AstrMessageEvent) -> None:
        """记录会话到 seen_sessions（失败只记 warning，不影响指令执行）。"""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            if not umo:
                return
            label = ""
            name_getter = getattr(event, "get_sender_name", None)
            if callable(name_getter):
                try:
                    label = str(name_getter() or "").strip()
                except Exception:
                    label = ""
            if not label:
                id_getter = getattr(event, "get_sender_id", None)
                if callable(id_getter):
                    try:
                        label = str(id_getter() or "").strip()
                    except Exception:
                        label = ""
            kind = scope_from_umo(umo)
            group_name = _extract_group_name(event) if kind == "group" else ""
            now = now_iso()
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO seen_sessions "
                    "(umo, label, kind, group_name, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(umo) DO UPDATE SET "
                    "label = CASE WHEN excluded.label != '' THEN excluded.label "
                    "ELSE seen_sessions.label END, "
                    "kind = excluded.kind, "
                    "group_name = CASE WHEN excluded.group_name != '' "
                    "THEN excluded.group_name ELSE seen_sessions.group_name END, "
                    "last_seen = excluded.last_seen",
                    (umo, label, kind, group_name, now, now),
                )
        except Exception as exc:
            logger.warning(f"[推送中心][sessions] 记录会话失败: {exc}")

    @staticmethod
    async def _send_text(event: AstrMessageEvent, text: str) -> None:
        """通过 event.send 发送纯文本消息。"""
        try:
            chain = MessageChain()
            chain.chain = [Plain(text)]
            await event.send(chain)
        except Exception as exc:
            logger.warning(f"[推送中心] 发送消息失败: {exc}")

    def _platform_is_button_capable(self, platform_id: str) -> bool:
        """平台实例 ID 是否对应按钮白名单适配器（实例 ID 可为自定义名，如"猫饼"→lark）。"""
        pid = str(platform_id or "").strip().lower()
        if not pid:
            return False
        allowed = {
            str(item).strip().lower() for item in (self.prefs.button_platforms or [])
        }
        if pid in allowed:
            return True
        try:
            insts = getattr(
                getattr(self.context, "platform_manager", None), "platform_insts", None
            )
            for inst in insts or []:
                meta = inst.meta()
                names = {
                    str(getattr(meta, "id", "") or "").strip().lower(),
                    str(getattr(meta, "name", "") or "").strip().lower(),
                }
                if pid in names and (names & allowed):
                    return True
        except Exception as exc:
            logger.warning(f"[推送中心][config] 解析平台适配器类型失败: {exc}")
            return False
        return False

    def _instant_allowed(self, actor: Actor, prefs: Prefs) -> tuple[bool, str]:
        """即时推送权限：黑名单拒绝；私聊允许；群聊仅平台群管理员允许。"""
        if is_blocked(actor.umo, prefs):
            return False, "该会话已被加入黑名单，暂不可使用该功能"
        if actor.scope == "private":
            return True, ""
        if actor.group_probe_unavailable:
            return False, "当前平台无法识别群管理员，请到私聊处理"
        if not actor.is_platform_group_admin:
            return False, "仅群管理员可在群内立即推送，个人请私聊处理"
        return True, ""

    @staticmethod
    def _normalize_time(value: Any) -> str | None:
        return normalize_hhmm(value)

    def _provider_default_schedule(
        self, provider: Any, config_values: dict
    ) -> tuple[str, str, list[int]]:
        """内容源配置默认频率 / 时间（合法时）否则 default_schedule。"""
        sched = getattr(provider, "default_schedule", None)
        frequency = (
            str(getattr(sched, "frequency", DEFAULT_FREQUENCY) or DEFAULT_FREQUENCY)
            .strip()
            .lower()
        )
        if frequency not in FREQUENCIES:
            frequency = DEFAULT_FREQUENCY
        time_hhmm = (
            self._normalize_time(getattr(sched, "time_hhmm", DEFAULT_TIME_HHMM))
            or DEFAULT_TIME_HHMM
        )
        weekdays = list(getattr(sched, "weekdays", []) or [])
        cfg_frequency = str(config_values.get("default_frequency") or "").strip().lower()
        if cfg_frequency in FREQUENCIES:
            frequency = cfg_frequency
        cfg_time = self._normalize_time(config_values.get("default_time"))
        if cfg_time:
            time_hhmm = cfg_time
        return frequency, time_hhmm, weekdays

    def _find_subscription_item(self, umo: str, provider_id: str) -> Any:
        if not umo:
            return None
        try:
            subscription = self.service.get_subscription_by_target(umo)
            if subscription is None or subscription.id is None:
                return None
            for item in self.service.list_items(subscription.id):
                if item.provider_id == provider_id:
                    return item
        except Exception as exc:
            logger.warning(f"[推送中心] 查询会话订阅项失败: {exc}")
        return None

    def _resolve_test_payload(
        self,
        umo: str,
        provider: Any,
        *,
        params: dict | None = None,
        frequency: str | None = None,
        time_hhmm: str | None = None,
        weekdays: list[int] | None = None,
    ) -> tuple[dict, str, str, list[int]]:
        """立即推送参数解析：显式传参 > 本会话已有订阅项 > 内容源默认。"""
        config_values = settings.provider_values(provider, self.config)
        default_frequency, default_time, default_weekdays = self._provider_default_schedule(
            provider, config_values
        )
        resolved_params = params
        resolved_frequency = frequency
        resolved_time = time_hhmm
        resolved_weekdays = weekdays
        if resolved_params is None or resolved_frequency is None or resolved_time is None:
            item = self._find_subscription_item(umo, provider.id)
            if item is not None:
                if resolved_params is None:
                    try:
                        resolved_params, _key = normalize_params(provider, item.params)
                    except Exception:
                        resolved_params = item.params
                if resolved_frequency is None:
                    resolved_frequency = item.frequency or default_frequency
                if resolved_time is None:
                    resolved_time = self._normalize_time(item.time_hhmm) or default_time
                if resolved_weekdays is None:
                    resolved_weekdays = list(item.weekdays or [])
        if resolved_params is None:
            try:
                resolved_params, _key = normalize_params(provider, default_params(provider))
            except Exception:
                resolved_params = {}
        if not resolved_frequency:
            resolved_frequency = default_frequency
        if not resolved_time:
            resolved_time = default_time
        if resolved_weekdays is None:
            resolved_weekdays = default_weekdays
        return (
            resolved_params,
            resolved_frequency,
            resolved_time,
            list(resolved_weekdays),
        )

    async def _build_and_render(
        self,
        provider: Any,
        params: dict,
        frequency: str,
        time_hhmm: str,
        weekdays: list[int],
    ) -> tuple[Any, str]:
        """构建并渲染内容 → (RenderedContent 或 None, 错误说明)。"""
        config_values = settings.provider_values(provider, self.config)
        ctx = BuildContext(
            params=params,
            date=datetime.now().date().isoformat(),
            config=config_values,
            frequency=frequency,
            time_hhmm=time_hhmm,
            weekdays=list(weekdays or []),
            state=ProviderState(self.db),
            data_dir=ensure_provider_data_dir(self.data_dir, provider.id),
        )
        try:
            content = await provider.build(ctx)
        except Exception as exc:
            logger.warning(f"[推送中心] 内容源生成失败 provider={provider.id}: {exc}")
            return None, f"内容生成失败：{exc}"
        if content is None:
            return None, "内容源未产出内容"
        try:
            rendered = await self.renderer.render(provider, content, ctx)
        except Exception as exc:
            logger.warning(f"[推送中心] 渲染失败 provider={provider.id}: {exc}")
            return None, f"渲染失败：{exc}"
        return rendered, ""

    async def _send_test_message(
        self,
        umo: str,
        provider_id: str,
        *,
        params: dict | None = None,
        frequency: str | None = None,
        time_hhmm: str | None = None,
        weekdays: list[int] | None = None,
        omit_resend: bool = False,
    ) -> tuple[bool, str]:
        """构建并立即推送一条测试消息（不写投递日志）→ (ok, error)。

        omit_resend=True 时去掉「再发一条」按钮（仅保留「已收到」），用于再发次数达上限后。
        """
        provider = self.registry.get(provider_id)
        if provider is None:
            return False, f"内容源不存在：{provider_id}"
        config_values = settings.provider_values(provider, self.config)
        if not config_values.get("enable", True):
            return False, "内容源已停用，请先启用"
        health = settings.provider_health(provider, self.config)
        if not health.get("ready"):
            return False, f"内容源不可用：{health.get('detail') or '未就绪'}"
        resolved = self._resolve_test_payload(
            umo,
            provider,
            params=params,
            frequency=frequency,
            time_hhmm=time_hhmm,
            weekdays=weekdays,
        )
        rendered, error = await self._build_and_render(provider, *resolved)
        if rendered is None:
            return False, error
        if omit_resend and rendered.buttons:
            filtered: list[list[dict]] = []
            for row in rendered.buttons:
                keep = [
                    btn
                    for btn in row
                    if not (
                        isinstance(btn, dict)
                        and isinstance(btn.get("data"), dict)
                        and btn["data"].get("a") == "test_resend"
                    )
                ]
                if keep:
                    filtered.append(keep)
            rendered.buttons = filtered
        target, target_error = resolve_target(umo)
        if target is None:
            return False, f"无效的推送目标：{target_error}"
        result = await self.delivery.send_now(target=target, rendered=rendered)
        if not result.ok:
            return False, result.error or "发送失败"
        return True, ""

    @staticmethod
    def _stop_event_safely(event) -> None:
        """兜底拦截事件，避免命令/按钮处理后流水线继续走到 LLM 再回一遍。"""
        stop = getattr(event, "stop_event", None)
        if not callable(stop):
            return
        try:
            stop()
        except Exception as exc:
            logger.warning(f"[推送中心] stop_event 调用失败: {exc}")
