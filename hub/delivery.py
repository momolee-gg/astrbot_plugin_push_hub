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
    """按上限切分长文本：优先在换行 / 空格处断开，其次硬切；不丢内容。

    使用索引游标在原文上切片（rfind 直接带起止范围），避免循环内反复复制剩余字符串，
    整体复杂度 O(n)；分段边界与旧实现（复制剩余串再取窗口）逐字符一致。
    """
    text = str(text or "")
    if not text:
        return []
    if limit <= 0 or len(text) <= limit:
        return [text]
    chunks: list[str] = []
    total = len(text)
    pos = 0
    min_soft = max(1, limit // 2)
    while total - pos > limit:
        window_end = pos + limit
        cut = text.rfind("\n", pos, window_end)
        if cut >= 0 and cut - pos >= min_soft:
            end = cut + 1
            chunks.append(text[pos:end])
            pos = end
            continue
        cut = text.rfind(" ", pos, window_end)
        if cut >= 0 and cut - pos >= min_soft:
            end = cut + 1
            chunks.append(text[pos:end])
            pos = end
            continue
        chunks.append(text[pos:window_end])
        pos = window_end
    if pos < total:
        chunks.append(text[pos:])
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
        # db 仅保留构造参数兼容既有调用方（main / 测试统一传 db=...）；
        # 投递层不直接读写数据库：delivery_log 由 Scheduler 统一写入，本模块只用 transport。
        self.db = db
        # 可选平台判定回调 (umo 平台前缀 -> 是否按钮能力平台)：用于平台实例 ID
        # 与适配器类型名不同的场景（如飞书实例 ID 为自定义名"猫饼"、适配器类型为 lark）
        self._platform_check = platform_check

    def plan(self, rendered: RenderedContent, target: Target) -> list[MessagePart]:
        """form × target.caps → 实际发送的 MessagePart 序列（可能为空）。

        生产路径不直接调用（deliver / send_now → _dispatch 内部用 _plan）；
        保留为公开方法供测试与调试断言协商结果。
        """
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
            if form != FORM_TEXT_ONLY and not degraded:
                # 需要图片的形态缺图（image_only / text_then_image 无图）→ 回退正文并记降级
                degraded = True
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

    @staticmethod
    def _text_chunks(text: str, transport: Transport) -> list[str]:
        """文本分片列表；空文本也返回一个空串单元（保持一次发送调用的原语义）。"""
        return split_text(text, transport.max_text_len) or [""]

    @staticmethod
    def _merge_target(parts: list[MessagePart], index: int, transport: Transport) -> str:
        """文本片段后紧跟可合并的图片 / 按钮片段时返回 "image" / "buttons"，否则 ""。"""
        next_part = parts[index + 1] if index + 1 < len(parts) else None
        if next_part is None:
            return ""
        if (
            next_part.kind == "image"
            and getattr(transport, "supports_image", False)
            and callable(getattr(transport, "send_text_image", None))
        ):
            return "image"
        if (
            next_part.kind == "buttons"
            and next_part.rows
            and getattr(transport, "supports_buttons", False)
            and callable(getattr(transport, "send_rich", None))
        ):
            return "buttons"
        return ""

    def _plan_units(
        self, parts: list[MessagePart], transport: Transport
    ) -> tuple[int, dict[int, list[str]]]:
        """一次遍历同时算出计划发送单元总数与各文本片段的分片结果。

        文本分片只在文本片段处计算一次，_send_parts 直接复用，避免同一逻辑重复分片；
        单元计数口径与 _send_parts 的 sent 计数完全一致：
        - 文本片段按分片计：每片 1 单元；
        - 图文 / 文本+按钮合并为一条消息链发送：前置分片各 1 单元，合并消息同时交付
          两个片段，计 2 单元（单分片合并时 total=2，与既有口径一致）；
        - 图片 / 按钮片段各 1 单元（按钮被通道跳过时不计入 sent，但仍计入 total）。
        """
        total = 0
        chunks_by_index: dict[int, list[str]] = {}
        index = 0
        while index < len(parts):
            part = parts[index]
            if part.kind == "text":
                chunks = self._text_chunks(part.text, transport)
                chunks_by_index[index] = chunks
                if self._merge_target(parts, index, transport):
                    total += len(chunks) - 1 + 2
                    index += 2
                    continue
                total += len(chunks)
            else:
                total += 1
            index += 1
        return total, chunks_by_index

    def _total_units(self, parts: list[MessagePart], transport: Transport) -> int:
        """计划发送单元总数，与 _send_parts 的 sent 计数口径完全一致。"""
        return self._plan_units(parts, transport)[0]

    async def _send_parts(
        self, target: Target, parts: list[MessagePart], transport: Transport
    ) -> SendResult:
        total, text_chunks = self._plan_units(parts, transport)
        sent = 0
        degraded = False
        timeout = getattr(self.prefs, "button_action_timeout", None)
        index = 0
        while index < len(parts):
            part = parts[index]
            if part.kind == "text":
                chunks = text_chunks.get(index)
                if chunks is None:
                    chunks = self._text_chunks(part.text, transport)
                merge = self._merge_target(parts, index, transport)
                if merge:
                    # 超长文本先按分片发送前置片段（每片计入 sent），最后一段与
                    # 图片 / 按钮合并为同一条消息链：UMO 通道不拆两条；
                    # Telegram 空文本按钮消息会失败、飞书会拆成两条气泡，合并后平台
                    # 渲染为同一条消息（文本 + 图片 / 按钮 / 卡片）。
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
                        sent += 1
                    next_part = parts[index + 1]
                    if merge == "image":
                        result = await self._call(
                            transport.send_text_image,
                            target,
                            chunks[-1],
                            next_part.image_path or "",
                        )
                    else:
                        result = await self._call(
                            transport.send_rich,
                            target,
                            chunks[-1],
                            next_part.rows,
                            timeout,
                        )
                    if not result.ok:
                        return SendResult(
                            False,
                            result.error,
                            sent_parts=sent,
                            total_parts=total,
                            permanent=result.permanent,
                        )
                    sent += 2
                    index += 2
                    continue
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
            # 没有任何可发送片段（如 image_only 无图且正文为空）：不能当作成功，
            # 否则调度器会记为 sent 而实际未发出任何消息。内容已定稿，重试无意义 → 永久失败。
            logger.warning(
                f"[推送中心][delivery]{context} 渲染结果为空，无可发送内容 "
                f"target={mask_target(target)}"
            )
            return SendResult(
                False,
                "渲染结果为空，无可发送内容",
                sent_parts=0,
                total_parts=0,
                degraded=degraded,
                permanent=True,
            )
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
