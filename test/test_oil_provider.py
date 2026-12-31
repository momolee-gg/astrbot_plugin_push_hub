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
    EVENT_OFFICIAL,
    FUEL_LABELS,
    FUELS,
    LITER_COEFFICIENTS,
    PROVINCE_GROUPS,
    PROVINCES,
    STRANDED_LINE,
)


def _reply_text(reply):
    """兼容命令返回纯文本 str 与 CommandReply 两种形态，取出文本。"""
    text = getattr(reply, "text", None)
    return text if isinstance(text, str) else str(reply)


_HTML_POSTER_PATCHER = None
_ENGINE_READY_PATCHER = None


def setUpModule():
    # 默认让 HTML 海报渲染失败（返回 None）：命令路径回退纯文字；
    # 需要出图的用例自己 patch poster_html.render_poster_html。
    global _HTML_POSTER_PATCHER, _ENGINE_READY_PATCHER
    _HTML_POSTER_PATCHER = mock.patch(
        "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
        new=mock.AsyncMock(return_value=None),
    )
    _HTML_POSTER_PATCHER.start()
    # 默认认为渲染引擎就绪（引擎未就绪回退见 test_oil_poster）
    _ENGINE_READY_PATCHER = mock.patch(
        "astrbot_plugin_push_hub.hub.htmlshot.engine_ready", return_value=True
    )
    _ENGINE_READY_PATCHER.start()


