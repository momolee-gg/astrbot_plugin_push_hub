import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

from astrbot_plugin_push_hub.hub import htmlshot
from astrbot_plugin_push_hub.providers.oil_price import poster, poster_html

OLD_STYLE_KEYS = (
    ("红色促销", "red_promo"),
    ("晴空卡通", "sky_cartoon"),
    ("米白简约", "cream_minimal"),
    ("暖彩水彩", "warm_watercolor"),
    ("深蓝夜色", "deep_night"),
)

NEW_STYLE_KEYS = (
    ("手账种草风", "planner_journal"),
    ("汽车杂志风", "auto_magazine"),
    ("民生提醒风", "livelihood_notice"),
    ("通勤插画风格", "commute_illustration"),
    ("国潮水墨风", "ink_guochao"),
)

STYLE_KEYS = OLD_STYLE_KEYS + NEW_STYLE_KEYS

REQUIRED_PLACEHOLDERS = (
    "{{style_key}}",
    "{{bg_class}}",
    "{{bg_layer_style}}",
    "{{row_count}}",
    "{{title}}",
    "{{province}}",
    "{{subtitle}}",
    "{{trend_kind}}",
    "{{trend_label}}",
    "{{trend_arrow}}",
    "{{trend_svg}}",
    "{{rows_html}}",
    "{{forecast_text}}",
    "{{forecast_class}}",
    "{{cd_line1}}",
    "{{cd_line2}}",
    "{{cd_days}}",
    "{{cd_unit}}",
    "{{cd_has_days}}",
    "{{cd_bar_pct}}",
    "{{advice_class}}",
    "{{advice_headline}}",
    "{{advice_body}}",
    "{{advice_saving_summary}}",
    "{{advice_tags_html}}",
)

HISTORY = [
    {"date": "2026-12-08", "price": 7.72},
    {"date": "2026-12-09", "price": 7.78},
    {"date": "2026-12-10", "price": 7.84},
    {"date": "2026-12-11", "price": 7.81},
    {"date": "2026-12-12", "price": 7.90},
    {"date": "2026-12-13", "price": 7.96},
    {"date": "2026-12-14", "price": 7.99},
]


def _fuel(fuel="92", label=None, price=7.99, badge="预测 ↓降约 0.24", badge_kind="down"):
    return {
        "fuel": fuel,
        "label": label if label is not None else f"{fuel}号汽油",
        "price": price,
        "badge": badge,
        "badge_kind": badge_kind,
    }


def _sample_poster_data(**overrides):
    data = {
        "province": "江苏",
        "date": "2026-12-22",
        "fuels": [
            _fuel("92", "92号汽油", 7.99, "预测 ↓降约 0.24~0.26", "down"),
            _fuel("95", "95号汽油", 8.49, "预测 ↓降约 0.25~0.28", "down"),
        ],
        "forecast_text": "预计每吨下调约 300–330 元，以发改委公告为准",
        "countdown": {
            "text_main": "江苏：距下次调价窗口（12月24日 24时）还有",
            "text_sub": "天",
            "days": 2,
        },
        "show_forecast": True,
    }
    data.update(overrides)
    return data


