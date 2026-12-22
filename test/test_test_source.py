import unittest

from astrbot_plugin_push_hub.hub.provider import BuildContext
from astrbot_plugin_push_hub.providers.test_source import TestSourceProvider


def make_ctx(**overrides):
    data = {
        "params": {"topics": ["公告", "日报"], "detail": True},
        "date": "2026-12-17",
        "config": {},
        "frequency": "daily",
        "time_hhmm": "09:00",
        "weekdays": [],
    }
    data.update(overrides)
    return BuildContext(**data)


class TestSourceBuildTest(unittest.IsolatedAsyncioTestCase):
    async def test_build_text_contains_expected_fields(self):
        provider = TestSourceProvider()
        content = await provider.build(make_ctx())
        self.assertEqual(content.provider_id, "demo")
        self.assertEqual(content.meta["form"], "text_only")
        self.assertIn("【测试消息】2026-12-17", content.text)
        self.assertIn("测试消息", content.text)
        self.assertIn("主题：公告、日报 ｜ 详情：是", content.text)
        self.assertIn("推送频率：每天", content.text)
        self.assertIn("推送时间：09:00", content.text)
        self.assertIn("生成时间：", content.text)
        self.assertNotIn("说明：用于验证订阅向导", content.text)

    async def test_build_default_simplified_and_buttons(self):
        provider = TestSourceProvider()
        content = await provider.build(make_ctx())
        rows = content.meta.get("buttons")
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 2)
        self.assertEqual(rows[0][0]["id"], "demo_resend")
        self.assertEqual(rows[0][0]["data"], {"a": "test_resend", "p": "demo"})
        self.assertEqual(rows[0][0]["style"], "primary")
        self.assertEqual(rows[0][1]["id"], "demo_ack")
        self.assertEqual(rows[0][1]["data"], {"a": "test_ack", "p": "demo"})
        self.assertEqual(rows[0][1]["style"], "success")
        # 返回的按钮对象不应与外层常量共享可变引用
        rows[0][0]["label"] = "changed"
        again = await provider.build(make_ctx())
        self.assertNotEqual(again.meta["buttons"][0][0]["label"], "changed")

    async def test_build_include_buttons_false(self):
        provider = TestSourceProvider()
        ctx = make_ctx(config={"include_buttons": False})
        content = await provider.build(ctx)
        self.assertNotIn("buttons", content.meta)
        self.assertEqual(content.meta["form"], "text_only")

    async def test_build_detail_mode_differs(self):
        provider = TestSourceProvider()
        brief = await provider.build(make_ctx(config={"mode": "简版"}))
        detail = await provider.build(make_ctx(config={"mode": "详细"}))
        self.assertIn(
            "说明：用于验证订阅向导、按钮交互、定时/即时推送与频率时间展示。", detail.text
        )
        self.assertNotIn("说明：用于验证订阅向导", brief.text)
        label = "说明：用于验证订阅向导"
        self.assertLess(detail.text.index(label), detail.text.index("生成时间："))

    async def test_build_custom_greeting(self):
        provider = TestSourceProvider()
        content = await provider.build(make_ctx(config={"greeting": "【自定义】"}))
        self.assertTrue(content.text.startswith("【自定义】2026-12-17"))

    async def test_build_content_key_deterministic(self):
        provider = TestSourceProvider()
        first = await provider.build(make_ctx())
        second = await provider.build(make_ctx())
        self.assertEqual(first.content_key, second.content_key)
        self.assertEqual(first.content_key, "demo:公告,日报:1:2026-12-17:regular")
        no_detail = await provider.build(
            make_ctx(params={"topics": "公告", "detail": False})
        )
        self.assertEqual(no_detail.content_key, "demo:公告:0:2026-12-17:regular")
        self.assertIn("详情：否", no_detail.text)

    async def test_build_frequency_display(self):
        provider = TestSourceProvider()
        weekly = await provider.build(
            make_ctx(frequency="weekly", weekdays=[1, 3, 7], time_hhmm="08:30")
        )
        self.assertIn("推送频率：每周（周一、周三、周日）", weekly.text)
        self.assertIn("推送时间：08:30", weekly.text)
        weekly_no_days = await provider.build(make_ctx(frequency="weekly"))
        self.assertIn("推送频率：每周", weekly_no_days.text)
        self.assertNotIn("（", weekly_no_days.text.splitlines()[3])
        event = await provider.build(make_ctx(frequency="event"))
        self.assertIn("推送频率：仅事件触发", event.text)
        off = await provider.build(make_ctx(frequency="off"))
        self.assertIn("推送频率：暂停", off.text)

    async def test_render_helpers(self):
        provider = TestSourceProvider()
        content = await provider.build(make_ctx())
        self.assertEqual(provider.render_text(content), content.text)
        self.assertIsNone(provider.render_image(content))
        self.assertIsNone(provider.build_prompt(content))
        self.assertEqual(await provider.poll_events(), [])
        self.assertEqual(provider.commands(), [])
        health = provider.health()
        self.assertTrue(health.ready)
        self.assertEqual(health.detail, "")


