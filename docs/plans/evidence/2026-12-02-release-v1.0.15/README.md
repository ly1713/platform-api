# v1.0.15 发布 + NAS 用户视角升级验收

- **版本**：v1.0.15（用户指定）
- **tag commit**：`822e46ebe8fa5844d922ac9daf68652bf7bcd104`
- **发布产物**：GitHub Release <https://github.com/ly1713/platform-api/releases/tag/v1.0.15>；
  GHCR `platform-api` 与 `platform-api-updater` 的 `v1.0.15 / v1.0 / v1 / latest`
- **NAS**：`fnos` / `192.168.2.4`，`/vol1/1000/docker/platform-api/src`，Web 端口 9100
- **路径**：v1.0.14 → v1.0.15（**无新迁移**，alembic head 仍是 0036）
- **验收方式**：真实浏览器 + CDP `Input` 域真实鼠标/键盘事件，全程点用户会点的按钮

## 结论

发布、升级、回归三项全部完成并验证通过。

| 项 | 结果 |
|---|---|
| CI | run `46972084176` success（test + build） |
| 镜像 | 两个镜像 `v1.0.15` 均已推 GHCR（amd64 + arm64） |
| Release | 已创建，非草稿非预发布 |
| NAS 版本 | `app_version=v1.0.15`，`commit=822e46e`（= tag commit），`db_in_sync=true` |
| 数据库 | `db_revision=0036 = db_head=0036`（本次无迁移） |
| 数据 | 升级前后逐项一致：2 / 9399 / 9266 / 2 / 0 / 1223 / 7154 / 7123 |
| 容器 | api / worker / updater **全部 v1.0.15**（updater 起初漏升，已修，见下） |
| 升级 job | `status=success`，`commit_verified=true`，五步全 ok |
| 前端回归 | **15/15 PASS**（`regress-result.json`） |
| 新入口验收 | **12/12 PASS**（`feature-result.json`） |
| MCP 端到端 | 43 工具、双通道连通、3 个 resource 可读、错误原文可见 |

## 本次升级通过浏览器点的路径

登录 → 系统设置 → 版本与升级 → 检查更新（发现 v1.0.15）→ 升级到 v1.0.15
→ 确认框「开始升级」→ 页面显示「升级成功」、应用版本 v1.0.15 + 「提交已核验」。

脚本 `upgrade.mjs`，截图 `shots/01..07`，结果 `upgrade-result.json`：**8 PASS / 1 FAIL**。

唯一 FAIL 是清理规则漏了一种**预期内**的断连：
`ERR_INCOMPLETE_CHUNKED_ENCODING`——容器重建那一刻正在飞的 chunked 响应必然中断，
与本次代码无关。已把该模式加进 `upgrade.mjs` 的过滤列表（与
`ERR_CONNECTION_REFUSED` / `ERR_CONNECTION_RESET` 同类）。其余 8 项全绿，包括
「终态显示新版本 v1.0.15 + 提交已核验」。

## CI 拦住的一个真问题：MCP 在 CI 里从未被验证

**首次 tag（run `46970097123`）test 阶段就红了**，3 条测试失败：

```
FAILED test_self_check_reports_backend_error_as_one_line      SystemExit: 需要安装 MCP SDK
FAILED test_list_tools_never_return_a_bare_empty_list         ModuleNotFoundError: No module named 'mcp'
FAILED test_list_tools_envelope_keeps_items_and_count         SystemExit: 需要安装 MCP SDK
```

根因不在代码：`release.yml` 只装 `--extra postgres --extra dev`，**没有 `--extra mcp`**。
于是 7 条 `importorskip("mcp")` 静默跳过、3 条直接报错——**MCP 表面在 CI 里从来没被
真正验证过**，而这次发布的核心改动恰好就是 MCP（19 → 43 工具、错误通道、列表信封）。

修复（`822e46e`）：
1. `uv sync` 加上 `--extra mcp`；
2. 新增一步断言，与既有的迁移测试断言同构——出现 `skipped` 或
   `ModuleNotFoundError` 就 `exit 1`。

**断言有效性已验证**（不是写完就算）：用 `PYTHONPATH` 遮蔽 `mcp` 模拟「没装」，
结果 10 skipped + 3 failed，`grep -qi skipped` 必然命中 → 红灯；装上后 17 passed、
0 skipped。随后删掉旧 tag、重推 main、重打 v1.0.15（删 tag 前确认过没有产出任何
Release 或镜像，重打是安全的）。

## 升级中被发现并修掉的问题：updater 边车没跟着升（第三次）

升级后 `.env` 是 `PLATFORM_VERSION=v1.0.15` 但 `PLATFORM_UPDATER_VERSION=v1.0.14`，
`platform-updater` 容器仍是旧镜像。**这是 v1.0.13、v1.0.14 之后的第三次**——
升级器只改 `PLATFORM_VERSION`，边车变量单独钉着就不会动。

已把 `.env` 两个变量都钉到 v1.0.15 并 `docker compose --profile updater up -d` 重建，
复核三个容器全部 v1.0.15 且 healthy。修改前备份了 `.env.bak-20261202T2135Z`。

> 这已经不是偶发：升级器的 `pin` 步骤应该**同时**写两个变量，否则每个版本都要人工补一刀。
> 本次没改升级器代码（不在发布范围内），已记入下方「下一版该修的」。

## 新入口验收（12/12 PASS）

