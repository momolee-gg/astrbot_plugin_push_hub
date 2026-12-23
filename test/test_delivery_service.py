import unittest
from types import SimpleNamespace

from astrbot_plugin_push_hub.hub.delivery import DeliveryService, split_text
from astrbot_plugin_push_hub.hub.models import (
    RenderedContent,
    SendResult,
    Target,
)
from astrbot_plugin_push_hub.hub.transports import TransportRegistry


class RecordingTransport:
    target_kinds = frozenset({"umo"})
    supports_image = True

    def __init__(self, max_text_len=4000, fail_on=None, exc_on=None):
        self.max_text_len = max_text_len
        self.fail_on = fail_on
        self.exc_on = exc_on
        self.calls = []

    async def send_text(self, target, text):
        self.calls.append(("text", text))
        if self.exc_on and self.exc_on("text", text):
            raise RuntimeError("transport crashed")
        if self.fail_on and self.fail_on("text", text):
            return SendResult(False, "text failed")
        return SendResult(True)

    async def send_image(self, target, image_path, caption=""):
        self.calls.append(("image", image_path))
        if self.exc_on and self.exc_on("image", image_path):
            raise RuntimeError("transport crashed")
        if self.fail_on and self.fail_on("image", image_path):
            return SendResult(False, "image failed")
        return SendResult(True)

    async def send_text_image(self, target, text, image_path):
        self.calls.append(("text_image", text, image_path))
        if self.exc_on and self.exc_on("text_image", image_path):
            raise RuntimeError("transport crashed")
        if self.fail_on and self.fail_on("text_image", image_path):
            return SendResult(False, "image failed")
        return SendResult(True)


class SplitTransport:
    """仅实现 send_text / send_image 的自定义通道：不提供图文合并发送。"""

    target_kinds = frozenset({"umo"})
    supports_image = True
    max_text_len = 4000

    def __init__(self):
        self.calls = []

    async def send_text(self, target, text):
        self.calls.append(("text", text))
        return SendResult(True)

    async def send_image(self, target, image_path, caption=""):
        self.calls.append(("image", image_path))
        return SendResult(True)


class TextOnlyTransport(RecordingTransport):
    supports_image = False

    async def send_image(self, target, image_path, caption=""):
        self.calls.append(("image", image_path))
        return SendResult(False, "no image")


class ButtonTransport(RecordingTransport):
    supports_buttons = True

    def __init__(self, max_text_len=4000, fail_buttons=False, exc_buttons=False):
        super().__init__(max_text_len=max_text_len)
        self.fail_buttons = fail_buttons
        self.exc_buttons = exc_buttons
        self.button_calls = []

    async def send_buttons(self, target, rows, timeout=None):
        self.calls.append(("buttons", rows, timeout))
        self.button_calls.append((target, rows, timeout))
        if self.exc_buttons:
            raise RuntimeError("buttons crashed")
        if self.fail_buttons:
            return SendResult(False, "buttons failed")
        return SendResult(True)


class RichButtonTransport(ButtonTransport):
    """支持 send_rich（文本 + 按钮合并发送）的按钮通道。"""

    def __init__(self, max_text_len=4000, fail_rich=False):
        super().__init__(max_text_len=max_text_len)
        self.fail_rich = fail_rich

    async def send_rich(self, target, text, rows, timeout=None):
        self.calls.append(("rich", text, rows, timeout))
        if self.fail_rich:
            return SendResult(False, "rich failed")
        return SendResult(True)


def make_umo(caps=("text", "image")):
    return Target(kind="umo", identity="u", umo="u", caps=set(caps))


def make_prefs(ui_mode="auto", button_platforms=("telegram",), timeout=30):
    return SimpleNamespace(
        ui_mode=ui_mode,
        button_platforms=list(button_platforms),
        button_action_timeout=timeout,
    )


def make_platform_umo(umo="telegram:GroupMessage:1", caps=("text",)):
    return Target(kind="umo", identity=umo, umo=umo, caps=set(caps))


