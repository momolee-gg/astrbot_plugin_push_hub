import os
import sqlite3
import tempfile
import threading
import unittest

from astrbot_plugin_push_hub.hub.db import (
    _STATEMENTS_V1,
    _STATEMENTS_V2,
    _STATEMENTS_V3,
    _STATEMENTS_V4,
    MIGRATIONS,
    Database,
)

EXPECTED_TABLES = {
    "subscriptions",
    "subscription_items",
    "delivery_log",
    "content_cache",
    "provider_state",
    "audit_log",
    "seen_sessions",
    "flow_sessions",
    "schema_migrations",
}


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "nested", "hub.db")
        self.db = Database(self.path).connect()
        self.db.migrate()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _insert_sub(self, conn, identity="u1", scope="group"):
        now = "2026-12-17T00:00:00"
        cur = conn.execute(
            "INSERT INTO subscriptions "
            "(target_kind, identity, umo, scope, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("umo", identity, identity, scope, "active", now, now),
        )
        return cur.lastrowid

    def test_migrate_creates_schema_and_is_idempotent(self):
        self.assertTrue(os.path.exists(self.path))
        rows = self.db.query("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row["name"] for row in rows}
        self.assertTrue(EXPECTED_TABLES <= tables)
        self.assertNotIn("quota", tables)
        item_cols = {
            row["name"] for row in self.db.query("PRAGMA table_info(subscription_items)")
        }
        self.assertTrue({"visibility", "owner_sender_id", "cancelled_at"} <= item_cols)
        log_cols = {row["name"] for row in self.db.query("PRAGMA table_info(delivery_log)")}
        self.assertTrue(
            {"content_text", "content_image_path", "variant_key"} <= log_cols
        )
        delivery_indexes = {
            row["name"]
            for row in self.db.query(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND tbl_name='delivery_log'"
            )
        }
        self.assertIn("idx_delivery_item_date_variant", delivery_indexes)
        index_rows = self.db.query(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name='subscription_items'"
        )
        index_names = {row["name"] for row in index_rows}
        self.assertTrue(
            {
                "idx_items_subscription",
                "ux_subscription_items_group",
                "ux_subscription_items_self_only",
            }
            <= index_names
        )
        rows = self.db.query("SELECT version FROM schema_migrations ORDER BY version")
        versions = [row["version"] for row in rows]
        self.assertEqual(versions, [version for version, _ in MIGRATIONS])
        self.assertEqual(versions, [1, 2, 3, 4, 5])
        self.assertEqual(self.db.migrate(), [])
        rows = self.db.query("SELECT version FROM schema_migrations ORDER BY version")
        versions_again = [row["version"] for row in rows]
        self.assertEqual(versions_again, versions)

    def test_pragmas(self):
        mode = self.db.query("PRAGMA journal_mode")[0][0]
        self.assertEqual(str(mode).lower(), "wal")
        self.assertEqual(self.db.query("PRAGMA foreign_keys")[0][0], 1)
        self.assertGreater(self.db.query("PRAGMA busy_timeout")[0][0], 0)

    def test_foreign_key_cascade_and_delivery_log_preserved(self):
        now = "2026-12-17T00:00:00"
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO subscriptions "
                "(target_kind, identity, umo, scope, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("umo", "u1", "u1", "group", "active", now, now),
            )
            sub_id = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_json, params_key, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (sub_id, "demo", "{}", "k1", now, now),
            )
            item_id = cur.lastrowid
            conn.execute(
                "INSERT INTO delivery_log "
                "(item_id, provider_id, target_identity, content_key, "
                "scheduled_date, status) VALUES (?, ?, ?, ?, ?, ?)",
                (item_id, "demo", "u1", "ck1", "2026-12-17", "sent"),
            )
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
        self.assertEqual(self.db.query("SELECT * FROM subscription_items"), [])
        logs = self.db.query("SELECT * FROM delivery_log")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["item_id"], item_id)
        self.assertEqual(logs[0]["provider_id"], "demo")

    def test_item_unique_constraint(self):
        now = "2026-12-17T00:00:00"
        with self.db.transaction() as conn:
            sub_id = self._insert_sub(conn, "u2")
            conn.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_key, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (sub_id, "demo", "k1", now, now),
            )
        with self.assertRaises(Exception):
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO subscription_items "
                    "(subscription_id, provider_id, params_key, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (sub_id, "demo", "k1", now, now),
                )
        self.assertEqual(
            self.db.query("SELECT COUNT(*) AS c FROM subscription_items")[0]["c"], 1
        )

    def test_partial_unique_indexes(self):
        now = "2026-12-17T00:00:00"
        with self.db.transaction() as conn:
            sub_id = self._insert_sub(conn, "u3")

        def add(visibility="group", owner=None, key="k1"):
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO subscription_items "
                    "(subscription_id, provider_id, params_key, visibility, "
                    "owner_sender_id, created_at, updated_at) "
                    "VALUES (?, 'demo', ?, ?, ?, ?, ?)",
                    (sub_id, key, visibility, owner, now, now),
                )

        # 1) group 同键重复拒绝
        add("group")
        with self.assertRaises(sqlite3.IntegrityError):
            add("group")
        # 2) self_only 同 owner 同键重复拒绝
        add("self_only", "u1")
        with self.assertRaises(sqlite3.IntegrityError):
            add("self_only", "u1")
        # 3) self_only 不同 owner 同键允许
        add("self_only", "u2")
        # 4) group 与 self_only 同键可共存（上方已同时存在），不同参数键允许
        add("self_only", "u1", key="k2")
        count = self.db.query("SELECT COUNT(*) AS c FROM subscription_items")[0]["c"]
        self.assertEqual(count, 4)

        # 5) 已退订项不占用唯一约束：可再次插入同参数的新行
        self.db.execute(
            "UPDATE subscription_items SET cancelled_at = ? "
            "WHERE subscription_id = ? AND visibility = 'group' AND params_key = 'k1'",
            (now, sub_id),
        )
        add("group")
        self.db.execute(
            "UPDATE subscription_items SET cancelled_at = ? "
            "WHERE subscription_id = ? AND visibility = 'self_only' "
            "AND owner_sender_id = 'u1' AND params_key = 'k1'",
            (now, sub_id),
        )
        add("self_only", "u1")
        count = self.db.query("SELECT COUNT(*) AS c FROM subscription_items")[0]["c"]
        self.assertEqual(count, 6)
        # 新的未退订行仍受唯一约束保护
        with self.assertRaises(sqlite3.IntegrityError):
            add("group")

    def test_item_check_constraints(self):
        now = "2026-12-17T00:00:00"
        with self.db.transaction() as conn:
            sub_id = self._insert_sub(conn, "u4")

        def add(visibility, owner):
            self.db.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_key, visibility, "
                "owner_sender_id, created_at, updated_at) "
                "VALUES (?, 'demo', 'k1', ?, ?, ?, ?)",
                (sub_id, visibility, owner, now, now),
            )

        with self.assertRaises(sqlite3.IntegrityError):
            add("public", None)
        with self.assertRaises(sqlite3.IntegrityError):
            add("self_only", None)
        with self.assertRaises(sqlite3.IntegrityError):
            add("self_only", "")
        with self.assertRaises(sqlite3.IntegrityError):
            add("group", "u1")
        add("group", None)
        add("self_only", "u1")
        self.assertEqual(
            self.db.query("SELECT COUNT(*) AS c FROM subscription_items")[0]["c"], 2
        )

    def test_v1_database_upgrades_to_v2_preserving_data(self):
        path = os.path.join(self.tmp.name, "legacy.db")
        now = "2026-12-17T00:00:00"
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            for stmt in _STATEMENTS_V1:
                conn.execute(stmt)
            conn.execute(
                "CREATE TABLE quota ("
                "scope_key TEXT NOT NULL, date TEXT NOT NULL, "
                "count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (scope_key, date))"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (1, 't1')"
            )
            cur = conn.execute(
                "INSERT INTO subscriptions "
                "(target_kind, identity, umo, scope, status, created_at, updated_at) "
                "VALUES ('umo', 'g1', 'g1', 'group', 'active', ?, ?)",
                (now, now),
            )
            sub_id = cur.lastrowid
            conn.execute(
                "INSERT INTO subscription_items "
                "(id, subscription_id, provider_id, params_json, params_key, "
                "frequency, weekdays_json, time_hhmm, enabled, created_at, updated_at) "
                "VALUES (11, ?, 'demo', ?, 'k1', 'weekly', '[1, 3]', "
                "'09:30', 1, ?, ?)",
                (sub_id, '{"a": 1}', now, now),
            )
            conn.execute(
                "INSERT INTO delivery_log "
                "(item_id, provider_id, target_identity, content_key, "
                "scheduled_date, status) VALUES (11, 'demo', 'g1', 'ck', "
                "'2026-12-17', 'sent')"
            )
            conn.execute(
                "INSERT INTO quota (scope_key, date, count) VALUES ('g1', '2026-12-17', 3)"
            )
            conn.commit()
        finally:
            conn.close()

        upgraded = Database(path).connect()
        try:
            self.assertEqual(upgraded.migrate(), [2, 3, 4, 5])
            versions = [
                row["version"]
                for row in upgraded.query(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
            self.assertEqual(versions, [1, 2, 3, 4, 5])
            tables = {
                row["name"]
                for row in upgraded.query(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("subscription_items", tables)
            self.assertNotIn("quota", tables)
            rows = upgraded.query("SELECT * FROM subscription_items")
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["id"], 11)
            self.assertEqual(row["params_json"], '{"a": 1}')
            self.assertEqual(row["frequency"], "weekly")
            self.assertEqual(row["weekdays_json"], "[1, 3]")
            self.assertEqual(row["time_hhmm"], "09:30")
            self.assertEqual(row["visibility"], "group")
            self.assertIsNone(row["owner_sender_id"])
            self.assertIsNone(row["cancelled_at"])
            logs = upgraded.query("SELECT * FROM delivery_log")
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["item_id"], 11)
            self.assertIsNone(logs[0]["content_text"])
            self.assertIsNone(logs[0]["content_image_path"])
            index_rows = upgraded.query(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND tbl_name='subscription_items'"
            )
            index_names = {item["name"] for item in index_rows}
            self.assertIn("idx_items_subscription", index_names)
            self.assertIn("ux_subscription_items_group", index_names)
            self.assertIn("ux_subscription_items_self_only", index_names)
            # 升级后的唯一约束与部分唯一索引语义生效
            with self.assertRaises(sqlite3.IntegrityError):
                upgraded.execute(
                    "INSERT INTO subscription_items "
                    "(subscription_id, provider_id, params_key, created_at, updated_at) "
                    "VALUES (?, 'demo', 'k1', ?, ?)",
                    (sub_id, now, now),
                )
            upgraded.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_key, visibility, "
                "owner_sender_id, created_at, updated_at) "
                "VALUES (?, 'demo', 'k1', 'self_only', 'u1', ?, ?)",
                (sub_id, now, now),
            )
            self.assertEqual(upgraded.migrate(), [])
        finally:
            upgraded.close()

    def test_v2_database_upgrades_to_v3_preserving_data(self):
        path = os.path.join(self.tmp.name, "v2.db")
        now = "2026-12-17T00:00:00"
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            for stmt in _STATEMENTS_V1:
                conn.execute(stmt)
            for stmt in _STATEMENTS_V2:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (1, 't1')"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (2, 't2')"
            )
            cur = conn.execute(
                "INSERT INTO subscriptions "
                "(target_kind, identity, umo, scope, status, created_at, updated_at) "
                "VALUES ('umo', 'g2', 'g2', 'group', 'active', ?, ?)",
                (now, now),
            )
            sub_id = cur.lastrowid
            conn.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_key, visibility, "
                "owner_sender_id, created_at, updated_at) "
                "VALUES (?, 'demo', 'k1', 'group', NULL, ?, ?)",
                (sub_id, now, now),
            )
            conn.commit()
        finally:
            conn.close()

        upgraded = Database(path).connect()
        try:
            self.assertEqual(upgraded.migrate(), [3, 4, 5])
            versions = [
                row["version"]
                for row in upgraded.query(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
            self.assertEqual(versions, [1, 2, 3, 4, 5])
            rows = upgraded.query("SELECT * FROM subscription_items")
            self.assertEqual(len(rows), 1)
            old_id = rows[0]["id"]
            self.assertIsNone(rows[0]["cancelled_at"])

            # 旧数据仍占用唯一约束
            with self.assertRaises(sqlite3.IntegrityError):
                upgraded.execute(
                    "INSERT INTO subscription_items "
                    "(subscription_id, provider_id, params_key, created_at, updated_at) "
                    "VALUES (?, 'demo', 'k1', ?, ?)",
                    (sub_id, now, now),
                )
            # 退订后同参数可再插入新行，旧行保留
            upgraded.execute(
                "UPDATE subscription_items SET cancelled_at = ? WHERE id = ?",
                (now, old_id),
            )
            upgraded.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_key, created_at, updated_at) "
                "VALUES (?, 'demo', 'k1', ?, ?)",
                (sub_id, now, now),
            )
            rows = upgraded.query("SELECT * FROM subscription_items ORDER BY id")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["id"], old_id)
            self.assertEqual(rows[0]["cancelled_at"], now)
            self.assertIsNone(rows[1]["cancelled_at"])
            self.assertEqual(upgraded.migrate(), [])
        finally:
            upgraded.close()

    def test_v3_database_upgrades_to_v4_preserving_data(self):
        path = os.path.join(self.tmp.name, "v3.db")
        now = "2026-12-17T00:00:00"
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            for stmt in _STATEMENTS_V1:
                conn.execute(stmt)
            for stmt in _STATEMENTS_V2:
                conn.execute(stmt)
            for stmt in _STATEMENTS_V3:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (1, 't1')"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (2, 't2')"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (3, 't3')"
            )
            cur = conn.execute(
                "INSERT INTO subscriptions "
                "(target_kind, identity, umo, scope, status, created_at, updated_at) "
                "VALUES ('umo', 'g3', 'g3', 'group', 'active', ?, ?)",
                (now, now),
            )
            sub_id = cur.lastrowid
            conn.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_key, visibility, "
                "owner_sender_id, created_at, updated_at) "
                "VALUES (?, 'demo', 'k1', 'group', NULL, ?, ?)",
                (sub_id, now, now),
            )
            conn.execute(
                "INSERT INTO delivery_log "
                "(item_id, provider_id, target_identity, content_key, "
                "scheduled_date, status, sent_at) "
                "VALUES (1, 'demo', 'g3', 'ck-v3', '2026-12-16', 'sent', ?)",
                (now,),
            )
            conn.commit()
        finally:
            conn.close()

        upgraded = Database(path).connect()
        try:
            self.assertEqual(upgraded.migrate(), [4, 5])
            versions = [
                row["version"]
                for row in upgraded.query(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
            self.assertEqual(versions, [1, 2, 3, 4, 5])
            logs = upgraded.query("SELECT * FROM delivery_log")
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["content_key"], "ck-v3")
            self.assertEqual(logs[0]["status"], "sent")
            # 旧数据快照两列为 NULL
            self.assertIsNone(logs[0]["content_text"])
            self.assertIsNone(logs[0]["content_image_path"])
            # 新列可写入并读取
            upgraded.execute(
                "UPDATE delivery_log SET content_text = ?, content_image_path = ? "
                "WHERE id = ?",
                ("快照文本", "/tmp/a.png", logs[0]["id"]),
            )
            updated = upgraded.query("SELECT * FROM delivery_log")[0]
            self.assertEqual(updated["content_text"], "快照文本")
            self.assertEqual(updated["content_image_path"], "/tmp/a.png")
            self.assertEqual(upgraded.migrate(), [])
        finally:
            upgraded.close()

    def test_v4_database_upgrades_to_v5_preserving_data(self):
        path = os.path.join(self.tmp.name, "v4.db")
        now = "2026-12-17T00:00:00"
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            for statements, version in (
                (_STATEMENTS_V1, 1),
                (_STATEMENTS_V2, 2),
                (_STATEMENTS_V3, 3),
                (_STATEMENTS_V4, 4),
            ):
                for stmt in statements:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (?, ?)",
                    (version, f"t{version}"),
                )
            cur = conn.execute(
                "INSERT INTO subscriptions "
                "(target_kind, identity, umo, scope, status, created_at, updated_at) "
                "VALUES ('umo', 'g4', 'g4', 'group', 'active', ?, ?)",
                (now, now),
            )
            sub_id = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO subscription_items "
                "(subscription_id, provider_id, params_json, params_key, "
                "frequency, weekdays_json, time_hhmm, enabled, visibility, "
                "created_at, updated_at) "
                "VALUES (?, 'oil_price', '{\"kind\":\"regular\"}', 'k-v4', "
                "'daily', '[]', '09:00', 1, 'group', ?, ?)",
                (sub_id, now, now),
            )
            item_id = cur.lastrowid
            conn.execute(
                "INSERT INTO delivery_log "
                "(item_id, provider_id, target_identity, content_key, "
                "scheduled_date, status, attempts, content_text) "
                "VALUES (?, 'oil_price', 'g4', 'oil:key', '2026-12-16', "
                "'sent', 1, '旧快照')",
                (item_id,),
            )
            conn.commit()
        finally:
            conn.close()

        upgraded = Database(path).connect()
        try:
            self.assertEqual(upgraded.migrate(), [5])
            versions = [
                row["version"]
                for row in upgraded.query(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
            self.assertEqual(versions, [1, 2, 3, 4, 5])
            logs = upgraded.query("SELECT * FROM delivery_log")
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["content_key"], "oil:key")
            self.assertEqual(logs[0]["content_text"], "旧快照")
            self.assertEqual(logs[0]["variant_key"], "")
            index_names = {
                row["name"]
                for row in upgraded.query(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND tbl_name='delivery_log'"
                )
            }
            self.assertIn("idx_delivery_item_date_variant", index_names)
            upgraded.execute(
                "UPDATE delivery_log SET variant_key = ? WHERE id = ?",
                ('{"kind":"regular"}', logs[0]["id"]),
            )
            updated = upgraded.query("SELECT * FROM delivery_log")[0]
            self.assertEqual(updated["variant_key"], '{"kind":"regular"}')
            self.assertEqual(upgraded.migrate(), [])
        finally:
            upgraded.close()

    def test_transaction_rollback(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO seen_sessions (umo, label) VALUES (?, ?)", ("u2", "x")
                )
                raise RuntimeError("boom")
        self.assertEqual(self.db.query("SELECT * FROM seen_sessions"), [])

    def test_nested_transaction_savepoint(self):
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO seen_sessions (umo) VALUES (?)", ("outer",))
            with self.assertRaises(RuntimeError):
                with self.db.transaction() as inner:
                    inner.execute("INSERT INTO seen_sessions (umo) VALUES (?)", ("inner",))
                    raise RuntimeError("boom")
        rows = [row["umo"] for row in self.db.query("SELECT umo FROM seen_sessions")]
        self.assertEqual(rows, ["outer"])

    def test_concurrent_writes_no_lock_error(self):
        errors = []

        def worker(idx):
            db = Database(self.path)
            try:
                db.connect()
                for n in range(10):
                    with db.transaction() as conn:
                        conn.execute(
                            "INSERT INTO seen_sessions (umo, label) VALUES (?, ?)",
                            (f"t{idx}-{n}", "x"),
                        )
            except Exception as exc:
                errors.append(exc)
            finally:
                db.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        count = self.db.query("SELECT COUNT(*) AS c FROM seen_sessions")[0]["c"]
        self.assertEqual(count, 40)
