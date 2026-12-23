import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from astrbot_plugin_push_hub.hub import imagegen


class NotReadyError(Exception):
    code = "not_ready"


class FakeService:
    def __init__(
        self,
        *,
        image_paths=None,
        image_urls=None,
        status="succeeded",
        wait_error=None,
        submit_errors=None,
    ):
        self.image_paths = list(image_paths or [])
        self.image_urls = image_urls
        self.status = status
        self.wait_error = wait_error
        self.submit_errors = list(submit_errors or [])
        self.submitted = []
        self.cancelled = []
        self.ready_waited = []

    async def submit(self, **kwargs):
        self.submitted.append(kwargs)
        if self.submit_errors:
            error = self.submit_errors.pop(0)
            if error is not None:
                raise error
        return {"task_id": "task-1"}

    async def wait_ready(self, timeout=None):
        self.ready_waited.append(timeout)
        return True

    async def wait_task(self, task_id, plugin_id=None, timeout=None):
        if self.wait_error is not None:
            raise self.wait_error
        record = {"status": self.status, "image_paths": list(self.image_paths)}
        if self.image_urls is not None:
            record["image_urls"] = list(self.image_urls)
        return record

    async def cancel_task(self, task_id, plugin_id=None):
        self.cancelled.append(task_id)
        return True


class FakeRegistry:
    def __init__(self, service=None, *, available=True, probe_result=None):
        self.service = service
        self.available = available
        self.probe_result = probe_result
        self.probed = []
        self.required = []

    def probe(self, provider, service_id):
        self.probed.append((provider, service_id))
        if self.probe_result is not None:
            return self.probe_result(provider, service_id)
        return self.available

    async def require(self, provider, service_id, timeout=10):
        self.required.append((provider, service_id, timeout))
        if self.service is None:
            raise RuntimeError("service unavailable")
        return self.service


class GenerateImageTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_service_or_empty_prompt_returns_none(self):
        self.assertIsNone(await imagegen.generate_image(None, "海报提示词"))
        self.assertIsNone(await imagegen.generate_image(SimpleNamespace(), "海报提示词"))
        self.assertIsNone(await imagegen.generate_image(SimpleNamespace(), "   "))
        registry = FakeRegistry(available=False)
        context = SimpleNamespace(service=registry)
        with mock.patch.object(imagegen.logger, "warning"):
            self.assertIsNone(await imagegen.generate_image(context, "海报提示词"))
        self.assertEqual(registry.required, [])

    async def test_require_failure_and_legacy_missing_return_none(self):
        registry = FakeRegistry(service=None, available=True)
        context = SimpleNamespace(service=registry)
        with mock.patch.object(imagegen.logger, "warning"):
            self.assertIsNone(await imagegen.generate_image(context, "海报提示词"))
        legacy_ctx = SimpleNamespace(
            get_registered_star=lambda name: None, get_all_stars=lambda: []
        )
        with mock.patch.object(imagegen.logger, "warning"):
            self.assertIsNone(await imagegen.generate_image(legacy_ctx, "海报提示词"))

    async def test_success_local_path_copies_file_and_submits(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "result.png")
            with open(src, "wb") as handle:
                handle.write(b"png-bytes")
            service = FakeService(image_paths=[src])
            registry = FakeRegistry(service=service)
            context = SimpleNamespace(service=registry)
            path = await imagegen.generate_image(
                context, "海报提示词", aspect_ratio="4:3", timeout=30, umo="u1"
            )
            self.assertIsNotNone(path)
            self.assertTrue(os.path.isfile(path))
            self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))
            self.assertEqual(os.path.basename(path).split("-")[0], "poster")
            self.assertTrue(path.endswith(".png"))
            self.assertEqual(
                os.path.basename(os.path.dirname(path)), imagegen.POSTER_DIR_NAME
            )
            submitted = service.submitted[0]
            self.assertEqual(submitted["aspect_ratio"], "4:3")
            self.assertEqual(submitted["prompt"], "海报提示词")
            self.assertEqual(submitted["image_count"], 1)
            self.assertEqual(submitted["plugin_id"], imagegen.PLUGIN_ID)
            self.assertEqual(submitted["plugin_name"], imagegen.PLUGIN_NAME)
            self.assertFalse(submitted["use_rate_limit"])
            self.assertEqual(submitted["umo"], "u1")
            self.assertEqual(
                registry.probed[0], (imagegen.SERVICE_PROVIDER, imagegen.SERVICE_ID)
            )
            self.assertEqual(registry.required[0][2], imagegen.READY_TIMEOUT)

    async def test_success_url_download_uses_guarded_request(self):
        service = FakeService(
            image_urls=["https://cdn.example.com/poster.png?sig=1"],
            status="partial_success",
        )
        context = SimpleNamespace(service=FakeRegistry(service=service))
        calls = []

        def fake_request(host, method, path, **kwargs):
            calls.append((host, method, path, kwargs))
            resp_headers = kwargs.get("resp_headers")
            if resp_headers is not None:
                resp_headers["content-type"] = "image/png"
            return 200, b"x" * 2048

        with mock.patch.object(imagegen, "guarded_request", side_effect=fake_request):
            path = await imagegen.generate_image(context, "海报提示词", timeout=30)
        self.assertIsNotNone(path)
        self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(os.path.getsize(path), 2048)
        self.assertEqual(calls[0][0], "cdn.example.com")
        self.assertEqual(calls[0][1], "GET")
        self.assertEqual(calls[0][2], "/poster.png?sig=1")
        self.assertEqual(calls[0][3]["port"], 443)

    async def test_url_redirects_followed_up_to_limit(self):
        service = FakeService(image_urls=["https://a.example.com/start"])
        context = SimpleNamespace(service=FakeRegistry(service=service))
        responses = [
            (302, {"location": "https://b.example.com/next"}),
            (301, {"location": "/final.png"}),
            (200, None),
        ]
        seen = []

        def fake_request(host, method, path, **kwargs):
            seen.append((host, path))
            status, headers = responses.pop(0)
            if headers is not None:
                kwargs["resp_headers"].update(headers)
                return status, b""
            return status, b"y" * 1500

        with mock.patch.object(imagegen, "guarded_request", side_effect=fake_request):
            path = await imagegen.generate_image(context, "提示词", timeout=30)
        self.assertIsNotNone(path)
        self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))
        self.assertEqual(
            seen,
            [
                ("a.example.com", "/start"),
                ("b.example.com", "/next"),
                ("b.example.com", "/final.png"),
            ],
        )

    async def test_url_too_many_redirects_or_non_https_or_small_returns_none(self):
        service = FakeService(image_urls=["https://a.example.com/loop"])
        context = SimpleNamespace(service=FakeRegistry(service=service))

        def always_redirect(host, method, path, **kwargs):
            kwargs["resp_headers"]["location"] = "https://a.example.com/loop"
            return 302, b""

        with (
            mock.patch.object(
                imagegen, "guarded_request", side_effect=always_redirect
            ) as guarded,
            mock.patch.object(imagegen.logger, "warning"),
        ):
            self.assertIsNone(await imagegen.generate_image(context, "提示词", timeout=30))
        self.assertEqual(guarded.call_count, imagegen.MAX_REDIRECTS + 1)

        bad_url_service = FakeService(image_urls=["http://cdn.example.com/a.png"])
        bad_ctx = SimpleNamespace(service=FakeRegistry(service=bad_url_service))
        with (
            mock.patch.object(imagegen, "guarded_request") as guarded2,
            mock.patch.object(imagegen.logger, "warning"),
        ):
            self.assertIsNone(await imagegen.generate_image(bad_ctx, "提示词", timeout=30))
        self.assertEqual(guarded2.call_count, 0)

        small_service = FakeService(image_urls=["https://cdn.example.com/small.png"])
        small_ctx = SimpleNamespace(service=FakeRegistry(service=small_service))

        def tiny_request(host, method, path, **kwargs):
            return 200, b"tiny"

        with (
            mock.patch.object(imagegen, "guarded_request", side_effect=tiny_request),
            mock.patch.object(imagegen.logger, "warning"),
        ):
            self.assertIsNone(
                await imagegen.generate_image(small_ctx, "提示词", timeout=30)
            )

    async def test_local_path_preferred_over_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "result.png")
            with open(src, "wb") as handle:
                handle.write(b"png")
            service = FakeService(
                image_paths=[src], image_urls=["https://cdn.example.com/a.png"]
            )
            context = SimpleNamespace(service=FakeRegistry(service=service))
            with mock.patch.object(imagegen, "guarded_request") as guarded:
                path = await imagegen.generate_image(context, "提示词", timeout=30)
        self.assertIsNotNone(path)
        self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))
        self.assertEqual(guarded.call_count, 0)

    async def test_not_ready_retries_after_wait_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "result.png")
            with open(src, "wb") as handle:
                handle.write(b"png")
            service = FakeService(
                image_paths=[src], submit_errors=[NotReadyError("warming up")]
            )
            context = SimpleNamespace(service=FakeRegistry(service=service))
            path = await imagegen.generate_image(context, "提示词", timeout=30)
        self.assertIsNotNone(path)
        self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))
        self.assertEqual(len(service.submitted), 2)
        self.assertEqual(service.ready_waited, [imagegen.READY_TIMEOUT])

    async def test_service_hint_provider_and_service_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "result.png")
            with open(src, "wb") as handle:
                handle.write(b"png-bytes")
            service = FakeService(image_paths=[src])
            registry = FakeRegistry(service=service)
            context = SimpleNamespace(service=registry)
            path = await imagegen.generate_image(
                context, "海报提示词", timeout=30, service_hint="author/plugin"
            )
            self.assertIsNotNone(path)
            self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))
            self.assertEqual(registry.probed[0], ("author/plugin", imagegen.SERVICE_ID))

            registry2 = FakeRegistry(service=service)
            context2 = SimpleNamespace(service=registry2)
            path2 = await imagegen.generate_image(
                context2, "海报提示词", timeout=30, service_hint="custom-service"
            )
            self.assertIsNotNone(path2)
            self.addCleanup(lambda: os.path.isfile(path2) and os.remove(path2))
            self.assertEqual(
                registry2.probed[0],
                (imagegen.SERVICE_PROVIDER, "custom-service"),
            )

    async def test_timeout_cancels_task_and_failure_status_returns_none(self):
        service = FakeService(wait_error=TimeoutError("timeout"))
        context = SimpleNamespace(service=FakeRegistry(service=service))
        with mock.patch.object(imagegen.logger, "warning"):
            self.assertIsNone(
                await imagegen.generate_image(context, "海报提示词", timeout=30)
            )
        self.assertEqual(service.cancelled, ["task-1"])

        failed = FakeService(status="failed")
        failed_ctx = SimpleNamespace(service=FakeRegistry(service=failed))
        with mock.patch.object(imagegen.logger, "warning"):
            self.assertIsNone(
                await imagegen.generate_image(failed_ctx, "海报提示词", timeout=30)
            )

        empty = FakeService(image_paths=[])
        empty_ctx = SimpleNamespace(service=FakeRegistry(service=empty))
        with mock.patch.object(imagegen.logger, "warning"):
            self.assertIsNone(
                await imagegen.generate_image(empty_ctx, "海报提示词", timeout=30)
            )

    async def test_legacy_plugin_service_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "result.png")
            with open(src, "wb") as handle:
                handle.write(b"png-bytes")
            service = FakeService(image_paths=[src])
            meta = SimpleNamespace(
                activated=True,
                star_cls=SimpleNamespace(get_service=lambda api_version=1: service),
            )
            context = SimpleNamespace(
                get_registered_star=lambda name: meta, get_all_stars=lambda: []
            )
            path = await imagegen.generate_image(context, "海报提示词", timeout=30)
            self.assertIsNotNone(path)
            self.addCleanup(lambda: os.path.isfile(path) and os.remove(path))

    async def test_service_exception_returns_none_without_raising(self):
        class BoomService:
            async def submit(self, **kwargs):
                raise RuntimeError("submit boom")

        service = BoomService()
        context = SimpleNamespace(service=FakeRegistry(service=service))
        with mock.patch.object(imagegen.logger, "warning"):
            self.assertIsNone(await imagegen.generate_image(context, "海报提示词"))


