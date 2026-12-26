import json
import unittest
from datetime import date, datetime
from unittest import mock

from astrbot_plugin_push_hub.hub.netguard import NetGuardError
from astrbot_plugin_push_hub.providers.horoscope import content, schedule_rules, sources
from astrbot_plugin_push_hub.providers.horoscope.params import (
    DEFAULT_GEN_STYLES,
    STAR_CODES,
    STAR_GROUPS,
    STAR_LABELS,
)


def _raw_body():
    day = {
        "time": "20261224",
        "lucky_num": "79",
        "grxz": "射手座",
        "love_star": 4,
        "money_star": 3,
        "summary_star": 4,
        "work_star": 3,
        "lucky_time": "02:00-04:00",
        "lucky_direction": "正北方",
        "work_txt": "今日事业解读",
        "love_txt": "今日爱情解读",
        "general_txt": "今日综合解读",
        "day_notice": "今日提醒",
        "lucky_color": "香槟金",
        "money_txt": "今日财运解读",
    }
    tomorrow = {
        "time": "20261225",
        "lucky_num": "8",
        "grxz": "水瓶座",
        "love_star": 3,
        "money_star": 4,
        "summary_star": 4,
        "work_star": 3,
        "lucky_time": "10:00-12:00",
        "lucky_direction": "东南方",
        "work_txt": "明日事业解读",
        "love_txt": "明日爱情解读",
        "general_txt": "明日综合解读",
        "day_notice": "明日提醒",
        "lucky_color": "海蓝色",
        "money_txt": "明日财运解读",
    }
    week = {
        "health_txt": "本周健康解读",
        "work_txt": "本周事业解读",
        "lucky_color": "金色",
        "day_notice": "本周日提醒",
        "week_notice": "本周提醒",
        "xrxz": "金牛座",
        "lucky_num": "41",
        "grxz": "射手座",
        "love_star": 3,
        "money_star": 4,
        "summary_star": 4,
        "work_star": 4,
        "time": "20261220-20261227",
        "lucky_day": "星期日",
        "general_txt": "本周综合解读",
        "love_txt": "本周爱情解读",
        "money_txt": "本周财运解读",
    }
    month = {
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
    }
    return {
        "ret_code": 0,
        "star": "shizi",
        "day": day,
        "tomorrow": tomorrow,
        "week": week,
        "month": month,
    }


def _sample_response(body=None):
    payload = {
        "showapi_res_error": "",
        "showapi_res_id": "test",
        "showapi_res_code": 0,
        "showapi_fee_num": 1,
        "showapi_res_body": body if body is not None else _raw_body(),
    }
    return json.dumps(payload, ensure_ascii=False)


class HoroscopeParamsTest(unittest.TestCase):
    def test_star_codes_match_contract(self):
        expected = {
            "白羊座": "baiyang",
            "金牛座": "jinniu",
            "双子座": "shuangzi",
            "巨蟹座": "juxie",
            "狮子座": "shizi",
            "处女座": "chunv",
            "天秤座": "tiancheng",
            "天蝎座": "tianxie",
            "射手座": "sheshou",
            "摩羯座": "mojie",
            "水瓶座": "shuiping",
            "双鱼座": "shuangyu",
        }
        self.assertEqual(STAR_CODES, expected)
        self.assertEqual(len(STAR_LABELS), 12)

    def test_star_groups_cover_all_without_duplicates(self):
        grouped = [item for items in STAR_GROUPS.values() for item in items]
        self.assertEqual(len(grouped), 12)
        self.assertEqual(set(grouped), set(STAR_LABELS))

    def test_default_gen_styles(self):
        names = [item["name"] for item in DEFAULT_GEN_STYLES]
        self.assertEqual(names, ["十二星座专属"])
        self.assertEqual(len(DEFAULT_GEN_STYLES), 1)
        self.assertTrue(DEFAULT_GEN_STYLES[0].get("enabled"))
        self.assertTrue(DEFAULT_GEN_STYLES[0].get("prompt"))


