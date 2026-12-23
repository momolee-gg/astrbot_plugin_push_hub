"""性能优化第二波 B 部分回归测试（P8 浏览器复用 / 引擎探测缓存、L1 split_text、L2 命令表缓存）。"""

import asyncio
import os
import random
import tempfile
import time
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub import commands as commands_module
from astrbot_plugin_push_hub.hub import delivery as delivery_module
from astrbot_plugin_push_hub.hub import engine_install, htmlshot
from astrbot_plugin_push_hub.hub.commands import CommandDispatcher
from astrbot_plugin_push_hub.hub.delivery import DeliveryService, split_text
from astrbot_plugin_push_hub.hub.models import RenderedContent, SendResult, Target
from astrbot_plugin_push_hub.hub.provider import CommandSpec, ProviderRegistry
from astrbot_plugin_push_hub.hub.transports import TransportRegistry

_ENV_CLEAR = {
    "PUSH_HUB_HTML_VENDOR": "",
    "PLAYWRIGHT_BROWSERS_PATH": "",
}


def _write(path, payload=b"x"):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


def _make_vendor(data_dir):
    _write(os.path.join(data_dir, "vendor", "playwright", "__init__.py"), b"")
    _write(os.path.join(data_dir, "vendor", "playwright", "async_api", "__init__.py"), b"")


def _make_browser(data_dir):
    return _write(
        os.path.join(data_dir, "ms-playwright", "chromium-1230", "chrome-linux", "chrome"),
        b"fake-chrome",
    )


def _make_fake_playwright():
    """构造可计数的 playwright.async_api 假模块（不依赖真实 Playwright/Chromium）。"""
    state = {
        "start": 0,
        "stop": 0,
        "launch": 0,
        "browser_close": 0,
        "new_page": 0,
        "page_close": 0,
        "screenshot": 0,
        "fail_screenshot": 0,
        "slow_screenshot": False,
    }

    class FakePage:
        def __init__(self, browser):
            self.browser = browser

        async def set_content(self, html, wait_until="load"):
            self.browser.state["last_html"] = html

        async def evaluate(self, script):
            return True

        async def screenshot(self, path, type="png", full_page=False):
            self.browser.state["screenshot"] += 1
            if self.browser.state["slow_screenshot"]:
                await asyncio.sleep(2.0)
            if self.browser.state["fail_screenshot"] > 0:
                self.browser.state["fail_screenshot"] -= 1
                raise RuntimeError("screenshot boom")
            with open(path, "wb") as handle:
                handle.write(b"\x89PNG fake")

        async def close(self):
            self.browser.state["page_close"] += 1

    class FakeBrowser:
        def __init__(self, state):
            self.state = state
            self.connected = True

        async def new_page(self, **kwargs):
            self.state["new_page"] += 1
            return FakePage(self)

        async def close(self):
            if self.connected:
                self.state["browser_close"] += 1
            self.connected = False

        def is_connected(self):
            return self.connected

    class FakeChromium:
        def __init__(self, state):
            self.state = state

        async def launch(self, headless=True, args=None):
            self.state["launch"] += 1
            return FakeBrowser(self.state)

    class FakePlaywright:
        def __init__(self, state):
            self.state = state
            self.chromium = FakeChromium(state)

        async def stop(self):
            self.state["stop"] += 1

    class FakePlaywrightManager:
        def __init__(self, state):
            self.state = state

        async def start(self):
            self.state["start"] += 1
            return FakePlaywright(self.state)

    def async_playwright():
        return FakePlaywrightManager(state)

    package = types.ModuleType("playwright")
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = async_playwright
    package.async_api = api
    return state, package, api


class HtmlShotBrowserReuseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await htmlshot.close_all_browsers()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self._env = mock.patch.dict(os.environ, _ENV_CLEAR)
        self._env.start()

    async def asyncTearDown(self):
        try:
            await htmlshot.close_all_browsers()
        finally:
            self._env.stop()
            self._tmp.cleanup()

    def _patch_playwright(self, package, api):
        return mock.patch.dict(
            "sys.modules", {"playwright": package, "playwright.async_api": api}
        )

    async def _render(self, name="out.png", html="<html><body>x</body></html>", **kwargs):
        out = os.path.join(self.tmp, name)
        ok = await htmlshot.render_html_to_png(html, out, data_dir=self.tmp, **kwargs)
        return ok, out

    async def test_two_renders_reuse_same_browser_instance(self):
        state, package, api = _make_fake_playwright()
        with self._patch_playwright(package, api):
            ok1, out1 = await self._render("a.png", "one")
            ok2, out2 = await self._render("b.png", "two")
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertTrue(os.path.isfile(out1))
        self.assertTrue(os.path.isfile(out2))
        self.assertEqual(state["launch"], 1)
        self.assertEqual(state["start"], 1)
        self.assertEqual(state["browser_close"], 0)
        self.assertEqual(state["stop"], 0)
        self.assertEqual(state["new_page"], 2)
        self.assertEqual(state["page_close"], 2)
        self.assertEqual(state["screenshot"], 2)

    async def test_close_all_browsers_closes_and_next_render_relaunches(self):
        state, package, api = _make_fake_playwright()
        with self._patch_playwright(package, api):
            ok1, _ = await self._render("a.png")
            ok2, _ = await self._render("b.png")
            self.assertTrue(ok1 and ok2)
            self.assertEqual(state["launch"], 1)
            closed = await htmlshot.close_all_browsers()
            self.assertEqual(closed, 1)
            self.assertEqual(state["browser_close"], 1)
            self.assertEqual(state["stop"], 1)
            # 全部关闭后下一次渲染重新启动新的浏览器
            ok3, _ = await self._render("c.png")
            self.assertTrue(ok3)
            self.assertEqual(state["launch"], 2)
            self.assertEqual(state["start"], 2)

    async def test_idle_timeout_closes_browser(self):
        state, package, api = _make_fake_playwright()
        with self._patch_playwright(package, api):
            with mock.patch.object(htmlshot, "BROWSER_IDLE_TIMEOUT", 0.05):
                ok, _ = await self._render("a.png")
                self.assertTrue(ok)
                self.assertEqual(state["browser_close"], 0)
                deadline = time.monotonic() + 3.0
                while state["browser_close"] == 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                self.assertEqual(state["browser_close"], 1)
                self.assertEqual(state["stop"], 1)
                # 空闲回收后再次渲染会重新启动浏览器
                ok2, _ = await self._render("b.png")
                self.assertTrue(ok2)
                self.assertEqual(state["launch"], 2)

    async def test_consecutive_failures_recycle_browser(self):
        state, package, api = _make_fake_playwright()
        with self._patch_playwright(package, api):
            with mock.patch.object(htmlshot.logger, "warning"):
                state["fail_screenshot"] = 2
                ok1, _ = await self._render("a.png")
                # 首次失败保留浏览器（仍存活），以便下一张复用
                self.assertFalse(ok1)
                self.assertEqual(state["launch"], 1)
                self.assertEqual(state["browser_close"], 0)
                state["fail_screenshot"] = 1
                ok2, _ = await self._render("b.png")
                # 连续第二次失败：关闭并回收浏览器
                self.assertFalse(ok2)
                self.assertEqual(state["launch"], 1)
                self.assertEqual(state["browser_close"], 1)
                self.assertEqual(state["stop"], 1)
            ok3, out3 = await self._render("c.png")
            self.assertTrue(ok3)
            self.assertTrue(os.path.isfile(out3))
            self.assertEqual(state["launch"], 2)
            self.assertEqual(state["start"], 2)

    async def test_timeout_recycles_browser(self):
        state, package, api = _make_fake_playwright()
        state["slow_screenshot"] = True
        with self._patch_playwright(package, api):
            with mock.patch.object(htmlshot.logger, "warning"):
                ok, _ = await self._render("a.png", timeout=0.05)
            self.assertFalse(ok)
            self.assertEqual(state["launch"], 1)
            self.assertEqual(state["browser_close"], 1)
            self.assertEqual(state["stop"], 1)
            state["slow_screenshot"] = False
            ok2, out2 = await self._render("b.png")
            self.assertTrue(ok2)
            self.assertTrue(os.path.isfile(out2))
            self.assertEqual(state["launch"], 2)