class _PendingAwaitable:
    """模拟异步 probe 返回的可等待对象：记录是否被 close（同步探测应关闭它）。"""

    def __init__(self):
        self.closed = False

    def __await__(self):
        if False:  # pragma: no cover - 使其成为生成器函数，满足 isawaitable
            yield None

    def close(self):
        self.closed = True


class ImageAvailableTest(unittest.TestCase):
    def test_probe_and_legacy_probe(self):
        service = FakeService()
        context = SimpleNamespace(service=FakeRegistry(service=service))
        self.assertTrue(imagegen.image_available(context))
        self.assertFalse(imagegen.image_available(None))
        self.assertFalse(imagegen.image_available(SimpleNamespace()))

        unavailable = SimpleNamespace(service=FakeRegistry(service=None, available=False))
        self.assertFalse(imagegen.image_available(unavailable))

        meta = SimpleNamespace(
            activated=True,
            star_cls=SimpleNamespace(get_service=lambda api_version=1: service),
        )
        legacy = SimpleNamespace(
            get_registered_star=lambda name: meta, get_all_stars=lambda: []
        )
        self.assertTrue(imagegen.image_available(legacy))

    def test_registry_without_probe_is_not_reported_available(self):
        # 旧行为「require 可调用即返回 True」是误报：require 为异步且失败才抛错，
        # 同步无法判定 → 无 probe 且无旧插件元数据时按不可用处理
        registry = SimpleNamespace(require=mock.MagicMock())
        self.assertFalse(imagegen.image_available(SimpleNamespace(service=registry)))

    def test_registry_without_probe_falls_back_to_legacy_meta(self):
        service = FakeService()
        meta = SimpleNamespace(
            activated=True,
            star_cls=SimpleNamespace(get_service=lambda api_version=1: service),
        )
        context = SimpleNamespace(
            service=SimpleNamespace(require=mock.MagicMock()),
            get_registered_star=lambda name: meta,
            get_all_stars=lambda: [],
        )
        self.assertTrue(imagegen.image_available(context))

    def test_async_probe_is_not_reported_available(self):
        pending = _PendingAwaitable()
        probed = []

        def probe(provider, service_id):
            probed.append((provider, service_id))
            return pending

        context = SimpleNamespace(
            service=SimpleNamespace(probe=probe, require=mock.MagicMock())
        )
        self.assertFalse(imagegen.image_available(context))
        self.assertEqual(len(probed), 1)
        # 异步 probe 结果被关闭（不留下未 await 的协程告警），且不误报可用
        self.assertTrue(pending.closed)

    def test_async_probe_first_candidate_continues_to_next(self):
        pending = _PendingAwaitable()
        probed = []

        def probe(provider, service_id):
            probed.append((provider, service_id))
            if service_id == "custom-service":
                return pending
            return True

        context = SimpleNamespace(
            service=SimpleNamespace(probe=probe, require=mock.MagicMock())
        )
        self.assertTrue(imagegen.image_available(context, service_hint="custom-service"))
        self.assertEqual(
            probed,
            [
                (imagegen.SERVICE_PROVIDER, "custom-service"),
                (imagegen.SERVICE_PROVIDER, imagegen.SERVICE_ID),
            ],
        )
        self.assertTrue(pending.closed)


