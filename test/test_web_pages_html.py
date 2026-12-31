import os
import unittest

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE_PATH = os.path.join(PLUGIN_ROOT, "views", "config", "index.html")

REGEX_PRECEDERS = set("(,=:[!&|?{};+-*%^~<>")


def read_page():
    with open(PAGE_PATH, "r", encoding="utf-8") as fh:
        return fh.read()


def last_script(html):
    start = html.rfind("<script>")
    end = html.rfind("</script>")
    if start < 0 or end < 0 or end <= start:
        raise AssertionError("未找到内联 <script> 块")
    return html[start + len("<script>") : end]


def _blank(chunk):
    return "".join("\n" if c == "\n" else " " for c in chunk)


def strip_js_literals(code):
    """把 JS 中的字符串、注释、正则字面量替换为空格（保留换行）。"""
    out = []
    i = 0
    n = len(code)
    prev_sig = ""
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            j = code.find("\n", i)
            if j < 0:
                j = n
            out.append(_blank(code[i:j]))
            i = j
            continue
        if ch == "/" and nxt == "*":
            j = code.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(_blank(code[i:j]))
            i = j
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            j = i + 1
            while j < n:
                c = code[j]
                if c == "\\":
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                j += 1
            out.append(_blank(code[i:j]))
            i = j
            prev_sig = quote
            continue
        if ch == "/" and (prev_sig == "" or prev_sig in REGEX_PRECEDERS):
            j = i + 1
            in_class = False
            while j < n:
                c = code[j]
                if c == "\\":
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    j += 1
                    break
                elif c == "\n":
                    break
                j += 1
            out.append(_blank(code[i:j]))
            i = j
            prev_sig = "/"
            continue
        out.append(ch)
        if not ch.isspace():
            prev_sig = ch
        i += 1
    return "".join(out)


def assert_balanced(code):
    stripped = strip_js_literals(code)
    pairs = {")": "(", "}": "{", "]": "["}
    opens = set(pairs.values())
    stack = []
    for idx, ch in enumerate(stripped):
        if ch in opens:
            stack.append((ch, idx))
        elif ch in pairs:
            if not stack or stack[-1][0] != pairs[ch]:
                raise AssertionError(f"脚本括号不匹配：位置 {idx} 的 {ch!r} 无法配对")
            stack.pop()
    if stack:
        ch, idx = stack[-1]
        raise AssertionError(f"脚本括号未闭合：位置 {idx} 的 {ch!r}")


class ConfigPagesHtmlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read_page()
        cls.script = last_script(cls.html)

    def test_loaders_defined_and_routed(self):
        for name in ("loadSubscriptions", "loadLogs", "loadStats"):
            self.assertRegex(self.script, rf"function\s+{name}\s*\(")
            self.assertRegex(self.script, rf"await\s+{name}\s*\(\s*seq\s*\)")
        self.assertIn('r.name === "subscriptions"', self.script)
        self.assertIn('r.name === "logs"', self.script)
        self.assertIn('r.name === "stats"', self.script)

    def test_api_endpoints_referenced(self):
        for endpoint in (
            "subscriptions/list",
            "subscriptions/manage",
            "delivery/logs",
            "delivery/log-image",
            "delivery/retry",
            "stats/overview",
        ):
            self.assertIn(endpoint, self.script)

    def test_route_cache_log_image_and_debounce_contracts(self):
        for token in (
            "routeCache = new Map()",
            "routeKeyFor(",
            "routeCacheGet(",
            "routeCacheSet(",
            "routeCacheInvalidate(",
            "pulseRouteEnter(cached)",
            "logImageCache = new Map()",
            "logImageLoading = new Set()",
            "logPreviewImageHtml(",
            "ensureLogPreviewImage(",
            "picker._searchTimer",
            "}, 150);",
        ):
            self.assertIn(
                token, self.script, f"缺少路由缓存/日志图片按需加载/防抖实现：{token}"
            )
        # 内容源详情页复用 sessionsCache，不再无条件直连 sessions/list
        detail = self._script_slice(
            "async function loadProviderDetail", "// ---------------- 订阅管理"
        )
        self.assertIn("await loadSessions()", detail)
        self.assertNotIn("sessions/list", detail)
        # 刷新 / 写操作清理对应路由缓存
        self.assertIn(
            'routeCacheInvalidate("settings")',
            self._script_slice(
                "async function loadSettings", "// ---------------- 内容源列表"
            ),
        )
        self.assertIn(
            'routeCacheInvalidate("logs")',
            self._script_slice("function reloadLogs", "async function loadLogs"),
        )
        self.assertIn(
            'routeCacheInvalidate("stats")',
            self._script_slice("function reloadStats", "async function loadStats"),
        )
        self.assertIn(
            'routeCacheInvalidate("subscriptions")',
            self._script_slice("async function subManageAndReload", "function onSubClick"),
        )
        self.assertIn(
            'routeCacheInvalidate("settings")',
            self._script_slice("function bindPosterEngine", "async function loadSettings"),
        )
        # 缓存命中时不播动画、不强制回流
        pulse = self._script_slice("function pulseRouteEnter", "async function route")
        self.assertIn("if (cached)", pulse)
        self.assertIn("void app.offsetWidth", pulse)

    def test_required_copy_and_actions_present(self):
        for text in (
            "批量暂停",
            "批量恢复",
            "统一时刻",
            "批量退订",
            "暂停主体",
            "恢复主体",
            "失败原因",
            "失败原因 TOP",
            "重试",
            "成功率",
            "近 7 天",
            "今日投递",
            "订阅概览",
            "暂无订阅记录",
            "没有符合条件的订阅",
            "暂无投递记录",
            "没有符合条件的投递记录",
            "暂无失败记录",
        ):
            self.assertIn(text, self.html, f"缺少文案或操作：{text}")

    def test_placeholder_copy_removed(self):
        self.assertNotIn("将在 M2–M5 里程碑接入", self.html)
        self.assertNotIn("将在调度与投递阶段接入", self.html)
        self.assertNotIn("renderPlaceholder", self.html)

    def test_script_brackets_balanced(self):
        stripped = strip_js_literals(self.script)
        self.assertEqual(len(stripped), len(self.script))
        assert_balanced(self.script)

    def test_no_forbidden_apis_in_script(self):
        for forbidden in ("</body>", "window.confirm(", "alert(", "prompt("):
            self.assertNotIn(forbidden, self.script, f"脚本中不应出现：{forbidden}")

    def test_secondary_confirm_without_native_dialog(self):
        self.assertIn("armConfirm", self.script)
        self.assertNotIn("window.confirm", self.html)

    def test_existing_views_preserved(self):
        for token in (
            "平台设置",
            "内容源",
            "providers/config/get",
            "providers/test-send",
            "testSendBtn",
        ):
            self.assertIn(token, self.html, f"原有页面元素缺失：{token}")

    def test_new_styles_present(self):
        for token in (
            ".table-wrap",
            ".data-table",
            ".pager",
            ".stat-grid",
            ".stat-card",
            ".rate-bar",
            ".rate-fill",
            ".bar-chart",
            ".bar-col",
            ".bar-stack",
            ".bar-seg",
            ".batch-bar",
            ".sub-card",
            ".item-row",
            ".item-cancelled",
            ".err-text",
            'input[type="date"]',
        ):
            self.assertIn(token, self.html, f"缺少样式：{token}")

    def test_subscription_items_filter_present(self):
        for token in ("subItemsFilter", "has_items", "有订阅项", "无订阅项", "全部主体"):
            self.assertIn(token, self.html, f"缺少订阅项筛选实现：{token}")
        self.assertIn('id="subItemsFilter"', self.html)
        self.assertIn('aria-label="订阅项筛选"', self.html)

    def test_shared_pager_helper_used_everywhere(self):
        self.assertRegex(self.script, r"function\s+pagerHtml\s*\(")
        self.assertRegex(self.script, r"function\s+pagerTarget\s*\(")
        self.assertGreaterEqual(self.script.count("pagerHtml("), 4)
        for token in (
            "data-pager=",
            "pager_prev",
            "pager_next",
            'scope: "logs"',
            'scope: "subs"',
            'scope: "subitems:"',
        ):
            self.assertIn(token, self.script, f"缺少公共分页实现：{token}")
        self.assertNotIn('data-action="prev_page"', self.script)
        self.assertNotIn('data-action="next_page"', self.script)

    def test_subscription_pagination_state_and_params(self):
        self.assertRegex(self.script, r"SUB_ITEMS_PAGE_SIZE\s*=\s*5")
        self.assertIn("subItemPages", self.script)
        self.assertIn("subPageClampRetry", self.script)
        self.assertIn("page: subFilters.page", self.script)
        self.assertIn("page_size: subFilters.page_size", self.script)
        self.assertIn("items.slice(", self.script)
        for token in ('unit: "个主体"', 'unit: "项"', 'unit: "条"'):
            self.assertIn(token, self.script, f"缺少分页单位：{token}")
        for token in ('has_items: "has", page: 1, page_size: 10', "subFilters.page = 1"):
            self.assertIn(token, self.script, f"缺少分页筛选状态：{token}")

    def test_cancelled_item_states_present(self):
        for token in (
            "cancelled",
            "status_label",
            "已退订于",
            "退订",
            "有效",
            "cancelled_item_count",
            "cancelled_items",
            ".item-cancelled",
            "当前没有有订阅项的订阅主体",
            "没有无订阅项的订阅主体",
        ):
            self.assertIn(token, self.html, f"缺少退订状态展示：{token}")
        self.assertIn('data-action="delete_item"', self.script)

    def test_subscription_item_edit_and_purge_actions(self):
        for token in (
            "subscriptions/item/get",
            "update_item",
            "purge_items",
            "#/subscriptions/item/",
            "subscription_edit",
            "loadSubscriptionEdit",
            'data-action="edit_item"',
            'data-action="purge_item"',
        ):
            self.assertIn(token, self.script, f"缺少订阅项配置/删除实现：{token}")
        self.assertIn('r.name === "subscription_edit"', self.script)
        self.assertIn('route.name === "subscription_edit"', self.script)
        self.assertIn("已删除退订记录", self.script)

    def test_purge_item_uses_arm_confirmation(self):
        self.assertIn("确认删除", self.script)
        self.assertRegex(
            self.script,
            r'action === "purge_item"[\s\S]{0,400}?armConfirm\(btn, "确认删除',
        )
        self.assertNotIn("window.confirm(", self.script)

    def test_edit_item_jumps_to_config_page(self):
        self.assertRegex(
            self.script,
            r'action === "edit_item"[\s\S]{0,200}?#/subscriptions/item/',
        )

    def test_subscription_rename_inline_editor_without_native_dialog(self):
        for token in (
            'data-action="rename_sub"',
            "rename_sub_save",
            "rename_sub_cancel",
            "rename_subscription",
            "data-sub-rename-input",
            'maxlength="40"',
            "给这个会话起个备注",
            "openSubRename",
            "submitSubRename",
            "cancelSubRename",
            "onSubRenameKeydown",
            "onSubRenameInput",
            "sub-rename-row",
            "sub-rename-err",
            "备注长度不能超过 40 个字",
            "已保存备注",
            "已清除备注",
            "Enter",
            "Escape",
        ):
            self.assertIn(token, self.html, f"缺少订阅备注内联编辑实现：{token}")
        card = self._script_slice(
            "function subscriptionCardHtml", "function renderSubscriptionsPage"
        )
        self.assertIn('data-action="rename_sub"', card)
        self.assertIn("subRenameId === subId", card)
        self.assertIn("sub-rename-row", card)
        self.assertIn('maxlength="40"', card)
        self.assertIn("给这个会话起个备注", card)
        self.assertIn("subRenameDraft", card)
        self.assertIn("subRenameError", card)
        # 有备注时标题旁显示灰色「备注」标签
        self.assertIn("sub-note-tag", card)
        self.assertIn('<span class="chip gray sub-note-tag">备注</span>', card)
        click = self._script_slice(
            "function onSubClick", "// ---------------- 修改订阅配置"
        )
        for token in (
            'action === "rename_sub"',
            "openSubRename",
            'action === "rename_sub_save"',
            "submitSubRename",
            'action === "rename_sub_cancel"',
            "cancelSubRename",
        ):
            self.assertIn(token, click)
        rename = self._script_slice(
            "// ---------------- 订阅主体备注（内联编辑）",
            "// ---------------- 修改订阅配置",
        )
        # 保存成功后缓存失效并重新渲染
        self.assertIn('routeCacheInvalidate("subscriptions")', rename)
        self.assertIn('action: "rename_subscription"', rename)
        self.assertIn("reloadSubscriptions()", rename)
        # Enter 保存 / Esc 取消
        self.assertIn('e.key === "Enter"', rename)
        self.assertIn('e.key === "Escape"', rename)
        # 备注编辑不使用原生对话框
        for forbidden in (
            "window.prompt",
            "window.confirm(",
            "window.alert(",
            "prompt(",
            "alert(",
            "confirm(",
        ):
            self.assertNotIn(forbidden, rename)
        self.assertNotIn("window.prompt", self.html)
        self.assertNotIn("window.alert", self.html)

    def test_subscription_edit_page_elements(self):
        for token in (
            "修改订阅配置",
            "订阅参数",
            "推送调度",
            "editSaveBtn",
            "editFrequency",
            "editWeekdays",
            "editTime",
            "editStatus",
            "保存配置",
            "← 返回列表",
            "仅每周推送时生效，至少选一天",
            "24 小时制 HH:MM，如 08:30",
            "时间格式应为 HH:MM",
            "请至少选择一项",
            "data-param=",
            "data-ptype=",
            "data-weekday=",
            "weekday-checks",
        ):
            self.assertIn(token, self.html, f"缺少订阅配置页实现：{token}")
        self.assertIn("已保存订阅配置", self.script)
        self.assertIn('data-action="edit_item" data-id=', self.script)

    def test_subscription_edit_multi_select_support(self):
        for token in (
            "isMulti",
            "check-group-title",
            "check-group-options",
            "data-opt",
            'data-ptype="multiselect"',
            "播报类型与省份支持多选",
            "同一条订阅项会按「类型 × 省份」分别推送（调价公告只推送一条）",
            "已保存订阅配置",
        ):
            self.assertIn(token, self.html, f"缺少订阅多选实现：{token}")
        self.assertNotIn("subscribe_multi", self.html)
        field = self._script_slice(
            "function editParamFieldHtml", "function editFrequencyOptionsHtml"
        )
        self.assertIn('ptype === "multiselect"', field)
        self.assertIn("editOptionBox", field)
        self.assertNotIn("p.subscribe_multi", field)
        collect = self._script_slice(
            "function collectEditParams", "async function loadSubscriptionEdit"
        )
        self.assertIn('ptype === "multiselect"', collect)
        self.assertIn("input[data-opt]:checked", collect)
        self.assertNotIn("p.subscribe_multi", collect)
        edit = self._script_slice(
            "function renderSubscriptionEdit", "// ---------------- 投递日志"
        )
        self.assertIn("hasMulti", edit)
        self.assertIn("已保存订阅配置", edit)
        self.assertNotIn("res.created", edit)
        self.assertNotIn("res.skipped", edit)

    def _script_slice(self, start_marker, end_marker):
        start = self.script.find(start_marker)
        self.assertGreaterEqual(start, 0, f"未找到脚本片段起点：{start_marker}")
        end = self.script.find(end_marker, start)
        self.assertGreater(end, start, f"未找到脚本片段终点：{end_marker}")
        return self.script[start:end]

    def test_subscription_cards_collapsed_by_default(self):
        for token in (
            "expandedSubs",
            "toggle_sub",
            "toggleSubExpanded",
            'data-sub-toggle="1"',
            "sub-toggle-btn",
            "sub-chevron",
            "sub-collapsed-hint",
            "sub-body",
            "aria-expanded",
            ".sub-card.expanded",
            "@keyframes subExpand",
        ):
            self.assertIn(token, self.html, f"缺少订阅卡片折叠实现：{token}")
        self.assertIn("let expandedSubs = new Set();", self.script)
        card = self._script_slice(
            "function subscriptionCardHtml", "function renderSubscriptionsPage"
        )
        self.assertIn("expandedSubs.has(subId)", card)
        self.assertIn('expanded ? "expanded" : "collapsed"', card)
        self.assertIn('data-action="toggle_sub"', card)
        self.assertIn("aria-expanded", card)
        branch = card.find("else if (!expanded)")
        hint = card.find("sub-collapsed-hint")
        item_list = card.find("item-list")
        self.assertGreater(branch, 0)
        self.assertGreater(hint, branch)
        self.assertLess(hint, item_list)
        click = self._script_slice(
            "function onSubClick", "// ---------------- 修改订阅配置"
        )
        self.assertIn('action === "toggle_sub"', click)
        self.assertIn("[data-sub-toggle]", click)
        self.assertIn('action === "pause_subscription"', click)
        self.assertIn('document.querySelector("#subPage .sub-card.expanded")', self.script)

    def test_subscriptions_head_removed_refresh_but_logs_and_stats_keep_it(self):
        subs = self._script_slice(
            "function renderSubscriptionsPage", "function onSubChange"
        )
        self.assertNotIn('data-action="refresh"', subs)
        self.assertNotIn(">刷新<", subs)
        logs = self._script_slice("function renderLogsPage", "function bindLogControls")
        self.assertIn('data-action="refresh"', logs)
        self.assertIn(">刷新<", logs)
        stats = self._script_slice("function renderStatsPage", "function onStatsClick")
        self.assertIn('data-action="refresh"', stats)
        self.assertIn(">刷新<", stats)

    def test_logs_content_preview_column_and_popover(self):
        for token in (
            "logPreviewPop",
            "log-preview-pop",
            "log-preview-head",
            "log-preview-title",
            "preview-text",
            "preview-img",
            "preview-hint",
            "data-log-preview",
            "log-content-preview",
            "content_preview",
            "content_text",
            "content_image",
            "has_image",
            "data:image/",
            "消息内容",
            "暂无内容快照",
            "图片不可用",
            "mouseenter",
            "mouseleave",
            "Escape",
            "@keyframes popIn",
        ):
            self.assertIn(token, self.html, f"缺少投递日志内容预览实现：{token}")
        self.assertIn('id="logPreviewPop"', self.html)
        self.assertIn("<th>消息内容</th>", self.script)
        row = self._script_slice("function logRowHtml", "function renderLogsPage")
        self.assertIn("data-log-preview", row)
        self.assertIn("logHasPreview(log)", row)
        self.assertLess(row.find("data-log-preview"), row.find('<span class="chip '))
        self.assertIn('img.indexOf("data:image/") === 0', self.script)
        self.assertIn("logPreviewPopHtml", self.script)
        self.assertIn("positionLogPreview", self.script)
        self.assertIn("hideLogPreview", self.script)

    def test_session_picker_inline_tags_and_remove(self):
        for token in (
            "picker-head",
            "picker-selected-inline",
            "picker-selected-empty",
            "未选择会话",
            "picker-tag",
            "picker-tag-label",
            "picker-tag-x",
            "data-picker-remove",
            ".session-picker:focus-within",
            ".picker-tag-x:hover",
        ):
            self.assertIn(token, self.html, f"缺少会话黑名单选择器改版实现：{token}")
        self.assertIn(
            '<div class="picker-selected picker-selected-inline" data-picker-selected></div>',
            self.script,
        )
        self.assertNotIn('<div class="picker-selected" data-picker-selected>', self.script)
        self.assertIn('data-picker-remove="', self.script)
        self.assertIn('closest("[data-picker-remove]")', self.script)
        self.assertIn("selected.delete(umo)", self.script)
        self.assertNotIn(
            ".session-picker.collapsible.collapsed [data-picker-selected]", self.html
        )
        self.assertIn(
            ".session-picker.collapsible.collapsed .picker-selected { margin-top: 0; }",
            self.html,
        )

    def test_objects_editor_multi_style_ui(self):
        for token in (
            "objects-editor",
            "object-card",
            "object-card-head",
            "object-card-actions",
            "objects-empty",
            "data-obj-add",
            "data-obj-remove",
            'data-obj-key="name"',
            'data-obj-key="prompt"',
            'data-obj-key="enabled"',
            "objectCardHtml",
            "objectsEditorHtml",
            "normalizeObjectItems",
            "refreshObjectsEmpty",
            "initObjectsEditors",
            "＋ 添加风格",
            "未配置时使用内置风格",
            "风格提示词",
            "风格提示词：描述海报视觉风格（配色、版式、元素等），无需写消息正文",
            "仅描述视觉风格（配色、版式、元素等）；播报正文由系统自动带入提示词",
        ):
            self.assertIn(token, self.html, f"缺少多风格对象编辑器实现：{token}")
        self.assertIn('if (typ === "objects")', self.script)
        self.assertIn("return objectsEditorHtml(f, value);", self.script)
        self.assertIn('data-type="objects"', self.script)
        self.assertIn("data-object-item", self.script)
        self.assertGreaterEqual(self.script.count("initObjectsEditors(app);"), 2)

    def test_priority_list_widget_and_animations(self):
        for token in (
            ".prio-list",
            ".prio-row",
            ".prio-row.is-moved",
            ".prio-row.is-new",
            ".prio-row.is-removing",
            ".prio-idx",
            ".prio-actions",
            ".prio-chip",
            "transition: transform .18s ease, background-color .18s ease, opacity .18s ease, box-shadow .18s ease",
            "inset 3px 0 0 var(--btn)",
            "translateX(12px)",
            "translateY(-4px)",
            "已选来源（越靠前越优先）",
            "可添加来源",
            "data-prio-row",
            "data-prio-value",
            "data-prio-options",
            "data-prio-add",
            "data-prio-move",
            "data-prio-remove",
            'data-type="priority_list"',
            'widget === "priority_list"',
            "priorityListHtml",
            "priorityListInnerHtml",
            "refreshPriorityList",
            "addPriorityRow",
            "movePriorityRow",
            "removePriorityRow",
            "initPriorityLists",
            "getBoundingClientRect().top",
            "translateY(",
            "is-moved",
            "is-new",
            "is-removing",
        ):
            self.assertIn(token, self.html, f"缺少优先级排序控件实现：{token}")
        self.assertIn("return priorityListHtml(f, value);", self.script)
        self.assertGreaterEqual(self.script.count("initPriorityLists(app);"), 2)
        # 读取按 DOM 行顺序返回字符串数组
        self.assertIn('querySelectorAll("[data-prio-row]")', self.script)
        self.assertIn("data-prio-value", self.script)

    def test_hint_url_linkified(self):
        for token in (
            "function hintHtml",
            'target="_blank"',
            'rel="noopener noreferrer"',
            "https?:\\/\\/",
            "hintHtml(f.hint)",
            "hintHtml(p.hint)",
        ):
            self.assertIn(token, self.script, f"缺少 hint 链接化实现：{token}")
        self.assertNotIn("esc(f.hint)", self.script)
        self.assertNotIn("esc(p.hint)", self.script)
        # 转义后再包链接：只允许安全属性，不接受未转义 HTML
        self.assertIn("const safe = esc(url);", self.script)

    def test_external_link_open_fallback(self):
        # 插件页在受限 iframe 内，新标签页会被浏览器拦掉：点击必须走「先尝试打开 → 复制链接 → 兜底弹窗」
        for token in (
            "function bindExternalLinks",
            "function openExternalUrl",
            "function copyTextToClipboard",
            "function legacyCopyText",
            "function showExtLinkToast",
            "function openExtLinkDialog",
            "function closeExtLinkDialog",
            't.closest("a[href]")',
            'window.open(url, "_blank")',
            "已复制链接，请粘贴到浏览器新标签页打开",
            "在浏览器中打开链接",
            'data-ext-link="1"',
        ):
            self.assertIn(token, self.script, f"缺少外链兜底实现：{token}")
        self.assertIn("bindExternalLinks();", self.script)
        self.assertIn("ext-link-toast", self.html)
        ext = self._script_slice("function openExternalUrl", "function bindExternalLinks")
        self.assertIn("copyTextToClipboard(url)", ext)
        self.assertIn("showExtLinkToast(url)", ext)
        self.assertIn("openExtLinkDialog(url)", ext)
        # 只接管 http(s) 外链，站内 hash 链接不受影响
        handler = self._script_slice("function bindExternalLinks", "function setStatus")
        self.assertIn("/^https?:\\/\\//i.test(href)", handler)
        self.assertIn("e.preventDefault();", handler)

    def test_poster_engine_card_and_polling(self):
        for token in (
            "HTML 渲染引擎（Chromium）",
            "推送中心的 HTML 模板渲染能力",
            "需要 Playwright + Chromium",
            "安装由你手动点击触发，不会自动下载",
            "依赖该能力的内容源会自动回退到各自的兜底渲染",
            "卸载插件时会自动清理已下载的引擎文件",
            "下载并安装渲染引擎",
            "重新安装 / 修复",
            "安装中…",
            "删除已下载组件",
            "HTML 渲染已启用；不可用时自动回退内容源兜底",
            "未安装（使用内容源自带兜底渲染）",
            "已安装",
            "未安装",
            "安装中",
            "不完整",
            "失败",
            "Playwright 组件已装好，Chromium 浏览器未完成",
            "重试只补缺失阶段",
            "posterEngineCard",
            "posterEngineInstallBtn",
            "posterEngineRemoveBtn",
            "posterEngineStatus",
            "posterEngineLog",
            'data-action="engine_install"',
            'data-action="engine_remove"',
            "posterEngineCardHtml",
            "renderPosterEngine",
            "refreshPosterEngine",
            "scheduleEnginePoll",
            "stopEnginePolling",
            "bindPosterEngine",
            "poster-engine/status",
            "poster-engine/mirrors",
            "poster-engine/install",
            "poster-engine/remove",
            "posterEnginePypiMirror",
            "posterEngineChromiumMirror",
            "posterEngineProbeBtn",
            "posterEngineMirrorResults",
            "posterEngineStages",
            "engine-stage-row",
            "engine-stage-head",
            "engine-stage-name",
            "engine-stage-pct",
            "engine-stage-text",
            "engine-stage-foot",
            "engine-stage-retry",
            "data-engine-stage",
            "data-stage-chip",
            "data-stage-bar",
            "data-stage-fill",
            "data-stage-pct",
            "data-stage-text",
            "data-stage-retry",
            "ENGINE_STAGE_DEFS",
            "ENGINE_STAGE_STATE_LABELS",
            "engineStageRowHtml",
            "engineStagesPayload",
            "renderEngineStages",
            "等待中",
            "进行中",
            "已跳过",
            "已完成",
            "组件",
            "浏览器",
            "force: force",
            "push_hub_engine_mirrors",
            "chromium_mirror",
            "engine-mirror-row",
            "engine-mirror-section",
            "engine-mirror-summary",
            "engine-mirror-chips",
            "engine-mirror-chip",
            "data-cs-mode",
            "engineMirrorShortLabel",
            "engineMirrorReason",
            "renderEngineMirrorResults",
            "延迟检测",
            "检测镜像延迟",
            "延迟结果仅供参考",
            "engineLinesText",
            "armConfirm",
            "setTimeout",
            "1800",
            ".engine-progress",
            ".engine-log",
            ".btn[hidden]",
        ):
            self.assertIn(token, self.html, f"缺少渲染引擎卡片/轮询实现：{token}")
        # 文案已通用化：不再出现油价 / Pillow 专指描述
        self.assertNotIn("Pillow", self.html)
        self.assertNotIn("海报渲染引擎（Chromium）", self.html)
        self.assertNotIn("内置 5 套 Pillow", self.html)
        # 旧版探测结果（长 URL 列表 + 红字噪声 + 重复 stage）已移除
        self.assertNotIn("mm-url", self.html)
        self.assertNotIn("当前步骤：", self.script)
        self.assertNotIn("（主机可达）", self.html)
        # 旧版单条进度条 / 长错误重复展示已替换为组件 / 浏览器两条独立进度
        self.assertNotIn("posterEngineProgressWrap", self.html)
        self.assertNotIn("posterEngineStage\"", self.html)
        # 配置页不再提供 Node 路径相关 UI（后端端点保留）
        for removed in (
            "posterEngineNodePath",
            "posterEngineNodePathBtn",
            "posterEngineNodePathHint",
            "Node 路径（可选）",
            "loadPosterNodePath",
            "engine_node_path",
            "engine-node-",
            "poster-engine/node-path",
        ):
            self.assertNotIn(removed, self.html, f"已移除的 Node 路径 UI 仍存在：{removed}")
        # 性能约束：引擎区域不引入毛玻璃模糊
        self.assertNotIn("backdrop-filter", self.html)
        # 引擎卡片位于「保存平台设置」之前，且绑定发生在卡片渲染进 DOM 之后
        engine_pos = self.script.index("html += posterEngineCardHtml();")
        save_pos = self.script.index('id="settingsSave"')
        self.assertLess(engine_pos, save_pos, "渲染引擎卡片应在保存按钮之前")
        render_pos = self.script.index("app.innerHTML = html;", engine_pos)
        bind_pos = self.script.index("bindPosterEngine(seq);", render_pos)
        self.assertLess(render_pos, bind_pos, "bindPosterEngine 应在卡片渲染后调用")
        # 加载设置页时只读取状态（GET），不会自动调用安装接口
        bind = self._script_slice(
            "function bindPosterEngine", "async function loadSettings"
        )
        self.assertIn("refreshPosterEngine", bind)
        self.assertNotIn("bridge.apiPost", bind.split('"click"')[0])
        self.assertIn('dataset.engineState === "installed"', bind)
        self.assertIn("force: force", bind)
        # Node 路径入口已从配置页移除（后端 GET/POST 端点保留为隐藏高级入口）
        self.assertNotIn("poster-engine/node-path", bind)
        self.assertNotIn("loadPosterNodePath", self.script)
        card_html = self._script_slice(
            "function posterEngineCardHtml", "function stopEnginePolling"
        )
        self.assertIn("ENGINE_STAGE_DEFS.map(engineStageRowHtml)", card_html)
        render_fn = self._script_slice(
            "function renderPosterEngine", "async function refreshPosterEngine"
        )
        self.assertIn("renderEngineStages(card, data)", render_fn)
        self.assertNotIn("data.error || \"安装失败\"", render_fn)
        # 阶段行末尾重试按钮：仅 failed 且整体非 installing 时显示
        row_html = self._script_slice(
            "function engineStageRowHtml", "function engineStageChipClass"
        )
        self.assertIn("engine-stage-foot", row_html)
        self.assertIn("data-stage-retry", row_html)
        self.assertIn(">重试</button>", row_html)
        self.assertIn("hidden", row_html)
        stages_fn = self._script_slice(
            "function renderEngineStages", "function posterEngineCardHtml"
        )
        self.assertIn(
            'const installing = String((data && data.state) || "") === "installing";',
            stages_fn,
        )
        self.assertIn("data-stage-retry", stages_fn)
        self.assertIn('st.state === "failed" && !installing', stages_fn)
        self.assertIn("retryBtn.hidden =", stages_fn)
        self.assertIn("retryBtn.disabled = false;", stages_fn)
        retry_bind = self._script_slice(
            'const retryHost = $("posterEngineCard");',
            'const removeBtn = $("posterEngineRemoveBtn");',
        )
        self.assertIn("data-stage-retry", retry_bind)
        self.assertIn('bridge.apiPost("poster-engine/install"', retry_bind)
        self.assertIn("force: false", retry_bind)
        self.assertIn("retryBtn.disabled = true;", retry_bind)
        self.assertIn("mainBtn.disabled = true;", retry_bind)
        self.assertIn("scheduleEnginePoll(seq);", retry_bind)
        self.assertIn("retryBtn.disabled = false;", retry_bind)
        self.assertIn("mainBtn.disabled = false;", retry_bind)
        self.assertIn("refreshPosterEngine(seq)", retry_bind)
        # 重试按钮保持不收缩、不换行，长错误文案不挤压按钮
        self.assertIn(
            ".engine-stage-retry { flex: 0 0 auto; white-space: nowrap; }",
            self.html,
        )
        self.assertIn(
            ".engine-stage-foot .engine-stage-text { flex: 1 1 auto; min-width: 0; }",
            self.html,
        )

    def test_poster_engine_remove_result_prompt(self):
        remove_bind = self._script_slice(
            'const removeBtn = $("posterEngineRemoveBtn");',
            '["posterEnginePypiMirror", "posterEngineChromiumMirror"].forEach',
        )
        for token in (
            "res.removed",
            "res.freed_mb",
            "res.kept",
            "res.not_removed",
            "removed.length",
            "已删除 ",
            " 项，释放 ",
            " MB",
            "以下引擎目录不在插件数据目录内，未自动删除，请手动处理：",
            "以下设置文件已保留，未删除：",
            "posterEngineRemoveNote",
        ):
            self.assertIn(token, remove_bind, f"缺少删除结果提示实现：{token}")
        self.assertNotIn("已删除已下载的海报渲染引擎组件", self.script)
        for token in (
            'id="posterEngineRemoveNote"',
            ".engine-remove-note { margin-top: 8px; white-space: pre-wrap; word-break: break-all; }",
            ".engine-remove-note[hidden] { display: none; }",
        ):
            self.assertIn(token, self.html, f"缺少删除结果提示节点/样式：{token}")

    def test_poster_styles_editor_and_preview(self):
        for token in (
            ".ps-list",
            ".ps-row",
            ".ps-row:hover",
            ".ps-row.is-open",
            ".ps-row.is-disabled",
            ".ps-row-head",
            ".ps-swatch",
            ".ps-name-line",
            ".ps-tag-builtin",
            ".ps-tag-off",
            ".ps-snippet",
            ".ps-tools",
            ".ps-icon-btn",
            ".ps-switch",
            ".ps-switch-track",
            ".ps-editor",
            ".ps-editor[hidden]",
            ".ps-field",
            ".ps-footer",
            ".ps-preview-popover",
            ".ps-preview-popover[hidden]",
            ".ps-preview-frame",
            ".ps-preview-loading",
            ".ps-preview-empty",
            ".ps-preview-caption",
            "position: fixed",
            "z-index: 9999",
            "pointer-events: none",
            "max-height: 70vh",
            "object-fit: contain",
            "prefers-reduced-motion",
            'id="psPreviewPopover"',
            "data-ps-preview-img",
            "data-ps-preview-loading",
            "data-ps-preview-empty",
        ):
            self.assertIn(token, self.html, f"缺少海报风格列表/预览样式：{token}")
        for token in (
            "posterStylesEditorHtml",
            "posterStyleRowHtml",
            "refreshPosterStyles",
            "initPosterStylesEditors",
            "addPosterStyleRow",
            "restoreBuiltinPosterStyles",
            "togglePinnedPosterPreview",
            "psShowRowPreview",
            "psScheduleShowPreview",
            "psScheduleHidePreview",
            "psPositionPreviewPopover",
            "psSetPreviewState",
            "psHidePreview",
            "psPreviewCache",
            "new Map()",
            "mouseover",
            "mouseout",
            "psApiPath",
            "psEditorProvider",
            "psRowProvider",
            "psBuiltinStyleNames",
            "psApplyStyleMeta",
            "builtin_names",
            "data-ps-provider",
            'psApiPath(psRowProvider(row), "poster-preview")',
            "psPreviewPopover",
            'f.name === "gen_styles"',
            "data-poster-styles",
            "data-ps-add",
            "data-ps-restore",
            "data-ps-remove",
            "data-ps-preview",
            "data-ps-expand",
            "data-ps-collapse",
            "data-ps-editor",
            "data-ps-row-head",
            "data-ps-tools",
            "data-ps-count",
            "data-ps-snippet",
            "data-ps-row-name",
            "data-ps-builtin-tag",
            "data-ps-off-tag",
            'data-obj-key="name"',
            'data-obj-key="prompt"',
            'data-obj-key="enabled"',
            "data-object-item",
            "悬停查看预览 · 点击展开编辑",
            "恢复默认风格",
            "已停用",
            "收起",
            "风格名称",
            "风格描述",
            "setTimeout",
            "120",
            "200",
        ):
            self.assertIn(token, self.script, f"缺少海报风格列表/预览实现：{token}")
        # 新渲染器仅在 gen_styles 字段启用，其余 objects 字段仍走旧编辑器
        self.assertIn(
            'if (f.name === "gen_styles") return posterStylesEditorHtml(f, value, opts);',
            self.script,
        )
        self.assertIn("return objectsEditorHtml(f, value);", self.script)
        # 内置风格默认表不再前端硬编码，由 poster-style-defaults 接口下发
        self.assertNotIn("POSTER_BUILTIN_DEFAULTS", self.script)
        self.assertNotIn("PS_BUILTIN_STYLE_NAMES", self.script)
        self.assertIn(
            "fieldHtml(f, values[f.name], { providerId: provider.id })",
            self.script,
        )
        # 默认折叠：行内编辑面板默认带 hidden，编辑字段仍在 [data-object-item] 内供收集
        row = self._script_slice(
            "function posterStyleRowHtml", "function posterStylesEditorHtml"
        )
        self.assertIn("data-ps-editor", row)
        self.assertIn('(expanded ? "" : " hidden")', row)
        self.assertIn("items.map(function (item)", self.script)
        # 设置收集复用 data-type="objects" + [data-object-item] 结构
        collect = self._script_slice("function readControl", "function collectValues")
        self.assertIn('dtype === "objects"', collect)
        self.assertIn('el.querySelectorAll("[data-object-item]")', collect)
        # 预览浮层：hover 延迟显示/隐藏、固定定位、接口、缓存与点击固定
        self.assertIn("psPreviewHideTimer", self.script)
        self.assertIn("psPreviewShowTimer", self.script)
        self.assertIn("pointer-events: none", self.html)
        self.assertIn("psPositionPreviewPopover", self.script)
        self.assertIn("getBoundingClientRect()", self.script)
        self.assertIn("window.innerWidth", self.script)
        self.assertIn('window.addEventListener("scroll"', self.script)
        self.assertIn('window.addEventListener("resize"', self.script)
        self.assertIn("psPreviewPinnedRow", self.script)
        self.assertIn("psPreviewCache.has(name)", self.script)
        self.assertIn("psPreviewCache.set(name", self.script)
        self.assertIn("暂无预览", self.script)
        self.assertIn("加载预览…", self.html)
        self.assertIn("内置风格", self.script)
        self.assertIn("自定义风格", self.script)
        # 初始化挂在 initObjectsEditors 上，覆盖平台设置与内容源配置两处入口
        init = self._script_slice("function initObjectsEditors", "function prioPairs")
        self.assertIn("initPosterStylesEditors(scope);", init)
        self.assertIn(
            'if (editor.getAttribute("data-poster-styles") === "1") return;', init
        )
        # 状态变更时同步摘要/内置标签/启用计数
        self.assertIn("psSyncPosterStyleRow", self.script)
        self.assertIn("已启用 ", self.script)

    def test_custom_poster_style_upload_and_defaults(self):
        for token in (
            ".ps-modal-overlay",
            ".ps-modal",
            ".ps-tag-custom",
            ".ps-tag-plain",
            ".ps-custom-info",
            ".ps-file-input",
            ".ps-modal-error",
            ".ps-upload-btn",
            "z-index: 10000",
            'id="psUploadOverlay"',
            'id="psUploadFile"',
            'accept=".html,.htm,text/html"',
            'id="psUploadName"',
            'id="psUploadRatio"',
            'id="psUploadSubmit"',
            'id="psUploadError"',
            'id="psUploadDownloadExample"',
            'value="1080x1440"',
            "3:4（1080×1440）",
            "9:16（1080×1920）",
            "1:1（1080×1080）",
            "4:3（1440×1080）",
            "上传 HTML 模板",
            "上传并添加",
            "上传中…",
            "下载示例模板",
            "上传自包含 HTML 模板（不能含脚本或外链 http 资源）",
            "{{rows_html}}",
            "{{province}}",
            "{{advice_body}}",
            "{{calendar_svg}}",
            "删除已上传模板",
            "恢复默认风格",
            "确认恢复默认？",
            "自定义模板",
            "重置为默认风格列表",
        ):
            self.assertIn(token, self.html, f"缺少自定义模板上传/默认风格 UI：{token}")
        preview_z = self.html.index("z-index: 9999")
        modal_z = self.html.index("z-index: 10000")
        self.assertLess(preview_z, modal_z)
        for token in (
            "psApiPath",
            'psApiPath(psEditorProvider(editor), "poster-style-defaults")',
            'psApiPath(uploadProviderId, "custom-style/upload")',
            'psApiPath(providerId, "custom-style/list")',
            'psApiPath(psEditorProvider(editor), "custom-style/delete")',
            'psApiPath(psActiveProviderId(), "custom-style/example")',
            "psBuiltinStyleNames",
            "builtin_names",
            "psCustomStyles",
            "loadCustomPosterStyles",
            "deleteCustomPosterTemplate",
            "openPsUploadModal",
            "psUploadSubmit",
            "psUploadOnFileChange",
            "psUploadDownloadExample",
            "psSuggestStyleName",
            "Blob",
            "URL.createObjectURL",
            "URL.revokeObjectURL",
            'a.download = "custom_poster_example.html"',
            "psPreviewCache.clear()",
            "PS_UPLOAD_MAX_BYTES",
            "512 * 1024",
            "data-ps-upload",
            "data-ps-custom-tag",
            "data-ps-plain-tag",
            "data-ps-delete-template",
            "data-ps-upload-close",
            "FileReader",
            "file.text",
            "已添加自定义风格",
            "请点击保存配置生效",
            "已恢复默认风格，请点击保存配置生效",
            "模板文件已删除（列表中的风格项可另行删除后保存）",
        ):
            self.assertIn(token, self.script, f"缺少自定义模板上传/默认风格实现：{token}")
        restore = self._script_slice(
            "function restoreBuiltinPosterStyles", "function psCustomStyleListEntry"
        )
        self.assertIn('armConfirm(trigger, "确认恢复默认？"', restore)
        self.assertIn(
            'bridge.apiGet(psApiPath(psEditorProvider(editor), "poster-style-defaults"))',
            restore,
        )
        self.assertIn("psApplyStyleMeta(res)", restore)
        self.assertIn("list.innerHTML = styles.map", restore)
        # 恢复默认风格仅重建列表，不再清空预览缓存（仅上传/删除自定义模板后清空）
        self.assertNotIn("psPreviewCache.clear()", restore)
        self.assertIn("已恢复默认风格，请点击保存配置生效", restore)
        upload_change = self._script_slice(
            "async function psUploadOnFileChange", "async function psUploadDownloadExample"
        )
        self.assertIn("file.size > PS_UPLOAD_MAX_BYTES", upload_change)
        self.assertIn("file.text", upload_change)
        self.assertIn("psSuggestStyleName", upload_change)
        upload_submit = self._script_slice(
            "async function psUploadSubmit", "function psPositionPreviewPopover"
        )
        self.assertIn(
            'bridge.apiPost(psApiPath(uploadProviderId, "custom-style/upload")',
            upload_submit,
        )
        self.assertIn("width: dim.width", upload_submit)
        self.assertIn("height: dim.height", upload_submit)
        self.assertIn("source_filename: psUploadFileName", upload_submit)
        self.assertIn('submitBtn.textContent = "上传中…"', upload_submit)
        self.assertIn("psPreviewCache.clear()", upload_submit)
        self.assertIn("psApplyUploadedStyle", upload_submit)
        self.assertIn("psUploadSetError(errMsg(e))", upload_submit)
        download = self._script_slice(
            "async function psUploadDownloadExample", "function psUploadSelectedRatio"
        )
        self.assertIn(
            'bridge.apiGet(psApiPath(psActiveProviderId(), "custom-style/example"))',
            download,
        )
        self.assertIn("new Blob", download)
        self.assertIn("URL.createObjectURL", download)
        self.assertIn("custom_poster_example.html", download)
        load_custom = self._script_slice(
            "async function loadCustomPosterStyles", "function deleteCustomPosterTemplate"
        )
        self.assertIn(
            'bridge.apiGet(psApiPath(providerId, "custom-style/list"))', load_custom
        )
        self.assertIn(
            'bridge.apiGet(psApiPath(providerId, "poster-style-defaults"))', load_custom
        )
        self.assertIn("psApplyStyleMeta(meta)", load_custom)
        self.assertIn("catch (e)", load_custom)
        self.assertIn("loadCustomPosterStyles(app);", self.script)
        delete_tpl = self._script_slice(
            "function deleteCustomPosterTemplate", "function psUploadSetError"
        )
        self.assertIn('armConfirm(btn, "确认删除模板文件？"', delete_tpl)
        self.assertIn(
            'bridge.apiPost(psApiPath(psEditorProvider(editor), "custom-style/delete")',
            delete_tpl,
        )
        self.assertIn("psCustomStyles.delete(name)", delete_tpl)
        self.assertIn("psPreviewCache.clear()", delete_tpl)
        self.assertNotIn("row.parentNode.removeChild", delete_tpl)
        preview = self._script_slice(
            "function psShowRowPreview", "function psScheduleShowPreview"
        )
        self.assertIn("res.error || res.message", preview)
        self.assertIn("error: errText", preview)
        self.assertIn('psSetPreviewState("empty", name, null, errText', preview)
        row = self._script_slice(
            "function posterStyleRowHtml", "function posterStylesEditorHtml"
        )
        self.assertIn("data-ps-custom-tag", row)
        self.assertIn("data-ps-plain-tag", row)
        self.assertIn("data-ps-custom-info", row)
        self.assertIn("data-ps-delete-template", row)

    def test_custom_time_formatting_and_icon_whitelist(self):
        fmt = self._script_slice("function psFormatCustomTime", "function psCustomMetaText")
        # 按本地时区格式化（后端写 UTC），解析失败回退旧逻辑
        self.assertIn("hasZone", fmt)
        self.assertIn("new Date(iso)", fmt)
        self.assertIn("isNaN(d.getTime())", fmt)
        self.assertIn("getFullYear()", fmt)
        self.assertIn("getHours()", fmt)
        icon_slice = self._script_slice("const ICON_SPRITE_IDS", "function hintHtml")
        self.assertIn("ICON_SPRITE_IDS", icon_slice)
        self.assertIn("ICON_SPRITE_IDS.has(key)", icon_slice)
        self.assertIn('? key : "info"', icon_slice)
        # 前后端限制值注释已同步标注；默认风格表改由后端 poster-style-defaults 下发
        for token in (
            "custom_styles.MAX_HTML_BYTES",
            "custom_styles.MAX_NAME_LEN",
            "custom_styles.ALLOWED_CUSTOM_SIZES",
        ):
            self.assertIn(token, self.html)
        self.assertNotIn("params.DEFAULT_GEN_STYLES", self.html)
        self.assertNotIn("手账种草风", self.script)
        self.assertIn("builtin_names", self.script)

    def test_provider_subpage_enable_checkbox_removed(self):
        self.assertNotIn("enableToggle", self.script)
        self.assertNotIn("enableLabel", self.script)
        self.assertNotIn('id="enableToggle"', self.html)
        # 列表页启停按钮与 toggle 接口保留
        self.assertIn("providers/toggle", self.script)
        self.assertIn("js-toggle", self.script)
        self.assertIn("已启用", self.script)
        self.assertIn("已停用", self.script)
        self.assertIn("providers/config/save", self.script)

    def test_widget_upgrade_markers_present(self):
        for token in (
            "ms-trigger",
            "ms-panel",
            "ms-options",
            "ms-search-input",
            "ms-tags",
            "data-ms-trigger",
            "data-ms-panel",
            "data-ms-search",
            "data-ms-options",
            "data-ms-tags",
            "data-ms-remove",
            'aria-haspopup="listbox"',
            "opt-chip",
            "opt-chip-body",
            "opt-chip-check",
            "check-group-head",
            "data-check-count",
            "data-check-all",
            "data-check-none",
            "seg-control",
            "seg-opt",
            "seg-opt-dot",
            "custom-select",
            "opt-select",
            "cs-trigger",
            "cs-panel",
            "cs-option",
            ".sr-only",
            "switch-line",
            "switch-track",
            "switch-thumb",
            "data-bool-text",
            "num-stepper",
            "num-stepper-btns",
            "num-step-btn",
            "data-num-stepper",
            "data-step=",
            "err-cell",
            "refreshCheckGroup",
            "initCheckGroups",
            "enhanceSelect",
            "enhanceSelects",
            "syncEnhancedSelect",
            "pickSelectValue",
            "initSteppers",
            "syncBoolControl",
            "data-native-select",
        ):
            self.assertIn(token, self.html, f"缺少新控件标记：{token}")
        for css_token in (
            ".err-cell { min-width: 200px; max-width: 320px;",
            "word-break: break-word",
            "overflow-wrap: anywhere",
            ".opt-chip input:checked + .opt-chip-body",
            ".ms-option input:checked + .ms-option-body",
            ".switch-line input:checked + .switch-track",
            '.seg-opt[aria-checked="true"]',
            ".num-step-btn:disabled",
            ".picker-search-wrap",
            "@media (prefers-reduced-motion: reduce)",
        ):
            self.assertIn(css_token, self.html, f"缺少新控件样式：{css_token}")

    def test_widget_upgrade_contracts_and_behavior(self):
        # 读值路径继续依赖原生节点
        rc = self._script_slice("function readControl", "function collectValues")
        self.assertIn("input[data-opt]:checked", rc)
        self.assertIn('el.getAttribute("data-type")', rc)
        # setControlValue 赋值后刷新自定义 UI，且 checkbox_group 仍写原生 checkbox
        setv = self._script_slice("function setControlValue", "let sessionsCache")
        self.assertIn('el.querySelectorAll("input[data-opt]")', setv)
        self.assertIn("refreshCheckGroup(el);", setv)
        self.assertIn("syncEnhancedSelect(el)", setv)
        self.assertIn("syncBoolControl(el)", setv)
        # 开关文案使用显式 data-bool-text，不再靠 parentElement 查找 span
        bind = self._script_slice("function syncBoolControl", "function syncEnhancedSelect")
        self.assertIn("data-bool-text", bind)
        self.assertIn("function bindBoolLabels(scope)", bind)
        self.assertNotIn('parentElement.querySelector("span")', bind)
        # 多选：>=6 项走下拉多选；<6 项走 chips；容器保留 check-group + data-type
        cg = self._script_slice("function checkboxGroupHtml", "function msPickedList")
        self.assertIn("allPairs.length >= 6", cg)
        self.assertIn("return multiSelectHtml(f, allPairs, selected);", cg)
        self.assertIn('<div class="check-group" data-field="', cg)
        self.assertIn('data-type="checkbox_group" data-mode="chips"', cg)
        self.assertIn("data-check-all", cg)
        self.assertIn("data-check-none", cg)
        self.assertIn("chipOptionHtml(o.value, o.label", cg)
        ms = self._script_slice("function multiSelectHtml", "function checkboxGroupHtml")
        self.assertIn('data-type="checkbox_group" data-ms="1"', ms)
        self.assertIn('aria-haspopup="listbox"', ms)
        self.assertIn('aria-expanded="false"', ms)
        self.assertIn('data-opt="1"', ms)
        self.assertIn("data-ms-search", ms)
        self.assertIn("data-ms-tags", ms)
        self.assertIn("data-check-all", ms)
        self.assertIn("data-check-none", ms)
        init_cg = self._script_slice(
            "function initCheckGroups", "function sessionPickerHtml"
        )
        self.assertIn("data-ms-remove", init_cg)
        self.assertIn("data-check-all", init_cg)
        self.assertIn("data-check-none", init_cg)
        self.assertIn("input[data-opt]", init_cg)
        # 单选增强：原生 select 保留在 DOM（sr-only），自定义控件同步 value 并派发 change
        sel = self._script_slice("function enhanceSelect", "function enhanceSelects")
        self.assertIn('sel.classList.add("sr-only")', sel)
        self.assertIn('btn.setAttribute("role", "radio")', sel)
        self.assertIn('wrap.setAttribute("role", "radiogroup")', sel)
        self.assertIn('getAttribute("data-cs-mode")', sel)
        pick = self._script_slice(
            "function pickSelectValue", "function focusSelectedOption"
        )
        self.assertIn("sel.value = next;", pick)
        self.assertIn('dispatchEvent(new Event("change", { bubbles: true }))', pick)
        enh = self._script_slice("function enhanceSelects", "function syncStepperButtons")
        self.assertIn('scope.querySelectorAll("select")', enh)
        self.assertGreaterEqual(self.script.count("enhanceSelects(app);"), 7)
        # 数字步进器派发 input/change 并遵守 min/max
        step = self._script_slice("function stepNumInput", "function initSteppers")
        self.assertIn('getAttribute("min")', step)
        self.assertIn('getAttribute("max")', step)
        self.assertIn('input.dispatchEvent(new Event("input", { bubbles: true }))', step)
        self.assertIn('input.dispatchEvent(new Event("change", { bubbles: true }))', step)
        # 订阅编辑页：周几胶囊、多选 chips、频率与 bool 下拉增强
        wd = self._script_slice("function weekdayChecksHtml", "function collectEditParams")
        self.assertIn("chipHtml(", wd)
        self.assertIn("data-weekday=", wd)
        ep = self._script_slice(
            "function editParamFieldHtml", "function editFrequencyOptionsHtml"
        )
        self.assertIn("chipOptionHtml(o.value, o.label", ep)
        self.assertIn('data-ptype="multiselect"', ep)
        self.assertIn("data-check-all", ep)
        self.assertIn("data-check-none", ep)
        collect = self._script_slice(
            "function collectEditParams", "async function loadSubscriptionEdit"
        )
        self.assertIn("input[data-opt]:checked", collect)
        self.assertIn('String(el.value) === "true"', collect)
        # 投递日志失败原因单元格使用 err-cell
        row = self._script_slice("function logRowHtml", "function renderLogsPage")
        self.assertIn('class="err-cell"', row)


if __name__ == "__main__":
    unittest.main()
