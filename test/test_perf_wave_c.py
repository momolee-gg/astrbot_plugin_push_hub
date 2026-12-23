"""性能优化第三波 A：索引与日志/统计查询下推的语义回归（定向单测）。"""

import unittest
from datetime import date

from astrbot_plugin_push_hub.hub import insights
from astrbot_plugin_push_hub.hub.db import Database

NOW = "2026-12-17T00:00:00"


class _FakeProvider:
    def __init__(self, pid, name):
        self.id = pid
        self.name = name
        self.params = []


class _FakeRegistry:
    def __init__(self):
        self._providers = {
            "demo": _FakeProvider("demo", "测试订阅源"),
            "oil_price": _FakeProvider("oil_price", "油价"),
        }

    def get(self, pid):
        return self._providers.get(pid)

    def all(self):
        return list(self._providers.values())


class PerfWaveCSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:").connect()
        self.db.migrate()
        self.registry = _FakeRegistry()
        self._seq = 0

    def tearDown(self):
        self.db.close()

    def _add_sub(self, identity="lark:GroupMessage:oc_1", status="active"):
        cur = self.db.execute(
            "INSERT INTO subscriptions (target_kind, identity, umo, scope, status, "
            "created_at, updated_at) VALUES ('umo', ?, ?, 'group', ?, ?, ?)",
            (identity, identity, status, NOW, NOW),
        )
        return cur.lastrowid

    def _add_item(
        self,
        sub_id,
        provider_id="demo",
        *,
        enabled=1,
        frequency="daily",
        cancelled_at=None,
        params_key=None,
    ):
        self._seq += 1
        cur = self.db.execute(
            "INSERT INTO subscription_items (subscription_id, provider_id, params_json, "
            "params_key, frequency, weekdays_json, time_hhmm, enabled, created_at, "
            "updated_at, visibility, owner_sender_id, cancelled_at) "
            "VALUES (?, ?, '{}', ?, ?, '[]', '08:00', ?, ?, ?, 'group', NULL, ?)",
            (
                sub_id,
                provider_id,
                params_key or f"k{self._seq}",
                frequency,
                enabled,
                NOW,
                NOW,
                cancelled_at,
            ),
        )
        return cur.lastrowid

    def _add_log(
        self,
        item_id,
        *,
        provider_id="demo",
        target_identity="lark:GroupMessage:oc_1",
        content_key=None,
        scheduled_date="2026-12-17",
        status="sent",
        attempts=1,
        error=None,
        sent_at=None,
        content_text=None,
    ):
        self._seq += 1
        cur = self.db.execute(
            "INSERT INTO delivery_log (item_id, provider_id, target_identity, content_key, "
            "scheduled_date, status, attempts, error, sent_at, content_text, variant_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')",
            (
                item_id,
                provider_id,
                target_identity,
                content_key or f"ck:{self._seq}",
                scheduled_date,
                status,
                attempts,
                error,
                sent_at,
                content_text,
            ),
        )
        return cur.lastrowid

    def test_delivery_logs_search_escapes_unicode_and_provider_name(self):
        sub = self._add_sub()
        item = self._add_item(sub)
        pct = self._add_log(item, error="discount 100% today", status="failed")
        pct_decoy = self._add_log(item, error="discount 10000 today", status="failed")
        under = self._add_log(item, error="user_name conflict", status="failed")
        under_decoy = self._add_log(item, error="userXname conflict", status="failed")
        slash = self._add_log(item, error="back\\slash", status="failed")
        uni = self._add_log(item, error="ÜBER FEHLER", status="failed")
        ghost = self._add_log(
            999999,
            provider_id="ghost",
            target_identity="lark:GroupMessage:oc_other",
        )
        oil = self._add_log(item, provider_id="oil_price", content_key="oil:1")

        def ids(keyword):
            result = insights.query_delivery_logs(self.db, self.registry, search=keyword)
            return [entry["id"] for entry in result["logs"]]

        self.assertEqual(ids("100%"), [pct])
        self.assertEqual(ids("user_"), [under])
        self.assertEqual(ids("back\\slash"), [slash])
        self.assertEqual(ids("über"), [uni])
        self.assertEqual(
            ids("测试订阅源"), [uni, slash, under_decoy, under, pct_decoy, pct]
        )
        # provider_name 通过 registry 匹配（油价）；ghost 走 pid 兜底
        self.assertEqual(ids("油价"), [oil])
        self.assertEqual(ids("ghost"), [ghost])
        self.assertEqual(ids("完全不存在的关键字"), [])

        # 搜索 + 分页 + summary（summary 基于过滤后全量）
        result = insights.query_delivery_logs(
            self.db, self.registry, search="测试订阅源", page=2, page_size=2
        )
        # 匹配行按 scheduled_date DESC, id DESC（同一日期，按 id 倒序）
        self.assertEqual(result["total"], 6)
        self.assertEqual(result["pages"], 3)
        self.assertEqual(result["page"], 2)
        self.assertEqual(result["page_size"], 2)
        self.assertEqual([entry["id"] for entry in result["logs"]], [under_decoy, under])
        self.assertEqual(
            result["summary"], {"total": 6, "sent": 0, "failed": 6, "pending": 0}
        )

    def test_delivery_logs_ghost_rows_and_pagination_boundaries(self):
        sub = self._add_sub()
        item = self._add_item(sub)
        normal = self._add_log(item, content_text="正文", scheduled_date="2026-12-16")
        ghost = self._add_log(
            777777,
            provider_id="ghost",
            target_identity="lark:GroupMessage:oc_ghost",
            scheduled_date="2026-12-17",
        )
        result = insights.query_delivery_logs(self.db, self.registry)
        self.assertEqual([entry["id"] for entry in result["logs"]], [ghost, normal])
        ghost_entry = result["logs"][0]
        self.assertIsNone(ghost_entry["umo"])
        self.assertEqual(ghost_entry["params_text"], "")
        self.assertEqual(ghost_entry["provider_name"], "ghost")
        self.assertFalse(ghost_entry["has_image"])
        self.assertEqual(ghost_entry["content_text"], "")

        # 幽灵行可被搜索命中，且字段与排序不变
        result = insights.query_delivery_logs(self.db, self.registry, search="oc_ghost")
        self.assertEqual([entry["id"] for entry in result["logs"]], [ghost])
        self.assertEqual(
            result["summary"], {"total": 1, "sent": 1, "failed": 0, "pending": 0}
        )

        # 越界页：logs 为空，page 保持请求值，pages/total 正常
        result = insights.query_delivery_logs(self.db, self.registry, page=9, page_size=500)
        self.assertEqual(result["logs"], [])
        self.assertEqual(result["page"], 9)
        self.assertEqual(result["page_size"], 100)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["pages"], 1)

    def test_overview_subscriptions_last_delivery_only_for_page_items(self):
        subs = []
        for idx in range(12):
            sub = self._add_sub(f"lark:GroupMessage:oc_{idx}")
            item = self._add_item(sub, params_key=f"k{idx}")
            subs.append((sub, item))
        for idx, (_sub, item) in enumerate(subs):
            self._add_log(
                item,
                scheduled_date="2026-12-15",
                status="sent",
                sent_at="2026-12-15T08:00:00",
            )
            self._add_log(
                item,
                scheduled_date="2026-12-16" if idx % 2 == 0 else "2026-12-17",
                status="failed",
                error="boom",
            )
            if idx % 2 == 0:
                # 同日多行：取 id 最大的那条
                self._add_log(
                    item,
                    scheduled_date="2026-12-17",
                    status="sent",
                    sent_at="2026-12-17T09:00:00",
                )

        page1 = insights.overview_subscriptions(self.db, self.registry, page=1, page_size=5)
        page2 = insights.overview_subscriptions(self.db, self.registry, page=2, page_size=5)
        self.assertEqual(page1["total"], 12)
        self.assertEqual(page1["pages"], 3)
        self.assertEqual(
            [sub["id"] for sub in page1["subscriptions"]],
            [sid for sid, _ in subs[:5]],
        )
        self.assertEqual(
            [sub["id"] for sub in page2["subscriptions"]],
            [sid for sid, _ in subs[5:10]],
        )
        for idx, sub in enumerate(page1["subscriptions"] + page2["subscriptions"]):
            last = sub["items"][0]["last_delivery"]
            if idx % 2 == 0:
                self.assertEqual(
                    last,
                    {
                        "status": "sent",
                        "scheduled_date": "2026-12-17",
                        "sent_at": "2026-12-17T09:00:00",
                    },
                )
            else:
                self.assertEqual(
                    last,
                    {
                        "status": "failed",
                        "scheduled_date": "2026-12-17",
                        "sent_at": None,
                    },
                )

    def test_overview_stats_merged_status_counts_match_manual(self):
        sub = self._add_sub()
        item = self._add_item(sub)
        self._add_log(
            item,
            scheduled_date="2026-12-17",
            status="sent",
            sent_at="2026-12-17T08:00:00",
        )
        self._add_log(item, scheduled_date="2026-12-17", status="failed", error="timeout")
        self._add_log(item, scheduled_date="2026-12-17", status="failed", error="")
        self._add_log(
            item,
            scheduled_date="2026-12-16",
            status="sent",
            sent_at="2026-12-16T08:00:00",
        )
        self._add_log(item, scheduled_date="2026-12-16", status="pending")
        stats = insights.overview_stats(
            self.db, self.registry, days=3, today=date(2026, 12, 17)
        )
        self.assertEqual(
            stats["totals"],
            {
                "deliveries": 5,
                "sent": 2,
                "failed": 2,
                "pending": 1,
                "success_rate": 50.0,
                "today": 3,
                "today_sent": 1,
                "today_failed": 2,
            },
        )
        self.assertEqual(
            stats["subscriptions"],
            {
                "subscriptions": 1,
                "items": 1,
                "active_items": 1,
                "paused_items": 0,
                "cancelled_items": 0,
            },
        )
        self.assertEqual(stats["daily"][-1]["date"], "2026-12-17")
        self.assertEqual(
            stats["daily"][-1],
            {"date": "2026-12-17", "total": 3, "sent": 1, "failed": 2, "pending": 0},
        )
        self.assertEqual(
            stats["daily"][-2],
            {"date": "2026-12-16", "total": 2, "sent": 1, "failed": 0, "pending": 1},
        )
        self.assertEqual(
            stats["errors"],
            [
                {"error": "timeout", "count": 1},
                {"error": "未知错误", "count": 1},
            ],
        )


if __name__ == "__main__":
    unittest.main()
