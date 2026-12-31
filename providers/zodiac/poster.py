"""生肖海报（按推送场景展示全部段落）：风格定义、生肖视觉表、数据装配与缓存指纹。

- 唯一内置风格「十二生肖专属」（key=zodiac_gold，与油价 / 星座分开）：750 宽（手机竖屏适配）、高度随内容自适应；
- 12 生肖视觉表（代码 / 英文名 / 符号 / 地支 / 五行）内置于本模块，12 套配色由模板 CSS 按 data-animal 切换；
- 风格选择：仅 1 套内置风格时退化为固定；random / rotate / fixed 均不报错；
- 海报段落由推送日期决定（日常 今日+明日 / 月初 今日+本月 / 主动查询 三段全给），
  接口无周运 / 年运，故没有星座的 monday / overlap 场景；
- 背景与立轴版式由模板 CSS 内置生成，画心图使用 poster_assets/ 下 12 生肖定版图
  （渲染时转为 base64 data URI 注入），不调用模型生图，也不设 ai_background_enable；
- 不做 Pillow 兜底：出图统一走 poster_html.py（HTML + Chromium），失败返回 None 由调用方降级纯文字。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
from datetime import date
from typing import Any

from ...hub.poster import palette as poster_palette
from . import content as content_utils
from . import schedule_rules
from .params import (
    ANIMAL_CODES,
    ANIMAL_EMOJI,
    ANIMAL_LABELS,
    ANIMAL_NAMES_BY_CODE,
    DEFAULT_GEN_STYLE_MODE,
    GEN_STYLE_MODES,
)

CANVAS_W = 1080
CANVAS_H = 1440
# 自适应高度模板的基准高度（= 模板 .poster min-height，截图取内容实际高度）
ADAPTIVE_BASE_H = 750

POSTER_STYLE_KEYS: tuple[str, ...] = ("zodiac_gold",)

_STYLE_KEY_ALIASES: dict[str, str] = {
    "十二生肖专属": "zodiac_gold",
    "zodiac_gold": "zodiac_gold",
}

# 已下线的旧内置风格名称 / key：配置或状态里残留时回退默认风格（生肖当前无旧风格，保留接口兼容）
LEGACY_STYLE_NAMES: frozenset[str] = frozenset()

DEFAULT_STYLE_KEY = "zodiac_gold"

_PALETTES: dict[str, dict[str, Any]] = {
    "zodiac_gold": {
        "key": "zodiac_gold",
        "name": "十二生肖专属",
        "width": 750,
        "height": ADAPTIVE_BASE_H,
        "aspect_ratio": "3:4",
        "adaptive_height": True,
        "bg_top": "#0f0b1e",
        "bg_bottom": "#2a1638",
        "accent": "#f4c76b",
        "text": "#ffffff",
        "muted": "#d6cbb8",
        "panel": (20, 14, 34),
        "scrim": (15, 11, 30, 170),
        "font_serif": True,
        "decor": "zodiac_pattern",
    },
}

# ======================== 12 生肖视觉表（代码 / 英文名 / 符号 / 地支 / 五行） ========================

_ANIMAL_EN: dict[str, str] = {
    "鼠": "RAT",
    "牛": "OX",
    "虎": "TIGER",
    "兔": "RABBIT",
    "龙": "DRAGON",
    "蛇": "SNAKE",
    "马": "HORSE",
    "羊": "GOAT",
    "猴": "MONKEY",
    "鸡": "ROOSTER",
    "狗": "DOG",
    "猪": "PIG",
}

_ANIMAL_BRANCHES: dict[str, str] = {
    "鼠": "子",
    "牛": "丑",
    "虎": "寅",
    "兔": "卯",
    "龙": "辰",
    "蛇": "巳",
    "马": "午",
    "羊": "未",
    "猴": "申",
    "鸡": "酉",
    "狗": "戌",
    "猪": "亥",
}

_ANIMAL_ELEMENTS: dict[str, str] = {
    "鼠": "水",
    "牛": "土",
    "虎": "木",
    "兔": "木",
    "龙": "土",
    "蛇": "火",
    "马": "火",
    "羊": "土",
    "猴": "金",
    "鸡": "金",
    "狗": "土",
    "猪": "水",
}

ANIMAL_META: dict[str, dict[str, str]] = {
    name: {
        "key": ANIMAL_CODES[name],
        "en": _ANIMAL_EN[name],
        "glyph": ANIMAL_EMOJI[name],
        "branch": _ANIMAL_BRANCHES[name],
        "element": _ANIMAL_ELEMENTS[name],
    }
    for name in ANIMAL_LABELS
}


def _empty_animal_meta() -> dict[str, str]:
    return {"key": "", "en": "", "glyph": "", "branch": "", "element": ""}


def animal_meta(animal: Any) -> dict[str, str]:
    """生肖中文名 / 代码 / 英文名 / 地支+生肖 → 视觉元数据；未知返回空值项。"""
    text = str(animal or "").strip()
    if not text:
        return _empty_animal_meta()
    meta = ANIMAL_META.get(text)
    if meta:
        return dict(meta)
    if text in ANIMAL_NAMES_BY_CODE:
        return dict(ANIMAL_META[ANIMAL_NAMES_BY_CODE[text]])
    lowered = text.lower()
    for name, item in ANIMAL_META.items():
        if item["key"] == lowered or item["en"].lower() == lowered:
            return dict(item)
        if item["branch"] + name == text:
            return dict(item)
    return _empty_animal_meta()


def animal_display(
    animal: Any,
    animal_key: Any = "",
    shenxiao: Any = "",
    glyph: Any = "",
) -> dict[str, str]:
    """归一化海报生肖展示字段（name / key / shenxiao / glyph / en / branch / element）。"""
    text = str(animal or "").strip()
    code = str(animal_key or "").strip()
    meta = animal_meta(text)
    if not meta["key"] and code:
        meta = animal_meta(code)
    if not meta["key"] and text:
        meta = animal_meta(text)
    if text in ANIMAL_META:
        name = text
    elif text in ANIMAL_NAMES_BY_CODE:
        name = ANIMAL_NAMES_BY_CODE[text]
    elif meta["key"] in ANIMAL_NAMES_BY_CODE:
        name = ANIMAL_NAMES_BY_CODE[meta["key"]]
    elif code in ANIMAL_NAMES_BY_CODE:
        name = ANIMAL_NAMES_BY_CODE[code]
    else:
        name = text
    key = meta["key"] or code
    sx_text = str(shenxiao or "").strip()
    if not sx_text and meta["branch"] and name in ANIMAL_META:
        sx_text = meta["branch"] + name
    glyph_text = (
        str(glyph or "").strip()
        or ANIMAL_EMOJI.get(name, "")
        or str(meta.get("glyph") or "")
    )
    return {
        "name": name,
        "key": key,
        "shenxiao": sx_text,
        "glyph": glyph_text,
        "en": str(meta.get("en") or ""),
        "branch": str(meta.get("branch") or ""),
        "element": str(meta.get("element") or ""),
    }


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
    """模板视口尺寸（内置风格为 750 宽 × 自适应基准高 750，适配手机竖屏）；未知 key 回退默认风格。"""
    palette = _PALETTES.get(str(key or "").strip()) or _PALETTES[DEFAULT_STYLE_KEY]
    return (
        int(palette.get("width") or CANVAS_W),
        int(palette.get("height") or ADAPTIVE_BASE_H),
    )


def is_legacy_style_name(name: Any) -> bool:
    """是否为已下线的旧内置风格名称或 key（生肖当前无旧风格）。"""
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
SCENE_MONTHSTART = "monthstart"
SCENE_QUERY = "query"

_SECTION_ORDER: tuple[str, ...] = (
    schedule_rules.SECTION_DAY,
    schedule_rules.SECTION_TOMORROW,
    schedule_rules.SECTION_MONTH,
)

# 幸运项只在今日段：按段落类型返回 (标签, 字段值)
_DAY_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("幸运方位", "lucky_direction"),
    ("开运饰品", "lucky_jewelry"),
    ("贵人属相", "lucky_noble"),
)


def _clean_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def scene_for_sections(sections: Any) -> str:
    """段落组合 → 场景 key（日常 daily / 月初 monthstart / 主动查询 query）。"""
    keys = [str(item or "").strip() for item in (sections or [])]
    present = {key for key in keys if key}
    if all(key in present for key in _SECTION_ORDER):
        return SCENE_QUERY
    if schedule_rules.SECTION_MONTH in present:
        return SCENE_MONTHSTART
    return SCENE_DAILY


def _format_section_time(key: str, raw: Any) -> str:
    """段落 time 字段展示格式：日 / 明日 YYYY-MM-DD；本月 YYYY年M月。"""
    text = _clean_text(raw)
    if not text:
        return ""
    if key in (schedule_rules.SECTION_DAY, schedule_rules.SECTION_TOMORROW):
        if len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
        return text
    if key == schedule_rules.SECTION_MONTH:
        if len(text) == 6 and text.isdigit():
            return f"{text[:4]}年{int(text[4:])}月"
        return text
    return text


def lucky_items_for_section(key: str, section: Any) -> list[tuple[str, str]]:
    """按段落规则返回幸运项 [(label, value)]：仅今日段有幸运项。"""
    if key != schedule_rules.SECTION_DAY:
        return []
    return [
        (label, _clean_text(getattr(section, field, "")))
        for label, field in _DAY_LUCKY_FIELDS
    ]


def _section_payload(key: str, section: Any) -> dict[str, Any]:
    """单段运势 → 海报段落数据（完整字段 + 幸运项列表；本月无星级、明日无幸运项）。"""
    is_month = key == schedule_rules.SECTION_MONTH
    is_day = key == schedule_rules.SECTION_DAY
    lucky = lucky_items_for_section(key, section)
    return {
        "kind": key,
        "tag": schedule_rules.SECTION_LABELS.get(key, key),
        "time": _format_section_time(key, getattr(section, "time", "")),
        "career_star": 0
        if is_month
        else _star_count(getattr(section, "career_star", None)),
        "money_star": 0 if is_month else _star_count(getattr(section, "money_star", None)),
        "love_star": 0 if is_month else _star_count(getattr(section, "love_star", None)),
        "career_txt": _clean_text(getattr(section, "career_txt", "")),
        "money_txt": _clean_text(getattr(section, "money_txt", "")),
        "love_txt": _clean_text(getattr(section, "love_txt", "")),
        "lucky_color": _clean_text(getattr(section, "lucky_color", "")) if is_day else "",
        "lucky_num": _clean_text(getattr(section, "lucky_num", "")) if is_day else "",
        "lucky_direction": _clean_text(getattr(section, "lucky_direction", ""))
        if is_day
        else "",
        "lucky_jewelry": _clean_text(getattr(section, "lucky_jewelry", ""))
        if is_day
        else "",
        "lucky_noble": _clean_text(getattr(section, "lucky_noble", "")) if is_day else "",
        "total_txt": _clean_text(getattr(section, "total_txt", "")),
        "summary_txt": _clean_text(getattr(section, "summary_txt", "")),
        "health_txt": _clean_text(getattr(section, "health_txt", "")),
        "advice_txt": _clean_text(getattr(section, "advice_txt", "")),
        "lucky": [{"label": label, "value": value} for label, value in lucky],
    }


def _resolve_sections(data: Any, keys: list[str]) -> dict[str, Any]:
    """从 ZodiacData / 单个 ZodiacSection 取出各段对象（缺失跳过）。"""
    getter = getattr(data, "section", None)
    if callable(getter):
        found: dict[str, Any] = {}
        for key in keys:
            section = getter(key)
            if section is not None:
                found[key] = section
        return found
    if data is not None and hasattr(data, "career_txt"):
        return {schedule_rules.SECTION_DAY: data}
    return {}


def _default_sections_for_date(date_str: str) -> list[str]:
    day = poster_palette.parse_day(date_str)
    if day is not None:
        return list(schedule_rules.sections_for_date(day))
    return [schedule_rules.SECTION_DAY]


def _normalize_sections(sections: Any, date_str: str) -> list[str]:
    """段落列表归一化；为空（None / 空列表 / 空串）时按推送日期规则推导。"""
    if sections is None:
        return _default_sections_for_date(date_str)
    if isinstance(sections, str):
        raw_keys = [sections]
    elif isinstance(sections, (list, tuple, set)):
        raw_keys = list(sections)
    else:
        raw_keys = [sections]
    keys = [str(item or "").strip() for item in raw_keys]
    keys = [key for key in keys if key]
    if not keys:
        return _default_sections_for_date(date_str)
    return keys


def build_poster_data(
    animal: str,
    date_str: str,
    data: Any,
    sections: Any = None,
    *,
    data_time: str = "",
) -> dict[str, Any]:
    """把 ZodiacData（按场景选定的段落组合）整理为海报数据（纯字典，可 JSON 序列化）。

    data: ZodiacData（多段）或单个 ZodiacSection（兼容旧调用，仅今日段）；
    sections: 段落 key 列表；为空时按推送日期规则推导。
    """
    day_text = _clean_text(date_str)
    keys = _normalize_sections(sections, day_text)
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
    sx_code = _clean_text(getattr(data, "sx", ""))
    animal_text = _clean_text(animal)
    if animal_text:
        # 显式传入的生肖优先；仅已知生肖才采用接口返回的「地支 + 生肖」
        known = animal_meta(animal_text)["key"]
        display = animal_display(
            animal_text,
            "",
            getattr(data, "shenxiao", "") if known else "",
            "",
        )
    else:
        display = animal_display("", sx_code, getattr(data, "shenxiao", ""), "")
    return {
        "animal": display["name"],
        "animal_key": display["key"],
        "shenxiao": display["shenxiao"],
        "glyph": display["glyph"],
        "date": day_text,
        "scene": scene_for_sections(present_keys),
        "sections": present_keys,
        "section_data": payloads,
        # 今日段顶层字段（兼容自定义模板占位符）
        "career_star": day_payload.get("career_star") or None,
        "money_star": day_payload.get("money_star") or None,
        "love_star": day_payload.get("love_star") or None,
        "career_txt": day_payload.get("career_txt", ""),
        "money_txt": day_payload.get("money_txt", ""),
        "love_txt": day_payload.get("love_txt", ""),
        "lucky_color": day_payload.get("lucky_color", ""),
        "lucky_num": day_payload.get("lucky_num", ""),
        "lucky_direction": day_payload.get("lucky_direction", ""),
        "lucky_jewelry": day_payload.get("lucky_jewelry", ""),
        "lucky_noble": day_payload.get("lucky_noble", ""),
        "data_time": _clean_text(data_time) or day_text,
        "source": content_utils.SOURCE_NAME,
        "disclaimer": content_utils.DISCLAIMER,
    }


def _sample_section(time_text: str, *, kind: str = schedule_rules.SECTION_DAY) -> Any:
    from .sources import ZodiacSection

    values: dict[str, Any] = {
        "time": time_text,
        "career_txt": "工作节奏平稳，理清轻重缓急，稳步推进手头计划。",
        "money_txt": "财运表现平稳，理性消费，避免冲动购物。",
        "love_txt": "感情运势平和，多换位思考，沟通更顺畅。",
    }
    if kind == schedule_rules.SECTION_MONTH:
        values.update(
            {
                "total_txt": "本月整体运势平稳，适合按计划推进事务，注意劳逸结合。",
                "summary_txt": "本月整体运势平稳，适合按计划推进事务，注意劳逸结合。",
                "love_txt": "本月感情运势平稳，多沟通、多包容，关系更融洽。",
                "career_txt": "本月事业稳步推进，注意文书细节，避免口舌之争。",
                "money_txt": "本月财运平平，以储蓄和保值为主，避免高风险投资。",
                "health_txt": "本月注意防寒保暖与规律作息，适量运动，饮食清淡。",
                "advice_txt": "本月理财需谨慎，切勿听信小道消息，量入为出。",
            }
        )
        return ZodiacSection(**values)
    values.update(
        {
            "career_star": 3,
            "money_star": 3,
            "love_star": 2,
        }
    )
    if kind == schedule_rules.SECTION_DAY:
        values.update(
            {
                "lucky_color": "蓝色",
                "lucky_num": "6",
                "lucky_direction": "东北方向",
                "lucky_jewelry": "黑曜石",
                "lucky_noble": "属牛的人",
            }
        )
    return ZodiacSection(**values)


def sample_zodiac_data(day_text: str = "") -> Any:
    """示例三段运势数据（供海报预览与测试，日期默认当天）。"""
    from datetime import timedelta

    from .sources import ZodiacData

    day = poster_palette.parse_day(day_text) or date.today()
    tomorrow = day + timedelta(days=1)
    return ZodiacData(
        sx="shu",
        date=day.strftime("%Y%m%d"),
        shenxiao="子鼠",
        day=_sample_section(day.strftime("%Y%m%d")),
        tomorrow=_sample_section(
            tomorrow.strftime("%Y%m%d"), kind=schedule_rules.SECTION_TOMORROW
        ),
        month=_sample_section(day.strftime("%Y%m"), kind=schedule_rules.SECTION_MONTH),
    )


def sample_poster_data(
    date_str: str = "",
    *,
    sections: Any = None,
    animal: str = "鼠",
) -> dict[str, Any]:
    """自定义模板预览 / 海报测试用示例数据（默认日常场景：今日 + 明日）。"""
    day_text = _clean_text(date_str) or date.today().isoformat()
    data = sample_zodiac_data(day_text)
    keys = (
        sections
        if sections is not None
        else [schedule_rules.SECTION_DAY, schedule_rules.SECTION_TOMORROW]
    )
    return build_poster_data(animal, day_text, data, keys, data_time=day_text)


def normalize_day(value: Any) -> str:
    return poster_palette.normalize_day(value)


def safe_name(value: Any, fallback: str = "zodiac") -> str:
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
