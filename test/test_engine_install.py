import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from types import SimpleNamespace
from unittest import mock

from astrbot.api import web as web_api
from astrbot.api.star import Context
from astrbot_plugin_push_hub import main as plugin_main
from astrbot_plugin_push_hub.hub import engine_install, htmlshot
from astrbot_plugin_push_hub.main import PLUGIN_NAME, PushHubPlugin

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
    _write(os.path.join(data_dir, "vendor", "pyee", "__init__.py"), b"")


def _make_browser(data_dir):
    return _write(
        os.path.join(data_dir, "ms-playwright", "chromium-1230", "chrome-linux", "chrome"),
        b"fake-chrome",
    )


def _wait_unlocked(timeout=5.0):
    deadline = time.monotonic() + timeout
    while engine_install.install_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.02)


class EngineStatusTest(unittest.TestCase):
    def test_not_installed_status_is_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, _ENV_CLEAR):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "not_installed")
            self.assertFalse(status["installed"])
            self.assertFalse(status["vendor_ok"])
            self.assertFalse(status["browser_ok"])
            self.assertEqual(status["libs_missing"], [])
            self.assertEqual(status["size_mb"], 0.0)
            self.assertEqual(status["progress"], 0)
            self.assertEqual(status["log"], [])
            self.assertEqual(status["error"], "")
            # 查询状态不触发安装、不创建目录
            self.assertFalse(engine_install.is_installing())
            self.assertFalse(os.path.exists(os.path.join(tmp, "vendor")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "ms-playwright")))

    def test_vendor_only_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            with mock.patch.dict(os.environ, _ENV_CLEAR):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "incomplete")
            self.assertFalse(status["installed"])
            self.assertTrue(status["vendor_ok"])
            self.assertFalse(status["browser_ok"])

    def test_browser_only_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_browser(tmp)
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "incomplete")
            self.assertFalse(status["installed"])
            self.assertFalse(status["vendor_ok"])
            self.assertTrue(status["browser_ok"])
            self.assertTrue(status["chromium"].endswith("chrome"))

    def test_installed_with_fake_files_reports_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            exe = _make_browser(tmp)
            _write(exe, b"x" * (1024 * 1024))
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "installed")
            self.assertTrue(status["installed"])
            self.assertTrue(status["vendor_ok"])
            self.assertTrue(status["browser_ok"])
            self.assertEqual(status["libs_missing"], [])
            self.assertGreaterEqual(status["size_mb"], 1.0)
            self.assertEqual(status["progress"], 100)

    def test_online_layout_prefers_headless_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)
            shell = _write(
                os.path.join(
                    tmp,
                    "ms-playwright",
                    "chromium_headless_shell-1161",
                    "chrome-headless-shell-linux64",
                    "chrome-headless-shell",
                ),
                b"shell",
            )
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "installed")
            self.assertEqual(status["chromium"], shell)

    def test_missing_system_libs_marks_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install,
                    "_ldd_missing",
                    return_value=["libnss3.so", "libnspr4.so"],
                ),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "incomplete")
            self.assertFalse(status["installed"])
            self.assertEqual(status["libs_missing"], ["libnss3.so", "libnspr4.so"])

    def test_ldd_missing_parses_not_found_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = _write(os.path.join(tmp, "chrome"), b"x")
            output = (
                "linux-vdso.so.1 (0x00007ffd)\n"
                "\tlibnss3.so => not found\n"
                "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6\n"
                "\tlibnspr4.so => not found\n"
            )
            fake = SimpleNamespace(stdout=output, returncode=0)
            engine_install._clear_ldd_cache()
            with (
                mock.patch.object(engine_install.sys, "platform", "linux"),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=fake
                ) as run,
            ):
                first = engine_install._ldd_missing(exe)
                second = engine_install._ldd_missing(exe)
            self.assertEqual(first, ["libnss3.so", "libnspr4.so"])
            self.assertEqual(second, first)
            run.assert_called_once()
            engine_install._clear_ldd_cache()

    def test_ldd_skipped_on_non_linux_and_when_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = _write(os.path.join(tmp, "chrome"), b"x")
            engine_install._clear_ldd_cache()
            with (
                mock.patch.object(engine_install.sys, "platform", "win32"),
                mock.patch.object(engine_install.subprocess, "run") as run,
            ):
                self.assertEqual(engine_install._ldd_missing(exe), [])
            run.assert_not_called()
            with (
                mock.patch.object(engine_install.sys, "platform", "linux"),
                mock.patch.object(
                    engine_install.subprocess, "run", side_effect=FileNotFoundError
                ),
            ):
                self.assertEqual(engine_install._ldd_missing(exe), [])

    def test_engine_ready_checks_vendor_browser_and_libs(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, _ENV_CLEAR):
                self.assertFalse(htmlshot.engine_ready(tmp))
                _make_vendor(tmp)
                self.assertFalse(htmlshot.engine_ready(tmp))
                _make_browser(tmp)
                with mock.patch.object(engine_install, "_ldd_missing", return_value=[]):
                    self.assertTrue(htmlshot.engine_ready(tmp))
                # ldd 结果变化绕过了路径+mtime 键（文件未变），需显式失效缓存再验证
                htmlshot.invalidate_engine_cache()
                with mock.patch.object(
                    engine_install, "_ldd_missing", return_value=["libnss3.so"]
                ):
                    self.assertFalse(htmlshot.engine_ready(tmp))
                htmlshot.invalidate_engine_cache()

    def test_engine_ready_and_status_support_env_vendor_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom_vendor = os.path.join(tmp, "custom-vendor")
            _write(os.path.join(custom_vendor, "playwright", "__init__.py"), b"")
            _make_browser(tmp)
            env = {
                "PUSH_HUB_HTML_VENDOR": custom_vendor,
                "PLAYWRIGHT_BROWSERS_PATH": "",
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
            ):
                self.assertTrue(htmlshot.engine_ready(tmp))
                status = engine_install.engine_status(tmp)
            self.assertTrue(status["vendor_ok"])
            self.assertEqual(status["vendor_dir"], custom_vendor)
            self.assertEqual(status["state"], "installed")

    def test_broken_vendor_without_package_files_is_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "vendor", "playwright"))
            _make_browser(tmp)
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
                self.assertFalse(htmlshot.engine_ready(tmp))
            self.assertEqual(status["state"], "incomplete")
            self.assertFalse(status["vendor_ok"])


