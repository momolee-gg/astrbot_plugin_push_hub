import unittest

from astrbot_plugin_push_hub.hub.flow import (
    SubscriptionFlow,
    build_param_steps,
    parse_control,
)
from astrbot_plugin_push_hub.hub.models import Capabilities, Draft, ParamSpec
from astrbot_plugin_push_hub.hub.provider import (
    BuildContext,
    CommandSpec,
    Content,
    Health,
    Provider,
    ProviderRegistry,
    build_default_registry,
)
from astrbot_plugin_push_hub.providers.test_source import TestSourceProvider


class SkipProvider:
    id = "skip"
    name = "跳过测试"
    params = [
        ParamSpec(name="a", label="A", type="bool", default=True),
        ParamSpec(
            name="b",
            label="B",
            type="select",
            options=["x"],
            default="x",
            skip_if=lambda p: p.get("a") is False,
        ),
    ]


class ProviderRegistryTest(unittest.TestCase):
    def test_register_get_list(self):
        registry = build_default_registry()
        self.assertIn("demo", registry)
        self.assertEqual(len(registry), 4)
        self.assertEqual(registry.ids(), ["demo", "oil_price", "horoscope", "zodiac"])
        provider = registry.get("demo")
        self.assertIsInstance(provider, TestSourceProvider)
        self.assertIs(registry.require("demo"), provider)
        self.assertIsNone(registry.get("missing"))
        with self.assertRaises(KeyError):
            registry.require("missing")
        self.assertEqual(len(registry.all()), 4)
        self.assertEqual(registry.health("demo"), Health(ready=True, detail=""))
        self.assertFalse(registry.health("missing").ready)
        self.assertTrue(registry.unregister("demo"))
        self.assertFalse(registry.unregister("demo"))

    def test_duplicate_and_invalid_register(self):
        registry = ProviderRegistry()
        registry.register(TestSourceProvider())
        with self.assertRaises(ValueError):
            registry.register(TestSourceProvider())

        class Bad:
            id = ""

        with self.assertRaises(ValueError):
            registry.register(Bad())

    def test_enabled_filter(self):
        registry = build_default_registry()
        self.assertEqual(len(registry.enabled({"demo": False})), 3)
        self.assertEqual(len(registry.enabled({"demo": True})), 4)
        self.assertEqual(len(registry.enabled({"other": False})), 4)

    def test_command_spec_requires_subscription(self):
        spec = CommandSpec(command="油价")
        self.assertTrue(spec.requires_subscription)
        self.assertEqual(spec.aliases, [])
        free = CommandSpec(command="公告", aliases=["g"], requires_subscription=False)
        self.assertFalse(free.requires_subscription)

    def test_optional_provider_hooks_not_required(self):
        demo = TestSourceProvider()
        self.assertFalse(hasattr(Provider, "variant_summary"))
        self.assertFalse(hasattr(Provider, "option_input_forms"))
        self.assertFalse(hasattr(demo, "variant_summary"))
        self.assertFalse(hasattr(demo, "option_input_forms"))
        self.assertEqual(demo.params[0].options, ["公告", "活动", "日报"])

    def test_demo_declaration(self):
        demo = TestSourceProvider()
        self.assertEqual(demo.id, "demo")
        self.assertEqual(demo.name, "测试订阅源")
        self.assertIn("测试消息", demo.description)
        self.assertIsInstance(demo.capabilities, Capabilities)
        self.assertTrue(demo.capabilities.text)
        self.assertFalse(demo.capabilities.image)
        self.assertFalse(demo.capabilities.gen_prompt)
        self.assertFalse(demo.capabilities.instant_query)
        self.assertFalse(demo.capabilities.event_trigger)
        self.assertEqual([p.type for p in demo.params], ["multiselect", "bool"])
        self.assertEqual(demo.default_schedule.frequency, "daily")
        self.assertEqual(demo.default_schedule.time_hhmm, "09:00")
        self.assertEqual(demo.events, [])
        self.assertTrue(demo.health().ready)

    def test_demo_build_param_steps(self):
        demo = TestSourceProvider()
        steps = build_param_steps(demo, Draft())
        self.assertEqual([s.key for s in steps], ["topics", "detail"])
        self.assertEqual(steps[0].kind, "multiselect")
        self.assertEqual(len(steps[0].options), 3)
        self.assertEqual(steps[0].default, ["公告", "日报"])
        self.assertEqual(steps[1].kind, "bool")
        self.assertTrue(steps[1].default)
        flow = SubscriptionFlow()
        self.assertEqual([s.key for s in flow.build_steps(demo)], ["topics", "detail"])

    def test_build_param_steps_respects_skip_if(self):
        provider = SkipProvider()
        self.assertEqual([s.key for s in build_param_steps(provider, Draft())], ["a", "b"])
        skipped = build_param_steps(provider, Draft(params={"a": False}))
        self.assertEqual([s.key for s in skipped], ["a"])

    def test_parse_control(self):
        self.assertEqual(parse_control(" 退出 "), "quit")
        self.assertEqual(parse_control("Q"), "quit")
        self.assertEqual(parse_control("返回"), "back")
        self.assertEqual(parse_control("b"), "back")
        self.assertEqual(parse_control("默认"), "default")
        self.assertEqual(parse_control("D"), "default")
        self.assertEqual(parse_control("重来"), "restart")
        self.assertEqual(parse_control("帮助"), "help")
        self.assertEqual(parse_control("?"), "help")
        self.assertIsNone(parse_control("1"))
        self.assertIsNone(parse_control(""))

    def test_build_context_defaults(self):
        ctx = BuildContext(params={}, date="2026-12-17")
        self.assertEqual(ctx.config, {})
        self.assertEqual(ctx.frequency, "daily")
        self.assertEqual(ctx.time_hhmm, "08:00")
        self.assertEqual(ctx.weekdays, [])


class DemoBuildTest(unittest.IsolatedAsyncioTestCase):
    async def test_demo_build(self):
        demo = TestSourceProvider()
        ctx = BuildContext(
            params={"topics": ["公告"], "detail": True},
            date="2026-12-17",
            time_hhmm="09:00",
        )
        content = await demo.build(ctx)
        self.assertIsInstance(content, Content)
        self.assertEqual(content.provider_id, "demo")
        self.assertIn("2026-12-17", content.content_key)
        self.assertIn("公告", content.text)
        self.assertEqual(demo.render_text(content), content.text)
        self.assertIsNone(demo.render_image(content))
        self.assertIsNone(demo.build_prompt(content))
        self.assertEqual(await demo.poll_events(ctx), [])
        self.assertEqual(demo.commands(), [])
        self.assertIn("buttons", content.meta)

    async def test_flow_entrypoints_present(self):
        flow = SubscriptionFlow()
        for name in (
            "start_subscribe",
            "start_modify",
            "start_unsubscribe",
            "handle_button",
            "build_steps",
        ):
            self.assertTrue(callable(getattr(flow, name)))
        self.assertEqual(flow.build_steps(TestSourceProvider())[0].key, "topics")
