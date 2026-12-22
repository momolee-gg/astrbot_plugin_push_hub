"""文案与多语言（占位）：当前仅返回调用方提供的默认中文文案。"""

from __future__ import annotations


def t(key: str, default: str | None = None, **_kwargs: object) -> str:
    return default if default is not None else key
