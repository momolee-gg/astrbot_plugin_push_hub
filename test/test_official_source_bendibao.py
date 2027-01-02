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
    OfficialAdjustment,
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
NDRC_EMPTY_LIST_HTML = "<html><body><ul></ul></body></html>"

# 国家发改委新闻发布列表页最小夹具：4 条油价公告（只取最近 3 条）+ 2 条非油价新闻
NDRC_LIST_HTML = (
    "<html><body><ul>"
    '<li><a href="./202612/t20261224_1410806.html" target="_blank" '
    'title="2026年12月24日国内成品油价格调整">2026年12月24日国内成品油价格调整</a>'
    "<span>2026/12/24</span></li>"
    '<li><a href="./202612/t20261210_1410001.html" target="_blank" '
    'title="2026年12月10日国内成品油价格不作调整">2026年12月10日国内成品油价格不作调整</a>'
    "<span>2026/12/10</span></li>"
    '<li><a href="./202611/t20261126_1409001.html" target="_blank" '
    'title="2026年11月26日国内成品油价格调整">2026年11月26日国内成品油价格调整</a>'
    "<span>2026/11/26</span></li>"
    '<li><a href="./202611/t20261112_1408001.html" target="_blank" '
    'title="2026年11月12日国内成品油价格调整">2026年11月12日国内成品油价格调整</a>'
    "<span>2026/11/12</span></li>"
    '<li><a href="./202612/t20261225_1410999.html" target="_blank" '
    'title="国家发展改革委关于完善成品油价格形成机制的通知">通知</a>'
    "<span>2026/12/25</span></li>"
    '<li><a href="./202612/t20261226_1411000.html" target="_blank" '
    'title="2026年12月26日国内油价调整趋势预测">预测</a>'
    "<span>2026/12/26</span></li>"
    "</ul></body></html>"
)
NDRC_DOWN_DETAIL_HTML = (
    "<html><head>"
    "<title>【2026年12月24日国内成品油价格调整】-国家发展和改革委员会 </title>"
    '<meta name="ArticleTitle" content="2026年12月24日国内成品油价格调整"/>'
    '<meta name="PubDate" content="2026-12-24 14:52:19"/>'
    '<meta name="ContentSource" content="价格司"/>'
    "</head><body>"
    "<p>根据国际市场油价变化情况，自12月24日24时起，国内汽、柴油（标准品）价格每吨"
    "分别下调275元、270元。</p></body></html>"
)
NDRC_NO_ADJUST_DETAIL_HTML = (
    "<html><head>"
    "<title>【2026年12月10日国内成品油价格不作调整】-国家发展和改革委员会 </title>"
    '<meta name="ArticleTitle" content="2026年12月10日国内成品油价格不作调整"/>'
    "</head><body>"
    "<p>根据国际市场油价变化情况，自12月10日24时起，本次调价国内成品油价格不作调整。</p>"
    "</body></html>"
)
NDRC_THIRD_DETAIL_HTML = (
    "<html><head>"
    "<title>【2026年11月26日国内成品油价格调整】-国家发展和改革委员会 </title>"
    "</head><body>"
    "<p>自11月26日24时起，国内汽、柴油（标准品）价格每吨分别上调100元、95元。</p>"
    "</body></html>"
)
NDRC_CROSS_YEAR_DETAIL_HTML = (
    "<html><head>"
    "<title>【2026年12月31日国内成品油价格调整】-国家发展和改革委员会 </title>"
    "</head><body>"
    "<p>自12月31日24时起，国内汽、柴油（标准品）价格每吨均上调85元。</p>"
    "</body></html>"
)
NDRC_NON_OIL_DETAIL_HTML = (
    "<html><head><title>【国家发展改革委关于完善成品油价格形成机制的通知】"
    "-国家发展和改革委员会 </title></head><body>"
    "<p>自12月24日24时起，国内汽、柴油（标准品）价格每吨分别下调275元、270元。</p>"
    "</body></html>"
)

