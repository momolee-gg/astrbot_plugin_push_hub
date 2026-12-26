import unittest
from datetime import date

from astrbot_plugin_push_hub.providers.oil_price.content import (
    DEFAULT_PROVINCE,
    build_fuel_advice,
    build_price_query_text,
    build_window_query_text,
    coerce_date,
    format_monthly_fallback_text,
    format_official_text,
    format_regular_text,
    history_prices,
    make_forecast_key,
    make_monthly_key,
    make_official_key,
    make_regular_key,
    monthly_summary,
    normalize_countdown,
    normalize_history_series,
)
from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    FuelQuote,
    ProvincePrices,
)

WINDOW = date(2026, 12, 24)


def make_prices():
    return ProvincePrices(
        fuels={
            "92": FuelQuote(7.99, 7.75, 0.24, 3.2),
            "95": FuelQuote(8.49, 8.25, 0.24, 3.0),
            "98": FuelQuote(9.29, 9.05, 0.24, 2.6),
            "0": FuelQuote(7.65, 7.41, 0.24, 3.2),
        },
        before_change_time="2026-12-10 24时",
        next_change_time="20261225",
    )


class RegularTextTest(unittest.TestCase):
    def test_outside_window_exact(self):
        pred = Prediction(
            tier="countdown",
            source="inst",
            window_date=WINDOW,
            in_window=False,
            days_to_window=6,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 18),
            fuels=["92", "95", "0"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertEqual(
            text,
            "\n".join(
                [
                    "🛢️ 江苏油价（12-18）",
                    "92 号汽油：7.99 元/升",
                    "95 号汽油：8.49 元/升",
                    "0 号柴油：7.65 元/升",
                    "⛽ 加油建议：按需加油即可",
                    "📅 距下次调价窗口（12 月 24 日 24 时）还有 6 天",
                ]
            ),
        )

    def test_window_today_line(self):
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            in_window=True,
            days_to_window=0,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 24),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertIn("📅 今天 24 时调价（12 月 24 日）", text)
        self.assertNotIn("还有 0 天", text)

        # 窗口日已过：保持不输出倒计时行
        expired = format_regular_text(
            province="江苏",
            today=date(2026, 12, 25),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=Prediction(
                tier="range",
                source="inst",
                window_date=WINDOW,
                direction="down",
                per_ton=-315.0,
                per_liter={"92": -0.25},
                in_window=False,
                days_to_window=-1,
            ),
            show_forecast=True,
        )
        self.assertNotIn("📅", expired)
        self.assertNotIn("今天 24 时", expired)

    def test_in_window_point_down_exact(self):
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-320.0,
            per_liter={"92": -0.25, "95": -0.25, "0": -0.27},
            in_window=True,
            days_to_window=3,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 21),
            fuels=["92", "95", "0"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertEqual(
            text,
            "\n".join(
                [
                    "🛢️ 江苏油价（12-21）",
                    "92 号汽油：7.99 元/升（预测 ↓降约 0.25）",
                    "95 号汽油：8.49 元/升（预测 ↓降约 0.25）",
                    "0 号柴油：7.65 元/升（预测 ↓降约 0.27）",
                    "⚡ 预计每吨下调约 320 元，以发改委公告为准",
                    "⛽ 加油建议：非急需，等 12月24日24时 调价后再加，"
                    "油表偏低先适量补油；50升油箱加满约省 12.5–13.5 元",
                    "📅 距下次调价窗口（12 月 24 日 24 时）还有 3 天",
                ]
            ),
        )

    def test_in_window_up_direction(self):
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="up",
            per_ton=150.0,
            per_liter={"92": 0.12},
            in_window=True,
            days_to_window=2,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 22),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertIn("92 号汽油：7.99 元/升（预测 ↑涨约 0.12）", text)
        self.assertIn("⚡ 预计每吨上调约 150 元，以发改委公告为准", text)

    def test_flat_direction(self):
        pred = Prediction(
            tier="direction",
            source="inst",
            window_date=WINDOW,
            direction="flat",
            in_window=True,
            days_to_window=1,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 23),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertIn("92 号汽油：7.99 元/升（预计搁浅）", text)
        self.assertIn("⚡ 预计搁浅，以发改委公告为准", text)

    def test_official_tier(self):
        pred = Prediction(
            tier="official",
            source="official",
            window_date=WINDOW,
            direction="down",
            per_ton=320.0,
            per_liter={"92": 0.25},
            in_window=True,
            days_to_window=0,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 24),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertIn("92 号汽油：7.99 元/升（公告 ↓降约 0.25）", text)
        self.assertIn("⚡ 官方公告：每吨下调 320 元（12月25日生效）", text)

    def test_official_effective_day_outside_window_keeps_official_text(self):
        # 生效当天 window_date = 生效日 - 1（昨天），in_window=False / days_to_window=-1
        pred = Prediction(
            tier="official",
            source="official",
            window_date=date(2026, 12, 23),
            direction="down",
            per_ton=-320.0,
            per_liter={"92": -0.25},
            in_window=False,
            days_to_window=-1,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 24),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        lines = text.split("\n")
        self.assertEqual(lines[0], "🛢️ 江苏油价（12-24）")
        self.assertEqual(lines[1], "92 号汽油：7.99 元/升（公告 ↓降约 0.25）")
        self.assertEqual(lines[2], "⚡ 官方公告：每吨下调 320 元（12月24日生效）")
        self.assertIn("⛽ 加油建议：官方已下调，当前加油更划算", text)
        self.assertNotIn("📅", text)
        off = format_regular_text(
            province="江苏",
            today=date(2026, 12, 24),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=False,
        )
        self.assertNotIn("公告 ↓降", off)
        self.assertNotIn("⚡", off)

    def test_non_official_outside_window_hides_forecast(self):
        for tier in ("range", "direction", "countdown"):
            pred = Prediction(
                tier=tier,
                source="inst",
                window_date=WINDOW,
                direction="down" if tier != "countdown" else None,
                per_ton=-320.0 if tier == "range" else None,
                per_liter={"92": -0.25} if tier != "countdown" else {},
                in_window=False,
                days_to_window=4,
            )
            text = format_regular_text(
                province="江苏",
                today=date(2026, 12, 20),
                fuels=["92"],
                province_prices=make_prices(),
                prediction=pred,
                show_forecast=True,
            )
            self.assertEqual(text.split("\n")[1], "92 号汽油：7.99 元/升", tier)
            self.assertNotIn("预测", text, tier)
            self.assertNotIn("公告", text, tier)
            self.assertNotIn("⚡", text, tier)
            self.assertIn("⛽ 加油建议：按需加油即可", text, tier)

    def test_range_with_min_max(self):
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            in_window=True,
            days_to_window=2,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 22),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertIn("92 号汽油：7.99 元/升（预测 ↓降约 0.24~0.26）", text)
        self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", text)

    def test_direction_only(self):
        pred = Prediction(
            tier="direction",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_liter={},
            in_window=True,
            days_to_window=2,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 22),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertIn("92 号汽油：7.99 元/升（预测 ↓降）", text)
        self.assertIn("⚡ 预计下调，幅度待定，以发改委公告为准", text)

    def test_direction_tier_hides_stray_amplitude_fields(self):
        pred = Prediction(
            tier="direction",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-320.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25, "95": -0.26},
            in_window=True,
            days_to_window=1,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 23),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=True,
        )
        self.assertIn("92 号汽油：7.99 元/升（预测 ↓降）", text)
        self.assertIn("⚡ 预计下调，幅度待定，以发改委公告为准", text)
        self.assertNotIn("每吨下调约", text)
        self.assertNotIn("0.25", text)
        self.assertNotIn("约省", text)
        window_text = build_window_query_text(pred, today=date(2026, 12, 23))
        self.assertIn("预测：下调，幅度待定", window_text)
        self.assertNotIn("每吨下调约", window_text)

    def test_countdown_and_no_prediction_have_no_forecast(self):
        for pred in (
            Prediction(
                tier="countdown",
                source="self",
                window_date=WINDOW,
                in_window=True,
                days_to_window=2,
            ),
            None,
        ):
            text = format_regular_text(
                province="江苏",
                today=date(2026, 12, 22),
                fuels=["92"],
                province_prices=make_prices(),
                prediction=pred,
                show_forecast=True,
                in_window=True,
            )
            self.assertNotIn("预测", text)
            self.assertNotIn("⚡", text)
            self.assertIn("92 号汽油：7.99 元/升", text)

    def test_show_forecast_false_strips_suffix_and_summary(self):
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-320.0,
            per_liter={"92": -0.25},
            in_window=True,
            days_to_window=2,
        )
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 22),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=pred,
            show_forecast=False,
        )
        self.assertNotIn("预测", text)
        self.assertNotIn("⚡", text)
        self.assertIn("📅 距下次调价窗口", text)

    def test_window_line_omitted_without_window_date_or_past(self):
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 18),
            fuels=["92"],
            province_prices=ProvincePrices(fuels={"92": FuelQuote(7.99)}),
            prediction=Prediction(tier="countdown", source="self"),
            show_forecast=True,
        )
        self.assertNotIn("📅", text)
        past = format_regular_text(
            province="江苏",
            today=date(2026, 12, 18),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=Prediction(
                tier="countdown", source="self", window_date=date(2026, 12, 17)
            ),
            show_forecast=True,
        )
        self.assertNotIn("📅", past)

    def test_fuel_order_and_missing_fuel(self):
        text = format_regular_text(
            province="北京",
            today=date(2026, 12, 18),
            fuels=["0", "92"],
            province_prices=make_prices(),
            prediction=None,
        )
        lines = text.split("\n")
        self.assertEqual(lines[0], "🛢️ 北京油价（12-18）")
        self.assertEqual(lines[1], "0 号柴油：7.65 元/升")
        self.assertEqual(lines[2], "92 号汽油：7.99 元/升")
        only = format_regular_text(
            province="北京",
            today=date(2026, 12, 18),
            fuels=["92", "89"],
            province_prices=make_prices(),
            prediction=None,
        )
        self.assertNotIn("89", only)
        empty = format_regular_text(
            province="北京",
            today=date(2026, 12, 18),
            fuels=["92"],
            province_prices=None,
            prediction=None,
        )
        self.assertIn("暂无油价数据", empty)


