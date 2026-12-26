"""按内容源参数化的海报公共能力入口（PosterKit）。

覆盖：列风格 / 默认风格表 / 模板与占位符渲染 / 自定义模板管理 /
内置与自定义预览图 / HTML 海报选择与截图渲染。
"""

from __future__ import annotations

import copy
import os
import re
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from astrbot.api import logger

from . import custom
from . import preview as poster_preview
from .palette import cleanup_poster_cache
from .spec import PosterSpec
from .template import (
    TemplateStore,
    file_digest,
    read_custom_template,
    render_placeholders,
)

_KEY_TEXT_RE = re.compile(r"[a-z0-9_]+")


@dataclass(frozen=True)
class PosterStyleSelection:
    """一次海报风格解析结果（内置模板或自定义模板）。"""

    style_key: str
    width: int
    height: int
    template_text: str
    template_digest: str
    background_path: str
    is_custom: bool
    custom_style: dict[str, Any] | None = None
    # 截图是否按整页内容高度（自适应高度模板）
    full_page: bool = False


class PosterKit:
    """单个内容源的海报能力集合；所有路径与风格表来自 PosterSpec。"""

    def __init__(self, spec: PosterSpec) -> None:
        self.spec = spec
        self.templates = TemplateStore(
            spec.template_dir, spec.template_files, spec.default_style_key
        )
        self.custom_policy = custom.CustomStylePolicy(
            allowed_placeholders=frozenset(spec.allowed_placeholders or ()),
            reserved_name_resolver=spec.strict_style_resolver,
        )

    # ---------- 基础属性 ----------
    @property
    def provider_id(self) -> str:
        return self.spec.provider_id

    @property
    def canvas_size(self) -> tuple[int, int]:
        return self.spec.canvas_size

    @property
    def template_sizes(self) -> Mapping[str, tuple[int, int]]:
        return self.spec.template_sizes

    @property
    def route_base(self) -> str:
        return self.spec.route_base

    @property
    def max_preview_style_len(self) -> int:
        return self.spec.max_preview_style_len

    @property
    def max_preview_bytes(self) -> int:
        return self.spec.max_preview_bytes

    def provider_dir(self, data_dir: Any) -> str:
        return self.spec.provider_dir(data_dir)

    # ---------- 风格与默认表 ----------
    def style_keys(self) -> tuple[str, ...]:
        return self.templates.keys

    def default_styles(self) -> list[dict[str, Any]]:
        """默认风格表深拷贝（供配置页恢复默认风格）。"""
        return copy.deepcopy([dict(item) for item in self.spec.default_styles])

    def builtin_style_names(self) -> tuple[str, ...]:
        """内置风格名称 / 别名表：显式配置优先，否则取默认风格表名称。"""
        names = tuple(str(name) for name in self.spec.builtin_style_names if name)
        if names:
            return names
        derived = (
            str(item.get("name") or "")
            for item in self.spec.default_styles
            if isinstance(item, Mapping)
        )
        return tuple(name for name in derived if name)

    def is_builtin_style_name(self, name: Any) -> bool:
        text = str(name or "").strip()
        if not text:
            return False
        if self.spec.strict_style_resolver is not None:
            try:
                return bool(self.spec.strict_style_resolver(text))
            except Exception:
                return False
        return text in self.builtin_style_names()

    def resolve_builtin_key(self, style_name: Any) -> str:
        """内置风格严格解析为模板 key；未知返回空串。"""
        if self.spec.strict_style_resolver is not None:
            return str(self.spec.strict_style_resolver(style_name) or "")
        text = str(style_name or "").strip()
        if text and (self.templates.has_key(text) or text in self.builtin_style_names()):
            return text
        return ""

    def resolve_style_key(self, style_name: Any) -> str:
        """宽松解析为模板 key（未知回退默认 key，由调用方再校验存在性）。"""
        if self.spec.loose_style_resolver is not None:
            key = str(self.spec.loose_style_resolver(style_name) or "")
            if key:
                return key
        key = self.resolve_builtin_key(style_name)
        return key or self.spec.default_style_key

    def template_size(self, style_key: Any) -> tuple[int, int]:
        return self.template_sizes.get(str(style_key or ""), self.canvas_size)

    # ---------- 模板与占位符 ----------
    def template_path(self, style_key: Any) -> str:
        return self.templates.path(style_key)

    def read_template(self, style_key: Any) -> str:
        return self.templates.read_text(style_key)

    def template_digest(self, style_key: Any) -> str:
        return self.templates.digest(style_key)

    def render_template(self, template_text: str, replacements: Mapping[str, Any]) -> str:
        return render_placeholders(template_text, replacements)

    # ---------- 自定义模板 ----------
    def custom_templates_dir(self, provider_dir: Any) -> str:
        return custom.custom_templates_dir(provider_dir, policy=self.custom_policy)

    def previews_dir(self, provider_dir: Any) -> str:
        return custom.previews_dir(provider_dir, policy=self.custom_policy)

    def custom_preview_path(self, provider_dir: Any, key: Any) -> str:
        return custom.preview_path(provider_dir, key, policy=self.custom_policy)

    def list_custom_styles(self, provider_dir: Any) -> list[dict[str, Any]]:
        return custom.list_styles(provider_dir, policy=self.custom_policy)

    def get_custom_style(self, provider_dir: Any, name: Any) -> dict[str, Any] | None:
        return custom.get_style(provider_dir, name, policy=self.custom_policy)

    def get_custom_style_by_key(self, provider_dir: Any, key: Any) -> dict[str, Any] | None:
        return custom.get_style_by_key(provider_dir, key, policy=self.custom_policy)

    def save_custom_style(
        self,
        provider_dir: Any,
        *,
        name: Any,
        html: Any,
        width: Any = None,
        height: Any = None,
        source_filename: Any = "",
    ) -> dict[str, Any]:
        return custom.save_style(
            provider_dir,
            name=name,
            html=html,
            width=width,
            height=height,
            source_filename=source_filename,
            policy=self.custom_policy,
        )

    def delete_custom_style(self, provider_dir: Any, name: Any) -> bool:
        return custom.delete_style(provider_dir, name, policy=self.custom_policy)

    def example_html(self) -> str:
        return custom.example_html(self.spec.example_template_path)

    def resolve_custom_style(
        self, style_name: Any, provider_dir: Any
    ) -> dict[str, Any] | None:
        """按名称解析内容源数据目录下的自定义模板；内置/不存在返回 None。"""
        base = str(provider_dir or "").strip()
        text = str(style_name or "").strip()
        if not base or not text:
            return None
        try:
            if self.resolve_builtin_key(text):
                return None
            style = self.get_custom_style(base, text)
        except Exception:
            return None
        if not style:
            return None
        path = str(style.get("path") or "").strip()
        try:
            if not path or not os.path.isfile(path) or os.path.getsize(path) <= 0:
                return None
        except OSError:
            return None
        canvas_w, canvas_h = self.canvas_size
        try:
            width = int(style.get("width"))
            height = int(style.get("height"))
        except (TypeError, ValueError):
            width, height = canvas_w, canvas_h
        if width <= 0 or height <= 0:
            width, height = canvas_w, canvas_h
        return {
            "name": str(style.get("name") or text),
            "key": str(style.get("key") or ""),
            "path": path,
            "width": width,
            "height": height,
            "source_filename": str(style.get("source_filename") or ""),
            "created_at": str(style.get("created_at") or ""),
            "updated_at": str(style.get("updated_at") or ""),
        }

    # ---------- 预览图 ----------
    def preview_style_key(self, style: Any) -> str:
        """把风格名/别名解析为内置模板 key；非法或不在白名单返回空串。"""
        try:
            key = self.resolve_builtin_key(style)
        except Exception:
            key = ""
        key_text = str(key or "").strip()
        allowed = tuple(self.spec.allowed_preview_keys or self.templates.keys)
        if not key_text or (allowed and key_text not in allowed):
            return ""
        if not _KEY_TEXT_RE.fullmatch(key_text):
            return ""
        return key_text

    def builtin_preview_path(self, key: Any) -> str:
        key_text = str(key or "").strip()
        if not key_text or not _KEY_TEXT_RE.fullmatch(key_text):
            return ""
        return os.path.join(self.spec.preview_dir, f"{key_text}.png")

    def builtin_preview_data_uri(self, key: Any) -> str:
        path = self.builtin_preview_path(key)
        if not path:
            return ""
        return poster_preview.read_builtin_preview_data_uri(
            path, max_bytes=self.max_preview_bytes
        )

    def sample_preview_data(self) -> dict[str, Any]:
        provider = self.spec.preview_sample_data
        if provider is None:
            return {}
        data = provider()
        return data if isinstance(data, dict) else {}

    def build_custom_preview_html(
        self,
        template_text: str,
        sample: dict[str, Any],
        *,
        style_key: str,
        style_name: str,
        date_str: str,
    ) -> str:
        builder = self.spec.custom_preview_html_builder
        if builder is None:
            raise RuntimeError("未配置自定义模板预览构建器")
        return builder(
            template_text,
            sample,
            style_key=style_key,
            style_name=style_name,
            date_str=date_str,
        )

    # ---------- HTML 装配与渲染 ----------
    def build_poster_html(
        self,
        data: Any,
        *,
        replacements_builder: Callable[..., dict[str, str]],
        style_name: Any = "",
        background_path: Any = "",
        date_str: str = "",
        provider_dir: str = "",
    ) -> str:
        """按风格名构建完整 HTML：内置走内容源模板，自定义走上传模板（忽略背景）。"""
        data_dict = data if isinstance(data, dict) else {}
        builtin_key = self.resolve_builtin_key(style_name)
        custom_style = None
        if not builtin_key and provider_dir:
            custom_style = self.resolve_custom_style(style_name, provider_dir)
        if custom_style is not None:
            template_text = read_custom_template(custom_style.get("path"))
            if template_text:
                key = str(custom_style.get("key") or "").strip() or "custom_template"
                replacements = replacements_builder(
                    data_dict,
                    style_key=key,
                    background_path="",
                    date_str=date_str,
                )
                return self.render_template(template_text, replacements)
        if builtin_key and self.templates.has_key(builtin_key):
            palette_key = builtin_key
        else:
            palette_key = self.resolve_style_key(style_name)
            if not self.templates.has_key(palette_key):
                palette_key = self.spec.default_style_key
        template = self.read_template(palette_key)
        replacements = replacements_builder(
            data_dict,
            style_key=palette_key,
            background_path=background_path,
            date_str=date_str,
        )
        return self.render_template(template, replacements)

    def select_style(
        self,
        style_name: Any,
        *,
        provider_dir: str = "",
        background_path: Any = None,
    ) -> PosterStyleSelection:
        """解析风格为渲染色选择（内置模板或自定义模板 + 尺寸 + 摘要 + 背景）。"""
        builtin_key = self.resolve_builtin_key(style_name)
        custom_style = None
        if not builtin_key and provider_dir:
            custom_style = self.resolve_custom_style(style_name, provider_dir)
        canvas_w, canvas_h = self.canvas_size
        template_text = ""
        use_custom = False
        style_key = ""
        width, height = canvas_w, canvas_h
        template_digest = ""
        bg_path = ""
        full_page = False
        if custom_style is not None:
            template_path = custom_style.get("path")
            template_text = read_custom_template(template_path)
            if template_text:
                use_custom = True
                style_key = str(custom_style.get("key") or "").strip() or "custom_template"
                width = int(custom_style.get("width") or canvas_w)
                height = int(custom_style.get("height") or canvas_h)
                template_digest = file_digest(template_path)
                bg_path = ""
            else:
                custom_style = None
        if not use_custom:
            if builtin_key and self.templates.has_key(builtin_key):
                style_key = builtin_key
            else:
                style_key = self.resolve_style_key(style_name)
                if not self.templates.has_key(style_key):
                    style_key = self.spec.default_style_key
            width, height = self.template_size(style_key)
            template_digest = self.template_digest(style_key)
            full_page = style_key in tuple(self.spec.full_page_keys or ())
            bg_path = str(background_path or "").strip()
            if bg_path and (not os.path.isfile(bg_path) or os.path.getsize(bg_path) <= 0):
                bg_path = ""
        return PosterStyleSelection(
            style_key=style_key,
            width=width,
            height=height,
            template_text=template_text,
            template_digest=template_digest,
            background_path=bg_path,
            is_custom=use_custom,
            custom_style=custom_style,
            full_page=full_page,
        )

    async def render_poster_html(
        self,
        data: Any,
        *,
        build_html: Callable[[PosterStyleSelection], str],
        filename_builder: Callable[[PosterStyleSelection], str],
        background_path: Any = None,
        out_dir: str = "",
        style_name: Any = "",
        date_str: str = "",
        provider_dir: str = "",
    ) -> str | None:
        """公共 HTML 海报渲染流程：选风格 → 缓存复用 → 构建 → 截图 → 清理。"""
        try:
            from .. import htmlshot

            selection = self.select_style(
                style_name,
                provider_dir=provider_dir,
                background_path=background_path,
            )
            target_dir = str(out_dir or "").strip() or tempfile.gettempdir()
            os.makedirs(target_dir, exist_ok=True)
            filename = filename_builder(selection)
            path = os.path.join(target_dir, filename)
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                cleanup_poster_cache(target_dir)
                return path
            html_text = build_html(selection)
            shot_kwargs: dict[str, Any] = {
                "width": selection.width,
                "height": selection.height,
                "data_dir": provider_dir,
            }
            # 仅自适应高度模板传 full_page，保持固定高度海报原有截图调用口径
            if selection.full_page:
                shot_kwargs["full_page"] = True
            ok = await htmlshot.render_html_to_png(html_text, path, **shot_kwargs)
            if ok and os.path.isfile(path) and os.path.getsize(path) > 0:
                cleanup_poster_cache(target_dir)
                return path
            return None
        except Exception as exc:
            logger.warning(f"[推送中心][{self.spec.provider_id}] HTML 海报渲染失败: {exc}")
            return None
