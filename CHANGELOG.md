# Changelog

## 1.0.0 - 2026-12-23（首个正式版）

### 新增

- **完整订阅平台**：订阅 / 修改 / 退订按钮 + 文本双模向导、订阅管理与主体操作、批量暂停 / 恢复 / 统一时刻 / 退订；暂停主体、订阅主体备注。
- **油价内容源**：常规播报、调价公告（窗口日官方公布幅度后触发，含正式调整与当前油价）、月度走势；主动查询 `/油价`、`/调价窗口`。
- **调价预测数据源**：ShowAPI 当前油价 + 本地宝官方调价时间表 + 本地宝聚合文章，卓创 / 金联创 / 隆众资讯价格中心官网交叉校验（隆众 `getRollBar` 接口自动获取）。
- **WebUI 独立配置页**：平台设置、内容源配置、订阅管理、投递日志、统计；主题切换与图标、路由缓存、日志图片按需加载。
- **订阅主体会话名**：卡片显示会话名（备注 > 群名 > AstrBot 别名 > 飞书昵称），支持卡片内联备注，ID 片段不冒充名称。
- **历史数据保留**：`hub.retention_days`（默认 90 天），每日清理过期投递日志、审计日志与按日状态键。
- **海报渲染**：HTML + Chromium 确定性渲染（10 套内置风格 + 自定义模板），失败回退 Pillow，再不可用降级文字。

### 变更

- **油价预测规则简化**：窗口期外只报当前油价与倒计时，窗口期内有机构预测即输出幅度（中位数/区间与每升幅度）；移除第 9 个工作日门槛、分歧降级、残差降级、自算冲突与 EIA/新浪自算取数。
- **取数并发与预算**：同步取数移入有界线程池（5 线程）、整次构建 60 秒总预算、同轮共享取数缓存。
- **加油建议**：主动查询与推送始终输出；无预测或关闭预测时显示通用建议；窗口期内每天强制推送不受 `show_forecast` 限制。
- **数据库迁移到 v8**：`seen_sessions.group_name`；`delivery_log` 内容快照与变体唯一键；性能索引。
- **网络与安全**：所有外联经出网守卫；凭据掩码、不记录密钥原文。
- **代码清洁（定版前复查）**：彻底移除运行时已停用的自算兜底 / EIA / 新浪取数代码与死代码（`default_db_path`、`_status_counts`、`_total_units`、`load_previous_residual`、旧 `render_poster_prompt` 等）及对应旧常量、测试夹具；硬编码默认省份统一引用 `DEFAULT_PROVINCE`；清理过时注释、配置提示与 `metadata.yaml` 描述。

### 修复

- 修复调价预测因陈旧本地宝工作日进度被降级为「幅度待定」；工作日进度改取最新更新来源。
- 修复飞书私聊 `ou_xxx` ID 片段被当作会话名；改为昵称优先、失败回退；增加备注手动命名。
- 修复窗口期每日推送被 `show_forecast=false` 跳过。
- 修复开启官网校验且本地宝机构条目缺少变化率或幅度时未采用官网值的问题（改为字段级采用官网值并记录注记）。
- 修复复述守卫未纳入隆众 `closingDate`（`quote_date`）导致窗口日午后可能仍采用隆众旧值的问题。
- 修复订阅管理群聊名称缺失：AstrBot `get_umo_senders` 按发送者去重导致同一发送者所在多个群拿不到别名；改为按 UMO 读取 `get_umo_aliases` 补齐。
- 修复飞书私聊名称显示为平台 `auto_name`（企业显示名）而非飞书通讯录 `nickname`；飞书私聊改为始终尝试以 `nickname` 覆盖平台别名。

## 0.1.0 - 2026-12-17（P1 骨架版本，未发布）

### 新增

- **M0 仓库与规范**：`metadata.yaml`、`_conf_schema.json`、`requirements.txt`、`ruff.toml`、`.gitignore`、CI（ruff + 单测）、`test/_local/astrbot/**` mock 桩（补齐 `Button` / `ActionRow` / `ButtonInteraction`、`filter.button_action`、`SessionController` / `SessionFilter` / `session_waiter`、`event.get_button_interaction()`）。
- **M1 内核骨架**：
  - `hub/config.py`：`Prefs` 读取并校验 `hub.*`，非法值回退默认并记日志。
  - `hub/db.py`：SQLite（WAL、`busy_timeout`、`foreign_keys=ON`）、`schema_migrations` 迁移器、事务上下文管理器（按设计 §5.1 建表）。
  - `hub/models.py`：`Subscription` / `SubscriptionItem` / `Target` / `ParamSpec` / `Capabilities` / `Step` / `Draft` / `MessagePart` / `RenderedContent` / `SendResult`。
  - `hub/permissions.py`：会话内身份（群管 / 本人 / 群成员）判定、黑名单、订阅项上限、平台群管探测接口与查询授权门控。
  - `hub/provider.py`：Provider 契约、注册表、`Health`、内置 `demo` provider（一个多选参数 + 一个布尔参数）。
  - `hub/targets.py`：`resolve_target` 与目标能力（`umo` / `feishu_webhook`），由 `oil_price/modules/pushtarget.py` 迁入。
  - `hub/audit.py`：`audit_log` 写入与查询。
  - `main.py`：插件入口、指令 / `@filter.button_action` / Web API（`subscriptions/list`、`subscriptions/manage`）注册骨架与 `terminate` 清理。
