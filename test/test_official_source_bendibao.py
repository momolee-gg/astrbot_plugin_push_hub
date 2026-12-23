"""本地宝官方调价时间表来源测试（解析 / 发现 / 与预测·事件·近似周期集成，全部离线）。"""

import os
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from astrbot_plugin_push_hub.hub.provider import BuildContext
from astrbot_plugin_push_hub.providers.oil_price import OilPriceProvider, forecast, sources
from astrbot_plugin_push_hub.providers.oil_price.forecast import (
    _approx_cycle,
    compute_prediction,
    run_forecast,
)
from astrbot_plugin_push_hub.providers.oil_price.params import EVENT_OFFICIAL
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    SourceEmptyError,
    SourceParseError,
)

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "oil")


def _read(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


def _row(month_label, time_text, result_text=None):
    result_cell = (
        f"<td><a href='https://m.bendibao.com/show1.html'>{result_text}</a></td>"
        if result_text is not None
        else ""
    )
    return f"<tr><td>{month_label}</td><td>{time_text}</td>{result_cell}</tr>"


def _page(
    rows,
    *,
    title="2026年国内油价调整时间表一览（持续更新）- 深圳本地宝",
    heading="2026汽柴油价格调整时间表",
):
    return (
        f"<html><head><title>{title}</title></head><body><table>"
        f"<tr><td colspan='3'>{heading}</td></tr>"
        "<tr><td>月份</td><td>调价时间</td><td>调整结果</td></tr>"
        + "".join(rows)
        + "</table></body></html>"
    )


class FakeState:
    def __init__(self):
        self.data = {}

    def get(self, provider_id, key, default=None):
        return self.data.get((provider_id, key), default)

    def set(self, provider_id, key, value):
        self.data[(provider_id, key)] = value

    def delete(self, provider_id, key):
        self.data.pop((provider_id, key), None)


INDEX_HTML = (
    '<a href="http://m.bendibao.com/show1016588.html">'
    "2026年12月10日广东省成品油价格不作调整</a>"
)
ARTICLE_HTML = (
    '<a href="https://m.bendibao.com/show826697.html">'
    "2026年国内油价调整时间表一览（持续更新）</a>"
)
SCHEDULE_PATH = "/show826697.html"
FIXTURE = "bendibao_schedule_2026.html"


def _patched_pages(schedule_html=None):
    pages = {
        sources.BENDIBAO_INDEX_PATH: INDEX_HTML,
        "/show1016588.html": ARTICLE_HTML,
        SCHEDULE_PATH: schedule_html if schedule_html is not None else _read(FIXTURE),
    }
    calls = []

    def fake_get(host, path, **kwargs):
        calls.append((host, path))
        if path not in pages:
            raise AssertionError(f"unexpected fetch: {host}{path}")
        return pages[path]

    return fake_get, calls


class ScheduleParseFormatTest(unittest.TestCase):
    def test_three_result_formats(self):
        html = _page(
            [
                _row("一月份", "1月06日24时", "不作调整"),
                _row("一月份", "1月20日24时", "汽、柴油价格每吨均上调85元"),
                _row("二月份", "2月03日24时", "汽油每吨上调205元，柴油每吨上调105元"),
                _row("三月份", "3月09日24时", "汽、柴油价格每吨分别下调440元、425元"),
                _row("四月份", "4月07日24时", "汽油每吨下调60元，柴油每吨上调55元"),
                _row("五月份", "5月08日24时", "汽、柴油价格每吨均下调110元"),
            ]
        )
        rows = sources.parse_bendibao_schedule(html)
        by_effective = {row.effective_date: row for row in rows}
        self.assertEqual(len(rows), 6)
        expected = {
            date(2026, 1, 7): (0.0, 0.0),
            date(2026, 1, 21): (85.0, 85.0),
            date(2026, 2, 4): (205.0, 105.0),
            date(2026, 3, 10): (-440.0, -425.0),
            date(2026, 4, 8): (-60.0, 55.0),
            date(2026, 5, 9): (-110.0, -110.0),
        }
        for effective, (gas, diesel) in expected.items():
            with self.subTest(effective=effective):
                self.assertEqual(
                    (
                        by_effective[effective].gas_per_ton,
                        by_effective[effective].diesel_per_ton,
                    ),
                    (gas, diesel),
                )

    def test_effective_date_is_next_day_and_crosses_year(self):
        html = _page(
            [
                _row("十二月份", "12月31日24时", "汽、柴油价格每吨均上调50元"),
                _row("一月份", "1月01日24时", "不作调整"),
            ]
        )
        rows = sources.parse_bendibao_schedule(html)
        self.assertEqual(
            [row.effective_date for row in rows],
            [date(2027, 1, 1), date(2026, 1, 2)],
        )
        self.assertEqual(rows[0].gas_per_ton, 50.0)

    def test_pending_and_unparseable_rows_are_skipped(self):
        html = _page(
            [
                _row("一月份", "1月06日24时", "不作调整"),
                _row("一月份", "1月20日24时", None),
                _row("二月份", "2月03日24时", ""),
                _row("二月份", "2月24日24时", "—"),
                _row("三月份", "3月09日24时", "待定"),
                _row("三月份", "3月23日24时", "价格调整结果以发改委公告为准"),
                _row("四月份", "4月07日24时", "不作调整"),
                "<tr><td>备注</td><td>以上为示例</td><td>无</td></tr>",
            ]
        )
        rows = sources.parse_bendibao_schedule(html)
        self.assertEqual(
            [row.effective_date for row in rows],
            [date(2026, 4, 8), date(2026, 1, 7)],
        )

    def test_absurd_magnitude_is_skipped(self):
        html = _page(
            [
                _row("一月份", "1月06日24时", "汽、柴油价格每吨均上调5001元"),
                _row("一月份", "1月20日24时", "汽油每吨下调5000元，柴油每吨下调5000元"),
            ]
        )
        rows = sources.parse_bendibao_schedule(html)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].effective_date, date(2026, 1, 21))
        self.assertEqual(rows[0].gas_per_ton, -5000.0)
        self.assertEqual(rows[0].diesel_per_ton, -5000.0)

    def test_multiple_year_tables_and_page_title_year_fallback(self):
        html = (
            "<html><head><title>2026年国内油价调整时间表一览（持续更新）</title></head><body>"
            "<table>"
            "<tr><td colspan='3'>2025汽柴油价格调整时间表</td></tr>"
            "<tr><td>月份</td><td>调价时间</td><td>调整结果</td></tr>"
            + _row("十二月份", "12月31日24时", "汽、柴油价格每吨均上调30元")
            + "</table><table>"
            "<tr><td colspan='3'>汽柴油价格调整时间表</td></tr>"
            "<tr><td>月份</td><td>调价时间</td><td>调整结果</td></tr>"
            + _row("一月份", "1月06日24时", "不作调整")
            + "</table></body></html>"
        )
        rows = sources.parse_bendibao_schedule(html)
        self.assertEqual(
            [row.effective_date for row in rows],
            [date(2026, 1, 7), date(2026, 1, 1)],
        )
        self.assertEqual(rows[1].gas_per_ton, 30.0)

    def test_missing_table_or_rows_raises(self):
        with self.assertRaises(SourceParseError):
            sources.parse_bendibao_schedule("<html><body>空页面</body></html>")
        with self.assertRaises(SourceEmptyError):
            sources.parse_bendibao_schedule(_page([_row("一月份", "1月06日24时", None)]))
        no_year = (
            "<html><head><title>国内油价调整时间表</title></head><body><table>"
            "<tr><td>月份</td><td>调价时间</td><td>调整结果</td></tr>"
            + _row("一月份", "1月06日24时", "不作调整")
            + "</table></body></html>"
        )
        with self.assertRaises(SourceParseError):
            sources.parse_bendibao_schedule(no_year)


