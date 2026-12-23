import json
import os
import tempfile
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub.models import Capabilities
from astrbot_plugin_push_hub.hub.provider import (
    BuildContext,
    CommandSpec,
    Content,
    Health,
    Provider,
    build_default_registry,
)
from astrbot_plugin_push_hub.hub.subscription import format_params
from astrbot_plugin_push_hub.providers import build_builtin_providers
from astrbot_plugin_push_hub.providers.oil_price import (
    GEN_STYLE_MODES,
    INST_SOURCES,
    OilPriceProvider,
)
from astrbot_plugin_push_hub.providers.oil_price.params import (
    DEFAULT_GEN_STYLES,
    DOUBT_TEMPLATES,
    EVENT_OFFICIAL,
    FUEL_LABELS,
    FUELS,
    LITER_COEFFICIENTS,
    POSTER_BASE_TEMPLATE,
    PROVINCE_GROUPS,
    PROVINCES,
    RANGE_WIDTH_THRESHOLD,
    STRANDED_LINE,
    STYLE_POOL,
    WORKDAY_THRESHOLD,
)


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


def _write_temp_file(directory, name, payload=b"fake-background-bytes"):
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


def _reply_text(reply):
    """兼容命令返回纯文本 str 与 CommandReply 两种形态，取出文本。"""
    text = getattr(reply, "text", None)
    return text if isinstance(text, str) else str(reply)


_HTML_POSTER_PATCHER = None
_ENGINE_READY_PATCHER = None


def setUpModule():
    # 本文件既有用例重点验证 Pillow 回退链路：统一让 HTML 渲染返回 None
    global _HTML_POSTER_PATCHER, _ENGINE_READY_PATCHER
    _HTML_POSTER_PATCHER = mock.patch(
        "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
        new=mock.AsyncMock(return_value=None),
    )
    _HTML_POSTER_PATCHER.start()
    # 默认认为渲染引擎就绪（HTML 优先用例按既有链路验证；引擎未就绪回退见 test_oil_poster）
    _ENGINE_READY_PATCHER = mock.patch(
        "astrbot_plugin_push_hub.hub.htmlshot.engine_ready", return_value=True
    )
    _ENGINE_READY_PATCHER.start()


def tearDownModule():
    if _HTML_POSTER_PATCHER is not None:
        _HTML_POSTER_PATCHER.stop()
    if _ENGINE_READY_PATCHER is not None:
        _ENGINE_READY_PATCHER.stop()


class OilPriceDeclarationTest(unittest.TestCase):
    def setUp(self):
        self.provider = OilPriceProvider()

    def test_basic_declaration(self):
        p = self.provider
        self.assertEqual(p.id, "oil_price")
        self.assertEqual(p.name, "油价")
        self.assertEqual(p.description, "各省成品油价格播报与调价提醒")
        self.assertIsInstance(p.capabilities, Capabilities)
        self.assertTrue(p.capabilities.text)
        self.assertTrue(p.capabilities.image)
        self.assertTrue(p.capabilities.gen_prompt)
        self.assertTrue(p.capabilities.instant_query)
        self.assertTrue(p.capabilities.event_trigger)
        self.assertIsInstance(p, Provider)
        self.assertEqual(p.default_schedule.frequency, "daily")
        self.assertEqual(p.default_schedule.time_hhmm, "09:00")
        self.assertEqual(p.events, [EVENT_OFFICIAL])
        self.assertIsNone(p.context)

    def test_params_declaration(self):
        params = self.provider.params
        self.assertEqual(
            [spec.name for spec in params],
            ["kind", "province", "fuels", "show_forecast", "image"],
        )
        kind, province, fuels, show_forecast, image = params
        self.assertEqual(kind.type, "multiselect")
        self.assertEqual(
            [opt["value"] for opt in kind.options],
            ["regular", "official", "monthly"],
        )
        self.assertEqual(
            [opt["label"] for opt in kind.options],
            ["油价播报", "调价公告", "月度走势"],
        )
        self.assertEqual(kind.default, ["regular"])
        self.assertTrue(kind.required)
        self.assertFalse(hasattr(kind, "subscribe_multi"))
        self.assertIsNone(getattr(kind, "groups", None))

        self.assertEqual(province.type, "multiselect")
        self.assertEqual(province.options, list(PROVINCES))
        self.assertEqual(province.default, ["江苏"])
        self.assertTrue(province.required)
        self.assertFalse(hasattr(province, "subscribe_multi"))
        for spec in params:
            self.assertFalse(hasattr(spec, "subscribe_multi"))
        self.assertIsInstance(province.groups, dict)
        self.assertEqual(
            {name: list(items) for name, items in province.groups.items()},
            {name: list(items) for name, items in PROVINCE_GROUPS.items()},
        )

        self.assertEqual(fuels.type, "multiselect")
        self.assertEqual(fuels.options, list(FUELS))
        self.assertEqual(fuels.options, ["92", "95", "98", "0"])
        self.assertEqual(fuels.default, ["92", "95", "98"])
        self.assertTrue(fuels.required)

        self.assertEqual(show_forecast.type, "bool")
        self.assertTrue(show_forecast.default)
        self.assertFalse(show_forecast.required)

        self.assertEqual(image.type, "bool")
        self.assertTrue(image.default)
        self.assertEqual(image.label, "海报图片")
        self.assertIn("AI 海报", image.hint)

    def test_kind_official_declares_event_trigger(self):
        kind = self.provider.params[0]
        by_value = {opt["value"]: opt for opt in kind.options}
        self.assertEqual(by_value["official"].get("trigger"), "event")
        self.assertNotIn("trigger", by_value["regular"])
        self.assertNotIn("trigger", by_value["monthly"])

    def test_config_fields_declaration(self):
        fields = self.provider.config_fields
        names = [f.name for f in fields]
        self.assertEqual(
            names,
            [
                "app_key",
                "inst_sources",
                "inst_verify",
                "forecast_enable",
                "window_days",
                "query_daily_limit",
                "event_poll_seconds",
                "gen_styles",
                "gen_style_mode",
                "ai_background_enable",
            ],
        )
        by_name = {f.name: f for f in fields}
        self.assertEqual(by_name["app_key"].type, "string")
        self.assertTrue(by_name["app_key"].secret)
        self.assertTrue(by_name["app_key"].required)
        self.assertEqual(by_name["app_key"].label, "行情接口密钥（ShowAPI appKey）")
        self.assertIn("showapi.com", by_name["app_key"].hint)
        self.assertEqual(by_name["app_key"].default, "")
        sources_field = by_name["inst_sources"]
        self.assertEqual(sources_field.type, "list")
        self.assertEqual(sources_field.label, "调价预测来源")
        self.assertEqual(sources_field.options, list(INST_SOURCES))
        self.assertEqual(
            [opt["value"] for opt in sources_field.options],
            ["bendibao", "sci99", "jlc", "longzhong"],
        )
        self.assertEqual(
            [opt["label"] for opt in sources_field.options],
            ["本地宝（默认最高）", "卓创资讯官网", "金联创官网", "隆众资讯价格中心"],
        )
        self.assertEqual(sources_field.default, ["bendibao", "sci99", "jlc"])
        self.assertEqual(sources_field.widget, "priority_list")
        self.assertIn("可多选", sources_field.hint)
        self.assertIn("本地宝 → 卓创 → 金联创", sources_field.hint)
        self.assertIn("优先级", sources_field.hint)
        self.assertIn("校验调价来源", sources_field.hint)
        self.assertEqual(by_name["inst_verify"].type, "bool")
        self.assertTrue(by_name["inst_verify"].default)
        self.assertEqual(by_name["forecast_enable"].type, "bool")
        self.assertTrue(by_name["forecast_enable"].default)
        window_days = by_name["window_days"]
        self.assertEqual(window_days.type, "int")
        self.assertEqual(window_days.label, "预测窗口期（天）")
        self.assertEqual(window_days.default, 4)
        self.assertEqual(window_days.minimum, 1)
        self.assertEqual(window_days.maximum, 15)
        self.assertEqual(window_days.section, "预测")
        self.assertIn("窗口期强制推送", window_days.hint)
        limit = by_name["query_daily_limit"]
        self.assertEqual(limit.type, "int")
        self.assertEqual(limit.default, 10)
        self.assertEqual(limit.minimum, 0)
        self.assertEqual(limit.maximum, 1000)
        self.assertIn("0 表示不限制", limit.hint)
        poll = by_name["event_poll_seconds"]
        self.assertEqual(poll.type, "int")
        self.assertEqual(poll.label, "事件轮询间隔（秒）")
        self.assertEqual(poll.default, 600)
        self.assertEqual(poll.minimum, 60)
        self.assertEqual(poll.maximum, 3600)
        self.assertEqual(poll.section, "数据源")
        self.assertIn("event_poll_seconds", poll.hint)
        self.assertNotIn("gen_enable", by_name)
        self.assertNotIn("gen_prompt_template", by_name)
        styles_field = by_name["gen_styles"]
        self.assertEqual(styles_field.type, "objects")
        self.assertEqual(styles_field.default, [])
        self.assertIn("悬停", styles_field.hint)
        self.assertIn("上传自定义 HTML 模板", styles_field.hint)
        self.assertIn("恢复默认风格", styles_field.hint)
        for banned in ("旧 5 套", "新 5 套", "AI 背景", "缓存", "prompt", "留空"):
            self.assertNotIn(banned, styles_field.hint)
        self.assertEqual(styles_field.label, "海报风格")
        mode = by_name["gen_style_mode"]
        self.assertEqual(mode.type, "select")
        self.assertEqual(mode.options, list(GEN_STYLE_MODES))
        self.assertEqual(mode.default, "rotate")
        ai_bg = by_name["ai_background_enable"]
        self.assertEqual(ai_bg.type, "bool")
        self.assertTrue(ai_bg.default)
        self.assertEqual(ai_bg.label, "模型生成海报背景")
        self.assertEqual(ai_bg.section, "海报")
        self.assertIn(
            "关闭后海报只走模板生成（内置 HTML / Pillow 模板与自带装饰背景），"
            "不调用生图模型",
            ai_bg.hint,
        )
        for field in fields:
            self.assertTrue(field.label)
            self.assertTrue(field.hint)
            self.assertIn(field.section, ("基础", "数据源", "预测", "海报"))
        self.assertEqual(
            {f.section for f in fields} <= {"基础", "数据源", "预测", "海报"}, True
        )

    def test_params_constants(self):
        self.assertEqual(len(PROVINCES), 31)
        self.assertIn("江苏", PROVINCES)
        self.assertIn("北京", PROVINCES)
        self.assertIn("新疆", PROVINCES)
        self.assertEqual(len(set(PROVINCES)), 31)
        self.assertEqual(
            list(PROVINCE_GROUPS),
            ["华北", "东北", "华东", "华中", "华南", "西南", "西北"],
        )
        flat_groups = [province for items in PROVINCE_GROUPS.values() for province in items]
        self.assertEqual(len(flat_groups), 31)
        self.assertEqual(len(set(flat_groups)), 31)
        self.assertEqual(set(flat_groups), set(PROVINCES))
        self.assertEqual(
            PROVINCE_GROUPS["华北"], ("北京", "天津", "河北", "山西", "内蒙古")
        )
        self.assertEqual(
            PROVINCE_GROUPS["华东"],
            ("上海", "江苏", "浙江", "安徽", "福建", "江西", "山东"),
        )
        self.assertEqual(FUELS, ("92", "95", "98", "0"))
        self.assertEqual(
            FUEL_LABELS,
            {"92": "92 号汽油", "95": "95 号汽油", "98": "98 号汽油", "0": "0 号柴油"},
        )
        self.assertEqual(WORKDAY_THRESHOLD, 9)
        self.assertEqual(RANGE_WIDTH_THRESHOLD, 250)
        self.assertEqual(STRANDED_LINE, 50)
        self.assertEqual(
            LITER_COEFFICIENTS,
            {"92": 0.00079, "95": 0.00084, "98": 0.00084, "0": 0.00085},
        )
        self.assertEqual(EVENT_OFFICIAL, "oil_adjust_official")
        self.assertTrue(DOUBT_TEMPLATES)
        self.assertTrue(STYLE_POOL)
        self.assertEqual(len(DEFAULT_GEN_STYLES), 10)
        names = [item["name"] for item in DEFAULT_GEN_STYLES]
        self.assertEqual(
            names,
            [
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
            ],
        )
        self.assertEqual(STYLE_POOL, tuple(names))
        for item in DEFAULT_GEN_STYLES:
            self.assertTrue(item["enabled"])
            self.assertTrue(item["prompt"])
            self.assertNotIn("{content}", item["prompt"])
            self.assertNotIn("逐行照抄", item["prompt"])
            self.assertNotIn("{", item["prompt"])
            self.assertNotIn("}", item["prompt"])
        for placeholder in (
            "{province}",
            "{date}",
            "{content}",
            "{style_prompt}",
        ):
            self.assertIn(placeholder, POSTER_BASE_TEMPLATE)


