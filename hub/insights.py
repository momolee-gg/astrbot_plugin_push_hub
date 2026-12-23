"""WebUI 订阅管理 / 投递日志 / 统计页的只读查询与汇总。

纯查询函数（只读 db.query，不写库、不写审计），供 main.py 的 Web API 调用与单测：
  - overview_subscriptions：订阅总览（主体 + 订阅项 + 汇总 + 过滤）
  - query_delivery_logs：投递日志（过滤 + 分页 + 汇总）
  - overview_stats：统计概览（总量 / 内容源 / 近 N 天 / 错误 / 最近失败）
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any

from . import i18n
from .db import DELIVERY_CONTENT_TEXT_MAX_LEN
from .models import FREQUENCIES
from .permissions import is_blocked, scope_from_umo
from .planner import parse_variant_params, provider_for
from .subscription import format_params, format_schedule

# 文案经 hub.i18n.t(key, 默认中文) 输出（当前仅中文占位；后续接入多语言只需替换 i18n 实现）
_STATUS_LABELS = {
    "sent": i18n.t("insights.status.sent", "成功"),
    "failed": i18n.t("insights.status.failed", "失败"),
    "pending": i18n.t("insights.status.pending", "投递中"),
}
# 日志页内容展示截断上限与快照入库上限同源（db 常量）
_CONTENT_TEXT_MAX_LEN = DELIVERY_CONTENT_TEXT_MAX_LEN
_CONTENT_PREVIEW_MAX_LEN = 80
_IMAGE_PREVIEW_TEXT = "🖼 图片消息"
_WHITESPACE_RE = re.compile(r"\s+")


def _delivery_content_fields(row: Any) -> dict:
    """从日志行提取消息内容快照；无快照时回退 content_cache 的 payload。

    返回 content_text（截断 2000）/ content_preview（单行前 80）/ has_image /
    content_image_path（原始路径，由 Web 层转 data URL 后剔除）。
    """
    cache_payload: dict = {}
    try:
        raw_payload = row["cache_payload_json"]
    except (IndexError, KeyError):
        raw_payload = None
    if raw_payload:
        try:
            parsed_payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            parsed_payload = None
        if isinstance(parsed_payload, dict):
            cache_payload = parsed_payload

    raw_text = str(row["content_text"] or "")
    if not raw_text:
        fallback_text = cache_payload.get("text")
        if fallback_text:
            raw_text = str(fallback_text)
    content_text = raw_text[:_CONTENT_TEXT_MAX_LEN]

    image_path = str(row["content_image_path"] or "")
    if not image_path:
        fallback_image = cache_payload.get("image_path")
        if fallback_image:
            image_path = str(fallback_image)
    has_image = bool(image_path)

    collapsed = _WHITESPACE_RE.sub(" ", content_text).strip()
    if collapsed:
        content_preview = collapsed
        if len(content_preview) > _CONTENT_PREVIEW_MAX_LEN:
            content_preview = content_preview[:_CONTENT_PREVIEW_MAX_LEN] + "…"
    elif has_image:
        content_preview = _IMAGE_PREVIEW_TEXT
    else:
        content_preview = ""

    return {
        "content_text": content_text,
        "content_preview": content_preview,
        "has_image": has_image,
        "content_image_path": image_path,
    }


def _escape_like(text: str) -> str:
    """转义 SQLite LIKE 通配符（配合 ESCAPE '\\' 使用）。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _provider_name(registry: Any, provider_id: str) -> str:
    provider = provider_for(registry, provider_id)
    name = getattr(provider, "name", None) if provider is not None else None
    return str(name or provider_id)


def _registry_providers(registry: Any) -> list[dict]:
    """registry 中全部内容源（供筛选下拉），按 id 升序。"""
    if registry is None:
        return []
    all_fn = getattr(registry, "all", None)
    providers: list[Any] = []
    if callable(all_fn):
        try:
            providers = list(all_fn() or [])
        except Exception:
            providers = []
    else:
        try:
            providers = list(registry)
        except Exception:
            providers = []
    out: list[dict] = []
    for provider in providers:
        pid = str(getattr(provider, "id", "") or "")
        if not pid:
            continue
        name = str(getattr(provider, "name", "") or pid)
        out.append({"id": pid, "name": name})
    out.sort(key=lambda entry: entry["id"])
    return out


def _parse_params(raw: Any) -> dict:
    """JSON 对象参数解析（复用 planner.parse_variant_params，非法返回空 dict）。"""
    return parse_variant_params(raw) or {}


def _parse_weekdays(raw: Any) -> list[int]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    out: list[int] = []
    for entry in parsed:
        if isinstance(entry, bool):
            continue
        try:
            day = int(entry)
        except (TypeError, ValueError):
            continue
        if day not in out:
            out.append(day)
    return out


def _is_blocked_subject(umo: str, prefs: Any) -> bool:
    """订阅主体会话是否命中黑名单（判定复用 permissions.is_blocked；prefs 缺失视为未拉黑）。"""
    return prefs is not None and is_blocked(umo, prefs)


def _subject_status_label(status: str, blocked: bool) -> str:
    """订阅主体状态标签（黑名单优先）：订阅管理列表与统计页共用同一判定。"""
    if blocked:
        return i18n.t("insights.subject.blocked", "黑名单")
    if status == "active":
        return i18n.t("insights.subject.active", "生效中")
    return i18n.t("insights.subject.paused", "已暂停")


