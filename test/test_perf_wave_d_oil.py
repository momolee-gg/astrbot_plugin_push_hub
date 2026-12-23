"""性能优化 D 波：油价共享取数缓存（force_due 接入 / 失败缓存 / 跨 tick 复用）。"""

import asyncio
import json
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database, now_iso
from astrbot_plugin_push_hub.hub.delivery import DeliveryService
from astrbot_plugin_push_hub.hub.models import (
    Capabilities,
    SendResult,
    SubscriptionItem,
)
from astrbot_plugin_push_hub.hub.netguard import NetGuardError
from astrbot_plugin_push_hub.hub.provider import Content, ProviderRegistry, Schedule
from astrbot_plugin_push_hub.hub.scheduler import Scheduler
from astrbot_plugin_push_hub.hub.state import FetchShareCache
from astrbot_plugin_push_hub.hub.transports import TransportRegistry
from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider, sources
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    FuelQuote,
    OfficialAdjustment,
    ProvincePrices,
    SourceEmptyError,
    SourceParseError,
    SourceRequestError,
)


class _FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


def make_item(**params):
    merged = {"kind": "regular", "province": "江苏", "show_forecast": True}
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


class FetchShareFailureCacheTest(unittest.IsolatedAsyncioTestCase):
    """失败结果缓存：只缓存明确不可重试失败，超时 / 网络错误 / 空数据不缓存。"""

    async def test_parse_failure_cached_and_reraised_with_same_type_and_message(self):
        cache = FetchShareCache()
        fetcher = mock.Mock(side_effect=SourceParseError("bad page"))
        key = ("src", "2026-12-20")
        for _ in range(2):
            with self.assertRaises(SourceParseError) as ctx:
                await sources.fetch_shared(cache, key, fetcher)
            self.assertEqual(str(ctx.exception), "bad page")
            self.assertNotIsInstance(ctx.exception, SourceEmptyError)
        self.assertEqual(fetcher.call_count, 1)
        self.assertEqual(len(cache), 1)

    async def test_guard_rejection_cached_and_keeps_request_error_type(self):
        cache = FetchShareCache()
        key = sources.showapi_share_key(date(2026, 12, 20), "江苏", "k")
        with mock.patch.object(
            sources, "guarded_request", side_effect=NetGuardError("non-public")
        ) as guarded:
            for _ in range(2):
                with self.assertRaises(SourceRequestError) as ctx:
                    await sources.fetch_shared(
                        cache, key, sources.fetch_showapi_province, "k", "江苏"
                    )
                self.assertIn("出网守卫拒绝", str(ctx.exception))
                self.assertIsInstance(ctx.exception, sources.SourceGuardError)
        # 首次调用 _http_get 默认 retries=1 → 2 次 guarded_request；第二次命中失败缓存不再请求
        self.assertEqual(guarded.call_count, 2)

    async def test_timeout_request_error_and_empty_values_not_cached(self):
        cache = FetchShareCache()
        timeout_fetcher = mock.Mock(side_effect=asyncio.TimeoutError())
        for _ in range(2):
            with self.assertRaises(asyncio.TimeoutError):
                await sources.fetch_shared(
                    cache, ("src", "2026-12-20", "t"), timeout_fetcher
                )
        self.assertEqual(timeout_fetcher.call_count, 2)

        request_fetcher = mock.Mock(side_effect=SourceRequestError("HTTP 503"))
        for _ in range(2):
            with self.assertRaises(SourceRequestError):
                await sources.fetch_shared(
                    cache, ("src", "2026-12-20", "h"), request_fetcher
                )
        self.assertEqual(request_fetcher.call_count, 2)

        empty_list_fetcher = mock.Mock(return_value=[])
        for _ in range(2):
            self.assertEqual(
                await sources.fetch_shared(
                    cache, ("src", "2026-12-20", "e"), empty_list_fetcher
                ),
                [],
            )
        self.assertEqual(empty_list_fetcher.call_count, 2)

        none_fetcher = mock.Mock(return_value=None)
        for _ in range(2):
            self.assertIsNone(
                await sources.fetch_shared(cache, ("src", "2026-12-20", "n"), none_fetcher)
            )
        self.assertEqual(none_fetcher.call_count, 2)

    async def test_empty_data_from_real_parser_not_cached(self):
        cache = FetchShareCache()
        body = json.dumps({"showapi_res_code": 0, "showapi_res_body": {}}).encode("utf-8")
        key = sources.showapi_share_key(date(2026, 12, 20), "江苏", "k")
        with mock.patch.object(
            sources, "guarded_request", return_value=(200, body)
        ) as guarded:
            for _ in range(2):
                with self.assertRaises(SourceEmptyError):
                    await sources.fetch_shared(
                        cache, key, sources.fetch_showapi_province, "k", "江苏"
                    )
        # 空数据不缓存：两次都真实发起请求（DEFAULT_RETRIES=0 成功响应只请求一次/次）
        self.assertEqual(guarded.call_count, 2)

    async def test_failure_ttl_shorter_than_success_ttl(self):
        now = [100.0]
        cache = FetchShareCache(ttl_seconds=300.0, clock=lambda: now[0])
        failing = mock.Mock(side_effect=SourceParseError("bad"))
        with self.assertRaises(SourceParseError):
            await sources.fetch_shared(cache, ("src", "f"), failing)
        now[0] = 100.0 + sources.FETCH_FAILURE_TTL_SECONDS - 1
        with self.assertRaises(SourceParseError):
            await sources.fetch_shared(cache, ("src", "f"), failing)
        self.assertEqual(failing.call_count, 1)
        now[0] = 100.0 + sources.FETCH_FAILURE_TTL_SECONDS
        with self.assertRaises(SourceParseError):
            await sources.fetch_shared(cache, ("src", "f"), failing)
        self.assertEqual(failing.call_count, 2)
        self.assertEqual(sources.FETCH_FAILURE_TTL_SECONDS, 60.0)
        # 成功结果仍按默认 300 秒 TTL 缓存
        succeeding = mock.Mock(return_value="ok")
        now[0] = 1000.0
        self.assertEqual(await sources.fetch_shared(cache, ("src", "s"), succeeding), "ok")
        now[0] = 1000.0 + sources.FETCH_FAILURE_TTL_SECONDS + 1
        self.assertEqual(await sources.fetch_shared(cache, ("src", "s"), succeeding), "ok")
        self.assertEqual(succeeding.call_count, 1)


