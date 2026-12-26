"""星座 HTML/CSS 模板海报渲染（Chromium 截图，失败回退 Pillow）。

- 唯一内置模板 poster_templates/starry_gold.html（十二星座专属：750 宽手机竖屏适配、高度随内容自适应）；
- 海报按推送场景展示全部段落：Python 侧生成各段 section HTML 填入 {{sections_html}}，
  星图 SVG 按星座坐标表生成填入 {{constellation_svg}}；
- 纯函数 build_poster_html 负责数据 → 完整 HTML（无 Playwright/Pillow 环境可单测）；
- render_poster_html 负责落盘缓存并调用公共 PosterKit.render_poster_html 截图（full_page 自适应高度）；
- 任意失败返回 None，由调用方回退纯文字。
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

_TEMPLATE_FILES: dict[str, str] = {
    "starry_gold": "starry_gold.html",
}

# 模板渲染基准视口：750 宽 × 750 基准高（截图按内容实际高度 full_page 截取）
TEMPLATE_SIZES: dict[str, tuple[int, int]] = {
    key: poster.style_size(key) for key in poster.POSTER_STYLE_KEYS
}

# 自定义模板契约：允许用户上传模板使用的占位符集合（供 custom 校验与示例共用）
CUSTOM_TEMPLATE_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "style_key",
        "bg_class",
        "bg_layer_style",
        "star",
        "sign_key",
        "scene",
        "scene_key",
        "glyph",
        "sign_en",
        "sign_element",
        "sign_range",
        "constellation_svg",
        "date_ymd",
        "date_md",
        "date_cn",
        "weekday",
        "summary_star",
        "summary_stars",
        "general_txt",
        "notice",
        "love_star",
        "love_stars",
        "love_txt",
        "work_star",
        "work_stars",
        "work_txt",
        "money_star",
        "money_stars",
        "money_txt",
        "dims_html",
        "body_html",
        "rows_html",
        "sections_html",
        "lucky_color",
        "lucky_num",
        "lucky_direction",
        "lucky_time",
        "grxz",
        "source_text",
        "data_time",
        "footer_text",
        "disclaimer",
    }
)

_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("综合", "summary_star", "dim-summary"),
    ("爱情", "love_star", "dim-love"),
    ("事业", "work_star", "dim-work"),
    ("财运", "money_star", "dim-money"),
)

_BODY_BLOCKS: tuple[tuple[str, str, str], ...] = (
    ("general", "综合解读", "general_txt"),
    ("notice", "今日提醒", "notice"),
    ("love", "爱情运势", "love_txt"),
    ("work", "事业运势", "work_txt"),
    ("money", "财运运势", "money_txt"),
)

_SECTION_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("爱情指数", "love_star", "love_txt"),
    ("事业指数", "work_star", "work_txt"),
    ("财运指数", "money_star", "money_txt"),
)

_SECTION_ORDER: tuple[str, ...] = (
    schedule_rules.SECTION_DAY,
    schedule_rules.SECTION_TOMORROW,
    schedule_rules.SECTION_WEEK,
    schedule_rules.SECTION_MONTH,
)

_DAY_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("吉利方位", "lucky_direction"),
    ("吉时", "lucky_time"),
    ("贵人星座", "grxz"),
)
_WEEK_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("幸运日期", "lucky_day"),
    ("贵人星座", "grxz"),
    ("小人星座", "xrxz"),
)
_MONTH_LUCKY_FIELDS: tuple[tuple[str, str], ...] = (
    ("幸运色", "lucky_color"),
    ("幸运数字", "lucky_num"),
    ("吉利方位", "lucky_direction"),
    ("贵人星座", "grxz"),
    ("缘分星座", "yfxz"),
    ("小人星座", "xrxz"),
)


def _kit():
    """星座海报公共 Kit（懒加载，避免模块导入期循环）。"""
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
    """星级展示：固定 5 位 ★☆（与用户模板 stars() 一致）。"""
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
        logger.warning(f"[推送中心][horoscope] 读取 HTML 海报背景失败: {exc}")
        return ""
    if not raw:
        return ""
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{_image_mime(path)};base64,{encoded}"


def _constellation_svg(sign_key: Any) -> str:
    """按星座 key 生成示意星图 SVG（坐标与连线照用户模板 CONSTELLATIONS）。"""
    key = str(sign_key or "").strip()
    constellation = poster.CONSTELLATIONS.get(key)
    if not constellation:
        return ""
    stars_coords = constellation.get("stars") or []
    lines = "".join(
        f'<line x1="{stars_coords[pair[0]][0]}" y1="{stars_coords[pair[0]][1]}" '
        f'x2="{stars_coords[pair[1]][0]}" y2="{stars_coords[pair[1]][1]}"/>'
        for pair in (constellation.get("lines") or [])
    )
    main = constellation.get("main")
    dots = "".join(
        f'<circle cx="{point[0]}" cy="{point[1]}" r="{6.5 if index == main else 4}"/>'
        for index, point in enumerate(stars_coords)
    )
    return (
        '<svg class="constellation" viewBox="0 0 320 230" '
        'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        f'<g fill="none" stroke="currentColor" stroke-width="2" opacity=".85">{lines}</g>'
        f'<g fill="currentColor">{dots}</g></svg>'
    )


def _lucky_entries(kind: str, section: dict[str, Any]) -> list[tuple[str, str]]:
    """段落幸运项 [(label, value)]：优先用数据里的 lucky 列表，缺失按段规则回退。"""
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
    if kind == schedule_rules.SECTION_WEEK:
        fields = _WEEK_LUCKY_FIELDS
    elif kind == schedule_rules.SECTION_MONTH:
        fields = _MONTH_LUCKY_FIELDS
    else:
        fields = _DAY_LUCKY_FIELDS
    return [(label, str(section.get(field) or "").strip()) for label, field in fields]


def _build_section_html(kind: str, section: Any) -> str:
    """单段运势 section HTML（class 名与用户模板一致）。"""
    data = section if isinstance(section, dict) else {}
    tag = str(data.get("tag") or schedule_rules.SECTION_LABELS.get(kind, kind)).strip()
    time_text = str(data.get("time") or "").strip()
    parts: list[str] = [f'<section class="sec sec-{_escape(kind)}">']
    parts.append(
        '<div class="sec-head">'
        f'<span class="sec-tag">{_escape(tag)}</span>'
        f'<span class="sec-range">{_escape(time_text)}</span>'
        "</div>"
    )
    notice = str(data.get("notice") or "").strip()
    if notice:
        parts.append(
            '<div class="notice"><span class="notice-lbl">提醒</span>'
            f"<span>{_escape(notice)}</span></div>"
        )
    summary = _star_count(data.get("summary_star"))
    if summary > 0:
        parts.append(
            '<div class="overall-row"><span class="lbl">综合指数</span>'
            f'<span class="stars">{_stars(summary)}</span></div>'
        )
    general = str(data.get("general_txt") or "").strip()
    if general:
        parts.append(f'<p class="txt"><b>综合解读</b>{_escape(general)}</p>')
    for label, star_key, txt_key in _SECTION_DIMENSIONS:
        count = _star_count(data.get(star_key))
        text_value = str(data.get(txt_key) or "").strip()
        if count <= 0 and not text_value:
            continue
        pct = int(round(count / 5.0 * 100))
        dim = (
            '<div class="dim">'
            '<div class="dim-head">'
            f'<span class="dim-lbl">{label}</span>'
            f'<span class="dim-stars">{_stars(count)}</span>'
            f'<span class="dim-bar"><i style="width:{pct}%"></i></span>'
            "</div>"
        )
        if text_value:
            dim += f'<p class="txt">{_escape(text_value)}</p>'
        dim += "</div>"
        parts.append(dim)
    if kind == schedule_rules.SECTION_WEEK:
        health = str(data.get("health_txt") or "").strip()
        if health:
            parts.append(
                '<div class="extra">'
                f'<p class="txt"><b>健康运势</b>{_escape(health)}</p>'
                "</div>"
            )
    if kind == schedule_rules.SECTION_MONTH:
        advantage = str(data.get("month_advantage") or "").strip()
        weakness = str(data.get("month_weakness") or "").strip()
        if advantage or weakness:
            extra_parts: list[str] = []
            if advantage:
                extra_parts.append(
                    f'<p class="txt"><b>本月优势</b>{_escape(advantage)}</p>'
                )
            if weakness:
                extra_parts.append(f'<p class="txt"><b>本月弱势</b>{_escape(weakness)}</p>')
            parts.append('<div class="extra">' + "".join(extra_parts) + "</div>")
    lucky = _lucky_entries(kind, data)
    if lucky:
        parts.append(
            '<div class="lucky" '
            f'style="grid-template-columns:repeat({len(lucky)},minmax(0,1fr))">'
        )
        for label, value in lucky:
            display = _escape(value) if value else "—"
            parts.append(
                '<div class="lucky-item">'
                f'<span class="lucky-lbl">{_escape(label)}</span>'
                f'<span class="lucky-val">{display}</span>'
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
        "notice": str(data_dict.get("notice") or "").strip(),
        "summary_star": _star_count(data_dict.get("summary_star")),
        "general_txt": str(data_dict.get("general_txt") or "").strip(),
        "love_star": _star_count(data_dict.get("love_star")),
        "love_txt": str(data_dict.get("love_txt") or "").strip(),
        "work_star": _star_count(data_dict.get("work_star")),
        "work_txt": str(data_dict.get("work_txt") or "").strip(),
        "money_star": _star_count(data_dict.get("money_star")),
        "money_txt": str(data_dict.get("money_txt") or "").strip(),
        "lucky_color": data_dict.get("lucky_color"),
        "lucky_num": data_dict.get("lucky_num"),
        "lucky_direction": data_dict.get("lucky_direction"),
        "lucky_time": data_dict.get("lucky_time"),
        "grxz": data_dict.get("grxz"),
    }


def _build_sections_html(data_dict: dict[str, Any]) -> str:
    section_data = data_dict.get("section_data")
    sections = data_dict.get("sections")
    ordered: list[str] = []
    if isinstance(sections, (list, tuple)):
        ordered = [str(item or "").strip() for item in sections if str(item or "").strip()]
    if not ordered:
        ordered = [key for key in _SECTION_ORDER if key in (section_data or {})]
    if not isinstance(section_data, dict) or not section_data:
        section_data = {schedule_rules.SECTION_DAY: _fallback_day_section(data_dict)}
        ordered = [schedule_rules.SECTION_DAY]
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


def _common_replacements(
    data_dict: dict[str, Any],
    *,
    style_key: str,
    background_path: str = "",
    date_str: str = "",
) -> dict[str, str]:
    """共享占位符上下文（内置模板与自定义模板通用）。"""
    star = str(data_dict.get("star") or "").strip()
    day_text = poster.normalize_day(date_str or data_dict.get("date"))
    dates = _date_texts(day_text)
    meta = poster.sign_meta(star)
    sign_key = str(data_dict.get("sign_key") or meta.get("key") or "").strip()
    if not meta.get("key") and sign_key:
        for candidate in poster.SIGN_META.values():
            if candidate.get("key") == sign_key:
                meta = dict(candidate)
                break
    glyph = (meta.get("glyph") or "") + ("︎" if meta.get("glyph") else "")
    scene = str(data_dict.get("scene") or "").strip() or poster.scene_for_sections(
        data_dict.get("sections") or []
    )
    day = _day_section(data_dict)
    summary_value = day.get("summary_star", data_dict.get("summary_star"))

    bg_style = ""
    bg_class = "no-bg"
    data_uri = _background_data_uri(background_path)
    if data_uri:
        bg_style = f"background-image:url({data_uri})"
        bg_class = "has-bg"

    dims_html = _build_dims_html(data_dict)
    body_html = _build_body_html(data_dict)
    rows_html = dims_html + body_html
    sections_html = _build_sections_html(data_dict)
    constellation_svg = _constellation_svg(sign_key)

    source_text = str(data_dict.get("source") or "").strip() or content_utils.SOURCE_NAME
    stamp = str(data_dict.get("data_time") or dates["date_ymd"]).strip()
    footer_text = (
        f"数据来源：{source_text} ｜ 数据时间：{stamp}"
        if stamp
        else f"数据来源：{source_text}"
    )
    disclaimer = str(data_dict.get("disclaimer") or "").strip() or content_utils.DISCLAIMER

    replacements: dict[str, str] = {
        "style_key": _escape(style_key),
        "bg_class": bg_class,
        "bg_layer_style": _escape(bg_style),
        "star": _escape(star),
        "sign_key": _escape(sign_key),
        "scene": _escape(scene),
        "scene_key": _escape(scene),
        "glyph": glyph,
        "sign_en": _escape(meta.get("en") or ""),
        "sign_element": _escape(meta.get("el") or ""),
        "sign_range": _escape(meta.get("range") or ""),
        "constellation_svg": constellation_svg,
        "date_ymd": dates["date_ymd"],
        "date_md": dates["date_md"],
        "date_cn": dates["date_cn"],
        "weekday": dates["weekday"],
        "summary_star": str(_star_count(summary_value) or ""),
        "summary_stars": _stars(summary_value),
        "general_txt": _escape(str(data_dict.get("general_txt") or "").strip()),
        "notice": _escape(str(data_dict.get("notice") or "").strip()),
        "dims_html": dims_html,
        "body_html": body_html,
        "rows_html": rows_html,
        "sections_html": sections_html,
        "lucky_color": _value_or_dash(data_dict.get("lucky_color")),
        "lucky_num": _value_or_dash(data_dict.get("lucky_num")),
        "lucky_direction": _value_or_dash(data_dict.get("lucky_direction")),
        "lucky_time": _value_or_dash(data_dict.get("lucky_time")),
        "grxz": _value_or_dash(data_dict.get("grxz")),
        "source_text": _escape(source_text),
        "data_time": _escape(stamp),
        "footer_text": _escape(footer_text),
        "disclaimer": _escape(disclaimer),
    }
    for dim_key, star_key, txt_key in (
        ("love", "love_star", "love_txt"),
        ("work", "work_star", "work_txt"),
        ("money", "money_star", "money_txt"),
    ):
        count = _star_count(data_dict.get(star_key))
        replacements[star_key] = str(count or "")
        replacements[f"{dim_key}_stars"] = content_utils.format_stars(count)
        replacements[txt_key] = _escape(str(data_dict.get(txt_key) or "").strip())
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
    """把星座海报数据构建为完整 HTML（纯函数；无 Playwright/Pillow 环境可单测）。"""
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
    star: str,
    *,
    template_digest: str = "",
) -> str:
    digest = poster.poster_digest(
        data, style_key, background_path, day_text, template_digest
    )
    return (
        f"poster_html_{poster.safe_name(day_text, 'day')}_"
        f"{poster.safe_name(star, 'star')}_{digest}.png"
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
    """渲染星座 HTML 海报 PNG，返回文件路径；失败 / 缺 Chromium 返回 None。"""
    data_dict = data if isinstance(data, dict) else {}
    day_text = poster.normalize_day(date_str or data_dict.get("date"))
    star = str(data_dict.get("star") or "").strip()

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
            star,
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
