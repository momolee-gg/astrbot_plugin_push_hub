import unittest

from astrbot_plugin_push_hub.hub import settings
from astrbot_plugin_push_hub.hub.config import HUB_FIELDS, Prefs
from astrbot_plugin_push_hub.hub.provider import build_default_registry


class Cfg(dict):
    saved = 0

    def save_config(self):
        self.saved += 1


class HubSettingsTest(unittest.TestCase):
    def test_hub_payload_and_defaults(self):
        prefs = Prefs({})
        payload = settings.hub_payload(prefs)
        self.assertTrue(payload["ok"])
        names = [f["name"] for f in payload["fields"]]
        self.assertEqual(names, [f["name"] for f in HUB_FIELDS])
        self.assertEqual(payload["values"]["ui_mode"], "auto")
        self.assertEqual(payload["values"]["max_items_per_target"], 10)
        self.assertEqual(len(payload["values"]), len(HUB_FIELDS))
        for name in (
            "image_enable",
            "image_service",
            "image_aspect_ratio",
            "image_timeout",
            "retention_days",
        ):
            self.assertIn(name, names)
        self.assertTrue(payload["values"]["image_enable"])
        self.assertIn("window_force_enable", names)
        self.assertTrue(payload["values"]["window_force_enable"])
        self.assertEqual(payload["values"]["image_service"], "")
        self.assertEqual(payload["values"]["image_aspect_ratio"], "3:4")
        self.assertEqual(payload["values"]["image_timeout"], 120)
        self.assertEqual(payload["values"]["retention_days"], 90)

    def test_apply_hub_update_valid_persists(self):
        cfg = Cfg()
        new_prefs, errors, changed = settings.apply_hub_update(
            cfg,
            {
                "max_items_per_target": 5,
                "ui_mode": "TEXT",
                "button_platforms": ["Telegram", "Lark", "telegram"],
            },
        )
        self.assertEqual(errors, [])
        self.assertIsInstance(new_prefs, Prefs)
        self.assertEqual(new_prefs.max_items_per_target, 5)
        self.assertEqual(new_prefs.ui_mode, "text")
        self.assertEqual(new_prefs.button_platforms, ["telegram", "lark"])
        self.assertFalse(hasattr(new_prefs, "admin_umos"))
        self.assertEqual(cfg["hub"]["max_items_per_target"], 5)
        self.assertEqual(cfg.saved, 1)
        self.assertEqual(
            set(changed),
            {"max_items_per_target", "ui_mode", "button_platforms"},
        )

    def test_apply_hub_update_invalid_no_write(self):
        cfg = Cfg()
        new_prefs, errors, changed = settings.apply_hub_update(
            cfg,
            {
                "max_items_per_target": 0,
                "ui_mode": "weird",
                "quiet_hours": "25:00-07:00",
                "button_platforms": [],
            },
        )
        self.assertIsNone(new_prefs)
        self.assertEqual(changed, [])
        self.assertEqual(len(errors), 4)
        self.assertEqual(cfg, {})
        self.assertEqual(cfg.saved, 0)
        self.assertTrue(any("每会话订阅项上限" in item for item in errors))

    def test_apply_hub_update_cross_field_validation(self):
        cfg = Cfg()
        new_prefs, errors, _changed = settings.apply_hub_update(
            cfg, {"flow_step_timeout": 600, "flow_max_seconds": 300}
        )
        self.assertIsNone(new_prefs)
        self.assertTrue(any("流程最长时长" in item for item in errors))
        self.assertEqual(cfg, {})

    def test_apply_hub_update_no_change_no_persist(self):
        cfg = Cfg()
        new_prefs, errors, changed = settings.apply_hub_update(cfg, {"ui_mode": "auto"})
        self.assertEqual(errors, [])
        self.assertEqual(changed, [])
        self.assertIsInstance(new_prefs, Prefs)
        self.assertEqual(cfg.saved, 0)

    def test_partial_update_keeps_existing(self):
        cfg = {"hub": {"ui_mode": "buttons", "max_items_per_target": 7}}
        new_prefs, errors, _changed = settings.apply_hub_update(
            cfg, {"max_items_per_target": 8}
        )
        self.assertEqual(errors, [])
        self.assertEqual(new_prefs.ui_mode, "buttons")
        self.assertEqual(new_prefs.max_items_per_target, 8)
        self.assertEqual(cfg["hub"]["ui_mode"], "buttons")

    def test_apply_hub_update_image_fields(self):
        cfg = Cfg()
        new_prefs, errors, changed = settings.apply_hub_update(
            cfg,
            {
                "image_enable": False,
                "image_service": "svc",
                "image_aspect_ratio": "9:16",
                "image_timeout": 180,
            },
        )
        self.assertEqual(errors, [])
        self.assertEqual(
            set(changed),
            {"image_enable", "image_service", "image_aspect_ratio", "image_timeout"},
        )
        self.assertFalse(new_prefs.image_enable)
        self.assertEqual(new_prefs.image_service, "svc")
        self.assertEqual(new_prefs.image_aspect_ratio, "9:16")
        self.assertEqual(new_prefs.image_timeout, 180)
        self.assertEqual(new_prefs.image_settings()["timeout"], 180)

        bad_prefs, bad_errors, bad_changed = settings.apply_hub_update(
            cfg, {"image_timeout": 10, "image_enable": "no"}
        )
        self.assertIsNone(bad_prefs)
        self.assertEqual(bad_changed, [])
        self.assertEqual(len(bad_errors), 2)

    def test_apply_hub_update_retention_days(self):
        cfg = Cfg()
        new_prefs, errors, changed = settings.apply_hub_update(cfg, {"retention_days": 0})
        self.assertEqual(errors, [])
        self.assertEqual(changed, ["retention_days"])
        self.assertEqual(new_prefs.retention_days, 0)
        self.assertEqual(cfg["hub"]["retention_days"], 0)

        cfg2 = Cfg()
        new_prefs2, errors2, _changed2 = settings.apply_hub_update(
            cfg2, {"retention_days": 30}
        )
        self.assertEqual(errors2, [])
        self.assertEqual(new_prefs2.retention_days, 30)

        for bad in (3651, -1, "90", True):
            bad_prefs, bad_errors, bad_changed = settings.apply_hub_update(
                Cfg(), {"retention_days": bad}
            )
            self.assertIsNone(bad_prefs, bad)
            self.assertTrue(bad_errors, bad)
            self.assertEqual(bad_changed, [], bad)

    def test_apply_hub_update_window_force_enable(self):
        cfg = Cfg()
        new_prefs, errors, changed = settings.apply_hub_update(
            cfg, {"window_force_enable": False}
        )
        self.assertEqual(errors, [])
        self.assertEqual(changed, ["window_force_enable"])
        self.assertFalse(new_prefs.window_force_enable)
        self.assertFalse(cfg["hub"]["window_force_enable"])

        bad_prefs, bad_errors, bad_changed = settings.apply_hub_update(
            cfg, {"window_force_enable": "no"}
        )
        self.assertIsNone(bad_prefs)
        self.assertEqual(bad_changed, [])
        self.assertEqual(len(bad_errors), 1)

    def test_hub_payload_injects_platform_options(self):
        prefs = Prefs({})
        options = [
            {"label": "Telegram", "value": "telegram"},
            {"label": "飞书", "value": "lark"},
        ]
        payload = settings.hub_payload(prefs, options)
        field_meta = next(f for f in payload["fields"] if f["name"] == "button_platforms")
        self.assertEqual(field_meta["widget"], "checkbox_group")
        self.assertEqual(field_meta["options"], options)
        names = [f["name"] for f in payload["fields"]]
        self.assertNotIn("admin_umos", names)
        blocked_meta = next(f for f in payload["fields"] if f["name"] == "blocked_targets")
        self.assertEqual(blocked_meta["widget"], "session_picker")

    def test_legacy_admin_umos_ignored_and_dropped_on_save(self):
        cfg = Cfg({"hub": {"admin_umos": ["legacy"], "ui_mode": "auto"}})
        payload = settings.hub_payload(Prefs(cfg))
        self.assertNotIn("admin_umos", [f["name"] for f in payload["fields"]])
        self.assertNotIn("admin_umos", payload["values"])
        new_prefs, errors, changed = settings.apply_hub_update(
            cfg, {"max_items_per_target": 6}
        )
        self.assertEqual(errors, [])
        self.assertEqual(changed, ["max_items_per_target"])
        self.assertEqual(new_prefs.max_items_per_target, 6)
        self.assertNotIn("admin_umos", cfg["hub"])

    def test_platform_options_restrict_unknown_values(self):
        options = [{"label": "Telegram", "value": "telegram"}]
        new_prefs, errors, _changed = settings.apply_hub_update(
            Cfg(), {"button_platforms": ["telegram", "wechat"]}, options
        )
        self.assertIsNone(new_prefs)
        self.assertTrue(any("未登记的选项" in item for item in errors))

    def test_platform_options_keep_existing_legacy_value(self):
        cfg = Cfg({"hub": {"button_platforms": ["telegram", "legacy_platform"]}})
        options = [{"label": "Telegram", "value": "telegram"}]
        new_prefs, errors, changed = settings.apply_hub_update(
            cfg, {"button_platforms": ["telegram", "legacy_platform"]}, options
        )
        self.assertEqual(errors, [])
        self.assertEqual(new_prefs.button_platforms, ["telegram", "legacy_platform"])
        self.assertEqual(changed, [])

    def test_invalid_payload_type(self):
        new_prefs, errors, _changed = settings.apply_hub_update(Cfg(), "bad")
        self.assertIsNone(new_prefs)
        self.assertTrue(errors)


