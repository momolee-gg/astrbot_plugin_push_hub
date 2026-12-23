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
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Callable

from astrbot.api import logger

from . import htmlshot

# 安装镜像（simple index）；auto / aliyun 失败时回退官方源
ALIYUN_INDEX = "https://mirrors.aliyun.com/pypi/simple/"
OFFICIAL_INDEX = "https://pypi.org/simple/"
CHROMIUM_MIRROR_HOST = "https://cdn.npmmirror.com/binaries/playwright"

# 下载主机白名单：仅允许当前安装流程实际使用的官方源 / 镜像域
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "mirrors.aliyun.com",
        "pypi.org",
        "files.pythonhosted.org",
        "cdn.npmmirror.com",
    }
)

# 安装临时目录（位于 data_dir 下，卸载时一并清理）
INSTALL_TMP_NAME = ".engine_install_tmp"

INDEX_TIMEOUT = 20
WHEEL_TIMEOUT = 180
CHROMIUM_INSTALL_TIMEOUT = 1200
DEPS_INSTALL_TIMEOUT = 420
VERIFY_TIMEOUT = 90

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


# ================= 状态查询 =================


def _blank_status() -> dict[str, Any]:
    return {
        "state": "installing",
        "progress": 0,
        "stage": "",
        "log": [],
        "error": "",
        "size_mb": 0.0,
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
        }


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
            "vendor_dir": target_vendor,
            "browsers_dir": target_browsers,
            "chromium": "",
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
    installed = bool(
        vendor_ok and browser_ok and not libs_missing and failed_snapshot is None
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
        error = ""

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
        "vendor_dir": actual_vendor,
        "browsers_dir": actual_browsers,
        "chromium": chromium,
    }


# ================= 安装状态维护 =================


def _update_status(root: str, **fields: Any) -> None:
    with _STATE_LOCK:
        snap = _STATUS.setdefault(root, _blank_status())
        for key, value in fields.items():
            snap[key] = value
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


def _index_candidates(mirror: str) -> list[tuple[str, str]]:
    key = str(mirror or "auto").strip().lower()
    if key == "official":
        return [("official", OFFICIAL_INDEX)]
    return [("aliyun", ALIYUN_INDEX), ("official", OFFICIAL_INDEX)]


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


def _open_download(url: str, timeout: float):
    """校验 URL 后打开下载连接；每次重定向都会经处理器重新校验。"""
    checked = _validate_download_url(url)
    opener = urllib.request.build_opener(_ValidatedRedirectHandler())
    req = urllib.request.Request(checked, headers={"User-Agent": _USER_AGENT})
    return opener.open(req, timeout=timeout)


def _fetch_text(url: str, timeout: float) -> str:
    with _open_download(url, timeout) as resp:
        data = resp.read(_INDEX_MAX_BYTES + 1)
    if len(data) > _INDEX_MAX_BYTES:
        raise RuntimeError("索引响应过大")
    return data.decode("utf-8", errors="ignore")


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


