"""油价海报：风格定义、风格解析与海报数据规范化辅助。

- 唯一内置风格「油价牌价」（key=oil_board）：750 宽（手机竖屏适配）、高度随内容自适应，
  版式与背景全部由 poster_templates/oil_board.html 承担（不使用 AI 背景）；
- 旧的 10 套风格名 / key / 别名一律映射到 oil_board（不报错），保证残留配置继续可用；
- 通用工具（安全文件名 / 日期解析 / 海报缓存清理）复用公共模块 hub.poster.palette；
- 海报由 poster_html.py 的 HTML 模板 + Chromium 截图渲染；本模块不再做 Pillow 兜底排版。
"""

from __future__ import annotations

from typing import Any

from ...hub.poster import palette as poster_palette

# 画布与版式固定为 3:4（1080×1440），作为通用口径与自定义模板尺寸基准保留。
CANVAS_W = 1080
CANVAS_H = 1440
# 自适应高度模板的基准高度（= 模板 .poster min-height，截图按内容实际高度 full_page 截取）
ADAPTIVE_BASE_H = 750

POSTER_STYLE_KEYS: tuple[str, ...] = ("oil_board",)

DEFAULT_STYLE_KEY = "oil_board"

# 海报缓存清理：posters/ 下 poster_* / poster_html_* / bg_* 统一按此上限回收
POSTER_CACHE_KEEP_DAYS = poster_palette.POSTER_CACHE_KEEP_DAYS
POSTER_CACHE_MAX_FILES = poster_palette.POSTER_CACHE_MAX_FILES
_POSTER_CACHE_PREFIXES = poster_palette.POSTER_CACHE_PREFIXES

# 通用工具由公共模块提供（保持本模块旧私有名兼容）
_safe_name = poster_palette.safe_name
_normalize_day = poster_palette.normalize_day
_parse_day = poster_palette.parse_day


# ======================== 风格 key 映射 ========================

# 内置模板尺寸：750 宽 × 自适应基准高（截图按内容实际高度 full_page 截取）
_STYLE_SIZES: dict[str, tuple[int, int]] = {
    "oil_board": (750, ADAPTIVE_BASE_H),
}

# 规范 key 映射：新的风格名 / key + 已下线的旧 10 套风格名 / key / 别名（全部回退到 oil_board）
_STYLE_KEY_ALIASES: dict[str, str] = {
    "油价牌价": "oil_board",
    "oil_board": "oil_board",
    # ---- 旧 5 套 Pillow 色板风格 ----
    "红色促销": "oil_board",
    "红色促销风": "oil_board",
    "红金促销": "oil_board",
    "红金促销风": "oil_board",
    "红金": "oil_board",
    "red_promo": "oil_board",
    "晴空卡通": "oil_board",
    "晴空卡通风": "oil_board",
    "冰蓝霓虹风": "oil_board",
    "冰蓝霓虹": "oil_board",
    "sky_cartoon": "oil_board",
    "米白简约": "oil_board",
    "米白简约风": "oil_board",
    "cream_minimal": "oil_board",
    "暖彩水彩": "oil_board",
    "暖彩水彩风": "oil_board",
    "warm_watercolor": "oil_board",
    "深蓝夜色": "oil_board",
    "深蓝夜色风": "oil_board",
    "深色科技风": "oil_board",
    "深色科技": "oil_board",
    "deep_night": "oil_board",
    # ---- 旧 5 套内置 HTML 模板风格 ----
    "手账种草风": "oil_board",
    "手账种草": "oil_board",
    "手账风": "oil_board",
    "planner_journal": "oil_board",
    "汽车杂志风": "oil_board",
    "汽车杂志": "oil_board",
    "auto_magazine": "oil_board",
    "民生提醒风": "oil_board",
    "民生提醒": "oil_board",
    "livelihood_notice": "oil_board",
    "通勤插画风格": "oil_board",
    "通勤插画": "oil_board",
    "commute_illustration": "oil_board",
    "国潮水墨风": "oil_board",
    "国潮水墨": "oil_board",
    "ink_guochao": "oil_board",
}


def style_size(key: Any) -> tuple[int, int]:
    """模板视口尺寸（内置风格为 750 宽 × 自适应基准高 750）；未知 key 回退默认风格。"""
    return _STYLE_SIZES.get(str(key or "").strip()) or _STYLE_SIZES[DEFAULT_STYLE_KEY]


def resolve_poster_style_key_strict(style_name: Any) -> str:
    """仅精确匹配内置风格名 / key / 别名（不做模糊回退），未知返回空串。

    用于自定义模板重名校验与预览图解析：未知名称必须返回空串，
    否则用户上传的自定义模板会被当成内置风格而失效。
    """
    text = str(style_name or "").strip()
    if not text:
        return ""
    return _STYLE_KEY_ALIASES.get(text, "")


def resolve_poster_style_key(style_name: Any) -> str:
    """宽松解析为内置模板 key：旧风格名 / 未知值一律回退 oil_board（不报错）。"""
    return resolve_poster_style_key_strict(style_name) or DEFAULT_STYLE_KEY


# ======================== 海报数据规范化（自定义模板共用） ========================


def _normalize_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_fuels = data.get("fuels")
    rows: list[dict[str, Any]] = []
    if not isinstance(raw_fuels, (list, tuple)):
        return rows
    for item in raw_fuels:
        if not isinstance(item, dict):
            continue
        price = item.get("price")
        if price is None or isinstance(price, bool):
            continue
        try:
            price_val = float(price)
        except (TypeError, ValueError):
            continue
        fuel = str(item.get("fuel") or "").strip()
        label = str(item.get("label") or "").strip()
        if not label:
            label = "0号柴油" if fuel == "0" else f"{fuel}号汽油"
        label = label.replace(" ", "")
        badge = str(item.get("badge") or "").strip()
        badge_kind = str(item.get("badge_kind") or "neutral").strip().lower()
        if badge_kind not in ("down", "up", "flat", "official", "neutral"):
            badge_kind = "neutral"
        if data.get("show_forecast") is False:
            # 渲染层防御：上游未清徽章时也不在关闭预测的海报上展示预测徽章
            badge = ""
            badge_kind = "neutral"
        rows.append(
            {
                "fuel": fuel,
                "label": label,
                "price": price_val,
                "price_text": f"{price_val:.2f}",
                "badge": badge,
                "badge_kind": badge_kind,
            }
        )
    return rows


def _split_countdown_main(main_text: str) -> tuple[str, str]:
    """把倒计时正文在中文括号「（」处拆成两行；无括号时返回 (整句, "")。"""
    text = str(main_text or "").strip()
    if not text:
        return "", ""
    positions = [pos for pos in (text.find("（"), text.find("(")) if pos > 0]
    if positions:
        idx = min(positions)
        return text[:idx].strip(), text[idx:].strip()
    return text, ""


def cleanup_poster_cache(
    out_dir: str,
    *,
    keep_days: int = POSTER_CACHE_KEEP_DAYS,
    max_files: int = POSTER_CACHE_MAX_FILES,
) -> int:
    """清理海报缓存目录：删除过旧文件并限制总数，返回删除数量。

    仅处理 poster_ / poster_html_ / bg_ 前缀的 .png，避免误删自定义模板等文件；
    任何 IO 失败均静默跳过，不影响渲染。
    """
    return poster_palette.cleanup_poster_cache(
        out_dir,
        keep_days=keep_days,
        max_files=max_files,
        prefixes=_POSTER_CACHE_PREFIXES,
    )
