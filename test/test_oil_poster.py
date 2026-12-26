"""油价海报测试（重构后：唯一内置风格 oil_board + HTML 模板 + Chromium 截图）。

- 风格解析：旧 10 套风格名 / key 一律回退 oil_board；
- 海报数据：_build_poster_data 产出新模板字段（kind / fuels / prediction /
  countdown / forecast_text / advice / trend / source / tail）；
- 渲染链路：只走 HTML 模板（不再有 Pillow 兜底、不再调生图模型）；
- 消息形态：render_image 按 meta["form"] 与 meta["kind"] 放行。
"""

import os
import tempfile
import time
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub import htmlshot
from astrbot_plugin_push_hub.hub.provider import Content
from astrbot_plugin_push_hub.providers.oil_price import (
    OilPriceProvider,
    poster,
    poster_html,
)
from astrbot_plugin_push_hub.providers.oil_price.params import DEFAULT_GEN_STYLES

# 已下线的 10 套内置风格（显示名 + key）
LEGACY_STYLE_NAMES = (
    "红色促销",
    "晴空卡通",
    "米白简约",
    "暖彩水彩",
    "深蓝夜色",
    "手账种草风",
    "汽车杂志风",
    "民生提醒风",
    "通勤插画风格",
    "国潮水墨风",
)
LEGACY_STYLE_KEYS = (
    "red_promo",
    "sky_cartoon",
    "cream_minimal",
    "warm_watercolor",
    "deep_night",
    "planner_journal",
    "auto_magazine",
    "livelihood_notice",
    "commute_illustration",
    "ink_guochao",
)


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


def _regular_meta(
    *,
    province="江苏",
    date_str="2026-12-22",
    forecast_enable=True,
    in_window=True,
    prediction=None,
    fuels=None,
    prices=None,
    form="text_then_image",
    kind="regular",
):
    if prediction is None:
        prediction = {
            "tier": "range",
            "direction": "down",
            "window_date": "2026-12-24",
            "in_window": in_window,
            "per_ton": -315.0,
            "per_ton_min": -330.0,
            "per_ton_max": -300.0,
            "per_liter": {"92": -0.25, "95": -0.26, "98": -0.26, "0": -0.27},
        }
    if prices is None:
        prices = {
            "window_date": "2026-12-24",
            "fuels": {
                "92": {"price": 7.99},
                "95": {"price": 8.49},
                "98": {"price": 9.29},
                "0": {"price": 7.65},
            },
        }
    return {
        "form": form,
        "kind": kind,
        "province": province,
        "date": date_str,
        "fuels": fuels if fuels is not None else ["92", "95"],
        "forecast_enable": forecast_enable,
        "forced": False,
        "in_window": in_window,
        "prediction": prediction,
        "province_prices": prices,
    }


