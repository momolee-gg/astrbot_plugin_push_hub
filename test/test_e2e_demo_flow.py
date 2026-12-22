"""端到端：测试订阅源（demo）走完整流程（插件入口 → 订阅向导按钮 → 调度投递 → 消息按钮 → 管理）。"""

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, time
from unittest import mock

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import ActionRow, ButtonInteraction, Plain
from astrbot.api.star import Context
from astrbot.api.util import USER_SESSIONS, SessionWaiter
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.delivery import DeliveryService
from astrbot_plugin_push_hub.hub.models import (
    RenderedContent,
    SubscriptionItem,
    Target,
)
from astrbot_plugin_push_hub.hub.transports import TransportRegistry, UmoTransport
from astrbot_plugin_push_hub.main import PushHubPlugin
from astrbot_plugin_push_hub.providers.oil_price import sources

UMO = "lark:FriendMessage:ou_1"
SENDER = "ou_1"
SESSION_ID = f"{UMO}::{SENDER}"


def make_event(text=""):
    return AstrMessageEvent(text=text, umo=UMO, sender_id=SENDER, platform="lark")


def chain_text(chain):
    return "".join(
        comp.text for comp in getattr(chain, "chain", []) if isinstance(comp, Plain)
    )


def chain_buttons(chain):
    buttons = []
    for comp in getattr(chain, "chain", []):
        if isinstance(comp, ActionRow):
            for button in comp.buttons:
                buttons.append(
                    {
                        "label": button.label,
                        "data": getattr(getattr(button, "action", None), "data", None),
                    }
                )
    return buttons


def event_text(event):
    return "\n".join(chain_text(chain) for chain in event.sent)


def event_buttons(event):
    out = []
    for chain in event.sent:
        out.extend(chain_buttons(chain))
    return out


