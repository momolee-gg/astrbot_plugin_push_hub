import copy
import json
import os
import unittest
from datetime import date, datetime
from unittest import mock

from astrbot_plugin_push_hub.hub.netguard import NetGuardError
from astrbot_plugin_push_hub.providers.zodiac import (
    content,
    params,
    schedule_rules,
    sources,
)
from astrbot_plugin_push_hub.providers.zodiac.params import (
    ANIMAL_CODES,
    ANIMAL_EMOJI,
    ANIMAL_LABELS,
    ANIMAL_NAMES_BY_CODE,
    DEFAULT_ANIMAL,
    DEFAULT_GEN_STYLE_MODE,
    DEFAULT_GEN_STYLES,
    FETCH_MIN_INTERVAL_SECONDS,
    GEN_STYLE_MODES,
    QUERY_DAILY_LIMIT_DEFAULT,
    QUERY_DAILY_LIMIT_MAX,
    QUERY_DAILY_LIMIT_MIN,
    RATE_LIMIT_BACKOFF_SECONDS,
    RATE_LIMIT_MAX_RETRIES,
    SEND_MODE_LABELS,
    SEND_MODE_OPTIONS,
    SHOWAPI_2219_PATH,
    SHOWAPI_HOST,
)

FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fixtures",
    "zodiac",
    "showapi_2219_1.json",
)


