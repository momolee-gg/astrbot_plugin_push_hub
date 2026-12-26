"""海报公共配置：按内容源参数化模板目录、预览目录、路由前缀与默认风格表。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class PosterSpec:
    """单个内容源的海报能力参数。

    最小必需参数：内容源 id + 模板目录 + 预览目录 + 默认风格表；
    其余字段（模板文件映射、尺寸、风格解析器、占位符集合等）按需提供。
    """

    provider_id: str
    template_dir: str
    preview_dir: str
    default_styles: tuple[Mapping[str, Any], ...] = ()
    template_files: Mapping[str, str] = field(default_factory=dict)
    template_sizes: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    canvas_size: tuple[int, int] = (1080, 1440)
    default_style_key: str = ""
    builtin_style_names: tuple[str, ...] = ()
    allowed_preview_keys: tuple[str, ...] = ()
    # 高度随内容自适应的内置风格 key：截图时走 full_page 取内容实际高度
    full_page_keys: tuple[str, ...] = ()
    strict_style_resolver: Callable[[Any], str] | None = None
    loose_style_resolver: Callable[[Any], str] | None = None
    allowed_placeholders: frozenset[str] = frozenset()
    example_template_path: str = ""
    preview_sample_data: Callable[[], dict[str, Any]] | None = None
    custom_preview_html_builder: Callable[..., str] | None = None
    route_prefix: str = ""
    legacy_route_prefixes: tuple[str, ...] = ()
    max_preview_style_len: int = 64
    max_preview_bytes: int = 8 * 1024 * 1024

    @property
    def route_base(self) -> str:
        """通用路由前缀（不含前导斜杠与插件名），默认 poster/<provider_id>。"""
        prefix = str(self.route_prefix or "").strip().strip("/")
        return prefix or f"poster/{self.provider_id}"

    def provider_dir(self, data_dir: Any) -> str:
        """内容源专属数据目录（确保存在；基础目录为空返回空串）。"""
        from ..state import ensure_provider_data_dir

        return ensure_provider_data_dir(data_dir, self.provider_id)
