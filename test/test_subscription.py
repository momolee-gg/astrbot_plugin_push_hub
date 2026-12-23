import json
import unittest

from astrbot_plugin_push_hub.hub import audit
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.models import ParamSpec, Subscription, SubscriptionItem
from astrbot_plugin_push_hub.hub.permissions import Actor
from astrbot_plugin_push_hub.hub.subscription import (
    SubscriptionAlreadyExists,
    SubscriptionDenied,
    SubscriptionError,
    SubscriptionService,
    default_params,
    describe_item,
    format_params,
    format_schedule,
    normalize_params,
    query_allowed,
)


class FakeSchedule:
    def __init__(self, frequency="daily", time_hhmm="09:00", weekdays=None):
        self.frequency = frequency
        self.time_hhmm = time_hhmm
        self.weekdays = list(weekdays or [])


class FakeProvider:
    def __init__(self, pid="demo", name="测试订阅源", params=None, schedule=None):
        self.id = pid
        self.name = name
        self.params = list(params or [])
        self.default_schedule = schedule or FakeSchedule()


class FakeRegistry:
    def __init__(self, providers=()):
        self._providers = {provider.id: provider for provider in providers}

    def get(self, provider_id):
        return self._providers.get(provider_id)

    def all(self):
        return list(self._providers.values())


def make_standard_provider(schedule=None):
    return FakeProvider(
        pid="demo",
        name="测试订阅源",
        params=[
            ParamSpec(
                name="topics",
                label="主题",
                type="multiselect",
                options=[
                    {"label": "公告通知", "value": "公告"},
                    "活动",
                    {"label": "日报摘要", "value": "日报"},
                ],
                default=["公告", "日报"],
                required=True,
            ),
            ParamSpec(
                name="detail",
                label="包含详情",
                type="bool",
                default=True,
                required=False,
            ),
        ],
        schedule=schedule or FakeSchedule("daily", "09:00"),
    )


class NormalizeParamsTest(unittest.TestCase):
    def test_order_and_params_key_stability(self):
        provider = FakeProvider(
            params=[
                ParamSpec(name="b", label="B", type="bool", default=False),
                ParamSpec(
                    name="a",
                    label="A",
                    type="multiselect",
                    options=["x", "y"],
                    default=["x"],
                ),
            ]
        )
        normalized, key = normalize_params(provider, {"a": ["y", "x"], "b": "yes"})
        self.assertEqual(list(normalized.keys()), ["b", "a"])
        self.assertEqual(normalized, {"b": True, "a": ["y", "x"]})
        self.assertEqual(key, '{"b":true,"a":["y","x"]}')
        normalized2, key2 = normalize_params(
            provider, {"b": True, "a": ["y", "x"], "unknown": 1}
        )
        self.assertEqual(normalized2, normalized)
        self.assertEqual(key2, key)

    def test_chinese_params_key_is_compact_utf8(self):
        provider = make_standard_provider()
        normalized, key = normalize_params(
            provider, {"detail": "y", "topics": ["公告", "日报"]}
        )
        self.assertEqual(list(normalized.keys()), ["topics", "detail"])
        self.assertEqual(key, '{"topics":["公告","日报"],"detail":true}')

    def test_skip_if(self):
        provider = FakeProvider(
            params=[
                ParamSpec(name="detail", label="包含详情", type="bool", default=False),
                ParamSpec(
                    name="extra",
                    label="附加",
                    type="text",
                    default="d",
                    required=False,
                    skip_if=lambda params: not params.get("detail"),
                ),
            ]
        )
        normalized, key = normalize_params(provider, {"detail": False, "extra": "hi"})
        self.assertEqual(normalized, {"detail": False})
        self.assertEqual(key, '{"detail":false}')
        normalized2, _ = normalize_params(provider, {"detail": True, "extra": "hi"})
        self.assertEqual(normalized2, {"detail": True, "extra": "hi"})

    def test_multiselect_normalization(self):
        provider = FakeProvider(
            params=[
                ParamSpec(
                    name="topics",
                    label="主题",
                    type="multiselect",
                    options=["公告", "活动", "日报"],
                    default=["公告", "日报"],
                    required=True,
                )
            ]
        )
        normalized, _ = normalize_params(provider, {"topics": "活动"})
        self.assertEqual(normalized["topics"], ["活动"])
        normalized, _ = normalize_params(
            provider, {"topics": ["日报", "公告", "日报", "不存在"]}
        )
        self.assertEqual(normalized["topics"], ["日报", "公告"])
        normalized, _ = normalize_params(provider, {"topics": {"公告", "活动"}})
        self.assertEqual(set(normalized["topics"]), {"公告", "活动"})
        # 无有效值回退 default
        normalized, _ = normalize_params(provider, {"topics": ["不存在"]})
        self.assertEqual(normalized["topics"], ["公告", "日报"])
        normalized, _ = normalize_params(provider, {"topics": []})
        self.assertEqual(normalized["topics"], ["公告", "日报"])

    def test_multiselect_required_without_default_raises(self):
        provider = FakeProvider(
            params=[
                ParamSpec(
                    name="topics",
                    label="主题",
                    type="multiselect",
                    options=["a", "b"],
                    default=None,
                    required=True,
                ),
                ParamSpec(
                    name="tags",
                    label="标签",
                    type="multiselect",
                    options=["a", "b"],
                    default=None,
                    required=False,
                ),
            ]
        )
        with self.assertRaises(SubscriptionDenied) as ctx:
            normalize_params(provider, {"topics": []})
        self.assertIn("请至少选择一项", str(ctx.exception))
        self.assertIsInstance(ctx.exception, SubscriptionError)
        normalized, _ = normalize_params(provider, {"topics": "a", "tags": []})
        self.assertEqual(normalized, {"topics": ["a"], "tags": []})

    def test_select_normalization(self):
        provider = FakeProvider(
            params=[
                ParamSpec(
                    name="mode",
                    label="模式",
                    type="select",
                    options=["A", "B"],
                    default="B",
                )
            ]
        )
        normalized, _ = normalize_params(provider, {"mode": "A"})
        self.assertEqual(normalized["mode"], "A")
        with self.assertRaises(SubscriptionDenied) as ctx:
            normalize_params(provider, {"mode": "非法"})
        self.assertIn("无效选项", str(ctx.exception))
        normalized, _ = normalize_params(provider, {})
        self.assertEqual(normalized["mode"], "B")

        required = FakeProvider(
            params=[
                ParamSpec(
                    name="mode",
                    label="模式",
                    type="select",
                    options=["A", "B"],
                    default=None,
                    required=True,
                )
            ]
        )
        with self.assertRaises(SubscriptionDenied):
            normalize_params(required, {"mode": "非法"})

    def test_bool_normalization(self):
        provider = FakeProvider(
            params=[ParamSpec(name="flag", label="开关", type="bool", default=False)]
        )
        for raw in ("y", "yes", "true", "1", "是", "YES", True, "on", "ON"):
            normalized, _ = normalize_params(provider, {"flag": raw})
            self.assertTrue(normalized["flag"], raw)
        for raw in ("n", "no", "false", "0", "否", "NO", False, "off", "OFF"):
            normalized, _ = normalize_params(provider, {"flag": raw})
            self.assertFalse(normalized["flag"], raw)
        # 未知非空值不再落到 bool(text)=True，而是明确报错
        with self.assertRaises(SubscriptionDenied) as ctx:
            normalize_params(provider, {"flag": "随便"})
        self.assertIn("无法识别", str(ctx.exception))
        normalized, _ = normalize_params(provider, {})
        self.assertFalse(normalized["flag"])

    def test_text_normalization_and_validate(self):
        provider = FakeProvider(
            params=[
                ParamSpec(name="name", label="名称", type="text", default="默认"),
                ParamSpec(
                    name="code",
                    label="代码",
                    type="text",
                    validate=lambda value: value.upper(),
                    required=False,
                ),
            ]
        )
        normalized, _ = normalize_params(provider, {"name": "  hi  ", "code": "ab"})
        self.assertEqual(normalized, {"name": "hi", "code": "AB"})
        normalized, _ = normalize_params(provider, {"name": "   "})
        self.assertEqual(normalized["name"], "默认")

        failing = FakeProvider(
            params=[
                ParamSpec(
                    name="code",
                    label="代码",
                    type="text",
                    validate=self._reject,
                )
            ]
        )
        with self.assertRaises(SubscriptionDenied) as ctx:
            normalize_params(failing, {"code": "bad"})
        self.assertEqual(str(ctx.exception), "代码：格式不正确")

        required = FakeProvider(
            params=[ParamSpec(name="name", label="名称", type="text", default=None)]
        )
        with self.assertRaises(SubscriptionDenied):
            normalize_params(required, {"name": "  "})

    @staticmethod
    def _reject(value):
        raise ValueError("格式不正确")

    def test_default_params(self):
        provider = FakeProvider(
            params=[
                ParamSpec(
                    name="topics",
                    label="主题",
                    type="multiselect",
                    options=["公告", "日报"],
                    default=["公告"],
                ),
                ParamSpec(
                    name="detail", label="详情", type="bool", default=True, required=False
                ),
                ParamSpec(
                    name="keyword",
                    label="关键字",
                    type="text",
                    default=None,
                    required=False,
                ),
                ParamSpec(
                    name="extra", label="附加", type="text", default=None, required=False
                ),
            ]
        )
        self.assertEqual(
            default_params(provider),
            {"topics": ["公告"], "detail": True, "keyword": "", "extra": ""},
        )
        with_skip = FakeProvider(
            params=[
                ParamSpec(name="detail", label="详情", type="bool", default=False),
                ParamSpec(
                    name="extra",
                    label="附加",
                    type="text",
                    default=None,
                    skip_if=lambda params: not params.get("detail"),
                ),
            ]
        )
        self.assertEqual(default_params(with_skip), {"detail": False})
        broken = FakeProvider(
            params=[
                ParamSpec(
                    name="topics",
                    label="主题",
                    type="multiselect",
                    options=["公告"],
                    default=None,
                    required=True,
                )
            ]
        )
        self.assertEqual(default_params(broken), {})


