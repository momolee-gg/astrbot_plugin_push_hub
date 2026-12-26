"""油价自定义 HTML 海报模板入口（薄封装 hub.poster.custom）。

存储 / 校验 / 列表 / 保存 / 删除逻辑均在公共模块 hub/poster/custom.py；
本模块提供油价参数（内置风格冲突校验、允许占位符集合、默认上限）与
油价专属的预览示例数据（4 油号、历史折线、预测窗口）。

目录结构（位于油价 provider 专属数据目录下）：
- custom_templates/index.json：{"styles": [{name,key,width,height,source_filename,created_at,updated_at}]}
- custom_templates/<key>.html：模板文件
- custom_templates/previews/<key>.png：预览缓存
"""

from __future__ import annotations

import copy
import os
from datetime import date, timedelta
from typing import Any

from ...hub.poster.custom import (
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
    compute_key,
)
from ...hub.poster.custom import _now_iso as _now_iso
from ...hub.poster.custom import (
    custom_templates_dir as _generic_custom_templates_dir,
)
from ...hub.poster.custom import delete_style as _generic_delete_style
from ...hub.poster.custom import example_html as _generic_example_html
from ...hub.poster.custom import get_style as _generic_get_style
from ...hub.poster.custom import get_style_by_key as _generic_get_style_by_key
from ...hub.poster.custom import list_styles as _generic_list_styles
from ...hub.poster.custom import preview_path as _generic_preview_path
from ...hub.poster.custom import previews_dir as _generic_previews_dir
from ...hub.poster.custom import resolve_dimensions as _generic_resolve_dimensions
from ...hub.poster.custom import save_style as _generic_save_style
from ...hub.poster.custom import validate_custom_name as _generic_validate_custom_name
from ...hub.poster.custom import validate_template_html as _generic_validate_html
from .params import DEFAULT_PROVINCE


def _policy() -> CustomStylePolicy:
    """油价自定义模板策略（每次调用读取当前模块常量，支持测试打桩）。"""
    from . import poster, poster_html

    return CustomStylePolicy(
        max_styles=MAX_CUSTOM_STYLES,
        max_name_len=MAX_NAME_LEN,
        max_html_bytes=MAX_HTML_BYTES,
        min_html_bytes=MIN_HTML_BYTES,
        max_source_filename_len=MAX_SOURCE_FILENAME_LEN,
        allowed_sizes=ALLOWED_CUSTOM_SIZES,
        default_size=DEFAULT_CUSTOM_SIZE,
        allowed_placeholders=frozenset(poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS),
        reserved_name_resolver=poster.resolve_poster_style_key_strict,
        now_iso=_now_iso,
    )


def custom_templates_dir(provider_dir: Any) -> str:
    """provider 专属数据目录下的 custom_templates/ 路径；空目录返回空串。"""
    return _generic_custom_templates_dir(provider_dir, policy=_policy())


def previews_dir(provider_dir: Any) -> str:
    return _generic_previews_dir(provider_dir, policy=_policy())


def preview_path(provider_dir: Any, key: Any) -> str:
    """自定义模板预览缓存路径 custom_templates/previews/<key>.png。"""
    return _generic_preview_path(provider_dir, key, policy=_policy())


def validate_custom_name(name: Any) -> str:
    """校验风格名称并返回去空白后的名称；非法抛出 CustomStyleError(400)。"""
    return _generic_validate_custom_name(name, policy=_policy())


def resolve_dimensions(width: Any = None, height: Any = None) -> tuple[int, int]:
    """规范化画布尺寸（白名单 1080×1440 / 1080×1920 / 1080×1080 / 1440×1080）。"""
    return _generic_resolve_dimensions(width, height, policy=_policy())


def validate_template_html(html: Any) -> list[str]:
    """校验自定义模板内容，返回中文错误信息列表（空列表表示通过）。"""
    return _generic_validate_html(html, policy=_policy())


def list_styles(provider_dir: Any) -> list[dict[str, Any]]:
    """列出已保存的自定义风格（仅返回模板文件仍存在的条目）。"""
    return _generic_list_styles(provider_dir, policy=_policy())


def get_style(provider_dir: Any, name: Any) -> dict[str, Any] | None:
    """按风格名称精确查找自定义模板；不存在或模板文件缺失返回 None。"""
    return _generic_get_style(provider_dir, name, policy=_policy())


def get_style_by_key(provider_dir: Any, key: Any) -> dict[str, Any] | None:
    """按 key 精确查找自定义模板；不存在返回 None。"""
    return _generic_get_style_by_key(provider_dir, key, policy=_policy())


