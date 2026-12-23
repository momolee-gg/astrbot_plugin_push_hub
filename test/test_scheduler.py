import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from astrbot_plugin_push_hub.hub import scheduler as scheduler_module
from astrbot_plugin_push_hub.hub.cache import ContentCache
from astrbot_plugin_push_hub.hub.config import Prefs, quiet_interval_end
from astrbot_plugin_push_hub.hub.db import Database, now_iso
from astrbot_plugin_push_hub.hub.delivery import DeliveryService
from astrbot_plugin_push_hub.hub.models import (
    Capabilities,
    ConfigField,
    ParamSpec,
    SendResult,
    Subscription,
    SubscriptionItem,
)
from astrbot_plugin_push_hub.hub.planner import (
    DueItem,
    build_plans,
    catch_up_deadline,
    due_items,
    parse_hhmm,
    retry_items,
)
from astrbot_plugin_push_hub.hub.planner import variant_key as planner_variant_key
from astrbot_plugin_push_hub.hub.provider import (
    Content,
    Event,
    Health,
    ProviderRegistry,
    Schedule,
)
from astrbot_plugin_push_hub.hub.scheduler import Scheduler
from astrbot_plugin_push_hub.hub.targets import resolve_target
from astrbot_plugin_push_hub.hub.transports import TransportRegistry

GROUP_UMO = "telegram:GroupMessage:1001"
FIXED_NOW = datetime(2026, 12, 17, 8, 0)


class FakeProvider:
    id = "fake"
    name = "Fake"
    capabilities = Capabilities(text=True, image=False, instant_query=True)
    params = [ParamSpec(name="x", label="X", type="bool", default=True)]
    default_schedule = Schedule(frequency="daily", time_hhmm="08:00", weekdays=[])
    events = []
    config_fields = []

    def __init__(self):
        self.build_calls = []
        self.fail_build = False
        self.text = None
        self.image_path = None
        self.form = None

    async def build(self, ctx):
        self.build_calls.append(ctx)
        if self.fail_build:
            raise RuntimeError("build boom")
        text = self.text if self.text is not None else f"内容 {ctx.date} {ctx.time_hhmm}"
        meta = {"form": self.form} if self.form else {}
        return Content(
            provider_id="fake",
            content_key=f"fake:{ctx.date}",
            date=ctx.date,
            text=text,
            image_path=self.image_path,
            meta=meta,
        )

    def validate_config(self, values):
        return values, []

    def health(self):
        return Health(ready=True, detail="")


class RecordingTransport:
    target_kinds = frozenset({"umo"})
    supports_image = False
    max_text_len = 4000

    def __init__(self, fail_times=0, permanent=False, error="send failed"):
        self.calls = []
        self.fail_times = fail_times
        self.permanent = permanent
        self.error = error

    async def send_text(self, target, text):
        self.calls.append(("text", target.umo, text))
        if self.fail_times > 0:
            self.fail_times -= 1
            return SendResult(False, self.error, permanent=self.permanent)
        return SendResult(True)

    async def send_image(self, target, image_path, caption=""):
        self.calls.append(("image", target.umo, image_path))
        return SendResult(False, "no image", permanent=True)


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


def add_subscription(
    db,
    umo=GROUP_UMO,
    *,
    status="active",
    scope="group",
    target_kind="umo",
    identity=None,
):
    ts = now_iso()
    cursor = db.execute(
        "INSERT INTO subscriptions "
        "(target_kind, identity, umo, scope, display_name, status, created_by, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            target_kind,
            identity or umo or "feishu_webhook:x",
            umo,
            scope,
            "测试",
            status,
            "owner",
            ts,
            ts,
        ),
    )
    return cursor.lastrowid


def add_item(
    db,
    subscription_id,
    *,
    provider_id="fake",
    params=None,
    params_key="k1",
    frequency="daily",
    weekdays=None,
    time_hhmm="08:00",
    enabled=1,
    visibility="group",
    owner_sender_id=None,
    cancelled_at=None,
):
    ts = now_iso()
    cursor = db.execute(
        "INSERT INTO subscription_items "
        "(subscription_id, provider_id, params_json, params_key, frequency, "
        "weekdays_json, time_hhmm, enabled, visibility, owner_sender_id, "
        "cancelled_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            subscription_id,
            provider_id,
            json.dumps(params or {}, ensure_ascii=False),
            params_key,
            frequency,
            json.dumps(weekdays or []),
            time_hhmm,
            enabled,
            visibility,
            owner_sender_id,
            cancelled_at,
            ts,
            ts,
        ),
    )
    return cursor.lastrowid


def add_delivery_log(
    db,
    item_id,
    *,
    target_identity=GROUP_UMO,
    content_key="fake:2026-12-17",
    scheduled_date="2026-12-17",
    status="failed",
    attempts=1,
    next_retry_at=None,
    error="send failed",
    provider_id="fake",
    pending_at=None,
    variant_key="",
):
    cursor = db.execute(
        "INSERT INTO delivery_log "
        "(item_id, provider_id, target_identity, content_key, scheduled_date, "
        "status, attempts, next_retry_at, error, pending_at, variant_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            item_id,
            provider_id,
            target_identity,
            content_key,
            scheduled_date,
            status,
            attempts,
            next_retry_at,
            error,
            pending_at,
            variant_key,
        ),
    )
    return cursor.lastrowid


def log_rows(db):
    return [dict(row) for row in db.query("SELECT * FROM delivery_log ORDER BY id")]


def make_scheduler(db, provider=None, transport=None, prefs=None, config=None):
    if provider is None:
        provider = FakeProvider()
    registry = ProviderRegistry()
    registry.register(provider)
    if transport is None:
        transport = RecordingTransport()
    transport_registry = TransportRegistry()
    transport_registry.register(transport)
    if prefs is None:
        prefs = make_prefs()
    delivery = DeliveryService(transport_registry, prefs=prefs, db=db)
    scheduler = Scheduler(
        db=db,
        registry=registry,
        prefs=prefs,
        config=config,
        delivery=delivery,
    )
    return scheduler, provider, transport


class ParseHhmmTest(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_hhmm("08:00"), (8, 0))
        self.assertEqual(parse_hhmm("8:05"), (8, 5))
        self.assertEqual(parse_hhmm("00:00"), (0, 0))
        self.assertEqual(parse_hhmm("23:59"), (23, 59))

    def test_invalid(self):
        for text in ("", "24:00", "08:60", "8", "08:00:00", "ab:cd", None, 800):
            self.assertIsNone(parse_hhmm(text))


class PlannerDueItemsTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.prefs = make_prefs()
        self.sub_id = add_subscription(self.db)

    def _due(self, now=FIXED_NOW, prefs=None):
        return due_items(self.db, now, prefs or self.prefs)

    def test_daily_due_at_time_and_within_catch_up(self):
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="08:00")
        add_item(self.db, self.sub_id, params_key="k2", time_hhmm="07:00")
        due = self._due()
        self.assertEqual([d.item.params_key for d in due], ["k1", "k2"])
        self.assertEqual(due[0].scheduled_date, "2026-12-17")
        self.assertEqual(due[0].scheduled_at, datetime(2026, 12, 17, 8, 0))
        self.assertEqual(due[1].scheduled_at, datetime(2026, 12, 17, 7, 0))
        self.assertEqual(due[0].subscription.umo, GROUP_UMO)
        self.assertEqual(due[0].subscription.id, self.sub_id)

    def test_cancelled_item_excluded(self):
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="08:00")
        add_item(
            self.db,
            self.sub_id,
            params_key="k2",
            time_hhmm="08:00",
            cancelled_at=now_iso(),
        )
        due = self._due()
        self.assertEqual([d.item.params_key for d in due], ["k1"])

    def test_daily_not_due_before_time(self):
        add_item(self.db, self.sub_id, time_hhmm="08:01")
        self.assertEqual(self._due(), [])
        add_item(self.db, self.sub_id, params_key="k2", time_hhmm="08:05")
        self.assertEqual(self._due(), [])

    def test_catch_up_boundary_inclusive(self):
        add_item(self.db, self.sub_id, time_hhmm="06:00")
        self.assertEqual(len(self._due()), 1)
        self.db.execute("DELETE FROM subscription_items")
        add_item(self.db, self.sub_id, time_hhmm="05:59")
        self.assertEqual(self._due(), [])

    def test_catch_up_zero(self):
        prefs = make_prefs(catch_up_minutes=0)
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="08:00")
        add_item(self.db, self.sub_id, params_key="k2", time_hhmm="07:59")
        due = self._due(prefs=prefs)
        self.assertEqual([d.item.params_key for d in due], ["k1"])

    def test_weekly_matching_weekday_and_empty_weekdays(self):
        weekday = FIXED_NOW.isoweekday()
        other = 1 if weekday != 1 else 2
        add_item(
            self.db, self.sub_id, time_hhmm="08:00", frequency="weekly", weekdays=[weekday]
        )
        add_item(
            self.db,
            self.sub_id,
            params_key="k2",
            time_hhmm="08:00",
            frequency="weekly",
            weekdays=[other],
        )
        add_item(
            self.db,
            self.sub_id,
            params_key="k3",
            time_hhmm="08:00",
            frequency="weekly",
            weekdays=[],
        )
        due = self._due()
        self.assertEqual([d.item.params_key for d in due], ["k1", "k3"])

    def test_off_and_event_not_scheduled(self):
        add_item(self.db, self.sub_id, params_key="k1", frequency="off")
        add_item(self.db, self.sub_id, params_key="k2", frequency="event")
        self.assertEqual(self._due(), [])

    def test_disabled_item_inactive_subscription_and_non_umo_excluded(self):
        add_item(self.db, self.sub_id, params_key="k1", enabled=0)
        paused = add_subscription(self.db, "telegram:GroupMessage:2002", status="paused")
        add_item(self.db, paused, params_key="k1")
        webhook = add_subscription(
            self.db,
            None,
            target_kind="feishu_webhook",
            identity="feishu_webhook:abc",
        )
        add_item(self.db, webhook, params_key="k1")
        self.assertEqual(self._due(), [])

    def test_blocked_target_excluded(self):
        add_item(self.db, self.sub_id)
        prefs = make_prefs(blocked_targets=[GROUP_UMO])
        self.assertEqual(self._due(prefs=prefs), [])

    def test_existing_delivery_log_same_day_skipped(self):
        item_id = add_item(self.db, self.sub_id)
        add_delivery_log(
            self.db,
            item_id,
            status="failed",
            next_retry_at="2026-12-17T08:05:00",
        )
        self.assertEqual(self._due(), [])

    def test_delivery_log_other_day_does_not_skip(self):
        item_id = add_item(self.db, self.sub_id)
        add_delivery_log(
            self.db,
            item_id,
            content_key="fake:2026-12-16",
            scheduled_date="2026-12-16",
            status="sent",
        )
        self.assertEqual(len(self._due()), 1)

    def test_invalid_time_skipped(self):
        add_item(self.db, self.sub_id, time_hhmm="bad")
        self.assertEqual(self._due(), [])

    def test_ordered_by_item_id(self):
        add_item(self.db, self.sub_id, params_key="k1")
        add_item(self.db, self.sub_id, params_key="k2")
        add_item(self.db, self.sub_id, params_key="k3")
        self.assertEqual([d.item.params_key for d in self._due()], ["k1", "k2", "k3"])


class QuietHoursCatchUpTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.sub_id = add_subscription(self.db)
        self.prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=120)

    def test_quiet_interval_end_boundaries_and_off(self):
        # 跨日静默：23:30 所在区间到次日 07:00 结束；05:00 所在区间当日 07:00 结束
        self.assertEqual(
            quiet_interval_end("23:00-07:00", datetime(2026, 12, 18, 23, 30)),
            datetime(2026, 12, 19, 7, 0),
        )
        self.assertEqual(
            quiet_interval_end("23:00-07:00", datetime(2026, 12, 18, 5, 0)),
            datetime(2026, 12, 18, 7, 0),
        )
        self.assertIsNone(quiet_interval_end("23:00-07:00", datetime(2026, 12, 18, 7, 0)))
        self.assertEqual(
            quiet_interval_end("07:00-09:00", datetime(2026, 12, 18, 8, 0)),
            datetime(2026, 12, 18, 9, 0),
        )
        self.assertIsNone(quiet_interval_end("off", datetime(2026, 12, 18, 5, 0)))
        self.assertIsNone(quiet_interval_end("12:00-12:00", datetime(2026, 12, 18, 12, 0)))
        self.assertIsNone(quiet_interval_end("bad", datetime(2026, 12, 18, 12, 0)))

    def test_catch_up_deadline_starts_from_quiet_end(self):
        # 05:00 在静默内：截止 = 07:00 + 120 分钟 = 09:00
        self.assertEqual(
            catch_up_deadline(datetime(2026, 12, 18, 5, 0), self.prefs),
            datetime(2026, 12, 18, 9, 0),
        )
        # 23:30 在静默内：截止 = 次日 07:00 + 120 分钟 = 次日 09:00
        self.assertEqual(
            catch_up_deadline(datetime(2026, 12, 18, 23, 30), self.prefs),
            datetime(2026, 12, 19, 9, 0),
        )
        # 不在静默内：保持 计划时刻 + 补投窗口
        self.assertEqual(
            catch_up_deadline(datetime(2026, 12, 18, 9, 0), self.prefs),
            datetime(2026, 12, 18, 11, 0),
        )
        off_prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        self.assertEqual(
            catch_up_deadline(datetime(2026, 12, 18, 5, 0), off_prefs),
            datetime(2026, 12, 18, 7, 0),
        )

    def test_due_items_quiet_plan_uses_quiet_end_as_catch_up_base(self):
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="05:00")
        # 07:00 之前 tick 由静默早退挡住；07:00:30 在新窗口内
        self.assertEqual(
            len(due_items(self.db, datetime(2026, 12, 18, 7, 0, 30), self.prefs)),
            1,
        )
        # 补投窗口右边界闭区间：09:00 仍在窗口内，09:00:01 超出
        self.assertEqual(
            len(due_items(self.db, datetime(2026, 12, 18, 9, 0), self.prefs)),
            1,
        )
        self.assertEqual(
            due_items(self.db, datetime(2026, 12, 18, 9, 0, 1), self.prefs), []
        )

    def test_due_items_plan_2330_deadline_extends_to_next_day(self):
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="23:30")
        due = due_items(self.db, datetime(2026, 12, 18, 23, 45), self.prefs)
        self.assertEqual([d.item.params_key for d in due], ["k1"])
        self.assertEqual(
            catch_up_deadline(datetime(2026, 12, 18, 23, 30), self.prefs),
            datetime(2026, 12, 19, 9, 0),
        )

    def test_due_items_quiet_off_and_outside_quiet_unchanged(self):
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="05:00")
        off_prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        # quiet_hours=off：仍按 计划时刻 + 120 分钟（截止 07:00），07:00:30 已过期
        self.assertEqual(
            len(due_items(self.db, datetime(2026, 12, 18, 7, 0), off_prefs)),
            1,
        )
        self.assertEqual(
            due_items(self.db, datetime(2026, 12, 18, 7, 0, 30), off_prefs), []
        )
        # 计划时刻 09:00 不在静默内：补投窗口仍为 计划时刻 + 120 分钟（截止 11:00）
        self.db.execute("DELETE FROM subscription_items")
        add_item(self.db, self.sub_id, params_key="k2", time_hhmm="09:00")
        self.assertEqual(
            len(due_items(self.db, datetime(2026, 12, 18, 10, 59, 59), self.prefs)),
            1,
        )
        self.assertEqual(
            due_items(self.db, datetime(2026, 12, 18, 11, 0, 1), self.prefs), []
        )


class CrossDayCatchUpPlannerTest(unittest.TestCase):
    """跨零点补投回溯：到期候选从仅今天扩展为昨天 + 今天（仅回溯 1 天）。"""

    def setUp(self):
        self.db = make_db()
        self.sub_id = add_subscription(self.db)

    def test_plan_2330_no_quiet_lookback_until_0130(self):
        prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="23:30")

        due = due_items(self.db, datetime(2026, 12, 19, 0, 30), prefs)
        self.assertEqual([d.item.params_key for d in due], ["k1"])
        self.assertEqual(due[0].scheduled_date, "2026-12-18")
        self.assertEqual(due[0].scheduled_at, datetime(2026, 12, 18, 23, 30))

        # 截止次日 01:30：之前仍补投，01:30 起不再补投
        self.assertEqual(
            len(due_items(self.db, datetime(2026, 12, 19, 1, 29, 59), prefs)), 1
        )
        self.assertEqual(due_items(self.db, datetime(2026, 12, 19, 1, 30), prefs), [])
        self.assertEqual(due_items(self.db, datetime(2026, 12, 19, 1, 30, 1), prefs), [])

    def test_plan_2330_quiet_23_07_lookback_0700_to_0900(self):
        prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=120)
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="23:30")

        due = due_items(self.db, datetime(2026, 12, 19, 7, 0, 30), prefs)
        self.assertEqual([d.item.params_key for d in due], ["k1"])
        self.assertEqual(due[0].scheduled_date, "2026-12-18")
        self.assertEqual(due[0].scheduled_at, datetime(2026, 12, 18, 23, 30))
        self.assertEqual(
            len(due_items(self.db, datetime(2026, 12, 19, 8, 59, 59), prefs)), 1
        )
        # 截止 = 静默结束 07:00 + 120 分钟 = 09:00
        self.assertEqual(due_items(self.db, datetime(2026, 12, 19, 9, 0), prefs), [])
        self.assertEqual(due_items(self.db, datetime(2026, 12, 19, 9, 0, 1), prefs), [])

    def test_yesterday_already_delivered_not_repeated(self):
        prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        item_id = add_item(self.db, self.sub_id, time_hhmm="23:30")
        add_delivery_log(
            self.db,
            item_id,
            content_key="fake:2026-12-18",
            scheduled_date="2026-12-18",
            status="sent",
        )
        self.assertEqual(due_items(self.db, datetime(2026, 12, 19, 0, 30), prefs), [])

    def test_today_and_yesterday_same_tick_have_distinct_scheduled_dates(self):
        prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=1440)
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="23:30")
        # 昨天 23:30 截止 = 今天 07:00 + 1440 分钟 = 明天 07:00；今天 23:30 也已到期
        due = due_items(self.db, datetime(2026, 12, 19, 23, 30), prefs)
        self.assertEqual(len(due), 2)
        self.assertEqual([d.scheduled_date for d in due], ["2026-12-18", "2026-12-19"])
        self.assertEqual(
            [d.scheduled_at for d in due],
            [datetime(2026, 12, 18, 23, 30), datetime(2026, 12, 19, 23, 30)],
        )

    def test_weekly_uses_candidate_date_weekday(self):
        prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        # 2026-12-19 是周六(6)，昨天 2026-12-18 是周五(5)
        add_item(
            self.db,
            self.sub_id,
            params_key="k1",
            frequency="weekly",
            weekdays=[6],
            time_hhmm="23:30",
        )
        # 昨天周五不命中周几：不回溯；今天周六 23:30 尚未到点
        self.assertEqual(due_items(self.db, datetime(2026, 12, 19, 0, 30), prefs), [])
        # 今天周六命中周几：到达 23:30 后按今天投递
        due_today = due_items(self.db, datetime(2026, 12, 19, 23, 30), prefs)
        self.assertEqual([d.scheduled_date for d in due_today], ["2026-12-19"])

        self.db.execute("DELETE FROM subscription_items")
        add_item(
            self.db,
            self.sub_id,
            params_key="k2",
            frequency="weekly",
            weekdays=[5],
            time_hhmm="23:30",
        )
        due_yesterday = due_items(self.db, datetime(2026, 12, 19, 0, 30), prefs)
        self.assertEqual([d.scheduled_date for d in due_yesterday], ["2026-12-18"])
        self.assertEqual(due_yesterday[0].scheduled_at, datetime(2026, 12, 18, 23, 30))

    def test_only_one_day_lookback(self):
        prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=1440)
        add_item(self.db, self.sub_id, params_key="k1", time_hhmm="23:30")
        # 2 天前（12-18）的补投截止 12-20 07:00 仍晚于 now，但只回溯 1 天
        due = due_items(self.db, datetime(2026, 12, 20, 0, 30), prefs)
        self.assertEqual([d.scheduled_date for d in due], ["2026-12-19"])


class CrossDayCatchUpTickTest(unittest.IsolatedAsyncioTestCase):
    """跨零点补投回溯在 Scheduler.tick 全链路的落库与幂等。"""

    async def test_plan_2330_no_quiet_delivers_previous_day_and_stops_after_0130(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="23:30")
        prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        summary = await scheduler.tick(datetime(2026, 12, 19, 0, 30))
        self.assertEqual(summary["due"], 1)
        self.assertEqual(summary["sent"], 1)
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scheduled_date"], "2026-12-18")
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(provider.build_calls[0].date, "2026-12-18")

        # 再次 tick 幂等：昨天排期已投递，不再重复
        summary2 = await scheduler.tick(datetime(2026, 12, 19, 0, 31))
        self.assertEqual(summary2["due"], 0)
        self.assertEqual(summary2["sent"], 0)
        self.assertEqual(len(log_rows(db)), 1)
        self.assertEqual(len(transport.calls), 1)

        # 超过补投截止（次日 01:30）不再补投
        db2 = make_db()
        sub2 = add_subscription(db2)
        add_item(db2, sub2, time_hhmm="23:30")
        scheduler2, _provider2, transport2 = make_scheduler(db2, prefs=prefs)
        expired = await scheduler2.tick(datetime(2026, 12, 19, 1, 30, 1))
        self.assertEqual(expired["due"], 0)
        self.assertEqual(expired["sent"], 0)
        self.assertEqual(transport2.calls, [])
        self.assertEqual(log_rows(db2), [])

    async def test_plan_2330_quiet_23_07_delivers_after_quiet_end(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="23:30")
        prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=120)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        before = await scheduler.tick(datetime(2026, 12, 19, 6, 59, 30))
        self.assertTrue(before["quiet"])
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db), [])

        after = await scheduler.tick(datetime(2026, 12, 19, 7, 30))
        self.assertFalse(after["quiet"])
        self.assertEqual(after["due"], 1)
        self.assertEqual(after["sent"], 1)
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scheduled_date"], "2026-12-18")

        # 09:00 之后（静默结束 + 120 分钟）不再补投
        db2 = make_db()
        sub2 = add_subscription(db2)
        add_item(db2, sub2, time_hhmm="23:30")
        scheduler2, _provider2, transport2 = make_scheduler(db2, prefs=prefs)
        expired = await scheduler2.tick(datetime(2026, 12, 19, 9, 0, 1))
        self.assertEqual(expired["due"], 0)
        self.assertEqual(expired["sent"], 0)
        self.assertEqual(transport2.calls, [])
        self.assertEqual(log_rows(db2), [])

    async def test_previous_day_sent_then_next_day_not_duplicated(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="23:30")
        prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        first = await scheduler.tick(datetime(2026, 12, 18, 23, 30))
        self.assertEqual(first["sent"], 1)
        self.assertEqual(len(log_rows(db)), 1)

        second = await scheduler.tick(datetime(2026, 12, 19, 0, 30))
        self.assertEqual(second["due"], 0)
        self.assertEqual(second["sent"], 0)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(log_rows(db)), 1)

    async def test_today_and_yesterday_due_in_same_tick_logged_separately(self):
        db = make_db()
        sub_id = add_subscription(db)
        # A: 昨天 23:30 的补投（截止今天 01:30）；B: 今天 00:30 的正常排期
        add_item(db, sub_id, params_key="k1", time_hhmm="23:30")
        add_item(db, sub_id, params_key="k2", time_hhmm="00:30")
        prefs = make_prefs(quiet_hours="off", catch_up_minutes=120)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        summary = await scheduler.tick(datetime(2026, 12, 19, 0, 30))
        self.assertEqual(summary["due"], 2)
        self.assertEqual(summary["sent"], 2)
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            sorted(row["scheduled_date"] for row in rows),
            ["2026-12-18", "2026-12-19"],
        )
        self.assertEqual(len(transport.calls), 2)
        # 同一 provider+params 分组共享一次构建，但两条投递日志按各自 scheduled_date 落库
        self.assertEqual(len(provider.build_calls), 1)


class PlannerRetryItemsTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.prefs = make_prefs()
        self.sub_id = add_subscription(self.db)
        self.item_id = add_item(self.db, self.sub_id)

    def _retry(self, now=FIXED_NOW, prefs=None):
        return retry_items(self.db, now, prefs or self.prefs)

    def test_due_retry_item_fields(self):
        log_id = add_delivery_log(
            self.db,
            self.item_id,
            content_key="fake:2026-12-17",
            next_retry_at="2026-12-17T07:55:00",
            attempts=1,
        )
        items = self._retry()
        self.assertEqual(len(items), 1)
        retry = items[0]
        self.assertEqual(retry.log_id, log_id)
        self.assertEqual(retry.content_key, "fake:2026-12-17")
        self.assertEqual(retry.attempts, 1)
        self.assertEqual(retry.scheduled_date, "2026-12-17")
        self.assertEqual(retry.item.id, self.item_id)
        self.assertEqual(retry.subscription.id, self.sub_id)
        self.assertEqual(retry.subscription.umo, GROUP_UMO)

    def test_cancelled_item_not_retried(self):
        add_delivery_log(
            self.db,
            self.item_id,
            content_key="k-cancel",
            next_retry_at="2026-12-17T07:55:00",
            attempts=1,
        )
        self.assertEqual(len(self._retry()), 1)
        self.db.execute(
            "UPDATE subscription_items SET cancelled_at = ? WHERE id = ?",
            ("2026-12-17T07:59:00", self.item_id),
        )
        self.assertEqual(self._retry(), [])

    def test_boundary_equal_now_included(self):
        add_delivery_log(
            self.db,
            self.item_id,
            content_key="k-eq",
            next_retry_at="2026-12-17T08:00:00",
        )
        self.assertEqual(len(self._retry()), 1)

    def test_filters_future_null_status_attempts(self):
        add_delivery_log(
            self.db,
            self.item_id,
            content_key="k-future",
            next_retry_at="2026-12-17T08:05:00",
        )
        add_delivery_log(self.db, self.item_id, content_key="k-null", next_retry_at=None)
        add_delivery_log(
            self.db,
            self.item_id,
            content_key="k-pending",
            status="pending",
            next_retry_at="2026-12-17T07:00:00",
        )
        add_delivery_log(
            self.db,
            self.item_id,
            content_key="k-sent",
            status="sent",
            next_retry_at="2026-12-17T07:00:00",
        )
        add_delivery_log(
            self.db,
            self.item_id,
            content_key="k-max",
            attempts=3,
            next_retry_at="2026-12-17T07:00:00",
        )
        self.assertEqual(self._retry(), [])

    def test_retry_max_zero_returns_none(self):
        add_delivery_log(
            self.db,
            self.item_id,
            next_retry_at="2026-12-17T07:00:00",
        )
        self.assertEqual(self._retry(prefs=make_prefs(retry_max=0)), [])

    def test_blocked_disabled_inactive_excluded(self):
        blocked_sub = add_subscription(self.db, "telegram:GroupMessage:9999")
        blocked_item = add_item(self.db, blocked_sub, params_key="kb")
        add_delivery_log(
            self.db,
            blocked_item,
            target_identity="telegram:GroupMessage:9999",
            content_key="k-blocked",
            next_retry_at="2026-12-17T07:00:00",
        )
        # 同一 item 的其他失败行（未被排除）
        add_delivery_log(
            self.db,
            self.item_id,
            content_key="k-ok",
            next_retry_at="2026-12-17T07:00:00",
        )
        disabled_item = add_item(self.db, self.sub_id, params_key="k-disabled", enabled=0)
        add_delivery_log(
            self.db,
            disabled_item,
            content_key="k-disabled",
            next_retry_at="2026-12-17T07:00:00",
        )
        paused_sub = add_subscription(
            self.db, "telegram:GroupMessage:3003", status="paused"
        )
        paused_item = add_item(self.db, paused_sub, params_key="k-paused")
        add_delivery_log(
            self.db,
            paused_item,
            target_identity="telegram:GroupMessage:3003",
            content_key="k-paused",
            next_retry_at="2026-12-17T07:00:00",
        )
        prefs = make_prefs(blocked_targets=["telegram:GroupMessage:9999"])
        items = self._retry(prefs=prefs)
        self.assertEqual([r.content_key for r in items], ["k-ok"])

    def test_ordered_by_log_id(self):
        first = add_delivery_log(
            self.db,
            self.item_id,
            content_key="k1",
            next_retry_at="2026-12-17T07:00:00",
        )
        second = add_delivery_log(
            self.db,
            self.item_id,
            content_key="k2",
            next_retry_at="2026-12-17T07:00:00",
        )
        self.assertEqual([r.log_id for r in self._retry()], [first, second])


class BuildPlansTest(unittest.TestCase):
    def _due(self, item_id, provider_id, params_key):
        from astrbot_plugin_push_hub.hub.models import Subscription, SubscriptionItem

        return DueItem(
            item=SubscriptionItem(
                id=item_id,
                subscription_id=1,
                provider_id=provider_id,
                params_key=params_key,
            ),
            subscription=Subscription(id=1, umo=GROUP_UMO),
            scheduled_date="2026-12-17",
            scheduled_at=FIXED_NOW,
        )

    def test_groups_by_provider_and_params_key_preserving_order(self):
        a = self._due(1, "p1", "k1")
        b = self._due(2, "p2", "k2")
        c = self._due(3, "p1", "k1")
        d = self._due(4, "p1", "k2")
        plans = build_plans([a, b, c, d])
        self.assertEqual(
            [(p.provider_id, p.params_key) for p in plans],
            [
                ("p1", "k1"),
                ("p2", "k2"),
                ("p1", "k2"),
            ],
        )
        self.assertEqual([item.item.id for item in plans[0].items], [1, 3])
        self.assertEqual([item.item.id for item in plans[1].items], [2])
        self.assertEqual([item.item.id for item in plans[2].items], [4])


class VariantProvider:
    """测试用多选变体源：kind × province 展开，official 事件触发，monthly 每日构建仅 1 日产出。"""

    id = "variant"
    name = "变体源"
    capabilities = Capabilities(text=True, image=False, instant_query=True)
    params = [
        ParamSpec(
            name="kind",
            label="类型",
            type="multiselect",
            options=[
                {"label": "常规", "value": "regular"},
                {"label": "公告", "value": "official"},
                {"label": "月度", "value": "monthly"},
            ],
            default=["regular"],
            required=True,
        ),
        ParamSpec(
            name="province",
            label="省份",
            type="multiselect",
            options=["江苏", "浙江"],
            default=["江苏"],
            required=True,
        ),
    ]
    default_schedule = Schedule(frequency="daily", time_hhmm="09:00", weekdays=[])
    events = ["official_event"]
    config_fields = []

    def __init__(self):
        self.build_calls = []
        self.fail_for = set()
        self.events_to_return = []
        self.poll_calls = 0
        self.force_provinces = set()

    @staticmethod
    def _values(raw, default):
        if isinstance(raw, (list, tuple)):
            values = [str(item) for item in raw if str(item).strip()]
        elif raw in (None, ""):
            values = []
        else:
            values = [str(raw)]
        return values or [default]

    def expand_subscribe_params(self, params):
        source = dict(params) if isinstance(params, dict) else {}
        kinds = self._values(source.get("kind"), "regular")
        ordered = [kind for kind in ("regular", "official", "monthly") if kind in kinds]
        provinces = self._values(source.get("province"), "江苏")
        variants = []
        for kind in ordered or ["regular"]:
            if kind == "official":
                variant = dict(source)
                variant["kind"] = kind
                variant["province"] = provinces[0]
                variants.append(variant)
                continue
            for province in provinces:
                variant = dict(source)
                variant["kind"] = kind
                variant["province"] = province
                variants.append(variant)
        return variants

    def variant_schedule(self, variant_params, frequency, weekdays, time_hhmm):
        kind = str((variant_params or {}).get("kind") or "regular")
        if kind == "official":
            return "event", [], time_hhmm
        if kind == "monthly":
            return "daily", [], time_hhmm
        return frequency, list(weekdays or []), time_hhmm

    async def force_due(self, item, date):
        params = getattr(item, "params", None)
        if not isinstance(params, dict):
            return False
        if str(params.get("kind") or "") != "regular":
            return False
        return str(params.get("province") or "") in self.force_provinces

    async def build(self, ctx):
        self.build_calls.append(ctx)
        params = ctx.params if isinstance(ctx.params, dict) else {}
        kind = params.get("kind")
        province = params.get("province")
        if (kind, province) in self.fail_for or kind in self.fail_for:
            raise RuntimeError(f"build boom {kind} {province}")
        if kind == "official" and getattr(ctx, "event", None) is None:
            return None
        if kind == "monthly":
            day = int(str(ctx.date).split("-")[2])
            if day != 1:
                return None
        return Content(
            provider_id=self.id,
            content_key=f"variant:{kind}:{province}:{ctx.date}",
            date=ctx.date,
            text=f"{kind} {province} {ctx.date}",
        )

    async def poll_events(self, ctx):
        self.poll_calls += 1
        return list(self.events_to_return)

    def validate_config(self, values):
        return values, []

    def health(self):
        return Health(ready=True, detail="")


class SharedContentKeyVariantProvider(VariantProvider):
    """content_key 不含变体维度，用于验证 v6 唯一键含 variant_key 后的同日多变体落库。"""

    async def build(self, ctx):
        content = await super().build(ctx)
        if content is None:
            return None
        content.content_key = f"shared:{ctx.date}"
        return content


