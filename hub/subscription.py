"""订阅服务（M2 实现）。

职责（开发计划 B1-B3）：
  - 订阅主体 / 订阅项 CRUD；params_key 按 provider 字段顺序归一化
  - 唯一约束冲突返回冲突项（`SubscriptionAlreadyExists`），不覆盖已有订阅
  - 上限与黑名单校验；写操作与 audit_log 同事务
  - 列表与摘要渲染；一次性直达解析（/订阅 油价 江苏,浙江 08:00）
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from astrbot.api import logger

from . import audit
from .config import Prefs
from .db import now_iso
from .models import (
    FREQUENCIES,
    Draft,
    Subscription,
    SubscriptionItem,
    normalize_time_hhmm,
    parse_bool_token,
)
from .permissions import (
    Actor,
    PermissionDecision,
    check_item_limit,
    check_query_allowed,
    is_blocked,
    item_visible_to_actor,
    scope_from_umo,
)

_VISIBILITIES = ("group", "self_only")
_MULTI_SPLIT_PATTERN = re.compile(r"[,，、/]")
_WEEKDAY_NAMES = ("一", "二", "三", "四", "五", "六", "日")

# 生效订阅项 / 生效订阅主体条件（query_allowed 与 active_items_for_actor 共用）
_ACTIVE_SUBSCRIPTION_SQL = "s.status = 'active'"
_ACTIVE_ITEM_SQL = "i.enabled = 1 AND i.frequency <> 'off' AND i.cancelled_at IS NULL"


class SubscriptionError(Exception):
    """订阅域错误基类。"""


class SubscriptionDenied(SubscriptionError):
    """权限 / 黑名单 / 上限 / 参数校验拒绝；消息可直接展示给用户。"""


class SubscriptionAlreadyExists(SubscriptionError):
    """新增命中唯一约束（群级或 self_only 部分唯一索引）。"""

    def __init__(self, item: SubscriptionItem) -> None:
        super().__init__("已订阅相同内容")
        self.item = item


# ---------------------------------------------------------------------------
# 参数归一化
# ---------------------------------------------------------------------------


def _option_entries(spec: Any) -> list[tuple[str, str]]:
    """归一化 ParamSpec.options 为 (value, label) 列表。"""
    entries: list[tuple[str, str]] = []
    for option in getattr(spec, "options", None) or []:
        if isinstance(option, dict):
            if "value" not in option:
                continue
            value = str(option.get("value", "")).strip()
            label = str(option.get("label") or value).strip()
        else:
            value = str(option).strip()
            label = value
        if not value:
            continue
        entries.append((value, label))
    return entries


def _collect_multiselect(raw: Any, allowed: set[str]) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        values = sorted(raw, key=str) if isinstance(raw, set) else list(raw)
    else:
        values = [raw]
    out: list[str] = []
    for entry in values:
        if entry is None:
            continue
        text = str(entry).strip()
        if not text:
            continue
        if allowed and text not in allowed:
            continue
        if text not in out:
            out.append(text)
    return out


def _normalize_multiselect(spec: Any, raw: Any) -> list[str]:
    entries = _option_entries(spec)
    allowed = {value for value, _ in entries}
    out = _collect_multiselect(raw, allowed)
    if not out:
        out = _collect_multiselect(getattr(spec, "default", None), allowed)
    if not out:
        if getattr(spec, "required", True):
            raise SubscriptionDenied(f"{spec.label}：请至少选择一项")
        return []
    return out


def _normalize_select(spec: Any, raw: Any) -> str:
    """单选归一化：仅空值回退默认值，非法非空值直接报错。"""
    values = [value for value, _ in _option_entries(spec)]
    default = getattr(spec, "default", None)
    default_text = "" if default is None else str(default).strip()
    text = "" if raw is None else str(raw).strip()
    if values:
        if text in values:
            return text
        if not text:
            if default_text in values:
                return default_text
            if getattr(spec, "required", True):
                raise SubscriptionDenied(f"{spec.label}：请选择有效选项")
            return ""
        raise SubscriptionDenied(f"{spec.label}：无效选项“{text}”")
    if text:
        return text
    if default_text:
        return default_text
    if getattr(spec, "required", True):
        raise SubscriptionDenied(f"{spec.label}：不能为空")
    return ""


def _normalize_bool(raw: Any, default: Any, *, label: str = "") -> bool:
    """布尔归一化：支持 y/n/on/off 等词；未知非空值报错而非按真值处理。"""
    if isinstance(raw, bool):
        return raw
    if raw is None:
        raw = default
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    if isinstance(raw, (int, float)):
        return bool(raw)
    text = str(raw).strip()
    if not text:
        return bool(default)
    parsed = parse_bool_token(text)
    if parsed is not None:
        return parsed
    name = label or "开关"
    raise SubscriptionDenied(f"{name}：无法识别“{raw}”（请输入 y/n 或 on/off）")


def _normalize_text(spec: Any, raw: Any) -> Any:
    if raw is None:
        raw = getattr(spec, "default", None)
    text: Any = "" if raw is None else str(raw).strip()
    validate = getattr(spec, "validate", None)
    if text and callable(validate):
        try:
            text = validate(text)
        except Exception as exc:
            raise SubscriptionDenied(f"{spec.label}：{exc}") from exc
    if isinstance(text, str):
        text = text.strip()
    if text is None or text == "":
        default = getattr(spec, "default", None)
        if default is not None and str(default).strip():
            text = str(default).strip()
        else:
            text = ""
    if text == "" and getattr(spec, "required", True):
        raise SubscriptionDenied(f"{spec.label}：不能为空")
    return text


def normalize_params(provider: Any, params: dict) -> tuple[dict, str]:
    """按 provider.params 声明顺序归一化参数并生成 params_key。"""
    specs = list(getattr(provider, "params", None) or [])
    source = params if isinstance(params, dict) else {}
    normalized: dict[str, Any] = {}
    for spec in specs:
        skip_if = getattr(spec, "skip_if", None)
        if callable(skip_if) and skip_if(normalized):
            continue
        raw = source.get(spec.name, getattr(spec, "default", None))
        spec_type = getattr(spec, "type", "text")
        if spec_type == "multiselect":
            value: Any = _normalize_multiselect(spec, raw)
        elif spec_type == "select":
            value = _normalize_select(spec, raw)
        elif spec_type == "bool":
            value = _normalize_bool(
                raw,
                getattr(spec, "default", None),
                label=getattr(spec, "label", None) or getattr(spec, "name", ""),
            )
        else:
            value = _normalize_text(spec, raw)
        normalized[spec.name] = value
    params_key = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    return normalized, params_key


def default_params(provider: Any) -> dict:
    """按参数默认值生成归一化参数字典；失败返回 {}，不抛异常。"""
    specs = list(getattr(provider, "params", None) or [])
    raw: dict[str, Any] = {}
    for spec in specs:
        default = getattr(spec, "default", None)
        if default is None:
            spec_type = getattr(spec, "type", "text")
            if spec_type == "multiselect":
                default = []
            elif spec_type == "bool":
                default = False
            elif spec_type in ("text", "select"):
                default = ""
        raw[spec.name] = default
    try:
        normalized, _ = normalize_params(provider, raw)
    except Exception as exc:
        logger.warning(
            f"[推送中心][subscription] 生成默认参数失败 "
            f"provider={getattr(provider, 'id', '?')}: {exc}"
        )
        return {}
    return normalized


# ---------------------------------------------------------------------------
# 时间 / 展示辅助
# ---------------------------------------------------------------------------


def _weekdays_sorted(weekdays: Any) -> list[int]:
    if weekdays is None:
        return []
    if isinstance(weekdays, (str, int)):
        values = [weekdays]
    else:
        try:
            values = list(weekdays)
        except TypeError:
            values = []
    out: set[int] = set()
    for entry in values:
        if isinstance(entry, bool):
            continue
        try:
            day = int(entry)
        except (TypeError, ValueError):
            continue
        if 1 <= day <= 7:
            out.add(day)
    return sorted(out)


def _parse_weekdays_strict(weekdays: Any) -> list[int]:
    if weekdays is None:
        return []
    if isinstance(weekdays, (str, int)):
        values = [weekdays]
    else:
        try:
            values = list(weekdays)
        except TypeError:
            raise SubscriptionDenied("星期取值应为 1-7") from None
    out: set[int] = set()
    for entry in values:
        if isinstance(entry, bool):
            raise SubscriptionDenied("星期取值应为 1-7")
        try:
            day = int(entry)
        except (TypeError, ValueError):
            raise SubscriptionDenied("星期取值应为 1-7") from None
        if day < 1 or day > 7:
            raise SubscriptionDenied("星期取值应为 1-7")
        out.add(day)
    return sorted(out)


def _validate_schedule(
    frequency: Any, weekdays: Any, time_hhmm: Any
) -> tuple[str, list[int], str]:
    freq = str(frequency or "").strip().lower()
    if freq not in FREQUENCIES:
        raise SubscriptionDenied(f"推送频率不合法：{frequency}")
    normalized_time = normalize_time_hhmm(time_hhmm)
    if normalized_time is None:
        raise SubscriptionDenied(f"推送时间格式应为 HH:MM（收到：{time_hhmm}）")
    if freq == "weekly":
        days = _parse_weekdays_strict(weekdays)
        if not days:
            raise SubscriptionDenied("每周推送请至少选择一天")
    else:
        days = []
    return freq, days, normalized_time


def _declared_fixed_frequency(provider: Any) -> str:
    """内容源声明的固定推送频率（可选属性 fixed_frequency）；未声明或非法返回空串。

    与 hub/flow.py 的 _fixed_frequency 口径保持一致，仅接受 daily / weekly；
    off / event / 未知取值按未声明处理（不跳过频率步骤、不强制落库）。
    """
    value = str(getattr(provider, "fixed_frequency", "") or "").strip().lower()
    return value if value in ("daily", "weekly") else ""


def format_schedule(frequency: str, weekdays: Any, time_hhmm: str) -> str:
    """调度中文文案：每天 08:30 / 每周一、三 08:30 / 仅事件触发 / 暂停。"""
    freq = str(frequency or "").strip().lower()
    time_text = normalize_time_hhmm(time_hhmm) or str(time_hhmm or "").strip()
    if freq == "daily":
        return f"每天 {time_text}".strip()
    if freq == "weekly":
        days = _weekdays_sorted(weekdays)
        if not days or len(days) >= 7:
            return f"每天 {time_text}".strip()
        names = "、".join(_WEEKDAY_NAMES[day - 1] for day in days)
        return f"每周{names} {time_text}".strip()
    if freq == "event":
        return "仅事件触发"
    if freq == "off":
        return "暂停"
    return f"每天 {time_text}".strip()


def format_params(provider: Any, params: Any) -> str:
    """按 provider.params 顺序展示参数中文文案；未知 provider 回退 JSON。"""
    params = params if isinstance(params, dict) else {}
    specs = list(getattr(provider, "params", None) or []) if provider is not None else []
    if not specs:
        if not params:
            return ""
        return json.dumps(params, ensure_ascii=False, separators=(",", ":"))
    parts: list[str] = []
    for spec in specs:
        name = getattr(spec, "name", "")
        if name not in params:
            continue
        value = params[name]
        label_text = getattr(spec, "label", None) or name
        spec_type = getattr(spec, "type", "text")
        if spec_type == "multiselect":
            labels = {v: lbl for v, lbl in _option_entries(spec)}
            if isinstance(value, (list, tuple, set)):
                values = list(value)
            elif value in (None, ""):
                values = []
            else:
                values = [value]
            text = "、".join(labels.get(str(v), str(v)) for v in values)
            if not text:
                text = "未选择"
        elif spec_type == "select":
            labels = {v: lbl for v, lbl in _option_entries(spec)}
            if isinstance(value, (list, tuple, set)):
                values = list(value)
                text = (
                    "、".join(labels.get(str(v), str(v)) for v in values)
                    if values
                    else "未选择"
                )
            else:
                text = (
                    labels.get(str(value), str(value))
                    if value not in (None, "")
                    else "未选择"
                )
        elif spec_type == "bool":
            text = "是" if bool(value) else "否"
        else:
            text = "" if value is None else str(value)
        parts.append(f"{label_text}：{text}")
    return " ｜ ".join(parts)


def describe_item(provider: Any, item: Any, index: int | None = None) -> str:
    """订阅项单行摘要：1. 内容源｜参数文案｜调度（暂停项末尾加 ｜已暂停）。"""
    name = getattr(provider, "name", None) or getattr(item, "provider_id", "") or ""
    parts: list[str] = [str(name)]
    param_text = format_params(provider, getattr(item, "params", {}) or {})
    if param_text:
        parts.append(param_text)
    frequency = getattr(item, "frequency", "daily") or "daily"
    paused = frequency == "off" or not bool(getattr(item, "enabled", True))
    if not paused:
        parts.append(
            format_schedule(
                frequency,
                getattr(item, "weekdays", None),
                getattr(item, "time_hhmm", ""),
            )
        )
    prefix = f"{index}. " if index is not None else ""
    text = prefix + "｜".join(parts)
    if paused:
        text += "｜已暂停"
    return text


def _match_option(spec: Any, token: str) -> str | None:
    """选项名称（value/label）或 1 基序号 → 选项 value。"""
    text = token.strip()
    if not text:
        return None
    entries = _option_entries(spec)
    lowered = text.lower()
    for value, label in entries:
        if value.lower() == lowered or label.lower() == lowered:
            return value
    if text.isdigit():
        index = int(text)
        if 1 <= index <= len(entries):
            return entries[index - 1][0]
    return None


# ---------------------------------------------------------------------------
# 订阅服务
# ---------------------------------------------------------------------------


class SubscriptionService:
    """订阅服务门面。"""

    def __init__(self, db: Any, registry: Any, prefs: Any, *, config: Any = None) -> None:
        self.db = db
        self.registry = registry
        self.prefs = prefs
        self.config = config

    # ---- 订阅主体 ---------------------------------------------------------

    def get_subscription(self, subscription_id: int) -> Subscription | None:
        try:
            rows = self.db.query(
                "SELECT * FROM subscriptions WHERE id = ?", (int(subscription_id),)
            )
        except (TypeError, ValueError):
            return None
        return Subscription.from_row(rows[0]) if rows else None

    def get_subscription_by_target(self, umo: str) -> Subscription | None:
        rows = self.db.query(
            "SELECT * FROM subscriptions WHERE identity = ? ORDER BY id LIMIT 1",
            (str(umo or ""),),
        )
        return Subscription.from_row(rows[0]) if rows else None

    def list_subscriptions(self, identity: str | None = None) -> list[Subscription]:
        if identity is None:
            rows = self.db.query("SELECT * FROM subscriptions ORDER BY id")
        else:
            rows = self.db.query(
                "SELECT * FROM subscriptions WHERE identity = ? ORDER BY id",
                (str(identity),),
            )
        return [Subscription.from_row(row) for row in rows]

    def ensure_subscription(
        self,
        *,
        umo: str,
        created_by: str = "",
        display_name: str | None = None,
    ) -> Subscription:
        umo = str(umo or "")
        now = now_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE identity = ?", (umo,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO subscriptions ("
                    "target_kind, identity, umo, scope, display_name, status, "
                    "created_by, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(identity) DO NOTHING",
                    (
                        "umo",
                        umo,
                        umo,
                        scope_from_umo(umo),
                        display_name,
                        "active",
                        created_by or None,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM subscriptions WHERE identity = ?", (umo,)
                ).fetchone()
                return Subscription.from_row(row)
            subscription = Subscription.from_row(row)
            if display_name and not subscription.display_name:
                conn.execute(
                    "UPDATE subscriptions SET display_name = ?, updated_at = ? "
                    "WHERE id = ?",
                    (display_name, now, subscription.id),
                )
                subscription.display_name = display_name
                subscription.updated_at = now
            return subscription

    # ---- 订阅项读取 -------------------------------------------------------

    def list_items(
        self,
        subscription_id: int,
        *,
        include_self_only: bool = True,
        include_cancelled: bool = False,
    ) -> list[SubscriptionItem]:
        try:
            sid = int(subscription_id)
        except (TypeError, ValueError):
            return []
        where = ["subscription_id = ?"]
        if not include_self_only:
            where.append("visibility = 'group'")
        if not include_cancelled:
            where.append("cancelled_at IS NULL")
        rows = self.db.query(
            "SELECT * FROM subscription_items WHERE "
            + " AND ".join(where)
            + " ORDER BY id",
            (sid,),
        )
        return [SubscriptionItem.from_row(row) for row in rows]

    def list_items_for_actor(
        self,
        subscription: Subscription,
        actor: Actor,
        *,
        include_cancelled: bool = False,
    ) -> list[SubscriptionItem]:
        if subscription is None or subscription.id is None:
            return []
        items = self.list_items(subscription.id, include_cancelled=include_cancelled)
        return [item for item in items if item_visible_to_actor(actor, subscription, item)]

    def get_item(self, item_id: int) -> SubscriptionItem | None:
        try:
            rows = self.db.query(
                "SELECT * FROM subscription_items WHERE id = ?", (int(item_id),)
            )
        except (TypeError, ValueError):
            return None
        return SubscriptionItem.from_row(rows[0]) if rows else None

    def count_items(self, subscription_id: int) -> int:
        try:
            sid = int(subscription_id)
        except (TypeError, ValueError):
            return 0
        rows = self.db.query(
            "SELECT COUNT(*) AS cnt FROM subscription_items WHERE subscription_id = ? "
            "AND cancelled_at IS NULL",
            (sid,),
        )
        return int(rows[0]["cnt"]) if rows else 0

    def find_conflict(
        self,
        *,
        subscription_id: int,
        provider_id: str,
        params_key: str,
        visibility: str,
        owner_sender_id: str | None = None,
        exclude_item_id: int | None = None,
    ) -> SubscriptionItem | None:
        sql, args = _conflict_query(
            subscription_id=subscription_id,
            provider_id=provider_id,
            params_key=params_key,
            visibility=visibility,
            owner_sender_id=owner_sender_id,
            exclude_item_id=exclude_item_id,
        )
        rows = self.db.query(sql, args)
        return SubscriptionItem.from_row(rows[0]) if rows else None

    # ---- 订阅项写入 -------------------------------------------------------

    def _prepare_subscription(self, conn: Any, subscription: Subscription) -> Subscription:
        if subscription.id is None:
            umo = str(subscription.umo or subscription.identity or "").strip()
            if not umo:
                raise SubscriptionDenied("缺少订阅主体会话")
            ensured = self.ensure_subscription(
                umo=umo,
                created_by=subscription.created_by or "",
                display_name=subscription.display_name,
            )
            subscription.id = ensured.id
            subscription.identity = ensured.identity
            subscription.umo = ensured.umo or umo
            subscription.scope = ensured.scope
            subscription.status = ensured.status
            subscription.created_at = subscription.created_at or ensured.created_at
            subscription.updated_at = subscription.updated_at or ensured.updated_at
            return subscription
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (subscription.id,)
        ).fetchone()
        if row is None:
            raise SubscriptionDenied("订阅主体不存在")
        existing = Subscription.from_row(row)
        if not subscription.identity:
            subscription.identity = existing.identity
        if not subscription.umo:
            subscription.umo = existing.umo or existing.identity
        if not subscription.scope:
            subscription.scope = existing.scope
        if not subscription.status:
            subscription.status = existing.status
        if not subscription.created_at:
            subscription.created_at = existing.created_at
        if not subscription.updated_at:
            subscription.updated_at = existing.updated_at
        return subscription

    def _fixed_frequency_for(self, provider_id: Any) -> str:
        """读取内容源声明的固定频率；registry 缺失或取不到时返回空串（不干预）。"""
        if self.registry is None:
            return ""
        getter = getattr(self.registry, "get", None)
        if getter is None:
            return ""
        try:
            provider = getter(provider_id)
        except Exception:
            return ""
        if provider is None:
            return ""
        return _declared_fixed_frequency(provider)

    def _validate_item_schedule(
        self, provider_id: Any, frequency: Any, weekdays: Any, time_hhmm: Any
    ) -> tuple[str, list[int], str]:
        """校验调度；内容源声明固定频率时强制为声明值（off 保留暂停），周几清空。"""
        fixed = self._fixed_frequency_for(provider_id)
        if fixed:
            raw = str(frequency or "").strip().lower()
            frequency = "off" if raw == "off" else fixed
            weekdays = []
        return _validate_schedule(frequency, weekdays, time_hhmm)

    def create_item(
        self, subscription: Subscription, item: SubscriptionItem, *, actor: Any = None
    ) -> SubscriptionItem:
        with self.db.transaction() as conn:
            self._prepare_subscription(conn, subscription)
            umo = str(subscription.umo or subscription.identity or "")
            if is_blocked(umo, self.prefs):
                raise SubscriptionDenied("该会话已被加入黑名单，暂不可订阅")
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM subscription_items WHERE subscription_id = ? "
                "AND cancelled_at IS NULL",
                (subscription.id,),
            ).fetchone()
            current_count = int(row["cnt"]) if row else 0
            decision = check_item_limit(current_count, self.prefs, delta=1)
            if not decision.allowed:
                raise SubscriptionDenied(decision.reason or "订阅项已达上限")

            visibility = str(item.visibility or "group").strip() or "group"
            if visibility not in _VISIBILITIES:
                raise SubscriptionDenied("订阅可见性不合法")
            owner_sender_id: str | None
            if visibility == "self_only":
                owner_text = str(item.owner_sender_id or "").strip()
                if not owner_text:
                    raise SubscriptionDenied("个人订阅缺少所属成员")
                owner_sender_id = owner_text
            else:
                owner_sender_id = None

            frequency, weekdays, time_hhmm = self._validate_item_schedule(
                item.provider_id, item.frequency, item.weekdays, item.time_hhmm
            )

            conflict = self._find_conflict_conn(
                conn,
                subscription_id=subscription.id,
                provider_id=item.provider_id,
                params_key=item.params_key,
                visibility=visibility,
                owner_sender_id=owner_sender_id,
            )
            if conflict is not None:
                raise SubscriptionAlreadyExists(conflict)

            now = now_iso()
            item.subscription_id = int(subscription.id)
            item.visibility = visibility
            item.owner_sender_id = owner_sender_id
            item.frequency = frequency
            item.weekdays = weekdays
            item.time_hhmm = time_hhmm
            item.cancelled_at = None
            item.created_at = now
            item.updated_at = now
            try:
                cur = conn.execute(
                    "INSERT INTO subscription_items ("
                    "subscription_id, provider_id, params_json, params_key, "
                    "frequency, weekdays_json, time_hhmm, enabled, visibility, "
                    "owner_sender_id, cancelled_at, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.subscription_id,
                        item.provider_id,
                        json.dumps(item.params, ensure_ascii=False),
                        item.params_key,
                        item.frequency,
                        json.dumps(item.weekdays),
                        item.time_hhmm,
                        1 if item.enabled else 0,
                        item.visibility,
                        item.owner_sender_id,
                        None,
                        item.created_at,
                        item.updated_at,
                    ),
                )
            except sqlite3.IntegrityError:
                conflict = self._find_conflict_conn(
                    conn,
                    subscription_id=subscription.id,
                    provider_id=item.provider_id,
                    params_key=item.params_key,
                    visibility=visibility,
                    owner_sender_id=owner_sender_id,
                )
                if conflict is not None:
                    raise SubscriptionAlreadyExists(conflict) from None
                raise
            item.id = int(cur.lastrowid or 0)

            actor_umo = _actor_value(actor, "umo") or subscription.umo or None
            audit.record(
                conn,
                action=audit.ACTION_SUBSCRIBE,
                actor_umo=actor_umo,
                actor_id=_actor_value(actor, "sender_id"),
                target=f"item:{item.id}",
                detail={
                    "provider_id": item.provider_id,
                    "params": item.params,
                    "frequency": item.frequency,
                    "time_hhmm": item.time_hhmm,
                    "visibility": item.visibility,
                },
            )
            return item

    def _ensure_not_blocked(self, conn: Any, subscription_id: Any, message: str) -> None:
        umo = _subscription_umo(conn, subscription_id) or ""
        if umo and is_blocked(umo, self.prefs):
            raise SubscriptionDenied(message)

    @staticmethod
    def _require_item_id(item: SubscriptionItem) -> int:
        if item.id is None:
            raise SubscriptionDenied("订阅项不存在")
        try:
            return int(item.id)
        except (TypeError, ValueError):
            raise SubscriptionDenied("订阅项不存在") from None

    def update_item(self, item: SubscriptionItem, *, actor: Any = None) -> SubscriptionItem:
        item_id = self._require_item_id(item)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM subscription_items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None or row["cancelled_at"]:
                raise SubscriptionDenied("订阅项不存在或已退订")
            before = SubscriptionItem.from_row(row)
            return self._update_item_conn(conn, item, item_id, before, actor)

    def _update_item_conn(
        self,
        conn: Any,
        item: SubscriptionItem,
        item_id: int,
        before: SubscriptionItem,
        actor: Any,
    ) -> SubscriptionItem:
        """在给定事务内更新订阅项（update_item / merge_item_update 共用）。"""
        self._ensure_not_blocked(
            conn, before.subscription_id, "该会话已被加入黑名单，暂不可操作"
        )

        visibility = str(item.visibility or before.visibility or "group")
        if visibility not in _VISIBILITIES:
            raise SubscriptionDenied("订阅可见性不合法")
        if visibility == "self_only":
            owner_text = str(item.owner_sender_id or before.owner_sender_id or "").strip()
            if not owner_text:
                raise SubscriptionDenied("个人订阅缺少所属成员")
            owner_sender_id: str | None = owner_text
        else:
            owner_sender_id = None

        frequency, weekdays, time_hhmm = self._validate_item_schedule(
            item.provider_id, item.frequency, item.weekdays, item.time_hhmm
        )

        conflict = self._find_conflict_conn(
            conn,
            subscription_id=before.subscription_id,
            provider_id=item.provider_id,
            params_key=item.params_key,
            visibility=visibility,
            owner_sender_id=owner_sender_id,
            exclude_item_id=item_id,
        )
        if conflict is not None:
            raise SubscriptionAlreadyExists(conflict)

        now = now_iso()
        item.id = item_id
        item.subscription_id = before.subscription_id
        item.visibility = visibility
        item.owner_sender_id = owner_sender_id
        item.frequency = frequency
        item.weekdays = weekdays
        item.time_hhmm = time_hhmm
        item.created_at = before.created_at
        item.updated_at = now
        conn.execute(
            "UPDATE subscription_items SET "
            "provider_id = ?, params_json = ?, params_key = ?, "
            "frequency = ?, weekdays_json = ?, time_hhmm = ?, enabled = ?, "
            "visibility = ?, owner_sender_id = ?, updated_at = ? WHERE id = ?",
            (
                item.provider_id,
                json.dumps(item.params, ensure_ascii=False),
                item.params_key,
                item.frequency,
                json.dumps(item.weekdays),
                item.time_hhmm,
                1 if item.enabled else 0,
                item.visibility,
                item.owner_sender_id,
                item.updated_at,
                item_id,
            ),
        )
        audit.record(
            conn,
            action=audit.ACTION_UPDATE,
            actor_umo=_actor_value(actor, "umo")
            or _subscription_umo(conn, before.subscription_id),
            actor_id=_actor_value(actor, "sender_id"),
            target=f"item:{item_id}",
            detail={"before": _snapshot(before), "after": _snapshot(item)},
        )
        return item

    def delete_items(self, item_ids: list[int], *, actor: Any = None) -> int:
        deleted = 0
        with self.db.transaction() as conn:
            for raw_id in item_ids or []:
                try:
                    item_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                row = conn.execute(
                    "SELECT * FROM subscription_items WHERE id = ?", (item_id,)
                ).fetchone()
                if row is None:
                    continue
                item = SubscriptionItem.from_row(row)
                if item.cancelled_at:
                    continue
                self._ensure_not_blocked(
                    conn, item.subscription_id, "该会话已被加入黑名单，暂不可操作"
                )
                now = now_iso()
                conn.execute(
                    "UPDATE subscription_items SET cancelled_at = ?, enabled = 0, "
                    "updated_at = ? WHERE id = ?",
                    (now, now, item_id),
                )
                audit.record(
                    conn,
                    action=audit.ACTION_DELETE,
                    actor_umo=_actor_value(actor, "umo")
                    or _subscription_umo(conn, item.subscription_id),
                    actor_id=_actor_value(actor, "sender_id"),
                    target=f"item:{item_id}",
                    detail={
                        "provider_id": item.provider_id,
                        "params": item.params,
                        "frequency": item.frequency,
                        "time_hhmm": item.time_hhmm,
                        "subscription_id": item.subscription_id,
                        "cancelled_at": now,
                    },
                )
                deleted += 1
        return deleted

    def purge_cancelled_items(
        self, item_ids: list[int], *, actor: Any = None
    ) -> tuple[int, list[int]]:
        """物理删除已退订的订阅项（保留订阅主体与投递日志）。

        返回 (deleted_count, missing_ids)：仅 cancelled_at 非空的行会被删除；
        不存在 / 未退订的有效项按输入顺序去重收集到 missing。
        """
        deleted = 0
        missing: list[int] = []
        seen: set[int] = set()
        with self.db.transaction() as conn:
            for raw_id in item_ids or []:
                if isinstance(raw_id, bool):
                    continue
                try:
                    item_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if item_id in seen:
                    continue
                seen.add(item_id)
                row = conn.execute(
                    "SELECT * FROM subscription_items WHERE id = ?", (item_id,)
                ).fetchone()
                if row is None or not row["cancelled_at"]:
                    missing.append(item_id)
                    continue
                item = SubscriptionItem.from_row(row)
                conn.execute("DELETE FROM subscription_items WHERE id = ?", (item_id,))
                audit.record(
                    conn,
                    action=audit.ACTION_PURGE,
                    actor_umo=_actor_value(actor, "umo")
                    or _subscription_umo(conn, item.subscription_id),
                    actor_id=_actor_value(actor, "sender_id"),
                    target=f"item:{item_id}",
                    detail={
                        "provider_id": item.provider_id,
                        "params": item.params,
                        "params_key": item.params_key,
                        "frequency": item.frequency,
                        "weekdays": item.weekdays,
                        "time_hhmm": item.time_hhmm,
                        "visibility": item.visibility,
                        "owner_sender_id": item.owner_sender_id,
                        "cancelled_at": item.cancelled_at,
                        "subscription_id": item.subscription_id,
                    },
                )
                deleted += 1
        return deleted, missing

    def merge_item(
        self, keep_item_id: int, drop_item_id: int, *, actor: Any = None
    ) -> SubscriptionItem:
        keep_id, drop_id = self._merge_ids(keep_item_id, drop_item_id)
        with self.db.transaction() as conn:
            return self._merge_item_conn(conn, keep_id, drop_id, actor)

    @staticmethod
    def _merge_ids(keep_item_id: Any, drop_item_id: Any) -> tuple[int, int]:
        try:
            keep_id = int(keep_item_id)
            drop_id = int(drop_item_id)
        except (TypeError, ValueError):
            raise SubscriptionDenied("订阅项不存在") from None
        if keep_id == drop_id:
            raise SubscriptionDenied("不能合并同一条订阅")
        return keep_id, drop_id

    def _merge_item_conn(
        self, conn: Any, keep_id: int, drop_id: int, actor: Any
    ) -> SubscriptionItem:
        keep_row = conn.execute(
            "SELECT * FROM subscription_items WHERE id = ?", (keep_id,)
        ).fetchone()
        drop_row = conn.execute(
            "SELECT * FROM subscription_items WHERE id = ?", (drop_id,)
        ).fetchone()
        if keep_row is None or drop_row is None:
            raise SubscriptionDenied("订阅项不存在")
        keep = SubscriptionItem.from_row(keep_row)
        drop = SubscriptionItem.from_row(drop_row)
        if drop.cancelled_at:
            raise SubscriptionDenied("订阅项不存在")
        if keep.subscription_id != drop.subscription_id:
            raise SubscriptionDenied("只能合并同一会话下的订阅项")
        self._ensure_not_blocked(
            conn, keep.subscription_id, "该会话已被加入黑名单，暂不可操作"
        )
        now = now_iso()
        conn.execute(
            "UPDATE subscription_items SET cancelled_at = ?, enabled = 0, "
            "updated_at = ? WHERE id = ?",
            (now, now, drop_id),
        )
        audit.record(
            conn,
            action=audit.ACTION_MERGE,
            actor_umo=_actor_value(actor, "umo")
            or _subscription_umo(conn, keep.subscription_id),
            actor_id=_actor_value(actor, "sender_id"),
            target=f"item:{keep_id}",
            detail={
                "keep": keep_id,
                "drop": drop_id,
                "dropped": {
                    "provider_id": drop.provider_id,
                    "params": drop.params,
                    "params_key": drop.params_key,
                    "frequency": drop.frequency,
                    "weekdays": drop.weekdays,
                    "time_hhmm": drop.time_hhmm,
                    "enabled": drop.enabled,
                    "visibility": drop.visibility,
                    "owner_sender_id": drop.owner_sender_id,
                },
            },
        )
        return keep

    def merge_item_update(
        self,
        keep_item_id: int,
        drop_item_id: int,
        item: SubscriptionItem,
        *,
        actor: Any = None,
    ) -> SubscriptionItem:
        """同一事务内合并重复项（退订 drop）并更新 keep 订阅项；任一步失败整体回滚。"""
        keep_id, drop_id = self._merge_ids(keep_item_id, drop_item_id)
        with self.db.transaction() as conn:
            self._merge_item_conn(conn, keep_id, drop_id, actor)
            row = conn.execute(
                "SELECT * FROM subscription_items WHERE id = ?", (keep_id,)
            ).fetchone()
            if row is None or row["cancelled_at"]:
                raise SubscriptionDenied("订阅项不存在或已退订")
            before = SubscriptionItem.from_row(row)
            item.id = keep_id
            return self._update_item_conn(conn, item, keep_id, before, actor)

    def set_item_enabled(
        self, item_id: int, enabled: bool, *, actor: Any = None
    ) -> SubscriptionItem | None:
        """启用 / 暂停单个订阅项（Web 管理页）；不存在返回 None。"""
        try:
            target_id = int(item_id)
        except (TypeError, ValueError):
            return None
        enabled_bool = bool(enabled)
        now = now_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM subscription_items WHERE id = ? AND cancelled_at IS NULL",
                (target_id,),
            ).fetchone()
            if row is None:
                return None
            item = SubscriptionItem.from_row(row)
            conn.execute(
                "UPDATE subscription_items SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if enabled_bool else 0, now, target_id),
            )
            audit.record(
                conn,
                action=audit.ACTION_RESUME if enabled_bool else audit.ACTION_PAUSE,
                actor_umo=_actor_value(actor, "umo"),
                actor_id=_actor_value(actor, "sender_id"),
                target=f"item:{target_id}",
                detail={
                    "item_id": target_id,
                    "provider_id": item.provider_id,
                    "enabled": enabled_bool,
                },
            )
            item.enabled = enabled_bool
            item.updated_at = now
            return item

    def set_subscription_status(
        self, subscription_id: int, status: str, *, actor: Any = None
    ) -> Subscription | None:
        """暂停 / 恢复整个订阅主体；status 仅允许 active / paused。"""
        normalized = str(status or "").strip().lower()
        if normalized not in ("active", "paused"):
            raise ValueError("订阅状态只能是 active 或 paused")
        try:
            target_id = int(subscription_id)
        except (TypeError, ValueError):
            return None
        now = now_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE id = ?", (target_id,)
            ).fetchone()
            if row is None:
                return None
            subscription = Subscription.from_row(row)
            conn.execute(
                "UPDATE subscriptions SET status = ?, updated_at = ? WHERE id = ?",
                (normalized, now, target_id),
            )
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM subscription_items "
                "WHERE subscription_id = ? AND cancelled_at IS NULL",
                (target_id,),
            ).fetchone()
            item_count = int(count_row["cnt"] or 0) if count_row is not None else 0
            audit.record(
                conn,
                action=(
                    audit.ACTION_RESUME if normalized == "active" else audit.ACTION_PAUSE
                ),
                actor_umo=_actor_value(actor, "umo"),
                actor_id=_actor_value(actor, "sender_id"),
                target=f"sub:{target_id}",
                detail={
                    "subscription_id": target_id,
                    "status": normalized,
                    "item_count": item_count,
                },
            )
            subscription.status = normalized
            subscription.updated_at = now
            return subscription

    def set_subscription_display_name(
        self, subscription_id: int, display_name: str | None, *, actor: Any = None
    ) -> Subscription | None:
        """设置 / 清除订阅主体备注（display_name）；空值写 NULL，不存在返回 None。"""
        try:
            target_id = int(subscription_id)
        except (TypeError, ValueError):
            return None
        normalized = str(display_name or "").strip() or None
        now = now_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE id = ?", (target_id,)
            ).fetchone()
            if row is None:
                return None
            subscription = Subscription.from_row(row)
            before_name = subscription.display_name
            conn.execute(
                "UPDATE subscriptions SET display_name = ?, updated_at = ? WHERE id = ?",
                (normalized, now, target_id),
            )
            audit.record(
                conn,
                action=audit.ACTION_RENAME,
                actor_umo=_actor_value(actor, "umo"),
                actor_id=_actor_value(actor, "sender_id"),
                target=f"sub:{target_id}",
                detail={
                    "subscription_id": target_id,
                    "before": {"display_name": before_name},
                    "after": {"display_name": normalized},
                },
            )
            subscription.display_name = normalized
            subscription.updated_at = now
            return subscription

    def batch_set_item_enabled(
        self, item_ids: list[int], enabled: bool, *, actor: Any = None
    ) -> tuple[int, list[int]]:
        """批量启用 / 暂停订阅项，逐项写审计；返回 (更新数, 缺失 ids)。"""
        enabled_bool = bool(enabled)
        updated = 0
        missing: list[int] = []
        seen: set[int] = set()
        now = now_iso()
        with self.db.transaction() as conn:
            for raw_id in item_ids or []:
                try:
                    target_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if target_id in seen:
                    continue
                seen.add(target_id)
                row = conn.execute(
                    "SELECT * FROM subscription_items WHERE id = ? "
                    "AND cancelled_at IS NULL",
                    (target_id,),
                ).fetchone()
                if row is None:
                    missing.append(target_id)
                    continue
                item = SubscriptionItem.from_row(row)
                conn.execute(
                    "UPDATE subscription_items SET enabled = ?, updated_at = ? "
                    "WHERE id = ?",
                    (1 if enabled_bool else 0, now, target_id),
                )
                audit.record(
                    conn,
                    action=audit.ACTION_RESUME if enabled_bool else audit.ACTION_PAUSE,
                    actor_umo=_actor_value(actor, "umo"),
                    actor_id=_actor_value(actor, "sender_id"),
                    target=f"item:{target_id}",
                    detail={
                        "item_id": target_id,
                        "provider_id": item.provider_id,
                        "enabled": enabled_bool,
                    },
                )
                updated += 1
        return updated, missing

    def batch_set_time(
        self, item_ids: list[int], time_hhmm: str, *, actor: Any = None
    ) -> tuple[int, list[int]]:
        """批量修改推送时间（HH:MM），逐项写审计；返回 (更新数, 缺失 ids)。"""
        normalized = normalize_time_hhmm(time_hhmm)
        if normalized is None:
            raise SubscriptionDenied("时间格式应为 HH:MM")
        updated = 0
        missing: list[int] = []
        seen: set[int] = set()
        now = now_iso()
        with self.db.transaction() as conn:
            for raw_id in item_ids or []:
                try:
                    target_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if target_id in seen:
                    continue
                seen.add(target_id)
                row = conn.execute(
                    "SELECT * FROM subscription_items WHERE id = ? "
                    "AND cancelled_at IS NULL",
                    (target_id,),
                ).fetchone()
                if row is None:
                    missing.append(target_id)
                    continue
                item = SubscriptionItem.from_row(row)
                before_time = item.time_hhmm
                conn.execute(
                    "UPDATE subscription_items SET time_hhmm = ?, updated_at = ? "
                    "WHERE id = ?",
                    (normalized, now, target_id),
                )
                audit.record(
                    conn,
                    action=audit.ACTION_UPDATE,
                    actor_umo=_actor_value(actor, "umo"),
                    actor_id=_actor_value(actor, "sender_id"),
                    target=f"item:{target_id}",
                    detail={
                        "before": {"time_hhmm": before_time},
                        "after": {"time_hhmm": normalized},
                        "fields": ["time_hhmm"],
                    },
                )
                updated += 1
        return updated, missing

    # ---- 一次性直达解析 ---------------------------------------------------

    def _all_providers(self) -> list[Any]:
        registry = self.registry
        if registry is None:
            return []
        all_fn = getattr(registry, "all", None)
        if callable(all_fn):
            try:
                result = all_fn()
                if isinstance(result, (list, tuple)):
                    return list(result)
            except Exception as exc:
                logger.warning(f"[推送中心][subscription] 读取内容源列表失败: {exc}")
        try:
            return list(registry)
        except Exception as exc:
            logger.warning(f"[推送中心][subscription] 遍历内容源注册表失败: {exc}")
            return []

    def _match_provider(self, token: str) -> Any:
        token_l = str(token or "").strip().lower()
        if not token_l:
            return None
        providers = self._all_providers()
        for provider in providers:
            if str(getattr(provider, "id", "")).lower() == token_l:
                return provider
        for provider in providers:
            name = str(getattr(provider, "name", "")).strip().lower()
            if name and name == token_l:
                return provider
        for provider in providers:
            name = str(getattr(provider, "name", "")).strip().lower()
            if name and name.startswith(token_l):
                return provider
        return None

    def parse_direct(self, text: str) -> tuple[Draft | None, str]:
        tokens = str(text or "").strip().split()
        if not tokens:
            return None, "未找到内容源，请改用交互式订阅：/订阅"
        provider = self._match_provider(tokens[0])
        if provider is None:
            return None, "未找到内容源，请改用交互式订阅：/订阅"
        rest = tokens[1:]
        time_hhmm: str | None = None
        if rest:
            matched_time = normalize_time_hhmm(rest[-1])
            if matched_time is not None:
                time_hhmm = matched_time
                rest = rest[:-1]
        specs = list(getattr(provider, "params", None) or [])
        parsed: dict[str, Any] = {}
        try:
            index = 0
            for spec in specs:
                skip_if = getattr(spec, "skip_if", None)
                if callable(skip_if) and skip_if(parsed):
                    continue
                if index >= len(rest):
                    break
                token = rest[index]
                index += 1
                spec_type = getattr(spec, "type", "text")
                if spec_type == "multiselect":
                    parts = [
                        part.strip()
                        for part in _MULTI_SPLIT_PATTERN.split(token)
                        if part.strip()
                    ]
                    entries = _option_entries(spec)
                    values: list[str] = []
                    for part in parts:
                        if entries:
                            matched_option = _match_option(spec, part)
                            if matched_option is None:
                                raise SubscriptionDenied(f"{spec.label}：无效选项“{part}”")
                            values.append(matched_option)
                        else:
                            values.append(part)
                    parsed[spec.name] = values
                elif spec_type == "select":
                    matched_option = _match_option(spec, token)
                    parsed[spec.name] = (
                        matched_option if matched_option is not None else token
                    )
                elif spec_type == "bool":
                    bool_value = parse_bool_token(token)
                    if bool_value is None:
                        raise SubscriptionDenied(
                            f"{spec.label}：无法识别“{token}”（请输入 y/n 或 on/off）"
                        )
                    parsed[spec.name] = bool_value
                else:
                    parsed[spec.name] = token
            normalized, _ = normalize_params(provider, parsed)
        except Exception as exc:
            logger.debug(f"[推送中心][subscription] 直达参数解析失败: {exc}")
            return None, f"参数解析失败：{exc}，请改用交互式订阅：/订阅"

        schedule = getattr(provider, "default_schedule", None)
        frequency = str(getattr(schedule, "frequency", "daily") or "daily")
        if frequency not in FREQUENCIES:
            frequency = "daily"
        weekdays = list(getattr(schedule, "weekdays", None) or [])
        default_time = str(getattr(schedule, "time_hhmm", "08:00") or "08:00")
        resolved_time = time_hhmm or default_time
        draft = Draft(
            flow_type="subscribe",
            provider_id=str(getattr(provider, "id", "")),
            params=normalized,
            frequency=frequency,
            weekdays=weekdays,
            time_hhmm=resolved_time,
        )
        return draft, ""

    def _find_conflict_conn(
        self,
        conn: Any,
        *,
        subscription_id: int,
        provider_id: str,
        params_key: str,
        visibility: str,
        owner_sender_id: str | None = None,
        exclude_item_id: int | None = None,
    ) -> SubscriptionItem | None:
        sql, args = _conflict_query(
            subscription_id=subscription_id,
            provider_id=provider_id,
            params_key=params_key,
            visibility=visibility,
            owner_sender_id=owner_sender_id,
            exclude_item_id=exclude_item_id,
        )
        row = conn.execute(sql, args).fetchone()
        return SubscriptionItem.from_row(row) if row is not None else None


def _conflict_query(
    *,
    subscription_id: int,
    provider_id: str,
    params_key: str,
    visibility: str,
    owner_sender_id: str | None = None,
    exclude_item_id: int | None = None,
) -> tuple[str, tuple]:
    sql = (
        "SELECT * FROM subscription_items WHERE subscription_id = ? "
        "AND provider_id = ? AND params_key = ? AND visibility = ? "
        "AND cancelled_at IS NULL"
    )
    args: list[Any] = [int(subscription_id), provider_id, params_key, visibility]
    if visibility == "self_only":
        sql += " AND owner_sender_id = ?"
        args.append(str(owner_sender_id or ""))
    if exclude_item_id is not None:
        sql += " AND id <> ?"
        args.append(int(exclude_item_id))
    sql += " ORDER BY id LIMIT 1"
    return sql, tuple(args)


def _actor_value(actor: Any, name: str) -> str | None:
    if actor is None:
        return None
    value = getattr(actor, name, None)
    if value in (None, ""):
        return None
    return str(value)


def _subscription_umo(conn: Any, subscription_id: Any) -> str | None:
    try:
        row = conn.execute(
            "SELECT umo, identity FROM subscriptions WHERE id = ?",
            (int(subscription_id),),
        ).fetchone()
    except (TypeError, ValueError):
        return None
    if row is None:
        return None
    return row["umo"] or row["identity"]


def _snapshot(item: SubscriptionItem) -> dict:
    return {
        "provider_id": item.provider_id,
        "params": item.params,
        "params_key": item.params_key,
        "frequency": item.frequency,
        "weekdays": item.weekdays,
        "time_hhmm": item.time_hhmm,
        "enabled": item.enabled,
    }


def _exists(conn: Any, sql: str, params: tuple) -> bool:
    return conn.execute(sql, params).fetchone() is not None


def query_allowed(
    conn: Any,
    actor: Actor,
    prefs: Prefs,
    provider_id: str,
    *,
    provider_enabled: bool = True,
    requires_subscription: bool = True,
) -> PermissionDecision:
    """基于 sqlite 连接查询生效订阅项状态并执行查询授权门控。

    生效订阅项：subscriptions.status='active'、subscription_items.enabled=1、
    subscription_items.frequency <> 'off' 且 subscription_items.cancelled_at IS NULL。
    self_only 项仅匹配 owner_sender_id == actor.sender_id 的本人查询，
    不计入群级门控；私聊订阅仅匹配当前私聊 UMO。
    """
    group_subscribed = False
    self_subscribed = False
    private_subscribed = False
    if requires_subscription and provider_enabled:
        base = (
            "SELECT 1 FROM subscription_items i "
            "JOIN subscriptions s ON s.id = i.subscription_id "
            f"WHERE {_ACTIVE_SUBSCRIPTION_SQL} "
            f"AND i.provider_id = ? AND {_ACTIVE_ITEM_SQL} "
        )
        if actor.scope == "group":
            group_subscribed = _exists(
                conn,
                base + "AND s.scope = 'group' AND s.umo = ? "
                "AND i.visibility = 'group' LIMIT 1",
                (provider_id, actor.umo),
            )
            if actor.sender_id:
                self_subscribed = _exists(
                    conn,
                    base + "AND s.scope = 'group' AND s.umo = ? "
                    "AND i.visibility = 'self_only' "
                    "AND i.owner_sender_id = ? LIMIT 1",
                    (provider_id, actor.umo, actor.sender_id),
                )
        elif actor.scope == "private":
            private_subscribed = _exists(
                conn,
                base + "AND s.scope = 'private' AND s.umo = ? LIMIT 1",
                (provider_id, actor.umo),
            )
    return check_query_allowed(
        actor,
        prefs,
        provider_enabled=provider_enabled,
        requires_subscription=requires_subscription,
        group_subscribed=group_subscribed,
        self_subscribed=self_subscribed,
        private_subscribed=private_subscribed,
    )


def _item_params(row: Any) -> dict:
    raw = row["params_json"]
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def active_items_for_actor(conn: Any, actor: Any, provider_id: str) -> list[dict]:
    """查询当前会话 / 发送人对指定 provider 的生效订阅项（只读）。

    生产调用方：providers/oil_price 的查询上下文（此外亦供测试直接校验查询口径，
    保留为公开接口）。生效条件与可见性规则与 query_allowed 共用同一组 SQL 常量：
    subscriptions.status='active'、subscription_items.enabled=1、frequency <> 'off'、
    cancelled_at IS NULL；群聊可为群级 visibility='group' 或本人 visibility='self_only' 项，
    私聊按 s.scope='private' AND s.umo=actor.umo 匹配。排序：本人 self_only 优先，其次 id ASC。
    """
    if conn is None or actor is None:
        return []
    umo = str(getattr(actor, "umo", "") or "")
    scope = str(getattr(actor, "scope", "") or "")
    sender_id = str(getattr(actor, "sender_id", "") or "")
    pid = str(provider_id or "")
    if not umo or not scope or not pid:
        return []
    sql = (
        "SELECT i.id AS id, i.subscription_id AS subscription_id, "
        "i.visibility AS visibility, i.owner_sender_id AS owner_sender_id, "
        "i.frequency AS frequency, i.params_json AS params_json "
        "FROM subscription_items i "
        "JOIN subscriptions s ON s.id = i.subscription_id "
        f"WHERE {_ACTIVE_SUBSCRIPTION_SQL} AND s.umo = ? AND s.scope = ? "
        f"AND i.provider_id = ? AND {_ACTIVE_ITEM_SQL} "
        "AND (i.visibility = 'group' "
        "OR (i.visibility = 'self_only' AND i.owner_sender_id = ?)) "
        "ORDER BY CASE WHEN i.visibility = 'self_only' THEN 0 ELSE 1 END, i.id ASC"
    )
    rows = conn.execute(sql, (umo, scope, pid, sender_id)).fetchall()
    items: list[dict] = []
    for row in rows:
        items.append(
            {
                "id": row["id"],
                "subscription_id": row["subscription_id"],
                "visibility": row["visibility"],
                "owner_sender_id": row["owner_sender_id"],
                "frequency": row["frequency"],
                "params": _item_params(row),
            }
        )
    return items