class EngineInstallOrchestrationTest(unittest.TestCase):
    def test_install_thread_shares_state_and_single_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            entered = threading.Event()
            gate = threading.Event()

            def fake_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                entered.set()
                gate.wait(3.0)
                _make_vendor(root)
                log("模拟 wheel 安装完成")

            def fake_chromium(vendor_dir, browsers_dir, cancel_event, log):
                _write(
                    os.path.join(browsers_dir, "chromium-1230", "chrome-linux", "chrome"),
                    b"x" * 2048,
                )
                log("模拟 Chromium 下载完成")

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=fake_wheels
                ),
                mock.patch.object(
                    engine_install, "_install_chromium", side_effect=fake_chromium
                ),
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                self.assertTrue(entered.wait(2.0))
                self.assertTrue(engine_install.is_installing())
                # 同一时刻只允许一个安装
                self.assertFalse(engine_install.start_install(tmp))
                mid = engine_install.engine_status(tmp)
                self.assertEqual(mid["state"], "installing")
                self.assertFalse(mid["installed"])
                self.assertEqual(mid["stage"], "下载并安装 Playwright 组件")
                self.assertGreaterEqual(mid["progress"], 8)
                gate.set()
                _wait_unlocked()
                self.assertFalse(engine_install.is_installing())
                with mock.patch.object(engine_install, "_ldd_missing", return_value=[]):
                    done = engine_install.engine_status(tmp)
                self.assertEqual(done["state"], "installed")
                self.assertTrue(done["installed"])
                self.assertEqual(done["progress"], 100)
                self.assertEqual(done["stage"], "完成")
                self.assertIn("模拟 wheel 安装完成", done["log"])
                self.assertIn("模拟 Chromium 下载完成", done["log"])
                self.assertFalse(
                    os.path.exists(os.path.join(tmp, engine_install.INSTALL_TMP_NAME))
                )

    def test_install_failure_records_error_and_log_tail(self):
        with tempfile.TemporaryDirectory() as tmp:

            def failing_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                log("连接镜像失败，准备回退官方源")
                raise RuntimeError("network boom")

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=failing_wheels
                ),
                mock.patch.object(engine_install, "_install_chromium") as chrom,
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp, mirror="aliyun"))
                _wait_unlocked()
                chrom.assert_not_called()
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "failed")
            self.assertFalse(status["installed"])
            self.assertIn("network boom", status["error"])
            self.assertEqual(status["stage"], "失败")
            self.assertTrue(status["log"])
            self.assertIn("network boom", status["log"][-1])
            self.assertIn("连接镜像失败", "\n".join(status["log"]))
            engine_install.uninstall_engine_files(tmp)

    def test_cancel_install_stops_before_next_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            entered = threading.Event()
            gate = threading.Event()

            def blocking_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                entered.set()
                gate.wait(3.0)

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=blocking_wheels
                ),
                mock.patch.object(
                    engine_install,
                    "_install_chromium",
                    side_effect=AssertionError("取消后不应继续下载 Chromium"),
                ) as chrom,
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                self.assertTrue(entered.wait(2.0))
                self.assertTrue(engine_install.cancel_install())
                gate.set()
                _wait_unlocked()
                chrom.assert_not_called()
                status = engine_install.engine_status(tmp)
            self.assertNotEqual(status["state"], "installing")
            self.assertFalse(status["installed"])

    def test_cleanup_cancels_active_install_before_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "plugin_data")
            os.makedirs(data_dir)
            _write(os.path.join(data_dir, "hub.db"), b"business-db")
            _make_vendor(data_dir)
            plugin_dir = os.path.join(tmp, "removed_plugin")
            entered = threading.Event()
            gate = threading.Event()

            def blocking_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                entered.set()
                gate.wait(3.0)

            result_box = {}

            def run_cleanup():
                result_box["result"] = engine_install.cleanup_if_plugin_uninstalled(
                    plugin_dir, data_dir, wait_seconds=0.1, poll_interval=0.05
                )

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=blocking_wheels
                ),
                mock.patch.object(
                    engine_install,
                    "_install_chromium",
                    side_effect=AssertionError("取消后不应继续下载 Chromium"),
                ) as chrom,
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
            ):
                self.assertTrue(engine_install.start_install(data_dir))
                self.assertTrue(entered.wait(2.0))
                worker = threading.Thread(target=run_cleanup)
                worker.start()
                time.sleep(0.25)
                gate.set()
                worker.join(5.0)
                self.assertFalse(worker.is_alive())
                chrom.assert_not_called()
                result = result_box.get("result") or {}
                self.assertTrue(result.get("ok"))
                self.assertFalse(os.path.exists(os.path.join(data_dir, "vendor")))
                self.assertFalse(os.path.exists(os.path.join(data_dir, "ms-playwright")))
                self.assertTrue(os.path.isfile(os.path.join(data_dir, "hub.db")))
                self.assertFalse(engine_install.is_installing())
            engine_install.uninstall_engine_files(data_dir)

    def test_cleanup_aborts_when_install_still_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "plugin_data")
            os.makedirs(data_dir)
            _make_vendor(data_dir)
            plugin_dir = os.path.join(tmp, "removed_plugin")
            entered = threading.Event()
            gate = threading.Event()

            def blocking_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                entered.set()
                gate.wait(3.0)

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=blocking_wheels
                ),
                mock.patch.object(
                    engine_install,
                    "_install_chromium",
                    side_effect=AssertionError("不应继续下载 Chromium"),
                ),
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
            ):
                self.assertTrue(engine_install.start_install(data_dir))
                self.assertTrue(entered.wait(2.0))
                try:
                    result = engine_install.cleanup_if_plugin_uninstalled(
                        plugin_dir,
                        data_dir,
                        wait_seconds=0.05,
                        poll_interval=0.02,
                        install_wait_seconds=0.15,
                    )
                    self.assertTrue(os.path.isdir(os.path.join(data_dir, "vendor")))
                finally:
                    gate.set()
                    _wait_unlocked()
                self.assertFalse(result.get("ok"))
                self.assertTrue(result.get("skipped"))
                self.assertEqual(result.get("reason"), "install_active")
            engine_install.uninstall_engine_files(data_dir)

    def test_cleanup_skips_when_plugin_reactivated(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = os.path.join(tmp, "removed_plugin")
            data_dir = os.path.join(tmp, "plugin_data")
            _make_vendor(data_dir)
            # 卸载清理刚完成代次采样后、删除前，新插件实例被激活（重装/热重载）
            with mock.patch.object(
                engine_install,
                "cancel_install",
                side_effect=lambda: engine_install.mark_plugin_active(data_dir),
            ):
                result = engine_install.cleanup_if_plugin_uninstalled(
                    plugin_dir, data_dir, wait_seconds=0.05, poll_interval=0.02
                )
            self.assertTrue(result.get("skipped"))
            self.assertEqual(result.get("reason"), "plugin_reactivated")
            self.assertTrue(os.path.isdir(os.path.join(data_dir, "vendor")))

    def test_cleanup_skips_when_plugin_dir_reappears_before_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = os.path.join(tmp, "removed_plugin")
            data_dir = os.path.join(tmp, "plugin_data")
            _make_vendor(data_dir)
            with mock.patch.object(
                engine_install,
                "cancel_install",
                side_effect=lambda: os.makedirs(plugin_dir, exist_ok=True),
            ):
                result = engine_install.cleanup_if_plugin_uninstalled(
                    plugin_dir, data_dir, wait_seconds=0.05, poll_interval=0.02
                )
            self.assertTrue(result.get("skipped"))
            self.assertEqual(result.get("reason"), "plugin_dir_exists")
            self.assertTrue(os.path.isdir(os.path.join(data_dir, "vendor")))

    def test_uninstall_and_install_are_mutually_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "plugin_data")
            os.makedirs(data_dir)
            _make_vendor(data_dir)
            entered = threading.Event()
            gate = threading.Event()

            def blocking_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                entered.set()
                gate.wait(3.0)

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=blocking_wheels
                ),
                mock.patch.object(engine_install, "_install_chromium"),
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
            ):
                self.assertTrue(engine_install.start_install(data_dir))
                self.assertTrue(entered.wait(2.0))
                try:
                    result = engine_install.uninstall_engine_files(data_dir)
                    self.assertFalse(result["ok"])
                    self.assertIn("正在安装中", result["errors"][0])
                    self.assertTrue(os.path.isdir(os.path.join(data_dir, "vendor")))
                finally:
                    gate.set()
                    _wait_unlocked()

            self.assertTrue(engine_install._UNINSTALL_LOCK.acquire(blocking=False))
            try:
                self.assertFalse(engine_install.start_install(data_dir))
            finally:
                engine_install._UNINSTALL_LOCK.release()
            self.assertFalse(engine_install.install_lock.locked())
            engine_install.uninstall_engine_files(data_dir)


