"""astrbot_plugin_push_hub —— 推送中心插件入口。

订阅制多内容源聚合推送平台：会话内自助订阅、修改与退订；内置油价与测试订阅源；
统一调度、投递、权限管控、审计与配置页管理。入口负责装配、路由注册与清理，
业务实现按域位于 handlers / webapi / hub / providers 子包。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .handlers import ButtonsMixin, CommandsMixin, HandlerCommonMixin
from .handlers.buttons import _optional_button_action
from .hub import engine_install, htmlshot
from .hub.commands import CommandDispatcher
from .hub.config import Prefs
from .hub.db import Database
from .hub.delivery import DeliveryService
from .hub.flow import SubscriptionFlow
from .hub.lark_patch import install as _install_lark_card_patch
from .hub.lark_patch import install_form_value_bridge as _install_lark_form_patch
from .hub.lark_probe import LarkGroupAdminProbe
from .hub.permissions import PermissionGuard
from .hub.poster import registry as poster_registry
from .hub.provider import build_default_registry
from .hub.render import Renderer
from .hub.scheduler import Scheduler
from .hub.state import ProviderState
from .hub.subscription import SubscriptionService
from .hub.transports import build_default_transports
from .providers.horoscope import poster_kit as horoscope_poster_kit
from .providers.oil_price import poster_kit as oil_poster_kit
from .providers.zodiac import poster_kit as zodiac_poster_kit
from .webapi import (
    OilPriceWebMixin,
    WebApiCommonMixin,
    WebDeliveryMixin,
    WebEngineMixin,
    WebProvidersMixin,
    WebSessionsMixin,
    WebSettingsMixin,
    WebStatsMixin,
    WebSubscriptionsMixin,
)
from .webapi.common import CLOSED_ERROR_MESSAGE as CLOSED_ERROR_MESSAGE

PLUGIN_NAME = "astrbot_plugin_push_hub"
PLUGIN_VERSION = "1.2.3"

# 兼容 lark-oapi 1.7.5 的 WebSocket CARD 帧丢弃缺陷：启用卡片回调分发
_install_lark_card_patch()
# 飞书卡片表单提交：把 form_value 并入按钮回调 data（__form__）
_install_lark_form_patch()

__all__ = [
    "CLOSED_ERROR_MESSAGE",
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "PushHubPlugin",
]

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


def _data_dir() -> str:
    return os.path.join(get_astrbot_data_path(), "plugin_data", PLUGIN_NAME)


@register(
    PLUGIN_NAME,
    "momolee-gg",
    "订阅制多内容源聚合推送平台：会话内自助订阅、修改与退订，统一调度投递、权限管控与审计",
    PLUGIN_VERSION,
)
class PushHubPlugin(
    HandlerCommonMixin,
    CommandsMixin,
    ButtonsMixin,
    WebSettingsMixin,
    WebProvidersMixin,
    WebSessionsMixin,
    WebSubscriptionsMixin,
    WebDeliveryMixin,
    WebStatsMixin,
    WebEngineMixin,
    OilPriceWebMixin,
    WebApiCommonMixin,
    Star,
):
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
        self.renderer = Renderer(context)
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
        # 通知引擎层：新实例已激活（使热重载 / 快速重装前的旧卸载清理线程失效）
        engine_install.mark_plugin_active(self.data_dir)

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
            f"/{PLUGIN_NAME}/delivery/log-image",
            self._web_delivery_log_image,
            ["GET"],
            "delivery_log_image",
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
            f"/{PLUGIN_NAME}/poster-engine/node-path",
            self._web_poster_engine_node_path_get,
            ["GET"],
            "poster_engine_node_path_get",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/poster-engine/node-path",
            self._web_poster_engine_node_path_set,
            ["POST"],
            "poster_engine_node_path_set",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/poster-engine/mirrors",
            self._web_poster_engine_mirrors,
            ["GET"],
            "poster_engine_mirrors",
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
        # 海报公共路由：按已注册内容源参数化（前缀 / 默认风格表 / 模板与预览目录）
        oil_poster_kit.ensure_registered()
        horoscope_poster_kit.ensure_registered()
        zodiac_poster_kit.ensure_registered()
        for poster_spec in poster_registry.poster_specs():
            base = f"/{PLUGIN_NAME}/{poster_spec.route_base}"
            pid = poster_spec.provider_id
            for suffix, method, handler_name, route_name in (
                ("poster-preview", "GET", "_poster_preview", f"poster_{pid}_preview"),
                (
                    "poster-style-defaults",
                    "GET",
                    "_poster_style_defaults",
                    f"poster_{pid}_style_defaults",
                ),
                (
                    "custom-style/list",
                    "GET",
                    "_poster_custom_style_list",
                    f"poster_{pid}_custom_style_list",
                ),
                (
                    "custom-style/upload",
                    "POST",
                    "_poster_custom_style_upload",
                    f"poster_{pid}_custom_style_upload",
                ),
                (
                    "custom-style/delete",
                    "POST",
                    "_poster_custom_style_delete",
                    f"poster_{pid}_custom_style_delete",
                ),
                (
                    "custom-style/example",
                    "GET",
                    "_poster_custom_style_example",
                    f"poster_{pid}_custom_style_example",
                ),
            ):
                context.register_web_api(
                    f"{base}/{suffix}",
                    self._poster_route_handler(handler_name, pid),
                    [method],
                    route_name,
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
        # 海报渲染浏览器按事件循环常驻（空闲 60s 自动关闭）；卸载 / 重载时立即释放
        try:
            await htmlshot.close_all_browsers()
        except Exception as exc:
            logger.warning(f"[推送中心] 关闭海报渲染浏览器异常: {exc}")
        self.db.close()
        logger.info("[推送中心] 已清理后台任务并关闭数据库连接")
        # 卸载清理判断：AstrBot 卸载会在 terminate() 后删除插件目录；
        # 用短时守护线程等待目录消失再清理引擎文件，热重载/停用（目录仍在）不删任何内容
        try:
            plugin_dir = os.path.dirname(os.path.abspath(__file__))
            engine_install.spawn_uninstall_cleanup(plugin_dir, self.data_dir)
        except Exception as exc:
            logger.warning(f"[推送中心] 启动渲染引擎卸载清理检查失败: {exc}")

    # ================= AstrBot 处理器入口 =================
    # AstrBot 4.x 在装饰期按 handler.__module__ 登记处理器，加载期按
    # handler_module_path == 插件类的 __module__ 精确匹配后绑定。装饰方法若留在
    # handlers 子包的 Mixin 中，其 __module__ 会是子包模块名而无法绑定到本插件，
    # 因此以下 8 个被装饰处理器必须定义在本类体内，仅薄转发到 Mixin 的 _impl_* 实现。

    @filter.event_message_type(
        EventMessageType.GROUP_MESSAGE
        | EventMessageType.PRIVATE_MESSAGE
        | EventMessageType.OTHER_MESSAGE
    )
    async def provider_command_dispatch(self, event: AstrMessageEvent):
        """分发内容源查询指令（如 /油价、/调价窗口）"""
        async for result in self._impl_provider_command_dispatch(event):
            yield result

    @filter.command("推送中心")
    async def hub_center_cmd(self, event: AstrMessageEvent):
        """查看推送中心内容源状态与可用指令"""
        async for result in self._impl_hub_center_cmd(event):
            yield result

    @filter.command("订阅")
    async def subscribe_cmd(self, event: AstrMessageEvent):
        """订阅推送内容（支持向导与快捷参数）"""
        await self._impl_subscribe_cmd(event)

    @filter.command("我的订阅")
    async def my_subscriptions_cmd(self, event: AstrMessageEvent):
        """查看本会话的订阅项"""
        async for result in self._impl_my_subscriptions_cmd(event):
            yield result

    @filter.command("修改订阅")
    async def modify_subscription_cmd(self, event: AstrMessageEvent):
        """修改已有订阅项的参数或推送频率 / 时间"""
        await self._impl_modify_subscription_cmd(event)

    @filter.command("退订")
    async def unsubscribe_cmd(self, event: AstrMessageEvent):
        """退订本会话的推送内容"""
        await self._impl_unsubscribe_cmd(event)

    @filter.command("立即推送")
    async def instant_push_cmd(self, event: AstrMessageEvent):
        """立即向当前会话推送一条指定内容源的消息"""
        await self._impl_instant_push_cmd(event)

    @_optional_button_action
    async def on_button_action(self, event: AstrMessageEvent):
        """处理推送消息与订阅向导的按钮回调"""
        await self._impl_on_button_action(event)
