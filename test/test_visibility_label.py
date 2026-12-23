"""可见性标签：私聊会话的会话级项显示为「本私聊」，群聊显示「群级」。"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
PARENT = os.path.dirname(PLUGIN_ROOT)
for entry in (PARENT, os.path.join(HERE, "_local")):
    if entry in sys.path:
        sys.path.remove(entry)
sys.path.insert(0, PARENT)
sys.path.insert(0, os.path.join(HERE, "_local"))

from astrbot_plugin_push_hub.hub import insights
from astrbot_plugin_push_hub.hub.models import Subscription, SubscriptionItem


class VisibilityLabelTest(unittest.TestCase):
    def _item(self, visibility="group"):
        return SubscriptionItem(
            id=1,
            subscription_id=2,
            provider_id="oil_price",
            params={"kind": ["regular"]},
            params_key="k",
            visibility=visibility,
        )

    def test_private_group_visibility_shows_private_label(self):
        sub = Subscription(
            id=2,
            umo="lark:FriendMessage:ou_1",
            identity="lark:FriendMessage:ou_1",
            scope="private",
        )
        payload = insights.build_item_payload(self._item("group"), None, sub)
        self.assertEqual(payload["visibility"], "group")
        self.assertEqual(payload["visibility_label"], "本私聊")

    def test_group_group_visibility_shows_group_label(self):
        sub = Subscription(
            id=2,
            umo="lark:GroupMessage:oc_1",
            identity="lark:GroupMessage:oc_1",
            scope="group",
        )
        payload = insights.build_item_payload(self._item("group"), None, sub)
        self.assertEqual(payload["visibility_label"], "群级")

    def test_self_only_label_kept(self):
        sub = Subscription(
            id=2,
            umo="lark:FriendMessage:ou_1",
            identity="lark:FriendMessage:ou_1",
            scope="private",
        )
        payload = insights.build_item_payload(self._item("self_only"), None, sub)
        self.assertEqual(payload["visibility_label"], "仅自己可见")

    def test_scope_falls_back_to_umo_prefix(self):
        sub = Subscription(
            id=2,
            umo="lark:FriendMessage:ou_1",
            identity="lark:FriendMessage:ou_1",
            scope="",
        )
        payload = insights.build_item_payload(self._item("group"), None, sub)
        self.assertEqual(payload["visibility_label"], "本私聊")


if __name__ == "__main__":
    unittest.main()
