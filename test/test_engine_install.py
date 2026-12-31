import hashlib
import io
import json
import os
import re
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
    "PLAYWRIGHT_NODEJS_PATH": "",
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
            for name in ("components", "browser"):
                self.assertEqual(status["stages"][name]["state"], "pending")
                self.assertEqual(status["stages"][name]["progress"], 0)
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
            for name in ("components", "browser"):
                self.assertEqual(status["stages"][name]["state"], "done")
                self.assertEqual(status["stages"][name]["progress"], 100)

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

            def fake_chromium(vendor_dir, browsers_dir, cancel_event, log, **kwargs):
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

    def test_chromium_failure_after_wheels_marks_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:

            def fake_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                _make_vendor(root)
                log("模拟 wheel 安装完成")

            def failing_chromium(vendor_dir, browsers_dir, cancel_event, log, **kwargs):
                log("Downloading Chromium 42% of 145.4 MiB")
                raise RuntimeError(
                    "Chromium 下载失败（npmmirror，退出码 1，已下载约 42%）：boom"
                )

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=fake_wheels
                ),
                mock.patch.object(engine_install, "_check_playwright_node"),
                mock.patch.object(
                    engine_install, "_install_chromium", side_effect=failing_chromium
                ),
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                _wait_unlocked()
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "incomplete")
            self.assertFalse(status["installed"])
            self.assertTrue(status["vendor_ok"])
            self.assertFalse(status["browser_ok"])
            self.assertEqual(status["stage"], "组件已安装，浏览器未完成")
            self.assertIn("Playwright 组件已装好", status["error"])
            self.assertIn("Chromium 浏览器未完成", status["error"])
            self.assertIn("已下载约 42%", status["error"])
            self.assertIn("续传", status["error"])
            self.assertIn("重试会复用已下载的 .part / 分段文件", status["error"])
            self.assertTrue(any("安装未完成" in line for line in status["log"]))
            self.assertEqual(status["stages"]["components"]["state"], "done")
            self.assertEqual(status["stages"]["components"]["progress"], 100)
            self.assertEqual(status["stages"]["browser"]["state"], "failed")
            self.assertIn("Chromium 下载失败", status["stages"]["browser"]["error"])
            self.assertIn("已下载约 42%", status["stages"]["browser"]["error"])
            # 失败保留 vendor 与临时目录，便于重试续传 / 排查
            self.assertTrue(
                os.path.isdir(os.path.join(tmp, "vendor", "playwright"))
            )
            self.assertTrue(
                os.path.isdir(os.path.join(tmp, engine_install.INSTALL_TMP_NAME))
            )
            engine_install.uninstall_engine_files(tmp)

    def test_node_self_check_failure_marks_incomplete_and_keeps_vendor(self):
        with tempfile.TemporaryDirectory() as tmp:
            node_path = os.path.join(
                tmp, "vendor", "playwright", "driver", "node"
            )

            def fake_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                _make_vendor(root)
                _write(node_path, b"fake-node")

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=fake_wheels
                ),
                mock.patch.object(
                    engine_install,
                    "_check_playwright_node",
                    side_effect=RuntimeError(
                        "Playwright 自带的 Node 驱动无法执行（fake-node）。"
                        "已尝试补可执行权限仍失败"
                    ),
                ),
                mock.patch.object(engine_install, "_install_chromium") as chrom,
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                _wait_unlocked()
                chrom.assert_not_called()
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "incomplete")
            self.assertFalse(status["installed"])
            self.assertTrue(status["vendor_ok"])
            self.assertFalse(status["browser_ok"])
            self.assertEqual(status["stage"], "组件已安装，浏览器未完成")
            self.assertIn("无法执行", status["error"])
            self.assertIn("Playwright 组件已装好", status["error"])
            self.assertEqual(status["stages"]["components"]["state"], "failed")
            self.assertIn("无法执行", status["stages"]["components"]["error"])
            self.assertEqual(status["stages"]["browser"]["state"], "pending")
            # 自检失败不能删除 vendor，保留现场便于排查
            self.assertTrue(os.path.isfile(node_path))
            engine_install.uninstall_engine_files(tmp)

    def test_retry_skips_ready_components_but_still_checks_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)

            def fake_chromium(vendor_dir, browsers_dir, cancel_event, log, **kwargs):
                _make_browser(tmp)
                log("模拟 Chromium 下载完成")

            with (
                mock.patch.object(engine_install, "_install_wheels") as wheels,
                mock.patch.object(
                    engine_install, "_check_playwright_node"
                ) as node_check,
                mock.patch.object(
                    engine_install, "_install_chromium", side_effect=fake_chromium
                ),
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                _wait_unlocked()
                status = engine_install.engine_status(tmp)
                self.assertFalse(engine_install.is_installing())
            wheels.assert_not_called()
            node_check.assert_called_once()
            self.assertIn("组件已就绪，跳过下载", "\n".join(status["log"]))
            self.assertEqual(status["state"], "installed")
            self.assertEqual(status["stages"]["components"]["state"], "done")
            self.assertEqual(status["stages"]["browser"]["state"], "done")
            self.assertIn("组件已就绪，跳过下载", status["stages"]["components"]["detail"])
            engine_install.uninstall_engine_files(tmp)

    def test_force_reinstall_redoes_ready_components_and_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)

            def fake_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                _make_vendor(root)
                log("模拟 wheel 安装完成")

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=fake_wheels
                ) as wheels,
                mock.patch.object(engine_install, "_check_playwright_node"),
                mock.patch.object(engine_install, "_install_chromium") as chrom,
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp, force=True))
                _wait_unlocked()
                status = engine_install.engine_status(tmp)
            wheels.assert_called_once()
            chrom.assert_called_once()
            self.assertNotIn(
                "组件已就绪，跳过下载", "\n".join(status["log"])
            )
            self.assertIn("强制重做全部阶段", "\n".join(status["log"]))
            engine_install.uninstall_engine_files(tmp)

    def test_retry_skips_ready_browser_and_runs_deps_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)
            with (
                mock.patch.object(engine_install, "_install_wheels") as wheels,
                mock.patch.object(engine_install, "_check_playwright_node") as node,
                mock.patch.object(engine_install, "_install_chromium") as chrom,
                mock.patch.object(engine_install, "_install_system_deps") as deps,
                mock.patch.object(engine_install, "_verify_engine") as verify,
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                _wait_unlocked()
                status = engine_install.engine_status(tmp)
            wheels.assert_not_called()
            chrom.assert_not_called()
            node.assert_called_once()
            deps.assert_called_once()
            verify.assert_called_once()
            self.assertIn("组件已就绪，跳过下载", "\n".join(status["log"]))
            self.assertIn("浏览器已就绪，跳过下载", "\n".join(status["log"]))
            self.assertEqual(status["state"], "installed")
            self.assertEqual(status["stages"]["components"]["state"], "done")
            self.assertEqual(status["stages"]["browser"]["state"], "done")
            engine_install.uninstall_engine_files(tmp)

    def test_components_failure_keeps_browser_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(
                    engine_install,
                    "_install_wheels",
                    side_effect=RuntimeError("wheel boom"),
                ),
                mock.patch.object(engine_install, "_install_chromium") as chrom,
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                _wait_unlocked()
                status = engine_install.engine_status(tmp)
            chrom.assert_not_called()
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["stages"]["components"]["state"], "failed")
            self.assertIn("wheel boom", status["stages"]["components"]["error"])
            self.assertEqual(status["stages"]["browser"]["state"], "pending")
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
                self.assertTrue(engine_install.start_install(data_dir, force=True))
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
                self.assertTrue(engine_install.start_install(data_dir, force=True))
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
                self.assertTrue(engine_install.start_install(data_dir, force=True))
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

    def test_install_wheel_restores_executable_mode_from_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            tmp_dir = os.path.join(tmp, "tmp")
            os.makedirs(tmp_dir)
            wheel = os.path.join(
                tmp, "playwright-1.66.1-py3-none-manylinux1_x86_64.whl"
            )
            # 模拟此前失败遗留的无执行位 node：重跑安装重新解压覆盖后应恢复可执行
            _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"old-node"
            )
            with zipfile.ZipFile(wheel, "w") as archive:
                exec_info = zipfile.ZipInfo("playwright/driver/node")
                exec_info.external_attr = (0o100755 & 0xFFFF) << 16
                archive.writestr(exec_info, b"fake-node")
                plain_info = zipfile.ZipInfo("playwright/__init__.py")
                plain_info.external_attr = (0o100644 & 0xFFFF) << 16
                archive.writestr(plain_info, b"")
            calls = []
            real_chmod = os.chmod

            def spy_chmod(path, mode):
                calls.append((os.path.normpath(path), mode))
                return real_chmod(path, mode)

            logs = []
            with mock.patch.object(engine_install.os, "chmod", side_effect=spy_chmod):
                engine_install._install_wheel(wheel, vendor, tmp_dir, logs.append)
            node_path = os.path.normpath(
                os.path.join(vendor, "playwright", "driver", "node")
            )
            plain_path = os.path.normpath(
                os.path.join(vendor, "playwright", "__init__.py")
            )
            node_calls = [
                mode
                for path, mode in calls
                if os.path.normpath(path).endswith(
                    os.path.join("playwright", "driver", "node")
                )
            ]
            plain_calls = [
                mode
                for path, mode in calls
                if os.path.normpath(path).endswith(
                    os.path.join("playwright", "__init__.py")
                )
            ]
            self.assertIn(0o755, node_calls)
            self.assertEqual(plain_calls, [])
            if os.name == "posix":
                self.assertTrue(os.access(node_path, os.X_OK))
                self.assertFalse(os.access(plain_path, os.X_OK))

    def test_install_wheel_does_not_add_exec_without_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            tmp_dir = os.path.join(tmp, "tmp")
            os.makedirs(tmp_dir)
            wheel = os.path.join(tmp, "pkg-1.0-py3-none-any.whl")
            with zipfile.ZipFile(wheel, "w") as archive:
                info = zipfile.ZipInfo("pkg/tool")
                info.external_attr = (0o100644 & 0xFFFF) << 16
                archive.writestr(info, b"plain")
            with mock.patch.object(engine_install.os, "chmod") as chmod:
                engine_install._install_wheel(wheel, vendor, tmp_dir, lambda _l: None)
            chmod.assert_not_called()
            tool_path = os.path.join(vendor, "pkg", "tool")
            if os.name == "posix":
                self.assertFalse(os.access(tool_path, os.X_OK))

    def test_install_wheel_repairs_existing_node_without_exec_bit(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            tmp_dir = os.path.join(tmp, "tmp")
            os.makedirs(tmp_dir)
            node_path = os.path.normpath(
                _write(
                    os.path.join(vendor, "playwright", "driver", "node"), b"old-node"
                )
            )
            wheel = os.path.join(tmp, "pyee-13.0.0-py3-none-any.whl")
            self._make_wheel(wheel, {"pyee/__init__.py": b""})
            calls = []
            logs = []
            with (
                mock.patch.object(engine_install.os, "access", return_value=False),
                mock.patch.object(
                    engine_install.os,
                    "chmod",
                    side_effect=lambda path, mode: calls.append(
                        (os.path.normpath(path), mode)
                    ),
                ),
            ):
                engine_install._install_wheel(wheel, vendor, tmp_dir, logs.append)
            self.assertIn((node_path, 0o755), calls)
            self.assertTrue(any("可执行权限" in line for line in logs))

    def test_check_playwright_node_permission_error_has_clear_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            node = _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"fake"
            )
            logs = []
            with mock.patch.dict(os.environ, _ENV_CLEAR):
                with (
                    mock.patch.object(
                        engine_install.subprocess,
                        "run",
                        side_effect=PermissionError(13, "Permission denied", node),
                    ),
                    mock.patch.object(
                        engine_install.shutil, "which", return_value=None
                    ),
                ):
                    with self.assertRaises(RuntimeError) as ctx:
                        engine_install._check_playwright_node(
                            vendor, None, logs.append
                        )
                message = str(ctx.exception)
                self.assertTrue(
                    message.startswith("未找到可用的 Node 驱动："), message
                )
                self.assertIn(
                    "Playwright 自带 node 无法执行（权限不足）", message
                )
                self.assertIn("系统里也没有发现可用的 node", message)
                self.assertIn(
                    "请检查系统库或提供可用的 node 后重试"
                    "（高级：可用环境变量 PLAYWRIGHT_NODEJS_PATH 指定）。",
                    message,
                )
                # 精简错误不再暴露候选路径 / 挂载细节 / 旧提示
                self.assertNotIn(node, message)
                self.assertNotIn("noexec", message)
                self.assertNotIn("PUSH_HUB_HTML_VENDOR", message)
                self.assertNotIn("PLAYWRIGHT_BROWSERS_PATH", message)
                self.assertNotIn("系统 node 也不可用", message)
                self.assertNotIn("配置页", message)

                fake = SimpleNamespace(
                    returncode=1,
                    stdout=f"OSError: [Errno 13] Permission denied: '{node}'",
                )
                with (
                    mock.patch.object(
                        engine_install.subprocess, "run", return_value=fake
                    ),
                    mock.patch.object(
                        engine_install.shutil, "which", return_value=None
                    ),
                ):
                    with self.assertRaises(RuntimeError) as ctx:
                        engine_install._check_playwright_node(
                            vendor, None, logs.append
                        )
                self.assertIn(
                    "Playwright 自带 node 无法执行（权限不足）",
                    str(ctx.exception),
                )
                self.assertNotIn(node, str(ctx.exception))

                ok = SimpleNamespace(returncode=0, stdout="v20.11.0\n")
                with (
                    mock.patch.object(
                        engine_install.subprocess, "run", return_value=ok
                    ),
                    mock.patch.object(
                        engine_install.shutil, "which", return_value=None
                    ),
                ):
                    engine_install._check_playwright_node(
                        vendor, None, logs.append
                    )
            # 前两次抛错无日志，成功只记一句中性日志且不含路径 / 来源
            self.assertEqual(logs, ["Node 驱动自检通过"])
            self.assertNotIn(node, "\n".join(logs))
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                node,
            )

    def test_check_playwright_node_missing_shared_lib_reports_chinese_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            node = _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"fake"
            )
            logs = []
            fake = SimpleNamespace(
                returncode=127,
                stdout=(
                    f"{node}: error while loading shared libraries: "
                    "libatomic.so.1: cannot open shared object file: "
                    "No such file or directory"
                ),
            )
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=fake
                ),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(engine_install.shutil, "which", return_value=None),
                mock.patch.object(engine_install, "_run_streaming") as stream_mock,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    engine_install._check_playwright_node(vendor, None, logs.append)
            message = str(ctx.exception)
            self.assertTrue(
                message.startswith("未找到可用的 Node 驱动："), message
            )
            self.assertIn(
                "Playwright 自带 node 缺少系统库 libatomic.so.1", message
            )
            self.assertIn("系统里也没有发现可用的 node", message)
            self.assertIn("apt-get install -y libatomic1", message)
            self.assertIn("apk add libatomic1", message)
            self.assertIn("yum install -y libatomic1", message)
            # 精简错误：不再列出候选路径 / 旧提示 / 配置页文案
            self.assertNotIn(node, message)
            self.assertNotIn("系统 node 也不可用", message)
            self.assertNotIn("shutil.which('node')", message)
            self.assertNotIn("配置页", message)
            # 只给命令建议，绝不自动执行任何系统包安装
            stream_mock.assert_not_called()
            self.assertTrue(os.path.isfile(node))

    def test_check_playwright_node_uses_ldd_missing_when_output_generic(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            _write(os.path.join(vendor, "playwright", "driver", "node"), b"fake")
            logs = []
            fake = SimpleNamespace(returncode=127, stdout="starter boom")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=fake
                ),
                mock.patch.object(
                    engine_install, "_ldd_missing", return_value=["libnss3.so"]
                ),
                mock.patch.object(engine_install.shutil, "which", return_value=None),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    engine_install._check_playwright_node(vendor, None, logs.append)
            message = str(ctx.exception)
            self.assertIn("缺少系统库 libnss3.so", message)
            self.assertIn("apt-get install -y libnss3", message)

    def test_playwright_node_prefers_env_playwright_nodejs_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            env_node = _write(os.path.join(tmp, "custom-node"), b"fake")
            logs = []
            ok = SimpleNamespace(returncode=0, stdout="v22.1.0")
            with (
                mock.patch.dict(
                    os.environ,
                    {**_ENV_CLEAR, "PLAYWRIGHT_NODEJS_PATH": env_node},
                ),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=ok
                ) as run_mock,
                mock.patch.object(
                    engine_install.shutil, "which", return_value="/usr/bin/node"
                ) as which_mock,
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            run_mock.assert_called_once()
            self.assertEqual(
                run_mock.call_args.args[0], [env_node, "--version"]
            )
            which_mock.assert_not_called()
            self.assertEqual(logs, ["Node 驱动自检通过"])
            joined = "\n".join(logs)
            self.assertNotIn(env_node, joined)
            self.assertNotIn("PLAYWRIGHT_NODEJS_PATH", joined)
            self.assertNotIn("改用系统 node", joined)
            self.assertNotIn("来源", joined)
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                env_node,
            )

    def test_playwright_node_invalid_env_path_falls_back_to_bundled(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            node = _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"fake"
            )
            env_node = _write(os.path.join(tmp, "broken-node"), b"fake")
            logs = []
            env_failed = SimpleNamespace(returncode=1, stdout="env node boom")
            bundled_ok = SimpleNamespace(returncode=0, stdout="v20.11.0")
            with (
                mock.patch.dict(
                    os.environ,
                    {**_ENV_CLEAR, "PLAYWRIGHT_NODEJS_PATH": env_node},
                ),
                mock.patch.object(
                    engine_install.subprocess,
                    "run",
                    side_effect=[env_failed, bundled_ok],
                ) as run_mock,
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(
                    engine_install.shutil, "which", return_value="/usr/bin/node"
                ),
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            self.assertEqual(run_mock.call_count, 2)
            self.assertEqual(
                run_mock.call_args_list[1].args[0], [node, "--version"]
            )
            self.assertEqual(logs, ["Node 驱动自检通过"])
            joined = "\n".join(logs)
            self.assertNotIn(env_node, joined)
            self.assertNotIn(node, joined)
            self.assertNotIn("不可用", joined)
            self.assertNotIn("使用自带 node", joined)
            # 选定的自带 node 覆盖掉不可用的外部环境变量
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                node,
            )

    def test_playwright_node_missing_lib_falls_back_to_system_node_without_installing(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            node = _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"fake"
            )
            system_path = _write(os.path.join(tmp, "bin", "node"), b"fake")
            logs = []
            failed = SimpleNamespace(
                returncode=127,
                stdout=(
                    "error while loading shared libraries: libatomic.so.1: "
                    "cannot open shared object file: No such file or directory"
                ),
            )
            system_ok = SimpleNamespace(returncode=0, stdout="v20.11.0")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess,
                    "run",
                    side_effect=[failed, system_ok],
                ) as run_mock,
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=system_path
                ),
                mock.patch.object(engine_install, "_run_streaming") as stream_mock,
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            stream_mock.assert_not_called()
            self.assertEqual(run_mock.call_count, 2)
            self.assertEqual(
                run_mock.call_args_list[1].args[0],
                [os.path.abspath(system_path), "--version"],
            )
            self.assertEqual(logs, ["Node 驱动自检通过"])
            joined = "\n".join(logs)
            self.assertNotIn(system_path, joined)
            self.assertNotIn(os.path.abspath(system_path), joined)
            self.assertNotIn(node, joined)
            self.assertNotIn("缺少系统库", joined)
            self.assertNotIn("改用系统 node", joined)
            self.assertNotIn("apt-get", joined)
            self.assertNotIn("原因：", joined)
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                os.path.abspath(system_path),
            )
            self.assertTrue(os.path.isfile(node))

    def test_playwright_node_other_failure_falls_back_to_system_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            _write(os.path.join(vendor, "playwright", "driver", "node"), b"fake")
            system_path = _write(os.path.join(tmp, "bin", "node"), b"fake")
            logs = []
            failed = SimpleNamespace(
                returncode=1,
                stdout="Segmentation fault\nstack line 2\nstack line 3",
            )
            system_ok = SimpleNamespace(returncode=0, stdout="v20.11.0")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess,
                    "run",
                    side_effect=[failed, system_ok],
                ),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=system_path
                ),
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            self.assertEqual(logs, ["Node 驱动自检通过"])
            joined = "\n".join(logs)
            self.assertNotIn(os.path.abspath(system_path), joined)
            self.assertNotIn("改用系统 node", joined)
            self.assertNotIn("Segmentation fault", joined)
            self.assertNotIn("stack line 3", joined)
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                os.path.abspath(system_path),
            )

    def test_playwright_node_both_unavailable_reports_both_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            _write(os.path.join(vendor, "playwright", "driver", "node"), b"fake")
            system_path = _write(os.path.join(tmp, "bin", "node"), b"fake")
            logs = []
            failed = SimpleNamespace(
                returncode=127,
                stdout=(
                    "error while loading shared libraries: libgbm.so.1: "
                    "cannot open shared object file: No such file or directory"
                ),
            )
            system_failed = SimpleNamespace(
                returncode=127,
                stdout="system node: cannot execute binary file",
            )
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess,
                    "run",
                    side_effect=[failed, system_failed],
                ),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=system_path
                ),
                mock.patch.object(engine_install, "_run_streaming") as stream_mock,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    engine_install._check_playwright_node(vendor, None, logs.append)
            stream_mock.assert_not_called()
            message = str(ctx.exception)
            self.assertTrue(
                message.startswith("未找到可用的 Node 驱动："), message
            )
            self.assertIn("Playwright 自带 node 缺少系统库 libgbm.so.1", message)
            self.assertIn("apt-get install -y libgbm1", message)
            self.assertIn("系统里也没有发现可用的 node", message)
            # 不列出任何候选路径或系统 node 的输出细节
            self.assertNotIn(os.path.abspath(system_path), message)
            self.assertNotIn("系统 node 也不可用", message)
            self.assertNotIn("cannot execute binary file", message)

    def test_check_playwright_node_other_failure_reports_concise_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            node = _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"fake"
            )
            logs = []
            fake = SimpleNamespace(
                returncode=1,
                stdout="Segmentation fault\nstack line 2\nstack line 3",
            )
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=fake
                ),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(engine_install.shutil, "which", return_value=None),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    engine_install._check_playwright_node(vendor, None, logs.append)
            message = str(ctx.exception)
            self.assertTrue(
                message.startswith("未找到可用的 Node 驱动："), message
            )
            self.assertIn("Playwright 自带 node 启动失败", message)
            self.assertIn("系统里也没有发现可用的 node", message)
            self.assertIn(
                "请检查系统库或提供可用的 node 后重试"
                "（高级：可用环境变量 PLAYWRIGHT_NODEJS_PATH 指定）。",
                message,
            )
            # 精简错误不再附带原始输出摘要、候选路径或配置页提示
            self.assertNotIn("Segmentation fault", message)
            self.assertNotIn("stack line 3", message)
            self.assertNotIn(node, message)
            self.assertNotIn("配置页", message)
            self.assertEqual(logs, [])

    def test_selected_node_propagates_to_chromium_and_verify_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            browsers = os.path.join(tmp, "ms-playwright")
            _write(
                os.path.join(
                    browsers, "chromium-1230", "chrome-linux", "chrome"
                ),
                b"fake-chrome",
            )
            tmp_dir = os.path.join(tmp, "tmp")
            system_node = os.path.join(tmp, "bin", "node")
            engine_install._set_selected_node(vendor, system_node)
            captured = []

            def fake_stream(cmd, *, env, timeout, cancel_event, on_line=None):
                captured.append((list(cmd), dict(env)))
                if len(cmd) >= 3 and cmd[1] == "-c":
                    out_path = cmd[-1]
                    with open(out_path, "wb") as handle:
                        handle.write(b"PNG")
                    return 0, ["VERIFY_OK"]
                return 0, []

            try:
                with (
                    mock.patch.object(
                        engine_install, "_chromium_candidates", return_value=[
                            {
                                "key": "official",
                                "label": "Playwright 官方源",
                                "url": "https://cdn.playwright.dev",
                                "host": "",
                            }
                        ]
                    ),
                    mock.patch.object(
                        engine_install, "_run_streaming", side_effect=fake_stream
                    ),
                ):
                    engine_install._install_chromium(
                        vendor, browsers, None, lambda _l: None
                    )
                    engine_install._verify_engine(
                        vendor, browsers, tmp_dir, None, lambda _l: None
                    )
            finally:
                engine_install._clear_selected_node(vendor)
            self.assertGreaterEqual(len(captured), 2)
            for _cmd, env in captured:
                self.assertEqual(env.get("PLAYWRIGHT_NODEJS_PATH"), system_node)

    def test_install_system_deps_only_suggests_commands_without_executing(self):
        logs = []
        with (
            mock.patch.object(engine_install.sys, "platform", "linux"),
            mock.patch.object(engine_install, "_ldd_missing", return_value=["libnss3.so"]),
            mock.patch.object(engine_install.shutil, "which") as which_mock,
            mock.patch.object(engine_install, "_run_streaming") as stream_mock,
        ):
            engine_install._install_system_deps(
                "/tmp/vendor", "/tmp/browsers", "/tmp/chrome", None, logs.append
            )
        which_mock.assert_not_called()
        stream_mock.assert_not_called()
        joined = "\n".join(logs)
        self.assertIn("libnss3.so", joined)
        self.assertIn("apt-get install -y libnss3", joined)
        self.assertIn("自动安装系统包已禁用", joined)

    def test_engine_status_derives_stages_without_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install, "_ldd_missing", return_value=["libnss3.so"]
                ),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["stages"]["components"]["state"], "done")
            self.assertEqual(status["stages"]["browser"]["state"], "failed")
            self.assertIn("libnss3.so", status["stages"]["browser"]["error"])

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
            "https://mirrors.cloud.tencent.com/pypi/simple/pyee/",
            "https://repo.huaweicloud.com/repository/pypi/simple/pyee/",
            "https://pypi.tuna.tsinghua.edu.cn/simple/pyee/",
            "https://pypi.org/simple/pyee/",
            "https://files.pythonhosted.org/packages/pyee.whl",
            "https://cdn.npmmirror.com/binaries/playwright/x.zip",
            "https://cdn.playwright.dev/dbazure/download/playwright/x.zip",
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

        def fake_download(url, dest, *, timeout, cancel_event=None, sha256="", **kwargs):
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
                        "_speedtest_url",
                        return_value=5 * 1024 * 1024,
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

    def test_download_file_resumes_part_with_range(self):
        payload = self._zip_payload()
        good_sha = hashlib.sha256(payload).hexdigest()
        url = "https://files.pythonhosted.org/packages/pkg.whl"
        half = len(payload) // 2
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            part = dest + ".part"
            with open(part, "wb") as handle:
                handle.write(payload[:half])
            calls = []

            class RangeResp:
                status = 206

                def __init__(self):
                    self._bio = io.BytesIO(payload[half:])
                    self.headers = {
                        "Content-Length": str(len(payload) - half),
                        "Content-Range": (
                            f"bytes {half}-{len(payload) - 1}/{len(payload)}"
                        ),
                    }

                def read(self, size=-1):
                    return self._bio.read(size)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def fake_open(url, timeout, headers=None, method=None):
                calls.append({"url": url, "headers": headers})
                return RangeResp()

            with mock.patch.object(
                engine_install, "_open_download", side_effect=fake_open
            ):
                engine_install._download_file(
                    url, dest, timeout=30, sha256=good_sha
                )
            self.assertEqual(calls[0]["headers"], {"Range": f"bytes={half}-"})
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), payload)

    def test_download_file_rewrites_when_range_is_ignored(self):
        payload = self._zip_payload()
        good_sha = hashlib.sha256(payload).hexdigest()
        url = "https://files.pythonhosted.org/packages/pkg.whl"
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with open(dest + ".part", "wb") as handle:
                handle.write(b"stale-bytes" * 100)
            with mock.patch.object(
                engine_install,
                "_open_download",
                return_value=self._fake_resp(payload),
            ):
                engine_install._download_file(
                    url, dest, timeout=30, sha256=good_sha
                )
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), payload)

    def test_download_file_stall_keeps_part_for_resume(self):
        url = "https://files.pythonhosted.org/packages/pkg.whl"

        class SlowResp:
            headers = {}

            def read(self, size=-1):
                raise TimeoutError("timed out")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with mock.patch.object(
                engine_install, "_open_download", return_value=SlowResp()
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    engine_install._download_file(
                        url, dest, timeout=30, stall_timeout=5
                    )
            self.assertIn("停滞", str(ctx.exception))
            self.assertTrue(os.path.isfile(dest + ".part"))
            self.assertFalse(os.path.exists(dest))

    @staticmethod
    def _zip_payload_sized(size=300 * 1024):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("pkg/__init__.py", b"x" * size)
        return buf.getvalue()

    @staticmethod
    def _range_resp(payload, start, end, total):
        class RangeResp:
            status = 206

            def __init__(self):
                self._bio = io.BytesIO(payload[start : end + 1])
                self.headers = {
                    "Content-Length": str(end - start + 1),
                    "Content-Range": f"bytes {start}-{end}/{total}",
                }

            def read(self, size=-1):
                return self._bio.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return RangeResp()

    def test_download_file_segments_and_merges(self):
        payload = self._zip_payload_sized(300 * 1024)
        good_sha = hashlib.sha256(payload).hexdigest()
        total = len(payload)
        url = "https://files.pythonhosted.org/packages/pkg.whl"
        calls = []
        ranges = []

        def fake_open(url_, timeout, headers=None, method=None):
            rng = (headers or {}).get("Range", "")
            calls.append(rng)
            if rng == "bytes=0-0":
                return self._range_resp(payload, 0, 0, total)
            match = re.match(r"bytes=(\d+)-(\d+)$", rng)
            self.assertIsNotNone(match)
            start, end = int(match.group(1)), int(match.group(2))
            ranges.append((start, end))
            return self._range_resp(payload, start, end, total)

        progress = []
        logs = []
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with mock.patch.object(
                engine_install, "_open_download", side_effect=fake_open
            ):
                engine_install._download_file(
                    url,
                    dest,
                    timeout=30,
                    sha256=good_sha,
                    on_progress=lambda d, t: progress.append((d, t)),
                    log=logs.append,
                )
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), payload)
            for index in range(engine_install.WHEEL_SEGMENT_COUNT):
                self.assertFalse(os.path.exists(dest + f".part{index}"))
            self.assertFalse(os.path.exists(dest + ".part"))
        self.assertEqual(calls.count("bytes=0-0"), 1)
        self.assertEqual(len(ranges), engine_install.WHEEL_SEGMENT_COUNT)
        # 分段是并发请求，到达顺序不固定：按区间起点排序后再断言首尾覆盖
        ordered = sorted(ranges)
        self.assertEqual(ordered[0][0], 0)
        self.assertEqual(ordered[-1][1], total - 1)
        self.assertTrue(any("分段" in line for line in logs))
        self.assertEqual(progress[-1], (total, total))

    def test_download_file_falls_back_to_single_when_range_ignored(self):
        payload = self._zip_payload_sized(300 * 1024)
        good_sha = hashlib.sha256(payload).hexdigest()
        total = len(payload)
        url = "https://files.pythonhosted.org/packages/pkg.whl"
        calls = []

        class OkResp:
            status = 200

            def __init__(self):
                self._bio = io.BytesIO(payload)
                self.headers = {"Content-Length": str(total)}

            def read(self, size=-1):
                return self._bio.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(url_, timeout, headers=None, method=None):
            calls.append(dict(headers or {}))
            return OkResp()

        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with mock.patch.object(
                engine_install, "_open_download", side_effect=fake_open
            ):
                engine_install._download_file(
                    url, dest, timeout=30, sha256=good_sha
                )
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), payload)
        self.assertEqual(calls[0], {"Range": "bytes=0-0"})
        self.assertEqual(len(calls), 2)
        self.assertNotIn("Range", calls[1])

    def test_download_file_retries_only_failed_segment(self):
        payload = self._zip_payload_sized(300 * 1024)
        good_sha = hashlib.sha256(payload).hexdigest()
        total = len(payload)
        url = "https://files.pythonhosted.org/packages/pkg.whl"
        counts = {}
        counts_lock = threading.Lock()
        failed_once = {"done": False}

        class FailResp:
            status = 206

            def __init__(self, start, end):
                self.headers = {
                    "Content-Length": str(end - start + 1),
                    "Content-Range": f"bytes {start}-{end}/{total}",
                }

            def read(self, size=-1):
                raise OSError("connection reset")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(url_, timeout, headers=None, method=None):
            rng = (headers or {}).get("Range", "")
            if rng == "bytes=0-0":
                return self._range_resp(payload, 0, 0, total)
            match = re.match(r"bytes=(\d+)-(\d+)$", rng)
            self.assertIsNotNone(match)
            start, end = int(match.group(1)), int(match.group(2))
            with counts_lock:
                counts[start] = counts.get(start, 0) + 1
                should_fail = False
                if start > 0 and not failed_once["done"]:
                    failed_once["done"] = True
                    should_fail = True
            if should_fail:
                return FailResp(start, end)
            return self._range_resp(payload, start, end, total)

        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with (
                mock.patch.object(
                    engine_install, "_open_download", side_effect=fake_open
                ),
                mock.patch.object(
                    engine_install, "WHEEL_RETRY_DELAYS", (0.01, 0.02)
                ),
            ):
                engine_install._download_file(
                    url, dest, timeout=30, sha256=good_sha
                )
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), payload)
        self.assertEqual(len(counts), engine_install.WHEEL_SEGMENT_COUNT)
        retried = [start for start, count in counts.items() if count > 1]
        self.assertEqual(len(retried), 1)
        self.assertEqual(counts[retried[0]], 2)
        for start, count in counts.items():
            if start != retried[0]:
                self.assertEqual(count, 1)

    def test_download_file_legacy_part_prefers_single_and_cleans_segments(self):
        payload = self._zip_payload_sized(300 * 1024)
        good_sha = hashlib.sha256(payload).hexdigest()
        total = len(payload)
        half = total // 2
        url = "https://files.pythonhosted.org/packages/pkg.whl"
        calls = []
        logs = []

        def fake_open(url_, timeout, headers=None, method=None):
            calls.append(dict(headers or {}))
            return self._range_resp(payload, half, total - 1, total)

        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "pkg.whl")
            with open(dest + ".part", "wb") as handle:
                handle.write(payload[:half])
            with open(dest + ".part0", "wb") as handle:
                handle.write(b"stale-segment")
            with mock.patch.object(
                engine_install, "_open_download", side_effect=fake_open
            ):
                engine_install._download_file(
                    url,
                    dest,
                    timeout=30,
                    sha256=good_sha,
                    log=logs.append,
                )
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), payload)
            self.assertFalse(os.path.exists(dest + ".part0"))
            self.assertFalse(os.path.exists(dest + ".part"))
        self.assertEqual(calls, [{"Range": f"bytes={half}-"}])
        self.assertTrue(any("旧版" in line for line in logs))

    def test_speedtest_url_reads_bounded_bytes_and_returns_rate(self):
        payload = b"s" * (512 * 1024)
        read_bytes = {"n": 0}

        class SpeedResp:
            def __init__(self):
                self._bio = io.BytesIO(payload)
                self.headers = {"Content-Length": str(len(payload))}

            def read(self, size=-1):
                chunk = self._bio.read(size)
                read_bytes["n"] += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        url = "https://files.pythonhosted.org/packages/pkg.whl"
        with mock.patch.object(
            engine_install, "_open_download", return_value=SpeedResp()
        ) as open_mock:
            rate = engine_install._speedtest_url(
                url, max_bytes=200 * 1024, seconds=3.0
            )
        self.assertGreater(rate, 0)
        self.assertLessEqual(read_bytes["n"], 200 * 1024)
        self.assertGreater(read_bytes["n"], 0)
        headers = open_mock.call_args.kwargs.get("headers") or {}
        self.assertEqual(headers.get("Range"), "bytes=0-204799")
        with mock.patch.object(engine_install, "_open_download") as open_mock:
            with self.assertRaises(RuntimeError):
                engine_install._speedtest_url("http://evil.example/pkg.whl")
        open_mock.assert_not_called()

    def test_speedtest_order_picks_fastest_and_stops_when_first_fast(self):
        indexes = [
            ("aliyun", "https://mirrors.aliyun.com/pypi/simple/"),
            ("tencent", "https://mirrors.cloud.tencent.com/pypi/simple/"),
            ("huawei", "https://repo.huaweicloud.com/repository/pypi/simple/"),
        ]

        def fake_resolve(base_url, pkg):
            return (
                "playwright-1.0-py3-none-manylinux1_x86_64.whl",
                base_url + "w.whl",
                "",
            )

        logs = []
        with (
            mock.patch.object(
                engine_install, "_resolve_wheel", side_effect=fake_resolve
            ),
            mock.patch.object(
                engine_install,
                "_speedtest_url",
                side_effect=[100 * 1024, 5 * 1024 * 1024],
            ) as speed_mock,
        ):
            ordered = engine_install._speedtest_order(
                indexes, pkg="playwright", log=logs.append
            )
        self.assertEqual(
            [key for key, _url in ordered], ["tencent", "aliyun", "huawei"]
        )
        self.assertEqual(speed_mock.call_count, 2)
        self.assertTrue(any("100 KB/s" in line for line in logs))
        self.assertTrue(any("选中 tencent" in line for line in logs))

        with (
            mock.patch.object(
                engine_install, "_resolve_wheel", side_effect=fake_resolve
            ),
            mock.patch.object(
                engine_install, "_speedtest_url", return_value=1024 * 1024
            ) as speed_mock,
        ):
            ordered = engine_install._speedtest_order(indexes, pkg="playwright")
        self.assertEqual(
            [key for key, _url in ordered], ["aliyun", "tencent", "huawei"]
        )
        self.assertEqual(speed_mock.call_count, 1)

    def test_download_stage_text_includes_rate_and_eta(self):
        text = engine_install._download_stage_text(
            "playwright",
            int(12.4 * 1024 * 1024),
            int(52.2 * 1024 * 1024),
            3.2 * 1024 * 1024,
        )
        self.assertEqual(
            text, "下载 playwright：12.4 / 52.2 MB · 3.2 MB/s · 约 12 秒"
        )
        no_total = engine_install._download_stage_text("pyee", 1024 * 1024, 0, 0)
        self.assertEqual(no_total, "下载 pyee：已下载 1.0 MB")
        no_rate = engine_install._download_stage_text(
            "pyee", 1024 * 1024, 2 * 1024 * 1024, 0
        )
        self.assertEqual(no_rate, "下载 pyee：1.0 / 2.0 MB")

    def test_index_candidates_default_selected_and_auto_probe_order(self):
        with mock.patch.object(
            engine_install, "probe_mirrors", side_effect=RuntimeError("offline")
        ):
            keys = [key for key, _url in engine_install._index_candidates("auto")]
        self.assertEqual(keys, list(engine_install.PYPI_MIRROR_KEYS))

        official = engine_install._index_candidates("official")
        self.assertEqual(official[0], ("official", engine_install.OFFICIAL_INDEX))
        self.assertEqual(
            [key for key, _url in official],
            ["official", "aliyun", "tencent", "huawei", "tuna"],
        )
        tencent = engine_install._index_candidates("tencent")
        self.assertEqual(tencent[0][0], "tencent")

        probe = {
            "pypi": [
                {"key": "aliyun", "ok": False, "latency_ms": 5, "error": "x"},
                {"key": "tencent", "ok": True, "latency_ms": 80, "error": ""},
                {"key": "huawei", "ok": False, "latency_ms": 1, "error": "x"},
                {"key": "tuna", "ok": True, "latency_ms": 20, "error": ""},
                {"key": "official", "ok": True, "latency_ms": 60, "error": ""},
            ],
            "chromium": [
                {"key": "npmmirror", "ok": False, "latency_ms": 4, "error": "x"},
                {"key": "official", "ok": True, "latency_ms": 30, "error": ""},
            ],
        }
        with mock.patch.object(engine_install, "probe_mirrors", return_value=probe):
            auto_keys = [
                key for key, _url in engine_install._index_candidates("auto")
            ]
            chromium_auto = engine_install._chromium_candidates("auto")
        self.assertEqual(
            auto_keys, ["tuna", "official", "tencent", "aliyun", "huawei"]
        )
        self.assertEqual(
            [item["key"] for item in chromium_auto], ["official", "npmmirror"]
        )
        self.assertEqual(
            [
                item["key"]
                for item in engine_install._chromium_candidates("npmmirror")
            ],
            ["npmmirror", "official"],
        )
        self.assertEqual(
            [
                item["key"]
                for item in engine_install._chromium_candidates("official")
            ],
            ["official", "npmmirror"],
        )

    def test_probe_mirrors_fields_and_cache(self):
        calls = {"pypi": 0, "chromium": 0}
        call_lock = threading.Lock()

        def fake_pypi(candidate):
            with call_lock:
                calls["pypi"] += 1
            return {
                "key": candidate["key"],
                "label": candidate["label"],
                "url": candidate["url"],
                "ok": candidate["key"] == "aliyun",
                "latency_ms": 10,
                "error": "" if candidate["key"] == "aliyun" else "boom",
            }

        def fake_chromium(candidate):
            with call_lock:
                calls["chromium"] += 1
            return {
                "key": candidate["key"],
                "label": candidate["label"],
                "url": candidate["url"],
                "ok": True,
                "latency_ms": 5,
                "error": "",
            }

        saved_cache = dict(engine_install._MIRROR_PROBE_CACHE)
        saved_at = engine_install._MIRROR_PROBE_AT
        engine_install._MIRROR_PROBE_CACHE = {}
        engine_install._MIRROR_PROBE_AT = 0.0
        try:
            with (
                mock.patch.object(
                    engine_install,
                    "_probe_pypi_candidate",
                    side_effect=fake_pypi,
                ),
                mock.patch.object(
                    engine_install,
                    "_probe_chromium_candidate",
                    side_effect=fake_chromium,
                ),
            ):
                first = engine_install.probe_mirrors()
                second = engine_install.probe_mirrors()
                engine_install.probe_mirrors(force=True)
        finally:
            engine_install._MIRROR_PROBE_CACHE = saved_cache
            engine_install._MIRROR_PROBE_AT = saved_at

        self.assertEqual(
            [item["key"] for item in first["pypi"]],
            list(engine_install.PYPI_MIRROR_KEYS),
        )
        self.assertEqual(
            [item["key"] for item in first["chromium"]],
            list(engine_install.CHROMIUM_MIRROR_KEYS),
        )
        self.assertEqual(
            set(first["pypi"][0].keys()),
            {"key", "label", "url", "ok", "latency_ms", "error"},
        )
        self.assertEqual(first, second)
        self.assertEqual(calls, {"pypi": 10, "chromium": 4})

    def test_subprocess_env_keeps_whitelisted_external_host_only(self):
        valid_host = "https://cdn.npmmirror.com/binaries/playwright"
        with mock.patch.dict(
            os.environ, {"PLAYWRIGHT_DOWNLOAD_HOST": valid_host}
        ):
            env = engine_install._subprocess_env("/v", "/b")
        self.assertEqual(env.get("PLAYWRIGHT_DOWNLOAD_HOST"), valid_host)

        logs = []
        with mock.patch.dict(
            os.environ,
            {"PLAYWRIGHT_DOWNLOAD_HOST": "https://evil.example/download"},
        ):
            env = engine_install._subprocess_env("/v", "/b", log=logs.append)
        self.assertNotIn("PLAYWRIGHT_DOWNLOAD_HOST", env)
        self.assertTrue(
            any("PLAYWRIGHT_DOWNLOAD_HOST" in line for line in logs)
        )

    def test_parse_chromium_percent(self):
        self.assertEqual(
            engine_install._parse_chromium_percent(
                "Downloading Chromium 42% of 145.4 MiB"
            ),
            42,
        )
        self.assertIsNone(
            engine_install._parse_chromium_percent("Downloading browser")
        )
        self.assertIsNone(engine_install._parse_chromium_percent("150% of x"))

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