# 本地宝调价文章最小 HTML 夹具（对应线上 12-24 下调 / 12-10 不作调整两篇）
ADJUSTMENT_ARTICLES = {
    "/show1017092.html": (
        "<html><head><title>2026年12月24日24时起广东省成品油价格下调 - 深圳本地宝"
        "</title></head><body>"
        "<p>国家发展改革委决定自2026年12月24日24时起下调国内成品油价格，"
        "即在现行价格的基础上，我省汽、柴油价格每吨分别下调275元和270元。</p>"
        "<h2>广东省汽、柴油最高销售价格表（自2026年12月24日24时起执行）</h2>"
        "<table><tr><td>92号汽油</td><td>7.50</td></tr></table>"
        "</body></html>"
    ),
    "/show1016588.html": (
        "<html><head><title>2026年12月10日广东省成品油价格不作调整 - 深圳本地宝"
        "</title></head><body>"
        "<p>自2026年12月10日24时起，本轮成品油调价窗口开启。本次汽、柴油价格"
        "不作调整，未调金额纳入下次调价时累加或冲抵。</p>"
        "<h2>广东省汽、柴油最高销售价格表（自2026年11月26日24时起执行）</h2>"
        "<table><tr><td>92号汽油</td><td>7.60</td></tr></table>"
        "</body></html>"
    ),
}