class ScheduleRulesTest(unittest.TestCase):
    def test_sections_for_regular_day(self):
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 12, 24)),
            ["day", "tomorrow"],
        )

    def test_sections_for_week_start_sunday(self):
        # 周起始日 = 周日（对齐上游 week.time 的起始日）
        self.assertEqual(date(2026, 12, 20).weekday(), 6)
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 12, 20)),
            ["day", "week"],
        )

    def test_sections_for_monday_is_regular_day(self):
        # 周一不再是周起始日：按日常规则走今日 + 明日
        self.assertEqual(date(2026, 12, 21).weekday(), 0)
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 12, 21)),
            ["day", "tomorrow"],
        )

    def test_sections_for_month_start(self):
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 12, 1)),
            ["day", "month"],
        )

    def test_sections_for_week_start_and_month_start(self):
        # 周日且月初：今日 + 本周 + 本月
        self.assertEqual(date(2026, 3, 1).weekday(), 6)
        self.assertEqual(
            schedule_rules.sections_for_date(date(2026, 3, 1)),
            ["day", "week", "month"],
        )

    def test_refresh_slot_and_next_refresh(self):
        before_one = datetime(2026, 12, 24, 0, 30)
        self.assertEqual(schedule_rules.slot_key(before_one), "2026-12-23T17:00")
        self.assertEqual(schedule_rules.next_refresh_iso(before_one), "2026-12-24T01:00:00")
        at_one = datetime(2026, 12, 24, 1, 0)
        self.assertEqual(schedule_rules.slot_key(at_one), "2026-12-24T01:00")
        self.assertEqual(schedule_rules.next_refresh_iso(at_one), "2026-12-24T07:00:00")
        morning = datetime(2026, 12, 24, 9, 15)
        self.assertEqual(schedule_rules.slot_key(morning), "2026-12-24T07:00")
        self.assertEqual(schedule_rules.next_refresh_iso(morning), "2026-12-24T17:00:00")
        evening = datetime(2026, 12, 24, 17, 0)
        self.assertEqual(schedule_rules.slot_key(evening), "2026-12-24T17:00")
        self.assertEqual(schedule_rules.next_refresh_iso(evening), "2026-12-25T01:00:00")
        late = datetime(2026, 12, 24, 23, 59)
        self.assertEqual(schedule_rules.next_refresh_iso(late), "2026-12-25T01:00:00")