class MultiVariantSchedulingTest(unittest.IsolatedAsyncioTestCase):
    def _item(
        self, db, sub_id, *, params, frequency="daily", weekdays=None, time_hhmm="09:00"
    ):
        return add_item(
            db,
            sub_id,
            provider_id="variant",
            params=params,
            params_key="variant-multi",
            frequency=frequency,
            weekdays=weekdays,
            time_hhmm=time_hhmm,
        )

    async def test_single_multi_item_regular_provinces_same_day_and_idempotent(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = self._item(
            db,
            sub_id,
            params={
                "kind": ["regular", "monthly", "official"],
                "province": ["江苏", "浙江"],
            },
        )
        provider = VariantProvider()
        scheduler, provider, transport = make_scheduler(db, provider)
        now = datetime(2026, 12, 17, 9, 0)

        due = due_items(db, now, make_prefs(), registry=scheduler.registry)
        self.assertEqual(len(due), 4)
        self.assertNotIn("official", {due_item.variant.get("kind") for due_item in due})
        self.assertTrue(all(due_item.variant_key for due_item in due))

        summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["skipped"], 2)  # 月度变体非 1 日构建返回 None
        regular_contexts = [
            ctx for ctx in provider.build_calls if ctx.params.get("kind") == "regular"
        ]
        self.assertEqual(
            {ctx.params["province"] for ctx in regular_contexts}, {"江苏", "浙江"}
        )
        self.assertTrue(
            all(isinstance(ctx.params["kind"], str) for ctx in regular_contexts)
        )
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["item_id"] for row in rows}, {item_id})
        self.assertEqual({row["status"] for row in rows}, {"sent"})
        self.assertEqual(len({row["content_key"] for row in rows}), 2)
        self.assertTrue(all(row["variant_key"] for row in rows))
        self.assertEqual(len({row["variant_key"] for row in rows}), 2)
        self.assertEqual(len(transport.calls), 2)

        calls_before = len(provider.build_calls)
        summary2 = await scheduler.tick(now + timedelta(seconds=30))
        self.assertEqual(summary2["sent"], 0)
        self.assertEqual(summary2["skipped"], 2)  # 仅月度变体再次跳过
        self.assertEqual(len(log_rows(db)), 2)
        self.assertEqual(len(transport.calls), 2)
        # 已投递的 regular 变体不再构建
        new_calls = provider.build_calls[calls_before:]
        self.assertTrue(all(ctx.params.get("kind") == "monthly" for ctx in new_calls))

    async def test_monthly_variant_runs_on_first_day_even_weekly_nonmatching(self):
        db = make_db()
        sub_id = add_subscription(db)
        self._item(
            db,
            sub_id,
            params={"kind": ["monthly"], "province": ["江苏", "浙江"]},
            frequency="weekly",
            weekdays=[1],  # 2026-12-01 为周二，非匹配日
        )
        provider = VariantProvider()
        scheduler, provider, transport = make_scheduler(db, provider)

        non_first = datetime(2026, 12, 2, 9, 0)
        summary = await scheduler.tick(non_first)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["skipped"], 2)
        self.assertEqual(log_rows(db), [])

        first_day = datetime(2026, 12, 1, 9, 0)
        summary2 = await scheduler.tick(first_day)
        self.assertEqual(summary2["sent"], 2)
        self.assertEqual(len(transport.calls), 2)
        monthly_contexts = [
            ctx for ctx in provider.build_calls if ctx.params.get("kind") == "monthly"
        ]
        self.assertEqual(
            {ctx.date for ctx in monthly_contexts}, {"2026-12-01", "2026-12-02"}
        )
        self.assertEqual(
            {
                ctx.params["province"]
                for ctx in monthly_contexts
                if ctx.date == "2026-12-01"
            },
            {"江苏", "浙江"},
        )
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["status"] for row in rows}, {"sent"})

    async def test_official_variant_event_once_not_blocking_regular_plan(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = self._item(
            db,
            sub_id,
            params={"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
            frequency="daily",
        )
        provider = VariantProvider()
        provider.events_to_return = [
            Event(name="official_event", content_key="official:event:1", payload={})
        ]
        scheduler, provider, transport = make_scheduler(db, provider)
        now = datetime(2026, 12, 17, 9, 0)

        summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 3)
        self.assertEqual(summary["failed"], 0)
        official_calls = [
            ctx for ctx in provider.build_calls if ctx.params.get("kind") == "official"
        ]
        self.assertEqual(len(official_calls), 1)
        self.assertIsNotNone(official_calls[0].event)
        self.assertEqual(official_calls[0].params["province"], "江苏")
        rows = log_rows(db)
        self.assertEqual(len(rows), 3)
        official_rows = [row for row in rows if row["content_key"] == "official:event:1"]
        self.assertEqual(len(official_rows), 1)
        self.assertEqual(official_rows[0]["item_id"], item_id)
        self.assertTrue(official_rows[0]["variant_key"])
        self.assertIn('"official"', official_rows[0]["variant_key"])
        regular_rows = [
            row for row in rows if row["content_key"].startswith("variant:regular:")
        ]
        self.assertEqual(len(regular_rows), 2)

        summary2 = await scheduler.tick(now + timedelta(seconds=600))
        self.assertEqual(summary2["sent"], 0)

    async def test_event_does_not_block_forced_regular_and_force_is_per_province(self):
        db = make_db()
        sub_id = add_subscription(db)
        now = datetime(2026, 12, 21, 9, 0)
        other = (now.isoweekday() % 7) + 1
        self._item(
            db,
            sub_id,
            params={"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
            frequency="weekly",
            weekdays=[other],
            time_hhmm="09:00",
        )
        provider = VariantProvider()
        provider.events_to_return = [
            Event(name="official_event", content_key="official:event:2", payload={})
        ]
        scheduler, provider, transport = make_scheduler(db, provider)

        summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["forced"], 0)
        self.assertEqual(log_rows(db)[0]["content_key"], "official:event:2")
        official_variant_key = log_rows(db)[0]["variant_key"]
        self.assertIn('"official"', official_variant_key)

        # 事件之后同日：regular 江苏在窗口内仍可被强制推送
        provider.force_provinces = {"江苏"}
        summary2 = await scheduler.tick(now + timedelta(seconds=30))
        self.assertEqual(summary2["forced"], 1)
        self.assertEqual(summary2["sent"], 1)
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        regular_rows = [row for row in rows if '"regular"' in row["variant_key"]]
        self.assertEqual(len(regular_rows), 1)
        self.assertIn('"江苏"', regular_rows[0]["variant_key"])
        self.assertNotEqual(rows[0]["variant_key"], rows[1]["variant_key"])

        # 再 tick 不重复推；浙江不在窗口不推
        summary3 = await scheduler.tick(now + timedelta(seconds=60))
        self.assertEqual(summary3["forced"], 0)
        self.assertEqual(summary3["sent"], 0)
        self.assertEqual(len(log_rows(db)), 2)
        regular_contexts = [
            ctx for ctx in provider.build_calls if ctx.params.get("kind") == "regular"
        ]
        self.assertEqual(len(regular_contexts), 1)
        self.assertEqual(regular_contexts[0].params["province"], "江苏")
        self.assertTrue(regular_contexts[0].forced)

    async def test_variant_build_failure_isolated_and_retry_uses_variant_params(self):
        db = make_db()
        sub_id = add_subscription(db)
        self._item(
            db,
            sub_id,
            params={"kind": ["regular"], "province": ["江苏", "浙江"]},
            frequency="daily",
        )
        provider = VariantProvider()
        provider.fail_for = {("regular", "江苏")}
        scheduler, provider, transport = make_scheduler(db, provider)
        now = datetime(2026, 12, 17, 9, 0)

        summary = await scheduler.tick(now)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 1)
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        failed = [row for row in rows if row["status"] == "failed"]
        sent = [row for row in rows if row["status"] == "sent"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["content_key"], "variant:regular:浙江:2026-12-17")
        self.assertRegex(
            failed[0]["content_key"], r"^variant:build_error:2026-12-17:[0-9a-f]{10}$"
        )
        self.assertNotEqual(failed[0]["content_key"], "variant:build_error:2026-12-17")
        self.assertTrue(failed[0]["variant_key"])
        self.assertIn('"江苏"', failed[0]["variant_key"])
        self.assertEqual(failed[0]["next_retry_at"], "2026-12-17T09:05:00")

        provider.fail_for = set()
        summary2 = await scheduler.tick(now + timedelta(minutes=6))
        self.assertEqual(summary2["retried"], 1)
        self.assertEqual(summary2["sent"], 1)
        retry_ctx = provider.build_calls[-1]
        self.assertEqual(retry_ctx.params.get("kind"), "regular")
        self.assertEqual(retry_ctx.params.get("province"), "江苏")
        rows2 = log_rows(db)
        self.assertTrue(all(row["status"] == "sent" for row in rows2))
        self.assertEqual(len(transport.calls), 2)

    async def test_legacy_single_value_item_and_empty_variant_key_log_compatible(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = self._item(
            db,
            sub_id,
            params={"kind": "regular", "province": "江苏"},
            frequency="daily",
        )
        now = datetime(2026, 12, 17, 9, 0)
        # 升级前旧行 variant_key = ''
        add_delivery_log(
            db,
            item_id,
            provider_id="variant",
            content_key="variant:regular:江苏:2026-12-17",
            scheduled_date="2026-12-17",
            status="sent",
            attempts=1,
        )
        provider = VariantProvider()
        scheduler, provider, transport = make_scheduler(db, provider)

        summary = await scheduler.tick(now)
        self.assertEqual(summary["due"], 0)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(provider.build_calls, [])
        self.assertEqual(len(log_rows(db)), 1)

        next_day = datetime(2026, 12, 18, 9, 0)
        summary2 = await scheduler.tick(next_day)
        self.assertEqual(summary2["sent"], 1)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(provider.build_calls[0].params["kind"], "regular")
        self.assertEqual(provider.build_calls[0].params["province"], "江苏")
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1]["variant_key"])

    async def test_same_content_key_different_variants_both_persisted_and_idempotent(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = self._item(
            db,
            sub_id,
            params={"kind": ["regular"], "province": ["江苏", "浙江"]},
            frequency="daily",
        )
        provider = SharedContentKeyVariantProvider()
        scheduler, provider, transport = make_scheduler(db, provider)
        now = datetime(2026, 12, 17, 9, 0)

        summary = await scheduler.tick(now)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["skipped"], 0)
        self.assertEqual(len(transport.calls), 2)
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["item_id"] for row in rows}, {item_id})
        self.assertEqual({row["content_key"] for row in rows}, {"shared:2026-12-17"})
        self.assertEqual({row["scheduled_date"] for row in rows}, {"2026-12-17"})
        self.assertEqual({row["status"] for row in rows}, {"sent"})
        self.assertEqual(len({row["variant_key"] for row in rows}), 2)
        all_variants = [row["variant_key"] for row in rows]
        self.assertEqual(
            {("江苏" in key, "浙江" in key) for key in all_variants},
            {(True, False), (False, True)},
        )

        # 同 variant 重复 tick 仍幂等：不新增行也不重复投递
        summary2 = await scheduler.tick(now + timedelta(seconds=30))
        self.assertEqual(summary2["sent"], 0)
        self.assertEqual(summary2["skipped"], 0)
        self.assertEqual(len(log_rows(db)), 2)
        self.assertEqual(len(transport.calls), 2)

    async def test_existing_new_variant_row_only_blocks_same_variant(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = self._item(
            db,
            sub_id,
            params={"kind": ["regular"], "province": ["江苏", "浙江"]},
            frequency="daily",
        )
        now = datetime(2026, 12, 17, 9, 0)
        add_delivery_log(
            db,
            item_id,
            provider_id="variant",
            content_key="shared:2026-12-17",
            scheduled_date="2026-12-17",
            status="sent",
            attempts=1,
            variant_key=planner_variant_key({"kind": "regular", "province": "江苏"}),
        )
        provider = SharedContentKeyVariantProvider()
        scheduler, provider, transport = make_scheduler(db, provider)

        summary = await scheduler.tick(now)
        self.assertEqual(summary["due"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(provider.build_calls[0].params["province"], "浙江")
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["status"] for row in rows}, {"sent"})

    async def test_legacy_empty_variant_row_blocks_all_variants_same_day(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = self._item(
            db,
            sub_id,
            params={"kind": ["regular"], "province": ["江苏", "浙江"]},
            frequency="daily",
        )
        now = datetime(2026, 12, 17, 9, 0)
        add_delivery_log(
            db,
            item_id,
            provider_id="variant",
            content_key="shared:2026-12-17",
            scheduled_date="2026-12-17",
            status="sent",
            attempts=1,
        )
        provider = SharedContentKeyVariantProvider()
        scheduler, provider, transport = make_scheduler(db, provider)

        summary = await scheduler.tick(now)
        self.assertEqual(summary["due"], 0)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(provider.build_calls, [])
        self.assertEqual(len(log_rows(db)), 1)


class ContentCacheTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.cache = ContentCache(self.db)

    def test_put_get_roundtrip(self):
        payload = {"content_key": "fake:2026-12-17", "text": "正文", "meta": {"a": 1}}
        self.cache.put("fake:2026-12-17", "fake", payload)
        self.assertEqual(self.cache.get("fake:2026-12-17"), payload)
        self.assertIsNone(self.cache.get("missing"))

    def test_put_upserts(self):
        self.cache.put("k", "p1", {"text": "旧"}, expires_at="2026-12-17T23:59:59")
        self.cache.put("k", "p2", {"text": "新"}, expires_at="2026-12-18T23:59:59")
        rows = self.db.query("SELECT * FROM content_cache")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider_id"], "p2")
        self.assertEqual(rows[0]["expires_at"], "2026-12-18T23:59:59")

    def test_expired_row_removed_on_get(self):
        self.cache.put("k", "p", {"text": "旧"}, expires_at="2000-01-01T00:00:00")
        self.assertIsNone(self.cache.get("k"))
        rows = self.db.query("SELECT 1 FROM content_cache WHERE content_key = 'k'")
        self.assertEqual(rows, [])

    def test_invalid_json_returns_none(self):
        self.db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES ('bad', 'fake', '{bad json', ?, NULL)",
            (now_iso(),),
        )
        self.assertIsNone(self.cache.get("bad"))

    def test_non_dict_payload_returns_none(self):
        self.db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES ('lst', 'fake', '[1, 2]', ?, NULL)",
            (now_iso(),),
        )
        self.assertIsNone(self.cache.get("lst"))

    def test_delete(self):
        self.cache.put("k", "p", {"text": "x"})
        self.cache.delete("k")
        self.assertIsNone(self.cache.get("k"))
        self.cache.delete("missing")

    def test_purge_expired(self):
        self.cache.put("old1", "p", {"a": 1}, expires_at="2000-01-01T00:00:00")
        self.cache.put("old2", "p", {"a": 2}, expires_at="2000-01-02T00:00:00")
        self.cache.put("future", "p", {"a": 3}, expires_at="2999-01-01T00:00:00")
        self.cache.put("forever", "p", {"a": 4}, expires_at=None)
        self.assertEqual(self.cache.purge_expired(), 2)
        remaining = {
            row["content_key"]
            for row in self.db.query("SELECT content_key FROM content_cache")
        }
        self.assertEqual(remaining, {"future", "forever"})
        self.assertEqual(self.cache.purge_expired(now="2998-01-01T00:00:00"), 0)

    def test_no_db_is_safe(self):
        cache = ContentCache(None)
        self.assertIsNone(cache.get("k"))
        cache.put("k", "p", {"a": 1})
        cache.delete("k")
        self.assertEqual(cache.purge_expired(), 0)


