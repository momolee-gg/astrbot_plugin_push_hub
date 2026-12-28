"""生肖运势内容源常量：十二生肖编码表、消息形态与默认海报风格。

本模块只放纯常量，不做任何 IO / 联网。
十二生肖为扁平 12 项（不分组）。
"""

from __future__ import annotations

from typing import Any

# ShowAPI 2219-1 生肖编码（sx 查询参数）：中文单字 -> 拼音代码
ANIMAL_CODES: dict[str, str] = {
    "鼠": "shu",
    "牛": "niu",
    "虎": "hu",
    "兔": "tu",
    "龙": "long",
    "蛇": "she",
    "马": "ma",
    "羊": "yang",
    "猴": "hou",
    "鸡": "ji",
    "狗": "gou",
    "猪": "zhu",
}

# 十二生肖展示顺序（鼠牛虎兔龙蛇马羊猴鸡狗猪）
ANIMAL_LABELS: tuple[str, ...] = tuple(ANIMAL_CODES.keys())
ANIMAL_NAMES_BY_CODE: dict[str, str] = {code: label for label, code in ANIMAL_CODES.items()}
DEFAULT_ANIMAL = "鼠"

# 生肖专属 emoji（标题与海报符号）
ANIMAL_EMOJI: dict[str, str] = {
    "鼠": "🐭",
    "牛": "🐮",
    "虎": "🐯",
    "兔": "🐰",
    "龙": "🐉",
    "蛇": "🐍",
    "马": "🐎",
    "羊": "🐑",
    "猴": "🐵",
    "鸡": "🐔",
    "狗": "🐶",
    "猪": "🐷",
}

# 订阅项级消息形态（每个会话 / 订阅项独立选择，至少一种形态）
SEND_MODE_BOTH = "both"
SEND_MODE_TEXT = "text"
SEND_MODE_IMAGE = "image"
SEND_MODES: tuple[str, ...] = (SEND_MODE_BOTH, SEND_MODE_TEXT, SEND_MODE_IMAGE)
SEND_MODE_OPTIONS: tuple[dict[str, str], ...] = (
    {"value": SEND_MODE_BOTH, "label": "文字 + 海报"},
    {"value": SEND_MODE_TEXT, "label": "仅文字"},
    {"value": SEND_MODE_IMAGE, "label": "仅海报"},
)
SEND_MODE_LABELS: dict[str, str] = {
    item["value"]: item["label"] for item in SEND_MODE_OPTIONS
}

# ShowAPI 接口常量
SHOWAPI_HOST = "route.showapi.com"
SHOWAPI_2219_PATH = "/2219-1"

# ======================== 运行时边界与默认值 ========================
QUERY_DAILY_LIMIT_DEFAULT = 10  # 主动查询每日上限默认值
QUERY_DAILY_LIMIT_MIN = 0  # 0 表示不限制
QUERY_DAILY_LIMIT_MAX = 1000
GEN_STYLE_MODES: tuple[str, ...] = ("random", "rotate", "fixed")
DEFAULT_GEN_STYLE_MODE = "random"

# 唯一内置生肖海报风格「十二生肖专属」（12 套生肖视觉随生肖切换，与油价 / 星座分开）；
# 配置 gen_styles 留空 / 非法时使用。
DEFAULT_GEN_STYLES: tuple[dict[str, Any], ...] = (
    {
        "name": "十二生肖专属",
        "enabled": True,
        "prompt": (
            "按生肖主题变化的国风渐变背景，祥云与柔和光晕，生肖纹样暗纹，顶部符号装饰，中部留白"
        ),
    },
)

# ======================== 取数频控常量 ========================
# 串行取数的最小间隔（秒）：避免连续快速调用触发 -1009 频控
FETCH_MIN_INTERVAL_SECONDS = 1.0
# 识别到频控后的退避时长（秒），按序使用
RATE_LIMIT_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 15.0, 45.0)
# 频控重试上限（次数）
RATE_LIMIT_MAX_RETRIES = 3