- **消息发送模块抽取（文字 + 图片解耦）**：
  - `hub/render.py`：`Renderer` 将 `Content` 渲染为 `RenderedContent`，支持同步 / 协程 `render_image`，生图失败或图片文件缺失自动降级文字并记 warning。
  - `hub/delivery.py`：`DeliveryService`（`plan` / `deliver` / `send_now` / `split_text`）：form × 目标能力协商降级矩阵、按 Transport 上限分片、单目标异常隔离；`SendResult` 以 `retryable` / `permanent` 区分可重试失败与永久性配置错误；不写 `delivery_log`（由调度器统一落库）。
  - `hub/transports.py`：`Transport` 协议、`TransportRegistry`、`UmoTransport`（文字 + 图片，走 AstrBot `context.send_message`）、`FeishuWebhookTransport`（仅文字）、`build_default_transports`。
  - `hub/feishu.py` / `hub/netguard.py`：飞书群自定义机器人加签发送与出网守卫由 oil_price 迁入。
  - `hub/targets.py`：新增 `mask_target` 脱敏展示。
  - `main.py`：装配 `renderer` / `transports` / `delivery`。
- **骨架桩**：`hub/subscription.py`、`hub/flow.py`、`hub/flow_render.py`、`hub/scheduler.py`、`hub/planner.py`、`hub/cache.py`、`hub/i18n.py`、`providers/`。
- **测试**：配置校验、迁移与事务 / 并发写、数据模型、权限矩阵、Provider 注册表与 demo、目标解析、审计、能力协商、渲染降级、Transport 注册与发送、投递分片 / 失败隔离、插件加载与重载（共 97 项）。
- **配置页与配置 API（2026-12-17）**：
  - `metadata.yaml` 增加 `views` 声明（`name: config`、`target: plugin_page`、`title: 推送中心`），入口 `views/config/index.html`，放到 WebUI「扩展功能」。
  - 独立配置页：平台设置（`HUB_FIELDS` schema 动态渲染）、内容源列表（搜索/状态筛选）→ `#/providers/<id>` 独立配置子页（`ConfigField` schema 动态渲染、secret 掩码/留空保留、恢复默认、启用开关）；订阅管理 / 投递日志 / 统计为占位页。
  - `hub/settings.py`：平台级与内容源级配置读取、类型/范围校验、默认值合并、持久化；跨字段校验（`flow_max_seconds >= flow_step_timeout`）；`providers.<id>.*` 不写入 `_conf_schema.json`。
  - Provider 契约新增 `ConfigField` / `config_fields` / `validate_config`；`DemoProvider` 提供 bool / int / string / select / list / secret 多类型配置示例。
  - `main.py` 新增 6 个 Web API：`settings/get`、`settings/save`、`providers/list`、`providers/config/get`、`providers/config/save`、`providers/toggle`；写操作写 `audit_log`（`settings_update` / `provider_config_update` / `provider_toggle`），不记录 secret 明文。
  - 配置页交互细化（2026-12-17）：按钮白名单改为已注册平台下拉多选（18 个平台类型，非法值服务端 400）；`blocked_targets` 改为会话选择器多选（新增 `sessions/list`，返回活跃 UMO 与发送者）；内容源列表新增启用 / 停用快捷按钮（`providers/toggle`）。
  - 测试新增 `test_settings.py` / `test_web_config.py` / `test_sessions.py`，总数 **132 项**；线上部署验证通过（插件页 views 注册、平台下拉、会话多选、配置 API 读写校验、secret 掩码、审计、快捷启停、配置已恢复默认）。
  - 权限模型收敛与数据模型调整（2026-12-17）：
    - 取消插件超级管理员 / `admin_umos` / AstrBot 管理员角色；角色仅保留会话内身份（平台群管 / 群成员 / 私聊本人）。平台群管探测不可用时不设兜底，群内订阅 / 管理操作直接拒绝并提示到私聊处理。
    - 新增内容源查询授权门控 `check_query_allowed`（黑名单 → 内容源停用 → 无需订阅 → 群管豁免 / 生效订阅项）与基于 SQLite 的 `subscription.query_allowed`；`CommandSpec` 新增 `requires_subscription`（默认 `True`）。
    - 数据模型：`subscription_items` 新增 `visibility`（`group` / `self_only`）与 `owner_sender_id`（CHECK 约束），唯一约束改为 `ux_subscription_items_group` 与 `ux_subscription_items_self_only` 两个部分唯一索引；新增迁移 v2（重建表并保留已有 v1 数据）。
    - 移除 `quota` 表与 `hub/quota.py`（迁移 v2 对旧库执行 `DROP TABLE IF EXISTS quota`）；每日投递上限与静默时段等投递频控配置保留。
    - 静默时段新增跨日区间判定 `in_quiet_hours` / `Prefs.is_quiet`（左闭右开，`start == end` 视为未启用，`off` / 空 / 非法返回 False）。
    - `_conf_schema.json`、`HUB_FIELDS` / `Prefs`、配置页与 `sessions/list` 移除 `admin_umos` 与管理员标记；会话选择器仅用于 `blocked_targets`，保留默认收起 / 展开、搜索、已选计数与标签交互。
    - 测试更新与新增（权限矩阵、查询门控与 DB 辅助、v1→v2 升级保数据、部分唯一索引、CHECK 约束、静默时段），总数 **161 项**。

