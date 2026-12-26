"""海报公共模块（hub.poster）单元测试：参数化配置、模板、自定义模板与注册表。"""

import os
import tempfile
import unittest

from astrbot_plugin_push_hub.hub.poster import (
    CustomStyleError,
    CustomStylePolicy,
    PosterKit,
    PosterSpec,
    TemplateStore,
    get_poster_kit,
    get_poster_spec,
    has_poster_kit,
    poster_specs,
    register_poster,
    render_placeholders,
    reset_poster_registry,
)
from astrbot_plugin_push_hub.hub.poster import custom as poster_custom
from astrbot_plugin_push_hub.hub.poster import registry as poster_registry
from astrbot_plugin_push_hub.providers.oil_price import (
    params,
    poster_html,
    poster_kit,
)


def _write(directory: str, name: str, text: str) -> str:
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


def _replacements(data, *, style_key, background_path, date_str):
    return {
        "rows_html": "<p>rows:" + str(data.get("tag") or "") + "</p>",
        "style_key": str(style_key),
        "title": "T",
    }


class PosterRegistryTest(unittest.TestCase):
    def setUp(self):
        self._specs_backup = dict(poster_registry._SPECS)
        self._kits_backup = dict(poster_registry._KITS)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.dir_a = os.path.join(self.root, "tpl_a")
        self.dir_b = os.path.join(self.root, "tpl_b")
        self.preview_a = os.path.join(self.root, "preview_a")
        self.preview_b = os.path.join(self.root, "preview_b")
        self.pid_a = "ut_provider_a"
        self.pid_b = "ut_provider_b"

    def tearDown(self):
        poster_registry._SPECS.clear()
        poster_registry._SPECS.update(self._specs_backup)
        poster_registry._KITS.clear()
        poster_registry._KITS.update(self._kits_backup)
        self.tmp.cleanup()

    def _spec_a(self) -> PosterSpec:
        return PosterSpec(
            provider_id=self.pid_a,
            template_dir=self.dir_a,
            preview_dir=self.preview_a,
            default_styles=({"name": "甲风格", "prompt": "甲描述", "enabled": True},),
            template_files={"red_promo": "red.html"},
            template_sizes={"red_promo": (1080, 1440)},
            canvas_size=(1080, 1440),
            default_style_key="red_promo",
            builtin_style_names=("甲风格", "red_promo"),
            allowed_preview_keys=("red_promo",),
            strict_style_resolver=lambda name: (
                "red_promo" if str(name or "").strip() in ("红色", "red_promo") else ""
            ),
            loose_style_resolver=lambda name: (
                "red_promo" if str(name or "").strip() == "红色" else ""
            ),
            allowed_placeholders=frozenset({"rows_html", "style_key", "title"}),
        )

    def _spec_b(self) -> PosterSpec:
        return PosterSpec(
            provider_id=self.pid_b,
            template_dir=self.dir_b,
            preview_dir=self.preview_b,
            default_styles=(
                {"name": "乙风格", "prompt": "乙描述", "enabled": True},
                {"name": "丙风格", "prompt": "丙描述", "enabled": False},
            ),
            template_files={"night": "night.html"},
            template_sizes={"night": (1080, 1920)},
            canvas_size=(1080, 1920),
            default_style_key="night",
            allowed_placeholders=frozenset({"rows_html"}),
        )

    def test_register_lookup_and_isolation_between_providers(self):
        kit_a = register_poster(self._spec_a())
        kit_b = register_poster(self._spec_b())
        self.assertTrue(has_poster_kit(self.pid_a))
        self.assertTrue(has_poster_kit(self.pid_b))
        self.assertFalse(has_poster_kit("ut_missing_provider"))
        self.assertIs(get_poster_kit(self.pid_a), kit_a)
        self.assertIs(get_poster_kit(self.pid_b), kit_b)
        self.assertEqual(get_poster_spec(self.pid_a).template_dir, self.dir_a)
        self.assertEqual(get_poster_spec(self.pid_b).preview_dir, self.preview_b)
        ids = {spec.provider_id for spec in poster_specs()}
        self.assertIn(self.pid_a, ids)
        self.assertIn(self.pid_b, ids)
        with self.assertRaises(KeyError):
            get_poster_kit("ut_missing_provider")
        with self.assertRaises(KeyError):
            get_poster_spec("ut_missing_provider")

    def test_reset_registry_clears_all(self):
        register_poster(self._spec_a())
        reset_poster_registry()
        self.assertFalse(has_poster_kit(self.pid_a))
        self.assertEqual(poster_specs(), ())

    def test_route_base_and_provider_dir(self):
        self.assertEqual(self._spec_a().route_base, "poster/ut_provider_a")
        custom = PosterSpec(
            provider_id="ut_provider_c",
            template_dir=self.dir_a,
            preview_dir=self.preview_a,
            route_prefix="poster/horoscope",
        )
        self.assertEqual(custom.route_base, "poster/horoscope")
        provider_dir = custom.provider_dir(self.root)
        self.assertTrue(
            provider_dir.endswith(os.path.join("provider_data", "ut_provider_c"))
        )
        self.assertTrue(os.path.isdir(provider_dir))
        self.assertEqual(custom.provider_dir(""), "")

    def test_default_styles_deep_copy_and_builtin_names(self):
        kit_a = register_poster(self._spec_a())
        kit_b = register_poster(self._spec_b())
        styles = kit_a.default_styles()
        self.assertEqual(styles, [{"name": "甲风格", "prompt": "甲描述", "enabled": True}])
        styles[0]["name"] = "被修改"
        self.assertEqual(kit_a.default_styles()[0]["name"], "甲风格")
        self.assertEqual(kit_a.builtin_style_names(), ("甲风格", "red_promo"))
        # 配置了 strict_style_resolver 时以解析器为准（内容源可定义别名）
        self.assertTrue(kit_a.is_builtin_style_name("红色"))
        self.assertFalse(kit_a.is_builtin_style_name("未知风"))
        self.assertFalse(kit_a.is_builtin_style_name(""))
        # 未显式提供 builtin_style_names 时取默认风格表名称
        self.assertEqual(kit_b.builtin_style_names(), ("乙风格", "丙风格"))
        self.assertTrue(kit_b.is_builtin_style_name("乙风格"))
        self.assertEqual(
            [item["name"] for item in kit_b.default_styles()], ["乙风格", "丙风格"]
        )

    def test_templates_previews_and_html_follow_provider_spec(self):
        _write(self.dir_a, "red.html", "<html>A-{{rows_html}}-{{style_key}}</html>")
        _write(self.dir_b, "night.html", "<html>B-{{rows_html}}-{{style_key}}</html>")
        _write(self.preview_a, "red_promo.png", "PNG-A")
        _write(self.preview_b, "night.png", "PNG-B")
        kit_a = register_poster(self._spec_a())
        kit_b = register_poster(self._spec_b())

        self.assertEqual(kit_a.resolve_builtin_key("红色"), "red_promo")
        self.assertEqual(kit_a.resolve_builtin_key("未知"), "")
        self.assertEqual(kit_a.resolve_style_key("未知"), "red_promo")
        self.assertEqual(kit_b.resolve_builtin_key("night"), "night")
        self.assertEqual(kit_a.template_size("red_promo"), (1080, 1440))
        self.assertEqual(kit_b.template_size("night"), (1080, 1920))
        self.assertEqual(
            kit_a.template_path("red_promo"), os.path.join(self.dir_a, "red.html")
        )
        self.assertEqual(
            kit_b.template_path("night"), os.path.join(self.dir_b, "night.html")
        )
        self.assertIn("A-", kit_a.read_template("red_promo"))
        self.assertIn("B-", kit_b.read_template("night"))
        self.assertEqual(len(kit_a.template_digest("red_promo")), 8)
        self.assertNotEqual(
            kit_a.template_digest("red_promo"), kit_b.template_digest("night")
        )

        self.assertEqual(kit_a.preview_style_key("红色"), "red_promo")
        self.assertEqual(kit_a.preview_style_key("不存在"), "")
        self.assertEqual(
            kit_a.builtin_preview_path("red_promo"),
            os.path.join(self.preview_a, "red_promo.png"),
        )
        self.assertEqual(
            kit_b.builtin_preview_path("night"),
            os.path.join(self.preview_b, "night.png"),
        )
        self.assertEqual(kit_a.builtin_preview_path("../etc"), "")
        self.assertTrue(
            kit_a.builtin_preview_data_uri("red_promo").startswith("data:image/png;base64,")
        )
        self.assertTrue(
            kit_b.builtin_preview_data_uri("night").startswith("data:image/png;base64,")
        )
        self.assertEqual(kit_a.builtin_preview_data_uri("missing"), "")

        html_a = kit_a.build_poster_html(
            {"tag": "a"}, replacements_builder=_replacements, style_name="红色"
        )
        html_b = kit_b.build_poster_html(
            {"tag": "b"}, replacements_builder=_replacements, style_name="night"
        )
        self.assertEqual(html_a, "<html>A-<p>rows:a</p>-red_promo</html>")
        self.assertEqual(html_b, "<html>B-<p>rows:b</p>-night</html>")
        selection = kit_a.select_style("红色")
        self.assertFalse(selection.is_custom)
        self.assertEqual(selection.style_key, "red_promo")
        self.assertEqual((selection.width, selection.height), (1080, 1440))
        self.assertEqual(selection.template_digest, kit_a.template_digest("red_promo"))

    def test_custom_template_uses_provider_dir_and_spec_dimensions(self):
        _write(self.dir_a, "red.html", "<html>A-{{rows_html}}</html>")
        kit_a = register_poster(self._spec_a())
        register_poster(self._spec_b())
        provider_dir_a = kit_a.provider_dir(self.root)
        custom_html = "<div class='c'>{{title}}{{rows_html}}</div>"
        saved = kit_a.save_custom_style(
            provider_dir_a,
            name="手绘便当",
            html=custom_html,
            width=1080,
            height=1920,
        )
        self.assertEqual(saved["name"], "手绘便当")
        self.assertEqual(kit_a.list_custom_styles(provider_dir_a)[0]["name"], "手绘便当")
        resolved = kit_a.resolve_custom_style("手绘便当", provider_dir_a)
        self.assertIsNotNone(resolved)
        self.assertEqual((resolved["width"], resolved["height"]), (1080, 1920))
        # 内置风格名优先按内置解析，不会被自定义模板覆盖
        self.assertIsNone(kit_a.resolve_custom_style("红色", provider_dir_a))
        selection = kit_a.select_style("手绘便当", provider_dir=provider_dir_a)
        self.assertTrue(selection.is_custom)
        self.assertEqual((selection.width, selection.height), (1080, 1920))
        self.assertEqual(selection.background_path, "")
        html = kit_a.build_poster_html(
            {"tag": "x"},
            replacements_builder=_replacements,
            style_name="手绘便当",
            provider_dir=provider_dir_a,
        )
        self.assertEqual(html, "<div class='c'>T<p>rows:x</p></div>")
        # 其他内容源的专属目录看不到这份模板
        provider_dir_b = kit_a.provider_dir(self.root) + "_other"
        self.assertEqual(kit_a.list_custom_styles(provider_dir_b), [])
        self.assertTrue(kit_a.delete_custom_style(provider_dir_a, "手绘便当"))


class TemplateStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_key_normalization_and_fallback(self):
        _write(self.dir, "a.html", "AAA")
        _write(self.dir, "b.html", "BBB")
        store = TemplateStore(self.dir, {"a": "a.html", "b": "b.html"}, "missing")
        self.assertEqual(store.default_key, "a")
        self.assertEqual(store.keys, ("a", "b"))
        self.assertTrue(store.has_key("b"))
        self.assertFalse(store.has_key("c"))
        self.assertEqual(store.path("b"), os.path.join(self.dir, "b.html"))
        self.assertEqual(store.path("c"), os.path.join(self.dir, "a.html"))
        self.assertEqual(store.read_text("b"), "BBB")
        self.assertEqual(len(store.digest("a")), 8)

    def test_missing_file_falls_back_to_default_template(self):
        _write(self.dir, "a.html", "AAA")
        store = TemplateStore(self.dir, {"a": "a.html", "b": "gone.html"}, "a")
        self.assertEqual(store.path("b"), os.path.join(self.dir, "a.html"))
        self.assertEqual(TemplateStore("", {}, "").path("a"), "")

    def test_render_placeholders_replaces_known_and_keeps_unknown(self):
        out = render_placeholders(
            "<b>{{title}}</b>{{rows_html}}{{unknown}}", {"title": "标题"}
        )
        self.assertEqual(out, "<b>标题</b>{{rows_html}}{{unknown}}")
        self.assertEqual(render_placeholders("{{a}}", None), "{{a}}")
        self.assertEqual(render_placeholders(None, {"a": "1"}), "")


class CustomStyleRulesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.provider_dir = self.tmp.name
        self.policy = CustomStylePolicy(
            allowed_placeholders=frozenset({"rows_html", "title"}),
            max_styles=2,
            reserved_name_resolver=lambda name: (
                "builtin" if str(name or "").strip() == "内置风" else ""
            ),
        )
        self.html = "<div class='t'>{{title}}{{rows_html}}</div>"

    def tearDown(self):
        self.tmp.cleanup()

    def _save(self, name="自定义一", html=None, **extra):
        return poster_custom.save_style(
            self.provider_dir,
            name=name,
            html=self.html if html is None else html,
            policy=self.policy,
            **extra,
        )

    def test_key_format_and_placeholder_whitelist(self):
        saved = self._save()
        self.assertRegex(saved["key"], r"^custom_[a-z0-9]+$")
        self.assertEqual(saved["key"], poster_custom.compute_key("自定义一"))
        bad = "{{title}}{{rows_html}}{{unknown}}<div>{{rows_html}}</div>"
        with self.assertRaises(CustomStyleError) as ctx:
            self._save(name="含未知占位符", html=bad)
        self.assertIn("{{unknown}}", ctx.exception.message)
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(CustomStyleError) as ctx:
            self._save(name="缺少行占位符", html="{{title}}<div>x</div>")
        self.assertIn("{{rows_html}}", ctx.exception.message)
        # 越权占位符：策略里不存在
        strict_policy = CustomStylePolicy(
            allowed_placeholders=frozenset({"rows_html"}),
        )
        with self.assertRaises(CustomStyleError) as ctx:
            poster_custom.save_style(
                self.provider_dir,
                name="越权占位符",
                html="{{title}}{{rows_html}}",
                policy=strict_policy,
            )
        self.assertIn("{{title}}", ctx.exception.message)

    def test_builtin_name_conflict_uses_reserved_name_resolver(self):
        with self.assertRaises(CustomStyleError) as ctx:
            self._save(name="内置风")
        self.assertIn("风格名称与内置风格冲突", ctx.exception.message)
        with self.assertRaises(CustomStyleError) as ctx:
            self._save(name="")
        self.assertIn("风格名称不能为空", ctx.exception.message)

    def test_max_styles_overwrite_and_delete(self):
        self._save(name="自定义一")
        self._save(name="自定义二")
        with self.assertRaises(CustomStyleError) as ctx:
            self._save(name="自定义三")
        self.assertIn("自定义风格数量已达上限（2 个）", ctx.exception.message)
        # 上限内同名覆盖仍允许，且保留 created_at
        overwritten = self._save(name="自定义一", html="<div>{{rows_html}}v2</div>")
        self.assertEqual(overwritten["name"], "自定义一")
        names = [
            item["name"]
            for item in poster_custom.list_styles(self.provider_dir, policy=self.policy)
        ]
        self.assertEqual(names, ["自定义一", "自定义二"])
        self.assertTrue(
            poster_custom.delete_style(self.provider_dir, "自定义一", policy=self.policy)
        )
        self.assertFalse(
            poster_custom.delete_style(self.provider_dir, "自定义一", policy=self.policy)
        )
        self.assertEqual(
            [
                item["name"]
                for item in poster_custom.list_styles(self.provider_dir, policy=self.policy)
            ],
            ["自定义二"],
        )

    def test_size_limit_returns_413_and_dimensions_follow_policy(self):
        small_policy = CustomStylePolicy(
            allowed_placeholders=frozenset({"rows_html"}),
            max_html_bytes=16,
        )
        with self.assertRaises(CustomStyleError) as ctx:
            poster_custom.save_style(
                self.provider_dir,
                name="过大模板",
                html="<div>" + "{{rows_html}}" + "x" * 64 + "</div>",
                policy=small_policy,
            )
        self.assertEqual(ctx.exception.status_code, 413)
        with self.assertRaises(CustomStyleError) as ctx:
            self._save(width=1234, height=5678)
        self.assertIn("不支持的画布尺寸", ctx.exception.message)
        saved = self._save(name="方图", width=1080, height=1080)
        self.assertEqual((saved["width"], saved["height"]), (1080, 1080))
        self.assertEqual(poster_custom.resolve_dimensions(policy=self.policy), (1080, 1440))