class FuelAdviceTest(unittest.TestCase):
    def _pred(self, **overrides):
        data = dict(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-320.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25, "95": -0.24, "0": -0.27},
            in_window=True,
            days_to_window=2,
        )
        data.update(overrides)
        return Prediction(**data)

    def test_down_advice_fields_and_savings(self):
        advice = build_fuel_advice(self._pred())
        self.assertIsNotNone(advice)
        self.assertEqual(advice["kind"], "down")
        self.assertEqual(advice["headline"], "非急需，等调价后再加")
        self.assertIn("12月24日24时", advice["body"])
        self.assertEqual(advice["tags"], ["能等则等", "见底少加", "不盲目囤油"])
        self.assertEqual(advice["hint"], "12月24日24时后关注挂牌价")
        self.assertEqual(advice["window"], "12月24日24时")
        self.assertEqual([item["fuel"] for item in advice["savings"]], ["92", "95", "0"])
        self.assertEqual(advice["savings"][0]["label"], "92 号汽油")
        self.assertEqual(advice["savings"][0]["text"], "92号约省 12.5 元/箱")
        self.assertEqual(advice["savings"][1]["text"], "95号约省 12 元/箱")
        self.assertEqual(advice["savings"][2]["text"], "0号柴油约省 13.5 元/箱")
        self.assertEqual(
            advice["saving_summary"],
            "按 50 升油箱估算，加满一箱约省 12–13.5 元",
        )

    def test_down_single_value_saving_summary(self):
        advice = build_fuel_advice(self._pred(per_liter={"92": -0.25, "95": -0.25}))
        self.assertEqual(advice["saving_summary"], "按 50 升油箱估算，加满一箱约省 12.5 元")

    def test_custom_fuels_and_labels(self):
        advice = build_fuel_advice(
            self._pred(per_liter={"92": -0.25, "95": -0.3, "0": -0.2}),
            fuels=["0", "95"],
            labels={"95": "95号汽油", "0": "0号柴油"},
        )
        self.assertEqual([item["fuel"] for item in advice["savings"]], ["0", "95"])
        self.assertEqual(advice["savings"][0]["label"], "0号柴油")
        self.assertEqual(advice["savings"][0]["text"], "0号柴油约省 10 元/箱")
        self.assertEqual(advice["savings"][1]["text"], "95号约省 15 元/箱")
        self.assertEqual(
            advice["saving_summary"],
            "按 50 升油箱估算，加满一箱约省 10–15 元",
        )

    def test_fallback_window_text(self):
        advice = build_fuel_advice(
            self._pred(window_date=None), fallback_window_text="12月24日24时"
        )
        self.assertEqual(advice["window"], "12月24日24时")
        no_window = build_fuel_advice(self._pred(window_date=None))
        self.assertEqual(no_window["window"], "调价窗口")

    def test_up_advice(self):
        advice = build_fuel_advice(
            self._pred(direction="up", per_ton=150.0, per_liter={"92": 0.12})
        )
        self.assertEqual(advice["kind"], "up")
        self.assertEqual(advice["headline"], "建议提前加油更划算")
        self.assertIn("可在 12月24日24时 调价前加油", advice["body"])
        self.assertEqual(advice["tags"], ["提前加更划算", "按需补油", "不必囤油"])
        self.assertEqual(advice["hint"], "12月24日24时前加更划算")

    def test_flat_advice(self):
        advice = build_fuel_advice(
            self._pred(tier="direction", direction="flat", per_liter={})
        )
        self.assertEqual(advice["kind"], "flat")
        self.assertEqual(advice["headline"], "预计搁浅，按需加油即可")
        self.assertEqual(advice["tags"], ["按需加油", "不必赶点", "无需囤油"])
        self.assertEqual(advice["hint"], "按需加油即可")
        self.assertEqual(advice["savings"], [])
        self.assertEqual(advice["saving_summary"], "")

    def test_official_advice_variants(self):
        down = build_fuel_advice(
            self._pred(tier="official", direction="down", per_liter={"92": 0.25})
        )
        self.assertEqual(down["kind"], "official")
        self.assertEqual(down["headline"], "官方已下调，当前加油更划算")
        self.assertIn("调价已生效（12月25日）", down["body"])
        up = build_fuel_advice(self._pred(tier="official", direction="up", per_liter={}))
        self.assertEqual(up["headline"], "官方已上调，已生效，按需加油即可")
        self.assertIn("调价已生效（12月25日）", up["body"])
        flat = build_fuel_advice(
            self._pred(tier="official", direction="flat", per_liter={})
        )
        self.assertEqual(flat["headline"], "官方公告：本次不调整，按需加油即可")
        self.assertIn("本次不调整", flat["body"])
        outside = build_fuel_advice(
            self._pred(tier="official", in_window=False, per_liter={})
        )
        self.assertIsNotNone(outside)

    def test_no_prediction_info_returns_none(self):
        self.assertIsNone(build_fuel_advice(None))
        self.assertIsNone(build_fuel_advice({}))
        self.assertIsNone(build_fuel_advice(self._pred(tier="countdown", direction=None)))
        self.assertIsNone(build_fuel_advice(self._pred(direction=None)))
        self.assertIsNone(build_fuel_advice(self._pred(in_window=False)))

    def test_missing_or_invalid_per_liter(self):
        advice = build_fuel_advice(self._pred(per_liter={}))
        self.assertEqual(advice["savings"], [])
        self.assertEqual(advice["saving_summary"], "")
        bad = build_fuel_advice(self._pred(per_liter={"92": "bad", "95": None}))
        self.assertEqual(bad["savings"], [])
        self.assertEqual(bad["saving_summary"], "")