class ForceDueSharedCacheTest(unittest.IsolatedAsyncioTestCase):
    """force_due 接入同轮 / 跨 tick 共享缓存；fetch_share=None 时行为不变。"""

    @staticmethod
    def _prices():
        return ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")

    async def test_force_due_reuses_showapi_fetched_by_regular_path(self):
        share = FetchShareCache()
        today = date(2026, 12, 21)
        prices = self._prices()
        provider = OilPriceProvider(context={"app_key": "k"})
        provider.force_state = _FakeState()
        with mock.patch.object(
            sources, "fetch_showapi_province", return_value=prices
        ) as fetch:
            got, err = await OilPriceProvider._fetch_showapi_prices(
                {"app_key": "k"}, "江苏", date_obj=today, fetch_share=share
            )
            self.assertEqual(err, "")
            self.assertIs(got, prices)
            triggered = await provider.force_due(
                make_item(), today.isoformat(), fetch_share=share
            )
        self.assertTrue(triggered)
        # 常规路径已取过 -> force_due 命中共享缓存，不再重复取数
        self.assertEqual(fetch.call_count, 1)

    async def test_force_due_reuses_official_records_from_shared_cache(self):
        share = FetchShareCache()
        today = date(2026, 12, 21)
        records = [OfficialAdjustment(date(2026, 11, 27))]
        provider = OilPriceProvider()
        provider.force_state = _FakeState()
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=records
        ) as official:
            first = await sources.fetch_shared(
                share,
                sources.share_key("official", today),
                sources.fetch_official_adjustments,
            )
            self.assertEqual(first, records)
            triggered = await provider.force_due(
                make_item(), today.isoformat(), fetch_share=share
            )
        self.assertTrue(triggered)
        self.assertEqual(official.call_count, 1)

    async def test_force_due_without_fetch_share_keeps_original_behavior(self):
        today = date(2026, 12, 21)
        prices = self._prices()
        with mock.patch.object(
            sources, "fetch_showapi_province", return_value=prices
        ) as fetch:
            for _ in range(2):
                provider = OilPriceProvider(context={"app_key": "k"})
                provider.force_state = _FakeState()
                self.assertTrue(await provider.force_due(make_item(), today.isoformat()))
        # 未传 fetch_share 不共享缓存：两个独立 provider/state 各自取数
        self.assertEqual(fetch.call_count, 2)


