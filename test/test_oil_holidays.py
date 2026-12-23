import unittest
from datetime import date, timedelta

from astrbot_plugin_push_hub.providers.oil_price import holidays


class OilHolidayCalendarTest(unittest.TestCase):
    def test_2025_spring_festival_and_adjusted_weekends(self):
        # 春节：1月28日（除夕）至2月4日放假，1月26日（周日）、2月8日（周六）上班
        for day in range(28, 32):
            self.assertFalse(holidays.is_workday(date(2025, 1, day)), day)
        for day in range(1, 5):
            self.assertFalse(holidays.is_workday(date(2025, 2, day)), day)
        self.assertTrue(holidays.is_workday(date(2025, 1, 26)))
        self.assertTrue(holidays.is_workday(date(2025, 2, 8)))
        self.assertTrue(holidays.is_workday(date(2025, 2, 5)))
        self.assertFalse(holidays.is_workday(date(2025, 2, 9)))  # 普通周日

    def test_2025_other_holidays_and_adjusted_weekends(self):
        # 元旦 1月1日；清明 4月4日–6日；劳动节 5月1日–5日（4月27日上班）；端午 5月31日–6月2日
        self.assertFalse(holidays.is_workday(date(2025, 1, 1)))
        for day in (4, 5, 6):
            self.assertFalse(holidays.is_workday(date(2025, 4, day)))
        for day in (1, 2, 3, 4, 5):
            self.assertFalse(holidays.is_workday(date(2025, 5, day)))
        self.assertTrue(holidays.is_workday(date(2025, 4, 27)))
        self.assertFalse(holidays.is_workday(date(2025, 5, 31)))
        self.assertFalse(holidays.is_workday(date(2025, 6, 2)))
        self.assertTrue(holidays.is_workday(date(2025, 6, 3)))

    def test_2025_national_day_and_adjusted_weekends(self):
        # 国庆节、中秋节：10月1日至8日放假，9月28日（周日）、10月11日（周六）上班
        cur = date(2025, 10, 1)
        while cur <= date(2025, 10, 8):
            self.assertFalse(holidays.is_workday(cur), cur)
            cur += timedelta(days=1)
        self.assertTrue(holidays.is_workday(date(2025, 9, 28)))
        self.assertTrue(holidays.is_workday(date(2025, 10, 11)))
        self.assertTrue(holidays.is_workday(date(2025, 9, 30)))
        self.assertTrue(holidays.is_workday(date(2025, 10, 9)))

    def test_2026_holidays_and_adjusted_weekends(self):
        # 元旦 1月1日至3日，1月4日（周日）上班
        for day in (1, 2, 3):
            self.assertFalse(holidays.is_workday(date(2026, 1, day)))
        self.assertTrue(holidays.is_workday(date(2026, 1, 4)))
        # 春节 2月15日至23日，2月14日（周六）、2月28日（周六）上班
        cur = date(2026, 2, 15)
        while cur <= date(2026, 2, 23):
            self.assertFalse(holidays.is_workday(cur), cur)
            cur += timedelta(days=1)
        self.assertTrue(holidays.is_workday(date(2026, 2, 14)))
        self.assertTrue(holidays.is_workday(date(2026, 2, 28)))
        self.assertTrue(holidays.is_workday(date(2026, 2, 24)))
        # 清明 4月4日至6日；劳动节 5月1日至5日，5月9日（周六）上班
        for day in (4, 5, 6):
            self.assertFalse(holidays.is_workday(date(2026, 4, day)))
        for day in (1, 2, 3, 4, 5):
            self.assertFalse(holidays.is_workday(date(2026, 5, day)))
        self.assertTrue(holidays.is_workday(date(2026, 5, 9)))
        # 端午 6月19日至21日；中秋 9月25日至27日
        for day in (19, 20, 21):
            self.assertFalse(holidays.is_workday(date(2026, 6, day)))
        for day in (25, 26, 27):
            self.assertFalse(holidays.is_workday(date(2026, 9, day)))
        # 国庆 10月1日至7日，9月20日（周日）、10月10日（周六）上班
        for day in range(1, 8):
            self.assertFalse(holidays.is_workday(date(2026, 10, day)), day)
        self.assertTrue(holidays.is_workday(date(2026, 9, 20)))
        self.assertTrue(holidays.is_workday(date(2026, 10, 10)))
        self.assertTrue(holidays.is_workday(date(2026, 10, 8)))
        # 普通工作日 / 周末
        self.assertTrue(holidays.is_workday(date(2026, 11, 27)))  # 周五
        self.assertFalse(holidays.is_workday(date(2026, 11, 28)))  # 周六

    def test_add_and_sub_workdays_skip_spring_festival(self):
        # 2025-01-27 周一 → 下一工作日跨春节假期为 2025-02-05（旧周一至周五口径为 01-28）
        self.assertEqual(holidays.add_workdays(date(2025, 1, 27), 1), date(2025, 2, 5))
        self.assertEqual(holidays.sub_workdays(date(2025, 2, 5), 1), date(2025, 1, 27))
        self.assertEqual(holidays.add_workdays(date(2025, 1, 27), 0), date(2025, 1, 27))
        # 调休上班日 2025-02-08（周六）计入工作日
        self.assertEqual(holidays.add_workdays(date(2025, 2, 5), 3), date(2025, 2, 8))
        self.assertEqual(holidays.sub_workdays(date(2025, 2, 10), 1), date(2025, 2, 8))

    def test_add_and_sub_workdays_skip_national_day(self):
        self.assertEqual(holidays.add_workdays(date(2025, 9, 30), 1), date(2025, 10, 9))
        self.assertEqual(holidays.sub_workdays(date(2025, 10, 9), 1), date(2025, 9, 30))
        # 2025-10-09 起数 2 个工作日：10-10（周五）、10-11（周六调休上班）
        self.assertEqual(holidays.add_workdays(date(2025, 10, 9), 2), date(2025, 10, 11))
        # 2026 国庆 10月1日–7日：09-30 之后首个工作日为 10-08（周四）
        self.assertEqual(holidays.add_workdays(date(2026, 9, 30), 1), date(2026, 10, 8))
        self.assertEqual(holidays.sub_workdays(date(2026, 10, 8), 1), date(2026, 9, 30))

    def test_workdays_between_and_inclusive_use_adjusted_calendar(self):
        self.assertEqual(holidays.workdays_between(date(2025, 1, 27), date(2025, 2, 5)), 1)
        self.assertEqual(
            holidays.workdays_inclusive(date(2025, 1, 28), date(2025, 2, 8)), 4
        )
        self.assertEqual(holidays.workdays_between(date(2025, 9, 30), date(2025, 10, 9)), 1)
        self.assertEqual(
            holidays.workdays_inclusive(date(2025, 10, 1), date(2025, 10, 11)), 3
        )
        self.assertEqual(
            holidays.workdays_inclusive(date(2026, 10, 1), date(2026, 10, 10)), 3
        )
        # 调休周日（2026-09-20）计入：09-18（周五）→ 09-21（周一）之间有 09-20、09-21
        self.assertEqual(holidays.workdays_between(date(2026, 9, 18), date(2026, 9, 21)), 2)
        # 反向 / 空区间
        self.assertEqual(holidays.workdays_between(date(2025, 2, 5), date(2025, 1, 27)), 0)
        self.assertEqual(
            holidays.workdays_inclusive(date(2025, 2, 5), date(2025, 1, 27)), 0
        )
        self.assertEqual(holidays.workdays_inclusive(date(2026, 1, 1), date(2026, 1, 1)), 0)
        self.assertEqual(holidays.workdays_between(date(2026, 1, 1), date(2026, 1, 1)), 0)

    def test_unknown_year_falls_back_to_weekdays(self):
        self.assertEqual(holidays.SUPPORTED_YEARS, frozenset({2025, 2026}))
        # 2030 年未内置：1 月 1 日（周二）算工作日，周末不算
        self.assertTrue(holidays.is_workday(date(2030, 1, 1)))
        self.assertFalse(holidays.is_workday(date(2030, 1, 5)))
        self.assertEqual(holidays.add_workdays(date(2030, 1, 4), 1), date(2030, 1, 7))
        self.assertEqual(holidays.sub_workdays(date(2030, 1, 7), 1), date(2030, 1, 4))
        self.assertEqual(holidays.workdays_between(date(2030, 1, 4), date(2030, 1, 7)), 1)
        self.assertEqual(holidays.workdays_inclusive(date(2030, 1, 1), date(2030, 1, 7)), 5)


if __name__ == "__main__":
    unittest.main()
