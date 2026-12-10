# 自动加工开关（转录 / 速览）默认开启 + 搬到处理队列页顶部 · 真浏览器验收

对应总账条目 `CFG-36`（`docs/known-issues.md`）。
验收脚本：`platform-api/scripts/acceptance_auto_process_toggle_ui.py`
本目录产物：`report.json`（30 项检查全 PASS）、`pipeline-*.png`、`settings-signpost.png`。

## 守的是什么

用户的原话：

> 这个藏的有些太深了 而且我觉得应该是默认打开的，你需要修改一下

拆成四条可验的事实：

1. **默认就是开的**——新库不写任何设置，`GET /api/system/process-settings` 就该返回
   `auto_transcribe=true` / `auto_analyze=true`；
2. **一眼能看到**——在「处理队列」页顶部常驻，落在首屏内，不用点进设置页再翻 tab；
3. **点一下真落库，而且一次只改一个**——切转录不许顺手把速览改掉；
4. **一份配置只有一个写入点**——设置页原来的位置不再有第二个开关，只留指路牌。

## 改了什么

| 文件 | 改动 |
|---|---|
| `app/core/process_settings.py` | `_DEFAULTS` 里两个键 `False → True`。读取侧的兜底值就是这个字典，所以没有 KV 行的部署升级后**自动**变开启，不需要迁移脚本 |
| `web/src/pages/Pipeline.vue` | 新增 `.pq-auto-proc` 常驻条：两个 `role="switch"` 开关 + 「按来源单独设」链接 + 两条前提提示。开关**不进 5 秒轮询**，只在 `onMounted` 读一次，避免刚点的值被下一次轮询用旧值盖回去 |
| `web/src/pages/Settings.vue` | 「视频理解」tab 里两个 `el-switch` 换成 `.proc-elsewhere` 指路牌；`saveProcessSettings` 的 PUT body **刻意不再带这两个键** |
| `tests/test_account_storage_api.py` | 钉住新默认值 + 部分键 PUT 的行为（只带 `auto_transcribe` 时 `auto_analyze` 必须原样保留） |

`saveProcessSettings` 不带这两个键是必须的：PUT 是整批写入，前端持有的 `proc` 对象是
打开设置页那一刻的快照。若一并提交，用户改任何一个热度阈值都会把队列页刚设的值
覆盖回旧值——这正是「两个写入点」会产生的错，而不是理论风险。

## 隔离实例怎么起的

全部在 `127.0.0.1` 上，不碰 dev 库、不碰 NAS：

| 组件 | 取值 |
|---|---|
| 数据库 | 全新 SQLite：`/tmp/xsai-accept-autoproc/data/platform.db`（启动日志 `Running stamp_revision -> 0039`，即空库） |
| API + 前端 | `127.0.0.1:9322`，`PLATFORM_SERVE_FRONTEND=true` 托管 `app/static`（本轮 `npx vite build` 产物）；`PLATFORM_SUBSCRIPTION_SCAN_INTERVAL=0`、`PLATFORM_ACCOUNT_CHECK_INTERVAL=0` 关掉后台调度 |
| 管理员 | `POST /api/auth/setup` 现场设置，token 用于浏览器 localStorage 与 `xsai_session` Cookie |
| 模型供应商 | **0 个**——这是有意的：正好真实覆盖「速览开着但没配文字分析模型」那条警告 |

**为什么用空库而不是克隆 dev 库**：这一次要验的核心就是「默认值」，空库是唯一能证明
「不写设置也是开着」的环境。克隆库会带上 dev 库的 `system_setting` 行，反而验不到兜底路径。

## 这一轮的实测（30/30 PASS）

关键几条：

| 检查 | 实测值 |
|---|---|
| 默认 `auto_transcribe` / `auto_analyze` | `true` / `true`（空库，无 KV 行） |
| 条形位置 | `.pq-auto-proc` 有 1 个，`bounding_box.y + height <= 1000`（1440×1000 首屏内） |
| 点关转录后后端 | `auto_transcribe=false`，`auto_analyze` 仍 `true` |
| 界面同步 | `.ui-switch.on` 从 2 个变 1 个 |
| 依赖提示 | 「速览读的是转录文本，所以转录会照常跑」出现；速览关掉后消失 |
| 缺模型警告 | 「速览会跳过：还没配文字分析模型」+「去模型接入分配 →」出现；速览关掉后消失 |
| 设置页「视频理解」pane | 只剩 1 条「自动转录 / 自动速览」且是 `<a class="proc-elsewhere">`；该 pane 内 `.el-switch` 计数 0 |
| 点指路牌 | 真实点击后 `page.url` 以 `#/pipeline` 结尾 |
| 390px | `scrollWidth - clientWidth = 0`，条形仍在 |
| console / pageerror / 5xx | 全空 |

截图：

- `pipeline-bar-both-on.png` — 两个开关都是「开」（默认状态）
- `pipeline-bar-analyze-only.png` — 关掉转录后，依赖提示出现
- `pipeline-warn-no-text-model.png` — 没配文字分析模型时的跳过警告
- `pipeline-top.png` / `pipeline-transcribe-only.png` — 整页（含下方队列）
- `settings-signpost.png` — 设置页指路牌，原来的开关已不在
- `pipeline-narrow.png` — 390px 窄屏，条形换行不溢出

## 一个自查修正（记下来，避免下次重犯）

第一轮跑出 2 条 FAIL：在设置页数出「自动转录」有 2 条、`.el-switch` 有 1 个。
不是回归——`el-tab-pane` 是 `v-show` 隐藏，**未激活 tab 的 DOM 仍在页面上**，
而「爆款拆解」tab 里有一个同名但不同义的「自动转录」（命中阈值后要不要给拆解补转录）。
断言必须限定在 `#pane-process` 内。这是验收脚本的定位范围问题，产品行为本身是对的。

## 回归

见 `docs/known-issues.md` 的 `CFG-36` 关闭记录。
