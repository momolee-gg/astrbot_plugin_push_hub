"""Web API：海报渲染引擎状态 / 镜像探测 / 安装 / 删除。"""

from __future__ import annotations

import asyncio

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
    async def _web_poster_engine_node_path_get(self):
        """读取用户手动保存的 node 路径及版本（只读，不写文件）。"""
        try:
            info = await asyncio.to_thread(
                engine_install.get_saved_node_path_info, self.data_dir
            )
        except Exception as exc:
            return self._server_error("读取 Node 路径失败", exc)
        return json_response(
            {
                "ok": True,
                "path": str(info.get("path") or ""),
                "version": str(info.get("version") or ""),
            }
        )

    @_web_endpoint
    async def _web_poster_engine_node_path_set(self):
        """校验并保存用户手动指定的 node 路径；空字符串表示清除。"""
        payload, invalid = await self._read_json_object()
        if invalid is not None:
            return invalid
        raw_path = payload.get("path", "")
        if raw_path is None:
            raw_path = ""
        if not isinstance(raw_path, str):
            return json_response(
                {"ok": False, "error": "无效的 node 路径"}, status_code=400
            )
        try:
            result = await asyncio.to_thread(
                engine_install.set_saved_node_path, self.data_dir, raw_path
            )
        except Exception as exc:
            return self._server_error("保存 Node 路径失败", exc)
        if not result.get("ok"):
            return json_response(
                {
                    "ok": False,
                    "error": str(result.get("error") or "保存 Node 路径失败"),
                },
                status_code=400,
            )
        return json_response(
            {
                "ok": True,
                "path": str(result.get("path") or ""),
                "version": str(result.get("version") or ""),
            }
        )

    @_web_endpoint
    async def _web_poster_engine_mirrors(self):
        """检测固定镜像候选的连通性（只读，不写文件、不触发安装）。"""
        try:
            mirrors = await asyncio.to_thread(engine_install.probe_mirrors)
        except Exception as exc:
            return self._server_error("检测镜像连通性失败", exc)
        return json_response({"ok": True, "mirrors": mirrors})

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
            if mirror not in ("auto", *engine_install.PYPI_MIRROR_KEYS):
                return error_response("无效的镜像选项", status_code=400)
        chromium_mirror = "auto"
        if payload.get("chromium_mirror") is not None:
            raw_chromium = payload.get("chromium_mirror")
            if not isinstance(raw_chromium, str):
                return error_response("无效的 Chromium 镜像选项", status_code=400)
            chromium_mirror = raw_chromium.strip().lower() or "auto"
            if chromium_mirror not in (
                "auto",
                *engine_install.CHROMIUM_MIRROR_KEYS,
            ):
                return error_response("无效的 Chromium 镜像选项", status_code=400)
        force = False
        if payload.get("force") is not None:
            raw_force = payload.get("force")
            if not isinstance(raw_force, bool):
                return error_response("无效的 force 参数", status_code=400)
            force = raw_force
        if engine_install.is_installing():
            return json_response({"ok": False, "error": "正在安装中"}, status_code=409)
        started = engine_install.start_install(
            self.data_dir,
            mirror=mirror,
            chromium_mirror=chromium_mirror,
            force=force,
        )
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
