import unittest

from astrbot_plugin_push_hub.hub.sessions import build_sessions


class FakeSender:
    def __init__(self, umo, sender_id, sender_name=""):
        self.umo = umo
        self.sender_id = sender_id
        self.sender_name = sender_name


class FakeAlias:
    def __init__(self, user_alias="", auto_name=""):
        self.user_alias = user_alias
        self.auto_name = auto_name


class BuildSessionsTest(unittest.TestCase):
    def test_aggregates_senders_without_admin_flags(self):
        records = [
            (FakeSender("lark:GroupMessage:oc_1", "u1", "群主"), FakeAlias("研发群")),
            (FakeSender("lark:GroupMessage:oc_1", "u2", "成员"), None),
            (FakeSender("aiocqhttp:FriendMessage:9", "u3", "私聊用户"), None),
        ]
        sessions = build_sessions(records)
        self.assertEqual(len(sessions), 2)
        group = next(item for item in sessions if item["scope"] == "group")
        self.assertEqual(group["platform"], "lark")
        self.assertEqual(group["label"], "研发群")
        self.assertNotIn("has_admin", group)
        self.assertNotIn("is_astrbot_admin", group)
        self.assertEqual(
            group["senders"],
            [
                {"sender_id": "u1", "sender_name": "群主"},
                {"sender_id": "u2", "sender_name": "成员"},
            ],
        )
        private = next(item for item in sessions if item["scope"] == "private")
        self.assertEqual(private["label"], "私聊用户")
        self.assertEqual(sessions[0]["umo"], "lark:GroupMessage:oc_1")

    def test_scope_is_case_insensitive(self):
        records = [
            (FakeSender("lark:groupmessage:oc_2", "u1", "张三"), None),
            (FakeSender("aiocqhttp:GROUPMESSAGE:1", "u2", "李四"), None),
            (FakeSender("telegram:FriendMessage:7", "u3", "王五"), None),
        ]
        sessions = {item["umo"]: item for item in build_sessions(records)}
        self.assertEqual(sessions["lark:groupmessage:oc_2"]["scope"], "group")
        self.assertEqual(sessions["aiocqhttp:GROUPMESSAGE:1"]["scope"], "group")
        self.assertEqual(sessions["telegram:FriendMessage:7"]["scope"], "private")

    def test_sorted_by_label_then_umo(self):
        records = [
            (FakeSender("telegram:GroupMessage:-100", "u2", "李四"), FakeAlias("B群")),
            (FakeSender("lark:GroupMessage:oc_1", "u1", "张三"), FakeAlias("A群")),
        ]
        sessions = build_sessions(records)
        self.assertEqual([item["label"] for item in sessions], ["A群", "B群"])

    def test_seen_rows_fill_missing_sessions_and_label(self):
        sessions = build_sessions(
            [],
            seen_rows=[
                {"umo": "telegram:GroupMessage:-100", "label": "TG 群", "kind": "group"}
            ],
        )
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["label"], "TG 群")
        self.assertEqual(sessions[0]["scope"], "group")
        self.assertEqual(sessions[0]["senders"], [])

    def test_search_filters_by_umo_label_and_sender(self):
        records = [
            (FakeSender("lark:GroupMessage:oc_1", "u1", "张三"), None),
            (FakeSender("telegram:GroupMessage:-100", "u2", "李四"), None),
        ]
        self.assertEqual(len(build_sessions(records, search="lark")), 1)
        self.assertEqual(len(build_sessions(records, search="李四")), 1)
        self.assertEqual(len(build_sessions(records, search="不存在")), 0)

    def test_ignores_broken_records(self):
        sessions = build_sessions([None, ("only-sender",), (FakeSender("", "u1"), None)])
        self.assertEqual(sessions, [])
