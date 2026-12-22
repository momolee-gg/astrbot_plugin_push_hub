"""油价内容源（id=oil_price）：各省成品油价格播报与调价提醒。

已接入 N3 取数与预测引擎（sources.py / forecast.py）与 N4a 文案模板（content.py）；
build() 产出常规播报 / 月度走势文本兜底（海报由 N4b 实现）；支持窗口期强制每日触发
（force_due）与 /油价、/调价窗口 即时查询（含每日配额）。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import date, datetime, timedelta
from typing import Any

from astrbot.api import logger

try:
    from astrbot.api.event import MessageChain
except ImportError:  # pragma: no cover

    class MessageChain:  # type: ignore[no-redef]
        def __init__(self, chain=None):
            self.chain = list(chain or [])


try:
    from astrbot.api.message_components import Plain
except ImportError:  # pragma: no cover

    class Plain:  # type: ignore[no-redef]
        def __init__(self, text=""):
            self.text = text


from ...hub import htmlshot, imagegen
from ...hub.commands import CommandReply
from ...hub.models import Capabilities, ConfigField, ParamSpec
from ...hub.state import ensure_provider_data_dir
from ...hub.subscription import active_items_for_actor
from ...hub.provider import (
    BuildContext,
    CommandSpec,
    Content,
    Event,
    Health,
    ProviderError,
    Schedule,
)
from . import charts, poster, poster_html, sources
from .content import (
    DEFAULT_PROVINCE,
    _forecast_summary_line,
    _fuel_forecast_suffix,
    _fuel_price,
    _resolve_window_date,
    _window_line,
    build_price_query_text,
    build_window_query_text,
    coerce_date,
    format_monthly_fallback_text,
    format_official_text,
    format_regular_text,
    make_forecast_key,
    make_monthly_key,
    make_official_key,
    make_regular_key,
)
from .forecast import (
    INST_SOURCE_VALUES,
    _approx_cycle,
    normalize_inst_sources,
    run_forecast,
)
from .params import (
    DEFAULT_GEN_STYLES,
    DEFAULT_WINDOW_DAYS,
    EVENT_OFFICIAL,
    FUEL_LABELS,
    FUELS,
    PROVINCES,
    PROVINCE_GROUPS,
)

GEN_STYLE_MODES = ("rotate", "fixed")
INST_SOURCE_LABELS = {
    "bendibao": "本地宝（默认最高）",
    "sci99": "卓创资讯官网",
    "jlc": "金联创官网",
}
INST_SOURCES = [
    {"label": INST_SOURCE_LABELS[value], "value": value} for value in INST_SOURCE_VALUES
]

_KINDS = (
    {"label": "油价播报", "value": "regular"},
    {"label": "调价公告", "value": "official"},
    {"label": "月度走势", "value": "monthly"},
)
_KIND_VALUES = tuple(item["value"] for item in _KINDS)


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "y"):
            return True
        if text in ("0", "false", "no", "off", "n", ""):
            return False
    return bool(value)


def _to_int(value: Any, default: int) -> tuple[bool, int]:
    if isinstance(value, bool):
        return False, default
    if isinstance(value, int):
        return True, value
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit() or (text[0] in "+-" and text[1:].isdigit())):
            return True, int(text)
    return False, default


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
            default=["江苏"],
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
            name="show_forecast",
            label="展示预测",
            type="bool",
            default=True,
            required=False,
            hint="是否展示调价预测",
        ),
        ParamSpec(
            name="image",
            label="海报图片",
            type="bool",
            default=True,
            required=False,
            hint="窗口期播报附带 AI 海报（需平台开启图片生成）",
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
            default=list(INST_SOURCE_VALUES),
            options=[dict(item) for item in INST_SOURCES],
            section="数据源",
            hint=(
                "可多选并调整顺序（提交顺序即优先级，越靠前越优先，"
                "默认 本地宝 → 卓创 → 金联创）；前面的来源失败会自动降级到后面的，"
                "全部移除时回退默认顺序。"
                "本地宝会按天自动发现当轮文章地址并缓存，无需填写 URL；"
                "开启『校验调价来源』时会用官网交叉校验与兜底，"
                "本地宝与官网数值不一致时采用官网值。"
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
                "用卓创资讯/金联创官网交叉校验本地宝机构值；"
                "数值不一致时采用官网值作为预测依据，本地宝值仅记入说明。"
            ),
        ),
        ConfigField(
            name="forecast_enable",
            label="启用调价预测",
            type="bool",
            default=True,
            section="预测",
            hint="按原油变化率估算调价幅度与搁浅概率",
        ),
        ConfigField(
            name="window_days",
            label="预测窗口期（天）",
            type="int",
            default=DEFAULT_WINDOW_DAYS,
            minimum=1,
            maximum=15,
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
            default=10,
            minimum=0,
            maximum=1000,
            section="数据源",
            hint="即时查询每天允许的最大调用次数（0-1000）",
        ),
        ConfigField(
            name="gen_styles",
            label="海报风格",
            type="objects",
            default=[],
            section="海报",
            hint=(
                "鼠标悬停可预览，点击展开编辑；支持上传自定义 HTML 模板；"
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
        # 最近一次 build / poll_events 传入的 ProviderState（重试 / 缓存命中路径兜底）
        self._render_state: Any = None
        # 最近一次 build_prompt 选中的海报风格名
        self._selected_style: str = ""

    # ======================== 配置读取与校验 ========================

    @staticmethod
    def _window_days(config: Any) -> int:
        """预测窗口期天数：缺失或非法回退默认 4，数值夹在 1..15。"""
        raw = config.get("window_days") if isinstance(config, dict) else None
        if isinstance(raw, bool) or raw is None:
            return DEFAULT_WINDOW_DAYS
        if isinstance(raw, int):
            value = raw
        elif isinstance(raw, float) and raw.is_integer():
            value = int(raw)
        elif isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
            value = int(raw.strip())
        else:
            return DEFAULT_WINDOW_DAYS
        return max(1, min(15, value))

    def _config_values(self) -> dict:
        """当前配置值（读取 context 中的 provider 配置，缺失回退字段默认）。"""
        values = {field.name: field.default for field in self.config_fields}
        raw: dict = {}
        context = self.context
        candidates: list[dict] = []
        if isinstance(context, dict):
            candidates.append(context)
        ctx_config = getattr(context, "config", None) if context is not None else None
        if isinstance(ctx_config, dict):
            candidates.append(ctx_config)
        for data in candidates:
            providers = data.get("providers")
            if isinstance(providers, dict):
                section = providers.get(self.id)
                if isinstance(section, dict):
                    raw = section
                    break
            if "app_key" in data or "inst_sources" in data or "window_days" in data:
                raw = data
                break
        if isinstance(raw, dict):
            for key in values:
                if key in raw:
                    values[key] = raw[key]
        return values

    def _effective_config(self, ctx: BuildContext) -> dict:
        """单次构建配置：ctx.config 优先，缺失回退 context 配置与字段默认。"""
        values = self._config_values()
        ctx_config = ctx.config if isinstance(ctx.config, dict) else {}
        raw: dict = {}
        providers = ctx_config.get("providers")
        if isinstance(providers, dict) and isinstance(providers.get(self.id), dict):
            raw = providers[self.id]
        elif any(
            key in ctx_config
            for key in (
                "app_key",
                "inst_sources",
                "inst_verify",
                "forecast_enable",
                "window_days",
            )
        ):
            raw = ctx_config
        for key in values:
            if key in raw:
                values[key] = raw[key]
        return values

    def health(self, config: Any = None) -> Health:
        values = self._config_values()
        if isinstance(config, dict):
            raw: dict = {}
            providers = config.get("providers")
            if isinstance(providers, dict) and isinstance(providers.get(self.id), dict):
                raw = providers[self.id]
            elif any(
                key in config
                for key in (
                    "app_key",
                    "inst_sources",
                    "inst_verify",
                    "forecast_enable",
                    "window_days",
                )
            ):
                raw = config
            for key in values:
                if key in raw:
                    values[key] = raw[key]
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

        raw_sources = raw.get("inst_sources", list(INST_SOURCE_VALUES))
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
        if not window_ok or window_days < 1 or window_days > 15:
            errors.append("预测窗口期：应为 1-15 的整数")
            window_days = DEFAULT_WINDOW_DAYS
        clean["window_days"] = window_days

        limit_ok, limit = _to_int(raw.get("query_daily_limit", 10), 10)
        if not limit_ok or limit < 0 or limit > 1000:
            errors.append("每日查询上限：应为 0-1000 的整数")
            limit = 10
        clean["query_daily_limit"] = limit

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
        clean["gen_styles"] = styles

        style_mode = str(raw.get("gen_style_mode", "rotate") or "").strip()
        if style_mode not in GEN_STYLE_MODES:
            errors.append("风格选择方式：可选值为 rotate / fixed")
            style_mode = "rotate"
        clean["gen_style_mode"] = style_mode

        return clean, errors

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
    def _fetch_showapi_prices(config: dict, province: str) -> tuple[Any, str]:
        """ShowAPI 取价；失败返回 (None, 错误说明)。"""
        app_key = str(config.get("app_key") or "").strip()
        if not app_key:
            return None, "缺少行情接口密钥"
        try:
            prices = sources.fetch_showapi_province(app_key, province)
        except Exception as exc:
            message = str(exc).strip() or exc.__class__.__name__
            return None, f"ShowAPI 油价获取失败: {message}"
        return prices, ""

    # ======================== 强制触发（窗口期） ========================

    async def _window_date_for(self, today: date, province: str) -> date | None:
        """解析调价窗口日：优先 state 缓存 window_cache:{date}，其次 ShowAPI / 官方记录。"""
        state = getattr(self, "force_state", None)
        cache_key = f"window_cache:{today.isoformat()}"
        if state is not None:
            try:
                cached = state.get(self.id, cache_key)
            except Exception:
                cached = None
            if isinstance(cached, dict) and "window_date" in cached:
                return coerce_date(cached.get("window_date"))
        config = self._config_values()
        window_date: date | None = None
        app_key = str(config.get("app_key") or "").strip()
        if app_key:
            try:
                prices = sources.fetch_showapi_province(app_key, province)
                window_date = prices.window_date()
            except Exception:
                window_date = None
        if window_date is None:
            try:
                records = sources.fetch_official_adjustments()
                approx, _ = _approx_cycle(records, today)
                window_date = approx
            except Exception:
                window_date = None
        if state is not None:
            try:
                state.set(
                    self.id,
                    cache_key,
                    {"window_date": window_date.isoformat() if window_date else None},
                )
            except Exception:
                pass
        return window_date

    async def force_due(self, item: Any, date: str) -> bool:
        """窗口期（D-(N-1) ~ D，N=配置 window_days，默认 4）且展示预测时强制每日触发常规播报。

        兼容多值订阅项：kind / province 可为标量或列表；要求 kind 含 regular，
        且所选省份中至少一个处于预测窗口内。
        """
        params = getattr(item, "params", None)
        if not isinstance(params, dict):
            params = {}
        kinds = self._as_values(params.get("kind")) or ["regular"]
        if "regular" not in kinds:
            return False
        if not _to_bool(params.get("show_forecast", True), True):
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
            window_date = await self._window_date_for(today, province)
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
        """配置读取：ctx.config（或 dict ctx）优先，缺失回退 context 配置与字段默认。"""
        config = self._config_values()
        raw: Any = None
        if isinstance(ctx, dict):
            if isinstance(ctx.get("config"), dict):
                raw = ctx["config"]
            elif any(key in ctx for key in ("app_key", "inst_sources", "window_days")):
                raw = ctx
        elif ctx is not None:
            raw = getattr(ctx, "config", None)
        if isinstance(raw, dict):
            providers = raw.get("providers")
            section: Any = raw
            if isinstance(providers, dict) and isinstance(providers.get(self.id), dict):
                section = providers[self.id]
            if isinstance(section, dict):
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

    def _poster_fields(self, content: Content, meta: dict) -> dict[str, str]:
        province = str(meta.get("province") or "")
        date_obj = coerce_date(content.date) or coerce_date(meta.get("date"))
        weekday = ""
        if date_obj is not None:
            weekday = "星期" + "一二三四五六日"[date_obj.weekday()]
        date_text = date_obj.isoformat() if date_obj else str(content.date or "")
        if date_obj is not None:
            title = f"{province}油价播报（{date_obj.month:02d}-{date_obj.day:02d}）"
        else:
            title = f"{province}油价播报"

        raw_fuels = meta.get("fuels")
        if isinstance(raw_fuels, (list, tuple)) and raw_fuels:
            fuel_list = [str(item) for item in raw_fuels if str(item)]
        else:
            fuel_list = ["92"]
        province_prices = meta.get("province_prices")
        price_nodes = (
            province_prices.get("fuels") if isinstance(province_prices, dict) else None
        )
        price_rows: list[str] = []
        change_rows: list[str] = []
        if isinstance(price_nodes, dict):
            for fuel in fuel_list:
                node = price_nodes.get(fuel)
                if not isinstance(node, dict):
                    continue
                price = self._as_float(node.get("price"))
                if price is None:
                    continue
                label = FUEL_LABELS.get(fuel, f"{fuel}号汽油")
                price_rows.append(f"{label}：{price:.2f} 元/升")
                change = self._as_float(node.get("change"))
                if change is None:
                    before = self._as_float(node.get("before"))
                    if before is not None:
                        change = round(price - before, 4)
                if change is None:
                    continue
                if change > 0:
                    change_rows.append(f"{label}较上次↑涨 {abs(change):.2f} 元")
                elif change < 0:
                    change_rows.append(f"{label}较上次↓降 {abs(change):.2f} 元")

        prediction = meta.get("prediction")
        forecast_text = ""
        if meta.get("show_forecast") is False:
            forecast_text = "未开启预测展示"
        elif isinstance(prediction, dict):
            summary = _forecast_summary_line(prediction)
            forecast_text = summary.replace("⚡", "", 1).strip()
        if not forecast_text:
            forecast_text = "暂无调价预测"

        window_date = None
        if isinstance(prediction, dict):
            window_date = coerce_date(prediction.get("window_date"))
        if window_date is None and isinstance(province_prices, dict):
            window_date = coerce_date(province_prices.get("window_date"))
        countdown_text = ""
        if window_date is not None and date_obj is not None:
            countdown_text = _window_line(window_date, date_obj)
        countdown_text = countdown_text.replace("📅", "", 1).strip()
        if not countdown_text:
            countdown_text = "暂无调价倒计时"

        return {
            "date": date_text,
            "weekday": weekday,
            "province": province,
            "title": title,
            "content": str(getattr(content, "text", "") or ""),
            "price_rows": "；".join(price_rows) or "暂无油价数据",
            "change_rows": "；".join(change_rows) or "暂无涨跌信息",
            "forecast": forecast_text,
            "countdown": countdown_text,
            "notice": str(meta.get("notice") or "以发改委公告为准"),
        }

    def _remember_prediction(self, state: Any, prediction: Any) -> None:
        """保存本轮窗口预测，供官方落地计算残差与实时取数不足时兜底沿用。"""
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
        except Exception:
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
        """把窗口实际调价幅度与上轮预测残差写入 track:{window_date}。"""
        if state is None or window_date is None:
            return
        key = f"track:{window_date.isoformat()}"
        saved: Any = None
        try:
            saved = state.get(self.id, f"predict:{window_date.isoformat()}", None)
        except Exception:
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
            "abs_residual": abs(residual) if residual is not None else 0.0,
        }
        try:
            state.set(self.id, key, payload)
        except Exception:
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
            return self._build_official(ctx)
        province = self._scalar_value(params.get("province"), DEFAULT_PROVINCE) or DEFAULT_PROVINCE
        fuels = self._parse_fuels(params)
        show_forecast = _to_bool(params.get("show_forecast", True), True)
        if kind == "monthly":
            return self._build_monthly(
                ctx, params, province=province, fuels=fuels, show_forecast=show_forecast
            )
        if kind != "regular":
            return None
        config = self._effective_config(ctx)
        try:
            prediction, province_prices = await run_forecast(
                config=config,
                province=province,
                state=ctx.state,
                provider_id=self.id,
                allow_network=bool(getattr(ctx, "allow_network", True)),
                window_days=self._window_days(config),
            )
        except Exception as exc:
            self._last_error = str(exc)
            raise ProviderError(f"油价内容生成失败: {exc}") from exc
        if province_prices is None:
            province_prices, fetch_error = self._fetch_showapi_prices(config, province)
            if province_prices is None:
                self._last_error = fetch_error
                return None
        self._last_error = None
        self._remember_prediction(ctx.state, prediction)
        date_obj = coerce_date(ctx.date) or date.today()
        forced = bool(getattr(ctx, "forced", False))
        in_window = forced or bool(prediction.in_window)
        text = format_regular_text(
            province=province,
            today=date_obj,
            fuels=fuels,
            province_prices=province_prices,
            prediction=prediction,
            show_forecast=show_forecast,
            in_window=in_window,
        )
        if forced:
            content_key = make_forecast_key(ctx.date, province, fuels)
        else:
            content_key = make_regular_key(ctx.date, province, fuels, show_forecast)
        image_enable = _to_bool(params.get("image", True), True)
        form = "text_then_image" if (image_enable and in_window) else "text_only"
        meta: dict[str, Any] = {
            "form": form,
            "kind": kind,
            "province": province,
            "fuels": fuels,
            "show_forecast": show_forecast,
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

    def _build_official(self, ctx: BuildContext) -> Content | None:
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
        text = format_official_text(
            effective_date=effective
            if effective is not None
            else payload.get("effective_date"),
            gas_per_ton=payload.get("gas_per_ton"),
            diesel_per_ton=payload.get("diesel_per_ton"),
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
        meta: dict[str, Any] = {
            "form": "text_only",
            "kind": "official",
            "window_date": window_date.isoformat() if window_date else None,
            "effective_date": effective.isoformat() if effective else None,
            "gas_per_ton": payload.get("gas_per_ton"),
            "diesel_per_ton": payload.get("diesel_per_ton"),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }
        return Content(
            provider_id=self.id,
            content_key=content_key,
            date=date_text,
            text=text,
            meta=meta,
        )

    def _build_monthly(
        self,
        ctx: BuildContext,
        params: dict,
        *,
        province: str,
        fuels: list[str],
        show_forecast: bool,
    ) -> Content | None:
        date_obj = coerce_date(ctx.date) or date.today()
        if date_obj.day != 1:
            return None
        year_month = f"{date_obj.year:04d}-{date_obj.month:02d}"
        fuel = fuels[0] if fuels else "92"
        history: Any = []
        state = getattr(ctx, "state", None)
        if state is not None:
            try:
                history = state.get(self.id, f"history:{province}", []) or []
            except Exception:
                history = []
        text = format_monthly_fallback_text(history, province, year_month, fuel=fuel)
        out_dir = str(getattr(ctx, "data_dir", "") or "")
        chart_path: str | None = None
        try:
            chart_path = charts.render_monthly_chart(
                history,
                province,
                year_month,
                fuel=fuel,
                out_dir=out_dir,
                today=date_obj,
            )
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 月度走势图渲染异常: {exc}")
            chart_path = None
        if chart_path and not os.path.isfile(str(chart_path)):
            chart_path = None
        self._last_error = None
        form = "image_only" if chart_path else "text_only"
        meta: dict[str, Any] = {
            "form": form,
            "kind": "monthly",
            "province": province,
            "fuels": fuels,
            "show_forecast": show_forecast,
            "month": year_month,
            "fuel": fuel,
            "chart_path": chart_path,
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }
        return Content(
            provider_id=self.id,
            content_key=make_monthly_key(year_month, province, fuels),
            date=ctx.date,
            text=text,
            image_path=chart_path,
            meta=meta,
        )

    def render_text(self, content: Content, ctx: Any = None) -> str | None:
        meta = content.meta if isinstance(content.meta, dict) else {}
        if meta.get("kind") == "monthly":
            text = str(getattr(content, "text", "") or "")
            return text or None
        return None

    def build_prompt(self, content: Content, ctx: Any = None) -> str | None:
        """常规海报已改为 Pillow 确定性排版（AI 只生成按天缓存的背景插画）。

        不再向公共生图提交整张海报提示词：返回 None，避免 Renderer 在
        render_image 失败时回退到旧的自由 AI 海报生图链路。
        """
        return None

    @staticmethod
    def _poster_badge_kind(prediction: Any) -> str:
        """按 prediction.tier / direction 映射预测徽章配色类别。"""
        if isinstance(prediction, dict):
            tier = str(prediction.get("tier") or "")
            direction = prediction.get("direction")
        else:
            tier = str(getattr(prediction, "tier", "") or "")
            direction = getattr(prediction, "direction", None)
        if tier in ("", "countdown") or direction is None:
            return "neutral"
        if tier == "official":
            return "official"
        if direction == "flat":
            return "flat"
        if direction in ("up", "down"):
            return direction
        return "neutral"

    def _build_poster_data(
        self,
        meta: Any,
        *,
        province: str = "",
        date_obj: date | None = None,
    ) -> dict[str, Any]:
        """把 meta（常规播报 / 即时查询构造）转成 poster.render_poster 的 data。"""
        meta_dict = meta if isinstance(meta, dict) else {}
        province_text = str(province or meta_dict.get("province") or "").strip()
        day = date_obj or coerce_date(meta_dict.get("date")) or date.today()
        show_forecast = _to_bool(meta_dict.get("show_forecast", True), True)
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
        forecast_visible = (
            bool(show_forecast) and in_window and bool(prediction_dict)
        )

        raw_fuels = meta_dict.get("fuels")
        if isinstance(raw_fuels, (list, tuple)) and raw_fuels:
            fuel_list = [str(item) for item in raw_fuels if str(item)]
        else:
            fuel_list = ["92"]
        fuels_out: list[dict[str, Any]] = []
        badge_kind = self._poster_badge_kind(prediction_dict)
        for fuel in fuel_list:
            price = _fuel_price(meta_dict.get("province_prices"), fuel)
            if price is None:
                continue
            label = FUEL_LABELS.get(fuel, f"{fuel}号汽油").replace(" ", "")
            badge = ""
            kind = "neutral"
            if forecast_visible:
                suffix = _fuel_forecast_suffix(fuel, prediction_dict)
                badge = str(suffix or "").strip().strip("（）()").strip()
                if badge:
                    kind = badge_kind
            fuels_out.append(
                {
                    "fuel": fuel,
                    "label": label,
                    "price": round(float(price), 2),
                    "badge": badge,
                    "badge_kind": kind,
                }
            )

        if not show_forecast:
            forecast_text = "未开启预测展示"
        else:
            summary = ""
            if forecast_visible:
                summary = str(
                    _forecast_summary_line(prediction_dict) or ""
                ).replace("⚡", "", 1).strip()
            forecast_text = summary or "当前非调价窗口期，暂无调价预测"

        window_date = _resolve_window_date(
            prediction_dict, meta_dict.get("province_prices")
        )
        countdown: dict[str, Any] = {
            "text_main": "下次调价窗口待定",
            "text_sub": "",
            "days": None,
        }
        if window_date is not None:
            days_int = (window_date - day).days
            if days_int >= 0:
                countdown = {
                    "text_main": (
                        f"{province_text}：距下次调价窗口"
                        f"（{window_date.month}月{window_date.day}日 24时）还有"
                    ),
                    "text_sub": "天",
                    "days": days_int,
                }
        raw_per_liter = prediction_dict.get("per_liter")
        per_liter_out = (
            dict(raw_per_liter) if isinstance(raw_per_liter, dict) else {}
        )
        pred_window_date = coerce_date(prediction_dict.get("window_date"))
        days_to_window = prediction_dict.get("days_to_window")
        if days_to_window is None and pred_window_date is not None:
            days_to_window = (pred_window_date - day).days
        prediction_out = {
            "tier": str(prediction_dict.get("tier") or ""),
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
            "in_window": bool(prediction_dict.get("in_window", in_window)),
            "days_to_window": days_to_window,
        }
        return {
            "province": province_text,
            "date": day.isoformat(),
            "fuels": fuels_out,
            "forecast_text": forecast_text,
            "countdown": countdown,
            "show_forecast": bool(show_forecast),
            "prediction": prediction_out,
        }

    _POSTER_HISTORY_LIMIT = 14

    @classmethod
    def _poster_history_points(
        cls, state: Any, province: str, data: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """从 state 的 history:<province> 提取最近最多 14 个价格点。

        油号优先 92，其次 data['fuels'] 的第一个油号；任何读取/解析失败返回 []，
        不影响海报渲染。
        """
        if state is None or not province:
            return []
        try:
            records = state.get(cls.id, f"history:{province}", []) or []
        except Exception:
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
            points: list[dict[str, Any]] = []
            for record in records:
                if not isinstance(record, dict):
                    continue
                fuel_map = record.get("fuels")
                if not isinstance(fuel_map, dict):
                    continue
                quote = fuel_map.get(fuel_key)
                price = quote.get("price") if isinstance(quote, dict) else quote
                if price is None or isinstance(price, bool):
                    continue
                try:
                    price_val = float(price)
                except (TypeError, ValueError):
                    continue
                day_text = str(record.get("date") or "").strip()
                if not day_text:
                    continue
                points.append({"date": day_text, "price": round(price_val, 3)})
            if points:
                return points[-cls._POSTER_HISTORY_LIMIT :]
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
            except Exception:
                return ""

    async def _render_oil_poster(
        self,
        meta: dict,
        *,
        data_dir: str,
        config: dict,
        ctx_for_settings: Any,
        state: Any,
        umo: Any = None,
        on_wait: Any = None,
        ai_allowed: bool | None = None,
    ) -> str | None:
        """确定性油墨海报：选风格 → 按天背景缓存（AI/兜底）→ Pillow 排版输出。"""
        try:
            meta_dict = meta if isinstance(meta, dict) else {}
            config_dict = config if isinstance(config, dict) else {}
            province = str(meta_dict.get("province") or "").strip()
            day = coerce_date(meta_dict.get("date")) or date.today()
            day_text = day.isoformat()

            # a. 选择风格（复用 gen_styles / gen_style_mode / last_style 轮换）
            styles = config_dict.get("gen_styles")
            style_mode = str(config_dict.get("gen_style_mode") or "rotate")
            pool = charts._normalize_styles(styles) or charts._normalize_styles(
                DEFAULT_GEN_STYLES
            )
            last_style = ""
            if state is not None:
                try:
                    last_style = str(state.get(self.id, "last_style", "") or "").strip()
                except Exception:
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
            style_prompt = str(selected.get("prompt") or "").strip()
            if not style_name:
                style_name = str(DEFAULT_GEN_STYLES[0]["name"])
                style_prompt = str(DEFAULT_GEN_STYLES[0]["prompt"])
            self._selected_style = style_name
            meta_dict["poster_style"] = style_name
            if write_back and state is not None and style_name:
                try:
                    state.set(self.id, "last_style", style_name)
                except Exception:
                    pass
            palette = poster.resolve_palette(style_name)
            palette_key = str(palette.get("key") or "red_promo")
            custom_style = None
            if not poster.resolve_poster_style_key_strict(style_name):
                try:
                    if data_dir:
                        custom_style = poster_html.resolve_custom_style(
                            style_name, data_dir
                        )
                except Exception:
                    custom_style = None
            if custom_style is not None:
                palette_key = str(custom_style.get("key") or palette_key)

            # b. provider 专属 posters/ 目录
            posters_dir = self._poster_output_dir(data_dir)
            if not posters_dir:
                return None

            # c. AI 背景按天缓存：posters/bg_<palette_key>_<YYYY-MM-DD>.png
            bg_name = f"bg_{palette_key}_{day_text}.png"
            bg_path = os.path.join(posters_dir, bg_name)
            background_path: str | None = None
            supports_ai_background = poster.style_supports_ai_background(style_name)
            if custom_style is not None:
                # 自定义 HTML 模板自带样式：跳过背景缓存查找与 AI 生成
                supports_ai_background = False
            if not supports_ai_background:
                # 新 5 套/自定义模板为自带背景 HTML 模板：跳过背景缓存查找与 AI 生成
                background_path = None
            elif os.path.isfile(bg_path) and os.path.getsize(bg_path) > 0:
                background_path = bg_path
            else:
                image_settings = self._platform_image_settings(
                    ctx_for_settings, config_dict
                )
                service_hint = str(image_settings.get("service") or "")
                if ai_allowed is None:
                    available = imagegen.image_available(self.context, service_hint)
                else:
                    available = bool(ai_allowed)
                if available:
                    if callable(on_wait):
                        try:
                            await on_wait()
                        except Exception as exc:
                            logger.warning(
                                f"[推送中心][oil_price] 发送生图等待提示失败: {exc}"
                            )
                    bg_prompt = poster.background_prompt_for_style(
                        {"name": style_name, "prompt": style_prompt}
                    )
                    generated: Any = None
                    try:
                        generated = await imagegen.generate_image(
                            self.context,
                            bg_prompt,
                            aspect_ratio="3:4",
                            timeout=int(image_settings.get("timeout") or 120),
                            service_hint=service_hint,
                            umo=umo or None,
                        )
                    except Exception as exc:
                        logger.warning(
                            f"[推送中心][oil_price] AI 背景生成失败，使用兜底背景: {exc}"
                        )
                        generated = None
                    if (
                        generated
                        and os.path.isfile(str(generated))
                        and os.path.getsize(str(generated)) > 0
                    ):
                        try:
                            tmp_bg = bg_path + ".tmp"
                            shutil.copyfile(str(generated), tmp_bg)
                            os.replace(tmp_bg, bg_path)
                            background_path = bg_path
                        except Exception as exc:
                            logger.warning(
                                f"[推送中心][oil_price] 写入背景缓存失败: {exc}"
                            )
                            background_path = None
                    elif generated:
                        logger.warning(
                            "[推送中心][oil_price] AI 背景文件不存在或为空，使用兜底背景"
                        )

            # d. HTML/CSS 模板 + Chromium 截图优先（同内容同背景路径可复用）；
            #    渲染引擎未安装时直接走内置 5 套 Pillow 风格兜底（不产生 warning 噪音）；
            #    Chromium 不可用/失败/超时返回 None 时同样回退 Pillow 确定性排版。
            data = self._build_poster_data(meta_dict, province=province, date_obj=day)
            data["history"] = self._poster_history_points(state, province, data)
            try:
                engine_ready = bool(htmlshot.engine_ready(data_dir))
            except Exception:
                engine_ready = False
            html_path: str | None = None
            if engine_ready:
                try:
                    html_path = await poster_html.render_poster_html(
                        data,
                        background_path=background_path,
                        out_dir=posters_dir,
                        style_name=style_name,
                        date_str=day_text,
                        data_dir=data_dir,
                    )
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][oil_price] HTML 海报渲染异常，回退 Pillow 模板: {exc}"
                    )
                    html_path = None
            else:
                logger.debug(
                    "[推送中心][oil_price] 海报渲染引擎未安装，使用内置 Pillow 模板"
                )
            if html_path and os.path.isfile(str(html_path)):
                return str(html_path)
            logger.debug(
                "[推送中心][oil_price] HTML 海报不可用，回退 Pillow 模板渲染"
            )
            path = poster.render_poster(
                data,
                background_path=background_path,
                out_dir=posters_dir,
                style_name=style_name,
                date_str=day_text,
            )
            if path and os.path.isfile(str(path)):
                return str(path)
            return None
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 海报渲染失败: {exc}")
            return None

    async def render_image(self, content: Content, ctx: Any = None) -> str | None:
        """常规海报确定性渲染：meta → 按天背景缓存（AI/兜底）→ Pillow 排版。"""
        meta = content.meta if isinstance(content.meta, dict) else {}
        if meta.get("kind") != "regular":
            return None
        if str(meta.get("form") or "") != "text_then_image":
            return None
        try:
            data_dir = str(self._ctx_attr(ctx, "data_dir", "") or "")
            config = self._config_for(ctx)
            state = self._state_for(ctx)
            umo = str(self._ctx_attr(ctx, "umo", "") or "").strip()
            poster_meta = dict(meta)
            if not poster_meta.get("date"):
                poster_meta["date"] = str(getattr(content, "date", "") or "")
            path = await self._render_oil_poster(
                poster_meta,
                data_dir=data_dir,
                config=config,
                ctx_for_settings=ctx,
                state=state,
                umo=umo or None,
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

    def _load_official_records(self, state: Any, today: date) -> list[Any]:
        cache_key = f"official_cache:{today.isoformat()}"
        if state is not None:
            try:
                cached = state.get(self.id, cache_key)
            except Exception:
                cached = None
            restored = self._restore_official_records(cached)
            if restored is not None:
                return restored
        try:
            records = list(sources.fetch_official_adjustments())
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
            except Exception:
                pass
        return records

    async def poll_events(self, ctx: Any = None) -> list[Event]:
        state = self._ctx_attr(ctx, "state", None)
        if state is not None:
            self._render_state = state
        today = coerce_date(self._ctx_attr(ctx, "date", None)) or date.today()
        records = self._load_official_records(state, today)
        if not records:
            return []
        tomorrow = today + timedelta(days=1)
        hit = next(
            (record for record in records if record.effective_date == tomorrow),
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
        config = self._config_values()
        state: Any = None
        today = date.today()
        if cctx is None:
            return config, state, today
        raw_config = (
            cctx.get("config") if isinstance(cctx, dict) else getattr(cctx, "config", None)
        )
        if isinstance(raw_config, dict):
            config.update(raw_config)
        state = (
            cctx.get("state") if isinstance(cctx, dict) else getattr(cctx, "state", None)
        )
        raw_today = (
            cctx.get("today") if isinstance(cctx, dict) else getattr(cctx, "today", None)
        )
        today = coerce_date(raw_today) or today
        return config, state, today

    @staticmethod
    def _query_limit(config: dict) -> int:
        raw = config.get("query_daily_limit", 10)
        if isinstance(raw, bool):
            return 10
        if isinstance(raw, (int, float)):
            limit = int(raw)
        elif isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
            limit = int(raw.strip())
        else:
            return 10
        return 10 if limit < 0 else limit

    def _quota_exhausted(self, config: dict, state: Any, event: Any, today: date) -> bool:
        """即时查询配额：按 {umo}|{sender} 每日计数，状态键 quota:{YYYY-MM-DD}。"""
        limit = self._query_limit(config)
        if limit <= 0 or state is None:
            return False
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
                except Exception:
                    sender = ""
            if not sender:
                sender = str(getattr(event, "sender_id", "") or "")
        actor = f"{umo}|{sender}"
        key = f"quota:{today.isoformat()}"
        try:
            bucket = state.get(self.id, key, {})
        except Exception:
            bucket = {}
        if not isinstance(bucket, dict):
            bucket = {}
        try:
            used = int(bucket.get(actor, 0) or 0)
        except (TypeError, ValueError):
            used = 0
        if used >= limit:
            return True
        bucket[actor] = used + 1
        try:
            state.set(self.id, key, bucket)
        except Exception:
            pass
        return False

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
        """按生效订阅项解析主动查询参数：省份 / 油号并集 / 展示预测 / 海报图片。"""
        items = self._active_query_items(cctx)
        matched: list[dict] = []
        if items:
            if requested_province:
                matched = [
                    item
                    for item in items
                    if requested_province
                    in self._param_provinces(
                        (item.get("params") or {}).get("province")
                    )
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
        show_forecast = (
            _to_bool(primary_params.get("show_forecast", True), True)
            if matched
            else True
        )
        image = (
            _to_bool(primary_params.get("image", True), True) if matched else True
        )
        return {
            "province": default_province,
            "fuels": fuels,
            "show_forecast": show_forecast,
            "image": image,
        }

    _DEFAULT_IMAGE_SETTINGS: dict[str, Any] = {
        "enable": True,
        "service": "",
        "aspect_ratio": "3:4",
        "timeout": 120,
    }

    @classmethod
    def _platform_image_settings(cls, cctx: Any, config: dict) -> dict:
        """平台生图设置：优先 cctx.prefs.image_settings()，缺失回退默认值。"""
        settings = dict(cls._DEFAULT_IMAGE_SETTINGS)
        prefs = (
            cctx.get("prefs") if isinstance(cctx, dict) else getattr(cctx, "prefs", None)
        )
        if prefs is not None:
            raw: Any = None
            getter = getattr(prefs, "image_settings", None)
            if callable(getter):
                try:
                    raw = getter()
                except Exception:
                    raw = None
            if not isinstance(raw, dict):
                raw = {
                    "enable": getattr(prefs, "image_enable", True),
                    "service": getattr(prefs, "image_service", ""),
                    "aspect_ratio": getattr(prefs, "image_aspect_ratio", "3:4"),
                    "timeout": getattr(prefs, "image_timeout", 120),
                }
            settings.update(raw)
        mapping = {
            "image_enable": "enable",
            "image_service": "service",
            "image_aspect_ratio": "aspect_ratio",
            "image_timeout": "timeout",
        }
        for container in (
            config if isinstance(config, dict) else {},
            cctx if isinstance(cctx, dict) else {},
        ):
            for src, dst in mapping.items():
                if src in container:
                    settings[dst] = container[src]
        if cctx is not None and not isinstance(cctx, dict):
            # 推送侧 ctx（BuildContext）没有 prefs，允许从属性或 config 键读取
            for src, dst in mapping.items():
                attr = getattr(cctx, src, None)
                if attr is not None:
                    settings[dst] = attr
        settings["enable"] = _to_bool(settings.get("enable", True), True)
        settings["service"] = str(settings.get("service") or "").strip()
        aspect = str(settings.get("aspect_ratio") or "").strip()
        settings["aspect_ratio"] = aspect or "3:4"
        timeout_ok, timeout = _to_int(settings.get("timeout", 120), 120)
        settings["timeout"] = timeout if timeout_ok and timeout > 0 else 120
        return settings

    def _build_query_poster_prompt(
        self,
        *,
        province: str,
        today: date,
        province_prices: Any,
        prediction: Any,
        text: str,
        cctx: Any,
        fuels: list[str] | None = None,
        show_forecast: bool = True,
    ) -> str | None:
        """主动查询海报提示词：复用 build_prompt 同款风格与占位符构造。"""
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
            "kind": "regular",
            "province": province,
            "fuels": fuel_list,
            "show_forecast": bool(show_forecast),
            "prediction": prediction_meta,
            "province_prices": (
                self._province_prices_meta(province_prices)
                if province_prices is not None
                else {}
            ),
        }
        content = Content(
            provider_id=self.id,
            content_key=f"oil:command:{today.isoformat()}:{province}",
            date=today.isoformat(),
            text=text,
            meta=meta,
        )
        return self.build_prompt(content, cctx)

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
        show_forecast = query["show_forecast"]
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
        text = build_price_query_text(
            province=province,
            today=today,
            province_prices=province_prices,
            prediction=prediction,
            fuels=fuels,
            show_forecast=show_forecast,
        )
        if not query["image"]:
            return text
        image_settings = self._platform_image_settings(cctx, config)
        if not image_settings["enable"]:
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
            "form": "text_then_image",
            "kind": "regular",
            "province": province,
            "date": today.isoformat(),
            "fuels": fuel_list,
            "show_forecast": bool(show_forecast),
            "forced": False,
            "in_window": bool(getattr(prediction, "in_window", False)),
            "prediction": prediction_meta,
            "province_prices": (
                self._province_prices_meta(province_prices)
                if province_prices is not None
                else {}
            ),
        }
        raw_data_dir = str(self._ctx_attr(cctx, "data_dir", "") or "")
        provider_dir = ensure_provider_data_dir(raw_data_dir, self.id)
        umo = str(
            getattr(event, "unified_msg_origin", "") or getattr(event, "umo", "") or ""
        )

        async def _send_wait_hint() -> None:
            await self._send_wait_message(
                event,
                f"⏳ 收到喵，正在查询{province}油价并生成海报（约需几十秒），请稍等～",
            )

        path = await self._render_oil_poster(
            meta,
            data_dir=provider_dir,
            config=config,
            ctx_for_settings=cctx,
            state=state,
            umo=umo or None,
            on_wait=_send_wait_hint,
            ai_allowed=None,
        )
        if not path:
            return text
        return CommandReply(text=text, image_path=str(path))

    @staticmethod
    async def _send_wait_message(event: Any, text: str) -> None:
        """生图前先发一条等待提示；事件不支持 send 时静默跳过。"""
        sender = getattr(event, "send", None)
        if not callable(sender):
            return
        try:
            chain = MessageChain()
            chain.chain = [Plain(text)]
            await sender(chain)
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 发送等待提示失败: {exc}")

    async def _cmd_adjust_window(
        self, event: Any = None, args: str = "", cctx: Any = None
    ) -> str:
        config, state, today = self._command_settings(cctx, event)
        requested = self._province_arg(args)
        if requested == "":
            return "未找到该省份，请使用省级简称（如：江苏）"
        query = self._resolve_query_params(cctx, requested)
        province = requested or query["province"]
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
        return build_window_query_text(prediction, today=today)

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
        ]