class OilPriceValidateConfigTest(unittest.TestCase):
    def setUp(self):
        self.provider = OilPriceProvider()

    def test_defaults(self):
        clean, errors = self.provider.validate_config({})
        self.assertEqual(errors, [])
        self.assertEqual(clean["app_key"], "")
        self.assertEqual(clean["inst_sources"], ["bendibao", "sci99", "jlc"])
        self.assertTrue(clean["inst_verify"])
        self.assertTrue(clean["forecast_enable"])
        self.assertEqual(clean["window_days"], 4)
        self.assertEqual(clean["query_daily_limit"], 10)
        self.assertEqual(clean["event_poll_seconds"], 600)
        self.assertEqual(clean["gen_styles"], [])
        self.assertEqual(clean["gen_style_mode"], "rotate")

    def test_valid_values_and_inst_sources(self):
        for value in ("bendibao", "sci99", "jlc"):
            clean, errors = self.provider.validate_config({"inst_sources": [value]})
            self.assertEqual(errors, [])
            self.assertEqual(clean["inst_sources"], [value])
        clean, errors = self.provider.validate_config(
            {"inst_sources": ["jlc", "bendibao", "sci99", "bendibao", "unknown"]}
        )
        self.assertEqual(errors, [])
        self.assertEqual(clean["inst_sources"], ["jlc", "bendibao", "sci99"])
        clean, errors = self.provider.validate_config(
            {
                "app_key": "k-1",
                "inst_sources": ["jlc", "sci99"],
                "inst_verify": False,
                "forecast_enable": False,
                "query_daily_limit": 0,
                "gen_styles": [
                    {"name": " 清爽蓝 ", "prompt": " 模板 {content} ", "enabled": True},
                    {"name": "暖阳橙", "prompt": "模板2 {content}", "enabled": False},
                    {"name": "清爽蓝", "prompt": "重复名应丢弃", "enabled": True},
                    {"name": "空提示词", "prompt": "   "},
                    {"name": "", "prompt": "缺名应丢弃"},
                    "不是对象",
                    1,
                ],
                "gen_style_mode": "fixed",
            }
        )
        self.assertEqual(errors, [])
        self.assertEqual(clean["app_key"], "k-1")
        self.assertEqual(clean["inst_sources"], ["jlc", "sci99"])
        self.assertFalse(clean["inst_verify"])
        self.assertFalse(clean["forecast_enable"])
        self.assertEqual(clean["query_daily_limit"], 0)
        self.assertEqual(
            clean["gen_styles"],
            [
                {"name": "清爽蓝", "prompt": "模板 {content}", "enabled": True},
                {"name": "暖阳橙", "prompt": "模板2 {content}", "enabled": False},
            ],
        )
        self.assertEqual(clean["gen_style_mode"], "fixed")
        clean, errors = self.provider.validate_config({"query_daily_limit": 1000})
        self.assertEqual(errors, [])
        self.assertEqual(clean["query_daily_limit"], 1000)

    def test_empty_and_invalid_inst_sources(self):
        default = ["bendibao", "sci99", "jlc"]
        for raw in ([], None, ["unknown", 1, None, ""]):
            clean, errors = self.provider.validate_config({"inst_sources": raw})
            self.assertEqual(errors, [], raw)
            self.assertEqual(clean["inst_sources"], default, raw)
        clean, errors = self.provider.validate_config({"inst_sources": "sci99"})
        self.assertEqual(errors, [])
        self.assertEqual(clean["inst_sources"], ["sci99"])
        for bad in (123, {"a": 1}, True):
            clean, errors = self.provider.validate_config({"inst_sources": bad})
            self.assertEqual(len(errors), 1, bad)
            self.assertIn("调价预测来源", errors[0])
            self.assertEqual(clean["inst_sources"], default, bad)

    def test_hub_settings_preserves_priority_order_and_filters_unknown(self):
        from astrbot_plugin_push_hub.hub import settings

        cfg = {}
        values, errors, _changed = settings.apply_provider_update(
            cfg,
            self.provider,
            {"inst_sources": ["jlc", "unknown", "sci99", "jlc"]},
        )
        self.assertEqual(errors, [])
        self.assertEqual(values["inst_sources"], ["jlc", "sci99"])
        self.assertEqual(cfg["providers"]["oil_price"]["inst_sources"], ["jlc", "sci99"])
        fields = {item["name"]: item for item in settings.provider_fields(self.provider)}
        self.assertEqual(fields["inst_sources"]["widget"], "priority_list")
        values2, errors2, _changed2 = settings.apply_provider_update(
            cfg, self.provider, {"inst_sources": []}
        )
        self.assertEqual(errors2, [])
        self.assertEqual(values2["inst_sources"], ["bendibao", "sci99", "jlc"])
        values3, errors3, _changed3 = settings.apply_provider_update(
            cfg, self.provider, {"inst_sources": ["sci99", "jlc"]}
        )
        self.assertEqual(errors3, [])
        self.assertEqual(values3["inst_sources"], ["sci99", "jlc"])

    def test_window_days_validation(self):
        for value in (1, 4, 15):
            clean, errors = self.provider.validate_config({"window_days": value})
            self.assertEqual(errors, [], value)
            self.assertEqual(clean["window_days"], value)
        for bad in (0, 16, -1, "abc", True, 1.5):
            clean, errors = self.provider.validate_config({"window_days": bad})
            self.assertEqual(len(errors), 1, bad)
            self.assertIn("预测窗口期", errors[0])
            self.assertEqual(clean["window_days"], 4, bad)

    def test_window_days_helper_defaults_and_clamps(self):
        self.assertEqual(self.provider._window_days({}), 4)
        self.assertEqual(self.provider._window_days(None), 4)
        self.assertEqual(self.provider._window_days({"window_days": "bad"}), 4)
        self.assertEqual(self.provider._window_days({"window_days": True}), 4)
        self.assertEqual(self.provider._window_days({"window_days": 1}), 1)
        self.assertEqual(self.provider._window_days({"window_days": 15}), 15)
        self.assertEqual(self.provider._window_days({"window_days": 0}), 1)
        self.assertEqual(self.provider._window_days({"window_days": 99}), 15)

    def test_invalid_ranges(self):
        for bad in (-1, 1001, "abc", True, 1.5):
            clean, errors = self.provider.validate_config({"query_daily_limit": bad})
            self.assertEqual(len(errors), 1, bad)
            self.assertIn("每日查询上限", errors[0])
            self.assertEqual(clean["query_daily_limit"], 10)

    def test_event_poll_seconds_validation(self):
        for value in (60, 600, 3600):
            clean, errors = self.provider.validate_config({"event_poll_seconds": value})
            self.assertEqual(errors, [], value)
            self.assertEqual(clean["event_poll_seconds"], value)
        for bad in (59, 3601, -1, "abc", True, 1.5):
            clean, errors = self.provider.validate_config({"event_poll_seconds": bad})
            self.assertEqual(len(errors), 1, bad)
            self.assertIn("事件轮询间隔", errors[0])
            self.assertEqual(clean["event_poll_seconds"], 600, bad)

    def test_invalid_options_and_styles(self):
        clean, errors = self.provider.validate_config({"gen_style_mode": "random"})
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("风格选择方式" in item for item in errors))
        self.assertEqual(clean["gen_style_mode"], "rotate")
        clean, errors = self.provider.validate_config({"gen_styles": "清爽蓝"})
        self.assertEqual(len(errors), 1)
        self.assertIn("海报风格", errors[0])
        self.assertEqual(clean["gen_styles"], [])
        clean, errors = self.provider.validate_config({"gen_styles": ["ok", 1]})
        self.assertEqual(errors, [])
        self.assertEqual(clean["gen_styles"], [])

    def test_unknown_keys_ignored_and_empty_app_key_allowed(self):
        clean, errors = self.provider.validate_config(
            {
                "unknown": "x",
                "enable": False,
                "app_key": "  ",
                "inst_source_url": "https://m.bendibao.com/x",
                "inst_source": "sci99",
            }
        )
        self.assertEqual(errors, [])
        self.assertNotIn("unknown", clean)
        self.assertNotIn("enable", clean)
        self.assertNotIn("inst_source_url", clean)
        self.assertNotIn("inst_source", clean)
        self.assertEqual(clean["app_key"], "  ")
        self.assertEqual(clean["inst_sources"], ["bendibao", "sci99", "jlc"])

    def test_bool_and_str_coercion(self):
        clean, errors = self.provider.validate_config(
            {
                "app_key": None,
                "inst_verify": "false",
                "forecast_enable": 0,
                "gen_styles": None,
            }
        )
        self.assertEqual(errors, [])
        self.assertEqual(clean["app_key"], "")
        self.assertFalse(clean["inst_verify"])
        self.assertFalse(clean["forecast_enable"])
        self.assertEqual(clean["gen_styles"], [])

    def test_ai_background_enable_validation(self):
        clean, errors = self.provider.validate_config({})
        self.assertEqual(errors, [])
        self.assertTrue(clean["ai_background_enable"])
        for value in ("false", 0, "0", "off"):
            clean, errors = self.provider.validate_config({"ai_background_enable": value})
            self.assertEqual(errors, [], value)
            self.assertFalse(clean["ai_background_enable"], value)
        for value in (True, "true", 1, "on"):
            clean, errors = self.provider.validate_config({"ai_background_enable": value})
            self.assertEqual(errors, [], value)
            self.assertTrue(clean["ai_background_enable"], value)


class OilPriceCommandsAndHealthTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = OilPriceProvider()

    async def test_commands(self):
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        commands = self.provider.commands()
        self.assertEqual(len(commands), 2)
        for spec in commands:
            self.assertIsInstance(spec, CommandSpec)
            self.assertTrue(spec.requires_subscription)
            self.assertTrue(callable(spec.handler))
        oil = commands[0]
        self.assertEqual(oil.command, "油价")
        self.assertEqual(oil.aliases, ["油价查询", "查油价"])
        window = commands[1]
        self.assertEqual(window.command, "调价窗口")
        self.assertEqual(window.aliases, [])
        pred = Prediction(
            tier="countdown",
            source="self",
            window_date=date(2026, 12, 24),
            in_window=False,
            days_to_window=3,
        )
        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.OilPriceProvider._render_oil_poster",
                new=mock.AsyncMock(return_value=None),
            ),
        ):
            reply = await oil.handler(None, "")
            self.assertIsInstance(reply, (str, CommandReply))
            text = _reply_text(reply)
            self.assertIn("江苏油价", text)
            self.assertNotIn("建设中", text)
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.OilPriceProvider._render_oil_poster",
                new=mock.AsyncMock(return_value=None),
            ),
        ):
            reply2 = await window.handler(None, "")
            self.assertIsInstance(reply2, (str, CommandReply))
            text2 = _reply_text(reply2)
            self.assertIn("调价窗口", text2)
            self.assertNotIn("建设中", text2)

    async def test_oil_commands_remember_prediction_cache(self):
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        class _FakeState:
            def __init__(self):
                self.data = {}

            def get(self, provider_id, key, default=None):
                return self.data.get((provider_id, key), default)

            def set(self, provider_id, key, value):
                self.data[(provider_id, key)] = value

        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        state = _FakeState()
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=date(2026, 12, 24),
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            in_window=True,
            days_to_window=2,
        )
        handler = self.provider.commands()[0].handler
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.OilPriceProvider._render_oil_poster",
                new=mock.AsyncMock(return_value=None),
            ),
        ):
            reply = await handler(None, "", self._oil_cctx(state=state))
        self.assertIn("江苏油价", _reply_text(reply))
        saved = state.get("oil_price", "predict:2026-12-24")
        self.assertIsInstance(saved, dict)
        self.assertEqual(saved["tier"], "range")
        self.assertEqual(saved["direction"], "down")
        self.assertEqual(saved["per_ton"], -315.0)
        self.assertEqual(saved["per_ton_min"], -330.0)
        self.assertEqual(saved["per_ton_max"], -300.0)

        state2 = _FakeState()
        pred2 = Prediction(
            tier="direction",
            source="inst",
            window_date=date(2026, 12, 24),
            direction="down",
            in_window=True,
            days_to_window=2,
        )
        window_handler = self.provider.commands()[1].handler
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred2, prices)),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.OilPriceProvider._render_oil_poster",
                new=mock.AsyncMock(return_value=None),
            ),
        ):
            reply2 = await window_handler(None, "", self._oil_cctx(state=state2))
        self.assertIn("调价窗口", _reply_text(reply2))
        saved2 = state2.get("oil_price", "predict:2026-12-24")
        self.assertIsInstance(saved2, dict)
        self.assertEqual(saved2["tier"], "direction")
        self.assertEqual(saved2["direction"], "down")

    def _oil_cctx(
        self,
        *,
        config=None,
        prefs=None,
        state=None,
        data_dir="",
        today="2026-12-18",
    ):
        from astrbot_plugin_push_hub.hub.commands import CommandContext

        return CommandContext(
            provider_id="oil_price",
            config=dict(config or {}),
            state=state,
            data_dir=data_dir,
            today=today,
            prefs=prefs,
        )

    async def test_oil_command_official_effective_day_keeps_official_text_and_meta(
        self,
    ):
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        pred = Prediction(
            tier="official",
            source="official",
            window_date=date(2026, 12, 23),
            direction="down",
            per_ton=-320.0,
            per_liter={"92": -0.25},
            in_window=False,
            days_to_window=-1,
        )
        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        handler = self.provider.commands()[0].handler
        cctx = self._oil_cctx(today="2026-12-24")
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.OilPriceProvider._render_oil_poster",
                new=mock.AsyncMock(return_value=None),
            ) as render,
        ):
            reply = await handler(None, "", cctx)
        text = _reply_text(reply)
        self.assertIn("92 号汽油：7.99 元/升（公告 ↓降约 0.25）", text)
        self.assertIn("⚡ 官方公告：每吨下调 320 元（12月24日生效）", text)
        meta = render.await_args.args[0]
        self.assertFalse(meta["in_window"])
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 24))
        self.assertEqual(data["fuels"][0]["badge"], "公告 ↓降约 0.25")
        self.assertEqual(data["forecast_text"], "官方公告：每吨下调 320 元（12月24日生效）")

    def _oil_fixtures(self):
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        pred = Prediction(
            tier="countdown",
            source="self",
            window_date=date(2026, 12, 24),
            in_window=False,
            days_to_window=6,
        )
        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        return pred, prices

    @staticmethod
    def _oil_event():
        return SimpleNamespace(
            unified_msg_origin="telegram:GroupMessage:1",
            get_sender_id=lambda: "u1",
        )

    async def test_oil_command_returns_text_image_reply_when_enabled(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(
            image_settings=lambda: {
                "enable": True,
                "service": "svc",
                "aspect_ratio": "3:4",
                "timeout": 30,
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            bg_file = _write_temp_file(tmp, "ai-bg.png")
            cctx = self._oil_cctx(
                config={
                    "ai_background_enable": True,
                    "gen_styles": [
                        {
                            "name": "极简红",
                            "prompt": "极简红：{province}\n{content}",
                            "enabled": True,
                        }
                    ],
                    "gen_style_mode": "fixed",
                },
                prefs=prefs,
                data_dir=tmp,
            )
            handler = self.provider.commands()[0].handler
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ) as available,
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=bg_file),
                ) as generate,
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ) as render,
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("江苏油价", reply.text)
            self.assertTrue(reply.image_path)
            self.assertTrue(os.path.isfile(reply.image_path))
            self.assertIn("poster_2026-12-18_江苏_", os.path.basename(reply.image_path))
            self.assertIn(
                os.path.join("provider_data", "oil_price", "posters"),
                reply.image_path,
            )
            available.assert_called_once_with(None, "svc")
            generate.assert_awaited_once()
            args, kwargs = generate.call_args
            prompt = args[1]
            self.assertIn("只画背景和装饰插画", prompt)
            self.assertIn("绝对不要出现任何文字", prompt)
            self.assertIn("极简红：{province}", prompt)
            self.assertNotIn("{content}", prompt)
            self.assertNotIn(reply.text, prompt)
            self.assertEqual(kwargs["aspect_ratio"], "3:4")
            self.assertEqual(kwargs["timeout"], 30)
            self.assertEqual(kwargs["service_hint"], "svc")
            self.assertEqual(kwargs["umo"], "telegram:GroupMessage:1")
            render.assert_called_once()

    async def test_oil_command_prefers_html_poster_when_available(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(image_settings=lambda: {"enable": True})
        with tempfile.TemporaryDirectory() as tmp:
            cctx = self._oil_cctx(
                config={
                    "gen_styles": [
                        {
                            "name": "极简红",
                            "prompt": "极简红：{province}\n{content}",
                            "enabled": True,
                        }
                    ],
                    "gen_style_mode": "fixed",
                },
                prefs=prefs,
                data_dir=tmp,
            )
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(
                posters_dir, "poster_html_2026-12-18_江苏_1234abcd.png"
            )
            with open(html_path, "wb") as handle:
                handle.write(b"html-png")
            handler = self.provider.commands()[0].handler
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(side_effect=AssertionError("无生图服务不应调用")),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(return_value=html_path),
                ) as html_render,
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=AssertionError("HTML 成功不应回退 Pillow"),
                ) as pillow,
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(reply.image_path, html_path)
            html_render.assert_awaited_once()
            pillow.assert_not_called()
            kwargs = html_render.call_args.kwargs
            self.assertEqual(kwargs["style_name"], "极简红")
            self.assertEqual(kwargs["date_str"], "2026-12-18")
            self.assertIn(os.path.join("provider_data", "oil_price"), kwargs["data_dir"])
            self.assertEqual(kwargs["out_dir"], posters_dir)

    async def test_oil_command_sends_wait_message_before_generating_image(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(
            image_settings=lambda: {
                "enable": True,
                "service": "svc",
                "aspect_ratio": "3:4",
                "timeout": 30,
            }
        )
        order = []
        sent = []

        async def fake_send(chain):
            order.append("send")
            sent.append(chain)

        with tempfile.TemporaryDirectory() as tmp:
            bg_file = _write_temp_file(tmp, "ai-bg.png")

            async def fake_generate(*args, **kwargs):
                order.append("generate")
                return bg_file

            cctx = self._oil_cctx(
                config={
                    "gen_styles": [
                        {
                            "name": "极简红",
                            "prompt": "极简红：{province}\n{content}",
                            "enabled": True,
                        }
                    ],
                    "gen_style_mode": "fixed",
                },
                prefs=prefs,
                data_dir=tmp,
            )
            event = SimpleNamespace(
                unified_msg_origin="telegram:GroupMessage:1",
                get_sender_id=lambda: "u1",
                send=fake_send,
            )
            handler = self.provider.commands()[0].handler
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=fake_generate,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ),
            ):
                reply = await handler(event, "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertTrue(reply.image_path)
            self.assertEqual(order, ["send", "generate"])
            self.assertEqual(len(sent), 1)
            wait_text = sent[0].chain[0].text
            self.assertIn("收到喵", wait_text)
            self.assertIn("正在查询江苏油价并生成海报", wait_text)
            self.assertIn("请稍等", wait_text)
            # 背景当天已缓存：第二次请求不再发等待提示也不再调用 AI 生图
            bg_cache = os.path.join(
                tmp, "provider_data", "oil_price", "posters", "bg_red_promo_2026-12-18.png"
            )
            self.assertTrue(os.path.isfile(bg_cache))
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(
                        side_effect=AssertionError("缓存命中不应再生成背景")
                    ),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ),
            ):
                reply2 = await handler(event, "", cctx)
            self.assertIsInstance(reply2, CommandReply)
            self.assertEqual(order, ["send", "generate"])

    async def test_oil_command_no_wait_message_when_image_service_unavailable(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(image_settings=lambda: {"enable": True})
        sent = []

        async def fake_send(chain):
            sent.append(chain)

        event = SimpleNamespace(
            unified_msg_origin="telegram:GroupMessage:1",
            get_sender_id=lambda: "u1",
            send=fake_send,
        )
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            cctx = self._oil_cctx(prefs=prefs, data_dir=tmp)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(side_effect=AssertionError("无生图服务不应调用")),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ) as render,
            ):
                reply = await handler(event, "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("江苏油价", reply.text)
            self.assertTrue(reply.image_path)
            self.assertTrue(os.path.isfile(reply.image_path))
            self.assertEqual(sent, [])
            render.assert_called_once()
            self.assertIsNone(render.call_args.kwargs["background_path"])

    async def test_oil_command_uses_fallback_poster_when_image_unavailable(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(image_settings=lambda: {"enable": True})
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            cctx = self._oil_cctx(prefs=prefs, data_dir=tmp)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=False,
                ) as available,
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(side_effect=AssertionError("无生图服务不应调用")),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ) as render,
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("江苏油价", reply.text)
            self.assertTrue(reply.image_path)
            self.assertTrue(os.path.isfile(reply.image_path))
            available.assert_called_once()
            render.assert_called_once()
            self.assertIsNone(render.call_args.kwargs["background_path"])
            bg_cache = os.path.join(
                tmp,
                "provider_data",
                "oil_price",
                "posters",
                "bg_red_promo_2026-12-18.png",
            )
            self.assertFalse(os.path.isfile(bg_cache))

    async def test_oil_command_ai_background_disabled_uses_template_only(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(
            image_settings=lambda: {
                "enable": True,
                "service": "svc",
                "aspect_ratio": "3:4",
                "timeout": 30,
            }
        )
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            cached_bg = _write_temp_file(posters_dir, "bg_red_promo_2026-12-18.png")
            cctx = self._oil_cctx(
                config={
                    "ai_background_enable": False,
                    "gen_styles": [
                        {
                            "name": "极简红",
                            "prompt": "极简红：{province}\n{content}",
                            "enabled": True,
                        }
                    ],
                    "gen_style_mode": "fixed",
                },
                prefs=prefs,
                data_dir=tmp,
            )
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    side_effect=AssertionError("关闭模型背景时不应检查生图服务"),
                ) as available,
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(
                        side_effect=AssertionError("关闭模型背景时不应调用生图模型")
                    ),
                ) as generate,
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ) as render,
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("江苏油价", reply.text)
            self.assertTrue(reply.image_path)
            self.assertTrue(os.path.isfile(reply.image_path))
            available.assert_not_called()
            generate.assert_not_awaited()
            render.assert_called_once()
            self.assertIsNone(render.call_args.kwargs["background_path"])
            self.assertTrue(os.path.isfile(cached_bg))
            with open(cached_bg, "rb") as handle:
                self.assertEqual(handle.read(), b"fake-background-bytes")

    async def test_oil_command_skips_image_when_platform_image_disabled(self):
        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(image_settings=lambda: {"enable": False})
        cctx = self._oil_cctx(prefs=prefs)
        handler = self.provider.commands()[0].handler
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available",
                side_effect=AssertionError("平台关闭生图时不应检查服务"),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(side_effect=AssertionError("平台关闭生图时不应调用")),
            ),
        ):
            reply = await handler(self._oil_event(), "", cctx)
        self.assertIsInstance(reply, str)
        self.assertIn("江苏油价", reply)

    async def test_oil_command_ai_background_failure_still_returns_fallback_poster(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(image_settings=lambda: {"enable": True})
        handler = self.provider.commands()[0].handler
        for generate in (
            mock.AsyncMock(return_value=None),
            mock.AsyncMock(side_effect=RuntimeError("image timeout")),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                cctx = self._oil_cctx(prefs=prefs, data_dir=tmp)
                with (
                    mock.patch(
                        "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                        new=mock.AsyncMock(return_value=(pred, prices)),
                    ),
                    mock.patch(
                        "astrbot_plugin_push_hub.hub.imagegen.image_available",
                        return_value=True,
                    ),
                    mock.patch(
                        "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                        new=generate,
                    ),
                    mock.patch(
                        "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                        side_effect=_fake_render_poster,
                    ) as render,
                ):
                    reply = await handler(self._oil_event(), "", cctx)
                self.assertIsInstance(reply, CommandReply)
                self.assertIn("江苏油价", reply.text)
                self.assertTrue(reply.image_path)
                generate.assert_awaited_once()
                render.assert_called_once()
                call_kwargs = render.call_args.kwargs
                self.assertIsNone(call_kwargs["background_path"])
                bg_cache = os.path.join(
                    tmp,
                    "provider_data",
                    "oil_price",
                    "posters",
                    "bg_red_promo_2026-12-18.png",
                )
                self.assertFalse(os.path.isfile(bg_cache))

    async def test_oil_command_returns_text_only_when_poster_render_fails(self):
        pred, prices = self._oil_fixtures()
        prefs = SimpleNamespace(image_settings=lambda: {"enable": True})
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            cctx = self._oil_cctx(prefs=prefs, data_dir=tmp)
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=None),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    return_value=None,
                ),
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, str)
            self.assertIn("江苏油价", reply)

    def test_parse_fuels_fallback_keeps_92(self):
        self.assertEqual(OilPriceProvider._parse_fuels({}), ["92"])
        self.assertEqual(OilPriceProvider._parse_fuels({"fuels": []}), ["92"])
        self.assertEqual(OilPriceProvider._parse_fuels({"fuels": ["95", ""]}), ["95"])

    async def test_default_params_and_test_message_show_default_fuels(self):
        from astrbot_plugin_push_hub.hub.subscription import (
            default_params,
            format_params,
        )
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        params = default_params(self.provider)
        self.assertEqual(params["fuels"], ["92", "95", "98"])
        self.assertIn("油号：92、95、98", format_params(self.provider, params))

        pred = Prediction(
            tier="countdown",
            source="self",
            window_date=date(2026, 12, 24),
            in_window=False,
            days_to_window=6,
        )
        prices = ProvincePrices(
            fuels={
                "92": FuelQuote(7.99),
                "95": FuelQuote(8.49),
                "98": FuelQuote(8.99),
            },
            next_change_time="20261225",
        )
        ctx = BuildContext(
            params=params,
            date="2026-12-18",
            config={"app_key": "k"},
            state=None,
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(pred, prices)),
        ):
            content = await self.provider.build(ctx)
        self.assertIsNotNone(content)
        self.assertEqual(content.meta["fuels"], ["92", "95", "98"])
        self.assertIn("92 号汽油：7.99 元/升", content.text)
        self.assertIn("95 号汽油：8.49 元/升", content.text)
        self.assertIn("98 号汽油：8.99 元/升", content.text)

    def test_health_default_not_ready(self):
        health = self.provider.health()
        self.assertIsInstance(health, Health)
        self.assertFalse(health.ready)
        self.assertTrue(health.detail)

    def test_health_reads_context_config(self):
        # 调价预测来源有默认全选，不因未配置来源报缺配置
        partial = OilPriceProvider(context={"app_key": "k"})
        self.assertTrue(partial.health().ready)
        missing = OilPriceProvider()
        self.assertFalse(missing.health().ready)
        self.assertIn("ShowAPI appKey", missing.health().detail)
        ready_ctx = SimpleNamespace(
            config={
                "providers": {
                    "oil_price": {
                        "app_key": "k",
                        "inst_sources": ["bendibao"],
                    }
                }
            }
        )
        ready = OilPriceProvider(context=ready_ctx)
        self.assertTrue(ready.health().ready)
        direct = OilPriceProvider(
            context={"app_key": "k", "inst_sources": ["sci99", "jlc"]}
        )
        self.assertTrue(direct.health().ready)

    def test_health_with_saved_config(self):
        # 线上问题回归：插件 context 不带 config 时，settings/provider 需把保存的配置传给 health
        from astrbot_plugin_push_hub.hub import settings as hub_settings

        provider = OilPriceProvider()
        cfg = {"providers": {"oil_price": {"app_key": "k"}}}
        self.assertTrue(provider.health(cfg).ready)
        self.assertTrue(provider.health({"providers": {}}).ready is False)
        payload = hub_settings.provider_config_payload(provider, cfg)
        self.assertTrue(payload["health"]["ready"])
        desc = hub_settings.provider_describe(provider, cfg)
        self.assertTrue(desc["health"]["ready"])
        self.assertFalse(hub_settings.provider_health(provider, {"providers": {}})["ready"])

    async def test_placeholder_contract_methods(self):
        provider = self.provider
        ctx = BuildContext(params={}, date="2026-12-18")
        self.assertIsNone(await provider.build(ctx))
        self.assertIsNone(provider.render_text(Content("oil_price", "k", "d", "t")))
        self.assertIsNone(await provider.render_image(Content("oil_price", "k", "d", "t")))
        self.assertIsNone(provider.build_prompt(Content("oil_price", "k", "d", "t")))
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.sources.fetch_official_adjustments",
            return_value=[],
        ):
            self.assertEqual(await provider.poll_events(), [])
            self.assertEqual(await provider.poll_events(ctx), [])


