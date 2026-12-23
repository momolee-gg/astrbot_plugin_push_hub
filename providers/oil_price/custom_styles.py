"""自定义 HTML 海报模板：存储、校验与示例模板读取。

目录结构（位于油价 provider 专属数据目录下）：
- custom_templates/index.json：{"styles": [{name,key,width,height,source_filename,created_at,updated_at}]}
- custom_templates/<key>.html：模板文件
- custom_templates/previews/<key>.png：预览缓存

设计要点：
- key 为 custom_ + md5(名称) 前 10 位十六进制，仅含 [a-z0-9_]；
- 同名上传覆盖模板与元数据（保留 created_at，更新 updated_at）；
- index.json 损坏或缺失时安全降级为空列表；
- 校验拒绝脚本/内嵌框架/对象/嵌入标签与 javascript:，拒绝外链资源引用，
  要求包含 {{rows_html}} 且所有 {{NAME}} 占位符都在
  poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS 支持集合内。
"""

from __future__ import annotations

import copy
import hashlib
import html as html_lib
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import poster, poster_html
from .params import DEFAULT_PROVINCE

CUSTOM_TEMPLATES_DIRNAME = "custom_templates"
INDEX_FILENAME = "index.json"
PREVIEWS_DIRNAME = "previews"

MAX_CUSTOM_STYLES = 50
MAX_NAME_LEN = 40
MAX_HTML_BYTES = 512 * 1024
MIN_HTML_BYTES = 1
MAX_SOURCE_FILENAME_LEN = 120

ALLOWED_CUSTOM_SIZES: tuple[tuple[int, int], ...] = (
    (1080, 1440),
    (1080, 1920),
    (1080, 1080),
    (1440, 1080),
)
DEFAULT_CUSTOM_SIZE: tuple[int, int] = (1080, 1440)

_KEY_RE = re.compile(r"^custom_[a-z0-9_]+$")
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_]+)\}\}")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_CSS_ESCAPE_HEX_RE = re.compile(r"\\([0-9a-fA-F]{1,6})\s?")
_CSS_ESCAPE_CHAR_RE = re.compile(r"\\(.)")
_TAG_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9:-]*)([^>]*)>", re.S)
_EVENT_ATTR_RE = re.compile(r"(?:\s|/)(on[a-z]{2,})\s*=", re.I)

# 违禁标签 / 协议：统一在“去注释 + 实体解码 + CSS 转义解码”后的文本上扫描
_FORBIDDEN_CONTENT: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("<script", re.compile(r"<\s*script\b", re.I)),
    ("<iframe", re.compile(r"<\s*iframe\b", re.I)),
    ("<object", re.compile(r"<\s*object\b", re.I)),
    ("<embed", re.compile(r"<\s*embed\b", re.I)),
    ("javascript:", re.compile(r"javascript\s*:", re.I)),
    ("<meta http-equiv", re.compile(r"<\s*meta\b[^>]*\bhttp-equiv\s*=", re.I | re.S)),
)

_ATTR_URL_RE = re.compile(
    r"\b(src|href|srcset|poster|action|formaction|data|background|xlink:href)"
    r"\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
    re.I,
)
_CSS_URL_RE = re.compile(r"url\(\s*(?:\"([^\"]*)\"|'([^']*)'|([^)]*))\)", re.I)
_CSS_IMPORT_RE = re.compile(
    r"@import\s+(?:url\(\s*)?(?:\"([^\"]*)\"|'([^']*)'|([^\s;\)]+))", re.I
)


