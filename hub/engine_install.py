"""海报渲染引擎（Playwright + Chromium）手动安装 / 状态检查 / 卸载清理。

- 引擎文件安装到插件数据根下：`<data_dir>/vendor`（Playwright 等 wheel）与
  `<data_dir>/ms-playwright`（Chromium 浏览器），与 hub.htmlshot.discover_assets 约定一致；
- 本模块只在用户显式调用 start_install() 时下载/安装，导入、状态查询、海报渲染
  均不会触发任何网络请求或安装动作；
- 安装按步骤推进（准备目录 → wheel → Chromium → 系统依赖 → 验证），全程带超时、
  可取消，进度与日志保存在模块级状态中（线程安全锁保护）。
"""

from __future__ import annotations

import glob
import hashlib
import html as html_lib
import importlib.util
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from astrbot.api import logger

from . import htmlshot

# 固定候选镜像清单（不开放自定义 URL；所有主机仍受 ALLOWED_DOWNLOAD_HOSTS 约束）
PYPI_MIRROR_CANDIDATES: tuple[dict[str, str], ...] = (
    {
        "key": "aliyun",
        "label": "阿里云镜像",
        "url": "https://mirrors.aliyun.com/pypi/simple/",
    },
    {
        "key": "tencent",
        "label": "腾讯云镜像",
        "url": "https://mirrors.cloud.tencent.com/pypi/simple/",
    },
    {
        "key": "huawei",
        "label": "华为云镜像",
        "url": "https://repo.huaweicloud.com/repository/pypi/simple/",
    },
    {
        "key": "tuna",
        "label": "清华大学镜像",
        "url": "https://pypi.tuna.tsinghua.edu.cn/simple/",
    },
    {
        "key": "official",
        "label": "PyPI 官方源",
        "url": "https://pypi.org/simple/",
    },
)
CHROMIUM_MIRROR_CANDIDATES: tuple[dict[str, str], ...] = (
    {
        "key": "npmmirror",
        "label": "npmmirror 镜像",
        "url": "https://cdn.npmmirror.com/binaries/playwright",
        "host": "https://cdn.npmmirror.com/binaries/playwright",
    },
    {
        "key": "official",
        "label": "Playwright 官方源",
        "url": "https://cdn.playwright.dev",
        # official 不设置 PLAYWRIGHT_DOWNLOAD_HOST，走 Playwright 默认源
        "host": "",
    },
)
PYPI_MIRROR_KEYS: tuple[str, ...] = tuple(c["key"] for c in PYPI_MIRROR_CANDIDATES)
CHROMIUM_MIRROR_KEYS: tuple[str, ...] = tuple(
    c["key"] for c in CHROMIUM_MIRROR_CANDIDATES
)

ALIYUN_INDEX = PYPI_MIRROR_CANDIDATES[0]["url"]
OFFICIAL_INDEX = PYPI_MIRROR_CANDIDATES[-1]["url"]
CHROMIUM_MIRROR_HOST = CHROMIUM_MIRROR_CANDIDATES[0]["host"]

# 下载主机白名单：仅允许当前安装流程实际使用的官方源 / 镜像域
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "mirrors.aliyun.com",
        "mirrors.cloud.tencent.com",
        "repo.huaweicloud.com",
        "pypi.tuna.tsinghua.edu.cn",
        "pypi.org",
        "files.pythonhosted.org",
        "cdn.npmmirror.com",
        "cdn.playwright.dev",
    }
)

# 安装临时目录（位于 data_dir 下，卸载时一并清理）
INSTALL_TMP_NAME = ".engine_install_tmp"
# 用户手动保存的 node 路径（位于 data_dir 下，运行时渲染读取；卸载组件时保留）
NODE_PATH_FILE_NAME = "node_path.txt"
# 安装器自动选中的 node 路径（位于 data_dir 下，运行时渲染读取；卸载组件时清理）
NODE_SELECTED_FILE_NAME = "node_selected.txt"
# 用户手动指定 node 路径的长度上限与 --version 校验超时
NODE_PATH_MAX_LENGTH = 512
NODE_PATH_VERIFY_TIMEOUT = 10
# 自动发现系统 node 的固定搜索模式（不做全盘扫描）与候选总数上限
NODE_DISCOVERY_PATTERNS: tuple[str, ...] = (
    "/vol*/@appcenter/nodejs_v*/bin/node",
    "/vol*/@appcenter/*/bin/node",
    "/usr/local/bin/node",
    "/usr/bin/node",
    "/snap/bin/node",
    "/opt/node*/bin/node",
    "/opt/nodejs*/bin/node",
    "/usr/local/lib/nodejs/*/bin/node",
    "~/.nvm/versions/node/*/bin/node",
    "/usr/local/n/versions/node/*/bin/node",
)
NODE_DISCOVERY_MAX_CANDIDATES = 20
_NODE_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

INDEX_TIMEOUT = 20
# 连续多少秒没有新字节视为下载停滞（socket 读超时同值）
WHEEL_STALL_TIMEOUT = 30
# 单个 wheel 下载的宽松总时长兜底（停滞由 WHEEL_STALL_TIMEOUT 判定）
WHEEL_TIMEOUT = 1800
CHROMIUM_INSTALL_TIMEOUT = 1200
# Playwright 的 PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT 单位是**毫秒**（默认 30000）；
# 之前误填 60 会被当成 60ms，导致下载请求秒超时（"timed out after 60ms"）
CHROMIUM_DOWNLOAD_TIMEOUT = 120000
MIRROR_PROBE_TIMEOUT = 8
MIRROR_PROBE_CACHE_TTL = 60
WHEEL_RETRY_DELAYS = (1.0, 3.0, 9.0)
# 分段并发下载（默认 4 段，上限 6）；小于阈值的小文件仍走单连接
WHEEL_SEGMENT_COUNT = 4
WHEEL_MAX_SEGMENTS = 6
WHEEL_SEGMENT_MIN_TOTAL = 256 * 1024
# 试速选源：每源最多读 1MB 或 3 秒，首选源低于 300 KB/s 时再试下一个并取最快
WHEEL_SPEEDTEST_BYTES = 1024 * 1024
WHEEL_SPEEDTEST_SECONDS = 3.0
WHEEL_SPEEDTEST_THRESHOLD_BPS = 300 * 1024
DEPS_INSTALL_TIMEOUT = 420
VERIFY_TIMEOUT = 90
NODE_CHECK_TIMEOUT = 20

# Playwright 自带 Node 驱动缺失共享库 → Debian/Ubuntu 包名映射（自动修复仅处理已知映射）
_SHARED_LIB_PACKAGES: dict[str, str] = {
    "libatomic.so.1": "libatomic1",
    "libnss3.so": "libnss3",
    "libnspr4.so": "libnspr4",
    "libatk-1.0.so.0": "libatk1.0-0",
    "libgbm.so.1": "libgbm1",
    "libasound.so.2": "libasound2",
}
_MISSING_SHARED_LIB_RE = re.compile(
    r"error while loading shared libraries:\s*([^\s:]+)", re.IGNORECASE
)

_INDEX_MAX_BYTES = 4 * 1024 * 1024
_MAX_WHEEL_BYTES = 128 * 1024 * 1024
_USER_AGENT = "astrbot-push-hub-engine-installer/1.0"
_LOG_CAP = 300
LOG_TAIL_LINES = 40
_SUB_LINE_CAP = 400

_VERIFY_OK_MARKER = "VERIFY_OK"
_VERIFY_SCRIPT = (
    "import sys\n"
    "from playwright.sync_api import sync_playwright\n"
    "out = sys.argv[1]\n"
    "html = (\n"
    "    '<html><body style=\"margin:0;width:400px;height:300px;'\n"
    "    'background:linear-gradient(135deg,#ff5a4f,#ffca28);color:#fff;'\n"
    "    'font-family:sans-serif;display:flex;align-items:center;'\n"
    "    'justify-content:center;font-size:28px\">'\n"
    "    '海报渲染引擎验证 中文</body></html>'\n"
    ")\n"
    "with sync_playwright() as p:\n"
    "    browser = p.chromium.launch(headless=True, args=[\n"
    "        '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu'\n"
    "    ])\n"
    "    try:\n"
    "        page = browser.new_page(viewport={'width': 400, 'height': 300})\n"
    "        page.set_content(html, wait_until='load')\n"
    "        page.screenshot(path=out, type='png')\n"
    "    finally:\n"
    "        browser.close()\n"
    "print('VERIFY_OK')\n"
)

_CHROMIUM_PATTERNS = (
    "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
    "chromium_headless_shell-*/chrome-linux/chrome-headless-shell",
    "chromium_headless_shell-*/chrome-linux/headless_shell",
    "chromium_headless_shell-*/chrome-linux64/chrome-headless-shell",
    "chromium_headless_shell-*/chrome-win/headless_shell.exe",
    "chromium_headless_shell-*/chrome-win64/headless_shell.exe",
    "chromium-*/chrome-linux/chrome",
    "chromium-*/chrome-linux64/chrome",
    "chromium-*/chrome-linux/chrome-headless-shell",
    "chromium-*/chrome-linux/headless_shell",
    "chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    (
        "chromium-*/chrome-mac-arm64/"
        "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
    ),
    "chromium-*/chrome-win/chrome.exe",
    "chromium-*/chrome-win64/chrome.exe",
)

_WHEEL_SPECS: dict[str, dict[str, str]] = {
    "playwright": {
        "project": "playwright",
        "prefix": "playwright-",
        "kind": "manylinux_py3",
    },
    "pyee": {"project": "pyee", "prefix": "pyee-", "kind": "any"},
    "greenlet": {"project": "greenlet", "prefix": "greenlet-", "kind": "cpython"},
    "typing_extensions": {
        "project": "typing-extensions",
        "prefix": "typing_extensions-",
        "kind": "any",
    },
}

_KNOWN_ARCH_TOKENS = (
    "x86_64",
    "amd64",
    "aarch64",
    "arm64",
    "armv7l",
    "i686",
    "ppc64le",
    "s390x",
)

# ================= 模块级状态（线程安全） =================

# 同一时刻只允许一个安装线程；start_install 非阻塞 acquire，线程结束 finally 释放
install_lock = threading.Lock()
# 引擎文件删除与安装互斥
_UNINSTALL_LOCK = threading.Lock()

_STATE_LOCK = threading.RLock()
_STATUS: dict[str, dict[str, Any]] = {}
_ACTIVE_CANCEL: threading.Event | None = None
# 每个数据目录的「生命周期代次」：新插件实例激活 / 启动新安装都会递增，
# 旧的卸载清理线程据此发现自己已过期并跳过删除（避免 8 秒窗口内重装被误删）
_LIFECYCLE_GEN: dict[str, int] = {}
_LDD_LOCK = threading.Lock()
_LDD_CACHE: dict[tuple[str, float], list[str]] = {}
# 安装流程选定的 node 路径（key 为 vendor 目录），用于子进程 PLAYWRIGHT_NODEJS_PATH
_NODE_SELECT_LOCK = threading.Lock()
_SELECTED_NODE_PATHS: dict[str, str] = {}
_MIRROR_PROBE_LOCK = threading.Lock()
_MIRROR_PROBE_CACHE: dict[str, list[dict[str, Any]]] = {}
_MIRROR_PROBE_AT = 0.0


class _InstallCancelled(Exception):
    """安装过程中收到取消请求（插件卸载清理）。"""


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _norm_root(data_dir: Any) -> str:
    text = _clean(data_dir)
    if not text:
        return ""
    try:
        return os.path.abspath(text)
    except Exception:
        return ""


def _target_dirs(data_dir: Any) -> tuple[str, str]:
    """安装默认目标目录：<data_dir>/vendor 与 <data_dir>/ms-playwright。"""
    root = _norm_root(data_dir)
    if not root:
        return "", ""
    return os.path.join(root, "vendor"), os.path.join(root, "ms-playwright")


def _path_size_bytes(path: str) -> int:
    try:
        if os.path.isfile(path) or os.path.islink(path):
            return os.path.getsize(path)
    except OSError:
        return 0
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                continue
    return total


def _dirs_size_mb(*dirs: str) -> float:
    total = 0
    for path in dirs:
        if path and os.path.isdir(path):
            total += _path_size_bytes(path)
    return round(total / (1024 * 1024), 1)


