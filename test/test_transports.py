import sys
import unittest
from unittest import mock

from astrbot.api.message_components import ActionRow, Button, Image, Plain
from astrbot_plugin_push_hub.hub.feishu import sign_secret
from astrbot_plugin_push_hub.hub.models import Target
from astrbot_plugin_push_hub.hub.transports import (
    FeishuWebhookTransport,
    TransportRegistry,
    UmoTransport,
    build_default_transports,
)


class FakeContext:
    def __init__(self, exc=None, result=None):
        self.calls = []
        self.exc = exc
        self.result = result

    async def send_message(self, umo, mc):
        if self.exc:
            raise self.exc
        self.calls.append((umo, mc))
        return self.result


class UmoTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_send_text_and_image(self):
        ctx = FakeContext()
        transport = UmoTransport(ctx)
        umo = "telegram:GroupMessage:1"
        target = Target(kind="umo", identity=umo, umo=umo, caps={"text", "image"})
        res = await transport.send_text(target, "你好")
        self.assertTrue(res.ok)
        self.assertEqual(len(ctx.calls), 1)
        recorded_umo, chain = ctx.calls[0]
        self.assertEqual(recorded_umo, umo)
        self.assertEqual(len(chain.chain), 1)
        self.assertIsInstance(chain.chain[0], Plain)
        self.assertEqual(chain.chain[0].text, "你好")
        res = await transport.send_image(target, "/tmp/a.png")
        self.assertTrue(res.ok)
        component = ctx.calls[1][1].chain[0]
        self.assertIsInstance(component, Image)
        self.assertEqual(component.path, "/tmp/a.png")

    async def test_send_text_image_merges_single_chain(self):
        ctx = FakeContext()
        transport = UmoTransport(ctx)
        umo = "telegram:GroupMessage:1"
        target = Target(kind="umo", identity=umo, umo=umo, caps={"text", "image"})
        res = await transport.send_text_image(target, "你好", "/tmp/a.png")
        self.assertTrue(res.ok)
        self.assertEqual(len(ctx.calls), 1)
        recorded_umo, chain = ctx.calls[0]
        self.assertEqual(recorded_umo, umo)
        self.assertEqual(len(chain.chain), 2)
        self.assertIsInstance(chain.chain[0], Plain)
        self.assertEqual(chain.chain[0].text, "你好")
        self.assertIsInstance(chain.chain[1], Image)
        self.assertEqual(chain.chain[1].path, "/tmp/a.png")

    async def test_send_text_image_missing_target_or_context(self):
        transport = UmoTransport(None)
        res = await transport.send_text_image(
            Target(kind="umo", identity="u", umo=None), "你好", "/tmp/a.png"
        )
        self.assertFalse(res.ok)
        self.assertIn("缺少会话标识", res.error)
        res = await transport.send_text_image(
            Target(kind="umo", identity="u", umo="u"), "你好", "/tmp/a.png"
        )
        self.assertFalse(res.ok)
        self.assertIn("上下文未就绪", res.error)

    async def test_missing_target_and_context(self):
        transport = UmoTransport(None)
        res = await transport.send_text(Target(kind="umo", identity="u", umo=None), "x")
        self.assertFalse(res.ok)
        self.assertIn("缺少会话标识", res.error)
        res = await transport.send_text(Target(kind="umo", identity="u", umo="u"), "x")
        self.assertFalse(res.ok)
        self.assertIn("上下文未就绪", res.error)

    async def test_send_failure(self):
        ctx = FakeContext(exc=RuntimeError("boom"))
        transport = UmoTransport(ctx)
        target = Target(kind="umo", identity="u", umo="u")
        res = await transport.send_text(target, "x")
        self.assertFalse(res.ok)
        self.assertIn("boom", res.error)

    async def test_sender_returning_false_is_failure(self):
        ctx = FakeContext(result=False)
        transport = UmoTransport(ctx)
        target = Target(kind="umo", identity="u", umo="u")
        res = await transport.send_text(target, "x")
        self.assertFalse(res.ok)
        self.assertFalse(res.permanent)
        self.assertEqual(res.sent_parts, 0)
        # 与异常路径一致的失败语义：未发出任何片段且非永久错误 → 可重试
        self.assertTrue(res.retryable)
        self.assertIn("平台返回未成功", res.error)
        res2 = await transport.send_text_image(target, "x", "/tmp/a.png")
        self.assertFalse(res2.ok)
        self.assertIn("平台返回未成功", res2.error)
        res3 = await transport.send_buttons(target, [[{"label": "A", "data": {}}]])
        self.assertFalse(res3.ok)
        self.assertIn("平台返回未成功", res3.error)

    async def test_sender_none_result_treated_as_success(self):
        ctx = FakeContext(result=None)
        transport = UmoTransport(ctx)
        target = Target(kind="umo", identity="u", umo="u")
        res = await transport.send_text(target, "x")
        self.assertTrue(res.ok)
        self.assertEqual(len(ctx.calls), 1)

    async def test_send_buttons_uses_shared_normalization(self):
        # 按钮校验统一走 render.normalize_button_rows：不可 JSON 序列化的 data 被丢弃，
        # 默认 id 仍为 hub_b_<行号>_<按钮下标>
        ctx = FakeContext()
        transport = UmoTransport(ctx)
        target = Target(kind="umo", identity="u", umo="u")
        rows = [
            [
                {"label": "坏", "data": {"bad": object()}},
                {"label": "好", "data": {"ok": 1}, "style": "weird"},
            ]
        ]
        res = await transport.send_buttons(target, rows)
        self.assertTrue(res.ok)
        buttons = ctx.calls[0][1].chain[0].buttons
        self.assertEqual([b.label for b in buttons], ["好"])
        self.assertEqual(buttons[0].id, "hub_b_1_0")
        self.assertEqual(buttons[0].style, Button.Style.DEFAULT)

    async def test_send_buttons_builds_action_rows_and_buttons(self):
        ctx = FakeContext()
        transport = UmoTransport(ctx)
        self.assertTrue(transport.supports_buttons)
        umo = "telegram:GroupMessage:1"
        target = Target(kind="umo", identity=umo, umo=umo, caps={"text"})
        rows = [
            [
                {
                    "id": "b1",
                    "label": "确认",
                    "data": {"s": "confirm", "c": "confirm"},
                    "style": "success",
                },
                {
                    "id": "",
                    "label": "取消",
                    "data": {"s": "confirm", "c": "quit"},
                    "style": "weird",
                },
            ],
            [{"id": "b3", "label": "默认", "data": {"s": "topics", "c": "default"}}],
        ]
        res = await transport.send_buttons(target, rows, timeout=30)
        self.assertTrue(res.ok)
        self.assertEqual(len(ctx.calls), 1)
        recorded_umo, chain = ctx.calls[0]
        self.assertEqual(recorded_umo, umo)
        self.assertEqual(len(chain.chain), 2)
        first, second = chain.chain
        self.assertIsInstance(first, ActionRow)
        self.assertIsInstance(second, ActionRow)
        self.assertEqual(first.action_timeout, 30.0)
        self.assertEqual(len(first.buttons), 2)
        self.assertIsInstance(first.buttons[0], Button)
        self.assertEqual(first.buttons[0].id, "b1")
        self.assertEqual(first.buttons[0].label, "确认")
        self.assertEqual(first.buttons[0].style, Button.Style.SUCCESS)
        self.assertEqual(first.buttons[0].action.data, {"s": "confirm", "c": "confirm"})
        self.assertEqual(first.buttons[1].id, "hub_b_1_1")
        self.assertEqual(first.buttons[1].style, Button.Style.DEFAULT)
        self.assertEqual(second.buttons[0].id, "b3")
        self.assertEqual(second.buttons[0].style, Button.Style.DEFAULT)

    async def test_send_buttons_timeout_only_positive(self):
        ctx = FakeContext()
        transport = UmoTransport(ctx)
        target = Target(kind="umo", identity="u", umo="u")
        rows = [[{"label": "A", "data": {"s": "k", "v": 1}}]]
        res = await transport.send_buttons(target, rows, timeout=0)
        self.assertTrue(res.ok)
        self.assertIsNone(ctx.calls[0][1].chain[0].action_timeout)
        res = await transport.send_buttons(target, rows, timeout=-5)
        self.assertTrue(res.ok)
        self.assertIsNone(ctx.calls[1][1].chain[0].action_timeout)
        res = await transport.send_buttons(target, rows)
        self.assertTrue(res.ok)
        self.assertIsNone(ctx.calls[2][1].chain[0].action_timeout)

    async def test_send_buttons_skips_empty_rows_and_invalid_buttons(self):
        ctx = FakeContext()
        transport = UmoTransport(ctx)
        target = Target(kind="umo", identity="u", umo="u")
        rows = [[], [{"label": "", "data": {}}], [{"label": "X", "data": {}}]]
        res = await transport.send_buttons(target, rows, timeout=12)
        self.assertTrue(res.ok)
        self.assertEqual(len(ctx.calls), 1)
        self.assertEqual(len(ctx.calls[0][1].chain), 1)
        self.assertEqual(ctx.calls[0][1].chain[0].buttons[0].label, "X")
        res = await transport.send_buttons(target, [])
        self.assertTrue(res.ok)
        self.assertEqual(len(ctx.calls), 1)

    async def test_send_buttons_missing_target_or_context(self):
        transport = UmoTransport(FakeContext())
        res = await transport.send_buttons(Target(kind="umo", identity="u", umo=None), [])
        self.assertTrue(res.ok)
        res = await transport.send_buttons(
            Target(kind="umo", identity="u", umo=None), [[{"label": "A", "data": {}}]]
        )
        self.assertFalse(res.ok)
        self.assertIn("缺少会话标识", res.error)
        res = await UmoTransport(None).send_buttons(
            Target(kind="umo", identity="u", umo="u"), [[{"label": "A", "data": {}}]]
        )
        self.assertFalse(res.ok)
        self.assertIn("上下文未就绪", res.error)

    async def test_send_buttons_context_failure(self):
        ctx = FakeContext(exc=RuntimeError("boom"))
        transport = UmoTransport(ctx)
        target = Target(kind="umo", identity="u", umo="u")
        res = await transport.send_buttons(target, [[{"label": "A", "data": {}}]])
        self.assertFalse(res.ok)
        self.assertIn("boom", res.error)

    async def test_send_buttons_missing_components_permanent(self):
        transport = UmoTransport(FakeContext())
        target = Target(kind="umo", identity="u", umo="u")
        with mock.patch.dict(sys.modules, {"astrbot.api.message_components": None}):
            res = await transport.send_buttons(target, [[{"label": "A", "data": {}}]])
        self.assertFalse(res.ok)
        self.assertTrue(res.permanent)
        self.assertIn("不支持按钮组件", res.error)


