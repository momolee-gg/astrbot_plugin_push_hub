import unittest
from datetime import datetime, time

from astrbot_plugin_push_hub.hub.config import (
    Prefs,
    in_quiet_hours,
    normalize_hhmm,
    parse_quiet_range,
)


class PrefsTest(unittest.TestCase):
    def test_defaults(self):
        p = Prefs({})
        self.assertFalse(hasattr(p, "admin_umos"))
        self.assertEqual(p.blocked_targets, [])
        self.assertEqual(p.quiet_hours, "23:00-07:00")
        self.assertEqual(p.max_items_per_target, 10)
        self.assertEqual(p.daily_delivery_limit, 20)
        self.assertEqual(p.group_member_subscribe, "off")
        self.assertEqual(p.retry_max, 3)
        self.assertEqual(p.catch_up_minutes, 120)
        self.assertTrue(p.window_force_enable)
        self.assertEqual(p.flow_step_timeout, 60)
        self.assertEqual(p.flow_max_seconds, 300)
        self.assertEqual(p.flow_max_invalid, 3)
        self.assertEqual(p.ui_mode, "auto")
        self.assertEqual(p.button_action_timeout, 120)
        self.assertEqual(p.button_platforms, ["telegram", "lark", "dingtalk"])
        self.assertTrue(p.image_enable)
        self.assertEqual(p.image_service, "")
        self.assertEqual(p.image_aspect_ratio, "3:4")
        self.assertEqual(p.image_timeout, 120)
        self.assertEqual(p.retention_days, 90)
        self.assertEqual(
            p.image_settings(),
            {
                "enable": True,
                "service": "",
                "aspect_ratio": "3:4",
                "timeout": 120,
            },
        )

    def test_none_config_uses_defaults(self):
        self.assertEqual(Prefs(None).ui_mode, "auto")

    def test_valid_values(self):
        p = Prefs(
            {
                "hub": {
                    "blocked_targets": ["aiocqhttp:GroupMessage:1"],
                    "quiet_hours": "22:00-06:30",
                    "max_items_per_target": 3,
                    "daily_delivery_limit": 0,
                    "group_member_subscribe": "allow",
                    "retry_max": 0,
                    "catch_up_minutes": 0,
                    "window_force_enable": False,
                    "flow_step_timeout": 30,
                    "flow_max_seconds": 120,
                    "flow_max_invalid": 5,
                    "ui_mode": "Buttons",
                    "button_action_timeout": 90,
                    "button_platforms": ["Telegram", "Lark"],
                    "image_enable": False,
                    "image_service": " svc ",
                    "image_aspect_ratio": " 4:3 ",
                    "image_timeout": 300,
                    "retention_days": 30,
                }
            }
        )
        self.assertEqual(p.blocked_targets, ["aiocqhttp:GroupMessage:1"])
        self.assertEqual(p.quiet_hours, "22:00-06:30")
        self.assertEqual(p.max_items_per_target, 3)
        self.assertEqual(p.daily_delivery_limit, 0)
        self.assertEqual(p.group_member_subscribe, "allow")
        self.assertEqual(p.retry_max, 0)
        self.assertEqual(p.catch_up_minutes, 0)
        self.assertFalse(p.window_force_enable)
        self.assertEqual(p.flow_step_timeout, 30)
        self.assertEqual(p.flow_max_seconds, 120)
        self.assertEqual(p.flow_max_invalid, 5)
        self.assertEqual(p.ui_mode, "buttons")
        self.assertEqual(p.button_action_timeout, 90)
        self.assertEqual(p.button_platforms, ["telegram", "lark"])
        self.assertFalse(p.image_enable)
        self.assertEqual(p.image_service, "svc")
        self.assertEqual(p.image_aspect_ratio, "4:3")
        self.assertEqual(p.image_timeout, 300)
        self.assertEqual(p.retention_days, 30)

    def test_legacy_admin_umos_ignored(self):
        p = Prefs(
            {
                "hub": {
                    "admin_umos": ["lark:GroupMessage:oc_1"],
                    "blocked_targets": ["aiocqhttp:GroupMessage:1"],
                }
            }
        )
        self.assertFalse(hasattr(p, "admin_umos"))
        self.assertNotIn("admin_umos", p.hub_values())
        self.assertEqual(p.blocked_targets, ["aiocqhttp:GroupMessage:1"])

    def test_quiet_hours_off(self):
        self.assertEqual(Prefs({"hub": {"quiet_hours": "OFF"}}).quiet_hours, "off")

    def test_button_platforms_fallback_on_bad_item(self):
        p = Prefs({"hub": {"button_platforms": ["telegram", 5]}})
        self.assertEqual(p.button_platforms, ["telegram", "lark", "dingtalk"])

    def test_invalid_values_fallback(self):
        p = Prefs(
            {
                "hub": {
                    "blocked_targets": [1, 2],
                    "quiet_hours": "25:00-07:00",
                    "max_items_per_target": 0,
                    "daily_delivery_limit": -1,
                    "group_member_subscribe": "yes",
                    "retry_max": True,
                    "catch_up_minutes": "120",
                    "window_force_enable": "yes",
                    "flow_step_timeout": 1,
                    "flow_max_seconds": 30,
                    "flow_max_invalid": 0,
                    "ui_mode": "weird",
                    "button_action_timeout": 5,
                    "button_platforms": [],
                    "image_enable": "yes",
                    "image_service": 123,
                    "image_aspect_ratio": "",
                    "image_timeout": 10,
                    "retention_days": 3651,
                }
            }
        )
        self.assertEqual(p.blocked_targets, [])
        self.assertEqual(p.quiet_hours, "23:00-07:00")
        self.assertEqual(p.max_items_per_target, 10)
        self.assertEqual(p.daily_delivery_limit, 20)
        self.assertEqual(p.group_member_subscribe, "off")
        self.assertEqual(p.retry_max, 3)
        self.assertEqual(p.catch_up_minutes, 120)
        self.assertTrue(p.window_force_enable)
        self.assertEqual(p.flow_step_timeout, 60)
        self.assertEqual(p.flow_max_seconds, 300)
        self.assertEqual(p.flow_max_invalid, 3)
        self.assertEqual(p.ui_mode, "auto")
        self.assertEqual(p.button_action_timeout, 120)
        self.assertEqual(p.button_platforms, ["telegram", "lark", "dingtalk"])
        self.assertTrue(p.image_enable)
        self.assertEqual(p.image_service, "")
        self.assertEqual(p.image_aspect_ratio, "3:4")
        self.assertEqual(p.image_timeout, 120)
        self.assertEqual(p.retention_days, 90)


