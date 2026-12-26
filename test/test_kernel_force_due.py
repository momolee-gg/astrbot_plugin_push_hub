import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database, now_iso
from astrbot_plugin_push_hub.hub.delivery import DeliveryService
from astrbot_plugin_push_hub.hub.models import (
    Capabilities,
    SendResult,
    SubscriptionItem,
)
from astrbot_plugin_push_hub.hub.planner import force_candidates
from astrbot_plugin_push_hub.hub.provider import (
    Content,
    Health,
    ProviderRegistry,
    Schedule,
)
from astrbot_plugin_push_hub.hub.scheduler import Scheduler
from astrbot_plugin_push_hub.hub.state import ProviderState
from astrbot_plugin_push_hub.hub.transports import TransportRegistry
from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider, sources
from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    FuelQuote,
    OfficialAdjustment,
    ProvincePrices,
    SourceError,
)

_MODULE_PATCHERS = []


def setUpModule():
    # 本文件只验证调度与文本投递链路：统一关闭 HTML 截图、Pillow 排版与
    # AI 生图，避免用例结果随环境是否安装 Pillow / HTML 渲染引擎而改变。
    patchers = [
        mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
            new=mock.AsyncMock(return_value=None),
        ),
        mock.patch(
            "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
            return_value=False,
        ),
        # 重构后油价海报不再调生图模型：整模块禁止触碰 imagegen
        mock.patch(
            "astrbot_plugin_push_hub.hub.imagegen.image_available",
            side_effect=AssertionError("重构后不应再检查生图服务"),
        ),
        mock.patch(
            "astrbot_plugin_push_hub.hub.imagegen.generate_image",
            new=mock.AsyncMock(side_effect=AssertionError("重构后不应再调用生图")),
        ),
    ]
    for patcher in patchers:
        patcher.start()
    _MODULE_PATCHERS.extend(patchers)


def tearDownModule():
    while _MODULE_PATCHERS:
        _MODULE_PATCHERS.pop().stop()


GROUP_UMO = "telegram:GroupMessage:1001"
WINDOW = date(2026, 12, 24)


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
    frequency="weekly",
    weekdays=None,
    time_hhmm="09:00",
    enabled=1,
    cancelled_at=None,
):
    ts = now_iso()
    cursor = db.execute(
        "INSERT INTO subscription_items "
        "(subscription_id, provider_id, params_json, params_key, frequency, "
        "weekdays_json, time_hhmm, enabled, visibility, owner_sender_id, "
        "cancelled_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'group', NULL, ?, ?, ?)",
        (
            subscription_id,
            provider_id,
            json.dumps(params or {}, ensure_ascii=False),
            params_key,
            frequency,
            json.dumps(weekdays or []),
            time_hhmm,
            enabled,
            cancelled_at,
            ts,
            ts,
        ),
    )
    return cursor.lastrowid


def add_delivery_log(db, item_id, *, content_key, scheduled_date, status="sent"):
    cursor = db.execute(
        "INSERT INTO delivery_log "
        "(item_id, provider_id, target_identity, content_key, scheduled_date, "
        "status, attempts) VALUES (?, ?, ?, ?, ?, ?, 1)",
        (
            item_id,
            "oil_price",
            GROUP_UMO,
            content_key,
            scheduled_date,
            status,
        ),
    )
    return cursor.lastrowid


def log_rows(db):
    return [dict(row) for row in db.query("SELECT * FROM delivery_log ORDER BY id")]


class RecordingTransport:
    target_kinds = frozenset({"umo"})
    supports_image = False
    max_text_len = 4000

    def __init__(self):
        self.calls = []

    async def send_text(self, target, text):
        self.calls.append(("text", target.umo, text))
        return SendResult(True)

    async def send_image(self, target, image_path, caption=""):
        self.calls.append(("image", target.umo, image_path))
        return SendResult(True)


