"""生肖 HTML/CSS 模板海报渲染（Chromium 截图，失败降级纯文字）。

- 唯一内置模板 poster_templates/zodiac_gold.html（十二生肖专属：750 宽手机竖屏适配、
  高度随内容自适应；立轴卷轴版式，12 套生肖配色按 data-animal 切换；
  画心图来自 poster_assets/<生肖代码>.jpg，渲染时以 base64 data URI 注入 {{art_bg}}）；
- 海报按推送场景展示全部段落（日常 今日+明日 / 月初 今日+本月 / 主动查询 三段全给）：
  Python 侧生成各段 section HTML 填入 {{rows_html}} / {{sections_html}}；
- 纯函数 build_poster_html 负责数据 → 完整 HTML（无 Playwright 环境可单测）；
- render_poster_html 负责落盘缓存并调用公共 PosterKit.render_poster_html 截图（full_page 自适应高度）；
- 不做 Pillow 兜底：任意失败返回 None，由调用方降级纯文字。
"""

from __future__ import annotations

import base64
import html as html_lib
import os
from typing import Any

from astrbot.api import logger

from ...hub.poster import palette as poster_palette
from ...hub.poster import template as poster_template
from . import content as content_utils
from . import poster, schedule_rules

_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poster_templates")
# 12 生肖定版画心图（1024×720 横版剪纸，文件名 = 生肖代码）
_ART_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poster_assets")

_TEMPLATE_FILES: dict[str, str] = {
    "zodiac_gold": "zodiac_gold.html",
}

# 模板渲染基准视口：750 宽 × 750 基准高（截图按内容实际高度 full_page 截取）
TEMPLATE_SIZES: dict[str, tuple[int, int]] = {
    key: poster.style_size(key) for key in poster.POSTER_STYLE_KEYS
}

# 自定义模板契约：允许用户上传模板使用的占位符集合（对齐公共文档 3.5）
CUSTOM_TEMPLATE_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "animal",
        "animal_key",
        "shenxiao",
        "glyph",
        "date_ymd",
        "date_md",
        "date_cn",
        "weekday",
        "scene_key",
        "style_key",
        "career_stars",
        "money_stars",
        "love_stars",
        "career_txt",
        "money_txt",
        "love_txt",
        "lucky_color",
        "lucky_num",
        "lucky_direction",
        "lucky_jewelry",
        "lucky_noble",
        "tomorrow_career_txt",
        "tomorrow_money_txt",
        "tomorrow_love_txt",
        "month_total_txt",
        "month_summary_txt",
        "month_love_txt",
        "month_career_txt",
        "month_money_txt",
        "month_health_txt",
        "month_advice_txt",
        "dims_html",
        "rows_html",
        "sections_html",
        "body_html",
        "data_time",
        "source_text",
        "disclaimer",
        "footer_text",
        "bg_class",
        "bg_layer_style",
        "art_bg",
        "stamp_text",
        "tomorrow_date",
        "month_label",
    }
)

_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("事业", "career_star", "dim-career"),
    ("财运", "money_star", "dim-money"),
    ("感情", "love_star", "dim-love"),
)

_BODY_BLOCKS: tuple[tuple[str, str, str], ...] = (
    ("career", "事业解读", "career_txt"),
    ("money", "财运解读", "money_txt"),
    ("love", "感情解读", "love_txt"),
)

_SECTION_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("事业", "career_star", "career_txt"),
    ("财运", "money_star", "money_txt"),
    ("感情", "love_star", "love_txt"),
)

# 段落短标题（照设计源卷轴版式：今日 / 明日 / 本月）
_SECTION_SHORT_TAGS: dict[str, str] = {
    schedule_rules.SECTION_DAY: "今日",
    schedule_rules.SECTION_TOMORROW: "明日",
    schedule_rules.SECTION_MONTH: "本月",
}