class BuildPosterHtmlTest(unittest.TestCase):
    def test_five_templates_build_complete_html(self):
        for style, key in OLD_STYLE_KEYS:
            data = _sample_poster_data(history=HISTORY)
            html = poster_html.build_poster_html(
                data, style_name=style, date_str="2026-12-22"
            )
            self.assertIn("<!DOCTYPE html>", html)
            self.assertIn("width: 1080px", html)
            self.assertIn("height: 1440px", html)
            self.assertIn("<style>", html)
            self.assertIn(
                f'<body class="no-bg {key} rows-2 trend-down has-days no-advice">', html
            )
            self.assertIn("调价提醒", html)
            self.assertIn("江苏油价（12-22）", html)
            self.assertIn(">7.99<", html)
            self.assertIn(">8.49<", html)
            self.assertIn("badge-down", html)
            self.assertIn("预测 ↓降约 0.24~0.26", html)
            self.assertIn("预计每吨下调约 300–330 元", html)
            self.assertIn("江苏：距下次调价窗口", html)
            self.assertIn("（12月24日 24时）还有", html)
            self.assertIn("trend-svg", html)
            self.assertIn('viewBox="0 0 300 90"', html)
            self.assertNotIn("{{theme_css}}", html)
            self.assertNotIn("{{", html)
            self.assertNotIn("}}", html)

    def test_templates_are_self_contained_files(self):
        expected_keys = tuple(key for _, key in STYLE_KEYS)
        self.assertEqual(tuple(poster_html._TEMPLATE_FILES.keys()), expected_keys)
        self.assertFalse(hasattr(poster_html, "_THEMES_DIR"))
        self.assertFalse(hasattr(poster_html, "_THEME_FILES"))
        tpl_dir = poster_html._TEMPLATE_DIR
        self.assertFalse(os.path.exists(os.path.join(tpl_dir, "base.html")))
        self.assertFalse(os.path.exists(os.path.join(tpl_dir, "themes")))
        old_keys = tuple(key for _, key in OLD_STYLE_KEYS)
        new_keys = tuple(key for _, key in NEW_STYLE_KEYS)
        for key in old_keys + new_keys:
            path = os.path.join(tpl_dir, poster_html._TEMPLATE_FILES[key])
            self.assertTrue(os.path.isfile(path), path)
            with open(path, "r", encoding="utf-8") as handle:
                tpl = handle.read()
            self.assertIn("<!DOCTYPE html>", tpl)
            self.assertIn("<style>", tpl)
            self.assertIn("</style>", tpl)
            self.assertNotIn("{{theme_css}}", tpl)
            self.assertNotIn("{{forecast_html}}", tpl)
            self.assertNotIn("{{countdown_html}}", tpl)
            if key in old_keys:
                self.assertIn(
                    'class="{{bg_class}} {{style_key}} rows-{{row_count}} trend-{{trend_kind}} {{cd_has_days}} {{advice_class}}"',
                    tpl,
                )
                for placeholder in REQUIRED_PLACEHOLDERS:
                    self.assertIn(placeholder, tpl, f"{key} 缺少 {placeholder}")
            else:
                self.assertNotIn("<link", tpl)
                self.assertNotIn("http://", tpl)
                self.assertNotIn("https://", tpl)
                for forbidden in ("上海", "沪上", "SHANGHAI", "ZCOOL", "Ma Shan Zheng"):
                    self.assertNotIn(forbidden, tpl, f"{key} 含写死内容 {forbidden}")
        # 共享图标占位符仍由 poster_html 提供，至少被部分模板使用
        self.assertIn("<svg", poster_html.BOLT_SVG)
        self.assertIn("<svg", poster_html.CALENDAR_SVG)
        self.assertTrue(poster_html._template_digest("red_promo"))
        self.assertNotEqual(
            poster_html._template_digest("red_promo"),
            poster_html._template_digest("deep_night"),
        )
        self.assertEqual(poster_html.TEMPLATE_SIZES["red_promo"], (1080, 1440))
        self.assertEqual(poster_html.TEMPLATE_SIZES["deep_night"], (1080, 1440))
        for _, key in NEW_STYLE_KEYS:
            self.assertEqual(poster_html.TEMPLATE_SIZES[key], (1080, 1920))
            self.assertFalse(poster.style_supports_ai_background(key))
            self.assertTrue(poster_html._template_digest(key))

    def test_rows_fragment_contract_and_fuel_classes(self):
        fuels = [
            _fuel("92", "92号汽油", 7.9, "预测 ↓降约 0.24", "down"),
            _fuel("95", "95号汽油", 8, "持平", "flat"),
            _fuel("98", "98号汽油", 9.29, "涨价", "up"),
            _fuel("0", "0号柴油", 7.65, "公告", "official"),
        ]
        html = poster_html.build_poster_html(
            _sample_poster_data(fuels=fuels), style_name="红色促销"
        )
        self.assertIn("rows-4", html)
        self.assertEqual(html.count('<div class="row"'), 4)
        expected_row = (
            '<div class="row" data-fuel="92">'
            '<div class="fuel-label fuel-92">92号汽油</div>'
            '<div class="price-wrap"><span class="now">现价</span>'
            '<span class="price-value">7.90</span>'
            '<span class="price-unit">元/升</span></div>'
            '<div class="badge badge-down">预测 ↓降约 0.24</div>'
            "</div>"
        )
        self.assertIn(expected_row, html)
        self.assertIn(">8.00<", html)
        for fuel in ("92", "95", "98", "0"):
            self.assertIn(f"fuel-label fuel-{fuel}", html)
        for kind in ("flat", "up", "official"):
            self.assertIn(f"badge-{kind}", html)

    def test_unknown_fuel_falls_back_to_other_class(self):
        html = poster_html.build_poster_html(
            _sample_poster_data(
                fuels=[_fuel("-10", "-10号柴油", 8.1, "预测 ↓降约 0.1", "down")]
            ),
            style_name="晴空卡通",
        )
        self.assertIn('data-fuel="-10"', html)
        self.assertIn("fuel-label fuel-other", html)
        self.assertIn("rows-1", html)

    def test_dynamic_text_is_html_escaped(self):
        data = _sample_poster_data(
            province="<江苏&\"'>",
            forecast_text='<b>预测&"x"</b>',
            fuels=[
                {
                    "fuel": "92",
                    "label": '<92&">',
                    "price": 7.99,
                    "badge": '<img src=x onerror="1">&',
                    "badge_kind": 'down" onclick="x',
                }
            ],
            countdown={
                "text_main": '<省>&"（12月24日 24时）还有',
                "text_sub": "天",
                "days": 2,
            },
        )
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(data, style_name=style)
            self.assertNotIn("<b>预测", html)
            self.assertNotIn("<img", html)
            self.assertNotIn("<92", html)
            self.assertNotIn("<省>", html)
            self.assertIn("&lt;b&gt;预测&amp;&quot;x&quot;&lt;/b&gt;", html)
            self.assertIn("&lt;img src=x onerror=&quot;1&quot;&gt;&amp;", html)
            self.assertIn("&lt;92&amp;&quot;&gt;", html)
            self.assertIn("&lt;江苏&amp;&quot;&#x27;&gt;", html)
            # 非法徽章类型回退 neutral
            self.assertIn("badge-neutral", html)
            self.assertNotIn("onclick", html)

    def test_show_forecast_false_hides_badges_and_trend_neutral(self):
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(
                _sample_poster_data(show_forecast=False, history=HISTORY),
                style_name=style,
            )
            rows_and_below = html.split('<div class="rows">', 1)[1]
            self.assertNotIn('class="badge', rows_and_below)
            self.assertNotIn("badge-down", rows_and_below)
            self.assertNotIn("预测 ↓降约 0.24~0.26", rows_and_below)
            self.assertIn(">7.99<", rows_and_below)
            self.assertIn("trend-neutral", html)
            self.assertIn("等待窗口", html)
            self.assertIn("fc-neutral", html)
            # 有历史价格时即使无预测方向也画真实折线
            self.assertIn("<polyline", html)

    def test_trend_mapping_label_arrow_and_decor_svg(self):
        cases = (
            ("down", "预计下跌", "↓"),
            ("up", "预计上涨", "↑"),
            ("flat", "预计搁浅", "→"),
            ("official", "官方公告", "★"),
        )
        for kind, label, arrow in cases:
            data = _sample_poster_data(
                fuels=[_fuel("92", "92号汽油", 7.99, "预测", kind)],
                history=[],
            )
            html = poster_html.build_poster_html(data, style_name="米白简约")
            self.assertIn(f"trend-{kind}", html)
            self.assertIn(f'<div class="trend-label">{label}</div>', html)
            self.assertIn(f'<div class="trend-arrow">{arrow}</div>', html)
            # 无历史 → 装饰曲线（无 polyline、无渐变面积）
            self.assertNotIn("<polyline", html)
            self.assertNotIn("trendArea", html)
            self.assertIn('<svg class="trend-svg"', html)
        neutral = poster_html.build_poster_html(
            _sample_poster_data(fuels=[], history=[]), style_name="深蓝夜色"
        )
        self.assertIn("trend-neutral", neutral)
        self.assertIn("等待窗口", neutral)
        self.assertIn('stroke-dasharray="2 12"', neutral)

    def test_trend_svg_with_and_without_history(self):
        history = poster_html.normalize_history({"history": HISTORY})
        self.assertEqual(len(history), len(HISTORY))
        self.assertEqual(history[-1], ("2026-12-14", 7.99))
        with_history = poster_html.build_trend_svg(history, "down")
        self.assertIn("<polyline", with_history)
        self.assertIn('id="trendArea"', with_history)
        self.assertIn('stop-color="currentColor"', with_history)
        self.assertIn("<circle", with_history)
        self.assertIn('stroke="currentColor"', with_history)
        self.assertIn('viewBox="0 0 300 90"', with_history)
        # 单个点按无历史处理（装饰曲线）
        single = poster_html.build_trend_svg(history[:1], "up")
        self.assertNotIn("<polyline", single)
        # 历史解析：过滤非法项、屏蔽 bool、最多保留 14 个
        raw = [{"date": "d0", "price": True}, {"date": "", "price": 7.0}]
        raw += [{"date": f"d{i}", "price": 7.0 + i * 0.01} for i in range(1, 20)]
        raw += [
            {"date": "bad", "price": "x"},
            "not-a-dict",
            {"date": "none", "price": None},
        ]
        cleaned = poster_html.normalize_history({"history": raw})
        self.assertEqual(len(cleaned), 14)
        self.assertEqual(cleaned[-1][0], "d19")
        self.assertEqual(poster_html.normalize_history({}), [])
        self.assertEqual(poster_html.normalize_history({"history": "oops"}), [])

    def test_history_renders_polyline_inside_html(self):
        html = poster_html.build_poster_html(
            _sample_poster_data(history=HISTORY), style_name="暖彩水彩"
        )
        self.assertIn("<polyline", html)
        self.assertIn('id="trendArea"', html)
        self.assertNotIn("{{", html)

    def test_rows_five_and_long_badge(self):
        fuels = [
            _fuel("92", "92号汽油", 7.99, "预测 ↓降约 0.24~0.26", "down"),
            _fuel("95", "95号汽油", 8.49, "预测 ↓降约 0.25~0.28", "down"),
            _fuel("98", "98号汽油", 9.29, "预测 ↓降约 0.27~0.30", "down"),
            _fuel("0", "0号柴油", 7.65, "预测 ↓降约 0.22~0.24", "down"),
            _fuel(
                "-10",
                "-10号柴油",
                8.10,
                "预测 下调约 0.24~0.26 元/升（机构均值 0.25）",
                "down",
            ),
        ]
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(
                _sample_poster_data(fuels=fuels), style_name=style
            )
            self.assertIn("rows-5", html)
            self.assertEqual(html.count('<div class="row"'), 5)
            self.assertIn("预测 下调约 0.24~0.26 元/升（机构均值 0.25）", html)
            self.assertIn('data-fuel="-10"', html)
            self.assertNotIn("{{", html)
        for count, fuels_subset in (
            (1, fuels[:1]),
            (3, fuels[:3]),
            (4, fuels[:4]),
        ):
            html = poster_html.build_poster_html(
                _sample_poster_data(fuels=fuels_subset), style_name="晴空卡通"
            )
            self.assertIn(f"rows-{count}", html)
            self.assertEqual(html.count('<div class="row"'), count)

    def test_countdown_split_days_and_no_days(self):
        html = poster_html.build_poster_html(_sample_poster_data(), style_name="红色促销")
        self.assertIn("has-days", html)
        self.assertIn('<div class="cd-line1">江苏：距下次调价窗口</div>', html)
        self.assertIn('<div class="cd-line2">（12月24日 24时）还有</div>', html)
        self.assertIn('<span class="cd-num">2</span>', html)
        self.assertIn('<span class="cd-unit">天</span>', html)

        for countdown in (
            {"text_main": "下次调价窗口待定", "text_sub": "", "days": None},
            None,
        ):
            for style, _ in OLD_STYLE_KEYS:
                html = poster_html.build_poster_html(
                    _sample_poster_data(countdown=countdown), style_name=style
                )
                self.assertIn("no-days", html)
                self.assertIn('<div class="cd-line1">下次调价窗口待定</div>', html)
                self.assertIn('<div class="cd-line2"></div>', html)
                self.assertIn('<span class="cd-num"></span>', html)
                self.assertIn('<span class="cd-unit"></span>', html)

    def test_countdown_two_digit_days_and_long_province(self):
        province = "内蒙古自治区呼和浩特特别长省份名称"
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(
                _sample_poster_data(
                    province=province,
                    countdown={
                        "text_main": f"{province}：距下次调价窗口（12月24日 24时）还有",
                        "text_sub": "天",
                        "days": 12,
                    },
                ),
                style_name=style,
            )
            self.assertIn("has-days", html)
            self.assertIn(f'<div class="cd-line1">{province}：距下次调价窗口</div>', html)
            self.assertIn('<div class="cd-line2">（12月24日 24时）还有</div>', html)
            self.assertIn('<span class="cd-num">12</span>', html)
            self.assertIn(f"{province}油价（12-22）", html)
            self.assertNotIn("{{", html)

    def test_countdown_without_bracket_single_line(self):
        html = poster_html.build_poster_html(
            _sample_poster_data(
                countdown={
                    "text_main": "下次调价窗口于 12月24日 24时 开启",
                    "text_sub": "",
                    "days": 3,
                }
            ),
            style_name="米白简约",
        )
        self.assertIn('<div class="cd-line1">下次调价窗口于 12月24日 24时 开启</div>', html)
        self.assertIn('<div class="cd-line2"></div>', html)
        self.assertIn('<span class="cd-num">3</span>', html)
        self.assertIn('<span class="cd-unit">天</span>', html)

    def test_cd_bar_pct_and_advice_class_placeholders(self):
        # 纯函数口径：3 天 → 79，1 天 → 93，0 天 → 100，20 天 → 8（最小宽度）
        self.assertEqual(poster_html._countdown_bar_pct("3"), "79")
        self.assertEqual(poster_html._countdown_bar_pct("1"), "93")
        self.assertEqual(poster_html._countdown_bar_pct("0"), "100")
        self.assertEqual(poster_html._countdown_bar_pct("20"), "8")
        # 无效/缺失天数统一输出 "0"
        for invalid in ("", None, "abc", "3.5"):
            self.assertEqual(poster_html._countdown_bar_pct(invalid), "0")

        three_days = {
            "text_main": "江苏：距下次调价窗口（12月24日 24时）还有",
            "text_sub": "天",
            "days": 3,
        }
        # 无预测：advice_class=no-advice，但天数有效时进度条仍按 3 天 → 79
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(
                _sample_poster_data(countdown=three_days), style_name=style
            )
            self.assertIn("has-days no-advice", html)
            self.assertIn('style="width: 79%"', html)
            self.assertNotIn("width: 64%", html)
        # 有预测：advice_class=has-advice
        with_pred = _new_style_data(countdown=three_days)
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(with_pred, style_name=style)
            self.assertIn("has-days has-advice", html)
            self.assertIn('style="width: 79%"', html)
        # 无天数：no-days + cd_bar_pct=0
        no_days = _sample_poster_data(
            countdown={"text_main": "下次调价窗口待定", "text_sub": "", "days": None}
        )
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(no_days, style_name=style)
            self.assertIn("no-days no-advice", html)
            self.assertIn('style="width: 0%"', html)

    def test_empty_forecast_and_empty_fuels(self):
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(
                _sample_poster_data(fuels=[], forecast_text=""), style_name=style
            )
            self.assertIn("当前非调价窗口期，暂无调价预测", html)
            self.assertIn("暂无油价数据", html)
            self.assertIn("rows-0", html)
            self.assertIn('class="empty-card"', html)
            self.assertNotIn('class="row"', html)
            self.assertIn("trend-neutral", html)

    def test_background_data_uri_and_bg_class(self):
        for style, key in OLD_STYLE_KEYS:
            plain = poster_html.build_poster_html(_sample_poster_data(), style_name=style)
            self.assertIn(
                f'class="no-bg {key} rows-2 trend-down has-days no-advice"', plain
            )
            self.assertIn('<div class="bg-layer" style=""></div>', plain)
            self.assertNotIn("data:image/png;base64,", plain)
        with tempfile.TemporaryDirectory() as tmp:
            bg_path = os.path.join(tmp, "bg.png")
            with open(bg_path, "wb") as handle:
                handle.write(b"\x89PNG\r\n\x1a\nfake-bg")
            with_bg = poster_html.build_poster_html(
                _sample_poster_data(), background_path=bg_path, style_name="深蓝夜色"
            )
            self.assertIn(
                'class="has-bg deep_night rows-2 trend-down has-days no-advice"',
                with_bg,
            )
            self.assertIn(
                '<div class="bg-layer" style="background-image:url(data:image/png;base64,',
                with_bg,
            )
            missing = poster_html.build_poster_html(
                _sample_poster_data(),
                background_path=os.path.join(tmp, "not-exists.png"),
                style_name="深蓝夜色",
            )
            self.assertIn(
                'class="no-bg deep_night rows-2 trend-down has-days no-advice"',
                missing,
            )
            self.assertNotIn("data:image/png;base64,", missing)
            empty_bg = os.path.join(tmp, "empty.png")
            with open(empty_bg, "wb") as handle:
                handle.write(b"")
            empty_html = poster_html.build_poster_html(
                _sample_poster_data(), background_path=empty_bg, style_name="红色促销"
            )
            self.assertIn("no-bg", empty_html)
            self.assertNotIn("data:image/png;base64,", empty_html)

    def test_unknown_style_falls_back_to_red_promo(self):
        self.assertEqual(poster.resolve_palette("不存在的风格")["key"], "red_promo")
        html = poster_html.build_poster_html(
            _sample_poster_data(), style_name="不存在的风格"
        )
        self.assertIn('class="no-bg red_promo rows-2 trend-down has-days no-advice"', html)
        self.assertIn("radial-gradient(ellipse 120% 80% at 50% -10%", html)

    def test_countdown_today_hides_days_and_uses_today_copy(self):
        base = _new_style_data()
        today_countdown = {
            "text_main": "江苏：今天 24 时调价（12月24日）",
            "text_sub": "",
            "days": None,
        }
        # countdown.days 为空，prediction.days_to_window=0 覆盖 falsy-zero 回填路径
        today_data = _new_style_data(
            countdown=today_countdown,
            prediction=dict(base["prediction"], days_to_window=0),
        )
        for style, _ in STYLE_KEYS:
            html = poster_html.build_poster_html(
                today_data, style_name=style, date_str="2026-12-24"
            )
            self.assertNotIn("0 天", html, style)
            self.assertNotIn("T-0D", html, style)
            self.assertNotIn("尚有 0 日", html, style)
            self.assertNotIn("{{", html, style)
            self.assertNotIn("}}", html, style)
        for style, _ in OLD_STYLE_KEYS:
            html = poster_html.build_poster_html(
                today_data, style_name=style, date_str="2026-12-24"
            )
            self.assertIn("no-days", html, style)
            self.assertNotIn("has-days", html, style)
            self.assertIn('<div class="cd-line1">江苏：今天 24 时调价</div>', html, style)
            self.assertIn('<div class="cd-line2">（12月24日）</div>', html, style)
            self.assertIn('<span class="cd-num"></span>', html, style)
            self.assertIn('<span class="cd-unit"></span>', html, style)

        planner = poster_html.build_poster_html(
            today_data, style_name="手账种草风", date_str="2026-12-24"
        )
        self.assertIn("<span>调价窗口就在</span><b>今天 24 时</b>", planner)
        self.assertNotIn("距离调价窗口还有", planner)

        # 平时（days=2）planner 文案保持原样
        normal_planner = poster_html.build_poster_html(
            _new_style_data(), style_name="手账种草风", date_str="2026-12-22"
        )
        self.assertIn("<span>距离调价窗口还有</span><b>2 天</b>", normal_planner)

        magazine = poster_html.build_poster_html(
            today_data, style_name="汽车杂志风", date_str="2026-12-24"
        )
        self.assertIn("今天<br><span>12月24日24时</span>", magazine)
        self.assertIn(">TODAY<", magazine)

        livelihood = poster_html.build_poster_html(
            today_data, style_name="民生提醒风", date_str="2026-12-24"
        )
        self.assertIn(">今天24时调价<", livelihood)

        ink = poster_html.build_poster_html(
            today_data, style_name="国潮水墨风", date_str="2026-12-24"
        )
        self.assertIn("调价窗口就在今天", ink)

        commute = poster_html.build_poster_html(
            today_data, style_name="通勤插画风格", date_str="2026-12-24"
        )
        self.assertIn("今天 24 时调价", commute)


