"""出网守卫单元测试：Host 头补齐、显式覆盖与非公网拒绝。"""

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from astrbot_plugin_push_hub.hub import feishu, htmlshot, netguard
from astrbot_plugin_push_hub.hub.models import Target
from astrbot_plugin_push_hub.hub.targets import TARGET_FEISHU_WEBHOOK
from astrbot_plugin_push_hub.hub.targets import mask_target as target_mask


def _addr_info(ip):
    return [(2, 1, 6, "", (ip, 443))]


class RequestHeadersTest(unittest.TestCase):
    def test_default_host_is_original_domain(self):
        self.assertEqual(
            netguard._request_headers("open.feishu.cn", 443, None),
            {"Host": "open.feishu.cn"},
        )
        self.assertEqual(
            netguard._request_headers("open.feishu.cn", 443),
            {"Host": "open.feishu.cn"},
        )

    def test_non_default_port_includes_port_in_host(self):
        self.assertEqual(
            netguard._request_headers("cdn.example.com", 8443, None),
            {"Host": "cdn.example.com:8443"},
        )
        self.assertEqual(
            netguard._request_headers("cdn.example.com", 80, {"Accept": "*/*"}),
            {"Accept": "*/*", "Host": "cdn.example.com:80"},
        )

    def test_explicit_host_header_is_preserved(self):
        self.assertEqual(
            netguard._request_headers(
                "cdn.example.com", 8443, {"Host": "override.example"}
            ),
            {"Host": "override.example"},
        )
        self.assertEqual(
            netguard._request_headers("cdn.example.com", 443, {"host": "lower.example"}),
            {"host": "lower.example"},
        )

    def test_original_headers_dict_is_not_mutated(self):
        headers = {"User-Agent": "ua"}
        merged = netguard._request_headers("open.feishu.cn", 443, headers)
        self.assertIsNot(merged, headers)
        self.assertNotIn("Host", headers)


class GuardedRequestTest(unittest.TestCase):
    @staticmethod
    def _fake_connection_class(record):
        class FakeResp:
            status = 200

            def read(self):
                return b"ok"

            def getheaders(self):
                return [("Content-Type", "text/plain")]

        class FakeConn:
            def __init__(self, host, *, sni, port, timeout):
                record["dial"] = {
                    "host": host,
                    "sni": sni,
                    "port": port,
                    "timeout": timeout,
                }

            def request(self, method, path, body=None, headers=None):
                record["request"] = {
                    "method": method,
                    "path": path,
                    "body": body,
                    "headers": headers,
                }

            def getresponse(self):
                return FakeResp()

            def close(self):
                record["closed"] = True

        return FakeConn

    def test_guarded_request_sends_original_domain_host_and_sni(self):
        record = {}
        with (
            mock.patch.object(
                netguard, "resolve_public_ip", return_value="203.0.113.10"
            ) as resolve,
            mock.patch.object(
                netguard,
                "SNISafeConnection",
                self._fake_connection_class(record),
            ),
        ):
            status, raw = netguard.guarded_request(
                "open.feishu.cn",
                "POST",
                "/open-apis/bot/v2/hook/x",
                timeout=5,
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"ok")
        resolve.assert_called_once_with("open.feishu.cn", 443)
        self.assertEqual(record["dial"]["host"], "203.0.113.10")
        self.assertEqual(record["dial"]["sni"], "open.feishu.cn")
        self.assertEqual(record["dial"]["port"], 443)
        self.assertEqual(record["request"]["headers"]["Host"], "open.feishu.cn")
        self.assertEqual(record["request"]["headers"]["Content-Type"], "application/json")
        self.assertTrue(record["closed"])

    def test_guarded_request_non_443_port_and_explicit_host_override(self):
        record = {}
        with (
            mock.patch.object(netguard, "resolve_public_ip", return_value="203.0.113.10"),
            mock.patch.object(
                netguard,
                "SNISafeConnection",
                self._fake_connection_class(record),
            ),
        ):
            netguard.guarded_request(
                "cdn.example.com",
                "GET",
                "/a.png",
                port=8443,
                timeout=5,
            )
        self.assertEqual(record["dial"]["sni"], "cdn.example.com")
        self.assertEqual(record["request"]["headers"]["Host"], "cdn.example.com:8443")

        record2 = {}
        with (
            mock.patch.object(netguard, "resolve_public_ip", return_value="203.0.113.10"),
            mock.patch.object(
                netguard,
                "SNISafeConnection",
                self._fake_connection_class(record2),
            ),
        ):
            netguard.guarded_request(
                "cdn.example.com",
                "GET",
                "/a.png",
                timeout=5,
                headers={"Host": "virtual.example"},
            )
        self.assertEqual(record2["request"]["headers"]["Host"], "virtual.example")

    def test_private_resolution_still_rejected_before_connect(self):
        with (
            mock.patch.object(
                netguard.socket, "getaddrinfo", return_value=_addr_info("127.0.0.1")
            ),
            mock.patch.object(netguard, "SNISafeConnection") as conn_cls,
        ):
            with self.assertRaises(netguard.NetGuardError):
                netguard.guarded_request("internal.example", "GET", "/", timeout=5)
        conn_cls.assert_not_called()

    def test_mixed_public_and_private_resolution_is_rejected(self):
        infos = _addr_info("203.0.113.10") + _addr_info("10.0.0.5")
        with mock.patch.object(netguard.socket, "getaddrinfo", return_value=infos):
            with self.assertRaises(netguard.NetGuardError):
                netguard.resolve_public_ip("mixed.example", 443)

    def test_resolution_failure_raises_netguard_error(self):
        with mock.patch.object(
            netguard.socket,
            "getaddrinfo",
            side_effect=OSError("dns boom"),
        ):
            with self.assertRaises(netguard.NetGuardError):
                netguard.resolve_public_ip("missing.example", 443)


