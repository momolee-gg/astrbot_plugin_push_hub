"""astrbot.api.util 桩：SessionFilter / SessionController / session_waiter。

与 AstrBot v4.30+ `astrbot/api/util.py` 导出的会话控制 API 对齐；
行为按 astrbot/core/utils/session_waiter.py 简化实现，供离线单测使用。
"""

import abc
import asyncio
import copy
import functools
import time

USER_SESSIONS = {}
FILTERS = []


class SessionController:
    """控制一个会话是否已经结束。"""

    def __init__(self):
        self.future = asyncio.Future()
        self.current_event = None
        self.ts = None
        self.timeout = None
        self.history_chains = []

    def stop(self, error=None):
        if not self.future.done():
            if error:
                self.future.set_exception(error)
            else:
                self.future.set_result(None)

    def keep(self, timeout=0, reset_timeout=False):
        new_ts = time.time()
        if reset_timeout:
            if timeout <= 0:
                self.stop()
                return
        else:
            assert self.timeout is not None
            assert self.ts is not None
            left_timeout = self.timeout - (new_ts - self.ts)
            timeout = left_timeout + timeout
            if timeout <= 0:
                self.stop()
                return
        if self.current_event and not self.current_event.is_set():
            self.current_event.set()
        new_event = asyncio.Event()
        self.ts = new_ts
        self.current_event = new_event
        self.timeout = timeout
        asyncio.create_task(self._holding(new_event, timeout))

    async def _holding(self, event, timeout):
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            if not self.future.done():
                self.future.set_exception(TimeoutError("等待超时"))
        except asyncio.CancelledError:
            pass

    def get_history_chains(self):
        return self.history_chains


class SessionFilter:
    """如何界定一个会话。"""

    @abc.abstractmethod
    def filter(self, event):
        """根据事件返回一个会话标识符。"""


class DefaultSessionFilter(SessionFilter):
    def filter(self, event):
        return event.unified_msg_origin


class SessionWaiter:
    def __init__(self, session_filter, session_id, record_history_chains):
        self.session_id = session_id
        self.session_filter = session_filter
        self.handler = None
        self.session_controller = SessionController()
        self.record_history_chains = record_history_chains
        self._lock = asyncio.Lock()

    async def register_wait(self, handler, timeout=30):
        self.handler = handler
        USER_SESSIONS[self.session_id] = self
        self.session_controller.keep(timeout, reset_timeout=True)
        try:
            return await self.session_controller.future
        finally:
            self._cleanup()

    def _cleanup(self, error=None):
        USER_SESSIONS.pop(self.session_id, None)
        try:
            FILTERS.remove(self.session_filter)
        except ValueError:
            pass
        self.session_controller.stop(error)

    @classmethod
    async def trigger(cls, session_id, event):
        session = USER_SESSIONS.get(session_id)
        if not session or session.session_controller.future.done():
            return
        async with session._lock:
            if not session.session_controller.future.done():
                if session.record_history_chains:
                    session.session_controller.history_chains.append(
                        [copy.deepcopy(comp) for comp in event.get_messages()]
                    )
                try:
                    assert session.handler is not None
                    await session.handler(session.session_controller, event)
                except Exception as exc:
                    session.session_controller.stop(exc)


def session_waiter(timeout=30, record_history_chains=False):
    """装饰器：将函数注册为 SessionWaiter 处理函数并等待外部输入触发。"""

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(event, session_filter=None, *args, **kwargs):
            if not session_filter:
                session_filter = DefaultSessionFilter()
            if not isinstance(session_filter, SessionFilter):
                raise ValueError("session_filter 必须是 SessionFilter")
            session_id = session_filter.filter(event)
            FILTERS.append(session_filter)
            waiter = SessionWaiter(session_filter, session_id, record_history_chains)
            return await waiter.register_wait(func, timeout)

        return wrapper

    return decorator