### 测试订阅源与全流程（2026-12-17）

- **测试订阅源**：内置 `demo` provider 由 `hub/provider.py` 抽到 `providers/test_source.py`（`TestSourceProvider`，名称改为「测试订阅源」），输出测试消息：开头文案、主题/详情参数、推送频率、推送时间、生成时间；配置字段 7 项（enable / greeting / mode / include_buttons / default_frequency / default_time / token）；`include_buttons` 开启时测试消息附带「再发一条 / 已收到」交互按钮（仅按钮白名单平台生效）。
- **推送消息按钮**：`RenderedContent.buttons` / `MessagePart(kind="buttons")`；`Renderer` 透传并规范化 `Content.meta["buttons"]`；`UmoTransport` 新增 `send_rich`（文字 + ActionRow 同一条消息链，避免 Telegram 空文本失败与飞书拆成两条）与 `send_buttons`；`DeliveryService` 按按钮平台白名单（含自定义平台实例 ID → 适配器类型解析，如「猫饼」→ lark）决定是否附加按钮；不支持按钮的通道自动跳过并标记降级；投递失败向上传递 `permanent` 标记。
- **M2 订阅服务（`hub/subscription.py`）**：`normalize_params` / `default_params`（multiselect / select / bool / text、skip_if、validate、params_key）、`SubscriptionService`（ensure_subscription / create_item / update_item / delete_items / merge_item / list_items_for_actor / find_conflict / parse_direct）、审计同事务、黑名单与上限校验、部分唯一索引冲突返回冲突项、`format_schedule` / `format_params` / `describe_item`。
- **M3/M4 交互流程（`hub/flow.py` / `hub/flow_render.py`）**：`TextRenderer`（编号菜单、截断/更多、控制词提示）与 `ButtonRenderer`（按钮行、data 约定 `{"s","v","c"}`、确认页三按钮）；步骤生成（选内容源 → 已有项操作选择 → 参数 → 频率 → 周几 → 时刻 → 确认；修改：选订阅项 → 范围 → 步骤 → 差异确认 / 冲突合并；退订：多选 → 确认）；文本模式（`session_waiter` + `SenderScopedFilter`，每步超时重置、连续非法退出、整流程超时、控制词 退出/返回/默认/重来/帮助/更多）；按钮模式（`filter.button_action` 驱动、`interaction_id` 幂等、操作者/权限/过期校验、多选累加/取消与 完成/清空、按钮模式内文本输入临时等待、发送失败降级文本）；草稿落库 `flow_sessions`（`save_draft` / `load_draft` / `delete_draft`）。
- **M5 指令与按钮回调（`main.py`）**：`/推送中心`、`/订阅 [参数]`（含 `/订阅 修改` 与一次性直达）、`/我的订阅`、`/修改订阅`、`/退订 [序号|内容源|全部]`、`/立即推送 <内容源>`；按钮回调按 data 分流（`s` 向导按钮交流程引擎，`a` 消息按钮：`test_ack` 回执、`test_resend` 立即再发一条测试消息）；所有指令与回调记录 `seen_sessions`。
- **调度 / 计划 / 缓存（`hub/planner.py` / `hub/scheduler.py` / `hub/cache.py`）**：到期查询（daily/weekly、补投窗口 `catch_up_minutes`、黑名单、当日已有投递跳过、空 weekdays 视为每天）、失败重试（`next_retry_at` 退避 `5×attempts` 分钟、`retry_max` 上限）、`build_plans` 按 `(provider_id, params_key)` 分组共享构建、`delivery_log` 抢占式幂等（`ON CONFLICT DO NOTHING`）、静默时段跳过、每日投递上限、内容缓存当日有效与过期清理、`self_only` 项投递到 `平台:FriendMessage:owner`；`Scheduler.run_forever` 30 秒 tick，`main` 启动后台任务并在 `terminate` 清理。
- **测试消息入口（三种）**：① 订阅后按频率/时间由调度器自动推送；② 聊天指令 `/立即推送 demo`（群管 / 私聊本人）与推送消息按钮「再发一条」；③ 配置页内容源子页「测试消息」卡片（会话选择 + 发送测试消息，新增 Web API `POST providers/test-send`，校验 provider / umo / 停用状态并写审计 `provider_test_send`）。
- **测试**：新增 `test_subscription.py`、`test_scheduler.py`、`test_flow.py`、`test_test_source.py`、`test_flow_render.py`、`test_e2e_demo_flow.py`（插件入口端到端：按钮向导订阅 → 调度投递 → 消息按钮 → 我的订阅 → 立即推送 → 修改订阅 → 退订），全套 340 项通过；ruff check / format 通过。
- **线上部署验证（2026-12-17）**：插件部署到线上 AstrBot 4.30.5，加载成功（内容源 `['demo']`，名称「测试订阅源」），容器内 340 项测试通过；`providers/list` 返回 7 字段测试源；`providers/test-send` 参数校验生效；向真实飞书群（平台实例「猫饼」= lark）发送一条测试消息成功（`sent=true, degraded=false`，审计写入 `provider_test_send`）；飞书私聊真机实测（用户实操）：`/订阅` 按钮向导多步点击 → 确认落库 → `/退订` 多选确认删除，日志无报错、审计记录完整。Telegram 真机与定时到点自动推送的真机实测未执行（本地端到端已覆盖）。