class CustomStyleError(Exception):
    """自定义模板校验/保存错误；status_code 供 Web API 直接使用（400/413）。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = str(message or "自定义模板操作失败")
        self.status_code = int(status_code or 400)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def custom_templates_dir(provider_dir: Any) -> str:
    """provider 专属数据目录下的 custom_templates/ 路径；空目录返回空串。"""
    base = str(provider_dir or "").strip()
    if not base:
        return ""
    return os.path.join(base, CUSTOM_TEMPLATES_DIRNAME)


def previews_dir(provider_dir: Any) -> str:
    tdir = custom_templates_dir(provider_dir)
    if not tdir:
        return ""
    return os.path.join(tdir, PREVIEWS_DIRNAME)


def preview_path(provider_dir: Any, key: Any) -> str:
    """自定义模板预览缓存路径 custom_templates/previews/<key>.png。"""
    key_text = str(key or "").strip()
    pdir = previews_dir(provider_dir)
    if not pdir or not _KEY_RE.match(key_text):
        return ""
    return os.path.join(pdir, f"{key_text}.png")


def compute_key(name: Any) -> str:
    """由风格名称生成稳定短哈希 key：custom_ + md5(name)[:10]。"""
    text = str(name or "").strip()
    digest = hashlib.md5(text.encode("utf-8", errors="ignore")).hexdigest()[:10]
    return f"custom_{digest}"


def _sanitize_source_filename(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    if len(text) > MAX_SOURCE_FILENAME_LEN:
        text = text[:MAX_SOURCE_FILENAME_LEN]
    return text


def _sanitize_entry(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    key = str(item.get("key") or "").strip()
    if not name or len(name) > MAX_NAME_LEN or not _KEY_RE.match(key):
        return None
    width = item.get("width", DEFAULT_CUSTOM_SIZE[0])
    height = item.get("height", DEFAULT_CUSTOM_SIZE[1])
    if isinstance(width, bool) or isinstance(height, bool):
        return None
    try:
        width_int = int(width)
        height_int = int(height)
    except (TypeError, ValueError):
        return None
    if width_int <= 0 or height_int <= 0:
        return None
    created_at = str(item.get("created_at") or "").strip()
    updated_at = str(item.get("updated_at") or "").strip()
    if not created_at:
        created_at = updated_at
    if not updated_at:
        updated_at = created_at
    return {
        "name": name,
        "key": key,
        "width": width_int,
        "height": height_int,
        "source_filename": _sanitize_source_filename(item.get("source_filename")),
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _load_index(templates_dir: str) -> list[dict[str, Any]]:
    """读取 index.json；缺失/损坏/结构异常一律安全降级为空列表。"""
    if not templates_dir:
        return []
    path = os.path.join(templates_dir, INDEX_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except Exception:
        return []
    items = raw.get("styles") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    styles: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    seen_keys: set[str] = set()
    for item in items:
        entry = _sanitize_entry(item)
        if not entry:
            continue
        if entry["name"] in seen_names or entry["key"] in seen_keys:
            continue
        seen_names.add(entry["name"])
        seen_keys.add(entry["key"])
        styles.append(entry)
    return styles


def _atomic_write_text(path: str, text: str) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp_path, path)


def _save_index(templates_dir: str, styles: list[dict[str, Any]]) -> None:
    os.makedirs(templates_dir, exist_ok=True)
    payload = {"styles": styles}
    _atomic_write_text(
        os.path.join(templates_dir, INDEX_FILENAME),
        json.dumps(payload, ensure_ascii=False, indent=2),
    )


def _remove_file(path: str) -> None:
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def validate_custom_name(name: Any) -> str:
    """校验风格名称并返回去空白后的名称；非法抛出 CustomStyleError(400)。"""
    if not isinstance(name, str):
        raise CustomStyleError("风格名称必须为字符串", 400)
    text = name.strip()
    if not text:
        raise CustomStyleError("风格名称不能为空", 400)
    if len(text) > MAX_NAME_LEN:
        raise CustomStyleError(f"风格名称不能超过 {MAX_NAME_LEN} 个字符", 400)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise CustomStyleError("风格名称包含非法控制字符", 400)
    builtin_key = poster.resolve_poster_style_key_strict(text)
    if builtin_key:
        raise CustomStyleError(f"风格名称与内置风格冲突：{text}", 400)
    return text


def resolve_dimensions(width: Any = None, height: Any = None) -> tuple[int, int]:
    """规范化画布尺寸（白名单 1080×1440 / 1080×1920 / 1080×1080 / 1440×1080）。"""

    def _coerce(value: Any, default: int, label: str) -> int:
        if value is None or (isinstance(value, str) and not value.strip()):
            return default
        if isinstance(value, bool):
            raise CustomStyleError(f"无效的画布{label}", 400)
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
            return int(value.strip())
        raise CustomStyleError(f"无效的画布{label}", 400)

    width_int = _coerce(width, DEFAULT_CUSTOM_SIZE[0], "宽度")
    height_int = _coerce(height, DEFAULT_CUSTOM_SIZE[1], "高度")
    if (width_int, height_int) not in ALLOWED_CUSTOM_SIZES:
        allowed = "、".join(f"{w}×{h}" for w, h in ALLOWED_CUSTOM_SIZES)
        raise CustomStyleError(
            f"不支持的画布尺寸：{width_int}×{height_int}（仅支持 {allowed}）", 400
        )
    return width_int, height_int


def _decode_css_escapes(text: str) -> str:
    """解码 CSS 反斜杠转义（如 \\75 rl() → url()），仅用于校验扫描。"""

    def _hex(match: re.Match[str]) -> str:
        try:
            code = int(match.group(1), 16)
        except ValueError:
            return match.group(0)
        if 0 < code <= 0x10FFFF:
            return chr(code)
        return ""

    decoded = _CSS_ESCAPE_HEX_RE.sub(_hex, text)
    return _CSS_ESCAPE_CHAR_RE.sub(lambda match: match.group(1), decoded)


def _normalize_for_scan(html: str) -> str:
    """校验统一扫描口径：去 HTML / CSS 注释 → 解码 HTML 实体与 CSS 转义。

    所有校验项（违禁标签、事件属性、外链 / 协议、占位符）都在此结果上执行，
    避免注释误报或实体 / CSS 转义绕过。
    """
    text = _COMMENT_RE.sub("", html)
    text = _CSS_COMMENT_RE.sub("", text)
    for _ in range(2):
        updated = _decode_css_escapes(html_lib.unescape(text))
        if updated == text:
            break
        text = updated
    return text


def _event_attr_hits(scan_text: str) -> list[str]:
    """收集标签内的事件属性名（onerror / onload 等）。"""
    hits: list[str] = []
    for tag in _TAG_RE.finditer(scan_text):
        for match in _EVENT_ATTR_RE.finditer(tag.group(0)):
            name = match.group(1).lower()
            if name not in hits:
                hits.append(name)
    return hits


def _is_allowed_ref(value: str, *, allow_https: bool = False) -> bool:
    """协议白名单：资源仅允许 data: / #；导航链接额外允许 https:。"""
    text = str(value or "").strip()
    if not text:
        return True
    lowered = text.lower()
    if lowered.startswith("data:") or lowered.startswith("#"):
        return True
    if allow_https and lowered.startswith("https:"):
        return True
    return False