_SECTION_ORDER: tuple[str, ...] = (
    schedule_rules.SECTION_DAY,
    schedule_rules.SECTION_TOMORROW,
    schedule_rules.SECTION_MONTH,
)

_DAY_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("幸运方位", "lucky_direction"),
    ("开运饰品", "lucky_jewelry"),
    ("贵人属相", "lucky_noble"),
)

_MONTH_BLOCKS: tuple[tuple[str, str], ...] = (
    ("total_txt", "总体趋势"),
    ("summary_txt", "本月总结"),
    ("love_txt", "感情运势"),
    ("career_txt", "事业运势"),
    ("money_txt", "财运运势"),
    ("health_txt", "健康运势"),
    ("advice_txt", "本月建议"),
)


def _kit():
    """生肖海报公共 Kit（懒加载，避免模块导入期循环）。"""
    from .poster_kit import get_poster_kit

    return get_poster_kit()


def _escape(value: Any) -> str:
    return html_lib.escape(str(value if value is not None else ""), quote=True)


def _star_count(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        count = int(value)
    except (TypeError, ValueError):
        return 0
    if count <= 0:
        return 0
    return min(count, 5)


def _stars(value: Any) -> str:
    """星级展示：固定 5 位 ★☆。"""
    count = _star_count(value)
    return "★" * count + "☆" * (5 - count)


def _date_texts(day_text: str) -> dict[str, str]:
    day = poster_palette.parse_day(day_text)
    if day is None:
        text = str(day_text or "").strip()
        return {
            "date_ymd": _escape(text),
            "date_md": _escape(text[5:10] if len(text) >= 10 else text),
            "date_cn": _escape(text),
            "weekday": "",
        }
    weekday = "星期" + "一二三四五六日"[day.weekday()]
    return {
        "date_ymd": day.isoformat(),
        "date_md": f"{day.month:02d}-{day.day:02d}",
        "date_cn": f"{day.month}月{day.day}日",
        "weekday": weekday,
    }


def _image_mime(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    if ext == ".gif":
        return "image/gif"
    return "image/png"


def _background_data_uri(background_path: Any) -> str:
    """读取背景图并转为 data URI；不存在/为空/读取失败返回空串。"""
    path = str(background_path or "").strip()
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except Exception as exc:
        logger.warning(f"[推送中心][zodiac] 读取 HTML 海报背景失败: {exc}")
        return ""
    if not raw:
        return ""
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{_image_mime(path)};base64,{encoded}"


# 画心图 data URI 进程内缓存：键=文件路径，值=((mtime_ns, size), data URI)
_ART_URI_CACHE: dict[str, tuple[tuple[int, int], str]] = {}


def art_asset_path(animal_key: Any) -> str:
    """生肖画心图路径（poster_assets/<生肖代码>.jpg）；未知/非法代码返回空串。"""
    key = str(animal_key or "").strip().lower()
    if not key:
        return ""
    known = {str(meta.get("key") or "") for meta in poster.ANIMAL_META.values()}
    if key not in known:
        return ""
    return os.path.join(_ART_DIR, f"{key}.jpg")


def _art_data_uri(animal_key: Any) -> str:
    """读取该生肖画心图并转为 data URI（单次只注入一张，进程内缓存）。"""
    path = art_asset_path(animal_key)
    if not path:
        return ""
    try:
        stat = os.stat(path)
        sig = (int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        return ""
    cached = _ART_URI_CACHE.get(path)
    if cached is not None and cached[0] == sig:
        return cached[1]
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except Exception as exc:
        logger.warning(f"[推送中心][zodiac] 读取海报画心图失败: {exc}")
        return ""
    if not raw:
        return ""
    data_uri = f"data:{_image_mime(path)};base64,{base64.b64encode(raw).decode('ascii')}"
    _ART_URI_CACHE[path] = (sig, data_uri)
    return data_uri


def _lucky_entries(kind: str, section: dict[str, Any]) -> list[tuple[str, str]]:
    """段落幸运项 [(label, value)]：仅今日段有；优先用数据里的 lucky 列表，缺失按字段回退。"""
    if kind != schedule_rules.SECTION_DAY:
        return []
    raw = section.get("lucky")
    entries: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                entries.append(
                    (
                        str(item.get("label") or ""),
                        str(item.get("value") or "").strip(),
                    )
                )
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                entries.append((str(item[0] or ""), str(item[1] or "").strip()))
    if entries:
        return entries
    return [
        (label, str(section.get(field) or "").strip())
        for label, field in _DAY_LUCKY_FIELDS
    ]


def _build_month_html(data: dict[str, Any]) -> list[str]:
    """本月段落正文：无星级，字段小标题 + 解读；summary_txt 与 total_txt 相同时只输出总体趋势。"""
    total = str(data.get("total_txt") or "").strip()
    parts: list[str] = []
    for field, label in _MONTH_BLOCKS:
        value = str(data.get(field) or "").strip()
        if not value:
            continue
        if field == "summary_txt" and value == total:
            continue
        parts.append(
            f'<div class="row"><span class="k">{_escape(label)}</span></div>'
            f"<p>{_escape(value)}</p>"
        )
    return parts


def _build_section_html(kind: str, section: Any) -> str:
    """单段运势 section HTML（立轴卷轴版式：标题 + 维度行 + 解读 + 今日方印）。"""
    data = section if isinstance(section, dict) else {}
    tag = (
        _SECTION_SHORT_TAGS.get(kind)
        or str(data.get("tag") or schedule_rules.SECTION_LABELS.get(kind, kind)).strip()
    )
    time_text = str(data.get("time") or "").strip()
    parts: list[str] = [f'<section class="sec sec-{_escape(kind)}">']
    parts.append(
        f"<h3><span>{_escape(tag)}</span><em>{_escape(time_text)}</em></h3>"
    )
    if kind == schedule_rules.SECTION_MONTH:
        parts.extend(_build_month_html(data))
    else:
        for label, star_key, txt_key in _SECTION_DIMENSIONS:
            count = _star_count(data.get(star_key))
            text_value = str(data.get(txt_key) or "").strip()
            if count <= 0 and not text_value:
                continue
            parts.append(
                '<div class="row">'
                f'<span class="k">{_escape(label)}</span>'
                f'<span class="st">{_stars(count)}</span>'
                "</div>"
            )
            if text_value:
                parts.append(f"<p>{_escape(text_value)}</p>")
        lucky = _lucky_entries(kind, data)
        if lucky:
            parts.append('<div class="seals">')
            for label, value in lucky:
                display = _escape(value) if value else "—"
                parts.append(
                    '<div class="seal">'
                    f"<em>{_escape(label)}</em>"
                    f"<b>{display}</b>"
                    "</div>"
                )
            parts.append("</div>")
    parts.append("</section>")
    return "".join(parts)


def _fallback_day_section(data_dict: dict[str, Any]) -> dict[str, Any]:
    """旧式扁平数据（无 section_data）→ 今日段字典，保持单段渲染兼容。"""
    return {
        "kind": schedule_rules.SECTION_DAY,
        "tag": schedule_rules.SECTION_LABELS[schedule_rules.SECTION_DAY],
        "time": str(data_dict.get("date") or "").strip(),
        "career_star": _star_count(data_dict.get("career_star")),
        "money_star": _star_count(data_dict.get("money_star")),
        "love_star": _star_count(data_dict.get("love_star")),
        "career_txt": str(data_dict.get("career_txt") or "").strip(),
        "money_txt": str(data_dict.get("money_txt") or "").strip(),
        "love_txt": str(data_dict.get("love_txt") or "").strip(),
        "lucky_color": data_dict.get("lucky_color"),
        "lucky_num": data_dict.get("lucky_num"),
        "lucky_direction": data_dict.get("lucky_direction"),
        "lucky_jewelry": data_dict.get("lucky_jewelry"),
        "lucky_noble": data_dict.get("lucky_noble"),
    }


def _build_sections_html(data_dict: dict[str, Any]) -> str:
    section_data = data_dict.get("section_data")
    sections = data_dict.get("sections")
    ordered: list[str] = []
    if isinstance(sections, (list, tuple)):
        ordered = [str(item or "").strip() for item in sections if str(item or "").strip()]
    if not isinstance(section_data, dict) or not section_data:
        section_data = {schedule_rules.SECTION_DAY: _fallback_day_section(data_dict)}
        ordered = [schedule_rules.SECTION_DAY]
    elif not ordered:
        ordered = [key for key in _SECTION_ORDER if key in section_data]
    parts: list[str] = []
    for kind in ordered:
        section = section_data.get(kind)
        if not isinstance(section, dict):
            continue
        parts.append(_build_section_html(kind, section))
    return "".join(parts)


def _build_dims_html(data_dict: dict[str, Any]) -> str:
    rows: list[str] = []
    for label, key, cls in _DIMENSIONS:
        count = _star_count(data_dict.get(key))
        if count <= 0:
            continue
        pct = int(round(count / 5.0 * 100))
        rows.append(
            f'<div class="dim {cls}">'
            f'<span class="dim-label">{label}</span>'
            f'<span class="dim-bar"><span class="dim-fill" style="width:{pct}%">'
            "</span></span>"
            f'<span class="dim-stars" data-star="{count}">'
            f"{content_utils.format_stars(count)}</span>"
            "</div>"
        )
    if not rows:
        return ""
    return '<div class="dims">' + "".join(rows) + "</div>"


def _build_body_html(data_dict: dict[str, Any]) -> str:
    parts: list[str] = []
    for cls, title, key in _BODY_BLOCKS:
        text = str(data_dict.get(key) or "").strip()
        if not text:
            continue
        parts.append(
            f'<div class="block block-{cls}">'
            f'<h3 class="block-title">{title}</h3>'
            f'<p class="block-text">{_escape(text)}</p>'
            "</div>"
        )
    if not parts:
        return ""
    return '<div class="body">' + "".join(parts) + "</div>"


def _value_or_dash(value: Any) -> str:
    text = str(value or "").strip()
    return _escape(text) if text else "—"


def _day_section(data_dict: dict[str, Any]) -> dict[str, Any]:
    section_data = data_dict.get("section_data")
    if isinstance(section_data, dict):
        day = section_data.get(schedule_rules.SECTION_DAY)
        if isinstance(day, dict):
            return day
    return _fallback_day_section(data_dict)


def _section_field(
    section_data: dict[str, Any],
    kind: str,
    field: str,
    data_dict: dict[str, Any],
    flat_key: str,
) -> str:
    """取指定段字段文本；缺失时回退扁平顶层字段（如 tomorrow_career_txt）。"""
    section = section_data.get(kind)
    if isinstance(section, dict):
        value = str(section.get(field) or "").strip()
        if value:
            return value
    return str(data_dict.get(flat_key) or "").strip()


def _common_replacements(
    data_dict: dict[str, Any],
    *,
    style_key: str,
    background_path: str = "",
    date_str: str = "",
) -> dict[str, str]:
    """共享占位符上下文（内置模板与自定义模板通用）。"""
    day_text = poster.normalize_day(date_str or data_dict.get("date"))
    dates = _date_texts(day_text)
    display = poster.animal_display(
        data_dict.get("animal"),
        data_dict.get("animal_key"),
        data_dict.get("shenxiao"),
        data_dict.get("glyph"),
    )
    scene = str(data_dict.get("scene") or "").strip() or poster.scene_for_sections(
        data_dict.get("sections") or []
    )
    day = _day_section(data_dict)
    section_data = data_dict.get("section_data")
    if not isinstance(section_data, dict):
        section_data = {}

    bg_style = ""
    bg_class = "no-bg"
    data_uri = _background_data_uri(background_path)
    if data_uri:
        bg_style = f"background-image:url({data_uri})"
        bg_class = "has-bg"
    # 画心图：按生肖只注入对应的一张 jpg（base64 data URI）
    art_bg = _art_data_uri(display["key"])

    tomorrow_section = section_data.get(schedule_rules.SECTION_TOMORROW)
    tomorrow_date = (
        str(tomorrow_section.get("time") or "").strip()
        if isinstance(tomorrow_section, dict)
        else ""
    )
    if not tomorrow_date:
        tomorrow_date = str(data_dict.get("tomorrow_date") or "").strip()
    month_section = section_data.get(schedule_rules.SECTION_MONTH)
    month_label = (
        str(month_section.get("time") or "").strip()
        if isinstance(month_section, dict)
        else ""
    )
    if not month_label:
        month_label = str(data_dict.get("month_label") or "").strip()
    stamp_text = display["shenxiao"] or display["name"]

    dims_html = _build_dims_html(data_dict)
    body_html = _build_body_html(data_dict)
    sections_html = _build_sections_html(data_dict)
    rows_html = sections_html or (dims_html + body_html)

    source_text = str(data_dict.get("source") or "").strip() or content_utils.SOURCE_NAME
    stamp = str(data_dict.get("data_time") or dates["date_ymd"]).strip()
    footer_text = (
        f"数据来源：{source_text} ｜ 数据时间：{stamp}"
        if stamp
        else f"数据来源：{source_text}"
    )
    disclaimer = str(data_dict.get("disclaimer") or "").strip() or content_utils.DISCLAIMER

    day_lucky = {
        field: str(day.get(field) or data_dict.get(field) or "").strip()
        for field in (
            "lucky_color",
            "lucky_num",
            "lucky_direction",
            "lucky_jewelry",
            "lucky_noble",
        )
    }

    replacements: dict[str, str] = {
        "style_key": _escape(style_key),
        "bg_class": bg_class,
        "bg_layer_style": _escape(bg_style),
        "animal": _escape(display["name"]),
        "animal_key": _escape(display["key"]),
        "shenxiao": _escape(display["shenxiao"]),
        "glyph": _escape(display["glyph"]),
        "date_ymd": dates["date_ymd"],
        "date_md": dates["date_md"],
        "date_cn": dates["date_cn"],
        "weekday": dates["weekday"],
        "scene_key": _escape(scene),
        "career_star": str(_star_count(day.get("career_star", data_dict.get("career_star"))) or ""),
        "money_star": str(_star_count(day.get("money_star", data_dict.get("money_star"))) or ""),
        "love_star": str(_star_count(day.get("love_star", data_dict.get("love_star"))) or ""),
        "career_stars": content_utils.format_stars(
            day.get("career_star", data_dict.get("career_star"))
        ),
        "money_stars": content_utils.format_stars(
            day.get("money_star", data_dict.get("money_star"))
        ),
        "love_stars": content_utils.format_stars(
            day.get("love_star", data_dict.get("love_star"))
        ),
        "career_txt": _escape(
            str(day.get("career_txt") or data_dict.get("career_txt") or "").strip()
        ),
        "money_txt": _escape(
            str(day.get("money_txt") or data_dict.get("money_txt") or "").strip()
        ),
        "love_txt": _escape(
            str(day.get("love_txt") or data_dict.get("love_txt") or "").strip()
        ),
        "lucky_color": _value_or_dash(day_lucky["lucky_color"]),
        "lucky_num": _value_or_dash(day_lucky["lucky_num"]),
        "lucky_direction": _value_or_dash(day_lucky["lucky_direction"]),
        "lucky_jewelry": _value_or_dash(day_lucky["lucky_jewelry"]),
        "lucky_noble": _value_or_dash(day_lucky["lucky_noble"]),
        "tomorrow_career_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_TOMORROW,
                "career_txt",
                data_dict,
                "tomorrow_career_txt",
            )
        ),
        "tomorrow_money_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_TOMORROW,
                "money_txt",
                data_dict,
                "tomorrow_money_txt",
            )
        ),
        "tomorrow_love_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_TOMORROW,
                "love_txt",
                data_dict,
                "tomorrow_love_txt",
            )
        ),
        "month_total_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_MONTH,
                "total_txt",
                data_dict,
                "month_total_txt",
            )
        ),
        "month_summary_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_MONTH,
                "summary_txt",
                data_dict,
                "month_summary_txt",
            )
        ),
        "month_love_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_MONTH,
                "love_txt",
                data_dict,
                "month_love_txt",
            )
        ),
        "month_career_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_MONTH,
                "career_txt",
                data_dict,
                "month_career_txt",
            )
        ),
        "month_money_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_MONTH,
                "money_txt",
                data_dict,
                "month_money_txt",
            )
        ),
        "month_health_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_MONTH,
                "health_txt",
                data_dict,
                "month_health_txt",
            )
        ),
        "month_advice_txt": _escape(
            _section_field(
                section_data,
                schedule_rules.SECTION_MONTH,
                "advice_txt",
                data_dict,
                "month_advice_txt",
            )
        ),
        "dims_html": dims_html,
        "body_html": body_html,
        "rows_html": rows_html,
        "sections_html": sections_html,
        "source_text": _escape(source_text),
        "data_time": _escape(stamp),
        "footer_text": _escape(footer_text),
        "disclaimer": _escape(disclaimer),
        "art_bg": _escape(art_bg),
        "stamp_text": _escape(stamp_text),
        "tomorrow_date": _escape(tomorrow_date),
        "month_label": _escape(month_label),
    }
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
        data_dict, style_key=key, background_path="", date_str=date_str
    )
    return poster_template.render_placeholders(template, replacements)