class _BaseServiceTest(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.db.connect()
        self.db.migrate()
        self.prefs = Prefs({})
        self.provider = make_standard_provider()
        self.registry = FakeRegistry([self.provider])
        self.service = SubscriptionService(self.db, self.registry, self.prefs)

    def tearDown(self):
        self.db.close()

    def _build_service(self, prefs=None, providers=None):
        registry = FakeRegistry(providers or [self.provider])
        return SubscriptionService(self.db, registry, prefs or self.prefs)

    def _item(self, subscription=None, params=None, **overrides):
        if params is None:
            params = {"topics": ["公告"], "detail": True}
        normalized, key = normalize_params(self.provider, params)
        data = {
            "subscription_id": subscription.id if subscription and subscription.id else 0,
            "provider_id": self.provider.id,
            "params": normalized,
            "params_key": key,
            "frequency": "daily",
            "weekdays": [],
            "time_hhmm": "09:00",
            "enabled": True,
            "visibility": "group",
            "owner_sender_id": None,
        }
        data.update(overrides)
        return SubscriptionItem(**data)

    def _audit_rows(self):
        rows = self.db.query("SELECT * FROM audit_log ORDER BY id")
        out = []
        for row in rows:
            data = dict(row)
            data["detail"] = (
                json.loads(data["detail_json"]) if data["detail_json"] else None
            )
            out.append(data)
        return out


class SubscriptionCrudTest(_BaseServiceTest):
    def test_ensure_subscription_idempotent(self):
        first = self.service.ensure_subscription(
            umo="aiocqhttp:GroupMessage:1", created_by="u1"
        )
        self.assertIsNotNone(first.id)
        self.assertEqual(first.identity, "aiocqhttp:GroupMessage:1")
        self.assertEqual(first.umo, "aiocqhttp:GroupMessage:1")
        self.assertEqual(first.scope, "group")
        self.assertEqual(first.status, "active")
        self.assertEqual(first.created_by, "u1")
        self.assertTrue(first.created_at)
        second = self.service.ensure_subscription(
            umo="aiocqhttp:GroupMessage:1", created_by="u2", display_name="一群"
        )
        self.assertEqual(second.id, first.id)
        self.assertEqual(second.created_by, "u1")
        self.assertEqual(second.display_name, "一群")
        third = self.service.ensure_subscription(
            umo="aiocqhttp:GroupMessage:1", display_name="改名"
        )
        self.assertEqual(third.id, first.id)
        self.assertEqual(third.display_name, "一群")
        self.assertEqual(
            len(self.service.list_subscriptions("aiocqhttp:GroupMessage:1")), 1
        )
        private = self.service.ensure_subscription(umo="aiocqhttp:FriendMessage:2")
        self.assertEqual(private.scope, "private")
        self.assertEqual(len(self.service.list_subscriptions()), 2)

    def test_create_item_writes_row_and_audit(self):
        sub = Subscription(
            umo="g:GroupMessage:1", identity="g:GroupMessage:1", scope="group"
        )
        item = self._item(sub, time_hhmm="8:05")
        actor = Actor(
            umo="g:GroupMessage:1",
            sender_id="u1",
            scope="group",
            is_platform_group_admin=True,
        )
        created = self.service.create_item(sub, item, actor=actor)
        self.assertIsNotNone(created.id)
        self.assertIsNotNone(sub.id)
        self.assertEqual(created.subscription_id, sub.id)
        self.assertEqual(created.time_hhmm, "08:05")
        row = self.db.query("SELECT * FROM subscription_items WHERE id = ?", (created.id,))[
            0
        ]
        self.assertEqual(row["subscription_id"], sub.id)
        self.assertEqual(row["provider_id"], "demo")
        self.assertEqual(row["time_hhmm"], "08:05")
        self.assertEqual(row["frequency"], "daily")
        self.assertEqual(row["weekdays_json"], "[]")
        self.assertEqual(row["enabled"], 1)
        self.assertEqual(row["visibility"], "group")
        self.assertIsNone(row["owner_sender_id"])
        self.assertEqual(json.loads(row["params_json"]), created.params)
        self.assertEqual(row["params_key"], created.params_key)

        audits = self._audit_rows()
        self.assertEqual(len(audits), 1)
        entry = audits[0]
        self.assertEqual(entry["action"], audit.ACTION_SUBSCRIBE)
        self.assertEqual(entry["actor_umo"], "g:GroupMessage:1")
        self.assertEqual(entry["actor_id"], "u1")
        self.assertEqual(entry["target"], f"item:{created.id}")
        self.assertEqual(
            entry["detail"],
            {
                "provider_id": "demo",
                "params": {"topics": ["公告"], "detail": True},
                "frequency": "daily",
                "time_hhmm": "08:05",
                "visibility": "group",
            },
        )
        # 订阅主体已落库
        stored = self.service.get_subscription_by_target("g:GroupMessage:1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored.id, sub.id)

    def test_create_item_existing_subscription(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        created = self.service.create_item(sub, self._item(sub))
        self.assertEqual(created.subscription_id, sub.id)
        self.assertEqual(self.service.count_items(sub.id), 1)
        self.assertEqual(self._audit_rows()[0]["actor_umo"], "g:GroupMessage:1")

    def test_duplicate_raises_and_returns_conflict(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        first = self.service.create_item(sub, self._item(sub, time_hhmm="09:00"))
        second = self._item(sub, time_hhmm="10:00")
        with self.assertRaises(SubscriptionAlreadyExists) as ctx:
            self.service.create_item(sub, second)
        self.assertIsInstance(ctx.exception, SubscriptionError)
        self.assertEqual(ctx.exception.item.id, first.id)
        self.assertEqual(ctx.exception.item.time_hhmm, "09:00")
        self.assertEqual(self.service.count_items(sub.id), 1)
        stored = self.service.get_item(first.id)
        self.assertEqual(stored.time_hhmm, "09:00")
        # 失败路径不写审计
        self.assertEqual(len(self._audit_rows()), 1)

    def test_group_and_self_only_conflicts_independent(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        group_item = self.service.create_item(sub, self._item(sub))
        self_item_u1 = self.service.create_item(
            sub, self._item(sub, visibility="self_only", owner_sender_id="u1")
        )
        self_item_u2 = self.service.create_item(
            sub, self._item(sub, visibility="self_only", owner_sender_id="u2")
        )
        self.assertNotEqual(group_item.id, self_item_u1.id)
        self.assertNotEqual(self_item_u1.id, self_item_u2.id)
        with self.assertRaises(SubscriptionAlreadyExists) as ctx:
            self.service.create_item(sub, self._item(sub))
        self.assertEqual(ctx.exception.item.id, group_item.id)
        with self.assertRaises(SubscriptionAlreadyExists) as ctx:
            self.service.create_item(
                sub, self._item(sub, visibility="self_only", owner_sender_id="u1")
            )
        self.assertEqual(ctx.exception.item.id, self_item_u1.id)
        self.assertEqual(self.service.count_items(sub.id), 3)

    def test_blacklist_rejects(self):
        prefs = Prefs({"hub": {"blocked_targets": ["bad:GroupMessage:9"]}})
        service = self._build_service(prefs=prefs)
        sub = Subscription(
            umo="bad:GroupMessage:9", identity="bad:GroupMessage:9", scope="group"
        )
        with self.assertRaises(SubscriptionDenied) as ctx:
            service.create_item(sub, self._item(sub))
        self.assertEqual(str(ctx.exception), "该会话已被加入黑名单，暂不可订阅")
        self.assertEqual(
            self.db.query("SELECT COUNT(*) AS c FROM subscription_items")[0]["c"], 0
        )
        self.assertEqual(
            self.db.query("SELECT COUNT(*) AS c FROM subscriptions")[0]["c"], 0
        )

    def test_item_limit_rejects(self):
        prefs = Prefs({"hub": {"max_items_per_target": 1}})
        service = self._build_service(prefs=prefs)
        sub = service.ensure_subscription(umo="g:GroupMessage:1")
        service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        with self.assertRaises(SubscriptionDenied) as ctx:
            service.create_item(sub, self._item(sub, params={"topics": ["日报"]}))
        self.assertIn("上限", str(ctx.exception))
        self.assertEqual(service.count_items(sub.id), 1)
        self.assertEqual(len(self._audit_rows()), 1)

    def test_self_only_requires_owner(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        for owner in (None, "", "   "):
            with self.assertRaises(SubscriptionDenied) as ctx:
                self.service.create_item(
                    sub,
                    self._item(sub, visibility="self_only", owner_sender_id=owner),
                )
            self.assertEqual(str(ctx.exception), "个人订阅缺少所属成员")
        self.assertEqual(self.service.count_items(sub.id), 0)
        # group 项强制忽略 owner
        created = self.service.create_item(
            sub, self._item(sub, visibility="group", owner_sender_id="u1")
        )
        self.assertIsNone(created.owner_sender_id)
        self.assertIsNone(self.service.get_item(created.id).owner_sender_id)

    def test_schedule_validation_and_normalization(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")

        with self.assertRaises(SubscriptionDenied):
            self.service.create_item(sub, self._item(sub, frequency="hourly"))
        with self.assertRaises(SubscriptionDenied):
            self.service.create_item(sub, self._item(sub, time_hhmm="25:00"))
        with self.assertRaises(SubscriptionDenied):
            self.service.create_item(sub, self._item(sub, time_hhmm="8:5"))
        with self.assertRaises(SubscriptionDenied):
            self.service.create_item(sub, self._item(sub, frequency="weekly", weekdays=[]))
        with self.assertRaises(SubscriptionDenied):
            self.service.create_item(
                sub, self._item(sub, frequency="weekly", weekdays=[0, 8])
            )
        self.assertEqual(self.service.count_items(sub.id), 0)

        weekly = self.service.create_item(
            sub,
            self._item(sub, frequency="weekly", weekdays=[3, 1, 3], time_hhmm="7:30"),
        )
        self.assertEqual(weekly.weekdays, [1, 3])
        self.assertEqual(weekly.time_hhmm, "07:30")
        row = self.db.query("SELECT * FROM subscription_items WHERE id = ?", (weekly.id,))[
            0
        ]
        self.assertEqual(json.loads(row["weekdays_json"]), [1, 3])
        self.assertEqual(row["time_hhmm"], "07:30")

        daily = self.service.create_item(
            sub,
            self._item(
                sub,
                params={"topics": ["活动"]},
                frequency="daily",
                weekdays=[1, 2],
                time_hhmm="9:00",
            ),
        )
        self.assertEqual(daily.weekdays, [])
        self.assertEqual(daily.time_hhmm, "09:00")

    def test_get_and_list_helpers(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        first = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        second = self.service.create_item(
            sub,
            self._item(
                sub,
                params={"topics": ["日报"]},
                visibility="self_only",
                owner_sender_id="u1",
            ),
        )
        self.assertEqual(self.service.get_subscription(sub.id).identity, sub.identity)
        self.assertIsNone(self.service.get_subscription(9999))
        self.assertEqual(
            self.service.get_subscription_by_target("g:GroupMessage:1").id, sub.id
        )
        self.assertIsNone(self.service.get_subscription_by_target("nope"))
        self.assertEqual([s.id for s in self.service.list_subscriptions()], [sub.id])
        self.assertEqual(self.service.list_subscriptions("g:GroupMessage:1")[0].id, sub.id)
        self.assertEqual(self.service.list_subscriptions("other"), [])
        self.assertEqual(self.service.get_item(first.id).id, first.id)
        self.assertIsNone(self.service.get_item(9999))
        self.assertEqual(self.service.count_items(sub.id), 2)
        self.assertEqual(self.service.count_items(9999), 0)
        self.assertEqual(
            [item.id for item in self.service.list_items(sub.id)],
            [first.id, second.id],
        )
        group_only = self.service.list_items(sub.id, include_self_only=False)
        self.assertEqual([item.id for item in group_only], [first.id])
        conflict = self.service.find_conflict(
            subscription_id=sub.id,
            provider_id="demo",
            params_key=first.params_key,
            visibility="group",
        )
        self.assertEqual(conflict.id, first.id)
        excluded = self.service.find_conflict(
            subscription_id=sub.id,
            provider_id="demo",
            params_key=first.params_key,
            visibility="group",
            exclude_item_id=first.id,
        )
        self.assertIsNone(excluded)
        self.assertIsNone(
            self.service.find_conflict(
                subscription_id=sub.id,
                provider_id="demo",
                params_key=first.params_key,
                visibility="self_only",
                owner_sender_id="u2",
            )
        )

    def test_update_item_preserves_identity_and_audits_before_after(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        created = self.service.create_item(sub, self._item(sub))
        original_created_at = created.created_at
        loaded = self.service.get_item(created.id)
        new_params, new_key = normalize_params(
            self.provider, {"topics": ["日报"], "detail": False}
        )
        loaded.params = new_params
        loaded.params_key = new_key
        loaded.frequency = "weekly"
        loaded.weekdays = [5, 1, 5]
        loaded.time_hhmm = "7:30"
        loaded.enabled = False
        actor = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        updated = self.service.update_item(loaded, actor=actor)
        self.assertEqual(updated.id, created.id)
        self.assertEqual(updated.subscription_id, sub.id)
        self.assertEqual(updated.created_at, original_created_at)
        self.assertEqual(updated.weekdays, [1, 5])
        self.assertEqual(updated.time_hhmm, "07:30")

        row = self.db.query("SELECT * FROM subscription_items WHERE id = ?", (created.id,))[
            0
        ]
        self.assertEqual(row["provider_id"], "demo")
        self.assertEqual(row["params_key"], new_key)
        self.assertEqual(json.loads(row["params_json"]), new_params)
        self.assertEqual(row["frequency"], "weekly")
        self.assertEqual(json.loads(row["weekdays_json"]), [1, 5])
        self.assertEqual(row["time_hhmm"], "07:30")
        self.assertEqual(row["enabled"], 0)
        self.assertEqual(row["created_at"], original_created_at)
        self.assertEqual(row["updated_at"], updated.updated_at)

        audits = self._audit_rows()
        self.assertEqual(len(audits), 2)
        entry = audits[-1]
        self.assertEqual(entry["action"], audit.ACTION_UPDATE)
        self.assertEqual(entry["actor_umo"], "g:GroupMessage:1")
        self.assertEqual(entry["actor_id"], "u2")
        self.assertEqual(entry["target"], f"item:{created.id}")
        before = entry["detail"]["before"]
        after = entry["detail"]["after"]
        self.assertEqual(before["frequency"], "daily")
        self.assertEqual(before["weekdays"], [])
        self.assertEqual(before["time_hhmm"], "09:00")
        self.assertTrue(before["enabled"])
        self.assertEqual(before["params"], {"topics": ["公告"], "detail": True})
        self.assertEqual(after["frequency"], "weekly")
        self.assertEqual(after["weekdays"], [1, 5])
        self.assertEqual(after["time_hhmm"], "07:30")
        self.assertFalse(after["enabled"])
        self.assertEqual(after["params"], new_params)

    def test_update_item_errors_and_conflict(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        first = self.service.create_item(
            sub, self._item(sub, params={"topics": ["公告"]}, time_hhmm="09:00")
        )
        second = self.service.create_item(
            sub, self._item(sub, params={"topics": ["日报"]}, time_hhmm="09:00")
        )
        # 不存在 / 已退订
        with self.assertRaises(SubscriptionDenied) as ctx:
            self.service.update_item(self._item(sub, id=9999, time_hhmm="09:00"))
        self.assertEqual(str(ctx.exception), "订阅项不存在或已退订")
        with self.assertRaises(SubscriptionDenied):
            self.service.update_item(self._item(sub, id=None))

        # 与另一项冲突
        loaded = self.service.get_item(second.id)
        loaded.params = first.params
        loaded.params_key = first.params_key
        with self.assertRaises(SubscriptionAlreadyExists) as ctx:
            self.service.update_item(loaded)
        self.assertEqual(ctx.exception.item.id, first.id)
        still = self.service.get_item(second.id)
        self.assertEqual(
            still.params_key, self._item(sub, params={"topics": ["日报"]}).params_key
        )

        # 与自身相同不算冲突
        self_loaded = self.service.get_item(first.id)
        self_loaded.time_hhmm = "10:00"
        updated = self.service.update_item(self_loaded)
        self.assertEqual(updated.time_hhmm, "10:00")
        self.assertEqual(self.service.get_item(first.id).time_hhmm, "10:00")

        # schedule 非法
        bad = self.service.get_item(second.id)
        bad.frequency = "yearly"
        with self.assertRaises(SubscriptionDenied):
            self.service.update_item(bad)
        bad = self.service.get_item(second.id)
        bad.time_hhmm = "99:99"
        with self.assertRaises(SubscriptionDenied):
            self.service.update_item(bad)

    def test_delete_items_keeps_subscription_and_delivery_log(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        first = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        second = self.service.create_item(sub, self._item(sub, params={"topics": ["日报"]}))
        self.db.execute(
            "INSERT INTO delivery_log ("
            "item_id, provider_id, target_identity, content_key, scheduled_date, status"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (
                first.id,
                "demo",
                "g:GroupMessage:1",
                "demo:公告:2026-12-17",
                "2026-12-17",
                "sent",
            ),
        )
        actor = Actor(umo="g:GroupMessage:1", sender_id="u1", scope="group")
        deleted = self.service.delete_items(
            [first.id, second.id, first.id, 9999, "bad"], actor=actor
        )
        self.assertEqual(deleted, 2)
        # 软删除：行保留、标记 cancelled_at、enabled=0
        first_row = self.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (first.id,)
        )[0]
        second_row = self.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (second.id,)
        )[0]
        self.assertIsNotNone(first_row["cancelled_at"])
        self.assertEqual(first_row["enabled"], 0)
        self.assertIsNotNone(second_row["cancelled_at"])
        self.assertEqual(second_row["enabled"], 0)
        # 已退订项不计入有效项/数量；get_item 仍返回并带取消标记
        self.assertEqual(self.service.count_items(sub.id), 0)
        self.assertEqual(self.service.list_items(sub.id), [])
        all_items = self.service.list_items(sub.id, include_cancelled=True)
        self.assertEqual([it.id for it in all_items], [first.id, second.id])
        self.assertTrue(all(it.cancelled for it in all_items))
        loaded = self.service.get_item(first.id)
        self.assertTrue(loaded.cancelled)
        self.assertEqual(loaded.cancelled_at, first_row["cancelled_at"])
        # 已退订再退订返回 0
        self.assertEqual(self.service.delete_items([first.id], actor=actor), 0)
        self.assertIsNotNone(self.service.get_subscription(sub.id))
        logs = self.db.query("SELECT * FROM delivery_log")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["item_id"], first.id)

        audits = [a for a in self._audit_rows() if a["action"] == audit.ACTION_DELETE]
        self.assertEqual(len(audits), 2)
        self.assertEqual(audits[0]["target"], f"item:{first.id}")
        self.assertEqual(audits[0]["actor_umo"], "g:GroupMessage:1")
        self.assertEqual(audits[0]["actor_id"], "u1")
        self.assertEqual(
            audits[0]["detail"],
            {
                "provider_id": "demo",
                "params": {"topics": ["公告"], "detail": True},
                "frequency": "daily",
                "time_hhmm": "09:00",
                "subscription_id": sub.id,
                "cancelled_at": first_row["cancelled_at"],
            },
        )
        self.assertEqual(audits[1]["target"], f"item:{second.id}")

        # 已退订项不可修改
        loaded.time_hhmm = "10:00"
        with self.assertRaises(SubscriptionDenied) as ctx:
            self.service.update_item(loaded, actor=actor)
        self.assertEqual(str(ctx.exception), "订阅项不存在或已退订")

        # 退订后可用相同参数重新订阅（新行，旧行保持退订）
        again = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        self.assertNotEqual(again.id, first.id)
        self.assertIsNone(again.cancelled_at)
        self.assertFalse(again.cancelled)
        self.assertEqual(self.service.count_items(sub.id), 1)
        self.assertEqual(
            self.service.find_conflict(
                subscription_id=sub.id,
                provider_id="demo",
                params_key=first.params_key,
                visibility="group",
            ).id,
            again.id,
        )
        rows = self.db.query(
            "SELECT * FROM subscription_items WHERE subscription_id = ? ORDER BY id",
            (sub.id,),
        )
        self.assertEqual([row["id"] for row in rows], [first.id, second.id, again.id])
        self.assertEqual(
            [row["cancelled_at"] is None for row in rows], [False, False, True]
        )

    def test_purge_cancelled_items_physically_deletes_rows(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        first = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        second = self.service.create_item(sub, self._item(sub, params={"topics": ["日报"]}))
        active = self.service.create_item(sub, self._item(sub, params={"topics": ["活动"]}))
        self.db.execute(
            "INSERT INTO delivery_log ("
            "item_id, provider_id, target_identity, content_key, scheduled_date, status"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (
                first.id,
                "demo",
                "g:GroupMessage:1",
                "demo:公告:2026-12-17",
                "2026-12-17",
                "sent",
            ),
        )
        actor = Actor(umo="g:GroupMessage:1", sender_id="u1", scope="group")
        self.service.delete_items([first.id, second.id], actor=actor)
        cancelled_row = self.db.query(
            "SELECT * FROM subscription_items WHERE id = ?", (first.id,)
        )[0]

        # 重复 / 未退订 / 不存在按序去重进入 missing；非法值跳过
        deleted, missing = self.service.purge_cancelled_items(
            [first.id, active.id, first.id, 9999, "bad", True],
            actor=actor,
        )
        self.assertEqual(deleted, 1)
        self.assertEqual(missing, [active.id, 9999])
        self.assertIsNone(self.service.get_item(first.id))
        self.assertEqual(
            self.db.query("SELECT * FROM subscription_items WHERE id = ?", (first.id,)),
            [],
        )
        self.assertIsNotNone(self.service.get_item(active.id))
        self.assertIsNotNone(self.service.get_item(second.id))
        # 订阅主体与投递日志保留
        self.assertIsNotNone(self.service.get_subscription(sub.id))
        logs = self.db.query("SELECT * FROM delivery_log")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["item_id"], first.id)
        self.assertEqual(self.service.count_items(sub.id), 1)

        audits = [a for a in self._audit_rows() if a["action"] == audit.ACTION_PURGE]
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["target"], f"item:{first.id}")
        self.assertEqual(audits[0]["actor_umo"], "g:GroupMessage:1")
        self.assertEqual(audits[0]["actor_id"], "u1")
        self.assertEqual(
            audits[0]["detail"],
            {
                "provider_id": "demo",
                "params": {"topics": ["公告"], "detail": True},
                "params_key": cancelled_row["params_key"],
                "frequency": "daily",
                "weekdays": [],
                "time_hhmm": "09:00",
                "visibility": "group",
                "owner_sender_id": None,
                "cancelled_at": cancelled_row["cancelled_at"],
                "subscription_id": sub.id,
            },
        )

        # 无有效 id / 全为有效项 / 空列表不抛错
        self.assertEqual(
            self.service.purge_cancelled_items([active.id, 9999]),
            (0, [active.id, 9999]),
        )
        self.assertEqual(self.service.purge_cancelled_items([]), (0, []))

        # 无 actor 时审计 actor_umo 回退订阅主体 umo
        self.assertEqual(self.service.purge_cancelled_items([second.id]), (1, []))
        audits = [a for a in self._audit_rows() if a["action"] == audit.ACTION_PURGE]
        self.assertEqual(len(audits), 2)
        self.assertEqual(audits[1]["target"], f"item:{second.id}")
        self.assertEqual(audits[1]["actor_umo"], "g:GroupMessage:1")
        self.assertIsNone(audits[1]["actor_id"])

        # 物理删除后可按相同参数重新订阅（新行未退订）
        again = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        self.assertFalse(again.cancelled)
        self.assertIsNone(again.cancelled_at)

    def test_query_allowed_excludes_cancelled_items(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        item = self.service.create_item(sub, self._item(sub))
        actor = Actor(umo="g:GroupMessage:1", sender_id="u1", scope="group")
        conn = self.db.connection
        self.assertTrue(query_allowed(conn, actor, self.prefs, "demo").allowed)
        self.service.delete_items([item.id], actor=actor)
        self.assertFalse(query_allowed(conn, actor, self.prefs, "demo").allowed)

    def test_merge_item(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        keep = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        drop = self.service.create_item(sub, self._item(sub, params={"topics": ["日报"]}))
        other_sub = self.service.ensure_subscription(umo="g:GroupMessage:2")
        foreign = self.service.create_item(
            other_sub, self._item(other_sub, params={"topics": ["活动"]})
        )
        actor = Actor(umo="g:GroupMessage:1", sender_id="u1", scope="group")
        merged = self.service.merge_item(keep.id, drop.id, actor=actor)
        self.assertEqual(merged.id, keep.id)
        self.assertEqual(merged.params, {"topics": ["公告"], "detail": True})
        drop_loaded = self.service.get_item(drop.id)
        self.assertIsNotNone(drop_loaded)
        self.assertTrue(drop_loaded.cancelled)
        self.assertIsNotNone(drop_loaded.cancelled_at)
        self.assertFalse(drop_loaded.enabled)
        keep_loaded = self.service.get_item(keep.id)
        self.assertIsNotNone(keep_loaded)
        self.assertFalse(keep_loaded.cancelled)
        self.assertEqual([it.id for it in self.service.list_items(sub.id)], [keep.id])

        audits = [a for a in self._audit_rows() if a["action"] == audit.ACTION_MERGE]
        self.assertEqual(len(audits), 1)
        entry = audits[0]
        self.assertEqual(entry["target"], f"item:{keep.id}")
        self.assertEqual(entry["actor_umo"], "g:GroupMessage:1")
        self.assertEqual(entry["detail"]["keep"], keep.id)
        self.assertEqual(entry["detail"]["drop"], drop.id)
        self.assertEqual(entry["detail"]["dropped"]["provider_id"], "demo")
        self.assertEqual(
            entry["detail"]["dropped"]["params"],
            {"topics": ["日报"], "detail": True},
        )

        # 已退订的 drop 视为不存在
        with self.assertRaises(SubscriptionDenied):
            self.service.merge_item(keep.id, drop.id)
        with self.assertRaises(SubscriptionDenied):
            self.service.merge_item(keep.id, keep.id)
        with self.assertRaises(SubscriptionDenied):
            self.service.merge_item(keep.id, foreign.id)
        with self.assertRaises(SubscriptionDenied):
            self.service.merge_item(keep.id, 9999)
        with self.assertRaises(SubscriptionDenied):
            self.service.merge_item(9999, keep.id)

    def test_blacklist_rejects_update_delete_merge(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        first = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        second = self.service.create_item(sub, self._item(sub, params={"topics": ["日报"]}))
        blocked = Prefs({"hub": {"blocked_targets": ["g:GroupMessage:1"]}})
        service = self._build_service(prefs=blocked)
        loaded = service.get_item(first.id)
        loaded.time_hhmm = "10:00"
        with self.assertRaises(SubscriptionDenied) as ctx:
            service.update_item(loaded)
        self.assertEqual(str(ctx.exception), "该会话已被加入黑名单，暂不可操作")
        with self.assertRaises(SubscriptionDenied) as ctx:
            service.delete_items([first.id])
        self.assertEqual(str(ctx.exception), "该会话已被加入黑名单，暂不可操作")
        with self.assertRaises(SubscriptionDenied) as ctx:
            service.merge_item(first.id, second.id)
        self.assertEqual(str(ctx.exception), "该会话已被加入黑名单，暂不可操作")
        # 均未落地
        self.assertEqual(service.get_item(first.id).time_hhmm, "09:00")
        self.assertFalse(service.get_item(first.id).cancelled)
        self.assertFalse(service.get_item(second.id).cancelled)

    def test_merge_item_update_is_atomic(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        keep = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        drop = self.service.create_item(sub, self._item(sub, params={"topics": ["日报"]}))
        bad_item = self.service.get_item(keep.id)
        bad_item.time_hhmm = "07:30"
        bad_item.visibility = "bogus"
        with self.assertRaises(SubscriptionDenied):
            self.service.merge_item_update(keep.id, drop.id, bad_item)
        # 更新失败整体回滚：drop 未退订，keep 未更新
        self.assertFalse(self.service.get_item(drop.id).cancelled)
        self.assertEqual(self.service.get_item(keep.id).time_hhmm, "09:00")
        ok_item = self.service.get_item(keep.id)
        ok_item.time_hhmm = "07:30"
        saved = self.service.merge_item_update(keep.id, drop.id, ok_item)
        self.assertEqual(saved.time_hhmm, "07:30")
        self.assertTrue(self.service.get_item(drop.id).cancelled)

    def test_set_subscription_status_audit_counts_active_items(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        first = self.service.create_item(sub, self._item(sub, params={"topics": ["公告"]}))
        self.service.create_item(sub, self._item(sub, params={"topics": ["日报"]}))
        self.service.delete_items([first.id])
        updated = self.service.set_subscription_status(sub.id, "paused")
        self.assertEqual(updated.status, "paused")
        audits = [a for a in self._audit_rows() if a["action"] == audit.ACTION_PAUSE]
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["detail"]["item_count"], 1)

    def test_list_items_for_actor(self):
        sub = self.service.ensure_subscription(umo="g:GroupMessage:1")
        group_item = self.service.create_item(
            sub, self._item(sub, params={"topics": ["公告"]})
        )
        u1_item = self.service.create_item(
            sub,
            self._item(
                sub,
                params={"topics": ["日报"]},
                visibility="self_only",
                owner_sender_id="u1",
            ),
        )
        u2_item = self.service.create_item(
            sub,
            self._item(
                sub,
                params={"topics": ["活动"]},
                visibility="self_only",
                owner_sender_id="u2",
            ),
        )
        admin = Actor(
            umo="g:GroupMessage:1",
            sender_id="u1",
            scope="group",
            is_platform_group_admin=True,
        )
        self.assertEqual(
            [it.id for it in self.service.list_items_for_actor(sub, admin)],
            [group_item.id, u1_item.id, u2_item.id],
        )
        member_u1 = Actor(umo="g:GroupMessage:1", sender_id="u1", scope="group")
        self.assertEqual(
            [it.id for it in self.service.list_items_for_actor(sub, member_u1)],
            [group_item.id, u1_item.id],
        )
        member_u2 = Actor(umo="g:GroupMessage:1", sender_id="u2", scope="group")
        self.assertEqual(
            [it.id for it in self.service.list_items_for_actor(sub, member_u2)],
            [group_item.id, u2_item.id],
        )
        member_u3 = Actor(umo="g:GroupMessage:1", sender_id="u3", scope="group")
        self.assertEqual(
            [it.id for it in self.service.list_items_for_actor(sub, member_u3)],
            [group_item.id],
        )
        unavailable = Actor(
            umo="g:GroupMessage:1",
            sender_id="u3",
            scope="group",
            is_platform_group_admin=True,
            group_probe_unavailable=True,
        )
        self.assertEqual(
            [it.id for it in self.service.list_items_for_actor(sub, unavailable)],
            [group_item.id],
        )

        private_sub = self.service.ensure_subscription(umo="p:FriendMessage:1")
        private_group = self.service.create_item(
            private_sub, self._item(private_sub, params={"topics": ["公告"]})
        )
        private_self = self.service.create_item(
            private_sub,
            self._item(
                private_sub,
                params={"topics": ["日报"]},
                visibility="self_only",
                owner_sender_id="p1",
            ),
        )
        private_actor = Actor(umo="p:FriendMessage:1", sender_id="p1", scope="private")
        self.assertEqual(
            [it.id for it in self.service.list_items_for_actor(private_sub, private_actor)],
            [private_group.id, private_self.id],
        )


class ParseDirectTest(_BaseServiceTest):
    def test_parse_direct_normal(self):
        draft, message = self.service.parse_direct("demo 公告,日报 y 08:30")
        self.assertEqual(message, "")
        self.assertEqual(draft.flow_type, "subscribe")
        self.assertEqual(draft.provider_id, "demo")
        self.assertEqual(draft.params, {"topics": ["公告", "日报"], "detail": True})
        self.assertEqual(draft.frequency, "daily")
        self.assertEqual(draft.weekdays, [])
        self.assertEqual(draft.time_hhmm, "08:30")

    def test_parse_direct_by_name_and_chinese_separator(self):
        draft, message = self.service.parse_direct("测试订阅源 公告、日报 n")
        self.assertEqual(message, "")
        self.assertEqual(draft.provider_id, "demo")
        self.assertEqual(draft.params, {"topics": ["公告", "日报"], "detail": False})
        self.assertEqual(draft.time_hhmm, "09:00")

    def test_parse_direct_name_prefix_index_and_label(self):
        draft, message = self.service.parse_direct("测试 1/3 yes")
        self.assertEqual(message, "")
        self.assertEqual(draft.params, {"topics": ["公告", "日报"], "detail": True})
        draft, message = self.service.parse_direct("demo 日报摘要 no")
        self.assertEqual(message, "")
        self.assertEqual(draft.params, {"topics": ["日报"], "detail": False})
        # 名称大小写不敏感（id）
        draft, message = self.service.parse_direct("DEMO 2 0")
        self.assertEqual(message, "")
        self.assertEqual(draft.params, {"topics": ["活动"], "detail": False})

    def test_parse_direct_time_only_at_end(self):
        draft, message = self.service.parse_direct("demo 日报 8:05")
        self.assertEqual(message, "")
        self.assertEqual(draft.params, {"topics": ["日报"], "detail": True})
        self.assertEqual(draft.time_hhmm, "08:05")
        draft, message = self.service.parse_direct("demo")
        self.assertEqual(message, "")
        self.assertEqual(draft.params, {"topics": ["公告", "日报"], "detail": True})
        self.assertEqual(draft.time_hhmm, "09:00")

    def test_parse_direct_default_schedule(self):
        provider = make_standard_provider(
            FakeSchedule(frequency="weekly", time_hhmm="20:00", weekdays=[1, 3])
        )
        service = self._build_service(providers=[provider])
        draft, message = service.parse_direct("测试订阅源 公告 n")
        self.assertEqual(message, "")
        self.assertEqual(draft.frequency, "weekly")
        self.assertEqual(draft.weekdays, [1, 3])
        self.assertEqual(draft.time_hhmm, "20:00")
        draft, message = service.parse_direct("测试订阅源 公告 n 7:45")
        self.assertEqual(message, "")
        self.assertEqual(draft.time_hhmm, "07:45")

    def test_parse_direct_provider_not_found(self):
        for text in ("未知源 1 2", "", "   "):
            draft, message = self.service.parse_direct(text)
            self.assertIsNone(draft)
            self.assertEqual(message, "未找到内容源，请改用交互式订阅：/订阅")

    def test_parse_direct_param_failure(self):
        provider = FakeProvider(
            pid="sel",
            name="选择源",
            params=[
                ParamSpec(
                    name="mode",
                    label="模式",
                    type="select",
                    options=["A", "B"],
                    default=None,
                    required=True,
                )
            ],
        )
        service = self._build_service(providers=[provider, self.provider])
        draft, message = service.parse_direct("sel 非法")
        self.assertIsNone(draft)
        self.assertTrue(message.startswith("参数解析失败："))
        self.assertTrue(message.endswith("/订阅"))
        draft, message = service.parse_direct("demo 不存在")
        self.assertIsNone(draft)
        self.assertIn("参数解析失败：", message)
        self.assertIn("请改用交互式订阅：/订阅", message)
        draft, message = service.parse_direct("demo 公告 也许")
        self.assertIsNone(draft)
        self.assertIn("参数解析失败：", message)


class FormatHelperTest(unittest.TestCase):
    def setUp(self):
        self.provider = make_standard_provider()

    def test_format_schedule(self):
        self.assertEqual(format_schedule("daily", [], "8:05"), "每天 08:05")
        self.assertEqual(format_schedule("daily", [1, 2], "08:30"), "每天 08:30")
        self.assertEqual(format_schedule("weekly", [3, 1, 3], "08:30"), "每周一、三 08:30")
        self.assertEqual(
            format_schedule("weekly", [1, 2, 3, 4, 5, 6, 7], "08:30"), "每天 08:30"
        )
        self.assertEqual(format_schedule("weekly", [], "08:30"), "每天 08:30")
        self.assertEqual(format_schedule("event", [], "08:30"), "仅事件触发")
        self.assertEqual(format_schedule("off", [], "08:30"), "暂停")

    def test_format_params(self):
        self.assertEqual(
            format_params(self.provider, {"topics": ["公告", "日报"], "detail": True}),
            "主题：公告通知、日报摘要 ｜ 包含详情：是",
        )
        self.assertEqual(
            format_params(self.provider, {"topics": ["活动"], "detail": False}),
            "主题：活动 ｜ 包含详情：否",
        )
        self.assertEqual(format_params(self.provider, {}), "")
        self.assertEqual(format_params(None, {"a": 1}), '{"a":1}')
        self.assertEqual(format_params(None, {}), "")

    def test_describe_item(self):
        item = SubscriptionItem(
            provider_id="demo",
            params={"topics": ["公告", "日报"], "detail": True},
            frequency="daily",
            weekdays=[],
            time_hhmm="09:00",
        )
        self.assertEqual(
            describe_item(self.provider, item, 1),
            "1. 测试订阅源｜主题：公告通知、日报摘要 ｜ 包含详情：是｜每天 09:00",
        )
        self.assertEqual(
            describe_item(self.provider, item),
            "测试订阅源｜主题：公告通知、日报摘要 ｜ 包含详情：是｜每天 09:00",
        )
        paused = SubscriptionItem(
            provider_id="demo",
            params={"topics": ["公告"], "detail": False},
            frequency="off",
            time_hhmm="09:00",
        )
        text = describe_item(self.provider, paused, 2)
        self.assertTrue(text.startswith("2. 测试订阅源｜"))
        self.assertTrue(text.endswith("｜已暂停"))
        self.assertNotIn("每天", text)
        disabled = SubscriptionItem(
            provider_id="demo",
            params={"topics": ["公告"], "detail": False},
            frequency="daily",
            time_hhmm="09:00",
            enabled=False,
        )
        self.assertTrue(describe_item(self.provider, disabled).endswith("｜已暂停"))
        event = SubscriptionItem(
            provider_id="demo",
            params={"topics": ["公告"], "detail": False},
            frequency="event",
        )
        self.assertIn("仅事件触发", describe_item(self.provider, event))
        unknown = SubscriptionItem(
            provider_id="ghost", params={"x": 1}, frequency="daily", time_hhmm="09:00"
        )
        self.assertEqual(
            describe_item(None, unknown, 1),
            '1. ghost｜{"x":1}｜每天 09:00',
        )


if __name__ == "__main__":
    unittest.main()
