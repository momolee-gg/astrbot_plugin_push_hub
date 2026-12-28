import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Image as BotImage
from astrbot.api.message_components import Plain
from astrbot.api.star import Context
from astrbot_plugin_push_hub.handlers.commands import CommandsMixin
from astrbot_plugin_push_hub.hub import htmlshot
from astrbot_plugin_push_hub.hub.commands import (
    CommandContext,
    CommandDispatcher,
    CommandReply,
)
from astrbot_plugin_push_hub.hub.config import Prefs
from astrbot_plugin_push_hub.hub.db import Database
from astrbot_plugin_push_hub.hub.models import Capabilities, SubscriptionItem
from astrbot_plugin_push_hub.hub.permissions import Actor, scope_from_umo
from astrbot_plugin_push_hub.hub.provider import (
    BuildContext,
    CommandSpec,
    Health,
    ProviderError,
    ProviderRegistry,
    build_default_registry,
)
from astrbot_plugin_push_hub.hub.subscription import SubscriptionService, normalize_params
from astrbot_plugin_push_hub.providers.zodiac import (
    ZodiacProvider,
    poster,
    poster_html,
    schedule_rules,
    sources,
)
from astrbot_plugin_push_hub.providers.zodiac.params import (
    ANIMAL_LABELS,
    DEFAULT_ANIMAL,
    DEFAULT_GEN_STYLES,
    SEND_MODE_OPTIONS,
)

FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fixtures",
    "zodiac",
    "showapi_2219_1.json",
)


