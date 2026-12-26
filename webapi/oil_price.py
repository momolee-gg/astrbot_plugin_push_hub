"""Web API：海报风格预览与自定义模板（按内容源参数化 + 油价兼容路由）。

- PosterWebMixin：通用实现，方法接收 provider_id，按内容源参数查 hub.poster 注册表；
- OilPriceWebMixin：油价旧路由（oil-price/*）薄封装，保持路径 / 响应完全兼容；
- 路由前缀（poster/<provider_id> 与旧 oil-price）在 main.py 注册。
"""

from __future__ import annotations

import os

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from ..hub import htmlshot
from ..hub.poster import preview as poster_preview
from ..hub.poster.custom import CustomStyleError
from ..hub.poster.template import read_custom_template
from ..hub.state import ensure_provider_data_dir
from .common import _read_data_uri, _web_endpoint

# 油价专属路由 / 展示仍依赖 provider id（拆分前集中在此，避免散落字面量）
OIL_PRICE_PROVIDER_ID = "oil_price"
POSTER_PREVIEW_MAX_STYLE_LEN = 64
POSTER_PREVIEW_MAX_BYTES = 8 * 1024 * 1024


def _poster_kit(provider_id: str):
    """按内容源 id 取公共海报 Kit（未注册时抛 KeyError）。"""
    from ..hub.poster.registry import get_poster_kit

    return get_poster_kit(provider_id)


def _poster_preview_path(key: str, provider_id: str = OIL_PRICE_PROVIDER_ID) -> str:
    """插件包内预置海报风格预览图路径（key 必须已通过白名单校验）。"""
    if provider_id == OIL_PRICE_PROVIDER_ID:
        base_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "views",
            "config",
            "poster_previews",
        )
        return os.path.join(base_dir, f"{key}.png")
    return _poster_kit(provider_id).builtin_preview_path(key)


def _builtin_preview_data_uri(path: str) -> str:
    """内置预览图 data URI（带内存缓存）；返回内容与逐次读取逐字节一致。"""
    return poster_preview.read_builtin_preview_data_uri(
        path, max_bytes=POSTER_PREVIEW_MAX_BYTES
    )


def _poster_preview_style_key(style: str) -> str:
    """把风格名/别名解析为内置海报模板 key；非法或不在白名单返回空串。"""
    return _poster_kit(OIL_PRICE_PROVIDER_ID).preview_style_key(style)