class ProviderSettingsTest(unittest.TestCase):
    def setUp(self):
        self.registry = build_default_registry()
        self.demo = self.registry.require("demo")
        self.cfg = Cfg()

    def test_provider_fields_and_defaults(self):
        fields = settings.provider_fields(self.demo)
        names = [f["name"] for f in fields]
        self.assertEqual(
            names,
            [
                "enable",
                "greeting",
                "mode",
                "include_buttons",
                "default_frequency",
                "default_time",
                "token",
            ],
        )
        types = {f["name"]: f["type"] for f in fields}
        self.assertEqual(types["enable"], "bool")
        self.assertEqual(types["greeting"], "string")
        self.assertEqual(types["mode"], "select")
        self.assertEqual(types["include_buttons"], "bool")
        self.assertEqual(types["default_frequency"], "select")
        self.assertEqual(types["default_time"], "string")
        self.assertEqual(types["token"], "string")
        self.assertTrue(next(f for f in fields if f["name"] == "token")["secret"])
        freq_meta = next(f for f in fields if f["name"] == "default_frequency")
        self.assertEqual(
            freq_meta["options"],
            [
                {"label": "每天", "value": "daily"},
                {"label": "每周", "value": "weekly"},
                {"label": "仅事件触发", "value": "event"},
                {"label": "暂停", "value": "off"},
            ],
        )
        defaults = settings.provider_defaults(self.demo)
        self.assertEqual(defaults["greeting"], "【测试消息】")
        self.assertEqual(defaults["mode"], "简版")
        self.assertTrue(defaults["include_buttons"])
        self.assertEqual(defaults["default_frequency"], "daily")
        self.assertEqual(defaults["default_time"], "09:00")
        self.assertEqual(defaults["token"], "")

    def test_provider_values_merges_defaults_without_masking(self):
        self.cfg["providers"] = {"demo": {"token": "top-secret", "mode": "详细"}}
        values = settings.provider_values(self.demo, self.cfg)
        self.assertEqual(values["token"], "top-secret")
        self.assertEqual(values["mode"], "详细")
        self.assertEqual(values["greeting"], "【测试消息】")
        self.assertEqual(values["default_frequency"], "daily")
        self.assertEqual(values["default_time"], "09:00")
        self.assertTrue(values["include_buttons"])

    def test_provider_fields_injects_enable_when_missing(self):
        class MinimalProvider:
            id = "min"
            name = "极简"
            config_fields = []

        fields = settings.provider_fields(MinimalProvider())
        self.assertEqual([f["name"] for f in fields], ["enable"])

    def test_list_providers(self):
        providers = settings.list_providers(self.registry, self.cfg)
        self.assertEqual(len(providers), 4)
        self.assertEqual(
            [item["id"] for item in providers],
            ["demo", "oil_price", "horoscope", "zodiac"],
        )
        demo = providers[0]
        self.assertEqual(demo["id"], "demo")
        self.assertEqual(demo["name"], "测试订阅源")
        self.assertTrue(demo["enabled"])
        self.assertTrue(demo["health"]["ready"])
        self.assertTrue(demo["capabilities"]["text"])
        self.assertFalse(demo["capabilities"]["image"])
        self.assertIn("description", demo)

    def test_provider_config_payload_masks_secret(self):
        self.cfg["providers"] = {"demo": {"token": "top-secret", "mode": "详细"}}
        payload = settings.provider_config_payload(self.demo, self.cfg)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["values"]["token"], settings.SECRET_MASK)
        self.assertEqual(payload["values"]["mode"], "详细")
        self.assertNotIn("top-secret", str(payload))
        self.assertEqual(payload["defaults"]["token"], "")
        self.assertEqual(payload["provider"]["name"], "测试订阅源")

    def test_apply_provider_update_persists_and_masks(self):
        final, errors, changed = settings.apply_provider_update(
            self.cfg,
            self.demo,
            {
                "greeting": "Hi",
                "mode": "详细",
                "include_buttons": False,
                "default_frequency": "weekly",
                "default_time": "8:30",
                "token": "secret-1",
            },
        )
        self.assertEqual(errors, [])
        self.assertEqual(final["token"], "secret-1")
        self.assertEqual(final["greeting"], "Hi")
        self.assertEqual(final["mode"], "详细")
        self.assertFalse(final["include_buttons"])
        self.assertEqual(final["default_frequency"], "weekly")
        self.assertEqual(final["default_time"], "08:30")
        self.assertEqual(self.cfg["providers"]["demo"]["token"], "secret-1")
        self.assertEqual(self.cfg.saved, 1)
        self.assertIn("greeting", changed)
        self.assertIn("token", changed)
        payload = settings.provider_config_payload(self.demo, self.cfg)
        self.assertEqual(payload["values"]["token"], settings.SECRET_MASK)

    def test_secret_blank_or_mask_keeps_existing(self):
        base_section = {
            "greeting": "Hi",
            "mode": "详细",
            "include_buttons": False,
            "default_frequency": "weekly",
            "default_time": "08:30",
            "token": "secret-1",
        }
        self.cfg["providers"] = {"demo": dict(base_section)}
        base_values = {k: v for k, v in base_section.items() if k != "token"}
        final, errors, changed = settings.apply_provider_update(
            self.cfg, self.demo, {**base_values, "token": ""}
        )
        self.assertEqual(errors, [])
        self.assertEqual(final["token"], "secret-1")
        self.assertEqual(changed, [])
        final, errors, changed = settings.apply_provider_update(
            self.cfg, self.demo, {**base_values, "token": settings.SECRET_MASK}
        )
        self.assertEqual(errors, [])
        self.assertEqual(final["token"], "secret-1")
        self.assertEqual(changed, [])

    def test_secret_whitespace_only_keeps_existing(self):
        self.cfg["providers"] = {"demo": {"token": "secret-1", "greeting": "Hi"}}
        for blank in ("   ", "\t\n", "  ********  "):
            final, errors, changed = settings.apply_provider_update(
                self.cfg, self.demo, {"greeting": "Hi", "token": blank}
            )
            self.assertEqual(errors, [], blank)
            self.assertEqual(final["token"], "secret-1", blank)
            self.assertEqual(changed, [], blank)

        # 无既有密钥时，仅空白串不写入空白值
        empty_cfg = Cfg()
        final, errors, _changed = settings.apply_provider_update(
            empty_cfg, self.demo, {"token": "   "}
        )
        self.assertEqual(errors, [])
        self.assertEqual(final["token"], "")

    def test_apply_provider_update_rejects_invalid(self):
        final, errors, _changed = settings.apply_provider_update(
            self.cfg, self.demo, {"mode": "未知模式"}
        )
        self.assertIsNone(final)
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("内容模式" in item for item in errors))
        self.assertNotIn("providers", self.cfg)
        self.assertEqual(self.cfg.saved, 0)
        final, errors, _changed = settings.apply_provider_update(
            self.cfg, self.demo, {"default_time": "25:00"}
        )
        self.assertIsNone(final)
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("默认推送时间" in item for item in errors))
        self.assertNotIn("providers", self.cfg)
        self.assertEqual(self.cfg.saved, 0)

    def test_apply_provider_update_select_options_validation(self):
        # {"label","value"} 字典选项的 select 字段应接受 value、拒绝未知值
        final, errors, _changed = settings.apply_provider_update(
            self.cfg, self.demo, {"default_frequency": "yearly"}
        )
        self.assertIsNone(final)
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("默认推送频率" in item for item in errors))
        final, errors, _changed = settings.apply_provider_update(
            self.cfg, self.demo, {"default_frequency": "weekly"}
        )
        self.assertEqual(errors, [])
        self.assertEqual(final["default_frequency"], "weekly")

    def test_toggle_provider(self):
        desc, errors, changed = settings.toggle_provider(self.cfg, self.demo, False)
        self.assertEqual(errors, [])
        self.assertFalse(desc["enabled"])
        self.assertEqual(changed, ["enable"])
        self.assertFalse(self.cfg["providers"]["demo"]["enable"])
        self.assertEqual(self.cfg.saved, 1)
        desc, errors, changed = settings.toggle_provider(self.cfg, self.demo, True)
        self.assertEqual(errors, [])
        self.assertTrue(desc["enabled"])
        self.assertEqual(changed, ["enable"])
        desc, errors, changed = settings.toggle_provider(self.cfg, self.demo, "yes")
        self.assertIsNone(desc)
        self.assertTrue(errors)
        self.assertEqual(changed, [])
