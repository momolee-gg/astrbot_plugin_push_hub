import base64
import json
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from unittest import mock

from astrbot.api import web as web_api
from astrbot.api.star import Context
from astrbot_plugin_push_hub.hub import insights
from astrbot_plugin_push_hub.hub.models import (
    ParamSpec,
    Subscription,
    SubscriptionItem,
)
from astrbot_plugin_push_hub.hub.subscription import format_params, normalize_params
from astrbot_plugin_push_hub.main import PushHubPlugin
from astrbot_plugin_push_hub.providers.oil_price import sources

GROUP_UMO = "lark:GroupMessage:oc_1"
PRIVATE_UMO = "lark:FriendMessage:ou_1"


class WebPagesApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PUSH_HUB_TEST_DATA_ROOT"] = self.tmp.name
        self.config = {"hub": {"quiet_hours": "off"}, "providers": {}}
        self.context = Context()
        self.plugin = PushHubPlugin(self.context, self.config)
        web_api.request.reset()
        self._log_seq = 0
        self._official_patch = mock.patch.object(
            sources, "fetch_official_adjustments", return_value=[]
        )
        self._official_patch.start()

    async def asyncTearDown(self):
        self._official_patch.stop()
        await self.plugin.terminate()
        web_api.request.reset()
        os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
        self.tmp.cleanup()

    # ---------------- 测试辅助 ----------------

    @staticmethod
    def _json(resp):
        return json.loads(resp.body.decode("utf-8"))

    def _attach_sender(self):
        sent = []

        async def fake_send_message(umo, chain):
            sent.append((umo, chain))

        self.context.send_message = fake_send_message
        return sent

    def _add_subscription(
        self,
        umo,
        *,
        display_name=None,
        status="active",
        created_by="owner",
    ):
        sub = self.plugin.service.ensure_subscription(
            umo=umo, created_by=created_by, display_name=display_name
        )
        if status != "active":
            with self.plugin.db.transaction() as conn:
                conn.execute(
                    "UPDATE subscriptions SET status = ? WHERE id = ?",
                    (status, sub.id),
                )
            sub = self.plugin.service.get_subscription(sub.id)
        return sub

    def _add_item(
        self,
        sub,
        raw_params=None,
        *,
        provider_id="demo",
        frequency="daily",
        weekdays=None,
        time_hhmm="08:00",
        enabled=True,
        visibility="group",
        owner_sender_id=None,
    ):
        provider = self.plugin.registry.get(provider_id)
        params, params_key = normalize_params(provider, raw_params or {})
        item = SubscriptionItem(
            subscription_id=sub.id,
            provider_id=provider_id,
            params=params,
            params_key=params_key,
            frequency=frequency,
            weekdays=list(weekdays or []),
            time_hhmm=time_hhmm,
            enabled=enabled,
            visibility=visibility,
            owner_sender_id=owner_sender_id,
        )
        return self.plugin.service.create_item(sub, item)

    def _add_log(
        self,
        item_id,
        *,
        provider_id="demo",
        target_identity=GROUP_UMO,
        content_key=None,
        scheduled_date="2026-12-17",
        status="sent",
        attempts=1,
        next_retry_at=None,
        error=None,
        sent_at=None,
        content_text=None,
        content_image_path=None,
    ):
        self._log_seq += 1
        if content_key is None:
            content_key = f"key:{item_id}:{scheduled_date}:{self._log_seq}"
        cursor = self.plugin.db.execute(
            "INSERT INTO delivery_log "
            "(item_id, provider_id, target_identity, content_key, scheduled_date, "
            "status, attempts, next_retry_at, error, sent_at, "
            "content_text, content_image_path) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                sent_at,
                content_text,
                content_image_path,
            ),
        )
        return cursor.lastrowid

    # ---------------- 1. subscriptions/list ----------------

    async def test_subscriptions_list_empty(self):
        web_api.request.query = {}
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["subscriptions"], [])
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["total"], 0)
        self.assertEqual(
            payload["summary"],
            {
                "subscriptions": 0,
                "items": 0,
                "active_items": 0,
                "paused_items": 0,
                "cancelled_items": 0,
                "blocked": 0,
            },
        )
        self.assertEqual(
            payload["providers"],
            [
                {"id": "demo", "name": "测试订阅源"},
                {"id": "horoscope", "name": "星座运势"},
                {"id": "oil_price", "name": "油价"},
                {"id": "zodiac", "name": "生肖运势"},
            ],
        )

    async def test_subscriptions_list_fields_and_filters(self):
        sub_a = self._add_subscription(
            GROUP_UMO, display_name="研发群", created_by="u_admin"
        )
        item_a1 = self._add_item(
            sub_a,
            {"topics": ["公告"], "detail": False},
            frequency="daily",
            time_hhmm="08:30",
        )
        item_a2 = self._add_item(
            sub_a,
            {"topics": ["活动"], "detail": True},
            frequency="off",
            time_hhmm="09:00",
        )
        sub_b = self._add_subscription(PRIVATE_UMO, display_name=None)
        item_b1 = self._add_item(
            sub_b,
            {"topics": ["日报"], "detail": True},
            frequency="weekly",
            weekdays=[1, 3],
            time_hhmm="09:00",
            enabled=False,
            visibility="self_only",
            owner_sender_id="u_1",
        )
        self._add_log(
            item_a1.id,
            status="sent",
            scheduled_date="2026-12-16",
            sent_at="2026-12-16T08:30:00",
        )
        self._add_log(
            item_a1.id, status="failed", scheduled_date="2026-12-17", error="boom"
        )

        web_api.request.query = {}
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 2)
        self.assertEqual(
            payload["summary"],
            {
                "subscriptions": 2,
                "items": 3,
                "active_items": 1,
                "paused_items": 2,
                "cancelled_items": 0,
                "blocked": 0,
            },
        )
        subs = payload["subscriptions"]
        self.assertEqual([s["id"] for s in subs], [sub_a.id, sub_b.id])

        sa = subs[0]
        self.assertEqual(sa["umo"], GROUP_UMO)
        self.assertEqual(sa["identity"], GROUP_UMO)
        self.assertEqual(sa["scope"], "group")
        self.assertEqual(sa["scope_label"], "群聊")
        self.assertEqual(sa["display_name"], "研发群")
        self.assertEqual(sa["status"], "active")
        self.assertEqual(sa["status_label"], "生效中")
        self.assertFalse(sa["blocked"])
        self.assertEqual(sa["created_by"], "u_admin")
        self.assertEqual(sa["item_count"], 2)
        self.assertEqual(sa["active_item_count"], 1)

        provider = self.plugin.registry.get("demo")
        # 订阅项按 id 倒序：后创建的 item_a2 在前，item_a1 在后
        self.assertEqual([it["id"] for it in sa["items"]], [item_a2.id, item_a1.id])
        first = sa["items"][1]
        self.assertEqual(first["id"], item_a1.id)
        self.assertEqual(first["subscription_id"], sub_a.id)
        self.assertEqual(first["provider_id"], "demo")
        self.assertEqual(first["provider_name"], "测试订阅源")
        self.assertEqual(first["params"], item_a1.params)
        self.assertEqual(first["params_text"], format_params(provider, item_a1.params))
        self.assertIn("主题：公告", first["params_text"])
        self.assertIn("包含详情：否", first["params_text"])
        self.assertEqual(first["frequency"], "daily")
        self.assertEqual(first["weekdays"], [])
        self.assertEqual(first["time_hhmm"], "08:30")
        self.assertEqual(first["schedule_text"], "每天 08:30")
        self.assertTrue(first["enabled"])
        self.assertFalse(first["paused"])
        self.assertEqual(first["visibility"], "group")
        self.assertEqual(first["visibility_label"], "群级")
        self.assertIsNone(first["owner_sender_id"])
        self.assertEqual(
            first["last_delivery"],
            {
                "status": "failed",
                "scheduled_date": "2026-12-17",
                "sent_at": None,
            },
        )

        second = sa["items"][0]
        self.assertEqual(second["id"], item_a2.id)
        self.assertEqual(second["frequency"], "off")
        self.assertEqual(second["schedule_text"], "暂停")
        self.assertTrue(second["enabled"])
        self.assertTrue(second["paused"])
        self.assertIsNone(second["last_delivery"])

        sb = subs[1]
        self.assertEqual(sb["scope"], "private")
        self.assertEqual(sb["scope_label"], "私聊")
        self.assertEqual(sb["status_label"], "生效中")
        self.assertEqual(sb["item_count"], 1)
        self.assertEqual(sb["active_item_count"], 0)
        item_b = sb["items"][0]
        self.assertEqual(item_b["id"], item_b1.id)
        self.assertEqual(item_b["weekdays"], [1, 3])
        self.assertEqual(item_b["schedule_text"], "每周一、三 09:00")
        self.assertFalse(item_b["enabled"])
        self.assertTrue(item_b["paused"])
        self.assertEqual(item_b["visibility"], "self_only")
        self.assertEqual(item_b["visibility_label"], "仅自己可见")
        self.assertEqual(item_b["owner_sender_id"], "u_1")

        flat = payload["items"]
        self.assertEqual([it["id"] for it in flat], [item_a2.id, item_a1.id, item_b1.id])
        self.assertEqual(flat[0]["subscription_id"], sub_a.id)
        self.assertEqual(flat[0]["umo"], GROUP_UMO)
        self.assertEqual(flat[0]["display_name"], "研发群")
        self.assertEqual(flat[2]["umo"], PRIVATE_UMO)
        self.assertIsNone(flat[2]["display_name"])

        # status 过滤
        web_api.request.query = {"status": "active"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [sub_a.id])
        web_api.request.query = {"status": "paused"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [sub_b.id])
        web_api.request.query = {"status": "blocked"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["subscriptions"], [])

        # search 过滤
        for keyword, expected_ids in (
            ("研发群", [sub_a.id]),
            ("oc_1", [sub_a.id]),
            ("公告", [sub_a.id]),
            ("每周一", [sub_b.id]),
            ("不存在的内容", []),
        ):
            web_api.request.query = {"search": keyword}
            payload = self._json(await self.plugin._web_subscriptions_list())
            self.assertEqual(
                [s["id"] for s in payload["subscriptions"]],
                expected_ids,
                keyword,
            )

        # provider_id 过滤 + 未知 provider 回退
        ghost_item = self._add_item(sub_a, {}, provider_id="ghost")
        web_api.request.query = {"provider_id": "ghost"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["total"], 1)
        self.assertEqual(len(payload["items"]), 1)
        ghost_sub = payload["subscriptions"][0]
        self.assertEqual(ghost_sub["id"], sub_a.id)
        self.assertEqual(ghost_sub["item_count"], 1)
        self.assertEqual(ghost_sub["active_item_count"], 1)
        ghost_payload = ghost_sub["items"][0]
        self.assertEqual(ghost_payload["id"], ghost_item.id)
        self.assertEqual(ghost_payload["provider_name"], "ghost")
        self.assertEqual(ghost_payload["params_text"], "")
        # summary 始终基于未过滤全量
        self.assertEqual(
            payload["summary"],
            {
                "subscriptions": 2,
                "items": 4,
                "active_items": 2,
                "paused_items": 2,
                "cancelled_items": 0,
                "blocked": 0,
            },
        )
        web_api.request.query = {"provider_id": "missing"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["subscriptions"], [])
        self.assertEqual(payload["items"], [])

        # 黑名单
        self.plugin.prefs.blocked_targets = [GROUP_UMO]
        web_api.request.query = {"status": "blocked"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [sub_a.id])
        blocked_sub = payload["subscriptions"][0]
        self.assertTrue(blocked_sub["blocked"])
        self.assertEqual(blocked_sub["status_label"], "黑名单")
        self.assertEqual(blocked_sub["active_item_count"], 0)
        self.assertEqual(
            payload["summary"],
            {
                "subscriptions": 2,
                "items": 4,
                "active_items": 0,
                "paused_items": 4,
                "cancelled_items": 0,
                "blocked": 1,
            },
        )
        web_api.request.query = {"status": "active"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["subscriptions"], [])
        web_api.request.query = {"status": "paused"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [sub_b.id])

        # 非法 status → 400
        web_api.request.query = {"status": "weird"}
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("无效的状态筛选", self._json(resp)["error"])

    async def test_subscriptions_list_session_names_and_search(self):
        sub_group = self._add_subscription(GROUP_UMO, display_name=None)
        self._add_item(sub_group, {"topics": ["公告"], "detail": False})
        sub_private = self._add_subscription(PRIVATE_UMO, display_name=None)
        self._add_item(sub_private, {"topics": ["日报"], "detail": False})

        class Sender:
            def __init__(self, umo, sender_id, sender_name=""):
                self.umo = umo
                self.sender_id = sender_id
                self.sender_name = sender_name

        class Alias:
            def __init__(self, user_alias="", auto_name=""):
                self.user_alias = user_alias
                self.auto_name = auto_name

        class FakeDB:
            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                return [
                    (Sender(GROUP_UMO, "u1", "张三"), None),
                    (Sender(GROUP_UMO, "u2", "李四"), None),
                    (Sender(PRIVATE_UMO, "u3", "私聊用户"), Alias("小助手")),
                ]

        self.context.db = FakeDB()
        web_api.request.query = {}
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        by_umo = {sub["umo"]: sub for sub in payload["subscriptions"]}

        group = by_umo[GROUP_UMO]
        self.assertIsNone(group["display_name"])
        self.assertEqual(group["session_name"], "")
        self.assertEqual(group["session_name_source"], "")
        self.assertEqual(group["session_members"], ["张三", "李四"])
        self.assertEqual(group["session_member_count"], 2)

        private = by_umo[PRIVATE_UMO]
        self.assertEqual(private["session_name"], "小助手")
        self.assertEqual(private["session_name_source"], "alias")
        self.assertEqual(private["session_members"], ["私聊用户"])

        # seen_sessions.group_name 优先于别名
        with self.plugin.db.transaction() as conn:
            conn.execute(
                "INSERT INTO seen_sessions (umo, label, kind, group_name) "
                "VALUES (?, ?, ?, ?)",
                (GROUP_UMO, "张三", "group", "研发群"),
            )
        payload = self._json(await self.plugin._web_subscriptions_list())
        group = {s["umo"]: s for s in payload["subscriptions"]}[GROUP_UMO]
        self.assertEqual(group["session_name"], "研发群")
        self.assertEqual(group["session_name_source"], "group")

        # 按会话名称 / 成员昵称搜索命中
        web_api.request.query = {"search": "研发群"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["umo"] for s in payload["subscriptions"]], [GROUP_UMO])
        self.assertEqual(payload["items"][0]["session_name"], "研发群")
        web_api.request.query = {"search": "李四"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["umo"] for s in payload["subscriptions"]], [GROUP_UMO])

    async def test_overview_subscriptions_session_names_default_and_override(self):
        sub_group = self._add_subscription(GROUP_UMO, display_name="自定义群")
        self._add_item(sub_group, {"topics": ["公告"], "detail": False})
        sub_private = self._add_subscription(PRIVATE_UMO, display_name=None)
        self._add_item(sub_private, {"topics": ["日报"], "detail": False})

        # 默认不传 session_names：既有字段语义不变，新增字段按 display_name 退化
        default = insights.overview_subscriptions(
            self.plugin.db, self.plugin.registry, self.plugin.prefs
        )
        by_umo = {s["umo"]: s for s in default["subscriptions"]}
        self.assertEqual(by_umo[GROUP_UMO]["display_name"], "自定义群")
        self.assertEqual(by_umo[GROUP_UMO]["session_name"], "自定义群")
        self.assertEqual(by_umo[GROUP_UMO]["session_name_source"], "display")
        self.assertEqual(by_umo[GROUP_UMO]["session_members"], [])
        self.assertEqual(by_umo[GROUP_UMO]["session_member_count"], 0)
        self.assertIsNone(by_umo[PRIVATE_UMO]["display_name"])
        self.assertEqual(by_umo[PRIVATE_UMO]["session_name"], "")
        self.assertEqual(by_umo[PRIVATE_UMO]["session_name_source"], "")
        self.assertTrue(all("session_name" in it for it in default["items"]))

        names = {
            GROUP_UMO: {
                "name": "被别名覆盖的群",
                "source": "alias",
                "members": ["张三", "李四"],
                "member_count": 5,
                "scope": "group",
            },
            PRIVATE_UMO: {
                "name": "私聊昵称",
                "source": "sender",
                "members": ["私聊昵称"],
                "member_count": 1,
                "scope": "private",
            },
        }
        # display_name 优先于采集名称，且 display_name 原样输出
        merged = insights.overview_subscriptions(
            self.plugin.db,
            self.plugin.registry,
            self.plugin.prefs,
            session_names=names,
        )
        group = {s["umo"]: s for s in merged["subscriptions"]}[GROUP_UMO]
        self.assertEqual(group["display_name"], "自定义群")
        self.assertEqual(group["session_name"], "自定义群")
        self.assertEqual(group["session_name_source"], "display")
        self.assertEqual(group["session_members"], ["张三", "李四"])
        self.assertEqual(group["session_member_count"], 5)

        # 按采集名称 / 成员昵称搜索命中
        hit_name = insights.overview_subscriptions(
            self.plugin.db,
            self.plugin.registry,
            self.plugin.prefs,
            session_names=names,
            search="私聊昵称",
        )
        self.assertEqual([s["umo"] for s in hit_name["subscriptions"]], [PRIVATE_UMO])
        private = hit_name["subscriptions"][0]
        self.assertIsNone(private["display_name"])
        self.assertEqual(private["session_name"], "私聊昵称")
        self.assertEqual(private["session_name_source"], "sender")
        self.assertEqual(private["session_members"], ["私聊昵称"])
        self.assertEqual(private["session_member_count"], 1)
        self.assertEqual(hit_name["items"][0]["session_name"], "私聊昵称")

        hit_member = insights.overview_subscriptions(
            self.plugin.db,
            self.plugin.registry,
            self.plugin.prefs,
            session_names=names,
            search="李四",
        )
        self.assertEqual([s["umo"] for s in hit_member["subscriptions"]], [GROUP_UMO])

    async def test_subscriptions_list_survives_astrbot_db_failure(self):
        sub = self._add_subscription(GROUP_UMO, display_name=None)
        self._add_item(sub, {"topics": ["公告"], "detail": False})

        class BrokenDB:
            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                raise RuntimeError("db down")

        self.context.db = BrokenDB()
        web_api.request.query = {}
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        sub_payload = payload["subscriptions"][0]
        self.assertEqual(sub_payload["session_name"], "")
        self.assertEqual(sub_payload["session_name_source"], "")
        self.assertEqual(sub_payload["session_members"], [])
        self.assertEqual(sub_payload["session_member_count"], 0)

        # get_db 本身抛异常同样退化为空名称
        def broken_get_db():
            raise RuntimeError("no db")

        self.context.get_db = broken_get_db
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["subscriptions"][0]["session_name"], "")

    async def test_subscriptions_list_session_names_timeout_and_legacy_column(self):
        import asyncio

        from astrbot_plugin_push_hub.webapi import subscriptions as web_subscriptions

        sub = self._add_subscription(GROUP_UMO, display_name=None)
        self._add_item(sub, {"topics": ["公告"], "detail": False})

        # AstrBot 数据库响应超时：按无名称退化，接口仍 200
        class SlowDB:
            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                await asyncio.sleep(1.0)
                return []

        self.context.db = SlowDB()
        web_api.request.query = {}
        with mock.patch.object(web_subscriptions, "_SESSION_NAMES_TIMEOUT", 0.05):
            resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["subscriptions"][0]["session_name"], "")

        # 旧库无 group_name 列：回退旧列查询，接口仍 200，成员昵称仍可用
        class EmptyDB:
            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                return []

        self.context.db = EmptyDB()
        with self.plugin.db.transaction() as conn:
            conn.execute(
                "INSERT INTO seen_sessions (umo, label, kind) VALUES (?, ?, ?)",
                (GROUP_UMO, "张三", "group"),
            )
        real_query = self.plugin.db.query

        def legacy_query(sql, args=()):
            if "group_name" in sql:
                raise RuntimeError("no such column: group_name")
            return real_query(sql, args)

        with mock.patch.object(self.plugin.db, "query", side_effect=legacy_query):
            resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        sub_payload = self._json(resp)["subscriptions"][0]
        self.assertEqual(sub_payload["session_name"], "")
        self.assertEqual(sub_payload["session_members"], ["张三"])

    async def test_private_name_from_lark_client(self):
        import astrbot_plugin_push_hub.hub.lark_user as lark_user

        sub = self._add_subscription(PRIVATE_UMO, display_name=None)
        self._add_item(sub, {"topics": ["日报"], "detail": False})

        class Sender:
            def __init__(self, umo, sender_id, sender_name=""):
                self.umo = umo
                self.sender_id = sender_id
                self.sender_name = sender_name

        class FakeDB:
            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                return [(Sender(PRIVATE_UMO, "u1", "ou_1"), None)]

        self.context.db = FakeDB()
        web_api.request.query = {}
        lark_user._CACHE.clear()

        # 发送者名只是 ID 片段 → 过滤后走飞书补查
        with (
            mock.patch.object(lark_user, "_iter_lark_clients", return_value=[object()]),
            mock.patch.object(lark_user, "_fetch_user_name", return_value="蘑菇屯"),
        ):
            payload = self._json(await self.plugin._web_subscriptions_list())
        sub_payload = payload["subscriptions"][0]
        self.assertEqual(sub_payload["session_name"], "蘑菇屯")
        self.assertEqual(sub_payload["session_name_source"], "feishu")
        self.assertEqual(sub_payload["session_members"], [])

        # 查询失败 / 无权限：名称保持为空，前端回退 UMO，接口仍 200
        lark_user._CACHE.clear()
        with (
            mock.patch.object(lark_user, "_iter_lark_clients", return_value=[object()]),
            mock.patch.object(
                lark_user, "_fetch_user_name", side_effect=RuntimeError("no permission")
            ),
        ):
            resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["subscriptions"][0]["session_name"], "")

        # 无飞书客户端时不做查询
        lark_user._CACHE.clear()
        with mock.patch.object(lark_user, "_iter_lark_clients", return_value=[]):
            payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["subscriptions"][0]["session_name"], "")
        lark_user._CACHE.clear()

    async def test_group_aliases_from_umo_alias_table_and_feishu_nickname(self):
        import astrbot_plugin_push_hub.hub.lark_user as lark_user

        sub_group = self._add_subscription(GROUP_UMO, display_name=None)
        self._add_item(sub_group, {"topics": ["公告"], "detail": False})
        sub_private = self._add_subscription(PRIVATE_UMO, display_name=None)
        self._add_item(sub_private, {"topics": ["日报"], "detail": False})

        class Sender:
            def __init__(self, umo, sender_id, sender_name=""):
                self.umo = umo
                self.sender_id = sender_id
                self.sender_name = sender_name

        class AliasRow:
            def __init__(self, umo, auto_name="", user_alias=""):
                self.umo = umo
                self.auto_name = auto_name
                self.user_alias = user_alias

        class FakeDB:
            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                # 模拟 AstrBot 按 sender_id 去重：同一发送者只返回最近私聊会话
                return [
                    (
                        Sender(PRIVATE_UMO, "u1", "Albert"),
                        AliasRow(PRIVATE_UMO, auto_name="Albert"),
                    )
                ]

            async def get_umo_aliases(self, umos=None):
                return [
                    AliasRow(PRIVATE_UMO, auto_name="Albert"),
                    AliasRow(GROUP_UMO, auto_name="一亩地"),
                ]

        self.context.db = FakeDB()
        web_api.request.query = {"search": "一亩地"}
        lark_user._CACHE.clear()
        with (
            mock.patch.object(lark_user, "_iter_lark_clients", return_value=[object()]),
            mock.patch.object(lark_user, "_fetch_user_name", return_value="momolee"),
        ):
            payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["umo"] for s in payload["subscriptions"]], [GROUP_UMO])
        group = payload["subscriptions"][0]
        self.assertEqual(group["session_name"], "一亩地")
        self.assertEqual(group["session_name_source"], "alias")

        web_api.request.query = {}
        payload = self._json(await self.plugin._web_subscriptions_list())
        by_umo = {s["umo"]: s for s in payload["subscriptions"]}
        self.assertEqual(by_umo[PRIVATE_UMO]["session_name"], "momolee")
        self.assertEqual(by_umo[PRIVATE_UMO]["session_name_source"], "feishu")
        lark_user._CACHE.clear()

    async def test_touch_seen_session_records_group_name(self):
        class FakeGroup:
            name = "研发群文字"

        class FakeMessageObj:
            group = FakeGroup()

        class FakeEvent:
            unified_msg_origin = GROUP_UMO
            message_obj = FakeMessageObj()

            def get_sender_name(self):
                return "张三"

        self.plugin._touch_seen_session(FakeEvent())
        rows = self.plugin.db.query(
            "SELECT label, kind, group_name FROM seen_sessions WHERE umo = ?",
            (GROUP_UMO,),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["label"], "张三")
        self.assertEqual(rows[0]["kind"], "group")
        self.assertEqual(rows[0]["group_name"], "研发群文字")

        # 取不到群名时保留已有 group_name，不覆盖为空
        class FakeEventNoGroup:
            unified_msg_origin = GROUP_UMO
            message_obj = None

            def get_sender_name(self):
                return "李四"

        self.plugin._touch_seen_session(FakeEventNoGroup())
        rows = self.plugin.db.query(
            "SELECT label, group_name FROM seen_sessions WHERE umo = ?",
            (GROUP_UMO,),
        )
        self.assertEqual(rows[0]["label"], "李四")
        self.assertEqual(rows[0]["group_name"], "研发群文字")

    async def test_subscriptions_list_cancelled_and_empty_subjects(self):
        sub_mixed = self._add_subscription(GROUP_UMO, display_name="混合群")
        active_item = self._add_item(sub_mixed, {"topics": ["公告"], "detail": False})
        cancelled_item = self._add_item(sub_mixed, {"topics": ["日报"], "detail": True})
        sub_only_cancelled = self._add_subscription(PRIVATE_UMO)
        only_cancelled = self._add_item(
            sub_only_cancelled, {"topics": ["活动"], "detail": True}
        )
        sub_empty = self._add_subscription("lark:FriendMessage:ou_empty")
        self.assertEqual(
            self.plugin.service.delete_items([cancelled_item.id, only_cancelled.id]), 2
        )

        web_api.request.query = {}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(
            [s["id"] for s in payload["subscriptions"]],
            [sub_mixed.id, sub_only_cancelled.id, sub_empty.id],
        )
        self.assertEqual(
            payload["summary"],
            {
                "subscriptions": 3,
                "items": 3,
                "active_items": 1,
                "paused_items": 0,
                "cancelled_items": 2,
                "blocked": 0,
            },
        )

        mixed = payload["subscriptions"][0]
        self.assertEqual(mixed["item_count"], 2)
        self.assertEqual(mixed["active_item_count"], 1)
        self.assertEqual(mixed["cancelled_item_count"], 1)
        # 倒序：后创建并退订的 cancelled_item 在前，active_item 在后
        cancelled_payload, active_payload = mixed["items"]
        self.assertEqual(active_payload["id"], active_item.id)
        self.assertFalse(active_payload["cancelled"])
        self.assertIsNone(active_payload["cancelled_at"])
        self.assertFalse(active_payload["paused"])
        self.assertEqual(active_payload["status_label"], "有效")
        self.assertEqual(cancelled_payload["id"], cancelled_item.id)
        self.assertTrue(cancelled_payload["cancelled"])
        self.assertIsNotNone(cancelled_payload["cancelled_at"])
        self.assertFalse(cancelled_payload["paused"])
        self.assertEqual(cancelled_payload["status_label"], "退订")

        only_cancelled_sub = payload["subscriptions"][1]
        self.assertEqual(only_cancelled_sub["item_count"], 1)
        self.assertEqual(only_cancelled_sub["active_item_count"], 0)
        self.assertEqual(only_cancelled_sub["cancelled_item_count"], 1)
        self.assertTrue(only_cancelled_sub["items"][0]["cancelled"])

        empty_sub = payload["subscriptions"][2]
        self.assertEqual(empty_sub["items"], [])
        self.assertEqual(empty_sub["item_count"], 0)
        self.assertEqual(empty_sub["active_item_count"], 0)
        self.assertEqual(empty_sub["cancelled_item_count"], 0)

        # 仅有退订项 / 无任何项的主体只在 all（或无其他筛选）出现
        web_api.request.query = {"status": "active"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [sub_mixed.id])
        web_api.request.query = {"status": "paused"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["subscriptions"], [])
        web_api.request.query = {"status": "blocked"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["subscriptions"], [])

    async def test_subscriptions_items_reverse_order(self):
        # 同一主体：先建旧项并退订，再建新项 → items 新项（有效）在前、旧退订项在后
        sub = self._add_subscription(GROUP_UMO, display_name="倒序群")
        old_item = self._add_item(sub, {"topics": ["公告"], "detail": False})
        self.assertEqual(self.plugin.service.delete_items([old_item.id]), 1)
        new_item = self._add_item(sub, {"topics": ["活动"], "detail": True})

        web_api.request.query = {}
        payload = self._json(await self.plugin._web_subscriptions_list())
        sub_payload = payload["subscriptions"][0]
        self.assertEqual(
            [it["id"] for it in sub_payload["items"]], [new_item.id, old_item.id]
        )
        self.assertEqual(sub_payload["items"][0]["status_label"], "有效")
        self.assertFalse(sub_payload["items"][0]["cancelled"])
        self.assertEqual(sub_payload["items"][1]["status_label"], "退订")
        self.assertTrue(sub_payload["items"][1]["cancelled"])
        # 平铺 items 与主体内顺序一致
        self.assertEqual([it["id"] for it in payload["items"]], [new_item.id, old_item.id])

    async def test_subscriptions_subject_pagination(self):
        subs = []
        for idx in range(5):
            sub = self._add_subscription(
                f"lark:GroupMessage:oc_page{idx}", display_name=f"分页群{idx}"
            )
            self._add_item(sub, {"topics": ["公告"], "detail": False})
            subs.append(sub)
        # 第一个主体多加一项，验证顶层平铺 items 仅含当前页主体
        self._add_item(subs[0], {"topics": ["活动"], "detail": True})

        # 默认分页：page=1, page_size=10, pages=1
        web_api.request.query = {}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["page_size"], 10)
        self.assertEqual(payload["pages"], 1)
        self.assertEqual(payload["total"], 5)
        self.assertEqual(len(payload["subscriptions"]), 5)

        # page_size=2 → pages=3, total=5；主体按 id 升序，顺序稳定
        expected = [
            ([subs[0].id, subs[1].id], 3),
            ([subs[2].id, subs[3].id], 2),
            ([subs[4].id], 1),
        ]
        for page_no, (expected_ids, flat_count) in enumerate(expected, start=1):
            web_api.request.query = {"page": str(page_no), "page_size": "2"}
            payload = self._json(await self.plugin._web_subscriptions_list())
            self.assertEqual(payload["page"], page_no)
            self.assertEqual(payload["page_size"], 2)
            self.assertEqual(payload["pages"], 3)
            self.assertEqual(payload["total"], 5)
            self.assertEqual([s["id"] for s in payload["subscriptions"]], expected_ids)
            self.assertEqual(len(payload["items"]), flat_count)
            self.assertEqual(
                {it["subscription_id"] for it in payload["items"]}, set(expected_ids)
            )
            # summary 基于未过滤全量
            self.assertEqual(payload["summary"]["subscriptions"], 5)
            self.assertEqual(payload["summary"]["items"], 6)

        # 越界页：page 保持请求值，subscriptions/items 为空，pages/total 正常
        web_api.request.query = {"page": "99", "page_size": "2"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["subscriptions"], [])
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["page"], 99)
        self.assertEqual(payload["page_size"], 2)
        self.assertEqual(payload["pages"], 3)
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["summary"]["subscriptions"], 5)

    async def test_subscriptions_pagination_with_filters(self):
        matching = []
        for idx in range(3):
            sub = self._add_subscription(
                f"lark:GroupMessage:oc_f{idx}", display_name=f"匹配群{idx}"
            )
            self._add_item(sub, {"topics": ["公告"], "detail": False})
            matching.append(sub)
        other = self._add_subscription(
            "lark:GroupMessage:oc_f_other", display_name="其他群"
        )
        self._add_item(other, {"topics": ["公告"], "detail": False})
        other_ghost = self._add_subscription(
            "lark:GroupMessage:oc_f_ghost", display_name="匹配群幽灵"
        )
        self._add_item(other_ghost, {}, provider_id="ghost")
        paused = self._add_subscription(
            "lark:GroupMessage:oc_f_paused", display_name="匹配群暂停", status="paused"
        )
        self._add_item(paused, {}, provider_id="ghost")

        # search 过滤：5 个匹配主体（其他群不匹配），分页作用在过滤结果上，summary 仍全局
        web_api.request.query = {"search": "匹配", "page_size": "2"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["pages"], 3)
        self.assertEqual(payload["page"], 1)
        self.assertEqual(
            [s["id"] for s in payload["subscriptions"]],
            [matching[0].id, matching[1].id],
        )
        self.assertEqual(len(payload["items"]), 2)
        self.assertEqual(payload["summary"]["subscriptions"], 6)
        self.assertEqual(payload["summary"]["items"], 6)

        web_api.request.query = {"search": "匹配", "page_size": "2", "page": "2"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["pages"], 3)
        self.assertEqual(payload["page"], 2)
        self.assertEqual(
            [s["id"] for s in payload["subscriptions"]],
            [matching[2].id, other_ghost.id],
        )
        self.assertEqual(
            [it["subscription_id"] for it in payload["items"]],
            [matching[2].id, other_ghost.id],
        )
        self.assertEqual(payload["summary"]["subscriptions"], 6)

        web_api.request.query = {"search": "匹配", "page_size": "2", "page": "3"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["pages"], 3)
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [paused.id])
        self.assertEqual([it["subscription_id"] for it in payload["items"]], [paused.id])

        # status 过滤 + 分页
        web_api.request.query = {"status": "paused", "page_size": "1"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["pages"], 1)
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [paused.id])
        self.assertEqual(payload["summary"]["subscriptions"], 6)

        # provider 过滤 + 分页
        web_api.request.query = {"provider_id": "ghost", "page_size": "1", "page": "2"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["pages"], 2)
        self.assertEqual(payload["page"], 2)
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [paused.id])
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["subscription_id"], paused.id)
        self.assertEqual(payload["summary"]["subscriptions"], 6)

        # 组合过滤：search + provider + status
        web_api.request.query = {
            "search": "匹配",
            "provider_id": "ghost",
            "status": "active",
        }
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["total"], 1)
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [other_ghost.id])
        self.assertEqual(payload["summary"]["subscriptions"], 6)

    async def test_subscriptions_list_pagination_query_params(self):
        subs = []
        for idx in range(3):
            sub = self._add_subscription(f"lark:GroupMessage:oc_q{idx}")
            self._add_item(sub, {"topics": ["公告"], "detail": False})
            subs.append(sub)

        # query 传 page/page_size 生效
        web_api.request.query = {"page": "2", "page_size": "2"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["page"], 2)
        self.assertEqual(payload["page_size"], 2)
        self.assertEqual(payload["pages"], 2)
        self.assertEqual(payload["total"], 3)
        self.assertEqual([s["id"] for s in payload["subscriptions"]], [subs[2].id])

        # 非数字回退默认 1 / 10
        for query in (
            {"page": "abc", "page_size": "xyz"},
            {"page": "", "page_size": ""},
        ):
            web_api.request.query = query
            payload = self._json(await self.plugin._web_subscriptions_list())
            self.assertEqual(payload["page"], 1, query)
            self.assertEqual(payload["page_size"], 10, query)
            self.assertEqual(payload["pages"], 1, query)
            self.assertEqual(payload["total"], 3, query)
            self.assertEqual(len(payload["subscriptions"]), 3, query)

        # page_size=0 / page=0 回退默认
        web_api.request.query = {"page": "0", "page_size": "0"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["page_size"], 10)
        self.assertEqual(payload["pages"], 1)

        # page_size 上限 100
        web_api.request.query = {"page_size": "500"}
        payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(payload["page_size"], 100)

    # ---------------- 2. subscriptions/manage ----------------

    async def test_manage_item_pause_resume_and_audit(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO, display_name="测试群")
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})

        web_api.request._json_payload = {"action": "pause_item", "item_id": item.id}
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {"ok": True, "action": "pause_item", "item_id": item.id, "enabled": False},
        )
        row = self.plugin.db.query(
            "SELECT enabled FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(row["enabled"], 0)
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "subscription_pause")
        self.assertEqual(audit_row["target"], f"item:{item.id}")
        self.assertEqual(audit_row["actor_id"], "admin")
        self.assertEqual(audit_row["actor_umo"], GROUP_UMO)
        self.assertEqual(
            json.loads(audit_row["detail_json"]),
            {"item_id": item.id, "provider_id": "demo", "enabled": False},
        )

        web_api.request._json_payload = {"action": "resume_item", "item_id": item.id}
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self._json(resp)["enabled"])
        row = self.plugin.db.query(
            "SELECT enabled FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(row["enabled"], 1)
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "subscription_resume")
        self.assertEqual(audit_row["actor_id"], "admin")
        self.assertEqual(json.loads(audit_row["detail_json"])["enabled"], True)

    async def test_manage_subscription_pause_resume(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO, display_name="测试群")
        self._add_item(sub, {"topics": ["公告"], "detail": False})
        self._add_item(sub, {"topics": ["活动"], "detail": True})

        web_api.request._json_payload = {
            "action": "pause_subscription",
            "subscription_id": sub.id,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "pause_subscription",
                "subscription_id": sub.id,
                "status": "paused",
            },
        )
        db_sub = self.plugin.service.get_subscription(sub.id)
        self.assertEqual(db_sub.status, "paused")
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "subscription_pause")
        self.assertEqual(audit_row["target"], f"sub:{sub.id}")
        self.assertEqual(audit_row["actor_id"], "admin")
        self.assertEqual(
            json.loads(audit_row["detail_json"]),
            {"subscription_id": sub.id, "status": "paused", "item_count": 2},
        )

        web_api.request._json_payload = {
            "action": "resume_subscription",
            "subscription_id": sub.id,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["status"], "active")
        db_sub = self.plugin.service.get_subscription(sub.id)
        self.assertEqual(db_sub.status, "active")
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "subscription_resume")
        self.assertEqual(audit_row["target"], f"sub:{sub.id}")

    async def test_manage_rename_subscription_and_list_session_name(self):
        web_api.request.username = "operator"
        sub = self._add_subscription(PRIVATE_UMO, display_name=None)
        self._add_item(sub, {"topics": ["日报"], "detail": False})

        web_api.request.query = {}
        before = self._json(await self.plugin._web_subscriptions_list())
        sub_before = before["subscriptions"][0]
        self.assertIsNone(sub_before["display_name"])
        self.assertEqual(sub_before["session_name"], "")
        self.assertEqual(sub_before["session_name_source"], "")

        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))
        web_api.request._json_payload = {
            "action": "rename_subscription",
            "subscription_id": sub.id,
            "display_name": "  蘑菇屯小助手  ",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "rename_subscription",
                "subscription_id": sub.id,
                "display_name": "蘑菇屯小助手",
            },
        )
        self.assertEqual(
            self.plugin.service.get_subscription(sub.id).display_name, "蘑菇屯小助手"
        )
        audit_rows = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")
        self.assertEqual(len(audit_rows), audit_before + 1)
        audit_row = audit_rows[0]
        self.assertEqual(audit_row["action"], "subscription_rename")
        self.assertEqual(audit_row["target"], f"sub:{sub.id}")
        self.assertEqual(audit_row["actor_id"], "operator")
        self.assertEqual(audit_row["actor_umo"], PRIVATE_UMO)
        self.assertEqual(
            json.loads(audit_row["detail_json"]),
            {
                "subscription_id": sub.id,
                "before": {"display_name": None},
                "after": {"display_name": "蘑菇屯小助手"},
            },
        )

        # 备注写入 display_name 后，列表的 display_name / session_name / source 随之变化
        after = self._json(await self.plugin._web_subscriptions_list())
        sub_after = after["subscriptions"][0]
        self.assertEqual(sub_after["display_name"], "蘑菇屯小助手")
        self.assertEqual(sub_after["session_name"], "蘑菇屯小助手")
        self.assertEqual(sub_after["session_name_source"], "display")
        self.assertEqual(after["items"][0]["display_name"], "蘑菇屯小助手")
        self.assertEqual(after["items"][0]["session_name"], "蘑菇屯小助手")

        # 清除备注（空白串 → 写 NULL），会话名回退为自动解析结果（此处为空）
        web_api.request._json_payload = {
            "action": "rename_subscription",
            "subscription_id": sub.id,
            "display_name": "   ",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "rename_subscription",
                "subscription_id": sub.id,
                "display_name": None,
            },
        )
        self.assertIsNone(self.plugin.service.get_subscription(sub.id).display_name)
        cleared = self._json(await self.plugin._web_subscriptions_list())
        sub_cleared = cleared["subscriptions"][0]
        self.assertIsNone(sub_cleared["display_name"])
        self.assertEqual(sub_cleared["session_name"], "")
        self.assertEqual(sub_cleared["session_name_source"], "")
        clear_audit = self.plugin.db.query(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT 1"
        )[0]
        self.assertEqual(clear_audit["action"], "subscription_rename")
        self.assertEqual(
            json.loads(clear_audit["detail_json"])["after"], {"display_name": None}
        )

    async def test_manage_rename_subscription_errors_and_boundaries(self):
        web_api.request.username = "operator"
        sub = self._add_subscription(GROUP_UMO, display_name="原备注")
        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))

        for payload, expected in (
            ({"action": "rename_subscription"}, "无效的 subscription_id"),
            (
                {"action": "rename_subscription", "subscription_id": "1"},
                "无效的 subscription_id",
            ),
            (
                {"action": "rename_subscription", "subscription_id": True},
                "无效的 subscription_id",
            ),
            (
                {
                    "action": "rename_subscription",
                    "subscription_id": sub.id,
                    "display_name": 123,
                },
                "备注必须为文本",
            ),
            (
                {
                    "action": "rename_subscription",
                    "subscription_id": sub.id,
                    "display_name": ["x"],
                },
                "备注必须为文本",
            ),
            (
                {
                    "action": "rename_subscription",
                    "subscription_id": sub.id,
                    "display_name": "备" * 41,
                },
                "备注长度不能超过 40 个字",
            ),
            (
                {
                    "action": "rename_subscription",
                    "subscription_id": sub.id,
                    "display_name": "  " + "备" * 41 + "  ",
                },
                "备注长度不能超过 40 个字",
            ),
        ):
            web_api.request._json_payload = payload
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, payload)
            self.assertEqual(self._json(resp)["error"], expected)

        # 主体不存在 → 404
        web_api.request._json_payload = {
            "action": "rename_subscription",
            "subscription_id": 999999,
            "display_name": "新备注",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._json(resp)["error"], "订阅主体不存在: 999999")
        # 校验失败 / 主体不存在不写库、不写审计
        self.assertEqual(
            self.plugin.service.get_subscription(sub.id).display_name, "原备注"
        )
        self.assertEqual(len(self.plugin.db.query("SELECT * FROM audit_log")), audit_before)

        # 边界：40 个字允许
        web_api.request._json_payload = {
            "action": "rename_subscription",
            "subscription_id": sub.id,
            "display_name": "备" * 40,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["display_name"], "备" * 40)

        # 控制字符被剔除，再裁剪首尾空白
        web_api.request._json_payload = {
            "action": "rename_subscription",
            "subscription_id": sub.id,
            "display_name": "  研\n发\x00群  ",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["display_name"], "研发群")

        # 缺省 display_name 视为空串（清除备注）
        web_api.request._json_payload = {
            "action": "rename_subscription",
            "subscription_id": sub.id,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self._json(resp)["display_name"])
        self.assertIsNone(self.plugin.service.get_subscription(sub.id).display_name)

    async def test_manage_batch_pause_resume_and_time(self):
        web_api.request.username = "operator"
        sub = self._add_subscription(GROUP_UMO)
        item1 = self._add_item(sub, {"topics": ["公告"], "detail": False})
        item2 = self._add_item(sub, {"topics": ["活动"], "detail": True})
        item3 = self._add_item(sub, {"topics": ["日报"], "detail": True})

        web_api.request._json_payload = {
            "action": "batch_pause",
            "item_ids": [item1.id, item2.id, 424242],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "batch_pause",
                "updated": 2,
                "missing": [424242],
            },
        )
        rows = self.plugin.db.query(
            "SELECT id, enabled FROM subscription_items ORDER BY id"
        )
        enabled_map = {row["id"]: row["enabled"] for row in rows}
        self.assertEqual(enabled_map[item1.id], 0)
        self.assertEqual(enabled_map[item2.id], 0)
        self.assertEqual(enabled_map[item3.id], 1)
        audits = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT 2")
        self.assertEqual(
            {row["target"] for row in audits},
            {f"item:{item1.id}", f"item:{item2.id}"},
        )
        for row in audits:
            self.assertEqual(row["action"], "subscription_pause")
            self.assertEqual(row["actor_id"], "operator")
            self.assertEqual(row["actor_umo"], GROUP_UMO)

        web_api.request._json_payload = {
            "action": "batch_resume",
            "item_ids": [item1.id, item2.id],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "batch_resume",
                "updated": 2,
                "missing": [],
            },
        )
        rows = self.plugin.db.query(
            "SELECT enabled FROM subscription_items WHERE id IN (?, ?)",
            (item1.id, item2.id),
        )
        self.assertTrue(all(row["enabled"] == 1 for row in rows))

        # batch_set_time 合法（含规范化）
        web_api.request._json_payload = {
            "action": "batch_set_time",
            "item_ids": [item1.id, item2.id],
            "time_hhmm": "09:30",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "batch_set_time",
                "time_hhmm": "09:30",
                "updated": 2,
                "missing": [],
            },
        )
        rows = self.plugin.db.query(
            "SELECT time_hhmm FROM subscription_items WHERE id IN (?, ?)",
            (item1.id, item2.id),
        )
        self.assertTrue(all(row["time_hhmm"] == "09:30" for row in rows))
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "subscription_update")
        self.assertEqual(audit_row["actor_id"], "operator")
        self.assertEqual(audit_row["actor_umo"], GROUP_UMO)
        detail = json.loads(audit_row["detail_json"])
        self.assertEqual(detail["before"], {"time_hhmm": "08:00"})
        self.assertEqual(detail["after"], {"time_hhmm": "09:30"})
        self.assertEqual(detail["fields"], ["time_hhmm"])

        web_api.request._json_payload = {
            "action": "batch_set_time",
            "item_ids": [item1.id],
            "time_hhmm": "9:05",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["time_hhmm"], "09:05")
        row = self.plugin.db.query(
            "SELECT time_hhmm FROM subscription_items WHERE id = ?", (item1.id,)
        )[0]
        self.assertEqual(row["time_hhmm"], "09:05")

        # batch_set_time 非法
        audit_count = len(self.plugin.db.query("SELECT id FROM audit_log"))
        for bad_time in ("25:00", "8:5", "", "abc"):
            web_api.request._json_payload = {
                "action": "batch_set_time",
                "item_ids": [item1.id],
                "time_hhmm": bad_time,
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, bad_time)
            self.assertIn("时间格式应为 HH:MM", self._json(resp)["error"])
        row = self.plugin.db.query(
            "SELECT time_hhmm FROM subscription_items WHERE id = ?", (item1.id,)
        )[0]
        self.assertEqual(row["time_hhmm"], "09:05")
        self.assertEqual(len(self.plugin.db.query("SELECT id FROM audit_log")), audit_count)

        # 全不存在 → 404
        web_api.request._json_payload = {
            "action": "batch_set_time",
            "item_ids": [999001],
            "time_hhmm": "10:00",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("未找到对应的订阅项", self._json(resp)["error"])

        web_api.request._json_payload = {
            "action": "batch_pause",
            "item_ids": [999001, 999002],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("未找到对应的订阅项", self._json(resp)["error"])

    async def test_manage_delete_items_keeps_delivery_log(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item1 = self._add_item(sub, {"topics": ["公告"], "detail": False})
        item2 = self._add_item(sub, {"topics": ["活动"], "detail": True})
        log_id = self._add_log(item1.id, status="sent", scheduled_date="2026-12-17")

        web_api.request._json_payload = {
            "action": "delete_items",
            "item_ids": [item1.id, 888888],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "delete_items",
                "deleted": 1,
                "missing": [888888],
            },
        )
        # 软删除：项仍在且标记 cancelled_at、enabled=0
        deleted_item = self.plugin.service.get_item(item1.id)
        self.assertIsNotNone(deleted_item)
        self.assertTrue(deleted_item.cancelled)
        self.assertIsNotNone(deleted_item.cancelled_at)
        self.assertFalse(deleted_item.enabled)
        logs = self.plugin.db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["item_id"], item1.id)
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "subscription_delete")
        self.assertEqual(audit_row["target"], f"item:{item1.id}")
        self.assertEqual(audit_row["actor_id"], "admin")
        self.assertEqual(audit_row["actor_umo"], GROUP_UMO)
        self.assertEqual(
            json.loads(audit_row["detail_json"])["cancelled_at"],
            deleted_item.cancelled_at,
        )

        # 已退订项 pause / resume → 404
        for action in ("pause_item", "resume_item"):
            web_api.request._json_payload = {"action": action, "item_id": item1.id}
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 404, action)
            self.assertIn("订阅项不存在", self._json(resp)["error"])

        # 重复删除已退订项：视为不存在 → 404
        web_api.request._json_payload = {
            "action": "delete_items",
            "item_ids": [item1.id],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("未找到对应的订阅项", self._json(resp)["error"])

        # 已退订项混在批量中进入 missing
        web_api.request._json_payload = {
            "action": "delete_items",
            "item_ids": [item1.id, item2.id],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "delete_items",
                "deleted": 1,
                "missing": [item1.id],
            },
        )
        self.assertIsNotNone(self.plugin.service.get_item(item2.id))
        self.assertTrue(self.plugin.service.get_item(item2.id).cancelled)

        # 兼容只给 item_id
        item3 = self._add_item(sub, {"topics": ["日报"], "detail": True})
        web_api.request._json_payload = {
            "action": "delete_items",
            "item_id": item3.id,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "delete_items",
                "deleted": 1,
                "missing": [],
            },
        )
        self.assertTrue(self.plugin.service.get_item(item3.id).cancelled)

        # 订阅项全部退订后订阅主体保留，列表仍展示已退订项
        self.assertIsNotNone(self.plugin.service.get_subscription(sub.id))
        list_resp = await self.plugin._web_subscriptions_list()
        list_payload = self._json(list_resp)
        self.assertEqual(len(list_payload["subscriptions"]), 1)
        only_sub = list_payload["subscriptions"][0]
        self.assertEqual(only_sub["item_count"], 3)
        self.assertEqual(only_sub["active_item_count"], 0)
        self.assertEqual(only_sub["cancelled_item_count"], 3)
        self.assertEqual(len(only_sub["items"]), 3)
        for entry in only_sub["items"]:
            self.assertTrue(entry["cancelled"])
            self.assertIsNotNone(entry["cancelled_at"])
            self.assertEqual(entry["status_label"], "退订")
            self.assertFalse(entry["paused"])
        self.assertEqual(
            list_payload["summary"],
            {
                "subscriptions": 1,
                "items": 3,
                "active_items": 0,
                "paused_items": 0,
                "cancelled_items": 3,
                "blocked": 0,
            },
        )
        web_api.request.query = {"status": "paused"}
        paused_payload = self._json(await self.plugin._web_subscriptions_list())
        self.assertEqual(paused_payload["subscriptions"], [])

        # 全不存在 → 404
        web_api.request._json_payload = {
            "action": "delete_items",
            "item_ids": [999001],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("未找到对应的订阅项", self._json(resp)["error"])

    async def test_manage_validation_errors(self):
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})

        # 缺 action
        for payload in ({}, {"action": ""}, {"action": "   "}, {"action": 123}):
            web_api.request._json_payload = payload
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, payload)
            self.assertIn("缺少 action", self._json(resp)["error"])

        # 未知 action
        web_api.request._json_payload = {"action": "bogus"}
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "未知操作: bogus")

        # item_id 非 int / 缺失
        for payload in (
            {"action": "pause_item"},
            {"action": "pause_item", "item_id": "1"},
            {"action": "resume_item", "item_id": True},
        ):
            web_api.request._json_payload = payload
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, payload)
            self.assertEqual(self._json(resp)["error"], "无效的 item_id")

        # item 不存在 → 404
        web_api.request._json_payload = {"action": "pause_item", "item_id": 777777}
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("订阅项不存在", self._json(resp)["error"])

        # subscription 不存在 → 404
        web_api.request._json_payload = {
            "action": "pause_subscription",
            "subscription_id": 777777,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("订阅主体不存在", self._json(resp)["error"])

        # item_ids 非法
        for bad_ids in ([], ["1"], "1", None, [True]):
            web_api.request._json_payload = {
                "action": "batch_pause",
                "item_ids": bad_ids,
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, bad_ids)
            self.assertEqual(self._json(resp)["error"], "缺少有效的 item_ids")

        # 未产生任何变更
        row = self.plugin.db.query(
            "SELECT enabled FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(row["enabled"], 1)

    # ---------------- 2b. subscriptions/item/get ----------------

    async def test_subscription_item_get_payload_and_errors(self):
        sub = self._add_subscription(GROUP_UMO, display_name="测试群")
        item = self._add_item(
            sub,
            {"topics": ["公告", "日报"], "detail": True},
            time_hhmm="09:00",
        )
        provider = self.plugin.registry.get("demo")

        web_api.request.query = {"id": str(item.id)}
        resp = await self.plugin._web_subscription_item_get()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(
            payload["item"],
            {
                "id": item.id,
                "subscription_id": sub.id,
                "provider_id": "demo",
                "provider_name": "测试订阅源",
                "umo": GROUP_UMO,
                "params": {"topics": ["公告", "日报"], "detail": True},
                "params_text": "主题：公告、日报 ｜ 包含详情：是",
                "frequency": "daily",
                "weekdays": [],
                "time_hhmm": "09:00",
                "schedule_text": "每天 09:00",
                "enabled": True,
                "paused": False,
                "visibility": "group",
                "visibility_label": "群级",
                "owner_sender_id": None,
                "cancelled": False,
                "cancelled_at": None,
                "created_at": item.created_at,
                "updated_at": item.updated_at,
            },
        )
        self.assertEqual(
            payload["provider"],
            {
                "id": "demo",
                "name": "测试订阅源",
                "description": provider.description,
                "params": [
                    {
                        "name": "topics",
                        "label": "主题",
                        "type": "multiselect",
                        "options": [
                            {"label": "公告", "value": "公告"},
                            {"label": "活动", "value": "活动"},
                            {"label": "日报", "value": "日报"},
                        ],
                        "default": ["公告", "日报"],
                        "required": True,
                        "hint": "可多选",
                    },
                    {
                        "name": "detail",
                        "label": "包含详情",
                        "type": "bool",
                        "options": [
                            {"label": "是", "value": True},
                            {"label": "否", "value": False},
                        ],
                        "default": True,
                        "required": False,
                        "hint": "y/n",
                    },
                ],
                "default_schedule": {
                    "frequency": "daily",
                    "time_hhmm": "09:00",
                    "weekdays": [],
                },
                "events": [],
                "frequency_options": [
                    {"label": "每天", "value": "daily"},
                    {"label": "每周", "value": "weekly"},
                    {"label": "暂停", "value": "off"},
                ],
            },
        )
        self.assertEqual(
            payload["subscription"],
            {
                "id": sub.id,
                "umo": GROUP_UMO,
                "identity": GROUP_UMO,
                "scope": "group",
                "scope_label": "群聊",
                "display_name": "测试群",
                "status": "active",
                "status_label": "生效中",
                "blocked": False,
            },
        )

        # 缺 id / 非数字 id → 400
        for query in ({}, {"id": ""}, {"id": "abc"}, {"id": "1.5"}, {"id": True}):
            web_api.request.query = query
            resp = await self.plugin._web_subscription_item_get()
            self.assertEqual(resp.status_code, 400, query)
            self.assertEqual(self._json(resp)["error"], "缺少有效的订阅项 id")

        # 不存在 → 404
        web_api.request.query = {"id": "999999"}
        resp = await self.plugin._web_subscription_item_get()
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._json(resp)["error"], "订阅项不存在: 999999")

        # 已退订 → 400
        cancelled = self._add_item(sub, {"topics": ["活动"], "detail": False})
        self.plugin.service.delete_items([cancelled.id])
        web_api.request.query = {"id": str(cancelled.id)}
        resp = await self.plugin._web_subscription_item_get()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "订阅项已退订，无法修改配置")

        # provider 缺失 → 404
        ghost = self._add_item(
            sub, {"topics": ["日报"], "detail": False}, provider_id="ghost"
        )
        web_api.request.query = {"id": str(ghost.id)}
        resp = await self.plugin._web_subscription_item_get()
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._json(resp)["error"], "内容源不存在: ghost")

        # 私聊暂停主体 + 暂停项
        paused_sub = self._add_subscription(PRIVATE_UMO, status="paused")
        paused_item = self._add_item(
            paused_sub,
            {"topics": ["公告"], "detail": False},
            enabled=False,
        )
        web_api.request.query = {"id": str(paused_item.id)}
        paused_payload = self._json(await self.plugin._web_subscription_item_get())
        self.assertEqual(
            paused_payload["subscription"],
            {
                "id": paused_sub.id,
                "umo": PRIVATE_UMO,
                "identity": PRIVATE_UMO,
                "scope": "private",
                "scope_label": "私聊",
                "display_name": None,
                "status": "paused",
                "status_label": "已暂停",
                "blocked": False,
            },
        )
        self.assertTrue(paused_payload["item"]["paused"])
        self.assertFalse(paused_payload["item"]["enabled"])
        self.assertEqual(paused_payload["item"]["umo"], PRIVATE_UMO)

        # 黑名单主体 → 状态标签「黑名单」
        self.plugin.prefs.blocked_targets = [GROUP_UMO]
        web_api.request.query = {"id": str(item.id)}
        blocked_payload = self._json(await self.plugin._web_subscription_item_get())
        self.assertTrue(blocked_payload["subscription"]["blocked"])
        self.assertEqual(blocked_payload["subscription"]["status_label"], "黑名单")

    # ---------------- 2c. subscriptions/manage：update_item ----------------

    async def test_manage_update_item_success_and_audit(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})
        other = self._add_item(sub, {"topics": ["活动"], "detail": False})
        provider = self.plugin.registry.get("demo")

        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"topics": ["日报"], "detail": True},
            "frequency": "weekly",
            "weekdays": [3, 1, 1],
            "time_hhmm": "9:30",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        expected_params, expected_key = normalize_params(
            provider, {"topics": ["日报"], "detail": True}
        )
        row = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(json.loads(row["params_json"]), expected_params)
        self.assertEqual(row["params_key"], expected_key)
        self.assertEqual(row["frequency"], "weekly")
        self.assertEqual(json.loads(row["weekdays_json"]), [1, 3])
        self.assertEqual(row["time_hhmm"], "09:30")
        self.assertEqual(row["enabled"], 1)
        self.assertIsNone(row["cancelled_at"])
        self.assertEqual(
            payload,
            {
                "ok": True,
                "action": "update_item",
                "item": {
                    "id": item.id,
                    "subscription_id": sub.id,
                    "provider_id": "demo",
                    "provider_name": "测试订阅源",
                    "umo": GROUP_UMO,
                    "params": expected_params,
                    "params_text": "主题：日报 ｜ 包含详情：是",
                    "frequency": "weekly",
                    "weekdays": [1, 3],
                    "time_hhmm": "09:30",
                    "schedule_text": "每周一、三 09:30",
                    "enabled": True,
                    "paused": False,
                    "visibility": "group",
                    "visibility_label": "群级",
                    "owner_sender_id": None,
                    "cancelled": False,
                    "cancelled_at": None,
                    "created_at": item.created_at,
                    "updated_at": row["updated_at"],
                },
            },
        )
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "subscription_update")
        self.assertEqual(audit_row["target"], f"item:{item.id}")
        self.assertEqual(audit_row["actor_id"], "admin")
        self.assertEqual(audit_row["actor_umo"], GROUP_UMO)
        detail = json.loads(audit_row["detail_json"])
        self.assertEqual(detail["before"]["params"], {"topics": ["公告"], "detail": False})
        self.assertEqual(detail["before"]["frequency"], "daily")
        self.assertEqual(detail["before"]["weekdays"], [])
        self.assertEqual(detail["before"]["time_hhmm"], "08:00")
        self.assertEqual(detail["after"]["params"], expected_params)
        self.assertEqual(detail["after"]["params_key"], expected_key)
        self.assertEqual(detail["after"]["frequency"], "weekly")
        self.assertEqual(detail["after"]["weekdays"], [1, 3])
        self.assertEqual(detail["after"]["time_hhmm"], "09:30")
        self.assertEqual(detail["after"]["enabled"], True)

        # 只改时间/频率（params 不变）不与自身冲突
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"topics": ["日报"], "detail": True},
            "frequency": "daily",
            "time_hhmm": "10:15",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["params"], expected_params)
        self.assertEqual(payload["item"]["frequency"], "daily")
        self.assertEqual(payload["item"]["weekdays"], [])
        self.assertEqual(payload["item"]["time_hhmm"], "10:15")
        self.assertEqual(payload["item"]["schedule_text"], "每天 10:15")
        self.assertTrue(payload["item"]["enabled"])

        # 缺省 frequency / weekdays / time_hhmm：frequency、time 保留当前值，weekdays 置 []
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"topics": ["日报"], "detail": False},
            "weekdays": [1, 2],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["params"]["detail"], False)
        self.assertEqual(payload["item"]["frequency"], "daily")
        self.assertEqual(payload["item"]["weekdays"], [])
        self.assertEqual(payload["item"]["time_hhmm"], "10:15")

        # 与另一项参数冲突 → 400，且不改库/不写审计
        audit_count = len(self.plugin.db.query("SELECT * FROM audit_log"))
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"topics": ["活动"], "detail": False},
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        error = self._json(resp)["error"]
        self.assertIn("重复", error)
        self.assertIn(f"#{other.id}", error)
        row = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(
            json.loads(row["params_json"]), {"topics": ["日报"], "detail": False}
        )
        self.assertEqual(len(self.plugin.db.query("SELECT * FROM audit_log")), audit_count)

        # enabled 保持不变（暂停项修改配置后仍为暂停）
        paused_item = self._add_item(
            sub,
            {"topics": ["活动"], "detail": True},
            enabled=False,
        )
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": paused_item.id,
            "params": {"topics": ["活动"], "detail": True},
            "time_hhmm": "11:00",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["item"]["enabled"])
        self.assertTrue(payload["item"]["paused"])
        self.assertEqual(payload["item"]["time_hhmm"], "11:00")
        row = self.plugin.db.query(
            "SELECT enabled FROM subscription_items WHERE id = ?", (paused_item.id,)
        )[0]
        self.assertEqual(row["enabled"], 0)

        # 缺省 params 保留原参数（与 frequency / time_hhmm 缺省语义一致）
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "frequency": "daily",
            "time_hhmm": "07:00",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["params"], {"topics": ["日报"], "detail": False})
        self.assertEqual(payload["item"]["time_hhmm"], "07:00")
        # params 显式为 None 同样保留原参数
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": None,
            "frequency": "daily",
            "time_hhmm": "07:05",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["params"], {"topics": ["日报"], "detail": False})
        self.assertEqual(payload["item"]["time_hhmm"], "07:05")

    async def test_manage_update_item_validation_errors(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})

        # item_id 非 int / 缺失
        for payload in (
            {"action": "update_item"},
            {"action": "update_item", "item_id": "1"},
            {"action": "update_item", "item_id": True},
        ):
            web_api.request._json_payload = payload
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, payload)
            self.assertEqual(self._json(resp)["error"], "无效的 item_id")

        # 不存在 → 404
        web_api.request._json_payload = {"action": "update_item", "item_id": 777777}
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._json(resp)["error"], "订阅项不存在: 777777")

        # 已退订 → 400
        cancelled = self._add_item(sub, {"topics": ["活动"], "detail": True})
        self.plugin.service.delete_items([cancelled.id])
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": cancelled.id,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "订阅项已退订，无法修改配置")

        # provider 缺失 → 404
        ghost = self._add_item(
            sub, {"topics": ["日报"], "detail": False}, provider_id="ghost"
        )
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": ghost.id,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._json(resp)["error"], "内容源不存在")
        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))

        # params 非对象 → 400
        for raw_params in (["公告"], "公告", 1):
            web_api.request._json_payload = {
                "action": "update_item",
                "item_id": item.id,
                "params": raw_params,
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, raw_params)
            self.assertEqual(self._json(resp)["error"], "params 必须是对象")

        # 无效推送频率 / 不支持的 event → 400
        for frequency in ("monthly", 123, "  "):
            web_api.request._json_payload = {
                "action": "update_item",
                "item_id": item.id,
                "frequency": frequency,
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, frequency)
            self.assertEqual(self._json(resp)["error"], "无效的推送频率")
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "frequency": "event",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "该内容源不支持事件触发")

        # weekly 缺 weekdays / 非法星期 → 400
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "frequency": "weekly",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "每周推送请至少选择一天")
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "frequency": "weekly",
            "weekdays": [],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "每周推送请至少选择一天")
        for bad_days in ([0], [8], ["1"], [True], "1", 3):
            web_api.request._json_payload = {
                "action": "update_item",
                "item_id": item.id,
                "frequency": "weekly",
                "weekdays": bad_days,
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, bad_days)
            self.assertEqual(self._json(resp)["error"], "星期取值应为 1-7")

        # 非法时间 → 400（含 off/event 仍校验）
        for bad_time in ("25:00", "9:5", "", "abc", 930):
            web_api.request._json_payload = {
                "action": "update_item",
                "item_id": item.id,
                "time_hhmm": bad_time,
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, bad_time)
            self.assertEqual(self._json(resp)["error"], "时间格式应为 HH:MM")
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "frequency": "off",
            "time_hhmm": "24:00",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "时间格式应为 HH:MM")

        # 失败请求未修改订阅项、未写审计
        row = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(
            json.loads(row["params_json"]), {"topics": ["公告"], "detail": False}
        )
        self.assertEqual(row["frequency"], "daily")
        self.assertEqual(row["time_hhmm"], "08:00")
        self.assertEqual(len(self.plugin.db.query("SELECT * FROM audit_log")), audit_before)

        # 合法 weekly（去重升序 + 时间零填充 + 非 weekly 重置 weekdays）
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"topics": ["公告"], "detail": False},
            "frequency": "weekly",
            "weekdays": [7, 2, 2],
            "time_hhmm": "8:05",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["weekdays"], [2, 7])
        self.assertEqual(payload["item"]["time_hhmm"], "08:05")
        self.assertEqual(payload["item"]["schedule_text"], "每周二、日 08:05")

        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"topics": ["公告"], "detail": False},
            "frequency": "daily",
            "weekdays": [1, 2],
            "time_hhmm": "08:05",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["weekdays"], [])
        self.assertEqual(payload["item"]["frequency"], "daily")

        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"topics": ["公告"], "detail": False},
            "frequency": "off",
            "time_hhmm": "12:00",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["frequency"], "off")
        self.assertEqual(payload["item"]["time_hhmm"], "12:00")
        self.assertEqual(payload["item"]["schedule_text"], "暂停")
        self.assertTrue(payload["item"]["paused"])

        # 含 events 的内容源：event 可选；缺失 required 参数 → 400
        self.plugin.registry.register(_EventFakeProvider())
        self.plugin.registry.register(_StrictFakeProvider())
        event_item = self._add_item(sub, {"topic": "默认"}, provider_id="eventsrc")
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": event_item.id,
            "params": {"topic": "默认"},
            "frequency": "event",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["item"]["frequency"], "event")
        self.assertEqual(payload["item"]["weekdays"], [])
        self.assertEqual(payload["item"]["schedule_text"], "仅事件触发")
        self.assertEqual(payload["item"]["time_hhmm"], "08:00")

        strict_item = self._add_item(sub, {"topic": "x"}, provider_id="strict")
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": strict_item.id,
            "params": {},
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._json(resp)["error"], "主题：不能为空")

    async def test_manage_update_item_saves_oil_multi_selection_single_item(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(
            sub,
            {"kind": "regular", "province": "江苏"},
            provider_id="oil_price",
            frequency="daily",
            time_hhmm="08:30",
        )
        provider = self.plugin.registry.get("oil_price")
        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
            "frequency": "weekly",
            "weekdays": [1, 3],
            "time_hhmm": "8:30",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(set(payload), {"ok", "action", "item"})
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "update_item")
        expected_params, expected_key = normalize_params(
            provider,
            {"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
        )
        self.assertEqual(payload["item"]["id"], item.id)
        self.assertEqual(payload["item"]["params"], expected_params)
        self.assertEqual(payload["item"]["params"]["kind"], ["regular", "official"])
        self.assertEqual(payload["item"]["params"]["province"], ["江苏", "浙江"])
        self.assertEqual(payload["item"]["frequency"], "weekly")
        self.assertEqual(payload["item"]["weekdays"], [1, 3])
        self.assertEqual(payload["item"]["time_hhmm"], "08:30")

        rows = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ? "
            "AND cancelled_at IS NULL ORDER BY id",
            (sub.id,),
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], item.id)
        self.assertEqual(json.loads(row["params_json"]), expected_params)
        self.assertEqual(row["params_key"], expected_key)
        self.assertEqual(row["frequency"], "weekly")
        self.assertEqual(json.loads(row["weekdays_json"]), [1, 3])
        self.assertEqual(row["time_hhmm"], "08:30")
        self.assertEqual(row["enabled"], 1)

        new_audits = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id")[
            audit_before:
        ]
        self.assertEqual([entry["action"] for entry in new_audits], ["subscription_update"])
        self.assertEqual(new_audits[0]["target"], f"item:{item.id}")

    async def test_manage_update_item_single_item_and_rejects_conflict(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(
            sub,
            {"kind": "regular", "province": "江苏"},
            provider_id="oil_price",
            time_hhmm="08:30",
        )
        existing_zj = self._add_item(
            sub,
            {"kind": "regular", "province": "浙江"},
            provider_id="oil_price",
            time_hhmm="08:30",
        )
        provider = self.plugin.registry.get("oil_price")
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
            "frequency": "daily",
            "time_hhmm": "08:30",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(set(payload), {"ok", "action", "item"})
        expected_params, expected_key = normalize_params(
            provider,
            {"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
        )
        rows = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ? "
            "AND cancelled_at IS NULL ORDER BY id",
            (sub.id,),
        )
        self.assertEqual(len(rows), 2)
        updated_row = [row for row in rows if row["id"] == item.id][0]
        self.assertEqual(json.loads(updated_row["params_json"]), expected_params)
        self.assertEqual(
            json.loads(updated_row["params_json"])["kind"], ["regular", "official"]
        )
        self.assertEqual(updated_row["params_key"], expected_key)
        still_zj = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (existing_zj.id,)
        )[0]
        self.assertEqual(json.loads(still_zj["params_json"])["province"], ["浙江"])

        # 修改为与另一已有项相同的参数 → 400，不写库
        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"kind": "regular", "province": "浙江"},
            "frequency": "daily",
            "time_hhmm": "08:30",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)
        error = self._json(resp)["error"]
        self.assertIn("重复", error)
        self.assertIn(f"#{existing_zj.id}", error)
        row = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(json.loads(row["params_json"])["province"], ["江苏", "浙江"])
        self.assertEqual(json.loads(row["params_json"])["kind"], ["regular", "official"])
        self.assertEqual(len(self.plugin.db.query("SELECT * FROM audit_log")), audit_before)

    async def test_manage_update_item_does_not_consume_item_limit(self):
        web_api.request.username = "admin"
        self.plugin.prefs.max_items_per_target = 2
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(
            sub,
            {"kind": "regular", "province": "江苏"},
            provider_id="oil_price",
            frequency="daily",
            time_hhmm="08:30",
        )
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
            "frequency": "weekly",
            "weekdays": [1],
            "time_hhmm": "09:00",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(set(payload), {"ok", "action", "item"})
        row = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(json.loads(row["params_json"])["kind"], ["regular", "official"])
        self.assertEqual(json.loads(row["params_json"])["province"], ["江苏", "浙江"])
        self.assertEqual(row["frequency"], "weekly")
        self.assertEqual(json.loads(row["weekdays_json"]), [1])
        self.assertEqual(row["time_hhmm"], "09:00")
        rows = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ?",
            (sub.id,),
        )
        self.assertEqual(len(rows), 1)

    async def test_manage_update_item_rejects_event_or_off_for_scheduled_kind(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(
            sub,
            {"kind": "regular", "province": "江苏"},
            provider_id="oil_price",
            frequency="daily",
            time_hhmm="08:30",
        )
        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))
        for bad_frequency in ("event", "off"):
            web_api.request._json_payload = {
                "action": "update_item",
                "item_id": item.id,
                "params": {
                    "kind": ["regular", "official"],
                    "province": ["江苏"],
                },
                "frequency": bad_frequency,
                "time_hhmm": "08:30",
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, bad_frequency)
            self.assertEqual(
                self._json(resp)["error"],
                "当前频率为「仅事件触发/暂停」，无法用于该播报类型，请选择每天或每周",
            )
        row = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (item.id,)
        )[0]
        self.assertEqual(json.loads(row["params_json"])["kind"], ["regular"])
        self.assertEqual(row["frequency"], "daily")
        rows = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ?",
            (sub.id,),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(self.plugin.db.query("SELECT * FROM audit_log")), audit_before)

        # 仅调价公告：钩子强制事件触发，多省原样保存为单条订阅项
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"kind": ["official"], "province": ["江苏", "浙江"]},
            "frequency": "event",
            "time_hhmm": "08:30",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(set(payload), {"ok", "action", "item"})
        self.assertEqual(payload["item"]["params"]["kind"], ["official"])
        self.assertEqual(payload["item"]["params"]["province"], ["江苏", "浙江"])
        self.assertEqual(payload["item"]["frequency"], "event")
        self.assertEqual(payload["item"]["weekdays"], [])
        rows = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ?",
            (sub.id,),
        )
        self.assertEqual(len(rows), 1)
        saved_row = rows[0]
        self.assertEqual(json.loads(saved_row["params_json"])["kind"], ["official"])
        self.assertEqual(json.loads(saved_row["params_json"])["province"], ["江苏", "浙江"])
        self.assertEqual(saved_row["frequency"], "event")

    async def test_manage_update_item_paused_item_stays_disabled(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(
            sub,
            {"kind": "regular", "province": "江苏"},
            provider_id="oil_price",
            frequency="daily",
            time_hhmm="08:30",
            enabled=False,
        )
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
            "frequency": "daily",
            "time_hhmm": "08:30",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(set(payload), {"ok", "action", "item"})
        self.assertFalse(payload["item"]["enabled"])
        self.assertEqual(payload["item"]["params"]["kind"], ["regular", "official"])
        self.assertEqual(payload["item"]["params"]["province"], ["江苏", "浙江"])
        rows = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ? "
            "AND cancelled_at IS NULL",
            (sub.id,),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual([row["enabled"] for row in rows], [0])

    async def test_manage_update_item_single_oil_value_behaves_like_before(self):
        web_api.request.username = "admin"
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(
            sub,
            {"kind": "regular", "province": "江苏"},
            provider_id="oil_price",
            frequency="daily",
            time_hhmm="08:30",
        )
        web_api.request._json_payload = {
            "action": "update_item",
            "item_id": item.id,
            "params": {"kind": "regular", "province": "江苏"},
            "frequency": "daily",
            "time_hhmm": "09:15",
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(set(payload), {"ok", "action", "item"})
        self.assertEqual(payload["item"]["frequency"], "daily")
        self.assertEqual(payload["item"]["time_hhmm"], "09:15")
        self.assertEqual(payload["item"]["params"]["kind"], ["regular"])
        self.assertEqual(payload["item"]["params"]["province"], ["江苏"])
        rows = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ?",
            (sub.id,),
        )
        self.assertEqual(len(rows), 1)

    # ---------------- 2d. subscriptions/manage：purge_items ----------------

    async def test_manage_purge_items_and_audit(self):
        web_api.request.username = "operator"
        sub = self._add_subscription(GROUP_UMO)
        active = self._add_item(sub, {"topics": ["公告"], "detail": False})
        cancelled1 = self._add_item(sub, {"topics": ["活动"], "detail": True})
        cancelled2 = self._add_item(sub, {"topics": ["日报"], "detail": True})
        self.plugin.service.delete_items([cancelled1.id, cancelled2.id])
        cancelled1_row = self.plugin.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (cancelled1.id,)
        )[0]
        log_id = self._add_log(cancelled1.id, status="sent", scheduled_date="2026-12-17")
        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))

        web_api.request._json_payload = {
            "action": "purge_items",
            "item_ids": [cancelled1.id, active.id, cancelled1.id, 888888],
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "purge_items",
                "deleted": 1,
                "missing": [active.id, 888888],
            },
        )
        # 物理删除：行不存在；有效项保留；delivery_log 保留；订阅主体保留
        self.assertIsNone(self.plugin.service.get_item(cancelled1.id))
        self.assertEqual(
            self.plugin.db.query(
                "SELECT * FROM subscription_items WHERE id = ?", (cancelled1.id,)
            ),
            [],
        )
        self.assertIsNotNone(self.plugin.service.get_item(active.id))
        logs = self.plugin.db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["item_id"], cancelled1.id)
        self.assertIsNotNone(self.plugin.service.get_subscription(sub.id))

        # 审计 subscription_purge
        rows = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")
        self.assertEqual(len(rows), audit_before + 1)
        audit_row = rows[0]
        self.assertEqual(audit_row["action"], "subscription_purge")
        self.assertEqual(audit_row["target"], f"item:{cancelled1.id}")
        self.assertEqual(audit_row["actor_id"], "operator")
        self.assertEqual(audit_row["actor_umo"], GROUP_UMO)
        self.assertEqual(
            json.loads(audit_row["detail_json"]),
            {
                "provider_id": "demo",
                "params": {"topics": ["活动"], "detail": True},
                "params_key": cancelled1_row["params_key"],
                "frequency": "daily",
                "weekdays": [],
                "time_hhmm": "08:00",
                "visibility": "group",
                "owner_sender_id": None,
                "cancelled_at": cancelled1_row["cancelled_at"],
                "subscription_id": sub.id,
            },
        )

        # 兼容单值 item_id
        web_api.request._json_payload = {
            "action": "purge_items",
            "item_id": cancelled2.id,
        }
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {
                "ok": True,
                "action": "purge_items",
                "deleted": 1,
                "missing": [],
            },
        )
        self.assertIsNone(self.plugin.service.get_item(cancelled2.id))

        # 物理删除后可按相同参数重新订阅（新行未退订），订阅主体保留
        again = self._add_item(sub, {"topics": ["活动"], "detail": True})
        self.assertFalse(again.cancelled)
        self.assertIsNone(again.cancelled_at)
        self.assertIsNotNone(self.plugin.service.get_subscription(sub.id))
        web_api.request.query = {}
        list_payload = self._json(await self.plugin._web_subscriptions_list())
        item_ids = sorted(entry["id"] for entry in list_payload["items"])
        self.assertEqual(item_ids, sorted([active.id, again.id]))
        self.assertTrue(all(not entry["cancelled"] for entry in list_payload["items"]))

    async def test_manage_purge_items_errors(self):
        web_api.request.username = "operator"
        sub = self._add_subscription(GROUP_UMO)
        active = self._add_item(sub, {"topics": ["公告"], "detail": False})
        audit_before = len(self.plugin.db.query("SELECT * FROM audit_log"))

        for payload in (
            {"action": "purge_items"},
            {"action": "purge_items", "item_ids": []},
            {"action": "purge_items", "item_ids": ["1"]},
            {"action": "purge_items", "item_ids": "1"},
            {"action": "purge_items", "item_ids": [True]},
            {"action": "purge_items", "item_id": "1"},
            {"action": "purge_items", "item_id": None},
        ):
            web_api.request._json_payload = payload
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 400, payload)
            self.assertEqual(self._json(resp)["error"], "缺少有效的 item_ids")

        # 全不存在 / 全为有效项 → 404
        for ids in ([999999], [active.id], [active.id, 999999]):
            web_api.request._json_payload = {
                "action": "purge_items",
                "item_ids": ids,
            }
            resp = await self.plugin._web_subscriptions_manage()
            self.assertEqual(resp.status_code, 404, ids)
            self.assertEqual(self._json(resp)["error"], "未找到可删除的退订记录")
        self.assertIsNotNone(self.plugin.service.get_item(active.id))
        self.assertEqual(len(self.plugin.db.query("SELECT * FROM audit_log")), audit_before)

    # ---------------- 3. delivery/logs ----------------

    async def test_delivery_logs_filters_pagination_and_fields(self):
        sub = self._add_subscription(GROUP_UMO, display_name="研发群")
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})
        provider = self.plugin.registry.get("demo")
        expected_params_text = format_params(provider, item.params)

        l1 = self._add_log(
            item.id,
            content_key="ck-1",
            scheduled_date="2026-12-15",
            status="sent",
            attempts=1,
            sent_at="2026-12-15T08:00:00",
        )
        l2 = self._add_log(
            item.id,
            content_key="ck-2",
            scheduled_date="2026-12-15",
            status="failed",
            attempts=2,
            error="boom time",
        )
        l3 = self._add_log(
            item.id,
            content_key="ck-3",
            scheduled_date="2026-12-16",
            status="sent",
            attempts=1,
            sent_at="2026-12-16T08:00:00",
        )
        l4 = self._add_log(
            item.id,
            content_key="ck-4",
            scheduled_date="2026-12-17",
            status="failed",
            attempts=1,
            error="timeout",
        )
        l5 = self._add_log(
            999999,
            provider_id="ghost",
            target_identity="lark:GroupMessage:oc_other",
            content_key="ck-5",
            scheduled_date="2026-12-17",
            status="pending",
            attempts=0,
        )

        web_api.request.query = {}
        resp = await self.plugin._web_delivery_logs()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["page_size"], 20)
        self.assertEqual(payload["pages"], 1)
        self.assertEqual(
            payload["summary"],
            {"total": 5, "sent": 2, "failed": 2, "pending": 1},
        )
        self.assertIn({"id": "demo", "name": "测试订阅源"}, payload["providers"])
        self.assertEqual([log["id"] for log in payload["logs"]], [l5, l4, l3, l2, l1])

        by_id = {log["id"]: log for log in payload["logs"]}
        first = by_id[l1]
        self.assertEqual(first["item_id"], item.id)
        self.assertEqual(first["provider_id"], "demo")
        self.assertEqual(first["provider_name"], "测试订阅源")
        self.assertEqual(first["target_identity"], GROUP_UMO)
        self.assertEqual(first["content_key"], "ck-1")
        self.assertEqual(first["scheduled_date"], "2026-12-15")
        self.assertEqual(first["status"], "sent")
        self.assertEqual(first["status_label"], "成功")
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(first["sent_at"], "2026-12-15T08:00:00")
        self.assertEqual(first["umo"], GROUP_UMO)
        self.assertEqual(first["params_text"], expected_params_text)
        self.assertEqual(first["content_text"], "")
        self.assertEqual(first["content_preview"], "")
        self.assertFalse(first["has_image"])
        self.assertEqual(first["content_image"], "")
        self.assertNotIn("content_image_path", first)
        failed_entry = by_id[l4]
        self.assertEqual(failed_entry["status_label"], "失败")
        self.assertEqual(failed_entry["error"], "timeout")
        pending_entry = by_id[l5]
        self.assertEqual(pending_entry["provider_name"], "ghost")
        self.assertEqual(pending_entry["status_label"], "投递中")
        self.assertIsNone(pending_entry["umo"])
        self.assertEqual(pending_entry["params_text"], "")

        # 日期区间过滤
        web_api.request.query = {
            "date_from": "2026-12-16",
            "date_to": "2026-12-17",
        }
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 3)
        self.assertEqual([log["id"] for log in payload["logs"]], [l5, l4, l3])
        web_api.request.query = {"date_from": "2026-12-17"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 2)
        web_api.request.query = {"date_to": "2026-12-15"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 2)
        self.assertEqual([log["id"] for log in payload["logs"]], [l2, l1])

        # provider 过滤
        web_api.request.query = {"provider_id": "ghost"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["logs"][0]["id"], l5)
        web_api.request.query = {"provider_id": "demo"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 4)

        # status 过滤
        web_api.request.query = {"status": "failed"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 2)
        self.assertTrue(all(log["status_label"] == "失败" for log in payload["logs"]))
        self.assertEqual(
            payload["summary"], {"total": 2, "sent": 0, "failed": 2, "pending": 0}
        )
        web_api.request.query = {"status": "pending"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["logs"][0]["status_label"], "投递中")
        web_api.request.query = {"status": "sent"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 2)
        self.assertTrue(all(log["status_label"] == "成功" for log in payload["logs"]))
        web_api.request.query = {"status": "all"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 5)

        # search 过滤
        for keyword, expected_ids in (
            ("ck-2", [l2]),
            ("boom", [l2]),
            ("ghost", [l5]),
            ("oc_1", [l4, l3, l2, l1]),
            ("测试订阅源", [l4, l3, l2, l1]),
        ):
            web_api.request.query = {"search": keyword}
            payload = self._json(await self.plugin._web_delivery_logs())
            self.assertEqual([log["id"] for log in payload["logs"]], expected_ids, keyword)

        # 分页
        web_api.request.query = {"page_size": "2", "page": "1"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["pages"], 3)
        self.assertEqual(payload["page_size"], 2)
        self.assertEqual([log["id"] for log in payload["logs"]], [l5, l4])
        self.assertEqual(payload["summary"]["total"], 5)
        web_api.request.query = {"page_size": "2", "page": "3"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual([log["id"] for log in payload["logs"]], [l1])
        web_api.request.query = {"page_size": "2", "page": "4"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["logs"], [])
        self.assertEqual(payload["page"], 4)
        self.assertEqual(payload["pages"], 3)
        self.assertEqual(payload["total"], 5)

        # 边界回退
        web_api.request.query = {"page": "0", "page_size": "500"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["page_size"], 100)
        web_api.request.query = {"page": "abc", "page_size": "xyz"}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["page_size"], 20)

        # 非法参数 → 400
        web_api.request.query = {"date_from": "2026/12/17"}
        resp = await self.plugin._web_delivery_logs()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("日期格式应为 YYYY-MM-DD", self._json(resp)["error"])
        web_api.request.query = {"date_to": "bad"}
        resp = await self.plugin._web_delivery_logs()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("日期格式应为 YYYY-MM-DD", self._json(resp)["error"])
        web_api.request.query = {
            "date_from": "2026-12-18",
            "date_to": "2026-12-17",
        }
        resp = await self.plugin._web_delivery_logs()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("开始日期不能晚于结束日期", self._json(resp)["error"])
        web_api.request.query = {"status": "done"}
        resp = await self.plugin._web_delivery_logs()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("无效的状态筛选", self._json(resp)["error"])

    async def test_delivery_logs_content_snapshot_and_preview(self):
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})
        plain_id = self._add_log(
            item.id,
            content_text="今日公告：系统维护通知",
            scheduled_date="2026-12-16",
        )
        multiline_id = self._add_log(
            item.id,
            content_text="第一行\n第二行   第三行\t尾",
            scheduled_date="2026-12-16",
        )
        long_id = self._add_log(
            item.id,
            content_text="甲" * 100,
            scheduled_date="2026-12-15",
        )
        very_long_id = self._add_log(
            item.id,
            content_text="乙" * 2500,
            scheduled_date="2026-12-15",
        )
        image_only_id = self._add_log(
            item.id,
            content_image_path="/no/such/dir/image.png",
            scheduled_date="2026-12-14",
        )
        empty_id = self._add_log(item.id, scheduled_date="2026-12-14")

        web_api.request.query = {}
        payload = self._json(await self.plugin._web_delivery_logs())
        self.assertEqual(payload["total"], 6)
        by_id = {log["id"]: log for log in payload["logs"]}

        plain = by_id[plain_id]
        self.assertEqual(plain["content_text"], "今日公告：系统维护通知")
        self.assertEqual(plain["content_preview"], "今日公告：系统维护通知")
        self.assertFalse(plain["has_image"])
        self.assertEqual(plain["content_image"], "")
        self.assertNotIn("content_image_path", plain)

        multiline = by_id[multiline_id]
        self.assertEqual(multiline["content_text"], "第一行\n第二行   第三行\t尾")
        self.assertEqual(multiline["content_preview"], "第一行 第二行 第三行 尾")

        long_entry = by_id[long_id]
        self.assertEqual(long_entry["content_text"], "甲" * 100)
        self.assertEqual(long_entry["content_preview"], "甲" * 80 + "…")

        very_long = by_id[very_long_id]
        self.assertEqual(very_long["content_text"], "乙" * 2000)
        self.assertEqual(very_long["content_preview"], "乙" * 80 + "…")

        image_only = by_id[image_only_id]
        self.assertEqual(image_only["content_text"], "")
        self.assertEqual(image_only["content_preview"], "🖼 图片消息")
        self.assertTrue(image_only["has_image"])
        self.assertEqual(image_only["content_image"], "")
        self.assertNotIn("content_image_path", image_only)

        empty = by_id[empty_id]
        self.assertEqual(empty["content_text"], "")
        self.assertEqual(empty["content_preview"], "")
        self.assertFalse(empty["has_image"])
        self.assertEqual(empty["content_image"], "")

    async def test_delivery_logs_content_cache_fallback(self):
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})
        now = "2026-12-17T08:00:00"
        self.plugin.db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "ck-cache",
                "demo",
                json.dumps(
                    {"text": "缓存里的正文\n第二行", "image_path": "/tmp/cached.png"},
                    ensure_ascii=False,
                ),
                now,
                "2026-12-17T23:59:59",
            ),
        )
        self.plugin.db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("ck-bad-json", "demo", "not-json", now, "2026-12-17T23:59:59"),
        )
        cached_id = self._add_log(
            item.id, content_key="ck-cache", scheduled_date="2026-12-17"
        )
        bad_json_id = self._add_log(
            item.id, content_key="ck-bad-json", scheduled_date="2026-12-16"
        )
        snapshot_id = self._add_log(
            item.id,
            content_key="ck-cache",
            scheduled_date="2026-12-15",
            content_text="快照优先",
            content_image_path="/tmp/snapshot.png",
        )

        web_api.request.query = {}
        payload = self._json(await self.plugin._web_delivery_logs())
        by_id = {log["id"]: log for log in payload["logs"]}

        cached = by_id[cached_id]
        self.assertEqual(cached["content_text"], "缓存里的正文\n第二行")
        self.assertEqual(cached["content_preview"], "缓存里的正文 第二行")
        self.assertTrue(cached["has_image"])
        self.assertEqual(cached["content_image"], "")
        self.assertNotIn("content_image_path", cached)

        bad_json = by_id[bad_json_id]
        self.assertEqual(bad_json["content_text"], "")
        self.assertEqual(bad_json["content_preview"], "")
        self.assertFalse(bad_json["has_image"])

        snapshot = by_id[snapshot_id]
        self.assertEqual(snapshot["content_text"], "快照优先")
        self.assertEqual(snapshot["content_preview"], "快照优先")
        self.assertTrue(snapshot["has_image"])

    async def test_delivery_logs_image_data_url(self):
        small_bytes = b"\x89PNG\r\n\x1a\nfake-image-bytes"
        png_path = os.path.join(self.tmp.name, "small.png")
        jpg_path = os.path.join(self.tmp.name, "small.jpg")
        txt_path = os.path.join(self.tmp.name, "small.txt")
        big_path = os.path.join(self.tmp.name, "big.png")
        with open(png_path, "wb") as fp:
            fp.write(small_bytes)
        with open(jpg_path, "wb") as fp:
            fp.write(small_bytes)
        with open(txt_path, "wb") as fp:
            fp.write(small_bytes)
        with open(big_path, "wb") as fp:
            fp.write(b"x" * (512 * 1024 + 1))

        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})
        png_id = self._add_log(item.id, content_text="带图", content_image_path=png_path)
        jpg_id = self._add_log(item.id, content_image_path=jpg_path)
        txt_id = self._add_log(item.id, content_image_path=txt_path)
        big_id = self._add_log(item.id, content_image_path=big_path)
        missing_id = self._add_log(
            item.id, content_image_path=os.path.join(self.tmp.name, "missing.png")
        )
        plain_id = self._add_log(item.id, content_text="纯文字")

        expected_png = "data:image/png;base64," + base64.b64encode(small_bytes).decode(
            "ascii"
        )

        # 默认列表不再内联图片快照：content_image 为空串，has_image 保留
        web_api.request.query = {}
        payload = self._json(await self.plugin._web_delivery_logs())
        by_id = {log["id"]: log for log in payload["logs"]}
        for entry in payload["logs"]:
            self.assertEqual(entry["content_image"], "")
            self.assertNotIn("content_image_path", entry)
            self.assertNotIn(png_path, json.dumps(entry, ensure_ascii=False))
        self.assertTrue(by_id[png_id]["has_image"])
        self.assertTrue(by_id[jpg_id]["has_image"])
        self.assertTrue(by_id[txt_id]["has_image"])
        self.assertTrue(by_id[big_id]["has_image"])
        self.assertTrue(by_id[missing_id]["has_image"])
        self.assertFalse(by_id[plain_id]["has_image"])

        # include_image=1 / true 保持旧的内联行为
        for flag in ("1", "true"):
            web_api.request.query = {"include_image": flag}
            payload = self._json(await self.plugin._web_delivery_logs())
            by_id = {log["id"]: log for log in payload["logs"]}
            png_entry = by_id[png_id]
            self.assertEqual(png_entry["content_image"], expected_png)
            self.assertTrue(png_entry["has_image"])
            self.assertEqual(png_entry["content_text"], "带图")
            for entry in payload["logs"]:
                self.assertNotIn("content_image_path", entry)
                self.assertNotIn(png_path, json.dumps(entry, ensure_ascii=False))

            jpg_entry = by_id[jpg_id]
            self.assertTrue(
                jpg_entry["content_image"].startswith("data:image/jpeg;base64,")
            )
            self.assertTrue(jpg_entry["has_image"])
            self.assertEqual(jpg_entry["content_preview"], "🖼 图片消息")

            txt_entry = by_id[txt_id]
            self.assertTrue(txt_entry["content_image"].startswith("data:image/png;base64,"))

            big_entry = by_id[big_id]
            self.assertEqual(big_entry["content_image"], "")
            self.assertTrue(big_entry["has_image"])

            missing_entry = by_id[missing_id]
            self.assertEqual(missing_entry["content_image"], "")
            self.assertTrue(missing_entry["has_image"])

            plain_entry = by_id[plain_id]
            self.assertEqual(plain_entry["content_image"], "")
            self.assertFalse(plain_entry["has_image"])

    async def test_delivery_log_image_endpoint(self):
        small_bytes = b"\x89PNG\r\n\x1a\nfake-image-bytes"
        png_path = os.path.join(self.tmp.name, "single.png")
        jpg_path = os.path.join(self.tmp.name, "single.jpg")
        big_path = os.path.join(self.tmp.name, "single_big.png")
        with open(png_path, "wb") as fp:
            fp.write(small_bytes)
        with open(jpg_path, "wb") as fp:
            fp.write(small_bytes)
        with open(big_path, "wb") as fp:
            fp.write(b"x" * (512 * 1024 + 1))
        expected_png = "data:image/png;base64," + base64.b64encode(small_bytes).decode(
            "ascii"
        )

        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False})
        png_id = self._add_log(item.id, content_text="带图", content_image_path=png_path)
        jpg_id = self._add_log(item.id, content_image_path=jpg_path)
        big_id = self._add_log(item.id, content_image_path=big_path)
        missing_id = self._add_log(
            item.id, content_image_path=os.path.join(self.tmp.name, "nope.png")
        )
        plain_id = self._add_log(item.id, content_text="纯文字")
        self.plugin.db.execute(
            "INSERT INTO content_cache "
            "(content_key, provider_id, payload_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "ck-img-cache",
                "demo",
                json.dumps({"image_path": png_path}),
                "2026-12-17T08:00:00",
                "2026-12-17T23:59:59",
            ),
        )
        cached_id = self._add_log(
            item.id, content_key="ck-img-cache", scheduled_date="2026-12-16"
        )

        # 成功返回 data URI（含 content_cache 回退）
        web_api.request.query = {"id": str(png_id)}
        resp = await self.plugin._web_delivery_log_image()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(
            payload,
            {"ok": True, "id": png_id, "content_image": expected_png},
        )
        web_api.request.query = {"log_id": str(jpg_id)}
        payload = self._json(await self.plugin._web_delivery_log_image())
        self.assertEqual(payload["id"], jpg_id)
        self.assertTrue(payload["content_image"].startswith("data:image/jpeg;base64,"))
        web_api.request.query = {"id": str(cached_id)}
        payload = self._json(await self.plugin._web_delivery_log_image())
        self.assertEqual(payload["id"], cached_id)
        self.assertEqual(payload["content_image"], expected_png)

        # 图片缺失 / 超限 / 无图片字段：仍 200，content_image 为空串
        for log_id in (big_id, missing_id, plain_id):
            web_api.request.query = {"id": str(log_id)}
            resp = await self.plugin._web_delivery_log_image()
            self.assertEqual(resp.status_code, 200, log_id)
            payload = self._json(resp)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["id"], log_id)
            self.assertEqual(payload["content_image"], "")

        # 记录不存在 → 404
        web_api.request.query = {"id": "999999"}
        resp = await self.plugin._web_delivery_log_image()
        self.assertEqual(resp.status_code, 404)

        # 参数非法 → 400
        for query in ({}, {"id": ""}, {"id": "abc"}, {"id": "-1"}, {"id": "1.5"}):
            web_api.request.query = query
            resp = await self.plugin._web_delivery_log_image()
            self.assertEqual(resp.status_code, 400, query)
            self.assertIn("缺少有效的日志 id", self._json(resp)["error"])

    # ---------------- 4. delivery/retry ----------------

    async def test_delivery_retry_success_and_errors(self):
        sent = self._attach_sender()
        today = date.today().isoformat()
        sub = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub, {"topics": ["公告"], "detail": False}, time_hhmm="09:00")
        log_id = self._add_log(
            item.id,
            provider_id="demo",
            target_identity=GROUP_UMO,
            content_key=f"demo:公告:0:{today}:regular",
            scheduled_date=today,
            status="failed",
            attempts=1,
            error="旧错误",
        )

        # 缺 id / 非 int → 400
        for payload in ({}, {"id": "abc"}, {"id": True}):
            web_api.request._json_payload = payload
            resp = await self.plugin._web_delivery_retry()
            self.assertEqual(resp.status_code, 400, payload)
            self.assertIn("缺少有效的日志 id", self._json(resp)["error"])

        # 不存在 → 404
        web_api.request._json_payload = {"id": 999999}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("记录不存在", self._json(resp)["error"])

        # 成功重试
        web_api.request.username = "operator"
        web_api.request._json_payload = {"id": log_id}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["id"], log_id)
        self.assertTrue(payload["sent"])
        self.assertEqual(payload["status"], "sent")
        self.assertEqual(payload["attempts"], 2)
        self.assertEqual(payload["error"], "")
        self.assertTrue(sent)
        self.assertEqual(sent[0][0], GROUP_UMO)
        row = self.plugin.db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 2)
        self.assertIsNotNone(row["sent_at"])
        self.assertIsNone(row["error"])
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "delivery_retry")
        self.assertEqual(audit_row["target"], f"log:{log_id}")
        self.assertEqual(audit_row["actor_id"], "operator")
        detail = json.loads(audit_row["detail_json"])
        self.assertEqual(detail["provider_id"], "demo")
        self.assertTrue(detail["sent"])
        self.assertEqual(detail["error"], "")

        # 已 sent 再重试 → 400，且不新增审计
        audit_count = len(self.plugin.db.query("SELECT id FROM audit_log"))
        web_api.request._json_payload = {"id": log_id}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("仅失败的投递记录可重试", self._json(resp)["error"])
        self.assertEqual(len(self.plugin.db.query("SELECT id FROM audit_log")), audit_count)

        # 失败场景：发送异常 → 仍 failed、可重试、写入下次重试时间
        async def broken_send(umo, chain):
            raise RuntimeError("network down")

        self.context.send_message = broken_send
        fail_id = self._add_log(
            item.id,
            provider_id="demo",
            target_identity=GROUP_UMO,
            content_key=f"demo:公告:0:{today}:retry2",
            scheduled_date=today,
            status="failed",
            attempts=1,
            error="旧错误2",
        )
        web_api.request._json_payload = {"id": fail_id}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["sent"])
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["attempts"], 2)
        self.assertIn("network down", payload["error"])
        row = self.plugin.db.query("SELECT * FROM delivery_log WHERE id = ?", (fail_id,))[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 2)
        self.assertIsNotNone(row["next_retry_at"])
        self.assertIn("network down", row["error"] or "")
        audit_row = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")[0]
        self.assertEqual(audit_row["action"], "delivery_retry")
        self.assertEqual(audit_row["target"], f"log:{fail_id}")
        detail = json.loads(audit_row["detail_json"])
        self.assertFalse(detail["sent"])
        self.assertIn("network down", detail["error"])

        # 失败场景：无 send_message + retry_max=1 → 不再安排下次重试
        self.context.send_message = None
        self.plugin.prefs.retry_max = 1
        fail_id2 = self._add_log(
            item.id,
            provider_id="demo",
            target_identity=GROUP_UMO,
            content_key=f"demo:公告:0:{today}:retry3",
            scheduled_date=today,
            status="failed",
            attempts=1,
            error="旧错误3",
        )
        web_api.request._json_payload = {"log_id": fail_id2}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["sent"])
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["attempts"], 2)
        self.assertTrue(payload["error"])
        row = self.plugin.db.query("SELECT * FROM delivery_log WHERE id = ?", (fail_id2,))[
            0
        ]
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["next_retry_at"])

        # 订阅项已不存在：前置校验在 claim 之前执行，不消耗 attempt
        orphan_id = self._add_log(
            424242,
            provider_id="demo",
            target_identity=GROUP_UMO,
            content_key=f"orphan:{today}",
            scheduled_date=today,
            status="failed",
            attempts=1,
            error="旧错误",
        )
        web_api.request._json_payload = {"id": orphan_id}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["sent"])
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["error"], "订阅项已不存在")
        self.assertEqual(payload["attempts"], 1)
        orphan_row = self.plugin.db.query(
            "SELECT * FROM delivery_log WHERE id = ?", (orphan_id,)
        )[0]
        self.assertEqual(orphan_row["status"], "failed")
        self.assertEqual(orphan_row["attempts"], 1)
        self.assertEqual(orphan_row["error"], "旧错误")

        # 前置校验失败不改写投递行：订阅主体已暂停 → 拒绝且保留原 next_retry_at / attempts
        paused_sub = self._add_subscription(
            "lark:GroupMessage:oc_paused_retry", status="paused"
        )
        paused_item = self._add_item(
            paused_sub, {"topics": ["公告"], "detail": False}, time_hhmm="09:00"
        )
        paused_log = self._add_log(
            paused_item.id,
            provider_id="demo",
            target_identity="lark:GroupMessage:oc_paused_retry",
            content_key=f"paused:{today}",
            scheduled_date=today,
            status="failed",
            attempts=1,
            next_retry_at=f"{today}T09:05:00",
            error="旧错误",
        )
        web_api.request._json_payload = {"id": paused_log}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["sent"])
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["error"], "订阅已暂停")
        self.assertEqual(payload["attempts"], 1)
        paused_row = self.plugin.db.query(
            "SELECT * FROM delivery_log WHERE id = ?", (paused_log,)
        )[0]
        self.assertEqual(paused_row["status"], "failed")
        self.assertEqual(paused_row["attempts"], 1)
        self.assertEqual(paused_row["next_retry_at"], f"{today}T09:05:00")
        self.assertEqual(paused_row["error"], "旧错误")

        # 内容源不存在
        ghost_item = self._add_item(sub, {}, provider_id="ghost")
        ghost_log = self._add_log(
            ghost_item.id,
            provider_id="ghost",
            target_identity=GROUP_UMO,
            content_key=f"ghost:{today}",
            scheduled_date=today,
            status="failed",
            attempts=1,
            error="旧错误",
        )
        web_api.request._json_payload = {"id": ghost_log}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["sent"])
        self.assertEqual(payload["error"], "内容源不存在")

        # 内容源已停用
        self.config["providers"]["demo"] = {"enable": False}
        disabled_log = self._add_log(
            item.id,
            provider_id="demo",
            target_identity=GROUP_UMO,
            content_key=f"disabled:{today}",
            scheduled_date=today,
            status="failed",
            attempts=1,
            error="旧错误",
        )
        web_api.request._json_payload = {"id": disabled_log}
        resp = await self.plugin._web_delivery_retry()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["sent"])
        self.assertEqual(payload["error"], "内容源已停用")

    # ---------------- 5. stats/overview ----------------

    async def test_stats_overview_empty_and_days_clamp(self):
        web_api.request.query = {}
        resp = await self.plugin._web_stats_overview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        today_iso = date.today().isoformat()
        self.assertEqual(payload["days"], 7)
        self.assertEqual(payload["today"], today_iso)
        self.assertEqual(
            payload["totals"],
            {
                "deliveries": 0,
                "sent": 0,
                "failed": 0,
                "pending": 0,
                "success_rate": 0.0,
                "today": 0,
                "today_sent": 0,
                "today_failed": 0,
            },
        )
        self.assertEqual(
            payload["subscriptions"],
            {
                "subscriptions": 0,
                "items": 0,
                "active_items": 0,
                "paused_items": 0,
                "cancelled_items": 0,
            },
        )
        self.assertEqual(payload["providers"], [])
        self.assertEqual(len(payload["daily"]), 7)
        self.assertTrue(all(day["total"] == 0 for day in payload["daily"]))
        self.assertEqual(payload["daily"][-1]["date"], today_iso)
        self.assertEqual(payload["errors"], [])
        self.assertEqual(payload["recent_failures"], [])

        web_api.request.query = {"days": "99"}
        payload = self._json(await self.plugin._web_stats_overview())
        self.assertEqual(payload["days"], 30)
        self.assertEqual(len(payload["daily"]), 30)
        web_api.request.query = {"days": "0"}
        payload = self._json(await self.plugin._web_stats_overview())
        self.assertEqual(payload["days"], 1)
        self.assertEqual(len(payload["daily"]), 1)
        web_api.request.query = {"days": "abc"}
        payload = self._json(await self.plugin._web_stats_overview())
        self.assertEqual(payload["days"], 7)

    async def test_stats_overview_data(self):
        today = date.today()
        d0 = today.isoformat()
        d1 = (today - timedelta(days=1)).isoformat()
        d2 = (today - timedelta(days=2)).isoformat()
        d8 = (today - timedelta(days=8)).isoformat()

        sub1 = self._add_subscription(GROUP_UMO)
        item = self._add_item(sub1, {"topics": ["公告"], "detail": False})
        self._add_item(sub1, {"topics": ["活动"], "detail": True}, enabled=False)
        sub2 = self._add_subscription(PRIVATE_UMO, status="paused")
        self._add_item(sub2, {"topics": ["日报"], "detail": True})
        self._add_item(sub2, {"topics": ["日报"], "detail": False})

        # 按时间顺序插入，便于 recent_failures 断言
        self._add_log(
            item.id,
            provider_id="demo",
            scheduled_date=d8,
            status="sent",
            sent_at=f"{d8}T10:00:00",
        )
        fail_d2_blank = self._add_log(
            item.id,
            provider_id="ghost",
            target_identity="lark:GroupMessage:oc_g",
            scheduled_date=d2,
            status="failed",
            attempts=2,
            error="",
        )
        fail_d2_none = self._add_log(
            item.id,
            provider_id="ghost",
            target_identity="lark:GroupMessage:oc_g",
            scheduled_date=d2,
            status="failed",
            attempts=1,
            error=None,
        )
        self._add_log(
            item.id,
            provider_id="demo",
            scheduled_date=d1,
            status="sent",
            sent_at=f"{d1}T10:00:00",
        )
        fail_d1 = self._add_log(
            item.id,
            provider_id="demo",
            scheduled_date=d1,
            status="failed",
            attempts=2,
            error="timeout",
        )
        self._add_log(
            item.id,
            provider_id="demo",
            scheduled_date=d0,
            status="sent",
            sent_at=f"{d0}T10:00:00",
        )
        fail_d0_timeout = self._add_log(
            item.id,
            provider_id="demo",
            scheduled_date=d0,
            status="failed",
            attempts=1,
            error="timeout",
        )
        self._add_log(
            item.id,
            provider_id="demo",
            scheduled_date=d0,
            status="pending",
            attempts=0,
        )
        fail_d0_boom = self._add_log(
            item.id,
            provider_id="ghost",
            target_identity="lark:GroupMessage:oc_g",
            scheduled_date=d0,
            status="failed",
            attempts=3,
            error="boom",
        )

        web_api.request.query = {}
        resp = await self.plugin._web_stats_overview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["days"], 7)
        self.assertEqual(payload["today"], d0)
        self.assertEqual(
            payload["totals"],
            {
                "deliveries": 9,
                "sent": 3,
                "failed": 5,
                "pending": 1,
                "success_rate": 37.5,
                "today": 4,
                "today_sent": 1,
                "today_failed": 2,
            },
        )
        self.assertEqual(
            payload["subscriptions"],
            {
                "subscriptions": 2,
                "items": 4,
                "active_items": 1,
                "paused_items": 3,
                "cancelled_items": 0,
            },
        )

        providers = payload["providers"]
        self.assertEqual([p["provider_id"] for p in providers], ["demo", "ghost"])
        demo = providers[0]
        self.assertEqual(demo["name"], "测试订阅源")
        self.assertEqual(demo["total"], 6)
        self.assertEqual(demo["sent"], 3)
        self.assertEqual(demo["failed"], 2)
        self.assertEqual(demo["pending"], 1)
        self.assertEqual(demo["success_rate"], 60.0)
        self.assertEqual(demo["last_sent_at"], f"{d0}T10:00:00")
        ghost = providers[1]
        self.assertEqual(ghost["name"], "ghost")
        self.assertEqual(ghost["total"], 3)
        self.assertEqual(ghost["sent"], 0)
        self.assertEqual(ghost["failed"], 3)
        self.assertEqual(ghost["pending"], 0)
        self.assertEqual(ghost["success_rate"], 0.0)
        self.assertIsNone(ghost["last_sent_at"])

        daily = payload["daily"]
        self.assertEqual(len(daily), 7)
        self.assertEqual(daily[-1]["date"], d0)
        self.assertTrue(
            [day["date"] for day in daily] == sorted(day["date"] for day in daily)
        )
        by_date = {day["date"]: day for day in daily}
        self.assertEqual(
            by_date[d0], {"date": d0, "total": 4, "sent": 1, "failed": 2, "pending": 1}
        )
        self.assertEqual(
            by_date[d1], {"date": d1, "total": 2, "sent": 1, "failed": 1, "pending": 0}
        )
        self.assertEqual(
            by_date[d2], {"date": d2, "total": 2, "sent": 0, "failed": 2, "pending": 0}
        )
        self.assertEqual(sum(day["total"] for day in daily), 8)
        self.assertNotIn(d8, by_date)

        self.assertEqual(
            payload["errors"],
            [
                {"error": "timeout", "count": 2},
                {"error": "未知错误", "count": 2},
                {"error": "boom", "count": 1},
            ],
        )

        recent = payload["recent_failures"]
        self.assertEqual(len(recent), 5)
        self.assertEqual(
            [row["id"] for row in recent],
            [fail_d0_boom, fail_d0_timeout, fail_d1, fail_d2_none, fail_d2_blank],
        )
        first = recent[0]
        self.assertEqual(first["provider_id"], "ghost")
        self.assertEqual(first["provider_name"], "ghost")
        self.assertEqual(first["target_identity"], "lark:GroupMessage:oc_g")
        self.assertEqual(first["scheduled_date"], d0)
        self.assertEqual(first["error"], "boom")
        self.assertEqual(first["attempts"], 3)

        # 纯函数直接调用（today 支持 datetime）结果一致
        direct = insights.overview_stats(
            self.plugin.db,
            self.plugin.registry,
            days=7,
            today=datetime.combine(today, time(12, 0)),
        )
        self.assertEqual(direct["totals"], payload["totals"])
        self.assertEqual(direct["daily"], payload["daily"])

    # ---------------- 6. 真实调度链路 ----------------

    async def test_schedule_tick_then_logs_stats_and_subscriptions(self):
        sent = self._attach_sender()
        sub = self._add_subscription(GROUP_UMO, display_name="定时群")
        self._add_item(
            sub,
            {"topics": ["公告"], "detail": False},
            frequency="daily",
            time_hhmm="10:30",
        )
        today = datetime.now().date()
        tick_time = datetime.combine(today, time(10, 30, 10))
        summary = await self.plugin.scheduler.tick(now=tick_time)
        self.assertEqual(summary.get("sent"), 1, summary)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], GROUP_UMO)
        logs = [dict(row) for row in self.plugin.db.query("SELECT * FROM delivery_log")]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["status"], "sent")
        self.assertEqual(logs[0]["scheduled_date"], today.isoformat())

        web_api.request.query = {"search": "oc_1"}
        resp = await self.plugin._web_delivery_logs()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["total"], 1)
        entry = payload["logs"][0]
        self.assertEqual(entry["status"], "sent")
        self.assertEqual(entry["status_label"], "成功")
        self.assertEqual(entry["provider_name"], "测试订阅源")
        self.assertEqual(entry["umo"], GROUP_UMO)
        self.assertEqual(entry["scheduled_date"], today.isoformat())
        self.assertTrue(entry["params_text"])
        self.assertIn("主题：公告", entry["params_text"])
        self.assertTrue(entry["content_text"])
        self.assertIn("测试消息", entry["content_text"])
        collapsed = " ".join(entry["content_text"].split())
        expected_preview = collapsed[:80] + "…" if len(collapsed) > 80 else collapsed
        self.assertEqual(entry["content_preview"], expected_preview)
        self.assertNotIn("\n", entry["content_preview"])
        self.assertFalse(entry["has_image"])
        self.assertEqual(entry["content_image"], "")
        self.assertNotIn("content_image_path", entry)

        web_api.request.query = {}
        resp = await self.plugin._web_stats_overview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["totals"]["deliveries"], 1)
        self.assertEqual(payload["totals"]["sent"], 1)
        self.assertEqual(payload["totals"]["failed"], 0)
        self.assertEqual(payload["totals"]["pending"], 0)
        self.assertEqual(payload["totals"]["success_rate"], 100.0)
        self.assertEqual(payload["totals"]["today"], 1)
        self.assertEqual(payload["totals"]["today_sent"], 1)
        self.assertEqual(payload["totals"]["today_failed"], 0)
        self.assertEqual(
            payload["subscriptions"],
            {
                "subscriptions": 1,
                "items": 1,
                "active_items": 1,
                "paused_items": 0,
                "cancelled_items": 0,
            },
        )
        self.assertEqual(len(payload["providers"]), 1)
        prov = payload["providers"][0]
        self.assertEqual(prov["provider_id"], "demo")
        self.assertEqual(prov["name"], "测试订阅源")
        self.assertEqual(prov["total"], 1)
        self.assertEqual(prov["sent"], 1)
        self.assertEqual(prov["success_rate"], 100.0)
        self.assertIsNotNone(prov["last_sent_at"])
        self.assertEqual(payload["daily"][-1]["date"], today.isoformat())
        self.assertEqual(payload["daily"][-1]["sent"], 1)

        web_api.request.query = {}
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(len(payload["subscriptions"]), 1)
        sub_payload = payload["subscriptions"][0]
        self.assertEqual(sub_payload["item_count"], 1)
        self.assertEqual(sub_payload["active_item_count"], 1)
        last_delivery = sub_payload["items"][0]["last_delivery"]
        self.assertEqual(last_delivery["status"], "sent")
        self.assertEqual(last_delivery["scheduled_date"], today.isoformat())
        self.assertIsNotNone(last_delivery["sent_at"])


