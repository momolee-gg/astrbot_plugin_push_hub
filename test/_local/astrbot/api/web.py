"""astrbot.api.web 桩：json / error 响应与 request。"""

import json as _json


class Resp:
    def __init__(self, body: bytes, status_code: int = 200):
        self.body = body
        self.status_code = status_code


def json_response(data, status_code: int = 200):
    return Resp(_json.dumps(data, ensure_ascii=False).encode("utf-8"), status_code)


def error_response(msg, status_code: int = 400):
    body = _json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8")
    return Resp(body, status_code)


class request:
    """请求代理桩：测试前可直接设置 query / username / _json_payload。"""

    query = {}
    username = None
    _json_payload = None

    @classmethod
    async def json(cls, default=None):
        return default if cls._json_payload is None else cls._json_payload

    @classmethod
    def reset(cls):
        cls.query = {}
        cls.username = None
        cls._json_payload = None
