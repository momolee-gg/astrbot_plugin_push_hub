"""astrbot.api.event.filter 桩：事件 / 权限 / 按钮过滤器装饰器与类型枚举。"""

from enum import IntFlag


class EventMessageType(IntFlag):
    GROUP_MESSAGE = 1
    PRIVATE_MESSAGE = 2
    OTHER_MESSAGE = 4


class PermissionType:
    ADMIN = "admin"
    MEMBER = "member"


def command(*args, **kwargs):
    def deco(fn):
        return fn

    return deco


def button_action(action_id=None):
    """对应 AstrBot v4.29.4+ 的 filter.button_action() 装饰器。"""

    def deco(fn):
        fn._button_action_id = action_id
        return fn

    return deco


def llm_tool(*args, **kwargs):
    def deco(fn):
        return fn

    return deco


def event_message_type(*args, **kwargs):
    def deco(fn):
        return fn

    return deco


def permission_type(*args, **kwargs):
    def deco(fn):
        return fn

    return deco