class FeishuWebhookTest(unittest.TestCase):
    def test_send_webhook_preserves_path_and_query(self):
        captured = {}

        def fake_request(host, method, path, *, body=None, headers=None):  # noqa: ANN001
            captured.update(host=host, method=method, path=path, body=body, headers=headers)
            return {"code": 0}

        url = "https://open.feishu.cn/open-apis/bot/v2/hook/abc?foo=bar&x=1"
        with mock.patch.object(feishu, "_request", side_effect=fake_request):
            feishu.send_webhook({"url": url, "secret": ""}, "hello")
        self.assertEqual(captured["host"], "open.feishu.cn")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["path"], "/open-apis/bot/v2/hook/abc?foo=bar&x=1")
        payload = json.loads(captured["body"].decode("utf-8"))
        self.assertEqual(payload, {"msg_type": "text", "content": {"text": "hello"}})

    def test_send_webhook_rejects_bad_path_or_scheme_before_network(self):
        for url in (
            "https://open.feishu.cn/other/path",
            "https://open.feishu.cn/open-apis/bot/v2/hook/",
            "http://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "https://evil.example/open-apis/bot/v2/hook/abc",
        ):
            with mock.patch.object(feishu, "guarded_request") as guard_mock:
                with self.assertRaises(feishu.FeishuError):
                    feishu.send_webhook({"url": url, "secret": ""}, "hi")
            guard_mock.assert_not_called()

    def test_mask_target_reuses_targets_implementation(self):
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/tail1234"
        webhook = {"kind": "webhook", "url": url, "secret": ""}
        expected = target_mask(
            Target(
                kind=TARGET_FEISHU_WEBHOOK,
                identity=url,
                raw=url,
                webhook=webhook,
                caps={"text"},
            )
        )
        self.assertEqual(feishu.mask_target(webhook), expected)
        self.assertEqual(
            feishu.mask_target(
                Target(kind=TARGET_FEISHU_WEBHOOK, identity=url, raw=url, webhook=webhook)
            ),
            expected,
        )
        self.assertEqual(feishu.mask_target("not-a-target"), "目标")
        self.assertEqual(
            feishu.mask_target({"kind": "umo", "id": "abcdef123456"}),
            target_mask(
                Target(
                    kind="umo",
                    identity="abcdef123456",
                    raw="",
                    umo="abcdef123456",
                )
            ),
        )


class HtmlshotLifecycleTest(unittest.TestCase):
    def test_semaphore_is_scoped_per_event_loop(self):
        async def grab():
            return htmlshot._screenshot_semaphore()

        first = asyncio.run(grab())
        second = asyncio.run(grab())
        self.assertIsNot(first, second)

        async def same_loop():
            return htmlshot._screenshot_semaphore(), htmlshot._screenshot_semaphore()

        left, right = asyncio.run(same_loop())
        self.assertIs(left, right)

    def test_relative_output_tmp_is_cleaned_with_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = os.path.join(tmp, "other")
            os.makedirs(other)
            work = os.path.join(tmp, "work")
            os.makedirs(work)
            expected_tmp = os.path.join(work, "rel_out.png.tmp.png")

            async def failing_capture(html, out_path, **kwargs):  # noqa: ANN001
                abs_out = os.path.abspath(out_path)
                with open(abs_out + ".tmp.png", "wb") as fh:
                    fh.write(b"partial")
                # 模拟捕获期间工作目录变化，验证清理不依赖当前工作目录
                os.chdir(other)
                raise RuntimeError("boom")

            cwd = os.getcwd()
            os.chdir(work)
            try:
                with mock.patch.object(htmlshot, "_capture", new=failing_capture):
                    ok = asyncio.run(
                        htmlshot.render_html_to_png("<html></html>", "rel_out.png")
                    )
            finally:
                os.chdir(cwd)
            self.assertFalse(ok)
            self.assertFalse(os.path.exists(expected_tmp))


if __name__ == "__main__":
    unittest.main()
