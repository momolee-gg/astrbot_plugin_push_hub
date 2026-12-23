"""流程渲染器：同一份 Step → ButtonRenderer（按钮行）/ TextRenderer（编号文本菜单）。

Step 字段约定：key / prompt / kind / options([{label, value}]) / default / meta。
kind 取值：select / multiselect / bool / frequency / weekdays / time / text / confirm / action。
options 非空即「菜单型步骤」；confirm 与无选项的 text 步骤由各自渲染器单独处理。
"""

from __future__ import annotations

import json
from typing import Any

from .models import Step, same_value


def allow_back(step: Step) -> bool:
    """是否允许在步骤提示中展示 / 生成「上一步」控制（meta.back / meta.allow_back）。"""
    meta = step.meta if isinstance(step.meta, dict) else {}
    if meta.get("back") is False:
        return False
    return bool(meta.get("allow_back", True))


def _option_label(option: Any) -> str:
    if isinstance(option, dict):
        label = option.get("label")
        if label is None or label == "":
            label = option.get("value", "")
        return str(label)
    return str(option)


def _option_value(option: Any) -> Any:
    if isinstance(option, dict):
        return option.get("value")
    return option


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return str(value)
    return value


def _selected_values(pending: Any, selected: Any) -> list[Any]:
    values: list[Any] = []
    for source in (selected, pending):
        if source is None:
            continue
        if isinstance(source, (list, tuple, set)):
            values.extend(source)
        else:
            values.append(source)
    return values


class ButtonBuilder:
    """按钮行构造器：统一选项行、✅ 前缀、控制行与递增 id（b1、b2…）。"""

    def __init__(self, key: str) -> None:
        self.key = key
        self._seq = 0

    def next_id(self) -> str:
        self._seq += 1
        return f"b{self._seq}"

    def option_buttons(
        self, options: list[Any], selected: list[Any], *, per_row: int = 2
    ) -> list[list[dict]]:
        buttons: list[dict] = []
        for option in options:
            label = _option_label(option)
            value = _option_value(option)
            style = "default"
            if selected and any(same_value(value, item) for item in selected):
                if not label.startswith("✅"):
                    label = "✅ " + label
                style = "success"
            buttons.append(
                {
                    "id": self.next_id(),
                    "label": label,
                    "data": {"s": self.key, "v": _json_safe(value)},
                    "style": style,
                }
            )
        return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]

    def control_buttons(self, controls: list[tuple[str, str, str]]) -> list[dict]:
        return [
            {
                "id": self.next_id(),
                "label": label,
                "data": {"s": self.key, "c": code},
                "style": style,
            }
            for label, code, style in controls
        ]

    def control_rows(
        self, controls: list[tuple[str, str, str]], *, per_row: int = 3
    ) -> list[list[dict]]:
        buttons = self.control_buttons(controls)
        return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]


class TextRenderer:
    """编号文本菜单渲染器（文本模式 / 按钮降级兜底）。"""

    def __init__(self, page_size: int = 12) -> None:
        self.page_size = max(1, int(page_size))

    def render(self, step: Step, show_all: bool = False, page: int = 1) -> str:
        lines: list[str] = [str(step.prompt or "")]
        options = list(step.options or [])
        if options:
            total_pages = (len(options) + self.page_size - 1) // self.page_size
            if show_all:
                start = 0
                visible = options
                current_page = 1
                total_pages = 1
            else:
                try:
                    current_page = int(page)
                except (TypeError, ValueError):
                    current_page = 1
                current_page = max(1, min(current_page, total_pages))
                start = (current_page - 1) * self.page_size
                visible = options[start : start + self.page_size]
            for offset, option in enumerate(visible):
                lines.append(f"{start + offset + 1}. {_option_label(option)}")
            if not show_all and total_pages > 1:
                if current_page < total_pages:
                    lines.append(f"…（第 {current_page}/{total_pages} 页，回复 更多 翻页）")
                else:
                    lines.append(f"…（第 {current_page}/{total_pages} 页，已是最后一页）")
            if step.kind == "multiselect":
                lines.append("可多选，可回复序号（如 1,3）")
        if (
            step.kind in ("text", "time")
            and step.default is not None
            and str(step.default) != ""
        ):
            lines.append(f"默认：{step.default}（回复 默认 使用）")
        if step.kind != "confirm":
            controls = ["回复 退出 取消流程"]
            if allow_back(step):
                controls.append("返回 上一步")
            if step.default is not None:
                controls.append("默认 使用默认值")
            lines.append("｜".join(controls))
        return "\n".join(lines)


class ButtonRenderer:
    """按钮渲染器：输出按钮行 [[{id, label, data, style}, ...], ...]。

    data 约定：选项按钮 {"s": step.key, "v": value}；
    控制按钮 {"s": step.key, "c": 控制码}。实际使用的控制码：
      - 确认步骤：confirm / back / quit；
      - 多选步骤：ok / clear / all / default / back / quit；
      - 其他步骤：default / back / quit；
    分组渲染（flow._render_grouped_buttons）额外使用 back_group 控制码。
    pending / selected 传入时，命中选项的 label 加 ✅ 前缀并设置 success 样式。
    """

    def render(
        self,
        step: Step,
        pending: list[Any] | None = None,
        selected: list[Any] | None = None,
    ) -> list[list[dict]]:
        key = step.key
        builder = ButtonBuilder(key)
        if step.kind == "confirm":
            return [
                [
                    {
                        "id": builder.next_id(),
                        "label": "✅ 确认",
                        "data": {"s": key, "c": "confirm"},
                        "style": "success",
                    },
                    {
                        "id": builder.next_id(),
                        "label": "✏️ 修改",
                        "data": {"s": key, "c": "back"},
                        "style": "default",
                    },
                    {
                        "id": builder.next_id(),
                        "label": "✖️ 取消",
                        "data": {"s": key, "c": "quit"},
                        "style": "danger",
                    },
                ]
            ]
        options = list(step.options or [])
        if not options:
            return []
        chosen = _selected_values(pending, selected)
        per_row = 4 if step.kind == "weekdays" else 2
        rows: list[list[dict]] = builder.option_buttons(options, chosen, per_row=per_row)

        can_back = allow_back(step)
        controls: list[tuple[str, str, str]] = []
        if step.kind == "multiselect":
            controls.append(("✅ 完成", "ok", "success"))
            controls.append(("🧹 清空", "clear", "default"))
            controls.append(("全选", "all", "default"))
            if step.default is not None:
                controls.append(("默认", "default", "default"))
            if can_back:
                controls.append(("上一步", "back", "default"))
            controls.append(("取消", "quit", "danger"))
            rows.extend(builder.control_rows(controls, per_row=3))
        else:
            if step.default is not None:
                controls.append(("默认", "default", "default"))
            if can_back:
                controls.append(("上一步", "back", "default"))
            controls.append(("取消", "quit", "danger"))
            rows.extend(builder.control_rows(controls))
        return rows