class FuelAdviceTextIntegrationTest(unittest.TestCase):
    def _pred(self, **overrides):
        data = dict(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-320.0,
            per_liter={"92": -0.25},
            in_window=True,
            days_to_window=2,
        )
        data.update(overrides)
        return Prediction(**data)

    def test_regular_text_advice_line_between_summary_and_countdown(self):
        text = format_regular_text(
            province="江苏",
            today=date(2026, 12, 21),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=self._pred(),
            show_forecast=True,
        )
        self.assertIn(
            "⛽ 加油建议：非急需，等 12月24日24时 调价后再加，"
            "油表偏低先适量补油；50升油箱加满约省 12.5 元",
            text,
        )
        self.assertLess(text.index("⚡ "), text.index("⛽ 加油建议"))
        self.assertLess(text.index("⛽ 加油建议"), text.index("📅 "))

    def test_regular_text_advice_variants(self):
        up = format_regular_text(
            province="江苏",
            today=date(2026, 12, 22),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=self._pred(direction="up", per_ton=150.0, per_liter={"92": 0.1}),
            show_forecast=True,
        )
        self.assertIn(
            "⛽ 加油建议：建议提前加油更划算，可在 12月24日24时 调价前加油",
            up,
        )
        self.assertNotIn("约省", up)
        flat = format_regular_text(
            province="江苏",
            today=date(2026, 12, 23),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=self._pred(direction="flat", per_liter={}),
            show_forecast=True,
        )
        self.assertIn("⛽ 加油建议：预计搁浅，按需加油即可", flat)
        official = format_regular_text(
            province="江苏",
            today=date(2026, 12, 24),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=self._pred(
                tier="official", direction="down", per_liter={"92": 0.25}
            ),
            show_forecast=True,
        )
        self.assertIn("⛽ 加油建议：官方已下调，当前加油更划算", official)
        self.assertLess(official.index("⚡ "), official.index("⛽ 加油建议"))
        self.assertLess(official.index("⛽ 加油建议"), official.index("📅 "))

    def test_regular_text_always_includes_advice(self):
        off = format_regular_text(
            province="江苏",
            today=date(2026, 12, 21),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=self._pred(),
            show_forecast=False,
        )
        self.assertIn("⛽ 加油建议：按需加油即可", off)
        none = format_regular_text(
            province="江苏",
            today=date(2026, 12, 21),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=None,
            show_forecast=True,
        )
        self.assertIn("⛽ 加油建议：按需加油即可", none)
        outside = format_regular_text(
            province="江苏",
            today=date(2026, 12, 20),
            fuels=["92"],
            province_prices=make_prices(),
            prediction=self._pred(in_window=False),
            show_forecast=True,
        )
        self.assertIn("⛽ 加油建议：按需加油即可", outside)

    def test_query_text_without_prices_includes_advice_line(self):
        text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 22),
            province_prices=None,
            prediction=self._pred(),
        )
        lines = text.split("\n")
        self.assertTrue(lines[2].startswith("⚡ 预计每吨下调"))
        self.assertTrue(lines[3].startswith("⛽ 加油建议："))
        self.assertLess(text.index("⚡ 预计每吨"), text.index("⛽ 加油建议"))
        self.assertLess(text.index("⛽ 加油建议"), text.index("📅 距下次调价窗口"))
        off = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 22),
            province_prices=None,
            prediction=self._pred(),
            show_forecast=False,
        )
        self.assertIn("⛽ 加油建议：按需加油即可", off)


