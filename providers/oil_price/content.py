"""油价文案模板（N4a，纯函数，无 IO / 联网）。

输入既支持运行时对象（Prediction / ProvincePrices / ProvincePriceQuote），
也支持 meta 字典（Prediction.to_dict() / province_prices 序列化结构），便于
测试与 N4b 海报复用。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Sequence

from .params import (
    DEFAULT_PROVINCE,  # noqa: F401  # 兼容从 content 再导出默认省份
    FUEL_LABELS,
    FUELS,
    FULL_TANK_LITERS,
    LITER_COEFFICIENTS,
    POSTER_HISTORY_LIMIT,
)

# 海报 / 文案默认文案（Pillow 海报、HTML 海报、provider 数据构造共用一份）
DEFAULT_FORECAST_TEXT = "当前非调价窗口期，暂无调价预测"
FORECAST_OFF_TEXT = "未开启预测展示"
EMPTY_ROWS_TEXT = "暂无油价数据"
DEFAULT_COUNTDOWN_TEXT = "下次调价窗口待定"

TIER_LABELS: dict[str, str] = {
    "official": "官方公告",
    "range": "区间预测",
    "direction": "方向预测",
    "countdown": "仅倒计时",
}


# ======================== 通用取值辅助 ========================


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def coerce_date(value: Any) -> date | None:
    """把 date / datetime / ISO 字符串统一成 date；无效返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def normalize_history_series(
    history: Any, limit: int = POSTER_HISTORY_LIMIT
) -> list[tuple[str, float]]:
    """解析海报 data['history']（[{'date','price'}]）为 [(date_text, price)]。

    保留原顺序，跳过非法价格；limit > 0 时只取最后 limit 个点。
    """
    items = history if isinstance(history, (list, tuple)) else []
    points: list[tuple[str, float]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        price = item.get("price")
        if price is None or isinstance(price, bool):
            continue
        try:
            value = float(price)
        except (TypeError, ValueError):
            continue
        date_text = str(item.get("date") or "").strip()
        points.append((date_text, value))
    if limit and limit > 0:
        points = points[-limit:]
    return points


def history_prices(
    history: Any, fuel: str | None = None, *, month: str = ""
) -> list[tuple[date, float]]:
    """统一解析 state 中 history:<province> 记录为按日期升序的 [(date, price)]。

    - 记录形如 {"date": "YYYY-MM-DD", "fuels": {fuel: {"price": x}}}；
      fuel 为 None 时读取顶层 {"date", "price"} 形态；
    - 非法日期 / 非字典记录 / 缺失或非数值价格一律跳过，同日重复取最后一条；
    - month 非空时仅保留 YYYY-MM 前缀匹配的日期。
    """
    records = history if isinstance(history, (list, tuple)) else []
    prefix = str(month or "").strip()
    by_day: dict[date, float] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        day = coerce_date(record.get("date"))
        if day is None:
            continue
        if prefix and not day.isoformat().startswith(prefix):
            continue
        raw: Any = None
        if fuel is None:
            raw = record.get("price")
        else:
            fuels = record.get("fuels")
            if isinstance(fuels, dict):
                node = fuels.get(str(fuel))
                if isinstance(node, dict):
                    raw = node.get("price")
                else:
                    attr = getattr(node, "price", None)
                    raw = attr if attr is not None else node
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        by_day[day] = value
    return sorted(by_day.items(), key=lambda item: item[0])


def normalize_countdown(data: Any) -> tuple[str, str, str | None]:
    """规范化 data['countdown'] 为 (text_main, text_sub, days_text|None)。

    Pillow 海报与 HTML 海报共用同一口径；缺失主文案回退「下次调价窗口待定」。
    """
    countdown = (
        data.get("countdown")
        if isinstance(data, dict) and isinstance(data.get("countdown"), dict)
        else None
    )
    cd_main = str((countdown or {}).get("text_main") or "").strip()
    cd_sub = str((countdown or {}).get("text_sub") or "").strip()
    raw_days = (countdown or {}).get("days")
    cd_days: str | None = None
    if raw_days is not None and not isinstance(raw_days, bool):
        if isinstance(raw_days, (int, float)):
            cd_days = str(int(raw_days))
        else:
            text_days = str(raw_days).strip()
            if text_days:
                cd_days = text_days
    if not cd_main:
        cd_main = DEFAULT_COUNTDOWN_TEXT
        cd_days = None
        cd_sub = ""
    if cd_days is None:
        cd_sub = cd_sub if cd_main != DEFAULT_COUNTDOWN_TEXT else ""
    return cd_main, cd_sub, cd_days


def _fmt_num(value: float) -> str:
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _direction_arrow(direction: Any) -> str:
    return {"up": "↑涨", "down": "↓降"}.get(str(direction or ""), "")


def _direction_word(direction: Any) -> str:
    return {"up": "上调", "down": "下调", "flat": "搁浅"}.get(str(direction or ""), "调整")


def _fuel_price(province_prices: Any, fuel: str) -> float | None:
    if province_prices is None:
        return None
    if isinstance(province_prices, dict):
        fuels = province_prices.get("fuels")
        if fuels is None and all(isinstance(v, dict) for v in province_prices.values()):
            fuels = province_prices
    else:
        fuels = getattr(province_prices, "fuels", None)
    if not isinstance(fuels, dict):
        return None
    node = fuels.get(fuel)
    if node is None:
        return None
    raw = node.get("price") if isinstance(node, dict) else getattr(node, "price", None)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _available_fuels(province_prices: Any) -> list[str]:
    if province_prices is None:
        return []
    if isinstance(province_prices, dict):
        fuels = province_prices.get("fuels")
    else:
        fuels = getattr(province_prices, "fuels", None)
    if not isinstance(fuels, dict):
        return []
    return [str(item) for item in fuels.keys() if str(item)]


def _resolve_window_date(prediction: Any, province_prices: Any) -> date | None:
    raw = _field(prediction, "window_date", None)
    resolved = coerce_date(raw)
    if resolved is not None:
        return resolved
    if province_prices is None:
        return None
    if isinstance(province_prices, dict):
        resolved = coerce_date(province_prices.get("window_date"))
        if resolved is not None:
            return resolved
        next_change = province_prices.get("next_change_time")
        if next_change:
            from .sources import parse_next_change_window

            return parse_next_change_window(str(next_change))
        return None
    window_fn = getattr(province_prices, "window_date", None)
    if callable(window_fn):
        try:
            return coerce_date(window_fn())
        except Exception:
            return None
    return coerce_date(getattr(province_prices, "window_date", None))


def _window_today_line(window_date: date) -> str:
    """调价窗口当天（days == 0）的统一文案，供正文与 /调价窗口 复用。"""
    return f"📅 今天 24 时调价（{window_date.month} 月 {window_date.day} 日）"


def _window_line(window_date: date | None, today: date) -> str:
    if window_date is None:
        return ""
    days = (window_date - today).days
    if days < 0:
        return ""
    if days == 0:
        return _window_today_line(window_date)
    return (
        f"📅 距下次调价窗口（{window_date.month} 月 {window_date.day} 日 24 时）"
        f"还有 {days} 天"
    )


# ======================== 预测后缀与摘要行 ========================


def _fuel_forecast_suffix(fuel: str, prediction: Any) -> str:
    tier = str(_field(prediction, "tier", "") or "")
    direction = _field(prediction, "direction", None)
    if tier in ("", "countdown") or direction is None:
        return ""
    if direction == "flat":
        if tier == "official":
            return "（公告搁浅）"
        return "（预计搁浅）"
    arrow = _direction_arrow(direction)
    if not arrow:
        return ""
    prefix = "公告" if tier == "official" else "预测"
    per_ton_min = _field(prediction, "per_ton_min", None)
    per_ton_max = _field(prediction, "per_ton_max", None)
    if (
        tier in ("range", "official")
        and per_ton_min is not None
        and per_ton_max is not None
        and float(per_ton_min) != float(per_ton_max)
    ):
        coefficient = LITER_COEFFICIENTS.get(fuel)
        if coefficient is not None:
            low, high = sorted(
                (
                    abs(float(per_ton_min)) * coefficient,
                    abs(float(per_ton_max)) * coefficient,
                )
            )
            return f"（{prefix} {arrow}约 {low:.2f}~{high:.2f}）"
    if tier in ("range", "official"):
        per_liter = _field(prediction, "per_liter", {}) or {}
        value = per_liter.get(fuel) if isinstance(per_liter, dict) else None
        if value is not None:
            try:
                return f"（{prefix} {arrow}约 {abs(float(value)):.2f}）"
            except (TypeError, ValueError):
                pass
    return f"（{prefix} {arrow}）"


def _effective_date(prediction: Any) -> date | None:
    window_date = coerce_date(_field(prediction, "window_date", None))
    if window_date is None:
        return None
    return window_date + timedelta(days=1)


def _forecast_summary_line(prediction: Any) -> str:
    tier = str(_field(prediction, "tier", "") or "")
    direction = _field(prediction, "direction", None)
    if tier in ("", "countdown") or direction is None:
        return ""
    if tier == "official":
        effective = _effective_date(prediction)
        if direction == "flat":
            action = "本次不调整"
        else:
            word = "下调" if direction == "down" else "上调"
            per_ton = _field(prediction, "per_ton", None)
            amount = _fmt_num(abs(float(per_ton))) if per_ton is not None else "待定"
            action = f"每吨{word} {amount} 元"
        if effective is not None:
            action += f"（{effective.month}月{effective.day}日生效）"
        return f"⚡ 官方公告：{action}"
    if direction == "flat":
        return "⚡ 预计搁浅，以发改委公告为准"
    word = "下调" if direction == "down" else "上调"
    if tier != "range":
        return f"⚡ 预计{word}，幅度待定，以发改委公告为准"
    per_ton_min = _field(prediction, "per_ton_min", None)
    per_ton_max = _field(prediction, "per_ton_max", None)
    if (
        per_ton_min is not None
        and per_ton_max is not None
        and float(per_ton_min) != float(per_ton_max)
    ):
        low, high = sorted((abs(float(per_ton_min)), abs(float(per_ton_max))))
        return f"⚡ 预计每吨{word}约 {_fmt_num(low)}–{_fmt_num(high)} 元，以发改委公告为准"
    per_ton = _field(prediction, "per_ton", None)
    if per_ton is not None:
        return f"⚡ 预计每吨{word}约 {_fmt_num(abs(float(per_ton)))} 元，以发改委公告为准"
    return f"⚡ 预计{word}，幅度待定，以发改委公告为准"


# ======================== 加油建议 ========================


def _fmt_yuan(value: float) -> str:
    text = f"{float(value):.1f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _fmt_window_text(prediction: Any, fallback: str = "") -> str:
    window_date = coerce_date(_field(prediction, "window_date", None))
    if window_date is not None:
        return f"{window_date.month}月{window_date.day}日24时"
    fallback_text = str(fallback or "").strip()
    return fallback_text or "调价窗口"


def build_fuel_advice(
    prediction: Any,
    *,
    fuels: Sequence[str] | None = None,
    labels: dict[str, str] | None = None,
    fallback_window_text: str = "",
) -> dict[str, Any] | None:
    """根据预测生成结构化「加油建议」；无预测信息或窗口外返回 None。"""
    tier = str(_field(prediction, "tier", "") or "")
    direction = _field(prediction, "direction", None)
    if tier in ("", "countdown") or direction is None:
        return None
    in_window = bool(_field(prediction, "in_window", False))
    if not (in_window or tier == "official"):
        return None
    direction_text = str(direction)
    flavor = direction_text if direction_text in ("down", "up", "flat") else None
    if tier == "official":
        kind = "official"
        flavor = flavor or "flat"
    else:
        if flavor is None:
            return None
        kind = flavor
    window = _fmt_window_text(prediction, fallback_window_text)
    effective = _effective_date(prediction)
    effective_text = (
        f"{effective.month}月{effective.day}日" if effective is not None else ""
    )
    if kind == "down":
        headline = "非急需，等调价后再加"
        body = (
            f"若剩余里程充足，可等 {window} 调价窗口落地后再加；"
            "油表偏低则就近适量补油，不必集中囤油。"
        )
        tags = ["能等则等", "见底少加", "不盲目囤油"]
        hint = f"{window}后关注挂牌价"
    elif kind == "up":
        headline = "建议提前加油更划算"
        body = f"若近期有用车需求，可在 {window} 调价前加油；油量充足则不必盲目囤油。"
        tags = ["提前加更划算", "按需补油", "不必囤油"]
        hint = f"{window}前加更划算"
    elif kind == "flat":
        headline = "预计搁浅，按需加油即可"
        body = "本轮预计不调整，无需特意赶在窗口前后加油，按日常需求加油即可。"
        tags = ["按需加油", "不必赶点", "无需囤油"]
        hint = "按需加油即可"
    else:  # official
        effective_prefix = (
            f"调价已生效（{effective_text}）" if effective_text else "调价已生效"
        )
        if flavor == "down":
            headline = "官方已下调，当前加油更划算"
            body = f"{effective_prefix}，当前加油更划算，按需加满即可。"
            tags = ["已下调", "当前更划算", "按需加满"]
            hint = "当前加油更划算"
        elif flavor == "up":
            headline = "官方已上调，已生效，按需加油即可"
            body = f"{effective_prefix}，已上调，按日常需求加油即可，无需囤油。"
            tags = ["已上调", "按需加油", "无需囤油"]
            hint = "已生效，按需加油即可"
        else:
            headline = "官方公告：本次不调整，按需加油即可"
            body = f"{effective_prefix}，本次不调整，按日常需求加油即可。"
            tags = ["本次不调整", "按需加油", "无需囤油"]
            hint = "按需加油即可"

    custom_labels = labels if isinstance(labels, dict) else {}
    fuel_order = [
        str(item)
        for item in (fuels if fuels is not None else list(FUEL_LABELS.keys()))
        if str(item)
    ] or ["92", "95", "98", "0"]
    raw_per_liter = _field(prediction, "per_liter", None)
    per_liter = (
        raw_per_liter
        if tier in ("range", "official") and isinstance(raw_per_liter, dict)
        else {}
    )
    savings: list[dict[str, str]] = []
    amounts: list[float] = []
    for fuel in fuel_order:
        if fuel not in per_liter:
            continue
        try:
            delta = abs(float(per_liter[fuel]))
        except (TypeError, ValueError):
            continue
        amount = round(delta * FULL_TANK_LITERS, 1)
        label = str(custom_labels.get(fuel) or FUEL_LABELS.get(fuel) or f"{fuel} 号汽油")
        short = label.replace(" ", "")
        if short.endswith("汽油"):
            short = short[:-2]
        savings.append(
            {
                "fuel": fuel,
                "label": label,
                "text": f"{short}约省 {_fmt_yuan(amount)} 元/箱",
            }
        )
        amounts.append(amount)
    saving_summary = ""
    if amounts:
        low = _fmt_yuan(min(amounts))
        high = _fmt_yuan(max(amounts))
        if low == high:
            saving_summary = f"按 50 升油箱估算，加满一箱约省 {low} 元"
        else:
            saving_summary = f"按 50 升油箱估算，加满一箱约省 {low}–{high} 元"
    return {
        "kind": kind,
        "headline": headline,
        "body": body,
        "tags": tags,
        "hint": hint,
        "savings": savings,
        "saving_summary": saving_summary,
        "window": window,
    }


def _saving_brief_text(summary: str) -> str:
    brief = str(summary or "").strip()
    if not brief:
        return ""
    if brief.startswith("按 50 升油箱估算，"):
        brief = "50升油箱" + brief[len("按 50 升油箱估算，") :]
        brief = brief.replace("加满一箱", "加满")
    return brief


def _fuel_advice_text_line(prediction: Any) -> str:
    advice = build_fuel_advice(prediction)
    if not advice:
        return ""
    kind = str(advice.get("kind") or "")
    window = str(advice.get("window") or "调价窗口")
    has_window = window != "调价窗口"
    direction = str(_field(prediction, "direction", "") or "")
    if kind == "down":
        core = (
            f"非急需，等 {window} 调价后再加，油表偏低先适量补油"
            if has_window
            else "非急需，等调价后再加，油表偏低先适量补油"
        )
    elif kind == "up":
        core = (
            f"建议提前加油更划算，可在 {window} 调价前加油"
            if has_window
            else "建议提前加油更划算，可在调价前加油"
        )
    elif kind == "flat":
        core = "预计搁浅，按需加油即可"
    else:
        core = str(advice.get("headline") or "")
    if kind == "down" or (kind == "official" and direction == "down"):
        brief = _saving_brief_text(str(advice.get("saving_summary") or ""))
        if brief:
            core = f"{core}；{brief}"
    if not core:
        return ""
    return f"⛽ 加油建议：{core}"


# ======================== 常规播报 ========================


def format_regular_text(
    *,
    province: str,
    today: Any,
    fuels: Sequence[str] | None = None,
    province_prices: Any = None,
    prediction: Any = None,
    show_forecast: bool = True,
    in_window: bool | None = None,
) -> str:
    """常规油价播报：窗口期外只报价格与倒计时，窗口期内附带预测后缀与摘要行。

    官方公告档（tier == "official"）在生效当天 window_date 已过去
    （in_window=False、days_to_window=-1），仍需要展示官方后缀与公告摘要行。
    """
    today_date = coerce_date(today) or date.today()
    fuel_list = [str(fuel) for fuel in (fuels or []) if str(fuel)] or ["92"]
    if in_window is None:
        in_window_flag = bool(_field(prediction, "in_window", False))
    else:
        in_window_flag = bool(in_window)
    prediction_tier = str(_field(prediction, "tier", "") or "")
    forecast_visible = (
        bool(show_forecast)
        and prediction is not None
        and (in_window_flag or prediction_tier == "official")
    )
    lines = [f"🛢️ {province}油价（{today_date.month:02d}-{today_date.day:02d}）"]
    price_lines: list[str] = []
    for fuel in fuel_list:
        price = _fuel_price(province_prices, fuel)
        if price is None:
            continue
        label = FUEL_LABELS.get(fuel, f"{fuel} 号汽油")
        line = f"{label}：{price:.2f} 元/升"
        if forecast_visible:
            line += _fuel_forecast_suffix(fuel, prediction)
        price_lines.append(line)
    if price_lines:
        lines.extend(price_lines)
    else:
        lines.append(EMPTY_ROWS_TEXT)
    if forecast_visible:
        summary = _forecast_summary_line(prediction)
        if summary:
            lines.append(summary)
    advice_line = _fuel_advice_text_line(prediction) if forecast_visible else ""
    if not advice_line:
        advice_line = "⛽ 加油建议：按需加油即可"
    lines.append(advice_line)
    window_line = _window_line(
        _resolve_window_date(prediction, province_prices), today_date
    )
    if window_line:
        lines.append(window_line)
    return "\n".join(lines)


# ======================== 调价公告（事件） ========================


def _official_adjust_phrase(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "不调整"
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "不调整"
    if amount > 0:
        word = "上调"
    elif amount < 0:
        word = "下调"
    else:
        return "不调整"
    return f"{word} {_fmt_num(abs(amount))} 元"


def format_official_text(
    *,
    effective_date: Any,
    gas_per_ton: Any = None,
    diesel_per_ton: Any = None,
    province: str = "",
    province_prices: Any = None,
    fuels: Sequence[str] | None = None,
    today: Any = None,
) -> str:
    """发改委调价公告事件文案（官方落地）：正式调价 + 当前油价（有价格时附带）。"""
    effective = coerce_date(effective_date)
    if effective is None:
        date_text = ""
    else:
        date_text = f"{effective.month}月{effective.day}日"
    gas = _official_adjust_phrase(gas_per_ton)
    diesel = _official_adjust_phrase(diesel_per_ton)
    lines = [
        "📢 油价调整公告",
        f"自 {date_text} 零时起，汽油每吨{gas}，柴油每吨{diesel}。",
    ]
    if province and province_prices is not None:
        today_date = coerce_date(today) or date.today()
        fuel_list = [str(fuel) for fuel in (fuels or []) if str(fuel)] or [
            "92",
            "95",
            "98",
            "0",
        ]
        price_lines: list[str] = []
        for fuel in fuel_list:
            price = _fuel_price(province_prices, fuel)
            if price is None:
                continue
            label = FUEL_LABELS.get(fuel, f"{fuel} 号汽油")
            price_lines.append(f"{label}：{price:.2f} 元/升")
        if price_lines:
            lines.append(f"🛢️ {province}油价（{today_date.month:02d}-{today_date.day:02d}）")
            lines.extend(price_lines)
    lines.append("以国家发改委公告为准。")
    return "\n".join(lines)


# ======================== 月度走势文本兜底 ========================


def monthly_summary(
    history: Any, year_month: str, fuel: str = "92"
) -> dict[str, Any] | None:
    """从 history 记录中提取某月某油号的首末/最高/最低价；无数据返回 None。"""
    prefix = str(year_month or "")
    if not prefix:
        return None
    points = [
        (day.isoformat(), price)
        for day, price in history_prices(history, fuel, month=prefix)
    ]
    if not points:
        return None
    prices = [price for _, price in points]
    start = round(prices[0], 2)
    end = round(prices[-1], 2)
    diff = round(end - start, 2)
    return {
        "year_month": prefix,
        "fuel": str(fuel),
        "max": round(max(prices), 2),
        "min": round(min(prices), 2),
        "start": start,
        "end": end,
        "diff": diff,
        "direction": "涨" if diff >= 0 else "跌",
        "count": len(points),
    }


def format_monthly_fallback_text(
    history: Any,
    province: str,
    year_month: str,
    fuel: str = "92",
) -> str:
    """月度走势纯文本兜底；无历史数据返回固定提示。"""
    summary = monthly_summary(history, year_month, fuel=fuel)
    if summary is None:
        return "暂无历史价格数据"
    movement = "涨" if summary["direction"] == "涨" else "跌"
    return (
        f"{province}油价月度走势（{year_month}）\n"
        f"最高 {summary['max']:.2f} 元/升｜最低 {summary['min']:.2f} 元/升｜"
        f"月初 {summary['start']:.2f} → 月末 {summary['end']:.2f}"
        f"（{movement} {abs(summary['diff']):.2f}）"
    )


# ======================== 指令回答 ========================


def build_price_query_text(
    *,
    province: str,
    today: Any,
    province_prices: Any = None,
    prediction: Any = None,
    fuels: Sequence[str] | None = None,
    show_forecast: bool = True,
) -> str:
    """/油价 回答：列出该省各油号价格 + 下次调价窗口与预测后缀（复用常规播报）。"""
    today_date = coerce_date(today) or date.today()
    if fuels:
        selected = [str(fuel) for fuel in fuels if str(fuel)]
    else:
        available = _available_fuels(province_prices)
        ordered = [fuel for fuel in FUELS if fuel in available]
        selected = ordered or ["92"]
    if province_prices is None:
        lines = [
            f"🛢️ {province}油价（{today_date.month:02d}-{today_date.day:02d}）",
            EMPTY_ROWS_TEXT,
        ]
        prediction_tier = str(_field(prediction, "tier", "") or "")
        advice_line = ""
        if show_forecast and (
            bool(_field(prediction, "in_window", False)) or prediction_tier == "official"
        ):
            summary = _forecast_summary_line(prediction)
            if summary:
                lines.append(summary)
            advice_line = _fuel_advice_text_line(prediction)
        if not advice_line:
            advice_line = "⛽ 加油建议：按需加油即可"
        lines.append(advice_line)
        window_line = _window_line(_resolve_window_date(prediction, None), today_date)
        if window_line:
            lines.append(window_line)
        return "\n".join(lines)
    return format_regular_text(
        province=province,
        today=today_date,
        fuels=selected,
        province_prices=province_prices,
        prediction=prediction,
        show_forecast=show_forecast,
        in_window=bool(_field(prediction, "in_window", False)),
    )


def build_window_query_text(prediction: Any, *, today: Any = None) -> str:
    """/调价窗口 回答：倒计时 + 当前档位 + 预测明细 + 来源说明 + 免责声明。"""
    today_date = coerce_date(today)
    window_date = _resolve_window_date(prediction, None)
    tier = str(_field(prediction, "tier", "") or "countdown")
    direction = _field(prediction, "direction", None)
    lines = ["⛽ 调价窗口"]
    if window_date is not None:
        days = None
        if today_date is not None:
            days = (window_date - today_date).days
        if days is None:
            days = _field(prediction, "days_to_window", None)
        if days is not None:
            try:
                days_int = int(days)
            except (TypeError, ValueError):
                days_int = -1
            if days_int == 0:
                lines.append(_window_today_line(window_date))
            elif days_int > 0:
                lines.append(
                    f"📅 距下次调价窗口（{window_date.month} 月 {window_date.day} 日 24 时）"
                    f"还有 {days_int} 天"
                )
    lines.append(f"当前档位：{TIER_LABELS.get(tier, tier)}")
    if tier == "official":
        effective = _effective_date(prediction)
        if direction == "flat":
            detail = "不调整"
        else:
            word = "下调" if direction == "down" else "上调"
            per_ton = _field(prediction, "per_ton", None)
            amount = _fmt_num(abs(float(per_ton))) if per_ton is not None else "待定"
            detail = f"每吨{word} {amount} 元"
        if effective is not None:
            detail += f"（{effective.month}月{effective.day}日生效）"
        lines.append(f"官方公告：{detail}")
    elif tier == "range":
        if direction == "flat":
            lines.append("预测：搁浅（不作调整）")
        elif direction in ("up", "down"):
            word = "下调" if direction == "down" else "上调"
            per_ton_min = _field(prediction, "per_ton_min", None)
            per_ton_max = _field(prediction, "per_ton_max", None)
            if (
                per_ton_min is not None
                and per_ton_max is not None
                and float(per_ton_min) != float(per_ton_max)
            ):
                low, high = sorted((abs(float(per_ton_min)), abs(float(per_ton_max))))
                lines.append(f"预测：每吨{word}约 {_fmt_num(low)}–{_fmt_num(high)} 元")
            else:
                per_ton = _field(prediction, "per_ton", None)
                if per_ton is not None:
                    lines.append(f"预测：每吨{word}约 {_fmt_num(abs(float(per_ton)))} 元")
                else:
                    lines.append(f"预测：{word}，幅度待定")
    elif tier == "direction":
        if direction == "flat":
            lines.append("预测：搁浅（不作调整）")
        elif direction in ("up", "down"):
            lines.append(f"预测：{_direction_word(direction)}，幅度待定")
    source_names: list[str] = []
    raw_sources = _field(prediction, "sources", None) or []
    if isinstance(raw_sources, (list, tuple)):
        for item in raw_sources:
            name = _field(item, "name", None)
            if name and str(name) not in source_names:
                source_names.append(str(name))
    if source_names:
        lines.append("来源：" + "、".join(source_names))
    else:
        lines.append("来源：暂无机构预测数据")
    lines.append("以发改委公告为准")
    return "\n".join(lines)


# ======================== content_key ========================


def _fuels_key(fuels: Sequence[str] | None) -> str:
    items = sorted({str(fuel) for fuel in (fuels or []) if str(fuel)})
    return "+".join(items)


def make_regular_key(
    date_text: str, province: str, fuels: Sequence[str] | None, forecast_on: bool
) -> str:
    flag = "1" if forecast_on else "0"
    return f"oil:regular:{date_text}:{province}:{_fuels_key(fuels)}:{flag}"


def make_forecast_key(date_text: str, province: str, fuels: Sequence[str] | None) -> str:
    return f"oil:forecast:{date_text}:{province}:{_fuels_key(fuels)}"


def make_official_key(window_date: Any) -> str:
    return f"oil:official:{window_date}"


def make_monthly_key(
    year_month: str, province: str, fuels: Sequence[str] | None = None
) -> str:
    return f"oil:monthly:{year_month}:{province}:{_fuels_key(fuels)}"
