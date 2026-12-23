"""Provider 契约与注册表（内置内容源位于 providers/）。

契约依据：架构设计 §6。内容源只负责声明参数与产出 Content，不发送、不写投递日志。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .models import Capabilities, ConfigField, ParamSpec


class ProviderError(Exception):
    """内容源失败（抓取 / 解析 / 外部服务不可用）。"""


@dataclass
class Content:
    provider_id: str
    content_key: str
    date: str
    text: str
    image_path: str | None = None
    prompt: str | None = None
    meta: dict = field(default_factory=dict)


@dataclass
class Schedule:
    frequency: str = "daily"
    time_hhmm: str = "08:00"
    weekdays: list[int] = field(default_factory=list)


@dataclass
class Event:
    """事件触发载荷：content_key 用于缓存 / 投递日志幂等，payload 由 provider 解释。"""

    name: str
    content_key: str
    payload: dict = field(default_factory=dict)


@dataclass
class BuildContext:
    params: dict
    date: str
    allow_network: bool = True
    cache: Any = None
    state: Any = None
    config: dict = field(default_factory=dict)
    frequency: str = "daily"
    time_hhmm: str = "08:00"
    weekdays: list[int] = field(default_factory=list)
    data_dir: str = ""
    event: Event | None = None
    # 预测窗口期内由调度器强制每日触发（非当日常规计划）时为 True
    forced: bool = False
    # 调度器注入的取数共享缓存（跨 tick 复用的 FetchShareCache；None 表示不缓存）
    fetch_share: Any = None


@dataclass
class CommandSpec:
    """内容源查询指令声明。

    requires_subscription=True（默认）：按订阅授权门控（黑名单 / 内容源启用 /
    群管或生效订阅项）；False：未被黑名单拦截的会话均可使用，无需订阅。
    """

    command: str
    aliases: list[str] = field(default_factory=list)
    # handler(event, args: str) -> str | CommandReply（或 dict text/image_path），
    # 同步或协程皆可；内核负责门控、调用与发送。
    handler: Any = None
    requires_subscription: bool = True


@dataclass
class Health:
    ready: bool
    detail: str = ""


@runtime_checkable
class Provider(Protocol):
    """内容源契约（必选成员如下）。

    以下可选契约通过 getattr(provider, "name", None) 探测，未实现时内核回退通用行为
    （不设为 Protocol 必选方法，以免破坏只实现基础方法的 provider）：
      - params[].options 的选项 dict 可带 "trigger" 元数据：
        "schedule"（默认，定时触发）或 "event"（事件触发）。
        任一带 trigger 元数据的参数存在时，交互向导频率只提供每天 / 每周；
        所选值全部为 "event" 时视为仅事件触发（跳过频率 / 周几 / 时间步骤）。
      - variant_summary(params, frequency, weekdays, time_hhmm) -> str | None：
        确认页单个订阅项摘要；返回 None 时回退内核通用摘要。
      - option_input_forms(text: str) -> list[str]：
        返回该文本的额外可匹配形式（如简称），内核与原文一起和选项 label/value 比对。
    """

    id: str
    name: str
    capabilities: Capabilities
    params: list[ParamSpec]
    default_schedule: Schedule
    events: list[str]
    config_fields: list[ConfigField]

    async def build(self, ctx: BuildContext) -> Content | None: ...

    def render_text(self, content: Content, ctx: Any = None) -> str: ...

    def render_image(self, content: Content, ctx: Any = None) -> str | None: ...

    def build_prompt(self, content: Content, ctx: Any = None) -> str | None: ...

    async def poll_events(self, ctx: Any = None) -> list[Event]: ...

    # 可选：窗口期/特殊时点强制触发判断；未实现视为 False。
    # 调度器在调用 force_due 前会按「属性已存在才注入」约定写入以下两个上下文属性
    # （见 Scheduler._inject_force_context）：
    #   force_state: ProviderState  —— provider_state 存取器（force_due 读缓存/追踪用）
    #   force_config: dict          —— 该内容源合并默认值后的配置
    #   force_fetch_share: Any      —— 调度器实例级取数共享缓存（跨 tick 复用）
    # 声明为可选契约：不定义这些属性的 provider 仍可正常工作（调度器跳过注入）。
    # force_due 可声明可选参数 fetch_share（调度器按签名探测后传入同一份共享缓存；
    # 仅接受 (item, date) 两参的既有 provider 仍按两参调用）。
    force_state: Any
    force_config: dict
    force_fetch_share: Any

    async def force_due(self, item: Any, date: str, fetch_share: Any = None) -> bool: ...

    def commands(self) -> list[CommandSpec]: ...

    def health(self) -> Health: ...

    def validate_config(self, values: dict) -> tuple[dict, list[str]]: ...


class ProviderRegistry:
    """Provider 注册表：按 id 注册 / 获取 / 列出。"""

    def __init__(self) -> None:
        self._providers: dict[str, Provider] = {}

    def register(self, provider: Provider) -> None:
        pid = getattr(provider, "id", "")
        if not isinstance(pid, str) or not pid:
            raise ValueError("provider 必须声明非空字符串 id")
        if pid in self._providers:
            raise ValueError(f"provider 已注册: {pid}")
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> bool:
        return self._providers.pop(provider_id, None) is not None

    def get(self, provider_id: str) -> Provider | None:
        return self._providers.get(provider_id)

    def require(self, provider_id: str) -> Provider:
        provider = self._providers.get(provider_id)
        if provider is None:
            raise KeyError(provider_id)
        return provider

    def all(self) -> list[Provider]:
        return list(self._providers.values())

    def ids(self) -> list[str]:
        return list(self._providers.keys())

    def enabled(self, enable_map: dict[str, bool] | None = None) -> list[Provider]:
        if not enable_map:
            return self.all()
        return [p for p in self._providers.values() if enable_map.get(p.id, True)]

    def health(self, provider_id: str) -> Health:
        provider = self.get(provider_id)
        if provider is None:
            return Health(ready=False, detail="内容源未注册")
        return provider.health()

    def __contains__(self, provider_id: object) -> bool:
        return provider_id in self._providers

    def __len__(self) -> int:
        return len(self._providers)


def build_default_registry(context: Any = None) -> ProviderRegistry:
    from ..providers import build_builtin_providers

    registry = ProviderRegistry()
    for provider in build_builtin_providers(context):
        registry.register(provider)
    return registry
