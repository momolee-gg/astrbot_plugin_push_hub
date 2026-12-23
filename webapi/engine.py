"""Web API：海报渲染引擎状态 / 安装 / 删除。"""

from __future__ import annotations

from astrbot.api.web import error_response, json_response

from ..hub import engine_install
from .common import _web_endpoint


class WebEngineMixin:
    @_web_endpoint
    async def _web_poster_engine_status(self):
        """海报渲染引擎状态（只读）：不触发安装、不启动浏览器。"""
        try:
            engine = engine_install.engine_status(self.data_dir)
        except Exception as exc:
            return self._server_error("读取渲染引擎状态失败", exc)
        return json_response({"ok": True, "engine": engine})

    @_web_endpoint
    async def _web_poster_engine_install(self):
        """手动下载安装 / 修复渲染引擎：仅用户显式调用时触发后台安装。"""
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        mirror = "auto"
        if payload.get("mirror") is not None:
            raw_mirror = payload.get("mirror")
            if not isinstance(raw_mirror, str):
                return error_response("无效的镜像选项", status_code=400)
            mirror = raw_mirror.strip().lower() or "auto"
            if mirror not in ("auto", "aliyun", "official"):
                return error_response("无效的镜像选项", status_code=400)
        if engine_install.is_installing():
            return json_response({"ok": False, "error": "正在安装中"}, status_code=409)
        started = engine_install.start_install(self.data_dir, mirror=mirror)
        if not started:
            return json_response({"ok": False, "error": "正在安装中"}, status_code=409)
        return json_response({"ok": True, "started": True})

    @_web_endpoint
    async def _web_poster_engine_remove(self):
        """删除已下载的渲染引擎组件（vendor / ms-playwright / 安装临时目录）。"""
        if engine_install.is_installing():
            return json_response(
                {"ok": False, "error": "正在安装中，无法删除"}, status_code=409
            )
        result = engine_install.uninstall_engine_files(self.data_dir)
        if not result.get("ok"):
            detail = "；".join(str(item) for item in (result.get("errors") or []))
            return error_response(
                "删除已下载组件失败" + (f"：{detail}" if detail else ""),
                status_code=500,
            )
        return json_response({"ok": True, **result})