class EngineReadyCacheTest(unittest.TestCase):
    def setUp(self):
        htmlshot.invalidate_engine_cache()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        _make_vendor(self.tmp)
        _make_browser(self.tmp)
        self._env = mock.patch.dict(os.environ, _ENV_CLEAR)
        self._env.start()

    def tearDown(self):
        htmlshot.invalidate_engine_cache()
        self._env.stop()
        self._tmp.cleanup()

    def test_engine_ready_caches_result_between_calls(self):
        with (
            mock.patch.object(engine_install, "vendor_ready", return_value=True) as vr,
            mock.patch.object(engine_install, "browsers_ready", return_value=True) as br,
        ):
            self.assertTrue(htmlshot.engine_ready(self.tmp))
            self.assertTrue(htmlshot.engine_ready(self.tmp))
        self.assertEqual(vr.call_count, 1)
        self.assertEqual(br.call_count, 1)

    def test_explicit_invalidate_forces_reprobe(self):
        with mock.patch.object(engine_install, "vendor_ready", return_value=True):
            with mock.patch.object(
                engine_install, "browsers_ready", return_value=True
            ) as br:
                self.assertTrue(htmlshot.engine_ready(self.tmp))
                self.assertEqual(br.call_count, 1)
            with mock.patch.object(
                engine_install, "browsers_ready", return_value=False
            ) as br_false:
                # 文件未变，键相同会命中旧值；显式失效后必须重新探测
                engine_install.invalidate_engine_cache()
                self.assertFalse(htmlshot.engine_ready(self.tmp))
                self.assertEqual(br_false.call_count, 1)

    def test_uninstall_engine_files_invalidates_engine_cache(self):
        self.assertTrue(htmlshot.engine_ready(self.tmp))
        with mock.patch.object(
            htmlshot,
            "invalidate_engine_cache",
            wraps=htmlshot.invalidate_engine_cache,
        ) as spy:
            result = engine_install.uninstall_engine_files(self.tmp)
        self.assertTrue(result["ok"])
        self.assertTrue(spy.called)
        self.assertFalse(htmlshot.engine_ready(self.tmp))

    def test_start_install_invalidates_engine_cache(self):
        with mock.patch.object(
            htmlshot,
            "invalidate_engine_cache",
            wraps=htmlshot.invalidate_engine_cache,
        ) as spy:
            with mock.patch.object(engine_install, "_run_install", return_value=None):
                started = engine_install.start_install(self.tmp)
                self.assertTrue(started)
                deadline = time.monotonic() + 5.0
                while engine_install.is_installing() and time.monotonic() < deadline:
                    time.sleep(0.02)
        self.assertFalse(engine_install.is_installing())
        # 至少：start_install 启动时一次 + 安装线程结束 finally 一次
        self.assertGreaterEqual(spy.call_count, 2)


def _legacy_split_text(text, limit):
    """优化前的参考实现（逐字符语义基线，仅供等价性对比）。"""
    text = str(text or "")
    if not text:
        return []
    if limit <= 0 or len(text) <= limit:
        return [text]
    chunks = []
    rest = text
    min_soft = max(1, limit // 2)
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut >= min_soft:
            chunks.append(rest[: cut + 1])
            rest = rest[cut + 1 :]
            continue
        cut = window.rfind(" ")
        if cut >= min_soft:
            chunks.append(rest[: cut + 1])
            rest = rest[cut + 1 :]
            continue
        chunks.append(rest[:limit])
        rest = rest[limit:]
    if rest:
        chunks.append(rest)
    return chunks


class SplitTextEquivalenceTest(unittest.TestCase):
    def test_matches_legacy_on_known_cases(self):
        cases = [
            ("", 10),
            ("abc", 10),
            ("line1\nline2\nline3\nline4\n", 12),
            ("a" * 25, 10),
            ("alpha beta gamma delta", 12),
            ("a\n" * 40, 7),
            ("中 文 换\n行 混 排" * 20, 9),
            ("😀" * 50, 11),
            ("x" * 30, 1),
            ("x\ny" * 30, 2),
        ]
        for text, limit in cases:
            self.assertEqual(
                split_text(text, limit),
                _legacy_split_text(text, limit),
                (text, limit),
            )

    def test_matches_legacy_on_random_texts(self):
        rng = random.Random(20261222)
        alphabet = "ab \n\t中文🙂,.;"
        for _ in range(800):
            length = rng.randint(0, 140)
            text = "".join(rng.choice(alphabet) for _ in range(length))
            limit = rng.randint(-2, 26)
            self.assertEqual(
                split_text(text, limit),
                _legacy_split_text(text, limit),
                (repr(text), limit),
            )

    def test_long_text_lossless_and_bounded(self):
        text = ("abc def\n" * 5000) + ("z" * 777)
        chunks = split_text(text, 64)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk) <= 64 for chunk in chunks))


class _MiniTextTransport:
    target_kinds = frozenset({"umo"})
    supports_image = False
    max_text_len = 10

    def __init__(self):
        self.calls = []

    async def send_text(self, target, text):
        self.calls.append(text)
        return SendResult(True)


class SplitTextSinglePassTest(unittest.IsolatedAsyncioTestCase):
    async def test_send_parts_splits_each_text_part_once(self):
        transport = _MiniTextTransport()
        registry = TransportRegistry()
        registry.register(transport)
        service = DeliveryService(
            registry,
            prefs=SimpleNamespace(
                ui_mode="text", button_platforms=[], button_action_timeout=None
            ),
        )
        target = Target(kind="umo", identity="u", umo="u", caps={"text"})
        text = "line one\nline two\nline three\nline four"
        expected_chunks = split_text(text, 10)
        with mock.patch.object(
            delivery_module, "split_text", wraps=delivery_module.split_text
        ) as spy:
            result = await service.send_now(
                target=target,
                rendered=RenderedContent(text=text, form="text_only"),
            )
        self.assertTrue(result.ok)
        # 旧实现会在 _total_units 与 _send_parts 各调一次；现在每个文本片段只分片一次
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(transport.calls, expected_chunks)
        self.assertEqual(result.total_parts, len(expected_chunks))
        self.assertEqual(result.sent_parts, len(expected_chunks))


