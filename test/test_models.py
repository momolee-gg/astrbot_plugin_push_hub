import json
import unittest

from astrbot_plugin_push_hub.hub.models import (
    Capabilities,
    ConfigField,
    Draft,
    ParamSpec,
    Step,
    StepError,
    Subscription,
    SubscriptionItem,
)


class ModelsTest(unittest.TestCase):
    def test_subscription_from_row(self):
        row = {
            "id": 7,
            "target_kind": "umo",
            "identity": "aiocqhttp:GroupMessage:1",
            "umo": "aiocqhttp:GroupMessage:1",
            "scope": "group",
            "display_name": "群 1",
            "status": "active",
            "created_by": "u1",
            "created_at": "2026-12-17T09:00:00",
            "updated_at": "2026-12-17T09:00:00",
        }
        sub = Subscription.from_row(row)
        self.assertEqual(sub.id, 7)
        self.assertEqual(sub.scope, "group")
        self.assertEqual(sub.status, "active")
        self.assertEqual(sub.db_fields()["identity"], "aiocqhttp:GroupMessage:1")

    def test_subscription_item_roundtrip(self):
        row = {
            "id": 3,
            "subscription_id": 7,
            "provider_id": "demo",
            "params_json": json.dumps({"topics": ["公告"]}, ensure_ascii=False),
            "params_key": "公告",
            "frequency": "weekly",
            "weekdays_json": "[0, 2]",
            "time_hhmm": "08:30",
            "enabled": 0,
            "visibility": "self_only",
            "owner_sender_id": "u9",
            "cancelled_at": None,
            "created_at": "t1",
            "updated_at": "t2",
        }
        item = SubscriptionItem.from_row(row)
        self.assertEqual(item.params, {"topics": ["公告"]})
        self.assertEqual(item.weekdays, [0, 2])
        self.assertFalse(item.enabled)
        self.assertEqual(item.visibility, "self_only")
        self.assertEqual(item.owner_sender_id, "u9")
        fields = item.db_fields()
        self.assertEqual(json.loads(fields["params_json"]), {"topics": ["公告"]})
        self.assertEqual(fields["enabled"], 0)
        self.assertEqual(item.db_fields()["time_hhmm"], "08:30")
        self.assertEqual(fields["visibility"], "self_only")
        self.assertEqual(fields["owner_sender_id"], "u9")
        self.assertIsNone(item.cancelled_at)
        self.assertFalse(item.cancelled)
        self.assertIn("cancelled_at", fields)
        self.assertIsNone(fields["cancelled_at"])

    def test_subscription_item_visibility_defaults(self):
        item = SubscriptionItem.from_row({"subscription_id": 1, "provider_id": "demo"})
        self.assertEqual(item.visibility, "group")
        self.assertIsNone(item.owner_sender_id)
        fields = item.db_fields()
        self.assertEqual(fields["visibility"], "group")
        self.assertIsNone(fields["owner_sender_id"])

    def test_subscription_item_cancelled_flag(self):
        item = SubscriptionItem.from_row(
            {"subscription_id": 1, "provider_id": "demo", "cancelled_at": "t3"}
        )
        self.assertEqual(item.cancelled_at, "t3")
        self.assertTrue(item.cancelled)
        self.assertEqual(item.db_fields()["cancelled_at"], "t3")
        default = SubscriptionItem()
        self.assertIsNone(default.cancelled_at)
        self.assertFalse(default.cancelled)

    def test_subscription_item_from_row_tolerates_bad_json(self):
        item = SubscriptionItem.from_row(
            {
                "subscription_id": 1,
                "provider_id": "demo",
                "params_json": "{broken",
                "weekdays_json": "not-json",
            }
        )
        self.assertEqual(item.params, {})
        self.assertEqual(item.weekdays, [])
        wrong_type = SubscriptionItem.from_row(
            {
                "subscription_id": 1,
                "provider_id": "demo",
                "params_json": "[]",
                "weekdays_json": '{"a": 1}',
            }
        )
        self.assertEqual(wrong_type.params, {})
        self.assertEqual(wrong_type.weekdays, [])

    def test_capabilities_defaults(self):
        caps = Capabilities()
        self.assertTrue(caps.text)
        self.assertFalse(caps.image)
        self.assertFalse(caps.gen_prompt)
        self.assertTrue(caps.instant_query)
        self.assertFalse(caps.event_trigger)

    def test_param_spec_defaults(self):
        spec = ParamSpec(name="p", label="参数")
        self.assertEqual(spec.type, "text")
        self.assertEqual(spec.options, [])
        self.assertTrue(spec.required)

    def test_config_field_defaults(self):
        field_meta = ConfigField(name="token", label="凭据", secret=True, section="数据源")
        self.assertEqual(field_meta.type, "string")
        self.assertEqual(field_meta.default, None)
        self.assertEqual(field_meta.options, [])
        self.assertTrue(field_meta.secret)
        self.assertFalse(field_meta.required)
        self.assertEqual(field_meta.section, "数据源")

    def test_step_defaults_and_step_error(self):
        step = Step(key="k", prompt="问题")
        self.assertEqual(step.kind, "text")
        self.assertEqual(step.options, [])
        self.assertIsNone(step.default)
        self.assertEqual(step.meta, {})
        self.assertTrue(issubclass(StepError, ValueError))

    def test_draft_roundtrip_and_unknown_keys(self):
        draft = Draft(flow_type="modify", item_id=5, params={"topics": ["公告"]})
        data = draft.to_dict()
        data["unknown"] = "ignored"
        restored = Draft.from_dict(data)
        self.assertEqual(restored.flow_type, "modify")
        self.assertEqual(restored.item_id, 5)
        self.assertEqual(restored.params, {"topics": ["公告"]})
        self.assertEqual(Draft.from_dict(None).flow_type, "subscribe")