def _new_style_data(**overrides):
    data = {
        "province": "江苏",
        "date": "2026-12-22",
        "fuels": [
            _fuel("92", "92号汽油", 7.91, "预测 ↓约 0.24", "down"),
            _fuel("95", "95号汽油", 7.92, "预测 ↓约 0.26", "down"),
            _fuel("98", "98号汽油", 7.93, "预测 ↓约 0.26", "down"),
            _fuel("0", "0号柴油", 7.94, "预测 ↓约 0.27", "down"),
        ],
        "forecast_text": "预计每吨下调约 310 元，以发改委公告为准",
        "countdown": {
            "text_main": "江苏：距下次调价窗口（12月24日 24时）还有",
            "text_sub": "天",
            "days": 2,
        },
        "show_forecast": True,
        "prediction": {
            "tier": "range",
            "direction": "down",
            "per_ton": 310,
            "per_ton_min": 310,
            "per_ton_max": 310,
            "per_liter": {"92": 0.24, "95": 0.26, "98": 0.26, "0": 0.27},
            "window_date": "2026-12-24",
            "in_window": True,
            "days_to_window": 2,
        },
        "history": [],
    }
    data.update(overrides)
    return data


def _trend_style_data(kind):
    base = _new_style_data()
    if kind == "down":
        return base
    labels = (
        ("92", "92号汽油", 7.91),
        ("95", "95号汽油", 7.92),
        ("98", "98号汽油", 7.93),
        ("0", "0号柴油", 7.94),
    )
    if kind == "up":
        fuels = [
            _fuel(fuel, label, price, f"预测 ↑约 0.1{index + 4}", "up")
            for index, (fuel, label, price) in enumerate(labels)
        ]
        prediction = dict(
            base["prediction"],
            direction="up",
            per_ton=180,
            per_ton_min=180,
            per_ton_max=180,
            per_liter={"92": 0.14, "95": 0.15, "98": 0.15, "0": 0.16},
        )
        return _new_style_data(fuels=fuels, prediction=prediction)
    if kind == "flat":
        fuels = [
            _fuel(fuel, label, price, "预计搁浅", "flat") for fuel, label, price in labels
        ]
        prediction = dict(
            base["prediction"],
            direction="flat",
            per_ton=None,
            per_ton_min=None,
            per_ton_max=None,
            per_liter={},
        )
        return _new_style_data(fuels=fuels, prediction=prediction)
    if kind == "official":
        fuels = [
            _fuel(fuel, label, price, f"公告 ↓约 0.2{index + 4}", "official")
            for index, (fuel, label, price) in enumerate(labels)
        ]
        prediction = dict(
            base["prediction"], tier="official", direction="down", in_window=False
        )
        return _new_style_data(fuels=fuels, prediction=prediction)
    fuels = [_fuel(fuel, label, price, "", "neutral") for fuel, label, price in labels]
    return _new_style_data(
        fuels=fuels,
        show_forecast=False,
        prediction={},
        countdown={"text_main": "下次调价窗口待定", "text_sub": "", "days": None},
    )