class E2EDemoFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PUSH_HUB_TEST_DATA_ROOT"] = self.tmp.name
        self.context = Context()
        self.sent = []

        async def send_message(umo, chain):
            self.sent.append((umo, chain))

        self.context.send_message = send_message
        self.config = {"hub": {"ui_mode": "auto"}, "providers": {}}
        self.plugin = PushHubPlugin(self.context, self.config)
        self._iid = 0
        self._official_patch = mock.patch.object(
            sources, "fetch_official_adjustments", return_value=[]
        )
        self._official_patch.start()

    async def asyncTearDown(self):
        self._official_patch.stop()
        await self.plugin.terminate()
        os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
        self.tmp.cleanup()

    async def click(self, data):
        self._iid += 1
        ev = make_event("")
        ev.set_button_interaction(
            ButtonInteraction(data=data, interaction_id=f"e2e-{self._iid}")
        )
        await self.plugin.on_button_action(ev)
        return ev

    def expire_click_debounce(self):
        """模拟超过 1.2 秒去重窗口：清空同一按钮连点去重记录。"""
        self.plugin.flow._recent_clicks.clear()

    def button(self, event, *, label=None, step=None, value=None, ctl=None):
        for btn in event_buttons(event):
            data = btn["data"] or {}
            if label is not None and label not in btn["label"]:
                continue
            if step is not None and data.get("s") != step:
                continue
            if value is not None and data.get("v") != value:
                continue
            if ctl is not None and data.get("c") != ctl:
                continue
            return btn
        raise AssertionError(
            f"button not found label={label} step={step} value={value} ctl={ctl} "
            f"in {event_buttons(event)}"
        )

    async def click_expect_reply(self, event, expect):
        btn = self.button(event, ctl="confirm")
        # 不同流程的「确认」按钮 data 相同，模拟用户间隔超过去重窗口后点击
        self.expire_click_debounce()
        reply = await self.click(btn["data"])
        self.assertIn(expect, event_text(reply))
        return reply

    def item_rows(self):
        return [
            dict(r)
            for r in self.plugin.db.query("SELECT * FROM subscription_items ORDER BY id")
        ]

    async def test_full_flow_button_wizard_schedule_push_and_actions(self):
        # 1) /订阅 → 选内容源
        ev = make_event("/订阅")
        await self.plugin.subscribe_cmd(ev)
        src = self.button(ev, step="src")
        self.assertIn("测试订阅源", src["label"])

        ev = await self.click(src["data"])
        # 2) 多选参数：默认已选 公告、日报 → 点选活动（累加）→ 再点取消活动 → 完成
        self.assertIn("主题", event_text(ev))
        self.assertIn("已选（2 项）：公告、日报", event_text(ev))
        labels = [
            b["label"] for b in event_buttons(ev) if (b["data"] or {}).get("s") == "topics"
        ]
        self.assertIn("✅ 公告", labels)
        self.assertIn("✅ 日报", labels)
        self.assertIn("活动", labels)
        ev = await self.click(self.button(ev, step="topics", value="活动")["data"])
        self.assertIn("已选（3 项）：公告、日报、活动", event_text(ev))
        labels = [
            b["label"] for b in event_buttons(ev) if (b["data"] or {}).get("s") == "topics"
        ]
        self.assertIn("✅ 活动", labels)
        # 同一按钮 1.2 秒内重复点击会被去重忽略，模拟用户间隔后再次点击取消活动
        self.expire_click_debounce()
        ev = await self.click(self.button(ev, step="topics", value="活动")["data"])
        self.assertIn("已选（2 项）：公告、日报", event_text(ev))
        ev = await self.click(self.button(ev, step="topics", ctl="ok")["data"])

        # 3) 布尔参数：包含详情 = 是
        ev = await self.click(self.button(ev, step="detail", label="是")["data"])

        # 4) 推送频率：每天
        ev = await self.click(self.button(ev, step="freq", value="daily")["data"])

        # 5) 推送时间：自定义 → 文本输入 08:30（按钮模式下临时文本等待）
        custom = self.button(ev, step="time", label="自定义")
        self._iid += 1
        click_ev = make_event("")
        click_ev.set_button_interaction(
            ButtonInteraction(data=custom["data"], interaction_id=f"e2e-{self._iid}")
        )
        task = asyncio.create_task(self.plugin.on_button_action(click_ev))
        for _ in range(200):
            await asyncio.sleep(0)
            if SESSION_ID in USER_SESSIONS:
                break
        self.assertIn(SESSION_ID, USER_SESSIONS, "按钮模式文本输入等待未注册")
        # 等待期间迟到的按钮点击应被忽略并提示直接发文字
        late = await self.click(self.button(ev, step="time", value="09:00")["data"])
        self.assertIn("直接发文字", event_text(late))
        reply = make_event("08:30")
        await SessionWaiter.trigger(SESSION_ID, reply)
        await asyncio.wait_for(task, 2)
        confirm_ev = reply
        self.assertIn("08:30", event_text(confirm_ev))

        # 6) 确认 → 落库
        done = await self.click_expect_reply(confirm_ev, "订阅成功")
        self.assertIn("每天 08:30", event_text(done))
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        item = rows[0]
        self.assertEqual(item["frequency"], "daily")
        self.assertEqual(item["time_hhmm"], "08:30")
        self.assertIn("公告", item["params_json"])
        self.assertIn("日报", item["params_json"])

        # 7) 调度器到点投递：一条消息（文字 + 按钮同链）
        today = datetime.now().date()
        tick_time = datetime.combine(today, time(8, 30, 30))
        self.sent.clear()
        summary = await self.plugin.scheduler.tick(tick_time)
        self.assertEqual(summary.get("sent"), 1, summary)
        self.assertEqual(len(self.sent), 1)
        umo, chain = self.sent[0]
        self.assertEqual(umo, UMO)
        text = chain_text(chain)
        self.assertIn("【测试消息】", text)
        self.assertIn("主题：公告、日报", text)
        self.assertIn("推送频率：每天", text)
        self.assertIn("推送时间：08:30", text)
        pushed_buttons = chain_buttons(chain)
        self.assertEqual(len(pushed_buttons), 2)
        self.assertTrue(any("再发一条" in b["label"] for b in pushed_buttons))
        self.assertTrue(any("已收到" in b["label"] for b in pushed_buttons))
        logs = [dict(r) for r in self.plugin.db.query("SELECT * FROM delivery_log")]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["status"], "sent")
        # 再 tick 一次不重复发送
        again = await self.plugin.scheduler.tick(datetime.combine(today, time(8, 31)))
        self.assertEqual(again.get("sent"), 0, again)

        # 8) 推送消息上的按钮交互：已收到 / 再发一条
        ack = [b for b in pushed_buttons if "已收到" in b["label"]][0]
        ack_ev = await self.click(ack["data"])
        self.assertIn("按钮交互正常", event_text(ack_ev))

        resend = [b for b in pushed_buttons if "再发一条" in b["label"]][0]
        self.sent.clear()
        resend_ev = await self.click(resend["data"])
        self.assertEqual(len(self.sent), 1)
        resent_text = chain_text(self.sent[0][1])
        self.assertIn("测试消息", resent_text)
        self.assertIn("推送频率：每天", resent_text)
        self.assertIn("推送时间：08:30", resent_text)
        self.assertEqual(len(chain_buttons(self.sent[0][1])), 2)
        self.assertFalse(event_text(resend_ev).strip())

        # 9) /我的订阅 只读展示
        my_ev = make_event("/我的订阅")
        results = [r async for r in self.plugin.my_subscriptions_cmd(my_ev)]
        listing = "\n".join(r.get_plain_text() for r in results)
        self.assertIn("测试订阅源", listing)
        self.assertIn("每天 08:30", listing)

        # 10) /立即推送 demo
        self.sent.clear()
        inst_ev = make_event("/立即推送 demo")
        await self.plugin.instant_push_cmd(inst_ev)
        self.assertIn("已立即推送「测试订阅源」", event_text(inst_ev))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("测试消息", chain_text(self.sent[0][1]))

        # 11) /修改订阅：只改频率与时刻（每周 + 周一/周三 + 09:00）
        item_id = item["id"]
        mod_ev = make_event("/修改订阅")
        await self.plugin.modify_subscription_cmd(mod_ev)
        mod_ev = await self.click(
            self.button(mod_ev, step="item", value=str(item_id))["data"]
        )
        mod_ev = await self.click(
            self.button(mod_ev, step="scope", value="schedule")["data"]
        )
        mod_ev = await self.click(self.button(mod_ev, step="freq", value="weekly")["data"])
        self.assertIn("已选（5 项）：周一、周二、周三、周四、周五", event_text(mod_ev))
        mod_ev = await self.click(self.button(mod_ev, step="wd", ctl="clear")["data"])
        mod_ev = await self.click(self.button(mod_ev, step="wd", value=1)["data"])
        mod_ev = await self.click(self.button(mod_ev, step="wd", value=3)["data"])
        self.assertIn("已选（2 项）：周一、周三", event_text(mod_ev))
        mod_ev = await self.click(self.button(mod_ev, step="wd", ctl="ok")["data"])
        # 订阅阶段曾点过同一个 time=09:00 按钮，模拟超过去重窗口后点击
        self.expire_click_debounce()
        mod_ev = await self.click(self.button(mod_ev, step="time", value="09:00")["data"])
        mod_done = await self.click_expect_reply(mod_ev, "已更新")
        self.assertIn(str(item_id), event_text(mod_done))
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], item_id)
        self.assertEqual(rows[0]["frequency"], "weekly")
        self.assertEqual(rows[0]["time_hhmm"], "09:00")
        self.assertIn("1", rows[0]["weekdays_json"])
        self.assertIn("3", rows[0]["weekdays_json"])
        updates = self.plugin.db.query(
            "SELECT * FROM audit_log WHERE action = 'subscription_update'"
        )
        self.assertEqual(len(updates), 1)

        # 12) /退订：选择订阅项 → 确认 → 删除
        unsub_ev = make_event("/退订")
        await self.plugin.unsubscribe_cmd(unsub_ev)
        unsub_ev = await self.click(
            self.button(unsub_ev, step="usel", value=str(item_id))["data"]
        )
        # 只有 1 个可退订项：点击该项直接进入确认页（无需再点「完成」）
        self.assertIn("确认退订以下订阅项", event_text(unsub_ev))
        self.assertNotIn("选择要退订的订阅项", event_text(unsub_ev))
        self.assertNotIn("已选（1 项）", event_text(unsub_ev))
        self.assertTrue(
            any((b["data"] or {}).get("c") == "confirm" for b in event_buttons(unsub_ev))
        )
        unsub_done = await self.click_expect_reply(unsub_ev, "已退订 1 项")
        self.assertIn("已退订", event_text(unsub_done))
        # 软删除：行保留并标记 cancelled_at，默认列表不含、include_cancelled 含
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], item_id)
        self.assertIsNotNone(rows[0]["cancelled_at"])
        self.assertEqual(rows[0]["enabled"], 0)
        sub_id = rows[0]["subscription_id"]
        self.assertEqual(self.plugin.service.list_items(sub_id), [])
        cancelled_items = self.plugin.service.list_items(sub_id, include_cancelled=True)
        self.assertEqual([it.id for it in cancelled_items], [item_id])
        self.assertTrue(cancelled_items[0].cancelled)

        # 退订后可再次订阅相同参数：新行生效，旧退订行保留（表内 2 行）
        sub = self.plugin.service.get_subscription(sub_id)
        again = self.plugin.service.create_item(
            sub,
            SubscriptionItem(
                subscription_id=sub_id,
                provider_id=cancelled_items[0].provider_id,
                params=dict(cancelled_items[0].params),
                params_key=cancelled_items[0].params_key,
                frequency="daily",
                weekdays=[],
                time_hhmm="09:00",
            ),
        )
        self.assertNotEqual(again.id, item_id)
        self.assertIsNone(again.cancelled_at)
        all_rows = self.item_rows()
        self.assertEqual(len(all_rows), 2)
        active_rows = [row for row in all_rows if row["cancelled_at"] is None]
        cancelled_rows = [row for row in all_rows if row["cancelled_at"] is not None]
        self.assertEqual([row["id"] for row in active_rows], [again.id])
        self.assertEqual([row["id"] for row in cancelled_rows], [item_id])


