"""生肖海报单测：唯一内置风格、12 生肖主题、场景段落组合、占位符白名单、渲染失败降级。"""

import json
import os
import random
import re
import tempfile
import unittest
from unittest import mock

from astrbot_plugin_push_hub.hub.poster import CustomStyleError, PosterKit
from astrbot_plugin_push_hub.hub.poster import registry as poster_registry
from astrbot_plugin_push_hub.providers.zodiac import (
    content,
    poster,
    poster_html,
    poster_kit,
    schedule_rules,
    sources,
)
from astrbot_plugin_push_hub.providers.zodiac.params import (
    ANIMAL_CODES,
    ANIMAL_EMOJI,
    ANIMAL_LABELS,
    DEFAULT_GEN_STYLE_MODE,
    DEFAULT_GEN_STYLES,
    GEN_STYLE_MODES,
)

FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fixtures",
    "zodiac",
    "showapi_2219_1.json",
)

EXPECTED_NAMES = ["十二生肖专属"]
EXPECTED_KEY = "zodiac_gold"
ALL_SCENES_SECTIONS = list(schedule_rules.ALL_SECTIONS)

# 公共文档 3.5 建议占位符白名单
DOC_PLACEHOLDERS = {
    "animal",
    "animal_key",
    "shenxiao",
    "glyph",
    "date_ymd",
    "date_md",
    "date_cn",
    "weekday",
    "scene_key",
    "style_key",
    "career_stars",
    "money_stars",
    "love_stars",
    "career_txt",
    "money_txt",
    "love_txt",
    "lucky_color",
    "lucky_num",
    "lucky_direction",
    "lucky_jewelry",
    "lucky_noble",
    "tomorrow_career_txt",
    "tomorrow_money_txt",
    "tomorrow_love_txt",
    "month_total_txt",
    "month_summary_txt",
    "month_love_txt",
    "month_career_txt",
    "month_money_txt",
    "month_health_txt",
    "month_advice_txt",
    "dims_html",
    "rows_html",
    "sections_html",
    "body_html",
    "data_time",
    "source_text",
    "disclaimer",
    "footer_text",
    "bg_class",
    "bg_layer_style",
}

_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_]+)\}\}")

# 定版设计源 12 套生肖配色（accent / accent2 / base），模板 CSS 按 data-animal 切换
EXPECTED_PALETTES = {
    "shu": ("#8fb4d9", "#d8e6f5", "#0a0f16"),
    "niu": ("#c79a6b", "#ead8c2", "#120d09"),
    "hu": ("#e8a63c", "#f7dfae", "#150d05"),
    "tu": ("#cfd9e6", "#f2f6fb", "#0d1016"),
    "long": ("#f0c04f", "#fbe9b7", "#0c0a14"),
    "she": ("#74c796", "#d3f0de", "#07120d"),
    "ma": ("#d0624a", "#f3cfc4", "#150907"),
    "yang": ("#e6dac2", "#f7f1e4", "#110f0b"),
    "hou": ("#e58f42", "#f8d9bd", "#140c07"),
    "ji": ("#f2c544", "#fbeab6", "#130f06"),
    "gou": ("#cfa981", "#f0e0cb", "#110e0a"),
    "zhu": ("#e79aa8", "#f7dbe0", "#130b0f"),
}


def _real_data():
    with open(FIXTURE_PATH, encoding="utf-8") as handle:
        raw = json.load(handle)
    return sources.parse_showapi_2219_1(json.dumps(raw, ensure_ascii=False), sx="shu")


class _RegistryIsolation:
    """测试前后保存/恢复海报注册表，避免污染其他用例。"""

    def _snapshot(self):
        self._specs_backup = dict(poster_registry._SPECS)
        self._kits_backup = dict(poster_registry._KITS)
        self._kit_backup = poster_kit._kit
        poster_registry._SPECS.clear()
        poster_registry._KITS.clear()
        poster_kit._kit = None

    def _restore(self):
        poster_registry._SPECS.clear()
        poster_registry._SPECS.update(self._specs_backup)
        poster_registry._KITS.clear()
        poster_registry._KITS.update(self._kits_backup)
        poster_kit._kit = self._kit_backup


