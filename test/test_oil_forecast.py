import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from astrbot_plugin_push_hub.hub.provider import BuildContext, ProviderError
from astrbot_plugin_push_hub.hub.state import FetchShareCache
from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider, forecast, sources
from astrbot_plugin_push_hub.providers.oil_price.content import build_window_query_text
from astrbot_plugin_push_hub.providers.oil_price.forecast import (
    Prediction,
    compute_prediction,
    load_previous_residual,
    normalize_inst_sources,
    run_forecast,
    save_institution_state,
    update_price_history,
)
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    FuelQuote,
    InstitutionQuote,
    JlcQuote,
    LocalArticle,
    LongzhongQuote,
    OfficialAdjustment,
    ProvincePrices,
    Sci99Quote,
)

WINDOW = date(2026, 12, 24)
PREV_EFF = date(2026, 11, 27)
PUB = datetime(2026, 12, 18, 9, 12)


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value


def _local(inst=None, window=WINDOW, workday_n=9, published=PUB):
    if inst is None:
        inst = [
            InstitutionQuote("金联创", -6.59, -330, "down", True),
            InstitutionQuote("卓创资讯", -6.88, -300, "down", True),
            InstitutionQuote("隆众资讯", -6.82, -320, "down", True),
        ]
    return LocalArticle(
        published_at=published,
        window_date=window,
        workday_n=workday_n,
        institutions=list(inst),
    )


def _sci99(
    rate=-6.88,
    per_ton=-300,
    direction="down",
    workday_n=9,
    window=WINDOW,
    updated_at="2026-12-18",
):
    return Sci99Quote(
        name="卓创资讯",
        rate=rate,
        per_ton=per_ton,
        direction=direction,
        workday_n=workday_n,
        window_date=window,
        updated_at=updated_at,
    )


def _jlc(
    rate=-6.59,
    per_ton=-330,
    direction="down",
    workday_n=9,
    window=WINDOW,
    quote_date=date(2026, 12, 18),
):
    return JlcQuote(
        name="金联创",
        rate=rate,
        per_ton=per_ton,
        direction=direction,
        workday_n=workday_n,
        window_date=window,
        quote_date=quote_date,
    )


def _workdays(start, end):
    days = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _sub_workdays(day, count):
    cur = day
    remaining = count
    while remaining > 0:
        cur -= timedelta(days=1)
        if cur.weekday() < 5:
            remaining -= 1
    return cur


def _series(prev_eff, prev_price, cur_price, window=WINDOW, latest=None):
    cutoff = _sub_workdays(window, 3)
    prev_days = _workdays(prev_eff - timedelta(days=20), prev_eff - timedelta(days=1))[-10:]
    cur_days = _workdays(prev_eff, cutoff)
    pairs = [(day, prev_price) for day in prev_days]
    pairs += [(day, cur_price) for day in cur_days]
    if latest is not None:
        pairs = [item for item in pairs if item[0] <= latest]
    return pairs


def _self_series_up_range():
    return (
        _series(PREV_EFF, 70.0, 72.0),
        _series(PREV_EFF, 70.0, 71.5),
        _series(PREV_EFF, 500.0, 510.0),
    )