class CombinedSendTest(unittest.IsolatedAsyncioTestCase):
    async def test_send_rich_combines_text_and_buttons_in_one_chain(self):
        sent = []

        class Ctx:
            async def send_message(self, umo, chain):
                sent.append((umo, chain))

        registry = TransportRegistry()
        registry.register(UmoTransport(Ctx()))
        prefs = Prefs({"hub": {"ui_mode": "auto", "button_platforms": ["lark"]}})
        delivery = DeliveryService(registry, prefs)
        target = Target(kind="umo", identity=UMO, umo=UMO, caps={"text", "image"})
        rendered = RenderedContent(
            text="测试正文",
            buttons=[
                [
                    {
                        "id": "b1",
                        "label": "再发一条",
                        "data": {"a": "test_resend"},
                        "style": "primary",
                    }
                ]
            ],
        )
        result = await delivery.send_now(target=target, rendered=rendered)
        self.assertTrue(result.ok)
        self.assertEqual(result.sent_parts, 2)
        self.assertEqual(len(sent), 1)
        chain = sent[0][1]
        kinds = [type(comp).__name__ for comp in chain.chain]
        self.assertEqual(kinds, ["Plain", "ActionRow"])
        row = chain.chain[1]
        self.assertEqual(row.buttons[0].label, "再发一条")
        self.assertEqual(row.buttons[0].action.data, {"a": "test_resend"})

    async def test_buttons_skipped_for_platform_not_in_whitelist(self):
        sent = []

        class Ctx:
            async def send_message(self, umo, chain):
                sent.append((umo, chain))

        registry = TransportRegistry()
        registry.register(UmoTransport(Ctx()))
        prefs = Prefs({"hub": {"ui_mode": "auto", "button_platforms": ["lark"]}})
        delivery = DeliveryService(registry, prefs)
        target = Target(
            kind="umo",
            identity="webchat:FriendMessage:u1",
            umo="webchat:FriendMessage:u1",
            caps={"text", "image"},
        )
        rendered = RenderedContent(
            text="正文",
            buttons=[[{"label": "点我", "data": {"a": "x"}}]],
        )
        result = await delivery.send_now(target=target, rendered=rendered)
        self.assertTrue(result.ok)
        self.assertEqual(len(sent), 1)
        self.assertEqual([type(c).__name__ for c in sent[0][1].chain], ["Plain"])

    async def test_custom_platform_instance_id_resolved_by_platform_check(self):
        sent = []

        class Ctx:
            async def send_message(self, umo, chain):
                sent.append((umo, chain))

        registry = TransportRegistry()
        registry.register(UmoTransport(Ctx()))
        prefs = Prefs({"hub": {"ui_mode": "auto", "button_platforms": ["lark"]}})
        delivery = DeliveryService(
            registry, prefs, platform_check=lambda pid: pid == "猫饼"
        )
        target = Target(
            kind="umo",
            identity="猫饼:GroupMessage:oc_1",
            umo="猫饼:GroupMessage:oc_1",
            caps={"text", "image"},
        )
        rendered = RenderedContent(
            text="正文", buttons=[[{"label": "点我", "data": {"a": "x"}}]]
        )
        result = await delivery.send_now(target=target, rendered=rendered)
        self.assertTrue(result.ok)
        self.assertEqual(len(sent), 1)
        self.assertEqual(
            [type(c).__name__ for c in sent[0][1].chain], ["Plain", "ActionRow"]
        )


class PlatformButtonCapabilityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PUSH_HUB_TEST_DATA_ROOT"] = self.tmp.name
        self.context = Context()
        self.config = {"hub": {"ui_mode": "auto"}, "providers": {}}
        self.plugin = PushHubPlugin(self.context, self.config)

    async def asyncTearDown(self):
        await self.plugin.terminate()
        os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
        self.tmp.cleanup()

    async def test_platform_instance_id_resolves_to_adapter_type(self):
        class Meta:
            id = "猫饼"
            name = "lark"

        class Inst:
            def meta(self):
                return Meta()

        class Manager:
            platform_insts = [Inst()]

        self.context.platform_manager = Manager()
        checker = self.plugin._platform_is_button_capable
        self.assertTrue(checker("猫饼"))
        self.assertTrue(checker("lark"))
        self.assertFalse(checker("webchat"))
        self.assertFalse(checker(""))