class ZodiacPosterSpecTest(_RegistryIsolation, unittest.TestCase):
    def setUp(self):
        self._snapshot()

    def tearDown(self):
        self._restore()

    def test_default_styles_are_single_zodiac_gold(self):
        spec = poster_kit.build_poster_spec()
        self.assertEqual(spec.provider_id, "zodiac")
        self.assertEqual(len(spec.default_styles), 1)
        names = [item["name"] for item in spec.default_styles]
        self.assertEqual(names, EXPECTED_NAMES)
        self.assertEqual(len(DEFAULT_GEN_STYLES), 1)
        self.assertEqual([item["name"] for item in DEFAULT_GEN_STYLES], EXPECTED_NAMES)
        self.assertTrue(DEFAULT_GEN_STYLES[0].get("enabled"))
        self.assertTrue(DEFAULT_GEN_STYLES[0].get("prompt"))
        kit = poster_kit.get_poster_kit()
        self.assertEqual(len(kit.default_styles()), 1)
        self.assertEqual(kit.style_keys(), poster.POSTER_STYLE_KEYS)
        self.assertEqual(poster.POSTER_STYLE_KEYS, (EXPECTED_KEY,))
        self.assertEqual(poster.DEFAULT_STYLE_KEY, EXPECTED_KEY)
        self.assertEqual(list(poster._PALETTES), [EXPECTED_KEY])
        self.assertEqual(poster._STYLE_NAMES, {EXPECTED_KEY: EXPECTED_NAMES[0]})
        self.assertEqual(tuple(poster_html._TEMPLATE_FILES), poster.POSTER_STYLE_KEYS)
        self.assertEqual(tuple(poster_html._TEMPLATE_FILES.values()), ("zodiac_gold.html",))
        self.assertEqual(tuple(poster_html.TEMPLATE_SIZES), poster.POSTER_STYLE_KEYS)
        self.assertEqual(spec.full_page_keys, poster.POSTER_STYLE_KEYS)
        builtin_names = kit.builtin_style_names()
        for name in EXPECTED_NAMES:
            self.assertIn(name, builtin_names)
        for key in poster.POSTER_STYLE_KEYS:
            self.assertIn(key, builtin_names)
            self.assertIn(key, kit.style_keys())
            self.assertTrue(kit.is_builtin_style_name(key))

    def test_spec_key_fields(self):
        spec = poster_kit.build_poster_spec()
        self.assertEqual(spec.provider_id, "zodiac")
        self.assertEqual(spec.route_base, "poster/zodiac")
        self.assertEqual(spec.legacy_route_prefixes, ())
        self.assertIn(os.path.join("views", "config", "poster_previews"), spec.preview_dir)
        self.assertEqual(spec.full_page_keys, ("zodiac_gold",))
        self.assertEqual(spec.allowed_preview_keys, ("zodiac_gold",))
        self.assertEqual(spec.default_style_key, "zodiac_gold")
        self.assertEqual(spec.canvas_size, (1080, 1440))
        self.assertEqual(dict(spec.template_files), {"zodiac_gold": "zodiac_gold.html"})
        self.assertEqual(dict(spec.template_sizes), {"zodiac_gold": (750, 750)})
        self.assertIn("zodiac_gold", spec.builtin_style_names)
        self.assertIn("十二生肖专属", spec.builtin_style_names)
        self.assertEqual(
            spec.allowed_placeholders, poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS
        )
        self.assertTrue(os.path.isfile(spec.example_template_path))
        sample = spec.preview_sample_data()
        self.assertIsInstance(sample, dict)
        self.assertEqual(sample.get("animal"), "鼠")
        self.assertEqual(sample.get("scene"), "daily")
        # 仅构造 spec 不主动注册到全局（阶段 3 负责调用 ensure_registered）
        self.assertNotIn("zodiac", poster_registry._KITS)
        self.assertEqual(
            poster_kit.build_poster_spec().custom_preview_html_builder,
            poster_html.build_custom_poster_html,
        )

    def test_template_files_and_sizes(self):
        kit = PosterKit(poster_kit.build_poster_spec())
        self.assertEqual(len(kit.style_keys()), 1)
        for key in poster.POSTER_STYLE_KEYS:
            path = kit.template_path(key)
            self.assertTrue(os.path.isfile(path), key)
            self.assertTrue(path.endswith(".html"))
            self.assertEqual(kit.template_size(key), (750, 750))
            self.assertEqual(poster.style_size(key), (750, 750))
        self.assertEqual(kit.canvas_size, (1080, 1440))
        self.assertEqual(poster.style_size("unknown"), (750, 750))

    def test_resolvers_and_aliases(self):
        kit = PosterKit(poster_kit.build_poster_spec())
        self.assertEqual(kit.resolve_builtin_key(EXPECTED_NAMES[0]), EXPECTED_KEY)
        self.assertEqual(kit.resolve_builtin_key(EXPECTED_KEY), EXPECTED_KEY)
        self.assertEqual(kit.resolve_builtin_key("不存在"), "")
        self.assertEqual(kit.resolve_style_key("不存在"), EXPECTED_KEY)
        self.assertEqual(kit.preview_style_key(EXPECTED_NAMES[0]), EXPECTED_KEY)
        self.assertEqual(kit.preview_style_key("unknown"), "")
        self.assertEqual(
            poster.resolve_poster_style_key_strict(EXPECTED_NAMES[0]), EXPECTED_KEY
        )
        self.assertEqual(poster.resolve_poster_style_key_strict(EXPECTED_KEY), EXPECTED_KEY)
        self.assertEqual(poster.resolve_poster_style_key_strict("不存在"), "")
        self.assertEqual(poster.resolve_poster_style_key("不存在"), EXPECTED_KEY)
        self.assertEqual(poster.resolve_palette(EXPECTED_NAMES[0])["key"], EXPECTED_KEY)
        self.assertEqual(poster.resolve_palette("unknown")["key"], EXPECTED_KEY)
        self.assertFalse(poster.is_legacy_style_name(EXPECTED_NAMES[0]))
        self.assertFalse(poster.is_legacy_style_name(EXPECTED_KEY))

    def test_missing_preview_files_are_safe(self):
        kit = poster_kit.get_poster_kit()
        for key in poster.POSTER_STYLE_KEYS:
            path = kit.builtin_preview_path(key)
            self.assertTrue(path.endswith(f"{key}.png"))
            self.assertIsInstance(kit.builtin_preview_data_uri(key), str)
        self.assertEqual(kit.builtin_preview_data_uri("no_such_preview"), "")
        self.assertEqual(kit.builtin_preview_path("bad/../key"), "")


