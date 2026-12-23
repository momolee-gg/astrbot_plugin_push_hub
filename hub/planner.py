"""批次计划：到期订阅项 / 待重试投递查询 → 按 (provider_id, variant_key) 分组。

多选订阅项在调度期按「类型 × 省份」展开为多个单值变体（provider.expand_subscribe_params），
每个变体按 provider.variant_schedule 计算有效调度；投递日志按 (item_id, variant_key,
排期日期) 判重（见 _delivered_today，另兼容升级前 variant_key='' 旧行）。v6 起
delivery_log 唯一键含 variant_key，同日不同变体各自落库。

时间门槛：到期与强制触发的候选都要求 now 处于 [计划时刻, 补投截止时间] 内；
补投截止时间 = catch_up_deadline(计划时刻, prefs)（静默区间不消耗补投窗口）。
时间一律使用本地 naive datetime；落库字符串统一为 isoformat(timespec="seconds")。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from .config import quiet_interval_end
from .models import Subscription, SubscriptionItem
from .permissions import is_blocked

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_SUB_PREFIX = "sub_"
# 参与常规排期（到期 / 强制触发 / 事件通道分流）的频率集合；_DUE_SQL 的过滤集合与之同源
_SCHEDULED_FREQUENCIES = ("daily", "weekly")
_FREQ_SQL_LIST = ", ".join(f"'{freq}'" for freq in _SCHEDULED_FREQUENCIES)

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
  AND i.frequency IN ({_FREQ_SQL_LIST})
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


def provider_for(registry: Any, provider_id: str) -> Any:
    """从 registry 安全取内容源（缺失 / 抛异常返回 None）；planner / insights 共用。"""
    if registry is None:
        return None
    getter = getattr(registry, "get", None)
    if callable(getter):
        try:
            return getter(provider_id)
        except Exception:
            return None
    return None


# 兼容旧内部名称
_provider_for = provider_for


def parse_variant_params(raw: Any) -> dict | None:
    """解析 delivery_log.variant_key（JSON 对象）；非字符串 / 非法 / 非对象返回 None。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _delivered_today(db: Any, item_id: Any, scheduled_date: str, vkey: str) -> bool:
    """变体级当日已投递判断（变体精确匹配 或 旧行 variant_key='' 存在）。

    `OR variant_key = ''` 是迁移 v5 之前旧行的兼容分支：旧行没有变体维度，按「该订阅项
    当日已投递」处理（保留行为，避免升级当日重复投递）。v6 起唯一键含 variant_key，
    调度写入的新行一律带非空 variant_key（JSON 串，至少为 '{}'），因此该分支只匹配旧行，
    不会把同 item/date 的不同新变体误判为已投递。
    """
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


def catch_up_deadline(scheduled_at: datetime, prefs: Any) -> datetime:
    """补投截止时间 = max(计划时刻, 计划时刻所在静默区间的结束时刻) + catch_up_minutes。"""
    catch_up_minutes = int(getattr(prefs, "catch_up_minutes", 0) or 0)
    catch_up_seconds = max(catch_up_minutes, 0) * 60
    base = scheduled_at
    quiet_end = quiet_interval_end(getattr(prefs, "quiet_hours", ""), scheduled_at)
    if quiet_end is not None and quiet_end > base:
        base = quiet_end
    return base + timedelta(seconds=catch_up_seconds)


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


_LOOKBACK_DAYS = 1


def _due_schedule_candidates(
    now: datetime, prefs: Any, frequency: str, weekdays: Any, time_hhmm: str
) -> list[tuple[date, datetime]]:
    """列出本次 tick 到期的 (排期归属日期, 计划时刻)。

    候选日期为「昨天 + 今天」：
    - 今天：沿用既有窗口判定（计划时刻 <= now <= 补投截止时间）；
    - 昨天：仅当补投截止时间仍晚于 now 时回溯（只回溯 1 天，不跨多天）。
    weekly 按候选日期自身的周几判定；非法时刻或非 daily/weekly 返回空。
    """
    parsed = parse_hhmm(time_hhmm)
    if parsed is None or frequency not in ("daily", "weekly"):
        return []
    today = now.date()
    out: list[tuple[date, datetime]] = []
    for day in (today - timedelta(days=_LOOKBACK_DAYS), today):
        if frequency == "weekly":
            days = list(weekdays or [])
            if days and day.isoweekday() not in days:
                continue
        scheduled_at = datetime.combine(day, time(parsed[0], parsed[1]))
        if now < scheduled_at:
            continue
        deadline = catch_up_deadline(scheduled_at, prefs)
        if day == today:
            if now > deadline:
                continue
        elif now >= deadline:
            continue
        out.append((day, scheduled_at))
    return out


