# astrbot_plugin_push_hub（推送中心）

AstrBot 插件：把「管理员配置推送目标 + 固定内容」的推送方式，重构为**订阅制 + 多内容源**的聚合推送平台。会话内自助订阅、修改、退订；内容源只实现 Provider 契约即可接入；统一调度、投递、审计与投递日志。

- 平台要求：AstrBot `>=4.29.1,<5`（按钮模式需 `>=4.29.4`，低版本自动回退文本菜单）
- 支持平台：`aiocqhttp` / `telegram` / `lark`（按钮白名单可在配置页调整）
- 数据目录：`<AstrBot data>/plugin_data/astrbot_plugin_push_hub/hub.db`

## 功能

- **订阅制**：群管理员管理本群订阅、私聊本人管理本人订阅；订阅 / 修改 / 退订都是逐步交互向导，支持**按钮 + 文本编号菜单双模**。
- **多内容源**：内置「测试订阅源」与「油价」两个内容源；新增内容源只实现 Provider 契约，不改内核。
- **统一调度与投递**：30 秒 tick、到期与补投窗口、变体展开、幂等抢占、失败重试退避、每日上限、静默时段、窗口期强制推送、事件触发。
- **能力协商**：按「目标能力 × 内容形态」决定发送内容，能力不足自动降级（图片 → 文字），文字与按钮合并为同一条消息。
- **油价内容源**：常规播报 / 调价公告 / 月度走势、主动查询（`/油价`、`/调价窗口`）、调价预测（本地宝 + 卓创 / 金联创 / 隆众价格中心多源交叉校验）、HTML + Chromium 海报（10 套内置风格 + 自定义模板）。
- **WebUI 独立配置页**：平台设置、内容源配置、订阅管理、投递日志、统计。
- **可观测**：每条推送可追溯（订阅主体、内容源、参数、变体、投递状态、失败原因、内容快照），写操作全部审计。