class ZodiacStylePickTest(unittest.TestCase):
    def setUp(self):
        self.pool = poster.normalize_gen_styles(DEFAULT_GEN_STYLES)
        self.names = [item["name"] for item in self.pool]

    def test_default_mode_is_random(self):
        self.assertEqual(DEFAULT_GEN_STYLE_MODE, "random")
        self.assertEqual(GEN_STYLE_MODES, ("random", "rotate", "fixed"))

    def test_single_style_degrades_to_fixed_for_all_modes(self):
        self.assertEqual(len(self.pool), 1)
        self.assertEqual(self.names, EXPECTED_NAMES)
        for mode in ("random", "rotate", "fixed"):
            picked = poster.pick_style(self.pool, mode, EXPECTED_NAMES[0])
            self.assertEqual(picked["name"], EXPECTED_NAMES[0])
            picked_again = poster.pick_style(self.pool, mode, "")
            self.assertEqual(picked_again["name"], EXPECTED_NAMES[0])
        self.assertEqual(poster.pick_style([], "random", "")["name"], "")

    def test_single_style_random_does_not_error_over_many_draws(self):
        rng = random.Random(20261228)
        for _ in range(20):
            picked = poster.pick_style(self.pool, "random", EXPECTED_NAMES[0], rng=rng)
            self.assertEqual(picked["name"], EXPECTED_NAMES[0])

    def test_fixed_rotate_and_normalize(self):
        styles = [
            {"name": "自定义甲", "prompt": "p", "enabled": False},
            {"name": "自定义乙", "prompt": "p", "enabled": True},
            {"name": "自定义丙", "prompt": "p", "enabled": True},
        ]
        pool = poster.normalize_gen_styles(styles)
        self.assertEqual([item["name"] for item in pool], ["自定义乙", "自定义丙"])
        self.assertEqual(poster.pick_style(pool, "fixed", "自定义丙")["name"], "自定义乙")
        self.assertEqual(poster.pick_style(pool, "rotate", "自定义乙")["name"], "自定义丙")
        self.assertEqual(poster.pick_style(pool, "rotate", "")["name"], "自定义乙")
        self.assertEqual(poster.normalize_gen_styles(None), [])
        messy = poster.normalize_gen_styles(
            [
                {"name": EXPECTED_NAMES[0], "prompt": "p", "enabled": False},
                {"name": EXPECTED_NAMES[0], "prompt": "dup"},
                {"name": "", "prompt": "x"},
                "bad",
            ]
        )
        self.assertEqual([item["name"] for item in messy], [EXPECTED_NAMES[0]])
        with mock.patch.object(poster.random, "choice", side_effect=lambda seq: seq[0]):
            picked = poster.pick_style(pool, "unknown-mode", "自定义乙")
        self.assertNotEqual(picked["name"], "自定义乙")


