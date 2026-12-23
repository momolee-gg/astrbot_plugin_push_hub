"""配置读取与校验（Prefs）：hub.* 配置的唯一读写入口。

非法值一律回退默认值并记 warning 日志，不因配置问题阻止插件加载。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from astrbot.api import logger

DEFAULT_BUTTON_PLATFORMS = ["telegram", "lark", "dingtalk"]
UI_MODES = ("auto", "buttons", "text")
GROUP_MEMBER_MODES = ("off", "allow")

# 静默区间（HH:MM-HH:MM）与单点时刻（HH:MM）正则：settings.py / main.py 共用，避免重复定义
_QUIET_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)-([01]?\d|2[0-3]):([0-5]\d)$")
_TIME_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# 平台设置页字段元信息（settings/get 返回，前端按 schema 渲染；与 _conf_schema.json 默认值对齐；
# _conf_schema.json 的 hub 段标记 invisible，仅用于持久化与默认值对齐，不在插件卡片「配置」弹窗显示）
HUB_FIELDS: list[dict[str, Any]] = [
    {
        "name": "group_member_subscribe",
        "label": "群内个人订阅策略",
        "type": "select",
        "section": "权限与身份",
        "default": "off",
        "options": [
            {"label": "关闭（仅群管理员可订阅）", "value": "off"},
            {"label": "允许群成员订阅（仅自己可见）", "value": "allow"},
        ],
        "hint": "允许时群成员订阅项仅自己可见，投递私聊送达",
    },
    {
        "name": "max_items_per_target",
        "label": "每会话订阅项上限",
        "type": "int",
        "section": "订阅管控",
        "default": 10,
        "minimum": 1,
        "maximum": 100,
        "hint": "单个会话（订阅主体）最多可拥有的订阅项数量",
    },
    {
        "name": "blocked_targets",
        "label": "会话黑名单",
        "type": "list",
        "widget": "session_picker",
        "section": "订阅管控",
        "default": [],
        "hint": "从会话列表多选；命中会话不可订阅，已有订阅暂停",
    },
    {
        "name": "daily_delivery_limit",
        "label": "每日投递上限",
        "type": "int",
        "section": "订阅管控",
        "default": 20,
        "minimum": 0,
        "maximum": 10000,
        "hint": "同一会话每日最多投递条数，0 表示不限制",
    },
    {
        "name": "quiet_hours",
        "label": "静默时段",
        "type": "string",
        "section": "投递策略",
        "default": "23:00-07:00",
        "hint": "HH:MM-HH:MM（可跨零点），填 off 表示不启用",
    },
    {
        "name": "retry_max",
        "label": "投递失败最大重试次数",
        "type": "int",
        "section": "投递策略",
        "default": 3,
        "minimum": 0,
        "maximum": 10,
        "hint": "投递失败后自动重试的最大次数（0 表示不重试）",
    },
    {
        "name": "catch_up_minutes",
        "label": "补投窗口（分钟）",
        "type": "int",
        "section": "投递策略",
        "default": 120,
        "minimum": 0,
        "maximum": 1440,
        "hint": "错过订阅时刻后在该时间窗内补投（0 表示不补投）",
    },
    {
        "name": "window_force_enable",
        "label": "窗口期强制推送",
        "type": "bool",
        "section": "投递策略",
        "default": True,
        "hint": "开启后，内容源声明的强制触发日（如油价预测窗口期）即使不在订阅周几，也会在订阅项设定的时刻额外推送一次；关闭后只按订阅频率/周几推送",
    },
    {
        "name": "ui_mode",
        "label": "交互模式",
        "type": "select",
        "section": "交互流程",
        "default": "auto",
        "options": [
            {"label": "自动（按平台能力）", "value": "auto"},
            {"label": "优先按钮", "value": "buttons"},
            {"label": "强制文本", "value": "text"},
        ],
        "hint": "auto=平台在白名单且运行时探测通过时用按钮，否则文本编号菜单",
    },
    {
        "name": "button_platforms",
        "label": "允许按钮模式的平台白名单",
        "type": "list",
        "widget": "checkbox_group",
        "section": "交互流程",
        "default": ["telegram", "lark", "dingtalk"],
        "lower": True,
        "non_empty": True,
        "hint": "从已注册平台下拉勾选（不手填）；不在白名单的平台固定走文本模式",
    },
    {
        "name": "button_action_timeout",
        "label": "按钮过期时间（秒）",
        "type": "int",
        "section": "交互流程",
        "default": 120,
        "minimum": 10,
        "maximum": 3600,
    },
    {
        "name": "flow_step_timeout",
        "label": "单步超时（秒）",
        "type": "int",
        "section": "交互流程",
        "default": 60,
        "minimum": 5,
        "maximum": 600,
        "hint": "文本模式下每步等待有效输入的最长秒数",
    },
    {
        "name": "flow_max_seconds",
        "label": "流程最长时长（秒）",
        "type": "int",
        "section": "交互流程",
        "default": 300,
        "minimum": 30,
        "maximum": 3600,
        "hint": "整个流程从发起到结束的最长秒数",
    },
    {
        "name": "flow_max_invalid",
        "label": "单步连续非法输入上限",
        "type": "int",
        "section": "交互流程",
        "default": 3,
        "minimum": 1,
        "maximum": 10,
        "hint": "达到上限自动退出流程并提示重新开始",
    },
    {
        "name": "image_enable",
        "label": "启用公共生图",
        "type": "bool",
        "section": "生图",
        "default": True,
        "hint": "关闭后所有内容源海报统一降级为文字推送",
    },
    {
        "name": "image_service",
        "label": "生图服务标识",
        "type": "string",
        "section": "生图",
        "default": "",
        "hint": "留空使用默认平台生图服务；可填 provider/service_id 或 service_id",
    },
    {
        "name": "image_aspect_ratio",
        "label": "生图画幅比例",
        "type": "string",
        "section": "生图",
        "default": "3:4",
        "hint": "传给生图插件的比例，如 3:4 / 4:3 / 1:1 / 9:16",
    },
    {
        "name": "image_timeout",
        "label": "生图超时（秒）",
        "type": "int",
        "section": "生图",
        "default": 120,
        "minimum": 30,
        "maximum": 600,
        "hint": "单张图片生成的最长等待秒数（30-600）",
    },
    {
        "name": "retention_days",
        "label": "历史数据保留天数",
        "type": "int",
        "section": "数据保留",
        "default": 90,
        "minimum": 0,
        "maximum": 3650,
        "hint": "投递日志与审计日志超过该天数后自动清理；0 表示不清理",
    },
]
HUB_FIELD_NAMES = tuple(field_meta["name"] for field_meta in HUB_FIELDS)


def normalize_hhmm(value: Any) -> str | None:
    """把 HH:MM / H:MM 归一化为两位小时的 HH:MM；非法返回 None。"""
    if not isinstance(value, str):
        return None
    matched = _TIME_HHMM_RE.match(value.strip())
    if not matched:
        return None
    return f"{int(matched.group(1)):02d}:{matched.group(2)}"


def parse_quiet_range(value: Any) -> tuple[time, time] | None:
    """解析 HH:MM-HH:MM 区间；off / 空 / 非法返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.lower() == "off":
        return None
    matched = _QUIET_RE.match(text)
    if not matched:
        return None
    sh, sm, eh, em = (int(group) for group in matched.groups())
    return time(sh, sm), time(eh, em)


