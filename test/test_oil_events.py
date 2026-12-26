import json
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database, now_iso
from astrbot_plugin_push_hub.hub.delivery import DeliveryService
from astrbot_plugin_push_hub.hub.models import SendResult
from astrbot_plugin_push_hub.hub.provider import BuildContext, Event, ProviderRegistry
from astrbot_plugin_push_hub.hub.scheduler import Scheduler
from astrbot_plugin_push_hub.hub.state import ProviderState
from astrbot_plugin_push_hub.hub.transports import TransportRegistry
from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider, sources
from astrbot_plugin_push_hub.providers.oil_price.params import EVENT_OFFICIAL
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    OfficialAdjustment,
    SourceError,
)

GROUP_UMO = "telegram:GroupMessage:1001"
FIXED_NOW = datetime(2026, 12, 23, 10, 0)


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


def make_ctx(**overrides):
    data = dict(
        params={},
        date="2026-12-23",
        state=FakeState(),
    )
    data.update(overrides)
    return BuildContext(**data)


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
    frequency="event",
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
    supports_image = False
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


class OilPollEventsTest(unittest.IsolatedAsyncioTestCase):
    async def test_not_landed_returns_empty(self):
        provider = OilPriceProvider()
        state = FakeState()
        ctx = make_ctx(date="2026-12-18", state=state)
        records = [
            OfficialAdjustment(date(2026, 12, 24), -315.0, -305.0),
            OfficialAdjustment(date(2026, 12, 1), 100.0, 100.0),
        ]
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=records):
            events = await provider.poll_events(ctx)
        self.assertEqual(events, [])
        self.assertNotIn(("oil_price", "track:2026-12-23"), state.data)

    async def test_landed_returns_single_event_and_payload(self):
        provider = OilPriceProvider()
        state = FakeState()
        state.set(
            "oil_price",
            "predict:2026-12-23",
            {
                "window_date": "2026-12-23",
                "tier": "range",
                "direction": "down",
                "per_ton": -300.0,
                "per_ton_min": -300.0,
                "per_ton_max": -300.0,
            },
        )
        ctx = make_ctx(date="2026-12-23", state=state)
        records = [OfficialAdjustment(date(2026, 12, 24), -315.0, -305.0)]
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=records
        ) as fetch:
            events = await provider.poll_events(ctx)
        fetch.assert_called_once()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsInstance(event, Event)
        self.assertEqual(event.name, EVENT_OFFICIAL)
        self.assertEqual(event.content_key, "oil:official:2026-12-23")
        self.assertEqual(
            event.payload,
            {
                "window_date": "2026-12-23",
                "effective_date": "2026-12-24",
                "gas_per_ton": -315.0,
                "diesel_per_ton": -305.0,
            },
        )
        track = state.get("oil_price", "track:2026-12-23")
        self.assertIsNotNone(track)
        self.assertAlmostEqual(track["abs_residual"], 15.0)
        self.assertEqual(track["actual"], -315.0)
        self.assertEqual(track["predicted"], -300.0)

    async def test_official_records_cached_per_day(self):
        provider = OilPriceProvider()
        state = FakeState()
        ctx = make_ctx(date="2026-12-23", state=state)
        records = [OfficialAdjustment(date(2026, 12, 24), 120.0, 115.0)]
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=records
        ) as fetch:
            first = await provider.poll_events(ctx)
            second = await provider.poll_events(ctx)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        fetch.assert_called_once()
        self.assertIn(("oil_price", "official_cache:2026-12-23"), state.data)

    async def test_fetch_exception_returns_empty_and_logs_warning(self):
        provider = OilPriceProvider()
        ctx = make_ctx(date="2026-12-23")
        with (
            mock.patch.object(
                sources,
                "fetch_official_adjustments",
                side_effect=SourceError("official down"),
            ),
            mock.patch("astrbot_plugin_push_hub.providers.oil_price.logger") as log,
        ):
            events = await provider.poll_events(ctx)
        self.assertEqual(events, [])
        self.assertTrue(log.warning.called)

    async def test_landed_without_prediction_still_records_track(self):
        provider = OilPriceProvider()
        state = FakeState()
        ctx = make_ctx(date="2026-12-23", state=state)
        records = [OfficialAdjustment(date(2026, 12, 24), 120.0, 115.0)]
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=records):
            events = await provider.poll_events(ctx)
        self.assertEqual(len(events), 1)
        track = state.get("oil_price", "track:2026-12-23")
        # 无预测时不再写 0.0（避免残差守卫误判为「无残差」），写 None
        self.assertIsNone(track["abs_residual"])
        self.assertEqual(track["actual"], 120.0)
        self.assertIsNone(track["predicted"])

    async def test_landed_with_direction_only_prediction_records_null_residual(self):
        provider = OilPriceProvider()
        state = FakeState()
        state.set(
            "oil_price",
            "predict:2026-12-23",
            {
                "window_date": "2026-12-23",
                "tier": "direction",
                "direction": "down",
                "per_ton": None,
                "per_ton_min": None,
                "per_ton_max": None,
            },
        )
        ctx = make_ctx(date="2026-12-23", state=state)
        records = [OfficialAdjustment(date(2026, 12, 24), 120.0, 115.0)]
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=records):
            events = await provider.poll_events(ctx)
        self.assertEqual(len(events), 1)
        track = state.get("oil_price", "track:2026-12-23")
        # 方向档无法给出具体预测值时，残差写 None 而不是 0.0
        self.assertIsNone(track["abs_residual"])
        self.assertIsNone(track["predicted"])
        self.assertEqual(track["actual"], 120.0)

    async def test_effective_day_reissues_missed_window_event(self):
        provider = OilPriceProvider()
        state = FakeState()
        ctx = make_ctx(date="2026-12-25", state=state)
        records = [OfficialAdjustment(date(2026, 12, 25), -275.0, -270.0)]
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=records):
            events = await provider.poll_events(ctx)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.name, EVENT_OFFICIAL)
        self.assertEqual(event.content_key, "oil:official:2026-12-24")
        self.assertEqual(
            event.payload,
            {
                "window_date": "2026-12-24",
                "effective_date": "2026-12-25",
                "gas_per_ton": -275.0,
                "diesel_per_ton": -270.0,
            },
        )

    async def test_window_day_preferred_when_both_dates_hit(self):
        provider = OilPriceProvider()
        state = FakeState()
        ctx = make_ctx(date="2026-12-24", state=state)
        records = [
            OfficialAdjustment(date(2026, 12, 25), -275.0, -270.0),
            OfficialAdjustment(date(2026, 12, 24), -100.0, -100.0),
        ]
        with mock.patch.object(sources, "fetch_official_adjustments", return_value=records):
            events = await provider.poll_events(ctx)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].content_key, "oil:official:2026-12-24")
        self.assertEqual(events[0].payload["effective_date"], "2026-12-25")
        self.assertEqual(events[0].payload["gas_per_ton"], -275.0)


class OilOfficialCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_cache_refetched_when_missing_today_and_tomorrow(self):
        provider = OilPriceProvider()
        state = FakeState()
        today = date(2026, 12, 25)
        state.set(
            "oil_price",
            "official_cache:2026-12-25",
            [{"effective_date": "2026-12-11", "gas_per_ton": 0.0, "diesel_per_ton": 0.0}],
        )
        fresh = [
            OfficialAdjustment(date(2026, 12, 25), -275.0, -270.0),
            OfficialAdjustment(date(2026, 12, 11), 0.0, 0.0),
        ]
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=fresh
        ) as fetch:
            records = await provider._load_official_records(state, today)
        fetch.assert_called_once()
        self.assertEqual(
            [record.effective_date for record in records],
            [date(2026, 12, 25), date(2026, 12, 11)],
        )
        cached = state.get("oil_price", "official_cache:2026-12-25")
        self.assertEqual(cached[0]["effective_date"], "2026-12-25")

    async def test_cache_reused_when_today_or_tomorrow_present(self):
        today = date(2026, 12, 25)
        for target_date in (date(2026, 12, 25), date(2026, 12, 26)):
            with self.subTest(target=target_date):
                provider = OilPriceProvider()
                state = FakeState()
                state.set(
                    "oil_price",
                    "official_cache:2026-12-25",
                    [
                        {
                            "effective_date": target_date.isoformat(),
                            "gas_per_ton": -100.0,
                            "diesel_per_ton": -90.0,
                        }
                    ],
                )
                with mock.patch.object(
                    sources,
                    "fetch_official_adjustments",
                    side_effect=AssertionError("should use cache"),
                ):
                    records = await provider._load_official_records(state, today)
                self.assertEqual(
                    [record.effective_date for record in records], [target_date]
                )


