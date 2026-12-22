import unittest

from astrbot_plugin_push_hub.hub.delivery import negotiate_form
from astrbot_plugin_push_hub.hub.models import Target


class NegotiateFormTest(unittest.TestCase):
    def _target(self, caps):
        return Target(kind="umo", identity="x", caps=set(caps))

    def test_text_only_always_ok(self):
        self.assertEqual(negotiate_form("text_only", self._target({"text"})), "text_only")

    def test_image_forms_need_image_capability(self):
        text_only = self._target({"text"})
        text_image = self._target({"text", "image"})
        self.assertEqual(negotiate_form("image_only", text_only), "text_only")
        self.assertEqual(negotiate_form("text_then_image", text_only), "text_only")
        self.assertEqual(negotiate_form("image_only", text_image), "image_only")
        self.assertEqual(negotiate_form("text_then_image", text_image), "text_then_image")

    def test_unknown_form_falls_back_to_text(self):
        target = self._target({"text", "image"})
        self.assertEqual(negotiate_form("weird", target), "text_only")
