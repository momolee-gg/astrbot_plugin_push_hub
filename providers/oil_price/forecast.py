"""油价调价预测引擎（N3）。

输出统一 Prediction：官方口径优先；非预测窗口期、forecast_enable=False 或机构
预测全部不可用时返回 countdown。窗口期内以机构预测为主路：本地宝与官网不一致
或本地宝缺少字段时采用官网值（卓创 / 金联创 / 隆众），机构分歧仍按中位与区间
输出，|中位| < 50 视为搁浅；复述守卫拦截窗口日 12:00 后发布的机构值；窗口期内
实时取数不足且存在本窗口预测缓存时沿用缓存。所有时间均可通过 today / now 注入，
便于离线测试。
"""

from __future__ import annotations

import asyncio
import re
import statistics
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Sequence

from astrbot.api import logger

from . import holidays, sources
from .config_utils import normalize_window_days as _normalize_window_days
from .config_utils import to_bool
from .params import (
    CYCLE_WORKDAYS,
    DEFAULT_PROVINCE,
    DEFAULT_WINDOW_DAYS,
    LITER_COEFFICIENTS,
    PRICE_HISTORY_KEEP_DAYS,
    REPOST_GUARD_HOUR,
    STRANDED_LINE,
)
from .sources import (
    InstitutionQuote,
    JlcQuote,
    LocalArticle,
    LongzhongQuote,
    OfficialAdjustment,
    ProvincePrices,
    Sci99Quote,
    SourceError,
)

_RATE_TOLERANCE = 0.01  # 百分点
_PER_TON_TOLERANCE = 1.0  # 元/吨
INST_SOURCE_VALUES = ("bendibao", "sci99", "jlc", "longzhong")
DEFAULT_INST_SOURCES = ("bendibao", "sci99", "jlc")


def normalize_inst_sources(value: Any) -> list[str]:
    """调价预测来源有序多选规范化：过滤未知项、去重、保留提交顺序；全空回退默认顺序。"""
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = []
    picked: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text in INST_SOURCE_VALUES and text not in picked:
            picked.append(text)
    return picked or list(DEFAULT_INST_SOURCES)


@dataclass
class Prediction:
    tier: str  # official | range | direction | countdown
    source: str  # official | inst | self
    window_date: date | None = None
    workday_n: int | None = None
    direction: str | None = None
    per_ton: float | None = None
    per_ton_min: float | None = None
    per_ton_max: float | None = None
    per_liter: dict[str, float] = field(default_factory=dict)
    sources: list[dict] = field(default_factory=list)
    conflict: bool = False
    notes: list[str] = field(default_factory=list)
    in_window: bool = False
    days_to_window: int | None = None

    def to_dict(self) -> dict:
        return {
            "tier": self.tier,
            "source": self.source,
            "window_date": self.window_date.isoformat() if self.window_date else None,
            "workday_n": self.workday_n,
            "direction": self.direction,
            "per_ton": self.per_ton,
            "per_ton_min": self.per_ton_min,
            "per_ton_max": self.per_ton_max,
            "per_liter": dict(self.per_liter),
            "sources": [dict(item) for item in self.sources],
            "conflict": self.conflict,
            "notes": list(self.notes),
            "in_window": self.in_window,
            "days_to_window": self.days_to_window,
        }


# ======================== 日期 / 工作日辅助 ========================
# 工作日口径：接入中国法定节假日与调休上班日（见 holidays 模块，内置 2025 / 2026
# 年国办通知数据，未知年份回退周一至周五）；调价周期固定按 CYCLE_WORKDAYS=10 个
# 工作日估算。实际窗口日优先采用机构文章 / ShowAPI / 官方记录给出的日期。


def _add_workdays(day: date, count: int) -> date:
    return holidays.add_workdays(day, count)


def _workdays_inclusive(start: date, end: date) -> int:
    return holidays.workdays_inclusive(start, end)


def _approx_cycle(
    official_records: Sequence[OfficialAdjustment], today: date
) -> tuple[date | None, int | None]:
    """由官方生效日推算下一次窗口日与当前工作日近似数。"""
    candidates = [r.effective_date for r in official_records if r.effective_date <= today]
    if not candidates:
        return None, None
    current = max(candidates)
    nxt = _add_workdays(current, CYCLE_WORKDAYS)
    while nxt <= today:
        current = nxt
        nxt = _add_workdays(current, CYCLE_WORKDAYS)
    return nxt - timedelta(days=1), _workdays_inclusive(current, today)


