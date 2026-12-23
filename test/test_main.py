import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import ButtonInteraction
from astrbot.api.star import Context
from astrbot_plugin_push_hub.handlers import ButtonsMixin, CommandsMixin
from astrbot_plugin_push_hub.main import CLOSED_ERROR_MESSAGE, PLUGIN_NAME, PushHubPlugin


def _chain_types(chain):
    return [type(comp).__name__ for comp in getattr(chain, "chain", [])]


def _action_row_button_labels(chain):
    labels = []
    for comp in getattr(chain, "chain", []):
        if type(comp).__name__ == "ActionRow":
            for button in getattr(comp, "buttons", []):
                labels.append(str(getattr(button, "label", "")))
    return labels


class MainPluginTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PUSH_HUB_TEST_DATA_ROOT"] = self.tmp.name
        self.context = Context()
        self.plugin = PushHubPlugin(self.context, {"hub": {}})

    async def asyncTearDown(self):
        await self.plugin.terminate()
        os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
        self.tmp.cleanup()

    def _attach_sender(self):
        sent = []

        async def fake_send_message(umo, chain):
            sent.append((umo, chain))

        self.context.send_message = fake_send_message
        return sent

    def test_routes_and_db(self):
        list_key = (f"/{PLUGIN_NAME}/subscriptions/list", "GET")
        manage_key = (f"/{PLUGIN_NAME}/subscriptions/manage", "POST")
        test_send_key = (f"/{PLUGIN_NAME}/providers/test-send", "POST")
        self.assertIn(list_key, self.context.web_routes)
        self.assertIn(manage_key, self.context.web_routes)
        self.assertIn(test_send_key, self.context.web_routes)
        self.assertEqual(
            self.context.web_routes[test_send_key][0],
            self.plugin._web_provider_test_send,
        )
        self.assertEqual(
            self.context.web_routes[list_key][0],
            self.plugin._web_subscriptions_list,
        )
        db_path = os.path.join(self.tmp.name, "plugin_data", PLUGIN_NAME, "hub.db")
        self.assertTrue(os.path.exists(db_path))
        self.assertIn("demo", self.plugin.registry.ids())
        self.assertIn("umo", self.plugin.transports)
        self.assertIn("feishu_webhook", self.plugin.transports)
        self.assertIsNotNone(self.plugin.delivery)
        self.assertIsNotNone(self.plugin.renderer)
        self.assertIsNotNone(self.plugin.flow)
        self.assertIsNotNone(self.plugin.scheduler)

    def test_handlers_defined_in_plugin_module(self):
        # AstrBot 4.x 按 handler.__module__ == 插件类模块精确绑定处理器：被装饰的处理器
        # 必须直接定义在 main.PushHubPlugin 类体中（不能留在子包 Mixin 里），否则
        # 6 条指令 / 内容源命令分发 / 按钮回调在真实加载时都不会被绑定。
        plugin_cls = type(self.plugin)
        module_name = plugin_cls.__module__
        self.assertEqual(module_name, "astrbot_plugin_push_hub.main")
        expected = (
            "provider_command_dispatch",
            "hub_center_cmd",
            "subscribe_cmd",
            "my_subscriptions_cmd",
            "modify_subscription_cmd",
            "unsubscribe_cmd",
            "instant_push_cmd",
            "on_button_action",
        )
        for name in expected:
            self.assertIn(name, plugin_cls.__dict__, f"{name} 未定义在插件类体")
            handler = plugin_cls.__dict__[name]
            self.assertEqual(
                getattr(handler, "__module__", ""),
                module_name,
                f"{name}.__module__ 应为插件类模块",
            )
            impl = getattr(plugin_cls, f"_impl_{name}", None)
            self.assertIsNotNone(impl, f"缺少 Mixin 实现 _impl_{name}")
            self.assertIsNot(handler, impl, f"{name} 应薄转发到 _impl_{name}")
        for mixin in (CommandsMixin, ButtonsMixin):
            leftovers = [name for name in expected if hasattr(mixin, name)]
            self.assertEqual(leftovers, [], f"{mixin.__name__} 不应再定义被装饰的处理器")

    async def test_web_list_empty(self):
        resp = await self.plugin._web_subscriptions_list()
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["subscriptions"], [])
        self.assertEqual(payload["items"], [])

    async def test_web_manage_requires_action(self):
        resp = await self.plugin._web_subscriptions_manage()
        self.assertEqual(resp.status_code, 400)

    async def test_hub_center_command(self):
        event = AstrMessageEvent(
            text="/推送中心",
            umo="aiocqhttp:GroupMessage:123",
            sender_id="1",
        )
        results = [item async for item in self.plugin.hub_center_cmd(event)]
        text = "\n".join(r.get_plain_text() for r in results)
        self.assertIn("推送中心", text)
        self.assertIn("测试订阅源", text)
        self.assertIn("/立即推送", text)
        self.assertIn("/订阅", text)
        self.assertNotIn("骨架阶段", text)
        rows = self.plugin.db.query(
            "SELECT * FROM seen_sessions WHERE umo = ?",
            ("aiocqhttp:GroupMessage:123",),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "group")

    async def test_my_subscriptions_empty(self):
        event = AstrMessageEvent(
            text="/我的订阅",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        results = [item async for item in self.plugin.my_subscriptions_cmd(event)]
        text = "\n".join(r.get_plain_text() for r in results)
        self.assertIn("本会话还没有订阅项", text)

    async def test_subscribe_private_starts_flow(self):
        event = AstrMessageEvent(
            text="/订阅",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        await self.plugin.subscribe_cmd(event)
        self.assertTrue(event.sent)
        has_text = any(chain.get_plain_text().strip() for chain in event.sent)
        has_action_row = any("ActionRow" in _chain_types(chain) for chain in event.sent)
        self.assertTrue(
            has_text or has_action_row,
            "私聊 /订阅 应发送首步提示（文本或按钮）",
        )
        rows = self.plugin.db.query("SELECT * FROM flow_sessions")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["umo"], "lark:FriendMessage:ou_1")
        self.assertEqual(rows[0]["flow_type"], "subscribe")

    async def test_subscribe_group_rejected_prompts_private(self):
        event = AstrMessageEvent(
            text="/订阅",
            umo="lark:GroupMessage:oc_1",
            sender_id="u1",
            platform="lark",
        )
        await self.plugin.subscribe_cmd(event)
        self.assertTrue(event.sent)
        text = "\n".join(chain.get_plain_text() for chain in event.sent)
        self.assertIn("私聊", text)
        rows = self.plugin.db.query("SELECT * FROM flow_sessions")
        self.assertEqual(rows, [])

    async def test_instant_push_private(self):
        sent = self._attach_sender()
        event = AstrMessageEvent(
            text="/立即推送 demo",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        await self.plugin.instant_push_cmd(event)
        self.assertTrue(event.sent)
        self.assertIn("已立即推送", event.sent[-1].get_plain_text())
        self.assertTrue(sent)
        texts = [chain.get_plain_text() for umo, chain in sent if chain.get_plain_text()]
        self.assertTrue(any("测试消息" in t for t in texts))
        self.assertTrue(any("推送频率" in t for t in texts))
        self.assertTrue(any("推送时间" in t for t in texts))
        self.assertTrue(
            any("ActionRow" in _chain_types(chain) for _umo, chain in sent),
            "lark 平台应发送包含 ActionRow 的按钮消息",
        )
        self.assertEqual({umo for umo, _chain in sent}, {"lark:FriendMessage:ou_1"})

    async def test_instant_push_missing_and_unknown_provider(self):
        event = AstrMessageEvent(
            text="/立即推送",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        await self.plugin.instant_push_cmd(event)
        text = event.sent[-1].get_plain_text()
        self.assertIn("用法：/立即推送", text)
        self.assertIn("测试订阅源", text)

        event2 = AstrMessageEvent(
            text="/立即推送 不存在的内容源",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        await self.plugin.instant_push_cmd(event2)
        text2 = event2.sent[-1].get_plain_text()
        self.assertIn("用法：/立即推送", text2)
        self.assertIn("测试订阅源", text2)

    async def test_instant_push_group_member_denied(self):
        event = AstrMessageEvent(
            text="/立即推送 demo",
            umo="lark:GroupMessage:oc_1",
            sender_id="u1",
            platform="lark",
        )
        await self.plugin.instant_push_cmd(event)
        self.assertTrue(event.sent)
        text = event.sent[-1].get_plain_text()
        self.assertIn("私聊", text)

    async def test_button_action_wizard_expired(self):
        event = AstrMessageEvent(
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        event.set_button_interaction(
            ButtonInteraction(
                action_id="b1",
                data={"s": "src"},
                interaction_id="x1",
            )
        )
        await self.plugin.on_button_action(event)
        self.assertTrue(event.sent)
        text = "\n".join(chain.get_plain_text() for chain in event.sent)
        self.assertIn("过期", text)

    async def test_button_action_test_ack(self):
        event = AstrMessageEvent(
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        event.set_button_interaction(
            ButtonInteraction(
                action_id="demo_ack",
                data={"a": "test_ack", "p": "demo"},
                interaction_id="x2",
            )
        )
        await self.plugin.on_button_action(event)
        self.assertTrue(event.sent)
        self.assertIn("按钮交互正常", event.sent[-1].get_plain_text())

    async def test_button_action_test_resend_private(self):
        sent = self._attach_sender()
        event = AstrMessageEvent(
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        event.set_button_interaction(
            ButtonInteraction(
                action_id="demo_resend",
                data={"a": "test_resend", "p": "demo"},
                interaction_id="x3",
            )
        )
        await self.plugin.on_button_action(event)
        self.assertTrue(sent, "resend 应通过 context.send_message 发送测试消息")
        texts = [chain.get_plain_text() for _umo, chain in sent if chain.get_plain_text()]
        self.assertTrue(any("测试消息" in t for t in texts))
        # 成功不额外刷屏
        self.assertEqual(event.sent, [])

    async def test_button_action_ignores_unknown_data(self):
        event = AstrMessageEvent(
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        event.set_button_interaction(
            ButtonInteraction(action_id="x", data={"other": 1}, interaction_id="x4")
        )
        await self.plugin.on_button_action(event)
        self.assertEqual(event.sent, [])

    async def test_resend_limit_removes_button_and_blocks_further(self):
        sent = self._attach_sender()
        umo = "lark:FriendMessage:ou_1"
        for i in range(1, 4):
            event = AstrMessageEvent(umo=umo, sender_id="ou_1", platform="lark")
            event.set_button_interaction(
                ButtonInteraction(
                    action_id="demo_resend",
                    data={"a": "test_resend", "p": "demo"},
                    interaction_id=f"r{i}",
                )
            )
            await self.plugin.on_button_action(event)
        # 前 2 次再发的消息带「再发一条」；第 3 次再发的消息只带「已收到」
        self.assertEqual(len(sent), 3)
        labels_list = [_action_row_button_labels(chain) for _u, chain in sent]
        for idx in range(2):
            self.assertTrue(
                any("再发一条" in lbl for lbl in labels_list[idx]), labels_list[idx]
            )
            self.assertTrue(any("已收到" in lbl for lbl in labels_list[idx]))
        self.assertEqual(len(labels_list[2]), 1)
        self.assertIn("已收到", labels_list[2][0])
        self.assertFalse(any("再发一条" in lbl for lbl in labels_list[2]))

        # 第 4 次点击：不再发送新消息，回执上限提示
        event = AstrMessageEvent(umo=umo, sender_id="ou_1", platform="lark")
        event.set_button_interaction(
            ButtonInteraction(
                action_id="demo_resend",
                data={"a": "test_resend", "p": "demo"},
                interaction_id="r4",
            )
        )
        await self.plugin.on_button_action(event)
        self.assertEqual(len(sent), 3)
        self.assertTrue(event.sent)
        self.assertIn("再发次数已达上限", event.sent[-1].get_plain_text())
        self.assertIn("3 次", event.sent[-1].get_plain_text())

        # 其它会话独立计数（不受当前会话上限影响）
        other_sent = self._attach_sender()
        other = AstrMessageEvent(
            umo="lark:FriendMessage:ou_2", sender_id="ou_2", platform="lark"
        )
        other.set_button_interaction(
            ButtonInteraction(
                action_id="demo_resend",
                data={"a": "test_resend", "p": "demo"},
                interaction_id="r5",
            )
        )
        await self.plugin.on_button_action(other)
        self.assertEqual(len(other_sent), 1)
        other_labels = _action_row_button_labels(other_sent[0][1])
        self.assertTrue(any("再发一条" in lbl for lbl in other_labels))

    async def test_commands_call_stop_event(self):
        event = AstrMessageEvent(
            text="/推送中心",
            umo="aiocqhttp:GroupMessage:123",
            sender_id="1",
        )
        _ = [item async for item in self.plugin.hub_center_cmd(event)]
        self.assertTrue(event.is_stopped())

        event2 = AstrMessageEvent(
            text="/我的订阅",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        _ = [item async for item in self.plugin.my_subscriptions_cmd(event2)]
        self.assertTrue(event2.is_stopped())

        self._attach_sender()
        event3 = AstrMessageEvent(
            text="/立即推送 demo",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        await self.plugin.instant_push_cmd(event3)
        self.assertTrue(event3.is_stopped())

        # 参数缺失的早返回分支也应拦截事件
        event4 = AstrMessageEvent(
            text="/立即推送",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        await self.plugin.instant_push_cmd(event4)
        self.assertTrue(event4.is_stopped())

    async def test_provider_command_dispatch_stops_event_and_swallows_errors(self):
        event = AstrMessageEvent(
            text="/油价值",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )

        async def fake_handle(_event):
            return "回复文本"

        self.plugin.commands.handle = fake_handle
        results = [item async for item in self.plugin.provider_command_dispatch(event)]
        self.assertEqual([r.get_plain_text() for r in results], ["回复文本"])
        self.assertTrue(event.is_stopped())

        async def broken_handle(_event):
            raise RuntimeError("command boom")

        self.plugin.commands.handle = broken_handle
        event2 = AstrMessageEvent(
            text="/油价值",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        results2 = [item async for item in self.plugin.provider_command_dispatch(event2)]
        self.assertEqual(results2, [])

    async def test_resend_unknown_provider_does_not_consume_quota(self):
        event = AstrMessageEvent(
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )
        event.set_button_interaction(
            ButtonInteraction(
                action_id="ghost_resend",
                data={"a": "test_resend", "p": "ghost"},
                interaction_id="g1",
            )
        )
        await self.plugin.on_button_action(event)
        self.assertTrue(event.sent)
        self.assertIn("内容源不存在", event.sent[-1].get_plain_text())
        rows = self.plugin.db.query(
            "SELECT * FROM provider_state WHERE provider_id = ?", ("ghost",)
        )
        self.assertEqual(rows, [])

    async def test_resend_counter_failure_denies(self):
        umo = "lark:FriendMessage:ou_1"
        sent = self._attach_sender()
        with mock.patch.object(
            self.plugin.db, "transaction", side_effect=RuntimeError("db down")
        ):
            self.assertIsNone(self.plugin._next_resend_count(umo, "demo"))
            event = AstrMessageEvent(umo=umo, sender_id="ou_1", platform="lark")
            event.set_button_interaction(
                ButtonInteraction(
                    action_id="demo_resend",
                    data={"a": "test_resend", "p": "demo"},
                    interaction_id="db1",
                )
            )
            await self.plugin.on_button_action(event)
        self.assertEqual(sent, [])
        self.assertTrue(event.sent)
        self.assertIn("再发次数已达上限", event.sent[-1].get_plain_text())

    async def test_web_api_rejects_after_close(self):
        await self.plugin.terminate()
        resp = await self.plugin._web_settings_get()
        self.assertEqual(resp.status_code, 503)
        payload = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(payload["error"], CLOSED_ERROR_MESSAGE)
        resp2 = await self.plugin._web_provider_config_get()
        self.assertEqual(resp2.status_code, 503)

    def test_run_local_scans_recursively_and_fails_on_zero_tests(self):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_local.py")
        spec = importlib.util.spec_from_file_location("push_hub_run_local_mod", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "test")
            os.makedirs(os.path.join(root, "sub"))
            os.makedirs(os.path.join(root, "_local"))
            os.makedirs(os.path.join(root, "fixtures"))
            for rel in (
                "test_top.py",
                os.path.join("sub", "test_nested.py"),
                os.path.join("sub", "helper.py"),
                os.path.join("_local", "test_stub.py"),
                os.path.join("fixtures", "test_fixture.py"),
            ):
                path = os.path.join(root, rel)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("")
            found = {
                os.path.relpath(path, root).replace(os.sep, "/")
                for path in module.iter_test_files(root)
            }
            self.assertEqual(found, {"test_top.py", "sub/test_nested.py"})

            # 0 用例：run_local 应以非 0 退出
            empty_root = os.path.join(tmp, "empty_test")
            os.makedirs(empty_root)
            copied = os.path.join(empty_root, "run_local.py")
            shutil.copy(script, copied)
            proc = subprocess.run(
                [sys.executable, copied],
                cwd=tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("未发现任何测试用例", (proc.stdout or "") + (proc.stderr or ""))

    async def test_terminate_is_idempotent_and_reloadable(self):
        await self.plugin.terminate()
        await self.plugin.terminate()
        context2 = Context()
        plugin2 = PushHubPlugin(context2, {"hub": {}})
        self.assertIn("demo", plugin2.registry.ids())
        await plugin2.terminate()
