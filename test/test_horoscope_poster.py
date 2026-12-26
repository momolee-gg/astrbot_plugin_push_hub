"""星座海报单测：唯一内置风格、场景段落组合、模板渲染、AI 背景缓存与 render_image 降级。"""

import importlib.util
import os
import random
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub import htmlshot
from astrbot_plugin_push_hub.hub.poster import (
    CustomStyleError,
    PosterKit,
)
from astrbot_plugin_push_hub.hub.poster import registry as poster_registry
from astrbot_plugin_push_hub.hub.provider import BuildContext
from astrbot_plugin_push_hub.providers.horoscope import (
    HoroscopeProvider,
    poster,
    poster_html,
    poster_kit,
    schedule_rules,
    sources,
)
from astrbot_plugin_push_hub.providers.horoscope.params import (
    DEFAULT_GEN_STYLE_MODE,
    DEFAULT_GEN_STYLES,
    GEN_STYLE_MODES,
)

_HAS_PIL = importlib.util.find_spec("PIL") is not None
EXPECTED_NAMES = ["十二星座专属"]
EXPECTED_KEY = "starry_gold"
LEGACY_NAMES = [
    "星夜深蓝",
    "星空渐变",
    "极简星座",
    "塔罗手账",
    "霓虹星图",
    "晨曦粉金",
    "月相银辉",
]


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value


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