class PosterStyleTest(unittest.TestCase):
    """风格解析 / 默认风格表 / 通用工具（重构后只剩一套内置风格）。"""

    def test_single_builtin_style_declared(self):
        self.assertEqual(poster.POSTER_STYLE_KEYS, ("oil_board",))
        self.assertEqual(poster.DEFAULT_STYLE_KEY, "oil_board")
        self.assertEqual(poster.style_size("oil_board"), (750, 750))
        self.assertEqual(poster.ADAPTIVE_BASE_H, 750)
        # 未知 key 回退默认风格尺寸
        self.assertEqual(poster.style_size("不存在的风格"), (750, 750))
        self.assertEqual(poster.style_size(None), (750, 750))

    def test_legacy_style_names_and_keys_map_to_oil_board(self):
        for name in LEGACY_STYLE_NAMES + LEGACY_STYLE_KEYS:
            self.assertEqual(poster.resolve_poster_style_key(name), "oil_board", name)
            self.assertEqual(
                poster.resolve_poster_style_key_strict(name), "oil_board", name
            )
        self.assertEqual(poster.resolve_poster_style_key("油价牌价"), "oil_board")
        self.assertEqual(poster.resolve_poster_style_key("oil_board"), "oil_board")
        # 未知 / 空值宽松回退默认风格，不报错
        self.assertEqual(poster.resolve_poster_style_key("完全未知风格"), "oil_board")
        self.assertEqual(poster.resolve_poster_style_key(""), "oil_board")
        self.assertEqual(poster.resolve_poster_style_key(None), "oil_board")
        # 严格解析：未知返回空串（自定义模板重名校验依赖这一点）
        self.assertEqual(poster.resolve_poster_style_key_strict("完全未知风格"), "")
        self.assertEqual(poster.resolve_poster_style_key_strict(""), "")
        self.assertEqual(poster.resolve_poster_style_key_strict(None), "")

    def test_default_gen_styles_has_single_entry(self):
        self.assertEqual(len(DEFAULT_GEN_STYLES), 1)
        only = DEFAULT_GEN_STYLES[0]
        self.assertEqual(only["name"], "油价牌价")
        self.assertTrue(only["enabled"])
        self.assertTrue(str(only["prompt"]).strip())

    def test_removed_pillow_and_ai_background_apis_are_gone(self):
        for name in (
            "POSTER_PALETTES",
            "resolve_palette",
            "render_poster",
            "style_supports_ai_background",
            "background_prompt_for_style",
            "_BUILTIN_BG_PROMPTS",
            "NO_TEXT_CLAUSE",
            "style_pillow_palette_key",
        ):
            self.assertFalse(hasattr(poster, name), name)

    def test_normalize_rows_clears_badges_when_show_forecast_false(self):
        fuels = [
            {
                "fuel": "92",
                "label": "92号汽油",
                "price": 7.99,
                "badge": "预测 ↓降约 0.24~0.26",
                "badge_kind": "down",
            },
            {
                "fuel": "95",
                "label": "95号汽油",
                "price": 8.49,
                "badge": "公告 ↑涨约 0.24",
                "badge_kind": "official",
            },
        ]
        off_rows = poster._normalize_rows({"show_forecast": False, "fuels": fuels})
        self.assertEqual(len(off_rows), 2)
        for row in off_rows:
            self.assertEqual(row["badge"], "")
            self.assertEqual(row["badge_kind"], "neutral")
            self.assertIn("fuel", row)
        on_rows = poster._normalize_rows({"show_forecast": True, "fuels": fuels})
        self.assertEqual(on_rows[0]["badge"], "预测 ↓降约 0.24~0.26")
        self.assertEqual(on_rows[0]["badge_kind"], "down")
        self.assertEqual(on_rows[1]["badge"], "公告 ↑涨约 0.24")
        self.assertEqual(on_rows[1]["badge_kind"], "official")
        default_rows = poster._normalize_rows({"fuels": fuels})
        self.assertEqual(default_rows[0]["badge"], "预测 ↓降约 0.24~0.26")

    def test_split_countdown_main(self):
        self.assertEqual(
            poster._split_countdown_main("江苏：距下次调价窗口（12月24日 24时）还有"),
            ("江苏：距下次调价窗口", "（12月24日 24时）还有"),
        )
        self.assertEqual(
            poster._split_countdown_main("距下次调价还有"), ("距下次调价还有", "")
        )
        self.assertEqual(poster._split_countdown_main(""), ("", ""))
        self.assertEqual(poster._split_countdown_main("（无前缀）"), ("（无前缀）", ""))


