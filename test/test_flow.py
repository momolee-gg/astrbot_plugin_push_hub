import asyncio
import contextlib
import json
import sys
import time
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import ActionRow, ButtonInteraction, Plain
from astrbot.api.util import USER_SESSIONS, SessionWaiter
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database, now_iso
from astrbot_plugin_push_hub.hub.flow import (
    SenderScopedFilter,
    StepError,
    SubscriptionFlow,
    build_param_steps,
    delete_draft,
    load_draft,
    save_draft,
)
from astrbot_plugin_push_hub.hub.models import Draft, Step, SubscriptionItem
from astrbot_plugin_push_hub.hub.permissions import (
    Actor,
    check_can_subscribe,
    scope_from_umo,
)
from astrbot_plugin_push_hub.hub.provider import build_default_registry
from astrbot_plugin_push_hub.hub.subscription import (
    SubscriptionService,
    normalize_params,
)

PRIVATE_UMO = "lark:FriendMessage:ou_1"
GROUP_UMO = "lark:GroupMessage:oc_1"


def make_event(text="", *, umo=PRIVATE_UMO, sender_id="ou_1", platform="lark"):
    return AstrMessageEvent(text=text, umo=umo, sender_id=sender_id, platform=platform)


def chain_text(chain):
    parts = []
    for comp in getattr(chain, "chain", []):
        if isinstance(comp, Plain):
            parts.append(comp.text)
    return "".join(parts)


def event_text(event_or_chain):
    if hasattr(event_or_chain, "sent"):
        return "\n".join(chain_text(chain) for chain in event_or_chain.sent)
    return chain_text(event_or_chain)


def chain_buttons(chain):
    buttons = []
    for comp in getattr(chain, "chain", []):
        if isinstance(comp, ActionRow):
            for button in comp.buttons:
                data = getattr(getattr(button, "action", None), "data", None)
                style = getattr(button, "style", None)
                style = getattr(style, "value", style)
                buttons.append({"label": button.label, "data": data, "style": style})
    return buttons


def chain_button_rows(chain):
    rows = []
    for comp in getattr(chain, "chain", []):
        if isinstance(comp, ActionRow):
            rows.append([button.label for button in comp.buttons])
    return rows


def event_buttons(event):
    buttons = []
    for chain in event.sent:
        buttons.extend(chain_buttons(chain))
    return buttons


class FlowTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.db.migrate()
        self.registry = build_default_registry()
        self.service = None
        self._tasks = []
        self._iid = 0

    async def asyncTearDown(self):
        for task in self._tasks:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self.db.close()

    def make_flow(
        self,
        *,
        hub=None,
        config=None,
        step_timeout=2,
        max_seconds=10,
        button_timeout=10,
    ):
        base = {
            "ui_mode": "text",
            "flow_step_timeout": 5,
            "flow_max_seconds": 30,
            "flow_max_invalid": 3,
            "button_action_timeout": 10,
        }
        base.update(hub or {})
        prefs = Prefs({"hub": base})
        # Prefs 有下限校验；测试中直接调小，避免失败时长时间阻塞
        prefs.flow_step_timeout = step_timeout
        prefs.flow_max_seconds = max_seconds
        prefs.button_action_timeout = button_timeout
        if config is None:
            config = {"providers": {"demo": {}}}
        self.service = SubscriptionService(self.db, self.registry, prefs, config=config)
        return SubscriptionFlow(self.service, prefs, config=config)

    def next_iid(self):
        self._iid += 1
        return f"iid-{self._iid}"

    def item_rows(self):
        return [
            dict(r) for r in self.db.query("SELECT * FROM subscription_items ORDER BY id")
        ]

    def draft_rows(self):
        return [
            dict(r)
            for r in self.db.query("SELECT * FROM flow_sessions ORDER BY umo, sender_id")
        ]

    def audit_rows(self, action=None):
        if action is None:
            rows = self.db.query("SELECT * FROM audit_log ORDER BY id")
        else:
            rows = self.db.query(
                "SELECT * FROM audit_log WHERE action = ? ORDER BY id", (action,)
            )
        return [dict(r) for r in rows]

    def make_actor(self, umo=PRIVATE_UMO, sender_id="ou_1"):
        return Actor(umo=umo, sender_id=sender_id, scope=scope_from_umo(umo))

    async def start_waiter(self, flow, event, entry="start_subscribe"):
        task = asyncio.create_task(getattr(flow, entry)(event))
        self._tasks.append(task)
        session_id = SenderScopedFilter().filter(event)
        for _ in range(80):
            await asyncio.sleep(0)
            if session_id in USER_SESSIONS:
                break
        self.assertIn(session_id, USER_SESSIONS, "等待会话未注册")
        return task, session_id

    async def reply(
        self, session_id, text, *, umo=PRIVATE_UMO, sender_id="ou_1", platform="lark"
    ):
        ev = make_event(text, umo=umo, sender_id=sender_id, platform=platform)
        await SessionWaiter.trigger(session_id, ev)
        await asyncio.sleep(0)
        return ev

    async def finish_task(self, task, timeout=2.0):
        await asyncio.wait_for(task, timeout)

    async def click(
        self,
        flow,
        data,
        *,
        umo=PRIVATE_UMO,
        sender_id="ou_1",
        platform="lark",
        interaction_id=None,
    ):
        ev = make_event("", umo=umo, sender_id=sender_id, platform=platform)
        ev.set_button_interaction(
            ButtonInteraction(data=data, interaction_id=interaction_id or self.next_iid())
        )
        await flow.handle_button(ev)
        return ev

    def add_item(
        self,
        topics,
        *,
        detail=True,
        frequency="daily",
        weekdays=None,
        time_hhmm="09:00",
        umo=PRIVATE_UMO,
        sender_id="ou_1",
        subscription=None,
    ):
        provider = self.registry.get("demo")
        params, params_key = normalize_params(
            provider, {"topics": list(topics), "detail": detail}
        )
        actor = self.make_actor(umo, sender_id)
        if subscription is None:
            subscription = self.service.ensure_subscription(umo=umo, created_by=sender_id)
        item = SubscriptionItem(
            provider_id="demo",
            params=params,
            params_key=params_key,
            frequency=frequency,
            weekdays=list(weekdays or []),
            time_hhmm=time_hhmm,
        )
        return self.service.create_item(subscription, item, actor=actor)


