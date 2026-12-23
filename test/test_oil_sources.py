import json
import os
import threading
import time
import unittest
from datetime import date, datetime
from unittest import mock

from astrbot_plugin_push_hub.hub.netguard import NetGuardError
from astrbot_plugin_push_hub.hub.state import FetchShareCache
from astrbot_plugin_push_hub.providers.oil_price import sources
from astrbot_plugin_push_hub.providers.oil_price.sources import (
    JlcQuote,
    LocalArticle,
    OfficialAdjustment,
    ProvincePrices,
    Sci99Quote,
    SourceEmptyError,
    SourceParseError,
    SourceRequestError,
    parse_bendibao_article,
    parse_bendibao_schedule,
    parse_eia_html,
    parse_jlc_chengpy,
    parse_longzhong_rollbar,
    parse_sci99_refined_oil,
    parse_showapi_138_49,
    parse_sina_sc0,
)

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "oil")


def _read(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


class OilSourceParseTest(unittest.TestCase):
    def test_showapi_parse_and_window_date(self):
        result = parse_showapi_138_49(_read("showapi_138_49.json"))
        self.assertIsInstance(result, ProvincePrices)
        self.assertEqual(set(result.fuels), {"92", "95", "98", "0", "89"})
        q92 = result.fuels["92"]
        self.assertEqual(q92.price, 7.85)
        self.assertEqual(q92.before, 7.71)
        self.assertEqual(q92.change, 0.14)
        self.assertEqual(q92.pct, 1.82)
        self.assertEqual(result.before_change_time, "2026-11-27 24时")
        self.assertEqual(result.next_change_time, "20261225")
        self.assertEqual(result.window_date(), date(2026, 12, 24))

    def test_showapi_parse_errors(self):
        with self.assertRaises(SourceParseError):
            parse_showapi_138_49("not-json")
        bad_code = json.dumps({"showapi_res_code": 1, "showapi_res_error": "quota"})
        with self.assertRaises(SourceParseError):
            parse_showapi_138_49(bad_code)
        bad_body = json.dumps({"showapi_res_code": 0, "showapi_res_body": {"p92": {}}})
        with self.assertRaises(SourceParseError):
            parse_showapi_138_49(bad_body)
        self.assertIsNone(sources.parse_next_change_window("bad"))

    def test_official_adjustments_parse(self):
        rows = parse_bendibao_schedule(_read("bendibao_schedule_2026.html"))
        self.assertTrue(all(isinstance(item, OfficialAdjustment) for item in rows))
        self.assertEqual(len(rows), 24)
        self.assertEqual(rows[0].effective_date, date(2026, 12, 11))
        self.assertEqual(rows[0].gas_per_ton, 0.0)
        self.assertEqual(rows[0].diesel_per_ton, 0.0)
        self.assertEqual(rows[1].effective_date, date(2026, 11, 27))
        self.assertEqual(rows[1].gas_per_ton, -440)
        self.assertEqual(rows[1].diesel_per_ton, -425)
        self.assertGreater(rows[0].effective_date, rows[-1].effective_date)
        self.assertEqual(rows[-1].effective_date, date(2026, 1, 7))
        # 表末未公布结果的 12月24日24时 行被跳过
        self.assertNotIn(date(2026, 12, 25), [r.effective_date for r in rows])
        with self.assertRaises(SourceParseError):
            parse_bendibao_schedule("<html><body>无表格</body></html>")
        empty_table = (
            "<html><head><title>2026年国内油价调整时间表一览</title></head><body><table>"
            "<tr><td>月份</td><td>调价时间</td><td>调整结果</td></tr>"
            "</table></body></html>"
        )
        with self.assertRaises(SourceEmptyError):
            parse_bendibao_schedule(empty_table)

    def test_eia_parse_brent_and_wti(self):
        brent = dict(parse_eia_html(_read("eia_brent.html")))
        self.assertEqual(brent[date(2026, 11, 23)], 91.20)
        self.assertEqual(brent[date(2026, 11, 27)], 99.91)
        self.assertEqual(brent[date(2026, 12, 14)], 84.28)
        self.assertEqual(brent[date(2026, 12, 15)], 83.33)
        self.assertNotIn(date(2026, 12, 16), brent)
        self.assertEqual(len(brent), 17)
        wti = dict(parse_eia_html(_read("eia_wti.html")))
        self.assertEqual(wti[date(2026, 11, 23)], 81.42)
        self.assertNotIn(date(2026, 11, 26), wti)
        self.assertEqual(wti[date(2026, 11, 27)], 83.44)
        with self.assertRaises(SourceParseError):
            parse_eia_html("<html><table></table></html>")

    def test_sina_sc0_parse(self):
        rows = parse_sina_sc0(_read("sina_sc0.json"))
        self.assertEqual(len(rows), 130)
        self.assertEqual(rows[0], (date(2026, 6, 10), 572.2))
        self.assertEqual(rows[-1], (date(2026, 12, 17), 579.3))
        self.assertEqual([d for d, _ in rows], sorted(d for d, _ in rows))
        with self.assertRaises(SourceParseError):
            parse_sina_sc0("null")
        with self.assertRaises(SourceParseError):
            parse_sina_sc0("[]")

    def test_bendibao_parse(self):
        article = parse_bendibao_article(_read("bendibao_article.html"))
        self.assertIsInstance(article, LocalArticle)
        self.assertEqual(article.published_at, datetime(2026, 12, 18, 9, 12))
        self.assertEqual(article.window_date, date(2026, 12, 24))
        self.assertEqual(article.workday_n, 6)
        names = [item.name for item in article.institutions]
        self.assertEqual(names, ["金联创", "卓创资讯", "隆众资讯"])
        by_name = {item.name: item for item in article.institutions}
        self.assertEqual(by_name["金联创"].rate, -6.59)
        self.assertEqual(by_name["金联创"].per_ton, -330)
        self.assertEqual(by_name["金联创"].direction, "down")
        self.assertEqual(by_name["卓创资讯"].rate, -6.88)
        self.assertEqual(by_name["卓创资讯"].per_ton, -300)
        self.assertEqual(by_name["隆众资讯"].per_ton, -320)
        self.assertTrue(all(item.verified for item in article.institutions))

    def test_bendibao_too_small_page_is_parse_error(self):
        html = (
            "<html><head><meta property='og:release_date' content='2026-12-18 09:12'/>"
            "</head><body><p>调价窗口：2026年12月24日24时</p>"
            "<p>当前进度：第6个工作日</p></body></html>"
        )
        with self.assertRaises(SourceParseError):
            parse_bendibao_article(html)
        with self.assertRaises(SourceParseError):
            parse_bendibao_article("<html><body>空页面</body></html>")

    def test_sci99_parse(self):
        quote = parse_sci99_refined_oil(_read("sci99_refined_oil.html"))
        self.assertIsInstance(quote, Sci99Quote)
        self.assertEqual(quote.name, "卓创资讯")
        self.assertEqual(quote.rate, -6.88)
        self.assertEqual(quote.per_ton, -300)
        self.assertEqual(quote.direction, "down")
        self.assertEqual(quote.workday_n, 6)
        self.assertEqual(quote.window_date, date(2026, 12, 24))
        self.assertEqual(quote.updated_at, "2026-12-18")
        with self.assertRaises(SourceParseError):
            parse_sci99_refined_oil("<html><body>无字段</body></html>")

    def test_jlc_parse(self):
        quote = parse_jlc_chengpy(_read("jlc_chengpy.html"))
        self.assertIsInstance(quote, JlcQuote)
        self.assertEqual(quote.name, "金联创")
        self.assertEqual(quote.rate, -6.59)
        self.assertEqual(quote.per_ton, -330)
        self.assertEqual(quote.direction, "down")
        self.assertEqual(quote.workday_n, 6)
        self.assertEqual(quote.window_date, date(2026, 12, 24))
        self.assertEqual(quote.quote_date, date(2026, 12, 18))
        with self.assertRaises(SourceParseError):
            parse_jlc_chengpy("<html><table><tr><td>x</td></tr></table></html>")

    def test_showapi_rejects_non_positive_or_out_of_range_price(self):
        base = {
            "showapi_res_code": 0,
            "showapi_res_body": {
                "ret_code": 0,
                "city": "江苏",
                "before_change_time": "2026-11-27 24时",
                "next_change_time": "20261225",
                "p92": {
                    "price": "7.85",
                    "before_change_price": "7.71",
                    "change": "0.14",
                    "change_percent": "1.82",
                },
            },
        }
        for bad_price in ("0", "-1", "51", "abc"):
            payload = json.loads(json.dumps(base))
            payload["showapi_res_body"]["p92"]["price"] = bad_price
            with self.assertRaises(SourceParseError, msg=bad_price):
                parse_showapi_138_49(json.dumps(payload))

    def test_institution_prediction_text_unit_and_range_guards(self):
        self.assertEqual(
            sources._parse_prediction_text("汽柴油价格预计下调330元/吨"),
            ("down", -330.0),
        )
        self.assertEqual(sources._parse_prediction_text("预计搁浅"), ("flat", 0.0))
        for bad_text in (
            "预计上调0.05元/升",
            "预计上调2500元/吨",
            "预计上调0.5元/吨",
            "预计搁浅100元/吨",
        ):
            with self.assertRaises(SourceParseError, msg=bad_text):
                sources._parse_prediction_text(bad_text)

    def test_jlc_parse_column_order_from_header(self):
        html = (
            "<html><body><table>"
            "<tr><td>对应幅度(元/吨)</td><td>日期</td><td>变化率</td><td>涨跌</td></tr>"
            "<tr><td>下调330元/吨</td><td>12月18日</td><td>-6.59%</td>"
            "<td><font class='fred'>↑0.67</font></td></tr>"
            "<tr><td colspan='2'>工作日：6</td>"
            "<td colspan='2'>窗口期：2026年12月24日</td></tr>"
            "</table></body></html>"
        )
        quote = parse_jlc_chengpy(html)
        self.assertEqual(quote.rate, -6.59)
        self.assertEqual(quote.per_ton, -330)
        self.assertEqual(quote.direction, "down")
        self.assertEqual(quote.quote_date, date(2026, 12, 18))
        self.assertEqual(quote.window_date, date(2026, 12, 24))
        self.assertEqual(quote.workday_n, 6)


class OilSourceFetchTest(unittest.TestCase):
    def test_fetch_showapi_uses_guarded_request(self):
        payload = _read("showapi_138_49.json").encode("utf-8")
        with mock.patch.object(
            sources, "guarded_request", return_value=(200, payload)
        ) as guarded:
            result = sources.fetch_showapi_province("key-1", "江苏")
        self.assertEqual(result.fuels["92"].price, 7.85)
        self.assertEqual(guarded.call_count, 1)
        args, kwargs = guarded.call_args
        self.assertEqual(args[0], "route.showapi.com")
        self.assertEqual(args[1], "GET")
        self.assertIn("/138-49?", args[2])
        self.assertIn("appKey=key-1", args[2])
        self.assertIn("prov=%E6%B1%9F%E8%8B%8F", args[2])
        self.assertNotIn("timeout", kwargs["headers"])
        self.assertIn("User-Agent", kwargs["headers"])

    def test_fetch_retries_once_and_wraps_errors(self):
        payload = _read("bendibao_schedule_2026.html").encode("utf-8")
        with (
            mock.patch.object(
                sources,
                "discover_bendibao_schedule_url",
                return_value="https://m.bendibao.com/show826697.html",
            ),
            mock.patch.object(
                sources,
                "guarded_request",
                side_effect=[NetGuardError("blocked"), (200, payload)],
            ) as guarded,
            mock.patch("time.sleep"),
        ):
            rows = sources.fetch_official_adjustments()
        self.assertEqual(len(rows), 24)
        self.assertEqual(guarded.call_count, 2)
        args, _kwargs = guarded.call_args
        self.assertEqual(args[0], "m.bendibao.com")
        self.assertEqual(args[2], "/show826697.html")
        with (
            mock.patch.object(
                sources, "guarded_request", side_effect=NetGuardError("blocked")
            ) as guarded,
            mock.patch("time.sleep"),
        ):
            with self.assertRaises(SourceRequestError):
                sources.fetch_jlc_chengpy()
        self.assertEqual(guarded.call_count, 2)
        with (
            mock.patch.object(sources, "guarded_request", return_value=(500, b"")),
            mock.patch("time.sleep"),
        ):
            with self.assertRaises(SourceRequestError):
                sources.fetch_sci99_refined_oil()

    def test_fetch_bendibao_host_whitelist(self):
        with self.assertRaises(SourceRequestError):
            sources.fetch_bendibao_article("https://evil.example.com/a.html")
        with self.assertRaises(SourceRequestError):
            sources.fetch_bendibao_article("http://m.bendibao.com/a.html")
        with self.assertRaises(SourceRequestError):
            sources.fetch_bendibao_article("https://m.bendibao.com.evil.com/a.html")
        html = _read("bendibao_article.html").encode("utf-8")
        with mock.patch.object(
            sources, "guarded_request", return_value=(200, html)
        ) as guarded:
            article = sources.fetch_bendibao_article(
                "https://m.bendibao.com/show999859.html"
            )
        self.assertEqual(article.workday_n, 6)
        args, _ = guarded.call_args
        self.assertEqual(args[0], "m.bendibao.com")
        self.assertEqual(args[2], "/show999859.html")

    def test_fetch_eia_wti_and_sina(self):
        html = _read("eia_wti.html").encode("utf-8")
        with mock.patch.object(
            sources, "guarded_request", return_value=(200, html)
        ) as guarded:
            rows = sources.fetch_eia_wti()
        self.assertTrue(rows)
        args, _ = guarded.call_args
        self.assertEqual(args[0], "www.eia.gov")
        self.assertIn("s=RWTC", args[2])
        sina = _read("sina_sc0.json").encode("gbk")
        with mock.patch.object(
            sources, "guarded_request", return_value=(200, sina)
        ) as guarded:
            sc = sources.fetch_sina_sc0()
        self.assertEqual(sc[-1], (date(2026, 12, 17), 579.3))
        args, kwargs = guarded.call_args
        self.assertEqual(args[0], "stock2.finance.sina.com.cn")
        self.assertIn("symbol=SC0", args[2])
        self.assertEqual(kwargs["headers"]["Referer"], "https://finance.sina.com.cn/")


class OilBendibaoDiscoveryTest(unittest.TestCase):
    def test_parse_bendibao_predict_links(self):
        html = (
            '<a href="http://m.bendibao.com/show999859.html">'
            "12月24日24时国内油价调整趋势预测</a>"
            '<a href="/show1016588.html">2026年12月10日广东省成品油价格不作调整</a>'
            '<a href="https://evil.example.com/show1.html">油价调整趋势预测</a>'
            '<a href="http://m.bendibao.com/show999859.html">油价调整趋势预测</a>'
            '<a href="http://m.bendibao.com/news/youjiachaxun/">油价调整趋势预测</a>'
        )
        self.assertEqual(
            sources.parse_bendibao_predict_links(html),
            ["https://m.bendibao.com/show999859.html"],
        )
        self.assertEqual(sources.parse_bendibao_predict_links(""), [])
        self.assertEqual(sources.parse_bendibao_predict_links("1月1日油价调整预测"), [])

    def test_parse_bendibao_article_links_and_keyword_filter(self):
        html = (
            '<a href="http://m.bendibao.com/show826697.html">'
            "2026年深圳油价调整日历表（每期更新）</a>"
            '<a href="/show1016588.html">2026年12月10日广东省成品油价格不作调整</a>'
            '<a href="http://m.bendibao.com/show826697.html">重复链接</a>'
        )
        self.assertEqual(
            sources.parse_bendibao_article_links(html),
            [
                "https://m.bendibao.com/show826697.html",
                "https://m.bendibao.com/show1016588.html",
            ],
        )
        self.assertEqual(
            sources.parse_bendibao_article_links(html, keyword="油价调整日历"),
            ["https://m.bendibao.com/show826697.html"],
        )
        self.assertEqual(sources.parse_bendibao_article_links(html, keyword="时间表"), [])

    def test_discover_bendibao_url_has_no_hardcoded_article_id(self):
        self.assertFalse(hasattr(sources, "BENDIBAO_CALENDAR_PATH"))
        self.assertEqual(sources.BENDIBAO_INDEX_PATH, "/news/youjiachaxun/")
        with mock.patch.object(
            sources, "_http_get", return_value="<html>空页面</html>"
        ) as get:
            self.assertIsNone(sources.discover_bendibao_url())
        self.assertEqual(
            [call.args[1] for call in get.call_args_list],
            [sources.BENDIBAO_INDEX_PATH],
        )

    def test_discover_bendibao_url_from_index_predict_link_picks_latest(self):
        index = (
            '<a href="http://m.bendibao.com/show999859.html">'
            "12月24日24时国内油价调整趋势预测</a>"
            '<a href="http://m.bendibao.com/show1017000.html">'
            "1月8日24时国内油价调整趋势预测</a>"
        )
        with mock.patch.object(sources, "_http_get", return_value=index) as get:
            url = sources.discover_bendibao_url()
        self.assertEqual(url, "https://m.bendibao.com/show1017000.html")
        self.assertEqual(get.call_count, 1)
        args, _kwargs = get.call_args
        self.assertEqual(args[0], "m.bendibao.com")
        self.assertEqual(args[1], sources.BENDIBAO_INDEX_PATH)

    def test_discover_bendibao_url_follows_latest_article_and_discovered_calendar(self):
        index = (
            '<a href="http://m.bendibao.com/show1000000.html">'
            "2026年12月10日广东省成品油价格不作调整</a>"
            '<a href="http://m.bendibao.com/show1016588.html">'
            "2026年12月24日广东省成品油价格调整</a>"
        )
        article = (
            '<a href="http://m.bendibao.com/show826697.html">'
            "2026年深圳油价调整日历表（每期更新）</a>"
        )
        calendar = (
            '<a href="http://m.bendibao.com/show999859.html">'
            "12月24日24时国内油价调整趋势预测</a>"
            '<a href="http://m.bendibao.com/show1017000.html">'
            "1月8日24时国内油价调整趋势预测</a>"
        )
        pages = {
            sources.BENDIBAO_INDEX_PATH: index,
            "/show1016588.html": article,
            "/show826697.html": calendar,
        }
        calls = []

        def fake_get(host, path, **kwargs):
            calls.append((host, path))
            return pages.get(path, "")

        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            url = sources.discover_bendibao_url()
        self.assertEqual(url, "https://m.bendibao.com/show1017000.html")
        self.assertEqual(
            [path for _host, path in calls],
            [
                sources.BENDIBAO_INDEX_PATH,
                "/show1016588.html",
                "/show826697.html",
            ],
        )

    def test_discover_bendibao_url_index_failure_returns_none_without_fallback(self):
        calls = []

        def fake_get(host, path, **kwargs):
            calls.append(path)
            raise SourceRequestError("index down")

        with mock.patch.object(sources, "_http_get", side_effect=fake_get):
            self.assertIsNone(sources.discover_bendibao_url())
        self.assertEqual(calls, [sources.BENDIBAO_INDEX_PATH])
        self.assertNotIn("/show912592.html", calls)

    def test_discover_bendibao_url_returns_none_when_all_fail(self):
        with mock.patch.object(
            sources, "_http_get", side_effect=SourceRequestError("down")
        ) as get:
            self.assertIsNone(sources.discover_bendibao_url())
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[1], sources.BENDIBAO_INDEX_PATH)
        with mock.patch.object(sources, "_http_get", return_value=""):
            self.assertIsNone(sources.discover_bendibao_url())