def _fixture_response():
    with open(FIXTURE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _fixture_body():
    return copy.deepcopy(_fixture_response()["showapi_res_body"])


def _response(body=None, *, res_code=0, error=""):
    payload = _fixture_response()
    payload["showapi_res_code"] = res_code
    payload["showapi_res_error"] = error
    if body is not None:
        payload["showapi_res_body"] = body
    return json.dumps(payload, ensure_ascii=False)


def _parse(body=None):
    return sources.parse_showapi_2219_1(_response(body), sx="shu")


class FakeClock:
    """可注入的单调时钟与休眠，避免测试真实 sleep。"""

    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class ZodiacParamsTest(unittest.TestCase):
    def test_animal_codes_match_contract(self):
        expected = {
            "鼠": "shu",
            "牛": "niu",
            "虎": "hu",
            "兔": "tu",
            "龙": "long",
            "蛇": "she",
            "马": "ma",
            "羊": "yang",
            "猴": "hou",
            "鸡": "ji",
            "狗": "gou",
            "猪": "zhu",
        }
        self.assertEqual(ANIMAL_CODES, expected)
        self.assertEqual(
            ANIMAL_LABELS,
            ("鼠", "牛", "虎", "兔", "龙", "蛇", "马", "羊", "猴", "鸡", "狗", "猪"),
        )
        self.assertEqual(ANIMAL_NAMES_BY_CODE["hou"], "猴")
        self.assertEqual(DEFAULT_ANIMAL, "鼠")
        self.assertEqual(
            ANIMAL_EMOJI,
            {
                "鼠": "🐭",
                "牛": "🐮",
                "虎": "🐯",
                "兔": "🐰",
                "龙": "🐉",
                "蛇": "🐍",
                "马": "🐎",
                "羊": "🐑",
                "猴": "🐵",
                "鸡": "🐔",
                "狗": "🐶",
                "猪": "🐷",
            },
        )
        # 设计要求扁平 12 项，不提供分组常量
        self.assertFalse(hasattr(params, "ANIMAL_GROUPS"))

    def test_send_modes_and_defaults_match_contract(self):
        self.assertEqual(
            SEND_MODE_OPTIONS,
            (
                {"value": "both", "label": "文字 + 海报"},
                {"value": "text", "label": "仅文字"},
                {"value": "image", "label": "仅海报"},
            ),
        )
        self.assertEqual(SEND_MODE_LABELS["both"], "文字 + 海报")
        self.assertEqual(SHOWAPI_HOST, "route.showapi.com")
        self.assertEqual(SHOWAPI_2219_PATH, "/2219-1")
        self.assertEqual(QUERY_DAILY_LIMIT_DEFAULT, 10)
        self.assertEqual(QUERY_DAILY_LIMIT_MIN, 0)
        self.assertEqual(QUERY_DAILY_LIMIT_MAX, 1000)
        self.assertEqual(GEN_STYLE_MODES, ("random", "rotate", "fixed"))
        self.assertEqual(DEFAULT_GEN_STYLE_MODE, "random")
        self.assertEqual(FETCH_MIN_INTERVAL_SECONDS, 1.0)
        self.assertEqual(RATE_LIMIT_BACKOFF_SECONDS, (5.0, 15.0, 45.0))
        self.assertEqual(RATE_LIMIT_MAX_RETRIES, 3)

    def test_default_gen_styles(self):
        self.assertEqual([item["name"] for item in DEFAULT_GEN_STYLES], ["十二生肖专属"])
        self.assertEqual(len(DEFAULT_GEN_STYLES), 1)
        self.assertTrue(DEFAULT_GEN_STYLES[0].get("enabled"))
        self.assertTrue(DEFAULT_GEN_STYLES[0].get("prompt"))


class ScheduleRulesTest(unittest.TestCase):
    def test_sections_for_regular_day(self):
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 12, 28)),
            ["day", "tomorrow"],
        )

    def test_sections_for_month_start(self):
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 12, 1)),
            ["day", "month"],
        )

    def test_no_week_rule_even_on_sunday(self):
        # 2026-12-20 为周日：生肖无周运，仍按日常规则走今日 + 明日
        self.assertEqual(date(2026, 12, 20).weekday(), 6)
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 12, 20)),
            ["day", "tomorrow"],
        )
        # 2026-03-01 为周日且月初：今日 + 本月，不带周运
        self.assertEqual(date(2026, 3, 1).weekday(), 6)
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 3, 1)),
            ["day", "month"],
        )

    def test_refresh_hours(self):
        self.assertEqual(schedule_rules.REFRESH_HOURS, tuple(range(0, 24, 2)))
        self.assertEqual(len(schedule_rules.REFRESH_HOURS), 12)

    def test_refresh_slot_boundaries_and_midnight(self):
        # 刷新点含 0 点：零点（含 00:00–00:59）归属当天 00:00，不回退前一日
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 24, 0, 0)), "2026-12-24T00:00"
        )
        self.assertEqual(
            schedule_rules.next_refresh_iso(datetime(2026, 12, 24, 0, 0)),
            "2026-12-24T02:00:00",
        )
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 24, 0, 30)), "2026-12-24T00:00"
        )
        self.assertEqual(
            schedule_rules.next_refresh_iso(datetime(2026, 12, 24, 0, 30)),
            "2026-12-24T02:00:00",
        )
        # 刷新点边界：01:59 仍属 00:00，02:00 切到新 slot
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 24, 1, 59)), "2026-12-24T00:00"
        )
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 24, 2, 0)), "2026-12-24T02:00"
        )
        self.assertEqual(
            schedule_rules.next_refresh_iso(datetime(2026, 12, 24, 2, 0)),
            "2026-12-24T04:00:00",
        )
        # 白天跨刷新点
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 24, 9, 15)), "2026-12-24T08:00"
        )
        self.assertEqual(
            schedule_rules.next_refresh_iso(datetime(2026, 12, 24, 9, 15)),
            "2026-12-24T10:00:00",
        )
        # 22:00 为当日最后一个刷新点，下一个刷新点为次日 00:00
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 24, 22, 0)), "2026-12-24T22:00"
        )
        self.assertEqual(
            schedule_rules.next_refresh_iso(datetime(2026, 12, 24, 22, 0)),
            "2026-12-25T00:00:00",
        )
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 24, 23, 59)), "2026-12-24T22:00"
        )
        self.assertEqual(
            schedule_rules.next_refresh_iso(datetime(2026, 12, 24, 23, 59)),
            "2026-12-25T00:00:00",
        )
        # 跨零点：次日 00:00 立即归属次日 00:00 slot
        self.assertEqual(
            schedule_rules.slot_key(datetime(2026, 12, 25, 0, 0)), "2026-12-25T00:00"
        )
        self.assertEqual(
            schedule_rules.current_refresh_slot(datetime(2026, 12, 25, 0, 0)),
            datetime(2026, 12, 25, 0, 0),
        )
        self.assertEqual(
            schedule_rules.next_refresh_at(datetime(2026, 12, 24, 23, 59)),
            datetime(2026, 12, 25, 0, 0),
        )


