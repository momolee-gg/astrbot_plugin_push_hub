import unittest
from datetime import datetime

from astrbot_plugin_push_hub.hub import insights
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.provider import build_default_registry


class StatsBlockedConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.db.migrate()
        self.registry = build_default_registry()
        self.now = "2026-12-17T09:00:00"
        blocked = "lark:GroupMessage:blocked"
        normal = "lark:FriendMessage:ok"
        for umo in (blocked, normal):
            self.db.execute(
                "INSERT INTO subscriptions (target_kind, identity, umo, scope, status, "
                "created_at, updated_at) VALUES ('umo', ?, ?, ?, 'active', ?, ?)",
                (umo, umo, "group" if "Group" in umo else "private", self.now, self.now),
            )
        for sid in (1, 2):
            self.db.execute(
                "INSERT INTO subscription_items (subscription_id, provider_id, params_json, "
                "params_key, frequency, weekdays_json, time_hhmm, enabled, created_at, "
                "updated_at, visibility, owner_sender_id) VALUES (?, 'demo', "
                "'{\"topics\": [\"公告\"], \"detail\": true}', ?, 'daily', '[]', "
                "'08:00', 1, ?, ?, 'group', NULL)",
                (sid, '{"detail":true,"topics":["公告"]}', self.now, self.now),
            )
        self.prefs = Prefs({"hub": {"blocked_targets": [blocked]}})

    def tearDown(self):
        self.db.close()

    def _add_subscription(self, umo: str, scope: str) -> int:
        cursor = self.db.execute(
            "INSERT INTO subscriptions (target_kind, identity, umo, scope, status, "
            "created_at, updated_at) VALUES ('umo', ?, ?, ?, 'active', ?, ?)",
            (umo, umo, scope, self.now, self.now),
        )
        return int(cursor.lastrowid)

    def _add_item(
        self,
        subscription_id: int,
        *,
        params_key: str,
        cancelled_at: str | None = None,
    ) -> int:
        cursor = self.db.execute(
            "INSERT INTO subscription_items (subscription_id, provider_id, params_json, "
            "params_key, frequency, weekdays_json, time_hhmm, enabled, created_at, "
            "updated_at, visibility, owner_sender_id, cancelled_at) "
            "VALUES (?, 'demo', '{}', ?, 'daily', '[]', '08:00', ?, ?, ?, "
            "'group', NULL, ?)",
            (
                subscription_id,
                params_key,
                0 if cancelled_at else 1,
                self.now,
                self.now,
                cancelled_at,
            ),
        )
        return int(cursor.lastrowid)

    def _stats(self):
        return insights.overview_stats(
            self.db,
            self.registry,
            days=7,
            today=datetime(2026, 12, 17),
            prefs=self.prefs,
        )

    def test_active_items_excludes_blocked_subjects_consistently(self):
        stats = self._stats()
        self.assertEqual(
            stats["subscriptions"],
            {
                "subscriptions": 2,
                "items": 2,
                "active_items": 1,
                "paused_items": 1,
                "cancelled_items": 0,
            },
        )

        overview = insights.overview_subscriptions(self.db, self.registry, self.prefs)
        self.assertEqual(overview["summary"]["active_items"], 1)
        self.assertEqual(
            overview["summary"]["active_items"],
            stats["subscriptions"]["active_items"],
        )
        self.assertEqual(
            overview["summary"]["subscriptions"],
            stats["subscriptions"]["subscriptions"],
        )
        self.assertEqual(overview["summary"]["cancelled_items"], 0)
        self.assertEqual(overview["summary"]["paused_items"], 1)
        blocked_sub = [
            s for s in overview["subscriptions"] if s["umo"] == "lark:GroupMessage:blocked"
        ][0]
        self.assertTrue(blocked_sub["blocked"])
        self.assertEqual(blocked_sub["status_label"], "黑名单")
        self.assertEqual(blocked_sub["active_item_count"], 0)
        self.assertEqual(blocked_sub["cancelled_item_count"], 0)

    def test_empty_residual_subscription_listed_and_counted_consistently(self):
        # 历史残留的空订阅主体（无任何订阅项）：列表照常返回，并计入「全部订阅主体」口径
        # （overview_subscriptions.summary.subscriptions 与 overview_stats.subscriptions
        #  统一按全部主体计数）
        self._add_subscription("lark:FriendMessage:ghost", "private")
        overview = insights.overview_subscriptions(self.db, self.registry, self.prefs)
        self.assertEqual(overview["summary"]["subscriptions"], 3)
        ghost = [
            s for s in overview["subscriptions"] if s["umo"] == "lark:FriendMessage:ghost"
        ]
        self.assertEqual(len(ghost), 1)
        self.assertEqual(ghost[0]["items"], [])
        self.assertEqual(ghost[0]["item_count"], 0)
        self.assertEqual(ghost[0]["active_item_count"], 0)
        self.assertEqual(ghost[0]["cancelled_item_count"], 0)
        stats = self._stats()
        self.assertEqual(stats["subscriptions"]["subscriptions"], 3)
        self.assertEqual(
            stats["subscriptions"]["subscriptions"],
            overview["summary"]["subscriptions"],
        )

    def test_cancelled_only_subject_and_counts_consistency(self):
        # 仅含已退订项的主体：出现在列表（all），但不计入 stats 的订阅主体数/项数
        only_cancelled_sub = self._add_subscription(
            "lark:FriendMessage:cancelled_only", "private"
        )
        self._add_item(only_cancelled_sub, params_key="k-old", cancelled_at=self.now)
        # 普通主体：追加一条已退订项，验证有效/暂停/退订计数口径一致
        self._add_item(2, params_key="k-old", cancelled_at=self.now)

        overview = insights.overview_subscriptions(self.db, self.registry, self.prefs)
        self.assertEqual(overview["summary"]["subscriptions"], 3)
        self.assertEqual(overview["summary"]["items"], 4)
        self.assertEqual(overview["summary"]["active_items"], 1)
        self.assertEqual(overview["summary"]["paused_items"], 1)
        self.assertEqual(overview["summary"]["cancelled_items"], 2)
        self.assertEqual(overview["summary"]["blocked"], 1)
        self.assertEqual(
            overview["summary"]["paused_items"]
            + overview["summary"]["active_items"]
            + overview["summary"]["cancelled_items"],
            overview["summary"]["items"],
        )

        subs_by_umo = {s["umo"]: s for s in overview["subscriptions"]}
        cancelled_only = subs_by_umo["lark:FriendMessage:cancelled_only"]
        self.assertEqual(cancelled_only["item_count"], 1)
        self.assertEqual(cancelled_only["active_item_count"], 0)
        self.assertEqual(cancelled_only["cancelled_item_count"], 1)
        self.assertTrue(cancelled_only["items"][0]["cancelled"])
        self.assertEqual(cancelled_only["items"][0]["status_label"], "退订")
        normal_sub = subs_by_umo["lark:FriendMessage:ok"]
        self.assertEqual(normal_sub["item_count"], 2)
        self.assertEqual(normal_sub["active_item_count"], 1)
        self.assertEqual(normal_sub["cancelled_item_count"], 1)

        # 仅有退订项的主体不出现在 active / paused 过滤结果中
        active = insights.overview_subscriptions(
            self.db, self.registry, self.prefs, status="active"
        )
        self.assertEqual(
            [s["umo"] for s in active["subscriptions"]], ["lark:FriendMessage:ok"]
        )
        paused = insights.overview_subscriptions(
            self.db, self.registry, self.prefs, status="paused"
        )
        self.assertEqual(paused["subscriptions"], [])

        stats = self._stats()["subscriptions"]
        # 订阅主体数与 overview_subscriptions.summary 同口径：全部主体（含仅退订项的主体）
        self.assertEqual(stats["subscriptions"], 3)
        self.assertEqual(stats["subscriptions"], overview["summary"]["subscriptions"])
        self.assertEqual(stats["items"], 2)
        self.assertEqual(stats["active_items"], 1)
        self.assertEqual(stats["paused_items"], 1)
        self.assertEqual(stats["cancelled_items"], 2)
        self.assertEqual(stats["active_items"], overview["summary"]["active_items"])
        self.assertEqual(stats["paused_items"], overview["summary"]["paused_items"])
        self.assertEqual(stats["cancelled_items"], overview["summary"]["cancelled_items"])


if __name__ == "__main__":
    unittest.main()
