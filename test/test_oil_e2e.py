import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database, now_iso
from astrbot_plugin_push_hub.hub.delivery import DeliveryService
from astrbot_plugin_push_hub.hub.models import SendResult
from astrbot_plugin_push_hub.hub.provider import BuildContext, ProviderRegistry
from astrbot_plugin_push_hub.hub.render import Renderer
from astrbot_plugin_push_hub.hub.scheduler import Scheduler
from astrbot_plugin_push_hub.hub.state import ProviderState
from astrbot_plugin_push_hub.hub.transports import TransportRegistry
from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider, sources
from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    FuelQuote,
    OfficialAdjustment,
    ProvincePrices,
)

_HTML_POSTER_PATCHER = None


def setUpModule():
    # 本文件验证确定性海报与 Pillow 回退链路：统一禁用 HTML 截图
    global _HTML_POSTER_PATCHER
    _HTML_POSTER_PATCHER = mock.patch(
        "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
        new=mock.AsyncMock(return_value=None),
    )
    _HTML_POSTER_PATCHER.start()


def tearDownModule():
    if _HTML_POSTER_PATCHER is not None:
        _HTML_POSTER_PATCHER.stop()


HAS_PILLOW = importlib.util.find_spec("PIL") is not None
GROUP_UMO = "telegram:GroupMessage:1001"
WINDOW = date(2026, 12, 24)
REGULAR_PARAMS = {
    "kind": "regular",
    "province": "江苏",
    "fuels": ["92"],
    "show_forecast": True,
}


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


def make_prefs(**overrides):
    hub = {
        "quiet_hours": "off",
        "daily_delivery_limit": 20,
        "retry_max": 3,
        "catch_up_minutes": 120,
        "blocked_targets": [],
    }
    hub.update(overrides)
    return Prefs({"hub": hub})


def make_db():
    db = Database(":memory:")
    db.migrate()
    return db


def add_subscription(db, umo=GROUP_UMO, *, status="active"):
    ts = now_iso()
    cursor = db.execute(
        "INSERT INTO subscriptions "
        "(target_kind, identity, umo, scope, display_name, status, created_by, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("umo", umo, umo, "group", "测试", status, "owner", ts, ts),
    )
    return cursor.lastrowid


def add_item(
    db,
    subscription_id,
    *,
    provider_id="oil_price",
    params=None,
    params_key="k1",
    frequency="daily",
    weekdays=None,
    time_hhmm="09:00",
):
    ts = now_iso()
    cursor = db.execute(
        "INSERT INTO subscription_items "
        "(subscription_id, provider_id, params_json, params_key, frequency, "
        "weekdays_json, time_hhmm, enabled, visibility, owner_sender_id, "
        "cancelled_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'group', NULL, NULL, ?, ?)",
        (
            subscription_id,
            provider_id,
            json.dumps(params or {}, ensure_ascii=False),
            params_key,
            frequency,
            json.dumps(weekdays or []),
            time_hhmm,
            ts,
            ts,
        ),
    )
    return cursor.lastrowid


def log_rows(db):
    return [dict(row) for row in db.query("SELECT * FROM delivery_log ORDER BY id")]


class RecordingTransport:
    target_kinds = frozenset({"umo"})
    supports_image = True
    max_text_len = 4000

    def __init__(self):
        self.calls = []

    async def send_text(self, target, text):
        self.calls.append(("text", target.umo, text))
        return SendResult(True)

    async def send_image(self, target, image_path, caption=""):
        self.calls.append(("image", target.umo, image_path, caption))
        return SendResult(True)


def make_scheduler(db, provider, *, config=None, data_dir=""):
    registry = ProviderRegistry()
    registry.register(provider)
    transport = RecordingTransport()
    transport_registry = TransportRegistry()
    transport_registry.register(transport)
    prefs = make_prefs()
    delivery = DeliveryService(transport_registry, prefs=prefs, db=db)
    scheduler = Scheduler(
        db=db,
        registry=registry,
        prefs=prefs,
        config=config,
        delivery=delivery,
        data_dir=data_dir,
    )
    return scheduler, transport


