"""投递服务：能力协商 → 分片 → Transport 发送（文字 + 图片）。

职责边界（解耦后）：
  - 不生成内容、不出图（Renderer / provider 负责）；
  - 不关心平台 SDK 细节（Transport 负责）；
  - 不写 delivery_log：幂等抢占与结果落库由调度器统一负责，本模块只返回 SendResult；
  - 单目标失败隔离：任何发送异常都转为 SendResult(ok=False)，不向上抛出。
"""

from __future__ import annotations

import inspect
from typing import Any

from astrbot.api import logger

from .models import (
    FORM_IMAGE_ONLY,
    FORM_TEXT_ONLY,
    FORM_TEXT_THEN_IMAGE,
    MessagePart,
    RenderedContent,
    SendResult,
    Target,
)
from .targets import TARGET_UMO, mask_target, target_capabilities
from .transports import Transport, TransportRegistry

# provider 在 Content.meta["form"] 声明的形态 → 需要的能力
FORM_REQUIREMENTS: dict[str, set[str]] = {
    FORM_TEXT_ONLY: {"text"},
    FORM_TEXT_THEN_IMAGE: {"text", "image"},
    FORM_IMAGE_ONLY: {"text", "image"},
}


def negotiate_form(form: str, target: Target) -> str:
    """能力协商：返回实际发送形态；目标能力不足时降级为 text_only。"""
    if form not in FORM_REQUIREMENTS:
        return FORM_TEXT_ONLY
    caps = target_capabilities(target)
    if FORM_REQUIREMENTS[form] <= caps:
        return form
    return FORM_TEXT_ONLY