class NewStyleTemplatesTest(unittest.TestCase):
    def test_new_styles_build_dynamic_html(self):
        for style, key in NEW_STYLE_KEYS:
            html = poster_html.build_poster_html(
                _new_style_data(), style_name=style, date_str="2026-12-22"
            )
            self.assertIn("<!DOCTYPE html>", html)
            self.assertIn("<style>", html)
            self.assertIn("江苏", html)
            self.assertTrue(
                "12月22日" in html
                or "12.22" in html
                or "12-22" in html
                or "十二月二十二日" in html,
                f"{key} 缺少动态日期",
            )
            for price in ("7.91", "7.92", "7.93", "7.94"):
                self.assertIn(price, html, key)
            self.assertIn("0.24", html)
            self.assertIn("12月24日", html)
            for bad in (
                "上海",
                "沪上",
                "SHANGHAI",
                "290",
                "12-21",
                "{{",
                "}}",
                "http://",
                "https://",
                "<link",
            ):
                self.assertNotIn(bad, html, f"{key} 含 {bad}")
        alias_html = poster_html.build_poster_html(
            _new_style_data(), style_name="手账风", date_str="2026-12-22"
        )
        self.assertIn("省钱小本本", alias_html)
        self.assertNotIn("{{", alias_html)

    def test_new_styles_all_trend_directions_copy(self):
        for style, key in NEW_STYLE_KEYS:
            down_html = poster_html.build_poster_html(
                _trend_style_data("down"), style_name=style, date_str="2026-12-22"
            )
            self.assertIn("↓", down_html, key)
            self.assertIn("下调", down_html, key)
            self.assertNotIn("上调", down_html, key)

            up_html = poster_html.build_poster_html(
                _trend_style_data("up"), style_name=style, date_str="2026-12-22"
            )
            self.assertIn("↑", up_html, key)
            self.assertIn("上调", up_html, key)
            for word in ("下调", "降价", "↓"):
                self.assertNotIn(word, up_html, f"{key} up 残留 {word}")

            flat_html = poster_html.build_poster_html(
                _trend_style_data("flat"), style_name=style, date_str="2026-12-22"
            )
            self.assertIn("搁浅", flat_html, key)
            for word in ("下调", "上调"):
                self.assertNotIn(word, flat_html, f"{key} flat 残留 {word}")

            official_html = poster_html.build_poster_html(
                _trend_style_data("official"), style_name=style, date_str="2026-12-22"
            )
            self.assertIn("官方", official_html, key)
            self.assertIn("调价已生效", official_html, key)
            self.assertNotIn("预计每吨", official_html, key)

            neutral_html = poster_html.build_poster_html(
                _trend_style_data("neutral"), style_name=style, date_str="2026-12-22"
            )
            self.assertIn("暂无调价预测", neutral_html, key)
            self.assertIn("待定", neutral_html, key)
            for word in ("下调", "上调", "预计每吨"):
                self.assertNotIn(word, neutral_html, f"{key} neutral 残留 {word}")
            for html in (down_html, up_html, flat_html, official_html, neutral_html):
                self.assertNotIn("{{", html)
                self.assertNotIn("}}", html)

    def test_new_styles_rows_one_to_five_and_empty(self):
        five_fuels = [
            _fuel("92", "92号汽油", 7.91, "预测 ↓约 0.24", "down"),
            _fuel("95", "95号汽油", 7.92, "预测 ↓约 0.25", "down"),
            _fuel("98", "98号汽油", 7.93, "预测 ↓约 0.26", "down"),
            _fuel("0", "0号柴油", 7.94, "预测 ↓约 0.27", "down"),
            _fuel("-10", "-10号柴油", 7.95, "预测 ↓约 0.28", "down"),
        ]
        per_liter = {"92": 0.24, "95": 0.25, "98": 0.26, "0": 0.27, "-10": 0.28}
        base = _new_style_data()
        five_data = _new_style_data(
            fuels=five_fuels,
            prediction=dict(base["prediction"], per_liter=per_liter),
        )
        for style, key in NEW_STYLE_KEYS:
            html5 = poster_html.build_poster_html(five_data, style_name=style)
            self.assertIn("rows-5", html5, key)
            for price in ("7.91", "7.92", "7.93", "7.94", "7.95"):
                self.assertIn(price, html5, key)
            self.assertNotIn("暂无油价数据", html5)
            self.assertNotIn("{{", html5)

            html1 = poster_html.build_poster_html(
                _new_style_data(fuels=[five_fuels[0]]), style_name=style
            )
            self.assertIn("rows-1", html1, key)
            self.assertIn("7.91", html1)
            self.assertNotIn("7.92", html1)

            empty_html = poster_html.build_poster_html(
                _new_style_data(fuels=[]), style_name=style
            )
            self.assertIn("rows-0", empty_html, key)
            self.assertIn("暂无油价数据", empty_html, key)
            self.assertNotIn("7.91", empty_html)
            self.assertNotIn("{{", empty_html)

    def test_new_styles_escape_dynamic_text(self):
        data = _new_style_data(
            province="<江苏&\"'>",
            fuels=[
                _fuel(
                    "92",
                    '<92&">',
                    7.99,
                    '<img src=x onerror="1">',
                    'down" onclick="x',
                )
            ],
            countdown={
                "text_main": '<省>&"（12月24日 24时）还有',
                "text_sub": "天",
                "days": 2,
            },
        )
        for style, key in NEW_STYLE_KEYS:
            html = poster_html.build_poster_html(data, style_name=style)
            self.assertIn("&lt;江苏&amp;&quot;&#x27;&gt;", html, key)
            self.assertNotIn("<img", html)
            self.assertNotIn("onerror", html)
            self.assertNotIn("onclick", html)
            self.assertNotIn("<92", html)
            if key == "commute_illustration":
                # 09 通勤插画用短油号（92#）而非完整标签
                self.assertIn("92#", html)
            else:
                self.assertIn("&lt;92&amp;&quot;&gt;", html, key)
            self.assertNotIn("{{", html)

    def test_new_styles_ignore_ai_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            bg_path = os.path.join(tmp, "bg.png")
            with open(bg_path, "wb") as handle:
                handle.write(b"\x89PNG\r\n\x1a\nfake-bg")
            for style, key in NEW_STYLE_KEYS:
                html = poster_html.build_poster_html(
                    _new_style_data(),
                    background_path=bg_path,
                    style_name=style,
                )
                self.assertNotIn("data:image/png;base64,", html, key)
                self.assertNotIn("{{", html)