def _download_file(
    url: str,
    dest: str,
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
    sha256: str = "",
) -> None:
    checked_url = _validate_download_url(url)
    expected = str(sha256 or "").strip().lower()
    if expected and not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError("索引提供的 sha256 摘要格式非法")
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = dest + ".part"
    deadline = time.monotonic() + max(1.0, float(timeout))
    size = 0
    digest = hashlib.sha256()
    try:
        with _open_download(checked_url, timeout=min(30, max(5, int(timeout)))) as resp:
            headers = getattr(resp, "headers", None)
            raw_length = headers.get("Content-Length") if headers is not None else None
            total = int(raw_length) if raw_length and str(raw_length).isdigit() else 0
            if total and total > _MAX_WHEEL_BYTES:
                raise RuntimeError("wheel 文件过大")
            with open(tmp, "wb") as handle:
                while True:
                    _check_cancel(cancel_event)
                    if time.monotonic() > deadline:
                        raise RuntimeError(f"下载超时（>{int(timeout)}s）")
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                    if size > _MAX_WHEEL_BYTES:
                        raise RuntimeError("wheel 文件过大")
        if size < 1024:
            raise RuntimeError("下载内容过小，可能不是有效的 wheel 文件")
        if expected and digest.hexdigest() != expected:
            _remove_file_quietly(tmp)
            _remove_file_quietly(dest)
            raise RuntimeError("wheel sha256 校验失败")
        if not zipfile.is_zipfile(tmp):
            raise RuntimeError("下载内容不是有效的 wheel（zip）文件")
        os.replace(tmp, dest)
    except BaseException:
        _remove_file_quietly(tmp)
        raise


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
                archive.extract(info, extract_root)
        for entry in sorted(os.listdir(extract_root)):
            _check_cancel(cancel_event)
            src = os.path.join(extract_root, entry)
            dst = os.path.join(vendor_dir, entry)
            if os.path.isdir(dst) and not os.path.islink(dst):
                shutil.rmtree(dst)
            elif os.path.lexists(dst):
                os.remove(dst)
            shutil.move(src, dst)
    finally:
        shutil.rmtree(extract_root, ignore_errors=True)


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
    total = max(1, len(packages))
    for idx, pkg in enumerate(packages):
        _check_cancel(cancel_event)
        base_progress = 10 + int(30 * idx / total)
        _update_status(
            root,
            state="installing",
            stage=f"下载并安装 Playwright 组件（{pkg}）",
            progress=base_progress + 2,
        )
        ok = False
        errors: list[str] = []
        for label, base_url in indexes:
            _check_cancel(cancel_event)
            try:
                filename, url, sha256 = _resolve_wheel(base_url, pkg)
                log(f"[{label}] 找到 {filename}，开始下载…")
                dest = os.path.join(tmp_dir, filename)
                _download_file(
                    url,
                    dest,
                    timeout=WHEEL_TIMEOUT,
                    cancel_event=cancel_event,
                    sha256=sha256,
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
                message = f"[{label}] 安装 {pkg} 失败: {exc}"
                log(message)
                errors.append(message)
        if not ok:
            detail = errors[-1] if errors else "未知错误"
            raise RuntimeError(f"无法安装 {pkg} 组件：{detail}")
        _update_status(
            root,
            stage=f"已安装 {pkg}",
            progress=min(42, 10 + int(32 * (idx + 1) / total)),
        )


# ================= 子进程执行（流式输出） =================


def _subprocess_env(vendor_dir: str, browsers_dir: str) -> dict[str, str]:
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
    env.pop("PLAYWRIGHT_DOWNLOAD_HOST", None)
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


def _install_chromium(
    vendor_dir: str,
    browsers_dir: str,
    cancel_event: threading.Event | None,
    log: Callable[[str], None],
) -> None:
    base_env = _subprocess_env(vendor_dir, browsers_dir)
    attempts = (
        ("阿里云镜像", CHROMIUM_MIRROR_HOST),
        ("官方默认源", ""),
    )
    cmd = [sys.executable, "-m", "playwright", "install", "chromium"]
    last_error = ""
    for label, host in attempts:
        _check_cancel(cancel_event)
        env = dict(base_env)
        if host:
            env["PLAYWRIGHT_DOWNLOAD_HOST"] = host
        log(f"开始下载 Chromium（{label}：{host or 'cdn.playwright.dev'}）")
        try:
            returncode, lines = _run_streaming(
                cmd,
                env=env,
                timeout=CHROMIUM_INSTALL_TIMEOUT,
                cancel_event=cancel_event,
                on_line=log,
            )
        except subprocess.TimeoutExpired:
            last_error = f"Chromium 下载超时（>{CHROMIUM_INSTALL_TIMEOUT}s，{label}）"
            log(last_error)
            continue
        if returncode == 0 and find_chromium_executable(browsers_dir):
            log(f"Chromium 下载完成（{label}）")
            return
        tail = next((line for line in reversed(lines) if line.strip()), "")
        reason = tail or ("未找到 Chromium 可执行文件" if returncode == 0 else "未知错误")
        last_error = f"Chromium 下载失败（{label}，退出码 {returncode}）：{reason}"
        log(last_error)
    raise RuntimeError(last_error or "Chromium 下载失败")


def _install_system_deps(
    vendor_dir: str,
    browsers_dir: str,
    chromium: str,
    cancel_event: threading.Event | None,
    log: Callable[[str], None],
) -> None:
    if not sys.platform.startswith("linux"):
        log("非 Linux 系统，跳过 Chromium 系统依赖检查")
        return
    if shutil.which("apt-get") is None:
        log(
            "未检测到 apt-get，跳过系统依赖安装（如 Chromium 无法启动请手动安装 libnss3、libnspr4 等系统库）"
        )
        return
    missing = _ldd_missing(chromium) if chromium else []
    if not missing:
        log("系统依赖完整（ldd 未发现缺失库）")
        return
    log("检测到缺失系统库：" + "、".join(missing) + "，尝试安装 Chromium 系统依赖…")
    env = _subprocess_env(vendor_dir, browsers_dir)
    cmd = [sys.executable, "-m", "playwright", "install-deps", "chromium"]
    try:
        returncode, lines = _run_streaming(
            cmd,
            env=env,
            timeout=DEPS_INSTALL_TIMEOUT,
            cancel_event=cancel_event,
            on_line=log,
        )
    except subprocess.TimeoutExpired:
        logger.warning("[推送中心][engine] 安装 Chromium 系统依赖超时，继续后续步骤")
        log(
            "系统依赖安装超时（继续后续验证；如失败请手动执行 playwright install-deps chromium）"
        )
        invalidate_engine_cache()
        return
    invalidate_engine_cache()
    if returncode != 0:
        tail = next((line for line in reversed(lines) if line.strip()), "")
        logger.warning(
            f"[推送中心][engine] 安装 Chromium 系统依赖失败（退出码 {returncode}），继续后续步骤: {tail}"
        )
        log(f"系统依赖安装失败（退出码 {returncode}），继续验证；如失败请手动安装系统库")
        return
    log("系统依赖安装完成")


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


def _run_install(root: str, mirror: str, cancel_event: threading.Event) -> None:
    def log(line: str) -> None:
        _add_log(root, line)

    def stage(name: str, progress: int) -> None:
        _update_status(root, state="installing", stage=name, progress=progress)

    try:
        stage("准备目录", 2)
        vendor_dir, browsers_dir = _target_dirs(root)
        tmp_dir = os.path.join(root, INSTALL_TMP_NAME)
        for path in (root, vendor_dir, browsers_dir, tmp_dir):
            os.makedirs(path, exist_ok=True)
        log(f"数据目录：{root}")
        log(f"镜像策略：{mirror}")
        _check_cancel(cancel_event)

        stage("下载并安装 Playwright 组件", 8)
        _install_wheels(root, vendor_dir, tmp_dir, mirror, cancel_event, log)
        _check_cancel(cancel_event)

        stage("下载 Chromium 浏览器", 45)
        _update_status(root, progress=50)
        _install_chromium(vendor_dir, browsers_dir, cancel_event, log)
        _update_status(root, progress=75)
        _check_cancel(cancel_event)

        stage("检查系统依赖", 80)
        chromium = find_chromium_executable(browsers_dir)
        _install_system_deps(vendor_dir, browsers_dir, chromium, cancel_event, log)
        _update_status(root, progress=88)
        _check_cancel(cancel_event)

        stage("验证渲染引擎", 90)
        _verify_engine(vendor_dir, browsers_dir, tmp_dir, cancel_event, log)
        _check_cancel(cancel_event)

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


def start_install(data_dir: Any, mirror: str = "auto") -> bool:
    """启动后台安装线程；同一时刻只允许一个安装，成功启动返回 True。"""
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
    mirror_key = str(mirror or "auto").strip().lower()
    if mirror_key not in ("auto", "aliyun", "official"):
        mirror_key = "auto"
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
            "updated_at": time.time(),
        }

    def _worker() -> None:
        global _ACTIVE_CANCEL
        try:
            _run_install(root, mirror_key, cancel_event)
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