class ScheduleDiscoveryTest(unittest.TestCase):
    def test_parse_schedule_links_prefers_current_year(self):
        html = (
            '<a href="http://m.bendibao.com/show826697_2.html">'
            "2025年国内油价调整时间表一览</a>"
            '<a href="https://m.bendibao.com/show826697.html">'
            "2026年国内油价调整时间表一览（持续更新）</a>"
            '<a href="http://m.bendibao.com/show999999.html">'
            "2027年国内油价调整时间表一览</a>"
            '<a href="http://m.bendibao.com/show826697.html">'
            "2026年国内油价调整时间表一览（持续更新）</a>"
            '<a href="https://evil.example.com/show1.html">'
            "2026年国内油价调整时间表</a>"
            '<a href="https://m.bendibao.com/show912592.html">'
            "2026年深圳油价调整日历表（每期更新）</a>"
        )
        # 当前年份优先，其次按年份倒序；分页链接 show826697_2.html 不匹配 show\d+.html 被排除
        self.assertEqual(
            sources.parse_bendibao_schedule_links(html, current_year=2026),
            [
                "https://m.bendibao.com/show826697.html",
                "https://m.bendibao.com/show999999.html",
            ],
        )
        self.assertEqual(
            sources.parse_bendibao_schedule_links(html, current_year=2027),
            [
                "https://m.bendibao.com/show999999.html",
                "https://m.bendibao.com/show826697.html",
            ],
        )
        # 2025 年份链接是分页链接（_2），不进入候选
        self.assertEqual(
            sources.parse_bendibao_schedule_links(html, current_year=2025),
            [
                "https://m.bendibao.com/show999999.html",
                "https://m.bendibao.com/show826697.html",
            ],
        )
        self.assertEqual(sources.parse_bendibao_schedule_links("", current_year=2026), [])
        self.assertEqual(
            sources.parse_bendibao_schedule_links("<html>无链接</html>", current_year=2026),
            [],
        )

    def test_discover_schedule_from_index_direct_link(self):
        index = (
            '<a href="https://m.bendibao.com/show826697.html">'
            "2026年国内油价调整时间表一览（持续更新）</a>"
        )
        with mock.patch.object(sources, "_http_get", return_value=index) as get:
            url = sources.discover_bendibao_schedule_url(current_year=2026)
        self.assertEqual(url, "https://m.bendibao.com/show826697.html")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[1], sources.BENDIBAO_INDEX_PATH)

    def test_discover_schedule_follows_latest_article(self):
        fake_get, _calls = _patched_pages()
        with mock.patch.object(sources, "_http_get", side_effect=fake_get) as get:
            url = sources.discover_bendibao_schedule_url(current_year=2026)
        self.assertEqual(url, "https://m.bendibao.com/show826697.html")
        self.assertEqual(
            [call.args[1] for call in get.call_args_list],
            [sources.BENDIBAO_INDEX_PATH, "/show1016588.html"],
        )

    def test_discover_schedule_not_found_warns_and_returns_none(self):
        with (
            mock.patch.object(sources, "_http_get", return_value="<html>无链接</html>"),
            mock.patch("astrbot_plugin_push_hub.providers.oil_price.sources.logger") as log,
        ):
            url = sources.discover_bendibao_schedule_url(current_year=2026)
        self.assertIsNone(url)
        self.assertTrue(log.warning.called)

    def test_discover_schedule_falls_back_to_latest_year_with_warning(self):
        index = (
            '<a href="https://m.bendibao.com/show826697.html">'
            "2026年国内油价调整时间表一览（持续更新）</a>"
            '<a href="https://m.bendibao.com/show826698.html">'
            "2025年国内油价调整时间表一览</a>"
        )
        with (
            mock.patch.object(sources, "_http_get", return_value=index),
            mock.patch("astrbot_plugin_push_hub.providers.oil_price.sources.logger") as log,
        ):
            url = sources.discover_bendibao_schedule_url(current_year=2027)
        self.assertEqual(url, "https://m.bendibao.com/show826697.html")
        self.assertTrue(log.warning.called)

    def test_fetch_official_adjustments_through_discovery(self):
        fake_get, calls = _patched_pages()
        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            rows = sources.fetch_official_adjustments()
        self.assertEqual(len(rows), 24)
        self.assertEqual(
            [path for _host, path in calls],
            [sources.BENDIBAO_INDEX_PATH, "/show1016588.html", SCHEDULE_PATH],
        )
        self.assertEqual(rows[1].effective_date, date(2026, 11, 27))
        self.assertEqual(rows[1].gas_per_ton, -440.0)
        self.assertEqual(rows[1].diesel_per_ton, -425.0)

    def test_fetch_official_adjustments_discovery_failure_raises_empty(self):
        with mock.patch.object(
            sources, "discover_bendibao_schedule_url", return_value=None
        ):
            with self.assertRaises(SourceEmptyError):
                sources.fetch_official_adjustments()