def _make_oil_db():
    from astrbot_plugin_push_hub.hub.db import Database

    db = Database(":memory:")
    db.migrate()
    return db


def _insert_oil_item(
    db,
    umo,
    params,
    *,
    scope="group",
    visibility="group",
    owner_sender_id=None,
    status="active",
    enabled=1,
    frequency="daily",
    cancelled_at=None,
):
    from astrbot_plugin_push_hub.hub.db import now_iso

    ts = now_iso()
    seq = db.connection.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
    identity = f"{umo}#{seq}"
    sub_cursor = db.execute(
        "INSERT INTO subscriptions (target_kind, identity, umo, scope, "
        "display_name, status, created_by, created_at, updated_at) "
        "VALUES ('umo', ?, ?, ?, '测试', ?, 'owner', ?, ?)",
        (identity, umo, scope, status, ts, ts),
    )
    params_key = json.dumps(params, ensure_ascii=False, sort_keys=True)
    item_cursor = db.execute(
        "INSERT INTO subscription_items (subscription_id, provider_id, "
        "params_json, params_key, frequency, weekdays_json, time_hhmm, enabled, "
        "visibility, owner_sender_id, cancelled_at, created_at, updated_at) "
        "VALUES (?, 'oil_price', ?, ?, ?, '[]', '08:00', ?, ?, ?, ?, ?, ?)",
        (
            sub_cursor.lastrowid,
            json.dumps(params, ensure_ascii=False),
            params_key,
            frequency,
            enabled,
            visibility,
            owner_sender_id,
            cancelled_at,
            ts,
            ts,
        ),
    )
    return sub_cursor.lastrowid, item_cursor.lastrowid


class OilPriceQuerySubscriptionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = OilPriceProvider()
        self.db = _make_oil_db()
        self.addCleanup(self.db.close)

    def _prices(self):
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        return ProvincePrices(
            fuels={
                "92": FuelQuote(7.99, 7.75, 0.24, 3.2),
                "95": FuelQuote(8.49, 8.25, 0.24, 3.0),
                "98": FuelQuote(9.29, 9.05, 0.24, 2.6),
                "0": FuelQuote(7.65, 7.41, 0.24, 3.2),
                "89": FuelQuote(7.2, 7.0, 0.2, 2.8),
            },
            before_change_time="2026-12-10 24时",
            next_change_time="20261225",
        )

    def _pred(self):
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction

        return Prediction(
            tier="range",
            source="inst",
            window_date=date(2026, 12, 24),
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            in_window=True,
            days_to_window=2,
        )

    def _cctx(self, actor=None, db=None, *, config=None, prefs=None, data_dir=""):
        from astrbot_plugin_push_hub.hub.commands import CommandContext

        return CommandContext(
            provider_id="oil_price",
            config=dict(config or {}),
            state=None,
            data_dir=data_dir,
            today="2026-12-18",
            prefs=prefs,
            actor=actor,
            db=db,
        )

    @staticmethod
    def _event(sent=None):
        async def fake_send(chain):
            if sent is not None:
                sent.append(chain)

        return SimpleNamespace(
            unified_msg_origin="telegram:GroupMessage:1",
            get_sender_id=lambda: "u1",
            send=fake_send,
        )

    @staticmethod
    def _prefs(enable=True):
        return SimpleNamespace(
            image_settings=lambda: {
                "enable": enable,
                "service": "svc",
                "aspect_ratio": "3:4",
                "timeout": 30,
            }
        )

    @staticmethod
    def _style_config():
        return {
            "gen_styles": [
                {
                    "name": "极简红",
                    "prompt": "极简红：{province}",
                    "enabled": True,
                }
            ],
            "gen_style_mode": "fixed",
        }

    async def test_oil_query_uses_subscribed_fuels_and_omits_89(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {
                "province": ["江苏"],
                "fuels": ["92", "95", "98", "0"],
                "show_forecast": True,
                "image": True,
            },
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            bg_file = _write_temp_file(tmp, "bg.png")
            cctx = self._cctx(
                actor=actor,
                db=self.db,
                config=self._style_config(),
                prefs=self._prefs(),
                data_dir=tmp,
            )
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=bg_file),
                ) as generate,
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ) as render,
            ):
                reply = await handler(self._event(), "江苏", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("江苏油价", reply.text)
            for label in ("92 号汽油", "95 号汽油", "98 号汽油", "0 号柴油"):
                self.assertIn(label, reply.text)
            self.assertNotIn("89", reply.text)
            self.assertIn("（预测 ↓降约 0.24~0.26）", reply.text)
            generate.assert_awaited_once()
            prompt = generate.call_args.args[1]
            self.assertIn("只画背景和装饰插画", prompt)
            self.assertIn("绝对不要出现任何文字", prompt)
            self.assertIn("极简红：{province}", prompt)
            self.assertNotIn("89", prompt)
            self.assertNotIn("0号柴油", prompt)
            render.assert_called_once()
            data = render.call_args.args[0]
            self.assertEqual(
                [row["label"] for row in data["fuels"]],
                ["92号汽油", "95号汽油", "98号汽油", "0号柴油"],
            )
            self.assertNotIn("89", [row["fuel"] for row in data["fuels"]])
            self.assertEqual(data["fuels"][0]["badge"], "预测 ↓降约 0.24~0.26")
            self.assertEqual(data["fuels"][0]["badge_kind"], "down")
            self.assertEqual(data["fuels"][1]["badge"], "预测 ↓降约 0.25~0.28")
            self.assertEqual(data["fuels"][3]["badge"], "预测 ↓降约 0.26~0.28")
            self.assertIn("预计每吨下调约 300–330 元", data["forecast_text"])
            self.assertNotIn("⚡", data["forecast_text"])
            self.assertEqual(data["countdown"]["days"], 6)
            self.assertIn(
                "江苏：距下次调价窗口（12月24日 24时）还有",
                data["countdown"]["text_main"],
            )
            self.assertEqual(data["countdown"]["text_sub"], "天")

    async def test_oil_query_hides_forecast_and_poster_forecast_when_disabled(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {
                "province": ["江苏"],
                "fuels": ["92"],
                "show_forecast": False,
                "image": True,
            },
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            bg_file = _write_temp_file(tmp, "bg.png")
            cctx = self._cctx(
                actor=actor,
                db=self.db,
                config=self._style_config(),
                prefs=self._prefs(),
                data_dir=tmp,
            )
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.image_available",
                    return_value=True,
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                    new=mock.AsyncMock(return_value=bg_file),
                ) as generate,
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster.render_poster",
                    side_effect=_fake_render_poster,
                ) as render,
            ):
                reply = await handler(self._event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            text = reply.text
            self.assertIn("92 号汽油：7.99 元/升", text)
            self.assertNotIn("（预测", text)
            self.assertNotIn("预计每吨", text)
            self.assertNotIn("预测", text)
            self.assertIn("📅 距下次调价窗口", text)
            data = render.call_args.args[0]
            self.assertFalse(data["show_forecast"])
            self.assertEqual([row["label"] for row in data["fuels"]], ["92号汽油"])
            self.assertEqual(data["fuels"][0]["badge"], "")
            self.assertEqual(data["forecast_text"], "未开启预测展示")
            bg_prompt = generate.call_args.args[1]
            self.assertIn("只画背景和装饰插画", bg_prompt)
            self.assertNotIn("每吨", bg_prompt)
            self.assertNotIn("预测", bg_prompt)
        # 海报 fields 使用订阅项 show_forecast=False，且不输出预测数字
        meta = {
            "kind": "regular",
            "province": "江苏",
            "fuels": ["92"],
            "show_forecast": False,
            "prediction": self._pred().to_dict(),
            "province_prices": self.provider._province_prices_meta(self._prices()),
        }
        content = Content(
            provider_id="oil_price",
            content_key="k",
            date="2026-12-18",
            text=text,
            meta=meta,
        )
        fields = self.provider._poster_fields(content, meta)
        self.assertEqual(fields["forecast"], "未开启预测展示")
        self.assertNotIn("每吨", fields["forecast"])
        fields_on = self.provider._poster_fields(content, dict(meta, show_forecast=True))
        self.assertIn("每吨", fields_on["forecast"])

    async def test_oil_query_returns_text_without_image_when_subscription_disables_image(
        self,
    ):
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {
                "province": ["江苏"],
                "fuels": ["92"],
                "show_forecast": True,
                "image": False,
            },
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        cctx = self._cctx(actor=actor, db=self.db, prefs=self._prefs(enable=True))
        sent = []
        handler = self.provider.commands()[0].handler
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available",
                side_effect=AssertionError("订阅项关闭海报时不应检查服务"),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(side_effect=AssertionError("订阅项关闭海报时不应生图")),
            ),
        ):
            reply = await handler(self._event(sent), "", cctx)
        self.assertIsInstance(reply, str)
        self.assertIn("92 号汽油", reply)
        self.assertEqual(sent, [])

    async def test_query_defaults_to_subscription_province_and_supports_arg_province(
        self,
    ):
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {
                "province": ["浙江"],
                "fuels": ["92"],
                "show_forecast": False,
                "image": True,
            },
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        cctx = self._cctx(actor=actor, db=self.db, prefs=self._prefs(enable=False))
        oil_handler = self.provider.commands()[0].handler
        window_handler = self.provider.commands()[1].handler

        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
        ) as run_mock:
            reply = await oil_handler(self._event(), "", cctx)
            self.assertIn("浙江油价", reply)
            self.assertIn("92 号汽油", reply)
            self.assertNotIn("95 号汽油", reply)
            self.assertEqual(run_mock.await_args.kwargs["province"], "浙江")

        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
        ) as run_mock:
            window_reply = await window_handler(self._event(), "", cctx)
            self.assertIn("调价窗口", window_reply)
            # 主动查窗口明细不受 show_forecast=False 影响
            self.assertIn("预测：每吨下调约 300–330 元", window_reply)
            self.assertEqual(run_mock.await_args.kwargs["province"], "浙江")

        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
        ) as run_mock:
            explicit_reply = await window_handler(self._event(), "广东", cctx)
            self.assertIn("调价窗口", explicit_reply)
            self.assertEqual(run_mock.await_args.kwargs["province"], "广东")

        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
        ) as run_mock:
            explicit_oil = await oil_handler(self._event(), "江苏省", cctx)
            self.assertIn("江苏油价", explicit_oil)
            self.assertEqual(run_mock.await_args.kwargs["province"], "江苏")

        self.assertIn("未找到该省份", await window_handler(self._event(), "火星", cctx))
        self.assertIn("未找到该省份", await oil_handler(self._event(), "火星", cctx))

    async def test_query_falls_back_to_default_fuels_without_subscription(self):
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        actor = Actor(
            umo=umo,
            sender_id="admin",
            scope="group",
            is_platform_group_admin=True,
        )
        cctx = self._cctx(actor=actor, db=self.db, prefs=self._prefs(enable=False))
        self.assertEqual(self.provider._active_query_items(cctx), [])
        query = self.provider._resolve_query_params(cctx, None)
        self.assertEqual(query["province"], "江苏")
        self.assertEqual(query["fuels"], ["92", "95", "98"])
        self.assertTrue(query["show_forecast"])
        self.assertTrue(query["image"])

        handler = self.provider.commands()[0].handler
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
        ):
            reply = await handler(self._event(), "江苏", cctx)
        self.assertIsInstance(reply, str)
        self.assertIn("江苏油价", reply)
        for label in ("92 号汽油", "95 号汽油", "98 号汽油"):
            self.assertIn(label, reply)
        self.assertNotIn("89", reply)
        self.assertNotIn("0 号柴油", reply)

    def test_query_params_match_province_and_prefer_self_only(self):
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {
                "province": ["广东"],
                "fuels": ["92"],
                "show_forecast": True,
                "image": True,
            },
            visibility="group",
        )
        _insert_oil_item(
            self.db,
            umo,
            {
                "province": ["江苏"],
                "fuels": ["92", "95", "98", "0"],
                "show_forecast": False,
                "image": False,
            },
            visibility="self_only",
            owner_sender_id="u1",
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        cctx = self._cctx(actor=actor, db=self.db)
        items = self.provider._active_query_items(cctx)
        self.assertEqual([item["visibility"] for item in items], ["self_only", "group"])

        by_js = self.provider._resolve_query_params(cctx, "江苏")
        self.assertEqual(by_js["province"], "江苏")
        self.assertEqual(by_js["fuels"], ["92", "95", "98", "0"])
        self.assertFalse(by_js["show_forecast"])
        self.assertFalse(by_js["image"])

        by_gd = self.provider._resolve_query_params(cctx, "广东")
        self.assertEqual(by_gd["fuels"], ["92"])
        self.assertTrue(by_gd["show_forecast"])
        self.assertTrue(by_gd["image"])

        # 未传参按主项（self_only 优先）的省份与开关
        default_query = self.provider._resolve_query_params(cctx, None)
        self.assertEqual(default_query["province"], "江苏")
        self.assertFalse(default_query["show_forecast"])
        self.assertFalse(default_query["image"])

        # 无订阅项 / 缺失 actor、db 时安全回退默认值
        self.assertEqual(self.provider._active_query_items(None), [])
        self.assertEqual(
            self.provider._active_query_items(self._cctx(prefs=self._prefs())), []
        )
        fallback = self.provider._resolve_query_params(None, "浙江")
        self.assertEqual(fallback["province"], "江苏")
        self.assertEqual(fallback["fuels"], ["92", "95", "98"])
        self.assertTrue(fallback["show_forecast"])
        self.assertTrue(fallback["image"])

    def test_province_arg_and_resolve_province_compat(self):
        self.assertIsNone(OilPriceProvider._province_arg(""))
        self.assertEqual(OilPriceProvider._province_arg("火星"), "")
        self.assertEqual(OilPriceProvider._province_arg("江苏省"), "江苏")
        self.assertEqual(OilPriceProvider._resolve_province(""), "江苏")
        self.assertEqual(OilPriceProvider._resolve_province("", "浙江"), "浙江")
        self.assertEqual(OilPriceProvider._resolve_province("浙江"), "浙江")
        self.assertIsNone(OilPriceProvider._resolve_province("火星"))
        self.assertIsNone(OilPriceProvider._resolve_province("火星", "浙江"))


class OilPriceRegistryTest(unittest.TestCase):
    def test_registry_contains_oil_price_in_stable_order(self):
        registry = build_default_registry()
        self.assertEqual(registry.ids(), ["demo", "oil_price"])
        provider = registry.get("oil_price")
        self.assertIsInstance(provider, OilPriceProvider)
        self.assertEqual(provider.name, "油价")
        self.assertEqual(len(registry), 2)

    def test_build_builtin_providers_injects_context(self):
        context = object()
        providers = build_builtin_providers(context)
        self.assertEqual(
            [type(p).__name__ for p in providers],
            ["TestSourceProvider", "OilPriceProvider"],
        )
        for provider in providers:
            self.assertIs(provider.context, context)
        no_ctx = build_builtin_providers()
        self.assertEqual(len(no_ctx), 2)
        self.assertTrue(all(p.context is None for p in no_ctx))


class OilSubscribeExpandTest(unittest.TestCase):
    def setUp(self):
        self.provider = OilPriceProvider()

    def test_expand_orders_by_kind_and_selected_provinces(self):
        variants = self.provider.expand_subscribe_params(
            {
                "kind": ["monthly", "regular"],
                "province": ["浙江", "江苏"],
                "fuels": ["92"],
                "show_forecast": True,
                "image": True,
            }
        )
        self.assertEqual(
            [(item["kind"], item["province"]) for item in variants],
            [
                ("regular", "浙江"),
                ("regular", "江苏"),
                ("monthly", "浙江"),
                ("monthly", "江苏"),
            ],
        )
        for item in variants:
            self.assertIsInstance(item["kind"], str)
            self.assertIsInstance(item["province"], str)
            self.assertEqual(item["fuels"], ["92"])
            self.assertIs(item["show_forecast"], True)

    def test_expand_official_is_single_variant_independent_of_province(self):
        variants = self.provider.expand_subscribe_params(
            {"kind": ["official", "regular"], "province": ["浙江", "江苏", "山西"]}
        )
        self.assertEqual(
            [(item["kind"], item["province"]) for item in variants],
            [
                ("regular", "浙江"),
                ("regular", "江苏"),
                ("regular", "山西"),
                ("official", "浙江"),
            ],
        )
        official = [item for item in variants if item["kind"] == "official"]
        self.assertEqual(len(official), 1)
        self.assertEqual(official[0]["province"], "浙江")

    def test_expand_single_values_keep_single_variant(self):
        params = {
            "kind": "regular",
            "province": "江苏",
            "fuels": ["92"],
            "show_forecast": True,
            "image": True,
        }
        variants = self.provider.expand_subscribe_params(params)
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0], params)

    def test_expand_defaults_when_empty(self):
        variants = self.provider.expand_subscribe_params({"kind": [], "province": []})
        self.assertEqual(
            [(item["kind"], item["province"]) for item in variants],
            [("regular", "江苏")],
        )

    def test_variant_schedule(self):
        self.assertEqual(
            self.provider.variant_schedule({"kind": "official"}, "weekly", [1, 3], "08:30"),
            ("event", [], "08:30"),
        )
        self.assertEqual(
            self.provider.variant_schedule({"kind": "monthly"}, "weekly", [1, 3], "08:30"),
            ("daily", [], "08:30"),
        )
        self.assertEqual(
            self.provider.variant_schedule({"kind": "regular"}, "weekly", [1, 3], "08:30"),
            ("weekly", [1, 3], "08:30"),
        )
        self.assertEqual(
            self.provider.variant_schedule({"kind": "regular"}, "daily", [], "09:00"),
            ("daily", [], "09:00"),
        )

    def test_variant_summary_matches_legacy_copy(self):
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "regular", "province": "江苏"}, "daily", [], "08:30"
            ),
            "· 油价播报｜江苏｜每天 08:30",
        )
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "regular", "province": "江苏"}, "weekly", [1, 3], "08:30"
            ),
            "· 油价播报｜江苏｜每周一、三 08:30",
        )
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "official", "province": "江苏"}, "event", [], "09:00"
            ),
            "· 调价公告｜事件触发（公告发布时推送）",
        )
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "monthly", "province": "江苏"}, "daily", [], "09:00"
            ),
            "· 月度走势｜江苏｜每月 1 日 09:00",
        )
        # 兼容列表/标量入参与缺失 kind（返回 None 交由内核通用摘要兜底）
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": ["regular"], "province": ["浙江"]}, "daily", [], "08:30"
            ),
            "· 油价播报｜浙江｜每天 08:30",
        )
        self.assertIsNone(self.provider.variant_summary({}, "daily", [], "09:00"))

    def test_option_input_forms_strips_admin_suffixes(self):
        self.assertEqual(OilPriceProvider.option_input_forms(""), [])
        self.assertEqual(OilPriceProvider.option_input_forms("浙江"), ["浙江"])
        self.assertEqual(OilPriceProvider.option_input_forms("浙江省"), ["浙江省", "浙江"])
        self.assertEqual(OilPriceProvider.option_input_forms("北京市"), ["北京市", "北京"])
        self.assertEqual(
            OilPriceProvider.option_input_forms("内蒙古自治区"),
            ["内蒙古自治区", "内蒙古"],
        )
        self.assertEqual(
            OilPriceProvider.option_input_forms("广西壮族自治区"),
            ["广西壮族自治区", "广西"],
        )
        self.assertEqual(
            OilPriceProvider.option_input_forms("新疆维吾尔自治区"),
            ["新疆维吾尔自治区", "新疆"],
        )
        self.assertEqual(
            OilPriceProvider.option_input_forms("宁夏回族自治区"),
            ["宁夏回族自治区", "宁夏"],
        )
        self.assertEqual(
            OilPriceProvider.option_input_forms("香港特别行政区"),
            ["香港特别行政区", "香港"],
        )
        self.assertEqual(
            OilPriceProvider.option_input_forms("浙江省市"),
            ["浙江省市", "浙江省"],
        )

    def test_format_params_select_list_uses_labels(self):
        text = format_params(
            self.provider,
            {"kind": ["regular", "official"], "province": ["江苏", "浙江"]},
        )
        self.assertIn("播报类型：油价播报、调价公告", text)
        self.assertIn("省份：江苏、浙江", text)
        self.assertNotIn("['regular'", text)

    def test_format_params_multiselect_compat_scalar_and_list(self):
        text = format_params(
            self.provider,
            {"kind": "official", "province": ["江苏", "浙江"], "fuels": ["92"]},
        )
        self.assertIn("播报类型：调价公告", text)
        self.assertIn("省份：江苏、浙江", text)
        self.assertNotIn("['official']", text)
        self.assertIn("油号：92", text)


