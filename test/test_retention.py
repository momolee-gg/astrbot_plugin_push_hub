import unittest
from datetime import datetime

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.retention import purge_history
from astrbot_plugin_push_hub.hub.scheduler import Scheduler
from astrbot_plugin_push_hub.hub.state import ProviderState

NOW = datetime(2026, 12, 22, 10, 0)
# NOW - 90 天 = 2026-09-23（边界当天保留）
CUTOFF_DATE = "2026-09-23"


def make_db():
    db = Database(":memory:")
    db.migrate()
    return db


def add_delivery(db, scheduled_date, *, item_id=1, content_key=None):
    db.execute(
        "INSERT INTO delivery_log "
        "(item_id, provider_id, target_identity, content_key, scheduled_date, status) "
        "VALUES (?, 'fake', 'target', ?, ?, 'sent')",
        (
            item_id,
            content_key or f"key:{item_id}:{scheduled_date}",
            scheduled_date,
        ),
    )


def add_audit(db, ts):
    db.execute(
        "INSERT INTO audit_log (ts, action) VALUES (?, 'test')",
        (ts,),
    )


def add_cache(db, content_key, *, created_at, expires_at):
    db.execute(
        "INSERT INTO content_cache "
        "(content_key, provider_id, payload_json, created_at, expires_at) "
        "VALUES (?, 'fake', '{}', ?, ?)",
        (content_key, created_at, expires_at),
    )


def delivery_dates(db):
    return [
        row["scheduled_date"] for row in db.query("SELECT scheduled_date FROM delivery_log")
    ]


def audit_ts(db):
    return [row["ts"] for row in db.query("SELECT ts FROM audit_log ORDER BY id")]


def state_keys(db):
    return [row["key"] for row in db.query("SELECT key FROM provider_state ORDER BY key")]


def cache_keys(db):
    return [row["content_key"] for row in db.query("SELECT content_key FROM content_cache")]


class PurgeHistoryDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()

    def test_default_90_days_deletes_old_and_keeps_boundary_day(self):
        add_delivery(self.db, "2026-09-22")  # 早于 cutoff：删除
        add_delivery(self.db, CUTOFF_DATE)  # 边界当天：保留
        add_delivery(self.db, "2026-12-22")  # 最近：保留
        result = purge_history(self.db, days=90, now=NOW)
        self.assertEqual(result["delivery_log"], 1)
        self.assertEqual(sorted(delivery_dates(self.db)), [CUTOFF_DATE, "2026-12-22"])

    def test_days_zero_or_negative_does_not_delete(self):
        add_delivery(self.db, "2000-01-01")
        add_audit(self.db, "2000-01-01T00:00:00")
        ProviderState(self.db).set("oil_price", "quota:2000-01-01", 1)
        for days in (0, -1, -365):
            result = purge_history(self.db, days=days, now=NOW)
            self.assertEqual(
                result,
                {"delivery_log": 0, "audit_log": 0, "provider_state": 0},
            )
        self.assertEqual(len(delivery_dates(self.db)), 1)
        self.assertEqual(len(audit_ts(self.db)), 1)
        self.assertEqual(state_keys(self.db), ["quota:2000-01-01"])

    def test_idempotent_second_run_deletes_nothing(self):
        add_delivery(self.db, "2000-01-01")
        first = purge_history(self.db, days=90, now=NOW)
        self.assertEqual(first["delivery_log"], 1)
        second = purge_history(self.db, days=90, now=NOW)
        self.assertEqual(second["delivery_log"], 0)
        self.assertEqual(delivery_dates(self.db), [])

    def test_large_batch_deletes_in_batches(self):
        for idx in range(7):
            add_delivery(
                self.db,
                "2000-01-01",
                item_id=idx + 1,
                content_key=f"old:{idx}",
            )
        add_delivery(self.db, "2026-12-22", item_id=99, content_key="new")
        orig_execute = self.db.execute
        calls = []

        def recording(sql, params=()):
            calls.append(sql)
            return orig_execute(sql, params)

        self.db.execute = recording
        result = purge_history(self.db, days=90, now=NOW, batch_size=2)
        self.assertEqual(result["delivery_log"], 7)
        delete_calls = [s for s in calls if s.startswith("DELETE FROM delivery_log")]
        # 7 行、每批 2 行：2 + 2 + 2 + 1（最后一批不足即结束）= 4 次
        self.assertEqual(len(delete_calls), 4)
        self.assertEqual(delivery_dates(self.db), ["2026-12-22"])

    def test_content_cache_untouched_including_permanent_rows(self):
        add_cache(
            self.db,
            "forever",
            created_at="2000-01-01T00:00:00",
            expires_at=None,
        )
        add_cache(
            self.db,
            "expired",
            created_at="2000-01-01T00:00:00",
            expires_at="2000-01-02T00:00:00",
        )
        result = purge_history(self.db, days=90, now=NOW)
        self.assertNotIn("content_cache", result)
        self.assertEqual(set(cache_keys(self.db)), {"forever", "expired"})


class PurgeHistoryAuditTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()

    def test_audit_log_cleaned_by_ts_and_keeps_boundary_day(self):
        add_audit(self.db, "2026-09-22T23:59:59")  # cutoff 前：删除
        add_audit(self.db, "2026-09-23T00:00:00")  # 边界当天零点：保留
        add_audit(self.db, "2026-09-23T00:00:01")  # 边界当天：保留
        add_audit(self.db, "2026-12-22T09:00:00")  # 最近：保留
        result = purge_history(self.db, days=90, now=NOW)
        self.assertEqual(result["audit_log"], 1)
        self.assertEqual(
            audit_ts(self.db),
            [
                "2026-09-23T00:00:00",
                "2026-09-23T00:00:01",
                "2026-12-22T09:00:00",
            ],
        )

    def test_audit_log_batches(self):
        for idx in range(5):
            add_audit(self.db, f"2000-01-0{idx + 1}T00:00:00")
        result = purge_history(self.db, days=90, now=NOW, batch_size=2)
        self.assertEqual(result["audit_log"], 5)
        self.assertEqual(audit_ts(self.db), [])


class PurgeHistoryProviderStateTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.state = ProviderState(self.db)

    def test_only_stale_dated_keys_deleted_and_fixed_keys_kept(self):
        stale_keys = [
            "official_cache:2026-09-22",
            "window_cache:2026-09-22:广东",
            "window_cache_meta:2026-09-22",
            "window_cache:2026-09-22",
            "quota:2026-09-22",
            "resend:telegram:GroupMessage:1:2026-09-22",
            "predict:2026-09-22",
            "inst:2026-09-22",
            "track:2026-09-22",
        ]
        kept_keys = [
            "official_cache:2026-09-23",  # 边界当天
            "window_cache:2026-12-22:广东",
            "predict:2026-12-22",
            "history:广东",  # 固定键（60 天上限由业务自管）
            "last_style",  # 固定键
            "__scheduler_event_poll_last_at",  # 固定键
            "bad:2026-13-40",  # 非合法日期段
            "digits:20260922",  # 无连字符日期段
            "prefix:12026-09-22",  # 日期段前紧邻数字，不匹配
            "range:2026-09-01:2026-12-22",  # 含未过期日期段，保守保留
        ]
        for key in stale_keys:
            self.state.set("oil_price", key, {"v": key})
        for key in kept_keys:
            self.state.set("oil_price", key, {"v": key})
        self.state.set("other_provider", "quota:2026-09-22", 1)

        result = purge_history(self.db, days=90, now=NOW)
        self.assertEqual(result["provider_state"], len(stale_keys) + 1)
        remaining = set(state_keys(self.db))
        self.assertEqual(remaining, set(kept_keys))

    def test_provider_state_batches(self):
        for idx in range(5):
            self.state.set("p", f"quota:2000-01-0{idx + 1}", idx)
        result = purge_history(self.db, days=90, now=NOW, batch_size=2)
        self.assertEqual(result["provider_state"], 5)
        self.assertEqual(state_keys(self.db), [])


class PurgeHistoryResilienceTest(unittest.TestCase):
    def test_failure_is_swallowed(self):
        class RaisingDb:
            def execute(self, *args, **kwargs):
                raise RuntimeError("boom")

            def query(self, *args, **kwargs):
                raise RuntimeError("boom")

        result = purge_history(RaisingDb(), days=90, now=NOW)
        self.assertEqual(result, {"delivery_log": 0, "audit_log": 0, "provider_state": 0})

    def test_no_db_is_safe(self):
        self.assertEqual(
            purge_history(None, days=90, now=NOW),
            {"delivery_log": 0, "audit_log": 0, "provider_state": 0},
        )


class SchedulerRetentionTriggerTest(unittest.IsolatedAsyncioTestCase):
    def _prefs(self, retention_days):
        return Prefs(
            {
                "hub": {
                    "quiet_hours": "off",
                    "retention_days": retention_days,
                }
            }
        )

    async def test_runs_once_per_day(self):
        db = make_db()
        add_delivery(db, "2000-01-01")
        scheduler = Scheduler(db=db, prefs=self._prefs(90))

        await scheduler.tick(datetime(2026, 12, 22, 10, 0))
        self.assertEqual(delivery_dates(db), [])

        # 同一天再次 tick 不重复清理
        add_delivery(db, "2000-01-02", content_key="k2")
        await scheduler.tick(datetime(2026, 12, 22, 11, 0))
        self.assertEqual(delivery_dates(db), ["2000-01-02"])

        # 跨天后第一个 tick 再清理一次
        await scheduler.tick(datetime(2026, 12, 23, 0, 1))
        self.assertEqual(delivery_dates(db), [])

    async def test_zero_days_skips_cleanup(self):
        db = make_db()
        add_delivery(db, "2000-01-01")
        scheduler = Scheduler(db=db, prefs=self._prefs(0))
        await scheduler.tick(NOW)
        self.assertEqual(delivery_dates(db), ["2000-01-01"])


if __name__ == "__main__":
    unittest.main()