def _item_status_label(cancelled: bool, paused: bool) -> str:
    """订阅项状态标签：退订 / 已暂停 / 有效。"""
    if cancelled:
        return i18n.t("insights.item.cancelled", "退订")
    if paused:
        return i18n.t("insights.item.paused", "已暂停")
    return i18n.t("insights.item.active", "有效")


def _visibility_label(visibility: str, scope: str = "") -> str:
    """订阅项可见性标签：私聊会话的会话级项（visibility=group）显示为「本私聊」。"""
    if visibility == "group":
        if str(scope or "") == "private":
            return "本私聊"
        return "群级"
    if visibility == "self_only":
        return "仅自己可见"
    return visibility


def _build_item(row: Any, registry: Any, last_delivery: dict, scope: str = "") -> dict:
    provider_id = str(row["provider_id"] or "")
    provider = provider_for(registry, provider_id)
    provider_name = _provider_name(registry, provider_id)
    params = _parse_params(row["params_json"])
    frequency = str(row["frequency"] or "daily")
    weekdays = _parse_weekdays(row["weekdays_json"])
    time_hhmm = str(row["time_hhmm"] or "")
    enabled = bool(row["enabled"])
    cancelled_at = row["cancelled_at"]
    cancelled = bool(cancelled_at)
    paused = (not cancelled) and ((not enabled) or frequency == "off")
    status_label = _item_status_label(cancelled, paused)
    visibility = str(row["visibility"] or "group")
    visibility_label = _visibility_label(visibility, scope)
    params_text = format_params(provider, params)
    return {
        "id": row["id"],
        "subscription_id": row["subscription_id"],
        "provider_id": provider_id,
        "provider_name": provider_name,
        "params": params,
        "params_text": params_text,
        "frequency": frequency,
        "weekdays": weekdays,
        "time_hhmm": time_hhmm,
        "schedule_text": format_schedule(frequency, weekdays, time_hhmm),
        "enabled": enabled,
        "paused": paused,
        "cancelled": cancelled,
        "cancelled_at": cancelled_at,
        "status_label": status_label,
        "visibility": visibility,
        "visibility_label": visibility_label,
        "owner_sender_id": row["owner_sender_id"],
        "created_at": row["created_at"] or "",
        "updated_at": row["updated_at"] or "",
        "last_delivery": last_delivery.get(row["id"]),
    }


_DEFAULT_BOOL_OPTIONS = (
    {"label": "是", "value": True},
    {"label": "否", "value": False},
)


def _param_options(spec: Any) -> list[dict]:
    """ParamSpec.options 归一化为 [{"label","value"}]；bool 型缺省给是/否。"""
    spec_type = str(getattr(spec, "type", "text") or "text")
    options: list[dict] = []
    for option in getattr(spec, "options", None) or []:
        if isinstance(option, dict):
            if "value" not in option:
                continue
            raw_value = option.get("value")
            if spec_type == "bool":
                value: Any = raw_value
                if isinstance(value, str):
                    lowered = value.strip().lower()
                    value = True if lowered in ("true", "1", "yes", "y", "是") else False
                else:
                    value = bool(value)
            else:
                value = str(raw_value).strip()
                if not value:
                    continue
            raw_label = option.get("label")
            label = str(raw_label if raw_label not in (None, "") else value).strip()
            options.append({"label": label or str(value), "value": value})
        else:
            text = str(option).strip()
            if not text:
                continue
            options.append({"label": text, "value": text})
    if spec_type == "bool" and not options:
        return [dict(entry) for entry in _DEFAULT_BOOL_OPTIONS]
    return options


def _schedule_weekdays(schedule: Any) -> list[int]:
    raw = getattr(schedule, "weekdays", None) or []
    out: list[int] = []
    for entry in raw:
        if isinstance(entry, bool):
            continue
        try:
            day = int(entry)
        except (TypeError, ValueError):
            continue
        if 1 <= day <= 7 and day not in out:
            out.append(day)
    return out


def _jsonable_events(raw_events: Any) -> list:
    events: list = []
    for event in raw_events or []:
        if event is None or isinstance(event, (str, int, float, bool)):
            events.append(event)
        elif isinstance(event, dict):
            events.append(dict(event))
        else:
            name = getattr(event, "name", None)
            events.append(str(name if name is not None else event))
    return events


