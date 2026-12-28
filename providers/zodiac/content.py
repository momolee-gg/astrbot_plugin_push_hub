"""生肖运势文案：一条消息只含一个生肖，按今日 / 明日 / 本月分节。

- 今日 / 明日：事业 / 财运 / 感情（指数星级 + 解读），今日另含幸运项；
- 本月：总体趋势、本月总结、感情 / 事业 / 财运 / 健康、本月建议（无星级）；
- summary_txt 与 total_txt 相同时只输出「总体趋势」；
- 缺段不输出、不报错、不占位；不改写上游文案；
- 结尾标注数据来源与数据时间，说明娱乐参考、不做决策建议。
"""

from __future__ import annotations

from typing import Any

from .params import ANIMAL_EMOJI
from .schedule_rules import (
    ALL_SECTIONS,
    SECTION_DAY,
    SECTION_LABELS,
    SECTION_MONTH,
    SECTION_TOMORROW,
)
from .sources import ZodiacData, ZodiacSection

SOURCE_NAME = "ShowAPI 生肖运势（2219-1）"
DISCLAIMER = "运势内容为娱乐参考，不做决策建议。"

_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("career_star", "career_txt", "事业"),
    ("money_star", "money_txt", "财运"),
    ("love_star", "love_txt", "感情"),
)

_MONTH_FIELDS: tuple[tuple[str, str], ...] = (
    ("love_txt", "感情运势"),
    ("career_txt", "事业运势"),
    ("money_txt", "财运运势"),
    ("health_txt", "健康运势"),
    ("advice_txt", "本月建议"),
)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def format_stars(value: Any) -> str:
    """星级数值（1-5）转为 ★★★☆☆ 形式；缺失 / 非法返回空串。"""
    if value is None or isinstance(value, bool):
        return ""
    try:
        count = int(value)
    except (TypeError, ValueError):
        return ""
    if count <= 0:
        return ""
    count = min(count, 5)
    return "★" * count + "☆" * (5 - count)


def _fmt_yyyymmdd(raw: Any) -> str:
    text = _text(raw)
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _heading(key: str, section: ZodiacSection) -> str:
    label = SECTION_LABELS.get(key, key)
    raw = _text(section.time)
    if key == SECTION_MONTH and len(raw) == 6 and raw.isdigit():
        return f"【{label}（{raw[:4]}年{int(raw[4:])}月）】"
    return f"【{label}】"


def _append_lucky_items(lines: list[str], section: ZodiacSection) -> None:
    first: list[str] = []
    if section.lucky_color:
        first.append(f"幸运色：{section.lucky_color}")
    if section.lucky_num:
        first.append(f"幸运数字：{section.lucky_num}")
    if section.lucky_direction:
        first.append(f"幸运方位：{section.lucky_direction}")
    if first:
        lines.append(" ｜ ".join(first))
    second: list[str] = []
    if section.lucky_jewelry:
        second.append(f"开运饰品：{section.lucky_jewelry}")
    if section.lucky_noble:
        second.append(f"贵人属相：{section.lucky_noble}")
    if second:
        lines.append(" ｜ ".join(second))


def _append_month_items(lines: list[str], section: ZodiacSection) -> None:
    total = _text(section.total_txt)
    summary = _text(section.summary_txt)
    if total:
        lines.append(f"总体趋势：{total}")
    if summary and summary != total:
        lines.append(f"本月总结：{summary}")
    for attr, label in _MONTH_FIELDS:
        value = _text(getattr(section, attr, ""))
        if value:
            lines.append(f"{label}：{value}")


def format_section(section: ZodiacSection, key: str) -> list[str]:
    """单段运势文案行列表（不含前后空行）。"""
    lines = [_heading(key, section)]
    if key == SECTION_MONTH:
        _append_month_items(lines, section)
        return lines
    for star_attr, txt_attr, dim_label in _DIMENSIONS:
        dim_stars = format_stars(getattr(section, star_attr, None))
        if dim_stars:
            lines.append(f"{dim_label}指数：{dim_stars}")
        dim_text = _text(getattr(section, txt_attr, ""))
        if dim_text:
            lines.append(f"{dim_label}解读：{dim_text}")
    if key == SECTION_DAY:
        _append_lucky_items(lines, section)
    return lines


def data_date_text(data: ZodiacData) -> str:
    """数据日期（YYYY-MM-DD）：优先取今日段的 time（yyyyMMdd），其次顶层 date。"""
    day = data.section(SECTION_DAY)
    if day is not None and len(_text(day.time)) == 8 and _text(day.time).isdigit():
        return _fmt_yyyymmdd(day.time)
    if len(_text(data.date)) == 8 and _text(data.date).isdigit():
        return _fmt_yyyymmdd(data.date)
    for key in (SECTION_TOMORROW, SECTION_MONTH):
        section = data.section(key)
        if section is None:
            continue
        raw = _text(section.time)
        if key == SECTION_MONTH and len(raw) == 6 and raw.isdigit():
            return f"{raw[:4]}-{raw[4:]}"
        if len(raw) == 8 and raw.isdigit():
            return _fmt_yyyymmdd(raw)
    return ""


def _data_time_text(data: ZodiacData) -> str:
    return data_date_text(data)


def footer_lines(data: ZodiacData) -> list[str]:
    stamp = _data_time_text(data)
    if stamp:
        return [f"数据来源：{SOURCE_NAME} ｜ 数据时间：{stamp}", DISCLAIMER]
    return [f"数据来源：{SOURCE_NAME}", DISCLAIMER]


def _title(animal: str, date_str: str) -> str:
    emoji = ANIMAL_EMOJI.get(animal, "")
    prefix = f"{emoji} {animal}" if emoji else animal
    return f"{prefix} · 运势（{date_str}）"


def build_text(
    animal: str,
    date_str: str,
    data: ZodiacData,
    sections: list[str] | tuple[str, ...],
) -> str:
    """按段落组合组装一条生肖运势消息（仅含一个生肖）。"""
    lines = [_title(animal, date_str), ""]
    for key in sections:
        section = data.section(key)
        if section is None:
            continue
        lines.extend(format_section(section, key))
        lines.append("")
    lines.extend(footer_lines(data))
    return "\n".join(lines).strip()


def build_query_text(animal: str, date_str: str, data: ZodiacData) -> str:
    """主动查询文案：三段全给（今日 + 明日 + 本月），不套用推送日期规则。"""
    return build_text(animal, date_str, data, list(ALL_SECTIONS))