def make_scheduler(db, provider, *, prefs=None, config=None):
    registry = ProviderRegistry()
    registry.register(provider)
    transport = RecordingTransport()
    transport_registry = TransportRegistry()
    transport_registry.register(transport)
    prefs = prefs if prefs is not None else make_prefs()
    delivery = DeliveryService(transport_registry, prefs=prefs, db=db)
    scheduler = Scheduler(
        db=db,
        registry=registry,
        prefs=prefs,
        config=config,
        delivery=delivery,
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


def window_prediction(days=3):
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
        {"window_date": window.isoformat() if window else None},
    )


def other_weekday(now):
    return (now.isoweekday() % 7) + 1


REGULAR_PARAMS = {
    "kind": "regular",
    "province": "江苏",
    "fuels": ["92"],
    "send_mode": "both",
}


class RecordingOilProvider(OilPriceProvider):
    def __init__(self):
        super().__init__()
        self.contexts = []
        self.prompt_ctxs = []

    async def build(self, ctx):
        self.contexts.append(ctx)
        return await super().build(ctx)

    def build_prompt(self, content, ctx=None):
        self.prompt_ctxs.append(ctx)
        return super().build_prompt(content, ctx)


class OilSchedulerForceDueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._official_patch = mock.patch.object(
            sources, "fetch_official_adjustments", return_value=[]
        )
        self._official_patch.start()

    def tearDown(self):
        self._official_patch.stop()

    async def test_weekly_nonmatching_forced_once_and_idempotent(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        item_id = add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(db, provider)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ) as mocked:
            summary = await scheduler.tick(now)
            self.assertEqual(summary["sent"], 1)
            self.assertEqual(summary["forced"], 1)
            self.assertEqual(len(provider.contexts), 1)
            ctx = provider.contexts[0]
            self.assertTrue(ctx.forced)
            self.assertEqual(ctx.date, "2026-12-21")
            self.assertEqual(ctx.params["province"], "江苏")
            self.assertEqual(len(transport.calls), 1)
            text = transport.calls[0][2]
            self.assertIn("🛢️ 江苏油价（12-21）", text)
            self.assertIn("（预测 ↓降约 0.24~0.26）", text)
            self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", text)
            rows = log_rows(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["item_id"], item_id)
            self.assertEqual(rows[0]["content_key"], "oil:forecast:2026-12-21:江苏:92")
            self.assertEqual(rows[0]["scheduled_date"], "2026-12-21")
            self.assertEqual(rows[0]["status"], "sent")
            self.assertEqual(rows[0]["content_text"], text)

            summary2 = await scheduler.tick(now + timedelta(seconds=30))
            self.assertEqual(summary2["sent"], 0)
            self.assertEqual(summary2["forced"], 0)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(provider.contexts), 1)
            self.assertEqual(len(log_rows(db)), 1)
            mocked.assert_awaited_once()

    async def test_daily_and_matching_weekly_not_duplicated_by_force(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 8, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            params_key="daily",
            frequency="daily",
            time_hhmm="08:00",
        )
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            params_key="weekly",
            frequency="weekly",
            weekdays=[now.isoweekday()],
            time_hhmm="08:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(db, provider)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ):
            summary = await scheduler.tick(now)
        self.assertEqual(summary["due"], 2)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(summary["forced"], 0)
        self.assertEqual(len(transport.calls), 2)
        self.assertTrue(all(not ctx.forced for ctx in provider.contexts))
        keys = {row["content_key"] for row in log_rows(db)}
        self.assertEqual(keys, {"oil:regular:2026-12-21:江苏:92"})

    async def test_existing_delivery_log_same_day_not_forced(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        item_id = add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        add_delivery_log(
            db,
            item_id,
            content_key="oil:regular:2026-12-21:江苏:92",
            scheduled_date="2026-12-21",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(db, provider)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ) as mocked:
            summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["forced"], 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(provider.contexts, [])
        mocked.assert_not_awaited()

    async def test_outside_window_not_forced(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 18, 9, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(db, provider)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=6), make_prices())),
        ) as mocked:
            summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["forced"], 0)
        self.assertEqual(transport.calls, [])
        mocked.assert_not_awaited()

    async def test_forecast_enable_false_still_forced_in_window(self):
        """内容源关闭预测（forecast_enable=False）不影响窗口期强制推送。"""
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(
            db, provider, config={"providers": {"oil_price": {"forecast_enable": False}}}
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ) as mocked:
            summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["forced"], 1)
        self.assertEqual(len(transport.calls), 1)
        mocked.assert_awaited_once()

    async def test_disabled_provider_not_forced(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, _transport = make_scheduler(
            db, provider, config={"providers": {"oil_price": {"enable": False}}}
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ) as mocked:
            summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["forced"], 0)
        mocked.assert_not_awaited()

    async def test_weekly_item_not_forced_before_item_time(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 8, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(db, provider)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ) as mocked:
            summary = await scheduler.tick(now)
            self.assertEqual(summary["forced"], 0)
            self.assertEqual(summary["sent"], 0)
            self.assertEqual(transport.calls, [])
            self.assertEqual(provider.contexts, [])
            self.assertEqual(log_rows(db), [])
            mocked.assert_not_awaited()

            summary_at = await scheduler.tick(datetime(2026, 12, 21, 9, 0))
        self.assertEqual(summary_at["forced"], 1)
        self.assertEqual(summary_at["sent"], 1)
        self.assertEqual(len(transport.calls), 1)

    async def test_window_force_switch_controls_forced_delivery(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())

        # 开关关闭：窗口期内 weekly 非当天项到点也不强制投递
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(
            db, provider, prefs=make_prefs(window_force_enable=False)
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ) as mocked:
            summary = await scheduler.tick(now)
        self.assertEqual(summary["forced"], 0)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(provider.contexts, [])
        self.assertEqual(log_rows(db), [])
        mocked.assert_not_awaited()

        # 开关开启：同条件到达 time_hhmm 时强制投递一次
        enabled_provider = RecordingOilProvider()
        enabled_scheduler, enabled_transport = make_scheduler(
            db, enabled_provider, prefs=make_prefs(window_force_enable=True)
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ):
            enabled_summary = await enabled_scheduler.tick(now)
        self.assertEqual(enabled_summary["forced"], 1)
        self.assertEqual(enabled_summary["sent"], 1)
        self.assertEqual(len(enabled_transport.calls), 1)
        self.assertEqual(len(log_rows(db)), 1)

    async def test_window_days_config_limits_scheduler_force(self):
        # 窗口日 2026-12-24，测试日 2026-12-23（D-1）：默认 4 天窗口强制触发，
        # providers.oil_price.window_days=1 时仅在 D 当天触发
        for window_days, expected_forced in ((None, 1), (1, 0)):
            db = make_db()
            sub_id = add_subscription(db)
            now = datetime(2026, 12, 23, 9, 0)
            add_item(
                db,
                sub_id,
                params=REGULAR_PARAMS,
                frequency="weekly",
                weekdays=[other_weekday(now)],
                time_hhmm="09:00",
            )
            seed_window_cache(db, now.date())
            provider = RecordingOilProvider()
            config = (
                None
                if window_days is None
                else {"providers": {"oil_price": {"window_days": window_days}}}
            )
            scheduler, transport = make_scheduler(db, provider, config=config)
            with mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(window_prediction(days=1), make_prices())),
            ) as mocked:
                summary = await scheduler.tick(now)
            self.assertEqual(summary["forced"], expected_forced, window_days)
            self.assertEqual(summary["sent"], expected_forced, window_days)
            self.assertEqual(len(transport.calls), expected_forced, window_days)
            if expected_forced == 0:
                self.assertEqual(provider.contexts, [])
                self.assertEqual(log_rows(db), [])
                mocked.assert_not_awaited()

    async def test_window_days_config_forces_on_window_day(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 24, 9, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(
            db, provider, config={"providers": {"oil_price": {"window_days": 1}}}
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=0), make_prices())),
        ):
            summary = await scheduler.tick(now)
        self.assertEqual(summary["forced"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(provider.contexts), 1)
        self.assertEqual(provider.contexts[0].config["window_days"], 1)
        self.assertEqual(provider.force_config["window_days"], 1)

    async def test_quiet_hours_end_waits_for_item_time(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(datetime(2026, 12, 21, 7, 0))],
            time_hhmm="09:00",
        )
        seed_window_cache(db, date(2026, 12, 21))
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(
            db, provider, prefs=make_prefs(quiet_hours="23:00-07:00")
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ):
            quiet_summary = await scheduler.tick(datetime(2026, 12, 21, 6, 59))
            self.assertTrue(quiet_summary["quiet"])
            boundary_summary = await scheduler.tick(datetime(2026, 12, 21, 7, 0))
            self.assertFalse(boundary_summary["quiet"])
            self.assertEqual(boundary_summary["forced"], 0)
            self.assertEqual(boundary_summary["sent"], 0)
            self.assertEqual(provider.contexts, [])
            self.assertEqual(transport.calls, [])

            due_summary = await scheduler.tick(datetime(2026, 12, 21, 9, 0))
        self.assertEqual(due_summary["forced"], 1)
        self.assertEqual(due_summary["sent"], 1)
        self.assertEqual(len(transport.calls), 1)

    async def test_forced_delivery_render_receives_provider_config(self):
        """强制推送链路：内容源配置透传到 build / render，海报只走 HTML 模板。"""
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        add_item(
            db,
            sub_id,
            params=REGULAR_PARAMS,
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        config = {
            "providers": {
                "oil_price": {
                    "gen_styles": [
                        {
                            "name": "测试风格",
                            "prompt": "测试风格提示词",
                            "enabled": True,
                        }
                    ],
                    "gen_style_mode": "fixed",
                }
            }
        }
        scheduler, transport = make_scheduler(db, provider, config=config)
        transport.supports_image = True

        async def send_image(target, image_path, caption=""):
            transport.calls.append(("image", target.umo, image_path))
            return SendResult(True)

        transport.send_image = send_image
        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "poster.png")
            with open(image_path, "wb") as fp:
                fp.write(b"fake-png-bytes")
            posters_dir = os.path.join(tmp, "posters")
            os.makedirs(posters_dir, exist_ok=True)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(
                        return_value=(window_prediction(days=3), make_prices())
                    ),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
                    return_value=True,
                ),
                mock.patch.object(
                    provider, "_poster_output_dir", return_value=posters_dir
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(return_value=image_path),
                ) as html_render,
            ):
                summary = await scheduler.tick(now)
            # 不再生成 AI 背景缓存
            self.assertFalse(
                os.path.isfile(os.path.join(posters_dir, "bg_red_promo_2026-12-21.png"))
            )
        self.assertEqual(summary["forced"], 1)
        self.assertEqual(summary["sent"], 1)
        # build_prompt 仍返回 None（不再向公共生图提交整张海报提示词）
        self.assertEqual(len(provider.prompt_ctxs), 1)
        ctx = provider.prompt_ctxs[0]
        self.assertIsNotNone(ctx)
        styles = ctx.config.get("gen_styles") or []
        self.assertEqual(styles[0]["name"], "测试风格")
        html_render.assert_awaited_once()
        self.assertEqual(html_render.call_args.kwargs["style_name"], "测试风格")