def make_prices():
    return ProvincePrices(
        fuels={
            "92": FuelQuote(7.99, 7.75, 0.24, 3.2),
            "95": FuelQuote(8.49),
            "0": FuelQuote(7.65),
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


def window_prediction(days=2):
    return Prediction(
        tier="range",
        source="inst",
        window_date=WINDOW,
        workday_n=9,
        direction="down",
        per_ton=-315.0,
        per_ton_min=-330.0,
        per_ton_max=-300.0,
        per_liter={"92": -0.25},
        sources=[{"name": "金联创", "rate": -6.59, "per_ton": -330, "verified": True}],
        in_window=True,
        days_to_window=days,
    )


def seed_window_cache(db, day, window=WINDOW):
    ProviderState(db).set(
        "oil_price",
        f"window_cache:{day.isoformat()}",
        {"window_date": window.isoformat()},
    )


class OilE2ESchedulerTest(unittest.IsolatedAsyncioTestCase):
    async def test_outside_window_regular_has_no_forecast_and_no_resend(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 18, 9, 0, 30)
        add_item(db, sub_id, params=REGULAR_PARAMS, time_hhmm="09:00")
        seed_window_cache(db, now.date())
        provider = OilPriceProvider()
        config = {"providers": {"oil_price": {"event_poll_seconds": 60}}}
        scheduler, transport = make_scheduler(db, provider, config=config)
        with (
            mock.patch.object(sources, "fetch_official_adjustments", return_value=[]),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(outside_prediction(), make_prices())),
            ),
        ):
            summary = await scheduler.tick(now)
            self.assertEqual(summary["sent"], 1, summary)
            self.assertEqual(len(transport.calls), 1)
            kind, _umo, text = transport.calls[0]
            self.assertEqual(kind, "text")
            self.assertIn("🛢️ 江苏油价（12-18）", text)
            self.assertIn("92 号汽油：7.99 元/升", text)
            self.assertIn("📅 距下次调价窗口（12 月 24 日 24 时）还有 6 天", text)
            self.assertNotIn("预测", text)
            self.assertNotIn("⚡", text)
            rows = log_rows(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["content_key"], "oil:regular:2026-12-18:江苏:92:1")
            self.assertEqual(rows[0]["status"], "sent")

            again = await scheduler.tick(now + timedelta(seconds=30))
            self.assertEqual(again["sent"], 0, again)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(log_rows(db)), 1)

    async def test_inside_window_regular_has_forecast_suffix_and_summary(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 22, 9, 0, 30)
        add_item(db, sub_id, params=REGULAR_PARAMS, time_hhmm="09:00")
        seed_window_cache(db, now.date())
        provider = OilPriceProvider()
        config = {"providers": {"oil_price": {"event_poll_seconds": 60}}}
        scheduler, transport = make_scheduler(db, provider, config=config)
        with (
            mock.patch.object(sources, "fetch_official_adjustments", return_value=[]),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(window_prediction(days=2), make_prices())),
            ),
        ):
            summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 1, summary)
        text_calls = [call for call in transport.calls if call[0] == "text"]
        self.assertEqual(len(text_calls), 1)
        text = text_calls[0][2]
        self.assertIn("92 号汽油：7.99 元/升（预测 ↓降约 0.24~0.26）", text)
        self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", text)
        self.assertIn("📅 距下次调价窗口（12 月 24 日 24 时）还有 2 天", text)
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content_key"], "oil:regular:2026-12-22:江苏:92:1")

    async def test_official_event_announcement_and_dedup(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 23, 10, 0)
        add_item(
            db,
            sub_id,
            params={
                "kind": "official",
                "province": "江苏",
                "fuels": ["92"],
                "show_forecast": True,
            },
            frequency="event",
        )
        provider = OilPriceProvider()
        config = {"providers": {"oil_price": {"event_poll_seconds": 60}}}
        scheduler, transport = make_scheduler(db, provider, config=config)
        records = [OfficialAdjustment(date(2026, 12, 24), -315.0, -305.0)]
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=records
        ) as fetch:
            summary = await scheduler.tick(now)
            self.assertEqual(summary["sent"], 1, summary)
            self.assertEqual(len(transport.calls), 1)
            text = transport.calls[0][2]
            self.assertIn("📢 油价调整公告", text)
            self.assertIn("汽油每吨下调 315 元", text)
            rows = log_rows(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["content_key"], "oil:official:2026-12-23")
            self.assertEqual(fetch.call_count, 1)

            again = await scheduler.tick(now + timedelta(seconds=60))
            self.assertEqual(again["sent"], 0, again)
            self.assertEqual(again["skipped"], 1)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(log_rows(db)), 1)
            self.assertEqual(fetch.call_count, 1)

    async def test_monthly_first_day_delivers_chart_or_text_fallback(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2027, 1, 1, 9, 0, 30)
        add_item(
            db,
            sub_id,
            params={
                "kind": "monthly",
                "province": "江苏",
                "fuels": ["92"],
                "show_forecast": True,
            },
            time_hhmm="09:00",
        )
        ProviderState(db).set(
            "oil_price",
            "history:江苏",
            [
                {"date": "2026-12-01", "fuels": {"92": {"price": 7.99}}},
                {"date": "2026-12-15", "fuels": {"92": {"price": 7.85}}},
            ],
        )
        provider = OilPriceProvider()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        config = {"providers": {"oil_price": {"event_poll_seconds": 60}}}
        scheduler, transport = make_scheduler(db, provider, config=config, data_dir=tmp)
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=[]):
            summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 1, summary)
        self.assertEqual(len(transport.calls), 1)
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content_key"], "oil:monthly:2026-12:江苏:92")
        if HAS_PILLOW:
            self.assertEqual(transport.calls[0][0], "image")
            self.assertTrue(os.path.isfile(transport.calls[0][2]))
            self.assertTrue(transport.calls[0][2].endswith(".png"))
        else:
            self.assertEqual(transport.calls[0][0], "text")
            text = transport.calls[0][2]
            self.assertIn("江苏油价月度走势（2026-12）", text)
            self.assertIn("最高 7.99 元/升", text)
            self.assertIn("月末 7.85", text)
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=[]):
            again = await scheduler.tick(now + timedelta(seconds=30))
        self.assertEqual(again["sent"], 0, again)
        self.assertEqual(len(transport.calls), 1)

    async def test_monthly_non_first_day_is_skipped(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2027, 1, 2, 9, 0, 30)
        add_item(
            db,
            sub_id,
            params={
                "kind": "monthly",
                "province": "江苏",
                "fuels": ["92"],
                "show_forecast": True,
            },
            time_hhmm="09:00",
        )
        provider = OilPriceProvider()
        scheduler, transport = make_scheduler(
            db, provider, config={"providers": {"oil_price": {"event_poll_seconds": 60}}}
        )
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=[]):
            summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 0, summary)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db), [])

    async def test_same_tick_provinces_share_province_independent_fetches(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 18, 9, 0, 30)
        add_item(
            db,
            sub_id,
            params={
                "kind": "regular",
                "province": ["江苏", "浙江"],
                "fuels": ["92"],
                "show_forecast": True,
            },
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = OilPriceProvider()
        provider.events = []  # 关闭事件通道轮询，只观察常规播报取数
        config = {
            "providers": {
                "oil_price": {
                    "app_key": "k",
                    "forecast_enable": False,
                    "event_poll_seconds": 60,
                }
            }
        }
        scheduler, transport = make_scheduler(db, provider, config=config)
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(date(2026, 11, 27))],
            ) as fetch_official,
            mock.patch.object(
                sources, "fetch_showapi_province", return_value=make_prices()
            ) as fetch_showapi,
        ):
            summary = await scheduler.tick(now)

        self.assertEqual(summary["sent"], 2, summary)
        self.assertEqual(len(transport.calls), 2)
        # 与省份无关的官方调价记录：同轮两个变体 plan 共享一次取数
        self.assertEqual(fetch_official.call_count, 1)
        # 省份相关的 ShowAPI 油价：江苏、浙江各自取数一次
        self.assertEqual(fetch_showapi.call_count, 2)
        self.assertEqual(
            {call.args[1] for call in fetch_showapi.call_args_list},
            {"江苏", "浙江"},
        )


class OilProviderPosterTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.image_path = os.path.join(self.tmp.name, "generated.png")
        with open(self.image_path, "wb") as handle:
            handle.write(b"png-bytes")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def make_ctx(self, day, state, *, config=None):
        cfg = {
            "app_key": "k",
            "inst_sources": ["bendibao", "sci99", "jlc"],
            "gen_styles": [
                {
                    "name": "清爽蓝",
                    "prompt": "清爽蓝配色、白色圆角卡片、蓝色主调",
                    "enabled": True,
                },
                {
                    "name": "暖阳橙",
                    "prompt": "暖色渐变、暖色主调、柔和光影",
                    "enabled": True,
                },
            ],
            "gen_style_mode": "rotate",
        }
        if config:
            cfg.update(config)
        return BuildContext(
            params=dict(REGULAR_PARAMS),
            date=day,
            config=cfg,
            state=state,
            data_dir=self.tmp.name,
        )

    async def test_renderer_uses_deterministic_poster_and_cached_background(self):
        state = FakeState()
        provider = OilPriceProvider(context=SimpleNamespace())
        ctx = self.make_ctx("2026-12-22", state)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=2), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertIsNone(provider.build_prompt(content, ctx))

        def fake_render(
            data, *, background_path=None, out_dir="", style_name="", date_str=""
        ):
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(
                out_dir, f"poster_{date_str}_{data.get('province')}_{style_name}.png"
            )
            with open(path, "wb") as handle:
                handle.write(b"poster:" + str(background_path).encode("utf-8"))
            return path

        renderer = Renderer(
            context=SimpleNamespace(),
            image_settings={
                "enable": True,
                "service": "",
                "aspect_ratio": "3:4",
                "timeout": 30,
            },
        )
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(return_value=self.image_path),
            ) as generate,
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                side_effect=fake_render,
            ) as render,
        ):
            rendered = await renderer.render(provider, content, ctx)
        self.assertFalse(rendered.degraded)
        self.assertIsNotNone(rendered.image_path)
        self.assertIn(
            os.path.join("posters", "poster_2026-12-22_江苏_清爽蓝.png"),
            rendered.image_path,
        )
        self.assertIsNone(rendered.prompt)
        self.assertEqual(provider._selected_style, "清爽蓝")
        self.assertEqual(content.meta["poster_style"], "清爽蓝")
        self.assertEqual(state.get("oil_price", "last_style"), "清爽蓝")
        generate.assert_awaited_once()
        args, kwargs = generate.call_args
        bg_prompt = args[1]
        self.assertIn("只画背景和装饰插画", bg_prompt)
        self.assertIn("绝对不要出现任何文字", bg_prompt)
        self.assertIn("清爽蓝配色", bg_prompt)
        self.assertNotIn("92 号汽油：7.99 元/升", bg_prompt)
        self.assertNotIn(content.text, bg_prompt)
        self.assertEqual(kwargs["aspect_ratio"], "3:4")
        # 推送侧 BuildContext 无 prefs，超时按默认 120 秒（查询侧才读 prefs）
        self.assertEqual(kwargs["timeout"], 120)
        render.assert_called_once()
        self.assertTrue(
            os.path.isfile(
                os.path.join(self.tmp.name, "posters", "bg_red_promo_2026-12-22.png")
            )
        )

        ctx2 = self.make_ctx("2026-12-23", state)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=1), make_prices())),
        ):
            content2 = await provider.build(ctx2)
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(return_value=self.image_path),
            ) as generate2,
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                side_effect=fake_render,
            ),
        ):
            path2 = await provider.render_image(content2, ctx2)
        self.assertTrue(path2 and os.path.isfile(path2))
        self.assertEqual(provider._selected_style, "暖阳橙")
        self.assertEqual(state.get("oil_price", "last_style"), "暖阳橙")
        generate2.assert_awaited_once()
        bg_prompt2 = generate2.call_args.args[1]
        self.assertIn("暖色主调", bg_prompt2)
        self.assertNotIn("蓝色主调", bg_prompt2)

    async def test_render_image_skipped_when_disabled_or_outside_window(self):
        state = FakeState()
        provider = OilPriceProvider(context=SimpleNamespace())
        ctx = self.make_ctx("2026-12-22", state)
        ctx.params = {**ctx.params, "image": False}
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=2), make_prices())),
        ):
            content = await provider.build(ctx)
        self.assertEqual(content.meta["form"], "text_only")
        self.assertIsNone(await provider.render_image(content, ctx))

        ctx_out = self.make_ctx("2026-12-18", state)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(outside_prediction(), make_prices())),
        ):
            content_out = await provider.build(ctx_out)
        self.assertEqual(content_out.meta["form"], "text_only")
        self.assertIsNone(await provider.render_image(content_out, ctx_out))

        ctx_in = self.make_ctx("2026-12-22", state)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=2), make_prices())),
        ):
            content_in = await provider.build(ctx_in)
        self.assertEqual(content_in.meta["form"], "text_then_image")
        renderer = Renderer(
            context=SimpleNamespace(),
            image_settings={"enable": False},
        )

        def fake_render(
            data, *, background_path=None, out_dir="", style_name="", date_str=""
        ):
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir, f"poster_{date_str}_{data.get('province')}.png")
            with open(path, "wb") as handle:
                handle.write(b"poster")
            return path

        # provider 自绘海报不依赖公共生图；平台公共生图关闭也不会发起生图调用
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(side_effect=AssertionError("公共生图已关闭")),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                side_effect=fake_render,
            ),
        ):
            rendered = await renderer.render(provider, content_in, ctx_in)
        self.assertFalse(rendered.degraded)
        self.assertEqual(rendered.form, "text_then_image")
        self.assertTrue(rendered.image_path and os.path.isfile(rendered.image_path))


if __name__ == "__main__":
    unittest.main()
