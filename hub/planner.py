"""批次计划：到期订阅项 / 待重试投递查询 → 按 (provider_id, variant_key) 分组。

多选订阅项在调度期按「类型 × 省份」展开为多个单值变体（provider.expand_subscribe_params），
每个变体按 provider.variant_schedule 计算有效调度；投递日志按 variant_key 做变体级去重。
时间一律使用本地 naive datetime；落库字符串统一为 isoformat(timespec="seconds")。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any

from .models import Subscription, SubscriptionItem
from .permissions import is_blocked

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_SUB_PREFIX = "sub_"

_SUBSCRIPTION_COLUMNS = (
    "id",
    "target_kind",
    "identity",
    "umo",
    "scope",
    "display_name",
    "status",
    "created_by",
    "created_at",
    "updated_at",
)
_SUB_SELECT = ",\n".join(
    f"  s.{column} AS {_SUB_PREFIX}{column}" for column in _SUBSCRIPTION_COLUMNS
)

_DUE_SQL = f"""
SELECT
  i.*,
{_SUB_SELECT}
FROM subscription_items i
JOIN subscriptions s ON s.id = i.subscription_id
WHERE s.status = 'active'
  AND s.target_kind = 'umo'
  AND i.enabled = 1
  AND i.frequency IN ('daily', 'weekly')
  AND i.cancelled_at IS NULL
ORDER BY i.id
"""

_EVENT_SQL = f"""
SELECT
  i.*,
{_SUB_SELECT}
FROM subscription_items i
JOIN subscriptions s ON s.id = i.subscription_id
WHERE s.status = 'active'
  AND s.target_kind = 'umo'
  AND i.provider_id = ?
  AND i.enabled = 1
  AND i.cancelled_at IS NULL
ORDER BY i.id
"""

_RETRY_SQL = f"""
SELECT
  dl.id AS dl_id,
  dl.content_key AS dl_content_key,
  dl.attempts AS dl_attempts,
  dl.scheduled_date AS dl_scheduled_date,
  dl.variant_key AS dl_variant_key,
  i.*,
{_SUB_SELECT}
FROM delivery_log dl
JOIN subscription_items i ON i.id = dl.item_id
JOIN subscriptions s ON s.id = i.subscription_id
WHERE dl.status = 'failed'
  AND dl.next_retry_at IS NOT NULL
  AND dl.next_retry_at <= ?
  AND dl.attempts < ?
  AND s.status = 'active'
  AND s.target_kind = 'umo'
  AND i.enabled = 1
  AND i.cancelled_at IS NULL
