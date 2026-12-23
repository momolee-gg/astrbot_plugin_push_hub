import unittest
from types import SimpleNamespace

from astrbot.api.event import AstrMessageEvent
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.lark_probe import LarkGroupAdminProbe
from astrbot_plugin_push_hub.hub.models import Subscription
from astrbot_plugin_push_hub.hub.permissions import (
    ROLE_GROUP_ADMIN,
    ROLE_MEMBER,
    ROLE_NONE,
    Actor,
    PermissionGuard,
    check_can_subscribe,
    check_item_limit,
    check_manage_item,
    check_manage_subscription,
    check_query_allowed,
    is_blocked,
    probe_group_admin,
    resolve_role,
    scope_from_umo,
)
from astrbot_plugin_push_hub.hub.subscription import (
    active_items_for_actor,
    query_allowed,
)


class FakeProbe:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc

    async def is_group_admin(self, event):
        if self.exc is not None:
            raise self.exc
        return self.result


class PermissionMatrixTest(unittest.TestCase):
    def setUp(self):
        self.prefs = Prefs(
            {
                "hub": {
                    "blocked_targets": ["bad:GroupMessage:9"],
                    "group_member_subscribe": "off",
                    "max_items_per_target": 2,
                }
            }
        )

    def test_roles(self):
        private_user = Actor(umo="x", scope="private")
        self.assertEqual(resolve_role(private_user), ROLE_MEMBER)
        group_admin = Actor(umo="g", scope="group", is_platform_group_admin=True)
        self.assertEqual(resolve_role(group_admin), ROLE_GROUP_ADMIN)
        member = Actor(umo="g", scope="group")
        self.assertEqual(resolve_role(member), ROLE_MEMBER)
        unavailable = Actor(
            umo="g",
            scope="group",
            is_platform_group_admin=True,
            group_probe_unavailable=True,
        )
        self.assertEqual(resolve_role(unavailable), ROLE_MEMBER)
        self.assertEqual(resolve_role(Actor(umo="x", scope="channel")), ROLE_NONE)

    def test_blocked(self):
        self.assertTrue(is_blocked("bad:GroupMessage:9", self.prefs))
        actor = Actor(umo="bad:GroupMessage:9", scope="group", is_platform_group_admin=True)
        decision = check_can_subscribe(actor, self.prefs)
        self.assertFalse(decision.allowed)
        self.assertIn("黑名单", decision.reason)

    def test_group_admin_allowed(self):
        actor = Actor(umo="g1", scope="group", is_platform_group_admin=True)
        decision = check_can_subscribe(actor, self.prefs)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.role, ROLE_GROUP_ADMIN)

    def test_group_probe_unavailable_denies_subscribe_and_manage(self):
        prefs = Prefs({"hub": {"group_member_subscribe": "allow"}})
        actor = Actor(
            umo="g1",
            sender_id="u1",
            scope="group",
            is_platform_group_admin=True,
            group_probe_unavailable=True,
        )
        decision = check_can_subscribe(actor, prefs)
        self.assertFalse(decision.allowed)
        self.assertIn("私聊", decision.reason)
        sub = Subscription(identity="g1", umo="g1", scope="group")
        manage = check_manage_subscription(actor, sub, prefs)
        self.assertFalse(manage.allowed)
        self.assertIn("私聊", manage.reason)

    def test_group_member_denied_by_default(self):
        actor = Actor(umo="g1", sender_id="u1", scope="group")
        decision = check_can_subscribe(actor, self.prefs)
        self.assertFalse(decision.allowed)
        self.assertIn("仅群管理员", decision.reason)
        self.assertFalse(decision.self_only)

    def test_group_member_allowed_when_configured(self):
        prefs = Prefs({"hub": {"group_member_subscribe": "allow"}})
        actor = Actor(umo="g1", sender_id="u1", scope="group")
        decision = check_can_subscribe(actor, prefs)
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.self_only)
        self.assertEqual(decision.role, ROLE_MEMBER)

    def test_private_self_allowed(self):
        actor = Actor(umo="p:PrivateMessage:1", scope="private")
        decision = check_can_subscribe(actor, self.prefs)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.role, ROLE_MEMBER)

    def test_manage_private_own_only(self):
        own = Subscription(identity="p1", umo="p1", scope="private")
        other = Subscription(identity="p2", umo="p2", scope="private")
        actor = Actor(umo="p1", scope="private")
        self.assertTrue(check_manage_subscription(actor, own, self.prefs).allowed)
        self.assertFalse(check_manage_subscription(actor, other, self.prefs).allowed)

    def test_manage_group_only_group_admin(self):
        sub = Subscription(identity="g1", umo="g1", scope="group")
        member = Actor(umo="g1", sender_id="u1", scope="group")
        admin = Actor(umo="g1", sender_id="u1", scope="group", is_platform_group_admin=True)
        private_user = Actor(umo="p:PrivateMessage:1", scope="private")
        self.assertFalse(check_manage_subscription(member, sub, self.prefs).allowed)
        self.assertTrue(check_manage_subscription(admin, sub, self.prefs).allowed)
        self.assertFalse(check_manage_subscription(private_user, sub, self.prefs).allowed)

    def test_manage_group_admin_only_own_group(self):
        sub = Subscription(identity="g1", umo="g1", scope="group")
        admin = Actor(umo="g1", sender_id="u1", scope="group", is_platform_group_admin=True)
        self.assertTrue(check_manage_subscription(admin, sub, self.prefs).allowed)
        cross_admin = Actor(
            umo="g2", sender_id="u9", scope="group", is_platform_group_admin=True
        )
        decision = check_manage_subscription(cross_admin, sub, self.prefs)
        self.assertFalse(decision.allowed)
        self.assertIn("本群", decision.reason)
        missing_umo = Subscription(identity="g1", umo=None, scope="group")
        self.assertFalse(check_manage_subscription(admin, missing_umo, self.prefs).allowed)

    def test_manage_unknown_scope(self):
        sub = Subscription(identity="x", umo="x", scope="channel")
        actor = Actor(umo="x", scope="private")
        decision = check_manage_subscription(actor, sub, self.prefs)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.role, ROLE_NONE)

    def test_item_limit(self):
        self.assertTrue(check_item_limit(1, self.prefs).allowed)
        denied = check_item_limit(2, self.prefs)
        self.assertFalse(denied.allowed)
        self.assertIn("上限", denied.reason)
        self.assertTrue(check_item_limit(2, self.prefs, delta=0).allowed)

    def test_scope_from_umo(self):
        self.assertEqual(scope_from_umo("aiocqhttp:GroupMessage:1"), "group")
        self.assertEqual(scope_from_umo("aiocqhttp:FriendMessage:1"), "private")
        self.assertEqual(scope_from_umo("aiocqhttp:groupmessage:1"), "group")
        self.assertEqual(scope_from_umo("aiocqhttp:GROUPMESSAGE:1"), "group")
        self.assertEqual(scope_from_umo(""), "private")