### WebUI 订阅管理 / 投递日志 / 统计（2026-12-17）

- **查询与汇总 `hub/insights.py`（新）**：`overview_subscriptions`（订阅主体 + 订阅项富化：provider_name、params_text、schedule_text、paused、visibility_label、last_delivery；支持 search / provider_id / status=all|active|paused|blocked 过滤与 summary）、`query_delivery_logs`（日期区间 / 内容源 / 状态 / 搜索过滤、分页、status 汇总、provider_name / params_text / umo）、`overview_stats`（totals + 成功率、今日投递、订阅概览、各内容源投递与成功率、近 N 日按日汇总、失败原因 TOP5、最近失败）。
- **订阅管理 API**：`GET subscriptions/list` 升级为富化结构（保留 `subscriptions` / `items` 键，空库仍为 `[]`）；`POST subscriptions/manage` 实现动作：`pause_item` / `resume_item`（订阅项开关）、`pause_subscription` / `resume_subscription`（主体暂停/恢复）、`batch_pause` / `batch_resume`、`batch_set_time`（统一时刻，HH:MM 校验规范化）、`delete_items`（强制退订，兼容单项 `item_id`；保留 delivery_log）；写操作与审计同事务（`subscription_pause` / `subscription_resume` / `subscription_update` / `subscription_delete`，`actor_id` 为 WebUI 用户名）。`hub/subscription.py` 新增 `set_item_enabled`、`set_subscription_status`、`batch_set_item_enabled`、`batch_set_time`。
- **投递日志 / 手动重试 API**：新增 `GET delivery/logs`（date_from / date_to / provider_id / status / search / page / page_size，日期与状态校验，排序 scheduled_date DESC, id DESC）；新增 `POST delivery/retry`（仅 failed 可重试，调用新增的 `Scheduler.retry_log` 立即重投一次：抢占 failed→pending、attempts+1、缓存优先重建内容、渲染投递、成功写 sent / 失败按 retryable 与 retry_max 设置 next_retry_at；写审计 `delivery_retry`）。
- **统计 API**：新增 `GET stats/overview?days=7`（days clamp 1..30）。
- **配置页三页实现（`views/config/index.html`）**：
  - **订阅管理 `#/subscriptions`**：筛选（搜索 / 内容源 / 状态）、主体卡片（会话、scope、状态 chip、UMO、创建信息、暂停/恢复主体）、订阅项行（勾选、内容源、参数摘要、调度、暂停/生效 chip、可见性、最近投递、暂停/恢复、退订）、批量栏（已选计数、批量暂停 / 批量恢复、统一时刻 HH:MM、批量退订、清空选择）、二次确认（3 秒内再点一次，避免 iframe `confirm`）、空状态与过滤空状态。
  - **投递日志 `#/logs`**：日期区间 / 状态 / 内容源 / 搜索筛选、表格（计划日期、内容源、目标会话、状态 chip、尝试次数、送达时间、失败原因、操作）、失败行「重试」按钮（调用 `delivery/retry` 并刷新）、分页条。
  - **统计 `#/stats`**：概览卡片（投递总量、成功、失败、成功率、今日投递、订阅概览）、各内容源投递表（成功率进度条、最近送达）、近 N 日投递量纯 CSS 堆叠柱状图（7/14/30 天切换、hover 明细、图例）、失败原因 TOP、最近失败表。