ORDER BY dl.id
"""


@dataclass
class DueItem:
    item: SubscriptionItem
    subscription: Subscription
    scheduled_date: str
    scheduled_at: datetime
    variant: dict | None = None
    variant_key: str = ""
    variant_frequency: str = ""


@dataclass
class RetryItem:
    item: SubscriptionItem
    subscription: Subscription
    scheduled_date: str
    content_key: str
    attempts: int
    log_id: int
    variant_key: str = ""


@dataclass
class Plan:
    provider_id: str
    params_key: str
    items: list[DueItem] = field(default_factory=list)
    variant_key: str = ""


# ---------------------------------------------------------------------------
# 变体展开与有效调度（planner / scheduler / web 共用纯函数）
# ---------------------------------------------------------------------------


def variant_key(params: Any) -> str:
    """单值变体参数的稳定 JSON，用于 delivery_log.variant_key 与分组。"""
    data = params if isinstance(params, dict) else {}
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def expand_item_variants(provider: Any, params: Any) -> list[dict]:
    """把订阅项参数展开为单值变体列表。

    provider 提供可调用的 expand_subscribe_params 时调用它（如油价按类型 × 省份展开、
    official 去重）；否则原样返回 [dict(params)]，不改 demo 等普通内容源语义。
    """
    source = dict(params) if isinstance(params, dict) else {}
    if provider is not None:
        hook = getattr(provider, "expand_subscribe_params", None)
        if callable(hook):
            try:
                expanded = hook(source)
            except Exception:
                expanded = None
            if isinstance(expanded, list):
                variants = [dict(item) for item in expanded if isinstance(item, dict)]
                if variants:
                    return variants
    return [source]


def variant_effective_schedule(
    provider: Any,
    variant_params: dict,
    frequency: str,
    weekdays: Any,
    time_hhmm: str,
) -> tuple[str, list[int], str]:
    """按 provider.variant_schedule 计算变体的有效调度；失败回退原值。"""
    freq = str(frequency or "daily")
    days = list(weekdays or []) if freq == "weekly" else []
    time_text = str(time_hhmm or "08:00")
    if provider is not None:
        hook = getattr(provider, "variant_schedule", None)
        if callable(hook):
            try:
                result = hook(variant_params, freq, days, time_text)
            except Exception:
                result = None
            if isinstance(result, (tuple, list)) and len(result) == 3:
                raw_freq, raw_days, raw_time = result
                if isinstance(raw_freq, str) and raw_freq.strip():
                    freq = raw_freq.strip().lower()
                if isinstance(raw_days, (list, tuple, set)):
                    try:
                        days = [int(day) for day in raw_days]
                    except (TypeError, ValueError):
                        pass
                elif raw_days in (None, ""):
                    days = []
                if isinstance(raw_time, str) and raw_time.strip():
                    time_text = raw_time.strip()
    if freq != "weekly":
        days = []
    return freq, days, time_text


def _provider_for(registry: Any, provider_id: str) -> Any:
    if registry is None:
        return None
    getter = getattr(registry, "get", None)
    if callable(getter):
        try:
            return getter(provider_id)
        except Exception:
            return None
    return None


def _delivered_today(
    db: Any, item_id: Any, scheduled_date: str, vkey: str
) -> bool:
    """变体级当日已投递判断；variant_key='' 兼容升级前旧行（视为已投递）。"""
    rows = db.query(
        "SELECT 1 FROM delivery_log WHERE item_id = ? AND scheduled_date = ? "
        "AND (variant_key = ? OR variant_key = '') LIMIT 1",
        (item_id, scheduled_date, vkey),
    )
    return bool(rows)


def parse_hhmm(text: Any) -> tuple[int, int] | None:
    """解析 "HH:MM"（小时允许 1-2 位）→ (时, 分)；非法返回 None。"""
    if not isinstance(text, str):
        return None
    matched = _HHMM_RE.match(text.strip())
    if not matched:
        return None
    return int(matched.group(1)), int(matched.group(2))


def _subscription_from_row(row: Any) -> Subscription:
    data = {
        key[len(_SUB_PREFIX) :]: row[key]
        for key in row.keys()
        if key.startswith(_SUB_PREFIX)
    }
    return Subscription.from_row(data)


def _variant_scheduled_today(
    now: datetime, frequency: str, weekdays: Any, time_hhmm: str
) -> bool:
    """变体按正常规则是否排期在今天（daily 恒为是；weekly 看周几）。"""
    if parse_hhmm(time_hhmm) is None:
        return False
    if frequency == "daily":
        return True
    if frequency == "weekly":
        days = list(weekdays or [])
        return not days or now.isoweekday() in days
    return False


def due_items(
    db: Any, now: datetime, prefs: Any, registry: Any = None
) -> list[DueItem]:
    """查询当前 tick 到期且当日尚未投递的变体（按 item.id 升序、变体展开顺序）。"""
    catch_up_minutes = int(getattr(prefs, "catch_up_minutes", 0) or 0)
    catch_up_seconds = max(catch_up_minutes, 0) * 60
    today = now.date()
    scheduled_date = today.isoformat()
    weekday = now.isoweekday()
    due: list[DueItem] = []
    for row in db.query(_DUE_SQL):
        item = SubscriptionItem.from_row(row)
        if item.id is None:
            continue
        subscription = _subscription_from_row(row)
        if is_blocked(subscription.umo or "", prefs):
            continue
        provider = _provider_for(registry, item.provider_id)
        for variant in expand_item_variants(provider, item.params):
            vkey = variant_key(variant)
            eff_freq, eff_days, eff_time = variant_effective_schedule(
                provider,
                variant,
                item.frequency,
                item.weekdays,
                item.time_hhmm,
            )
            if eff_freq not in ("daily", "weekly"):
                # event 有效频率的变体由事件通道处理
                continue
            if eff_freq == "weekly":
                days = eff_days or []
                if days and weekday not in days:
                    continue
            parsed = parse_hhmm(eff_time)
            if parsed is None:
                continue
            scheduled_at = datetime.combine(today, time(parsed[0], parsed[1]))
            elapsed = (now - scheduled_at).total_seconds()
            if elapsed < 0 or elapsed > catch_up_seconds:
                continue
            if _delivered_today(db, item.id, scheduled_date, vkey):
                continue
            due.append(
                DueItem(
                    item=item,
                    subscription=subscription,
                    scheduled_date=scheduled_date,
                    scheduled_at=scheduled_at,
                    variant=variant,
                    variant_key=vkey,
                    variant_frequency=eff_freq,
                )
            )
    return due


def force_candidates(
    db: Any,
    now: datetime,
    prefs: Any,
    provider_ids: set[str] | None = None,
    registry: Any = None,
) -> list[DueItem]:
    """查询可被 provider.force_due 强制触发的活跃订阅项变体。

    仅返回当天按正常规则不到期、且该变体当日尚无投递记录的候选变体
    （例如窗口期内非当天周几的 weekly 项）。仅考虑有效调度为 daily/weekly 的变体。
    """
    catch_up_minutes = int(getattr(prefs, "catch_up_minutes", 0) or 0)
    catch_up_seconds = max(catch_up_minutes, 0) * 60
    today = now.date()
    scheduled_date = today.isoformat()
    out: list[DueItem] = []
    for row in db.query(_DUE_SQL):
        item = SubscriptionItem.from_row(row)
        if item.id is None:
            continue
        if provider_ids is not None and item.provider_id not in provider_ids:
            continue
        subscription = _subscription_from_row(row)
        if is_blocked(subscription.umo or "", prefs):
            continue
        if item.frequency not in ("daily", "weekly"):
            continue
        provider = _provider_for(registry, item.provider_id)
        for variant in expand_item_variants(provider, item.params):
            vkey = variant_key(variant)
            eff_freq, eff_days, eff_time = variant_effective_schedule(
                provider,
                variant,
                item.frequency,
                item.weekdays,
                item.time_hhmm,
            )
            if eff_freq not in ("daily", "weekly"):
                continue
            if _variant_scheduled_today(now, eff_freq, eff_days, eff_time):
                continue
            parsed = parse_hhmm(eff_time)
            if parsed is None:
                continue
            scheduled_at = datetime.combine(today, time(parsed[0], parsed[1]))
            elapsed = (now - scheduled_at).total_seconds()
            if elapsed < 0 or elapsed > catch_up_seconds:
                continue
            if _delivered_today(db, item.id, scheduled_date, vkey):
                continue
            out.append(
                DueItem(
                    item=item,
                    subscription=subscription,
                    scheduled_date=scheduled_date,
                    scheduled_at=scheduled_at,
                    variant=variant,
                    variant_key=vkey,
                    variant_frequency=eff_freq,
                )
            )
    return out


def retry_items(db: Any, now: datetime, prefs: Any) -> list[RetryItem]:
    """查询到达重试时间且未超过重试上限的失败投递行。"""
    retry_max = int(getattr(prefs, "retry_max", 0) or 0)
    if retry_max <= 0:
        return []
    now_text = now.isoformat(timespec="seconds")
    out: list[RetryItem] = []
    for row in db.query(_RETRY_SQL, (now_text, retry_max)):
        item = SubscriptionItem.from_row(row)
        if item.id is None:
            continue
        subscription = _subscription_from_row(row)
        if is_blocked(subscription.umo or "", prefs):
            continue
        out.append(
            RetryItem(
                item=item,
                subscription=subscription,
                scheduled_date=row["dl_scheduled_date"],
                content_key=row["dl_content_key"],
                attempts=int(row["dl_attempts"] or 0),
                log_id=int(row["dl_id"]),
                variant_key=str(row["dl_variant_key"] or ""),
            )
        )
    return out


def event_items(
    db: Any,
    provider_id: str,
    now: datetime,
    prefs: Any,
    registry: Any = None,
) -> list[DueItem]:
    """查询指定内容源下存在 event 有效频率变体的订阅项变体。

    不再仅限基础频率为 event 的订阅项：多选订阅项（如油价含调价公告）按变体展开后，
    有效频率为 event 的变体返回一条 DueItem。
    """
    scheduled_date = now.date().isoformat()
    out: list[DueItem] = []
    for row in db.query(_EVENT_SQL, (provider_id,)):
        item = SubscriptionItem.from_row(row)
        if item.id is None:
            continue
        subscription = _subscription_from_row(row)
        if is_blocked(subscription.umo or "", prefs):
            continue
        provider = _provider_for(registry, item.provider_id)
        seen: set[str] = set()
        for variant in expand_item_variants(provider, item.params):
            eff_freq, _eff_days, _eff_time = variant_effective_schedule(
                provider,
                variant,
                item.frequency,
                item.weekdays,
                item.time_hhmm,
            )
            if eff_freq != "event":
                continue
            vkey = variant_key(variant)
            if vkey in seen:
                continue
            seen.add(vkey)
            out.append(
                DueItem(
                    item=item,
                    subscription=subscription,
                    scheduled_date=scheduled_date,
                    scheduled_at=now,
                    variant=variant,
                    variant_key=vkey,
                    variant_frequency=eff_freq,
                )
            )
    return out


def build_plans(items: list[DueItem]) -> list[Plan]:
    """按 (provider_id, variant_key) 分组，保持首次出现顺序。"""
    plans: list[Plan] = []
    by_key: dict[tuple[str, str], Plan] = {}
    for due in items:
        group_key = due.variant_key or due.item.params_key
        key = (due.item.provider_id, group_key)
        plan = by_key.get(key)
        if plan is None:
            plan = Plan(
                provider_id=due.item.provider_id,
                params_key=due.item.params_key,
                variant_key=group_key,
                items=[],
            )
            by_key[key] = plan
            plans.append(plan)
        plan.items.append(due)
    return plans