## 指令

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/推送中心` | 所有人 | 展示内容源启用 / 健康状态与可用指令 |
| `/订阅 [内容源] [参数] [时间]` | 群管（群）/ 本人（私聊） | 无参数进入向导；带参数一次性直达；`/订阅 修改` 进入修改 |
| `/我的订阅` | 所有人 | 只读列出本会话订阅项（参数、频率时刻、暂停状态） |
| `/修改订阅` | 群管（群）/ 本人（私聊） | 选订阅项 → 只改参数 / 只改频率与时刻 / 全部 → 差异确认（item_id 不变，冲突可合并） |
| `/退订 [序号或内容源]` | 群管（群）/ 本人（私聊） | 无参数进入多选确认；`/退订 全部` 清空 |
| `/立即推送 <内容源>` | 群管（群）/ 本人（私聊） | 立即向本会话推送一条 |
| `/油价`、`/调价窗口` | 需订阅授权 | 油价内容源查询指令 |

推送消息按钮（测试订阅源）：`🔄 再发一条`（每会话 + 内容源 + 当天最多 3 次）、`✅ 已收到`（回执）。

## 权限模型

只保留**会话内身份**，不设插件超级管理员、不读 AstrBot 全局管理员配置：

- **群管理员**：群会话中经平台群管探测确认的群主 / 群管理员，管理本群订阅。
- **个人用户**：私聊会话本人，管理本人私聊订阅。
- **群内普通成员**：`group_member_subscribe=off`（默认）不可在群内订阅；为 `allow` 时可创建仅自己可见（`visibility='self_only'`，私聊送达）的订阅项。
- **探测不可用**（探测器缺失 / 返回 None / 抛异常）：不设兜底、不回退 AstrBot 管理员；群内订阅 / 管理操作直接拒绝并提示到私聊处理。当前仅飞书实现群管探测，其他平台均走此路径。
- **查询授权门控**：黑名单 → 内容源停用 → 无需订阅的内容源放行 → 群管豁免 → 本群 / 本人存在生效订阅项。生效订阅项 = 主体 `active` + 项 `enabled=1` + `frequency != 'off'` + 未退订。
- **黑名单与上限**：会话黑名单与每会话订阅项上限在流程预检与落库前均校验。
- **平台级管控**由 AstrBot 管理员经插件 WebUI 完成。

## 配置

### 平台设置（WebUI「扩展功能 → 推送中心 → 设置」）

| 字段 | 标签 | 类型 | 默认 | 范围 |
| --- | --- | --- | --- | --- |
| `group_member_subscribe` | 群内个人订阅策略 | select | `off` | `off` / `allow` |
| `max_items_per_target` | 每会话订阅项上限 | int | 10 | 1–100 |
| `blocked_targets` | 会话黑名单 | list | `[]` | 会话多选 |
| `daily_delivery_limit` | 每日投递上限 | int | 20 | 0–10000 |
| `quiet_hours` | 静默时段 | string | `23:00-07:00` | `HH:MM-HH:MM` 或 `off`（左闭右开，支持跨日） |
| `retry_max` | 投递失败最大重试次数 | int | 3 | 0–10 |
| `catch_up_minutes` | 补投窗口（分钟） | int | 120 | 0–1440 |
| `window_force_enable` | 窗口期强制推送 | bool | `true` | — |
| `ui_mode` | 交互模式 | select | `auto` | `auto` / `buttons` / `text` |
| `button_platforms` | 按钮平台白名单 | list | `telegram,lark,dingtalk` | 已注册平台多选 |
| `button_action_timeout` | 按钮过期时间（秒） | int | 120 | 10–3600 |
| `flow_step_timeout` | 单步超时（秒） | int | 60 | 5–600 |
| `flow_max_seconds` | 流程最长时长（秒） | int | 300 | 30–3600 |
| `flow_max_invalid` | 单步连续非法输入上限 | int | 3 | 1–10 |
| `image_enable` | 启用公共生图 | bool | `true` | — |
| `image_service` | 生图服务标识 | string | `""` | — |
| `image_aspect_ratio` | 生图画幅比例 | string | `3:4` | — |
| `image_timeout` | 生图超时（秒） | int | 120 | 30–600 |

非法值回退默认并记日志；保存后热更新，无需重启。插件卡片「配置」弹窗不显示这些字段（`_conf_schema.json` 中标记 `invisible`，声明本身用于保证配置持久化）。

### 油价内容源配置

| 字段 | 标签 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `app_key` | 行情接口密钥（ShowAPI appKey） | secret | `""` | 必填；配置页说明含官网链接 |
| `inst_sources` | 调价预测来源 | priority_list | `[bendibao, sci99, jlc]`（可选 longzhong 隆众价格中心） | 可拖拽调整优先级 |
| `inst_verify` | 校验调价来源 | bool | `true` | 卓创 / 金联创 / 隆众官网交叉校验 |
| `forecast_enable` | 启用调价预测 | bool | `true` | — |
| `window_days` | 预测窗口期（天） | int | 4 | 1–15，含调价日当天 |
| `query_daily_limit` | 每日查询上限 | int | 10 | 0–1000，0 = 不限制；查询失败不扣配额 |
| `event_poll_seconds` | 事件轮询间隔（秒） | int | 600 | 60–3600 |
| `gen_styles` | 海报风格 | objects | `[]` | 内置 + 自定义风格列表 |
| `gen_style_mode` | 风格选择方式 | select | `rotate` | `rotate` / `fixed` |
| `ai_background_enable` | 模型生成海报背景 | bool | `true` | 关闭后海报只走模板生成（自带装饰背景），不调生图模型、不读写 AI 背景缓存 |

### 海报风格与渲染引擎

- **内置 10 套风格**：红色促销、晴空卡通、米白简约、暖彩水彩、深蓝夜色（支持 AI 背景）；手账种草风、汽车杂志风、民生提醒风、通勤插画风格、国潮水墨风。
- **自定义 HTML 模板**：配置页「上传 HTML 模板」，上限 50 个，名称 ≤ 40 字符，画布 1080×1440 / 1080×1920 / 1080×1080 / 1440×1080，单文件 ≤ 512KB；拒绝脚本 / 事件属性 / 外链资源（资源仅允许 `data:` 与 `#`，`<a href>` 可 `https:`），去注释并解码后校验，必须包含 `{{rows_html}}` 占位符；可「恢复默认风格」。
- **渲染引擎**：配置页「海报渲染引擎」卡片提供状态查询、手动安装与删除；未安装时自动回退 Pillow 海报，再不可用则只发文字。
- **AI 背景开关**：油价内容源配置 `ai_background_enable`（默认开）；关闭后海报只走模板生成（自带装饰背景），不调生图模型，也不读写 AI 背景缓存。