BUTTON_ROWS = [
    [
        {
            "id": "ok",
            "label": "确认",
            "data": {"s": "confirm", "c": "confirm"},
            "style": "success",
        }
    ]
]


def registry_with(transport):
    registry = TransportRegistry()
    registry.register(transport)
    return registry


class SendResultTest(unittest.TestCase):
    def test_retryable_only_when_nothing_sent(self):
        self.assertTrue(SendResult(False).retryable)
        self.assertFalse(SendResult(False, sent_parts=1).retryable)
        self.assertFalse(SendResult(True).retryable)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.transport = RecordingTransport()
        self.service = DeliveryService(registry_with(self.transport))

    def test_plan_matrix(self):
        image_target = make_umo()
        text_target = make_umo(("text",))
        parts = self.service.plan(
            RenderedContent(text="正文", form="text_only"), image_target
        )
        self.assertEqual([p.kind for p in parts], ["text"])

        parts = self.service.plan(
            RenderedContent(text="正文", image_path="/x.png", form="text_then_image"),
            image_target,
        )
        self.assertEqual([p.kind for p in parts], ["text", "image"])

        parts = self.service.plan(
            RenderedContent(text="正文", image_path="/x.png", form="text_then_image"),
            text_target,
        )
        self.assertEqual([p.kind for p in parts], ["text"])

        parts = self.service.plan(
            RenderedContent(text="正文", image_path="/x.png", form="image_only"),
            image_target,
        )
        self.assertEqual([p.kind for p in parts], ["image"])

        parts = self.service.plan(
            RenderedContent(text="正文", image_path="/x.png", form="image_only"),
            text_target,
        )
        self.assertEqual([p.kind for p in parts], ["text"])
        self.assertEqual(parts[0].text, "正文")

        parts = self.service.plan(
            RenderedContent(text="正文", form="text_then_image", degraded=True),
            image_target,
        )
        self.assertEqual([p.kind for p in parts], ["text"])

        parts = self.service.plan(
            RenderedContent(text="正文", form="image_only"), image_target
        )
        self.assertEqual([p.kind for p in parts], ["text"])

        self.assertEqual(
            self.service.plan(RenderedContent(text="", form="text_only"), image_target),
            [],
        )

    def test_split_text(self):
        self.assertEqual(split_text("", 10), [])
        self.assertEqual(split_text("abc", 10), ["abc"])
        text = "line1\nline2\nline3\nline4\n"
        chunks = split_text(text, 12)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk) <= 12 for chunk in chunks))
        hard = "a" * 25
        self.assertEqual(split_text(hard, 10), ["a" * 10, "a" * 10, "a" * 5])
        spaced = "alpha beta gamma delta"
        chunks = split_text(spaced, 12)
        self.assertEqual("".join(chunks), spaced)
        self.assertTrue(all(len(chunk) <= 12 for chunk in chunks))