class WheelHelpersTest(unittest.TestCase):
    def test_select_wheel_playwright_matches_arch_and_version(self):
        files = [
            "playwright-1.66.1-py3-none-manylinux1_aarch64.whl",
            "playwright-1.66.1-py3-none-manylinux1_x86_64.whl",
            "playwright-1.65.0-py3-none-manylinux1_x86_64.whl",
            "playwright-1.66.1-py3-none-win_amd64.whl",
        ]
        with mock.patch.object(engine_install.platform, "machine", return_value="x86_64"):
            self.assertEqual(
                engine_install._select_wheel("playwright", files),
                "playwright-1.66.1-py3-none-manylinux1_x86_64.whl",
            )

    def test_select_wheel_pyee_and_typing_extensions_any(self):
        files = [
            "pyee-12.0.0-py3-none-any.whl",
            "pyee-13.0.0-py3-none-any.whl",
            "pyee-13.0.0-py3-none-win_amd64.whl",
        ]
        self.assertEqual(
            engine_install._select_wheel("pyee", files),
            "pyee-13.0.0-py3-none-any.whl",
        )
        ext = [
            "typing_extensions-4.12.2-py3-none-any.whl",
            "typing_extensions-4.13.0-py3-none-any.whl",
        ]
        self.assertEqual(
            engine_install._select_wheel("typing_extensions", ext),
            "typing_extensions-4.13.0-py3-none-any.whl",
        )

    def test_select_wheel_greenlet_matches_current_cpython(self):
        tag = f"cp{sys.version_info[0]}{sys.version_info[1]}"
        match = f"greenlet-3.2.4-{tag}-{tag}-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"
        files = [
            "greenlet-3.2.4-cp39-cp39-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            match,
        ]
        with mock.patch.object(engine_install.platform, "machine", return_value="x86_64"):
            self.assertEqual(engine_install._select_wheel("greenlet", files), match)

    def test_select_wheel_returns_empty_when_no_match(self):
        self.assertEqual(
            engine_install._select_wheel(
                "playwright", ["playwright-1.66.1-py3-none-win_amd64.whl"]
            ),
            "",
        )
        self.assertEqual(engine_install._select_wheel("playwright", []), "")

    def test_resolve_wheel_parses_simple_index(self):
        old_sha = "1" * 64
        new_sha = "2" * 64
        index_html = (
            "<html><body>"
            f'<a href="../../packages/ab/pyee-12.0.0-py3-none-any.whl#sha256={old_sha}">old</a>'
            '<a href="https://mirrors.aliyun.com/packages/ab/'
            f'pyee-13.0.0-py3-none-any.whl#sha256={new_sha}">new</a>'
            '<a href="https://mirrors.aliyun.com/packages/ab/pyee-13.0.0.tar.gz">sdist</a>'
            "</body></html>"
        )
        with mock.patch.object(
            engine_install, "_fetch_text", return_value=index_html
        ) as fetch:
            name, url, sha256 = engine_install._resolve_wheel(
                "https://mirrors.aliyun.com/pypi/simple/", "pyee"
            )
        self.assertEqual(name, "pyee-13.0.0-py3-none-any.whl")
        self.assertEqual(
            url,
            "https://mirrors.aliyun.com/packages/ab/pyee-13.0.0-py3-none-any.whl",
        )
        self.assertEqual(sha256, new_sha)
        self.assertEqual(
            fetch.call_args.args[0],
            "https://mirrors.aliyun.com/pypi/simple/pyee/",
        )

    @staticmethod
    def _make_wheel(path, entries):
        with zipfile.ZipFile(path, "w") as archive:
            for name, payload in entries.items():
                archive.writestr(name, payload)

    def test_install_wheel_extracts_and_replaces_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            tmp_dir = os.path.join(tmp, "tmp")
            os.makedirs(tmp_dir)
            _write(os.path.join(vendor, "playwright", "__init__.py"), b"old")
            _write(os.path.join(vendor, "playwright", "stale.py"), b"stale")
            wheel = os.path.join(tmp, "playwright-1.66.1-py3-none-manylinux1_x86_64.whl")
            self._make_wheel(
                wheel,
                {
                    "playwright/__init__.py": b"new",
                    "playwright/async_api/__init__.py": b"async",
                    "playwright-1.66.1.dist-info/METADATA": b"Name: playwright",
                },
            )
            logs = []
            engine_install._install_wheel(wheel, vendor, tmp_dir, logs.append)
            with open(os.path.join(vendor, "playwright", "__init__.py"), "rb") as handle:
                self.assertEqual(handle.read(), b"new")
            self.assertTrue(
                os.path.isfile(
                    os.path.join(vendor, "playwright", "async_api", "__init__.py")
                )
            )
            self.assertTrue(
                os.path.isdir(os.path.join(vendor, "playwright-1.66.1.dist-info"))
            )
            self.assertFalse(os.path.isfile(os.path.join(vendor, "playwright", "stale.py")))
            self.assertEqual(os.listdir(tmp_dir), [])

    def test_install_wheel_honors_cancel_before_extract(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            tmp_dir = os.path.join(tmp, "tmp")
            os.makedirs(tmp_dir)
            wheel = os.path.join(tmp, "pkg-1.0-py3-none-any.whl")
            self._make_wheel(wheel, {"pkg/__init__.py": b"new"})
            event = threading.Event()
            event.set()
            with self.assertRaises(engine_install._InstallCancelled):
                engine_install._install_wheel(wheel, vendor, tmp_dir, None, event)
            self.assertFalse(os.path.exists(os.path.join(vendor, "pkg")))
            self.assertEqual(os.listdir(tmp_dir), [])

    def test_install_wheel_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            tmp_dir = os.path.join(tmp, "tmp")
            os.makedirs(tmp_dir)
            wheel = os.path.join(tmp, "evil-1.0-py3-none-any.whl")
            self._make_wheel(wheel, {"../evil.txt": b"boom"})
            with self.assertRaises(RuntimeError):
                engine_install._install_wheel(wheel, vendor, tmp_dir, None)
            self.assertFalse(os.path.exists(os.path.join(tmp, "evil.txt")))
            self.assertFalse(os.path.exists(os.path.join(vendor, "evil.txt")))

    def test_download_file_validates_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")

            class FakeResp:
                def __init__(self, data):
                    self._bio = io.BytesIO(data)
                    self.headers = {"Content-Length": str(len(data))}

                def read(self, size=-1):
                    return self._bio.read(size)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            url = "https://files.pythonhosted.org/packages/pkg.whl"
            with mock.patch.object(
                engine_install, "_open_download", return_value=FakeResp(b"tiny")
            ):
                with self.assertRaises(RuntimeError):
                    engine_install._download_file(url, dest, timeout=5)
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(dest + ".part"))

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                archive.writestr("pkg/__init__.py", b"x" * 2048)
            payload = buf.getvalue()
            with mock.patch.object(
                engine_install,
                "_open_download",
                return_value=FakeResp(payload),
            ):
                engine_install._download_file(url, dest, timeout=5)
            self.assertTrue(zipfile.is_zipfile(dest))


