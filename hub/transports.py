"""消息发送通道（Transport）抽象与内置实现。

Transport 只关心「把一段文字或一张图片发给某个目标」，不做能力协商、内容生成与重试：
  - UmoTransport：AstrBot 统一会话源，文字 + 图片均走平台适配器（context.send_message）
  - FeishuWebhookTransport：飞书群自定义机器人，仅文字（官方限制），加签经 hub.feishu

新增平台只需实现 Transport 协议并向 TransportRegistry 注册对应 target.kind。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image as BotImage
from astrbot.api.message_components import Plain

from . import feishu
from .models import SendResult, Target
from .render import normalize_button_rows
from .targets import TARGET_FEISHU_WEBHOOK, TARGET_UMO

# 单条文本消息的最大长度（分片由 DeliveryService 按 transport.max_text_len 处理）
DEFAULT_MAX_TEXT_LEN = 4000


@runtime_checkable
class Transport(Protocol):
    """单一目标种类的发送通道。"""

    target_kinds: frozenset[str]
    supports_image: bool
    max_text_len: int

    async def send_text(self, target: Target, text: str) -> SendResult: ...

    async def send_image(
        self, target: Target, image_path: str, caption: str = ""
    ) -> SendResult: ...


class UmoTransport:
    """AstrBot 统一会话源通道：文字与图片均由平台适配器发送。"""

    target_kinds = frozenset({TARGET_UMO})
    supports_image = True
    supports_buttons = True

    def __init__(
        self, context: Any = None, *, max_text_len: int = DEFAULT_MAX_TEXT_LEN
    ) -> None:
        self.context = context
        self.max_text_len = max(1, int(max_text_len))

    async def send_text(self, target: Target, text: str) -> SendResult:
        return await self._send(target, Plain(text))

    async def send_image(
        self, target: Target, image_path: str, caption: str = ""
    ) -> SendResult:
        try:
            component = BotImage.fromFileSystem(image_path)
        except Exception as exc:
            return SendResult(False, f"图片组件创建失败: {exc}")
        return await self._send(target, component)

    async def send_text_image(
        self, target: Target, text: str, image_path: str
    ) -> SendResult:
        """文字 + 图片合并为同一条消息链（Plain + Image.fromFileSystem）发送。"""
        components: list[Any] = []
        if text:
            components.append(Plain(text))
        try:
            components.append(BotImage.fromFileSystem(image_path))
        except Exception as exc:
            return SendResult(False, f"图片组件创建失败: {exc}")
        if not components:
            return SendResult(True)
        return await self._send_components(target, components)

    @staticmethod
    def _build_button_components(
        rows: list[list[dict]], timeout: float | int | None
    ) -> tuple[list[Any] | None, str]:
        """按钮行 → ActionRow 组件列表；组件不可用 / 构建失败返回 (None, 错误)。

        校验与规范化复用 render.normalize_button_rows（样式白名单、label / data 校验、
        丢弃非法按钮与空行），发送期只补默认按钮 id：hub_b_<行号>_<按钮下标>（行号从 1 起）。
        """
        try:
            from astrbot.api.message_components import ActionRow, Button
        except ImportError:
            return None, "当前 AstrBot 版本不支持按钮组件"
        action_timeout: float | None = None
        if (
            isinstance(timeout, (int, float))
            and not isinstance(timeout, bool)
            and timeout > 0
        ):
            action_timeout = float(timeout)
        try:
            components: list[Any] = []
            for row_index, row in enumerate(normalize_button_rows(rows), start=1):
                buttons: list[Any] = []
                for idx, item in enumerate(row):
                    button_id = str(item.get("id") or "").strip()
                    if not button_id:
                        button_id = f"hub_b_{row_index}_{idx}"
                    buttons.append(
                        Button(
                            id=button_id,
                            label=str(item.get("label") or ""),
                            action=Button.CallbackAction(data=item.get("data") or {}),
                            style=Button.Style(str(item.get("style") or "default")),
                        )
                    )
                components.append(ActionRow(buttons=buttons, action_timeout=action_timeout))
            return components, ""
        except Exception as exc:
            return None, f"按钮消息发送失败: {exc}"

    async def send_buttons(
        self,
        target: Target,
        rows: list[list[dict]],
        timeout: float | int | None = None,
    ) -> SendResult:
        """发送交互按钮：每个非空行一条 ActionRow，整条 chain 一次发出。"""
        if not rows:
            return SendResult(True)
        components, error = self._build_button_components(rows, timeout)
        if components is None:
            return SendResult(
                False, error, permanent="不支持按钮组件" in error or "版本" in error
            )
        if not components:
            return SendResult(True)
        return await self._send_components(target, components)

    async def send_rich(
        self,
        target: Target,
        text: str,
        rows: list[list[dict]],
        timeout: float | int | None = None,
    ) -> SendResult:
        """文字 + 按钮合并为同一条消息链发送（平台侧渲染为文本气泡 + 按钮 / 卡片）。"""
        components, error = self._build_button_components(rows, timeout)
        if components is None:
            return SendResult(
                False, error, permanent="不支持按钮组件" in error or "版本" in error
            )
        chain: list[Any] = []
        if text:
            chain.append(Plain(text))
        chain.extend(components)
        if not chain:
            return SendResult(True)
        return await self._send_components(target, chain)

    async def _send(self, target: Target, component: Any) -> SendResult:
        return await self._send_components(target, [component])

    async def _send_components(self, target: Target, components: list[Any]) -> SendResult:
        if not target.umo:
            return SendResult(False, "UMO 目标缺少会话标识")
        sender = (
            getattr(self.context, "send_message", None)
            if self.context is not None
            else None
        )
        if not callable(sender):
            return SendResult(False, "AstrBot 上下文未就绪，无法发送 UMO 消息")
        try:
            chain = MessageChain()
            chain.chain = list(components)
            sent = await sender(target.umo, chain)
        except Exception as exc:
            return SendResult(False, f"UMO 消息发送失败: {exc}")
        if sent is False:
            # AstrBot send_message 发送失败时可能返回 False 而不抛异常：
            # 视为失败（retryable / permanent 语义与异常路径一致，由上层按结果判定）
            return SendResult(False, "UMO 消息发送失败: 平台返回未成功")
        return SendResult(True)


class FeishuWebhookTransport:
    """飞书群自定义机器人通道：仅支持文字，加签与请求由 hub.feishu 完成。"""

    target_kinds = frozenset({TARGET_FEISHU_WEBHOOK})
    supports_image = False
    supports_buttons = False

    def __init__(
        self,
        sender: Callable[[dict, str], Any] | None = None,
        *,
        max_text_len: int = DEFAULT_MAX_TEXT_LEN,
    ) -> None:
        self._sender = sender or feishu.send_webhook
        self.max_text_len = max(1, int(max_text_len))

    async def send_text(self, target: Target, text: str) -> SendResult:
        webhook = target.webhook or {}
        if not webhook.get("url"):
            return SendResult(False, "飞书 webhook 目标缺少地址")
        try:
            await asyncio.to_thread(self._sender, webhook, text)
        except Exception as exc:
            logger.warning(
                f"[推送中心][transport] 飞书 webhook 发送失败 "
                f"({feishu.mask_target(webhook)}): {exc}"
            )
            return SendResult(False, f"飞书 webhook 发送失败: {exc}")
        return SendResult(True)

    async def send_image(
        self, target: Target, image_path: str, caption: str = ""
    ) -> SendResult:
        return SendResult(False, "飞书群自定义机器人仅支持文字消息")


class TransportRegistry:
    """按 target.kind 注册与查找 Transport。"""

    def __init__(self) -> None:
        self._transports: dict[str, Transport] = {}

    def register(self, transport: Transport) -> None:
        kinds = tuple(getattr(transport, "target_kinds", ()) or ())
        if not kinds:
            raise ValueError("transport 必须声明非空 target_kinds")
        for kind in kinds:
            if kind in self._transports:
                raise ValueError(f"目标类型已注册 transport: {kind}")
        for kind in kinds:
            self._transports[kind] = transport

    def get(self, kind: str) -> Transport | None:
        return self._transports.get(kind)

    def require(self, kind: str) -> Transport:
        transport = self._transports.get(kind)
        if transport is None:
            raise KeyError(kind)
        return transport

    def kinds(self) -> list[str]:
        return list(self._transports.keys())

    def __contains__(self, kind: object) -> bool:
        return kind in self._transports

    def __len__(self) -> int:
        return len(self._transports)


def build_default_transports(context: Any = None) -> TransportRegistry:
    """装配默认发送通道：UMO（AstrBot 适配器）+ 飞书群 webhook。"""
    registry = TransportRegistry()
    registry.register(UmoTransport(context))
    registry.register(FeishuWebhookTransport())
    return registry