class TextFlowTest(FlowTestBase):
    async def test_text_subscribe_full_flow(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("选择要订阅的内容源", first)
        self.assertIn("1. 测试订阅源", first)

        ev = await self.reply(sid, "1")
        topics = chain_text(ev.sent[-1])
        self.assertIn("主题", topics)
        self.assertIn("1. 公告", topics)
        self.assertIn("3. 日报", topics)

        ev = await self.reply(sid, "1,3")
        self.assertIn("包含详情", chain_text(ev.sent[-1]))

        ev = await self.reply(sid, "y")
        freq = chain_text(ev.sent[-1])
        self.assertIn("推送频率", freq)
        self.assertIn("1. 每天", freq)
        self.assertIn("2. 每周", freq)
        self.assertIn("3. 暂停", freq)

        ev = await self.reply(sid, "1")
        time_text = chain_text(ev.sent[-1])
        self.assertIn("推送时间（HH:MM）", time_text)
        self.assertIn("默认：09:00", time_text)

        ev = await self.reply(sid, "08:30")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认订阅信息", confirm)
        self.assertIn("内容源：测试订阅源", confirm)
        self.assertIn("主题：公告、日报", confirm)
        self.assertIn("包含详情：是", confirm)
        self.assertIn("频率：每天 08:30", confirm)
        self.assertIn("投递到：本私聊", confirm)
        self.assertIn("回复 确认 完成订阅", confirm)

        ev = await self.reply(sid, "确认")
        result = chain_text(ev.sent[-1])
        self.assertIn("🎉 订阅成功（本会话第 1 项）", result)
        self.assertIn("发送 /我的订阅 查看", result)
        await self.finish_task(task)
        self.assertEqual(self.draft_rows(), [])

        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["provider_id"], "demo")
        self.assertEqual(
            json.loads(row["params_json"]),
            {"topics": ["公告", "日报"], "detail": True},
        )
        self.assertEqual(row["frequency"], "daily")
        self.assertEqual(row["time_hhmm"], "08:30")
        self.assertEqual(row["visibility"], "group")
        self.assertIsNone(row["owner_sender_id"])
        self.assertEqual(len(self.audit_rows("subscription_create")), 1)

    async def test_control_words_and_restart_back_default_help(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")

        ev = await self.reply(sid, "帮助")
        self.assertIn("选择要订阅的内容源", chain_text(ev.sent[-1]))

        ev = await self.reply(sid, "默认")
        text = chain_text(ev.sent[-1])
        self.assertIn("该步骤没有默认值", text)
        self.assertIn("选择要订阅的内容源", text)

        ev = await self.reply(sid, "返回")
        self.assertIn("已经是第一步", chain_text(ev.sent[-1]))

        ev = await self.reply(sid, "1")
        self.assertIn("主题", chain_text(ev.sent[-1]))

        ev = await self.reply(sid, "返回")
        self.assertIn("选择要订阅的内容源", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "1")
        self.assertIn("主题", chain_text(ev.sent[-1]))

        ev = await self.reply(sid, "重来")
        text = chain_text(ev.sent[-1])
        self.assertIn("已重置流程", text)
        self.assertIn("选择要订阅的内容源", text)

        ev = await self.reply(sid, "1")
        self.assertIn("主题", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "默认")
        self.assertIn("包含详情", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "默认")
        self.assertIn("推送频率", chain_text(ev.sent[-1]))

        ev = await self.reply(sid, "退出")
        self.assertIn("已取消，未保存", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        self.assertEqual(self.draft_rows(), [])

    async def test_invalid_limit_and_ignored_tokens(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        ev = await self.reply(sid, "abc")
        text = chain_text(ev.sent[-1])
        self.assertIn("无效选项", text)
        self.assertIn("还可重试 2 次", text)
        ev = await self.reply(sid, "abc")
        self.assertIn("还可重试 1 次", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "abc")
        self.assertIn("输入有误，流程已结束，回复 /订阅 重新开始", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        self.assertEqual(self.draft_rows(), [])

        # 多选忽略非法 token
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "1")
        ev = await self.reply(sid, "1,999")
        text = chain_text(ev.sent[-1])
        self.assertIn("已忽略：999", text)
        self.assertIn("包含详情", text)
        await self.reply(sid, "退出")
        await self.finish_task(task)

    async def test_duplicate_subscribe_keeps_single_item_and_op_step(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        direct = make_event("/订阅 demo 公告,日报 y 08:30")
        await flow.start_subscribe(direct, "demo 公告,日报 y 08:30")
        self.assertIn("订阅成功", chain_text(direct.sent[-1]))
        self.assertEqual(len(self.item_rows()), 1)

        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        op_ev = await self.reply(sid, "1")
        # src -> op 步骤（已有该 provider 订阅项）
        op_text = chain_text(op_ev.sent[-1])
        self.assertIn("已有 1 项订阅", op_text)
        self.assertIn("新增订阅", op_text)
        self.assertIn("修改已有（共 1 项）", op_text)
        ev = await self.reply(sid, "1")
        topic_text = chain_text(ev.sent[-1])
        self.assertIn("主题", topic_text)
        await self.reply(sid, "1,3")
        await self.reply(sid, "y")
        await self.reply(sid, "1")
        await self.reply(sid, "08:30")
        ev = await self.reply(sid, "确认")
        text = chain_text(ev.sent[-1])
        self.assertIn("已订阅相同内容", text)
        await self.finish_task(task)
        self.assertEqual(len(self.item_rows()), 1)
        self.assertEqual(len(self.audit_rows("subscription_create")), 1)

    async def test_weekly_and_off_frequency(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "1")
        await self.reply(sid, "1")  # 只选公告
        await self.reply(sid, "y")
        ev = await self.reply(sid, "2")  # 每周
        wd_text = chain_text(ev.sent[-1])
        self.assertIn("推送日（可多选）", wd_text)
        self.assertIn("1. 周一", wd_text)
        self.assertIn("7. 周日", wd_text)
        ev = await self.reply(sid, "1,3")
        self.assertIn("推送时间", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "08:30")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("频率：每周一、三 08:30", confirm)
        ev = await self.reply(sid, "确认")
        self.assertIn("订阅成功", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["frequency"], "weekly")
        self.assertEqual(json.loads(rows[0]["weekdays_json"]), [1, 3])
        self.assertEqual(rows[0]["time_hhmm"], "08:30")

        # frequency=off 跳过时间步骤
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "1")
        await self.reply(sid, "1")  # op 新增
        await self.reply(sid, "2")  # 主题：活动
        await self.reply(sid, "y")
        ev = await self.reply(sid, "3")  # 暂停
        off_text = chain_text(ev.sent[-1])
        self.assertIn("确认订阅信息", off_text)
        self.assertNotIn("推送时间", off_text)
        self.assertIn("频率：暂停", off_text)
        ev = await self.reply(sid, "确认")
        self.assertIn("订阅成功", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        rows = self.item_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["frequency"], "off")
        self.assertEqual(json.loads(rows[1]["weekdays_json"]), [])
        self.assertEqual(rows[1]["time_hhmm"], "09:00")

    async def test_modify_update_nochange_and_conflict(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        item1 = self.add_item(["公告"], detail=True, time_hhmm="09:00")

        ev0 = make_event("/修改订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_modify")
        first = chain_text(ev0.sent[0])
        self.assertIn("选择要修改的订阅项", first)
        self.assertIn("测试订阅源", first)

        ev = await self.reply(sid, "1")
        self.assertIn("修改范围", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "2")  # 只改频率与时刻
        self.assertIn("推送频率", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "1")  # 每天
        time_text = chain_text(ev.sent[-1])
        self.assertIn("推送时间", time_text)
        self.assertIn("默认：09:00", time_text)
        ev = await self.reply(sid, "09:30")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认修改订阅项 #1", confirm)
        self.assertIn("推送时间：09:00 → 09:30", confirm)
        self.assertIn("推送频率：每天（不变）", confirm)
        ev = await self.reply(sid, "确认")
        self.assertIn("已更新第 1 项订阅", chain_text(ev.sent[-1]))
        await self.finish_task(task)

        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], item1.id)
        self.assertEqual(rows[0]["time_hhmm"], "09:30")
        updates = self.audit_rows("subscription_update")
        self.assertEqual(len(updates), 1)
        detail = json.loads(updates[0]["detail_json"])
        self.assertEqual(detail["before"]["time_hhmm"], "09:00")
        self.assertEqual(detail["after"]["time_hhmm"], "09:30")

        # 无变化 -> 未做修改，不写审计
        ev0 = make_event("/修改订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_modify")
        await self.reply(sid, "1")
        await self.reply(sid, "2")
        await self.reply(sid, "1")
        ev = await self.reply(sid, "默认")
        self.assertIn("未做修改", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        self.assertEqual(len(self.audit_rows("subscription_update")), 1)
        self.assertEqual(self.item_rows()[0]["time_hhmm"], "09:30")

        # 冲突路径：改成与另一项相同参数 -> 合并
        item2 = self.add_item(["活动"], detail=True, time_hhmm="09:00")
        ev0 = make_event("/修改订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_modify")
        await self.reply(sid, "1")  # 修改 item1
        await self.reply(sid, "1")  # 只改参数
        ev = await self.reply(sid, "2")  # 主题：活动
        self.assertIn("包含详情", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "y")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("主题：公告 → 活动", confirm)
        ev = await self.reply(sid, "确认")
        conflict = chain_text(ev.sent[-1])
        self.assertIn("重复", conflict)
        self.assertIn(f"#{item2.id}", conflict)
        draft_row = self.draft_rows()
        self.assertEqual(len(draft_row), 1)
        self.assertEqual(json.loads(draft_row[0]["draft_json"])["step_key"], "conflict")

        ev = await self.reply(sid, "1")  # 合并（保留本项、退订另一项）
        self.assertIn("已合并重复项并更新第 1 项订阅", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        rows = self.item_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], item1.id)
        self.assertIsNone(rows[0]["cancelled_at"])
        self.assertEqual(
            json.loads(rows[0]["params_json"]),
            {"topics": ["活动"], "detail": True},
        )
        self.assertEqual(rows[1]["id"], item2.id)
        self.assertIsNotNone(rows[1]["cancelled_at"])
        self.assertEqual(rows[1]["enabled"], 0)
        self.assertEqual(len(self.audit_rows("subscription_merge")), 1)

    async def test_unsubscribe_flow_and_all(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        item1 = self.add_item(["公告"])
        item2 = self.add_item(["活动"])
        self.db.execute(
            "INSERT INTO delivery_log ("
            "item_id, provider_id, target_identity, content_key, scheduled_date, "
            "status, attempts"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item1.id, "demo", PRIVATE_UMO, "k1", "2026-12-17", "sent", 1),
        )

        ev0 = make_event("/退订")
        task, sid = await self.start_waiter(flow, ev0, "start_unsubscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("选择要退订的订阅项", first)
        self.assertIn("1.", first)
        ev = await self.reply(sid, "1")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认退订以下订阅项", confirm)
        self.assertIn("公告", confirm)
        ev = await self.reply(sid, "确认")
        self.assertIn("已退订 1 项", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        rows = self.item_rows()
        self.assertEqual([row["id"] for row in rows], [item1.id, item2.id])
        self.assertIsNotNone(rows[0]["cancelled_at"])
        self.assertEqual(rows[0]["enabled"], 0)
        self.assertIsNone(rows[1]["cancelled_at"])
        self.assertEqual(len(self.audit_rows("subscription_delete")), 1)
        delivery = self.db.query(
            "SELECT * FROM delivery_log WHERE item_id = ?", (item1.id,)
        )
        self.assertEqual(len(delivery), 1)

        ev = make_event("/退订 全部")
        await flow.start_unsubscribe(ev, "全部")
        self.assertIn("已退订 1 项", chain_text(ev.sent[-1]))
        rows = self.item_rows()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["cancelled_at"] for row in rows))

        # 全部退订后可重新订阅相同参数：生成新行，旧退订行不冲突
        ev = make_event("/订阅 demo 公告 y 09:00")
        await flow.start_subscribe(ev, "demo 公告 y 09:00")
        self.assertIn("订阅成功", chain_text(ev.sent[-1]))
        rows = self.item_rows()
        self.assertEqual(len(rows), 3)
        active_rows = [row for row in rows if row["cancelled_at"] is None]
        cancelled_rows = [row for row in rows if row["cancelled_at"] is not None]
        self.assertEqual(len(active_rows), 1)
        self.assertEqual(len(cancelled_rows), 2)
        self.assertEqual(active_rows[0]["id"], rows[-1]["id"])

    async def test_direct_subscribe(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        ev = make_event("/订阅 demo 公告,日报 y 08:30")
        await flow.start_subscribe(ev, "demo 公告,日报 y 08:30")
        text = chain_text(ev.sent[-1])
        self.assertIn("🎉 订阅成功（本会话第 1 项）", text)
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            json.loads(rows[0]["params_json"]),
            {"topics": ["公告", "日报"], "detail": True},
        )
        self.assertEqual(rows[0]["frequency"], "daily")
        self.assertEqual(rows[0]["time_hhmm"], "08:30")
        self.assertEqual(self.draft_rows(), [])

        ev2 = make_event("/订阅 不存在 08:00")
        await flow.start_subscribe(ev2, "不存在 08:00")
        self.assertIn("/订阅", chain_text(ev2.sent[-1]))
        self.assertEqual(len(self.item_rows()), 1)


class ButtonFlowTest(FlowTestBase):
    async def test_button_subscribe_full_flow_with_custom_time(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        ev0 = make_event("/订阅")
        await flow.start_subscribe(ev0)  # 按钮模式不应阻塞
        self.assertEqual(len(ev0.sent), 1)
        buttons = event_buttons(ev0)
        self.assertTrue(
            any(b["data"] == {"s": "src", "v": "demo"} for b in buttons if b["data"])
        )
        self.assertTrue(chain_text(ev0.sent[0]))

        ev = await self.click(flow, {"s": "src", "v": "demo"})
        body = chain_text(ev.sent[-1])
        self.assertIn("主题", body)
        self.assertIn("已选（2 项）：公告、日报", body)
        buttons = event_buttons(ev)
        self.assertTrue(any((b["data"] or {}).get("s") == "topics" for b in buttons))
        self.assertTrue(any((b["data"] or {}).get("c") == "ok" for b in buttons))
        # 已选项按钮带 ✅ 前缀（多选状态直观可见），未选项不带
        selected_labels = [
            b["label"]
            for b in buttons
            if (b["data"] or {}).get("s") == "topics" and "v" in (b["data"] or {})
        ]
        self.assertIn("✅ 公告", selected_labels)
        self.assertIn("✅ 日报", selected_labels)
        self.assertIn("活动", selected_labels)

        ev = await self.click(flow, {"s": "topics", "v": "活动"})
        self.assertIn("已选（3 项）：公告、日报、活动", chain_text(ev.sent[-1]))
        # 同一按钮在 1.2 秒去重窗口内会被忽略，这里模拟用户间隔后再次点击取消选择
        _expire_click_debounce(flow)
        ev = await self.click(flow, {"s": "topics", "v": "活动"})
        self.assertIn("已选（2 项）：公告、日报", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "topics", "c": "clear"})
        self.assertIn("已选（0 项）：（无）", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "topics", "v": "公告"})
        self.assertIn("已选（1 项）：公告", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "topics", "v": "日报"})
        self.assertIn("已选（2 项）：公告、日报", chain_text(ev.sent[-1]))

        ev = await self.click(flow, {"s": "topics", "c": "ok"})
        body = chain_text(ev.sent[-1])
        self.assertIn("包含详情", body)
        detail_buttons = event_buttons(ev)
        self.assertTrue(any((b["data"] or {}).get("v") is True for b in detail_buttons))

        ev = await self.click(flow, {"s": "detail", "v": True})
        self.assertIn("推送频率", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "freq", "v": "daily"})
        time_body = chain_text(ev.sent[-1])
        self.assertIn("推送时间（HH:MM）", time_body)
        time_buttons = event_buttons(ev)
        self.assertTrue(
            any((b["data"] or {}).get("v") == "__custom__" for b in time_buttons)
        )
        self.assertTrue(any((b["data"] or {}).get("v") == "08:00" for b in time_buttons))

        # 点击自定义 -> 进入文本输入等待
        custom_ev = make_event("")
        custom_ev.set_button_interaction(
            ButtonInteraction(
                data={"s": "time", "v": "__custom__"}, interaction_id=self.next_iid()
            )
        )
        custom_task = asyncio.create_task(flow.handle_button(custom_ev))
        self._tasks.append(custom_task)
        sid = f"{PRIVATE_UMO}::ou_1"
        for _ in range(80):
            await asyncio.sleep(0)
            if sid in USER_SESSIONS and custom_ev.sent:
                break
        self.assertIn(sid, USER_SESSIONS)
        self.assertIn("请输入", chain_text(custom_ev.sent[-1]))

        # 等待文本期间迟到按钮被拒绝且不推进
        late = await self.click(flow, {"s": "time", "v": "07:00"})
        self.assertIn("当前步骤请直接发文字", chain_text(late.sent[-1]))

        reply_ev = make_event("08:30")
        await SessionWaiter.trigger(sid, reply_ev)
        await asyncio.sleep(0)
        await self.finish_task(custom_task)
        confirm_body = chain_text(reply_ev.sent[-1])
        self.assertIn("确认订阅信息", confirm_body)
        self.assertIn("频率：每天 08:30", confirm_body)
        self.assertIn("投递到：本私聊", confirm_body)
        confirm_buttons = event_buttons(reply_ev)
        self.assertTrue(
            any((b["data"] or {}).get("c") == "confirm" for b in confirm_buttons)
        )
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.step_key, "confirm")

        confirm_id = self.next_iid()
        ev = await self.click(
            flow, {"s": "confirm", "c": "confirm"}, interaction_id=confirm_id
        )
        result = chain_text(ev.sent[-1])
        self.assertIn("🎉 订阅成功（本会话第 1 项）", result)
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            json.loads(rows[0]["params_json"]),
            {"topics": ["公告", "日报"], "detail": True},
        )
        self.assertEqual(rows[0]["frequency"], "daily")
        self.assertEqual(rows[0]["time_hhmm"], "08:30")
        self.assertEqual(self.draft_rows(), [])

        # 重复 interaction_id 只处理一次
        duplicate = await self.click(
            flow, {"s": "confirm", "c": "confirm"}, interaction_id=confirm_id
        )
        self.assertEqual(duplicate.sent, [])

    async def test_button_edge_cases(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        ev0 = make_event("/订阅", sender_id="ou_owner")
        await flow.start_subscribe(ev0)
        self.assertEqual(len(self.draft_rows()), 1)
        self.assertEqual(self.draft_rows()[0]["step_key"], "src")
        self.assertEqual(self.draft_rows()[0]["mode"], "buttons")

        # 他人点击：同 umo 存在他人未过期草稿
        other = await self.click(flow, {"s": "src", "v": "demo"}, sender_id="ou_intruder")
        self.assertIn("这不是你的订阅流程", chain_text(other.sent[-1]))

        # 步骤不匹配（旧按钮）
        mismatch = await self.click(
            flow, {"s": "topics", "v": "公告"}, sender_id="ou_owner"
        )
        self.assertIn("该步骤已更新", chain_text(mismatch.sent[-1]))
        self.assertEqual(self.draft_rows()[0]["step_key"], "src")

        # 重复 interaction_id：同一 id 第二次直接忽略
        dup_id = "dup-src"
        first_click = await self.click(
            flow,
            {"s": "src", "v": "demo"},
            sender_id="ou_owner",
            interaction_id=dup_id,
        )
        self.assertIn("主题", chain_text(first_click.sent[-1]))
        second_click = await self.click(
            flow,
            {"s": "src", "v": "demo"},
            sender_id="ou_owner",
            interaction_id=dup_id,
        )
        self.assertEqual(second_click.sent, [])

        # 过期草稿点击
        expired_umo = "lark:FriendMessage:ou_expired"
        draft = Draft(
            flow_type="subscribe",
            mode="buttons",
            step_key="src",
            ui_state={
                "started_at": now_iso(),
                "actor": {
                    "umo": expired_umo,
                    "sender_id": "ou_expired",
                    "scope": "private",
                },
            },
        )
        draft.ui_state["actor"].update(
            {"is_platform_group_admin": False, "group_probe_unavailable": False}
        )
        save_draft(
            self.db,
            expired_umo,
            "ou_expired",
            draft,
            expires_at="2000-01-01T00:00:00",
        )
        expired = await self.click(
            flow,
            {"s": "src", "v": "demo"},
            umo=expired_umo,
            sender_id="ou_expired",
        )
        self.assertIn("按钮已过期", chain_text(expired.sent[-1]))
        rows = self.db.query("SELECT * FROM flow_sessions WHERE umo = ?", (expired_umo,))
        self.assertEqual(len(rows), 0)
        # 清理其他后台等待（owner 草稿无内存 waiter，直接删草稿）
        delete_draft(self.db, PRIVATE_UMO, "ou_owner")


class PermissionAndTimeoutTest(FlowTestBase):
    async def test_permission_rejections_and_self_only_engine(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        ev = make_event("/订阅", umo=GROUP_UMO, sender_id="u1")
        await flow.start_subscribe(ev)
        text = chain_text(ev.sent[-1])
        self.assertIn("私聊", text)
        self.assertEqual(self.draft_rows(), [])

        flow = self.make_flow(hub={"ui_mode": "text", "blocked_targets": [PRIVATE_UMO]})
        ev = make_event("/订阅")
        await flow.start_subscribe(ev)
        self.assertIn("黑名单", chain_text(ev.sent[-1]))
        self.assertEqual(self.draft_rows(), [])

        # self_only 路径：通过构造具备群管探测可用的 Actor 直接调用引擎
        flow = self.make_flow(hub={"ui_mode": "text", "group_member_subscribe": "allow"})
        actor = Actor(
            umo=GROUP_UMO,
            sender_id="u_member",
            scope="group",
            is_platform_group_admin=False,
            group_probe_unavailable=False,
        )
        decision = check_can_subscribe(actor, flow.prefs)
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.self_only)
        scope = flow._scope_for(actor, decision)
        self.assertEqual(scope, "self_only")
        draft = flow._new_draft("subscribe", "text", "src", scope, actor)
        draft.provider_id = "demo"
        draft.params = {"topics": ["公告"], "detail": False}
        draft.frequency = "daily"
        draft.time_hhmm = "08:00"
        result = await flow._execute_subscribe(draft, actor)
        self.assertIn("订阅成功", result.text)
        self.assertIn(
            "投递到：私聊给我", flow.confirm_step(self.registry.get("demo"), draft).prompt
        )
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["visibility"], "self_only")
        self.assertEqual(rows[0]["owner_sender_id"], "u_member")
        subscription = self.service.get_subscription_by_target(GROUP_UMO)
        item = self.service.get_item(rows[0]["id"])
        self.assertTrue(flow._can_manage_item(actor, subscription, item).allowed)
        # 群内其他成员不可管理
        other = Actor(
            umo=GROUP_UMO,
            sender_id="u_other",
            scope="group",
            is_platform_group_admin=False,
            group_probe_unavailable=False,
        )
        self.assertFalse(flow._can_manage_item(other, subscription, item).allowed)

    async def test_draft_persistence_and_timeouts(self):
        flow = self.make_flow(hub={"ui_mode": "text"}, step_timeout=1, max_seconds=10)
        draft = Draft(
            flow_type="subscribe",
            mode="buttons",
            step_key="topics",
            provider_id="demo",
            params={"topics": ["公告"]},
            frequency="weekly",
            weekdays=[1, 3],
            time_hhmm="08:30",
            scope="self_only",
            ui_state={"started_at": now_iso()},
        )
        save_draft(self.db, "u::o", "s", draft, expires_at="2099-01-01T00:00:00")
        loaded = load_draft(self.db, "u::o", "s")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.flow_type, "subscribe")
        self.assertEqual(loaded.mode, "buttons")
        self.assertEqual(loaded.step_key, "topics")
        self.assertEqual(loaded.params, {"topics": ["公告"]})
        self.assertEqual(loaded.frequency, "weekly")
        self.assertEqual(loaded.weekdays, [1, 3])
        self.assertEqual(loaded.time_hhmm, "08:30")
        self.assertEqual(loaded.scope, "self_only")
        # now 晚于 expires_at -> 删除并返回 None
        self.assertIsNone(load_draft(self.db, "u::o", "s", now="2100-01-01T00:00:00"))
        self.assertEqual(
            self.db.query("SELECT * FROM flow_sessions WHERE umo = 'u::o'"), []
        )
        save_draft(self.db, "u::o", "s", draft, expires_at="2099-01-01T00:00:00")
        delete_draft(self.db, "u::o", "s")
        self.assertIsNone(load_draft(self.db, "u::o", "s"))

        # 文本模式单步超时：回执并清理草稿
        ev0 = make_event("/订阅")
        task = asyncio.create_task(flow.start_subscribe(ev0))
        self._tasks.append(task)
        await self.finish_task(task, timeout=4.0)
        texts = event_text(ev0)
        self.assertIn("选择要订阅的内容源", texts)
        self.assertIn("等待超时", chain_text(ev0.sent[-1]))
        self.assertEqual(self.draft_rows(), [])

        # 整流程超时（引擎）
        actor = self.make_actor()
        started = (datetime.now() - timedelta(seconds=60)).isoformat(timespec="seconds")
        stale = Draft(
            flow_type="subscribe",
            mode="text",
            step_key="src",
            ui_state={
                "started_at": started,
                "actor": {"umo": PRIVATE_UMO, "sender_id": "ou_1", "scope": "private"},
            },
        )
        result = await flow._process(stale, raw="1", actor=actor)
        self.assertEqual(result.kind, "finish")
        self.assertIn("超时", result.text)


class UnsubscribeButtonFlowTest(FlowTestBase):
    async def test_single_selectable_item_click_goes_directly_to_confirm(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        item = self.add_item(["公告"])
        ev0 = make_event("/退订")
        await flow.start_unsubscribe(ev0)
        self.assertIn("选择要退订的订阅项", event_text(ev0))
        self.assertTrue(
            any(
                (b["data"] or {}).get("s") == "usel"
                and (b["data"] or {}).get("v") == str(item.id)
                for b in event_buttons(ev0)
            )
        )

        ev = await self.click(flow, {"s": "usel", "v": str(item.id)})
        body = chain_text(ev.sent[-1])
        # 唯一可退订项：点击后直接到确认页，不再出现选择页 / 完成按钮
        self.assertIn("确认退订以下订阅项", body)
        self.assertNotIn("选择要退订的订阅项", body)
        self.assertNotIn("已选（1 项）", body)
        self.assertTrue(
            any((b["data"] or {}).get("c") == "confirm" for b in event_buttons(ev))
        )

        done = await self.click(flow, {"s": "uconfirm", "c": "confirm"})
        self.assertIn("已退订 1 项", chain_text(done.sent[-1]))
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["cancelled_at"])

    async def test_multiple_items_toggle_accumulates_then_confirm(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        first = self.add_item(["公告"])
        second = self.add_item(["日报"])
        ev0 = make_event("/退订")
        await flow.start_unsubscribe(ev0)
        self.assertIn("选择要退订的订阅项", event_text(ev0))

        ev = await self.click(flow, {"s": "usel", "v": str(first.id)})
        body = chain_text(ev.sent[-1])
        # 多项时点选后仍停留在选择页，已选项带 ✅，点「完成」才进确认
        self.assertIn("选择要退订的订阅项", body)
        self.assertIn("已选（1 项）", body)
        self.assertNotIn("确认退订以下订阅项", body)
        labels = [
            b["label"]
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "usel" and "v" in (b["data"] or {})
        ]
        self.assertTrue(any(lbl.startswith("✅ ") and "公告" in lbl for lbl in labels))
        self.assertTrue(any(not lbl.startswith("✅ ") and "日报" in lbl for lbl in labels))

        ev = await self.click(flow, {"s": "usel", "v": str(second.id)})
        self.assertIn("已选（2 项）", chain_text(ev.sent[-1]))

        ev = await self.click(flow, {"s": "usel", "c": "ok"})
        body = chain_text(ev.sent[-1])
        self.assertIn("确认退订以下订阅项", body)
        self.assertIn("公告", body)
        self.assertIn("日报", body)
        done = await self.click(flow, {"s": "uconfirm", "c": "confirm"})
        self.assertIn("已退订 2 项", chain_text(done.sent[-1]))
        self.assertTrue(all(row["cancelled_at"] for row in self.item_rows()))


class OilSourceHealthRegressionTest(FlowTestBase):
    async def test_oil_src_menu_health_uses_engine_config(self):
        flow = self.make_flow(
            hub={"ui_mode": "text"},
            config={"providers": {"demo": {}, "oil_price": {"app_key": "k"}}},
        )
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("油价", first)
        self.assertNotIn("油价（不可用）", first)
        await self.reply(sid, "退出")
        await self.finish_task(task)

        flow = self.make_flow(
            hub={"ui_mode": "text"},
            config={"providers": {"demo": {}, "oil_price": {"app_key": ""}}},
        )
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("油价（不可用）", first)
        await self.reply(sid, "退出")
        await self.finish_task(task)

    async def test_oil_src_button_apply_checks_engine_config(self):
        flow = self.make_flow(
            hub={"ui_mode": "auto"},
            config={"providers": {"demo": {}, "oil_price": {"app_key": "k"}}},
        )
        ev0 = make_event("/订阅")
        await flow.start_subscribe(ev0)
        ev = await self.click(flow, {"s": "src", "v": "oil_price"})
        self.assertIn("播报类型", chain_text(ev.sent[-1]))
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

        flow = self.make_flow(
            hub={"ui_mode": "auto"},
            config={"providers": {"demo": {}, "oil_price": {}}},
        )
        ev0 = make_event("/订阅")
        await flow.start_subscribe(ev0)
        ev = await self.click(flow, {"s": "src", "v": "oil_price"})
        self.assertIn("内容源当前不可用", chain_text(ev.sent[-1]))
        delete_draft(self.db, PRIVATE_UMO, "ou_1")


class SourceStepSubscribedMarkerTest(FlowTestBase):
    async def test_subscribed_source_marked_and_text_flow_completes(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        self.add_item(["公告"])  # 会话下已有 1 条 demo 有效订阅项
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("1. 测试订阅源（已订阅 1 项）", first)
        self.assertNotIn("不可选", first)

        # 已订阅内容源仍照常可选，并能走完整个订阅流程
        ev = await self.reply(sid, "1")
        self.assertIn("已有 1 项订阅", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "1")
        self.assertIn("主题", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "2")
        self.assertIn("包含详情", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "y")
        self.assertIn("推送频率", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "1")
        self.assertIn("推送时间（HH:MM）", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "08:00")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认订阅信息", confirm)
        self.assertNotIn("已订阅相同内容", confirm)
        ev = await self.reply(sid, "确认")
        result = chain_text(ev.sent[-1])
        self.assertIn("🎉 订阅成功（本会话第 2 项）", result)
        await self.finish_task(task)
        self.assertEqual(len(self.item_rows()), 2)

    async def test_marker_only_for_providers_with_active_items(self):
        flow = self.make_flow(
            hub={"ui_mode": "text"},
            config={"providers": {"demo": {}, "oil_price": {"app_key": "k"}}},
        )
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("测试订阅源", first)
        self.assertNotIn("已订阅", first)
        self.assertIn("油价", first)
        self.assertNotIn("油价（已订阅", first)
        await self.reply(sid, "退出")
        await self.finish_task(task)

        self.add_item(["公告"])
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("测试订阅源（已订阅 1 项）", first)
        # 其他未订阅内容源不带后缀
        self.assertNotIn("油价（已订阅", first)
        await self.reply(sid, "退出")
        await self.finish_task(task)

    async def test_cancelled_items_not_counted(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        first_item = self.add_item(["公告"])
        second_item = self.add_item(["日报"])
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        self.assertIn("测试订阅源（已订阅 2 项）", chain_text(ev0.sent[0]))
        await self.reply(sid, "退出")
        await self.finish_task(task)

        self.db.execute(
            "UPDATE subscription_items SET cancelled_at = ?, enabled = 0 WHERE id = ?",
            (now_iso(), first_item.id),
        )
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        self.assertIn("测试订阅源（已订阅 1 项）", chain_text(ev0.sent[0]))
        await self.reply(sid, "退出")
        await self.finish_task(task)

        self.db.execute(
            "UPDATE subscription_items SET cancelled_at = ?, enabled = 0 WHERE id = ?",
            (now_iso(), second_item.id),
        )
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        first = chain_text(ev0.sent[0])
        self.assertIn("1. 测试订阅源", first)
        self.assertNotIn("已订阅", first)
        await self.reply(sid, "退出")
        await self.finish_task(task)

    async def test_button_mode_marked_but_still_clickable(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        self.add_item(["公告"])
        ev0 = make_event("/订阅")
        await flow.start_subscribe(ev0)
        buttons = event_buttons(ev0)
        src_button = next(b for b in buttons if b["data"] == {"s": "src", "v": "demo"})
        self.assertIn("已订阅 1 项", src_button["label"])
        # 只标注、不禁用：保持默认按钮样式与原有按钮数据
        self.assertEqual(src_button["style"], "default")
        self.assertEqual(set(src_button["data"].keys()), {"s", "v"})

        ev = await self.click(flow, {"s": "src", "v": "demo"})
        self.assertIn("已有 1 项订阅", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "op", "v": "add"})
        self.assertIn("主题", chain_text(ev.sent[-1]))
        # 取消默认已选的 公告、日报，改选 日报、活动，避免与已有订阅项重复
        ev = await self.click(flow, {"s": "topics", "v": "公告"})
        ev = await self.click(flow, {"s": "topics", "v": "活动"})
        self.assertIn("已选（2 项）：日报、活动", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "topics", "c": "ok"})
        self.assertIn("包含详情", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "detail", "v": True})
        self.assertIn("推送频率", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "freq", "v": "daily"})
        time_value = next(
            b["data"]["v"]
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "time"
            and (b["data"] or {}).get("v") not in (None, "__custom__")
        )
        ev = await self.click(flow, {"s": "time", "v": time_value})
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认订阅信息", confirm)
        self.assertNotIn("已订阅相同内容", confirm)
        ev = await self.click(flow, {"s": "confirm", "c": "confirm"})
        self.assertIn("🎉 订阅成功（本会话第 2 项）", chain_text(ev.sent[-1]))
        self.assertEqual(len(self.item_rows()), 2)