def _official_hit(
    records: Sequence[OfficialAdjustment], today: date
) -> OfficialAdjustment | None:
    """官方口径命中：今天生效优先，其次明天生效；gas_per_ton 为空不算命中。"""
    for day in (today, today + timedelta(days=1)):
        for rec in records:
            if rec.effective_date == day and rec.gas_per_ton is not None:
                return rec
    return None


def _window_fields(
    window_date: date | None,
    today: date,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> tuple[bool, int | None]:
    if window_date is None:
        return False, None
    days = (window_date - today).days
    span = _normalize_window_days(window_days)
    return 0 <= days < span, days


# ======================== 数值 / 方向辅助 ========================


def _direction_from_pred(value: float, threshold: float = STRANDED_LINE) -> str:
    if value >= threshold:
        return "up"
    if value <= -threshold:
        return "down"
    return "flat"


def _per_liter(per_ton: float) -> dict[str, float]:
    return {
        fuel: round(per_ton * coefficient, 2)
        for fuel, coefficient in LITER_COEFFICIENTS.items()
    }


def _round2(value: float) -> float:
    return round(float(value), 2)


# ======================== 机构交叉校验 ========================


def _mismatch(
    local: InstitutionQuote, site: Sci99Quote | JlcQuote | LongzhongQuote
) -> str | None:
    if local.rate is not None and site.rate is not None:
        if abs(local.rate - site.rate) > _RATE_TOLERANCE:
            return f"变化率不一致（本地宝 {local.rate}% / 官网 {site.rate}%）"
    if local.per_ton is not None and site.per_ton is not None:
        if abs(local.per_ton - site.per_ton) > _PER_TON_TOLERANCE:
            return f"幅度不一致（本地宝 {local.per_ton} / 官网 {site.per_ton} 元/吨）"
    return None


def _assemble_institutions(
    local_article: LocalArticle | None,
    sci99: Sci99Quote | None,
    jlc: JlcQuote | None,
    notes: list[str],
    longzhong: LongzhongQuote | None = None,
) -> list[InstitutionQuote]:
    quotes: list[InstitutionQuote] = []
    seen: set[str] = set()
    site_by_name: dict[str, Sci99Quote | JlcQuote | LongzhongQuote] = {}
    if sci99 is not None:
        site_by_name["卓创资讯"] = sci99
    if jlc is not None:
        site_by_name["金联创"] = jlc
    if longzhong is not None:
        site_by_name["隆众资讯"] = longzhong

    if local_article is not None:
        for inst in local_article.institutions:
            name = inst.name
            if name in seen:
                continue
            seen.add(name)
            site = site_by_name.get(name)
            if name == "隆众资讯" and site is None:
                notes.append("隆众资讯仅本地宝来源，标注为未校验")
                quotes.append(
                    InstitutionQuote(
                        name=name,
                        rate=inst.rate,
                        per_ton=inst.per_ton,
                        direction=inst.direction,
                        verified=False,
                    )
                )
                continue
            if site is not None:
                reason = _mismatch(inst, site)
                if reason:
                    parts: list[str] = []
                    if (
                        inst.rate is not None
                        and site.rate is not None
                        and abs(inst.rate - site.rate) > _RATE_TOLERANCE
                    ):
                        parts.append(f"本地宝 {inst.rate}% / 官网 {site.rate}%")
                    if (
                        inst.per_ton is not None
                        and site.per_ton is not None
                        and abs(inst.per_ton - site.per_ton) > _PER_TON_TOLERANCE
                    ):
                        parts.append(f"本地宝 {inst.per_ton} / 官网 {site.per_ton} 元/吨")
                    notes.append(
                        f"{name} 本地宝与官网不一致（{'；'.join(parts)}），采用官网值"
                    )
                elif (inst.rate is None and site.rate is not None) or (
                    inst.per_ton is None and site.per_ton is not None
                ):
                    notes.append(f"{name} 本地宝缺少变化率或幅度，采用官网值")
                quotes.append(
                    InstitutionQuote(
                        name=name,
                        rate=site.rate if site.rate is not None else inst.rate,
                        per_ton=site.per_ton if site.per_ton is not None else inst.per_ton,
                        direction=site.direction
                        if site.per_ton is not None
                        else inst.direction,
                        verified=True,
                    )
                )
                continue
            quotes.append(
                InstitutionQuote(
                    name=name,
                    rate=inst.rate,
                    per_ton=inst.per_ton,
                    direction=inst.direction,
                    verified=True,
                )
            )
    for name in ("卓创资讯", "金联创", "隆众资讯"):
        site = site_by_name.get(name)
        if site is None or name in seen:
            continue
        seen.add(name)
        quotes.append(
            InstitutionQuote(
                name=name,
                rate=site.rate,
                per_ton=site.per_ton,
                direction=site.direction,
                verified=True,
            )
        )
    return quotes


def _source_entries(quotes: Sequence[InstitutionQuote]) -> list[dict]:
    return [
        {
            "name": quote.name,
            "rate": quote.rate,
            "per_ton": quote.per_ton,
            "verified": quote.verified,
        }
        for quote in quotes
    ]


def _published_at(
    local_article: LocalArticle | None,
    sci99: Sci99Quote | None,
    jlc: JlcQuote | None,
    longzhong: LongzhongQuote | None = None,
) -> datetime | None:
    if local_article is not None and local_article.published_at is not None:
        return local_article.published_at
    fallbacks: list[date] = []
    if sci99 is not None and sci99.updated_at:
        raw = str(sci99.updated_at).strip()[:10]
        try:
            fallbacks.append(date.fromisoformat(raw))
        except ValueError:
            pass
    if jlc is not None and jlc.quote_date is not None:
        fallbacks.append(jlc.quote_date)
    if longzhong is not None and longzhong.quote_date is not None:
        fallbacks.append(longzhong.quote_date)
    if not fallbacks:
        return None
    return datetime.combine(max(fallbacks), time(0, 0))


# ======================== 状态读写辅助 ========================


def save_institution_state(state: Any, provider_id: str, prediction: Prediction) -> None:
    if state is None or prediction.window_date is None or not prediction.sources:
        return
    payload = {
        "window_date": prediction.window_date.isoformat(),
        "workday_n": prediction.workday_n,
        "in_window": prediction.in_window,
        "institutions": [dict(item) for item in prediction.sources],
    }
    try:
        state.set(
            provider_id,
            f"inst:{prediction.window_date.isoformat()}",
            payload,
        )
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 写入机构预测快照失败: {exc}")
        return


def update_price_history(
    state: Any,
    provider_id: str,
    province: str,
    today: date,
    province_prices: ProvincePrices | None,
    keep_days: int = PRICE_HISTORY_KEEP_DAYS,
) -> list[dict]:
    if state is None or not province or province_prices is None:
        return []
    if not province_prices.fuels:
        return []
    key = f"history:{province}"
    try:
        existing = state.get(provider_id, key, [])
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 读取历史价格失败 {key}: {exc}")
        existing = []
    records: list[dict] = []
    if isinstance(existing, list):
        for item in existing:
            if isinstance(item, dict) and item.get("date"):
                records.append(item)
    record = {
        "date": today.isoformat(),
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
    records = [item for item in records if item.get("date") != record["date"]]
    records.append(record)
    records.sort(key=lambda item: str(item.get("date")))
    if keep_days > 0 and len(records) > keep_days:
        records = records[-keep_days:]
    try:
        state.set(provider_id, key, records)
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 写入历史价格失败 {key}: {exc}")
        return records
    return records


def _load_cached_prediction(
    state: Any,
    provider_id: str,
    window_date: date | None,
    *,
    workday_n: int | None,
    days_to_window: int | None,
    notes: Sequence[str],
) -> Prediction | None:
    """读取本窗口上次预测缓存 predict:{window_date}，仅接受 range/direction 且方向非空。"""
    if state is None or window_date is None:
        return None
    key = f"predict:{window_date.isoformat()}"
    try:
        raw = state.get(provider_id, key)
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 读取预测缓存失败 {key}: {exc}")
        return None
    if not isinstance(raw, dict):
        return None
    tier = str(raw.get("tier") or "")
    direction = raw.get("direction")
    if tier not in ("range", "direction") or not direction:
        return None

    def _num(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    per_ton = _num(raw.get("per_ton"))
    per_ton_min = _num(raw.get("per_ton_min"))
    per_ton_max = _num(raw.get("per_ton_max"))
    if tier == "direction":
        per_ton = None
        per_ton_min = None
        per_ton_max = None
        per_liter: dict[str, float] = {}
    else:
        if per_ton is None and per_ton_min is not None and per_ton_max is not None:
            per_ton = (per_ton_min + per_ton_max) / 2.0
        per_liter = _per_liter(per_ton) if per_ton is not None else {}
    return Prediction(
        tier=tier,
        source="self",
        window_date=window_date,
        workday_n=workday_n,
        direction=str(direction),
        per_ton=per_ton,
        per_ton_min=per_ton_min,
        per_ton_max=per_ton_max,
        per_liter=per_liter,
        notes=list(notes) + ["实时取数不足，沿用本窗口上次预测缓存"],
        in_window=True,
        days_to_window=days_to_window,
    )


def _resolve_workday_n(
    local_article: LocalArticle | None,
    sci99: Sci99Quote | None,
    jlc: JlcQuote | None,
    longzhong: LongzhongQuote | None = None,
) -> int | None:
    """取最新更新来源的工作日进度（仅用于展示与记录，不作为输出门槛）。

    本地宝聚合文章可能滞后（例如仍停留在两天前的第 7 个工作日），按各来源的更新
    日期取最新者，同日保持本地宝 > 卓创 > 金联创 > 隆众的优先级，日期缺失 /
    无法解析的视为最早。
    """
    candidates: list[tuple[date, int, int]] = []
    if local_article is not None and local_article.workday_n is not None:
        published = getattr(local_article, "published_at", None)
        if isinstance(published, datetime):
            day = published.date()
        elif isinstance(published, date):
            day = published
        else:
            day = date.min
        candidates.append((day, 0, int(local_article.workday_n)))
    if sci99 is not None and sci99.workday_n is not None:
        raw = str(getattr(sci99, "updated_at", "") or "").strip()[:10]
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            day = date.min
        candidates.append((day, 1, int(sci99.workday_n)))
    if jlc is not None and jlc.workday_n is not None:
        quote_date = getattr(jlc, "quote_date", None)
        day = quote_date if isinstance(quote_date, date) else date.min
        candidates.append((day, 2, int(jlc.workday_n)))
    if longzhong is not None and longzhong.workday_n is not None:
        quote_date = getattr(longzhong, "quote_date", None)
        day = quote_date if isinstance(quote_date, date) else date.min
        candidates.append((day, 3, int(longzhong.workday_n)))
    if not candidates:
        return None
    chosen = max(candidates, key=lambda item: (item[0], -item[1]))
    return chosen[2]


# ======================== 预测主函数 ========================


def compute_prediction(
    *,
    today: date | None = None,
    now: datetime | None = None,
    official_records: Sequence[OfficialAdjustment] | None = None,
    local_article: LocalArticle | None = None,
    sci99: Sci99Quote | None = None,
    jlc: JlcQuote | None = None,
    longzhong: LongzhongQuote | None = None,
    showapi_window_date: date | None = None,
    state: Any = None,
    provider_id: str = "oil_price",
    forecast_enable: bool = True,
    fetch_notes: Sequence[str] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    ignore_window: bool = False,
) -> Prediction:
    window_span = _normalize_window_days(window_days)
    if now is None:
        now = datetime.combine(today, time(0, 0)) if today is not None else datetime.now()
    if today is None:
        today = now.date()
    records = list(official_records or [])
    notes: list[str] = list(fetch_notes or [])

    approx_window, approx_workday = _approx_cycle(records, today)
    window_date: date | None = None
    if local_article is not None:
        window_date = local_article.window_date
    elif sci99 is not None and sci99.window_date is not None:
        window_date = sci99.window_date
    elif jlc is not None and jlc.window_date is not None:
        window_date = jlc.window_date
    elif longzhong is not None and longzhong.window_date is not None:
        window_date = longzhong.window_date
    if window_date is None:
        window_date = showapi_window_date
    if window_date is None:
        window_date = approx_window

    workday_n: int | None = _resolve_workday_n(local_article, sci99, jlc, longzhong)
    if workday_n is None:
        workday_n = approx_workday

    # 1) 官方口径：今天或明天生效的最新官方记录都算官方档；两天都有记录时
    # 今天优先（已在生效的官方结果更准）。窗口日仍为生效日前一天。
    official_hit = _official_hit(records, today)
    if official_hit is not None:
        gas = float(official_hit.gas_per_ton)
        direction = "up" if gas > 0 else "down" if gas < 0 else "flat"
        per_ton = abs(gas)
        official_window = official_hit.effective_date - timedelta(days=1)
        in_window, days_to_window = _window_fields(official_window, today, window_span)
        official_note = (
            "官方调价已生效" if official_hit.effective_date == today else "官方调价已落地"
        )
        return Prediction(
            tier="official",
            source="official",
            window_date=official_window,
            workday_n=workday_n,
            direction=direction,
            per_ton=_round2(per_ton),
            per_liter=_per_liter(per_ton),
            sources=[
                {
                    "name": "发改委",
                    "rate": None,
                    "per_ton": gas,
                    "verified": True,
                }
            ],
            notes=notes + [official_note],
            in_window=in_window,
            days_to_window=days_to_window,
        )

    in_window, days_to_window = _window_fields(window_date, today, window_span)

    if not forecast_enable:
        return Prediction(
            tier="countdown",
            source="self",
            window_date=window_date,
            workday_n=workday_n,
            notes=notes + ["未启用调价预测"],
            in_window=in_window,
            days_to_window=days_to_window,
        )

    # 复述守卫：官方未落地但文章发布时间 >= 窗口日且当前已过窗口日 12:00
    guard_triggered = False
    if window_date is not None:
        published = _published_at(local_article, sci99, jlc, longzhong)
        cutoff_time = datetime.combine(window_date, time(REPOST_GUARD_HOUR, 0))
        if published is not None and published.date() >= window_date and now > cutoff_time:
            guard_triggered = True
            notes.append(
                f"复述守卫触发：内容发布于 {published:%Y-%m-%d %H:%M}，"
                f"已过窗口日 {window_date} 12:00，弃用机构值"
            )

    quotes: list[InstitutionQuote] = []
    if not guard_triggered:
        quotes = _assemble_institutions(local_article, sci99, jlc, notes, longzhong)
    if quotes:
        source_entries = _source_entries(quotes)
        if not in_window:
            if not ignore_window:
                return Prediction(
                    tier="countdown",
                    source="inst",
                    window_date=window_date,
                    workday_n=workday_n,
                    sources=source_entries,
                    notes=notes
                    + [
                        f"非预测窗口期（调价窗口日及前 {window_span - 1} 天之外），不输出预测数值"
                    ],
                    in_window=in_window,
                    days_to_window=days_to_window,
                )
            notes.append(
                f"非预测窗口期（调价窗口日及前 {window_span - 1} 天之外），强制查询输出机构预测"
            )
        valid = [q for q in quotes if q.verified and q.per_ton is not None]
        if not valid:
            valid = [q for q in quotes if q.per_ton is not None]
            if valid:
                notes.append("无已校验机构值，采用未校验来源出预测")
        values = [float(q.per_ton) for q in valid]
        if values:
            median = statistics.median(values)
            direction = _direction_from_pred(median)
            notes.append(
                "窗口期内按机构预测输出"
                if in_window
                else "非窗口期强制查询，按机构预测输出"
            )
            if direction == "flat":
                notes.append(f"|中位| {abs(median):.1f} < {STRANDED_LINE}（搁浅）")
                return Prediction(
                    tier="direction",
                    source="inst",
                    window_date=window_date,
                    workday_n=workday_n,
                    direction="flat",
                    sources=source_entries,
                    notes=notes,
                    in_window=in_window,
                    days_to_window=days_to_window,
                )
            return Prediction(
                tier="range",
                source="inst",
                window_date=window_date,
                workday_n=workday_n,
                direction=direction,
                per_ton=_round2(median),
                per_ton_min=_round2(min(values)),
                per_ton_max=_round2(max(values)),
                per_liter=_per_liter(median),
                sources=source_entries,
                notes=notes,
                in_window=in_window,
                days_to_window=days_to_window,
            )
        notes.append("机构预测数值均不可用")
    else:
        notes.append("无机构预测数据")

    # 机构预测不可用：窗口期内优先沿用本窗口上次预测缓存，否则只输出倒计时
    if not in_window:
        return Prediction(
            tier="countdown",
            source="self",
            window_date=window_date,
            workday_n=workday_n,
            notes=notes
            + [f"非预测窗口期（调价窗口日及前 {window_span - 1} 天之外），不输出预测数值"],
            in_window=in_window,
            days_to_window=days_to_window,
        )
    if window_date is None:
        return Prediction(
            tier="countdown",
            source="self",
            workday_n=workday_n,
            notes=notes + ["缺少调价窗口日，暂无预测数值"],
            in_window=in_window,
            days_to_window=days_to_window,
        )
    cached = _load_cached_prediction(
        state,
        provider_id,
        window_date,
        workday_n=workday_n,
        days_to_window=days_to_window,
        notes=notes,
    )
    if cached is not None:
        return cached
    return Prediction(
        tier="countdown",
        source="self",
        window_date=window_date,
        workday_n=workday_n,
        notes=notes,
        in_window=in_window,
        days_to_window=days_to_window,
    )


# ======================== 取数编排（供 Provider 调用） ========================


def _valid_bendibao_url(value: Any) -> str:
    """校验本地宝趋势预测文章 https 链接形态；非法返回空字符串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or host != sources.BENDIBAO_HOST:
        return ""
    if not re.fullmatch(r"/show\d+\.html", parsed.path or ""):
        return ""
    return text


async def _resolve_discovered_bendibao(
    state: Any,
    provider_id: str,
    today: date,
    notes: list[str],
    *,
    fetch: Any = None,
) -> str:
    """本地宝来源：优先读按天缓存 bendibao_url:{date}，否则自动发现并写缓存。

    自动发现在工作线程执行（fetch 为调用方的带预算取数闭包；缺省走 sources.run_fetch），
    状态缓存的读写仍留在事件循环线程。
    """
    cache_key = f"bendibao_url:{today.isoformat()}"
    if state is not None:
        try:
            cached = _valid_bendibao_url(state.get(provider_id, cache_key))
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 读取本地宝缓存失败: {exc}")
            cached = ""
        if cached:
            return cached
    try:
        if fetch is not None:
            discovered = await fetch(
                sources.share_key("bendibao_url", today),
                sources.discover_bendibao_url,
            )
        else:
            discovered = await sources.run_fetch(sources.discover_bendibao_url)
    except Exception as exc:
        logger.warning(f"[推送中心][oil_price] 本地宝当轮文章发现异常: {exc}")
        discovered = None
        notes.append(f"本地宝当轮文章发现失败: {exc}")
    url = _valid_bendibao_url(discovered)
    if not url:
        if not any("本地宝当轮文章发现失败" in note for note in notes):
            notes.append("本地宝当轮文章发现失败: 未找到趋势预测文章链接")
        return ""
    if state is not None:
        try:
            state.set(provider_id, cache_key, url)
        except Exception as exc:
            logger.warning(f"[推送中心][oil_price] 写入本地宝链接缓存失败: {exc}")
    return url


async def run_forecast(
    *,
    config: dict | None = None,
    province: str = DEFAULT_PROVINCE,
    state: Any = None,
    provider_id: str = "oil_price",
    now: datetime | None = None,
    allow_network: bool = True,
    window_days: int | None = None,
    fetch_share: Any = None,
    ignore_window: bool = False,
) -> tuple[Prediction, ProvincePrices | None]:
    values = dict(config or {})
    requested_window_days = (
        window_days if window_days is not None else values.get("window_days")
    )
    window_span = _normalize_window_days(requested_window_days)
    current = now or datetime.now()
    today = current.date()
    notes: list[str] = []

    official_records: list[OfficialAdjustment] = []
    province_prices: ProvincePrices | None = None
    local_article: LocalArticle | None = None
    sci99: Sci99Quote | None = None
    jlc: JlcQuote | None = None
    longzhong: LongzhongQuote | None = None

    app_key = str(values.get("app_key") or "").strip()
    inst_sources = normalize_inst_sources(values.get("inst_sources"))
    inst_verify = to_bool(values.get("inst_verify", True), True)
    forecast_enable = to_bool(values.get("forecast_enable", True), True)

    # 取数总预算：所有外联共享同一个截止时刻，剩余预算耗尽后每次取数都按「取数失败」
    # 降级（源失败注记 + compute_prediction 既有降级链），不让整次构建无限挂住。
    loop = asyncio.get_running_loop()
    fetch_deadline = loop.time() + float(sources.FETCH_TOTAL_TIMEOUT_SECONDS)

    async def _fetch(key: tuple, fetcher: Any, *args: Any) -> Any:
        remaining = fetch_deadline - loop.time()
        if remaining <= 0:
            raise sources.SourceRequestError(
                f"取数总耗时超过 {float(sources.FETCH_TOTAL_TIMEOUT_SECONDS):.0f} 秒，"
                "已按取数失败降级"
            )
        return await sources.fetch_shared(
            fetch_share, key, fetcher, *args, wait_timeout=remaining
        )

    if allow_network:
        try:
            official_records = await _fetch(
                sources.share_key("official", today),
                sources.fetch_official_adjustments,
                today,
            )
        except SourceError as exc:
            notes.append(f"官方调价记录获取失败: {exc}")
        if app_key:
            try:
                province_prices = await _fetch(
                    sources.showapi_share_key(today, province, app_key),
                    sources.fetch_showapi_province,
                    app_key,
                    province,
                )
            except SourceError as exc:
                notes.append(f"ShowAPI 油价获取失败: {exc}")

    # 官方已落地（今天或明天生效）时无需再抓取机构数据
    official_landed = _official_hit(official_records, today) is not None

    if allow_network and forecast_enable and not official_landed:

        async def _try_bendibao() -> bool:
            nonlocal local_article
            url = await _resolve_discovered_bendibao(
                state, provider_id, today, notes, fetch=_fetch
            )
            if not url:
                return False
            try:
                local_article = await _fetch(
                    sources.share_key("bendibao_article", today, url),
                    sources.fetch_bendibao_article,
                    url,
                )
            except SourceError as exc:
                notes.append(f"本地宝文章获取或解析失败: {exc}")
                return False
            return local_article is not None

        async def _try_sci99() -> bool:
            nonlocal sci99
            try:
                sci99 = await _fetch(
                    sources.share_key("sci99", today),
                    sources.fetch_sci99_refined_oil,
                )
            except SourceError as exc:
                notes.append(f"卓创官网获取或解析失败: {exc}")
                return False
            return sci99 is not None

        async def _try_jlc() -> bool:
            nonlocal jlc
            try:
                jlc = await _fetch(
                    sources.share_key("jlc", today),
                    sources.fetch_jlc_chengpy,
                )
            except SourceError as exc:
                notes.append(f"金联创官网获取或解析失败: {exc}")
                return False
            return jlc is not None

        async def _try_longzhong() -> bool:
            nonlocal longzhong
            try:
                longzhong = await _fetch(
                    sources.share_key("longzhong", today),
                    sources.fetch_longzhong,
                )
            except SourceError as exc:
                notes.append(f"隆众价格中心获取或解析失败: {exc}")
                return False
            return longzhong is not None

        triers = {
            "bendibao": _try_bendibao,
            "sci99": _try_sci99,
            "jlc": _try_jlc,
            "longzhong": _try_longzhong,
        }
        attempted: set[str] = set()
        for name in inst_sources:
            attempted.add(name)
            if await triers[name]():
                break
        if inst_verify:
            # 校验开启：补齐未尝试过的官网来源，用于交叉校验与兜底；
            # 隆众仅在配置来源列表中包含时才抓取（保持旧配置的取数行为不变）
            for name in ("sci99", "jlc", "longzhong"):
                if name == "longzhong" and name not in inst_sources:
                    continue
                if name not in attempted:
                    attempted.add(name)
                    await triers[name]()
    prediction = compute_prediction(
        today=today,
        now=current,
        official_records=official_records,
        local_article=local_article,
        sci99=sci99,
        jlc=jlc,
        longzhong=longzhong,
        showapi_window_date=province_prices.window_date() if province_prices else None,
        state=state,
        provider_id=provider_id,
        forecast_enable=forecast_enable,
        fetch_notes=notes,
        window_days=window_span,
        ignore_window=ignore_window,
    )
    save_institution_state(state, provider_id, prediction)
    if province_prices is not None:
        update_price_history(state, provider_id, province, today, province_prices)
    return prediction, province_prices
