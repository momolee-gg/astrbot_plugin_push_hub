"""astrbot_plugin_push_hub —— 聚合推送平台入口。

已实现：
  - 配置读取与校验（hub.config.Prefs）、SQLite 初始化与迁移（hub.db.Database）
  - 内容源注册表（内置测试订阅源 demo）、目标解析、渲染与投递（hub.delivery）
  - 订阅服务（hub.subscription）与交互向导流程（hub.flow）
  - 后台调度（hub.scheduler）：定时推送与失败重试
  - 指令：/推送中心 /订阅 /我的订阅 /修改订阅 /退订 /立即推送
  - 按钮回调：向导按钮交给流程引擎；推送消息按钮支持「已收到」「再发一条」
  - Web API：配置页（平台设置 / 内容源配置 / 测试消息 / 会话列表）、
    订阅管理 / 投递日志 / 统计概览
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import re
import time
from datetime import datetime
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.message_components import Image as BotImage
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.api.web import error_response, json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .hub import audit, engine_install, htmlshot, insights, settings
from .hub.commands import CommandDispatcher, CommandReply
from .hub.config import Prefs
from .hub.db import Database, now_iso
from .hub.delivery import DeliveryService
from .hub.flow import SubscriptionFlow, expand_subscribe_variants
from .hub.lark_probe import LarkGroupAdminProbe
from .hub.models import FREQUENCIES, SubscriptionItem
from .hub.permissions import (
    Actor,
    PermissionGuard,
    is_blocked,
    scope_from_umo,
)
from .hub.planner import (
    variant_effective_schedule,
    variant_key as planner_variant_key,
)
from .hub.provider import BuildContext, build_default_registry
from .hub.render import Renderer
from .hub.scheduler import Scheduler
from .hub.sessions import build_sessions
from .hub.state import ProviderState, ensure_provider_data_dir
from .hub.subscription import (
    SubscriptionAlreadyExists,
    SubscriptionDenied,
    SubscriptionService,
    default_params,
    describe_item,
    normalize_params,
)
from .hub.targets import mask_target, resolve_target
from .hub.transports import build_default_transports

PLUGIN_NAME = "astrbot_plugin_push_hub"
PLUGIN_VERSION = "0.1.0"
# 「再发一条」防刷屏：同一会话同一内容源每天最多再发 3 次；
# 前 2 次再发的消息仍带「再发一条」按钮，第 3 次再发的消息只保留「已收到」，之后的点击直接拒绝
RESEND_FREE_TIMES = 2
RESEND_DAILY_LIMIT = 3
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
POSTER_PREVIEW_MAX_STYLE_LEN = 64
POSTER_PREVIEW_MAX_BYTES = 8 * 1024 * 1024


def _poster_preview_path(key: str) -> str:
    """插件包内预置海报风格预览图路径（key 必须已通过白名单校验）。"""
    base_dir = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "views",
        "config",
        "poster_previews",
    )
    return os.path.join(base_dir, f"{key}.png")


def _poster_preview_style_key(style: str) -> str:
    """把风格名/别名解析为内置海报模板 key；非法或不在白名单返回空串。"""
    from .providers.oil_price import poster as oil_poster

    strict_resolver = getattr(oil_poster, "resolve_poster_style_key_strict", None)
    resolver = getattr(oil_poster, "resolve_poster_style_key", None)
    if callable(strict_resolver):
        key = strict_resolver(style)
        if not key:
            return ""
    elif callable(resolver):
        key = resolver(style)
    else:
        palette = oil_poster.resolve_palette(style)
        key = palette.get("key") if isinstance(palette, dict) else ""
    key = str(key or "").strip()
    allowed = tuple(getattr(oil_poster, "POSTER_STYLE_KEYS", ()) or ())
    if not key or (allowed and key not in allowed):
        return ""
    if not re.fullmatch(r"[a-z0-9_]+", key):
        return ""
    return key
# 投递日志图片快照：内联为 data URL 的大小上限与支持的扩展名（其余按 image/png 处理）
LOG_IMAGE_MAX_BYTES = 512 * 1024
LOG_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _image_data_url(path: str) -> str:
    """把本地图片路径转成 data URL；不存在 / 超限 / 读取失败返回空字符串。"""
    if not path:
        return ""
    try:
        if not os.path.isfile(path):
            return ""
        if os.path.getsize(path) > LOG_IMAGE_MAX_BYTES:
            return ""
    except OSError:
        return ""
    mime = LOG_IMAGE_MIME_TYPES.get(os.path.splitext(path)[1].lower(), "image/png")
    try:
        with open(path, "rb") as fp:
            data = fp.read()
    except OSError:
        return ""
    if not data or len(data) > LOG_IMAGE_MAX_BYTES:
        return ""
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _data_dir() -> str:
    return os.path.join(get_astrbot_data_path(), "plugin_data", PLUGIN_NAME)


# AstrBot 4.29.4 内置平台适配器类型（按钮白名单下拉候选；未加载的适配器也在列表中）
_PLATFORM_LABELS: dict[str, str] = {
    "aiocqhttp": "QQ（aiocqhttp）",
    "qq_official": "QQ 官方机器人",
    "qq_official_webhook": "QQ 官方机器人 Webhook",
    "lark": "飞书（Lark）",
    "dingtalk": "钉钉",
    "telegram": "Telegram",
    "wecom": "企业微信",
    "wecom_ai_bot": "企业微信 AI 机器人",
    "weixin_official_account": "微信公众号",
    "discord": "Discord",
    "misskey": "Misskey",
    "weixin_oc": "微信（weixin_oc）",
    "slack": "Slack",
    "satori": "Satori",
    "line": "LINE",
    "kook": "KOOK",
    "mattermost": "Mattermost",
    "webchat": "WebChat",
}


def _platform_options() -> list[dict]:
    """按钮白名单下拉候选：内置适配器类型 + 运行中已注册的平台元数据。"""
    labels = dict(_PLATFORM_LABELS)
    try:
        from astrbot.core.platform.register import platform_registry

        for meta in platform_registry:
            pid = str(getattr(meta, "id", "") or getattr(meta, "name", "") or "")
            if not pid:
                continue
            display = str(
                getattr(meta, "adapter_display_name", "") or getattr(meta, "name", pid)
            )
            labels[pid] = display or labels.get(pid, pid)
    except ModuleNotFoundError:
        pass
    except Exception as exc:
        logger.warning(f"[推送中心][config] 读取平台注册表失败，仅使用内置平台列表: {exc}")
    return [{"label": labels[pid], "value": pid} for pid in sorted(labels.keys())]


def _optional_button_action(fn: Any) -> Any:
    """兼容 AstrBot < 4.29.4：缺少 filter.button_action 时退化为不注册过滤器。

    按钮组件自 v4.29.4 起提供；旧版本上插件仍可加载并固定走文本模式。
    """
    factory = getattr(filter, "button_action", None)
    if not callable(factory):
        return fn
    try:
        return factory()(fn)
    except Exception:
        return fn


@register(
    PLUGIN_NAME,
    "momolee-gg",
    "聚合推送平台：订阅制多内容源推送，飞书 / Telegram 按钮与文本双模自助订阅，"
    "统一调度投递、权限管控与审计",
    PLUGIN_VERSION,
)
class PushHubPlugin(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config
        self.prefs = Prefs(config)
        self.platform_options = _platform_options()
        self.data_dir = _data_dir()
        os.makedirs(self.data_dir, exist_ok=True)
        self.db = Database(os.path.join(self.data_dir, "hub.db"))
        self.db.connect()
        self.db.migrate()
        self.registry = build_default_registry(context)
        self.transports = build_default_transports(context)
        self.renderer = Renderer(context, image_settings=self.prefs.image_settings())
        self.delivery = DeliveryService(
            self.transports, self.prefs, platform_check=self._platform_is_button_capable
        )
        self.service = SubscriptionService(
            self.db, self.registry, self.prefs, config=self.config
        )
        self.probe = LarkGroupAdminProbe()
        self.guard = PermissionGuard(self.prefs, probe=self.probe)
        self.flow = SubscriptionFlow(
            self.service, self.prefs, config=self.config, guard=self.guard
        )
        self.commands = CommandDispatcher(
            self.db,
            self.registry,
            self.prefs,
            config=self.config,
            guard=self.guard,
            state=ProviderState(self.db),
            data_dir=self.data_dir,
        )
        self.scheduler = Scheduler(
            self.db,
            self.registry,
            self.prefs,
            config=self.config,
            renderer=self.renderer,
            delivery=self.delivery,
            data_dir=self.data_dir,
        )
        self._tasks: list[asyncio.Task] = []
        self._closed = False
        self._started_at = time.time()

        context.register_web_api(
            f"/{PLUGIN_NAME}/subscriptions/list",
            self._web_subscriptions_list,
            ["GET"],
            "subscriptions_list",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/subscriptions/item/get",
            self._web_subscription_item_get,
            ["GET"],
            "subscription_item_get",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/subscriptions/manage",
            self._web_subscriptions_manage,
            ["POST"],
            "subscriptions_manage",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/settings/get",
            self._web_settings_get,
            ["GET"],
            "settings_get",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/settings/save",
            self._web_settings_save,
            ["POST"],
            "settings_save",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/providers/list",
            self._web_providers_list,
            ["GET"],
            "providers_list",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/providers/config/get",
            self._web_provider_config_get,
            ["GET"],
            "provider_config_get",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/providers/config/save",
            self._web_provider_config_save,
            ["POST"],
            "provider_config_save",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/providers/toggle",
            self._web_provider_toggle,
            ["POST"],
            "providers_toggle",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/providers/test-send",
            self._web_provider_test_send,
            ["POST"],
            "provider_test_send",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/sessions/list",
            self._web_sessions_list,
            ["GET"],
            "sessions_list",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/delivery/logs",
            self._web_delivery_logs,
            ["GET"],
            "delivery_logs",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/delivery/retry",
            self._web_delivery_retry,
            ["POST"],
            "delivery_retry",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/stats/overview",
            self._web_stats_overview,
            ["GET"],
            "stats_overview",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/poster-engine/status",
            self._web_poster_engine_status,
            ["GET"],
            "poster_engine_status",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/poster-engine/install",
            self._web_poster_engine_install,
            ["POST"],
            "poster_engine_install",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/poster-engine/remove",
            self._web_poster_engine_remove,
            ["POST"],
            "poster_engine_remove",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/oil-price/poster-preview",
            self._web_oil_price_poster_preview,
            ["GET"],
            "oil_price_poster_preview",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/oil-price/poster-style-defaults",
            self._web_oil_price_poster_style_defaults,
            ["GET"],
            "oil_price_poster_style_defaults",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/oil-price/custom-style/list",
            self._web_oil_price_custom_style_list,
            ["GET"],
            "oil_price_custom_style_list",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/oil-price/custom-style/upload",
            self._web_oil_price_custom_style_upload,
            ["POST"],
            "oil_price_custom_style_upload",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/oil-price/custom-style/delete",
            self._web_oil_price_custom_style_delete,
            ["POST"],
            "oil_price_custom_style_delete",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/oil-price/custom-style/example",
            self._web_oil_price_custom_style_example,
            ["GET"],
            "oil_price_custom_style_example",
        )
        logger.info(
            f"[推送中心] 已加载 v{PLUGIN_VERSION}：内容源 {self.registry.ids()}，"
            f"数据目录 {self.data_dir}"
        )
        try:
            loop = asyncio.get_running_loop()
            self._tasks.append(loop.create_task(self.scheduler.run_forever()))
        except RuntimeError:
            logger.warning("[推送中心] 未检测到运行中的事件循环，后台调度任务未启动")

    async def terminate(self) -> None:
        """插件卸载 / 重载时清理后台任务与数据库连接（幂等）。"""
        if self._closed:
            return
        self._closed = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        try:
            await self.scheduler.stop()
        except Exception as exc:
            logger.warning(f"[推送中心] 停止调度器异常: {exc}")
        self.db.close()
        logger.info("[推送中心] 已清理后台任务并关闭数据库连接")
        # 卸载清理判断：AstrBot 卸载会在 terminate() 后删除插件目录；
        # 用短时守护线程等待目录消失再清理引擎文件，热重载/停用（目录仍在）不删任何内容
        try:
            plugin_dir = os.path.dirname(os.path.abspath(__file__))
            engine_install.spawn_uninstall_cleanup(plugin_dir, self.data_dir)
        except Exception as exc:
            logger.warning(f"[推送中心] 启动渲染引擎卸载清理检查失败: {exc}")

    # ================= 指令辅助 =================

    @staticmethod
    def _cmd_args(event: AstrMessageEvent, names: tuple[str, ...]) -> str:
        """从 message_str 定位首个出现的命令名，返回其后剩余参数文本（已 strip）。"""
        text = str(getattr(event, "message_str", "") or "").strip()
        if not text:
            return ""
        if text.startswith("/"):
            text = text.lstrip("/").strip()
        best_pos = -1
        best_end = -1
        for name in names:
            if not name:
                continue
            pos = text.find(name)
            if pos < 0:
                continue
            if best_pos < 0 or pos < best_pos:
                best_pos = pos
                best_end = pos + len(name)
        if best_pos < 0:
            return ""
        return text[best_end:].strip()

    def _touch_seen_session(self, event: AstrMessageEvent) -> None:
        """记录会话到 seen_sessions（失败只记 warning，不影响指令执行）。"""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            if not umo:
                return
            label = ""
            name_getter = getattr(event, "get_sender_name", None)
            if callable(name_getter):
                try:
                    label = str(name_getter() or "").strip()
                except Exception:
                    label = ""
            if not label:
                id_getter = getattr(event, "get_sender_id", None)
                if callable(id_getter):
                    try:
                        label = str(id_getter() or "").strip()
                    except Exception:
                        label = ""
            kind = scope_from_umo(umo)
            now = now_iso()
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO seen_sessions (umo, label, kind, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(umo) DO UPDATE SET "
                    "label = CASE WHEN excluded.label != '' THEN excluded.label "
                    "ELSE seen_sessions.label END, "
                    "kind = excluded.kind, last_seen = excluded.last_seen",
                    (umo, label, kind, now, now),
                )
        except Exception as exc:
            logger.warning(f"[推送中心][sessions] 记录会话失败: {exc}")

    @staticmethod
    async def _send_text(event: AstrMessageEvent, text: str) -> None:
        """通过 event.send 发送纯文本消息。"""
        try:
            chain = MessageChain()
            chain.chain = [Plain(text)]
            await event.send(chain)
        except Exception as exc:
            logger.warning(f"[推送中心] 发送消息失败: {exc}")

    def _platform_is_button_capable(self, platform_id: str) -> bool:
        """平台实例 ID 是否对应按钮白名单适配器（实例 ID 可为自定义名，如"猫饼"→lark）。"""
        pid = str(platform_id or "").strip().lower()
        if not pid:
            return False
        allowed = {
            str(item).strip().lower() for item in (self.prefs.button_platforms or [])
        }
        if pid in allowed:
            return True
        try:
            insts = getattr(
                getattr(self.context, "platform_manager", None), "platform_insts", None
            )
            for inst in insts or []:
                meta = inst.meta()
                names = {
                    str(getattr(meta, "id", "") or "").strip().lower(),
                    str(getattr(meta, "name", "") or "").strip().lower(),
                }
                if pid in names and (names & allowed):
                    return True
        except Exception as exc:
            logger.warning(f"[推送中心][config] 解析平台适配器类型失败: {exc}")
            return False
        return False

    def _instant_allowed(self, actor: Actor, prefs: Prefs) -> tuple[bool, str]:
        """即时推送权限：黑名单拒绝；私聊允许；群聊仅平台群管理员允许。"""
        if is_blocked(actor.umo, prefs):
            return False, "该会话已被加入黑名单，暂不可使用该功能"
        if actor.scope == "private":
            return True, ""
        if actor.group_probe_unavailable:
            return False, "当前平台无法识别群管理员，请到私聊处理"
        if not actor.is_platform_group_admin:
            return False, "仅群管理员可在群内立即推送，个人请私聊处理"
        return True, ""

    def _match_provider(self, token: str) -> Any:
        """按 id 相等或 name 相等 / 前缀匹配内容源（忽略大小写）。"""
        text = str(token or "").strip().lower()
        if not text:
            return None
        for provider in self.registry.all():
            if str(getattr(provider, "id", "")).lower() == text:
                return provider
        for provider in self.registry.all():
            name = str(getattr(provider, "name", "") or "").lower()
            if name and (name == text or name.startswith(text)):
                return provider
        return None

    @staticmethod
    def _normalize_time(value: Any) -> str | None:
        text = str(value or "").strip()
        matched = _TIME_RE.match(text)
        if not matched:
            return None
        return f"{int(matched.group(1)):02d}:{matched.group(2)}"

    def _provider_default_schedule(
        self, provider: Any, config_values: dict
    ) -> tuple[str, str, list[int]]:
        """内容源配置默认频率 / 时间（合法时）否则 default_schedule。"""
        sched = getattr(provider, "default_schedule", None)
        frequency = str(getattr(sched, "frequency", "daily") or "daily").strip().lower()
        if frequency not in FREQUENCIES:
            frequency = "daily"
        time_hhmm = self._normalize_time(getattr(sched, "time_hhmm", "08:00")) or "08:00"
        weekdays = list(getattr(sched, "weekdays", []) or [])
        cfg_frequency = str(config_values.get("default_frequency") or "").strip().lower()
        if cfg_frequency in FREQUENCIES:
            frequency = cfg_frequency
        cfg_time = self._normalize_time(config_values.get("default_time"))
        if cfg_time:
            time_hhmm = cfg_time
        return frequency, time_hhmm, weekdays

    def _find_subscription_item(self, umo: str, provider_id: str) -> Any:
        if not umo:
            return None
        try:
            subscription = self.service.get_subscription_by_target(umo)
            if subscription is None or subscription.id is None:
                return None
            for item in self.service.list_items(subscription.id):
                if item.provider_id == provider_id:
                    return item
        except Exception as exc:
            logger.warning(f"[推送中心] 查询会话订阅项失败: {exc}")
        return None

    def _resolve_test_payload(
        self,
        umo: str,
        provider: Any,
        *,
        params: dict | None = None,
        frequency: str | None = None,
        time_hhmm: str | None = None,
        weekdays: list[int] | None = None,
    ) -> tuple[dict, str, str, list[int]]:
        """立即推送参数解析：显式传参 > 本会话已有订阅项 > 内容源默认。"""
        config_values = settings.provider_values(provider, self.config)
        default_frequency, default_time, default_weekdays = self._provider_default_schedule(
            provider, config_values
        )
        resolved_params = params
        resolved_frequency = frequency
        resolved_time = time_hhmm
        resolved_weekdays = weekdays
        if resolved_params is None or resolved_frequency is None or resolved_time is None:
            item = self._find_subscription_item(umo, provider.id)
            if item is not None:
                if resolved_params is None:
                    try:
                        resolved_params, _key = normalize_params(provider, item.params)
                    except Exception:
                        resolved_params = item.params
                if resolved_frequency is None:
                    resolved_frequency = item.frequency or default_frequency
                if resolved_time is None:
                    resolved_time = self._normalize_time(item.time_hhmm) or default_time
                if resolved_weekdays is None:
                    resolved_weekdays = list(item.weekdays or [])
        if resolved_params is None:
            try:
                resolved_params, _key = normalize_params(provider, default_params(provider))
            except Exception:
                resolved_params = {}
        if not resolved_frequency:
            resolved_frequency = default_frequency
        if not resolved_time:
            resolved_time = default_time
        if resolved_weekdays is None:
            resolved_weekdays = default_weekdays
        return (
            resolved_params,
            resolved_frequency,
            resolved_time,
            list(resolved_weekdays),
        )

    async def _build_and_render(
        self,
        provider: Any,
        params: dict,
        frequency: str,
        time_hhmm: str,
        weekdays: list[int],
    ) -> tuple[Any, str]:
        """构建并渲染内容 → (RenderedContent 或 None, 错误说明)。"""
        config_values = settings.provider_values(provider, self.config)
        ctx = BuildContext(
            params=params,
            date=datetime.now().date().isoformat(),
            config=config_values,
            frequency=frequency,
            time_hhmm=time_hhmm,
            weekdays=list(weekdays or []),
            state=ProviderState(self.db),
            data_dir=ensure_provider_data_dir(self.data_dir, provider.id),
        )
        try:
            content = await provider.build(ctx)
        except Exception as exc:
            logger.warning(f"[推送中心] 内容源生成失败 provider={provider.id}: {exc}")
            return None, f"内容生成失败：{exc}"
        if content is None:
            return None, "内容源未产出内容"
        try:
            rendered = await self.renderer.render(provider, content)
        except Exception as exc:
            logger.warning(f"[推送中心] 渲染失败 provider={provider.id}: {exc}")
            return None, f"渲染失败：{exc}"
        return rendered, ""

    async def _send_test_message(
        self,
        umo: str,
        provider_id: str,
        *,
        params: dict | None = None,
        frequency: str | None = None,
        time_hhmm: str | None = None,
        weekdays: list[int] | None = None,
        omit_resend: bool = False,
    ) -> tuple[bool, str]:
        """构建并立即推送一条测试消息（不写投递日志）→ (ok, error)。

        omit_resend=True 时去掉「再发一条」按钮（仅保留「已收到」），用于再发次数达上限后。
        """
        provider = self.registry.get(provider_id)
        if provider is None:
            return False, f"内容源不存在：{provider_id}"
        config_values = settings.provider_values(provider, self.config)
        if not config_values.get("enable", True):
            return False, "内容源已停用，请先启用"
        health = settings.provider_health(provider, self.config)
        if not health.get("ready"):
            return False, f"内容源不可用：{health.get('detail') or '未就绪'}"
        resolved = self._resolve_test_payload(
            umo,
            provider,
            params=params,
            frequency=frequency,
            time_hhmm=time_hhmm,
            weekdays=weekdays,
        )
        rendered, error = await self._build_and_render(provider, *resolved)
        if rendered is None:
            return False, error
        if omit_resend and rendered.buttons:
            filtered: list[list[dict]] = []
            for row in rendered.buttons:
                keep = [
                    btn
                    for btn in row
                    if not (
                        isinstance(btn, dict)
                        and isinstance(btn.get("data"), dict)
                        and btn["data"].get("a") == "test_resend"
                    )
                ]
                if keep:
                    filtered.append(keep)
            rendered.buttons = filtered
        target, target_error = resolve_target(umo)
        if target is None:
            return False, f"无效的推送目标：{target_error}"
        result = await self.delivery.send_now(target=target, rendered=rendered)
        if not result.ok:
            return False, result.error or "发送失败"
        return True, ""

    # ================= 内容源命令分发（ADR-010） =================

    # filter.command 仅在类定义期逐命令装饰，无法承接运行时动态声明的 provider 命令；
    # 这里用一个覆盖全部会话类型的入口做统一分发：只处理命中 provider 命令的消息并
    # stop_event，未命中直接返回不吞消息。
    @filter.event_message_type(
        EventMessageType.GROUP_MESSAGE
        | EventMessageType.PRIVATE_MESSAGE
        | EventMessageType.OTHER_MESSAGE
    )
    async def provider_command_dispatch(self, event: AstrMessageEvent):
        reply = await self.commands.handle(event)
        if reply is None:
            return
        self._touch_seen_session(event)
        stop = getattr(event, "stop_event", None)
        if callable(stop):
            try:
                stop()
            except Exception as exc:
                logger.warning(f"[推送中心][commands] stop_event 调用失败: {exc}")
        if isinstance(reply, CommandReply):
            text = reply.text
            image_path = reply.image_path
        else:
            text = str(reply)
            image_path = None
        if image_path:
            if os.path.isfile(image_path):
                try:
                    components = [Plain(text), BotImage.fromFileSystem(image_path)]
                    chain_maker = getattr(event, "chain_result", None)
                    if callable(chain_maker):
                        yield chain_maker(components)
                    else:
                        chain = MessageChain()
                        chain.chain = components
                        yield chain
                    return
                except Exception as exc:
                    logger.warning(
                        f"[推送中心][commands] 命令图文消息构造失败，回退文字: {exc}"
                    )
            else:
                logger.warning(
                    f"[推送中心][commands] 命令返回图片不存在，回退文字: {image_path}"
                )
        yield event.plain_result(text)

    # ================= 指令 =================

    @filter.command("推送中心")
    async def hub_center_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        lines = ["📬 推送中心", "已加载内容源："]
        for provider in self.registry.all():
            values = settings.provider_values(provider, self.config)
            enabled_text = "已启用" if values.get("enable", True) else "已停用"
            h = settings.provider_health(provider, self.config)
            status = "可用" if h.get("ready") else f"不可用（{h.get('detail')}）"
            lines.append(f"· {provider.name}（{provider.id}）— {status} · {enabled_text}")
        lines.append("可用指令：/订阅 /我的订阅 /修改订阅 /退订 /立即推送")
        yield event.plain_result("\n".join(lines))

    @filter.command("订阅")
    async def subscribe_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self.flow.start_subscribe(event, self._cmd_args(event, ("订阅",)))
        finally:
            self._stop_event_safely(event)

    @filter.command("我的订阅")
    async def my_subscriptions_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        actor, _unavailable = await self.guard.actor_from_event(event)
        umo = actor.umo or str(getattr(event, "unified_msg_origin", "") or "")
        empty_text = "本会话还没有订阅项，发送 /订阅 开始订阅。"
        if is_blocked(actor.umo, self.prefs):
            yield event.plain_result(empty_text)
            return
        subscription = self.service.get_subscription_by_target(umo)
        if subscription is None:
            yield event.plain_result(empty_text)
            return
        items = self.service.list_items_for_actor(subscription, actor)
        if not items:
            yield event.plain_result(empty_text)
            return
        lines = ["📋 我的订阅"]
        for idx, item in enumerate(items, start=1):
            provider = self.registry.get(item.provider_id)
            lines.append(describe_item(provider, item, idx))
        lines.append("修改请发 /修改订阅，退订请发 /退订")
        yield event.plain_result("\n".join(lines))

    @filter.command("修改订阅")
    async def modify_subscription_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self.flow.start_modify(event, "")
        finally:
            self._stop_event_safely(event)

    @filter.command("退订")
    async def unsubscribe_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self.flow.start_unsubscribe(event, self._cmd_args(event, ("退订",)))
        finally:
            self._stop_event_safely(event)

    @filter.command("立即推送")
    async def instant_push_cmd(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        guard = self.guard
        actor, _unavailable = await guard.actor_from_event(event)
        allowed, reason = self._instant_allowed(actor, self.prefs)
        if not allowed:
            await self._send_text(event, f"❌ {reason}")
            return
        args = self._cmd_args(event, ("立即推送",))
        provider = self._match_provider(args) if args else None
        if provider is None:
            names = (
                "、".join(f"{item.name}（{item.id}）" for item in self.registry.all())
                or "（无可用内容源）"
            )
            prefix = f"未找到内容源「{args}」。\n" if args else ""
            await self._send_text(
                event, f"{prefix}用法：/立即推送 <内容源>\n可用内容源：{names}"
            )
            return
        ok, error = await self._send_test_message(umo, provider.id)
        if ok:
            await self._send_text(event, f"✅ 已立即推送「{provider.name}」")
        else:
            await self._send_text(event, f"❌ 立即推送失败：{error}")

    # ================= 按钮回调 =================

    @staticmethod
    def _stop_event_safely(event) -> None:
        """兜底拦截事件，避免命令/按钮处理后流水线继续走到 LLM 再回一遍。"""
        stop = getattr(event, "stop_event", None)
        if not callable(stop):
            return
        try:
            stop()
        except Exception as exc:
            logger.warning(f"[推送中心] stop_event 调用失败: {exc}")

    @_optional_button_action
    async def on_button_action(self, event: AstrMessageEvent):
        self._touch_seen_session(event)
        try:
            await self._handle_button_action(event)
        finally:
            self._stop_event_safely(event)

    async def _handle_button_action(self, event: AstrMessageEvent):
        interaction = None
        getter = getattr(event, "get_button_interaction", None)
        if callable(getter):
            try:
                interaction = getter()
            except Exception:
                interaction = None
        raw_data = getattr(interaction, "data", None) if interaction is not None else None
        data = raw_data if isinstance(raw_data, dict) else {}
        action_id = getattr(interaction, "action_id", "") if interaction is not None else ""
        if "s" in data:
            logger.info(f"[推送中心][button] 向导按钮回调 action_id={action_id}")
            await self.flow.handle_button(event)
            return
        if "a" not in data:
            return
        action = str(data.get("a") or "")
        if action == "test_ack":
            await self._send_text(event, "✅ 已收到，按钮交互正常。")
            return
        if action == "test_resend":
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            guard = self.guard
            actor, _unavailable = await guard.actor_from_event(event)
            allowed, reason = self._instant_allowed(actor, self.prefs)
            if not allowed:
                await self._send_text(event, f"❌ {reason}")
                return
            provider_id = str(data.get("p") or "demo")
            count = self._next_resend_count(umo, provider_id)
            if count is None:
                logger.info(
                    f"[推送中心][button] 再发已达上限 umo={umo} provider={provider_id}"
                )
                await self._send_text(
                    event,
                    f"⚠️ 今日再发次数已达上限（{RESEND_DAILY_LIMIT} 次），"
                    "请等待下次定时推送或明天再试。",
                )
                return
            omit_resend = count > RESEND_FREE_TIMES
            logger.info(
                f"[推送中心][button] 再发一条 provider={provider_id} "
                f"第 {count} 次 omit_resend={omit_resend}"
            )
            ok, error = await self._send_test_message(
                umo, provider_id, omit_resend=omit_resend
            )
            if not ok:
                await self._send_text(event, f"❌ 立即推送失败：{error}")
            return
        await self._send_text(event, "未知按钮操作")

    # ================= Web API：配置页（平台设置 / 内容源） =================

    def _next_resend_count(self, umo: str, provider_id: str) -> int | None:
        """「再发一条」每日限次（按会话 + 内容源 + 当天）：返回本次递增后的次数；达上限返回 None。"""
        today = datetime.now().date().isoformat()
        key = f"resend:{umo}:{today}"
        now = now_iso()
        try:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT value_json FROM provider_state "
                    "WHERE provider_id = ? AND key = ?",
                    (provider_id, key),
                ).fetchone()
                count = 0
                if row is not None:
                    try:
                        count = int(json.loads(row["value_json"]).get("count", 0))
                    except Exception:
                        count = 0
                if count >= RESEND_DAILY_LIMIT:
                    return None
                count += 1
                conn.execute(
                    "INSERT INTO provider_state (provider_id, key, value_json, updated_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(provider_id, key) DO UPDATE SET "
                    "value_json = excluded.value_json, updated_at = excluded.updated_at",
                    (
                        provider_id,
                        key,
                        json.dumps({"count": count}, ensure_ascii=False),
                        now,
                    ),
                )
                return count
        except Exception as exc:
            logger.warning(f"[推送中心][button] 再发次数读写失败，按放行处理: {exc}")
            return 1

    def _audit_config_change(self, action: str, target: str, detail: dict) -> None:
        actor_id = getattr(request, "username", None)
        try:
            with self.db.transaction() as conn:
                audit.record(
                    conn,
                    action=action,
                    actor_id=actor_id,
                    target=target,
                    detail=detail,
                )
        except Exception as exc:
            logger.warning(f"[推送中心][audit] 写入配置审计失败: {exc}")

    async def _web_settings_get(self):
        """平台设置读取：字段元信息 + 当前 hub.* 值（含平台下拉候选）。"""
        return json_response(settings.hub_payload(self.prefs, self.platform_options))

    async def _web_settings_save(self):
        """平台设置保存：校验失败返回 400，成功热更新 Prefs 并写审计。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据", status_code=400)
        values = payload.get("values", payload)
        try:
            new_prefs, errors, changed = settings.apply_hub_update(
                self.config, values, self.platform_options
            )
        except Exception as exc:
            logger.error(f"[推送中心][web] 保存平台设置失败: {exc}")
            return error_response("保存平台设置失败", status_code=500)
        if errors:
            return error_response("；".join(errors), status_code=400)
        assert new_prefs is not None
        self.prefs = new_prefs
        self.guard.prefs = new_prefs
        self.renderer.image_settings = new_prefs.image_settings()
        self.delivery.prefs = new_prefs
        self.service.prefs = new_prefs
        self.flow.prefs = new_prefs
        self.commands.prefs = new_prefs
        self.scheduler.prefs = new_prefs
        if changed:
            self._audit_config_change(
                audit.ACTION_SETTINGS_UPDATE, "hub", {"fields": changed}
            )
        return json_response(
            {"ok": True, "values": new_prefs.hub_values(), "changed": changed}
        )

    async def _web_providers_list(self):
        """内容源列表：启用状态、健康状态、能力标签与描述。"""
        try:
            providers = settings.list_providers(self.registry, self.config)
        except Exception as exc:
            logger.error(f"[推送中心][web] 读取内容源列表失败: {exc}")
            return error_response("读取内容源列表失败", status_code=500)
        return json_response({"ok": True, "providers": providers})

    async def _web_provider_config_get(self):
        """单个内容源配置：ConfigField schema + 当前值（secret 掩码）+ 默认值 + health。"""
        provider_id = str(request.query.get("provider_id", "") or "").strip()
        if not provider_id:
            return error_response("缺少 provider_id", status_code=400)
        provider = self.registry.get(provider_id)
        if provider is None:
            return error_response(f"内容源不存在: {provider_id}", status_code=404)
        return json_response(settings.provider_config_payload(provider, self.config))

    async def _web_provider_config_save(self):
        """保存单个内容源配置：服务端校验、secret 留空保留原值、写审计。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据", status_code=400)
        provider_id = str(payload.get("provider_id") or "").strip()
        if not provider_id:
            return error_response("缺少 provider_id", status_code=400)
        provider = self.registry.get(provider_id)
        if provider is None:
            return error_response(f"内容源不存在: {provider_id}", status_code=404)
        values = payload.get("values")
        if not isinstance(values, dict):
            return error_response("无效的请求数据：values 必须是对象", status_code=400)
        try:
            _final, errors, changed = settings.apply_provider_update(
                self.config, provider, values
            )
        except Exception as exc:
            logger.error(f"[推送中心][web] 保存内容源配置失败: {exc}")
            return error_response("保存内容源配置失败", status_code=500)
        if errors:
            return error_response("；".join(errors), status_code=400)
        if changed:
            self._audit_config_change(
                audit.ACTION_PROVIDER_CONFIG_UPDATE,
                provider_id,
                {"fields": changed},
            )
        return json_response(
            {
                "ok": True,
                "provider_id": provider_id,
                "changed": changed,
                "values": settings.provider_values_masked(provider, self.config),
            }
        )

    async def _web_provider_toggle(self):
        """快速启用 / 停用内容源。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据", status_code=400)
        provider_id = str(payload.get("provider_id") or "").strip()
        if not provider_id:
            return error_response("缺少 provider_id", status_code=400)
        provider = self.registry.get(provider_id)
        if provider is None:
            return error_response(f"内容源不存在: {provider_id}", status_code=404)
        try:
            desc, errors, changed = settings.toggle_provider(
                self.config, provider, payload.get("enabled")
            )
        except Exception as exc:
            logger.error(f"[推送中心][web] 切换内容源状态失败: {exc}")
            return error_response("切换内容源状态失败", status_code=500)
        if errors:
            return error_response("；".join(errors), status_code=400)
        if changed:
            self._audit_config_change(
                audit.ACTION_PROVIDER_TOGGLE, provider_id, {"fields": changed}
            )
        return json_response({"ok": True, "provider": desc, "changed": changed})

    async def _web_provider_test_send(self):
        """向所选会话立即推送一条测试消息（按默认参数生成，不写投递日志）。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据", status_code=400)
        provider_id = str(payload.get("provider_id") or "").strip()
        if not provider_id:
            return error_response("缺少 provider_id", status_code=400)
        provider = self.registry.get(provider_id)
        if provider is None:
            return error_response(f"内容源不存在: {provider_id}", status_code=404)
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            return error_response("无效会话：缺少 umo", status_code=400)
        target, target_error = resolve_target(umo)
        if target is None:
            return error_response(f"无效会话：{target_error}", status_code=400)
        config_values = settings.provider_values(provider, self.config)
        if not config_values.get("enable", True):
            return error_response("内容源已停用，请先启用", status_code=400)
        try:
            params, _key = normalize_params(provider, default_params(provider))
        except Exception:
            params = {}
        frequency, time_hhmm, weekdays = self._provider_default_schedule(
            provider, config_values
        )
        sent = False
        degraded = False
        error = ""
        rendered, build_error = await self._build_and_render(
            provider, params, frequency, time_hhmm, weekdays
        )
        if rendered is None:
            error = build_error
        else:
            result = await self.delivery.send_now(target=target, rendered=rendered)
            sent = bool(result.ok)
            degraded = bool(result.degraded)
            if not sent:
                error = str(result.error or "发送失败")
        audit_umo = mask_target(target)
        self._audit_config_change(
            audit.ACTION_PROVIDER_TEST_SEND,
            provider_id,
            {"umo": audit_umo, "sent": sent, "error": error[:200]},
        )
        return json_response(
            {
                "ok": True,
                "provider_id": provider_id,
                "umo": umo,
                "sent": sent,
                "degraded": degraded,
                "error": error,
            }
        )

    async def _web_sessions_list(self):
        """会话选择器数据：活跃 UMO + 发送者（供会话黑名单选择）。"""
        search = str(request.query.get("search", "") or "").strip()
        raw_limit = request.query.get("limit", "200")
        try:
            limit = max(1, min(int(raw_limit), 500))
        except (TypeError, ValueError):
            limit = 200
        records: list = []
        db = None
        try:
            db = self.context.get_db()
        except Exception as exc:
            logger.warning(f"[推送中心][sessions] 获取 AstrBot 数据库失败: {exc}")
        if db is not None and hasattr(db, "get_umo_senders"):
            try:
                records = await db.get_umo_senders(search, limit)
            except Exception as exc:
                logger.warning(f"[推送中心][sessions] 读取 UMO 发送者失败: {exc}")
                records = []
        seen_rows: list = []
        try:
            seen_rows = [
                dict(row)
                for row in self.db.query(
                    "SELECT umo, label, kind FROM seen_sessions "
                    "ORDER BY last_seen DESC LIMIT ?",
                    (limit,),
                )
            ]
        except Exception as exc:
            logger.warning(f"[推送中心][sessions] 读取 seen_sessions 失败: {exc}")
        sessions = build_sessions(records, seen_rows, search)
        return json_response(
            {
                "ok": True,
                "sessions": sessions,
                "search": search,
            }
        )

    # ================= Web API：订阅管理 / 投递日志 / 统计 =================

    @staticmethod
    def _is_int(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    @classmethod
    def _parse_int_list(cls, raw: Any) -> list[int] | None:
        if not isinstance(raw, list) or not raw:
            return None
        if not all(cls._is_int(entry) for entry in raw):
            return None
        return list(raw)

    @staticmethod
    def _query_int(value: Any, default: int) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _web_actor(subscription: Any, username: Any) -> Actor:
        umo = (
            str(getattr(subscription, "umo", None) or "[webui]")
            if subscription is not None
            else "[webui]"
        )
        scope = (
            str(getattr(subscription, "scope", None) or "group")
            if subscription is not None
            else "group"
        )
        return Actor(umo=umo, sender_id=str(username or "webui"), scope=scope)

    def _web_batch_actor(self, item_ids: list[int]) -> Actor:
        username = getattr(request, "username", None)
        for item_id in item_ids:
            item = self.service.get_item(item_id)
            if item is None or item.cancelled_at:
                continue
            subscription = self.service.get_subscription(item.subscription_id)
            return self._web_actor(subscription, username)
        return self._web_actor(None, username)

    def _web_purge_actor(self, item_ids: list[int]) -> Actor:
        """物理删除的审计操作者：取第一个存在的项（含已退订项）所属订阅主体。"""
        username = getattr(request, "username", None)
        for item_id in item_ids:
            item = self.service.get_item(item_id)
            if item is None:
                continue
            subscription = self.service.get_subscription(item.subscription_id)
            return self._web_actor(subscription, username)
        return self._web_actor(None, username)

    async def _web_subscriptions_list(self):
        """订阅总览（只读）：主体 + 订阅项 + 汇总 + 过滤。"""
        search = str(request.query.get("search", "") or "").strip()
        provider_id = str(request.query.get("provider_id", "") or "").strip()
        status = str(request.query.get("status", "all") or "all").strip().lower()
        if status not in ("all", "active", "paused", "blocked"):
            return error_response("无效的状态筛选", status_code=400)
        page = self._query_int(request.query.get("page", 1), 1)
        page_size = self._query_int(request.query.get("page_size", 10), 10)
        try:
            result = insights.overview_subscriptions(
                self.db,
                self.registry,
                self.prefs,
                search=search,
                provider_id=provider_id,
                status=status,
                page=page,
                page_size=page_size,
            )
        except Exception as exc:
            logger.error(f"[推送中心][web] 读取订阅列表失败: {exc}")
            return error_response("读取订阅列表失败", status_code=500)
        return json_response({"ok": True, **result})

    async def _web_subscription_item_get(self):
        """订阅项配置读取（只读）：订阅项 + 内容源表单 schema + 订阅主体。"""
        raw_id = request.query.get("id")
        item_id: int | None = None
        if raw_id is not None and not isinstance(raw_id, bool):
            try:
                item_id = int(str(raw_id).strip())
            except (TypeError, ValueError):
                item_id = None
        if item_id is None:
            return error_response("缺少有效的订阅项 id", status_code=400)
        item = self.service.get_item(item_id)
        if item is None:
            return error_response(f"订阅项不存在: {item_id}", status_code=404)
        if item.cancelled_at:
            return error_response("订阅项已退订，无法修改配置", status_code=400)
        provider = self.registry.get(item.provider_id)
        if provider is None:
            return error_response(f"内容源不存在: {item.provider_id}", status_code=404)
        subscription = self.service.get_subscription(item.subscription_id)
        payload = insights.build_item_detail(item, provider, subscription, self.prefs)
        return json_response({"ok": True, **payload})

    async def _web_subscriptions_manage(self):
        """订阅管理（POST）：暂停 / 恢复 / 批量改时间 / 批量删除 / 退订清理 / 修改配置。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据：缺少 action", status_code=400)
        raw_action = payload.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            return error_response("无效的请求数据：缺少 action", status_code=400)
        action = raw_action.strip()
        username = getattr(request, "username", None)
        try:
            if action in ("pause_item", "resume_item"):
                raw_id = payload.get("item_id")
                if not self._is_int(raw_id):
                    return error_response("无效的 item_id", status_code=400)
                item = self.service.get_item(raw_id)
                if item is None or item.cancelled_at:
                    return error_response(f"订阅项不存在: {raw_id}", status_code=404)
                subscription = self.service.get_subscription(item.subscription_id)
                actor = self._web_actor(subscription, username)
                enabled = action == "resume_item"
                updated = self.service.set_item_enabled(raw_id, enabled, actor=actor)
                if updated is None:
                    return error_response(f"订阅项不存在: {raw_id}", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "item_id": raw_id,
                        "enabled": bool(updated.enabled),
                    }
                )
            if action in ("pause_subscription", "resume_subscription"):
                raw_id = payload.get("subscription_id")
                if not self._is_int(raw_id):
                    return error_response("无效的 subscription_id", status_code=400)
                subscription = self.service.get_subscription(raw_id)
                if subscription is None:
                    return error_response(f"订阅主体不存在: {raw_id}", status_code=404)
                actor = self._web_actor(subscription, username)
                new_status = "active" if action == "resume_subscription" else "paused"
                result = self.service.set_subscription_status(
                    raw_id, new_status, actor=actor
                )
                if result is None:
                    return error_response(f"订阅主体不存在: {raw_id}", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "subscription_id": raw_id,
                        "status": result.status,
                    }
                )
            if action in ("batch_pause", "batch_resume"):
                item_ids = self._parse_int_list(payload.get("item_ids"))
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                actor = self._web_batch_actor(item_ids)
                updated, missing = self.service.batch_set_item_enabled(
                    item_ids, action == "batch_resume", actor=actor
                )
                if updated == 0:
                    return error_response("未找到对应的订阅项", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "updated": updated,
                        "missing": missing,
                    }
                )
            if action == "batch_set_time":
                item_ids = self._parse_int_list(payload.get("item_ids"))
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                normalized_time = self._normalize_time(payload.get("time_hhmm"))
                if normalized_time is None:
                    return error_response("时间格式应为 HH:MM", status_code=400)
                actor = self._web_batch_actor(item_ids)
                updated, missing = self.service.batch_set_time(
                    item_ids, normalized_time, actor=actor
                )
                if updated == 0:
                    return error_response("未找到对应的订阅项", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "time_hhmm": normalized_time,
                        "updated": updated,
                        "missing": missing,
                    }
                )
            if action == "delete_items":
                raw_ids = payload.get("item_ids")
                if raw_ids is None and "item_id" in payload:
                    raw_ids = [payload.get("item_id")]
                item_ids = self._parse_int_list(raw_ids)
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                existing_ids: list[int] = []
                missing: list[int] = []
                seen: set[int] = set()
                for item_id in item_ids:
                    if item_id in seen:
                        continue
                    seen.add(item_id)
                    existing = self.service.get_item(item_id)
                    if existing is not None and not existing.cancelled_at:
                        existing_ids.append(item_id)
                    else:
                        missing.append(item_id)
                if not existing_ids:
                    return error_response("未找到对应的订阅项", status_code=404)
                actor = self._web_batch_actor(existing_ids)
                deleted = self.service.delete_items(existing_ids, actor=actor)
                if deleted == 0:
                    return error_response("未找到对应的订阅项", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "deleted": deleted,
                        "missing": missing,
                    }
                )
            if action == "purge_items":
                raw_ids = payload.get("item_ids")
                if raw_ids is None and "item_id" in payload:
                    raw_ids = [payload.get("item_id")]
                item_ids = self._parse_int_list(raw_ids)
                if item_ids is None:
                    return error_response("缺少有效的 item_ids", status_code=400)
                actor = self._web_purge_actor(item_ids)
                deleted, missing = self.service.purge_cancelled_items(item_ids, actor=actor)
                if deleted == 0:
                    return error_response("未找到可删除的退订记录", status_code=404)
                return json_response(
                    {
                        "ok": True,
                        "action": action,
                        "deleted": deleted,
                        "missing": missing,
                    }
                )
            if action == "update_item":
                raw_id = payload.get("item_id")
                if not self._is_int(raw_id):
                    return error_response("无效的 item_id", status_code=400)
                item = self.service.get_item(raw_id)
                if item is None:
                    return error_response(f"订阅项不存在: {raw_id}", status_code=404)
                if item.cancelled_at:
                    return error_response("订阅项已退订，无法修改配置", status_code=400)
                provider = self.registry.get(item.provider_id)
                if provider is None:
                    return error_response("内容源不存在", status_code=404)

                raw_params = payload.get("params")
                if raw_params is None:
                    source = default_params(provider)
                elif not isinstance(raw_params, dict):
                    return error_response("params 必须是对象", status_code=400)
                else:
                    source = raw_params

                raw_frequency = payload.get("frequency")
                if raw_frequency is None:
                    frequency = item.frequency
                else:
                    if not isinstance(raw_frequency, str):
                        return error_response("无效的推送频率", status_code=400)
                    frequency = raw_frequency.strip().lower()
                    if frequency not in FREQUENCIES:
                        return error_response("无效的推送频率", status_code=400)
                if frequency == "event" and not getattr(provider, "events", None):
                    return error_response("该内容源不支持事件触发", status_code=400)

                if frequency != "weekly":
                    weekdays: list[int] = []
                else:
                    raw_weekdays = payload.get("weekdays")
                    if raw_weekdays is None:
                        raw_weekdays = []
                    if not isinstance(raw_weekdays, list):
                        return error_response("星期取值应为 1-7", status_code=400)
                    day_set: set[int] = set()
                    for entry in raw_weekdays:
                        if not self._is_int(entry) or entry < 1 or entry > 7:
                            return error_response("星期取值应为 1-7", status_code=400)
                        day_set.add(entry)
                    if not day_set:
                        return error_response("每周推送请至少选择一天", status_code=400)
                    weekdays = sorted(day_set)

                raw_time = payload.get("time_hhmm")
                if raw_time is None:
                    time_hhmm = (
                        self._normalize_time(item.time_hhmm)
                        or self._normalize_time(
                            getattr(
                                getattr(provider, "default_schedule", None),
                                "time_hhmm",
                                "08:00",
                            )
                        )
                        or "08:00"
                    )
                else:
                    normalized_time = self._normalize_time(raw_time)
                    if normalized_time is None:
                        return error_response("时间格式应为 HH:MM", status_code=400)
                    time_hhmm = normalized_time

                try:
                    params, params_key = normalize_params(provider, source)
                except SubscriptionDenied as exc:
                    return error_response(str(exc) or "参数不合法", status_code=400)

                schedule_hook = getattr(provider, "variant_schedule", None)
                variants: list[dict] = []
                seen_keys: set[str] = set()
                try:
                    for raw_variant in expand_subscribe_variants(provider, params):
                        variant_params = dict(raw_variant)
                        vkey = planner_variant_key(variant_params)
                        if vkey in seen_keys:
                            continue
                        seen_keys.add(vkey)
                        v_frequency, v_weekdays, v_time = variant_effective_schedule(
                            provider,
                            variant_params,
                            frequency,
                            list(weekdays),
                            time_hhmm,
                        )
                        v_frequency = str(v_frequency or "").strip().lower()
                        if v_frequency not in FREQUENCIES:
                            return error_response("无效的推送频率", status_code=400)
                        if v_frequency != "weekly":
                            v_weekdays = []
                        else:
                            variant_days: set[int] = set()
                            for entry in v_weekdays:
                                if (
                                    not self._is_int(entry)
                                    or entry < 1
                                    or entry > 7
                                ):
                                    return error_response(
                                        "星期取值应为 1-7", status_code=400
                                    )
                                variant_days.add(entry)
                            if not variant_days:
                                return error_response(
                                    "每周推送请至少选择一天", status_code=400
                                )
                            v_weekdays = sorted(variant_days)
                        if v_frequency == "event" and not getattr(
                            provider, "events", None
                        ):
                            return error_response(
                                "该内容源不支持事件触发", status_code=400
                            )
                        normalized_time = self._normalize_time(v_time)
                        if normalized_time is None:
                            return error_response(
                                "时间格式应为 HH:MM", status_code=400
                            )
                        variants.append(
                            {
                                "params": variant_params,
                                "variant_key": vkey,
                                "frequency": v_frequency,
                                "weekdays": v_weekdays,
                                "time_hhmm": normalized_time,
                            }
                        )
                except SubscriptionDenied as exc:
                    return error_response(str(exc) or "参数不合法", status_code=400)
                if not variants:
                    return error_response(
                        "参数有误：未生成可订阅的内容", status_code=400
                    )

                # 事件/暂停频率守卫：可调度类型不能被钩子静默保留为 event/off
                if callable(schedule_hook) and frequency in ("event", "off"):
                    for variant in variants:
                        if variant["frequency"] not in ("event", "off"):
                            continue
                        base_freq = variant_effective_schedule(
                            provider,
                            variant["params"],
                            "daily",
                            [],
                            time_hhmm,
                        )[0]
                        if base_freq not in ("event", "off"):
                            return error_response(
                                "当前频率为「仅事件触发/暂停」，无法用于该播报类型，请选择每天或每周",
                                status_code=400,
                            )

                scheduled_variants = [
                    variant
                    for variant in variants
                    if variant["frequency"] in ("daily", "weekly")
                ]
                if scheduled_variants:
                    stored_frequency = scheduled_variants[0]["frequency"]
                    stored_weekdays = (
                        list(scheduled_variants[0]["weekdays"])
                        if stored_frequency == "weekly"
                        else []
                    )
                else:
                    first_variant = variants[0]
                    stored_frequency = (
                        first_variant["frequency"]
                        if first_variant["frequency"] in ("event", "off")
                        else frequency
                    )
                    stored_weekdays = []

                subscription = self.service.get_subscription(item.subscription_id)
                if subscription is None:
                    return error_response("订阅主体不存在", status_code=400)
                actor = self._web_actor(subscription, username)
                conflict = self.service.find_conflict(
                    subscription_id=item.subscription_id,
                    provider_id=item.provider_id,
                    params_key=params_key,
                    visibility=item.visibility,
                    owner_sender_id=item.owner_sender_id,
                    exclude_item_id=item.id,
                )
                if conflict is not None:
                    return error_response(
                        f"与已有订阅项重复（#{conflict.id}），请修改参数或先退订已有项",
                        status_code=400,
                    )

                updated_item = SubscriptionItem(
                    id=item.id,
                    subscription_id=item.subscription_id,
                    provider_id=item.provider_id,
                    params=params,
                    params_key=params_key,
                    frequency=stored_frequency,
                    weekdays=stored_weekdays,
                    time_hhmm=time_hhmm,
                    enabled=item.enabled,
                    visibility=item.visibility,
                    owner_sender_id=item.owner_sender_id,
                )
                try:
                    saved = self.service.update_item(updated_item, actor=actor)
                except SubscriptionAlreadyExists as exc:
                    return error_response(
                        f"与已有订阅项重复（#{exc.item.id}），请修改参数或先退订已有项",
                        status_code=400,
                    )
                except SubscriptionDenied as exc:
                    return error_response(str(exc) or "操作失败", status_code=400)
                item_payload = insights.build_item_payload(saved, provider, subscription)
                return json_response({"ok": True, "action": action, "item": item_payload})
            return error_response(f"未知操作: {action}", status_code=400)
        except (SubscriptionDenied, ValueError) as exc:
            return error_response(str(exc) or "操作失败", status_code=400)
        except Exception as exc:
            logger.error(f"[推送中心][web] 订阅管理操作失败 action={action}: {exc}")
            return error_response("操作失败", status_code=500)

    async def _web_delivery_logs(self):
        """投递日志（只读）：日期区间 / 内容源 / 状态 / 搜索 + 分页 + 汇总。"""
        date_from = str(request.query.get("date_from", "") or "").strip()
        date_to = str(request.query.get("date_to", "") or "").strip()
        provider_id = str(request.query.get("provider_id", "") or "").strip()
        status = str(request.query.get("status", "all") or "all").strip().lower()
        search = str(request.query.get("search", "") or "").strip()
        if date_from and not _DATE_RE.match(date_from):
            return error_response("日期格式应为 YYYY-MM-DD", status_code=400)
        if date_to and not _DATE_RE.match(date_to):
            return error_response("日期格式应为 YYYY-MM-DD", status_code=400)
        if date_from and date_to and date_from > date_to:
            return error_response("开始日期不能晚于结束日期", status_code=400)
        if status not in ("all", "sent", "failed", "pending"):
            return error_response("无效的状态筛选", status_code=400)
        page = self._query_int(request.query.get("page", 1), 1)
        page_size = self._query_int(request.query.get("page_size", 20), 20)
        try:
            result = insights.query_delivery_logs(
                self.db,
                self.registry,
                date_from=date_from,
                date_to=date_to,
                provider_id=provider_id,
                status=status,
                search=search,
                page=page,
                page_size=page_size,
            )
        except Exception as exc:
            logger.error(f"[推送中心][web] 读取投递日志失败: {exc}")
            return error_response("读取投递日志失败", status_code=500)
        logs = result.get("logs")
        if isinstance(logs, list):
            for entry in logs:
                if not isinstance(entry, dict):
                    continue
                image_path = entry.pop("content_image_path", "")
                entry["content_image"] = _image_data_url(str(image_path or ""))
        return json_response({"ok": True, **result})

    async def _web_delivery_retry(self):
        """手动重试单条失败投递：立即执行一次投递并写审计。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("缺少有效的日志 id", status_code=400)
        raw_id = payload.get("id")
        if raw_id is None:
            raw_id = payload.get("log_id")
        if not self._is_int(raw_id):
            return error_response("缺少有效的日志 id", status_code=400)
        log_id = raw_id
        rows = self.db.query("SELECT * FROM delivery_log WHERE id = ?", (log_id,))
        provider_id = str(rows[0]["provider_id"] or "") if rows else ""
        try:
            result = await self.scheduler.retry_log(log_id)
        except Exception as exc:
            logger.error(f"[推送中心][web] 手动重试投递失败 log_id={log_id}: {exc}")
            return error_response("操作失败", status_code=500)
        code = result.get("code")
        if code == 404:
            return error_response(str(result.get("error") or "记录不存在"), status_code=404)
        if code == 400:
            return error_response(str(result.get("error") or "无法重试"), status_code=400)
        sent = bool(result.get("sent"))
        error_text = str(result.get("error") or "")
        self._audit_config_change(
            audit.ACTION_DELIVERY_RETRY,
            f"log:{log_id}",
            {
                "provider_id": provider_id,
                "sent": sent,
                "error": error_text[:200],
            },
        )
        return json_response(
            {
                "ok": True,
                "id": log_id,
                "sent": sent,
                "status": str(result.get("status") or ""),
                "attempts": int(result.get("attempts") or 0),
                "error": error_text,
            }
        )

    # ================= Web API：海报渲染引擎（手动安装） =================

    async def _web_poster_engine_status(self):
        """海报渲染引擎状态（只读）：不触发安装、不启动浏览器。"""
        try:
            engine = engine_install.engine_status(self.data_dir)
        except Exception as exc:
            logger.error(f"[推送中心][web] 读取渲染引擎状态失败: {exc}")
            return error_response("读取渲染引擎状态失败", status_code=500)
        return json_response({"ok": True, "engine": engine})

    async def _web_poster_engine_install(self):
        """手动下载安装 / 修复渲染引擎：仅用户显式调用时触发后台安装。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据", status_code=400)
        mirror = "auto"
        if payload.get("mirror") is not None:
            raw_mirror = payload.get("mirror")
            if not isinstance(raw_mirror, str):
                return error_response("无效的镜像选项", status_code=400)
            mirror = raw_mirror.strip().lower() or "auto"
            if mirror not in ("auto", "aliyun", "official"):
                return error_response("无效的镜像选项", status_code=400)
        if engine_install.is_installing():
            return json_response(
                {"ok": False, "error": "正在安装中"}, status_code=409
            )
        started = engine_install.start_install(self.data_dir, mirror=mirror)
        if not started:
            return json_response(
                {"ok": False, "error": "正在安装中"}, status_code=409
            )
        return json_response({"ok": True, "started": True})

    async def _web_poster_engine_remove(self):
        """删除已下载的渲染引擎组件（vendor / ms-playwright / 安装临时目录）。"""
        if engine_install.is_installing():
            return json_response(
                {"ok": False, "error": "正在安装中，无法删除"}, status_code=409
            )
        result = engine_install.uninstall_engine_files(self.data_dir)
        if not result.get("ok"):
            detail = "；".join(str(item) for item in (result.get("errors") or []))
            return error_response(
                "删除已下载组件失败" + (f"：{detail}" if detail else ""),
                status_code=500,
            )
        return json_response({"ok": True, **result})

    # ================= Web API：油价海报风格预览与自定义模板 =================

    def _oil_price_provider_dir(self) -> str:
        """油价 provider 专属数据目录（与 _render_oil_poster 的 data_dir 一致）。"""
        return ensure_provider_data_dir(self.data_dir, "oil_price")

    @staticmethod
    def _public_custom_style(entry: dict) -> dict:
        return {
            "name": entry.get("name", ""),
            "key": entry.get("key", ""),
            "width": entry.get("width", 1080),
            "height": entry.get("height", 1440),
            "updated_at": entry.get("updated_at", ""),
            "source_filename": entry.get("source_filename", ""),
        }

    @staticmethod
    def _preview_data_uri_from_file(path: str) -> str:
        """读取预览 PNG 并转为 data URI；超限/为空/失败返回空串。"""
        try:
            if not os.path.isfile(path):
                return ""
            size = os.path.getsize(path)
            if size <= 0 or size > POSTER_PREVIEW_MAX_BYTES:
                return ""
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            return ""
        if not raw or len(raw) > POSTER_PREVIEW_MAX_BYTES:
            return ""
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")

    @staticmethod
    def _downscale_preview_png(path: str, target_width: int = 420) -> None:
        """Pillow 可用时把预览图缩至目标宽度；Pillow 不可用或失败保持原图。"""
        tmp_path = path + ".resize.png"
        try:
            from PIL import Image

            with Image.open(path) as image:
                width, height = image.size
                if width <= target_width or width <= 0:
                    return
                new_height = max(1, int(round(height * target_width / width)))
                resized = image.convert("RGB").resize(
                    (target_width, new_height), Image.LANCZOS
                )
                resized.save(tmp_path, format="PNG")
            os.replace(tmp_path, path)
        except Exception:
            try:
                if os.path.isfile(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    async def _web_oil_price_poster_style_defaults(self):
        """内置默认风格列表（供配置页「恢复默认风格」）。"""
        try:
            from .providers.oil_price import params as oil_params

            styles = copy.deepcopy(
                [dict(item) for item in oil_params.DEFAULT_GEN_STYLES]
            )
        except Exception as exc:
            logger.warning(f"[推送中心][web] 读取默认海报风格失败: {exc}")
            return error_response("读取默认海报风格失败", status_code=500)
        return json_response({"ok": True, "styles": styles})

    async def _web_oil_price_custom_style_list(self):
        """自定义海报模板列表。"""
        try:
            from .providers.oil_price import custom_styles
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("读取自定义模板列表失败", status_code=500)
        try:
            provider_dir = self._oil_price_provider_dir()
            styles = [
                self._public_custom_style(entry)
                for entry in custom_styles.list_styles(provider_dir)
            ]
        except Exception as exc:
            logger.warning(f"[推送中心][web] 读取自定义海报模板列表失败: {exc}")
            return error_response("读取自定义模板列表失败", status_code=500)
        return json_response({"ok": True, "styles": styles})

    async def _web_oil_price_custom_style_upload(self):
        """上传/覆盖自定义海报模板（JSON：name/html/width?/height?/source_filename?）。"""
        try:
            from .providers.oil_price import custom_styles
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("保存自定义模板失败", status_code=500)
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据", status_code=400)
        try:
            provider_dir = self._oil_price_provider_dir()
            style = custom_styles.save_style(
                provider_dir,
                name=payload.get("name"),
                html=payload.get("html"),
                width=payload.get("width"),
                height=payload.get("height"),
                source_filename=payload.get("source_filename"),
            )
        except custom_styles.CustomStyleError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 保存自定义海报模板失败: {exc}")
            return error_response("保存自定义模板失败", status_code=500)
        return json_response(
            {
                "ok": True,
                "style": self._public_custom_style(style),
                "warnings": [],
            }
        )

    async def _web_oil_price_custom_style_delete(self):
        """按名称删除自定义海报模板（JSON：name）。"""
        try:
            from .providers.oil_price import custom_styles
        except Exception as exc:
            logger.warning(f"[推送中心][web] 加载自定义海报模板模块失败: {exc}")
            return error_response("删除自定义模板失败", status_code=500)
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无效的请求数据", status_code=400)
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip():
            return error_response("缺少风格名称", status_code=400)
        name_text = name.strip()
        try:
            provider_dir = self._oil_price_provider_dir()
            deleted = custom_styles.delete_style(provider_dir, name_text)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 删除自定义海报模板失败: {exc}")
            return error_response("删除自定义模板失败", status_code=500)
        if not deleted:
            return error_response(f"自定义风格不存在: {name_text}", status_code=404)
        return json_response({"ok": True})

    async def _web_oil_price_custom_style_example(self):
        """返回起步示例模板 HTML。"""
        try:
            from .providers.oil_price import custom_styles

            html = custom_styles.example_html()
        except Exception as exc:
            logger.warning(f"[推送中心][web] 读取示例模板失败: {exc}")
            return error_response("读取示例模板失败", status_code=500)
        if not html:
            return error_response("读取示例模板失败", status_code=500)
        return json_response({"ok": True, "html": html})

    async def _custom_style_preview_payload(self, style: str):
        """自定义模板预览：首次/模板变化时渲染缓存并返回 data URI，失败不抛 500。"""
        try:
            from .providers.oil_price import custom_styles, poster_html

            provider_dir = self._oil_price_provider_dir()
            if not provider_dir:
                return json_response({"ok": False, "error": "暂无预览", "style": ""})
            entry = custom_styles.get_style(provider_dir, style)
            if entry is None:
                entry = custom_styles.get_style_by_key(provider_dir, style)
            if entry is None:
                return json_response({"ok": False, "error": "暂无预览", "style": ""})
            key = str(entry.get("key") or "")
            try:
                ready = bool(htmlshot.engine_ready(provider_dir))
            except Exception:
                ready = False
            if not ready:
                return json_response(
                    {
                        "ok": False,
                        "error": "安装渲染引擎后可生成预览",
                        "style": key,
                    }
                )
            preview_file = custom_styles.preview_path(provider_dir, key)
            if not preview_file:
                return json_response(
                    {"ok": False, "error": "预览生成失败", "style": key}
                )
            template_path = str(entry.get("path") or "")
            cache_ok = False
            try:
                if (
                    os.path.isfile(preview_file)
                    and os.path.getsize(preview_file) > 0
                    and os.path.getmtime(preview_file)
                    >= os.path.getmtime(template_path)
                ):
                    cache_ok = True
            except OSError:
                cache_ok = False
            if not cache_ok:
                os.makedirs(os.path.dirname(preview_file), exist_ok=True)
                template_text = ""
                try:
                    with open(template_path, "r", encoding="utf-8") as fh:
                        template_text = fh.read()
                except OSError:
                    template_text = ""
                if not template_text:
                    return json_response(
                        {"ok": False, "error": "预览生成失败", "style": key}
                    )
                try:
                    sample = custom_styles.sample_preview_data()
                    html_text = poster_html.build_custom_poster_html(
                        template_text,
                        sample,
                        style_key=key,
                        style_name=str(entry.get("name") or style),
                        date_str=str(sample.get("date") or ""),
                    )
                    ok = await htmlshot.render_html_to_png(
                        html_text,
                        preview_file,
                        width=int(entry.get("width") or 1080),
                        height=int(entry.get("height") or 1440),
                        data_dir=provider_dir,
                    )
                except Exception as exc:
                    logger.warning(f"[推送中心][web] 渲染自定义海报预览失败: {exc}")
                    return json_response(
                        {"ok": False, "error": "预览生成失败", "style": key}
                    )
                if (
                    not ok
                    or not os.path.isfile(preview_file)
                    or os.path.getsize(preview_file) <= 0
                ):
                    return json_response(
                        {"ok": False, "error": "预览生成失败", "style": key}
                    )
                self._downscale_preview_png(preview_file, 420)
            data_uri = self._preview_data_uri_from_file(preview_file)
            if not data_uri:
                return json_response(
                    {"ok": False, "error": "预览生成失败", "style": key}
                )
            return json_response({"ok": True, "style": key, "data_uri": data_uri})
        except Exception as exc:
            logger.warning(f"[推送中心][web] 生成自定义海报预览失败: {exc}")
            return json_response({"ok": False, "error": "预览生成失败", "style": ""})

    async def _web_oil_price_poster_preview(self):
        """海报风格预览图（只读）：内置读预置文件，自定义按需生成；异常只返回 ok=False。"""
        style = str(request.query.get("style", "") or "").strip()
        if (
            not style
            or len(style) > POSTER_PREVIEW_MAX_STYLE_LEN
            or "/" in style
            or os.sep in style
            or ".." in style
            or any(ord(ch) < 32 for ch in style)
        ):
            return json_response({"ok": False, "error": "暂无预览", "style": ""})
        try:
            key = _poster_preview_style_key(style)
        except Exception as exc:
            logger.warning(f"[推送中心][web] 解析海报风格预览失败: {exc}")
            key = ""
        if not key:
            return await self._custom_style_preview_payload(style)
        path = _poster_preview_path(key)
        data_uri = ""
        try:
            if not os.path.isfile(path):
                return json_response({"ok": False, "error": "暂无预览", "style": key})
            size = os.path.getsize(path)
            if size <= 0 or size > POSTER_PREVIEW_MAX_BYTES:
                return json_response({"ok": False, "error": "暂无预览", "style": key})
            with open(path, "rb") as fh:
                raw = fh.read()
            data_uri = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
        except OSError as exc:
            logger.warning(f"[推送中心][web] 读取海报风格预览失败: {exc}")
            return json_response({"ok": False, "error": "暂无预览", "style": key})
        return json_response({"ok": True, "style": key, "data_uri": data_uri})

    async def _web_stats_overview(self):
        """统计概览（只读）：总量 / 内容源 / 近 N 天趋势 / 错误 / 最近失败。"""
        days = self._query_int(request.query.get("days", 7), 7)
        days = max(1, min(days, 30))
        try:
            result = insights.overview_stats(
                self.db, self.registry, days=days, prefs=self.prefs
            )
        except Exception as exc:
            logger.error(f"[推送中心][web] 读取统计概览失败: {exc}")
            return error_response("读取统计概览失败", status_code=500)
        return json_response({"ok": True, **result})