class _EventFakeProvider:
    id = "eventsrc"
    name = "事件源"
    description = "事件驱动测试源"
    events = ["release"]
    params = [
        ParamSpec(name="topic", label="主题", type="text", default="默认", required=True)
    ]


class _StrictFakeProvider:
    id = "strict"
    name = "严格源"
    description = ""
    events = []
    params = [ParamSpec(name="topic", label="主题", type="text", default="", required=True)]


class _FakeSchedule:
    def __init__(self):
        self.frequency = "weekly"
        self.time_hhmm = "07:30"
        self.weekdays = [2, 4]


class _FakeEventProvider(_EventFakeProvider):
    id = "fake"
    name = "事件源"
    description = "事件驱动测试源"
    params = [
        ParamSpec(
            name="mode",
            label="模式",
            type="select",
            options=[{"label": "简洁", "value": "simple"}, "详细"],
            default="simple",
            required=True,
            hint="模式提示",
        ),
        ParamSpec(
            name="flag",
            label="开关",
            type="bool",
            options=[
                {"label": "开启", "value": True},
                {"label": "关闭", "value": False},
            ],
            default=False,
            required=False,
        ),
        ParamSpec(name="kw", label="关键字", type="text", default="", required=False),
    ]
    default_schedule = _FakeSchedule()
    events = ["release", "alert"]


