"""astrbot.api.message_components 桩：Plain / Image / Button / ActionRow / ButtonInteraction。

Button / ActionRow / ButtonInteraction 字段与 AstrBot v4.29.4 真实组件保持一致
（不引入 pydantic，仅做同等约束校验）。
"""

import json
import time
from enum import Enum


class Plain:
    def __init__(self, text=""):
        self.text = text

    def toDict(self):
        return {"type": "text", "data": {"text": self.text}}


class Image:
    def __init__(self, path="", **_):
        self.path = path

    @classmethod
    def fromFileSystem(cls, path, **_):
        return cls(path)

    def toDict(self):
        return {"type": "image", "data": {"file": self.path}}


class Button:
    """可移植交互按钮（对应 astrbot/core/message/components.py::Button）。"""

    class Style(str, Enum):
        DEFAULT = "default"
        PRIMARY = "primary"
        SUCCESS = "success"
        DANGER = "danger"

    class CallbackAction:
        type = "callback"

        def __init__(self, data=None, **values):
            self.data = data
            try:
                json.dumps(self.data, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError("Button callback data must be JSON-compatible.") from exc

    class UrlAction:
        type = "url"

        def __init__(self, url=""):
            if not isinstance(url, str) or not url:
                raise ValueError("url 不能为空")
            self.url = url

    def __init__(self, id="", label="", action=None, style=None, **values):
        if not isinstance(id, str) or not id:
            raise ValueError("Button id 不能为空")
        if not isinstance(label, str) or not label:
            raise ValueError("Button label 不能为空")
        if not isinstance(action, (Button.CallbackAction, Button.UrlAction)):
            raise ValueError("Button action 必须是 CallbackAction 或 UrlAction")
        self.id = id
        self.label = label
        self.action = action
        self.style = style or Button.Style.DEFAULT

    def toDict(self):
        action = {"type": self.action.type}
        if isinstance(self.action, Button.CallbackAction):
            if self.action.data is not None:
                action["data"] = self.action.data
        else:
            action["url"] = self.action.url
        style = self.style.value if isinstance(self.style, Enum) else str(self.style)
        return {
            "type": "button",
            "data": {
                "id": self.id,
                "label": self.label,
                "action": action,
                "style": style,
            },
        }


class ActionRow:
    """一组同排按钮（对应 components.py::ActionRow）。"""

    def __init__(self, buttons=None, fallback_text=None, action_timeout=None, **values):
        buttons = list(buttons or [])
        for button in buttons:
            if not isinstance(button, Button):
                raise ValueError("ActionRow.buttons 必须全部是 Button")
        if action_timeout is not None:
            if (
                isinstance(action_timeout, bool)
                or not isinstance(action_timeout, (int, float))
                or action_timeout <= 0
            ):
                raise ValueError("action_timeout 必须为正数")
        self.buttons = buttons
        self.fallback_text = fallback_text
        self.action_timeout = action_timeout
        self._action_expires_at = None

    @property
    def action_expires_at(self):
        if self.action_timeout is not None and self._action_expires_at is None:
            self._action_expires_at = time.time() + self.action_timeout
        return self._action_expires_at

    def toDict(self):
        data = {"buttons": [button.toDict()["data"] for button in self.buttons]}
        if self.fallback_text is not None:
            data["fallback_text"] = self.fallback_text
        if self.action_timeout is not None:
            data["action_timeout"] = self.action_timeout
        return {"type": "actionrow", "data": data}


class ButtonInteraction:
    """按钮点击回传事件（对应 components.py::ButtonInteraction）。"""

    def __init__(
        self,
        action_id="",
        data=None,
        interaction_id="",
        source_message_id=None,
        callback_data=None,
    ):
        self.action_id = action_id
        self.data = data
        self.interaction_id = interaction_id
        self.source_message_id = source_message_id
        self.callback_data = callback_data
