"""内置测试订阅源（id=demo）：输出测试消息，用于验证订阅向导、按钮交互、定时与即时推送全流程。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..hub.models import Capabilities, ConfigField, ParamSpec
from ..hub.provider import BuildContext, CommandSpec, Content, Event, Health, Schedule

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_FREQUENCIES = ("daily", "weekly", "event", "off")
_WEEKDAY_NAMES = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}
_DEFAULT_GREETING = "【测试消息】"
_DETAIL_NOTE = "说明：用于验证订阅向导、按钮交互、定时/即时推送与频率时间展示。"
_BUTTON_ROWS = [
    [
        {
            "id": "demo_resend",
            "label": "🔄 再发一条",
            "data": {"a": "test_resend", "p": "demo"},
            "style": "primary",
        },
        {
            "id": "demo_ack",
            "label": "✅ 已收到",
            "data": {"a": "test_ack", "p": "demo"},
            "style": "success",
        },
    ]
]


class TestSourceProvider:
    """内置测试订阅源：按配置产出一条含频率 / 时间 / 交互按钮的测试消息。"""

    id = "demo"
    name = "测试订阅源"
    description = (
        "内置测试订阅源：输出测试消息（含推送频率、推送时间与交互按钮），"
        "用于验证订阅向导、按钮交互、定时与即时推送全流程"
    )
    capabilities = Capabilities(
        text=True, image=False, gen_prompt=False, instant_query=False, event_trigger=False
    )
    params = [
        ParamSpec(
            name="topics",
            label="主题",
            type="multiselect",
            options=["公告", "活动", "日报"],
            default=["公告", "日报"],
            required=True,
            hint="可多选",
        ),
        ParamSpec(
            name="detail",
            label="包含详情",
            type="bool",
            default=True,
            required=False,
            hint="y/n",
        ),
    ]
    default_schedule = Schedule(frequency="daily", time_hhmm="09:00")
    events: list[str] = []
    config_fields = [
        ConfigField(
            name="enable",
            label="启用内容源",
            type="bool",
            default=True,
            section="基础",
            hint="停用后不出现在订阅菜单，已有订阅保留但调度跳过",
        ),
        ConfigField(
            name="greeting",
            label="测试消息开头",
            type="string",
            default=_DEFAULT_GREETING,
            section="输出",
            hint="测试消息的前缀文案",
        ),
        ConfigField(
            name="mode",
            label="内容模式",
            type="select",
            default="简版",
            options=["简版", "详细"],
            section="输出",
            hint="选择测试消息的输出模式",
        ),
        ConfigField(
            name="include_buttons",
            label="消息附带交互按钮",
            type="bool",
            default=True,
            section="交互",
            hint="开启后推送的测试消息底部附「再发一条 / 已收到」按钮（仅按钮白名单平台生效）",
        ),
        ConfigField(
            name="default_frequency",
            label="默认推送频率",
            type="select",
            default="daily",
            options=[
                {"label": "每天", "value": "daily"},
                {"label": "每周", "value": "weekly"},
                {"label": "仅事件触发", "value": "event"},
                {"label": "暂停", "value": "off"},
            ],
            section="默认参数",
            hint="仅作为订阅向导的默认建议值",
        ),
        ConfigField(
            name="default_time",
            label="默认推送时间",
            type="string",
            default="09:00",
            section="默认参数",
            hint="HH:MM，仅作为订阅向导的默认建议值",
        ),
        ConfigField(
            name="token",
            label="测试凭据",
            type="string",
            default="",
            secret=True,
            section="数据源",
            hint="仅演示 secret 掩码与留空保留逻辑，接入真实内容源时替换为实际凭据",
        ),
    ]

    def __init__(self, context: Any = None) -> None:
        self.context = context

    @staticmethod
    def _topics(ctx: BuildContext) -> list[str]:
        raw_topics = ctx.params.get("topics") or []
        if isinstance(raw_topics, str):
            return [raw_topics]
        return [str(t) for t in raw_topics]

    @staticmethod
    def _frequency_text(frequency: str, weekdays: list[int]) -> str:
        if frequency == "daily":
            return "每天"
        if frequency == "weekly":
            names = [_WEEKDAY_NAMES[d] for d in weekdays if d in _WEEKDAY_NAMES]
            return "每周" + (f"（{'、'.join(names)}）" if names else "")
        if frequency == "event":
            return "仅事件触发"
        if frequency == "off":
            return "暂停"
        return str(frequency or "")

    async def build(self, ctx: BuildContext) -> Content:
        config = ctx.config if isinstance(ctx.config, dict) else {}
        greeting = str(config.get("greeting") or _DEFAULT_GREETING)
        mode = str(config.get("mode") or "简版")
        include_buttons = config.get("include_buttons", True)
        if isinstance(include_buttons, str):
            include_buttons = include_buttons.strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        else:
            include_buttons = bool(include_buttons)

        topics = self._topics(ctx)
        detail = bool(ctx.params.get("detail", True))
        frequency_text = self._frequency_text(ctx.frequency, list(ctx.weekdays or []))
        lines = [
            f"{greeting}{ctx.date}",
            "🔔 这是一条来自「测试订阅源」的测试消息",
            f"主题：{'、'.join(topics) or '未选择'} ｜ 详情：{'是' if detail else '否'}",
            f"推送频率：{frequency_text}",
            f"推送时间：{ctx.time_hhmm}",
        ]
        if mode == "详细":
            lines.append(_DETAIL_NOTE)
        lines.append(f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        text = "\n".join(lines)
        key = f"demo:{','.join(topics)}:{1 if detail else 0}:{ctx.date}:regular"
        meta: dict[str, Any] = {"form": "text_only"}
        if include_buttons:
            meta["buttons"] = [[dict(button) for button in row] for row in _BUTTON_ROWS]
        return Content(
            provider_id=self.id,
            content_key=key,
            date=ctx.date,
            text=text,
            meta=meta,
        )

    def render_text(self, content: Content, ctx: Any = None) -> str:
        return content.text

    def render_image(self, content: Content, ctx: Any = None) -> str | None:
        return None

    def build_prompt(self, content: Content, ctx: Any = None) -> str | None:
        return None

    async def poll_events(self, ctx: Any = None) -> list[Event]:
        return []

    def commands(self) -> list[CommandSpec]:
        return []

    def health(self) -> Health:
        return Health(ready=True, detail="")

    def validate_config(self, values: dict) -> tuple[dict, list[str]]:
        raw = values if isinstance(values, dict) else {}
        errors: list[str] = []
        clean: dict = {}
        clean["enable"] = bool(raw.get("enable", True))
        greeting = str(raw.get("greeting", "") or "").strip()
        clean["greeting"] = greeting or _DEFAULT_GREETING
        mode = str(raw.get("mode", "简版") or "").strip()
        if mode not in ("简版", "详细"):
            errors.append("内容模式：可选值为 简版 / 详细")
            mode = "简版"
        clean["mode"] = mode
        clean["include_buttons"] = bool(raw.get("include_buttons", True))
        frequency = str(raw.get("default_frequency", "daily") or "").strip()
        if frequency not in _FREQUENCIES:
            errors.append("默认推送频率：可选值为 daily / weekly / event / off")
            frequency = "daily"
        clean["default_frequency"] = frequency
        raw_time = str(raw.get("default_time", "09:00") or "").strip()
        matched = _TIME_RE.match(raw_time)
        if matched:
            clean["default_time"] = f"{int(matched.group(1)):02d}:{matched.group(2)}"
        else:
            errors.append("默认推送时间：格式应为 HH:MM（00:00-23:59）")
            clean["default_time"] = "09:00"
        clean["token"] = str(raw.get("token", "") or "")
        return clean, errors