def _external_refs(scan_html: str) -> list[str]:
    """收集违规资源引用（属性 / CSS url() / @import）。

    - src / srcset / poster / action / formaction / data / background / xlink:href
      与 CSS url()/@import 仅允许 data: 或 #（自包含，拒绝 http/https/ 相对路径/
      file: 等其它协议）；
    - <a href> 为导航链接，额外允许 https:。
    """
    found: list[str] = []

    def _add(value: str) -> None:
        text = value[:80]
        if text and text not in found:
            found.append(text)

    for tag in _TAG_RE.finditer(scan_html):
        tag_name = tag.group(1).lower()
        for match in _ATTR_URL_RE.finditer(tag.group(0)):
            attr_name = match.group(1).lower()
            value = next((g for g in match.groups()[1:] if g is not None), "")
            value = str(value or "").strip()
            if not value:
                continue
            if attr_name == "srcset" and not value.lower().startswith("data:"):
                pieces = [
                    part.strip().split()[0] for part in value.split(",") if part.strip()
                ]
            else:
                pieces = [value]
            allow_https = tag_name == "a" and attr_name == "href"
            for piece in pieces:
                if not _is_allowed_ref(piece, allow_https=allow_https):
                    _add(piece)
                    break

    for regex in (_CSS_URL_RE, _CSS_IMPORT_RE):
        for match in regex.finditer(scan_html):
            value = next((g for g in match.groups() if g is not None), "")
            value = str(value or "").strip()
            if not value:
                continue
            if not _is_allowed_ref(value):
                _add(value)

    # 兜底：URL 属性之外的裸 file: / 绝对路径不会自动加载，仍按原规则拒绝协议
    for match in re.finditer(r"file:\s*//[^\s\"'<>)]+", scan_html, re.I):
        _add(match.group(0))
    return found