class OilPosterDataTest(unittest.TestCase):
    def setUp(self):
        self.provider = OilPriceProvider()

    def test_badge_texts_and_kinds(self):
        """涨跌列文案只放数字 / 「搁浅」，箭头与「预测 / 公告」前缀由渲染层推导。"""
        cases = [
            (
                {
                    "tier": "range",
                    "direction": "down",
                    "per_ton_min": -300.0,
                    "per_ton_max": -330.0,
                    "per_liter": {"92": -0.25},
                    "window_date": "2026-12-24",
                },
                "0.24~0.26",
                "down",
                "预测 ↓降约 0.24~0.26",
            ),
            (
                {
                    "tier": "direction",
                    "direction": "up",
                    "per_liter": {"92": 0.24},
                    "window_date": "2026-12-24",
                },
                "",
                "up",
                "预测 ↑涨",
            ),
            (
                {
                    "tier": "range",
                    "direction": "flat",
                    "window_date": "2026-12-24",
                },
                "搁浅",
                "flat",
                "预计搁浅",
            ),
            (
                {
                    "tier": "official",
                    "direction": "down",
                    "per_ton": -290.0,
                    "per_liter": {"92": -0.23},
                    "window_date": "2026-12-24",
                },
                "0.23",
                "down",
                "公告 ↓降约 0.23",
            ),
            (
                {"tier": "direction", "direction": "down", "window_date": "2026-12-24"},
                "",
                "down",
                "预测 ↓降",
            ),
            (
                {"tier": "countdown", "window_date": "2026-12-24"},
                "",
                "neutral",
                "",
            ),
        ]
        for prediction, expected_badge, expected_kind, expected_text in cases:
            meta = _regular_meta(prediction=prediction, fuels=["92"])
            data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
            row = data["fuels"][0]
            # 短标签 + 完整标签
            self.assertEqual(row["label"], "汽油")
            self.assertEqual(row["full_label"], "92 号汽油")
            self.assertEqual(row["badge"], expected_badge)
            self.assertEqual(row["badge_kind"], expected_kind)
            self.assertEqual(row["badge_text"], expected_text)
            self.assertEqual(row["price_text"] if "price_text" in row else "7.99", "7.99")

    def test_diesel_short_label(self):
        meta = _regular_meta(fuels=["0"])
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(data["fuels"][0]["label"], "柴油")
        self.assertEqual(data["fuels"][0]["full_label"], "0 号柴油")

    def test_forecast_enable_false_hides_badges_and_summary(self):
        meta = _regular_meta(forecast_enable=False)
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertFalse(data["forecast_enable"])
        self.assertFalse(data["show_forecast"])
        for row in data["fuels"]:
            self.assertEqual(row["badge"], "")
            self.assertEqual(row["badge_kind"], "neutral")
            self.assertEqual(row["badge_text"], "")
        self.assertEqual(data["forecast_text"], "未开启预测展示")
        # 关闭预测时不出加油建议
        self.assertIsNone(data["advice"])

    def test_in_window_without_summary_and_no_window_date(self):
        prediction = {"tier": "countdown", "window_date": None}
        prices = {"fuels": {"92": {"price": 7.99}}}
        meta = _regular_meta(
            prediction=prediction,
            prices=prices,
            fuels=["92"],
            in_window=True,
        )
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(data["forecast_text"], "当前非调价窗口期，暂无调价预测")
        self.assertEqual(data["countdown"]["text_main"], "下次调价窗口待定")
        self.assertIsNone(data["countdown"]["days"])

    def test_countdown_text_and_days(self):
        meta = _regular_meta()
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(
            data["countdown"]["text_main"],
            "江苏：距下次调价窗口（12月24日 24时）还有",
        )
        self.assertEqual(data["countdown"]["text_sub"], "天")
        self.assertEqual(data["countdown"]["days"], 2)

    def test_countdown_today_text_and_no_days(self):
        meta = _regular_meta()
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
        self.assertEqual(
            data["countdown"]["text_main"],
            "江苏：今天 24 时调价（12月24日）",
        )
        self.assertEqual(data["countdown"]["text_sub"], "")
        self.assertIsNone(data["countdown"]["days"])
        # 窗口日已过：保持默认待定文案
        past = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 25))
        self.assertEqual(past["countdown"]["text_main"], "下次调价窗口待定")
        self.assertIsNone(past["countdown"]["days"])

    def test_empty_prices_gives_empty_fuels(self):
        meta = _regular_meta(prices={"fuels": {}}, fuels=["92"])
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(data["fuels"], [])

    def test_official_effective_day_outside_window_keeps_badges_and_summary(self):
        prediction = {
            "tier": "official",
            "direction": "down",
            "window_date": "2026-12-23",
            "in_window": False,
            "per_ton": -320.0,
            "per_liter": {"92": -0.25, "95": -0.25},
        }
        meta = _regular_meta(
            prediction=prediction,
            in_window=False,
            date_str="2026-12-24",
            fuels=["92", "95"],
        )
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
        self.assertEqual(data["fuels"][0]["badge"], "0.25")
        self.assertEqual(data["fuels"][0]["badge_kind"], "down")
        self.assertEqual(data["fuels"][0]["badge_text"], "公告 ↓降约 0.25")
        self.assertEqual(data["fuels"][1]["badge"], "0.25")
        self.assertEqual(data["fuels"][1]["badge_kind"], "down")
        self.assertEqual(
            data["forecast_text"],
            "官方公告：每吨下调 320 元（12月24日生效）",
        )
        # meta["in_window"] 仍保持 False 语义
        self.assertFalse(data["prediction"]["in_window"])

    def test_non_official_outside_window_hides_badges_and_summary(self):
        cases = (
            (
                "range",
                {
                    "tier": "range",
                    "direction": "down",
                    "window_date": "2026-12-23",
                    "in_window": False,
                    "per_ton": -320.0,
                    "per_liter": {"92": -0.25},
                },
            ),
            (
                "direction",
                {
                    "tier": "direction",
                    "direction": "up",
                    "window_date": "2026-12-23",
                    "in_window": False,
                    "per_liter": {},
                },
            ),
            (
                "countdown",
                {
                    "tier": "countdown",
                    "direction": None,
                    "window_date": "2026-12-23",
                    "in_window": False,
                },
            ),
        )
        for label, prediction in cases:
            meta = _regular_meta(
                prediction=prediction,
                in_window=False,
                date_str="2026-12-24",
                fuels=["92"],
            )
            data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
            self.assertEqual(data["fuels"][0]["badge"], "", label)
            self.assertEqual(data["fuels"][0]["badge_kind"], "neutral", label)
            self.assertEqual(
                data["forecast_text"],
                "当前非调价窗口期，暂无调价预测",
                label,
            )

    def test_poster_data_includes_prediction_subset(self):
        meta = _regular_meta()
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        pred = data["prediction"]
        self.assertEqual(pred["tier"], "range")
        self.assertEqual(pred["direction"], "down")
        self.assertEqual(pred["per_ton"], -315.0)
        self.assertEqual(pred["per_ton_min"], -330.0)
        self.assertEqual(pred["per_ton_max"], -300.0)
        self.assertEqual(pred["per_liter"]["92"], -0.25)
        self.assertEqual(pred["window_date"], "2026-12-24")
        self.assertTrue(pred["in_window"])
        self.assertEqual(pred["days_to_window"], 2)
        empty = self.provider._build_poster_data(
            _regular_meta(prediction={}, in_window=False),
            date_obj=date(2026, 12, 22),
        )
        ep = empty["prediction"]
        self.assertEqual(ep["tier"], "")
        self.assertIsNone(ep["direction"])
        self.assertIsNone(ep["per_ton"])
        self.assertIsNone(ep["per_ton_min"])
        self.assertIsNone(ep["per_ton_max"])
        self.assertEqual(ep["per_liter"], {})
        self.assertIsNone(ep["window_date"])
        self.assertFalse(ep["in_window"])
        self.assertIsNone(ep["days_to_window"])

    def test_forced_push_meta_in_window_overrides_prediction_flag(self):
        prediction = {
            "tier": "range",
            "direction": "down",
            "window_date": "2026-12-24",
            "in_window": False,
            "per_ton": -315.0,
            "per_ton_min": -330.0,
            "per_ton_max": -300.0,
            "per_liter": {"92": -0.25},
        }
        meta = _regular_meta(prediction=prediction, in_window=True)
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        # 强制推送时以 meta.in_window 为准，避免海报没有结论块却仍显示每行涨跌徽章
        self.assertTrue(data["prediction"]["in_window"])
        self.assertEqual(data["fuels"][0]["badge_kind"], "down")
        self.assertTrue(data["fuels"][0]["badge"])
        self.assertNotEqual(data["forecast_text"], "未开启预测展示")

    def test_official_meta_maps_to_announce_kind(self):
        meta = _regular_meta(
            kind="official",
            date_str="2026-12-24",
            in_window=False,
        )
        meta["effective_date"] = "2026-12-25"
        meta["gas_per_ton"] = -320.0
        meta["diesel_per_ton"] = -300.0
        meta["prediction"] = OilPriceProvider._official_prediction_meta(
            window_date=date(2026, 12, 24), gas_per_ton=-320.0
        )
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
        self.assertEqual(data["kind"], "announce")
        self.assertEqual(
            data["forecast_text"],
            "自 12月25日 零时起，汽油每吨下调 320 元，柴油每吨下调 300 元。",
        )
        # 公告不出窗口日历块（模板层仍会按 prediction.window_date 自行推算）
        self.assertEqual(data["countdown"], {"text_main": "", "text_sub": "", "days": None})
        self.assertEqual(data["official"]["effective_date"], "2026-12-25")
        self.assertEqual(data["official"]["gas_per_ton"], -320.0)
        # 公告是既成事实：不受「启用调价预测」开关影响
        meta["forecast_enable"] = False
        off = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
        self.assertEqual(off["kind"], "announce")
        self.assertIn("汽油每吨下调 320 元", off["forecast_text"])

    def test_monthly_meta_maps_to_trend_kind(self):
        meta = {
            "form": "text_then_image",
            "kind": "monthly",
            "province": "江苏",
            "date": "2026-12-01",
            "fuels": ["92"],
            "forecast_enable": True,
            "month": "2026-11",
            "fuel": "92",
            "trend": {
                "year_month": "2026-11",
                "high": 8.12,
                "low": 7.88,
                "start": 8.05,
                "end": 7.91,
                "diff": "降 0.14",
                "direction": "down",
            },
        }
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 1))
        self.assertEqual(data["kind"], "trend")
        self.assertEqual(data["trend"]["year_month"], "2026-11")
        self.assertEqual(data["month"], "2026-11")
        # 月度走势不出窗口日历块
        self.assertEqual(
            data["countdown"], {"text_main": "", "text_sub": "", "days": None}
        )

    def test_window_meta_has_no_fuels_and_carries_source_tail(self):
        meta = _regular_meta(
            kind="window",
            fuels=[],
            prediction={
                "tier": "range",
                "direction": "down",
                "window_date": "2026-12-24",
                "in_window": True,
                "per_ton_min": -330.0,
                "per_ton_max": -300.0,
                "per_liter": {},
                "sources": [{"name": "卓创资讯"}, {"name": "金联创"}, {"name": "卓创资讯"}],
            },
            prices={},
        )
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(data["kind"], "window")
        self.assertEqual(data["fuels"], [])
        self.assertEqual(data["source"], "卓创资讯、金联创")
        self.assertEqual(data["tail"], "以发改委公告为准")

    def test_advice_only_for_daily_with_forecast(self):
        meta = _regular_meta()
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertIsInstance(data["advice"], dict)
        self.assertEqual(data["advice"]["kind"], "down")

        outside = _regular_meta(
            prediction={
                "tier": "range",
                "direction": "down",
                "window_date": "2026-12-23",
                "in_window": False,
                "per_ton_min": -330.0,
                "per_ton_max": -300.0,
                "per_liter": {"92": -0.25},
            },
            in_window=False,
        )
        self.assertIsNone(
            self.provider._build_poster_data(outside, date_obj=date(2026, 12, 24))[
                "advice"
            ]
        )