# 公共辅助：到期查询（due_items）与强制触发查询（force_candidates）共用
# 「行级主体过滤 → 变体展开与有效调度 → 时间门槛 → 已投递判定」流程。


def _row_subject(
    row: Any, prefs: Any, registry: Any
) -> tuple[SubscriptionItem, Subscription, Any] | None:
    """到期 / 强制触发 / 事件查询共用的行级过滤：订阅项有效、会话未拉黑。

    返回 (订阅项, 订阅主体, 内容源)；订阅项 id 缺失或会话命中黑名单返回 None。
    """
    item = SubscriptionItem.from_row(row)
    if item.id is None:
        return None
    subscription = _subscription_from_row(row)
    if is_blocked(subscription.umo or "", prefs):
        return None
    return item, subscription, provider_for(registry, item.provider_id)


def _item_variants(
    provider: Any, item: SubscriptionItem
) -> Iterator[tuple[dict, str, str, list[int], str]]:
    """展开订阅项变体并计算有效调度，产出 (variant, variant_key, 频率, 周几, 时刻)。"""
    for variant in expand_item_variants(provider, item.params):
        vkey = variant_key(variant)
        eff_freq, eff_days, eff_time = variant_effective_schedule(
            provider,
            variant,
            item.frequency,
            item.weekdays,
            item.time_hhmm,
        )
        yield variant, vkey, eff_freq, eff_days, eff_time


def _force_due_time(
    now: datetime,
    prefs: Any,
    frequency: str,
    weekdays: Any,
    time_hhmm: str,
) -> datetime | None:
    """强制触发的时间门槛（行为与重构前一致）。

    变体按正常规则当日不到期（_variant_scheduled_today 为 False），且 now 处于
    [计划时刻, 补投截止时间] 内时返回当日计划时刻，否则返回 None。
    """
    if _variant_scheduled_today(now, frequency, weekdays, time_hhmm):
        return None
    parsed = parse_hhmm(time_hhmm)
    if parsed is None:
        return None
    scheduled_at = datetime.combine(now.date(), time(parsed[0], parsed[1]))
    if now < scheduled_at or now > catch_up_deadline(scheduled_at, prefs):
        return None
    return scheduled_at


def due_items(db: Any, now: datetime, prefs: Any, registry: Any = None) -> list[DueItem]:
    """查询当前 tick 到期且对应排期日尚未投递的变体。

    候选日期含昨天的跨零点补投回溯（仅 1 天）；按 item.id 升序、变体展开顺序、
    排期日期先后返回。时间门槛：见 _due_schedule_candidates（now 须处于
    [计划时刻, 补投截止时间]）。v6 起幂等键为 (item_id, content_key, scheduled_date,
    variant_key)，scheduled_date 取该次排期所属日期；已投递判定按
    (item_id, variant_key, 排期日期)。
    """
    due: list[DueItem] = []
    for row in db.query(_DUE_SQL):
        subject = _row_subject(row, prefs, registry)
        if subject is None:
            continue
        item, subscription, provider = subject
        for variant, vkey, eff_freq, eff_days, eff_time in _item_variants(provider, item):
            if eff_freq not in _SCHEDULED_FREQUENCIES:
                # event 有效频率的变体由事件通道处理
                continue
            for day, scheduled_at in _due_schedule_candidates(
                now, prefs, eff_freq, eff_days, eff_time
            ):
                scheduled_date = day.isoformat()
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
    时间门槛：now 须处于 [计划时刻, 补投截止时间]（静默期从静默结束起算），
    见 _force_due_time；候选日期固定为当天（scheduled_date = now 的日期）。
    provider_ids 非空时只保留这些内容源的订阅项。与 due_items 共用 _row_subject /
    _item_variants / _delivered_today。
    """
    scheduled_date = now.date().isoformat()
    out: list[DueItem] = []
    for row in db.query(_DUE_SQL):
        subject = _row_subject(row, prefs, registry)
        if subject is None:
            continue
        item, subscription, provider = subject
        # _DUE_SQL 已按 _SCHEDULED_FREQUENCIES 过滤基础频率；此处保留同源判定以防 SQL 变更
        if item.frequency not in _SCHEDULED_FREQUENCIES:
            continue
        if provider_ids is not None and item.provider_id not in provider_ids:
            continue
        for variant, vkey, eff_freq, eff_days, eff_time in _item_variants(provider, item):
            if eff_freq not in _SCHEDULED_FREQUENCIES:
                continue
            scheduled_at = _force_due_time(now, prefs, eff_freq, eff_days, eff_time)
            if scheduled_at is None:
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
        subject = _row_subject(row, prefs, None)
        if subject is None:
            continue
        item, subscription, _provider = subject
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
        subject = _row_subject(row, prefs, registry)
        if subject is None:
            continue
        item, subscription, provider = subject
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
