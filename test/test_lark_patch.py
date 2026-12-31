"""lark-oapi CARD 数据帧补丁与表单 form_value 透传补丁单测。"""

import enum
import json
import sys
import types
import unittest
from unittest import mock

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
                raise RuntimeError(
                    "processor not found, type: im.message.reaction.created_v1"
                )

        self.assertTrue(lark_patch.patch_unhandled_events(FakeDispatcher))
        self.assertTrue(lark_patch.patch_unhandled_events(FakeDispatcher))  # 幂等
        self.assertIsNone(FakeDispatcher()._do_without_validation(b"{}"))

        class OtherErrorDispatcher:
            def _do_without_validation(self, payload):
                raise ValueError("boom")

        lark_patch.patch_unhandled_events(OtherErrorDispatcher)
        with self.assertRaises(ValueError):
            OtherErrorDispatcher()._do_without_validation(b"{}")


class LarkFormValueBridgeTest(unittest.IsolatedAsyncioTestCase):
    def _make_adapter(self, original_data):
        captured = []

        async def original_decode(payload, *args, **kwargs):
            return ("action-1", original_data)

        module = types.ModuleType("fake_lark_adapter")
        module.decode_button_callback_async = original_decode

        class FakeAdapter:
            async def convert_card_action(self, callback):
                payload_dict = (
                    callback if isinstance(callback, dict) else callback.to_dict()
                )
                payload = payload_dict["event"]["action"]["value"]["astrbot_callback"]
                action_id, data = await module.decode_button_callback_async(
                    payload, allow_expired=True
                )
                captured.append((action_id, data))

        return module, FakeAdapter, captured

    async def test_form_value_merged_into_data_as_new_dict(self):
        original_data = {"s": "time", "v": "__form__"}
        module, adapter_cls, captured = self._make_adapter(original_data)
        self.assertTrue(lark_patch.patch_form_value_bridge(adapter_cls, module))
        self.assertTrue(lark_patch.patch_form_value_bridge(adapter_cls, module))  # 幂等

        callback = {
            "header": {"event_id": "evt-1"},
            "event": {
                "action": {
                    "value": {"astrbot_callback": "cb"},
                    "form_value": {"custom_time": "08:30"},
                }
            },
        }
        await adapter_cls().convert_card_action(callback)
        action_id, data = captured[0]
        self.assertEqual(action_id, "action-1")
        self.assertEqual(
            data,
            {
                "s": "time",
                "v": "__form__",
                "__form__": {"custom_time": "08:30"},
            },
        )
        # 原始 data 不应被原地修改
        self.assertEqual(original_data, {"s": "time", "v": "__form__"})

    async def test_data_unchanged_without_form_value(self):
        original_data = {"s": "time", "v": "08:30"}
        module, adapter_cls, captured = self._make_adapter(original_data)
        self.assertTrue(lark_patch.patch_form_value_bridge(adapter_cls, module))

        callback = {
            "header": {"event_id": "evt-2"},
            "event": {"action": {"value": {"astrbot_callback": "cb"}}},
        }
        await adapter_cls().convert_card_action(callback)
        _action_id, data = captured[0]
        self.assertIs(data, original_data)
        self.assertNotIn("__form__", data)

    async def test_sdk_callback_object_uses_lark_json_marshal(self):
        original_data = {"s": "time", "v": "__form__"}
        module, adapter_cls, captured = self._make_adapter(original_data)
        self.assertTrue(lark_patch.patch_form_value_bridge(adapter_cls, module))

        payload_dict = {
            "header": {"event_id": "evt-sdk"},
            "event": {
                "action": {
                    "value": {"astrbot_callback": "cb"},
                    "form_value": {"custom_time": "07:15"},
                }
            },
        }

        class FakeJson:
            @staticmethod
            def marshal(obj):
                return json.dumps(obj.to_dict())

        fake_lark_oapi = types.ModuleType("lark_oapi")
        fake_lark_oapi.JSON = FakeJson
        sdk_callback = types.SimpleNamespace(to_dict=lambda: payload_dict)
        with mock.patch.dict(sys.modules, {"lark_oapi": fake_lark_oapi}):
            await adapter_cls().convert_card_action(sdk_callback)
        _action_id, data = captured[0]
        self.assertEqual(data["__form__"], {"custom_time": "07:15"})

    def test_patch_skips_safely_when_api_missing(self):
        class NoConvert:
            pass

        class HasConvert:
            async def convert_card_action(self, callback):
                return None

        module = types.ModuleType("fake_lark_adapter_missing")
        self.assertFalse(lark_patch.patch_form_value_bridge(NoConvert, module))
        self.assertFalse(lark_patch.patch_form_value_bridge(HasConvert, module))
        self.assertFalse(lark_patch.patch_form_value_bridge(HasConvert, object()))

    def test_install_skips_safely_when_adapter_import_fails(self):
        with mock.patch.dict(
            sys.modules,
            {"astrbot.core.platform.sources.lark.lark_adapter": None},
        ):
            self.assertFalse(lark_patch.install_form_value_bridge())


if __name__ == "__main__":
    unittest.main()
