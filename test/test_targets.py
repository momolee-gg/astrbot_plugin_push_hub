import unittest

from astrbot_plugin_push_hub.hub.targets import (
    GROUP_TARGET_PREFIX,
    PRIVATE_TARGET_PREFIX,
    TARGET_FEISHU_WEBHOOK,
    TARGET_UMO,
    resolve_target,
    target_capabilities,
)


class ResolveTargetTest(unittest.TestCase):
    def test_empty(self):
        target, err = resolve_target("   ")
        self.assertIsNone(target)
        self.assertEqual(err, "目标为空")

    def test_qq_group_and_private(self):
        target, err = resolve_target("123456789", group=True)
        self.assertEqual(err, "")
        self.assertEqual(target.kind, TARGET_UMO)
        self.assertEqual(target.umo, GROUP_TARGET_PREFIX + "123456789")
        self.assertEqual(target.identity, target.umo)
        target, err = resolve_target("123456789", group=False)
        self.assertEqual(err, "")
        self.assertEqual(target.umo, PRIVATE_TARGET_PREFIX + "123456789")
        self.assertEqual(target_capabilities(target), {"text", "image"})

    def test_full_umo_passthrough(self):
        raw = "lark:GroupMessage:oc_abc"
        target, err = resolve_target(raw)
        self.assertEqual(err, "")
        self.assertEqual(target.kind, TARGET_UMO)
        self.assertEqual(target.umo, raw)
        self.assertEqual(target.identity, raw)

    def test_wechat_umo_checked_before_feishu_id(self):
        raw = "weixin_oc:GroupMessage:wxid_abc@im.wechat"
        target, err = resolve_target(raw)
        self.assertEqual(err, "")
        self.assertEqual(target.kind, TARGET_UMO)
        self.assertEqual(target.identity, raw)

    def test_feishu_webhook(self):
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/abc"
        target, err = resolve_target(url)
        self.assertEqual(err, "")
        self.assertEqual(target.kind, TARGET_FEISHU_WEBHOOK)
        self.assertEqual(target.identity, url)
        self.assertEqual(target.webhook, {"kind": "webhook", "url": url, "secret": ""})
        self.assertEqual(target.caps, {"text"})

    def test_feishu_webhook_with_secret_and_larksuite(self):
        url = "https://open.larksuite.com/open-apis/bot/v2/hook/abc"
        target, err = resolve_target(url + "##sec")
        self.assertEqual(err, "")
        self.assertEqual(target.kind, TARGET_FEISHU_WEBHOOK)
        self.assertEqual(target.identity, url + "##sec")
        self.assertEqual(target.webhook["secret"], "sec")

    def test_feishu_webhook_rejects_http(self):
        target, err = resolve_target("http://open.feishu.cn/open-apis/bot/v2/hook/abc")
        self.assertIsNone(target)
        self.assertIn("open.feishu.cn", err)

    def test_feishu_webhook_rejects_other_host(self):
        target, err = resolve_target("https://evil.example.com/open-apis/bot/v2/hook/abc")
        self.assertIsNone(target)
        self.assertIn("open.feishu.cn", err)

    def test_feishu_webhook_rejects_bad_path(self):
        target, err = resolve_target("https://open.feishu.cn/open-apis/bot/v2/hook/")
        self.assertIsNone(target)
        self.assertIn("webhook 路径不合法", err)

    def test_feishu_id_forms_rejected(self):
        for raw in ("ou_12345", "oc_12345", "on_12345", "user@example.com"):
            target, err = resolve_target(raw)
            self.assertIsNone(target, raw)
            self.assertIn("请填完整 UMO", err)

    def test_mobile_like_digits_rejected_like_original(self):
        target, err = resolve_target("13800138000", group=True)
        self.assertIsNone(target)
        self.assertIn("请填完整 UMO", err)

    def test_non_http_scheme_rejected(self):
        for raw in ("ftp://example.com/x", "file:///etc/passwd", "ws://host/path"):
            target, err = resolve_target(raw)
            self.assertIsNone(target, raw)
            self.assertIn("协议", err)

    def test_unrecognized(self):
        target, err = resolve_target("not-a-target")
        self.assertIsNone(target)
        self.assertIn("无法识别", err)
