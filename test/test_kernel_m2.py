import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Image as BotImage
from astrbot.api.message_components import Plain
from astrbot.api.star import Context
from astrbot_plugin_push_hub.hub.commands import CommandDispatcher, CommandReply
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database, now_iso
from astrbot_plugin_push_hub.hub.delivery import DeliveryService
from astrbot_plugin_push_hub.hub.flow import load_draft
from astrbot_plugin_push_hub.hub.lark_probe import LarkGroupAdminProbe
from astrbot_plugin_push_hub.hub.models import Capabilities, ConfigField, SendResult
from astrbot_plugin_push_hub.hub.permissions import PermissionGuard
from astrbot_plugin_push_hub.hub.provider import (
    BuildContext,
    CommandSpec,
    Content,
    Event,
    Health,
    ProviderRegistry,
    Schedule,
    build_default_registry,
)
from astrbot_plugin_push_hub.hub.scheduler import Scheduler
from astrbot_plugin_push_hub.hub.state import ProviderState, ensure_provider_data_dir
from astrbot_plugin_push_hub.hub.transports import TransportRegistry
from astrbot_plugin_push_hub.main import PushHubPlugin
from astrbot_plugin_push_hub.providers import build_builtin_providers
from astrbot_plugin_push_hub.providers.test_source import TestSourceProvider

GROUP_UMO = "telegram:GroupMessage:1001"
PRIVATE_UMO = "lark:FriendMessage:ou_1"
LARK_GROUP_UMO = "lark:GroupMessage:oc_group"
FIXED_NOW = datetime(2026, 12, 17, 8, 0)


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
    provider_id="ctx",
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


class RecordingTransport:
    target_kinds = frozenset({"umo"})
    supports_image = False
    max_text_len = 4000

    def __init__(self):
        self.calls = []

    async def send_text(self, target, text):
        self.calls.append(("text", target.umo, text))
        return SendResult(True)

    async def send_image(self, target, image_path, caption=""):
        self.calls.append(("image", target.umo, image_path))
        return SendResult(True)


def make_scheduler(
    db,
    provider,
    *,
    prefs=None,
    config=None,
    data_dir="",
    extra_providers=(),
):
    prefs = prefs if prefs is not None else make_prefs()
    registry = ProviderRegistry()
    registry.register(provider)
    for extra in extra_providers:
        registry.register(extra)
    transport = RecordingTransport()
    transport_registry = TransportRegistry()
    transport_registry.register(transport)
    delivery = DeliveryService(transport_registry, prefs=prefs, db=db)
    scheduler = Scheduler(
        db=db,
        registry=registry,
        prefs=prefs,
        config=config,
        delivery=delivery,
        data_dir=data_dir,
    )
    return scheduler, transport


def log_rows(db):
    return [dict(row) for row in db.query("SELECT * FROM delivery_log ORDER BY id")]


class CtxProvider:
    id = "ctx"
    name = "上下文测试源"
    capabilities = Capabilities(text=True)
    params = []
    default_schedule = Schedule()
    events = []
    config_fields = []

    def __init__(self):
        self.contexts = []
        self.return_none = False
        self.build_error = None

    async def build(self, ctx):
        self.contexts.append(ctx)
        if self.build_error is not None:
            raise self.build_error
        if self.return_none:
            return None
        previous = int(ctx.state.get(self.id, "count", 0) or 0)
        ctx.state.set(self.id, "count", previous + 1)
        return Content(
            provider_id=self.id,
            content_key=f"{self.id}:{ctx.date}",
            date=ctx.date,
            text=f"第 {previous + 1} 次 {ctx.date} dir={ctx.data_dir}",
        )

    def render_text(self, content, ctx=None):
        return content.text

    async def poll_events(self, ctx=None):
        return []

    def commands(self):
        return []

    def health(self):
        return Health(ready=True)


class CmdProvider:
    id = "cmd"
    name = "命令源"
    capabilities = Capabilities(text=True)
    params = []
    default_schedule = Schedule()
    events = []
    config_fields = []

    def __init__(self):
        self.calls = []

    async def build(self, ctx):
        return None

    async def poll_events(self, ctx=None):
        return []

    def commands(self):
        def sync_handler(event, args):
            self.calls.append(("sync", args))
            return f"同步：{args}"

        async def async_handler(event, args):
            self.calls.append(("async", args))
            return f"异步：{args}"

        def boom(event, args):
            raise RuntimeError("boom")

        def empty(event, args):
            return "   "

        async def image_handler(event, args):
            self.calls.append(("image", args))
            return CommandReply(text=f"图文：{args}", image_path=" /tmp/x.png ")

        async def dict_handler(event, args):
            self.calls.append(("dict", args))
            if args == "noimage":
                return {"text": "字典纯文字"}
            return {"text": f"字典：{args}", "image_path": "/tmp/y.png"}

        async def empty_image_handler(event, args):
            return CommandReply(text="   ", image_path="/tmp/z.png")

        return [
            CommandSpec(
                "测试命令",
                aliases=["tc"],
                handler=sync_handler,
                requires_subscription=False,
            ),
            CommandSpec(
                "订阅命令",
                aliases=["dy"],
                handler=async_handler,
                requires_subscription=True,
            ),
            CommandSpec("报错命令", handler=boom, requires_subscription=False),
            CommandSpec("空命令", handler=empty, requires_subscription=False),
            CommandSpec("无处理", handler=None, requires_subscription=False),
            CommandSpec("图文命令", handler=image_handler, requires_subscription=False),
            CommandSpec("字典命令", handler=dict_handler, requires_subscription=False),
            CommandSpec(
                "空图文命令", handler=empty_image_handler, requires_subscription=False
            ),
        ]

    def health(self):
        return Health(ready=True)


