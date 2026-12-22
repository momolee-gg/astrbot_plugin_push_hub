"""油价 HTML/CSS 模板海报渲染（Chromium 截图，失败回退 Pillow）。

- 5 套独立自包含模板：poster_templates/<palette_key>.html（各自内联完整
  <style>、装饰 SVG 与版式，不再共用 base.html / themes CSS）；
- 纯函数 build_poster_html 负责数据 → 完整 HTML（可在无 Playwright/Pillow 环境单测）；
- render_poster_html 负责落盘缓存与调用 hub.htmlshot.render_html_to_png 截图；
- 缺 Playwright / Chromium、启动或截图失败/超时一律返回 None，由调用方回退 Pillow。
"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import os
import re
import tempfile
from typing import Any

from astrbot.api import logger

from ...hub import htmlshot
from . import content, poster

CANVAS_W = 1080
CANVAS_H = 1440

_TEMPLATE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "poster_templates"
)

_TEMPLATE_FILES: dict[str, str] = {
    "red_promo": "red_promo.html",
    "sky_cartoon": "sky_cartoon.html",
    "cream_minimal": "cream_minimal.html",
    "warm_watercolor": "warm_watercolor.html",
    "deep_night": "deep_night.html",
    "planner_journal": "planner_journal.html",
    "auto_magazine": "auto_magazine.html",
    "livelihood_notice": "livelihood_notice.html",
    "commute_illustration": "commute_illustration.html",
    "ink_guochao": "ink_guochao.html",
}

# 各模板渲染视口尺寸：旧 5 套 3:4（1080x1440），新 5 套 9:16（1080x1920）
TEMPLATE_SIZES: dict[str, tuple[int, int]] = {
    "red_promo": (CANVAS_W, CANVAS_H),
    "sky_cartoon": (CANVAS_W, CANVAS_H),
    "cream_minimal": (CANVAS_W, CANVAS_H),
    "warm_watercolor": (CANVAS_W, CANVAS_H),
    "deep_night": (CANVAS_W, CANVAS_H),
    "planner_journal": (1080, 1920),
    "auto_magazine": (1080, 1920),
    "livelihood_notice": (1080, 1920),
    "commute_illustration": (1080, 1920),
    "ink_guochao": (1080, 1920),
}

_NEW_STYLE_KEYS: tuple[str, ...] = (
    "planner_journal",
    "auto_magazine",
    "livelihood_notice",
    "commute_illustration",
    "ink_guochao",
)

_FUEL_SHORT_KEYS: dict[str, str] = {
    "92": "92#",
    "95": "95#",
    "98": "98#",
    "0": "0#柴",
}

_FUEL_DESCRIPTIONS: dict[str, str] = {
    "92": "家用乘用车常用",
    "95": "中高标号汽油",
    "98": "高标号汽油",
    "0": "柴油车及物流用途",
}

_FLAVOR_ARROWS: dict[str, str] = {"down": "↓", "up": "↑", "flat": "→"}

_CN_DIGITS: tuple[str, ...] = (
    "零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
)

_BADGE_KINDS: tuple[str, ...] = ("down", "up", "flat", "official", "neutral")
_FUEL_KEYS: tuple[str, ...] = ("92", "95", "98", "0")

_TREND_LABELS: dict[str, str] = {
    "down": "预计下跌",
    "up": "预计上涨",
    "flat": "预计搁浅",
    "official": "官方公告",
    "neutral": "等待窗口",
}
_TREND_ARROWS: dict[str, str] = {
    "down": "↓",
    "up": "↑",
    "flat": "→",
    "official": "★",
    "neutral": "·",
}

_DEFAULT_FORECAST_TEXT = "当前非调价窗口期，暂无调价预测"
_EMPTY_ROWS_TEXT = "暂无油价数据"
_TITLE_TEXT = "调价提醒"
_MAX_HISTORY_POINTS = 14

# 倒计时进度条：调价周期按 10 个工作日 ≈ 14 自然日估算；
# 最小宽度避免天数接近/超过周期时进度条看起来是空的。
CD_BAR_CYCLE_DAYS = 14
CD_BAR_MIN_PCT = 8

_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_]+)\}\}")

# 自定义模板契约：允许用户上传模板使用的通用占位符集合（集中定义，供
# custom_styles 校验与 build_custom_poster_html 共用）。
CUSTOM_TEMPLATE_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "style_key",
        "province",
        "province_display",
        "title",
        "subtitle",
        "date_md",
        "date_mmdd",
        "date_slash",
        "date_slash_tight",
        "date_ymd",
        "date_cn",
        "row_count",
        "trend_kind",
        "trend_label",
        "trend_arrow",
        "trend_svg",
        "per_ton_text",
        "per_ton_num",
        "per_ton_approx",
        "per_liter_range_text",
        "window_short",
        "window_cn_spaced",
        "window_md",
        "window_dot",
        "window_slash",
        "days_num",
        "days_text",
        "days_plain",
        "rows_html",
        "forecast_text",
        "forecast_class",
        "advice_headline",
        "advice_body",
        "advice_body_html",
        "advice_hint",
        "advice_tags_html",
        "advice_savings_html",
        "advice_saving_summary",
        "flavor",
        "copy_kind",
        "cd_line1",
        "cd_line2",
        "cd_days",
        "cd_unit",
        "cd_has_days",
        "cd_bar_pct",
        "advice_class",
        "bolt_svg",
        "calendar_svg",
    }
)

_TEMPLATE_CACHE: dict[str, str] = {}

# 内联 SVG：精致闪电（渐变黄橙 + 深橙描边 + 高光 + 小射线）
BOLT_SVG = """<svg class="bolt-svg" viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <defs>
    <linearGradient id="boltGrad" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#fff59d"/>
      <stop offset="0.45" stop-color="#ffca28"/>
      <stop offset="1" stop-color="#ff9800"/>
    </linearGradient>
  </defs>
  <g opacity="0.9" fill="#f59e0b">
    <path d="M8 6 l4.2 5.2 -6.4 1.4 Z"/>
    <path d="M56 8 l-4.8 4.6 -1.2 -6.4 Z"/>
    <path d="M6 44 l5.6 1.6 -4.4 4.6 Z"/>
    <path d="M58 42 l-5.6 2.2 3.8 4.6 Z"/>
  </g>
  <g stroke="#c2570a" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round">
    <path d="M37 4 L14 35 H29 L24 60 L51 26 H35 L42 4 Z" fill="url(#boltGrad)"/>
    <path d="M35 10 L22 30 H31 L29 44 L40 27 H32 Z" fill="#fffde7" opacity="0.72" stroke="none"/>
  </g>