def build_provider_schema(provider: Any) -> dict:
    """内容源参数表单声明（只读）：params / 默认调度 / 事件 / 频率选项。"""
    pid = str(getattr(provider, "id", "") or "")
    name = str(getattr(provider, "name", "") or pid)
    params: list[dict] = []
    for spec in list(getattr(provider, "params", None) or []):
        spec_name = str(getattr(spec, "name", "") or "")
        spec_label = str(getattr(spec, "label", "") or spec_name)
        entry: dict[str, Any] = {
            "name": spec_name,
            "label": spec_label,
            "type": str(getattr(spec, "type", "text") or "text"),
            "options": _param_options(spec),
            "default": getattr(spec, "default", None),
            "required": bool(getattr(spec, "required", True)),
            "hint": str(getattr(spec, "hint", "") or ""),
        }
        groups = getattr(spec, "groups", None)
        if isinstance(groups, dict) and groups:
            entry["groups"] = dict(groups)
        params.append(entry)
    schedule = getattr(provider, "default_schedule", None)
    frequency = str(getattr(schedule, "frequency", "daily") or "daily").strip().lower()
    if frequency not in FREQUENCIES:
        frequency = "daily"
    time_hhmm = str(getattr(schedule, "time_hhmm", "08:00") or "08:00")
    events = _jsonable_events(getattr(provider, "events", None))
    frequency_options = [
        {"label": "每天", "value": "daily"},
        {"label": "每周", "value": "weekly"},
    ]
    if events:
        frequency_options.append({"label": "仅事件触发", "value": "event"})
    frequency_options.append({"label": "暂停", "value": "off"})
    return {
        "id": pid,
        "name": name,
        "description": str(getattr(provider, "description", "") or ""),
        "params": params,
        "default_schedule": {
            "frequency": frequency,
            "time_hhmm": time_hhmm,
            "weekdays": _schedule_weekdays(schedule),
        },
        "events": events,
        "frequency_options": frequency_options,
    }


def build_item_payload(item: Any, provider: Any, subscription: Any = None) -> dict:
    """订阅项配置页使用的单项完整结构（含 provider_name 与订阅主体 umo）。"""
    provider_id = str(getattr(item, "provider_id", "") or "")
    provider_name = (
        str(getattr(provider, "name", "") or provider_id)
        if provider is not None
        else provider_id
    )
    params = getattr(item, "params", None)
    params = params if isinstance(params, dict) else {}
    frequency = str(getattr(item, "frequency", "daily") or "daily")
    weekdays = list(getattr(item, "weekdays", None) or [])
    time_hhmm = str(getattr(item, "time_hhmm", "") or "")
    enabled = bool(getattr(item, "enabled", True))
    cancelled_at = getattr(item, "cancelled_at", None)
    cancelled = bool(cancelled_at)
    paused = (not cancelled) and ((not enabled) or frequency == "off")
    visibility = str(getattr(item, "visibility", "group") or "group")
    umo = ""
    scope = ""
    if subscription is not None:
        umo = str(
            getattr(subscription, "umo", None)
            or getattr(subscription, "identity", None)
            or ""
        )
        scope = str(getattr(subscription, "scope", "") or "")
    if not scope and umo:
        scope = scope_from_umo(umo)
    visibility_label = _visibility_label(visibility, scope)
    return {
        "id": getattr(item, "id", None),
        "subscription_id": getattr(item, "subscription_id", None),
        "provider_id": provider_id,
        "provider_name": provider_name,
        "umo": umo,
        "params": params,
        "params_text": format_params(provider, params),
        "frequency": frequency,
        "weekdays": weekdays,
        "time_hhmm": time_hhmm,
        "schedule_text": format_schedule(frequency, weekdays, time_hhmm),
        "enabled": enabled,
        "paused": paused,
        "visibility": visibility,
        "visibility_label": visibility_label,
        "owner_sender_id": getattr(item, "owner_sender_id", None),
        "cancelled": cancelled,
        "cancelled_at": cancelled_at,
        "created_at": getattr(item, "created_at", "") or "",
        "updated_at": getattr(item, "updated_at", "") or "",
    }


def build_subscription_payload(
    subscription: Any, item: Any = None, prefs: Any = None
) -> dict:
    """订阅项所属订阅主体信息：scope / status 中文标签与黑名单状态。"""
    if subscription is not None:
        sid = getattr(subscription, "id", None)
        umo = str(
            getattr(subscription, "umo", None)
            or getattr(subscription, "identity", None)
            or ""
        )
        identity = str(
            getattr(subscription, "identity", None)
            or getattr(subscription, "umo", None)
            or ""
        )
        scope = str(getattr(subscription, "scope", "") or "") or scope_from_umo(umo)
        display_name = getattr(subscription, "display_name", None)
        status = str(getattr(subscription, "status", "") or "paused")
    else:
        sid = getattr(item, "subscription_id", None)
        umo = ""
        identity = ""
        scope = "group"
        display_name = None
        status = "paused"
    blocked = _is_blocked_subject(umo, prefs)
    return {
        "id": sid,
        "umo": umo,
        "identity": identity,
        "scope": scope,
        "scope_label": "群聊" if scope == "group" else "私聊",
        "display_name": display_name,
        "status": status,
        "status_label": _subject_status_label(status, blocked),
        "blocked": blocked,
    }


def build_item_detail(
    item: Any, provider: Any, subscription: Any, prefs: Any = None
) -> dict:
    """订阅项配置读取 / 修改响应的统一结构：{item, provider, subscription}。"""
    return {
        "item": build_item_payload(item, provider, subscription),
        "provider": build_provider_schema(provider),
        "subscription": build_subscription_payload(subscription, item, prefs),
    }