class _CmdProvider:
    def __init__(self, pid, specs_factory):
        self.id = pid
        self._specs_factory = specs_factory
        self.calls = 0

    def commands(self):
        self.calls += 1
        return self._specs_factory()


def _make_prefs():
    return SimpleNamespace(
        ui_mode="auto",
        button_platforms=[],
        blocked_targets=[],
        group_admin_platforms=[],
    )


def _handler_for(log):
    def handler(event, args):
        log.append(args)
        return "ok"

    return handler


class CommandTableCacheTest(unittest.TestCase):
    def tearDown(self):
        commands_module.invalidate_command_cache()

    def _dispatcher(self, registry):
        return CommandDispatcher(None, registry, _make_prefs())

    def test_command_table_cached_across_matches(self):
        log = []
        provider = _CmdProvider(
            "p1",
            lambda: [CommandSpec("测试命令", aliases=["tc"], handler=_handler_for(log))],
        )
        registry = ProviderRegistry()
        registry.register(provider)
        dispatcher = self._dispatcher(registry)
        match = dispatcher.match("/测试命令 hi")
        self.assertIsNotNone(match)
        self.assertEqual(match.args, "hi")
        self.assertIsNotNone(dispatcher.match("/tc x"))
        self.assertEqual(provider.calls, 1)

        commands_module.invalidate_command_cache()
        self.assertIsNotNone(dispatcher.match("/测试命令 y"))
        self.assertEqual(provider.calls, 2)

        dispatcher.invalidate_command_cache()
        self.assertIsNotNone(dispatcher.match("/测试命令 z"))
        self.assertEqual(provider.calls, 3)

    def test_registry_change_is_detected_without_explicit_invalidation(self):
        provider1 = _CmdProvider(
            "p1", lambda: [CommandSpec("第一命令", handler=_handler_for([]))]
        )
        provider2 = _CmdProvider(
            "p2", lambda: [CommandSpec("第二命令", handler=_handler_for([]))]
        )
        registry = ProviderRegistry()
        registry.register(provider1)
        dispatcher = self._dispatcher(registry)
        self.assertIsNotNone(dispatcher.match("/第一命令"))
        self.assertIsNone(dispatcher.match("/第二命令"))
        registry.register(provider2)
        match = dispatcher.match("/第二命令 x")
        self.assertIsNotNone(match)
        self.assertEqual(match.provider.id, "p2")
        self.assertEqual(match.args, "x")

    def test_ttl_expiry_rebuilds_table(self):
        provider = _CmdProvider(
            "p1", lambda: [CommandSpec("测试命令", handler=_handler_for([]))]
        )
        registry = ProviderRegistry()
        registry.register(provider)
        dispatcher = self._dispatcher(registry)
        with mock.patch.object(commands_module, "COMMAND_TABLE_TTL", 0.0):
            dispatcher.match("/测试命令")
            dispatcher.match("/测试命令")
        self.assertEqual(provider.calls, 2)

    def test_match_order_and_results_match_fresh_dispatcher(self):
        def specs():
            return [
                CommandSpec("查", handler=_handler_for([])),
                CommandSpec("查询油价", handler=_handler_for([])),
                CommandSpec("查询", handler=_handler_for([])),
            ]

        registry1 = ProviderRegistry()
        registry1.register(_CmdProvider("p1", specs))
        cached = self._dispatcher(registry1)
        registry2 = ProviderRegistry()
        registry2.register(_CmdProvider("p1", specs))
        fresh = self._dispatcher(registry2)
        texts = [
            "查询油价 参数",
            "/查询油价 参数",
            "查询abc",
            "查询 参数",
            "查 x",
            "未知命令",
            "",
            "/",
        ]
        # 先触发缓存命中，再与全新分发器逐项比较
        for _ in range(2):
            for text in texts:
                left = cached.match(text)
                right = fresh.match(text)
                self.assertEqual(
                    (
                        left.provider.id if left else None,
                        left.command if left else None,
                        left.args if left else None,
                    ),
                    (
                        right.provider.id if right else None,
                        right.command if right else None,
                        right.args if right else None,
                    ),
                    text,
                )
                self.assertEqual(left is None, right is None, text)
        # 长命令优先：文本以“查询油价”开头时不应被更短的“查/查询”抢先匹配
        matched = cached.match("查询油价 参数")
        self.assertEqual(matched.command, "查询油价")
        self.assertEqual(matched.args, "参数")
        # 未知命令 / 前缀后无空白均不匹配
        self.assertIsNone(cached.match("未知命令"))
        self.assertIsNone(cached.match("查询abc"))


if __name__ == "__main__":
    unittest.main()