class OfficialTextTest(unittest.TestCase):
    def test_document_exact(self):
        text = format_official_text(
            effective_date=date(2026, 12, 25),
            gas_per_ton=-320,
            diesel_per_ton=-310,
        )
        self.assertEqual(
            text,
            "\n".join(
                [
                    "📢 油价调整公告",
                    "自 12月25日 零时起，汽油每吨下调 320 元，柴油每吨下调 310 元。",
                    "以国家发改委公告为准。",
                ]
            ),
        )

    def test_official_with_current_prices(self):
        prices = {
            "fuels": {
                "92": {"price": 7.99},
                "95": {"price": 8.49},
                "98": {"price": 10.56},
                "0": {"price": 7.65},
            }
        }
        text = format_official_text(
            effective_date=date(2026, 12, 24),
            gas_per_ton=-315,
            diesel_per_ton=-305,
            province="江苏",
            province_prices=prices,
            fuels=["92", "95", "98", "0"],
            today=date(2026, 12, 25),
        )
        self.assertEqual(
            text,
            "\n".join(
                [
                    "📢 油价调整公告",
                    "自 12月24日 零时起，汽油每吨下调 315 元，柴油每吨下调 305 元。",
                    "🛢️ 江苏油价（12-25）",
                    "92 号汽油：7.99 元/升",
                    "95 号汽油：8.49 元/升",
                    "98 号汽油：10.56 元/升",
                    "0 号柴油：7.65 元/升",
                    "以国家发改委公告为准。",
                ]
            ),
        )

    def test_up_flat_and_none(self):
        up = format_official_text(
            effective_date="2026-12-25", gas_per_ton=150.5, diesel_per_ton=140
        )
        self.assertIn("汽油每吨上调 150.5 元，柴油每吨上调 140 元。", up)
        flat = format_official_text(
            effective_date=date(2026, 12, 25), gas_per_ton=0, diesel_per_ton=0
        )
        self.assertIn("汽油每吨不调整，柴油每吨不调整。", flat)
        none = format_official_text(effective_date=date(2026, 12, 25))
        self.assertIn("汽油每吨不调整，柴油每吨不调整。", none)


