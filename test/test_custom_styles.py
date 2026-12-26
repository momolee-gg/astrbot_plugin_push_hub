import base64
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from astrbot.api import web as web_api
from astrbot.api.star import Context
from astrbot_plugin_push_hub.hub.state import ensure_provider_data_dir
from astrbot_plugin_push_hub.main import PLUGIN_NAME, PushHubPlugin
from astrbot_plugin_push_hub.providers.oil_price import (
    OilPriceProvider,
    custom_styles,
    poster_html,
)
from astrbot_plugin_push_hub.providers.oil_price import params as oil_params


def _valid_template(extra: str = "") -> str:
    return (
        "<!DOCTYPE html><html><head><style>"
        ".row{display:flex}.price-value{font-weight:700}"
        "</style></head><body>"
        "<h1>{{title}}</h1><p>{{subtitle}}</p>"
        '<i class="k">{{style_key}}</i>'
        '<div class="rows">{{rows_html}}</div>'
        "<span>{{date_md}} {{trend_label}} {{window_short}} {{days_text}}</span>"
        + extra
        + "</body></html>"
    )


def _sample_data(**overrides):
    data = {
        "province": "江苏",
        "date": "2026-12-22",
        "fuels": [
            {
                "fuel": "92",
                "label": "92号汽油",
                "price": 7.99,
                "badge": "预测 ↓降约 0.24~0.26",
                "badge_kind": "down",
            },
            {
                "fuel": "95",
                "label": "95号汽油",
                "price": 8.49,
                "badge": "预测 ↓降约 0.25~0.28",
                "badge_kind": "down",
            },
        ],
        "forecast_text": "预计每吨下调约 300–330 元，以发改委公告为准",
        "show_forecast": True,
        "countdown": {
            "text_main": "江苏：距下次调价窗口（12月25日 24时）还有",
            "text_sub": "天",
            "days": 3,
        },
        "prediction": {
            "tier": "direction",
            "direction": "down",
            "in_window": True,
            "window_date": "2026-12-25",
            "per_ton_min": 300,
            "per_ton_max": 330,
            "per_liter": {"92": 0.24, "95": 0.25},
        },
    }
    data.update(overrides)
    return data


class CustomStylesStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.provider_dir = self.tmp.name
        self.tdir = custom_styles.custom_templates_dir(self.provider_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_list_get_overwrite_and_delete(self):
        with mock.patch.object(
            custom_styles,
            "_now_iso",
            side_effect=["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"],
        ):
            saved = custom_styles.save_style(
                self.provider_dir,
                name="我的日报",
                html=_valid_template("<b>v1</b>"),
                width=1080,
                height=1920,
                source_filename="C:/tmp/my.html",
            )
            self.assertEqual(saved["key"], custom_styles.compute_key("我的日报"))
            self.assertRegex(saved["key"], r"^custom_[a-z0-9_]+$")
            self.assertEqual(saved["width"], 1080)
            self.assertEqual(saved["height"], 1920)
            self.assertEqual(saved["source_filename"], "my.html")
            self.assertEqual(saved["created_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(saved["updated_at"], "2026-01-01T00:00:00Z")
            html_path = os.path.join(self.tdir, f"{saved['key']}.html")
            self.assertTrue(os.path.isfile(html_path))
            self.assertTrue(os.path.isfile(os.path.join(self.tdir, "index.json")))

            styles = custom_styles.list_styles(self.provider_dir)
            self.assertEqual(len(styles), 1)
            self.assertEqual(styles[0]["name"], "我的日报")
            self.assertEqual(styles[0]["key"], saved["key"])
            self.assertEqual(styles[0]["width"], 1080)
            self.assertEqual(styles[0]["height"], 1920)
            self.assertEqual(styles[0]["source_filename"], "my.html")
            self.assertEqual(styles[0]["updated_at"], "2026-01-01T00:00:00Z")

            found = custom_styles.get_style(self.provider_dir, "我的日报")
            self.assertIsNotNone(found)
            self.assertEqual(found["path"], html_path)
            self.assertIsNone(custom_styles.get_style(self.provider_dir, "不存在"))

            # 同名覆盖：保留 created_at，更新 updated_at，覆盖模板内容并清理预览缓存
            preview_file = custom_styles.preview_path(self.provider_dir, saved["key"])
            os.makedirs(os.path.dirname(preview_file), exist_ok=True)
            with open(preview_file, "wb") as fh:
                fh.write(b"old-preview")
            overwritten = custom_styles.save_style(
                self.provider_dir,
                name="我的日报",
                html=_valid_template("<b>v2</b>"),
                source_filename="my.html",
            )
            self.assertEqual(overwritten["key"], saved["key"])
            self.assertEqual(overwritten["created_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(overwritten["updated_at"], "2026-01-02T00:00:00Z")
            self.assertEqual(overwritten["width"], 1080)
            self.assertEqual(overwritten["height"], 1440)
            self.assertFalse(os.path.isfile(preview_file))
            with open(html_path, "r", encoding="utf-8") as fh:
                self.assertIn("<b>v2</b>", fh.read())
            self.assertEqual(len(custom_styles.list_styles(self.provider_dir)), 1)

        # 删除：清理 index / 模板 / 预览缓存；不存在返回 False
        preview_file = custom_styles.preview_path(self.provider_dir, saved["key"])
        os.makedirs(os.path.dirname(preview_file), exist_ok=True)
        with open(preview_file, "wb") as fh:
            fh.write(b"preview")
        self.assertTrue(custom_styles.delete_style(self.provider_dir, "我的日报"))
        self.assertFalse(os.path.isfile(html_path))
        self.assertFalse(os.path.isfile(preview_file))
        self.assertEqual(custom_styles.list_styles(self.provider_dir), [])
        self.assertIsNone(custom_styles.get_style(self.provider_dir, "我的日报"))
        self.assertFalse(custom_styles.delete_style(self.provider_dir, "我的日报"))
        with open(os.path.join(self.tdir, "index.json"), "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"styles": []})

    def test_save_rejects_invalid_name_and_dimensions(self):
        for name in ("红色促销", "red_promo", "手账种草", "国潮水墨风"):
            with self.assertRaises(custom_styles.CustomStyleError) as ctx:
                custom_styles.save_style(
                    self.provider_dir, name=name, html=_valid_template()
                )
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("内置", ctx.exception.message)
        for name in ("", "   ", "x" * 41):
            with self.assertRaises(custom_styles.CustomStyleError) as ctx:
                custom_styles.save_style(
                    self.provider_dir, name=name, html=_valid_template()
                )
            self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(custom_styles.CustomStyleError) as ctx:
            custom_styles.save_style(
                self.provider_dir,
                name="尺寸非法",
                html=_valid_template(),
                width=1000,
                height=1000,
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("画布尺寸", ctx.exception.message)
        for width, height in ((1080, 1440), (1080, 1920), (1080, 1080), (1440, 1080)):
            saved = custom_styles.save_style(
                self.provider_dir,
                name=f"合法尺寸{width}x{height}",
                html=_valid_template(),
                width=width,
                height=height,
            )
            self.assertEqual((saved["width"], saved["height"]), (width, height))
        self.assertEqual(len(custom_styles.list_styles(self.provider_dir)), 4)

    def test_save_rejects_oversized_and_empty_html(self):
        with self.assertRaises(custom_styles.CustomStyleError) as ctx:
            custom_styles.save_style(
                self.provider_dir,
                name="空模板",
                html="   ",
            )
        self.assertEqual(ctx.exception.status_code, 400)
        huge = "a" * (custom_styles.MAX_HTML_BYTES + 1)
        with self.assertRaises(custom_styles.CustomStyleError) as ctx:
            custom_styles.save_style(self.provider_dir, name="超大模板", html=huge)
        self.assertEqual(ctx.exception.status_code, 413)
        self.assertIn("512KB", ctx.exception.message)
        self.assertEqual(custom_styles.list_styles(self.provider_dir), [])

    def test_validate_rejects_forbidden_tags_and_scripts(self):
        snippets = (
            "<script>alert(1)</script>",
            '<iframe src="x"></iframe>',
            '<object data="x"></object>',
            '<embed src="x">',
            '<a href="javascript:alert(1)">x</a>',
        )
        for snippet in snippets:
            errors = custom_styles.validate_template_html(_valid_template(snippet))
            self.assertTrue(errors, snippet)
            self.assertTrue(any("不允许" in err for err in errors), (snippet, errors))
            with self.assertRaises(custom_styles.CustomStyleError) as ctx:
                custom_styles.save_style(
                    self.provider_dir, name="坏模板", html=_valid_template(snippet)
                )
            self.assertEqual(ctx.exception.status_code, 400)

    def test_validate_rejects_external_resources_but_allows_data_and_comments(self):
        snippets = (
            '<img src="https://example.com/a.png">',
            "<img src='http://example.com/b.png'>",
            '<link href="//cdn.example.com/a.css">',
            '<div style="background:url(https://example.com/bg.png)"></div>',
            '<div style="background:url(//example.com/bg.png)"></div>',
            '<style>@import "https://example.com/x.css";</style>',
            "<style>@import url(//example.com/x.css);</style>",
        )
        for snippet in snippets:
            errors = custom_styles.validate_template_html(_valid_template(snippet))
            self.assertTrue(errors, snippet)
            self.assertTrue(any("外部资源" in err for err in errors), (snippet, errors))

        allowed = (
            '<img src="data:image/png;base64,AAAA">',
            '<div style="background:url(data:image/png;base64,AAAA)"></div>',
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"></svg>',
            "<!-- https://example.com 注释里的链接可忽略 -->",
        )
        for snippet in allowed:
            self.assertEqual(
                custom_styles.validate_template_html(_valid_template(snippet)),
                [],
                snippet,
            )

    def test_validate_rejects_event_attrs_meta_refresh_and_escaped_urls(self):
        cases = (
            '<img src="data:image/png;base64,AAAA" onerror="alert(1)">',
            '<div onload="x"></div>',
            '<meta http-equiv="refresh" content="0;url=https://example.com">',
            '<img src="&#104;ttps://example.com/a.png">',
            '<img src="h&#116;tps://example.com/a.png">',
            '<div style="background:url(\\75 rl(https://example.com/bg.png))"></div>',
            '<a href="file:///etc/passwd">x</a>',
            '<img src="/local/a.png">',
            '<img src="relative/a.png">',
        )
        for snippet in cases:
            errors = custom_styles.validate_template_html(_valid_template(snippet))
            self.assertTrue(errors, snippet)
            with self.assertRaises(custom_styles.CustomStyleError):
                custom_styles.save_style(
                    self.provider_dir, name="坏模板", html=_valid_template(snippet)
                )

    def test_validate_comment_scanning_and_anchor_scheme(self):
        # 注释里的违禁标签不误报（注释被统一剥离后再扫描）
        commented = _valid_template("<!-- <script>alert(1)</script> -->")
        self.assertEqual(custom_styles.validate_template_html(commented), [])
        # 注释里的占位符不算有效占位符
        comment_only = "<html><body>{{title}}<!-- {{rows_html}} --></body></html>"
        errors = custom_styles.validate_template_html(comment_only)
        self.assertTrue(any("rows_html" in err for err in errors), errors)
        # 导航链接允许 https:，拒绝 http: 与相对路径
        ok_link = _valid_template('<a href="https://example.com">详情</a>')
        self.assertEqual(custom_styles.validate_template_html(ok_link), [])
        for bad in (
            '<a href="http://example.com">详情</a>',
            '<a href="relative/page.html">详情</a>',
        ):
            errors = custom_styles.validate_template_html(_valid_template(bad))
            self.assertTrue(any("外部资源" in err for err in errors), (bad, errors))

    def test_validate_requires_rows_html_and_known_placeholders(self):
        missing_rows = "<html><body>{{title}} {{province}}</body></html>"
        errors = custom_styles.validate_template_html(missing_rows)
        self.assertTrue(any("rows_html" in err for err in errors))
        with self.assertRaises(custom_styles.CustomStyleError) as ctx:
            custom_styles.save_style(self.provider_dir, name="缺行动态", html=missing_rows)
        self.assertIn("rows_html", ctx.exception.message)

        unknown = _valid_template("{{unknown_x}} {{ink_brand}}")
        errors = custom_styles.validate_template_html(unknown)
        self.assertTrue(any("不支持的占位符" in err for err in errors))
        joined = "".join(errors)
        self.assertIn("{{unknown_x}}", joined)
        self.assertIn("{{ink_brand}}", joined)
        with self.assertRaises(custom_styles.CustomStyleError) as ctx:
            custom_styles.save_style(self.provider_dir, name="未知占位符", html=unknown)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("unknown_x", ctx.exception.message)
        self.assertIn("ink_brand", ctx.exception.message)

    def test_all_supported_placeholders_validate(self):
        template = (
            "<html><body>"
            + "".join(
                "{{" + name + "}}"
                for name in sorted(poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS)
            )
            + "</body></html>"
        )
        self.assertIn("{{rows_html}}", template)
        self.assertEqual(custom_styles.validate_template_html(template), [])
        saved = custom_styles.save_style(self.provider_dir, name="全占位符", html=template)
        self.assertTrue(os.path.isfile(saved["path"]))

    def test_corrupted_index_degrades_safely(self):
        os.makedirs(self.tdir, exist_ok=True)
        index_path = os.path.join(self.tdir, "index.json")
        for payload in ("{broken json", "[]", '{"styles": "bad"}', "{}"):
            with open(index_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
            self.assertEqual(custom_styles.list_styles(self.provider_dir), [])
            self.assertIsNone(custom_styles.get_style(self.provider_dir, "任意"))
            self.assertFalse(custom_styles.delete_style(self.provider_dir, "任意"))
        saved = custom_styles.save_style(
            self.provider_dir, name="修复后模板", html=_valid_template()
        )
        self.assertEqual(len(custom_styles.list_styles(self.provider_dir)), 1)
        self.assertEqual(
            custom_styles.get_style(self.provider_dir, "修复后模板")["key"],
            saved["key"],
        )

    def test_style_count_limit_and_overwrite_allowed_at_limit(self):
        with mock.patch.object(custom_styles, "MAX_CUSTOM_STYLES", 2):
            custom_styles.save_style(
                self.provider_dir, name="风格一", html=_valid_template()
            )
            custom_styles.save_style(
                self.provider_dir, name="风格二", html=_valid_template()
            )
            with self.assertRaises(custom_styles.CustomStyleError) as ctx:
                custom_styles.save_style(
                    self.provider_dir, name="风格三", html=_valid_template()
                )
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("上限", ctx.exception.message)
            # 达到上限时同名覆盖仍允许
            custom_styles.save_style(
                self.provider_dir, name="风格一", html=_valid_template("<i>new</i>")
            )
            self.assertEqual(len(custom_styles.list_styles(self.provider_dir)), 2)

    def test_example_template_is_valid_and_self_contained(self):
        html = custom_styles.example_html()
        self.assertTrue(html)
        self.assertTrue(os.path.isfile(custom_styles.example_template_path()))
        self.assertIn("{{rows_html}}", html)
        self.assertEqual(custom_styles.validate_template_html(html), [])
        for name in re.findall(r"\{\{([A-Za-z0-9_]+)\}\}", html):
            self.assertIn(name, poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS)
        lowered = html.lower()
        self.assertNotIn("<script", lowered)
        self.assertNotIn("<iframe", lowered)
        self.assertNotIn("javascript:", lowered)
        for token in ("http://", "https://", "//"):
            self.assertNotIn(token, lowered)
        for cls in (
            ".row",
            ".fuel-label",
            ".price-wrap",
            ".now",
            ".price-value",
            ".price-unit",
            ".badge",
        ):
            self.assertIn(cls, html)
        saved = custom_styles.save_style(self.provider_dir, name="示例直传", html=html)
        self.assertTrue(os.path.isfile(saved["path"]))


class CustomStylePosterHtmlTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.provider_dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _save(self, name="我的模板", template=None, width=1080, height=1920):
        return custom_styles.save_style(
            self.provider_dir,
            name=name,
            html=template if template is not None else _valid_template(),
            width=width,
            height=height,
        )

    def test_resolve_custom_style(self):
        saved = self._save()
        resolved = poster_html.resolve_custom_style("我的模板", self.provider_dir)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["name"], "我的模板")
        self.assertEqual(resolved["key"], saved["key"])
        self.assertEqual(resolved["path"], saved["path"])
        self.assertEqual((resolved["width"], resolved["height"]), (1080, 1920))
        self.assertIsNone(poster_html.resolve_custom_style("红色促销", self.provider_dir))
        self.assertIsNone(poster_html.resolve_custom_style("不存在", self.provider_dir))
        self.assertIsNone(poster_html.resolve_custom_style("我的模板", ""))
        self.assertIsNone(poster_html.resolve_custom_style("", self.provider_dir))

    def test_build_poster_html_with_custom_template(self):
        saved = self._save(
            template=(
                "<html><body>"
                "<h1>{{title}}</h1><p>{{subtitle}}</p>"
                '<span class="key">{{style_key}}</span>'
                '<div class="rows">{{rows_html}}</div>'
                "<span>{{date_md}}|{{trend_kind}}|{{trend_label}}|{{per_ton_text}}|"
                "{{window_short}}|{{days_num}}|{{advice_headline}}|{{advice_body}}|"
                "{{forecast_text}}</span>"
                "</body></html>"
            )
        )
        data = _sample_data(province="<江苏>&")
        html = poster_html.build_poster_html(
            data,
            style_name="我的模板",
            date_str="2026-12-22",
            data_dir=self.provider_dir,
        )
        self.assertIn(saved["key"], html)
        self.assertIn("调价提醒", html)
        self.assertIn("&lt;江苏&gt;&amp;油价（12-22）", html)
        self.assertNotIn("<江苏>", html)
        self.assertIn('<div class="row" data-fuel="92">', html)
        self.assertIn("fuel-label", html)
        self.assertIn("price-wrap", html)
        self.assertIn("badge-down", html)
        self.assertIn("12月22日", html)
        self.assertIn("|down|", html)
        self.assertIn("预计下跌", html)
        self.assertIn("12月25日24时", html)
        self.assertIn("3", html)
        self.assertNotIn("{{", html)
        self.assertNotIn("}}", html)

    def test_build_custom_poster_html_replaces_all_supported_placeholders(self):
        template = (
            "<html><body>"
            + "".join(
                "{{" + name + "}}|"
                for name in sorted(poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS)
            )
            + "</body></html>"
        )
        html = poster_html.build_custom_poster_html(
            template,
            _sample_data(),
            style_key="custom_demo1234",
            style_name="我的模板",
            date_str="2026-12-22",
        )
        self.assertIn("custom_demo1234", html)
        self.assertIn("调价提醒", html)
        self.assertNotIn("{{", html)
        self.assertNotIn("}}", html)

    def test_custom_template_cd_bar_pct_and_advice_class(self):
        self.assertIn("cd_bar_pct", poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS)
        self.assertIn("advice_class", poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS)
        template = (
            '<html><body><div class="rows">{{rows_html}}</div>'
            '<i data-pct="{{cd_bar_pct}}" class="{{advice_class}}"></i>'
            "</body></html>"
        )
        with_advice = poster_html.build_custom_poster_html(
            template, _sample_data(), style_key="custom_demo1234", date_str="2026-12-22"
        )
        # 3 天 → 79；有预测建议 → has-advice
        self.assertIn('data-pct="79"', with_advice)
        self.assertIn('class="has-advice"', with_advice)
        no_advice = poster_html.build_custom_poster_html(
            template,
            _sample_data(prediction={}),
            style_key="custom_demo1234",
            date_str="2026-12-22",
        )
        self.assertIn('data-pct="79"', no_advice)
        self.assertIn('class="no-advice"', no_advice)
        no_days = poster_html.build_custom_poster_html(
            template,
            _sample_data(
                countdown={"text_main": "下次调价窗口待定", "text_sub": "", "days": None}
            ),
            style_key="custom_demo1234",
            date_str="2026-12-22",
        )
        # 无天数 → cd_bar_pct 为 0
        self.assertIn('data-pct="0"', no_days)
        self.assertIn('class="has-advice"', no_days)

    def test_sample_preview_data_uses_dynamic_today_dates(self):
        from datetime import date as _date
        from datetime import timedelta as _timedelta

        data = custom_styles.sample_preview_data()
        today = _date.today()
        self.assertEqual(data["date"], today.isoformat())
        self.assertEqual(
            data["prediction"]["window_date"],
            (today + _timedelta(days=3)).isoformat(),
        )
        history_dates = [item["date"] for item in data["history"]]
        self.assertEqual(
            len(history_dates), len(custom_styles.SAMPLE_PREVIEW_HISTORY_PRICES)
        )
        self.assertEqual(history_dates[-1], today.isoformat())
        self.assertEqual(
            history_dates[0], (today - _timedelta(days=len(history_dates) - 1)).isoformat()
        )

    def test_data_dir_empty_keeps_builtin_behavior(self):
        """无 data_dir / 未知风格 / 已下线旧风格：一律回退内置 oil_board。"""
        self._save(name="我的模板")
        builtin = poster_html.build_poster_html(
            _sample_data(), style_name="油价牌价", date_str="2026-12-22"
        )
        self.assertIn('<article class="poster"', builtin)
        self.assertNotIn("{{", builtin)
        # 旧风格名宽松回退内置模板
        legacy = poster_html.build_poster_html(
            _sample_data(), style_name="红色促销", date_str="2026-12-22"
        )
        self.assertEqual(legacy, builtin)
        custom_without_dir = poster_html.build_poster_html(
            _sample_data(), style_name="我的模板", date_str="2026-12-22"
        )
        self.assertEqual(custom_without_dir, builtin)
        unknown = poster_html.build_poster_html(
            _sample_data(),
            style_name="完全未知风格",
            date_str="2026-12-22",
            data_dir=self.provider_dir,
        )
        self.assertEqual(unknown, builtin)

    def test_custom_template_ignores_background_path(self):
        self._save(
            template=(
                '<html><body>{{rows_html}}<div id="flag">{{style_key}}</div></body></html>'
            )
        )
        bg_path = os.path.join(self.tmp.name, "bg.png")
        with open(bg_path, "wb") as fh:
            fh.write(b"fake-bg")
        html = poster_html.build_poster_html(
            _sample_data(),
            background_path=bg_path,
            style_name="我的模板",
            date_str="2026-12-22",
            data_dir=self.provider_dir,
        )
        self.assertNotIn("data:image/png", html)
        self.assertNotIn("has-bg", html)

    def test_poster_filename_uses_custom_size_and_template_digest(self):
        base = poster_html._poster_html_filename(
            _sample_data(),
            "custom_abc123",
            "",
            "2026-12-22",
            "江苏",
            size=(1080, 1920),
            template_digest="aaaa1111",
        )
        same = poster_html._poster_html_filename(
            _sample_data(),
            "custom_abc123",
            "",
            "2026-12-22",
            "江苏",
            size=(1080, 1920),
            template_digest="aaaa1111",
        )
        other_size = poster_html._poster_html_filename(
            _sample_data(),
            "custom_abc123",
            "",
            "2026-12-22",
            "江苏",
            size=(1080, 1440),
            template_digest="aaaa1111",
        )
        other_tpl = poster_html._poster_html_filename(
            _sample_data(),
            "custom_abc123",
            "",
            "2026-12-22",
            "江苏",
            size=(1080, 1920),
            template_digest="bbbb2222",
        )
        self.assertEqual(base, same)
        self.assertNotEqual(base, other_size)
        self.assertNotEqual(base, other_tpl)

    async def test_render_poster_html_custom_size_and_cache(self):
        saved = self._save(width=1080, height=1920)
        out_dir = os.path.join(self.tmp.name, "posters")
        captured = {}

        async def fake_render(
            html_text,
            out_path,
            *,
            width=1080,
            height=1440,
            scale=1,
            data_dir="",
            timeout=45.0,
        ):
            captured["html"] = html_text
            captured["width"] = width
            captured["height"] = height
            captured["data_dir"] = data_dir
            captured["out_path"] = out_path
            with open(out_path, "wb") as fh:
                fh.write(b"custom-png")
            return True

        with mock.patch(
            "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
            new=mock.AsyncMock(side_effect=fake_render),
        ) as render_mock:
            path = await poster_html.render_poster_html(
                _sample_data(),
                out_dir=out_dir,
                style_name="我的模板",
                date_str="2026-12-22",
                data_dir=self.provider_dir,
            )
        self.assertIsNotNone(path)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(captured["width"], 1080)
        self.assertEqual(captured["height"], 1920)
        self.assertEqual(captured["data_dir"], self.provider_dir)
        self.assertIn(saved["key"], captured["html"])
        self.assertIn("调价提醒", captured["html"])
        self.assertNotIn("{{", captured["html"])
        self.assertRegex(
            os.path.basename(path),
            r"^poster_html_2026-12-22_江苏_[0-9a-f]{8}\.png$",
        )
        render_mock.assert_awaited_once()

        # 复用缓存：不再次截图
        with mock.patch(
            "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
            new=mock.AsyncMock(side_effect=AssertionError("不应重复截图")),
        ):
            again = await poster_html.render_poster_html(
                _sample_data(),
                out_dir=out_dir,
                style_name="我的模板",
                date_str="2026-12-22",
                data_dir=self.provider_dir,
            )
        self.assertEqual(again, path)

    async def test_custom_render_ignores_background_and_changes_hash_on_template_update(
        self,
    ):
        self._save(width=1080, height=1440)
        bg_path = os.path.join(self.tmp.name, "bg.png")
        with open(bg_path, "wb") as fh:
            fh.write(b"fake-bg")

        async def write_png(html_text, out_path, **kwargs):
            with open(out_path, "wb") as fh:
                fh.write(b"png")
            return True

        with mock.patch(
            "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
            new=mock.AsyncMock(side_effect=write_png),
        ):
            path_no_bg = await poster_html.render_poster_html(
                _sample_data(),
                out_dir=os.path.join(self.tmp.name, "out1"),
                style_name="我的模板",
                date_str="2026-12-22",
                data_dir=self.provider_dir,
            )
            path_with_bg = await poster_html.render_poster_html(
                _sample_data(),
                background_path=bg_path,
                out_dir=os.path.join(self.tmp.name, "out2"),
                style_name="我的模板",
                date_str="2026-12-22",
                data_dir=self.provider_dir,
            )
        self.assertEqual(os.path.basename(path_no_bg), os.path.basename(path_with_bg))

        self._save(
            template=_valid_template("<span>changed</span>"), width=1080, height=1440
        )
        with mock.patch(
            "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
            new=mock.AsyncMock(side_effect=write_png),
        ):
            path_updated = await poster_html.render_poster_html(
                _sample_data(),
                out_dir=os.path.join(self.tmp.name, "out3"),
                style_name="我的模板",
                date_str="2026-12-22",
                data_dir=self.provider_dir,
            )
        self.assertNotEqual(os.path.basename(path_no_bg), os.path.basename(path_updated))

    async def test_render_unknown_without_custom_falls_back_to_oil_board(self):
        captured = {}

        async def fake_render(
            html_text,
            out_path,
            *,
            width=1080,
            height=1440,
            scale=1,
            data_dir="",
            timeout=45.0,
            full_page=False,
        ):
            captured["html"] = html_text
            captured["width"] = width
            captured["height"] = height
            captured["full_page"] = full_page
            with open(out_path, "wb") as fh:
                fh.write(b"png")
            return True

        with mock.patch(
            "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
            new=fake_render,
        ):
            path = await poster_html.render_poster_html(
                _sample_data(),
                out_dir=os.path.join(self.tmp.name, "out"),
                style_name="完全未知风格",
                date_str="2026-12-22",
                data_dir=self.provider_dir,
            )
        self.assertIsNotNone(path)
        self.assertIn('<article class="poster"', captured["html"])
        self.assertEqual(captured["width"], 750)
        self.assertEqual(captured["height"], 750)
        self.assertTrue(captured["full_page"])


class ProviderCustomStyleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.provider_dir = ensure_provider_data_dir(self.tmp.name, "oil_price")

    def tearDown(self):
        self.tmp.cleanup()

    def _make_provider(self, style_name):
        custom_styles.save_style(
            self.provider_dir,
            name=style_name,
            html=_valid_template(),
            width=1080,
            height=1920,
        )
        return OilPriceProvider()

    def _meta(self, style_name):
        return {
            "province": "江苏",
            "date": "2026-12-22",
            "fuels": ["92"],
            "forecast_enable": False,
            "poster_style": style_name,
        }

    def _config(self, style_name):
        return {
            "gen_styles": [
                {"name": style_name, "prompt": "自定义模板说明", "enabled": True}
            ],
            "gen_style_mode": "fixed",
        }

    async def test_custom_style_uses_html_template(self):
        """自定义模板：只走 HTML 模板 + Chromium，不查生图服务、不回退 Pillow。"""
        provider = self._make_provider("我的自定义")
        html_path = os.path.join(self.provider_dir, "posters", "custom-ok.png")
        os.makedirs(os.path.dirname(html_path), exist_ok=True)
        with open(html_path, "wb") as fh:
            fh.write(b"html-png")
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available",
                side_effect=AssertionError("重构后不应查询 AI 生图"),
            ) as available,
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(side_effect=AssertionError("重构后不应生图")),
            ) as generate,
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                new=mock.AsyncMock(return_value=html_path),
            ) as html_render,
        ):
            result = await provider._render_oil_poster(
                self._meta("我的自定义"),
                data_dir=self.provider_dir,
                config=self._config("我的自定义"),
                state=None,
            )
        self.assertEqual(result, html_path)
        html_render.assert_awaited_once()
        kwargs = html_render.call_args.kwargs
        self.assertEqual(kwargs["style_name"], "我的自定义")
        self.assertEqual(kwargs["data_dir"], self.provider_dir)
        self.assertIn(
            os.path.join("provider_data", "oil_price", "posters"), kwargs["out_dir"]
        )
        available.assert_not_called()
        generate.assert_not_awaited()

    async def test_custom_style_html_failure_returns_none(self):
        """HTML 渲染失败：不再有 Pillow 兜底，直接返回 None（调用方只发文字）。"""
        provider = self._make_provider("回退风格")
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                new=mock.AsyncMock(return_value=None),
            ) as html_render,
        ):
            result = await provider._render_oil_poster(
                self._meta("回退风格"),
                data_dir=self.provider_dir,
                config=self._config("回退风格"),
                state=None,
            )
        self.assertIsNone(result)
        html_render.assert_awaited_once()


class CustomStyleApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PUSH_HUB_TEST_DATA_ROOT"] = self.tmp.name
        self.config = {"hub": {}, "providers": {}}
        self.context = Context()
        self.plugin = PushHubPlugin(self.context, self.config)
        web_api.request.reset()
        self.provider_dir = ensure_provider_data_dir(self.plugin.data_dir, "oil_price")

    async def asyncTearDown(self):
        await self.plugin.terminate()
        web_api.request.reset()
        os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
        self.tmp.cleanup()

    @staticmethod
    def _json(resp):
        return json.loads(resp.body.decode("utf-8"))

    async def _upload(self, *, name="自定义风格", html=None, **extra):
        payload = {"name": name, "html": html if html is not None else _valid_template()}
        payload.update(extra)
        web_api.request._json_payload = payload
        return await self.plugin._web_oil_price_custom_style_upload()

    async def test_routes_registered(self):
        routes = {route for route, _method in self.context.web_routes}
        for suffix in (
            "oil-price/poster-style-defaults",
            "oil-price/custom-style/list",
            "oil-price/custom-style/upload",
            "oil-price/custom-style/delete",
            "oil-price/custom-style/example",
            "poster/oil_price/poster-preview",
            "poster/oil_price/poster-style-defaults",
            "poster/oil_price/custom-style/list",
            "poster/oil_price/custom-style/upload",
            "poster/oil_price/custom-style/delete",
            "poster/oil_price/custom-style/example",
        ):
            self.assertIn("/" + PLUGIN_NAME + "/" + suffix, routes)

    async def test_generic_poster_routes_serve_same_provider_data(self):
        legacy = self._json(await self.plugin._web_oil_price_poster_style_defaults())
        generic = self._json(await self.plugin._poster_style_defaults("oil_price"))
        self.assertTrue(generic["ok"])
        self.assertEqual(generic["styles"], legacy["styles"])
        self.assertEqual(generic["builtin_names"], legacy["builtin_names"])
        self.assertIn("油价牌价", generic["builtin_names"])
        self.assertIn("oil_board", generic["builtin_names"])
        # 已下线的旧风格名不再出现在内置风格表里
        for legacy_name in ("手账种草风", "红色促销", "red_promo"):
            self.assertNotIn(legacy_name, generic["builtin_names"])
        handler = self.plugin._poster_route_handler("_poster_style_defaults", "oil_price")
        resp = await handler()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp)["styles"], legacy["styles"])

    async def test_defaults_returns_deep_copied_single_style(self):
        resp = await self.plugin._web_oil_price_poster_style_defaults()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        styles = payload["styles"]
        # 唯一内置风格「油价牌价」
        self.assertEqual(len(styles), 1)
        for item in styles:
            self.assertIn("name", item)
            self.assertIn("prompt", item)
            self.assertIn("enabled", item)
        names = [item["name"] for item in styles]
        self.assertEqual(
            names,
            [item["name"] for item in oil_params.DEFAULT_GEN_STYLES],
        )
        styles[0]["name"] = "被修改"
        self.assertNotEqual(oil_params.DEFAULT_GEN_STYLES[0]["name"], "被修改")

    async def test_upload_list_delete_and_example_handlers(self):
        resp = await self.plugin._web_oil_price_custom_style_example()
        self.assertEqual(resp.status_code, 200)
        example_payload = self._json(resp)
        self.assertTrue(example_payload["ok"])
        example_html = example_payload["html"]
        self.assertIn("{{rows_html}}", example_html)
        self.assertEqual(custom_styles.validate_template_html(example_html), [])

        resp = await self._upload(
            name="页面风格",
            html=example_html,
            width=1080,
            height=1920,
            source_filename="page.html",
        )
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        style = payload["style"]
        self.assertEqual(style["name"], "页面风格")
        self.assertEqual(style["key"], custom_styles.compute_key("页面风格"))
        self.assertEqual(style["width"], 1080)
        self.assertEqual(style["height"], 1920)
        self.assertEqual(style["source_filename"], "page.html")
        self.assertTrue(style["updated_at"])
        self.assertEqual(payload["warnings"], [])

        resp = await self.plugin._web_oil_price_custom_style_list()
        self.assertEqual(resp.status_code, 200)
        listed = self._json(resp)
        self.assertTrue(listed["ok"])
        self.assertEqual([item["name"] for item in listed["styles"]], ["页面风格"])
        self.assertEqual(listed["styles"][0]["key"], style["key"])

        # 同名覆盖
        resp = await self._upload(name="页面风格", html=_valid_template("<b>v2</b>"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self._json(resp)["style"]), 6)

        # 删除
        web_api.request._json_payload = {"name": "页面风格"}
        resp = await self.plugin._web_oil_price_custom_style_delete()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self._json(resp)["ok"])
        resp = await self.plugin._web_oil_price_custom_style_list()
        self.assertEqual(self._json(resp)["styles"], [])

        # 删除不存在 → 404
        web_api.request._json_payload = {"name": "页面风格"}
        resp = await self.plugin._web_oil_price_custom_style_delete()
        self.assertEqual(resp.status_code, 404)
        self.assertIn("不存在", self._json(resp)["error"])

        # 缺少名称 → 400
        web_api.request._json_payload = {}
        resp = await self.plugin._web_oil_price_custom_style_delete()
        self.assertEqual(resp.status_code, 400)

    async def test_upload_error_mapping(self):
        web_api.request._json_payload = ["not-a-dict"]
        resp = await self.plugin._web_oil_price_custom_style_upload()
        self.assertEqual(resp.status_code, 400)

        # 内置风格名冲突
        resp = await self._upload(name="红色促销")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("内置", self._json(resp)["error"])

        # 超大文件 → 413
        resp = await self._upload(
            name="超大", html="a" * (custom_styles.MAX_HTML_BYTES + 1)
        )
        self.assertEqual(resp.status_code, 413)

        # 脚本 / 外链 / 占位符 / 尺寸 非法 → 400
        cases = (
            {"name": "脚本", "html": _valid_template("<script>alert(1)</script>")},
            {"name": "外链", "html": _valid_template('<img src="https://x/y.png">')},
            {"name": "缺行", "html": "<html><body>{{title}}</body></html>"},
            {"name": "未知", "html": _valid_template("{{nope}}")},
            {"name": "尺寸", "html": _valid_template(), "width": 1000, "height": 1000},
        )
        for case in cases:
            web_api.request._json_payload = case
            resp = await self.plugin._web_oil_price_custom_style_upload()
            self.assertEqual(resp.status_code, 400, case["name"])
            self.assertIn("error", self._json(resp))

        # 未写入任何坏数据
        resp = await self.plugin._web_oil_price_custom_style_list()
        self.assertEqual(self._json(resp)["styles"], [])

    async def test_custom_preview_not_found_and_engine_not_ready(self):
        web_api.request.query = {"style": "不存在的模板"}
        resp = await self.plugin._web_oil_price_poster_preview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "暂无预览")
        self.assertEqual(payload["style"], "")

        saved = custom_styles.save_style(
            self.provider_dir,
            name="预览模板",
            html=_valid_template(),
            width=1080,
            height=1920,
        )
        web_api.request.query = {"style": "预览模板"}
        with mock.patch(
            "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
            return_value=False,
        ):
            resp = await self.plugin._web_oil_price_poster_preview()
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "安装渲染引擎后可生成预览")
        self.assertEqual(payload["style"], saved["key"])

    async def test_custom_preview_generates_cache_and_reuses(self):
        saved = custom_styles.save_style(
            self.provider_dir,
            name="预览模板",
            html=_valid_template(),
            width=1080,
            height=1920,
        )
        png_bytes = b"\x89PNG\r\n\x1a\n-custom-preview"
        captured = {}

        async def fake_render(
            html_text,
            out_path,
            *,
            width=1080,
            height=1440,
            scale=1,
            data_dir="",
            timeout=45.0,
        ):
            captured["html"] = html_text
            captured["out_path"] = out_path
            captured["width"] = width
            captured["height"] = height
            captured["data_dir"] = data_dir
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with open(out_path, "wb") as fh:
                fh.write(png_bytes)
            return True

        preview_file = custom_styles.preview_path(self.provider_dir, saved["key"])
        web_api.request.query = {"style": "预览模板"}
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=fake_render),
            ) as render_mock,
        ):
            resp = await self.plugin._web_oil_price_poster_preview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["style"], saved["key"])
        self.assertEqual(
            payload["data_uri"],
            "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii"),
        )
        render_mock.assert_awaited_once()
        self.assertEqual(captured["width"], 1080)
        self.assertEqual(captured["height"], 1920)
        self.assertEqual(captured["data_dir"], self.provider_dir)
        self.assertEqual(captured["out_path"], preview_file)
        self.assertIn(saved["key"], captured["html"])
        self.assertNotIn("{{", captured["html"])
        self.assertTrue(os.path.isfile(preview_file))
        self.assertIn(os.path.join("custom_templates", "previews"), preview_file)

        # 二次请求复用缓存，不再截图
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=AssertionError("应复用预览缓存")),
            ),
        ):
            resp2 = await self.plugin._web_oil_price_poster_preview()
        payload2 = self._json(resp2)
        self.assertTrue(payload2["ok"])
        self.assertEqual(payload2["data_uri"], payload["data_uri"])

    async def test_custom_preview_render_failure_returns_ok_false(self):
        saved = custom_styles.save_style(
            self.provider_dir,
            name="失败模板",
            html=_valid_template(),
        )
        web_api.request.query = {"style": "失败模板"}
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(return_value=False),
            ),
        ):
            resp = await self.plugin._web_oil_price_poster_preview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "预览生成失败")
        self.assertEqual(payload["style"], saved["key"])

        # 渲染抛出异常同样返回 ok=False 且保留模板 key
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.engine_ready",
                return_value=True,
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=RuntimeError("render boom")),
            ),
        ):
            resp = await self.plugin._web_oil_price_poster_preview()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "预览生成失败")
        self.assertEqual(payload["style"], saved["key"])

    async def test_preview_rejects_invalid_style_and_traversal(self):
        # 入口护栏与平台无关的非法 / 穿越输入：必须直接拒绝且不进入自定义模板查找
        guard_cases = (
            "",
            "   ",
            "x" * 65,
            "../../etc/passwd",
            "a/b",
            "..\\..\\etc\\passwd",
            "红色\n促销",
        )
        with mock.patch(
            "astrbot_plugin_push_hub.main.PushHubPlugin._custom_style_preview_payload"
        ) as custom_mock:
            for bad in guard_cases:
                web_api.request.query = {"style": bad}
                resp = await self.plugin._web_oil_price_poster_preview()
                payload = self._json(resp)
                self.assertFalse(payload["ok"], bad)
                self.assertEqual(payload["style"], "", bad)
                self.assertEqual(payload["error"], "暂无预览", bad)
            custom_mock.assert_not_called()

        # "a\\b" 在 Windows 是路径分隔符（入口直接拒绝）；在 POSIX 不算 os.sep，
        # 会落到自定义模板查找并返回同样结果，两种环境都走真实实现验证一致。
        web_api.request.query = {"style": "a\\b"}
        resp = await self.plugin._web_oil_price_poster_preview()
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["style"], "")
        self.assertEqual(payload["error"], "暂无预览")
