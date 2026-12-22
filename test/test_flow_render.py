import unittest

from astrbot_plugin_push_hub.hub.flow_render import ButtonRenderer, TextRenderer
from astrbot_plugin_push_hub.hub.models import Step


def menu_step(**kwargs):
    data = {
        "key": "topics",
        "prompt": "测试订阅源 · 主题",
        "kind": "select",
        "options": [
            {"label": "公告", "value": "公告"},
            {"label": "活动", "value": "活动"},
        ],
        "default": "公告",
    }
    data.update(kwargs)
    return Step(**data)


class TextRendererTest(unittest.TestCase):
    def setUp(self):
        self.renderer = TextRenderer()

    def test_select_menu_output(self):
        text = self.renderer.render(menu_step())
        lines = text.splitlines()
        self.assertEqual(lines[0], "测试订阅源 · 主题")
        self.assertEqual(lines[1], "1. 公告")
        self.assertEqual(lines[2], "2. 活动")
        self.assertEqual(lines[-1], "回复 退出 取消流程｜返回 上一步｜默认 使用默认值")

    def test_menu_without_default_and_back(self):
        step = menu_step(default=None, meta={"allow_back": False})
        lines = self.renderer.render(step).splitlines()
        self.assertEqual(lines[-1], "回复 退出 取消流程")

    def test_meta_back_false_hides_back(self):
        step = menu_step(meta={"back": False})
        text = self.renderer.render(step)
        self.assertNotIn("返回 上一步", text)
        self.assertIn("回复 退出 取消流程｜默认 使用默认值", text)

    def test_multiselect_hint_and_bool_options(self):
        step = Step(
            key="topics",
            prompt="主题",
            kind="multiselect",
            options=[
                {"label": "公告", "value": "公告"},
                {"label": "活动", "value": "活动"},
                {"label": "日报", "value": "日报"},
            ],
            default=["公告"],
        )
        lines = self.renderer.render(step).splitlines()
        self.assertIn("可多选，可回复序号（如 1,3）", lines)
        self.assertEqual(lines[-1], "回复 退出 取消流程｜返回 上一步｜默认 使用默认值")
        self.assertEqual(lines.index("可多选，可回复序号（如 1,3）"), len(lines) - 2)

        bool_step = Step(
            key="detail",
            prompt="包含详情",
            kind="bool",
            options=[
                {"label": "是", "value": True},
                {"label": "否", "value": False},
            ],
            default=True,
        )
        bool_lines = self.renderer.render(bool_step).splitlines()
        self.assertEqual(bool_lines[1], "1. 是")
        self.assertEqual(bool_lines[2], "2. 否")

    def test_multiselect_kind_and_province_render(self):
        kind_step = Step(
            key="kind",
            prompt="油价 · 播报类型",
            kind="multiselect",
            options=[
                {"label": "油价播报", "value": "regular"},
                {"label": "调价公告", "value": "official"},
                {"label": "月度走势", "value": "monthly"},
            ],
            default=["regular"],
            meta={"param": "kind", "required": True, "expand": True},
        )
        lines = self.renderer.render(kind_step).splitlines()
        self.assertIn("1. 油价播报", lines)
        self.assertIn("2. 调价公告", lines)
        self.assertIn("3. 月度走势", lines)
        self.assertIn("可多选，可回复序号（如 1,3）", lines)
        province_step = Step(
            key="province",
            prompt="油价 · 省份",
            kind="multiselect",
            options=[{"label": f"省{i}", "value": f"省{i}"} for i in range(1, 32)],
            default=["江苏"],
            meta={"param": "province", "required": True, "expand": True},
        )
        page1 = self.renderer.render(province_step, page=1).splitlines()
        self.assertIn("1. 省1", page1)
        self.assertIn("12. 省12", page1)
        self.assertNotIn("13. 省13", page1)
        self.assertTrue(any("第 1/3 页" in line for line in page1))
        self.assertIn("可多选，可回复序号（如 1,3）", page1)

    def test_truncation_and_show_all(self):
        options = [{"label": f"选项{i}", "value": i} for i in range(1, 6)]
        step = Step(key="s", prompt="选择", kind="select", options=options)
        renderer = TextRenderer(page_size=3)
        lines = renderer.render(step).splitlines()
        self.assertEqual(
            lines[1:5],
            ["1. 选项1", "2. 选项2", "3. 选项3", "…（第 1/2 页，回复 更多 翻页）"],
        )
        self.assertNotIn("4. 选项4", lines)
        page2 = renderer.render(step, page=2).splitlines()
        self.assertEqual(
            page2[1:4],
            ["4. 选项4", "5. 选项5", "…（第 2/2 页，已是最后一页）"],
        )
        all_lines = renderer.render(step, show_all=True).splitlines()
        self.assertIn("5. 选项5", all_lines)
        self.assertFalse(any("查看全部" in line for line in all_lines))

    def test_true_pagination_continuous_numbering(self):
        options = [{"label": f"省份{i}", "value": i} for i in range(1, 32)]
        step = Step(key="province", prompt="选择省份", kind="select", options=options)
        renderer = TextRenderer()
        page1 = renderer.render(step, page=1).splitlines()
        self.assertIn("1. 省份1", page1)
        self.assertIn("12. 省份12", page1)
        self.assertNotIn("13. 省份13", page1)
        self.assertEqual(page1[-2], "…（第 1/3 页，回复 更多 翻页）")
        page2 = renderer.render(step, page=2).splitlines()
        self.assertIn("13. 省份13", page2)
        self.assertIn("24. 省份24", page2)
        self.assertNotIn("1. 省份1", page2)
        page3 = renderer.render(step, page=3).splitlines()
        self.assertIn("25. 省份25", page3)
        self.assertIn("31. 省份31", page3)
        self.assertEqual(page3[-2], "…（第 3/3 页，已是最后一页）")
        clamped = renderer.render(step, page=99).splitlines()
        self.assertIn("31. 省份31", clamped)

    def test_exact_page_size_not_truncated(self):
        renderer = TextRenderer(page_size=2)
        step = menu_step()
        lines = renderer.render(step).splitlines()
        self.assertFalse(any("查看全部" in line for line in lines))

    def test_time_and_text_defaults(self):
        time_step = Step(
            key="time_hhmm",
            prompt="推送时间",
            kind="time",
            options=[],
            default="09:00",
        )
        lines = self.renderer.render(time_step).splitlines()
        self.assertIn("默认：09:00（回复 默认 使用）", lines)
        self.assertEqual(lines[-1], "回复 退出 取消流程｜返回 上一步｜默认 使用默认值")

        text_step = Step(key="note", prompt="输入备注", kind="text", default="无")
        text_lines = self.renderer.render(text_step).splitlines()
        self.assertEqual(text_lines[1], "默认：无（回复 默认 使用）")

        empty_step = Step(key="note", prompt="输入备注", kind="text")
        empty_lines = self.renderer.render(empty_step).splitlines()
        self.assertEqual(len(empty_lines), 2)
        self.assertEqual(empty_lines[-1], "回复 退出 取消流程｜返回 上一步")

    def test_confirm_has_no_control_line(self):
        step = Step(key="confirm", prompt="确认以上订阅？", kind="confirm", options=[])
        text = self.renderer.render(step)
        self.assertEqual(text, "确认以上订阅？")