def validate_template_html(html: Any) -> list[str]:
    """校验自定义模板内容，返回中文错误信息列表（空列表表示通过）。"""
    if not isinstance(html, str):
        return ["模板内容必须为字符串"]
    raw_bytes = html.encode("utf-8", errors="ignore")
    if len(raw_bytes) < MIN_HTML_BYTES or not html.strip():
        return ["模板内容不能为空"]
    if len(raw_bytes) > MAX_HTML_BYTES:
        return [f"模板文件过大（{len(raw_bytes)} 字节），最大 512KB"]

    errors: list[str] = []
    scan_html = _normalize_for_scan(html)
    forbidden_hits: list[str] = []
    for label, regex in _FORBIDDEN_CONTENT:
        if regex.search(scan_html):
            forbidden_hits.append(label)
    for attr_name in _event_attr_hits(scan_html):
        forbidden_hits.append(f"事件属性 {attr_name}")
    if forbidden_hits:
        errors.append("模板包含不允许的标签或脚本：" + "、".join(forbidden_hits))

    external = _external_refs(scan_html)
    if external:
        listed = "、".join(external[:3])
        errors.append(f"模板不允许引用外部资源：{listed}")

    names = _PLACEHOLDER_RE.findall(scan_html)
    if "rows_html" not in names:
        errors.append("模板必须包含 {{rows_html}} 占位符")
    unsupported = sorted(
        {name for name in names if name not in poster_html.CUSTOM_TEMPLATE_PLACEHOLDERS}
    )
    if unsupported:
        listed = "、".join("{{" + name + "}}" for name in unsupported)
        errors.append(f"模板包含不支持的占位符：{listed}")
    return errors


def list_styles(provider_dir: Any) -> list[dict[str, Any]]:
    """列出已保存的自定义风格（仅返回模板文件仍存在的条目）。"""
    tdir = custom_templates_dir(provider_dir)
    if not tdir:
        return []
    out: list[dict[str, Any]] = []
    for entry in _load_index(tdir):
        html_path = os.path.join(tdir, f"{entry['key']}.html")
        if not os.path.isfile(html_path):
            continue
        out.append(
            {
                "name": entry["name"],
                "key": entry["key"],
                "width": entry["width"],
                "height": entry["height"],
                "updated_at": entry["updated_at"],
                "source_filename": entry["source_filename"],
            }
        )
    return out


def get_style(provider_dir: Any, name: Any) -> dict[str, Any] | None:
    """按风格名称精确查找自定义模板；不存在或模板文件缺失返回 None。"""
    base = str(provider_dir or "").strip()
    if not base or not isinstance(name, str):
        return None
    name_text = name.strip()
    if not name_text:
        return None
    tdir = custom_templates_dir(base)
    if not tdir:
        return None
    for entry in _load_index(tdir):
        if entry["name"] != name_text:
            continue
        html_path = os.path.join(tdir, f"{entry['key']}.html")
        try:
            if not os.path.isfile(html_path) or os.path.getsize(html_path) <= 0:
                return None
        except OSError:
            return None
        result = dict(entry)
        result["path"] = html_path
        return result
    return None