- **测试**：新增 `test/test_web_pages_api.py`（11 项：订阅列表字段/过滤、管理动作与审计/404/400、日志过滤分页排序、失败重试成功/失败路径、统计汇总/空库/days clamp、真实 `scheduler.tick` → delivery_log → logs/stats 链路）与 `test/test_web_pages_html.py`（10 项：页面函数/API/文案/占位移除/括号配对扫描/原功能保留）；另有 `test_stats_blocked.py`（1 项：统计与订阅管理对黑名单主体的生效项口径一致）；全套 **363 项通过**，ruff 通过；线上容器内 node `--check` 校验配置页脚本语法通过（发现并修复一处统计卡片 HTML 字符串引号错误）。
- **订阅项倒序与分页（2026-12-17）**：`overview_subscriptions` 订阅项改为 `ORDER BY id DESC`（有效新项在前、旧退订项在后）；新增 `page/page_size/pages/total` 订阅主体服务端分页（默认 1/10，`paginate(total, page, page_size, *, default_size, max_size=100)` 公共 helper 同时用于投递日志与订阅列表）；`GET subscriptions/list` 支持 `page`、`page_size`；前端抽出公共分页 helper（`pagerHtml` 渲染 + `pagerTarget` 翻页解析，统一 `data-pager` / `pager_prev` / `pager_next`），投递日志改为复用；订阅管理新增主体分页（服务端，10/页，越界自动回位）与主体内订阅项分页（客户端 5/页，保留勾选与批量栏）；全套 411 项测试通过，线上验证返回顺序 `[(有效), (退订)]` 与分页字段。
- **UI 改版与日志内容快照（2026-12-17）**：
  - **投递日志内容快照（后端）**：迁移 v4 给 `delivery_log` 增加 `content_text` / `content_image_path`；`Scheduler` 在新到期投递、tick 重试、手动 `retry_log` 渲染后写入快照（文本截断 4000 字）；`delivery/logs` 新增 `content_text`（2000 字截断，旧行回退 `content_cache` payload）、`content_preview`（80 字单行摘要，无文本有图时「🖼 图片消息」）、`has_image`、`content_image`（≤512KB 图片转 data URL，响应不下发服务器路径）。
  - **订阅管理折叠**：会话卡片默认折叠（只显示头部摘要 + 折叠提示），点击卡片头部或「展开/收起」按钮切换（chevron 旋转、展开淡入动画、hover 抬升/左侧 accent 条）；折叠不丢勾选与项分页状态，操作/筛选重载后保持已展开；移除订阅管理页头「刷新」按钮（日志/统计保留）。
  - **投递日志悬浮预览**：表格新增「消息内容」列（单行 `content_preview` 省略显示）；鼠标悬停/键盘聚焦/点击弹出毛玻璃浮层（`#logPreviewPop`，fixed 定位自动避让视口）：完整文本（pre-wrap）+ 图片（仅接受 `data:image/`）；支持 Esc/滚动/外部点击关闭。
  - **会话黑名单选择器重做**：去掉底部独立选中框，改为工具区下方内联胶囊标签（`picker-tag` + ✕ 移除按钮），未选时显示无边框「未选择会话」；折叠态仍展示已选胶囊；`el._selected` 与保存逻辑不变。
  - **测试**：后端新增迁移 v4、快照写入/截断/重试、日志回退 cache、图片 data URL 测试；前端新增折叠默认态/去刷新/日志预览/选择器胶囊 4 组静态断言；全套 **411 项测试通过**；线上验证迁移 v4、容器 411 项、`node --check` 与日志内容字段（旧行回退 cache 正常返回 preview/text）。
- **再发一条限次与订阅信息排版（2026-12-17）**：
  - 「再发一条」防刷屏：按「会话 + 内容源 + 当天」在 `provider_state` 计数，每天最多再发 3 次；第 1–2 次再发的消息仍带「再发一条 / 已收到」两个按钮，第 3 次再发（累计 4 条消息）的消息去掉「再发一条」只保留「已收到」；第 4 次点击旧按钮不再发送并回执「今日再发次数已达上限（3 次）…」；定时推送 / `/立即推送` / 配置页测试消息不受此限、仍带两个按钮。新增 `test_main.test_resend_limit_removes_button_and_blocks_further`。
  - 修改订阅配置页「订阅信息」卡片排版：会话（无显示名时显示「私聊/群聊会话」，避免与 UMO 重复）与 UMO 各占一行；内容源 / 当前调度 / 可见性 三项并排一行（上下虚线分隔）；参数摘要整行；≤760px 单列堆叠。全套 **411 项测试通过**，线上部署容器 411 项通过、`node --check` 通过。
- **退订记录删除与订阅配置修改页（2026-12-17）**：
  - **删除退订记录**：`SubscriptionService.purge_cancelled_items`（物理删除已退订项、保留 `subscriptions` 主体与 `delivery_log`、写审计 `subscription_purge`）；`POST subscriptions/manage` 新增 `purge_items`（兼容单值 `item_id`，混入有效项/不存在 id 进 `missing`，无可删项 404「未找到可删除的退订记录」）；前端已退订项新增「删除」按钮（3 秒二次确认）。
  - **修改配置读写 API**：新增 `GET subscriptions/item/get?id=`（返回 item 富化信息 + provider 参数 schema（options 归一化、bool 是/否、frequency_options 按是否支持事件）+ 订阅主体信息；已退订/不存在/缺 id 明确 400/404）；`POST subscriptions/manage` 新增 `update_item`（params 归一化、频率校验与 event 支持校验、weekly 周几校验、HH:MM 规范化；冲突返回 400「与已有订阅项重复（#id）…」；保留 enabled/visibility/owner；审计 `subscription_update` before/after，actor_id=WebUI 用户名）。
  - **前端「修改订阅配置」页**：有效订阅项新增「配置」按钮 → 独立路由 `#/subscriptions/item/<id>`；订阅信息卡片排版调整为「标签 + 值」横排两列布局，会话 / UMO / 参数摘要整行占满（不再被窄列挤成多行），≤760px 单列；按 provider.params 动态渲染 multiselect / select / bool / text 参数控件，可调推送频率、周几（仅每周时显示，至少一天）、推送时刻 HH:MM；前端校验必填/周几/时间格式，保存调用 `update_item`，成功返回列表；错误与加载失败有错误卡片和返回链接。
  - **测试**：新增 API/服务测试（item/get 结构、update_item 成功/冲突/校验、purge_items 删除/审计/404、routes 断言）与前端静态断言，全套 **411 项测试通过**；线上部署验证：容器 411 项通过、`node --check` 通过、`subscriptions/item/get` 错误码与已退订提示正确、`purge_items` 参数校验正确。
