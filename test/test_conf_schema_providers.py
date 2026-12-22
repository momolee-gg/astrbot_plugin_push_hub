"""回归：AstrBot 会丢弃 _conf_schema.json 未声明的顶层配置键。

providers.<id>.* 以自由格式存于插件配置，必须把 providers 顶层声明为 dict，
否则重启后 provider 配置（含 app_key）会被清空。

hub.* 与 providers.<id>.* 均由独立配置页（views/config）维护，插件卡片「配置」
弹窗里不应再显示这些字段：两段必须保留 schema 声明（防配置被丢弃），同时标记
invisible=true 供 AstrBot 前端隐藏。
"""

import json
import pathlib
import unittest

SCHEMA_PATH = pathlib.Path(__file__).resolve().parents[1] / "_conf_schema.json"


class ConfSchemaProvidersTest(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    def test_providers_declared_as_free_form_dict(self):
        self.assertIn("providers", self.schema)
        node = self.schema["providers"]
        self.assertEqual(node.get("type"), "dict")
        self.assertEqual(node.get("default"), {})
        self.assertIs(node.get("invisible"), True)

    def test_hub_section_still_present(self):
        self.assertIn("hub", self.schema)
        node = self.schema["hub"]
        self.assertEqual(node.get("type"), "object")
        self.assertIs(node.get("invisible"), True)
        self.assertTrue(node.get("items"))


if __name__ == "__main__":
    unittest.main()