class ImageCmdProvider(CmdProvider):
    id = "imgcmd"
    name = "图文命令源"

    def __init__(self, image_path):
        super().__init__()
        self.image_path = image_path

    def commands(self):
        path = self.image_path

        async def handler(event, args):
            return CommandReply(text=f"图片：{args}", image_path=path)

        return [CommandSpec("图片命令", handler=handler, requires_subscription=False)]


class MissingImageCmdProvider(ImageCmdProvider):
    id = "imgcmd_missing"

    def commands(self):
        path = self.image_path

        async def handler(event, args):
            return CommandReply(text="缺图回执", image_path=path)

        return [CommandSpec("缺图命令", handler=handler, requires_subscription=False)]


class ContextCmdProvider:
    id = "cfgp"
    name = "三参命令源"
    capabilities = Capabilities(text=True)
    params = []
    default_schedule = Schedule()
    events = []
    config_fields = [
        ConfigField(name="foo", label="Foo", type="string", default="def"),
    ]

    def __init__(self):
        self.seen = []

    async def build(self, ctx):
        return None

    async def poll_events(self, ctx=None):
        return []

    def commands(self):
        async def handler(event, args, cctx):
            self.seen.append(cctx)
            previous = int(cctx.state.get(cctx.provider_id, "probe", 0) or 0)
            cctx.state.set(cctx.provider_id, "probe", previous + 1)
            return (
                f"{args}|{cctx.provider_id}|{cctx.config.get('foo')}|"
                f"{cctx.config.get('enable')}|{cctx.data_dir}|{cctx.today}|{previous}"
            )

        def sync_handler(event, args, cctx):
            return f"sync3:{args}:{cctx.provider_id}"

        return [
            CommandSpec("三参命令", handler=handler, requires_subscription=False),
            CommandSpec("三参同步", handler=sync_handler, requires_subscription=False),
        ]

    def health(self):
        return Health(ready=True)


class EventProvider:
    id = "ev"
    name = "事件源"
    capabilities = Capabilities(text=True, event_trigger=True)
    params = []
    default_schedule = Schedule(frequency="event")
    events = ["price"]
    config_fields = []

    def __init__(self, provider_id=None):
        if provider_id:
            self.id = provider_id
        self.poll_calls = 0
        self.poll_contexts = []
        self.build_contexts = []
        self.returned_events = []
        self.repeat_events = False
        self.poll_error = None

    async def poll_events(self, ctx=None):
        self.poll_calls += 1
        self.poll_contexts.append(ctx)
        if self.poll_error is not None:
            raise self.poll_error
        events = list(self.returned_events)
        if not self.repeat_events:
            self.returned_events = []
        return events

    async def build(self, ctx):
        self.build_contexts.append(ctx)
        event = ctx.event
        payload = event.payload if event is not None else {}
        text = payload.get("text", f"事件 {getattr(event, 'name', '')}")
        return Content(
            provider_id=self.id,
            content_key=f"derived:{ctx.date}",
            date=ctx.date,
            text=f"{text} | params={ctx.params}",
        )

    def render_text(self, content, ctx=None):
        return content.text

    def commands(self):
        return []

    def health(self):
        return Health(ready=True)


class FakeProbe:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def is_group_admin(self, event):
        self.calls += 1
        if callable(self.result):
            return self.result(event)
        return self.result


class ProviderContextInjectionTest(unittest.TestCase):
    def test_registry_injects_context(self):
        context = object()
        registry = build_default_registry(context)
        demo = registry.get("demo")
        self.assertIsInstance(demo, TestSourceProvider)
        self.assertIs(demo.context, context)

    def test_registry_without_context_compatible(self):
        registry = build_default_registry()
        demo = registry.get("demo")
        self.assertIsInstance(demo, TestSourceProvider)
        self.assertIsNone(demo.context)
        direct = TestSourceProvider()
        self.assertIsNone(direct.context)
        providers = build_builtin_providers()
        self.assertEqual(len(providers), 4)
        self.assertTrue(all(provider.context is None for provider in providers))

    def test_build_builtin_providers_accepts_context(self):
        context = object()
        providers = build_builtin_providers(context)
        self.assertEqual(len(providers), 4)
        self.assertTrue(all(provider.context is context for provider in providers))