class OilSourceAsyncFetchTest(unittest.IsolatedAsyncioTestCase):
    """P1：同步取数移出事件循环（有界线程池），netguard 校验仍在工作线程内生效。"""

    async def test_run_fetch_offloads_to_worker_and_keeps_netguard(self):
        payload = _read("showapi_138_49.json").encode("utf-8")
        loop_thread = threading.get_ident()
        seen_threads = []

        def fake_guarded(host, method, path, **kwargs):
            seen_threads.append(threading.get_ident())
            return 200, payload

        with mock.patch.object(
            sources, "guarded_request", side_effect=fake_guarded
        ) as guarded:
            result = await sources.run_fetch(
                sources.fetch_showapi_province, "key-1", "江苏"
            )
        self.assertEqual(result.fuels["92"].price, 7.85)
        self.assertEqual(guarded.call_count, 1)
        self.assertEqual(len(seen_threads), 1)
        # 取数在工作线程执行（不阻塞事件循环线程），netguard 校验仍由 fetch_* 触发
        self.assertNotEqual(seen_threads[0], loop_thread)

    async def test_fetch_shared_caches_hits_and_isolates_keys(self):
        cache = FetchShareCache()
        fetcher = mock.Mock(return_value="value-1")
        first = await sources.fetch_shared(cache, ("src", "2026-12-20", "a"), fetcher)
        second = await sources.fetch_shared(cache, ("src", "2026-12-20", "a"), fetcher)
        other = await sources.fetch_shared(cache, ("src", "2026-12-21", "a"), fetcher)
        self.assertEqual((first, second, other), ("value-1", "value-1", "value-1"))
        self.assertEqual(fetcher.call_count, 2)

    async def test_run_fetch_wait_timeout_degrades_as_request_error(self):
        with self.assertRaises(SourceRequestError):
            await sources.run_fetch(time.sleep, 0.05, wait_timeout=0.001)