class ChromiumInstallDiagnosticsTest(unittest.TestCase):
    @staticmethod
    def _candidate():
        return {
            "key": "npmmirror",
            "label": "npmmirror 镜像",
            "url": "https://cdn.npmmirror.com/binaries/playwright",
            "host": "https://cdn.npmmirror.com/binaries/playwright",
        }

    def test_install_chromium_injects_debug_env_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            browsers = os.path.join(tmp, "ms-playwright")
            captured = []

            def fake_stream(cmd, *, env, timeout, cancel_event, on_line=None):
                captured.append(dict(env))
                return 1, ["boom"]

            with (
                mock.patch.dict(
                    os.environ, {**_ENV_CLEAR, "DEBUG": "my:ns"}
                ),
                mock.patch.object(
                    engine_install,
                    "_chromium_candidates",
                    return_value=[self._candidate()],
                ),
                mock.patch.object(
                    engine_install, "_run_streaming", side_effect=fake_stream
                ),
            ):
                with self.assertRaises(RuntimeError):
                    engine_install._install_chromium(
                        vendor, browsers, None, lambda _line: None
                    )
            env = captured[0]
            self.assertEqual(
                env.get("DEBUG"), "my:ns,pw:install*,pw:download*"
            )
            # 现有下载源 / 超时逻辑保持不变
            self.assertEqual(
                env.get("PLAYWRIGHT_DOWNLOAD_HOST"),
                "https://cdn.npmmirror.com/binaries/playwright",
            )
            self.assertEqual(
                env.get("PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT"),
                str(engine_install.CHROMIUM_DOWNLOAD_TIMEOUT),
            )
            # 单位是毫秒：必须远大于 1000，否则下载请求会秒超时
            self.assertGreaterEqual(
                int(env.get("PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT") or 0), 30000
            )

            with (
                mock.patch.dict(os.environ, {**_ENV_CLEAR, "DEBUG": ""}),
                mock.patch.object(
                    engine_install,
                    "_chromium_candidates",
                    return_value=[self._candidate()],
                ),
                mock.patch.object(
                    engine_install, "_run_streaming", side_effect=fake_stream
                ),
            ):
                with self.assertRaises(RuntimeError):
                    engine_install._install_chromium(
                        vendor, browsers, None, lambda _line: None
                    )
            self.assertEqual(
                captured[1].get("DEBUG"), "pw:install*,pw:download*"
            )

    def test_failure_lines_summary_dedups_truncates_and_uses_last_five(self):
        long_line = "Z" * 420
        lines = [
            "old-1",
            "old-2",
            "dup",
            "dup",
            "keep-1",
            "keep-2",
            "   ",
            "",
            "keep-3",
            long_line,
            "keep-5",
        ]
        summary = engine_install._failure_lines_summary(lines)
        self.assertEqual(
            summary, "keep-1 | keep-2 | keep-3 | " + "Z" * 300 + " | keep-5"
        )
        self.assertNotIn("old-1", summary)
        self.assertNotIn("dup", summary)
        self.assertEqual(engine_install._failure_lines_summary([]), "")

    def test_install_chromium_reports_last_five_lines_in_error_and_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            browsers = os.path.join(tmp, "ms-playwright")
            lines = [
                "first-old",
                "  at ChildProcess.<anonymous> (coreBundle.js:1:1)",
                "Error: Failed to download Testing 161.0.8219.4",
                "Error: Failed to download Testing 161.0.8219.4",
                "  at download (driver.js:1:1)",
                "  at download (driver.js:1:1)",
                "X" * 400,
                "bottom-1",
            ]
            logs = []

            def fake_stream(cmd, *, env, timeout, cancel_event, on_line=None):
                if on_line is not None:
                    for line in lines:
                        on_line(line)
                return 1, lines

            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install,
                    "_chromium_candidates",
                    return_value=[self._candidate()],
                ),
                mock.patch.object(
                    engine_install, "_run_streaming", side_effect=fake_stream
                ),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    engine_install._install_chromium(
                        vendor, browsers, None, logs.append
                    )
            expected_summary = (
                "at ChildProcess.<anonymous> (coreBundle.js:1:1) | "
                "Error: Failed to download Testing 161.0.8219.4 | "
                "at download (driver.js:1:1) | "
                + "X" * 300
                + " | bottom-1"
            )
            message = str(ctx.exception)
            # 去重后保留最后 5 行非空输出，单行超过 300 字符截断
            self.assertIn(expected_summary, message)
            self.assertNotIn("first-old", message)
            self.assertNotIn("X" * 301, message)
            self.assertTrue(
                message.startswith("Chromium 下载失败（npmmirror 镜像，退出码 1）：")
            )
            self.assertEqual(logs[-1], message)

    def test_install_chromium_appends_key_lines_from_whole_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            browsers = os.path.join(tmp, "ms-playwright")
            lines = [
                "  pw:download Downloading https://cdn.playwright.dev/builds/chromium.zip",
                "noise-1",
                "noise-2",
                "noise-3",
                "noise-4",
                "Error: Download failure, code=1",
            ]
            logs = []

            def fake_stream(cmd, *, env, timeout, cancel_event, on_line=None):
                if on_line is not None:
                    for line in lines:
                        on_line(line)
                return 1, lines

            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install,
                    "_chromium_candidates",
                    return_value=[self._candidate()],
                ),
                mock.patch.object(
                    engine_install, "_run_streaming", side_effect=fake_stream
                ),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    engine_install._install_chromium(
                        vendor, browsers, None, logs.append
                    )
            message = str(ctx.exception)
            expected = (
                "noise-1 | noise-2 | noise-3 | noise-4 | "
                "Error: Download failure, code=1 | "
                "pw:download Downloading https://cdn.playwright.dev/builds/chromium.zip"
            )
            self.assertIn(expected, message)
            self.assertEqual(logs[-1], message)

    def test_chromium_stage_error_keeps_full_five_line_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            lines = [
                "err-1-" + "a" * 200,
                "err-2-" + "b" * 200,
                "err-3-" + "c" * 200,
                "err-4-" + "d" * 200,
                "err-5-" + "e" * 200,
            ]

            def fake_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log):
                _make_vendor(root)

            def fake_stream(cmd, *, env, timeout, cancel_event, on_line=None):
                return 1, lines

            with (
                mock.patch.object(
                    engine_install, "_install_wheels", side_effect=fake_wheels
                ),
                mock.patch.object(engine_install, "_check_playwright_node"),
                mock.patch.object(
                    engine_install,
                    "_chromium_candidates",
                    return_value=[self._candidate()],
                ),
                mock.patch.object(
                    engine_install, "_run_streaming", side_effect=fake_stream
                ),
                mock.patch.object(engine_install, "_install_system_deps"),
                mock.patch.object(engine_install, "_verify_engine"),
                mock.patch.dict(os.environ, _ENV_CLEAR),
            ):
                self.assertTrue(engine_install.start_install(tmp))
                _wait_unlocked()
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["state"], "incomplete")
            stage_error = status["stages"]["browser"]["error"]
            self.assertEqual(status["stages"]["browser"]["state"], "failed")
            self.assertGreater(len(stage_error), 500)
            for index in range(1, 6):
                self.assertIn(f"err-{index}-", stage_error)
            engine_install.uninstall_engine_files(tmp)