class FeishuWebhookTransportTest(unittest.IsolatedAsyncioTestCase):
    def _target(self, webhook=None):
        return Target(
            kind="feishu_webhook",
            identity="x",
            webhook=webhook
            if webhook is not None
            else {
                "kind": "webhook",
                "url": "https://open.feishu.cn/open-apis/bot/v2/hook/x",
            },
            caps={"text"},
        )

    async def test_send_text_uses_sender(self):
        calls = []

        def fake_sender(webhook, text):
            calls.append((webhook, text))

        transport = FeishuWebhookTransport(sender=fake_sender)
        target = self._target(
            {
                "kind": "webhook",
                "url": "https://open.feishu.cn/open-apis/bot/v2/hook/x",
                "secret": "s",
            }
        )
        res = await transport.send_text(target, "hi")
        self.assertTrue(res.ok)
        self.assertEqual(calls, [(target.webhook, "hi")])
        self.assertFalse(transport.supports_image)
        self.assertFalse(transport.supports_buttons)
        self.assertFalse(hasattr(transport, "send_buttons"))
        # 飞书 webhook 通道维持仅文字：不提供图文合并发送能力
        self.assertFalse(hasattr(transport, "send_text_image"))
        res = await transport.send_image(target, "/tmp/x.png")
        self.assertFalse(res.ok)
        self.assertIn("仅支持文字", res.error)

    async def test_send_failure_and_missing_url(self):
        def bad_sender(webhook, text):
            raise RuntimeError("net down")

        transport = FeishuWebhookTransport(sender=bad_sender)
        res = await transport.send_text(self._target(), "hi")
        self.assertFalse(res.ok)
        self.assertIn("net down", res.error)
        res = await transport.send_text(self._target(webhook={}), "hi")
        self.assertFalse(res.ok)
        self.assertIn("缺少地址", res.error)


class RegistryTest(unittest.TestCase):
    def test_default_registry(self):
        registry = build_default_transports(FakeContext())
        self.assertIn("umo", registry)
        self.assertIn("feishu_webhook", registry)
        self.assertEqual(len(registry), 2)
        self.assertEqual(sorted(registry.kinds()), ["feishu_webhook", "umo"])
        self.assertIsInstance(registry.get("umo"), UmoTransport)
        self.assertIsInstance(registry.require("feishu_webhook"), FeishuWebhookTransport)
        self.assertIsNone(registry.get("missing"))
        with self.assertRaises(KeyError):
            registry.require("missing")

    def test_duplicate_and_invalid(self):
        registry = TransportRegistry()
        registry.register(UmoTransport())
        with self.assertRaises(ValueError):
            registry.register(UmoTransport())

        class Bad:
            target_kinds = frozenset()

        with self.assertRaises(ValueError):
            registry.register(Bad())

    def test_feishu_sign_secret(self):
        sig = sign_secret("secret", 1234567890)
        self.assertIsInstance(sig, str)
        self.assertGreater(len(sig), 10)
