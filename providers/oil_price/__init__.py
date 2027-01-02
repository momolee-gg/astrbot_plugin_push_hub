"""油价内容源（id=oil_price）：各省成品油价格播报与调价提醒。

已接入 N3 取数与预测引擎（sources.py / forecast.py）与 N4a 文案模板（content.py）；
build() 产出常规播报 / 月度走势文本兜底（海报由 N4b 实现）；支持窗口期强制每日触发
（force_due）与 /油价、/调价窗口 即时查询（含每日配额）。
"""

from __future__ import annotations

import os
import tempfile
from datetime import date, datetime, timedelta
from typing import Any

from astrbot.api import logger

from ...hub import htmlshot
from ...hub.commands import CommandReply
from ...hub.models import Capabilities, ConfigField, ParamSpec, normalize_time_hhmm
from ...hub.provider import (
    BuildContext,
    CommandSpec,
    Content,
    Event,
    Health,
    ProviderError,
    Schedule,
)
from ...hub.state import ensure_provider_data_dir
from ...hub.subscription import active_items_for_actor, format_schedule
from . import charts, poster_html, sources
from .config_utils import normalize_window_days
from .config_utils import to_bool as _to_bool
from .config_utils import to_int as _to_int
from .content import (
    DEFAULT_COUNTDOWN_TEXT,
    DEFAULT_FORECAST_TEXT,
    DEFAULT_PROVINCE,
    FORECAST_OFF_TEXT,
    _forecast_summary_line,
    _fuel_forecast_suffix,
    _fuel_price,
    _official_adjust_phrase,
    _resolve_window_date,
    build_fuel_advice,
    build_price_query_text,
    build_window_query_text,
    coerce_date,
    format_monthly_fallback_text,
    format_official_text,
    format_regular_text,
    history_prices,
    make_forecast_key,
    make_monthly_key,
    make_official_key,
    make_regular_key,
    monthly_summary,
)
from .forecast import (
    DEFAULT_INST_SOURCES,
    INST_SOURCE_VALUES,
    _approx_cycle,
    normalize_inst_sources,
    run_forecast,
    update_price_history,
)
from .params import (
    DEFAULT_GEN_STYLES,
    DEFAULT_WINDOW_DAYS,
    EVENT_OFFICIAL,
    EVENT_POLL_SECONDS_DEFAULT,
    EVENT_POLL_SECONDS_MAX,
    EVENT_POLL_SECONDS_MIN,
    FUEL_LABELS,
    FUELS,
    LITER_COEFFICIENTS,
    POSTER_HISTORY_LIMIT,
    PROVINCE_GROUPS,
    PROVINCES,
    QUERY_DAILY_LIMIT_DEFAULT,
    QUERY_DAILY_LIMIT_MAX,
    QUERY_DAILY_LIMIT_MIN,
    SEND_MODE_BOTH,
    SEND_MODE_IMAGE,
    SEND_MODE_LABELS,
    SEND_MODE_OPTIONS,
    SEND_MODE_TEXT,
    SEND_MODES,
    WINDOW_DAYS_MAX,
    WINDOW_DAYS_MIN,
)

GEN_STYLE_MODES = ("rotate", "fixed")
INST_SOURCE_LABELS = {
    "bendibao": "本地宝（默认最高）",
    "sci99": "卓创资讯官网",
    "jlc": "金联创官网",
    "longzhong": "隆众资讯价格中心",
}
INST_SOURCES = [
    {"label": INST_SOURCE_LABELS[value], "value": value} for value in INST_SOURCE_VALUES
]

_KINDS = (
    {"label": "油价播报", "value": "regular"},
    {"label": "调价公告", "value": "official", "trigger": "event"},
    {"label": "月度走势", "value": "monthly"},
)
_KIND_VALUES = tuple(item["value"] for item in _KINDS)
# 向导输入匹配时允许剥离的省级行政区划后缀
_ADMIN_SUFFIXES = (
    "特别行政区",
    "维吾尔自治区",
    "壮族自治区",
    "回族自治区",
    "自治区",
    "省",
    "市",
)


def _previous_month_key(day: date) -> str:
    """返回 day 的上一个自然月（YYYY-MM）；1 月跨年取上年 12 月。"""
    if day.month <= 1:
        return f"{day.year - 1:04d}-12"
    return f"{day.year:04d}-{day.month - 1:02d}"


# 已下线的 10 套内置风格（显示名与 key），读取期从 gen_styles 里剔除；
# 不在此列的名字视为用户自定义模板，保留。
_LEGACY_STYLE_NAMES = frozenset(
    {
        "红色促销",
        "晴空卡通",
        "米白简约",
        "暖彩水彩",
        "深蓝夜色",
        "手账种草风",
        "汽车杂志风",
        "民生提醒风",
        "通勤插画风格",
        "国潮水墨风",
        "red_promo",
        "sky_cartoon",
        "cream_minimal",
        "warm_watercolor",
        "deep_night",
        "planner_journal",
        "auto_magazine",
        "livelihood_notice",
        "commute_illustration",
        "ink_guochao",
    }
)


def _monthly_trend(history: Any, year_month: str, fuel: str) -> dict[str, Any] | None:
    """月度走势块数据（规格 §3：trend{year_month,high,low,start,end,diff,direction}）。

    只用 history 里该月该油号已有的首末 / 最高 / 最低四个数，不编造逐日曲线；
    无数据返回 None（渲染层出「暂无历史价格数据」占位块）。
    """
    summary = monthly_summary(history, year_month, fuel=fuel)
    if not isinstance(summary, dict):
        return None
    try:
        high = round(float(summary.get("max")), 2)
        low = round(float(summary.get("min")), 2)
        start = round(float(summary.get("start")), 2)
        end = round(float(summary.get("end")), 2)
    except (TypeError, ValueError):
        return None
    diff = round(end - start, 2)
    if diff > 0:
        direction = "up"
        diff_text = f"涨 {abs(diff):.2f}"
    elif diff < 0:
        direction = "down"
        diff_text = f"跌 {abs(diff):.2f}"
    else:
        direction = "flat"
        diff_text = "持平 0.00"
    return {
        "year_month": str(summary.get("year_month") or year_month),
        "fuel": str(summary.get("fuel") or fuel),
        "fuel_label": str(FUEL_LABELS.get(str(fuel), f"{fuel} 号汽油")),
        "high": high,
        "low": low,
        "start": start,
        "end": end,
        "diff": diff,
        "direction": direction,
        # 附加：可直接展示的文案（渲染层可选用）
        "diff_text": diff_text,
        "count": summary.get("count"),
    }


def _fuel_short_label(fuel: str) -> str:
    """油号短标签（海报价目表与油号数字拼接展示）：92 → 汽油 / 0 → 柴油。"""
    full = str(FUEL_LABELS.get(str(fuel)) or "").replace(" ", "")
    for suffix in ("汽油", "柴油"):
        if full.endswith(suffix):
            return suffix
    return full or f"{fuel}号"


def _fuel_badge(fuel: str, prediction: Any) -> tuple[str, str]:
    """价目表涨跌列：返回 (涨跌文案, 方向)。

    - 文案只放数字 / 「搁浅」，箭头与「预测 / 公告」前缀由渲染层按 badge_kind 推导；
    - 只有方向、没有幅度时文案为空（涨跌列只给箭头）。
    """
    tier = str((prediction or {}).get("tier") or "")
    direction = (prediction or {}).get("direction")
    if tier in ("", "countdown") or direction is None:
        return "", "neutral"
    kind = str(direction) if str(direction) in ("up", "down", "flat") else "neutral"
    if str(direction) == "flat":
        return "搁浅", "flat"
    if tier not in ("range", "official"):
        return "", kind
    coefficient = LITER_COEFFICIENTS.get(str(fuel))
    per_ton_min = (prediction or {}).get("per_ton_min")
    per_ton_max = (prediction or {}).get("per_ton_max")
    if (
        coefficient is not None
        and per_ton_min is not None
        and per_ton_max is not None
        and not isinstance(per_ton_min, bool)
        and not isinstance(per_ton_max, bool)
    ):
        try:
            low, high = sorted(
                (
                    abs(float(per_ton_min)) * coefficient,
                    abs(float(per_ton_max)) * coefficient,
                )
            )
        except (TypeError, ValueError):
            low = high = None
        if low is not None and high is not None and round(low, 4) != round(high, 4):
            return f"{low:.2f}~{high:.2f}", kind
    per_liter = (prediction or {}).get("per_liter")
    value = per_liter.get(str(fuel)) if isinstance(per_liter, dict) else None
    if value is not None and not isinstance(value, bool):
        try:
            return f"{abs(float(value)):.2f}", kind
        except (TypeError, ValueError):
            pass
    per_ton = (prediction or {}).get("per_ton")
    if coefficient is not None and per_ton is not None and not isinstance(per_ton, bool):
        try:
            return f"{abs(float(per_ton)) * coefficient:.2f}", kind
        except (TypeError, ValueError):
            pass
    return "", kind