class OilForecastInstitutionTest(unittest.TestCase):
    def test_outside_window_is_countdown_without_numbers(self):
        pred = compute_prediction(
            today=date(2026, 12, 20),
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
        )
        self.assertEqual(pred.tier, "countdown")
        self.assertEqual(pred.source, "inst")
        self.assertFalse(pred.in_window)
        self.assertEqual(pred.days_to_window, 4)
        self.assertIsNone(pred.direction)
        self.assertIsNone(pred.per_ton)
        self.assertIsNone(pred.per_ton_min)
        self.assertEqual(pred.per_liter, {})
        self.assertEqual(len(pred.sources), 3)

    def test_window_boundaries_d_minus_3_and_d_inclusive(self):
        for today, days in ((date(2026, 12, 21), 3), (date(2026, 12, 24), 0)):
            pred = compute_prediction(
                today=today,
                local_article=_local(),
                sci99=_sci99(),
                jlc=_jlc(),
            )
            self.assertTrue(pred.in_window, today)
            self.assertEqual(pred.days_to_window, days)
            self.assertEqual(pred.tier, "range")
            self.assertEqual(pred.per_ton, -315.0)
            self.assertEqual(pred.direction, "down")
        outside = compute_prediction(
            today=date(2026, 12, 25),
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
        )
        self.assertFalse(outside.in_window)
        self.assertEqual(outside.days_to_window, -1)
        self.assertEqual(outside.tier, "countdown")
        self.assertIsNone(outside.per_ton)

    def test_inside_window_always_reports_amplitude(self):
        # 窗口期内任意工作日都输出区间与每升幅度（不再有第 9 个工作日门槛）
        for today, workday_n in (
            (date(2026, 12, 22), 8),
            (date(2026, 12, 23), 9),
            (date(2026, 12, 24), 10),
        ):
            pred = compute_prediction(
                today=today,
                local_article=_local(workday_n=workday_n),
                sci99=_sci99(),
                jlc=_jlc(),
            )
            self.assertEqual(pred.tier, "range")
            self.assertEqual(pred.direction, "down")
            self.assertEqual(pred.per_ton, -315.0)
            self.assertEqual(pred.per_ton_min, -330.0)
            self.assertEqual(pred.per_ton_max, -300.0)
            self.assertEqual(pred.per_liter["92"], -0.25)
            self.assertEqual(pred.per_liter["95"], -0.26)
            self.assertEqual(pred.per_liter["0"], -0.27)

    def test_workday_progress_uses_freshest_source(self):
        # 本地宝聚合文章滞后（12-21 第 7 工作日），官网当天已更新到第 9 工作日：
        # 应按最新来源取 9，恢复区间与每升幅度输出。
        pred = compute_prediction(
            today=date(2026, 12, 23),
            local_article=_local(workday_n=7, published=datetime(2026, 12, 21, 15, 35)),
            sci99=_sci99(workday_n=9, updated_at="2026-12-23"),
            jlc=_jlc(workday_n=9, quote_date=date(2026, 12, 23)),
        )
        self.assertEqual(pred.workday_n, 9)
        self.assertEqual(pred.tier, "range")
        self.assertIsNotNone(pred.per_ton)
        self.assertIsNotNone(pred.per_ton_min)
        self.assertIsNotNone(pred.per_ton_max)
        self.assertTrue(pred.per_liter)
        self.assertFalse(any("只报方向" in note for note in pred.notes))

    def test_workday_progress_freshest_source_with_early_workday(self):
        # 官网当天最新来源为第 8 工作日：进度值取最新来源，但窗口期内仍输出幅度
        pred = compute_prediction(
            today=date(2026, 12, 23),
            local_article=_local(workday_n=7, published=datetime(2026, 12, 21, 15, 35)),
            sci99=_sci99(workday_n=8, updated_at="2026-12-23"),
            jlc=_jlc(workday_n=8, quote_date=date(2026, 12, 23)),
        )
        self.assertEqual(pred.workday_n, 8)
        self.assertEqual(pred.tier, "range")
        self.assertIsNotNone(pred.per_ton)
        self.assertFalse(any("第 9 个工作日" in note for note in pred.notes))

    def test_workday_progress_bad_dates_fall_back_to_original_priority(self):
        # 官网更新时间无法解析、本地宝日期可用时，本地宝仍是有效候选
        pred = compute_prediction(
            today=date(2026, 12, 23),
            local_article=_local(workday_n=9, published=datetime(2026, 12, 23, 9, 0)),
            sci99=_sci99(workday_n=8, updated_at="invalid"),
            jlc=_jlc(workday_n=8, quote_date=None),
        )
        self.assertEqual(pred.workday_n, 9)
        self.assertEqual(pred.tier, "range")

    def test_longzhong_site_quote_overrides_local_and_counts_as_verified(self):
        longzhong = LongzhongQuote(
            "隆众资讯", -5.12, -240.0, "down", 9, WINDOW, date(2026, 12, 22)
        )
        pred = compute_prediction(
            today=date(2026, 12, 23),
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
            longzhong=longzhong,
        )
        by_name = {item["name"]: item for item in pred.sources}
        self.assertEqual(by_name["隆众资讯"]["per_ton"], -240.0)
        self.assertTrue(by_name["隆众资讯"]["verified"])
        self.assertTrue(any("隆众资讯 本地宝与官网不一致" in note for note in pred.notes))

    def test_divergence_still_reports_median_range(self):
        local = _local(
            inst=[
                InstitutionQuote("金联创", -2.0, -440, "down", True),
                InstitutionQuote("卓创资讯", -5.0, -200, "down", True),
                InstitutionQuote("隆众资讯", 2.0, 100, "up", True),
            ]
        )
        pred = compute_prediction(
            today=date(2026, 12, 22),
            local_article=local,
            sci99=_sci99(rate=-5.0, per_ton=-200),
            jlc=_jlc(rate=-2.0, per_ton=-440),
        )
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, -320.0)
        self.assertEqual(pred.per_ton_min, -440.0)
        self.assertEqual(pred.per_ton_max, -200.0)
        self.assertTrue(pred.per_liter)

    def test_stranded_median_below_50_reports_flat_direction(self):
        local = _local(
            inst=[
                InstitutionQuote("金联创", 0.2, 30, "up", True),
                InstitutionQuote("卓创资讯", 0.1, 20, "up", True),
                InstitutionQuote("隆众资讯", 0.1, 25, "up", True),
            ]
        )
        pred = compute_prediction(
            today=date(2026, 12, 22),
            local_article=local,
            sci99=_sci99(rate=0.1, per_ton=20, direction="up"),
            jlc=_jlc(rate=0.2, per_ton=30, direction="up"),
        )
        self.assertEqual(pred.tier, "direction")
        self.assertEqual(pred.direction, "flat")
        self.assertIsNone(pred.per_ton)
        self.assertEqual(pred.per_liter, {})

    def test_cross_check_mismatch_prefers_official_site_value(self):
        pred = compute_prediction(
            today=date(2026, 12, 22),
            local_article=_local(),
            sci99=_sci99(rate=-5.0, per_ton=-200),
            jlc=_jlc(),
        )
        by_name = {item["name"]: item for item in pred.sources}
        self.assertTrue(by_name["卓创资讯"]["verified"])
        self.assertEqual(by_name["卓创资讯"]["rate"], -5.0)
        self.assertEqual(by_name["卓创资讯"]["per_ton"], -200)
        self.assertTrue(by_name["金联创"]["verified"])
        self.assertFalse(by_name["隆众资讯"]["verified"])
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.per_ton, -265.0)
        self.assertEqual(pred.direction, "down")
        self.assertTrue(any("采用官网值" in note for note in pred.notes))
        self.assertTrue(
            any(
                "卓创资讯" in note and "本地宝 -6.88%" in note and "官网 -5.0%" in note
                for note in pred.notes
            )
        )

    def test_online_mismatch_uses_site_values_from_both_institutions(self):
        local = _local(
            inst=[
                InstitutionQuote("金联创", -6.59, -310, "down", True),
                InstitutionQuote("卓创资讯", -6.88, -330, "down", True),
                InstitutionQuote("隆众资讯", -6.82, None, "down", True),
            ]
        )
        pred = compute_prediction(
            today=date(2026, 12, 21),
            local_article=local,
            sci99=_sci99(rate=-6.21, per_ton=-300, direction="down"),
            jlc=_jlc(rate=-6.1, per_ton=-295, direction="down"),
        )
        by_name = {item["name"]: item for item in pred.sources}
        self.assertTrue(by_name["金联创"]["verified"])
        self.assertEqual(by_name["金联创"]["rate"], -6.1)
        self.assertEqual(by_name["金联创"]["per_ton"], -295)
        self.assertTrue(by_name["卓创资讯"]["verified"])
        self.assertEqual(by_name["卓创资讯"]["rate"], -6.21)
        self.assertEqual(by_name["卓创资讯"]["per_ton"], -300)
        self.assertFalse(by_name["隆众资讯"]["verified"])
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.per_ton, -297.5)
        self.assertEqual(pred.direction, "down")
        self.assertEqual(sum(1 for note in pred.notes if "采用官网值" in note), 2)

    def test_unverified_only_institution_still_predicts_in_window(self):
        local = _local(inst=[InstitutionQuote("隆众资讯", -6.82, -320, "down", True)])
        pred = compute_prediction(today=date(2026, 12, 22), local_article=local)
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, -320.0)
        self.assertEqual(pred.sources[0]["name"], "隆众资讯")
        self.assertFalse(pred.sources[0]["verified"])
        self.assertTrue(any("未校验来源" in note for note in pred.notes))

    def test_local_only_marks_longzhong_unverified(self):
        pred = compute_prediction(today=date(2026, 12, 22), local_article=_local())
        by_name = {item["name"]: item["verified"] for item in pred.sources}
        self.assertEqual(
            by_name,
            {"金联创": True, "卓创资讯": True, "隆众资讯": False},
        )
        self.assertEqual(pred.per_ton, -315.0)

    def test_website_only_sources_without_local_article(self):
        pred = compute_prediction(today=date(2026, 12, 22), sci99=_sci99(), jlc=_jlc())
        self.assertEqual([item["name"] for item in pred.sources], ["卓创资讯", "金联创"])
        self.assertTrue(all(item["verified"] for item in pred.sources))
        self.assertEqual(pred.per_ton, -315.0)

    def test_repost_guard_discards_institutions_after_window_noon(self):
        brent, wti, sc = _self_series_up_range()
        local = _local(published=datetime(2026, 12, 24, 9, 0))
        guarded = compute_prediction(
            today=date(2026, 12, 24),
            now=datetime(2026, 12, 24, 13, 0),
            official_records=[OfficialAdjustment(PREV_EFF)],
            local_article=local,
            sci99=_sci99(),
            jlc=_jlc(),
            brent=brent,
            wti=wti,
            sc=sc,
        )
        self.assertEqual(guarded.source, "self")
        self.assertEqual(guarded.tier, "range")
        self.assertEqual(guarded.per_ton, 91.9)
        self.assertTrue(any("复述守卫" in note for note in guarded.notes))
        before_noon = compute_prediction(
            today=date(2026, 12, 24),
            now=datetime(2026, 12, 24, 11, 0),
            official_records=[OfficialAdjustment(PREV_EFF)],
            local_article=local,
            sci99=_sci99(),
            jlc=_jlc(),
        )
        self.assertEqual(before_noon.source, "inst")
        self.assertEqual(before_noon.tier, "range")

    def test_official_landed_has_priority(self):
        pred = compute_prediction(
            today=date(2026, 12, 24),
            official_records=[
                OfficialAdjustment(date(2026, 12, 25), -440, -425),
                OfficialAdjustment(PREV_EFF, 100, 90),
            ],
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
        )
        self.assertEqual(pred.tier, "official")
        self.assertEqual(pred.source, "official")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, 440.0)
        self.assertEqual(pred.per_liter["92"], 0.35)
        self.assertEqual(pred.per_liter["0"], 0.37)
        self.assertTrue(pred.in_window)
        self.assertEqual(pred.days_to_window, 0)
        self.assertEqual(pred.window_date, date(2026, 12, 24))


