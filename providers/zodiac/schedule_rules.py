"""生肖运势日期规则：推送段落组合与刷新点（每两小时一次）对齐。

- 日常：今日 + 明日
- 月初（每月 1 日）：今日 + 本月
- 接口无周运 / 年运，故没有「周日 / 周一」规则
- 主动查询：三段全给（ALL_SECTIONS）
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

SECTION_DAY = "day"
SECTION_TOMORROW = "tomorrow"
SECTION_MONTH = "month"
ALL_SECTIONS: tuple[str, ...] = (
    SECTION_DAY,
    SECTION_TOMORROW,
    SECTION_MONTH,
)
SECTION_LABELS: dict[str, str] = {
    SECTION_DAY: "今日运势",
    SECTION_TOMORROW: "明日运势",
    SECTION_MONTH: "本月运势",
}

# ShowAPI 生肖运势每两小时更新一次：0 / 2 / ... / 22 点共 12 个刷新点
REFRESH_HOURS: tuple[int, ...] = tuple(range(0, 24, 2))


def is_month_start(day: date) -> bool:
    """是否月初（按每月 1 日处理）。"""
    return day.day == 1


def sections_for_date(day: date) -> list[str]:
    """按推送日期返回段落组合（有序，今日始终在首位）。"""
    sections = [SECTION_DAY]
    if is_month_start(day):
        sections.append(SECTION_MONTH)
    else:
        sections.append(SECTION_TOMORROW)
    return sections


def _today_slots(now: datetime) -> list[datetime]:
    return [
        now.replace(hour=hour, minute=0, second=0, microsecond=0) for hour in REFRESH_HOURS
    ]


def current_refresh_slot(now: datetime) -> datetime:
    """当前数据所属刷新点：不晚于 now 的最近刷新点。

    刷新点含 0 点：任意时刻（含 00:00–00:59）都属于当天 00:00 刷新点，不再回退前一日。
    """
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