class HoroscopePosterSpecTest(_RegistryIsolation, unittest.TestCase):
    def setUp(self):
        self._snapshot()

    def tearDown(self):
        self._restore()

    def test_default_styles_are_single_starry_gold(self):
        spec = poster_kit.build_poster_spec()
        self.assertEqual(spec.provider_id, "horoscope")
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
        self.assertEqual(tuple(poster_html._TEMPLATE_FILES.values()), ("starry_gold.html",))
        self.assertEqual(tuple(poster_html.TEMPLATE_SIZES), poster.POSTER_STYLE_KEYS)
        self.assertEqual(spec.full_page_keys, poster.POSTER_STYLE_KEYS)
        builtin_names = kit.builtin_style_names()
        for name in EXPECTED_NAMES:
            self.assertIn(name, builtin_names)
        for key in poster.POSTER_STYLE_KEYS:
            self.assertIn(key, builtin_names)
            self.assertIn(key, kit.style_keys())
            self.assertTrue(kit.is_builtin_style_name(key))

    def test_template_files_and_sizes(self):
        kit = PosterKit(poster_kit.build_poster_spec())
        self.assertEqual(len(kit.style_keys()), 1)
        for key in poster.POSTER_STYLE_KEYS:
            path = kit.template_path(key)
            self.assertTrue(os.path.isfile(path), key)
            self.assertTrue(path.endswith(".html"))
            size = kit.template_size(key)
            # 内置星座模板为 750 宽手机竖屏自适应画布，不在自定义模板尺寸白名单内
            self.assertEqual(size, (750, 750))
            self.assertEqual(poster.style_size(key), (750, 750))
        self.assertEqual(kit.canvas_size, (1080, 1440))
        self.assertEqual(poster.style_size("unknown"), (750, 750))

    def test_config_read_normalizes_legacy_styles(self):
        from astrbot_plugin_push_hub.hub import settings

        provider = HoroscopeProvider()
        legacy = [{"name": name, "prompt": "old", "enabled": True} for name in LEGACY_NAMES]
        config = {"providers": {"horoscope": {"app_key": "k", "gen_styles": legacy}}}
        values = settings.provider_values(provider, config)
        self.assertEqual([item["name"] for item in values["gen_styles"]], EXPECTED_NAMES)
        masked = settings.provider_values_masked(provider, config)
        self.assertEqual(masked["app_key"], settings.SECRET_MASK)
        self.assertEqual([item["name"] for item in masked["gen_styles"]], EXPECTED_NAMES)
        # 旧风格 + 自定义混合：仅剔除旧风格，保留自定义
        mixed = {
            "providers": {
                "horoscope": {
                    "app_key": "k",
                    "gen_styles": [
                        {"name": "星夜深蓝", "prompt": "old", "enabled": True},
                        {"name": "我的模板", "prompt": "p", "enabled": True},
                    ],
                }
            }
        }
        values = settings.provider_values(provider, mixed)
        self.assertEqual([item["name"] for item in values["gen_styles"]], ["我的模板"])
        # 旧内置风格名归一为当前名称；消息形态开关已移到订阅参数，不再出现在内容源配置
        old_name = {
            "providers": {
                "horoscope": {
                    "app_key": "k",
                    "gen_styles": [{"name": "星夜鎏金", "prompt": "old"}],
                }
            }
        }
        values = settings.provider_values(provider, old_name)
        self.assertEqual([item["name"] for item in values["gen_styles"]], EXPECTED_NAMES)
        self.assertNotIn("text_enable", values)
        self.assertNotIn("poster_enable", values)


    def test_resolvers_and_route_prefix(self):
        spec = poster_kit.build_poster_spec()
        kit = PosterKit(spec)
        self.assertEqual(spec.route_base, "poster/horoscope")
        self.assertIn(os.path.join("views", "config", "poster_previews"), spec.preview_dir)
        self.assertEqual(kit.resolve_builtin_key(EXPECTED_NAMES[0]), EXPECTED_KEY)
        self.assertEqual(kit.resolve_builtin_key("星夜鎏金"), EXPECTED_KEY)  # 旧显示名兼容
        self.assertEqual(kit.resolve_builtin_key(EXPECTED_KEY), EXPECTED_KEY)
        self.assertEqual(kit.resolve_builtin_key("不存在"), "")
        self.assertEqual(kit.resolve_style_key("不存在"), EXPECTED_KEY)
        self.assertEqual(kit.preview_style_key("星夜鎏金"), EXPECTED_KEY)
        self.assertEqual(kit.preview_style_key("unknown"), "")
        self.assertEqual(poster.resolve_poster_style_key_strict("星夜鎏金"), EXPECTED_KEY)
        self.assertEqual(poster.resolve_palette("星夜鎏金")["key"], EXPECTED_KEY)
        self.assertEqual(poster.resolve_palette("unknown")["key"], EXPECTED_KEY)
        # 旧 7 套风格名称 / key 均不再解析为内置风格
        for old in LEGACY_NAMES + list(poster.LEGACY_STYLE_NAMES):
            if old == EXPECTED_KEY or old == EXPECTED_NAMES[0]:
                continue
            self.assertEqual(poster.resolve_poster_style_key_strict(old), "")
            self.assertTrue(poster.is_legacy_style_name(old))

    def test_missing_preview_files_are_safe(self):
        kit = poster_kit.get_poster_kit()
        for key in poster.POSTER_STYLE_KEYS:
            path = kit.builtin_preview_path(key)
            self.assertTrue(path.endswith(f"{key}.png"))
            self.assertIsInstance(kit.builtin_preview_data_uri(key), str)
        self.assertEqual(kit.builtin_preview_data_uri("no_such_preview"), "")
        self.assertEqual(kit.builtin_preview_path("bad/../key"), "")