def _patched_pages(schedule_html=None):
    pages = {
        sources.NDRC_LIST_PATH: NDRC_EMPTY_LIST_HTML,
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
            rows = sources.fetch_official_adjustments(today=date(2026, 12, 31))
        self.assertEqual(len(rows), 24)
        self.assertEqual(
            [path for _host, path in calls],
            [
                sources.NDRC_LIST_PATH,
                sources.BENDIBAO_INDEX_PATH,
                "/show1016588.html",
                SCHEDULE_PATH,
            ],
        )
        self.assertEqual(rows[1].effective_date, date(2026, 11, 27))
        self.assertEqual(rows[1].gas_per_ton, -440.0)
        self.assertEqual(rows[1].diesel_per_ton, -425.0)

    def test_fetch_official_adjustments_all_sources_empty_raises_empty(self):
        with (
            mock.patch.object(sources, "fetch_ndrc_oil_price_adjustments", return_value=[]),
            mock.patch.object(sources, "discover_bendibao_schedule_url", return_value=None),
            mock.patch.object(
                sources, "fetch_bendibao_adjustment_articles", return_value=[]
            ),
        ):
            with self.assertRaises(SourceEmptyError):
                sources.fetch_official_adjustments(today=date(2026, 12, 31))


class ScheduleLinkNoYearTest(unittest.TestCase):
    def test_no_year_anchor_discovered_as_current_year(self):
        html = (
            '<a href="https://m.bendibao.com/show826697.html">'
            "国内油价调整时间表一览（持续更新）</a>"
        )
        self.assertEqual(
            sources.parse_bendibao_schedule_links(html, current_year=2026),
            ["https://m.bendibao.com/show826697.html"],
        )
        with (
            mock.patch.object(sources, "_http_get", return_value=html),
            mock.patch("astrbot_plugin_push_hub.providers.oil_price.sources.logger") as log,
        ):
            url = sources.discover_bendibao_schedule_url(current_year=2026)
        self.assertEqual(url, "https://m.bendibao.com/show826697.html")
        self.assertFalse(log.warning.called)

    def test_year_priority_still_wins_over_no_year(self):
        html = (
            '<a href="https://m.bendibao.com/show1.html">'
            "国内油价调整时间表一览（持续更新）</a>"
            '<a href="https://m.bendibao.com/show2.html">'
            "2025年国内油价调整时间表一览</a>"
            '<a href="https://m.bendibao.com/show3.html">'
            "2026年国内油价调整时间表一览</a>"
            '<a href="https://m.bendibao.com/show4.html">'
            "2024年国内油价调整时间表一览</a>"
        )
        self.assertEqual(
            sources.parse_bendibao_schedule_links(html, current_year=2026),
            [
                "https://m.bendibao.com/show3.html",
                "https://m.bendibao.com/show2.html",
                "https://m.bendibao.com/show4.html",
                "https://m.bendibao.com/show1.html",
            ],
        )


class AdjustmentArticleParseTest(unittest.TestCase):
    def test_down_adjustment_article_parsed(self):
        record = sources.parse_bendibao_adjustment_article(
            ADJUSTMENT_ARTICLES["/show1017092.html"]
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.effective_date, date(2026, 12, 25))
        self.assertEqual(record.gas_per_ton, -275.0)
        self.assertEqual(record.diesel_per_ton, -270.0)

    def test_no_adjustment_article_uses_body_date_not_price_table(self):
        record = sources.parse_bendibao_adjustment_article(
            ADJUSTMENT_ARTICLES["/show1016588.html"]
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.effective_date, date(2026, 12, 11))
        self.assertEqual((record.gas_per_ton, record.diesel_per_ton), (0.0, 0.0))

    def test_non_adjustment_articles_return_none(self):
        prediction = (
            "<html><head><title>2026年12月24日国内油价调整趋势预测 - 深圳本地宝"
            "</title></head><body>"
            "<p>预计汽、柴油价格每吨分别下调275元和270元。</p></body></html>"
        )
        news = (
            "<html><head><title>国际油价大幅下调</title></head><body>"
            "<p>国家发展改革委决定自2026年12月24日24时起下调国内成品油价格。</p>"
            "</body></html>"
        )
        self.assertIsNone(sources.parse_bendibao_adjustment_article(prediction))
        self.assertIsNone(sources.parse_bendibao_adjustment_article(news))
        self.assertIsNone(sources.parse_bendibao_adjustment_article(""))

    def test_over_limit_magnitude_rejected(self):
        html = (
            "<html><head><title>2026年12月24日24时起广东省成品油价格上调"
            "</title></head><body>"
            "<p>国家发展改革委决定自2026年12月24日24时起上调国内成品油价格，"
            "我省汽、柴油价格每吨分别上调6000元和5000元。</p></body></html>"
        )
        self.assertIsNone(sources.parse_bendibao_adjustment_article(html))

    def test_missing_effective_date_returns_none(self):
        html = (
            "<html><head><title>广东省成品油价格下调</title></head><body>"
            "<p>我省汽、柴油价格每吨分别下调275元和270元。</p></body></html>"
        )
        self.assertIsNone(sources.parse_bendibao_adjustment_article(html))

    def test_separate_and_same_magnitude_formats(self):
        separate = (
            "<html><head><title>2026年12月24日24时起广东省成品油价格上调"
            "</title></head><body>"
            "<p>国家发展改革委决定自2026年12月24日24时起上调国内成品油价格，"
            "汽油每吨上调205元，柴油每吨上调105元。</p></body></html>"
        )
        record = sources.parse_bendibao_adjustment_article(separate)
        self.assertIsNotNone(record)
        self.assertEqual((record.gas_per_ton, record.diesel_per_ton), (205.0, 105.0))
        same = (
            "<html><head><title>2026年12月24日24时起广东省成品油价格上调"
            "</title></head><body>"
            "<p>国家发展改革委决定自2026年12月24日24时起上调国内成品油价格，"
            "我省汽、柴油价格每吨均上调85元。</p></body></html>"
        )
        record = sources.parse_bendibao_adjustment_article(same)
        self.assertIsNotNone(record)
        self.assertEqual((record.gas_per_ton, record.diesel_per_ton), (85.0, 85.0))


def _fallback_pages(schedule_html):
    index = (
        '<a href="https://m.bendibao.com/show1017092.html">'
        "2026年12月24日24时起广东省成品油价格下调</a>"
        '<a href="https://m.bendibao.com/show1016588.html">'
        "2026年12月10日广东省成品油价格不作调整</a>"
        '<a href="https://m.bendibao.com/show826697.html">'
        "2026年国内油价调整时间表一览（持续更新）</a>"
    )
    pages = {
        sources.NDRC_LIST_PATH: NDRC_EMPTY_LIST_HTML,
        sources.BENDIBAO_INDEX_PATH: index,
        SCHEDULE_PATH: schedule_html,
        **ADJUSTMENT_ARTICLES,
    }
    calls = []

    def fake_get(host, path, **kwargs):
        calls.append((host, path))
        if path not in pages:
            raise AssertionError(f"unexpected fetch: {host}{path}")
        return pages[path]

    return fake_get, calls


class OfficialAdjustmentFallbackTest(unittest.TestCase):
    def test_fetch_falls_back_when_schedule_missing_current_year(self):
        schedule_2027 = _page(
            [_row("一月份", "1月06日24时", "汽、柴油价格每吨均上调50元")],
            title="2027年国内油价调整时间表一览（持续更新）- 深圳本地宝",
            heading="2027汽柴油价格调整时间表",
        )
        fake_get, calls = _fallback_pages(schedule_2027)
        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            rows = sources.fetch_official_adjustments(today=date(2026, 12, 31))
        self.assertEqual(
            [row.effective_date for row in rows],
            [date(2027, 1, 7), date(2026, 12, 25), date(2026, 12, 11)],
        )
        by_date = {row.effective_date: row for row in rows}
        self.assertEqual(
            (
                by_date[date(2027, 1, 7)].gas_per_ton,
                by_date[date(2027, 1, 7)].diesel_per_ton,
            ),
            (50.0, 50.0),
        )
        self.assertEqual(
            (
                by_date[date(2026, 12, 25)].gas_per_ton,
                by_date[date(2026, 12, 25)].diesel_per_ton,
            ),
            (-275.0, -270.0),
        )
        self.assertEqual(
            (
                by_date[date(2026, 12, 11)].gas_per_ton,
                by_date[date(2026, 12, 11)].diesel_per_ton,
            ),
            (0.0, 0.0),
        )
        paths = [path for _host, path in calls]
        self.assertIn("/show1017092.html", paths)
        self.assertIn("/show1016588.html", paths)

    def test_fetch_falls_back_when_schedule_empty(self):
        empty_schedule = _page([_row("一月份", "1月06日24时", None)])
        fake_get, _calls = _fallback_pages(empty_schedule)
        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            rows = sources.fetch_official_adjustments(today=date(2026, 12, 31))
        self.assertEqual(
            [row.effective_date for row in rows],
            [date(2026, 12, 25), date(2026, 12, 11)],
        )

    def test_fetch_falls_back_when_schedule_link_missing(self):
        index = (
            '<a href="https://m.bendibao.com/show1017092.html">'
            "2026年12月24日24时起广东省成品油价格下调</a>"
            '<a href="https://m.bendibao.com/show1016588.html">'
            "2026年12月10日广东省成品油价格不作调整</a>"
        )
        pages = {
            sources.NDRC_LIST_PATH: NDRC_EMPTY_LIST_HTML,
            sources.BENDIBAO_INDEX_PATH: index,
            **ADJUSTMENT_ARTICLES,
        }

        def fake_get(host, path, **kwargs):
            if path not in pages:
                raise AssertionError(f"unexpected fetch: {host}{path}")
            return pages[path]

        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            rows = sources.fetch_official_adjustments(today=date(2026, 12, 31))
        self.assertEqual(
            [row.effective_date for row in rows],
            [date(2026, 12, 25), date(2026, 12, 11)],
        )

    def test_fetch_skips_fallback_when_current_year_present(self):
        fake_get, calls = _patched_pages()
        with (
            mock.patch.object(sources, "_http_get", side_effect=fake_get),
            mock.patch.object(
                sources,
                "fetch_bendibao_adjustment_articles",
                side_effect=AssertionError("current year present must skip fallback"),
            ),
        ):
            rows = sources.fetch_official_adjustments(today=date(2026, 12, 31))
        self.assertEqual(len(rows), 24)
        self.assertEqual(
            [path for _host, path in calls],
            [
                sources.NDRC_LIST_PATH,
                sources.BENDIBAO_INDEX_PATH,
                "/show1016588.html",
                SCHEDULE_PATH,
            ],
        )

    def test_merge_prefers_schedule_records_on_same_effective_date(self):
        primary = [
            OfficialAdjustment(date(2026, 12, 25), -275.0, -270.0),
            OfficialAdjustment(date(2026, 12, 11), 0.0, 0.0),
        ]
        secondary = [
            OfficialAdjustment(date(2026, 12, 25), -1.0, -1.0),
            OfficialAdjustment(date(2026, 12, 26), 10.0, 10.0),
        ]
        merged = sources._merge_official_adjustments(primary, secondary)
        self.assertEqual(
            [row.effective_date for row in merged],
            [date(2026, 12, 26), date(2026, 12, 25), date(2026, 12, 11)],
        )
        by_date = {row.effective_date: row for row in merged}
        self.assertEqual(
            (
                by_date[date(2026, 12, 25)].gas_per_ton,
                by_date[date(2026, 12, 25)].diesel_per_ton,
            ),
            (-275.0, -270.0),
        )
        self.assertEqual(by_date[date(2026, 12, 26)].gas_per_ton, 10.0)

    def test_fetch_adjustment_articles_limits_to_latest_six(self):
        links = "".join(
            f'<a href="https://m.bendibao.com/show100{i}.html">'
            "2026年12月10日广东省成品油价格不作调整</a>"
            for i in range(1, 9)
        )
        requested = []

        def fake_get(host, path, **kwargs):
            requested.append(path)
            if path == sources.BENDIBAO_INDEX_PATH:
                return links
            return ADJUSTMENT_ARTICLES["/show1016588.html"]

        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            records = sources.fetch_bendibao_adjustment_articles()
        article_paths = [path for path in requested if path != sources.BENDIBAO_INDEX_PATH]
        self.assertEqual(
            article_paths,
            [f"/show100{i}.html" for i in range(8, 2, -1)],
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].effective_date, date(2026, 12, 11))


