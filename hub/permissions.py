"""权限判定：群管 / 个人 / 群成员 + 黑名单 + 订阅项上限 + 查询授权门控。

角色只保留会话内身份（架构设计 §7.2，已取消插件超级管理员 / AstrBot 管理员角色）：
  群管理员    群会话中经平台探测确认的群主 / 群管理员；管理本群订阅
  个人用户    私聊会话本人；管理本人私聊订阅
  群内成员    group_member_subscribe=allow 时仅可订阅「仅自己可见」的订阅项

平台群管理判定不可用（探测器缺失 / 返回 None / 抛异常）时不设任何兜底身份：
群内订阅 / 管理操作直接拒绝并提示到私聊处理（group_probe_unavailable=True）；
群内普通成员查询门控不受影响，按订阅状态判定（群管豁免不生效）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from astrbot.api import logger

from .config import Prefs

ROLE_GROUP_ADMIN = "group_admin"
ROLE_MEMBER = "member"
ROLE_NONE = "none"


@dataclass(frozen=True)
class Actor:
    """操作者身份快照。"""

    umo: str
    sender_id: str = ""
    scope: str = "group"
    is_platform_group_admin: bool = False
    group_probe_unavailable: bool = False


@dataclass(frozen=True)
class PermissionDecision:
    allowed: bool
    role: str = ROLE_NONE
    reason: str = ""
    self_only: bool = False


class GroupAdminProbe(Protocol):
    """平台群管理判定接口；平台不支持或探测失败时返回 None。"""

    async def is_group_admin(self, event: Any) -> bool | None: ...


def scope_from_umo(umo: str) -> str:
    """由 UMO 粗略判断会话类型：含 :GroupMessage:（不区分大小写）视为群聊，其余视为私聊。"""
    return "group" if ":groupmessage:" in (umo or "").lower() else "private"


def resolve_role(actor: Actor) -> str:
    """仅按会话内身份判定角色：私聊本人 / 群管 / 群成员。"""
    if actor.scope == "private":
        return ROLE_MEMBER
    if actor.scope == "group":
        if actor.group_probe_unavailable:
            return ROLE_MEMBER
        return ROLE_GROUP_ADMIN if actor.is_platform_group_admin else ROLE_MEMBER
    return ROLE_NONE


def is_blocked(umo: str, prefs: Prefs) -> bool:
    return bool(umo) and umo in prefs.blocked_targets


def item_is_self_only_owned(actor: Actor | None, item: Any) -> bool:
    """订阅项是否为该操作者本人的 self_only 项（可见性 / 管理校验共用）。"""
    sender_id = str(getattr(actor, "sender_id", "") or "") if actor is not None else ""
    return (
        bool(sender_id)
        and getattr(item, "visibility", "") == "self_only"
        and getattr(item, "owner_sender_id", "") == sender_id
    )


def item_visible_to_actor(actor: Actor | None, subscription: Any, item: Any) -> bool:
    """订阅项可见性规则（列表 / 可操作项口径，行为与历史保持一致）。

    - 私聊订阅主体内全部项可见；
    - 群管可见全部项；
    - 群内其余成员可见群级项（visibility='group'）与本人的 self_only 项。
    """
    if getattr(subscription, "scope", "") == "private":
        return True
    if actor is not None and resolve_role(actor) == ROLE_GROUP_ADMIN:
        return True
    if getattr(item, "visibility", "group") == "group":
        return True
    return item_is_self_only_owned(actor, item)


def check_can_subscribe(actor: Actor, prefs: Prefs) -> PermissionDecision:
    """进入订阅流程前的权限预检。"""
    if is_blocked(actor.umo, prefs):
        return PermissionDecision(False, ROLE_NONE, "该会话已被加入黑名单，暂不可订阅")
    role = resolve_role(actor)
    if role == ROLE_NONE:
        return PermissionDecision(False, role, "无法识别会话类型")
    if actor.scope == "private":
        return PermissionDecision(True, ROLE_MEMBER)
    if actor.group_probe_unavailable:
        return PermissionDecision(
            False,
            ROLE_MEMBER,
            "当前平台无法识别群管理员，请到私聊订阅或处理订阅",
        )
    if role == ROLE_GROUP_ADMIN:
        return PermissionDecision(True, role)
    if prefs.group_member_subscribe == "allow":
        return PermissionDecision(True, ROLE_MEMBER, self_only=True)
    return PermissionDecision(
        False,
        ROLE_MEMBER,
        "仅群管理员可在群内订阅，个人请私聊机器人订阅",
    )


def check_manage_subscription(
    actor: Actor, subscription: Any, prefs: Prefs
) -> PermissionDecision:
    """修改 / 退订已有订阅的权限判定。"""
    if is_blocked(actor.umo, prefs):
        return PermissionDecision(False, ROLE_NONE, "该会话已被加入黑名单，暂不可操作")
    role = resolve_role(actor)
    sub_scope = getattr(subscription, "scope", "")
    sub_umo = getattr(subscription, "umo", None)
    if sub_scope == "private":
        if sub_umo and actor.umo == sub_umo:
            return PermissionDecision(True, ROLE_MEMBER)
        return PermissionDecision(False, ROLE_MEMBER, "只能管理本人的私聊订阅")
    if sub_scope == "group":
        if actor.group_probe_unavailable:
            return PermissionDecision(
                False,
                ROLE_MEMBER,
                "当前平台无法识别群管理员，请到私聊处理订阅",
            )
        if role == ROLE_GROUP_ADMIN:
            if sub_umo and actor.umo == sub_umo:
                return PermissionDecision(True, role)
            return PermissionDecision(False, ROLE_MEMBER, "只能管理本群订阅")
        return PermissionDecision(False, ROLE_MEMBER, "仅群管理员可管理本群订阅")
    return PermissionDecision(False, ROLE_NONE, "无法识别的订阅主体类型")


def check_manage_item(
    actor: Actor, subscription: Any, item: Any, prefs: Prefs
) -> PermissionDecision:
    """修改 / 退订单个订阅项的管理权限判定（含个人项 self_only 例外）。

    这是订阅项级管理权限的单一判定入口（flow 的 _can_manage_item 委托至此）。
    """
    if actor is None:
        return PermissionDecision(False, ROLE_NONE, "无法识别操作者")
    if is_blocked(actor.umo, prefs):
        return PermissionDecision(False, ROLE_NONE, "该会话已被加入黑名单，暂不可操作")
    if subscription is None:
        return PermissionDecision(False, ROLE_NONE, "订阅主体不存在")
    sub_umo = getattr(subscription, "umo", None) or getattr(subscription, "identity", "")
    if actor.scope == "private":
        if getattr(subscription, "scope", "") == "private" and sub_umo == actor.umo:
            return PermissionDecision(True, ROLE_MEMBER)
        return PermissionDecision(False, ROLE_MEMBER, "只能管理本人的私聊订阅")
    if getattr(subscription, "scope", "") != "group" or sub_umo != actor.umo:
        return PermissionDecision(False, ROLE_MEMBER, "只能管理本群订阅")
    if actor.group_probe_unavailable:
        return PermissionDecision(
            False,
            ROLE_MEMBER,
            "当前平台无法识别群管理员，请到私聊处理订阅",
        )
    if actor.is_platform_group_admin:
        return PermissionDecision(True, ROLE_GROUP_ADMIN)
    if prefs.group_member_subscribe == "allow" and item_is_self_only_owned(actor, item):
        return PermissionDecision(True, ROLE_MEMBER, self_only=True)
    if getattr(item, "visibility", "") == "self_only":
        return PermissionDecision(False, ROLE_MEMBER, "只能管理自己的个人订阅")
    return PermissionDecision(False, ROLE_MEMBER, "仅群管理员可管理本群订阅")


def check_query_allowed(
    actor: Actor,
    prefs: Prefs,
    *,
    provider_enabled: bool = True,
    requires_subscription: bool = True,
    group_subscribed: bool = False,
    self_subscribed: bool = False,
    private_subscribed: bool = False,
) -> PermissionDecision:
    """内容源查询类操作的授权门控（设计 §7.7）。

    判定顺序：黑名单 → 内容源全局停用 → 无需订阅授权 → 会话身份 / 订阅状态。
      - group_subscribed：本群存在 visibility='group' 的生效订阅项；
      - self_subscribed：本群存在 owner_sender_id 为当前发送人的 visibility='self_only' 生效订阅项；
      - private_subscribed：当前私聊存在本人生效订阅项。
    self_only 项仅解锁发送人本人查询，不计入群级门控。
    """
    if is_blocked(actor.umo, prefs):
        return PermissionDecision(
            False, ROLE_NONE, "该会话已被加入黑名单，暂不可使用该功能"
        )
    if not provider_enabled:
        return PermissionDecision(False, ROLE_NONE, "该内容源未启用，暂不可查询")
    role = resolve_role(actor)
    if role == ROLE_NONE:
        return PermissionDecision(False, role, "无法识别会话类型")
    if not requires_subscription:
        return PermissionDecision(True, role)
    if actor.scope == "group":
        if role == ROLE_GROUP_ADMIN:
            return PermissionDecision(True, role)
        if group_subscribed:
            return PermissionDecision(True, ROLE_MEMBER)
        if self_subscribed and actor.sender_id:
            return PermissionDecision(True, ROLE_MEMBER)
        return PermissionDecision(
            False, ROLE_MEMBER, "本群尚未订阅该内容，请联系群管理员订阅"
        )
    if private_subscribed:
        return PermissionDecision(True, ROLE_MEMBER)
    return PermissionDecision(False, ROLE_MEMBER, "尚未订阅该内容，请先私聊机器人订阅")


def check_item_limit(
    current_count: int, prefs: Prefs, *, delta: int = 1
) -> PermissionDecision:
    """订阅项上限校验（修改场景 delta=0，新增 delta=1）。"""
    limit = prefs.max_items_per_target
    if current_count + delta > limit:
        return PermissionDecision(
            False,
            ROLE_NONE,
            f"本会话订阅项已达上限（{limit} 项），请先退订不需要的项",
        )
    return PermissionDecision(True)


async def probe_group_admin(probe: GroupAdminProbe | None, event: Any) -> tuple[bool, bool]:
    """探测平台群管理身份 → (是否群管理员, 是否不可用)。"""
    if probe is None:
        return False, True
    try:
        result = await probe.is_group_admin(event)
    except Exception as exc:
        logger.warning(f"[推送中心][permissions] 平台群管理探测异常，按不可用处理: {exc}")
        return False, True
    if result is None:
        return False, True
    return bool(result), False


class PermissionGuard:
    """绑定配置与平台探测器的权限判定入口。

    生产主路径使用 actor_from_event 构造 Actor，再经 check_* 函数判定；
    role / can_subscribe / can_manage / can_query / check_item_limit 供调用方与测试
    查询判定结果（保留为公开接口，不删除）。
    """

    def __init__(self, prefs: Prefs, probe: GroupAdminProbe | None = None) -> None:
        self.prefs = prefs
        self.probe = probe

    def role(self, actor: Actor) -> str:
        return resolve_role(actor)

    def can_subscribe(self, actor: Actor) -> PermissionDecision:
        return check_can_subscribe(actor, self.prefs)

    def can_manage(self, actor: Actor, subscription: Any) -> PermissionDecision:
        return check_manage_subscription(actor, subscription, self.prefs)

    def can_query(
        self,
        actor: Actor,
        *,
        provider_enabled: bool = True,
        requires_subscription: bool = True,
        group_subscribed: bool = False,
        self_subscribed: bool = False,
        private_subscribed: bool = False,
    ) -> PermissionDecision:
        return check_query_allowed(
            actor,
            self.prefs,
            provider_enabled=provider_enabled,
            requires_subscription=requires_subscription,
            group_subscribed=group_subscribed,
            self_subscribed=self_subscribed,
            private_subscribed=private_subscribed,
        )

    def check_item_limit(self, current_count: int, *, delta: int = 1) -> PermissionDecision:
        return check_item_limit(current_count, self.prefs, delta=delta)

    async def actor_from_event(
        self, event: Any, *, scope: str | None = None
    ) -> tuple[Actor, bool]:
        """从会话事件构造 Actor，返回 (actor, 群管探测是否不可用)。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        sender_fn = getattr(event, "get_sender_id", None)
        sender_id = ""
        if callable(sender_fn):
            try:
                sender_id = str(sender_fn() or "")
            except Exception as exc:
                logger.debug(
                    f"[推送中心][permissions] 读取发送人 ID 失败，按空值处理: {exc}"
                )
                sender_id = ""
        resolved_scope = scope or scope_from_umo(umo)
        platform_admin = False
        unavailable = False
        if resolved_scope == "group":
            platform_admin, unavailable = await probe_group_admin(self.probe, event)
        actor = Actor(
            umo=umo,
            sender_id=sender_id,
            scope=resolved_scope,
            is_platform_group_admin=platform_admin,
            group_probe_unavailable=unavailable,
        )
        return actor, unavailable
