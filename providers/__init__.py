"""内容源包（providers/<id>/）。

内置测试订阅源位于 providers/test_source.py；油价内容源位于 providers/oil_price/；
星座运势内容源位于 providers/horoscope/；生肖运势内容源位于 providers/zodiac/。
lottery、game_news、ai_news 等 provider 在后续里程碑迁入 / 实现。
"""

from __future__ import annotations


def build_builtin_providers(context=None) -> list:
    """延迟导入内置内容源，避免与 hub.provider 循环导入。"""
    from .horoscope import HoroscopeProvider
    from .oil_price import OilPriceProvider
    from .test_source import TestSourceProvider
    from .zodiac import ZodiacProvider

    return [
        TestSourceProvider(context=context),
        OilPriceProvider(context=context),
        HoroscopeProvider(context=context),
        ZodiacProvider(context=context),
    ]