class PosterCleanupTest(unittest.TestCase):
    def test_old_posters_are_pruned_on_new_generation(self):
        out_dir = os.path.join(tempfile.gettempdir(), imagegen.POSTER_DIR_NAME)
        os.makedirs(out_dir, exist_ok=True)
        old_png = os.path.join(out_dir, "poster-old-test.png")
        old_tmp = os.path.join(out_dir, "poster-old-test.png.tmp")
        other_file = os.path.join(out_dir, "keep-me.txt")
        for path in (old_png, old_tmp, other_file):
            with open(path, "wb") as handle:
                handle.write(b"x")
            stale = time.time() - imagegen.POSTER_MAX_AGE_SECONDS - 60
            os.utime(path, (stale, stale))
        self.addCleanup(
            lambda: [
                os.remove(path)
                for path in (old_png, old_tmp, other_file)
                if os.path.isfile(path)
            ]
        )
        imagegen._prune_old_posters(out_dir)
        self.assertFalse(os.path.exists(old_png))
        self.assertFalse(os.path.exists(old_tmp))
        self.assertTrue(os.path.exists(other_file))

        # 新生成的海报不受清理影响
        fresh = imagegen._poster_target_path()
        self.addCleanup(lambda: os.path.isfile(fresh) and os.remove(fresh))
        with open(fresh, "wb") as handle:
            handle.write(b"new")
        imagegen._prune_old_posters(out_dir)
        self.assertTrue(os.path.isfile(fresh))


if __name__ == "__main__":
    unittest.main()