def paginate(
    total: int,
    page: Any = 1,
    page_size: Any = None,
    *,
    default_size: int = 20,
    max_size: int = 100,
) -> tuple[int, int, int]:
    """通用分页计算，返回 (page, page_size, pages)。

    - page：非数字/None 或 <= 0 回退 1；越界 page 保持请求值。
    - page_size：非数字/None 或 <= 0 回退 default_size；超过 max_size 截断为 max_size。
    - pages：max(1, ceil(total / page_size))，total <= 0 时为 1。
    """
    try:
        page_int = int(page)
    except (TypeError, ValueError):
        page_int = 1
    page_int = max(1, page_int)
    try:
        size_int = int(page_size)
    except (TypeError, ValueError):
        size_int = default_size
    if size_int <= 0:
        size_int = default_size
    size_int = min(max(1, int(size_int)), max_size)
    total_int = max(0, int(total))
    pages = max(1, (total_int + size_int - 1) // size_int)
    return page_int, size_int, pages


def overview_subscriptions(
    db: Any,
    registry: Any,
    prefs: Any = None,
    *,
    search: str = "",
    provider_id: str = "",
    status: str = "all",
    page: Any = 1,
    page_size: Any = 10,
    session_names: dict[str, dict] | None = None,
) -> dict:
    """订阅总览：主体 + 订阅项 + 汇总 + 过滤（summary 始终基于未过滤全量）+ 主体分页。

    订阅项按 id 倒序（新项在前）；分页作用于过滤后的订阅主体，顶层平铺 items 仅包含当前页主体。
    session_names 由调用方采集（sessions.resolve_session_names）：非空时补充 session_name 等展示字段，
    默认 None 时与历史行为一致（display_name 原样输出，不改变其语义）。
    """
    search_text = str(search or "").strip().lower()
    provider_filter = str(provider_id or "").strip()
    status_filter = str(status or "all").strip().lower() or "all"
    if status_filter not in ("all", "active", "paused", "blocked"):
        status_filter = "all"

    sub_rows = db.query("SELECT * FROM subscriptions ORDER BY id")
    sub_by_id = {row["id"]: row for row in sub_rows}

    # 黑名单主体 id 集合（is_blocked 基于 prefs；订阅主体表规模小，先算出集合供 summary 排除）
    blocked_ids: set[Any] = set()
    for sub_row in sub_rows:
        umo = str(sub_row["umo"] or sub_row["identity"] or "")
        if _is_blocked_subject(umo, prefs):
            blocked_ids.add(sub_row["id"])

    # summary（基于未过滤的全量数据；paused + active + cancelled == items）
    total_subs = len(sub_rows)
    count_row = db.query(
        "SELECT COUNT(*) AS items, "
        "COALESCE(SUM(CASE WHEN cancelled_at IS NOT NULL AND cancelled_at <> '' "
        "THEN 1 ELSE 0 END), 0) AS cancelled "
        "FROM subscription_items"
    )[0]
    total_items = int(count_row["items"] or 0)
    cancelled_items = int(count_row["cancelled"] or 0)
    active_sql = (
        "SELECT COUNT(*) AS cnt FROM subscription_items i "
        "JOIN subscriptions s ON s.id = i.subscription_id "
        "WHERE s.status = 'active' AND i.enabled <> 0 "
        "AND COALESCE(i.frequency, '') <> 'off' "
        "AND (i.cancelled_at IS NULL OR i.cancelled_at = '')"
    )
    active_args: list[Any] = []
    if blocked_ids:
        placeholders = ",".join("?" for _ in blocked_ids)
        active_sql += f" AND s.id NOT IN ({placeholders})"
        active_args = list(blocked_ids)
    active_row = db.query(active_sql, tuple(active_args))
    active_items = int(active_row[0]["cnt"] or 0) if active_row else 0
    summary = {
        "subscriptions": total_subs,
        "items": total_items,
        "active_items": active_items,
        "paused_items": total_items - cancelled_items - active_items,
        "cancelled_items": cancelled_items,
        "blocked": len(blocked_ids),
    }

    # 订阅项查询尽量下推：provider_id 过滤入库；状态为 blocked/active 时主体已可先筛出
    item_where: list[str] = []
    item_args: list[Any] = []
    skip_items = False
    if status_filter in ("blocked", "active"):
        if status_filter == "blocked":
            candidate_ids = [sid for sid in sub_by_id if sid in blocked_ids]
        else:
            candidate_ids = [
                sid
                for sid, sub_row in sub_by_id.items()
                if sid not in blocked_ids and str(sub_row["status"] or "paused") == "active"
            ]
        if candidate_ids:
            placeholders = ",".join("?" for _ in candidate_ids)
            item_where.append(f"subscription_id IN ({placeholders})")
            item_args.extend(candidate_ids)
        else:
            skip_items = True
    if provider_filter:
        item_where.append("provider_id = ?")
        item_args.append(provider_filter)
    item_rows: list[Any] = []
    if not skip_items:
        item_sql = "SELECT * FROM subscription_items"
        if item_where:
            item_sql += " WHERE " + " AND ".join(item_where)
        item_sql += " ORDER BY id DESC"
        item_rows = db.query(item_sql, tuple(item_args))

    # 先构建不含 last_delivery 的订阅项（last_delivery 仅对当前页订阅项查询）
    items_by_sub: dict[Any, list[dict]] = {}
    for row in item_rows:
        sub_row_for_scope = sub_by_id.get(row["subscription_id"])
        if sub_row_for_scope is None:
            continue
        item_scope = str(sub_row_for_scope["scope"] or "")
        if not item_scope:
            item_scope = scope_from_umo(
                str(sub_row_for_scope["umo"] or sub_row_for_scope["identity"] or "")
            )
        payload = _build_item(row, registry, {}, item_scope)
        items_by_sub.setdefault(row["subscription_id"], []).append(payload)

    filtered_subscriptions: list[dict] = []
    for sub_row in sub_rows:
        sid = sub_row["id"]
        umo = str(sub_row["umo"] or sub_row["identity"] or "")
        identity = str(sub_row["identity"] or sub_row["umo"] or "")
        scope = str(sub_row["scope"] or "") or scope_from_umo(umo)
        blocked = _is_blocked_subject(umo, prefs)
        sub_status = str(sub_row["status"] or "paused")
        status_label = _subject_status_label(sub_status, blocked)
        display_name = sub_row["display_name"]

        name_info = session_names.get(umo) if isinstance(session_names, dict) else None
        if not isinstance(name_info, dict):
            name_info = {}
        raw_members = name_info.get("members")
        session_members = (
            [str(member) for member in raw_members if str(member).strip()]
            if isinstance(raw_members, (list, tuple))
            else []
        )
        try:
            session_member_count = int(name_info.get("member_count") or 0)
        except (TypeError, ValueError):
            session_member_count = 0
        if session_member_count < len(session_members):
            session_member_count = len(session_members)
        if display_name:
            session_name = str(display_name)
            session_name_source = "display"
        else:
            session_name = str(name_info.get("name") or "")
            session_name_source = str(name_info.get("source") or "") if session_name else ""

        items = list(items_by_sub.get(sid, []))
        if provider_filter:
            items = [it for it in items if it["provider_id"] == provider_filter]
            if not items:
                continue

        active_count = 0
        if not blocked and sub_status == "active":
            for it in items:
                if it["cancelled"]:
                    continue
                if it["enabled"] and it["frequency"] != "off":
                    active_count += 1
        cancelled_count = sum(1 for it in items if it["cancelled"])

        if search_text:
            candidates: list[Any] = [
                umo,
                identity,
                display_name or "",
                session_name,
                *session_members,
            ]
            for it in items:
                candidates.extend(
                    [
                        it["provider_id"],
                        it["provider_name"],
                        it["params_text"],
                        it["schedule_text"],
                    ]
                )
            if not any(search_text in str(value).lower() for value in candidates):
                continue

        if status_filter == "blocked":
            if not blocked:
                continue
        elif status_filter == "active":
            if blocked or sub_status != "active" or active_count == 0:
                continue
        elif status_filter == "paused":
            if blocked or (sub_status == "active" and active_count > 0):
                continue
            if len(items) - cancelled_count <= 0:
                continue

        filtered_subscriptions.append(
            {
                "id": sid,
                "umo": umo,
                "identity": identity,
                "scope": scope,
                "scope_label": "群聊" if scope == "group" else "私聊",
                "display_name": display_name,
                "session_name": session_name,
                "session_name_source": session_name_source,
                "session_members": session_members,
                "session_member_count": session_member_count,
                "status": sub_status,
                "status_label": status_label,
                "blocked": blocked,
                "created_by": sub_row["created_by"],
                "created_at": sub_row["created_at"] or "",
                "updated_at": sub_row["updated_at"] or "",
                "item_count": len(items),
                "active_item_count": active_count,
                "cancelled_item_count": cancelled_count,
                "items": items,
            }
        )

    total = len(filtered_subscriptions)
    page, page_size, pages = paginate(total, page, page_size, default_size=10)
    start = (page - 1) * page_size
    subscriptions = filtered_subscriptions[start : start + page_size]

    # 当前页订阅项的最近一次投递：每条 item_id 取 scheduled_date DESC, id DESC 的第一条。
    # 两段式利用 (item_id, scheduled_date) 索引：先 MAX(scheduled_date)，再取该日最大 id。
    page_item_ids: list[Any] = []
    for sub in subscriptions:
        for it in sub["items"]:
            page_item_ids.append(it["id"])
    if page_item_ids:
        placeholders = ",".join("?" for _ in page_item_ids)
        delivery_rows = db.query(
            "SELECT dl.item_id AS item_id, dl.status AS status, "
            "dl.scheduled_date AS scheduled_date, dl.sent_at AS sent_at "
            "FROM delivery_log dl JOIN ("
            "SELECT item_id, MAX(scheduled_date) AS max_date FROM delivery_log "
            f"WHERE item_id IN ({placeholders}) GROUP BY item_id"
            ") latest ON latest.item_id = dl.item_id "
            "AND latest.max_date = dl.scheduled_date "
            "WHERE dl.id = ("
            "SELECT d2.id FROM delivery_log d2 "
            "WHERE d2.item_id = dl.item_id "
            "AND d2.scheduled_date = dl.scheduled_date "
            "ORDER BY d2.id DESC LIMIT 1"
            ")",
            tuple(page_item_ids),
        )
        page_last_delivery: dict[Any, dict] = {}
        for delivery_row in delivery_rows:
            page_last_delivery[delivery_row["item_id"]] = {
                "status": delivery_row["status"],
                "scheduled_date": delivery_row["scheduled_date"],
                "sent_at": delivery_row["sent_at"],
            }
        for sub in subscriptions:
            for it in sub["items"]:
                it["last_delivery"] = page_last_delivery.get(it["id"])

    flat_items: list[dict] = []
    for sub in subscriptions:
        sid = sub["id"]
        umo = sub["umo"]
        display_name = sub["display_name"]
        session_name = sub["session_name"]
        for it in sub["items"]:
            flat = dict(it)
            flat["subscription_id"] = sid
            flat["umo"] = umo
            flat["display_name"] = display_name
            flat["session_name"] = session_name
            flat_items.append(flat)

    return {
        "subscriptions": subscriptions,
        "items": flat_items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "summary": summary,
        "providers": _registry_providers(registry),
    }


def _build_log_entry(row: Any, registry: Any) -> dict:
    """由日志行（含 sub_umo/sub_identity/item_params_json/cache_payload_json）构建日志条目。"""
    pid = str(row["provider_id"] or "")
    provider = provider_for(registry, pid)
    provider_name = _provider_name(registry, pid)
    umo = row["sub_umo"] if row["sub_umo"] is not None else row["sub_identity"]
    parsed_params = parse_variant_params(row["item_params_json"])
    params_text = format_params(provider, parsed_params) if parsed_params else ""
    raw_status = str(row["status"] or "")
    return {
        "id": row["id"],
        "item_id": row["item_id"],
        "provider_id": pid,
        "provider_name": provider_name,
        "target_identity": row["target_identity"],
        "content_key": row["content_key"],
        "scheduled_date": row["scheduled_date"],
        "status": raw_status,
        "status_label": _STATUS_LABELS.get(raw_status, raw_status),
        "attempts": int(row["attempts"] or 0),
        "next_retry_at": row["next_retry_at"],
        "error": row["error"],
        "sent_at": row["sent_at"],
        "umo": umo,
        "params_text": params_text,
        **_delivery_content_fields(row),
    }


def _fetch_log_rows_by_ids(db: Any, ids: list[Any]) -> list[Any]:
    """按 id 集合取当前页日志行（content_cache 仅对当前页行 JOIN），保持日志排序。"""
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    sql = (
        "SELECT dl.*, "
        "s.umo AS sub_umo, s.identity AS sub_identity, "
        "i.params_json AS item_params_json, "
        "cc.payload_json AS cache_payload_json "
        "FROM delivery_log dl "
        "LEFT JOIN subscription_items i ON i.id = dl.item_id "
        "LEFT JOIN subscriptions s ON s.id = i.subscription_id "
        "LEFT JOIN content_cache cc ON cc.content_key = dl.content_key "
        f"WHERE dl.id IN ({placeholders}) "
        "ORDER BY dl.scheduled_date DESC, dl.id DESC"
    )
    return db.query(sql, tuple(ids))


def query_delivery_logs(
    db: Any,
    registry: Any,
    *,
    date_from: str = "",
    date_to: str = "",
    provider_id: str = "",
    status: str = "all",
    search: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """投递日志：条件过滤 + 分页 + 状态汇总（summary 基于过滤后不分页）。

    无搜索关键字时过滤 / 排序 / 分页 / 计数 / 状态汇总全部在 SQL 完成，content_cache
    仅对当前页行 JOIN；有关键字时先用 SQL 预过滤（LIKE ... ESCAPE + registry 匹配的
    provider_id IN），再保留 Python 过滤做最终判定，保证搜索结果与旧实现完全一致。
    """
    where: list[str] = []
    args: list[Any] = []
    date_from_text = str(date_from or "").strip()
    date_to_text = str(date_to or "").strip()
    provider_filter = str(provider_id or "").strip()
    status_text = str(status or "all").strip()
    if date_from_text:
        where.append("dl.scheduled_date >= ?")
        args.append(date_from_text)
    if date_to_text:
        where.append("dl.scheduled_date <= ?")
        args.append(date_to_text)
    if provider_filter:
        where.append("dl.provider_id = ?")
        args.append(provider_filter)
    if status_text and status_text.lower() != "all":
        where.append("dl.status = ?")
        args.append(status_text)

    search_text = str(search or "").strip().lower()
    page_int, size_int, _ = paginate(0, page, page_size, default_size=20)
    offset = (page_int - 1) * size_int
    status_counts = {"sent": 0, "failed": 0, "pending": 0}

    if not search_text:
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        total = 0
        count_rows = db.query(
            "SELECT dl.status AS status, COUNT(*) AS cnt FROM delivery_log dl"
            + where_sql
            + " GROUP BY dl.status",
            tuple(args),
        )
        for count_row in count_rows:
            count = int(count_row["cnt"] or 0)
            total += count
            status = str(count_row["status"] or "")
            if status in status_counts:
                status_counts[status] = count
        id_rows = db.query(
            "SELECT dl.id AS id FROM delivery_log dl"
            + where_sql
            + " ORDER BY dl.scheduled_date DESC, dl.id DESC LIMIT ? OFFSET ?",
            tuple(args) + (size_int, offset),
        )
        page_ids = [row["id"] for row in id_rows]
        logs = [
            _build_log_entry(row, registry) for row in _fetch_log_rows_by_ids(db, page_ids)
        ]
    else:
        like_pattern = "%" + _escape_like(search_text) + "%"
        search_clauses = [
            "py_lower(dl.target_identity) LIKE ? ESCAPE '\\'",
            "py_lower(COALESCE(s.umo, s.identity)) LIKE ? ESCAPE '\\'",
            "py_lower(dl.content_key) LIKE ? ESCAPE '\\'",
            "py_lower(dl.error) LIKE ? ESCAPE '\\'",
            "py_lower(dl.provider_id) LIKE ? ESCAPE '\\'",
        ]
        search_args: list[Any] = [like_pattern] * 5
        # provider_name 来自 registry（不是数据库字段）：算出 name 匹配的 provider_id 集合并
        # 以 provider_id IN (...) 加入 OR；provider_name 回退为 provider_id 的情况已由
        # provider_id LIKE 覆盖。
        matched_provider_ids = [
            entry["id"]
            for entry in _registry_providers(registry)
            if search_text in entry["name"].lower()
        ]
        if matched_provider_ids:
            placeholders = ",".join("?" for _ in matched_provider_ids)
            search_clauses.append(f"dl.provider_id IN ({placeholders})")
            search_args.extend(matched_provider_ids)
        search_sql = " OR ".join(search_clauses)
        if where:
            candidate_where = " AND ".join(where) + " AND (" + search_sql + ")"
        else:
            candidate_where = "(" + search_sql + ")"
        candidate_rows = db.query(
            "SELECT dl.*, s.umo AS sub_umo, s.identity AS sub_identity, "
            "i.params_json AS item_params_json "
            "FROM delivery_log dl "
            "LEFT JOIN subscription_items i ON i.id = dl.item_id "
            "LEFT JOIN subscriptions s ON s.id = i.subscription_id "
            "WHERE " + candidate_where + " "
            "ORDER BY dl.scheduled_date DESC, dl.id DESC",
            tuple(args) + tuple(search_args),
        )
        total = 0
        page_ids: list[Any] = []
        for row in candidate_rows:
            pid = str(row["provider_id"] or "")
            provider_name = _provider_name(registry, pid)
            umo = row["sub_umo"] if row["sub_umo"] is not None else row["sub_identity"]
            raw_status = str(row["status"] or "")
            candidates = [
                row["target_identity"],
                umo,
                row["content_key"],
                row["error"],
                pid,
                provider_name,
            ]
            if not any(search_text in str(value or "").lower() for value in candidates):
                continue
            if raw_status in status_counts:
                status_counts[raw_status] += 1
            if offset <= total < offset + size_int:
                page_ids.append(row["id"])
            total += 1
        logs = [
            _build_log_entry(row, registry) for row in _fetch_log_rows_by_ids(db, page_ids)
        ]

    summary = {"total": total, **status_counts}
    page_final, size_final, pages = paginate(total, page_int, size_int, default_size=20)
    return {
        "logs": logs,
        "total": total,
        "page": page_final,
        "page_size": size_final,
        "pages": pages,
        "summary": summary,
        "providers": _registry_providers(registry),
    }


def _success_rate(sent: int, failed: int) -> float:
    denominator = sent + failed
    if denominator <= 0:
        return 0.0
    return round(sent / denominator * 100, 1)


def _status_counts(
    db: Any, where_sql: str = "", args: tuple = ()
) -> tuple[int, dict[str, int]]:
    rows = db.query(
        "SELECT status, COUNT(*) AS cnt FROM delivery_log" + where_sql + " GROUP BY status",
        args,
    )
    counts = {"sent": 0, "failed": 0, "pending": 0}
    total = 0
    for row in rows:
        count = int(row["cnt"] or 0)
        total += count
        status = str(row["status"] or "")
        if status in counts:
            counts[status] = count
    return total, counts


def overview_stats(
    db: Any, registry: Any, *, days: int = 7, today: Any = None, prefs: Any = None
) -> dict:
    """统计概览：投递总量 / 内容源 / 近 N 天趋势 / 错误 Top5 / 最近失败。

    active_items 口径与 overview_subscriptions 一致：订阅主体 active、项未退订
    （cancelled_at IS NULL）、enabled=1、frequency != 'off'，且会话未被 blocked_targets 拉黑；
    subscriptions 为全部订阅主体数（与 overview_subscriptions.summary.subscriptions
    同口径，含仅剩已退订项 / 无项的历史主体）；
    items 为当前（未退订）项数口径，cancelled_items 为已退订项总数。
    """
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        days_int = 7
    days_int = max(1, min(days_int, 30))

    if isinstance(today, datetime):
        today_date = today.date()
    elif isinstance(today, date):
        today_date = today
    elif isinstance(today, str):
        try:
            today_date = date.fromisoformat(today.strip()[:10])
        except ValueError:
            today_date = date.today()
    else:
        today_date = date.today()
    today_iso = today_date.isoformat()

    # 总量与今日按状态计数合并为一次扫描（覆盖索引 idx_delivery_status_date）
    status_counts: dict[str, int] = {"sent": 0, "failed": 0, "pending": 0}
    today_counts: dict[str, int] = {"sent": 0, "failed": 0, "pending": 0}
    deliveries = 0
    today_total = 0
    status_rows = db.query(
        "SELECT status, COUNT(*) AS cnt, "
        "SUM(CASE WHEN scheduled_date = ? THEN 1 ELSE 0 END) AS today_cnt "
        "FROM delivery_log GROUP BY status",
        (today_iso,),
    )
    for row in status_rows:
        count = int(row["cnt"] or 0)
        today_count = int(row["today_cnt"] or 0)
        deliveries += count
        today_total += today_count
        status = str(row["status"] or "")
        if status in status_counts:
            status_counts[status] = count
            today_counts[status] = today_count
    sent = status_counts["sent"]
    failed = status_counts["failed"]
    pending = status_counts["pending"]
    totals = {
        "deliveries": deliveries,
        "sent": sent,
        "failed": failed,
        "pending": pending,
        "success_rate": _success_rate(sent, failed),
        "today": today_total,
        "today_sent": today_counts["sent"],
        "today_failed": today_counts["failed"],
    }

    # 订阅主体数与 overview_subscriptions.summary.subscriptions 同口径：全部主体
    sub_rows = db.query("SELECT COUNT(*) AS cnt FROM subscriptions")
    sub_count = int(sub_rows[0]["cnt"] or 0) if sub_rows else 0
    item_rows = db.query(
        "SELECT COUNT(*) AS cnt FROM subscription_items WHERE cancelled_at IS NULL"
    )
    item_count = int(item_rows[0]["cnt"] or 0) if item_rows else 0
    cancelled_rows = db.query(
        "SELECT COUNT(*) AS cnt FROM subscription_items WHERE cancelled_at IS NOT NULL"
    )
    cancelled_count = int(cancelled_rows[0]["cnt"] or 0) if cancelled_rows else 0
    active_rows = db.query(
        "SELECT s.umo AS umo, s.identity AS identity, COUNT(*) AS cnt "
        "FROM subscription_items i "
        "JOIN subscriptions s ON s.id = i.subscription_id "
        "WHERE s.status = 'active' AND i.enabled = 1 AND i.frequency <> 'off' "
        "AND i.cancelled_at IS NULL "
        "GROUP BY s.id, s.umo, s.identity"
    )
    active_items = 0
    for row in active_rows:
        umo = str(row["umo"] or row["identity"] or "")
        if _is_blocked_subject(umo, prefs):
            continue
        active_items += int(row["cnt"] or 0)
    subscriptions = {
        "subscriptions": sub_count,
        "items": item_count,
        "active_items": active_items,
        "paused_items": item_count - active_items,
        "cancelled_items": cancelled_count,
    }

    provider_rows = db.query(
        "SELECT provider_id, COUNT(*) AS total, "
        "SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed, "
        "SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending, "
        "MAX(CASE WHEN status = 'sent' THEN sent_at END) AS last_sent_at "
        "FROM delivery_log NOT INDEXED GROUP BY provider_id "
        "ORDER BY total DESC, provider_id ASC"
    )
    providers: list[dict] = []
    for row in provider_rows:
        pid = str(row["provider_id"] or "")
        prov_sent = int(row["sent"] or 0)
        prov_failed = int(row["failed"] or 0)
        providers.append(
            {
                "provider_id": pid,
                "name": _provider_name(registry, pid),
                "total": int(row["total"] or 0),
                "sent": prov_sent,
                "failed": prov_failed,
                "pending": int(row["pending"] or 0),
                "success_rate": _success_rate(prov_sent, prov_failed),
                "last_sent_at": row["last_sent_at"],
            }
        )

    start_date = today_date - timedelta(days=days_int - 1)
    day_rows = db.query(
        "SELECT scheduled_date, COUNT(*) AS total, "
        "SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed, "
        "SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending "
        "FROM delivery_log WHERE scheduled_date >= ? AND scheduled_date <= ? "
        "GROUP BY scheduled_date",
        (start_date.isoformat(), today_iso),
    )
    by_date = {str(row["scheduled_date"]): row for row in day_rows}
    daily: list[dict] = []
    for offset in range(days_int):
        day_iso = (start_date + timedelta(days=offset)).isoformat()
        row = by_date.get(day_iso)
        daily.append(
            {
                "date": day_iso,
                "total": int(row["total"] or 0) if row is not None else 0,
                "sent": int(row["sent"] or 0) if row is not None else 0,
                "failed": int(row["failed"] or 0) if row is not None else 0,
                "pending": int(row["pending"] or 0) if row is not None else 0,
            }
        )

    error_rows = db.query(
        "SELECT COALESCE(NULLIF(TRIM(error), ''), '未知错误') AS err, COUNT(*) AS cnt "
        "FROM delivery_log WHERE status = 'failed' "
        "GROUP BY COALESCE(NULLIF(TRIM(error), ''), '未知错误') "
        "ORDER BY cnt DESC, err ASC LIMIT 5"
    )
    errors = [
        {"error": str(row["err"])[:120], "count": int(row["cnt"] or 0)}
        for row in error_rows
    ]

    failure_rows = db.query(
        "SELECT id, provider_id, target_identity, scheduled_date, error, attempts "
        "FROM delivery_log WHERE status = 'failed' "
        "ORDER BY scheduled_date DESC, id DESC LIMIT 5"
    )
    recent_failures = [
        {
            "id": row["id"],
            "provider_id": str(row["provider_id"] or ""),
            "provider_name": _provider_name(registry, str(row["provider_id"] or "")),
            "target_identity": row["target_identity"],
            "scheduled_date": row["scheduled_date"],
            "error": row["error"],
            "attempts": int(row["attempts"] or 0),
        }
        for row in failure_rows
    ]

    return {
        "days": days_int,
        "today": today_iso,
        "totals": totals,
        "subscriptions": subscriptions,
        "providers": providers,
        "daily": daily,
        "errors": errors,
        "recent_failures": recent_failures,
    }