class ShowApiParseTest(unittest.TestCase):
    def test_parse_fixture_three_sections(self):
        raw = _fixture_body()
        data = sources.parse_showapi_2219_1(_response(), sx="shu")
        self.assertEqual(data.sx, "shu")
        self.assertEqual(data.date, "20261228")
        self.assertEqual(data.shenxiao, "子鼠")

        day = data.section("day")
        self.assertIsNotNone(day)
        self.assertEqual(day.time, "20261228")
        self.assertEqual(day.career_star, 3)
        self.assertEqual(day.money_star, 3)
        self.assertEqual(day.love_star, 2)
        self.assertEqual(day.career_txt, raw["day"]["career_txt"])
        self.assertEqual(day.money_txt, raw["day"]["money_txt"])
        self.assertEqual(day.love_txt, raw["day"]["love_txt"])
        self.assertEqual(day.lucky_color, "蓝色")
        self.assertEqual(day.lucky_num, "6")
        self.assertEqual(day.lucky_direction, "东北方向")
        self.assertEqual(day.lucky_jewelry, "黑曜石")
        self.assertEqual(day.lucky_noble, "属牛的人")

        tomorrow = data.section("tomorrow")
        self.assertIsNotNone(tomorrow)
        self.assertEqual(tomorrow.time, "20261229")
        self.assertEqual(tomorrow.career_star, 3)
        self.assertEqual(tomorrow.money_star, 3)
        self.assertEqual(tomorrow.love_star, 2)
        self.assertEqual(tomorrow.career_txt, raw["tomorrow"]["career_txt"])
        self.assertEqual(tomorrow.money_txt, raw["tomorrow"]["money_txt"])
        self.assertEqual(tomorrow.love_txt, raw["tomorrow"]["love_txt"])
        # 明日段无幸运项
        self.assertEqual(tomorrow.lucky_color, "")
        self.assertEqual(tomorrow.lucky_jewelry, "")

        month = data.section("month")
        self.assertIsNotNone(month)
        self.assertEqual(month.time, "202612")
        self.assertEqual(month.total_txt, raw["month"]["total_txt"])
        self.assertEqual(month.summary_txt, raw["month"]["summary_txt"])
        self.assertEqual(month.love_txt, raw["month"]["love_txt"])
        self.assertEqual(month.career_txt, raw["month"]["career_txt"])
        self.assertEqual(month.money_txt, raw["month"]["money_txt"])
        self.assertEqual(month.health_txt, raw["month"]["health_txt"])
        self.assertEqual(month.advice_txt, raw["month"]["advice_txt"])
        # 本月段无星级
        self.assertIsNone(month.career_star)
        self.assertIsNone(month.money_star)
        self.assertIsNone(month.love_star)

    def test_parse_does_not_depend_on_remark_or_fee_code(self):
        payload = _fixture_response()
        payload.pop("showapi_fee_num", None)
        payload["showapi_res_body"].pop("remark", None)
        data = sources.parse_showapi_2219_1(json.dumps(payload, ensure_ascii=False))
        self.assertEqual(data.section("day").career_star, 3)

    def test_roundtrip_to_dict_from_dict(self):
        data = _parse()
        restored = sources.ZodiacData.from_dict(data.to_dict())
        self.assertEqual(restored.sx, "shu")
        self.assertEqual(restored.date, "20261228")
        self.assertEqual(restored.shenxiao, "子鼠")
        self.assertEqual(restored.section("day").career_star, 3)
        self.assertEqual(restored.section("day").lucky_noble, "属牛的人")
        self.assertEqual(
            restored.section("month").total_txt, data.section("month").total_txt
        )
        self.assertIsNone(sources.ZodiacData.from_dict({}).section("day"))
        self.assertTrue(isinstance(sources.ZodiacData.from_dict("bad"), sources.ZodiacData))

    def test_parse_missing_sections(self):
        body = _fixture_body()
        body.pop("tomorrow")
        body.pop("month")
        data = _parse(body)
        self.assertIsNotNone(data.section("day"))
        self.assertIsNone(data.section("tomorrow"))
        self.assertIsNone(data.section("month"))

        body = _fixture_body()
        body.pop("day")
        data = _parse(body)
        self.assertIsNone(data.section("day"))
        self.assertIsNotNone(data.section("tomorrow"))
        self.assertIsNotNone(data.section("month"))

    def test_field_whitelist_per_section(self):
        body = _fixture_body()
        # 本月段无星级：即使上游多返回 star 字段也不解析、不报错
        body["month"]["career_star"] = 9
        body["month"]["lucky_color"] = "蓝色"
        # 明日段无幸运项
        body["tomorrow"]["lucky_color"] = "红色"
        # 今日段无本月字段
        body["day"]["total_txt"] = "不应出现"
        data = _parse(body)
        month = data.section("month")
        self.assertIsNone(month.career_star)
        self.assertEqual(month.lucky_color, "")
        self.assertEqual(data.section("tomorrow").lucky_color, "")
        self.assertEqual(data.section("day").total_txt, "")

    def test_invalid_sx_with_res_code_zero_is_failure(self):
        payload = {
            "showapi_res_code": 0,
            "showapi_res_error": "",
            "showapi_res_body": {"ret_code": -1, "remark": "输入生肖不正确"},
        }
        with self.assertRaises(sources.SourceRequestError) as ctx:
            sources.parse_showapi_2219_1(json.dumps(payload, ensure_ascii=False), sx="猴")
        self.assertIn("输入生肖不正确", str(ctx.exception))

    def test_missing_sx_res_code_minus_one_is_failure(self):
        payload = {
            "showapi_res_code": -1,
            "showapi_res_error": "must input sx field",
        }
        with self.assertRaises(sources.SourceRequestError) as ctx:
            sources.parse_showapi_2219_1(json.dumps(payload, ensure_ascii=False))
        self.assertIn("must input sx field", str(ctx.exception))

    def test_rate_limit_error_classification(self):
        payload = {
            "showapi_res_code": -1009,
            "showapi_res_error": "您的调用过于频繁!err-sub-code:member-limit",
            "showapi_fee_num": 0,
        }
        with self.assertRaises(sources.SourceRateLimitError):
            sources.parse_showapi_2219_1(json.dumps(payload, ensure_ascii=False))
        payload = {
            "showapi_res_code": -1,
            "showapi_res_error": "请求过于频繁，请稍后再试",
        }
        with self.assertRaises(sources.SourceRateLimitError):
            sources.parse_showapi_2219_1(json.dumps(payload, ensure_ascii=False))

    def test_auth_and_generic_request_errors(self):
        with self.assertRaises(sources.SourceAuthError) as ctx:
            sources.parse_showapi_2219_1(
                json.dumps({"showapi_res_code": -1003, "showapi_res_error": "appKey err"})
            )
        self.assertIn("appKey", str(ctx.exception))
        with self.assertRaises(sources.SourceRequestError) as ctx2:
            sources.parse_showapi_2219_1(
                json.dumps({"showapi_res_code": 1, "showapi_res_error": "server busy"})
            )
        self.assertIn("server busy", str(ctx2.exception))
        with self.assertRaises(sources.SourceRequestError):
            sources.parse_showapi_2219_1(_response({"ret_code": 1, "remark": "参数错误"}))

    def test_parse_rejects_non_json_and_bad_shape(self):
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_2219_1("not-json")
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_2219_1("[]")
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_2219_1(json.dumps({"showapi_res_code": 0}))

    def test_parse_star_out_of_range_or_invalid(self):
        for value in (0, 6, 9, "abc", True):
            body = _fixture_body()
            body["day"]["career_star"] = value
            with self.subTest(value=value):
                with self.assertRaises(sources.SourceParseError):
                    _parse(body)
        body = _fixture_body()
        body["tomorrow"]["love_star"] = 9
        with self.assertRaises(sources.SourceParseError):
            _parse(body)
        body = _fixture_body()
        body["day"]["money_star"] = "abc"
        with self.assertRaises(sources.SourceParseError):
            _parse(body)

    def test_parse_empty_payload(self):
        with self.assertRaises(sources.SourceEmptyError):
            _parse({"ret_code": 0, "sx": "shu", "date": "20261228"})
        with self.assertRaises(sources.SourceEmptyError):
            _parse({"ret_code": 0, "day": {}, "tomorrow": {}, "month": {}})

    def test_request_query_and_path(self):
        query = sources.build_request_query("secret-key", "hou")
        self.assertIn("appKey=secret-key", query)
        self.assertIn("sx=hou", query)
        self.assertIn("needTomorrow=1", query)
        self.assertIn("needMonth=1", query)
        path = sources.build_request_path("secret-key", "hou")
        self.assertTrue(path.startswith("/2219-1?"))
        self.assertIn("needMonth=1", path)
        query = sources.build_request_query(
            "k", "shu", need_tomorrow=False, need_month=False
        )
        self.assertIn("needTomorrow=0", query)
        self.assertIn("needMonth=0", query)

    def test_share_key_uses_fingerprint_not_plaintext(self):
        key = sources.share_key(date(2026, 12, 28), "shu", "secret-key", "2026-12-28T08:00")
        self.assertNotIn("secret-key", "".join(str(part) for part in key))
        self.assertEqual(key[0], "zodiac")
        self.assertEqual(key[1], "2026-12-28")
        self.assertEqual(key[2], "shu")
        self.assertEqual(key[4], "2026-12-28T08:00")
        other_key = sources.share_key(
            date(2026, 12, 28), "shu", "another-key", "2026-12-28T08:00"
        )
        self.assertNotEqual(key, other_key)
        other_slot = sources.share_key(
            date(2026, 12, 28), "shu", "secret-key", "2026-12-28T10:00"
        )
        self.assertNotEqual(key, other_slot)


