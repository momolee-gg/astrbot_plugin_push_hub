import json
import os
import tempfile
import unittest

from astrbot_plugin_push_hub.hub.audit import (
    ACTION_SUBSCRIBE,
    list_recent,
    record,
)
from astrbot_plugin_push_hub.hub.db import Database


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "hub.db")).connect()
        self.db.migrate()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_record_and_list_recent(self):
        with self.db.transaction() as conn:
            first_id = record(
                conn,
                action=ACTION_SUBSCRIBE,
                actor_umo="aiocqhttp:GroupMessage:1",
                actor_id="u1",
                target="aiocqhttp:GroupMessage:1",
                detail={"provider_id": "demo", "params": {"topics": ["公告"]}},
                ts="2026-12-17T09:00:00",
            )
        with self.db.transaction() as conn:
            second_id = record(conn, action="subscription_delete", target="g1")
        self.assertGreater(second_id, first_id)
        rows = list_recent(self.db.connection, limit=10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["action"], "subscription_delete")
        self.assertIsNone(rows[0]["detail_json"])
        self.assertEqual(rows[1]["id"], first_id)
        self.assertEqual(rows[1]["actor_id"], "u1")
        self.assertEqual(json.loads(rows[1]["detail_json"])["provider_id"], "demo")

    def test_record_requires_action(self):
        with self.db.transaction() as conn:
            with self.assertRaises(ValueError):
                record(conn, action="")

    def test_audit_rolls_back_with_transaction(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction() as conn:
                record(conn, action=ACTION_SUBSCRIBE, target="g1")
                raise RuntimeError("boom")
        self.assertEqual(self.db.query("SELECT COUNT(*) AS c FROM audit_log")[0]["c"], 0)