- **退订单项直达确认与订阅单选提示（2026-12-17）**：按钮模式下若当前只有一个可退订订阅项，点击该项即选定完成并直接进入「确认退订以下订阅项」页（不再先回一条选择页再点「完成」）；有多个可退订项时仍为点选累加（✅ 标记）→「完成」→ 确认页。订阅第一步「选择要订阅的内容源」为单选（点击即进入该内容源的参数配置），提示文案明确「（单选，选定后配置参数）」。新增 `UnsubscribeButtonFlowTest`（单项直达确认 / 多项累加确认），全套 411 项测试通过并部署验证。
- **多选按钮已选标记（2026-12-17）**：按钮模式的 multiselect / weekdays 步骤对已选项按钮加「✅ 」前缀并高亮（success 样式），选择提示改为「已选（N 项）：…」；退订向导保持两步（多选点「完成」→ 确认页点「确认」），已补测试断言「完成」后进入确认页而非重复选择页。
- **退订软删除与订阅管理前端筛选（2026-12-17 修正，取代此前的空主体清理）**：退订改为软删除——`subscription_items` 新增 `cancelled_at`（迁移 v3，并重建两个部分唯一索引附加 `AND cancelled_at IS NULL`），退订保留记录并置 `enabled=0`；同一会话同时展示「有效 / 已暂停 / 退订」订阅项（含退订时间）；退订项不占唯一约束/上限/冲突检测、不被调度到期与重试选中、不算生效订阅、不可再暂停/恢复/改时刻/重投（`Scheduler.retry_log` 返回「订阅项已退订」）；后端不再过滤或删除空订阅主体；前端订阅管理默认只显示「有订阅项」主体并新增「有订阅项 / 无订阅项 / 全部主体」筛选，已退订项禁用勾选与操作、显示「退订」状态与退订时间；统计「订阅概览」按未退订口径（新增 `cancelled_items`）；全套 411 项测试通过。
- **线上部署验证（2026-12-17，AstrBot 4.30.5）**：重新部署重启加载成功；容器内 411 项测试通过；线上库迁移至 v3（`schema_migrations=[1,2,3]`、`subscription_items.cancelled_at` 存在、两个部分唯一索引重建）；配置页脚本容器内 `node --check` 通过；`subscriptions/list` 与 `stats/overview` 返回新字段（`cancelled_items` 等）且当前为 0 主体空态；`subscriptions/list` 返回真实残留主体（猫饼私聊，0 项，`summary` 正确）；`delivery/logs`、`stats/overview?days=7`（daily 长度 7，全 0 空态）返回正常；`subscriptions/manage` 缺 action / 未知 action / 不存在 item → 400/400/404；`delivery/retry` 缺 id / 不存在 → 400/404；`delivery/logs?date_from=bad` → 400。

### 插件配置弹窗隐藏推送中心配置（2026-12-21）

- 插件卡片「配置」弹窗（由 `_conf_schema.json` 渲染）不再显示「推送中心全局配置」与「内容源配置」：`hub`、`providers` 两段保留顶层声明与全部字段（AstrBot `check_config_integrity` 会丢弃 schema 未声明的顶层键，删除会导致 `hub.*` 与 `providers.<id>.*` 含 `app_key` 被清空），仅加 `"invisible": true` 由 AstrBot 前端（`AstrBotConfig.vue`）隐藏；弹窗只保留平台内置「日志级别」。`test/test_conf_schema_providers.py` 补充 `invisible` 与 `hub.items` 非空断言；平台设置与内容源配置统一在侧边栏「推送中心」独立配置页维护。

### 油价内容源迁入与海报渲染（2026-12-21）

- **内容源迁入**：注册 `oil_price`（`providers/oil_price/`）：参数 `kind`（油价播报 / 调价公告 / 月度走势）、`province`（31 省）、`fuels`（92 / 95 / 98 / 0）、`show_forecast`、`image`；能力含文字 / 图片 / 生图提示词 / 主动查询 / 事件（`oil_adjust_official`）；查询指令 `/油价`（别名 油价查询 / 查油价）与 `/调价窗口`。
- **预测**：机构测算值为主路（本地宝 → 卓创 / 金联创官网兜底，官网优先校验），自算为校验与兜底；按工作日进度分档、复述守卫、解析守卫；机构不可用回退自算，自算全源不可用仍给倒计时。
- **主动查询对齐订阅项**：查询读取订阅项的油号 / 省份 / 预测开关 / 生图开关，无订阅项才回退默认；窗口内必出预测。
- **海报**：Pillow 确定性排版 → HTML + Chromium 渲染（`hub/htmlshot.py`）；内置 10 套风格（前 5 套支持 AI 背景）；注入最近 14 点历史价格生成趋势折线；文字与图片同一条消息发送。
- **渲染引擎配置化**：`hub/engine_install.py` 提供状态 / 手动安装 / 删除 / 卸载清理；未安装时回退 Pillow 海报，再不可用只发文字。
- **自定义 HTML 模板**：`providers/oil_price/custom_styles.py`（上传 / 校验 / 删除 / 恢复默认），限制见 README；配置页提供上传弹窗与悬停预览。
- **飞书群管探测接入**：新增 `hub/lark_probe.py`（`LarkGroupAdminProbe`），在入口装配进 `PermissionGuard`；其他平台探测不可用，按权限模型拒绝群内订阅 / 管理并提示私聊。

