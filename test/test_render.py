import os
import tempfile
import unittest
from unittest import mock

from astrbot_plugin_push_hub.hub.models import RenderedContent
from astrbot_plugin_push_hub.hub.render import Renderer, normalize_button_rows


class FakeContent:
    def __init__(self, text="正文", image_path=None, prompt=None, meta=None):
        self.text = text
        self.image_path = image_path
        self.prompt = prompt
        self.meta = meta if meta is not None else {}


class FakeProvider:
    def __init__(
        self,
        *,
        text=None,
        text_exc=None,
        image_result=None,
        image_exc=None,
        async_image=False,
        prompt=None,
        prompt_exc=None,
    ):
        self._text = text
        self._text_exc = text_exc
        self._image_result = image_result
        self._image_exc = image_exc
        self._async_image = async_image
        self._prompt = prompt
        self._prompt_exc = prompt_exc
        self.image_calls = 0

    def render_text(self, content, ctx=None):
        if self._text_exc:
            raise self._text_exc
        return content.text if self._text is None else self._text

    def render_image(self, content, ctx=None):
        self.image_calls += 1
        if self._image_exc:
            raise self._image_exc
        if self._async_image:

            async def _gen():
                return self._image_result

            return _gen()
        return self._image_result

    def build_prompt(self, content, ctx=None):
        if self._prompt_exc:
            raise self._prompt_exc
        return self._prompt