class TestSourceConfigTest(unittest.TestCase):
    def setUp(self):
        self.provider = TestSourceProvider()

    def test_config_fields_definition(self):
        fields = self.provider.config_fields
        self.assertEqual(len(fields), 7)
        names = [f.name for f in fields]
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
        by_name = {f.name: f for f in fields}
        self.assertEqual(by_name["enable"].type, "bool")
        self.assertTrue(by_name["enable"].default)
        self.assertEqual(by_name["greeting"].type, "string")
        self.assertEqual(by_name["greeting"].default, "【测试消息】")
        self.assertEqual(by_name["mode"].type, "select")
        self.assertEqual(by_name["mode"].options, ["简版", "详细"])
        self.assertEqual(by_name["mode"].default, "简版")
        self.assertEqual(by_name["include_buttons"].type, "bool")
        self.assertTrue(by_name["include_buttons"].default)
        self.assertEqual(by_name["include_buttons"].section, "交互")
        freq = by_name["default_frequency"]
        self.assertEqual(freq.type, "select")
        self.assertEqual(
            [opt["value"] for opt in freq.options], ["daily", "weekly", "event", "off"]
        )
        self.assertEqual(freq.default, "daily")
        self.assertEqual(by_name["default_time"].default, "09:00")
        token = by_name["token"]
        self.assertTrue(token.secret)
        self.assertEqual(token.default, "")
        self.assertEqual(token.section, "数据源")

    def test_validate_config_valid(self):
        clean, errors = self.provider.validate_config(
            {
                "enable": False,
                "greeting": "  hi  ",
                "mode": "详细",
                "include_buttons": False,
                "default_frequency": "weekly",
                "default_time": "8:05",
                "token": "abc",
            }
        )
        self.assertEqual(errors, [])
        self.assertEqual(clean["enable"], False)
        self.assertEqual(clean["greeting"], "hi")
        self.assertEqual(clean["mode"], "详细")
        self.assertEqual(clean["include_buttons"], False)
        self.assertEqual(clean["default_frequency"], "weekly")
        self.assertEqual(clean["default_time"], "08:05")
        self.assertEqual(clean["token"], "abc")

    def test_validate_config_defaults(self):
        clean, errors = self.provider.validate_config({})
        self.assertEqual(errors, [])
        self.assertEqual(clean["enable"], True)
        self.assertEqual(clean["greeting"], "【测试消息】")
        self.assertEqual(clean["mode"], "简版")
        self.assertEqual(clean["include_buttons"], True)
        self.assertEqual(clean["default_frequency"], "daily")
        self.assertEqual(clean["default_time"], "09:00")
        self.assertEqual(clean["token"], "")
        clean, errors = self.provider.validate_config(
            {"greeting": "   ", "default_time": "00:00"}
        )
        self.assertEqual(errors, [])
        self.assertEqual(clean["greeting"], "【测试消息】")
        self.assertEqual(clean["default_time"], "00:00")

    def test_validate_config_invalid_fields(self):
        clean, errors = self.provider.validate_config(
            {
                "mode": "豪华",
                "default_frequency": "yearly",
                "default_time": "25:61",
            }
        )
        self.assertEqual(len(errors), 3)
        self.assertTrue(any("内容模式" in item for item in errors))
        self.assertTrue(any("默认推送频率" in item for item in errors))
        self.assertTrue(any("默认推送时间" in item for item in errors))
        self.assertEqual(clean["mode"], "简版")
        self.assertEqual(clean["default_frequency"], "daily")
        self.assertEqual(clean["default_time"], "09:00")

    def test_validate_config_coerces_bool_and_str(self):
        clean, errors = self.provider.validate_config(
            {"enable": 0, "include_buttons": "", "token": None, "greeting": None}
        )
        self.assertEqual(errors, [])
        self.assertEqual(clean["enable"], False)
        self.assertEqual(clean["include_buttons"], False)
        self.assertEqual(clean["token"], "")
        self.assertEqual(clean["greeting"], "【测试消息】")