class HoroscopeStylePickTest(unittest.TestCase):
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
        rng = random.Random(20261224)
        for _ in range(20):
            picked = poster.pick_style(self.pool, "random", EXPECTED_NAMES[0], rng=rng)
            self.assertEqual(picked["name"], EXPECTED_NAMES[0])

    def test_fixed_picks_first_enabled(self):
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

    def test_normalize_filters_legacy_and_unknown_mode_fallback(self):
        styles = [
            {"name": "星夜深蓝", "prompt": "旧风格"},
            {"name": EXPECTED_NAMES[0], "prompt": "p", "enabled": False},
            {"name": EXPECTED_NAMES[0], "prompt": "dup"},
            {"name": "", "prompt": "x"},
            "bad",
            {"name": "自定义", "prompt": "p2"},
        ]
        pool = poster.normalize_gen_styles(styles)
        self.assertEqual([item["name"] for item in pool], [EXPECTED_NAMES[0], "自定义"])
        self.assertEqual(poster.normalize_gen_styles(None), [])
        with mock.patch.object(poster.random, "choice", side_effect=lambda seq: seq[0]):
            picked = poster.pick_style(pool, "unknown-mode", "自定义")
        self.assertNotEqual(picked["name"], "自定义")

    def test_gen_styles_invalid_or_legacy_fallback_to_single_default(self):
        provider = HoroscopeProvider()
        clean, errors = provider.validate_config({"app_key": "k", "gen_styles": "bad"})
        self.assertTrue(any("海报风格" in item for item in errors))
        self.assertEqual(clean["gen_styles"], [dict(item) for item in DEFAULT_GEN_STYLES])
        clean, errors = provider.validate_config({"app_key": "k", "gen_styles": []})
        self.assertEqual(errors, [])
        self.assertEqual([item["name"] for item in clean["gen_styles"]], EXPECTED_NAMES)
        clean, errors = provider.validate_config(
            {"app_key": "k", "gen_styles": [{"name": "", "prompt": ""}, {}]}
        )
        self.assertEqual([item["name"] for item in clean["gen_styles"]], EXPECTED_NAMES)
        # 旧 7 套风格名称/ key 残留全部回退默认 1 套
        legacy_payload = [
            {"name": name, "prompt": "old", "enabled": True} for name in LEGACY_NAMES
        ]
        clean, errors = provider.validate_config(
            {"app_key": "k", "gen_styles": legacy_payload}
        )
        self.assertEqual(errors, [])
        self.assertEqual([item["name"] for item in clean["gen_styles"]], EXPECTED_NAMES)
        # 旧风格 + 自定义混合：仅剔除旧风格，保留自定义
        clean, errors = provider.validate_config(
            {
                "app_key": "k",
                "gen_styles": [
                    {"name": "星夜深蓝", "prompt": "old"},
                    {"name": "自定义", "prompt": "p2"},
                ],
            }
        )
        self.assertEqual([item["name"] for item in clean["gen_styles"]], ["自定义"])
        clean, errors = provider.validate_config(
            {"app_key": "k", "gen_style_mode": "bogus"}
        )
        self.assertTrue(any("风格选择方式" in item for item in errors))
        self.assertEqual(clean["gen_style_mode"], "random")


