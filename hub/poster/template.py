"""海报模板仓库与占位符渲染公共件。

- TemplateStore：按内容源参数化模板目录 / 模板文件映射 / 默认 key；
- render_placeholders：{{NAME}} 占位符替换（未提供占位符原样保留）；
- read_template_text / file_digest / read_custom_template：模板读取与摘要。
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Mapping

PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_]+)\}\}")

_TEMPLATE_CACHE: dict[str, str] = {}


def read_template_text(path: str) -> str:
    cached = _TEMPLATE_CACHE.get(path)
    if cached is not None:
        return cached
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    _TEMPLATE_CACHE[path] = text
    return text


def clear_template_cache() -> None:
    _TEMPLATE_CACHE.clear()


def read_custom_template(path: Any) -> str:
    """按路径读取自定义模板文件内容；失败返回空串。"""
    target = str(path or "").strip()
    if not target:
        return ""
    try:
        with open(target, "r", encoding="utf-8") as handle:
            return handle.read()
    except Exception:
        return ""


def file_digest(path: Any) -> str:
    """读取文件内容摘要（用于自定义模板缓存文件名）。"""
    try:
        with open(str(path or ""), "rb") as handle:
            return hashlib.md5(handle.read()).hexdigest()[:8]
    except Exception:
        return ""


def render_placeholders(template: str, replacements: Mapping[str, Any]) -> str:
    """把模板里的 {{NAME}} 替换为 replacements 中的值；未提供则原样保留。"""
    text = template if isinstance(template, str) else ""
    mapping = replacements if isinstance(replacements, Mapping) else {}
    return PLACEHOLDER_RE.sub(
        lambda match: mapping.get(match.group(1), match.group(0)), text
    )


class TemplateStore:
    """按内容源参数化的内置海报模板仓库。"""

    def __init__(
        self,
        template_dir: str,
        template_files: Mapping[str, str],
        default_key: str = "",
    ) -> None:
        self.template_dir = str(template_dir or "")
        self.template_files: dict[str, str] = dict(template_files or {})
        self.default_key = str(default_key or "")
        if not self.default_key or self.default_key not in self.template_files:
            self.default_key = next(iter(self.template_files), "")

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self.template_files.keys())

    def has_key(self, key: Any) -> bool:
        return str(key or "") in self.template_files

    def path(self, key: Any) -> str:
        """模板文件路径；未知 key 或文件缺失时回退默认模板。"""
        key_text = str(key or "")
        name = self.template_files.get(key_text) or self.template_files.get(
            self.default_key, ""
        )
        if not name:
            return ""
        path = os.path.join(self.template_dir, name)
        fallback_name = self.template_files.get(self.default_key, "")
        if not os.path.isfile(path) and key_text != self.default_key and fallback_name:
            path = os.path.join(self.template_dir, fallback_name)
        return path

    def read_text(self, key: Any) -> str:
        return read_template_text(self.path(key))

    def digest(self, key: Any) -> str:
        try:
            payload = self.read_text(key)
        except Exception:
            return ""
        return hashlib.md5(payload.encode("utf-8", errors="ignore")).hexdigest()[:8]