class RendererTest(unittest.IsolatedAsyncioTestCase):
    async def test_text_only_render(self):
        renderer = Renderer()
        content = FakeContent(text="每日简报", meta={"form": "text_only"})
        provider = FakeProvider(text="每日简报（渲染）", prompt="p")
        result = await renderer.render(provider, content)
        self.assertIsInstance(result, RenderedContent)
        self.assertEqual(result.text, "每日简报（渲染）")
        self.assertEqual(result.prompt, "p")
        self.assertEqual(result.form, "text_only")
        self.assertIsNone(result.image_path)
        self.assertFalse(result.degraded)
        self.assertEqual(result.note, "")
        self.assertEqual(provider.image_calls, 0)

    async def test_unknown_form_normalized_to_text_only(self):
        renderer = Renderer()
        provider = FakeProvider(image_result="should-not-use")
        result = await renderer.render(provider, FakeContent(meta={"form": "weird"}))
        self.assertEqual(result.form, "text_only")
        self.assertIsNone(result.image_path)
        self.assertEqual(provider.image_calls, 0)

    async def test_prerendered_image_used_without_calling_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "card.png")
            with open(image_path, "wb") as f:
                f.write(b"png")
            provider = FakeProvider(image_exc=RuntimeError("must not be called"))
            content = FakeContent(image_path=image_path, meta={"form": "text_then_image"})
            result = await Renderer().render(provider, content)
        self.assertEqual(result.image_path, image_path)
        self.assertFalse(result.degraded)
        self.assertEqual(provider.image_calls, 0)

    async def test_provider_async_render_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "poster.png")
            with open(image_path, "wb") as f:
                f.write(b"png")
            provider = FakeProvider(image_result=image_path, async_image=True)
            result = await Renderer().render(
                provider, FakeContent(meta={"form": "image_only"})
            )
        self.assertEqual(result.form, "image_only")
        self.assertEqual(result.image_path, image_path)
        self.assertFalse(result.degraded)
        self.assertEqual(provider.image_calls, 1)

    async def test_render_image_exception_degrades_to_text(self):
        provider = FakeProvider(image_exc=RuntimeError("gen failed"))
        result = await Renderer().render(
            provider, FakeContent(text="正文", meta={"form": "text_then_image"})
        )
        self.assertEqual(result.text, "正文")
        self.assertIsNone(result.image_path)
        self.assertTrue(result.degraded)
        self.assertIn("回退文字", result.note)

    async def test_render_image_none_degrades_to_text(self):
        provider = FakeProvider(image_result=None)
        result = await Renderer().render(
            provider, FakeContent(text="正文", meta={"form": "image_only"})
        )
        self.assertIsNone(result.image_path)
        self.assertTrue(result.degraded)
        self.assertIn("回退文字", result.note)

    async def test_missing_prerendered_falls_back_to_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "fresh.png")
            with open(image_path, "wb") as f:
                f.write(b"png")
            provider = FakeProvider(image_result=image_path)
            content = FakeContent(
                image_path=os.path.join(tmp, "missing.png"),
                meta={"form": "image_only"},
            )
            result = await Renderer().render(provider, content)
        self.assertEqual(result.image_path, image_path)
        self.assertFalse(result.degraded)
        self.assertEqual(provider.image_calls, 1)

    async def test_missing_image_file_degrades(self):
        provider = FakeProvider(image_result=None)
        content = FakeContent(
            image_path="Z:/definitely/not/exists.png", meta={"form": "image_only"}
        )
        result = await Renderer().render(provider, content)
        self.assertIsNone(result.image_path)
        self.assertTrue(result.degraded)

    async def test_public_imagegen_used_when_provider_has_no_render_image(self):
        class TextOnlyProvider:
            def render_text(self, content, ctx=None):
                return content.text

        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "poster.png")
            with open(image_path, "wb") as f:
                f.write(b"png")
            content = FakeContent(
                text="正文",
                prompt="逐行提示词",
                meta={"form": "text_then_image"},
            )
            renderer = Renderer(
                context=object(),
                image_settings={
                    "enable": True,
                    "service": "svc",
                    "aspect_ratio": "4:3",
                    "timeout": 45,
                },
            )
            with mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(return_value=image_path),
            ) as generate:
                result = await renderer.render(TextOnlyProvider(), content)
        self.assertFalse(result.degraded)
        self.assertEqual(result.image_path, image_path)
        self.assertEqual(result.prompt, "逐行提示词")
        generate.assert_awaited_once()
        args, kwargs = generate.call_args
        self.assertEqual(args[1], "逐行提示词")
        self.assertEqual(kwargs["aspect_ratio"], "4:3")
        self.assertEqual(kwargs["timeout"], 45)
        self.assertEqual(kwargs["service_hint"], "svc")

    async def test_public_imagegen_none_degrades_with_reason(self):
        class TextOnlyProvider:
            def render_text(self, content, ctx=None):
                return content.text

        content = FakeContent(prompt="逐行提示词", meta={"form": "image_only"})
        renderer = Renderer(context=object())
        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(return_value=None),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available",
                return_value=True,
            ),
        ):
            result = await renderer.render(TextOnlyProvider(), content)
        self.assertIsNone(result.image_path)
        self.assertTrue(result.degraded)
        self.assertIn("图片生成失败", result.note)
        self.assertIn("回退文字", result.note)

        with (
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(return_value=None),
            ),
            mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.image_available",
                return_value=False,
            ),
        ):
            result2 = await renderer.render(TextOnlyProvider(), content)
        self.assertIsNone(result2.image_path)
        self.assertTrue(result2.degraded)
        self.assertIn("未找到平台生图服务", result2.note)
        self.assertIn("回退文字", result2.note)

    async def test_public_imagegen_disabled_soft_degrades_without_calling(self):
        class TextOnlyProvider:
            def render_text(self, content, ctx=None):
                return content.text

        content = FakeContent(prompt="逐行提示词", meta={"form": "image_only"})
        renderer = Renderer(image_settings={"enable": False})
        with mock.patch(
            "astrbot_plugin_push_hub.hub.imagegen.generate_image",
            new=mock.AsyncMock(side_effect=AssertionError("disabled must not call")),
        ):
            result = await renderer.render(TextOnlyProvider(), content)
        self.assertIsNone(result.image_path)
        # 平台级生图关闭按 text_only 降级，不标 degraded
        self.assertFalse(result.degraded)
        self.assertEqual(result.form, "text_only")
        self.assertIn("公共生图已关闭", result.note)

    async def test_provider_render_image_preferred_over_public_imagegen(self):
        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "provider.png")
            with open(image_path, "wb") as f:
                f.write(b"png")
            provider = FakeProvider(image_result=image_path)
            content = FakeContent(prompt="逐行提示词", meta={"form": "image_only"})
            renderer = Renderer(image_settings={"enable": True})
            with mock.patch(
                "astrbot_plugin_push_hub.hub.imagegen.generate_image",
                new=mock.AsyncMock(side_effect=AssertionError("must not call")),
            ):
                result = await renderer.render(provider, content)
        self.assertEqual(result.image_path, image_path)
        self.assertFalse(result.degraded)
        self.assertEqual(provider.image_calls, 1)

    async def test_render_text_exception_falls_back_to_content_text(self):
        provider = FakeProvider(text_exc=RuntimeError("fmt failed"))
        result = await Renderer().render(
            provider, FakeContent(text="原文", meta={"form": "text_only"})
        )
        self.assertEqual(result.text, "原文")
        self.assertFalse(result.degraded)

    async def test_build_prompt_failure_is_ignored(self):
        provider = FakeProvider(prompt_exc=RuntimeError("no prompt"))
        result = await Renderer().render(
            provider, FakeContent(text="正文", meta={"form": "text_only"})
        )
        self.assertIsNone(result.prompt)
        self.assertFalse(result.degraded)

    async def test_meta_buttons_passthrough_and_normalized(self):
        provider = FakeProvider()
        content = FakeContent(
            text="正文",
            meta={
                "form": "text_only",
                "buttons": [
                    [
                        {
                            "id": "ok",
                            "label": "确认",
                            "data": {"s": "step", "v": 1},
                            "style": "success",
                        },
                        {"label": "", "data": {"s": "x"}},
                        {"label": "坏数据", "data": {"bad": object()}},
                        "not-a-dict",
                    ],
                    ["not-a-row"],
                    [],
                ],
            },
        )
        result = await Renderer().render(provider, content)
        self.assertEqual(
            result.buttons,
            [
                [
                    {
                        "id": "ok",
                        "label": "确认",
                        "data": {"s": "step", "v": 1},
                        "style": "success",
                    }
                ]
            ],
        )

    async def test_missing_or_invalid_buttons_default_empty(self):
        provider = FakeProvider()
        result = await Renderer().render(
            provider, FakeContent(meta={"form": "text_only", "buttons": "bad"})
        )
        self.assertEqual(result.buttons, [])
        result = await Renderer().render(provider, FakeContent(meta={}))
        self.assertEqual(result.buttons, [])