class ReplaceBundledNodeTest(unittest.TestCase):
    @staticmethod
    def _paths(tmp):
        vendor = os.path.join(tmp, "vendor")
        target = _write(
            os.path.join(vendor, "playwright", "driver", "node"), b"bundled"
        )
        external = _write(os.path.join(tmp, "bin", "node"), b"external")
        return vendor, target, external

    def test_key_lines_summary_extracts_url_download_and_code_lines(self):
        lines = [
            "Downloading https://cdn.playwright.dev/foo/chromium.zip",
            "noise line",
            "received code=503 from mirror",
            "Downloading https://cdn.playwright.dev/foo/chromium.zip",
            "GET http://example.com/a",
            "Failed to download chrome",
            "code=1 second",
            "download sixth",
        ]
        summary = engine_install._key_lines_summary(lines)
        self.assertEqual(
            summary,
            "Downloading https://cdn.playwright.dev/foo/chromium.zip | "
            "received code=503 from mirror | GET http://example.com/a | "
            "Failed to download chrome | code=1 second",
        )

    def test_key_lines_summary_truncates_and_excludes_tail_lines(self):
        tail_line = "Downloading " + "A" * 400
        lines = [
            tail_line,
            "fetch code=" + "B" * 400,
            "plain",
        ]
        key = engine_install._key_lines_summary(lines, exclude={tail_line[:300]})
        self.assertEqual(key, ("fetch code=" + "B" * 400)[:300])

    def test_failure_lines_summary_appends_key_lines_from_all_output(self):
        lines = [
            "Downloading https://cdn.playwright.dev/builds/chromium.zip",
            "plain-1",
            "plain-2",
            "plain-3",
            "plain-4",
            "Error: Download failure, code=1",
        ]
        # 尾部 5 行为 plain-1..plain-4 + Error（含 code=），URL 仅出现在开头
        summary = engine_install._failure_lines_summary(lines)
        self.assertEqual(
            summary,
            "plain-1 | plain-2 | plain-3 | plain-4 | "
            "Error: Download failure, code=1 | "
            "Downloading https://cdn.playwright.dev/builds/chromium.zip",
        )
        # 已出现在尾部摘要里的关键行不重复追加
        self.assertEqual(
            summary.count("Error: Download failure, code=1"), 1
        )

    def test_posix_replaces_bundled_node_and_backs_up_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor, target, external = self._paths(tmp)
            with mock.patch.object(engine_install.os, "name", "posix"):
                replaced = engine_install._replace_bundled_node(vendor, external)
            self.assertTrue(replaced)
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"external")
            backup = target + engine_install.NODE_BACKUP_SUFFIX
            self.assertTrue(os.path.isfile(backup))
            with open(backup, "rb") as handle:
                self.assertEqual(handle.read(), b"bundled")

    def test_posix_replacement_keeps_existing_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor, target, external = self._paths(tmp)
            backup = _write(
                target + engine_install.NODE_BACKUP_SUFFIX, b"original-bundled"
            )
            with mock.patch.object(engine_install.os, "name", "posix"):
                replaced = engine_install._replace_bundled_node(vendor, external)
            self.assertTrue(replaced)
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"external")
            with open(backup, "rb") as handle:
                self.assertEqual(handle.read(), b"original-bundled")

    def test_non_posix_skips_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor, target, external = self._paths(tmp)
            with mock.patch.object(engine_install.os, "name", "nt"):
                replaced = engine_install._replace_bundled_node(vendor, external)
            self.assertFalse(replaced)
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"bundled")
            self.assertFalse(
                os.path.exists(target + engine_install.NODE_BACKUP_SUFFIX)
            )

    def test_samefile_skips_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor, target, external = self._paths(tmp)
            with mock.patch.object(engine_install.os, "name", "posix"):
                self.assertFalse(
                    engine_install._replace_bundled_node(vendor, target)
                )
            self.assertFalse(
                os.path.exists(target + engine_install.NODE_BACKUP_SUFFIX)
            )
            # symlink / 硬链接指向同一文件时同样跳过
            with (
                mock.patch.object(engine_install.os, "name", "posix"),
                mock.patch.object(
                    engine_install.os.path, "samefile", return_value=True
                ),
            ):
                self.assertFalse(
                    engine_install._replace_bundled_node(vendor, external)
                )
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"bundled")

    def test_missing_target_returns_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            external = _write(os.path.join(tmp, "bin", "node"), b"external")
            with mock.patch.object(engine_install.os, "name", "posix"):
                self.assertFalse(
                    engine_install._replace_bundled_node(vendor, external)
                )

    def test_replacement_error_is_swallowed_and_logged_as_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor, target, external = self._paths(tmp)
            with (
                mock.patch.object(engine_install.os, "name", "posix"),
                mock.patch.object(
                    engine_install.shutil,
                    "copy2",
                    side_effect=OSError("disk full"),
                ),
                mock.patch.object(engine_install.logger, "warning") as warn_mock,
            ):
                self.assertFalse(
                    engine_install._replace_bundled_node(vendor, external)
                )
            warn_mock.assert_called_once()
            self.assertIn("替换自带 Node 驱动失败", str(warn_mock.call_args))
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"bundled")