### 订阅项多值、来源优先级与配置页体验（2026-12-21）

- **订阅项多值**：油价 `kind` / `province` 改多选，一条订阅项保存多值；调度期由 `hub/planner.py` 按 `variant_key` 展开「类型 × 省份」变体（调价公告去重为单条）；`delivery_log` 迁移 v5 增加 `variant_key` 与索引 `idx_delivery_item_date_variant`。
- **机构来源优先级**：油价配置新增 `inst_sources`（`priority_list` 控件）。
- **窗口期配置化**：平台配置新增 `window_force_enable`（默认开）；油价配置新增 `window_days`（默认 4，1–15），统一驱动预测进入窗口期、海报 / 预测展示、窗口期强制推送三处口径；窗口期强制推送改为遵守订阅项自身时间。
- **后台投递补齐配置上下文**：定时 / 失败重试 / 手动重试三条路径均传 `ctx`，避免海报风格静默回退内置默认。
- **配置页**：配置项说明链接化；内容源配置子页去掉「已启用」框；控件升级与动效；海报风格紧凑列表 + 悬停预览；恢复默认风格；海报提示词补充「单位与价格同行不换行」约束。

### 按钮防抖、飞书卡片原位更新与事件收尾（2026-12-21）

- 按钮去重：同一 `umo | sender_id | data` 在 1.2 秒内的重复点击整体忽略。
- 飞书卡片原位更新：同 `card_id` 加锁串行、最小间隔 0.35 秒、单卡最多原位更新 3 次，超出后新建卡片；缺 `card_id` / 失败 / 非飞书平台回退发新消息。
- 事件收尾：指令与按钮回调结束后兜底 `event.stop_event()`，避免事件继续落入 LLM 流水线。

### 文档与测试基线（2026-12-22）

- `README.md` 按最终版重写（不含过程数据）。
- 测试基线：919 项 / 1 项失败 / 7 项跳过；`ruff check .` 报 12 项。失败项为 `test_flow` 按钮去重用例断言未同步「单卡最多原位更新 3 次」（测试缺陷，实现按设计工作）。
- 线上部署与工作区代码一致（2026-12-21 23:53 部署）。
- 代码复核与性能分析清单见 Obsidian 需求空间 `03-测试/03-缺陷/`（待决策，未改代码）。

### 高严重度修复（2026-12-22）

- **静默时段不再吞掉到期项**：新增 `quiet_interval_end`（`hub/config.py`）与 `catch_up_deadline`（`hub/planner.py`），计划时刻落在静默内的订阅项，补投截止从静默结束时刻起算；到期候选扩展为「昨天 + 今天」（只回溯 1 天），幂等仍按各自 `scheduled_date`；窗口期强制推送仍只处理当天。
- **pending 投递行崩溃回收**：`delivery_log` 幂等补列 `pending_at`（不新增迁移版本号）；scheduler 在启动与每个 tick 开头把超 600 秒的 pending 回收为 failed 并按原策略排重试，回收后不再占用每日上限。
- **netguard Host 头**：`guarded_request` 统一补回原始域名 Host（非 443 端口带端口），调用方显式传入优先；SNI 不变。新增 `test/test_netguard.py`。
- **引擎安装下载链**：仅允许 https + 镜像主机白名单 + 无认证信息；重定向逐跳重新校验；索引提供 sha256 时强制校验，不匹配即清理；下载大小上限收紧；保留解压路径穿越防护。
- **月度走势统计上一个自然月**（跨年取上年 12 月），月度构建路径自身刷新历史，不再依赖常规播报订阅。
- **调价预测分档统一**：机构值、自算、缓存回退三路共用单一工作日判定；早于第 9 个工作日只报方向且不输出每吨 / 每升幅度；渲染侧兜底（含 `/调价窗口`）。
- **测试与静态检查**：修正 `test_flow` 的失败断言并补「单卡最多原位更新 3 次」覆盖用例；`ruff check .` 归零。当前基线 965 项 / 0 失败 / 0 错误 / 7 跳过。
- 已知残留：Chromium 本体仍由 `playwright install` 子进程下载（不经白名单与摘要校验）；`PLAYWRIGHT_DOWNLOAD_HOST` 被清除，自定义镜像 / 企业代理会失效；跨日补投按昨日额度与昨日统计；月度订阅每省每日多 1 次行情请求。

### 中低严重度问题修复（2026-12-22 第二轮）