class LongzhongRollbarTest(unittest.TestCase):
    def _payload(self, **overrides):
        response = {
            "closingDate": "2026年12月22日",
            "nymex": "84.34",
            "nymexRiseOrFall": "2.67",
            "ice": "93.9",
            "iceRiseOrFall": "3.29",
            "oilChangeRate": "-5.12",
            "monitorDay": 9,
            "adjustmentRange": "240",
            "nextPriceTime": "2026年12月25日",
            "indicesList": [],
        }
        response.update(overrides)
        return json.dumps(
            {"status": "200", "message": "OK", "response": response}, ensure_ascii=False
        )

    def test_parse_down_quote_fields(self):
        quote = parse_longzhong_rollbar(self._payload())
        self.assertEqual(quote.name, "隆众资讯")
        self.assertEqual(quote.rate, -5.12)
        self.assertEqual(quote.per_ton, -240.0)
        self.assertEqual(quote.direction, "down")
        self.assertEqual(quote.workday_n, 9)
        self.assertEqual(quote.window_date, date(2026, 12, 24))
        self.assertEqual(quote.quote_date, date(2026, 12, 22))

    def test_parse_up_and_flat(self):
        up = parse_longzhong_rollbar(
            self._payload(oilChangeRate="2.30", adjustmentRange="120")
        )
        self.assertEqual((up.direction, up.per_ton), ("up", 120.0))
        flat = parse_longzhong_rollbar(
            self._payload(oilChangeRate="0.05", adjustmentRange="0")
        )
        self.assertEqual((flat.direction, flat.per_ton), ("flat", 0.0))

    def test_parse_bad_payloads_raise_source_parse_error(self):
        for bad in (
            "",
            "not-json",
            '{"status":"500","message":"boom"}',
            '{"status":"200"}',
        ):
            with self.assertRaises(SourceParseError):
                parse_longzhong_rollbar(bad)
        with self.assertRaises(SourceParseError):
            parse_longzhong_rollbar(self._payload(oilChangeRate="--"))
        with self.assertRaises(SourceParseError):
            parse_longzhong_rollbar(self._payload(adjustmentRange=""))
        with self.assertRaises(SourceParseError):
            parse_longzhong_rollbar(self._payload(monitorDay=0))


if __name__ == "__main__":
    unittest.main()
