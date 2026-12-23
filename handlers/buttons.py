"""按钮回调与「再发一条」限次。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter

from ..hub.db import now_iso

# 「再发一条」防刷屏：同一会话同一内容源每天最多再发 3 次；
# 前 2 次再发的消息仍带「再发一条」按钮，第 3 次再发的消息只保留「已收到」，之后的点击直接拒绝
RESEND_FREE_TIMES = 2
RESEND_DAILY_LIMIT = 3
# 按钮数据缺省 provider（旧消息未携带 p 字段时的兜底）
DEFAULT_RESEND_PROVIDER_ID = "demo"


def _optional_button_action(fn: Any) -> Any:
    """兼容 AstrBot < 4.29.4：缺少 filter.button_action 时退化为不注册过滤器。

    按钮组件自 v4.29.4 起提供；旧版本上插件仍可加载并固定走文本模式。
    """
    factory = getattr(filter, "button_action", None)
    if not callable(factory):
        return fn
    try:
        return factory()(fn)
    except Exception as exc:
        logger.warning(f"[推送中心] 注册按钮回调过滤器失败，降级为普通方法: {exc}")
        return fn


class ButtonsMixin:
    # ================= 按钮回调 =================

    # 注意：带 @_optional_button_action 的入口定义在 main.PushHubPlugin 类体中
    # （handler.__module__ 须为插件类模块才能被 AstrBot 绑定），本 Mixin 仅保留实现。
    async def _impl_on_button_action(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self._handle_button_action(event)
        finally:
            self._stop_event_safely(event)

    async def _handle_button_action(self, event: AstrMessageEvent):
        interaction = None
        getter = getattr(event, "get_button_interaction", None)
        if callable(getter):
            try:
                interaction = getter()
            except Exception:
                interaction = None
        raw_data = getattr(interaction, "data", None) if interaction is not None else None
        data = raw_data if isinstance(raw_data, dict) else {}
        action_id = getattr(interaction, "action_id", "") if interaction is not None else ""
        if "s" in data:
            logger.info(f"[推送中心][button] 向导按钮回调 action_id={action_id}")
            await self.flow.handle_button(event)
            return
        if "a" not in data:
            return
        action = str(data.get("a") or "")
        if action == "test_ack":
            await self._send_text(event, "✅ 已收到，按钮交互正常。")
            return
        if action == "test_resend":
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            guard = self.guard
            actor, _unavailable = await guard.actor_from_event(event)
            allowed, reason = self._instant_allowed(actor, self.prefs)
            if not allowed:
                await self._send_text(event, f"❌ {reason}")
                return
            provider_id = str(data.get("p") or DEFAULT_RESEND_PROVIDER_ID)
            if self.registry.get(provider_id) is None:
                await self._send_text(event, f"❌ 内容源不存在：{provider_id}")
                return
            count = self._next_resend_count(umo, provider_id)
            if count is None:
                logger.info(
                    f"[推送中心][button] 再发已达上限 umo={umo} provider={provider_id}"
                )
                await self._send_text(
                    event,
                    f"⚠️ 今日再发次数已达上限（{RESEND_DAILY_LIMIT} 次），"
                    "请等待下次定时推送或明天再试。",
                )
                return
            omit_resend = count > RESEND_FREE_TIMES
            logger.info(
                f"[推送中心][button] 再发一条 provider={provider_id} "
                f"第 {count} 次 omit_resend={omit_resend}"
            )
            ok, error = await self._send_test_message(
                umo, provider_id, omit_resend=omit_resend
            )
            if not ok:
                await self._send_text(event, f"❌ 立即推送失败：{error}")
            return
        await self._send_text(event, "未知按钮操作")

    def _next_resend_count(self, umo: str, provider_id: str) -> int | None:
        """「再发一条」每日限次（按会话 + 内容源 + 当天）：返回本次递增后的次数；达上限返回 None。"""
        today = datetime.now().date().isoformat()
        key = f"resend:{umo}:{today}"
        now = now_iso()
        try:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT value_json FROM provider_state "
                    "WHERE provider_id = ? AND key = ?",
                    (provider_id, key),
                ).fetchone()
                count = 0
                if row is not None:
                    try:
                        count = int(json.loads(row["value_json"]).get("count", 0))
                    except Exception:
                        count = 0
                if count >= RESEND_DAILY_LIMIT:
                    return None
                count += 1
                conn.execute(
                    "INSERT INTO provider_state (provider_id, key, value_json, updated_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(provider_id, key) DO UPDATE SET "
                    "value_json = excluded.value_json, updated_at = excluded.updated_at",
                    (
                        provider_id,
                        key,
                        json.dumps({"count": count}, ensure_ascii=False),
                        now,
                    ),
                )
                return count
        except Exception as exc:
            # 无法确认配额时按拒绝处理（宁可少发一次，不无限刷屏）
            logger.warning(f"[推送中心][button] 再发次数读写失败，按拒绝处理: {exc}")
            return None