class PlanButtonsTest(unittest.TestCase):
    def setUp(self):
        self.transport = ButtonTransport()

    def _plan(self, rendered, target, prefs):
        service = DeliveryService(registry_with(self.transport), prefs=prefs)
        return service.plan(rendered, target)

    def test_buttons_planned_when_target_allowed(self):
        rendered = RenderedContent(text="正文", form="text_only", buttons=BUTTON_ROWS)
        parts = self._plan(rendered, make_platform_umo(), make_prefs())
        self.assertEqual([p.kind for p in parts], ["text", "buttons"])
        self.assertEqual(parts[1].rows, BUTTON_ROWS)

    def test_buttons_allowed_after_image_part(self):
        rendered = RenderedContent(
            text="正文",
            image_path="/tmp/a.png",
            form="text_then_image",
            buttons=BUTTON_ROWS,
        )
        parts = self._plan(
            rendered, make_platform_umo(caps=("text", "image")), make_prefs()
        )
        self.assertEqual([p.kind for p in parts], ["text", "image", "buttons"])

    def test_buttons_allowed_case_insensitive_platform(self):
        rendered = RenderedContent(text="正文", buttons=BUTTON_ROWS)
        target = make_platform_umo(umo="Telegram:GroupMessage:1")
        parts = self._plan(rendered, target, make_prefs(button_platforms=["Telegram"]))
        self.assertEqual([p.kind for p in parts], ["text", "buttons"])

    def test_buttons_skipped_without_prefs(self):
        rendered = RenderedContent(text="正文", buttons=BUTTON_ROWS)
        service = DeliveryService(registry_with(self.transport))
        parts = service.plan(rendered, make_platform_umo())
        self.assertEqual([p.kind for p in parts], ["text"])

    def test_buttons_skipped_when_ui_mode_text(self):
        rendered = RenderedContent(text="正文", buttons=BUTTON_ROWS)
        parts = self._plan(rendered, make_platform_umo(), make_prefs(ui_mode="text"))
        self.assertEqual([p.kind for p in parts], ["text"])

    def test_buttons_skipped_when_platform_not_whitelisted(self):
        rendered = RenderedContent(text="正文", buttons=BUTTON_ROWS)
        target = make_platform_umo(umo="wechat:GroupMessage:1")
        parts = self._plan(rendered, target, make_prefs(button_platforms=["telegram"]))
        self.assertEqual([p.kind for p in parts], ["text"])

    def test_buttons_skipped_for_non_umo_target(self):
        rendered = RenderedContent(text="正文", buttons=BUTTON_ROWS)
        target = Target(kind="feishu_webhook", identity="x", caps={"text"})
        parts = self._plan(rendered, target, make_prefs())
        self.assertEqual([p.kind for p in parts], ["text"])

    def test_no_buttons_means_no_part(self):
        rendered = RenderedContent(text="正文", form="text_only")
        parts = self._plan(rendered, make_platform_umo(), make_prefs())
        self.assertEqual([p.kind for p in parts], ["text"])


class DeliveryServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_deliver_text_then_image_merged_single_chain(self):
        transport = RecordingTransport()
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(
            text="正文", image_path="/tmp/a.png", form="text_then_image"
        )
        item = SimpleNamespace(id=1, provider_id="demo")
        result = await service.deliver(
            item=item,
            target=make_umo(),
            rendered=rendered,
            content_key="demo:k",
            scheduled_date="2026-12-17",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.sent_parts, 2)
        self.assertEqual(result.total_parts, 2)
        # 通道支持 send_text_image 时，文字与图片合并为同一条消息链发送，不拆两条
        self.assertEqual(transport.calls, [("text_image", "正文", "/tmp/a.png")])

    async def test_deliver_text_image_without_merge_method_falls_back_to_split(self):
        transport = SplitTransport()
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(
            text="正文", image_path="/tmp/a.png", form="text_then_image"
        )
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertEqual(result.sent_parts, 2)
        self.assertEqual(result.total_parts, 2)
        self.assertEqual(transport.calls, [("text", "正文"), ("image", "/tmp/a.png")])

    async def test_deliver_long_text_image_merges_last_chunk(self):
        transport = RecordingTransport(max_text_len=5)
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(
            text="abcdefghijkl", image_path="/tmp/a.png", form="text_then_image"
        )
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        # 发送单元口径：2 个前置文本分片各 1 + 合并链（文本 + 图片）2 = 4，total 同为 4
        self.assertEqual(result.sent_parts, 4)
        self.assertEqual(result.total_parts, 4)
        self.assertEqual(
            transport.calls,
            [
                ("text", "abcde"),
                ("text", "fghij"),
                ("text_image", "kl", "/tmp/a.png"),
            ],
        )

    async def test_image_only_target_degrades_to_text(self):
        transport = RecordingTransport()
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(text="正文", image_path="/tmp/a.png", form="image_only")
        result = await service.send_now(target=make_umo(("text",)), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertTrue(result.degraded)
        self.assertEqual(transport.calls, [("text", "正文")])

    async def test_merged_send_failure_retryable_when_nothing_sent(self):
        transport = RecordingTransport(fail_on=lambda kind, arg: kind == "text_image")
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(
            text="正文", image_path="/tmp/a.png", form="text_then_image"
        )
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertEqual(result.sent_parts, 0)
        self.assertEqual(result.total_parts, 2)
        self.assertTrue(result.retryable)
        self.assertIn("image failed", result.error)

    async def test_split_transport_image_failure_not_retryable(self):
        transport = SplitTransport()

        async def fail_image(target, image_path, caption=""):
            transport.calls.append(("image", image_path))
            return SendResult(False, "image failed")

        transport.send_image = fail_image
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(
            text="正文", image_path="/tmp/a.png", form="text_then_image"
        )
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertEqual(result.sent_parts, 1)
        self.assertEqual(result.total_parts, 2)
        self.assertFalse(result.retryable)
        self.assertIn("image failed", result.error)

    async def test_first_part_exception_is_retryable(self):
        transport = RecordingTransport(exc_on=lambda kind, arg: True)
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(text="正文", form="text_only")
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertEqual(result.sent_parts, 0)
        self.assertTrue(result.retryable)
        self.assertIn("transport crashed", result.error)

    async def test_long_text_chunked(self):
        transport = RecordingTransport(max_text_len=5)
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(text="abcdefghijkl", form="text_only")
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertEqual([call[1] for call in transport.calls], ["abcde", "fghij", "kl"])
        # 文本按分片计发送单元：3 片 → sent_parts = total_parts = 3
        self.assertEqual(result.sent_parts, 3)
        self.assertEqual(result.total_parts, 3)

    async def test_unknown_target_kind(self):
        service = DeliveryService(TransportRegistry())
        target = Target(kind="weird", identity="x")
        result = await service.send_now(target=target, rendered=RenderedContent(text="hi"))
        self.assertFalse(result.ok)
        self.assertIn("不支持", result.error)
        self.assertFalse(result.retryable)

    async def test_transport_without_image_support_errors(self):
        transport = TextOnlyTransport()
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(text="正文", image_path="/tmp/a.png", form="image_only")
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertIn("不支持图片", result.error)
        self.assertEqual(result.sent_parts, 0)

    async def test_buttons_sent_after_text(self):
        transport = ButtonTransport()
        service = DeliveryService(registry_with(transport), prefs=make_prefs(timeout=45))
        rendered = RenderedContent(text="正文", form="text_only", buttons=BUTTON_ROWS)
        result = await service.send_now(target=make_platform_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertFalse(result.degraded)
        self.assertEqual(result.sent_parts, 2)
        self.assertEqual(result.total_parts, 2)
        self.assertEqual(transport.calls, [("text", "正文"), ("buttons", BUTTON_ROWS, 45)])

    async def test_buttons_not_sent_when_target_not_allowed(self):
        transport = ButtonTransport()
        service = DeliveryService(registry_with(transport), prefs=make_prefs())
        rendered = RenderedContent(text="正文", form="text_only", buttons=BUTTON_ROWS)
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertFalse(result.degraded)
        self.assertEqual(result.sent_parts, 1)
        self.assertEqual(transport.calls, [("text", "正文")])

    async def test_buttons_skipped_degraded_when_transport_unsupported(self):
        transport = RecordingTransport()
        service = DeliveryService(registry_with(transport), prefs=make_prefs())
        rendered = RenderedContent(text="正文", form="text_only", buttons=BUTTON_ROWS)
        result = await service.send_now(target=make_platform_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertTrue(result.degraded)
        self.assertEqual(result.sent_parts, 1)
        self.assertEqual(result.total_parts, 2)
        self.assertEqual(transport.calls, [("text", "正文")])

    async def test_buttons_skipped_degraded_when_no_send_buttons_method(self):
        class NoButtonMethodTransport(RecordingTransport):
            supports_buttons = True

        transport = NoButtonMethodTransport()
        service = DeliveryService(registry_with(transport), prefs=make_prefs())
        rendered = RenderedContent(text="正文", form="text_only", buttons=BUTTON_ROWS)
        result = await service.send_now(target=make_platform_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertTrue(result.degraded)
        self.assertEqual(result.sent_parts, 1)
        self.assertEqual(transport.calls, [("text", "正文")])

    async def test_send_buttons_failure_not_retried(self):
        transport = ButtonTransport(fail_buttons=True)
        service = DeliveryService(registry_with(transport), prefs=make_prefs())
        rendered = RenderedContent(text="正文", form="text_only", buttons=BUTTON_ROWS)
        result = await service.send_now(target=make_platform_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertIn("buttons failed", result.error)
        self.assertEqual(result.sent_parts, 1)
        self.assertEqual(result.total_parts, 2)
        self.assertFalse(result.retryable)
        self.assertEqual(len(transport.button_calls), 1)

    async def test_split_text_failure_mid_chunks_counts_sent_prefix(self):
        transport = RecordingTransport(
            max_text_len=5, fail_on=lambda kind, text: text == "fghij"
        )
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(text="abcdefghijkl", form="text_only")
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        # 第 1 片已发出：前缀分片计入 sent_parts，故不可整条重试（避免重复发送）
        self.assertEqual(result.sent_parts, 1)
        self.assertEqual(result.total_parts, 3)
        self.assertFalse(result.retryable)

    async def test_merged_image_failure_counts_prefix_chunks(self):
        transport = RecordingTransport(
            max_text_len=5, fail_on=lambda kind, arg: kind == "text_image"
        )
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(
            text="abcdefghijkl", image_path="/tmp/a.png", form="text_then_image"
        )
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertEqual(result.sent_parts, 2)
        self.assertEqual(result.total_parts, 4)
        self.assertFalse(result.retryable)

    async def test_merged_text_buttons_long_text_counts_prefix_chunks(self):
        transport = RichButtonTransport(max_text_len=5)
        service = DeliveryService(registry_with(transport), prefs=make_prefs(timeout=45))
        rendered = RenderedContent(text="abcdefghij", form="text_only", buttons=BUTTON_ROWS)
        result = await service.send_now(target=make_platform_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        # 前置文本分片 1 + 合并链（文本 + 按钮）2 = 3
        self.assertEqual(result.sent_parts, 3)
        self.assertEqual(result.total_parts, 3)
        self.assertEqual(
            transport.calls,
            [("text", "abcde"), ("rich", "fghij", BUTTON_ROWS, 45)],
        )

    async def test_image_only_without_text_or_image_is_permanent_failure(self):
        transport = RecordingTransport()
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(text="", image_path=None, form="image_only")
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertTrue(result.permanent)
        self.assertFalse(result.retryable)
        self.assertEqual(result.sent_parts, 0)
        self.assertIn("无可发送内容", result.error)
        self.assertEqual(transport.calls, [])

    async def test_image_only_missing_image_with_text_marks_degraded(self):
        transport = RecordingTransport()
        service = DeliveryService(registry_with(transport))
        rendered = RenderedContent(text="正文", form="image_only")
        result = await service.send_now(target=make_umo(), rendered=rendered)
        self.assertTrue(result.ok)
        self.assertTrue(result.degraded)
        self.assertEqual(transport.calls, [("text", "正文")])

    async def test_send_buttons_exception_returns_failed(self):
        transport = ButtonTransport(exc_buttons=True)
        service = DeliveryService(registry_with(transport), prefs=make_prefs())
        rendered = RenderedContent(text="正文", form="text_only", buttons=BUTTON_ROWS)
        result = await service.send_now(target=make_platform_umo(), rendered=rendered)
        self.assertFalse(result.ok)
        self.assertIn("buttons crashed", result.error)
        self.assertFalse(result.retryable)
        self.assertEqual(result.sent_parts, 1)
