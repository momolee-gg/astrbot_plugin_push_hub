"""通用 HTML → PNG 确定性截图（Playwright + Chromium headless）。

- 与业务无关：只负责把完整 HTML 渲染为指定尺寸 PNG；
- 自动从 data_dir 向上查找插件目录内的 vendor/playwright 与 ms-playwright，
  也支持环境变量 PUSH_HUB_HTML_VENDOR / PLAYWRIGHT_BROWSERS_PATH 覆盖；
- 常驻浏览器按事件循环复用（带空闲超时自动回收），避免每次渲染都冷启动 Chromium；
- 缺包 / 缺浏览器 / 启动或渲染失败 / 超时只记 warning 并返回 False，不抛出。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
import threading
import weakref
from typing import Any

from astrbot.api import logger

# 按事件循环隔离的渲染信号量：同时只允许启动一个 Chromium 实例，避免并发渲染互相拖垮内存/CPU。
# 不能做成模块级 asyncio.Semaphore：它首次等待时会绑定当前 loop，跨 loop（重载/多次测试）会报错。
_SCREENSHOT_SEMAPHORES: "weakref.WeakKeyDictionary[Any, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
DEFAULT_TIMEOUT = 45.0

# 常驻浏览器空闲回收超时（秒）：最后一张海报渲染完成后超过该时长没有新渲染请求即关闭浏览器
# 并停止 Playwright 驱动，释放约 100–300MB 内存。取值 60s 的考虑：定时推送/连发多张海报
# 的场景集中在数秒内完成，60s 足以覆盖同一批渲染复用；同时内存不会长时间常驻。
BROWSER_IDLE_TIMEOUT = 60.0

# 同一事件循环上连续渲染失败达到该次数后，关闭浏览器并在下一次渲染重新启动
MAX_CONSECUTIVE_FAILURES = 2

# 引擎就绪探测缓存上限（按解析路径 + mtime 键，通常只有 1–2 条）
_ENGINE_READY_CACHE_MAX = 64

# 从 data_dir 起向上最多查找的层数（含 data_dir 本身，共 _SEARCH_UP_LEVELS + 1 个候选）
_SEARCH_UP_LEVELS = 4

_LAUNCH_ARGS: tuple[str, ...] = (
    # 容器/root 环境下 Chromium 必须关闭沙箱才能启动；渲染内容仅来自本插件生成的 HTML
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--hide-scrollbars",
    "--font-render-hinting=none",
)

# node 路径文件：安装器自动选中的 node_selected.txt 优先，其次兼容旧版用户手动保存的
# node_path.txt（都在 data_dir / vendor 同级目录下）
_NODE_SELECTED_FILE_NAME = "node_selected.txt"
_NODE_SAVED_FILE_NAME = "node_path.txt"

# 引擎就绪探测结果缓存：键包含解析到的路径与相关文件/目录 mtime，
# 引擎文件变化（安装 / 卸载）后键自然变化；另外提供显式 invalidate_engine_cache()。
_ENGINE_READY_LOCK = threading.Lock()
_ENGINE_READY_CACHE: dict[tuple[Any, ...], bool] = {}


class _BrowserSession:
    """单个事件循环上的常驻 Playwright / Chromium 会话（不持有 loop 强引用）。"""

    __slots__ = ("browser", "playwright", "watchdog", "last_used", "failures", "assets_key")

    def __init__(self) -> None:
        self.browser: Any = None
        self.playwright: Any = None
        self.watchdog: Any = None
        self.last_used: float = 0.0
        self.failures: int = 0
        self.assets_key: tuple[str, str] | None = None


# 与 _SCREENSHOT_SEMAPHORES 同一套 per-loop 语义：每个事件循环一个常驻浏览器会话。
_BROWSER_SESSIONS: "weakref.WeakKeyDictionary[Any, _BrowserSession]" = (
    weakref.WeakKeyDictionary()
)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _screenshot_semaphore() -> asyncio.Semaphore:
    """返回当前事件循环对应的渲染信号量（没有则创建）。"""
    loop = asyncio.get_running_loop()
    semaphore = _SCREENSHOT_SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(1)
        _SCREENSHOT_SEMAPHORES[loop] = semaphore
    return semaphore


def _browser_session() -> _BrowserSession:
    """返回当前事件循环对应的浏览器会话（没有则创建）。"""
    loop = asyncio.get_running_loop()
    session = _BROWSER_SESSIONS.get(loop)
    if session is None:
        session = _BrowserSession()
        _BROWSER_SESSIONS[loop] = session
    return session


def _has_playwright_package(vendor_dir: str) -> bool:
    if not vendor_dir:
        return False
    return os.path.isdir(os.path.join(vendor_dir, "playwright"))


def discover_assets(data_dir: Any) -> tuple[str, str]:
    """返回 (vendor_dir, browsers_dir)；找不到的项为空字符串。

    - vendor_dir：包含 playwright/ 包的目录（加入 sys.path 供导入）；
    - browsers_dir：Chromium 浏览器目录（设置 PLAYWRIGHT_BROWSERS_PATH）。
    环境变量 PUSH_HUB_HTML_VENDOR / PLAYWRIGHT_BROWSERS_PATH 优先。
    """
    vendor_env = _clean(os.environ.get("PUSH_HUB_HTML_VENDOR"))
    browsers_env = _clean(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"))
    vendor_dir = vendor_env if _has_playwright_package(vendor_env) else ""
    browsers_dir = browsers_env if browsers_env and os.path.isdir(browsers_env) else ""

    start = _clean(data_dir)
    if start and (not vendor_dir or not browsers_dir):
        current = os.path.abspath(start)
        for _ in range(_SEARCH_UP_LEVELS + 1):
            if not vendor_dir:
                candidate = os.path.join(current, "vendor")
                if _has_playwright_package(candidate):
                    vendor_dir = candidate
            if not browsers_dir:
                candidate = os.path.join(current, "ms-playwright")
                if os.path.isdir(candidate):
                    browsers_dir = candidate
            if vendor_dir and browsers_dir:
                break
            parent = os.path.dirname(current)
            if not parent or parent == current:
                break
            current = parent
    return vendor_dir, browsers_dir


def _remove_quietly(path: str) -> None:
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass


# ================= 引擎就绪探测缓存 =================


def _path_sig(path: str) -> tuple[str, int]:
    try:
        return (path, int(os.stat(path).st_mtime_ns))
    except OSError:
        return (path, 0)


def _engine_ready_key(vendor_dir: str, browsers_dir: str) -> tuple[Any, ...]:
    """缓存键：解析到的路径 + 相关文件/目录的 mtime。"""
    return (
        vendor_dir,
        browsers_dir,
        _path_sig(vendor_dir),
        _path_sig(browsers_dir),
        _path_sig(os.path.join(vendor_dir, "playwright")),
        _path_sig(os.path.join(vendor_dir, "playwright", "__init__.py")),
        _path_sig(os.path.join(vendor_dir, "playwright", "async_api")),
    )


def invalidate_engine_cache() -> None:
    """清空引擎就绪探测缓存（引擎安装 / 卸载 / 插件实例激活后调用）。"""
    with _ENGINE_READY_LOCK:
        _ENGINE_READY_CACHE.clear()


# ================= 常驻浏览器生命周期 =================


def _browser_alive(browser: Any) -> bool:
    if browser is None:
        return False
    checker = getattr(browser, "is_connected", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            return False
    return True


async def _close_browser_locked(session: _BrowserSession) -> None:
    """关闭会话的浏览器与 Playwright 驱动（调用方需持有该循环的渲染信号量）。

    先同步清空引用，保证并发/重入调用只有一个路径真正执行关闭。
    """
    browser = session.browser
    playwright = session.playwright
    session.browser = None
    session.playwright = None
    session.assets_key = None
    if browser is not None:
        close = getattr(browser, "close", None)
        if callable(close):
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except BaseException:
                pass
    if playwright is not None:
        stop = getattr(playwright, "stop", None)
        if callable(stop):
            try:
                result = stop()
                if inspect.isawaitable(result):
                    await result
            except BaseException:
                pass


async def _recycle_session_quietly(session: _BrowserSession) -> None:
    """丢弃当前浏览器（失败 / 取消后保证不留在坏状态），下次渲染重新启动。"""
    try:
        await _close_browser_locked(session)
    except BaseException:
        pass
    session.failures = 0


async def _idle_watchdog(session: _BrowserSession) -> None:
    """空闲回收任务：超过 BROWSER_IDLE_TIMEOUT 没有渲染则关闭浏览器与驱动。"""
    try:
        while True:
            loop = asyncio.get_running_loop()
            idle_timeout = float(BROWSER_IDLE_TIMEOUT)
            delay = session.last_used + idle_timeout - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            if session.browser is None and session.playwright is None:
                return
            async with _screenshot_semaphore():
                now = asyncio.get_running_loop().time()
                if now - session.last_used < float(BROWSER_IDLE_TIMEOUT):
                    continue
                await _close_browser_locked(session)
                session.failures = 0
                return
    except asyncio.CancelledError:
        # 事件循环关闭 / 显式取消：确保回收浏览器与驱动，避免留下僵尸 Chromium 进程
        if session.browser is not None or session.playwright is not None:
            try:
                await _close_browser_locked(session)
            except BaseException:
                pass
        raise


def _ensure_watchdog(session: _BrowserSession) -> None:
    loop = asyncio.get_running_loop()
    task = session.watchdog
    if task is None or task.done():
        session.watchdog = loop.create_task(_idle_watchdog(session))


async def _ensure_browser(
    session: _BrowserSession,
    assets_key: tuple[str, str],
    async_playwright: Any,
) -> Any:
    """返回可用的常驻 Chromium；不存在 / 已断开 / 引擎路径变化时启动新的。"""
    browser = session.browser
    if browser is not None:
        if session.assets_key == assets_key and _browser_alive(browser):
            return browser
        await _close_browser_locked(session)
    if session.playwright is None:
        session.playwright = await async_playwright().start()
    try:
        browser = await session.playwright.chromium.launch(
            headless=True,
            args=list(_LAUNCH_ARGS),
        )
    except BaseException:
        await _recycle_session_quietly(session)
        raise
    session.browser = browser
    session.assets_key = assets_key
    session.failures = 0
    return browser


async def _render_page(
    browser: Any,
    html: str,
    tmp_path: str,
    *,
    width: int,
    height: int,
    scale: int,
    full_page: bool = False,
) -> None:
    page = await browser.new_page(
        viewport={"width": int(width), "height": int(height)},
        device_scale_factor=int(scale),
    )
    try:
        await page.set_content(html, wait_until="load")
        try:
            await page.evaluate(
                "() => (document.fonts && document.fonts.ready)"
                " ? document.fonts.ready.then(() => true) : true"
            )
        except Exception:
            pass
        await page.screenshot(path=tmp_path, type="png", full_page=bool(full_page))
    finally:
        close = getattr(page, "close", None)
        if callable(close):
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except BaseException:
                pass


async def close_all_browsers() -> int:
    """关闭当前进程内所有事件循环上的常驻 Chromium 与 Playwright 驱动。

    供插件卸载 / 热重载时显式调用（幂等）；返回已回收的会话数量。
    对已关闭循环上的残留会话只能丢弃引用（尽力而为），因此正常路径应在循环仍运行时调用。
    """
    current = asyncio.get_running_loop()
    closed = 0
    for loop, session in list(_BROWSER_SESSIONS.items()):
        _BROWSER_SESSIONS.pop(loop, None)
        if loop is current:
            await _close_session_now(session)
            closed += 1
            continue
        try:
            if loop.is_closed():
                _drop_closed_loop_session(session)
                continue
            if loop.is_running():
                future = asyncio.run_coroutine_threadsafe(_close_session_now(session), loop)
                future.result(timeout=5.0)
                closed += 1
            else:
                _drop_closed_loop_session(session)
        except Exception as exc:
            logger.debug(f"[推送中心][htmlshot] 关闭其他循环上的浏览器失败: {exc}")
    return closed


def _drop_closed_loop_session(session: _BrowserSession) -> None:
    watchdog = session.watchdog
    session.watchdog = None
    if watchdog is not None and not watchdog.done():
        watchdog.cancel()
    session.browser = None
    session.playwright = None
    session.assets_key = None
    session.failures = 0


async def _close_session_now(session: _BrowserSession) -> None:
    watchdog = session.watchdog
    session.watchdog = None
    if watchdog is not None and not watchdog.done():
        watchdog.cancel()
    async with _screenshot_semaphore():
        await _close_browser_locked(session)
        session.failures = 0
    if watchdog is not None and not watchdog.done():
        try:
            await asyncio.gather(watchdog, return_exceptions=True)
        except BaseException:
            pass


def _apply_node_path(data_dir: str, vendor_dir: str) -> None:
    """安装器选中的 / 用户保存的 node 路径：运行时渲染要沿用同一个 node。

    优先读取安装器自动选中的 node_selected.txt，其次读取用户手动保存的
    node_path.txt（兼容旧版安装器写过该文件的数据）；目录依次为 vendor 同级目录与
    data_dir；环境变量已显式指定时不覆盖；文件里的路径不存在或不可执行时忽略
    （退回下一个候选，最后退回 Playwright 自带 node）。
    """
    if str(os.environ.get("PLAYWRIGHT_NODEJS_PATH") or "").strip():
        return
    bases: list[str] = []
    if vendor_dir:
        bases.append(os.path.dirname(vendor_dir))
    if data_dir:
        bases.append(str(data_dir))
    candidates: list[str] = []
    for filename in (_NODE_SELECTED_FILE_NAME, _NODE_SAVED_FILE_NAME):
        for base in bases:
            path = os.path.join(base, filename)
            if path not in candidates:
                candidates.append(path)
    for path in candidates:
        try:
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8") as handle:
                node = handle.read().strip()
        except OSError:
            continue
        if node and os.path.isfile(node) and os.access(node, os.X_OK):
            os.environ["PLAYWRIGHT_NODEJS_PATH"] = node
            return


async def _capture(
    html: str,
    out_path: str,
    *,
    width: int,
    height: int,
    scale: int,
    data_dir: str,
    full_page: bool = False,
) -> None:
    vendor_dir, browsers_dir = discover_assets(data_dir)
    if vendor_dir and vendor_dir not in sys.path:
        sys.path.insert(0, vendor_dir)
    if browsers_dir:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browsers_dir
    _apply_node_path(data_dir, vendor_dir)

    # 延迟导入：未安装 Playwright 时由上层捕获 ImportError 并回退
    from playwright.async_api import async_playwright

    out_abs = os.path.abspath(out_path)
    parent = os.path.dirname(out_abs)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = out_abs + ".tmp.png"
    _remove_quietly(tmp_path)
    assets_key = (vendor_dir, browsers_dir)
    async with _screenshot_semaphore():
        loop = asyncio.get_running_loop()
        session = _browser_session()
        session.last_used = loop.time()
        _ensure_watchdog(session)
        try:
            browser = await _ensure_browser(session, assets_key, async_playwright)
            await _render_page(
                browser,
                html,
                tmp_path,
                width=width,
                height=height,
                scale=scale,
                full_page=full_page,
            )
        except asyncio.CancelledError:
            # 超时取消可能让页面/浏览器处于不确定状态：回收浏览器，下次重新启动
            await _recycle_session_quietly(session)
            raise
        except Exception:
            session.failures += 1
            if not _browser_alive(session.browser) or (
                session.failures >= MAX_CONSECUTIVE_FAILURES
            ):
                await _recycle_session_quietly(session)
            raise
        else:
            session.failures = 0
        finally:
            session.last_used = asyncio.get_running_loop().time()
    if os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
        os.replace(tmp_path, out_abs)
    else:
        _remove_quietly(tmp_path)
        raise RuntimeError("Chromium 截图未生成有效 PNG 文件")


def engine_ready(data_dir: Any = "") -> bool:
    """轻量判断渲染引擎是否可用：不启动浏览器、不触发安装。

    检查 vendor 内 playwright 包、ms-playwright 内 Chromium 可执行文件，
    Linux 下额外用 ldd（按路径+mtime 缓存）确认没有缺失系统库；
    结果按「解析路径 + 相关文件 mtime」缓存，引擎安装/卸载后失效。
    """
    try:
        vendor_dir, browsers_dir = discover_assets(data_dir)
        if not vendor_dir or not browsers_dir:
            return False
        key = _engine_ready_key(vendor_dir, browsers_dir)
        with _ENGINE_READY_LOCK:
            cached = _ENGINE_READY_CACHE.get(key)
        if cached is not None:
            return cached
        from . import engine_install

        ready = bool(
            engine_install.vendor_ready(vendor_dir)
            and engine_install.browsers_ready(browsers_dir)
        )
        with _ENGINE_READY_LOCK:
            if len(_ENGINE_READY_CACHE) >= _ENGINE_READY_CACHE_MAX:
                _ENGINE_READY_CACHE.clear()
            _ENGINE_READY_CACHE[key] = ready
        return ready
    except Exception:
        return False


async def render_html_to_png(
    html: str,
    out_path: str,
    *,
    width: int = 1080,
    height: int = 1440,
    scale: int = 1,
    data_dir: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    full_page: bool = False,
) -> bool:
    """把完整 HTML 渲染为 PNG 并写入 out_path；失败返回 False（不抛出）。

    full_page=True 时按内容实际高度整页截图（配合 body min-height:100vh 不撑高画布）。
    """
    target = _clean(out_path)
    if not html or not target:
        logger.warning("[推送中心][htmlshot] HTML 或输出路径为空，跳过截图")
        return False
    tmp_path = os.path.abspath(target) + ".tmp.png"
    try:
        limit = float(timeout)
    except (TypeError, ValueError):
        limit = DEFAULT_TIMEOUT
    if limit <= 0:
        limit = DEFAULT_TIMEOUT
    try:
        await asyncio.wait_for(
            _capture(
                html,
                target,
                width=width,
                height=height,
                scale=scale,
                data_dir=data_dir,
                full_page=full_page,
            ),
            timeout=limit,
        )
        return True
    except asyncio.TimeoutError:
        logger.warning(f"[推送中心][htmlshot] HTML 截图超时（>{limit:.0f}s）: {target}")
        _remove_quietly(tmp_path)
        return False
    except Exception as exc:
        logger.warning(f"[推送中心][htmlshot] HTML 截图失败: {exc}")
        _remove_quietly(tmp_path)
        return False
