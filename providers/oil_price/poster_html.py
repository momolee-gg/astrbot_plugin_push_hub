"""油价 HTML/CSS 模板海报渲染（Chromium 截图）。

- 唯一内置模板 poster_templates/oil_board.html（750 宽手机竖屏适配、高度随内容自适应）：
  Python 侧把各块 HTML 预渲染成 {{占位符}}（无脚本、无 emoji、无外链图片）；
- 内置模板用 build_board_replacements 构建占位符；用户上传的自定义模板继续用
  _common_replacements（{{rows_html}} 等旧占位符保持可用）；
- 纯函数 build_poster_html 负责数据 → 完整 HTML（可在无 Playwright 环境单测）；
- render_poster_html 负责落盘缓存与调用公共 PosterKit.render_poster_html 截图
  （内置风格走 full_page 自适应高度）；
- 缺 Playwright / Chromium、启动或截图失败/超时一律返回 None，由调用方回退纯文字。
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import os
import re
from datetime import timedelta
from typing import Any

from ...hub.poster import template as poster_template
from . import content, poster
from .params import LITER_COEFFICIENTS, POSTER_HISTORY_LIMIT

CANVAS_W = 1080
CANVAS_H = 1440

_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poster_templates")

_TEMPLATE_FILES: dict[str, str] = {
    "oil_board": "oil_board.html",
}

# 内置模板渲染视口：750 宽 × 750 基准高（截图按内容实际高度 full_page 截取）
TEMPLATE_SIZES: dict[str, tuple[int, int]] = {
    "oil_board": poster.style_size("oil_board"),
}

_CN_DIGITS: tuple[str, ...] = (
    "零",
    "一",
    "二",
    "三",
    "四",
    "五",
    "六",
    "七",
    "八",
    "九",
    "十",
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

_DEFAULT_FORECAST_TEXT = content.DEFAULT_FORECAST_TEXT
_EMPTY_ROWS_TEXT = content.EMPTY_ROWS_TEXT
_TITLE_TEXT = "调价提醒"
_MAX_HISTORY_POINTS = POSTER_HISTORY_LIMIT

# 倒计时进度条：调价周期近似 10 个工作日（params.CYCLE_WORKDAYS）≈ 14 个自然日；
# 仅按周一至周五估算、不扣法定节假日与调休，属已知近似口径（不改行为）。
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


def _kit():
    """油价海报公共 Kit（懒加载，避免模块导入期循环）。"""
    from .poster_kit import get_poster_kit

    return get_poster_kit()


def _read_text(path: str) -> str:
    return poster_template.read_template_text(path)


def _template_path(palette_key: str) -> str:
    return _kit().templates.path(palette_key)


def _template_for(palette_key: str) -> str:
    return _kit().read_template(palette_key)


def _template_digest(palette_key: str) -> str:
    return _kit().template_digest(palette_key)


def _escape(value: Any) -> str:
    return html_lib.escape(str(value if value is not None else ""), quote=True)


def _month_day(day_text: str) -> str:
    day = poster._parse_day(day_text)
    if day is None:
        return ""
    return f"{day.month:02d}-{day.day:02d}"


def normalize_history(data: dict[str, Any] | None) -> list[tuple[str, float]]:
    """规范化 data['history'] 为 [(date, price), ...]（最近最多 14 个有效点）。

    解析规则复用 content.normalize_history_series（单一实现）。
    """
    raw = (data or {}).get("history") if isinstance(data, dict) else None
    return content.normalize_history_series(raw, _MAX_HISTORY_POINTS)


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
    common = '<svg class="trend-svg" viewBox="0 0 300 90" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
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
            badge_html = f'<div class="badge badge-{kind}">{_escape(badge_text)}</div>'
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
    """规范化倒计时字段：直接复用 content.normalize_countdown（与 Pillow 海报同口径）。"""
    return content.normalize_countdown(data)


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

    # 先算出整数天数：countdown.days 优先（避免 days=0 被 falsy 吃掉），
    # 为空时再用 prediction.days_to_window 回填（范围 0..99）。
    days_int: int | None = None
    raw_days = countdown.get("days")
    if raw_days is not None and not isinstance(raw_days, bool):
        try:
            days_int = int(raw_days)
        except (TypeError, ValueError):
            days_int = None
    if days_int is None and has_pred:
        days_to_window = prediction.get("days_to_window")
        if (
            isinstance(days_to_window, (int, float))
            and not isinstance(days_to_window, bool)
            and 0 <= int(days_to_window) <= 99
        ):
            days_int = int(days_to_window)
    is_today = days_int == 0
    if is_today:
        days_num = ""
        days_text = "今天 24 时"
        days_plain = "今天24时"
        days_clause = "今天 24 时调价"
    else:
        days_num = str(days_int) if days_int is not None else ""
        days_text = f"{days_num} 天" if days_num else "待定"
        days_plain = f"{days_num}天" if days_num else "待定"
        days_clause = f"距调价窗口还有 {days_num} 天" if days_num else "调价窗口时间待定"

    fuel_order = [str(r.get("fuel")) for r in rows if str(r.get("fuel") or "")]
    labels_map = {
        str(r.get("fuel")): str(r.get("label")) for r in rows if str(r.get("fuel") or "")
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
        "days_prefix": _escape("调价窗口就在" if is_today else "距离调价窗口还有"),
        "advice_headline": _escape(advice_headline),
        "advice_body": advice_body_esc,
        "advice_body_html": advice_body_html,
        "advice_hint": _escape(advice_hint),
        "advice_tags_html": tags_html,
        "advice_savings_html": savings_html,
        "advice_saving_summary": saving_summary_esc,
        "advice_class": "has-advice" if advice else "no-advice",
    }
    out.update(date_texts)
    out.update(window_texts)

    return out


# ======================== 内置模板 oil_board 占位符构建器 ========================
# 模板里的每个占位符都必须始终提供（没有内容给空串），模板自身没有条件 / 循环。

_BOARD_KINDS: tuple[str, ...] = ("daily", "announce", "window", "trend")

_BOARD_TAGS: dict[str, str] = {
    "daily": "常规播报",
    "announce": "调价公告",
    "window": "主动查询",
    "trend": "月度走势",
}

_BOARD_TIER_LABELS: dict[str, str] = dict(
    getattr(
        content,
        "TIER_LABELS",
        {
            "official": "官方公告",
            "range": "区间预测",
            "direction": "方向预测",
            "countdown": "仅倒计时",
        },
    )
)

_BOARD_DIRECTIONS: tuple[str, ...] = ("down", "up", "flat")
_BOARD_ARROWS: dict[str, str] = {"down": "↓", "up": "↑"}
_BOARD_WORDS: dict[str, str] = {"down": "下调", "up": "上调"}
_BOARD_ROW_WORDS: dict[str, str] = {"down": "降", "up": "涨"}

_BOARD_PLAIN_ADVICE = "按需加油即可"
_EMPTY_TREND_TEXT = "暂无历史价格数据"
_BOARD_GLOW_MIN = 0.25
_BOARD_GLOW_MAX = 0.95
_DELTA_RE = re.compile(r"\d+(?:\.\d+)?(?:\s*[~～–—-]\s*\d+(?:\.\d+)?)?")
_WINDOW_MD_RE = re.compile(r"(\d{1,2})月(\d{1,2})日")


def _board_num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _board_num_text(value: Any) -> str:
    number = _board_num(value)
    if number is not None:
        return f"{number:.2f}"
    return str(value if value is not None else "").strip()


def _board_tier(prediction: dict[str, Any]) -> str:
    tier = str(prediction.get("tier") or "").strip().lower()
    return tier if tier in ("official", "range", "direction", "countdown") else ""


def _board_direction(prediction: dict[str, Any]) -> str:
    direction = str(prediction.get("direction") or "").strip().lower()
    return direction if direction in _BOARD_DIRECTIONS else ""


def _board_has_prediction(prediction: dict[str, Any], kind: str) -> bool:
    """是否有可用预测 / 公告（无预测 → 结论块整块不出现）。"""
    tier = _board_tier(prediction)
    direction = _board_direction(prediction)
    if not direction or tier not in ("official", "range", "direction"):
        return False
    if tier == "official" or kind == "announce":
        return True
    return bool(prediction.get("in_window"))


def _board_per_ton_text(prediction: dict[str, Any]) -> str:
    """每吨幅度文案：区间「240–270」/ 单值「300」/ 无幅度返回空串。"""
    low_raw = _board_num(prediction.get("per_ton_min"))
    high_raw = _board_num(prediction.get("per_ton_max"))
    if low_raw is not None and high_raw is not None:
        low, high = sorted((abs(low_raw), abs(high_raw)))
        if abs(low - high) < 1e-9:
            return _fmt_amount(low)
        return f"{_fmt_amount(low)}–{_fmt_amount(high)}"
    single = _board_num(prediction.get("per_ton"))
    if single is not None:
        return _fmt_amount(abs(single))
    return ""


def _board_window_day(
    data: dict[str, Any], prediction: dict[str, Any], today: Any
) -> Any:
    """调价窗口日：优先 prediction.window_date，其次倒计时文案里的「M月D日」。"""
    day = poster._parse_day(prediction.get("window_date"))
    if day is not None:
        return day
    countdown = data.get("countdown")
    text = str((countdown or {}).get("text_main") or "") if isinstance(countdown, dict) else ""
    match = _WINDOW_MD_RE.search(text)
    if not match:
        return None
    month, day_num = int(match.group(1)), int(match.group(2))
    year = getattr(today, "year", None)
    if year is None:
        return None
    try:
        return poster._parse_day(f"{int(year):04d}-{month:02d}-{day_num:02d}")
    except (TypeError, ValueError):
        return None


def _board_effective_text(window_day: Any) -> str:
    """官方公告生效日（窗口日次日）。"""
    if window_day is None:
        return ""
    effective = window_day + timedelta(days=1)
    return f"{effective.month}月{effective.day}日"


def _board_arrow_svg(kind: str, dashed: bool = False) -> str:
    """结论箭头：down / up 实线；dashed=幅度待定；flat=横杠（搁浅）。"""
    dash = ' stroke-dasharray="9 10"' if dashed else ""
    if kind == "flat":
        return (
            '<svg class="arw" viewBox="0 0 60 60" aria-hidden="true">'
            '<line x1="10" y1="30" x2="50" y2="30" stroke="currentColor" '
            'stroke-width="9" stroke-linecap="round"/></svg>'
        )
    up = kind == "up"
    y1, y2 = (50, 14) if up else (12, 52)
    head = "M16 28 L30 12 L44 28" if up else "M16 36 L30 52 L44 36"
    return (
        '<svg class="arw" viewBox="0 0 60 60" aria-hidden="true">'
        f'<line x1="30" y1="{y1}" x2="30" y2="{y2}" stroke="currentColor" '
        f'stroke-width="9" stroke-linecap="round"{dash}/>'
        f'<path d="{head}" fill="none" stroke="currentColor" stroke-width="9" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )


# 图标集：全部内联 SVG（24×24，线性 2.4；solid 版用当前色填充）
_BOARD_ICONS: dict[str, str] = {
    "pin": '<path d="M12 21.5s7-6.2 7-11.2a7 7 0 0 0-14 0c0 5 7 11.2 7 11.2z"/><circle cx="12" cy="10.3" r="2.6"/>',
    "drop": '<path d="M12 2.5c3.6 4.3 6.5 8.2 6.5 11.9a6.5 6.5 0 0 1-13 0C5.5 10.7 8.4 6.8 12 2.5z"/>',
    "pump": '<rect x="4" y="3.5" width="8.5" height="17" rx="1.5"/><path d="M6.8 7.5h3.4"/><path d="M12.5 10h2a2.5 2.5 0 0 1 2.5 2.5v4a1.75 1.75 0 0 0 3.5 0V8.5L18 6"/>',
    "cal": '<rect x="3.5" y="5" width="17" height="15.5" rx="2"/><path d="M3.5 10h17"/><path d="M8 3v4M16 3v4"/>',
    "clock": '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    "mega": '<path d="M3.5 10v4A1.5 1.5 0 0 0 5 15.5h2L14 20V4L7 8.5H5A1.5 1.5 0 0 0 3.5 10z"/><path d="M17.5 9a4 4 0 0 1 0 6"/>',
    "trend": '<path d="M3.5 16.5l5-5 4 3.5 8-9"/><path d="M15.5 6h5v5"/>',
}

# 插画剪影：加油机 / 油桶 / 车辆，单色，只做背景装饰
_BOARD_ART: dict[str, str] = {
    "pump": (
        '<rect x="26" y="10" width="68" height="16" rx="5"/>'
        '<path fill-rule="evenodd" d="M22 26h76a6 6 0 0 1 6 6v158H16V32a6 6 0 0 1 6-6z M34 48h52v38H34z"/>'
        '<rect x="8" y="190" width="104" height="18" rx="6"/>'
        '<path d="M104 62c20 0 24 16 24 32v46" fill="none" stroke="currentColor" stroke-width="11" stroke-linecap="round"/>'
        '<rect x="118" y="132" width="22" height="44" rx="8"/>'
    ),
    "drum": (
        '<rect x="10" y="8" width="100" height="18" rx="6"/>'
        '<path fill-rule="evenodd" d="M18 26h84a10 10 0 0 1 10 10v108a10 10 0 0 1-10 10H18a10 10 0 0 1-10-10V36a10 10 0 0 1 10-10z M16 56h88v9H16z M16 98h88v9H16z"/>'
        '<rect x="10" y="148" width="100" height="16" rx="6"/>'
    ),
    "car": (
        '<path fill-rule="evenodd" d="M8 70V56c0-9 7-16 16-16h16L56 22c4-5 10-7 16-7h42c9 0 17 4 21 11l11 14h22c10 0 18 8 18 18v12z M64 30h48c4 0 8 2 10 6l2 4H60z"/>'
        '<path fill-rule="evenodd" d="M40 70a18 18 0 1 1 36 0a18 18 0 1 1-36 0z M50 70a8 8 0 1 0 16 0a8 8 0 1 0-16 0z"/>'
        '<path fill-rule="evenodd" d="M138 70a18 18 0 1 1 36 0a18 18 0 1 1-36 0z M148 70a8 8 0 1 0 16 0a8 8 0 1 0-16 0z"/>'
    ),
}


def _board_ic(name: str, solid: bool = False) -> str:
    body = _BOARD_ICONS.get(name, "")
    cls = "ic solid" if solid else "ic"
    return f'<svg class="{cls}" viewBox="0 0 24 24" aria-hidden="true">{body}</svg>'


def _board_art(name: str, cls: str, view_box: str) -> str:
    body = _BOARD_ART.get(name, "")
    return f'<svg class="art {cls}" viewBox="{view_box}" aria-hidden="true">{body}</svg>'


def _board_title_icon(kind: str) -> str:
    if kind == "window":
        return _board_ic("clock")
    if kind == "trend":
        return _board_ic("trend")
    return _board_ic("pin", True)


def _board_burst_html(
    kind: str,
    hero: dict[str, Any] | None,
    *,
    window_day: Any,
    window_days: int | None,
    trend: dict[str, Any],
    trend_diff: str,
    tier_label: str,
    notes: list[dict[str, str]] | None = None,
) -> str:
    """主视觉块（加油机剪影 + 小标签 + 方向箭头 + 结论大字 + 副文 + 补充行 + 爆炸贴）。"""
    cls = "burst win" if kind == "window" else "burst"
    parts: list[str] = [
        f'<section class="{cls}">',
        _board_art("pump", "art-pump", "0 0 150 210"),
    ]
    if kind == "window":
        win_text = (
            f"{window_day.month} 月 {window_day.day} 日"
            if window_day is not None
            else "待定"
        )
        if window_day is None or window_days is None or window_days < 0:
            sub = "暂无窗口日期"
        elif window_days == 0:
            sub = "今天 24 时调价"
        else:
            sub = f"距下次调价窗口还有 {window_days} 天"
        parts.append(f'<div class="lb">{_board_ic("cal")}窗口日期</div>')
        parts.append(f'<div class="hh"><div class="h">{_escape(win_text)}</div></div>')
        parts.append(f'<div class="s">{_escape(sub)}</div>')
        parts.append("</section>")
        return "".join(parts)

    if kind == "trend":
        trend_data = trend if isinstance(trend, dict) and trend else None
        label = str(trend_data.get("year_month") or "").strip() if trend_data else ""
        label = label or "月度走势"
        headline = trend_diff if trend_data and trend_diff else "暂无数据"
        if trend_data:
            fuel_label = str(trend_data.get("fuel_label") or "92 号汽油").strip()
            sub = f"{fuel_label} · 元/升"
        else:
            sub = _EMPTY_TREND_TEXT
        parts.append(f'<div class="lb">{_board_ic("trend")}{_escape(label)}</div>')
        parts.append(f'<div class="hh"><div class="h">{_escape(headline)}</div></div>')
        parts.append(f'<div class="s">{_escape(sub)}</div>')
        parts.append("</section>")
        return "".join(parts)

    if not hero:
        parts.append(f'<div class="lb">{_board_ic("drop", True)}今日油价</div>')
        parts.append('<div class="hh"><div class="h">今日油价</div></div>')
        if window_day is not None and (window_days is None or window_days >= 0):
            sub = (
                f"下次调价窗口 {window_day.month} 月 {window_day.day} 日 24 时"
            )
        else:
            sub = "暂无调价窗口"
        parts.append(f'<div class="s">{_escape(sub)}</div>')
        parts.append("</section>")
        return "".join(parts)

    stamp = str(hero.get("stamp") or "").strip()
    if stamp:
        boom = stamp
    elif kind == "announce":
        boom = "公告"
    else:
        boom = tier_label
    if boom:
        parts.append(
            f'<div class="boom-w"><div class="boom">{_escape(boom)}</div></div>'
        )
    label = str(hero.get("label") or "").strip()
    if label:
        icon = "mega" if kind == "announce" else "trend"
        parts.append(f'<div class="lb">{_board_ic(icon)}{_escape(label)}</div>')
    arrow = str(hero.get("arrow") or "")
    arrow_html = (
        _board_arrow_svg(arrow, bool(hero.get("dashed"))) if arrow else ""
    )
    parts.append(
        f'<div class="hh">{arrow_html}<div class="h">'
        f'{_escape(hero.get("headline"))}</div></div>'
    )
    sub = str(hero.get("sub") or "")
    parts.append(f'<div class="s">{_escape(sub)}</div>')
    norm_sub = sub.replace(" ", "")
    for item in notes or []:
        value = str(item.get("v") or "")
        if not value:
            continue
        token = str(item.get("tok") or "")
        if token:
            if token in norm_sub:
                continue
        elif value in sub:
            continue
        parts.append(
            f'<div class="note">{_escape(item.get("k"))}\u3000{_escape(value)}</div>'
        )
    parts.append("</section>")
    return "".join(parts)


def _board_row_delta(row: dict[str, Any], direction: str) -> str:
    """价目表涨跌列文案：箭头 + 幅度 / 箭头 + 降涨 / 搁浅 / 空。"""
    badge = str(row.get("badge") or "").strip()
    if not badge:
        return ""
    kind = str(row.get("badge_kind") or "").strip().lower()
    row_dir = direction or {"down": "down", "up": "up", "flat": "flat"}.get(kind, "")
    if row_dir == "flat":
        return "搁浅"
    if row_dir not in ("down", "up"):
        return ""
    arrow = _BOARD_ARROWS[row_dir]
    match = _DELTA_RE.search(badge)
    if match:
        return f"{arrow} {re.sub(r'\s+', '', match.group(0))}"
    return f"{arrow} {_BOARD_ROW_WORDS[row_dir]}"


def _board_row_delta_parts(
    row: dict[str, Any], direction: str, tier: str = ""
) -> tuple[str, str]:
    """拆出（方向, 无箭头涨跌文案）。

    公告行带 before / change 时用每升实际变化；常规预测行复用 _board_row_delta；
    只有方向没有幅度（tier=direction）时退化成「降 / 涨」。
    """
    badge = str(row.get("badge") or "").strip()
    kind = str(row.get("badge_kind") or "").strip().lower()
    row_dir = direction or {"down": "down", "up": "up", "flat": "flat"}.get(kind, "")
    if row_dir not in _BOARD_DIRECTIONS:
        row_dir = kind if kind in _BOARD_DIRECTIONS else ""
    if row_dir == "flat":
        return row_dir, "搁浅"
    if not badge:
        if row_dir in ("down", "up") and tier == "direction":
            return row_dir, _BOARD_ROW_WORDS[row_dir]
        return row_dir, ""
    full = _board_row_delta(row, direction)
    if full[:1] in ("↓", "↑"):
        full = full[2:].strip()
    return row_dir, full


def _board_delta_html(row_dir: str, delta_text: str) -> str:
    arrow = _BOARD_ARROWS.get(row_dir, "")
    prefix = f"{arrow} " if arrow else ""
    return f"{prefix}{_escape(delta_text)}"


def _board_row_label(row: dict[str, Any]) -> tuple[str, str]:
    """拆成（油号, 品类）：「92号汽油」→（「92」, 「汽油」）。"""
    fuel = str(row.get("fuel") or "").strip()
    label = str(row.get("label") or "").strip()
    rest = label
    if fuel and label.startswith(fuel):
        rest = label[len(fuel) :]
        if rest.startswith("号"):
            rest = rest[1:]
    return fuel, rest or label


def _board_tags_html(
    rows: list[dict[str, Any]],
    *,
    direction: str,
    tier: str,
    show_delta: bool = True,
    announce_per_liter: dict[str, float] | None = None,
    announce_note: str = "",
) -> str:
    """四个促销价签（价签就是价目表）+ 图例；无价格时给虚线占位块。

    价签只用「现价」与「每升幅度」，**不读 ShowAPI 的 before / change**——那两个字段是
    上一次调价的数据，和本次公告 / 本次预测都无关（公告在生效前一天触发，常规播报也会
    拿到它们）。公告场景的每升幅度由官方每吨幅度折算，见 _board_announce_per_liter。
    """
    if not rows:
        return f'<div class="empty">{_escape(_EMPTY_ROWS_TEXT)}</div>'
    announce_mode = announce_per_liter is not None
    entries: list[tuple[str, str, str, str, str]] = []
    any_delta = False
    has_amount = False
    for row in rows:
        fuel, rest = _board_row_label(row)
        price = _board_num(row.get("price"))
        price_text = str(row.get("price_text") or "").strip()
        if not price_text:
            price_text = f"{price:.2f}" if price is not None else "--"
        if announce_mode:
            amount = (announce_per_liter or {}).get(fuel)
            row_dir = direction if direction in ("down", "up") else ""
            delta_text = f"{amount:.2f}" if amount is not None else ""
        else:
            row_dir, delta_text = _board_row_delta_parts(row, direction, tier)
        if not show_delta:
            delta_text = ""
        if delta_text:
            any_delta = True
            if re.search(r"\d", delta_text):
                has_amount = True
        delta_html = _board_delta_html(row_dir, delta_text) if delta_text else ""
        entries.append((fuel, rest, price_text, delta_text, delta_html))
    parts: list[str] = ['<section class="tags">']
    for fuel, rest, price_text, delta_text, delta_html in entries:
        if delta_text:
            value = delta_html
            value_cls = ""
            unit_html = f"元/升 · 现价 {_escape(price_text)}"
        else:
            value = _escape(price_text)
            value_cls = " ink"
            unit_html = "元/升"
        parts.append(
            f'<div class="tg"><div class="no">{_board_ic("drop", True)}'
            f'{_escape(fuel)} 号{_escape(rest)}</div>'
            f'<div class="v{value_cls}">{value}</div>'
            f'<div class="u">{unit_html}</div></div>'
        )
    parts.append("</section>")
    if announce_mode:
        legend = "公告幅度（元/升）" if has_amount else "单位：元/升"
        if announce_note:
            # 生效说明只放图例一行，不在四个价签里各重复一遍
            legend = f"{legend} · {announce_note}"
    else:
        legend = _board_legend(any_delta, has_amount, direction, tier)
    parts.append(f'<div class="leg">{_escape(legend)}</div>')
    return "".join(parts)


def _board_legend(
    any_delta: bool, has_amount: bool, direction: str, tier: str
) -> str:
    if not any_delta:
        return "单位：元/升"
    official = tier == "official"
    if direction == "flat":
        return "公告搁浅（元/升）" if official else "预计搁浅（元/升）"
    if direction not in ("down", "up"):
        return "单位：元/升"
    if has_amount:
        word = "降幅" if direction == "down" else "涨幅"
        return f"{'公告' if official else '预测'}{word}（元/升）"
    return f"预测方向 {_BOARD_ARROWS[direction]}{_BOARD_ROW_WORDS[direction]}（元/升）"


def _board_advice_html(advice: Any, *, kind: str, direction: str) -> str:
    """加油建议块：有结构化建议按建议渲染，否则常规播报给「按需加油即可」。"""
    text = ""
    saving = ""
    if isinstance(advice, dict) and advice:
        advice_kind = str(advice.get("kind") or "")
        window = str(advice.get("window") or "").strip()
        has_window = bool(window) and window != "调价窗口"
        if advice_kind == "down":
            text = (
                f"非急需，等 {window} 调价后再加，油表偏低先适量补油"
                if has_window
                else "非急需，等调价后再加，油表偏低先适量补油"
            )
        elif advice_kind == "up":
            text = (
                f"建议提前加油更划算，可在 {window} 调价前加油"
                if has_window
                else "建议提前加油更划算，可在调价前加油"
            )
        elif advice_kind == "flat":
            text = "预计搁浅，按需加油即可"
        else:
            text = str(advice.get("headline") or "").strip()
        if advice_kind == "down" or (advice_kind == "official" and direction == "down"):
            summary = str(advice.get("saving_summary") or "").strip()
            if summary:
                saving = summary
                prefix = "按 50 升油箱估算，"
                if saving.startswith(prefix):
                    saving = "50升油箱" + saving[len(prefix) :]
                    saving = saving.replace("加满一箱", "加满")
    if not text:
        if kind != "daily":
            return ""
        text = _BOARD_PLAIN_ADVICE
    parts = [
        '<section class="tips">',
        _board_art("drum", "art-drum", "0 0 120 168"),
        f'<div class="lb">{_board_ic("pump")}加油建议</div>'
        f'<div class="tx">{_escape(text)}</div>',
    ]
    if saving:
        parts.append(f'<div class="sv">{_escape(saving)}</div>')
    parts.append("</section>")
    return "".join(parts)


def _board_countdown_html(window_day: Any, days: int | None) -> str:
    """调价窗口牌（日历撕页 + 文案 + 大号数字）；窗口未知或已过整块不出现。"""
    if window_day is None or days is None or days < 0:
        return ""
    today = days == 0
    win_text = f"{window_day.month} 月 {window_day.day} 日"
    if today:
        title = "今天 24 时调价"
        sub_text = win_text
        number_html = "今天<small>24时</small>"
    else:
        title = "距下次调价窗口还有"
        sub_text = f"{win_text} 24 时"
        number_html = f"{days}<small>天</small>"
    return (
        '<section class="count">'
        + _board_art("car", "art-car", "0 0 200 92")
        + '<div class="lf">'
        f'<div class="m">{window_day.month}月</div>'
        f'<div class="d">{window_day.day}</div>'
        '<div class="h">24 时调价</div></div>'
        f'<div class="tx">{_board_ic("cal")}{title}'
        f"<small>{_escape(sub_text)}</small></div>"
        f'<div class="n">{number_html}</div></section>'
    )


def _board_tier_card_html(hero: dict[str, Any] | None) -> str:
    """/调价窗口 的「当前档位」卡（无预测时不渲染副行）。"""
    if isinstance(hero, dict) and hero:
        label = str(hero.get("label") or "当前档位")
        headline = str(hero.get("headline") or "仅倒计时")
        sub = str(hero.get("sub") or "")
        sub_html = f'<div class="sub">{_escape(sub)}</div>'
    else:
        label = "当前档位"
        headline = "仅倒计时"
        sub_html = ""
    return (
        '<section class="tips">'
        f'<div class="lb">{_board_ic("clock")}{_escape(label)}</div>'
        f'<div class="tx">{_escape(headline)}</div>'
        f"{sub_html}</section>"
    )


def _board_trend_svg(
    high: float, low: float, start: float, end: float, texts: dict[str, str]
) -> str:
    pad = (high - low) * 0.45 or 0.1
    y_min, y_max = low - pad, high + pad

    def y_of(value: float) -> float:
        return 132 - (value - y_min) / (y_max - y_min) * 100

    left, right, x1, x2 = 40, 560, 130, 470
    return (
        '<svg viewBox="0 0 600 176" role="img" aria-label="月度走势区间示意">'
        f'<rect x="{left}" y="{y_of(high):.1f}" width="{right - left}" '
        f'height="{(y_of(low) - y_of(high)):.1f}" fill="rgba(var(--tone-rgb),.16)"/>'
        f'<line x1="{left}" y1="{y_of(high):.1f}" x2="{right}" y2="{y_of(high):.1f}" '
        'stroke="#C3CAD6" stroke-dasharray="6 6"/>'
        f'<line x1="{left}" y1="{y_of(low):.1f}" x2="{right}" y2="{y_of(low):.1f}" '
        'stroke="#C3CAD6" stroke-dasharray="6 6"/>'
        f'<text class="tk" x="{left}" y="{(y_of(high) - 8):.1f}">最高 {_escape(texts["high"])}</text>'
        f'<text class="tk" x="{left}" y="{(y_of(low) + 24):.1f}">最低 {_escape(texts["low"])}</text>'
        f'<line x1="{x1}" y1="{y_of(start):.1f}" x2="{x2}" y2="{y_of(end):.1f}" '
        'stroke="var(--tone-deep)" stroke-width="3.5" stroke-linecap="round"/>'
        f'<circle cx="{x1}" cy="{y_of(start):.1f}" r="7" fill="var(--tone-deep)"/>'
        f'<circle cx="{x2}" cy="{y_of(end):.1f}" r="7" fill="var(--tone-deep)"/>'
        f'<text class="tc" x="{x1}" y="{(y_of(start) - 16):.1f}" text-anchor="middle">'
        f'{_escape(texts["start"])}</text>'
        f'<text class="tc" x="{x2}" y="{(y_of(end) - 16):.1f}" text-anchor="middle">'
        f'{_escape(texts["end"])}</text>'
        f'<text class="tv" x="{x1}" y="168" text-anchor="middle">月初</text>'
        f'<text class="tv" x="{x2}" y="168" text-anchor="middle">月末</text>'
        "</svg>"
    )


def _board_trend_diff_text(trend: Any) -> str:
    """走势文案：优先 provider 的 diff_text，其次按数值拼 涨/跌/持平。"""
    if not isinstance(trend, dict) or not trend:
        return ""
    diff = str(trend.get("diff_text") or "").strip()
    if diff:
        return diff
    number = _board_num(trend.get("diff"))
    if number is None:
        return str(trend.get("diff") or "").strip()
    if number > 0:
        return f"涨 {abs(number):.2f}"
    if number < 0:
        return f"跌 {abs(number):.2f}"
    return "持平 0.00"


def _board_trend_html(trend: Any) -> str:
    """月度走势块（统计卡 + 区间示意）；无历史数据给虚线占位块。"""
    if not isinstance(trend, dict) or not trend:
        return f'<div class="empty">{_escape(_EMPTY_TREND_TEXT)}</div>'
    high = _board_num(trend.get("high"))
    low = _board_num(trend.get("low"))
    start = _board_num(trend.get("start"))
    end = _board_num(trend.get("end"))
    if high is None or low is None or start is None or end is None:
        return f'<div class="empty">{_escape(_EMPTY_TREND_TEXT)}</div>'
    texts = {
        "high": _board_num_text(trend.get("high")),
        "low": _board_num_text(trend.get("low")),
        "start": _board_num_text(trend.get("start")),
        "end": _board_num_text(trend.get("end")),
    }
    diff = _board_trend_diff_text(trend)
    diff_html = f'<span class="d">（{_escape(diff)}）</span>' if diff else ""
    return (
        '<section class="tr-st">'
        f'<div><div class="k">最高</div><div class="v">{_escape(texts["high"])}</div></div>'
        f'<div><div class="k">最低</div><div class="v">{_escape(texts["low"])}</div></div>'
        "</section>"
        f'<div class="tr-row">月初 <b>{_escape(texts["start"])}</b> → 月末 '
        f'<b>{_escape(texts["end"])}</b>　{diff_html}</div>'
        '<section class="tr-chart">'
        + _board_trend_svg(high, low, start, end, texts)
        + '<div class="tr-ft">92 号汽油 · 元/升</div></section>'
    )


def _board_window_detail(
    tier: str, direction: str, amount: str, effective_text: str
) -> str:
    """/调价窗口 的档位明细行。"""
    if tier == "official":
        if direction == "flat":
            action = "不调整"
        else:
            action = f"每吨{_BOARD_WORDS[direction]} {amount or '待定'} 元"
        if effective_text:
            action += f"（{effective_text}生效）"
        return f"官方公告：{action}"
    if direction == "flat":
        return "预测：搁浅（不作调整）"
    word = _BOARD_WORDS[direction]
    if tier == "range" and amount:
        return f"预测：每吨{word}约 {amount} 元"
    return f"预测：{word}，幅度待定"


def _board_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """价签名支行：复用 poster._normalize_rows，并保留公告的 before / change。"""
    rows = poster._normalize_rows(data)
    raw_fuels = data.get("fuels")
    raw_by_fuel: dict[str, dict[str, Any]] = {}
    if isinstance(raw_fuels, (list, tuple)):
        for item in raw_fuels:
            if not isinstance(item, dict):
                continue
            fuel = str(item.get("fuel") or "").strip()
            if fuel and fuel not in raw_by_fuel:
                raw_by_fuel[fuel] = item
    for row in rows:
        raw = raw_by_fuel.get(str(row.get("fuel") or ""))
        if raw:
            row["before"] = raw.get("before")
            row["change"] = raw.get("change")
    return rows


def _board_announce_notes(
    data: dict[str, Any],
    prediction: dict[str, Any],
    direction: str,
    window_day: Any,
) -> list[dict[str, str]]:
    """公告主视觉的补充行：生效时间 / 汽油 / 柴油每吨幅度（副文已有则跳过）。"""
    official = data.get("official")
    official = official if isinstance(official, dict) else {}
    sign = "↑" if direction == "up" else ("↓" if direction == "down" else "")
    notes: list[dict[str, str]] = []
    effective = poster._parse_day(official.get("effective_date"))
    if effective is None and window_day is not None:
        effective = window_day + timedelta(days=1)
    if effective is not None:
        notes.append(
            {
                "k": "生效时间",
                "v": f"{effective.month}月{effective.day}日 0 时起",
                "tok": f"{effective.month}月{effective.day}日",
            }
        )
    gas = _board_num(official.get("gas_per_ton"))
    if gas is None and direction in ("down", "up"):
        gas = _board_num(prediction.get("per_ton"))
    diesel = _board_num(official.get("diesel_per_ton"))

    def per_ton_note(label: str, value: float | None) -> dict[str, str] | None:
        if value is None:
            return None
        amount = _fmt_amount(abs(value))
        prefix = f"{sign} " if sign else ""
        return {
            "k": label,
            "v": f"{prefix}每吨 {amount} 元",
            "tok": amount,
        }

    for item in (per_ton_note("汽油", gas), per_ton_note("柴油", diesel)):
        if item:
            notes.append(item)
    return notes


def _board_announce_headline(direction: str) -> str:
    if direction == "down":
        return "油价下调"
    if direction == "up":
        return "油价上调"
    if direction == "flat":
        return "本次不调整"
    return "油价调整公告"


def _board_announce_per_liter(
    data: dict[str, Any], prediction: dict[str, Any], direction: str
) -> dict[str, float]:
    """公告每升变化：官方每吨幅度 × 折算系数（汽油用 gas_per_ton，柴油用 diesel_per_ton）。

    官方公告只有每吨幅度，没有零售价，每升变化只能折算。方向跟公告方向，
    **不读 ShowAPI 的 before / change**——那两个字段是上一次调价的数据。
    """
    if direction not in ("down", "up"):
        return {}
    official = data.get("official")
    official = official if isinstance(official, dict) else {}
    gas = _board_num(official.get("gas_per_ton"))
    if gas is None:
        gas = _board_num(prediction.get("per_ton"))
    diesel = _board_num(official.get("diesel_per_ton"))
    out: dict[str, float] = {}
    for fuel, coeff in LITER_COEFFICIENTS.items():
        per_ton = diesel if str(fuel) == "0" else gas
        if per_ton is None:
            continue
        out[str(fuel)] = round(abs(per_ton) * coeff, 2)
    return out


def _board_announce_note(data: dict[str, Any], window_day: Any, today: Any) -> str:
    """公告价签的生效说明：生效日前写「M月D日零时起」，已到生效日写「已生效」。"""
    official = data.get("official")
    official = official if isinstance(official, dict) else {}
    effective = poster._parse_day(official.get("effective_date"))
    if effective is None and window_day is not None:
        effective = window_day + timedelta(days=1)
    if effective is None:
        return ""
    if today is not None and today >= effective:
        return "已生效"
    return f"{effective.month}月{effective.day}日零时起"


def build_board_replacements(
    data_dict: dict[str, Any],
    *,
    style_key: str = "oil_board",
    date_str: str = "",
) -> dict[str, str]:
    """内置模板 oil_board 的占位符上下文（纯函数）。

    期望数据字段（由 provider 的 _build_poster_data 提供）：
    province、date（ISO）、kind、fuels[{fuel,label,price,badge,badge_kind}]、
    prediction{tier,direction,per_ton,per_ton_min,per_ton_max,per_liter,
    window_date,in_window,days_to_window}、countdown{text_main,text_sub,days}、
    forecast_text、advice（content.build_fuel_advice 结构）、
    trend{year_month,high,low,start,end,diff,direction}、source、tail。
    """
    data = data_dict if isinstance(data_dict, dict) else {}
    province = str(data.get("province") or "").strip() or "全国"
    day_text = poster._normalize_day(date_str or data.get("date"))
    today = poster._parse_day(day_text)

    raw_prediction = data.get("prediction")
    prediction = raw_prediction if isinstance(raw_prediction, dict) else {}
    raw_trend = data.get("trend")
    trend = raw_trend if isinstance(raw_trend, dict) else {}

    kind = str(data.get("kind") or "").strip().lower()
    if kind not in _BOARD_KINDS:
        if trend:
            kind = "trend"
        elif not data.get("fuels") and (data.get("source") or data.get("tail")):
            kind = "window"
        else:
            kind = "daily"

    tier = _board_tier(prediction)
    direction = _board_direction(prediction)
    has_pred = kind != "trend" and _board_has_prediction(prediction, kind)
    amount = _board_per_ton_text(prediction) if has_pred else ""
    window_day = _board_window_day(data, prediction, today)
    effective_text = _board_effective_text(window_day)

    # ---------- 结论块 ----------
    hero: dict[str, Any] | None = None
    if has_pred:
        if kind == "window":
            hero = {
                "label": "当前档位",
                "headline": _BOARD_TIER_LABELS.get(tier, "调价预测"),
                "sub": _board_window_detail(tier, direction, amount, effective_text),
                "arrow": "",
                "dashed": False,
                "stamp": "",
            }
        elif kind == "announce":
            announce_sub = str(data.get("forecast_text") or "").strip()
            if not announce_sub:
                announce_sub = _board_window_detail(
                    tier, direction, amount, effective_text
                )
            hero = {
                "label": "国家发改委公告",
                "headline": _board_announce_headline(direction),
                "sub": announce_sub,
                "arrow": direction,
                "dashed": False,
                "stamp": "",
            }
        elif tier == "official":
            if direction == "flat":
                hero = {
                    "label": "官方公告",
                    "headline": "本次不调整",
                    "sub": f"{effective_text}生效" if effective_text else "本次不调整",
                    "arrow": "flat",
                    "dashed": False,
                    "stamp": "已生效",
                }
            else:
                word = _BOARD_WORDS[direction]
                sub = f"每吨{word} {amount or '待定'} 元"
                if effective_text:
                    sub += f" · {effective_text}生效"
                hero = {
                    "label": "官方公告",
                    "headline": "已下调" if direction == "down" else "已上调",
                    "sub": sub,
                    "arrow": direction,
                    "dashed": False,
                    "stamp": "已生效",
                }
        elif direction == "flat":
            hero = {
                "label": "调价预测",
                "headline": "预计搁浅",
                "sub": "本次不作调整",
                "arrow": "flat",
                "dashed": False,
                "stamp": "",
            }
        else:
            word = _BOARD_WORDS[direction]
            hero = {
                "label": "调价预测",
                "headline": f"预计{word}",
                "sub": (
                    f"预计每吨{word} {amount} 元 · 以发改委公告为准"
                    if amount
                    else "幅度待定，以发改委公告为准"
                ),
                "arrow": direction,
                "dashed": not amount,
                "stamp": "",
            }
    # ---------- 色调与光晕强度 ----------
    if kind == "trend":
        trend_dir = str(trend.get("direction") or "").strip().lower()
        tone = trend_dir if trend_dir in _BOARD_DIRECTIONS else "neutral"
        glow = 0.55 if trend else 0.25
    elif has_pred:
        tone = direction
        if kind == "window":
            glow = 0.7
        elif tier == "official" or kind == "announce":
            glow = 0.5 if direction == "flat" else 0.95
        elif tier == "range":
            glow = 0.45 if direction == "flat" else 0.8
        else:
            glow = 0.45 if direction == "flat" else 0.55
    else:
        tone = "neutral"
        glow = 0.3
    glow = min(max(float(glow), _BOARD_GLOW_MIN), _BOARD_GLOW_MAX)

    # ---------- 倒计时天数 ----------
    raw_countdown = data.get("countdown")
    countdown = raw_countdown if isinstance(raw_countdown, dict) else {}
    window_days: int | None = None
    if window_day is not None and today is not None:
        window_days = (window_day - today).days
    if window_days is None:
        raw_days = countdown.get("days")
        if raw_days is None:
            raw_days = prediction.get("days_to_window")
        number = _board_num(raw_days)
        if number is not None:
            window_days = int(number)

    # ---------- 顶部标签 ----------
    tag = str(data.get("tag") or "").strip() or _BOARD_TAGS.get(kind, "常规播报")
    tier_label = ""
    if kind != "trend" and tier and (has_pred or kind == "window"):
        tier_label = _BOARD_TIER_LABELS.get(tier, "")
    stamp_text = str((hero or {}).get("stamp") or "").strip()
    if hero:
        if stamp_text:
            boom_for_top = stamp_text
        elif kind == "announce":
            boom_for_top = "公告"
        else:
            boom_for_top = tier_label
    else:
        boom_for_top = ""
    kick_parts: list[str] = []
    if tag:
        kick_parts.append(f'<span class="tag">{_escape(tag)}</span>')
    if tier_label and not boom_for_top:
        kick_parts.append(f'<span class="tier">{_escape(tier_label)}</span>')
    kick_html = "".join(kick_parts)

    # ---------- 标题与日期 ----------
    if kind == "window":
        title = "调价窗口"
    elif kind == "trend":
        title = f"{province}油价月度走势"
    else:
        title = f"{province}油价"
    if kind == "trend":
        date_display = str(trend.get("year_month") or "").strip()
    else:
        date_display = f"{today.month:02d}-{today.day:02d}" if today is not None else ""
    date_html = (
        f'<div class="d">{_escape(date_display)}</div>' if date_display else ""
    )
    title_icon_html = _board_title_icon(kind)

    # ---------- 主视觉 ----------
    notes = (
        _board_announce_notes(data, prediction, direction, window_day)
        if kind == "announce"
        else []
    )
    burst_html = _board_burst_html(
        kind,
        hero,
        window_day=window_day,
        window_days=window_days,
        trend=trend,
        trend_diff=_board_trend_diff_text(trend) if kind == "trend" else "",
        tier_label=tier_label,
        notes=notes,
    )

    # ---------- 促销价签 ----------
    tags_html = ""
    if kind in ("daily", "announce"):
        rows = _board_rows(data)
        tags_html = _board_tags_html(
            rows,
            direction=direction,
            tier=tier,
            show_delta=has_pred,
            announce_per_liter=(
                _board_announce_per_liter(data, prediction, direction)
                if kind == "announce"
                else None
            ),
            announce_note=(
                _board_announce_note(data, window_day, today)
                if kind == "announce"
                else ""
            ),
        )

    # ---------- 加油建议 ----------
    advice_html = ""
    if kind in ("daily", "announce"):
        advice_html = _board_advice_html(
            data.get("advice"), kind=kind, direction=direction
        )

    # ---------- 调价窗口牌 ----------
    countdown_html = ""
    # 设计源：公告事件、月度走势、/调价窗口 都不出倒计时牌；provider 会把公告与走势的
    # countdown 清空，这里同时按 kind 与「provider 明确清空」两种信号跳过
    skip_countdown = kind in ("announce", "window", "trend") or (
        isinstance(raw_countdown, dict)
        and "text_main" in raw_countdown
        and not str(raw_countdown.get("text_main") or "").strip()
    )
    if not skip_countdown:
        countdown_html = _board_countdown_html(window_day, window_days)

    # ---------- 月度走势 / 当前档位卡 ----------
    trend_html = _board_trend_html(trend) if kind == "trend" else ""
    tier_card_html = _board_tier_card_html(hero) if kind == "window" else ""

    # ---------- 来源 / 免责 / 页脚 ----------
    source = str(data.get("source") or "").strip()
    source_html = f'<div class="src">{_escape(source)}</div>' if source else ""
    tail = str(data.get("tail") or "").strip()
    if kind == "window":
        tail_html = f'<div class="tail">{_escape(tail)}</div>' if tail else ""
        footer_right = ""
    else:
        tail_html = ""
        footer_right = tail
    footer_left = title + (f" · {date_display}" if date_display else "")

    return {
        "tone": tone,
        "glow": f"{glow:g}",
        "kind": kind,
        "kick_html": kick_html,
        "title_icon_html": title_icon_html,
        "title": _escape(title),
        "date_html": date_html,
        "burst_html": burst_html,
        "tags_html": tags_html,
        "advice_html": advice_html,
        "countdown_html": countdown_html,
        "trend_html": trend_html,
        "tier_card_html": tier_card_html,
        "source_html": source_html,
        "tail_html": tail_html,
        "footer_left": _escape(footer_left),
        "footer_right": _escape(footer_right),
    }


def _read_custom_template(path: Any) -> str:
    """按路径读取自定义模板文件内容；失败返回空串。"""
    return poster_template.read_custom_template(path)


def _file_digest(path: Any) -> str:
    """读取文件内容摘要（用于自定义模板缓存文件名）。"""
    return poster_template.file_digest(path)


def resolve_custom_style(style_name: Any, data_dir: Any) -> dict[str, Any] | None:
    """按名称解析 data_dir（provider 专属目录）下的自定义模板；无则返回 None。"""
    return _kit().resolve_custom_style(style_name, data_dir)


def _common_replacements(
    data_dict: dict[str, Any],
    *,
    style_key: str,
    background_path: str = "",
    date_str: str = "",
) -> dict[str, str]:
    """自定义模板占位符上下文（{{rows_html}} 等旧占位符；不使用 AI 背景）。

    background_path 仅为兼容旧调用签名保留，不再产生任何背景图层。
    """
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
        # 旧自定义模板可能引用 AI 背景占位符：给静态空值，避免字面量留在 HTML 里
        "bg_class": "no-bg",
        "bg_layer_style": "",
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
    return poster_template.render_placeholders(template, replacements)


def _replacements_for_style(
    data_dict: dict[str, Any],
    *,
    style_key: str,
    background_path: str = "",
    date_str: str = "",
) -> dict[str, str]:
    """按 style_key 选占位符构建器：内置模板走新构建器，自定义模板走旧上下文。"""
    if str(style_key or "").strip() in poster.POSTER_STYLE_KEYS:
        return build_board_replacements(
            data_dict, style_key=style_key, date_str=date_str
        )
    return _common_replacements(
        data_dict,
        style_key=style_key,
        background_path=background_path,
        date_str=date_str,
    )


def build_poster_html(
    data: dict,
    *,
    background_path: str = "",
    style_name: str = "",
    date_str: str = "",
    data_dir: str = "",
) -> str:
    """把油价海报数据构建为完整 HTML（纯函数，无 IO 依赖除模板读取）。

    内置风格走内置模板 oil_board（新占位符构建器）；非内置风格且 data_dir 下存在
    同名自定义模板时走自定义模板（旧占位符构建器）；否则回退内置 oil_board。
    """
    return _kit().build_poster_html(
        data,
        replacements_builder=_replacements_for_style,
        style_name=style_name,
        background_path=background_path,
        date_str=date_str,
        provider_dir=data_dir,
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
        template_digest if template_digest is not None else _template_digest(style_key)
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

    - 内置风格：走内置模板 oil_board 与 TEMPLATE_SIZES（full_page 自适应高度）；
    - 自定义风格（非内置且 data_dir 下存在同名模板）：走自定义模板按
      index 中的 width/height 渲染（不使用 AI 背景）；
    - 未知且无自定义模板：回退内置 oil_board。
    """
    data_dict = data if isinstance(data, dict) else {}
    day_text = poster._normalize_day(date_str or data_dict.get("date"))
    province = str(data_dict.get("province") or "").strip()

    def _build_html(selection: Any) -> str:
        if selection.is_custom:
            return build_custom_poster_html(
                selection.template_text,
                data_dict,
                style_key=selection.style_key,
                style_name=style_name,
                date_str=date_str,
            )
        return build_poster_html(
            data_dict,
            background_path=selection.background_path,
            style_name=style_name,
            date_str=date_str,
            data_dir=data_dir,
        )

    def _filename(selection: Any) -> str:
        return _poster_html_filename(
            data_dict,
            selection.style_key,
            selection.background_path,
            day_text,
            province,
            size=(selection.width, selection.height),
            template_digest=selection.template_digest,
        )

    return await _kit().render_poster_html(
        data_dict,
        build_html=_build_html,
        filename_builder=_filename,
        background_path=background_path,
        out_dir=out_dir,
        style_name=style_name,
        date_str=date_str,
        provider_dir=data_dir,
    )
