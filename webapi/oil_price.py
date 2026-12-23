"""Web API：油价海报风格预览与自定义模板。"""

from __future__ import annotations

import copy
import os
import re

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from ..hub import htmlshot
from ..hub.state import ensure_provider_data_dir
from .common import _read_data_uri, _web_endpoint

# 油价专属路由 / 展示仍依赖 provider id（拆分前集中在此，避免散落字面量）
OIL_PRICE_PROVIDER_ID = "oil_price"
POSTER_PREVIEW_MAX_STYLE_LEN = 64
POSTER_PREVIEW_MAX_BYTES = 8 * 1024 * 1024
# 内置海报风格预览图 data URI 内存缓存：键为 (路径, mtime_ns, size)，文件变化自动失效
_BUILTIN_PREVIEW_CACHE: dict[tuple[str, int, int], str] = {}


def _poster_preview_path(key: str) -> str:
    """插件包内预置海报风格预览图路径（key 必须已通过白名单校验）。"""
    base_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "views",
        "config",
        "poster_previews",
    )
    return os.path.join(base_dir, f"{key}.png")


def _builtin_preview_data_uri(path: str) -> str:
    """内置预览图 data URI（带内存缓存）；返回内容与逐次读取逐字节一致。"""
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    cache_key = (path, stat.st_mtime_ns, stat.st_size)
    cached = _BUILTIN_PREVIEW_CACHE.get(cache_key)
    if cached is not None:
        return cached
    data_uri = _read_data_uri(path, max_bytes=POSTER_PREVIEW_MAX_BYTES, mime="image/png")
    if not data_uri:
        return ""
    for stale_key in [
        key for key in _BUILTIN_PREVIEW_CACHE if key[0] == path and key != cache_key
    ]:
        _BUILTIN_PREVIEW_CACHE.pop(stale_key, None)
    _BUILTIN_PREVIEW_CACHE[cache_key] = data_uri
    return data_uri


def _poster_preview_style_key(style: str) -> str:
    """把风格名/别名解析为内置海报模板 key；非法或不在白名单返回空串。"""
    from ..providers.oil_price import poster as oil_poster

    strict_resolver = getattr(oil_poster, "resolve_poster_style_key_strict", None)
    resolver = getattr(oil_poster, "resolve_poster_style_key", None)
    if callable(strict_resolver):
        key = strict_resolver(style)
        if not key:
            return ""
    elif callable(resolver):
        key = resolver(style)
    else:
        palette = oil_poster.resolve_palette(style)
        key = palette.get("key") if isinstance(palette, dict) else ""
    key = str(key or "").strip()
    allowed = tuple(getattr(oil_poster, "POSTER_STYLE_KEYS", ()) or ())
    if not key or (allowed and key not in allowed):
        return ""
    if not re.fullmatch(r"[a-z0-9_]+", key):
        return ""
    return key


