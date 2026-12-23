"""内核数据结构（与渲染、内容源无关）。

字段与架构设计 §5（数据模型）/ §6（Provider 契约）/ §7.4.5（Step）一致。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from typing import Any

from astrbot.api import logger

FLOW_TYPES = ("subscribe", "modify", "unsubscribe")
FLOW_MODES = ("text", "buttons")
FREQUENCIES = ("daily", "weekly", "off", "event")
PARAM_TYPES = ("multiselect", "select", "text", "bool")

# 布尔解析词表（订阅服务 / 文本流程 / 直达解析共用）
TRUE_TOKENS = frozenset({"y", "yes", "true", "1", "是", "on"})
FALSE_TOKENS = frozenset({"n", "no", "false", "0", "否", "off"})

# 平台 / 消息类型常量（飞书卡片构建与群管理探针共用）
PLATFORM_LARK = "lark"
GROUP_MESSAGE_TYPE = "GroupMessage"
RECEIVE_ID_TYPE_CHAT_ID = "chat_id"
RECEIVE_ID_TYPE_OPEN_ID = "open_id"

_TIME_PATTERN = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def normalize_time_hhmm(value: Any) -> str | None:
    """HH:MM 规范化：接受 8:05 / 08:05，返回 08:05；非法返回 None。"""
    if not isinstance(value, str):
        return None
    matched = _TIME_PATTERN.match(value.strip())
    if not matched:
        return None
    return f"{int(matched.group(1)):02d}:{matched.group(2)}"


def same_value(left: Any, right: Any) -> bool:
    """流程按钮 / 选项值比较：布尔严格比较，其余按去空格小写字符串比较。"""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    return str(left).strip().lower() == str(right).strip().lower()


def parse_bool_token(value: Any) -> bool | None:
    """解析布尔词（含 on/off）；无法识别返回 None。"""
    if isinstance(value, bool):
        return value
    token = str(value or "").strip().lower()
    if token in TRUE_TOKENS:
        return True
    if token in FALSE_TOKENS:
        return False
    return None


def _load_json_field(raw: Any, default: Any, *, field_name: str, row_id: Any) -> Any:
    """安全解析 JSON 字段；坏数据记录日志并回退默认值，避免列表 / 调度崩溃。"""
    if isinstance(raw, type(default)):
        return raw
    if raw is None or raw == "":
        return type(default)(default)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.warning(
            f"[推送中心][models] 订阅项 #{row_id} 的 {field_name} 解析失败，"
            f"已回退默认值: {exc}"
        )
        return type(default)(default)
    if not isinstance(parsed, type(default)):
        logger.warning(
            f"[推送中心][models] 订阅项 #{row_id} 的 {field_name} 类型异常"
            f"（{type(parsed).__name__}），已回退默认值"
        )
        return type(default)(default)
    return parsed


class StepError(ValueError):
    """步骤输入非法；错误消息可直接展示给用户。"""


@dataclass
class Target:
    """推送目标：kind = umo / feishu_webhook。"""

    kind: str
    identity: str
    raw: str = ""
    umo: str | None = None
    webhook: dict | None = None
    caps: set[str] = field(default_factory=set)
    scope: str | None = None
    display_name: str | None = None


@dataclass
class Subscription:
    """订阅主体：一个群会话或一个私聊会话。"""

    id: int | None = None
    target_kind: str = "umo"
    identity: str = ""
    umo: str | None = None
    scope: str = "group"
    display_name: str | None = None
    status: str = "active"
    created_by: str | None = None
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, row: Any) -> "Subscription":
        d = dict(row)
        return cls(
            id=d.get("id"),
            target_kind=d.get("target_kind", "umo"),
            identity=d.get("identity", ""),
            umo=d.get("umo"),
            scope=d.get("scope", "group"),
            display_name=d.get("display_name"),
            status=d.get("status", "active"),
            created_by=d.get("created_by"),
            created_at=d.get("created_at") or "",
            updated_at=d.get("updated_at") or "",
        )

    def db_fields(self) -> dict[str, Any]:
        return {
            "target_kind": self.target_kind,
            "identity": self.identity,
            "umo": self.umo,
            "scope": self.scope,
            "display_name": self.display_name,
            "status": self.status,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class SubscriptionItem:
    """订阅项：订阅主体 × 内容源 × 参数 × 调度。"""

    id: int | None = None
    subscription_id: int = 0
    provider_id: str = ""
    params: dict = field(default_factory=dict)
    params_key: str = ""
    frequency: str = "daily"
    weekdays: list[int] = field(default_factory=list)
    time_hhmm: str = "08:00"
    enabled: bool = True
    visibility: str = "group"
    owner_sender_id: str | None = None
    cancelled_at: str | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def cancelled(self) -> bool:
        return bool(self.cancelled_at)

    @classmethod
    def from_row(cls, row: Any) -> "SubscriptionItem":
        d = dict(row)
        row_id = d.get("id")
        return cls(
            id=row_id,
            subscription_id=d.get("subscription_id", 0),
            provider_id=d.get("provider_id", ""),
            params=_load_json_field(
                d.get("params_json"),
                {},
                field_name="params_json",
                row_id=row_id,
            ),
            params_key=d.get("params_key", ""),
            frequency=d.get("frequency", "daily"),
            weekdays=_load_json_field(
                d.get("weekdays_json"),
                [],
                field_name="weekdays_json",
                row_id=row_id,
            ),
            time_hhmm=d.get("time_hhmm", "08:00"),
            enabled=bool(d.get("enabled", 1)),
            visibility=d.get("visibility") or "group",
            owner_sender_id=d.get("owner_sender_id"),
            cancelled_at=d.get("cancelled_at"),
            created_at=d.get("created_at") or "",
            updated_at=d.get("updated_at") or "",
        )

    def db_fields(self) -> dict[str, Any]:
        return {
            "subscription_id": self.subscription_id,
            "provider_id": self.provider_id,
            "params_json": json.dumps(self.params, ensure_ascii=False),
            "params_key": self.params_key,
            "frequency": self.frequency,
            "weekdays_json": json.dumps(self.weekdays),
            "time_hhmm": self.time_hhmm,
            "enabled": 1 if self.enabled else 0,
            "visibility": self.visibility,
            "owner_sender_id": self.owner_sender_id,
            "cancelled_at": self.cancelled_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class ParamSpec:
    """内容源参数声明；options 可为字符串列表或 {label, value} 字典列表。"""

    name: str
    label: str
    type: str = "text"
    options: list[Any] = field(default_factory=list)
    default: Any = None
    required: bool = True
    skip_if: Callable[[dict], bool] | None = None
    validate: Callable[[Any], Any] | None = None
    hint: str = ""
    groups: dict[str, list[Any]] | None = None


@dataclass
class ConfigField:
    """内容源配置页字段声明（schema 驱动渲染，不写入 _conf_schema.json 扁平表单）。"""

    name: str
    label: str
    type: str = "string"  # bool / int / string / select / textarea / list / objects
    default: Any = None
    options: list[Any] = field(default_factory=list)
    secret: bool = False
    required: bool = False
    section: str = "基础"
    hint: str = ""
    minimum: int | None = None
    maximum: int | None = None
    widget: str = ""  # 可选前端控件标识（如 priority_list 有序多选）


@dataclass(frozen=True)
class Capabilities:
    """内容源能力声明（架构 §6）。"""

    text: bool = True
    image: bool = False
    gen_prompt: bool = False
    instant_query: bool = True
    event_trigger: bool = False


@dataclass
class Step:
    """与渲染无关的流程步骤（架构 §7.4.5 + 渲染所需元信息）。

    步骤控制（是否允许返回等）由 meta 约定：meta["allow_back"] / meta["back"]；
    解析与应用逻辑统一由流程内核按 step.kind / step.key 处理。
    """

    key: str
    prompt: str
    kind: str = "text"
    options: list[dict] = field(default_factory=list)
    default: Any = None
    meta: dict = field(default_factory=dict)


@dataclass
class Draft:
    """交互流程草稿（序列化后写入 flow_sessions.draft_json）。"""

    flow_type: str = "subscribe"
    mode: str = "text"
    step_key: str = ""
    provider_id: str = ""
    item_id: int | None = None
    params: dict = field(default_factory=dict)
    frequency: str = "daily"
    weekdays: list[int] = field(default_factory=list)
    time_hhmm: str = "08:00"
    scope: str = "group"
    ui_state: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: Any) -> "Draft":
        if not isinstance(data, dict):
            return cls()
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


FORM_TEXT_ONLY = "text_only"
FORM_TEXT_THEN_IMAGE = "text_then_image"
FORM_IMAGE_ONLY = "image_only"
CONTENT_FORMS = (FORM_TEXT_ONLY, FORM_TEXT_THEN_IMAGE, FORM_IMAGE_ONLY)


@dataclass
class MessagePart:
    """投递的最小消息片段：文字 / 图片 / 交互按钮（kind = text / image / buttons）。"""

    kind: str
    text: str = ""
    image_path: str | None = None
    rows: list[list[dict]] = field(default_factory=list)


@dataclass
class RenderedContent:
    """Renderer 的输出：与目标无关的文字 / 图片素材（始终保留文字正文作降级兜底）。"""

    text: str = ""
    image_path: str | None = None
    prompt: str | None = None
    form: str = FORM_TEXT_ONLY
    degraded: bool = False
    note: str = ""
    buttons: list[list[dict]] = field(default_factory=list)


@dataclass
class SendResult:
    """一次投递的结果。

    retryable：失败且尚未发出任何片段、且不是永久性错误时才可安全重试；
    permanent：配置 / 能力类错误（如目标类型不支持、通道不支持图片），重试无意义。
    """

    ok: bool
    error: str = ""
    sent_parts: int = 0
    total_parts: int = 0
    degraded: bool = False
    permanent: bool = False

    @property
    def retryable(self) -> bool:
        return (not self.ok) and self.sent_parts == 0 and not self.permanent