class HoroscopePosterHtmlTest(_RegistryIsolation, unittest.TestCase):
    def setUp(self):
        self._snapshot()
        poster_kit.get_poster_kit()
        self.data = poster.sample_poster_data("2026-12-24")

    def tearDown(self):
        self._restore()

    def test_single_template_renders_complete_html_for_default_scene(self):
        key = poster.resolve_poster_style_key_strict(EXPECTED_NAMES[0])
        width, height = poster.style_size(key)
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
        self.assertIn(f'data-style="{key}"', html)
        self.assertIn('data-sign="leo"', html)
        self.assertIn('data-scene="daily"', html)
        # 顶部 hero：中文名 / 符号 / 英文名 / 元素 / 日期范围 / 推送日期与星期 / 今日综合
        self.assertIn("狮子座", html)
        self.assertIn("♌\ufe0e", html)
        self.assertIn("LEO", html)
        self.assertIn("火象", html)
        self.assertIn("7.23 – 8.22", html)
        self.assertIn("2026-12-24", html)
        self.assertIn("星期四", html)
        self.assertIn("今日综合", html)
        self.assertIn("★★★★☆", html)
        # 装饰与星图
        for token in (
            'class="deco"',
            'class="dots"',
            'class="band"',
            'class="glow-top"',
            'class="glow-bottom"',
            'class="glyph"',
            '<svg class="constellation"',
            'viewBox="0 0 320 230"',
        ):
            self.assertIn(token, html)
        # 默认日常场景：今日 + 明日，不含本周 / 本月
        self.assertIn('class="sec sec-day"', html)
        self.assertIn('class="sec sec-tomorrow"', html)
        self.assertNotIn('class="sec sec-week"', html)
        self.assertNotIn('class="sec sec-month"', html)
        self.assertIn("今日运势", html)
        self.assertIn("明日运势", html)
        for token in (
            'class="sec-head"',
            'class="sec-tag"',
            'class="sec-range"',
            'class="notice"',
            'class="notice-lbl"',
            'class="overall-row"',
            'class="txt"',
            'class="dim"',
            'class="dim-lbl"',
            'class="dim-bar"',
            'class="lucky"',
            'class="lucky-item"',
        ):
            self.assertIn(token, html)
        for label in ("综合解读", "爱情指数", "事业指数", "财运指数", "提醒", "幸运数字"):
            self.assertIn(label, html)
        self.assertIn("数据来源：ShowAPI 星座运势（872-1）", html)
        self.assertIn("数据时间：2026-12-24", html)
        self.assertIn("娱乐参考", html)
        self.assertEqual(width, 750)
        self.assertEqual(height, 750)

    def test_all_scenes_render_expected_sections(self):
        cases = {
            "daily": [schedule_rules.SECTION_DAY, schedule_rules.SECTION_TOMORROW],
            "monday": [schedule_rules.SECTION_DAY, schedule_rules.SECTION_WEEK],
            "monthstart": [schedule_rules.SECTION_DAY, schedule_rules.SECTION_MONTH],
            "overlap": [
                schedule_rules.SECTION_DAY,
                schedule_rules.SECTION_WEEK,
                schedule_rules.SECTION_MONTH,
            ],
            "query": list(schedule_rules.ALL_SECTIONS),
        }
        for scene, sections in cases.items():
            data = poster.sample_poster_data("2026-12-25", sections=sections)
            self.assertEqual(data["scene"], scene)
            self.assertEqual(data["sections"], sections)
            html = poster_html.build_poster_html(
                data, style_name=EXPECTED_NAMES[0], date_str="2026-12-25"
            )
            self.assertNotIn("{{", html)
            self.assertNotIn("}}", html)
            self.assertIn(f'data-scene="{scene}"', html)
            for kind in schedule_rules.ALL_SECTIONS:
                present = f'class="sec sec-{kind}"' in html
                self.assertEqual(present, kind in sections, f"{scene}/{kind}")
            if schedule_rules.SECTION_WEEK in sections:
                self.assertIn("健康运势", html)
                self.assertIn("小人星座", html)
                self.assertIn("幸运日期", html)
            if schedule_rules.SECTION_MONTH in sections:
                self.assertIn("本月优势", html)
                self.assertIn("本月弱势", html)
                self.assertIn("缘分星座", html)
                self.assertIn("小人星座", html)
            # 段落顺序与场景一致
            positions = [html.index(f'class="sec sec-{kind}"') for kind in sections]
            self.assertEqual(positions, sorted(positions))
            # 幸运项列数与模板 luckyItems 规则一致
            if schedule_rules.SECTION_WEEK in sections:
                self.assertIn("repeat(5,minmax(0,1fr))", html)
            if schedule_rules.SECTION_MONTH in sections:
                self.assertIn("repeat(6,minmax(0,1fr))", html)

    def test_payload_contains_full_section_fields(self):
        data = poster.sample_poster_data(
            "2026-12-25", sections=list(schedule_rules.ALL_SECTIONS)
        )
        day = data["section_data"]["day"]
        for field in (
            "time",
            "notice",
            "summary_star",
            "general_txt",
            "love_star",
            "love_txt",
            "work_star",
            "work_txt",
            "money_star",
            "money_txt",
            "lucky",
        ):
            self.assertIn(field, day)
        self.assertEqual(len(day["lucky"]), 5)
        self.assertEqual(
            [item["label"] for item in day["lucky"]],
            ["幸运色", "幸运数字", "吉利方位", "吉时", "贵人星座"],
        )
        week = data["section_data"]["week"]
        for field in ("health_txt", "xrxz", "lucky_day"):
            self.assertIn(field, week)
        self.assertEqual(
            [item["label"] for item in week["lucky"]],
            ["幸运色", "幸运数字", "幸运日期", "贵人星座", "小人星座"],
        )
        month = data["section_data"]["month"]
        for field in ("month_advantage", "month_weakness", "yfxz", "xrxz"):
            self.assertIn(field, month)
        self.assertEqual(
            [item["label"] for item in month["lucky"]],
            ["幸运色", "幸运数字", "吉利方位", "贵人星座", "缘分星座", "小人星座"],
        )
        self.assertEqual(data["section_data"]["week"]["time"], "2026-12-25 ~ 2026-12-31")
        self.assertEqual(data["section_data"]["month"]["time"], "2026年12月")

    def test_all_twelve_constellations_render_svg(self):
        self.assertEqual(len(poster.SIGN_META), 12)
        self.assertEqual(len(poster.CONSTELLATIONS), 12)
        for star_name, meta in poster.SIGN_META.items():
            key = meta["key"]
            self.assertIn(key, poster.CONSTELLATIONS)
            data = poster.sample_poster_data("2026-12-25", star=star_name, sections=["day"])
            html = poster_html.build_poster_html(
                data, style_name=EXPECTED_NAMES[0], date_str="2026-12-25"
            )
            self.assertIn(f'data-sign="{key}"', html)
            self.assertIn('<svg class="constellation"', html)
            self.assertIn(f'<circle cx="{poster.CONSTELLATIONS[key]["stars"][0][0]}"', html)
            self.assertIn('class="poster"', html)
            self.assertIn(meta["en"], html)
            self.assertNotIn("{{", html)
            self.assertNotIn("}}", html)

    def test_template_background_ignores_injected_background(self):
        # 背景已内置在模板的 12 星座主题 CSS 中，不再使用外部背景图层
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

    def test_missing_fields_omitted_without_unresolved_placeholders(self):
        sparse = {
            "star": "白羊座",
            "date": "2026-12-24",
            "summary_star": 3,
            "general_txt": "",
            "love_txt": "",
            "notice": "",
        }
        html = poster_html.build_poster_html(
            sparse, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
        )
        self.assertNotIn("{{", html)
        self.assertNotIn("}}", html)
        self.assertIn("白羊座", html)
        self.assertIn("★★★☆☆", html)
        self.assertIn('class="lucky-item"', html)
        self.assertGreaterEqual(html.count(">—<"), 5)

    def test_custom_template_save_build_and_invalid_rejected(self):
        kit = poster_kit.get_poster_kit()
        example = kit.example_html()
        self.assertIn("{{rows_html}}", example)
        with tempfile.TemporaryDirectory() as tmp:
            provider_dir = os.path.join(tmp, "provider_data", "horoscope")
            os.makedirs(provider_dir, exist_ok=True)
            saved = kit.save_custom_style(
                provider_dir,
                name="自定义星座风",
                html=example,
                width=1080,
                height=1440,
            )
            self.assertEqual(saved["name"], "自定义星座风")
            html = poster_html.build_poster_html(
                self.data,
                style_name="自定义星座风",
                date_str="2026-12-24",
                data_dir=provider_dir,
            )
            self.assertNotIn("{{", html)
            self.assertIn("狮子座", html)
            self.assertIn("综合解读", html)
            with self.assertRaises(CustomStyleError) as ctx:
                kit.save_custom_style(
                    provider_dir,
                    name="坏模板",
                    html="<html><body><p>{{unknown_ph}}</p></body></html>",
                    width=1080,
                    height=1440,
                )
            self.assertIn("rows_html", str(ctx.exception))