class ZodiacPosterDataTest(unittest.TestCase):
    def test_build_poster_data_fields_for_daily_scene(self):
        data = _real_data()
        payload = poster.build_poster_data(
            "鼠",
            "2026-12-28",
            data,
            [schedule_rules.SECTION_DAY, schedule_rules.SECTION_TOMORROW],
            data_time="2026-12-28",
        )
        self.assertTrue(json.dumps(payload, ensure_ascii=False))
        self.assertEqual(payload["animal"], "鼠")
        self.assertEqual(payload["animal_key"], "shu")
        self.assertEqual(payload["shenxiao"], "子鼠")
        self.assertEqual(payload["glyph"], ANIMAL_EMOJI["鼠"])
        self.assertEqual(payload["date"], "2026-12-28")
        self.assertEqual(payload["scene"], "daily")
        self.assertEqual(payload["sections"], ["day", "tomorrow"])
        self.assertEqual(list(payload["section_data"]), ["day", "tomorrow"])
        # 今日三维星级与解读、幸运项
        self.assertEqual(payload["career_star"], 3)
        self.assertEqual(payload["money_star"], 3)
        self.assertEqual(payload["love_star"], 2)
        self.assertTrue(payload["career_txt"])
        self.assertTrue(payload["money_txt"])
        self.assertTrue(payload["love_txt"])
        self.assertEqual(payload["lucky_color"], "蓝色")
        self.assertEqual(payload["lucky_num"], "6")
        self.assertEqual(payload["lucky_direction"], "东北方向")
        self.assertEqual(payload["lucky_jewelry"], "黑曜石")
        self.assertEqual(payload["lucky_noble"], "属牛的人")
        self.assertEqual(payload["data_time"], "2026-12-28")
        self.assertEqual(payload["source"], content.SOURCE_NAME)
        self.assertEqual(payload["disclaimer"], content.DISCLAIMER)
        # 段落 payload
        day = payload["section_data"]["day"]
        self.assertEqual(
            [item["label"] for item in day["lucky"]],
            ["幸运色", "幸运数字", "幸运方位", "开运饰品", "贵人属相"],
        )
        self.assertEqual(day["time"], "2026-12-28")
        # 明日段落无幸运项
        tomorrow = payload["section_data"]["tomorrow"]
        self.assertEqual(tomorrow["lucky"], [])
        for field in (
            "lucky_color",
            "lucky_num",
            "lucky_direction",
            "lucky_jewelry",
            "lucky_noble",
        ):
            self.assertEqual(tomorrow[field], "")
        self.assertEqual(tomorrow["career_star"], 3)
        self.assertEqual(tomorrow["money_star"], 3)
        self.assertEqual(tomorrow["love_star"], 2)
        self.assertEqual(tomorrow["time"], "2026-12-29")

    def test_month_section_has_no_stars_and_dedup_fields(self):
        data = _real_data()
        payload = poster.build_poster_data(
            "鼠",
            "2026-12-28",
            data,
            [schedule_rules.SECTION_DAY, schedule_rules.SECTION_MONTH],
        )
        self.assertEqual(payload["scene"], "monthstart")
        self.assertEqual(payload["sections"], ["day", "month"])
        month = payload["section_data"]["month"]
        self.assertEqual(month["career_star"], 0)
        self.assertEqual(month["money_star"], 0)
        self.assertEqual(month["love_star"], 0)
        self.assertEqual(month["lucky"], [])
        for field in (
            "lucky_color",
            "lucky_num",
            "lucky_direction",
            "lucky_jewelry",
            "lucky_noble",
        ):
            self.assertEqual(month[field], "")
        self.assertEqual(month["time"], "2026年12月")
        self.assertTrue(month["total_txt"])
        self.assertTrue(month["health_txt"])
        self.assertTrue(month["advice_txt"])
        self.assertEqual(month["summary_txt"], month["total_txt"])

    def test_query_scene_has_three_sections_in_order(self):
        data = _real_data()
        payload = poster.build_poster_data(
            "鼠", "2026-12-28", data, ALL_SCENES_SECTIONS, data_time="2026-12-28"
        )
        self.assertEqual(payload["scene"], "query")
        self.assertEqual(payload["sections"], ["day", "tomorrow", "month"])
        self.assertEqual(list(payload["section_data"]), ["day", "tomorrow", "month"])

    def test_empty_sections_derived_from_date(self):
        data = _real_data()
        normal = poster.build_poster_data("鼠", "2026-12-28", data, None)
        self.assertEqual(normal["sections"], ["day", "tomorrow"])
        self.assertEqual(normal["scene"], "daily")
        empty_list = poster.build_poster_data("鼠", "2026-12-28", data, [])
        self.assertEqual(empty_list["sections"], ["day", "tomorrow"])
        empty_str = poster.build_poster_data("鼠", "2026-12-28", data, "")
        self.assertEqual(empty_str["sections"], ["day", "tomorrow"])
        month_start = poster.build_poster_data("鼠", "2026-12-01", data, None)
        self.assertEqual(month_start["sections"], ["day", "month"])
        self.assertEqual(month_start["scene"], "monthstart")

    def test_scene_for_sections_has_no_week_scenes(self):
        self.assertEqual(poster.scene_for_sections(["day"]), "daily")
        self.assertEqual(poster.scene_for_sections(["day", "tomorrow"]), "daily")
        self.assertEqual(poster.scene_for_sections(["day", "month"]), "monthstart")
        self.assertEqual(poster.scene_for_sections(["day", "tomorrow", "month"]), "query")
        self.assertFalse(hasattr(poster, "SCENE_MONDAY"))
        self.assertFalse(hasattr(poster, "SCENE_OVERLAP"))

    def test_missing_section_does_not_error(self):
        full = _real_data()
        partial = sources.ZodiacData(
            sx="shu", date="20261228", shenxiao="子鼠", day=full.day
        )
        payload = poster.build_poster_data(
            "鼠",
            "2026-12-28",
            partial,
            [schedule_rules.SECTION_DAY, schedule_rules.SECTION_TOMORROW],
        )
        self.assertEqual(payload["sections"], ["day"])
        self.assertEqual(payload["scene"], "daily")
        self.assertEqual(list(payload["section_data"]), ["day"])
        # 无任何段落时也不报错
        empty = poster.build_poster_data("鼠", "2026-12-28", sources.ZodiacData(), ["day"])
        self.assertEqual(empty["sections"], [])
        self.assertEqual(empty["section_data"], {})

    def test_animal_input_accepts_code_and_unknown(self):
        data = _real_data()
        by_code = poster.build_poster_data("shu", "2026-12-28", data, ["day"])
        self.assertEqual(by_code["animal"], "鼠")
        self.assertEqual(by_code["animal_key"], "shu")
        self.assertEqual(by_code["glyph"], ANIMAL_EMOJI["鼠"])
        self.assertEqual(by_code["shenxiao"], "子鼠")
        unknown = poster.build_poster_data("猫", "2026-12-28", data, ["day"])
        self.assertEqual(unknown["animal"], "猫")
        self.assertEqual(unknown["animal_key"], "")
        self.assertEqual(unknown["glyph"], "")
        self.assertTrue(json.dumps(unknown, ensure_ascii=False))

    def test_sample_poster_data_defaults(self):
        data = poster.sample_poster_data("2026-12-24")
        self.assertEqual(data["animal"], "鼠")
        self.assertEqual(data["animal_key"], "shu")
        self.assertEqual(data["scene"], "daily")
        self.assertEqual(data["sections"], ["day", "tomorrow"])
        self.assertEqual(data["section_data"]["day"]["lucky_color"], "蓝色")

    def test_poster_digest_is_stable(self):
        data = poster.sample_poster_data("2026-12-24")
        first = poster.poster_digest(data, EXPECTED_KEY, None, "2026-12-24", "tpl12345")
        second = poster.poster_digest(data, EXPECTED_KEY, None, "2026-12-24", "tpl12345")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 8)
        changed_day = poster.poster_digest(
            data, EXPECTED_KEY, None, "2026-12-25", "tpl12345"
        )
        changed_tpl = poster.poster_digest(
            data, EXPECTED_KEY, None, "2026-12-24", "tpl99999"
        )
        self.assertNotEqual(first, changed_day)
        self.assertNotEqual(first, changed_tpl)
        with tempfile.TemporaryDirectory() as tmp:
            bg_path = os.path.join(tmp, "bg.png")
            with open(bg_path, "wb") as handle:
                handle.write(b"bg")
            with_bg = poster.poster_digest(
                data, EXPECTED_KEY, bg_path, "2026-12-24", "tpl12345"
            )
        self.assertNotEqual(first, with_bg)