class BuildContextAndStateTest(unittest.TestCase):
    def test_build_context_new_fields_default(self):
        ctx = BuildContext(params={}, date="2026-12-17")
        self.assertEqual(ctx.data_dir, "")
        self.assertIsNone(ctx.state)
        self.assertIsNone(ctx.event)
        self.assertTrue(ctx.allow_network)

    def test_provider_state_roundtrip_and_delete(self):
        db = make_db()
        state = ProviderState(db)
        state.set("p1", "dict", {"a": [1, 2], "b": "中文"})
        self.assertEqual(state.get("p1", "dict"), {"a": [1, 2], "b": "中文"})
        self.assertEqual(state.get("p1", "missing", "fallback"), "fallback")
        row = db.query(
            "SELECT value_json, updated_at FROM provider_state "
            "WHERE provider_id = ? AND key = ?",
            ("p1", "dict"),
        )[0]
        self.assertTrue(row["updated_at"])
        self.assertIn("T", row["updated_at"])
        state.delete("p1", "dict")
        self.assertIsNone(state.get("p1", "dict"))
        state.set("p1", "k", 1)
        state.set("p1", "k", 2)
        self.assertEqual(state.get("p1", "k"), 2)

    def test_provider_state_safe_without_db_or_broken_db(self):
        state = ProviderState(None)
        self.assertEqual(state.get("p", "k", "d"), "d")
        state.set("p", "k", 1)
        state.delete("p", "k")

        class BrokenDB:
            def query(self, *args, **kwargs):
                raise RuntimeError("db down")

            def execute(self, *args, **kwargs):
                raise RuntimeError("db down")

        broken = ProviderState(BrokenDB())
        self.assertEqual(broken.get("p", "k", "d"), "d")
        broken.set("p", "k", {"x": 1})
        broken.delete("p", "k")

        state.set("p", "bad", object())
        self.assertIsNone(state.get("p", "bad"))

    def test_ensure_provider_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = ensure_provider_data_dir(tmp, "demo")
            self.assertEqual(path, os.path.join(tmp, "provider_data", "demo"))
            self.assertTrue(os.path.isdir(path))
            self.assertEqual(ensure_provider_data_dir("", "demo"), "")
            blocked = os.path.join(tmp, "not_a_dir")
            with open(blocked, "w", encoding="utf-8") as fp:
                fp.write("x")
            self.assertEqual(ensure_provider_data_dir(blocked, "demo"), "")


class SchedulerContextTest(unittest.IsolatedAsyncioTestCase):
    async def test_build_gets_state_and_data_dir_persisting_across_ticks(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = make_db()
            sub_id = add_subscription(db)
            add_item(db, sub_id, provider_id="ctx", time_hhmm="08:00")
            provider = CtxProvider()
            scheduler, transport = make_scheduler(db, provider, data_dir=tmp)

            summary = await scheduler.tick(FIXED_NOW)
            self.assertEqual(summary["sent"], 1)
            self.assertEqual(len(provider.contexts), 1)
            ctx = provider.contexts[0]
            self.assertIsInstance(ctx.state, ProviderState)
            self.assertEqual(ctx.data_dir, os.path.join(tmp, "provider_data", "ctx"))
            self.assertTrue(os.path.isdir(ctx.data_dir))
            self.assertIsNone(ctx.event)
            self.assertEqual(ctx.state.get("ctx", "count"), 1)
            self.assertIn("第 1 次", transport.calls[0][2])

            summary2 = await scheduler.tick(FIXED_NOW + timedelta(days=1))
            self.assertEqual(summary2["sent"], 1)
            self.assertEqual(len(provider.contexts), 2)
            self.assertEqual(provider.contexts[1].state.get("ctx", "count"), 2)
            self.assertIn("第 2 次", transport.calls[1][2])

    async def test_data_dir_failure_degrades_to_empty_and_build_still_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "provider_data"), "w", encoding="utf-8") as fp:
                fp.write("block")
            db = make_db()
            sub_id = add_subscription(db)
            add_item(db, sub_id, provider_id="ctx", time_hhmm="08:00")
            provider = CtxProvider()
            scheduler, transport = make_scheduler(db, provider, data_dir=tmp)

            summary = await scheduler.tick(FIXED_NOW)
            self.assertEqual(summary["sent"], 1)
            self.assertEqual(provider.contexts[0].data_dir, "")
            self.assertEqual(len(transport.calls), 1)


