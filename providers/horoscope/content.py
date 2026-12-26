"""星座运势文案：一条消息只含一个星座，按今日 / 明日 / 本周 / 本月分节。

- 每节：综合星级、一句提醒、综合解读、四维（爱情 / 事业 / 财运）星级与解读、幸运项；
- 本周另含健康运势、小人星座、幸运日期；本月另含本月优势、本月弱势、缘分星座、小人星座；
- 结尾标注数据来源与数据时间，说明娱乐参考、不做决策建议。
"""

from __future__ import annotations

from typing import Any

from .schedule_rules import (
    ALL_SECTIONS,
    SECTION_DAY,
    SECTION_LABELS,
    SECTION_MONTH,
    SECTION_TOMORROW,
    SECTION_WEEK,
)
from .sources import HoroscopeData, HoroscopeSection

SOURCE_NAME = "ShowAPI 星座运势（872-1）"
DISCLAIMER = "运势内容为娱乐参考，不做决策建议。"

_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("love_star", "love_txt", "爱情"),
    ("work_star", "work_txt", "事业"),
    ("money_star", "money_txt", "财运"),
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


def _heading(key: str, section: HoroscopeSection) -> str:
    label = SECTION_LABELS.get(key, key)
    raw = _text(section.time)
    if key == SECTION_WEEK:
        parts = [part for part in raw.split("-") if part]
        if len(parts) == 2 and all(len(p) == 8 and p.isdigit() for p in parts):
            return f"【{label}（{_fmt_yyyymmdd(parts[0])} ~ {_fmt_yyyymmdd(parts[1])}）】"
    if key == SECTION_MONTH and len(raw) == 6 and raw.isdigit():
        return f"【{label}（{raw[:4]}年{int(raw[4:])}月）】"
    return f"【{label}】"


def _append_lucky_items(lines: list[str], section: HoroscopeSection) -> None:
    items: list[str] = []
    if section.lucky_color:
        items.append(f"幸运色：{section.lucky_color}")
    if section.lucky_num:
        items.append(f"幸运数字：{section.lucky_num}")
    if section.lucky_direction:
        items.append(f"吉利方位：{section.lucky_direction}")
    if section.lucky_time:
        items.append(f"吉时：{section.lucky_time}")
    if section.grxz:
        items.append(f"贵人星座：{section.grxz}")
    for index in range(0, len(items), 3):
        lines.append(" ｜ ".join(items[index : index + 3]))


def format_section(section: HoroscopeSection, key: str) -> list[str]:
    """单段运势文案行列表（不含前后空行）。"""
    lines = [_heading(key, section)]
    stars = format_stars(section.summary_star)
    if stars:
        lines.append(f"综合指数：{stars}")
    notice = section.week_notice if key == SECTION_WEEK else section.day_notice
    notice = _text(notice) or _text(section.day_notice)
    if notice:
        lines.append(f"提醒：{notice}")
    general = _text(section.general_txt)
    if general:
        lines.append(f"综合解读：{general}")
    for star_attr, txt_attr, dim_label in _DIMENSIONS:
        dim_stars = format_stars(getattr(section, star_attr, None))
        if dim_stars:
            lines.append(f"{dim_label}指数：{dim_stars}")
        dim_text = _text(getattr(section, txt_attr, ""))
        if dim_text:
            lines.append(f"{dim_label}解读：{dim_text}")
    if key == SECTION_WEEK:
        health = _text(section.health_txt)
        if health:
            lines.append(f"健康运势：{health}")
    if key == SECTION_MONTH:
        advantage = _text(section.month_advantage)
        if advantage:
            lines.append(f"本月优势：{advantage}")
        weakness = _text(section.month_weakness)
        if weakness:
            lines.append(f"本月弱势：{weakness}")
    if key == SECTION_WEEK:
        pairs: list[str] = []
        if section.xrxz:
            pairs.append(f"小人星座：{section.xrxz}")
        if section.lucky_day:
            pairs.append(f"幸运日期：{section.lucky_day}")
        if pairs:
            lines.append(" ｜ ".join(pairs))
    if key == SECTION_MONTH:
        pairs = []
        if section.yfxz:
            pairs.append(f"缘分星座：{section.yfxz}")
        if section.xrxz:
            pairs.append(f"小人星座：{section.xrxz}")
        if pairs:
            lines.append(" ｜ ".join(pairs))
    _append_lucky_items(lines, section)
    return lines


def data_date_text(data: HoroscopeData) -> str:
    """数据日期（YYYY-MM-DD）：优先取今日段的 time（yyyyMMdd）。"""
    day = data.section(SECTION_DAY)
    if day is not None and len(day.time) == 8 and day.time.isdigit():
        return _fmt_yyyymmdd(day.time)
    for key in (SECTION_TOMORROW, SECTION_WEEK, SECTION_MONTH):
        section = data.section(key)
        if section is None:
            continue
        raw = _text(section.time)
        head = raw.split("-")[0]
        if len(head) == 8 and head.isdigit():
            return _fmt_yyyymmdd(head)
    return ""


def _data_time_text(data: HoroscopeData) -> str:
    day = data.section(SECTION_DAY)
    if day is not None and _text(day.time):
        raw = day.time
        if len(raw) == 8 and raw.isdigit():
            return _fmt_yyyymmdd(raw)
        return raw
    for key in (SECTION_TOMORROW, SECTION_WEEK, SECTION_MONTH):
        section = data.section(key)
        if section is None:
            continue
        raw = _text(section.time)
        head = raw.split("-")[0]
        if key == SECTION_MONTH and len(raw) == 6 and raw.isdigit():
            return f"{raw[:4]}-{raw[4:]}"
        if len(head) == 8 and head.isdigit():
            return _fmt_yyyymmdd(head)
    return ""


def footer_lines(data: HoroscopeData) -> list[str]:
    stamp = _data_time_text(data)
    if stamp:
        return [f"数据来源：{SOURCE_NAME} ｜ 数据时间：{stamp}", DISCLAIMER]
    return [f"数据来源：{SOURCE_NAME}", DISCLAIMER]


def build_text(
    star: str,
    date_str: str,
    data: HoroscopeData,
    sections: list[str] | tuple[str, ...],
) -> str:
    """按段落组合组装一条星座运势消息（仅含一个星座）。"""
    lines = [f"🌙 {star} · 运势（{date_str}）", ""]
    for key in sections:
        section = data.section(key)
        if section is None:
            continue
        lines.extend(format_section(section, key))
        lines.append("")
    lines.extend(footer_lines(data))
    return "\n".join(lines).strip()


def build_query_text(star: str, date_str: str, data: HoroscopeData) -> str:
    """主动查询文案：四段全给（今日 + 明日 + 本周 + 本月），不套用推送日期规则。"""
    return build_text(star, date_str, data, list(ALL_SECTIONS))