class ZodiacFetchTest(unittest.TestCase):
    def setUp(self):
        sources.reset_fetch_state()

    def tearDown(self):
        sources.reset_fetch_state()

    def _patch_clock(self, clock):
        return (
            mock.patch.object(sources, "_monotonic", side_effect=clock.monotonic),
            mock.patch.object(sources, "_sleep", side_effect=clock.sleep),
        )

    def test_fetch_validates_inputs(self):
        with mock.patch.object(sources, "guarded_request") as request:
            with self.assertRaises(sources.SourceAuthError):
                sources.fetch_sx("", "shu")
            with self.assertRaises(sources.SourceRequestError):
                sources.fetch_sx("key", "unknown")
        self.assertEqual(request.call_count, 0)

    def test_fetch_rate_limit_backoff_then_success(self):
        clock = FakeClock()
        rate_limit = json.dumps(
            {
                "showapi_res_code": -1009,
                "showapi_res_error": "您的调用过于频繁!err-sub-code:member-limit",
                "showapi_fee_num": 0,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        good = _response().encode("utf-8")
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources,
                "guarded_request",
                side_effect=[(200, rate_limit), (200, rate_limit), (200, good)],
            ) as request,
        ):
            data = sources.fetch_sx(
                "key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0
            )
        self.assertEqual(request.call_count, 3)
        self.assertEqual(clock.sleeps, [5.0, 15.0])
        self.assertEqual(data.section("day").career_star, 3)

    def test_fetch_rate_limit_exhausted_raises(self):
        clock = FakeClock()
        rate_limit = json.dumps(
            {
                "showapi_res_code": -1009,
                "showapi_res_error": "您的调用过于频繁!err-sub-code:member-limit",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources, "guarded_request", return_value=(200, rate_limit)
            ) as request,
        ):
            with self.assertRaises(sources.SourceRateLimitError):
                sources.fetch_sx("key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0)
        # 首次 + 3 次退避重试 = 4 次调用，退避 5s / 15s / 45s
        self.assertEqual(request.call_count, 4)
        self.assertEqual(clock.sleeps, [5.0, 15.0, 45.0])

    def test_fetch_enforces_min_interval_between_requests(self):
        clock = FakeClock()
        good = _response().encode("utf-8")
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources, "guarded_request", return_value=(200, good)
            ) as request,
        ):
            first = sources.fetch_sx(
                "key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0
            )
            second = sources.fetch_sx(
                "key", "niu", now=datetime(2026, 12, 28, 9, 0), retries=0
            )
        self.assertEqual(request.call_count, 2)
        self.assertEqual(first.sx, "shu")
        self.assertEqual(second.sx, "shu")
        self.assertEqual(clock.sleeps, [FETCH_MIN_INTERVAL_SECONDS])

    def test_shared_cache_hits_and_slot_switch(self):
        clock = FakeClock()
        good = _response().encode("utf-8")
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources, "guarded_request", return_value=(200, good)
            ) as request,
        ):
            first = sources.fetch_sx(
                "key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0
            )
            second = sources.fetch_sx(
                "key", "shu", now=datetime(2026, 12, 28, 9, 30), retries=0
            )
            # 跨过 10:00 刷新点：同一天同生肖，但 slot 不同不得命中旧缓存
            third = sources.fetch_sx(
                "key", "shu", now=datetime(2026, 12, 28, 10, 0), retries=0
            )
        self.assertEqual(request.call_count, 2)
        self.assertIs(first, second)
        self.assertIsNot(first, third)

    def test_cacheable_failure_is_cached_and_cloned(self):
        good_clock = FakeClock()
        patches = self._patch_clock(good_clock)
        auth_error = json.dumps(
            {"showapi_res_code": -1003, "showapi_res_error": "appKey err"}
        ).encode("utf-8")
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources, "guarded_request", return_value=(200, auth_error)
            ) as request,
        ):
            with self.assertRaises(sources.SourceAuthError) as first:
                sources.fetch_sx("key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0)
            with self.assertRaises(sources.SourceAuthError) as second:
                sources.fetch_sx("key", "shu", now=datetime(2026, 12, 28, 9, 1), retries=0)
        self.assertEqual(request.call_count, 1)
        self.assertIsNot(first.exception, second.exception)
        self.assertIn("appKey", str(second.exception))

    def test_guard_failure_is_cached(self):
        clock = FakeClock()
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources, "guarded_request", side_effect=NetGuardError("non-public")
            ) as request,
        ):
            with self.assertRaises(sources.SourceGuardError):
                sources.fetch_sx("key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0)
            with self.assertRaises(sources.SourceGuardError):
                sources.fetch_sx("key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0)
        self.assertEqual(request.call_count, 1)

    def test_rate_limit_failure_is_not_cached(self):
        clock = FakeClock()
        rate_limit = json.dumps(
            {"showapi_res_code": -1009, "showapi_res_error": "调用过于频繁"}
        ).encode("utf-8")
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources, "guarded_request", return_value=(200, rate_limit)
            ) as request,
        ):
            for _ in range(2):
                with self.assertRaises(sources.SourceRateLimitError):
                    sources.fetch_sx(
                        "key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0
                    )
        # 每次 4 次调用（1 + 3 重试），频控不写失败缓存
        self.assertEqual(request.call_count, 8)

    def test_empty_failure_is_not_cached(self):
        clock = FakeClock()
        empty = _response({"ret_code": 0, "sx": "shu"}).encode("utf-8")
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(
                sources, "guarded_request", return_value=(200, empty)
            ) as request,
        ):
            for _ in range(2):
                with self.assertRaises(sources.SourceEmptyError):
                    sources.fetch_sx(
                        "key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0
                    )
        self.assertEqual(request.call_count, 2)

    def test_cacheable_failure_classification(self):
        self.assertFalse(sources._is_cacheable_failure(TimeoutError()))
        self.assertFalse(
            sources._is_cacheable_failure(sources.SourceRateLimitError("limit"))
        )
        self.assertFalse(sources._is_cacheable_failure(sources.SourceEmptyError("empty")))
        self.assertTrue(sources._is_cacheable_failure(sources.SourceAuthError("auth")))
        self.assertTrue(sources._is_cacheable_failure(sources.SourceParseError("parse")))
        self.assertTrue(sources._is_cacheable_failure(sources.SourceGuardError("guard")))

    def test_fetch_http_non_200_and_business_error(self):
        clock = FakeClock()
        patches = self._patch_clock(clock)
        with (
            patches[0],
            patches[1],
            mock.patch.object(sources, "guarded_request", return_value=(500, b"")),
        ):
            with self.assertRaises(sources.SourceRequestError) as ctx:
                sources.fetch_sx("key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0)
        self.assertIn("HTTP 500", str(ctx.exception))
        sources.reset_fetch_state()
        clock = FakeClock()
        patches = self._patch_clock(clock)
        busy = json.dumps(
            {"showapi_res_code": 1, "showapi_res_error": "server busy"}
        ).encode("utf-8")
        with (
            patches[0],
            patches[1],
            mock.patch.object(sources, "guarded_request", return_value=(200, busy)),
        ):
            with self.assertRaises(sources.SourceRequestError) as ctx2:
                sources.fetch_sx("key", "shu", now=datetime(2026, 12, 28, 9, 0), retries=0)
        self.assertIn("server busy", str(ctx2.exception))


def _expected_daily_text():
    body = _fixture_body()
    day = body["day"]
    tomorrow = body["tomorrow"]
    return "\n".join(
        [
            "🐭 鼠 · 运势（2026-12-28）",
            "",
            "【今日运势】",
            "事业指数：★★★☆☆",
            f"事业解读：{day['career_txt']}",
            "财运指数：★★★☆☆",
            f"财运解读：{day['money_txt']}",
            "感情指数：★★☆☆☆",
            f"感情解读：{day['love_txt']}",
            "幸运色：蓝色 ｜ 幸运数字：6 ｜ 幸运方位：东北方向",
            "开运饰品：黑曜石 ｜ 贵人属相：属牛的人",
            "",
            "【明日运势】",
            "事业指数：★★★☆☆",
            f"事业解读：{tomorrow['career_txt']}",
            "财运指数：★★★☆☆",
            f"财运解读：{tomorrow['money_txt']}",
            "感情指数：★★☆☆☆",
            f"感情解读：{tomorrow['love_txt']}",
            "",
            "数据来源：ShowAPI 生肖运势（2219-1） ｜ 数据时间：2026-12-28",
            "运势内容为娱乐参考，不做决策建议。",
        ]
    )


def _expected_month_text():
    body = _fixture_body()
    month = body["month"]
    return "\n".join(
        [
            "🐭 鼠 · 运势（2026-12-28）",
            "",
            "【今日运势】",
            "事业指数：★★★☆☆",
            f"事业解读：{body['day']['career_txt']}",
            "财运指数：★★★☆☆",
            f"财运解读：{body['day']['money_txt']}",
            "感情指数：★★☆☆☆",
            f"感情解读：{body['day']['love_txt']}",
            "幸运色：蓝色 ｜ 幸运数字：6 ｜ 幸运方位：东北方向",
            "开运饰品：黑曜石 ｜ 贵人属相：属牛的人",
            "",
            "【本月运势（2026年12月）】",
            f"总体趋势：{month['total_txt']}",
            f"感情运势：{month['love_txt']}",
            f"事业运势：{month['career_txt']}",
            f"财运运势：{month['money_txt']}",
            f"健康运势：{month['health_txt']}",
            f"本月建议：{month['advice_txt']}",
            "",
            "数据来源：ShowAPI 生肖运势（2219-1） ｜ 数据时间：2026-12-28",
            "运势内容为娱乐参考，不做决策建议。",
        ]
    )


def _expected_query_text():
    body = _fixture_body()
    day = body["day"]
    tomorrow = body["tomorrow"]
    month = body["month"]
    return "\n".join(
        [
            "🐭 鼠 · 运势（2026-12-28）",
            "",
            "【今日运势】",
            "事业指数：★★★☆☆",
            f"事业解读：{day['career_txt']}",
            "财运指数：★★★☆☆",
            f"财运解读：{day['money_txt']}",
            "感情指数：★★☆☆☆",
            f"感情解读：{day['love_txt']}",
            "幸运色：蓝色 ｜ 幸运数字：6 ｜ 幸运方位：东北方向",
            "开运饰品：黑曜石 ｜ 贵人属相：属牛的人",
            "",
            "【明日运势】",
            "事业指数：★★★☆☆",
            f"事业解读：{tomorrow['career_txt']}",
            "财运指数：★★★☆☆",
            f"财运解读：{tomorrow['money_txt']}",
            "感情指数：★★☆☆☆",
            f"感情解读：{tomorrow['love_txt']}",
            "",
            "【本月运势（2026年12月）】",
            f"总体趋势：{month['total_txt']}",
            f"感情运势：{month['love_txt']}",
            f"事业运势：{month['career_txt']}",
            f"财运运势：{month['money_txt']}",
            f"健康运势：{month['health_txt']}",
            f"本月建议：{month['advice_txt']}",
            "",
            "数据来源：ShowAPI 生肖运势（2219-1） ｜ 数据时间：2026-12-28",
            "运势内容为娱乐参考，不做决策建议。",
        ]
    )


class ZodiacContentTest(unittest.TestCase):
    def setUp(self):
        self.data = _parse()

    def test_regular_daily_text_matches_doc_verbatim(self):
        text = content.build_text("鼠", "2026-12-28", self.data, ["day", "tomorrow"])
        self.assertEqual(text, _expected_daily_text())
        self.assertEqual(len(text.replace("\n", "")), 746)
        self.assertNotIn("【本周运势】", text)
        self.assertNotIn("【本月运势", text)

    def test_month_start_text_matches_doc_verbatim(self):
        text = content.build_text("鼠", "2026-12-28", self.data, ["day", "month"])
        self.assertEqual(text, _expected_month_text())
        self.assertEqual(len(text.replace("\n", "")), 1021)
        self.assertNotIn("【明日运势】", text)

    def test_query_text_matches_doc_verbatim(self):
        text = content.build_query_text("鼠", "2026-12-28", self.data)
        self.assertEqual(text, _expected_query_text())
        self.assertEqual(len(text.replace("\n", "")), 1363)

    def test_summary_dedupes_when_same_as_total(self):
        month_text = content.build_text("鼠", "2026-12-28", self.data, ["month"])
        self.assertIn("总体趋势：", month_text)
        self.assertNotIn("本月总结：", month_text)
        # 两者不同时两条都输出，且「总体趋势」在前
        body = _fixture_body()
        body["month"]["summary_txt"] = "不同的本月总结"
        data = _parse(body)
        text = content.build_text("鼠", "2026-12-28", data, ["month"])
        self.assertIn("总体趋势：", text)
        self.assertIn("本月总结：不同的本月总结", text)
        self.assertLess(text.index("总体趋势："), text.index("本月总结："))
        # summary 为空时也不输出「本月总结」
        body = _fixture_body()
        body["month"]["summary_txt"] = ""
        text = content.build_text("鼠", "2026-12-28", _parse(body), ["month"])
        self.assertNotIn("本月总结：", text)

    def test_tomorrow_has_no_lucky_items(self):
        text = content.build_text("鼠", "2026-12-28", self.data, ["tomorrow"])
        self.assertIn("【明日运势】", text)
        self.assertNotIn("幸运色", text)
        self.assertNotIn("开运饰品", text)
        self.assertNotIn("贵人属相", text)

    def test_footer_lines(self):
        self.assertEqual(
            content.footer_lines(self.data),
            [
                "数据来源：ShowAPI 生肖运势（2219-1） ｜ 数据时间：2026-12-28",
                "运势内容为娱乐参考，不做决策建议。",
            ],
        )
        empty = sources.ZodiacData()
        self.assertEqual(
            content.footer_lines(empty),
            [
                "数据来源：ShowAPI 生肖运势（2219-1）",
                "运势内容为娱乐参考，不做决策建议。",
            ],
        )

    def test_missing_sections_are_omitted_without_placeholder(self):
        body = _fixture_body()
        body.pop("tomorrow")
        body.pop("month")
        data = _parse(body)
        text = content.build_text("鼠", "2026-12-28", data, ["day", "tomorrow"])
        self.assertEqual(
            text,
            "\n".join(
                [
                    "🐭 鼠 · 运势（2026-12-28）",
                    "",
                    "【今日运势】",
                    "事业指数：★★★☆☆",
                    f"事业解读：{body['day']['career_txt']}",
                    "财运指数：★★★☆☆",
                    f"财运解读：{body['day']['money_txt']}",
                    "感情指数：★★☆☆☆",
                    f"感情解读：{body['day']['love_txt']}",
                    "幸运色：蓝色 ｜ 幸运数字：6 ｜ 幸运方位：东北方向",
                    "开运饰品：黑曜石 ｜ 贵人属相：属牛的人",
                    "",
                    "数据来源：ShowAPI 生肖运势（2219-1） ｜ 数据时间：2026-12-28",
                    "运势内容为娱乐参考，不做决策建议。",
                ]
            ),
        )
        self.assertNotIn("【明日运势】", text)
        self.assertNotIn("【本月运势", text)
        query = content.build_query_text("鼠", "2026-12-28", data)
        self.assertNotIn("【明日运势】", query)
        self.assertNotIn("【本月运势", query)
        self.assertNotIn("None", query)

    def test_missing_day_still_builds_remaining_sections(self):
        body = _fixture_body()
        body.pop("day")
        data = _parse(body)
        text = content.build_query_text("鼠", "2026-12-28", data)
        self.assertNotIn("【今日运势】", text)
        self.assertIn("【明日运势】", text)
        self.assertIn("【本月运势（2026年12月）】", text)
        self.assertIn("运势（2026-12-28）", text)

    def test_missing_fields_do_not_leave_placeholders(self):
        month = sources.ZodiacSection(time="202612", total_txt="只有总体趋势")
        text = content.format_section(month, "month")
        self.assertEqual(text, ["【本月运势（2026年12月）】", "总体趋势：只有总体趋势"])
        day = sources.ZodiacSection(
            career_star=4, career_txt="事业解读", lucky_color="红色"
        )
        text = content.format_section(day, "day")
        self.assertEqual(
            text,
            ["【今日运势】", "事业指数：★★★★☆", "事业解读：事业解读", "幸运色：红色"],
        )

    def test_data_date_text(self):
        self.assertEqual(content.data_date_text(self.data), "2026-12-28")
        self.assertEqual(
            content.data_date_text(sources.ZodiacData(date="20261228")), "2026-12-28"
        )
        month_only = sources.ZodiacData(
            month=sources.ZodiacSection(time="202612", total_txt="x")
        )
        self.assertEqual(content.data_date_text(month_only), "2026-12")
        self.assertEqual(content.data_date_text(sources.ZodiacData()), "")

    def test_format_stars(self):
        self.assertEqual(content.format_stars(1), "★☆☆☆☆")
        self.assertEqual(content.format_stars(2), "★★☆☆☆")
        self.assertEqual(content.format_stars(5), "★★★★★")
        self.assertEqual(content.format_stars(0), "")
        self.assertEqual(content.format_stars(None), "")
        self.assertEqual(content.format_stars(True), "")
        self.assertEqual(content.format_stars("bad"), "")

    def test_title_uses_animal_emoji(self):
        data = sources.ZodiacData(
            day=sources.ZodiacSection(time="20261228", career_star=3, career_txt="x")
        )
        text = content.build_text("猴", "2026-12-28", data, ["day"])
        self.assertTrue(text.startswith("🐵 猴 · 运势（2026-12-28）\n\n【今日运势】"))