class MonthlyFallbackTest(unittest.TestCase):
    def test_up_and_down(self):
        history = [
            {"date": "2026-12-01", "fuels": {"92": {"price": 7.70}}},
            {"date": "2026-12-10", "fuels": {"92": {"price": 7.99}}},
            {"date": "2026-12-31", "fuels": {"92": {"price": 7.85}}},
            {"date": "2026-11-30", "fuels": {"92": {"price": 7.5}}},
        ]
        text = format_monthly_fallback_text(history, "江苏", "2026-12")
        self.assertEqual(
            text,
            "江苏油价月度走势（2026-12）\n"
            "最高 7.99 元/升｜最低 7.70 元/升｜月初 7.70 → 月末 7.85（涨 0.15）",
        )
        down_history = [
            {"date": "2026-12-01", "fuels": {"92": {"price": 7.99}}},
            {"date": "2026-12-31", "fuels": {"92": {"price": 7.85}}},
        ]
        down = format_monthly_fallback_text(down_history, "江苏", "2026-12")
        self.assertIn("月初 7.99 → 月末 7.85（跌 0.14）", down)

    def test_no_data(self):
        self.assertEqual(
            format_monthly_fallback_text([], "江苏", "2026-12"),
            "暂无历史价格数据",
        )
        self.assertEqual(
            format_monthly_fallback_text(None, "江苏", "2026-12"),
            "暂无历史价格数据",
        )
        other_month = format_monthly_fallback_text(
            [{"date": "2026-11-01", "fuels": {"92": {"price": 7.7}}}],
            "江苏",
            "2026-12",
        )
        self.assertEqual(other_month, "暂无历史价格数据")

    def test_summary_fields_and_other_fuel(self):
        history = [
            {"date": "2027-01-03", "fuels": {"0": {"price": 7.3}}},
            {"date": "2027-01-01", "fuels": {"0": {"price": 7.5}}},
        ]
        summary = monthly_summary(history, "2027-01", fuel="0")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["start"], 7.5)
        self.assertEqual(summary["end"], 7.3)
        self.assertEqual(summary["max"], 7.5)
        self.assertEqual(summary["min"], 7.3)
        self.assertEqual(summary["diff"], -0.2)
        self.assertEqual(summary["direction"], "跌")
        self.assertEqual(summary["count"], 2)
        self.assertIsNone(monthly_summary(history, "2027-01", fuel="92"))