class ProvinceSelectiveOilProvider(RecordingOilProvider):
    def __init__(self, allowed):
        super().__init__()
        self.allowed = set(allowed)

    async def force_due(self, item, date):
        params = getattr(item, "params", None)
        if not isinstance(params, dict):
            return False
        if str(params.get("kind") or "") != "regular":
            return False
        return str(params.get("province") or "") in self.allowed


class OilMultiVariantForceDueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._official_patch = mock.patch.object(
            sources, "fetch_official_adjustments", return_value=[]
        )
        self._official_patch.start()

    def tearDown(self):
        self._official_patch.stop()

    def _multi_params(self):
        return {
            "kind": ["regular"],
            "province": ["江苏", "浙江"],
            "fuels": ["92"],
            "send_mode": "both",
        }

    async def test_multi_province_regular_forced_in_window_and_not_repeated(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        item_id = add_item(
            db,
            sub_id,
            params=self._multi_params(),
            params_key="multi",
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        seed_window_cache(db, now.date())
        provider = RecordingOilProvider()
        scheduler, transport = make_scheduler(db, provider)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ):
            summary = await scheduler.tick(now)
        self.assertEqual(summary["forced"], 2)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(len(provider.contexts), 2)
        self.assertTrue(all(ctx.forced for ctx in provider.contexts))
        self.assertEqual(
            {ctx.params["province"] for ctx in provider.contexts},
            {"江苏", "浙江"},
        )
        self.assertTrue(
            all(isinstance(ctx.params["kind"], str) for ctx in provider.contexts)
        )
        self.assertEqual(len(transport.calls), 2)
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["item_id"] for row in rows}, {item_id})
        self.assertEqual(len({row["content_key"] for row in rows}), 2)
        self.assertTrue(all(row["variant_key"] for row in rows))
        self.assertEqual(len({row["variant_key"] for row in rows}), 2)

        summary2 = await scheduler.tick(now + timedelta(seconds=30))
        self.assertEqual(summary2["forced"], 0)
        self.assertEqual(summary2["sent"], 0)
        self.assertEqual(len(provider.contexts), 2)
        self.assertEqual(len(log_rows(db)), 2)

    async def test_only_provinces_in_window_forced(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        add_item(
            db,
            sub_id,
            params=self._multi_params(),
            params_key="multi",
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        provider = ProvinceSelectiveOilProvider({"江苏"})
        scheduler, transport = make_scheduler(db, provider)
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(window_prediction(days=3), make_prices())),
        ):
            summary = await scheduler.tick(now)
        self.assertEqual(summary["forced"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(provider.contexts), 1)
        self.assertEqual(provider.contexts[0].params["province"], "江苏")
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "sent")