class ZodiacPosterHtmlTest(_RegistryIsolation, unittest.TestCase):
    def setUp(self):
        self._snapshot()
        poster_kit.get_poster_kit()
        self.data = poster.sample_poster_data("2026-12-24")

    def tearDown(self):
        self._restore()

    def test_template_has_rows_html_and_twelve_animal_themes(self):
        kit = poster_kit.get_poster_kit()
        template = kit.read_template(EXPECTED_KEY)
        self.assertIn("{{rows_html}}", template)
        self.assertIn("{{art_bg}}", template)
        self.assertIn("{{stamp_text}}", template)
        self.assertNotIn("ai_background", template)
        self.assertEqual(len(ANIMAL_CODES), 12)
        for code in ANIMAL_CODES.values():
            self.assertIn(f'.poster[data-animal="{code}"]', template)
        # 12 套配色齐全（--accent / --accent2 / --base）
        self.assertEqual(len(EXPECTED_PALETTES), 12)
        for code, (accent, accent2, base) in EXPECTED_PALETTES.items():
            rule = (
                f'.poster[data-animal="{code}"]'
                f"{{--accent:{accent};--accent2:{accent2};--base:{base};}}"
            )
            self.assertIn(rule, template)
        # 立轴卷轴关键结构 class 与配色 / 版式特性
        for token in (
            'class="stage"',
            'class="cord"',
            'class="rod"',
            'class="mount"',
            'class="heart"',
            'class="art"',
            'class="title"',
            'class="vname"',
            'class="vsub"',
            'class="vdate"',
            'class="stamp"',
            'class="content"',
            'class="ft"',
            "linear-gradient(",
            "repeating-linear-gradient(",
            "color-mix(",
            "writing-mode: vertical-rl",
        ):
            self.assertIn(token, template)
        # 字体栈末尾必须有通用兜底；模板不使用 emoji（朱印为文字）
        self.assertIn("sans-serif", template)
        self.assertIn(", serif;", template)
        for glyph in set(ANIMAL_EMOJI.values()):
            self.assertNotIn(glyph, template)

    def test_default_daily_scene_renders_complete_html(self):
        html = poster_html.build_poster_html(
            self.data, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
        )
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("<style>", html)
        self.assertIn("width: 750px", html)
        self.assertIn("min-height: 750px", html)
        self.assertIn("height: auto", html)
        self.assertNotIn("{{", html)
        self.assertNotIn("}}", html)
        self.assertIn(f'data-style="{EXPECTED_KEY}"', html)
        self.assertIn('data-animal="shu"', html)
        self.assertIn('data-scene="daily"', html)
        self.assertIn("鼠", html)
        self.assertIn("子鼠", html)
        self.assertNotIn("🐭", html)  # 设计稿不使用 emoji
        self.assertIn("2026-12-24", html)
        self.assertIn("星期四", html)
        self.assertIn("<span>今日</span>", html)
        self.assertIn("<span>明日</span>", html)
        self.assertNotIn('class="sec sec-month"', html)
        for token in (
            'class="stage"',
            'class="cord"',
            'class="rod"',
            'class="mount"',
            'class="heart"',
            'class="art"',
            'class="title"',
            'class="vname"',
            'class="vsub"',
            'class="vdate"',
            'class="stamp"',
            'class="content"',
            'class="sec sec-day"',
            'class="sec sec-tomorrow"',
            "<h3>",
            'class="row"',
            'class="k"',
            'class="st"',
            'class="seals"',
            'class="seal"',
            'class="ft"',
            "background-image:url('data:image/jpeg;base64,",
        ):
            self.assertIn(token, html)
        # 单次只注入当前生肖的一张画心图
        self.assertEqual(html.count("data:image/jpeg;base64,"), 1)
        for label in (
            "事业",
            "财运",
            "感情",
            "幸运色",
            "幸运数字",
            "幸运方位",
            "开运饰品",
            "贵人属相",
        ):
            self.assertIn(label, html)
        self.assertIn(f"数据来源：{content.SOURCE_NAME}", html)
        self.assertIn("数据时间：2026-12-24", html)
        self.assertIn("娱乐参考", html)
        # 明日段落无幸运项（幸运项只在今日）
        tomorrow_part = html[html.index('class="sec sec-tomorrow"') :]
        tomorrow_part = tomorrow_part[: tomorrow_part.index("</section>")]
        self.assertNotIn('class="seal"', tomorrow_part)
        self.assertNotIn("幸运色", tomorrow_part)

    def test_month_scene_renders_month_without_stars_or_lucky(self):
        data = poster.sample_poster_data(
            "2026-12-01",
            sections=[schedule_rules.SECTION_DAY, schedule_rules.SECTION_MONTH],
        )
        self.assertEqual(data["scene"], "monthstart")
        html = poster_html.build_poster_html(
            data, style_name=EXPECTED_NAMES[0], date_str="2026-12-01"
        )
        self.assertNotIn("{{", html)
        self.assertIn('data-scene="monthstart"', html)
        self.assertIn('class="sec sec-day"', html)
        self.assertIn('class="sec sec-month"', html)
        self.assertNotIn('class="sec sec-tomorrow"', html)
        month_part = html[html.index('class="sec sec-month"') :]
        month_part = month_part[: month_part.index("</section>")]
        self.assertNotIn("★", month_part)
        self.assertNotIn('class="st"', month_part)
        self.assertNotIn('class="seal"', month_part)
        self.assertNotIn("幸运色", month_part)
        for label in (
            "今日",
            "本月",
            "总体趋势",
            "感情运势",
            "事业运势",
            "财运运势",
            "健康运势",
            "本月建议",
        ):
            self.assertIn(label, html)
        self.assertIn("2026年12月", month_part)
        # summary_txt 与 total_txt 相同时只输出总体趋势
        self.assertNotIn("本月总结", month_part)

    def test_query_scene_renders_three_sections_in_order(self):
        data = poster.sample_poster_data("2026-12-25", sections=ALL_SCENES_SECTIONS)
        self.assertEqual(data["scene"], "query")
        html = poster_html.build_poster_html(
            data, style_name=EXPECTED_NAMES[0], date_str="2026-12-25"
        )
        self.assertIn('data-scene="query"', html)
        self.assertNotIn("{{", html)
        positions = [
            html.index(f'class="sec sec-{kind}"')
            for kind in (
                schedule_rules.SECTION_DAY,
                schedule_rules.SECTION_TOMORROW,
                schedule_rules.SECTION_MONTH,
            )
        ]
        self.assertEqual(positions, sorted(positions))

    def test_all_twelve_animals_render_theme(self):
        for name, meta in poster.ANIMAL_META.items():
            code = meta["key"]
            self.assertTrue(os.path.isfile(poster_html.art_asset_path(code)), code)
            data = poster.sample_poster_data("2026-12-25", animal=name, sections=["day"])
            html = poster_html.build_poster_html(
                data, style_name=EXPECTED_NAMES[0], date_str="2026-12-25"
            )
            self.assertIn(f'data-animal="{code}"', html)
            self.assertIn(name, html)
            self.assertIn("data:image/jpeg;base64,", html)
            self.assertNotIn(meta["glyph"], html)
            self.assertNotIn("{{", html)
            self.assertNotIn("}}", html)
        self.assertEqual(len(poster.ANIMAL_META), 12)
        self.assertEqual(
            {meta["key"] for meta in poster.ANIMAL_META.values()},
            set(ANIMAL_CODES.values()),
        )
        self.assertEqual(list(poster.ANIMAL_META), list(ANIMAL_LABELS))

    def test_twelve_art_assets_exist(self):
        self.assertEqual(len(ANIMAL_CODES), 12)
        for code in ANIMAL_CODES.values():
            path = poster_html.art_asset_path(code)
            self.assertTrue(path and os.path.isfile(path), code)
            self.assertTrue(path.endswith(f"{code}.jpg"), path)
            self.assertGreater(os.path.getsize(path), 100 * 1024, code)
        self.assertEqual(poster_html.art_asset_path("../etc"), "")
        self.assertEqual(poster_html.art_asset_path("cat"), "")
        self.assertEqual(poster_html.art_asset_path(""), "")

    def test_art_data_uri_is_cached_per_animal(self):
        shu_first = poster_html._art_data_uri("shu")
        shu_second = poster_html._art_data_uri("shu")
        hu_uri = poster_html._art_data_uri("hu")
        self.assertTrue(shu_first.startswith("data:image/jpeg;base64,"))
        self.assertEqual(shu_first, shu_second)
        self.assertNotEqual(shu_first, hu_uri)
        html = poster_html.build_poster_html(
            self.data, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
        )
        self.assertEqual(html.count("data:image/jpeg;base64,"), 1)

    def test_missing_section_build_does_not_error(self):
        partial = sources.ZodiacData(
            sx="shu", date="20261224", shenxiao="子鼠", day=_real_data().day
        )
        payload = poster.build_poster_data(
            "鼠",
            "2026-12-24",
            partial,
            [schedule_rules.SECTION_DAY, schedule_rules.SECTION_TOMORROW],
        )
        self.assertEqual(payload["sections"], ["day"])
        html = poster_html.build_poster_html(
            payload, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
        )
        self.assertNotIn("{{", html)
        self.assertIn('class="sec sec-day"', html)
        self.assertNotIn('class="sec sec-tomorrow"', html)
        self.assertIn("data:image/jpeg;base64,", html)

    def test_placeholders_cover_doc_3_5_and_example_template_valid(self):
        allowed = poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS
        self.assertTrue(DOC_PLACEHOLDERS.issubset(allowed))
        kit = poster_kit.get_poster_kit()
        example = kit.example_html()
        self.assertIn("{{rows_html}}", example)
        names = set(_PLACEHOLDER_RE.findall(example))
        self.assertTrue(names.issubset(allowed), sorted(names - allowed))
        for field in (
            "tomorrow_career_txt",
            "tomorrow_money_txt",
            "tomorrow_love_txt",
            "month_total_txt",
            "month_summary_txt",
            "month_love_txt",
            "month_career_txt",
            "month_money_txt",
            "month_health_txt",
            "month_advice_txt",
            "art_bg",
            "stamp_text",
            "tomorrow_date",
            "month_label",
        ):
            self.assertIn(field, allowed)
        self.assertIn("{{stamp_text}}", example)

    def test_custom_template_save_build_and_invalid_rejected(self):
        kit = poster_kit.get_poster_kit()
        example = kit.example_html()
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "zodiac")
            os.makedirs(provider_dir, exist_ok=True)
            saved = kit.save_custom_style(
                provider_dir,
                name="自定义生肖风",
                html=example,
                width=1080,
                height=1440,
            )
            self.assertEqual(saved["name"], "自定义生肖风")
            html = poster_html.build_poster_html(
                self.data,
                style_name="自定义生肖风",
                date_str="2026-12-24",
                data_dir=provider_dir,
            )
            self.assertNotIn("{{", html)
            self.assertIn("鼠", html)
            self.assertIn("<span>今日</span>", html)
            self.assertIn("<span>明日</span>", html)
            self.assertIn("黑曜石", html)
            with self.assertRaises(CustomStyleError) as ctx:
                kit.save_custom_style(
                    provider_dir,
                    name="坏模板",
                    html="<html><body><p>{{unknown_ph}}</p></body></html>",
                    width=1080,
                    height=1440,
                )
            self.assertIn("rows_html", str(ctx.exception))
        # 直接构建自定义模板 HTML 也是纯函数
        custom_html = poster_html.build_custom_poster_html(
            example, self.data, style_key="custom_x", date_str="2026-12-24"
        )
        self.assertNotIn("{{", custom_html)
        self.assertIn("鼠", custom_html)
        # 不使用画心图占位符的自定义模板同样可构建、不报错
        minimal = poster_html.build_custom_poster_html(
            "<html><body><div>{{rows_html}}</div></body></html>",
            self.data,
            style_key="custom_min",
            date_str="2026-12-24",
        )
        self.assertNotIn("{{", minimal)
        self.assertIn('class="sec sec-day"', minimal)
        self.assertIn("黑曜石", minimal)

    def test_missing_fields_omitted_without_unresolved_placeholders(self):
        sparse = {"animal": "鼠", "date": "2026-12-24"}
        html = poster_html.build_poster_html(
            sparse, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
        )
        self.assertNotIn("{{", html)
        self.assertNotIn("}}", html)
        self.assertIn("鼠", html)
        self.assertIn('class="seal"', html)
        self.assertGreaterEqual(html.count(">—<"), 5)

    def test_injected_text_is_escaped(self):
        data = poster.sample_poster_data("2026-12-24")
        data["career_txt"] = "<script>alert(1)</script>"
        data["section_data"]["day"]["career_txt"] = "<script>alert(1)</script>"
        data["lucky_color"] = "<b>红</b>"
        data["section_data"]["day"]["lucky_color"] = "<b>红</b>"
        data["section_data"]["day"]["lucky"][0]["value"] = "<b>红</b>"
        html = poster_html.build_poster_html(
            data, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
        )
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;b&gt;红&lt;/b&gt;", html)
        self.assertNotIn("<b>红</b>", html)

    def test_template_background_ignores_injected_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            bg_path = os.path.join(tmp, "bg.png")
            with open(bg_path, "wb") as handle:
                handle.write(b"fakepng")
            html = poster_html.build_poster_html(
                self.data,
                background_path=bg_path,
                style_name=EXPECTED_NAMES[0],
                date_str="2026-12-24",
            )
        self.assertNotIn('class="bg-layer"', html)
        self.assertNotIn("data:image/png;base64,", html)

    def test_sample_preview_data(self):
        data = poster_html.sample_preview_data()
        self.assertIsInstance(data, dict)
        self.assertEqual(data["animal_key"], "shu")
        self.assertEqual(data["scene"], "daily")


