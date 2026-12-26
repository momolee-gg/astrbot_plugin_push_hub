"""lark-oapi CARD 数据帧补丁单测：MessageType 映射与幂等。"""

import enum
import unittest

from astrbot_plugin_push_hub.hub import lark_patch


class FakeMessageType(enum.Enum):
    EVENT = "event"
    CARD = "card"
    PING = "ping"
    PONG = "pong"


class LarkCardFramePatchTest(unittest.TestCase):
    def test_patch_maps_card_to_event_for_existing_dispatch(self):
        class FakeClient:
            async def _handle_data_frame(self, frame):
                return "handled"

        assert FakeMessageType("card") is FakeMessageType.CARD
        self.assertTrue(lark_patch.patch_client_class(FakeClient, FakeMessageType))
        self.assertTrue(lark_patch.patch_client_class(FakeClient, FakeMessageType))  # 幂等

        # MessageType("card") 现在解析为 EVENT，SDK 的 EVENT 分支即可分发卡片回调，
        # 且请求头不需要改动（响应帧仍回写 type=card）。
        self.assertIs(FakeMessageType("card"), FakeMessageType.EVENT)
        self.assertIs(FakeMessageType("event"), FakeMessageType.EVENT)
        self.assertIs(FakeMessageType("ping"), FakeMessageType.PING)

    def test_patch_skips_when_handler_or_enum_unavailable(self):
        class EmptyClient:
            pass

        self.assertFalse(lark_patch.patch_client_class(EmptyClient, FakeMessageType))
        self.assertFalse(lark_patch.patch_client_class(None, FakeMessageType))

        class HasHandler:
            async def _handle_data_frame(self, frame):
                return None

        self.assertFalse(lark_patch.patch_client_class(HasHandler, None))
        self.assertFalse(lark_patch.patch_client_class(HasHandler, object))

    def test_patch_unhandled_events_acks_processor_not_found(self):
        class FakeDispatcher:
            def _do_without_validation(self, payload):
                raise RuntimeError("processor not found, type: im.message.reaction.created_v1")

        self.assertTrue(lark_patch.patch_unhandled_events(FakeDispatcher))
        self.assertTrue(lark_patch.patch_unhandled_events(FakeDispatcher))  # 幂等
        self.assertIsNone(FakeDispatcher()._do_without_validation(b"{}"))

        class OtherErrorDispatcher:
            def _do_without_validation(self, payload):
                raise ValueError("boom")

        lark_patch.patch_unhandled_events(OtherErrorDispatcher)
        with self.assertRaises(ValueError):
            OtherErrorDispatcher()._do_without_validation(b"{}")


if __name__ == "__main__":
    unittest.main()
