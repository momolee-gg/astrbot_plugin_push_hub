import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from astrbot.api.star import Context
from astrbot_plugin_push_hub.hub.commands import CommandContext, CommandReply
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.models import Capabilities, SubscriptionItem
from astrbot_plugin_push_hub.hub.permissions import Actor, scope_from_umo
from astrbot_plugin_push_hub.hub.provider import (
    BuildContext,
    CommandSpec,
    Health,
    ProviderError,
    build_default_registry,
)
from astrbot_plugin_push_hub.hub.state import FetchShareCache
from astrbot_plugin_push_hub.hub.subscription import SubscriptionService, normalize_params
from astrbot_plugin_push_hub.providers.horoscope import (
    HoroscopeProvider,
    poster,
    schedule_rules,
    sources,
)
from astrbot_plugin_push_hub.providers.horoscope.params import (
    DEFAULT_GEN_STYLES,
    DEFAULT_STAR,
    STAR_LABELS,
)


def _body(include=("day", "tomorrow", "week", "month")):
    sections = {
        "day": {
            "time": "20261224",
            "summary_star": 4,
            "love_star": 4,
            "money_star": 3,
            "work_star": 3,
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
        },
        "tomorrow": {
            "time": "20261225",
            "summary_star": 4,
            "love_star": 3,
            "money_star": 4,
            "work_star": 3,
            "general_txt": "明日综合解读",
            "love_txt": "明日爱情解读",
            "work_txt": "明日事业解读",
            "money_txt": "明日财运解读",
            "day_notice": "明日提醒",
            "grxz": "水瓶座",
            "lucky_color": "海蓝色",
            "lucky_num": "8",
            "lucky_direction": "东南方",
            "lucky_time": "10:00-12:00",
        },
        "week": {
            "time": "20261220-20261227",
            "summary_star": 4,
            "love_star": 3,
            "money_star": 4,
            "work_star": 4,
            "general_txt": "本周综合解读",
            "love_txt": "本周爱情解读",
            "work_txt": "本周事业解读",
            "money_txt": "本周财运解读",
            "health_txt": "本周健康解读",
            "week_notice": "本周提醒",
            "day_notice": "本周日提醒",
            "xrxz": "金牛座",
            "lucky_day": "星期日",
            "grxz": "射手座",
            "lucky_color": "金色",
            "lucky_num": "41",
        },
        "month": {
            "time": "202612",
            "summary_star": 5,
            "love_star": 4,
            "money_star": 3,
            "work_star": 4,
            "general_txt": "本月综合解读",
            "love_txt": "本月爱情解读",
            "work_txt": "本月事业解读",
            "money_txt": "本月财运解读",
            "month_advantage": "本月优势解读",
            "month_weakness": "本月弱势解读",
            "yfxz": "双鱼座",
            "xrxz": "摩羯座",
            "grxz": "巨蟹座",
            "lucky_color": "银白色",
            "lucky_num": "6",
            "lucky_direction": "西南方",
            "day_notice": "本月提醒",
        },
    }
    body = {"ret_code": 0, "star": "shizi"}
    for key in include:
        body[key] = sections[key]
    return body


def _response(include=("day", "tomorrow", "week", "month")):
    return json.dumps(
        {
            "showapi_res_code": 0,
            "showapi_res_error": "",
            "showapi_res_body": _body(include),
        },
        ensure_ascii=False,
    )


def _data(include=("day", "tomorrow", "week", "month")):
    return sources.parse_showapi_872_1(_response(include), star="shizi")


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value