def _coerce_time(value: Any) -> time | None:
    if isinstance(value, datetime):
        return value.time().replace(tzinfo=None)
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        text = normalize_hhmm(value)
        if text is None:
            return None
        hour, minute = text.split(":", 1)
        return time(int(hour), int(minute))
    return None


def in_quiet_hours(quiet_value: Any, current_time: time | datetime | str) -> bool:
    """静默时段判定（左闭右开）。

    - start < end：当日区间 [start, end)；
    - start > end：跨日区间 [start, 24:00) ∪ [00:00, end)，如 23:00-07:00；
    - start == end：视为未配置有效窗口，返回 False（不静默）；
    - off / 空 / 非法格式或非法时间：返回 False。
    """
    bounds = parse_quiet_range(quiet_value)
    if bounds is None:
        return False
    current = _coerce_time(current_time)
    if current is None:
        return False
    start, end = bounds
    if start == end:
        return False
    if start < end:
        return start <= current < end
    return current >= start or current < end


def quiet_interval_end(quiet_value: Any, current_time: datetime) -> datetime | None:
    """返回 current_time 所在静默区间的结束时刻；不在静默内返回 None。

    口径与 in_quiet_hours 一致：左闭右开、跨日区间结束时刻在次日；
    start == end / off / 空 / 非法配置均返回 None。
    """
    if not isinstance(current_time, datetime):
        return None
    if not in_quiet_hours(quiet_value, current_time):
        return None
    bounds = parse_quiet_range(quiet_value)
    if bounds is None:
        return None
    start, end = bounds
    if start == end:
        return None
    current = current_time.time().replace(tzinfo=None)
    if start < end or current < end:
        return datetime.combine(current_time.date(), end)
    return datetime.combine(current_time.date() + timedelta(days=1), end)