def _uninstall_engine_files_locked(root: str) -> dict:
    """在持有 _UNINSTALL_LOCK 的前提下删除引擎文件（root 已归一化）。"""
    result: dict[str, Any] = {"ok": False, "removed": [], "errors": [], "freed_mb": 0.0}
    if install_lock.locked():
        # 安装进行中：不删除正在写入的引擎目录
        result["errors"].append("正在安装中，无法删除")
        return result
    targets = [
        os.path.join(root, "vendor"),
        os.path.join(root, "ms-playwright"),
        os.path.join(root, INSTALL_TMP_NAME),
    ]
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
    result["freed_mb"] = round(freed / (1024 * 1024), 1)
    result["ok"] = not result["errors"]
    with _STATE_LOCK:
        _STATUS.pop(root, None)
    if result["removed"]:
        invalidate_engine_cache()
        logger.info(
            f"[推送中心][engine] 已删除渲染引擎文件: {', '.join(result['removed'])}"
        )
    return result


def uninstall_engine_files(data_dir: Any) -> dict:
    """删除已下载的引擎文件（vendor / ms-playwright / 安装临时目录），不动业务数据。"""
    root = _norm_root(data_dir)
    if not root or root == os.path.abspath(os.sep):
        return {
            "ok": False,
            "removed": [],
            "errors": ["无效的数据目录"],
            "freed_mb": 0.0,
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
