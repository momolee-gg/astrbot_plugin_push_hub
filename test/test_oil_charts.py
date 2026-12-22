import importlib.util
import os
import tempfile
import unittest

from astrbot_plugin_push_hub.providers.oil_price import charts
from astrbot_plugin_push_hub.providers.oil_price.params import (
    DEFAULT_GEN_STYLES,
    POSTER_BASE_TEMPLATE,
    STYLE_POOL,
)

HAS_PILLOW = importlib.util.find_spec("PIL") is not None


def make_history():
    return [
        {"date": "2026-12-01", "fuels": {"92": {"price": 7.99}}},
        {"date": "2026-12-10", "fuels": {"92": {"price": 7.85}}},
        {"date": "2026-12-20", "fuels": {"92": {"price": 7.65}}},
        {"date": "2026-11-30", "fuels": {"92": {"price": 8.1}}},
        {"date": "2026-12-11", "fuels": {"95": {"price": 8.49}}},
    ]


class MonthlyChartTest(unittest.TestCase):
    def test_chart_requires_at_least_two_points(self):
        self.assertIsNone(charts.render_monthly_chart([], "江苏", "2026-12"))
        self.assertIsNone(
            charts.render_monthly_chart(
                [{"date": "2026-12-01", "fuels": {"92": {"price": 7.99}}}],
                "江苏",
                "2026-12",
            )
        )
        self.assertIsNone(charts.render_monthly_chart(make_history(), "江苏", "2026-10"))
        self.assertIsNone(
            charts.render_monthly_chart(
                [
                    {"date": "2026-12-01", "fuels": {"92": {"price": 7.99}}},
                    {"date": "2026-12-02", "fuels": {"92": {"price": "bad"}}},
                ],
                "江苏",
                "2026-12",
            )
        )

    @unittest.skipUnless(HAS_PILLOW, "Pillow 未安装，图表按约定降级 None")
    def test_chart_saved_to_out_dir_when_pillow_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = charts.render_monthly_chart(
                make_history(), "江苏", "2026-12", fuel="92", out_dir=tmp
            )
            self.assertIsNotNone(path)
            self.assertTrue(os.path.isfile(path))
            self.assertTrue(path.endswith(".png"))
            self.assertEqual(os.path.dirname(path), tmp)
            self.assertGreater(os.path.getsize(path), 0)

    @unittest.skipUnless(HAS_PILLOW, "Pillow 未安装")
    def test_chart_default_out_dir_temp(self):
        path = charts.render_monthly_chart(make_history(), "江苏", "2026-12")
        self.assertIsNotNone(path)
        self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))
        self.assertTrue(os.path.isfile(path))

    @unittest.skipIf(HAS_PILLOW, "Pillow 已安装")
    def test_chart_returns_none_without_pillow(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(
                charts.render_monthly_chart(make_history(), "江苏", "2026-12", out_dir=tmp)
            )


def make_style(name, prompt=None, enabled=True):
    return {"name": name, "prompt": prompt or "纯风格描述", "enabled": enabled}


class PosterPromptTest(unittest.TestCase):
    def test_base_template_assembly_and_placeholders(self):
        fields = {
            "date": "2026-12-22",
            "weekday": "星期二",
            "province": "江苏",
            "title": "江苏油价播报",
            "content": "🛢️ 江苏油价（12-22）\n92 号汽油：7.99 元/升",
            "price_rows": "92 号汽油：7.99 元/升",
            "change_rows": "92 号汽油较上次↓降 0.24 元",
            "forecast": "预计每吨下调约 315 元",
            "countdown": "距下次调价窗口还有 2 天",
            "notice": "以发改委公告为准",
        }
        prompt, style = charts.render_poster_prompt(
            styles=[
                {
                    "name": "清爽蓝",
                    "prompt": "蓝白配色、白色圆角卡片 {province}",
                    "enabled": True,
                }
            ],
            style_mode="fixed",
            last_style="",
            fields=fields,
        )
        self.assertEqual(style, "清爽蓝")
        self.assertIn(
            "根据下面的逐行内容，画一张竖版油价信息海报（江苏，2026-12-22）", prompt
        )
        self.assertIn("整体风格：清爽蓝：蓝白配色、白色圆角卡片 江苏", prompt)
        self.assertIn("适合手机竖屏查看", prompt)
        self.assertIn(fields["content"], prompt)
        self.assertEqual(prompt.count(fields["content"]), 1)
        for key in ("content", "province", "date", "style_prompt", "style"):
            self.assertNotIn("{" + key + "}", prompt)
        # 未知占位符原样保留
        prompt_unknown, _ = charts.render_poster_prompt(
            styles=[{"name": "甲", "prompt": "风格 {unknown}", "enabled": True}],
            style_mode="fixed",
            last_style="",
            fields=fields,
        )
        self.assertIn("{unknown}", prompt_unknown)
        self.assertIn(fields["content"], prompt_unknown)

    def test_legacy_style_prompt_content_placeholder_stripped(self):
        fields = {
            "date": "2026-12-22",
            "province": "江苏",
            "content": "正文原文唯一",
        }
        prompt, style = charts.render_poster_prompt(
            styles=[
                {
                    "name": "旧风格",
                    "prompt": "红色背景 {content} 金色标题；正文 {content}",
                    "enabled": True,
                }
            ],
            style_mode="fixed",
            last_style="",
            fields=fields,
        )
        self.assertEqual(style, "旧风格")
        self.assertEqual(prompt.count("正文原文唯一"), 1)
        self.assertNotIn("{content}", prompt)
        self.assertIn("整体风格：旧风格：红色背景", prompt)
        self.assertIn("金色标题", prompt)

    def test_default_styles_pure_descriptions_and_fallback(self):
        for item in DEFAULT_GEN_STYLES:
            self.assertNotIn("{content}", item["prompt"])
            self.assertNotIn("{", item["prompt"])
            self.assertNotIn("}", item["prompt"])
            self.assertNotIn("逐行照抄", item["prompt"])
        self.assertIn("{style_prompt}", POSTER_BASE_TEMPLATE)
        self.assertIn("{content}", POSTER_BASE_TEMPLATE)
        self.assertEqual(POSTER_BASE_TEMPLATE.count("{content}"), 1)
        fields = {
            "date": "2026-12-22",
            "weekday": "星期二",
            "province": "江苏",
            "title": "江苏油价播报",
            "price_rows": "92 号汽油：7.99 元/升",
            "change_rows": "暂无涨跌信息",
            "forecast": "暂无调价预测",
            "countdown": "暂无调价倒计时",
            "notice": "以发改委公告为准",
            "content": "🛢️ 江苏油价（12-22）\n92 号汽油：7.99 元/升",
        }
        prompt, style = charts.render_poster_prompt(
            styles=[],
            style_mode="rotate",
            last_style="",
            fields=fields,
        )
        self.assertIn(style, STYLE_POOL)
        self.assertEqual(style, DEFAULT_GEN_STYLES[0]["name"])
        self.assertTrue(
            prompt.startswith(
                "根据下面的逐行内容，画一张竖版油价信息海报（江苏，2026-12-22）"
            )
        )
        self.assertIn(f"整体风格：{style}：{DEFAULT_GEN_STYLES[0]['prompt']}", prompt)
        self.assertIn("92 号汽油：7.99 元/升", prompt)
        self.assertNotIn("{content}", prompt)
        self.assertNotIn("{style}", prompt)
        self.assertNotIn("{style_prompt}", prompt)
        self.assertNotEqual(prompt, DEFAULT_GEN_STYLES[0]["prompt"])

    def test_base_template_requires_unit_on_same_line(self):
        self.assertIn("排版硬性要求", POSTER_BASE_TEMPLATE)
        self.assertIn("同一行", POSTER_BASE_TEMPLATE)
        self.assertIn("元/升", POSTER_BASE_TEMPLATE)
        self.assertIn("严禁把「元/升」换行", POSTER_BASE_TEMPLATE)

    def test_style_object_prompt_binding_and_enabled_switch(self):
        styles = [
            {"name": "甲", "prompt": "甲风格描述", "enabled": True},
            {"name": "乙", "prompt": "乙风格描述", "enabled": True},
            {"name": "丙", "prompt": "丙风格描述", "enabled": False},
        ]
        fields = {"province": "江苏", "content": "正文"}
        prompt, style = charts.render_poster_prompt(
            styles=styles, style_mode="fixed", last_style="乙", fields=fields
        )
        self.assertEqual(style, "甲")
        self.assertIn("整体风格：甲：甲风格描述", prompt)
        self.assertNotIn("乙风格描述", prompt)
        self.assertIn("正文", prompt)
        prompt, style = charts.render_poster_prompt(
            styles=styles, style_mode="rotate", last_style="甲", fields=fields
        )
        self.assertEqual(style, "乙")
        self.assertIn("整体风格：乙：乙风格描述", prompt)
        self.assertNotIn("甲风格描述", prompt)
        # 丙 已禁用，乙 之后轮换回 甲
        prompt, style = charts.render_poster_prompt(
            styles=styles, style_mode="rotate", last_style="乙", fields=fields
        )
        self.assertEqual(style, "甲")

    def test_invalid_styles_dropped_and_duplicate_name_first_wins(self):
        fields = {"province": "江苏", "content": "正文"}
        prompt, style = charts.render_poster_prompt(
            styles=[
                {"name": "甲", "prompt": "第一份风格"},
                {"name": "甲", "prompt": "第二份风格"},
                {"name": "缺提示词", "prompt": ""},
                "字符串风格",
                {"prompt": "缺名称"},
            ],
            style_mode="fixed",
            last_style="",
            fields=fields,
        )
        self.assertEqual(style, "甲")
        self.assertIn("整体风格：甲：第一份风格", prompt)
        self.assertNotIn("第二份风格", prompt)
        # 全部无效时回退内置风格
        prompt2, style2 = charts.render_poster_prompt(
            styles=[{"name": "丙", "prompt": "丙风格描述", "enabled": False}],
            style_mode="fixed",
            last_style="",
            fields=fields,
        )
        self.assertIn(style2, STYLE_POOL)
        self.assertIn("江苏", prompt2)
        self.assertIn("正文", prompt2)
        self.assertTrue(prompt2.startswith("根据下面的逐行内容"))

    def test_style_rotate_and_fixed(self):
        fields = {"province": "江苏", "content": "正文"}
        styles = [make_style(name) for name in ("A", "B", "C")]
        _, style = charts.render_poster_prompt(
            styles=styles,
            style_mode="rotate",
            last_style="A",
            fields=fields,
        )
        self.assertEqual(style, "B")
        _, style = charts.render_poster_prompt(
            styles=styles,
            style_mode="rotate",
            last_style="C",
            fields=fields,
        )
        self.assertEqual(style, "A")
        _, style = charts.render_poster_prompt(
            styles=styles,
            style_mode="rotate",
            last_style="not-in-pool",
            fields=fields,
        )
        self.assertEqual(style, "A")
        _, style = charts.render_poster_prompt(
            styles=[make_style("Only")],
            style_mode="rotate",
            last_style="Only",
            fields=fields,
        )
        self.assertEqual(style, "Only")
        _, style = charts.render_poster_prompt(
            styles=[make_style("A"), make_style("B")],
            style_mode="fixed",
            last_style="B",
            fields=fields,
        )
        self.assertEqual(style, "A")


if __name__ == "__main__":
    unittest.main()
