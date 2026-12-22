"""油价调价预测引擎（N3）。

输出统一 Prediction：官方口径优先；窗口期内必须给出预测（仅非窗口期或
forecast_enable=False 才返回 countdown）：机构值主路（官网优先：本地宝与官网
不一致时采用官网值；分歧降级为方向）给出点值/区间/方向；机构不可用、被复述
守卫拦截或与自算方向相反时走自算兜底（缺源、落后、换月异常或数据不足的源
剔除后用剩余源继续计算，无多数方向时只报方向）；实时取数全部不可用时沿用
本窗口上次预测缓存。所有时间均可通过 today / now 注入，便于离线测试。
"""

from __future__ import annotations

import re
import statistics
import urllib.parse
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Sequence

from . import sources
from .params import (
    DEFAULT_WINDOW_DAYS,
    FORECAST_K,
    LITER_COEFFICIENTS,
    PRICE_HISTORY_KEEP_DAYS,
    RANGE_WIDTH_THRESHOLD,
    RESIDUAL_DEGRADE_THRESHOLD,
    SC_ROLLOVER_MAX_PCT,
    SELF_DIRECTION_MAX_WIDTH,
    SELF_RANGE_WIDTH,
    STRANDED_LINE,
    WORKDAY_THRESHOLD,
)
from .sources import (
    InstitutionQuote,
    JlcQuote,
    LocalArticle,
    OfficialAdjustment,
    ProvincePrices,
    Sci99Quote,
    SourceError,
)

_RATE_TOLERANCE = 0.01  # 百分点
_PER_TON_TOLERANCE = 1.0  # 元/吨
_SELF_LOOKBACK = 10
_SELF_CUTOFF_WORKDAYS = 3
_STALE_WORKDAYS = 3
INST_SOURCE_VALUES = ("bendibao", "sci99", "jlc")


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
    return picked or list(INST_SOURCE_VALUES)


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


@dataclass
class _SelfResult:
    tier: str
    direction: str | None = None
    per_ton: float | None = None
    per_ton_min: float | None = None
    per_ton_max: float | None = None
    notes: list[str] = field(default_factory=list)
    predictions: dict[str, float] = field(default_factory=dict)


# ======================== 日期 / 工作日辅助 ========================


def _add_workdays(day: date, count: int) -> date:
    cur = day
    remaining = count
    while remaining > 0:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            remaining -= 1
    return cur


def _sub_workdays(day: date, count: int) -> date:
    cur = day
    remaining = count
    while remaining > 0:
        cur -= timedelta(days=1)
        if cur.weekday() < 5:
            remaining -= 1
    return cur


def _workdays_between(start: date, end: date) -> int:
    if end <= start:
        return 0
    total = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            total += 1
        cur += timedelta(days=1)
    return total


def _workdays_inclusive(start: date, end: date) -> int:
    if end < start:
        return 0
    total = 0
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            total += 1
        cur += timedelta(days=1)
    return total


def _approx_cycle(
    official_records: Sequence[OfficialAdjustment], today: date
) -> tuple[date | None, int | None]:
    """由官方生效日推算下一次窗口日与当前工作日近似数。"""
    candidates = [r.effective_date for r in official_records if r.effective_date <= today]
    if not candidates:
        return None, None
    current = max(candidates)
    nxt = _add_workdays(current, 10)
    while nxt <= today:
        current = nxt
        nxt = _add_workdays(current, 10)
    return nxt - timedelta(days=1), _workdays_inclusive(current, today)


def _previous_effective(
    official_records: Sequence[OfficialAdjustment], today: date
) -> date | None:
    candidates = [r.effective_date for r in official_records if r.effective_date <= today]
    return max(candidates) if candidates else None


def _normalize_window_days(value: Any = None) -> int:
    """预测窗口期天数：非法或缺失回退默认 4，数值夹在 1..15。"""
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
    return max(1, min(15, span))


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


def _majority_direction(quotes: Sequence[InstitutionQuote]) -> str | None:
    counts: dict[str, int] = {"up": 0, "down": 0, "flat": 0}
    for quote in quotes:
        if quote.direction in counts:
            counts[quote.direction] += 1
    order = sorted(counts.items(), key=lambda item: item[1], reverse=True)
    if not order or order[0][1] < 2:
        return None
    if len(order) > 1 and order[0][1] == order[1][1]:
        return None
    return order[0][0] if order[0][0] in ("up", "down") else "flat"


