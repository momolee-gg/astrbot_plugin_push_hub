"""油价确定性海报渲染（N5，Pillow）。

- AI 只负责生成无文字背景与装饰插画（按天缓存由 provider 负责调用与落盘）；
- 本模块用 Pillow 确定性排版标题、副标题胶囊、价格卡片、预测条与倒计时条，
  保证文字/数字/卡片位置稳定、不依赖 AI 生成文字；
- 未安装 Pillow / 字体加载失败 / 绘制异常一律返回 None 安全降级（文字照常发送）。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from datetime import date
from typing import Any

from astrbot.api import logger

from . import content
from .charts import FONT_CANDIDATES

# 画布与版式固定为 3:4（1080×1440），不开放配置；改动需同步
# poster_html.TEMPLATE_SIZES（旧 5 套同为 3:4）与测试中的版式范围断言。
CANVAS_W = 1080
CANVAS_H = 1440

# 海报缓存清理：posters/ 下 poster_* / poster_html_* / bg_* 统一按此上限回收
POSTER_CACHE_KEEP_DAYS = 30
POSTER_CACHE_MAX_FILES = 200
_POSTER_CACHE_PREFIXES = ("poster_", "poster_html_", "bg_")

# 确定性版式参数（底部锚定：倒计时条贴近底边，预测条在其上方，数据卡自顶向下铺满）
MARGIN_X = 24.0
CARD_TOP = 374.0
CARD_PAD_X = 22.0
CARD_PAD_V = 14.0
CARD_RADIUS = 36.0
BAR_RADIUS = 28.0
BOTTOM_MARGIN = 24.0
COUNTDOWN_H = 152.0
BARS_GAP = 20.0
CARD_FORECAST_GAP = 20.0
FORECAST_FONT_SIZE = 40
FORECAST_PAD_V = 28.0
FORECAST_LINE_H = 56.0
FORECAST_ICON_X = 68.0
FORECAST_ICON_SCALE = 31.0
FORECAST_TEXT_X = 120.0
COUNTDOWN_ICON_X = 72.0
COUNTDOWN_TEXT_X = 128.0

# 字体候选：粗体/常规无衬线、衬线（Noto CJK 优先 + Windows/macOS/Linux 常见回退）
FONT_SANS_BOLD_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
) + FONT_CANDIDATES

FONT_SANS_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
) + FONT_CANDIDATES

FONT_SERIF_BOLD_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/System/Library/Fonts/Songti.ttc",
)

FONT_SERIF_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\simfang.ttf",
    "/System/Library/Fonts/Songti.ttc",
)


# ======================== 配色模板 ========================


def _make_palette(key: str, **kwargs: Any) -> dict[str, Any]:
    palette: dict[str, Any] = {"key": key}
    palette.update(kwargs)
    return palette


POSTER_PALETTES: dict[str, dict[str, Any]] = {
    "red_promo": _make_palette(
        "red_promo",
        name="红色促销",
        gradient=((232, 40, 38), (166, 14, 22)),
        accent=(255, 214, 79),
        title=(255, 224, 92),
        title_stroke=(122, 12, 16),
        title_shadow=(96, 8, 12),
        title_font="sans",
        body_font="sans",
        subtitle_bg=(255, 255, 255),
        subtitle_fg=(198, 22, 26),
        subtitle_outline=None,
        card_bg=(255, 255, 255),
        card_border=None,
        card_shadow=(126, 12, 16),
        divider=(242, 232, 228),
        label_bg=(221, 38, 34),
        label_bg_map={
            "92": (46, 160, 90),
            "95": (47, 111, 237),
            "98": (139, 92, 246),
            "0": (16, 128, 120),
        },
        label_fg=(255, 255, 255),
        muted=(138, 126, 126),
        value=(206, 24, 26),
        badges={
            "down": ((232, 247, 238), (21, 150, 70)),
            "up": ((253, 236, 236), (217, 48, 37)),
            "flat": ((255, 244, 214), (166, 103, 8)),
            "official": ((233, 240, 255), (40, 86, 200)),
            "neutral": ((240, 240, 244), (110, 112, 124)),
        },
        forecast_bg=(255, 224, 92),
        forecast_fg=(92, 56, 0),
        forecast_icon=(232, 108, 12),
        forecast_border=None,
        countdown_bg=(43, 107, 228),
        countdown_fg=(255, 255, 255),
        countdown_accent=(255, 226, 96),
        countdown_icon=(255, 255, 255),
        countdown_border=None,
        fallback_style="rays",
    ),
    "sky_cartoon": _make_palette(
        "sky_cartoon",
        name="晴空卡通",
        gradient=((156, 222, 255), (70, 170, 244)),
        accent=(255, 255, 255),
        title=(255, 255, 255),
        title_stroke=(28, 118, 204),
        title_shadow=(36, 120, 196),
        title_font="sans",
        body_font="sans",
        subtitle_bg=(255, 255, 255),
        subtitle_fg=(32, 120, 200),
        subtitle_outline=None,
        card_bg=(255, 255, 255),
        card_border=(214, 236, 255),
        card_shadow=(58, 138, 208),
        divider=(226, 240, 252),
        label_bg=(61, 155, 240),
        label_fg=(255, 255, 255),
        muted=(118, 142, 166),
        value=(229, 57, 53),
        badges={
            "down": ((224, 247, 232), (24, 150, 76)),
            "up": ((253, 232, 232), (224, 60, 50)),
            "flat": ((255, 243, 205), (177, 110, 10)),
            "official": ((228, 240, 255), (36, 102, 202)),
            "neutral": ((236, 242, 248), (110, 125, 142)),
        },
        forecast_bg=(255, 245, 184),
        forecast_fg=(112, 78, 10),
        forecast_icon=(245, 166, 20),
        forecast_border=None,
        countdown_bg=(255, 221, 230),
        countdown_fg=(190, 62, 92),
        countdown_accent=(226, 70, 102),
        countdown_icon=(226, 70, 102),
        countdown_border=None,
        fallback_style="clouds",
    ),
    "cream_minimal": _make_palette(
        "cream_minimal",
        name="米白简约",
        gradient=((248, 243, 233), (235, 227, 213)),
        accent=(198, 176, 146),
        title=(43, 39, 35),
        title_stroke=None,
        title_shadow=None,
        title_font="serif",
        body_font="serif",
        subtitle_bg=(255, 253, 248),
        subtitle_fg=(92, 46, 38),
        subtitle_outline=(219, 208, 190),
        card_bg=(255, 253, 248),
        card_border=(222, 212, 196),
        card_shadow=(208, 196, 176),
        divider=(232, 224, 210),
        label_bg=(140, 47, 57),
        label_fg=(255, 250, 244),
        muted=(150, 140, 128),
        value=(32, 30, 28),
        badges={
            "down": ((238, 246, 238), (52, 120, 84)),
            "up": ((250, 236, 234), (158, 48, 44)),
            "flat": ((246, 240, 226), (140, 106, 48)),
            "official": ((236, 240, 246), (62, 84, 120)),
            "neutral": ((240, 236, 228), (130, 120, 108)),
        },
        forecast_bg=(241, 233, 219),
        forecast_fg=(92, 62, 48),
        forecast_icon=(150, 74, 52),
        forecast_border=None,
        countdown_bg=(232, 224, 210),
        countdown_fg=(72, 56, 46),
        countdown_accent=(140, 47, 57),
        countdown_icon=(140, 47, 57),
        countdown_border=None,
        fallback_style="minimal",
    ),
    "warm_watercolor": _make_palette(
        "warm_watercolor",
        name="暖彩水彩",
        gradient=((255, 192, 130), (255, 148, 108)),
        accent=(255, 236, 200),
        title=(232, 82, 46),
        title_stroke=(255, 246, 228),
        title_shadow=(198, 96, 50),
        title_font="sans",
        body_font="sans",
        subtitle_bg=(255, 246, 232),
        subtitle_fg=(196, 74, 34),
        subtitle_outline=None,
        card_bg=(255, 247, 235),
        card_border=None,
        card_shadow=(194, 112, 68),
        divider=(243, 226, 206),
        label_bg=(240, 122, 60),
        label_fg=(255, 255, 255),
        muted=(156, 120, 96),
        value=(194, 69, 30),
        badges={
            "down": ((232, 244, 226), (74, 140, 72)),
            "up": ((252, 232, 222), (206, 64, 40)),
            "flat": ((255, 240, 206), (168, 104, 28)),
            "official": ((240, 236, 250), (108, 78, 164)),
            "neutral": ((246, 238, 228), (140, 116, 98)),
        },
        forecast_bg=(255, 232, 184),
        forecast_fg=(110, 68, 30),
        forecast_icon=(232, 124, 36),
        forecast_border=None,
        countdown_bg=(255, 211, 168),
        countdown_fg=(112, 66, 38),
        countdown_accent=(194, 69, 30),
        countdown_icon=(194, 69, 30),
        countdown_border=None,
        fallback_style="watercolor",
    ),
    "deep_night": _make_palette(
        "deep_night",
        name="深蓝夜色",
        gradient=((10, 24, 56), (26, 52, 104)),
        accent=(255, 205, 100),
        title=(255, 211, 107),
        title_stroke=(8, 16, 38),
        title_shadow=None,
        title_glow=(122, 86, 24),
        title_font="sans",
        body_font="sans",
        subtitle_bg=(18, 38, 78),
        subtitle_fg=(255, 214, 120),
        subtitle_outline=(245, 193, 92),
        card_bg=(16, 34, 70),
        card_border=(245, 193, 92),
        card_shadow=(4, 10, 26),
        divider=(38, 62, 108),
        label_bg=(245, 193, 92),
        label_fg=(16, 34, 70),
        muted=(160, 176, 208),
        value=(255, 217, 122),
        badges={
            "down": ((18, 60, 52), (110, 226, 168)),
            "up": ((74, 30, 38), (255, 140, 132)),
            "flat": ((70, 58, 28), (255, 206, 110)),
            "official": ((26, 48, 96), (140, 190, 255)),
            "neutral": ((34, 50, 86), (170, 186, 216)),
        },
        forecast_bg=(22, 42, 84),
        forecast_fg=(255, 220, 140),
        forecast_icon=(255, 196, 84),
        forecast_border=(154, 124, 62),
        countdown_bg=(20, 40, 80),
        countdown_fg=(255, 224, 150),
        countdown_accent=(255, 205, 100),
        countdown_icon=(255, 205, 100),
        countdown_border=(154, 124, 62),
        fallback_style="night",
    ),
}

_PRESET_STYLE_NAMES: tuple[str, ...] = tuple(
    palette["name"] for palette in POSTER_PALETTES.values()
)

_PALETTE_ALIASES: dict[str, str] = {
    "红色促销": "red_promo",
    "红色促销风": "red_promo",
    "红金促销": "red_promo",
    "红金促销风": "red_promo",
    "红金": "red_promo",
    "red_promo": "red_promo",
    "晴空卡通": "sky_cartoon",
    "晴空卡通风": "sky_cartoon",
    "冰蓝霓虹风": "sky_cartoon",
    "冰蓝霓虹": "sky_cartoon",
    "sky_cartoon": "sky_cartoon",
    "米白简约": "cream_minimal",
    "米白简约风": "cream_minimal",
    "cream_minimal": "cream_minimal",
    "暖彩水彩": "warm_watercolor",
    "暖彩水彩风": "warm_watercolor",
    "warm_watercolor": "warm_watercolor",
    "深蓝夜色": "deep_night",
    "深蓝夜色风": "deep_night",
    "深色科技风": "deep_night",
    "深色科技": "deep_night",
    "deep_night": "deep_night",
    # 新 5 套内置 HTML 模板（自带背景）映射到近似 Pillow 兜底色板
    "手账种草风": "warm_watercolor",
    "手账种草": "warm_watercolor",
    "手账风": "warm_watercolor",
    "planner_journal": "warm_watercolor",
    "汽车杂志风": "deep_night",
    "汽车杂志": "deep_night",
    "auto_magazine": "deep_night",
    "民生提醒风": "sky_cartoon",
    "民生提醒": "sky_cartoon",
    "livelihood_notice": "sky_cartoon",
    "通勤插画风格": "sky_cartoon",
    "通勤插画": "sky_cartoon",
    "commute_illustration": "sky_cartoon",
    "国潮水墨风": "cream_minimal",
    "国潮水墨": "cream_minimal",
    "ink_guochao": "cream_minimal",
}


def resolve_palette(style_name: Any) -> dict[str, Any]:
    """把风格名映射为内置配色模板；未知名称回退「红色促销」。"""
    text = str(style_name or "").strip()
    key = _PALETTE_ALIASES.get(text)
    if key is None:
        lowered = text.lower()
        if "晴空" in text or "冰蓝" in text or "sky" in lowered:
            key = "sky_cartoon"
        elif "米白" in text or "简约" in text or "cream" in lowered or "minimal" in lowered:
            key = "cream_minimal"
        elif "水彩" in text or "暖彩" in text or "water" in lowered:
            key = "warm_watercolor"
        elif (
            "深蓝" in text
            or "夜色" in text
            or "深色" in text
            or "night" in lowered
            or "tech" in lowered
        ):
            key = "deep_night"
        elif "红" in text or "促销" in text or "red" in lowered:
            key = "red_promo"
        else:
            key = "red_promo"
    return POSTER_PALETTES[key]


# ======================== HTML 模板风格 key 映射 ========================

POSTER_STYLE_KEYS: tuple[str, ...] = (
    "red_promo",
    "sky_cartoon",
    "cream_minimal",
    "warm_watercolor",
    "deep_night",
    "planner_journal",
    "auto_magazine",
    "livelihood_notice",
    "commute_illustration",
    "ink_guochao",
)

# 支持 AI 生成背景的旧 5 套风格；新 5 套为内置自带背景 HTML 模板
_AI_BACKGROUND_STYLE_KEYS: tuple[str, ...] = (
    "red_promo",
    "sky_cartoon",
    "cream_minimal",
    "warm_watercolor",
    "deep_night",
)

# 规范 key 映射（新 5 套 key/名称覆盖 _PALETTE_ALIASES 里的 Pillow 色板映射）
_STYLE_KEY_ALIASES: dict[str, str] = {
    **_PALETTE_ALIASES,
    "planner_journal": "planner_journal",
    "手账种草风": "planner_journal",
    "手账种草": "planner_journal",
    "手账风": "planner_journal",
    "auto_magazine": "auto_magazine",
    "汽车杂志风": "auto_magazine",
    "汽车杂志": "auto_magazine",
    "livelihood_notice": "livelihood_notice",
    "民生提醒风": "livelihood_notice",
    "民生提醒": "livelihood_notice",
    "commute_illustration": "commute_illustration",
    "通勤插画风格": "commute_illustration",
    "通勤插画": "commute_illustration",
    "ink_guochao": "ink_guochao",
    "国潮水墨风": "ink_guochao",
    "国潮水墨": "ink_guochao",
}


def resolve_poster_style_key(style_name: Any) -> str:
    """把风格名映射为 10 套内置 HTML 模板规范 key 之一；未知回退 red_promo。"""
    text = str(style_name or "").strip()
    if not text:
        return "red_promo"
    exact = _STYLE_KEY_ALIASES.get(text)
    if exact:
        return exact
    palette_key = str(resolve_palette(text).get("key") or "red_promo")
    if palette_key in POSTER_STYLE_KEYS:
        return palette_key
    return "red_promo"


def resolve_poster_style_key_strict(style_name: Any) -> str:
    """仅精确匹配内置风格名/key/别名（不做模糊回退），未知返回空串；用于预览图解析。"""
    text = str(style_name or "").strip()
    if not text:
        return ""
    return _STYLE_KEY_ALIASES.get(text, "")


def style_supports_ai_background(style_name: Any) -> bool:
    """旧 5 套 key/名称/别名支持 AI 背景；新 5 套不使用 AI 背景；未知按旧逻辑 True。"""
    return resolve_poster_style_key(style_name) in _AI_BACKGROUND_STYLE_KEYS


def style_pillow_palette_key(style_name: Any) -> str:
    """Pillow 兜底色板 key（新 5 套映射到近似现有色板）。"""
    return str(resolve_palette(style_name).get("key") or "red_promo")


# ======================== 背景提示词 ========================

NO_TEXT_CLAUSE = (
    "只画背景和装饰插画，绝对不要出现任何文字、数字、字母、符号、标签、卡片、表格"
    "（画面中无任何文字元素）"
)

_BUILTIN_BG_PROMPTS: dict[str, str] = {
    "red_promo": (
        "竖版 3:4 手机海报背景插画。" + NO_TEXT_CLAUSE + "。"
        "高饱和中国红渐变底色，顶部左右两侧与边角绘制金色警灯、喇叭装饰、"
        "斜向金色射线和光斑，不要占据顶部中央，顶部中央保持简洁留白（用于后期叠加标题）；"
        "画面中部大面积简洁留白（用于后期叠加信息卡片）；"
        "底部约下方四分之一绘制加油站、油枪与彩带装饰插画，整体醒目促销氛围、红金配色。"
    ),
    "sky_cartoon": (
        "竖版 3:4 手机海报背景插画。" + NO_TEXT_CLAUSE + "。"
        "明亮天蓝色天空渐变背景，顶部左右两侧绘制白色云朵与太阳，"
        "顶部中央保持简洁留白（用于后期叠加标题）；"
        "画面中部大面积简洁留白（用于后期叠加信息卡片）；"
        "底部约下方四分之一绘制卡通加油站、小汽车与绿树草地插画，圆润可爱的卡通风格。"
    ),
    "cream_minimal": (
        "竖版 3:4 手机海报背景插画。" + NO_TEXT_CLAUSE + "。"
        "米白色细腻纸感背景，极简留白，顶部两侧绘制细线边框与少量暗红小圆点装饰，"
        "顶部中央保持简洁留白（用于后期叠加标题）；"
        "画面中部保持简洁留白（用于后期叠加信息卡片）；"
        "底部约下方四分之一绘制极简细线植物与浅色几何线条装饰，干净克制。"
    ),
    "warm_watercolor": (
        "竖版 3:4 手机海报背景插画。" + NO_TEXT_CLAUSE + "。"
        "暖橙色水彩晕染背景，柔和笔触与浅黄、橘红水彩斑块，"
        "顶部左右两侧绘制暖色光晕与水彩笔触，顶部中央保持简洁留白（用于后期叠加标题）；"
        "画面中部大面积简洁留白（用于后期叠加信息卡片）；"
        "底部约下方四分之一绘制淡雅绿植与暖色水彩插画。"
    ),
    "deep_night": (
        "竖版 3:4 手机海报背景插画。" + NO_TEXT_CLAUSE + "。"
        "深蓝色夜空渐变背景，顶部左右两侧与边角绘制金色警灯与金色星点、柔和月光光晕，"
        "顶部中央保持简洁留白（用于后期叠加标题）；"
        "画面中部大面积简洁留白（用于后期叠加信息卡片）；"
        "底部约下方四分之一绘制城市剪影与加油站夜景插画。"
    ),
}


def background_prompt_for_style(style: Any) -> str:
    """生成 AI 背景/装饰插画提示词（严格无文字）。

    - 预设风格名（含旧预设别名）或空 prompt：使用内置无文字背景 prompt；
    - 自定义风格名：使用其 prompt 描述 + 严格无文字约束。
    """
    name = ""
    body = ""
    if isinstance(style, dict):
        name = str(style.get("name") or style.get("style") or "").strip()
        body = str(style.get("prompt") or "").strip()
    else:
        name = str(style or "").strip()
    palette = resolve_palette(name)
    is_preset = not body or name in _PRESET_STYLE_NAMES or name in _PALETTE_ALIASES
    if is_preset:
        return _BUILTIN_BG_PROMPTS[palette["key"]]
    custom = body.replace("{content}", "").strip()
    if not custom:
        return _BUILTIN_BG_PROMPTS[palette["key"]]
    return (
        f"竖版 3:4 手机海报背景插画。风格描述：{custom}。"
        + NO_TEXT_CLAUSE
        + "。画面中部保持简洁留白（用于后期叠加信息卡片），"
        "顶部和底部可绘制与风格一致的简洁装饰插画。"
    )


# ======================== 通用绘图辅助 ========================


def _blend(
    c1: tuple[int, int, int], c2: tuple[int, int, int], alpha: float
) -> tuple[int, int, int]:
    a = max(0.0, min(1.0, float(alpha)))
    return tuple(int(round(c1[i] * (1 - a) + c2[i] * a)) for i in range(3))


def _safe_name(text: Any, fallback: str = "oil") -> str:
    raw = str(text or "").strip()
    cleaned = "".join(ch for ch in raw if ch not in '\\/:*?"<>|' and ch not in "\r\n\t")
    return cleaned or fallback


def _normalize_day(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            pass
    return text or date.today().isoformat()


def _parse_day(value: Any) -> date | None:
    text = str(value or "").strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _load_font_from(image_font: Any, candidates: tuple[str, ...], size: int) -> Any | None:
    for path in candidates:
        try:
            if not os.path.isfile(path):
                continue
            return image_font.truetype(path, size)
        except Exception:
            continue
    return None


def _font(
    image_font: Any,
    kind: str,
    size: int,
    cache: dict[tuple[str, int, bool], Any],
    *,
    serif: bool = False,
) -> Any:
    size = max(12, int(size))
    key = (kind, size, serif)
    if key in cache:
        return cache[key]
    bold = kind != "regular"
    if serif:
        primary = FONT_SERIF_BOLD_CANDIDATES if bold else FONT_SERIF_CANDIDATES
    else:
        primary = FONT_SANS_BOLD_CANDIDATES if bold else FONT_SANS_CANDIDATES
    font = _load_font_from(image_font, primary, size)
    if font is None:
        fallback = FONT_SANS_BOLD_CANDIDATES if bold else FONT_SANS_CANDIDATES
        font = _load_font_from(image_font, fallback, size)
    if font is None:
        font = _load_font_from(image_font, FONT_CANDIDATES, size)
    if font is None:
        try:
            font = image_font.load_default()
        except Exception:
            font = None
    if font is None:
        raise RuntimeError("无可用字体")
    cache[key] = font
    return font


def _text_w(draw: Any, text: str, font: Any) -> float:
    if not text:
        return 0.0
    try:
        return float(draw.textlength(text, font=font))
    except Exception:
        try:
            box = draw.textbbox((0, 0), text, font=font)
            return float(box[2] - box[0])
        except Exception:
            return float(len(text) * 20)


def _text_metrics(draw: Any, text: str, font: Any) -> tuple[float, float, float, float]:
    try:
        box = draw.textbbox((0, 0), text, font=font)
        return (
            float(box[2] - box[0]),
            float(box[3] - box[1]),
            float(box[0]),
            float(box[1]),
        )
    except Exception:
        return (_text_w(draw, text, font), 20.0, 0.0, 0.0)


def _draw_text(
    draw: Any,
    xy: tuple[float, float],
    text: str,
    font: Any,
    fill: Any,
    *,
    anchor: str = "lt",
    stroke_width: int = 0,
    stroke_fill: Any = None,
) -> tuple[float, float]:
    if not text:
        return (0.0, 0.0)
    w, h, ox, oy = _text_metrics(draw, text, font)
    x, y = float(xy[0]), float(xy[1])
    if anchor[0] == "m":
        x -= w / 2.0
    elif anchor[0] == "r":
        x -= w
    if len(anchor) > 1:
        if anchor[1] == "m":
            y -= h / 2.0
        elif anchor[1] == "b":
            y -= h
    x -= ox
    y -= oy
    params: dict[str, Any] = {"font": font, "fill": fill}
    if stroke_width and stroke_width > 0 and stroke_fill is not None:
        params["stroke_width"] = int(stroke_width)
        params["stroke_fill"] = stroke_fill
    try:
        draw.text((x, y), text, **params)
    except Exception:
        params.pop("stroke_width", None)
        params.pop("stroke_fill", None)
        draw.text((x, y), text, **params)
    return w, h


def _round_rect(
    draw: Any,
    box: tuple[float, float, float, float],
    radius: float,
    fill: Any,
    *,
    outline: Any = None,
    width: int = 0,
) -> None:
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return
    box_i = [int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))]
    radius_i = max(
        0, int(round(min(radius, (box_i[2] - box_i[0]) / 2, (box_i[3] - box_i[1]) / 2)))
    )
    params: dict[str, Any] = {"radius": radius_i, "fill": fill}
    if outline is not None and width and width > 0:
        params["outline"] = outline
        params["width"] = int(width)
    draw.rounded_rectangle(box_i, **params)


def _ellipsize(draw: Any, text: str, font: Any, max_width: float) -> str:
    raw = str(text or "")
    if not raw or _text_w(draw, raw, font) <= max_width:
        return raw
    ellipsis = "…"
    trimmed = raw
    while trimmed and _text_w(draw, trimmed + ellipsis, font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ""


def _fit_font(
    draw: Any,
    image_font: Any,
    text: str,
    kind: str,
    start_size: int,
    min_size: int,
    max_width: float,
    cache: dict[tuple[str, int, bool], Any],
    *,
    serif: bool = False,
) -> tuple[Any, int]:
    size = max(min_size, int(start_size))
    font = _font(image_font, kind, size, cache, serif=serif)
    while size > min_size and _text_w(draw, text, font) > max_width:
        size -= 2
        font = _font(image_font, kind, max(min_size, size), cache, serif=serif)
    return font, size


def _wrap_text(
    draw: Any, text: str, font: Any, max_width: float, max_lines: int = 2
) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    lines: list[str] = []
    current = ""
    index = 0
    total = len(raw)
    while index < total:
        ch = raw[index]
        index += 1
        if ch == "\n":
            lines.append(current)
            current = ""
            continue
        candidate = current + ch
        if current and _text_w(draw, candidate, font) > max_width:
            if len(lines) + 1 >= max_lines:
                remainder = ch + raw[index:]
                lines.append(_ellipsize(draw, candidate + remainder, font, max_width))
                return lines
            lines.append(current)
            current = ch
        else:
            current = candidate
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    return lines


# ======================== 兜底背景 ========================


def _draw_gradient(
    img: Any, top: tuple[int, int, int], bottom: tuple[int, int, int]
) -> None:
    from PIL import ImageDraw

    draw = ImageDraw.Draw(img)
    for y in range(CANVAS_H):
        t = y / max(1, CANVAS_H - 1)
        color = _blend(top, bottom, t)
        draw.line((0, y, CANVAS_W, y), fill=color)


def _draw_fallback_background(
    img: Any, palette: dict[str, Any], image_mod: Any, image_draw: Any
) -> None:
    top, bottom = palette["gradient"]
    _draw_gradient(img, top, bottom)
    draw = image_draw.Draw(img)
    style = palette.get("fallback_style") or "rays"
    accent = palette.get("accent") or (255, 255, 255)

    if style == "rays":
        # 顶部放射光束
        base = _blend(top, accent, 0.16)
        for i in range(9):
            x_top = -120 + i * 160
            draw.polygon(
                [(540, 300), (x_top, 0), (x_top + 74, 0)],
                fill=base,
            )
        draw.ellipse((340, 40, 740, 440), fill=_blend(top, accent, 0.12))
        # 底部深色波浪与金色圆点
        dark_band = _blend(bottom, (80, 0, 8), 0.35)
        draw.ellipse((-260, 1180, 620, 1760), fill=dark_band)
        draw.ellipse((420, 1200, 1400, 1780), fill=dark_band)
        gold = _blend(top, accent, 0.55)
        for i in range(10):
            cx = 80 + (i * 97) % 940
            cy = 1180 + (i * 53) % 150
            r = 8 + (i % 3) * 5
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=gold)
    elif style == "clouds":
        # 太阳与云朵
        draw.ellipse((846, 96, 1006, 256), fill=_blend(bottom, (255, 246, 196), 0.72))
        draw.ellipse((872, 122, 980, 230), fill=_blend(bottom, (255, 252, 224), 0.5))
        cloud = _blend(top, (255, 255, 255), 0.78)
        for cx, cy, r in ((170, 170, 62), (760, 250, 52), (900, 360, 40)):
            draw.ellipse((cx - r * 2, cy - r * 0.7, cx + r * 2, cy + r * 0.7), fill=cloud)
            draw.ellipse((cx - r, cy - r * 1.3, cx + r, cy + r * 0.6), fill=cloud)
        # 底部山坡与公路
        draw.ellipse((-320, 1120, 560, 1700), fill=_blend(bottom, (86, 196, 138), 0.72))
        draw.ellipse((420, 1160, 1440, 1720), fill=_blend(bottom, (108, 208, 150), 0.66))
        draw.rounded_rectangle(
            (360, 1236, 720, 1320), radius=28, fill=_blend(bottom, (255, 255, 255), 0.72)
        )
        draw.ellipse((392, 1286, 448, 1342), fill=_blend(bottom, (56, 72, 96), 0.8))
        draw.ellipse((636, 1286, 692, 1342), fill=_blend(bottom, (56, 72, 96), 0.8))
    elif style == "minimal":
        line_color = palette.get("accent") or (198, 176, 146)
        draw.line((80, 64, CANVAS_W - 80, 64), fill=line_color, width=3)
        draw.line(
            (80, CANVAS_H - 64, CANVAS_W - 80, CANVAS_H - 64), fill=line_color, width=3
        )
        draw.line((80, 64, 80, 210), fill=line_color, width=3)
        draw.line((CANVAS_W - 80, 64, CANVAS_W - 80, 210), fill=line_color, width=3)
        dot = (140, 47, 57)
        for i in range(6):
            cx = 120 + i * 32
            draw.ellipse((cx - 5, 1130 - 5, cx + 5, 1130 + 5), fill=dot)
        for i in range(3):
            y = 1300 + i * 26
            draw.line((80, y, 300 - i * 40, y), fill=line_color, width=2)
    elif style == "watercolor":
        blobs = (
            ((100, 80, 620, 520), _blend(top, (255, 236, 190), 0.45)),
            ((560, 160, 1080, 640), _blend(top, (255, 150, 120), 0.35)),
            ((260, 1120, 920, 1560), _blend(bottom, (255, 222, 176), 0.5)),
            ((-120, 900, 460, 1500), _blend(bottom, (255, 176, 140), 0.35)),
        )
        for box, color in blobs:
            draw.ellipse(box, fill=color)
        green = _blend(bottom, (148, 178, 104), 0.55)
        for cx, cy, r in (
            (170, 1300, 78),
            (250, 1340, 60),
            (880, 1310, 86),
            (960, 1340, 58),
        ):
            draw.ellipse((cx - r, cy - r * 1.4, cx + r, cy + r), fill=green)
        draw.ellipse((430, 80, 730, 380), fill=_blend(top, (255, 244, 214), 0.22))
    else:  # night
        glow = _blend(top, accent, 0.16)
        draw.ellipse((260, 20, 820, 420), fill=glow)
        # 月亮
        draw.ellipse((856, 104, 976, 224), fill=_blend(bottom, (255, 240, 190), 0.78))
        draw.ellipse((884, 92, 1000, 208), fill=_blend(bottom, (16, 34, 68), 0.9))
        # 星星
        star = _blend(bottom, (255, 236, 180), 0.85)
        for i in range(26):
            cx = 40 + (i * 173) % 1000
            cy = 40 + (i * 97) % 420
            r = 2 + (i % 3)
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=star)
        # 城市剪影
        silhouette = _blend(bottom, (4, 8, 24), 0.6)
        for i, (w, h) in enumerate(
            ((120, 160), (90, 220), (140, 130), (100, 190), (160, 240), (110, 150))
        ):
            x0 = -20 + i * 175
            draw.rectangle((x0, CANVAS_H - h, x0 + w, CANVAS_H), fill=silhouette)
        window = _blend(bottom, (255, 205, 100), 0.7)
        for i in range(22):
            wx = 30 + (i * 131) % 1010
            wy = CANVAS_H - 40 - (i * 37) % 140
            draw.rectangle((wx, wy, wx + 8, wy + 12), fill=window)
    # 暗角（模板通用，轻微）
    draw.rectangle((0, 0, CANVAS_W - 1, 14), fill=_blend(top, (0, 0, 0), 0.12))


# ======================== 海报绘制 ========================


def _cover_resize(img: Any, target_w: int, target_h: int, image_mod: Any) -> Any:
    w, h = img.size
    if w <= 0 or h <= 0:
        raise ValueError("背景图尺寸非法")
    scale = max(target_w / float(w), target_h / float(h))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    try:
        resized = img.resize((nw, nh), image_mod.LANCZOS)
    except Exception:
        resized = img.resize((nw, nh))
    left = max(0, (nw - target_w) // 2)
    top = max(0, (nh - target_h) // 2)
    return resized.crop((left, top, left + target_w, top + target_h))


def _draw_lightning(
    draw: Any, cx: float, cy: float, color: Any, scale: float = 24.0
) -> None:
    """多色层叠矢量闪电：深色描边 + 橙黄主体 + 亮黄高光块 + 3 条短射线。"""
    base = color if isinstance(color, (tuple, list)) and len(color) >= 3 else (255, 170, 30)
    base = (int(base[0]), int(base[1]), int(base[2]))
    outline_color = _blend(base, (72, 28, 0), 0.58)
    highlight_color = _blend(base, (255, 240, 130), 0.62)
    soft_highlight = _blend(base, (255, 236, 120), 0.40)
    ray_color = _blend(base, highlight_color, 0.50)
    sx = scale * 1.12
    sy = scale
    points = (
        (0.24, -1.0),
        (-0.52, 0.16),
        (-0.08, 0.16),
        (-0.24, 1.0),
        (0.52, -0.16),
        (0.08, -0.16),
    )
    expand = 1.09
    outer = [(cx + px * sx * expand, cy + py * sy * expand) for px, py in points]
    draw.polygon(outer, fill=outline_color)
    main = [(cx + px * sx, cy + py * sy) for px, py in points]
    draw.polygon(main, fill=base)
    # 上臂左侧亮黄高光条
    upper_hl = ((0.18, -0.86), (-0.42, 0.05), (-0.27, 0.05), (-0.02, -0.45))
    draw.polygon(
        [(cx + px * sx, cy + py * sy) for px, py in upper_hl], fill=highlight_color
    )
    # 下臂右侧柔和反光块
    lower_hl = ((0.46, -0.13), (0.35, -0.13), (0.02, 0.46), (-0.01, 0.46))
    draw.polygon([(cx + px * sx, cy + py * sy) for px, py in lower_hl], fill=soft_highlight)
    ray_w = max(3, int(round(scale * 0.12)))
    for x1, y1, x2, y2 in (
        (0.62, -0.72, 0.86, -0.86),
        (-0.66, -0.42, -0.92, -0.50),
        (0.58, 0.78, 0.82, 0.88),
    ):
        draw.line(
            (cx + x1 * sx, cy + y1 * sy, cx + x2 * sx, cy + y2 * sy),
            fill=ray_color,
            width=ray_w,
        )


def _draw_calendar_icon(
    draw: Any,
    cx: float,
    cy: float,
    color: Any,
    bg: Any,
    scale: float = 1.0,
) -> None:
    """红白立体日历图标（约 79*scale px 高）。

    - 红色圆角主体 + 顶部深红横条 + 左右银色挂环；
    - 白色内页 + 4×3 日期圆点网格；
    - 右下角白底红圈小钟表徽章（带红色指针）。
    color/bg 保留为签名兼容，日历按参考图使用固定红白配色，在各模板上对比清晰。
    """
    s = max(0.5, float(scale))
    red = (229, 57, 45)
    red_dark = (176, 32, 26)
    red_soft = (240, 116, 104)
    ring_silver = (236, 240, 246)
    ring_edge = (146, 152, 164)
    page = (255, 255, 255)
    bx = cx - 1.5 * s
    # 主体与顶部深红横条
    _round_rect(draw, (bx - 33 * s, cy - 28 * s, bx + 33 * s, cy + 34 * s), 12 * s, red)
    _round_rect(draw, (bx - 33 * s, cy - 28 * s, bx + 33 * s, cy - 4 * s), 10 * s, red_dark)
    draw.rectangle((bx - 33 * s, cy - 16 * s, bx + 33 * s, cy - 4 * s), fill=red_dark)
    # 白色内页
    _round_rect(draw, (bx - 25 * s, cy - 1 * s, bx + 25 * s, cy + 27 * s), 6 * s, page)
    # 左右银色挂环
    ring_w = max(1, int(round(2 * s)))
    for rx in (bx - 17 * s, bx + 17 * s):
        _round_rect(
            draw,
            (rx - 5 * s, cy - 38 * s, rx + 5 * s, cy - 19 * s),
            5 * s,
            ring_silver,
            outline=ring_edge,
            width=ring_w,
        )
    # 4×3 日期圆点网格
    dot_r = 2.5 * s
    for row_i, gy in enumerate((cy + 6.5 * s, cy + 14.5 * s, cy + 22.0 * s)):
        for col_i, gx in enumerate(
            (bx - 16.5 * s, bx - 5.5 * s, bx + 5.5 * s, bx + 16.5 * s)
        ):
            dot = red_soft if (row_i + col_i) % 4 == 0 else red
            draw.ellipse((gx - dot_r, gy - dot_r, gx + dot_r, gy + dot_r), fill=dot)
    # 右下角钟表徽章
    clock_x, clock_y = bx + 22 * s, cy + 27 * s
    draw.ellipse(
        (clock_x - 14 * s, clock_y - 14 * s, clock_x + 14 * s, clock_y + 14 * s), fill=page
    )
    draw.ellipse(
        (clock_x - 12 * s, clock_y - 12 * s, clock_x + 12 * s, clock_y + 12 * s), fill=red
    )
    draw.ellipse(
        (clock_x - 8.5 * s, clock_y - 8.5 * s, clock_x + 8.5 * s, clock_y + 8.5 * s),
        fill=page,
    )
    hand_w = max(2, int(round(2.6 * s)))
    draw.line((clock_x, clock_y, clock_x, clock_y - 6 * s), fill=red, width=hand_w)
    draw.line(
        (clock_x, clock_y, clock_x + 4.5 * s, clock_y + 1.5 * s), fill=red, width=hand_w
    )


def _draw_header(
    draw: Any,
    palette: dict[str, Any],
    image_font: Any,
    cache: dict[tuple[str, int, bool], Any],
    province: str,
    day_text: str,
) -> None:
    serif = palette.get("title_font") == "serif"
    title_text = "调价提醒"
    title_font, _ = _fit_font(
        draw, image_font, title_text, "bold", 156, 110, 930, cache, serif=serif
    )
    cx, cy = CANVAS_W // 2, 142
    stroke = 12 if palette.get("title_stroke") else 0
    shadow = palette.get("title_shadow")
    if shadow:
        _draw_text(
            draw,
            (cx, cy + 10),
            title_text,
            title_font,
            shadow,
            anchor="mm",
            stroke_width=stroke,
            stroke_fill=shadow,
        )
    glow = palette.get("title_glow")
    if glow:
        _draw_text(
            draw,
            (cx, cy),
            title_text,
            title_font,
            glow,
            anchor="mm",
            stroke_width=24,
            stroke_fill=glow,
        )
    _draw_text(
        draw,
        (cx, cy),
        title_text,
        title_font,
        palette["title"],
        anchor="mm",
        stroke_width=stroke,
        stroke_fill=palette.get("title_stroke") or palette["title"],
    )

    day = _parse_day(day_text)
    mmdd = f"{day.month:02d}-{day.day:02d}" if day is not None else ""
    subtitle_text = (
        f"{province or '全国'}油价（{mmdd}）" if mmdd else f"{province or '全国'}油价"
    )
    sub_font, _ = _fit_font(
        draw, image_font, subtitle_text, "bold", 46, 28, 930 - 84, cache, serif=serif
    )
    sub_w = _text_w(draw, subtitle_text, sub_font) + 84
    sub_h = 80
    sy = 294
    outline = palette.get("subtitle_outline")
    _round_rect(
        draw,
        (cx - sub_w / 2, sy - sub_h / 2, cx + sub_w / 2, sy + sub_h / 2),
        sub_h / 2,
        palette["subtitle_bg"],
        outline=outline,
        width=3 if outline else 0,
    )
    _draw_text(draw, (cx, sy), subtitle_text, sub_font, palette["subtitle_fg"], anchor="mm")


def _draw_fuel_row(
    draw: Any,
    palette: dict[str, Any],
    image_font: Any,
    cache: dict[tuple[str, int, bool], Any],
    row: dict[str, Any],
    box: tuple[float, float, float, float],
    row_h: float,
) -> None:
    x0, y0, x1, y1 = box
    cy = (y0 + y1) / 2.0
    serif = palette.get("body_font") == "serif"
    row_w = x1 - x0

    # 油号标签实色胶囊（高大胶囊，字号/高度随行高自适应）
    label_text = str(row.get("label") or "")
    label_size = max(34, min(52, int(row_h * 0.34)))
    label_font = _font(image_font, "bold", label_size, cache, serif=serif)
    label_pad = 40
    label_h = max(56.0, min(88.0, row_h * 0.58))
    max_label_w = max(140.0, row_w * 0.32)
    if _text_w(draw, label_text, label_font) + label_pad > max_label_w:
        label_font, _ = _fit_font(
            draw,
            image_font,
            label_text,
            "bold",
            label_size,
            20,
            max_label_w - label_pad,
            cache,
            serif=serif,
        )
        label_text = _ellipsize(draw, label_text, label_font, max_label_w - label_pad)
    label_w = _text_w(draw, label_text, label_font) + label_pad
    label_bg = (palette.get("label_bg_map") or {}).get(
        str(row.get("fuel") or ""), palette["label_bg"]
    )
    _round_rect(
        draw,
        (x0, cy - label_h / 2, x0 + label_w, cy + label_h / 2),
        label_h / 2,
        label_bg,
    )
    _draw_text(
        draw,
        (x0 + label_w / 2, cy),
        label_text,
        label_font,
        palette["label_fg"],
        anchor="mm",
    )

    cursor = x0 + label_w + 18

    # 右侧预测徽章参数（宽度按剩余空间自适应，字号/左右 padding 放大）
    badge_text = str(row.get("badge") or "").strip()
    badge_kind = str(row.get("badge_kind") or "neutral").strip().lower()
    badges = palette.get("badges") or {}
    badge_colors = (
        badges.get(badge_kind)
        or badges.get("neutral")
        or ((240, 240, 244), (110, 112, 124))
    )
    badge_gap = 16.0
    badge_pad = 34.0
    max_badge_w = max(150.0, row_w * 0.40)
    badge_h = max(46.0, min(70.0, row_h * 0.44))
    badge_size = max(24, min(36, int(row_h * 0.22)))

    # 左侧：现价 + 大号价格 + 元/升（按行高自适应并给上下限）
    tag_text = "现价"
    unit_text = "元/升"
    price_text = row.get("price_text") or f"{float(row.get('price') or 0):.2f}"
    tag_gap = 12.0
    unit_gap = 10.0
    price_size = max(56, min(104, int(row_h * 0.62)))
    tag_size = max(26, min(36, int(row_h * 0.21)))
    unit_size = max(28, min(38, int(row_h * 0.22)))

    # 优先保证油号标签与价格字号；仅当留给徽章的空间不足最小预留宽度时，
    # 才逐步收缩左侧字号（不会把徽章挤压到与左侧重叠）。
    min_badge_reserve = 112.0 if badge_text else 0.0
    while True:
        tag_font = _font(image_font, "regular", tag_size, cache, serif=serif)
        unit_font = _font(image_font, "regular", unit_size, cache, serif=serif)
        price_font = _font(image_font, "bold", price_size, cache, serif=serif)
        tag_w = _text_w(draw, tag_text, tag_font)
        unit_w = _text_w(draw, unit_text, unit_font)
        price_w = _text_w(draw, price_text, price_font)
        left_total = tag_w + tag_gap + price_w + unit_gap + unit_w
        remaining = x1 - (cursor + left_total) - (badge_gap if badge_text else 0.0)
        if remaining >= min_badge_reserve:
            break
        if price_size > 56:
            price_size = max(56, price_size - 4)
        elif tag_size > 26:
            tag_size -= 1
        elif unit_size > 28:
            unit_size -= 1
        else:
            break

    # 徽章：宽度不超过 row_w*0.40 且不超过剩余空间；超宽时自动缩字号后省略
    badge_w = 0.0
    badge_reserve = 0.0
    if badge_text:
        badge_space = x1 - (cursor + left_total) - badge_gap
        badge_space = min(max_badge_w, max(70.0, badge_space))
        inner_max = max(36.0, badge_space - badge_pad)
        badge_font, _ = _fit_font(
            draw,
            image_font,
            badge_text,
            "bold",
            badge_size,
            20,
            inner_max,
            cache,
            serif=serif,
        )
        badge_text = _ellipsize(draw, badge_text, badge_font, inner_max)
        badge_w = _text_w(draw, badge_text, badge_font) + badge_pad
        badge_reserve = badge_gap + badge_w

    # 价格兜底：极端超长价格文本再缩小并省略，保证绝不与徽章重叠
    price_max = max(60.0, x1 - cursor - badge_reserve - tag_w - tag_gap - unit_w - unit_gap)
    if _text_w(draw, price_text, price_font) > price_max:
        price_font, _ = _fit_font(
            draw,
            image_font,
            price_text,
            "bold",
            price_size,
            44,
            price_max,
            cache,
            serif=serif,
        )
        price_text = _ellipsize(draw, price_text, price_font, price_max)
        price_w = _text_w(draw, price_text, price_font)

    _draw_text(draw, (cursor, cy), tag_text, tag_font, palette["muted"], anchor="lm")
    x = cursor + tag_w + tag_gap
    _draw_text(draw, (x, cy), price_text, price_font, palette["value"], anchor="lm")
    x += price_w + unit_gap
    _draw_text(draw, (x, cy), unit_text, unit_font, palette["muted"], anchor="lm")

    if badge_text:
        bx0 = x1 - badge_w
        _round_rect(
            draw,
            (bx0, cy - badge_h / 2, x1, cy + badge_h / 2),
            badge_h / 2,
            badge_colors[0],
        )
        _draw_text(
            draw,
            ((bx0 + x1) / 2, cy),
            badge_text,
            badge_font,
            badge_colors[1],
            anchor="mm",
        )


def _split_countdown_main(main_text: str) -> tuple[str, str]:
    """把倒计时正文在中文括号「（」处拆成两行；无括号时返回 (整句, "")。"""
    text = str(main_text or "").strip()
    if not text:
        return "", ""
    positions = [pos for pos in (text.find("（"), text.find("(")) if pos > 0]
    if positions:
        idx = min(positions)
        return text[:idx].strip(), text[idx:].strip()
    return text, ""


def _countdown_day_size(days_text: str) -> int:
    """倒计时天数字号：1 位 104、2 位 94、更长按位数等比缩小（56–94）。"""
    count = max(1, len(str(days_text or "").strip()))
    if count <= 1:
        return 104
    if count == 2:
        return 94
    return max(56, min(94, int(188 / count)))


def _compute_card_layout(
    row_count: int, available_card_h: float, pad_v: float = CARD_PAD_V
) -> tuple[float, float]:
    """按可用高度计算数据卡高度与行高（返回 (card_h, row_h)）。

    - 4 行：铺满底部锚定后的可用空间；
    - 3 行：行高上限 210；1–2 行：行高上限 220（剩余空间留给背景插画）；
    - 0 行：固定空卡高度。
    """
    rows = max(0, int(row_count))
    if rows == 0:
        return 240.0, 0.0
    avail = max(160.0, float(available_card_h))
    inner = max(80.0, avail - pad_v * 2)
    if rows >= 4:
        row_h = max(80.0, inner / rows)
    else:
        cap = 210.0 if rows == 3 else 220.0
        row_h = min(cap, max(80.0, inner / rows))
    return row_h * rows + pad_v * 2, row_h


def _draw_forecast_bar(
    draw: Any,
    palette: dict[str, Any],
    box: tuple[float, float, float, float],
    lines: list[str],
    font: Any,
) -> None:
    x0, y0, x1, y1 = box
    border = palette.get("forecast_border")
    _round_rect(
        draw,
        box,
        BAR_RADIUS,
        palette["forecast_bg"],
        outline=border,
        width=3 if border else 0,
    )
    cy = (y0 + y1) / 2.0
    _draw_lightning(
        draw, x0 + FORECAST_ICON_X, cy, palette["forecast_icon"], FORECAST_ICON_SCALE
    )
    text_x = x0 + FORECAST_TEXT_X
    line_h = FORECAST_LINE_H
    start_y = cy - (line_h * len(lines)) / 2.0 + line_h / 2.0
    for index, line in enumerate(lines):
        _draw_text(
            draw,
            (text_x, start_y + index * line_h),
            line,
            font,
            palette["forecast_fg"],
            anchor="lm",
        )


def _draw_countdown_bar(
    draw: Any,
    palette: dict[str, Any],
    image_font: Any,
    cache: dict[tuple[str, int, bool], Any],
    box: tuple[float, float, float, float],
    main_text: str,
    days_text: str | None,
    sub_text: str,
) -> None:
    x0, y0, x1, y1 = box
    border = palette.get("countdown_border")
    _round_rect(
        draw,
        box,
        BAR_RADIUS,
        palette["countdown_bg"],
        outline=border,
        width=3 if border else 0,
    )
    cy = (y0 + y1) / 2.0
    _draw_calendar_icon(
        draw,
        x0 + COUNTDOWN_ICON_X,
        cy,
        palette["countdown_icon"],
        palette["countdown_bg"],
        1.0,
    )
    text_x = x0 + COUNTDOWN_TEXT_X
    serif = palette.get("body_font") == "serif"
    if not days_text:
        avail = max(160.0, x1 - 32.0 - text_x)
        font, _ = _fit_font(
            draw, image_font, main_text, "bold", 38, 26, avail, cache, serif=serif
        )
        body = _ellipsize(draw, main_text, font, avail)
        _draw_text(draw, (text_x, cy), body, font, palette["countdown_fg"], anchor="lm")
        return

    # 右侧：超大天数 + 单位（「天」），整体靠右对齐
    unit_text = sub_text or "天"
    day_size = _countdown_day_size(days_text)
    unit_size = 38
    day_font = _font(image_font, "bold", day_size, cache, serif=serif)
    unit_font = _font(image_font, "bold", unit_size, cache, serif=serif)
    day_gap = 10.0
    day_w = _text_w(draw, days_text, day_font)
    unit_w = _text_w(draw, unit_text, unit_font)
    block_w = day_w + day_gap + unit_w
    block_x0 = x1 - 32.0 - block_w
    left_avail = max(120.0, block_x0 - 16.0 - text_x)

    # 左侧正文：在中文括号「（」处拆两行（如「江苏：距下次调价窗口」/「（12月24日 24时）还有」）
    line1, line2 = _split_countdown_main(main_text)
    main_size = 38
    line_gap = 48.0
    while True:
        main_font = _font(image_font, "bold", main_size, cache, serif=serif)
        widest = _text_w(draw, line1, main_font)
        if line2:
            widest = max(widest, _text_w(draw, line2, main_font))
        if widest <= left_avail or main_size <= 24:
            break
        main_size -= 2
    if line2:
        line1 = _ellipsize(draw, line1, main_font, left_avail)
        line2 = _ellipsize(draw, line2, main_font, left_avail)
        _draw_text(
            draw,
            (text_x, cy - line_gap / 2.0),
            line1,
            main_font,
            palette["countdown_fg"],
            anchor="lm",
        )
        _draw_text(
            draw,
            (text_x, cy + line_gap / 2.0),
            line2,
            main_font,
            palette["countdown_fg"],
            anchor="lm",
        )
    else:
        line1 = _ellipsize(draw, line1, main_font, left_avail)
        _draw_text(
            draw, (text_x, cy), line1, main_font, palette["countdown_fg"], anchor="lm"
        )

    _draw_text(
        draw, (block_x0, cy), days_text, day_font, palette["countdown_accent"], anchor="lm"
    )
    _draw_text(
        draw,
        (block_x0 + day_w + day_gap, cy + day_size * 0.20),
        unit_text,
        unit_font,
        palette["countdown_fg"],
        anchor="lm",
    )


def _normalize_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_fuels = data.get("fuels")
    rows: list[dict[str, Any]] = []
    if not isinstance(raw_fuels, (list, tuple)):
        return rows
    for item in raw_fuels:
        if not isinstance(item, dict):
            continue
        price = item.get("price")
        if price is None or isinstance(price, bool):
            continue
        try:
            price_val = float(price)
        except (TypeError, ValueError):
            continue
        fuel = str(item.get("fuel") or "").strip()
        label = str(item.get("label") or "").strip()
        if not label:
            label = "0号柴油" if fuel == "0" else f"{fuel}号汽油"
        label = label.replace(" ", "")
        badge = str(item.get("badge") or "").strip()
        badge_kind = str(item.get("badge_kind") or "neutral").strip().lower()
        if badge_kind not in ("down", "up", "flat", "official", "neutral"):
            badge_kind = "neutral"
        if data.get("show_forecast") is False:
            # 渲染层防御：上游未清徽章时也不在关闭预测的海报上展示预测徽章
            badge = ""
            badge_kind = "neutral"
        rows.append(
            {
                "fuel": fuel,
                "label": label,
                "price": price_val,
                "price_text": f"{price_val:.2f}",
                "badge": badge,
                "badge_kind": badge_kind,
            }
        )
    return rows


def _poster_filename(
    data: dict[str, Any],
    palette: dict[str, Any],
    background_path: str,
    day_text: str,
    province: str,
) -> str:
    bg_sig = "fallback"
    if background_path:
        try:
            stat = os.stat(background_path)
            bg_sig = f"{stat.st_size}:{getattr(stat, 'st_mtime_ns', int(stat.st_mtime * 1000000))}"
        except Exception:
            bg_sig = "fallback"
    payload = {
        "data": data,
        "style": palette.get("key"),
        "bg": bg_sig,
    }
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        encoded = str(payload)
    digest = hashlib.md5(encoded.encode("utf-8", errors="ignore")).hexdigest()[:8]
    day = _safe_name(day_text, "day")
    prov = _safe_name(province, "province")
    return f"poster_{day}_{prov}_{digest}.png"


def cleanup_poster_cache(
    out_dir: str,
    *,
    keep_days: int = POSTER_CACHE_KEEP_DAYS,
    max_files: int = POSTER_CACHE_MAX_FILES,
) -> int:
    """清理海报缓存目录：删除过旧文件并限制总数，返回删除数量。

    仅处理 poster_ / poster_html_ / bg_ 前缀的 .png，避免误删自定义模板等文件；
    任何 IO 失败均静默跳过，不影响渲染。
    """
    target = str(out_dir or "").strip()
    if not target or not os.path.isdir(target):
        return 0
    try:
        names = os.listdir(target)
    except OSError:
        return 0
    now = time.time()
    kept: list[tuple[float, str]] = []
    removed = 0
    for name in names:
        if not name.endswith(".png") or not name.startswith(_POSTER_CACHE_PREFIXES):
            continue
        path = os.path.join(target, name)
        if not os.path.isfile(path):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if keep_days > 0 and (now - mtime) > keep_days * 86400:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
            continue
        kept.append((mtime, path))
    if max_files > 0 and len(kept) > max_files:
        kept.sort(key=lambda item: item[0])
        for _mtime, path in kept[: len(kept) - max_files]:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    return removed


def render_poster(
    data: Any,
    *,
    background_path: Any = None,
    out_dir: str = "",
    style_name: str = "",
    date_str: str = "",
) -> str | None:
    """渲染油价海报 PNG，返回文件路径；缺 PIL / 字体 / 绘制失败返回 None。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    try:
        data_dict = data if isinstance(data, dict) else {}
        palette = resolve_palette(style_name)
        province = str(data_dict.get("province") or "").strip()
        day_text = _normalize_day(date_str or data_dict.get("date"))
        bg_path = str(background_path or "").strip()
        if bg_path and not os.path.isfile(bg_path):
            bg_path = ""
        target_dir = str(out_dir or "").strip() or tempfile.gettempdir()
        os.makedirs(target_dir, exist_ok=True)
        filename = _poster_filename(data_dict, palette, bg_path, day_text, province)
        path = os.path.join(target_dir, filename)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            cleanup_poster_cache(target_dir)
            return path

        img = Image.new("RGB", (CANVAS_W, CANVAS_H), palette["gradient"][0])
        bg_ok = False
        if bg_path:
            try:
                with Image.open(bg_path) as raw:
                    bg_img = raw.convert("RGB")
                    covered = _cover_resize(bg_img, CANVAS_W, CANVAS_H, Image)
                    img.paste(covered, (0, 0))
                    bg_ok = True
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] AI 背景图不可用，改用兜底背景: {exc}"
                )
                bg_ok = False
        if not bg_ok:
            _draw_fallback_background(img, palette, Image, ImageDraw)

        draw = ImageDraw.Draw(img)
        cache: dict[tuple[str, int, bool], Any] = {}

        _draw_header(draw, palette, ImageFont, cache, province, day_text)

        rows = _normalize_rows(data_dict)
        forecast_text = str(data_dict.get("forecast_text") or "").strip()
        if not forecast_text:
            forecast_text = content.DEFAULT_FORECAST_TEXT
        body_serif = palette.get("body_font") == "serif"
        bar_x0 = MARGIN_X
        bar_x1 = CANVAS_W - MARGIN_X
        forecast_font = _font(
            ImageFont, "regular", FORECAST_FONT_SIZE, cache, serif=body_serif
        )
        forecast_wrap_w = max(200.0, (bar_x1 - 28.0) - (bar_x0 + FORECAST_TEXT_X))
        forecast_lines = _wrap_text(draw, forecast_text, forecast_font, forecast_wrap_w, 2)
        if not forecast_lines:
            forecast_lines = [content.DEFAULT_FORECAST_TEXT]
        forecast_h = FORECAST_PAD_V * 2 + FORECAST_LINE_H * len(forecast_lines)

        # 倒计时规范化与 HTML 海报共用 content.normalize_countdown（单一实现）
        cd_main, cd_sub, cd_days = content.normalize_countdown(data_dict)
        countdown_h = COUNTDOWN_H
        margin_x = MARGIN_X
        card_x0 = margin_x
        card_x1 = CANVAS_W - margin_x
        card_pad_v = CARD_PAD_V
        card_pad_x = CARD_PAD_X

        # 底部锚定：倒计时条贴近底边，预测条在其上方，数据卡自 card_top 向下填充
        countdown_y1 = CANVAS_H - BOTTOM_MARGIN
        countdown_y0 = countdown_y1 - countdown_h
        forecast_y1 = countdown_y0 - BARS_GAP
        forecast_y0 = forecast_y1 - forecast_h
        card_avail_h = max(160.0, forecast_y0 - CARD_FORECAST_GAP - CARD_TOP)
        card_h, row_h = _compute_card_layout(len(rows), card_avail_h, card_pad_v)

        card_y0 = CARD_TOP
        card_y1 = card_y0 + card_h
        shadow = palette.get("card_shadow")
        if shadow:
            _round_rect(
                draw,
                (card_x0, card_y0 + 12, card_x1, card_y1 + 12),
                CARD_RADIUS,
                shadow,
            )
        border = palette.get("card_border")
        _round_rect(
            draw,
            (card_x0, card_y0, card_x1, card_y1),
            CARD_RADIUS,
            palette["card_bg"],
            outline=border,
            width=4 if border else 0,
        )

        inner_x0 = card_x0 + card_pad_x
        inner_x1 = card_x1 - card_pad_x
        if rows:
            for index, row in enumerate(rows):
                row_y0 = card_y0 + card_pad_v + index * row_h
                row_y1 = row_y0 + row_h
                _draw_fuel_row(
                    draw,
                    palette,
                    ImageFont,
                    cache,
                    row,
                    (inner_x0, row_y0, inner_x1, row_y1),
                    row_h,
                )
                if index < len(rows) - 1:
                    div_y = row_y1
                    draw.line(
                        (inner_x0, div_y, inner_x1, div_y),
                        fill=palette["divider"],
                        width=2,
                    )
        else:
            empty_font = _font(ImageFont, "bold", 52, cache, serif=body_serif)
            _draw_text(
                draw,
                (CANVAS_W / 2.0, (card_y0 + card_y1) / 2.0),
                content.EMPTY_ROWS_TEXT,
                empty_font,
                palette["muted"],
                anchor="mm",
            )

        _draw_forecast_bar(
            draw,
            palette,
            (bar_x0, forecast_y0, bar_x1, forecast_y1),
            forecast_lines,
            forecast_font,
        )

        _draw_countdown_bar(
            draw,
            palette,
            ImageFont,
            cache,
            (bar_x0, countdown_y0, bar_x1, countdown_y1),
            cd_main,
            cd_days,
            cd_sub,
        )

        tmp_path = path + ".tmp"
        try:
            img.save(tmp_path, "PNG")
            os.replace(tmp_path, path)
        except Exception:
            try:
                if os.path.isfile(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            img.save(path, "PNG")
        cleanup_poster_cache(target_dir)
        return path
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 海报渲染失败: {exc}")
        return None
