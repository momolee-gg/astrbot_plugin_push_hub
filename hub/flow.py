"""交互流程内核（M3 / M4 / M5-流程）。

职责：
  - 草稿持久化：flow_sessions 读写（(umo, sender_id) 主键、过期时间、模式）；
  - 步骤生成：参数步骤 + 调度步骤 + 确认步骤；订阅 / 修改 / 退订三类流程共用渲染器；
  - 状态机：前进 / 回退 / 重问 / 退出 / 超时 / 连续非法计数；控制词与输入优先级；
  - 文本驱动（session_waiter + SenderScopedFilter）与按钮驱动（button_action）。
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from astrbot.api import logger

from .config import Prefs
from .db import now_iso
from .flow_render import ButtonBuilder, ButtonRenderer, TextRenderer, allow_back
from .lark_probe import LarkGroupAdminProbe
from .models import (
    FREQUENCIES,
    GROUP_MESSAGE_TYPE,
    PLATFORM_LARK,
    RECEIVE_ID_TYPE_CHAT_ID,
    RECEIVE_ID_TYPE_OPEN_ID,
    Draft,
    Step,
    StepError,
    SubscriptionItem,
    normalize_time_hhmm,
    parse_bool_token,
    same_value,
)
from .permissions import (
    ROLE_MEMBER,
    ROLE_NONE,
    Actor,
    PermissionDecision,
    PermissionGuard,
    check_can_subscribe,
    check_item_limit,
    check_manage_item,
    check_manage_subscription,
    is_blocked,
    item_is_self_only_owned,
)
from .settings import provider_health, provider_values
from .subscription import (
    SubscriptionAlreadyExists,
    SubscriptionDenied,
    SubscriptionError,
    describe_item,
    format_params,
    format_schedule,
    normalize_params,
)

try:  # AstrBot v4.30+ 导出路径
    from astrbot.api.util import SessionFilter, session_waiter
except ImportError:  # pragma: no cover - 兼容旧版本
    from astrbot.core.utils.session_waiter import SessionFilter, session_waiter

try:
    from astrbot.api.event import MessageChain
except ImportError:  # pragma: no cover

    class MessageChain:  # type: ignore[no-redef]
        def __init__(self, chain=None):
            self.chain = list(chain or [])


try:
    from astrbot.api.message_components import ActionRow, Button, Plain
except ImportError:  # pragma: no cover - 旧版本无按钮组件时降级纯文本
    ActionRow = None  # type: ignore[assignment]
    Button = None  # type: ignore[assignment]

    class Plain:  # type: ignore[no-redef]
        def __init__(self, text=""):
            self.text = text


MENU_PAGE_SIZE = 12
GROUP_VALUE_PREFIX = "__group__:"

STEP_SRC = "src"
STEP_OP = "op"
STEP_ITEM = "item"
STEP_SCOPE = "scope"
STEP_FREQ = "freq"
STEP_WD = "wd"
STEP_TIME = "time"
STEP_CONFIRM = "confirm"
STEP_CONFLICT = "conflict"
STEP_USEL = "usel"
STEP_UCONFIRM = "uconfirm"

# 通用控制词（架构 §7.4.3）；输入优先级：控制词 → 序号 → 名称
CONTROL_WORDS: dict[str, str] = {
    "退出": "quit",
    "取消": "quit",
    "q": "quit",
    "返回": "back",
    "上一条": "back",
    "b": "back",
    "默认": "default",
    "d": "default",
    "重来": "restart",
    "帮助": "help",
    "?": "help",
}

_TOKEN_SPLIT_RE = re.compile(r"[,，、\s]+")
_CONFIRM_TOKENS = {"确认", "确定", "是", "y", "yes", "ok"}
_WEEKDAY_NAMES = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}
_FREQ_LABELS = {"daily": "每天", "weekly": "每周", "event": "仅事件触发", "off": "暂停"}
_COMMON_TIMES = ("07:00", "08:00", "09:00", "12:00", "18:00", "20:00")
_BUTTON_STYLES = ("default", "primary", "success", "danger")
# 交互 / 去重 / 卡片锁表容量上限（淘汰最旧条目）
_MAX_SEEN_INTERACTIONS = 500
# 原位刷新开关：打开时优先对同一张卡片做 CardKit 原位更新，
# 达到单卡上限或失败时回退发送新卡片。
_CARD_INPLACE_UPDATE_ENABLED = True
# 单张卡片最多原位更新次数：仅作异常兜底（极多步操作时防止无限累积）。
# 之前设为 3 会导致每 4 次点击就新建一张卡片，群聊刷屏并触发飞书「操作太频繁」；
# CardKit 实体卡通过递增 sequence 可连续原位刷新，普通流程 50 次足够走完全程。
_MAX_CARD_UPDATES_PER_CARD = 50
# 同一按钮（同一会话+发送人+相同 data）连点去重窗口（秒）
_BUTTON_DEDUP_WINDOW_SECONDS = 1.2
_MAX_RECENT_CLICKS = 500
# 同一张卡片两次 CardKit 更新的最小间隔（秒）、锁表上限与状态保活时长
_CARD_UPDATE_MIN_INTERVAL_SECONDS = 0.35
_MAX_CARD_UPDATE_LOCKS = 200
_CARD_STATE_TTL_SECONDS = 300.0
# 流程步骤缓存容量上限（按完整草稿内容指纹缓存，LRU 淘汰）
_STEPS_CACHE_MAX_ENTRIES = 512


def parse_control(text: str) -> str | None:
    """识别通用控制词；未命中返回 None。"""
    key = str(text or "").strip().lower()
    if not key:
        return None
    return CONTROL_WORDS.get(key)


def _iso_after(seconds: float) -> str:
    return (datetime.now() + timedelta(seconds=float(seconds))).isoformat(
        timespec="seconds"
    )


def _make_chain(components: list[Any]) -> Any:
    chain = MessageChain()
    chain.chain = list(components)
    return chain


def _actor_payload(actor: Actor | None) -> dict:
    if actor is None:
        return {}
    return {
        "umo": actor.umo,
        "sender_id": actor.sender_id,
        "scope": actor.scope,
        "is_platform_group_admin": actor.is_platform_group_admin,
        "group_probe_unavailable": actor.group_probe_unavailable,
    }


def _actor_from_payload(payload: Any) -> Actor | None:
    if not isinstance(payload, dict) or not payload.get("umo"):
        return None
    return Actor(
        umo=str(payload.get("umo") or ""),
        sender_id=str(payload.get("sender_id") or ""),
        scope=str(payload.get("scope") or "group"),
        is_platform_group_admin=bool(payload.get("is_platform_group_admin", False)),
        group_probe_unavailable=bool(payload.get("group_probe_unavailable", False)),
    )


class SenderScopedFilter(SessionFilter):
    """按 (umo, sender_id) 隔离等待会话。"""

    def filter(self, event: Any) -> str:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        sender = ""
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            try:
                sender = str(getter() or "")
            except Exception as exc:
                logger.debug(f"[推送中心][flow] 读取发送人失败: {exc}")
                sender = ""
        return f"{umo}::{sender}"


# ---------------------------------------------------------------------------
# 草稿持久化（flow_sessions）
# ---------------------------------------------------------------------------


def save_draft(db: Any, umo: str, sender_id: str, draft: Draft, *, expires_at: str) -> None:
    """保存或覆盖草稿（主键 (umo, sender_id)）。"""
    now = now_iso()
    db.execute(
        "INSERT INTO flow_sessions ("
        "umo, sender_id, flow_type, step_key, draft_json, mode, created_at, expires_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(umo, sender_id) DO UPDATE SET "
        "flow_type = excluded.flow_type, step_key = excluded.step_key, "
        "draft_json = excluded.draft_json, mode = excluded.mode, "
        "created_at = excluded.created_at, expires_at = excluded.expires_at",
        (
            str(umo or ""),
            str(sender_id or ""),
            draft.flow_type,
            draft.step_key,
            json.dumps(draft.to_dict(), ensure_ascii=False),
            draft.mode,
            now,
            str(expires_at),
        ),
    )


def load_draft(
    db: Any, umo: str, sender_id: str, *, now: str | None = None
) -> Draft | None:
    """读取草稿；已过期则删除该行并返回 None。"""
    rows = db.query(
        "SELECT * FROM flow_sessions WHERE umo = ? AND sender_id = ?",
        (str(umo or ""), str(sender_id or "")),
    )
    if not rows:
        return None
    row = rows[0]
    current = str(now or now_iso())
    if str(row["expires_at"] or "") < current:
        delete_draft(db, umo, sender_id)
        return None
    try:
        data = json.loads(row["draft_json"] or "{}")
    except (TypeError, ValueError):
        delete_draft(db, umo, sender_id)
        return None
    return Draft.from_dict(data)


def delete_draft(db: Any, umo: str, sender_id: str) -> None:
    db.execute(
        "DELETE FROM flow_sessions WHERE umo = ? AND sender_id = ?",
        (str(umo or ""), str(sender_id or "")),
    )


# ---------------------------------------------------------------------------
# 参数步骤（兼容旧 build_param_steps）
# ---------------------------------------------------------------------------


def build_param_steps(provider: Any, draft: Draft | None = None) -> list[Step]:
    """按 provider.params 声明顺序生成参数步骤；skip_if 为真的参数跳过。

    type == "multiselect" 的参数直接生成多选步骤，
    订阅 / 修改流程一致；多选结果保存为同一条订阅项的列表参数。
    """
    params = dict(draft.params) if draft is not None else {}
    steps: list[Step] = []
    for spec in provider.params:
        if spec.skip_if is not None and spec.skip_if(params):
            continue
        is_multi = spec.type == "multiselect"
        default = params.get(spec.name, spec.default)
        if is_multi:
            if isinstance(default, (list, tuple, set)):
                default = list(default)
            elif default in (None, ""):
                default = []
            else:
                default = [default]
        options: list[dict] = []
        if spec.type == "bool":
            options = [
                {"label": "是", "value": True},
                {"label": "否", "value": False},
            ]
        else:
            for opt in spec.options or []:
                if isinstance(opt, dict):
                    options.append(dict(opt))
                else:
                    options.append({"label": str(opt), "value": opt})
        prompt = f"{provider.name} · {spec.label}"
        if spec.hint:
            prompt += f"（{spec.hint}）"
        meta: dict = {
            "label": spec.label,
            "required": spec.required,
            "param": spec.name,
            "provider_id": getattr(provider, "id", ""),
        }
        groups = getattr(spec, "groups", None)
        if isinstance(groups, dict) and groups:
            meta["groups"] = {str(name): list(values) for name, values in groups.items()}
        steps.append(
            Step(
                key=spec.name,
                prompt=prompt,
                kind=spec.type,
                options=options,
                default=default,
                meta=meta,
            )
        )
    return steps


def expand_subscribe_variants(provider: Any, params: Any) -> list[dict]:
    """把订阅项多选参数展开为多条单值参数 dict，用于确认页预览（不用于创建多条订阅项）。

    优先调用 provider.expand_subscribe_params 由内容源自行展开多选参数并去重；
    否则原样返回单个参数 dict。
    """
    source = dict(params) if isinstance(params, dict) else {}
    hook = getattr(provider, "expand_subscribe_params", None)
    if callable(hook):
        try:
            expanded = hook(source)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] expand_subscribe_params 异常: {exc}")
            expanded = None
        if isinstance(expanded, list):
            variants = [dict(item) for item in expanded if isinstance(item, dict)]
            if variants:
                return variants
    return [dict(source)]


@dataclass
class FlowResult:
    """引擎单步输出：prompt（继续/重问，需保存草稿）/ finish（结束，删草稿）。"""

    kind: str
    draft: Draft | None = None
    step: Step | None = None
    text: str = ""


# ---------------------------------------------------------------------------
# 流程内核
# ---------------------------------------------------------------------------


class SubscriptionFlow:
    """订阅 / 修改 / 退订交互向导。"""

    def __init__(
        self,
        service: Any = None,
        prefs: Any = None,
        *,
        config: Any = None,
        probe: Any = None,
        guard: PermissionGuard | None = None,
    ) -> None:
        self.service = service
        self.prefs = (
            prefs if prefs is not None else getattr(service, "prefs", None) or Prefs({})
        )
        self.config = config if config is not None else getattr(service, "config", None)
        self.db = getattr(service, "db", None)
        self.registry = getattr(service, "registry", None)
        self.guard = guard
        self.probe = probe if probe is not None else LarkGroupAdminProbe()
        self._seen_interactions: OrderedDict[str, None] = OrderedDict()
        # 按钮连点去重：键 -> 最近一次处理时间（time.monotonic）
        self._recent_clicks: dict[str, float] = {}
        # 同一张卡片的 CardKit 更新串行锁、上次完成时间与递增 sequence
        self._card_update_locks: dict[str, asyncio.Lock] = {}
        self._card_update_last: dict[str, float] = {}
        self._card_sequences: dict[str, int] = {}
        # 步骤缓存：(会话, 草稿完整指纹) -> 步骤列表；草稿写入 / 内容变化即失效
        self._steps_cache: OrderedDict[tuple, list[Step]] = OrderedDict()

    # ---- 基础访问 ---------------------------------------------------------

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
                logger.debug(f"[推送中心][flow] 枚举内容源异常: {exc}")
        try:
            return list(registry)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 遍历内容源注册表异常: {exc}")
            return []

    def _provider(self, provider_id: Any) -> Any:
        pid = str(provider_id or "")
        if not pid or self.registry is None:
            return None
        getter = getattr(self.registry, "get", None)
        if callable(getter):
            try:
                return getter(pid)
            except Exception as exc:
                logger.debug(f"[推送中心][flow] 获取内容源 {pid} 异常: {exc}")
                return None
        return None

    def _provider_enabled(self, provider: Any) -> bool:
        if provider is None:
            return False
        try:
            values = provider_values(provider, self.config)
            if isinstance(values, dict) and "enable" in values:
                return bool(values.get("enable"))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 读取内容源启用配置异常: {exc}")
        return True

    @staticmethod
    def _value_list(raw: Any) -> list[str]:
        if isinstance(raw, (list, tuple, set)):
            return [str(item).strip() for item in raw if item not in (None, "")]
        if raw in (None, ""):
            return []
        text = str(raw).strip()
        return [text] if text else []

    @staticmethod
    def _option_trigger(option: Any) -> str:
        """选项的触发类型：dict 的 "trigger" 元数据，缺省视为 "schedule"。"""
        if isinstance(option, dict):
            trigger = option.get("trigger")
            if isinstance(trigger, str):
                trigger = trigger.strip().lower()
                if trigger:
                    return trigger
        return "schedule"

    @staticmethod
    def _trigger_params(provider: Any) -> list[Any]:
        """返回选项声明了 trigger 元数据的参数 spec 列表。"""
        specs: list[Any] = []
        for spec in getattr(provider, "params", None) or []:
            options = getattr(spec, "options", None) or []
            if any(isinstance(opt, dict) and "trigger" in opt for opt in options):
                specs.append(spec)
        return specs

    def _has_trigger_meta(self, provider: Any) -> bool:
        return bool(self._trigger_params(provider))

    def _selected_triggers(self, provider: Any, params: Any) -> list[str]:
        """带 trigger 元数据的参数所选值对应的触发类型（多选取全部，含默认值回退）。"""
        params = params if isinstance(params, dict) else {}
        triggers: list[str] = []
        for spec in self._trigger_params(provider):
            name = str(getattr(spec, "name", "") or "")
            if not name:
                continue
            raw = params.get(name, getattr(spec, "default", None))
            values = self._value_list(raw)
            if not values:
                values = self._value_list(getattr(spec, "default", None))
            option_triggers: dict[str, str] = {}
            for option in getattr(spec, "options", None) or []:
                if isinstance(option, dict):
                    option_triggers[str(option.get("value", ""))] = self._option_trigger(
                        option
                    )
                else:
                    option_triggers[str(option)] = "schedule"
            for value in values:
                triggers.append(option_triggers.get(value, "schedule"))
        return triggers

    def _is_event_only(self, provider: Any, params: Any) -> bool:
        """所选值存在且全部为事件触发时返回 True。"""
        triggers = self._selected_triggers(provider, params)
        return bool(triggers) and all(item == "event" for item in triggers)

    @staticmethod
    def _fixed_frequency(provider: Any) -> str:
        """内容源声明的固定推送频率（可选属性 fixed_frequency）；未声明返回空串。

        声明后向导跳过「推送频率」与「推送日」步骤，只保留「推送时间」步骤，
        落库频率固定为该值。仅接受 daily / weekly；off / event / 未知值按未声明处理。
        """
        value = str(getattr(provider, "fixed_frequency", "") or "").strip().lower()
        return value if value in ("daily", "weekly") else ""

    def _frequency_options(self, provider: Any, draft: Draft | None = None) -> list[dict]:
        options = [
            {"label": "每天", "value": "daily"},
            {"label": "每周", "value": "weekly"},
        ]
        if self._has_trigger_meta(provider):
            # 带 trigger 元数据的订阅向导：频率只提供 每天 / 每周（事件/特殊调度由值决定）
            return options
        if getattr(provider, "events", None):
            options.append({"label": "仅事件触发", "value": "event"})
        options.append({"label": "暂停", "value": "off"})
        return options

    def _default_schedule(
        self, provider: Any, draft: Draft | None = None
    ) -> tuple[str, str]:
        allowed = {opt["value"] for opt in self._frequency_options(provider, draft)}
        try:
            values = provider_values(provider, self.config)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 读取默认调度配置异常: {exc}")
            values = {}
        raw_freq = values.get("default_frequency") if isinstance(values, dict) else None
        raw_time = values.get("default_time") if isinstance(values, dict) else None
        freq = ""
        if isinstance(raw_freq, str) and raw_freq.strip().lower() in allowed:
            freq = raw_freq.strip().lower()
        time_hhmm = normalize_time_hhmm(raw_time)
        schedule = getattr(provider, "default_schedule", None)
        if not freq:
            candidate = str(getattr(schedule, "frequency", "daily") or "daily")
            freq = candidate if candidate in allowed else "daily"
        if not time_hhmm:
            time_hhmm = (
                normalize_time_hhmm(getattr(schedule, "time_hhmm", "08:00")) or "08:00"
            )
        return freq, time_hhmm

    # ---- 步骤生成 ---------------------------------------------------------

    def build_steps(self, provider: Any, draft: Draft | None = None) -> list[Step]:
        """保持旧语义：仅 provider 参数步骤。"""
        return build_param_steps(provider, draft)

    def schedule_steps(self, provider: Any, draft: Draft) -> list[Step]:
        if self._is_event_only(provider, draft.params):
            # 所选值全部为事件触发：无需频率/周几/时间步骤
            return []
        fixed = self._fixed_frequency(provider)
        steps: list[Step] = []
        if not fixed:
            steps.append(
                Step(
                    key=STEP_FREQ,
                    prompt="推送频率",
                    kind="frequency",
                    options=self._frequency_options(provider, draft),
                    default=draft.frequency,
                )
            )
        if not fixed and draft.frequency == "weekly":
            default_days = list(draft.weekdays) if draft.weekdays else [1, 2, 3, 4, 5]
            steps.append(
                Step(
                    key=STEP_WD,
                    prompt="推送日（可多选）",
                    kind="weekdays",
                    options=[
                        {"label": name, "value": day}
                        for day, name in _WEEKDAY_NAMES.items()
                    ],
                    default=default_days,
                    meta={"required": True},
                )
            )
        if (fixed or draft.frequency) in ("daily", "weekly"):
            if draft.mode == "buttons":
                times = list(_COMMON_TIMES)
                current = normalize_time_hhmm(draft.time_hhmm)
                if current and current not in times:
                    times.append(current)
                options = [{"label": value, "value": value} for value in times]
                options.append({"label": "✏️ 自定义", "value": "__custom__"})
            else:
                options = []
            steps.append(
                Step(
                    key=STEP_TIME,
                    prompt="推送时间（HH:MM）",
                    kind="time",
                    options=options,
                    default=draft.time_hhmm,
                )
            )
        return steps

    def _destination_text(self, scope: str) -> str:
        if scope == "private":
            return "本私聊"
        if scope == "self_only":
            return "私聊给我"
        return "本群"

    def _variant_schedule(
        self, provider: Any, params: dict, draft: Draft
    ) -> tuple[str, list[int], str]:
        frequency = str(draft.frequency or "daily")
        weekdays = list(draft.weekdays or []) if frequency == "weekly" else []
        time_hhmm = str(draft.time_hhmm or "08:00")
        hook = getattr(provider, "variant_schedule", None)
        if callable(hook):
            try:
                result = hook(params, frequency, weekdays, time_hhmm)
            except Exception as exc:
                logger.warning(f"[推送中心][flow] variant_schedule 钩子异常: {exc}")
                result = None
            if isinstance(result, (tuple, list)) and len(result) == 3:
                frequency = str(result[0] or frequency)
                weekdays = list(result[1] or [])
                time_hhmm = str(result[2] or time_hhmm)
        if frequency != "weekly":
            weekdays = []
        return frequency, weekdays, time_hhmm

    def _variant_summary_text(
        self,
        provider: Any,
        params: Any,
        frequency: str,
        weekdays: Any,
        time_hhmm: str,
    ) -> str:
        params = params if isinstance(params, dict) else {}
        hook = getattr(provider, "variant_summary", None)
        if callable(hook):
            try:
                summary = hook(params, frequency, list(weekdays or []), time_hhmm)
            except Exception as exc:
                logger.warning(f"[推送中心][flow] variant_summary 钩子异常: {exc}")
                summary = None
            if summary is not None:
                return str(summary)
        name = str(getattr(provider, "name", "") or getattr(provider, "id", "") or "订阅")
        parts = [name]
        param_text = format_params(provider, params)
        if param_text:
            parts.append(param_text)
        parts.append(format_schedule(frequency, weekdays, time_hhmm))
        return "· " + "｜".join(parts)

    def _subscribe_plan(self, provider: Any, draft: Draft) -> list[dict]:
        """展开多选变体供确认页预览（只读；不创建多条订阅项）。"""
        variants = expand_subscribe_variants(provider, draft.params)
        plan: list[dict] = []
        seen_keys: set[str] = set()
        for raw_variant in variants:
            params = dict(raw_variant)
            key = json.dumps(
                params, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            frequency, weekdays, time_hhmm = self._variant_schedule(provider, params, draft)
            plan.append(
                {
                    "params": params,
                    "params_key": key,
                    "frequency": frequency,
                    "weekdays": weekdays,
                    "time_hhmm": time_hhmm,
                    "summary": self._variant_summary_text(
                        provider, params, frequency, weekdays, time_hhmm
                    ),
                }
            )
        return plan

    def _precheck_subscription(
        self, provider: Any, draft: Draft, params_key: str | None = None
    ) -> tuple[bool, int]:
        """预检是否已订阅相同内容与当前会话项数；无 service / 无主体时返回 (False, 0)。"""
        if self.service is None:
            return False, 0
        if params_key is None:
            try:
                _params, params_key = normalize_params(provider, draft.params)
            except Exception as exc:
                logger.debug(f"[推送中心][flow] 预检参数规范化失败: {exc}")
                return False, 0
        actor = self._draft_actor(draft)
        umo = self._draft_umo(draft)
        visibility = "self_only" if draft.scope == "self_only" else "group"
        owner = actor.sender_id if visibility == "self_only" and actor is not None else None
        subscription = None
        if umo:
            try:
                subscription = self.service.get_subscription_by_target(umo)
            except Exception as exc:
                logger.warning(f"[推送中心][flow] 预检查询订阅主体异常: {exc}")
                subscription = None
        if subscription is None or subscription.id is None:
            return False, 0
        duplicate = False
        try:
            conflict = self.service.find_conflict(
                subscription_id=subscription.id,
                provider_id=provider.id,
                params_key=params_key,
                visibility=visibility,
                owner_sender_id=owner,
            )
            duplicate = conflict is not None
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 预检重复订阅失败: {exc}")
            duplicate = False
        try:
            current = int(self.service.count_items(subscription.id))
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 预检项数失败: {exc}")
            current = 0
        return duplicate, current

    def confirm_step(
        self, provider: Any, draft: Draft, *, with_checks: bool = True
    ) -> Step:
        if draft.flow_type == "modify":
            lines = [
                f"确认修改订阅项 #{draft.item_id}",
                f"内容源：{provider.name}",
            ]
            lines.extend(self._modify_diff_lines(provider, draft))
            if draft.mode == "text":
                lines.append("回复 确认 保存修改，返回 修改，退出 取消")
            return Step(
                key=STEP_CONFIRM,
                prompt="\n".join(lines),
                kind="confirm",
                options=[],
            )
        fixed = self._fixed_frequency(provider)
        if self._is_event_only(provider, draft.params):
            freq_text = "仅事件触发"
        elif fixed:
            freq_text = format_schedule(fixed, [], draft.time_hhmm)
        else:
            freq_text = format_schedule(draft.frequency, draft.weekdays, draft.time_hhmm)
        lines = [
            "确认订阅信息",
            f"内容源：{provider.name}",
            f"参数：{format_params(provider, draft.params)}",
            f"频率：{freq_text}",
            f"投递到：{self._destination_text(draft.scope)}",
        ]
        params_key: str | None = None
        try:
            _params, params_key = normalize_params(provider, draft.params)
            plan = self._subscribe_plan(provider, draft)
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 确认页预览参数异常: {exc}")
            plan = []
            params_key = None
            lines.append(f"参数有误：{exc}")
        if plan:
            lines.append(f"将包含 {len(plan)} 个推送内容：")
            for variant in plan:
                lines.append(variant["summary"])
            # 重复项 / 项数 / 服务查询较重：仅在当前确为确认步时执行
            # （进入确认步时由 _advance_after_apply 刷新完整确认步）。
            if with_checks:
                duplicate, current = self._precheck_subscription(
                    provider, draft, params_key
                )
                if duplicate:
                    lines.append("已订阅相同内容，可发送 /修改订阅 修改，或回复 退出 取消")
                elif self.service is not None:
                    decision = check_item_limit(current, self.prefs, delta=1)
                    if not decision.allowed:
                        limit = self.prefs.max_items_per_target
                        lines.append(
                            "⚠️ 超出本会话剩余额度"
                            f"（上限 {limit} 项，当前 {current} 项），"
                            "请返回减少选择或先退订"
                        )
        if draft.mode == "text":
            lines.append("回复 确认 完成订阅，返回 修改，退出 取消")
        return Step(
            key=STEP_CONFIRM,
            prompt="\n".join(lines),
            kind="confirm",
            options=[],
        )

    def flow_steps(
        self, provider: Any, draft: Draft, *, with_checks: bool = True
    ) -> list[Step]:
        steps = build_param_steps(provider, draft)
        steps.extend(self.schedule_steps(provider, draft))
        steps.append(self.confirm_step(provider, draft, with_checks=with_checks))
        return steps

    def _subscribed_provider_counts(self, draft: Draft) -> dict[str, int]:
        """当前会话各内容源的有效订阅项数量（排除已退订项），仅用于第一步文案标注。"""
        if self.service is None:
            return {}
        umo = self._draft_umo(draft)
        if not umo:
            return {}
        try:
            subscription = self.service.get_subscription_by_target(umo)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 统计已订阅内容源失败: {exc}")
            subscription = None
        if subscription is None or subscription.id is None:
            return {}
        try:
            items = self.service.list_items_for_actor(
                subscription, self._draft_actor(draft)
            )
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 列出可管理订阅项失败: {exc}")
            return {}
        counts: dict[str, int] = {}
        for item in items or []:
            # list_items 默认已排除退订项；这里再兜底跳过 cancelled_at 非空的行
            if getattr(item, "cancelled_at", None):
                continue
            provider_id = str(getattr(item, "provider_id", "") or "")
            if not provider_id:
                continue
            counts[provider_id] = counts.get(provider_id, 0) + 1
        return counts

    def _src_step(self, draft: Draft) -> Step:
        counts = self._subscribed_provider_counts(draft)
        options: list[dict] = []
        for provider in self._all_providers():
            if not self._provider_enabled(provider):
                continue
            label = str(getattr(provider, "name", "") or provider.id)
            health = provider_health(provider, self.config)
            if not bool(health.get("ready")):
                label += "（不可用）"
            subscribed = counts.get(str(getattr(provider, "id", "") or ""), 0)
            if subscribed > 0:
                label += f"（已订阅 {subscribed} 项）"
            options.append({"label": label, "value": provider.id})
        return Step(
            key=STEP_SRC,
            prompt="选择要订阅的内容源（单选，选定后配置参数）",
            kind="action",
            options=options,
        )

    def _op_step(self, count: int) -> Step:
        return Step(
            key=STEP_OP,
            prompt=f"该内容源已有 {count} 项订阅，请选择操作",
            kind="action",
            options=[
                {"label": "新增订阅", "value": "add"},
                {"label": f"修改已有（共 {count} 项）", "value": "modify"},
                {"label": "返回", "value": "back"},
            ],
        )

    def subscribe_steps(self, draft: Draft, *, with_checks: bool = True) -> list[Step]:
        steps = [self._src_step(draft)]
        provider = self._provider(draft.provider_id) if draft.provider_id else None
        if provider is None:
            return steps
        if draft.ui_state.get("op_done"):
            # 已选定操作后不再需要“已有订阅项”分支，省去一次服务查询
            existing = []
        else:
            existing = [
                item
                for item in self._manageable_items_for_draft(draft)
                if item.provider_id == provider.id
            ]
        if existing:
            steps.append(self._op_step(len(existing)))
        steps.extend(self.flow_steps(provider, draft, with_checks=with_checks))
        return steps

    def modify_steps(self, draft: Draft, *, with_checks: bool = True) -> list[Step]:
        items = self._manageable_items_for_draft(draft)
        item_options = [
            {
                "label": describe_item(self._provider(item.provider_id), item, index),
                "value": str(item.id),
            }
            for index, item in enumerate(items, 1)
        ]
        steps = [
            Step(
                key=STEP_ITEM,
                prompt="选择要修改的订阅项",
                kind="action",
                options=item_options,
            )
        ]
        provider = self._provider(draft.provider_id) if draft.provider_id else None
        if draft.item_id is None or provider is None:
            return steps
        steps.append(
            Step(
                key=STEP_SCOPE,
                prompt="修改范围",
                kind="action",
                options=[
                    {"label": "只改参数", "value": "params"},
                    {"label": "只改频率与时刻", "value": "schedule"},
                    {"label": "全部修改", "value": "all"},
                ],
            )
        )
        scope = draft.ui_state.get("scope")
        if scope is None:
            return steps
        if scope in ("params", "all"):
            steps.extend(build_param_steps(provider, draft))
        if scope in ("schedule", "all"):
            steps.extend(self.schedule_steps(provider, draft))
        steps.append(self.confirm_step(provider, draft, with_checks=with_checks))
        return steps

    def unsubscribe_steps(self, draft: Draft) -> list[Step]:
        items = self._manageable_items_for_draft(draft)
        options = [
            {
                "label": describe_item(self._provider(item.provider_id), item, index),
                "value": str(item.id),
            }
            for index, item in enumerate(items, 1)
        ]
        steps = [
            Step(
                key=STEP_USEL,
                prompt="选择要退订的订阅项（可多选）",
                kind="multiselect",
                options=options,
                meta={"required": True},
            )
        ]
        selected = self._selected_ids(draft)
        if selected:
            lines = ["确认退订以下订阅项："]
            index = 0
            for item in items:
                if item.id in selected:
                    index += 1
                    lines.append(
                        describe_item(self._provider(item.provider_id), item, index)
                    )
            if index == 0:
                lines.append("（无）")
            if draft.mode == "text":
                lines.append("回复 确认 完成退订，返回 修改，退出 取消")
            steps.append(
                Step(
                    key=STEP_UCONFIRM,
                    prompt="\n".join(lines),
                    kind="confirm",
                    options=[],
                )
            )
        return steps

    def _conflict_step(self, conflict_id: Any, draft: Draft) -> Step:
        prompt = f"改后与已有订阅项 #{conflict_id} 重复"
        if draft.mode == "text":
            prompt += "：回复 合并（保留本项、删除另一项）/ 返回 修改 / 退出 取消"
        else:
            prompt += "：请选择 合并 / 返回 / 退出"
        return Step(
            key=STEP_CONFLICT,
            prompt=prompt,
            kind="action",
            options=[
                {"label": "合并（保留本项、删除另一项）", "value": "merge"},
                {"label": "返回 修改", "value": "back"},
                {"label": "退出 取消", "value": "quit"},
            ],
        )

    def _steps_cache_key(self, draft: Draft) -> tuple:
        """步骤缓存键：会话 + 流程类型 + 完整草稿内容指纹（任一字段变化即失效）。"""
        actor = self._draft_actor(draft)
        umo = actor.umo if actor is not None else ""
        sender_id = actor.sender_id if actor is not None else ""
        try:
            payload = draft.to_dict()
        except Exception:
            payload = {
                "flow_type": draft.flow_type,
                "mode": draft.mode,
                "step_key": draft.step_key,
                "provider_id": draft.provider_id,
                "item_id": draft.item_id,
                "params": draft.params,
                "frequency": draft.frequency,
                "weekdays": draft.weekdays,
                "time_hhmm": draft.time_hhmm,
                "scope": draft.scope,
                "ui_state": draft.ui_state,
            }
        try:
            fingerprint = json.dumps(
                payload, sort_keys=True, ensure_ascii=False, default=str
            )
        except (TypeError, ValueError):
            fingerprint = repr(payload)
        return (umo, sender_id, str(draft.flow_type or ""), fingerprint)

    def _purge_steps_cache(
        self, umo: str, sender_id: str, *, keep_key: tuple | None = None
    ) -> None:
        """清除指定会话的步骤缓存；keep_key 指定与持久化草稿内容一致的条目。"""
        umo = str(umo or "")
        sender_id = str(sender_id or "")
        for cached_key in list(self._steps_cache.keys()):
            if cached_key[0] != umo or cached_key[1] != sender_id:
                continue
            if keep_key is not None and cached_key == keep_key:
                continue
            self._steps_cache.pop(cached_key, None)

    def _remember_steps(self, draft: Draft, steps: list[Step]) -> None:
        """按当前草稿状态登记步骤列表（LRU 容量上限）。"""
        cache_key = self._steps_cache_key(draft)
        self._steps_cache[cache_key] = list(steps)
        self._steps_cache.move_to_end(cache_key)
        while len(self._steps_cache) > _STEPS_CACHE_MAX_ENTRIES:
            self._steps_cache.popitem(last=False)

    def _steps_for(self, draft: Draft) -> list[Step]:
        cache_key = self._steps_cache_key(draft)
        cached = self._steps_cache.get(cache_key)
        if cached is not None:
            self._steps_cache.move_to_end(cache_key)
            return list(cached)
        # 只有当前确实停在确认步时才执行重复项 / 额度等较重查询；
        # 其它步骤返回轻量确认步占位，真正进入确认步时由
        # _advance_after_apply 重新生成完整确认步。
        with_checks = draft.step_key == STEP_CONFIRM
        if draft.flow_type == "modify":
            steps = self.modify_steps(draft, with_checks=with_checks)
            conflict_id = draft.ui_state.get("conflict_item_id")
            if conflict_id is not None:
                steps = list(steps) + [self._conflict_step(conflict_id, draft)]
        elif draft.flow_type == "unsubscribe":
            steps = self.unsubscribe_steps(draft)
        else:
            steps = self.subscribe_steps(draft, with_checks=with_checks)
        self._remember_steps(draft, steps)
        return list(steps)

    def _find_step(self, steps: list[Step], key: str) -> Step | None:
        for step in steps:
            if step.key == key:
                return step
        return None

    # ---- 草稿 actor / 可见项 ---------------------------------------------

    def _draft_actor(self, draft: Draft) -> Actor | None:
        return _actor_from_payload(draft.ui_state.get("actor"))

    def _draft_umo(self, draft: Draft) -> str:
        actor = self._draft_actor(draft)
        return actor.umo if actor is not None else ""

    def _selected_ids(self, draft: Draft) -> list[int]:
        out: list[int] = []
        for raw in draft.ui_state.get("selected_ids") or []:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value not in out:
                out.append(value)
        return out

    def _can_manage_item(
        self, actor: Actor | None, subscription: Any, item: Any
    ) -> PermissionDecision:
        """订阅项管理权限：统一委托 check_manage_item（黑名单 / 角色 / 个人项）。"""
        if actor is None:
            return PermissionDecision(False, ROLE_NONE, "无法识别操作者")
        return check_manage_item(actor, subscription, item, self.prefs)

    def _manage_access(self, actor: Actor, subscription: Any) -> PermissionDecision:
        if subscription is None:
            return check_can_subscribe(actor, self.prefs)
        decision = check_manage_subscription(actor, subscription, self.prefs)
        if decision.allowed:
            return decision
        if (
            actor.scope == "group"
            and not actor.group_probe_unavailable
            and not is_blocked(actor.umo, self.prefs)
            and self.prefs.group_member_subscribe == "allow"
            and subscription.scope == "group"
            and subscription.umo == actor.umo
            and actor.sender_id
        ):
            items = self.service.list_items(subscription.id) if self.service else []
            if any(item_is_self_only_owned(actor, item) for item in items):
                return PermissionDecision(True, ROLE_MEMBER, self_only=True)
        return decision

    def _manageable_items(
        self, actor: Actor | None, subscription: Any
    ) -> list[SubscriptionItem]:
        if subscription is None or subscription.id is None or self.service is None:
            return []
        items = self.service.list_items_for_actor(subscription, actor)
        out: list[SubscriptionItem] = []
        for item in items:
            if self._can_manage_item(actor, subscription, item).allowed:
                out.append(item)
        return out

    def _manageable_items_for_draft(self, draft: Draft) -> list[SubscriptionItem]:
        if self.service is None:
            return []
        umo = self._draft_umo(draft)
        if not umo:
            return []
        subscription = self.service.get_subscription_by_target(umo)
        return self._manageable_items(self._draft_actor(draft), subscription)

    def _scope_for(self, actor: Actor, decision: PermissionDecision | None) -> str:
        if actor.scope == "private":
            return "private"
        if decision is not None and decision.self_only:
            return "self_only"
        return "group"

    def _scope_for_actor(self, actor: Actor) -> str:
        if actor.scope == "private":
            return "private"
        return "group"

    # ---- 草稿保存 / 过期 --------------------------------------------------

    def _expiry_for_save(self, draft: Draft) -> str:
        if draft.mode == "buttons":
            return _iso_after(self.prefs.button_action_timeout)
        started = draft.ui_state.get("started_at")
        if isinstance(started, str):
            try:
                started_dt = datetime.fromisoformat(started)
                return (
                    started_dt + timedelta(seconds=self.prefs.flow_max_seconds)
                ).isoformat(timespec="seconds")
            except ValueError:
                pass
        return _iso_after(self.prefs.flow_max_seconds)

    def _save_draft(self, draft: Draft, actor: Actor | None = None) -> None:
        if self.db is None:
            return
        umo = actor.umo if actor is not None else self._draft_umo(draft)
        sender_id = ""
        if actor is not None:
            sender_id = actor.sender_id
        else:
            payload = self._draft_actor(draft)
            sender_id = payload.sender_id if payload is not None else ""
        if not umo:
            return
        save_draft(
            self.db,
            umo,
            sender_id,
            draft,
            expires_at=self._expiry_for_save(draft),
        )
        # 草稿写入后失效该会话的旧缓存；仅保留与刚写入内容完全一致的条目
        self._purge_steps_cache(umo, sender_id, keep_key=self._steps_cache_key(draft))

    def _delete_draft(self, umo: str, sender_id: str) -> None:
        if self.db is None:
            return
        delete_draft(self.db, umo, sender_id)
        self._purge_steps_cache(umo, sender_id)

    # ---- 步骤进入初始化 ---------------------------------------------------

    @staticmethod
    def _step_groups(step: Step) -> dict[str, list[Any]]:
        meta = step.meta if isinstance(step.meta, dict) else {}
        groups = meta.get("groups")
        if not isinstance(groups, dict) or not groups:
            return {}
        return {str(name): list(values) for name, values in groups.items()}

    def _clear_nav_state(self, draft: Draft) -> None:
        draft.ui_state.pop("group", None)
        draft.ui_state.pop("group_step", None)
        draft.ui_state.pop("page", None)
        draft.ui_state.pop("page_step", None)

    def _current_multi_value(self, draft: Draft, step: Step) -> list[Any]:
        if step.key == STEP_WD:
            if draft.weekdays:
                return list(draft.weekdays)
            if isinstance(step.default, list):
                return list(step.default)
            return []
        if step.key == STEP_USEL:
            return [int(item_id) for item_id in self._selected_ids(draft)]
        param = (step.meta or {}).get("param")
        if param:
            raw = draft.params.get(param)
            if raw in (None, [], ""):
                raw = step.default
            if isinstance(raw, (list, tuple, set)):
                return list(raw)
            if raw in (None, ""):
                return []
            return [raw]
        return []

    def _prepare_step(self, draft: Draft, step: Step) -> None:
        draft.step_key = step.key
        if step.kind in ("multiselect", "weekdays"):
            if draft.ui_state.get("pending_key") != step.key:
                draft.ui_state["pending_key"] = step.key
                draft.ui_state["pending"] = self._current_multi_value(draft, step)
        else:
            draft.ui_state.pop("pending", None)
            draft.ui_state.pop("pending_key", None)
        if self._step_groups(step):
            if draft.ui_state.get("group_step") != step.key:
                draft.ui_state.pop("group", None)
            draft.ui_state["group_step"] = step.key
        else:
            draft.ui_state.pop("group", None)
            draft.ui_state.pop("group_step", None)
        if len(step.options or []) > MENU_PAGE_SIZE:
            if draft.ui_state.get("page_step") != step.key:
                draft.ui_state["page"] = 1
            draft.ui_state["page_step"] = step.key
        else:
            draft.ui_state.pop("page", None)
            draft.ui_state.pop("page_step", None)

    # ---- 超时 -------------------------------------------------------------

    def _timed_out(self, draft: Draft) -> bool:
        started = draft.ui_state.get("started_at")
        if not isinstance(started, str):
            return False
        try:
            started_dt = datetime.fromisoformat(started)
        except ValueError:
            return False
        elapsed = (datetime.now() - started_dt).total_seconds()
        return elapsed > float(self.prefs.flow_max_seconds)

    # ---- 输入匹配辅助 -----------------------------------------------------

    def _match_option(self, step: Step, token: Any) -> Any:
        text = str(token or "").strip()
        if not text:
            return None
        options = list(step.options or [])
        if text.isdigit():
            index = int(text)
            if 1 <= index <= len(options):
                return options[index - 1].get("value")

        def norm(value: Any) -> str:
            return "".join(str(value or "").split()).lower()

        provider = None
        provider_id = (step.meta or {}).get("provider_id")
        if provider_id:
            provider = self._provider(provider_id)
        forms_hook = getattr(provider, "option_input_forms", None)
        if not callable(forms_hook):
            forms_hook = None

        def forms(value: Any) -> set[str]:
            base = norm(value)
            result = {base} if base else set()
            if forms_hook is not None and base:
                try:
                    extra = forms_hook(base)
                except Exception as exc:
                    logger.warning(f"[推送中心][flow] option_input_forms 钩子异常: {exc}")
                    extra = None
                if isinstance(extra, str):
                    extra = [extra]
                if isinstance(extra, (list, tuple, set)):
                    for item in extra:
                        form = norm(item)
                        if form:
                            result.add(form)
            return result

        target = norm(text)
        for option in options:
            label = option.get("label")
            if label is None or label == "":
                label = option.get("value")
            if norm(label) == target:
                return option.get("value")
        for option in options:
            if norm(option.get("value")) == target:
                return option.get("value")
        target_forms = forms(text)
        matched_values: list[Any] = []
        for option in options:
            label = option.get("label")
            if label is None or label == "":
                label = option.get("value")
            value = option.get("value")
            if target_forms & (forms(label) | forms(value)):
                if not any(same_value(value, seen) for seen in matched_values):
                    matched_values.append(value)
        if len(matched_values) == 1:
            return matched_values[0]
        return None

    def _parse_single(self, step: Step, raw: str) -> Any:
        text = str(raw or "").strip()
        if not text:
            raise StepError("请输入有效选项")
        matched = self._match_option(step, text)
        if matched is not None:
            return matched
        for token in _TOKEN_SPLIT_RE.split(text):
            if not token:
                continue
            matched = self._match_option(step, token)
            if matched is not None:
                return matched
        raise StepError("无效选项，请重新输入")

    def _parse_bool(self, step: Step, raw: str) -> bool:
        text = str(raw or "").strip()
        if not text:
            raise StepError("请输入 y 或 n")
        parsed = parse_bool_token(text)
        if parsed is not None:
            return parsed
        matched = self._match_option(step, text)
        if isinstance(matched, bool):
            return matched
        if matched is not None:
            parsed = parse_bool_token(matched)
            if parsed is not None:
                return parsed
        raise StepError("请输入 y/n 或 是/否")

    def _canonical_multi(self, step: Step, values: list[Any]) -> list[Any]:
        if step.kind == "weekdays":
            days: set[int] = set()
            for value in values:
                try:
                    day = int(value)
                except (TypeError, ValueError):
                    continue
                if 1 <= day <= 7:
                    days.add(day)
            return sorted(days)
        options = list(step.options or [])
        if not options:
            return values
        ordered: list[Any] = []
        for option in options:
            opt_value = option.get("value")
            if str(opt_value) == "__all__":
                continue
            if any(same_value(opt_value, value) for value in values):
                if not any(same_value(opt_value, seen) for seen in ordered):
                    ordered.append(opt_value)
        return ordered

    def _parse_multi(self, step: Step, raw: str) -> tuple[list[Any], str]:
        tokens = [token for token in _TOKEN_SPLIT_RE.split(str(raw or "").strip()) if token]
        if not tokens:
            raise StepError("请至少选择一项")
        options = list(step.options or [])
        values: list[Any] = []
        ignored: list[str] = []
        weekday_shortcuts = {"工作日": (1, 2, 3, 4, 5), "周末": (6, 7)}
        for token in tokens:
            if step.kind == "weekdays" or step.key == STEP_WD:
                shortcut_days = weekday_shortcuts.get(token)
                if shortcut_days is not None:
                    for day in shortcut_days:
                        if day not in values:
                            values.append(day)
                    continue
            if token in ("全部", "全选"):
                if options:
                    for option in options:
                        opt_value = option.get("value")
                        if str(opt_value) == "__all__":
                            continue
                        if not any(same_value(opt_value, seen) for seen in values):
                            values.append(opt_value)
                continue
            if options:
                matched = self._match_option(step, token)
                if matched is None:
                    ignored.append(token)
                    continue
                if not any(same_value(matched, seen) for seen in values):
                    values.append(matched)
            else:
                if token not in values:
                    values.append(token)
        if not values:
            suffix = f"（已忽略：{'、'.join(ignored)}）" if ignored else ""
            raise StepError(f"未选择有效选项{suffix}")
        notice = f"已忽略：{'、'.join(ignored)}" if ignored else ""
        return self._canonical_multi(step, values), notice

    def _parse_text_value(self, draft: Draft, step: Step, raw: str) -> tuple[Any, str]:
        text = str(raw or "").strip()
        if not text:
            raise StepError("请输入内容")
        kind = step.kind
        if kind in ("multiselect", "weekdays"):
            return self._parse_multi(step, text)
        if kind == "bool":
            return self._parse_bool(step, text), ""
        if kind == "time":
            normalized = normalize_time_hhmm(text)
            if normalized is None:
                raise StepError("时间格式应为 HH:MM（如 08:30）")
            return normalized, ""
        if kind == "text":
            spec = self._param_spec(draft, step)
            required = bool((step.meta or {}).get("required", True))
            if not text and required:
                raise StepError("不能为空")
            value: Any = text
            validate = getattr(spec, "validate", None)
            if callable(validate):
                try:
                    result = validate(text)
                except Exception as exc:
                    raise StepError(str(exc)) from exc
                if result is not None:
                    value = result
            return value, ""
        if kind in ("select", "action", "frequency", "conflict"):
            return self._parse_single(step, text), ""
        return text, ""

    def _parse_button_value(self, step: Step, value: Any) -> tuple[Any, str]:
        if step.kind == "confirm":
            raise StepError("请点击确认或取消")
        if step.kind == "time":
            normalized = normalize_time_hhmm(str(value))
            if normalized is None:
                raise StepError("时间格式应为 HH:MM（如 08:30）")
            return normalized, ""
        if step.kind == "text":
            return value, ""
        options = list(step.options or [])
        if options:
            for option in options:
                opt_value = option.get("value")
                if same_value(opt_value, value):
                    return opt_value, ""
            raise StepError("无效选项")
        return value, ""

    def _param_spec(self, draft: Draft, step: Step) -> Any:
        provider = self._provider(draft.provider_id) if draft.provider_id else None
        if provider is None:
            return None
        param = (step.meta or {}).get("param") or step.key
        for spec in getattr(provider, "params", None) or []:
            if spec.name == param:
                return spec
        return None

    @staticmethod
    def _is_confirm_token(raw: Any) -> bool:
        text = str(raw or "").strip().lower()
        return text in _CONFIRM_TOKENS

    # ---- 非法输入 ---------------------------------------------------------

    def _invalid(
        self, draft: Draft, step: Step, message: str, *, from_button: bool = False
    ) -> FlowResult:
        if from_button:
            return FlowResult("prompt", draft=draft, step=step, text=message)
        count = int(draft.ui_state.get("invalid", 0) or 0) + 1
        draft.ui_state["invalid"] = count
        limit = int(self.prefs.flow_max_invalid)
        if count >= limit:
            return FlowResult("finish", text="输入有误，流程已结束，回复 /订阅 重新开始")
        remaining = limit - count
        return FlowResult(
            "prompt",
            draft=draft,
            step=step,
            text=f"{message}（还可重试 {remaining} 次）",
        )

    # ---- 引擎入口 ---------------------------------------------------------

    async def apply_text(self, draft: Draft, raw: str, actor: Actor) -> FlowResult:
        return await self._process(draft, raw=raw, actor=actor, from_button=False)

    async def apply_button(
        self, draft: Draft, actor: Actor, *, control: str | None = None, value: Any = None
    ) -> FlowResult:
        return await self._process(
            draft, control=control, value=value, actor=actor, from_button=True
        )

    async def _process(
        self,
        draft: Draft,
        *,
        control: str | None = None,
        raw: Any = None,
        value: Any = None,
        from_button: bool = False,
        actor: Actor | None = None,
    ) -> FlowResult:
        if self._timed_out(draft):
            return FlowResult("finish", text="⏰ 订阅流程已超时，未保存")
        if actor is not None:
            decision = self._recheck_flow_permission(actor, draft)
            if not decision.allowed:
                return FlowResult(
                    "finish", text=decision.reason or "无权继续该流程，已结束"
                )
        steps = self._steps_for(draft)
        step = self._find_step(steps, draft.step_key)
        if step is None:
            step = steps[0] if steps else None
        if step is None:
            return FlowResult("finish", text="流程步骤已失效，请回复 /订阅 重新开始")
        draft.step_key = step.key
        self._prepare_step(draft, step)

        if control is None and not from_button:
            control = parse_control(str(raw or ""))

        if control:
            return await self._handle_control(
                draft, step, steps, control, actor, from_button=from_button
            )

        if not from_button:
            stripped = str(raw or "").strip()
            if stripped == "更多":
                options = list(step.options or [])
                if len(options) > MENU_PAGE_SIZE:
                    total_pages = (len(options) + MENU_PAGE_SIZE - 1) // MENU_PAGE_SIZE
                    try:
                        current = int(draft.ui_state.get("page", 1) or 1)
                    except (TypeError, ValueError):
                        current = 1
                    current = max(1, min(current, total_pages))
                    if current < total_pages:
                        draft.ui_state["page"] = current + 1
                        draft.ui_state["page_step"] = step.key
                        draft.ui_state["invalid"] = 0
                        return FlowResult("prompt", draft=draft, step=step)
                    return FlowResult("prompt", draft=draft, step=step, text="已是最后一页")
                return self._invalid(draft, step, "没有更多选项", from_button=False)

        if from_button and isinstance(value, str) and value.startswith(GROUP_VALUE_PREFIX):
            group_name = value[len(GROUP_VALUE_PREFIX) :]
            groups = self._step_groups(step)
            if not groups:
                return self._invalid(
                    draft, step, "当前步骤不支持分组选择", from_button=True
                )
            if group_name not in groups:
                return self._invalid(draft, step, "无效的大区", from_button=True)
            draft.ui_state["group"] = group_name
            draft.ui_state["group_step"] = step.key
            draft.ui_state["invalid"] = 0
            return FlowResult("prompt", draft=draft, step=step)

        notice = ""
        try:
            if from_button:
                if value is None:
                    raise StepError("无效操作")
                if step.kind in ("multiselect", "weekdays"):
                    toggled = self._toggle_pending(draft, step, value)
                    # 退订项只有一个时：点击该项即视为选定完成，直接进入确认步骤
                    if (
                        step.key == STEP_USEL
                        and toggled.kind == "prompt"
                        and self._is_single_choice_step(step)
                    ):
                        pending = draft.ui_state.get("pending")
                        if isinstance(pending, list) and pending:
                            draft.ui_state["invalid"] = 0
                            return await self._commit_pending(draft, step, actor)
                    return toggled
                if step.kind == "confirm":
                    raise StepError("请点击确认或取消")
                if step.kind == "time" and str(value) == "__custom__":
                    draft.ui_state["awaiting_text"] = step.key
                    return FlowResult(
                        "text_input",
                        draft=draft,
                        step=step,
                        text="请输入推送时间（HH:MM，如 08:30）",
                    )
                parsed, notice = self._parse_button_value(step, value)
            else:
                if step.kind == "confirm":
                    if self._is_confirm_token(raw):
                        return await self._execute_step(draft, step, actor)
                    raise StepError("请回复 确认 完成，或 返回 修改")
                parsed, notice = self._parse_text_value(draft, step, str(raw or ""))
            if draft.ui_state.get("awaiting_text") == step.key:
                draft.ui_state.pop("awaiting_text", None)
        except StepError as exc:
            return self._invalid(draft, step, str(exc), from_button=from_button)

        try:
            special = await self._apply_value(
                draft, step, parsed, actor, from_button=from_button
            )
        except StepError as exc:
            return self._invalid(draft, step, str(exc), from_button=from_button)
        if special is not None:
            return special
        draft.ui_state["invalid"] = 0
        return self._advance_after_apply(draft, step, parsed, actor, notice=notice)

    async def _handle_control(
        self,
        draft: Draft,
        step: Step,
        steps: list[Step],
        control: str,
        actor: Actor | None,
        *,
        from_button: bool = False,
    ) -> FlowResult:
        if control in ("quit", "cancel"):
            return FlowResult("finish", text="已取消，未保存")
        if control == "back_group":
            if self._step_groups(step) and draft.ui_state.get("group"):
                draft.ui_state.pop("group", None)
                draft.ui_state["group_step"] = step.key
                draft.ui_state["invalid"] = 0
                return FlowResult("prompt", draft=draft, step=step)
            return FlowResult("prompt", draft=draft, step=step, text="当前不在大区选择中")
        if step.key == STEP_CONFLICT and control == "back":
            return self._conflict_back(draft)
        if control == "back":
            return self._go_back(draft, step, steps)
        if control == "default":
            return await self._apply_default(draft, step, actor)
        if control == "restart":
            return self._restart(draft)
        if control == "help":
            return FlowResult("prompt", draft=draft, step=step)
        if control == "ok":
            if step.kind in ("multiselect", "weekdays"):
                return await self._commit_pending(draft, step, actor)
            return FlowResult("prompt", draft=draft, step=step, text="当前步骤无需完成操作")
        if control == "clear":
            if step.kind in ("multiselect", "weekdays"):
                draft.ui_state["pending"] = []
                draft.ui_state["pending_key"] = step.key
                return FlowResult("prompt", draft=draft, step=step)
            return FlowResult("prompt", draft=draft, step=step, text="当前步骤无需清空")
        if control == "all":
            if step.kind in ("multiselect", "weekdays"):
                pending = [
                    option.get("value")
                    for option in step.options or []
                    if isinstance(option, dict)
                    and option.get("value") is not None
                    and str(option.get("value")) != "__all__"
                ]
                draft.ui_state["pending"] = pending
                draft.ui_state["pending_key"] = step.key
                draft.ui_state["invalid"] = 0
                return FlowResult("prompt", draft=draft, step=step)
            return FlowResult("prompt", draft=draft, step=step, text="当前步骤无需全选")
        if control == "workdays":
            if step.kind == "weekdays" or step.key == STEP_WD:
                draft.ui_state["pending"] = [1, 2, 3, 4, 5]
                draft.ui_state["pending_key"] = step.key
                draft.ui_state["invalid"] = 0
                return FlowResult("prompt", draft=draft, step=step)
            return FlowResult(
                "prompt", draft=draft, step=step, text="当前步骤无需工作日快捷选择"
            )
        if control == "confirm":
            if step.kind == "confirm":
                return await self._execute_step(draft, step, actor)
            return FlowResult("prompt", draft=draft, step=step, text="当前步骤无法确认")
        return FlowResult("prompt", draft=draft, step=step)

    @staticmethod
    def _is_single_choice_step(step: Step) -> bool:
        """多选步骤是否只有一个可选项（不含全选等控制值）。"""
        values = [
            option.get("value")
            for option in (step.options or [])
            if isinstance(option, dict)
            and option.get("value") is not None
            and str(option.get("value")) != "__all__"
        ]
        return len(values) == 1

    def _toggle_pending(self, draft: Draft, step: Step, value: Any) -> FlowResult:
        pending = draft.ui_state.get("pending")
        if not isinstance(pending, list):
            pending = self._current_multi_value(draft, step)
        if str(value) == "__all__":
            pending = [
                option.get("value")
                for option in step.options or []
                if str(option.get("value")) != "__all__"
            ]
        else:
            canonical = None
            for option in step.options or []:
                opt_value = option.get("value")
                if same_value(opt_value, value):
                    canonical = opt_value
                    break
            if canonical is None:
                return FlowResult("prompt", draft=draft, step=step, text="无效选项")
            if any(same_value(canonical, seen) for seen in pending):
                pending = [seen for seen in pending if not same_value(canonical, seen)]
            else:
                pending = list(pending) + [canonical]
        draft.ui_state["pending"] = pending
        draft.ui_state["pending_key"] = step.key
        draft.ui_state["invalid"] = 0
        return FlowResult("prompt", draft=draft, step=step)

    async def _commit_pending(
        self, draft: Draft, step: Step, actor: Actor | None
    ) -> FlowResult:
        pending = draft.ui_state.get("pending")
        if not isinstance(pending, list):
            pending = self._current_multi_value(draft, step)
        if not pending:
            required = bool((step.meta or {}).get("required", True))
            if step.kind == "weekdays" or step.key == STEP_USEL:
                required = True
            if required:
                return FlowResult("prompt", draft=draft, step=step, text="请至少选择一项")
            if isinstance(step.default, list):
                pending = list(step.default)
            else:
                pending = []
        parsed = self._canonical_multi(step, list(pending))
        try:
            special = await self._apply_value(draft, step, parsed, actor, from_button=True)
        except StepError as exc:
            return FlowResult("prompt", draft=draft, step=step, text=str(exc))
        if special is not None:
            return special
        draft.ui_state["invalid"] = 0
        draft.ui_state.pop("pending", None)
        draft.ui_state.pop("pending_key", None)
        return self._advance_after_apply(draft, step, parsed, actor)

    async def _apply_default(
        self, draft: Draft, step: Step, actor: Actor | None
    ) -> FlowResult:
        if step.default is None:
            return FlowResult("prompt", draft=draft, step=step, text="该步骤没有默认值")
        default = step.default
        if step.kind in ("multiselect", "weekdays"):
            if isinstance(default, (list, tuple, set)):
                parsed: Any = list(default)
            else:
                parsed = [default]
            parsed = self._canonical_multi(step, parsed) or parsed
        elif step.kind == "time":
            normalized = normalize_time_hhmm(default)
            if normalized is None:
                return FlowResult("prompt", draft=draft, step=step, text="该步骤默认值无效")
            parsed = normalized
        else:
            parsed = default
        try:
            special = await self._apply_value(draft, step, parsed, actor, from_button=True)
        except StepError as exc:
            return FlowResult("prompt", draft=draft, step=step, text=str(exc))
        if special is not None:
            return special
        draft.ui_state["invalid"] = 0
        draft.ui_state.pop("pending", None)
        draft.ui_state.pop("pending_key", None)
        return self._advance_after_apply(draft, step, parsed, actor)

    def _go_back(self, draft: Draft, step: Step, steps: list[Step]) -> FlowResult:
        index = next((idx for idx, item in enumerate(steps) if item.key == step.key), -1)
        if index <= 0:
            return FlowResult("prompt", draft=draft, step=step, text="已经是第一步")
        previous = steps[index - 1]
        draft.ui_state.pop("pending", None)
        draft.ui_state.pop("pending_key", None)
        draft.ui_state.pop("awaiting_text", None)
        self._clear_nav_state(draft)
        self._prepare_step(draft, previous)
        self._remember_steps(draft, steps)
        return FlowResult("prompt", draft=draft, step=previous)

    def _conflict_back(self, draft: Draft) -> FlowResult:
        """冲突页返回：回到确认页之前的最后一个步骤（跳过 confirm）。"""
        draft.ui_state.pop("conflict_item_id", None)
        steps = self._steps_for(draft)
        candidates = [step for step in steps if step.key != STEP_CONFIRM]
        if not candidates:
            return FlowResult("finish", text="流程步骤已失效，请回复 /订阅 重新开始")
        target = candidates[-1]
        self._prepare_step(draft, target)
        return FlowResult("prompt", draft=draft, step=target)

    def _restart(self, draft: Draft) -> FlowResult:
        flow_type = draft.flow_type
        actor_payload = draft.ui_state.get("actor")
        started = draft.ui_state.get("started_at") or now_iso()
        draft.provider_id = ""
        draft.item_id = None
        draft.params = {}
        draft.frequency = "daily"
        draft.weekdays = []
        draft.time_hhmm = "08:00"
        draft.step_key = ""
        # 重来只重置业务字段，保留自己发出的卡片标识以便继续原位刷新
        card_state = {
            key: draft.ui_state[key]
            for key in ("card_id", "card_message_id")
            if draft.ui_state.get(key)
        }
        draft.ui_state = {"started_at": started}
        draft.ui_state.update(card_state)
        if actor_payload:
            draft.ui_state["actor"] = actor_payload
        first_key = {
            "subscribe": STEP_SRC,
            "modify": STEP_ITEM,
            "unsubscribe": STEP_USEL,
        }.get(flow_type, STEP_SRC)
        steps = self._steps_for(draft)
        step = self._find_step(steps, first_key) or (steps[0] if steps else None)
        if step is None:
            return FlowResult("finish", text="流程步骤已失效，请回复 /订阅 重新开始")
        self._prepare_step(draft, step)
        self._remember_steps(draft, steps)
        return FlowResult("prompt", draft=draft, step=step, text="已重置流程")

    async def _apply_value(
        self,
        draft: Draft,
        step: Step,
        value: Any,
        actor: Actor | None,
        *,
        from_button: bool = False,
    ) -> FlowResult | None:
        key = step.key
        if key == STEP_CONFLICT:
            option = str(value)
            if option == "merge":
                return await self._execute_conflict_merge(draft, actor)
            if option == "back":
                return self._conflict_back(draft)
            if option == "quit":
                return FlowResult("finish", text="已取消，未保存")
            raise StepError("无效选项")
        if key == STEP_SRC:
            provider = self._provider(str(value))
            if provider is None:
                raise StepError("内容源不存在")
            if not self._provider_enabled(provider):
                raise StepError("内容源未启用")
            health = provider_health(provider, self.config)
            if not bool(health.get("ready")):
                raise StepError("内容源当前不可用")
            draft.provider_id = provider.id
            draft.params = {
                spec.name: copy.deepcopy(spec.default)
                for spec in getattr(provider, "params", None) or []
            }
            frequency, time_hhmm = self._default_schedule(provider, draft)
            draft.frequency = frequency
            draft.time_hhmm = time_hhmm
            draft.weekdays = []
            for name in (
                "op_done",
                "scope",
                "original",
                "pending",
                "pending_key",
                "selected_ids",
                "conflict_item_id",
                "group",
                "group_step",
                "page",
                "page_step",
            ):
                draft.ui_state.pop(name, None)
            return None
        if key == STEP_OP:
            option = str(value)
            if option == "add":
                draft.ui_state["op_done"] = True
                draft.ui_state.pop("pending", None)
                draft.ui_state.pop("pending_key", None)
                return None
            if option == "modify":
                draft.flow_type = "modify"
                draft.item_id = None
                for name in (
                    "scope",
                    "original",
                    "op_done",
                    "pending",
                    "pending_key",
                    "selected_ids",
                    "conflict_item_id",
                ):
                    draft.ui_state.pop(name, None)
                return None
            if option == "back":
                draft.provider_id = ""
                draft.params = {}
                for name in (
                    "scope",
                    "original",
                    "op_done",
                    "pending",
                    "pending_key",
                    "conflict_item_id",
                ):
                    draft.ui_state.pop(name, None)
                return None
            raise StepError("无效选项")
        if key == STEP_ITEM:
            try:
                item_id = int(value)
            except (TypeError, ValueError):
                raise StepError("无效选项") from None
            items = self._manageable_items_for_draft(draft)
            target = next((item for item in items if item.id == item_id), None)
            if target is None:
                raise StepError("订阅项不存在或无权操作")
            provider = self._provider(target.provider_id)
            if provider is None:
                raise StepError("内容源不存在")
            draft.item_id = target.id
            draft.provider_id = target.provider_id
            draft.params = copy.deepcopy(target.params)
            draft.frequency = target.frequency
            draft.weekdays = list(target.weekdays)
            draft.time_hhmm = target.time_hhmm
            draft.ui_state["original"] = {
                "params": copy.deepcopy(target.params),
                "frequency": target.frequency,
                "weekdays": list(target.weekdays),
                "time_hhmm": target.time_hhmm,
            }
            for name in (
                "scope",
                "pending",
                "pending_key",
                "conflict_item_id",
            ):
                draft.ui_state.pop(name, None)
            return None
        if key == STEP_SCOPE:
            option = str(value)
            if option not in ("params", "schedule", "all"):
                raise StepError("无效选项")
            draft.ui_state["scope"] = option
            draft.ui_state.pop("pending", None)
            draft.ui_state.pop("pending_key", None)
            return None
        if key == STEP_FREQ:
            provider = self._provider(draft.provider_id)
            options = (
                self._frequency_options(provider, draft)
                if provider is not None
                else [{"value": value} for value in FREQUENCIES]
            )
            allowed = {opt.get("value") for opt in options}
            if str(value) not in allowed:
                raise StepError("无效的推送频率")
            draft.frequency = str(value)
            if draft.frequency != "weekly":
                draft.weekdays = []
            draft.ui_state.pop("pending", None)
            draft.ui_state.pop("pending_key", None)
            return None
        if key == STEP_WD:
            days = self._canonical_multi(step, list(value or []))
            if not days:
                raise StepError("每周推送请至少选择一天")
            draft.weekdays = days
            draft.ui_state.pop("pending", None)
            draft.ui_state.pop("pending_key", None)
            return None
        if key == STEP_TIME:
            normalized = normalize_time_hhmm(value)
            if normalized is None:
                raise StepError("时间格式应为 HH:MM（如 08:30）")
            draft.time_hhmm = normalized
            draft.ui_state.pop("time_input", None)
            return None
        if key == STEP_USEL:
            items = self._manageable_items_for_draft(draft)
            allowed_ids = {item.id for item in items if item.id is not None}
            ids: list[int] = []
            for raw_id in value or []:
                try:
                    item_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if item_id in allowed_ids and item_id not in ids:
                    ids.append(item_id)
            if not ids:
                raise StepError("请至少选择一项")
            draft.ui_state["selected_ids"] = ids
            draft.ui_state.pop("pending", None)
            draft.ui_state.pop("pending_key", None)
            return None
        param = (step.meta or {}).get("param") or (
            key if self._provider(draft.provider_id) is not None else None
        )
        if param:
            draft.params[param] = value
            draft.ui_state.pop("pending", None)
            draft.ui_state.pop("pending_key", None)
            self._clear_nav_state(draft)
            return None
        raise StepError("无效操作")

    def _advance_after_apply(
        self,
        draft: Draft,
        prev_step: Step,
        parsed: Any,
        actor: Actor | None,
        *,
        notice: str = "",
    ) -> FlowResult:
        new_steps = self._steps_for(draft)
        next_step: Step | None = None
        if prev_step.key == STEP_OP:
            if draft.flow_type == "modify":
                next_step = new_steps[0] if new_steps else None
            elif draft.ui_state.get("op_done"):
                src_index = next(
                    (idx for idx, step in enumerate(new_steps) if step.key == STEP_SRC),
                    -1,
                )
                if 0 <= src_index and src_index + 1 < len(new_steps):
                    next_step = new_steps[src_index + 1]
                else:
                    next_step = new_steps[0] if new_steps else None
            else:
                next_step = new_steps[0] if new_steps else None
        else:
            index = next(
                (idx for idx, step in enumerate(new_steps) if step.key == prev_step.key),
                -1,
            )
            if index >= 0:
                if index + 1 < len(new_steps):
                    next_step = new_steps[index + 1]
        if next_step is None:
            return FlowResult("finish", text="流程已结束")
        self._prepare_step(draft, next_step)
        if (
            next_step.key == STEP_CONFIRM
            and draft.flow_type == "modify"
            and self._modify_unchanged(draft)
        ):
            return FlowResult("finish", text="未做修改")
        if next_step.key == STEP_CONFIRM:
            # 进入确认步：重新取带重复项 / 额度检查的完整确认步
            refreshed = self._find_step(self._steps_for(draft), STEP_CONFIRM)
            if refreshed is not None:
                next_step = refreshed
        else:
            # 步进只改草稿状态，非确认步骤列表与 step_key 无关，直接登记复用
            self._remember_steps(draft, new_steps)
        return FlowResult("prompt", draft=draft, step=next_step, text=notice)

    # ---- 确认执行 ---------------------------------------------------------

    async def _execute_step(
        self, draft: Draft, step: Step, actor: Actor | None
    ) -> FlowResult:
        if step.key == STEP_UCONFIRM:
            return await self._execute_unsubscribe(draft, actor)
        if step.key == STEP_CONFIRM:
            if draft.flow_type == "modify":
                return await self._execute_modify(draft, actor)
            return await self._execute_subscribe(draft, actor)
        return FlowResult("prompt", draft=draft, step=step, text="当前步骤无法确认")

    @staticmethod
    def _execute_schedule(draft: Draft) -> tuple[str, list[int], str, str]:
        """校验并规范化执行期调度（频率 / 推送日 / 推送时间）。

        返回 (frequency, weekdays, time_hhmm, error)；error 非空表示校验失败。
        脏 weekdays 等异常在此收敛为错误文案，不再向调用方抛出。
        """
        frequency = str(draft.frequency or "")
        if frequency not in FREQUENCIES:
            return "", [], "", "推送频率不合法"
        try:
            weekdays = (
                sorted({int(day) for day in draft.weekdays})
                if frequency == "weekly"
                else []
            )
        except (TypeError, ValueError):
            return "", [], "", "星期取值应为 1-7"
        time_hhmm = normalize_time_hhmm(draft.time_hhmm)
        if time_hhmm is None:
            return "", [], "", "推送时间格式应为 HH:MM"
        return frequency, weekdays, time_hhmm, ""

    @staticmethod
    def _updated_item(
        item: SubscriptionItem,
        *,
        params: dict,
        params_key: str,
        frequency: str,
        weekdays: list[int],
        time_hhmm: str,
    ) -> SubscriptionItem:
        """基于原订阅项构造更新后的副本（保留 id / 可见性 / 创建时间等）。"""
        return SubscriptionItem(
            id=item.id,
            subscription_id=item.subscription_id,
            provider_id=item.provider_id,
            params=params,
            params_key=params_key,
            frequency=frequency,
            weekdays=weekdays,
            time_hhmm=time_hhmm,
            enabled=item.enabled,
            visibility=item.visibility,
            owner_sender_id=item.owner_sender_id,
            created_at=item.created_at,
            updated_at=item.updated_at,
        )

    async def _execute_subscribe(self, draft: Draft, actor: Actor | None) -> FlowResult:
        provider = self._provider(draft.provider_id)
        if provider is None:
            return FlowResult(
                "finish", text="内容源不存在，流程已结束，回复 /订阅 重新开始"
            )
        try:
            params, params_key = normalize_params(provider, draft.params)
        except Exception as exc:
            return FlowResult("finish", text=f"参数有误：{exc}，回复 /订阅 重新开始")
        scope = draft.scope
        if actor is not None:
            decision = check_can_subscribe(actor, self.prefs)
            if not decision.allowed:
                return FlowResult("finish", text=decision.reason or "订阅被拒绝")
            scope = self._scope_for(actor, decision)
            draft.scope = scope
        visibility = "self_only" if scope == "self_only" else "group"
        owner = actor.sender_id if visibility == "self_only" and actor is not None else None
        umo = actor.umo if actor is not None else self._draft_umo(draft)
        sender_id = actor.sender_id if actor is not None else ""
        frequency = str(draft.frequency or "daily")
        if frequency not in FREQUENCIES:
            frequency = "daily"
        fixed = self._fixed_frequency(provider)
        if self._is_event_only(provider, draft.params):
            # 所选值全部为事件触发
            frequency = "event"
        elif fixed:
            # 内容源声明固定频率：忽略草稿频率，按声明值落库
            frequency = fixed
        weekdays = list(draft.weekdays or []) if frequency == "weekly" else []
        time_hhmm = str(draft.time_hhmm or "08:00")
        try:
            subscription = self.service.ensure_subscription(
                umo=umo, created_by=sender_id or ""
            )
        except SubscriptionDenied as exc:
            return FlowResult("finish", text=str(exc) or "订阅被拒绝")
        except SubscriptionError as exc:
            return FlowResult("finish", text=str(exc))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 订阅失败: {exc}")
            return FlowResult("finish", text=f"订阅失败：{exc}")

        item = SubscriptionItem(
            provider_id=provider.id,
            params=params,
            params_key=params_key,
            frequency=frequency,
            weekdays=weekdays,
            time_hhmm=time_hhmm,
            visibility=visibility,
            owner_sender_id=owner,
        )
        try:
            created_item = self.service.create_item(subscription, item, actor=actor)
        except SubscriptionAlreadyExists:
            return FlowResult(
                "finish",
                text="已订阅相同内容，可发送 /修改订阅 修改，或回复 退出 取消",
            )
        except SubscriptionDenied as exc:
            return FlowResult("finish", text=str(exc) or "订阅被拒绝")
        except SubscriptionError as exc:
            return FlowResult("finish", text=str(exc))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 订阅失败: {exc}")
            return FlowResult("finish", text=f"订阅失败：{exc}")
        try:
            count = int(self.service.count_items(subscription.id))
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 统计会话订阅项数失败: {exc}")
            count = 0
        if count <= 0:
            count = 1
        lines = [
            f"🎉 订阅成功（本会话第 {count} 项）",
            f"内容：{provider.name}",
            f"参数：{format_params(provider, created_item.params)}",
            f"频率：{format_schedule(created_item.frequency, created_item.weekdays, created_item.time_hhmm)}",
            "发送 /我的订阅 查看，/退订 可取消",
        ]
        return FlowResult("finish", text="\n".join(lines))

    async def _execute_modify(self, draft: Draft, actor: Actor | None) -> FlowResult:
        if draft.item_id is None:
            return FlowResult("finish", text="订阅项不存在，流程已结束")
        item = self.service.get_item(draft.item_id)
        if item is None or item.cancelled:
            return FlowResult("finish", text="订阅项不存在或已退订，流程已结束")
        provider = self._provider(item.provider_id) or self._provider(draft.provider_id)
        if provider is None:
            return FlowResult("finish", text="内容源不存在，流程已结束")
        subscription = self.service.get_subscription(item.subscription_id)
        decision = self._can_manage_item(actor, subscription, item)
        if not decision.allowed:
            return FlowResult("finish", text=decision.reason or "无权修改该订阅项")
        try:
            params, params_key = normalize_params(provider, draft.params)
        except Exception as exc:
            return FlowResult("finish", text=f"参数有误：{exc}")
        frequency, weekdays, time_hhmm, error = self._execute_schedule(draft)
        if error:
            return FlowResult("finish", text=error)
        fixed = self._fixed_frequency(provider)
        if fixed:
            frequency, weekdays = fixed, []
        if (
            self._params_semantically_equal(provider, params, item.params)
            and frequency == item.frequency
            and weekdays == sorted(item.weekdays or [])
            and time_hhmm == item.time_hhmm
        ):
            return FlowResult("finish", text="未做修改")
        updated = self._updated_item(
            item,
            params=params,
            params_key=params_key,
            frequency=frequency,
            weekdays=weekdays,
            time_hhmm=time_hhmm,
        )
        try:
            saved = self.service.update_item(updated, actor=actor)
        except SubscriptionAlreadyExists as exc:
            conflict_id = getattr(getattr(exc, "item", None), "id", None)
            draft.ui_state["conflict_item_id"] = conflict_id
            draft.step_key = STEP_CONFLICT
            conflict_step = self._conflict_step(conflict_id, draft)
            self._prepare_step(draft, conflict_step)
            return FlowResult("prompt", draft=draft, step=conflict_step)
        except SubscriptionDenied as exc:
            return FlowResult("finish", text=str(exc) or "修改被拒绝")
        except SubscriptionError as exc:
            return FlowResult("finish", text=str(exc))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 修改失败: {exc}")
            return FlowResult("finish", text=f"修改失败：{exc}")
        lines = [
            f"🎉 已更新第 {saved.id} 项订阅",
            f"内容：{provider.name}",
            f"参数：{format_params(provider, saved.params)}",
            f"频率：{format_schedule(saved.frequency, saved.weekdays, saved.time_hhmm)}",
        ]
        return FlowResult("finish", text="\n".join(lines))

    async def _execute_conflict_merge(
        self, draft: Draft, actor: Actor | None
    ) -> FlowResult:
        item_id = draft.item_id
        raw_conflict = draft.ui_state.get("conflict_item_id")
        if item_id is None or raw_conflict is None:
            return FlowResult("finish", text="订阅项不存在，流程已结束")
        try:
            conflict_id = int(raw_conflict)
        except (TypeError, ValueError):
            return FlowResult("finish", text="订阅项不存在，流程已结束")
        item = self.service.get_item(item_id)
        if item is None or item.cancelled:
            return FlowResult("finish", text="订阅项不存在或已退订，流程已结束")
        subscription = self.service.get_subscription(item.subscription_id)
        decision = self._can_manage_item(actor, subscription, item)
        if not decision.allowed:
            return FlowResult("finish", text=decision.reason or "无权操作该订阅项")
        provider = self._provider(item.provider_id)
        if provider is None:
            return FlowResult("finish", text="内容源不存在，流程已结束")
        try:
            params, params_key = normalize_params(provider, draft.params)
        except Exception as exc:
            return FlowResult("finish", text=f"参数有误：{exc}")
        frequency, weekdays, time_hhmm, error = self._execute_schedule(draft)
        if error:
            return FlowResult("finish", text=error)
        fixed = self._fixed_frequency(provider)
        if fixed:
            frequency, weekdays = fixed, []
        updated = self._updated_item(
            item,
            params=params,
            params_key=params_key,
            frequency=frequency,
            weekdays=weekdays,
            time_hhmm=time_hhmm,
        )
        try:
            # 合并与更新在同一事务内完成，任一步失败整体回滚
            self.service.merge_item_update(item_id, conflict_id, updated, actor=actor)
        except SubscriptionAlreadyExists as exc:
            conflict_id = getattr(getattr(exc, "item", None), "id", None)
            draft.ui_state["conflict_item_id"] = conflict_id
            draft.step_key = STEP_CONFLICT
            conflict_step = self._conflict_step(conflict_id, draft)
            self._prepare_step(draft, conflict_step)
            return FlowResult("prompt", draft=draft, step=conflict_step)
        except SubscriptionDenied as exc:
            return FlowResult("finish", text=str(exc) or "合并被拒绝")
        except SubscriptionError as exc:
            return FlowResult("finish", text=str(exc))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 合并失败: {exc}")
            return FlowResult("finish", text=f"合并失败：{exc}")
        return FlowResult("finish", text=f"🎉 已合并重复项并更新第 {item_id} 项订阅")

    async def _execute_unsubscribe(self, draft: Draft, actor: Actor | None) -> FlowResult:
        ids = self._selected_ids(draft)
        if not ids:
            return FlowResult("finish", text="未选择要退订的订阅项")
        umo = actor.umo if actor is not None else self._draft_umo(draft)
        subscription = (
            self.service.get_subscription_by_target(umo)
            if self.service is not None
            else None
        )
        if subscription is None:
            return FlowResult("finish", text="暂无可退订的订阅项")
        valid_ids: list[int] = []
        for item_id in ids:
            item = self.service.get_item(item_id)
            if item is None or item.cancelled or item.subscription_id != subscription.id:
                continue
            decision = self._can_manage_item(actor, subscription, item)
            if not decision.allowed:
                return FlowResult("finish", text=decision.reason or "无权退订该订阅项")
            valid_ids.append(item_id)
        if not valid_ids:
            return FlowResult("finish", text="暂无可退订的订阅项")
        try:
            deleted = self.service.delete_items(valid_ids, actor=actor)
        except SubscriptionDenied as exc:
            return FlowResult("finish", text=str(exc) or "退订被拒绝")
        except SubscriptionError as exc:
            return FlowResult("finish", text=str(exc))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 退订失败: {exc}")
            return FlowResult("finish", text=f"退订失败：{exc}")
        return FlowResult("finish", text=f"已退订 {deleted} 项")

    # ---- 修改差异汇总 -----------------------------------------------------

    @staticmethod
    def _param_value_text(provider: Any, spec: Any, value: Any) -> str:
        text = format_params(provider, {spec.name: value})
        prefix = f"{spec.label}："
        if text.startswith(prefix):
            return text[len(prefix) :]
        return text

    @staticmethod
    def _param_compare_value(spec: Any, value: Any) -> Any:
        """参数比较值：多选参数兼容标量 / 列表，统一为字符串列表比较。"""
        if getattr(spec, "type", "") == "multiselect":
            return SubscriptionFlow._value_list(value)
        return value

    @classmethod
    def _params_semantically_equal(cls, provider: Any, left: Any, right: Any) -> bool:
        specs = list(getattr(provider, "params", None) or [])
        left = left if isinstance(left, dict) else {}
        right = right if isinstance(right, dict) else {}
        if not specs:
            return left == right
        for spec in specs:
            old_value = left.get(spec.name, getattr(spec, "default", None))
            new_value = right.get(spec.name, getattr(spec, "default", None))
            if cls._param_compare_value(spec, old_value) != cls._param_compare_value(
                spec, new_value
            ):
                return False
        return True

    @staticmethod
    def _normalize_weekdays(days: Any) -> list[int]:
        """把任意 weekdays 输入规范为 1-7 的排序列表；非法值忽略。"""
        values: set[int] = set()
        for raw in days or []:
            try:
                day = int(raw)
            except (TypeError, ValueError):
                continue
            if 1 <= day <= 7:
                values.add(day)
        return sorted(values)

    @classmethod
    def _weekdays_text(cls, days: Any) -> str:
        values = cls._normalize_weekdays(days)
        if not values:
            return "无"
        return "、".join(_WEEKDAY_NAMES[day] for day in values)

    def _modify_diff_lines(self, provider: Any, draft: Draft) -> list[str]:
        original = draft.ui_state.get("original")
        if not isinstance(original, dict):
            original = {}
        old_params = original.get("params") or {}
        try:
            new_params, _ = normalize_params(provider, draft.params)
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 修改预览参数规范化失败: {exc}")
            new_params = dict(draft.params or {})
        lines: list[str] = []
        for spec in getattr(provider, "params", None) or []:
            old_present = spec.name in old_params
            new_present = spec.name in new_params
            if not old_present and not new_present:
                continue
            old_value = old_params.get(spec.name, spec.default)
            new_value = new_params.get(spec.name, spec.default)
            old_text = self._param_value_text(provider, spec, old_value)
            new_text = self._param_value_text(provider, spec, new_value)
            if self._param_compare_value(spec, old_value) == self._param_compare_value(
                spec, new_value
            ):
                lines.append(f"{spec.label}：{new_text}（不变）")
            else:
                lines.append(f"{spec.label}：{old_text} → {new_text}")
        old_freq = str(original.get("frequency") or "daily")
        new_freq = str(draft.frequency or "daily")
        fixed = self._fixed_frequency(provider)
        if fixed:
            # 与执行期一致：声明固定频率的内容源按固定频率展示差异，而非草稿频率
            new_freq = fixed
        old_freq_text = _FREQ_LABELS.get(old_freq, old_freq)
        new_freq_text = _FREQ_LABELS.get(new_freq, new_freq)
        if old_freq == new_freq:
            lines.append(f"推送频率：{new_freq_text}（不变）")
        else:
            lines.append(f"推送频率：{old_freq_text} → {new_freq_text}")
        if old_freq == "weekly" or new_freq == "weekly":
            old_days = original.get("weekdays") or []
            new_days = draft.weekdays if new_freq == "weekly" else []
            old_days_text = self._weekdays_text(old_days)
            new_days_text = self._weekdays_text(new_days)
            old_sorted = self._normalize_weekdays(old_days) if old_freq == "weekly" else []
            new_sorted = self._normalize_weekdays(new_days) if new_freq == "weekly" else []
            if old_sorted == new_sorted:
                lines.append(f"推送日：{new_days_text}（不变）")
            else:
                lines.append(f"推送日：{old_days_text} → {new_days_text}")
        old_time = str(original.get("time_hhmm") or "")
        new_time = str(draft.time_hhmm or "")
        if old_time == new_time:
            lines.append(f"推送时间：{new_time}（不变）")
        else:
            lines.append(f"推送时间：{old_time} → {new_time}")
        return lines

    def _modify_unchanged(self, draft: Draft) -> bool:
        provider = self._provider(draft.provider_id) if draft.provider_id else None
        if provider is None:
            return False
        original = draft.ui_state.get("original")
        if not isinstance(original, dict):
            return False
        try:
            new_params, _ = normalize_params(provider, draft.params)
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 修改无变更检测参数规范化失败: {exc}")
            return False
        if not self._params_semantically_equal(
            provider, new_params, (original.get("params") or {})
        ):
            return False
        if str(draft.frequency) != str(original.get("frequency") or "daily"):
            return False
        old_days = self._normalize_weekdays(original.get("weekdays"))
        if draft.frequency == "weekly":
            try:
                new_days = sorted({int(d) for d in draft.weekdays})
            except (TypeError, ValueError):
                return False
        else:
            new_days = []
        if new_days != old_days:
            return False
        return str(draft.time_hhmm) == str(original.get("time_hhmm") or "")

    # ---- 发送辅助 ---------------------------------------------------------

    async def _send_plain(self, event: Any, text: str) -> None:
        try:
            await event.send(_make_chain([Plain(text)]))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 发送消息失败: {exc}")

    def _draft_page(self, draft: Draft) -> int:
        try:
            return max(1, int(draft.ui_state.get("page", 1) or 1))
        except (TypeError, ValueError):
            return 1

    def _render_text_prompt(self, step: Step, notice: str = "", page: int = 1) -> str:
        rendered = TextRenderer(page_size=MENU_PAGE_SIZE).render(step, page=page)
        if notice:
            return f"{notice}\n{rendered}"
        return rendered

    async def _send_text_prompt(
        self,
        event: Any,
        step: Step,
        notice: str = "",
        page: int = 1,
    ) -> None:
        await self._send_plain(event, self._render_text_prompt(step, notice, page=page))

    def _pending_labels(self, step: Step, pending: list[Any]) -> str:
        if not pending:
            return "（无）"
        options = list(step.options or [])
        labels: list[str] = []
        for value in pending:
            label = str(value)
            for option in options:
                if same_value(option.get("value"), value):
                    label = str(option.get("label") or option.get("value"))
                    break
            labels.append(label)
        return "、".join(labels)

    def _render_grouped_buttons(
        self, step: Step, draft: Draft, groups: dict[str, list[Any]]
    ) -> list[list[dict]]:
        """分组选项按钮：复用 ButtonBuilder 的选项行 / ✅ 前缀 / 控制行与连续 id。"""
        key = step.key
        builder = ButtonBuilder(key)
        multi = step.kind == "multiselect"
        current_group = draft.ui_state.get("group")
        in_group = isinstance(current_group, str) and current_group in groups
        param = (step.meta or {}).get("param") or key
        rows: list[list[dict]] = []
        pending: list[Any] = []
        if multi:
            raw_pending = draft.ui_state.get("pending")
            if isinstance(raw_pending, list):
                pending = list(raw_pending)
            else:
                pending = self._current_multi_value(draft, step)
        if in_group:
            options = [
                {"label": str(name), "value": name}
                for name in groups.get(current_group) or []
            ]
            if multi:
                selected = list(pending)
            else:
                current_value = draft.params.get(param)
                if current_value in (None, ""):
                    current_value = step.default
                selected = [current_value] if current_value not in (None, "") else []
        else:
            options = []
            for name, members in groups.items():
                label = str(name)
                if multi:
                    member_values = list(members)
                    count = sum(
                        1
                        for item in pending
                        if any(same_value(item, value) for value in member_values)
                    )
                    if count:
                        label = f"{label}（已选 {count}）"
                options.append({"label": label, "value": f"{GROUP_VALUE_PREFIX}{name}"})
            selected = []
        rows.extend(builder.option_buttons(options, selected, per_row=2))
        can_back = allow_back(step)
        controls: list[tuple[str, str, str]] = []
        if in_group:
            if multi:
                controls.append(("✅ 完成", "ok", "success"))
                controls.append(("🧹 清空", "clear", "default"))
                controls.append(("返回大区", "back_group", "default"))
                controls.append(("取消", "quit", "danger"))
            else:
                controls.append(("返回大区", "back_group", "default"))
                if can_back:
                    controls.append(("上一步", "back", "default"))
                controls.append(("取消", "quit", "danger"))
        else:
            if multi:
                controls.append(("✅ 完成", "ok", "success"))
                controls.append(("默认", "default", "default"))
                if can_back:
                    controls.append(("上一步", "back", "default"))
                controls.append(("取消", "quit", "danger"))
            else:
                if step.default is not None:
                    controls.append(("默认", "default", "default"))
                if can_back:
                    controls.append(("上一步", "back", "default"))
                controls.append(("取消", "quit", "danger"))
        if controls:
            rows.append(builder.control_buttons(controls))
        return rows

    def _render_buttons_body(
        self, step: Step, draft: Draft, notice: str = ""
    ) -> tuple[list[list[dict]], str]:
        groups = self._step_groups(step)
        pending: list[Any] = []
        if step.kind in ("multiselect", "weekdays") and draft.step_key == step.key:
            raw_pending = draft.ui_state.get("pending")
            pending = list(raw_pending) if isinstance(raw_pending, list) else []
        if groups:
            rows = self._render_grouped_buttons(step, draft, groups)
        else:
            rows = ButtonRenderer().render(
                step,
                pending=pending if step.kind in ("multiselect", "weekdays") else None,
            )
            if step.kind == "weekdays":
                rows.append(
                    [
                        {
                            "id": "wd_ok",
                            "label": "✅ 完成",
                            "data": {"s": step.key, "c": "ok"},
                            "style": "success",
                        },
                        {
                            "id": "wd_clear",
                            "label": "🧹 清空",
                            "data": {"s": step.key, "c": "clear"},
                            "style": "default",
                        },
                        {
                            "id": "wd_workdays",
                            "label": "工作日",
                            "data": {"s": step.key, "c": "workdays"},
                            "style": "default",
                        },
                        {
                            "id": "wd_all",
                            "label": "每天",
                            "data": {"s": step.key, "c": "all"},
                            "style": "default",
                        },
                    ]
                )
        lines: list[str] = []
        if notice:
            lines.append(notice)
        lines.append(step.prompt)
        if step.kind in ("multiselect", "weekdays") and draft.step_key == step.key:
            lines.append(
                f"已选（{len(pending)} 项）：" + self._pending_labels(step, pending)
            )
        return rows, "\n".join(lines)

    def _build_step_components(
        self, draft: Draft, step: Step, notice: str = ""
    ) -> list[Any] | None:
        if ActionRow is None or Button is None:
            return None
        rows, body = self._render_buttons_body(step, draft, notice)
        components: list[Any] = [Plain(body)]
        action_timeout = float(self.prefs.button_action_timeout)
        try:
            row_index = 0
            for raw_row in rows:
                if not isinstance(raw_row, list) or not raw_row:
                    continue
                row_index += 1
                buttons: list[Any] = []
                for idx, item in enumerate(raw_row, 1):
                    if not isinstance(item, dict):
                        continue
                    label = item.get("label")
                    data = item.get("data")
                    if not isinstance(label, str) or not label.strip():
                        continue
                    if not isinstance(data, dict):
                        continue
                    button_id = str(item.get("id") or "").strip()
                    if not button_id:
                        button_id = f"hub_f_{row_index}_{idx}"
                    style = item.get("style")
                    if style not in _BUTTON_STYLES:
                        style = "default"
                    buttons.append(
                        Button(
                            id=button_id,
                            label=label,
                            action=Button.CallbackAction(data=data),
                            style=Button.Style(style),
                        )
                    )
                if buttons:
                    components.append(
                        ActionRow(buttons=buttons, action_timeout=action_timeout)
                    )
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 构建按钮失败: {exc}")
            return None
        return components

    async def _send_step_buttons(
        self, event: Any, draft: Draft, step: Step, notice: str = ""
    ) -> bool:
        components = self._build_step_components(draft, step, notice)
        if not components:
            return False
        try:
            await event.send(_make_chain(components))
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 发送按钮失败: {exc}")
            return False
        # 回退发出的是普通消息而非 CardKit 实体卡，清掉旧卡片标识，
        # 避免后续点击误刷新上一张卡片；下次发送时会重新自建实体卡。
        if draft.ui_state.get("card_id") or draft.ui_state.get("card_message_id"):
            draft.ui_state.pop("card_id", None)
            draft.ui_state.pop("card_message_id", None)
            self._save_draft(draft)
        return True

    @staticmethod
    def _event_platform(event: Any) -> str:
        platform = ""
        getter = getattr(event, "get_platform_name", None)
        if callable(getter):
            try:
                platform = str(getter() or "")
            except Exception as exc:
                logger.debug(f"[推送中心][flow] 读取平台名失败: {exc}")
                platform = ""
        if not platform:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            platform = umo.split(":", 1)[0] if umo else ""
        return platform.strip().lower()

    @staticmethod
    def _message_type_for_event(event: Any) -> str:
        message_obj = getattr(event, "message_obj", None)
        raw_type = getattr(message_obj, "type", None)
        value = getattr(raw_type, "value", None)
        if value:
            return str(value)
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        parts = umo.split(":")
        if len(parts) >= 2 and parts[1]:
            return parts[1]
        return ""

    @staticmethod
    def _response_ok(response: Any) -> bool:
        success = getattr(response, "success", None)
        try:
            return bool(success()) if callable(success) else False
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 读取响应成功标记失败: {exc}")
            return False

    @staticmethod
    def _response_field(response: Any, field: str) -> str:
        """读取响应 data 里的字段（兼容对象与 dict）。"""
        data = getattr(response, "data", None)
        if isinstance(data, dict):
            value = data.get(field)
        else:
            value = getattr(data, field, None)
        return str(value or "").strip()

    @staticmethod
    def _event_str(event: Any, getter_name: str) -> str:
        """安全调用事件上的取 ID 方法，异常/缺失返回空串。"""
        getter = getattr(event, getter_name, None)
        if not callable(getter):
            return ""
        try:
            return str(getter() or "").strip()
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 读取事件字段 {getter_name} 失败: {exc}")
            return ""

    @staticmethod
    def _is_custom_time_button(button: Any, step_key: str) -> bool:
        """按钮是否为时间步骤的「✏️ 自定义」入口（data 形如 s=time,v=__custom__）。"""
        action = getattr(button, "action", None)
        data = getattr(action, "data", None)
        if not isinstance(data, dict):
            return False
        return (
            str(data.get("s")) == str(step_key)
            and str(data.get("v")) == "__custom__"
        )

    def _strip_custom_time_buttons(
        self, components: list[Any], step_key: str
    ) -> list[Any]:
        """构造剔除「自定义」按钮后的组件副本；按钮删空的行整行移除。"""
        if ActionRow is None:
            return list(components)
        filtered: list[Any] = []
        for comp in components:
            if not isinstance(comp, ActionRow):
                filtered.append(comp)
                continue
            buttons = list(getattr(comp, "buttons", None) or [])
            kept = [
                button
                for button in buttons
                if not self._is_custom_time_button(button, step_key)
            ]
            if not kept:
                continue
            if len(kept) == len(buttons):
                filtered.append(comp)
                continue
            try:
                row = ActionRow(
                    buttons=kept,
                    fallback_text=getattr(comp, "fallback_text", None),
                    action_timeout=getattr(comp, "action_timeout", None),
                )
            except Exception:
                row = copy.copy(comp)
                try:
                    row.buttons = kept
                except Exception:
                    continue
            filtered.append(row)
        return filtered

    def _time_form_context(
        self, draft: Draft | None, components: list[Any]
    ) -> dict[str, Any] | None:
        """当前步骤为时间步骤且组件含「自定义」按钮时返回表单注入参数。"""
        if draft is None:
            return None
        try:
            step = self._find_step(self._steps_for(draft), str(draft.step_key))
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 解析时间步骤失败: {exc}")
            return None
        if step is None or step.kind != "time":
            return None
        if ActionRow is None or not any(
            isinstance(comp, ActionRow)
            and any(
                self._is_custom_time_button(button, step.key)
                for button in (getattr(comp, "buttons", None) or [])
            )
            for comp in components
        ):
            return None
        return {
            "step_key": step.key,
            "default_value": str((draft.ui_state or {}).get("time_input") or ""),
        }

    def _mark_form_submit_button(self, element: Any) -> bool:
        """给表单提交按钮元素补 form_action_type 与 name；返回是否找到按钮。"""
        marked = False
        if isinstance(element, dict):
            if element.get("tag") == "button":
                element["form_action_type"] = "submit"
                element["name"] = "push_hub_time_submit"
                return True
            for value in element.values():
                if self._mark_form_submit_button(value):
                    marked = True
        elif isinstance(element, list):
            for item in element:
                if self._mark_form_submit_button(item):
                    marked = True
        return marked

    def _build_time_form_element(
        self,
        build_card: Any,
        message_type: str,
        step_key: str,
        default_value: str,
    ) -> dict[str, Any] | None:
        """用同一个 _build_button_card 生成提交按钮，组装 schema 2.0 表单元素。"""
        if Button is None or ActionRow is None:
            return None
        try:
            submit_row = ActionRow(
                buttons=[
                    Button(
                        id="push_hub_time_submit",
                        label="确认",
                        action=Button.CallbackAction(
                            data={"s": step_key, "v": "__form__"}
                        ),
                        style=Button.Style.PRIMARY,
                    )
                ],
                action_timeout=float(self.prefs.button_action_timeout),
            )
            submit_card = build_card([submit_row], message_type)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 构建时间表单提交按钮异常: {exc}")
            return None
        if not isinstance(submit_card, dict):
            return None
        body = submit_card.get("body")
        elements = body.get("elements") if isinstance(body, dict) else None
        if not isinstance(elements, list):
            return None
        submit_elements = [
            element
            for element in elements
            if isinstance(element, dict) and element.get("tag") != "markdown"
        ]
        marked = False
        for element in submit_elements:
            if self._mark_form_submit_button(element):
                marked = True
        if not marked:
            logger.warning("[推送中心][flow] 未找到时间表单提交按钮元素，跳过表单注入")
            return None
        form_elements: list[Any] = [
            {
                "tag": "input",
                "name": "custom_time",
                "required": True,
                "placeholder": {
                    "tag": "plain_text",
                    "content": "自定义时间，如 08:30",
                },
                "default_value": str(default_value or ""),
                "width": "fill",
            }
        ]
        form_elements.extend(submit_elements)
        return {
            "tag": "form",
            "name": "push_hub_time_form",
            "elements": form_elements,
        }

    def _build_card_json(
        self,
        components: list[Any],
        message_type: str,
        time_form: dict[str, Any] | None = None,
    ) -> str | None:
        """用飞书适配器的方法构建卡片 JSON，并确保 config.update_multi=True。

        传入 time_form 时在卡片 body.elements 末尾追加自定义时间输入表单，
        并剔除卡片原有的「✏️ 自定义」按钮（普通消息回退路径不传，保持原样）。
        平台适配器或 lark_oapi 不可用、构建异常时返回 None。
        """
        if not components or not message_type:
            return None
        try:
            from astrbot.core.platform.sources.lark.lark_event import (
                LarkMessageEvent,
            )
        except ImportError:
            return None
        build_card = getattr(LarkMessageEvent, "_build_button_card", None)
        if not callable(build_card):
            return None
        try:
            filtered_components = components
            step_key = STEP_TIME
            if isinstance(time_form, dict):
                step_key = str(time_form.get("step_key") or STEP_TIME)
                filtered_components = self._strip_custom_time_buttons(
                    components, step_key
                )
            card = build_card(filtered_components, message_type)
            if not isinstance(card, dict):
                return None
            if isinstance(time_form, dict):
                form_element = self._build_time_form_element(
                    build_card,
                    message_type,
                    step_key,
                    str(time_form.get("default_value") or ""),
                )
                if form_element is not None:
                    body = card.get("body")
                    if not isinstance(body, dict):
                        body = {}
                        card["body"] = body
                    elements = body.get("elements")
                    if not isinstance(elements, list):
                        elements = []
                        body["elements"] = elements
                    elements.append(form_element)
            config = card.get("config")
            if isinstance(config, dict):
                config["update_multi"] = True
            else:
                card["config"] = {"update_multi": True}
            return json.dumps(card, ensure_ascii=False)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 构建卡片异常，回退发送新消息: {exc}")
            return None

    def _card_update_lock(self, card_id: str) -> asyncio.Lock:
        lock = self._card_update_locks.get(card_id)
        if lock is not None:
            return lock
        self._prune_card_update_state()
        lock = asyncio.Lock()
        self._card_update_locks[card_id] = lock
        return lock

    def _prune_card_update_state(self) -> None:
        """淘汰长期未使用或超出上限的卡片更新状态（锁/时间戳/sequence）。"""
        now = time.monotonic()
        for cid in list(self._card_update_locks.keys()):
            lock = self._card_update_locks.get(cid)
            if lock is not None and lock.locked():
                continue
            last = self._card_update_last.get(cid)
            if last is not None and now - last < _CARD_STATE_TTL_SECONDS:
                continue
            self._card_update_locks.pop(cid, None)
            self._card_update_last.pop(cid, None)
            self._card_sequences.pop(cid, None)
        while len(self._card_update_locks) >= _MAX_CARD_UPDATE_LOCKS:
            evicted = False
            for cid in list(self._card_update_locks.keys()):
                lock = self._card_update_locks.get(cid)
                if lock is not None and lock.locked():
                    continue
                last = self._card_update_last.get(cid)
                if last is not None and now - last < _CARD_UPDATE_MIN_INTERVAL_SECONDS:
                    continue
                self._card_update_locks.pop(cid, None)
                self._card_update_last.pop(cid, None)
                self._card_sequences.pop(cid, None)
                evicted = True
                break
            if not evicted:
                break

    async def _wait_card_update_interval(self, card_id: str) -> None:
        """距该卡片上次更新完成不足最小间隔时等待剩余时间。"""
        last = self._card_update_last.get(card_id)
        if last is None:
            return
        remaining = _CARD_UPDATE_MIN_INTERVAL_SECONDS - (time.monotonic() - last)
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _send_own_card(
        self,
        event: Any,
        draft: Draft,
        components: list[Any],
        message_type: str,
    ) -> bool:
        """自己用 CardKit 建实体卡并发送，记录 card_id / message_id 供原位刷新。

        仅当平台为 lark、事件带含 cardkit 与 im 的飞书 bot、相关 import 成功
        且建卡与发送均成功时返回 True；任一条件不满足或失败返回 False，
        由调用方回退 event.send 发送卡片。
        """
        if self._event_platform(event) != PLATFORM_LARK:
            return False
        if draft is None or not components or not message_type:
            return False
        bot = getattr(event, "bot", None)
        if bot is None:
            return False
        card_api = getattr(getattr(bot, "cardkit", None), "v1", None)
        card_api = getattr(card_api, "card", None)
        message_api = getattr(getattr(bot, "im", None), "v1", None)
        message_api = getattr(message_api, "message", None)
        if not callable(getattr(card_api, "acreate", None)):
            return False
        if not callable(getattr(message_api, "acreate", None)):
            return False
        try:
            from lark_oapi.api.cardkit.v1 import (
                CreateCardRequest,
                CreateCardRequestBody,
            )
            from lark_oapi.api.im.v1 import (
                CreateMessageRequest,
                CreateMessageRequestBody,
            )
        except ImportError:
            return False
        card_json = self._build_card_json(
            components,
            message_type,
            time_form=self._time_form_context(draft, components),
        )
        if card_json is None:
            logger.warning("[推送中心][flow] 构建卡片失败，回退发送新消息")
            return False
        # 1) CardKit 建实体卡，拿到 card_id
        try:
            create_request = (
                CreateCardRequest.builder()
                .request_body(
                    CreateCardRequestBody.builder()
                    .type("card_json")
                    .data(card_json)
                    .build()
                )
                .build()
            )
            create_response = await card_api.acreate(create_request)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 创建实体卡片异常，回退发送新消息: {exc}")
            return False
        if not self._response_ok(create_response):
            logger.warning(
                "[推送中心][flow] 创建实体卡片失败，回退发送新消息: "
                f"code={getattr(create_response, 'code', None)} "
                f"msg={getattr(create_response, 'msg', None)}"
            )
            return False
        card_id = self._response_field(create_response, "card_id")
        if not card_id:
            logger.warning("[推送中心][flow] 创建实体卡片未返回 card_id，回退发送新消息")
            return False
        # 2) 发送实体卡消息：群聊发到 chat_id，私聊发给发送者 open_id
        if str(message_type) == GROUP_MESSAGE_TYPE:
            receive_id_type = RECEIVE_ID_TYPE_CHAT_ID
            receive_id = self._event_str(event, "get_group_id")
        else:
            receive_id_type = RECEIVE_ID_TYPE_OPEN_ID
            receive_id = self._event_str(event, "get_sender_id")
        if not receive_id:
            logger.warning("[推送中心][flow] 缺少卡片接收方 ID，回退发送新消息")
            return False
        content = json.dumps(
            {"type": "card", "data": {"card_id": card_id}}, ensure_ascii=False
        )
        try:
            send_request = (
                CreateMessageRequest.builder()
                .receive_id_type(receive_id_type)
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(receive_id)
                    .msg_type("interactive")
                    .content(content)
                    .build()
                )
                .build()
            )
            send_response = await message_api.acreate(send_request)
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 发送实体卡片消息异常，回退发送新消息: {exc}")
            return False
        if not self._response_ok(send_response):
            logger.warning(
                "[推送中心][flow] 发送实体卡片消息失败，回退发送新消息: "
                f"code={getattr(send_response, 'code', None)} "
                f"msg={getattr(send_response, 'msg', None)}"
            )
            return False
        message_id = self._response_field(send_response, "message_id")
        draft.ui_state["card_id"] = card_id
        draft.ui_state["card_message_id"] = message_id
        draft.ui_state["card_seq"] = 0
        self._save_draft(draft)
        logger.info(
            f"[推送中心][flow] 已发送实体卡片 card_id={card_id} message_id={message_id}"
        )
        return True

    async def _try_update_card(
        self,
        event: Any,
        draft: Draft,
        components: list[Any],
        message_type: str,
        *,
        force: bool = False,
    ) -> bool:
        """用飞书 CardKit 实体更新接口原位刷新自己发出的卡片。

        只使用草稿 ui_state 中记录的 card_id（由 _send_own_card 写入），不再
        读取原消息。仅当平台为 lark、草稿有 card_id、事件带飞书 bot（含
        cardkit）且适配器卡片构建方法与 lark_oapi 接口均可用时执行；任一条件
        不满足或调用失败均返回 False，由调用方决定回退策略。

        单卡原位更新次数上限在卡片锁内检查，失败 / 异常不消耗额度；
        force=True（收尾卡片）时忽略次数上限。
        """
        if not _CARD_INPLACE_UPDATE_ENABLED:
            return False
        if self._event_platform(event) != PLATFORM_LARK:
            return False
        if draft is None or not components or not message_type:
            return False
        card_id = str((draft.ui_state or {}).get("card_id") or "").strip()
        if not card_id:
            return False
        bot = getattr(event, "bot", None)
        if bot is None:
            return False
        card_api = getattr(getattr(bot, "cardkit", None), "v1", None)
        card_api = getattr(card_api, "card", None)
        if not callable(getattr(card_api, "aupdate", None)):
            return False
        try:
            from lark_oapi.api.cardkit.v1 import (
                Card,
                UpdateCardRequest,
                UpdateCardRequestBody,
            )
        except ImportError:
            return False
        card_json = self._build_card_json(
            components,
            message_type,
            time_form=self._time_form_context(draft, components),
        )
        if card_json is None:
            logger.warning("[推送中心][flow] 构建卡片失败，无法原位刷新")
            return False
        # 同一张卡片的 CardKit 更新串行并限速，避免连点并发更新被飞书限流丢弃
        lock = self._card_update_lock(card_id)
        async with lock:
            stored = self._card_sequences.get(card_id)
            if stored is None:
                # 内存丢失（插件热重载 / 新实例）时回退到草稿中持久化的 sequence
                stored = (draft.ui_state or {}).get("card_seq") or 0
            current = int(stored)
            if not force and current >= _MAX_CARD_UPDATES_PER_CARD:
                return False
            await self._wait_card_update_interval(card_id)

            async def _send_update(sequence: int):
                try:
                    card_obj = Card.builder().type("card_json").data(card_json).build()
                    body = (
                        UpdateCardRequestBody.builder()
                        .card(card_obj)
                        .sequence(sequence)
                        .uuid(str(uuid.uuid4()))
                        .build()
                    )
                    request = (
                        UpdateCardRequest.builder()
                        .card_id(card_id)
                        .request_body(body)
                        .build()
                    )
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][flow] 构建卡片更新请求异常，回退发送新消息: {exc}"
                    )
                    return None
                try:
                    return await card_api.aupdate(request)
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][flow] 原位刷新卡片异常，回退发送新消息: {exc}"
                    )
                    return None
                finally:
                    self._card_update_last[card_id] = time.monotonic()

            sequence = current + 1
            response = await _send_update(sequence)
            if response is None:
                return False
            if (
                not self._response_ok(response)
                and getattr(response, "code", None) == 300317
            ):
                # 飞书实体卡仍记录着更大的 sequence（如热重载后从 0 重来）：
                # 以秒级时间戳为下限重试一次，保证严格递增。
                retry_sequence = max(sequence + 1, int(time.time()))
                await self._wait_card_update_interval(card_id)
                response = await _send_update(retry_sequence)
                if response is None:
                    return False
                if self._response_ok(response):
                    sequence = retry_sequence
            if not self._response_ok(response):
                logger.warning(
                    "[推送中心][flow] 原位刷新卡片失败，回退发送新消息: "
                    f"code={getattr(response, 'code', None)} "
                    f"msg={getattr(response, 'msg', None)}"
                )
                return False
            # 仅成功响应才提交 sequence，失败不消耗单卡更新额度
            self._card_sequences[card_id] = sequence
            draft.ui_state["card_seq"] = sequence
        logger.info(f"[推送中心][flow] 原位刷新卡片成功 card_id={card_id}")
        return True

    async def _send_or_update_step_card(
        self, event: Any, draft: Draft, step: Step, notice: str = ""
    ) -> bool:
        """发送步骤卡片：原位更新优先，其次自己发实体卡，最后回退 event.send。"""
        components = self._build_step_components(draft, step, notice)
        if not components:
            return False
        message_type = self._message_type_for_event(event)
        if await self._try_update_card(event, draft, components, message_type):
            return True
        if await self._send_own_card(event, draft, components, message_type):
            return True
        return await self._send_step_buttons(event, draft, step, notice=notice)

    # ---- 模式 / 权限入口辅助 ---------------------------------------------

    def _buttons_available(self, event: Any) -> bool:
        if ActionRow is None or Button is None:
            return False
        platform = self._event_platform(event)
        allowed = {str(item).strip().lower() for item in self.prefs.button_platforms}
        return bool(platform) and platform in allowed

    def _choose_mode(self, event: Any) -> str:
        ui_mode = str(getattr(self.prefs, "ui_mode", "auto") or "auto").lower()
        if ui_mode == "text":
            return "text"
        if self._buttons_available(event):
            return "buttons"
        return "text"

    async def _resolve_actor(self, event: Any) -> Actor:
        guard = self.guard
        if guard is None:
            guard = PermissionGuard(self.prefs, probe=self.probe)
        else:
            try:
                guard.prefs = self.prefs
            except Exception as exc:
                logger.debug(f"[推送中心][flow] 同步权限配置失败: {exc}")
        actor, _ = await guard.actor_from_event(event)
        return actor

    def _new_draft(
        self,
        flow_type: str,
        mode: str,
        step_key: str,
        scope: str,
        actor: Actor,
    ) -> Draft:
        return Draft(
            flow_type=flow_type,
            mode=mode,
            step_key=step_key,
            scope=scope,
            ui_state={"started_at": now_iso(), "actor": _actor_payload(actor)},
        )

    # ---- 文本/按钮启动 ----------------------------------------------------

    async def _launch(self, event: Any, draft: Draft, actor: Actor) -> None:
        steps = self._steps_for(draft)
        step = self._find_step(steps, draft.step_key) or (steps[0] if steps else None)
        if step is None:
            await self._send_plain(event, "流程步骤不可用，请回复 /订阅 重新开始")
            return
        self._prepare_step(draft, step)
        self._remember_steps(draft, steps)
        if draft.mode == "buttons":
            if step.kind in ("text", "time") and not step.options:
                draft.ui_state["awaiting_text"] = step.key
                self._save_draft(draft, actor)
                await self._send_text_prompt(event, step, page=self._draft_page(draft))
                await self._await_buttons_text(event, draft, actor)
                return
            self._save_draft(draft, actor)
            if await self._send_or_update_step_card(event, draft, step):
                stop = getattr(event, "stop_event", None)
                if callable(stop):
                    try:
                        stop()
                    except Exception as exc:
                        logger.warning(f"[推送中心][flow] stop_event 调用失败: {exc}")
                return
            draft.mode = "text"
            self._save_draft(draft, actor)
            await self._send_text_prompt(event, step, page=self._draft_page(draft))
            await self._run_text_loop(event, draft, actor)
            return
        self._save_draft(draft, actor)
        await self._send_text_prompt(event, step, page=self._draft_page(draft))
        await self._run_text_loop(event, draft, actor)

    async def _run_text_waiter(
        self, event: Any, draft: Draft, actor: Actor, *, send_prompt: Any
    ) -> None:
        """文本输入等待循环（文本流程与按钮流程等待文字输入共用）。

        send_prompt(ev, step, notice) 负责发送当前步骤提示，返回 True 表示继续
        等待，False 表示已切回按钮卡片、结束等待。
        """
        timeout = self.prefs.flow_step_timeout

        @session_waiter(timeout=timeout)
        async def handler(controller: Any, ev: Any) -> None:
            raw = str(getattr(ev, "message_str", "") or "")
            result = await self._process(draft, raw=raw, actor=actor)
            if result.kind == "finish":
                self._delete_draft(actor.umo, actor.sender_id)
                await self._send_plain(ev, result.text)
                controller.stop()
                ev.stop_event()
                return
            step = result.step
            if step is None:
                self._delete_draft(actor.umo, actor.sender_id)
                await self._send_plain(ev, result.text or "流程已结束")
                controller.stop()
                ev.stop_event()
                return
            keep = await send_prompt(ev, step, result.text)
            if not keep:
                controller.stop()
                ev.stop_event()
                return
            controller.keep(timeout=timeout, reset_timeout=True)

        try:
            await handler(event, session_filter=SenderScopedFilter())
        except TimeoutError:
            self._delete_draft(actor.umo, actor.sender_id)
            await self._send_plain(
                event,
                "⏰ 等待超时，订阅流程已结束，未保存，可重新发送 /订阅",
            )
        finally:
            event.stop_event()

    async def _run_text_loop(self, event: Any, draft: Draft, actor: Actor) -> None:
        async def send_prompt(ev: Any, step: Step, notice: str) -> bool:
            self._save_draft(draft, actor)
            await self._send_text_prompt(ev, step, notice, page=self._draft_page(draft))
            return True

        await self._run_text_waiter(event, draft, actor, send_prompt=send_prompt)

    async def _await_buttons_text(self, event: Any, draft: Draft, actor: Actor) -> None:
        async def send_prompt(ev: Any, step: Step, notice: str) -> bool:
            if draft.mode == "buttons":
                if draft.ui_state.get("awaiting_text") == step.key:
                    self._save_draft(draft, actor)
                    await self._send_text_prompt(
                        ev, step, notice, page=self._draft_page(draft)
                    )
                    return True
                if step.options or step.kind == "confirm":
                    self._save_draft(draft, actor)
                    sent = await self._send_step_buttons(ev, draft, step, notice=notice)
                    if sent:
                        return False
                    draft.mode = "text"
                    self._save_draft(draft, actor)
                    await self._send_text_prompt(
                        ev, step, notice, page=self._draft_page(draft)
                    )
                    return True
                draft.ui_state["awaiting_text"] = step.key
                self._save_draft(draft, actor)
                await self._send_text_prompt(ev, step, notice, page=self._draft_page(draft))
                return True
            self._save_draft(draft, actor)
            await self._send_text_prompt(ev, step, notice, page=self._draft_page(draft))
            return True

        await self._run_text_waiter(event, draft, actor, send_prompt=send_prompt)

    # ---- 命令入口 ---------------------------------------------------------

    async def start_subscribe(self, event: Any, args: str = "") -> None:
        actor = await self._resolve_actor(event)
        text = str(args or "").strip()
        if text.startswith("修改"):
            await self.start_modify(event, text[2:].strip())
            return
        decision = check_can_subscribe(actor, self.prefs)
        if not decision.allowed:
            await self._send_plain(event, decision.reason or "当前无法订阅")
            return
        umo = actor.umo
        sender_id = actor.sender_id
        if self.db is not None and load_draft(self.db, umo, sender_id) is not None:
            await self._send_plain(event, "你已有订阅流程在进行，请先完成或回复 退出 结束")
            return
        scope = self._scope_for(actor, decision)
        if text:
            draft, error = self.service.parse_direct(text)
            if draft is None:
                message = error or "参数解析失败，请改用交互式订阅：/订阅"
                if "/订阅" not in message:
                    message += "，可发送 /订阅 进入向导"
                await self._send_plain(event, message)
                return
            draft.flow_type = "subscribe"
            draft.scope = scope
            draft.ui_state.setdefault("started_at", now_iso())
            draft.ui_state["actor"] = _actor_payload(actor)
            result = await self._execute_subscribe(draft, actor)
            await self._send_plain(event, result.text)
            return
        mode = self._choose_mode(event)
        draft = self._new_draft("subscribe", mode, STEP_SRC, scope, actor)
        steps = self._steps_for(draft)
        first = steps[0] if steps else None
        if first is None or not first.options:
            await self._send_plain(event, "暂无可用的内容源，请检查内容源配置")
            return
        await self._launch(event, draft, actor)

    async def start_modify(self, event: Any, args: str = "") -> None:
        actor = await self._resolve_actor(event)
        umo = actor.umo
        sender_id = actor.sender_id
        subscription = (
            self.service.get_subscription_by_target(umo)
            if self.service is not None
            else None
        )
        decision = self._manage_access(actor, subscription)
        if not decision.allowed:
            await self._send_plain(event, decision.reason or "无权修改订阅")
            return
        if self.db is not None and load_draft(self.db, umo, sender_id) is not None:
            await self._send_plain(event, "你已有订阅流程在进行，请先完成或回复 退出 结束")
            return
        items = self._manageable_items(actor, subscription)
        if not items:
            await self._send_plain(event, "暂无可修改的订阅项，请先发送 /订阅 添加订阅")
            return
        mode = self._choose_mode(event)
        text = str(args or "").strip()
        if text:
            selected = self._select_items_by_arg(items, text)
            if not selected:
                await self._send_plain(
                    event, "未找到对应的订阅项，可发送 /修改订阅 进入向导"
                )
                return
            if len(selected) > 1:
                await self._send_plain(
                    event, "一次只能修改一个订阅项，可发送 /修改订阅 进入向导选择"
                )
                return
            item = selected[0]
            draft = self._new_draft(
                "modify", mode, STEP_SCOPE, self._scope_for_actor(actor), actor
            )
            draft.item_id = item.id
            draft.provider_id = item.provider_id
            draft.params = copy.deepcopy(item.params)
            draft.frequency = item.frequency
            draft.weekdays = list(item.weekdays)
            draft.time_hhmm = item.time_hhmm
            draft.ui_state["original"] = {
                "params": copy.deepcopy(item.params),
                "frequency": item.frequency,
                "weekdays": list(item.weekdays),
                "time_hhmm": item.time_hhmm,
            }
            await self._launch(event, draft, actor)
            return
        draft = self._new_draft(
            "modify", mode, STEP_ITEM, self._scope_for_actor(actor), actor
        )
        await self._launch(event, draft, actor)

    def _select_items_by_arg(
        self, items: list[SubscriptionItem], args: str
    ) -> list[SubscriptionItem] | None:
        text = str(args or "").strip()
        if not text:
            return None
        if text.lower() in ("全部", "all"):
            return list(items)
        selected: list[SubscriptionItem] = []
        tokens = [token for token in _TOKEN_SPLIT_RE.split(text) if token]
        for token in tokens:
            matched: list[SubscriptionItem] = []
            if token.isdigit():
                index = int(token)
                if 1 <= index <= len(items):
                    matched.append(items[index - 1])
            else:
                lowered = token.lower()
                for item in items:
                    provider = self._provider(item.provider_id)
                    pid = str(item.provider_id or "").lower()
                    pname = str(getattr(provider, "name", "") or "").lower()
                    if lowered and (
                        pid == lowered
                        or (pname and (pname == lowered or pname.startswith(lowered)))
                    ):
                        matched.append(item)
            for item in matched:
                if item not in selected:
                    selected.append(item)
        if not selected:
            return None
        return selected

    async def start_unsubscribe(self, event: Any, args: str = "") -> None:
        actor = await self._resolve_actor(event)
        umo = actor.umo
        sender_id = actor.sender_id
        subscription = (
            self.service.get_subscription_by_target(umo)
            if self.service is not None
            else None
        )
        decision = self._manage_access(actor, subscription)
        if not decision.allowed:
            await self._send_plain(event, decision.reason or "无权操作订阅")
            return
        if self.db is not None and load_draft(self.db, umo, sender_id) is not None:
            await self._send_plain(event, "你已有订阅流程在进行，请先完成或回复 退出 结束")
            return
        items = self._manageable_items(actor, subscription)
        if not items:
            await self._send_plain(event, "暂无可退订的订阅项")
            return
        text = str(args or "").strip()
        if text:
            selected = self._select_items_by_arg(items, text)
            if not selected:
                await self._send_plain(event, "未找到对应的订阅项，可发送 /退订 进入向导")
                return
            deleted = self.service.delete_items(
                [item.id for item in selected if item.id is not None], actor=actor
            )
            await self._send_plain(event, f"已退订 {deleted} 项")
            return
        mode = self._choose_mode(event)
        draft = self._new_draft(
            "unsubscribe", mode, STEP_USEL, self._scope_for_actor(actor), actor
        )
        draft.ui_state["selected_ids"] = []
        await self._launch(event, draft, actor)

    # ---- 按钮驱动 ---------------------------------------------------------

    def _remember_interaction(self, interaction_id: str) -> bool:
        if not interaction_id:
            return False
        if interaction_id in self._seen_interactions:
            return True
        self._seen_interactions[interaction_id] = None
        while len(self._seen_interactions) > _MAX_SEEN_INTERACTIONS:
            self._seen_interactions.popitem(last=False)
        return False

    @staticmethod
    def _click_context_key(draft: Draft) -> str:
        """按钮去重的卡片 / 流程代次维度：card_id（无则消息 id）与流程 started_at。"""
        ui_state = draft.ui_state or {}
        card = str(ui_state.get("card_id") or ui_state.get("card_message_id") or "").strip()
        started = str(ui_state.get("started_at") or "").strip()
        return f"{card}|{started}"

    def _is_duplicate_click(
        self, umo: str, sender_id: str, data: dict, context: str = ""
    ) -> bool:
        """同一会话同一发送人在短窗口内重复点击同一按钮时返回 True。

        去重键由会话、发送人、卡片 / 流程代次（context）与按钮 data 组成，
        不同按钮、不同卡片或重开的流程互不影响；命中时调用方直接忽略本次
        点击（不回复、不刷新卡片）。
        """
        now = time.monotonic()
        store = self._recent_clicks
        stale = [
            key for key, ts in store.items() if now - ts >= _BUTTON_DEDUP_WINDOW_SECONDS
        ]
        for key in stale:
            store.pop(key, None)
        key = (
            f"{umo}|{sender_id}|{context}|"
            f"{json.dumps(data, sort_keys=True, ensure_ascii=False)}"
        )
        last = store.get(key)
        if last is not None and now - last < _BUTTON_DEDUP_WINDOW_SECONDS:
            return True
        store[key] = now
        while len(store) > _MAX_RECENT_CLICKS:
            store.pop(next(iter(store)))
        return False

    def _other_draft_exists(self, umo: str, sender_id: str) -> bool:
        if self.db is None:
            return False
        try:
            rows = self.db.query(
                "SELECT 1 AS found FROM flow_sessions WHERE umo = ? "
                "AND sender_id <> ? AND expires_at >= ? LIMIT 1",
                (str(umo or ""), str(sender_id or ""), now_iso()),
            )
        except Exception as exc:
            logger.debug(f"[推送中心][flow] 查询其它草稿失败: {exc}")
            return False
        return bool(rows)

    def _recheck_flow_permission(self, actor: Actor, draft: Draft) -> PermissionDecision:
        if draft.flow_type == "subscribe":
            return check_can_subscribe(actor, self.prefs)
        subscription = (
            self.service.get_subscription_by_target(actor.umo)
            if self.service is not None
            else None
        )
        return self._manage_access(actor, subscription)

    async def _close_source_card(self, event: Any, draft: Draft, text: str) -> None:
        """流程结束/卡片失效时，把原卡片改成已结束状态（去掉按钮）。

        使用草稿记录的 card_id 走同一套 CardKit 更新（force=True 跳过单卡
        更新次数上限）；仅尽力而为：平台不支持、没有 card_id 或调用失败时
        忽略，不影响已经发出的结果消息。
        """
        components = [Plain(str(text or "流程已结束"))]
        try:
            await self._try_update_card(
                event,
                draft,
                components,
                self._message_type_for_event(event),
                force=True,
            )
        except Exception as exc:  # pragma: no cover - 兜底，绝不影响主流程
            logger.warning(f"[推送中心][flow] 收尾原卡片失败: {exc}")

    async def handle_button(self, event: Any) -> None:
        """按钮回调入口：兜底记录异常，避免单次回调异常外抛影响适配器。"""
        try:
            await self._handle_button(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[推送中心][flow] 处理按钮回调异常: {exc}")

    async def _handle_button(self, event: Any) -> None:
        getter = getattr(event, "get_button_interaction", None)
        interaction = getter() if callable(getter) else None
        if interaction is None:
            return
        raw_data = getattr(interaction, "data", None)
        data = raw_data if isinstance(raw_data, dict) else {}
        if "s" not in data:
            return
        interaction_id = str(getattr(interaction, "interaction_id", "") or "")
        if self._remember_interaction(interaction_id):
            return
        actor = await self._resolve_actor(event)
        umo = actor.umo
        sender_id = actor.sender_id
        draft = load_draft(self.db, umo, sender_id) if self.db is not None else None
        if draft is None:
            if self._other_draft_exists(umo, sender_id):
                await self._send_plain(
                    event, "这不是你的订阅流程，请发送 /订阅 开始自己的流程"
                )
            else:
                await self._send_plain(event, "按钮已过期，请重新发送 /订阅")
            return
        decision = self._recheck_flow_permission(actor, draft)
        if not decision.allowed:
            self._delete_draft(umo, sender_id)
            reason = decision.reason or "无权操作"
            await self._send_plain(event, reason)
            await self._close_source_card(event, draft, f"{reason}\n\n—— 流程已结束 ——")
            return
        if self._is_duplicate_click(umo, sender_id, data, self._click_context_key(draft)):
            return
        is_form_submit = (
            isinstance(data.get("__form__"), dict)
            or str(data.get("v")) == "__form__"
        )
        if draft.ui_state.get("awaiting_text") and not is_form_submit:
            await self._send_plain(event, "当前步骤请直接发文字")
            return
        if str(data.get("s")) != str(draft.step_key):
            # 点到旧按钮：优先把卡片原位刷新为当前草稿步骤，失败才提示重发
            # （不关闭卡片，也不新发实体卡）
            current_step = self._find_step(self._steps_for(draft), str(draft.step_key))
            if current_step is not None:
                components = self._build_step_components(draft, current_step)
                if components and await self._try_update_card(
                    event,
                    draft,
                    components,
                    self._message_type_for_event(event),
                ):
                    return
            await self._send_plain(event, "该步骤已更新，请使用最新消息中的按钮")
            return
        if not draft.ui_state.get("actor"):
            draft.ui_state["actor"] = _actor_payload(actor)
        control: str | None = None
        value: Any = None
        if is_form_submit:
            current_step = self._find_step(self._steps_for(draft), str(draft.step_key))
            if current_step is None or current_step.kind != "time":
                await self._send_plain(event, "该步骤已更新，请使用最新消息中的按钮")
                return
            form_data = data.get("__form__")
            raw_time = ""
            if isinstance(form_data, dict):
                raw_time = str(form_data.get("custom_time") or "").strip()
            normalized = normalize_time_hhmm(raw_time)
            if normalized is None:
                # 非法时间：回填输入并原位重绘带错误提示的表单卡片，不发纯文本
                draft.ui_state["time_input"] = raw_time
                draft.ui_state.pop("awaiting_text", None)
                self._save_draft(draft, actor)
                notice = "时间格式应为 HH:MM（如 08:30）"
                if await self._send_or_update_step_card(
                    event, draft, current_step, notice=notice
                ):
                    return
                await self._send_plain(event, f"{notice}\n{current_step.prompt}")
                return
            draft.ui_state.pop("time_input", None)
            draft.ui_state.pop("awaiting_text", None)
            value = normalized
        else:
            control_raw = data.get("c")
            control = str(control_raw) if isinstance(control_raw, str) else None
            if control == "cancel":
                control = "quit"
            if control is None and "v" not in data:
                await self._send_plain(event, "无效操作")
                return
            value = data.get("v") if "v" in data else None
        result = await self._process(
            draft, control=control, value=value, from_button=True, actor=actor
        )
        if result.kind == "finish":
            self._delete_draft(umo, sender_id)
            await self._send_plain(event, result.text)
            await self._close_source_card(
                event, draft, f"{result.text}\n\n—— 流程已结束 ——"
            )
            return
        step = result.step
        if step is None:
            self._delete_draft(umo, sender_id)
            result_text = result.text or "流程已结束"
            await self._send_plain(event, result_text)
            await self._close_source_card(
                event, draft, f"{result_text}\n\n—— 流程已结束 ——"
            )
            return
        if result.kind == "text_input":
            self._save_draft(draft, actor)
            await self._send_text_prompt(
                event, step, result.text, page=self._draft_page(draft)
            )
            await self._await_buttons_text(event, draft, actor)
            return
        if draft.mode == "buttons" and step.kind in ("text", "time") and not step.options:
            draft.ui_state["awaiting_text"] = step.key
            self._save_draft(draft, actor)
            await self._send_text_prompt(
                event, step, result.text, page=self._draft_page(draft)
            )
            await self._await_buttons_text(event, draft, actor)
            return
        self._save_draft(draft, actor)
        if await self._send_or_update_step_card(event, draft, step, notice=result.text):
            return
        draft.mode = "text"
        self._save_draft(draft, actor)
        await self._send_text_prompt(event, step, result.text, page=self._draft_page(draft))
        await self._run_text_loop(event, draft, actor)
