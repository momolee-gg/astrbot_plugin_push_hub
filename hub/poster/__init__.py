"""海报能力公共模块：按内容源参数化，可被任意内容源复用。

对外入口：
- PosterSpec / PosterKit / register_poster / get_poster_kit（配置与渲染）
- CustomStylePolicy / CustomStyleError 及自定义模板管理函数
- TemplateStore / render_placeholders（模板仓库与占位符渲染）
- 调色板 / 字体 / 缓存工具与预览图读取工具
"""

from __future__ import annotations

from .custom import (
    ALLOWED_CUSTOM_SIZES,
    CUSTOM_TEMPLATES_DIRNAME,
    DEFAULT_CUSTOM_SIZE,
    INDEX_FILENAME,
    MAX_CUSTOM_STYLES,
    MAX_HTML_BYTES,
    MAX_NAME_LEN,
    MAX_SOURCE_FILENAME_LEN,
    MIN_HTML_BYTES,
    PREVIEWS_DIRNAME,
    CustomStyleError,
    CustomStylePolicy,
    example_html,
)
from .kit import PosterKit, PosterStyleSelection
from .palette import (
    POSTER_CACHE_KEEP_DAYS,
    POSTER_CACHE_MAX_FILES,
    POSTER_CACHE_PREFIXES,
    cleanup_poster_cache,
    make_palette,
)
from .registry import (
    get_poster_kit,
    get_poster_spec,
    has_poster_kit,
    poster_specs,
    register_poster,
    reset_poster_registry,
)
from .spec import PosterSpec
from .template import TemplateStore, render_placeholders

__all__ = [
    "ALLOWED_CUSTOM_SIZES",
    "CUSTOM_TEMPLATES_DIRNAME",
    "DEFAULT_CUSTOM_SIZE",
    "INDEX_FILENAME",
    "MAX_CUSTOM_STYLES",
    "MAX_HTML_BYTES",
    "MAX_NAME_LEN",
    "MAX_SOURCE_FILENAME_LEN",
    "MIN_HTML_BYTES",
    "POSTER_CACHE_KEEP_DAYS",
    "POSTER_CACHE_MAX_FILES",
    "POSTER_CACHE_PREFIXES",
    "PREVIEWS_DIRNAME",
    "CustomStyleError",
    "CustomStylePolicy",
    "PosterKit",
    "PosterSpec",
    "PosterStyleSelection",
    "TemplateStore",
    "cleanup_poster_cache",
    "example_html",
    "get_poster_kit",
    "get_poster_spec",
    "has_poster_kit",
    "make_palette",
    "poster_specs",
    "register_poster",
    "render_placeholders",
    "reset_poster_registry",
]
