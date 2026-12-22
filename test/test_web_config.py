import json
import os
import tempfile
import unittest

from astrbot.api import web as web_api
from astrbot.api.star import Context
from astrbot_plugin_push_hub.main import PLUGIN_NAME, PushHubPlugin


class WebConfigTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PUSH_HUB_TEST_DATA_ROOT"] = self.tmp.name
        self.config = {"hub": {}, "providers": {}}
        self.context = Context()
        self.plugin = PushHubPlugin(self.context, self.config)
        web_api.request.reset()

    async def asyncTearDown(self):
        await self.plugin.terminate()
        web_api.request.reset()
        os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
        self.tmp.cleanup()

    @staticmethod
    def _json(resp):
        return json.loads(resp.body.decode("utf-8"))

    def test_routes_registered(self):
        routes = {route for route, _method in self.context.web_routes}
        for suffix in (
            "subscriptions/list",
            "subscriptions/item/get",
            "subscriptions/manage",
            "settings/get",
            "settings/save",
            "providers/list",
            "providers/config/get",
            "providers/config/save",
            "providers/toggle",
            "providers/test-send",
            "sessions/list",
            "delivery/logs",
            "delivery/retry",
            "stats/overview",
            "poster-engine/status",
            "poster-engine/install",
            "poster-engine/remove",
            "oil-price/poster-preview",
            "oil-price/poster-style-defaults",
            "oil-price/custom-style/list",
            "oil-price/custom-style/upload",
            "oil-price/custom-style/delete",
            "oil-price/custom-style/example",
        ):
            self.assertIn("/" + PLUGIN_NAME + "/" + suffix, routes)

    async def test_settings_get(self):
        resp = await self.plugin._web_settings_get()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["fields"]), 18)
        field_names = [f["name"] for f in payload["fields"]]
        self.assertNotIn("admin_umos", field_names)
        for name in (
            "image_enable",
            "image_service",
            "image_aspect_ratio",
            "image_timeout",
            "window_force_enable",
        ):
            self.assertIn(name, field_names)
        self.assertEqual(payload["values"]["ui_mode"], "auto")
        self.assertEqual(payload["values"]["max_items_per_target"], 10)
        self.assertTrue(payload["values"]["image_enable"])
        self.assertTrue(payload["values"]["window_force_enable"])
        self.assertEqual(payload["values"]["image_timeout"], 120)

    async def test_settings_save_and_audit(self):
        web_api.request.username = "tester"
        web_api.request._json_payload = {
            "values": {"max_items_per_target": 4, "ui_mode": "buttons"}
        }
        resp = await self.plugin._web_settings_save()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertIn("max_items_per_target", payload["changed"])
        self.assertEqual(self.plugin.prefs.max_items_per_target, 4)
        self.assertEqual(self.plugin.prefs.ui_mode, "buttons")
        self.assertEqual(self.plugin.delivery.prefs.max_items_per_target, 4)
        self.assertEqual(self.config["hub"]["max_items_per_target"], 4)
        rows = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")
        self.assertEqual(rows[0]["action"], "settings_update")
        self.assertEqual(rows[0]["target"], "hub")
        self.assertEqual(rows[0]["actor_id"], "tester")
        detail = json.loads(rows[0]["detail_json"])
        self.assertIn("max_items_per_target", detail["fields"])

    async def test_settings_save_invalid(self):
        web_api.request._json_payload = {"values": {"max_items_per_target": 0}}
        resp = await self.plugin._web_settings_save()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.plugin.prefs.max_items_per_target, 10)
        rows = self.plugin.db.query("SELECT * FROM audit_log")
        self.assertEqual(rows, [])

    async def test_providers_list(self):
        resp = await self.plugin._web_providers_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(len(payload["providers"]), 2)
        self.assertEqual(
            [item["id"] for item in payload["providers"]], ["demo", "oil_price"]
        )
        demo = payload["providers"][0]
        self.assertEqual(demo["id"], "demo")
        self.assertTrue(demo["enabled"])
        self.assertTrue(demo["health"]["ready"])

    async def test_provider_config_get(self):
        web_api.request.query = {"provider_id": "demo"}
        resp = await self.plugin._web_provider_config_get()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["provider"]["id"], "demo")
        names = [f["name"] for f in payload["fields"]]
        self.assertIn("enable", names)
        self.assertIn("token", names)
        self.assertEqual(payload["values"]["token"], "")
        web_api.request.query = {}
        resp = await self.plugin._web_provider_config_get()
        self.assertEqual(resp.status_code, 400)
        web_api.request.query = {"provider_id": "missing"}
        resp = await self.plugin._web_provider_config_get()
        self.assertEqual(resp.status_code, 404)

    async def test_provider_config_save_secret_kept_and_audit(self):
        values = {
            "greeting": "Hi",
            "mode": "详细",
            "include_buttons": True,
            "default_frequency": "daily",
            "default_time": "09:30",
            "token": "s3cret",
        }
        web_api.request._json_payload = {
            "provider_id": "demo",
            "values": values,
        }
        resp = await self.plugin._web_provider_config_save()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["values"]["token"], "********")
        self.assertNotIn("s3cret", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(self.config["providers"]["demo"]["token"], "s3cret")
        self.assertEqual(self.config["providers"]["demo"]["greeting"], "Hi")
        self.assertEqual(self.config["providers"]["demo"]["mode"], "详细")
        self.assertEqual(self.config["providers"]["demo"]["default_time"], "09:30")
        rows = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")
        self.assertEqual(rows[0]["action"], "provider_config_update")
        self.assertEqual(rows[0]["target"], "demo")
        self.assertNotIn("s3cret", rows[0]["detail_json"] or "")

        kept = dict(values)
        kept["token"] = ""
        web_api.request._json_payload = {
            "provider_id": "demo",
            "values": kept,
        }
        resp = await self.plugin._web_provider_config_save()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["changed"], [])
        self.assertEqual(self.config["providers"]["demo"]["token"], "s3cret")

    async def test_provider_config_save_validation(self):
        web_api.request._json_payload = {
            "provider_id": "demo",
            "values": {"default_time": "25:00"},
        }
        resp = await self.plugin._web_provider_config_save()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.config["providers"], {})
        web_api.request._json_payload = {"provider_id": "missing", "values": {}}
        resp = await self.plugin._web_provider_config_save()
        self.assertEqual(resp.status_code, 404)

    def _attach_sender(self):
        sent = []

        async def fake_send_message(umo, chain):
            sent.append((umo, chain))

        self.context.send_message = fake_send_message
        return sent

    async def test_provider_test_send_success_and_audit(self):
        sent = self._attach_sender()
        web_api.request.username = "tester"
        web_api.request._json_payload = {
            "provider_id": "demo",
            "umo": "lark:FriendMessage:ou_1",
        }
        resp = await self.plugin._web_provider_test_send()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["provider_id"], "demo")
        self.assertEqual(payload["umo"], "lark:FriendMessage:ou_1")
        self.assertTrue(payload["sent"])
        self.assertFalse(payload["degraded"])
        self.assertEqual(payload["error"], "")
        self.assertTrue(sent)
        texts = [chain.get_plain_text() for umo, chain in sent if chain.get_plain_text()]
        self.assertTrue(any("测试消息" in t for t in texts))
        self.assertTrue(any("推送频率" in t for t in texts))
        self.assertTrue(any("推送时间" in t for t in texts))
        self.assertTrue(
            any(
                type(comp).__name__ == "ActionRow"
                for _umo, chain in sent
                for comp in getattr(chain, "chain", [])
            ),
            "lark 目标应附带 ActionRow 按钮",
        )
        rows = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")
        self.assertEqual(rows[0]["action"], "provider_test_send")
        self.assertEqual(rows[0]["target"], "demo")
        self.assertEqual(rows[0]["actor_id"], "tester")
        detail = json.loads(rows[0]["detail_json"])
        self.assertEqual(detail["umo"], "lark:FriendMessage:ou_1")
        self.assertTrue(detail["sent"])

    async def test_provider_test_send_validation(self):
        web_api.request._json_payload = {"umo": "lark:FriendMessage:ou_1"}
        resp = await self.plugin._web_provider_test_send()
        self.assertEqual(resp.status_code, 400)
        web_api.request._json_payload = {
            "provider_id": "missing",
            "umo": "lark:FriendMessage:ou_1",
        }
        resp = await self.plugin._web_provider_test_send()
        self.assertEqual(resp.status_code, 404)
        web_api.request._json_payload = {"provider_id": "demo"}
        resp = await self.plugin._web_provider_test_send()
        self.assertEqual(resp.status_code, 400)
        web_api.request._json_payload = {
            "provider_id": "demo",
            "umo": "invalid-target",
        }
        resp = await self.plugin._web_provider_test_send()
        self.assertEqual(resp.status_code, 400)

    async def test_provider_test_send_disabled_provider(self):
        self.config["providers"]["demo"] = {"enable": False}
        web_api.request._json_payload = {
            "provider_id": "demo",
            "umo": "lark:FriendMessage:ou_1",
        }
        resp = await self.plugin._web_provider_test_send()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("内容源已停用", self._json(resp)["error"])

    def test_config_page_has_test_send(self):
        page_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "views",
            "config",
            "index.html",
        )
        with open(page_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("providers/test-send", html)
        self.assertIn("testSendTarget", html)
        self.assertIn("发送测试消息", html)

    async def test_sessions_list(self):
        class FakeDB:
            def __init__(self, records):
                self.records = records
                self.calls = []

            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                self.calls.append((search, limit))
                return self.records

        class Sender:
            def __init__(self, umo, sender_id, sender_name=""):
                self.umo = umo
                self.sender_id = sender_id
                self.sender_name = sender_name

        class Alias:
            def __init__(self, user_alias=""):
                self.user_alias = user_alias
                self.auto_name = ""

        self.context.db = FakeDB(
            [
                (Sender("lark:GroupMessage:oc_1", "u1", "群主"), Alias("研发群")),
                (Sender("lark:GroupMessage:oc_1", "u2", "成员"), None),
                (Sender("aiocqhttp:FriendMessage:9", "u3", "私聊用户"), None),
            ]
        )
        with self.plugin.db.transaction() as conn:
            conn.execute(
                "INSERT INTO seen_sessions (umo, label, kind) VALUES (?, ?, ?)",
                ("telegram:GroupMessage:-100", "TG 群", "group"),
            )
        web_api.request.query = {"search": "", "limit": "50"}
        resp = await self.plugin._web_sessions_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertNotIn("admin_ids_count", payload)
        umos = [item["umo"] for item in payload["sessions"]]
        self.assertIn("lark:GroupMessage:oc_1", umos)
        self.assertIn("aiocqhttp:FriendMessage:9", umos)
        self.assertIn("telegram:GroupMessage:-100", umos)
        group = next(
            item for item in payload["sessions"] if item["umo"] == "lark:GroupMessage:oc_1"
        )
        self.assertNotIn("has_admin", group)
        self.assertNotIn("is_astrbot_admin", group["senders"][0])
        self.assertEqual(group["label"], "研发群")
        self.assertEqual(self.context.db.calls, [("", 50)])

    async def test_sessions_list_search_and_db_failure(self):
        class BrokenDB:
            async def get_umo_senders(self, search="", limit=50, sender_ids=None, offset=0):
                raise RuntimeError("db down")

        self.context.db = BrokenDB()
        web_api.request.query = {"search": "不存在的会话", "limit": "abc"}
        resp = await self.plugin._web_sessions_list()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["sessions"], [])
        self.assertEqual(payload["search"], "不存在的会话")

    async def test_settings_get_includes_platform_options(self):
        resp = await self.plugin._web_settings_get()
        payload = self._json(resp)
        field_meta = next(f for f in payload["fields"] if f["name"] == "button_platforms")
        self.assertEqual(field_meta["widget"], "checkbox_group")
        self.assertTrue(field_meta["options"])
        self.assertTrue(
            any(
                isinstance(option, dict) and option.get("value") == "telegram"
                for option in field_meta["options"]
            )
        )

    async def test_provider_toggle(self):
        web_api.request._json_payload = {"provider_id": "demo", "enabled": False}
        resp = await self.plugin._web_provider_toggle()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["provider"]["enabled"])
        self.assertFalse(self.config["providers"]["demo"]["enable"])
        rows = self.plugin.db.query("SELECT * FROM audit_log ORDER BY id DESC")
        self.assertEqual(rows[0]["action"], "provider_toggle")

    async def test_poster_preview_api_returns_data_uri(self):
        import base64
        from unittest import mock

        png_bytes = b"\x89PNG\r\n\x1a\n-preview-bytes"
        preview_path = os.path.join(self.tmp.name, "red_promo_preview.png")
        with open(preview_path, "wb") as fh:
            fh.write(png_bytes)
        web_api.request.query = {"style": "红色促销"}
        with mock.patch(
            "astrbot_plugin_push_hub.main._poster_preview_path",
            return_value=preview_path,
        ) as path_mock:
            resp = await self.plugin._web_oil_price_poster_preview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["style"], "red_promo")
        self.assertEqual(
            payload["data_uri"],
            "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii"),
        )
        path_mock.assert_called_once_with("red_promo")

    async def test_poster_preview_api_missing_file_and_custom_style(self):
        from unittest import mock

        missing_path = os.path.join(self.tmp.name, "not_created_yet.png")
        web_api.request.query = {"style": "晴空卡通"}
        with mock.patch(
            "astrbot_plugin_push_hub.main._poster_preview_path",
            return_value=missing_path,
        ) as path_mock:
            resp = await self.plugin._web_oil_price_poster_preview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["style"], "sky_cartoon")
        self.assertIn("暂无预览", payload.get("error", ""))
        path_mock.assert_called_once_with("sky_cartoon")

        # 未知自定义风格解析为 red_promo，但预览文件仍不存在时只返回 ok=False 不抛错
        web_api.request.query = {"style": "自定义赛博风格"}
        with mock.patch(
            "astrbot_plugin_push_hub.main._poster_preview_path",
            return_value=missing_path,
        ):
            resp = await self.plugin._web_oil_price_poster_preview()
        self.assertFalse(self._json(resp)["ok"])

    async def test_poster_preview_api_rejects_invalid_and_traversal(self):
        from unittest import mock

        with mock.patch(
            "astrbot_plugin_push_hub.main._poster_preview_path"
        ) as path_mock:
            for bad in ("", "   ", "x" * 65, "../../etc/passwd", "a/b", "a\\b", "红色\n促销"):
                web_api.request.query = {"style": bad}
                resp = await self.plugin._web_oil_price_poster_preview()
                self.assertEqual(resp.status_code, 200)
                payload = self._json(resp)
                self.assertFalse(payload["ok"], bad)
                self.assertEqual(payload["style"], "")
            path_mock.assert_not_called()
        web_api.request._json_payload = {"provider_id": "demo", "enabled": "yes"}
        resp = await self.plugin._web_provider_toggle()
        self.assertEqual(resp.status_code, 400)