class SchedulerTickTest(unittest.IsolatedAsyncioTestCase):
    async def test_delivers_once_and_logs_sent(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        scheduler, provider, transport = make_scheduler(db)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["skipped"], 0)
        self.assertFalse(summary["quiet"])
        self.assertEqual(summary["due"], 1)

        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 1)
        self.assertTrue(row["sent_at"])
        self.assertIsNone(row["error"])
        self.assertIsNone(row["next_retry_at"])
        self.assertEqual(row["item_id"], item_id)
        self.assertEqual(row["provider_id"], "fake")
        self.assertEqual(row["target_identity"], GROUP_UMO)
        self.assertEqual(row["content_key"], "fake:2026-12-17")
        self.assertEqual(row["scheduled_date"], "2026-12-17")
        self.assertEqual(row["content_text"], "内容 2026-12-17 08:00")
        self.assertIsNone(row["content_image_path"])

        self.assertEqual(len(transport.calls), 1)
        kind, umo, text = transport.calls[0]
        self.assertEqual(kind, "text")
        self.assertEqual(umo, GROUP_UMO)
        self.assertIn("内容 2026-12-17 08:00", text)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(provider.build_calls[0].date, "2026-12-17")
        self.assertEqual(provider.build_calls[0].frequency, "daily")
        self.assertEqual(provider.build_calls[0].time_hhmm, "08:00")
        self.assertEqual(provider.build_calls[0].config.get("enable"), True)

        cache_rows = db.query(
            "SELECT * FROM content_cache WHERE content_key = ?",
            ("fake:2026-12-17",),
        )
        self.assertEqual(len(cache_rows), 1)
        self.assertEqual(cache_rows[0]["expires_at"], "2026-12-17T23:59:59")

        summary2 = await scheduler.tick(FIXED_NOW + timedelta(seconds=30))
        self.assertEqual(summary2["sent"], 0)
        self.assertEqual(summary2["due"], 0)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(len(log_rows(db)), 1)

    async def test_tick_records_image_snapshot(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "chart.png")
            with open(image_path, "wb") as fp:
                fp.write(b"fake-png-bytes")
            provider = FakeProvider()
            provider.image_path = image_path
            provider.form = "text_then_image"
            transport = RecordingTransport()
            transport.supports_image = True

            async def send_image(target, path, caption=""):
                transport.calls.append(("image", target.umo, path))
                return SendResult(True)

            transport.send_image = send_image
            scheduler, provider, transport = make_scheduler(
                db, provider=provider, transport=transport
            )

            summary = await scheduler.tick(FIXED_NOW)
            self.assertEqual(summary["sent"], 1)
            row = log_rows(db)[0]
            self.assertEqual(row["content_text"], "内容 2026-12-17 08:00")
            self.assertEqual(row["content_image_path"], image_path)
            self.assertIn(("image", GROUP_UMO, image_path), transport.calls)

    async def test_tick_truncates_long_snapshot_text(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        provider = FakeProvider()
        provider.text = "长" * 4100
        scheduler, provider, transport = make_scheduler(db, provider=provider)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["content_text"], "长" * 4000 + "…")
        self.assertEqual(len(row["content_text"]), 4001)

    async def test_retry_tick_records_snapshot(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        log_id = add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            next_retry_at="2026-12-17T08:05:00",
            attempts=1,
        )
        self.assertIsNone(log_rows(db)[0]["content_text"])
        scheduler, provider, transport = make_scheduler(db)

        summary = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["sent"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["id"], log_id)
        self.assertEqual(row["content_text"], "内容 2026-12-17 08:00")
        self.assertIsNone(row["content_image_path"])

    async def test_retry_failure_still_records_snapshot(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            next_retry_at="2026-12-17T08:05:00",
            attempts=1,
        )
        transport = RecordingTransport(fail_times=1)
        scheduler, provider, _ = make_scheduler(db, transport=transport)

        summary = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["failed"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["content_text"], "内容 2026-12-17 08:00")

    async def test_manual_retry_log_records_snapshot(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        log_id = add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            status="failed",
        )
        scheduler, provider, transport = make_scheduler(db)

        result = await scheduler.retry_log(log_id, now=FIXED_NOW)
        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["content_text"], "内容 2026-12-17 08:00")

    async def test_retry_log_cancelled_item_rejected_without_mutating_row(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        log_id = add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            next_retry_at="2026-12-17T08:05:00",
            attempts=1,
        )
        db.execute(
            "UPDATE subscription_items SET cancelled_at = ? WHERE id = ?",
            ("2026-12-17T07:59:00", item_id),
        )
        scheduler, provider, transport = make_scheduler(db)

        result = await scheduler.retry_log(log_id, now=FIXED_NOW)
        self.assertFalse(result["ok"])
        self.assertFalse(result["sent"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "订阅项已退订")
        # 前置校验在 claim 之前执行：不消耗 attempt，也不改写投递行
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(transport.calls, [])
        self.assertEqual(provider.build_calls, [])
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["error"], "send failed")
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")
        self.assertIsNone(row["pending_at"])

    async def test_same_plan_builds_once_for_multiple_items(self):
        db = make_db()
        sub1 = add_subscription(db, "telegram:GroupMessage:1001")
        sub2 = add_subscription(db, "telegram:GroupMessage:1002")
        add_item(db, sub1, params_key="k1", time_hhmm="08:00")
        add_item(db, sub2, params_key="k1", time_hhmm="08:00")
        scheduler, provider, transport = make_scheduler(db)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(
            {call[1] for call in transport.calls},
            {"telegram:GroupMessage:1001", "telegram:GroupMessage:1002"},
        )
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["status"] == "sent" for row in rows))

    async def test_different_params_key_builds_separately(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, params={"x": True}, params_key="k1", time_hhmm="08:00")
        add_item(db, sub_id, params={"x": False}, params_key="k2", time_hhmm="08:00")
        scheduler, provider, transport = make_scheduler(db)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(len(provider.build_calls), 2)
        self.assertEqual(len(transport.calls), 2)

    async def test_quiet_hours_skips_tick(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        prefs = make_prefs(quiet_hours="07:00-09:00")
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary, {"sent": 0, "failed": 0, "skipped": 0, "quiet": True})
        self.assertEqual(provider.build_calls, [])
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db), [])

        # 右边界 09:00 不静默，且仍在 08:00 的补投窗口内 → 正常投递
        summary2 = await scheduler.tick(datetime(2026, 12, 17, 9, 0))
        self.assertFalse(summary2["quiet"])
        self.assertEqual(summary2["sent"], 1)

    async def test_quiet_hours_plan_inside_quiet_delivered_after_quiet_end(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="05:00")
        prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=120)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        # 07:00 之前静默：tick 早退不投递
        before = await scheduler.tick(datetime(2026, 12, 18, 6, 59, 30))
        self.assertTrue(before["quiet"])
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db), [])

        # 首个非静默 tick 07:00:30：补投从静默结束 07:00 起算，仍在 120 分钟窗口内
        after = await scheduler.tick(datetime(2026, 12, 18, 7, 0, 30))
        self.assertFalse(after["quiet"])
        self.assertEqual(after["sent"], 1)
        self.assertEqual(len(transport.calls), 1)

    async def test_quiet_hours_plan_inside_quiet_expired_after_catch_up(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="05:00")
        prefs = make_prefs(quiet_hours="23:00-07:00", catch_up_minutes=120)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        # 超过 07:00 + 120 分钟（09:00）不再投递
        summary = await scheduler.tick(datetime(2026, 12, 18, 9, 0, 1))
        self.assertFalse(summary["quiet"])
        self.assertEqual(summary["due"], 0)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db), [])

    async def test_provider_disabled_skips_delivery(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        config = {"providers": {"fake": {"enable": False}}}
        scheduler, provider, transport = make_scheduler(db, config=config)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(provider.build_calls, [])
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db), [])

    async def test_missing_components_returns_empty_summary(self):
        scheduler = Scheduler(db=None, registry=None, prefs=make_prefs())
        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["skipped"], 0)
        self.assertFalse(summary["quiet"])

    async def test_self_only_item_targets_owner_private_chat(self):
        db = make_db()
        sub_id = add_subscription(db, umo="telegram:GroupMessage:1001")
        add_item(
            db,
            sub_id,
            time_hhmm="08:00",
            visibility="self_only",
            owner_sender_id="42",
        )
        scheduler, provider, transport = make_scheduler(db)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["target_identity"], "telegram:FriendMessage:42")
        self.assertEqual(transport.calls[0][1], "telegram:FriendMessage:42")
        target, err = resolve_target("telegram:FriendMessage:42")
        self.assertEqual(err, "")
        self.assertIsNotNone(target)
        self.assertEqual(target.umo, "telegram:FriendMessage:42")

    async def test_daily_delivery_limit_skips_subscription(self):
        db = make_db()
        sub1 = add_subscription(db, "telegram:GroupMessage:1001")
        add_item(db, sub1, params_key="k1", time_hhmm="08:00")
        other_item = add_item(db, sub1, params_key="k2", frequency="off", time_hhmm="09:00")
        add_delivery_log(
            db,
            other_item,
            target_identity="telegram:GroupMessage:1001",
            content_key="fake:2026-12-16",
            scheduled_date="2026-12-17",
            status="sent",
        )
        sub2 = add_subscription(db, "telegram:GroupMessage:2002")
        add_item(db, sub2, params_key="k1", time_hhmm="08:00")
        prefs = make_prefs(daily_delivery_limit=1)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0][1], "telegram:GroupMessage:2002")
        self.assertEqual(len(log_rows(db)), 2)
        self.assertEqual(len(provider.build_calls), 1)

    async def test_daily_delivery_limit_zero_means_unlimited(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, params_key="k1", time_hhmm="08:00")
        other_item = add_item(
            db, sub_id, params_key="k2", frequency="off", time_hhmm="09:00"
        )
        add_delivery_log(
            db,
            other_item,
            content_key="fake:2026-12-16",
            scheduled_date="2026-12-17",
            status="sent",
        )
        prefs = make_prefs(daily_delivery_limit=0)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["skipped"], 0)
        self.assertEqual(len(transport.calls), 1)

    async def test_permanent_failure_unknown_target_kind_no_retry(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        prefs = make_prefs()
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)
        # 未注册任何 transport：DeliveryService 返回 permanent 失败
        scheduler.delivery = DeliveryService(TransportRegistry(), prefs=prefs, db=db)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 0)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertIsNone(row["next_retry_at"])
        self.assertIn("不支持", row["error"])

        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=30))
        self.assertEqual(summary2["retried"], 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db)[0]["attempts"], 1)

    async def test_unresolvable_target_marked_failed_permanent(self):
        db = make_db()
        sub_id = add_subscription(db, umo="not-a-target")
        add_item(db, sub_id, time_hhmm="08:00")
        scheduler, provider, transport = make_scheduler(db)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 0)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertIsNone(row["next_retry_at"])
        self.assertTrue(row["error"])
        self.assertEqual(transport.calls, [])
        self.assertEqual(provider.build_calls[0].date, "2026-12-17")

    async def test_retryable_failure_then_retry_success(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        transport = RecordingTransport(fail_times=1)
        scheduler, provider, _ = make_scheduler(db, transport=transport)

        summary1 = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary1["sent"], 0)
        self.assertEqual(summary1["failed"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")
        self.assertTrue(row["error"])
        self.assertEqual(len(transport.calls), 1)

        # 未到 next_retry_at 不重试
        summary_early = await scheduler.tick(FIXED_NOW + timedelta(minutes=4))
        self.assertEqual(summary_early["retried"], 0)
        self.assertEqual(summary_early["sent"], 0)
        self.assertEqual(len(transport.calls), 1)

        # 到 next_retry_at 之后重试成功
        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary2["retried"], 1)
        self.assertEqual(summary2["sent"], 1)
        self.assertEqual(summary2["failed"], 0)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 2)
        self.assertTrue(row["sent_at"])
        self.assertIsNone(row["error"])
        self.assertIsNone(row["next_retry_at"])
        self.assertEqual(len(transport.calls), 2)
        self.assertIn("内容 2026-12-17 08:00", transport.calls[1][2])

    async def test_retry_backoff_grows_and_stops_at_retry_max(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        transport = RecordingTransport(fail_times=99)
        prefs = make_prefs(retry_max=4)
        scheduler, provider, _ = make_scheduler(db, transport=transport, prefs=prefs)

        await scheduler.tick(FIXED_NOW)
        row = log_rows(db)[0]
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")

        # 第 2 次尝试失败：now + 5*2 分钟
        await scheduler.tick(datetime(2026, 12, 17, 8, 6))
        row = log_rows(db)[0]
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:16:00")

        # 第 3 次尝试失败：now + 5*3 分钟
        await scheduler.tick(datetime(2026, 12, 17, 8, 20))
        row = log_rows(db)[0]
        self.assertEqual(row["attempts"], 3)
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:35:00")

        # 第 4 次尝试失败：达到 retry_max，不再设下一次重试
        summary = await scheduler.tick(datetime(2026, 12, 17, 8, 40))
        self.assertEqual(summary["failed"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["attempts"], 4)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["next_retry_at"])

        summary_later = await scheduler.tick(datetime(2026, 12, 17, 10, 0))
        self.assertEqual(summary_later["retried"], 0)
        self.assertEqual(len(transport.calls), 4)
        self.assertEqual(log_rows(db)[0]["attempts"], 4)

    async def test_retry_exhausted_when_retry_max_is_two(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        transport = RecordingTransport(fail_times=99)
        prefs = make_prefs(retry_max=2)
        scheduler, provider, _ = make_scheduler(db, transport=transport, prefs=prefs)

        await scheduler.tick(FIXED_NOW)
        self.assertEqual(log_rows(db)[0]["next_retry_at"], "2026-12-17T08:05:00")

        await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        row = log_rows(db)[0]
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["next_retry_at"])

        summary = await scheduler.tick(FIXED_NOW + timedelta(hours=1))
        self.assertEqual(summary["retried"], 0)
        self.assertEqual(len(transport.calls), 2)

    async def test_build_failure_logs_failed_and_retries(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        provider = FakeProvider()
        provider.fail_build = True
        scheduler, provider, transport = make_scheduler(db, provider=provider)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(transport.calls, [])
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["scheduled_date"], "2026-12-17")
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")
        self.assertIn("build boom", row["error"])

        # 恢复后重试成功
        provider.fail_build = False
        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary2["retried"], 1)
        self.assertEqual(summary2["sent"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 2)
        self.assertTrue(row["sent_at"])
        self.assertIsNone(row["next_retry_at"])
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("内容 2026-12-17 08:00", transport.calls[0][2])

    async def test_build_failure_without_retry_sets_no_next_retry(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        provider = FakeProvider()
        provider.fail_build = True
        prefs = make_prefs(retry_max=0)
        scheduler, provider, transport = make_scheduler(db, provider=provider, prefs=prefs)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertIsNone(row["next_retry_at"])

    async def test_build_failure_for_multiple_items_in_plan(self):
        db = make_db()
        sub1 = add_subscription(db, "telegram:GroupMessage:1001")
        sub2 = add_subscription(db, "telegram:GroupMessage:1002")
        add_item(db, sub1, params_key="k1", time_hhmm="08:00")
        add_item(db, sub2, params_key="k1", time_hhmm="08:00")
        provider = FakeProvider()
        provider.fail_build = True
        scheduler, provider, transport = make_scheduler(db, provider=provider)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 2)
        self.assertEqual(summary["sent"], 0)
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["status"] == "failed" for row in rows))
        self.assertTrue(all(row["next_retry_at"] == "2026-12-17T08:05:00" for row in rows))
        self.assertEqual(len(provider.build_calls), 1)

    async def test_retry_skipped_when_provider_disabled(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        add_delivery_log(
            db,
            item_id,
            target_identity=GROUP_UMO,
            next_retry_at="2026-12-17T08:05:00",
        )
        config = {"providers": {"fake": {"enable": False}}}
        scheduler, provider, transport = make_scheduler(db, config=config)

        summary = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(transport.calls, [])
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)

    async def test_retry_uses_cache_without_rebuild(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        payload = {
            "content_key": "fake:2026-12-17",
            "provider_id": "fake",
            "date": "2026-12-17",
            "text": "缓存正文",
            "image_path": None,
            "prompt": None,
            "meta": {"k": "v"},
        }
        db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "fake:2026-12-17",
                "fake",
                json.dumps(payload, ensure_ascii=False),
                now_iso(),
                "2999-01-01T00:00:00",
            ),
        )
        add_delivery_log(
            db,
            item_id,
            target_identity=GROUP_UMO,
            content_key="fake:2026-12-17",
            next_retry_at="2026-12-17T08:05:00",
        )
        scheduler, provider, transport = make_scheduler(db)

        summary = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(provider.build_calls, [])
        self.assertEqual(transport.calls[0][2], "缓存正文")
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 2)

    async def test_retry_rebuild_failure_sets_next_retry(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        # 失败行无缓存内容，重试时重新 build
        add_delivery_log(
            db,
            item_id,
            target_identity=GROUP_UMO,
            content_key="fake:missing",
            next_retry_at="2026-12-17T08:05:00",
        )
        provider = FakeProvider()
        provider.fail_build = True
        prefs = make_prefs(retry_max=3)
        scheduler, provider, transport = make_scheduler(db, provider=provider, prefs=prefs)

        summary = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(transport.calls, [])
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 2)
        # now(08:06) + 5 * 2 分钟
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:16:00")