class QueryTextTest(unittest.TestCase):
    def _pred(self, **overrides):
        data = dict(
            tier="range",
            source="inst",
            window_date=WINDOW,
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            sources=[
                {"name": "金联创", "rate": -6.59, "per_ton": -330, "verified": True},
                {"name": "卓创资讯", "rate": -6.88, "per_ton": -300, "verified": True},
            ],
            in_window=True,
            days_to_window=2,
        )
        data.update(overrides)
        return Prediction(**data)

    def test_price_query_reuses_regular_format(self):
        text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 22),
            province_prices=make_prices(),
            prediction=self._pred(),
        )
        self.assertEqual(text.split("\n")[0], "🛢️ 江苏油价（12-22）")
        lines = text.split("\n")
        fuel_lines = [
            line for line in lines if line.startswith(("92 ", "95 ", "98 ", "0 "))
        ]
        self.assertEqual(len(fuel_lines), 4)
        self.assertTrue(fuel_lines[0].startswith("92 号汽油：7.99 元/升"))
        self.assertIn("（预测 ↓降约 0.24~0.26）", fuel_lines[0])
        self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", text)
        self.assertIn("📅 距下次调价窗口（12 月 24 日 24 时）还有 2 天", text)

    def test_price_query_without_fuels_ignores_unknown_fuel(self):
        prices = make_prices()
        prices.fuels["89"] = FuelQuote(7.2)
        text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 22),
            province_prices=prices,
            prediction=self._pred(),
        )
        self.assertNotIn("89 号", text)
        fuel_lines = [
            line
            for line in text.split("\n")
            if line.startswith(("92 ", "95 ", "98 ", "0 "))
        ]
        self.assertEqual(len(fuel_lines), 4)

        explicit = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 22),
            province_prices=prices,
            prediction=self._pred(),
            fuels=["92", "0"],
        )
        self.assertNotIn("89 号", explicit)
        self.assertNotIn("95 号汽油", explicit)
        self.assertIn("0 号柴油", explicit)

    def test_price_query_without_prices(self):
        text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 22),
            province_prices=None,
            prediction=self._pred(in_window=False, direction=None, per_ton=None),
        )
        self.assertIn("暂无油价数据", text)
        self.assertIn("📅 距下次调价窗口（12 月 24 日 24 时）还有 2 天", text)

    def test_price_query_without_prices_in_window_shows_forecast_summary(self):
        text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 22),
            province_prices=None,
            prediction=self._pred(),
        )
        lines = text.split("\n")
        self.assertEqual(lines[0], "🛢️ 江苏油价（12-22）")
        self.assertEqual(lines[1], "暂无油价数据")
        self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", text)
        self.assertTrue(lines[2].startswith("⚡ 预计每吨下调"))
        self.assertIn("📅 距下次调价窗口（12 月 24 日 24 时）还有 2 天", text)
        self.assertLess(
            text.index("⚡ 预计每吨"),
            text.index("📅 距下次调价窗口"),
        )

    def test_price_query_official_effective_day_shows_official_summary(self):
        pred = Prediction(
            tier="official",
            source="official",
            window_date=date(2026, 12, 23),
            direction="down",
            per_ton=-320.0,
            per_liter={"92": -0.25},
            in_window=False,
            days_to_window=-1,
        )
        text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 24),
            province_prices=make_prices(),
            prediction=pred,
        )
        self.assertIn("92 号汽油：7.99 元/升（公告 ↓降约 0.25）", text)
        self.assertIn("⚡ 官方公告：每吨下调 320 元（12月24日生效）", text)
        no_prices = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 24),
            province_prices=None,
            prediction=pred,
        )
        self.assertIn("暂无油价数据", no_prices)
        self.assertIn("⚡ 官方公告：每吨下调 320 元（12月24日生效）", no_prices)

    def test_price_query_without_prices_outside_window_has_no_forecast(self):
        text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 20),
            province_prices=None,
            prediction=Prediction(
                tier="range",
                source="inst",
                window_date=WINDOW,
                direction="down",
                per_ton=-315.0,
                in_window=False,
                days_to_window=4,
            ),
        )
        self.assertIn("暂无油价数据", text)
        self.assertIn("📅 距下次调价窗口（12 月 24 日 24 时）还有 4 天", text)
        self.assertNotIn("⚡", text)
        self.assertNotIn("预测", text)

    def test_window_query_tiers(self):
        official_text = build_window_query_text(
            self._pred(
                tier="official",
                per_ton=320.0,
                per_liter={"92": 0.25},
                sources=[{"name": "发改委"}],
            ),
            today=date(2026, 12, 24),
        )
        self.assertIn("当前档位：官方公告", official_text)
        self.assertIn("官方公告：每吨下调 320 元（12月25日生效）", official_text)
        self.assertIn("来源：发改委", official_text)
        self.assertIn("以发改委公告为准", official_text)
        self.assertIn("📅 今天 24 时调价（12 月 24 日）", official_text)
        self.assertNotIn("还有 0 天", official_text)

        range_text = build_window_query_text(self._pred(), today=date(2026, 12, 22))
        self.assertIn("当前档位：区间预测", range_text)
        self.assertIn("预测：每吨下调约 300–330 元", range_text)
        self.assertIn("来源：金联创、卓创资讯", range_text)
        self.assertIn("以发改委公告为准", range_text)

        direction_text = build_window_query_text(
            self._pred(
                tier="direction",
                per_ton=None,
                per_ton_min=None,
                per_ton_max=None,
                per_liter={},
            ),
            today=date(2026, 12, 22),
        )
        self.assertIn("当前档位：方向预测", direction_text)
        self.assertIn("预测：下调，幅度待定", direction_text)

        countdown_text = build_window_query_text(
            self._pred(
                tier="countdown",
                direction=None,
                per_ton=None,
                per_ton_min=None,
                per_ton_max=None,
                per_liter={},
                sources=[],
            ),
            today=date(2026, 12, 22),
        )
        self.assertIn("当前档位：仅倒计时", countdown_text)
        self.assertIn("来源：暂无机构预测数据", countdown_text)
        self.assertNotIn("预测：", countdown_text)
        self.assertIn("以发改委公告为准", countdown_text)

    def test_window_query_today_and_price_query(self):
        today_text = build_window_query_text(
            self._pred(
                tier="countdown",
                direction=None,
                per_ton=None,
                per_ton_min=None,
                per_ton_max=None,
                per_liter={},
                sources=[],
                days_to_window=0,
            ),
            today=date(2026, 12, 24),
        )
        self.assertIn("📅 今天 24 时调价（12 月 24 日）", today_text)
        self.assertNotIn("还有 0 天", today_text)

        # 窗口日已过：保持不输出倒计时行
        past_text = build_window_query_text(
            self._pred(days_to_window=-1), today=date(2026, 12, 25)
        )
        self.assertNotIn("📅", past_text)
        self.assertNotIn("今天 24 时", past_text)

        # /油价 查询复用同一当天文案
        price_text = build_price_query_text(
            province="江苏",
            today=date(2026, 12, 24),
            province_prices=make_prices(),
            prediction=self._pred(days_to_window=0),
        )
        self.assertIn("📅 今天 24 时调价（12 月 24 日）", price_text)
        self.assertNotIn("还有 0 天", price_text)

    def test_window_query_flat_and_point(self):
        flat = build_window_query_text(
            self._pred(
                tier="direction",
                direction="flat",
                per_ton=None,
                per_ton_min=None,
                per_ton_max=None,
                per_liter={},
            ),
            today=date(2026, 12, 22),
        )
        self.assertIn("预测：搁浅（不作调整）", flat)
        point = build_window_query_text(
            self._pred(per_ton_min=None, per_ton_max=None),
            today=date(2026, 12, 22),
        )
        self.assertIn("预测：每吨下调约 315 元", point)