class OilWindowDateAndQuotaTest(unittest.IsolatedAsyncioTestCase):
    class _State:
        def __init__(self):
            self.data = {}

        def get(self, provider_id, key, default=None):
            return self.data.get((provider_id, key), default)

        def set(self, provider_id, key, value):
            self.data[(provider_id, key)] = value

    async def test_window_date_uses_force_config_app_key_and_per_province_cache(self):
        from astrbot_plugin_push_hub.providers.oil_price import sources as oil_sources
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        state = self._State()
        provider = OilPriceProvider()
        provider.force_state = state
        # app_key 只注入在 force_config 中（provider.context 无 app_key）
        provider.force_config = {"app_key": "forced-key"}
        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        with mock.patch.object(
            oil_sources, "fetch_showapi_province", return_value=prices
        ) as fetch:
            jiangsu = await provider._window_date_for(date(2026, 12, 21), "江苏")
            zhejiang = await provider._window_date_for(date(2026, 12, 21), "浙江")
        self.assertEqual(jiangsu, date(2026, 12, 24))
        self.assertEqual(zhejiang, date(2026, 12, 24))
        self.assertEqual(fetch.call_count, 2)
        fetch.assert_any_call("forced-key", "江苏")
        fetch.assert_any_call("forced-key", "浙江")
        # 按省缓存：江苏已缓存，再查不重复取数
        with mock.patch.object(
            oil_sources, "fetch_showapi_province", return_value=prices
        ) as fetch2:
            again = await provider._window_date_for(date(2026, 12, 21), "江苏")
        self.assertEqual(again, date(2026, 12, 24))
        fetch2.assert_not_called()
        self.assertIn(("oil_price", "window_cache:2026-12-21:江苏"), state.data)
        self.assertIn(("oil_price", "window_cache:2026-12-21:浙江"), state.data)

    async def test_window_date_failure_can_retry_same_day(self):
        from astrbot_plugin_push_hub.providers.oil_price import sources as oil_sources
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        state = self._State()
        provider = OilPriceProvider(context={"app_key": "k"})
        provider.force_state = state
        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        with (
            mock.patch.object(
                oil_sources,
                "fetch_showapi_province",
                side_effect=[RuntimeError("boom"), prices],
            ) as fetch,
            mock.patch.object(
                oil_sources,
                "fetch_official_adjustments",
                side_effect=RuntimeError("official down"),
            ),
        ):
            first = await provider._window_date_for(date(2026, 12, 21), "江苏")
            second = await provider._window_date_for(date(2026, 12, 21), "江苏")
        self.assertIsNone(first)
        self.assertEqual(second, date(2026, 12, 24))
        self.assertEqual(fetch.call_count, 2)

    def test_query_limit_zero_means_unlimited(self):
        self.assertEqual(OilPriceProvider._query_limit({"query_daily_limit": 0}), 0)
        self.assertEqual(OilPriceProvider._query_limit({}), 10)
        self.assertEqual(OilPriceProvider._query_limit({"query_daily_limit": "bad"}), 10)

    def test_quota_check_is_read_only_and_consume_increments(self):
        state = self._State()
        provider = OilPriceProvider()
        event = SimpleNamespace(unified_msg_origin="umo", get_sender_id=lambda: "u1")
        config = {"query_daily_limit": 1}
        today = date(2026, 12, 18)
        # 只读检查不扣减：重复检查仍为 False
        self.assertFalse(provider._quota_exhausted(config, state, event, today))
        self.assertFalse(provider._quota_exhausted(config, state, event, today))
        self.assertNotIn(("oil_price", "quota:2026-12-18"), state.data)
        provider._consume_quota(config, state, event, today)
        self.assertTrue(provider._quota_exhausted(config, state, event, today))
        # limit=0 表示不限制：检查恒 False、consume 不计数
        zero_state = self._State()
        zero_config = {"query_daily_limit": 0}
        self.assertFalse(provider._quota_exhausted(zero_config, zero_state, event, today))
        provider._consume_quota(zero_config, zero_state, event, today)
        self.assertEqual(zero_state.data, {})

    async def test_command_failure_does_not_consume_quota(self):
        from astrbot_plugin_push_hub.hub.commands import CommandContext

        state = self._State()
        cctx = CommandContext(
            provider_id="oil_price",
            config={"providers": {"oil_price": {"query_daily_limit": 1}}},
            state=state,
            data_dir="",
            today="2026-12-18",
            prefs=None,
        )
        provider = OilPriceProvider()
        handler = provider.commands()[0].handler
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(side_effect=RuntimeError("forecast boom")),
        ):
            reply = await handler(None, "", cctx)
        self.assertIn("油价查询失败", reply)
        self.assertNotIn(("oil_price", "quota:2026-12-18"), state.data)

    async def test_command_success_consumes_quota_once(self):
        from astrbot_plugin_push_hub.hub.commands import CommandContext
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction
        from astrbot_plugin_push_hub.providers.oil_price.sources import (
            FuelQuote,
            ProvincePrices,
        )

        state = self._State()
        cctx = CommandContext(
            provider_id="oil_price",
            config={"providers": {"oil_price": {"query_daily_limit": 1}}},
            state=state,
            data_dir="",
            today="2026-12-18",
            prefs=None,
        )
        provider = OilPriceProvider()
        handler = provider.commands()[0].handler
        pred = Prediction(
            tier="countdown",
            source="self",
            window_date=date(2026, 12, 24),
            in_window=False,
            days_to_window=6,
        )
        prices = ProvincePrices(fuels={"92": FuelQuote(7.99)}, next_change_time="20261225")
        event = SimpleNamespace(unified_msg_origin="umo", get_sender_id=lambda: "u1")
        with (
            mock.patch.object(
                provider, "_render_oil_poster", new=mock.AsyncMock(return_value=None)
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ),
        ):
            first = await handler(event, "", cctx)
            second = await handler(event, "", cctx)
        self.assertIn("江苏油价", first)
        self.assertEqual(second, "今日查询次数已用完")
        bucket = state.get("oil_price", "quota:2026-12-18")
        self.assertEqual(bucket["umo|u1"], 1)