def _warn(key: str, raw: Any, fallback: Any) -> None:
    logger.warning(
        f"[推送中心][config] 配置项 hub.{key} 非法（{raw!r}），已回退默认值 {fallback!r}"
    )


def _read_list(
    hub: dict,
    key: str,
    default: list[str],
    *,
    lower: bool = False,
    require_non_empty: bool = False,
) -> list[str]:
    raw = hub.get(key, default)
    if not isinstance(raw, list):
        _warn(key, raw, default)
        return list(default)
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            _warn(key, raw, default)
            return list(default)
        text = item.strip()
        if not text:
            continue
        out.append(text.lower() if lower else text)
    if require_non_empty and not out:
        _warn(key, raw, default)
        return list(default)
    return list(dict.fromkeys(out))


def _read_int(
    hub: dict,
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw = hub.get(key, default)
    ok = isinstance(raw, int) and not isinstance(raw, bool)
    if ok and minimum is not None and raw < minimum:
        ok = False
    if ok and maximum is not None and raw > maximum:
        ok = False
    if not ok:
        _warn(key, raw, default)
        return default
    return raw


def _read_bool(hub: dict, key: str, default: bool) -> bool:
    raw = hub.get(key, default)
    if isinstance(raw, bool):
        return raw
    _warn(key, raw, default)
    return default


def _read_text(hub: dict, key: str, default: str) -> str:
    raw = hub.get(key, default)
    if isinstance(raw, str):
        value = raw.strip()
        if value or default == "":
            return value
    _warn(key, raw, default)
    return default


def _read_choice(hub: dict, key: str, default: str, choices: tuple[str, ...]) -> str:
    raw = hub.get(key, default)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in choices:
            return value
    _warn(key, raw, default)
    return default


def _read_quiet_hours(hub: dict, default: str) -> str:
    raw = hub.get("quiet_hours", default)
    if isinstance(raw, str):
        value = raw.strip()
        if value.lower() == "off":
            return "off"
        if _QUIET_RE.match(value):
            return value
    _warn("quiet_hours", raw, default)
    return default


@dataclass
class Prefs:
    """hub.* 配置（已完成校验）；所有字段都有合法默认值。"""

    blocked_targets: list[str] = field(default_factory=list)
    quiet_hours: str = "23:00-07:00"
    max_items_per_target: int = 10
    daily_delivery_limit: int = 20
    group_member_subscribe: str = "off"
    retry_max: int = 3
    catch_up_minutes: int = 120
    window_force_enable: bool = True
    flow_step_timeout: int = 60
    flow_max_seconds: int = 300
    flow_max_invalid: int = 3
    ui_mode: str = "auto"
    button_action_timeout: int = 120
    button_platforms: list[str] = field(
        default_factory=lambda: list(DEFAULT_BUTTON_PLATFORMS)
    )
    image_enable: bool = True
    image_service: str = ""
    image_aspect_ratio: str = "3:4"
    image_timeout: int = 120
    retention_days: int = 90

    def __init__(self, config: Any = None) -> None:
        hub: Any = None
        if isinstance(config, dict):
            hub = config.get("hub")
        if not isinstance(hub, dict):
            if config is not None:
                logger.warning("[推送中心][config] 缺少 hub 配置段，全部使用默认值")
            hub = {}

        self.blocked_targets = _read_list(hub, "blocked_targets", [])
        self.quiet_hours = _read_quiet_hours(hub, "23:00-07:00")
        self.max_items_per_target = _read_int(
            hub, "max_items_per_target", 10, minimum=1, maximum=100
        )
        self.daily_delivery_limit = _read_int(
            hub, "daily_delivery_limit", 20, minimum=0, maximum=10000
        )
        self.group_member_subscribe = _read_choice(
            hub, "group_member_subscribe", "off", GROUP_MEMBER_MODES
        )
        self.retry_max = _read_int(hub, "retry_max", 3, minimum=0, maximum=10)
        self.catch_up_minutes = _read_int(
            hub, "catch_up_minutes", 120, minimum=0, maximum=1440
        )
        self.window_force_enable = _read_bool(hub, "window_force_enable", True)
        step_timeout = _read_int(hub, "flow_step_timeout", 60, minimum=5, maximum=600)
        max_seconds = _read_int(hub, "flow_max_seconds", 300, minimum=30, maximum=3600)
        if max_seconds < step_timeout:
            logger.warning(
                f"[推送中心][config] hub.flow_max_seconds({max_seconds}) 小于 "
                f"hub.flow_step_timeout({step_timeout})，已调整"
            )
            max_seconds = max(300, step_timeout)
        self.flow_step_timeout = step_timeout
        self.flow_max_seconds = max_seconds
        self.flow_max_invalid = _read_int(hub, "flow_max_invalid", 3, minimum=1, maximum=10)
        self.ui_mode = _read_choice(hub, "ui_mode", "auto", UI_MODES)
        self.button_action_timeout = _read_int(
            hub, "button_action_timeout", 120, minimum=10, maximum=3600
        )
        self.button_platforms = _read_list(
            hub,
            "button_platforms",
            DEFAULT_BUTTON_PLATFORMS,
            lower=True,
            require_non_empty=True,
        )
        self.image_enable = _read_bool(hub, "image_enable", True)
        self.image_service = _read_text(hub, "image_service", "")
        self.image_aspect_ratio = _read_text(hub, "image_aspect_ratio", "3:4")
        self.image_timeout = _read_int(hub, "image_timeout", 120, minimum=30, maximum=600)
        self.retention_days = _read_int(hub, "retention_days", 90, minimum=0, maximum=3650)
        self._config = config

    def hub_values(self) -> dict[str, Any]:
        """当前 hub.* 配置（与 HUB_FIELDS 名称一致）。"""
        return {name: getattr(self, name) for name in HUB_FIELD_NAMES}

    def image_settings(self) -> dict[str, Any]:
        """公共生图设置（Renderer 构造 / 热更新用）。"""
        return {
            "enable": bool(self.image_enable),
            "service": self.image_service,
            "aspect_ratio": self.image_aspect_ratio,
            "timeout": self.image_timeout,
        }

    def is_quiet(self, current_time: time | datetime | str) -> bool:
        """当前时间是否落在 quiet_hours 静默区间内。"""
        return in_quiet_hours(self.quiet_hours, current_time)

    def provider_section(self, provider_id: str) -> dict[str, Any]:
        """读取 providers.<id>.* 原始配置段（深拷贝一层，缺失返回空 dict）。"""
        config = getattr(self, "_config", None)
        providers = config.get("providers") if isinstance(config, dict) else None
        section = providers.get(provider_id) if isinstance(providers, dict) else None
        return dict(section) if isinstance(section, dict) else {}