class ItemConfigHelperTest(unittest.TestCase):
    def test_provider_schema_exposes_multiselect_and_groups(self):
        from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider
        from astrbot_plugin_push_hub.providers.oil_price.params import PROVINCE_GROUPS

        payload = insights.build_provider_schema(OilPriceProvider())
        by_name = {entry["name"]: entry for entry in payload["params"]}
        self.assertEqual(by_name["kind"]["type"], "multiselect")
        self.assertEqual(by_name["province"]["type"], "multiselect")
        self.assertEqual(by_name["kind"]["default"], ["regular"])
        self.assertEqual(by_name["province"]["default"], ["江苏"])
        self.assertNotIn("groups", by_name["kind"])
        self.assertEqual(
            by_name["province"]["groups"],
            {name: list(items) for name, items in PROVINCE_GROUPS.items()},
        )
        self.assertNotIn("groups", by_name["fuels"])
        for entry in payload["params"]:
            self.assertNotIn("subscribe_multi", entry)

    def test_provider_schema_options_events_and_frequency(self):
        payload = insights.build_provider_schema(_FakeEventProvider())
        self.assertEqual(
            payload,
            {
                "id": "fake",
                "name": "事件源",
                "description": "事件驱动测试源",
                "params": [
                    {
                        "name": "mode",
                        "label": "模式",
                        "type": "select",
                        "options": [
                            {"label": "简洁", "value": "simple"},
                            {"label": "详细", "value": "详细"},
                        ],
                        "default": "simple",
                        "required": True,
                        "hint": "模式提示",
                    },
                    {
                        "name": "flag",
                        "label": "开关",
                        "type": "bool",
                        "options": [
                            {"label": "开启", "value": True},
                            {"label": "关闭", "value": False},
                        ],
                        "default": False,
                        "required": False,
                        "hint": "",
                    },
                    {
                        "name": "kw",
                        "label": "关键字",
                        "type": "text",
                        "options": [],
                        "default": "",
                        "required": False,
                        "hint": "",
                    },
                ],
                "default_schedule": {
                    "frequency": "weekly",
                    "time_hhmm": "07:30",
                    "weekdays": [2, 4],
                },
                "events": ["release", "alert"],
                "frequency_options": [
                    {"label": "每天", "value": "daily"},
                    {"label": "每周", "value": "weekly"},
                    {"label": "仅事件触发", "value": "event"},
                    {"label": "暂停", "value": "off"},
                ],
            },
        )

    def test_build_item_detail_labels_and_paused_states(self):
        item = SubscriptionItem(
            id=5,
            subscription_id=9,
            provider_id="fake",
            params={"mode": "simple", "flag": True, "kw": "abc"},
            frequency="event",
            weekdays=[1, 2],
            time_hhmm="07:30",
            enabled=True,
            visibility="self_only",
            owner_sender_id="u1",
            created_at="2026-12-17 09:00:00",
            updated_at="2026-12-17 09:00:00",
        )
        subscription = Subscription(
            id=9,
            identity="g:GroupMessage:1",
            umo="g:GroupMessage:1",
            scope="group",
            display_name="群",
            status="active",
        )
        prefs = type("Prefs", (), {"blocked_targets": ["g:GroupMessage:1"]})()
        detail = insights.build_item_detail(item, _FakeEventProvider(), subscription, prefs)
        self.assertEqual(
            detail["item"],
            {
                "id": 5,
                "subscription_id": 9,
                "provider_id": "fake",
                "provider_name": "事件源",
                "umo": "g:GroupMessage:1",
                "params": {"mode": "simple", "flag": True, "kw": "abc"},
                "params_text": "模式：简洁 ｜ 开关：是 ｜ 关键字：abc",
                "frequency": "event",
                "weekdays": [1, 2],
                "time_hhmm": "07:30",
                "schedule_text": "仅事件触发",
                "enabled": True,
                "paused": False,
                "visibility": "self_only",
                "visibility_label": "仅自己可见",
                "owner_sender_id": "u1",
                "cancelled": False,
                "cancelled_at": None,
                "created_at": "2026-12-17 09:00:00",
                "updated_at": "2026-12-17 09:00:00",
            },
        )
        self.assertEqual(
            detail["subscription"],
            {
                "id": 9,
                "umo": "g:GroupMessage:1",
                "identity": "g:GroupMessage:1",
                "scope": "group",
                "scope_label": "群聊",
                "display_name": "群",
                "status": "active",
                "status_label": "黑名单",
                "blocked": True,
            },
        )

        # 私聊暂停主体 + 暂停订阅项
        paused_item = SubscriptionItem(
            id=6,
            subscription_id=10,
            provider_id="fake",
            params={"mode": "simple", "flag": False, "kw": ""},
            frequency="off",
            weekdays=[],
            time_hhmm="07:30",
            enabled=False,
        )
        private_sub = Subscription(
            id=10,
            identity="p:FriendMessage:u1",
            umo="p:FriendMessage:u1",
            scope="private",
            status="paused",
        )
        paused = insights.build_item_detail(
            paused_item,
            _FakeEventProvider(),
            private_sub,
            type("Prefs", (), {"blocked_targets": []})(),
        )
        self.assertTrue(paused["item"]["paused"])
        self.assertFalse(paused["item"]["enabled"])
        self.assertEqual(paused["item"]["schedule_text"], "暂停")
        self.assertEqual(paused["subscription"]["scope"], "private")
        self.assertEqual(paused["subscription"]["scope_label"], "私聊")
        self.assertEqual(paused["subscription"]["status_label"], "已暂停")
        self.assertFalse(paused["subscription"]["blocked"])


class PaginateHelperTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(insights.paginate(0), (1, 20, 1))
        self.assertEqual(insights.paginate(5), (1, 20, 1))
        self.assertEqual(insights.paginate(20), (1, 20, 1))
        self.assertEqual(insights.paginate(21), (1, 20, 2))
        self.assertEqual(insights.paginate(5, 2, 2), (2, 2, 3))
        self.assertEqual(insights.paginate(5, 3, 2), (3, 2, 3))
        self.assertEqual(insights.paginate(5, page_size=2), (1, 2, 3))
        self.assertEqual(insights.paginate(5, default_size=10), (1, 10, 1))
        self.assertEqual(insights.paginate(11, default_size=10), (1, 10, 2))

    def test_invalid_values_fallback(self):
        self.assertEqual(insights.paginate(5, "abc", "xyz"), (1, 20, 1))
        self.assertEqual(insights.paginate(5, None, None, default_size=10), (1, 10, 1))
        self.assertEqual(insights.paginate(5, 0, 0), (1, 20, 1))
        self.assertEqual(insights.paginate(5, -3, -8), (1, 20, 1))
        self.assertEqual(insights.paginate(25, "bad", "bad", default_size=10), (1, 10, 3))
        self.assertEqual(insights.paginate(5, "2", "3"), (2, 3, 2))

    def test_clamp_max_size_and_out_of_range_page(self):
        self.assertEqual(insights.paginate(5, 1, 500), (1, 100, 1))
        self.assertEqual(insights.paginate(250, 1, 500), (1, 100, 3))
        self.assertEqual(insights.paginate(5, 99, 2), (99, 2, 3))
        self.assertEqual(insights.paginate(5, 1, 10, max_size=3), (1, 3, 2))

    def test_pages_at_least_one(self):
        self.assertEqual(insights.paginate(0, 1, 10), (1, 10, 1))
        self.assertEqual(insights.paginate(-5, 1, 10), (1, 10, 1))
        self.assertEqual(insights.paginate(0, 5, 10), (5, 10, 1))
