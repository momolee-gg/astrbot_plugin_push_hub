"""海报调色板 / 字体 / 缓存公共工具。

从油价海报模块平移的与内容源无关部分：
- make_palette：配色模板构造；
- 字体候选与文本 / 圆角 / 换行等通用绘图辅助（Pillow 由调用方传入，不强制依赖）；
- cleanup_poster_cache：按前缀清理海报缓存（保留期 + 数量上限）。
"""

from __future__ import annotations

import os
import time
from datetime import date
from typing import Any

POSTER_CACHE_KEEP_DAYS = 30
POSTER_CACHE_MAX_FILES = 200
POSTER_CACHE_PREFIXES: tuple[str, ...] = ("poster_", "poster_html_", "bg_")

# 基础字体候选（粗体/常规无衬线、衬线；Noto CJK 优先 + Windows/macOS/Linux 常见回退）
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

FONT_SANS_BOLD_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
) + FONT_CANDIDATES

FONT_SANS_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
) + FONT_CANDIDATES

FONT_SERIF_BOLD_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/System/Library/Fonts/Songti.ttc",
)

FONT_SERIF_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\simfang.ttf",
    "/System/Library/Fonts/Songti.ttc",
)


def make_palette(key: str, **kwargs: Any) -> dict[str, Any]:
    """构造配色模板字典（key + 传入字段）。"""
    palette: dict[str, Any] = {"key": key}
    palette.update(kwargs)
    return palette


def blend(
    c1: tuple[int, int, int], c2: tuple[int, int, int], alpha: float
) -> tuple[int, int, int]:
    a = max(0.0, min(1.0, float(alpha)))
    return tuple(int(round(c1[i] * (1 - a) + c2[i] * a)) for i in range(3))


def safe_name(text: Any, fallback: str = "oil") -> str:
    raw = str(text or "").strip()
    cleaned = "".join(ch for ch in raw if ch not in '\\/:*?"<>|' and ch not in "\r\n\t")
    return cleaned or fallback


def normalize_day(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            pass
    return text or date.today().isoformat()


def parse_day(value: Any) -> date | None:
    text = str(value or "").strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def load_font_from(image_font: Any, candidates: tuple[str, ...], size: int) -> Any | None:
    for path in candidates:
        try:
            if not os.path.isfile(path):
                continue
            return image_font.truetype(path, size)
        except Exception:
            continue
    return None


def font(
    image_font: Any,
    kind: str,
    size: int,
    cache: dict[tuple[str, int, bool], Any],
    *,
    serif: bool = False,
) -> Any:
    size = max(12, int(size))
    key = (kind, size, serif)
    if key in cache:
        return cache[key]
    bold = kind != "regular"
    if serif:
        primary = FONT_SERIF_BOLD_CANDIDATES if bold else FONT_SERIF_CANDIDATES
    else:
        primary = FONT_SANS_BOLD_CANDIDATES if bold else FONT_SANS_CANDIDATES
    loaded = load_font_from(image_font, primary, size)
    if loaded is None:
        fallback = FONT_SANS_BOLD_CANDIDATES if bold else FONT_SANS_CANDIDATES
        loaded = load_font_from(image_font, fallback, size)
    if loaded is None:
        loaded = load_font_from(image_font, FONT_CANDIDATES, size)
    if loaded is None:
        try:
            loaded = image_font.load_default()
        except Exception:
            loaded = None
    if loaded is None:
        raise RuntimeError("无可用字体")
    cache[key] = loaded
    return loaded


def text_w(draw: Any, text: str, font_obj: Any) -> float:
    if not text:
        return 0.0
    try:
        return float(draw.textlength(text, font=font_obj))
    except Exception:
        try:
            box = draw.textbbox((0, 0), text, font=font_obj)
            return float(box[2] - box[0])
        except Exception:
            return float(len(text) * 20)


def text_metrics(draw: Any, text: str, font_obj: Any) -> tuple[float, float, float, float]:
    try:
        box = draw.textbbox((0, 0), text, font=font_obj)
        return (
            float(box[2] - box[0]),
            float(box[3] - box[1]),
            float(box[0]),
            float(box[1]),
        )
    except Exception:
        return (text_w(draw, text, font_obj), 20.0, 0.0, 0.0)


def draw_text(
    draw: Any,
    xy: tuple[float, float],
    text: str,
    font_obj: Any,
    fill: Any,
    *,
    anchor: str = "lt",
    stroke_width: int = 0,
    stroke_fill: Any = None,
) -> tuple[float, float]:
    if not text:
        return (0.0, 0.0)
    w, h, ox, oy = text_metrics(draw, text, font_obj)
    x, y = float(xy[0]), float(xy[1])
    if anchor[0] == "m":
        x -= w / 2.0
    elif anchor[0] == "r":
        x -= w
    if len(anchor) > 1:
        if anchor[1] == "m":
            y -= h / 2.0
        elif anchor[1] == "b":
            y -= h
    x -= ox
    y -= oy
    params: dict[str, Any] = {"font": font_obj, "fill": fill}
    if stroke_width and stroke_width > 0 and stroke_fill is not None:
        params["stroke_width"] = int(stroke_width)
        params["stroke_fill"] = stroke_fill
    try:
        draw.text((x, y), text, **params)
    except Exception:
        params.pop("stroke_width", None)
        params.pop("stroke_fill", None)
        draw.text((x, y), text, **params)
    return w, h


def round_rect(
    draw: Any,
    box: tuple[float, float, float, float],
    radius: float,
    fill: Any,
    *,
    outline: Any = None,
    width: int = 0,
) -> None:
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return
    box_i = [int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))]
    radius_i = max(
        0, int(round(min(radius, (box_i[2] - box_i[0]) / 2, (box_i[3] - box_i[1]) / 2)))
    )
    params: dict[str, Any] = {"radius": radius_i, "fill": fill}
    if outline is not None and width and width > 0:
        params["outline"] = outline
        params["width"] = int(width)
    draw.rounded_rectangle(box_i, **params)


