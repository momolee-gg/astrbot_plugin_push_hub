"""中国法定节假日与调休上班日（油价调价预测的工作日口径）。

数据来源（均为国务院办公厅年度部分节假日安排通知）：
- 2025 年：《国务院办公厅关于2025年部分节假日安排的通知》（国办发明电〔2024〕12号，
  2024-11-12 发布）
  https://www.gov.cn/zhengce/content/202411/content_6986382.htm
  元旦 1月1日；春节 1月28日–2月4日（1月26日、2月8日上班）；清明 4月4日–6日；
  劳动节 5月1日–5日（4月27日上班）；端午 5月31日–6月2日；
  国庆节、中秋节 10月1日–8日（9月28日、10月11日上班）。
- 2026 年：《国务院办公厅关于2026年部分节假日安排的通知》（国办发明电〔2025〕7号，
  2025-11-04 发布）
  https://www.gov.cn/gongbao/2025/issue_12406/202511/content_7048922.html
  元旦 1月1日–3日（1月4日上班）；春节 2月15日–23日（2月14日、2月28日上班）；
  清明 4月4日–6日；劳动节 5月1日–5日（5月9日上班）；端午 6月19日–21日；
  中秋 9月25日–27日；国庆节 10月1日–7日（9月20日、10月10日上班）。

维护说明：国务院办公厅通常在每年 10–11 月发布次年节假日安排通知，须按新通知更新
下方 _HOLIDAYS（放假日期）与 _ADJUSTED_WORKDAYS（调休上班日），并补充对应年份的
测试用例。尚未内置的年份回退为周一至周五（见 is_workday）。
"""

from __future__ import annotations

from datetime import date, timedelta


def _span(start: date, end: date) -> tuple[date, ...]:
    """展开 [start, end] 闭区间内的全部日期。"""
    days: list[date] = []
    cur = start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return tuple(days)


# 法定节假日放假日期（含调休连休形成的休息日）
_HOLIDAYS: dict[int, frozenset[date]] = {
    2025: frozenset(
        (date(2025, 1, 1),)
        + _span(date(2025, 1, 28), date(2025, 2, 4))
        + _span(date(2025, 4, 4), date(2025, 4, 6))
        + _span(date(2025, 5, 1), date(2025, 5, 5))
        + _span(date(2025, 5, 31), date(2025, 6, 2))
        + _span(date(2025, 10, 1), date(2025, 10, 8))
    ),
    2026: frozenset(
        _span(date(2026, 1, 1), date(2026, 1, 3))
        + _span(date(2026, 2, 15), date(2026, 2, 23))
        + _span(date(2026, 4, 4), date(2026, 4, 6))
        + _span(date(2026, 5, 1), date(2026, 5, 5))
        + _span(date(2026, 6, 19), date(2026, 6, 21))
        + _span(date(2026, 9, 25), date(2026, 9, 27))
        + _span(date(2026, 10, 1), date(2026, 10, 7))
    ),
}

# 调休上班日：落在周末但按通知需上班，计入工作日
_ADJUSTED_WORKDAYS: dict[int, frozenset[date]] = {
    2025: frozenset(
        {
            date(2025, 1, 26),  # 春节调休（周日）
            date(2025, 2, 8),  # 春节调休（周六）
            date(2025, 4, 27),  # 劳动节调休（周日）
            date(2025, 9, 28),  # 国庆节、中秋节调休（周日）
            date(2025, 10, 11),  # 国庆节、中秋节调休（周六）
        }
    ),
    2026: frozenset(
        {
            date(2026, 1, 4),  # 元旦调休（周日）
            date(2026, 2, 14),  # 春节调休（周六）
            date(2026, 2, 28),  # 春节调休（周六）
            date(2026, 5, 9),  # 劳动节调休（周六）
            date(2026, 10, 10),  # 国庆节调休（周六）
            date(2026, 9, 20),  # 国庆节调休（周日）
        }
    ),
}

# 已内置节假日数据的年份；其余年份按周一至周五近似回退
SUPPORTED_YEARS = frozenset(_HOLIDAYS)


def is_workday(day: date) -> bool:
    """是否工作日：调休上班日算工作日，法定节假日不算，其余按周一至周五。

    年份不在内置数据（SUPPORTED_YEARS）中时回退 `day.weekday() < 5`。
    """
    if day.year not in _HOLIDAYS:
        return day.weekday() < 5
    if day in _ADJUSTED_WORKDAYS.get(day.year, ()):
        return True
    if day in _HOLIDAYS[day.year]:
        return False
    return day.weekday() < 5


def add_workdays(day: date, count: int) -> date:
    """从 day 起向后数 count 个工作日（不含 day 本身）；count <= 0 返回 day。"""
    cur = day
    remaining = count
    while remaining > 0:
        cur += timedelta(days=1)
        if is_workday(cur):
            remaining -= 1
    return cur


def sub_workdays(day: date, count: int) -> date:
    """从 day 起向前数 count 个工作日（不含 day 本身）；count <= 0 返回 day。"""
    cur = day
    remaining = count
    while remaining > 0:
        cur -= timedelta(days=1)
        if is_workday(cur):
            remaining -= 1
    return cur


def workdays_between(start: date, end: date) -> int:
    """(start, end] 区间内的工作日数；end <= start 返回 0。"""
    if end <= start:
        return 0
    total = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if is_workday(cur):
            total += 1
        cur += timedelta(days=1)
    return total


def workdays_inclusive(start: date, end: date) -> int:
    """[start, end] 区间内的工作日数；end < start 返回 0。"""
    if end < start:
        return 0
    total = 0
    cur = start
    while cur <= end:
        if is_workday(cur):
            total += 1
        cur += timedelta(days=1)
    return total