class HoroscopeDeclarationTest(unittest.TestCase):
    def setUp(self):
        self.provider = HoroscopeProvider()

    def test_basic_declaration(self):
        p = self.provider
        self.assertEqual(p.id, "horoscope")
        self.assertEqual(p.name, "星座运势")
        self.assertIn("星座", p.description)
        self.assertIsInstance(p.capabilities, Capabilities)
        self.assertTrue(p.capabilities.text)
        self.assertTrue(p.capabilities.image)
        self.assertFalse(p.capabilities.gen_prompt)
        self.assertTrue(p.capabilities.instant_query)
        self.assertFalse(p.capabilities.event_trigger)
        self.assertEqual(p.fixed_frequency, "daily")
        self.assertEqual(p.default_schedule.frequency, "daily")
        self.assertEqual(p.events, [])
        self.assertFalse(hasattr(p, "force_due"))
        self.assertFalse(hasattr(p, "force_state"))
        self.assertFalse(hasattr(p, "force_config"))
        self.assertFalse(hasattr(p, "force_fetch_share"))

    def test_params_declaration(self):
        params = self.provider.params
        self.assertEqual(len(params), 2)
        spec = params[0]
        self.assertEqual(spec.name, "star")
        self.assertEqual(spec.label, "星座")
        self.assertEqual(spec.type, "multiselect")
        self.assertEqual(spec.options, list(STAR_LABELS))
        self.assertEqual(spec.default, [DEFAULT_STAR])
        self.assertTrue(spec.required)
        # 星座不分组：扁平 12 选项，减少交互点击次数
        self.assertIsNone(spec.groups)
        # 订阅项级消息形态：文字 + 海报 / 仅文字 / 仅海报
        mode = params[1]
        self.assertEqual(mode.name, "send_mode")
        self.assertEqual(mode.label, "消息形态")
        self.assertEqual(mode.type, "select")
        self.assertEqual(mode.default, "both")
        self.assertEqual(
            [(item["value"], item["label"]) for item in mode.options],
            [("both", "文字 + 海报"), ("text", "仅文字"), ("image", "仅海报")],
        )

    def test_config_fields_declaration(self):
        fields = {field.name: field for field in self.provider.config_fields}
        self.assertEqual(
            list(fields),
            [
                "app_key",
                "query_daily_limit",
                "gen_styles",
                "gen_style_mode",
            ],
        )
        self.assertTrue(fields["app_key"].secret)
        self.assertTrue(fields["app_key"].required)
        self.assertEqual(fields["app_key"].default, "")
        self.assertEqual(fields["query_daily_limit"].default, 10)
        self.assertEqual(fields["query_daily_limit"].minimum, 0)
        self.assertEqual(fields["query_daily_limit"].maximum, 1000)
        self.assertEqual(len(fields["gen_styles"].default), 1)
        self.assertEqual(fields["gen_styles"].default[0]["name"], "十二星座专属")
        self.assertEqual(fields["gen_style_mode"].default, "random")
        self.assertEqual(fields["gen_style_mode"].options, ["random", "rotate", "fixed"])

    def test_render_and_defaults(self):
        content = mock.Mock(text="hello")
        self.assertEqual(self.provider.render_text(content), "hello")
        self.assertIsNone(asyncio.run(self.provider.render_image(content)))
        self.assertIsNone(self.provider.build_prompt(content))
        result = self.provider.health()
        self.assertFalse(result.ready)
        self.assertIn("ShowAPI appKey", result.detail)

    def test_commands_declaration(self):
        commands = self.provider.commands()
        self.assertEqual(len(commands), 1)
        spec = commands[0]
        self.assertIsInstance(spec, CommandSpec)
        self.assertEqual(spec.command, "星座")
        self.assertEqual(spec.aliases, ["星座运势", "查星座"])
        self.assertTrue(spec.requires_subscription)
        self.assertTrue(callable(spec.handler))

    def test_registered_after_oil_price(self):
        registry = build_default_registry()
        self.assertEqual(registry.ids(), ["demo", "oil_price", "horoscope", "zodiac"])
        self.assertIsInstance(registry.get("horoscope"), HoroscopeProvider)


class HoroscopeOptionFormsTest(unittest.TestCase):
    def test_option_input_forms(self):
        self.assertEqual(HoroscopeProvider.option_input_forms("狮子"), ["狮子座"])
        self.assertEqual(HoroscopeProvider.option_input_forms("狮子座"), ["狮子"])
        self.assertEqual(HoroscopeProvider.option_input_forms("shizi"), ["狮子座"])
        self.assertEqual(HoroscopeProvider.option_input_forms("火星"), [])
        self.assertEqual(HoroscopeProvider.option_input_forms(""), [])