class OilWizardButtonTest(FlowTestBase):
    def _oil_flow(self, ui_mode="auto"):
        return self.make_flow(
            hub={"ui_mode": ui_mode},
            config={"providers": {"demo": {}, "oil_price": {"app_key": "k"}}},
        )

    def _oil_actor_payload(self):
        return {
            "umo": PRIVATE_UMO,
            "sender_id": "ou_1",
            "scope": "private",
            "is_platform_group_admin": False,
            "group_probe_unavailable": False,
        }

    def _oil_item_params(self, **overrides):
        params = {
            "kind": "regular",
            "province": "江苏",
            "fuels": ["92"],
            "send_mode": "both",
        }
        params.update(overrides)
        return params

    def _add_oil_item(
        self, *, frequency="daily", weekdays=None, time_hhmm="09:00", **param_overrides
    ):
        provider = self.registry.get("oil_price")
        params, params_key = normalize_params(
            provider, self._oil_item_params(**param_overrides)
        )
        subscription = self.service.ensure_subscription(umo=PRIVATE_UMO, created_by="ou_1")
        item = SubscriptionItem(
            provider_id="oil_price",
            params=params,
            params_key=params_key,
            frequency=frequency,
            weekdays=list(weekdays or []),
            time_hhmm=time_hhmm,
        )
        return self.service.create_item(subscription, item, actor=self.make_actor())

    def _oil_draft(self, **overrides):
        data = {
            "flow_type": "subscribe",
            "mode": "text",
            "provider_id": "oil_price",
            "params": {
                "kind": ["regular"],
                "province": ["江苏"],
                "fuels": ["92"],
                "send_mode": "both",
            },
            "frequency": "daily",
            "weekdays": [],
            "time_hhmm": "09:00",
            "scope": "group",
            "ui_state": {
                "started_at": now_iso(),
                "actor": self._oil_actor_payload(),
            },
        }
        data.update(overrides)
        return Draft(**data)

    async def _open_kind_step(self):
        flow = self._oil_flow()
        ev0 = make_event("/订阅")
        await flow.start_subscribe(ev0)
        ev = await self.click(flow, {"s": "src", "v": "oil_price"})
        return flow, ev

    async def _open_province_step(self):
        flow, ev = await self._open_kind_step()
        # 播报类型多选：默认已选「油价播报」，点完成进入省份
        ev = await self.click(flow, {"s": "kind", "c": "ok"})
        return flow, ev

    async def test_kind_multiselect_toggle_all_clear_and_ok(self):
        flow, ev = await self._open_kind_step()
        body = chain_text(ev.sent[-1])
        self.assertIn("播报类型", body)
        self.assertIn("已选（1 项）：油价播报", body)
        kind_buttons = [
            b
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "kind" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in kind_buttons],
            ["✅ 油价播报", "调价公告", "月度走势"],
        )
        self.assertEqual(kind_buttons[0]["style"], "success")
        controls = {
            b["label"]: b["data"] for b in event_buttons(ev) if "c" in (b["data"] or {})
        }
        self.assertEqual(controls["✅ 完成"], {"s": "kind", "c": "ok"})
        self.assertEqual(controls["🧹 清空"], {"s": "kind", "c": "clear"})
        self.assertEqual(controls["全选"], {"s": "kind", "c": "all"})

        # 再点「油价播报」取消选择
        toggled = await self.click(flow, {"s": "kind", "v": "regular"})
        self.assertIn("已选（0 项）：（无）", chain_text(toggled.sent[-1]))
        # 全选三项
        all_ev = await self.click(flow, {"s": "kind", "c": "all"})
        self.assertIn(
            "已选（3 项）：油价播报、调价公告、月度走势",
            chain_text(all_ev.sent[-1]),
        )
        # 清空后仅选月度走势，完成进入省份
        await self.click(flow, {"s": "kind", "c": "clear"})
        await self.click(flow, {"s": "kind", "v": "monthly"})
        done = await self.click(flow, {"s": "kind", "c": "ok"})
        self.assertIn("省份", chain_text(done.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.params.get("kind"), ["monthly"])
        self.assertEqual(draft.step_key, "province")
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_province_grouped_multiselect_buttons_cross_group_and_controls(self):
        flow, ev = await self._open_province_step()
        body = chain_text(ev.sent[-1])
        self.assertIn("省份", body)
        self.assertIn("已选（1 项）：江苏", body)
        buttons = event_buttons(ev)
        group_buttons = [
            b
            for b in buttons
            if (b["data"] or {}).get("s") == "province" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in group_buttons],
            ["华北", "东北", "华东（已选 1）", "华中", "华南", "西南", "西北"],
        )
        self.assertEqual(
            [b["data"]["v"] for b in group_buttons],
            [
                "__group__:华北",
                "__group__:东北",
                "__group__:华东",
                "__group__:华中",
                "__group__:华南",
                "__group__:西南",
                "__group__:西北",
            ],
        )
        rows = chain_button_rows(ev.sent[-1])
        self.assertEqual([len(row) for row in rows[:-1]], [2, 2, 2, 1])
        self.assertEqual(rows[-1], ["✅ 完成", "默认", "上一步", "取消"])

        # 非法大区：提示无效且仍停留在第一屏
        bad = await self.click(flow, {"s": "province", "v": "__group__:不存在"})
        self.assertIn("无效", chain_text(bad.sent[-1]))
        self.assertTrue(
            any((b["data"] or {}).get("v") == "__group__:华东" for b in event_buttons(bad))
        )

        # 第一屏「上一步」回到播报类型
        prev = await self.click(flow, {"s": "province", "c": "back"})
        self.assertIn("播报类型", chain_text(prev.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.step_key, "kind")
        # 「完成」按钮刚点过，模拟超过 1.2 秒去重窗口后再次点击
        _expire_click_debounce(flow)
        again = await self.click(flow, {"s": "kind", "c": "ok"})
        self.assertIn("省份", chain_text(again.sent[-1]))

        # 进入华东第二屏：默认江苏高亮
        second = await self.click(flow, {"s": "province", "v": "__group__:华东"})
        province_buttons = [
            b
            for b in event_buttons(second)
            if (b["data"] or {}).get("s") == "province" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in province_buttons],
            ["上海", "✅ 江苏", "浙江", "安徽", "福建", "江西", "山东"],
        )
        self.assertEqual(province_buttons[1]["style"], "success")
        self.assertEqual(province_buttons[2]["style"], "default")
        second_rows = chain_button_rows(second.sent[-1])
        self.assertEqual([len(row) for row in second_rows[:-1]], [2, 2, 2, 1])
        self.assertEqual(second_rows[-1], ["✅ 完成", "🧹 清空", "返回大区", "取消"])
        controls = {
            b["label"]: b["data"] for b in event_buttons(second) if "c" in (b["data"] or {})
        }
        self.assertEqual(controls["返回大区"], {"s": "province", "c": "back_group"})
        self.assertEqual(controls["✅ 完成"], {"s": "province", "c": "ok"})
        self.assertEqual(controls["🧹 清空"], {"s": "province", "c": "clear"})
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.ui_state.get("group"), "华东")

        # 点选浙江：pending 累加且不离开大区
        picked = await self.click(flow, {"s": "province", "v": "浙江"})
        self.assertIn("已选（2 项）：江苏、浙江", chain_text(picked.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.ui_state.get("group"), "华东")
        picked_buttons = [
            b
            for b in event_buttons(picked)
            if (b["data"] or {}).get("s") == "province" and "v" in (b["data"] or {})
        ]
        self.assertEqual(picked_buttons[2]["label"], "✅ 浙江")
        self.assertEqual(picked_buttons[2]["style"], "success")

        # 清空：保留大区视图，已选归零
        cleared = await self.click(flow, {"s": "province", "c": "clear"})
        self.assertIn("已选（0 项）：（无）", chain_text(cleared.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.ui_state.get("group"), "华东")
        self.assertTrue(
            any((b["data"] or {}).get("v") == "上海" for b in event_buttons(cleared))
        )

        # 重新选江苏、浙江后返回大区：pending 保留，大区按钮显示已选数量
        # 「浙江」先前点过，模拟超过 1.2 秒去重窗口后再次点击
        _expire_click_debounce(flow)
        await self.click(flow, {"s": "province", "v": "江苏"})
        await self.click(flow, {"s": "province", "v": "浙江"})
        back_group = await self.click(flow, {"s": "province", "c": "back_group"})
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertNotIn("group", draft.ui_state)
        back_labels = [
            b["label"]
            for b in event_buttons(back_group)
            if (b["data"] or {}).get("v", "").startswith("__group__:")
        ]
        self.assertIn("华东（已选 2）", back_labels)

        # 进入华北再选山西：跨大区选择保留
        await self.click(flow, {"s": "province", "v": "__group__:华北"})
        cross = await self.click(flow, {"s": "province", "v": "山西"})
        self.assertIn("已选（3 项）：江苏、浙江、山西", chain_text(cross.sent[-1]))
        done = await self.click(flow, {"s": "province", "c": "ok"})
        body = chain_text(done.sent[-1])
        self.assertIn("油号", body)
        self.assertIn("已选（3 项）：92、95、98", body)
        fuel_labels = [
            b["label"]
            for b in event_buttons(done)
            if (b["data"] or {}).get("s") == "fuels" and "v" in (b["data"] or {})
        ]
        self.assertEqual(fuel_labels, ["✅ 92", "✅ 95", "✅ 98", "0"])
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.params.get("kind"), ["regular"])
        self.assertEqual(draft.params.get("province"), ["山西", "江苏", "浙江"])
        self.assertNotIn("group", draft.ui_state)
        self.assertNotIn("page", draft.ui_state)
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_province_text_pagination_suffix_and_last_page(self):
        flow = self._oil_flow("text")
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "2")
        ev = await self.reply(sid, "1")
        province_text = chain_text(ev.sent[-1])
        self.assertIn("直接回复省份名（如：浙江）", province_text)
        self.assertIn("回复 更多 翻页", province_text)
        self.assertIn("1. 北京", province_text)
        self.assertIn("12. 安徽", province_text)
        self.assertNotIn("13. 福建", province_text)
        self.assertIn("第 1/3 页", province_text)
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.ui_state.get("page"), 1)

        ev = await self.reply(sid, "更多")
        text2 = chain_text(ev.sent[-1])
        self.assertIn("13. 福建", text2)
        self.assertIn("24. 贵州", text2)
        self.assertNotIn("1. 北京", text2)
        self.assertIn("第 2/3 页", text2)
        persisted = json.loads(self.draft_rows()[0]["draft_json"])
        self.assertEqual(persisted["ui_state"]["page"], 2)

        ev = await self.reply(sid, "更多")
        text3 = chain_text(ev.sent[-1])
        self.assertIn("25. 云南", text3)
        self.assertIn("31. 新疆", text3)
        self.assertIn("已是最后一页", text3)

        ev = await self.reply(sid, "更多")
        last_text = chain_text(ev.sent[-1])
        self.assertIn("已是最后一页", last_text)
        self.assertIn("31. 新疆", last_text)

        # 任意页可直接回复完整编号（第 25 项：云南）
        ev = await self.reply(sid, "25")
        self.assertIn("油号", chain_text(ev.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.params.get("province"), ["云南"])
        self.assertNotIn("page", draft.ui_state)
        await self.reply(sid, "退出")
        await self.finish_task(task)

        # 带行政区划后缀的省份名直接命中
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "2")
        await self.reply(sid, "1")
        ev = await self.reply(sid, "浙江省")
        self.assertIn("油号", chain_text(ev.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.params.get("province"), ["浙江"])
        self.assertNotIn("page", draft.ui_state)
        await self.reply(sid, "退出")
        await self.finish_task(task)

        steps = build_param_steps(
            self.registry.get("oil_price"), Draft(provider_id="oil_price")
        )
        kind_step = next(step for step in steps if step.key == "kind")
        province_step = next(step for step in steps if step.key == "province")
        self.assertEqual(kind_step.kind, "multiselect")
        self.assertEqual(province_step.kind, "multiselect")
        self.assertEqual(kind_step.default, ["regular"])
        self.assertEqual(province_step.default, ["江苏"])
        self.assertNotIn("expand", kind_step.meta)
        self.assertNotIn("expand", province_step.meta)
        self.assertEqual(flow._match_option(province_step, "浙江省"), "浙江")
        self.assertEqual(flow._match_option(province_step, "北京市"), "北京")
        self.assertEqual(flow._match_option(province_step, "内蒙古自治区"), "内蒙古")
        self.assertEqual(flow._match_option(province_step, "广西壮族自治区"), "广西")
        self.assertIsNone(flow._match_option(province_step, "浙"))
        self.assertIsNone(flow._match_option(province_step, "浙江省市"))
        ambiguous = Step(
            key="p",
            prompt="p",
            kind="select",
            options=[
                {"label": "北京", "value": "北京"},
                {"label": "北京", "value": "京"},
            ],
        )
        self.assertIsNone(flow._match_option(ambiguous, "北京市"))

    async def test_oil_text_multiselect_confirm_and_batch_execute(self):
        flow = self._oil_flow("text")
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "2")  # 油价
        ev = await self.reply(sid, "1,2")  # 油价播报 + 调价公告
        self.assertIn("省份", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "江苏 浙江")
        self.assertIn("油号", chain_text(ev.sent[-1]))
        ev_mode = await self.reply(sid, "1")  # 92 → 消息形态步骤（select）
        mode_text = chain_text(ev_mode.sent[-1])
        self.assertIn("消息形态", mode_text)
        self.assertIn("1. 文字 + 海报", mode_text)
        self.assertIn("2. 仅文字", mode_text)
        self.assertIn("3. 仅海报", mode_text)
        ev_freq = await self.reply(sid, "1")  # 文字 + 海报 -> 频率步骤
        freq_text = chain_text(ev_freq.sent[-1])
        self.assertIn("推送频率", freq_text)
        self.assertIn("1. 每天", freq_text)
        self.assertIn("2. 每周", freq_text)
        self.assertNotIn("暂停", freq_text)
        self.assertNotIn("仅事件触发", freq_text)
        ev = await self.reply(sid, "1")  # 每天
        self.assertIn("推送时间", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "08:30")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认订阅信息", confirm)
        self.assertIn("参数：播报类型：油价播报、调价公告 ｜ 省份：江苏、浙江", confirm)
        self.assertIn("将包含 3 个推送内容：", confirm)
        self.assertNotIn("将创建", confirm)
        self.assertIn("· 油价播报｜江苏｜文字 + 海报｜每天 08:30", confirm)
        self.assertIn("· 油价播报｜浙江｜文字 + 海报｜每天 08:30", confirm)
        self.assertIn(
            "· 调价公告｜文字 + 海报｜事件触发（公告发布时推送）", confirm
        )
        ev = await self.reply(sid, "确认")
        result = chain_text(ev.sent[-1])
        self.assertIn("🎉 订阅成功（本会话第 1 项）", result)
        self.assertIn("参数：播报类型：油价播报、调价公告 ｜ 省份：江苏、浙江", result)
        self.assertIn("频率：每天 08:30", result)
        await self.finish_task(task)
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        params = json.loads(row["params_json"])
        self.assertEqual(params["kind"], ["regular", "official"])
        self.assertEqual(params["province"], ["江苏", "浙江"])
        self.assertEqual(row["frequency"], "daily")
        self.assertEqual(json.loads(row["weekdays_json"]), [])
        self.assertEqual(row["time_hhmm"], "08:30")

    async def test_oil_official_only_skips_schedule_steps(self):
        flow = self._oil_flow("text")
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "2")  # 油价
        ev = await self.reply(sid, "2")  # 仅调价公告
        self.assertIn("省份", chain_text(ev.sent[-1]))
        await self.reply(sid, "1")  # 北京
        await self.reply(sid, "1")  # 92
        ev = await self.reply(sid, "1")  # 消息形态：文字 + 海报
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认订阅信息", confirm)
        self.assertIn(
            "· 调价公告｜文字 + 海报｜事件触发（公告发布时推送）", confirm
        )
        self.assertNotIn("推送频率", confirm)
        ev = await self.reply(sid, "确认")
        self.assertIn("🎉 订阅成功（本会话第 1 项）", chain_text(ev.sent[-1]))
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["params_json"])["kind"], ["official"])
        self.assertEqual(json.loads(rows[0]["params_json"])["province"], ["北京"])
        self.assertEqual(rows[0]["frequency"], "event")
        self.assertEqual(json.loads(rows[0]["weekdays_json"]), [])
        await self.finish_task(task)

    async def test_oil_frequency_options_and_step_filtering_unit(self):
        flow = self._oil_flow("text")
        provider = self.registry.get("oil_price")
        sub_regular = Draft(
            flow_type="subscribe", provider_id="oil_price", params={"kind": ["regular"]}
        )
        self.assertEqual(
            [o["value"] for o in flow._frequency_options(provider, sub_regular)],
            ["daily", "weekly"],
        )
        sub_monthly = Draft(
            flow_type="subscribe", provider_id="oil_price", params={"kind": "monthly"}
        )
        self.assertEqual(
            [o["value"] for o in flow._frequency_options(provider, sub_monthly)],
            ["daily", "weekly"],
        )
        modify = Draft(
            flow_type="modify", provider_id="oil_price", params={"kind": "regular"}
        )
        self.assertEqual(
            [o["value"] for o in flow._frequency_options(provider, modify)],
            ["daily", "weekly"],
        )
        modify_official = Draft(
            flow_type="modify", provider_id="oil_price", params={"kind": ["official"]}
        )
        self.assertEqual(flow.schedule_steps(provider, modify_official), [])
        official_only = Draft(
            flow_type="subscribe",
            mode="text",
            provider_id="oil_price",
            params={"kind": ["official"]},
        )
        self.assertEqual(flow.schedule_steps(provider, official_only), [])
        regular = Draft(
            flow_type="subscribe",
            mode="text",
            provider_id="oil_price",
            params={"kind": ["regular", "monthly"]},
        )
        self.assertEqual(
            [step.key for step in flow.schedule_steps(provider, regular)],
            ["freq", "time"],
        )
        demo = self.registry.get("demo")
        demo_sub = Draft(flow_type="subscribe", provider_id="demo")
        demo_values = [o["value"] for o in flow._frequency_options(demo, demo_sub)]
        self.assertIn("off", demo_values)
        self.assertIn("daily", demo_values)

    async def test_oil_modify_flow_multiselect_saves_lists(self):
        flow = self._oil_flow("text")
        item = self._add_oil_item()
        ev0 = make_event("/修改订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_modify")
        await self.reply(sid, "1")  # 选择订阅项
        await self.reply(sid, "1")  # 只改参数
        ev = await self.reply(sid, "油价播报、调价公告")
        self.assertIn("省份", chain_text(ev.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.params.get("kind"), ["regular", "official"])
        ev = await self.reply(sid, "浙江")
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.params.get("province"), ["浙江"])
        self.assertIn("油号", chain_text(ev.sent[-1]))
        await self.reply(sid, "1")
        ev = await self.reply(sid, "1")  # 消息形态：文字 + 海报
        confirm = chain_text(ev.sent[-1])
        self.assertIn("确认修改订阅项", confirm)
        self.assertIn("播报类型：油价播报 → 油价播报、调价公告", confirm)
        self.assertIn("省份：江苏 → 浙江", confirm)
        self.assertNotIn("将创建", confirm)
        ev = await self.reply(sid, "确认")
        self.assertIn("已更新第 1 项订阅", chain_text(ev.sent[-1]))
        await self.finish_task(task)
        row = self.item_rows()[0]
        self.assertEqual(row["id"], item.id)
        self.assertEqual(json.loads(row["params_json"])["province"], ["浙江"])
        self.assertEqual(json.loads(row["params_json"])["kind"], ["regular", "official"])

        # modify 的步骤声明同样是多选（列表默认值）
        modify_steps = build_param_steps(
            self.registry.get("oil_price"),
            Draft(flow_type="modify", provider_id="oil_price"),
        )
        by_key = {step.key: step for step in modify_steps}
        self.assertEqual(by_key["kind"].kind, "multiselect")
        self.assertEqual(by_key["province"].kind, "multiselect")
        self.assertEqual(by_key["kind"].default, ["regular"])
        self.assertEqual(by_key["province"].default, ["江苏"])

    async def test_oil_confirm_preview_duplicate_and_limit_warning(self):
        flow = self._oil_flow("text")
        provider = self.registry.get("oil_price")
        self._add_oil_item()
        duplicate_draft = self._oil_draft()
        duplicate_prompt = flow.confirm_step(provider, duplicate_draft).prompt
        self.assertIn("参数：播报类型：油价播报 ｜ 省份：江苏", duplicate_prompt)
        self.assertIn("将包含 1 个推送内容：", duplicate_prompt)
        self.assertIn("· 油价播报｜江苏｜文字 + 海报｜每天 09:00", duplicate_prompt)
        self.assertIn("已订阅相同内容", duplicate_prompt)
        self.assertNotIn("将创建", duplicate_prompt)

        self._add_oil_item(province="浙江")
        flow.prefs.max_items_per_target = 2
        draft = self._oil_draft(
            params={
                "kind": ["regular", "monthly"],
                "province": ["江苏", "浙江"],
                "fuels": ["92"],
                "send_mode": "both",
            }
        )
        prompt = flow.confirm_step(provider, draft).prompt
        self.assertIn("参数：播报类型：油价播报、月度走势 ｜ 省份：江苏、浙江", prompt)
        self.assertIn("将包含 4 个推送内容：", prompt)
        self.assertIn("· 油价播报｜江苏｜文字 + 海报｜每天 09:00", prompt)
        self.assertIn("· 油价播报｜浙江｜文字 + 海报｜每天 09:00", prompt)
        self.assertIn("· 月度走势｜江苏｜文字 + 海报｜每月 1 日 09:00", prompt)
        self.assertIn("· 月度走势｜浙江｜文字 + 海报｜每月 1 日 09:00", prompt)
        self.assertIn(
            "⚠️ 超出本会话剩余额度（上限 2 项，当前 2 项），请返回减少选择或先退订",
            prompt,
        )
        self.assertNotIn("将创建", prompt)

    async def test_oil_execute_multi_saves_single_item_with_schedules(self):
        flow = self._oil_flow("text")
        existing = self._add_oil_item()
        draft = self._oil_draft(
            params={
                "kind": ["regular", "monthly"],
                "province": ["江苏", "浙江"],
                "fuels": ["92"],
                "send_mode": "both",
            },
            frequency="weekly",
            weekdays=[1, 3],
            time_hhmm="08:30",
        )
        result = await flow._execute_subscribe(draft, self.make_actor())
        self.assertIn("🎉 订阅成功（本会话第 2 项）", result.text)
        self.assertIn("参数：播报类型：油价播报、月度走势 ｜ 省份：江苏、浙江", result.text)
        self.assertIn("频率：每周一、三 08:30", result.text)
        rows = self.item_rows()
        self.assertEqual(len(rows), 2)
        new_rows = [row for row in rows if row["id"] != existing.id]
        self.assertEqual(len(new_rows), 1)
        new_row = new_rows[0]
        params = json.loads(new_row["params_json"])
        self.assertEqual(params["kind"], ["regular", "monthly"])
        self.assertEqual(params["province"], ["江苏", "浙江"])
        self.assertEqual(new_row["frequency"], "weekly")
        self.assertEqual(json.loads(new_row["weekdays_json"]), [1, 3])
        self.assertEqual(new_row["time_hhmm"], "08:30")

    async def test_oil_execute_limit_rejects_single_item(self):
        flow = self._oil_flow("text")
        flow.prefs.max_items_per_target = 1
        self._add_oil_item()
        draft = self._oil_draft(
            params={
                "kind": ["regular"],
                "province": ["浙江"],
                "fuels": ["92"],
                "send_mode": "both",
            }
        )
        result = await flow._execute_subscribe(draft, self.make_actor())
        self.assertIn("本会话订阅项已达上限", result.text)
        self.assertIn("上限（1 项）", result.text)
        self.assertEqual(len(self.item_rows()), 1)

    async def test_oil_execute_all_duplicates_reports_existing(self):
        flow = self._oil_flow("text")
        self._add_oil_item()
        draft = self._oil_draft()
        result = await flow._execute_subscribe(draft, self.make_actor())
        self.assertIn(
            "已订阅相同内容，可发送 /修改订阅 修改，或回复 退出 取消", result.text
        )
        self.assertEqual(len(self.item_rows()), 1)
        self.assertEqual(len(self.audit_rows("subscription_create")), 1)

    async def test_oil_modify_buttons_use_multiselect_controls(self):
        flow = self._oil_flow("auto")
        item = self._add_oil_item()
        ev0 = make_event("/修改订阅")
        await flow.start_modify(ev0)
        ev = await self.click(flow, {"s": "item", "v": str(item.id)})
        self.assertIn("修改范围", chain_text(ev.sent[-1]))
        ev = await self.click(flow, {"s": "scope", "v": "params"})
        self.assertIn("播报类型", chain_text(ev.sent[-1]))
        self.assertIn("已选（1 项）：油价播报", chain_text(ev.sent[-1]))
        kind_buttons = [
            b
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "kind" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in kind_buttons],
            ["✅ 油价播报", "调价公告", "月度走势"],
        )
        toggled = await self.click(flow, {"s": "kind", "v": "official"})
        self.assertIn("已选（2 项）：油价播报、调价公告", chain_text(toggled.sent[-1]))
        ev = await self.click(flow, {"s": "kind", "c": "ok"})
        self.assertIn("省份", chain_text(ev.sent[-1]))
        self.assertIn("已选（1 项）：江苏", chain_text(ev.sent[-1]))
        group_buttons = [
            b
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "province" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in group_buttons],
            ["华北", "东北", "华东（已选 1）", "华中", "华南", "西南", "西北"],
        )
        self.assertEqual(
            chain_button_rows(ev.sent[-1])[-1], ["✅ 完成", "默认", "上一步", "取消"]
        )
        second = await self.click(flow, {"s": "province", "v": "__group__:华东"})
        province_buttons = [
            b
            for b in event_buttons(second)
            if (b["data"] or {}).get("s") == "province" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in province_buttons],
            ["上海", "✅ 江苏", "浙江", "安徽", "福建", "江西", "山东"],
        )
        self.assertEqual(
            chain_button_rows(second.sent[-1])[-1],
            ["✅ 完成", "🧹 清空", "返回大区", "取消"],
        )
        picked = await self.click(flow, {"s": "province", "v": "浙江"})
        self.assertIn("已选（2 项）：江苏、浙江", chain_text(picked.sent[-1]))
        done = await self.click(flow, {"s": "province", "c": "ok"})
        self.assertIn("油号", chain_text(done.sent[-1]))
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    def test_expand_subscribe_variants_preview_helper(self):
        from astrbot_plugin_push_hub.hub.flow import expand_subscribe_variants
        from astrbot_plugin_push_hub.hub.models import ParamSpec

        provider = self.registry.get("oil_price")
        variants = expand_subscribe_variants(
            provider,
            {"kind": ["official", "regular"], "province": ["浙江", "江苏"]},
        )
        self.assertEqual(
            [(v["kind"], v["province"]) for v in variants],
            [("regular", "浙江"), ("regular", "江苏"), ("official", "浙江")],
        )
        self.assertTrue(all(isinstance(v["kind"], str) for v in variants))

        class PlainProvider:
            params = [ParamSpec(name="name", label="名称", type="text", default="n")]

        self.assertEqual(
            expand_subscribe_variants(PlainProvider(), {"name": "x"}),
            [{"name": "x"}],
        )

    async def test_oil_text_all_provinces_saves_single_item(self):
        flow = self._oil_flow("text")
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "2")
        await self.reply(sid, "1")
        ev = await self.reply(sid, "全部")
        self.assertIn("油号", chain_text(ev.sent[-1]))
        await self.reply(sid, "1")  # 92
        await self.reply(sid, "1")  # 消息形态：文字 + 海报
        await self.reply(sid, "1")  # 每天
        ev = await self.reply(sid, "09:00")
        confirm = chain_text(ev.sent[-1])
        self.assertIn("将包含 31 个推送内容：", confirm)
        self.assertNotIn("将创建", confirm)
        self.assertNotIn("超出本会话剩余额度", confirm)
        ev = await self.reply(sid, "确认")
        text = chain_text(ev.sent[-1])
        self.assertIn("🎉 订阅成功（本会话第 1 项）", text)
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        params = json.loads(rows[0]["params_json"])
        self.assertEqual(params["kind"], ["regular"])
        self.assertEqual(len(params["province"]), 31)
        self.assertEqual(rows[0]["frequency"], "daily")
        self.assertEqual(rows[0]["time_hhmm"], "09:00")
        await self.finish_task(task)


