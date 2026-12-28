import json
import os
import unittest
from datetime import datetime
from unittest import mock

from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.flow import SubscriptionFlow
from astrbot_plugin_push_hub.hub.models import Draft, SubscriptionItem
from astrbot_plugin_push_hub.hub.permissions import Actor, scope_from_umo
from astrbot_plugin_push_hub.hub.planner import due_items
from astrbot_plugin_push_hub.hub.provider import BuildContext, build_default_registry
from astrbot_plugin_push_hub.hub.subscription import SubscriptionService, normalize_params
from astrbot_plugin_push_hub.providers.zodiac import sources
from astrbot_plugin_push_hub.providers.zodiac.params import ANIMAL_LABELS

PRIVATE_UMO = "lark:FriendMessage:ou_1"
FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fixtures",
    "zodiac",
    "showapi_2219_1.json",
)


def _fixture_data(sx="shu", shenxiao="子鼠"):
    with open(FIXTURE_PATH, encoding="utf-8") as handle:
        raw = json.load(handle)
    data = sources.parse_showapi_2219_1(
        json.dumps(raw, ensure_ascii=False), sx=sx
    )
    data.sx = sx
    data.shenxiao = shenxiao
    return data


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value


class ZodiacFixedFrequencyFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.db.migrate()
        self.registry = build_default_registry()
        self.config = {
            "hub": {},
            "providers": {"oil_price": {"app_key": "k"}, "horoscope": {}, "zodiac": {}},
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
        provider = self.registry.get("zodiac")
        self.assertEqual(self.flow._fixed_frequency(provider), "daily")
        draft = self._draft("zodiac", {"animal": ["猴"]})
        steps = self.flow.schedule_steps(provider, draft)
        self.assertEqual([step.key for step in steps], ["time"])
        self.assertEqual(steps[0].kind, "time")
        self.assertEqual(steps[0].default, "08:00")
        button_draft = self._draft("zodiac", {"animal": ["猴"]}, mode="buttons")
        button_steps = self.flow.schedule_steps(provider, button_draft)
        self.assertEqual([step.key for step in button_steps], ["time"])
        self.assertTrue(button_steps[0].options)
        stale_weekly = self._draft(
            "zodiac",
            {"animal": ["猴"]},
            frequency="weekly",
            weekdays=[1],
        )
        self.assertEqual(
            [step.key for step in self.flow.schedule_steps(provider, stale_weekly)],
            ["time"],
        )

    def test_confirm_step_shows_fixed_daily_frequency(self):
        provider = self.registry.get("zodiac")
        draft = self._draft(
            "zodiac",
            {"animal": ["猴"]},
            frequency="weekly",
            weekdays=[1],
            time_hhmm="08:30",
        )
        step = self.flow.confirm_step(provider, draft, with_checks=False)
        self.assertIn("频率：每天 08:30", step.prompt)
        self.assertNotIn("推送频率", step.prompt)
        self.assertIn("· 猴｜文字 + 海报｜每天 08:30", step.prompt)

    def test_animal_step_is_flat_twelve_and_message_form_step_rendered(self):
        from astrbot_plugin_push_hub.hub.flow_render import ButtonRenderer, TextRenderer

        provider = self.registry.get("zodiac")
        draft = self._draft("zodiac", {"animal": ["猴"]})
        steps = self.flow.build_steps(provider, draft)
        self.assertEqual([step.key for step in steps], ["animal", "send_mode"])
        animal_step = steps[0]
        self.assertEqual(animal_step.kind, "multiselect")
        # 生肖扁平 12 项，不分组
        self.assertEqual(
            [option["value"] for option in animal_step.options], list(ANIMAL_LABELS)
        )
        self.assertEqual(
            [option["label"] for option in animal_step.options], list(ANIMAL_LABELS)
        )
        self.assertNotIn("groups", animal_step.meta or {})
        mode = steps[1]
        self.assertEqual(mode.kind, "select")
        self.assertEqual(mode.default, "both")
        # 交互卡片按钮：三个形态选项 + 默认 / 上一步 / 取消
        rows = ButtonRenderer().render(mode)
        labels = [button["label"] for row in rows for button in row]
        self.assertEqual(labels[:3], ["文字 + 海报", "仅文字", "仅海报"])
        self.assertIn("消息形态", TextRenderer().render(mode))
        draft2 = self._draft(
            "zodiac",
            {"animal": ["猴"], "send_mode": "image"},
            time_hhmm="08:30",
        )
        step = self.flow.confirm_step(provider, draft2, with_checks=False)
        self.assertIn("· 猴｜仅海报｜每天 08:30", step.prompt)

    def test_multi_animal_plan_expands_independent_summaries(self):
        provider = self.registry.get("zodiac")
        draft = self._draft(
            "zodiac",
            {"animal": ["猴", "鸡"], "send_mode": "both"},
            frequency="weekly",
            weekdays=[1],
            time_hhmm="08:30",
        )
        plan = self.flow._subscribe_plan(provider, draft)
        self.assertEqual(len(plan), 2)
        self.assertEqual([entry["params"]["animal"] for entry in plan], ["猴", "鸡"])
        for entry in plan:
            # 固定频率内容源的条目摘要始终按每天输出（不出现周几）
            self.assertEqual(entry["time_hhmm"], "08:30")
            self.assertIn("每天 08:30", entry["summary"])
        self.assertEqual(
            [entry["summary"] for entry in plan],
            ["· 猴｜文字 + 海报｜每天 08:30", "· 鸡｜文字 + 海报｜每天 08:30"],
        )
        self.assertNotEqual(plan[0]["params_key"], plan[1]["params_key"])

    async def test_execute_subscribe_persists_daily_frequency(self):
        draft = self._draft(
            "zodiac",
            {"animal": ["猴", "鸡"], "send_mode": "both"},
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
        self.assertEqual(rows[0]["provider_id"], "zodiac")
        self.assertEqual(rows[0]["frequency"], "daily")
        self.assertEqual(json.loads(rows[0]["weekdays_json"]), [])
        self.assertEqual(rows[0]["time_hhmm"], "08:30")
        params = json.loads(rows[0]["params_json"])
        self.assertEqual(params["animal"], ["猴", "鸡"])
        self.assertEqual(params["send_mode"], "both")

    async def test_multi_animal_due_items_each_build_independent_message(self):
        provider = self.registry.get("zodiac")
        subscription = self.service.ensure_subscription(
            umo=PRIVATE_UMO, created_by="ou_1"
        )
        params, params_key = normalize_params(
            provider, {"animal": ["猴", "鸡"], "send_mode": "both"}
        )
        self.service.create_item(
            subscription,
            SubscriptionItem(
                provider_id="zodiac",
                params=params,
                params_key=params_key,
                frequency="daily",
                weekdays=[],
                time_hhmm="08:30",
                visibility="group",
            ),
            actor=self.actor,
        )
        now = datetime(2026, 12, 28, 9, 0)
        dues = due_items(self.db, now, self.prefs, self.registry)
        self.assertEqual(len(dues), 2)
        self.assertEqual([due.variant["animal"] for due in dues], ["猴", "鸡"])
        self.assertNotEqual(dues[0].variant_key, dues[1].variant_key)
        self.assertEqual(
            [due.variant_key for due in dues],
            [
                '{"animal":"猴","send_mode":"both"}',
                '{"animal":"鸡","send_mode":"both"}',
            ],
        )
        data_by_code = {
            "hou": _fixture_data("hou", "申猴"),
            "ji": _fixture_data("ji", "酉鸡"),
        }

        async def fake_fetch(app_key, sx, **kwargs):
            return data_by_code[sx]

        provider._now = lambda: now
        state = FakeState()
        contents = []
        with mock.patch.object(sources, "fetch_sx_async", new=mock.AsyncMock(side_effect=fake_fetch)):
            for due in dues:
                ctx = BuildContext(
                    params=dict(due.variant),
                    date=due.scheduled_date,
                    config={"app_key": "own-key", "query_daily_limit": 10},
                    state=state,
                )
                contents.append(await provider.build(ctx))
        # 每个生肖一条独立内容消息，内容键 / 标题均不混淆
        self.assertEqual(
            [content_obj.content_key for content_obj in contents],
            ["zodiac:hou:2026-12-28", "zodiac:ji:2026-12-28"],
        )
        self.assertIn("🐵 猴 · 运势（2026-12-28）", contents[0].text)
        self.assertIn("🐔 鸡 · 运势（2026-12-28）", contents[1].text)
        self.assertNotIn("鸡 · 运势", contents[0].text)
        self.assertNotIn("猴 · 运势", contents[1].text)
        self.assertEqual(contents[0].meta["animal"], "猴")
        self.assertEqual(contents[1].meta["animal"], "鸡")