class ButtonRendererTest(unittest.TestCase):
    def setUp(self):
        self.renderer = ButtonRenderer()

    def test_select_options_and_controls(self):
        step = menu_step(
            options=[
                {"label": "公告", "value": "公告"},
                {"label": "活动", "value": "活动"},
                {"label": "日报", "value": "日报"},
            ]
        )
        rows = self.renderer.render(step)
        self.assertEqual(len(rows), 3)
        self.assertEqual([button["label"] for button in rows[0]], ["公告", "活动"])
        self.assertEqual(rows[1][0]["label"], "日报")
        self.assertEqual(rows[0][0]["data"], {"s": "topics", "v": "公告"})
        self.assertEqual(
            [button["label"] for button in rows[2]], ["默认", "上一步", "取消"]
        )
        self.assertEqual(
            [button["data"] for button in rows[2]],
            [
                {"s": "topics", "c": "default"},
                {"s": "topics", "c": "back"},
                {"s": "topics", "c": "quit"},
            ],
        )
        self.assertEqual(rows[2][2]["style"], "danger")
        ids = [button["id"] for row in rows for button in row]
        self.assertEqual(ids, [f"b{i}" for i in range(1, len(ids) + 1)])

    def test_select_without_default_or_back(self):
        step = menu_step(default=None, meta={"allow_back": False})
        rows = self.renderer.render(step)
        self.assertEqual(len(rows), 2)
        self.assertEqual([b["label"] for b in rows[-1]], ["取消"])
        self.assertEqual(rows[-1][0]["data"], {"s": "topics", "c": "quit"})

    def test_bool_keeps_non_string_values(self):
        step = Step(
            key="detail",
            prompt="包含详情",
            kind="bool",
            options=[
                {"label": "是", "value": True},
                {"label": "否", "value": False},
            ],
            default=True,
        )
        rows = self.renderer.render(step)
        self.assertEqual(rows[0][0]["data"], {"s": "detail", "v": True})
        self.assertEqual(rows[0][1]["data"], {"s": "detail", "v": False})

    def test_frequency_and_action_two_per_row(self):
        for kind in ("frequency", "action"):
            step = Step(
                key="k",
                prompt="p",
                kind=kind,
                options=[
                    {"label": "A", "value": "a"},
                    {"label": "B", "value": "b"},
                    {"label": "C", "value": "c"},
                ],
                default=None,
                meta={"allow_back": False},
            )
            rows = self.renderer.render(step)
            self.assertEqual([len(r) for r in rows], [2, 1, 1])

    def test_weekdays_four_per_row(self):
        step = Step(
            key="weekdays",
            prompt="每周几",
            kind="weekdays",
            options=[{"label": f"周{i}", "value": i} for i in range(1, 6)],
            default=[1],
            meta={"allow_back": False},
        )
        rows = self.renderer.render(step)
        self.assertEqual([b["data"]["v"] for b in rows[0]], [1, 2, 3, 4])
        self.assertEqual([b["data"]["v"] for b in rows[1]], [5])
        self.assertEqual([b["label"] for b in rows[2]], ["默认", "取消"])
        self.assertEqual(
            [b["id"] for row in rows for b in row][:5], ["b1", "b2", "b3", "b4", "b5"]
        )

    def test_multiselect_controls_chunked(self):
        step = Step(
            key="topics",
            prompt="主题",
            kind="multiselect",
            options=[
                {"label": "公告", "value": "公告"},
                {"label": "活动", "value": "活动"},
                {"label": "日报", "value": "日报"},
            ],
            default=["公告"],
        )
        rows = self.renderer.render(step)
        self.assertEqual([b["data"]["v"] for b in rows[0]], ["公告", "活动"])
        self.assertEqual(len(rows[1]), 1)
        control_rows = rows[2:]
        self.assertTrue(all(len(row) <= 3 for row in control_rows))
        controls = [b for row in control_rows for b in row]
        self.assertEqual(
            [b["label"] for b in controls],
            ["✅ 完成", "🧹 清空", "全选", "默认", "上一步", "取消"],
        )
        self.assertEqual(
            [b["data"]["c"] for b in controls],
            ["ok", "clear", "all", "default", "back", "quit"],
        )
        self.assertEqual(controls[0]["style"], "success")
        self.assertEqual(controls[-1]["style"], "danger")
        self.assertEqual([len(row) for row in control_rows], [3, 3])

    def test_multiselect_without_default_back_one_control_row(self):
        step = Step(
            key="topics",
            prompt="主题",
            kind="multiselect",
            options=[{"label": "公告", "value": "公告"}],
            default=None,
            meta={"allow_back": False},
        )
        rows = self.renderer.render(step)
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            [b["data"]["c"] for b in rows[1]], ["ok", "clear", "all"]
        )
        self.assertEqual([b["data"]["c"] for b in rows[2]], ["quit"])

    def test_pending_and_selected_marking(self):
        step = Step(
            key="topics",
            prompt="主题",
            kind="multiselect",
            options=[
                {"label": "公告", "value": "公告"},
                {"label": "活动", "value": "活动"},
                {"label": "日报", "value": "日报"},
            ],
            default=["公告"],
        )
        rows = self.renderer.render(step, pending=["公告", "日报"])
        option_map = {
            b["label"]: b["style"] for row in rows[:2] for b in row
        }
        self.assertEqual(option_map["✅ 公告"], "success")
        self.assertEqual(option_map["活动"], "default")
        self.assertEqual(option_map["✅ 日报"], "success")

        weekdays = Step(
            key="wd",
            prompt="每周几",
            kind="weekdays",
            options=[{"label": f"周{i}", "value": i} for i in range(1, 8)],
            default=[1, 2, 3, 4, 5],
        )
        wd_rows = self.renderer.render(weekdays, pending=[1, 2, 3, 4, 5])
        self.assertEqual(
            [b["label"] for b in wd_rows[0]],
            ["✅ 周1", "✅ 周2", "✅ 周3", "✅ 周4"],
        )
        self.assertEqual(wd_rows[0][0]["style"], "success")

        select = Step(
            key="province",
            prompt="省份",
            kind="select",
            options=[
                {"label": "江苏", "value": "江苏"},
                {"label": "浙江", "value": "浙江"},
            ],
            default="江苏",
        )
        select_rows = self.renderer.render(select, selected=["江苏"])
        labels = [b["label"] for row in select_rows[:-1] for b in row]
        self.assertEqual(labels, ["✅ 江苏", "浙江"])
        self.assertEqual(select_rows[0][0]["style"], "success")
        self.assertEqual(select_rows[0][1]["style"], "default")

    def test_confirm_buttons(self):
        step = Step(key="confirm", prompt="确认", kind="confirm", options=[])
        rows = self.renderer.render(step)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0],
            [
                {
                    "id": "b1",
                    "label": "✅ 确认",
                    "data": {"s": "confirm", "c": "confirm"},
                    "style": "success",
                },
                {
                    "id": "b2",
                    "label": "✏️ 修改",
                    "data": {"s": "confirm", "c": "back"},
                    "style": "default",
                },
                {
                    "id": "b3",
                    "label": "✖️ 取消",
                    "data": {"s": "confirm", "c": "quit"},
                    "style": "danger",
                },
            ],
        )

    def test_text_without_options_returns_empty(self):
        step = Step(key="note", prompt="输入备注", kind="text")
        self.assertEqual(self.renderer.render(step), [])

    def test_time_buttons_mode_options(self):
        step = Step(
            key="time_hhmm",
            prompt="时间",
            kind="time",
            options=[
                {"label": "08:00", "value": "08:00"},
                {"label": "09:00", "value": "09:00"},
                {"label": "✏️ 自定义", "value": "__custom__"},
            ],
            default="09:00",
            meta={"allow_back": False},
        )
        rows = self.renderer.render(step)
        self.assertEqual([len(row) for row in rows], [2, 1, 2])
        self.assertEqual(rows[1][0]["data"], {"s": "time_hhmm", "v": "__custom__"})
        self.assertEqual([b["label"] for b in rows[2]], ["默认", "取消"])