class OilForecastOfficialTierTest(unittest.TestCase):
    """官方口径：今天或明天生效都算官方档，两天都有记录时今天优先。"""

    def test_today_effective_counts_as_official_tier(self):
        pred = compute_prediction(
            today=date(2026, 12, 24),
            official_records=[OfficialAdjustment(date(2026, 12, 24), -440, -425)],
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
        )
        self.assertEqual(pred.tier, "official")
        self.assertEqual(pred.source, "official")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, 440.0)
        self.assertEqual(pred.per_liter["92"], 0.35)
        self.assertEqual(pred.per_liter["0"], 0.37)
        self.assertEqual(pred.window_date, date(2026, 12, 23))
        self.assertTrue(any("官方调价已生效" in note for note in pred.notes))
        # 文案可见：窗口文案按官方档输出「每吨下调 440 元（12月24日生效）」
        text = build_window_query_text(pred, today=date(2026, 12, 24))
        self.assertIn("官方公告：每吨下调 440 元（12月24日生效）", text)

    def test_today_priority_over_tomorrow(self):
        pred = compute_prediction(
            today=date(2026, 12, 24),
            official_records=[
                OfficialAdjustment(date(2026, 12, 25), 100, 95),
                OfficialAdjustment(date(2026, 12, 24), -200, -190),
            ],
            local_article=_local(),
        )
        self.assertEqual(pred.tier, "official")
        self.assertEqual(pred.source, "official")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, 200.0)
        self.assertEqual(pred.window_date, date(2026, 12, 23))
        self.assertTrue(any("官方调价已生效" in note for note in pred.notes))

    def test_tomorrow_effective_still_official(self):
        pred = compute_prediction(
            today=date(2026, 12, 24),
            official_records=[OfficialAdjustment(date(2026, 12, 25), 180, 170)],
            local_article=_local(),
        )
        self.assertEqual(pred.tier, "official")
        self.assertEqual(pred.source, "official")
        self.assertEqual(pred.direction, "up")
        self.assertEqual(pred.per_ton, 180.0)
        self.assertEqual(pred.window_date, date(2026, 12, 24))
        self.assertEqual(pred.days_to_window, 0)
        self.assertTrue(pred.in_window)
        self.assertTrue(any("官方调价已落地" in note for note in pred.notes))

    def test_no_today_or_tomorrow_record_falls_back(self):
        # gas_per_ton 为空不算命中；今明均无有效记录时回退机构预测档
        pred = compute_prediction(
            today=date(2026, 12, 24),
            official_records=[
                OfficialAdjustment(date(2026, 12, 25), None, None),
                OfficialAdjustment(PREV_EFF, 100, 90),
            ],
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
        )
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -315.0)


class OilForecastHolidayCalendarTest(unittest.TestCase):
    """工作日口径接入法定节假日 / 调休：

    窗口日与「第 N 个工作日」按节假日后的日历计算，与旧周一至周五口径不同。
    """

    def test_approx_cycle_across_spring_festival_2025(self):
        # 官方生效 2025-01-20（周一），today=2025-02-06（周四）
        # 旧周一至周五口径：窗口 2025-02-16、第 14 个工作日
        # 节假日后口径：窗口 2025-02-07、第 9 个工作日
        pred = compute_prediction(
            today=date(2025, 2, 6),
            official_records=[OfficialAdjustment(date(2025, 1, 20))],
        )
        self.assertEqual(pred.window_date, date(2025, 2, 7))
        self.assertEqual(pred.workday_n, 9)
        self.assertNotEqual(pred.window_date, date(2025, 2, 16))
        self.assertNotEqual(pred.workday_n, 14)

    def test_approx_cycle_across_national_day_2025(self):
        # 官方生效 2025-09-22（周一），today=2025-10-09（周四）
        # 旧口径：窗口 2025-10-19、第 14 个工作日；节假日后口径：窗口 2025-10-10、第 9 个工作日
        pred = compute_prediction(
            today=date(2025, 10, 9),
            official_records=[OfficialAdjustment(date(2025, 9, 22))],
        )
        self.assertEqual(pred.window_date, date(2025, 10, 10))
        self.assertEqual(pred.workday_n, 9)
        self.assertNotEqual(pred.window_date, date(2025, 10, 19))
        self.assertNotEqual(pred.workday_n, 14)

    def test_approx_cycle_unknown_year_falls_back_to_weekdays(self):
        # 2030 年未内置节假日数据：按周一至周五回退
        # 2030-01-04（周五）+ 10 个工作日 → 2030-01-18（周五）
        pred = compute_prediction(
            today=date(2030, 1, 10),
            official_records=[OfficialAdjustment(date(2030, 1, 4))],
        )
        self.assertEqual(pred.window_date, date(2030, 1, 17))
        self.assertEqual(pred.workday_n, 5)

    def test_forecast_workday_helpers_follow_holiday_calendar(self):
        self.assertEqual(forecast._add_workdays(date(2025, 1, 27), 1), date(2025, 2, 5))
        self.assertEqual(forecast._sub_workdays(date(2025, 2, 5), 1), date(2025, 1, 27))
        self.assertEqual(forecast._workdays_between(date(2025, 1, 27), date(2025, 2, 5)), 1)
        self.assertEqual(
            forecast._workdays_inclusive(date(2025, 1, 28), date(2025, 2, 8)), 4
        )
        # 未知年份回退周一至周五
        self.assertEqual(forecast._add_workdays(date(2030, 1, 4), 1), date(2030, 1, 7))