class NormalizeButtonRowsTest(unittest.TestCase):
    def test_non_list_returns_empty(self):
        self.assertEqual(normalize_button_rows(None), [])
        self.assertEqual(normalize_button_rows("x"), [])
        self.assertEqual(normalize_button_rows({"label": "x"}), [])

    def test_normalizes_id_style_and_drops_invalid(self):
        raw = [
            [
                {"label": "A", "data": {"k": 1}},
                {"id": 123, "label": "B", "data": {}, "style": "weird"},
                {"id": "c", "label": "C", "data": {"v": True}, "style": "danger"},
            ],
            [{"label": "  ", "data": {}}],
            ["bad"],
            "bad-row",
            [],
        ]
        rows = normalize_button_rows(raw)
        self.assertEqual(
            rows,
            [
                [
                    {"id": "", "label": "A", "data": {"k": 1}, "style": "default"},
                    {"id": "", "label": "B", "data": {}, "style": "default"},
                    {"id": "c", "label": "C", "data": {"v": True}, "style": "danger"},
                ]
            ],
        )

    def test_rejects_non_dict_data_and_nan(self):
        raw = [
            [
                {"label": "A", "data": ["not", "dict"]},
                {"label": "B", "data": {"x": float("nan")}},
                {"label": "C", "data": {"x": float("inf")}},
                {"label": "D", "data": {"ok": "yes"}, "style": "primary"},
            ]
        ]
        rows = normalize_button_rows(raw)
        self.assertEqual(
            rows,
            [[{"id": "", "label": "D", "data": {"ok": "yes"}, "style": "primary"}]],
        )

    def test_blank_rows_dropped(self):
        self.assertEqual(normalize_button_rows([[], [{"label": ""}], []]), [])