def _fixture_payload():
    with open(FIXTURE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _data(missing=()):
    raw = _fixture_payload()
    data = sources.parse_showapi_2219_1(
        json.dumps(raw, ensure_ascii=False), sx="shu"
    )
    for key in missing:
        setattr(data, key, None)
    return data


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value


class ZodiacDeclarationTest(unittest.TestCase):
    def setUp(self):
        self.provider = ZodiacProvider()

    def test_basic_declaration(self):
        p = self.provider
        self.assertEqual(p.id, "zodiac")
        self.assertEqual(p.name, "生肖运势")
        self.assertIn("生肖", p.description)
        self.assertIsInstance(p.capabilities, Capabilities)
        self.assertTrue(p.capabilities.text)
        self.assertTrue(p.capabilities.image)
        self.assertFalse(p.capabilities.gen_prompt)
        self.assertTrue(p.capabilities.instant_query)
        self.assertFalse(p.capabilities.event_trigger)
        self.assertEqual(p.fixed_frequency, "daily")
        self.assertEqual(p.default_schedule.frequency, "daily")
        self.assertEqual(p.default_schedule.time_hhmm, "08:00")
        self.assertEqual(p.events, [])
        self.assertFalse(hasattr(p, "force_due"))
        self.assertFalse(hasattr(p, "force_state"))
        self.assertFalse(hasattr(p, "force_config"))
        self.assertFalse(hasattr(p, "force_fetch_share"))

    def test_params_declaration(self):
        params = self.provider.params
        self.assertEqual(len(params), 2)
        spec = params[0]
        self.assertEqual(spec.name, "animal")
        self.assertEqual(spec.label, "生肖")
        self.assertEqual(spec.type, "multiselect")
        self.assertEqual(spec.options, list(ANIMAL_LABELS))
        self.assertEqual(len(spec.options), 12)
        self.assertEqual(spec.default, [DEFAULT_ANIMAL])
        self.assertTrue(spec.required)
        # 生肖不分组：扁平 12 选项，减少交互点击次数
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
        self.assertEqual(
            [(item["value"], item["label"]) for item in mode.options],
            [(item["value"], item["label"]) for item in SEND_MODE_OPTIONS],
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
        self.assertEqual(fields["gen_styles"].default[0]["name"], "十二生肖专属")
        self.assertEqual(fields["gen_style_mode"].default, "random")
        self.assertEqual(fields["gen_style_mode"].options, ["random", "rotate", "fixed"])

    def test_render_and_defaults(self):
        content_obj = mock.Mock(text="hello")
        self.assertEqual(self.provider.render_text(content_obj), "hello")
        self.assertIsNone(asyncio.run(self.provider.render_image(content_obj)))
        self.assertIsNone(self.provider.build_prompt(content_obj))
        result = self.provider.health()
        self.assertFalse(result.ready)
        self.assertIn("ShowAPI appKey", result.detail)

    def test_commands_declaration(self):
        commands = self.provider.commands()
        self.assertEqual(len(commands), 1)
        spec = commands[0]
        self.assertIsInstance(spec, CommandSpec)
        self.assertEqual(spec.command, "生肖")
        self.assertEqual(spec.aliases, ["生肖运势", "查生肖"])
        self.assertTrue(spec.requires_subscription)
        self.assertTrue(callable(spec.handler))

    def test_registered_after_horoscope(self):
        registry = build_default_registry()
        self.assertEqual(registry.ids(), ["demo", "oil_price", "horoscope", "zodiac"])
        self.assertIsInstance(registry.get("zodiac"), ZodiacProvider)


class ZodiacOptionFormsTest(unittest.TestCase):
    def test_option_input_forms(self):
        self.assertEqual(ZodiacProvider.option_input_forms("猴"), ["属猴", "申猴", "hou"])
        self.assertEqual(ZodiacProvider.option_input_forms("属猴"), ["猴"])
        self.assertEqual(ZodiacProvider.option_input_forms("申猴"), ["猴"])
        self.assertEqual(ZodiacProvider.option_input_forms("hou"), ["猴"])
        self.assertEqual(ZodiacProvider.option_input_forms("HOU"), ["猴"])
        self.assertEqual(ZodiacProvider.option_input_forms("鼠"), ["属鼠", "子鼠", "shu"])
        self.assertEqual(ZodiacProvider.option_input_forms("子鼠"), ["鼠"])
        self.assertEqual(ZodiacProvider.option_input_forms("火星"), [])
        self.assertEqual(ZodiacProvider.option_input_forms(""), [])


class ZodiacConfigTest(unittest.TestCase):
    def test_validate_defaults(self):
        clean, errors = ZodiacProvider().validate_config({"app_key": "own-key"})
        self.assertEqual(errors, [])
        self.assertEqual(clean["app_key"], "own-key")
        clean, errors = ZodiacProvider().validate_config({})
        self.assertTrue(any("appKey" in item for item in errors))
        self.assertEqual(clean["app_key"], "")
        self.assertEqual(clean["query_daily_limit"], 10)
        self.assertEqual(len(clean["gen_styles"]), 1)
        self.assertEqual([item["name"] for item in clean["gen_styles"]], ["十二生肖专属"])
        self.assertEqual(clean["gen_style_mode"], "random")

    def test_validate_errors(self):
        provider = ZodiacProvider()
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
        provider = ZodiacProvider()
        clean, errors = provider.validate_config(
            {
                "app_key": "k",
                "gen_styles": [
                    {"name": "zodiac_gold", "prompt": "p1", "enabled": False},
                    {"name": "", "prompt": "x"},
                    {"name": "自定义", "prompt": "p2"},
                ],
            }
        )
        self.assertEqual(errors, [])
        # 内置风格 key 归一为当前显示名，自定义保留
        self.assertEqual(
            [item["name"] for item in clean["gen_styles"]], ["十二生肖专属", "自定义"]
        )
        self.assertFalse(clean["gen_styles"][0]["enabled"])
        self.assertTrue(clean["gen_styles"][1]["enabled"])

    def test_health_requires_own_app_key_with_real_context_stub(self):
        # AstrBot Context 桩没有 .config（只有 get_config / astrbot_config），生肖只读自己的配置段
        provider = ZodiacProvider(context=Context())
        missing = provider.health()
        self.assertFalse(missing.ready)
        self.assertEqual(missing.detail, "缺少配置：ShowAPI appKey")
        self.assertEqual(
            provider.health({"app_key": "own-key"}),
            Health(ready=True, detail="配置就绪"),
        )
        full = {"providers": {"zodiac": {"app_key": "own-key"}}}
        self.assertTrue(provider.health(full).ready)
        # 星座 / 油价配置段的 appKey 不会跨内容源串入生肖
        for other_id in ("horoscope", "oil_price"):
            other = provider.health({"providers": {other_id: {"app_key": "other-key"}}})
            self.assertFalse(other.ready)
            self.assertEqual(other.detail, "缺少配置：ShowAPI appKey")

    def test_health_reports_last_error(self):
        provider = ZodiacProvider(context=Context())
        provider._last_error = "ShowAPI 鉴权失败"
        result = provider.health({"app_key": "own-key"})
        self.assertFalse(result.ready)
        self.assertIn("ShowAPI 鉴权失败", result.detail)

    def test_query_limit_negative_falls_back_to_default(self):
        self.assertEqual(ZodiacProvider._query_limit({"query_daily_limit": -1}), 10)
        self.assertEqual(ZodiacProvider._query_limit({"query_daily_limit": "-5"}), 10)
        self.assertEqual(ZodiacProvider._query_limit({"query_daily_limit": 0}), 0)
        self.assertEqual(ZodiacProvider._query_limit({}), 10)

    def test_validate_styles_invalid_falls_back_to_defaults(self):
        clean, errors = ZodiacProvider().validate_config(
            {"app_key": "k", "gen_styles": [{"name": "", "prompt": ""}, "bad", {}]}
        )
        self.assertEqual(errors, [])
        self.assertEqual(
            [item["name"] for item in clean["gen_styles"]],
            [item["name"] for item in DEFAULT_GEN_STYLES],
        )

    def test_normalize_config_values_cleans_styles(self):
        provider = ZodiacProvider()
        data = {
            "app_key": "k",
            "gen_styles": [{"name": "zodiac_gold", "prompt": "p", "enabled": True}],
        }
        normalized = provider.normalize_config_values(data)
        self.assertEqual(
            [item["name"] for item in normalized["gen_styles"]], ["十二生肖专属"]
        )


class ZodiacExpandTest(unittest.TestCase):
    def test_expand_single_value_variants(self):
        provider = ZodiacProvider()
        variants = provider.expand_subscribe_params(
            {"animal": ["猴", "鸡"], "other": "x"}
        )
        self.assertEqual([item["animal"] for item in variants], ["猴", "鸡"])
        for item in variants:
            self.assertIsInstance(item["animal"], str)
            self.assertEqual(item["other"], "x")
        self.assertEqual(
            [item["animal"] for item in provider.expand_subscribe_params({"animal": []})],
            [DEFAULT_ANIMAL],
        )
        self.assertEqual(
            [item["animal"] for item in provider.expand_subscribe_params({"animal": ["火星"]})],
            [DEFAULT_ANIMAL],
        )

    def test_variant_summary(self):
        provider = ZodiacProvider()
        text = provider.variant_summary({"animal": ["猴"]}, "daily", [], "08:30")
        self.assertEqual(text, "· 猴｜文字 + 海报｜每天 08:30")
        text = provider.variant_summary(
            {"animal": ["猴"], "send_mode": "image"}, "daily", [], "08:30"
        )
        self.assertEqual(text, "· 猴｜仅海报｜每天 08:30")
        self.assertIsNone(provider.variant_summary({"animal": []}, "daily", [], "08:30"))


class ZodiacBuildTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = ZodiacProvider(context=Context())
        self.fetch_data = _data()

    def _ctx(
        self,
        date_str="2026-12-28",
        animal="鼠",
        state=None,
        app_key="own-key",
        send_mode=None,
    ):
        params = {"animal": animal}
        if send_mode is not None:
            params["send_mode"] = send_mode
        return BuildContext(
            params=params,
            date=date_str,
            config={"app_key": app_key, "query_daily_limit": 10},
            state=state if state is not None else FakeState(),
        )

    def _patch_fetch(self, **kwargs):
        return mock.patch.object(
            sources,
            "fetch_sx_async",
            new=mock.AsyncMock(
                return_value=kwargs.get("return_value", self.fetch_data),
                side_effect=kwargs.get("side_effect"),
            ),
        )

    async def test_regular_day_build_uses_day_and_tomorrow(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 15)
        state = FakeState()
        with self._patch_fetch() as fetch:
            content_obj = await provider.build(self._ctx(state=state))
        self.assertEqual(content_obj.provider_id, "zodiac")
        self.assertEqual(content_obj.content_key, "zodiac:shu:2026-12-28")
        self.assertEqual(content_obj.date, "2026-12-28")
        self.assertIn("🐭 鼠 · 运势（2026-12-28）", content_obj.text)
        self.assertIn("【今日运势】", content_obj.text)
        self.assertIn("【明日运势】", content_obj.text)
        self.assertNotIn("【本月运势", content_obj.text)
        self.assertEqual(content_obj.meta["sections"], ["day", "tomorrow"])
        self.assertEqual(content_obj.meta["form"], "text_then_image")
        self.assertEqual(content_obj.meta["animal"], "鼠")
        self.assertEqual(content_obj.meta["animal_key"], "shu")
        self.assertEqual(content_obj.meta["data_date"], "2026-12-28")
        self.assertEqual(content_obj.meta["send_mode"], "both")
        self.assertEqual(content_obj.meta["refresh_slot"], "2026-12-28T08:00")
        self.assertEqual(
            content_obj.meta["fetched_at"], "2026-12-28T09:15:00"
        )
        poster_payload = content_obj.meta["poster"]
        self.assertEqual(poster_payload["animal"], "鼠")
        self.assertEqual(poster_payload["animal_key"], "shu")
        self.assertEqual(poster_payload["date"], "2026-12-28")
        self.assertEqual(poster_payload["scene"], "daily")
        self.assertEqual(poster_payload["sections"], ["day", "tomorrow"])
        self.assertEqual(poster_payload["career_star"], 3)
        self.assertEqual(poster_payload["money_star"], 3)
        self.assertEqual(poster_payload["love_star"], 2)
        self.assertEqual(poster_payload["lucky_color"], "蓝色")
        self.assertIsNone(content_obj.image_path)
        self.assertIsNone(content_obj.prompt)
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(fetch.await_args.args, ("own-key", "shu"))
        self.assertEqual(fetch.await_args.kwargs["now"], datetime(2026, 12, 28, 9, 15))
        saved = state.get("zodiac", "data:shu")
        self.assertEqual(saved["slot"], "2026-12-28T08:00")
        self.assertEqual(saved["sx"], "shu")
        self.assertEqual(saved["app_key_fp"], sources.app_key_fingerprint("own-key"))
        self.assertNotIn("own-key", json.dumps(saved, ensure_ascii=False))

    async def test_send_mode_image_build_uses_image_only(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 15)
        with self._patch_fetch():
            content_obj = await provider.build(self._ctx(send_mode="image"))
        self.assertEqual(content_obj.meta["form"], "image_only")
        self.assertEqual(content_obj.meta["send_mode"], "image")
        # 正文仍保留在 content.text，供图片失败时降级为文字
        self.assertIn("今日运势", content_obj.text)
        self.assertIsInstance(content_obj.meta["poster"], dict)

    async def test_send_mode_text_build_uses_text_only(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 15)
        with self._patch_fetch():
            content_obj = await provider.build(self._ctx(send_mode="text"))
        self.assertEqual(content_obj.meta["form"], "text_only")
        self.assertEqual(content_obj.meta["send_mode"], "text")
        # 仅文字不构建海报数据
        self.assertIsNone(content_obj.meta["poster"])

    async def test_send_mode_missing_or_invalid_defaults_both(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 15)
        with self._patch_fetch():
            legacy = await provider.build(self._ctx())
            bogus = await provider.build(self._ctx(send_mode="bogus"))
        self.assertEqual(legacy.meta["form"], "text_then_image")
        self.assertEqual(legacy.meta["send_mode"], "both")
        self.assertEqual(bogus.meta["form"], "text_then_image")
        self.assertEqual(bogus.meta["send_mode"], "both")

    async def test_image_mode_without_poster_data_degrades_to_text_only(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 15)
        with (
            self._patch_fetch(),
            mock.patch.object(poster, "build_poster_data", return_value=None),
        ):
            content_obj = await provider.build(self._ctx(send_mode="image"))
        self.assertEqual(content_obj.meta["form"], "text_only")
        self.assertIsNone(content_obj.meta["poster"])

    async def test_same_refresh_slot_reuses_state_cache_and_expires(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        state = FakeState()
        with self._patch_fetch() as fetch:
            first = await provider.build(self._ctx(state=state))
            second = await provider.build(self._ctx(state=state))
        self.assertEqual(first.content_key, second.content_key)
        self.assertEqual(fetch.await_count, 1)
        # 跨过 10:00 刷新点：同一排期日、同一生肖，状态缓存过期并重新取数
        provider._now = lambda: datetime(2026, 12, 28, 10, 30)
        with self._patch_fetch() as fetch2:
            third = await provider.build(self._ctx(state=state))
        self.assertEqual(fetch2.await_count, 1)
        self.assertEqual(third.content_key, "zodiac:shu:2026-12-28")
        self.assertEqual(third.meta["refresh_slot"], "2026-12-28T10:00")
        self.assertEqual(state.get("zodiac", "data:shu")["slot"], "2026-12-28T10:00")

    async def test_fetch_now_passed_and_shared_cache_not_ctx(self):
        provider = self.provider
        fixed_now = datetime(2026, 12, 28, 9, 0)
        provider._now = lambda: fixed_now
        ctx = self._ctx()
        # 不传 ctx.fetch_share 也能工作（共享缓存由 sources 模块级维护）
        self.assertIsNone(ctx.fetch_share)
        with self._patch_fetch() as fetch:
            await provider.build(ctx)
        self.assertEqual(fetch.await_args.kwargs["now"], fixed_now)

    async def test_missing_section_does_not_write_state_and_retry_refetches(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        state = FakeState()
        bad = _data(missing=("tomorrow",))
        good = _data()
        with self._patch_fetch(side_effect=[bad, good]) as fetch:
            with self.assertRaises(ProviderError) as ctx:
                await provider.build(self._ctx(state=state))
            self.assertIn("明日运势", str(ctx.exception))
            self.assertIsNone(state.get("zodiac", "data:shu"))
            content_obj = await provider.build(self._ctx(state=state))
        self.assertEqual(fetch.await_count, 2)
        self.assertIn("【明日运势】", content_obj.text)
        self.assertEqual(state.get("zodiac", "data:shu")["slot"], "2026-12-28T08:00")

    async def test_title_and_content_key_follow_api_data_date(self):
        provider = self.provider
        # 00:30 属于当天 00:00 刷新点，接口返回的今日数据是 2026-12-28
        provider._now = lambda: datetime(2026, 12, 29, 0, 30)
        with self._patch_fetch() as fetch:
            content_obj = await provider.build(self._ctx(date_str="2026-12-29"))
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(content_obj.date, "2026-12-28")
        self.assertEqual(content_obj.content_key, "zodiac:shu:2026-12-28")
        self.assertIn("🐭 鼠 · 运势（2026-12-28）", content_obj.text)
        self.assertEqual(content_obj.meta["data_date"], "2026-12-28")
        self.assertEqual(content_obj.meta["refresh_slot"], "2026-12-29T00:00")

    async def test_month_start_build_uses_day_and_month(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 1, 9, 0)
        with self._patch_fetch():
            content_obj = await provider.build(self._ctx(date_str="2026-12-01"))
        self.assertEqual(content_obj.meta["sections"], ["day", "month"])
        self.assertIn("【今日运势】", content_obj.text)
        self.assertIn("【本月运势（2026年12月）】", content_obj.text)
        self.assertNotIn("【明日运势】", content_obj.text)
        self.assertEqual(content_obj.meta["poster"]["scene"], "monthstart")
        self.assertEqual(content_obj.meta["poster"]["sections"], ["day", "month"])

    async def test_content_key_uses_animal_code(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        with self._patch_fetch() as fetch:
            content_obj = await provider.build(self._ctx(animal="猴"))
        self.assertEqual(fetch.await_args.args, ("own-key", "hou"))
        self.assertEqual(content_obj.content_key, "zodiac:hou:2026-12-28")
        self.assertEqual(content_obj.meta["animal"], "猴")
        self.assertEqual(content_obj.meta["animal_key"], "hou")
        self.assertIn("🐵 猴 · 运势（2026-12-28）", content_obj.text)

    async def test_missing_app_key_raises_and_does_not_cache(self):
        provider = ZodiacProvider(context=Context())
        provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        state = FakeState()
        with self._patch_fetch() as fetch:
            with self.assertRaises(ProviderError) as ctx:
                await provider.build(self._ctx(state=state, app_key=""))
        self.assertIn("ShowAPI appKey", str(ctx.exception))
        self.assertEqual(fetch.await_count, 0)
        self.assertIsNone(state.get("zodiac", "data:shu"))
        health = provider.health()
        self.assertFalse(health.ready)
        self.assertEqual(health.detail, "缺少配置：ShowAPI appKey")

    async def test_auth_failure_sets_last_error_and_no_state_cache(self):
        provider = self.provider
        provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        state = FakeState()
        error = sources.SourceAuthError(
            "ShowAPI 鉴权失败（-1003 appKey err），请检查 appKey 配置"
        )
        with self._patch_fetch(side_effect=error):
            with self.assertRaises(ProviderError):
                await provider.build(self._ctx(state=state))
        self.assertIsNone(state.get("zodiac", "data:shu"))
        self.assertIn("鉴权失败", provider._last_error or "")
        self.assertFalse(provider.health().ready)

    async def test_own_app_key_used_from_build_context(self):
        provider = ZodiacProvider(context=Context())
        provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        with self._patch_fetch() as fetch:
            await provider.build(self._ctx(app_key="own-key"))
        self.assertEqual(fetch.await_args.args[0], "own-key")


class ZodiacRenderImageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = ZodiacProvider(context=Context())
        self.provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        self.fetch_data = _data()
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "provider_data", "zodiac")
        self.posters_dir = os.path.join(self.data_dir, "posters")
        os.makedirs(self.posters_dir, exist_ok=True)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def _ctx(self, *, send_mode="both"):
        return BuildContext(
            params={"animal": "鼠", "send_mode": send_mode},
            date="2026-12-28",
            config={"app_key": "own-key", "gen_style_mode": "fixed"},
            state=FakeState(),
            data_dir=self.data_dir,
        )

    async def _build(self, *, send_mode="both"):
        ctx = self._ctx(send_mode=send_mode)
        with mock.patch.object(
            sources, "fetch_sx_async", new=mock.AsyncMock(return_value=self.fetch_data)
        ):
            content_obj = await self.provider.build(ctx)
        return content_obj, ctx

    def _write_png(self, name: str, payload: bytes = b"png") -> str:
        path = os.path.join(self.posters_dir, name)
        with open(path, "wb") as handle:
            handle.write(payload)
        return path

    async def test_render_image_prefers_html_when_engine_ready(self):
        content_obj, ctx = await self._build(send_mode="both")
        html_file = self._write_png("poster_html_test.png", b"html")
        html_mock = mock.AsyncMock(return_value=html_file)
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=True),
            mock.patch.object(poster_html, "render_poster_html", new=html_mock),
        ):
            path = await self.provider.render_image(content_obj, ctx)
        self.assertEqual(path, html_file)
        html_mock.assert_awaited_once()
        args, kwargs = html_mock.call_args
        self.assertEqual(args[0]["animal"], "鼠")
        self.assertEqual(args[0]["animal_key"], "shu")
        self.assertEqual(args[0]["scene"], "daily")
        self.assertEqual(args[0]["sections"], ["day", "tomorrow"])
        self.assertIn("section_data", args[0])
        self.assertEqual(kwargs["style_name"], "十二生肖专属")
        self.assertEqual(kwargs["date_str"], "2026-12-28")
        self.assertEqual(kwargs["out_dir"], self.posters_dir)
        self.assertEqual(kwargs["data_dir"], self.data_dir)
        self.assertEqual(content_obj.meta["poster_style"], "十二生肖专属")
        self.assertEqual(ctx.state.get("zodiac", "last_style"), "十二生肖专属")

    async def test_image_only_form_renders_poster(self):
        content_obj, ctx = await self._build(send_mode="image")
        self.assertEqual(content_obj.meta["form"], "image_only")
        html_file = self._write_png("poster_image_only.png", b"html")
        html_mock = mock.AsyncMock(return_value=html_file)
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=True),
            mock.patch.object(poster_html, "render_poster_html", new=html_mock),
        ):
            path = await self.provider.render_image(content_obj, ctx)
        self.assertEqual(path, html_file)
        html_mock.assert_awaited_once()

    async def test_text_only_form_returns_none_and_does_not_render(self):
        content_obj, ctx = await self._build(send_mode="text")
        self.assertEqual(content_obj.meta["form"], "text_only")
        html_mock = mock.AsyncMock(side_effect=AssertionError("仅文字不应渲染 HTML"))
        with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
            path = await self.provider.render_image(content_obj, ctx)
        self.assertIsNone(path)
        html_mock.assert_not_awaited()

    async def test_render_image_returns_none_when_engine_not_ready(self):
        content_obj, ctx = await self._build(send_mode="both")
        html_mock = mock.AsyncMock(side_effect=AssertionError("未就绪不应调用 HTML"))
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=False),
            mock.patch.object(poster_html, "render_poster_html", new=html_mock),
        ):
            path = await self.provider.render_image(content_obj, ctx)
        self.assertIsNone(path)
        html_mock.assert_not_awaited()

    async def test_render_image_returns_none_when_render_fails(self):
        content_obj, ctx = await self._build(send_mode="both")
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=True),
            mock.patch.object(
                poster_html, "render_poster_html", new=mock.AsyncMock(return_value=None)
            ),
        ):
            self.assertIsNone(await self.provider.render_image(content_obj, ctx))
        with (
            mock.patch.object(htmlshot, "engine_ready", return_value=True),
            mock.patch.object(
                poster_html,
                "render_poster_html",
                new=mock.AsyncMock(side_effect=RuntimeError("boom")),
            ),
        ):
            self.assertIsNone(await self.provider.render_image(content_obj, ctx))

    async def test_missing_poster_payload_returns_none(self):
        content_obj = mock.Mock(meta={"form": "text_then_image", "poster": None})
        html_mock = mock.AsyncMock(side_effect=AssertionError("无海报数据不应渲染"))
        with mock.patch.object(poster_html, "render_poster_html", new=html_mock):
            self.assertIsNone(await self.provider.render_image(content_obj, None))
        html_mock.assert_not_awaited()


class ZodiacCommandTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = ZodiacProvider(context=Context())
        self.provider._now = lambda: datetime(2026, 12, 28, 9, 0)
        self.fetch_data = _data()
        # 默认不真渲染：既有用例按纯文字断言；需要出图的用例显式设置返回值
        self.poster_mock = mock.AsyncMock(return_value=None)
        patcher = mock.patch.object(
            self.provider, "_render_zodiac_poster", new=self.poster_mock
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _cctx(
        self,
        *,
        state=None,
        limit=10,
        today="2026-12-28",
        actor=None,
        db=None,
        app_key="own-key",
        data_dir="",
    ):
        return CommandContext(
            provider_id="zodiac",
            config={"app_key": app_key, "query_daily_limit": limit},
            state=state,
            today=today,
            actor=actor,
            db=db,
            data_dir=data_dir,
        )

    def _db_with_items(self, items):
        """内置临时库：items 为 (animal, send_mode) 列表，按顺序创建订阅项。"""
        db = Database(":memory:")
        db.migrate()
        prefs = Prefs({"hub": {}})
        registry = build_default_registry()
        service = SubscriptionService(db, registry, prefs, config={})
        umo = "lark:FriendMessage:ou_1"
        actor = Actor(umo=umo, sender_id="ou_1", scope=scope_from_umo(umo))
        subscription = service.ensure_subscription(umo=umo, created_by="ou_1")
        for animal, send_mode in items:
            raw_params = {"animal": [animal]}
            if send_mode is not None:
                raw_params["send_mode"] = send_mode
            params, params_key = normalize_params(self.provider, raw_params)
            item = SubscriptionItem(
                provider_id="zodiac",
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
        return mock.patch.object(
            sources,
            "fetch_sx_async",
            new=mock.AsyncMock(
                return_value=kwargs.get("return_value", self.fetch_data),
                side_effect=kwargs.get("side_effect"),
            ),
        )

    async def test_query_returns_all_three_sections_and_consumes_quota(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            reply = await handler(None, "猴", self._cctx(state=state))
        self.assertIsInstance(reply, str)
        for label in ("今日运势", "明日运势", "本月运势"):
            self.assertIn(f"【{label}", reply)
        self.assertIn("🐵 猴 · 运势（2026-12-28）", reply)
        # 主动查询只发文字，不生成海报
        self.assertIsInstance(reply, str)
        self.assertEqual(fetch.await_args.args[1], "hou")
        bucket = state.get("zodiac", "quota:2026-12-28")
        self.assertEqual(bucket, {"|": 1})

    async def test_query_by_animal_forms_and_invalid(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            by_label = await handler(None, "猴", self._cctx(state=state, limit=10))
            by_short = await handler(None, "hou", self._cctx(state=state, limit=10))
            by_branch = await handler(None, "申猴", self._cctx(state=state, limit=10))
            by_shu = await handler(None, "属猴", self._cctx(state=state, limit=10))
            bad = await handler(None, "火星", self._cctx(state=state, limit=10))
        for reply in (by_label, by_short, by_branch, by_shu):
            self.assertIn("🐵 猴 · 运势（2026-12-28）", reply)
        # 同一生肖同一刷新周期命中状态缓存，只取数一次
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(fetch.await_args.args[1], "hou")
        self.assertIn("未找到该生肖", bad)
        self.assertEqual(fetch.await_count, 1)
        for text, expected in (
            ("猴", "猴"),
            ("属猴", "猴"),
            ("申猴", "猴"),
            ("hou", "猴"),
            ("鼠", "鼠"),
            ("子鼠", "鼠"),
            ("shu", "鼠"),
            ("火星", ""),
        ):
            self.assertEqual(ZodiacProvider._animal_arg(text), expected)

    async def test_quota_limit_and_exhausted_text(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            first = await handler(None, "猴", self._cctx(state=state, limit=2))
            second = await handler(None, "牛", self._cctx(state=state, limit=2))
            third = await handler(None, "鼠", self._cctx(state=state, limit=2))
        self.assertIn("今日运势", first)
        self.assertIn("今日运势", second)
        self.assertEqual(third, "今日查询次数已用完")
        self.assertEqual(fetch.await_count, 2)
        bucket = state.get("zodiac", "quota:2026-12-28")
        self.assertEqual(bucket, {"|": 2})

    async def test_quota_zero_means_unlimited(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            for animal in ("猴", "牛", "鼠"):
                reply = await handler(None, animal, self._cctx(state=state, limit=0))
                self.assertIn("今日运势", reply)
        self.assertEqual(fetch.await_count, 3)
        self.assertIsNone(state.get("zodiac", "quota:2026-12-28"))

    async def test_query_failure_does_not_consume_quota(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        error = sources.SourceAuthError(
            "ShowAPI 鉴权失败（-1003 appKey err），请检查 appKey 配置"
        )
        with self._patch_fetch(side_effect=error):
            reply = await handler(None, "猴", self._cctx(state=state, limit=1))
        self.assertIn("❌ 生肖运势查询失败", reply)
        self.assertIn("appKey", reply)
        self.assertIsNone(state.get("zodiac", "quota:2026-12-28"))

    async def test_query_default_animal_from_active_subscription(self):
        db = Database(":memory:")
        db.migrate()
        try:
            prefs = Prefs({"hub": {}})
            registry = build_default_registry()
            service = SubscriptionService(db, registry, prefs, config={})
            umo = "lark:FriendMessage:ou_1"
            actor = Actor(umo=umo, sender_id="ou_1", scope=scope_from_umo(umo))
            subscription = service.ensure_subscription(umo=umo, created_by="ou_1")
            params, params_key = normalize_params(self.provider, {"animal": ["蛇"]})
            item = SubscriptionItem(
                provider_id="zodiac",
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
            self.assertIn("🐍 蛇 · 运势（2026-12-28）", reply)
            self.assertEqual(fetch.await_args.args[1], "she")
        finally:
            db.close()

    async def test_query_without_items_prompts_to_subscribe_or_specify_animal(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            reply = await handler(None, "", self._cctx(state=state))
        self.assertIn("请先订阅", reply)
        self.assertIn("指定生肖", reply)
        self.assertEqual(fetch.await_count, 0)

    async def test_query_without_app_key_returns_clear_error(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            reply = await handler(None, "猴", self._cctx(state=state, app_key=""))
        self.assertIn("未配置 ShowAPI appKey", reply)
        self.assertEqual(fetch.await_count, 0)

    async def test_query_reuses_push_state_cache(self):
        handler = self.provider.commands()[0].handler
        state = FakeState()
        with self._patch_fetch() as fetch:
            await handler(None, "鼠", self._cctx(state=state))
        # 同一刷新周期内推送构建（或再次查询）命中状态缓存，不再取数
        build_ctx = BuildContext(
            params={"animal": "鼠"},
            date="2026-12-28",
            config={"app_key": "own-key", "query_daily_limit": 10},
            state=state,
        )
        with self._patch_fetch() as fetch2:
            content_obj = await self.provider.build(build_ctx)
        self.assertEqual(fetch2.await_count, 0)
        self.assertIn("🐭 鼠 · 运势（2026-12-28）", content_obj.text)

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
            first = await handler(sender_a, "猴", self._cctx(state=state, limit=1))
            blocked = await handler(sender_a, "猴", self._cctx(state=state, limit=1))
            second = await handler(sender_b, "牛", self._cctx(state=state, limit=1))
            third = await handler(other_group, "虎", self._cctx(state=state, limit=1))
        self.assertIn("今日运势", first)
        self.assertEqual(blocked, "今日查询次数已用完")
        self.assertIn("今日运势", second)
        self.assertIn("今日运势", third)
        self.assertEqual(fetch.await_count, 3)
        bucket = state.get("zodiac", "quota:2026-12-28")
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
        db, actor = self._db_with_items([("猴", "text")])
        try:
            state = FakeState()
            with self._patch_fetch() as fetch:
                reply = await handler(
                    None, "猴", self._cctx(state=state, actor=actor, db=db)
                )
            self.assertIsInstance(reply, str)
            for label in ("今日运势", "明日运势", "本月运势"):
                self.assertIn(f"【{label}", reply)
            self.assertEqual(fetch.await_count, 1)
            self.poster_mock.assert_not_awaited()
        finally:
            db.close()

    async def test_query_send_mode_both_returns_text_and_poster(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("猴", "both")])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw_dir = os.path.join(tmp.name, "data")
        expected_dir = os.path.join(raw_dir, "provider_data", "zodiac")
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
                    "猴",
                    self._cctx(state=state, actor=actor, db=db, data_dir=raw_dir),
                )
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(reply.image_path, png)
            for label in ("今日运势", "明日运势", "本月运势"):
                self.assertIn(f"【{label}", reply.text)
            self.poster_mock.assert_awaited_once()
            meta = self.poster_mock.call_args.args[0]
            kwargs = self.poster_mock.call_args.kwargs
            self.assertEqual(meta["animal"], "猴")
            self.assertEqual(meta["animal_key"], "hou")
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
        db, actor = self._db_with_items([("猴", "image")])
        self.poster_mock.return_value = "/tmp/zodiac_query.png"
        try:
            state = FakeState()
            with self._patch_fetch():
                reply = await handler(
                    None, "猴", self._cctx(state=state, actor=actor, db=db)
                )
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(reply.text, "")
            self.assertEqual(reply.image_path, "/tmp/zodiac_query.png")
            meta = self.poster_mock.call_args.args[0]
            self.assertEqual(meta["send_mode"], "image")
            self.assertEqual(meta["form"], "image_only")
        finally:
            db.close()

    async def test_query_render_failure_or_exception_degrades_to_text(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("猴", "both")])
        self.poster_mock.side_effect = [None, RuntimeError("boom")]
        try:
            state = FakeState()
            with self._patch_fetch():
                first = await handler(
                    None, "猴", self._cctx(state=state, actor=actor, db=db)
                )
                second = await handler(
                    None, "猴", self._cctx(state=state, actor=actor, db=db)
                )
            for reply in (first, second):
                self.assertIsInstance(reply, str)
                for label in ("今日运势", "明日运势", "本月运势"):
                    self.assertIn(f"【{label}", reply)
        finally:
            db.close()

    async def test_query_image_render_failure_or_exception_degrades_to_text(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("猴", "image")])
        self.poster_mock.side_effect = [None, RuntimeError("boom")]
        try:
            state = FakeState()
            with self._patch_fetch():
                first = await handler(
                    None, "猴", self._cctx(state=state, actor=actor, db=db)
                )
                second = await handler(
                    None, "猴", self._cctx(state=state, actor=actor, db=db)
                )
            for reply in (first, second):
                self.assertIsInstance(reply, str)
                for label in ("今日运势", "明日运势", "本月运势"):
                    self.assertIn(f"【{label}", reply)
        finally:
            db.close()

    async def test_query_send_mode_prefers_item_matching_animal(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("鼠", "text"), ("猴", "image")])
        self.poster_mock.return_value = "/tmp/zodiac_match.png"
        try:
            state = FakeState()
            with self._patch_fetch():
                shu = await handler(
                    None, "鼠", self._cctx(state=state, actor=actor, db=db)
                )
                hou = await handler(
                    None, "猴", self._cctx(state=state, actor=actor, db=db)
                )
            # 鼠条目的 send_mode=text → 纯文字；猴条目 send_mode=image → 仅海报
            self.assertIsInstance(shu, str)
            self.assertIsInstance(hou, CommandReply)
            self.assertEqual(hou.text, "")
            self.assertEqual(hou.image_path, "/tmp/zodiac_match.png")
            self.poster_mock.assert_awaited_once()
            self.assertEqual(self.poster_mock.call_args.args[0]["animal"], "猴")
        finally:
            db.close()

    async def test_query_no_active_items_defaults_to_both(self):
        handler = self.provider.commands()[0].handler
        self.poster_mock.return_value = "/tmp/zodiac_default.png"
        state = FakeState()
        with self._patch_fetch():
            reply = await handler(None, "猴", self._cctx(state=state))
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.image_path, "/tmp/zodiac_default.png")
        self.assertEqual(self.poster_mock.call_args.args[0]["send_mode"], "both")

    async def test_query_missing_or_invalid_send_mode_defaults_both(self):
        handler = self.provider.commands()[0].handler
        self.poster_mock.return_value = "/tmp/zodiac_fallback.png"
        for params in (
            {"animal": "猴"},
            {"animal": "猴", "send_mode": "bogus"},
        ):
            with mock.patch.object(
                self.provider, "_active_query_items", return_value=[{"params": params}]
            ):
                with self._patch_fetch():
                    reply = await handler(
                        None, "猴", self._cctx(state=FakeState())
                    )
            self.assertIsInstance(reply, CommandReply)
            self.assertEqual(self.poster_mock.call_args.args[0]["send_mode"], "both")

    async def test_query_both_mode_quota_consumption_unchanged(self):
        handler = self.provider.commands()[0].handler
        db, actor = self._db_with_items([("猴", "both")])
        self.poster_mock.return_value = "/tmp/zodiac_quota.png"
        try:
            state = FakeState()
            with self._patch_fetch() as fetch:
                first = await handler(
                    None,
                    "猴",
                    self._cctx(state=state, limit=1, actor=actor, db=db),
                )
                second = await handler(
                    None,
                    "牛",
                    self._cctx(state=state, limit=1, actor=actor, db=db),
                )
            self.assertIsInstance(first, CommandReply)
            self.assertEqual(second, "今日查询次数已用完")
            self.assertEqual(fetch.await_count, 1)
            self.assertEqual(state.get("zodiac", "quota:2026-12-28"), {"|": 1})
        finally:
            db.close()


class _ReplyStubProvider:
    id = "replystub"
    name = "回执桩"
    config_fields = []

    def __init__(self, reply):
        self.reply = reply

    def commands(self):
        async def handler(event, args):
            return self.reply

        return [
            CommandSpec("空图文", handler=handler, requires_subscription=False),
        ]


class ZodiacDispatchAndHandlerTest(unittest.IsolatedAsyncioTestCase):
    def _dispatcher(self, reply):
        db = Database(":memory:")
        db.migrate()
        self.addCleanup(db.close)
        registry = ProviderRegistry()
        registry.register(_ReplyStubProvider(reply))
        prefs = Prefs(
            {
                "hub": {
                    "quiet_hours": "off",
                    "daily_delivery_limit": 20,
                    "retry_max": 3,
                    "catch_up_minutes": 120,
                    "blocked_targets": [],
                }
            }
        )
        return CommandDispatcher(db, registry, prefs)

    def _event(self):
        return AstrMessageEvent(
            text="/空图文 hi",
            umo="lark:FriendMessage:ou_1",
            sender_id="ou_1",
            platform="lark",
        )

    async def test_dispatcher_empty_text_with_image_returns_reply(self):
        dispatcher = self._dispatcher(
            CommandReply(text="   ", image_path=" /tmp/z.png ")
        )
        reply = await dispatcher.handle(self._event())
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.text, "")
        self.assertEqual(reply.image_path, "/tmp/z.png")

    async def test_dispatcher_dict_empty_text_with_image_returns_reply(self):
        dispatcher = self._dispatcher({"text": "  ", "image_path": "/tmp/d.png"})
        reply = await dispatcher.handle(self._event())
        self.assertIsInstance(reply, CommandReply)
        self.assertEqual(reply.text, "")
        self.assertEqual(reply.image_path, "/tmp/d.png")

    async def test_dispatcher_empty_text_without_image_still_errors(self):
        for reply_obj in (
            CommandReply(text="   ", image_path=None),
            {"text": "   ", "image_path": "   "},
        ):
            dispatcher = self._dispatcher(reply_obj)
            reply = await dispatcher.handle(self._event())
            self.assertEqual(reply, "❌ 命令「空图文」未返回内容")

    async def test_handler_image_only_has_no_empty_plain_component(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        png = os.path.join(tmp.name, "poster.png")
        with open(png, "wb") as handle:
            handle.write(b"png")

        class _Plugin(CommandsMixin):
            def __init__(self, reply):
                self.commands = SimpleNamespace(handle=self._handle)
                self.reply = reply

            async def _handle(self, event):
                return self.reply

            def _touch_seen_session(self, event):
                pass

            def _stop_event_safely(self, event):
                pass

        plugin = _Plugin(CommandReply(text="", image_path=png))
        results = [
            item
            async for item in plugin._impl_provider_command_dispatch(self._event())
        ]
        self.assertEqual(len(results), 1)
        chain = results[0].chain
        self.assertEqual(len(chain), 1)
        self.assertIsInstance(chain[0], BotImage)
        self.assertEqual(chain[0].path, png)

    async def test_handler_missing_image_without_text_yields_error_message(self):
        class _Plugin(CommandsMixin):
            def __init__(self, reply):
                self.commands = SimpleNamespace(handle=self._handle)
                self.reply = reply

            async def _handle(self, event):
                return self.reply

            def _touch_seen_session(self, event):
                pass

            def _stop_event_safely(self, event):
                pass

        plugin = _Plugin(
            CommandReply(text="", image_path="/definitely/not/exists.png")
        )
        results = [
            item
            async for item in plugin._impl_provider_command_dispatch(self._event())
        ]
        self.assertEqual(len(results), 1)
        chain = results[0].chain
        self.assertEqual(len(chain), 1)
        self.assertIsInstance(chain[0], Plain)
        self.assertTrue(chain[0].text.strip())
        self.assertIn("图片", chain[0].text)
