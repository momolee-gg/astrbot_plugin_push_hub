"""指令：/推送中心 /订阅 /我的订阅 /修改订阅 /退订 /立即推送 与内容源命令分发。"""

from __future__ import annotations

import os
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image as BotImage
from astrbot.api.message_components import Plain

from ..hub import settings
from ..hub.commands import CommandReply
from ..hub.permissions import is_blocked
from ..hub.subscription import describe_item


class CommandsMixin:
    @staticmethod
    def _cmd_args(event: AstrMessageEvent, names: tuple[str, ...]) -> str:
        """从 message_str 定位首个出现的命令名，返回其后剩余参数文本（已 strip）。"""
        text = str(getattr(event, "message_str", "") or "").strip()
        if not text:
            return ""
        if text.startswith("/"):
            text = text.lstrip("/").strip()
        best_pos = -1
        best_end = -1
        for name in names:
            if not name:
                continue
            pos = text.find(name)
            if pos < 0:
                continue
            if best_pos < 0 or pos < best_pos:
                best_pos = pos
                best_end = pos + len(name)
        if best_pos < 0:
            return ""
        return text[best_end:].strip()

    def _match_provider(self, token: str) -> Any:
        """按 id 相等或 name 相等 / 前缀匹配内容源（忽略大小写）。"""
        text = str(token or "").strip().lower()
        if not text:
            return None
        for provider in self.registry.all():
            if str(getattr(provider, "id", "")).lower() == text:
                return provider
        for provider in self.registry.all():
            name = str(getattr(provider, "name", "") or "").lower()
            if name and (name == text or name.startswith(text)):
                return provider
        return None

    # ================= 内容源命令分发（ADR-010） =================

    # 注意：@filter.command / @filter.event_message_type 装饰的入口必须定义在
    # main.PushHubPlugin 类体中（handler.__module__ 须为插件类模块才能被 AstrBot 绑定），
    # 本 Mixin 仅保留不带装饰器的 _impl_* 实现，由 main 中的同名处理器转发。
    # filter.command 仅在类定义期逐命令装饰，无法承接运行时动态声明的 provider 命令；
    # 这里用一个覆盖全部会话类型的入口做统一分发：只处理命中 provider 命令的消息并
    # stop_event，未命中直接返回不吞消息。
    async def _impl_provider_command_dispatch(self, event: AstrMessageEvent):
        try:
            reply = await self.commands.handle(event)
        except Exception as exc:
            logger.warning(f"[推送中心][commands] 处理命令异常: {exc}")
            return
        if reply is None:
            return
        self._touch_seen_session(event)
        self._stop_event_safely(event)
        if isinstance(reply, CommandReply):
            text = reply.text
            image_path = reply.image_path
        else:
            text = str(reply)
            image_path = None
        has_text = bool(str(text or "").strip())
        if image_path:
            if os.path.isfile(image_path):
                try:
                    components = []
                    if has_text:
                        components.append(Plain(text))
                    components.append(BotImage.fromFileSystem(image_path))
                    chain_maker = getattr(event, "chain_result", None)
                    if callable(chain_maker):
                        yield chain_maker(components)
                    else:
                        chain = MessageChain()
                        chain.chain = components
                        yield chain
                    return
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][commands] 命令图片消息构造失败: {exc}"
                    )
                    if has_text:
                        yield event.plain_result(text)
                    else:
                        yield event.plain_result(
                            "❌ 命令返回的图片无法发送，请稍后重试"
                        )
                    return
            else:
                logger.warning(
                    f"[推送中心][commands] 命令返回图片不存在: {image_path}"
                )
                if has_text:
                    yield event.plain_result(text)
                else:
                    yield event.plain_result("❌ 命令返回的图片不存在，请稍后重试")
                return
        yield event.plain_result(text)

    # ================= 指令 =================

    async def _impl_hub_center_cmd(self, event: AstrMessageEvent):
        try:
            self._touch_seen_session(event)
            lines = ["📬 推送中心", "已加载内容源："]
            for provider in self.registry.all():
                values = settings.provider_values(provider, self.config)
                enabled_text = "已启用" if values.get("enable", True) else "已停用"
                h = settings.provider_health(provider, self.config)
                status = "可用" if h.get("ready") else f"不可用（{h.get('detail')}）"
                lines.append(
                    f"· {provider.name}（{provider.id}）— {status} · {enabled_text}"
                )
            lines.append("可用指令：/订阅 /我的订阅 /修改订阅 /退订 /立即推送")
            yield event.plain_result("\n".join(lines))
        finally:
            self._stop_event_safely(event)

    async def _impl_subscribe_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self.flow.start_subscribe(event, self._cmd_args(event, ("订阅",)))
        finally:
            self._stop_event_safely(event)

    async def _impl_my_subscriptions_cmd(self, event: AstrMessageEvent):
        try:
            self._touch_seen_session(event)
            actor, _unavailable = await self.guard.actor_from_event(event)
            umo = actor.umo or str(getattr(event, "unified_msg_origin", "") or "")
            empty_text = "本会话还没有订阅项，发送 /订阅 开始订阅。"
            if is_blocked(actor.umo, self.prefs):
                yield event.plain_result(empty_text)
                return
            subscription = self.service.get_subscription_by_target(umo)
            if subscription is None:
                yield event.plain_result(empty_text)
                return
            items = self.service.list_items_for_actor(subscription, actor)
            if not items:
                yield event.plain_result(empty_text)
                return
            lines = ["📋 我的订阅"]
            for idx, item in enumerate(items, start=1):
                provider = self.registry.get(item.provider_id)
                lines.append(describe_item(provider, item, idx))
            lines.append("修改请发 /修改订阅，退订请发 /退订")
            yield event.plain_result("\n".join(lines))
        finally:
            self._stop_event_safely(event)

    async def _impl_modify_subscription_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self.flow.start_modify(event, "")
        finally:
            self._stop_event_safely(event)

    async def _impl_unsubscribe_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self.flow.start_unsubscribe(event, self._cmd_args(event, ("退订",)))
        finally:
            self._stop_event_safely(event)

    async def _impl_instant_push_cmd(self, event: AstrMessageEvent):
        try:
            self._touch_seen_session(event)
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            guard = self.guard
            actor, _unavailable = await guard.actor_from_event(event)
            allowed, reason = self._instant_allowed(actor, self.prefs)
            if not allowed:
                await self._send_text(event, f"❌ {reason}")
                return
            args = self._cmd_args(event, ("立即推送",))
            provider = self._match_provider(args) if args else None
            if provider is None:
                names = (
                    "、".join(f"{item.name}（{item.id}）" for item in self.registry.all())
                    or "（无可用内容源）"
                )
                prefix = f"未找到内容源「{args}」。\n" if args else ""
                await self._send_text(
                    event, f"{prefix}用法：/立即推送 <内容源>\n可用内容源：{names}"
                )
                return
            ok, error = await self._send_test_message(umo, provider.id)
            if ok:
                await self._send_text(event, f"✅ 已立即推送「{provider.name}」")
            else:
                await self._send_text(event, f"❌ 立即推送失败：{error}")
        finally:
            self._stop_event_safely(event)
