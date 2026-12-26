import unittest
from datetime import date
from unittest import mock

from astrbot_plugin_push_hub.hub.provider import BuildContext, ProviderError
from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider, sources
from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    FuelQuote,
    ProvincePrices,
    SourceError,
)

WINDOW = date(2026, 12, 24)


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


def make_prices():
    return ProvincePrices(
        fuels={
            "92": FuelQuote(7.99, 7.75, 0.24, 3.2),
            "95": FuelQuote(8.49, 8.25, 0.24, 3.0),
            "0": FuelQuote(7.65, 7.41, 0.24, 3.2),
        },
        before_change_time="2026-12-10 24时",
        next_change_time="20261225",
    )


def outside_prediction():
    return Prediction(
        tier="countdown",
        source="inst",
        window_date=WINDOW,
        in_window=False,
        days_to_window=6,
    )


def window_prediction():
    return Prediction(
        tier="range",
        source="inst",
        window_date=WINDOW,
        workday_n=9,
        direction="down",
        per_ton=-315.0,
        per_ton_min=-330.0,
        per_ton_max=-300.0,
        per_liter={"92": -0.25, "95": -0.25, "0": -0.27},
        sources=[{"name": "金联创", "rate": -6.59, "per_ton": -330, "verified": True}],
        in_window=True,
        days_to_window=2,
    )


def official_effective_prediction():
    # 生效当天：window_date = 生效日 - 1（昨天），in_window=False / days_to_window=-1
    return Prediction(
        tier="official",
        source="official",
        window_date=date(2026, 12, 23),
        direction="down",
        per_ton=-320.0,
        per_liter={"92": -0.25, "95": -0.25, "0": -0.27},
        in_window=False,
        days_to_window=-1,
    )


def make_ctx(**overrides):
    params = {
        "kind": "regular",
        "province": "江苏",
        "fuels": ["92", "95", "0"],
        "send_mode": "both",
    }
    data = dict(
        params=params,
        date="2026-12-18",
        config={"app_key": "k", "inst_sources": ["bendibao", "sci99", "jlc"]},
        state=FakeState(),
    )
    data.update(overrides)
    return BuildContext(**data)


