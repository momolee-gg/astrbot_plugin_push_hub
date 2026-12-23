import asyncio
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

import astrbot_plugin_push_hub.hub.lark_user as lark_user

PRIVATE_UMO = "lark:FriendMessage:ou_1"


class FakeGetUserRequest:
    """替身：lark_oapi.api.contact.v3.GetUserRequest 的 builder 链。"""

    def __init__(self, user_id="", user_id_type=""):
        self.user_id = user_id
        self.user_id_type = user_id_type

    @classmethod
    def builder(cls):
        return _FakeRequestBuilder()


class _FakeRequestBuilder:
    def __init__(self):
        self._user_id = ""
        self._user_id_type = ""

    def user_id(self, value):
        self._user_id = value
        return self

    def user_id_type(self, value):
        self._user_id_type = value
        return self

    def build(self):
        return FakeGetUserRequest(self._user_id, self._user_id_type)


class FakeResponse:
    def __init__(self, *, success=True, code=0, msg="ok", name=None, nickname=None):
        self._success = success
        self.code = code
        self.msg = msg
        if name is None and nickname is None:
            self.data = None
        else:
            self.data = SimpleNamespace(
                user=SimpleNamespace(name=name or "", nickname=nickname or "")
            )

    def success(self):
        return self._success


class FakeUserAPI:
    def __init__(self, handler):
        self._handler = handler
        self.requests = []

    async def aget(self, request):
        self.requests.append(request)
        return await self._handler(request)


class FakeLarkClient:
    def __init__(self, handler):
        self.user_api = FakeUserAPI(handler)
        self.contact = SimpleNamespace(v3=SimpleNamespace(user=self.user_api))


class FakeInst:
    def __init__(
        self, *, lark_api=None, lark_client=None, meta_id="lark", meta_name="飞书"
    ):
        if lark_api is not None:
            self.lark_api = lark_api
        if lark_client is not None:
            self.lark_client = lark_client
        self._meta = SimpleNamespace(id=meta_id, name=meta_name)

    def meta(self):
        return self._meta


class FakeContext:
    def __init__(self, insts):
        self.platform_manager = SimpleNamespace(platform_insts=list(insts))


class LarkUserTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        lark_user._CACHE.clear()

    def tearDown(self):
        lark_user._CACHE.clear()

    def _patch_lark_modules(self):
        lark = types.ModuleType("lark_oapi")
        api = types.ModuleType("lark_oapi.api")
        contact = types.ModuleType("lark_oapi.api.contact")
        v3 = types.ModuleType("lark_oapi.api.contact.v3")
        v3.GetUserRequest = FakeGetUserRequest
        lark.api = api
        api.contact = contact
        contact.v3 = v3
        return mock.patch.dict(
            sys.modules,
            {
                "lark_oapi": lark,
                "lark_oapi.api": api,
                "lark_oapi.api.contact": contact,
                "lark_oapi.api.contact.v3": v3,
            },
        )

    def test_iter_lark_clients_prefers_lark_api_and_filters_platform(self):
        primary = object()
        fallback = object()
        ctx = FakeContext(
            [
                FakeInst(lark_api=primary, meta_id="lark", meta_name="飞书"),
                FakeInst(lark_client=fallback, meta_id="", meta_name="Feishu Bot"),
                FakeInst(lark_api=object(), meta_id="aiocqhttp", meta_name="QQ"),
                FakeInst(meta_id="lark", meta_name="无客户端"),
            ]
        )
        self.assertEqual(list(lark_user._iter_lark_clients(ctx)), [primary, fallback])

    async def test_resolve_private_names_uses_lark_api_async_aget(self):
        async def handler(request):
            return FakeResponse(success=True, name="Albert", nickname="momolee")

        client = FakeLarkClient(handler)
        inst = FakeInst(lark_api=client)
        ctx = FakeContext([inst])
        with (
            self._patch_lark_modules(),
            mock.patch.object(lark_user.logger, "warning") as warned,
        ):
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {PRIVATE_UMO: "momolee"})
        self.assertEqual(len(client.user_api.requests), 1)
        request = client.user_api.requests[0]
        self.assertEqual(request.user_id, "ou_1")
        self.assertEqual(request.user_id_type, "open_id")
        self.assertEqual(lark_user._CACHE[PRIVATE_UMO][0], "momolee")
        warned.assert_not_called()

    async def test_resolve_private_names_falls_back_to_lark_client_attr(self):
        async def handler(request):
            return FakeResponse(success=True, name="Albert", nickname="备用客户端")

        client = FakeLarkClient(handler)
        ctx = FakeContext([FakeInst(lark_client=client)])
        with self._patch_lark_modules():
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {PRIVATE_UMO: "备用客户端"})

    async def test_resolve_private_names_api_failure_logs_code_msg_and_caches_empty(self):
        async def handler(request):
            return FakeResponse(success=False, code=99991663, msg="no permission")

        client = FakeLarkClient(handler)
        ctx = FakeContext([FakeInst(lark_api=client)])
        with (
            self._patch_lark_modules(),
            mock.patch.object(lark_user.logger, "warning") as warned,
        ):
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {})
        self.assertEqual(lark_user._CACHE[PRIVATE_UMO][0], "")
        warned.assert_called_once()
        message = str(warned.call_args[0][0])
        self.assertIn("99991663", message)
        self.assertIn("no permission", message)
        # 空结果在 TTL 内缓存：再次查询不再调用接口
        with self._patch_lark_modules():
            again = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(again, {})
        self.assertEqual(len(client.user_api.requests), 1)

    async def test_resolve_private_names_ignores_enterprise_name(self):
        # 只有企业内显示名（name）而没有昵称时，不拿企业名兜底，保持为空
        async def handler(request):
            return FakeResponse(success=True, name="Albert", nickname=None)

        ctx = FakeContext([FakeInst(lark_api=FakeLarkClient(handler))])
        with self._patch_lark_modules():
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {})
        self.assertEqual(lark_user._CACHE[PRIVATE_UMO][0], "")

    async def test_resolve_private_names_success_without_user_is_empty(self):
        async def handler(request):
            return FakeResponse(success=True, name=None)

        ctx = FakeContext([FakeInst(lark_api=FakeLarkClient(handler))])
        with (
            self._patch_lark_modules(),
            mock.patch.object(lark_user.logger, "warning") as warned,
        ):
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {})
        warned.assert_called_once()

    async def test_resolve_private_names_exception_returns_empty(self):
        async def handler(request):
            raise RuntimeError("boom")

        ctx = FakeContext([FakeInst(lark_api=FakeLarkClient(handler))])
        with (
            self._patch_lark_modules(),
            mock.patch.object(lark_user.logger, "warning") as warned,
        ):
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {})
        warned.assert_called_once()
        self.assertIn("RuntimeError", str(warned.call_args[0][0]))

    async def test_resolve_private_names_timeout_returns_empty(self):
        async def handler(request):
            await asyncio.sleep(1)
            return FakeResponse(success=True, name="Albert", nickname="太慢")

        ctx = FakeContext([FakeInst(lark_api=FakeLarkClient(handler))])
        with (
            self._patch_lark_modules(),
            mock.patch.object(lark_user, "_FETCH_TIMEOUT", 0.01),
            mock.patch.object(lark_user.logger, "warning") as warned,
        ):
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {})
        warned.assert_called_once()
        self.assertIn("超时", str(warned.call_args[0][0]))

    async def test_resolve_private_names_no_client_returns_empty(self):
        ctx = FakeContext([])
        with mock.patch.object(lark_user.logger, "warning") as warned:
            result = await lark_user.resolve_private_names(ctx, [PRIVATE_UMO])
        self.assertEqual(result, {})
        warned.assert_called_once()

        # 无平台管理器属性也不抛错
        with mock.patch.object(lark_user.logger, "warning"):
            result = await lark_user.resolve_private_names(object(), [PRIVATE_UMO])
        self.assertEqual(result, {})


if __name__ == "__main__":
    unittest.main()