class OilPriceProvider:
    """各省成品油价格播报与调价提醒内容源（N2 契约骨架）。"""

    id = "oil_price"
    name = "油价"
    description = "各省成品油价格播报与调价提醒"
    capabilities = Capabilities(
        text=True,
        image=True,
        gen_prompt=True,
        instant_query=True,
        event_trigger=True,
    )
    params = [
        ParamSpec(
            name="kind",
            label="播报类型",
            type="multiselect",
            options=[dict(item) for item in _KINDS],
            default=["regular"],
            required=True,
            hint="可多选油价内容类型（调价公告按事件推送且只推送一条）",
        ),
        ParamSpec(
            name="province",
            label="省份",
            type="multiselect",
            options=list(PROVINCES),
            default=[DEFAULT_PROVINCE],
            required=True,
            hint="可多选省份：直接回复省份名（如：浙江），或回复序号；回复 更多 翻页",
            groups={name: list(items) for name, items in PROVINCE_GROUPS.items()},
        ),
        ParamSpec(
            name="fuels",
            label="油号",
            type="multiselect",
            options=list(FUELS),
            default=["92", "95", "98"],
            required=True,
            hint="可多选：92 / 95 / 98 / 0",
        ),
        ParamSpec(
            name="send_mode",
            label="消息形态",
            type="select",
            options=[dict(item) for item in SEND_MODE_OPTIONS],
            default=SEND_MODE_BOTH,
            required=False,
            hint="每个订阅项可单独选择：文字 + 海报 / 仅文字 / 仅海报",
        ),
    ]
    default_schedule = Schedule(frequency="daily", time_hhmm="09:00")
    events: list[str] = [EVENT_OFFICIAL]
    config_fields = [
        ConfigField(
            name="app_key",
            label="行情接口密钥（ShowAPI appKey）",
            type="string",
            default="",
            secret=True,
            required=True,
            section="数据源",
            hint=(
                "必填：到 https://www.showapi.com/ 注册并创建应用后获取 appKey，"
                "用于查询各省实时油价；未填写则油价数据不可用"
            ),
        ),
        ConfigField(
            name="inst_sources",
            label="调价预测来源",
            type="list",
            default=list(DEFAULT_INST_SOURCES),
            options=[dict(item) for item in INST_SOURCES],
            section="数据源",
            hint=(
                "可多选并调整顺序（提交顺序即优先级，越靠前越优先，"
                "默认 本地宝 → 卓创 → 金联创）；前面的来源失败会自动降级到后面的，"
                "全部移除时回退默认顺序。"
                "本地宝会按天自动发现当轮文章地址并缓存，无需填写 URL；"
                "可选隆众资讯价格中心（接口自动抓取，无需登录）；"
                "开启『校验调价来源』时会用官网（卓创 / 金联创，以及已选的隆众）"
                "交叉校验与兜底，本地宝与官网不一致或缺少字段时采用官网值。"
            ),
            widget="priority_list",
        ),
        ConfigField(
            name="inst_verify",
            label="校验调价来源",
            type="bool",
            default=True,
            section="数据源",
            hint=(
                "用卓创资讯 / 金联创 / 隆众官网交叉校验本地宝机构值；"
                "数值不一致或本地宝缺少字段时采用官网值作为预测依据。"
            ),
        ),
        ConfigField(
            name="forecast_enable",
            label="启用调价预测",
            type="bool",
            default=True,
            section="预测",
            hint="窗口期内按机构预测输出调价幅度 / 区间与每升估算",
        ),
        ConfigField(
            name="window_days",
            label="预测窗口期（天）",
            type="int",
            default=DEFAULT_WINDOW_DAYS,
            minimum=WINDOW_DAYS_MIN,
            maximum=WINDOW_DAYS_MAX,
            section="预测",
            hint=(
                "含调价窗口日当天共 N 天，默认 4 = 调价日前 3 天起至调价窗口日；"
                "窗口期内正常播报展示预测、生成海报；开启『窗口期强制推送』时"
                "未到订阅周几也会按订阅时刻额外推送"
            ),
        ),
        ConfigField(
            name="query_daily_limit",
            label="每日查询上限",
            type="int",
            default=QUERY_DAILY_LIMIT_DEFAULT,
            minimum=QUERY_DAILY_LIMIT_MIN,
            maximum=QUERY_DAILY_LIMIT_MAX,
            section="数据源",
            hint=(
                "即时查询（/油价、/调价窗口、/调价预测）每天允许的最大调用次数（0-1000）；"
                "0 表示不限制；查询成功后才计入次数，失败不消耗"
            ),
        ),
        ConfigField(
            name="event_poll_seconds",
            label="事件轮询间隔（秒）",
            type="int",
            default=EVENT_POLL_SECONDS_DEFAULT,
            minimum=EVENT_POLL_SECONDS_MIN,
            maximum=EVENT_POLL_SECONDS_MAX,
            section="数据源",
            hint=(
                "调度器轮询调价公告等事件的间隔秒数（60-3600，默认 600）；"
                "由调度器读取 providers.oil_price.event_poll_seconds 生效"
            ),
        ),
        ConfigField(
            name="gen_styles",
            label="海报风格",
            type="objects",
            default=[dict(item) for item in DEFAULT_GEN_STYLES],
            section="海报",
            hint=(
                "内置唯一风格「油价牌价」（750px 宽、高度随内容自适应，自带背景与装饰）；"
                "支持上传自定义 HTML 模板；旧版 10 套风格已下线，残留旧名称会回退默认风格；"
                "误删可点「恢复默认风格」。修改后请点击保存配置生效。"
            ),
        ),
        ConfigField(
            name="gen_style_mode",
            label="风格选择方式",
            type="select",
            default="rotate",
            options=list(GEN_STYLE_MODES),
            section="海报",
            hint="rotate 轮换启用的风格 / fixed 固定使用第一个启用的风格",
        ),
    ]

    def __init__(self, context: Any = None) -> None:
        self.context = context
        self._last_error: str | None = None
        # 调度器调用 force_due 前注入的 ProviderState（用于 window_cache 缓存）
        self.force_state: Any = None
        # 调度器调用 force_due 前注入的 provider 配置（用于 window_days 等）
        self.force_config: Any = None
        # 调度器调用 force_due 前注入的实例级取数共享缓存（跨 tick 复用）
        self.force_fetch_share: Any = None
        # 最近一次 build / poll_events 传入的 ProviderState（重试 / 缓存命中路径兜底）
        self._render_state: Any = None
        # 最近一次 build_prompt 选中的海报风格名
        self._selected_style: str = ""

    # ======================== 配置读取与校验 ========================

    @staticmethod
    def _window_days(config: Any) -> int:
        """预测窗口期天数：委托 config_utils.normalize_window_days（1..15，默认 4）。"""
        raw = config.get("window_days") if isinstance(config, dict) else None
        return normalize_window_days(raw)

    def _config_section(self, data: Any) -> dict:
        """从单个配置字典取出本 provider 的覆盖键值（配置读取单一口径）。

        优先级：`providers.<id>` 段优先；否则把含任一配置字段的扁平字典视为
        本 provider 配置；均不匹配返回空字典。
        """
        if not isinstance(data, dict):
            return {}
        providers = data.get("providers")
        if isinstance(providers, dict):
            section = providers.get(self.id)
            if isinstance(section, dict):
                return section
        field_names = {field.name for field in self.config_fields}
        if any(key in data for key in field_names):
            return data
        return {}

    def _merge_defaults(self, *layers: Any) -> dict:
        """字段默认值 + 依次覆盖各配置层（后面的层优先）。"""
        values = {field.name: field.default for field in self.config_fields}
        for layer in layers:
            section = self._config_section(layer)
            for key in values:
                if key in section:
                    values[key] = section[key]
        return values

    def _config_values(self) -> dict:
        """当前配置值（context / context.config 两层合并，缺失回退字段默认）。"""
        context = self.context
        layers: list[Any] = []
        if isinstance(context, dict):
            layers.append(context)
        ctx_config = getattr(context, "config", None) if context is not None else None
        if isinstance(ctx_config, dict):
            layers.append(ctx_config)
        return self._merge_defaults(*layers)

    def _effective_config(self, ctx: BuildContext) -> dict:
        """单次构建配置：ctx.config 优先，缺失回退 context 配置与字段默认。"""
        return self._config_for(ctx)

    def health(self, config: Any = None) -> Health:
        values = self._config_values()
        if isinstance(config, dict):
            section = self._config_section(config)
            for key in values:
                if key in section:
                    values[key] = section[key]
        app_key = str(values.get("app_key") or "").strip()
        missing: list[str] = []
        if not app_key:
            missing.append("行情接口密钥（ShowAPI appKey）")
        if missing:
            return Health(ready=False, detail="缺少配置：" + "、".join(missing))
        if self._last_error:
            return Health(ready=False, detail=f"最近一次调用失败：{self._last_error}")
        return Health(ready=True, detail="配置就绪")

    def validate_config(self, values: dict) -> tuple[dict, list[str]]:
        raw = values if isinstance(values, dict) else {}
        errors: list[str] = []
        clean: dict = {}

        # app_key 必填但允许留空保存（兼容首次未配置，仅 health 提示不可用）
        clean["app_key"] = str(raw.get("app_key", "") or "")

        raw_sources = raw.get("inst_sources", list(DEFAULT_INST_SOURCES))
        if raw_sources is None:
            raw_sources = []
        if isinstance(raw_sources, str):
            raw_sources = [raw_sources]
        if not isinstance(raw_sources, (list, tuple)):
            errors.append("调价预测来源：必须是选项列表")
            raw_sources = []
        clean["inst_sources"] = normalize_inst_sources(raw_sources)

        clean["inst_verify"] = _to_bool(raw.get("inst_verify", True), True)
        clean["forecast_enable"] = _to_bool(raw.get("forecast_enable", True), True)

        window_ok, window_days = _to_int(
            raw.get("window_days", DEFAULT_WINDOW_DAYS), DEFAULT_WINDOW_DAYS
        )
        if not window_ok or window_days < WINDOW_DAYS_MIN or window_days > WINDOW_DAYS_MAX:
            errors.append("预测窗口期：应为 1-15 的整数")
            window_days = DEFAULT_WINDOW_DAYS
        clean["window_days"] = window_days

        limit_ok, limit = _to_int(
            raw.get("query_daily_limit", QUERY_DAILY_LIMIT_DEFAULT),
            QUERY_DAILY_LIMIT_DEFAULT,
        )
        if not limit_ok or limit < QUERY_DAILY_LIMIT_MIN or limit > QUERY_DAILY_LIMIT_MAX:
            errors.append("每日查询上限：应为 0-1000 的整数")
            limit = QUERY_DAILY_LIMIT_DEFAULT
        clean["query_daily_limit"] = limit

        poll_ok, poll_seconds = _to_int(
            raw.get("event_poll_seconds", EVENT_POLL_SECONDS_DEFAULT),
            EVENT_POLL_SECONDS_DEFAULT,
        )
        if (
            not poll_ok
            or poll_seconds < EVENT_POLL_SECONDS_MIN
            or poll_seconds > EVENT_POLL_SECONDS_MAX
        ):
            errors.append("事件轮询间隔：应为 60-3600 的整数")
            poll_seconds = EVENT_POLL_SECONDS_DEFAULT
        clean["event_poll_seconds"] = poll_seconds

        raw_styles = raw.get("gen_styles", [])
        if raw_styles is None:
            raw_styles = []
        if not isinstance(raw_styles, list):
            errors.append("海报风格：必须是对象列表")
            raw_styles = []
        styles: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for item in raw_styles:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            if not name or not prompt or name in seen_names:
                continue
            seen_names.add(name)
            styles.append(
                {
                    "name": name,
                    "prompt": prompt,
                    "enabled": _to_bool(item.get("enabled", True), True),
                }
            )
        # 全部非法 / 留空时回退内置唯一风格，避免空数组导致无风格可用
        if not styles:
            styles = [dict(item) for item in DEFAULT_GEN_STYLES]
        clean["gen_styles"] = styles

        style_mode = str(raw.get("gen_style_mode", "rotate") or "").strip()
        if style_mode not in GEN_STYLE_MODES:
            errors.append("风格选择方式：可选值为 rotate / fixed")
            style_mode = "rotate"
        clean["gen_style_mode"] = style_mode

        return clean, errors

    def normalize_config_values(self, values: dict) -> dict:
        """读取期归一化已存配置：剔除已下线的 10 套内置风格，保留自定义模板条目。

        只影响配置读取 / 渲染使用的值，不改写已存配置；下次保存时按清洗结果落盘。
        清空后回退内置唯一风格「油价牌价」。
        """
        data = dict(values) if isinstance(values, dict) else {}
        raw = data.get("gen_styles")
        kept: list[dict[str, Any]] = []
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                # 旧内置风格已下线；其余名字（自定义模板）原样保留
                if not name or name in _LEGACY_STYLE_NAMES:
                    continue
                kept.append(dict(item))
        data["gen_styles"] = kept or [dict(item) for item in DEFAULT_GEN_STYLES]
        return data

    # ======================== 订阅向导多选展开 ========================

    @staticmethod
    def _as_values(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, (list, tuple, set)):
            items = list(raw)
        else:
            items = [raw]
        values: list[str] = []
        for item in items:
            text = "" if item is None else str(item).strip()
            if text and text not in values:
                values.append(text)
        return values

    def expand_subscribe_params(self, params: dict) -> list[dict]:
        """把向导多选的 kind/province 展开成若干「单值」参数组合。"""
        source = dict(params) if isinstance(params, dict) else {}
        raw_kinds = self._as_values(source.get("kind"))
        kinds = [value for value in _KIND_VALUES if value in raw_kinds]
        if not kinds:
            kinds = ["regular"]
        raw_provinces = self._as_values(source.get("province"))
        provinces = [value for value in raw_provinces if value in PROVINCES]
        if not provinces:
            provinces = [DEFAULT_PROVINCE]
        variants: list[dict] = []
        for kind in kinds:
            if kind == "official":
                # 调价公告与省份无关：只保留一条，避免多省重复推送公告
                variant = dict(source)
                variant["kind"] = kind
                variant["province"] = provinces[0]
                variants.append(variant)
                continue
            for province in provinces:
                variant = dict(source)
                variant["kind"] = kind
                variant["province"] = province
                variants.append(variant)
        return variants

    @staticmethod
    def _kind_label(kind: str) -> str:
        for item in _KINDS:
            if item["value"] == kind:
                return str(item.get("label") or kind)
        return kind

    @classmethod
    def _send_mode(cls, params: Any) -> str:
        """从订阅参数取消息形态；缺省 / 非法回退「文字 + 海报」（兼容旧订阅项）。"""
        data = params if isinstance(params, dict) else {}
        raw = str(data.get("send_mode") or "").strip()
        return raw if raw in SEND_MODES else SEND_MODE_BOTH

    def variant_summary(
        self,
        params: dict,
        frequency: str,
        weekdays: list[int] | None = None,
        time_hhmm: str = "",
    ) -> str | None:
        """确认页单条订阅项摘要：播报类型｜省份｜消息形态｜调度。"""
        data = params if isinstance(params, dict) else {}
        kinds = self._as_values(data.get("kind"))
        if not kinds:
            return None
        kind = kinds[0]
        parts = [self._kind_label(kind)]
        provinces = self._as_values(data.get("province"))
        if kind != "official" and provinces:
            parts.append(provinces[0])
        mode = self._send_mode(data)
        parts.append(SEND_MODE_LABELS.get(mode, mode))
        if kind == "official":
            schedule_text = "事件触发（公告发布时推送）"
        elif kind == "monthly" and str(frequency or "").strip().lower() == "daily":
            time_text = normalize_time_hhmm(time_hhmm) or str(time_hhmm or "")
            schedule_text = f"每月 1 日 {time_text}".strip()
        else:
            schedule_text = format_schedule(frequency, list(weekdays or []), time_hhmm)
        parts.append(schedule_text)
        return "· " + "｜".join(parts)

    @classmethod
    def option_input_forms(cls, text: str) -> list[str]:
        """向导输入匹配的额外形式：原文 + 去掉省级行政区划后缀后的简称。"""
        raw = str(text or "").strip()
        if not raw:
            return []
        forms = [raw]
        for suffix in _ADMIN_SUFFIXES:
            if len(raw) > len(suffix) and raw.endswith(suffix):
                short = raw[: -len(suffix)]
                if short and short != raw:
                    forms.append(short)
                break
        return forms

    def variant_schedule(
        self,
        variant_params: dict,
        frequency: str,
        weekdays: list[int],
        time_hhmm: str,
    ) -> tuple[str, list[int], str]:
        """按播报类型计算每条订阅项的调度：公告事件触发 / 月度每天 1 日 / 常规沿用向导值。"""
        params = variant_params if isinstance(variant_params, dict) else {}
        kind = str(params.get("kind") or "regular")
        if kind == "official":
            return "event", [], time_hhmm
        if kind == "monthly":
            return "daily", [], time_hhmm
        return frequency, list(weekdays or []), time_hhmm

    # ======================== 构建辅助 ========================

    @staticmethod
    def _parse_fuels(params: dict) -> list[str]:
        raw_fuels = params.get("fuels") or ["92"]
        if isinstance(raw_fuels, str):
            raw_fuels = [raw_fuels]
        fuels = [str(item).strip() for item in raw_fuels if str(item).strip()]
        return fuels or ["92"]

    @staticmethod
    def _province_prices_meta(province_prices: Any) -> dict:
        window_date = province_prices.window_date()
        return {
            "before_change_time": province_prices.before_change_time,
            "next_change_time": province_prices.next_change_time,
            "window_date": window_date.isoformat() if window_date else None,
            "fuels": {
                fuel: {
                    "price": quote.price,
                    "before": quote.before,
                    "change": quote.change,
                    "pct": quote.pct,
                }
                for fuel, quote in province_prices.fuels.items()
            },
        }

    @staticmethod
    async def _fetch_showapi_prices(
        config: dict,
        province: str,
        *,
        date_obj: date | None = None,
        fetch_share: Any = None,
    ) -> tuple[Any, str]:
        """ShowAPI 取价（工作线程执行，可经本轮共享缓存复用）；失败返回 (None, 错误说明)。"""
        app_key = str(config.get("app_key") or "").strip()
        if not app_key:
            return None, "缺少行情接口密钥"
        try:
            prices = await sources.fetch_shared(
                fetch_share,
                sources.showapi_share_key(date_obj or date.today(), province, app_key),
                sources.fetch_showapi_province,
                app_key,
                province,
                wait_timeout=float(sources.FETCH_TOTAL_TIMEOUT_SECONDS),
            )
        except Exception as exc:
            message = str(exc).strip() or exc.__class__.__name__
            return None, f"ShowAPI 油价获取失败: {message}"
        return prices, ""

    # ======================== 强制触发（窗口期） ========================

    async def _window_date_for(
        self, today: date, province: str, *, fetch_share: Any = None
    ) -> date | None:
        """解析调价窗口日：按省缓存优先，其次 ShowAPI / 官方记录。

        fetch_share 非 None 时经同轮共享缓存取数（键与常规预测路径一致：ShowAPI
        按省 + app_key 指纹，官方记录按天），使常规路径与强制路径共享同一份结果；
        fetch_share 为 None 时等价于直接 run_fetch（不缓存）。

        - 缓存键按天 + 按省：`window_cache:{date}:{province}`，一省失败不影响其它省；
        - 读取 `providers.oil_price` 配置时使用 `_config_for(force_config)`，与
          `force_due` 的 window_days 同源（尊重调度器注入的 force_config）；
        - 失败不短路：本次取数失败返回 None（下次调用 / 下一个省份仍会重试）；
          兼容读取旧版按天键 `window_cache:{date}`（含旧版写入的 None）；
          成功时同步镜像写旧键，便于旧版本缓存/测试平滑过渡。
        """
        state = getattr(self, "force_state", None)
        cache_key = f"window_cache:{today.isoformat()}:{province}"
        legacy_key = f"window_cache:{today.isoformat()}"
        marker_key = f"window_cache_meta:{today.isoformat()}"
        skip_legacy = False
        if state is not None:
            try:
                cached = state.get(self.id, cache_key)
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] 读取窗口日缓存失败 {cache_key}: {exc}"
                )
                cached = None
            if isinstance(cached, dict) and "window_date" in cached:
                value = coerce_date(cached.get("window_date"))
                if value is not None:
                    return value
                # 按省键存在但为 None：上次失败标记，忽略旧键以便重试取数
                skip_legacy = True
            if not skip_legacy:
                try:
                    marker = state.get(self.id, marker_key)
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][oil_price] 读取窗口日缓存标记失败 {marker_key}: {exc}"
                    )
                    marker = None
                # 该日期已有新版按省缓存（其它省写入）：旧键只是兼容镜像，
                # 不能当作本省结果，否则一省成功会阻断其它省取数。
                if isinstance(marker, dict) and marker.get("per_province"):
                    skip_legacy = True
            if not skip_legacy:
                try:
                    legacy = state.get(self.id, legacy_key)
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][oil_price] 读取旧版窗口日缓存失败 {legacy_key}: {exc}"
                    )
                    legacy = None
                if isinstance(legacy, dict) and "window_date" in legacy:
                    return coerce_date(legacy.get("window_date"))
        config = self._config_for(getattr(self, "force_config", None))
        window_date: date | None = None
        app_key = str(config.get("app_key") or "").strip()
        if app_key:
            try:
                prices = await sources.fetch_shared(
                    fetch_share,
                    sources.showapi_share_key(today, province, app_key),
                    sources.fetch_showapi_province,
                    app_key,
                    province,
                )
                window_date = prices.window_date()
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] ShowAPI 获取窗口日失败（{province}）: {exc}"
                )
                window_date = None
        if window_date is None:
            try:
                records = await sources.fetch_shared(
                    fetch_share,
                    sources.share_key("official", today),
                    sources.fetch_official_adjustments,
                    today,
                )
                approx, _ = _approx_cycle(records, today)
                window_date = approx
            except Exception as exc:
                logger.warning(f"[推送中心][oil_price] 官方记录推算窗口日失败: {exc}")
                window_date = None
        if state is not None:
            payload = {"window_date": window_date.isoformat() if window_date else None}
            try:
                state.set(self.id, cache_key, payload)
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] 写入窗口日缓存失败 {cache_key}: {exc}"
                )
            try:
                # 标记该日期已启用按省缓存（区分旧版仅按天缓存）
                state.set(self.id, marker_key, {"per_province": True})
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] 写入窗口日缓存标记失败 {marker_key}: {exc}"
                )
            try:
                # 兼容旧版按天键：保留镜像写入，旧键值语义不变
                state.set(self.id, legacy_key, payload)
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] 写入旧版窗口日缓存失败 {legacy_key}: {exc}"
                )
        return window_date

    async def force_due(self, item: Any, date: str, fetch_share: Any = None) -> bool:
        """窗口期（D-(N-1) ~ D，N=配置 window_days，默认 4）内强制每日触发常规播报。

        兼容多值订阅项：kind / province 可为标量或列表；要求 kind 含 regular，
        且所选省份中至少一个处于预测窗口内（不因内容源关闭预测而跳过）。fetch_share 为调度器同轮/跨 tick 共享
        取数缓存（可选，默认 None 行为与未接入共享缓存时一致；未显式传入时回退
        调度器注入的 force_fetch_share）。
        """
        if fetch_share is None:
            fetch_share = getattr(self, "force_fetch_share", None)
        params = getattr(item, "params", None)
        if not isinstance(params, dict):
            params = {}
        kinds = self._as_values(params.get("kind")) or ["regular"]
        if "regular" not in kinds:
            return False
        today = coerce_date(date)
        if today is None:
            return False
        provinces = [
            value for value in self._as_values(params.get("province")) if value in PROVINCES
        ]
        if not provinces:
            provinces = [DEFAULT_PROVINCE]
        window_days = self._window_days(
            self._config_for(getattr(self, "force_config", None))
        )
        for province in provinces:
            if fetch_share is None:
                window_date = await self._window_date_for(today, province)
            else:
                window_date = await self._window_date_for(
                    today, province, fetch_share=fetch_share
                )
            if window_date is None:
                continue
            days = (window_date - today).days
            if 0 <= days < window_days:
                return True
        return False

    # ======================== 契约方法 ========================

    @staticmethod
    def _ctx_attr(ctx: Any, name: str, default: Any = None) -> Any:
        if ctx is None:
            return default
        if isinstance(ctx, dict):
            return ctx.get(name, default)
        return getattr(ctx, name, default)

    def _config_for(self, ctx: Any) -> dict:
        """配置读取：ctx.config（或扁平 dict ctx）优先，缺失回退 context 与默认。

        与 `_config_values` / `_merge_defaults` 共用 `_config_section` 的解析口径。
        """
        config = self._config_values()
        raw: Any = None
        if isinstance(ctx, dict):
            raw = ctx.get("config") if isinstance(ctx.get("config"), dict) else ctx
        elif ctx is not None:
            raw = getattr(ctx, "config", None)
        section = self._config_section(raw)
        for key in config:
            if key in section:
                config[key] = section[key]
        return config

    def _state_for(self, ctx: Any) -> Any:
        state = self._ctx_attr(ctx, "state", None)
        if state is not None:
            return state
        if self._render_state is not None:
            return self._render_state
        return getattr(self, "force_state", None)

    @staticmethod
    def _as_float(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _remember_prediction(self, state: Any, prediction: Any) -> None:
        """保存本轮窗口预测，供实时取数不足时沿用与调价留档。"""
        if state is None or prediction is None:
            return
        window_date = coerce_date(getattr(prediction, "window_date", None))
        if window_date is None:
            return
        tier = str(getattr(prediction, "tier", "") or "")
        direction = getattr(prediction, "direction", None)
        per_ton = self._as_float(getattr(prediction, "per_ton", None))
        per_ton_min = self._as_float(getattr(prediction, "per_ton_min", None))
        per_ton_max = self._as_float(getattr(prediction, "per_ton_max", None))
        if tier == "countdown" and per_ton is None and direction is None:
            return
        payload = {
            "window_date": window_date.isoformat(),
            "tier": tier,
            "direction": direction,
            "per_ton": per_ton,
            "per_ton_min": per_ton_min,
            "per_ton_max": per_ton_max,
        }
        try:
            state.set(self.id, f"predict:{window_date.isoformat()}", payload)
        except Exception as exc:
            logger.warning(
                f"[推送中心][oil_price] 保存预测快照失败 {window_date.isoformat()}: {exc}"
            )
            return

    def _predicted_per_ton(self, saved: dict) -> float | None:
        direction = str(saved.get("direction") or "")
        value = self._as_float(saved.get("per_ton"))
        if value is None:
            low = self._as_float(saved.get("per_ton_min"))
            high = self._as_float(saved.get("per_ton_max"))
            if low is not None and high is not None:
                value = (low + high) / 2.0
        if value is None:
            return 0.0 if direction == "flat" else None
        if direction == "up":
            return abs(value)
        if direction == "down":
            return -abs(value)
        if direction == "flat":
            return 0.0
        return value

    def _record_track(self, state: Any, window_date: date | None, actual_gas: Any) -> None:
        """把窗口实际调价幅度与上轮预测偏差写入 track:{window_date}（留档）。"""
        if state is None or window_date is None:
            return
        key = f"track:{window_date.isoformat()}"
        saved: Any = None
        try:
            saved = state.get(self.id, f"predict:{window_date.isoformat()}", None)
        except Exception as exc:
            logger.warning(
                f"[推送中心][oil_price] 读取预测快照失败 {window_date.isoformat()}: {exc}"
            )
            saved = None
        predicted = self._predicted_per_ton(saved) if isinstance(saved, dict) else None
        actual = self._as_float(actual_gas)
        residual: float | None = None
        if predicted is not None and actual is not None:
            residual = actual - predicted
        payload = {
            "window_date": window_date.isoformat(),
            "actual": actual,
            "predicted": predicted,
            # 方向档 / 缺失预测时写 None，避免被误判为 0 偏差
            "abs_residual": abs(residual) if residual is not None else None,
        }
        try:
            state.set(self.id, key, payload)
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 写入调价追踪记录失败 {key}: {exc}")
            return

    @classmethod
    def _scalar_value(cls, raw: Any, default: str = "") -> str:
        """防御性取单值：误传多选列表时取首个非空值，避免 str(list) 静默出错。"""
        values = cls._as_values(raw)
        if values:
            return values[0]
        return default

    async def build(self, ctx: BuildContext) -> Content | None:
        params = ctx.params if isinstance(ctx.params, dict) else {}
        kind = self._scalar_value(params.get("kind"))
        if getattr(ctx, "state", None) is not None:
            self._render_state = ctx.state
        if kind == "official":
            return await self._build_official(ctx)
        province = (
            self._scalar_value(params.get("province"), DEFAULT_PROVINCE) or DEFAULT_PROVINCE
        )
        fuels = self._parse_fuels(params)
        # 预测展示由内容源配置「启用调价预测」决定（forecast_enable=False 时
        # forecast.py 直接返回 tier="countdown"，文案与海报自然没有预测）
        config = self._effective_config(ctx)
        forecast_enable = _to_bool(config.get("forecast_enable", True), True)
        # 调度器在每轮 tick 开始时创建的取数共享缓存（动态附加在 ctx 上）；缺省 None 行为不变
        fetch_share = getattr(ctx, "fetch_share", None)
        if kind == "monthly":
            return await self._build_monthly(
                ctx,
                params,
                province=province,
                fuels=fuels,
                forecast_enable=forecast_enable,
                fetch_share=fetch_share,
            )
        if kind != "regular":
            return None
        date_obj = coerce_date(ctx.date) or date.today()
        now = datetime.combine(date_obj, datetime.now().time())
        try:
            prediction, province_prices = await run_forecast(
                config=config,
                province=province,
                state=ctx.state,
                provider_id=self.id,
                now=now,
                allow_network=bool(getattr(ctx, "allow_network", True)),
                window_days=self._window_days(config),
                fetch_share=fetch_share,
            )
        except Exception as exc:
            self._last_error = str(exc)
            raise ProviderError(f"油价内容生成失败: {exc}") from exc
        if province_prices is None:
            province_prices, fetch_error = await self._fetch_showapi_prices(
                config, province, date_obj=date_obj, fetch_share=fetch_share
            )
            if province_prices is None:
                self._last_error = fetch_error
                return None
        self._last_error = None
        self._remember_prediction(ctx.state, prediction)
        forced = bool(getattr(ctx, "forced", False))
        in_window = forced or bool(prediction.in_window)
        text = format_regular_text(
            province=province,
            today=date_obj,
            fuels=fuels,
            province_prices=province_prices,
            prediction=prediction,
            show_forecast=forecast_enable,
            in_window=in_window,
        )
        if forced:
            content_key = make_forecast_key(ctx.date, province, fuels)
        else:
            content_key = make_regular_key(ctx.date, province, fuels)
        # 消息形态按订阅项参数 send_mode 决定：both / text / image（旧订阅项缺省 both）；
        # 非窗口期同样出海报（渲染失败 / 无 Chromium 时由渲染层回退文字）
        send_mode = self._send_mode(params)
        form = self._form_for(send_mode)
        meta: dict[str, Any] = {
            "form": form,
            "kind": kind,
            "province": province,
            "date": str(ctx.date or date_obj.isoformat()),
            "fuels": fuels,
            "forecast_enable": forecast_enable,
            "send_mode": send_mode,
            "forced": forced,
            "in_window": in_window,
            "prediction": prediction.to_dict(),
            "province_prices": self._province_prices_meta(province_prices),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }
        return Content(
            provider_id=self.id,
            content_key=content_key,
            date=ctx.date,
            text=text,
            meta=meta,
        )

    @staticmethod
    def _form_for(send_mode: str) -> str:
        """send_mode → meta['form']（渲染层据此决定是否出图 / 只发文字）。"""
        if send_mode == SEND_MODE_TEXT:
            return "text_only"
        if send_mode == SEND_MODE_IMAGE:
            return "image_only"
        return "text_then_image"

    async def _build_official(self, ctx: BuildContext) -> Content | None:
        event = self._ctx_attr(ctx, "event", None)
        if event is None:
            return None
        payload = (
            event.get("payload")
            if isinstance(event, dict)
            else getattr(event, "payload", None)
        )
        if not isinstance(payload, dict):
            payload = {}
        window_date = coerce_date(payload.get("window_date"))
        effective = coerce_date(payload.get("effective_date"))
        if effective is None and window_date is not None:
            effective = window_date + timedelta(days=1)
        if window_date is None and effective is not None:
            window_date = effective - timedelta(days=1)
        state = self._ctx_attr(ctx, "state", None)
        if state is not None:
            self._render_state = state
            if window_date is not None:
                self._record_track(state, window_date, payload.get("gas_per_ton"))
        params = ctx.params if isinstance(ctx.params, dict) else {}
        province = (
            self._scalar_value(params.get("province"), DEFAULT_PROVINCE) or DEFAULT_PROVINCE
        )
        fuels = self._parse_fuels(params)
        date_obj = coerce_date(ctx.date) or date.today()
        province_prices = None
        if bool(getattr(ctx, "allow_network", True)):
            config = self._effective_config(ctx)
            if str(config.get("app_key") or "").strip():
                try:
                    province_prices, _err = await self._fetch_showapi_prices(
                        config,
                        province,
                        date_obj=date_obj,
                        fetch_share=getattr(ctx, "fetch_share", None),
                    )
                except Exception as exc:
                    logger.warning(f"[推送中心][oil_price] 调价公告获取当前油价失败: {exc}")
        text = format_official_text(
            effective_date=effective
            if effective is not None
            else payload.get("effective_date"),
            gas_per_ton=payload.get("gas_per_ton"),
            diesel_per_ton=payload.get("diesel_per_ton"),
            province=province,
            province_prices=province_prices,
            fuels=fuels,
            today=date_obj,
        )
        raw_key = (
            event.get("content_key")
            if isinstance(event, dict)
            else getattr(event, "content_key", "")
        )
        content_key = str(raw_key or "") or make_official_key(
            window_date.isoformat() if window_date else ""
        )
        date_text = str(self._ctx_attr(ctx, "date", "") or "")
        send_mode = self._send_mode(params)
        meta: dict[str, Any] = {
            "form": self._form_for(send_mode),
            "kind": "official",
            "province": province,
            "date": date_text or date_obj.isoformat(),
            "fuels": fuels,
            "send_mode": send_mode,
            "forecast_enable": _to_bool(
                self._effective_config(ctx).get("forecast_enable", True), True
            ),
            "window_date": window_date.isoformat() if window_date else None,
            "effective_date": effective.isoformat() if effective else None,
            "gas_per_ton": payload.get("gas_per_ton"),
            "diesel_per_ton": payload.get("diesel_per_ton"),
            "prediction": self._official_prediction_meta(
                window_date=window_date, gas_per_ton=payload.get("gas_per_ton")
            ),
            "province_prices": (
                self._province_prices_meta(province_prices)
                if province_prices is not None
                else {}
            ),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }
        return Content(
            provider_id=self.id,
            content_key=content_key,
            date=date_text,
            text=text,
            meta=meta,
        )

    @staticmethod
    def _official_prediction_meta(
        *, window_date: date | None, gas_per_ton: Any
    ) -> dict[str, Any]:
        """调价公告事件 → 海报用的 prediction 结构（tier=official，方向由汽油幅度决定）。"""
        gas = None if isinstance(gas_per_ton, bool) else gas_per_ton
        try:
            gas_value = float(gas) if gas is not None else None
        except (TypeError, ValueError):
            gas_value = None
        if gas_value is None:
            direction = None
            per_ton = None
            tier = "countdown"
        else:
            direction = "up" if gas_value > 0 else "down" if gas_value < 0 else "flat"
            per_ton = round(abs(gas_value), 2)
            tier = "official"
        return {
            "tier": tier,
            "source": "official",
            "window_date": window_date.isoformat() if window_date else None,
            "direction": direction,
            "per_ton": per_ton,
            "per_ton_min": None,
            "per_ton_max": None,
            "per_liter": {},
            "sources": [{"name": "发改委"}],
            "in_window": False,
            "days_to_window": None,
        }

    async def _refresh_monthly_history(
        self,
        ctx: BuildContext,
        province: str,
        date_obj: date,
        *,
        fetch_share: Any = None,
    ) -> None:
        """月度路径自行拉取并刷新 history，不依赖常规播报是否订阅。"""
        state = getattr(ctx, "state", None)
        if state is None or not bool(getattr(ctx, "allow_network", True)):
            return
        config = self._effective_config(ctx)
        if not str(config.get("app_key") or "").strip():
            return
        prices, _error = await self._fetch_showapi_prices(
            config, province, date_obj=date_obj, fetch_share=fetch_share
        )
        if prices is None:
            return
        try:
            update_price_history(state, self.id, province, date_obj, prices)
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 刷新历史价格失败 {province}: {exc}")
            return

    async def _build_monthly(
        self,
        ctx: BuildContext,
        params: dict,
        *,
        province: str,
        fuels: list[str],
        forecast_enable: bool,
        fetch_share: Any = None,
    ) -> Content | None:
        date_obj = coerce_date(ctx.date) or date.today()
        # 月订阅按天调度：每次进入都刷新当日历史，月初统计上月时数据才完整
        await self._refresh_monthly_history(
            ctx, province, date_obj, fetch_share=fetch_share
        )
        if date_obj.day != 1:
            return None
        year_month = _previous_month_key(date_obj)
        fuel = fuels[0] if fuels else "92"
        history: Any = []
        state = getattr(ctx, "state", None)
        if state is not None:
            try:
                history = state.get(self.id, f"history:{province}", []) or []
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] 读取月度历史失败 history:{province}: {exc}"
                )
                history = []
        text = format_monthly_fallback_text(history, province, year_month, fuel=fuel)
        self._last_error = None
        # 月度走势改走新模板的走势块（不再用 charts.render_monthly_chart 出折线图）
        send_mode = self._send_mode(params)
        meta: dict[str, Any] = {
            "form": self._form_for(send_mode),
            "kind": "monthly",
            "province": province,
            "date": str(ctx.date or date_obj.isoformat()),
            "fuels": fuels,
            "send_mode": send_mode,
            "forecast_enable": forecast_enable,
            "month": year_month,
            "fuel": fuel,
            "trend": _monthly_trend(history, year_month, fuel),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }
        return Content(
            provider_id=self.id,
            content_key=make_monthly_key(year_month, province, fuels),
            date=ctx.date,
            text=text,
            meta=meta,
        )

    def render_text(self, content: Content, ctx: Any = None) -> str | None:
        meta = content.meta if isinstance(content.meta, dict) else {}
        if meta.get("kind") == "monthly":
            text = str(getattr(content, "text", "") or "")
            return text or None
        return None

    def build_prompt(self, content: Content, ctx: Any = None) -> str | None:
        """常规海报由内置 HTML 模板渲染，不再通过提示词生成整张海报。

        返回 None：海报只走 provider.render_image（HTML 模板 + Chromium）。
        """
        return None

    # meta['kind'] → 模板 data-kind（规格 §2：daily / announce / window / trend）
    _POSTER_KIND_MAP: dict[str, str] = {
        "regular": "daily",
        "official": "announce",
        "monthly": "trend",
        "window": "window",
    }

    def _build_poster_data(
        self,
        meta: Any,
        *,
        province: str = "",
        date_obj: date | None = None,
    ) -> dict[str, Any]:
        """把 meta（常规播报 / 公告 / 月度 / 即时查询构造）转成新模板的 data。

        字段名与移植规格 §3 一致：province / date / kind / fuels / prediction /
        countdown / forecast_text / advice / trend / source / tail。
        """
        meta_dict = meta if isinstance(meta, dict) else {}
        province_text = str(province or meta_dict.get("province") or "").strip()
        day = date_obj or coerce_date(meta_dict.get("date")) or date.today()
        raw_kind = str(meta_dict.get("kind") or "regular").strip()
        kind = self._POSTER_KIND_MAP.get(raw_kind, "daily")
        forecast_enable = _to_bool(meta_dict.get("forecast_enable", True), True)
        raw_prediction = meta_dict.get("prediction")
        if isinstance(raw_prediction, dict):
            prediction_dict = raw_prediction
        else:
            to_dict = getattr(raw_prediction, "to_dict", None)
            prediction_dict = dict(to_dict()) if callable(to_dict) else {}
        in_window_raw = meta_dict.get("in_window")
        if in_window_raw is None:
            in_window = bool(prediction_dict.get("in_window", False))
        else:
            in_window = _to_bool(in_window_raw, False)
        prediction_tier = str(prediction_dict.get("tier") or "")
        # 调价公告是既成事实（不是预测），不受「启用调价预测」开关影响
        forecast_visible = (
            (bool(forecast_enable) or kind == "announce")
            and (
                in_window
                or prediction_tier == "official"
                or bool(meta_dict.get("forecast_force"))
            )
            and bool(prediction_dict)
        )

        # ---- 价目表（/调价窗口 按设计源不出价目表） ----
        raw_fuels = meta_dict.get("fuels")
        if isinstance(raw_fuels, (list, tuple)) and raw_fuels:
            fuel_list = [str(item) for item in raw_fuels if str(item)]
        else:
            fuel_list = ["92"]
        price_nodes = meta_dict.get("province_prices")
        price_fuels = (
            price_nodes.get("fuels")
            if isinstance(price_nodes, dict) and isinstance(price_nodes.get("fuels"), dict)
            else {}
        )
        fuels_out: list[dict[str, Any]] = []
        for fuel in fuel_list:
            price = _fuel_price(price_nodes, fuel)
            if price is None:
                continue
            badge = ""
            badge_kind = "neutral"
            badge_text = ""
            # 设计源：只有常规播报 / 主动查价的价目表带涨跌列，公告事件不带
            if forecast_visible and kind == "daily":
                badge, badge_kind = _fuel_badge(fuel, prediction_dict)
                suffix = _fuel_forecast_suffix(fuel, prediction_dict)
                badge_text = str(suffix or "").strip().strip("（）()").strip()
            node = price_fuels.get(fuel)
            node = node if isinstance(node, dict) else {}
            before = self._as_float(node.get("before"))
            change = self._as_float(node.get("change"))
            if change is None and before is not None:
                change = round(float(price) - before, 4)
            fuels_out.append(
                {
                    "fuel": fuel,
                    # 短标签（与油号数字拼接展示：92 + 汽油）；full_label 供渲染层备用
                    "label": _fuel_short_label(fuel),
                    "full_label": str(FUEL_LABELS.get(fuel, f"{fuel} 号汽油")),
                    "price": round(float(price), 2),
                    "badge": badge,
                    "badge_kind": badge_kind,
                    "badge_text": badge_text,
                    "before": None if before is None else round(before, 2),
                    "change": None if change is None else round(change, 2),
                }
            )
        if kind == "window":
            fuels_out = []

        # ---- 结论 / 预测文案 ----
        if kind == "announce":
            # 公告事件：结论块副标题直接用公告正文（设计源 announce-event）
            effective = coerce_date(meta_dict.get("effective_date"))
            date_part = (
                f"{effective.month}月{effective.day}日" if effective is not None else ""
            )
            gas_phrase = _official_adjust_phrase(meta_dict.get("gas_per_ton"))
            diesel_phrase = _official_adjust_phrase(meta_dict.get("diesel_per_ton"))
            forecast_text = (
                f"自 {date_part} 零时起，汽油每吨{gas_phrase}，柴油每吨{diesel_phrase}。"
                if date_part
                else f"汽油每吨{gas_phrase}，柴油每吨{diesel_phrase}。"
            )
        elif not forecast_enable:
            forecast_text = FORECAST_OFF_TEXT
        else:
            summary = ""
            if forecast_visible:
                summary = (
                    str(_forecast_summary_line(prediction_dict) or "")
                    .replace("⚡", "", 1)
                    .strip()
                )
            forecast_text = summary or DEFAULT_FORECAST_TEXT

        # ---- 调价窗口倒计时 ----
        window_date = _resolve_window_date(
            prediction_dict, meta_dict.get("province_prices")
        )
        countdown: dict[str, Any] = {
            "text_main": DEFAULT_COUNTDOWN_TEXT,
            "text_sub": "",
            "days": None,
        }
        if window_date is not None:
            days_int = (window_date - day).days
            if days_int == 0:
                countdown = {
                    "text_main": (
                        f"{province_text}：今天 24 时调价"
                        f"（{window_date.month}月{window_date.day}日）"
                    ),
                    "text_sub": "",
                    "days": None,
                }
            elif days_int > 0:
                countdown = {
                    "text_main": (
                        f"{province_text}：距下次调价窗口"
                        f"（{window_date.month}月{window_date.day}日 24时）还有"
                    ),
                    "text_sub": "天",
                    "days": days_int,
                }
        if kind in ("announce", "trend"):
            # 设计源：公告事件与月度走势都不出窗口日历块
            countdown = {"text_main": "", "text_sub": "", "days": None}

        # ---- prediction（字段名对齐规格 §3） ----
        raw_per_liter = prediction_dict.get("per_liter")
        per_liter_out = dict(raw_per_liter) if isinstance(raw_per_liter, dict) else {}
        pred_window_date = coerce_date(prediction_dict.get("window_date"))
        days_to_window = prediction_dict.get("days_to_window")
        if days_to_window is None and pred_window_date is not None:
            days_to_window = (pred_window_date - day).days
        prediction_out = {
            "tier": prediction_tier,
            "direction": prediction_dict.get("direction"),
            "per_ton": prediction_dict.get("per_ton"),
            "per_ton_min": prediction_dict.get("per_ton_min"),
            "per_ton_max": prediction_dict.get("per_ton_max"),
            "per_liter": per_liter_out,
            "window_date": (
                pred_window_date.isoformat()
                if pred_window_date is not None
                else prediction_dict.get("window_date")
            ),
            # 与 forecast_visible / 正文口径一致：以 meta 计算出的 in_window 为准，
            # 避免强制推送（meta.in_window=True 而 prediction_dict 恒含 False）导致
            # 海报没有结论块却仍显示每行涨跌徽章。
            "in_window": bool(in_window),
            "days_to_window": days_to_window,
        }

        # ---- 加油建议（content.py 结构化建议；公告 / 窗口 / 走势按设计源不出建议块） ----
        advice: dict[str, Any] | None = None
        if kind == "daily" and forecast_visible:
            try:
                advice = build_fuel_advice(
                    prediction_out,
                    fuels=[item["fuel"] for item in fuels_out] or fuel_list,
                    labels=FUEL_LABELS,
                )
            except Exception as exc:
                logger.warning(f"[推送中心][oil_price] 生成加油建议失败: {exc}")
                advice = None

        # ---- 月度走势块 ----
        trend = meta_dict.get("trend")
        trend_out = dict(trend) if isinstance(trend, dict) and trend else None

        # ---- 来源行 / 免责行（设计源只有 /调价窗口 有） ----
        source_names: list[str] = []
        raw_sources = prediction_dict.get("sources")
        if isinstance(raw_sources, (list, tuple)):
            for item in raw_sources:
                name = item.get("name") if isinstance(item, dict) else None
                if name and str(name) not in source_names:
                    source_names.append(str(name))
        source = "、".join(source_names) if kind == "window" else ""
        tail = "以发改委公告为准" if kind == "window" else ""

        return {
            "province": province_text,
            "date": day.isoformat(),
            "kind": kind,
            "fuels": fuels_out,
            "prediction": prediction_out,
            "countdown": countdown,
            "forecast_text": forecast_text,
            "advice": advice,
            "trend": trend_out,
            "source": source,
            "tail": tail,
            # 附加字段（渲染层可选用；旧自定义模板占位符构建器仍读这两个键）
            "forecast_enable": bool(forecast_enable),
            "show_forecast": bool(forecast_enable),
            "forced": _to_bool(meta_dict.get("forced", False), False),
            "month": str(meta_dict.get("month") or ""),
            "official": (
                {
                    "effective_date": meta_dict.get("effective_date"),
                    "gas_per_ton": meta_dict.get("gas_per_ton"),
                    "diesel_per_ton": meta_dict.get("diesel_per_ton"),
                }
                if kind == "announce"
                else None
            ),
        }

    @classmethod
    def _poster_history_points(
        cls, state: Any, province: str, data: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """从 state 的 history:<province> 提取最近最多 14 个价格点。

        解析规则复用 content.history_prices（单一实现）；油号优先 92，其次
        data['fuels'] 的第一个油号；任何读取/解析失败返回 []，不影响海报渲染。
        """
        if state is None or not province:
            return []
        try:
            records = state.get(cls.id, f"history:{province}", []) or []
        except Exception as exc:
            logger.warning(
                f"[推送中心][oil_price] 读取历史价格失败 history:{province}: {exc}"
            )
            return []
        if not isinstance(records, list):
            return []
        fuel_keys: list[str] = []
        fuels = data.get("fuels") if isinstance(data, dict) else None
        if isinstance(fuels, list):
            for item in fuels:
                if isinstance(item, dict):
                    fuel = str(item.get("fuel") or "").strip()
                    if fuel and fuel not in fuel_keys:
                        fuel_keys.append(fuel)
        candidates: list[str] = []
        if "92" in fuel_keys:
            candidates.append("92")
        for fuel in fuel_keys:
            if fuel not in candidates:
                candidates.append(fuel)
        if not candidates:
            candidates = ["92"]
        for fuel_key in candidates:
            points = [
                {"date": day.isoformat(), "price": round(price, 3)}
                for day, price in history_prices(records, fuel_key)
            ]
            if points:
                return points[-POSTER_HISTORY_LIMIT:]
        return []

    @staticmethod
    def _poster_output_dir(data_dir: Any) -> str:
        """provider 专属数据目录下 posters/（空目录回退临时目录并确保存在）。"""
        base = str(data_dir or "").strip()
        posters_dir = (
            os.path.join(base, "posters")
            if base
            else os.path.join(tempfile.gettempdir(), "push_hub_oil_posters")
        )
        try:
            os.makedirs(posters_dir, exist_ok=True)
            return posters_dir
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 创建海报输出目录失败: {exc}")
            fallback = os.path.join(tempfile.gettempdir(), "push_hub_oil_posters")
            try:
                os.makedirs(fallback, exist_ok=True)
                return fallback
            except Exception as exc:
                logger.warning(f"[推送中心][oil_price] 创建兜底海报目录失败: {exc}")
                return ""

    async def _render_oil_poster(
        self,
        meta: dict,
        *,
        data_dir: str,
        config: dict,
        state: Any,
    ) -> str | None:
        """油价海报：选风格 → 内置 HTML 模板 + Chromium 截图。

        背景由模板自带（点阵 + 方向装饰），不调用生图模型；
        引擎不可用 / 渲染失败返回 None，由调用方只发文字（不再回退 Pillow 海报）。
        """
        try:
            meta_dict = meta if isinstance(meta, dict) else {}
            config_dict = config if isinstance(config, dict) else {}
            province = str(meta_dict.get("province") or "").strip()
            day = coerce_date(meta_dict.get("date")) or date.today()
            day_text = day.isoformat()

            # a. 选择风格（复用 gen_styles / gen_style_mode / last_style 轮换；
            #    内置风格只有一套，未知名称由渲染层回退内置风格）
            styles = config_dict.get("gen_styles")
            style_mode = str(config_dict.get("gen_style_mode") or "rotate")
            pool = charts._normalize_styles(styles) or charts._normalize_styles(
                DEFAULT_GEN_STYLES
            )
            last_style = ""
            if state is not None:
                try:
                    last_style = str(state.get(self.id, "last_style", "") or "").strip()
                except Exception as exc:
                    logger.warning(f"[推送中心][oil_price] 读取上次海报风格失败: {exc}")
                    last_style = ""
            existing_style = str(meta_dict.get("poster_style") or "").strip()
            write_back = True
            selected: dict[str, Any] | None = None
            if existing_style:
                matched = [item for item in pool if item["name"] == existing_style]
                if matched:
                    selected = matched[0]
                    write_back = False
            if selected is None:
                selected = charts._pick_style(pool, style_mode, last_style)
            style_name = str(selected.get("name") or "").strip()
            if not style_name:
                style_name = str(DEFAULT_GEN_STYLES[0]["name"])
            self._selected_style = style_name
            meta_dict["poster_style"] = style_name
            if write_back and state is not None and style_name:
                try:
                    state.set(self.id, "last_style", style_name)
                except Exception as exc:
                    logger.warning(f"[推送中心][oil_price] 记录上次海报风格失败: {exc}")

            # b. provider 专属 posters/ 目录
            posters_dir = self._poster_output_dir(data_dir)
            if not posters_dir:
                return None

            # c. HTML/CSS 模板 + Chromium 截图；引擎不可用 / 渲染失败只回退文字
            data = self._build_poster_data(meta_dict, province=province, date_obj=day)
            data["history"] = self._poster_history_points(state, province, data)
            try:
                engine_ready = bool(htmlshot.engine_ready(data_dir))
            except Exception as exc:
                logger.warning(f"[推送中心][oil_price] 海报渲染引擎探测异常: {exc}")
                engine_ready = False
            if not engine_ready:
                logger.warning("[推送中心][oil_price] 海报渲染引擎不可用，本次不发海报")
                return None
            try:
                html_path = await poster_html.render_poster_html(
                    data,
                    out_dir=posters_dir,
                    style_name=style_name,
                    date_str=day_text,
                    data_dir=data_dir,
                )
            except Exception as exc:
                logger.warning(f"[推送中心][oil_price] HTML 海报渲染异常: {exc}")
                html_path = None
            if html_path and os.path.isfile(str(html_path)):
                return str(html_path)
            logger.warning("[推送中心][oil_price] HTML 海报渲染失败，本次不发海报")
            return None
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 海报渲染失败: {exc}")
            return None

    async def render_image(self, content: Content, ctx: Any = None) -> str | None:
        """油价海报：HTML + Chromium 渲染，失败返回 None（按消息形态决定是否发送）。"""
        meta = content.meta if isinstance(content.meta, dict) else {}
        if str(meta.get("form") or "") not in ("text_then_image", "image_only"):
            return None
        if str(meta.get("kind") or "") not in ("regular", "official", "monthly"):
            return None
        try:
            data_dir = str(self._ctx_attr(ctx, "data_dir", "") or "")
            config = self._config_for(ctx)
            state = self._state_for(ctx)
            poster_meta = dict(meta)
            if not poster_meta.get("date"):
                poster_meta["date"] = str(getattr(content, "date", "") or "")
            path = await self._render_oil_poster(
                poster_meta,
                data_dir=data_dir,
                config=config,
                state=state,
            )
            style_name = str(poster_meta.get("poster_style") or "").strip()
            if style_name:
                meta["poster_style"] = style_name
            return path
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 海报渲染异常: {exc}")
            return None

    @staticmethod
    def _restore_official_records(cached: Any) -> list[Any] | None:
        if cached is None or not isinstance(cached, list):
            return None
        restored: list[Any] = []
        for item in cached:
            if not isinstance(item, dict):
                continue
            effective = coerce_date(item.get("effective_date"))
            if effective is None:
                continue
            gas = item.get("gas_per_ton")
            diesel = item.get("diesel_per_ton")
            gas_value = None if isinstance(gas, bool) else gas
            diesel_value = None if isinstance(diesel, bool) else diesel
            try:
                gas_float = float(gas_value) if gas_value is not None else None
            except (TypeError, ValueError):
                gas_float = None
            try:
                diesel_float = float(diesel_value) if diesel_value is not None else None
            except (TypeError, ValueError):
                diesel_float = None
            restored.append(
                sources.OfficialAdjustment(
                    effective_date=effective,
                    gas_per_ton=gas_float,
                    diesel_per_ton=diesel_float,
                )
            )
        return restored

    async def _load_official_records(self, state: Any, today: date) -> list[Any]:
        cache_key = f"official_cache:{today.isoformat()}"
        if state is not None:
            try:
                cached = state.get(self.id, cache_key)
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] 读取官方记录缓存失败 {cache_key}: {exc}"
                )
                cached = None
            restored = self._restore_official_records(cached)
            if restored is not None:
                # 缓存里既没有今天也没有明天生效的记录时，说明当页/文章源可能缺行
                # （如调价窗口公布后仍沿用早先抓到的缓存），重新抓取并刷新缓存；
                # 命中目标记录时继续用缓存，避免每 10 分钟重复外联。
                target_dates = {today, today + timedelta(days=1)}
                if any(record.effective_date in target_dates for record in restored):
                    return restored
        try:
            records = list(
                await sources.run_fetch(sources.fetch_official_adjustments, today)
            )
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 拉取官方调价记录失败: {exc}")
            return []
        if state is not None:
            payload = [
                {
                    "effective_date": record.effective_date.isoformat(),
                    "gas_per_ton": record.gas_per_ton,
                    "diesel_per_ton": record.diesel_per_ton,
                }
                for record in records
            ]
            try:
                state.set(self.id, cache_key, payload)
            except Exception as exc:
                logger.warning(
                    f"[推送中心][oil_price] 写入官方记录缓存失败 {cache_key}: {exc}"
                )
        return records

    async def poll_events(self, ctx: Any = None) -> list[Event]:
        state = self._ctx_attr(ctx, "state", None)
        if state is not None:
            self._render_state = state
        today = coerce_date(self._ctx_attr(ctx, "date", None)) or date.today()
        records = await self._load_official_records(state, today)
        if not records:
            return []
        # 调价公告：调价窗口日（生效日前一天）发改委公布正式幅度后立即触发；
        # 官方调价记录只有在公布幅度后才会带有效值（待定/空行在解析阶段已跳过）。
        window_day = today + timedelta(days=1)
        hit = next(
            (record for record in records if record.effective_date == window_day),
            None,
        )
        if hit is None:
            # 生效日当天补发：窗口日漏发时（如数据源当天未给出幅度）按同一窗口
            # 补发一次；窗口日记录优先，两条路径理论上不会同时命中。
            hit = next(
                (record for record in records if record.effective_date == today),
                None,
            )
        if hit is None:
            return []
        window_date = hit.effective_date - timedelta(days=1)
        self._record_track(state, window_date, hit.gas_per_ton)
        payload = {
            "window_date": window_date.isoformat(),
            "effective_date": hit.effective_date.isoformat(),
            "gas_per_ton": hit.gas_per_ton,
            "diesel_per_ton": hit.diesel_per_ton,
        }
        return [
            Event(
                name=EVENT_OFFICIAL,
                content_key=make_official_key(window_date.isoformat()),
                payload=payload,
            )
        ]

    # ======================== 指令（真实实现 + 配额） ========================

    def _command_settings(self, cctx: Any, event: Any = None) -> tuple[dict, Any, date]:
        """指令配置统一读取：委托 _config_for（与构建/force_due 同优先级口径）。"""
        config = self._config_for(cctx)
        state = self._ctx_attr(cctx, "state", None)
        today = coerce_date(self._ctx_attr(cctx, "today", None)) or date.today()
        return config, state, today

    @staticmethod
    def _query_limit(config: dict) -> int:
        """即时查询每日上限：0 表示不限制；缺失/非法回退默认 10。"""
        raw = config.get("query_daily_limit", QUERY_DAILY_LIMIT_DEFAULT)
        if isinstance(raw, bool):
            return QUERY_DAILY_LIMIT_DEFAULT
        if isinstance(raw, (int, float)):
            limit = int(raw)
        elif isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
            limit = int(raw.strip())
        else:
            return QUERY_DAILY_LIMIT_DEFAULT
        if limit < 0:
            return 0
        return min(limit, QUERY_DAILY_LIMIT_MAX)

    @staticmethod
    def _quota_actor(event: Any) -> str:
        """配额主体：{umo}|{sender}。"""
        umo = ""
        sender = ""
        if event is not None:
            umo = str(
                getattr(event, "unified_msg_origin", "") or getattr(event, "umo", "") or ""
            )
            getter = getattr(event, "get_sender_id", None)
            if callable(getter):
                try:
                    sender = str(getter() or "")
                except Exception as exc:
                    logger.warning(f"[推送中心][oil_price] 读取发送者 id 失败: {exc}")
                    sender = ""
            if not sender:
                sender = str(getattr(event, "sender_id", "") or "")
        return f"{umo}|{sender}"

    def _query_quota_bucket(self, state: Any, today: date) -> tuple[str, dict]:
        key = f"quota:{today.isoformat()}"
        try:
            bucket = state.get(self.id, key, {})
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 读取查询配额失败 {key}: {exc}")
            bucket = {}
        if not isinstance(bucket, dict):
            bucket = {}
        return key, bucket

    def _quota_exhausted(self, config: dict, state: Any, event: Any, today: date) -> bool:
        """只读检查即时查询配额是否已用完（按 {umo}|{sender} 每日计数）。

        只检查不扣减：查询成功后由 `_consume_quota` 计入，失败不消耗配额。
        """
        limit = self._query_limit(config)
        if limit <= 0 or state is None:
            return False
        actor = self._quota_actor(event)
        _key, bucket = self._query_quota_bucket(state, today)
        try:
            used = int(bucket.get(actor, 0) or 0)
        except (TypeError, ValueError):
            used = 0
        return used >= limit

    def _consume_quota(self, config: dict, state: Any, event: Any, today: date) -> None:
        """查询成功后扣减一次配额（limit<=0 表示不限制，不计数）。"""
        limit = self._query_limit(config)
        if limit <= 0 or state is None:
            return
        actor = self._quota_actor(event)
        key, bucket = self._query_quota_bucket(state, today)
        try:
            used = int(bucket.get(actor, 0) or 0)
        except (TypeError, ValueError):
            used = 0
        bucket[actor] = used + 1
        try:
            state.set(self.id, key, bucket)
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 写入查询配额失败 {key}: {exc}")

    @staticmethod
    def _province_arg(args: Any) -> str | None:
        """解析命令省份参数：未传参返回 None，合法省份返回简称，非法参数返回空串。"""
        text = str(args or "").strip()
        if not text:
            return None
        token = text.split()[0].strip()
        if token in PROVINCES:
            return token
        for suffix in ("省", "市", "自治区"):
            if token.endswith(suffix) and token[: -len(suffix)] in PROVINCES:
                return token[: -len(suffix)]
        return ""

    @staticmethod
    def _resolve_province(args: Any, default: str = DEFAULT_PROVINCE) -> str | None:
        parsed = OilPriceProvider._province_arg(args)
        if parsed is None:
            return default
        return parsed or None

    _DEFAULT_QUERY_FUELS: tuple[str, ...] = ("92", "95", "98")

    @staticmethod
    def _param_provinces(raw: Any) -> list[str]:
        """从订阅项 params.province（list 或 str）提取合法省份简称列表。"""
        if isinstance(raw, (list, tuple, set)):
            tokens = [str(item).strip() for item in raw]
        elif raw is None:
            tokens = []
        else:
            tokens = str(raw).split()
        provinces: list[str] = []
        for token in tokens:
            if token in PROVINCES and token not in provinces:
                provinces.append(token)
        return provinces

    def _active_query_items(self, cctx: Any) -> list[dict]:
        """读取当前会话 / 发送人对油价内容源的生效订阅项；缺失或异常返回 []。"""
        if cctx is None:
            return []
        if isinstance(cctx, dict):
            actor = cctx.get("actor")
            db = cctx.get("db")
        else:
            actor = getattr(cctx, "actor", None)
            db = getattr(cctx, "db", None)
        if actor is None or db is None:
            return []
        try:
            conn = db.connection
            return active_items_for_actor(conn, actor, self.id)
        except Exception as exc:
            logger.warning(
                f"[推送中心][oil_price] 读取生效订阅项失败，回退默认查询参数: {exc}"
            )
            return []

    def _resolve_query_params(
        self, cctx: Any, requested_province: str | None = None
    ) -> dict[str, Any]:
        """按生效订阅项解析主动查询参数：省份 / 油号并集 / 消息形态。"""
        items = self._active_query_items(cctx)
        matched: list[dict] = []
        if items:
            if requested_province:
                matched = [
                    item
                    for item in items
                    if requested_province
                    in self._param_provinces((item.get("params") or {}).get("province"))
                ]
            if not matched:
                matched = list(items)
        primary_params = (matched[0].get("params") or {}) if matched else {}
        default_province = DEFAULT_PROVINCE
        primary_provinces = self._param_provinces(primary_params.get("province"))
        if primary_provinces:
            default_province = primary_provinces[0]
        if matched:
            raw_fuels: set[str] = set()
            for item in matched:
                params = item.get("params") or {}
                for fuel in self._parse_fuels(params):
                    raw_fuels.add(fuel)
            ordered = [fuel for fuel in FUELS if fuel in raw_fuels]
            ordered += sorted(fuel for fuel in raw_fuels if fuel not in FUELS)
            fuels = ordered or list(self._DEFAULT_QUERY_FUELS)
        else:
            fuels = list(self._DEFAULT_QUERY_FUELS)
        return {
            "province": default_province,
            "fuels": fuels,
            "send_mode": self._send_mode(primary_params),
        }

    async def _render_command_poster(
        self,
        meta: dict[str, Any],
        *,
        cctx: Any,
        config: dict,
        state: Any,
    ) -> str | None:
        """命令路径出图：provider 专属数据目录下的 posters/。"""
        raw_data_dir = str(self._ctx_attr(cctx, "data_dir", "") or "")
        provider_dir = ensure_provider_data_dir(raw_data_dir, self.id)
        return await self._render_oil_poster(
            meta,
            data_dir=provider_dir,
            config=config,
            state=state,
        )

    async def _cmd_oil_price(
        self, event: Any = None, args: str = "", cctx: Any = None
    ) -> str | CommandReply:
        config, state, today = self._command_settings(cctx, event)
        requested = self._province_arg(args)
        if requested == "":
            return "未找到该省份，请使用省级简称（如：江苏）"
        query = self._resolve_query_params(cctx, requested)
        province = requested or query["province"]
        fuels = query["fuels"]
        send_mode = query["send_mode"]
        # 预测展示由内容源配置「启用调价预测」决定
        forecast_enable = _to_bool(config.get("forecast_enable", True), True)
        if self._quota_exhausted(config, state, event, today):
            return "今日查询次数已用完"
        now = datetime.combine(today, datetime.now().time())
        try:
            prediction, province_prices = await run_forecast(
                config=config,
                province=province,
                state=state,
                provider_id=self.id,
                now=now,
                allow_network=True,
                window_days=self._window_days(config),
            )
        except Exception as exc:
            self._last_error = str(exc)
            return f"❌ 油价查询失败：{exc}"
        self._remember_prediction(state, prediction)
        self._consume_quota(config, state, event, today)
        text = build_price_query_text(
            province=province,
            today=today,
            province_prices=province_prices,
            prediction=prediction,
            fuels=fuels,
            show_forecast=forecast_enable,
        )
        if send_mode == SEND_MODE_TEXT:
            return text
        fuel_list = [str(fuel) for fuel in (fuels or []) if str(fuel)]
        if not fuel_list:
            fuel_map = getattr(province_prices, "fuels", None)
            if isinstance(fuel_map, dict) and fuel_map:
                fuel_list = [fuel for fuel in FUELS if fuel in fuel_map]
            if not fuel_list:
                fuel_list = ["92"]
        if isinstance(prediction, dict):
            prediction_meta = dict(prediction)
        else:
            to_dict = getattr(prediction, "to_dict", None)
            prediction_meta = dict(to_dict()) if callable(to_dict) else {}
        meta: dict[str, Any] = {
            "form": self._form_for(send_mode),
            "kind": "regular",
            "province": province,
            "date": today.isoformat(),
            "fuels": fuel_list,
            "send_mode": send_mode,
            "forecast_enable": forecast_enable,
            "forced": False,
            "in_window": bool(getattr(prediction, "in_window", False)),
            "prediction": prediction_meta,
            "province_prices": (
                self._province_prices_meta(province_prices)
                if province_prices is not None
                else {}
            ),
        }
        try:
            path = await self._render_command_poster(
                meta, cctx=cctx, config=config, state=state
            )
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 主动查询海报渲染异常: {exc}")
            path = None
        if not path:
            return text
        if send_mode == SEND_MODE_IMAGE:
            return CommandReply(text="", image_path=str(path))
        return CommandReply(text=text, image_path=str(path))

    async def _cmd_adjust_window(
        self, event: Any = None, args: str = "", cctx: Any = None
    ) -> str | CommandReply:
        config, state, today = self._command_settings(cctx, event)
        requested = self._province_arg(args)
        if requested == "":
            return "未找到该省份，请使用省级简称（如：江苏）"
        query = self._resolve_query_params(cctx, requested)
        province = requested or query["province"]
        send_mode = query["send_mode"]
        forecast_enable = _to_bool(config.get("forecast_enable", True), True)
        if self._quota_exhausted(config, state, event, today):
            return "今日查询次数已用完"
        now = datetime.combine(today, datetime.now().time())
        try:
            prediction, _province_prices = await run_forecast(
                config=config,
                province=province,
                state=state,
                provider_id=self.id,
                now=now,
                allow_network=True,
                window_days=self._window_days(config),
            )
        except Exception as exc:
            self._last_error = str(exc)
            return f"❌ 调价窗口查询失败：{exc}"
        self._remember_prediction(state, prediction)
        self._consume_quota(config, state, event, today)
        text = build_window_query_text(prediction, today=today)
        if send_mode == SEND_MODE_TEXT:
            return text
        if isinstance(prediction, dict):
            prediction_meta = dict(prediction)
        else:
            to_dict = getattr(prediction, "to_dict", None)
            prediction_meta = dict(to_dict()) if callable(to_dict) else {}
        meta: dict[str, Any] = {
            "form": self._form_for(send_mode),
            "kind": "window",
            "province": province,
            "date": today.isoformat(),
            "fuels": [],
            "send_mode": send_mode,
            "forecast_enable": forecast_enable,
            "forced": False,
            "in_window": bool(getattr(prediction, "in_window", False)),
            "prediction": prediction_meta,
            "province_prices": {},
        }
        try:
            path = await self._render_command_poster(
                meta, cctx=cctx, config=config, state=state
            )
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 调价窗口海报渲染异常: {exc}")
            path = None
        if not path:
            return text
        if send_mode == SEND_MODE_IMAGE:
            return CommandReply(text="", image_path=str(path))
        return CommandReply(text=text, image_path=str(path))

    @staticmethod
    def _fmt_signed_amount(value: float) -> str:
        """带符号幅度：+N / -N / 0（去掉无意义的小数点）。"""
        if value > 0:
            return f"+{value:g}"
        if value < 0:
            return f"-{abs(value):g}"
        return "0"

    @classmethod
    def _signed_per_ton(cls, prediction: Any, fuel: str) -> float | None:
        """从 Prediction 取带符号每吨幅度：柴油单独字段，汽油由 direction + per_ton 推导。"""
        if fuel == "diesel":
            return cls._as_float(getattr(prediction, "diesel_per_ton", None))
        direction = str(getattr(prediction, "direction", "") or "")
        per_ton = cls._as_float(getattr(prediction, "per_ton", None))
        if per_ton is not None:
            if direction == "up":
                return abs(per_ton)
            if direction == "down":
                return -abs(per_ton)
            if direction == "flat":
                return 0.0
            return per_ton
        sources = getattr(prediction, "sources", None)
        if isinstance(sources, (list, tuple)):
            for item in sources:
                if isinstance(item, dict) and item.get("name") == "发改委":
                    value = cls._as_float(item.get("per_ton"))
                    if value is not None:
                        return value
        return None

    @classmethod
    def _forecast_unavailable_text(cls, prediction: Any, today: date) -> str:
        """查不到可展示预测时的兜底话术（纯文字，不扣配额、不出图）。"""
        tier = str(getattr(prediction, "tier", "") or "")
        window_date = coerce_date(getattr(prediction, "window_date", None))
        raw_notes = getattr(prediction, "notes", None)
        if isinstance(raw_notes, (list, tuple)):
            note_text = "；".join(str(item) for item in raw_notes)
        else:
            note_text = str(raw_notes or "")
        if tier == "official":
            parts: list[str] = []
            if window_date is not None:
                effective = window_date + timedelta(days=1)
                parts.append(f"{effective.month:02d}-{effective.day:02d} 生效")
            gas = cls._signed_per_ton(prediction, "gas")
            diesel = cls._signed_per_ton(prediction, "diesel")
            if gas is not None:
                parts.append(f"汽油每吨{cls._fmt_signed_amount(gas)}元")
            if diesel is not None:
                parts.append(f"柴油每吨{cls._fmt_signed_amount(diesel)}元")
            if parts:
                return f"本期调价已由发改委公布（{'，'.join(parts)}），暂无新的调价预测"
            return "本期调价已由发改委公布，暂无新的调价预测"
        if window_date is None or "缺少调价窗口日" in note_text:
            return "缺少调价窗口日，暂无调价预测"
        in_window = bool(getattr(prediction, "in_window", False))
        if tier == "countdown" and in_window:
            return "暂未查到机构调价预测数据，请稍后再试，以发改委公告为准"
        if tier == "countdown" and not in_window:
            days = getattr(prediction, "days_to_window", None)
            if days is None:
                days = (window_date - today).days
            days = int(days)
            if days < 0:
                # 窗口日已过但官方记录没取到：不能说「下次」「还有 N 天」
                return (
                    "暂未查到机构调价预测数据"
                    f"，原定调价窗口 {window_date.month:02d}-{window_date.day:02d} 已过，"
                    "请以发改委公告为准"
                )
            return (
                "暂未查到机构调价预测数据"
                f"，下次调价窗口：{window_date.month:02d}-{window_date.day:02d}"
                f"（还有 {days} 天）"
            )
        return "暂无调价预测"

    async def _cmd_forecast(
        self, event: Any = None, args: str = "", cctx: Any = None
    ) -> str | CommandReply:
        """主动查询调价预测：强制联网取一次预测，不受 forecast_enable 开关与调价窗口期限制。"""
        config, state, today = self._command_settings(cctx, event)
        requested = self._province_arg(args)
        if requested == "":
            return "未找到该省份，请使用省级简称（如：江苏）"
        query = self._resolve_query_params(cctx, requested)
        province = requested or query["province"]
        fuels = query["fuels"]
        send_mode = query["send_mode"]
        if self._quota_exhausted(config, state, event, today):
            return "今日查询次数已用完"
        # 强制查询：浅拷贝后置 True，不改写 provider 存下来的配置对象
        forecast_config = dict(config)
        forecast_config["forecast_enable"] = True
        now = datetime.combine(today, datetime.now().time())
        try:
            prediction, province_prices = await run_forecast(
                config=forecast_config,
                province=province,
                state=state,
                provider_id=self.id,
                now=now,
                allow_network=True,
                window_days=self._window_days(config),
                ignore_window=True,
            )
        except Exception as exc:
            self._last_error = str(exc)
            return f"❌ 调价预测查询失败：{exc}"
        tier = str(getattr(prediction, "tier", "") or "")
        direction = getattr(prediction, "direction", None)
        if tier not in ("range", "direction") or not direction:
            return self._forecast_unavailable_text(prediction, today)
        in_window = bool(getattr(prediction, "in_window", False))
        if in_window:
            self._remember_prediction(state, prediction)
        self._consume_quota(config, state, event, today)
        text = format_regular_text(
            province=province,
            today=today,
            fuels=fuels,
            province_prices=province_prices,
            prediction=prediction,
            show_forecast=True,
            in_window=True,
        )
        if not in_window:
            text += "\n（当前非调价窗口期，以上为机构预测，仅供参考，以发改委公告为准）"
        if send_mode == SEND_MODE_TEXT:
            return text
        fuel_list = [str(fuel) for fuel in (fuels or []) if str(fuel)]
        if not fuel_list:
            fuel_map = getattr(province_prices, "fuels", None)
            if isinstance(fuel_map, dict) and fuel_map:
                fuel_list = [fuel for fuel in FUELS if fuel in fuel_map]
            if not fuel_list:
                fuel_list = ["92"]
        if isinstance(prediction, dict):
            prediction_meta = dict(prediction)
        else:
            to_dict = getattr(prediction, "to_dict", None)
            prediction_meta = dict(to_dict()) if callable(to_dict) else {}
        meta: dict[str, Any] = {
            "form": self._form_for(send_mode),
            "kind": "regular",
            "province": province,
            "date": today.isoformat(),
            "fuels": fuel_list,
            "send_mode": send_mode,
            "forecast_enable": True,
            "forced": False,
            "in_window": in_window,
            "forecast_force": True,
            "prediction": prediction_meta,
            "province_prices": (
                self._province_prices_meta(province_prices)
                if province_prices is not None
                else {}
            ),
        }
        try:
            path = await self._render_command_poster(
                meta, cctx=cctx, config=config, state=state
            )
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 调价预测海报渲染异常: {exc}")
            path = None
        if not path:
            return text
        if send_mode == SEND_MODE_IMAGE:
            return CommandReply(text="", image_path=str(path))
        return CommandReply(text=text, image_path=str(path))

    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                command="油价",
                aliases=["油价查询", "查油价"],
                handler=self._cmd_oil_price,
                requires_subscription=True,
            ),
            CommandSpec(
                command="调价窗口",
                aliases=[],
                handler=self._cmd_adjust_window,
                requires_subscription=True,
            ),
            CommandSpec(
                command="调价预测",
                aliases=[],
                handler=self._cmd_forecast,
                requires_subscription=True,
            ),
        ]