def save_style(
    provider_dir: Any,
    *,
    name: Any,
    html: Any,
    width: Any = None,
    height: Any = None,
    source_filename: Any = "",
) -> dict[str, Any]:
    """校验并保存自定义模板；同名覆盖保留 created_at。返回含 path 的条目。"""
    return _generic_save_style(
        provider_dir,
        name=name,
        html=html,
        width=width,
        height=height,
        source_filename=source_filename,
        policy=_policy(),
    )


def delete_style(provider_dir: Any, name: Any) -> bool:
    """按名称删除自定义风格及其模板文件/预览缓存；不存在返回 False。"""
    return _generic_delete_style(provider_dir, name, policy=_policy())


def example_template_path() -> str:
    """插件包内示例模板文件路径 views/config/custom_template_example.html。"""
    plugin_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    return os.path.join(plugin_root, "views", "config", "custom_template_example.html")


def example_html() -> str:
    """读取起步示例模板 HTML；读取失败返回空串。"""
    return _generic_example_html(example_template_path())


# 自定义模板预览用示例数据（非真实行情）：价格与预测为演示占位值，日期由
# sample_preview_data() 按当天动态生成，不写死具体日期。
SAMPLE_PREVIEW_HISTORY_PRICES: tuple[float, ...] = (
    7.72,
    7.78,
    7.84,
    7.81,
    7.90,
    7.96,
    7.99,
)


def _sample_preview_base() -> dict[str, Any]:
    """预览示例数据模板（日期 / 历史点由 sample_preview_data 按当天填充）。"""
    return {
        "province": DEFAULT_PROVINCE,
        "date": "",
        "fuels": [
            {
                "fuel": "92",
                "label": "92号汽油",
                "price": 7.99,
                "badge": "预测 ↓降约 0.24~0.26",
                "badge_kind": "down",
            },
            {
                "fuel": "95",
                "label": "95号汽油",
                "price": 8.49,
                "badge": "预测 ↓降约 0.25~0.28",
                "badge_kind": "down",
            },
            {
                "fuel": "98",
                "label": "98号汽油",
                "price": 9.29,
                "badge": "预测 ↓降约 0.26~0.29",
                "badge_kind": "down",
            },
            {
                "fuel": "0",
                "label": "0号柴油",
                "price": 7.62,
                "badge": "预测 ↓降约 0.24~0.26",
                "badge_kind": "down",
            },
        ],
        "forecast_text": "预计每吨下调约 300–330 元，以发改委公告为准",
        "countdown": {
            "text_main": "",
            "text_sub": "天",
            "days": 3,
        },
        "history": [],
        "prediction": {
            "tier": "direction",
            "direction": "down",
            "in_window": True,
            "window_date": "",
            "per_ton_min": 300,
            "per_ton_max": 330,
            "per_liter": {"92": 0.24, "95": 0.25, "98": 0.26, "0": 0.24},
        },
    }


def sample_preview_data() -> dict[str, Any]:
    """自定义模板预览用示例数据：4 油号、历史折线、down 趋势、3 天窗口。

    示例数据（非真实行情）：价格 / 涨跌 / 预测幅度为演示占位值；日期、倒计时
    与历史点日期按今天动态生成，避免写死具体日期。
    """
    today = date.today()
    window = today + timedelta(days=3)
    data = copy.deepcopy(_sample_preview_base())
    data["date"] = today.isoformat()
    data["countdown"] = {
        "text_main": (
            f"{DEFAULT_PROVINCE}：距下次调价窗口（{window.month}月{window.day}日 24时）还有"
        ),
        "text_sub": "天",
        "days": 3,
    }
    count = len(SAMPLE_PREVIEW_HISTORY_PRICES)
    data["history"] = [
        {
            "date": (today - timedelta(days=count - 1 - index)).isoformat(),
            "price": price,
        }
        for index, price in enumerate(SAMPLE_PREVIEW_HISTORY_PRICES)
    ]
    data["prediction"]["window_date"] = window.isoformat()
    return data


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
    "PREVIEWS_DIRNAME",
    "SAMPLE_PREVIEW_HISTORY_PRICES",
    "CustomStyleError",
    "compute_key",
    "custom_templates_dir",
    "delete_style",
    "example_html",
    "example_template_path",
    "get_style",
    "get_style_by_key",
    "list_styles",
    "preview_path",
    "previews_dir",
    "resolve_dimensions",
    "sample_preview_data",
    "save_style",
    "validate_custom_name",
    "validate_template_html",
]
