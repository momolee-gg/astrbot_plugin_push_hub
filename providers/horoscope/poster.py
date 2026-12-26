"""星座海报（按推送场景展示全部段落）：风格定义、星座视觉表、数据装配与 Pillow 兜底渲染。

- 唯一内置风格「十二星座专属」（key=starry_gold，与油价 10 套分开）：750 宽（手机竖屏适配）、高度随内容自适应；
- 12 星座视觉表（符号 / 英文名 / 元素 / 日期范围 / 星图坐标）内置于本模块；
- 风格选择：仅 1 套内置风格时退化为固定；random / rotate / fixed 均不报错；
- 海报段落由推送日期决定（日常 今日+明日 / 周日 今日+本周 / 月初 今日+本月 /
  周日且月初 今日+本周+本月 / 主动查询 四段全给），与文字消息同一套规则；
- 线上海报走 HTML 模板与 Chromium 截图（poster_html.py）；本模块 Pillow 排版仅保留作离线 / 测试兜底；
- Pillow 不可用（未安装）或绘制失败时返回 None，由调用方回退纯文字。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
from datetime import date
from typing import Any

from astrbot.api import logger

from ...hub.poster import palette as poster_palette
from . import content as content_utils
from . import schedule_rules
from .params import DEFAULT_GEN_STYLE_MODE, DEFAULT_GEN_STYLES, GEN_STYLE_MODES

CANVAS_W = 1080
CANVAS_H = 1440
# 自适应高度模板的基准高度（= 模板 .poster min-height，截图取内容实际高度）
ADAPTIVE_BASE_H = 750

POSTER_STYLE_KEYS: tuple[str, ...] = ("starry_gold",)

_STYLE_KEY_ALIASES: dict[str, str] = {
    "十二星座专属": "starry_gold",
    "星夜鎏金": "starry_gold",  # 旧显示名，兼容既有配置 / 状态
    "starry_gold": "starry_gold",
}

# 已下线的旧 7 套内置风格名称/ key：配置或状态里残留时回退默认风格
LEGACY_STYLE_NAMES: frozenset[str] = frozenset(
    {
        "星夜深蓝",
        "starry_night",
        "星空渐变",
        "galaxy_gradient",
        "极简星座",
        "minimal_constellation",
        "塔罗手账",
        "tarot_journal",
        "霓虹星图",
        "neon_star_map",
        "晨曦粉金",
        "dawn_pink_gold",
        "月相银辉",
        "lunar_silver",
    }
)

DEFAULT_STYLE_KEY = "starry_gold"

_PALETTES: dict[str, dict[str, Any]] = {
    "starry_gold": {
        "key": "starry_gold",
        "name": "十二星座专属",
        "width": 750,
        "height": ADAPTIVE_BASE_H,
        "aspect_ratio": "3:4",
        "adaptive_height": True,
        "bg_top": "#0a0e1a",
        "bg_bottom": "#170a2b",
        "accent": "#f4c76b",
        "text": "#ffffff",
        "muted": "#c9c2b4",
        "panel": (23, 10, 43),
        "scrim": (10, 14, 26, 170),
        "font_serif": True,
        "decor": "moon_stars",
    },
}

# ======================== 12 星座视觉表（符号 / 名称 / 星图） ========================

SIGN_META: dict[str, dict[str, str]] = {
    "白羊座": {
        "key": "aries",
        "en": "ARIES",
        "glyph": "♈",
        "range": "3.21 – 4.19",
        "el": "火象",
    },
    "金牛座": {
        "key": "taurus",
        "en": "TAURUS",
        "glyph": "♉",
        "range": "4.20 – 5.20",
        "el": "土象",
    },
    "双子座": {
        "key": "gemini",
        "en": "GEMINI",
        "glyph": "♊",
        "range": "5.21 – 6.21",
        "el": "风象",
    },
    "巨蟹座": {
        "key": "cancer",
        "en": "CANCER",
        "glyph": "♋",
        "range": "6.22 – 7.22",
        "el": "水象",
    },
    "狮子座": {
        "key": "leo",
        "en": "LEO",
        "glyph": "♌",
        "range": "7.23 – 8.22",
        "el": "火象",
    },
    "处女座": {
        "key": "virgo",
        "en": "VIRGO",
        "glyph": "♍",
        "range": "8.23 – 9.22",
        "el": "土象",
    },
    "天秤座": {
        "key": "libra",
        "en": "LIBRA",
        "glyph": "♎",
        "range": "9.23 – 10.23",
        "el": "风象",
    },
    "天蝎座": {
        "key": "scorpio",
        "en": "SCORPIO",
        "glyph": "♏",
        "range": "10.24 – 11.22",
        "el": "水象",
    },
    "射手座": {
        "key": "sagittarius",
        "en": "SAGITTARIUS",
        "glyph": "♐",
        "range": "11.23 – 12.21",
        "el": "火象",
    },
    "摩羯座": {
        "key": "capricorn",
        "en": "CAPRICORN",
        "glyph": "♑",
        "range": "12.22 – 1.19",
        "el": "土象",
    },
    "水瓶座": {
        "key": "aquarius",
        "en": "AQUARIUS",
        "glyph": "♒",
        "range": "1.20 – 2.18",
        "el": "风象",
    },
    "双鱼座": {
        "key": "pisces",
        "en": "PISCES",
        "glyph": "♓",
        "range": "2.19 – 3.20",
        "el": "水象",
    },
}

# 示意星图：stars 为坐标，lines 为连线（stars 下标），main 为主星（照用户模板）
CONSTELLATIONS: dict[str, dict[str, Any]] = {
    "aries": {
        "stars": [[40, 150], [105, 105], [175, 80], [250, 120]],
        "lines": [[0, 1], [1, 2], [2, 3]],
        "main": 2,
    },
    "taurus": {
        "stars": [[60, 50], [150, 115], [240, 50], [165, 190]],
        "lines": [[0, 1], [1, 2], [1, 3]],
        "main": 1,
    },
    "gemini": {
        "stars": [[90, 50], [230, 50], [90, 180], [230, 180]],
        "lines": [[0, 1], [2, 3], [0, 2], [1, 3]],
        "main": 0,
    },
    "cancer": {
        "stars": [[160, 55], [160, 120], [90, 185], [230, 185]],
        "lines": [[0, 1], [1, 2], [1, 3]],
        "main": 0,
    },
    "leo": {
        "stars": [[60, 175], [100, 85], [160, 50], [210, 95], [195, 155], [255, 195]],
        "lines": [[0, 1], [1, 2], [2, 3], [3, 4], [4, 5], [1, 4]],
        "main": 2,
    },
    "virgo": {
        "stars": [[50, 70], [110, 150], [170, 70], [230, 150], [285, 85]],
        "lines": [[0, 1], [1, 2], [2, 3], [3, 4]],
        "main": 2,
    },
    "libra": {
        "stars": [[160, 55], [100, 120], [220, 120], [75, 185], [245, 185]],
        "lines": [[0, 1], [0, 2], [1, 2], [3, 4]],
        "main": 0,
    },
    "scorpio": {
        "stars": [[50, 75], [110, 105], [170, 130], [225, 150], [270, 185], [245, 210]],
        "lines": [[0, 1], [1, 2], [2, 3], [3, 4], [4, 5]],
        "main": 3,
    },
    "sagittarius": {
        "stars": [[60, 185], [155, 105], [250, 55], [200, 55], [250, 110]],
        "lines": [[0, 1], [1, 2], [2, 3], [2, 4]],
        "main": 2,
    },
    "capricorn": {
        "stars": [[70, 80], [160, 170], [250, 90], [205, 200]],
        "lines": [[0, 1], [1, 2], [2, 3], [3, 1]],
        "main": 1,
    },
    "aquarius": {
        "stars": [
            [50, 90],
            [100, 70],
            [150, 90],
            [200, 70],
            [250, 90],
            [50, 150],
            [100, 130],
            [150, 150],
            [200, 130],
            [250, 150],
        ],
        "lines": [[0, 1], [1, 2], [2, 3], [3, 4], [5, 6], [6, 7], [7, 8], [8, 9]],
        "main": 2,
    },
    "pisces": {
        "stars": [[80, 50], [120, 110], [80, 170], [240, 50], [200, 110], [240, 170]],
        "lines": [[0, 1], [1, 2], [3, 4], [4, 5], [1, 4]],
        "main": 1,
    },
}


def sign_meta(star: Any) -> dict[str, str]:
    """星座中文名 → 视觉元数据（key/en/glyph/range/el）；未知星座返回空值项。"""
    name = str(star or "").strip()
    meta = SIGN_META.get(name)
    if meta:
        return dict(meta)
    return {"key": "", "en": "", "glyph": "", "range": "", "el": ""}


def has_constellation(key: Any) -> bool:
    return str(key or "").strip() in CONSTELLATIONS


_STYLE_NAMES: dict[str, str] = {
    key: str(palette.get("name") or key) for key, palette in _PALETTES.items()
}

_TRUE_TEXT = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_TEXT = frozenset({"0", "false", "no", "off", "n", ""})


def _to_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_TEXT:
            return True
        if text in _FALSE_TEXT:
            return False
        return True
    return bool(value)


def style_size(key: Any) -> tuple[int, int]:
    """模板 / Pillow 视口尺寸（新风格为 750 宽 × 自适应基准高 750，适配手机竖屏）；未知 key 回退默认风格。"""
    palette = _PALETTES.get(str(key or "").strip()) or _PALETTES[DEFAULT_STYLE_KEY]
    return (
        int(palette.get("width") or CANVAS_W),
        int(palette.get("height") or ADAPTIVE_BASE_H),
    )


def is_legacy_style_name(name: Any) -> bool:
    """是否为已下线的旧 7 套内置风格名称或 key。"""
    return str(name or "").strip() in LEGACY_STYLE_NAMES


def resolve_poster_style_key_strict(style_name: Any) -> str:
    """内置风格名 / 别名 / key 严格解析为模板 key；未知返回空串。"""
    text = str(style_name or "").strip()
    if not text:
        return ""
    return _STYLE_KEY_ALIASES.get(text, "")


def resolve_poster_style_key(style_name: Any) -> str:
    """宽松解析为模板 key（未知回退默认 key）。"""
    return resolve_poster_style_key_strict(style_name) or DEFAULT_STYLE_KEY


def resolve_palette(style_name: Any) -> dict[str, Any]:
    """按风格名/别名取配色定义（未知回退默认风格）。"""
    key = resolve_poster_style_key(style_name)
    return dict(_PALETTES.get(key, _PALETTES[DEFAULT_STYLE_KEY]))




def normalize_gen_styles(styles: Any) -> list[dict[str, Any]]:
    """归一化风格对象列表为 [{name, prompt, enabled}]（仅保留可启用项，旧风格名被过滤）。"""
    if not isinstance(styles, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in styles:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("style") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not name or not prompt:
            continue
        if is_legacy_style_name(name):
            continue
        if not _to_bool(item.get("enabled", True), True):
            continue
        if name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "prompt": prompt, "enabled": True})
    return out


def pick_style(
    pool: list[dict[str, Any]],
    style_mode: str,
    last_style: str = "",
    rng: Any = None,
) -> dict[str, Any]:
    """从启用风格池选择一条：

    - fixed：固定第一个启用项；
    - rotate：按启用顺序轮换到上一次的下一项（无上一次则第一项）；
    - random（默认）：随机选取并排除上一次用过的风格（仅剩一项时除外）。
    """
    if not pool:
        return {"name": "", "prompt": "", "enabled": True}
    if len(pool) == 1:
        return dict(pool[0])
    mode = str(style_mode or DEFAULT_GEN_STYLE_MODE).strip().lower()
    if mode not in GEN_STYLE_MODES:
        mode = "random"
    if mode == "fixed":
        return dict(pool[0])
    names = [str(item.get("name") or "") for item in pool]
    last = str(last_style or "").strip()
    if mode == "rotate":
        if last and last in names:
            return dict(pool[(names.index(last) + 1) % len(pool)])
        return dict(pool[0])
    candidates = [item for item in pool if str(item.get("name") or "") != last]
    if not candidates:
        return dict(pool[0])
    chooser = getattr(rng, "choice", None)
    if not callable(chooser):
        chooser = random.choice
    return dict(chooser(candidates))


def _star_count(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        count = int(value)
    except (TypeError, ValueError):
        return 0
    if count <= 0:
        return 0
    return min(count, 5)


# ======================== 场景 / 段落与幸运项 ========================

SCENE_DAILY = "daily"
# 周起始场景（历史命名，值保持 "monday" 不变：meta["poster"]["scene"] 与用户自定义模板可能依赖它）；
# 触发日已改为周日（对齐上游 week.time 起始日）
SCENE_MONDAY = "monday"
SCENE_MONTHSTART = "monthstart"
SCENE_OVERLAP = "overlap"
SCENE_QUERY = "query"

_SECTION_ORDER: tuple[str, ...] = (
    schedule_rules.SECTION_DAY,
    schedule_rules.SECTION_TOMORROW,
    schedule_rules.SECTION_WEEK,
    schedule_rules.SECTION_MONTH,
)

# 幸运项规则（与用户模板 luckyItems 一致）：按段落类型返回 (标签, 字段值)
_WEEK_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("幸运日期", "lucky_day"),
    ("贵人星座", "grxz"),
    ("小人星座", "xrxz"),
)
_MONTH_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("吉利方位", "lucky_direction"),
    ("贵人星座", "grxz"),
    ("缘分星座", "yfxz"),
    ("小人星座", "xrxz"),
)
_DAY_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("吉利方位", "lucky_direction"),
    ("吉时", "lucky_time"),
    ("贵人星座", "grxz"),
)


def _clean_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def scene_for_sections(sections: Any) -> str:
    """段落组合 → 场景 key（日常 / monday / monthstart / overlap / query）。"""
    keys = [str(item or "").strip() for item in (sections or [])]
    present = {key for key in keys if key}
    if all(key in present for key in _SECTION_ORDER):
        return SCENE_QUERY
    if schedule_rules.SECTION_WEEK in present and schedule_rules.SECTION_MONTH in present:
        return SCENE_OVERLAP
    if schedule_rules.SECTION_WEEK in present:
        return SCENE_MONDAY
    if schedule_rules.SECTION_MONTH in present:
        return SCENE_MONTHSTART
    return SCENE_DAILY


def _format_section_time(key: str, raw: Any) -> str:
    """段落 time 字段展示格式：日/明日 YYYY-MM-DD；本周 起~止；本月 YYYY年M月。"""
    text = _clean_text(raw)
    if not text:
        return ""
    if key in (schedule_rules.SECTION_DAY, schedule_rules.SECTION_TOMORROW):
        if len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
        return text
    if key == schedule_rules.SECTION_WEEK:
        parts = [part for part in text.split("-") if part]
        if len(parts) == 2 and all(len(p) == 8 and p.isdigit() for p in parts):
            return f"{parts[0][:4]}-{parts[0][4:6]}-{parts[0][6:]} ~ {parts[1][:4]}-{parts[1][4:6]}-{parts[1][6:]}"
        return text
    if key == schedule_rules.SECTION_MONTH:
        if len(text) == 6 and text.isdigit():
            return f"{text[:4]}年{int(text[4:])}月"
        return text
    return text


def _section_notice(key: str, section: Any) -> str:
    if key == schedule_rules.SECTION_WEEK:
        notice = _clean_text(getattr(section, "week_notice", ""))
        notice = notice or _clean_text(getattr(section, "day_notice", ""))
        return notice
    return _clean_text(getattr(section, "day_notice", ""))


def lucky_items_for_section(key: str, section: Any) -> list[tuple[str, str]]:
    """按模板 luckyItems 规则返回该段幸运项 [(label, value)]。"""
    if key == schedule_rules.SECTION_WEEK:
        fields = _WEEK_LUCKY_FIELDS
    elif key == schedule_rules.SECTION_MONTH:
        fields = _MONTH_LUCKY_FIELDS
    else:
        fields = _DAY_LUCKY_FIELDS
    return [(label, _clean_text(getattr(section, field, ""))) for label, field in fields]


def _section_payload(key: str, section: Any) -> dict[str, Any]:
    """单段运势 → 海报段落数据（完整字段 + 幸运项列表）。"""
    lucky = lucky_items_for_section(key, section)
    return {
        "kind": key,
        "tag": schedule_rules.SECTION_LABELS.get(key, key),
        "time": _format_section_time(key, getattr(section, "time", "")),
        "notice": _section_notice(key, section),
        "summary_star": _star_count(getattr(section, "summary_star", None)),
        "general_txt": _clean_text(getattr(section, "general_txt", "")),
        "love_star": _star_count(getattr(section, "love_star", None)),
        "love_txt": _clean_text(getattr(section, "love_txt", "")),
        "work_star": _star_count(getattr(section, "work_star", None)),
        "work_txt": _clean_text(getattr(section, "work_txt", "")),
        "money_star": _star_count(getattr(section, "money_star", None)),
        "money_txt": _clean_text(getattr(section, "money_txt", "")),
        "health_txt": _clean_text(getattr(section, "health_txt", "")),
        "month_advantage": _clean_text(getattr(section, "month_advantage", "")),
        "month_weakness": _clean_text(getattr(section, "month_weakness", "")),
        "lucky_color": _clean_text(getattr(section, "lucky_color", "")),
        "lucky_num": _clean_text(getattr(section, "lucky_num", "")),
        "lucky_direction": _clean_text(getattr(section, "lucky_direction", "")),
        "lucky_time": _clean_text(getattr(section, "lucky_time", "")),
        "grxz": _clean_text(getattr(section, "grxz", "")),
        "xrxz": _clean_text(getattr(section, "xrxz", "")),
        "yfxz": _clean_text(getattr(section, "yfxz", "")),
        "lucky_day": _clean_text(getattr(section, "lucky_day", "")),
        "lucky": [{"label": label, "value": value} for label, value in lucky],
    }


def _resolve_sections(data: Any, keys: list[str]) -> dict[str, Any]:
    """从 HoroscopeData / 单个 HoroscopeSection 取出各段对象（缺失跳过）。"""
    getter = getattr(data, "section", None)
    if callable(getter):
        found: dict[str, Any] = {}
        for key in keys:
            section = getter(key)
            if section is not None:
                found[key] = section
        return found
    if data is not None and hasattr(data, "general_txt"):
        return {schedule_rules.SECTION_DAY: data}
    return {}


def _default_sections_for_date(date_str: str) -> list[str]:
    day = poster_palette.parse_day(date_str)
    if day is not None:
        return list(schedule_rules.sections_for_date(day))
    return [schedule_rules.SECTION_DAY]


def build_poster_data(
    star: str,
    date_str: str,
    data: Any,
    sections: Any = None,
    *,
    data_time: str = "",
) -> dict[str, Any]:
    """把 HoroscopeData（按场景选定的段落组合）整理为海报数据（纯字典，可 JSON 序列化）。

    data: HoroscopeData（多段）或单个 HoroscopeSection（兼容旧调用，仅今日段）；
    sections: 段落 key 列表；为空时按推送日期规则推导。
    """
    day_text = _clean_text(date_str)
    if sections is None:
        keys = _default_sections_for_date(day_text)
    else:
        keys = [str(item or "").strip() for item in sections]
    ordered_keys = [key for key in _SECTION_ORDER if key in keys]
    for key in keys:
        if key and key not in ordered_keys:
            ordered_keys.append(key)
    sections_map = _resolve_sections(data, ordered_keys)
    payloads: dict[str, dict[str, Any]] = {}
    present_keys: list[str] = []
    for key in ordered_keys:
        section = sections_map.get(key)
        if section is None:
            continue
        payloads[key] = _section_payload(key, section)
        present_keys.append(key)
    day_payload = payloads.get(schedule_rules.SECTION_DAY)
    if day_payload is None and payloads:
        day_payload = next(iter(payloads.values()))
    day_payload = day_payload or {}
    star_text = _clean_text(star)
    meta = sign_meta(star_text)
    return {
        "star": star_text,
        "sign_key": meta["key"],
        "date": day_text,
        "scene": scene_for_sections(present_keys),
        "sections": present_keys,
        "section_data": payloads,
        # 今日段顶层字段（兼容自定义模板占位符）
        "summary_star": day_payload.get("summary_star") or None,
        "love_star": day_payload.get("love_star") or None,
        "work_star": day_payload.get("work_star") or None,
        "money_star": day_payload.get("money_star") or None,
        "general_txt": day_payload.get("general_txt", ""),
        "love_txt": day_payload.get("love_txt", ""),
        "work_txt": day_payload.get("work_txt", ""),
        "money_txt": day_payload.get("money_txt", ""),
        "notice": day_payload.get("notice", ""),
        "lucky_color": day_payload.get("lucky_color", ""),
        "lucky_num": day_payload.get("lucky_num", ""),
        "lucky_direction": day_payload.get("lucky_direction", ""),
        "lucky_time": day_payload.get("lucky_time", ""),
        "grxz": day_payload.get("grxz", ""),
        "data_time": _clean_text(data_time) or day_text,
        "source": content_utils.SOURCE_NAME,
        "disclaimer": content_utils.DISCLAIMER,
    }


def _sample_section(
    time_text: str,
    *,
    notice: str = "",
    general_txt: str = "",
    love_txt: str = "",
    work_txt: str = "",
    money_txt: str = "",
    week_notice: str = "",
    health_txt: str = "",
    month_advantage: str = "",
    month_weakness: str = "",
    extra: dict[str, Any] | None = None,
) -> Any:
    from .sources import HoroscopeSection

    values: dict[str, Any] = {
        "time": time_text,
        "summary_star": 4,
        "love_star": 4,
        "work_star": 3,
        "money_star": 3,
        "general_txt": general_txt or "整体运势稳中有升，适合稳步推进手头计划。",
        "love_txt": love_txt or "与伴侣沟通顺畅，单身者有认识新朋友的机会。",
        "work_txt": work_txt or "工作节奏平稳，注意把握重点，避免分散精力。",
        "money_txt": money_txt or "财运平稳，理性消费，避免冲动购物。",
        "day_notice": notice or "保持积极心态，机会藏在细节里。",
        "week_notice": week_notice,
        "lucky_color": "香槟金",
        "lucky_num": "7",
        "lucky_direction": "正北方",
        "lucky_time": "09:00-11:00",
        "grxz": "射手座",
        "xrxz": "金牛座",
        "yfxz": "天秤座",
        "lucky_day": "星期日",
        "health_txt": health_txt,
        "month_advantage": month_advantage,
        "month_weakness": month_weakness,
    }
    if extra:
        values.update(extra)
    return HoroscopeSection(**values)


def sample_horoscope_data(day_text: str = "") -> Any:
    """示例四段运势数据（供海报预览与测试，日期默认当天）。"""
    from datetime import timedelta

    from .sources import HoroscopeData

    day = poster_palette.parse_day(day_text) or date.today()
    tomorrow = day + timedelta(days=1)
    week_end = day + timedelta(days=6)
    return HoroscopeData(
        star="狮子座",
        day=_sample_section(
            day.strftime("%Y%m%d"),
            notice="保持积极心态，机会藏在细节里。",
        ),
        tomorrow=_sample_section(
            tomorrow.strftime("%Y%m%d"),
            notice="保持谦逊，多倾听他人意见。",
            general_txt="明日整体运势平稳，适合按计划推进事务。",
        ),
        week=_sample_section(
            f"{day.strftime('%Y%m%d')}-{week_end.strftime('%Y%m%d')}",
            general_txt="本周整体能量充沛，适合处理积压事务。",
            week_notice="人际互动需耐心。",
            health_txt="健康方面注意保暖与规律作息。",
            extra={"lucky_day": "星期日"},
        ),
        month=_sample_section(
            day.strftime("%Y%m"),
            general_txt="本月整体运势亮眼，社交场合容易成为焦点。",
            notice="谨言慎行，避免争执。",
            month_advantage="社交魅力大增，易获贵人相助。",
            month_weakness="容易冲动消费，避免强势。",
        ),
    )


def sample_poster_data(
    date_str: str = "",
    *,
    sections: Any = None,
    star: str = "狮子座",
) -> dict[str, Any]:
    """自定义模板预览 / 海报测试用示例数据（默认日常场景：今日 + 明日）。"""
    day_text = _clean_text(date_str) or date.today().isoformat()
    data = sample_horoscope_data(day_text)
    keys = (
        sections
        if sections is not None
        else [
            schedule_rules.SECTION_DAY,
            schedule_rules.SECTION_TOMORROW,
        ]
    )
    return build_poster_data(star, day_text, data, keys, data_time=day_text)


def normalize_day(value: Any) -> str:
    return poster_palette.normalize_day(value)


def safe_name(value: Any, fallback: str = "horoscope") -> str:
    return poster_palette.safe_name(value, fallback)


def poster_digest(
    data: Any,
    style_key: str,
    background_path: Any,
    day_text: str,
    template_digest: str = "",
) -> str:
    """海报缓存指纹：数据 / 风格 / 背景文件 / 模板摘要综合 md5 前 8 位。"""
    bg_sig = "fallback"
    if background_path:
        try:
            stat = os.stat(str(background_path))
            mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1000000))
            bg_sig = f"{os.path.abspath(str(background_path))}:{stat.st_size}:{mtime_ns}"
        except Exception:
            bg_sig = "fallback"
    payload = {
        "data": data,
        "style": style_key,
        "day": day_text,
        "bg": bg_sig,
        "tpl": template_digest,
    }
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        encoded = str(payload)
    return hashlib.md5(encoded.encode("utf-8", errors="ignore")).hexdigest()[:8]


def _hex_to_rgb(value: Any, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 6:
        try:
            return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
        except ValueError:
            return fallback
    return fallback


def _date_line(day_text: str) -> str:
    day = poster_palette.parse_day(day_text)
    if day is None:
        return str(day_text or "")
    weekday = "星期" + "一二三四五六日"[day.weekday()]
    return f"{day.year}年{day.month}月{day.day}日 {weekday}"


def _open_background(image_mod: Any, path: Any, width: int, height: int) -> Any:
    target = str(path or "").strip()
    if not target or not os.path.isfile(target):
        return None
    try:
        with image_mod.open(target) as img:
            converted = img.convert("RGBA")
        resized = poster_palette.cover_resize(converted, width, height, image_mod)
        return resized.convert("RGB")
    except Exception:
        return None


def _draw_gradient(
    draw: Any,
    width: int,
    height: int,
    top: tuple[int, int, int],
    bottom: tuple[int, int, int],
) -> None:
    if height <= 1:
        draw.line([(0, 0), (width, 0)], fill=top)
        return
    for y in range(height):
        color = poster_palette.blend(top, bottom, y / float(height - 1))
        draw.line([(0, y), (width, y)], fill=color)


def _draw_decor(
    draw: Any,
    width: int,
    height: int,
    palette: dict[str, Any],
    accent: tuple[int, int, int],
    muted: tuple[int, int, int],
    bg_top: tuple[int, int, int],
) -> None:
    """按风格画模板自带装饰（纯 Pillow 图形，供无 AI 背景时使用）。"""
    decor = str(palette.get("decor") or "moon_stars")
    seed = sum(ord(ch) for ch in str(palette.get("key") or ""))
    for index in range(52):
        px = int((seed * 37 + index * 197) % max(1, width))
        py = int((seed * 53 + index * 149) % max(1, int(height * 0.72)))
        radius = 2 + (index % 3)
        tint = accent if index % 4 == 0 else muted
        draw.ellipse((px - radius, py - radius, px + radius, py + radius), fill=tint)
    if decor in ("moon_stars", "lunar"):
        cx, cy = int(width * 0.78), int(height * 0.16)
        radius = int(min(width, height) * 0.095)
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=accent)
        shift = int(radius * 0.42)
        draw.ellipse(
            (
                cx - radius + shift,
                cy - radius - int(radius * 0.15),
                cx + radius + shift,
                cy + radius - int(radius * 0.15),
            ),
            fill=bg_top,
        )
    if decor in ("constellation_lines", "tarot", "neon_grid", "galaxy"):
        points = [
            (int(width * 0.68), int(height * 0.10)),
            (int(width * 0.80), int(height * 0.16)),
            (int(width * 0.90), int(height * 0.11)),
            (int(width * 0.85), int(height * 0.24)),
            (int(width * 0.72), int(height * 0.22)),
        ]
        for first, second in zip(points, points[1:] + points[:1]):
            draw.line([first, second], fill=muted, width=2)
        for px, py in points:
            draw.ellipse((px - 6, py - 6, px + 6, py + 6), fill=accent)
    if decor == "dawn":
        cx, cy = int(width * 0.8), int(height * 0.16)
        for radius in (150, 110, 78):
            blended = poster_palette.blend((255, 233, 196), accent, 0.35 - radius / 600.0)
            draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=blended)


def render_poster(
    data: Any,
    *,
    background_path: Any = None,
    out_dir: str = "",
    style_name: str = "",
    date_str: str = "",
) -> str | None:
    """Pillow 离线海报（仅保留作测试 / 兜底，线上不再调用）；无 Pillow 返回 None。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    try:
        data_dict = data if isinstance(data, dict) else {}
        day_text = normalize_day(date_str or data_dict.get("date"))
        star = str(data_dict.get("star") or "").strip()
        palette = resolve_palette(style_name)
        width = int(palette.get("width") or CANVAS_W)
        height = int(palette.get("height") or CANVAS_H)
        if palette.get("adaptive_height"):
            # 兜底 Pillow 画布固定高度：为自适应基准高度时给足今日一张海报的排版空间
            height = max(height, 1440)
        target_dir = str(out_dir or "").strip()
        if not target_dir:
            return None
        os.makedirs(target_dir, exist_ok=True)
        digest = poster_digest(
            data_dict, str(palette.get("key") or ""), background_path, day_text
        )
        filename = (
            f"poster_{safe_name(day_text, 'day')}_{safe_name(star, 'star')}_{digest}.png"
        )
        path = os.path.join(target_dir, filename)

        bg_top = _hex_to_rgb(palette.get("bg_top"), (8, 14, 36))
        bg_bottom = _hex_to_rgb(palette.get("bg_bottom"), (24, 34, 78))
        accent = _hex_to_rgb(palette.get("accent"), (244, 199, 107))
        text_color = _hex_to_rgb(palette.get("text"), (246, 241, 227))
        muted = _hex_to_rgb(palette.get("muted"), (184, 196, 230))

        canvas = Image.new("RGB", (width, height), bg_top)
        draw = ImageDraw.Draw(canvas)
        background = _open_background(Image, background_path, width, height)
        if background is not None:
            canvas.paste(background, (0, 0))
            scrim = Image.new(
                "RGBA", (width, height), tuple(palette.get("scrim", (8, 14, 38, 170)))
            )
            canvas = Image.alpha_composite(canvas.convert("RGBA"), scrim).convert("RGB")
            draw = ImageDraw.Draw(canvas)
        else:
            _draw_gradient(draw, width, height, bg_top, bg_bottom)
            _draw_decor(draw, width, height, palette, accent, muted, bg_top)

        cache: dict[tuple[str, int, bool], Any] = {}
        serif = bool(palette.get("font_serif", True))
        scale = min(width, height) / 1080.0
        margin = int(64 * scale)
        content_w = width - 2 * margin
        x = margin
        y = margin

        def font_obj(kind: str, size: float) -> Any:
            return poster_palette.font(
                ImageFont, kind, max(12, int(size)), cache, serif=serif
            )

        star_text = star or str(palette.get("name") or "星座")
        poster_palette.draw_text(
            draw, (x, y), star_text, font_obj("bold", 92 * scale), text_color, anchor="lt"
        )
        y += int(112 * scale)
        poster_palette.draw_text(
            draw,
            (x, y),
            _date_line(day_text),
            font_obj("regular", 34 * scale),
            muted,
            anchor="lt",
        )
        y += int(58 * scale)
        summary_stars = content_utils.format_stars(data_dict.get("summary_star"))
        if summary_stars:
            poster_palette.draw_text(
                draw,
                (x, y),
                summary_stars,
                font_obj("bold", 54 * scale),
                accent,
                anchor="lt",
            )
            poster_palette.draw_text(
                draw,
                (x + int(300 * scale), y + int(10 * scale)),
                "综合运势",
                font_obj("regular", 30 * scale),
                muted,
                anchor="lt",
            )
            y += int(82 * scale)

        dims = (
            ("综合", "summary_star"),
            ("爱情", "love_star"),
            ("事业", "work_star"),
            ("财运", "money_star"),
        )
        bars = [(label, _star_count(data_dict.get(key))) for label, key in dims]
        bars = [(label, count) for label, count in bars if count > 0]
        if bars:
            y += int(8 * scale)
            bar_bg = poster_palette.blend(bg_bottom, accent, 0.28)
            for label, count in bars:
                poster_palette.draw_text(
                    draw,
                    (x, y + int(10 * scale)),
                    label,
                    font_obj("bold", 30 * scale),
                    text_color,
                    anchor="lt",
                )
                bar_x0 = x + int(110 * scale)
                bar_x1 = x + content_w - int(190 * scale)
                bar_y0 = y + int(18 * scale)
                bar_y1 = bar_y0 + int(20 * scale)
                poster_palette.round_rect(
                    draw, (bar_x0, bar_y0, bar_x1, bar_y1), 10 * scale, bar_bg
                )
                fill_x1 = bar_x0 + max(0.0, (bar_x1 - bar_x0) * (count / 5.0))
                poster_palette.round_rect(
                    draw, (bar_x0, bar_y0, fill_x1, bar_y1), 10 * scale, accent
                )
                poster_palette.draw_text(
                    draw,
                    (x + content_w, y + int(10 * scale)),
                    content_utils.format_stars(count),
                    font_obj("bold", 30 * scale),
                    accent,
                    anchor="rt",
                )
                y += int(58 * scale)

        y += int(14 * scale)
        footer_h = int(84 * scale)
        body_limit = height - margin - footer_h
        blocks = (
            ("综合解读", data_dict.get("general_txt"), 3),
            ("今日提醒", data_dict.get("notice"), 2),
            ("爱情运势", data_dict.get("love_txt"), 2),
            ("事业运势", data_dict.get("work_txt"), 2),
            ("财运运势", data_dict.get("money_txt"), 2),
        )
        for title, raw, max_lines in blocks:
            body_text = str(raw or "").strip()
            if not body_text or y > body_limit - int(50 * scale):
                continue
            poster_palette.draw_text(
                draw, (x, y), title, font_obj("bold", 28 * scale), accent, anchor="lt"
            )
            y += int(40 * scale)
            text_font = font_obj("regular", 26 * scale)
            lines = poster_palette.wrap_text(
                draw, body_text, text_font, content_w, max_lines=max_lines
            )
            for line in lines:
                if y > body_limit - int(10 * scale):
                    break
                poster_palette.draw_text(
                    draw, (x, y), line, text_font, text_color, anchor="lt"
                )
                y += int(36 * scale)
            y += int(10 * scale)

        lucky_items = (
            ("幸运色", data_dict.get("lucky_color")),
            ("幸运数字", data_dict.get("lucky_num")),
            ("吉利方位", data_dict.get("lucky_direction")),
            ("吉时", data_dict.get("lucky_time")),
            ("贵人星座", data_dict.get("grxz")),
        )
        panel_h = int(150 * scale)
        panel_y = height - margin - footer_h - panel_h
        panel_fill = tuple(palette.get("panel", (20, 30, 72)))
        poster_palette.round_rect(
            draw,
            (margin, panel_y, width - margin, panel_y + panel_h),
            18 * scale,
            panel_fill,
        )
        cell_w = content_w / 5.0
        for index, (label, value) in enumerate(lucky_items):
            cell_x = margin + int(cell_w * index + 14 * scale)
            poster_palette.draw_text(
                draw,
                (cell_x, panel_y + int(28 * scale)),
                label,
                font_obj("regular", 21 * scale),
                muted,
                anchor="lt",
            )
            display = str(value or "").strip() or "—"
            poster_palette.draw_text(
                draw,
                (cell_x, panel_y + int(68 * scale)),
                display,
                font_obj("bold", 26 * scale),
                text_color,
                anchor="lt",
            )

        footer_y = height - margin - int(52 * scale)
        source = str(data_dict.get("source") or content_utils.SOURCE_NAME)
        stamp = str(data_dict.get("data_time") or day_text or "")
        footer_text = (
            f"数据来源：{source} ｜ 数据时间：{stamp}" if stamp else f"数据来源：{source}"
        )
        small_font = font_obj("regular", 20 * scale)
        poster_palette.draw_text(
            draw, (x, footer_y), footer_text, small_font, muted, anchor="lt"
        )
        disclaimer = str(data_dict.get("disclaimer") or content_utils.DISCLAIMER)
        poster_palette.draw_text(
            draw,
            (x, footer_y + int(28 * scale)),
            disclaimer,
            small_font,
            muted,
            anchor="lt",
        )

        canvas.save(path, format="PNG")
        poster_palette.cleanup_poster_cache(target_dir)
        return path
    except Exception as exc:
        logger.warning(f"[推送中心][horoscope] Pillow 海报渲染失败: {exc}")
        return None