def _is_empty_dir(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return True
    try:
        return not os.listdir(path)
    except OSError:
        return True


# ================= 就绪判断（不启动浏览器、不触发安装） =================


def vendor_ready(vendor_dir: Any) -> bool:
    """vendor 目录下是否存在可用的 playwright 包（不实际 import，纯文件检查）。"""
    base = _clean(vendor_dir)
    if not base:
        return False
    pkg = os.path.join(base, "playwright")
    if not os.path.isdir(pkg):
        return False
    return os.path.isfile(os.path.join(pkg, "__init__.py")) or os.path.isdir(
        os.path.join(pkg, "async_api")
    )


def find_chromium_executable(browsers_dir: Any) -> str:
    base = _clean(browsers_dir)
    if not base or not os.path.isdir(base):
        return ""
    for pattern in _CHROMIUM_PATTERNS:
        matches = sorted(glob.glob(os.path.join(base, pattern)), reverse=True)
        for match in matches:
            if os.path.isfile(match):
                return match
    return ""


def _ldd_missing(executable: str) -> list[str]:
    """Linux 下用 ldd 检查缺失的共享库；非 Linux / ldd 不可用返回空列表。"""
    if not executable or not sys.platform.startswith("linux"):
        return []
    try:
        key = (executable, float(os.path.getmtime(executable)))
    except OSError:
        key = (executable, 0.0)
    with _LDD_LOCK:
        cached = _LDD_CACHE.get(key)
        if cached is not None:
            return list(cached)
    missing: list[str] = []
    try:
        result = subprocess.run(
            ["ldd", executable],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
        output = result.stdout or ""
    except (OSError, subprocess.SubprocessError):
        output = ""
    for line in output.splitlines():
        if "not found" not in line:
            continue
        name = line.split("=>", 1)[0].strip()
        if name and name not in missing:
            missing.append(name)
    with _LDD_LOCK:
        if len(_LDD_CACHE) >= 32:
            _LDD_CACHE.clear()
        _LDD_CACHE[key] = list(missing)
    return missing


def _clear_ldd_cache() -> None:
    with _LDD_LOCK:
        _LDD_CACHE.clear()


def invalidate_engine_cache() -> None:
    """使渲染引擎就绪探测缓存失效（安装 / 卸载 / 插件实例激活后调用）。

    同时清空 htmlshot.engine_ready 的路径+mtime 缓存与 ldd 检查缓存。
    webapi 的安装 / 卸载端点若改为绕过 start_install / uninstall_engine_files，
    需显式调用本函数。
    """
    try:
        htmlshot.invalidate_engine_cache()
    except Exception:
        pass
    _clear_ldd_cache()


def browser_ready(browsers_dir: Any) -> bool:
    """ms-playwright 下存在 Chromium 可执行文件且（Linux）无缺失系统库。"""
    exe = find_chromium_executable(browsers_dir)
    if not exe:
        return False
    return not _ldd_missing(exe)


def browsers_ready(browsers_dir: Any) -> bool:
    return browser_ready(browsers_dir)


def _browser_info(browsers_dir: str) -> tuple[bool, str]:
    exe = find_chromium_executable(browsers_dir)
    if not exe:
        return False, ""
    return True, exe


# ================= 阶段状态（组件 / 浏览器两条独立进度） =================

STAGE_NAMES: tuple[str, ...] = ("components", "browser")
_STAGE_STATES = frozenset({"pending", "installing", "done", "failed", "skipped"})


def _blank_stage() -> dict[str, Any]:
    return {"state": "pending", "progress": 0, "detail": "", "error": ""}


def _blank_stages() -> dict[str, dict[str, Any]]:
    return {name: _blank_stage() for name in STAGE_NAMES}


def _normalize_stage(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    state = str(data.get("state") or "pending")
    if state not in _STAGE_STATES:
        state = "pending"
    try:
        progress = int(data.get("progress") or 0)
    except (TypeError, ValueError):
        progress = 0
    return {
        "state": state,
        "progress": max(0, min(100, progress)),
        "detail": str(data.get("detail") or ""),
        "error": str(data.get("error") or ""),
    }


def _normalize_stages(raw: Any) -> dict[str, dict[str, Any]]:
    data = raw if isinstance(raw, dict) else {}
    return {name: _normalize_stage(data.get(name)) for name in STAGE_NAMES}


def _copy_stages(stages: Any) -> dict[str, dict[str, Any]]:
    return _normalize_stages(stages)


# ================= 状态查询 =================


def _blank_status() -> dict[str, Any]:
    return {
        "state": "installing",
        "progress": 0,
        "stage": "",
        "log": [],
        "error": "",
        "size_mb": 0.0,
        "stages": _blank_stages(),
        "updated_at": time.time(),
    }


def _snapshot(root: str) -> dict[str, Any] | None:
    if not root:
        return None
    with _STATE_LOCK:
        snap = _STATUS.get(root)
        if snap is None:
            return None
        return {
            "state": str(snap.get("state") or ""),
            "progress": int(snap.get("progress") or 0),
            "stage": str(snap.get("stage") or ""),
            "log": list(snap.get("log") or [])[-LOG_TAIL_LINES:],
            "error": str(snap.get("error") or ""),
            "size_mb": float(snap.get("size_mb") or 0.0),
            "stages": _normalize_stages(snap.get("stages")),
        }


def _derived_stages(
    vendor_ok: bool, browser_ok: bool, libs_missing: list[str]
) -> dict[str, dict[str, Any]]:
    """无安装快照时，按实际文件 / 系统库状态推导两条阶段进度。"""
    stages = _blank_stages()
    if vendor_ok:
        stages["components"] = {
            "state": "done",
            "progress": 100,
            "detail": "已完成",
            "error": "",
        }
    else:
        stages["components"] = {
            "state": "pending",
            "progress": 0,
            "detail": "Playwright 组件未安装",
            "error": "",
        }
    if browser_ok and libs_missing:
        stages["browser"] = {
            "state": "failed",
            "progress": 100,
            "detail": "缺少系统库",
            "error": "缺少系统库：" + "、".join(libs_missing),
        }
    elif browser_ok:
        stages["browser"] = {
            "state": "done",
            "progress": 100,
            "detail": "已完成",
            "error": "",
        }
    else:
        stages["browser"] = {
            "state": "pending",
            "progress": 0,
            "detail": "Chromium 浏览器未安装",
            "error": "",
        }
    return stages


def _current_node_info(data_dir: str, vendor_dir: str) -> dict[str, str]:
    """只读推断当前渲染会优先使用的 node 路径与来源（不执行外部程序 / subprocess）。"""
    env_node, env_error = _sanitize_node_path(
        os.environ.get("PLAYWRIGHT_NODEJS_PATH")
    )
    if env_node and not env_error:
        return {"path": env_node, "source": "env"}
    saved = get_saved_node_path(data_dir)
    bundled = (
        os.path.join(vendor_dir, "playwright", "driver", "node")
        if vendor_dir
        else ""
    )
    selected = _read_node_file(_selected_node_file(vendor_dir))
    if selected and _is_executable_file(selected):
        if saved and saved == selected and _is_executable_file(saved):
            return {"path": selected, "source": "saved"}
        if bundled and bundled == selected:
            return {"path": selected, "source": "bundled"}
        return {"path": selected, "source": "discovered"}
    if saved and _is_executable_file(saved):
        return {"path": saved, "source": "saved"}
    if bundled and os.path.isfile(bundled):
        return {"path": bundled, "source": "bundled"}
    candidates = _discover_node_candidates()
    if candidates:
        return {"path": candidates[0], "source": "discovered"}
    return {"path": "", "source": "none"}


def engine_status(data_dir: Any = "") -> dict:
    """只读查询渲染引擎状态：不触发安装、不启动浏览器。"""
    root = _norm_root(data_dir)
    target_vendor, target_browsers = _target_dirs(root)
    snapshot = _snapshot(root)

    if snapshot and snapshot["state"] == "installing":
        return {
            "state": "installing",
            "installed": False,
            "vendor_ok": False,
            "browser_ok": False,
            "libs_missing": [],
            "size_mb": snapshot["size_mb"],
            "progress": snapshot["progress"],
            "stage": snapshot["stage"] or "安装中",
            "log": snapshot["log"],
            "error": snapshot["error"],
            "stages": _normalize_stages(snapshot.get("stages")),
            "vendor_dir": target_vendor,
            "browsers_dir": target_browsers,
            "chromium": "",
            "node": _current_node_info(root, target_vendor),
        }

    discovered_vendor = ""
    discovered_browsers = ""
    if root:
        try:
            discovered_vendor, discovered_browsers = htmlshot.discover_assets(root)
        except Exception:
            discovered_vendor, discovered_browsers = "", ""
    actual_vendor = discovered_vendor or target_vendor
    actual_browsers = discovered_browsers or target_browsers

    vendor_ok = vendor_ready(actual_vendor)
    browser_ok, chromium = _browser_info(actual_browsers)
    libs_missing = _ldd_missing(chromium) if (browser_ok and chromium) else []

    failed_snapshot = snapshot if snapshot and snapshot["state"] == "failed" else None
    incomplete_snapshot = (
        snapshot if snapshot and snapshot["state"] == "incomplete" else None
    )
    installed = bool(
        vendor_ok
        and browser_ok
        and not libs_missing
        and failed_snapshot is None
        and incomplete_snapshot is None
    )

    if failed_snapshot is not None:
        state = "failed"
        progress = failed_snapshot["progress"]
        stage = failed_snapshot["stage"] or "失败"
        log = failed_snapshot["log"]
        error = failed_snapshot["error"] or "安装失败"
    elif installed:
        state = "installed"
        progress = 100
        stage = (
            snapshot["stage"] if snapshot and snapshot["state"] == "installed" else ""
        ) or "已安装"
        log = snapshot["log"] if snapshot and snapshot["state"] == "installed" else []
        error = ""
    elif (
        not vendor_ok
        and not browser_ok
        and _is_empty_dir(actual_vendor)
        and _is_empty_dir(actual_browsers)
    ):
        state = "not_installed"
        progress = 0
        stage = ""
        log = []
        error = ""
    else:
        state = "incomplete"
        progress = snapshot["progress"] if snapshot else 0
        stage = (snapshot["stage"] if snapshot else "") or "组件不完整"
        log = snapshot["log"] if snapshot else []
        error = (incomplete_snapshot["error"] if incomplete_snapshot else "") or ""

    snap_stages = snapshot.get("stages") if snapshot else None
    has_snap_stages = bool(
        isinstance(snap_stages, dict)
        and any(
            (_normalize_stage(snap_stages.get(name)).get("state") != "pending")
            for name in STAGE_NAMES
        )
    )
    if state in ("installed", "failed", "incomplete") and has_snap_stages:
        stages = _normalize_stages(snap_stages)
    else:
        stages = _derived_stages(vendor_ok, browser_ok, libs_missing)

    size_mb = _dirs_size_mb(actual_vendor, actual_browsers)
    return {
        "state": state,
        "installed": installed,
        "vendor_ok": vendor_ok,
        "browser_ok": browser_ok,
        "libs_missing": libs_missing,
        "size_mb": size_mb,
        "progress": progress,
        "stage": stage,
        "log": log,
        "error": error,
        "stages": stages,
        "vendor_dir": actual_vendor,
        "browsers_dir": actual_browsers,
        "chromium": chromium,
        "node": _current_node_info(root, actual_vendor),
    }


# ================= 安装状态维护 =================


def _update_status(root: str, **fields: Any) -> None:
    with _STATE_LOCK:
        snap = _STATUS.setdefault(root, _blank_status())
        for key, value in fields.items():
            snap[key] = value
        snap["updated_at"] = time.time()


def _update_stage(root: str, name: str, **fields: Any) -> None:
    """独立更新某一个阶段（components / browser）的进度与状态。"""
    if name not in STAGE_NAMES:
        return
    with _STATE_LOCK:
        snap = _STATUS.setdefault(root, _blank_status())
        stages = snap.get("stages")
        if not isinstance(stages, dict):
            stages = _blank_stages()
            snap["stages"] = stages
        stage = stages.get(name)
        if not isinstance(stage, dict):
            stage = _blank_stage()
            stages[name] = stage
        for key, value in fields.items():
            if key == "progress":
                try:
                    pct = int(value)
                except (TypeError, ValueError):
                    continue
                stage["progress"] = max(0, min(100, pct))
            elif key in ("detail", "error"):
                stage[key] = str(value or "")
            elif key == "state":
                state = str(value or "pending")
                if state in _STAGE_STATES:
                    stage["state"] = state
            else:
                stage[key] = value
        snap["updated_at"] = time.time()


def _add_log(root: str, line: Any) -> None:
    text = str(line if line is not None else "").rstrip()
    if not text:
        return
    with _STATE_LOCK:
        snap = _STATUS.setdefault(root, _blank_status())
        log = snap.setdefault("log", [])
        log.append(text)
        if len(log) > _LOG_CAP:
            del log[: len(log) - _LOG_CAP]
        snap["updated_at"] = time.time()


def _clear_status(root: str) -> None:
    with _STATE_LOCK:
        _STATUS.pop(root, None)


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _InstallCancelled()


# ================= wheel 下载与安装 =================


def _normalize_mirror_key(value: Any, valid_keys: tuple[str, ...]) -> str:
    key = str(value or "auto").strip().lower()
    if key != "auto" and key not in valid_keys:
        return "auto"
    return key


def _ordered_candidates(
    candidates: tuple[dict[str, str], ...],
    selected: str,
    probe_results: list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    """按用户选择或探测延迟排定候选源顺序（显式选择置顶，其余保留默认顺序兜底）。"""
    default = list(candidates)
    key = str(selected or "auto").strip().lower()
    if key != "auto" and any(item["key"] == key for item in default):
        chosen = [item for item in default if item["key"] == key]
        return chosen + [item for item in default if item["key"] != key]
    if probe_results:
        available: dict[str, tuple[int, int]] = {}
        for order, item in enumerate(probe_results):
            if not isinstance(item, dict) or not item.get("ok"):
                continue
            item_key = str(item.get("key") or "")
            if not any(c["key"] == item_key for c in default):
                continue
            if item_key in available:
                continue
            try:
                latency = int(item.get("latency_ms") or 0)
            except (TypeError, ValueError):
                latency = 0
            available[item_key] = (latency, order)
        if available:
            ok_sorted = sorted(
                (c for c in default if c["key"] in available),
                key=lambda c: available[c["key"]],
            )
            rest = [c for c in default if c["key"] not in available]
            return ok_sorted + rest
    return default


def _probe_results(kind: str) -> list[dict[str, Any]] | None:
    try:
        data = probe_mirrors()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    items = data.get(kind)
    if not isinstance(items, list):
        return None
    return [dict(item) for item in items if isinstance(item, dict)]


def _index_candidates(mirror: str) -> list[tuple[str, str]]:
    key = _normalize_mirror_key(mirror, PYPI_MIRROR_KEYS)
    probe_results = _probe_results("pypi") if key == "auto" else None
    ordered = _ordered_candidates(PYPI_MIRROR_CANDIDATES, key, probe_results)
    return [(item["key"], item["url"]) for item in ordered]


def _chromium_candidates(mirror: str) -> list[dict[str, str]]:
    key = _normalize_mirror_key(mirror, CHROMIUM_MIRROR_KEYS)
    probe_results = _probe_results("chromium") if key == "auto" else None
    return _ordered_candidates(CHROMIUM_MIRROR_CANDIDATES, key, probe_results)


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _arch_tokens() -> tuple[str, ...]:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return ("x86_64", "amd64")
    if machine in ("aarch64", "arm64"):
        return ("aarch64", "arm64")
    return (machine,) if machine else ()


def _arch_score(filename: str) -> int:
    lower = filename.lower()
    ours = _arch_tokens()
    if any(tok in lower for tok in ours):
        return 2
    if any(tok in lower for tok in _KNOWN_ARCH_TOKENS):
        return -1
    return 1


def _wheel_version(filename: str) -> tuple[int, ...]:
    parts = filename.split("-")
    if len(parts) < 2:
        return ()
    return tuple(int(num) for num in re.findall(r"\d+", parts[1]))


def _wheel_score(pkg: str, filename: str) -> int:
    spec = _WHEEL_SPECS.get(pkg)
    if not spec or not filename or not filename.lower().endswith(".whl"):
        return -1
    lower = filename.lower()
    if not lower.startswith(spec["prefix"].lower()):
        return -1
    kind = spec["kind"]
    if kind == "any":
        return 1 if lower.endswith("-none-any.whl") else -1
    arch = _arch_score(lower)
    if arch < 0:
        return -1
    if kind == "manylinux_py3":
        if "none-manylinux" not in lower:
            return -1
        return arch
    if kind == "cpython":
        if "manylinux" not in lower:
            return -1
        tag = f"cp{sys.version_info[0]}{sys.version_info[1]}"
        if tag not in lower and "abi3" not in lower:
            return -1
        return arch
    return -1


def _select_wheel(pkg: str, filenames: list[str]) -> str:
    best: tuple[tuple[Any, ...], str] | None = None
    for name in filenames or []:
        score = _wheel_score(pkg, name)
        if score < 0:
            continue
        key = (score, _wheel_version(name), name)
        if best is None or key > best[0]:
            best = (key, name)
    return best[1] if best is not None else ""


def _validate_download_url(url: str) -> str:
    """校验下载地址：仅 https、主机在白名单内、端口为 443、不含认证信息。"""
    raw = str(url or "").strip()
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise RuntimeError(f"下载地址非法: {raw}") from exc
    if parts.scheme.lower() != "https":
        raise RuntimeError(f"仅允许 https 下载地址: {raw}")
    if parts.username or parts.password:
        raise RuntimeError(f"下载地址不允许包含认证信息: {raw}")
    host = (parts.hostname or "").lower()
    if not host or host not in ALLOWED_DOWNLOAD_HOSTS:
        raise RuntimeError(f"下载主机不在白名单内: {host or raw}")
    if port not in (None, 443):
        raise RuntimeError(f"下载地址端口不在白名单内: {port}")
    return raw


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """跟随重定向前重新校验目标地址（协议 / 主机白名单 / 端口）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _validate_download_url(urllib.parse.urljoin(req.full_url, newurl))
        return urllib.request.Request(
            target,
            headers=dict(req.header_items()),
            origin_req_host=req.origin_req_host,
            unverifiable=True,
        )


def _open_download(
    url: str,
    timeout: float,
    headers: dict[str, str] | None = None,
    method: str | None = None,
):
    """校验 URL 后打开下载连接；每次重定向都会经处理器重新校验。"""
    checked = _validate_download_url(url)
    opener = urllib.request.build_opener(_ValidatedRedirectHandler())
    request_headers = {"User-Agent": _USER_AGENT}
    if headers:
        request_headers.update(headers)
    req = urllib.request.Request(
        checked, headers=request_headers, method=method
    )
    return opener.open(req, timeout=timeout)


def _fetch_text(url: str, timeout: float) -> str:
    with _open_download(url, timeout) as resp:
        data = resp.read(_INDEX_MAX_BYTES + 1)
    if len(data) > _INDEX_MAX_BYTES:
        raise RuntimeError("索引响应过大")
    return data.decode("utf-8", errors="ignore")


# ================= 镜像连通性探测（只读） =================


def _probe_pypi_candidate(candidate: dict[str, str]) -> dict[str, Any]:
    key = str(candidate.get("key") or "")
    label = str(candidate.get("label") or key)
    url = str(candidate.get("url") or "")
    started = time.monotonic()
    ok = False
    error = ""
    try:
        with _open_download(url, timeout=MIRROR_PROBE_TIMEOUT) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            try:
                # 只读前几 KB，避免下载整页索引
                resp.read(2048)
            except Exception:
                pass
            ok = 200 <= status < 400
            if not ok:
                error = f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        error = f"HTTP {exc.code}"
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__
    latency_ms = int(round((time.monotonic() - started) * 1000))
    return {
        "key": key,
        "label": label,
        "url": url,
        "ok": ok,
        "latency_ms": latency_ms,
        "error": error,
    }


def _probe_chromium_candidate(candidate: dict[str, str]) -> dict[str, Any]:
    key = str(candidate.get("key") or "")
    label = str(candidate.get("label") or key)
    url = str(candidate.get("url") or "")
    started = time.monotonic()
    ok = False
    error = ""
    try:
        with _open_download(url, timeout=MIRROR_PROBE_TIMEOUT, method="HEAD") as resp:
            status = int(getattr(resp, "status", 200) or 200)
            ok = status < 500
            if not ok:
                error = f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        if code == 405:
            # 部分主机不支持 HEAD：退回极小范围 GET（拿到响应头即断开）
            try:
                with _open_download(
                    url,
                    timeout=MIRROR_PROBE_TIMEOUT,
                    headers={"Range": "bytes=0-0"},
                ) as resp:
                    status = int(getattr(resp, "status", 200) or 200)
                    ok = status < 500
                    if not ok:
                        error = f"HTTP {status}"
            except urllib.error.HTTPError as exc2:
                code2 = int(exc2.code)
                if code2 < 500:
                    ok = True
                else:
                    error = f"HTTP {code2}"
            except Exception as exc2:
                error = str(exc2) or exc2.__class__.__name__
        elif code < 500:
            ok = True
        else:
            error = f"HTTP {code}"
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__
    latency_ms = int(round((time.monotonic() - started) * 1000))
    return {
        "key": key,
        "label": label,
        "url": url,
        "ok": ok,
        "latency_ms": latency_ms,
        "error": error,
    }


def _run_probe_all() -> dict[str, list[dict[str, Any]]]:
    pypi_candidates = list(PYPI_MIRROR_CANDIDATES)
    chromium_candidates = list(CHROMIUM_MIRROR_CANDIDATES)
    workers = max(1, len(pypi_candidates) + len(chromium_candidates))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pypi_futures = [
            pool.submit(_probe_pypi_candidate, item) for item in pypi_candidates
        ]
        chromium_futures = [
            pool.submit(_probe_chromium_candidate, item)
            for item in chromium_candidates
        ]
        pypi = [future.result() for future in pypi_futures]
        chromium = [future.result() for future in chromium_futures]
    return {"pypi": pypi, "chromium": chromium}


def probe_mirrors(force: bool = False) -> dict[str, list[dict[str, Any]]]:
    """并发探测固定镜像候选的连通性。

    只读网络请求：不写文件、不下载大文件、不触发安装；结果缓存 60 秒。
    """
    global _MIRROR_PROBE_CACHE, _MIRROR_PROBE_AT
    with _MIRROR_PROBE_LOCK:
        now = time.monotonic()
        cached = _MIRROR_PROBE_CACHE
        if (
            not force
            and cached
            and (now - _MIRROR_PROBE_AT) < MIRROR_PROBE_CACHE_TTL
        ):
            return {
                "pypi": [dict(item) for item in cached.get("pypi", [])],
                "chromium": [dict(item) for item in cached.get("chromium", [])],
            }
        data = _run_probe_all()
        _MIRROR_PROBE_CACHE = {
            "pypi": [dict(item) for item in data.get("pypi", [])],
            "chromium": [dict(item) for item in data.get("chromium", [])],
        }
        _MIRROR_PROBE_AT = time.monotonic()
        return {
            "pypi": [dict(item) for item in _MIRROR_PROBE_CACHE["pypi"]],
            "chromium": [dict(item) for item in _MIRROR_PROBE_CACHE["chromium"]],
        }


def _fragment_sha256(fragment: str) -> str:
    for item in (fragment or "").split("&"):
        key, sep, value = item.partition("=")
        if sep and key.strip().lower() == "sha256":
            return value.strip().lower()
    return ""


def _resolve_wheel(base_url: str, pkg: str) -> tuple[str, str, str]:
    spec = _WHEEL_SPECS[pkg]
    index_url = _validate_download_url(base_url.rstrip("/") + "/" + spec["project"] + "/")
    text = _fetch_text(index_url, INDEX_TIMEOUT)
    hrefs = re.findall(r'href=["\']([^"\']+)["\']', text, flags=re.IGNORECASE)
    mapping: dict[str, tuple[str, str]] = {}
    for href in hrefs:
        href = html_lib.unescape(href).strip()
        if not href:
            continue
        full = urllib.parse.urljoin(index_url, href)
        url, _, fragment = full.partition("#")
        filename = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
        if (
            not filename.lower().endswith(".whl")
            or "/" in filename
            or "\\" in filename
            or filename in (".", "..")
            or filename in mapping
        ):
            continue
        mapping[filename] = (url, _fragment_sha256(fragment))
    selected = _select_wheel(pkg, list(mapping.keys()))
    if not selected:
        raise RuntimeError(f"索引中未找到 {pkg} 匹配当前 Python 的 wheel")
    url, sha256 = mapping[selected]
    _validate_download_url(url)
    return selected, url, sha256


def _remove_file_quietly(path: str) -> None:
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(256 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _content_range_total(value: str) -> tuple[int, int]:
    """解析 Content-Range（bytes start-end/total），返回 (start, total)。"""
    match = re.match(
        r"bytes\s+(\d+)-(\d+)/(\d+|\*)", str(value or "").strip(), re.IGNORECASE
    )
    if not match:
        return -1, 0
    start = int(match.group(1))
    total = int(match.group(3)) if match.group(3).isdigit() else 0
    return start, total


def _log_note(log: Callable[[str], None] | None, line: str) -> None:
    if log is None:
        return
    try:
        log(line)
    except Exception:
        pass


def _resolve_segment_count(value: Any) -> int:
    if value is None:
        return WHEEL_SEGMENT_COUNT
    try:
        count = int(value)
    except (TypeError, ValueError):
        return WHEEL_SEGMENT_COUNT
    return max(1, min(WHEEL_MAX_SEGMENTS, count))


def _segment_part_paths(tmp: str) -> list[str]:
    found: list[str] = []
    for path in glob.glob(tmp + "[0-9]*"):
        suffix = path[len(tmp) :]
        if suffix.isdigit():
            found.append(path)
    return sorted(found)


def _cleanup_segment_parts(tmp: str) -> None:
    for path in _segment_part_paths(tmp):
        _remove_file_quietly(path)


def _probe_range_total(checked_url: str, stall: float) -> int:
    """用 Range: bytes=0-0 探测总长度；不支持 Range 或拿不到总长度返回 0。"""
    try:
        with _open_download(
            checked_url,
            timeout=stall,
            headers={"Range": "bytes=0-0"},
        ) as resp:
            status = getattr(resp, "status", None)
            if status != 206:
                return 0
            headers = getattr(resp, "headers", None)
            content_range = (
                headers.get("Content-Range") if headers is not None else ""
            )
            start, total = _content_range_total(content_range or "")
            if start != 0 or total <= 0:
                return 0
            return total
    except _InstallCancelled:
        raise
    except Exception:
        return 0


def _download_single(
    checked_url: str,
    tmp: str,
    existing: int,
    *,
    timeout: float,
    stall_timeout: float,
    cancel_event: threading.Event | None,
    on_progress: Callable[[int, int], None] | None,
) -> None:
    """单连接下载（支持 Range 续传 / 停滞超时）；镜像 fallback 与旧版 .part 续传共用。"""
    total_deadline = time.monotonic() + max(1.0, float(timeout))
    stall = max(1.0, float(stall_timeout))

    resp = None
    if existing > 0:
        try:
            resp = _open_download(
                checked_url,
                timeout=stall,
                headers={"Range": f"bytes={existing}-"},
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                # 已下载部分可能已经完整：跳过下载，直接校验现有 .part
                resp = None
            else:
                raise
    else:
        resp = _open_download(checked_url, timeout=stall)

    if resp is not None:
        with resp:
            status = getattr(resp, "status", None)
            headers = getattr(resp, "headers", None)
            content_range = (
                headers.get("Content-Range") if headers is not None else None
            )
            raw_length = (
                headers.get("Content-Length") if headers is not None else None
            )
            content_length = (
                int(raw_length)
                if raw_length and str(raw_length).isdigit()
                else 0
            )
            range_start, range_total = _content_range_total(content_range or "")
            resumed = status == 206 and existing > 0
            if resumed:
                if range_start >= 0 and range_start != existing:
                    raise RuntimeError("续传响应范围与本地 .part 不一致")
                mode = "ab"
                size = existing
                total = range_total or (
                    content_length + existing if content_length else 0
                )
            else:
                # 服务器不支持 Range（返回 200）或首次下载：截断重写
                mode = "wb"
                size = 0
                total = content_length
            if total and total > _MAX_WHEEL_BYTES:
                _remove_file_quietly(tmp)
                raise RuntimeError("wheel 文件过大")
            reader = getattr(resp, "read1", None) or resp.read
            last_data_at = time.monotonic()
            last_report_at = 0.0
            last_report_pct = -1.0
            reported_size = -1
            if on_progress is not None:
                try:
                    on_progress(size, total)
                except Exception:
                    pass
                last_report_at = time.monotonic()
                last_report_pct = (100.0 * size / total) if total else -1.0
                reported_size = size
            with open(tmp, mode) as handle:
                while True:
                    _check_cancel(cancel_event)
                    now = time.monotonic()
                    if now > total_deadline:
                        raise RuntimeError(
                            f"下载超时（总时长超过 {int(timeout)}s）"
                        )
                    if now - last_data_at > stall:
                        raise RuntimeError(
                            f"下载停滞（超过 {int(stall)}s 无新数据）"
                        )
                    try:
                        chunk = reader(64 * 1024)
                    except TimeoutError as exc:
                        raise RuntimeError(
                            f"下载停滞（超过 {int(stall)}s 无新数据）"
                        ) from exc
                    if not chunk:
                        break
                    handle.write(chunk)
                    size += len(chunk)
                    last_data_at = time.monotonic()
                    if size > _MAX_WHEEL_BYTES:
                        handle.close()
                        _remove_file_quietly(tmp)
                        raise RuntimeError("wheel 文件过大")
                    if on_progress is not None:
                        now2 = time.monotonic()
                        pct = (100.0 * size / total) if total else -1.0
                        if (
                            now2 - last_report_at >= 1.0
                            or (total and (pct - last_report_pct) >= 5.0)
                        ):
                            try:
                                on_progress(size, total)
                            except Exception:
                                pass
                            last_report_at = now2
                            last_report_pct = pct
                            reported_size = size
            if on_progress is not None and reported_size != size:
                try:
                    on_progress(size, total)
                except Exception:
                    pass
            if total and size < total:
                # 连接被提前关闭：保留 .part 供下次续传
                raise RuntimeError(f"下载未完成（{size} / {total} 字节）")


class _SegmentAborted(Exception):
    """其他分段已失败，本分段提前退出（不覆盖原始错误）。"""


def _merge_segment_parts(
    tmp: str,
    paths: list[str],
    total: int,
    cancel_event: threading.Event | None,
) -> None:
    _remove_file_quietly(tmp)
    written = 0
    try:
        with open(tmp, "wb") as out:
            for path in paths:
                with open(path, "rb") as handle:
                    while True:
                        _check_cancel(cancel_event)
                        chunk = handle.read(512 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > _MAX_WHEEL_BYTES:
                            raise RuntimeError("wheel 文件过大")
                        out.write(chunk)
    except BaseException:
        _remove_file_quietly(tmp)
        raise
    if written != total:
        _remove_file_quietly(tmp)
        raise RuntimeError(f"分段合并大小不一致（{written} / {total} 字节）")


def _download_segmented(
    checked_url: str,
    tmp: str,
    total: int,
    seg_count: int,
    *,
    timeout: float,
    stall_timeout: float,
    cancel_event: threading.Event | None,
    on_progress: Callable[[int, int], None] | None,
    log: Callable[[str], None] | None,
) -> None:
    """多段并发下载到 tmp+str(i)，全部完成后按序拼接为 tmp（保留各段续传）。"""
    seg_size = max(1, (total + seg_count - 1) // seg_count)
    ranges: list[tuple[int, int]] = []
    for index in range(seg_count):
        start = index * seg_size
        if start >= total:
            break
        end = min(total, start + seg_size) - 1
        ranges.append((start, end))
    seg_count = len(ranges)
    stall = max(1.0, float(stall_timeout))
    deadline = time.monotonic() + max(1.0, float(timeout))
    abort_event = threading.Event()
    progress_lock = threading.Lock()
    error_lock = threading.Lock()
    errors: list[BaseException] = []
    progress_state: dict[str, Any] = {
        "sizes": [0] * seg_count,
        "reported_at": 0.0,
        "reported_pct": -1.0,
        "reported_size": -1,
    }

    def _report(force: bool = False) -> None:
        if on_progress is None:
            return
        with progress_lock:
            done = sum(progress_state["sizes"])
            now = time.monotonic()
            pct = (100.0 * done / total) if total else -1.0
            if not force:
                if now - progress_state["reported_at"] < 1.0 and not (
                    total and (pct - progress_state["reported_pct"]) >= 5.0
                ):
                    return
            progress_state["reported_at"] = now
            progress_state["reported_pct"] = pct
            progress_state["reported_size"] = done
        try:
            on_progress(done, total)
        except Exception:
            pass

    for index, (start, end) in enumerate(ranges):
        path = f"{tmp}{index}"
        expected = end - start + 1
        try:
            existing = os.path.getsize(path) if os.path.isfile(path) else 0
        except OSError:
            existing = 0
        if existing > expected:
            _remove_file_quietly(path)
            existing = 0
        progress_state["sizes"][index] = existing
    _report(force=True)

    def _run_segment(index: int, start: int, end: int) -> None:
        path = f"{tmp}{index}"
        expected = end - start + 1
        attempts = len(WHEEL_RETRY_DELAYS) + 1
        last_error: BaseException | None = None
        for attempt in range(attempts):
            _check_cancel(cancel_event)
            if abort_event.is_set():
                raise _SegmentAborted()
            try:
                try:
                    existing = os.path.getsize(path) if os.path.isfile(path) else 0
                except OSError:
                    existing = 0
                if existing > expected:
                    _remove_file_quietly(path)
                    existing = 0
                if existing == expected:
                    with progress_lock:
                        progress_state["sizes"][index] = expected
                    return
                headers = {"Range": f"bytes={start + existing}-{end}"}
                resp = _open_download(checked_url, timeout=stall, headers=headers)
                with resp:
                    status = getattr(resp, "status", None)
                    if status != 206:
                        raise RuntimeError(
                            f"分段请求未返回 206（HTTP {status or '未知'}）"
                        )
                    rheaders = getattr(resp, "headers", None)
                    content_range = (
                        rheaders.get("Content-Range")
                        if rheaders is not None
                        else ""
                    )
                    range_start, range_total = _content_range_total(
                        content_range or ""
                    )
                    if range_start != start + existing:
                        raise RuntimeError("分段响应范围与请求不一致")
                    if range_total and range_total != total:
                        raise RuntimeError("分段响应总长度与探测结果不一致")
                    reader = getattr(resp, "read1", None) or resp.read
                    size = existing
                    last_data_at = time.monotonic()
                    with open(path, "ab" if existing > 0 else "wb") as handle:
                        while size < expected:
                            _check_cancel(cancel_event)
                            if abort_event.is_set():
                                raise _SegmentAborted()
                            now = time.monotonic()
                            if now > deadline:
                                raise RuntimeError(
                                    f"下载超时（总时长超过 {int(timeout)}s）"
                                )
                            if now - last_data_at > stall:
                                raise RuntimeError(
                                    f"下载停滞（超过 {int(stall)}s 无新数据）"
                                )
                            try:
                                chunk = reader(
                                    min(64 * 1024, expected - size)
                                )
                            except TimeoutError as exc:
                                raise RuntimeError(
                                    f"下载停滞（超过 {int(stall)}s 无新数据）"
                                ) from exc
                            if not chunk:
                                break
                            if size + len(chunk) > expected:
                                chunk = chunk[: expected - size]
                            handle.write(chunk)
                            size += len(chunk)
                            last_data_at = time.monotonic()
                            with progress_lock:
                                progress_state["sizes"][index] = size
                                total_done = sum(progress_state["sizes"])
                            if total_done > _MAX_WHEEL_BYTES:
                                raise RuntimeError("wheel 文件过大")
                            _report()
                    if size < expected:
                        raise RuntimeError(
                            f"分段未下完（{size} / {expected} 字节）"
                        )
                with progress_lock:
                    progress_state["sizes"][index] = expected
                return
            except _InstallCancelled:
                raise
            except _SegmentAborted:
                raise
            except Exception as exc:
                last_error = exc
                if attempt < len(WHEEL_RETRY_DELAYS):
                    delay = WHEEL_RETRY_DELAYS[attempt]
                    _log_note(
                        log,
                        f"分段 {index + 1}/{seg_count} 下载失败（{exc}），"
                        f"{delay:.0f}s 后重试"
                        f"（第 {attempt + 1}/{len(WHEEL_RETRY_DELAYS)} 次）",
                    )
                    _sleep_cancelable(delay, cancel_event)
                else:
                    abort_event.set()
        raise RuntimeError(str(last_error) or "分段下载失败")

    def _worker(index: int, start: int, end: int) -> None:
        try:
            _run_segment(index, start, end)
        except _SegmentAborted:
            pass
        except BaseException as exc:
            abort_event.set()
            with error_lock:
                errors.append(exc)

    threads: list[threading.Thread] = []
    for index, (start, end) in enumerate(ranges):
        thread = threading.Thread(
            target=_worker,
            args=(index, start, end),
            daemon=True,
            name=f"push-hub-engine-seg-{index}",
        )
        threads.append(thread)
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    if cancel_event is not None and cancel_event.is_set():
        raise _InstallCancelled()
    for exc in errors:
        if isinstance(exc, _InstallCancelled):
            raise exc
    if errors:
        raise RuntimeError(f"分段下载失败: {errors[0]}") from errors[0]

    with progress_lock:
        done = sum(progress_state["sizes"])
    if on_progress is not None and progress_state["reported_size"] != done:
        _report(force=True)

    paths = [f"{tmp}{index}" for index in range(seg_count)]
    for index, (start, end) in enumerate(ranges):
        expected = end - start + 1
        try:
            actual = os.path.getsize(paths[index])
        except OSError:
            actual = -1
        if actual != expected:
            raise RuntimeError(f"分段 {index + 1} 大小校验失败（{actual} / {expected}）")
    _merge_segment_parts(tmp, paths, total, cancel_event)
    for path in paths:
        _remove_file_quietly(path)
    _log_note(
        log,
        f"分段下载完成：{seg_count} 段 · {_mb_text(total)} MB",
    )


def _download_file(
    url: str,
    dest: str,
    *,
    timeout: float = WHEEL_TIMEOUT,
    stall_timeout: float = WHEEL_STALL_TIMEOUT,
    cancel_event: threading.Event | None = None,
    sha256: str = "",
    on_progress: Callable[[int, int], None] | None = None,
    segments: int | None = None,
    log: Callable[[str], None] | None = None,
) -> None:
    """下载 wheel 到 dest（先写 .part）：

    - 分段并发（默认 4 段、上限 6）：先用 Range: bytes=0-0 探测总长度；支持 Range
      且文件足够大时每段独立 `_open_download`（保留 https/白名单/端口/无认证/重定向
      重校验）、独立停滞超时与同段退避重试，全部完成后按序拼接为 .part；
      不支持 Range 或拿不到总长度时自动退回单连接下载；
    - 单连接路径保留 .part 续传：206 追加写，200 截断重写；连续 stall_timeout 秒
      没有新字节视为停滞（socket 读超时同值）；
    - 旧版遗留的整文件 .part 优先走单连接续传（清理混杂的分段文件并记日志）；
    - timeout 只作宽松总时长兜底；最终校验始终针对拼接后的完整 .part 做 sha256
      与 zip 校验，校验失败会清理 .part 与分段文件；
    - 网络类失败保留 .part / 分段文件供重试 / 换源续传；进度通过
      on_progress(downloaded, total) 汇总回报（约每 1 秒或每 5% 一次）。
    """
    checked_url = _validate_download_url(url)
    expected = str(sha256 or "").strip().lower()
    if expected and not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError("索引提供的 sha256 摘要格式非法")
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = dest + ".part"
    existing = 0
    try:
        if os.path.isfile(tmp):
            existing = os.path.getsize(tmp)
    except OSError:
        existing = 0
    if existing < 0 or existing > _MAX_WHEEL_BYTES:
        _remove_file_quietly(tmp)
        existing = 0

    stall = max(1.0, float(stall_timeout))
    seg_count = _resolve_segment_count(segments)

    if existing > 0:
        stray = _segment_part_paths(tmp)
        if stray:
            _log_note(
                log,
                "发现旧版整文件 .part 与分段残留并存，沿用整文件单连接续传并清理分段文件",
            )
            _cleanup_segment_parts(tmp)
        else:
            _log_note(log, "发现旧版整文件 .part，沿用单连接续传")
        _download_single(
            checked_url,
            tmp,
            existing,
            timeout=timeout,
            stall_timeout=stall,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
    else:
        total = 0
        if seg_count > 1:
            _check_cancel(cancel_event)
            total = _probe_range_total(checked_url, stall)
            _check_cancel(cancel_event)
            if total > _MAX_WHEEL_BYTES:
                _remove_file_quietly(tmp)
                raise RuntimeError("wheel 文件过大")
        if total >= WHEEL_SEGMENT_MIN_TOTAL and seg_count > 1:
            _log_note(
                log,
                f"启用 {seg_count} 段并发下载（共 {_mb_text(total)} MB）",
            )
            _download_segmented(
                checked_url,
                tmp,
                total,
                seg_count,
                timeout=timeout,
                stall_timeout=stall,
                cancel_event=cancel_event,
                on_progress=on_progress,
                log=log,
            )
        else:
            if seg_count > 1 and _segment_part_paths(tmp):
                _log_note(
                    log,
                    "下载源不支持分段或未返回总长度，清理分段残留并退回单连接下载",
                )
                _cleanup_segment_parts(tmp)
            elif seg_count > 1 and total == 0:
                _log_note(
                    log,
                    "下载源不支持分段或未返回总长度，退回单连接下载",
                )
            _download_single(
                checked_url,
                tmp,
                0,
                timeout=timeout,
                stall_timeout=stall,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )

    if not os.path.isfile(tmp):
        raise RuntimeError("下载内容为空")
    size = os.path.getsize(tmp)
    if size > _MAX_WHEEL_BYTES:
        _remove_file_quietly(tmp)
        _cleanup_segment_parts(tmp)
        raise RuntimeError("wheel 文件过大")
    if size < 1024:
        _remove_file_quietly(tmp)
        _cleanup_segment_parts(tmp)
        raise RuntimeError("下载内容过小，可能不是有效的 wheel 文件")
    if expected and _sha256_file(tmp) != expected:
        _remove_file_quietly(tmp)
        _remove_file_quietly(dest)
        _cleanup_segment_parts(tmp)
        raise RuntimeError("wheel sha256 校验失败")
    if not zipfile.is_zipfile(tmp):
        _remove_file_quietly(tmp)
        _cleanup_segment_parts(tmp)
        raise RuntimeError("下载内容不是有效的 wheel（zip）文件")
    os.replace(tmp, dest)


def _restore_zip_mode(
    info: zipfile.ZipInfo,
    target: str,
    log: Callable[[str], None] | None = None,
) -> None:
    """按 zip 的 Unix 权限位恢复可执行权限（zipfile.extract 不保留权限位）。"""
    try:
        mode = (info.external_attr >> 16) & 0xFFFF
        if not mode or not (mode & 0o111):
            return
        os.chmod(target, mode & 0o7777)
    except Exception as exc:
        _log_note(log, f"恢复可执行权限失败（{info.filename}）：{exc}")


def _ensure_playwright_node_executable(
    vendor_dir: str,
    log: Callable[[str], None] | None = None,
) -> str:
    """兜底：vendor 里的 Playwright Node 驱动若不可执行，再尝试补 0o755。"""
    node_path = os.path.join(vendor_dir, "playwright", "driver", "node")
    if os.path.isfile(node_path) and not os.access(node_path, os.X_OK):
        try:
            os.chmod(node_path, 0o755)
            _log_note(log, f"已为 Playwright Node 驱动补加可执行权限：{node_path}")
        except Exception as exc:
            _log_note(
                log,
                f"补加 Playwright Node 驱动可执行权限失败（{node_path}）：{exc}",
            )
    return node_path


def _install_wheel(
    wheel_path: str,
    vendor_dir: str,
    tmp_dir: str,
    log: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """解压 wheel 到临时目录，再逐项覆盖进 vendor（旧的同名包目录整体替换）。"""
    os.makedirs(vendor_dir, exist_ok=True)
    os.makedirs(tmp_dir, exist_ok=True)
    extract_root = tempfile.mkdtemp(prefix="wheel_", dir=tmp_dir)
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            infos = archive.infolist()
            for info in infos:
                _check_cancel(cancel_event)
                norm = info.filename.replace("\\", "/")
                parts = [part for part in norm.split("/") if part not in ("", ".")]
                if norm.startswith("/") or ".." in parts or ":" in norm.split("/")[0]:
                    raise RuntimeError(f"wheel 包含非法路径: {info.filename}")
            for info in infos:
                _check_cancel(cancel_event)
                target = archive.extract(info, extract_root)
                _restore_zip_mode(info, target, log)
        for entry in sorted(os.listdir(extract_root)):
            _check_cancel(cancel_event)
            src = os.path.join(extract_root, entry)
            dst = os.path.join(vendor_dir, entry)
            if os.path.isdir(dst) and not os.path.islink(dst):
                shutil.rmtree(dst)
            elif os.path.lexists(dst):
                os.remove(dst)
            shutil.move(src, dst)
        _ensure_playwright_node_executable(vendor_dir, log)
    finally:
        shutil.rmtree(extract_root, ignore_errors=True)


def _mb_text(value: Any) -> str:
    try:
        return f"{float(value) / (1024 * 1024):.1f}"
    except (TypeError, ValueError):
        return "0.0"


def _sleep_cancelable(
    seconds: float, cancel_event: threading.Event | None
) -> None:
    if seconds <= 0:
        return
    if cancel_event is not None:
        if cancel_event.wait(seconds):
            raise _InstallCancelled()
        return
    time.sleep(seconds)


def _speedtest_url(
    url: str,
    *,
    max_bytes: int = WHEEL_SPEEDTEST_BYTES,
    seconds: float = WHEEL_SPEEDTEST_SECONDS,
    cancel_event: threading.Event | None = None,
) -> int:
    """小体积试速：Range 读取至多 max_bytes 或 seconds 秒，返回吞吐 bytes/s。

    只读、不写文件；URL 仍走 `_open_download` 的完整安全校验；失败返回 0。
    """
    checked = _validate_download_url(url)
    limit = max(1, int(max_bytes))
    started = time.monotonic()
    deadline = started + max(0.1, float(seconds))
    got = 0
    try:
        with _open_download(
            checked,
            timeout=max(1.0, float(seconds)),
            headers={"Range": f"bytes=0-{limit - 1}"},
        ) as resp:
            reader = getattr(resp, "read1", None) or resp.read
            while got < limit:
                _check_cancel(cancel_event)
                if time.monotonic() > deadline:
                    break
                try:
                    chunk = reader(min(64 * 1024, limit - got))
                except TimeoutError:
                    break
                if not chunk:
                    break
                got += len(chunk)
    except _InstallCancelled:
        raise
    except Exception:
        return 0
    if got <= 0:
        return 0
    elapsed = max(time.monotonic() - started, 1e-3)
    return int(got / elapsed)


def _speedtest_order(
    indexes: list[tuple[str, str]],
    *,
    pkg: str,
    log: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[tuple[str, str]]:
    """按小体积试速吞吐选源：首源达标即用；否则继续试并取最快。"""
    if len(indexes) <= 1:
        return list(indexes)
    results: list[tuple[int, int, tuple[str, str]]] = []
    for order, (key, base_url) in enumerate(indexes):
        _check_cancel(cancel_event)
        rate = 0
        detail = ""
        try:
            _filename, wheel_url, _sha = _resolve_wheel(base_url, pkg)
        except _InstallCancelled:
            raise
        except Exception as exc:
            detail = f"解析失败（{exc}）"
        else:
            rate = _speedtest_url(wheel_url, cancel_event=cancel_event)
            detail = f"{rate / 1024:.0f} KB/s" if rate > 0 else "失败（0 KB/s）"
        _log_note(log, f"[{key}] 试速 {detail}")
        results.append((rate, order, (key, base_url)))
        if rate >= WHEEL_SPEEDTEST_THRESHOLD_BPS:
            break
    if not results:
        return list(indexes)
    best_rate, _best_order, best = max(
        results, key=lambda item: (item[0], -item[1])
    )
    if best_rate <= 0:
        _log_note(log, "试速未获得有效吞吐，保留原源顺序")
        return list(indexes)
    _log_note(
        log,
        f"试速选源：选中 {best[0]}（{best_rate / 1024:.0f} KB/s）",
    )
    return [best] + [item for item in indexes if item != best]


def _download_stage_text(
    pkg: str, downloaded: int, total_bytes: int, rate_bps: float
) -> str:
    """下载阶段文案：MB 进度 + 平均速率（MB/s）+ 预计剩余秒数。"""
    if total_bytes and total_bytes > 0:
        text = (
            f"下载 {pkg}：{_mb_text(downloaded)} / "
            f"{_mb_text(total_bytes)} MB"
        )
    else:
        text = f"下载 {pkg}：已下载 {_mb_text(downloaded)} MB"
    if rate_bps and rate_bps > 0:
        text += f" · {rate_bps / (1024 * 1024):.1f} MB/s"
        if total_bytes and total_bytes > 0:
            remaining = max(0, int(total_bytes) - int(downloaded))
            if remaining <= 0:
                text += " · 约 0 秒"
            else:
                eta = remaining / rate_bps
                text += f" · 约 {max(1, int(eta + 0.5))} 秒"
    return text


def _install_wheels(
    root: str,
    vendor_dir: str,
    tmp_dir: str,
    mirror: str,
    cancel_event: threading.Event | None,
    log: Callable[[str], None],
) -> None:
    packages = ["playwright", "pyee"]
    for module_name in ("greenlet", "typing_extensions"):
        if not _module_available(module_name):
            packages.append(module_name)
            log(f"当前解释器缺少 {module_name}，一并下载安装对应 wheel")
    indexes = _index_candidates(mirror)
    if _normalize_mirror_key(mirror, PYPI_MIRROR_KEYS) == "auto":
        # 仅「自动」按实测吞吐选源；显式选择时始终优先用所选源，失败才回退
        indexes = _speedtest_order(
            indexes, pkg=packages[0], log=log, cancel_event=cancel_event
        )
    total = max(1, len(packages))
    for idx, pkg in enumerate(packages):
        _check_cancel(cancel_event)
        range_start = 10 + int(32 * idx / total)
        range_end = 10 + int(32 * (idx + 1) / total)
        span = max(1, range_end - range_start - 1)
        stage_range_start = 4 + int(72 * idx / total)
        stage_range_end = 4 + int(72 * (idx + 1) / total)
        stage_span = max(1, stage_range_end - stage_range_start)
        _update_status(
            root,
            state="installing",
            stage=f"下载 {pkg}…",
            progress=range_start,
        )
        _update_stage(
            root,
            "components",
            state="installing",
            progress=stage_range_start,
            detail=f"下载 {pkg}…",
            error="",
        )

        def _make_progress(
            pkg_name: str,
            base: int,
            width: int,
            stage_base: int,
            stage_width: int,
        ) -> Callable[[int, int], None]:
            rate_state: dict[str, float | None] = {"started": None, "bytes": 0.0}

            def _on_progress(downloaded: int, total_bytes: int) -> None:
                now = time.monotonic()
                if rate_state["started"] is None:
                    rate_state["started"] = now
                    rate_state["bytes"] = float(downloaded)
                elapsed = max(now - float(rate_state["started"]), 0.001)
                gained = max(0.0, float(downloaded) - float(rate_state["bytes"]))
                rate_bps = gained / elapsed
                fraction = 0.0
                if total_bytes and total_bytes > 0:
                    fraction = max(
                        0.0, min(1.0, float(downloaded) / float(total_bytes))
                    )
                progress = base + int(width * fraction)
                stage_text = _download_stage_text(
                    pkg_name, downloaded, total_bytes, rate_bps
                )
                _update_status(
                    root,
                    state="installing",
                    stage=stage_text,
                    progress=min(max(base, progress), base + width),
                )
                _update_stage(
                    root,
                    "components",
                    progress=min(
                        max(stage_base, stage_base + int(stage_width * fraction)),
                        stage_base + stage_width,
                    ),
                    detail=stage_text,
                )

            return _on_progress

        on_progress = _make_progress(
            pkg, range_start, span, stage_range_start, stage_span
        )
        ok = False
        errors: list[str] = []
        for source_index, (label, base_url) in enumerate(indexes):
            _check_cancel(cancel_event)
            resolved: tuple[str, str, str] | None = None
            failure = ""
            attempts = len(WHEEL_RETRY_DELAYS) + 1
            for attempt in range(attempts):
                _check_cancel(cancel_event)
                try:
                    if resolved is None:
                        resolved = _resolve_wheel(base_url, pkg)
                        log(f"[{label}] 找到 {resolved[0]}，开始下载…")
                    filename, url, sha256 = resolved
                    dest = os.path.join(tmp_dir, filename)
                    _download_file(
                        url,
                        dest,
                        timeout=WHEEL_TIMEOUT,
                        stall_timeout=WHEEL_STALL_TIMEOUT,
                        cancel_event=cancel_event,
                        sha256=sha256,
                        on_progress=on_progress,
                        log=log,
                    )
                    _check_cancel(cancel_event)
                    _install_wheel(dest, vendor_dir, tmp_dir, log, cancel_event)
                    _remove_file_quietly(dest)
                    log(f"[{label}] {filename} 已安装到 vendor")
                    ok = True
                    break
                except _InstallCancelled:
                    raise
                except Exception as exc:
                    failure = f"[{label}] 安装 {pkg} 失败: {exc}"
                    if attempt < len(WHEEL_RETRY_DELAYS):
                        delay = WHEEL_RETRY_DELAYS[attempt]
                        log(
                            f"[{label}] 下载 {pkg} 失败（{exc}），"
                            f"{delay:.0f}s 后重试"
                            f"（第 {attempt + 1}/{len(WHEEL_RETRY_DELAYS)} 次）"
                        )
                        _sleep_cancelable(delay, cancel_event)
                    else:
                        log(failure)
            if ok:
                break
            if failure:
                errors.append(failure)
                if source_index < len(indexes) - 1:
                    log(f"[{label}] 镜像源失败，切换下一个镜像源重试 {pkg}")
        if not ok:
            detail = errors[-1] if errors else "未知错误"
            raise RuntimeError(f"无法安装 {pkg} 组件：{detail}")
        _update_status(
            root,
            stage=f"已安装 {pkg}",
            progress=range_end,
        )
        _update_stage(
            root,
            "components",
            progress=stage_range_end,
            detail=f"已安装 {pkg}",
        )


# ================= 子进程执行（流式输出） =================


def _selected_node_key(vendor_dir: Any) -> str:
    return _norm_root(vendor_dir)


def _selected_node_file(vendor_dir: Any) -> str:
    """安装器自动选中的 node 路径文件：与 vendor 同级的 node_selected.txt。"""
    base = _norm_root(vendor_dir)
    if not base:
        return ""
    parent = os.path.dirname(base)
    return os.path.join(parent, NODE_SELECTED_FILE_NAME) if parent else ""


def _saved_node_file(data_dir: Any) -> str:
    """用户保存的 node 路径文件：<data_dir>/node_path.txt。"""
    root = _norm_root(data_dir)
    if not root:
        return ""
    return os.path.join(root, NODE_PATH_FILE_NAME)


def _read_node_file(path_file: Any) -> str:
    """读取 node 路径文件并清洗；不存在 / 为空 / 内容非法时返回空字符串。"""
    target = _clean(path_file)
    if not target:
        return ""
    try:
        if not os.path.isfile(target):
            return ""
        with open(target, encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
    except OSError:
        return ""
    cleaned, error = _sanitize_node_path(raw)
    if error:
        return ""
    return cleaned


def _is_executable_file(path: Any) -> bool:
    target = _clean(path)
    if not target:
        return False
    try:
        return os.path.isfile(target) and os.access(target, os.X_OK)
    except OSError:
        return False


def _node_version_tuple(value: Any) -> tuple[int, int, int] | None:
    """解析 node 版本输出中的 vX.Y.Z；解析失败返回 None。"""
    match = _NODE_VERSION_RE.search(str(value or ""))
    if not match:
        return None
    try:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except (TypeError, ValueError):
        return None


def _discover_node_candidates() -> list[str]:
    """返回系统里可能可用的 node 候选路径（去重、保序、不做全盘扫描）。

    先取 shutil.which("node")，再按 NODE_DISCOVERY_PATTERNS 固定模式 glob（只收集
    存在的普通文件）；候选总数上限 NODE_DISCOVERY_MAX_CANDIDATES。本函数只做路径
    发现，不运行候选校验。
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        text = _clean(raw)
        if not text:
            return
        try:
            text = os.path.abspath(text)
        except Exception:
            pass
        if text in seen:
            return
        seen.add(text)
        if len(candidates) < NODE_DISCOVERY_MAX_CANDIDATES:
            candidates.append(text)

    which_node = shutil.which("node")
    if which_node:
        _add(which_node)
    for pattern in NODE_DISCOVERY_PATTERNS:
        if len(candidates) >= NODE_DISCOVERY_MAX_CANDIDATES:
            break
        try:
            matched = glob.glob(os.path.expanduser(pattern))
        except Exception:
            matched = []
        for path in matched:
            if len(candidates) >= NODE_DISCOVERY_MAX_CANDIDATES:
                break
            try:
                if not os.path.isfile(path):
                    continue
            except OSError:
                continue
            _add(path)
    return candidates


def _discover_usable_node(
    log: Callable[[str], None] | None = None,
) -> tuple[str, str, list[tuple[str, str]]]:
    """逐个校验自动发现的 node 候选，返回 (选中路径, 版本输出, 已尝试[(路径, 结果)])。

    可用的按版本号降序（解析 vX.Y.Z；解析失败排在后面）取最高者。
    静默执行：不记日志（log 参数保留以兼容旧调用）。
    """
    candidates = _discover_node_candidates()
    tried: list[tuple[str, str]] = []
    usable: list[tuple[tuple[int, int, int] | None, int, str, str]] = []
    for order, candidate in enumerate(candidates):
        ok, reason, version = _verify_node_version(candidate)
        if ok:
            usable.append(
                (_node_version_tuple(version), order, candidate, version)
            )
            tried.append((candidate, f"可用：{version or '版本未知'}"))
        else:
            tried.append((candidate, reason))
    if not usable:
        return "", "", tried

    def _sort_key(
        item: tuple[tuple[int, int, int] | None, int, str, str]
    ) -> tuple[int, int, int, int, int]:
        parsed, order, _path, _version = item
        if parsed is None:
            return (1, 0, 0, 0, order)
        return (0, -parsed[0], -parsed[1], -parsed[2], order)

    usable.sort(key=_sort_key)
    _parsed, _order, path, version = usable[0]
    return path, version, tried


def _sanitize_node_path(raw: Any) -> tuple[str, str]:
    """清洗用户输入的 node 路径；返回 (清洗后的路径, 错误原因)。"""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if len(text) > NODE_PATH_MAX_LENGTH:
        return "", f"路径过长（上限 {NODE_PATH_MAX_LENGTH} 个字符）"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return "", "路径包含换行或控制字符"
    return text, ""


def _node_version_text(output: Any) -> str:
    lines = [
        line.strip()
        for line in str(output or "").splitlines()
        if line.strip()
    ]
    if not lines:
        return ""
    return lines[-1][:120]


def _verify_node_version(path: str) -> tuple[bool, str, str]:
    """运行 `<path> --version` 校验候选 node；返回 (是否可用, 失败原因, 版本输出)。

    仅使用参数列表启动（不经过 shell），超时 NODE_PATH_VERIFY_TIMEOUT 秒。
    """
    target = str(path or "").strip()
    if not target:
        return False, "路径为空", ""
    try:
        result = subprocess.run(
            [target, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NODE_PATH_VERIFY_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, f"自检超时（>{NODE_PATH_VERIFY_TIMEOUT}s）", ""
    except OSError as exc:
        return False, f"无法执行：{exc}", ""
    output = (result.stdout or "").strip()
    version = _node_version_text(output)
    if result.returncode == 0:
        return True, "", version
    summary = _node_output_summary(output)
    return (
        False,
        f"退出码 {result.returncode}：{summary or '无输出'}",
        version,
    )


def get_saved_node_path(data_dir: Any) -> str:
    """读取用户手动保存的 node 路径（不存在 / 为空 / 内容非法时返回空字符串）。"""
    return _read_node_file(_saved_node_file(data_dir))


def get_saved_node_path_info(data_dir: Any) -> dict[str, str]:
    """返回已保存的 node 路径与 `--version` 校验得到的版本（无保存值时均为空）。"""
    path = get_saved_node_path(data_dir)
    version = ""
    if path:
        ok, _reason, version = _verify_node_version(path)
        if not ok:
            version = ""
    return {"path": path, "version": version}


def set_saved_node_path(data_dir: Any, path: Any) -> dict[str, Any]:
    """校验并保存用户手动指定的 node 路径；空字符串表示清除。

    校验项：绝对路径、文件存在、可执行、`<path> --version` 退出码 0（超时 10 秒）。
    校验失败不写文件，返回 {"ok": False, "error": 原因}。
    """
    root = _norm_root(data_dir)
    if not root:
        return {"ok": False, "path": "", "version": "", "error": "无效的数据目录"}
    cleaned, error = _sanitize_node_path(path)
    if error:
        return {"ok": False, "path": "", "version": "", "error": error}
    path_file = _saved_node_file(root)
    vendor_dir = os.path.join(root, "vendor")
    selected_file = _selected_node_file(vendor_dir)

    def _drop_selected() -> None:
        """用户手动改了路径：作废安装器自动选中的 node_selected.txt。"""
        _clear_selected_node_memory(vendor_dir)
        if selected_file:
            try:
                if os.path.isfile(selected_file):
                    os.remove(selected_file)
            except OSError:
                pass

    if not cleaned:
        try:
            if os.path.isfile(path_file):
                os.remove(path_file)
        except OSError as exc:
            return {
                "ok": False,
                "path": "",
                "version": "",
                "error": f"清除已保存的 node 路径失败：{exc}",
            }
        _drop_selected()
        return {"ok": True, "path": "", "version": ""}
    if not os.path.isabs(cleaned):
        return {
            "ok": False,
            "path": cleaned,
            "version": "",
            "error": "请填写 node 的绝对路径",
        }
    if not os.path.isfile(cleaned):
        return {
            "ok": False,
            "path": cleaned,
            "version": "",
            "error": "路径不存在或不是文件",
        }
    if not os.access(cleaned, os.X_OK):
        return {
            "ok": False,
            "path": cleaned,
            "version": "",
            "error": "文件不可执行",
        }
    ok, reason, version = _verify_node_version(cleaned)
    if not ok:
        return {
            "ok": False,
            "path": cleaned,
            "version": version,
            "error": f"node 自检失败：{reason}",
        }
    try:
        os.makedirs(root, exist_ok=True)
        with open(path_file, "w", encoding="utf-8") as handle:
            handle.write(cleaned)
    except OSError as exc:
        return {
            "ok": False,
            "path": cleaned,
            "version": version,
            "error": f"保存 node 路径失败：{exc}",
        }
    _drop_selected()
    with _NODE_SELECT_LOCK:
        _SELECTED_NODE_PATHS[_selected_node_key(vendor_dir)] = cleaned
    return {"ok": True, "path": cleaned, "version": version}


def _clear_selected_node_memory(vendor_dir: Any) -> None:
    key = _selected_node_key(vendor_dir)
    if not key:
        return
    with _NODE_SELECT_LOCK:
        _SELECTED_NODE_PATHS.pop(key, None)


def _clear_selected_node(vendor_dir: Any) -> None:
    _clear_selected_node_memory(vendor_dir)
    path_file = _selected_node_file(vendor_dir)
    if path_file:
        try:
            if os.path.isfile(path_file):
                os.remove(path_file)
        except OSError:
            pass


NODE_BACKUP_SUFFIX = ".bundled.bak"


def _replace_bundled_node(vendor_dir: str, external_node: str) -> bool:
    """POSIX 下用外部 node 覆盖 Playwright 自带 node，供其派生的下载子进程使用。

    原自带 node 首次替换前备份为 <node>.bundled.bak（已存在则不覆盖）。
    任何异常都只记一条 warning（不写入安装日志）并返回 False。
    """
    if os.name != "posix":
        return False
    target = os.path.join(vendor_dir, "playwright", "driver", "node")
    try:
        if not os.path.exists(target):
            return False
        if os.path.samefile(target, external_node):
            return False
        backup = target + NODE_BACKUP_SUFFIX
        if not os.path.exists(backup):
            shutil.copy2(target, backup)
        shutil.copy2(external_node, target)
        os.chmod(target, 0o755)
        return True
    except Exception as exc:
        logger.warning(f"[推送中心][engine] 替换自带 Node 驱动失败：{exc}")
        return False


def _set_selected_node(vendor_dir: Any, path: str) -> None:
    key = _selected_node_key(vendor_dir)
    if not key or not path:
        return
    with _NODE_SELECT_LOCK:
        _SELECTED_NODE_PATHS[key] = str(path)
    # 持久化到 node_selected.txt：插件重启后运行时渲染（hub/htmlshot）仍要改用同一个 node；
    # 不覆盖用户手动保存的 node_path.txt
    path_file = _selected_node_file(vendor_dir)
    if not path_file:
        return
    try:
        os.makedirs(os.path.dirname(path_file), exist_ok=True)
        with open(path_file, "w", encoding="utf-8") as handle:
            handle.write(str(path).strip())
    except OSError:
        pass


def _get_selected_node(vendor_dir: Any) -> str:
    key = _selected_node_key(vendor_dir)
    if not key:
        return ""
    with _NODE_SELECT_LOCK:
        return _SELECTED_NODE_PATHS.get(key, "")


def _subprocess_env(
    vendor_dir: str,
    browsers_dir: str,
    log: Callable[[str], None] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    pythonpath = env.get("PYTHONPATH", "")
    parts: list[str] = []
    if vendor_dir:
        parts.append(vendor_dir)
    if pythonpath:
        parts.append(pythonpath)
    if parts:
        env["PYTHONPATH"] = os.pathsep.join(parts)
    if browsers_dir:
        env["PLAYWRIGHT_BROWSERS_PATH"] = browsers_dir
    # 下载临时目录改到插件自己的安装临时目录：/tmp 可能是小容量 tmpfs，
    # 放不下 200MB+ 的浏览器压缩包（表现为下载子进程直接以退出码 1 结束）
    if os.name == "posix" and vendor_dir and not str(env.get("TMPDIR") or "").strip():
        root = os.path.dirname(_norm_root(vendor_dir))
        if root:
            tmp_dir = os.path.join(root, INSTALL_TMP_NAME)
            try:
                os.makedirs(tmp_dir, exist_ok=True)
                env["TMPDIR"] = tmp_dir
            except OSError:
                pass
    selected_node = _get_selected_node(vendor_dir)
    if selected_node:
        env["PLAYWRIGHT_NODEJS_PATH"] = selected_node
    external_host = str(env.get("PLAYWRIGHT_DOWNLOAD_HOST") or "").strip()
    if external_host:
        try:
            _validate_download_url(external_host)
        except Exception:
            # 仅忽略主机不在白名单内（或非 https）的外部值；白名单内的外部值予以尊重
            env.pop("PLAYWRIGHT_DOWNLOAD_HOST", None)
            message = (
                "忽略外部 PLAYWRIGHT_DOWNLOAD_HOST（主机不在白名单内）："
                f"{external_host}"
            )
            logger.warning(f"[推送中心][engine] {message}")
            if log is not None:
                try:
                    log(message)
                except Exception:
                    pass
    return env


def _terminate_process(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _run_streaming(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout: float,
    cancel_event: threading.Event | None,
    on_line: Callable[[str], None] | None = None,
) -> tuple[int, list[str]]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    line_queue: "queue.Queue[str | None]" = queue.Queue()

    def _reader() -> None:
        stream = proc.stdout
        try:
            if stream is not None:
                for line in stream:
                    line_queue.put(line.rstrip("\r\n"))
        except Exception:
            pass
        finally:
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
            line_queue.put(None)

    threading.Thread(target=_reader, daemon=True, name="push-hub-engine-reader").start()
    lines: list[str] = []
    deadline = time.monotonic() + max(1.0, float(timeout))
    try:
        while True:
            _check_cancel(cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                item = line_queue.get(timeout=min(0.2, remaining))
            except queue.Empty:
                continue
            if item is None:
                break
            lines.append(item)
            if len(lines) > _SUB_LINE_CAP:
                lines = lines[-_SUB_LINE_CAP:]
            if on_line is not None:
                try:
                    on_line(item)
                except Exception:
                    pass
        returncode = proc.wait(timeout=5)
    except BaseException:
        _terminate_process(proc)
        raise
    return returncode, lines


# ================= 安装步骤 =================


def _parse_chromium_percent(line: str) -> int | None:
    """从 playwright 输出中解析下载百分比（如 `42% of 145 MiB`）；解析不到返回 None。"""
    match = re.search(r"(\d{1,3})\s*%\s+of\b", str(line or ""))
    if not match:
        return None
    try:
        value = int(match.group(1))
    except ValueError:
        return None
    if value < 0 or value > 100:
        return None
    return value


# Chromium 安装子进程的 DEBUG 命名空间（仅安装 / 下载相关）
CHROMIUM_DEBUG_NAMESPACES = "pw:install*,pw:download*"
# 失败输出摘要：最后 5 行非空行，去重，每行最多 300 字符
FAILURE_SUMMARY_MAX_LINES = 5
FAILURE_SUMMARY_LINE_MAX_CHARS = 300
STAGE_ERROR_MAX_CHARS = 2000


def _chromium_debug_env_value(existing: Any) -> str:
    """在已有 DEBUG 值后追加 Chromium 安装 / 下载调试命名空间。"""
    kept = str(existing or "").strip().rstrip(",")
    if not kept:
        return CHROMIUM_DEBUG_NAMESPACES
    return f"{kept},{CHROMIUM_DEBUG_NAMESPACES}"


KEY_LINES_HINTS = ("http://", "https://", "download", "Download", "code=")


def _key_lines_summary(lines: Any, exclude: set[str] | None = None) -> str:
    """从全部输出中按出现顺序挑出含 URL / download / code= 的关键行（最多 5 行）。"""
    picked: list[str] = []
    seen: set[str] = set()
    for raw in list(lines or []):
        text = str(raw or "").strip()
        if not text:
            continue
        if len(text) > FAILURE_SUMMARY_LINE_MAX_CHARS:
            text = text[:FAILURE_SUMMARY_LINE_MAX_CHARS]
        if text in seen or (exclude is not None and text in exclude):
            continue
        if not any(hint in text for hint in KEY_LINES_HINTS):
            continue
        seen.add(text)
        picked.append(text)
        if len(picked) >= FAILURE_SUMMARY_MAX_LINES:
            break
    return " | ".join(picked)


def _failure_lines_summary(lines: Any) -> str:
    """取输出最后 5 行非空行，再追加最多 5 行关键行（去重、每行截断到 300 字符）。"""
    picked: list[str] = []
    seen: set[str] = set()
    for raw in reversed(list(lines or [])):
        text = str(raw or "").strip()
        if not text:
            continue
        if len(text) > FAILURE_SUMMARY_LINE_MAX_CHARS:
            text = text[:FAILURE_SUMMARY_LINE_MAX_CHARS]
        if text in seen:
            continue
        seen.add(text)
        picked.append(text)
        if len(picked) >= FAILURE_SUMMARY_MAX_LINES:
            break
    picked.reverse()
    key_summary = _key_lines_summary(lines, exclude=seen)
    if key_summary:
        return " | ".join(picked + [key_summary]) if picked else key_summary
    return " | ".join(picked)


_PERMISSION_ERROR_HINTS = (
    "errno 13",
    "permission denied",
    "permissionerror",
    "not executable",
    "winerror 5",
    "access is denied",
    "eacces",
    "拒绝访问",
)


def _is_permission_failure(text: Any) -> bool:
    low = str(text or "").lower()
    return any(hint in low for hint in _PERMISSION_ERROR_HINTS)


def _node_exec_error(node_path: str) -> RuntimeError:
    return RuntimeError(
        f"Playwright 自带的 Node 驱动无法执行（{node_path}）。"
        "已尝试补可执行权限仍失败，多半是数据目录所在挂载带 noexec 或不允许执行；"
        "请把引擎装到可执行的目录（可用环境变量 PUSH_HUB_HTML_VENDOR / "
        "PLAYWRIGHT_BROWSERS_PATH 指定），或检查该挂载的权限参数。"
    )


def _parse_missing_shared_libs(text: Any) -> list[str]:
    """从动态链接器输出解析缺失共享库名（如 libatomic.so.1）。"""
    found: list[str] = []
    for match in _MISSING_SHARED_LIB_RE.finditer(str(text or "")):
        name = match.group(1).strip()
        if name and name not in found:
            found.append(name)
    return found


def _node_missing_libs(node_path: str, output: Any) -> list[str]:
    """综合 node 输出与 ldd 结果，返回缺失的共享库名列表。"""
    missing = _parse_missing_shared_libs(output)
    try:
        ldd_missing = _ldd_missing(node_path)
    except Exception:
        ldd_missing = []
    for lib in ldd_missing or []:
        name = str(lib or "").strip()
        if name and name not in missing:
            missing.append(name)
    return missing


def _node_missing_lib_packages(libs: list[str]) -> list[str]:
    packages: list[str] = []
    for lib in libs:
        pkg = _SHARED_LIB_PACKAGES.get(lib) or lib.split(".so", 1)[0]
        if pkg and pkg not in packages:
            packages.append(pkg)
    return packages


def _missing_libs_suggestion(libs: list[str]) -> str:
    names = [str(lib) for lib in (libs or []) if str(lib)]
    pkg_text = " ".join(_node_missing_lib_packages(names)) or "、".join(names)
    return (
        f"Debian/Ubuntu `apt-get install -y {pkg_text}`；"
        f"Alpine `apk add {pkg_text}`；"
        f"CentOS/Rocky `yum install -y {pkg_text}`"
    )


def _node_missing_lib_error(libs: list[str]) -> RuntimeError:
    names = [str(lib) for lib in (libs or []) if str(lib)]
    lib_text = "、".join(names) or "未知共享库"
    return RuntimeError(
        f"Playwright 自带的 Node 驱动缺少系统库 {lib_text}。"
        f"请在容器 / 宿主机安装对应包：{_missing_libs_suggestion(names)}。"
    )


def _node_output_summary(output: Any) -> str:
    lines = [
        line.strip()
        for line in str(output or "").splitlines()
        if line.strip()
    ]
    if not lines:
        return ""
    return "\n".join(lines[-5:])[:800]


def _probe_external_node(
    path: str, vendor_dir: str
) -> tuple[bool, str, str]:
    """运行 `<path> --version` 验证外部 node；返回 (是否可用, 失败原因, 版本输出)。"""
    target = str(path or "").strip()
    if not target:
        return False, "路径为空", ""
    try:
        result = subprocess.run(
            [target, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NODE_CHECK_TIMEOUT,
            env=_subprocess_env(vendor_dir, ""),
        )
    except subprocess.TimeoutExpired:
        return False, f"自检超时（>{NODE_CHECK_TIMEOUT}s）", ""
    except OSError as exc:
        return False, f"无法执行：{exc}", ""
    output = (result.stdout or "").strip()
    if result.returncode == 0:
        return True, "", output
    summary = _node_output_summary(output)
    return (
        False,
        f"退出码 {result.returncode}：{summary or '无输出'}",
        output,
    )


def _check_playwright_node(
    vendor_dir: str,
    cancel_event: threading.Event | None,
    log: Callable[[str], None],
) -> None:
    """Chromium 安装前确定可用的 node，并写入子进程 PLAYWRIGHT_NODEJS_PATH。

    全程静默：过程不逐条记日志，成功时只记一句中性日志；只有全部候选都不可用时才抛错，
    错误只给结论与简短原因，不暴露内部搜索细节。
    优先级：
      1. 环境变量 PLAYWRIGHT_NODEJS_PATH 已指定且 `--version` 退出码 0；
      2. 用户手动保存的 <data_dir>/node_path.txt（存在 / 可执行 / `--version`）；
      3. 自带 node（vendor/playwright/driver/node，先补可执行位）；
      4. 自动发现系统 node：shutil.which("node") + 固定目录模式搜索候选，逐个用
         `_verify_node_version()` 校验，可用的按版本号降序取最高者（写入 node_selected.txt）。
    不自动安装任何系统包、不删除 vendor/。
    """
    _check_cancel(cancel_event)
    node_path = os.path.join(vendor_dir, "playwright", "driver", "node")
    # 只清内存中的旧选择，保留 node_path.txt 以便优先尝试用户保存的路径
    _clear_selected_node_memory(vendor_dir)
    data_dir = os.path.dirname(_norm_root(vendor_dir))

    # ① 环境变量显式指定的 node
    env_node = str(os.environ.get("PLAYWRIGHT_NODEJS_PATH") or "").strip()
    if env_node:
        ok, reason, output = _probe_external_node(env_node, vendor_dir)
        if ok:
            _set_selected_node(vendor_dir, env_node)
            _replace_bundled_node(vendor_dir, env_node)
            _log_note(log, "Node 驱动自检通过")
            return

    # ② 用户手动保存的 node 路径（<data_dir>/node_path.txt，高级覆盖）
    saved_node = get_saved_node_path(data_dir)
    if (
        saved_node
        and os.path.isfile(saved_node)
        and os.access(saved_node, os.X_OK)
    ):
        ok, _reason, _output = _probe_external_node(saved_node, vendor_dir)
        if ok:
            _set_selected_node(vendor_dir, saved_node)
            _replace_bundled_node(vendor_dir, saved_node)
            _log_note(log, "Node 驱动自检通过")
            return

    # ③ 自带 node（先补可执行位，全程静默）
    bundled_short = "未找到 Playwright 自带 node"
    advice = (
        "请检查系统库或提供可用的 node 后重试"
        "（高级：可用环境变量 PLAYWRIGHT_NODEJS_PATH 指定）。"
    )
    if os.path.isfile(node_path):
        if not os.access(node_path, os.X_OK):
            try:
                os.chmod(node_path, 0o755)
            except Exception:
                pass
        try:
            result = subprocess.run(
                [node_path, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=NODE_CHECK_TIMEOUT,
                env=_subprocess_env(vendor_dir, ""),
            )
        except subprocess.TimeoutExpired:
            bundled_short = (
                f"Playwright 自带 node 自检超时（>{NODE_CHECK_TIMEOUT}s）"
            )
        except OSError as exc:
            if isinstance(exc, PermissionError) or _is_permission_failure(str(exc)):
                bundled_short = "Playwright 自带 node 无法执行（权限不足）"
            else:
                bundled_short = "Playwright 自带 node 启动失败"
        else:
            output = (result.stdout or "").strip()
            if result.returncode == 0:
                _set_selected_node(vendor_dir, node_path)
                _log_note(log, "Node 驱动自检通过")
                return
            if _is_permission_failure(output):
                bundled_short = "Playwright 自带 node 无法执行（权限不足）"
            else:
                missing_libs = _node_missing_libs(node_path, output)
                if missing_libs:
                    bundled_short = (
                        "Playwright 自带 node 缺少系统库 "
                        + "、".join(missing_libs)
                    )
                    advice = str(_node_missing_lib_error(missing_libs))
                else:
                    bundled_short = "Playwright 自带 node 启动失败"

    # ④ 自动发现系统 node（which + 固定目录搜索，仅验证并使用；全程静默）
    discovered_path, _version, _tried = _discover_usable_node()
    if discovered_path:
        _set_selected_node(vendor_dir, discovered_path)
        _replace_bundled_node(vendor_dir, discovered_path)
        _log_note(log, "Node 驱动自检通过")
        return

    raise RuntimeError(
        f"未找到可用的 Node 驱动：{bundled_short}，系统里也没有发现可用的 node。"
        f"{advice}"
    )


def _incomplete_stage_text(phase: str) -> tuple[str, str, str, str]:
    """返回 (stage, 已完成, 未完成, 重试提示)。"""
    if phase == "chromium":
        return (
            "组件已安装，浏览器未完成",
            "Playwright 组件已装好",
            "Chromium 浏览器未完成",
            "重试会复用已下载的 .part / 分段文件，直接再点一次安装即可续传 / 只补浏览器。",
        )
    if phase == "deps":
        return (
            "组件与浏览器已安装，系统依赖未完成",
            "Playwright 组件与 Chromium 浏览器已装好",
            "系统依赖检查未完成",
            "可直接再点一次安装重试。",
        )
    if phase == "verify":
        return (
            "组件与浏览器已安装，验证未完成",
            "Playwright 组件与 Chromium 浏览器已装好",
            "渲染验证未完成",
            "可直接再点一次安装重试。",
        )
    return (
        "组件已安装，后续步骤未完成",
        "Playwright 组件已装好",
        "后续步骤未完成",
        "可直接再点一次安装重试。",
    )


def _install_chromium(
    vendor_dir: str,
    browsers_dir: str,
    cancel_event: threading.Event | None,
    log: Callable[[str], None],
    *,
    mirror: str = "auto",
    root: str = "",
) -> None:
    base_env = _subprocess_env(vendor_dir, browsers_dir, log=log)
    base_env["DEBUG"] = _chromium_debug_env_value(base_env.get("DEBUG"))
    # 记一行下载临时目录与可用空间：浏览器压缩包 200MB+，空间不足时下载子进程会直接退出码 1
    tmp_dir = str(base_env.get("TMPDIR") or "/tmp")
    try:
        free_mb = shutil.disk_usage(tmp_dir).free / (1024 * 1024)
        log(f"下载临时目录：{tmp_dir}（可用 {free_mb:.0f} MB）")
    except OSError:
        log(f"下载临时目录：{tmp_dir}（可用空间读取失败）")
    attempts = _chromium_candidates(mirror)
    cmd = [sys.executable, "-m", "playwright", "install", "chromium"]
    last_error = ""
    for candidate in attempts:
        _check_cancel(cancel_event)
        label = str(candidate.get("label") or candidate.get("key") or "未知源")
        host = str(candidate.get("host") or "")
        env = dict(base_env)
        if host:
            env["PLAYWRIGHT_DOWNLOAD_HOST"] = host
        env["PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT"] = str(
            CHROMIUM_DOWNLOAD_TIMEOUT
        )
        if root:
            _update_status(
                root,
                state="installing",
                stage=f"下载 Chromium 浏览器（{label}）",
                progress=50,
            )
            _update_stage(
                root,
                "browser",
                state="installing",
                progress=5,
                detail=f"下载 Chromium 浏览器（{label}）",
                error="",
            )
        log(f"开始下载 Chromium（{label}：{host or 'cdn.playwright.dev'}）")
        progress_state = {"last": -1}

        def _on_line(
            line: str,
            *,
            _root: str = root,
            _state: dict[str, int] = progress_state,
        ) -> None:
            log(line)
            pct = _parse_chromium_percent(line)
            if pct is None or not _root:
                return
            if pct <= _state.get("last", -1):
                return
            _state["last"] = pct
            # 50 → 75 区间按 Chromium 下载百分比映射
            _update_status(
                _root,
                state="installing",
                progress=50 + int(25 * pct / 100),
            )
            _update_stage(
                _root,
                "browser",
                progress=5 + int(65 * pct / 100),
                detail=f"下载 Chromium 浏览器（{pct}%）",
            )

        try:
            returncode, lines = _run_streaming(
                cmd,
                env=env,
                timeout=CHROMIUM_INSTALL_TIMEOUT,
                cancel_event=cancel_event,
                on_line=_on_line,
            )
        except subprocess.TimeoutExpired:
            pct = progress_state["last"]
            pct_note = f"，已下载约 {pct}%" if pct >= 0 else ""
            last_error = (
                f"Chromium 下载超时（>{CHROMIUM_INSTALL_TIMEOUT}s，"
                f"{label}{pct_note}）"
            )
            log(last_error)
            continue
        if returncode == 0 and find_chromium_executable(browsers_dir):
            if root:
                _update_status(root, state="installing", progress=75)
                _update_stage(
                    root,
                    "browser",
                    progress=70,
                    detail="Chromium 下载完成",
                )
            log(f"Chromium 下载完成（{label}）")
            return
        summary = _failure_lines_summary(lines)
        reason = summary or (
            "未找到 Chromium 可执行文件" if returncode == 0 else "未知错误"
        )
        pct = progress_state["last"]
        pct_note = f"，已下载约 {pct}%" if pct >= 0 else ""
        last_error = (
            f"Chromium 下载失败（{label}，退出码 {returncode}{pct_note}）：{reason}"
        )
        log(last_error)
    raise RuntimeError(last_error or "Chromium 下载失败")


def _install_system_deps(
    vendor_dir: str,
    browsers_dir: str,
    chromium: str,
    cancel_event: threading.Event | None,
    log: Callable[[str], None],
) -> None:
    """检查 Chromium 缺失系统库并给出手动安装建议；不自动执行任何系统包安装。"""
    _check_cancel(cancel_event)
    if not sys.platform.startswith("linux"):
        log("非 Linux 系统，跳过 Chromium 系统依赖检查")
        return
    missing = _ldd_missing(chromium) if chromium else []
    if not missing:
        log("系统依赖完整（ldd 未发现缺失库）")
        return
    message = (
        "检测到 Chromium 缺失系统库："
        + "、".join(missing)
        + "。自动安装系统包已禁用，请手动安装："
        + _missing_libs_suggestion(missing)
        + "，或执行 `python -m playwright install-deps chromium`"
    )
    logger.warning(f"[推送中心][engine] {message}")
    log(message)


def _verify_engine(
    vendor_dir: str,
    browsers_dir: str,
    tmp_dir: str,
    cancel_event: threading.Event | None,
    log: Callable[[str], None],
) -> None:
    if not find_chromium_executable(browsers_dir):
        raise RuntimeError("未找到 Chromium 可执行文件")
    os.makedirs(tmp_dir, exist_ok=True)
    out_path = os.path.join(tmp_dir, "verify.png")
    _remove_file_quietly(out_path)
    env = _subprocess_env(vendor_dir, browsers_dir)
    cmd = [sys.executable, "-c", _VERIFY_SCRIPT, out_path]
    try:
        returncode, lines = _run_streaming(
            cmd,
            env=env,
            timeout=VERIFY_TIMEOUT,
            cancel_event=cancel_event,
            on_line=log,
        )
        text = "\n".join(lines)
        if returncode != 0 or _VERIFY_OK_MARKER not in text:
            tail = next((line for line in reversed(lines) if line.strip()), "")
            suffix = f"：{tail}" if tail else ""
            raise RuntimeError(f"Chromium 启动验证失败（退出码 {returncode}）{suffix}")
        if not (os.path.isfile(out_path) and os.path.getsize(out_path) > 0):
            raise RuntimeError("Chromium 截图验证未生成有效 PNG 文件")
        log("Chromium headless 中文/渐变截图验证通过")
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Chromium 启动验证超时（>{VERIFY_TIMEOUT}s）") from exc
    finally:
        _remove_file_quietly(out_path)


def _run_install(
    root: str,
    mirror: str,
    chromium_mirror: str,
    cancel_event: threading.Event,
    force: bool = False,
) -> None:
    def log(line: str) -> None:
        _add_log(root, line)

    def stage(name: str, progress: int) -> None:
        _update_status(root, state="installing", stage=name, progress=progress)

    phase = "wheels"
    wheels_installed = False
    current_stage = "components"
    try:
        stage("准备目录", 2)
        vendor_dir, browsers_dir = _target_dirs(root)
        tmp_dir = os.path.join(root, INSTALL_TMP_NAME)
        for path in (root, vendor_dir, browsers_dir, tmp_dir):
            os.makedirs(path, exist_ok=True)
        log(f"数据目录：{root}")
        log(f"镜像策略：PyPI={mirror}，Chromium={chromium_mirror}")
        log(
            "安装策略：强制重做全部阶段"
            if force
            else "安装策略：仅补缺失阶段（已就绪的阶段会跳过下载）"
        )
        _check_cancel(cancel_event)

        # ---- 阶段 1：组件（wheel 下载安装 + Playwright Node 驱动自检） ----
        current_stage = "components"
        _update_stage(
            root,
            "components",
            state="installing",
            progress=0,
            detail="准备组件",
            error="",
        )
        components_skipped = False
        if not force and vendor_ready(vendor_dir):
            components_skipped = True
            wheels_installed = True
            phase = "chromium"
            log("组件已就绪，跳过下载")
            _update_stage(
                root,
                "components",
                state="installing",
                progress=70,
                detail="组件已就绪，跳过下载",
                error="",
            )
        else:
            stage("下载并安装 Playwright 组件", 8)
            _install_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log)
            wheels_installed = True
            phase = "chromium"
            log("Playwright 组件已安装到 vendor")
            _update_stage(
                root,
                "components",
                state="installing",
                progress=85,
                detail="Playwright 组件已安装到 vendor",
                error="",
            )
        _check_cancel(cancel_event)

        stage("检查 Playwright Node 驱动", 42)
        _update_stage(
            root,
            "components",
            state="installing",
            progress=90,
            detail="检查 Playwright Node 驱动",
            error="",
        )
        _check_playwright_node(vendor_dir, cancel_event, log)
        _check_cancel(cancel_event)
        _update_stage(
            root,
            "components",
            state="done",
            progress=100,
            detail="组件已就绪，跳过下载" if components_skipped else "已完成",
            error="",
        )

        # ---- 阶段 2：浏览器（Chromium 下载 + 系统依赖检查 + 渲染验证） ----
        current_stage = "browser"
        _update_stage(
            root,
            "browser",
            state="installing",
            progress=0,
            detail="准备浏览器",
            error="",
        )
        browser_skipped = False
        if not force and browsers_ready(browsers_dir):
            browser_skipped = True
            _update_status(
                root,
                state="installing",
                stage="浏览器已就绪",
                progress=75,
            )
            _update_stage(
                root,
                "browser",
                state="installing",
                progress=70,
                detail="浏览器已就绪，跳过下载",
                error="",
            )
            log("浏览器已就绪，跳过下载")
        else:
            stage("下载 Chromium 浏览器", 45)
            _update_status(root, progress=50)
            _install_chromium(
                vendor_dir,
                browsers_dir,
                cancel_event,
                log,
                mirror=chromium_mirror,
                root=root,
            )
            _update_stage(
                root,
                "browser",
                state="installing",
                progress=70,
                detail="Chromium 下载完成",
                error="",
            )
        phase = "deps"
        _update_status(root, progress=75)
        _check_cancel(cancel_event)

        stage("检查系统依赖", 80)
        _update_stage(
            root,
            "browser",
            state="installing",
            progress=80,
            detail="检查系统依赖",
            error="",
        )
        chromium = find_chromium_executable(browsers_dir)
        _install_system_deps(vendor_dir, browsers_dir, chromium, cancel_event, log)
        phase = "verify"
        _update_status(root, progress=88)
        _check_cancel(cancel_event)

        stage("验证渲染引擎", 90)
        _update_stage(
            root,
            "browser",
            state="installing",
            progress=90,
            detail="验证渲染引擎",
            error="",
        )
        _verify_engine(vendor_dir, browsers_dir, tmp_dir, cancel_event, log)
        _check_cancel(cancel_event)

        _update_stage(
            root,
            "browser",
            state="done",
            progress=100,
            detail="浏览器已就绪，跳过下载" if browser_skipped else "已完成",
            error="",
        )
        shutil.rmtree(tmp_dir, ignore_errors=True)
        _add_log(root, "渲染引擎安装并验证成功")
        _update_status(root, state="installed", progress=100, stage="完成", error="")
    except _InstallCancelled:
        _clear_status(root)
        try:
            shutil.rmtree(os.path.join(root, INSTALL_TMP_NAME), ignore_errors=True)
        except Exception:
            pass
        logger.info("[推送中心][engine] 渲染引擎安装已取消")
    except Exception as exc:
        if cancel_event.is_set():
            _clear_status(root)
            logger.info("[推送中心][engine] 渲染引擎安装已取消")
            return
        message = str(exc) or exc.__class__.__name__
        # 只把失败的那个阶段标为 failed，另一个阶段保持原状态（通常为 done）
        _update_stage(
            root,
            current_stage,
            state="failed",
            detail=message[:200],
            error=message[:STAGE_ERROR_MAX_CHARS],
        )
        if wheels_installed:
            stage_text, done, pending, retry_hint = _incomplete_stage_text(phase)
            detail = f"{done}，{pending}：{message}。{retry_hint}"
            _add_log(
                root,
                f"安装未完成（{stage_text}）：{done}，{pending}：{message}",
            )
            _update_status(
                root,
                state="incomplete",
                stage=stage_text,
                error=detail[:500],
            )
            logger.warning(
                f"[推送中心][engine] 渲染引擎安装未完成（{stage_text}）: {message}"
            )
        else:
            _add_log(root, f"安装失败：{message}")
            _update_status(root, state="failed", stage="失败", error=message[:500])
            logger.warning(f"[推送中心][engine] 渲染引擎安装失败: {message}")


# ================= 安装入口 / 取消 =================


def _lifecycle_generation(root: str) -> int:
    with _STATE_LOCK:
        return int(_LIFECYCLE_GEN.get(root, 0))


def _bump_lifecycle_generation(root: str) -> int:
    with _STATE_LOCK:
        generation = int(_LIFECYCLE_GEN.get(root, 0)) + 1
        _LIFECYCLE_GEN[root] = generation
        return generation


def mark_plugin_active(data_dir: Any) -> int:
    """记录插件实例已激活（加载 / 热重载）：使此前启动的卸载清理线程失效。"""
    invalidate_engine_cache()
    root = _norm_root(data_dir)
    if not root:
        return 0
    return _bump_lifecycle_generation(root)


def start_install(
    data_dir: Any,
    mirror: str = "auto",
    chromium_mirror: str = "auto",
    force: bool = False,
) -> bool:
    """启动后台安装线程；同一时刻只允许一个安装，成功启动返回 True。

    force=False 时跳过已就绪的阶段（只补缺失 / 失败的部分）；force=True 全部重做。
    """
    global _ACTIVE_CANCEL
    root = _norm_root(data_dir)
    if not root:
        return False
    if not install_lock.acquire(blocking=False):
        return False
    if _UNINSTALL_LOCK.locked():
        # 卸载清理正在删除引擎文件：拒绝启动，避免边删边写
        install_lock.release()
        return False
    mirror_key = _normalize_mirror_key(mirror, PYPI_MIRROR_KEYS)
    chromium_key = _normalize_mirror_key(chromium_mirror, CHROMIUM_MIRROR_KEYS)
    force_reinstall = bool(force)
    cancel_event = threading.Event()
    _bump_lifecycle_generation(root)
    # 安装开始即失效旧的就绪缓存，避免安装过程中仍命中安装前的探测结果
    invalidate_engine_cache()
    with _STATE_LOCK:
        _ACTIVE_CANCEL = cancel_event
        _STATUS[root] = {
            "state": "installing",
            "progress": 0,
            "stage": "准备中",
            "log": [],
            "error": "",
            "size_mb": 0.0,
            "stages": _blank_stages(),
            "updated_at": time.time(),
        }

    def _worker() -> None:
        global _ACTIVE_CANCEL
        try:
            _run_install(
                root,
                mirror_key,
                chromium_key,
                cancel_event,
                force=force_reinstall,
            )
        except Exception as exc:  # 兜底：_run_install 已处理常规异常
            _add_log(root, f"安装失败：{exc}")
            _update_status(root, state="failed", stage="失败", error=str(exc)[:500])
            logger.warning(f"[推送中心][engine] 渲染引擎安装异常: {exc}")
        finally:
            with _STATE_LOCK:
                if _ACTIVE_CANCEL is cancel_event:
                    _ACTIVE_CANCEL = None
            # 安装结束（成功 / 失败 / 取消）后引擎文件已变化，失效就绪探测缓存
            invalidate_engine_cache()
            try:
                install_lock.release()
            except RuntimeError:
                pass

    try:
        thread = threading.Thread(
            target=_worker, daemon=True, name="push-hub-engine-install"
        )
        thread.start()
    except Exception as exc:
        with _STATE_LOCK:
            _ACTIVE_CANCEL = None
            _STATUS.pop(root, None)
        install_lock.release()
        logger.warning(f"[推送中心][engine] 启动渲染引擎安装线程失败: {exc}")
        return False
    return True


def is_installing() -> bool:
    return install_lock.locked()


def cancel_install(wait_seconds: float = 0.0) -> bool:
    """请求取消当前安装（插件卸载清理前调用）；返回是否确实有安装被请求取消。"""
    with _STATE_LOCK:
        event = _ACTIVE_CANCEL
    if event is None:
        return False
    event.set()
    logger.info("[推送中心][engine] 已请求取消渲染引擎安装")
    if wait_seconds and wait_seconds > 0:
        deadline = time.monotonic() + float(wait_seconds)
        while install_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.05)
    return True


# ================= 卸载清理 =================


def _path_under_root(path: str, root: str) -> bool:
    """判断 path 是否等于 root 或位于 root 之下（按平台规则忽略大小写）。"""
    try:
        target = os.path.normcase(os.path.abspath(path))
        base = os.path.normcase(os.path.abspath(root))
    except Exception:
        return False
    if not base:
        return False
    if target == base:
        return True
    if not base.endswith(os.sep):
        base += os.sep
    return target.startswith(base)


def _not_removed_engine_dirs(root: str) -> list[dict[str, str]]:
    """列出不在插件数据目录内、不会被自动删除的引擎目录（只读报告）。

    规则与 hub.htmlshot.discover_assets 一致：环境变量 PUSH_HUB_HTML_VENDOR /
    PLAYWRIGHT_BROWSERS_PATH 优先，其次从 root 向上最多 4 层查找
    vendor（需含 playwright 包）/ ms-playwright；这里收集所有命中项，仅报告
    root 之外的目录与原因，不执行删除。
    """
    items: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(path: str, reason: str) -> None:
        if not path:
            return
        try:
            abs_path = os.path.abspath(path)
        except Exception:
            return
        if _path_under_root(abs_path, root):
            return
        key = os.path.normcase(abs_path)
        if key in seen:
            return
        seen.add(key)
        items.append({"path": abs_path, "reason": reason})

    vendor_env = _clean(os.environ.get("PUSH_HUB_HTML_VENDOR"))
    if vendor_env and htmlshot._has_playwright_package(vendor_env):
        _add(
            vendor_env,
            "由环境变量 PUSH_HUB_HTML_VENDOR 指定，不在插件数据目录内，未自动删除",
        )
    browsers_env = _clean(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"))
    if browsers_env and os.path.isdir(browsers_env):
        _add(
            browsers_env,
            "由环境变量 PLAYWRIGHT_BROWSERS_PATH 指定，不在插件数据目录内，未自动删除",
        )
    current = os.path.abspath(root)
    for _ in range(htmlshot._SEARCH_UP_LEVELS + 1):
        vendor_candidate = os.path.join(current, "vendor")
        if htmlshot._has_playwright_package(vendor_candidate):
            _add(
                vendor_candidate,
                "插件数据目录向上查找发现的引擎目录，不在插件数据目录内，未自动删除",
            )
        browsers_candidate = os.path.join(current, "ms-playwright")
        if os.path.isdir(browsers_candidate):
            _add(
                browsers_candidate,
                "插件数据目录向上查找发现的引擎目录，不在插件数据目录内，未自动删除",
            )
        parent = os.path.dirname(current)
        if not parent or parent == current:
            break
        current = parent
    return items


def _root_uninstall_residue_files(root: str) -> list[str]:
    """<root> 下遗留的下载分段 / 临时 / node 备份文件（只返回普通文件）。"""
    patterns = ("*.part", "*.part[0-9]*", f"*{NODE_BACKUP_SUFFIX}")
    found: list[str] = []
    escaped_root = glob.escape(root)
    for pattern in patterns:
        for path in sorted(glob.glob(os.path.join(escaped_root, pattern))):
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            if path not in found:
                found.append(path)
    return found


def _playwright_temp_residue_paths() -> list[str]:
    """系统临时目录中 playwright 下载残留（仅 playwright-download- 前缀）。"""
    try:
        temp_root = tempfile.gettempdir()
    except Exception:
        return []
    if not temp_root:
        return []
    try:
        return sorted(
            glob.glob(
                os.path.join(glob.escape(temp_root), "playwright-download-*")
            )
        )
    except Exception:
        return []


def _uninstall_engine_files_locked(root: str) -> dict:
    """在持有 _UNINSTALL_LOCK 的前提下删除引擎文件（root 已归一化）。"""
    result: dict[str, Any] = {
        "ok": False,
        "removed": [],
        "errors": [],
        "freed_mb": 0.0,
        "kept": [],
        "not_removed": [],
    }
    if install_lock.locked():
        # 安装进行中：不删除正在写入的引擎目录
        result["errors"].append("正在安装中，无法删除")
        return result
    not_removed = _not_removed_engine_dirs(root)
    targets = [
        os.path.join(root, "vendor"),
        os.path.join(root, "ms-playwright"),
        os.path.join(root, INSTALL_TMP_NAME),
        os.path.join(root, NODE_SELECTED_FILE_NAME),
    ]
    for path in _root_uninstall_residue_files(root):
        if path not in targets:
            targets.append(path)
    for path in _playwright_temp_residue_paths():
        if path not in targets:
            targets.append(path)
    freed = 0
    for path in targets:
        if not os.path.lexists(path):
            continue
        freed += _path_size_bytes(path)
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            result["removed"].append(path)
        except Exception as exc:
            result["errors"].append(f"{path}: {exc}")
            logger.warning(f"[推送中心][engine] 删除 {path} 失败: {exc}")
    node_path_file = os.path.join(root, NODE_PATH_FILE_NAME)
    if os.path.lexists(node_path_file):
        result["kept"].append(
            {
                "path": node_path_file,
                "reason": "用户手动指定的 Node 路径设置，不是下载产物，已保留",
            }
        )
    result["not_removed"] = not_removed
    result["freed_mb"] = round(freed / (1024 * 1024), 1)
    result["ok"] = not result["errors"]
    with _STATE_LOCK:
        _STATUS.pop(root, None)
    _clear_selected_node_memory(os.path.join(root, "vendor"))
    with _NODE_SELECT_LOCK:
        for key in list(_SELECTED_NODE_PATHS):
            if _path_under_root(key, root):
                _SELECTED_NODE_PATHS.pop(key, None)
    if result["removed"]:
        invalidate_engine_cache()
        logger.info(
            f"[推送中心][engine] 已删除渲染引擎文件: {', '.join(result['removed'])}"
        )
    return result


def uninstall_engine_files(data_dir: Any) -> dict:
    """删除已下载的引擎文件（vendor / ms-playwright / 安装临时目录 / 残留），不动业务数据。"""
    root = _norm_root(data_dir)
    if not root or root == os.path.abspath(os.sep):
        return {
            "ok": False,
            "removed": [],
            "errors": ["无效的数据目录"],
            "freed_mb": 0.0,
            "kept": [],
            "not_removed": [],
        }
    with _UNINSTALL_LOCK:
        return _uninstall_engine_files_locked(root)


def cleanup_if_plugin_uninstalled(
    plugin_dir: Any,
    data_dir: Any,
    wait_seconds: float = 8.0,
    poll_interval: float = 0.5,
    install_wait_seconds: float = 40.0,
) -> dict:
    """守护线程逻辑：等待插件目录消失后删除引擎文件；目录仍在（热重载/停用）则跳过。

    竞态防护：
      - 取消安装后等待安装线程收尾（覆盖一次 socket 读 ≤30 秒与解压），仍未结束则放弃清理；
      - 删除前在 _UNINSTALL_LOCK 内二次确认插件目录仍不存在、无安装在进行、生命周期代次未变化
        （重装 / 新插件实例激活 / 新安装启动都会推进代次，使旧清理失效）。
    """
    target = _clean(plugin_dir)
    if not target:
        return {"ok": True, "skipped": True, "reason": "无效的插件目录"}
    try:
        wait = max(0.0, float(wait_seconds))
    except (TypeError, ValueError):
        wait = 8.0
    try:
        interval = max(0.05, float(poll_interval))
    except (TypeError, ValueError):
        interval = 0.5
    try:
        install_wait = max(0.0, float(install_wait_seconds))
    except (TypeError, ValueError):
        install_wait = 40.0
    root = _norm_root(data_dir)
    generation = _lifecycle_generation(root)
    deadline = time.monotonic() + wait
    while os.path.isdir(target) and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        time.sleep(min(interval, max(0.01, remaining)))
    if os.path.isdir(target):
        logger.debug("[推送中心][engine] 插件目录仍存在，跳过卸载清理（热重载/停用）")
        return {"ok": True, "skipped": True, "reason": "plugin_dir_exists"}

    # 插件目录已消失（AstrBot 卸载）：先取消安装线程，等待其退出后再删除
    cancel_install()
    lock_deadline = time.monotonic() + install_wait
    while install_lock.locked() and time.monotonic() < lock_deadline:
        time.sleep(0.05)
    if install_lock.locked():
        logger.warning(
            "[推送中心][engine] 安装线程仍未结束，跳过卸载清理以避免误删正在写入的引擎文件"
        )
        return {"ok": False, "skipped": True, "reason": "install_active"}

    if not root or root == os.path.abspath(os.sep):
        return uninstall_engine_files(data_dir)
    with _UNINSTALL_LOCK:
        if os.path.isdir(target):
            logger.debug("[推送中心][engine] 清理前插件目录重新出现，跳过卸载清理")
            return {"ok": True, "skipped": True, "reason": "plugin_dir_exists"}
        if install_lock.locked():
            return {"ok": False, "skipped": True, "reason": "install_active"}
        if _lifecycle_generation(root) != generation:
            logger.info("[推送中心][engine] 清理前检测到重装 / 新实例激活，跳过卸载清理")
            return {"ok": True, "skipped": True, "reason": "plugin_reactivated"}
        result = _uninstall_engine_files_locked(root)
    logger.info(
        "[推送中心][engine] 检测到插件目录已移除，卸载清理渲染引擎文件："
        f"removed={result.get('removed')} errors={result.get('errors')}"
    )
    return result


def spawn_uninstall_cleanup(
    plugin_dir: Any,
    data_dir: Any,
    wait_seconds: float = 8.0,
    poll_interval: float = 0.5,
) -> threading.Thread:
    """启动短时守护线程执行卸载清理判断（不阻塞 AstrBot 卸载 / 重启流程）。"""

    def _target() -> None:
        try:
            cleanup_if_plugin_uninstalled(
                plugin_dir,
                data_dir,
                wait_seconds=wait_seconds,
                poll_interval=poll_interval,
            )
        except Exception as exc:
            logger.warning(f"[推送中心][engine] 卸载清理渲染引擎文件异常: {exc}")

    thread = threading.Thread(
        target=_target, daemon=True, name="push-hub-engine-uninstall-cleanup"
    )
    thread.start()
    return thread