class OilForecastSelfCalcTest(unittest.TestCase):
    def _run_self(self, brent, wti, sc, today=date(2026, 12, 23)):
        return compute_prediction(
            today=today,
            official_records=[OfficialAdjustment(PREV_EFF)],
            showapi_window_date=WINDOW,
            brent=brent,
            wti=wti,
            sc=sc,
        )

    def test_self_range_when_three_sources_same_direction_and_narrow(self):
        brent, wti, sc = _self_series_up_range()
        pred = self._run_self(brent, wti, sc)
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.source, "self")
        self.assertEqual(pred.direction, "up")
        self.assertEqual(pred.per_ton, 91.9)
        self.assertEqual(pred.per_ton_min, -10.6)
        self.assertEqual(pred.per_ton_max, 219.8)
        self.assertEqual(pred.per_liter["92"], 0.07)
        self.assertTrue(pred.in_window)
        self.assertEqual(pred.days_to_window, 1)

    def test_self_amplitude_without_workday_gate(self):
        brent, wti, sc = _self_series_up_range()
        for day in (date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24)):
            detailed = self._run_self(brent, wti, sc, today=day)
            self.assertEqual(detailed.tier, "range")
            self.assertEqual(detailed.direction, "up")
            self.assertEqual(detailed.per_ton, 91.9)
            self.assertEqual(detailed.per_liter["92"], 0.07)

    def test_self_direction_when_width_200_to_250_or_two_to_one(self):
        brent = _series(PREV_EFF, 70.0, 71.0)
        wti = _series(PREV_EFF, 70.0, 71.0)
        sc = _series(PREV_EFF, 500.0, 530.0)
        wide = self._run_self(brent, wti, sc)
        self.assertEqual(wide.tier, "direction")
        self.assertEqual(wide.direction, "up")
        self.assertIsNone(wide.per_ton)
        self.assertEqual(wide.per_liter, {})

        brent2 = _series(PREV_EFF, 70.0, 70.0 + 100.0 / 59.9)
        wti2 = _series(PREV_EFF, 70.0, 70.0 + 120.0 / 59.6)
        sc2 = _series(PREV_EFF, 500.0, 500.0 - 60.0 / 9.19)
        majority = self._run_self(brent2, wti2, sc2)
        self.assertEqual(majority.tier, "direction")
        self.assertEqual(majority.direction, "up")
        self.assertIsNone(majority.per_ton)

    def test_self_degrades_without_countdown(self):
        brent, wti, sc = _self_series_up_range()
        # 窗宽 > 250 → 只报方向
        wide_sc = _series(PREV_EFF, 500.0, 550.0)
        too_wide = self._run_self(brent, wti, wide_sc)
        self.assertEqual(too_wide.tier, "direction")
        self.assertEqual(too_wide.direction, "up")
        self.assertIsNone(too_wide.per_ton)
        self.assertTrue(any("只报方向" in note for note in too_wide.notes))
        # |中位| < 50 → 搁浅方向
        small = self._run_self(
            _series(PREV_EFF, 70.0, 70.1),
            _series(PREV_EFF, 70.0, 70.1),
            _series(PREV_EFF, 500.0, 499.9),
        )
        self.assertEqual(small.tier, "direction")
        self.assertEqual(small.direction, "flat")
        self.assertTrue(any("搁浅边界" in note for note in small.notes))
        # 任一源最新交易日落后窗口日 > 3 个工作日 → 剔除该源继续
        stale = self._run_self(
            brent,
            _series(PREV_EFF, 70.0, 71.5, latest=date(2026, 12, 14)),
            sc,
        )
        self.assertIn(stale.tier, ("range", "direction"))
        self.assertEqual(stale.direction, "up")
        self.assertTrue(any("落后窗口日" in note for note in stale.notes))
        # SC 换月跳空异常 → 剔除 SC 继续
        jumped = list(sc)
        last_day = jumped[-1][0]
        jumped[-1] = (last_day, jumped[-1][1] + 300.0)
        anomaly = self._run_self(brent, wti, jumped)
        self.assertNotEqual(anomaly.tier, "countdown")
        self.assertEqual(anomaly.direction, "up")
        self.assertTrue(any("换月" in note for note in anomaly.notes))
        # 单源数据不足 → 剔除该源继续
        short_wti = _series(PREV_EFF, 70.0, 71.0)[-5:]
        short = self._run_self(brent, short_wti, sc)
        self.assertNotEqual(short.tier, "countdown")
        self.assertEqual(short.direction, "up")
        self.assertTrue(any("自算数据不足" in note for note in short.notes))
        # 数据源缺失 → 用剩余源继续出预测
        missing = self._run_self(brent, [], sc)
        self.assertNotEqual(missing.tier, "countdown")
        self.assertEqual(missing.direction, "up")
        self.assertTrue(any("缺失" in note for note in missing.notes))
        self.assertTrue(any("剩余源" in note for note in missing.notes))

    def test_self_all_sources_unavailable_is_countdown(self):
        pred = self._run_self([], [], [])
        self.assertEqual(pred.tier, "countdown")
        self.assertTrue(any("缺失" in note for note in pred.notes))
        self.assertTrue(any("均不可用" in note for note in pred.notes))

    def test_self_brent_missing_uses_remaining_sources(self):
        _brent, wti, sc = _self_series_up_range()
        pred = self._run_self([], wti, sc)
        self.assertNotEqual(pred.tier, "countdown")
        self.assertEqual(pred.source, "self")
        self.assertEqual(pred.direction, "up")
        self.assertTrue(any("缺失" in note and "brent" in note for note in pred.notes))

    def test_outside_window_never_self_calculates_numbers(self):
        brent, wti, sc = _self_series_up_range()
        pred = compute_prediction(
            today=date(2026, 12, 20),
            official_records=[OfficialAdjustment(PREV_EFF)],
            showapi_window_date=WINDOW,
            brent=brent,
            wti=wti,
            sc=sc,
        )
        self.assertFalse(pred.in_window)
        self.assertEqual(pred.tier, "countdown")
        self.assertIsNone(pred.per_ton)
        self.assertEqual(pred.days_to_window, 4)

    def test_institution_conflict_with_self_direction(self):
        brent, wti, sc = _self_series_up_range()
        pred = compute_prediction(
            today=date(2026, 12, 22),
            official_records=[OfficialAdjustment(PREV_EFF)],
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
            brent=brent,
            wti=wti,
            sc=sc,
        )
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.tier, "range")
        self.assertFalse(pred.conflict)
        self.assertEqual(pred.direction, "down")
        self.assertIsNotNone(pred.per_ton)
        self.assertTrue(pred.per_liter)

    def test_residual_over_300_degrades_range_to_direction(self):
        state = FakeState()
        state.data[("oil_price", "track:2026-12-24")] = {"abs_residual": 350}
        pred = compute_prediction(
            today=date(2026, 12, 22),
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
            state=state,
        )
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.direction, "down")
        self.assertIsNotNone(pred.per_ton)
        self.assertTrue(pred.per_liter)
        self.assertFalse(any("残差" in note for note in pred.notes))
        ok_state = FakeState()
        ok_state.data[("oil_price", "track:2026-12-24")] = 300
        ok = compute_prediction(
            today=date(2026, 12, 22),
            local_article=_local(),
            sci99=_sci99(),
            jlc=_jlc(),
            state=ok_state,
        )
        self.assertEqual(ok.tier, "range")
        self.assertEqual(ok.per_ton, -315.0)

    def test_forecast_disabled_returns_countdown(self):
        pred = compute_prediction(
            today=date(2026, 12, 22),
            local_article=_local(),
            forecast_enable=False,
        )
        self.assertEqual(pred.tier, "countdown")
        self.assertIsNone(pred.per_ton)
        self.assertEqual(pred.per_liter, {})


class OilForecastCacheFallbackTest(unittest.TestCase):
    def test_in_window_uses_cached_prediction_when_sources_missing(self):
        state = FakeState()
        state.data[("oil_price", "predict:2026-12-24")] = {
            "window_date": "2026-12-24",
            "tier": "range",
            "direction": "down",
            "per_ton": -315.0,
            "per_ton_min": -330.0,
            "per_ton_max": -300.0,
        }
        pred = compute_prediction(
            today=date(2026, 12, 23),
            official_records=[OfficialAdjustment(PREV_EFF)],
            showapi_window_date=WINDOW,
            state=state,
        )
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.source, "self")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, -315.0)
        self.assertEqual(pred.per_ton_min, -330.0)
        self.assertEqual(pred.per_ton_max, -300.0)
        self.assertEqual(pred.per_liter["92"], -0.25)
        self.assertNotEqual(pred.per_liter, {})
        self.assertTrue(pred.in_window)
        self.assertEqual(pred.window_date, WINDOW)
        self.assertEqual(pred.days_to_window, 1)
        self.assertIsNotNone(pred.workday_n)
        self.assertTrue(
            any("实时取数不足，沿用本窗口上次预测缓存" in note for note in pred.notes)
        )

    def test_cache_fallback_when_prev_effective_missing(self):
        state = FakeState()
        state.data[("oil_price", "predict:2026-12-24")] = {
            "window_date": "2026-12-24",
            "tier": "direction",
            "direction": "down",
            "per_ton": -315.0,
            "per_ton_min": None,
            "per_ton_max": None,
        }
        pred = compute_prediction(
            today=date(2026, 12, 22),
            showapi_window_date=WINDOW,
            state=state,
        )
        self.assertEqual(pred.tier, "direction")
        self.assertEqual(pred.direction, "down")
        self.assertIsNone(pred.per_ton)
        self.assertEqual(pred.per_liter, {})
        self.assertTrue(pred.in_window)
        self.assertEqual(pred.days_to_window, 2)
        self.assertTrue(any("缺少上一生效日" in note for note in pred.notes))
        self.assertTrue(
            any("实时取数不足，沿用本窗口上次预测缓存" in note for note in pred.notes)
        )

    def test_without_cache_countdown_remains_last_resort(self):
        pred = compute_prediction(
            today=date(2026, 12, 22),
            official_records=[OfficialAdjustment(PREV_EFF)],
            showapi_window_date=WINDOW,
        )
        self.assertEqual(pred.tier, "countdown")
        self.assertTrue(pred.in_window)
        self.assertFalse(any("沿用本窗口上次预测缓存" in note for note in pred.notes))

    def test_cache_not_used_outside_window(self):
        state = FakeState()
        state.data[("oil_price", "predict:2026-12-24")] = {
            "window_date": "2026-12-24",
            "tier": "range",
            "direction": "down",
            "per_ton": -315.0,
            "per_ton_min": -330.0,
            "per_ton_max": -300.0,
        }
        pred = compute_prediction(
            today=date(2026, 12, 20),
            local_article=_local(),
            state=state,
        )
        self.assertFalse(pred.in_window)
        self.assertEqual(pred.tier, "countdown")
        self.assertIsNone(pred.per_ton)
        self.assertFalse(any("沿用本窗口上次预测缓存" in note for note in pred.notes))