class OilOfficialBuildTest(unittest.IsolatedAsyncioTestCase):
    async def test_official_without_event_returns_none(self):
        provider = OilPriceProvider()
        ctx = make_ctx(params={"kind": "official", "province": "江苏"})
        self.assertIsNone(await provider.build(ctx))

    async def test_official_event_produces_announcement_and_track(self):
        state = FakeState()
        state.set(
            "oil_price",
            "predict:2026-12-23",
            {
                "window_date": "2026-12-23",
                "tier": "range",
                "direction": "down",
                "per_ton": -300.0,
                "per_ton_min": -300.0,
                "per_ton_max": -300.0,
            },
        )
        payload = {
            "window_date": "2026-12-23",
            "effective_date": "2026-12-24",
            "gas_per_ton": -315.0,
            "diesel_per_ton": -305.0,
        }
        event = Event(
            name=EVENT_OFFICIAL,
            content_key="oil:official:2026-12-23",
            payload=payload,
        )
        provider = OilPriceProvider()
        ctx = make_ctx(
            params={"kind": "official", "province": "江苏"},
            date="2026-12-23",
            state=state,
            event=event,
        )
        content = await provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.provider_id, "oil_price")
        self.assertEqual(content.content_key, "oil:official:2026-12-23")
        self.assertEqual(content.date, "2026-12-23")
        # 公告事件同样按 send_mode 出形态（缺省 both → 文字 + 海报）
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertEqual(content.meta["send_mode"], "both")
        self.assertEqual(content.meta["kind"], "official")
        self.assertEqual(content.meta["window_date"], "2026-12-23")
        self.assertEqual(content.meta["effective_date"], "2026-12-24")
        self.assertIn("📢 油价调整公告", content.text)
        self.assertIn("自 12月24日 零时起", content.text)
        self.assertIn("汽油每吨下调 315 元", content.text)
        self.assertIn("柴油每吨下调 305 元", content.text)
        self.assertIn("以国家发改委公告为准", content.text)
        track = state.get("oil_price", "track:2026-12-23")
        self.assertAlmostEqual(track["abs_residual"], 15.0)


class OilOfficialEventSchedulerTest(unittest.IsolatedAsyncioTestCase):
    async def test_event_delivered_once_and_repeat_tick_idempotent(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(
            db,
            sub_id,
            params={
                "kind": "official",
                "province": "江苏",
                "fuels": ["92"],
                "send_mode": "both",
            },
            frequency="event",
        )
        provider = OilPriceProvider()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        config = {"providers": {"oil_price": {"event_poll_seconds": 60}}}
        scheduler, transport = make_scheduler(db, provider, config=config, data_dir=tmp)
        records = [OfficialAdjustment(date(2026, 12, 24), -315.0, -305.0)]
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=records
        ) as fetch:
            summary = await scheduler.tick(FIXED_NOW)
            self.assertEqual(summary["sent"], 1, summary)
            self.assertEqual(len(transport.calls), 1)
            self.assertIn("📢 油价调整公告", transport.calls[0][2])
            self.assertIn("下调 315 元", transport.calls[0][2])
            rows = log_rows(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["item_id"], item_id)
            self.assertEqual(rows[0]["content_key"], "oil:official:2026-12-23")
            self.assertEqual(rows[0]["scheduled_date"], "2026-12-23")
            self.assertEqual(rows[0]["status"], "sent")
            self.assertEqual(fetch.call_count, 1)
            cached = ProviderState(db).get("oil_price", "official_cache:2026-12-23")
            self.assertIsInstance(cached, list)
            self.assertEqual(cached[0]["effective_date"], "2026-12-24")

            summary2 = await scheduler.tick(FIXED_NOW + timedelta(seconds=60))
            self.assertEqual(summary2["sent"], 0, summary2)
            self.assertEqual(summary2["skipped"], 1)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(log_rows(db)), 1)
            self.assertEqual(fetch.call_count, 1)

    async def test_event_not_delivered_again_on_effective_day(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(
            db,
            sub_id,
            params={"kind": "official", "province": "江苏", "fuels": ["92"]},
            frequency="event",
        )
        provider = OilPriceProvider()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        config = {"providers": {"oil_price": {"event_poll_seconds": 60}}}
        scheduler, transport = make_scheduler(db, provider, config=config, data_dir=tmp)
        records = [OfficialAdjustment(date(2026, 12, 25), -275.0, -270.0)]
        window_day = datetime(2026, 12, 24, 10, 0)
        effective_day = datetime(2026, 12, 25, 10, 0)
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=records
        ) as fetch:
            summary = await scheduler.tick(window_day)
            self.assertEqual(summary["sent"], 1, summary)
            self.assertEqual(len(transport.calls), 1)
            self.assertIn("📢 油价调整公告", transport.calls[0][2])
            self.assertIn("下调 275 元", transport.calls[0][2])
            rows = log_rows(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["item_id"], item_id)
            self.assertEqual(rows[0]["content_key"], "oil:official:2026-12-24")
            self.assertEqual(rows[0]["scheduled_date"], "2026-12-24")

            # 生效日当天 poll_events 会再次给出同一 content_key 的补发事件，
            # 调度器按 (item_id, content_key) 跨日判重：不得重复投递
            summary2 = await scheduler.tick(effective_day)
            self.assertEqual(summary2["sent"], 0, summary2)
            self.assertGreaterEqual(summary2["skipped"], 1)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(log_rows(db)), 1)
            self.assertEqual(fetch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
