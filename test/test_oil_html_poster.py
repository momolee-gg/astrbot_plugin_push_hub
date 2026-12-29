"""油价内置 HTML 海报模板测试（重构后：唯一内置模板 oil_board）。

覆盖：
- 内置模板只剩 poster_templates/oil_board.html（750 宽、高度自适应）；
- build_board_replacements 的四类 kind（daily / announce / window / trend）；
- 自定义模板仍走 _common_replacements 旧占位符（bg_class / bg_layer_style 给静态空值）；
- render_poster_html：内置走 full_page + 750×750，自定义走 index 里的 width/height。
"""

import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

from astrbot_plugin_push_hub.hub import htmlshot
from astrbot_plugin_push_hub.providers.oil_price import (
    custom_styles,
    poster,
    poster_html,
)

# 唯一内置风格
BOARD_STYLE_NAME = "油价牌价"
BOARD_STYLE_KEY = "oil_board"

# 已下线的 10 套旧风格名 / key：现在一律回退内置 oil_board（不报错）
LEGACY_STYLE_NAMES = (
    "红色促销",
    "晴空卡通",
    "米白简约",
    "暖彩水彩",
    "深蓝夜色",
    "手账种草风",
    "汽车杂志风",
    "民生提醒风",
    "通勤插画风格",
    "国潮水墨风",
    "red_promo",
    "sky_cartoon",
    "cream_minimal",
    "warm_watercolor",
    "deep_night",
    "planner_journal",
    "auto_magazine",
    "livelihood_notice",
    "commute_illustration",
    "ink_guochao",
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


def _row(fuel="92", label="汽油", price=7.99, badge="", badge_kind="neutral"):
    """_build_poster_data 产出的价目表行（label 为短标签：92 → 汽油 / 0 → 柴油）。"""
    return {
        "fuel": fuel,
        "label": label,
        "full_label": f"{fuel}号{label}",
        "price": price,
        "badge": badge,
        "badge_kind": badge_kind,
        "badge_text": "",
        "before": None,
        "change": None,
    }


def _prediction(**overrides):
    prediction = {
        "tier": "range",
        "direction": "down",
        "per_ton": -310.0,
        "per_ton_min": -300.0,
        "per_ton_max": -330.0,
        "per_liter": {"92": -0.24, "95": -0.25},
        "window_date": "2026-12-24",
        "in_window": True,
        "days_to_window": 2,
    }
    prediction.update(overrides)
    return prediction


def _board_data(**overrides):
    """与 provider._build_poster_data 输出同形的海报数据。"""
    data = {
        "province": "江苏",
        "date": "2026-12-22",
        "kind": "daily",
        "fuels": [
            _row("92", "汽油", 7.99, "0.24~0.26", "down"),
            _row("95", "汽油", 8.49, "0.25~0.28", "down"),
        ],
        "prediction": _prediction(),
        "countdown": {
            "text_main": "江苏：距下次调价窗口（12月24日 24时）还有",
            "text_sub": "天",
            "days": 2,
        },
        "forecast_text": "预计每吨下调约 300–330 元，以发改委公告为准",
        "advice": None,
        "trend": None,
        "source": "",
        "tail": "",
        "forecast_enable": True,
        "show_forecast": True,
    }
    data.update(overrides)
    return data


def _no_placeholders(testcase, html, label=""):
    testcase.assertNotIn("{{", html, label)
    testcase.assertNotIn("}}", html, label)


class BoardTemplateFilesTest(unittest.TestCase):
    def test_only_oil_board_template_remains(self):
        self.assertEqual(
            dict(poster_html._TEMPLATE_FILES), {"oil_board": "oil_board.html"}
        )
        self.assertEqual(poster.POSTER_STYLE_KEYS, ("oil_board",))
        self.assertEqual(poster.DEFAULT_STYLE_KEY, "oil_board")
        # 内置模板尺寸：750 宽 × 自适应基准高 750
        self.assertEqual(poster.style_size("oil_board"), (750, 750))
        self.assertEqual(poster.ADAPTIVE_BASE_H, 750)
        self.assertEqual(dict(poster_html.TEMPLATE_SIZES), {"oil_board": (750, 750)})
        # 通用画布口径（自定义模板尺寸基准）保持 1080×1440
        self.assertEqual((poster_html.CANVAS_W, poster_html.CANVAS_H), (1080, 1440))

    def test_template_file_is_self_contained(self):
        tpl_dir = poster_html._TEMPLATE_DIR
        # 旧 10 套模板文件已删除
        for name in (
            "red_promo.html",
            "sky_cartoon.html",
            "cream_minimal.html",
            "warm_watercolor.html",
            "deep_night.html",
            "planner_journal.html",
            "auto_magazine.html",
            "livelihood_notice.html",
            "commute_illustration.html",
            "ink_guochao.html",
        ):
            self.assertFalse(
                os.path.exists(os.path.join(tpl_dir, name)), f"{name} 应已删除"
            )
        path = os.path.join(tpl_dir, poster_html._TEMPLATE_FILES["oil_board"])
        self.assertTrue(os.path.isfile(path), path)
        with open(path, "r", encoding="utf-8") as handle:
            tpl = handle.read()
        self.assertIn("<!DOCTYPE html>", tpl)
        self.assertIn("<style>", tpl)
        self.assertIn("</style>", tpl)
        # 750 宽、高度自适应（不写死 height）
        self.assertIn("width:750px", tpl)
        self.assertIn("height:auto", tpl)
        # 无脚本 / 无外链
        self.assertNotIn("<script", tpl)
        self.assertNotIn("<link", tpl)
        self.assertNotIn("http://", tpl)
        self.assertNotIn("https://", tpl)
        # 新模板占位符
        for placeholder in (
            "{{tone}}",
            "{{kind}}",
            "{{glow}}",
            "{{kick_html}}",
            "{{title_icon_html}}",
            "{{title}}",
            "{{date_html}}",
            "{{burst_html}}",
            "{{tags_html}}",
            "{{advice_html}}",
            "{{countdown_html}}",
            "{{trend_html}}",
            "{{tier_card_html}}",
            "{{source_html}}",
            "{{tail_html}}",
            "{{footer_left}}",
            "{{footer_right}}",
        ):
            self.assertIn(placeholder, tpl, f"缺少 {placeholder}")
        # 旧模板占位符（AI 背景 / 主题 CSS / 旧行结构 / 旧版式块）不再出现在内置模板里
        for removed in (
            "{{bg_class}}",
            "{{bg_layer_style}}",
            "{{theme_css}}",
            "{{rows_html}}",
            "{{forecast_html}}",
            "{{trend_svg}}",
            "{{bg_deco_html}}",
            "{{hero_html}}",
            "{{prices_html}}",
        ):
            self.assertNotIn(removed, tpl, f"{removed} 不应再出现在内置模板")
        # 模板禁脚本 / 禁 emoji / 禁外链图 / 禁 base64
        self.assertNotIn("data:image", tpl)
        self.assertTrue(poster_html._template_digest("oil_board"))

    def test_removed_poster_apis_are_gone(self):
        for name in ("_background_data_uri", "_NEW_STYLE_KEYS"):
            self.assertFalse(hasattr(poster_html, name), name)
        for name in (
            "POSTER_PALETTES",
            "resolve_palette",
            "render_poster",
            "style_supports_ai_background",
            "background_prompt_for_style",
            "_BUILTIN_BG_PROMPTS",
            "NO_TEXT_CLAUSE",
            "style_pillow_palette_key",
        ):
            self.assertFalse(hasattr(poster, name), name)


class BuildBoardHtmlTest(unittest.TestCase):
    def test_board_builds_complete_html(self):
        html = poster_html.build_poster_html(
            _board_data(), style_name=BOARD_STYLE_NAME, date_str="2026-12-22"
        )
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn('<article class="poster"', html)
        self.assertIn('data-tone="down"', html)
        self.assertIn('data-kind="daily"', html)
        self.assertIn('class="ptop"', html)
        self.assertIn("江苏油价", html)
        self.assertIn("常规播报", html)
        # 标题图标：daily 用实心 pin
        self.assertIn('<svg class="ic solid" viewBox="0 0 24 24"', html)
        # 有预测：顶栏只留 tag，档位放到爆炸贴上，不重复
        self.assertIn('<span class="tag">常规播报</span>', html)
        self.assertNotIn('<span class="tier">', html)
        self.assertIn('<div class="boom-w"><div class="boom">区间预测</div></div>', html)
        self.assertIn('<section class="burst">', html)
        self.assertIn("art-pump", html)
        self.assertIn("预计下调", html)
        self.assertIn("预计每吨下调 300–330 元", html)
        # 促销价签：大号每升幅度 + 现价
        self.assertIn('<div class="no">', html)
        self.assertIn("92 号汽油", html)
        self.assertIn('<div class="v">↓ 0.24~0.26</div>', html)
        self.assertIn('<div class="u">元/升 · 现价 7.99</div>', html)
        self.assertIn('<div class="u">元/升 · 现价 8.49</div>', html)
        self.assertIn("预测降幅（元/升）", html)
        # 加油建议（无结构化建议时给兜底文案）
        self.assertIn("按需加油即可", html)
        self.assertIn("art-drum", html)
        # 倒计时牌（日历撕页 + 车辆剪影）
        self.assertIn("距下次调价窗口还有", html)
        self.assertIn('<div class="n">2<small>天</small></div>', html)
        self.assertIn("art-car", html)
        _no_placeholders(self, html)

    def test_unknown_and_legacy_styles_fall_back_to_oil_board(self):
        expected = poster_html.build_poster_html(
            _board_data(), style_name=BOARD_STYLE_NAME, date_str="2026-12-22"
        )
        for name in LEGACY_STYLE_NAMES + ("不存在的风格", "", None):
            html = poster_html.build_poster_html(
                _board_data(), style_name=name, date_str="2026-12-22"
            )
            self.assertEqual(html, expected, str(name))
        self.assertEqual(poster.resolve_poster_style_key("红色促销"), "oil_board")
        self.assertEqual(poster.resolve_poster_style_key("不存在的风格"), "oil_board")
        # 严格解析：只有内置名 / key / 别名返回 key，未知返回空串
        self.assertEqual(poster.resolve_poster_style_key_strict("油价牌价"), "oil_board")
        self.assertEqual(poster.resolve_poster_style_key_strict("oil_board"), "oil_board")
        self.assertEqual(poster.resolve_poster_style_key_strict("红色促销"), "oil_board")
        self.assertEqual(poster.resolve_poster_style_key_strict("我的模板"), "")
        self.assertEqual(poster.resolve_poster_style_key_strict(""), "")

    def test_no_prediction_hides_prediction_and_delta(self):
        # 无预测：主视觉换成「今日油价」，价签回到大号现价 + 元/升
        data = _board_data(prediction={})
        html = poster_html.build_poster_html(data, style_name=BOARD_STYLE_NAME)
        self.assertIn("今日油价", html)
        self.assertNotIn("预计下调", html)
        self.assertNotIn('class="boom-w"', html)
        self.assertIn('<div class="v ink">7.99</div>', html)
        self.assertIn('<div class="u">元/升</div>', html)
        self.assertIn("单位：元/升", html)
        self.assertIn('data-tone="neutral"', html)
        _no_placeholders(self, html)

    def test_show_forecast_false_hides_delta(self):
        data = _board_data(show_forecast=False, forecast_enable=False)
        html = poster_html.build_poster_html(data, style_name=BOARD_STYLE_NAME)
        self.assertNotIn("0.24~0.26", html)
        self.assertIn('<div class="v ink">7.99</div>', html)
        self.assertIn('<div class="u">元/升</div>', html)
        self.assertIn("单位：元/升", html)
        _no_placeholders(self, html)

    def test_direction_copy_up_flat_and_official(self):
        up = poster_html.build_poster_html(
            _board_data(
                prediction=_prediction(
                    direction="up", per_ton_min=180.0, per_ton_max=180.0
                ),
                fuels=[_row("92", "汽油", 7.99, "0.14", "up")],
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertIn('data-tone="up"', up)
        self.assertIn("预计上调", up)
        self.assertIn('<div class="v">↑ 0.14</div>', up)
        self.assertIn('<div class="u">元/升 · 现价 7.99</div>', up)
        self.assertIn("预测涨幅（元/升）", up)

        flat = poster_html.build_poster_html(
            _board_data(
                prediction=_prediction(
                    direction="flat", per_ton=None, per_ton_min=None, per_ton_max=None
                ),
                fuels=[_row("92", "汽油", 7.99, "搁浅", "flat")],
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertIn('data-tone="flat"', flat)
        self.assertIn("预计搁浅", flat)
        self.assertIn('<div class="v">搁浅</div>', flat)
        self.assertIn("预计搁浅（元/升）", flat)

        official = poster_html.build_poster_html(
            _board_data(
                prediction=_prediction(
                    tier="official",
                    direction="down",
                    per_ton=-320.0,
                    per_ton_min=None,
                    per_ton_max=None,
                    in_window=False,
                ),
                fuels=[_row("92", "汽油", 7.99, "0.25", "down")],
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertIn("官方公告", official)
        self.assertIn("已下调", official)
        self.assertIn("每吨下调 320 元", official)
        self.assertIn("12月25日生效", official)
        self.assertIn('<div class="boom-w"><div class="boom">已生效</div></div>', official)
        self.assertIn('<div class="v">↓ 0.25</div>', official)
        self.assertIn("公告降幅（元/升）", official)

    def test_announce_kind_uses_official_per_ton(self):
        """公告价签：每升变化由官方每吨幅度折算，不读 ShowAPI 的 before / change。"""
        data = _board_data(
            kind="announce",
            forecast_text="自 12月25日 零时起，汽油每吨下调 320 元，柴油每吨下调 300 元。",
            prediction=_prediction(tier="official", in_window=False),
            fuels=[
                {
                    "fuel": "92",
                    "label": "汽油",
                    "full_label": "92号汽油",
                    "price": 7.79,
                    "badge": "",
                    "badge_kind": "neutral",
                    "badge_text": "",
                    # ShowAPI 的「上一次调价」字段：故意填成与本次公告无关，价签必须忽略
                    "before": 7.99,
                    "change": -0.2,
                }
            ],
            countdown={"text_main": "", "text_sub": "", "days": None},
            official={
                "effective_date": "2026-12-25",
                "gas_per_ton": -320,
                "diesel_per_ton": -300,
            },
        )
        html = poster_html.build_poster_html(data, style_name=BOARD_STYLE_NAME)
        self.assertIn('data-kind="announce"', html)
        self.assertIn("调价公告", html)
        self.assertIn("国家发改委公告", html)
        self.assertIn("油价下调", html)
        self.assertIn("自 12月25日 零时起", html)
        # 爆炸贴：公告场景用「公告」，顶栏不重复渲染档位
        self.assertIn('<div class="boom-w"><div class="boom">公告</div></div>', html)
        self.assertNotIn('<span class="tier">', html)
        # 价签不出现「调前划线」，也不读 ShowAPI 的 change
        self.assertNotIn('class="was"', html)
        self.assertNotIn("调前", html)
        # 92#：汽油 320 元/吨 × 0.00079 = 0.25 元/升
        self.assertIn('<div class="v">↓ 0.25</div>', html)
        self.assertIn("元/升 · 现价 7.79", html)
        self.assertIn("公告幅度（元/升）", html)
        # 生效说明：数据日期 12-22 早于生效日 12-25
        self.assertIn("12月25日零时起", html)
        # 公告不出倒计时牌 / 加油建议
        self.assertNotIn('<section class="count">', html)
        self.assertNotIn('<section class="tips">', html)
        # 公告没有每吨幅度（official 与 prediction 都没有）→ 退化成「现价 + 元/升」
        degrade = poster_html.build_poster_html(
            _board_data(
                kind="announce",
                prediction=_prediction(
                    tier="official", in_window=False, window_date=None, per_ton=None
                ),
                fuels=[_row("92", "汽油", 7.99)],
                countdown={"text_main": "", "text_sub": "", "days": None},
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertIn('<div class="v ink">7.99</div>', degrade)
        self.assertIn('<div class="u">元/升</div>', degrade)
        self.assertIn("单位：元/升", degrade)
        self.assertNotIn('<section class="count">', degrade)
        _no_placeholders(self, html)
        _no_placeholders(self, degrade)

    def test_tags_ignore_showapi_before_and_change(self):
        """价签不读 ShowAPI 的 before / change（那是上一次调价的数据）。

        常规播报拿到这两个字段时仍显示预测幅度，不能切成「调前 → 调后」。
        """
        rows = [
            _row("92", "汽油", 7.99, "0.24~0.26", "down"),
            _row("95", "汽油", 8.49, "0.25~0.28", "down"),
        ]
        rows[0]["before"] = 7.79
        rows[0]["change"] = 0.20
        rows[1]["before"] = 8.29
        rows[1]["change"] = 0.20
        data = _board_data(kind="daily", fuels=rows, prediction=_prediction())
        html = poster_html.build_poster_html(data, style_name=BOARD_STYLE_NAME)
        self.assertIn('<div class="v">↓ 0.24~0.26</div>', html)
        self.assertIn("元/升 · 现价 7.99", html)
        self.assertNotIn('class="was"', html)
        self.assertNotIn("调前", html)
        _no_placeholders(self, html)

    def test_window_kind_has_no_price_table(self):
        data = _board_data(
            kind="window",
            fuels=[],
            source="卓创资讯、金联创",
            tail="以发改委公告为准",
        )
        html = poster_html.build_poster_html(
            data, style_name=BOARD_STYLE_NAME, date_str="2026-12-22"
        )
        self.assertIn('data-kind="window"', html)
        self.assertIn("主动查询", html)
        self.assertIn("调价窗口", html)
        # 窗口场景：窗口日期当主角（.burst.win），当前档位退到下方 tips 卡
        self.assertIn('<section class="burst win">', html)
        self.assertIn("窗口日期", html)
        self.assertIn("12 月 24 日", html)
        self.assertIn("距下次调价窗口还有 2 天", html)
        self.assertIn('<section class="tips">', html)
        self.assertIn("当前档位", html)
        self.assertIn("区间预测", html)
        self.assertIn("预测：每吨下调约 300–330 元", html)
        self.assertNotIn('<section class="tags">', html)
        self.assertNotIn('<section class="count">', html)
        self.assertIn('<div class="src">卓创资讯、金联创</div>', html)
        self.assertIn('<div class="tail">以发改委公告为准</div>', html)
        _no_placeholders(self, html)
        # 无预测（仅倒计时）：当前档位卡不渲染副行，顶栏补档位标签
        no_pred = poster_html.build_poster_html(
            _board_data(
                kind="window",
                fuels=[],
                prediction={"tier": "countdown", "direction": None},
            ),
            style_name=BOARD_STYLE_NAME,
            date_str="2026-12-22",
        )
        self.assertIn('<span class="tag">主动查询</span>', no_pred)
        self.assertIn('<span class="tier">仅倒计时</span>', no_pred)
        self.assertIn('<div class="tx">仅倒计时</div>', no_pred)
        self.assertNotIn('<div class="sub">', no_pred)
        _no_placeholders(self, no_pred)

    def test_trend_kind_uses_trend_block(self):
        data = _board_data(
            kind="trend",
            fuels=[],
            prediction={},
            trend={
                "year_month": "2026-11",
                "high": 8.12,
                "low": 7.88,
                "start": 8.05,
                "end": 7.91,
                "diff": "降 0.14",
                "direction": "down",
            },
            countdown={"text_main": "", "text_sub": "", "days": None},
        )
        html = poster_html.build_poster_html(data, style_name=BOARD_STYLE_NAME)
        self.assertIn('data-kind="trend"', html)
        self.assertIn("月度走势", html)
        self.assertIn("江苏油价月度走势", html)
        self.assertIn('<div class="d">2026-11</div>', html)
        # 走势主视觉：年月标签 + 涨跌结论 + 油号
        self.assertIn("2026-11", html)
        self.assertIn('<div class="h">降 0.14</div>', html)
        self.assertIn("92 号汽油 · 元/升", html)
        self.assertIn('<section class="tr-st">', html)
        self.assertIn("8.12", html)
        self.assertIn("7.88", html)
        self.assertIn("月初 <b>8.05</b>", html)
        self.assertIn("月末 <b>7.91</b>", html)
        self.assertIn("（降 0.14）", html)
        # 真实 provider 给的是数值 diff + diff_text 文案：有文案优先用文案，
        # 没有文案时按数值拼「涨 / 跌 / 持平」，不能把裸数字印在海报上。
        numeric = poster_html.build_poster_html(
            _board_data(
                kind="trend",
                fuels=[],
                prediction={},
                trend={
                    "year_month": "2026-11",
                    "high": 8.12,
                    "low": 7.88,
                    "start": 8.05,
                    "end": 7.91,
                    "diff": -0.14,
                    "diff_text": "跌 0.14",
                    "direction": "down",
                },
                countdown={"text_main": "", "text_sub": "", "days": None},
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertIn("（跌 0.14）", numeric)
        numeric_only = poster_html.build_poster_html(
            _board_data(
                kind="trend",
                fuels=[],
                prediction={},
                trend={
                    "year_month": "2026-11",
                    "high": 8.12,
                    "low": 7.88,
                    "start": 8.05,
                    "end": 7.91,
                    "diff": -0.14,
                    "direction": "down",
                },
                countdown={"text_main": "", "text_sub": "", "days": None},
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertIn("（跌 0.14）", numeric_only)
        self.assertNotIn("（-0.14）", numeric_only)
        # 月度走势不出价签 / 建议 / 当前档位卡 / 倒计时牌
        self.assertNotIn('<section class="tags">', html)
        self.assertNotIn('<section class="tips">', html)
        self.assertNotIn('<section class="count">', html)
        _no_placeholders(self, html)

    def test_trend_kind_without_history_shows_placeholder(self):
        html = poster_html.build_poster_html(
            _board_data(kind="trend", fuels=[], prediction={}, trend=None),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertIn("暂无历史价格数据", html)
        self.assertIn("暂无数据", html)
        self.assertIn('<div class="empty">', html)
        _no_placeholders(self, html)

    def test_empty_fuels_shows_empty_card(self):
        html = poster_html.build_poster_html(
            _board_data(fuels=[], prediction={}), style_name=BOARD_STYLE_NAME
        )
        self.assertIn("暂无油价数据", html)
        self.assertIn('<div class="empty">', html)
        _no_placeholders(self, html)

    def test_countdown_today_hides_days(self):
        data = _board_data(
            countdown={
                "text_main": "江苏：今天 24 时调价（12月24日）",
                "text_sub": "",
                "days": None,
            },
            prediction=_prediction(days_to_window=0),
        )
        html = poster_html.build_poster_html(
            data, style_name=BOARD_STYLE_NAME, date_str="2026-12-24"
        )
        self.assertIn("今天 24 时调价<small>12 月 24 日</small>", html)
        self.assertIn('<div class="n">今天<small>24时</small></div>', html)
        self.assertNotIn("0<small>天</small>", html)
        _no_placeholders(self, html)

    def test_countdown_hidden_when_window_unknown_or_past(self):
        unknown = poster_html.build_poster_html(
            _board_data(
                prediction=_prediction(window_date=None),
                countdown={"text_main": "下次调价窗口待定", "text_sub": "", "days": None},
            ),
            style_name=BOARD_STYLE_NAME,
            date_str="2026-12-22",
        )
        self.assertNotIn('<section class="count">', unknown)
        past = poster_html.build_poster_html(
            _board_data(prediction=_prediction(days_to_window=-1)),
            style_name=BOARD_STYLE_NAME,
            date_str="2026-12-25",
        )
        self.assertNotIn('<section class="count">', past)
        _no_placeholders(self, unknown)
        _no_placeholders(self, past)

    def test_dynamic_text_is_html_escaped(self):
        # /调价窗口：省份 / 来源 / 免责行
        window_html = poster_html.build_poster_html(
            _board_data(
                province='<江苏&"\'>',
                source='<script>alert(1)</script>',
                tail='<img src=x onerror="1">',
                kind="window",
                fuels=[],
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertNotIn("<script>alert", window_html)
        self.assertNotIn("<img", window_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", window_html)
        self.assertIn("&lt;img src=x onerror=&quot;1&quot;&gt;", window_html)
        _no_placeholders(self, window_html)
        # 公告：结论块副标题直接用 forecast_text
        announce_html = poster_html.build_poster_html(
            _board_data(
                kind="announce",
                forecast_text='<b>预测&"x"</b>',
                prediction=_prediction(tier="official", in_window=False),
                fuels=[],
            ),
            style_name=BOARD_STYLE_NAME,
        )
        self.assertNotIn("<b>预测", announce_html)
        self.assertIn("&lt;b&gt;预测&amp;&quot;x&quot;&lt;/b&gt;", announce_html)
        _no_placeholders(self, announce_html)

    def test_fuel_label_escaping_in_price_table(self):
        data = _board_data(fuels=[_row("92", '<b>油&"', 7.99, "0.24", "down")])
        html = poster_html.build_poster_html(data, style_name=BOARD_STYLE_NAME)
        self.assertNotIn("<b>油&", html)
        self.assertIn("&lt;b&gt;油&amp;&quot;", html)
        _no_placeholders(self, html)

    def test_advice_block_renders_structured_advice(self):
        data = _board_data(
            advice={
                "kind": "down",
                "window": "12月24日",
                "saving_summary": "按 50 升油箱估算，加满一箱省约 12 元",
            }
        )
        html = poster_html.build_poster_html(data, style_name=BOARD_STYLE_NAME)
        self.assertIn("非急需，等 12月24日 调价后再加", html)
        self.assertIn('<div class="sv">50升油箱加满省约 12 元</div>', html)
        _no_placeholders(self, html)


class CustomTemplateReplacementsTest(unittest.TestCase):
    """自定义模板仍走 _common_replacements（旧占位符保持可用）。"""

    def _data(self, **overrides):
        data = {
            "province": "江苏",
            "date": "2026-12-22",
            "fuels": [
                {
                    "fuel": "92",
                    "label": "92号汽油",
                    "price": 7.99,
                    "badge": "预测 ↓降约 0.24",
                    "badge_kind": "down",
                }
            ],
            "forecast_text": "预计每吨下调约 300 元",
            "countdown": {
                "text_main": "江苏：距下次调价窗口（12月24日 24时）还有",
                "text_sub": "天",
                "days": 2,
            },
            "show_forecast": True,
            "history": HISTORY,
        }
        data.update(overrides)
        return data

    def test_common_replacements_still_available(self):
        replacements = poster_html._common_replacements(
            self._data(), style_key="my_template"
        )
        self.assertEqual(replacements["style_key"], "my_template")
        self.assertEqual(replacements["row_count"], "1")
        self.assertIn("92号汽油", replacements["rows_html"])
        self.assertIn("预计每吨下调约 300 元", replacements["forecast_text"])
        self.assertEqual(replacements["cd_days"], "2")
        self.assertIn("<polyline", replacements["trend_svg"])
        # AI 背景占位符给静态空值（不再产生背景图层），不留字面量
        self.assertEqual(replacements["bg_class"], "no-bg")
        self.assertEqual(replacements["bg_layer_style"], "")
        # background_path 参数保留兼容，但不影响输出
        with_bg = poster_html._common_replacements(
            self._data(), style_key="my_template", background_path="/tmp/nope.png"
        )
        self.assertEqual(with_bg, replacements)

    def test_custom_template_renders_without_leftover_placeholders(self):
        template = (
            '<!DOCTYPE html><html><body class="{{bg_class}}">'
            '<div style="{{bg_layer_style}}">{{province}}</div>'
            "<div>{{rows_html}}</div>"
            "<div>{{forecast_text}}</div>"
            "<div>{{cd_line1}} / {{cd_line2}} / {{cd_days}}{{cd_unit}}</div>"
            "<div>{{trend_svg}}</div>"
            "</body></html>"
        )
        html = poster_html.build_custom_poster_html(
            template, self._data(), style_key="my_template", style_name="我的模板"
        )
        self.assertIn("92号汽油", html)
        self.assertIn("江苏", html)
        self.assertIn('class="no-bg"', html)
        _no_placeholders(self, html)

    def test_build_poster_html_uses_custom_template_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            template = (
                "<!DOCTYPE html><html><body><p>CUSTOM-ONLY</p>"
                "<div>{{rows_html}}</div></body></html>"
            )
            custom_styles.save_style(
                tmp, name="我的模板", html=template, width=1080, height=1920
            )
            html = poster_html.build_poster_html(
                self._data(), style_name="我的模板", data_dir=tmp
            )
            self.assertIn("CUSTOM-ONLY", html)
            self.assertIn("92号汽油", html)
            _no_placeholders(self, html)
            # 内置名不会走自定义模板
            builtin = poster_html.build_poster_html(
                self._data(), style_name=BOARD_STYLE_NAME, data_dir=tmp
            )
            self.assertNotIn("CUSTOM-ONLY", builtin)


class RenderPosterHtmlTest(unittest.IsolatedAsyncioTestCase):
    async def test_builtin_render_uses_750_and_full_page(self):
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
                full_page=False,
            ):
                captured["html"] = html_text
                captured["out_path"] = out_path
                captured["width"] = width
                captured["height"] = height
                captured["full_page"] = full_page
                captured["data_dir"] = data_dir
                with open(out_path, "wb") as handle:
                    handle.write(b"png-bytes")
                return True

            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=fake_render,
            ):
                for index, style_name in enumerate(
                    (BOARD_STYLE_NAME, "红色促销", "不存在的风格")
                ):
                    # 每种风格单独目录：三种风格解析到同一内置 key，缓存文件名相同，
                    # 共用目录会命中「已有文件直接复用」而不触发截图。
                    style_dir = os.path.join(tmp, f"style_{index}")
                    captured.clear()
                    path = await poster_html.render_poster_html(
                        _board_data(),
                        out_dir=style_dir,
                        style_name=style_name,
                        date_str="2026-12-22",
                        data_dir="D:/AstrBot/data/plugin_data/push_hub/provider_data/oil_price",
                    )
                    self.assertIsNotNone(path, style_name)
                    self.assertTrue(os.path.isfile(path))
                    self.assertEqual(os.path.dirname(path), style_dir)
                    self.assertRegex(
                        os.path.basename(path),
                        r"^poster_html_2026-12-22_江苏_[0-9a-f]{8}\.png$",
                    )
                    self.assertEqual(captured["width"], 750, style_name)
                    self.assertEqual(captured["height"], 750, style_name)
                    self.assertTrue(captured["full_page"], style_name)
                    self.assertEqual(
                        captured["data_dir"],
                        "D:/AstrBot/data/plugin_data/push_hub/provider_data/oil_price",
                    )
                    self.assertIn("<!DOCTYPE html>", captured["html"])
                    self.assertIn('<article class="poster"', captured["html"])
                    _no_placeholders(self, captured["html"], style_name)

    async def test_custom_style_render_uses_index_size_without_full_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "provider_data")
            os.makedirs(data_dir, exist_ok=True)
            template = (
                "<!DOCTYPE html><html><body><p>CUSTOM-ONLY</p>"
                "<div>{{rows_html}}</div></body></html>"
            )
            custom_styles.save_style(
                data_dir, name="我的模板", html=template, width=1080, height=1920
            )
            captured = {}

            async def fake_render(html_text, out_path, **kwargs):
                captured["html"] = html_text
                captured["kwargs"] = kwargs
                with open(out_path, "wb") as handle:
                    handle.write(b"png-bytes")
                return True

            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=fake_render,
            ):
                path = await poster_html.render_poster_html(
                    _board_data(),
                    out_dir=tmp,
                    style_name="我的模板",
                    date_str="2026-12-22",
                    data_dir=data_dir,
                )
            self.assertIsNotNone(path)
            self.assertEqual(captured["kwargs"]["width"], 1080)
            self.assertEqual(captured["kwargs"]["height"], 1920)
            self.assertNotIn("full_page", captured["kwargs"])
            self.assertIn("CUSTOM-ONLY", captured["html"])
            _no_placeholders(self, captured["html"])

    async def test_existing_file_reused_without_screenshot(self):
        with tempfile.TemporaryDirectory() as tmp:

            async def write_png(html_text, out_path, **kwargs):
                with open(out_path, "wb") as handle:
                    handle.write(b"cached-png")
                return True

            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=write_png),
            ):
                path1 = await poster_html.render_poster_html(
                    _board_data(),
                    out_dir=tmp,
                    style_name=BOARD_STYLE_NAME,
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
                    _board_data(),
                    out_dir=tmp,
                    style_name=BOARD_STYLE_NAME,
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
                    _board_data(),
                    out_dir=tmp,
                    style_name=BOARD_STYLE_NAME,
                    date_str="2026-12-22",
                )
                path_hist = await poster_html.render_poster_html(
                    _board_data(history=HISTORY),
                    out_dir=tmp,
                    style_name=BOARD_STYLE_NAME,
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
                        _board_data(), out_dir=tmp, style_name=BOARD_STYLE_NAME
                    )
                )
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=RuntimeError("chromium boom")),
            ):
                self.assertIsNone(
                    await poster_html.render_poster_html(
                        _board_data(), out_dir=tmp, style_name=BOARD_STYLE_NAME
                    )
                )

    async def test_build_exception_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                poster_html, "build_poster_html", side_effect=RuntimeError("tpl boom")
            ):
                self.assertIsNone(
                    await poster_html.render_poster_html(
                        _board_data(), out_dir=tmp, style_name=BOARD_STYLE_NAME
                    )
                )

    async def test_background_path_no_longer_injects_data_uri(self):
        with tempfile.TemporaryDirectory() as tmp:
            bg = os.path.join(tmp, "src.png")
            with open(bg, "wb") as handle:
                handle.write(b"aaaa")

            async def write_png(html_text, out_path, **kwargs):
                with open(out_path, "wb") as handle:
                    handle.write(b"png")
                return True

            out_dir = os.path.join(tmp, "out")
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=write_png),
            ) as render:
                path = await poster_html.render_poster_html(
                    _board_data(),
                    background_path=bg,
                    out_dir=out_dir,
                    style_name=BOARD_STYLE_NAME,
                    date_str="2026-12-22",
                )
            self.assertIsNotNone(path)
            html = render.await_args_list[0].args[0]
            self.assertNotIn("data:image/png;base64,", html)
            self.assertNotIn("has-bg", html)
            _no_placeholders(self, html)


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
