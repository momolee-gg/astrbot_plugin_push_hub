"""星座海报公共模块装配：把星座内容源参数注入 hub.poster。

星座专属的数据装配（poster.py 风格/调色板/选择策略/Pillow 兜底、poster_html.py
占位符上下文与模板）仍留在星座包内；模板目录、预览目录、内容源 id、路由前缀、
默认风格表在此参数化。
"""

from __future__ import annotations

import os

from ...hub.poster import PosterKit, PosterSpec, register_poster

HOROSCOPE_POSTER_PROVIDER_ID = "horoscope"

_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_ROOT = os.path.dirname(os.path.dirname(_PACKAGE_DIR))

_kit: PosterKit | None = None


def build_poster_spec() -> PosterSpec:
    """构造星座内容源的海报配置（路径 / 默认风格表 / 风格解析器参数化）。"""
    from . import params, poster, poster_html

    return PosterSpec(
        provider_id=HOROSCOPE_POSTER_PROVIDER_ID,
        template_dir=poster_html._TEMPLATE_DIR,
        preview_dir=os.path.join(_PLUGIN_ROOT, "views", "config", "poster_previews"),
        default_styles=tuple(params.DEFAULT_GEN_STYLES),
        template_files=dict(poster_html._TEMPLATE_FILES),
        template_sizes=dict(poster_html.TEMPLATE_SIZES),
        canvas_size=(poster.CANVAS_W, poster.CANVAS_H),
        default_style_key=poster.DEFAULT_STYLE_KEY,
        builtin_style_names=tuple(
            dict.fromkeys(
                list(poster._STYLE_KEY_ALIASES.keys())
                + [str(item.get("name") or "") for item in params.DEFAULT_GEN_STYLES]
            )
        ),
        allowed_preview_keys=tuple(poster.POSTER_STYLE_KEYS),
        full_page_keys=tuple(poster.POSTER_STYLE_KEYS),
        strict_style_resolver=poster.resolve_poster_style_key_strict,
        loose_style_resolver=poster.resolve_poster_style_key,
        allowed_placeholders=poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS,
        example_template_path=os.path.join(_PACKAGE_DIR, "custom_template_example.html"),
        preview_sample_data=poster_html.sample_preview_data,
        custom_preview_html_builder=poster_html.build_custom_poster_html,
        route_prefix=f"poster/{HOROSCOPE_POSTER_PROVIDER_ID}",
        legacy_route_prefixes=(),
    )


def get_poster_kit() -> PosterKit:
    """星座海报公共 Kit（首次调用时构造并注册到 hub.poster 注册表）。"""
    global _kit
    if _kit is None:
        _kit = register_poster(build_poster_spec())
    return _kit


def ensure_registered() -> PosterKit:
    """确保星座海报配置已注册到全局注册表（供路由注册前调用）。"""
    return get_poster_kit()