class OfficialSourceIntegrationTest(unittest.IsolatedAsyncioTestCase):
    """新来源下：官方档 / 明天生效事件 / 近似窗口日 / 跳过机构抓取仍成立。"""

    def _fixture_records(self):
        return sources.parse_bendibao_schedule(_read(FIXTURE))

    def test_official_tier_from_fixture_records(self):
        records = self._fixture_records()
        # 2026-11-26 当天，时间表显示 11月26日24时 下调440/425 → 11-27 生效
        pred = compute_prediction(
            today=date(2026, 11, 26),
            now=datetime(2026, 11, 26, 18, 30),
            official_records=records,
        )
        self.assertEqual(pred.tier, "official")
        self.assertEqual(pred.source, "official")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, 440.0)
        self.assertEqual(pred.window_date, date(2026, 11, 26))
        self.assertIsNotNone(pred.workday_n)

    def test_approx_cycle_from_fixture_records(self):
        records = self._fixture_records()
        window, workday_n = _approx_cycle(records, date(2026, 12, 20))
        previous = date(2026, 12, 11)
        expected_window = forecast._add_workdays(
            previous, forecast.CYCLE_WORKDAYS
        ) - timedelta(days=1)
        self.assertEqual(window, expected_window)
        self.assertEqual(
            workday_n, forecast._workdays_inclusive(previous, date(2026, 12, 20))
        )
        self.assertIsNotNone(window)
        self.assertGreater(window, date(2026, 12, 20))

    async def test_poll_events_tomorrow_effective_from_schedule_page(self):
        provider = OilPriceProvider()
        state = FakeState()
        ctx = BuildContext(params={}, date="2026-11-26", state=state)
        fake_get, _calls = _patched_pages()
        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            events = await provider.poll_events(ctx)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.name, EVENT_OFFICIAL)
        self.assertEqual(event.content_key, "oil:official:2026-11-26")
        self.assertEqual(
            event.payload,
            {
                "window_date": "2026-11-26",
                "effective_date": "2026-11-27",
                "gas_per_ton": -440.0,
                "diesel_per_ton": -425.0,
            },
        )
        self.assertIn(("oil_price", "official_cache:2026-11-26"), state.data)

        # 12月10日 24时「不作调整」→ 12-11 生效，同样触发事件
        provider2 = OilPriceProvider()
        state2 = FakeState()
        ctx2 = BuildContext(params={}, date="2026-12-10", state=state2)
        with mock.patch.object(sources, "_http_get", side_effect=_patched_pages()[0]):
            events2 = await provider2.poll_events(ctx2)
        self.assertEqual(len(events2), 1)
        self.assertEqual(events2[0].content_key, "oil:official:2026-12-10")
        self.assertEqual(events2[0].payload["effective_date"], "2026-12-11")
        self.assertEqual(events2[0].payload["gas_per_ton"], 0.0)

    async def test_poll_events_not_landed_from_schedule_page(self):
        provider = OilPriceProvider()
        state = FakeState()
        ctx = BuildContext(params={}, date="2026-12-18", state=state)
        with mock.patch.object(sources, "_http_get", side_effect=_patched_pages()[0]):
            events = await provider.poll_events(ctx)
        self.assertEqual(events, [])

    async def test_run_forecast_official_hit_skips_institution_fetch(self):
        fake_get, calls = _patched_pages()
        with (
            mock.patch.object(sources, "_http_get", side_effect=fake_get),
            mock.patch.object(
                sources,
                "discover_bendibao_url",
                side_effect=AssertionError("official landed must skip institution fetch"),
            ),
            mock.patch.object(
                sources,
                "fetch_sci99_refined_oil",
                side_effect=AssertionError("official landed must skip institution fetch"),
            ),
            mock.patch.object(
                sources,
                "fetch_jlc_chengpy",
                side_effect=AssertionError("official landed must skip institution fetch"),
            ),
        ):
            pred, prices = await run_forecast(
                config={"app_key": ""},
                province="江苏",
                now=datetime(2026, 11, 26, 18, 30),
            )
        self.assertIsNone(prices)
        self.assertEqual(pred.tier, "official")
        self.assertEqual(pred.source, "official")
        self.assertEqual(pred.direction, "down")
        self.assertEqual(pred.per_ton, 440.0)
        self.assertEqual(pred.window_date, date(2026, 11, 26))
        self.assertEqual(
            [path for _host, path in calls],
            [sources.BENDIBAO_INDEX_PATH, "/show1016588.html", SCHEDULE_PATH],
        )


if __name__ == "__main__":
    unittest.main()
