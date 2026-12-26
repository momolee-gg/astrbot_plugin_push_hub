"""油价内容源常量与内置模板占位（设计文档 §13.3 / §13.4）。

本模块只放纯常量，不做任何 IO / 联网；N3 取数与 N4 文案 / 海报在此之上实现。
"""

from __future__ import annotations

from typing import Any

# 中国大陆 31 个省级行政区简称（按行政区划顺序）
PROVINCES: tuple[str, ...] = (
    "北京",
    "天津",
    "河北",
    "山西",
    "内蒙古",
    "辽宁",
    "吉林",
    "黑龙江",
    "上海",
    "江苏",
    "浙江",
    "安徽",
    "福建",
    "江西",
    "山东",
    "河南",
    "湖北",
    "湖南",
    "广东",
    "广西",
    "海南",
    "重庆",
    "四川",
    "贵州",
    "云南",
    "西藏",
    "陕西",
    "甘肃",
    "青海",
    "宁夏",
    "新疆",
)

# 省级行政区按大区分组（顺序与 PROVINCES 一致，覆盖全部 31 个且不重不漏）
PROVINCE_GROUPS: dict[str, tuple[str, ...]] = {
    "华北": ("北京", "天津", "河北", "山西", "内蒙古"),
    "东北": ("辽宁", "吉林", "黑龙江"),
    "华东": ("上海", "江苏", "浙江", "安徽", "福建", "江西", "山东"),
    "华中": ("河南", "湖北", "湖南"),
    "华南": ("广东", "广西", "海南"),
    "西南": ("重庆", "四川", "贵州", "云南", "西藏"),
    "西北": ("陕西", "甘肃", "青海", "宁夏", "新疆"),
}

# 油号取值与展示标签
FUELS: tuple[str, ...] = ("92", "95", "98", "0")
FUEL_LABELS: dict[str, str] = {
    "92": "92 号汽油",
    "95": "95 号汽油",
    "98": "98 号汽油",
    "0": "0 号柴油",
}

# ======================== 运行时边界与默认值（不可配置，集中声明） ========================
# 以下常量未开放为配置项，改动需同步前端 views/config/index.html 中的提示文案与限制值。
DEFAULT_PROVINCE = "江苏"  # 未指定 / 非法省份时的默认省份
WINDOW_DAYS_MIN = 1  # 预测窗口期（天）下限
WINDOW_DAYS_MAX = 15  # 预测窗口期（天）上限
QUERY_DAILY_LIMIT_DEFAULT = 10  # 即时查询每日上限默认值
QUERY_DAILY_LIMIT_MIN = 0  # 0 表示不限制
QUERY_DAILY_LIMIT_MAX = 1000
EVENT_POLL_SECONDS_DEFAULT = 600  # 事件轮询间隔默认值（秒）
EVENT_POLL_SECONDS_MIN = 60
EVENT_POLL_SECONDS_MAX = 3600
POSTER_HISTORY_LIMIT = 14  # 海报趋势折线最多取最近 N 个价格点
FULL_TANK_LITERS = 50.0  # 加油建议按 50 升油箱估算一箱省额

# ======================== 数据源解析合理区间（越界抛 SourceParseError，不猜值） ========================
MAX_FUEL_PRICE = 50.0  # 单升零售价上限（元/升），超出视为单位/字段错误
MAX_INSTITUTION_RATE_PCT = 30.0  # 原油变化率绝对值上限（%）
MAX_INSTITUTION_PER_TON = 2000.0  # 机构预测每吨调整幅度绝对值上限（元/吨）
MIN_NONZERO_INSTITUTION_PER_TON = 1.0  # 非零幅度下限：落在 (0, 1) 视为误把元/升当元/吨
# 官方调价记录每吨幅度绝对值上限（元/吨）：国内单次调价历史峰值约 1000+ 元/吨，
# 取 5000 作保守上限；超限视为解析失败并跳过该行，不猜值。
MAX_OFFICIAL_PER_TON = 5000.0

# 调价规则常量
STRANDED_LINE = 50  # 搁浅线（元/吨）
LITER_COEFFICIENTS: dict[str, float] = {
    "92": 0.00079,
    "95": 0.00084,
    "98": 0.00084,
    "0": 0.00085,
}
EVENT_OFFICIAL = "oil_adjust_official"  # 发改委调价公告事件名

# 预测窗口期与历史保留常量（N3 forecast）
# 工作日口径接入中国法定节假日与调休上班日（见 holidays 模块，内置 2025 / 2026
# 年国办通知数据，未知年份回退周一至周五）；不影响窗口日来源（优先机构 / ShowAPI
# 给定日期），仅影响由官方记录推算的近似周期与工作日进度。
CYCLE_WORKDAYS = 10  # 一个调价周期近似 10 个工作日（用于官方记录推算下次窗口）
REPOST_GUARD_HOUR = 12  # 窗口日当天此小时之后视为机构文章已在复述上轮结果
PREDICTION_WINDOW_DAYS = 3  # 预测窗口期 = 调价窗口日 D 及前 3 天（D-3 ~ D）
# 预测窗口期默认总天数（含调价窗口日当天）：默认 4 = 调价日前 3 天起至窗口日
DEFAULT_WINDOW_DAYS = PREDICTION_WINDOW_DAYS + 1
PRICE_HISTORY_KEEP_DAYS = 60  # history:{province} 最多保留天数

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

# 唯一内置海报风格「油价牌价」（key=oil_board，750 宽、高度自适应，自带背景与装饰）；
# 配置 gen_styles 留空 / 非法 / 残留旧风格时使用。
DEFAULT_GEN_STYLES: tuple[dict[str, Any], ...] = (
    {
        "name": "油价牌价",
        "enabled": True,
        "prompt": "内置 HTML 模板，自带背景与装饰（不使用 AI 背景）",
    },
)