class ContentKeyAndHelpersTest(unittest.TestCase):
    def test_keys(self):
        # 常规播报内容键不再含「展示预测」维度：预测由内容源配置 forecast_enable 决定
        self.assertEqual(
            make_regular_key("2026-12-18", "江苏", ["95", "92", "92"]),
            "oil:regular:2026-12-18:江苏:92+95",
        )
        self.assertEqual(
            make_regular_key("2026-12-18", "江苏", ["0", "92"]),
            "oil:regular:2026-12-18:江苏:0+92",
        )
        self.assertEqual(
            make_regular_key("2026-12-18", "江苏", None),
            "oil:regular:2026-12-18:江苏:",
        )
        self.assertEqual(
            make_forecast_key("2026-12-21", "江苏", ["95", "92"]),
            "oil:forecast:2026-12-21:江苏:92+95",
        )
        self.assertEqual(make_official_key("2026-12-24"), "oil:official:2026-12-24")
        self.assertEqual(
            make_monthly_key("2026-12", "江苏", ["92"]),
            "oil:monthly:2026-12:江苏:92",
        )
        self.assertNotEqual(
            make_monthly_key("2026-12", "江苏", ["92"]),
            make_monthly_key("2026-12", "浙江", ["92"]),
        )
        self.assertEqual(DEFAULT_PROVINCE, "江苏")

    def test_coerce_date(self):
        self.assertEqual(coerce_date("2026-12-24"), date(2026, 12, 24))
        self.assertEqual(coerce_date("2026-12-24T23:00:00"), date(2026, 12, 24))
        self.assertEqual(coerce_date(date(2026, 12, 24)), date(2026, 12, 24))
        self.assertIsNone(coerce_date("bad"))
        self.assertIsNone(coerce_date(None))