class FailingForceProvider:
    id = "fe"
    name = "异常强制源"
    capabilities = Capabilities(text=True)
    params = []
    default_schedule = Schedule()
    events = []
    config_fields = []

    async def build(self, ctx):
        return Content(
            provider_id=self.id,
            content_key=f"fe:{ctx.date}",
            date=ctx.date,
            text="x",
        )

    async def force_due(self, item, date):
        raise RuntimeError("force boom")

    def commands(self):
        return []

    def health(self):
        return Health(ready=True)


class MinimalProvider:
    id = "min"
    name = "无强制源"
    capabilities = Capabilities(text=True)
    params = []
    default_schedule = Schedule()
    events = []
    config_fields = []

    async def build(self, ctx):
        return Content(
            provider_id=self.id,
            content_key=f"min:{ctx.date}",
            date=ctx.date,
            text="x",
        )

    def commands(self):
        return []

    def health(self):
        return Health(ready=True)


class ForceDueKernelEdgeTest(unittest.IsolatedAsyncioTestCase):
    async def test_force_due_exception_is_skipped(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        add_item(
            db,
            sub_id,
            provider_id="fe",
            params={},
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        scheduler, transport = make_scheduler(db, FailingForceProvider())
        summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["forced"], 0)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(transport.calls, [])

    async def test_provider_without_force_due_ignored(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        add_item(
            db,
            sub_id,
            provider_id="min",
            params={},
            frequency="weekly",
            weekdays=[other_weekday(now)],
            time_hhmm="09:00",
        )
        scheduler, transport = make_scheduler(db, MinimalProvider())
        summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["forced"], 0)
        self.assertEqual(transport.calls, [])


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


def make_item(**params):
    merged = {"kind": "regular", "province": "江苏", "send_mode": "both"}
    merged.update(params)
    return SubscriptionItem(
        id=1,
        subscription_id=1,
        provider_id="oil_price",
        params=merged,
        params_key="k",
        frequency="weekly",
        weekdays=[1],
        time_hhmm="09:00",
    )


class OilProviderForceDueTest(unittest.IsolatedAsyncioTestCase):
    async def test_window_boundaries_from_cache(self):
        state = FakeState()
        for day_text in ("2026-12-20", "2026-12-21", "2026-12-24", "2026-12-25"):
            state.set(
                "oil_price",
                f"window_cache:{day_text}",
                {"window_date": "2026-12-24"},
            )
        provider = OilPriceProvider()
        provider.force_state = state
        item = make_item()
        with mock.patch.object(
            sources,
            "fetch_showapi_province",
            side_effect=AssertionError("cache must avoid network"),
        ):
            self.assertFalse(await provider.force_due(item, "2026-12-20"))
            self.assertTrue(await provider.force_due(item, "2026-12-21"))
            self.assertTrue(await provider.force_due(item, "2026-12-24"))
            self.assertFalse(await provider.force_due(item, "2026-12-25"))

    async def test_cached_none_and_short_circuit_flags(self):
        state = FakeState()
        state.set("oil_price", "window_cache:2026-12-21", {"window_date": None})
        provider = OilPriceProvider(context={"app_key": "k"})
        provider.force_state = state
        with mock.patch.object(
            sources,
            "fetch_showapi_province",
            side_effect=AssertionError("cached none must avoid network"),
        ):
            self.assertFalse(await provider.force_due(make_item(), "2026-12-21"))
        with mock.patch.object(
            sources,
            "fetch_showapi_province",
            side_effect=AssertionError("short circuit must avoid network"),
        ):
            # kind 不含 regular → 短路，不取数
            self.assertFalse(
                await provider.force_due(make_item(kind="official"), "2026-12-21")
            )
            # send_mode 不参与强制推送判定
            self.assertFalse(
                await provider.force_due(make_item(send_mode="text"), "2026-12-21")
            )

    async def test_showapi_fetch_writes_cache_and_reuses_it(self):
        state = FakeState()
        provider = OilPriceProvider(context={"app_key": "k"})
        provider.force_state = state
        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        with mock.patch.object(
            sources, "fetch_showapi_province", return_value=prices
        ) as fetch:
            self.assertTrue(await provider.force_due(make_item(), "2026-12-21"))
            self.assertEqual(
                state.get("oil_price", "window_cache:2026-12-21"),
                {"window_date": "2026-12-24"},
            )
            self.assertTrue(await provider.force_due(make_item(), "2026-12-21"))
            fetch.assert_called_once_with("k", "江苏")

    async def test_official_records_fallback(self):
        state = FakeState()
        provider = OilPriceProvider()
        provider.force_state = state
        with (
            mock.patch.object(
                sources,
                "fetch_showapi_province",
                side_effect=AssertionError("no app_key must not call showapi"),
            ),
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                return_value=[OfficialAdjustment(date(2026, 11, 27))],
            ) as official,
        ):
            self.assertTrue(await provider.force_due(make_item(), "2026-12-21"))
        official.assert_called_once()
        self.assertEqual(
            state.get("oil_price", "window_cache:2026-12-21"),
            {"window_date": "2026-12-24"},
        )

    async def test_sources_failure_caches_none(self):
        state = FakeState()
        provider = OilPriceProvider(context={"app_key": "k"})
        provider.force_state = state
        with (
            mock.patch.object(
                sources, "fetch_showapi_province", side_effect=SourceError("showapi")
            ),
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                side_effect=SourceError("official"),
            ),
        ):
            self.assertFalse(await provider.force_due(make_item(), "2026-12-21"))
        self.assertEqual(
            state.get("oil_price", "window_cache:2026-12-21"),
            {"window_date": None},
        )