class HoroscopeConfigTest(unittest.TestCase):
    def test_validate_defaults(self):
        clean, errors = HoroscopeProvider().validate_config({"app_key": "own-key"})
        self.assertEqual(errors, [])
        self.assertEqual(clean["app_key"], "own-key")
        clean, errors = HoroscopeProvider().validate_config({})
        self.assertTrue(any("appKey" in item for item in errors))
        self.assertEqual(clean["app_key"], "")
        self.assertEqual(clean["query_daily_limit"], 10)
        self.assertEqual(len(clean["gen_styles"]), 1)
        self.assertEqual([item["name"] for item in clean["gen_styles"]], ["十二星座专属"])
        self.assertEqual(clean["gen_style_mode"], "random")

    def test_validate_errors(self):
        provider = HoroscopeProvider()
        clean, errors = provider.validate_config({"query_daily_limit": 1001})
        self.assertTrue(any("每日查询上限" in item for item in errors))
        self.assertEqual(clean["query_daily_limit"], 10)
        clean, errors = provider.validate_config({"query_daily_limit": True})
        self.assertTrue(any("每日查询上限" in item for item in errors))
        clean, errors = provider.validate_config({"gen_style_mode": "shuffle"})
        self.assertTrue(any("风格选择方式" in item for item in errors))
        self.assertEqual(clean["gen_style_mode"], "random")
        clean, errors = provider.validate_config({"gen_styles": "bad"})
        self.assertTrue(any("海报风格" in item for item in errors))
        clean, errors = provider.validate_config({"app_key": ""})
        self.assertTrue(any("appKey" in item for item in errors))
        clean, errors = provider.validate_config({"app_key": "own-key"})
        self.assertEqual(errors, [])
        self.assertEqual(clean["app_key"], "own-key")
        clean, errors = provider.validate_config({"app_key": "k", "query_daily_limit": 0})
        self.assertEqual(errors, [])
        self.assertEqual(clean["query_daily_limit"], 0)
        clean, errors = provider.validate_config({"app_key": "k", "query_daily_limit": -1})
        self.assertTrue(any("每日查询上限" in item for item in errors))
        self.assertEqual(clean["query_daily_limit"], 10)

    def test_validate_styles_filter_and_dedupe(self):
        provider = HoroscopeProvider()
        clean, errors = provider.validate_config(
            {
                "app_key": "k",
                "gen_styles": [
                    {"name": "星夜深蓝", "prompt": "旧风格"},
                    {"name": "星夜鎏金", "prompt": "p1", "enabled": False},
                    {"name": "", "prompt": "x"},
                    {"name": "自定义", "prompt": "p2"},
                ],
            }
        )
        self.assertEqual(errors, [])
        # 旧内置风格名归一为当前名称，旧 7 套被剔除，自定义保留
        self.assertEqual(
            [item["name"] for item in clean["gen_styles"]], ["十二星座专属", "自定义"]
        )
        self.assertFalse(clean["gen_styles"][0]["enabled"])
        self.assertTrue(clean["gen_styles"][1]["enabled"])
        # 仅残留旧 7 套风格名称：全部回退默认 1 套
        clean, errors = provider.validate_config(
            {
                "app_key": "k",
                "gen_styles": [
                    {"name": "星夜深蓝", "prompt": "p1"},
                    {"name": "月相银辉", "prompt": "p2"},
                    {"name": "starry_night", "prompt": "p3"},
                ],
            }
        )
        self.assertEqual([item["name"] for item in clean["gen_styles"]], ["十二星座专属"])

    def test_health_requires_own_app_key_with_real_context_stub(self):
        # AstrBot Context 桩没有 .config（只有 get_config / astrbot_config），星座只读自己的配置段
        provider = HoroscopeProvider(context=Context())
        missing = provider.health()
        self.assertFalse(missing.ready)
        self.assertEqual(missing.detail, "缺少配置：ShowAPI appKey")
        self.assertEqual(
            provider.health({"app_key": "own-key"}),
            Health(ready=True, detail="配置就绪"),
        )
        full = {"providers": {"horoscope": {"app_key": "own-key"}}}
        self.assertTrue(provider.health(full).ready)
        # 油价配置段的 appKey 不会跨内容源串入星座
        oil_only = {"providers": {"oil_price": {"app_key": "oil-key"}}}
        other = provider.health(oil_only)
        self.assertFalse(other.ready)
        self.assertEqual(other.detail, "缺少配置：ShowAPI appKey")

    def test_health_reports_last_error(self):
        provider = HoroscopeProvider(context=Context())
        provider._last_error = "ShowAPI 鉴权失败"
        result = provider.health({"app_key": "own-key"})
        self.assertFalse(result.ready)
        self.assertIn("ShowAPI 鉴权失败", result.detail)

    def test_query_limit_negative_falls_back_to_default(self):
        self.assertEqual(HoroscopeProvider._query_limit({"query_daily_limit": -1}), 10)
        self.assertEqual(HoroscopeProvider._query_limit({"query_daily_limit": "-5"}), 10)
        self.assertEqual(HoroscopeProvider._query_limit({"query_daily_limit": 0}), 0)
        self.assertEqual(HoroscopeProvider._query_limit({}), 10)

    def test_validate_styles_invalid_falls_back_to_defaults(self):
        clean, errors = HoroscopeProvider().validate_config(
            {"app_key": "k", "gen_styles": [{"name": "", "prompt": ""}, "bad", {}]}
        )
        self.assertEqual(errors, [])
        self.assertEqual(
            [item["name"] for item in clean["gen_styles"]],
            [item["name"] for item in DEFAULT_GEN_STYLES],
        )


class HoroscopeExpandTest(unittest.TestCase):
    def test_expand_single_value_variants(self):
        provider = HoroscopeProvider()
        variants = provider.expand_subscribe_params(
            {"star": ["狮子座", "白羊座"], "other": "x"}
        )
        self.assertEqual([item["star"] for item in variants], ["狮子座", "白羊座"])
        for item in variants:
            self.assertIsInstance(item["star"], str)
            self.assertEqual(item["other"], "x")
        self.assertEqual(
            [item["star"] for item in provider.expand_subscribe_params({"star": []})],
            [DEFAULT_STAR],
        )
        self.assertEqual(
            [item["star"] for item in provider.expand_subscribe_params({"star": ["火星"]})],
            [DEFAULT_STAR],
        )

    def test_variant_summary(self):
        provider = HoroscopeProvider()
        text = provider.variant_summary({"star": ["狮子座"]}, "daily", [], "08:30")
        self.assertEqual(text, "· 狮子座｜文字 + 海报｜每天 08:30")
        text = provider.variant_summary(
            {"star": ["狮子座"], "send_mode": "image"}, "daily", [], "08:30"
        )
        self.assertEqual(text, "· 狮子座｜仅海报｜每天 08:30")
        self.assertIsNone(provider.variant_summary({"star": []}, "daily", [], "08:30"))


class HoroscopeBuildTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = HoroscopeProvider(context=Context())
        self.fetch_data = _data()

    def _ctx(
        self,
        date_str="2026-12-24",
        star="狮子座",
        state=None,
        app_key="own-key",
        fetch_share=None,
        send_mode=None,
    ):
        params = {"star": star}
        if send_mode is not None:
            params["send_mode"] = send_mode
        return BuildContext(
            params=params,
            date=date_str,
            config={"app_key": app_key, "query_daily_limit": 10},
            state=state if state is not None else FakeState(),
            fetch_share=fetch_share,
        )

    def _patch_fetch(self, **kwargs):
        return mock.patch(
            "astrbot_plugin_push_hub.providers.horoscope.sources.fetch_star",
            new=mock.Mock(
                return_value=kwargs.get("return_value", self.fetch_data),
                side_effect=kwargs.get("side_effect"),
            ),
        )

    async def test_regular_day_build_uses_day_and_tomorrow(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 15)
        state = FakeState()
        with self._patch_fetch() as fetch:
            content = await provider.build(self._ctx(state=state))
        self.assertEqual(content.provider_id, "horoscope")
        self.assertEqual(content.content_key, "horoscope:狮子座:2026-12-24")
        self.assertEqual(content.date, "2026-12-24")
        self.assertIn("狮子座 · 运势（2026-12-24）", content.text)
        self.assertIn("【今日运势】", content.text)
        self.assertIn("【明日运势】", content.text)
        self.assertNotIn("【本周运势】", content.text)
        self.assertEqual(content.meta["sections"], ["day", "tomorrow"])
        self.assertEqual(content.meta["form"], "text_then_image")
        self.assertEqual(content.meta["poster"]["star"], "狮子座")
        self.assertEqual(content.meta["poster"]["general_txt"], "今日综合解读")
        self.assertEqual(content.meta["star"], "狮子座")
        self.assertEqual(content.meta["star_code"], "shizi")
        self.assertEqual(content.meta["refresh_slot"], "2026-12-24T07:00")
        self.assertIsNone(content.image_path)
        self.assertIsNone(content.prompt)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args.args[0], "own-key")
        self.assertEqual(fetch.call_args.args[1], "shizi")
        saved = state.get("horoscope", "data:狮子座")
        self.assertEqual(saved["slot"], "2026-12-24T07:00")
        self.assertEqual(saved["app_key_fp"], sources.app_key_fingerprint("own-key"))
        self.assertNotIn("own-key", json.dumps(saved, ensure_ascii=False))

    async def test_send_mode_image_build_uses_image_only(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 15)
        with self._patch_fetch():
            content = await provider.build(self._ctx(send_mode="image"))
        self.assertEqual(content.meta["form"], "image_only")
        self.assertEqual(content.meta["send_mode"], "image")
        # 正文仍保留在 content.text，供图片失败时降级为文字
        self.assertIn("今日运势", content.text)

    async def test_send_mode_text_build_uses_text_only(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 15)
        with self._patch_fetch():
            content = await provider.build(self._ctx(send_mode="text"))
        self.assertEqual(content.meta["form"], "text_only")
        self.assertEqual(content.meta["send_mode"], "text")
        self.assertEqual(content.meta["poster"]["star"], "狮子座")

    async def test_send_mode_missing_or_invalid_defaults_both(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 15)
        with self._patch_fetch():
            legacy = await provider.build(self._ctx())
            bogus = await provider.build(self._ctx(send_mode="bogus"))
        self.assertEqual(legacy.meta["form"], "text_then_image")
        self.assertEqual(legacy.meta["send_mode"], "both")
        self.assertEqual(bogus.meta["form"], "text_then_image")
        self.assertEqual(bogus.meta["send_mode"], "both")

    async def test_same_refresh_slot_reuses_state_cache(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 0)
        state = FakeState()
        with self._patch_fetch() as fetch:
            first = await provider.build(self._ctx(state=state))
            second = await provider.build(self._ctx(state=state))
        self.assertEqual(first.content_key, second.content_key)
        self.assertEqual(fetch.call_count, 1)
        provider._now = lambda: datetime(2026, 12, 24, 18, 0)
        with self._patch_fetch() as fetch2:
            third = await provider.build(self._ctx(state=state))
        self.assertEqual(fetch2.call_count, 1)
        self.assertEqual(third.content_key, "horoscope:狮子座:2026-12-24")

    async def test_shared_fetch_cache_is_keyed_by_refresh_slot(self):
        provider = self.provider
        state = FakeState()
        share = FetchShareCache()
        old = _data()
        old.section("day").general_txt = "刷新前数据"
        new = _data()
        new.section("day").general_txt = "刷新后数据"
        provider._now = lambda: datetime(2026, 12, 24, 16, 58)
        with self._patch_fetch(side_effect=[old, new]) as fetch:
            first = await provider.build(self._ctx(state=state, fetch_share=share))
            self.assertIn("刷新前数据", first.text)
            # 跨过 17:00 刷新点：同一排期日、同一星座，但刷新点不同，不得命中旧共享缓存
            provider._now = lambda: datetime(2026, 12, 24, 17, 2)
            second = await provider.build(self._ctx(state=state, fetch_share=share))
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("刷新后数据", second.text)
        self.assertEqual(second.meta["refresh_slot"], "2026-12-24T17:00")
        self.assertEqual(state.get("horoscope", "data:狮子座")["slot"], "2026-12-24T17:00")

    async def test_missing_section_does_not_write_state_and_retry_refetches(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 0)
        state = FakeState()
        bad = _data(("day", "week"))
        good = _data()
        with self._patch_fetch(side_effect=[bad, good]) as fetch:
            with self.assertRaises(ProviderError) as ctx:
                await provider.build(self._ctx(state=state))
            self.assertIn("明日运势", str(ctx.exception))
            self.assertIsNone(state.get("horoscope", "data:狮子座"))
            content = await provider.build(self._ctx(state=state))
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("【明日运势】", content.text)
        self.assertEqual(state.get("horoscope", "data:狮子座")["slot"], "2026-12-24T07:00")

    async def test_title_and_content_key_follow_api_data_date(self):
        provider = self.provider
        # 00:30 属于前一日 17:00 刷新点，接口返回的今日数据是 2026-12-24
        provider._now = lambda: datetime(2026, 12, 25, 0, 30)
        with self._patch_fetch() as fetch:
            content = await provider.build(self._ctx(date_str="2026-12-25"))
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(content.date, "2026-12-24")
        self.assertEqual(content.content_key, "horoscope:狮子座:2026-12-24")
        self.assertIn("狮子座 · 运势（2026-12-24）", content.text)
        self.assertEqual(content.meta["data_date"], "2026-12-24")
        self.assertEqual(content.meta["refresh_slot"], "2026-12-24T17:00")

    async def test_week_start_build_uses_day_and_week(self):
        provider = self.provider
        # 周起始日 = 周日（对齐上游 week.time 的起始日）
        provider._now = lambda: datetime(2026, 12, 20, 9, 0)
        data = _data(("day", "week"))
        ctx = self._ctx(date_str="2026-12-20")
        ctx.params = {"star": ["狮子座"]}
        with self._patch_fetch(return_value=data):
            content = await provider.build(ctx)
        self.assertIn("【今日运势】", content.text)
        self.assertIn("【本周运势", content.text)
        self.assertNotIn("【明日运势】", content.text)
        self.assertEqual(content.meta["sections"], ["day", "week"])

    async def test_month_start_build_uses_day_and_month(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 1, 9, 0)
        data = _data(("day", "month"))
        with self._patch_fetch(return_value=data):
            content = await provider.build(self._ctx(date_str="2026-12-01"))
        self.assertIn("【本月运势", content.text)
        self.assertNotIn("【明日运势】", content.text)
        self.assertEqual(content.meta["sections"], ["day", "month"])

    async def test_week_start_and_month_start_build_uses_three_sections(self):
        provider = self.provider
        # 周日且月初：今日 + 本周 + 本月
        provider._now = lambda: datetime(2026, 3, 1, 9, 0)
        data = _data(("day", "week", "month"))
        with self._patch_fetch(return_value=data):
            content = await provider.build(self._ctx(date_str="2026-03-01"))
        self.assertEqual(content.meta["sections"], ["day", "week", "month"])
        self.assertIn("【今日运势】", content.text)
        self.assertIn("【本周运势", content.text)
        self.assertIn("【本月运势", content.text)

    async def test_missing_section_raises_provider_error(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 0)
        data = _data(("day", "week", "month"))
        with self._patch_fetch(return_value=data):
            with self.assertRaises(ProviderError) as ctx:
                await provider.build(self._ctx())
        self.assertIn("明日运势", str(ctx.exception))

    async def test_missing_app_key_raises_and_does_not_cache(self):
        provider = HoroscopeProvider(context=Context())
        provider._now = lambda: datetime(2026, 12, 24, 9, 0)
        state = FakeState()
        with self.assertRaises(ProviderError) as ctx:
            await provider.build(self._ctx(state=state, app_key=""))
        self.assertIn("ShowAPI appKey", str(ctx.exception))
        self.assertIsNone(state.get("horoscope", "data:狮子座"))
        health = provider.health()
        self.assertFalse(health.ready)
        self.assertEqual(health.detail, "缺少配置：ShowAPI appKey")

    async def test_auth_failure_sets_last_error_and_no_state_cache(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 24, 9, 0)
        state = FakeState()
        error = sources.SourceAuthError(
            "ShowAPI 鉴权失败（-1003 appKey err），请检查 appKey 配置"
        )
        with self._patch_fetch(side_effect=error):
            with self.assertRaises(ProviderError):
                await provider.build(self._ctx(state=state))
        self.assertIsNone(state.get("horoscope", "data:狮子座"))
        self.assertIn("鉴权失败", provider._last_error or "")
        self.assertFalse(provider.health().ready)

    async def test_own_app_key_used_from_build_context(self):
        provider = HoroscopeProvider(context=Context())
        provider._now = lambda: datetime(2026, 12, 24, 9, 0)
        ctx = self._ctx(app_key="own-key")
        with self._patch_fetch() as fetch:
            await provider.build(ctx)
        self.assertEqual(fetch.call_args.args[0], "own-key")


class HoroscopeCommandTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = HoroscopeProvider(context=Context())
        self.provider._now = lambda: datetime(2026, 12, 24, 9, 0)
        self.fetch_data = _data()
        # 默认不真渲染：既有用例按纯文字断言；需要出图的用例显式设置返回值
        self.poster_mock = mock.AsyncMock(return_value=None)
        patcher = mock.patch.object(
            self.provider, "_render_horoscope_poster", new=self.poster_mock
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _cctx(
        self,
        *,
        state=None,
        limit=10,
        today="2026-12-24",
        actor=None,
        db=None,
        app_key="own-key",
        data_dir="",
    ):
        return CommandContext(
            provider_id="horoscope",
            config={"app_key": app_key, "query_daily_limit": limit},
            state=state,
            today=today,
            actor=actor,
            db=db,
            data_dir=data_dir,
        )

    def _db_with_items(self, items):
        """内置临时库：items 为 (star, send_mode) 列表，按顺序创建订阅项。"""
        db = Database(":memory:")
        db.migrate()
        prefs = Prefs({"hub": {}})
        registry = build_default_registry()
        service = SubscriptionService(db, registry, prefs, config={})
        umo = "lark:FriendMessage:ou_1"
        actor = Actor(umo=umo, sender_id="ou_1", scope=scope_from_umo(umo))
        subscription = service.ensure_subscription(umo=umo, created_by="ou_1")
        for star, send_mode in items:
            raw_params = {"star": [star]}
            if send_mode is not None:
                raw_params["send_mode"] = send_mode
            params, params_key = normalize_params(self.provider, raw_params)
            item = SubscriptionItem(
                provider_id="horoscope",
                params=params,
                params_key=params_key,
                frequency="daily",
                weekdays=[],
                time_hhmm="08:00",
                visibility="group",
            )
            service.create_item(subscription, item, actor=actor)
        return db, actor

    def _patch_fetch(self, **kwargs):
        return mock.patch(
            "astrbot_plugin_push_hub.providers.horoscope.sources.fetch_star",
            new=mock.Mock(
                return_value=kwargs.get("return_value", self.fetch_data),
                side_effect=kwargs.get("side_effect"),
            ),
        )

    async def test_query_returns_all_four_sections_and_consumes_quota(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            reply = await handler(None, "狮子", self._cctx(state=state))
        self.assertIsInstance(reply, str)
        for label in ("今日运势", "明日运势", "本周运势", "本月运势"):
            self.assertIn(f"【{label}", reply)
        self.assertIn("狮子座 · 运势（2026-12-24）", reply)
        self.assertEqual(fetch.call_args.args[1], "shizi")
        bucket = state.get("horoscope", "quota:2026-12-24")
        self.assertEqual(bucket, {"|": 1})

    async def test_query_by_code_and_invalid_star(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            reply = await handler(None, "shizi", self._cctx(state=state))
            bad = await handler(None, "火星", self._cctx(state=state))
        self.assertIn("狮子座 · 运势", reply)
        self.assertEqual(fetch.call_args.args[1], "shizi")
        self.assertIn("未找到该星座", bad)
        self.assertEqual(fetch.call_count, 1)

    async def test_quota_limit_and_exhausted_text(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            first = await handler(None, "狮子座", self._cctx(state=state, limit=2))
            second = await handler(None, "白羊座", self._cctx(state=state, limit=2))
            third = await handler(None, "狮子座", self._cctx(state=state, limit=2))
        self.assertIn("今日运势", first)
        self.assertIn("今日运势", second)
        self.assertEqual(third, "今日查询次数已用完")
        self.assertEqual(fetch.call_count, 2)
        bucket = state.get("horoscope", "quota:2026-12-24")
        self.assertEqual(bucket, {"|": 2})

    async def test_quota_zero_means_unlimited(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            for star in ("狮子座", "白羊座", "天蝎座"):
                reply = await handler(None, star, self._cctx(state=state, limit=0))
                self.assertIn("今日运势", reply)
        self.assertEqual(fetch.call_count, 3)
        self.assertIsNone(state.get("horoscope", "quota:2026-12-24"))

    async def test_query_failure_does_not_consume_quota(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        error = sources.SourceAuthError(
            "ShowAPI 鉴权失败（-1003 appKey err），请检查 appKey 配置"
        )
        with self._patch_fetch(side_effect=error):
            reply = await handler(None, "狮子座", self._cctx(state=state, limit=1))
        self.assertIn("❌ 星座运势查询失败", reply)
        self.assertIn("appKey", reply)
        self.assertIsNone(state.get("horoscope", "quota:2026-12-24"))

    async def test_query_default_star_from_active_subscription(self):
        db = Database(":memory:")
        db.migrate()
        try:
            prefs = Prefs({"hub": {}})
            registry = build_default_registry()
            service = SubscriptionService(db, registry, prefs, config={})
            umo = "lark:FriendMessage:ou_1"
            actor = Actor(umo=umo, sender_id="ou_1", scope=scope_from_umo(umo))
            subscription = service.ensure_subscription(umo=umo, created_by="ou_1")
            params, params_key = normalize_params(self.provider, {"star": ["天蝎座"]})
            item = SubscriptionItem(
                provider_id="horoscope",
                params=params,
                params_key=params_key,
                frequency="daily",
                weekdays=[],
                time_hhmm="08:00",
                visibility="group",
            )
            service.create_item(subscription, item, actor=actor)
            handler = self.provider.commands()[0].handler
            state = FakeState()
            cctx = self._cctx(state=state, actor=actor, db=db)
            with self._patch_fetch() as fetch:
                reply = await handler(None, "", cctx)
            self.assertIn("天蝎座 · 运势（2026-12-24）", reply)
            self.assertEqual(fetch.call_args.args[1], "tianxie")
        finally:
            db.close()

    async def test_query_without_items_prompts_to_subscribe_or_specify_star(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            reply = await handler(None, "", self._cctx(state=state))
        self.assertIn("请先订阅", reply)
        self.assertIn("指定星座", reply)
        self.assertEqual(fetch.call_count, 0)

    async def test_query_without_app_key_returns_clear_error(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            reply = await handler(None, "狮子座", self._cctx(state=state, app_key=""))
        self.assertIn("未配置 ShowAPI appKey", reply)
        self.assertEqual(fetch.call_count, 0)

    async def test_quota_is_isolated_by_session_and_sender(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()

        def event(umo, sender):
            return SimpleNamespace(
                unified_msg_origin=umo,
                get_sender_id=lambda: sender,
            )

        sender_a = event("g:GroupMessage:1", "u1")
        sender_b = event("g:GroupMessage:1", "u2")
        other_group = event("g:GroupMessage:2", "u1")
        with self._patch_fetch() as fetch:
            first = await handler(sender_a, "狮子座", self._cctx(state=state, limit=1))
            blocked = await handler(sender_a, "狮子座", self._cctx(state=state, limit=1))
            second = await handler(sender_b, "白羊座", self._cctx(state=state, limit=1))
            third = await handler(other_group, "天蝎座", self._cctx(state=state, limit=1))
        self.assertIn("今日运势", first)
        self.assertEqual(blocked, "今日查询次数已用完")
        self.assertIn("今日运势", second)
        self.assertIn("今日运势", third)
        self.assertEqual(fetch.call_count, 3)
        bucket = state.get("horoscope", "quota:2026-12-24")
        self.assertEqual(
            bucket,
            {
                "g:GroupMessage:1|u1": 1,
                "g:GroupMessage:1|u2": 1,
                "g:GroupMessage:2|u1": 1,
            },
        )

    async def test_query_send_mode_text_returns_plain_text(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("狮子座", "text")])
        try:
            state = FakeState()
            with self._patch_fetch() as fetch:
                reply = await handler(
                    None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                )
            self.assertIsInstance(reply, str)
            for label in ("今日运势", "明日运势", "本周运势", "本月运势"):
                self.assertIn(f"【{label}", reply)
            self.assertEqual(fetch.call_count, 1)
            self.poster_mock.assert_not_awaited()
        finally:
            db.close()

    async def test_query_send_mode_both_returns_text_and_poster(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("狮子座", "both")])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw_dir = os.path.join(tmp.name, "data")
        expected_dir = os.path.join(raw_dir, "provider_data", "horoscope")
        png = os.path.join(expected_dir, "posters", "poster_test.png")
        os.makedirs(os.path.dirname(png), exist_ok=True)
        with open(png, "wb") as handle:
            handle.write(b"png")
        self.poster_mock.return_value = png
        try:
            state = FakeState()
            with self._patch_fetch():
                reply = await handler(
                    None,
                    "狮子座",
                    self._cctx(state=state, actor=actor, db=db, data_dir=raw_dir),
                )
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(reply.image_path, png)
            for label in ("今日运势", "明日运势", "本周运势", "本月运势"):
                self.assertIn(f"【{label}", reply.text)
            self.poster_mock.assert_awaited_once()
            meta = self.poster_mock.call_args.args[0]
            kwargs = self.poster_mock.call_args.kwargs
            self.assertEqual(meta["star"], "狮子座")
            self.assertEqual(meta["star_code"], "shizi")
            self.assertEqual(meta["send_mode"], "both")
            self.assertEqual(meta["form"], "text_then_image")
            self.assertEqual(meta["sections"], list(schedule_rules.ALL_SECTIONS))
            self.assertEqual(
                meta["poster"]["sections"], list(schedule_rules.ALL_SECTIONS)
            )
            self.assertEqual(kwargs["data_dir"], expected_dir)
            self.assertEqual(kwargs["config"]["app_key"], "own-key")
        finally:
            db.close()

    async def test_query_send_mode_image_returns_poster_only(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("狮子座", "image")])
        self.poster_mock.return_value = "/tmp/horoscope_query.png"
        try:
            state = FakeState()
            with self._patch_fetch():
                reply = await handler(
                    None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                )
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(reply.text, "")
            self.assertEqual(reply.image_path, "/tmp/horoscope_query.png")
            meta = self.poster_mock.call_args.args[0]
            self.assertEqual(meta["send_mode"], "image")
            self.assertEqual(meta["form"], "image_only")
        finally:
            db.close()

    async def test_query_render_failure_or_exception_degrades_to_text(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("狮子座", "both")])
        self.poster_mock.side_effect = [None, RuntimeError("boom")]
        try:
            state = FakeState()
            with self._patch_fetch():
                first = await handler(
                    None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                )
                second = await handler(
                    None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                )
            for reply in (first, second):
                self.assertIsInstance(reply, str)
                for label in ("今日运势", "明日运势", "本周运势", "本月运势"):
                    self.assertIn(f"【{label}", reply)
        finally:
            db.close()

    async def test_query_image_render_failure_or_exception_degrades_to_text(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("狮子座", "image")])
        self.poster_mock.side_effect = [None, RuntimeError("boom")]
        try:
            state = FakeState()
            with self._patch_fetch():
                first = await handler(
                    None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                )
                second = await handler(
                    None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                )
            for reply in (first, second):
                self.assertIsInstance(reply, str)
                for label in ("今日运势", "明日运势", "本周运势", "本月运势"):
                    self.assertIn(f"【{label}", reply)
        finally:
            db.close()

    async def test_query_poster_data_failure_or_empty_degrades_to_text(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("狮子座", "image")])
        try:
            state = FakeState()
            with self._patch_fetch():
                with mock.patch.object(
                    poster, "build_poster_data", side_effect=RuntimeError("boom")
                ):
                    broken = await handler(
                        None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                    )
                with mock.patch.object(poster, "build_poster_data", return_value={}):
                    empty = await handler(
                        None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                    )
            for reply in (broken, empty):
                self.assertIsInstance(reply, str)
                for label in ("今日运势", "明日运势", "本周运势", "本月运势"):
                    self.assertIn(f"【{label}", reply)
            self.poster_mock.assert_not_awaited()
        finally:
            db.close()

    async def test_query_send_mode_prefers_item_matching_star(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("白羊座", "text"), ("狮子座", "image")])
        self.poster_mock.return_value = "/tmp/horoscope_match.png"
        try:
            state = FakeState()
            with self._patch_fetch():
                baiyang = await handler(
                    None, "白羊座", self._cctx(state=state, actor=actor, db=db)
                )
                shizi = await handler(
                    None, "狮子座", self._cctx(state=state, actor=actor, db=db)
                )
            # 白羊座条目的 send_mode=text → 纯文字；狮子座条目 send_mode=image → 仅海报
            self.assertIsInstance(baiyang, str)
            self.assertIsInstance(shizi, CommandReply)
            self.assertEqual(shizi.text, "")
            self.assertEqual(shizi.image_path, "/tmp/horoscope_match.png")
            self.poster_mock.assert_awaited_once()
            self.assertEqual(self.poster_mock.call_args.args[0]["star"], "狮子座")
        finally:
            db.close()

    async def test_query_no_active_items_defaults_to_both(self):
        handler = self.provider.commands()[0].handler
        self.poster_mock.return_value = "/tmp/horoscope_default.png"
        state = FakeState()
        with self._patch_fetch():
            reply = await handler(None, "狮子座", self._cctx(state=state))
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.image_path, "/tmp/horoscope_default.png")
        self.assertEqual(self.poster_mock.call_args.args[0]["send_mode"], "both")

    async def test_query_missing_or_invalid_send_mode_defaults_both(self):
        handler = self.provider.commands()[0].handler
        self.poster_mock.return_value = "/tmp/horoscope_fallback.png"
        for params in (
            {"star": "狮子座"},
            {"star": "狮子座", "send_mode": "bogus"},
        ):
            with mock.patch.object(
                self.provider, "_active_query_items", return_value=[{"params": params}]
            ):
                with self._patch_fetch():
                    reply = await handler(
                        None, "狮子座", self._cctx(state=FakeState())
                    )
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(self.poster_mock.call_args.args[0]["send_mode"], "both")

    async def test_query_both_mode_quota_consumption_unchanged(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("狮子座", "both")])
        self.poster_mock.return_value = "/tmp/horoscope_quota.png"
        try:
            state = FakeState()
            with self._patch_fetch() as fetch:
                first = await handler(
                    None,
                    "狮子座",
                    self._cctx(state=state, limit=1, actor=actor, db=db),
                )
                second = await handler(
                    None,
                    "白羊座",
                    self._cctx(state=state, limit=1, actor=actor, db=db),
                )
            self.assertIsInstance(first, CommandReply)
            self.assertEqual(second, "今日查询次数已用完")
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(state.get("horoscope", "quota:2026-12-24"), {"|": 1})
        finally:
            db.close()
