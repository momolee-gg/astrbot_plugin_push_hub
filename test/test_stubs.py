import unittest

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import ActionRow, Button, ButtonInteraction
from astrbot.api.util import SessionController, SessionFilter, session_waiter
from astrbot.core.utils.session_waiter import SessionFilter as LegacySessionFilter


class MockComponentsTest(unittest.TestCase):
    def test_button_components(self):
        row = ActionRow(
            buttons=[
                Button(
                    id="prov:3",
                    label="江苏",
                    action=Button.CallbackAction(data={"step": "provinces", "v": "江苏"}),
                    style=Button.Style.PRIMARY,
                )
            ],
            fallback_text="请选择省份",
            action_timeout=120,
        )
        self.assertEqual(row.buttons[0].style, "primary")
        self.assertEqual(row.buttons[0].action.data["step"], "provinces")
        self.assertIsNotNone(row.action_expires_at)
        with self.assertRaises(ValueError):
            Button.CallbackAction(data={"bad": float("nan")})
        with self.assertRaises(ValueError):
            ActionRow(
                buttons=[Button(id="x", label="y", action=Button.CallbackAction())],
                action_timeout=0,
            )

    def test_button_interaction_and_filter(self):
        event = AstrMessageEvent(umo="telegram:GroupMessage:1", sender_id="9")
        interaction = ButtonInteraction(
            action_id="hub:a",
            data={"step": "src"},
            interaction_id="i1",
        )
        event.set_button_interaction(interaction)
        self.assertEqual(event.get_button_interaction().interaction_id, "i1")

        @filter.button_action("hub:a")
        def handler(evt):
            return evt

        self.assertEqual(handler(event), event)
        self.assertEqual(handler._button_action_id, "hub:a")


class SessionStubTest(unittest.IsolatedAsyncioTestCase):
    async def test_filter_and_legacy_import(self):
        class SenderScopedFilter(SessionFilter):
            def filter(self, event):
                return f"{event.unified_msg_origin}::{event.get_sender_id()}"

        self.assertIs(LegacySessionFilter, SessionFilter)
        event = AstrMessageEvent(umo="lark:GroupMessage:oc_1", sender_id="u1")
        scoped = SenderScopedFilter().filter(event)
        self.assertEqual(scoped, "lark:GroupMessage:oc_1::u1")

    async def test_session_waiter_and_controller(self):
        @session_waiter(timeout=1, record_history_chains=False)
        async def handler(controller, event):
            return None

        self.assertTrue(callable(handler))
        controller = SessionController()
        controller.keep(5, reset_timeout=True)
        self.assertFalse(controller.future.done())
        controller.stop()
        self.assertTrue(controller.future.done())
        self.assertIsNone(controller.future.result())
