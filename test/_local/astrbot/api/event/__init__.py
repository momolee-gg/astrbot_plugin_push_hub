"""astrbot.api.event 桩：事件类 / filter 子模块 / MessageChain。"""

from astrbot.api.message_components import Plain

from . import filter
from .filter import EventMessageType, PermissionType

__all__ = [
    "AstrMessageEvent",
    "MessageChain",
    "filter",
    "EventMessageType",
    "PermissionType",
]


class MessageChain:
    """消息链结果桩：测试用 get_plain_text() 读取纯文本。"""

    def __init__(self, chain=None):
        self.chain = list(chain or [])

    def get_plain_text(self):
        return "".join(getattr(comp, "text", "") for comp in self.chain)


class AstrMessageEvent:
    """会话事件桩：覆盖本插件使用到的字段与方法。"""

    def __init__(
        self,
        text="",
        umo="",
        sender_id="",
        group_id=None,
        is_admin_flag=False,
        platform="",
    ):
        self.message_str = text
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._group_id = group_id
        self._is_admin = is_admin_flag
        self._platform = platform
        self._interaction = None
        self._stopped = False
        self.sent = []

    def plain_result(self, text):
        return MessageChain([Plain(text)])

    def chain_result(self, chain):
        return MessageChain(list(chain or []))

    def get_sender_id(self):
        return self._sender_id

    def get_group_id(self):
        return self._group_id

    def get_platform_name(self):
        return self._platform

    def is_admin(self):
        return bool(self._is_admin)

    def get_button_interaction(self):
        return self._interaction

    def set_button_interaction(self, interaction):
        self._interaction = interaction

    def get_messages(self):
        return []

    async def send(self, message):
        self.sent.append(message)

    def stop_event(self):
        self._stopped = True

    def is_stopped(self):
        return self._stopped