class RenderPosterHtmlTest(unittest.IsolatedAsyncioTestCase):
    async def test_calls_htmlshot_with_expected_args_and_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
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
                with open(out_path, "wb") as handle:
                    handle.write(b"png-bytes")
                return True

            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=fake_render,
            ):
                path = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    out_dir=tmp,
                    style_name="晴空卡通",
                    date_str="2026-12-22",
                    data_dir="D:/AstrBot/data/plugin_data/push_hub/provider_data/oil_price",
                )
            self.assertIsNotNone(path)
            self.assertTrue(os.path.isfile(path))
            self.assertEqual(os.path.dirname(path), tmp)
            self.assertRegex(
                os.path.basename(path),
                r"^poster_html_2026-12-22_江苏_[0-9a-f]{8}\.png$",
            )
            self.assertEqual(captured["out_path"], path)
            self.assertEqual(captured["width"], 1080)
            self.assertEqual(captured["height"], 1440)
            self.assertEqual(
                captured["data_dir"],
                "D:/AstrBot/data/plugin_data/push_hub/provider_data/oil_price",
            )
            self.assertIn("<!DOCTYPE html>", captured["html"])
            self.assertIn("sky_cartoon", captured["html"])
            self.assertIn("江苏油价（12-22）", captured["html"])
            self.assertNotIn("{{", captured["html"])

    async def test_new_style_render_uses_1080x1920(self):
        with tempfile.TemporaryDirectory() as tmp:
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
                captured["out_path"] = out_path
                with open(out_path, "wb") as handle:
                    handle.write(b"png-bytes")
                return True

            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=fake_render,
            ):
                for style, marker in (
                    ("手账种草风", "省钱小本本"),
                    ("国潮水墨风", "以官方"),
                ):
                    path = await poster_html.render_poster_html(
                        _new_style_data(),
                        out_dir=tmp,
                        style_name=style,
                        date_str="2026-12-22",
                    )
                    self.assertIsNotNone(path)
                    self.assertTrue(os.path.isfile(path))
                    self.assertEqual(captured["width"], 1080)
                    self.assertEqual(captured["height"], 1920)
                    self.assertIn(marker, captured["html"])
                    self.assertNotIn("{{", captured["html"])
                    self.assertRegex(
                        os.path.basename(path),
                        r"^poster_html_2026-12-22_江苏_[0-9a-f]{8}\.png$",
                    )

    async def test_existing_file_reused_without_screenshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = mock.AsyncMock(return_value=True)

            async def write_png(html_text, out_path, **kwargs):
                with open(out_path, "wb") as handle:
                    handle.write(b"cached-png")
                return True

            first.side_effect = write_png
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png", new=first
            ):
                path1 = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    out_dir=tmp,
                    style_name="红色促销",
                    date_str="2026-12-22",
                )
            self.assertIsNotNone(path1)
            with open(path1, "rb") as handle:
                content1 = handle.read()
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=AssertionError("复用已有文件不应再截图")),
            ) as render2:
                path2 = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    out_dir=tmp,
                    style_name="红色促销",
                    date_str="2026-12-22",
                )
            self.assertEqual(path1, path2)
            self.assertEqual(render2.await_count, 0)
            with open(path2, "rb") as handle:
                self.assertEqual(handle.read(), content1)

    async def test_history_changes_output_hash_and_filename(self):
        with tempfile.TemporaryDirectory() as tmp:

            async def write_png(html_text, out_path, **kwargs):
                with open(out_path, "wb") as handle:
                    handle.write(b"png")
                return True

            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=write_png),
            ):
                path_plain = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    out_dir=tmp,
                    style_name="米白简约",
                    date_str="2026-12-22",
                )
                path_hist = await poster_html.render_poster_html(
                    _sample_poster_data(history=HISTORY),
                    out_dir=tmp,
                    style_name="米白简约",
                    date_str="2026-12-22",
                )
            self.assertNotEqual(path_plain, path_hist)
            self.assertRegex(
                os.path.basename(path_hist),
                r"^poster_html_2026-12-22_江苏_[0-9a-f]{8}\.png$",
            )

    async def test_screenshot_failure_or_exception_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(return_value=False),
            ):
                self.assertIsNone(
                    await poster_html.render_poster_html(
                        _sample_poster_data(), out_dir=tmp, style_name="红色促销"
                    )
                )
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=RuntimeError("chromium boom")),
            ):
                self.assertIsNone(
                    await poster_html.render_poster_html(
                        _sample_poster_data(), out_dir=tmp, style_name="红色促销"
                    )
                )

    async def test_build_exception_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                poster_html, "build_poster_html", side_effect=RuntimeError("tpl boom")
            ):
                self.assertIsNone(
                    await poster_html.render_poster_html(
                        _sample_poster_data(), out_dir=tmp, style_name="红色促销"
                    )
                )

    async def test_background_changes_hash_and_missing_bg_is_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            bg_a = os.path.join(tmp, "src_a.png")
            bg_b = os.path.join(tmp, "src_b.png")
            with open(bg_a, "wb") as handle:
                handle.write(b"aaaa")
            with open(bg_b, "wb") as handle:
                handle.write(b"bbbb")

            async def write_png(html_text, out_path, **kwargs):
                with open(out_path, "wb") as handle:
                    handle.write(b"png")
                return True

            out_dir = os.path.join(tmp, "out")
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=write_png),
            ) as render:
                path_a = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    background_path=bg_a,
                    out_dir=out_dir,
                    style_name="红色促销",
                    date_str="2026-12-22",
                )
                path_b = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    background_path=bg_b,
                    out_dir=out_dir,
                    style_name="红色促销",
                    date_str="2026-12-22",
                )
                path_none = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    background_path=None,
                    out_dir=out_dir,
                    style_name="红色促销",
                    date_str="2026-12-22",
                )
                path_missing = await poster_html.render_poster_html(
                    _sample_poster_data(),
                    background_path=os.path.join(tmp, "missing.png"),
                    out_dir=out_dir,
                    style_name="红色促销",
                    date_str="2026-12-22",
                )
            self.assertEqual(len({path_a, path_b, path_none}), 3)
            self.assertEqual(path_none, path_missing)
            self.assertEqual(render.await_count, 3)
            html_a = render.await_args_list[0].args[0]
            self.assertIn("has-bg", html_a)
            self.assertIn("data:image/png;base64,", html_a)