def build_poster_html(
    data: dict,
    *,
    background_path: str = "",
    style_name: str = "",
    date_str: str = "",
    data_dir: str = "",
) -> str:
    """把生肖海报数据构建为完整 HTML（纯函数；无 Playwright 环境可单测）。"""
    return _kit().build_poster_html(
        data,
        replacements_builder=_common_replacements,
        style_name=style_name,
        background_path=background_path,
        date_str=date_str,
        provider_dir=data_dir,
    )


def resolve_custom_style(style_name: Any, provider_dir: Any) -> dict[str, Any] | None:
    """按名称解析内容源数据目录下的自定义模板；异常/不存在返回 None。"""
    try:
        return _kit().resolve_custom_style(style_name, provider_dir)
    except Exception:
        return None


def sample_preview_data() -> dict[str, Any]:
    """自定义模板预览用示例数据。"""
    return poster.sample_poster_data()


def _poster_html_filename(
    data: dict[str, Any],
    style_key: str,
    background_path: str,
    day_text: str,
    animal: str,
    *,
    template_digest: str = "",
) -> str:
    digest = poster.poster_digest(
        data, style_key, background_path, day_text, template_digest
    )
    return (
        f"poster_html_{poster.safe_name(day_text, 'day')}_"
        f"{poster.safe_name(animal, 'animal')}_{digest}.png"
    )


async def render_poster_html(
    data: Any,
    *,
    background_path: Any = None,
    out_dir: str = "",
    style_name: str = "",
    date_str: str = "",
    data_dir: str = "",
) -> str | None:
    """渲染生肖 HTML 海报 PNG，返回文件路径；失败 / 缺 Chromium 返回 None（降级纯文字）。"""
    data_dict = data if isinstance(data, dict) else {}
    day_text = poster.normalize_day(date_str or data_dict.get("date"))
    animal = str(data_dict.get("animal") or "").strip()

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
            animal,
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