def tearDownModule():
    for patcher in (
        _HTML_POSTER_PATCHER,
        _ENGINE_READY_PATCHER,
    ):
        if patcher is not None:
            patcher.stop()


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
            ["kind", "province", "fuels", "send_mode"],
        )
        kind, province, fuels, send_mode = params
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

        # 消息形态：select（both / text / image），缺省 both，非必填
        self.assertEqual(send_mode.type, "select")
        self.assertEqual(
            [opt["value"] for opt in send_mode.options], ["both", "text", "image"]
        )
        self.assertEqual(
            [opt["label"] for opt in send_mode.options],
            ["文字 + 海报", "仅文字", "仅海报"],
        )
        self.assertEqual(send_mode.default, "both")
        self.assertFalse(send_mode.required)
        self.assertEqual(send_mode.label, "消息形态")
        # 旧的 show_forecast / image 订阅参数已下线
        self.assertNotIn("show_forecast", [spec.name for spec in params])
        self.assertNotIn("image", [spec.name for spec in params])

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
            ],
        )
        # ai_background_enable 配置项已下线
        self.assertNotIn("ai_background_enable", names)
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
        self.assertEqual(styles_field.default, [dict(item) for item in DEFAULT_GEN_STYLES])
        self.assertIn("内置唯一风格「油价牌价」", styles_field.hint)
        self.assertIn("750px 宽", styles_field.hint)
        self.assertIn("上传自定义 HTML 模板", styles_field.hint)
        self.assertIn("旧版 10 套风格已下线", styles_field.hint)
        self.assertIn("恢复默认风格", styles_field.hint)
        for banned in ("旧 5 套", "新 5 套", "AI 背景", "缓存", "prompt", "留空"):
            self.assertNotIn(banned, styles_field.hint)
        self.assertEqual(styles_field.label, "海报风格")
        mode = by_name["gen_style_mode"]
        self.assertEqual(mode.type, "select")
        self.assertEqual(mode.options, list(GEN_STYLE_MODES))
        self.assertEqual(mode.default, "rotate")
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
        self.assertEqual(STRANDED_LINE, 50)
        self.assertEqual(
            LITER_COEFFICIENTS,
            {"92": 0.00079, "95": 0.00084, "98": 0.00084, "0": 0.00085},
        )
        self.assertEqual(EVENT_OFFICIAL, "oil_adjust_official")
        # 唯一内置风格「油价牌价」
        self.assertEqual(len(DEFAULT_GEN_STYLES), 1)
        names = [item["name"] for item in DEFAULT_GEN_STYLES]
        self.assertEqual(names, ["油价牌价"])
        for item in DEFAULT_GEN_STYLES:
            self.assertTrue(item["enabled"])
            self.assertTrue(item["prompt"])
            self.assertNotIn("{content}", item["prompt"])
            self.assertNotIn("逐行照抄", item["prompt"])
            self.assertNotIn("{", item["prompt"])
            self.assertNotIn("}", item["prompt"])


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
        # 风格表留空时回退内置唯一风格，避免空数组导致无风格可用
        self.assertEqual(clean["gen_styles"], [dict(item) for item in DEFAULT_GEN_STYLES])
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
        fallback = [dict(item) for item in DEFAULT_GEN_STYLES]
        clean, errors = self.provider.validate_config({"gen_style_mode": "random"})
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("风格选择方式" in item for item in errors))
        self.assertEqual(clean["gen_style_mode"], "rotate")
        clean, errors = self.provider.validate_config({"gen_styles": "清爽蓝"})
        self.assertEqual(len(errors), 1)
        self.assertIn("海报风格", errors[0])
        # 全部非法 / 留空时回退内置唯一风格
        self.assertEqual(clean["gen_styles"], fallback)
        clean, errors = self.provider.validate_config({"gen_styles": ["ok", 1]})
        self.assertEqual(errors, [])
        self.assertEqual(clean["gen_styles"], fallback)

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
        self.assertEqual(clean["gen_styles"], [dict(item) for item in DEFAULT_GEN_STYLES])

    def test_normalize_config_values_drops_legacy_styles(self):
        legacy = [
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
        ]
        values = {
            "app_key": "k",
            "gen_styles": [
                {"name": name, "prompt": "旧", "enabled": True} for name in legacy
            ]
            + [
                {"name": "我的模板", "prompt": "自定义", "enabled": True},
                {"name": "油价牌价", "prompt": "内置", "enabled": True},
                {"name": "  ", "prompt": "空名应丢弃"},
                "不是对象",
            ],
        }
        out = self.provider.normalize_config_values(values)
        # 旧 10 套内置风格（显示名 + key）被剔除，其余条目原样保留
        self.assertEqual(
            [item["name"] for item in out["gen_styles"]], ["我的模板", "油价牌价"]
        )
        self.assertEqual(out["gen_styles"][0]["prompt"], "自定义")
        # 不改写入参，也不影响其它配置键
        self.assertEqual(len(values["gen_styles"]), len(legacy) + 4)
        self.assertEqual(out["app_key"], "k")

        # 清空后回退内置唯一风格
        for raw in ([], None, "不是列表", [{"name": "红色促销", "prompt": "旧"}]):
            out = self.provider.normalize_config_values({"gen_styles": raw})
            self.assertEqual(
                out["gen_styles"], [dict(item) for item in DEFAULT_GEN_STYLES], raw
            )
        # 非 dict 入参安全回退
        self.assertEqual(
            self.provider.normalize_config_values(None)["gen_styles"],
            [dict(item) for item in DEFAULT_GEN_STYLES],
        )
        # 无 gen_styles 键时补内置风格
        self.assertEqual(
            self.provider.normalize_config_values({})["gen_styles"],
            [dict(item) for item in DEFAULT_GEN_STYLES],
        )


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
        self.assertEqual(len(commands), 3)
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
        forecast = commands[2]
        self.assertEqual(forecast.command, "调价预测")
        self.assertEqual(forecast.aliases, [])
        self.assertTrue(forecast.requires_subscription)
        self.assertTrue(callable(forecast.handler))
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
        self.assertEqual(data["fuels"][0]["badge"], "0.25")
        self.assertEqual(data["fuels"][0]["badge_kind"], "down")
        self.assertEqual(data["fuels"][0]["badge_text"], "公告 ↓降约 0.25")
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

    async def test_oil_command_returns_text_image_reply_via_html_template(self):
        """命令路径出图：HTML 模板 + Chromium（不再有 Pillow 兜底 / 生图背景）。"""
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        with tempfile.TemporaryDirectory() as tmp:
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(
                posters_dir, "poster_html_2026-12-18_江苏_1234abcd.png"
            )
            with open(html_path, "wb") as handle:
                handle.write(b"html-png")
            cctx = self._oil_cctx(
                config={
                    "gen_styles": [
                        {
                            "name": "极简红",
                            "prompt": "极简红：{province}",
                            "enabled": True,
                        }
                    ],
                    "gen_style_mode": "fixed",
                },
                data_dir=tmp,
            )
            handler = self.provider.commands()[0].handler
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(return_value=html_path),
                ) as html_render,
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("江苏油价", reply.text)
            self.assertEqual(reply.image_path, html_path)
            self.assertTrue(os.path.isfile(reply.image_path))
            html_render.assert_awaited_once()
            kwargs = html_render.call_args.kwargs
            self.assertEqual(kwargs["style_name"], "极简红")
            self.assertEqual(kwargs["date_str"], "2026-12-18")
            self.assertEqual(kwargs["out_dir"], posters_dir)
            self.assertIn(os.path.join("provider_data", "oil_price"), kwargs["data_dir"])
            # 海报数据走新模板字段
            data = html_render.call_args.args[0]
            self.assertEqual(data["kind"], "daily")
            self.assertEqual(data["province"], "江苏")

    async def test_oil_command_never_sends_wait_message(self):
        """重构后命令路径同步出图：不再有「收到喵…请稍等」等待提示。"""
        pred, prices = self._oil_fixtures()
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
            cctx = self._oil_cctx(data_dir=tmp)
            with mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ):
                reply = await handler(event, "", cctx)
        self.assertEqual(sent, [])
        self.assertIn("江苏油价", _reply_text(reply))

    async def test_oil_command_returns_text_only_when_poster_render_fails(self):
        pred, prices = self._oil_fixtures()
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            cctx = self._oil_cctx(data_dir=tmp)
            with mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, str)
            self.assertIn("江苏油价", reply)

    async def test_oil_command_forecast_enable_false_hides_forecast(self):
        """预测展示改由内容源配置 forecast_enable 决定（不再是订阅参数）。"""
        pred, prices = self._oil_fixtures()
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            cctx = self._oil_cctx(
                config={"forecast_enable": False}, data_dir=tmp, today="2026-12-18"
            )
            with mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ):
                reply = await handler(self._oil_event(), "", cctx)
        text = _reply_text(reply)
        self.assertIn("92 号汽油：7.99 元/升", text)
        self.assertNotIn("预测", text)

    async def test_adjust_window_command_renders_window_poster(self):
        """/调价窗口 也出海报（kind=window → 模板 data-kind=window）。"""
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        pred, prices = self._oil_fixtures()
        handler = self.provider.commands()[1].handler
        with tempfile.TemporaryDirectory() as tmp:
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(posters_dir, "poster_html_window.png")
            with open(html_path, "wb") as handle:
                handle.write(b"png")
            cctx = self._oil_cctx(data_dir=tmp, today="2026-12-18")
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, prices)),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(return_value=html_path),
                ) as html_render,
            ):
                reply = await handler(self._oil_event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("调价窗口", reply.text)
            self.assertEqual(reply.image_path, html_path)
            data = html_render.call_args.args[0]
            self.assertEqual(data["kind"], "window")
            self.assertEqual(data["fuels"], [])
            self.assertEqual(data["tail"], "以发改委公告为准")

    async def test_adjust_window_command_text_only_when_render_fails(self):
        pred, prices = self._oil_fixtures()
        handler = self.provider.commands()[1].handler
        with tempfile.TemporaryDirectory() as tmp:
            cctx = self._oil_cctx(data_dir=tmp, today="2026-12-18")
            with mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, prices)),
            ):
                reply = await handler(self._oil_event(), "", cctx)
        self.assertIsInstance(reply, str)
        self.assertIn("调价窗口", reply)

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

    def _cctx(
        self, actor=None, db=None, *, config=None, prefs=None, data_dir="", state=None
    ):
        from astrbot_plugin_push_hub.hub.commands import CommandContext

        return CommandContext(
            provider_id="oil_price",
            config=dict(config or {}),
            state=state,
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
    def _prefs():
        return SimpleNamespace()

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
                "send_mode": "both",
            },
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(posters_dir, "poster_html_query.png")
            with open(html_path, "wb") as handle:
                handle.write(b"png")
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
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(return_value=html_path),
                ) as html_render,
            ):
                reply = await handler(self._event(), "江苏", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertIn("江苏油价", reply.text)
            for label in ("92 号汽油", "95 号汽油", "98 号汽油", "0 号柴油"):
                self.assertIn(label, reply.text)
            self.assertNotIn("89", reply.text)
            self.assertIn("（预测 ↓降约 0.24~0.26）", reply.text)
            html_render.assert_awaited_once()
            data = html_render.call_args.args[0]
            self.assertEqual(
                [row["full_label"] for row in data["fuels"]],
                ["92 号汽油", "95 号汽油", "98 号汽油", "0 号柴油"],
            )
            self.assertEqual(
                [row["label"] for row in data["fuels"]],
                ["汽油", "汽油", "汽油", "柴油"],
            )
            self.assertNotIn("89", [row["fuel"] for row in data["fuels"]])
            # 涨跌列文案只放数字，箭头 / 前缀由渲染层按 badge_kind 推导
            self.assertEqual(data["fuels"][0]["badge"], "0.24~0.26")
            self.assertEqual(data["fuels"][0]["badge_kind"], "down")
            self.assertEqual(data["fuels"][0]["badge_text"], "预测 ↓降约 0.24~0.26")
            self.assertEqual(data["fuels"][1]["badge"], "0.25~0.28")
            self.assertEqual(data["fuels"][3]["badge"], "0.26~0.28")
            self.assertIn("预计每吨下调约 300–330 元", data["forecast_text"])
            self.assertNotIn("⚡", data["forecast_text"])
            self.assertEqual(data["countdown"]["days"], 6)
            self.assertIn(
                "江苏：距下次调价窗口（12月24日 24时）还有",
                data["countdown"]["text_main"],
            )
            self.assertEqual(data["countdown"]["text_sub"], "天")

    async def test_oil_query_hides_forecast_when_config_disables_it(self):
        """预测展示改读内容源配置 forecast_enable（订阅参数 show_forecast 已下线）。"""
        from astrbot_plugin_push_hub.hub.commands import CommandReply
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {"province": ["江苏"], "fuels": ["92"], "send_mode": "both"},
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        with tempfile.TemporaryDirectory() as tmp:
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(posters_dir, "poster_html_query.png")
            with open(html_path, "wb") as handle:
                handle.write(b"png")
            cctx = self._cctx(
                actor=actor,
                db=self.db,
                config=dict(self._style_config(), forecast_enable=False),
                prefs=self._prefs(),
                data_dir=tmp,
            )
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(return_value=html_path),
                ) as html_render,
            ):
                reply = await handler(self._event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            text = reply.text
            self.assertIn("92 号汽油：7.99 元/升", text)
            self.assertNotIn("（预测", text)
            self.assertNotIn("预计每吨", text)
            self.assertNotIn("预测", text)
            self.assertIn("📅 距下次调价窗口", text)
            data = html_render.call_args.args[0]
            self.assertFalse(data["forecast_enable"])
            self.assertFalse(data["show_forecast"])
            self.assertEqual([row["full_label"] for row in data["fuels"]], ["92 号汽油"])
            self.assertEqual(data["fuels"][0]["badge"], "")
            self.assertEqual(data["fuels"][0]["badge_kind"], "neutral")
            self.assertEqual(data["forecast_text"], "未开启预测展示")

    async def test_oil_query_send_mode_text_skips_poster(self):
        """send_mode=text：命令路径不出图，直接返回纯文字。"""
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {"province": ["江苏"], "fuels": ["92"], "send_mode": "text"},
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        window_handler = self.provider.commands()[1].handler
        cctx = self._cctx(actor=actor, db=self.db, prefs=self._prefs())
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                new=mock.AsyncMock(
                    side_effect=AssertionError("send_mode=text 不应出图")
                ),
            ) as html_render,
        ):
            reply = await handler(self._event(), "", cctx)
            window_reply = await window_handler(self._event(), "", cctx)
        self.assertIsInstance(reply, str)
        self.assertIn("92 号汽油", reply)
        self.assertIsInstance(window_reply, str)
        self.assertIn("调价窗口", window_reply)
        html_render.assert_not_awaited()

    async def test_oil_query_send_mode_image_returns_poster_only(self):
        """send_mode=image：命令路径只发海报（text 为空，image_path 非空）。"""
        from astrbot_plugin_push_hub.hub.commands import CommandReply
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {"province": ["江苏"], "fuels": ["92"], "send_mode": "image"},
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        window_handler = self.provider.commands()[1].handler
        with tempfile.TemporaryDirectory() as tmp:
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(posters_dir, "poster_html_query.png")
            window_path = os.path.join(posters_dir, "poster_html_window.png")
            for path in (html_path, window_path):
                with open(path, "wb") as handle:
                    handle.write(b"png")
            cctx = self._cctx(
                actor=actor,
                db=self.db,
                prefs=self._prefs(),
                data_dir=tmp,
            )
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(side_effect=[html_path, window_path]),
                ) as html_render,
            ):
                reply = await handler(self._event(), "", cctx)
                window_reply = await window_handler(self._event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(reply.text, "")
            self.assertEqual(reply.image_path, html_path)
            self.assertEqual(html_render.call_args_list[0].args[0]["kind"], "daily")
            self.assertIsInstance(window_reply, CommandReply)
            self.assertEqual(window_reply.text, "")
            self.assertEqual(window_reply.image_path, window_path)
            self.assertEqual(html_render.call_args_list[1].args[0]["kind"], "window")

    async def test_oil_query_send_mode_image_falls_back_to_text_when_render_fails(self):
        """send_mode=image 且出图失败（返回 None / 抛异常）：降级只回文字。"""
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {"province": ["江苏"], "fuels": ["92"], "send_mode": "image"},
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        window_handler = self.provider.commands()[1].handler
        cctx = self._cctx(actor=actor, db=self.db, prefs=self._prefs())
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                new=mock.AsyncMock(return_value=None),
            ),
        ):
            reply = await handler(self._event(), "", cctx)
            window_reply = await window_handler(self._event(), "", cctx)
        self.assertIsInstance(reply, str)
        self.assertIn("92 号汽油", reply)
        self.assertIsInstance(window_reply, str)
        self.assertIn("调价窗口", window_reply)

        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ),
            mock.patch.object(
                self.provider,
                "_render_command_poster",
                new=mock.AsyncMock(side_effect=RuntimeError("render boom")),
            ),
        ):
            reply2 = await handler(self._event(), "", cctx)
            window_reply2 = await window_handler(self._event(), "", cctx)
        self.assertIsInstance(reply2, str)
        self.assertIn("92 号汽油", reply2)
        self.assertIsInstance(window_reply2, str)
        self.assertIn("调价窗口", window_reply2)

    async def test_oil_query_send_mode_both_keeps_text_and_poster(self):
        """send_mode=both：命令回执同时带文字全文与海报。"""
        from astrbot_plugin_push_hub.hub.commands import CommandReply
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {"province": ["江苏"], "fuels": ["92"], "send_mode": "both"},
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        handler = self.provider.commands()[0].handler
        window_handler = self.provider.commands()[1].handler
        with tempfile.TemporaryDirectory() as tmp:
            posters_dir = os.path.join(tmp, "provider_data", "oil_price", "posters")
            os.makedirs(posters_dir, exist_ok=True)
            html_path = os.path.join(posters_dir, "poster_html_both.png")
            window_path = os.path.join(posters_dir, "poster_html_both_window.png")
            for path in (html_path, window_path):
                with open(path, "wb") as handle:
                    handle.write(b"png")
            cctx = self._cctx(
                actor=actor, db=self.db, prefs=self._prefs(), data_dir=tmp
            )
            with (
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
                ),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.poster_html.render_poster_html",
                    new=mock.AsyncMock(side_effect=[html_path, window_path]),
                ),
            ):
                reply = await handler(self._event(), "", cctx)
                window_reply = await window_handler(self._event(), "", cctx)
            self.assertIsInstance(reply, CommandReply)
            self.assertTrue(reply.text)
            self.assertIn("江苏油价", reply.text)
            self.assertEqual(reply.image_path, html_path)
            self.assertIsInstance(window_reply, CommandReply)
            self.assertTrue(window_reply.text)
            self.assertIn("调价窗口", window_reply.text)
            self.assertEqual(window_reply.image_path, window_path)

    async def test_query_defaults_to_subscription_province_and_supports_arg_province(
        self,
    ):
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {"province": ["浙江"], "fuels": ["92"], "send_mode": "text"},
        )
        actor = Actor(umo=umo, sender_id="u1", scope="group")
        cctx = self._cctx(actor=actor, db=self.db, prefs=self._prefs())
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
            # 主动查窗口明细不受 forecast_enable 影响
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
        cctx = self._cctx(actor=actor, db=self.db, prefs=self._prefs())
        self.assertEqual(self.provider._active_query_items(cctx), [])
        query = self.provider._resolve_query_params(cctx, None)
        self.assertEqual(query["province"], "江苏")
        self.assertEqual(query["fuels"], ["92", "95", "98"])
        self.assertEqual(query["send_mode"], "both")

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
            {"province": ["广东"], "fuels": ["92"], "send_mode": "image"},
            visibility="group",
        )
        _insert_oil_item(
            self.db,
            umo,
            {"province": ["江苏"], "fuels": ["92", "95", "98", "0"], "send_mode": "text"},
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
        self.assertEqual(by_js["send_mode"], "text")

        by_gd = self.provider._resolve_query_params(cctx, "广东")
        self.assertEqual(by_gd["fuels"], ["92"])
        self.assertEqual(by_gd["send_mode"], "image")

        # 未传参按主项（self_only 优先）的省份与消息形态
        default_query = self.provider._resolve_query_params(cctx, None)
        self.assertEqual(default_query["province"], "江苏")
        self.assertEqual(default_query["send_mode"], "text")

        # 无订阅项 / 缺失 actor、db 时安全回退默认值
        self.assertEqual(self.provider._active_query_items(None), [])
        self.assertEqual(
            self.provider._active_query_items(self._cctx(prefs=self._prefs())), []
        )
        fallback = self.provider._resolve_query_params(None, "浙江")
        self.assertEqual(fallback["province"], "江苏")
        self.assertEqual(fallback["fuels"], ["92", "95", "98"])
        self.assertEqual(fallback["send_mode"], "both")

    def test_send_mode_falls_back_to_both_for_missing_or_invalid(self):
        self.assertEqual(OilPriceProvider._send_mode({}), "both")
        self.assertEqual(OilPriceProvider._send_mode(None), "both")
        self.assertEqual(OilPriceProvider._send_mode({"send_mode": ""}), "both")
        self.assertEqual(OilPriceProvider._send_mode({"send_mode": "  "}), "both")
        self.assertEqual(OilPriceProvider._send_mode({"send_mode": "bogus"}), "both")
        for mode in ("both", "text", "image"):
            self.assertEqual(OilPriceProvider._send_mode({"send_mode": mode}), mode)
        self.assertEqual(OilPriceProvider._form_for("both"), "text_then_image")
        self.assertEqual(OilPriceProvider._form_for("text"), "text_only")
        self.assertEqual(OilPriceProvider._form_for("image"), "image_only")
        self.assertEqual(OilPriceProvider._form_for("bogus"), "text_then_image")

    def test_province_arg_and_resolve_province_compat(self):
        self.assertIsNone(OilPriceProvider._province_arg(""))
        self.assertEqual(OilPriceProvider._province_arg("火星"), "")
        self.assertEqual(OilPriceProvider._province_arg("江苏省"), "江苏")
        self.assertEqual(OilPriceProvider._resolve_province(""), "江苏")
        self.assertEqual(OilPriceProvider._resolve_province("", "浙江"), "浙江")
        self.assertEqual(OilPriceProvider._resolve_province("浙江"), "浙江")
        self.assertIsNone(OilPriceProvider._resolve_province("火星"))
        self.assertIsNone(OilPriceProvider._resolve_province("火星", "浙江"))


class OilPriceForecastCommandTest(unittest.IsolatedAsyncioTestCase):
    class _State:
        def __init__(self):
            self.data = {}

        def get(self, provider_id, key, default=None):
            return self.data.get((provider_id, key), default)

        def set(self, provider_id, key, value):
            self.data[(provider_id, key)] = value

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
            },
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

    def _handler(self):
        spec = next(item for item in self.provider.commands() if item.command == "调价预测")
        return spec.handler

    def _cctx(self, *, actor=None, config=None, state=None, data_dir=""):
        from astrbot_plugin_push_hub.hub.commands import CommandContext

        return CommandContext(
            provider_id="oil_price",
            config=dict(config or {}),
            state=state,
            data_dir=data_dir,
            today="2026-12-18",
            prefs=SimpleNamespace(),
            actor=actor,
            db=self.db,
        )

    @staticmethod
    def _event():
        async def fake_send(chain):
            return None

        return SimpleNamespace(
            unified_msg_origin="telegram:GroupMessage:1",
            get_sender_id=lambda: "u1",
            send=fake_send,
        )

    def _subscribe(self, send_mode, *, fuels=None):
        from astrbot_plugin_push_hub.hub.permissions import Actor

        umo = "telegram:GroupMessage:1"
        _insert_oil_item(
            self.db,
            umo,
            {
                "province": ["江苏"],
                "fuels": fuels or ["92"],
                "send_mode": send_mode,
            },
        )
        return Actor(umo=umo, sender_id="u1", scope="group")

    async def test_forecast_command_send_mode_text_uses_push_text_logic(self):
        actor = self._subscribe("text")
        state = self._State()
        handler = self._handler()
        cctx = self._cctx(actor=actor, state=state)
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ),
            mock.patch.object(
                self.provider,
                "_render_oil_poster",
                new=mock.AsyncMock(side_effect=AssertionError("send_mode=text 不应出图")),
            ) as render,
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertIsInstance(reply, str)
        # 与推送同口径：油号行带预测后缀 + 摘要行 + 加油建议 + 调价窗口
        self.assertIn("江苏油价（12-18）", reply)
        self.assertIn("92 号汽油：7.99 元/升（预测 ↓降约 0.24~0.26）", reply)
        self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", reply)
        self.assertIn("⛽ 加油建议", reply)
        render.assert_not_awaited()
        # 成功后写预测快照并扣一次配额
        saved = state.get("oil_price", "predict:2026-12-24")
        self.assertIsInstance(saved, dict)
        self.assertEqual(saved["tier"], "range")
        bucket = state.get("oil_price", "quota:2026-12-18")
        self.assertEqual(bucket["telegram:GroupMessage:1|u1"], 1)

    async def test_forecast_command_send_mode_image_returns_poster_only(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        actor = self._subscribe("image")
        handler = self._handler()
        cctx = self._cctx(actor=actor)
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ),
            mock.patch.object(
                self.provider,
                "_render_oil_poster",
                new=mock.AsyncMock(return_value="/tmp/poster.png"),
            ) as render,
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.text, "")
        self.assertEqual(reply.image_path, "/tmp/poster.png")
        render.assert_awaited_once()
        meta = render.await_args.args[0]
        self.assertEqual(meta["form"], "image_only")
        self.assertEqual(meta["kind"], "regular")
        self.assertEqual(meta["province"], "江苏")
        self.assertTrue(meta["forecast_enable"])
        self.assertTrue(meta["in_window"])
        self.assertEqual(meta["prediction"]["tier"], "range")
        self.assertIn("fuels", meta["province_prices"])

    async def test_forecast_command_send_mode_both_keeps_text_and_poster(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply

        actor = self._subscribe("both")
        handler = self._handler()
        cctx = self._cctx(actor=actor)
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ),
            mock.patch.object(
                self.provider,
                "_render_oil_poster",
                new=mock.AsyncMock(return_value="/tmp/poster.png"),
            ) as render,
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertIsInstance(reply, CommandReply)
        self.assertIn("江苏油价", reply.text)
        self.assertIn("（预测", reply.text)
        self.assertEqual(reply.image_path, "/tmp/poster.png")
        self.assertEqual(render.await_args.args[0]["form"], "text_then_image")

    async def test_forecast_command_unavailable_messages_skip_poster_and_quota(self):
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction

        cases = [
            (
                Prediction(
                    tier="countdown",
                    source="self",
                    window_date=date(2026, 12, 24),
                    in_window=False,
                    days_to_window=6,
                ),
                "暂未查到机构调价预测数据，下次调价窗口：12-24（还有 6 天）",
            ),
            (
                Prediction(
                    tier="countdown",
                    source="self",
                    window_date=date(2026, 12, 24),
                    in_window=True,
                    days_to_window=2,
                ),
                "暂未查到机构调价预测数据，请稍后再试，以发改委公告为准",
            ),
            (
                Prediction(
                    tier="countdown",
                    source="self",
                    window_date=None,
                    in_window=False,
                    notes=["无机构预测数据", "缺少调价窗口日，暂无预测数值"],
                ),
                "缺少调价窗口日，暂无调价预测",
            ),
            (
                Prediction(
                    tier="official",
                    source="official",
                    window_date=date(2026, 12, 23),
                    direction="down",
                    per_ton=320.0,
                    in_window=False,
                    days_to_window=-1,
                ),
                "本期调价已由发改委公布（12-24 生效，汽油每吨-320元），暂无新的调价预测",
            ),
        ]
        actor = self._subscribe("both")
        handler = self._handler()
        for pred, expected in cases:
            state = self._State()
            cctx = self._cctx(actor=actor, state=state)
            with (
                self.subTest(expected=expected),
                mock.patch(
                    "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                    new=mock.AsyncMock(return_value=(pred, self._prices())),
                ) as run_mock,
                mock.patch.object(
                    self.provider,
                    "_render_oil_poster",
                    new=mock.AsyncMock(side_effect=AssertionError("查不到预测不应出图")),
                ),
            ):
                reply = await handler(self._event(), "", cctx)
                run_mock.assert_awaited_once()
                self.assertIsInstance(reply, str)
                self.assertEqual(reply, expected)
                self.assertNotIn("不在调价窗口期", reply)
                self.assertEqual(state.data, {})

    async def test_forecast_command_outside_window_text_still_outputs_prediction(self):
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction

        actor = self._subscribe("text")
        state = self._State()
        handler = self._handler()
        cctx = self._cctx(actor=actor, state=state)
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=date(2026, 12, 24),
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            in_window=False,
            days_to_window=6,
        )
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, self._prices())),
            ) as run_mock,
            mock.patch.object(
                self.provider,
                "_render_oil_poster",
                new=mock.AsyncMock(side_effect=AssertionError("send_mode=text 不应出图")),
            ),
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertIsInstance(reply, str)
        # 窗口期外强制查询仍出预测后缀与摘要行
        self.assertIn("92 号汽油：7.99 元/升（预测 ↓降约 0.24~0.26）", reply)
        self.assertIn("⚡ 预计每吨下调约 300–330 元，以发改委公告为准", reply)
        # 明确标注非窗口期仅供参考
        self.assertIn("当前非调价窗口期", reply)
        self.assertIn("仅供参考", reply)
        self.assertTrue(run_mock.await_args.kwargs["ignore_window"])
        self.assertTrue(run_mock.await_args.kwargs["config"]["forecast_enable"])
        # 窗口期外不写 predict 缓存，成功仍扣配额
        self.assertIsNone(state.get("oil_price", "predict:2026-12-24"))
        bucket = state.get("oil_price", "quota:2026-12-18")
        self.assertEqual(bucket["telegram:GroupMessage:1|u1"], 1)

    async def test_forecast_command_outside_window_poster_forecast_visible(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction

        actor = self._subscribe("image")
        state = self._State()
        handler = self._handler()
        cctx = self._cctx(actor=actor, state=state)
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=date(2026, 12, 24),
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            in_window=False,
            days_to_window=6,
        )
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, self._prices())),
            ),
            mock.patch.object(
                self.provider,
                "_render_oil_poster",
                new=mock.AsyncMock(return_value="/tmp/poster.png"),
            ) as render,
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.image_path, "/tmp/poster.png")
        meta = render.await_args.args[0]
        self.assertTrue(meta["forecast_enable"])
        self.assertTrue(meta["forecast_force"])
        self.assertFalse(meta["in_window"])
        data = self.provider._build_poster_data(meta, date_obj=date(2026, 12, 18))
        self.assertEqual(
            data["forecast_text"], "预计每吨下调约 300–330 元，以发改委公告为准"
        )
        self.assertEqual(data["fuels"][0]["badge"], "0.24~0.26")
        self.assertEqual(data["fuels"][0]["badge_kind"], "down")
        self.assertIsNone(state.get("oil_price", "predict:2026-12-24"))
        bucket = state.get("oil_price", "quota:2026-12-18")
        self.assertEqual(bucket["telegram:GroupMessage:1|u1"], 1)

    async def test_forecast_command_outside_window_both_keeps_text_and_poster(self):
        from astrbot_plugin_push_hub.hub.commands import CommandReply
        from astrbot_plugin_push_hub.providers.oil_price.forecast import Prediction

        actor = self._subscribe("both")
        state = self._State()
        handler = self._handler()
        cctx = self._cctx(actor=actor, state=state)
        pred = Prediction(
            tier="range",
            source="inst",
            window_date=date(2026, 12, 24),
            direction="down",
            per_ton=-315.0,
            per_ton_min=-330.0,
            per_ton_max=-300.0,
            per_liter={"92": -0.25},
            in_window=False,
            days_to_window=6,
        )
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(pred, self._prices())),
            ),
            mock.patch.object(
                self.provider,
                "_render_oil_poster",
                new=mock.AsyncMock(return_value="/tmp/poster.png"),
            ) as render,
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertIsInstance(reply, CommandReply)
        self.assertIn("（预测 ↓降约 0.24~0.26）", reply.text)
        self.assertIn("当前非调价窗口期", reply.text)
        self.assertEqual(reply.image_path, "/tmp/poster.png")
        self.assertTrue(render.await_args.args[0]["forecast_force"])

    async def test_forecast_command_forces_enable_without_mutating_config(self):
        actor = self._subscribe("both")
        config = {"forecast_enable": False, "query_daily_limit": 10}
        context_config = {
            "providers": {"oil_price": {"forecast_enable": False, "query_daily_limit": 10}}
        }
        provider = OilPriceProvider(context=context_config)
        handler = next(
            spec for spec in provider.commands() if spec.command == "调价预测"
        ).handler
        cctx = self._cctx(actor=actor, config=config)
        with (
            mock.patch(
                "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
                new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
            ) as run_mock,
            mock.patch.object(
                provider,
                "_render_oil_poster",
                new=mock.AsyncMock(return_value=None),
            ) as render,
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertIsInstance(reply, str)
        self.assertIn("（预测 ↓降约 0.24~0.26）", reply)
        passed_config = run_mock.await_args.kwargs["config"]
        self.assertTrue(passed_config["forecast_enable"])
        # 不改写 provider 存下来的配置对象（cctx.config / context 均保持原值）
        self.assertFalse(config["forecast_enable"])
        self.assertFalse(context_config["providers"]["oil_price"]["forecast_enable"])
        self.assertEqual(
            cctx.config, {"forecast_enable": False, "query_daily_limit": 10}
        )
        meta = render.await_args.args[0]
        self.assertTrue(meta["forecast_enable"])

    async def test_forecast_command_quota_exhausted(self):
        actor = self._subscribe("text")
        state = self._State()
        state.set(
            "oil_price",
            "quota:2026-12-18",
            {"telegram:GroupMessage:1|u1": 1},
        )
        handler = self._handler()
        cctx = self._cctx(
            actor=actor, config={"query_daily_limit": 1}, state=state
        )
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(return_value=(self._pred(), self._prices())),
        ) as run_mock:
            reply = await handler(self._event(), "", cctx)
        self.assertEqual(reply, "今日查询次数已用完")
        run_mock.assert_not_awaited()

    async def test_forecast_command_exception_and_invalid_province(self):
        actor = self._subscribe("text")
        state = self._State()
        handler = self._handler()
        cctx = self._cctx(actor=actor, state=state)
        invalid = await handler(self._event(), "火星", cctx)
        self.assertEqual(invalid, "未找到该省份，请使用省级简称（如：江苏）")
        with mock.patch(
            "astrbot_plugin_push_hub.providers.oil_price.run_forecast",
            new=mock.AsyncMock(side_effect=RuntimeError("boom")),
        ):
            reply = await handler(self._event(), "", cctx)
        self.assertEqual(reply, "❌ 调价预测查询失败：boom")
        self.assertEqual(state.data, {})