class HtmlShotTest(unittest.IsolatedAsyncioTestCase):
    async def test_discover_assets_walks_up_from_provider_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_root = os.path.join(tmp, "astrbot_plugin_push_hub")
            vendor = os.path.join(plugin_root, "vendor")
            browsers = os.path.join(plugin_root, "ms-playwright")
            os.makedirs(os.path.join(vendor, "playwright"))
            os.makedirs(os.path.join(browsers, "chromium-1260"))
            data_dir = os.path.join(plugin_root, "provider_data", "oil_price")
            os.makedirs(data_dir)
            with mock.patch.dict(
                os.environ, {"PUSH_HUB_HTML_VENDOR": "", "PLAYWRIGHT_BROWSERS_PATH": ""}
            ):
                self.assertEqual(
                    htmlshot.discover_assets(data_dir),
                    (vendor, browsers),
                )
                self.assertEqual(
                    htmlshot.discover_assets(plugin_root),
                    (vendor, browsers),
                )
                # 超过 4 层找不到
                deep = os.path.join(plugin_root, "a", "b", "c", "d", "e", "oil_price")
                os.makedirs(deep)
                self.assertEqual(htmlshot.discover_assets(deep), ("", ""))

    async def test_discover_assets_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "custom-vendor")
            browsers = os.path.join(tmp, "custom-browsers")
            os.makedirs(os.path.join(vendor, "playwright"))
            os.makedirs(os.path.join(browsers, "chromium-1260"))
            with mock.patch.dict(
                os.environ,
                {
                    "PUSH_HUB_HTML_VENDOR": vendor,
                    "PLAYWRIGHT_BROWSERS_PATH": browsers,
                },
            ):
                self.assertEqual(
                    htmlshot.discover_assets(""),
                    (vendor, browsers),
                )
                self.assertEqual(
                    htmlshot.discover_assets(tmp),
                    (vendor, browsers),
                )

    async def test_render_returns_false_without_playwright(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "shot.png")
            with (
                mock.patch.dict(
                    os.environ, {"PUSH_HUB_HTML_VENDOR": "", "PLAYWRIGHT_BROWSERS_PATH": ""}
                ),
                mock.patch.dict(
                    sys.modules, {"playwright": None, "playwright.async_api": None}
                ),
                mock.patch.object(htmlshot.logger, "warning") as warn,
            ):
                ok = await htmlshot.render_html_to_png(
                    "<html><body>hi</body></html>", out, data_dir=tmp
                )
            self.assertFalse(ok)
            self.assertFalse(os.path.exists(out))
            self.assertTrue(warn.called)

    async def test_render_false_on_empty_inputs_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "shot.png")
            with mock.patch.object(htmlshot.logger, "warning"):
                self.assertFalse(await htmlshot.render_html_to_png("", out, data_dir=tmp))
                self.assertFalse(
                    await htmlshot.render_html_to_png("<html></html>", "", data_dir=tmp)
                )

            async def slow_capture(*args, **kwargs):
                await asyncio.sleep(1.0)

            with (
                mock.patch.object(htmlshot, "_capture", new=slow_capture),
                mock.patch.object(htmlshot.logger, "warning") as warn,
            ):
                ok = await htmlshot.render_html_to_png(
                    "<html></html>", out, data_dir=tmp, timeout=0.05
                )
            self.assertFalse(ok)
            self.assertFalse(os.path.exists(out))
            self.assertTrue(warn.called)


class SharedHistoryAndCountdownReuseTest(unittest.TestCase):
    def test_normalize_history_reuses_shared_parser(self):
        data = {
            "history": [
                {"date": "d1", "price": 7.7},
                {"date": "d2", "price": None},
                {"date": "d3", "price": 7.9},
                {"date": "d4", "price": True},
            ]
        }
        self.assertEqual(poster_html.normalize_history(data), [("d1", 7.7), ("d3", 7.9)])
        self.assertEqual(poster_html.normalize_history({}), [])

    def test_countdown_fields_use_shared_default_text(self):
        self.assertEqual(
            poster_html._countdown_fields({}),
            ("下次调价窗口待定", "", None),
        )
        self.assertEqual(
            poster_html._countdown_fields(
                {"countdown": {"text_main": "还有", "text_sub": "天", "days": 3}}
            ),
            ("还有", "天", "3"),
        )


if __name__ == "__main__":
    unittest.main()