# ======================== 机构交叉校验 ========================


def _mismatch(local: InstitutionQuote, site: Sci99Quote | JlcQuote) -> str | None:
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
) -> list[InstitutionQuote]:
    quotes: list[InstitutionQuote] = []
    seen: set[str] = set()
    site_by_name: dict[str, Sci99Quote | JlcQuote] = {}
    if sci99 is not None:
        site_by_name["卓创资讯"] = sci99
    if jlc is not None:
        site_by_name["金联创"] = jlc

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
                        parts.append(
                            f"本地宝 {inst.per_ton} / 官网 {site.per_ton} 元/吨"
                        )
                    notes.append(
                        f"{name} 本地宝与官网不一致（{'；'.join(parts)}），采用官网值"
                    )
                    quotes.append(
                        InstitutionQuote(
                            name=name,
                            rate=site.rate,
                            per_ton=site.per_ton,
                            direction=site.direction,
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
    for name in ("卓创资讯", "金联创"):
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
    if not fallbacks:
        return None
    return datetime.combine(max(fallbacks), time(0, 0))


# ======================== 自算兜底 ========================


def _compute_source_pred(
    pairs: Sequence[tuple[date, float]],
    prev_effective: date,
    cutoff: date,
    k: float,
) -> float | None:
    ordered = sorted(pairs, key=lambda item: item[0])
    if not ordered:
        return None
    dates = [item[0] for item in ordered]
    values = [float(item[1]) for item in ordered]
    ka = bisect_right(dates, prev_effective - timedelta(days=1))
    if ka < _SELF_LOOKBACK:
        return None
    previous_mean = sum(values[ka - _SELF_LOOKBACK : ka]) / _SELF_LOOKBACK
    kb = bisect_right(dates, cutoff)
    if kb <= ka:
        return None
    current_mean = sum(values[ka:kb]) / (kb - ka)
    return k * (current_mean - previous_mean)


def _sc_rollover_anomaly(pairs: Sequence[tuple[date, float]]) -> str | None:
    ordered = sorted(pairs, key=lambda item: item[0])
    recent = ordered[-20:]
    for (d1, v1), (d2, v2) in zip(recent, recent[1:]):
        if v1 <= 0:
            continue
        if abs(v2 / v1 - 1.0) > SC_ROLLOVER_MAX_PCT:
            return f"SC 换月跳空异常（{d1} {v1} → {d2} {v2}）"
    return None


def _self_calc(
    series_map: dict[str, Sequence[tuple[date, float]]],
    prev_effective: date,
    window_date: date,
) -> _SelfResult:
    notes: list[str] = []
    available: dict[str, Sequence[tuple[date, float]]] = {
        name: series_map[name]
        for name in ("brent", "wti", "sc")
        if series_map.get(name)
    }
    missing = [name for name in ("brent", "wti", "sc") if name not in available]
    if missing:
        notes.append(f"自算数据源缺失: {', '.join(missing)}，用剩余源继续")

    usable: dict[str, Sequence[tuple[date, float]]] = {}
    for name, pairs in available.items():
        if name not in FORECAST_K:
            continue
        latest = max(item[0] for item in pairs)
        lag = _workdays_between(latest, window_date)
        if lag > _STALE_WORKDAYS:
            notes.append(
                f"{name} 最新交易日 {latest} 落后窗口日 {lag} 个工作日 > {_STALE_WORKDAYS}，剔除该源"
            )
            continue
        if name == "sc":
            anomaly = _sc_rollover_anomaly(pairs)
            if anomaly:
                notes.append(f"{anomaly}，剔除该源")
                continue
        usable[name] = pairs

    cutoff = _sub_workdays(window_date, _SELF_CUTOFF_WORKDAYS)
    predictions: dict[str, float] = {}
    for name in ("brent", "wti", "sc"):
        if name not in usable:
            continue
        value = _compute_source_pred(
            usable[name], prev_effective, cutoff, FORECAST_K[name]
        )
        if value is None:
            notes.append(f"{name} 自算数据不足，剔除该源")
            continue
        predictions[name] = value

    if not predictions:
        return _SelfResult(tier="countdown", notes=notes + ["自算数据源均不可用"])

    values = list(predictions.values())
    source_label = f"{len(values)} 源"
    median = statistics.median(values)
    width = max(values) - min(values)
    if abs(median) < STRANDED_LINE:
        return _SelfResult(
            tier="direction",
            direction="flat",
            notes=notes
            + [f"自算中位 {median:.1f} 在搁浅边界 |<{STRANDED_LINE}|，只报搁浅方向"],
            predictions=predictions,
        )
    directions = [_direction_from_pred(value) for value in values]
    counts = {key: directions.count(key) for key in ("up", "down", "flat")}
    top_dir, top_count = max(counts.items(), key=lambda item: item[1])
    majority = (
        top_count >= 2
        and top_count * 2 > len(directions)
        and top_dir in ("up", "down")
    )
    fallback_direction = _direction_from_pred(median)
    if fallback_direction == "flat":
        fallback_direction = "up" if median > 0 else "down"
    if width > SELF_DIRECTION_MAX_WIDTH:
        direction = top_dir if majority else fallback_direction
        return _SelfResult(
            tier="direction",
            direction=direction,
            notes=notes
            + [f"自算窗宽 {width:.1f} > {SELF_DIRECTION_MAX_WIDTH}，只报方向"],
            predictions=predictions,
        )
    all_same = (
        all(item == directions[0] for item in directions)
        and directions[0] in ("up", "down")
    )
    if all_same and width <= SELF_RANGE_WIDTH:
        return _SelfResult(
            tier="range",
            direction=directions[0],
            per_ton=_round2(median),
            per_ton_min=_round2(min(values) - 100.0),
            per_ton_max=_round2(max(values) + 100.0),
            notes=notes + [f"{source_label}同向且窗宽≤200，给出中位点与扩展区间"],
            predictions=predictions,
        )
    if all_same and width <= SELF_DIRECTION_MAX_WIDTH:
        return _SelfResult(
            tier="direction",
            direction=directions[0],
            notes=notes + [f"{source_label}同向但窗宽 {width:.1f} 位于 200–250，只报方向"],
            predictions=predictions,
        )
    if majority and width <= SELF_DIRECTION_MAX_WIDTH:
        return _SelfResult(
            tier="direction",
            direction=top_dir,
            notes=notes
            + [
                f"{source_label} {top_count}:{len(directions) - top_count} 多数一致，只报方向"
            ],
            predictions=predictions,
        )
    direction = top_dir if majority else fallback_direction
    return _SelfResult(
        tier="direction",
        direction=direction,
        notes=notes + ["自算方向分歧且无 2:1 多数，只报方向"],
        predictions=predictions,
    )


# ======================== 状态读写辅助 ========================


def load_previous_residual(
    state: Any, provider_id: str, window_date: date | None
) -> float | None:
    if state is None or window_date is None:
        return None
    key = f"track:{window_date.isoformat()}"
    try:
        raw = state.get(provider_id, key)
    except Exception:
        return None
    if raw is None:
        return None
    value: Any = raw
    if isinstance(raw, dict):
        value = None
        for field_name in ("abs_residual", "residual", "last_abs_residual", "value"):
            if field_name in raw:
                value = raw[field_name]
                break
    if isinstance(value, bool) or value is None:
        return None
    try:
        return abs(float(value))
    except (TypeError, ValueError):
        return None


def save_track_residual(
    state: Any, provider_id: str, window_date: date | None, residual: float
) -> None:
    if state is None or window_date is None:
        return
    try:
        state.set(
            provider_id,
            f"track:{window_date.isoformat()}",
            {"abs_residual": abs(float(residual))},
        )
    except Exception:
        return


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
    except Exception:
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
    except Exception:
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
    except Exception:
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
    except Exception:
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


def _apply_residual(prediction: Prediction, state: Any, provider_id: str) -> Prediction:
    if prediction.tier != "range":
        return prediction
    residual = load_previous_residual(state, provider_id, prediction.window_date)
    if residual is None or residual <= RESIDUAL_DEGRADE_THRESHOLD:
        return prediction
    prediction.tier = "direction"
    prediction.per_ton = None
    prediction.per_ton_min = None
    prediction.per_ton_max = None
    prediction.per_liter = {}
    prediction.notes.append(
        f"上一轮残差 {residual:.1f} 元/吨 > {RESIDUAL_DEGRADE_THRESHOLD}，本轮降级为方向"
    )
    return prediction


# ======================== 预测主函数 ========================


def compute_prediction(
    *,
    today: date | None = None,
    now: datetime | None = None,
    official_records: Sequence[OfficialAdjustment] | None = None,
    local_article: LocalArticle | None = None,
    sci99: Sci99Quote | None = None,
    jlc: JlcQuote | None = None,
    showapi_window_date: date | None = None,
    brent: Sequence[tuple[date, float]] | None = None,
    wti: Sequence[tuple[date, float]] | None = None,
    sc: Sequence[tuple[date, float]] | None = None,
    state: Any = None,
    provider_id: str = "oil_price",
    forecast_enable: bool = True,
    inst_verify: bool = True,
    fetch_notes: Sequence[str] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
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
    if window_date is None:
        window_date = showapi_window_date
    if window_date is None:
        window_date = approx_window

    if local_article is not None:
        workday_n: int | None = local_article.workday_n
    elif sci99 is not None and sci99.workday_n is not None:
        workday_n = sci99.workday_n
    elif jlc is not None and jlc.workday_n is not None:
        workday_n = jlc.workday_n
    else:
        workday_n = approx_workday

    # 1) 官方口径：最新官方记录 DIM_DATE == 明天
    tomorrow = today + timedelta(days=1)
    official_hit = next(
        (
            rec
            for rec in records
            if rec.effective_date == tomorrow and rec.gas_per_ton is not None
        ),
        None,
    )
    if official_hit is not None:
        gas = float(official_hit.gas_per_ton)
        direction = "up" if gas > 0 else "down" if gas < 0 else "flat"
        per_ton = abs(gas)
        official_window = tomorrow - timedelta(days=1)
        in_window, days_to_window = _window_fields(
            official_window, today, window_span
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
            notes=notes + ["官方调价已落地"],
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
        published = _published_at(local_article, sci99, jlc)
        cutoff_time = datetime.combine(window_date, time(12, 0))
        if published is not None and published.date() >= window_date and now > cutoff_time:
            guard_triggered = True
            notes.append(
                f"复述守卫触发：内容发布于 {published:%Y-%m-%d %H:%M}，"
                f"已过窗口日 {window_date} 12:00，弃用机构值"
            )

    series_map: dict[str, Sequence[tuple[date, float]]] = {}
    if brent:
        series_map["brent"] = list(brent)
    if wti:
        series_map["wti"] = list(wti)
    if sc:
        series_map["sc"] = list(sc)

    quotes: list[InstitutionQuote] = []
    if not guard_triggered:
        quotes = _assemble_institutions(local_article, sci99, jlc, notes)
        if quotes:
            source_entries = _source_entries(quotes)
            if not in_window:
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
            valid = [q for q in quotes if q.verified and q.per_ton is not None]
            if not valid:
                unverified = [q for q in quotes if q.per_ton is not None]
                if unverified:
                    notes.append("无已校验机构值，采用未校验来源出预测")
                    valid = unverified
            if valid:
                values = [float(q.per_ton) for q in valid]
                median = statistics.median(values)
                all_values = [float(q.per_ton) for q in quotes if q.per_ton is not None]
                width = max(all_values) - min(all_values) if len(all_values) >= 2 else 0.0
                if len(values) == 1:
                    notes.append("仅 1 家有效机构，中位值退化为该机构点值")
                direction = _direction_from_pred(median)
                if width > RANGE_WIDTH_THRESHOLD:
                    majority = _majority_direction(quotes)
                    direction = majority or direction
                    prediction = Prediction(
                        tier="direction",
                        source="inst",
                        window_date=window_date,
                        workday_n=workday_n,
                        direction=direction,
                        sources=source_entries,
                        notes=notes
                        + [
                            f"机构分歧区间宽度 {width:.1f} > {RANGE_WIDTH_THRESHOLD}，只报方向"
                        ],
                        in_window=in_window,
                        days_to_window=days_to_window,
                    )
                elif abs(median) < STRANDED_LINE:
                    prediction = Prediction(
                        tier="direction",
                        source="inst",
                        window_date=window_date,
                        workday_n=workday_n,
                        direction="flat",
                        sources=source_entries,
                        notes=notes
                        + [
                            f"|中位| {abs(median):.1f} < {STRANDED_LINE}（搁浅边界），只报方向"
                        ],
                        in_window=in_window,
                        days_to_window=days_to_window,
                    )
                else:
                    detailed = (
                        workday_n is not None and workday_n >= WORKDAY_THRESHOLD
                    ) or (days_to_window is not None and days_to_window <= 1)
                    per_ton_value = _round2(median)
                    per_ton_min = _round2(min(values)) if detailed else None
                    per_ton_max = _round2(max(values)) if detailed else None
                    notes.append(
                        "窗口期后半段/第9个工作日起给出区间"
                        if detailed
                        else "窗口期内给出机构中位点值"
                    )
                    prediction = Prediction(
                        tier="range",
                        source="inst",
                        window_date=window_date,
                        workday_n=workday_n,
                        direction=direction,
                        per_ton=per_ton_value,
                        per_ton_min=per_ton_min,
                        per_ton_max=per_ton_max,
                        per_liter=_per_liter(median),
                        sources=source_entries,
                        notes=notes,
                        in_window=in_window,
                        days_to_window=days_to_window,
                    )

                # 机构与自算方向相反 → 只报方向并标记 conflict
                if prediction.direction in ("up", "down"):
                    prev_effective = _previous_effective(records, today)
                    if prev_effective is not None and window_date is not None:
                        self_result = _self_calc(series_map, prev_effective, window_date)
                        if (
                            self_result.tier in ("range", "direction")
                            and self_result.direction in ("up", "down")
                            and self_result.direction != prediction.direction
                        ):
                            prediction.tier = "direction"
                            prediction.per_ton = None
                            prediction.per_ton_min = None
                            prediction.per_ton_max = None
                            prediction.per_liter = {}
                            prediction.conflict = True
                            prediction.notes.append(
                                f"机构方向 {prediction.direction} 与自算方向 "
                                f"{self_result.direction} 相反，仅报方向并标记冲突"
                            )
                return _apply_residual(prediction, state, provider_id)
            notes.append("机构值均不可用，回退自算兜底")
        else:
            notes.append("无机构预测数据，回退自算兜底")

    # 3) 自算兜底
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
            notes=notes + ["缺少调价窗口日，无法自算"],
            in_window=in_window,
            days_to_window=days_to_window,
        )
    prev_effective = _previous_effective(records, today)
    if prev_effective is None:
        notes.append("缺少上一生效日，无法自算")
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
    self_result = _self_calc(series_map, prev_effective, window_date)
    if self_result.tier == "range" and self_result.per_ton is not None:
        prediction = Prediction(
            tier="range",
            source="self",
            window_date=window_date,
            workday_n=workday_n,
            direction=self_result.direction,
            per_ton=self_result.per_ton,
            per_ton_min=self_result.per_ton_min,
            per_ton_max=self_result.per_ton_max,
            per_liter=_per_liter(self_result.per_ton),
            notes=notes + self_result.notes,
            in_window=in_window,
            days_to_window=days_to_window,
        )
    elif self_result.tier == "direction":
        prediction = Prediction(
            tier="direction",
            source="self",
            window_date=window_date,
            workday_n=workday_n,
            direction=self_result.direction,
            notes=notes + self_result.notes,
            in_window=in_window,
            days_to_window=days_to_window,
        )
    else:
        prediction = Prediction(
            tier="countdown",
            source="self",
            window_date=window_date,
            workday_n=workday_n,
            notes=notes + self_result.notes,
            in_window=in_window,
            days_to_window=days_to_window,
        )
        cached = _load_cached_prediction(
            state,
            provider_id,
            window_date,
            workday_n=workday_n,
            days_to_window=days_to_window,
            notes=prediction.notes,
        )
        if cached is not None:
            return cached
    return _apply_residual(prediction, state, provider_id)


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


def _resolve_discovered_bendibao(
    state: Any, provider_id: str, today: date, notes: list[str]
) -> str:
    """本地宝来源：优先读按天缓存 bendibao_url:{date}，否则自动发现并写缓存。"""
    cache_key = f"bendibao_url:{today.isoformat()}"
    if state is not None:
        try:
            cached = _valid_bendibao_url(state.get(provider_id, cache_key))
        except Exception:
            cached = ""
        if cached:
            return cached
    try:
        discovered = sources.discover_bendibao_url()
    except Exception as exc:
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
        except Exception:
            pass
    return url


def _cfg_bool(values: dict, key: str, default: bool) -> bool:
    if key not in values or values.get(key) is None:
        return default
    value = values.get(key)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "y"):
            return True
        if text in ("0", "false", "no", "off", "n", ""):
            return False
    return bool(value)


async def run_forecast(
    *,
    config: dict | None = None,
    province: str = "江苏",
    state: Any = None,
    provider_id: str = "oil_price",
    now: datetime | None = None,
    allow_network: bool = True,
    window_days: int | None = None,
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
    brent: list[tuple[date, float]] = []
    wti: list[tuple[date, float]] = []
    sc: list[tuple[date, float]] = []

    app_key = str(values.get("app_key") or "").strip()
    inst_sources = normalize_inst_sources(values.get("inst_sources"))
    inst_verify = _cfg_bool(values, "inst_verify", True)
    forecast_enable = _cfg_bool(values, "forecast_enable", True)

    if allow_network:
        try:
            official_records = sources.fetch_official_adjustments()
        except SourceError as exc:
            notes.append(f"官方调价记录获取失败: {exc}")
        if app_key:
            try:
                province_prices = sources.fetch_showapi_province(app_key, province)
            except SourceError as exc:
                notes.append(f"ShowAPI 油价获取失败: {exc}")

    tomorrow = today + timedelta(days=1)
    official_landed = any(
        rec.effective_date == tomorrow and rec.gas_per_ton is not None
        for rec in official_records
    )

    if allow_network and forecast_enable and not official_landed:

        def _try_bendibao() -> bool:
            nonlocal local_article
            url = _resolve_discovered_bendibao(state, provider_id, today, notes)
            if not url:
                return False
            try:
                local_article = sources.fetch_bendibao_article(url)
            except SourceError as exc:
                notes.append(f"本地宝文章获取或解析失败: {exc}")
                return False
            return local_article is not None

        def _try_sci99() -> bool:
            nonlocal sci99
            try:
                sci99 = sources.fetch_sci99_refined_oil()
            except SourceError as exc:
                notes.append(f"卓创官网获取或解析失败: {exc}")
                return False
            return sci99 is not None

        def _try_jlc() -> bool:
            nonlocal jlc
            try:
                jlc = sources.fetch_jlc_chengpy()
            except SourceError as exc:
                notes.append(f"金联创官网获取或解析失败: {exc}")
                return False
            return jlc is not None

        triers = {
            "bendibao": _try_bendibao,
            "sci99": _try_sci99,
            "jlc": _try_jlc,
        }
        attempted: set[str] = set()
        for name in inst_sources:
            attempted.add(name)
            if triers[name]():
                break
        if inst_verify:
            # 校验开启：补齐未尝试过的官网来源，用于交叉校验与兜底
            for name in ("sci99", "jlc"):
                if name not in attempted:
                    attempted.add(name)
                    triers[name]()
        provisional_window: date | None = None
        if local_article is not None:
            provisional_window = local_article.window_date
        elif sci99 is not None and sci99.window_date is not None:
            provisional_window = sci99.window_date
        elif jlc is not None and jlc.window_date is not None:
            provisional_window = jlc.window_date
        elif province_prices is not None:
            provisional_window = province_prices.window_date()
        if provisional_window is None:
            provisional_window, _ = _approx_cycle(official_records, today)
        in_window, _ = _window_fields(provisional_window, today, window_span)
        if in_window:
            try:
                brent = sources.fetch_eia_brent()
            except SourceError as exc:
                notes.append(f"EIA Brent 获取或解析失败: {exc}")
            try:
                wti = sources.fetch_eia_wti()
            except SourceError as exc:
                notes.append(f"EIA WTI 获取或解析失败: {exc}")
                try:
                    wti = sources.fetch_eastmoney_wti()
                except SourceError as fallback_exc:
                    notes.append(f"东财 WTI 获取或解析失败: {fallback_exc}")
            try:
                sc = sources.fetch_sina_sc0()
            except SourceError as exc:
                notes.append(f"新浪 SC0 获取或解析失败: {exc}")

    prediction = compute_prediction(
        today=today,
        now=current,
        official_records=official_records,
        local_article=local_article,
        sci99=sci99,
        jlc=jlc,
        showapi_window_date=province_prices.window_date() if province_prices else None,
        brent=brent,
        wti=wti,
        sc=sc,
        state=state,
        provider_id=provider_id,
        forecast_enable=forecast_enable,
        inst_verify=inst_verify,
        fetch_notes=notes,
        window_days=window_span,
    )
    save_institution_state(state, provider_id, prediction)
    if province_prices is not None:
        update_price_history(state, provider_id, province, today, province_prices)
    return prediction, province_prices
