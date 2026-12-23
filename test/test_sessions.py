import unittest

from astrbot_plugin_push_hub.hub.sessions import (
    build_sessions,
    resolve_session_names,
)


class FakeSender:
    def __init__(self, umo, sender_id, sender_name=""):
        self.umo = umo
        self.sender_id = sender_id
        self.sender_name = sender_name


class FakeAlias:
    def __init__(self, user_alias="", auto_name=""):
        self.user_alias = user_alias
        self.auto_name = auto_name


class FakeAliasRow:
    def __init__(self, umo, user_alias="", auto_name=""):
        self.umo = umo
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


class ResolveSessionNamesTest(unittest.TestCase):
    def test_group_prefers_group_name_over_alias(self):
        names = resolve_session_names(
            [(FakeSender("lark:GroupMessage:oc_1", "u1", "张三"), FakeAlias("研发群"))],
            seen_rows=[
                {
                    "umo": "lark:GroupMessage:oc_1",
                    "label": "张三",
                    "kind": "group",
                    "group_name": "产品研发群",
                }
            ],
        )
        info = names["lark:GroupMessage:oc_1"]
        self.assertEqual(info["name"], "产品研发群")
        self.assertEqual(info["source"], "group")
        self.assertEqual(info["members"], ["张三"])
        self.assertEqual(info["member_count"], 1)
        self.assertEqual(info["scope"], "group")

    def test_group_uses_alias_when_group_name_missing(self):
        names = resolve_session_names(
            [(FakeSender("lark:GroupMessage:oc_1", "u1", "群主"), FakeAlias("研发群"))]
        )
        info = names["lark:GroupMessage:oc_1"]
        self.assertEqual(info["name"], "研发群")
        self.assertEqual(info["source"], "alias")

    def test_group_without_alias_keeps_name_empty_and_lists_members(self):
        names = resolve_session_names(
            [
                (FakeSender("lark:GroupMessage:oc_1", "u1", "张三"), None),
                (FakeSender("lark:GroupMessage:oc_1", "u2", "李四"), None),
                (FakeSender("lark:GroupMessage:oc_1", "u3", "张三"), None),
                (FakeSender("lark:GroupMessage:oc_1", "u4", ""), None),
            ]
        )
        info = names["lark:GroupMessage:oc_1"]
        self.assertEqual(info["name"], "")
        self.assertEqual(info["source"], "")
        self.assertEqual(info["members"], ["张三", "李四"])
        self.assertEqual(info["member_count"], 2)

    def test_private_uses_alias_then_sender_name_then_seen_label(self):
        names = resolve_session_names(
            [
                (
                    FakeSender("aiocqhttp:FriendMessage:1", "u1", "昵称甲"),
                    FakeAlias("别名甲"),
                ),
                (FakeSender("aiocqhttp:FriendMessage:2", "u2", "昵称乙"), None),
            ],
            seen_rows=[
                {
                    "umo": "aiocqhttp:FriendMessage:3",
                    "label": "历史昵称",
                    "kind": "private",
                }
            ],
        )
        first = names["aiocqhttp:FriendMessage:1"]
        self.assertEqual((first["name"], first["source"]), ("别名甲", "alias"))
        self.assertEqual(first["scope"], "private")
        second = names["aiocqhttp:FriendMessage:2"]
        self.assertEqual((second["name"], second["source"]), ("昵称乙", "sender"))
        third = names["aiocqhttp:FriendMessage:3"]
        self.assertEqual((third["name"], third["source"]), ("历史昵称", "sender"))

    def test_members_truncated_to_eight_but_count_kept(self):
        records = [
            (FakeSender("telegram:GroupMessage:-1", str(i), f"成员{i}"), None)
            for i in range(10)
        ]
        info = resolve_session_names(records)["telegram:GroupMessage:-1"]
        self.assertEqual(len(info["members"]), 8)
        self.assertEqual(info["member_count"], 10)

    def test_id_like_names_are_ignored(self):
        private_umo = "lark:FriendMessage:ou_fd57d504b35dce747cf6d51f50976b49"
        group_umo = "lark:GroupMessage:oc_7d4a4e8282b8bd317590e641b9f153fc"
        names = resolve_session_names(
            [
                (FakeSender(private_umo, "u1", "ou_fd57d"), FakeAlias("ou_fd57d504b")),
                (FakeSender(group_umo, "u2", "ou_7f022"), None),
            ],
            seen_rows=[
                {"umo": private_umo, "label": "ou_fd57d", "kind": "private"},
                {
                    "umo": group_umo,
                    "label": "ou_fd57d",
                    "group_name": "oc_7d4a4e8",
                    "kind": "group",
                },
            ],
        )
        private = names[private_umo]
        self.assertEqual((private["name"], private["source"]), ("", ""))
        self.assertEqual(private["members"], [])
        self.assertEqual(private["member_count"], 0)
        group = names[group_umo]
        self.assertEqual((group["name"], group["source"]), ("", ""))
        self.assertEqual(group["members"], [])

        # 真名不受影响
        real = resolve_session_names(
            [(FakeSender(private_umo, "u1", "张三"), FakeAlias("小助手"))]
        )[private_umo]
        self.assertEqual((real["name"], real["source"]), ("小助手", "alias"))
        self.assertEqual(real["members"], ["张三"])

    def test_alias_records_fill_sessions_missing_from_sender_dedupe(self):
        private = "lark:FriendMessage:ou_1"
        group = "lark:GroupMessage:oc_2"
        alias_rows = [
            FakeAliasRow(private, auto_name="Albert"),
            FakeAliasRow(group, auto_name="一亩地"),
        ]
        names = resolve_session_names(
            [(FakeSender(private, "u1", "Albert"), FakeAlias("Albert"))],
            alias_records=alias_rows,
        )
        self.assertEqual(names[group]["name"], "一亩地")
        self.assertEqual(names[group]["source"], "alias")
        self.assertEqual(names[group]["scope"], "group")
        self.assertEqual(names[private]["name"], "Albert")
        sessions = {
            item["umo"]: item
            for item in build_sessions(
                [(FakeSender(private, "u1", "Albert"), None)],
                alias_records=alias_rows,
            )
        }
        self.assertEqual(sessions[group]["label"], "一亩地")
        self.assertEqual(sessions[group]["scope"], "group")

    def test_ignores_broken_records_and_seen_rows(self):
        names = resolve_session_names(
            [
                None,
                ("only-sender",),
                (FakeSender("", "u1", "无名"), None),
                (FakeSender("x:y", "u1", "a"),),
            ],
            seen_rows=[
                None,
                "not-a-row",
                {"label": "缺 umo"},
                {"umo": "", "group_name": "x"},
            ],
        )
        self.assertEqual(names, {})