class KernelProviderContractTest(FlowTestBase):
    def _contract_flow(self):
        return self.make_flow(
            hub={"ui_mode": "text"},
            config={"providers": {"demo": {}, "oil_price": {"app_key": "k"}}},
        )

    def test_trigger_metadata_drives_frequency_and_schedule_steps(self):
        from astrbot_plugin_push_hub.hub.models import ParamSpec

        class TriggeredProvider:
            id = "triggered"
            name = "触发测试"
            events = ["evt"]
            params = [
                ParamSpec(
                    name="mode",
                    label="模式",
                    type="multiselect",
                    options=[
                        {"label": "定时", "value": "timed"},
                        {"label": "事件", "value": "evt", "trigger": "event"},
                    ],
                    default=["timed"],
                )
            ]

        provider = TriggeredProvider()
        flow = SubscriptionFlow()
        self.assertTrue(flow._has_trigger_meta(provider))
        self.assertEqual(
            [o["value"] for o in flow._frequency_options(provider)],
            ["daily", "weekly"],
        )
        timed = Draft(
            flow_type="subscribe",
            provider_id="triggered",
            params={"mode": ["timed"]},
        )
        self.assertFalse(flow._is_event_only(provider, timed.params))
        self.assertEqual(
            [s.key for s in flow.schedule_steps(provider, timed)], ["freq", "time"]
        )
        mixed = Draft(
            flow_type="subscribe",
            provider_id="triggered",
            params={"mode": ["timed", "evt"]},
        )
        self.assertFalse(flow._is_event_only(provider, mixed.params))
        self.assertEqual(
            [s.key for s in flow.schedule_steps(provider, mixed)], ["freq", "time"]
        )
        evt_only = Draft(
            flow_type="subscribe",
            provider_id="triggered",
            params={"mode": ["evt"]},
        )
        self.assertTrue(flow._is_event_only(provider, evt_only.params))
        self.assertEqual(flow.schedule_steps(provider, evt_only), [])
        # 空选择 / 缺失回退默认值（默认值为定时）
        fallback = Draft(
            flow_type="subscribe", provider_id="triggered", params={"mode": []}
        )
        self.assertFalse(flow._is_event_only(provider, fallback.params))
        self.assertEqual(
            [s.key for s in flow.schedule_steps(provider, fallback)], ["freq", "time"]
        )

        # 显式 trigger: schedule 也属于带 trigger 元数据（频率同样只给每天/每周）
        class ScheduleOnlyProvider:
            id = "sched"
            name = "定时测试"
            events = ["evt"]
            params = [
                ParamSpec(
                    name="mode",
                    label="模式",
                    type="select",
                    options=[{"label": "定时", "value": "timed", "trigger": "schedule"}],
                    default="timed",
                )
            ]

        schedule_provider = ScheduleOnlyProvider()
        self.assertTrue(flow._has_trigger_meta(schedule_provider))
        self.assertEqual(
            [o["value"] for o in flow._frequency_options(schedule_provider)],
            ["daily", "weekly"],
        )
        self.assertFalse(flow._is_event_only(schedule_provider, {"mode": "timed"}))

    def test_no_trigger_metadata_keeps_demo_behavior(self):
        flow = self._contract_flow()
        demo = self.registry.get("demo")
        self.assertFalse(flow._has_trigger_meta(demo))
        self.assertEqual(
            [o["value"] for o in flow._frequency_options(demo)],
            ["daily", "weekly", "off"],
        )
        draft = Draft(
            flow_type="subscribe",
            provider_id="demo",
            params={"topics": ["公告"], "detail": True},
        )
        self.assertFalse(flow._is_event_only(demo, draft.params))
        self.assertEqual(
            [s.key for s in flow.schedule_steps(demo, draft)], ["freq", "time"]
        )

    def test_variant_summary_hook_outputs_match_legacy_and_fallback(self):
        flow = self._contract_flow()
        oil = self.registry.get("oil_price")
        self.assertEqual(
            flow._variant_summary_text(
                oil, {"kind": "regular", "province": "江苏"}, "daily", [], "08:30"
            ),
            "· 油价播报｜江苏｜文字 + 海报｜每天 08:30",
        )
        self.assertEqual(
            flow._variant_summary_text(
                oil, {"kind": "official", "province": "江苏"}, "event", [], "09:00"
            ),
            "· 调价公告｜文字 + 海报｜事件触发（公告发布时推送）",
        )
        self.assertEqual(
            flow._variant_summary_text(
                oil, {"kind": "monthly", "province": "江苏"}, "daily", [], "09:00"
            ),
            "· 月度走势｜江苏｜文字 + 海报｜每月 1 日 09:00",
        )
        # 钩子返回 None（无 kind）时回退括号通用摘要
        self.assertEqual(
            flow._variant_summary_text(oil, {}, "daily", [], "09:00"),
            "· 油价｜每天 09:00",
        )
        demo = self.registry.get("demo")
        self.assertEqual(
            flow._variant_summary_text(
                demo, {"topics": ["公告"], "detail": True}, "daily", [], "09:00"
            ),
            "· 测试订阅源｜主题：公告 ｜ 包含详情：是｜每天 09:00",
        )

    def test_match_option_uses_provider_hook_and_keeps_ambiguity_guard(self):
        flow = self._contract_flow()
        provider = self.registry.get("oil_price")
        steps = build_param_steps(provider, Draft(provider_id="oil_price"))
        province_step = next(step for step in steps if step.key == "province")
        self.assertEqual(province_step.meta.get("provider_id"), "oil_price")
        self.assertEqual(flow._match_option(province_step, "浙江省"), "浙江")
        self.assertEqual(flow._match_option(province_step, "北京市"), "北京")
        self.assertEqual(flow._match_option(province_step, "内蒙古自治区"), "内蒙古")
        self.assertEqual(flow._match_option(province_step, "广西壮族自治区"), "广西")
        self.assertIsNone(flow._match_option(province_step, "浙"))
        self.assertIsNone(flow._match_option(province_step, "浙江省市"))
        # 无 provider 元数据的步骤不应用钩子，只做原文精确匹配
        no_meta = Step(
            key="p", prompt="p", kind="select", options=list(province_step.options)
        )
        self.assertIsNone(flow._match_option(no_meta, "浙江省"))
        self.assertEqual(flow._match_option(no_meta, "浙江"), "浙江")
        # 歧义时不猜测
        ambiguous = Step(
            key="p",
            prompt="p",
            kind="select",
            options=[
                {"label": "北京", "value": "北京"},
                {"label": "北京", "value": "京"},
            ],
        )
        self.assertIsNone(flow._match_option(ambiguous, "北京市"))

    def test_kernel_source_has_no_oil_domain_terms(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parent.parent / "hub" / "flow.py").read_text(
            encoding="utf-8"
        )
        for token in (
            "油价",
            "调价",
            "公告发布时",
            "每月 1 日",
            "特别行政区",
            "维吾尔自治区",
            "壮族自治区",
            "回族自治区",
            "自治区",
            '"省"',
            '"市"',
            "province",
            "regular",
            "monthly",
            "official",
            '"kind"',
        ):
            self.assertNotIn(token, source, token)


