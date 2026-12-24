import importlib.util
import os
import tempfile
import time
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub import htmlshot
from astrbot_plugin_push_hub.hub.provider import Content
from astrbot_plugin_push_hub.providers.oil_price import (
    OilPriceProvider,
    poster,
    poster_html,
)
from astrbot_plugin_push_hub.providers.oil_price.params import DEFAULT_GEN_STYLES

HAS_PILLOW = importlib.util.find_spec("PIL") is not None


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


def _fake_render_poster(
    data, *, background_path=None, out_dir="", style_name="", date_str=""
):
    os.makedirs(out_dir, exist_ok=True)
    day = date_str or str(data.get("date") or "day")
    prov = str(data.get("province") or "province")
    path = os.path.join(out_dir, f"poster_{day}_{prov}_fake.png")
    with open(path, "wb") as handle:
        handle.write(b"fake-poster-" + str(style_name).encode("utf-8"))
    return path


def _write_bg(directory, name="bg.png", payload=b"fake-background-bytes"):
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


def _regular_meta(
    *,
    province="江苏",
    date_str="2026-12-22",
    show_forecast=True,
    in_window=True,
    prediction=None,
    fuels=None,
    prices=None,
):
    if prediction is None:
        prediction = {
            "tier": "range",
            "direction": "down",
            "window_date": "2026-12-24",
            "in_window": in_window,
            "per_ton": -315.0,
            "per_ton_min": -330.0,
            "per_ton_max": -300.0,
            "per_liter": {"92": -0.25, "95": -0.26, "98": -0.26, "0": -0.27},
        }
    if prices is None:
        prices = {
            "window_date": "2026-12-24",
            "fuels": {
                "92": {"price": 7.99},
                "95": {"price": 8.49},
                "98": {"price": 9.29},
                "0": {"price": 7.65},
            },
        }
    return {
        "form": "text_then_image",
        "kind": "regular",
        "province": province,
        "date": date_str,
        "fuels": fuels if fuels is not None else ["92", "95"],
        "show_forecast": show_forecast,
        "forced": False,
        "in_window": in_window,
        "prediction": prediction,
        "province_prices": prices,
    }


def _sample_poster_data(**overrides):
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
        "countdown": {
            "text_main": "江苏：距下次调价窗口（12月24日 24时）还有",
            "text_sub": "天",
            "days": 2,
        },
        "show_forecast": True,
    }
    data.update(overrides)
    return data