def split_text(text: str, limit: int) -> list[str]:
    """按上限切分长文本：优先在换行 / 空格处断开，其次硬切；不丢内容。"""
    text = str(text or "")
    if not text:
        return []
    if limit <= 0 or len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    min_soft = max(1, limit // 2)
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut >= min_soft:
            chunks.append(rest[: cut + 1])
            rest = rest[cut + 1 :]
            continue
        cut = window.rfind(" ")
        if cut >= min_soft:
            chunks.append(rest[: cut + 1])
            rest = rest[cut + 1 :]
            continue
        chunks.append(rest[:limit])
        rest = rest[limit:]
    if rest:
        chunks.append(rest)
    return chunks


class DeliveryService:
    """把 RenderedContent 按目标能力发送出去（定时投递与即时查询共用）。"""

    def __init__(
        self,
        transports: TransportRegistry,
        prefs: Any = None,
        db: Any = None,
        *,
        platform_check: Any = None,
    ) -> None:
        self.transports = transports
        self.prefs = prefs
        self.db = db
        # 可选平台判定回调 (umo 平台前缀 -> 是否按钮能力平台)：用于平台实例 ID
        # 与适配器类型名不同的场景（如飞书实例 ID 为自定义名"猫饼"、适配器类型为 lark）
        self._platform_check = platform_check

    def plan(self, rendered: RenderedContent, target: Target) -> list[MessagePart]:
        """form × target.caps → 实际发送的 MessagePart 序列（可能为空）。"""
        parts, _degraded = self._plan(rendered, target)
        return parts

    def _buttons_allowed(self, target: Target) -> bool:
        """目标是否允许附加交互按钮：UMO + prefs 存在 + 非文本模式 + 平台在白名单内。"""
        if target.kind != TARGET_UMO or self.prefs is None:
            return False
        if getattr(self.prefs, "ui_mode", "auto") == "text":
            return False
        platforms = getattr(self.prefs, "button_platforms", None) or []
        allowed = {str(item).strip().lower() for item in platforms}
        platform = str(target.umo or "").split(":", 1)[0].strip().lower()
        if not platform:
            return False
        if platform in allowed:
            return True
        checker = getattr(self, "_platform_check", None)
        if callable(checker):
            try:
                return bool(checker(platform))
            except Exception:
                return False
        return False

    def _plan(
        self, rendered: RenderedContent, target: Target
    ) -> tuple[list[MessagePart], bool]:
        form = rendered.form if rendered.form in FORM_REQUIREMENTS else FORM_TEXT_ONLY
        effective = negotiate_form(form, target)
        text = str(rendered.text or "")
        image = rendered.image_path
        text_part = [MessagePart(kind="text", text=text)] if text else []
        degraded = bool(rendered.degraded)
        if form == FORM_TEXT_ONLY or rendered.degraded or not image:
            parts = list(text_part)
        elif effective == FORM_TEXT_ONLY:
            # 目标无图片能力（如 feishu_webhook）：降级为文字，image_only 也回退正文
            parts = list(text_part)
            degraded = True
        elif form == FORM_TEXT_THEN_IMAGE:
            parts = list(text_part)
            parts.append(MessagePart(kind="image", image_path=image))
            degraded = False
        elif form == FORM_IMAGE_ONLY:
            parts = [MessagePart(kind="image", image_path=image)]
            degraded = False
        else:
            parts = list(text_part)
        if rendered.buttons and self._buttons_allowed(target):
            parts.append(MessagePart(kind="buttons", rows=rendered.buttons))
        return parts, degraded

    async def _call(self, method: Any, target: Target, *args: Any) -> SendResult:
        try:
            result = method(target, *args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            return SendResult(False, f"发送异常: {exc}")
        if isinstance(result, SendResult):
            return result
        if isinstance(result, bool):
            return SendResult(result, "" if result else "发送失败")
        return SendResult(True)

    async def _send_parts(
        self, target: Target, parts: list[MessagePart], transport: Transport
    ) -> SendResult:
        total = len(parts)
        sent = 0
        degraded = False
        timeout = getattr(self.prefs, "button_action_timeout", None)
        index = 0
        while index < len(parts):
            part = parts[index]
            next_part = parts[index + 1] if index + 1 < len(parts) else None
            if part.kind == "text":
                send_text_image = getattr(transport, "send_text_image", None)
                if (
                    next_part is not None
                    and next_part.kind == "image"
                    and getattr(transport, "supports_image", False)
                    and callable(send_text_image)
                ):
                    # 文字 + 图片合并为同一条消息链发送（UMO 通道），不拆成两条；
                    # 超长文本先按分片发送前置片段，最后一段与图片同链
                    chunks = split_text(part.text, transport.max_text_len) or [""]
                    for chunk in chunks[:-1]:
                        result = await self._call(transport.send_text, target, chunk)
                        if not result.ok:
                            return SendResult(
                                False,
                                result.error,
                                sent_parts=sent,
                                total_parts=total,
                                permanent=result.permanent,
                            )
                    result = await self._call(
                        send_text_image,
                        target,
                        chunks[-1],
                        next_part.image_path or "",
                    )
                    if not result.ok:
                        return SendResult(
                            False,
                            result.error,
                            sent_parts=sent + (1 if len(chunks) > 1 else 0),
                            total_parts=total,
                            permanent=result.permanent,
                        )
                    sent += 2
                    index += 2
                    continue
                send_rich = getattr(transport, "send_rich", None)
                if (
                    next_part is not None
                    and next_part.kind == "buttons"
                    and next_part.rows
                    and getattr(transport, "supports_buttons", False)
                    and callable(send_rich)
                ):
                    # 正文 + 按钮合并为同一条消息链：Telegram 空文本按钮消息会失败、
                    # 飞书拆成两条气泡；合并后平台渲染为同一条消息（文本 + 按钮 / 卡片）
                    chunks = split_text(part.text, transport.max_text_len) or [""]
                    for chunk in chunks[:-1]:
                        result = await self._call(transport.send_text, target, chunk)
                        if not result.ok:
                            return SendResult(
                                False,
                                result.error,
                                sent_parts=sent,
                                total_parts=total,
                                permanent=result.permanent,
                            )
                    result = await self._call(
                        send_rich, target, chunks[-1], next_part.rows, timeout
                    )
                    if not result.ok:
                        return SendResult(
                            False,
                            result.error,
                            sent_parts=sent + (1 if len(chunks) > 1 else 0),
                            total_parts=total,
                            permanent=result.permanent,
                        )
                    sent += 2
                    index += 2
                    continue
                chunks = split_text(part.text, transport.max_text_len)
                for chunk in chunks:
                    result = await self._call(transport.send_text, target, chunk)
                    if not result.ok:
                        return SendResult(
                            False,
                            result.error,
                            sent_parts=sent,
                            total_parts=total,
                            permanent=result.permanent,
                        )
                sent += 1
            elif part.kind == "image":
                if not transport.supports_image:
                    return SendResult(
                        False,
                        "当前推送通道不支持图片消息",
                        sent_parts=sent,
                        total_parts=total,
                        permanent=True,
                    )
                result = await self._call(
                    transport.send_image, target, part.image_path or ""
                )
                if not result.ok:
                    return SendResult(
                        False,
                        result.error,
                        sent_parts=sent,
                        total_parts=total,
                        permanent=result.permanent,
                    )
                sent += 1
            elif part.kind == "buttons":
                send_buttons = getattr(transport, "send_buttons", None)
                if not getattr(transport, "supports_buttons", False) or not callable(
                    send_buttons
                ):
                    # 通道不支持按钮：跳过该片段并按降级继续，不阻塞正文投递
                    degraded = True
                    index += 1
                    continue
                if not part.rows:
                    index += 1
                    continue
                result = await self._call(send_buttons, target, part.rows, timeout)
                if not result.ok:
                    return SendResult(
                        False,
                        result.error,
                        sent_parts=sent,
                        total_parts=total,
                        permanent=result.permanent,
                    )
                sent += 1
            else:
                return SendResult(
                    False,
                    f"未知的消息片段类型: {part.kind}",
                    sent_parts=sent,
                    total_parts=total,
                    permanent=True,
                )
            index += 1
        return SendResult(True, sent_parts=sent, total_parts=total, degraded=degraded)

    async def _dispatch(
        self, target: Target, rendered: RenderedContent, *, context: str = ""
    ) -> SendResult:
        transport = self.transports.get(target.kind)
        if transport is None:
            return SendResult(False, f"不支持的推送目标类型: {target.kind}", permanent=True)
        parts, degraded = self._plan(rendered, target)
        if not parts:
            return SendResult(True, sent_parts=0, total_parts=0, degraded=degraded)
        result = await self._send_parts(target, parts, transport)
        result.degraded = bool(result.degraded or degraded)
        if not result.ok:
            logger.warning(
                f"[推送中心][delivery]{context} 发送失败 "
                f"target={mask_target(target)} error={result.error}"
            )
        return result

    async def deliver(
        self,
        *,
        item: Any,
        target: Target,
        rendered: RenderedContent,
        content_key: str,
        scheduled_date: str,
    ) -> SendResult:
        """定时投递：只负责协商与发送并返回结果；delivery_log 由调度器统一落库。"""
        item_id = getattr(item, "id", None)
        provider_id = getattr(item, "provider_id", "")
        ctx = (
            f" item={item_id} provider={provider_id} "
            f"key={content_key} date={scheduled_date}"
        )
        return await self._dispatch(target, rendered, context=ctx)

    async def send_now(self, *, target: Target, rendered: RenderedContent) -> SendResult:
        """即时查询 / 测试发送：复用同一 Transport 与协商逻辑，不写投递日志。"""
        return await self._dispatch(target, rendered, context=" [instant]")