class ShowApiParseTest(unittest.TestCase):
    def test_parse_four_sections(self):
        data = sources.parse_showapi_872_1(_sample_response(), star="shizi")
        self.assertEqual(data.star, "shizi")
        day = data.section("day")
        self.assertIsNotNone(day)
        self.assertEqual(day.summary_star, 4)
        self.assertEqual(day.love_star, 4)
        self.assertEqual(day.money_star, 3)
        self.assertEqual(day.work_star, 3)
        self.assertEqual(day.general_txt, "今日综合解读")
        self.assertEqual(day.day_notice, "今日提醒")
        self.assertEqual(day.grxz, "射手座")
        self.assertEqual(day.lucky_color, "香槟金")
        self.assertEqual(day.lucky_num, "79")
        self.assertEqual(day.lucky_direction, "正北方")
        self.assertEqual(day.lucky_time, "02:00-04:00")
        self.assertEqual(day.time, "20261224")
        tomorrow = data.section("tomorrow")
        self.assertIsNotNone(tomorrow)
        self.assertEqual(tomorrow.time, "20261225")
        week = data.section("week")
        self.assertIsNotNone(week)
        self.assertEqual(week.health_txt, "本周健康解读")
        self.assertEqual(week.xrxz, "金牛座")
        self.assertEqual(week.lucky_day, "星期日")
        self.assertEqual(week.week_notice, "本周提醒")
        self.assertEqual(week.time, "20261220-20261227")
        month = data.section("month")
        self.assertIsNotNone(month)
        self.assertEqual(month.month_advantage, "本月优势解读")
        self.assertEqual(month.month_weakness, "本月弱势解读")
        self.assertEqual(month.yfxz, "双鱼座")
        self.assertEqual(month.xrxz, "摩羯座")
        self.assertEqual(month.time, "202612")

    def test_roundtrip_to_dict_from_dict(self):
        data = sources.parse_showapi_872_1(_sample_response())
        restored = sources.HoroscopeData.from_dict(data.to_dict())
        self.assertEqual(restored.section("day").summary_star, 4)
        self.assertEqual(restored.section("week").health_txt, "本周健康解读")
        self.assertEqual(restored.section("month").yfxz, "双鱼座")
        self.assertIsNone(sources.HoroscopeData.from_dict({}).section("day"))

    def test_parse_rejects_non_json_and_bad_shape(self):
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_872_1("not-json")
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_872_1("[]")
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_872_1(json.dumps({"showapi_res_code": 0}))

    def test_parse_auth_error_from_res_code_and_ret_code(self):
        with self.assertRaises(sources.SourceAuthError) as ctx:
            sources.parse_showapi_872_1(
                json.dumps({"showapi_res_code": -1003, "showapi_res_error": "appKey err"})
            )
        self.assertIn("appKey", str(ctx.exception))
        body = {"ret_code": -1003, "remark": "appKey err"}
        with self.assertRaises(sources.SourceAuthError):
            sources.parse_showapi_872_1(_sample_response(body))

    def test_parse_business_error(self):
        with self.assertRaises(sources.SourceParseError) as ctx:
            sources.parse_showapi_872_1(
                json.dumps({"showapi_res_code": 1, "showapi_res_error": "server busy"})
            )
        self.assertIn("server busy", str(ctx.exception))
        body = {"ret_code": 1, "remark": "参数错误"}
        with self.assertRaises(sources.SourceParseError) as ctx2:
            sources.parse_showapi_872_1(_sample_response(body))
        self.assertIn("参数错误", str(ctx2.exception))

    def test_parse_empty_payload(self):
        with self.assertRaises(sources.SourceEmptyError):
            sources.parse_showapi_872_1(_sample_response({"ret_code": 0}))

    def test_parse_invalid_star_value(self):
        body = _raw_body()
        body["day"]["summary_star"] = 9
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_872_1(_sample_response(body))
        body = _raw_body()
        body["day"]["love_star"] = "abc"
        with self.assertRaises(sources.SourceParseError):
            sources.parse_showapi_872_1(_sample_response(body))

    def test_request_path_contains_required_params(self):
        path = sources.build_request_path("secret-key", "shizi")
        self.assertTrue(path.startswith("/872-1?"))
        self.assertIn("appKey=secret-key", path)
        self.assertIn("star=shizi", path)
        self.assertIn("needTomorrow=1", path)
        self.assertIn("needWeek=1", path)
        self.assertIn("needMonth=1", path)
        self.assertIn("needYear=0", path)

    def test_share_key_uses_fingerprint_not_plaintext(self):
        key = sources.share_key(
            date(2026, 12, 24), "shizi", "secret-key", "2026-12-24T07:00"
        )
        self.assertNotIn("secret-key", "".join(str(part) for part in key))
        self.assertEqual(key[0], "horoscope")
        self.assertEqual(key[2], "shizi")
        self.assertEqual(key[4], "2026-12-24T07:00")
        other = sources.share_key(
            date(2026, 12, 24), "shizi", "another-key", "2026-12-24T07:00"
        )
        self.assertNotEqual(key, other)
        other_slot = sources.share_key(
            date(2026, 12, 24), "shizi", "secret-key", "2026-12-24T17:00"
        )
        self.assertNotEqual(key, other_slot)

    def test_fetch_star_validates_inputs(self):
        with self.assertRaises(sources.SourceAuthError):
            sources.fetch_star("", "shizi")
        with self.assertRaises(sources.SourceRequestError):
            sources.fetch_star("k", "unknown")

    def test_fetch_guard_rejection_raises_guard_error(self):
        with mock.patch.object(
            sources, "guarded_request", side_effect=NetGuardError("non-public")
        ):
            with self.assertRaises(sources.SourceGuardError) as ctx:
                sources.fetch_star("k", "shizi", retries=0)
        self.assertIn("出网守卫拒绝", str(ctx.exception))

    def test_fetch_http_non_200_raises_request_error(self):
        with mock.patch.object(sources, "guarded_request", return_value=(500, b"")):
            with self.assertRaises(sources.SourceRequestError) as ctx:
                sources.fetch_star("k", "shizi", retries=0)
        self.assertIn("HTTP 500", str(ctx.exception))

    def test_fetch_business_error_code_raises_parse_error(self):
        body = json.dumps(
            {"showapi_res_code": 1, "showapi_res_error": "server busy"}
        ).encode("utf-8")
        with mock.patch.object(sources, "guarded_request", return_value=(200, body)):
            with self.assertRaises(sources.SourceParseError) as ctx:
                sources.fetch_star("k", "shizi", retries=0)
        self.assertIn("server busy", str(ctx.exception))

    def test_fetch_auth_error_code_raises_auth_error(self):
        body = json.dumps(
            {"showapi_res_code": -1003, "showapi_res_error": "appKey err"}
        ).encode("utf-8")
        with mock.patch.object(sources, "guarded_request", return_value=(200, body)):
            with self.assertRaises(sources.SourceAuthError) as ctx:
                sources.fetch_star("k", "shizi", retries=0)
        self.assertIn("appKey", str(ctx.exception))


