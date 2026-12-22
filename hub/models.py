"""内核数据结构（与渲染、内容源无关）。

字段与架构设计 §5（数据模型）/ §6（Provider 契约）/ §7.4.5（Step）一致。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from typing import Any

FLOW_TYPES = ("subscribe", "modify", "unsubscribe")
FLOW_MODES = ("text", "buttons")
FREQUENCIES = ("daily", "weekly", "off", "event")
PARAM_TYPES = ("multiselect", "select", "text", "bool")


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
        return cls(
            id=d.get("id"),
            subscription_id=d.get("subscription_id", 0),
            provider_id=d.get("provider_id", ""),
            params=json.loads(d.get("params_json") or "{}"),
            params_key=d.get("params_key", ""),
            frequency=d.get("frequency", "daily"),
            weekdays=json.loads(d.get("weekdays_json") or "[]"),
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
    """与渲染无关的流程步骤（架构 §7.4.5 + 渲染所需元信息）。"""

    key: str
    prompt: str
    parse: Callable[[str], Any] | None = None
    apply: Callable[..., None] | None = None
    allow_back: bool = True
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