class EngineUninstallTest(unittest.TestCase):
    def test_uninstall_deletes_only_engine_files(self):
        with tempfile.TemporaryDirectory() as base:
            tmp = os.path.join(base, "data")
            fake_temp = os.path.join(base, "systmp")
            os.makedirs(fake_temp)
            _make_vendor(tmp)
            _make_browser(tmp)
            _write(os.path.join(tmp, engine_install.INSTALL_TMP_NAME, "a.part"), b"tmp")
            _write(os.path.join(tmp, "hub.db"), b"business-db")
            _write(os.path.join(tmp, "hub.db-wal"), b"wal")
            _write(
                os.path.join(tmp, "provider_data", "oil_price", "posters", "a.png"),
                b"img",
            )
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.tempfile, "gettempdir", return_value=fake_temp
                ),
            ):
                result = engine_install.uninstall_engine_files(tmp)
            self.assertTrue(result["ok"])
            self.assertEqual(result["errors"], [])
            self.assertEqual(len(result["removed"]), 3)
            self.assertEqual(result["kept"], [])
            self.assertEqual(result["not_removed"], [])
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

    def test_uninstall_cleans_residue_files_and_temp_downloads(self):
        with tempfile.TemporaryDirectory() as base:
            tmp = os.path.join(base, "data")
            fake_temp = os.path.join(base, "systmp")
            os.makedirs(fake_temp)
            _make_vendor(tmp)
            _make_browser(tmp)
            _write(os.path.join(tmp, engine_install.INSTALL_TMP_NAME, "a.part"), b"tmp")
            _write(
                os.path.join(tmp, engine_install.NODE_SELECTED_FILE_NAME),
                b"/usr/bin/node",
            )
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            _write(saved_file, b"/opt/node/bin/node")
            part_file = _write(os.path.join(tmp, "playwright-1.0.whl.part"), b"p" * 1024)
            seg1 = _write(os.path.join(tmp, "playwright-1.0.whl.part0"), b"s" * 512)
            seg2 = _write(os.path.join(tmp, "playwright-1.0.whl.part1"), b"s" * 512)
            backup_file = _write(os.path.join(tmp, "node.bundled.bak"), b"bak" * 256)
            keep_file = _write(os.path.join(tmp, "notes.txt"), b"keep")
            db_file = _write(os.path.join(tmp, "hub.db"), b"business-db")

            residue_dir = os.path.join(fake_temp, "playwright-download-abc")
            _write(
                os.path.join(residue_dir, "playwright-download-chromium.zip"),
                b"z" * (200 * 1024),
            )
            residue_file = _write(
                os.path.join(fake_temp, "playwright-download-single.zip"), b"q" * 1024
            )
            other_temp = _write(
                os.path.join(fake_temp, "other-file.txt"), b"other"
            )
            other_temp_dir = os.path.join(fake_temp, "playwright-downloadXYZ")
            _write(os.path.join(other_temp_dir, "keep.txt"), b"keep")

            vendor_key = os.path.abspath(os.path.join(tmp, "vendor"))
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.tempfile, "gettempdir", return_value=fake_temp
                ),
                mock.patch.dict(
                    engine_install._SELECTED_NODE_PATHS, {vendor_key: "/usr/bin/node"}
                ),
            ):
                result = engine_install.uninstall_engine_files(tmp)
                self.assertNotIn(vendor_key, engine_install._SELECTED_NODE_PATHS)

            self.assertTrue(result["ok"])
            self.assertEqual(result["errors"], [])
            removed = set(result["removed"])
            for path in (
                part_file,
                seg1,
                seg2,
                backup_file,
                residue_dir,
                residue_file,
            ):
                self.assertIn(path, removed)
                self.assertFalse(os.path.exists(path), path)
            self.assertFalse(os.path.exists(os.path.join(tmp, "vendor")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "ms-playwright")))
            self.assertFalse(
                os.path.exists(os.path.join(tmp, engine_install.INSTALL_TMP_NAME))
            )
            self.assertFalse(
                os.path.exists(
                    os.path.join(tmp, engine_install.NODE_SELECTED_FILE_NAME)
                )
            )
            self.assertTrue(os.path.isfile(saved_file))
            self.assertTrue(os.path.isfile(keep_file))
            self.assertTrue(os.path.isfile(db_file))
            self.assertTrue(os.path.isfile(other_temp))
            self.assertTrue(os.path.isfile(os.path.join(other_temp_dir, "keep.txt")))
            self.assertGreater(result["freed_mb"], 0.0)
            self.assertEqual(
                [item["path"] for item in result["kept"]], [saved_file]
            )
            self.assertTrue(result["kept"][0]["reason"])
            self.assertEqual(result["not_removed"], [])

    def test_uninstall_reports_outside_engine_dirs_without_deleting(self):
        with tempfile.TemporaryDirectory() as base:
            # 根目录放在 4 层子目录下：向上查找第 4 层（base）命中，且不会扫到系统临时目录
            tmp = os.path.join(base, "a", "b", "c", "plugin_data")
            fake_temp = os.path.join(base, "systmp")
            os.makedirs(tmp)
            os.makedirs(fake_temp)
            # root 自身有引擎目录：应被删除且不计入 not_removed
            _make_vendor(tmp)
            _make_browser(tmp)
            # 向上查找（4 层）发现的引擎目录
            parent_vendor = os.path.join(base, "vendor")
            _write(
                os.path.join(parent_vendor, "playwright", "__init__.py"), b""
            )
            parent_browsers = os.path.join(base, "ms-playwright")
            _write(
                os.path.join(parent_browsers, "chromium-1", "chrome"), b"chrome"
            )
            # 环境变量指定的引擎目录
            env_vendor = os.path.join(base, "env_vendor")
            _write(
                os.path.join(env_vendor, "playwright", "__init__.py"), b""
            )
            env_browsers = os.path.join(base, "env_browsers")
            _write(
                os.path.join(env_browsers, "chromium-2", "chrome"), b"chrome"
            )
            db_file = _write(os.path.join(tmp, "hub.db"), b"business-db")
            env = {
                **_ENV_CLEAR,
                "PUSH_HUB_HTML_VENDOR": env_vendor,
                "PLAYWRIGHT_BROWSERS_PATH": env_browsers,
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(
                    engine_install.tempfile, "gettempdir", return_value=fake_temp
                ),
            ):
                result = engine_install.uninstall_engine_files(tmp)
            self.assertTrue(result["ok"])
            self.assertEqual(result["errors"], [])
            self.assertFalse(os.path.exists(os.path.join(tmp, "vendor")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "ms-playwright")))
            self.assertTrue(os.path.isfile(db_file))
            self.assertTrue(
                os.path.isfile(os.path.join(parent_vendor, "playwright", "__init__.py"))
            )
            self.assertTrue(os.path.isdir(parent_browsers))
            self.assertTrue(
                os.path.isfile(os.path.join(env_vendor, "playwright", "__init__.py"))
            )
            self.assertTrue(os.path.isdir(env_browsers))
            reported = {item["path"]: item["reason"] for item in result["not_removed"]}
            self.assertEqual(
                set(reported),
                {parent_vendor, parent_browsers, env_vendor, env_browsers},
            )
            self.assertIn(
                "PUSH_HUB_HTML_VENDOR", reported[env_vendor]
            )
            self.assertIn(
                "PLAYWRIGHT_BROWSERS_PATH", reported[env_browsers]
            )
            for path in (parent_vendor, parent_browsers):
                self.assertIn("未自动删除", reported[path])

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