class ZodiacRenderFailureTest(_RegistryIsolation, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._snapshot()
        poster_kit.get_poster_kit()
        self.data = poster.sample_poster_data("2026-12-24")

    def tearDown(self):
        self._restore()

    async def test_render_poster_html_returns_none_when_screenshot_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(return_value=False),
            ):
                path = await poster_html.render_poster_html(
                    self.data,
                    out_dir=tmp,
                    style_name=EXPECTED_NAMES[0],
                    date_str="2026-12-24",
                )
        self.assertIsNone(path)

    async def test_render_poster_html_returns_none_when_screenshot_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=RuntimeError("boom")),
            ):
                path = await poster_html.render_poster_html(
                    self.data,
                    out_dir=tmp,
                    style_name=EXPECTED_NAMES[0],
                    date_str="2026-12-24",
                )
        self.assertIsNone(path)

    async def test_render_poster_html_writes_png_filename_when_success(self):
        with tempfile.TemporaryDirectory() as tmp:

            async def fake_shot(html_text, out_path, **kwargs):
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as handle:
                    handle.write(b"png")
                return True

            with mock.patch(
                "astrbot_plugin_push_hub.hub.htmlshot.render_html_to_png",
                new=mock.AsyncMock(side_effect=fake_shot),
            ):
                path = await poster_html.render_poster_html(
                    self.data,
                    out_dir=tmp,
                    style_name=EXPECTED_NAMES[0],
                    date_str="2026-12-24",
                )
            self.assertTrue(path and os.path.isfile(path))
            self.assertIn("poster_html_2026-12-24_", os.path.basename(path))
            self.assertIn("鼠", os.path.basename(path))
            self.assertTrue(path.endswith(".png"))


if __name__ == "__main__":
    unittest.main()