def _section(time_text, **overrides):
    values = {
        "time": time_text,
        "summary_star": 4,
        "love_star": 4,
        "work_star": 3,
        "money_star": 3,
        "general_txt": "今日综合解读",
        "love_txt": "今日爱情解读",
        "work_txt": "今日事业解读",
        "money_txt": "今日财运解读",
        "day_notice": "今日提醒",
        "grxz": "射手座",
        "lucky_color": "香槟金",
        "lucky_num": "79",
        "lucky_direction": "正北方",
        "lucky_time": "02:00-04:00",
    }
    values.update(overrides)
    return sources.HoroscopeSection(**values)


def _horoscope_data():
    day = _section("20261224")
    tomorrow = _section("20261225", general_txt="明日综合解读", day_notice="明日提醒")
    week = _section(
        "20261220-20261227",
        general_txt="本周综合解读",
        week_notice="本周提醒",
        xrxz="金牛座",
        lucky_day="星期日",
        health_txt="本周健康解读",
    )
    month = _section(
        "202612",
        general_txt="本月综合解读",
        day_notice="本月提醒",
        month_advantage="本月优势解读",
        month_weakness="本月弱势解读",
        yfxz="天秤座",
        xrxz="金牛座",
    )
    return sources.HoroscopeData(
        star="shizi", day=day, tomorrow=tomorrow, week=week, month=month
    )


