"""内容源命令分发器（ADR-010）。

收集注册表中所有 provider 的 `commands()` 声明（命令名 / 别名 / handler /
requires_subscription），提供内核统一的命令匹配、授权门控、调用与回执生成：

  - 匹配支持 `/命令 参数` 与 `命令 参数`，命令名或别名均可命中；
  - 授权复用 subscription.query_allowed（内部走 permissions.check_query_allowed）：
    黑名单最先、内容源停用、requires_subscription=False 放行、群管本群不受限、
    self_only 仅解锁本人；
  - handler(event, args) 或 handler(event, args, cctx) 同步或协程皆可，返回文本由
    内核发送；也可返回 CommandReply(text, image_path) 或 dict {"text": ..., "image_path": ...}
    由调用方决定图文同链发送（文字为空但有图片时只发图片）；三参 handler 会收到
    CommandContext（provider_id / config / state / data_dir / today / prefs）；
    异常 / 空返回（文字与图片均为空）/ 缺失 handler 一律转成明确回执，不向上抛错；
  - 未命中的消息返回 None，由调用方直接放行，不吞消息。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from astrbot.api import logger

from . import settings as settings_module
from .lark_probe import LarkGroupAdminProbe
from .permissions import (
    PermissionDecision,
    PermissionGuard,
    check_query_allowed,
)
from .provider import CommandSpec
from .state import ProviderState
from .subscription import query_allowed

# 命令表缓存 TTL（秒）：ProviderRegistry 没有变更版本钩子，靠
# 「注册表指纹（provider 实例列表）+ 短 TTL + 显式失效」保证动态变更可见。
# 内置 provider 的 commands() 声明是静态的，TTL 只兜底运行时动态声明变化。
COMMAND_TABLE_TTL = 10.0

_CACHE_GENERATION_LOCK = threading.Lock()
_CACHE_GENERATION = 0


def invalidate_command_cache() -> None:
    """显式失效所有 CommandDispatcher 的命令表缓存。

    调用时机：provider 注册 / 注销（注册表指纹变化也会自动重建）、
    provider 配置保存后可能影响 commands() 声明时。
    """
    global _CACHE_GENERATION
    with _CACHE_GENERATION_LOCK:
        _CACHE_GENERATION += 1


@dataclass
class CommandMatch:
    provider: Any
    spec: CommandSpec
    command: str
    args: str


@dataclass
class CommandContext:
    """三参命令 handler 的上下文：内容源配置、状态、数据目录与当日日期。"""

    provider_id: str
    config: dict = field(default_factory=dict)
    state: Any = None
    data_dir: str = ""
    today: str = ""
    prefs: Any = None
    actor: Any = None
    db: Any = None


@dataclass
class CommandReply:
    """命令统一返回结构：文字 + 可选本地图片路径（由调用方合并为同一条消息链）。"""

    text: str
    image_path: str | None = None


class CommandDispatcher:
    """内核统一命令分发器。"""

    def __init__(
        self,
        db: Any,
        registry: Any,
        prefs: Any,
        *,
        config: Any = None,
        guard: PermissionGuard | None = None,
        state: Any = None,
        data_dir: str = "",
    ) -> None:
        self.db = db
        self.registry = registry
        self.prefs = prefs
        self.config = config
        self.guard = (
            guard
            if guard is not None
            else PermissionGuard(prefs, probe=LarkGroupAdminProbe())
        )
        self.state = state if state is not None else ProviderState(db)
        self.data_dir = str(data_dir or "")
        # (注册表指纹, 全局失效代次, 构建时间, 命令表, 按长度降序的键列表)
        self._table_cache: (
            tuple[
                tuple[Any, ...],
                int,
                float,
                dict[str, tuple[Any, CommandSpec, str]],
                list[str],
            ]
            | None
        ) = None

    # ======================== 命令表 ========================

    @staticmethod
    def _normalize_name(value: Any) -> str:
        text = str(value or "").strip()
        if text.startswith("/"):
            text = text[1:].strip()
        return text

    @staticmethod
    def _strip_prefix(text: Any) -> str:
        raw = str(text or "").strip()
        if raw.startswith("/"):
            raw = raw[1:].strip()
        return raw

    def _command_table(self) -> dict[str, tuple[Any, CommandSpec, str]]:
        """构建命令表：key 为 casefold 后的命令名，按注册顺序保留首个声明。"""
        table: dict[str, tuple[Any, CommandSpec, str]] = {}
        if self.registry is None:
            return table
        try:
            providers = self.registry.all()
        except Exception as exc:
            logger.warning(f"[推送中心][commands] 读取内容源列表失败: {exc}")
            return table
        for provider in providers:
            commands_fn = getattr(provider, "commands", None)
            if not callable(commands_fn):
                continue
            try:
                specs = commands_fn() or []
            except Exception as exc:
                logger.warning(
                    f"[推送中心][commands] 读取内容源命令失败 "
                    f"provider={getattr(provider, 'id', '?')}: {exc}"
                )
                continue
            for spec in specs:
                if not isinstance(spec, CommandSpec):
                    continue
                names = [spec.command]
                aliases = getattr(spec, "aliases", None) or []
                if isinstance(aliases, str):
                    aliases = [aliases]
                names.extend(aliases)
                for name in names:
                    original = self._normalize_name(name)
                    if not original:
                        continue
                    key = original.casefold()
                    if key in table:
                        logger.warning(
                            f"[推送中心][commands] 命令重复声明，保留首个: {original} "
                            f"(provider={getattr(provider, 'id', '?')})"
                        )
                        continue
                    table[key] = (provider, spec, original)
        return table

    def invalidate_command_cache(self) -> None:
        """显式失效本分发器的命令表缓存。"""
        self._table_cache = None

    def _registry_fingerprint(self) -> tuple[Any, ...] | None:
        """注册表指纹（provider 实例身份列表）；读取失败返回 None 表示不缓存。"""
        if self.registry is None:
            return ()
        try:
            providers = self.registry.all()
        except Exception:
            return None
        return tuple(id(provider) for provider in providers)

    def _command_cache(
        self,
    ) -> tuple[dict[str, tuple[Any, CommandSpec, str]], list[str]]:
        """返回 (命令表, 按命令长度降序的键列表)，命中缓存时复用。"""
        fingerprint = self._registry_fingerprint()
        if fingerprint is None:
            table = self._command_table()
            return table, sorted(table, key=len, reverse=True)
        now = time.monotonic()
        with _CACHE_GENERATION_LOCK:
            generation = _CACHE_GENERATION
        cached = self._table_cache
        if (
            cached is not None
            and cached[0] == fingerprint
            and cached[1] == generation
            and now - cached[2] < COMMAND_TABLE_TTL
        ):
            return cached[3], cached[4]
        table = self._command_table()
        sorted_keys = sorted(table, key=len, reverse=True)
        self._table_cache = (fingerprint, generation, now, table, sorted_keys)
        return table, sorted_keys

    def match(self, text: Any) -> CommandMatch | None:
        """按消息文本匹配 provider 命令；未命中返回 None。"""
        normalized = self._strip_prefix(text)
        if not normalized:
            return None
        table, sorted_keys = self._command_cache()
        if not table:
            return None
        lowered = normalized.casefold()
        for key in sorted_keys:
            if not lowered.startswith(key):
                continue
            if len(lowered) > len(key) and not lowered[len(key)].isspace():
                continue
            provider, spec, original = table[key]
            rest = normalized[len(key) :].strip()
            return CommandMatch(provider=provider, spec=spec, command=original, args=rest)
        return None

    # ======================== 门控与执行 ========================

    def _provider_enabled(self, provider: Any) -> bool:
        try:
            if isinstance(self.config, dict):
                values = settings_module.provider_values(provider, self.config)
            else:
                values = settings_module.provider_defaults(provider)
        except Exception as exc:
            logger.warning(
                f"[推送中心][commands] 读取内容源启用状态失败 "
                f"provider={getattr(provider, 'id', '?')}: {exc}"
            )
            return True
        return bool(values.get("enable", True))

    async def _authorize(
        self, event: Any, provider: Any, spec: CommandSpec, provider_enabled: bool
    ) -> tuple[PermissionDecision, Any]:
        guard = self.guard
        if guard is None:
            guard = PermissionGuard(self.prefs, probe=LarkGroupAdminProbe())
        else:
            try:
                guard.prefs = self.prefs
            except Exception as exc:
                logger.debug(f"[推送中心][commands] 同步权限配置到守卫失败: {exc}")
        actor, _unavailable = await guard.actor_from_event(event)
        requires_subscription = bool(getattr(spec, "requires_subscription", True))
        provider_id = str(getattr(provider, "id", "") or "")
        conn = None
        if self.db is not None:
            try:
                conn = self.db.connection
            except Exception as exc:
                logger.warning(
                    f"[推送中心][commands] 打开数据库连接失败，按无订阅处理: {exc}"
                )
                conn = None
        if conn is not None:
            try:
                decision = query_allowed(
                    conn,
                    actor,
                    self.prefs,
                    provider_id,
                    provider_enabled=provider_enabled,
                    requires_subscription=requires_subscription,
                )
                return decision, actor
            except Exception as exc:
                logger.warning(
                    f"[推送中心][commands] 查询订阅门控失败，按无订阅处理: {exc}"
                )
        decision = check_query_allowed(
            actor,
            self.prefs,
            provider_enabled=provider_enabled,
            requires_subscription=requires_subscription,
        )
        return decision, actor

    def _command_context(self, provider: Any, actor: Any = None) -> CommandContext:
        provider_id = str(getattr(provider, "id", "") or "")
        try:
            if isinstance(self.config, dict):
                values = settings_module.provider_values(provider, self.config)
            else:
                values = settings_module.provider_defaults(provider)
        except Exception as exc:
            logger.warning(
                f"[推送中心][commands] 读取内容源配置失败 provider={provider_id}: {exc}"
            )
            values = {}
        return CommandContext(
            provider_id=provider_id,
            config=dict(values or {}),
            state=self.state,
            data_dir=self.data_dir,
            today=date.today().isoformat(),
            prefs=self.prefs,
            actor=actor,
            db=self.db,
        )

    @staticmethod
    def _accepts_command_context(handler: Any) -> bool:
        """handler 接受 (event, args, cctx) 三参或 *args 时返回 True。"""
        try:
            signature = inspect.signature(handler)
        except (TypeError, ValueError):
            return False
        positional = 0
        for param in signature.parameters.values():
            if param.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            ):
                positional += 1
            elif param.kind == inspect.Parameter.VAR_POSITIONAL:
                return True
        return positional >= 3

    async def handle(self, event: Any) -> str | CommandReply | None:
        """处理一条会话消息：命中 provider 命令返回回执文本或 CommandReply；未命中返回 None。"""
        text = getattr(event, "message_str", "")
        match = self.match(text)
        if match is None:
            return None
        provider = match.provider
        spec = match.spec
        provider_enabled = self._provider_enabled(provider)
        actor: Any = None
        try:
            decision, actor = await self._authorize(event, provider, spec, provider_enabled)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"[推送中心][commands] 命令授权检查异常 "
                f"provider={getattr(provider, 'id', '?')} command={match.command}: {exc}"
            )
            return "❌ 命令执行失败：权限校验异常"
        if not decision.allowed:
            return f"❌ {decision.reason or '无权使用该命令'}"
        handler = getattr(spec, "handler", None)
        if not callable(handler):
            return f"❌ 命令「{match.command}」暂不可用"
        try:
            if self._accepts_command_context(handler):
                result = handler(
                    event, match.args, self._command_context(provider, actor=actor)
                )
            else:
                result = handler(event, match.args)
            if inspect.isawaitable(result):
                result = await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"[推送中心][commands] 命令执行异常 "
                f"provider={getattr(provider, 'id', '?')} command={match.command}: {exc}"
            )
            message = str(exc).strip() or exc.__class__.__name__
            return f"❌ 命令执行失败：{message}"
        if result is None:
            return f"❌ 命令「{match.command}」未返回内容"
        if isinstance(result, CommandReply):
            reply_text = str(result.text or "").strip()
            image_path = result.image_path
            clean_image = (
                str(image_path).strip()
                if isinstance(image_path, str) and image_path.strip()
                else None
            )
            if not reply_text:
                if clean_image:
                    return CommandReply(text="", image_path=clean_image)
                return f"❌ 命令「{match.command}」未返回内容"
            return CommandReply(text=reply_text, image_path=clean_image)
        if isinstance(result, dict) and "text" in result:
            reply_text = str(result.get("text") or "").strip()
            image_path = result.get("image_path")
            clean_image = (
                str(image_path).strip()
                if isinstance(image_path, str) and image_path.strip()
                else None
            )
            if not reply_text:
                if clean_image:
                    return CommandReply(text="", image_path=clean_image)
                return f"❌ 命令「{match.command}」未返回内容"
            return CommandReply(text=reply_text, image_path=clean_image)
        reply = str(result).strip()
        if not reply:
            return f"❌ 命令「{match.command}」未返回内容"
        return reply