class OilProviderForceDueWindowDaysTest(unittest.IsolatedAsyncioTestCase):
    async def test_force_due_respects_configured_window_days(self):
        state = FakeState()
        for day_text in ("2026-12-21", "2026-12-23", "2026-12-24"):
            state.set(
                "oil_price",
                f"window_cache:{day_text}",
                {"window_date": "2026-12-24"},
            )
        provider = OilPriceProvider()
        provider.force_state = state
        item = make_item()
        with mock.patch.object(
            sources,
            "fetch_showapi_province",
            side_effect=AssertionError("cache must avoid network"),
        ):
            # 默认 4 天（D-3 ~ D）：D-3 触发
            self.assertTrue(await provider.force_due(item, "2026-12-21"))
            # window_days=1（仅 D 当天）：D-1 不触发、D 当天触发
            provider.force_config = {"window_days": 1}
            self.assertFalse(await provider.force_due(item, "2026-12-23"))
            self.assertTrue(await provider.force_due(item, "2026-12-24"))
            # 非法值回退默认 4：D-3 仍触发
            provider.force_config = {"window_days": "bad"}
            self.assertTrue(await provider.force_due(item, "2026-12-21"))


class OilProviderForceDueMultiValueTest(unittest.IsolatedAsyncioTestCase):
    async def test_force_due_multi_kind_and_provinces(self):
        provider = OilPriceProvider()
        provider.force_state = FakeState()
        window = date(2026, 12, 24)
        calls = []

        async def fake_window(today, province):
            calls.append(province)
            if province == "江苏":
                return window
            return None

        with mock.patch.object(provider, "_window_date_for", side_effect=fake_window):
            multi = make_item(kind=["regular", "official"], province=["浙江", "江苏"])
            self.assertTrue(await provider.force_due(multi, "2026-12-21"))
            self.assertIn("江苏", calls)
            self.assertFalse(await provider.force_due(multi, "2026-12-25"))
            # 不含 regular 的 kind 列表不触发
            calls.clear()
            self.assertFalse(
                await provider.force_due(
                    make_item(kind=["official", "monthly"], province=["江苏", "浙江"]),
                    "2026-12-21",
                )
            )
            self.assertEqual(calls, [])
            # 旧单值 kind / province 保持原行为
            calls.clear()
            self.assertTrue(
                await provider.force_due(
                    make_item(kind="regular", province="江苏"), "2026-12-21"
                )
            )
            self.assertEqual(calls, ["江苏"])
            # 任一省在窗口即触发；先命中的省短路
            calls.clear()
            self.assertTrue(
                await provider.force_due(
                    make_item(kind="regular", province=["浙江", "江苏"]),
                    "2026-12-21",
                )
            )
            self.assertEqual(calls, ["浙江", "江苏"])

    async def test_force_due_list_province_ignores_send_mode(self):
        provider = OilPriceProvider()
        provider.force_state = FakeState()
        with mock.patch.object(
            provider,
            "_window_date_for",
            new=mock.AsyncMock(return_value=date(2026, 12, 24)),
        ) as mocked:
            item = make_item(
                kind=["regular"],
                province=["江苏", "浙江"],
                send_mode="text",
            )
            self.assertTrue(await provider.force_due(item, "2026-12-21"))
            mocked.assert_awaited_once()


class PlannerForceCandidatesTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.prefs = make_prefs()
        self.sub_id = add_subscription(self.db)
        self.now = datetime(2026, 12, 21, 9, 0)
        self.other = other_weekday(self.now)

    def test_selects_only_nonmatching_weekly_items(self):
        nonmatch = add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            params_key="k1",
            frequency="weekly",
            weekdays=[self.other],
            time_hhmm="09:00",
        )
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            params_key="k2",
            frequency="weekly",
            weekdays=[self.now.isoweekday()],
            time_hhmm="09:00",
        )
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            params_key="k3",
            frequency="daily",
            time_hhmm="09:00",
        )
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            params_key="k4",
            frequency="off",
            time_hhmm="09:00",
        )
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            params_key="k5",
            frequency="weekly",
            weekdays=[self.other],
            time_hhmm="09:00",
            cancelled_at=now_iso(),
        )
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            params_key="k6",
            frequency="weekly",
            weekdays=[self.other],
            time_hhmm="09:00",
            enabled=0,
        )
        candidates = force_candidates(self.db, self.now, self.prefs, provider_ids={"fake"})
        self.assertEqual([due.item.id for due in candidates], [nonmatch])
        self.assertEqual(candidates[0].scheduled_date, "2026-12-21")
        self.assertEqual(candidates[0].scheduled_at, self.now)
        self.assertEqual(
            force_candidates(self.db, self.now, self.prefs, provider_ids={"other"}),
            [],
        )
        self.assertEqual(
            force_candidates(
                self.db,
                self.now,
                make_prefs(blocked_targets=[GROUP_UMO]),
                provider_ids={"fake"},
            ),
            [],
        )
        add_delivery_log(
            self.db,
            nonmatch,
            content_key="anything",
            scheduled_date="2026-12-21",
        )
        self.assertEqual(
            force_candidates(self.db, self.now, self.prefs, provider_ids={"fake"}),
            [],
        )

    def test_time_gate_before_item_time(self):
        item_id = add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            frequency="weekly",
            weekdays=[self.other],
            time_hhmm="09:00",
        )
        before = datetime(2026, 12, 21, 8, 0)
        self.assertEqual(
            force_candidates(self.db, before, self.prefs, provider_ids={"fake"}),
            [],
        )
        candidates = force_candidates(self.db, self.now, self.prefs, provider_ids={"fake"})
        self.assertEqual([due.item.id for due in candidates], [item_id])
        self.assertEqual(candidates[0].scheduled_at, datetime(2026, 12, 21, 9, 0))
        self.assertEqual(candidates[0].scheduled_date, "2026-12-21")

    def test_time_gate_respects_catch_up_window(self):
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            frequency="weekly",
            weekdays=[self.other],
            time_hhmm="09:00",
        )
        prefs = make_prefs(catch_up_minutes=30)
        # 补投窗口右边界闭区间：09:30 仍在窗口内，09:31 超出窗口
        self.assertEqual(
            len(
                force_candidates(
                    self.db,
                    datetime(2026, 12, 21, 9, 30),
                    prefs,
                    provider_ids={"fake"},
                )
            ),
            1,
        )
        self.assertEqual(
            force_candidates(
                self.db,
                datetime(2026, 12, 21, 9, 31),
                prefs,
                provider_ids={"fake"},
            ),
            [],
        )

    def test_time_gate_quiet_hours_extends_catch_up_window(self):
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            frequency="weekly",
            weekdays=[self.other],
            time_hhmm="05:00",
        )
        prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=120)
        # 05:00 落在静默内：补投窗口从 07:00 起算至 09:00（旧口径 07:00 截止会漏）
        self.assertEqual(
            len(
                force_candidates(
                    self.db,
                    datetime(2026, 12, 21, 7, 0, 30),
                    prefs,
                    provider_ids={"fake"},
                )
            ),
            1,
        )
        self.assertEqual(
            len(
                force_candidates(
                    self.db,
                    datetime(2026, 12, 21, 9, 0),
                    prefs,
                    provider_ids={"fake"},
                )
            ),
            1,
        )
        self.assertEqual(
            force_candidates(
                self.db,
                datetime(2026, 12, 21, 9, 0, 1),
                prefs,
                provider_ids={"fake"},
            ),
            [],
        )

    def test_time_gate_invalid_time_never_candidate(self):
        add_item(
            self.db,
            self.sub_id,
            provider_id="fake",
            frequency="weekly",
            weekdays=[self.other],
            time_hhmm="bad",
        )
        self.assertEqual(
            force_candidates(self.db, self.now, self.prefs, provider_ids={"fake"}),
            [],
        )


if __name__ == "__main__":
    unittest.main()
