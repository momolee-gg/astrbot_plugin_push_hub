"""油价图表与海报提示词（N4b）。

- render_monthly_chart：Pillow 绘制月度走势折线图；未安装 Pillow / 数据不足 /
  绘图失败返回 None（由 Renderer 降级文字）；
- render_poster_prompt：海报提示词占位符替换与风格选择（纯函数）。

生图服务调用已上移到公共能力 hub.imagegen；本模块只提供内容与提示词。
Pillow 在函数内延迟导入，缺省安全降级。
"""

from __future__ import annotations

import os
import tempfile
from datetime import date
from typing import Any

from astrbot.api import logger

from . import params
from .content import coerce_date

FONT_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)


# ======================== 月度走势折线图 ========================


def _monthly_points(history: Any, year_month: str, fuel: str) -> list[tuple[date, float]]:
    records = history if isinstance(history, list) else []
    prefix = str(year_month or "").strip()
    points: list[tuple[date, float]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        day_text = str(record.get("date") or "").strip()
        if not prefix or not day_text.startswith(prefix):
            continue
        day = coerce_date(day_text)
        if day is None:
            continue
        fuels = record.get("fuels")
        if not isinstance(fuels, dict):
            continue
        node = fuels.get(str(fuel))
        raw = node.get("price") if isinstance(node, dict) else getattr(node, "price", None)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        points.append((day, price))
    points.sort(key=lambda item: item[0])
    return points


def _load_font(image_font: Any, size: int) -> Any:
    for path in FONT_CANDIDATES:
        try:
            return image_font.truetype(path, size)
        except Exception:
            continue
    try:
        return image_font.load_default()
    except Exception:
        return None


def render_monthly_chart(
    history: Any,
    province: str,
    year_month: str,
    fuel: str = "92",
    out_dir: str = "",
    today: Any = None,
) -> str | None:
    """把 history 中该月某油号价格画成折线图 PNG，返回文件路径；失败返回 None。"""
    today_date = coerce_date(today)
    month_text = str(year_month or "").strip()
    if not month_text and today_date is not None:
        month_text = f"{today_date.year:04d}-{today_date.month:02d}"
    fuel_key = str(fuel or "92")
    points = _monthly_points(history, month_text, fuel_key)
    if len(points) < 2:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    try:
        scale = 2
        width, height = 1040, 620
        img = Image.new("RGB", (width * scale, height * scale), (250, 251, 253))
        draw = ImageDraw.Draw(img)

        def sw(value: float) -> int:
            return int(value * scale)

        fuel_label = "0号柴油" if fuel_key == "0" else f"{fuel_key}号汽油"
        title = f"{province} {fuel_label}月度走势（{month_text}）"
        title_font = _load_font(ImageFont, 30 * scale)
        tick_font = _load_font(ImageFont, 20 * scale)

        draw.rounded_rectangle(
            (sw(30), sw(30), sw(width - 30), sw(112)),
            radius=sw(20),
            fill=(255, 255, 255),
            outline=(228, 232, 240),
            width=scale,
        )
        draw.text((sw(60), sw(46)), title, font=title_font, fill=(32, 38, 50))

        px0, py0 = sw(110), sw(160)
        px1, py1 = sw(width - 50), sw(height - 90)

        prices = [price for _, price in points]
        low, high = min(prices), max(prices)
        pad = (high - low) * 0.12 or 0.2
        low, high = low - pad, high + pad

        def y_of(value: float) -> float:
            return py1 - (value - low) / (high - low) * (py1 - py0)

        for i in range(5):
            value = low + (high - low) * i / 4
            yy = y_of(value)
            draw.line((px0, yy, px1, yy), fill=(230, 234, 242), width=scale)
            label = f"{value:.2f}"
            draw.text(
                (px0 - sw(12) - draw.textlength(label, font=tick_font), yy - sw(12)),
                label,
                font=tick_font,
                fill=(110, 116, 128),
            )

        first_ord = points[0][0].toordinal()
        last_ord = points[-1][0].toordinal()
        span = last_ord - first_ord

        def x_of(index: int, day: date) -> float:
            if span > 0:
                ratio = (day.toordinal() - first_ord) / span
            else:
                ratio = index / max(1, len(points) - 1)
            return px0 + ratio * (px1 - px0)

        count = len(points)
        step = max(1, (count - 1) // 5) if count > 1 else 1
        indices = sorted(set(list(range(0, count, step)) + [count - 1]))
        for idx in indices:
            day, _ = points[idx]
            text = day.strftime("%m-%d")
            xx = x_of(idx, day)
            draw.text(
                (xx - draw.textlength(text, font=tick_font) / 2, py1 + sw(14)),
                text,
                font=tick_font,
                fill=(110, 116, 128),
            )

        draw.line((px0, py1, px1, py1), fill=(200, 206, 218), width=scale)

        coords = [(x_of(idx, day), y_of(price)) for idx, (day, price) in enumerate(points)]
        draw.line(coords, fill=(47, 111, 237), width=4 * scale, joint="curve")
        for xx, yy in coords:
            radius = 5 * scale
            draw.ellipse(
                (xx - radius, yy - radius, xx + radius, yy + radius),
                fill=(47, 111, 237),
                outline=(255, 255, 255),
                width=scale,
            )

        target_dir = str(out_dir or "").strip() or tempfile.gettempdir()
        os.makedirs(target_dir, exist_ok=True)
        safe_province = (
            "".join(ch for ch in str(province or "全国") if ch not in '\\/:*?"<>|') or "oil"
        )
        path = os.path.join(
            target_dir, f"oil_monthly_{safe_province}_{month_text}_{fuel_key}.png"
        )
        img = img.resize((width, height), Image.LANCZOS)
        img.save(path, "PNG")
        return path
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 月度走势图绘制失败: {exc}")
        return None


# ======================== 海报提示词 ========================


def _to_enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "n", "")
    return bool(value)


def _normalize_styles(styles: Any) -> list[dict[str, Any]]:
    """归一化风格对象列表为 [{name, prompt, enabled}]（仅保留可启用项）。

    每项需为 dict 且 name / prompt 非空；忽略 enabled=False 项；同名去重（先到先得）。
    """
    if not isinstance(styles, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in styles:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("style") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not name or not prompt:
            continue
        if not _to_enabled(item.get("enabled", True)):
            continue
        if name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "prompt": prompt, "enabled": True})
    return out