class NodePathSettingTest(unittest.TestCase):
    @staticmethod
    def _make_executable(path):
        if os.name == "posix":
            os.chmod(path, 0o755)
        return path

    def test_saved_node_path_roundtrip_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = self._make_executable(
                _write(os.path.join(tmp, "bin", "node"), b"fake")
            )
            ok_fake = SimpleNamespace(returncode=0, stdout="v24.1.0\n")
            with mock.patch.object(
                engine_install.subprocess, "run", return_value=ok_fake
            ) as run_mock:
                result = engine_install.set_saved_node_path(tmp, "  " + stub + "  ")
            self.assertTrue(result["ok"])
            self.assertEqual(result["path"], stub)
            self.assertEqual(result["version"], "v24.1.0")
            self.assertEqual(run_mock.call_args.args[0], [stub, "--version"])
            self.assertNotIn("shell", run_mock.call_args.kwargs)
            self.assertEqual(run_mock.call_args.kwargs.get("timeout"), 10)
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            self.assertTrue(os.path.isfile(saved_file))
            with open(saved_file, encoding="utf-8") as handle:
                self.assertEqual(handle.read().strip(), stub)
            self.assertEqual(engine_install.get_saved_node_path(tmp), stub)
            with mock.patch.object(
                engine_install.subprocess, "run", return_value=ok_fake
            ):
                info = engine_install.get_saved_node_path_info(tmp)
            self.assertEqual(info, {"path": stub, "version": "v24.1.0"})

            cleared = engine_install.set_saved_node_path(tmp, "   ")
            self.assertTrue(cleared["ok"])
            self.assertEqual(cleared["path"], "")
            self.assertFalse(os.path.exists(saved_file))
            self.assertEqual(engine_install.get_saved_node_path(tmp), "")

    def test_saved_node_path_real_version_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = engine_install.set_saved_node_path(tmp, sys.executable)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["path"], sys.executable)
            self.assertTrue(result["version"])
            self.assertEqual(engine_install.get_saved_node_path(tmp), sys.executable)
            info = engine_install.get_saved_node_path_info(tmp)
            self.assertEqual(info["path"], sys.executable)
            self.assertTrue(info["version"])

    def test_set_saved_node_path_rejects_invalid_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            stub = self._make_executable(
                _write(os.path.join(tmp, "bin", "node"), b"fake")
            )
            # 相对路径
            result = engine_install.set_saved_node_path(
                tmp, os.path.join("bin", "node")
            )
            self.assertFalse(result["ok"])
            self.assertIn("绝对路径", result["error"])
            # 不存在
            result = engine_install.set_saved_node_path(
                tmp, os.path.join(tmp, "missing-node")
            )
            self.assertFalse(result["ok"])
            self.assertIn("不存在", result["error"])
            # 换行 / 控制字符
            result = engine_install.set_saved_node_path(
                tmp, "/usr/bin/node\n--version"
            )
            self.assertFalse(result["ok"])
            self.assertIn("控制字符", result["error"])
            # 超长
            result = engine_install.set_saved_node_path(tmp, "/" + "a" * 520)
            self.assertFalse(result["ok"])
            self.assertIn("512", result["error"])
            # 不可执行
            with mock.patch.object(engine_install.os, "access", return_value=False):
                result = engine_install.set_saved_node_path(tmp, stub)
            self.assertFalse(result["ok"])
            self.assertIn("不可执行", result["error"])
            # --version 退出码非 0
            failing = SimpleNamespace(returncode=1, stdout="boom\n")
            with mock.patch.object(
                engine_install.subprocess, "run", return_value=failing
            ):
                result = engine_install.set_saved_node_path(tmp, stub)
            self.assertFalse(result["ok"])
            self.assertIn("自检失败", result["error"])
            self.assertIn("退出码 1", result["error"])
            # --version 超时
            with mock.patch.object(
                engine_install.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired([stub], 10),
            ):
                result = engine_install.set_saved_node_path(tmp, stub)
            self.assertFalse(result["ok"])
            self.assertIn("超时", result["error"])
            # 无法执行
            with mock.patch.object(
                engine_install.subprocess, "run", side_effect=OSError("nope")
            ):
                result = engine_install.set_saved_node_path(tmp, stub)
            self.assertFalse(result["ok"])
            self.assertIn("无法执行", result["error"])
            self.assertFalse(os.path.exists(saved_file))
            self.assertEqual(engine_install.get_saved_node_path(tmp), "")

    def test_check_playwright_node_prefers_saved_path_over_bundled(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            bundled = self._make_executable(
                _write(
                    os.path.join(vendor, "playwright", "driver", "node"), b"fake"
                )
            )
            saved = self._make_executable(
                _write(os.path.join(tmp, "bin", "node"), b"fake")
            )
            _write(
                os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME),
                saved.encode("utf-8"),
            )
            logs = []
            ok = SimpleNamespace(returncode=0, stdout="v24.1.0")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=ok
                ) as run_mock,
                mock.patch.object(
                    engine_install.shutil, "which", return_value="/usr/bin/node"
                ) as which_mock,
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0], [saved, "--version"])
            which_mock.assert_not_called()
            # 全程静默：成功只记一句中性日志，不暴露路径 / 来源 / 逐候选结果
            self.assertEqual(logs, ["Node 驱动自检通过"])
            joined = "\n".join(logs)
            self.assertNotIn(saved, joined)
            self.assertNotIn(bundled, joined)
            self.assertNotIn("已保存的 node", joined)
            self.assertNotIn("来源", joined)
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                saved,
            )
            self.assertNotEqual(saved, bundled)

    def test_check_playwright_node_invalid_saved_falls_back_to_bundled(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            bundled = self._make_executable(
                _write(
                    os.path.join(vendor, "playwright", "driver", "node"), b"fake"
                )
            )
            saved = self._make_executable(
                _write(os.path.join(tmp, "bin", "node"), b"fake")
            )
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            _write(saved_file, saved.encode("utf-8"))
            logs = []
            saved_failed = SimpleNamespace(returncode=1, stdout="saved boom")
            bundled_ok = SimpleNamespace(returncode=0, stdout="v20.11.0")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess,
                    "run",
                    side_effect=[saved_failed, bundled_ok],
                ) as run_mock,
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(
                    engine_install.shutil, "which", return_value="/usr/bin/node"
                ),
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            self.assertEqual(run_mock.call_count, 2)
            self.assertEqual(
                run_mock.call_args_list[0].args[0], [saved, "--version"]
            )
            self.assertEqual(
                run_mock.call_args_list[1].args[0], [bundled, "--version"]
            )
            self.assertEqual(logs, ["Node 驱动自检通过"])
            joined = "\n".join(logs)
            self.assertNotIn(saved, joined)
            self.assertNotIn(bundled, joined)
            self.assertNotIn("已保存的 node", joined)
            self.assertNotIn("不可用", joined)
            self.assertNotIn("saved boom", joined)
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                bundled,
            )

    def test_check_playwright_node_missing_saved_file_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            bundled = self._make_executable(
                _write(
                    os.path.join(vendor, "playwright", "driver", "node"), b"fake"
                )
            )
            missing = os.path.join(tmp, "gone", "node")
            _write(
                os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME),
                missing.encode("utf-8"),
            )
            logs = []
            bundled_ok = SimpleNamespace(returncode=0, stdout="v20.11.0")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=bundled_ok
                ) as run_mock,
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(
                    engine_install.shutil, "which", return_value="/usr/bin/node"
                ),
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0], [bundled, "--version"])
            self.assertEqual(logs, ["Node 驱动自检通过"])
            joined = "\n".join(logs)
            self.assertNotIn(missing, joined)
            self.assertNotIn(bundled, joined)
            self.assertNotIn("已保存的 node", joined)
            self.assertNotIn("不存在", joined)
            self.assertEqual(
                engine_install._subprocess_env(vendor, "").get(
                    "PLAYWRIGHT_NODEJS_PATH"
                ),
                bundled,
            )

    def test_engine_status_reports_node_source_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=None
                ),
                mock.patch.object(engine_install.glob, "glob", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(status["node"], {"path": "", "source": "none"})

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        **_ENV_CLEAR,
                        "PLAYWRIGHT_NODEJS_PATH": "/opt/node/bin/node",
                    },
                ),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=None
                ),
                mock.patch.object(engine_install.glob, "glob", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(
                status["node"],
                {"path": "/opt/node/bin/node", "source": "env"},
            )

            saved = self._make_executable(
                _write(os.path.join(tmp, "bin", "node"), b"fake")
            )
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            _write(saved_file, saved.encode("utf-8"))
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(engine_install.os, "access", return_value=True),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=None
                ),
                mock.patch.object(engine_install.glob, "glob", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(
                status["node"], {"path": saved, "source": "saved"}
            )

            os.remove(saved_file)
            bundled = _write(
                os.path.join(tmp, "vendor", "playwright", "driver", "node"),
                b"fake",
            )
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(engine_install.os, "access", return_value=True),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=None
                ),
                mock.patch.object(engine_install.glob, "glob", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(
                status["node"], {"path": bundled, "source": "bundled"}
            )

            # 安装器自动选中的 node_selected.txt 优先于自带 node，来源标 discovered
            discovered = self._make_executable(
                _write(os.path.join(tmp, "auto", "node"), b"fake")
            )
            selected_file = os.path.join(
                tmp, engine_install.NODE_SELECTED_FILE_NAME
            )
            _write(selected_file, discovered.encode("utf-8"))
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(engine_install.os, "access", return_value=True),
                mock.patch.object(
                    engine_install.shutil, "which", return_value=None
                ),
                mock.patch.object(engine_install.glob, "glob", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(
                status["node"], {"path": discovered, "source": "discovered"}
            )
            os.remove(selected_file)

            os.remove(bundled)
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.shutil,
                    "which",
                    return_value="/usr/bin/node",
                ),
                mock.patch.object(engine_install.glob, "glob", return_value=[]),
            ):
                status = engine_install.engine_status(tmp)
            self.assertEqual(
                status["node"],
                {
                    "path": os.path.abspath("/usr/bin/node"),
                    "source": "discovered",
                },
            )

    def test_discover_node_candidates_dedupes_filters_and_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            which_node = self._make_executable(
                _write(os.path.join(tmp, "which", "node"), b"fake")
            )
            first = self._make_executable(
                _write(os.path.join(tmp, "vol1", "bin", "node"), b"fake")
            )
            second = self._make_executable(
                _write(os.path.join(tmp, "vol2", "bin", "node"), b"fake")
            )
            directory = os.path.join(tmp, "not-a-file")
            os.makedirs(directory)
            missing = os.path.join(tmp, "missing", "node")
            matches = [first, directory, missing, which_node, second]
            with (
                mock.patch.object(
                    engine_install.shutil, "which", return_value=which_node
                ),
                mock.patch.object(
                    engine_install.glob, "glob", return_value=matches
                ),
            ):
                candidates = engine_install._discover_node_candidates()
            self.assertEqual(
                candidates,
                [
                    os.path.abspath(which_node),
                    os.path.abspath(first),
                    os.path.abspath(second),
                ],
            )

            many = [
                self._make_executable(
                    _write(os.path.join(tmp, f"many{i}", "node"), b"fake")
                )
                for i in range(25)
            ]
            with (
                mock.patch.object(engine_install.shutil, "which", return_value=None),
                mock.patch.object(engine_install.glob, "glob", return_value=many),
            ):
                capped = engine_install._discover_node_candidates()
            self.assertEqual(len(capped), engine_install.NODE_DISCOVERY_MAX_CANDIDATES)
            self.assertEqual(capped[0], os.path.abspath(many[0]))
            self.assertNotIn(os.path.abspath(many[-1]), capped)

    def test_check_playwright_node_selects_highest_discovered_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            os.makedirs(vendor)
            saved_path = os.path.join(tmp, "user-node")
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            _write(saved_file, saved_path.encode("utf-8"))
            broken = self._make_executable(
                _write(os.path.join(tmp, "broken", "node"), b"fake")
            )
            unparsable = self._make_executable(
                _write(os.path.join(tmp, "custom", "node"), b"fake")
            )
            v18 = self._make_executable(
                _write(os.path.join(tmp, "v18", "node"), b"fake")
            )
            v22 = self._make_executable(
                _write(os.path.join(tmp, "v22", "node"), b"fake")
            )
            v24 = self._make_executable(
                _write(os.path.join(tmp, "v24", "node"), b"fake")
            )
            results = {
                os.path.abspath(broken): (
                    False,
                    "退出码 127：libatomic.so.1: cannot open shared object file",
                    "",
                ),
                os.path.abspath(unparsable): (True, "", "custom-build"),
                os.path.abspath(v18): (True, "", "v18.20.0"),
                os.path.abspath(v22): (True, "", "v22.1.0"),
                os.path.abspath(v24): (True, "", "v24.24.0"),
            }
            logs = []
            try:
                with (
                    mock.patch.dict(os.environ, _ENV_CLEAR),
                    mock.patch.object(
                        engine_install,
                        "_discover_node_candidates",
                        return_value=[broken, unparsable, v18, v22, v24],
                    ),
                    mock.patch.object(
                        engine_install,
                        "_verify_node_version",
                        side_effect=lambda path: results[os.path.abspath(path)],
                    ),
                ):
                    engine_install._check_playwright_node(vendor, None, logs.append)
                selected_file = os.path.join(
                    tmp, engine_install.NODE_SELECTED_FILE_NAME
                )
                self.assertTrue(os.path.isfile(selected_file))
                with open(selected_file, encoding="utf-8") as handle:
                    self.assertEqual(handle.read().strip(), os.path.abspath(v24))
                # 用户手动保存的 node_path.txt 不被自动选中的结果覆盖
                with open(saved_file, encoding="utf-8") as handle:
                    self.assertEqual(handle.read().strip(), saved_path)
                self.assertEqual(
                    engine_install._subprocess_env(vendor, "").get(
                        "PLAYWRIGHT_NODEJS_PATH"
                    ),
                    os.path.abspath(v24),
                )
                # 自动发现全程静默：只有成功那一句，不记候选路径 / 版本 / 来源
                self.assertEqual(logs, ["Node 驱动自检通过"])
                joined = "\n".join(logs)
                for candidate in (broken, unparsable, v18, v22, v24):
                    self.assertNotIn(os.path.abspath(candidate), joined)
                self.assertNotIn("libatomic.so.1", joined)
                self.assertNotIn("v22.1.0", joined)
                self.assertNotIn("v24.24.0", joined)
                self.assertNotIn("自动发现 node 候选", joined)
                self.assertNotIn("来源", joined)
            finally:
                engine_install._clear_selected_node(vendor)

    def test_selected_node_file_keeps_saved_node_path_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            saved_node = os.path.join(tmp, "saved-node")
            selected_node = os.path.join(tmp, "auto-node")
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            _write(saved_file, saved_node.encode("utf-8"))
            engine_install._set_selected_node(vendor, selected_node)
            selected_file = os.path.join(
                tmp, engine_install.NODE_SELECTED_FILE_NAME
            )
            self.assertTrue(os.path.isfile(selected_file))
            with open(selected_file, encoding="utf-8") as handle:
                self.assertEqual(handle.read().strip(), selected_node)
            with open(saved_file, encoding="utf-8") as handle:
                self.assertEqual(handle.read().strip(), saved_node)
            self.assertEqual(engine_install.get_saved_node_path(tmp), saved_node)
            engine_install._clear_selected_node(vendor)
            self.assertFalse(os.path.exists(selected_file))
            self.assertTrue(os.path.isfile(saved_file))
            with open(saved_file, encoding="utf-8") as handle:
                self.assertEqual(handle.read().strip(), saved_node)

    def test_set_saved_node_path_writes_only_saved_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = self._make_executable(
                _write(os.path.join(tmp, "bin", "node"), b"fake")
            )
            ok_fake = SimpleNamespace(returncode=0, stdout="v24.1.0\n")
            with mock.patch.object(
                engine_install.subprocess, "run", return_value=ok_fake
            ):
                result = engine_install.set_saved_node_path(tmp, stub)
            self.assertTrue(result["ok"])
            self.assertTrue(
                os.path.isfile(os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME))
            )
            self.assertFalse(
                os.path.exists(
                    os.path.join(tmp, engine_install.NODE_SELECTED_FILE_NAME)
                )
            )

    def test_apply_node_path_prefers_selected_then_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            os.makedirs(vendor)
            selected_node = self._make_executable(
                _write(os.path.join(tmp, "selected", "node"), b"fake")
            )
            saved_node = self._make_executable(
                _write(os.path.join(tmp, "saved", "node"), b"fake")
            )
            selected_file = os.path.join(
                tmp, engine_install.NODE_SELECTED_FILE_NAME
            )
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            _write(selected_file, selected_node.encode("utf-8"))
            _write(saved_file, saved_node.encode("utf-8"))
            with mock.patch.dict(os.environ, _ENV_CLEAR):
                htmlshot._apply_node_path(tmp, vendor)
                self.assertEqual(
                    os.environ.get("PLAYWRIGHT_NODEJS_PATH"), selected_node
                )

                os.environ["PLAYWRIGHT_NODEJS_PATH"] = ""
                _write(selected_file, b"/definitely/missing/node")
                htmlshot._apply_node_path(tmp, vendor)
                self.assertEqual(
                    os.environ.get("PLAYWRIGHT_NODEJS_PATH"), saved_node
                )

                os.environ["PLAYWRIGHT_NODEJS_PATH"] = ""
                os.remove(selected_file)
                os.remove(saved_file)
                htmlshot._apply_node_path(tmp, vendor)
                self.assertEqual(
                    os.environ.get("PLAYWRIGHT_NODEJS_PATH"), ""
                )

    def test_uninstall_removes_selected_and_keeps_saved_node_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_vendor(tmp)
            _make_browser(tmp)
            saved_file = os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME)
            selected_file = os.path.join(
                tmp, engine_install.NODE_SELECTED_FILE_NAME
            )
            _write(saved_file, b"/usr/bin/node")
            _write(selected_file, b"/vol1/@appcenter/nodejs_v24/bin/node")
            result = engine_install.uninstall_engine_files(tmp)
            self.assertTrue(result["ok"])
            self.assertFalse(os.path.exists(selected_file))
            self.assertTrue(os.path.isfile(saved_file))
            self.assertIn(
                saved_file, [item["path"] for item in result["kept"]]
            )
            with open(saved_file, encoding="utf-8") as handle:
                self.assertEqual(handle.read().strip(), "/usr/bin/node")