class NormalizeHhmmTest(unittest.TestCase):
    def test_valid_and_invalid(self):
        self.assertEqual(normalize_hhmm("9:30"), "09:30")
        self.assertEqual(normalize_hhmm(" 23:59 "), "23:59")
        self.assertEqual(normalize_hhmm("00:00"), "00:00")
        for bad in ("24:00", "9:5", "", "abc", "930", 930, None):
            self.assertIsNone(normalize_hhmm(bad), bad)


class QuietHoursTest(unittest.TestCase):
    def test_cross_midnight_range(self):
        quiet = "23:00-07:00"
        self.assertTrue(in_quiet_hours(quiet, "23:00"))  # 左闭
        self.assertTrue(in_quiet_hours(quiet, "23:30"))
        self.assertTrue(in_quiet_hours(quiet, "00:00"))
        self.assertTrue(in_quiet_hours(quiet, "06:59"))
        self.assertFalse(in_quiet_hours(quiet, "07:00"))  # 右开
        self.assertFalse(in_quiet_hours(quiet, "12:00"))
        self.assertFalse(in_quiet_hours(quiet, "22:59"))

    def test_same_day_range(self):
        quiet = "12:00-14:00"
        self.assertTrue(in_quiet_hours(quiet, "12:00"))
        self.assertTrue(in_quiet_hours(quiet, "13:59"))
        self.assertFalse(in_quiet_hours(quiet, "11:59"))
        self.assertFalse(in_quiet_hours(quiet, "14:00"))
        self.assertFalse(in_quiet_hours(quiet, "14:01"))

    def test_time_and_datetime_inputs(self):
        self.assertTrue(in_quiet_hours("23:00-07:00", time(23, 30)))
        self.assertTrue(in_quiet_hours("23:00-07:00", datetime(2026, 12, 17, 6, 30)))
        self.assertFalse(in_quiet_hours("23:00-07:00", time(7, 0)))
        self.assertFalse(in_quiet_hours("23:00-07:00", None))
        self.assertFalse(in_quiet_hours("23:00-07:00", "not-a-time"))

    def test_off_empty_and_invalid(self):
        for value in ("off", "OFF", "", None, "bad", "25:00-07:00"):
            self.assertFalse(in_quiet_hours(value, "23:30"))
        self.assertIsNone(parse_quiet_range("off"))
        self.assertIsNone(parse_quiet_range(None))
        self.assertEqual(parse_quiet_range("23:00-07:00"), (time(23, 0), time(7, 0)))

    def test_equal_start_end_means_no_quiet_window(self):
        # start == end 约定为未配置有效窗口：任意时刻均不静默
        self.assertFalse(in_quiet_hours("08:00-08:00", "08:00"))
        self.assertFalse(in_quiet_hours("08:00-08:00", "23:30"))

    def test_prefs_is_quiet(self):
        prefs = Prefs({"hub": {"quiet_hours": "23:00-07:00"}})
        self.assertTrue(prefs.is_quiet("23:30"))
        self.assertFalse(prefs.is_quiet("07:00"))
        off = Prefs({"hub": {"quiet_hours": "off"}})
        self.assertFalse(off.is_quiet("23:30"))
