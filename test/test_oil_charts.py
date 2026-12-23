import importlib.util
import os
import tempfile
import unittest

from astrbot_plugin_push_hub.providers.oil_price import charts
from astrbot_plugin_push_hub.providers.oil_price.params import DEFAULT_GEN_STYLES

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


class StylePoolTest(unittest.TestCase):
    def test_default_styles_pure_descriptions(self):
        for item in DEFAULT_GEN_STYLES:
            self.assertNotIn("{content}", item["prompt"])
            self.assertNotIn("{", item["prompt"])
            self.assertNotIn("}", item["prompt"])
            self.assertNotIn("逐行照抄", item["prompt"])

    def test_normalize_styles_filters_invalid_and_duplicates(self):
        out = charts._normalize_styles(
            [
                {"name": "甲", "prompt": "第一份风格"},
                {"name": "甲", "prompt": "第二份风格"},
                {"name": "缺提示词", "prompt": ""},
                "字符串风格",
                {"prompt": "缺名称"},
                {"name": "乙", "prompt": "启用", "enabled": True},
                {"name": "丙", "prompt": "禁用", "enabled": False},
            ]
        )
        self.assertEqual([item["name"] for item in out], ["甲", "乙"])
        self.assertEqual(charts._normalize_styles(None), [])
        self.assertEqual(
            charts._normalize_styles([{"name": "丙", "prompt": "禁用", "enabled": False}]),
            [],
        )

    def test_pick_style_rotate_and_fixed(self):
        pool = [
            {"name": "A", "prompt": "a", "enabled": True},
            {"name": "B", "prompt": "b", "enabled": True},
            {"name": "C", "prompt": "c", "enabled": True},
        ]
        self.assertEqual(charts._pick_style(pool, "fixed", "B")["name"], "A")
        self.assertEqual(charts._pick_style(pool, "rotate", "A")["name"], "B")
        self.assertEqual(charts._pick_style(pool, "rotate", "C")["name"], "A")
        self.assertEqual(charts._pick_style(pool, "rotate", "not-in-pool")["name"], "A")
        self.assertEqual(charts._pick_style(pool[:1], "rotate", "A")["name"], "A")
        self.assertEqual(charts._pick_style([], "rotate", "")["name"], "")


if __name__ == "__main__":
    unittest.main()