class CommandDispatcherTest(unittest.IsolatedAsyncioTestCase):
    def _make_dispatcher(
        self,
        provider=None,
        *,
        db=None,
        prefs=None,
        config=None,
        guard=None,
    ):
        db = db if db is not None else make_db()
        provider = provider if provider is not None else CmdProvider()
        registry = ProviderRegistry()
        registry.register(provider)
        prefs = prefs if prefs is not None else make_prefs()
        dispatcher = CommandDispatcher(db, registry, prefs, config=config, guard=guard)
        return dispatcher, provider, db

    async def test_match_command_alias_prefix_and_args(self):
        dispatcher, provider, db = self._make_dispatcher()
        sub_id = add_subscription(db, PRIVATE_UMO, scope="private")
        add_item(db, sub_id, provider_id="cmd", frequency="daily")
        cases = [
            ("/测试命令 hello world", "同步：hello world"),
            ("测试命令", "同步："),
            ("/tc a b", "同步：a b"),
            ("tc x", "同步：x"),
            ("/订阅命令 参数 一 二", "异步：参数 一 二"),
            ("/dy x", "异步：x"),
        ]
        for text, expected in cases:
            event = AstrMessageEvent(
                text=text, umo=PRIVATE_UMO, sender_id="ou_1", platform="lark"
            )
            self.assertEqual(await dispatcher.handle(event), expected, text)
        self.assertEqual(
            provider.calls,
            [
                ("sync", "hello world"),
                ("sync", ""),
                ("sync", "a b"),
                ("sync", "x"),
                ("async", "参数 一 二"),
                ("async", "x"),
            ],
        )
        for text in ("普通聊天", "/测试命令x", "/", ""):
            event = AstrMessageEvent(text=text, umo=PRIVATE_UMO, sender_id="ou_1")
            self.assertIsNone(await dispatcher.handle(event), text)

    async def test_handler_error_empty_and_missing(self):
        dispatcher, _provider, _db = self._make_dispatcher()
        event = AstrMessageEvent(text="/报错命令", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        self.assertIn("命令执行失败", reply)
        self.assertIn("boom", reply)

        event = AstrMessageEvent(text="/空命令", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        self.assertIn("未返回内容", reply)

        event = AstrMessageEvent(text="/无处理", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        self.assertIn("暂不可用", reply)

    async def test_command_reply_and_dict_passthrough(self):
        dispatcher, provider, _db = self._make_dispatcher()
        event = AstrMessageEvent(text="/图文命令 hi", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.text, "图文：hi")
        self.assertEqual(reply.image_path, "/tmp/x.png")

        event = AstrMessageEvent(text="/字典命令 hi", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.text, "字典：hi")
        self.assertEqual(reply.image_path, "/tmp/y.png")

        event = AstrMessageEvent(
            text="/字典命令 noimage", umo=PRIVATE_UMO, sender_id="ou_1"
        )
        reply = await dispatcher.handle(event)
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.text, "字典纯文字")
        self.assertIsNone(reply.image_path)

        event = AstrMessageEvent(text="/空图文命令 hi", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.text, "")
        self.assertEqual(reply.image_path, "/tmp/z.png")
        self.assertEqual(
            provider.calls,
            [("image", "hi"), ("dict", "hi"), ("dict", "noimage")],
        )

    async def test_gating_blacklist_and_provider_disabled(self):
        prefs = make_prefs(blocked_targets=[PRIVATE_UMO])
        dispatcher, provider, _db = self._make_dispatcher(prefs=prefs)
        event = AstrMessageEvent(text="/测试命令 hi", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        self.assertIn("黑名单", reply)
        self.assertEqual(provider.calls, [])

        config = {"providers": {"cmd": {"enable": False}}}
        dispatcher, provider, _db = self._make_dispatcher(config=config)
        reply = await dispatcher.handle(event)
        self.assertIn("未启用", reply)
        self.assertEqual(provider.calls, [])

    async def test_gating_requires_subscription_false_and_private(self):
        dispatcher, provider, db = self._make_dispatcher()
        free_event = AstrMessageEvent(
            text="/测试命令 hi", umo=PRIVATE_UMO, sender_id="ou_1"
        )
        self.assertEqual(await dispatcher.handle(free_event), "同步：hi")

        paid_event = AstrMessageEvent(
            text="/订阅命令 hi", umo=PRIVATE_UMO, sender_id="ou_1"
        )
        denied = await dispatcher.handle(paid_event)
        self.assertIn("尚未订阅", denied)
        self.assertEqual(provider.calls, [("sync", "hi")])

        sub_id = add_subscription(db, PRIVATE_UMO, scope="private")
        item_id = add_item(
            db,
            sub_id,
            provider_id="cmd",
            frequency="off",
            time_hhmm="08:00",
        )
        denied_off = await dispatcher.handle(paid_event)
        self.assertIn("尚未订阅", denied_off)
        db.execute(
            "UPDATE subscription_items SET frequency = 'daily' WHERE id = ?",
            (item_id,),
        )
        self.assertEqual(await dispatcher.handle(paid_event), "异步：hi")
        db.execute("UPDATE subscription_items SET enabled = 0 WHERE id = ?", (item_id,))
        denied_disabled = await dispatcher.handle(paid_event)
        self.assertIn("尚未订阅", denied_disabled)
        db.execute("UPDATE subscription_items SET enabled = 1 WHERE id = ?", (item_id,))
        db.execute("UPDATE subscriptions SET status = 'paused' WHERE id = ?", (sub_id,))
        denied_paused = await dispatcher.handle(paid_event)
        self.assertIn("尚未订阅", denied_paused)

    async def test_gating_group_admin_group_and_self_only(self):
        prefs = make_prefs()
        probe = FakeProbe(lambda event: event.get_sender_id() == "admin")
        guard = PermissionGuard(prefs, probe=probe)
        dispatcher, _provider, db = self._make_dispatcher(prefs=prefs, guard=guard)
        group_event = AstrMessageEvent(
            text="/订阅命令 hi", umo=GROUP_UMO, sender_id="admin"
        )
        self.assertEqual(await dispatcher.handle(group_event), "异步：hi")
        self.assertEqual(probe.calls, 1)

        member_event = AstrMessageEvent(
            text="/订阅命令 hi", umo=GROUP_UMO, sender_id="member"
        )
        denied_member = await dispatcher.handle(member_event)
        self.assertIn("本群尚未订阅", denied_member)

        sub_id = add_subscription(db, GROUP_UMO)
        add_item(
            db,
            sub_id,
            provider_id="cmd",
            params_key="g1",
            visibility="group",
        )
        self.assertEqual(await dispatcher.handle(member_event), "异步：hi")

        self_only_umo = "telegram:GroupMessage:2002"
        self_sub_id = add_subscription(db, self_only_umo)
        add_item(
            db,
            self_sub_id,
            provider_id="cmd",
            params_key="s1",
            visibility="self_only",
            owner_sender_id="u1",
        )
        owner_event = AstrMessageEvent(
            text="/订阅命令 hi", umo=self_only_umo, sender_id="u1"
        )
        other_event = AstrMessageEvent(
            text="/订阅命令 hi", umo=self_only_umo, sender_id="u2"
        )
        probe_false = FakeProbe(False)
        guard_false = PermissionGuard(prefs, probe=probe_false)
        dispatcher.guard = guard_false
        self.assertEqual(await dispatcher.handle(owner_event), "异步：hi")
        denied_other = await dispatcher.handle(other_event)
        self.assertIn("本群尚未订阅", denied_other)

    async def test_command_context_carries_actor_and_db(self):
        db = make_db()
        seen = []

        class ProbeProvider:
            id = "probe"
            name = "上下文探针"
            capabilities = Capabilities(text=True)
            params = []
            default_schedule = Schedule()
            events = []
            config_fields = []

            async def build(self, ctx):
                return None

            async def poll_events(self, ctx=None):
                return []

            def commands(self):
                async def handler(event, args, cctx):
                    seen.append(cctx)
                    return (
                        f"{args}|{cctx.actor.umo}|{cctx.actor.scope}|"
                        f"{cctx.actor.sender_id}|{cctx.db is db}"
                    )

                return [
                    CommandSpec("探针命令", handler=handler, requires_subscription=False)
                ]

        registry = ProviderRegistry()
        registry.register(ProbeProvider())
        dispatcher = CommandDispatcher(db, registry, make_prefs())
        reply = await dispatcher.handle(
            AstrMessageEvent(text="/探针命令 hi", umo=PRIVATE_UMO, sender_id="ou_1")
        )
        self.assertEqual(reply, f"hi|{PRIVATE_UMO}|private|ou_1|True")
        self.assertEqual(len(seen), 1)
        cctx = seen[0]
        self.assertIs(cctx.db, db)
        self.assertEqual(cctx.actor.umo, PRIVATE_UMO)
        self.assertEqual(cctx.actor.sender_id, "ou_1")
        self.assertEqual(cctx.actor.scope, "private")

    async def test_three_arg_handler_receives_context_state_and_config(self):
        from datetime import date

        db = make_db()
        state = ProviderState(db)
        provider = ContextCmdProvider()
        registry = ProviderRegistry()
        registry.register(provider)
        config = {"providers": {"cfgp": {"enable": True, "foo": "bar"}}}
        dispatcher = CommandDispatcher(
            db,
            registry,
            make_prefs(),
            config=config,
            state=state,
            data_dir="/tmp/push_hub",
        )
        event = AstrMessageEvent(text="/三参命令 hello", umo=PRIVATE_UMO, sender_id="ou_1")
        reply = await dispatcher.handle(event)
        parts = reply.split("|")
        self.assertEqual(parts[0], "hello")
        self.assertEqual(parts[1], "cfgp")
        self.assertEqual(parts[2], "bar")
        self.assertEqual(parts[3], "True")
        self.assertEqual(parts[4], "/tmp/push_hub")
        self.assertEqual(parts[5], date.today().isoformat())
        self.assertEqual(parts[6], "0")
        self.assertEqual(len(provider.seen), 1)
        cctx = provider.seen[0]
        self.assertIs(cctx.state, state)
        self.assertEqual(cctx.config["foo"], "bar")
        self.assertEqual(cctx.config["enable"], True)

        # 第二次调用可读到上一次写入的 state，且计数累加
        reply2 = await dispatcher.handle(
            AstrMessageEvent(text="/三参命令 again", umo=PRIVATE_UMO, sender_id="ou_1")
        )
        self.assertEqual(reply2.split("|")[-1], "1")
        self.assertEqual(state.get("cfgp", "probe"), 2)

        sync_reply = await dispatcher.handle(
            AstrMessageEvent(text="/三参同步 x", umo=PRIVATE_UMO, sender_id="ou_1")
        )
        self.assertEqual(sync_reply, "sync3:x:cfgp")

    async def test_three_arg_handler_defaults_and_default_state(self):
        db = make_db()
        provider = ContextCmdProvider()
        registry = ProviderRegistry()
        registry.register(provider)
        dispatcher = CommandDispatcher(db, registry, make_prefs())
        self.assertIsInstance(dispatcher.state, ProviderState)
        self.assertIs(dispatcher.state.db, db)
        self.assertEqual(dispatcher.data_dir, "")
        reply = await dispatcher.handle(
            AstrMessageEvent(text="/三参命令 hi", umo=PRIVATE_UMO, sender_id="ou_1")
        )
        parts = reply.split("|")
        self.assertEqual(parts[0], "hi")
        self.assertEqual(parts[2], "def")
        self.assertEqual(parts[3], "True")
        self.assertEqual(parts[4], "")

    async def test_main_plugin_dispatcher_gets_state_and_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["PUSH_HUB_TEST_DATA_ROOT"] = tmp
            context = Context()
            plugin = PushHubPlugin(context, {"hub": {}})
            try:
                self.assertIsInstance(plugin.commands.state, ProviderState)
                self.assertIs(plugin.commands.state.db, plugin.db)
                self.assertEqual(plugin.commands.data_dir, plugin.data_dir)
            finally:
                await plugin.terminate()
                os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)

    async def test_main_plugin_dispatch_and_non_provider_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["PUSH_HUB_TEST_DATA_ROOT"] = tmp
            context = Context()
            plugin = PushHubPlugin(context, {"hub": {}})
            try:
                plugin.registry.register(CmdProvider())
                event = AstrMessageEvent(
                    text="/测试命令 hi",
                    umo=PRIVATE_UMO,
                    sender_id="ou_1",
                    platform="lark",
                )
                results = [item async for item in plugin.provider_command_dispatch(event)]
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0].get_plain_text(), "同步：hi")
                self.assertTrue(event.is_stopped())
                rows = plugin.db.query(
                    "SELECT * FROM seen_sessions WHERE umo = ?", (PRIVATE_UMO,)
                )
                self.assertEqual(len(rows), 1)

                alias = AstrMessageEvent(
                    text="/tc x",
                    umo=PRIVATE_UMO,
                    sender_id="ou_1",
                    platform="lark",
                )
                alias_results = [
                    item async for item in plugin.provider_command_dispatch(alias)
                ]
                self.assertEqual(alias_results[0].get_plain_text(), "同步：x")
                self.assertTrue(alias.is_stopped())

                plain = AstrMessageEvent(
                    text="普通聊天内容",
                    umo=PRIVATE_UMO,
                    sender_id="ou_1",
                    platform="lark",
                )
                plain_results = [
                    item async for item in plugin.provider_command_dispatch(plain)
                ]
                self.assertEqual(plain_results, [])
                self.assertFalse(plain.is_stopped())
            finally:
                await plugin.terminate()
                os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)

    async def test_main_plugin_dispatch_returns_text_image_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["PUSH_HUB_TEST_DATA_ROOT"] = tmp
            image_path = os.path.join(tmp, "poster.png")
            with open(image_path, "wb") as handle:
                handle.write(b"png")
            context = Context()
            plugin = PushHubPlugin(context, {"hub": {}})
            try:
                plugin.registry.register(ImageCmdProvider(image_path))
                event = AstrMessageEvent(
                    text="/图片命令 hi",
                    umo=PRIVATE_UMO,
                    sender_id="ou_1",
                    platform="lark",
                )
                results = [item async for item in plugin.provider_command_dispatch(event)]
                self.assertEqual(len(results), 1)
                chain = results[0].chain
                self.assertEqual(len(chain), 2)
                self.assertIsInstance(chain[0], Plain)
                self.assertEqual(chain[0].text, "图片：hi")
                self.assertIsInstance(chain[1], BotImage)
                self.assertEqual(chain[1].path, image_path)
                self.assertTrue(event.is_stopped())
            finally:
                await plugin.terminate()
                os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)

    async def test_main_plugin_dispatch_missing_image_falls_back_to_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["PUSH_HUB_TEST_DATA_ROOT"] = tmp
            context = Context()
            plugin = PushHubPlugin(context, {"hub": {}})
            try:
                plugin.registry.register(
                    MissingImageCmdProvider(os.path.join(tmp, "missing.png"))
                )
                event = AstrMessageEvent(
                    text="/缺图命令",
                    umo=PRIVATE_UMO,
                    sender_id="ou_1",
                    platform="lark",
                )
                results = [item async for item in plugin.provider_command_dispatch(event)]
                self.assertEqual(len(results), 1)
                chain = results[0].chain
                self.assertEqual(len(chain), 1)
                self.assertIsInstance(chain[0], Plain)
                self.assertEqual(chain[0].text, "缺图回执")
                self.assertTrue(event.is_stopped())
            finally:
                await plugin.terminate()
                os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)