def get_style_by_key(provider_dir: Any, key: Any) -> dict[str, Any] | None:
    """按 key 精确查找自定义模板；不存在返回 None。"""
    base = str(provider_dir or "").strip()
    key_text = str(key or "").strip()
    if not base or not _KEY_RE.match(key_text):
        return None
    tdir = custom_templates_dir(base)
    if not tdir:
        return None
    for entry in _load_index(tdir):
        if entry["key"] != key_text:
            continue
        html_path = os.path.join(tdir, f"{key_text}.html")
        try:
            if not os.path.isfile(html_path) or os.path.getsize(html_path) <= 0:
                return None
        except OSError:
            return None
        result = dict(entry)
        result["path"] = html_path
        return result
    return None


def save_style(
    provider_dir: Any,
    *,
    name: Any,
    html: Any,
    width: Any = None,
    height: Any = None,
    source_filename: Any = "",
) -> dict[str, Any]:
    """校验并保存自定义模板；同名覆盖保留 created_at。返回含 path 的条目。"""
    base = str(provider_dir or "").strip()
    if not base:
        raise CustomStyleError("数据目录不可用，无法保存自定义模板", 400)
    name_text = validate_custom_name(name)
    width_int, height_int = resolve_dimensions(width, height)
    if not isinstance(html, str):
        raise CustomStyleError("模板内容必须为字符串", 400)
    raw_bytes = html.encode("utf-8", errors="ignore")
    if len(raw_bytes) < MIN_HTML_BYTES or not html.strip():
        raise CustomStyleError("模板内容不能为空", 400)
    if len(raw_bytes) > MAX_HTML_BYTES:
        raise CustomStyleError("模板文件过大，最大 512KB", 413)
    errors = validate_template_html(html)
    if errors:
        raise CustomStyleError("；".join(errors), 400)

    tdir = custom_templates_dir(base)
    os.makedirs(tdir, exist_ok=True)
    styles = _load_index(tdir)
    key = compute_key(name_text)
    existing_index = next(
        (index for index, item in enumerate(styles) if item["name"] == name_text),
        None,
    )
    if existing_index is None:
        if any(item["key"] == key for item in styles):
            raise CustomStyleError("风格标识冲突，请更换风格名称", 400)
        if len(styles) >= MAX_CUSTOM_STYLES:
            raise CustomStyleError(f"自定义风格数量已达上限（{MAX_CUSTOM_STYLES} 个）", 400)

    now = _now_iso()
    created_at = now
    old_key = ""
    if existing_index is not None:
        old_entry = styles[existing_index]
        old_key = str(old_entry.get("key") or "")
        created_at = str(old_entry.get("created_at") or "") or now
    entry = {
        "name": name_text,
        "key": key,
        "width": width_int,
        "height": height_int,
        "source_filename": _sanitize_source_filename(source_filename),
        "created_at": created_at,
        "updated_at": now,
    }
    html_path = os.path.join(tdir, f"{key}.html")
    _atomic_write_text(html_path, html)
    if old_key and old_key != key:
        _remove_file(os.path.join(tdir, f"{old_key}.html"))
        _remove_file(preview_path(base, old_key))
    _remove_file(preview_path(base, key))
    if existing_index is not None:
        styles[existing_index] = entry
    else:
        styles.append(entry)
    _save_index(tdir, styles)
    result = dict(entry)
    result["path"] = html_path
    return result


