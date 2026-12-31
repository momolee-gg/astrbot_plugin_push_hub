"""渲染编排：Content → RenderedContent（文字 / 图片素材）。

职责边界：
  - 只处理内容源产出的文字与图片素材（含图片失败降级），不感知推送目标、不发送、不触网；
  - 始终保留文字正文作为降级兜底（纯文字目标或图片失败时使用）；
  - provider.render_text / render_image / build_prompt 同步或协程实现皆可；
  - 图片解析顺序：content.image_path → provider.render_image；
  - 渲染失败只降级、不抛出让整批投递中断。
"""

from __future__ import annotations

import inspect
import json
import os
from typing import Any

from astrbot.api import logger

from .models import (
    CONTENT_FORMS,
    FORM_IMAGE_ONLY,
    FORM_TEXT_ONLY,
    FORM_TEXT_THEN_IMAGE,
    RenderedContent,
)

# 按钮样式白名单与按钮行规范化是全仓库唯一实现：render（渲染期）与 transports（发送期）
# 共同使用，避免两套校验规则分叉。
BUTTON_STYLES = ("default", "primary", "success", "danger")


def normalize_button_rows(raw: Any) -> list[list[dict]]:
    """规范化按钮行：丢弃非法按钮与空行（render / transports 共用）。

    每条按钮输出 {id, label, data, style}：
      - label 必须为非空字符串；data 必须为 dict 且可 JSON 序列化（allow_nan=False）；
      - id 非字符串时留空字符串（发送期再补默认 id）；style 仅允许 BUTTON_STYLES。
    """
    if not isinstance(raw, list):
        return []
    rows: list[list[dict]] = []
    for raw_row in raw:
        if not isinstance(raw_row, list):
            continue
        row: list[dict] = []
        for item in raw_row:
            if not isinstance(item, dict):
                continue
            label = item.get("label")
            if not isinstance(label, str) or not label.strip():
                continue
            data = item.get("data")
            if not isinstance(data, dict):
                continue
            try:
                json.dumps(data, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError):
                continue
            raw_id = item.get("id")
            button_id = raw_id if isinstance(raw_id, str) else ""
            style = item.get("style")
            if style not in BUTTON_STYLES:
                style = "default"
            row.append({"id": button_id, "label": label, "data": data, "style": style})
        if row:
            rows.append(row)
    return rows


class Renderer:
    """把 provider 的 Content 渲染成与目标无关的 RenderedContent。"""

    def __init__(self, context: Any = None) -> None:
        self._context = context

    async def render(self, provider: Any, content: Any, ctx: Any = None) -> RenderedContent:
        meta = getattr(content, "meta", None)
        if not isinstance(meta, dict):
            meta = {}
        form = self._normalize_form(meta)
        text = await self._render_text(provider, content, ctx)
        prompt = await self._resolve_prompt(provider, content, ctx)
        image_path: str | None = None
        degraded = False
        note = ""
        if form in (FORM_TEXT_THEN_IMAGE, FORM_IMAGE_ONLY):
            image_path, img_note = await self._resolve_image(provider, content, ctx)
            if not image_path:
                degraded = True
                note = img_note or "图片不可用，已回退文字版"
        buttons = normalize_button_rows(meta.get("buttons"))
        return RenderedContent(
            text=text,
            image_path=image_path,
            prompt=prompt,
            form=form,
            degraded=degraded,
            note=note,
            buttons=buttons,
        )

    @staticmethod
    def _normalize_form(meta: dict) -> str:
        raw = meta.get("form")
        if raw is None:
            return FORM_TEXT_ONLY
        form = str(raw)
        if form not in CONTENT_FORMS:
            logger.warning(f"[推送中心][render] 未知内容形态 {raw!r}，按 text_only 处理")
            return FORM_TEXT_ONLY
        return form

    async def _render_text(self, provider: Any, content: Any, ctx: Any) -> str:
        fallback = str(getattr(content, "text", "") or "")
        fn = getattr(provider, "render_text", None)
        if not callable(fn):
            return fallback
        try:
            out = fn(content, ctx)
            if inspect.isawaitable(out):
                out = await out
        except Exception as exc:
            logger.warning(f"[推送中心][render] render_text 失败，回退 content.text: {exc}")
            return fallback
        if out is None or not str(out).strip():
            return fallback
        return str(out)

    async def _resolve_image(
        self, provider: Any, content: Any, ctx: Any
    ) -> tuple[str | None, str]:
        """解析图片：返回 (路径, 说明)。"""
        pre = getattr(content, "image_path", None)
        if pre:
            if os.path.isfile(str(pre)):
                return str(pre), ""
            logger.warning(f"[推送中心][render] content.image_path 不存在: {pre}")
        provider_note = ""
        fn = getattr(provider, "render_image", None)
        if callable(fn):
            try:
                out = fn(content, ctx)
                if inspect.isawaitable(out):
                    out = await out
            except Exception as exc:
                logger.warning(f"[推送中心][render] 图片渲染失败，回退文字版: {exc}")
                provider_note = "图片渲染失败，已回退文字版"
            else:
                if not out:
                    provider_note = "内容源未生成图片，已回退文字版"
                else:
                    path = str(out)
                    if os.path.isfile(path):
                        return path, ""
                    logger.warning(f"[推送中心][render] 渲染返回的图片文件不存在: {path}")
                    provider_note = "图片文件不存在，已回退文字版"
        else:
            provider_note = "内容源未提供图片渲染，已回退文字版"
        return None, provider_note or "图片不可用，已回退文字版"

    async def _resolve_prompt(self, provider: Any, content: Any, ctx: Any) -> str | None:
        pre = getattr(content, "prompt", None)
        if pre:
            return str(pre)
        fn = getattr(provider, "build_prompt", None)
        if not callable(fn):
            return None
        try:
            out = fn(content, ctx)
            if inspect.isawaitable(out):
                out = await out
        except Exception as exc:
            logger.warning(f"[推送中心][render] build_prompt 失败，忽略提示词: {exc}")
            return None
        return str(out) if out else None