class OilPriceSpecWiringTest(unittest.TestCase):
    def test_oil_poster_spec_matches_existing_assets(self):
        spec = poster_kit.build_poster_spec()
        self.assertEqual(spec.provider_id, "oil_price")
        self.assertEqual(spec.route_base, "poster/oil_price")
        self.assertEqual(spec.legacy_route_prefixes, ("oil-price",))
        self.assertEqual(spec.template_dir, poster_html._TEMPLATE_DIR)
        self.assertTrue(
            spec.preview_dir.endswith(os.path.join("views", "config", "poster_previews"))
        )
        self.assertEqual(len(spec.default_styles), len(params.DEFAULT_GEN_STYLES))
        self.assertEqual(
            [item["name"] for item in spec.default_styles],
            [item["name"] for item in params.DEFAULT_GEN_STYLES],
        )
        # 唯一内置风格：预览白名单 / full_page 自适应高度模板都只有 oil_board
        self.assertEqual(spec.allowed_preview_keys, ("oil_board",))
        self.assertEqual(spec.full_page_keys, ("oil_board",))
        self.assertEqual(spec.default_style_key, "oil_board")
        self.assertEqual(dict(spec.template_files), {"oil_board": "oil_board.html"})
        self.assertEqual(dict(spec.template_sizes), {"oil_board": (750, 750)})
        self.assertEqual(spec.canvas_size, (1080, 1440))
        kit = PosterKit(spec)
        self.assertEqual(len(kit.default_styles()), 1)
        self.assertIn("油价牌价", kit.builtin_style_names())
        self.assertIn("oil_board", kit.builtin_style_names())
        for legacy in ("手账种草风", "红色促销", "red_promo"):
            self.assertNotIn(legacy, kit.builtin_style_names())


if __name__ == "__main__":
    unittest.main()