def delete_style(provider_dir: Any, name: Any) -> bool:
    """按名称删除自定义风格及其模板文件/预览缓存；不存在返回 False。"""
    base = str(provider_dir or "").strip()
    if not base or not isinstance(name, str):
        return False
    name_text = name.strip()
    if not name_text:
        return False
    tdir = custom_templates_dir(base)
    if not tdir:
        return False
    styles = _load_index(tdir)
    index = next(
        (idx for idx, item in enumerate(styles) if item["name"] == name_text),
        None,
    )
    if index is None:
        return False
    removed = styles.pop(index)
    _save_index(tdir, styles)
    key = str(removed.get("key") or "")
    if key and _KEY_RE.match(key):
        _remove_file(os.path.join(tdir, f"{key}.html"))
        _remove_file(preview_path(base, key))
    return True


def example_template_path() -> str:
    """插件包内示例模板文件路径 views/config/custom_template_example.html。"""
    plugin_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    return os.path.join(plugin_root, "views", "config", "custom_template_example.html")


def example_html() -> str:
    """读取起步示例模板 HTML；读取失败返回空串。"""
    try:
        with open(example_template_path(), "r", encoding="utf-8") as handle:
            return handle.read()
    except Exception:
        return ""


# 自定义模板预览用示例数据（非真实行情）：价格与预测为演示占位值，日期由
# sample_preview_data() 按当天动态生成，不写死具体日期。
SAMPLE_PREVIEW_HISTORY_PRICES: tuple[float, ...] = (
    7.72,
    7.78,
    7.84,
    7.81,
    7.90,
    7.96,
    7.99,
)


def _sample_preview_base() -> dict[str, Any]:
    """预览示例数据模板（日期 / 历史点由 sample_preview_data 按当天填充）。"""
    return {
        "province": DEFAULT_PROVINCE,
        "date": "",
        "fuels": [
            {
                "fuel": "92",
                "label": "92号汽油",
                "price": 7.99,
                "badge": "预测 ↓降约 0.24~0.26",
                "badge_kind": "down",
            },
            {
                "fuel": "95",
                "label": "95号汽油",
                "price": 8.49,
                "badge": "预测 ↓降约 0.25~0.28",
                "badge_kind": "down",
            },
            {
                "fuel": "98",
                "label": "98号汽油",
                "price": 9.29,
                "badge": "预测 ↓降约 0.26~0.29",
                "badge_kind": "down",
            },
            {
                "fuel": "0",
                "label": "0号柴油",
                "price": 7.62,
                "badge": "预测 ↓降约 0.24~0.26",
                "badge_kind": "down",
            },
        ],
        "forecast_text": "预计每吨下调约 300–330 元，以发改委公告为准",
        "show_forecast": True,
        "countdown": {
            "text_main": "",
            "text_sub": "天",
            "days": 3,
        },
        "history": [],
        "prediction": {
            "tier": "direction",
            "direction": "down",
            "in_window": True,
            "window_date": "",
            "per_ton_min": 300,
            "per_ton_max": 330,
            "per_liter": {"92": 0.24, "95": 0.25, "98": 0.26, "0": 0.24},
        },
    }


def sample_preview_data() -> dict[str, Any]:
    """自定义模板预览用示例数据：4 油号、历史折线、down 趋势、3 天窗口。

    示例数据（非真实行情）：价格 / 涨跌 / 预测幅度为演示占位值；日期、倒计时
    与历史点日期按今天动态生成，避免写死具体日期。
    """
    today = date.today()
    window = today + timedelta(days=3)
    data = copy.deepcopy(_sample_preview_base())
    data["date"] = today.isoformat()
    data["countdown"] = {
        "text_main": (
            f"{DEFAULT_PROVINCE}：距下次调价窗口（{window.month}月{window.day}日 24时）还有"
        ),
        "text_sub": "天",
        "days": 3,
    }
    count = len(SAMPLE_PREVIEW_HISTORY_PRICES)
    data["history"] = [
        {
            "date": (today - timedelta(days=count - 1 - index)).isoformat(),
            "price": price,
        }
        for index, price in enumerate(SAMPLE_PREVIEW_HISTORY_PRICES)
    ]
    data["prediction"]["window_date"] = window.isoformat()
    return data