</svg>"""

# 内联 SVG：精致红白日历（红色主体 + 深红顶栏 + 双挂环 + 白色内页 + 日期点阵 + 右下角小钟表）
CALENDAR_SVG = """<svg class="calendar-svg" viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <defs>
    <linearGradient id="calRed" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#ff5a4f"/>
      <stop offset="1" stop-color="#d32f2f"/>
    </linearGradient>
  </defs>
  <g stroke="#8e1616" stroke-width="2" stroke-linejoin="round">
    <rect x="9" y="14" width="44" height="42" rx="8" fill="url(#calRed)"/>
    <path d="M9 22 a8 8 0 0 1 8 -8 h28 a8 8 0 0 1 8 8 v6 H9 Z" fill="#a31212" stroke="#7a0c0c"/>
    <rect x="17" y="8" width="5" height="12" rx="2.5" fill="#ffd54f"/>
    <rect x="40" y="8" width="5" height="12" rx="2.5" fill="#ffd54f"/>
    <rect x="13.5" y="30" width="35" height="21" rx="4" fill="#ffffff" stroke="none"/>
    <g fill="#e53935" stroke="none">
      <circle cx="20" cy="36" r="2.4"/>
      <circle cx="27.5" cy="36" r="2.4"/>
      <circle cx="35" cy="36" r="2.4"/>
      <circle cx="42.5" cy="36" r="2.4"/>
      <circle cx="20" cy="43" r="2.4"/>
      <circle cx="27.5" cy="43" r="2.4"/>
      <circle cx="35" cy="43" r="2.4"/>
      <circle cx="20" cy="49" r="1.8" opacity="0.55"/>
      <circle cx="27.5" cy="49" r="1.8" opacity="0.55"/>
    </g>
  </g>
  <g transform="translate(47,47)">
    <circle cx="0" cy="0" r="12" fill="#ffffff" stroke="#d32f2f" stroke-width="3.2"/>
    <path d="M0 -6.2 V0 L4.4 2.6" fill="none" stroke="#d32f2f" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>
  </g>