class PosterWebMixin:
    """海报 Web API 通用实现：每个方法按 provider_id 参数化。"""

    def _poster_route_handler(self, handler_name: str, provider_id: str):
        """生成绑定 provider_id 的无参路由处理器（供 main 注册通用路由）。"""
        method = getattr(self, handler_name)

        async def handler():
            return await method(provider_id)

        handler.__name__ = f"{handler_name.lstrip('_')}_{provider_id}"
        handler.__qualname__ = handler.__name__
        return handler

    def _poster_provider_dir(self, provider_id: str) -> str:
        """内容源专属数据目录（与渲染时的 data_dir 口径一致）。"""
        return ensure_provider_data_dir(self.data_dir, provider_id)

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
        poster_preview.downscale_png(path, target_width)

    @_web_endpoint
    async def _poster_style_defaults(self, provider_id: str):
        """内置默认风格列表（供配置页「恢复默认风格」与内置风格名白名单）。"""
        try:
            kit = _poster_kit(provider_id)
            styles = kit.default_styles()
            payload = {"ok": True, "styles": styles}
            builtin_names = list(kit.builtin_style_names())
            if builtin_names:
                payload["builtin_names"] = builtin_names
        except Exception as exc:
            return self._server_error("读取默认海报风格失败", exc)
        return json_response(payload)

    @_web_endpoint
    async def _poster_custom_style_list(self, provider_id: str):
        """自定义海报模板列表。"""
        try:
            kit = _poster_kit(provider_id)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("读取自定义模板列表失败", status_code=500)
        try:
            provider_dir = self._poster_provider_dir(provider_id)
            styles = [
                self._public_custom_style(entry)
                for entry in kit.list_custom_styles(provider_dir)
            ]
        except Exception as exc:
            logger.warning(f"[推送中心][web] 读取自定义海报模板列表失败: {exc}")
            return error_response("读取自定义模板列表失败", status_code=500)
        return json_response({"ok": True, "styles": styles})

    @_web_endpoint
    async def _poster_custom_style_upload(self, provider_id: str):
        """上传/覆盖自定义海报模板（JSON：name/html/width?/height?/source_filename?）。"""
        try:
            kit = _poster_kit(provider_id)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("保存自定义模板失败", status_code=500)
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        try:
            provider_dir = self._poster_provider_dir(provider_id)
            style = kit.save_custom_style(
                provider_dir,
                name=payload.get("name"),
                html=payload.get("html"),
                width=payload.get("width"),
                height=payload.get("height"),
                source_filename=payload.get("source_filename"),
            )
        except CustomStyleError as exc:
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
    async def _poster_custom_style_delete(self, provider_id: str):
        """按名称删除自定义海报模板（JSON：name）。"""
        try:
            kit = _poster_kit(provider_id)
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
            provider_dir = self._poster_provider_dir(provider_id)
            deleted = kit.delete_custom_style(provider_dir, name_text)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 删除自定义海报模板失败: {exc}")
            return error_response("删除自定义模板失败", status_code=500)
        if not deleted:
            return error_response(f"自定义风格不存在: {name_text}", status_code=404)
        return json_response({"ok": True})

    @_web_endpoint
    async def _poster_custom_style_example(self, provider_id: str):
        """返回起步示例模板 HTML。"""
        try:
            kit = _poster_kit(provider_id)
            html = kit.example_html()
        except Exception as exc:
            return self._server_error("读取示例模板失败", exc)
        if not html:
            return error_response("读取示例模板失败", status_code=500)
        return json_response({"ok": True, "html": html})

    async def _custom_style_preview_payload(
        self, style: str, provider_id: str = OIL_PRICE_PROVIDER_ID
    ):
        """自定义模板预览：首次/模板变化时渲染缓存并返回 data URI，失败不抛 500。"""
        try:
            kit = _poster_kit(provider_id)
            provider_dir = self._poster_provider_dir(provider_id)
            if not provider_dir:
                return json_response({"ok": False, "error": "暂无预览", "style": ""})
            entry = kit.get_custom_style(provider_dir, style)
            if entry is None:
                entry = kit.get_custom_style_by_key(provider_dir, style)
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
            preview_file = kit.custom_preview_path(provider_dir, key)
            if not preview_file:
                return json_response({"ok": False, "error": "预览生成失败", "style": key})
            template_path = str(entry.get("path") or "")
            cache_ok = poster_preview.preview_cache_ready(preview_file, template_path)
            if not cache_ok:
                os.makedirs(os.path.dirname(preview_file), exist_ok=True)
                template_text = read_custom_template(template_path)
                if not template_text:
                    return json_response(
                        {"ok": False, "error": "预览生成失败", "style": key}
                    )
                try:
                    sample = kit.sample_preview_data()
                    html_text = kit.build_custom_preview_html(
                        template_text,
                        sample,
                        style_key=key,
                        style_name=str(entry.get("name") or style),
                        date_str=str(sample.get("date") or ""),
                    )
                    canvas_w, canvas_h = kit.canvas_size
                    ok = await htmlshot.render_html_to_png(
                        html_text,
                        preview_file,
                        width=int(entry.get("width") or canvas_w),
                        height=int(entry.get("height") or canvas_h),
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
    async def _poster_preview(self, provider_id: str):
        """海报风格预览图（只读）：内置读预置文件，自定义按需生成；异常只返回 ok=False。"""
        style = str(request.query.get("style", "") or "").strip()
        try:
            kit = _poster_kit(provider_id)
            max_len = int(kit.max_preview_style_len or POSTER_PREVIEW_MAX_STYLE_LEN)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载海报配置失败: {exc}")
            return json_response({"ok": False, "error": "暂无预览", "style": ""})
        if (
            not style
            or len(style) > max_len
            or "/" in style
            or os.sep in style
            or ".." in style
            or any(ord(ch) < 32 for ch in style)
        ):
            return json_response({"ok": False, "error": "暂无预览", "style": ""})
        try:
            if provider_id == OIL_PRICE_PROVIDER_ID:
                key = _poster_preview_style_key(style)
            else:
                key = kit.preview_style_key(style)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 解析海报风格预览失败: {exc}")
            key = ""
        if not key:
            return await self._custom_style_preview_payload(style, provider_id)
        if provider_id == OIL_PRICE_PROVIDER_ID:
            path = _poster_preview_path(key)
        else:
            path = _poster_preview_path(key, provider_id)
        data_uri = _builtin_preview_data_uri(path)
        if not data_uri:
            return json_response({"ok": False, "error": "暂无预览", "style": key})
        return json_response({"ok": True, "style": key, "data_uri": data_uri})


class OilPriceWebMixin(PosterWebMixin):
    """油价海报 Web API（保留 oil-price/* 旧路由与入口方法名兼容）。"""

    def _oil_price_provider_dir(self) -> str:
        """油价 provider 专属数据目录（与 _render_oil_poster 的 data_dir 一致）。"""
        return self._poster_provider_dir(OIL_PRICE_PROVIDER_ID)

    @_web_endpoint
    async def _web_oil_price_poster_style_defaults(self):
        """内置默认风格列表（供配置页「恢复默认风格」）。"""
        return await self._poster_style_defaults(OIL_PRICE_PROVIDER_ID)

    @_web_endpoint
    async def _web_oil_price_custom_style_list(self):
        """自定义海报模板列表。"""
        return await self._poster_custom_style_list(OIL_PRICE_PROVIDER_ID)

    @_web_endpoint
    async def _web_oil_price_custom_style_upload(self):
        """上传/覆盖自定义海报模板（JSON：name/html/width?/height?/source_filename?）。"""
        return await self._poster_custom_style_upload(OIL_PRICE_PROVIDER_ID)

    @_web_endpoint
    async def _web_oil_price_custom_style_delete(self):
        """按名称删除自定义海报模板（JSON：name）。"""
        return await self._poster_custom_style_delete(OIL_PRICE_PROVIDER_ID)

    @_web_endpoint
    async def _web_oil_price_custom_style_example(self):
        """返回起步示例模板 HTML。"""
        return await self._poster_custom_style_example(OIL_PRICE_PROVIDER_ID)

    @_web_endpoint
    async def _web_oil_price_poster_preview(self):
        """海报风格预览图（只读）：内置读预置文件，自定义按需生成；异常只返回 ok=False。"""
        return await self._poster_preview(OIL_PRICE_PROVIDER_ID)