class SharedHistoryAndCountdownTest(unittest.TestCase):
    def test_normalize_countdown_defaults_and_days(self):
        self.assertEqual(
            normalize_countdown(
                {"countdown": {"text_main": "", "text_sub": "天", "days": None}}
            ),
            ("下次调价窗口待定", "", None),
        )
        self.assertEqual(
            normalize_countdown(
                {"countdown": {"text_main": "距窗口还有", "text_sub": "天", "days": "3"}}
            ),
            ("距窗口还有", "天", "3"),
        )
        self.assertEqual(
            normalize_countdown(
                {"countdown": {"text_main": "距窗口还有", "text_sub": "天", "days": 2.0}}
            ),
            ("距窗口还有", "天", "2"),
        )
        self.assertEqual(normalize_countdown({}), ("下次调价窗口待定", "", None))

    def test_history_prices_sorted_dedup_and_scalar(self):
        records = [
            {"date": "2026-12-02", "fuels": {"92": {"price": 7.9}}},
            {"date": "bad", "fuels": {"92": {"price": 1.0}}},
            {
                "date": "2026-12-01",
                "fuels": {"92": {"price": 7.8}, "95": 8.3},
            },
            {"date": "2026-12-02", "fuels": {"92": {"price": 7.95}}},
            {"date": "2026-12-01", "fuels": {"95": {"price": 8.3}}},
            {"date": "2026-12-03", "fuels": {"92": {"price": "bad"}}},
        ]
        points = history_prices(records, "92")
        self.assertEqual(points, [(date(2026, 12, 1), 7.8), (date(2026, 12, 2), 7.95)])
        self.assertEqual(history_prices(records, "95"), [(date(2026, 12, 1), 8.3)])
        self.assertEqual(history_prices(records, "92", month="2026-12"), points)
        self.assertEqual(history_prices(records, "92", month="2026-11"), [])
        series = normalize_history_series(
            [
                {"date": "d1", "price": 7.7},
                {"date": "d2", "price": None},
                {"date": "d3", "price": 7.9},
                {"date": "d4", "price": True},
            ],
            limit=1,
        )
        self.assertEqual(series, [("d3", 7.9)])


if __name__ == "__main__":
    unittest.main()