class OilBuildRegularTest(unittest.IsolatedAsyncioTestCase):
    async def test_build_passes_ctx_date_as_forecast_now(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-18")
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
        ) as run:
            await provider.build(ctx)
        now = run.await_args.kwargs["now"]
        self.assertEqual(now.date(), date(2026, 12, 18))

    async def test_regular_outside_window(self):
        """非窗口期同样出海报：form 由 send_mode 决定，不再看窗口期。"""
        provider = OilPriceProvider()
        ctx = make_ctx()
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(outside_prediction(), make_prices())),
        ) as mocked:
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.provider_id, "oil_price")
        self.assertEqual(content.date, "2026-12-18")
        # 内容键不再含「展示预测」维度
        self.assertEqual(content.content_key, "oil:regular:2026-12-18:江苏:0+92+95")
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertEqual(content.meta["send_mode"], "both")
        self.assertEqual(content.meta["kind"], "regular")
        self.assertEqual(content.meta["province"], "江苏")
        self.assertEqual(content.meta["fuels"], ["92", "95", "0"])
        self.assertFalse(content.meta["forced"])
        self.assertFalse(content.meta["in_window"])
        self.assertTrue(content.meta["forecast_enable"])
        self.assertEqual(content.meta["prediction"]["tier"], "countdown")
        self.assertEqual(content.meta["province_prices"]["window_date"], "2026-12-24")
        self.assertEqual(content.meta["province_prices"]["fuels"]["92"]["price"], 7.99)
        self.assertEqual(
            content.text,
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
        mocked.assert_awaited_once()

    async def test_regular_in_window_uses_forecast_template(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-22")
        ctx.params = {**ctx.params, "fuels": ["92"]}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.content_key, "oil:regular:2026-12-22:江苏:92")
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertTrue(content.meta["in_window"])
        self.assertIn("92 号汽油：7.99 元/升（预测 ↓降约 0.24~0.26）", content.text)
        self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", content.text)
        self.assertIn("📅 距下次调价窗口（12 月 24 日 24 时）还有 2 天", content.text)

    async def test_regular_official_effective_day_still_uses_image_form(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-24")
        ctx.params = {**ctx.params, "fuels": ["92"]}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(
                return_value=(official_effective_prediction(), make_prices())
            ),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["form"], "text_then_image")
        # meta["in_window"] 保持原语义，不因官方档伪造为 True
        self.assertFalse(content.meta["in_window"])
        self.assertEqual(content.meta["prediction"]["tier"], "official")
        self.assertIn("92 号汽油：7.99 元/升（公告 ↓降约 0.25）", content.text)
        self.assertIn("⚡ 官方公告：每吨下调 320 元（12月24日生效）", content.text)
        self.assertNotIn("📅", content.text)
        data = provider._build_poster_data(content.meta, date_obj=date(2026, 12, 24))
        self.assertEqual(data["fuels"][0]["badge"], "0.25")
        self.assertEqual(data["fuels"][0]["badge_kind"], "down")
        self.assertEqual(data["fuels"][0]["badge_text"], "公告 ↓降约 0.25")
        self.assertEqual(data["forecast_text"], "官方公告：每吨下调 320 元（12月24日生效）")

    async def test_regular_official_effective_day_send_mode_text_stays_text_only(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-24")
        ctx.params = {**ctx.params, "fuels": ["92"], "send_mode": "text"}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(
                return_value=(official_effective_prediction(), make_prices())
            ),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["form"], "text_only")
        self.assertEqual(content.meta["send_mode"], "text")
        self.assertFalse(content.meta["in_window"])
        self.assertIn("⚡ 官方公告：每吨下调 320 元（12月24日生效）", content.text)

    async def test_regular_outside_window_non_official_still_uses_image_form(self):
        """非窗口期 + 非官方档：现在也出海报（send_mode 决定形态）。"""
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-18")
        ctx.params = {**ctx.params, "fuels": ["92"]}
        pred = window_prediction()
        pred.in_window = False
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(pred, make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertFalse(content.meta["in_window"])
        self.assertNotIn("预测", content.text)
        self.assertNotIn("⚡", content.text)

    async def test_regular_send_mode_image_uses_image_only_form(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-22")
        ctx.params = {**ctx.params, "fuels": ["92"], "send_mode": "image"}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["form"], "image_only")
        self.assertEqual(content.meta["send_mode"], "image")

    async def test_regular_send_mode_missing_or_invalid_falls_back_to_both(self):
        provider = OilPriceProvider()
        for send_mode in (None, "", "bogus"):
            ctx = make_ctx(date="2026-12-22")
            params = {**ctx.params, "fuels": ["92"]}
            if send_mode is None:
                params.pop("send_mode")
            else:
                params["send_mode"] = send_mode
            ctx.params = params
            with mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
            ):
                content = await provider.build(ctx)
            self.assertEqual(content.meta["form"], "text_then_image", send_mode)
            self.assertEqual(content.meta["send_mode"], "both", send_mode)

    async def test_regular_forced_uses_forecast_key_and_template(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-18")
        ctx.forced = True
        ctx.params = {**ctx.params, "fuels": ["92", "95"]}
        pred = window_prediction()
        pred.in_window = False
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(pred, make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertTrue(content.meta["forced"])
        self.assertEqual(content.content_key, "oil:forecast:2026-12-18:江苏:92+95")
        self.assertIn("⚡", content.text)
        self.assertIn("（预测 ↓降约 0.24~0.26）", content.text)

    async def test_build_prompt_returns_none_for_deterministic_poster(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-22")
        ctx.params = {**ctx.params, "fuels": ["92"]}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["form"], "text_then_image")
        # 不再向公共生图提交整张海报提示词
        self.assertIsNone(provider.build_prompt(content, ctx))
        data = provider._build_poster_data(content.meta, date_obj=date(2026, 12, 22))
        self.assertEqual(data["province"], "江苏")
        self.assertEqual(data["date"], "2026-12-22")
        self.assertEqual(data["kind"], "daily")
        self.assertEqual(data["fuels"][0]["label"], "汽油")
        self.assertEqual(data["fuels"][0]["full_label"], "92 号汽油")
        self.assertEqual(data["fuels"][0]["price"], 7.99)
        self.assertEqual(data["fuels"][0]["badge"], "0.24~0.26")
        self.assertEqual(data["fuels"][0]["badge_kind"], "down")
        self.assertIn("预计每吨下调约", data["forecast_text"])
        self.assertEqual(data["countdown"]["days"], 2)
        self.assertEqual(
            data["countdown"]["text_main"],
            "江苏：距下次调价窗口（12月24日 24时）还有",
        )

    async def test_build_prompt_none_even_with_custom_style(self):
        provider = OilPriceProvider()
        ctx = make_ctx(
            date="2026-12-22",
            config={
                "app_key": "k",
                "inst_sources": ["bendibao", "sci99", "jlc"],
                "gen_styles": [
                    {
                        "name": "极简白",
                        "prompt": "极简白风格、纯白背景、细线卡片",
                        "enabled": True,
                    }
                ],
                "gen_style_mode": "fixed",
            },
        )
        ctx.params = {**ctx.params, "fuels": ["92"]}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNone(provider.build_prompt(content, ctx))

    async def test_regular_in_window_send_mode_text_forces_text_only(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-22")
        ctx.params = {**ctx.params, "fuels": ["92"], "send_mode": "text"}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["form"], "text_only")
        # 确定性海报链路不再产出整张 AI 提示词
        self.assertIsNone(provider.build_prompt(content, ctx))

    async def test_regular_forecast_enable_false(self):
        """预测展示改读内容源配置 forecast_enable（订阅参数 show_forecast 已下线）。"""
        provider = OilPriceProvider()
        ctx = make_ctx(
            date="2026-12-22",
            config={
                "app_key": "k",
                "inst_sources": ["bendibao", "sci99", "jlc"],
                "forecast_enable": False,
            },
        )
        ctx.params = {**ctx.params, "fuels": ["92"]}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        # 内容键不再随预测开关变化
        self.assertEqual(content.content_key, "oil:regular:2026-12-22:江苏:92")
        self.assertFalse(content.meta["forecast_enable"])
        self.assertNotIn("预测", content.text)
        self.assertNotIn("⚡", content.text)
        data = provider._build_poster_data(content.meta, date_obj=date(2026, 12, 22))
        self.assertFalse(data["forecast_enable"])
        self.assertFalse(data["show_forecast"])
        self.assertEqual(data["fuels"][0]["badge"], "")
        self.assertEqual(data["forecast_text"], "未开启预测展示")
        self.assertIsNone(data["advice"])

    async def test_regular_showapi_failure_returns_none_and_sets_health_error(self):
        provider = OilPriceProvider(
            context={"app_key": "k", "inst_sources": ["bendibao", "sci99", "jlc"]}
        )
        self.assertTrue(provider.health().ready)
        ctx = make_ctx(state=FakeState())
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(outside_prediction(), None)),
            ),
            mock.patch.object(
                sources,
                "fetch_showapi_province",
                side_effect=SourceError("showapi down"),
            ),
        ):
            content = await provider.build(ctx)
        self.assertIsNone(content)
        health = provider.health()
        self.assertFalse(health.ready)
        self.assertIn("showapi down", health.detail)

    async def test_regular_missing_app_key_returns_none(self):
        provider = OilPriceProvider()
        ctx = make_ctx(config={}, state=FakeState())
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(outside_prediction(), None)),
        ):
            content = await provider.build(ctx)
        self.assertIsNone(content)
        self.assertEqual(provider._last_error, "缺少行情接口密钥")

    async def test_regular_returns_prices_when_forecast_omits_them(self):
        provider = OilPriceProvider(
            context={"app_key": "k", "inst_sources": ["bendibao", "sci99", "jlc"]}
        )
        ctx = make_ctx(date="2026-12-18")
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(outside_prediction(), None)),
            ),
            mock.patch.object(
                sources, "fetch_showapi_province", return_value=make_prices()
            ) as fetch,
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        fetch.assert_called_once_with("k", "江苏")
        self.assertIn("92 号汽油：7.99 元/升", content.text)

    async def test_regular_forecast_exception_raises_provider_error(self):
        provider = OilPriceProvider(
            context={"app_key": "k", "inst_sources": ["bendibao", "sci99", "jlc"]}
        )
        ctx = make_ctx()
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(side_effect=RuntimeError("boom")),
        ):
            with self.assertRaises(ProviderError):
                await provider.build(ctx)
        self.assertIn("boom", provider.health().detail)