class NodeReplaceIntegrationTest(unittest.TestCase):
    def test_check_playwright_node_replaces_bundled_when_env_node_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"bundled"
            )
            env_node = _write(os.path.join(tmp, "custom-node"), b"fake")
            logs = []
            ok = SimpleNamespace(returncode=0, stdout="v22.1.0")
            with (
                mock.patch.dict(
                    os.environ,
                    {**_ENV_CLEAR, "PLAYWRIGHT_NODEJS_PATH": env_node},
                ),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=ok
                ),
                mock.patch.object(
                    engine_install, "_replace_bundled_node"
                ) as replace_mock,
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            replace_mock.assert_called_once_with(vendor, env_node)
            self.assertEqual(logs, ["Node 驱动自检通过"])

    def test_check_playwright_node_replaces_bundled_when_saved_node_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"bundled"
            )
            saved = _write(os.path.join(tmp, "bin", "node"), b"fake")
            if os.name == "posix":
                os.chmod(saved, 0o755)
            _write(
                os.path.join(tmp, engine_install.NODE_PATH_FILE_NAME),
                saved.encode("utf-8"),
            )
            logs = []
            ok = SimpleNamespace(returncode=0, stdout="v24.1.0")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=ok
                ),
                mock.patch.object(
                    engine_install, "_replace_bundled_node"
                ) as replace_mock,
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            replace_mock.assert_called_once_with(vendor, saved)
            self.assertEqual(logs, ["Node 驱动自检通过"])

    def test_check_playwright_node_replaces_bundled_when_discovered_node_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"bundled"
            )
            system_path = _write(os.path.join(tmp, "bin", "node"), b"fake")
            logs = []
            failed = SimpleNamespace(returncode=1, stdout="bundled boom")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=failed
                ),
                mock.patch.object(engine_install, "_ldd_missing", return_value=[]),
                mock.patch.object(
                    engine_install,
                    "_discover_usable_node",
                    return_value=(os.path.abspath(system_path), "v20.11.0", []),
                ),
                mock.patch.object(
                    engine_install, "_replace_bundled_node"
                ) as replace_mock,
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            replace_mock.assert_called_once_with(
                vendor, os.path.abspath(system_path)
            )
            self.assertEqual(logs, ["Node 驱动自检通过"])

    def test_check_playwright_node_does_not_replace_when_bundled_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = os.path.join(tmp, "vendor")
            node = _write(
                os.path.join(vendor, "playwright", "driver", "node"), b"bundled"
            )
            logs = []
            ok = SimpleNamespace(returncode=0, stdout="v20.11.0")
            with (
                mock.patch.dict(os.environ, _ENV_CLEAR),
                mock.patch.object(
                    engine_install.subprocess, "run", return_value=ok
                ),
                mock.patch.object(
                    engine_install, "_replace_bundled_node"
                ) as replace_mock,
            ):
                engine_install._check_playwright_node(vendor, None, logs.append)
            replace_mock.assert_not_called()
            self.assertEqual(logs, ["Node 驱动自检通过"])
            self.assertEqual(
                engine_install._get_selected_node(vendor), node
            )
            engine_install._clear_selected_node_memory(vendor)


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
        node_get_key = (f"/{PLUGIN_NAME}/poster-engine/node-path", "GET")
        node_post_key = (f"/{PLUGIN_NAME}/poster-engine/node-path", "POST")
        mirrors_key = (f"/{PLUGIN_NAME}/poster-engine/mirrors", "GET")
        install_key = (f"/{PLUGIN_NAME}/poster-engine/install", "POST")
        remove_key = (f"/{PLUGIN_NAME}/poster-engine/remove", "POST")
        routes = self.context.web_routes
        self.assertIn(status_key, routes)
        self.assertIn(node_get_key, routes)
        self.assertIn(node_post_key, routes)
        self.assertIn(mirrors_key, routes)
        self.assertIn(install_key, routes)
        self.assertIn(remove_key, routes)
        self.assertEqual(routes[status_key][0], self.plugin._web_poster_engine_status)
        self.assertEqual(
            routes[node_get_key][0], self.plugin._web_poster_engine_node_path_get
        )
        self.assertEqual(
            routes[node_post_key][0], self.plugin._web_poster_engine_node_path_set
        )
        self.assertEqual(routes[mirrors_key][0], self.plugin._web_poster_engine_mirrors)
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
        start_mock.assert_called_once_with(
            self.plugin.data_dir,
            mirror="aliyun",
            chromium_mirror="auto",
            force=False
        )

    async def test_install_endpoint_accepts_chromium_mirror_and_rejects_invalid(self):
        web_api.request._json_payload = {
            "mirror": "tencent",
            "chromium_mirror": "official",
        }
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 200)
        start_mock.assert_called_once_with(
            self.plugin.data_dir,
            mirror="tencent",
            chromium_mirror="official",
            force=False
        )

        web_api.request._json_payload = {"chromium_mirror": "evil"}
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 400)
        start_mock.assert_not_called()

    async def test_install_endpoint_default_and_invalid_mirror(self):
        web_api.request._json_payload = None
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 200)
        start_mock.assert_called_once_with(
            self.plugin.data_dir,
            mirror="auto",
            chromium_mirror="auto",
            force=False
        )

        web_api.request._json_payload = {"mirror": "http://evil.example/"}
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 400)
        start_mock.assert_not_called()

    async def test_install_endpoint_accepts_force_and_rejects_invalid(self):
        web_api.request._json_payload = {"force": True}
        with mock.patch.object(
            engine_install, "start_install", return_value=True
        ) as start_mock:
            resp = await self.plugin._web_poster_engine_install()
        self.assertEqual(resp.status_code, 200)
        start_mock.assert_called_once_with(
            self.plugin.data_dir,
            mirror="auto",
            chromium_mirror="auto",
            force=True,
        )

        for bad in ("true", 1, [], {}):
            web_api.request._json_payload = {"force": bad}
            with mock.patch.object(
                engine_install, "start_install", return_value=True
            ) as start_mock:
                resp = await self.plugin._web_poster_engine_install()
            self.assertEqual(resp.status_code, 400)
            start_mock.assert_not_called()

    async def test_mirrors_endpoint_wraps_probe_result(self):
        fake = {
            "pypi": [
                {
                    "key": "aliyun",
                    "label": "阿里云镜像",
                    "url": "https://mirrors.aliyun.com/pypi/simple/",
                    "ok": True,
                    "latency_ms": 12,
                    "error": "",
                }
            ],
            "chromium": [],
        }
        with mock.patch.object(
            engine_install, "probe_mirrors", return_value=fake
        ) as probe_mock:
            resp = await self.plugin._web_poster_engine_mirrors()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mirrors"], fake)
        probe_mock.assert_called_once_with()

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
        fake = {
            "ok": True,
            "removed": ["vendor"],
            "errors": [],
            "freed_mb": 1.2,
            "kept": [{"path": "/data/node_path.txt", "reason": "保留设置"}],
            "not_removed": [
                {"path": "/other/vendor", "reason": "不在插件数据目录内"}
            ],
        }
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
        self.assertEqual(payload["kept"], fake["kept"])
        self.assertEqual(payload["not_removed"], fake["not_removed"])
        self.assertEqual(payload["freed_mb"], 1.2)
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

    async def test_node_path_get_returns_saved_path_and_version(self):
        with mock.patch.object(
            engine_install,
            "get_saved_node_path_info",
            return_value={"path": "/opt/node/bin/node", "version": "v24.1.0"},
        ) as info_mock:
            resp = await self.plugin._web_poster_engine_node_path_get()
        self.assertEqual(resp.status_code, 200)
        payload = self._json(resp)
        self.assertEqual(
            payload,
            {"ok": True, "path": "/opt/node/bin/node", "version": "v24.1.0"},
        )
        info_mock.assert_called_once_with(self.plugin.data_dir)

        with mock.patch.object(
            engine_install,
            "get_saved_node_path_info",
            return_value={"path": "", "version": ""},
        ):
            resp = await self.plugin._web_poster_engine_node_path_get()
        payload = self._json(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["path"], "")
        self.assertEqual(payload["version"], "")

    async def test_node_path_post_saves_and_reports_validation_errors(self):
        web_api.request._json_payload = {"path": "  /opt/node/bin/node  "}
        with mock.patch.object(
            engine_install,
            "set_saved_node_path",
            return_value={
                "ok": True,
                "path": "/opt/node/bin/node",
                "version": "v24.1.0",
            },
        ) as set_mock:
            resp = await self.plugin._web_poster_engine_node_path_set()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._json(resp),
            {"ok": True, "path": "/opt/node/bin/node", "version": "v24.1.0"},
        )
        set_mock.assert_called_once_with(
            self.plugin.data_dir, "  /opt/node/bin/node  "
        )

        web_api.request._json_payload = {"path": ""}
        with mock.patch.object(
            engine_install,
            "set_saved_node_path",
            return_value={"ok": True, "path": "", "version": ""},
        ) as set_mock:
            resp = await self.plugin._web_poster_engine_node_path_set()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._json(resp), {"ok": True, "path": "", "version": ""})
        set_mock.assert_called_once_with(self.plugin.data_dir, "")

        web_api.request._json_payload = {"path": "/bad/node"}
        with mock.patch.object(
            engine_install,
            "set_saved_node_path",
            return_value={
                "ok": False,
                "path": "/bad/node",
                "version": "",
                "error": "node 自检失败：退出码 1：boom",
            },
        ):
            resp = await self.plugin._web_poster_engine_node_path_set()
        self.assertEqual(resp.status_code, 400)
        payload = self._json(resp)
        self.assertFalse(payload["ok"])
        self.assertIn("自检失败", payload["error"])

        web_api.request._json_payload = {"path": 123}
        with mock.patch.object(
            engine_install, "set_saved_node_path"
        ) as set_mock:
            resp = await self.plugin._web_poster_engine_node_path_set()
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(self._json(resp)["ok"])
        set_mock.assert_not_called()
        web_api.request._json_payload = None

    async def test_terminate_spawns_uninstall_cleanup_once(self):
        await self.plugin.terminate()
        await self.plugin.terminate()
        expected_plugin_dir = os.path.dirname(os.path.abspath(plugin_main.__file__))
        self.spawn_mock.assert_called_once_with(expected_plugin_dir, self.plugin.data_dir)


if __name__ == "__main__":
    unittest.main()