class PendingReconcileTest(unittest.IsolatedAsyncioTestCase):
    async def test_stale_pending_reclaimed_to_failed_with_retry(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        log_id = add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            scheduled_date="2026-12-17",
            status="pending",
            attempts=1,
            next_retry_at=None,
            error=None,
            pending_at="2026-12-17T07:40:00",
        )
        scheduler, provider, transport = make_scheduler(db)

        # 早于阈值（cutoff=07:50）：pending → failed，按 5×attempts 排重试
        summary = await scheduler.tick(FIXED_NOW)
        row = log_rows(db)[0]
        self.assertEqual(row["id"], log_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "投递中断（进程重启或异常）")
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")
        self.assertIsNone(row["pending_at"])
        self.assertEqual(summary["retried"], 0)
        self.assertEqual(transport.calls, [])

        # 到达 next_retry_at 后按既有重试策略重新投递成功
        summary2 = await scheduler.tick(datetime(2026, 12, 17, 8, 6))
        self.assertEqual(summary2["retried"], 1)
        self.assertEqual(summary2["sent"], 1)
        row2 = log_rows(db)[0]
        self.assertEqual(row2["status"], "sent")
        self.assertEqual(row2["attempts"], 2)
        self.assertEqual(len(transport.calls), 1)

    async def test_fresh_pending_not_reclaimed(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        log_id = add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            scheduled_date="2026-12-17",
            status="pending",
            attempts=1,
            error=None,
            pending_at="2026-12-17T07:59:30",
        )
        scheduler, provider, transport = make_scheduler(db)

        await scheduler.tick(FIXED_NOW)
        row = log_rows(db)[0]
        self.assertEqual(row["id"], log_id)
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["error"])
        self.assertEqual(row["pending_at"], "2026-12-17T07:59:30")
        self.assertEqual(transport.calls, [])

    async def test_stale_pending_retry_exhausted_no_next_retry(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            scheduled_date="2026-12-17",
            status="pending",
            attempts=3,
            error=None,
            pending_at="2026-12-17T07:00:00",
        )
        prefs = make_prefs(retry_max=3)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        await scheduler.tick(FIXED_NOW)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "投递中断（进程重启或异常）")
        self.assertIsNone(row["next_retry_at"])
        self.assertIsNone(row["pending_at"])

    async def test_reclaimed_pending_no_longer_blocks_daily_limit(self):
        db = make_db()
        sub_id = add_subscription(db)
        item1 = add_item(db, sub_id, params_key="k1", time_hhmm="08:00")
        item2 = add_item(db, sub_id, params_key="k2", time_hhmm="08:00")
        add_delivery_log(
            db,
            item1,
            content_key="fake:2026-12-17",
            scheduled_date="2026-12-17",
            status="pending",
            attempts=1,
            error=None,
            pending_at="2026-12-17T07:00:00",
        )
        prefs = make_prefs(daily_delivery_limit=1)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        # 若陈旧 pending 仍占用每日上限，item2 会被跳过；回收为 failed 后不计入上限
        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(transport.calls), 1)
        rows = log_rows(db)
        self.assertEqual(rows[0]["item_id"], item1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["error"], "投递中断（进程重启或异常）")
        self.assertEqual(rows[1]["item_id"], item2)
        self.assertEqual(rows[1]["status"], "sent")


class SchedulerLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_before_start_is_noop(self):
        scheduler, provider, transport = make_scheduler(make_db())
        await scheduler.stop()
        self.assertIsNone(scheduler._task)
        await scheduler.stop()

    async def test_start_and_stop_cleanly(self):
        scheduler, provider, transport = make_scheduler(make_db())
        with mock.patch.object(scheduler_module, "TICK_SECONDS", 0.01):
            first = scheduler.start()
            second = scheduler.start()
            self.assertIs(first, second)
            await asyncio.sleep(0.05)
            await scheduler.stop()
            await scheduler.stop()
        self.assertIsNotNone(first)
        self.assertTrue(first.done())
        self.assertIsNone(scheduler._task)

    async def test_run_forever_exits_when_stopped_flag_set(self):
        scheduler, provider, transport = make_scheduler(make_db())
        scheduler._stopped = True
        await asyncio.wait_for(scheduler.run_forever(), timeout=1)

    async def test_start_reclaims_stale_pending(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            scheduled_date="2026-12-17",
            status="pending",
            attempts=1,
            error=None,
            pending_at="2020-01-01T00:00:00",
        )
        scheduler, provider, transport = make_scheduler(db)
        with mock.patch.object(scheduler_module, "TICK_SECONDS", 3600):
            scheduler.start()
            row = log_rows(db)[0]
            await scheduler.stop()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "投递中断（进程重启或异常）")

    async def test_run_forever_reclaims_stale_pending_on_startup(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            scheduled_date="2026-12-17",
            status="pending",
            attempts=3,
            error=None,
            pending_at="2020-01-01T00:00:00",
        )
        scheduler, provider, transport = make_scheduler(db)
        scheduler._stopped = True
        await asyncio.wait_for(scheduler.run_forever(), timeout=1)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "投递中断（进程重启或异常）")
        self.assertIsNone(row["next_retry_at"])

    async def test_run_forever_isolates_tick_errors(self):
        scheduler, provider, transport = make_scheduler(make_db())
        calls = []

        async def flaky_tick(now=None):
            calls.append(now)
            if len(calls) == 1:
                raise RuntimeError("tick boom")
            scheduler._stopped = True
            return {}

        scheduler.tick = flaky_tick
        with mock.patch.object(scheduler_module, "TICK_SECONDS", 0):
            await asyncio.wait_for(scheduler.run_forever(), timeout=1)
        self.assertEqual(len(calls), 2)


TEST_PROVIDER_STYLES = [{"name": "测试风格", "prompt": "测试风格提示词", "enabled": True}]


class PromptProvider(FakeProvider):
    """测试用内容源：build_prompt 读取 ctx.config 中的 gen_styles。"""

    id = "prompted"
    name = "Prompted"
    capabilities = Capabilities(text=True, image=True, instant_query=True)
    config_fields = [
        ConfigField(name="gen_styles", label="海报风格", type="objects", default=[])
    ]

    def __init__(self):
        super().__init__()
        self.prompt_ctxs = []

    async def build(self, ctx):
        self.build_calls.append(ctx)
        return Content(
            provider_id=self.id,
            content_key=f"prompted:{ctx.date}",
            date=ctx.date,
            text=f"内容 {ctx.date}",
            meta={"form": "text_then_image"},
        )

    def build_prompt(self, content, ctx=None):
        self.prompt_ctxs.append(ctx)
        config = getattr(ctx, "config", None) if ctx is not None else None
        styles = config.get("gen_styles") if isinstance(config, dict) else None
        style_name = "默认池风格"
        if isinstance(styles, list) and styles and isinstance(styles[0], dict):
            style_name = str(styles[0].get("name") or style_name)
        return f"海报[{style_name}] {content.text}"


class SchedulerRenderContextTest(unittest.IsolatedAsyncioTestCase):
    def _scheduler_with_image(self, db):
        provider = PromptProvider()
        transport = RecordingTransport()
        transport.supports_image = True

        async def send_image(target, image_path, caption=""):
            transport.calls.append(("image", target.umo, image_path))
            return SendResult(True)

        transport.send_image = send_image
        config = {"providers": {"prompted": {"gen_styles": TEST_PROVIDER_STYLES}}}
        scheduler, provider, transport = make_scheduler(
            db, provider=provider, transport=transport, config=config
        )
        return scheduler, provider, transport

    async def _tick_with_image(self, scheduler, now, tmp, *, call="tick"):
        image_path = os.path.join(tmp, "poster.png")
        with open(image_path, "wb") as fp:
            fp.write(b"fake-png-bytes")
        with mock.patch(
            "astrbot_plugin_push_hub.hub.imagegen.generate_image",
            new=mock.AsyncMock(return_value=image_path),
        ) as generate:
            if call == "tick":
                summary = await scheduler.tick(now)
            else:
                summary = await scheduler.retry_log(now, now=FIXED_NOW)
        return summary, generate

    def _assert_custom_style_prompt(self, provider, generate):
        self.assertEqual(len(provider.prompt_ctxs), 1)
        ctx = provider.prompt_ctxs[0]
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.config.get("gen_styles")[0]["name"], "测试风格")
        generate.assert_awaited_once()
        prompt = generate.call_args.args[1]
        self.assertIn("测试风格", prompt)
        self.assertNotIn("默认池风格", prompt)

    async def test_tick_passes_ctx_to_build_prompt_and_uses_gen_styles(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, provider_id="prompted", time_hhmm="08:00")
        scheduler, provider, transport = self._scheduler_with_image(db)
        with tempfile.TemporaryDirectory() as tmp:
            summary, generate = await self._tick_with_image(scheduler, FIXED_NOW, tmp)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(provider.build_calls), 1)
        self._assert_custom_style_prompt(provider, generate)
        self.assertEqual(len(transport.calls), 2)

    async def test_retry_rebuild_passes_ctx_to_build_prompt(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, provider_id="prompted", time_hhmm="08:00")
        add_delivery_log(
            db,
            item_id,
            provider_id="prompted",
            content_key="prompted:missing",
            next_retry_at="2026-12-17T08:05:00",
            attempts=1,
        )
        scheduler, provider, transport = self._scheduler_with_image(db)
        with tempfile.TemporaryDirectory() as tmp:
            summary, generate = await self._tick_with_image(
                scheduler, FIXED_NOW + timedelta(minutes=6), tmp
            )
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(provider.build_calls), 1)
        self._assert_custom_style_prompt(provider, generate)

    async def test_retry_cache_hit_passes_ctx_to_build_prompt(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, provider_id="prompted", time_hhmm="08:00")
        payload = {
            "content_key": "prompted:2026-12-17",
            "provider_id": "prompted",
            "date": "2026-12-17",
            "text": "缓存正文",
            "image_path": None,
            "prompt": None,
            "meta": {"form": "text_then_image"},
        }
        db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "prompted:2026-12-17",
                "prompted",
                json.dumps(payload, ensure_ascii=False),
                now_iso(),
                "2999-01-01T00:00:00",
            ),
        )
        add_delivery_log(
            db,
            item_id,
            provider_id="prompted",
            content_key="prompted:2026-12-17",
            next_retry_at="2026-12-17T08:05:00",
            attempts=1,
        )
        scheduler, provider, transport = self._scheduler_with_image(db)
        with tempfile.TemporaryDirectory() as tmp:
            summary, generate = await self._tick_with_image(
                scheduler, FIXED_NOW + timedelta(minutes=6), tmp
            )
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(provider.build_calls, [])
        self._assert_custom_style_prompt(provider, generate)

    async def test_manual_retry_log_passes_ctx_to_build_prompt(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, provider_id="prompted", time_hhmm="08:00")
        log_id = add_delivery_log(
            db,
            item_id,
            provider_id="prompted",
            content_key="prompted:missing",
            status="failed",
        )
        scheduler, provider, transport = self._scheduler_with_image(db)
        with tempfile.TemporaryDirectory() as tmp:
            result, generate = await self._tick_with_image(
                scheduler, log_id, tmp, call="retry_log"
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        self._assert_custom_style_prompt(provider, generate)


class NoneBuildProvider(FakeProvider):
    """build 始终返回 None（内容源主动跳过）的内容源。"""

    id = "skipper"
    name = "Skipper"

    async def build(self, ctx):
        self.build_calls.append(ctx)
        return None


def make_skipper_scheduler(db, provider=None, prefs=None):
    if provider is None:
        provider = NoneBuildProvider()
    registry = ProviderRegistry()
    registry.register(provider)
    transport = RecordingTransport()
    transport_registry = TransportRegistry()
    transport_registry.register(transport)
    if prefs is None:
        prefs = make_prefs()
    delivery = DeliveryService(transport_registry, prefs=prefs, db=db)
    scheduler = Scheduler(db=db, registry=registry, prefs=prefs, delivery=delivery)
    return scheduler, provider, transport


class BuildSkipNegativeCacheTest(unittest.IsolatedAsyncioTestCase):
    """build 返回 None 的当日负缓存：按 (item_id, variant_key, scheduled_date) 精确。"""

    @staticmethod
    def _today_at(hour: int = 8) -> datetime:
        # 用真实当日日期：ContentCache 的过期判定基于系统时钟（now_iso）
        return datetime.now().replace(hour=hour, minute=0, second=0, microsecond=0)

    async def test_skip_marker_prevents_repeated_builds_same_day(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, provider_id="skipper", time_hhmm="08:00")
        scheduler, provider, transport = make_skipper_scheduler(db)
        now = self._today_at()

        summary = await scheduler.tick(now)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(len(provider.build_calls), 1)

        # 后续 tick 命中当日负缓存：不再触网构建，但该变体仍计入 due / skipped
        summary2 = await scheduler.tick(now + timedelta(seconds=30))
        self.assertEqual(summary2["due"], 1)
        self.assertEqual(summary2["skipped"], 1)
        self.assertEqual(len(provider.build_calls), 1)

        summary3 = await scheduler.tick(now + timedelta(minutes=2))
        self.assertEqual(summary3["skipped"], 1)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(log_rows(db), [])
        self.assertEqual(transport.calls, [])

    async def test_skip_marker_does_not_affect_new_subscription_same_day(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, provider_id="skipper", time_hhmm="08:00")
        scheduler, provider, transport = make_skipper_scheduler(db)
        now = self._today_at()
        await scheduler.tick(now)
        self.assertEqual(len(provider.build_calls), 1)

        # 新订阅（新 item_id）当天触发：不受旧 item 的跳过标记影响，仍会构建一次
        new_sub = add_subscription(db, "telegram:GroupMessage:2002")
        new_item = add_item(db, new_sub, provider_id="skipper", time_hhmm="08:00")
        self.assertNotEqual(item_id, new_item)
        summary2 = await scheduler.tick(now + timedelta(seconds=30))
        self.assertEqual(
            summary2["skipped"], 2
        )  # 旧项命中负缓存 + 新项本次 build 返回 None
        self.assertEqual(len(provider.build_calls), 2)

        # 新项也写入自己的跳过标记：再下一个 tick 两个项都不再构建
        summary3 = await scheduler.tick(now + timedelta(minutes=1))
        self.assertEqual(summary3["skipped"], 2)
        self.assertEqual(len(provider.build_calls), 2)

    async def test_skip_marker_scoped_by_item_variant_and_date(self):
        db = make_db()
        scheduler, provider, transport = make_skipper_scheduler(db)
        now = self._today_at()
        scheduled_date = now.date().isoformat()
        vkey = planner_variant_key({})
        other_vkey = planner_variant_key({"province": "浙江"})
        due = DueItem(
            item=SubscriptionItem(id=1, provider_id="skipper", params={}),
            subscription=Subscription(id=1, umo=GROUP_UMO),
            scheduled_date=scheduled_date,
            scheduled_at=now,
            variant={},
            variant_key=vkey,
        )
        self.assertFalse(scheduler._is_build_skipped(1, scheduled_date, vkey))
        scheduler._mark_build_skipped(due, now)
        self.assertTrue(scheduler._is_build_skipped(1, scheduled_date, vkey))
        # 不同 item_id / 变体 / 排期日互不影响
        self.assertFalse(scheduler._is_build_skipped(2, scheduled_date, vkey))
        self.assertFalse(scheduler._is_build_skipped(1, scheduled_date, other_vkey))
        self.assertFalse(scheduler._is_build_skipped(1, "2000-01-01", vkey))


class PlanPrecheckBeforeBuildTest(unittest.IsolatedAsyncioTestCase):
    """P3：日限额与已抢占预检前移到 build 之前（不白做一次完整构建）。"""

    async def test_daily_limit_reached_plan_skips_build(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, params_key="k1", time_hhmm="08:00")
        other_item = add_item(
            db, sub_id, params_key="k2", frequency="off", time_hhmm="09:00"
        )
        add_delivery_log(
            db,
            other_item,
            content_key="fake:2026-12-16",
            scheduled_date="2026-12-17",
            status="sent",
        )
        prefs = make_prefs(daily_delivery_limit=1)
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)

        summary = await scheduler.tick(FIXED_NOW)

        self.assertEqual(summary["due"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["skipped"], 1)
        # 计划内全部项已达日上限：build 不再触发（含网络与海报）
        self.assertEqual(len(provider.build_calls), 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(len(log_rows(db)), 1)

    async def test_already_claimed_item_skips_build(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        scheduler, provider, transport = make_scheduler(db)
        prefs = make_prefs()
        due = due_items(db, FIXED_NOW, prefs, registry=scheduler.registry)
        self.assertEqual(len(due), 1)
        # 模拟 due_items 查询之后被其他路径抢占：已有同 (item, 排期日, 变体) 投递行
        add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            scheduled_date="2026-12-17",
            status="pending",
            variant_key=due[0].variant_key,
        )
        plans = build_plans(due)
        self.assertEqual(len(plans), 1)
        summary = {"sent": 0, "failed": 0, "skipped": 0}
        await scheduler._process_plan(plans[0], FIXED_NOW, summary)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(len(provider.build_calls), 0)
        self.assertEqual(transport.calls, [])


class RetryLogPrecheckTest(unittest.IsolatedAsyncioTestCase):
    """retry_log 与正常投递共用前置校验，失败不改写投递行。"""

    @staticmethod
    def _setup(prefs=None):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, time_hhmm="08:00")
        log_id = add_delivery_log(
            db,
            item_id,
            content_key="fake:2026-12-17",
            next_retry_at="2026-12-17T08:05:00",
            attempts=1,
            error="原错误",
        )
        scheduler, provider, transport = make_scheduler(db, prefs=prefs)
        return db, scheduler, provider, transport, item_id, log_id

    async def _assert_rejected_untouched(
        self, db, scheduler, provider, transport, log_id, error
    ):
        result = await scheduler.retry_log(log_id, now=FIXED_NOW)
        self.assertFalse(result["ok"])
        self.assertFalse(result["sent"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], error)
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(transport.calls, [])
        self.assertEqual(provider.build_calls, [])
        row = db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["error"], "原错误")
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")
        self.assertIsNone(row["pending_at"])
        return result

    async def test_disabled_item_rejected(self):
        db, scheduler, provider, transport, item_id, log_id = self._setup()
        db.execute("UPDATE subscription_items SET enabled = 0 WHERE id = ?", (item_id,))
        await self._assert_rejected_untouched(
            db, scheduler, provider, transport, log_id, "订阅项已停用"
        )

    async def test_paused_subscription_rejected(self):
        db, scheduler, provider, transport, _item_id, log_id = self._setup()
        db.execute("UPDATE subscriptions SET status = 'paused'")
        await self._assert_rejected_untouched(
            db, scheduler, provider, transport, log_id, "订阅已暂停"
        )

    async def test_blocked_target_rejected(self):
        prefs = make_prefs(blocked_targets=[GROUP_UMO])
        db, scheduler, provider, transport, _item_id, log_id = self._setup(prefs=prefs)
        await self._assert_rejected_untouched(
            db, scheduler, provider, transport, log_id, "会话已被加入黑名单"
        )

    async def test_quiet_hours_rejected(self):
        prefs = make_prefs(quiet_hours="23:00-07:00")
        db, scheduler, provider, transport, _item_id, log_id = self._setup(prefs=prefs)
        result = await scheduler.retry_log(log_id, now=datetime(2026, 12, 17, 23, 30))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "静默时段内不可投递")
        row = db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")

    async def test_daily_limit_reached_rejected(self):
        prefs = make_prefs(daily_delivery_limit=1)
        db, scheduler, provider, transport, item_id, log_id = self._setup(prefs=prefs)
        add_delivery_log(
            db,
            item_id,
            content_key="fake:sent-today",
            scheduled_date="2026-12-17",
            status="sent",
            attempts=1,
            error=None,
        )
        await self._assert_rejected_untouched(
            db, scheduler, provider, transport, log_id, "已达每日投递上限"
        )

    async def test_claim_then_exception_falls_back_to_failed(self):
        db, scheduler, provider, transport, _item_id, log_id = self._setup()

        class BoomRenderer:
            async def render(self, provider, content, ctx):
                raise RuntimeError("render boom")

        scheduler.renderer = BoomRenderer()
        with mock.patch.object(scheduler_module.logger, "warning"):
            result = await scheduler.retry_log(log_id, now=FIXED_NOW)
        self.assertFalse(result["ok"])
        self.assertFalse(result["sent"])
        self.assertIn("render boom", result["error"])
        self.assertEqual(result["attempts"], 2)
        row = db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))[0]
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["pending_at"])
        self.assertIn("render boom", row["error"])
        self.assertIsNone(row["next_retry_at"])
        self.assertEqual(transport.calls, [])