def _pick_style(
    pool: list[dict[str, Any]], style_mode: str, last_style: str
) -> dict[str, Any]:
    if not pool:
        return {"name": "", "prompt": "", "enabled": True}
    if len(pool) == 1:
        return pool[0]
    if str(style_mode or "").strip().lower() == "fixed":
        return pool[0]
    names = [item["name"] for item in pool]
    if last_style and last_style in names:
        return pool[(names.index(last_style) + 1) % len(pool)]
    return pool[0]


def _strip_content_placeholder(prompt: str) -> str:
    """去掉旧风格提示词中误含的 {content} 占位符，避免播报正文重复注入。"""
    return str(prompt or "").replace("{content}", "").strip()


def render_poster_prompt(
    *,
    styles: Any,
    style_mode: str,
    last_style: Any,
    fields: Any,
) -> tuple[str, str]:
    """按选中风格对象拼装海报提示词，返回 (prompt, style_name)。

    styles 为 [{name, prompt, enabled}] 对象列表（空 / 无可用项时回退
    params.DEFAULT_GEN_STYLES）。prompt 为纯风格描述，把「风格名：风格提示词」
    作为 {style_prompt} 填入固定基础模板 params.POSTER_BASE_TEMPLATE，再按
    fields 填充 {province} / {date} / {content} 等占位符（{content} 恒为
    content.text）；旧风格提示词中误含的 {content} 会被去除；未知占位符原样保留。
    rotate 按 last_style 轮换启用风格，fixed 取首个启用风格。
    """
    pool = _normalize_styles(styles) or _normalize_styles(params.DEFAULT_GEN_STYLES)
    selected = _pick_style(pool, str(style_mode or "rotate"), str(last_style or "").strip())
    style_name = selected["name"]
    style_body = _strip_content_placeholder(selected["prompt"])
    style_text = f"{style_name}：{style_body}" if style_body else style_name
    mapping: dict[str, str] = {}
    if isinstance(fields, dict):
        for key, value in fields.items():
            name = str(key)
            if not name or name in ("style", "style_prompt"):
                continue
            mapping[name] = "" if value is None else str(value)
    mapping["style"] = style_name
    text = params.POSTER_BASE_TEMPLATE.replace("{style_prompt}", style_text)
    for key, value in mapping.items():
        text = text.replace("{" + key + "}", value)
    return text, style_name