def ellipsize(draw: Any, text: str, font_obj: Any, max_width: float) -> str:
    raw = str(text or "")
    if not raw or text_w(draw, raw, font_obj) <= max_width:
        return raw
    ellipsis = "…"
    trimmed = raw
    while trimmed and text_w(draw, trimmed + ellipsis, font_obj) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ""


def fit_font(
    draw: Any,
    image_font: Any,
    text: str,
    kind: str,
    start_size: int,
    min_size: int,
    max_width: float,
    cache: dict[tuple[str, int, bool], Any],
    *,
    serif: bool = False,
) -> tuple[Any, int]:
    size = max(min_size, int(start_size))
    font_obj = font(image_font, kind, size, cache, serif=serif)
    while size > min_size and text_w(draw, text, font_obj) > max_width:
        size -= 2
        font_obj = font(image_font, kind, max(min_size, size), cache, serif=serif)
    return font_obj, size


def wrap_text(
    draw: Any, text: str, font_obj: Any, max_width: float, max_lines: int = 2
) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    lines: list[str] = []
    current = ""
    index = 0
    total = len(raw)
    while index < total:
        ch = raw[index]
        index += 1
        if ch == "\n":
            lines.append(current)
            current = ""
            continue
        candidate = current + ch
        if current and text_w(draw, candidate, font_obj) > max_width:
            if len(lines) + 1 >= max_lines:
                remainder = ch + raw[index:]
                lines.append(ellipsize(draw, candidate + remainder, font_obj, max_width))
                return lines
            lines.append(current)
            current = ch
        else:
            current = candidate
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    return lines


def cover_resize(img: Any, target_w: int, target_h: int, image_mod: Any) -> Any:
    w, h = img.size
    if w <= 0 or h <= 0:
        raise ValueError("背景图尺寸非法")
    scale = max(target_w / float(w), target_h / float(h))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    try:
        resized = img.resize((nw, nh), image_mod.LANCZOS)
    except Exception:
        resized = img.resize((nw, nh))
    left = max(0, (nw - target_w) // 2)
    top = max(0, (nh - target_h) // 2)
    return resized.crop((left, top, left + target_w, top + target_h))


def cleanup_poster_cache(
    out_dir: str,
    *,
    keep_days: int = POSTER_CACHE_KEEP_DAYS,
    max_files: int = POSTER_CACHE_MAX_FILES,
    prefixes: tuple[str, ...] = POSTER_CACHE_PREFIXES,
) -> int:
    """清理海报缓存目录：删除过旧文件并限制总数，返回删除数量。

    仅处理指定前缀的 .png，避免误删自定义模板等文件；IO 失败静默跳过。
    """
    target = str(out_dir or "").strip()
    if not target or not os.path.isdir(target):
        return 0
    try:
        names = os.listdir(target)
    except OSError:
        return 0
    now = time.time()
    kept: list[tuple[float, str]] = []
    removed = 0
    prefix_tuple = tuple(prefixes or POSTER_CACHE_PREFIXES)
    for name in names:
        if not name.endswith(".png") or not name.startswith(prefix_tuple):
            continue
        path = os.path.join(target, name)
        if not os.path.isfile(path):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if keep_days > 0 and (now - mtime) > keep_days * 86400:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
            continue
        kept.append((mtime, path))
    if max_files > 0 and len(kept) > max_files:
        kept.sort(key=lambda item: item[0])
        for _mtime, path in kept[: len(kept) - max_files]:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    return removed
