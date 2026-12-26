"""星座运势日期规则：推送段落组合与刷新点（01:00 / 07:00 / 17:00）对齐。

- 日常：今日 + 明日
- 周日：今日 + 本周（对齐上游 week.time 的起始日：周日 → 下周日）
- 月初（每月 1 日）：今日 + 本月
- 周日且月初：今日 + 本周 + 本月
- 主动查询：四段全给（ALL_SECTIONS）
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

SECTION_DAY = "day"
SECTION_TOMORROW = "tomorrow"
SECTION_WEEK = "week"
SECTION_MONTH = "month"
ALL_SECTIONS: tuple[str, ...] = (
    SECTION_DAY,
    SECTION_TOMORROW,
    SECTION_WEEK,
    SECTION_MONTH,
)
SECTION_LABELS: dict[str, str] = {
    SECTION_DAY: "今日运势",
    SECTION_TOMORROW: "明日运势",
    SECTION_WEEK: "本周运势",
    SECTION_MONTH: "本月运势",
}

# ShowAPI 数据每天 01:00 / 07:00 / 17:00 各更新一次
REFRESH_HOURS: tuple[int, ...] = (1, 7, 17)


def is_week_start(day: date) -> bool:
    """是否周日（每周规则；与上游 week.time 的起始日一致）。"""
    return day.weekday() == 6


def is_month_start(day: date) -> bool:
    """是否月初（按每月 1 日处理）。"""
    return day.day == 1


def sections_for_date(day: date) -> list[str]:
    """按推送日期返回段落组合（有序，今日始终在首位）。"""
    sections = [SECTION_DAY]
    week = is_week_start(day)
    month = is_month_start(day)
    if week and month:
        sections.extend([SECTION_WEEK, SECTION_MONTH])
    elif week:
        sections.append(SECTION_WEEK)
    elif month:
        sections.append(SECTION_MONTH)
    else:
        sections.append(SECTION_TOMORROW)
    return sections


def _today_slots(now: datetime) -> list[datetime]:
    return [
        now.replace(hour=hour, minute=0, second=0, microsecond=0) for hour in REFRESH_HOURS
    ]


def current_refresh_slot(now: datetime) -> datetime:
    """当前数据所属刷新点：不晚于 now 的最近刷新点；零点至 01:00 归属前一日 17:00。"""
    passed = [slot for slot in _today_slots(now) if slot <= now]
    if passed:
        return passed[-1]
    prev = (now - timedelta(days=1)).date()
    return datetime(prev.year, prev.month, prev.day, REFRESH_HOURS[-1], 0, 0)


def next_refresh_at(now: datetime) -> datetime:
    """下一个刷新点（缓存过期时间对齐目标）。"""
    upcoming = [slot for slot in _today_slots(now) if slot > now]
    if upcoming:
        return upcoming[0]
    nxt = (now + timedelta(days=1)).date()
    return datetime(nxt.year, nxt.month, nxt.day, REFRESH_HOURS[0], 0, 0)


def slot_key(now: datetime) -> str:
    """刷新点标识（数据缓存按该值判断同一刷新周期复用）。"""
    return current_refresh_slot(now).strftime("%Y-%m-%dT%H:%M")


def next_refresh_iso(now: datetime) -> str:
    """下一个刷新点的 ISO 时间串（内容缓存过期时间）。"""
    return next_refresh_at(now).isoformat(timespec="seconds")