class HoroscopeRenderImageTest(_RegistryIsolation, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._snapshot()
        self.provider = HoroscopeProvider(context=SimpleNamespace())
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "provider_data", "horoscope")
        self.posters_dir = os.path.join(self.data_dir, "posters")
        os.makedirs(self.posters_dir, exist_ok=True)

    def tearDown(self):
        self._restore()

    async def _build_content(
        self,
        config=None,
        date_str="2026-12-24",
        now=None,
        state=None,
        send_mode=None,
    ):
        now = now or datetime(2026, 12, 24, 9, 0)
        self.provider._now = lambda: now
        cfg = {"app_key": "own-key"}
        if config:
            cfg.update(config)
        params = {"star": "狮子座"}
        if send_mode is not None:
            params["send_mode"] = send_mode
        ctx = BuildContext(
            params=params,
            date=date_str,
            config=cfg,
            state=state if state is not None else FakeState(),
            data_dir=self.data_dir,
        )
        with mock.patch.object(
            sources, "fetch_star", new=mock.Mock(return_value=_horoscope_data())
        ):
            content = await self.provider.build(ctx)
        return content, ctx

    def _write_png(self, name: str, payload: bytes = b"png") -> str:
        path = os.path.join(self.posters_dir, name)
        with open(path, "wb") as handle:
            handle.write(payload)
        return path

    async def test_build_meta_uses_scene_sections_and_sets_image_form(self):
        content, _ctx = await self._build_content()
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertEqual(content.meta["send_mode"], "both")
        payload = content.meta["poster"]
        self.assertEqual(payload["star"], "狮子座")
        self.assertEqual(payload["date"], "2026-12-24")
        self.assertEqual(payload["scene"], "daily")
        self.assertEqual(payload["sections"], ["day", "tomorrow"])
        self.assertEqual(payload["summary_star"], 4)
        self.assertEqual(payload["general_txt"], "今日综合解读")
        self.assertEqual(payload["lucky_color"], "香槟金")
        self.assertEqual(payload["source"], "ShowAPI 星座运势（872-1）")
        self.assertEqual(payload["data_time"], "2026-12-24")
        self.assertEqual(list(payload["section_data"]), ["day", "tomorrow"])
        # 周日（周起始日）：海报展示 今日 + 本周（不是只展示今日）；场景 key 沿用历史名 "monday"
        week_start, _ctx2 = await self._build_content(
            date_str="2026-12-20", now=datetime(2026, 12, 20, 9, 0)
        )
        self.assertEqual(week_start.meta["sections"], ["day", "week"])
        self.assertEqual(week_start.meta["poster"]["scene"], "monday")
        self.assertEqual(week_start.meta["poster"]["sections"], ["day", "week"])
        self.assertEqual(week_start.meta["poster"]["general_txt"], "今日综合解读")
        self.assertEqual(
            week_start.meta["poster"]["section_data"]["week"]["health_txt"],
            "本周健康解读",
        )
        # 月初（非周日）：今日 + 本月
        monthstart, _ctx3 = await self._build_content(
            date_str="2026-12-01", now=datetime(2026, 12, 1, 9, 0)
        )
        self.assertEqual(monthstart.meta["sections"], ["day", "month"])
        self.assertEqual(monthstart.meta["poster"]["scene"], "monthstart")
        month_section = monthstart.meta["poster"]["section_data"]["month"]
        self.assertEqual(month_section["month_advantage"], "本月优势解读")
        self.assertEqual(month_section["yfxz"], "天秤座")
        # 周日且月初：今日 + 本周 + 本月
        overlap, _ctx4 = await self._build_content(
            date_str="2026-03-01", now=datetime(2026, 3, 1, 9, 0)
        )
        self.assertEqual(overlap.meta["sections"], ["day", "week", "month"])
        self.assertEqual(overlap.meta["poster"]["scene"], "overlap")
        self.assertEqual(overlap.meta["poster"]["sections"], ["day", "week", "month"])

    async def test_query_scene_payload_has_all_four_sections(self):
        data = poster.sample_poster_data(
            "2026-12-25", sections=list(schedule_rules.ALL_SECTIONS)
        )
        self.assertEqual(data["scene"], "query")
        self.assertEqual(data["sections"], list(schedule_rules.ALL_SECTIONS))
        html = poster_html.build_poster_html(
            data, style_name=EXPECTED_NAMES[0], date_str="2026-12-25"
        )
        for kind in schedule_rules.ALL_SECTIONS:
            self.assertIn(f'class="sec sec-{kind}"', html)
        self.assertIn("健康运势", html)
        self.assertIn("本月优势", html)
        self.assertIn("本月弱势", html)
        self.assertNotIn("{{", html)

    async def test_send_mode_text_sets_text_only_and_returns_none(self):
        content, ctx = await self._build_content(send_mode="text")
        self.assertEqual(content.meta["form"], "text_only")
        self.assertEqual(content.meta["send_mode"], "text")
        with (
            mock.patch.object(
                poster_html,
                "render_poster_html",
                new=mock.AsyncMock(side_effect=AssertionError("仅文字不应渲染 HTML")),
            ),
            mock.patch.object(
                poster,
                "render_poster",
                side_effect=AssertionError("仅文字不应渲染 Pillow"),
            ),
        ):
            self.assertIsNone(await self.provider.render_image(content, ctx))

    async def test_render_image_prefers_html_when_engine_ready(self):
        content, ctx = await self._build_content(config={"gen_style_mode": "fixed"})
        html_file = self._write_png("poster_html_test.png", b"html")
        html_mock = mock.AsyncMock(return_value=html_file)
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=True),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available", return_value=False
            ),
            mock.patch.object(poster_html, "render_poster_html", new=html_mock),
            mock.patch.object(
                poster,
                "render_poster",
                side_effect=AssertionError("HTML 成功不应回退 Pillow"),
            ),
        ):
            path = await self.provider.render_image(content, ctx)
        self.assertEqual(path, html_file)
        html_mock.assert_awaited_once()
        args, kwargs = html_mock.call_args
        self.assertEqual(args[0]["star"], "狮子座")
        self.assertEqual(args[0]["scene"], "daily")
        self.assertEqual(args[0]["sections"], ["day", "tomorrow"])
        self.assertIn("section_data", args[0])
        self.assertEqual(kwargs["style_name"], EXPECTED_NAMES[0])
        self.assertEqual(kwargs["date_str"], "2026-12-24")
        self.assertEqual(kwargs["out_dir"], self.posters_dir)
        self.assertEqual(kwargs["data_dir"], self.data_dir)
        self.assertNotIn("background_path", kwargs)
        self.assertEqual(content.meta["poster_style"], EXPECTED_NAMES[0])
        self.assertEqual(ctx.state.get("horoscope", "last_style"), EXPECTED_NAMES[0])

    async def test_image_only_form_renders_poster(self):
        content, ctx = await self._build_content(
            config={"gen_style_mode": "fixed"}, send_mode="image"
        )
        self.assertEqual(content.meta["form"], "image_only")
        self.assertEqual(content.meta["send_mode"], "image")
        html_file = self._write_png("poster_image_only.png", b"html")
        html_mock = mock.AsyncMock(return_value=html_file)
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=True),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available", return_value=False
            ),
            mock.patch.object(poster_html, "render_poster_html", new=html_mock),
        ):
            path = await self.provider.render_image(content, ctx)
        self.assertEqual(path, html_file)
        html_mock.assert_awaited_once()

    async def test_render_image_returns_none_when_engine_not_ready(self):
        content, ctx = await self._build_content(config={"gen_style_mode": "fixed"})
        html_mock = mock.AsyncMock(side_effect=AssertionError("未就绪不应调用 HTML"))
        pillow_mock = mock.Mock(
            side_effect=AssertionError("旧版 Pillow 海报已弃用，不应回退")
        )
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=False),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available", return_value=False
            ),
            mock.patch.object(poster_html, "render_poster_html", new=html_mock),
            mock.patch.object(poster, "render_poster", new=pillow_mock),
        ):
            path = await self.provider.render_image(content, ctx)
        self.assertIsNone(path)
        html_mock.assert_not_awaited()
        pillow_mock.assert_not_called()

    async def test_render_image_returns_none_when_html_and_pillow_unavailable(self):
        content, ctx = await self._build_content(config={"gen_style_mode": "fixed"})
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=False),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available", return_value=False
            ),
            mock.patch.object(poster, "render_poster", return_value=None),
        ):
            path = await self.provider.render_image(content, ctx)
        self.assertIsNone(path)

    async def test_render_image_single_style_fixed_and_state_recorded(self):
        content, ctx = await self._build_content(config={"gen_style_mode": "random"})
        calls = []

        async def fake_html(data, **kwargs):
            calls.append(kwargs["style_name"])
            return self._write_png(f"poster_html_{len(calls)}.png", b"x")

        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=True),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available", return_value=False
            ),
            mock.patch.object(
                poster_html,
                "render_poster_html",
                new=mock.AsyncMock(side_effect=fake_html),
            ),
        ):
            first_path = await self.provider.render_image(content, ctx)
            first_style = ctx.state.get("horoscope", "last_style")
            self.assertTrue(first_path and os.path.isfile(first_path))
            self.assertEqual(first_style, EXPECTED_NAMES[0])
            self.assertEqual(content.meta["poster_style"], first_style)
            second_content, ctx2 = await self._build_content(
                config={"gen_style_mode": "random"}, state=ctx.state
            )
            second_path = await self.provider.render_image(second_content, ctx2)
            self.assertTrue(second_path and os.path.isfile(second_path))
            self.assertEqual(ctx.state.get("horoscope", "last_style"), EXPECTED_NAMES[0])
            self.assertEqual(second_content.meta["poster_style"], EXPECTED_NAMES[0])
            self.assertEqual(calls, [EXPECTED_NAMES[0], EXPECTED_NAMES[0]])


class HoroscopePillowFallbackTest(unittest.TestCase):
    def test_pillow_render_returns_none_when_pillow_missing(self):
        data = poster.sample_poster_data("2026-12-24")
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(sys.modules, {"PIL": None}),
        ):
            self.assertIsNone(
                poster.render_poster(
                    data, out_dir=tmp, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
                )
            )


@unittest.skipUnless(_HAS_PIL, "本机未安装 Pillow，跳过 Pillow 实际绘制测试")
class HoroscopePillowRenderTest(unittest.TestCase):
    def test_render_poster_writes_png(self):
        data = poster.sample_poster_data("2026-12-24")
        with tempfile.TemporaryDirectory() as tmp:
            path = poster.render_poster(
                data, out_dir=tmp, style_name=EXPECTED_NAMES[0], date_str="2026-12-24"
            )
            self.assertTrue(path and os.path.isfile(path))
            self.assertGreater(os.path.getsize(path), 0)
            self.assertIn("poster_2026-12-24_", os.path.basename(path))
            self.assertTrue(os.path.basename(path).endswith(".png"))