class CheckManageItemTest(unittest.TestCase):
    def test_missing_actor_is_denied_with_role_none(self):
        prefs = Prefs({})
        subscription = SimpleNamespace(
            scope="group", umo="g:GroupMessage:1", identity="g:GroupMessage:1"
        )
        item = SimpleNamespace(visibility="group", owner_sender_id=None)
        decision = check_manage_item(None, subscription, item, prefs)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.role, ROLE_NONE)

    def test_member_self_only_and_blocked_rules(self):
        prefs = Prefs({"hub": {"group_member_subscribe": "allow"}})
        subscription = SimpleNamespace(
            scope="group", umo="g:GroupMessage:1", identity="g:GroupMessage:1"
        )
        item = SimpleNamespace(visibility="self_only", owner_sender_id="u1")
        member = Actor(umo="g:GroupMessage:1", sender_id="u1", scope="group")
        self.assertTrue(check_manage_item(member, subscription, item, prefs).allowed)
        other = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.assertFalse(check_manage_item(other, subscription, item, prefs).allowed)
        blocked = Prefs({"hub": {"blocked_targets": ["g:GroupMessage:1"]}})
        denied = check_manage_item(member, subscription, item, blocked)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.role, ROLE_NONE)


class QueryGateTest(unittest.TestCase):
    def setUp(self):
        self.prefs = Prefs(
            {
                "hub": {
                    "blocked_targets": ["bad:GroupMessage:9"],
                    "group_member_subscribe": "off",
                }
            }
        )
        self.member = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.admin = Actor(
            umo="g:GroupMessage:1",
            sender_id="u1",
            scope="group",
            is_platform_group_admin=True,
        )
        self.private = Actor(umo="p:PrivateMessage:1", sender_id="u1", scope="private")

    def test_blocked_first(self):
        blocked = Actor(
            umo="bad:GroupMessage:9",
            scope="group",
            is_platform_group_admin=True,
        )
        decision = check_query_allowed(blocked, self.prefs, provider_enabled=False)
        self.assertFalse(decision.allowed)
        self.assertIn("黑名单", decision.reason)

    def test_provider_disabled_blocks_everyone(self):
        for actor in (self.admin, self.member, self.private):
            decision = check_query_allowed(
                actor,
                self.prefs,
                provider_enabled=False,
                group_subscribed=True,
                private_subscribed=True,
            )
            self.assertFalse(decision.allowed)
            self.assertIn("未启用", decision.reason)

    def test_requires_subscription_false(self):
        decision = check_query_allowed(self.member, self.prefs, requires_subscription=False)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.role, ROLE_MEMBER)
        blocked = Actor(umo="bad:GroupMessage:9", scope="group")
        self.assertFalse(
            check_query_allowed(blocked, self.prefs, requires_subscription=False).allowed
        )

    def test_group_admin_exempt(self):
        decision = check_query_allowed(self.admin, self.prefs)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.role, ROLE_GROUP_ADMIN)

    def test_probe_unavailable_admin_not_exempt(self):
        actor = Actor(
            umo="g:GroupMessage:1",
            sender_id="u1",
            scope="group",
            is_platform_group_admin=True,
            group_probe_unavailable=True,
        )
        decision = check_query_allowed(actor, self.prefs)
        self.assertFalse(decision.allowed)
        self.assertIn("本群尚未订阅该内容", decision.reason)
        allowed = check_query_allowed(actor, self.prefs, group_subscribed=True)
        self.assertTrue(allowed.allowed)

    def test_group_member_needs_group_or_self_subscription(self):
        denied = check_query_allowed(self.member, self.prefs)
        self.assertFalse(denied.allowed)
        self.assertIn("请联系群管理员订阅", denied.reason)
        self.assertTrue(
            check_query_allowed(self.member, self.prefs, group_subscribed=True).allowed
        )
        self.assertTrue(
            check_query_allowed(self.member, self.prefs, self_subscribed=True).allowed
        )
        no_sender = Actor(umo="g:GroupMessage:1", sender_id="", scope="group")
        self.assertFalse(
            check_query_allowed(no_sender, self.prefs, self_subscribed=True).allowed
        )

    def test_private_needs_subscription(self):
        denied = check_query_allowed(self.private, self.prefs)
        self.assertFalse(denied.allowed)
        self.assertIn("先私聊机器人订阅", denied.reason)
        self.assertTrue(
            check_query_allowed(self.private, self.prefs, private_subscribed=True).allowed
        )
        # 群级订阅不会放行私聊
        self.assertFalse(
            check_query_allowed(
                self.private, self.prefs, group_subscribed=True, self_subscribed=True
            ).allowed
        )


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_probe_group_admin(self):
        self.assertEqual(await probe_group_admin(None, None), (False, True))
        self.assertEqual(await probe_group_admin(FakeProbe(True), None), (True, False))
        self.assertEqual(await probe_group_admin(FakeProbe(False), None), (False, False))
        self.assertEqual(await probe_group_admin(FakeProbe(None), None), (False, True))
        failing = FakeProbe(exc=RuntimeError("no api"))
        self.assertEqual(await probe_group_admin(failing, None), (False, True))

    async def test_guard_actor_from_event(self):
        event = AstrMessageEvent(
            text="/订阅",
            umo="telegram:GroupMessage:-100",
            sender_id="42",
        )
        guard = PermissionGuard(Prefs({}), probe=FakeProbe(True))
        actor, fallback = await guard.actor_from_event(event)
        self.assertEqual(actor.umo, "telegram:GroupMessage:-100")
        self.assertEqual(actor.sender_id, "42")
        self.assertEqual(actor.scope, "group")
        self.assertTrue(actor.is_platform_group_admin)
        self.assertFalse(fallback)
        self.assertFalse(actor.group_probe_unavailable)
        self.assertEqual(guard.role(actor), ROLE_GROUP_ADMIN)
        self.assertTrue(guard.can_query(actor, requires_subscription=True).allowed)

        guard_fallback = PermissionGuard(Prefs({}), probe=FakeProbe(None))
        actor2, fallback2 = await guard_fallback.actor_from_event(event)
        self.assertFalse(actor2.is_platform_group_admin)
        self.assertTrue(actor2.group_probe_unavailable)
        self.assertTrue(fallback2)
        self.assertEqual(guard_fallback.role(actor2), ROLE_MEMBER)
        self.assertFalse(guard_fallback.can_subscribe(actor2).allowed)
        self.assertFalse(
            guard_fallback.can_query(actor2, requires_subscription=True).allowed
        )

    async def test_private_event_skips_probe(self):
        event = AstrMessageEvent(
            text="/订阅",
            umo="telegram:FriendMessage:7",
            sender_id="7",
        )
        guard = PermissionGuard(Prefs({}), probe=None)
        actor, unavailable = await guard.actor_from_event(event)
        self.assertEqual(actor.scope, "private")
        self.assertFalse(actor.group_probe_unavailable)
        self.assertFalse(unavailable)
        self.assertEqual(guard.role(actor), ROLE_MEMBER)
        self.assertTrue(guard.can_subscribe(actor).allowed)


