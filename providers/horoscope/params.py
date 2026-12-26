"""星座运势内容源常量：十二星座编码表、选项分组与默认海报风格。

本模块只放纯常量，不做任何 IO / 联网。
"""

from __future__ import annotations

from typing import Any

# ShowAPI 872-1 星座编码（star 查询参数）
STAR_CODES: dict[str, str] = {
    "白羊座": "baiyang",
    "金牛座": "jinniu",
    "双子座": "shuangzi",
    "巨蟹座": "juxie",
    "狮子座": "shizi",
    "处女座": "chunv",
    "天秤座": "tiancheng",
    "天蝎座": "tianxie",
    "射手座": "sheshou",
    "摩羯座": "mojie",
    "水瓶座": "shuiping",
    "双鱼座": "shuangyu",
}

# 十二星座展示顺序
STAR_LABELS: tuple[str, ...] = tuple(STAR_CODES.keys())
STAR_NAMES_BY_CODE: dict[str, str] = {code: label for label, code in STAR_CODES.items()}
DEFAULT_STAR = "白羊座"

# 按日期分组展示（向导多选分组；覆盖全部 12 个且不重不漏）
STAR_GROUPS: dict[str, tuple[str, ...]] = {
    "春季（3-5月）": ("白羊座", "金牛座", "双子座"),
    "夏季（6-8月）": ("巨蟹座", "狮子座", "处女座"),
    "秋季（9-11月）": ("天秤座", "天蝎座", "射手座"),
    "冬季（12-2月）": ("摩羯座", "水瓶座", "双鱼座"),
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
SHOWAPI_872_PATH = "/872-1"

# ======================== 运行时边界与默认值 ========================
QUERY_DAILY_LIMIT_DEFAULT = 10  # 主动查询每日上限默认值
QUERY_DAILY_LIMIT_MIN = 0  # 0 表示不限制
QUERY_DAILY_LIMIT_MAX = 1000
GEN_STYLE_MODES: tuple[str, ...] = ("random", "rotate", "fixed")
DEFAULT_GEN_STYLE_MODE = "random"

# 唯一内置星座海报风格「十二星座专属」（12 套星座视觉随星座切换，与油价 10 套分开）；配置 gen_styles 留空/非法时使用。
DEFAULT_GEN_STYLES: tuple[dict[str, Any], ...] = (
    {
        "name": "十二星座专属",
        "enabled": True,
        "prompt": (
            "按星座主题变化的渐变夜空背景，星光与柔和光晕，星座连线暗纹，顶部星光装饰，中部留白"
        ),
    },
)