class OilForecastStateHelpersTest(unittest.TestCase):
    def test_load_previous_residual_formats(self):
        state = FakeState()
        key = ("oil_price", "track:2026-12-24")
        state.data[key] = 350
        self.assertEqual(load_previous_residual(state, "oil_price", WINDOW), 350.0)
        state.data[key] = {"residual": -400}
        self.assertEqual(load_previous_residual(state, "oil_price", WINDOW), 400.0)
        self.assertIsNone(load_previous_residual(state, "oil_price", date(2026, 1, 1)))
        self.assertIsNone(load_previous_residual(None, "oil_price", WINDOW))

    def test_save_institution_state_and_price_history_truncation(self):
        state = FakeState()
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=WINDOW,
            workday_n=6,
            direction="down",
            per_ton=-315.0,
            sources=[{"name": "金联创", "rate": -6.59, "per_ton": -330, "verified": True}],
            in_window=True,
            days_to_window=2,
        )
        save_institution_state(state, "oil_price", pred)
        inst_payload = state.data[("oil_price", "inst:2026-12-24")]
        self.assertEqual(inst_payload["institutions"], pred.sources)
        self.assertEqual(inst_payload["window_date"], "2026-12-24")

        old_records = [
            {
                "date": (date(2026, 1, 1) + timedelta(days=index)).isoformat(),
                "fuels": {"92": {"price": 7.0}},
            }
            for index in range(60)
        ]
        state.data[("oil_price", "history:江苏")] = old_records
        prices = ProvincePrices(
            fuels={"92": FuelQuote(7.85, 7.71, 0.14, 1.82)},
            before_change_time="2026-11-27 24时",
            next_change_time="20261225",
        )
        saved = update_price_history(state, "oil_price", "江苏", date(2026, 12, 18), prices)
        self.assertEqual(len(saved), 60)
        self.assertEqual(saved[-1]["date"], "2026-12-18")
        self.assertEqual(saved[-1]["fuels"]["92"]["price"], 7.85)
        self.assertEqual(pred.to_dict()["window_date"], "2026-12-24")


class OilProviderBuildTest(unittest.IsolatedAsyncioTestCase):
    async def test_build_regular_returns_content_with_prediction(self):
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=WINDOW,
            workday_n=6,
            direction="down",
            per_ton=-315.0,
            per_liter={"92": -0.25},
            sources=[{"name": "金联创", "rate": -6.59, "per_ton": -330, "verified": True}],
            in_window=True,
            days_to_window=2,
        )
        prices = ProvincePrices(
            fuels={"92": FuelQuote(7.85, 7.71, 0.14, 1.82)},
            before_change_time="2026-11-27 24时",
            next_change_time="20261225",
        )
        provider = OilPriceProvider()
        ctx = BuildContext(
            params={
                "kind": "regular",
                "province": "江苏",
                "fuels": ["92"],
                "show_forecast": True,
            },
            date="2026-12-22",
            config={"app_key": "k", "inst_sources": ["bendibao", "sci99", "jlc"]},
            state=FakeState(),
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(pred, prices)),
        ) as mocked:
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertNotIn("建设中", content.text)
        self.assertIn("🛢️ 江苏油价（12-22）", content.text)
        self.assertIn("（预测 ↓降约 0.25）", content.text)
        self.assertEqual(content.content_key, "oil:regular:2026-12-22:江苏:92:1")
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertEqual(content.meta["prediction"]["tier"], "range")
        self.assertEqual(content.meta["prediction"]["per_ton"], -315.0)
        self.assertEqual(content.meta["prediction"]["in_window"], True)
        self.assertEqual(content.meta["province_prices"]["window_date"], "2026-12-24")
        self.assertEqual(content.meta["fuels"], ["92"])
        mocked.assert_awaited_once()

    async def test_build_returns_none_for_non_regular_kinds(self):
        provider = OilPriceProvider()
        for kind in ("official", "monthly", ""):
            ctx = BuildContext(params={"kind": kind}, date="2026-12-22")
            self.assertIsNone(await provider.build(ctx))

    async def test_build_failure_sets_health_error(self):
        provider = OilPriceProvider(
            context={"app_key": "k", "inst_sources": ["bendibao", "sci99", "jlc"]}
        )
        self.assertTrue(provider.health().ready)
        ctx = BuildContext(
            params={"kind": "regular"},
            date="2026-12-22",
            config={"app_key": "k", "inst_sources": ["bendibao", "sci99", "jlc"]},
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(side_effect=RuntimeError("boom")),
        ):
            with self.assertRaises(ProviderError):
                await provider.build(ctx)
        health = provider.health()
        self.assertFalse(health.ready)
        self.assertIn("boom", health.detail)


class OilForecastOrchestrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_run_forecast_outside_window_writes_state(self):
        state = FakeState()
        url = "https://m.bendibao.com/show999859.html"
        prices = ProvincePrices(
            fuels={"92": FuelQuote(7.85, 7.71, 0.14, 1.82)},
            before_change_time="2026-11-27 24时",
            next_change_time="20261225",
        )
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(sources, "fetch_showapi_province", return_value=prices),
            mock.patch.object(sources, "discover_bendibao_url", return_value=url),
            mock.patch.object(
                sources, "fetch_bendibao_article", return_value=_local()
            ) as fetch_local,
            mock.patch.object(
                sources, "fetch_sci99_refined_oil", return_value=_sci99()
            ) as fetch_sci99,
            mock.patch.object(
                sources, "fetch_jlc_chengpy", return_value=_jlc()
            ) as fetch_jlc,
            mock.patch.object(
                sources,
                "fetch_eia_brent",
                side_effect=AssertionError("outside window must not fetch prices"),
            ),
            mock.patch.object(
                sources,
                "fetch_eia_wti",
                side_effect=AssertionError("outside window must not fetch prices"),
            ),
            mock.patch.object(
                sources,
                "fetch_sina_sc0",
                side_effect=AssertionError("outside window must not fetch prices"),
            ),
        ):
            pred, got_prices = await run_forecast(
                config={
                    "app_key": "k",
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": True,
                },
                province="江苏",
                state=state,
                now=datetime(2026, 12, 20, 9, 0),
            )
        self.assertEqual(pred.tier, "countdown")
        self.assertFalse(pred.in_window)
        self.assertEqual(pred.days_to_window, 4)
        self.assertIs(got_prices, prices)
        self.assertIn(("oil_price", "inst:2026-12-24"), state.data)
        self.assertEqual(len(state.data[("oil_price", "history:江苏")]), 1)
        fetch_local.assert_called_once_with(url)
        fetch_sci99.assert_called_once()
        fetch_jlc.assert_called_once()

    async def test_run_forecast_window_days_controls_in_window(self):
        config = {
            "inst_sources": ["bendibao", "sci99", "jlc"],
            "inst_verify": False,
            "forecast_enable": True,
        }
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                return_value="https://m.bendibao.com/show999859.html",
            ),
            mock.patch.object(sources, "fetch_bendibao_article", return_value=_local()),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=AssertionError("inst_verify=false with local should skip"),
            ),
            mock.patch.object(
                sources,
                "fetch_jlc_chengpy",
                side_effect=AssertionError("inst_verify=false with local should skip"),
            ),
            mock.patch.object(sources, "fetch_eia_brent", return_value=[]),
            mock.patch.object(sources, "fetch_eia_wti", return_value=[]),
            mock.patch.object(sources, "fetch_sina_sc0", return_value=[]),
        ):
            # 默认窗口 4 天（D-3 ~ D）：D-1 在窗口内
            pred_default, _ = await run_forecast(
                config=dict(config),
                province="江苏",
                now=datetime(2026, 12, 23, 9, 0),
            )
            # window_days=1（仅 D 当天）：D-1 不在窗口内
            pred_narrow, _ = await run_forecast(
                config=dict(config),
                province="江苏",
                now=datetime(2026, 12, 23, 9, 0),
                window_days=1,
            )
            # 配置值等价生效：window_days=1 时 D 当天在窗口内
            pred_day, _ = await run_forecast(
                config={**config, "window_days": 1},
                province="江苏",
                now=datetime(2026, 12, 24, 9, 0),
            )
        self.assertTrue(pred_default.in_window)
        self.assertEqual(pred_default.days_to_window, 1)
        self.assertFalse(pred_narrow.in_window)
        self.assertEqual(pred_narrow.days_to_window, 1)
        self.assertEqual(pred_narrow.tier, "countdown")
        self.assertTrue(pred_day.in_window)
        self.assertEqual(pred_day.days_to_window, 0)

    async def test_run_forecast_inst_verify_false_skips_sites(self):
        state = FakeState()
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                return_value="https://m.bendibao.com/show999859.html",
            ),
            mock.patch.object(sources, "fetch_bendibao_article", return_value=_local()),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=AssertionError("inst_verify=false with local should skip"),
            ),
            mock.patch.object(
                sources,
                "fetch_jlc_chengpy",
                side_effect=AssertionError("inst_verify=false with local should skip"),
            ),
            mock.patch.object(sources, "fetch_eia_brent", return_value=[]),
            mock.patch.object(sources, "fetch_eia_wti", return_value=[]),
            mock.patch.object(sources, "fetch_sina_sc0", return_value=[]),
        ):
            pred, got_prices = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": False,
                    "forecast_enable": True,
                },
                province="江苏",
                state=state,
                now=datetime(2026, 12, 22, 9, 0),
            )
        self.assertIsNone(got_prices)
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.per_ton, -315.0)
        self.assertEqual(pred.days_to_window, 2)
        self.assertNotIn(("oil_price", "history:江苏"), state.data)

    async def test_run_forecast_inside_window_self_fallback_and_notes(self):
        brent, wti, sc = _self_series_up_range()
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources, "discover_bendibao_url", return_value=None
            ) as discover,
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未发现链接时不应抓取本地宝"),
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=sources.SourceRequestError("down"),
            ),
            mock.patch.object(sources, "fetch_jlc_chengpy", return_value=None),
            mock.patch.object(sources, "fetch_eia_brent", return_value=brent),
            mock.patch.object(sources, "fetch_eia_wti", return_value=wti),
            mock.patch.object(sources, "fetch_sina_sc0", return_value=sc),
        ):
            pred, _ = await run_forecast(
                config={
                    "forecast_enable": True,
                    "inst_verify": True,
                },
                province="江苏",
                now=datetime(2026, 12, 23, 9, 0),
            )
        self.assertEqual(pred.source, "self")
        self.assertEqual(pred.tier, "countdown")
        self.assertIsNone(pred.per_ton)
        self.assertTrue(any("卓创官网获取或解析失败" in note for note in pred.notes))
        self.assertTrue(any("本地宝当轮文章发现失败" in note for note in pred.notes))
        self.assertTrue(any("回退自算" in note for note in pred.notes))
        self.assertEqual(pred.window_date, WINDOW)
        discover.assert_called_once()

    async def test_run_forecast_eia_wti_failure_has_no_official_fallback(self):
        brent, _wti, sc = _self_series_up_range()
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(sources, "discover_bendibao_url", return_value=None),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未发现链接时不应抓取本地宝"),
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=sources.SourceRequestError("down"),
            ),
            mock.patch.object(sources, "fetch_jlc_chengpy", return_value=None),
            mock.patch.object(sources, "fetch_eia_brent", return_value=brent),
            mock.patch.object(
                sources,
                "fetch_eia_wti",
                side_effect=sources.SourceRequestError("eia wti down"),
            ),
            mock.patch.object(sources, "fetch_sina_sc0", return_value=sc),
            mock.patch.object(
                sources,
                "guarded_request",
                side_effect=AssertionError("EIA 失败后不应再发起任何官方记录兜底请求"),
            ),
            mock.patch.object(
                sources,
                "_http_get",
                side_effect=AssertionError("EIA WTI 失败后不应再发起兜底请求"),
            ),
        ):
            pred, _ = await run_forecast(
                config={
                    "forecast_enable": True,
                    "inst_verify": True,
                },
                province="江苏",
                now=datetime(2026, 12, 23, 9, 0),
            )
        self.assertEqual(pred.source, "self")
        self.assertEqual(pred.tier, "countdown")
        self.assertIsNone(pred.per_ton)
        self.assertTrue(pred.in_window)
        self.assertEqual(pred.window_date, WINDOW)
        self.assertFalse(any("官方调价记录获取失败" in note for note in pred.notes))

    async def test_run_forecast_bendibao_discovers_and_caches(self):
        state = FakeState()
        url = "https://m.bendibao.com/show999859.html"
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources, "discover_bendibao_url", return_value=url
            ) as discover,
            mock.patch.object(
                sources, "fetch_bendibao_article", return_value=_local()
            ) as fetch_local,
            mock.patch.object(sources, "fetch_sci99_refined_oil", return_value=_sci99()),
            mock.patch.object(sources, "fetch_jlc_chengpy", return_value=_jlc()),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                state=state,
                now=datetime(2026, 12, 20, 9, 0),
            )
        discover.assert_called_once()
        fetch_local.assert_called_once_with(url)
        self.assertEqual(state.get("oil_price", "bendibao_url:2026-12-20"), url)
        self.assertEqual(pred.tier, "countdown")
        self.assertFalse(pred.in_window)
        self.assertEqual(pred.days_to_window, 4)

    async def test_run_forecast_bendibao_uses_cached_url(self):
        state = FakeState()
        url = "https://m.bendibao.com/show999859.html"
        state.set("oil_price", "bendibao_url:2026-12-20", url)
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("缓存命中不应重新发现"),
            ),
            mock.patch.object(
                sources, "fetch_bendibao_article", return_value=_local()
            ) as fetch_local,
            mock.patch.object(sources, "fetch_sci99_refined_oil", return_value=_sci99()),
            mock.patch.object(sources, "fetch_jlc_chengpy", return_value=_jlc()),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                state=state,
                now=datetime(2026, 12, 20, 9, 0),
            )
        fetch_local.assert_called_once_with(url)
        self.assertEqual(pred.tier, "countdown")
        self.assertFalse(pred.in_window)

    async def test_run_forecast_bendibao_discovery_failure_falls_back_to_sites(
        self,
    ):
        state = FakeState()
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(sources, "discover_bendibao_url", return_value=None),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未发现链接时不应抓取本地宝"),
            ),
            mock.patch.object(sources, "fetch_sci99_refined_oil", return_value=_sci99()),
            mock.patch.object(sources, "fetch_jlc_chengpy", return_value=_jlc()),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                state=state,
                now=datetime(2026, 12, 20, 9, 0),
            )
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.tier, "countdown")
        self.assertTrue(any("本地宝当轮文章发现失败" in note for note in pred.notes))
        self.assertIsNone(state.get("oil_price", "bendibao_url:2026-12-20"))

    async def test_run_forecast_invalid_discovered_url_rejected(self):
        state = FakeState()
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                return_value="http://evil.example.com/show1.html",
            ),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("非法链接不应抓取"),
            ),
            mock.patch.object(sources, "fetch_sci99_refined_oil", return_value=_sci99()),
            mock.patch.object(sources, "fetch_jlc_chengpy", return_value=_jlc()),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                state=state,
                now=datetime(2026, 12, 20, 9, 0),
            )
        self.assertEqual(pred.source, "inst")
        self.assertTrue(any("本地宝当轮文章发现失败" in note for note in pred.notes))
        self.assertIsNone(state.get("oil_price", "bendibao_url:2026-12-20"))

    def test_normalize_inst_sources_preserves_submitted_order(self):
        self.assertEqual(
            normalize_inst_sources(["jlc", "unknown", "sci99", "jlc", "", None]),
            ["jlc", "sci99"],
        )
        self.assertEqual(normalize_inst_sources(["sci99", "jlc"]), ["sci99", "jlc"])
        self.assertEqual(normalize_inst_sources("jlc"), ["jlc"])
        self.assertEqual(normalize_inst_sources([]), ["bendibao", "sci99", "jlc"])
        self.assertEqual(normalize_inst_sources(["unknown"]), ["bendibao", "sci99", "jlc"])

    async def test_run_forecast_custom_order_uses_jlc_before_sci99(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("未选中本地宝不应发现"),
            ),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未选中本地宝不应抓取"),
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=AssertionError("首个来源成功后不应继续抓取"),
            ),
            mock.patch.object(
                sources, "fetch_jlc_chengpy", return_value=_jlc()
            ) as fetch_jlc,
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["jlc", "sci99"],
                    "inst_verify": False,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        fetch_jlc.assert_called_once()
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.tier, "range")
        self.assertEqual(pred.per_ton, -330.0)
        self.assertEqual(pred.direction, "down")
        self.assertEqual([item["name"] for item in pred.sources], ["金联创"])

    async def test_run_forecast_custom_order_uses_sci99_before_jlc(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("未选中本地宝不应发现"),
            ),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未选中本地宝不应抓取"),
            ),
            mock.patch.object(
                sources, "fetch_sci99_refined_oil", return_value=_sci99()
            ) as fetch_sci99,
            mock.patch.object(
                sources,
                "fetch_jlc_chengpy",
                side_effect=AssertionError("首个来源成功后不应继续抓取"),
            ),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["sci99", "jlc"],
                    "inst_verify": False,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        fetch_sci99.assert_called_once()
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -300.0)
        self.assertEqual([item["name"] for item in pred.sources], ["卓创资讯"])

    async def test_run_forecast_custom_order_degrades_to_next_source(self):
        order: list[str] = []

        def fail_jlc():
            order.append("jlc")
            raise sources.SourceRequestError("down")

        def ok_sci99():
            order.append("sci99")
            return _sci99()

        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("未选中本地宝不应发现"),
            ),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未选中本地宝不应抓取"),
            ),
            mock.patch.object(sources, "fetch_jlc_chengpy", side_effect=fail_jlc),
            mock.patch.object(sources, "fetch_sci99_refined_oil", side_effect=ok_sci99),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["jlc", "sci99"],
                    "inst_verify": False,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        self.assertEqual(order, ["jlc", "sci99"])
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -300.0)
        self.assertTrue(any("金联创官网获取或解析失败" in note for note in pred.notes))

    async def test_run_forecast_jlc_primary_uses_jlc_only(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("未选中本地宝不应发现"),
            ),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未选中本地宝不应抓取"),
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=AssertionError("inst_verify=false 不应抓取官网校验"),
            ),
            mock.patch.object(
                sources, "fetch_jlc_chengpy", return_value=_jlc()
            ) as fetch_jlc,
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["jlc"],
                    "inst_verify": False,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        fetch_jlc.assert_called_once()
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -330.0)
        self.assertEqual([item["name"] for item in pred.sources], ["金联创"])

    async def test_run_forecast_sci99_verify_true_uses_jlc_too(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("未选中本地宝不应发现"),
            ),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未选中本地宝不应抓取"),
            ),
            mock.patch.object(sources, "fetch_sci99_refined_oil", return_value=_sci99()),
            mock.patch.object(
                sources, "fetch_jlc_chengpy", return_value=_jlc()
            ) as fetch_jlc,
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["sci99"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        fetch_jlc.assert_called_once()
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -315.0)

    async def test_run_forecast_bendibao_failure_degrades_to_sci99(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources, "discover_bendibao_url", return_value=None
            ) as discover,
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未发现链接时不应抓取本地宝"),
            ),
            mock.patch.object(
                sources, "fetch_sci99_refined_oil", return_value=_sci99()
            ) as fetch_sci99,
            mock.patch.object(
                sources,
                "fetch_jlc_chengpy",
                side_effect=AssertionError("inst_verify=false 不应继续抓取"),
            ),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": False,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        discover.assert_called_once()
        fetch_sci99.assert_called_once()
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -300.0)
        self.assertTrue(any("本地宝当轮文章发现失败" in note for note in pred.notes))

    async def test_run_forecast_bendibao_failure_degrades_and_verify_adds_sites(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(sources, "discover_bendibao_url", return_value=None),
            mock.patch.object(
                sources,
                "fetch_bendibao_article",
                side_effect=AssertionError("未发现链接时不应抓取本地宝"),
            ),
            mock.patch.object(
                sources, "fetch_sci99_refined_oil", return_value=_sci99()
            ) as fetch_sci99,
            mock.patch.object(
                sources, "fetch_jlc_chengpy", return_value=_jlc()
            ) as fetch_jlc,
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        fetch_sci99.assert_called_once()
        fetch_jlc.assert_called_once()
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -315.0)

    async def test_run_forecast_sci99_failure_verify_true_falls_back_to_jlc(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=sources.SourceRequestError("down"),
            ),
            mock.patch.object(
                sources, "fetch_jlc_chengpy", return_value=_jlc()
            ) as fetch_jlc,
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["sci99"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 22, 9, 0),
            )
        fetch_jlc.assert_called_once()
        self.assertEqual(pred.source, "inst")
        self.assertEqual(pred.per_ton, -330.0)
        self.assertTrue(any("卓创官网获取或解析失败" in note for note in pred.notes))

    async def test_run_forecast_sci99_single_failure_verify_false_self_fallback(self):
        brent, wti, sc = _self_series_up_range()
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=sources.SourceRequestError("down"),
            ),
            mock.patch.object(
                sources,
                "fetch_jlc_chengpy",
                side_effect=AssertionError("inst_verify=false 不应抓取兜底官网"),
            ),
            mock.patch.object(sources, "fetch_eia_brent", return_value=brent),
            mock.patch.object(sources, "fetch_eia_wti", return_value=wti),
            mock.patch.object(sources, "fetch_sina_sc0", return_value=sc),
        ):
            pred, _ = await run_forecast(
                config={
                    "inst_sources": ["sci99"],
                    "inst_verify": False,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 23, 9, 0),
            )
        self.assertEqual(pred.source, "self")
        self.assertEqual(pred.tier, "countdown")
        self.assertIsNone(pred.per_ton)
        self.assertTrue(any("卓创官网获取或解析失败" in note for note in pred.notes))
        self.assertTrue(any("回退自算" in note for note in pred.notes))

    async def test_run_forecast_today_official_skips_institution_fetch(self):
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(date(2026, 12, 24), -300, -290)],
            ),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("官方当天已生效不应发现本地宝"),
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=AssertionError("官方当天已生效不应抓取卓创"),
            ),
            mock.patch.object(
                sources,
                "fetch_jlc_chengpy",
                side_effect=AssertionError("官方当天已生效不应抓取金联创"),
            ),
        ):
            pred, prices = await run_forecast(
                config={
                    "inst_sources": ["bendibao", "sci99", "jlc"],
                    "inst_verify": True,
                    "forecast_enable": True,
                },
                province="江苏",
                now=datetime(2026, 12, 24, 9, 0),
            )
        self.assertIsNone(prices)
        self.assertEqual(pred.tier, "official")
        self.assertEqual(pred.source, "official")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, 300.0)
        self.assertTrue(any("官方调价已生效" in note for note in pred.notes))


