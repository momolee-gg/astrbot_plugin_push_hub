import json
import unittest

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.flow import SubscriptionFlow
from astrbot_plugin_push_hub.hub.models import Draft, SubscriptionItem
from astrbot_plugin_push_hub.hub.permissions import Actor, scope_from_umo
from astrbot_plugin_push_hub.hub.provider import build_default_registry
from astrbot_plugin_push_hub.hub.subscription import SubscriptionService, normalize_params

PRIVATE_UMO = "lark:FriendMessage:ou_1"


class HoroscopeFixedFrequencyFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.db.migrate()
        self.registry = build_default_registry()
        self.config = {
            "hub": {},
            "providers": {"oil_price": {"app_key": "k"}, "horoscope": {}},
        }
        self.prefs = Prefs(self.config)
        self.service = SubscriptionService(
            self.db, self.registry, self.prefs, config=self.config
        )
        self.flow = SubscriptionFlow(self.service, self.prefs, config=self.config)
        self.actor = Actor(
            umo=PRIVATE_UMO, sender_id="ou_1", scope=scope_from_umo(PRIVATE_UMO)
        )

    async def asyncTearDown(self):
        self.db.close()

    def _draft(self, provider_id, params, **kwargs):
        return Draft(
            flow_type=kwargs.pop("flow_type", "subscribe"),
            mode=kwargs.pop("mode", "text"),
            provider_id=provider_id,
            params=params,
            **kwargs,
        )

    def test_fixed_frequency_schedule_steps_only_keep_time(self):
        provider = self.registry.get("horoscope")
        self.assertEqual(self.flow._fixed_frequency(provider), "daily")
        draft = self._draft("horoscope", {"star": ["狮子座"]})
        steps = self.flow.schedule_steps(provider, draft)
        self.assertEqual([step.key for step in steps], ["time"])
        self.assertEqual(steps[0].kind, "time")
        self.assertEqual(steps[0].default, "08:00")
        button_draft = self._draft("horoscope", {"star": ["狮子座"]}, mode="buttons")
        button_steps = self.flow.schedule_steps(provider, button_draft)
        self.assertEqual([step.key for step in button_steps], ["time"])
        self.assertTrue(button_steps[0].options)
        stale_weekly = self._draft(
            "horoscope",
            {"star": ["狮子座"]},
            frequency="weekly",
            weekdays=[1],
        )
        self.assertEqual(
            [step.key for step in self.flow.schedule_steps(provider, stale_weekly)],
            ["time"],
        )

    def test_confirm_step_shows_fixed_daily_frequency(self):
        provider = self.registry.get("horoscope")
        draft = self._draft(
            "horoscope",
            {"star": ["狮子座"]},
            frequency="weekly",
            weekdays=[1],
            time_hhmm="08:30",
        )
        step = self.flow.confirm_step(provider, draft, with_checks=False)
        self.assertIn("频率：每天 08:30", step.prompt)
        self.assertNotIn("推送频率", step.prompt)
        self.assertIn("· 狮子座｜文字 + 海报｜每天 08:30", step.prompt)

    def test_message_form_step_rendered_for_feishu_card(self):
        from astrbot_plugin_push_hub.hub.flow_render import ButtonRenderer, TextRenderer

        provider = self.registry.get("horoscope")
        draft = self._draft("horoscope", {"star": ["狮子座"]})
        steps = self.flow.build_steps(provider, draft)
        self.assertEqual([step.key for step in steps], ["star", "send_mode"])
        mode = steps[1]
        self.assertEqual(mode.kind, "select")
        self.assertEqual(mode.default, "both")
        # 交互卡片按钮：三个形态选项 + 默认 / 上一步 / 取消
        rows = ButtonRenderer().render(mode)
        labels = [button["label"] for row in rows for button in row]
        self.assertEqual(labels[:3], ["文字 + 海报", "仅文字", "仅海报"])
        self.assertIn("消息形态", TextRenderer().render(mode))
        draft2 = self._draft(
            "horoscope",
            {"star": ["狮子座"], "send_mode": "image"},
            time_hhmm="08:30",
        )
        step = self.flow.confirm_step(provider, draft2, with_checks=False)
        self.assertIn("· 狮子座｜仅海报｜每天 08:30", step.prompt)

    def test_demo_and_oil_steps_unchanged(self):
        demo = self.registry.get("demo")
        demo_draft = self._draft("demo", {"topics": ["公告"], "detail": True})
        self.assertEqual(self.flow._fixed_frequency(demo), "")
        self.assertEqual(
            [step.key for step in self.flow.schedule_steps(demo, demo_draft)],
            ["freq", "time"],
        )
        demo_weekly = self._draft(
            "demo",
            {"topics": ["公告"], "detail": True},
            frequency="weekly",
            weekdays=[1],
        )
        self.assertEqual(
            [step.key for step in self.flow.schedule_steps(demo, demo_weekly)],
            ["freq", "wd", "time"],
        )
        oil = self.registry.get("oil_price")
        oil_draft = self._draft("oil_price", {"kind": ["regular"], "province": ["江苏"]})
        self.assertEqual(self.flow._fixed_frequency(oil), "")
        self.assertEqual(
            [step.key for step in self.flow.schedule_steps(oil, oil_draft)],
            ["freq", "time"],
        )

    async def test_execute_subscribe_persists_daily_frequency(self):
        draft = self._draft(
            "horoscope",
            {"star": ["狮子座", "白羊座"]},
            frequency="weekly",
            weekdays=[1, 3],
            time_hhmm="08:30",
            scope="private",
        )
        result = await self.flow._execute_subscribe(draft, self.actor)
        self.assertEqual(result.kind, "finish")
        self.assertIn("订阅成功", result.text)
        self.assertIn("频率：每天 08:30", result.text)
        rows = [
            dict(row)
            for row in self.db.query("SELECT * FROM subscription_items ORDER BY id")
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider_id"], "horoscope")
        self.assertEqual(rows[0]["frequency"], "daily")
        self.assertEqual(json.loads(rows[0]["weekdays_json"]), [])
        self.assertEqual(rows[0]["time_hhmm"], "08:30")
        params = json.loads(rows[0]["params_json"])
        self.assertEqual(params["star"], ["狮子座", "白羊座"])

    async def test_execute_modify_forces_daily_frequency(self):
        provider = self.registry.get("horoscope")
        subscription = self.service.ensure_subscription(umo=PRIVATE_UMO, created_by="ou_1")
        params, params_key = normalize_params(provider, {"star": ["狮子座"]})
        item = SubscriptionItem(
            provider_id="horoscope",
            params=params,
            params_key=params_key,
            frequency="daily",
            weekdays=[],
            time_hhmm="08:00",
            visibility="group",
        )
        created = self.service.create_item(subscription, item, actor=self.actor)
        draft = self._draft(
            "horoscope",
            {"star": ["狮子座"]},
            flow_type="modify",
            item_id=created.id,
            frequency="weekly",
            weekdays=[2],
            time_hhmm="09:30",
            scope="private",
        )
        result = await self.flow._execute_modify(draft, self.actor)
        self.assertEqual(result.kind, "finish")
        self.assertIn("已更新", result.text)
        saved = self.service.get_item(created.id)
        self.assertIsNotNone(saved)
        self.assertEqual(saved.frequency, "daily")
        self.assertEqual(saved.weekdays, [])
        self.assertEqual(saved.time_hhmm, "09:30")

    def test_modify_diff_shows_fixed_frequency_for_legacy_weekly_item(self):
        provider = self.registry.get("horoscope")
        legacy = self._draft(
            "horoscope",
            {"star": ["狮子座"]},
            flow_type="modify",
            item_id=1,
            frequency="weekly",
            weekdays=[1],
            time_hhmm="08:00",
        )
        legacy.ui_state["original"] = {
            "params": {"star": ["狮子座"]},
            "frequency": "weekly",
            "weekdays": [1],
            "time_hhmm": "08:00",
        }
        lines = self.flow._modify_diff_lines(provider, legacy)
        self.assertIn("推送频率：每周 → 每天", lines)
        self.assertIn("推送日：周一 → 无", lines)
        self.assertNotIn("推送频率：每周（不变）", lines)

        stale = self._draft(
            "horoscope",
            {"star": ["狮子座"]},
            flow_type="modify",
            item_id=1,
            frequency="weekly",
            weekdays=[3],
            time_hhmm="08:00",
        )
        stale.ui_state["original"] = {
            "params": {"star": ["狮子座"]},
            "frequency": "daily",
            "weekdays": [],
            "time_hhmm": "08:00",
        }
        stale_lines = self.flow._modify_diff_lines(provider, stale)
        self.assertIn("推送频率：每天（不变）", stale_lines)
        self.assertFalse(any(line.startswith("推送日：") for line in stale_lines))

    async def test_execute_conflict_merge_forces_fixed_daily(self):
        provider = self.registry.get("horoscope")
        subscription = self.service.ensure_subscription(umo=PRIVATE_UMO, created_by="ou_1")
        params_keep, key_keep = normalize_params(provider, {"star": ["狮子座"]})
        params_drop, key_drop = normalize_params(provider, {"star": ["白羊座"]})
        keep = self.service.create_item(
            subscription,
            SubscriptionItem(
                provider_id="horoscope",
                params=params_keep,
                params_key=key_keep,
                frequency="daily",
                weekdays=[],
                time_hhmm="08:00",
                visibility="group",
            ),
            actor=self.actor,
        )
        drop = self.service.create_item(
            subscription,
            SubscriptionItem(
                provider_id="horoscope",
                params=params_drop,
                params_key=key_drop,
                frequency="daily",
                weekdays=[],
                time_hhmm="08:00",
                visibility="group",
            ),
            actor=self.actor,
        )
        self.db.execute(
            "UPDATE subscription_items SET frequency = 'weekly', weekdays_json = '[1]' "
            "WHERE id = ?",
            (keep.id,),
        )
        draft = self._draft(
            "horoscope",
            {"star": ["白羊座"]},
            flow_type="modify",
            item_id=keep.id,
            frequency="weekly",
            weekdays=[1],
            time_hhmm="09:00",
            scope="private",
        )
        draft.ui_state["conflict_item_id"] = drop.id
        result = await self.flow._execute_conflict_merge(draft, self.actor)
        self.assertEqual(result.kind, "finish")
        self.assertIn("已合并", result.text)
        saved = self.service.get_item(keep.id)
        self.assertEqual(saved.frequency, "daily")
        self.assertEqual(saved.weekdays, [])
        self.assertEqual(saved.time_hhmm, "09:00")
        self.assertTrue(self.service.get_item(drop.id).cancelled)

    async def test_execute_subscribe_keeps_weekly_for_demo_and_oil(self):
        cases = [
            ("demo", {"topics": ["公告"], "detail": True}),
            ("oil_price", {"kind": ["regular"], "province": ["江苏"]}),
        ]
        for provider_id, params in cases:
            draft = self._draft(
                provider_id,
                params,
                frequency="weekly",
                weekdays=[1, 3],
                time_hhmm="07:30",
                scope="private",
            )
            result = await self.flow._execute_subscribe(draft, self.actor)
            self.assertEqual(result.kind, "finish", provider_id)
            self.assertIn("订阅成功", result.text)
            rows = self.db.query(
                "SELECT * FROM subscription_items WHERE provider_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (provider_id,),
            )
            self.assertEqual(rows[0]["frequency"], "weekly", provider_id)
            self.assertEqual(json.loads(rows[0]["weekdays_json"]), [1, 3], provider_id)
            self.assertEqual(rows[0]["time_hhmm"], "07:30", provider_id)