class OilBuildOtherKindsTest(unittest.IsolatedAsyncioTestCase):
    async def test_official_returns_none(self):
        provider = OilPriceProvider()
        ctx = make_ctx(params={"kind": "official", "province": "江苏"})
        self.assertIsNone(await provider.build(ctx))

    async def test_unknown_kind_returns_none(self):
        provider = OilPriceProvider()
        for kind in ("", "weird"):
            ctx = make_ctx(params={"kind": kind})
            self.assertIsNone(await provider.build(ctx))
        self.assertIsNone(await provider.build(make_ctx(params={})))

    async def test_monthly_non_first_day_returns_none(self):
        provider = OilPriceProvider()
        ctx = make_ctx(
            date="2026-12-22",
            params={"kind": "monthly", "province": "江苏"},
            config={"app_key": ""},
        )
        self.assertIsNone(await provider.build(ctx))

    async def test_monthly_first_day_reports_previous_december(self):
        state = FakeState()
        state.set(
            "oil_price",
            "history:江苏",
            [
                {"date": "2026-12-01", "fuels": {"92": {"price": 7.99}}},
                {"date": "2026-12-15", "fuels": {"92": {"price": 7.85}}},
                {"date": "2027-01-01", "fuels": {"92": {"price": 8.10}}},
            ],
        )
        provider = OilPriceProvider()
        ctx = make_ctx(
            date="2027-01-01",
            params={"kind": "monthly", "province": "江苏", "fuels": ["92"]},
            state=state,
            config={"app_key": ""},
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.charts.render_monthly_chart",
            side_effect=AssertionError("月度走势已改走新模板走势块，不再出折线图"),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.content_key, "oil:monthly:2026-12:江苏:92")
        self.assertEqual(content.date, "2027-01-01")
        # 月度走势同样按 send_mode 出形态（缺省 both → 文字 + 海报）
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertEqual(content.meta["send_mode"], "both")
        self.assertEqual(content.meta["kind"], "monthly")
        self.assertEqual(content.meta["month"], "2026-12")
        self.assertEqual(content.meta["fuel"], "92")
        trend = content.meta["trend"]
        self.assertEqual(trend["year_month"], "2026-12")
        self.assertEqual(trend["high"], 7.99)
        self.assertEqual(trend["low"], 7.85)
        self.assertEqual(trend["start"], 7.99)
        self.assertEqual(trend["end"], 7.85)
        self.assertEqual(trend["direction"], "down")
        self.assertEqual(trend["diff_text"], "跌 0.14")
        # 海报数据走新模板的走势块
        data = provider._build_poster_data(content.meta, date_obj=date(2027, 1, 1))
        self.assertEqual(data["kind"], "trend")
        self.assertEqual(data["trend"], trend)
        self.assertEqual(
            content.text,
            "江苏油价月度走势（2026-12）\n"
            "最高 7.99 元/升｜最低 7.85 元/升｜月初 7.99 → 月末 7.85（跌 0.14）",
        )

    async def test_monthly_send_mode_text_stays_text_only(self):
        state = FakeState()
        state.set(
            "oil_price",
            "history:江苏",
            [
                {"date": "2026-12-01", "fuels": {"92": {"price": 7.99}}},
                {"date": "2026-12-15", "fuels": {"92": {"price": 7.85}}},
            ],
        )
        provider = OilPriceProvider()
        ctx = make_ctx(
            date="2027-01-01",
            params={
                "kind": "monthly",
                "province": "江苏",
                "fuels": ["92"],
                "send_mode": "text",
            },
            state=state,
            config={"app_key": ""},
        )
        content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["form"], "text_only")
        self.assertEqual(content.meta["send_mode"], "text")

    async def test_monthly_first_day_reports_previous_month(self):
        state = FakeState()
        state.set(
            "oil_price",
            "history:江苏",
            [
                {"date": "2026-07-01", "fuels": {"92": {"price": 7.50}}},
                {"date": "2026-07-20", "fuels": {"92": {"price": 7.70}}},
                {"date": "2026-08-01", "fuels": {"92": {"price": 7.90}}},
            ],
        )
        provider = OilPriceProvider()
        ctx = make_ctx(
            date="2026-08-01",
            params={"kind": "monthly", "province": "江苏", "fuels": ["92"]},
            state=state,
            config={"app_key": ""},
        )
        content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.content_key, "oil:monthly:2026-07:江苏:92")
        self.assertEqual(content.meta["month"], "2026-07")
        self.assertIn("江苏油价月度走势（2026-07）", content.text)
        self.assertIn("最高 7.70 元/升", content.text)
        self.assertIn("最低 7.50 元/升", content.text)
        self.assertNotIn("7.90", content.text)

    async def test_monthly_only_refreshes_history_and_gets_previous_month_data(self):
        state = FakeState()
        provider = OilPriceProvider()
        params = {"kind": "monthly", "province": "江苏", "fuels": ["92"]}
        responses = [
            ProvincePrices(fuels={"92": FuelQuote(7.60)}),
            ProvincePrices(fuels={"92": FuelQuote(7.80)}),
            ProvincePrices(fuels={"92": FuelQuote(7.95)}),
        ]
        with mock.patch.object(
            sources, "fetch_showapi_province", side_effect=responses
        ) as fetch_mock:
            for day in ("2026-12-30", "2026-12-31"):
                ctx = make_ctx(
                    date=day,
                    params=params,
                    state=state,
                    config={"app_key": "k"},
                )
                self.assertIsNone(await provider.build(ctx))
            history = state.get("oil_price", "history:江苏")
            self.assertEqual(
                [item["date"] for item in history],
                ["2026-12-30", "2026-12-31"],
            )
            ctx = make_ctx(
                date="2027-01-01",
                params=params,
                state=state,
                config={"app_key": "k"},
            )
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(fetch_mock.call_count, 3)
        self.assertEqual(content.content_key, "oil:monthly:2026-12:江苏:92")
        self.assertIn("江苏油价月度走势（2026-12）", content.text)
        self.assertIn("最高 7.80 元/升", content.text)
        self.assertIn("最低 7.60 元/升", content.text)
        self.assertNotIn("7.95", content.text)
        history = state.get("oil_price", "history:江苏")
        self.assertEqual(history[-1]["date"], "2027-01-01")

    async def test_monthly_insufficient_history_keeps_fallback_without_error(self):
        provider = OilPriceProvider()
        params = {"kind": "monthly", "province": "江苏", "fuels": ["92"]}
        # 只有当月数据（上月为空）→ 现有占位文案
        empty_prev = FakeState()
        empty_prev.set(
            "oil_price",
            "history:江苏",
            [{"date": "2027-01-01", "fuels": {"92": {"price": 7.99}}}],
        )
        ctx = make_ctx(
            date="2027-01-01",
            params=params,
            state=empty_prev,
            config={"app_key": "k"},
        )
        with (
            mock.patch.object(
                sources, "fetch_showapi_province", side_effect=SourceError("down")
            ),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.text, "暂无历史价格数据")
        self.assertEqual(content.content_key, "oil:monthly:2026-12:江苏:92")
        # 上月仅 1 个点 → 保持现有单点降级文案，不抛异常
        single = FakeState()
        single.set(
            "oil_price",
            "history:江苏",
            [{"date": "2026-12-15", "fuels": {"92": {"price": 7.85}}}],
        )
        ctx = make_ctx(
            date="2027-01-01",
            params=params,
            state=single,
            config={"app_key": "k"},
        )
        with (
            mock.patch.object(
                sources, "fetch_showapi_province", side_effect=SourceError("down")
            ),
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertIn("江苏油价月度走势（2026-12）", content.text)
        self.assertIn("最高 7.85 元/升｜最低 7.85 元/升", content.text)

    async def test_monthly_without_history_returns_placeholder(self):
        provider = OilPriceProvider()
        ctx = make_ctx(
            date="2027-01-01",
            params={"kind": "monthly", "province": "江苏", "fuels": ["92"]},
            state=None,
        )
        with mock.patch.object(
            sources, "fetch_showapi_province", side_effect=SourceError("down")
        ):
            content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.text, "暂无历史价格数据")
        self.assertEqual(content.content_key, "oil:monthly:2026-12:江苏:92")


if __name__ == "__main__":
    unittest.main()