class GenericMultiselectAndTimeTest(FlowTestBase):
    async def test_multiselect_all_and_weekday_shortcuts_text(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        ev0 = make_event("/订阅")
        task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
        await self.reply(sid, "1")
        ev = await self.reply(sid, "全选")
        self.assertIn("包含详情", chain_text(ev.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.params.get("topics"), ["公告", "活动", "日报"])

        await self.reply(sid, "y")
        ev = await self.reply(sid, "2")  # 每周
        self.assertIn("推送日", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "工作日")
        self.assertIn("推送时间", chain_text(ev.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.weekdays, [1, 2, 3, 4, 5])

        ev = await self.reply(sid, "返回")
        self.assertIn("推送日", chain_text(ev.sent[-1]))
        ev = await self.reply(sid, "周末")
        self.assertIn("推送时间", chain_text(ev.sent[-1]))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.weekdays, [6, 7])
        await self.reply(sid, "退出")
        await self.finish_task(task)

        steps = build_param_steps(self.registry.get("demo"), Draft())
        topics_step = next(step for step in steps if step.key == "topics")
        with self.assertRaises(StepError):
            flow._parse_multi(topics_step, "周末")

    async def test_button_multiselect_all_and_weekdays_selected(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        ev0 = make_event("/订阅")
        await flow.start_subscribe(ev0)
        ev = await self.click(flow, {"s": "src", "v": "demo"})
        self.assertTrue(
            any(
                b["label"] == "全选" and (b["data"] or {}).get("c") == "all"
                for b in event_buttons(ev)
            )
        )
        ev = await self.click(flow, {"s": "topics", "c": "all"})
        self.assertIn("已选（3 项）：公告、活动、日报", chain_text(ev.sent[-1]))
        topic_buttons = [
            b
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "topics" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in topic_buttons],
            ["✅ 公告", "✅ 活动", "✅ 日报"],
        )
        self.assertTrue(all(b["style"] == "success" for b in topic_buttons))

        await self.click(flow, {"s": "topics", "c": "ok"})
        await self.click(flow, {"s": "detail", "v": True})
        ev = await self.click(flow, {"s": "freq", "v": "weekly"})
        self.assertIn("推送日", chain_text(ev.sent[-1]))
        wd_buttons = [
            b
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "wd" and "v" in (b["data"] or {})
        ]
        self.assertEqual(
            [b["label"] for b in wd_buttons],
            [
                "✅ 周一",
                "✅ 周二",
                "✅ 周三",
                "✅ 周四",
                "✅ 周五",
                "周六",
                "周日",
            ],
        )
        ev = await self.click(flow, {"s": "wd", "v": 7})
        wd_labels = [
            b["label"]
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "wd" and "v" in (b["data"] or {})
        ]
        self.assertIn("✅ 周日", wd_labels)
        ev = await self.click(flow, {"s": "wd", "c": "ok"})
        self.assertIn("推送时间", chain_text(ev.sent[-1]))
        time_values = [
            b["data"]["v"]
            for b in event_buttons(ev)
            if (b["data"] or {}).get("s") == "time" and "v" in (b["data"] or {})
        ]
        for value in (
            "07:00",
            "08:00",
            "09:00",
            "12:00",
            "18:00",
            "20:00",
            "__custom__",
        ):
            self.assertIn(value, time_values)
        self.assertEqual(len(time_values), len(set(time_values)))
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_time_schedule_steps_extra_current_and_dedupe(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        provider = self.registry.get("demo")
        draft = Draft(mode="buttons", frequency="daily", time_hhmm="08:30")
        time_step = next(
            step for step in flow.schedule_steps(provider, draft) if step.key == "time"
        )
        self.assertEqual(
            [opt["value"] for opt in time_step.options],
            [
                "07:00",
                "08:00",
                "09:00",
                "12:00",
                "18:00",
                "20:00",
                "08:30",
                "__custom__",
            ],
        )
        common_draft = Draft(mode="buttons", frequency="daily", time_hhmm="09:00")
        common_step = next(
            step
            for step in flow.schedule_steps(provider, common_draft)
            if step.key == "time"
        )
        common_values = [opt["value"] for opt in common_step.options]
        self.assertEqual(common_values.count("09:00"), 1)
        self.assertEqual(common_values[-1], "__custom__")

        text_draft = Draft(mode="text", frequency="daily", time_hhmm="08:30")
        text_step = next(
            step for step in flow.schedule_steps(provider, text_draft) if step.key == "time"
        )
        self.assertEqual(text_step.options, [])
        self.assertEqual(text_step.default, "08:30")

    async def test_oil_confirm_summary_has_province_fuels_weekdays_and_time(self):
        flow = self.make_flow(
            hub={"ui_mode": "text"},
            config={"providers": {"demo": {}, "oil_price": {"app_key": "k"}}},
        )
        provider = self.registry.get("oil_price")
        params = {
            "kind": "regular",
            "province": "浙江",
            "fuels": ["92", "95", "98"],
            "send_mode": "both",
        }
        draft = Draft(
            flow_type="subscribe",
            mode="text",
            provider_id="oil_price",
            params=dict(params),
            frequency="weekly",
            weekdays=[1, 3],
            time_hhmm="08:30",
            scope="private",
        )
        prompt = flow.confirm_step(provider, draft).prompt
        self.assertIn("省份：浙江", prompt)
        self.assertIn("油号：92、95、98", prompt)
        self.assertIn("频率：每周一、三 08:30", prompt)

        draft.flow_type = "modify"
        draft.item_id = 3
        draft.ui_state["original"] = {
            "params": dict(params),
            "frequency": "daily",
            "weekdays": [],
            "time_hhmm": "09:00",
        }
        diff = flow.confirm_step(provider, draft).prompt
        self.assertIn("省份：浙江", diff)
        self.assertIn("油号：92、95、98", diff)
        self.assertIn("推送频率：每天 → 每周", diff)
        self.assertIn("推送日：无 → 周一、周三", diff)
        self.assertIn("推送时间：09:00 → 08:30", diff)


def _fake_card_modules(card_calls):
    """构造假的飞书卡片构建模块与 lark_oapi CardKit/IM 模块。

    lark_oapi 侧提供 CreateCardRequest / CreateCardRequestBody /
    UpdateCardRequest / UpdateCardRequestBody / Card 以及
    CreateMessageRequest / CreateMessageRequestBody 的 builder 形状；
    不再提供 GetMessageRequest（插件已不再读取原消息）。
    """

    def build_button_card(components, message_type):
        card_calls.append({"components": list(components), "message_type": message_type})
        elements = []
        for comp in components:
            if isinstance(comp, Plain):
                if comp.text:
                    elements.append({"tag": "markdown", "content": comp.text})
                continue
            if isinstance(comp, ActionRow):
                columns = []
                for idx, button in enumerate(comp.buttons):
                    style = getattr(button.style, "value", button.style)
                    if style not in ("default", "primary", "danger"):
                        style = "primary" if style == "success" else "default"
                    lark_button = {
                        "tag": "button",
                        "type": style,
                        "text": {
                            "tag": "plain_text",
                            "content": button.label,
                        },
                    }
                    action = getattr(button, "action", None)
                    if isinstance(getattr(action, "data", None), dict):
                        callback_value = {
                            "astrbot_callback": f"cb-{button.id}-{idx}",
                        }
                        if message_type:
                            callback_value["astrbot_message_type"] = message_type
                        lark_button["behaviors"] = [
                            {"type": "callback", "value": callback_value}
                        ]
                    columns.append(
                        {
                            "tag": "column",
                            "width": "auto",
                            "vertical_align": "top",
                            "elements": [lark_button],
                        }
                    )
                if columns:
                    elements.append(
                        {
                            "tag": "column_set",
                            "flex_mode": "flow",
                            "horizontal_spacing": "8px",
                            "columns": columns,
                        }
                    )
        return {
            "schema": "2.0",
            "config": {"width_mode": "fill"},
            "body": {"elements": elements},
        }

    class FakeLarkMessageEvent:
        _build_button_card = staticmethod(build_button_card)

    class _CardBuilder:
        def type(self, value):
            self._type = value
            return self

        def data(self, value):
            self._data = value
            return self

        def build(self):
            return types.SimpleNamespace(
                type=getattr(self, "_type", None),
                data=getattr(self, "_data", None),
            )

    class Card:
        @staticmethod
        def builder():
            return _CardBuilder()

    class _CreateCardBodyBuilder:
        def type(self, value):
            self._type = value
            return self

        def data(self, value):
            self._data = value
            return self

        def build(self):
            return types.SimpleNamespace(
                type=getattr(self, "_type", None),
                data=getattr(self, "_data", None),
            )

    class CreateCardRequestBody:
        @staticmethod
        def builder():
            return _CreateCardBodyBuilder()

    class _CreateCardRequestBuilder:
        def request_body(self, value):
            self._request_body = value
            return self

        def build(self):
            return types.SimpleNamespace(request_body=getattr(self, "_request_body", None))

    class CreateCardRequest:
        @staticmethod
        def builder():
            return _CreateCardRequestBuilder()

    class _UpdateCardBodyBuilder:
        def card(self, value):
            self._card = value
            return self

        def sequence(self, value):
            self._sequence = value
            return self

        def uuid(self, value):
            self._uuid = value
            return self

        def build(self):
            return types.SimpleNamespace(
                card=getattr(self, "_card", None),
                sequence=getattr(self, "_sequence", None),
                uuid=getattr(self, "_uuid", None),
            )

    class UpdateCardRequestBody:
        @staticmethod
        def builder():
            return _UpdateCardBodyBuilder()

    class _UpdateCardRequestBuilder:
        def card_id(self, value):
            self._card_id = value
            return self

        def request_body(self, value):
            self._request_body = value
            return self

        def build(self):
            return types.SimpleNamespace(
                card_id=getattr(self, "_card_id", None),
                request_body=getattr(self, "_request_body", None),
            )

    class UpdateCardRequest:
        @staticmethod
        def builder():
            return _UpdateCardRequestBuilder()

    class _CreateMessageBodyBuilder:
        def receive_id(self, value):
            self._receive_id = value
            return self

        def msg_type(self, value):
            self._msg_type = value
            return self

        def content(self, value):
            self._content = value
            return self

        def build(self):
            return types.SimpleNamespace(
                receive_id=getattr(self, "_receive_id", None),
                msg_type=getattr(self, "_msg_type", None),
                content=getattr(self, "_content", None),
            )

    class CreateMessageRequestBody:
        @staticmethod
        def builder():
            return _CreateMessageBodyBuilder()

    class _CreateMessageRequestBuilder:
        def receive_id_type(self, value):
            self._receive_id_type = value
            return self

        def request_body(self, value):
            self._request_body = value
            return self

        def build(self):
            return types.SimpleNamespace(
                receive_id_type=getattr(self, "_receive_id_type", None),
                request_body=getattr(self, "_request_body", None),
            )

    class CreateMessageRequest:
        @staticmethod
        def builder():
            return _CreateMessageRequestBuilder()

    lark_event_mod = types.ModuleType("astrbot.core.platform.sources.lark.lark_event")
    lark_event_mod.LarkMessageEvent = FakeLarkMessageEvent
    cardkit_v1 = types.ModuleType("lark_oapi.api.cardkit.v1")
    cardkit_v1.Card = Card
    cardkit_v1.CreateCardRequest = CreateCardRequest
    cardkit_v1.CreateCardRequestBody = CreateCardRequestBody
    cardkit_v1.UpdateCardRequest = UpdateCardRequest
    cardkit_v1.UpdateCardRequestBody = UpdateCardRequestBody
    im_v1 = types.ModuleType("lark_oapi.api.im.v1")
    im_v1.CreateMessageRequest = CreateMessageRequest
    im_v1.CreateMessageRequestBody = CreateMessageRequestBody
    modules = {
        "astrbot.core.platform": types.ModuleType("astrbot.core.platform"),
        "astrbot.core.platform.sources": types.ModuleType("astrbot.core.platform.sources"),
        "astrbot.core.platform.sources.lark": types.ModuleType(
            "astrbot.core.platform.sources.lark"
        ),
        "astrbot.core.platform.sources.lark.lark_event": lark_event_mod,
        "lark_oapi": types.ModuleType("lark_oapi"),
        "lark_oapi.api": types.ModuleType("lark_oapi.api"),
        "lark_oapi.api.cardkit": types.ModuleType("lark_oapi.api.cardkit"),
        "lark_oapi.api.cardkit.v1": cardkit_v1,
        "lark_oapi.api.im": types.ModuleType("lark_oapi.api.im"),
        "lark_oapi.api.im.v1": im_v1,
    }
    return modules


def _ok_response(**data_fields):
    return types.SimpleNamespace(
        success=lambda: True,
        code=0,
        msg="ok",
        data=types.SimpleNamespace(**data_fields),
    )


def _fail_response(code=230099, msg="failed"):
    return types.SimpleNamespace(success=lambda: False, code=code, msg=msg)


class _FakeCardKitApi:
    """假 CardKit：acreate 建实体卡、aupdate 更新实体卡。"""

    def __init__(self, update_outcome=None, create_outcome=None, card_ids=None):
        self.calls = []
        self.create_calls = []
        self.update_outcome = update_outcome
        self.create_outcome = create_outcome
        self._card_ids = list(card_ids or [])
        self._counter = 0

    async def acreate(self, request):
        self.create_calls.append(request)
        if isinstance(self.create_outcome, Exception):
            raise self.create_outcome
        if self.create_outcome is not None:
            return self.create_outcome
        self._counter += 1
        card_id = self._card_ids.pop(0) if self._card_ids else f"card_auto_{self._counter}"
        return _ok_response(card_id=card_id)

    async def aupdate(self, request):
        self.calls.append(request)
        if isinstance(self.update_outcome, Exception):
            raise self.update_outcome
        if self.update_outcome is not None:
            return self.update_outcome
        return _ok_response()


class _FakeImMessageApi:
    """假 im.v1.message：只提供 acreate 发送消息（不提供 aget）。"""

    def __init__(self, message_ids=None, outcome=None):
        self.calls = []
        self.outcome = outcome
        self._message_ids = list(message_ids or [])
        self._counter = 0

    async def acreate(self, request):
        self.calls.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        if self.outcome is not None:
            return self.outcome
        self._counter += 1
        message_id = (
            self._message_ids.pop(0) if self._message_ids else f"om_auto_{self._counter}"
        )
        return _ok_response(message_id=message_id)


class _TimingCardKitApi:
    """记录每次 CardKit 更新的起止时间与并发度，用于验证串行与限速。"""

    def __init__(self, delay=0.05, outcome=None):
        self.calls = []
        self.delay = delay
        self.active = 0
        self.max_active = 0
        if outcome is None:
            outcome = _ok_response()
        self._outcome = outcome

    async def aupdate(self, request):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        started = time.monotonic()
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        self.calls.append(
            {
                "request": request,
                "started": started,
                "finished": time.monotonic(),
            }
        )
        return self._outcome


def _fake_bot(cardkit_api, message_api=None):
    if message_api is None:
        message_api = _FakeImMessageApi()
    return types.SimpleNamespace(
        im=types.SimpleNamespace(v1=types.SimpleNamespace(message=message_api)),
        cardkit=types.SimpleNamespace(v1=types.SimpleNamespace(card=cardkit_api)),
    )


def _attach_bot(event, bot, message_type=None):
    event.bot = bot
    if message_type:
        event.message_obj = types.SimpleNamespace(
            type=types.SimpleNamespace(value=message_type)
        )
    return event


def _expire_click_debounce(flow):
    """把按钮去重时间戳拨旧，模拟已超过 1.2 秒去重窗口。"""
    for key in list(flow._recent_clicks):
        flow._recent_clicks[key] = time.monotonic() - 5.0


def _lark_card_event(
    data,
    interaction_id,
    *,
    bot=None,
    platform="lark",
    umo=PRIVATE_UMO,
    sender_id="ou_1",
    message_type="FriendMessage",
):
    ev = make_event("", umo=umo, sender_id=sender_id, platform=platform)
    ev.set_button_interaction(ButtonInteraction(data=data, interaction_id=interaction_id))
    if bot is not None:
        ev.bot = bot
    ev.message_obj = types.SimpleNamespace(type=types.SimpleNamespace(value=message_type))
    return ev


class CardInPlaceUpdateTest(FlowTestBase):
    async def test_first_screen_creates_and_sends_own_card(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_first"])
        im_api = _FakeImMessageApi(message_ids=["om_first"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, _fake_bot(api, im_api), message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)

        # 自己建卡并发消息：不再走 event.send
        self.assertEqual(ev0.sent, [])
        self.assertEqual(len(api.create_calls), 1)
        create_body = api.create_calls[0].request_body
        self.assertEqual(create_body.type, "card_json")
        created_card = json.loads(create_body.data)
        self.assertIs(created_card["config"]["update_multi"], True)
        self.assertEqual(created_card["config"]["width_mode"], "fill")
        self.assertEqual(len(card_calls), 1)
        self.assertEqual(card_calls[0]["message_type"], "FriendMessage")
        components = card_calls[0]["components"]
        self.assertIsInstance(components[0], Plain)
        self.assertIn("选择要订阅的内容源", components[0].text)
        self.assertTrue(any(isinstance(c, ActionRow) for c in components))

        # 发消息：interactive + {"type":"card","data":{"card_id":...}}
        self.assertEqual(len(im_api.calls), 1)
        message_request = im_api.calls[0]
        self.assertEqual(message_request.receive_id_type, "open_id")
        self.assertEqual(message_request.request_body.receive_id, "ou_1")
        self.assertEqual(message_request.request_body.msg_type, "interactive")
        self.assertEqual(
            json.loads(message_request.request_body.content),
            {"type": "card", "data": {"card_id": "card_first"}},
        )

        # 草稿记录 card_id / message_id，便于后续原位更新
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.step_key, "src")
        self.assertEqual(draft.ui_state.get("card_id"), "card_first")
        self.assertEqual(draft.ui_state.get("card_message_id"), "om_first")
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_own_card_group_message_uses_chat_id(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_group"])
        im_api = _FakeImMessageApi(message_ids=["om_group"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        ev = make_event("", umo=GROUP_UMO, sender_id="ou_1", platform="lark")
        ev._group_id = "oc_1"
        _attach_bot(ev, _fake_bot(api, im_api), message_type="GroupMessage")
        actor = self.make_actor(GROUP_UMO, "ou_1")
        draft = flow._new_draft("subscribe", "buttons", "src", "group", actor)
        components = [Plain("群聊卡片")]
        with mock.patch.dict(sys.modules, modules):
            ok = await flow._send_own_card(ev, draft, components, "GroupMessage")
        self.assertTrue(ok)
        request = im_api.calls[0]
        self.assertEqual(request.receive_id_type, "chat_id")
        self.assertEqual(request.request_body.receive_id, "oc_1")
        self.assertEqual(request.request_body.msg_type, "interactive")
        self.assertEqual(
            json.loads(request.request_body.content),
            {"type": "card", "data": {"card_id": "card_group"}},
        )
        self.assertEqual(draft.ui_state.get("card_id"), "card_group")
        self.assertEqual(draft.ui_state.get("card_message_id"), "om_group")
        self.assertEqual(card_calls[0]["message_type"], "GroupMessage")
        delete_draft(self.db, GROUP_UMO, "ou_1")

    async def test_followup_steps_update_same_card_without_new_messages(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_first"])
        im_api = _FakeImMessageApi(message_ids=["om_first"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)
            ev1 = _lark_card_event({"s": "src", "v": "demo"}, self.next_iid(), bot=bot)
            await flow.handle_button(ev1)
            ev2 = _lark_card_event({"s": "topics", "c": "ok"}, self.next_iid(), bot=bot)
            await flow.handle_button(ev2)

        # 后续步骤只走 CardKit 更新：不建新卡、不发新消息、不读原消息
        self.assertEqual(ev0.sent, [])
        self.assertEqual(ev1.sent, [])
        self.assertEqual(ev2.sent, [])
        self.assertFalse(hasattr(im_api, "aget"))
        self.assertEqual(len(api.create_calls), 1)
        self.assertEqual(len(im_api.calls), 1)
        self.assertEqual(len(api.calls), 2)

        first = api.calls[0]
        self.assertEqual(first.card_id, "card_first")
        self.assertEqual(first.request_body.sequence, 1)
        self.assertEqual(first.request_body.card.type, "card_json")
        first_card = json.loads(first.request_body.card.data)
        self.assertIs(first_card["config"]["update_multi"], True)
        self.assertEqual(first_card["config"]["width_mode"], "fill")
        self.assertTrue(first.request_body.uuid)
        self.assertIsInstance(card_calls[1]["components"][0], Plain)
        self.assertIn("主题", card_calls[1]["components"][0].text)

        second = api.calls[1]
        self.assertEqual(second.card_id, "card_first")
        self.assertEqual(second.request_body.sequence, 2)
        self.assertTrue(second.request_body.uuid)
        self.assertNotEqual(second.request_body.uuid, first.request_body.uuid)
        self.assertIsInstance(card_calls[2]["components"][0], Plain)
        self.assertIn("包含详情", card_calls[2]["components"][0].text)

        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.step_key, "detail")
        self.assertEqual(draft.ui_state.get("card_id"), "card_first")
        self.assertEqual(draft.ui_state.get("card_message_id"), "om_first")
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_missing_card_id_sends_new_own_card_instead_of_updating(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        # 无 bot：首屏回退 event.send，草稿里没有 card_id
        ev0 = make_event("/订阅")
        await flow.start_subscribe(ev0)
        self.assertEqual(len(ev0.sent), 1)
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertIsNone(draft.ui_state.get("card_id"))

        api = _FakeCardKitApi(card_ids=["card_new"])
        im_api = _FakeImMessageApi(message_ids=["om_new"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        ev1 = _lark_card_event(
            {"s": "src", "v": "demo"},
            self.next_iid(),
            bot=_fake_bot(api, im_api),
        )
        with mock.patch.dict(sys.modules, modules):
            await flow.handle_button(ev1)

        # 没有 card_id：不调用 aupdate，改为自己建卡并发送
        self.assertEqual(api.calls, [])
        self.assertEqual(len(api.create_calls), 1)
        self.assertEqual(len(im_api.calls), 1)
        self.assertEqual(ev1.sent, [])
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.step_key, "topics")
        self.assertEqual(draft.ui_state.get("card_id"), "card_new")
        self.assertEqual(draft.ui_state.get("card_message_id"), "om_new")
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_own_card_create_or_send_failure_falls_back_to_event_send(self):
        card_calls = []
        modules = _fake_card_modules(card_calls)
        cases = [
            ("create_failed", _fail_response(), None),
            ("create_raises", RuntimeError("cardkit down"), None),
            ("send_failed", None, _fail_response()),
            ("send_raises", None, RuntimeError("im down")),
        ]
        for name, create_outcome, send_outcome in cases:
            with self.subTest(case=name):
                flow = self.make_flow(hub={"ui_mode": "auto"})
                api = _FakeCardKitApi(create_outcome=create_outcome)
                im_api = _FakeImMessageApi(outcome=send_outcome)
                ev0 = make_event("/订阅")
                _attach_bot(ev0, _fake_bot(api, im_api), message_type="FriendMessage")
                with mock.patch.dict(sys.modules, modules):
                    await flow.start_subscribe(ev0)
                self.assertEqual(len(api.create_calls), 1)
                if create_outcome is None:
                    # 建卡成功才走到发消息
                    self.assertEqual(len(im_api.calls), 1)
                else:
                    self.assertEqual(len(im_api.calls), 0)
                # 回退现有 event.send 发送卡片，流程继续
                self.assertEqual(len(ev0.sent), 1)
                self.assertIn("选择要订阅的内容源", chain_text(ev0.sent[-1]))
                draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
                self.assertIsNone(draft.ui_state.get("card_id"))
                self.assertIsNone(draft.ui_state.get("card_message_id"))
                delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_update_failure_falls_back_to_new_own_card_then_event_send(self):
        card_calls = []
        modules = _fake_card_modules(card_calls)
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_first", "card_second"])
        im_api = _FakeImMessageApi(message_ids=["om_first", "om_second"])
        bot = _fake_bot(api, im_api)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)

            # 更新失败（返回 success=False）→ 自己发新卡，不退回 event.send
            api.update_outcome = _fail_response()
            ev1 = _lark_card_event({"s": "src", "v": "demo"}, self.next_iid(), bot=bot)
            await flow.handle_button(ev1)
            self.assertEqual(len(api.calls), 1)
            self.assertEqual(api.calls[0].card_id, "card_first")
            self.assertEqual(len(api.create_calls), 2)
            self.assertEqual(len(im_api.calls), 2)
            self.assertEqual(ev1.sent, [])
            draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
            self.assertEqual(draft.step_key, "topics")
            self.assertEqual(draft.ui_state.get("card_id"), "card_second")
            self.assertEqual(draft.ui_state.get("card_message_id"), "om_second")

            # 更新抛异常且新卡也发不出去 → 回退 event.send，流程继续
            api.update_outcome = RuntimeError("update down")
            api.create_outcome = _fail_response()
            ev2 = _lark_card_event({"s": "topics", "c": "ok"}, self.next_iid(), bot=bot)
            await flow.handle_button(ev2)
            self.assertEqual(len(api.calls), 2)
            self.assertEqual(api.calls[1].card_id, "card_second")
            self.assertEqual(len(api.create_calls), 3)
            self.assertEqual(len(im_api.calls), 2)
            self.assertEqual(len(ev2.sent), 1)
            self.assertIn("包含详情", chain_text(ev2.sent[-1]))
            draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
            self.assertEqual(draft.step_key, "detail")
            self.assertIsNone(draft.ui_state.get("card_id"))
            self.assertIsNone(draft.ui_state.get("card_message_id"))
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_cardkit_skipped_for_non_lark_or_missing_prerequisites(self):
        card_calls = []
        modules = _fake_card_modules(card_calls)
        api = _FakeCardKitApi()
        im_api = _FakeImMessageApi()
        bot = _fake_bot(api, im_api)

        # 1) 非 lark 平台：即使带 bot 也不建卡/更新，完全走 event.send
        flow = self.make_flow(hub={"ui_mode": "auto"})
        umo = "telegram:FriendMessage:tg_1"
        ev0 = make_event("/订阅", umo=umo, sender_id="tg_1", platform="telegram")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        ev1 = _lark_card_event(
            {"s": "src", "v": "demo"},
            self.next_iid(),
            bot=bot,
            platform="telegram",
            umo=umo,
            sender_id="tg_1",
        )
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)
            await flow.handle_button(ev1)
        self.assertEqual(len(ev0.sent), 1)
        self.assertIn("选择要订阅的内容源", chain_text(ev0.sent[-1]))
        self.assertEqual(len(ev1.sent), 1)
        self.assertIn("主题", chain_text(ev1.sent[-1]))
        self.assertEqual(api.create_calls, [])
        self.assertEqual(api.calls, [])
        self.assertEqual(im_api.calls, [])
        self.assertEqual(card_calls, [])
        delete_draft(self.db, umo, "tg_1")

        # 2) lark 但首屏事件没有 bot：走 event.send
        flow2 = self.make_flow(hub={"ui_mode": "auto"})
        ev2 = make_event("/订阅")
        with mock.patch.dict(sys.modules, modules):
            await flow2.start_subscribe(ev2)
        self.assertEqual(len(ev2.sent), 1)
        self.assertIn("选择要订阅的内容源", chain_text(ev2.sent[-1]))

        # bot 只有 im、没有 cardkit：走 event.send
        bot_no_cardkit = types.SimpleNamespace(
            im=types.SimpleNamespace(v1=types.SimpleNamespace(message=im_api))
        )
        click_no_cardkit = _lark_card_event(
            {"s": "src", "v": "demo"},
            self.next_iid(),
            bot=bot_no_cardkit,
        )
        with mock.patch.dict(sys.modules, modules):
            await flow2.handle_button(click_no_cardkit)
        self.assertEqual(len(click_no_cardkit.sent), 1)
        self.assertIn("主题", chain_text(click_no_cardkit.sent[-1]))
        self.assertEqual(api.create_calls, [])
        self.assertEqual(api.calls, [])

        # bot 只有 cardkit、没有 im：走 event.send
        bot_no_im = types.SimpleNamespace(
            cardkit=types.SimpleNamespace(v1=types.SimpleNamespace(card=api))
        )
        click_no_im = _lark_card_event(
            {"s": "topics", "c": "ok"}, self.next_iid(), bot=bot_no_im
        )
        with mock.patch.dict(sys.modules, modules):
            await flow2.handle_button(click_no_im)
        self.assertEqual(len(click_no_im.sent), 1)
        self.assertIn("包含详情", chain_text(click_no_im.sent[-1]))
        self.assertEqual(api.create_calls, [])
        self.assertEqual(api.calls, [])
        self.assertEqual(im_api.calls, [])
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

        # 3) 依赖不可导入：首屏与点击都回退 event.send，不调用任何飞书 API
        flow3 = self.make_flow(hub={"ui_mode": "auto"})
        missing = {
            "astrbot.core.platform.sources.lark.lark_event": None,
            "lark_oapi.api.cardkit.v1": None,
            "lark_oapi.api.im.v1": None,
        }
        ev3 = make_event("/订阅")
        _attach_bot(ev3, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, missing):
            await flow3.start_subscribe(ev3)
        self.assertEqual(len(ev3.sent), 1)
        self.assertIn("选择要订阅的内容源", chain_text(ev3.sent[-1]))
        click_missing = _lark_card_event(
            {"s": "src", "v": "demo"}, self.next_iid(), bot=bot
        )
        with mock.patch.dict(sys.modules, missing):
            await flow3.handle_button(click_missing)
        self.assertEqual(len(click_missing.sent), 1)
        self.assertIn("主题", chain_text(click_missing.sent[-1]))
        self.assertEqual(api.create_calls, [])
        self.assertEqual(api.calls, [])
        self.assertEqual(im_api.calls, [])
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_finish_closes_card_in_place_and_keeps_result_message(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_close"])
        im_api = _FakeImMessageApi(message_ids=["om_close"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)
            ev = _lark_card_event({"s": "src", "c": "quit"}, self.next_iid(), bot=bot)
            await flow.handle_button(ev)

        # 结果消息照常发出，原卡片被原位更新为结束态且去掉按钮
        self.assertEqual(len(ev.sent), 1)
        self.assertIn("已取消", chain_text(ev.sent[-1]))
        self.assertEqual(len(api.create_calls), 1)
        self.assertEqual(len(im_api.calls), 1)
        self.assertEqual(len(api.calls), 1)
        request = api.calls[0]
        self.assertEqual(request.card_id, "card_close")
        body = request.request_body
        self.assertEqual(body.sequence, 1)
        self.assertEqual(body.card.type, "card_json")
        card = json.loads(body.card.data)
        self.assertIs(card["config"]["update_multi"], True)
        components = card_calls[-1]["components"]
        self.assertEqual(len(components), 1)
        self.assertIsInstance(components[0], Plain)
        self.assertIn("已取消", components[0].text)
        self.assertIn("—— 流程已结束 ——", components[0].text)
        self.assertFalse(any(isinstance(c, ActionRow) for c in components))
        self.assertEqual(self.draft_rows(), [])

    async def test_finish_keeps_result_message_when_close_update_fails(self):
        card_calls = []
        modules = _fake_card_modules(card_calls)
        for outcome in (_fail_response(), RuntimeError("cardkit down")):
            flow = self.make_flow(hub={"ui_mode": "auto"})
            api = _FakeCardKitApi(update_outcome=outcome, card_ids=[f"card_{id(outcome)}"])
            im_api = _FakeImMessageApi(message_ids=[f"om_{id(outcome)}"])
            bot = _fake_bot(api, im_api)
            ev0 = make_event("/订阅")
            _attach_bot(ev0, bot, message_type="FriendMessage")
            with mock.patch.dict(sys.modules, modules):
                await flow.start_subscribe(ev0)
                ev = _lark_card_event({"s": "src", "c": "quit"}, self.next_iid(), bot=bot)
                await flow.handle_button(ev)
            # 收尾更新失败/抛异常：结果消息不受影响
            self.assertEqual(len(ev.sent), 1)
            self.assertIn("已取消", chain_text(ev.sent[-1]))
            self.assertEqual(len(api.calls), 1)
            self.assertEqual(self.draft_rows(), [])


class TimeFormCardTest(FlowTestBase):
    """飞书 CardKit 时间步骤表单：注入、回退、提交与校验。"""

    def _time_draft(self, flow, *, card_id=None):
        actor = self.make_actor()
        draft = flow._new_draft("subscribe", "buttons", "time", "private", actor)
        draft.provider_id = "demo"
        draft.params = {"topics": ["公告"], "detail": True}
        draft.frequency = "daily"
        draft.time_hhmm = "09:00"
        draft.mode = "buttons"
        if card_id:
            draft.ui_state["card_id"] = card_id
            draft.ui_state["card_message_id"] = "om_time"
            draft.ui_state["card_seq"] = 0
        flow._save_draft(draft, actor)
        step = flow._find_step(flow._steps_for(draft), "time")
        return draft, step, actor

    @staticmethod
    def _walk_buttons(node, out):
        if isinstance(node, dict):
            if node.get("tag") == "button":
                out.append(node)
            for value in node.values():
                TimeFormCardTest._walk_buttons(value, out)
        elif isinstance(node, list):
            for item in node:
                TimeFormCardTest._walk_buttons(item, out)

    @staticmethod
    def _walk_tags(node, out):
        if isinstance(node, dict):
            tag = node.get("tag")
            if isinstance(tag, str):
                out.append(tag)
            for value in node.values():
                TimeFormCardTest._walk_tags(value, out)
        elif isinstance(node, list):
            for item in node:
                TimeFormCardTest._walk_tags(item, out)

    async def test_time_step_cardkit_card_injects_form_and_hides_custom(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_time"])
        im_api = _FakeImMessageApi(message_ids=["om_time"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        draft, step, _actor = self._time_draft(flow)
        ev = make_event("", platform="lark")
        _attach_bot(ev, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            ok = await flow._send_or_update_step_card(ev, draft, step)

        self.assertTrue(ok)
        self.assertEqual(ev.sent, [])
        card = json.loads(api.create_calls[0].request_body.data)
        self.assertEqual(card["schema"], "2.0")
        self.assertIs(card["config"]["update_multi"], True)
        elements = card["body"]["elements"]
        form = elements[-1]
        self.assertEqual(form["tag"], "form")
        self.assertEqual(form["name"], "push_hub_time_form")
        input_el = form["elements"][0]
        self.assertEqual(input_el["tag"], "input")
        self.assertEqual(input_el["name"], "custom_time")
        self.assertIs(input_el["required"], True)
        self.assertEqual(input_el["placeholder"]["content"], "自定义时间，如 08:30")
        self.assertEqual(input_el["default_value"], "")
        self.assertEqual(input_el["width"], "fill")

        submit_buttons = []
        self._walk_buttons(form["elements"][1:], submit_buttons)
        self.assertEqual(len(submit_buttons), 1)
        submit = submit_buttons[0]
        self.assertEqual(submit["form_action_type"], "submit")
        self.assertEqual(submit["name"], "push_hub_time_submit")
        self.assertEqual(submit["text"]["content"], "确认")

        all_buttons = []
        self._walk_buttons(elements[:-1], all_buttons)
        self.assertFalse(
            any(btn["text"]["content"] == "✏️ 自定义" for btn in all_buttons)
        )
        self.assertTrue(any(btn["text"]["content"] == "09:00" for btn in all_buttons))

        # 主卡片组件副本剔除了「自定义」按钮，提交按钮与其它按钮超时一致
        self.assertEqual(len(card_calls), 2)
        main_components = card_calls[0]["components"]
        self.assertIsInstance(main_components[0], Plain)
        main_rows = [c for c in main_components if isinstance(c, ActionRow)]
        main_data = [
            getattr(button.action, "data", None)
            for row in main_rows
            for button in row.buttons
        ]
        self.assertFalse(any((d or {}).get("v") == "__custom__" for d in main_data))
        self.assertTrue(any((d or {}).get("v") == "09:00" for d in main_data))
        submit_row = card_calls[1]["components"][0]
        self.assertEqual(submit_row.action_timeout, main_rows[0].action_timeout)
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_time_step_message_fallback_keeps_custom_button_without_form(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        draft, step, _actor = self._time_draft(flow)
        card_calls = []
        modules = _fake_card_modules(card_calls)
        ev = make_event("", platform="lark")  # 无 bot：普通消息回退
        with mock.patch.dict(sys.modules, modules):
            ok = await flow._send_or_update_step_card(ev, draft, step)

        self.assertTrue(ok)
        self.assertEqual(card_calls, [])
        buttons = event_buttons(ev)
        self.assertTrue(any((b["data"] or {}).get("v") == "__custom__" for b in buttons))
        self.assertTrue(any(isinstance(c, ActionRow) for c in ev.sent[-1].chain))

        # 不传 time_form 构建的卡片 JSON 保持原样：无表单、保留自定义按钮
        components = flow._build_step_components(draft, step)
        with mock.patch.dict(sys.modules, modules):
            raw_card = flow._build_card_json(components, "FriendMessage")
        self.assertIsNotNone(raw_card)
        plain_card = json.loads(raw_card)
        tags = []
        self._walk_tags(plain_card["body"]["elements"], tags)
        self.assertNotIn("form", tags)
        self.assertNotIn("input", tags)
        self.assertIn("✏️ 自定义", raw_card)
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_form_submit_valid_time_advances_to_confirm(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi()
        im_api = _FakeImMessageApi()
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        draft, _step, actor = self._time_draft(flow, card_id="card_time")
        # 表单提交必须绕过 awaiting_text 拒绝分支
        draft.ui_state["awaiting_text"] = "time"
        flow._save_draft(draft, actor)
        ev = _lark_card_event(
            {
                "s": "time",
                "v": "__form__",
                "__form__": {"custom_time": "8:30"},
            },
            self.next_iid(),
            bot=bot,
        )
        with mock.patch.dict(sys.modules, modules):
            await flow.handle_button(ev)

        self.assertEqual(ev.sent, [])
        self.assertNotIn(f"{PRIVATE_UMO}::ou_1", USER_SESSIONS)
        self.assertEqual(len(api.calls), 1)
        updated = json.loads(api.calls[0].request_body.card.data)
        tags = []
        self._walk_tags(updated["body"]["elements"], tags)
        self.assertNotIn("form", tags)
        self.assertIn("确认订阅信息", card_calls[-1]["components"][0].text)
        self.assertIn("频率：每天 08:30", card_calls[-1]["components"][0].text)
        loaded = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(loaded.step_key, "confirm")
        self.assertEqual(loaded.time_hhmm, "08:30")
        self.assertIsNone(loaded.ui_state.get("time_input"))
        self.assertIsNone(loaded.ui_state.get("awaiting_text"))
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_form_submit_invalid_time_redraws_card_with_error_and_backfill(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi()
        im_api = _FakeImMessageApi()
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        self._time_draft(flow, card_id="card_time")
        ev = _lark_card_event(
            {
                "s": "time",
                "v": "__form__",
                "__form__": {"custom_time": "25:61"},
            },
            self.next_iid(),
            bot=bot,
        )
        with mock.patch.dict(sys.modules, modules):
            await flow.handle_button(ev)

        # 不发纯文本、不进入等待文本
        self.assertEqual(ev.sent, [])
        self.assertNotIn(f"{PRIVATE_UMO}::ou_1", USER_SESSIONS)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(api.calls[0].card_id, "card_time")
        card = json.loads(api.calls[0].request_body.card.data)
        elements = card["body"]["elements"]
        form = elements[-1]
        self.assertEqual(form["tag"], "form")
        self.assertEqual(form["elements"][0]["default_value"], "25:61")
        markdown_text = "\n".join(
            str(el.get("content") or "")
            for el in elements
            if el.get("tag") == "markdown"
        )
        self.assertIn("时间格式应为 HH:MM（如 08:30）", markdown_text)
        self.assertIn("推送时间（HH:MM）", markdown_text)
        all_buttons = []
        self._walk_buttons(elements, all_buttons)
        self.assertFalse(
            any(btn["text"]["content"] == "✏️ 自定义" for btn in all_buttons)
        )
        loaded = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(loaded.step_key, "time")
        self.assertEqual(loaded.ui_state.get("time_input"), "25:61")
        self.assertIsNone(loaded.ui_state.get("awaiting_text"))
        delete_draft(self.db, PRIVATE_UMO, "ou_1")


class ButtonDebounceAndCardThrottleTest(FlowTestBase):
    @mock.patch("astrbot_plugin_push_hub.hub.flow._MAX_CARD_UPDATES_PER_CARD", 3)
    async def test_same_button_within_window_ignored_other_buttons_processed(
        self,
    ):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_debounce", "card_debounce_new"])
        im_api = _FakeImMessageApi(message_ids=["om_debounce", "om_debounce_new"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)
            # 推进到主题步骤
            step_click = _lark_card_event(
                {"s": "src", "v": "demo"}, self.next_iid(), bot=bot
            )
            await flow.handle_button(step_click)
            self.assertEqual(len(api.calls), 1)
            self.assertEqual(step_click.sent, [])

            # 第一下点选「活动」：正常处理并原位刷新
            first = _lark_card_event({"s": "topics", "v": "活动"}, self.next_iid(), bot=bot)
            await flow.handle_button(first)
            self.assertEqual(len(api.calls), 2)
            self.assertEqual(first.sent, [])
            self.assertIn("已选（3 项）", card_calls[-1]["components"][0].text)
            rows_before = self.draft_rows()

            # 1.2 秒内重复点击同一按钮：直接忽略，不刷新、不发消息、草稿不变
            dup = _lark_card_event({"s": "topics", "v": "活动"}, self.next_iid(), bot=bot)
            await flow.handle_button(dup)
            self.assertEqual(len(api.calls), 2)
            self.assertEqual(len(card_calls), 3)
            self.assertEqual(len(api.create_calls), 1)
            self.assertEqual(len(im_api.calls), 1)
            self.assertEqual(dup.sent, [])
            self.assertEqual(self.draft_rows(), rows_before)

            # 不同按钮在窗口内连续点击：都正常处理（取消「公告」）
            other = _lark_card_event({"s": "topics", "v": "公告"}, self.next_iid(), bot=bot)
            await flow.handle_button(other)
            self.assertEqual(len(api.calls), 3)
            self.assertEqual(other.sent, [])
            self.assertIn("已选（2 项）", card_calls[-1]["components"][0].text)

            # 超过去重窗口后再次点击「活动」：正常处理（取消已选的活动）
            # 原卡已原位更新 3 次达到上限，第 4 次改为新建卡片发送
            _expire_click_debounce(flow)
            later = _lark_card_event({"s": "topics", "v": "活动"}, self.next_iid(), bot=bot)
            await flow.handle_button(later)
            self.assertEqual(len(api.calls), 3)
            self.assertEqual(len(api.create_calls), 2)
            self.assertEqual(len(im_api.calls), 2)
            self.assertEqual(later.sent, [])
            self.assertIn("已选（1 项）", card_calls[-1]["components"][0].text)
            draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
            self.assertEqual(draft.ui_state.get("card_id"), "card_debounce_new")
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    @mock.patch("astrbot_plugin_push_hub.hub.flow._MAX_CARD_UPDATES_PER_CARD", 3)
    async def test_fourth_click_after_card_update_cap_creates_new_card(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_cap_1", "card_cap_2"])
        im_api = _FakeImMessageApi(message_ids=["om_cap_1", "om_cap_2"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)
            # 第 1 次更新：进入主题步骤（原卡 card_cap_1）
            step_click = _lark_card_event(
                {"s": "src", "v": "demo"}, self.next_iid(), bot=bot
            )
            await flow.handle_button(step_click)
            self.assertEqual(step_click.sent, [])
            self.assertEqual(len(api.calls), 1)
            self.assertEqual(api.calls[-1].card_id, "card_cap_1")

            # 第 2、3 次更新：同一张卡累计原位更新达到上限 3 次
            for value in ("活动", "公告"):
                _expire_click_debounce(flow)
                click = _lark_card_event(
                    {"s": "topics", "v": value}, self.next_iid(), bot=bot
                )
                await flow.handle_button(click)
                self.assertEqual(click.sent, [])
            self.assertEqual(len(api.calls), 3)
            self.assertEqual([call.request_body.sequence for call in api.calls], [1, 2, 3])
            self.assertTrue(all(c.card_id == "card_cap_1" for c in api.calls))
            self.assertEqual(len(api.create_calls), 1)
            self.assertEqual(len(im_api.calls), 1)

            # 第 4 次点击：达到上限后不再原位更新，改为新建卡片发送
            _expire_click_debounce(flow)
            fourth = _lark_card_event(
                {"s": "topics", "v": "活动"}, self.next_iid(), bot=bot
            )
            await flow.handle_button(fourth)
            self.assertEqual(fourth.sent, [])
            self.assertEqual(len(api.calls), 3)
            self.assertEqual(len(api.create_calls), 2)
            self.assertEqual(len(im_api.calls), 2)
            self.assertEqual(
                json.loads(im_api.calls[-1].request_body.content),
                {"type": "card", "data": {"card_id": "card_cap_2"}},
            )
            self.assertIn("已选（1 项）", card_calls[-1]["components"][0].text)
            draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
            self.assertEqual(draft.ui_state.get("card_id"), "card_cap_2")

            # 新卡片的原位更新计数从 0 重新开始
            _expire_click_debounce(flow)
            fifth = _lark_card_event({"s": "topics", "v": "公告"}, self.next_iid(), bot=bot)
            await flow.handle_button(fifth)
            self.assertEqual(fifth.sent, [])
            self.assertEqual(len(api.calls), 4)
            self.assertEqual(api.calls[-1].card_id, "card_cap_2")
            self.assertEqual(api.calls[-1].request_body.sequence, 1)
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_same_card_updates_are_serialized_and_rate_limited(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _TimingCardKitApi(delay=0.05)
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api)
        ev1 = _lark_card_event({"s": "topics", "v": "公告"}, self.next_iid(), bot=bot)
        ev2 = _lark_card_event({"s": "topics", "v": "活动"}, self.next_iid(), bot=bot)
        actor = self.make_actor()
        draft = flow._new_draft("subscribe", "buttons", "src", "private", actor)
        draft.ui_state["card_id"] = "card_serial"
        components = [Plain("并发刷新测试")]
        with mock.patch.dict(sys.modules, modules):
            results = await asyncio.gather(
                flow._try_update_card(ev1, draft, components, "FriendMessage"),
                flow._try_update_card(ev2, draft, components, "FriendMessage"),
            )
        self.assertEqual(results, [True, True])
        self.assertEqual(len(api.calls), 2)
        # 同一 card_id 的更新不并发
        self.assertEqual(api.max_active, 1)
        first, second = api.calls
        # 两次更新间隔不少于 350ms（留少量调度误差余量）
        self.assertGreaterEqual(second["started"] - first["finished"], 0.34)
        self.assertEqual(first["request"].card_id, "card_serial")
        self.assertEqual(second["request"].card_id, "card_serial")
        self.assertEqual(first["request"].request_body.sequence, 1)
        self.assertEqual(second["request"].request_body.sequence, 2)
        self.assertEqual(first["request"].request_body.card.type, "card_json")
        first_card = json.loads(first["request"].request_body.card.data)
        self.assertIs(first_card["config"]["update_multi"], True)
        self.assertNotEqual(
            first["request"].request_body.uuid,
            second["request"].request_body.uuid,
        )

    async def test_stale_step_button_refreshes_current_step_without_new_card(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_own"])
        im_api = _FakeImMessageApi(message_ids=["om_own"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)
            ev1 = _lark_card_event({"s": "src", "v": "demo"}, self.next_iid(), bot=bot)
            await flow.handle_button(ev1)
            self.assertEqual(len(api.calls), 1)

            # 草稿已在 topics 步骤，点到旧步骤（src）按钮
            _expire_click_debounce(flow)
            stale = _lark_card_event({"s": "src", "v": "demo"}, self.next_iid(), bot=bot)
            await flow.handle_button(stale)

        # 优先原位刷新为当前步骤，不发提示、不新发卡片
        self.assertEqual(stale.sent, [])
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(len(api.create_calls), 1)
        self.assertEqual(len(im_api.calls), 1)
        rendered = card_calls[-1]["components"]
        self.assertIsInstance(rendered[0], Plain)
        self.assertIn("主题", rendered[0].text)
        self.assertNotIn("已更新", rendered[0].text)
        self.assertTrue(any(isinstance(c, ActionRow) for c in rendered))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.step_key, "topics")
        delete_draft(self.db, PRIVATE_UMO, "ou_1")

    async def test_stale_step_button_failure_sends_notice_without_closing_card(
        self,
    ):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_own"])
        im_api = _FakeImMessageApi(message_ids=["om_own"])
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        ev0 = make_event("/订阅")
        _attach_bot(ev0, bot, message_type="FriendMessage")
        with mock.patch.dict(sys.modules, modules):
            await flow.start_subscribe(ev0)
            ev1 = _lark_card_event({"s": "src", "v": "demo"}, self.next_iid(), bot=bot)
            await flow.handle_button(ev1)
            self.assertEqual(len(api.calls), 1)

            api.update_outcome = _fail_response()
            _expire_click_debounce(flow)
            stale = _lark_card_event({"s": "src", "v": "demo"}, self.next_iid(), bot=bot)
            await flow.handle_button(stale)

        # 刷新失败：只发提示，不新发实体卡、不关闭卡片
        self.assertEqual(len(stale.sent), 1)
        self.assertIn("该步骤已更新", chain_text(stale.sent[-1]))
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(len(api.create_calls), 1)
        self.assertEqual(len(im_api.calls), 1)
        rendered = card_calls[-1]["components"]
        self.assertIsInstance(rendered[0], Plain)
        self.assertIn("主题", rendered[0].text)
        self.assertNotIn("流程已结束", rendered[0].text)
        self.assertTrue(any(isinstance(c, ActionRow) for c in rendered))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertEqual(draft.step_key, "topics")
        delete_draft(self.db, PRIVATE_UMO, "ou_1")


class ReviewFixesTest(FlowTestBase):
    async def test_conflict_back_returns_to_param_step(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        item = self.add_item(["公告"])
        actor = self.make_actor()
        draft = flow._new_draft("modify", "text", "conflict", "private", actor)
        draft.item_id = item.id
        draft.provider_id = "demo"
        draft.params = {"topics": ["公告"], "detail": True}
        draft.frequency = "daily"
        draft.time_hhmm = "09:00"
        draft.step_key = "conflict"
        draft.ui_state["scope"] = "params"
        draft.ui_state["conflict_item_id"] = 9999
        result = await flow._process(draft, raw="返回", actor=actor)
        self.assertEqual(result.kind, "prompt")
        self.assertEqual(result.step.key, "detail")
        self.assertIsNone(draft.ui_state.get("conflict_item_id"))

    async def test_text_flow_permission_rechecked_when_blocked(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        actor = self.make_actor()
        draft = flow._new_draft("subscribe", "text", "src", "private", actor)
        draft.provider_id = "demo"
        draft.params = {"topics": ["公告"], "detail": True}
        draft.step_key = "src"
        flow.prefs.blocked_targets.append(PRIVATE_UMO)
        result = await flow._process(draft, raw="1", actor=actor)
        self.assertEqual(result.kind, "finish")
        self.assertIn("黑名单", result.text)
        self.assertEqual(self.item_rows(), [])

    async def test_execute_subscribe_recomputes_visibility_from_actor(self):
        flow = self.make_flow(hub={"ui_mode": "text", "group_member_subscribe": "allow"})
        member = Actor(
            umo=GROUP_UMO,
            sender_id="u_member",
            scope="group",
            is_platform_group_admin=False,
            group_probe_unavailable=False,
        )
        # 群管发起（scope=group）的草稿在确认时已被降权为普通成员
        draft = flow._new_draft("subscribe", "text", "src", "group", member)
        draft.provider_id = "demo"
        draft.params = {"topics": ["公告"], "detail": True}
        draft.frequency = "daily"
        draft.time_hhmm = "09:00"
        result = await flow._execute_subscribe(draft, member)
        self.assertIn("订阅成功", result.text)
        rows = self.item_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["visibility"], "self_only")
        self.assertEqual(rows[0]["owner_sender_id"], "u_member")
        self.assertEqual(draft.scope, "self_only")

        # allow 关闭时，降权后的成员确认直接被拒绝
        flow2 = self.make_flow(hub={"ui_mode": "text"})
        denied_draft = flow2._new_draft("subscribe", "text", "src", "group", member)
        denied_draft.provider_id = "demo"
        denied_draft.params = {"topics": ["日报"], "detail": True}
        denied_draft.frequency = "daily"
        denied_draft.time_hhmm = "09:00"
        denied = await flow2._execute_subscribe(denied_draft, member)
        self.assertEqual(denied.kind, "finish")
        self.assertIn("群管理员", denied.text)
        self.assertEqual(len(self.item_rows()), 1)

    async def test_duplicate_click_key_includes_card_context(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        data = {"s": "topics", "v": "公告"}
        self.assertFalse(flow._is_duplicate_click(PRIVATE_UMO, "ou_1", data, "card_a|t1"))
        self.assertTrue(flow._is_duplicate_click(PRIVATE_UMO, "ou_1", data, "card_a|t1"))
        # 不同卡片 / 流程代次不误吞同一 data
        self.assertFalse(flow._is_duplicate_click(PRIVATE_UMO, "ou_1", data, "card_b|t1"))
        self.assertFalse(flow._is_duplicate_click(PRIVATE_UMO, "ou_1", data, "card_a|t2"))

    @mock.patch("astrbot_plugin_push_hub.hub.flow._MAX_CARD_UPDATES_PER_CARD", 3)
    async def test_card_update_failure_not_counted_and_close_force(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        api = _FakeCardKitApi(card_ids=["card_force"])
        im_api = _FakeImMessageApi()
        card_calls = []
        modules = _fake_card_modules(card_calls)
        bot = _fake_bot(api, im_api)
        actor = self.make_actor()
        draft = flow._new_draft("subscribe", "buttons", "src", "private", actor)
        draft.ui_state["card_id"] = "card_force"
        components = [Plain("刷新")]
        with mock.patch.dict(sys.modules, modules):
            api.update_outcome = _fail_response()
            failed = await flow._try_update_card(
                _lark_card_event({}, self.next_iid(), bot=bot),
                draft,
                components,
                "FriendMessage",
            )
            self.assertFalse(failed)
            self.assertEqual(flow._card_sequences.get("card_force", 0), 0)
            api.update_outcome = None
            for expected in (1, 2, 3):
                ok = await flow._try_update_card(
                    _lark_card_event({}, self.next_iid(), bot=bot),
                    draft,
                    components,
                    "FriendMessage",
                )
                self.assertTrue(ok)
                self.assertEqual(flow._card_sequences["card_force"], expected)
            capped = await flow._try_update_card(
                _lark_card_event({}, self.next_iid(), bot=bot),
                draft,
                components,
                "FriendMessage",
            )
            self.assertFalse(capped)
            self.assertEqual(flow._card_sequences["card_force"], 3)
            await flow._close_source_card(
                _lark_card_event({}, self.next_iid(), bot=bot),
                draft,
                "已结束",
            )
            self.assertEqual(flow._card_sequences["card_force"], 4)
            self.assertEqual(api.calls[-1].request_body.sequence, 4)

    async def test_card_sequence_persisted_and_300317_retries_with_timestamp(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})

        class _SeqCardKitApi(_FakeCardKitApi):
            def __init__(self):
                super().__init__()
                self.responses = []

            async def aupdate(self, request):
                self.calls.append(request)
                if self.responses:
                    return self.responses.pop(0)
                return _ok_response()

        api = _SeqCardKitApi()
        bot = _fake_bot(api)
        modules = _fake_card_modules([])
        actor = self.make_actor()
        draft = flow._new_draft("subscribe", "buttons", "src", "private", actor)
        draft.ui_state["card_id"] = "card_seq"
        draft.ui_state["card_seq"] = 2
        components = [Plain("刷新")]
        with mock.patch.dict(sys.modules, modules):
            # 插件热重载后内存为空：沿用草稿里持久化的 sequence
            ok = await flow._try_update_card(
                _lark_card_event({}, self.next_iid(), bot=bot),
                draft,
                components,
                "FriendMessage",
            )
            self.assertTrue(ok)
            self.assertEqual(api.calls[-1].request_body.sequence, 3)
            self.assertEqual(draft.ui_state["card_seq"], 3)

            # 草稿里也没有 sequence，且飞书侧已有更大值 → 300317 后用时间戳重试
            flow._card_sequences.pop("card_seq", None)
            draft.ui_state.pop("card_seq", None)
            api.responses = [
                _fail_response(code=300317, msg="ErrMsg: sequence number compare failed")
            ]
            before = int(time.time())
            ok = await flow._try_update_card(
                _lark_card_event({}, self.next_iid(), bot=bot),
                draft,
                components,
                "FriendMessage",
            )
            self.assertTrue(ok)
            self.assertEqual(len(api.calls), 3)
            self.assertEqual(api.calls[-2].request_body.sequence, 1)
            self.assertGreaterEqual(api.calls[-1].request_body.sequence, before)
            self.assertEqual(
                flow._card_sequences["card_seq"],
                api.calls[-1].request_body.sequence,
            )

    async def test_handle_button_swallows_unexpected_errors(self):
        flow = self.make_flow(hub={"ui_mode": "auto"})
        ev = make_event("")
        ev.get_button_interaction = mock.Mock(side_effect=RuntimeError("boom"))
        await flow.handle_button(ev)
        self.assertEqual(ev.sent, [])

    async def test_start_modify_with_args_prefills_selected_item(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        item = self.add_item(["公告"])
        ev = make_event("/修改订阅 demo")
        task = asyncio.create_task(flow.start_modify(ev, "demo"))
        self._tasks.append(task)
        for _ in range(80):
            await asyncio.sleep(0)
            if ev.sent:
                break
        self.assertIn("修改范围", event_text(ev))
        draft = load_draft(self.db, PRIVATE_UMO, "ou_1")
        self.assertIsNotNone(draft)
        self.assertEqual(draft.step_key, "scope")
        self.assertEqual(draft.item_id, item.id)
        self.assertEqual(draft.provider_id, "demo")
        self.assertIsNotNone(draft.ui_state.get("original"))

    async def test_start_modify_with_unknown_or_ambiguous_args(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        self.add_item(["公告"])
        ev = make_event("/修改订阅 nope")
        await flow.start_modify(ev, "nope")
        self.assertIn("未找到对应的订阅项", event_text(ev))
        self.assertEqual(self.draft_rows(), [])
        self.add_item(["日报"])
        ev2 = make_event("/修改订阅 demo")
        await flow.start_modify(ev2, "demo")
        self.assertIn("一次只能修改一个订阅项", event_text(ev2))
        self.assertEqual(self.draft_rows(), [])

    async def test_conflict_merge_dirty_weekdays_returns_error(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        keep = self.add_item(["公告"])
        drop = self.add_item(["日报"])
        actor = self.make_actor()
        draft = flow._new_draft("modify", "text", "conflict", "private", actor)
        draft.item_id = keep.id
        draft.provider_id = "demo"
        draft.params = {"topics": ["日报"], "detail": True}
        draft.frequency = "weekly"
        draft.weekdays = ["bad"]
        draft.time_hhmm = "09:00"
        draft.ui_state["conflict_item_id"] = drop.id
        result = await flow._execute_conflict_merge(draft, actor)
        self.assertEqual(result.kind, "finish")
        self.assertIn("星期取值应为 1-7", result.text)
        self.assertFalse(self.service.get_item(drop.id).cancelled)

    async def test_can_manage_item_denies_missing_actor(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        item = self.add_item(["公告"])
        subscription = self.service.get_subscription_by_target(PRIVATE_UMO)
        decision = flow._can_manage_item(None, subscription, item)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.role, "none")


class StepCachePerformanceTest(FlowTestBase):
    """步骤缓存：命中、失效、确认步延迟查库（不回退任何可见行为）。"""

    def _subscribe_draft(
        self,
        flow,
        *,
        step_key="src",
        topics=None,
        detail=True,
        frequency="daily",
        time_hhmm="09:00",
    ):
        actor = self.make_actor()
        draft = flow._new_draft("subscribe", "text", step_key, "private", actor)
        draft.provider_id = "demo"
        draft.params = {"topics": list(topics or ["公告"]), "detail": detail}
        draft.frequency = frequency
        draft.time_hhmm = time_hhmm
        return draft

    async def test_steps_cache_hit_and_confirm_queries_only_at_confirm(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        self.add_item(["公告"])
        draft = self._subscribe_draft(flow, step_key="src")
        with (
            mock.patch.object(
                flow, "subscribe_steps", wraps=flow.subscribe_steps
            ) as build_spy,
            mock.patch.object(
                flow, "_precheck_subscription", wraps=flow._precheck_subscription
            ) as precheck_spy,
            mock.patch.object(
                self.service, "find_conflict", wraps=self.service.find_conflict
            ) as conflict_spy,
            mock.patch.object(
                self.service, "count_items", wraps=self.service.count_items
            ) as count_spy,
        ):
            steps_first = flow._steps_for(draft)
            steps_second = flow._steps_for(draft)
            self.assertEqual(build_spy.call_count, 1)
            self.assertEqual(precheck_spy.call_count, 0)
            self.assertEqual(conflict_spy.call_count, 0)
            self.assertEqual(count_spy.call_count, 0)
            self.assertEqual(
                [step.key for step in steps_first],
                [step.key for step in steps_second],
            )
            self.assertIn("confirm", [step.key for step in steps_first])
            self.assertNotIn("已订阅相同内容", steps_first[-1].prompt)

            # 进入确认步：执行重复项 / 项数查询并生成完整确认页
            draft.step_key = "confirm"
            steps_confirm = flow._steps_for(draft)
            confirm = steps_confirm[-1]
            self.assertEqual(confirm.key, "confirm")
            self.assertEqual(precheck_spy.call_count, 1)
            self.assertEqual(conflict_spy.call_count, 1)
            self.assertEqual(count_spy.call_count, 1)
            self.assertIn("已订阅相同内容", confirm.prompt)

            # 同一确认草稿再次查询命中缓存，不重复查库
            steps_confirm_again = flow._steps_for(draft)
            self.assertEqual(precheck_spy.call_count, 1)
            self.assertEqual(conflict_spy.call_count, 1)
            self.assertEqual(count_spy.call_count, 1)
            self.assertIn("已订阅相同内容", steps_confirm_again[-1].prompt)

            # 草稿内容变化：缓存失效，重复提示随新参数刷新，不出现过期提示
            draft.params = {"topics": ["日报"], "detail": True}
            steps_changed = flow._steps_for(draft)
            self.assertEqual(precheck_spy.call_count, 2)
            self.assertEqual(conflict_spy.call_count, 2)
            self.assertEqual(count_spy.call_count, 2)
            self.assertNotIn("已订阅相同内容", steps_changed[-1].prompt)
            flow._steps_for(draft)
            self.assertEqual(precheck_spy.call_count, 2)

    async def test_steps_cache_invalidates_on_any_draft_change(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        draft = self._subscribe_draft(flow, step_key="freq", frequency="daily")
        daily_keys = [step.key for step in flow._steps_for(draft)]
        self.assertIn("time", daily_keys)
        self.assertNotIn("wd", daily_keys)

        draft.frequency = "off"
        off_keys = [step.key for step in flow._steps_for(draft)]
        self.assertNotIn("time", off_keys)
        self.assertNotIn("wd", off_keys)

        draft.frequency = "weekly"
        draft.weekdays = [1, 3]
        weekly_keys = [step.key for step in flow._steps_for(draft)]
        self.assertIn("wd", weekly_keys)
        self.assertIn("time", weekly_keys)

        # 参数变化后选项默认值同步刷新（不会返回旧选项）
        draft.params = {"topics": ["日报"], "detail": False}
        by_key = {step.key: step for step in flow._steps_for(draft)}
        self.assertEqual(by_key["topics"].default, ["日报"])
        self.assertEqual(by_key["detail"].default, False)
        draft.params = {"topics": ["活动"], "detail": True}
        by_key = {step.key: step for step in flow._steps_for(draft)}
        self.assertEqual(by_key["topics"].default, ["活动"])
        self.assertEqual(by_key["detail"].default, True)

        # 修改流程：修改范围变化后可选步骤同步变化
        item = self.add_item(["公告"])
        actor = self.make_actor()
        modify = flow._new_draft("modify", "text", "scope", "private", actor)
        modify.item_id = item.id
        modify.provider_id = "demo"
        modify.params = {"topics": ["公告"], "detail": True}
        modify.frequency = "daily"
        modify.time_hhmm = "09:00"
        modify.ui_state["original"] = {
            "params": {"topics": ["公告"], "detail": True},
            "frequency": "daily",
            "weekdays": [],
            "time_hhmm": "09:00",
        }
        self.assertEqual([step.key for step in flow._steps_for(modify)], ["item", "scope"])
        modify.ui_state["scope"] = "params"
        params_keys = [step.key for step in flow._steps_for(modify)]
        self.assertIn("topics", params_keys)
        self.assertIn("detail", params_keys)
        self.assertIn("confirm", params_keys)
        self.assertNotIn("freq", params_keys)
        modify.ui_state["scope"] = "schedule"
        schedule_keys = [step.key for step in flow._steps_for(modify)]
        self.assertIn("freq", schedule_keys)
        self.assertIn("time", schedule_keys)
        self.assertNotIn("topics", schedule_keys)

        # 退订流程：已选集合变化后确认步出现 / 文案同步更新
        unsub = flow._new_draft("unsubscribe", "text", "usel", "private", actor)
        unsub.ui_state["selected_ids"] = []
        self.assertEqual([step.key for step in flow._steps_for(unsub)], ["usel"])
        unsub.ui_state["selected_ids"] = [item.id]
        unsub_steps = flow._steps_for(unsub)
        self.assertEqual([step.key for step in unsub_steps], ["usel", "uconfirm"])
        self.assertIn("确认退订以下订阅项", unsub_steps[-1].prompt)

    async def test_save_draft_invalidates_stale_step_cache_entries(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        actor = self.make_actor()
        draft = self._subscribe_draft(flow, step_key="freq", frequency="daily")
        with mock.patch.object(
            flow, "subscribe_steps", wraps=flow.subscribe_steps
        ) as build_spy:
            flow._steps_for(draft)
            self.assertEqual(build_spy.call_count, 1)
            flow._steps_for(draft)
            self.assertEqual(build_spy.call_count, 1)

            # 写库前草稿内容已变化：保存后旧状态缓存必须失效
            draft.frequency = "off"
            flow._save_draft(draft, actor)
            self.assertEqual(build_spy.call_count, 1)
            flow._steps_for(draft)
            self.assertEqual(build_spy.call_count, 2)

            # 新状态已落库：同内容再次查询命中缓存
            flow._save_draft(draft, actor)
            flow._steps_for(draft)
            self.assertEqual(build_spy.call_count, 2)

            # 回到旧状态必须重新构建，不能命中保存前的旧缓存
            draft.frequency = "daily"
            flow._steps_for(draft)
            self.assertEqual(build_spy.call_count, 3)

    async def test_text_flow_defers_confirm_queries_until_confirm_step(self):
        flow = self.make_flow(hub={"ui_mode": "text"})
        self.add_item(["公告"])
        with (
            mock.patch.object(
                flow, "_precheck_subscription", wraps=flow._precheck_subscription
            ) as precheck_spy,
            mock.patch.object(
                self.service, "find_conflict", wraps=self.service.find_conflict
            ) as conflict_spy,
            mock.patch.object(
                self.service, "count_items", wraps=self.service.count_items
            ) as count_spy,
        ):
            ev0 = make_event("/订阅")
            task, sid = await self.start_waiter(flow, ev0, "start_subscribe")
            self.assertIn("选择要订阅的内容源", chain_text(ev0.sent[0]))
            self.assertEqual(precheck_spy.call_count, 0)
            self.assertEqual(conflict_spy.call_count, 0)
            self.assertEqual(count_spy.call_count, 0)

            ev = await self.reply(sid, "1")  # 选择内容源 -> 操作步骤
            self.assertIn("已有 1 项订阅", chain_text(ev.sent[-1]))
            self.assertEqual(precheck_spy.call_count, 0)
            self.assertEqual(conflict_spy.call_count, 0)
            self.assertEqual(count_spy.call_count, 0)

            await self.reply(sid, "1")  # 新增订阅 -> 主题
            ev = await self.reply(sid, "2")  # 主题：活动 -> 包含详情
            self.assertIn("包含详情", chain_text(ev.sent[-1]))
            self.assertEqual(precheck_spy.call_count, 0)
            self.assertEqual(count_spy.call_count, 0)

            await self.reply(sid, "y")  # 包含详情
            await self.reply(sid, "1")  # 推送频率：每天
            self.assertEqual(precheck_spy.call_count, 0)
            self.assertEqual(conflict_spy.call_count, 0)
            self.assertEqual(count_spy.call_count, 0)

            ev = await self.reply(sid, "09:00")  # 进入确认步
            confirm_text = chain_text(ev.sent[-1])
            self.assertIn("确认订阅信息", confirm_text)
            self.assertNotIn("已订阅相同内容", confirm_text)
            self.assertEqual(precheck_spy.call_count, 1)
            self.assertEqual(conflict_spy.call_count, 1)
            self.assertEqual(count_spy.call_count, 1)

            # 同一确认草稿发送控制词：命中缓存，不重复查库
            ev = await self.reply(sid, "帮助")
            self.assertIn("确认订阅信息", chain_text(ev.sent[-1]))
            self.assertEqual(precheck_spy.call_count, 1)
            self.assertEqual(conflict_spy.call_count, 1)
            self.assertEqual(count_spy.call_count, 1)

            ev = await self.reply(sid, "确认")
            self.assertIn("🎉 订阅成功（本会话第 2 项）", chain_text(ev.sent[-1]))
            await self.finish_task(task)
        self.assertEqual(len(self.item_rows()), 2)


if __name__ == "__main__":
    unittest.main()