## 内容源

| 内容源 | id | 能力 | 参数 | 事件 | 查询指令 |
| --- | --- | --- | --- | --- | --- |
| 测试订阅源 | `demo` | 文字 | 主题（多选）、详情（布尔） | 无 | 无 |
| 油价 | `oil_price` | 文字 / 图片 / 生图 / 主动查询 / 事件 | 播报类型（多选：油价播报 / 调价公告 / 月度走势）、省份（多选）、油号（多选）、显示预测（布尔）、生成海报（布尔） | 调价公告 | `/油价`、`/调价窗口` |

订阅项参数可为多值，调度期按「类型 × 省份」展开为变体（调价公告去重为单条），幂等键含变体。

### 扩展新内容源

实现 `hub/provider.py` 的 `Provider` 契约：声明能力、参数规格、配置字段、频率与事件、查询指令与健康检查，在 `providers/__init__.py` 注册即可。内容源只产出 `Content`，不发送、不写投递日志。

可选扩展：参数选项可带 `"trigger": "event"`（事件触发）或 `"schedule"`（默认）；可选实现 `variant_summary(params, frequency, weekdays, time_hhmm)`（订阅摘要文案）与 `option_input_forms(text)`（提示用户输入的可匹配形式）。内核据此驱动向导，不包含任何内容源专属概念。

## 调度与投递

- **到期**：主体 `active`、项 `enabled`、未退订、频率 daily / weekly（weekly 需命中周几，空视为每天）；补投截止 = `max(计划时刻, 静默区间结束时刻) + catch_up_minutes`，候选含「昨天 + 今天」（跨零点回溯 1 天）。
- **幂等**：`delivery_log` 抢占式写入（`ON CONFLICT DO NOTHING`），同一订阅项变体同一天只投递一次；超过 600 秒的 pending 在启动与 tick 开头回收为 failed 并排重试。
- **skip 负缓存**：内容源返回 None 时写当日负缓存，避免补投窗口内重复构建。
- **手动重试**：与正常投递共用前置校验（主体状态、黑名单、静默、每日上限），校验失败不改写记录。
- **重试**：失败且可重试时按 `5 × attempts` 分钟退避，超过 `retry_max` 标记失败；永久错误与「已发出部分内容」的失败不重试。
- **频控**：每日投递上限按订阅主体当日 `sent + pending` 计数；静默时段内不投递。
- **窗口期强制推送**：开启时，调价窗口期内（`0 ≤ 调价窗口日 − 今天 < window_days`）按订阅项自身时间强制推送一次。
- **事件触发**：按内容源轮询事件（默认 600 秒），命中后投递对应变体。
- **能力协商**：目标不支持图片时只发文字；生图失败只发一条文字；不支持按钮的通道跳过按钮并标记降级；长文本按 4000 字符分片。
- **失败隔离**：单内容源、单订阅项、单目标失败互不影响。

## 数据模型

SQLite（WAL、`busy_timeout`、外键约束），迁移版本 v1–v5：

| 表 | 用途 |
| --- | --- |
| `subscriptions` | 订阅主体（会话） |
| `subscription_items` | 订阅项（参数、频率、时刻、可见性、所有者、退订时间；两个部分唯一索引） |
| `delivery_log` | 投递记录（状态、尝试次数、重试时间、失败原因、内容快照、变体键） |
| `content_cache` | 内容缓存 |
| `provider_state` | 内容源状态 |
| `audit_log` | 审计 |
| `seen_sessions` / `flow_sessions` | 会话记录 / 向导草稿 |

## WebUI 与 Web API

配置页路由：`#/settings`、`#/providers`、`#/providers/<id>`、`#/subscriptions`、`#/subscriptions/item/<id>`、`#/logs`、`#/stats`。

