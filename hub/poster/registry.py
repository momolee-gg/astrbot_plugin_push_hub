"""海报配置注册表：内容源按 provider_id 注册 / 查询 PosterKit。"""

from __future__ import annotations

from .kit import PosterKit
from .spec import PosterSpec

_SPECS: dict[str, PosterSpec] = {}
_KITS: dict[str, PosterKit] = {}


def register_poster(spec: PosterSpec) -> PosterKit:
    """注册内容源海报配置并返回对应 PosterKit（已注册则覆盖）。"""
    kit = PosterKit(spec)
    _SPECS[spec.provider_id] = spec
    _KITS[spec.provider_id] = kit
    return kit


def get_poster_kit(provider_id: str) -> PosterKit:
    pid = str(provider_id or "").strip()
    kit = _KITS.get(pid)
    if kit is None:
        raise KeyError(f"未注册海报配置: {pid}")
    return kit


def get_poster_spec(provider_id: str) -> PosterSpec:
    pid = str(provider_id or "").strip()
    spec = _SPECS.get(pid)
    if spec is None:
        raise KeyError(f"未注册海报配置: {pid}")
    return spec


def has_poster_kit(provider_id: str) -> bool:
    return str(provider_id or "").strip() in _KITS


def poster_specs() -> tuple[PosterSpec, ...]:
    return tuple(_SPECS.values())


def reset_poster_registry() -> None:
    """清空注册表（仅测试使用）。"""
    _SPECS.clear()
    _KITS.clear()