class OilPriceWebMixin:
    def _oil_price_provider_dir(self) -> str:
        """油价 provider 专属数据目录（与 _render_oil_poster 的 data_dir 一致）。"""
        return ensure_provider_data_dir(self.data_dir, OIL_PRICE_PROVIDER_ID)

    @staticmethod
    def _public_custom_style(entry: dict) -> dict:
        return {
            "name": entry.get("name", ""),
            "key": entry.get("key", ""),
            "width": entry.get("width", 1080),
            "height": entry.get("height", 1440),
            "updated_at": entry.get("updated_at", ""),
            "source_filename": entry.get("source_filename", ""),
        }

    @staticmethod
    def _preview_data_uri_from_file(path: str) -> str:
        """读取预览 PNG 并转为 data URI；超限/为空/失败返回空串。"""
        return _read_data_uri(path, max_bytes=POSTER_PREVIEW_MAX_BYTES, mime="image/png")

    @staticmethod
    def _downscale_preview_png(path: str, target_width: int = 420) -> None:
        """Pillow 可用时把预览图缩至目标宽度；Pillow 不可用或失败保持原图。"""
        tmp_path = path + ".resize.png"
        try:
            from PIL import Image

            with Image.open(path) as image:
                width, height = image.size
                if width <= target_width or width <= 0:
                    return
                new_height = max(1, int(round(height * target_width / width)))
                resized = image.convert("RGB").resize(
                    (target_width, new_height), Image.LANCZOS
                )
                resized.save(tmp_path, format="PNG")
            os.replace(tmp_path, path)
        except Exception:
            try:
                if os.path.isfile(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    @_web_endpoint
    async def _web_oil_price_poster_style_defaults(self):
        """内置默认风格列表（供配置页「恢复默认风格」）。"""
        try:
            from ..providers.oil_price import params as oil_params

            styles = copy.deepcopy([dict(item) for item in oil_params.DEFAULT_GEN_STYLES])
        except Exception as exc:
            return self._server_error("读取默认海报风格失败", exc)
        return json_response({"ok": True, "styles": styles})

    @_web_endpoint
    async def _web_oil_price_custom_style_list(self):
        """自定义海报模板列表。"""
        try:
            from ..providers.oil_price import custom_styles
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("读取自定义模板列表失败", status_code=500)
        try:
            provider_dir = self._oil_price_provider_dir()
            styles = [
                self._public_custom_style(entry)
                for entry in custom_styles.list_styles(provider_dir)
            ]
        except Exception as exc:
            logger.warning(f"[推送中心][web] 读取自定义海报模板列表失败: {exc}")
            return error_response("读取自定义模板列表失败", status_code=500)
        return json_response({"ok": True, "styles": styles})

    @_web_endpoint
    async def _web_oil_price_custom_style_upload(self):
        """上传/覆盖自定义海报模板（JSON：name/html/width?/height?/source_filename?）。"""
        try:
            from ..providers.oil_price import custom_styles
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("保存自定义模板失败", status_code=500)
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        try:
            provider_dir = self._oil_price_provider_dir()
            style = custom_styles.save_style(
                provider_dir,
                name=payload.get("name"),
                html=payload.get("html"),
                width=payload.get("width"),
                height=payload.get("height"),
                source_filename=payload.get("source_filename"),
            )
        except custom_styles.CustomStyleError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 保存自定义海报模板失败: {exc}")
            return error_response("保存自定义模板失败", status_code=500)
        return json_response(
            {
                "ok": True,
                "style": self._public_custom_style(style),
                # 保留字段兼容既有前端 / 测试契约（当前无告警来源，恒为空列表）
                "warnings": [],
            }
        )

    @_web_endpoint
    async def _web_oil_price_custom_style_delete(self):
        """按名称删除自定义海报模板（JSON：name）。"""
        try:
            from ..providers.oil_price import custom_styles
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("删除自定义模板失败", status_code=500)
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip():
            return error_response("缺少风格名称", status_code=400)
        name_text = name.strip()
        try:
            provider_dir = self._oil_price_provider_dir()
            deleted = custom_styles.delete_style(provider_dir, name_text)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 删除自定义海报模板失败: {exc}")
            return error_response("删除自定义模板失败", status_code=500)
        if not deleted:
            return error_response(f"自定义风格不存在: {name_text}", status_code=404)
        return json_response({"ok": True})

    @_web_endpoint
    async def _web_oil_price_custom_style_example(self):
        """返回起步示例模板 HTML。"""
        try:
            from ..providers.oil_price import custom_styles

            html = custom_styles.example_html()
        except Exception as exc:
            return self._server_error("读取示例模板失败", exc)
        if not html:
            return error_response("读取示例模板失败", status_code=500)
        return json_response({"ok": True, "html": html})

    async def _custom_style_preview_payload(self, style: str):
        """自定义模板预览：首次/模板变化时渲染缓存并返回 data URI，失败不抛 500。"""
        try:
            from ..providers.oil_price import custom_styles, poster_html

            provider_dir = self._oil_price_provider_dir()
            if not provider_dir:
                return json_response({"ok": False, "error": "暂无预览", "style": ""})
            entry = custom_styles.get_style(provider_dir, style)
            if entry is None:
                entry = custom_styles.get_style_by_key(provider_dir, style)
            if entry is None:
                return json_response({"ok": False, "error": "暂无预览", "style": ""})
            key = str(entry.get("key") or "")
            try:
                ready = bool(htmlshot.engine_ready(provider_dir))
            except Exception:
                ready = False
            if not ready:
                return json_response(
                    {
                        "ok": False,
                        "error": "安装渲染引擎后可生成预览",
                        "style": key,
                    }
                )
            preview_file = custom_styles.preview_path(provider_dir, key)
            if not preview_file:
                return json_response({"ok": False, "error": "预览生成失败", "style": key})
            template_path = str(entry.get("path") or "")
            cache_ok = False
            try:
                if (
                    os.path.isfile(preview_file)
                    and os.path.getsize(preview_file) > 0
                    and os.path.getmtime(preview_file) >= os.path.getmtime(template_path)
                ):
                    cache_ok = True
            except OSError:
                cache_ok = False
            if not cache_ok:
                os.makedirs(os.path.dirname(preview_file), exist_ok=True)
                template_text = ""
                try:
                    with open(template_path, "r", encoding="utf-8") as fh:
                        template_text = fh.read()
                except OSError:
                    template_text = ""
                if not template_text:
                    return json_response(
                        {"ok": False, "error": "预览生成失败", "style": key}
                    )
                try:
                    sample = custom_styles.sample_preview_data()
                    html_text = poster_html.build_custom_poster_html(
                        template_text,
                        sample,
                        style_key=key,
                        style_name=str(entry.get("name") or style),
                        date_str=str(sample.get("date") or ""),
                    )
                    ok = await htmlshot.render_html_to_png(
                        html_text,
                        preview_file,
                        width=int(entry.get("width") or 1080),
                        height=int(entry.get("height") or 1440),
                        data_dir=provider_dir,
                    )
                except Exception as exc:
                    logger.warning(f"[推送中心][web] 渲染自定义海报预览失败: {exc}")
                    return json_response(
                        {"ok": False, "error": "预览生成失败", "style": key}
                    )
                if (
                    not ok
                    or not os.path.isfile(preview_file)
                    or os.path.getsize(preview_file) <= 0
                ):
                    return json_response(
                        {"ok": False, "error": "预览生成失败", "style": key}
                    )
                self._downscale_preview_png(preview_file, 420)
            data_uri = self._preview_data_uri_from_file(preview_file)
            if not data_uri:
                return json_response({"ok": False, "error": "预览生成失败", "style": key})
            return json_response({"ok": True, "style": key, "data_uri": data_uri})
        except Exception as exc:
            logger.warning(f"[推送中心][web] 生成自定义海报预览失败: {exc}")
            return json_response({"ok": False, "error": "预览生成失败", "style": ""})

    @_web_endpoint
    async def _web_oil_price_poster_preview(self):
        """海报风格预览图（只读）：内置读预置文件，自定义按需生成；异常只返回 ok=False。"""
        style = str(request.query.get("style", "") or "").strip()
        if (
            not style
            or len(style) > POSTER_PREVIEW_MAX_STYLE_LEN
            or "/" in style
            or os.sep in style
            or ".." in style
            or any(ord(ch) < 32 for ch in style)
        ):
            return json_response({"ok": False, "error": "暂无预览", "style": ""})
        try:
            key = _poster_preview_style_key(style)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 解析海报风格预览失败: {exc}")
            key = ""
        if not key:
            return await self._custom_style_preview_payload(style)
        path = _poster_preview_path(key)
        data_uri = _builtin_preview_data_uri(path)
        if not data_uri:
            return json_response({"ok": False, "error": "暂无预览", "style": key})
        return json_response({"ok": True, "style": key, "data_uri": data_uri})