class EventChannelTest(unittest.IsolatedAsyncioTestCase):
    async def test_event_delivery_once_and_repeat_idempotent(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(
            db,
            sub_id,
            provider_id="ev",
            params={"event_types": ["price"]},
            frequency="event",
        )
        provider = EventProvider()
        event = Event(
            name="price",
            content_key="ev:price:2026-12-17",
            payload={"text": "油价变了"},
        )
        provider.returned_events = [event]
        config = {"providers": {"ev": {"event_poll_seconds": 60}}}
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        scheduler, transport = make_scheduler(db, provider, config=config, data_dir=tmp)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("油价变了", transport.calls[0][2])
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_id"], item_id)
        self.assertEqual(rows[0]["content_key"], "ev:price:2026-12-17")
        self.assertEqual(rows[0]["scheduled_date"], "2026-12-17")
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(provider.build_contexts[0].event, event)
        self.assertEqual(provider.build_contexts[0].params, {"event_types": ["price"]})
        self.assertIsInstance(provider.poll_contexts[0].state, ProviderState)
        self.assertTrue(os.path.isdir(provider.poll_contexts[0].data_dir))
        cache_rows = db.query(
            "SELECT * FROM content_cache WHERE content_key = ?",
            ("ev:price:2026-12-17",),
        )
        self.assertEqual(len(cache_rows), 1)

        provider.returned_events = [event]
        provider.repeat_events = True
        summary2 = await scheduler.tick(FIXED_NOW + timedelta(seconds=60))
        self.assertEqual(provider.poll_calls, 2)
        self.assertEqual(summary2["sent"], 0)
        self.assertEqual(summary2["skipped"], 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(log_rows(db)), 1)

    async def test_event_types_filter_and_unsubscribed_items(self):
        db = make_db()
        sub_id = add_subscription(db)
        price_item = add_item(
            db,
            sub_id,
            provider_id="ev",
            params={"event_types": ["price"]},
            params_key="e1",
            frequency="event",
        )
        news_item = add_item(
            db,
            sub_id,
            provider_id="ev",
            params={"event_types": ["news"]},
            params_key="e2",
            frequency="event",
        )
        daily_item = add_item(
            db,
            sub_id,
            provider_id="ev",
            params={},
            params_key="d1",
            frequency="daily",
            time_hhmm="23:00",
        )
        paused_sub = add_subscription(db, "telegram:GroupMessage:9001", status="paused")
        paused_item = add_item(
            db,
            paused_sub,
            provider_id="ev",
            params={},
            params_key="p1",
            frequency="event",
        )
        cancelled_item = add_item(
            db,
            sub_id,
            provider_id="ev",
            params={},
            params_key="c1",
            frequency="event",
            cancelled_at=now_iso(),
        )
        provider = EventProvider()
        provider.returned_events = [
            Event("price", "ev:price:1", {"text": "价格事件"}),
            Event("news", "ev:news:1", {"text": "新闻事件"}),
        ]
        scheduler, transport = make_scheduler(db, provider)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(len(transport.calls), 2)
        texts = [call[2] for call in transport.calls]
        price_calls = [t for t in texts if "价格事件" in t]
        news_calls = [t for t in texts if "新闻事件" in t]
        self.assertEqual(len(price_calls), 1)
        self.assertEqual(len(news_calls), 1)
        rows = log_rows(db)
        pairs = {(row["item_id"], row["content_key"]) for row in rows}
        self.assertEqual(
            pairs,
            {(price_item, "ev:price:1"), (news_item, "ev:news:1")},
        )
        item_ids = {row["item_id"] for row in rows}
        self.assertNotIn(daily_item, item_ids)
        self.assertNotIn(paused_item, item_ids)
        self.assertNotIn(cancelled_item, item_ids)

    async def test_poll_throttle_default_override_and_clamp(self):
        provider = EventProvider()
        db = make_db()
        scheduler, _transport = make_scheduler(db, provider)
        self.assertEqual(scheduler._event_poll_seconds(provider), 600)
        self.assertEqual(
            make_scheduler(
                db,
                provider,
                config={"providers": {"ev": {"event_poll_seconds": 10}}},
            )[0]._event_poll_seconds(provider),
            60,
        )
        self.assertEqual(
            make_scheduler(
                db,
                provider,
                config={"providers": {"ev": {"event_poll_seconds": 99999}}},
            )[0]._event_poll_seconds(provider),
            3600,
        )
        self.assertEqual(
            make_scheduler(
                db,
                provider,
                config={"providers": {"ev": {"event_poll_seconds": 120}}},
            )[0]._event_poll_seconds(provider),
            120,
        )

        await scheduler.tick(FIXED_NOW)
        await scheduler.tick(FIXED_NOW + timedelta(seconds=30))
        await scheduler.tick(FIXED_NOW + timedelta(seconds=599))
        self.assertEqual(provider.poll_calls, 1)
        await scheduler.tick(FIXED_NOW + timedelta(seconds=600))
        self.assertEqual(provider.poll_calls, 2)

        provider2 = EventProvider()
        config = {"providers": {"ev": {"event_poll_seconds": 120}}}
        scheduler2, _transport2 = make_scheduler(make_db(), provider2, config=config)
        await scheduler2.tick(FIXED_NOW)
        await scheduler2.tick(FIXED_NOW + timedelta(seconds=60))
        self.assertEqual(provider2.poll_calls, 1)
        await scheduler2.tick(FIXED_NOW + timedelta(seconds=120))
        self.assertEqual(provider2.poll_calls, 2)

    async def test_poll_exception_isolation_and_timed_delivery(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, provider_id="ctx", time_hhmm="08:00")
        add_item(
            db,
            sub_id,
            provider_id="ev",
            params_key="e1",
            frequency="event",
        )
        bad = EventProvider("evbad")
        bad.events = ["price"]
        bad.poll_error = RuntimeError("poll boom")
        good = EventProvider("ev")
        good.returned_events = [Event("price", "ev:ok:1", {"text": "正常事件"})]
        daily = CtxProvider()
        scheduler, transport = make_scheduler(db, bad, extra_providers=(good, daily))

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(bad.poll_calls, 1)
        self.assertEqual(good.poll_calls, 1)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(len(transport.calls), 2)
        texts = [call[2] for call in transport.calls]
        self.assertTrue(any("正常事件" in text for text in texts))
        self.assertTrue(any("第 1 次" in text for text in texts))
        rows = log_rows(db)
        self.assertEqual({row["provider_id"] for row in rows}, {"ctx", "ev"})

    async def test_event_respects_daily_limit_and_self_only_target(self):
        db = make_db()
        sub_id = add_subscription(db)
        item_id = add_item(
            db,
            sub_id,
            provider_id="ev",
            params={},
            params_key="e1",
            frequency="event",
            visibility="self_only",
            owner_sender_id="u_owner",
        )
        provider = EventProvider()
        provider.returned_events = [
            Event("price", "ev:price:1", {"text": "一"}),
            Event("price", "ev:price:2", {"text": "二"}),
        ]
        scheduler, transport = make_scheduler(
            db,
            provider,
            prefs=make_prefs(daily_delivery_limit=1),
        )

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0][1], "telegram:FriendMessage:u_owner")
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_id"], item_id)
        self.assertEqual(rows[0]["target_identity"], "telegram:FriendMessage:u_owner")

    async def test_event_respects_blocked_and_quiet_hours(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(
            db,
            sub_id,
            provider_id="ev",
            params={},
            params_key="e1",
            frequency="event",
        )
        provider = EventProvider()
        provider.returned_events = [Event("price", "ev:price:1", {"text": "x"})]
        scheduler, transport = make_scheduler(
            db, provider, prefs=make_prefs(blocked_targets=[GROUP_UMO])
        )
        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(log_rows(db), [])

        provider2 = EventProvider()
        provider2.returned_events = [Event("price", "ev:price:1", {"text": "x"})]
        scheduler2, transport2 = make_scheduler(
            make_db(),
            provider2,
            prefs=make_prefs(quiet_hours="05:00-09:00"),
        )
        summary2 = await scheduler2.tick(FIXED_NOW)
        self.assertTrue(summary2["quiet"])
        self.assertEqual(provider2.poll_calls, 0)
        self.assertEqual(transport2.calls, [])


class BuildSkipSemanticsTest(unittest.IsolatedAsyncioTestCase):
    async def test_build_none_skips_without_log_or_retry(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, provider_id="ctx", time_hhmm="08:00")
        provider = CtxProvider()
        provider.return_none = True
        scheduler, transport = make_scheduler(db, provider, prefs=make_prefs(retry_max=3))

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(log_rows(db), [])
        self.assertEqual(transport.calls, [])
        self.assertEqual(db.query("SELECT * FROM delivery_log"), [])

        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=1))
        self.assertEqual(summary2["skipped"], 1)
        self.assertEqual(len(provider.contexts), 2)
        self.assertEqual(log_rows(db), [])
        self.assertEqual(transport.calls, [])

    async def test_build_none_skips_all_items_in_plan(self):
        db = make_db()
        sub1 = add_subscription(db, "telegram:GroupMessage:1001")
        sub2 = add_subscription(db, "telegram:GroupMessage:1002")
        add_item(db, sub1, provider_id="ctx", params_key="k1", time_hhmm="08:00")
        add_item(db, sub2, provider_id="ctx", params_key="k1", time_hhmm="08:00")
        provider = CtxProvider()
        provider.return_none = True
        scheduler, transport = make_scheduler(db, provider)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["skipped"], 2)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(len(provider.contexts), 1)
        self.assertEqual(log_rows(db), [])
        self.assertEqual(transport.calls, [])

    async def test_build_exception_still_fails_and_retries(self):
        db = make_db()
        sub_id = add_subscription(db)
        add_item(db, sub_id, provider_id="ctx", time_hhmm="08:00")
        provider = CtxProvider()
        provider.build_error = RuntimeError("build boom")
        scheduler, transport = make_scheduler(db, provider)

        summary = await scheduler.tick(FIXED_NOW)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["skipped"], 0)
        rows = log_rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["next_retry_at"], "2026-12-17T08:05:00")
        self.assertIn("build boom", rows[0]["error"])

        provider.build_error = None
        summary2 = await scheduler.tick(FIXED_NOW + timedelta(minutes=6))
        self.assertEqual(summary2["retried"], 1)
        self.assertEqual(summary2["sent"], 1)
        row = log_rows(db)[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(len(transport.calls), 1)


def make_lark_group_event(
    text="/订阅",
    *,
    sender_id="ou_user",
    owner="ou_owner",
    admins=("ou_admin",),
):
    event = AstrMessageEvent(
        text=text,
        umo=LARK_GROUP_UMO,
        sender_id=sender_id,
        group_id="oc_group",
        platform="lark",
    )
    event.message_obj = SimpleNamespace(
        group=SimpleNamespace(group_owner=owner, group_admins=list(admins))
    )
    return event


def event_plain_text(event):
    parts = []
    for chain in getattr(event, "sent", []):
        for comp in getattr(chain, "chain", []):
            if isinstance(comp, Plain):
                parts.append(comp.text)
    return "\n".join(parts)


class LarkGroupAdminPluginFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_plugin_guard_and_group_admin_subscribe_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["PUSH_HUB_TEST_DATA_ROOT"] = tmp
            context = Context()
            plugin = PushHubPlugin(
                context, {"hub": {"ui_mode": "auto"}, "providers": {"demo": {}}}
            )
            try:
                self.assertIsInstance(plugin.probe, LarkGroupAdminProbe)
                self.assertIsInstance(plugin.guard.probe, LarkGroupAdminProbe)
                self.assertIs(plugin.flow.guard, plugin.guard)
                self.assertIs(plugin.commands.guard, plugin.guard)

                # 群主：/订阅 进入向导第一步
                owner_event = make_lark_group_event(sender_id="ou_owner")
                await plugin.flow.start_subscribe(owner_event)
                self.assertNotIn("无法识别群管理员", event_plain_text(owner_event))
                self.assertGreater(len(owner_event.sent), 0)
                owner_draft = load_draft(plugin.db, LARK_GROUP_UMO, "ou_owner")
                self.assertIsNotNone(owner_draft)
                self.assertEqual(owner_draft.step_key, "src")

                # 群管理员：同样可进入向导第一步
                admin_event = make_lark_group_event(sender_id="ou_admin")
                await plugin.flow.start_subscribe(admin_event)
                self.assertNotIn("无法识别群管理员", event_plain_text(admin_event))
                self.assertGreater(len(admin_event.sent), 0)
                admin_draft = load_draft(plugin.db, LARK_GROUP_UMO, "ou_admin")
                self.assertIsNotNone(admin_draft)
                self.assertEqual(admin_draft.step_key, "src")

                # 普通群成员：仍按 group_member_subscribe=off 拒绝
                member_event = make_lark_group_event(sender_id="ou_member")
                await plugin.flow.start_subscribe(member_event)
                self.assertIn("仅群管理员", event_plain_text(member_event))
                self.assertIsNone(load_draft(plugin.db, LARK_GROUP_UMO, "ou_member"))

                # 群信息字段为空：保持「无法识别群管理员」文案
                unknown_event = make_lark_group_event(
                    sender_id="ou_owner", owner=None, admins=()
                )
                await plugin.flow.start_subscribe(unknown_event)
                self.assertIn("无法识别群管理员", event_plain_text(unknown_event))

                # 非飞书平台：行为不变，仍回「无法识别群管理员」
                telegram_owner = AstrMessageEvent(
                    text="/订阅",
                    umo="telegram:GroupMessage:-100",
                    sender_id="ou_owner",
                    platform="telegram",
                )
                telegram_owner.message_obj = SimpleNamespace(
                    group=SimpleNamespace(group_owner="ou_owner", group_admins=[])
                )
                await plugin.flow.start_subscribe(telegram_owner)
                self.assertIn("无法识别群管理员", event_plain_text(telegram_owner))
            finally:
                await plugin.terminate()
                os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
