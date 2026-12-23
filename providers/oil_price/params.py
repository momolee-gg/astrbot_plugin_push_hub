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
WORKDAY_THRESHOLD = 9  # 调价窗口第 9 个工作日门槛
RANGE_WIDTH_THRESHOLD = 250  # 区间宽度阈值（元/吨）
STRANDED_LINE = 50  # 搁浅线（元/吨）
LITER_COEFFICIENTS: dict[str, float] = {
    "92": 0.00079,
    "95": 0.00084,
    "98": 0.00084,
    "0": 0.00085,
}
EVENT_OFFICIAL = "oil_adjust_official"  # 发改委调价公告事件名

# 预测窗口期与自算兜底常量（N3 forecast）
# 口径近似说明：国内汽柴油调价周期为 10 个工作日，本模块工作日仅按周一至周五
# 计算，不扣除法定节假日、不补调休工作日，因此近似周期/工作日进度在长假或
# 调休期间会有偏差；属已知近似口径，不影响窗口日来源（优先机构/ShowAPI 给定日期）。
CYCLE_WORKDAYS = 10  # 一个调价周期近似 10 个工作日（用于官方记录推算下次窗口）
REPOST_GUARD_HOUR = 12  # 窗口日当天此小时之后视为机构文章已在复述上轮结果
PREDICTION_WINDOW_DAYS = 3  # 预测窗口期 = 调价窗口日 D 及前 3 天（D-3 ~ D）
# 预测窗口期默认总天数（含调价窗口日当天）：默认 4 = 调价日前 3 天起至窗口日
DEFAULT_WINDOW_DAYS = PREDICTION_WINDOW_DAYS + 1
SELF_RANGE_WIDTH = 200  # 自算 range 窗宽上限
SELF_DIRECTION_MAX_WIDTH = 250  # 自算窗宽超过则只报方向
RESIDUAL_DEGRADE_THRESHOLD = 300  # 上一轮 |残差| 超过则本轮最高只到 direction
SC_ROLLOVER_MAX_PCT = 0.15  # SC 相邻交易日涨跌幅超过视为换月跳空异常
PRICE_HISTORY_KEEP_DAYS = 60  # history:{province} 最多保留天数
FORECAST_K: dict[str, float] = {
    "brent": 59.9,
    "wti": 59.6,
    "sc": 9.19,
}

# 固定海报基础模板（不暴露给用户编辑）：风格提示词仅描述视觉风格，
# 播报正文由 {content} 占位符自动带入。{style_prompt} 由风格名 + 风格提示词拼接填充。
POSTER_BASE_TEMPLATE = (
    "根据下面的逐行内容，画一张竖版油价信息海报（{province}，{date}）。"
    "整体风格：{style_prompt}。适合手机竖屏查看，要求逐行照抄以下原文，数字与单位不得改动。"
    "排版硬性要求（优先级最高）："
    "①每个油号独占一行，油号名称、大号价格数字、单位「元/升」必须排在同一行，"
    "单位紧跟数字右侧且字号小于数字，严禁把「元/升」换行或拆到数字下方；"
    "②预测涨跌说明放该行右侧或以更小字号附在下方，不得挤压价格与单位；"
    "③原文中的 emoji 换成简洁图标或省略，不添加原文没有的文字和数字；"
    "④文字与背景保持高对比、清晰锐利，不要大面积留白或低对比浅色发白效果。"
    "\n{content}"
)

# 内置 10 套海报风格：
# - 旧 5 套（红色促销 / 晴空卡通 / 米白简约 / 暖彩水彩 / 深蓝夜色）名称匹配
#   poster.POSTER_PALETTES 配色模板，支持 AI 生成无文字背景与装饰插画；
# - 新 5 套（手账种草风 / 汽车杂志风 / 民生提醒风 / 通勤插画风格 / 国潮水墨风）
#   为内置自带背景 HTML 模板，不使用 AI 背景；prompt 仅作简短说明。
# 配置 gen_styles 留空时使用。
DEFAULT_GEN_STYLES: tuple[dict[str, Any], ...] = (
    {
        "name": "红色促销",
        "enabled": True,
        "prompt": (
            "高饱和中国红渐变背景，顶部金色警灯与喇叭装饰，底部加油站与油枪剪影，"
            "金色光斑与斜向射线点缀，醒目促销氛围，中部留白"
        ),
    },
    {
        "name": "晴空卡通",
        "enabled": True,
        "prompt": (
            "明亮天蓝色天空渐变背景，顶部白色云朵与太阳，"
            "底部卡通加油站、小汽车与绿树，圆润可爱的卡通插画风格，中部留白"
        ),
    },
    {
        "name": "米白简约",
        "enabled": True,
        "prompt": (
            "米白色细腻纸感背景，极简留白，顶部与底部细线边框和少量暗红小圆点装饰，"
            "干净克制的极简风格"
        ),
    },
    {
        "name": "暖彩水彩",
        "enabled": True,
        "prompt": (
            "暖橙色水彩晕染背景，柔和笔触与浅黄、橘红水彩斑块，顶部暖色光晕，"
            "底部淡雅绿植水彩插画，中部留白"
        ),
    },
    {
        "name": "深蓝夜色",
        "enabled": True,
        "prompt": (
            "深蓝色夜空渐变背景，金色星点与柔和月光光晕，顶部金色警灯装饰，"
            "底部城市剪影与加油站灯光插画，中部留白"
        ),
    },
    {
        "name": "手账种草风",
        "enabled": True,
        "prompt": "内置 HTML 模板，自带背景与装饰（不使用 AI 背景）",
    },
    {
        "name": "汽车杂志风",
        "enabled": True,
        "prompt": "内置 HTML 模板，自带背景与装饰（不使用 AI 背景）",
    },
    {
        "name": "民生提醒风",
        "enabled": True,
        "prompt": "内置 HTML 模板，自带背景与装饰（不使用 AI 背景）",
    },
    {
        "name": "通勤插画风格",
        "enabled": True,
        "prompt": "内置 HTML 模板，自带背景与装饰（不使用 AI 背景）",
    },
    {
        "name": "国潮水墨风",
        "enabled": True,
        "prompt": "内置 HTML 模板，自带背景与装饰（不使用 AI 背景）",
    },
)

# 内置风格名池（由 DEFAULT_GEN_STYLES 派生，兼容旧引用）
STYLE_POOL: tuple[str, ...] = tuple(item["name"] for item in DEFAULT_GEN_STYLES)

# N4 占位常量：内置疑词模板
DOUBT_TEMPLATES: tuple[str, ...] = (
    "听说{date}油价要调整？",
    "{province}油价又有新变化？",
)