class PosterPaletteTest(unittest.TestCase):
    def test_five_palettes_declared(self):
        self.assertEqual(
            [p["name"] for p in poster.POSTER_PALETTES.values()],
            ["红色促销", "晴空卡通", "米白简约", "暖彩水彩", "深蓝夜色"],
        )
        for palette in poster.POSTER_PALETTES.values():
            for key in (
                "gradient",
                "title",
                "subtitle_bg",
                "subtitle_fg",
                "card_bg",
                "divider",
                "label_bg",
                "label_fg",
                "muted",
                "value",
                "badges",
                "forecast_bg",
                "forecast_fg",
                "countdown_bg",
                "countdown_fg",
                "countdown_accent",
            ):
                self.assertIn(key, palette)
            for kind in ("down", "up", "flat", "official", "neutral"):
                self.assertIn(kind, palette["badges"])

    def test_red_promo_label_colors_per_fuel_and_others_single(self):
        red = poster.POSTER_PALETTES["red_promo"]
        label_map = red.get("label_bg_map")
        self.assertIsInstance(label_map, dict)
        self.assertEqual(set(label_map), {"92", "95", "98", "0"})
        self.assertEqual(len(set(label_map.values())), 4)
        for color in label_map.values():
            self.assertEqual(len(color), 3)
            # 与白字保持明显对比（亮度不能过浅）
            brightness = 0.299 * color[0] + 0.587 * color[1] + 0.114 * color[2]
            self.assertLess(brightness, 180)
        for key, palette in poster.POSTER_PALETTES.items():
            if key == "red_promo":
                continue
            self.assertFalse(palette.get("label_bg_map"))

    def test_resolve_palette_names_and_aliases(self):
        self.assertEqual(poster.resolve_palette("红色促销")["key"], "red_promo")
        self.assertEqual(poster.resolve_palette("红金促销风")["key"], "red_promo")
        self.assertEqual(poster.resolve_palette("晴空卡通")["key"], "sky_cartoon")
        self.assertEqual(poster.resolve_palette("冰蓝霓虹风")["key"], "sky_cartoon")
        self.assertEqual(poster.resolve_palette("米白简约")["key"], "cream_minimal")
        self.assertEqual(poster.resolve_palette("暖彩水彩")["key"], "warm_watercolor")
        self.assertEqual(poster.resolve_palette("深蓝夜色")["key"], "deep_night")
        self.assertEqual(poster.resolve_palette("深色科技风")["key"], "deep_night")
        self.assertEqual(poster.resolve_palette("完全未知风格")["key"], "red_promo")
        self.assertEqual(poster.resolve_palette("")["key"], "red_promo")
        self.assertEqual(poster.resolve_palette(None)["key"], "red_promo")

    def test_resolve_poster_style_key_all_builtin_and_aliases(self):
        cases = {
            "红色促销": "red_promo",
            "红色促销风": "red_promo",
            "红金促销风": "red_promo",
            "red_promo": "red_promo",
            "晴空卡通": "sky_cartoon",
            "冰蓝霓虹风": "sky_cartoon",
            "sky_cartoon": "sky_cartoon",
            "米白简约": "cream_minimal",
            "cream_minimal": "cream_minimal",
            "暖彩水彩": "warm_watercolor",
            "warm_watercolor": "warm_watercolor",
            "深蓝夜色": "deep_night",
            "深色科技风": "deep_night",
            "deep_night": "deep_night",
            "手账种草风": "planner_journal",
            "手账风": "planner_journal",
            "planner_journal": "planner_journal",
            "汽车杂志风": "auto_magazine",
            "汽车杂志": "auto_magazine",
            "auto_magazine": "auto_magazine",
            "民生提醒风": "livelihood_notice",
            "民生提醒": "livelihood_notice",
            "livelihood_notice": "livelihood_notice",
            "通勤插画风格": "commute_illustration",
            "通勤插画": "commute_illustration",
            "commute_illustration": "commute_illustration",
            "国潮水墨风": "ink_guochao",
            "国潮水墨": "ink_guochao",
            "ink_guochao": "ink_guochao",
        }
        for style_name, expected in cases.items():
            self.assertEqual(
                poster.resolve_poster_style_key(style_name), expected, style_name
            )
        self.assertEqual(len(poster.POSTER_STYLE_KEYS), 10)
        self.assertEqual(set(cases.values()), set(poster.POSTER_STYLE_KEYS))
        self.assertEqual(poster.resolve_poster_style_key("完全未知风格"), "red_promo")
        self.assertEqual(poster.resolve_poster_style_key(""), "red_promo")
        self.assertEqual(poster.resolve_poster_style_key(None), "red_promo")

    def test_style_supports_ai_background(self):
        for name in (
            "红色促销",
            "晴空卡通",
            "米白简约",
            "暖彩水彩",
            "深蓝夜色",
            "red_promo",
            "sky_cartoon",
            "cream_minimal",
            "warm_watercolor",
            "deep_night",
            "红金促销风",
            "冰蓝霓虹风",
        ):
            self.assertTrue(poster.style_supports_ai_background(name), name)
        for name in (
            "手账种草风",
            "汽车杂志风",
            "民生提醒风",
            "通勤插画风格",
            "国潮水墨风",
            "手账风",
            "planner_journal",
            "auto_magazine",
            "livelihood_notice",
            "commute_illustration",
            "ink_guochao",
        ):
            self.assertFalse(poster.style_supports_ai_background(name), name)
        self.assertTrue(poster.style_supports_ai_background("极简红"))
        self.assertTrue(poster.style_supports_ai_background("完全未知风格"))

    def test_new_styles_pillow_palette_mapping(self):
        cases = {
            "手账种草风": "warm_watercolor",
            "planner_journal": "warm_watercolor",
            "汽车杂志风": "deep_night",
            "auto_magazine": "deep_night",
            "民生提醒风": "sky_cartoon",
            "livelihood_notice": "sky_cartoon",
            "通勤插画风格": "sky_cartoon",
            "commute_illustration": "sky_cartoon",
            "国潮水墨风": "cream_minimal",
            "ink_guochao": "cream_minimal",
        }
        for style_name, expected in cases.items():
            self.assertEqual(
                poster.resolve_palette(style_name)["key"], expected, style_name
            )
            self.assertEqual(
                poster.style_pillow_palette_key(style_name), expected, style_name
            )

    def test_background_prompt_presets_use_builtin_no_text_prompt(self):
        for name in ("红色促销", "晴空卡通", "米白简约", "暖彩水彩", "深蓝夜色"):
            prompt = poster.background_prompt_for_style(
                {"name": name, "prompt": "自定义文字"}
            )
            self.assertIn("只画背景和装饰插画", prompt)
            self.assertIn("绝对不要出现任何文字", prompt)
            self.assertIn("无任何文字", prompt)
            for word in ("数字", "字母", "符号", "标签", "卡片", "表格"):
                self.assertIn(word, prompt)
            # 顶部中央给程序叠加标题留白、装饰放两侧/角落、底部约下方四分之一
            self.assertIn("顶部中央保持简洁留白", prompt)
            self.assertTrue("顶部左右两侧" in prompt or "顶部两侧" in prompt, prompt)
            self.assertIn("画面中部", prompt)
            self.assertIn("底部约下方四分之一", prompt)
            self.assertNotIn("自定义文字", prompt)
        alias_prompt = poster.background_prompt_for_style(
            {"name": "红金促销风", "prompt": "旧风格"}
        )
        self.assertEqual(alias_prompt, poster.background_prompt_for_style("红色促销"))
        self.assertIn("警灯", alias_prompt)
        self.assertIn("加油站", alias_prompt)

    def test_normalize_rows_clears_badges_when_show_forecast_false(self):
        fuels = [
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
                "badge": "公告 ↑涨约 0.24",
                "badge_kind": "official",
            },
        ]
        off_rows = poster._normalize_rows({"show_forecast": False, "fuels": fuels})
        self.assertEqual(len(off_rows), 2)
        for row in off_rows:
            self.assertEqual(row["badge"], "")
            self.assertEqual(row["badge_kind"], "neutral")
            self.assertIn("fuel", row)
        on_rows = poster._normalize_rows({"show_forecast": True, "fuels": fuels})
        self.assertEqual(on_rows[0]["badge"], "预测 ↓降约 0.24~0.26")
        self.assertEqual(on_rows[0]["badge_kind"], "down")
        self.assertEqual(on_rows[1]["badge"], "公告 ↑涨约 0.24")
        self.assertEqual(on_rows[1]["badge_kind"], "official")
        default_rows = poster._normalize_rows({"fuels": fuels})
        self.assertEqual(default_rows[0]["badge"], "预测 ↓降约 0.24~0.26")

    def test_background_prompt_custom_style_appends_no_text_constraints(self):
        prompt = poster.background_prompt_for_style(
            {"name": "赛博霓虹", "prompt": "赛博朋克霓虹街景 {content}"}
        )
        self.assertIn("赛博朋克霓虹街景", prompt)
        self.assertIn("只画背景和装饰插画", prompt)
        self.assertIn("绝对不要出现任何文字", prompt)
        self.assertNotIn("{content}", prompt)

    def test_default_gen_styles_match_presets(self):
        names = [item["name"] for item in DEFAULT_GEN_STYLES]
        self.assertEqual(len(names), 10)
        self.assertEqual(names[:5], [p["name"] for p in poster.POSTER_PALETTES.values()])
        self.assertEqual(
            names[5:],
            ["手账种草风", "汽车杂志风", "民生提醒风", "通勤插画风格", "国潮水墨风"],
        )
        for item in DEFAULT_GEN_STYLES:
            prompt = poster.background_prompt_for_style(item)
            self.assertIn("只画背景和装饰插画", prompt)

    @unittest.skipIf(HAS_PILLOW, "Pillow 已安装")
    def test_render_poster_returns_none_without_pillow(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(
                poster.render_poster(
                    _sample_poster_data(), out_dir=tmp, style_name="红色促销"
                )
            )


class PosterLayoutTest(unittest.TestCase):
    def test_layout_constants_match_reference_budget(self):
        self.assertGreaterEqual(poster.MARGIN_X, 20)
        self.assertLessEqual(poster.MARGIN_X, 30)
        self.assertGreaterEqual(poster.CARD_TOP, 370)
        self.assertLessEqual(poster.CARD_TOP, 380)
        self.assertGreaterEqual(poster.BOTTOM_MARGIN, 22)
        self.assertLessEqual(poster.BOTTOM_MARGIN, 26)
        self.assertGreaterEqual(poster.COUNTDOWN_H, 148)
        self.assertLessEqual(poster.COUNTDOWN_H, 160)
        self.assertGreaterEqual(poster.BARS_GAP, 18)
        self.assertLessEqual(poster.BARS_GAP, 22)
        self.assertEqual(poster.FORECAST_FONT_SIZE, 40)
        self.assertGreaterEqual(poster.FORECAST_LINE_H, 52)
        self.assertLessEqual(poster.FORECAST_LINE_H, 56)
        # 4 行油号 + 2 行摘要：数据卡不越界、行高明显放大
        forecast_h = poster.FORECAST_PAD_V * 2 + poster.FORECAST_LINE_H * 2
        countdown_y1 = poster.CANVAS_H - poster.BOTTOM_MARGIN
        forecast_y0 = countdown_y1 - poster.COUNTDOWN_H - poster.BARS_GAP - forecast_h
        avail = forecast_y0 - poster.CARD_FORECAST_GAP - poster.CARD_TOP
        card_h, row_h = poster._compute_card_layout(4, avail, poster.CARD_PAD_V)
        self.assertLessEqual(
            poster.CARD_TOP + card_h,
            forecast_y0 - poster.CARD_FORECAST_GAP + 0.01,
        )
        self.assertGreaterEqual(row_h, 155)
        self.assertLessEqual(row_h, 185)

    def test_compute_card_layout_caps_and_fill(self):
        card_h, row_h = poster._compute_card_layout(0, 700.0, 14.0)
        self.assertEqual((card_h, row_h), (240.0, 0.0))
        card_h, row_h = poster._compute_card_layout(4, 700.0, 14.0)
        self.assertAlmostEqual(card_h, 700.0, places=3)
        self.assertAlmostEqual(row_h, (700.0 - 28.0) / 4.0, places=3)
        _, row3 = poster._compute_card_layout(3, 1400.0, 14.0)
        self.assertEqual(row3, 210.0)
        _, row2 = poster._compute_card_layout(2, 1400.0, 14.0)
        self.assertEqual(row2, 220.0)
        _, row1 = poster._compute_card_layout(1, 1400.0, 14.0)
        self.assertEqual(row1, 220.0)

    def test_split_countdown_main(self):
        self.assertEqual(
            poster._split_countdown_main("江苏：距下次调价窗口（12月24日 24时）还有"),
            ("江苏：距下次调价窗口", "（12月24日 24时）还有"),
        )
        self.assertEqual(
            poster._split_countdown_main("距下次调价还有"), ("距下次调价还有", "")
        )
        self.assertEqual(poster._split_countdown_main(""), ("", ""))
        self.assertEqual(poster._split_countdown_main("（无前缀）"), ("（无前缀）", ""))

    def test_countdown_day_size(self):
        self.assertEqual(poster._countdown_day_size("2"), 104)
        self.assertEqual(poster._countdown_day_size("13"), 94)
        self.assertLessEqual(poster._countdown_day_size("123"), 94)
        self.assertGreaterEqual(poster._countdown_day_size("123456"), 56)


@unittest.skipUnless(HAS_PILLOW, "Pillow 未安装，海报渲染按约定降级 None")
class PosterRenderTest(unittest.TestCase):
    def _render(self, data, tmp, style_name="红色促销", background_path=None):
        path = poster.render_poster(
            data,
            background_path=background_path,
            out_dir=tmp,
            style_name=style_name,
            date_str=str(data.get("date") or "2026-12-22"),
        )
        self.assertIsNotNone(path)
        self.assertTrue(os.path.isfile(path))
        self.assertGreater(os.path.getsize(path), 0)
        return path

    def test_all_five_palettes_render_1080x1440_png(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            for name in ("红色促销", "晴空卡通", "米白简约", "暖彩水彩", "深蓝夜色"):
                path = self._render(_sample_poster_data(), tmp, style_name=name)
                self.assertRegex(
                    os.path.basename(path),
                    r"^poster_2026-12-22_江苏_[0-9a-f]{8}\.png$",
                )
                with Image.open(path) as img:
                    self.assertEqual(img.size, (1080, 1440))
                    rgb = img.convert("RGB")
                    colors = rgb.getcolors(maxcolors=300000) or []
                    self.assertGreater(len(colors), 20)
                    # 卡片区域与背景角点颜色应不同（不透明数据卡覆盖背景）
                    self.assertNotEqual(rgb.getpixel((540, 520)), rgb.getpixel((4, 4)))
                    # 底部锚定：倒计时条贴近底边（y≈1264-1416），底边距仍露出背景
                    self.assertNotEqual(
                        rgb.getpixel((540, 1340)), rgb.getpixel((540, 1436))
                    )

    def test_fuel_count_and_badge_kinds_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            variants = [
                {
                    "fuel": "92",
                    "label": "92号汽油",
                    "price": 7.99,
                    "badge": "预测 ↓降约 0.23",
                    "badge_kind": "down",
                },
                {
                    "fuel": "95",
                    "label": "95号汽油",
                    "price": 8.49,
                    "badge": "预测 ↑涨约 0.24",
                    "badge_kind": "up",
                },
                {
                    "fuel": "98",
                    "label": "98号汽油",
                    "price": 9.29,
                    "badge": "预计搁浅",
                    "badge_kind": "flat",
                },
                {
                    "fuel": "0",
                    "label": "0号柴油",
                    "price": 7.65,
                    "badge": "公告 ↓降约 0.23",
                    "badge_kind": "official",
                },
                {
                    "fuel": "0",
                    "label": "0号柴油",
                    "price": 7.65,
                    "badge": "",
                    "badge_kind": "neutral",
                },
            ]
            for count in (1, 2, 4):
                path = self._render(_sample_poster_data(fuels=variants[:count]), tmp)
                self.assertTrue(os.path.isfile(path))
            for item in variants:
                path = self._render(
                    _sample_poster_data(fuels=[item]), tmp, style_name="晴空卡通"
                )
                self.assertTrue(os.path.isfile(path))

    def test_empty_fuels_and_no_countdown_and_forecast_off_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._render(
                _sample_poster_data(
                    fuels=[],
                    countdown=None,
                    forecast_text="未开启预测展示",
                    show_forecast=False,
                ),
                tmp,
                style_name="米白简约",
            )
            self.assertTrue(os.path.isfile(path))
            path2 = self._render(
                _sample_poster_data(
                    countdown={
                        "text_main": "下次调价窗口待定",
                        "text_sub": "",
                        "days": None,
                    },
                ),
                tmp,
                style_name="深蓝夜色",
            )
            self.assertTrue(os.path.isfile(path2))

    def test_long_text_and_long_province_do_not_overflow_or_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = _sample_poster_data(
                province="内蒙古自治区呼和浩特特别长省份名称",
                forecast_text=(
                    "预计每吨下调约 300–330 元，以发改委公告为准；"
                    "本段为超长预测摘要用于验证自动换行最多两行并在末尾省略截断不会溢出边界"
                    "也不会与下方倒计时条重叠"
                ),
                fuels=[
                    {
                        "fuel": "92",
                        "label": "92号汽油超长标签名称测试",
                        "price": 7.99,
                        "badge": "预测 ↓降约 0.22~0.26 超长预测徽章文本测试",
                        "badge_kind": "down",
                    }
                ],
                countdown={
                    "text_main": "内蒙古：距下次调价窗口（12月24日 24时）还有",
                    "text_sub": "天",
                    "days": 12,
                },
            )
            for name in ("红色促销", "深蓝夜色"):
                path = self._render(data, tmp, style_name=name)
                self.assertTrue(os.path.isfile(path))

    def test_ai_background_is_cover_pasted(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            bg_path = os.path.join(tmp, "ai_bg.png")
            Image.new("RGB", (600, 1200), (12, 34, 56)).save(bg_path, "PNG")
            path = self._render(
                _sample_poster_data(), tmp, style_name="暖彩水彩", background_path=bg_path
            )
            with Image.open(path) as img:
                rgb = img.convert("RGB")
                self.assertEqual(rgb.size, (1080, 1440))
                # 角落保持 AI 背景色（未被卡片覆盖）
                self.assertEqual(rgb.getpixel((4, 4)), (12, 34, 56))


class OilPosterDataTest(unittest.TestCase):
    def setUp(self):
        self.provider = OilPriceProvider()

    def test_badge_texts_and_kinds(self):
        cases = [
            (
                {
                    "tier": "range",
                    "direction": "down",
                    "per_ton_min": -300.0,
                    "per_ton_max": -330.0,
                    "per_liter": {"92": -0.25},
                    "window_date": "2026-12-24",
                },
                "预测 ↓降约 0.24~0.26",
                "down",
            ),
            (
                {
                    "tier": "direction",
                    "direction": "up",
                    "per_liter": {"92": 0.24},
                    "window_date": "2026-12-24",
                },
                "预测 ↑涨",
                "up",
            ),
            (
                {
                    "tier": "range",
                    "direction": "flat",
                    "window_date": "2026-12-24",
                },
                "预计搁浅",
                "flat",
            ),
            (
                {
                    "tier": "official",
                    "direction": "down",
                    "per_ton": -290.0,
                    "per_liter": {"92": -0.23},
                    "window_date": "2026-12-24",
                },
                "公告 ↓降约 0.23",
                "official",
            ),
            (
                {"tier": "direction", "direction": "down", "window_date": "2026-12-24"},
                "预测 ↓降",
                "down",
            ),
            (
                {"tier": "countdown", "window_date": "2026-12-24"},
                "",
                "neutral",
            ),
        ]
        for prediction, expected_badge, expected_kind in cases:
            meta = _regular_meta(prediction=prediction, fuels=["92"])
            data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
            row = data["fuels"][0]
            self.assertEqual(row["label"], "92号汽油")
            self.assertEqual(row["badge"], expected_badge)
            self.assertEqual(row["badge_kind"], expected_kind)

    def test_show_forecast_false_hides_badges_and_summary(self):
        meta = _regular_meta(show_forecast=False)
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertFalse(data["show_forecast"])
        for row in data["fuels"]:
            self.assertEqual(row["badge"], "")
            self.assertEqual(row["badge_kind"], "neutral")
        self.assertEqual(data["forecast_text"], "未开启预测展示")

    def test_in_window_without_summary_and_no_window_date(self):
        prediction = {"tier": "countdown", "window_date": None}
        prices = {"fuels": {"92": {"price": 7.99}}}
        meta = _regular_meta(
            prediction=prediction,
            prices=prices,
            fuels=["92"],
            in_window=True,
        )
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(data["forecast_text"], "当前非调价窗口期，暂无调价预测")
        self.assertEqual(data["countdown"]["text_main"], "下次调价窗口待定")
        self.assertIsNone(data["countdown"]["days"])

    def test_countdown_text_and_days(self):
        meta = _regular_meta()
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(
            data["countdown"]["text_main"],
            "江苏：距下次调价窗口（12月24日 24时）还有",
        )
        self.assertEqual(data["countdown"]["text_sub"], "天")
        self.assertEqual(data["countdown"]["days"], 2)

    def test_countdown_today_text_and_no_days(self):
        meta = _regular_meta()
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
        self.assertEqual(
            data["countdown"]["text_main"],
            "江苏：今天 24 时调价（12月24日）",
        )
        self.assertEqual(data["countdown"]["text_sub"], "")
        self.assertIsNone(data["countdown"]["days"])
        # 窗口日已过：保持默认待定文案
        past = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 25))
        self.assertEqual(past["countdown"]["text_main"], "下次调价窗口待定")
        self.assertIsNone(past["countdown"]["days"])

    def test_empty_prices_gives_empty_fuels(self):
        meta = _regular_meta(prices={"fuels": {}}, fuels=["92"])
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        self.assertEqual(data["fuels"], [])

    def test_official_effective_day_outside_window_keeps_badges_and_summary(self):
        prediction = {
            "tier": "official",
            "direction": "down",
            "window_date": "2026-12-23",
            "in_window": False,
            "per_ton": -320.0,
            "per_liter": {"92": -0.25, "95": -0.25},
        }
        meta = _regular_meta(
            prediction=prediction,
            in_window=False,
            date_str="2026-12-24",
            fuels=["92", "95"],
        )
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
        self.assertEqual(data["fuels"][0]["badge"], "公告 ↓降约 0.25")
        self.assertEqual(data["fuels"][0]["badge_kind"], "official")
        self.assertEqual(data["fuels"][1]["badge"], "公告 ↓降约 0.25")
        self.assertEqual(data["fuels"][1]["badge_kind"], "official")
        self.assertEqual(
            data["forecast_text"],
            "官方公告：每吨下调 320 元（12月24日生效）",
        )
        # meta["in_window"] 仍保持 False 语义
        self.assertFalse(data["prediction"]["in_window"])

    def test_non_official_outside_window_hides_badges_and_summary(self):
        cases = (
            (
                "range",
                {
                    "tier": "range",
                    "direction": "down",
                    "window_date": "2026-12-23",
                    "in_window": False,
                    "per_ton": -320.0,
                    "per_liter": {"92": -0.25},
                },
            ),
            (
                "direction",
                {
                    "tier": "direction",
                    "direction": "up",
                    "window_date": "2026-12-23",
                    "in_window": False,
                    "per_liter": {},
                },
            ),
            (
                "countdown",
                {
                    "tier": "countdown",
                    "direction": None,
                    "window_date": "2026-12-23",
                    "in_window": False,
                },
            ),
        )
        for label, prediction in cases:
            meta = _regular_meta(
                prediction=prediction,
                in_window=False,
                date_str="2026-12-24",
                fuels=["92"],
            )
            data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
            self.assertEqual(data["fuels"][0]["badge"], "", label)
            self.assertEqual(data["fuels"][0]["badge_kind"], "neutral", label)
            self.assertEqual(
                data["forecast_text"],
                "当前非调价窗口期，暂无调价预测",
                label,
            )

    def test_poster_data_includes_prediction_subset(self):
        meta = _regular_meta()
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        pred = data["prediction"]
        self.assertEqual(pred["tier"], "range")
        self.assertEqual(pred["direction"], "down")
        self.assertEqual(pred["per_ton"], -315.0)
        self.assertEqual(pred["per_ton_min"], -330.0)
        self.assertEqual(pred["per_ton_max"], -300.0)
        self.assertEqual(pred["per_liter"]["92"], -0.25)
        self.assertEqual(pred["window_date"], "2026-12-24")
        self.assertTrue(pred["in_window"])
        self.assertEqual(pred["days_to_window"], 2)
        empty = self.provider._build_poster_data(
            _regular_meta(prediction={}, in_window=False),
            date_obj=date(2026, 12, 22),
        )
        ep = empty["prediction"]
        self.assertEqual(ep["tier"], "")
        self.assertIsNone(ep["direction"])
        self.assertIsNone(ep["per_ton"])
        self.assertIsNone(ep["per_ton_min"])
        self.assertIsNone(ep["per_ton_max"])
        self.assertEqual(ep["per_liter"], {})
        self.assertIsNone(ep["window_date"])
        self.assertFalse(ep["in_window"])
        self.assertIsNone(ep["days_to_window"])

    def test_forced_push_meta_in_window_overrides_prediction_flag(self):
        prediction = {
            "tier": "range",
            "direction": "down",
            "window_date": "2026-12-24",
            "in_window": False,
            "per_ton": -315.0,
            "per_ton_min": -330.0,
            "per_ton_max": -300.0,
            "per_liter": {"92": -0.25},
        }
        meta = _regular_meta(prediction=prediction, in_window=True)
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 22))
        # 强制推送时以 meta.in_window 为准，避免 HTML 海报 has_pred=False
        self.assertTrue(data["prediction"]["in_window"])
        self.assertEqual(data["fuels"][0]["badge_kind"], "down")
        self.assertTrue(data["fuels"][0]["badge"])
        self.assertNotEqual(data["forecast_text"], "未开启预测展示")


class OilPosterIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 默认让 HTML 渲染返回 None，既有用例继续验证 Pillow 回退链路
        patcher = mock.patch.object(
            poster_html, "render_poster_html", new=mock.AsyncMock(return_value=None)
        )
        self.html_render = patcher.start()
        self.addCleanup(patcher.stop)
        # 默认认为渲染引擎就绪；引擎未就绪/异常回退用例单独覆盖
        ready_patcher = mock.patch.object(htmlshot, "engine_ready", return_value=True)
        ready_patcher.start()
        self.addCleanup(ready_patcher.stop)

    async def test_render_oil_poster_prefers_html_when_html_succeeds(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            posters_dir = os.path.join(provider_dir, "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(
                posters_dir, "poster_html_2026-12-22_江苏_abcd1234.png"
            )
            with open(html_path, "wb") as handle:
                handle.write(b"html-png")
            html_mock = mock.AsyncMock(return_value=html_path)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(poster_html, "render_poster_html", new=html_mock),
                mock.patch.object(
                    poster,
                    "render_poster",
                    new=mock.Mock(side_effect=AssertionError("HTML 成功不应回退 Pillow")),
                ),
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            self.assertEqual(path, html_path)
            html_mock.assert_awaited_once()
            args, kwargs = html_mock.call_args
            data = args[0]
            self.assertEqual(data["province"], "江苏")
            self.assertEqual(
                [row["label"] for row in data["fuels"]], ["92号汽油", "95号汽油"]
            )
            self.assertEqual(kwargs["out_dir"], posters_dir)
            self.assertEqual(kwargs["style_name"], "红色促销")
            self.assertEqual(kwargs["date_str"], "2026-12-22")
            self.assertEqual(kwargs["data_dir"], provider_dir)
            self.assertIsNone(kwargs["background_path"])
            self.assertEqual(data["history"], [])

    async def test_render_oil_poster_injects_history_points(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        records = [
            {
                "date": f"2026-12-{day:02d}",
                "fuels": {
                    "92": {"price": 7.5 + day * 0.03},
                    "95": {"price": 8.0 + day * 0.03},
                },
            }
            for day in range(1, 19)
        ]
        records.insert(0, {"date": "", "fuels": {"92": {"price": 9.99}}})
        state.set("oil_price", "history:江苏", records)
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            ok_path = os.path.join(tmp, "ok.png")
            html_mock = mock.AsyncMock(return_value=ok_path)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(poster_html, "render_poster_html", new=html_mock),
            ):
                await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            data = html_mock.call_args.args[0]
            history = data["history"]
            # 只保留最近 14 个有效点（跳过缺日期/非法项），优先取 92 价格
            self.assertEqual(len(history), 14)
            self.assertEqual(history[-1]["date"], "2026-12-18")
            self.assertAlmostEqual(history[-1]["price"], 7.5 + 18 * 0.03, places=3)
            self.assertEqual(history[0]["date"], "2026-12-05")
            self.assertNotIn("2026-12-01", [p["date"] for p in history])

    async def test_render_oil_poster_history_falls_back_to_first_fuel(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        state.set(
            "oil_price",
            "history:江苏",
            [
                {
                    "date": "2026-12-20",
                    "fuels": {"95": {"price": 8.42}, "0": {"price": 7.6}},
                },
                {
                    "date": "2026-12-21",
                    "fuels": {"95": {"price": 8.49}, "0": {"price": 7.65}},
                },
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            ok_path = os.path.join(tmp, "ok.png")
            with open(ok_path, "wb") as handle:
                handle.write(b"png")
            html_mock = mock.AsyncMock(return_value=ok_path)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(poster_html, "render_poster_html", new=html_mock),
            ):
                await provider._render_oil_poster(
                    _regular_meta(fuels=["95", "0"]),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            data = html_mock.call_args.args[0]
            self.assertEqual(
                data["history"],
                [
                    {"date": "2026-12-20", "price": 8.42},
                    {"date": "2026-12-21", "price": 8.49},
                ],
            )

    async def test_render_oil_poster_history_read_failure_is_safe(self):
        provider = OilPriceProvider(context=SimpleNamespace())

        class BrokenHistoryState(FakeState):
            def get(self, provider_id, key, default=None):
                if str(key).startswith("history:"):
                    raise RuntimeError("state boom")
                return super().get(provider_id, key, default)

        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            ok_path = os.path.join(tmp, "ok.png")
            with open(ok_path, "wb") as handle:
                handle.write(b"png")
            html_mock = mock.AsyncMock(return_value=ok_path)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(poster_html, "render_poster_html", new=html_mock),
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=BrokenHistoryState(),
                )
            self.assertEqual(path, ok_path)
            self.assertEqual(html_mock.call_args.args[0]["history"], [])

    async def test_render_oil_poster_skips_ai_when_platform_image_disabled(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        prefs = SimpleNamespace(
            image_settings=lambda: {
                "enable": False,
                "service": "svc",
                "aspect_ratio": "3:4",
                "timeout": 30,
            }
        )
        ctx_for_settings = SimpleNamespace(prefs=prefs)
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    side_effect=AssertionError("enable=False 不应检查生图服务"),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(side_effect=AssertionError("enable=False 不应生图")),
                ),
                mock.patch.object(
                    poster, "render_poster", side_effect=_fake_render_poster
                ) as pillow,
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=ctx_for_settings,
                    state=state,
                )
            pillow.assert_called_once()
            self.assertTrue(path and os.path.isfile(path))

    async def test_render_oil_poster_falls_back_to_pillow_when_html_none(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(
                    poster, "render_poster", side_effect=_fake_render_poster
                ) as pillow,
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            self.html_render.assert_awaited_once()
            pillow.assert_called_once()
            self.assertTrue(path and os.path.isfile(path))
            self.assertIn("poster_2026-12-22_江苏_fake.png", os.path.basename(path))

    async def test_render_oil_poster_skips_html_when_engine_not_ready(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            with (
                mock.patch.object(htmlshot, "engine_ready", return_value=False),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(
                    poster_html,
                    "render_poster_html",
                    new=mock.AsyncMock(
                        side_effect=AssertionError("引擎未就绪不应调用 HTML")
                    ),
                ) as html_mock,
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.logger.warning"
                ) as warn,
                mock.patch.object(
                    poster, "render_poster", side_effect=_fake_render_poster
                ) as pillow,
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            html_mock.assert_not_awaited()
            pillow.assert_called_once()
            warn.assert_not_called()
            self.assertTrue(path and os.path.isfile(path))
            self.assertIn("poster_2026-12-22_江苏_fake.png", os.path.basename(path))

    async def test_render_oil_poster_engine_ready_error_falls_back_to_pillow(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            with (
                mock.patch.object(
                    htmlshot, "engine_ready", side_effect=RuntimeError("boom")
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(
                    poster_html,
                    "render_poster_html",
                    new=mock.AsyncMock(
                        side_effect=AssertionError("引擎检查异常不应调用 HTML")
                    ),
                ) as html_mock,
                mock.patch.object(
                    poster, "render_poster", side_effect=_fake_render_poster
                ) as pillow,
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            html_mock.assert_not_awaited()
            pillow.assert_called_once()
            self.assertTrue(path and os.path.isfile(path))

    async def test_render_oil_poster_html_exception_falls_back_when_engine_ready(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            with (
                mock.patch.object(htmlshot, "engine_ready", return_value=True),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch.object(
                    poster_html,
                    "render_poster_html",
                    new=mock.AsyncMock(side_effect=RuntimeError("chromium crashed")),
                ) as html_mock,
                mock.patch.object(
                    poster, "render_poster", side_effect=_fake_render_poster
                ) as pillow,
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "fixed"},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            html_mock.assert_awaited_once()
            pillow.assert_called_once()
            self.assertTrue(path and os.path.isfile(path))

    async def test_new_html_style_skips_ai_background_and_cache(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        styles = [
            ("手账种草风", "warm_watercolor"),
            ("汽车杂志风", "deep_night"),
            ("民生提醒风", "sky_cartoon"),
            ("通勤插画风格", "sky_cartoon"),
            ("国潮水墨风", "cream_minimal"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            posters_dir = os.path.join(provider_dir, "posters")
            os.makedirs(posters_dir, exist_ok=True)
            for _, palette_key in styles:
                # 即使旧色板同名背景缓存存在，新风格也不应读取
                _write_bg(posters_dir, f"bg_{palette_key}_2026-12-22.png")
            captured = {}

            def fake_render(
                data, *, background_path=None, out_dir="", style_name="", date_str=""
            ):
                captured["background_path"] = background_path
                captured["style_name"] = style_name
                return _fake_render_poster(
                    data,
                    background_path=background_path,
                    out_dir=out_dir,
                    style_name=style_name,
                    date_str=date_str,
                )

            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ) as available,
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=None),
                ) as generate,
                mock.patch.object(poster, "render_poster", side_effect=fake_render),
            ):
                for style_name, _ in styles:
                    config = {
                        "gen_style_mode": "fixed",
                        "gen_styles": [
                            {
                                "name": style_name,
                                "prompt": "内置 HTML 模板，自带背景与装饰",
                                "enabled": True,
                            }
                        ],
                    }
                    path = await provider._render_oil_poster(
                        _regular_meta(),
                        data_dir=provider_dir,
                        config=config,
                        ctx_for_settings=SimpleNamespace(),
                        state=state,
                    )
                    self.assertTrue(path and os.path.isfile(path))
                    self.assertIsNone(captured["background_path"])
                    self.assertEqual(captured["style_name"], style_name)
            generate.assert_not_awaited()
            available.assert_not_called()

    async def test_render_oil_poster_caches_background_per_day(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            bg_file = _write_bg(tmp, "ai-bg.png")
            captured = {}

            def fake_render(
                data, *, background_path=None, out_dir="", style_name="", date_str=""
            ):
                captured["data"] = data
                captured["background_path"] = background_path
                captured["out_dir"] = out_dir
                captured["style_name"] = style_name
                return _fake_render_poster(
                    data,
                    background_path=background_path,
                    out_dir=out_dir,
                    style_name=style_name,
                    date_str=date_str,
                )

            config = {"gen_style_mode": "fixed"}
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=bg_file),
                ) as generate,
                mock.patch.object(poster, "render_poster", side_effect=fake_render),
            ):
                meta = _regular_meta()
                path1 = await provider._render_oil_poster(
                    meta,
                    data_dir=provider_dir,
                    config=config,
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
                path2 = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config=config,
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
                meta_next = _regular_meta(date_str="2026-12-23")
                path3 = await provider._render_oil_poster(
                    meta_next,
                    data_dir=provider_dir,
                    config=config,
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            self.assertTrue(path1 and os.path.isfile(path1))
            self.assertTrue(path2 and os.path.isfile(path2))
            self.assertTrue(path3 and os.path.isfile(path3))
            # 同一天第二张复用背景缓存；跨天重新生成
            self.assertEqual(generate.await_count, 2)
            posters_dir = os.path.join(provider_dir, "posters")
            self.assertTrue(
                os.path.isfile(os.path.join(posters_dir, "bg_red_promo_2026-12-22.png"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(posters_dir, "bg_red_promo_2026-12-23.png"))
            )
            self.assertEqual(meta["poster_style"], "红色促销")
            self.assertEqual(state.get("oil_price", "last_style"), "红色促销")
            self.assertEqual(captured["out_dir"], posters_dir)
            self.assertEqual(os.path.dirname(path1), posters_dir)
            data = captured["data"]
            self.assertEqual(
                [row["label"] for row in data["fuels"]], ["92号汽油", "95号汽油"]
            )
            self.assertEqual(data["fuels"][0]["badge"], "预测 ↓降约 0.24~0.26")
            bg_prompt = generate.await_args_list[0].args[1]
            self.assertIn("只画背景和装饰插画", bg_prompt)
            self.assertIn("绝对不要出现任何文字", bg_prompt)
            self.assertIn("警灯", bg_prompt)

    async def test_render_oil_poster_rotates_styles_and_last_style(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            bg_file = _write_bg(tmp, "ai-bg.png")
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=bg_file),
                ),
                mock.patch.object(poster, "render_poster", side_effect=_fake_render_poster),
            ):
                await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "rotate", "gen_styles": []},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
                self.assertEqual(state.get("oil_price", "last_style"), "红色促销")
                await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={"gen_style_mode": "rotate", "gen_styles": []},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
                self.assertEqual(state.get("oil_price", "last_style"), "晴空卡通")
            posters_dir = os.path.join(provider_dir, "posters")
            self.assertTrue(
                os.path.isfile(os.path.join(posters_dir, "bg_red_promo_2026-12-22.png"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(posters_dir, "bg_sky_cartoon_2026-12-22.png"))
            )

    async def test_ai_background_failure_uses_fallback_and_no_cache(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            captured = {}

            def fake_render(
                data, *, background_path=None, out_dir="", style_name="", date_str=""
            ):
                captured["background_path"] = background_path
                return _fake_render_poster(
                    data,
                    background_path=background_path,
                    out_dir=out_dir,
                    style_name=style_name,
                    date_str=date_str,
                )

            for generate in (
                mock.AsyncMock(return_value=None),
                mock.AsyncMock(side_effect=RuntimeError("timeout")),
            ):
                with (
                    mock.patch(
                        "astrbot_plugin_push_hub.hub.imagegen.image_available",
                        return_value=True,
                    ),
                    mock.patch(
                        "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                        new=generate,
                    ),
                    mock.patch.object(poster, "render_poster", side_effect=fake_render),
                ):
                    path = await provider._render_oil_poster(
                        _regular_meta(),
                        data_dir=provider_dir,
                        config={},
                        ctx_for_settings=SimpleNamespace(),
                        state=state,
                    )
                self.assertTrue(path and os.path.isfile(path))
                self.assertIsNone(captured["background_path"])
                posters_dir = os.path.join(provider_dir, "posters")
                self.assertFalse(
                    os.path.isfile(os.path.join(posters_dir, "bg_red_promo_2026-12-22.png"))
                )

    async def test_ai_unavailable_skips_generate_and_uses_fallback(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(side_effect=AssertionError("不可用时不应调用生图")),
                ) as generate,
                mock.patch.object(poster, "render_poster", side_effect=_fake_render_poster),
            ):
                path = await provider._render_oil_poster(
                    _regular_meta(),
                    data_dir=provider_dir,
                    config={},
                    ctx_for_settings=SimpleNamespace(),
                    state=state,
                )
            self.assertTrue(path and os.path.isfile(path))
            generate.assert_not_called()

    async def test_render_image_returns_file_and_respects_form(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        state = FakeState()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "oil_price")
            bg_file = _write_bg(tmp, "ai-bg.png")
            ctx = SimpleNamespace(
                config={"gen_style_mode": "fixed"},
                state=state,
                data_dir=provider_dir,
            )
            content = Content(
                provider_id="oil_price",
                content_key="k",
                date="2026-12-22",
                text="text",
                meta=_regular_meta(date_str=""),
            )
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=bg_file),
                ) as generate,
                mock.patch.object(poster, "render_poster", side_effect=_fake_render_poster),
            ):
                path = await provider.render_image(content, ctx)
            self.assertTrue(path and os.path.isfile(path))
            self.assertEqual(state.get("oil_price", "last_style"), "红色促销")
            self.assertEqual(content.meta["poster_style"], "红色促销")
            generate.assert_awaited_once()
            prompt = generate.call_args.args[1]
            self.assertIn("只画背景和装饰插画", prompt)
            self.assertIn("警灯", prompt)

            # text_only / 非 regular 不渲染
            content.meta = dict(_regular_meta(), form="text_only")
            self.assertIsNone(await provider.render_image(content, ctx))
            content.meta = {"kind": "monthly", "form": "image_only"}
            self.assertIsNone(await provider.render_image(content, ctx))

    async def test_render_image_exception_returns_none(self):
        provider = OilPriceProvider(context=SimpleNamespace())
        content = Content(
            provider_id="oil_price",
            content_key="k",
            date="2026-12-22",
            text="text",
            meta=_regular_meta(),
        )
        with mock.patch.object(
            provider,
            "_render_oil_poster",
            new=mock.AsyncMock(side_effect=RuntimeError("boom")),
        ):
            self.assertIsNone(
                await provider.render_image(
                    content, SimpleNamespace(config={}, state=None, data_dir="")
                )
            )


class PosterCacheCleanupTest(unittest.TestCase):
    def test_cleanup_removes_old_and_excess_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = os.path.join(tmp, "poster_2020-01-01_甲_aaaaaaaa.png")
            keep_path = os.path.join(tmp, "poster_html_2026-12-22_乙_bbbbbbbb.png")
            other_path = os.path.join(tmp, "custom_keep.png")
            for path in (old_path, keep_path, other_path):
                with open(path, "wb") as handle:
                    handle.write(b"x")
            old_time = time.time() - 40 * 86400
            os.utime(old_path, (old_time, old_time))
            removed = poster.cleanup_poster_cache(tmp, keep_days=30, max_files=1)
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.isfile(old_path))
            self.assertTrue(os.path.isfile(keep_path))
            # 非海报缓存前缀文件不受影响
            self.assertTrue(os.path.isfile(other_path))

            extras = [
                os.path.join(tmp, f"poster_2026-12-2{index}_丙_cccccccc.png")
                for index in (1, 2, 3)
            ]
            now = time.time()
            for index, path in enumerate(extras):
                with open(path, "wb") as handle:
                    handle.write(b"y")
                stamp = now + 10 * (index + 1)
                os.utime(path, (stamp, stamp))
            removed2 = poster.cleanup_poster_cache(tmp, keep_days=365, max_files=2)
            remaining = sorted(
                name for name in os.listdir(tmp) if name.startswith("poster_")
            )
            self.assertEqual(len(remaining), 2)
            self.assertGreaterEqual(removed2, 2)
            self.assertTrue(os.path.isfile(other_path))
            self.assertFalse(os.path.isfile(keep_path))


if __name__ == "__main__":
    unittest.main()