class FetchShareCacheTest(unittest.TestCase):
    def test_ttl_expiry_and_missing_sentinel(self):
        current = [100.0]
        cache = FetchShareCache(ttl_seconds=5.0, clock=lambda: current[0])
        self.assertIs(cache.get("k"), FetchShareCache.MISSING)
        cache.put("k", None)
        self.assertIsNone(cache.get("k"))
        current[0] = 104.9
        self.assertIsNone(cache.get("k"))
        current[0] = 105.0
        self.assertIs(cache.get("k"), FetchShareCache.MISSING)
        cache.put("k2", "v", ttl_seconds=1.0)
        current[0] = 105.5
        self.assertEqual(cache.get("k2"), "v")
        current[0] = 106.0
        self.assertIs(cache.get("k2"), FetchShareCache.MISSING)
        self.assertEqual(len(cache), 0)


class ForecastSharedFetchCacheTest(unittest.IsolatedAsyncioTestCase):
    """P2：同轮取数共享缓存——省份无关取数复用、省份相关取数各自发生、跨天失效。"""

    @staticmethod
    def _prices(price: float = 7.85) -> ProvincePrices:
        return ProvincePrices(
            fuels={"92": FuelQuote(price, 7.71, 0.14, 1.82)},
            before_change_time="2026-11-27 24时",
            next_change_time="20261225",
        )

    def _patches(self):
        url = "https://m.bendibao.com/show999859.html"
        return url, (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(PREV_EFF)],
            ),
            mock.patch.object(sources, "discover_bendibao_url", return_value=url),
            mock.patch.object(sources, "fetch_bendibao_article", return_value=_local()),
            mock.patch.object(sources, "fetch_sci99_refined_oil", return_value=_sci99()),
            mock.patch.object(sources, "fetch_jlc_chengpy", return_value=_jlc()),
        )

    async def test_same_day_variants_share_province_independent_fetches(self):
        share = FetchShareCache()
        config = {
            "app_key": "k",
            "inst_sources": ["bendibao", "sci99", "jlc"],
            "inst_verify": True,
        }
        url, patches = self._patches()
        fetch_official, discover, fetch_local, fetch_sci99, fetch_jlc = patches
        with (
            fetch_official as official,
            discover as discover_mock,
            fetch_local as local_mock,
            fetch_sci99 as sci99_mock,
            fetch_jlc as jlc_mock,
            mock.patch.object(
                sources,
                "fetch_showapi_province",
                side_effect=[self._prices(7.85), self._prices(8.01)],
            ) as showapi,
        ):
            first, first_prices = await run_forecast(
                config=dict(config),
                province="江苏",
                state=FakeState(),
                now=datetime(2026, 12, 20, 9, 0),
                fetch_share=share,
            )
            second, second_prices = await run_forecast(
                config=dict(config),
                province="浙江",
                state=FakeState(),
                now=datetime(2026, 12, 20, 9, 1),
                fetch_share=share,
            )
        # 与省份无关的取数（官方记录 / 本地宝发现+文章 / 卓创 / 金联创）只发生一次
        official.assert_called_once()
        discover_mock.assert_called_once()
        local_mock.assert_called_once_with(url)
        sci99_mock.assert_called_once()
        jlc_mock.assert_called_once()
        # 省份相关的 ShowAPI 按省份各自取数
        self.assertEqual(showapi.call_count, 2)
        showapi.assert_any_call("k", "江苏")
        showapi.assert_any_call("k", "浙江")
        self.assertEqual(first_prices.fuels["92"].price, 7.85)
        self.assertEqual(second_prices.fuels["92"].price, 8.01)
        self.assertEqual(first.tier, "countdown")
        self.assertEqual(second.tier, "countdown")

    async def test_shared_fetch_cache_expires_across_days(self):
        share = FetchShareCache()
        config = {
            "app_key": "k",
            "inst_sources": ["bendibao", "sci99", "jlc"],
            "inst_verify": True,
        }
        _url, patches = self._patches()
        fetch_official, discover, fetch_local, fetch_sci99, fetch_jlc = patches
        with (
            fetch_official as official,
            discover as discover_mock,
            fetch_local as local_mock,
            fetch_sci99 as sci99_mock,
            fetch_jlc as jlc_mock,
            mock.patch.object(
                sources, "fetch_showapi_province", return_value=self._prices()
            ) as showapi,
            mock.patch.object(
                sources, "fetch_eia_brent", side_effect=AssertionError("out window")
            ),
            mock.patch.object(
                sources, "fetch_eia_wti", side_effect=AssertionError("out window")
            ),
            mock.patch.object(
                sources, "fetch_sina_sc0", side_effect=AssertionError("out window")
            ),
        ):
            await run_forecast(
                config=dict(config),
                province="江苏",
                state=FakeState(),
                now=datetime(2026, 12, 19, 9, 0),
                fetch_share=share,
            )
            await run_forecast(
                config=dict(config),
                province="江苏",
                state=FakeState(),
                now=datetime(2026, 12, 20, 9, 0),
                fetch_share=share,
            )
        # 缓存键带日期：跨天不共享，各天重新取数
        self.assertEqual(official.call_count, 2)
        self.assertEqual(discover_mock.call_count, 2)
        self.assertEqual(local_mock.call_count, 2)
        self.assertEqual(sci99_mock.call_count, 2)
        self.assertEqual(jlc_mock.call_count, 2)
        self.assertEqual(showapi.call_count, 2)


if __name__ == "__main__":
    unittest.main()