class HoroscopeContentTest(unittest.TestCase):
    def setUp(self):
        self.data = sources.parse_showapi_872_1(_sample_response())

    def test_regular_push_text(self):
        text = content.build_text("狮子座", "2026-12-24", self.data, ["day", "tomorrow"])
        self.assertIn("狮子座 · 运势（2026-12-24）", text)
        self.assertIn("【今日运势】", text)
        self.assertIn("【明日运势】", text)
        self.assertNotIn("【本周运势】", text)
        self.assertNotIn("【本月运势】", text)
        self.assertIn("综合指数：★★★★☆", text)
        self.assertIn("爱情指数：★★★★☆", text)
        self.assertIn("事业指数：★★★☆☆", text)
        self.assertIn("财运指数：★★★☆☆", text)
        self.assertIn("提醒：今日提醒", text)
        self.assertIn("今日综合解读", text)
        self.assertIn("幸运色：香槟金", text)
        self.assertIn("幸运数字：79", text)
        self.assertIn("吉利方位：正北方", text)
        self.assertIn("吉时：02:00-04:00", text)
        self.assertIn("贵人星座：射手座", text)
        self.assertIn("数据来源：ShowAPI 星座运势（872-1）", text)
        self.assertIn("数据时间：2026-12-24", text)
        self.assertIn("运势内容为娱乐参考，不做决策建议。", text)

    def test_week_text_contains_extra_fields(self):
        text = content.build_text("狮子座", "2026-12-20", self.data, ["day", "week"])
        self.assertIn("【本周运势（2026-12-20 ~ 2026-12-27）】", text)
        self.assertIn("提醒：本周提醒", text)
        self.assertIn("健康运势：本周健康解读", text)
        self.assertIn("小人星座：金牛座", text)
        self.assertIn("幸运日期：星期日", text)
        self.assertNotIn("缘份星座", text)

    def test_month_text_contains_extra_fields(self):
        text = content.build_text("狮子座", "2026-12-01", self.data, ["day", "month"])
        self.assertIn("【本月运势（2026年12月）】", text)
        self.assertIn("提醒：本月提醒", text)
        self.assertIn("本月优势：本月优势解读", text)
        self.assertIn("本月弱势：本月弱势解读", text)
        self.assertIn("缘分星座：双鱼座", text)
        self.assertIn("小人星座：摩羯座", text)

    def test_query_text_contains_all_sections(self):
        text = content.build_query_text("狮子座", "2026-12-24", self.data)
        for label in ("今日运势", "明日运势", "本周运势", "本月运势"):
            self.assertIn(f"【{label}", text)
        self.assertIn("数据来源：ShowAPI 星座运势（872-1）", text)

    def test_data_date_text(self):
        self.assertEqual(content.data_date_text(self.data), "2026-12-24")
        partial = sources.HoroscopeData(star="x", week=self.data.section("week"))
        self.assertEqual(content.data_date_text(partial), "2026-12-20")
        self.assertEqual(content.data_date_text(sources.HoroscopeData()), "")

    def test_format_stars(self):
        self.assertEqual(content.format_stars(1), "★☆☆☆☆")
        self.assertEqual(content.format_stars(5), "★★★★★")
        self.assertEqual(content.format_stars(0), "")
        self.assertEqual(content.format_stars(None), "")
        self.assertEqual(content.format_stars("bad"), "")