</svg>"""


def _read_text(path: str) -> str:
    cached = _TEMPLATE_CACHE.get(path)
    if cached is not None:
        return cached
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    _TEMPLATE_CACHE[path] = text
    return text


def _template_path(palette_key: str) -> str:
    name = _TEMPLATE_FILES.get(palette_key, _TEMPLATE_FILES["red_promo"])
    path = os.path.join(_TEMPLATE_DIR, name)
    if not os.path.isfile(path) and palette_key != "red_promo":
        path = os.path.join(_TEMPLATE_DIR, _TEMPLATE_FILES["red_promo"])
    return path


def _template_for(palette_key: str) -> str:
    return _read_text(_template_path(palette_key))


def _template_digest(palette_key: str) -> str:
    try:
        payload = _template_for(palette_key)
    except Exception:
        return ""
    return hashlib.md5(payload.encode("utf-8", errors="ignore")).hexdigest()[:8]


def _escape(value: Any) -> str:
    return html_lib.escape(str(value if value is not None else ""), quote=True)


def _month_day(day_text: str) -> str:
    day = poster._parse_day(day_text)
    if day is None:
        return ""
    return f"{day.month:02d}-{day.day:02d}"


def _image_mime(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    if ext == ".gif":
        return "image/gif"
    return "image/png"


def _background_data_uri(background_path: str) -> str:
    """读取背景图并转为 data URI；不存在/为空/读取失败返回空串。"""
    path = str(background_path or "").strip()
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 读取 HTML 海报背景失败: {exc}")
        return ""
    if not raw:
        return ""
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{_image_mime(path)};base64,{encoded}"


def normalize_history(data: dict[str, Any] | None) -> list[tuple[str, float]]:
    """规范化 data['history'] 为 [(date, price), ...]（最近最多 14 个有效点）。"""
    raw = (data or {}).get("history") if isinstance(data, dict) else None
    if not isinstance(raw, (list, tuple)):
        return []
    points: list[tuple[str, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        price = item.get("price")
        if price is None or isinstance(price, bool):
            continue
        try:
            price_val = float(price)
        except (TypeError, ValueError):
            continue
        date_text = str(item.get("date") or "").strip()
        points.append((date_text, price_val))
    return points[-_MAX_HISTORY_POINTS:]


def resolve_trend(rows: list[dict[str, Any]], show_forecast: bool) -> tuple[str, str, str]:
    """根据行徽章类型确定整体趋势 (kind, label, arrow)。"""
    kind = "neutral"
    if show_forecast:
        for row in rows:
            candidate = str(row.get("badge_kind") or "neutral").strip().lower()
            if candidate in _BADGE_KINDS and candidate != "neutral":
                if str(row.get("badge") or "").strip():
                    kind = candidate
                    break
    return kind, _TREND_LABELS[kind], _TREND_ARROWS[kind]


def _trend_svg_history(history: list[tuple[str, float]]) -> str:
    width, height = 300.0, 90.0
    prices = [price for _, price in history]
    lo, hi = min(prices), max(prices)
    span = hi - lo
    count = len(prices)
    points: list[tuple[float, float]] = []
    for index, price in enumerate(prices):
        x = 10.0 + (width - 20.0) * index / (count - 1)
        if span <= 1e-9:
            y = height / 2.0
        else:
            y = 78.0 - (price - lo) / span * 66.0
        points.append((round(x, 1), round(y, 1)))
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    baseline = height - 2.0
    area = (
        f"M {points[0][0]:.1f},{baseline:.1f} "
        + " ".join(f"L {x:.1f},{y:.1f}" for x, y in points)
        + f" L {points[-1][0]:.1f},{baseline:.1f} Z"
    )
    dots = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.1" fill="currentColor"/>'
        for x, y in points[:-1]
    )
    lx, ly = points[-1]
    last = (
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="10" fill="currentColor" opacity="0.22"/>'
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="4.8" fill="currentColor"/>'
    )
    return (
        '<svg class="trend-svg" viewBox="0 0 300 90" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        "<defs>"
        '<linearGradient id="trendArea" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="currentColor" stop-opacity="0.4"/>'
        '<stop offset="1" stop-color="currentColor" stop-opacity="0"/>'
        "</linearGradient>"
        "</defs>"
        f'<path d="{area}" fill="url(#trendArea)"/>'
        f'<polyline points="{line}" fill="none" stroke="currentColor" stroke-width="4.5" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        f"{dots}{last}"
        "</svg>"
    )


def _trend_svg_decor(trend_kind: str) -> str:
    common = (
        '<svg class="trend-svg" viewBox="0 0 300 90" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    )
    if trend_kind == "up":
        body = (
            '<path d="M14 70 C 62 72, 100 60, 144 48 S 226 24, 258 20" fill="none" '
            'stroke="currentColor" stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"/>'
            '<path d="M236 12 L 266 19 L 244 38" fill="none" stroke="currentColor" '
            'stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"/>'
            '<circle cx="14" cy="70" r="5" fill="currentColor" opacity="0.6"/>'
        )
    elif trend_kind == "flat":
        body = (
            '<path d="M12 46 Q 36 30 60 46 T 108 46 T 156 46 T 204 46 T 252 46 T 288 46" '
            'fill="none" stroke="currentColor" stroke-width="4.5" stroke-linecap="round"/>'
            '<circle cx="12" cy="46" r="5" fill="currentColor"/>'
            '<circle cx="288" cy="46" r="5" fill="currentColor" opacity="0.5"/>'
        )
    elif trend_kind == "official":
        body = (
            '<path d="M18 64 L 274 38" fill="none" stroke="currentColor" stroke-width="4" '
            'stroke-linecap="round" stroke-dasharray="12 8"/>'
            '<path d="M270 22 L 280 24 L 278 38 L 268 44 L 264 30 Z" fill="currentColor"/>'
            '<circle cx="18" cy="64" r="5" fill="currentColor" opacity="0.7"/>'
        )
    elif trend_kind == "neutral":
        body = (
            '<path d="M16 46 L 284 46" fill="none" stroke="currentColor" stroke-width="4" '
            'stroke-linecap="round" stroke-dasharray="2 12"/>'
            '<circle cx="16" cy="46" r="5" fill="currentColor"/>'
        )
    else:  # down
        body = (
            '<path d="M14 20 C 62 18, 100 30, 144 42 S 226 66, 258 70" fill="none" '
            'stroke="currentColor" stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"/>'
            '<path d="M236 54 L 266 71 L 240 80" fill="none" stroke="currentColor" '
            'stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"/>'
            '<circle cx="14" cy="20" r="5" fill="currentColor" opacity="0.6"/>'
        )
    return common + body + "</svg>"


def build_trend_svg(history: list[tuple[str, float]], trend_kind: str) -> str:
    """生成趋势 SVG：history≥2 画真实折线+渐变面积+端点圆，否则按趋势画装饰曲线。"""
    if len(history) >= 2:
        return _trend_svg_history(history)
    if trend_kind not in _BADGE_KINDS:
        trend_kind = "neutral"
    return _trend_svg_decor(trend_kind)


def _build_rows_html(rows: list[dict[str, Any]], show_forecast: bool) -> str:
    if not rows:
        return f'<div class="empty-card">{_EMPTY_ROWS_TEXT}</div>'
    parts: list[str] = []
    for row in rows:
        fuel = str(row.get("fuel") or "").strip()
        fuel_class = fuel if fuel in _FUEL_KEYS else "other"
        label = _escape(row.get("label") or "")
        price_text = str(row.get("price_text") or "").strip()
        if not price_text:
            try:
                price_text = f"{float(row.get('price')):.2f}"
            except (TypeError, ValueError):
                price_text = ""
        badge_html = ""
        badge_text = str(row.get("badge") or "").strip()
        if show_forecast and badge_text:
            kind = str(row.get("badge_kind") or "neutral").strip().lower()
            if kind not in _BADGE_KINDS:
                kind = "neutral"
            badge_html = (
                f'<div class="badge badge-{kind}">{_escape(badge_text)}</div>'
            )
        parts.append(
            f'<div class="row" data-fuel="{_escape(fuel)}">'
            f'<div class="fuel-label fuel-{fuel_class}">{label}</div>'
            '<div class="price-wrap">'
            '<span class="now">现价</span>'
            f'<span class="price-value">{_escape(price_text)}</span>'
            '<span class="price-unit">元/升</span>'
            "</div>"
            f"{badge_html}"
            "</div>"
        )
    return "".join(parts)


def _countdown_fields(data: dict[str, Any]) -> tuple[str, str, str | None]:
    """规范化倒计时字段，与 poster.render_poster 规则保持一致。"""
    countdown = data.get("countdown") if isinstance(data.get("countdown"), dict) else {}
    cd_main = str(countdown.get("text_main") or "").strip() if countdown else ""
    cd_sub = str(countdown.get("text_sub") or "").strip() if countdown else ""
    raw_days = countdown.get("days") if countdown else None
    cd_days: str | None = None
    if raw_days is not None and not isinstance(raw_days, bool):
        if isinstance(raw_days, (int, float)):
            cd_days = str(int(raw_days))
        else:
            text_days = str(raw_days).strip()
            if text_days:
                cd_days = text_days
    if not cd_main:
        cd_main = "下次调价窗口待定"
        cd_days = None
        cd_sub = ""
    if cd_days is None:
        cd_sub = cd_sub if cd_main != "下次调价窗口待定" else ""
    return cd_main, cd_sub, cd_days


def resolve_countdown(data: dict[str, Any]) -> dict[str, str]:
    """拆行并输出倒计时占位符字段。"""
    cd_main, cd_sub, cd_days = _countdown_fields(data)
    line1, line2 = poster._split_countdown_main(cd_main)
    if not line1:
        line1 = cd_main
    if cd_days:
        return {
            "line1": line1,
            "line2": line2,
            "days": cd_days,
            "unit": cd_sub or "天",
            "has_days": "has-days",
        }
    return {
        "line1": line1,
        "line2": line2,
        "days": "",
        "unit": "",
        "has_days": "no-days",
    }


def _countdown_bar_pct(days_text: Any) -> str:
    """倒计时进度条填充百分比（0–100 整数字符串）。

    口径：天数越少填充越满，(周期 - 天数) / 周期 * 100，夹在
    [CD_BAR_MIN_PCT, 100] 后四舍五入取整；天数缺失或无法转为 int 时返回 "0"。
    """
    text = str(days_text if days_text is not None else "").strip()
    if not text:
        return "0"
    try:
        days = int(text)
    except (TypeError, ValueError):
        return "0"
    raw = (CD_BAR_CYCLE_DAYS - days) / CD_BAR_CYCLE_DAYS * 100
    clamped = min(max(raw, CD_BAR_MIN_PCT), 100)
    return str(int(round(clamped)))


def _cn_number(value: int) -> str:
    if value <= 10:
        return _CN_DIGITS[value]
    if value < 20:
        return "十" + (_CN_DIGITS[value - 10] if value > 10 else "")
    tens, ones = divmod(value, 10)
    return _CN_DIGITS[tens] + "十" + (_CN_DIGITS[ones] if ones else "")


def _fmt_amount(value: Any) -> str:
    try:
        number = abs(float(value))
    except (TypeError, ValueError):
        return ""
    if abs(number - round(number)) < 1e-6:
        return str(int(round(number)))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def _parse_window(
    prediction: dict[str, Any], countdown: dict[str, str]
) -> tuple[int, int] | None:
    window_day = poster._parse_day(prediction.get("window_date"))
    if window_day is not None:
        return window_day.month, window_day.day
    text = f"{countdown.get('line1') or ''} {countdown.get('line2') or ''}"
    match = re.search(r"(\d{1,2})月(\d{1,2})日", text)
    if match:
        month, day = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return month, day
    return None


def _window_texts(window: tuple[int, int] | None) -> dict[str, str]:
    if window is not None:
        month, day = window
        return {
            "window_short": f"{month}月{day}日24时",
            "window_cn_spaced": f"{month}月{day}日 24时",
            "window_md": f"{month}月{day}日",
            "window_dot": f"{month:02d}.{day:02d} 24:00",
            "window_slash": f"{month:02d}/{day:02d}",
        }
    return {
        "window_short": "调价窗口待定",
        "window_cn_spaced": "待定",
        "window_md": "待定",
        "window_dot": "待定",
        "window_slash": "--",
    }


def _date_texts(day_text: str) -> dict[str, str]:
    day = poster._parse_day(day_text)
    if day is None:
        raw = str(day_text or "").strip()
        return {
            "date_md": raw,
            "date_mmdd": "",
            "date_slash": "",
            "date_slash_tight": "",
            "date_ymd": raw,
            "date_cn": raw,
            "issue_no": "",
        }
    return {
        "date_md": f"{day.month}月{day.day}日",
        "date_mmdd": f"{day.month:02d}-{day.day:02d}",
        "date_slash": f"{day.month:02d}/{day.day:02d}",
        "date_slash_tight": f"{day.month:02d}.{day.day:02d}",
        "date_ymd": f"{day.year}年{day.month}月{day.day}日",
        "date_cn": f"{_cn_number(day.month)}月{_cn_number(day.day)}日",
        "issue_no": f"{day.month:02d}{day.day:02d}",
    }


def _split_fuel_label(label: str) -> tuple[str, str]:
    for suffix in ("汽油", "柴油"):
        if label.endswith(suffix) and len(label) > len(suffix):
            return label[: -len(suffix)], suffix
    return label, ""


def _row_chip_models(
    rows: list[dict[str, Any]],
    show_forecast: bool,
    prediction: dict[str, Any],
    flavor: str,
) -> list[dict[str, Any]]:
    raw_per_liter = prediction.get("per_liter")
    per_liter = raw_per_liter if isinstance(raw_per_liter, dict) else {}
    official_flavor = flavor if flavor in ("down", "up", "flat") else "flat"
    models: list[dict[str, Any]] = []
    for row in rows:
        fuel = str(row.get("fuel") or "").strip()
        label = str(row.get("label") or "").strip()
        price_text = str(row.get("price_text") or "").strip()
        if not price_text:
            try:
                price_text = f"{float(row.get('price')):.2f}"
            except (TypeError, ValueError):
                price_text = "--"
        badge = str(row.get("badge") or "").strip()
        active = bool(show_forecast) and bool(badge)
        kind = str(row.get("badge_kind") or "neutral").strip().lower()
        if not active or kind not in _BADGE_KINDS:
            kind = "neutral"
        delta = ""
        if active:
            value = per_liter.get(fuel)
            if value is not None and not isinstance(value, bool):
                try:
                    delta = f"{abs(float(value)):.2f}"
                except (TypeError, ValueError):
                    delta = ""
            if not delta:
                match = re.search(
                    r"\d+(?:\.\d+)?(?:\s*[~～–-]\s*\d+(?:\.\d+)?)?", badge
                )
                if match:
                    delta = (
                        re.sub(r"\s+", "", match.group(0))
                        .replace("~", "–")
                        .replace("～", "–")
                    )
        if kind == "official":
            arrow = _FLAVOR_ARROWS[official_flavor]
            word = {"down": "降", "up": "涨", "flat": "搁浅"}[official_flavor]
        else:
            arrow = _TREND_ARROWS.get(kind, "") if kind in ("down", "up", "flat") else ""
            word = {"down": "降", "up": "涨", "flat": "搁浅"}.get(kind, "")
        models.append(
            {
                "fuel": fuel,
                "label": label,
                "price_text": price_text,
                "kind": kind,
                "delta": delta,
                "arrow": arrow,
                "word": word,
            }
        )
    return models


def _chip_text(style_key: str, model: dict[str, Any]) -> str:
    kind = str(model.get("kind") or "neutral")
    delta = str(model.get("delta") or "")
    arrow = str(model.get("arrow") or "")
    if style_key == "planner_journal":
        if kind == "down":
            return f"预测 ↓{delta}"
        if kind == "up":
            return f"预测 ↑{delta}"
        if kind == "flat":
            return "预计搁浅"
        if kind == "official":
            return f"官方 {arrow}{delta}" if delta else "官方公告"
        return "待公布"
    if style_key == "auto_magazine":
        if kind in ("down", "up"):
            return f"{arrow}{delta}"
        if kind == "flat":
            return "→ 搁浅"
        if kind == "official":
            return f"官方{arrow}{delta}" if delta else "官方公告"
        return "—"
    if style_key == "livelihood_notice":
        if kind in ("down", "up"):
            return f"{arrow}{delta}"
        if kind == "flat":
            return "→ 搁浅"
        if kind == "official":
            return "★ 官方"
        return "— 待公布"
    if style_key == "commute_illustration":
        if kind in ("down", "up"):
            return f"{arrow}{delta}"
        if kind == "flat":
            return "→ 搁浅"
        if kind == "official":
            return "★ 官方"
        return "—"
    # ink_guochao
    if kind == "down":
        return f"约降{delta}" if delta else "约降"
    if kind == "up":
        return f"约涨{delta}" if delta else "约涨"
    if kind == "flat":
        return "预计搁浅"
    if kind == "official":
        return "官方公告"
    return "待公布"


def _rows_html_for_style(
    style_key: str,
    rows: list[dict[str, Any]],
    show_forecast: bool,
    prediction: dict[str, Any],
    flavor: str,
) -> str:
    if not rows:
        return f'<div class="empty-card">{_EMPTY_ROWS_TEXT}</div>'
    models = _row_chip_models(rows, show_forecast, prediction, flavor)
    parts: list[str] = []
    for model in models:
        tone = _escape(model["kind"])
        chip = _escape(_chip_text(style_key, model))
        label = str(model["label"])
        fuel = str(model["fuel"])
        price = _escape(model["price_text"])
        if style_key == "planner_journal":
            main, sub = _split_fuel_label(label)
            sub_html = f"<span>{_escape(sub)}</span>" if sub else ""
            parts.append(
                f'<article class="card"><div class="name">{_escape(main)}{sub_html}</div>'
                f'<div class="price">{price}<small> 元/升</small></div>'
                f'<div class="trend-chip tone-{tone}">{chip}</div></article>'
            )
        elif style_key == "auto_magazine":
            parts.append(
                f'<div class="row"><div class="fuel">{_escape(label)}<span>当前参考价</span></div>'
                f'<div class="price">{price}<small> 元/升</small></div>'
                f'<div class="cut tone-{tone}">{chip}</div></div>'
            )
        elif style_key == "livelihood_notice":
            desc = _FUEL_DESCRIPTIONS.get(fuel, "当前参考价")
            parts.append(
                f'<div class="row"><div class="name">{_escape(label)}<small>{_escape(desc)}</small></div>'
                f'<div class="price">{price}<small> 元/升</small></div>'
                f'<div class="cut tone-{tone}">{chip}</div></div>'
            )
        elif style_key == "commute_illustration":
            short = _FUEL_SHORT_KEYS.get(fuel) or label
            parts.append(
                f'<div class="fuel"><b>{_escape(short)}</b><strong>{price}</strong>'
                f'<span class="tone-{tone}">{chip}</span></div>'
            )
        else:
            parts.append(
                f'<div class="row"><div class="name">{_escape(label)}<small>当前参考价</small></div>'
                f'<div class="price">{price}<small> 元/升</small></div>'
                f'<div class="cut tone-{tone}">{chip}</div></div>'
            )
    return "".join(parts)


def _advice_choices(
    advice: dict[str, Any] | None, flavor: str, window_ref: str
) -> tuple[str, str, str, str]:
    kind = str((advice or {}).get("kind") or "")
    if kind == "down":
        return ("油量充足", "可等调价落地后再加。", "油量偏低", "先适量补油，不影响出行。")
    if kind == "up":
        return (
            "近期用车",
            f"可在{window_ref}前提前加油。",
            "油量充足",
            "按需补油即可，不必盲目囤油。",
        )
    if kind == "flat":
        return ("无需赶点", "按日常需求加油即可。", "油表偏低", "就近适量补油即可。")
    if kind == "official":
        if flavor == "down":
            return ("已下调", "当前加油更划算，按需加满即可。", "油量偏低", "就近适量补油即可。")
        if flavor == "up":
            return ("已上调", "按日常需求加油即可，无需囤油。", "油量充足", "不必特意赶点加油。")
        return ("本次不调整", "按日常需求加油即可。", "油表偏低", "就近适量补油即可。")
    return ("暂无调价预测", "按日常需求加油即可。", "油表偏低", "就近适量补油即可。")


def _extended_replacements(
    style_key: str,
    data_dict: dict[str, Any],
    rows: list[dict[str, Any]],
    show_forecast: bool,
    countdown: dict[str, str],
    trend_kind: str,
    day_text: str,
    province: str,
) -> dict[str, str]:
    raw_prediction = data_dict.get("prediction")
    prediction = raw_prediction if isinstance(raw_prediction, dict) else {}
    tier = str(prediction.get("tier") or "").strip().lower()
    direction = str(prediction.get("direction") or "").strip().lower()
    in_window = prediction.get("in_window")
    has_pred = (
        bool(show_forecast)
        and direction in ("down", "up", "flat")
        and tier not in ("", "countdown")
    )
    if has_pred and tier != "official" and in_window is False:
        has_pred = False

    copy_kind = trend_kind if trend_kind in _BADGE_KINDS else "neutral"
    if copy_kind == "neutral" and has_pred:
        copy_kind = "official" if tier == "official" else direction
    if copy_kind == "official":
        flavor = direction if direction in ("down", "up", "flat") else "flat"
    elif copy_kind in ("down", "up", "flat"):
        flavor = copy_kind
    else:
        flavor = ""

    window = _parse_window(prediction, countdown)
    window_texts = {k: _escape(v) for k, v in _window_texts(window).items()}
    date_texts = {k: _escape(v) for k, v in _date_texts(day_text).items()}
    province_display = _escape(province or "全国")

    per_ton_val = ""
    if has_pred:
        per_ton_min = prediction.get("per_ton_min")
        per_ton_max = prediction.get("per_ton_max")
        if (
            per_ton_min is not None
            and per_ton_max is not None
            and not isinstance(per_ton_min, bool)
            and not isinstance(per_ton_max, bool)
        ):
            try:
                low, high = sorted((abs(float(per_ton_min)), abs(float(per_ton_max))))
                per_ton_val = (
                    _fmt_amount(low)
                    if abs(low - high) < 1e-9
                    else f"{_fmt_amount(low)}–{_fmt_amount(high)}"
                )
            except (TypeError, ValueError):
                per_ton_val = ""
        if not per_ton_val and prediction.get("per_ton") is not None:
            per_ton_val = _fmt_amount(prediction.get("per_ton"))
    amt = per_ton_val
    amt_esc = _escape(amt)

    per_liter_vals: list[float] = []
    if has_pred:
        raw_per_liter = prediction.get("per_liter")
        if isinstance(raw_per_liter, dict):
            for value in raw_per_liter.values():
                if value is None or isinstance(value, bool):
                    continue
                try:
                    per_liter_vals.append(abs(float(value)))
                except (TypeError, ValueError):
                    continue
    if per_liter_vals:
        low, high = min(per_liter_vals), max(per_liter_vals)
        per_liter_range = (
            f"{low:.2f}" if abs(high - low) < 1e-9 else f"{low:.2f}–{high:.2f}"
        )
        per_liter_range_text = f"{per_liter_range} 元/升"
    else:
        per_liter_range_text = "待定"

    days_num = str(countdown.get("days") or "").strip()
    if not days_num and has_pred:
        days_to_window = prediction.get("days_to_window")
        if (
            isinstance(days_to_window, (int, float))
            and not isinstance(days_to_window, bool)
            and 0 <= int(days_to_window) <= 99
        ):
            days_num = str(int(days_to_window))
    days_text = f"{days_num} 天" if days_num else "待定"
    days_plain = f"{days_num}天" if days_num else "待定"
    days_clause = f"距调价窗口还有 {days_num} 天" if days_num else "调价窗口时间待定"

    fuel_order = [str(r.get("fuel")) for r in rows if str(r.get("fuel") or "")]
    labels_map = {
        str(r.get("fuel")): str(r.get("label"))
        for r in rows
        if str(r.get("fuel") or "")
    }
    advice: dict[str, Any] | None = None
    if has_pred:
        try:
            advice = content.build_fuel_advice(
                prediction,
                fuels=fuel_order or None,
                labels=labels_map or None,
                fallback_window_text=window_texts["window_short"] if window else "",
            )
        except Exception:
            advice = None
    if advice:
        advice_headline = str(advice.get("headline") or "")
        advice_body_text = str(advice.get("body") or "")
        advice_hint = str(advice.get("hint") or "")
        advice_tags = [str(tag) for tag in (advice.get("tags") or [])]
        advice_savings = [
            str(item.get("text"))
            for item in (advice.get("savings") or [])
            if isinstance(item, dict)
        ]
        advice_saving_summary_text = str(advice.get("saving_summary") or "")
    else:
        advice_headline = "暂无调价预测"
        advice_body_text = "当前暂无调价预测，按日常需求加油即可。"
        advice_hint = "按需加油即可"
        advice_tags = ["按需加油", "不必囤油"]
        advice_savings = []
        advice_saving_summary_text = ""

    tags_html = "".join(f"<span>{_escape(tag)}</span>" for tag in advice_tags)
    savings_html = "".join(f"<span>{_escape(item)}</span>" for item in advice_savings)
    saving_summary_esc = _escape(advice_saving_summary_text)
    advice_body_esc = _escape(advice_body_text)
    advice_body_html = advice_body_esc + (
        f" <b>{saving_summary_esc}</b>。" if advice_saving_summary_text else ""
    )
    window_ref = window_texts["window_short"] if window else "调价窗口"
    choice1_title, choice1_body, choice2_title, choice2_body = _advice_choices(
        advice, flavor, window_ref
    )

    out: dict[str, str] = {
        "style_key": style_key,
        "province_display": province_display,
        "copy_kind": copy_kind,
        "flavor": flavor or "neutral",
        "per_ton_num": _escape(per_ton_val or "--"),
        "per_ton_text": _escape(f"{per_ton_val} 元/吨" if per_ton_val else "待定"),
        "per_ton_approx": _escape(f"约 {per_ton_val} 元/吨" if per_ton_val else "幅度待定"),
        "per_liter_range_text": _escape(per_liter_range_text),
        "days_num": _escape(days_num or "--"),
        "days_text": _escape(days_text),
        "days_plain": _escape(days_plain),
        "advice_headline": _escape(advice_headline),
        "advice_body": advice_body_esc,
        "advice_body_html": advice_body_html,
        "advice_hint": _escape(advice_hint),
        "advice_tags_html": tags_html,
        "advice_savings_html": savings_html,
        "advice_saving_summary": saving_summary_esc,
        "advice_class": "has-advice" if advice else "no-advice",
        "advice_choice1_title": _escape(choice1_title),
        "advice_choice1_body": _escape(choice1_body),
        "advice_choice2_title": _escape(choice2_title),
        "advice_choice2_body": _escape(choice2_body),
    }
    out.update(date_texts)
    out.update(window_texts)

    # 行 HTML（按当前风格生成对应结构）
    for key in _NEW_STYLE_KEYS:
        out[f"_{key}_rows"] = ""
    if style_key in _NEW_STYLE_KEYS:
        out[f"_{style_key}_rows"] = _rows_html_for_style(
            style_key, rows, show_forecast, prediction, flavor
        )
    out["planner_cards_html"] = out["_planner_journal_rows"]
    out["magazine_rows_html"] = out["_auto_magazine_rows"]
    out["livelihood_rows_html"] = out["_livelihood_notice_rows"]
    out["commute_cells_html"] = out["_commute_illustration_rows"]
    out["ink_rows_html"] = out["_ink_guochao_rows"]

    win_short = window_texts["window_short"]
    win_suffix = f"，窗口在 {win_short}" if window else "，调价窗口待定"
    win_ref = win_short if window else "本轮"
    days_plain_esc = _escape(days_plain)
    days_num_esc = _escape(days_num)

    # ---------- 06 手账种草风 ----------
    planner_titles = {
        "down": '加油先等等<br><span class="hl">预计要降啦</span> <span class="pink">↓</span>',
        "up": '刚需先加满<br><span class="hl">预计要涨啦</span> <span class="pink">↑</span>',
        "flat": '不用特地去<br><span class="hl">本轮或搁浅</span> <span class="pink">→</span>',
        "neutral": '油价先看看<br><span class="hl">等窗口公布</span> <span class="pink">·</span>',
    }
    if copy_kind == "official":
        planner_title = {
            "down": '官宣下调啦<br><span class="hl">现在加更划算</span> <span class="pink">↓</span>',
            "up": '官宣上调啦<br><span class="hl">按需加油哦</span> <span class="pink">↑</span>',
            "flat": '官宣不调整<br><span class="hl">按需加油哦</span> <span class="pink">→</span>',
        }[flavor]
    else:
        planner_title = planner_titles[copy_kind]
    if copy_kind in ("down", "up"):
        word = "下调" if copy_kind == "down" else "上调"
        planner_note = (
            f"每吨预计{word}约 {amt} 元{win_suffix}"
            if amt
            else f"预计每吨{word}，幅度待定{win_suffix}"
        )
    elif copy_kind == "flat":
        planner_note = f"本轮预计搁浅{win_suffix}"
    elif copy_kind == "official":
        if flavor == "flat":
            planner_note = f"官方公告：本轮不调整{win_suffix}"
        elif amt:
            word = "下调" if flavor == "down" else "上调"
            planner_note = f"官方公告：每吨{word} {amt} 元{win_suffix}"
        else:
            word = "下调" if flavor == "down" else "上调"
            planner_note = f"官方公告：本轮{word}，幅度以公告为准"
    else:
        planner_note = "当前非调价窗口期，暂无调价预测"
    out["planner_title_html"] = planner_title
    out["planner_note"] = _escape(planner_note)

    # ---------- 07 汽车杂志风 ----------
    magazine_issue_label = {
        "down": "油价下调预期特辑",
        "up": "油价上调预期特辑",
        "flat": "油价搁浅预期特辑",
        "official": "官方调价公告特辑",
        "neutral": "油价窗口观察特辑",
    }[copy_kind]
    magazine_kicker = {
        "down": "Downward Revision / 调价前瞻",
        "up": "Upward Revision / 调价前瞻",
        "flat": "Flat Outlook / 调价前瞻",
        "official": "Official Notice / 调价公告",
        "neutral": "Window Watch / 窗口观察",
    }[copy_kind]
    magazine_h1_html = {
        "down": 'FUEL <span class="outline">PRICE</span><br>DROP',
        "up": 'FUEL <span class="outline">PRICE</span><br>RISE',
        "flat": 'FUEL <span class="outline">PRICE</span><br>HOLD',
        "official": 'FUEL <span class="outline">PRICE</span><br>NOTICE',
        "neutral": 'FUEL <span class="outline">PRICE</span><br>WATCH',
    }[copy_kind]
    if copy_kind in ("down", "up"):
        word = "下调" if copy_kind == "down" else "上调"
        magazine_zh_html = (
            f"预计每吨{word}约 <em>{amt_esc} 元</em>"
            if amt
            else f"预计每吨{word}，幅度<em>待定</em>"
        )
    elif copy_kind == "flat":
        magazine_zh_html = "本轮预计搁浅，<em>不作调整</em>"
    elif copy_kind == "official":
        if flavor == "flat":
            magazine_zh_html = "官方公告：本轮<em>不调整</em>"
        else:
            word = "下调" if flavor == "down" else "上调"
            magazine_zh_html = (
                f"官方公告：每吨{word} <em>{amt_esc} 元</em>"
                if amt
                else f"官方公告：每吨{word} <em>待定</em>"
            )
    else:
        magazine_zh_html = "当前非调价窗口，<em>暂无预测</em>"
    magazine_metric1_label = {
        "down": "预计下调幅度",
        "up": "预计上调幅度",
        "flat": "预计调整幅度",
        "official": "官方调整幅度",
        "neutral": "调价预测幅度",
    }[copy_kind]
    if days_num:
        magazine_metric2_html = (
            f"{days_num_esc} <span>天</span><br><span>{win_short}</span>"
        )
    else:
        magazine_metric2_html = f"待定<br><span>{win_short}</span>"
    magazine_advice_html = (
        f"<b>{_escape(advice_headline)}：</b>{advice_body_esc}"
        + (f" <b>{saving_summary_esc}</b>。" if advice_saving_summary_text else "")
    )
    out["magazine_issue_label"] = _escape(magazine_issue_label)
    out["magazine_kicker"] = _escape(magazine_kicker)
    out["magazine_h1_html"] = magazine_h1_html
    out["magazine_zh_html"] = magazine_zh_html
    out["magazine_metric1_label"] = _escape(magazine_metric1_label)
    out["magazine_metric2_html"] = magazine_metric2_html
    out["magazine_advice_html"] = magazine_advice_html
    out["magazine_count_days"] = _escape(f"T-{days_num}D" if days_num else "T--")
    out["magazine_count_window"] = _escape(window_texts["window_dot"])

    # ---------- 08 民生提醒风 ----------
    livelihood_title_word = {
        "down": "预计下调",
        "up": "预计上调",
        "flat": "或迎搁浅",
        "official": "调价已公布",
        "neutral": "调整待定",
    }[copy_kind]
    livelihood_h1_main = f"{province_display}油价{livelihood_title_word}"
    if copy_kind == "official":
        livelihood_h1_sub = {
            "down": "已下调，现在加油更划算",
            "up": "已上调，按需加油即可",
            "flat": "本次不调整，按需加油即可",
        }[flavor]
    else:
        livelihood_h1_sub = {
            "down": "加油安排可以再等等",
            "up": "用车加油可以提前安排",
            "flat": "按需加油不必赶点",
            "neutral": "按需加油即可",
        }[copy_kind]
    livelihood_now_sub = {
        "down": "预测下调中",
        "up": "预测上调中",
        "flat": "预计搁浅中",
        "official": "官方已公布",
        "neutral": "等待窗口",
    }[copy_kind]
    livelihood_forecast_lab = {
        "down": "预计每吨下调",
        "up": "预计每吨上调",
        "flat": "预计每吨调整",
        "official": "官方每吨调整",
        "neutral": "预计调整幅度",
    }[copy_kind]
    livelihood_forecast_num_html = (
        f"≈{_escape(per_ton_val)}<small> 元/吨</small>"
        if per_ton_val
        else "--<small> 元/吨</small>"
    )
    livelihood_arrow = _FLAVOR_ARROWS.get(flavor, "·")
    livelihood_badge_word = {
        "down": "下跌预期",
        "up": "上涨预期",
        "flat": "搁浅预期",
        "official": "官方公告",
        "neutral": "等待窗口",
    }[copy_kind]
    out["livelihood_h1_main"] = livelihood_h1_main
    out["livelihood_h1_sub"] = _escape(livelihood_h1_sub)
    out["livelihood_now_sub"] = _escape(livelihood_now_sub)
    out["livelihood_future_sub"] = _escape(
        f"还有{days_plain}" if days_num else "窗口待定"
    )
    out["livelihood_forecast_lab"] = _escape(livelihood_forecast_lab)
    out["livelihood_forecast_num_html"] = livelihood_forecast_num_html
    out["livelihood_badge_text"] = _escape(
        f"{livelihood_arrow} {livelihood_badge_word}"
    )
    out["livelihood_hour_label"] = "24时窗口" if window else "窗口待定"

    # ---------- 09 通勤插画风格 ----------
    commute_titles = {
        "down": '下班先别急着<br><span class="green">绕去加油站</span>',
        "up": '下班顺路加满<br><span class="hot">趁调价前加油</span>',
        "flat": '不用特意赶点<br><span class="green">按需加油就好</span>',
        "neutral": '油价窗口未到<br><span class="green">按需加油就行</span>',
    }
    if copy_kind == "official":
        commute_title = {
            "down": '官方已下调<br><span class="green">现在加更划算</span>',
            "up": '官方已上调<br><span class="hot">按需加油就好</span>',
            "flat": '官方不调整<br><span class="green">按需加油就好</span>',
        }[flavor]
    else:
        commute_title = commute_titles[copy_kind]
    if copy_kind in ("down", "up"):
        word = "下调" if copy_kind == "down" else "上调"
        per_ton_part = f"每吨约 {amt} 元" if amt else "每吨幅度待定"
        commute_sub = f"预计{win_ref}{word}，{per_ton_part}；{days_clause}。"
    elif copy_kind == "flat":
        commute_sub = f"预计{win_ref}搁浅，本轮不调整；{days_clause}。"
    elif copy_kind == "official":
        if flavor == "flat":
            commute_sub = "官方公告：本轮不调整，按日常需求加油即可。"
        else:
            word = "下调" if flavor == "down" else "上调"
            commute_sub = (
                f"官方公告：每吨{word}约 {amt} 元。"
                if amt
                else f"官方公告：每吨{word}，幅度以公告为准。"
            )
    else:
        commute_sub = "当前非调价窗口期，暂无调价预测。"
    out["commute_title_html"] = commute_title
    out["commute_sub"] = _escape(commute_sub)
    out["commute_window_text"] = window_texts["window_dot"]

    # ---------- 10 国潮水墨风 ----------
    ink_kicker_word = (
        "调价公告"
        if copy_kind == "official"
        else ("窗口观察" if copy_kind == "neutral" else "调价预期")
    )
    if copy_kind == "official":
        ink_h1_html = {
            "down": '官方公告<span class="green">已下调</span>',
            "up": '官方公告<span class="red">已上调</span>',
            "flat": '官方公告<span class="amber">不调整</span>',
        }.get(flavor, '官方公告<span class="amber">不调整</span>')
    else:
        ink_h1_html = {
            "down": '油价有望<span class="green">下行</span>',
            "up": '油价或将<span class="red">上行</span>',
            "flat": '本轮油价<span class="amber">搁浅</span>',
            "neutral": '油价走势<span class="muted">待定</span>',
        }[copy_kind]
    ink_days_clause = (
        f"距调价窗口尚有 {days_num} 日" if days_num else "调价窗口待定"
    )
    if copy_kind in ("down", "up"):
        word = "下调" if copy_kind == "down" else "上调"
        ink_sub = (
            f"预计每吨{word}约 {amt} 元，{ink_days_clause}"
            if amt
            else f"预计每吨{word}，幅度待定，{ink_days_clause}"
        )
    elif copy_kind == "flat":
        ink_sub = f"本轮预计搁浅，{ink_days_clause}"
    elif copy_kind == "official":
        if flavor == "flat":
            ink_sub = "官方公告：本轮不调整，按需加油即可"
        else:
            word = "下调" if flavor == "down" else "上调"
            ink_sub = (
                f"官方公告：每吨{word}约 {amt} 元"
                if amt
                else f"官方公告：每吨{word}，幅度以公告为准"
            )
    else:
        ink_sub = "当前非调价窗口期，暂无调价预测"
    out["ink_brand"] = f"{province_display}油价观察"
    out["ink_kicker"] = _escape(f"{date_texts['date_cn']} · {ink_kicker_word}")
    out["ink_h1_html"] = ink_h1_html
    out["ink_sub"] = _escape(ink_sub)
    out["ink_ton_arrow"] = _FLAVOR_ARROWS.get(flavor, "·")
    out["ink_window_text"] = window_texts["window_cn_spaced"]
    return out


def _read_custom_template(path: Any) -> str:
    """按路径读取自定义模板文件内容；失败返回空串。"""
    target = str(path or "").strip()
    if not target:
        return ""
    try:
        with open(target, "r", encoding="utf-8") as handle:
            return handle.read()
    except Exception:
        return ""


def _file_digest(path: Any) -> str:
    """读取文件内容摘要（用于自定义模板缓存文件名）。"""
    try:
        with open(str(path or ""), "rb") as handle:
            return hashlib.md5(handle.read()).hexdigest()[:8]
    except Exception:
        return ""


def resolve_custom_style(style_name: Any, data_dir: Any) -> dict[str, Any] | None:
    """按名称解析 data_dir（provider 专属目录）下的自定义模板；无则返回 None。"""
    base = str(data_dir or "").strip()
    text = str(style_name or "").strip()
    if not base or not text:
        return None
    try:
        if poster.resolve_poster_style_key_strict(text):
            return None
        from . import custom_styles

        style = custom_styles.get_style(base, text)
    except Exception:
        return None
    if not style:
        return None
    path = str(style.get("path") or "").strip()
    try:
        if not path or not os.path.isfile(path) or os.path.getsize(path) <= 0:
            return None
    except OSError:
        return None
    try:
        width = int(style.get("width"))
        height = int(style.get("height"))
    except (TypeError, ValueError):
        width, height = CANVAS_W, CANVAS_H
    if width <= 0 or height <= 0:
        width, height = CANVAS_W, CANVAS_H
    return {
        "name": str(style.get("name") or text),
        "key": str(style.get("key") or ""),
        "path": path,
        "width": width,
        "height": height,
        "source_filename": str(style.get("source_filename") or ""),
        "created_at": str(style.get("created_at") or ""),
        "updated_at": str(style.get("updated_at") or ""),
    }


def _common_replacements(
    data_dict: dict[str, Any],
    *,
    style_key: str,
    background_path: str = "",
    date_str: str = "",
) -> dict[str, str]:
    """共享占位符上下文（内置模板与自定义模板通用；含旧 5 rows_html 与建议区）。"""
    province = str(data_dict.get("province") or "").strip()
    day_text = poster._normalize_day(date_str or data_dict.get("date"))
    mmdd = _month_day(day_text)
    subtitle = (
        f"{province or '全国'}油价（{mmdd}）" if mmdd else f"{province or '全国'}油价"
    )

    rows = poster._normalize_rows(data_dict)
    show_forecast = data_dict.get("show_forecast") is not False
    rows_html = _build_rows_html(rows, show_forecast)

    trend_kind, trend_label, trend_arrow = resolve_trend(rows, show_forecast)
    history = normalize_history(data_dict)
    trend_svg = build_trend_svg(history, trend_kind)

    forecast_text = str(data_dict.get("forecast_text") or "").strip()
    if not forecast_text:
        forecast_text = _DEFAULT_FORECAST_TEXT

    countdown = resolve_countdown(data_dict)

    bg_style = ""
    bg_class = "no-bg"
    data_uri = _background_data_uri(background_path)
    if data_uri:
        bg_style = f"background-image:url({data_uri})"
        bg_class = "has-bg"

    extended = _extended_replacements(
        style_key,
        data_dict,
        rows,
        show_forecast,
        countdown,
        trend_kind,
        day_text,
        province,
    )
    replacements = {
        "style_key": style_key,
        "bg_class": bg_class,
        "bg_layer_style": _escape(bg_style),
        "row_count": str(len(rows)),
        "title": _escape(_TITLE_TEXT),
        "province": _escape(province),
        "subtitle": _escape(subtitle),
        "trend_kind": trend_kind,
        "trend_label": _escape(trend_label),
        "trend_arrow": trend_arrow,
        "trend_svg": trend_svg,
        "rows_html": rows_html,
        "forecast_text": _escape(forecast_text),
        "forecast_class": f"fc-{trend_kind}",
        "cd_line1": _escape(countdown["line1"]),
        "cd_line2": _escape(countdown["line2"]),
        "cd_days": _escape(countdown["days"]),
        "cd_unit": _escape(countdown["unit"]),
        "cd_has_days": countdown["has_days"],
        "cd_bar_pct": _countdown_bar_pct(countdown["days"]),
        "advice_class": extended.get("advice_class", "no-advice"),
        "bolt_svg": BOLT_SVG,
        "calendar_svg": CALENDAR_SVG,
    }
    replacements.update(extended)
    return replacements


def build_custom_poster_html(
    template_html: str,
    data: dict,
    *,
    style_key: str = "",
    style_name: str = "",
    date_str: str = "",
) -> str:
    """用用户自定义模板 + 通用上下文构建完整 HTML（纯函数，不使用 AI 背景）。"""
    data_dict = data if isinstance(data, dict) else {}
    template = template_html if isinstance(template_html, str) else ""
    key = str(style_key or "").strip() or "custom_template"
    replacements = _common_replacements(
        data_dict,
        style_key=key,
        background_path="",
        date_str=date_str,
    )
    return _PLACEHOLDER_RE.sub(
        lambda match: replacements.get(match.group(1), match.group(0)), template
    )


def build_poster_html(
    data: dict,
    *,
    background_path: str = "",
    style_name: str = "",
    date_str: str = "",
    data_dir: str = "",
) -> str:
    """把油价海报数据构建为完整 HTML（纯函数，无 IO 依赖除模板/背景读取）。

    内置风格走内置模板；非内置风格且 data_dir 下存在同名自定义模板时走
    自定义模板（忽略 AI 背景）；否则回退内置 red_promo。
    """
    data_dict = data if isinstance(data, dict) else {}
    builtin_key = poster.resolve_poster_style_key_strict(style_name)
    custom_style = None
    if not builtin_key and data_dir:
        custom_style = resolve_custom_style(style_name, data_dir)
    if custom_style is not None:
        template_text = _read_custom_template(custom_style.get("path"))
        if template_text:
            return build_custom_poster_html(
                template_text,
                data_dict,
                style_key=str(custom_style.get("key") or ""),
                style_name=style_name,
                date_str=date_str,
            )
    if builtin_key and builtin_key in _TEMPLATE_FILES:
        palette_key = builtin_key
    else:
        palette_key = poster.resolve_poster_style_key(style_name)
        if palette_key not in _TEMPLATE_FILES:
            palette_key = "red_promo"

    template = _template_for(palette_key)
    replacements = _common_replacements(
        data_dict,
        style_key=palette_key,
        background_path=background_path,
        date_str=date_str,
    )
    return _PLACEHOLDER_RE.sub(
        lambda match: replacements.get(match.group(1), match.group(0)), template
    )


def _poster_html_filename(
    data: dict[str, Any],
    style_key: str,
    background_path: str,
    day_text: str,
    province: str,
    *,
    size: tuple[int, int] | None = None,
    template_digest: str | None = None,
) -> str:
    bg_sig = "fallback"
    if background_path:
        try:
            stat = os.stat(background_path)
            mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1000000))
            bg_sig = f"{os.path.abspath(background_path)}:{stat.st_size}:{mtime_ns}"
        except Exception:
            bg_sig = "fallback"
    resolved_size = (
        tuple(size) if size else TEMPLATE_SIZES.get(style_key, (CANVAS_W, CANVAS_H))
    )
    tpl_digest = (
        template_digest
        if template_digest is not None
        else _template_digest(style_key)
    )
    payload = {
        "data": data,
        "style": style_key,
        "size": list(resolved_size),
        "bg": bg_sig,
        "tpl": tpl_digest,
    }
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        encoded = str(payload)
    digest = hashlib.md5(encoded.encode("utf-8", errors="ignore")).hexdigest()[:8]
    day = poster._safe_name(day_text, "day")
    prov = poster._safe_name(province, "province")
    return f"poster_html_{day}_{prov}_{digest}.png"


async def render_poster_html(
    data: Any,
    *,
    background_path: Any = None,
    out_dir: str = "",
    style_name: str = "",
    date_str: str = "",
    data_dir: str = "",
) -> str | None:
    """渲染油价 HTML 海报 PNG，返回文件路径；失败/缺 Chromium 返回 None。

    - 内置风格：走内置模板与 TEMPLATE_SIZES；
    - 自定义风格（非内置且 data_dir 下存在同名模板）：走自定义模板按
      index 中的 width/height 渲染，忽略 background_path（不使用 AI 背景）；
    - 未知且无自定义模板：回退内置 red_promo。
    """
    try:
        data_dict = data if isinstance(data, dict) else {}
        builtin_key = poster.resolve_poster_style_key_strict(style_name)
        custom_style = None
        if not builtin_key and data_dir:
            custom_style = resolve_custom_style(style_name, data_dir)

        province = str(data_dict.get("province") or "").strip()
        day_text = poster._normalize_day(date_str or data_dict.get("date"))

        template_text = ""
        use_custom = False
        if custom_style is not None:
            template_path = custom_style.get("path")
            template_text = _read_custom_template(template_path)
            if template_text:
                use_custom = True
                style_key = (
                    str(custom_style.get("key") or "").strip() or "custom_template"
                )
                width = int(custom_style.get("width") or CANVAS_W)
                height = int(custom_style.get("height") or CANVAS_H)
                template_digest = _file_digest(template_path)
                bg_path = ""
            else:
                custom_style = None
        if not use_custom:
            if builtin_key and builtin_key in _TEMPLATE_FILES:
                style_key = builtin_key
            else:
                style_key = poster.resolve_poster_style_key(style_name)
                if style_key not in _TEMPLATE_FILES:
                    style_key = "red_promo"
            width, height = TEMPLATE_SIZES.get(style_key, (CANVAS_W, CANVAS_H))
            template_digest = _template_digest(style_key)
            bg_path = str(background_path or "").strip()
            if bg_path and (
                not os.path.isfile(bg_path) or os.path.getsize(bg_path) <= 0
            ):
                bg_path = ""

        target_dir = str(out_dir or "").strip() or tempfile.gettempdir()
        os.makedirs(target_dir, exist_ok=True)
        filename = _poster_html_filename(
            data_dict,
            style_key,
            bg_path,
            day_text,
            province,
            size=(width, height),
            template_digest=template_digest,
        )
        path = os.path.join(target_dir, filename)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
        if use_custom:
            html_text = build_custom_poster_html(
                template_text,
                data_dict,
                style_key=style_key,
                style_name=style_name,
                date_str=date_str,
            )
        else:
            html_text = build_poster_html(
                data_dict,
                background_path=bg_path,
                style_name=style_name,
                date_str=date_str,
                data_dir=data_dir,
            )
        ok = await htmlshot.render_html_to_png(
            html_text,
            path,
            width=width,
            height=height,
            data_dir=data_dir,
        )
        if ok and os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
        return None
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] HTML 海报渲染失败: {exc}")
        return None