class RetryMaxSemanticsTest(unittest.IsolatedAsyncioTestCase):
    """retry_max 判定的两处统一：attempts < retry_max 才写 next_retry_at。"""

    async def test_build_failure_with_retry_max_one_never_retries(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        provider = FakeProvider()
        provider.fail_build = True
        scheduler, provider, transport = make_scheduler(
            db, provider=provider, prefs=make_prefs(retry_max=1)
        )
        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertIsNone(row["next_retry_at"])

        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=30))
        self.assertEqual(summary2["retried"], 0)
        self.assertEqual(len(provider.build_calls), 1)
        self.assertEqual(log_rows(db)[0]["attempts"], 1)

    async def test_send_failure_with_retry_max_one_never_retries(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        transport = RecordingTransport(fail_times=99)
        scheduler, provider, _ = make_scheduler(
            db, transport=transport, prefs=make_prefs(retry_max=1)
        )
        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 1)
        self.assertIsNone(log_rows(db)[0]["next_retry_at"])
        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=30))
        self.assertEqual(summary2["retried"], 0)
        self.assertEqual(len(transport.calls), 1)

    async def test_build_failure_with_retry_max_two_retries_once(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, time_hhmm="08:00")
        provider = FakeProvider()
        provider.fail_build = True
        scheduler, provider, transport = make_scheduler(
            db, provider=provider, prefs=make_prefs(retry_max=2)
        )
        await scheduler.tick(FIXED_NOW)
        row = log_rows(db)[0]
        self.assertEqual(row["next_retry_at"], "2026-12-17T08:05:00")

        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary2["retried"], 1)
        self.assertEqual(summary2["failed"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["attempts"], 2)
        self.assertIsNone(row["next_retry_at"])
        self.assertEqual(len(provider.build_calls), 2)

        summary3 = await scheduler.tick(FIXED_NOW + timedelta(minutes=30))
        self.assertEqual(summary3["retried"], 0)


class RetryRebuildSkipTest(unittest.IsolatedAsyncioTestCase):
    async def test_retry_rebuild_none_counts_skipped_without_retry(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id, provider_id="skipper", time_hhmm="08:00")
        add_delivery_log(
            db,
            item_id,
            provider_id="skipper",
            content_key="skipper:missing",
            next_retry_at="2026-12-17T08:05:00",
            attempts=1,
        )
        scheduler, provider, transport = make_skipper_scheduler(
            db, prefs=make_prefs(retry_max=3)
        )
        summary = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["sent"], 0)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["error"], "内容源返回空内容")
        self.assertIsNone(row["next_retry_at"])
        self.assertEqual(transport.calls, [])

        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=30))
        self.assertEqual(summary2["retried"], 0)


class EventRetryContextTest(unittest.IsolatedAsyncioTestCase):
    """事件类内容重试重建时恢复 ctx.event（跨日缓存过期后仍能正确重建）。"""

    class EventProvider(FakeProvider):
        id = "eventsrc"
        name = "EventSrc"
        events = ["ev"]

        def __init__(self):
            super().__init__()
            self.event_seen = []

        async def poll_events(self, ctx):
            return [
                Event(
                    name="ev",
                    content_key="ev:2026-12-17",
                    payload={"window_date": "2026-12-17", "amount": 120},
                ),
                Event(name="other", content_key="ev:other", payload={"amount": 1}),
            ]

        async def build(self, ctx):
            self.build_calls.append(ctx)
            event = getattr(ctx, "event", None)
            if event is None:
                return None
            self.event_seen.append(event)
            return Content(
                provider_id=self.id,
                content_key="ev:2026-12-17",
                date=ctx.date,
                text=f"公告 {event.payload.get('window_date')} {event.payload.get('amount')}",
            )

    def _add_failed_event_log(self, db, *, status="failed"):
        sub_id = add_subscription(db)
        item_id = add_item(
            db, sub_id, provider_id="eventsrc", frequency="event", time_hhmm="08:00"
        )
        return add_delivery_log(
            db,
            item_id,
            provider_id="eventsrc",
            content_key="ev:2026-12-17",
            next_retry_at="2026-12-17T08:05:00",
            status=status,
            attempts=1,
        )

    async def test_auto_retry_rebuild_restores_event_context(self):
        db = make_db()
        self._add_failed_event_log(db)
        provider = self.EventProvider()
        # 仅验证重试重建路径：关闭事件轮询通道，避免 tick 内 poll_events 再次触发新事件投递
        provider.events = []
        scheduler, provider, transport = make_scheduler(db, provider=provider)
        summary = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(provider.event_seen), 1)
        self.assertEqual(provider.event_seen[0].content_key, "ev:2026-12-17")
        self.assertEqual(provider.event_seen[0].payload["amount"], 120)
        self.assertEqual(log_rows(db)[0]["status"], "sent")
        self.assertIn("公告 2026-12-17 120", transport.calls[0][2])

    async def test_manual_retry_rebuild_restores_event_context(self):
        db = make_db()
        log_id = self._add_failed_event_log(db, status="failed")
        provider = self.EventProvider()
        provider.events = []
        scheduler, provider, transport = make_scheduler(db, provider=provider)
        result = await scheduler.retry_log(log_id, now=FIXED_NOW)
        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        self.assertEqual(len(provider.event_seen), 1)
        self.assertIn("公告 2026-12-17 120", transport.calls[0][2])


class ClaimConflictWarningTest(unittest.IsolatedAsyncioTestCase):
    async def test_different_variants_distinct_claims_and_same_variant_idempotent(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(db, sub_id)
        scheduler, provider, transport = make_scheduler(db)
        first = scheduler._claim_log(
            item_id, "fake", GROUP_UMO, "same-key", "2026-12-17", variant_key='{"p":1}'
        )
        self.assertIsNotNone(first)
        # v6 唯一键含 variant_key：同 item/content_key/date 的不同变体各自落库
        with mock.patch.object(scheduler_module.logger, "warning") as warn_diff:
            second = scheduler._claim_log(
                item_id,
                "fake",
                GROUP_UMO,
                "same-key",
                "2026-12-17",
                variant_key='{"p":2}',
            )
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.assertFalse(warn_diff.called)
        rows = log_rows(db)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["variant_key"] for row in rows}, {'{"p":1}', '{"p":2}'})
        # 同变体重复抢占仍幂等，且不记 warning（正常重复抢占）
        with mock.patch.object(scheduler_module.logger, "warning") as warn_same:
            third = scheduler._claim_log(
                item_id,
                "fake",
                GROUP_UMO,
                "same-key",
                "2026-12-17",
                variant_key='{"p":1}',
            )
        self.assertIsNone(third)
        self.assertFalse(warn_same.called)
        self.assertEqual(len(log_rows(db)), 2)
