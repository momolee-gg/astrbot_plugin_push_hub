"""通用 HTML → PNG 确定性截图（Playwright + Chromium headless）。

- 与业务无关：只负责把完整 HTML 渲染为指定尺寸 PNG；
- 自动从 data_dir 向上查找插件目录内的 vendor/playwright 与 ms-playwright，
  也支持环境变量 PUSH_HUB_HTML_VENDOR / PLAYWRIGHT_BROWSERS_PATH 覆盖；
- 缺包 / 缺浏览器 / 启动或渲染失败 / 超时只记 warning 并返回 False，不抛出。
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from astrbot.api import logger

# 同时只允许启动一个 Chromium 实例，避免并发渲染互相拖垮内存/CPU
_SCREENSHOT_SEMAPHORE = asyncio.Semaphore(1)

# 从 data_dir 起向上最多查找的层数（含 data_dir 本身，共 _SEARCH_UP_LEVELS + 1 个候选）
_SEARCH_UP_LEVELS = 4

_LAUNCH_ARGS: tuple[str, ...] = (
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--hide-scrollbars",
    "--font-render-hinting=none",
)


def _clean(value: Any) -> str:
    return str(value or "").strip()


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


async def _capture(
    html: str,
    out_path: str,
    *,
    width: int,
    height: int,
    scale: int,
    data_dir: str,
) -> None:
    vendor_dir, browsers_dir = discover_assets(data_dir)
    if vendor_dir and vendor_dir not in sys.path:
        sys.path.insert(0, vendor_dir)
    if browsers_dir:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browsers_dir

    # 延迟导入：未安装 Playwright 时由上层捕获 ImportError 并回退
    from playwright.async_api import async_playwright

    out_abs = os.path.abspath(out_path)
    parent = os.path.dirname(out_abs)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = out_abs + ".tmp.png"
    _remove_quietly(tmp_path)
    async with _SCREENSHOT_SEMAPHORE:
        async with async_playwright() as playwright:
            browser = None
            try:
                browser = await playwright.chromium.launch(
                    headless=True,
                    args=list(_LAUNCH_ARGS),
                )
                page = await browser.new_page(
                    viewport={"width": int(width), "height": int(height)},
                    device_scale_factor=int(scale),
                )
                await page.set_content(html, wait_until="load")
                try:
                    await page.evaluate(
                        "() => (document.fonts && document.fonts.ready)"
                        " ? document.fonts.ready.then(() => true) : true"
                    )
                except Exception:
                    pass
                await page.screenshot(path=tmp_path, type="png", full_page=False)
            finally:
                if browser is not None:
                    try:
                        await browser.close()
                    except Exception:
                        pass
    if os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
        os.replace(tmp_path, out_abs)
    else:
        _remove_quietly(tmp_path)
        raise RuntimeError("Chromium 截图未生成有效 PNG 文件")


def engine_ready(data_dir: Any = "") -> bool:
    """轻量判断渲染引擎是否可用：不启动浏览器、不触发安装。

    检查 vendor 内 playwright 包、ms-playwright 内 Chromium 可执行文件，
    Linux 下额外用 ldd（按路径+mtime 缓存）确认没有缺失系统库。
    """
    try:
        vendor_dir, browsers_dir = discover_assets(data_dir)
        if not vendor_dir or not browsers_dir:
            return False
        from . import engine_install

        return bool(
            engine_install.vendor_ready(vendor_dir)
            and engine_install.browsers_ready(browsers_dir)
        )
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
    timeout: float = 45.0,
) -> bool:
    """把完整 HTML 渲染为 PNG 并写入 out_path；失败返回 False（不抛出）。"""
    target = _clean(out_path)
    if not html or not target:
        logger.warning("[推送中心][htmlshot] HTML 或输出路径为空，跳过截图")
        return False
    try:
        limit = float(timeout)
    except (TypeError, ValueError):
        limit = 45.0
    if limit <= 0:
        limit = 45.0
    try:
        await asyncio.wait_for(
            _capture(
                html,
                target,
                width=width,
                height=height,
                scale=scale,
                data_dir=data_dir,
            ),
            timeout=limit,
        )
        return True
    except asyncio.TimeoutError:
        logger.warning(f"[推送中心][htmlshot] HTML 截图超时（>{limit:.0f}s）: {target}")
        _remove_quietly(target + ".tmp.png")
        return False
    except Exception as exc:
        logger.warning(f"[推送中心][htmlshot] HTML 截图失败: {exc}")
        _remove_quietly(target + ".tmp.png")
        return False