class DownloadSecurityTest(unittest.TestCase):
    @staticmethod
    def _zip_payload():
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("pkg/__init__.py", b"x" * 2048)
        return buf.getvalue()

    @staticmethod
    def _fake_resp(data):
        class FakeResp:
            def __init__(self):
                self._bio = io.BytesIO(data)
                self.headers = {"Content-Length": str(len(data))}

            def read(self, size=-1):
                return self._bio.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return FakeResp()

    def test_validate_download_url_enforces_https_allowlist_and_port(self):
        for url in (
            "https://mirrors.aliyun.com/packages/pyee.whl",
            "https://pypi.org/simple/pyee/",
            "https://files.pythonhosted.org/packages/pyee.whl",
            "https://cdn.npmmirror.com/binaries/playwright/x.zip",
        ):
            self.assertEqual(engine_install._validate_download_url(url), url)
        for bad in (
            "http://mirrors.aliyun.com/packages/pyee.whl",
            "https://evil.example/packages/pyee.whl",
            "https://mirrors.aliyun.com.evil.example/pyee.whl",
            "https://user:pass@mirrors.aliyun.com/packages/pyee.whl",
            "https://mirrors.aliyun.com:8443/packages/pyee.whl",
            "ftp://mirrors.aliyun.com/packages/pyee.whl",
            "",
        ):
            with self.assertRaises(RuntimeError):
                engine_install._validate_download_url(bad)

    def test_fetch_text_rejects_disallowed_url_before_opening(self):
        with mock.patch.object(
            engine_install.urllib.request, "build_opener"
        ) as opener_mock:
            for url in (
                "http://mirrors.aliyun.com/pypi/simple/pyee/",
                "https://evil.example/pypi/simple/pyee/",
            ):
                with self.assertRaises(RuntimeError):
                    engine_install._fetch_text(url, 5)
        opener_mock.assert_not_called()

    def test_resolve_wheel_rejects_base_and_candidate_outside_allowlist(self):
        with mock.patch.object(engine_install, "_fetch_text") as fetch:
            with self.assertRaises(RuntimeError):
                engine_install._resolve_wheel(
                    "http://mirrors.aliyun.com/pypi/simple/", "pyee"
                )
        fetch.assert_not_called()

        sha = "a" * 64
        for href in (
            f"https://evil.example/pyee-13.0.0-py3-none-any.whl#sha256={sha}",
            f"http://mirrors.aliyun.com/packages/pyee-13.0.0-py3-none-any.whl#sha256={sha}",
        ):
            index_html = f'<a href="{href}">evil</a>'
            with mock.patch.object(engine_install, "_fetch_text", return_value=index_html):
                with self.assertRaises(RuntimeError):
                    engine_install._resolve_wheel(
                        "https://mirrors.aliyun.com/pypi/simple/", "pyee"
                    )

    def test_redirect_handler_revalidates_each_target(self):
        req = urllib.request.Request(
            "https://pypi.org/simple/pyee/", headers={"User-Agent": "ua"}
        )
        handler = engine_install._ValidatedRedirectHandler()
        for bad in (
            "https://evil.example/pyee.whl",
            "http://files.pythonhosted.org/packages/pyee.whl",
            "https://files.pythonhosted.org:8443/packages/pyee.whl",
        ):
            with self.assertRaises(RuntimeError):
                handler.redirect_request(req, None, 302, "Found", {}, bad)
        allowed = handler.redirect_request(
            req,
            None,
            302,
            "Found",
            {},
            "https://files.pythonhosted.org/packages/pyee.whl",
        )
        self.assertEqual(
            allowed.full_url, "https://files.pythonhosted.org/packages/pyee.whl"
        )

    def test_download_file_rejects_disallowed_url_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with mock.patch.object(engine_install, "_open_download") as open_mock:
                for url in (
                    "http://files.pythonhosted.org/packages/pkg.whl",
                    "https://evil.example/pkg.whl",
                ):
                    with self.assertRaises(RuntimeError):
                        engine_install._download_file(url, dest, timeout=5)
            open_mock.assert_not_called()
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(dest + ".part"))

    def test_download_file_verifies_sha256_and_cleans_on_mismatch(self):
        payload = self._zip_payload()
        good_sha = hashlib.sha256(payload).hexdigest()
        url = "https://files.pythonhosted.org/packages/pkg.whl"
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with mock.patch.object(
                engine_install,
                "_open_download",
                return_value=self._fake_resp(payload),
            ):
                with self.assertRaises(RuntimeError):
                    engine_install._download_file(url, dest, timeout=5, sha256="0" * 64)
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(dest + ".part"))

            with mock.patch.object(
                engine_install,
                "_open_download",
                return_value=self._fake_resp(payload),
            ):
                with self.assertRaises(RuntimeError):
                    engine_install._download_file(url, dest, timeout=5, sha256="deadbeef")
            self.assertFalse(os.path.exists(dest))

            with mock.patch.object(
                engine_install,
                "_open_download",
                return_value=self._fake_resp(payload),
            ):
                engine_install._download_file(url, dest, timeout=5, sha256=good_sha.upper())
            self.assertTrue(zipfile.is_zipfile(dest))

    def test_install_wheels_passes_index_digest_and_installs(self):
        resolved = {
            "playwright": (
                "playwright-1.66.1-py3-none-manylinux1_x86_64.whl",
                "https://mirrors.aliyun.com/packages/playwright.whl",
                "a" * 64,
            ),
            "pyee": (
                "pyee-13.0.0-py3-none-any.whl",
                "https://mirrors.aliyun.com/packages/pyee.whl",
                "b" * 64,
            ),
        }
        downloads = []

        def fake_resolve(base_url, pkg):
            return resolved[pkg]

        def fake_download(url, dest, *, timeout, cancel_event=None, sha256=""):
            downloads.append((url, sha256))
            pkg = "playwright" if "playwright" in url else "pyee"
            with zipfile.ZipFile(dest, "w") as archive:
                archive.writestr(f"{pkg}/__init__.py", b"")

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "data")
            vendor = os.path.join(root, "vendor")
            tmp_dir = os.path.join(root, engine_install.INSTALL_TMP_NAME)
            os.makedirs(tmp_dir)
            try:
                with (
                    mock.patch.object(
                        engine_install, "_module_available", return_value=True
                    ),
                    mock.patch.object(
                        engine_install, "_resolve_wheel", side_effect=fake_resolve
                    ),
                    mock.patch.object(
                        engine_install,
                        "_download_file",
                        side_effect=fake_download,
                    ),
                ):
                    engine_install._install_wheels(
                        root, vendor, tmp_dir, "aliyun", None, lambda _line: None
                    )
            finally:
                engine_install._clear_status(root)
            self.assertEqual(
                downloads,
                [
                    (
                        "https://mirrors.aliyun.com/packages/playwright.whl",
                        "a" * 64,
                    ),
                    (
                        "https://mirrors.aliyun.com/packages/pyee.whl",
                        "b" * 64,
                    ),
                ],
            )
            self.assertTrue(
                os.path.isfile(os.path.join(vendor, "playwright", "__init__.py"))
            )
            self.assertTrue(os.path.isfile(os.path.join(vendor, "pyee", "__init__.py")))

    def test_run_streaming_collects_lines_and_times_out(self):
        cmd = [sys.executable, "-c", "print('line1'); print('line2')"]
        rc, lines = engine_install._run_streaming(
            cmd,
            env=os.environ.copy(),
            timeout=15,
            cancel_event=None,
            on_line=None,
        )
        self.assertEqual(rc, 0)
        self.assertIn("line1", lines)
        self.assertIn("line2", lines)

        slow = [sys.executable, "-c", "import time; time.sleep(5)"]
        with self.assertRaises(subprocess.TimeoutExpired):
            engine_install._run_streaming(
                slow,
                env=os.environ.copy(),
                timeout=0.3,
                cancel_event=None,
                on_line=None,
            )