def _lark_group_event(
    sender_id="ou_user",
    *,
    owner="ou_owner",
    admins=None,
    platform="lark",
    umo="lark:GroupMessage:oc_group",
):
    event = AstrMessageEvent(text="/订阅", umo=umo, sender_id=sender_id, platform=platform)
    event.message_obj = SimpleNamespace(
        group=SimpleNamespace(group_owner=owner, group_admins=list(admins or []))
    )
    return event


class LarkGroupAdminProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_owner_admin_member(self):
        probe = LarkGroupAdminProbe()
        self.assertIs(
            await probe.is_group_admin(
                _lark_group_event("ou_owner", owner="ou_owner", admins=["ou_admin"])
            ),
            True,
        )
        self.assertIs(
            await probe.is_group_admin(
                _lark_group_event("ou_admin", owner="ou_owner", admins=["ou_admin"])
            ),
            True,
        )
        self.assertIs(
            await probe.is_group_admin(
                _lark_group_event("ou_member", owner="ou_owner", admins=["ou_admin"])
            ),
            False,
        )

    async def test_group_ids_from_dict_or_object(self):
        probe = LarkGroupAdminProbe()
        owner = SimpleNamespace(open_id="ou_owner")
        admin_dict = {"open_id": "ou_admin"}
        event = _lark_group_event("ou_admin", owner=owner, admins=[admin_dict])
        self.assertIs(await probe.is_group_admin(event), True)
        owner_event = _lark_group_event("ou_owner", owner=owner, admins=[admin_dict])
        self.assertIs(await probe.is_group_admin(owner_event), True)
        member_event = _lark_group_event("ou_member", owner=owner, admins=[admin_dict])
        self.assertIs(await probe.is_group_admin(member_event), False)

    async def test_falls_back_to_event_get_group(self):
        # 按钮回调等事件不带群信息：应改用事件自带的 get_group() 按需查询
        probe = LarkGroupAdminProbe()
        event = _lark_group_event("ou_owner", owner=None, admins=[])

        async def _get_group():
            return SimpleNamespace(group_owner="ou_owner", group_admins=[])

        event.get_group = _get_group
        self.assertIs(await probe.is_group_admin(event), True)

        member = _lark_group_event("ou_member", owner=None, admins=[])

        async def _get_group_member():
            return SimpleNamespace(group_owner="ou_owner", group_admins=["ou_admin"])

        member.get_group = _get_group_member
        self.assertIs(await probe.is_group_admin(member), False)

    async def test_fallback_failure_returns_none(self):
        probe = LarkGroupAdminProbe()
        event = _lark_group_event("ou_owner", owner=None, admins=[])

        async def _boom():
            raise RuntimeError("api down")

        event.get_group = _boom
        self.assertIsNone(await probe.is_group_admin(event))

        empty = _lark_group_event("ou_owner", owner=None, admins=[])

        async def _empty_group():
            return SimpleNamespace(group_owner=None, group_admins=[])

        empty.get_group = _empty_group
        self.assertIsNone(await probe.is_group_admin(empty))

    async def test_empty_group_fields_returns_none(self):
        probe = LarkGroupAdminProbe()
        self.assertIsNone(
            await probe.is_group_admin(_lark_group_event("ou_owner", owner=None, admins=[]))
        )
        self.assertIsNone(
            await probe.is_group_admin(_lark_group_event("ou_owner", owner="", admins=None))
        )
        # 仅群主字段有值 / 仅管理员列表有值时仍可判定
        self.assertIs(
            await probe.is_group_admin(
                _lark_group_event("ou_owner", owner="ou_owner", admins=None)
            ),
            True,
        )
        self.assertIs(
            await probe.is_group_admin(
                _lark_group_event("ou_admin", owner=None, admins=["ou_admin"])
            ),
            True,
        )

    async def test_non_lark_platform_returns_none(self):
        probe = LarkGroupAdminProbe()
        event = _lark_group_event(
            "ou_owner", owner="ou_owner", admins=["ou_admin"], platform="telegram"
        )
        self.assertIsNone(await probe.is_group_admin(event))
        self.assertIsNone(
            await probe.is_group_admin(
                _lark_group_event("ou_owner", owner="ou_owner", platform="")
            )
        )

    async def test_missing_message_obj_or_group_returns_none(self):
        probe = LarkGroupAdminProbe()
        no_message_obj = AstrMessageEvent(
            text="/订阅",
            umo="lark:GroupMessage:oc_group",
            sender_id="ou_owner",
            platform="lark",
        )
        self.assertIsNone(await probe.is_group_admin(no_message_obj))
        no_group = AstrMessageEvent(
            text="/订阅",
            umo="lark:GroupMessage:oc_group",
            sender_id="ou_owner",
            platform="lark",
        )
        no_group.message_obj = SimpleNamespace()
        self.assertIsNone(await probe.is_group_admin(no_group))
        none_group = AstrMessageEvent(
            text="/订阅",
            umo="lark:GroupMessage:oc_group",
            sender_id="ou_owner",
            platform="lark",
        )
        none_group.message_obj = SimpleNamespace(group=None)
        self.assertIsNone(await probe.is_group_admin(none_group))

    async def test_internal_exception_returns_none(self):
        probe = LarkGroupAdminProbe()

        class BrokenEvent:
            message_obj = SimpleNamespace(
                group=SimpleNamespace(group_owner="ou_owner", group_admins=[])
            )

            def get_platform_name(self):
                raise RuntimeError("boom")

        self.assertIsNone(await probe.is_group_admin(BrokenEvent()))

        broken_admins = _lark_group_event("ou_owner", owner="ou_owner", admins=[])
        broken_admins.message_obj.group.group_admins = 123
        self.assertIsNone(await probe.is_group_admin(broken_admins))

        broken_sender = _lark_group_event("ou_owner", owner="ou_owner")

        def raise_sender():
            raise RuntimeError("no sender")

        broken_sender.get_sender_id = raise_sender
        self.assertIsNone(await probe.is_group_admin(broken_sender))

    async def test_guard_with_lark_probe_group_flow(self):
        guard = PermissionGuard(Prefs({}), probe=LarkGroupAdminProbe())
        owner = _lark_group_event("ou_owner", owner="ou_owner", admins=["ou_admin"])
        actor, unavailable = await guard.actor_from_event(owner)
        self.assertFalse(unavailable)
        self.assertTrue(actor.is_platform_group_admin)
        self.assertEqual(guard.role(actor), ROLE_GROUP_ADMIN)
        self.assertTrue(guard.can_subscribe(actor).allowed)

        admin = _lark_group_event("ou_admin", owner="ou_owner", admins=["ou_admin"])
        actor2, unavailable2 = await guard.actor_from_event(admin)
        self.assertFalse(unavailable2)
        self.assertTrue(actor2.is_platform_group_admin)

        member = _lark_group_event("ou_member", owner="ou_owner", admins=["ou_admin"])
        actor3, unavailable3 = await guard.actor_from_event(member)
        self.assertFalse(unavailable3)
        self.assertFalse(actor3.is_platform_group_admin)
        denied = guard.can_subscribe(actor3)
        self.assertFalse(denied.allowed)
        self.assertIn("仅群管理员", denied.reason)

        empty = _lark_group_event("ou_owner", owner=None, admins=[])
        actor4, unavailable4 = await guard.actor_from_event(empty)
        self.assertTrue(unavailable4)
        self.assertTrue(actor4.group_probe_unavailable)
        denied4 = guard.can_subscribe(actor4)
        self.assertFalse(denied4.allowed)
        self.assertIn("无法识别群管理员", denied4.reason)