- 权限与流程：执行期权限重检与 visibility 重算、写操作黑名单、按钮去重键含卡片/流程代次、单卡原位更新上限检查移入锁内且失败不计数、冲突合并原子化、`_conflict_back` 回退、非法布尔/选项改为报错、`/订阅 修改 <项>` 支持指定项。
- 调度与投递：skip 当日负缓存（不再每 tick 重复构建）、手动重试前置校验且失败不改写行、事件重试恢复上下文、sender 返回 False 判失败、`retry_max=1` 语义统一、分片与合并发送计数修正、统计主体口径统一、按钮规范化单一实现。
- 配置与入口：secret 空白串保留原值、`/推送中心`/`/我的订阅`/`/立即推送` 补 `stop_event`、命令分发兜底、卸载清理竞态修复、`update_item` 缺 `params` 保留原值、限流异常改为拒绝、Web API 关停栅栏、API 样板抽取、补 API 级测试、`run_local` 递归扫描且零用例非零退出、CI 锁定 `ruff==0.17.7`、`requirements.txt` 增加 Pillow、清除「P1 仅预留」过时提示。
- 油价与前端：强制推送海报 `in_window` 一致、`_window_date_for` 按省缓存与失败可重试、`query_daily_limit=0` 表示不限制且失败不扣配额、机构值/行情解析守卫、自定义模板扫描加固（事件属性/实体与 CSS 转义解码/协议白名单/注释剥离）、残差改 `None`、统一以 `ctx.date` 计算预测、AI 背景检查 `enable`、海报缓存清理、前端时区与图标白名单、新增 `event_poll_seconds` 配置字段。
- 行为变化：非法布尔/选项报错；自定义模板资源仅允许 `data:`/`#`（`<a href>` 可 `https:`）；海报缓存保留 30 天 / 最多 200 个；手动重试前置校验失败不消耗 attempt。
- 当前基线：1058 项 / 0 失败 / 0 错误 / 7 跳过；`ruff check .` 0 项。
- 延后：`main.py` 拆分、内核去油价领域概念、明文东财 token 配置化、`delivery_log` 唯一键加 `variant_key`（需迁移 v6）。

### 结构整理与收尾（2026-12-22 第三轮）

- **`main.py` 拆分**：入口只保留装配、23 条路由注册与 terminate；指令/按钮拆入 `handlers/`（common、commands、buttons），Web API 按域拆入 `webapi/`（common、settings、providers、sessions、subscriptions、delivery、stats、engine、oil_price）。带 `@filter` 装饰的 8 个处理器以薄包装定义在 `main.py` 类体（AstrBot 按 `handler.__module__` 绑定，Mixin 继承方法不会被绑定）。
- **内核去油价领域概念**：选项触发改 `options[].trigger` 元数据；订阅摘要下沉 `provider.variant_summary()`；选项文本匹配下沉 `provider.option_input_forms()`；`hub/flow.py` 不再含 `kind/official/regular/monthly`、行政区划后缀与「每月 1 日」等字样。
- **删除东财 WTI 兜底与硬编码 token**：移除 `EASTMONEY_WTI_TOKEN`、`fetch_eastmoney_wti`、`parse_eastmoney_wti` 与 EIA 失败后的兜底调用；保留东财官方调价记录（不使用 token）。
- 当前基线：1068 项 / 0 失败 / 0 错误 / 7 跳过；`ruff check .` 0 项。

### 保留项处理与新配置（2026-12-22 第四轮）

- **迁移 v6**：`delivery_log` 唯一键加入 `variant_key`（重建表并保留旧数据与索引；v5 旧行 `variant_key=''` 兼容）。
- **官方档含今天生效**：`_official_hit` 今天优先、明天其次；生效当天的常规文本、`/油价`、海报均展示官方公告与建议；今天命中官方档时跳过机构源抓取。
- **节假日工作日**：新增 `providers/oil_price/holidays.py`（国办 2025 / 2026 年法定节假日与调休上班日，未知年份回退周一至周五），预测工作日计算接入。
- **本地宝去固定文章 ID 兜底**：删除 `show912592`，按查油价页发现最新文章（show ID 最大），失败降级卓创 / 金联创官网。
- **新配置**：油价内容源 `ai_background_enable`（bool，默认 `true`）——关闭后海报只走模板生成，不调生图模型，不读写 AI 背景缓存。
- **测试环境解耦**：`test_kernel_force_due`、`test_custom_styles`、`test_oil_provider` 改为不依赖 Pillow / 平台路径分隔符；容器（Pillow 13.0.0）内 1101 项全绿。
- 当前基线：1101 项 / 0 失败 / 0 错误 / 7 跳过（本机）；容器 1101 项全绿；`ruff check .` 0 项。

### 待实现 / 已知限制

- 群管探测仅实现飞书；其他平台群内订阅 / 管理按设计拒绝并提示私聊。
- `self_only` 项私聊送达目标按 `平台:FriendMessage:owner_sender_id` 推导，跨平台会话标识待更多平台接入后核对。
- 公共生图依赖外部生图服务；HTML 海报依赖手动安装的 Chromium 引擎（未装回退 Pillow）。
- 机构测算值的一手历史序列不可得（历史回测只能用转载样本）；隆众官网无法核对；自算系数需滚动重标定。
- 旧插件配置导入工具、彩票 / 资讯类内容源、WebUI 代建 / 代改订阅（P2）未实现。
- 真机未验证：Telegram、聊天真机到点自动推送、真机生图、配置页浏览器目检。

