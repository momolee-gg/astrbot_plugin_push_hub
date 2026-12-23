"""油价 provider 公共配置 / 类型转换工具（单一实现）。

集中布尔、整数与预测窗口天数解析，避免此前 `_to_bool` / `_cfg_bool` /
`_to_enabled` 与 `_window_days` / `_normalize_window_days` 多套并存、语义分叉。
本模块只做纯函数转换，不读写配置也不做 IO。
"""

from __future__ import annotations

from typing import Any

from .params import DEFAULT_WINDOW_DAYS, WINDOW_DAYS_MAX, WINDOW_DAYS_MIN

_TRUE_TEXT = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_TEXT = frozenset({"0", "false", "no", "off", "n", ""})


def to_bool(value: Any, default: bool = True) -> bool:
    """把配置/参数值规范化成布尔值。

    - True / False 原样返回；None 回退 default；
    - 字符串：1/true/yes/on/y 为真，0/false/no/off/n/空串为假，未知非空串为真；
    - 其它类型走 bool(value)。
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_TEXT:
            return True
        if text in _FALSE_TEXT:
            return False
        return True
    return bool(value)


def to_int(value: Any, default: int) -> tuple[bool, int]:
    """严格整数解析（仅 int 与整数字符串）；返回 (是否成功, 值)。"""
    if isinstance(value, bool):
        return False, default
    if isinstance(value, int):
        return True, value
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit() or (text[0] in "+-" and text[1:].isdigit())):
            return True, int(text)
    return False, default


def normalize_window_days(value: Any = None) -> int:
    """预测窗口期天数：缺失或非法回退默认 4，数值夹在 1..15。"""
    if isinstance(value, bool) or value is None:
        return DEFAULT_WINDOW_DAYS
    if isinstance(value, int):
        span = value
    elif isinstance(value, float) and value.is_integer():
        span = int(value)
    elif isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        span = int(value.strip())
    else:
        return DEFAULT_WINDOW_DAYS
    return max(WINDOW_DAYS_MIN, min(WINDOW_DAYS_MAX, span))