class NdrcOfficialSourceTest(unittest.TestCase):
    def test_list_filters_titles_resolves_relative_urls_and_limits_three(self):
        entries = sources.parse_ndrc_oil_price_list(NDRC_LIST_HTML)
        self.assertEqual(
            entries,
            [
                (
                    date(2026, 12, 24),
                    "https://www.ndrc.gov.cn/xwdt/xwfb/202612/t20261224_1410806.html",
                ),
                (
                    date(2026, 12, 10),
                    "https://www.ndrc.gov.cn/xwdt/xwfb/202612/t20261210_1410001.html",
                ),
                (
                    date(2026, 11, 26),
                    "https://www.ndrc.gov.cn/xwdt/xwfb/202611/t20261126_1409001.html",
                ),
            ],
        )
        noise = (
            '<a href="https://evil.example.com/xwdt/xwfb/202612/t20261224_1.html" '
            'title="2026年12月24日国内成品油价格调整">x</a>'
            '<a href="./202612/other.html" title="2026年12月24日国内成品油价格调整">x</a>'
            '<a href="./202612/t20261224_1.html" '
            'title="2026年12月24日国内成品油价格调整通知">x</a>'
        )
        self.assertEqual(sources.parse_ndrc_oil_price_list(noise), [])

    def test_down_detail_parsed_with_standard_grade_note(self):
        record = sources.parse_ndrc_oil_price_detail(NDRC_DOWN_DETAIL_HTML)
        self.assertIsNotNone(record)
        self.assertEqual(record.effective_date, date(2026, 12, 25))
        self.assertEqual((record.gas_per_ton, record.diesel_per_ton), (-275.0, -270.0))

    def test_no_adjust_detail_returns_zero(self):
        record = sources.parse_ndrc_oil_price_detail(NDRC_NO_ADJUST_DETAIL_HTML)
        self.assertIsNotNone(record)
        self.assertEqual(record.effective_date, date(2026, 12, 11))
        self.assertEqual((record.gas_per_ton, record.diesel_per_ton), (0.0, 0.0))

    def test_cross_year_effective_date(self):
        record = sources.parse_ndrc_oil_price_detail(NDRC_CROSS_YEAR_DETAIL_HTML)
        self.assertIsNotNone(record)
        self.assertEqual(record.effective_date, date(2027, 1, 1))
        self.assertEqual((record.gas_per_ton, record.diesel_per_ton), (85.0, 85.0))

    def test_non_oil_news_detail_returns_none(self):
        self.assertIsNone(sources.parse_ndrc_oil_price_detail(NDRC_NON_OIL_DETAIL_HTML))
        self.assertIsNone(sources.parse_ndrc_oil_price_detail(""))

    def test_over_limit_magnitude_rejected(self):
        huge = (
            "<html><head>"
            "<title>【2026年12月24日国内成品油价格调整】</title></head><body>"
            "<p>自12月24日24时起，国内汽、柴油（标准品）价格每吨分别"
            "下调6000元、270元。</p></body></html>"
        )
        self.assertIsNone(sources.parse_ndrc_oil_price_detail(huge))

    def test_fetch_ndrc_list_and_details(self):
        pages = {
            sources.NDRC_LIST_PATH: NDRC_LIST_HTML,
            "/xwdt/xwfb/202612/t20261224_1410806.html": NDRC_DOWN_DETAIL_HTML,
            "/xwdt/xwfb/202612/t20261210_1410001.html": NDRC_NO_ADJUST_DETAIL_HTML,
            "/xwdt/xwfb/202611/t20261126_1409001.html": NDRC_THIRD_DETAIL_HTML,
        }
        calls = []

        def fake_get(host, path, **kwargs):
            calls.append((host, path))
            if path not in pages:
                raise AssertionError(f"unexpected fetch: {host}{path}")
            return pages[path]

        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            rows = sources.fetch_ndrc_oil_price_adjustments()
        self.assertEqual(
            [(row.effective_date, row.gas_per_ton, row.diesel_per_ton) for row in rows],
            [
                (date(2026, 12, 25), -275.0, -270.0),
                (date(2026, 12, 11), 0.0, 0.0),
                (date(2026, 11, 27), 100.0, 95.0),
            ],
        )
        self.assertEqual({host for host, _path in calls}, {sources.NDRC_HOST})
        self.assertEqual(
            [path for _host, path in calls],
            [
                sources.NDRC_LIST_PATH,
                "/xwdt/xwfb/202612/t20261224_1410806.html",
                "/xwdt/xwfb/202612/t20261210_1410001.html",
                "/xwdt/xwfb/202611/t20261126_1409001.html",
            ],
        )

    def test_fetch_merge_prefers_ndrc_over_bendibao(self):
        index = (
            '<a href="https://m.bendibao.com/show826697.html">'
            "2026年国内油价调整时间表一览（持续更新）</a>"
        )
        bendibao_schedule = _page(
            [_row("十二月份", "12月24日24时", "汽、柴油价格每吨均上调111元")]
        )
        pages = {
            sources.NDRC_LIST_PATH: (
                '<li><a href="./202612/t20261224_1410806.html" target="_blank" '
                'title="2026年12月24日国内成品油价格调整">'
                "2026年12月24日国内成品油价格调整</a><span>2026/12/24</span></li>"
            ),
            "/xwdt/xwfb/202612/t20261224_1410806.html": NDRC_DOWN_DETAIL_HTML,
            sources.BENDIBAO_INDEX_PATH: index,
            SCHEDULE_PATH: bendibao_schedule,
        }

        def fake_get(host, path, **kwargs):
            if path not in pages:
                raise AssertionError(f"unexpected fetch: {host}{path}")
            return pages[path]

        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            rows = sources.fetch_official_adjustments(today=date(2026, 12, 31))
        self.assertEqual([row.effective_date for row in rows], [date(2026, 12, 25)])
        self.assertEqual(
            (rows[0].gas_per_ton, rows[0].diesel_per_ton),
            (-275.0, -270.0),
        )

    def test_merge_priority_ndrc_then_schedule_then_articles(self):
        ndrc = [OfficialAdjustment(date(2026, 12, 25), -275.0, -270.0)]
        schedule = [
            OfficialAdjustment(date(2026, 12, 25), -111.0, -111.0),
            OfficialAdjustment(date(2026, 12, 11), 0.0, 0.0),
        ]
        articles = [
            OfficialAdjustment(date(2026, 12, 25), -1.0, -1.0),
            OfficialAdjustment(date(2026, 12, 11), -2.0, -2.0),
            OfficialAdjustment(date(2026, 12, 26), 10.0, 10.0),
        ]
        merged = sources._merge_official_adjustments(ndrc, schedule, articles)
        self.assertEqual(
            [row.effective_date for row in merged],
            [date(2026, 12, 26), date(2026, 12, 25), date(2026, 12, 11)],
        )
        by_date = {row.effective_date: row for row in merged}
        self.assertEqual(by_date[date(2026, 12, 25)].gas_per_ton, -275.0)
        self.assertEqual(by_date[date(2026, 12, 11)].gas_per_ton, 0.0)
        self.assertEqual(by_date[date(2026, 12, 26)].gas_per_ton, 10.0)

    def test_fetch_falls_back_to_bendibao_when_ndrc_fails(self):
        fake_get, _calls = _patched_pages()

        def failing_get(host, path, **kwargs):
            if host == sources.NDRC_HOST:
                raise sources.SourceRequestError("ndrc down")
            return fake_get(host, path, **kwargs)

        with mock.patch.object(sources, "_http_get", side_effect=failing_get):
            rows = sources.fetch_official_adjustments(today=date(2026, 12, 31))
        self.assertEqual(len(rows), 24)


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
            [
                sources.NDRC_LIST_PATH,
                sources.BENDIBAO_INDEX_PATH,
                "/show1016588.html",
                SCHEDULE_PATH,
            ],
        )


if __name__ == "__main__":
    unittest.main()