class OilPriceRegistryTest(unittest.TestCase):
    def test_registry_contains_oil_price_in_stable_order(self):
        registry = build_default_registry()
        self.assertEqual(registry.ids(), ["demo", "oil_price", "horoscope", "zodiac"])
        provider = registry.get("oil_price")
        self.assertIsInstance(provider, OilPriceProvider)
        self.assertEqual(provider.name, "油价")
        self.assertEqual(len(registry), 4)

    def test_build_builtin_providers_injects_context(self):
        context = object()
        providers = build_builtin_providers(context)
        self.assertEqual(
            [type(p).__name__ for p in providers],
            ["TestSourceProvider", "OilPriceProvider", "HoroscopeProvider", "ZodiacProvider"],
        )
        for provider in providers:
            self.assertIs(provider.context, context)
        no_ctx = build_builtin_providers()
        self.assertEqual(len(no_ctx), 4)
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
        """确认页摘要：播报类型｜省份｜消息形态｜调度。"""
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "regular", "province": "江苏"}, "daily", [], "08:30"
            ),
            "· 油价播报｜江苏｜文字 + 海报｜每天 08:30",
        )
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "regular", "province": "江苏", "send_mode": "text"},
                "weekly",
                [1, 3],
                "08:30",
            ),
            "· 油价播报｜江苏｜仅文字｜每周一、三 08:30",
        )
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "regular", "province": "江苏", "send_mode": "image"},
                "daily",
                [],
                "08:30",
            ),
            "· 油价播报｜江苏｜仅海报｜每天 08:30",
        )
        # 缺省 / 非法 send_mode 回退「文字 + 海报」
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "regular", "province": "江苏", "send_mode": "bogus"},
                "daily",
                [],
                "08:30",
            ),
            "· 油价播报｜江苏｜文字 + 海报｜每天 08:30",
        )
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "official", "province": "江苏"}, "event", [], "09:00"
            ),
            "· 调价公告｜文字 + 海报｜事件触发（公告发布时推送）",
        )
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": "monthly", "province": "江苏"}, "daily", [], "09:00"
            ),
            "· 月度走势｜江苏｜文字 + 海报｜每月 1 日 09:00",
        )
        # 兼容列表/标量入参与缺失 kind（返回 None 交由内核通用摘要兜底）
        self.assertEqual(
            self.provider.variant_summary(
                {"kind": ["regular"], "province": ["浙江"]}, "daily", [], "08:30"
            ),
            "· 油价播报｜浙江｜文字 + 海报｜每天 08:30",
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