class EngineUninstallTest(unittest.TestCase):
    def test_uninstall_deletes_only_engine_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)
            _write(os.path.join(tmp, engine_install.INSTALL_TMP_NAME, "a.part"), b"tmp")
            _write(os.path.join(tmp, "hub.db"), b"business-db")
            _write(os.path.join(tmp, "hub.db-wal"), b"wal")
            _write(
                os.path.join(tmp, "provider_data", "oil_price", "posters", "a.png"),
                b"img",
            )
            result = engine_install.uninstall_engine_files(tmp)
            self.assertTrue(result["ok"])
            self.assertEqual(result["errors"], [])
            self.assertEqual(len(result["removed"]), 3)
            self.assertFalse(os.path.exists(os.path.join(tmp, "vendor")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "ms-playwright")))
            self.assertFalse(
                os.path.exists(os.path.join(tmp, engine_install.INSTALL_TMP_NAME))
            )
            self.assertTrue(os.path.isfile(os.path.join(tmp, "hub.db")))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "hub.db-wal")))
            self.assertTrue(
                os.path.isfile(
                    os.path.join(tmp, "provider_data", "oil_price", "posters", "a.png")
                )
            )

    def test_uninstall_records_delete_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)
            real_rmtree = engine_install.shutil.rmtree

            def fake_rmtree(path, *args, **kwargs):
                if os.path.basename(path) == "vendor":
                    raise PermissionError("locked")
                return real_rmtree(path, *args, **kwargs)

            with mock.patch.object(
                engine_install.shutil, "rmtree", side_effect=fake_rmtree
            ):
                result = engine_install.uninstall_engine_files(tmp)
            self.assertFalse(result["ok"])
            self.assertTrue(result["errors"])
            self.assertIn("locked", result["errors"][0])
            self.assertTrue(os.path.isdir(os.path.join(tmp, "vendor")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "ms-playwright")))

    def test_uninstall_invalid_data_dir(self):
        result = engine_install.uninstall_engine_files("")
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"])

    def test_cleanup_skips_when_plugin_dir_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = os.path.join(tmp, "plugin")
            os.makedirs(plugin_dir)
            data_dir = os.path.join(tmp, "plugin_data")
            _make_vendor(data_dir)
            _make_browser(data_dir)
            _write(os.path.join(data_dir, "hub.db"), b"business-db")
            started = time.monotonic()
            result = engine_install.cleanup_if_plugin_uninstalled(
                plugin_dir, data_dir, wait_seconds=0.2, poll_interval=0.05
            )
            elapsed = time.monotonic() - started
            self.assertTrue(result.get("skipped"))
            self.assertEqual(result.get("reason"), "plugin_dir_exists")
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertTrue(os.path.isdir(os.path.join(data_dir, "vendor")))
            self.assertTrue(os.path.isdir(os.path.join(data_dir, "ms-playwright")))
            self.assertTrue(os.path.isfile(os.path.join(data_dir, "hub.db")))

    def test_cleanup_deletes_engine_files_when_plugin_dir_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = os.path.join(tmp, "removed_plugin")
            data_dir = os.path.join(tmp, "plugin_data")
            _make_vendor(data_dir)
            _make_browser(data_dir)
            _write(os.path.join(data_dir, "hub.db"), b"business-db")
            _write(
                os.path.join(data_dir, "provider_data", "oil_price", "posters", "a.png"),
                b"img",
            )
            result = engine_install.cleanup_if_plugin_uninstalled(
                plugin_dir, data_dir, wait_seconds=0.1, poll_interval=0.05
            )
            self.assertTrue(result["ok"])
            removed_names = {os.path.basename(path) for path in result["removed"]}
            self.assertEqual(removed_names, {"vendor", "ms-playwright"})
            self.assertFalse(os.path.exists(os.path.join(data_dir, "vendor")))
            self.assertFalse(os.path.exists(os.path.join(data_dir, "ms-playwright")))
            self.assertTrue(os.path.isfile(os.path.join(data_dir, "hub.db")))
            self.assertTrue(
                os.path.isfile(
                    os.path.join(data_dir, "provider_data", "oil_price", "posters", "a.png")
                )
            )

    def test_spawn_uninstall_cleanup_runs_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = os.path.join(tmp, "plugin")
            os.makedirs(plugin_dir)
            data_dir = os.path.join(tmp, "plugin_data")
            _make_vendor(data_dir)
            thread = engine_install.spawn_uninstall_cleanup(
                plugin_dir, data_dir, wait_seconds=0.1, poll_interval=0.05
            )
            self.assertTrue(thread.daemon)
            thread.join(3.0)
            self.assertFalse(thread.is_alive())
            self.assertTrue(os.path.isdir(os.path.join(data_dir, "vendor")))


class EngineWebApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PUSH_HUB_TEST_DATA_ROOT"] = self.tmp.name
        self.config = {"hub": {}, "providers": {}}
        self.context = Context()
        self.spawn_patch = mock.patch.object(engine_install, "spawn_uninstall_cleanup")
        self.spawn_mock = self.spawn_patch.start()
        self.plugin = PushHubPlugin(self.context, self.config)
        web_api.request.reset()

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.spawn_patch.stop()
        web_api.request.reset()
        os.environ.pop("PUSH_HUB_TEST_DATA_ROOT", None)
        self.tmp.cleanup()

    @staticmethod
    def _json(resp):
        return json.loads(resp.body.decode("utf-8"))

    def test_routes_registered(self):
        status_key = (f"/{PLUGIN_NAME}/poster-engine/status", "GET")
        install_key = (f"/{PLUGIN_NAME}/poster-engine/install", "POST")
        remove_key = (f"/{PLUGIN_NAME}/poster-engine/remove", "POST")
        routes = self.context.web_routes
        self.assertIn(status_key, routes)
        self.assertIn(install_key, routes)
        self.assertIn(remove_key, routes)
        self.assertEqual(routes[status_key][0], self.plugin._web_poster_engine_status)
        self.assertEqual(routes[install_key][0], self.plugin._web_poster_engine_install)
        self.assertEqual(routes[remove_key][0], self.plugin._web_poster_engine_remove)

    async def test_plugin_init_does_not_install_engine(self):
        self.spawn_mock.assert_not_called()
        self.assertFalse(engine_install.is_installing())
        self.assertFalse(os.path.exists(os.path.join(self.plugin.data_dir, "vendor")))
        self.assertFalse(
            os.path.exists(os.path.join(self.plugin.data_dir, "ms-playwright"))
        )

    async def test_status_endpoint_wraps_engine_status(self):
        fake = {
            "state": "not_installed",
            "installed": False,
            "vendor_ok": False,
            "browser_ok": False,
            "libs_missing": [],
            "size_mb": 0.0,
            "progress": 0,
            "stage": "",
            "log": [],
            "error": "",
        }
        with mock.patch.object(
            engine_install, "engine_status", return_value=fake
        ) as status_mock:
            resp = await self.plugin._web_poster_engine_status()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["engine"], fake)
        status_mock.assert_called_once_with(self.plugin.data_dir)

    async def test_status_endpoint_never_triggers_install(self):
        with (
            mock.patch.dict(os.environ, _ENV_CLEAR),
            mock.patch.object(engine_install, "start_install") as start_mock,
        ):
            resp = await self.plugin._web_poster_engine_status()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(payload["engine"]["state"], "not_installed")
        start_mock.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.plugin.data_dir, "vendor")))

    async def test_install_endpoint_starts_with_mirror(self):
        web_api.request._json_payload = {"mirror": "aliyun"}
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["started"])
        start_mock.assert_called_once_with(self.plugin.data_dir, mirror="aliyun")

    async def test_install_endpoint_default_and_invalid_mirror(self):
        web_api.request._json_payload = None
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 200)
        start_mock.assert_called_once_with(self.plugin.data_dir, mirror="auto")

        web_api.request._json_payload = {"mirror": "http://evil.example/"}
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 400)
        start_mock.assert_not_called()

    async def test_install_endpoint_conflict_when_installing(self):
        web_api.request._json_payload = {}
        with mock.patch.object(
            engine_install, "start_install", return_value=False
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 409)
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertIn("正在安装中", payload["error"])
        start_mock.assert_called_once()

        with (
            mock.patch.object(engine_install, "is_installing", return_value=True),
            mock.patch.object(engine_install, "start_install") as start_mock,
        ):
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 409)
        start_mock.assert_not_called()

    async def test_remove_endpoint_calls_uninstall(self):
        fake = {"ok": True, "removed": ["vendor"], "errors": [], "freed_mb": 1.2}
        with (
            mock.patch.object(engine_install, "is_installing", return_value=False),
            mock.patch.object(
                engine_install, "uninstall_engine_files", return_value=fake
            ) as uninstall_mock,
        ):
            resp = await self.plugin._web_poster_engine_remove()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["removed"], ["vendor"])
        uninstall_mock.assert_called_once_with(self.plugin.data_dir)

    async def test_remove_endpoint_rejects_while_installing_and_reports_failure(self):
        with (
            mock.patch.object(engine_install, "is_installing", return_value=True),
            mock.patch.object(engine_install, "uninstall_engine_files") as uninstall_mock,
        ):
            resp = await self.plugin._web_poster_engine_remove()
        self.assertEqual(resp.status_code, 409)
        uninstall_mock.assert_not_called()

        with (
            mock.patch.object(engine_install, "is_installing", return_value=False),
            mock.patch.object(
                engine_install,
                "uninstall_engine_files",
                return_value={"ok": False, "removed": [], "errors": ["boom"]},
            ),
        ):
            resp = await self.plugin._web_poster_engine_remove()
        self.assertEqual(resp.status_code, 500)

    async def test_terminate_spawns_uninstall_cleanup_once(self):
        await self.plugin.terminate()
        await self.plugin.terminate()
        expected_plugin_dir = os.path.dirname(os.path.abspath(plugin_main.__file__))
        self.spawn_mock.assert_called_once_with(expected_plugin_dir, self.plugin.data_dir)


if __name__ == "__main__":
    unittest.main()
