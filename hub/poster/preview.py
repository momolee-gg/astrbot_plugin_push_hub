"""海报预览图公共件：data URI 读取缓存、缓存就绪判断与可选缩放。"""

from __future__ import annotations

import base64
import os

BUILTIN_PREVIEW_MAX_BYTES = 8 * 1024 * 1024

# 内置预览图 data URI 内存缓存：键为 (路径, mtime_ns, size)，文件变化自动失效
_BUILTIN_PREVIEW_CACHE: dict[tuple[str, int, int], str] = {}


def read_data_uri(
    path: str,
    *,
    max_bytes: int = BUILTIN_PREVIEW_MAX_BYTES,
    mime: str = "image/png",
) -> str:
    """把本地文件转成 data URI；不存在 / 为空 / 超限 / 读取失败返回空串。"""
    if not path:
        return ""
    try:
        if not os.path.isfile(path):
            return ""
        size = os.path.getsize(path)
        if size <= 0 or size > max_bytes:
            return ""
        with open(path, "rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError:
        return ""
    if not data or len(data) > max_bytes:
        return ""
    resolved_mime = mime or "image/png"
    return f"data:{resolved_mime};base64,{base64.b64encode(data).decode('ascii')}"


def read_builtin_preview_data_uri(
    path: str, *, max_bytes: int = BUILTIN_PREVIEW_MAX_BYTES
) -> str:
    """内置预览图 data URI（带内存缓存）；返回内容与逐次读取逐字节一致。"""
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    cache_key = (path, stat.st_mtime_ns, stat.st_size)
    cached = _BUILTIN_PREVIEW_CACHE.get(cache_key)
    if cached is not None:
        return cached
    data_uri = read_data_uri(path, max_bytes=max_bytes, mime="image/png")
    if not data_uri:
        return ""
    for stale_key in [
        key for key in _BUILTIN_PREVIEW_CACHE if key[0] == path and key != cache_key
    ]:
        _BUILTIN_PREVIEW_CACHE.pop(stale_key, None)
    _BUILTIN_PREVIEW_CACHE[cache_key] = data_uri
    return data_uri


def preview_cache_ready(preview_file: str, template_path: str) -> bool:
    """预览缓存是否仍有效（存在且不早于模板文件修改时间）。"""
    try:
        return (
            os.path.isfile(preview_file)
            and os.path.getsize(preview_file) > 0
            and os.path.getmtime(preview_file) >= os.path.getmtime(template_path)
        )
    except OSError:
        return False


def downscale_png(path: str, target_width: int = 420) -> None:
    """Pillow 可用时把预览图缩至目标宽度；Pillow 不可用或失败保持原图。"""
    tmp_path = path + ".resize.png"
    try:
        from PIL import Image

        with Image.open(path) as image:
            width, height = image.size
            if width <= target_width or width <= 0:
                return
            new_height = max(1, int(round(height * target_width / width)))
            resized = image.convert("RGB").resize((target_width, new_height), Image.LANCZOS)
            resized.save(tmp_path, format="PNG")
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.isfile(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