class OilPosterRenderTest(unittest.IsolatedAsyncioTestCase):
    """_render_oil_poster / render_image：只走 HTML 模板，无 Pillow 兜底、无生图。"""

    def setUp(self):
        patcher = mock.patch.object(
            poster_html, "render_poster_html", new=mock.AsyncMock(return_value=None)
        )
        self.html_render = patcher.start()
        self.addCleanup(patcher.stop)
        ready_patcher = mock.patch.object(htmlshot, "engine_ready", return_value=True)
        self.engine_ready = ready_patcher.start()
        self.addCleanup(ready_patcher.stop)
        # 全链路都不应再触碰生图模型
        imagegen_available = mock.patch(
            "astrbot_plugin_push_hub.hub.imagegen.image_available",
            side_effect=AssertionError("重构后不应再检查生图服务"),
        )
        self.imagegen_available = imagegen_available.start()
        self.addCleanup(imagegen_available.stop)
        imagegen_generate = mock.patch(
            "astrbot_plugin_push_hub.hub.imagegen.generate_image",
            new=mock.AsyncMock(side_effect=AssertionError("重构后不应再调用生图")),
        )
        self.imagegen_generate = imagegen_generate.start()
        self.addCleanup(imagegen_generate.stop)

    @staticmethod
    def _provider_dir(tmp):
        provider_dir = os.path.join(tmp, "provider_data", "oil_price")
        os.makedirs(os.path.join(provider_dir, "posters"), exist_ok=True)
        return provider_dir

    async def test_render_oil_poster_prefers_html_when_html_succeeds(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            posters_dir = os.path.join(provider_dir, "posters")
            html_path = os.path.join(
                posters_dir, "poster_html_2026-12-22_江苏_abcd1234.png"
            )
            with open(html_path, "wb") as handle:
                handle.write(b"html-png")
            html_mock = mock.AsyncMock(return_value=html_path)
            with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=state,
                )
            self.assertEqual(path, html_path)
            html_mock.assert_awaited_once()
            args, kwargs = html_mock.call_args
            data = args[0]
            self.assertEqual(data["province"], "江苏")
            self.assertEqual(data["kind"], "daily")
            self.assertEqual(
                [row["full_label"] for row in data["fuels"]], ["92 号汽油", "95 号汽油"]
            )
            self.assertEqual(kwargs["out_dir"], posters_dir)
            self.assertEqual(kwargs["style_name"], "油价牌价")
            self.assertEqual(kwargs["date_str"], "2026-12-22")
            self.assertEqual(kwargs["data_dir"], provider_dir)
            self.assertEqual(data["history"], [])
            self.imagegen_available.assert_not_called()
            self.imagegen_generate.assert_not_awaited()

    async def test_render_oil_poster_always_uses_single_builtin_style(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            html_mock = mock.AsyncMock(return_value=None)
            with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
                for config, expected_name in (
                    ({"gen_style_mode": "rotate", "gen_styles": []}, "油价牌价"),
                    ({"gen_style_mode": "fixed"}, "油价牌价"),
                    (
                        {
                            "gen_style_mode": "rotate",
                            "gen_styles": [
                                {
                                    "name": "红色促销",
                                    "prompt": "旧风格",
                                    "enabled": True,
                                }
                            ],
                        },
                        "红色促销",
                    ),
                ):
                    await provider._render_oil_poster(
                        _regular_meta(),
                        data_dir=provider_dir,
                        config=config,
                        state=state,
                    )
                    # 配置里没有可用风格时回退内置唯一风格；残留旧风格名原样传给
                    # 渲染层，由 poster_html 宽松解析回 oil_board（不报错）。
                    self.assertEqual(
                        html_mock.await_args.kwargs["style_name"], expected_name
                    )
                    self.assertEqual(
                        poster.resolve_poster_style_key(expected_name), "oil_board"
                    )
            self.assertEqual(state.get("oil_price", "last_style"), "红色促销")

    async def test_render_oil_poster_reuses_meta_poster_style(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            html_mock = mock.AsyncMock(return_value=None)
            meta = _regular_meta()
            meta["poster_style"] = "油价牌价"
            with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
                await provider._render_oil_poster(
                    meta,
                    data_dir=provider_dir,
                    config={
                        "gen_style_mode": "rotate",
                        "gen_styles": [
                            {"name": "油价牌价", "prompt": "内置", "enabled": True},
                            {"name": "我的模板", "prompt": "自定义", "enabled": True},
                        ],
                    },
                    state=state,
                )
            self.assertEqual(html_mock.await_args.kwargs["style_name"], "油价牌价")
            # 复用 meta 里已选风格时不回写 last_style
            self.assertIsNone(state.get("oil_price", "last_style"))

    async def test_render_oil_poster_injects_history_points(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        records = [
            {
                "date": f"2026-12-{day:02d}",
                "fuels": {
                    "92": {"price": 7.5 + day * 0.03},
                    "95": {"price": 8.0 + day * 0.03},
                },
            }
            for day in range(1, 19)
        ]
        records.insert(0, {"date": "", "fuels": {"92": {"price": 9.99}}})
        state.set("oil_price", "history:江苏", records)
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            ok_path = os.path.join(tmp, "ok.png")
            html_mock = mock.AsyncMock(return_value=ok_path)
            with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
                await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=state,
                )
            data = html_mock.call_args.args[0]
            history = data["history"]
            # 只保留最近 14 个有效点（跳过缺日期/非法项），优先取 92 价格
            self.assertEqual(len(history), 14)
            self.assertEqual(history[-1]["date"], "2026-12-18")
            self.assertAlmostEqual(history[-1]["price"], 7.5 + 18 * 0.03, places=3)
            self.assertEqual(history[0]["date"], "2026-12-05")
            self.assertNotIn("2026-12-01", [p["date"] for p in history])

    async def test_render_oil_poster_history_falls_back_to_first_fuel(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        state.set(
            "oil_price",
            "history:江苏",
            [
                {
                    "date": "2026-12-20",
                    "fuels": {"95": {"price": 8.42}, "0": {"price": 7.6}},
                },
                {
                    "date": "2026-12-21",
                    "fuels": {"95": {"price": 8.49}, "0": {"price": 7.65}},
                },
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            ok_path = os.path.join(tmp, "ok.png")
            with open(ok_path, "wb") as handle:
                handle.write(b"png")
            html_mock = mock.AsyncMock(return_value=ok_path)
            with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
                await provider._render_oil_poster(
                    _regular_meta(fuels=["95", "0"]),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=state,
                )
            data = html_mock.call_args.args[0]
            self.assertEqual(
                data["history"],
                [
                    {"date": "2026-12-20", "price": 8.42},
                    {"date": "2026-12-21", "price": 8.49},
                ],
            )

    async def test_render_oil_poster_history_read_failure_is_safe(self):
        provider = OilPriceProvider(context=SimpleNamespace())

        class BrokenHistoryState(FakeState):
            def get(self, provider_id, key, default=None):
                if str(key).startswith("history:"):
                    raise RuntimeError("state boom")
                return super().get(provider_id, key, default)

        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            ok_path = os.path.join(tmp, "ok.png")
            with open(ok_path, "wb") as handle:
                handle.write(b"png")
            html_mock = mock.AsyncMock(return_value=ok_path)
            with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=BrokenHistoryState(),
                )
            self.assertEqual(path, ok_path)
            self.assertEqual(html_mock.call_args.args[0]["history"], [])

    async def test_render_oil_poster_returns_none_when_engine_not_ready(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            with (
                mock.patch.object(htmlshot, "engine_ready", return_value=False),
                mock.patch.object(
                    poster_html,
                    "render_poster_html",
                    new=mock.AsyncMock(
                        side_effect=AssertionError("引擎未就绪不应调用 HTML")
                    ),
                ) as html_mock,
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=state,
                )
            html_mock.assert_not_awaited()
            # 无 Pillow 兜底：引擎不可用就只发文字
            self.assertIsNone(path)

    async def test_render_oil_poster_engine_ready_error_returns_none(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            with (
                mock.patch.object(
                    htmlshot, "engine_ready", side_effect=RuntimeError("boom")
                ),
                mock.patch.object(
                    poster_html,
                    "render_poster_html",
                    new=mock.AsyncMock(
                        side_effect=AssertionError("引擎检查异常不应调用 HTML")
                    ),
                ) as html_mock,
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=state,
                )
            html_mock.assert_not_awaited()
            self.assertIsNone(path)

    async def test_render_oil_poster_html_exception_returns_none(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            html_mock = mock.AsyncMock(side_effect=RuntimeError("chromium crashed"))
            with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=state,
                )
            html_mock.assert_awaited_once()
            self.assertIsNone(path)

    async def test_render_oil_poster_html_none_or_missing_file_returns_none(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            # HTML 渲染返回 None
            self.assertIsNone(
                await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    state=state,
                )
            )
            self.html_render.assert_awaited_once()
            # 返回不存在的路径
            with mock.patch.object(
                poster_html,
                "render_poster_html",
                new=mock.AsyncMock(return_value=os.path.join(tmp, "nope.png")),
            ):
                self.assertIsNone(
                    await provider._render_oil_poster(
                        _regular_meta(),
                        data_dir=provider_dir,
                        config={"gen_style_mode": "fixed"},
                        state=state,
                    )
                )

    async def test_render_image_returns_file_and_respects_form(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            posters_dir = os.path.join(provider_dir, "posters")
            html_path = os.path.join(posters_dir, "poster_html_x.png")
            ctx = SimpleNamespace(
                config={"gen_style_mode": "fixed"},
                state=state,
                data_dir=provider_dir,
            )
            content = Content(
                provider_id="oil_price",
                content_key="k",
                date="2026-12-22",
                text="text",
                meta=_regular_meta(date_str=""),
            )
            async def write_png(*args, **kwargs):
                with open(html_path, "wb") as handle:
                    handle.write(b"png")
                return html_path

            with mock.patch.object(
                poster_html,
                "render_poster_html",
                new=mock.AsyncMock(side_effect=write_png),
            ):
                path = await provider.render_image(content, ctx)
            self.assertEqual(path, html_path)
            self.assertEqual(state.get("oil_price", "last_style"), "油价牌价")
            self.assertEqual(content.meta["poster_style"], "油价牌价")

            # text_only：不渲染
            content.meta = dict(_regular_meta(), form="text_only")
            self.assertIsNone(await provider.render_image(content, ctx))
            # 缺 form：不渲染
            content.meta = {k: v for k, v in _regular_meta().items() if k != "form"}
            self.assertIsNone(await provider.render_image(content, ctx))
            # 未知 kind（window 由命令路径自己出图）：不渲染
            content.meta = dict(_regular_meta(), kind="window")
            self.assertIsNone(await provider.render_image(content, ctx))

    async def test_render_image_allows_regular_official_and_monthly(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = self._provider_dir(tmp)
            ctx = SimpleNamespace(
                config={"gen_style_mode": "fixed"},
                state=state,
                data_dir=provider_dir,
            )
            render = mock.AsyncMock(return_value=None)
            with mock.patch.object(poster_html, "render_poster_html", new=render):
                for kind in ("regular", "official", "monthly"):
                    content = Content(
                        provider_id="oil_price",
                        content_key="k",
                        date="2026-12-22",
                        text="text",
                        meta=dict(_regular_meta(), kind=kind),
                    )
                    await provider.render_image(content, ctx)
            self.assertEqual(render.await_count, 3)
            kinds = [
                call.args[0]["kind"] for call in render.await_args_list
            ]
            self.assertEqual(kinds, ["daily", "announce", "trend"])

    async def test_render_image_exception_returns_none(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        content = Content(
            provider_id="oil_price",
            content_key="k",
            date="2026-12-22",
            text="text",
            meta=_regular_meta(),
        )
        with mock.patch.object(
            provider,
            "_render_oil_poster",
            new=mock.AsyncMock(side_effect=RuntimeError("boom")),
        ):
            self.assertIsNone(
                await provider.render_image(
                    content, SimpleNamespace(config={}, state=None, data_dir="")
                )
            )


class PosterCacheCleanupTest(unittest.TestCase):
    def test_cleanup_removes_old_and_excess_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = os.path.join(tmp, "poster_2020-01-01_甲_aaaaaaaa.png")
            keep_path = os.path.join(tmp, "poster_html_2026-12-22_乙_bbbbbbbb.png")
            other_path = os.path.join(tmp, "custom_keep.png")
            for path in (old_path, keep_path, other_path):
                with open(path, "wb") as handle:
                    handle.write(b"x")
            old_time = time.time() - 40 * 86400
            os.utime(old_path, (old_time, old_time))
            removed = poster.cleanup_poster_cache(tmp, keep_days=30, max_files=1)
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.isfile(old_path))
            self.assertTrue(os.path.isfile(keep_path))
            # 非海报缓存前缀文件不受影响
            self.assertTrue(os.path.isfile(other_path))

            extras = [
                os.path.join(tmp, f"poster_2026-12-2{index}_丙_cccccccc.png")
                for index in (1, 2, 3)
            ]
            now = time.time()
            for index, path in enumerate(extras):
                with open(path, "wb") as handle:
                    handle.write(b"y")
                stamp = now + 10 * (index + 1)
                os.utime(path, (stamp, stamp))
            removed2 = poster.cleanup_poster_cache(tmp, keep_days=365, max_files=2)
            remaining = sorted(
                name for name in os.listdir(tmp) if name.startswith("poster_")
            )
            self.assertEqual(len(remaining), 2)
            self.assertGreaterEqual(removed2, 2)
            self.assertTrue(os.path.isfile(other_path))
            self.assertFalse(os.path.isfile(keep_path))


if __name__ == "__main__":
    unittest.main()