# ======================== 调度器跨 tick 复用 ========================

GROUP_UMO = "telegram:GroupMessage:1001"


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


def add_subscription(db, umo=GROUP_UMO):
    ts = now_iso()
    cursor = db.execute(
        "INSERT INTO subscriptions "
        "(target_kind, identity, umo, scope, display_name, status, created_by, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("umo", umo, umo, "group", "测试", "active", "owner", ts, ts),
    )
    return cursor.lastrowid


def add_item(
    db,
    subscription_id,
    *,
    provider_id="probe",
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


class _RecordingTransport:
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


def make_scheduler(db, provider):
    registry = ProviderRegistry()
    registry.register(provider)
    transport = _RecordingTransport()
    transport_registry = TransportRegistry()
    transport_registry.register(transport)
    prefs = make_prefs()
    delivery = DeliveryService(transport_registry, prefs=prefs, db=db)
    scheduler = Scheduler(db=db, registry=registry, prefs=prefs, delivery=delivery)
    return scheduler, transport


class _CacheProbeProvider:
    """build 内用 ctx.fetch_share 取「dated 省份无关源」，用于验证跨 tick 复用与跨天失效。"""

    id = "probe"
    name = "缓存探针"
    capabilities = Capabilities(text=True)
    params = []
    default_schedule = Schedule(frequency="daily", time_hhmm="09:00")
    events = []
    config_fields = []

    def __init__(self):
        self.share_objs = []

    async def build(self, ctx):
        share = getattr(ctx, "fetch_share", None)
        self.share_objs.append(share)
        day = date.fromisoformat(ctx.date)
        records = await sources.fetch_shared(
            share,
            sources.share_key("official", day),
            sources.fetch_official_adjustments,
        )
        tag = str((ctx.params or {}).get("tag") or "")
        return Content(
            provider_id=self.id,
            content_key=f"probe:{ctx.date}:{tag}:{len(records)}",
            date=ctx.date,
            text=f"probe {tag} {ctx.date}",
        )

    async def force_due(self, item, date):
        return False

    def commands(self):
        return []

    def health(self):
        return SimpleNamespace(ready=True, detail="")


class SchedulerCrossTickCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_cross_tick_reuse_and_cross_day_invalidation(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 20, 9, 0)
        add_item(db, sub_id, params={"tag": "a"}, params_key="a", time_hhmm="09:00")
        add_item(db, sub_id, params={"tag": "b"}, params_key="b", time_hhmm="09:05")
        provider = _CacheProbeProvider()
        scheduler, transport = make_scheduler(db, provider)
        records = [OfficialAdjustment(date(2026, 12, 1))]
        with mock.patch.object(
            sources, "fetch_official_adjustments", return_value=records
        ) as fetch_official:
            summary1 = await scheduler.tick(now)
            summary2 = await scheduler.tick(now + timedelta(minutes=5))
            # 同一天的第二个 tick 复用跨 tick 共享缓存，不再重复取数
            self.assertEqual(fetch_official.call_count, 1)
            summary3 = await scheduler.tick(now + timedelta(days=1))
            # 跨天：缓存键含日期，新一天第一次构建重新取数
            self.assertEqual(fetch_official.call_count, 2)
            summary4 = await scheduler.tick(now + timedelta(days=1, minutes=5))
        self.assertEqual(summary1["sent"], 1, summary1)
        self.assertEqual(summary2["sent"], 1, summary2)
        self.assertEqual(summary3["sent"], 1, summary3)
        self.assertEqual(summary4["sent"], 1, summary4)
        self.assertEqual(len(transport.calls), 4)
        # 第二天第二个 tick 仍复用当天共享缓存，取数次数不增加
        self.assertEqual(fetch_official.call_count, 2)
        self.assertEqual(len(provider.share_objs), 4)
        self.assertTrue(
            all(obj is scheduler._shared_fetch_cache() for obj in provider.share_objs)
        )
        # tick 摘要字段保持不变
        self.assertEqual(
            set(summary1),
            {"sent", "failed", "skipped", "quiet", "due", "retried", "forced"},
        )


class _ForceStateProbeProvider:
    """强制触发路径探针：记录 force_state 实例身份与 fetch_share 透传。"""

    id = "force_probe"
    name = "强制探针"
    capabilities = Capabilities(text=True)
    params = []
    default_schedule = Schedule(frequency="weekly", time_hhmm="09:00")
    events = []
    config_fields = []
    force_state = None
    force_config = None
    force_fetch_share = None

    def __init__(self):
        self.state_ids = []
        self.seen_fetch_shares = []
        self.seen_items = []

    def expand_subscribe_params(self, params):
        source = dict(params) if isinstance(params, dict) else {}
        provinces = source.get("province")
        if not isinstance(provinces, list):
            provinces = [provinces or "江苏"]
        out = []
        for province in provinces:
            variant = dict(source)
            variant["province"] = province
            variant["kind"] = "regular"
            out.append(variant)
        return out

    def variant_schedule(self, variant_params, frequency, weekdays, time_hhmm):
        return frequency, list(weekdays or []), time_hhmm

    async def force_due(self, item, date, fetch_share=None):
        self.state_ids.append(id(self.force_state))
        self.seen_fetch_shares.append(fetch_share)
        self.seen_items.append(dict(getattr(item, "params", None) or {}))
        return True

    async def build(self, ctx):
        province = str((ctx.params or {}).get("province") or "")
        return Content(
            provider_id=self.id,
            content_key=f"force_probe:{ctx.date}:{province}",
            date=ctx.date,
            text=f"force {province}",
        )

    def commands(self):
        return []

    def health(self):
        return SimpleNamespace(ready=True, detail="")


class SchedulerForceContextTest(unittest.IsolatedAsyncioTestCase):
    async def test_process_forced_reuses_provider_state_and_passes_fetch_share(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)  # 周一
        add_item(
            db,
            sub_id,
            provider_id="force_probe",
            params={"province": ["江苏", "浙江"]},
            params_key="multi",
            frequency="weekly",
            weekdays=[(now.isoweekday() % 7) + 1],
            time_hhmm="09:00",
        )
        provider = _ForceStateProbeProvider()
        scheduler, transport = make_scheduler(db, provider)
        summary = await scheduler.tick(now)
        self.assertEqual(summary["forced"], 2, summary)
        self.assertEqual(summary["sent"], 2, summary)
        self.assertEqual(len(provider.state_ids), 2)
        # 同一轮 tick 内各候选复用同一 ProviderState 实例
        self.assertEqual(len(set(provider.state_ids)), 1)
        self.assertTrue(provider.force_fetch_share is not None)
        self.assertTrue(
            all(
                share is scheduler._shared_fetch_cache()
                for share in provider.seen_fetch_shares
            )
        )
        self.assertEqual(
            {item.get("province") for item in provider.seen_items}, {"江苏", "浙江"}
        )
        self.assertEqual(len(transport.calls), 2)


if __name__ == "__main__":
    unittest.main()