API 挂载前缀 `/api/plug/astrbot_plugin_push_hub/`：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET / POST | `settings/get`、`settings/save` | 平台设置读写 |
| GET | `providers/list` | 内容源列表 |
| GET / POST | `providers/config/get`、`providers/config/save` | 内容源配置读写 |
| POST | `providers/toggle`、`providers/test-send` | 启停内容源、发送测试消息 |
| GET | `sessions/list` | 会话选择器 |
| GET | `subscriptions/list`、`subscriptions/item/get` | 订阅总览、订阅项配置 |
| POST | `subscriptions/manage` | 暂停 / 恢复 / 批量操作 / 统一时刻 / 退订 / 删除退订记录 / 修改配置 |
| GET / POST | `delivery/logs`、`delivery/retry` | 投递日志、手动重试 |
| GET | `stats/overview?days=` | 统计概览 |
| GET / POST | `poster-engine/status`、`poster-engine/install`、`poster-engine/remove` | 渲染引擎 |
| GET | `oil-price/poster-preview`、`oil-price/poster-style-defaults` | 海报预览、恢复默认风格 |
| GET / POST | `oil-price/custom-style/list`、`upload`、`delete`、`example` | 自定义模板管理 |

写操作写 `audit_log`，不记录 secret 明文。

## 目录结构

```text
astrbot_plugin_push_hub/
├── main.py                  # 入口：装配、23 条路由注册、terminate；8 个带 @filter 装饰的处理器定义在此（AstrBot 按 handler.__module__ 绑定）
├── handlers/                # 指令、命令分发与按钮回调（common / commands / buttons，提供 _impl_* 实现）
├── webapi/                  # Web API 按域拆分（common / settings / providers / sessions / subscriptions / delivery / stats / engine / oil_price）
├── metadata.yaml            # 元信息 + views 声明
├── _conf_schema.json        # hub / providers 顶层声明（invisible）
├── hub/                     # 内核（与内容无关）
│   ├── config.py / settings.py / db.py / models.py
│   ├── permissions.py / lark_probe.py / subscription.py
│   ├── flow.py / flow_render.py / commands.py
│   ├── planner.py / scheduler.py / cache.py / state.py
│   ├── render.py / imagegen.py / htmlshot.py / engine_install.py
│   ├── delivery.py / transports.py / feishu.py / netguard.py / targets.py
│   ├── sessions.py / insights.py / audit.py / i18n.py
├── providers/
│   ├── test_source.py       # 测试订阅源
│   └── oil_price/           # 油价内容源（参数 / 来源 / 预测 / 内容 / 图表 / 海报 / 自定义风格 / config_utils 配置转换）
├── views/config/            # WebUI 独立配置页
└── test/                    # 测试与本地 AstrBot 桩
```

## 本地开发

```bash
ruff check .
ruff format --check .
python test/run_local.py
```

`test/run_local.py` 不依赖 AstrBot 容器与 pytest：它把 `test/_local` 作为 `astrbot` 桩注入 `sys.path` 后运行全部 `test_*.py`。油价海报的 Pillow 回退用例在未安装 Pillow 时自动跳过。

## 已知限制

- 群管探测仅实现飞书；其他平台群内订阅 / 管理按设计拒绝并提示私聊。
- 公共生图依赖外部生图服务；HTML 海报依赖手动安装的 Chromium 引擎。
- 机构测算值的一手历史序列不可得，历史回测只能用转载样本；隆众资讯已通过价格中心 `getRollBar` 接口自动获取并纳入校验；本地宝文章未更新时依赖官网交叉校验覆盖旧值。
- 工作日按 `holidays.py` 内置的 2025 / 2026 年法定节假日与调休表计算，2027 年及以后需按国办通知补录（未补回退周一至周五）。
- 本地宝机构预测文章从「查油价页」发现最新一期（按 show 文章 ID 最大），不再有写死文章 ID 兜底；发现失败直接降级卓创 / 金联创官网。
- 彩票、资讯类内容源与旧插件配置导入工具尚未实现；WebUI 代建 / 代改订阅未做。

## 致谢

通用推送目标识别（`resolve_target`）与本地测试桩的组织方式沿用 `momolee-gg/astrbot_plugin_oil_price`。