class QueryAllowedDbTest(unittest.TestCase):
    def setUp(self):
        self.prefs = Prefs({})
        self.db = Database(":memory:").connect()
        self.db.migrate()
        self.conn = self.db.connection

    def tearDown(self):
        self.db.close()

    def _add_sub(self, identity: str, umo: str, scope: str, status: str = "active") -> int:
        cur = self.conn.execute(
            "INSERT INTO subscriptions "
            "(target_kind, identity, umo, scope, status, created_at, updated_at) "
            "VALUES ('umo', ?, ?, ?, ?, 't', 't')",
            (identity, umo, scope, status),
        )
        return int(cur.lastrowid)

    def _add_item(
        self,
        sub_id: int,
        provider_id: str,
        params_key: str,
        *,
        visibility: str = "group",
        owner_sender_id: str | None = None,
        enabled: int = 1,
        frequency: str = "daily",
        params_json: str = "{}",
        cancelled_at: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO subscription_items "
            "(subscription_id, provider_id, params_key, params_json, enabled, "
            "visibility, owner_sender_id, frequency, cancelled_at, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 't', 't')",
            (
                sub_id,
                provider_id,
                params_key,
                params_json,
                enabled,
                visibility,
                owner_sender_id,
                frequency,
                cancelled_at,
            ),
        )
        return int(cur.lastrowid)

    def test_private_subscription(self):
        sub_id = self._add_sub("p:PrivateMessage:1", "p:PrivateMessage:1", "private")
        self._add_item(sub_id, "demo", "k")
        actor = Actor(umo="p:PrivateMessage:1", sender_id="u1", scope="private")
        self.assertTrue(query_allowed(self.conn, actor, self.prefs, "demo").allowed)
        other = Actor(umo="p:PrivateMessage:2", sender_id="u1", scope="private")
        self.assertFalse(query_allowed(self.conn, other, self.prefs, "demo").allowed)
        self.assertFalse(query_allowed(self.conn, actor, self.prefs, "other").allowed)
        self.assertFalse(
            query_allowed(
                self.conn, actor, self.prefs, "demo", provider_enabled=False
            ).allowed
        )
        self.assertTrue(
            query_allowed(
                self.conn, other, self.prefs, "demo", requires_subscription=False
            ).allowed
        )

    def test_group_level_subscription_and_unavailable_probe(self):
        sub_id = self._add_sub("g:GroupMessage:1", "g:GroupMessage:1", "group")
        self._add_item(sub_id, "demo", "k", visibility="group")
        member = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.assertTrue(query_allowed(self.conn, member, self.prefs, "demo").allowed)
        unavailable = Actor(
            umo="g:GroupMessage:1",
            sender_id="u1",
            scope="group",
            is_platform_group_admin=True,
            group_probe_unavailable=True,
        )
        self.assertTrue(query_allowed(self.conn, unavailable, self.prefs, "demo").allowed)
        admin = Actor(
            umo="g:GroupMessage:1",
            sender_id="u1",
            scope="group",
            is_platform_group_admin=True,
        )
        self.assertTrue(query_allowed(self.conn, admin, self.prefs, "other").allowed)

    def test_self_only_unlocks_owner_only(self):
        sub_id = self._add_sub("g:GroupMessage:1", "g:GroupMessage:1", "group")
        self._add_item(
            sub_id,
            "demo",
            "k",
            visibility="self_only",
            owner_sender_id="u1",
        )
        owner = Actor(umo="g:GroupMessage:1", sender_id="u1", scope="group")
        other = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.assertTrue(query_allowed(self.conn, owner, self.prefs, "demo").allowed)
        denied = query_allowed(self.conn, other, self.prefs, "demo")
        self.assertFalse(denied.allowed)
        self.assertIn("请联系群管理员订阅", denied.reason)
        # 持 self_only 项的群管仍可用；其他群管不受影响
        admin = Actor(
            umo="g:GroupMessage:1",
            sender_id="u3",
            scope="group",
            is_platform_group_admin=True,
        )
        self.assertTrue(query_allowed(self.conn, admin, self.prefs, "demo").allowed)

    def test_disabled_item_or_paused_subscription(self):
        sub_id = self._add_sub("g:GroupMessage:1", "g:GroupMessage:1", "group")
        self._add_item(sub_id, "demo", "k1", enabled=0)
        member = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.assertFalse(query_allowed(self.conn, member, self.prefs, "demo").allowed)
        paused = self._add_sub(
            "g:GroupMessage:2", "g:GroupMessage:2", "group", status="paused"
        )
        self._add_item(paused, "demo", "k")
        actor2 = Actor(umo="g:GroupMessage:2", sender_id="u2", scope="group")
        self.assertFalse(query_allowed(self.conn, actor2, self.prefs, "demo").allowed)

    def test_frequency_off_item_is_not_effective(self):
        # 群级生效项：frequency 正常值放行，off 不放行
        sub_id = self._add_sub("g:GroupMessage:1", "g:GroupMessage:1", "group")
        self._add_item(sub_id, "demo", "k_off", visibility="group", frequency="off")
        member = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.assertFalse(query_allowed(self.conn, member, self.prefs, "demo").allowed)
        self._add_item(sub_id, "demo", "k_weekly", visibility="group", frequency="weekly")
        self.assertTrue(query_allowed(self.conn, member, self.prefs, "demo").allowed)

        # self_only 项同样要求 frequency != off
        sub2 = self._add_sub("g:GroupMessage:2", "g:GroupMessage:2", "group")
        self._add_item(
            sub2,
            "demo",
            "k_self_off",
            visibility="self_only",
            owner_sender_id="u1",
            frequency="off",
        )
        owner = Actor(umo="g:GroupMessage:2", sender_id="u1", scope="group")
        self.assertFalse(query_allowed(self.conn, owner, self.prefs, "demo").allowed)
        self._add_item(
            sub2,
            "demo",
            "k_self_daily",
            visibility="self_only",
            owner_sender_id="u1",
            frequency="daily",
        )
        self.assertTrue(query_allowed(self.conn, owner, self.prefs, "demo").allowed)

        # 私聊项：off 不放行，正常值放行
        private_off = self._add_sub("p:PrivateMessage:9", "p:PrivateMessage:9", "private")
        self._add_item(
            private_off, "demo", "k_priv_off", visibility="group", frequency="off"
        )
        private_actor = Actor(umo="p:PrivateMessage:9", sender_id="u9", scope="private")
        self.assertFalse(
            query_allowed(self.conn, private_actor, self.prefs, "demo").allowed
        )
        self._add_item(
            private_off, "demo", "k_priv_daily", visibility="group", frequency="daily"
        )
        self.assertTrue(query_allowed(self.conn, private_actor, self.prefs, "demo").allowed)

    def test_active_items_for_actor_filters_and_orders(self):
        umo = "g:GroupMessage:1"
        sub = self._add_sub(umo, umo, "group")
        group_item = self._add_item(
            sub,
            "demo",
            "k_group",
            visibility="group",
            params_json=(
                '{"province": ["江苏"], "fuels": ["92", "95", "98", "0"], '
                '"show_forecast": true, "image": true}'
            ),
        )
        self_only = self._add_item(
            sub,
            "demo",
            "k_self",
            visibility="self_only",
            owner_sender_id="u1",
            params_json='{"province": ["浙江"]}',
        )
        # 以下均不生效 / 不可见
        self._add_item(sub, "demo", "k_disabled", enabled=0, params_json='{"a": 1}')
        self._add_item(sub, "demo", "k_off", frequency="off")
        self._add_item(sub, "demo", "k_cancelled", cancelled_at="t")
        self._add_item(sub, "other", "k_other_provider")
        self._add_item(
            sub,
            "demo",
            "k_other_owner",
            visibility="self_only",
            owner_sender_id="u_other",
        )
        paused = self._add_sub(
            "g:GroupMessage:2", "g:GroupMessage:2", "group", status="paused"
        )
        self._add_item(paused, "demo", "k_paused")
        other_sub = self._add_sub("g:GroupMessage:3", "g:GroupMessage:3", "group")
        self._add_item(other_sub, "demo", "k_other_umo")

        owner = Actor(umo=umo, sender_id="u1", scope="group")
        items = active_items_for_actor(self.conn, owner, "demo")
        self.assertEqual([item["id"] for item in items], [self_only, group_item])
        self.assertEqual(items[0]["visibility"], "self_only")
        self.assertEqual(items[0]["owner_sender_id"], "u1")
        self.assertEqual(items[0]["subscription_id"], sub)
        self.assertEqual(items[0]["frequency"], "daily")
        self.assertEqual(items[0]["params"], {"province": ["浙江"]})
        self.assertEqual(
            items[1]["params"],
            {
                "province": ["江苏"],
                "fuels": ["92", "95", "98", "0"],
                "show_forecast": True,
                "image": True,
            },
        )

        member = Actor(umo=umo, sender_id="u2", scope="group")
        self.assertEqual(
            [item["id"] for item in active_items_for_actor(self.conn, member, "demo")],
            [group_item],
        )

        # 私聊：按 scope='private' + umo 匹配，不串群
        p_umo = "p:PrivateMessage:1"
        p_sub = self._add_sub(p_umo, p_umo, "private")
        p_item = self._add_item(
            p_sub, "demo", "k_private", params_json='{"province": "江苏"}'
        )
        private_actor = Actor(umo=p_umo, sender_id="u9", scope="private")
        priv = active_items_for_actor(self.conn, private_actor, "demo")
        self.assertEqual([item["id"] for item in priv], [p_item])
        self.assertEqual(priv[0]["params"], {"province": "江苏"})
        self.assertNotIn(
            p_item,
            [item["id"] for item in active_items_for_actor(self.conn, owner, "demo")],
        )

        # 非法 params_json 容错为 {}；actor / conn 缺失返回 []
        bad_owner = Actor(umo=umo, sender_id="u3", scope="group")
        self._add_item(
            sub,
            "demo",
            "k_bad_self",
            visibility="self_only",
            owner_sender_id="u3",
            params_json="{bad",
        )
        bad_items = active_items_for_actor(self.conn, bad_owner, "demo")
        self.assertEqual(len(bad_items), 2)
        self.assertEqual(bad_items[0]["params"], {})
        self.assertEqual(bad_items[1]["id"], group_item)
        self.assertEqual(active_items_for_actor(None, owner, "demo"), [])
        self.assertEqual(active_items_for_actor(self.conn, None, "demo"), [])

    def test_group_and_self_only_can_coexist(self):
        sub_id = self._add_sub("g:GroupMessage:1", "g:GroupMessage:1", "group")
        self._add_item(sub_id, "demo", "k", visibility="group")
        self._add_item(sub_id, "demo", "k", visibility="self_only", owner_sender_id="u1")
        member = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.assertTrue(query_allowed(self.conn, member, self.prefs, "demo").allowed)

        # 仅存在 self_only 项时不计入群级门控
        sub2 = self._add_sub("g:GroupMessage:2", "g:GroupMessage:2", "group")
        self._add_item(sub2, "demo", "k", visibility="self_only", owner_sender_id="u1")
        member2 = Actor(umo="g:GroupMessage:2", sender_id="u2", scope="group")
        self.assertFalse(query_allowed(self.conn, member2, self.prefs, "demo").allowed)