`feature.mjs` / `feature-result.json` / 截图 `shots/10..15`：

- **能力探测接口匿名可读**：`GET /api/system/capabilities` 匿名 200，返回
  `{"capabilities":[{key:transcription,...}]}`，不含任何凭证字样
- 登录进入工作台
- 素材库存在「转录」入口（精确匹配到 2 个「转录」，另有 58 个「重新转录」）
- **能力可用时转录闸门放行、不误挡**：点「转录」后没有出现「暂时无法转录」说明
- 队列接口（`/api/pipeline/jobs`）可读
- 模型接入页可打开；**星算账号登录表单仍在**（邮箱框 + 三步步进 + 粘贴密钥回退）
- 供应商卡片余额指标仍在
- **AI 接入页工具数 = 43**（读的是后端 `/api/agent/manifest` 的 `tool_count`）
- 无页面报错

### 两处「假阳性」是脚本缺陷，已修掉

第一次跑有两条断言 PASS 得不可靠，都已修正并复跑：

1. **`{"open":false}` 却判 PASS** —— 能力可用时本来就不该弹框，那么「没弹框」既可能
   是闸门正确放行，也可能是**根本没点到按钮**，两者在断言上长一样。改成先断言
   「页面上确实存在转录入口」，再按能力状态分两支判断。
2. **点到了「重新转录」** —— 用 `includes('转录')` 会先撞上「重新转录」（NAS 上 58 个，
   而「转录」只有 2 个），验的不是同一条路径。改成精确匹配。

## MCP 端到端（本地，同版本代码）

在本地起一份桌面版（`python -m app.desktop`），建真实 Key 后跑
`python -m mcp_server.server --self-check`：

```
工具数      : 43
✅ 工具通道连通，当前账号数：0
✅ resource 通道连通：contract 1134 字符，判据表 399 字符
```

再逐条验错误通道（走真实 HTTP，不是 mock）：

| 验证点 | 结果 |
|---|---|
| 四个列表工具空库返回 | `{count: 0, items: []}`，不是裸 `[]`（避免 SDK 转出零内容块） |
| `delete_asset(confirm=False)` | `ToolError`，原文「后端返回 HTTP 422：删除素材必须显式确认：confirm=true」 |
| `breakdown://contract` | 1134 字符纯文本，不因 `.json()` 崩 |
| `breakdown://rules/hook-criteria` | 399 字符 |
| `breakdown://packet/999999` | `ResourceError`「目标不存在（HTTP 404）：素材不存在」 |

## 回归（升级后，15/15）

`regress.mjs` / `regress-result.json` / 截图 `shots/20-21`：

- 未带会话访问 `/api/assets` → **401**（在登录前发请求，`credentials: 'omit'`）
- 9 个路由（overview / accounts / crawl / assets / followed-creators / pipeline /
  models / ai / system）全部渲染、无 5xx、无页面报错
- 素材库读到真实存量 **9266 条**
- 诊断接口可读
- **能力探测接口可读**（本次新增项）
- 全程 `console_errors` / `page_errors` / 5xx 均为空

## 没验到的部分（如实说明）

**「缺依赖时点转录弹说明」这条分支在 NAS 上没验到。** NAS 镜像自带
faster-whisper + FFmpeg，`capabilities` 返回 `available: true`，走的是「放行」分支。
这条分支只验到了接口层：本地桌面版（未装转录组件）返回
`available: false` 且 `user_message` 是「本机缺少语音识别引擎（faster-whisper），
因此暂时无法转录。」——但**没有被真实点击触发过一次弹窗**。

要验它需要一个不含转录组件的部署（桌面绿色包首发形态就是这样的），等桌面包真正
构建出来后再补这一条。

## 文件

| 文件 | 内容 |
|---|---|
| `git-baseline.txt` | 发布前基线（head、v1.0.14..HEAD 提交、alembic head） |
| `pre-upgrade-baseline.txt` | NAS 升级前快照（version JSON、.env、容器、数据量） |
| `release-artifacts.txt` | CI run、Release、GHCR 双架构 digest |
| `nas-upgrade-state.txt` | 升级后终态 + 前后数据逐项对照 |
| `upgrade.mjs` / `feature.mjs` / `regress.mjs` | 三个验收脚本 |
| `cdp.mjs` | 最小 CDP harness（真实 Input 事件；Node 内建 WebSocket，无 `ws` 依赖） |
| `upgrade-result.json` / `feature-result.json` / `regress-result.json` | 验收结果 |
| `shots/` | 全部截图 |

## 下一版该修的（本轮没动）

1. **升级器 `pin` 步骤应同时写 `PLATFORM_VERSION` 和 `PLATFORM_UPDATER_VERSION`。**
   已经连续三个版本（v1.0.13 / v1.0.14 / v1.0.15）都需要人工补这一刀。这是产品
   缺陷不是运维习惯问题——升级完边车还是旧版本，下一次升级的逻辑就跑在旧代码上。
2. **桌面绿色包还没有构建流水线。** `scripts/build_desktop_bundle.sh` 已经写好并能
   通过语法检查，但没有 CI job 真的产出 Windows/macOS 包。这一版验的是「启动器
   能在本机把后端拉起来」（本地真跑过 36 条迁移 + SIGTERM 优雅退出无孤儿），
   **不是一个能发给用户下载的安装包**。
3. **「缺依赖时弹转录说明」需要一次真实触发验收**（见上）。
