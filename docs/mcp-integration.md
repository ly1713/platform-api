# 让 AI（Claude Code / Codex）用上平台能力

> 面向**第一次接触**的人。全程约 3 分钟，不需要懂代码。
> 目标：让 AI 助手能替你「查账号状态 / 扫码登录 / 建采集任务 / 拿转录」等。

## 最快路径：把提示词直接交给 Agent

如果你在用 Codex / Claude Code，**不用自己敲命令**。打开平台网页 → 「AI 接入」→「MCP 接入」，
按向导填三项，然后点 **「复制给 Agent」**，把整段提示词粘贴进对话框即可。

向导会要求：

| 字段 | 填什么 |
|------|--------|
| 平台地址 | 同一台机器填 `http://127.0.0.1:9100`；Agent 在别的机器填局域网地址，例如 `http://<局域网IP>:9100` |
| API Key | 第 1 步在「API Key」页创建后复制的 `sk-...` |
| platform-api 目录 | 例如 `~/platform-api` |

Agent 收到提示词后会自己完成：安装 MCP 依赖 → 运行自检 → 写客户端配置 → 用 `list_accounts` 验证。
页面下方仍保留手动配置，供 Agent 无法执行终端命令时使用。

---

## 它是怎么工作的（一句话）

平台对外提供一套 **API**（用 API Key 鉴权）。MCP 是一个**小翻译层**，
本地跑起来后，Claude Code / Codex 就能直接调用这套 API —— 你不用手敲任何 HTTP 请求。

```
Claude Code / Codex  ──(MCP 协议)──>  mcp_server（本地小进程）  ──(HTTP + API Key)──>  平台后端
```

---

## 第 1 步：创建 API Key（在网页上点）

1. 打开平台网页（默认 <http://127.0.0.1:9100>）。
2. 左侧进入 **「AI 接入」** 页。
3. 点 **「创建 Key」**：
   - **名称**：随便起，例如 `我的Claude`。
   - **权限范围**：勾 `read`（查询）+ `operate`（建任务/登录）。要改设置再加 `admin`。
   - **限流/分**：默认 60 即可。
4. 点「创建」后，**弹窗里那串 `sk-...` 只会显示这一次**，立刻复制保存。

> 丢了不要紧，回本页「吊销」旧的、重新建一个即可。

---

## 第 2 步：安装依赖（只需一次）

在 `platform-api` 目录下：

```bash
cd ~/platform-api
uv sync --extra mcp          # 安装 MCP SDK（必需）
```

---

## 第 3 步：先自检（强烈建议）

设置两个环境变量后用 `--self-check` 验证「能不能连上后端、Key 有没有效」——
**这一步不启动 MCP**，纯粹排错，比直接接进 Claude Code 再猜要快得多。

```bash
cd ~/platform-api
PLATFORM_API_BASE=http://127.0.0.1:9100 \
PLATFORM_API_KEY=sk-你刚复制的key \
uv run python -m mcp_server.server --self-check
```

看到这样就是通了（**工具通道和 resource 通道各验一次**——只验工具的话，
resource 全废也会显示成功，这是踩过的坑）：

```
MCP server : xsai-platform
API base   : http://127.0.0.1:9100
API key    : 已配置 sk-XXXXXXXX…
工具数      : 55
✅ 工具通道连通，当前账号数：N
✅ resource 通道连通：contract 1134 字符，判据表 399 字符
工具清单：
  - check_account
  - create_crawl_task
  ...
resource 清单：
  - breakdown://contract
  - breakdown://rules/hook-criteria
  - breakdown://packet/{asset_id}（模板，需真实 asset_id）
```

常见报错：
- `❌ 未配置 PLATFORM_API_KEY` → 环境变量名写错了，必须是 `PLATFORM_API_KEY`。
- `❌ 工具通道不通：权限不足（HTTP 401）：…` → Key 无效或已被吊销，重新在第 1 步建一个。
- `❌ resource 通道不通：…` → Key 有工具权限但读不了规则（通常是 `read` scope 没勾）。
- `❌ 连不上后端` → 平台没启动，或 `PLATFORM_API_BASE` 地址/端口不对。

> 环境变量两个：
> - `PLATFORM_API_BASE`：后端地址。**Claude Code / Codex 与后端不在同一台机器时**，填后端实际 IP，例如 `http://<局域网IP>:9100`。
> - `PLATFORM_API_KEY`：第 1 步复制的 `sk-...`。

---

## 第 4 步：接进 Claude Code / Codex

### Codex（`~/.codex/config.toml`）

在文件末尾追加（把路径和 key 换成你的）：

```toml
[mcp_servers.xsai-platform]
command = "uv"
args = ["run", "--project", "~/platform-api", "python", "-m", "mcp_server.server"]
cwd = "~/platform-api"

[mcp_servers.xsai-platform.env]
PLATFORM_API_BASE = "http://127.0.0.1:9100"
PLATFORM_API_KEY  = "sk-你复制的key"
```

保存后**重启 Codex**，用 `/mcp` 查看，应能看到 `xsai-platform` 及其工具。

### Claude Code（命令行一条搞定）

```bash
claude mcp add xsai-platform \
  --env PLATFORM_API_BASE=http://127.0.0.1:9100 \
  --env PLATFORM_API_KEY=sk-你复制的key \
  -- uv run --project ~/platform-api python -m mcp_server.server
```

然后在 Claude Code 里输入 `/mcp` 确认连接。

---

## 另一种接法：只填 URL（不用装源码，局域网 / Docker 用这个）

上面第 2~4 步都要求机器上有 `platform-api` 源码目录。**Docker / NAS 部署的用户
机器上通常没有源码**，所以平台另外把同一批工具挂成了一条 HTTP 端点 `/mcp`。
用这条通道时，客户端配置里只有**一个 URL + 一个 Key**，不需要目录、不需要 `uv`、
不需要装任何东西。

两条通道的工具**完全是同一份定义**（`mcp_server/server.py`），能力一模一样，
区别只是「谁来跑那个小进程」：

| | stdio（第 2~4 步） | 远程 URL（本节） |
|---|---|---|
| 谁跑 MCP 进程 | 你的电脑 | 平台后端自己 |
| 客户端要什么 | 源码目录 + `uv` + Key | URL + Key |
| 适合 | 本机开发 | Docker / NAS / 局域网 / 手机 |
| 默认能否写操作 | 能 | **只能读**（见下） |

### 第 1 步：在服务端打开这个开关

**默认是关的**，不开的话 `/mcp` 根本不存在（访问会落到前端页面）。

关键在 `docker-compose.yml` 或 `.env` 里加三行，然后重启服务：

```dotenv
PLATFORM_MCP_REMOTE_ENABLED=true
# 填这台机器在局域网里的地址；不写端口 = 任意端口
PLATFORM_MCP_ALLOWED_HOSTS=192.168.2.4
# 想让远程也能建任务/扫码登录，再打开这个（默认 false）
PLATFORM_MCP_REMOTE_ALLOW_OPERATE=false
```

### 第 2 步：填客户端配置

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.xsai-platform]
url = "http://192.168.2.4:9100/mcp"

[mcp_servers.xsai-platform.http_headers]
Authorization = "Bearer sk-你复制的key"
```

Claude Code：

```bash
claude mcp add --transport http xsai-platform \
  http://192.168.2.4:9100/mcp \
  --header "Authorization: Bearer sk-你复制的key"
```

### 三件必须知道的事

**1. `PLATFORM_MCP_ALLOWED_HOSTS` 写错 = 一直 421。**

MCP 协议要求服务端校验 `Host` 头（防 DNS rebinding 攻击），而且 SDK 是**精确
匹配**，不支持 `192.168.*` 这种通配。所以：

- 留空 → 只允许 `127.0.0.1` / `localhost`，**从局域网访问一律 421**；
- 写 `192.168.2.4` → 自动补成 `192.168.2.4:*`，该机器任意端口都行；
- 写 `192.168.2.4:9100` → 只认这一个端口；
- 写 `*` → 不校验，安全性交给反代/防火墙（明确知情才这么写）。

报错长这样：`421 Invalid Host header`。看到它就回来改这一行，不是 Key 的问题。

**2. 远程默认只能读。**

写操作（建采集任务、扫码登录、改 Cookie、删素材）在远程通道下默认被拒，报错里
会写 `PLATFORM_MCP_REMOTE_ALLOW_OPERATE`。这么设计是因为写权限里包含「替你登录
账号」，而开放到局域网等于开放到「任何能连到这台机器的人」。

在局域网内自己用，把它设成 `true` 即可。

**例外（不需要开这个开关，默认就能用）**：爆款拆解这条协议本体，以及导出文档。
它们是「外部 agent 替你干活」，不碰账号登录态、也不建采集任务：

| 工具 | 为什么放行 |
|------|-----------|
| `claim_breakdown` / `submit_breakdown_report` / `release_breakdown` | breakdown scope 的协议本体，由该 scope 单独控权 |
| `export_assets` | 纯读取，只是借 POST 传 id 列表，不改任何状态 |

这条例外的理由是实际部署：Docker/NAS 用户**只有远程这一条通道**，按 HTTP 动词
一刀切会让「远程 + 外部拆解」对他们整体失效。新增工具默认仍然被拦，要放行必须
在代码里显式写出理由（`_post(..., remote_ok="...")`），逼下一个人先想清楚爆炸半径。

**3. 用哪把 Key 决定能做什么。**

远程通道不另立一套权限：调 `read` Key 就只能查询，调 `operate` Key 才可能写。
规则和直接调 HTTP API 完全一致，限流（每分钟次数）和审计日志也共用同一份——
这条通路不会成为绕过限流的旁路。

### 想从公网访问？（Gemini / 云端 Agent 那种）

需要 HTTPS 域名 + 反向代理或内网穿透。这属于「暴露到公网」的部署动作，
步骤与风险单独写在 [`mcp-public-deployment.md`](mcp-public-deployment.md) 里，照着那份做。

端点的鉴权方式只有一种：**API Key**（`Authorization: Bearer sk-...`）。能填自定义
请求头的客户端（Claude Code / Codex / Cursor）直接可用。

Gemini 的 Cloud MCP 只给 Server URL、没有填请求头的地方，需要在外面前置一个
**OAuth 转接头**：`mcp-oauth-gateway/`（`xsai-workbench` 根目录下）单独跑一个进程，
对外演标准 OAuth 2.1 授权服务器，对内拿一把普通 `sk-` Key 访问本平台的 `/mcp`。
**本平台源码不参与**，它能做的严格等于那把 Key 能做的。部署见该目录的 `deploy/README.md`。

---

## 第 5 步：开始用（直接跟 AI 说人话）

接入后，**不用记任何工具名**，直接说需求即可，例如：

- 「列一下我平台上的账号，哪些掉线了」
- 「帮我扫码登录 B 站」→ AI 会返回二维码，你用手机 App 扫
- 「给抖音建一个关键词『露营』的采集任务」
- 「看看我素材库里最新的 5 条，有没有转录好的」
- 「把素材 3 的内容导出成 markdown」
- 「列出我关注的博主，把 XXX 的同步触发一下」

---

## 可用工具清单（55 个工具 + 5 个 Resource）

> 完整清单以平台实时接口 `GET /api/agent/manifest` 或 `--self-check` 输出为准（前端「AI 接入」页也直接读取同一清单）。
> `--self-check` 同时验工具通道与 resource 通道：只数工具数会漏掉「resource 全废」这种情况。
>
> 下表的「权限」列是工具**最低需要**的 Key scope。走远程 `/mcp` 通道时，`operate`
> 那批工具还额外要求服务端打开 `PLATFORM_MCP_REMOTE_ALLOW_OPERATE`，否则会被拒。

### 平台能力（44 个）

| 工具 | 权限 | 用途 |
|------|------|------|
| `list_accounts` | read | 列出所有账号及登录态（返回 `{items,count}`） |
| `check_account` | operate | 立即体检某账号 |
| `start_qr_login` | operate | 发起扫码登录，拿二维码 |
| `poll_qr_login` | operate | 轮询扫码状态，成功后账号自动入库 |
| `update_cookie` | operate | 手动用 Cookie 录入/更新账号（兜底） |
| `list_sync_switches` | read | 查看账号总开关（沉默期）与收藏/稍后再看/关注开关 |
| `update_sync_switch` | operate | 切换账号沉默期总开关或收藏/稍后再看/关注同步开关 |
| `list_subscriptions` | read | 列出所有订阅源（收藏夹/点赞/合集/关注）及同步状态 |
| `list_followed_creators` | read | 列出关注博主及同步状态 |
| `follow_creator` | operate | 把搜索结果里的博主加入关注列表（platform + author_id） |
| `refresh_followed_creators` | operate | 从平台刷新账号的关注博主列表 |
| `update_followed_creator` | operate | 切换单个关注博主的跟踪/视频同步/全量同步开关 |
| `trigger_sync` | operate | 触发订阅/博主同步 |
| `search_platform` | read | 试搜平台关键词，**直接返回结果**（不落库、不建任务、不下载；结果带 `author_id` 与 `followed`，可再接 `follow_creator`） |
| `list_crawled_contents` | read | 列出已采集入库的内容，没有素材行也能查到 |
| `create_crawl_task` | operate | 建关键词采集任务 |
| `list_crawl_tasks` | read | 列出采集任务 |
| `run_crawl_task` | operate | 立即触发一个采集任务执行 |
| `update_crawl_task` | operate | 局部编辑或启停采集任务 |
| `delete_crawl_task` | operate | 删除采集任务（需显式 `confirm=true`） |
| `list_crawl_runs` | read | 查看采集任务的历次运行记录 |
| `search_assets` | read | 搜索素材库（支持平台/关键词/账号/作者/分类/类型/状态筛选、排序与分页） |
| `semantic_search_assets` | read | 按**意思**搜索素材库（标题+转录向量召回，配了重排模型则二审）。需在「模型接入 → 工作分配」配好嵌入模型并建过索引；没配返回 409 并说明去哪配 |
| `get_asset_detail` | read | 获取单条素材详情（元数据、指标、AI 摘要与标签） |
| `get_transcript` | read | 取某素材转录（分段+全文） |
| `get_article` | read | 读取文章类素材（如公众号）正文 |
| `get_asset_comments` | read | 分页读取素材热门评论 |
| `get_breakdown` | read | 查询某素材的爆款拆解报告或当前处理状态 |
| `get_understanding` | read | 查询某素材的高级档视频理解结果 |
| `process_asset` | operate | 触发素材加工（download/transcribe/analyze/understand/breakdown） |
| `refresh_asset_metrics` | operate | 入队刷新单条素材的最新互动指标 |
| `delete_asset` | operate | 软删除素材（需显式 `confirm=true`） |
| `get_analytics` | read | 数据看板摘要 |
| `get_creator_analytics` | read | 查看作者维度内容量与粉丝排行 |
| `get_keyword_analytics` | read | 查看关键词采集任务产出排行 |
| `get_content_trend` | read | 查看单条内容的历史互动指标趋势 |
| `get_creator_report` | read | 获取单个对标博主的内容策略深度报告 |
| `list_creator_distill_runs` | read | 列出博主蒸馏运行记录（可按平台/博主/轨道筛选） |
| `get_creator_distill_report` | read | 读取博主蒸馏报告（结构化方法论/证据校验/语料覆盖，可选 Markdown） |
| `export_assets` | read | 导出文档：`md`（转录+摘要）/ `json` / **`breakdown`**（互动数据+拆解结论+评论依据，做完拆解后要「落成文档」用这个） |
| `import_article` | operate | 导入单篇公众号文章 |
| `list_jobs` | read | 查看处理队列任务列表 |
| `get_job` | read | 查看单条队列任务进度、错误与执行日志 |
| `retry_job` | operate | 重试一条失败的队列任务 |

### 爆款拆解外移（5 个工具 + 3 个 Resource）

| 工具 / Resource | 权限 | 用途 |
|------|------|------|
| `list_pending_breakdowns` | read | 列出等待外部处理的爆款拆解任务 |
| `get_breakdown_packet` | read | 获取素材完整拆解料包（不建租约） |
| `claim_breakdown` | breakdown | 认领素材，返回 `lease_token` 与完整料包 |
| `submit_breakdown_report` | breakdown | 回传拆解报告（需带 `lease_token`） |
| `release_breakdown` | breakdown | 放弃认领，将素材还回队列 |
| `breakdown://contract` | read | Resource：报告输出契约（字段/类型/样例/硬性规则） |
| `breakdown://rules/hook-criteria` | read | Resource：当前生效的爆点判据表 |
| `breakdown://packet/{asset_id}` | read | Resource：完整料包全文 |

### 视频理解外移（6 个工具 + 2 个 Resource）

| 工具 / Resource | 权限 | 用途 |
|------|------|------|
| `list_pending_understanding` | read | 列出等待外部处理的视频理解任务 |
| `get_understanding_packet` | read | 获取素材完整理解料包（不建租约） |
| `get_understanding_media` | read | 取该素材的短时视频链接，供外部模型看画面 |
| `claim_understanding` | understand | 认领素材，返回 `lease_token` 与料包 |
| `submit_understanding_report` | understand | 回传视频理解结果（需带 `lease_token`） |
| `release_understanding` | understand | 放弃认领，将素材还回队列 |
| `understand://contract` | read | Resource：结果输出契约（字段/类型/样例/硬性规则） |
| `understand://packet/{asset_id}` | read | Resource：完整理解料包全文 |

> 权限由第 1 步勾选的 scope 决定：只读 Key（`read`）调 `operate` 工具会被拒（403）；外部 Agent 认领与回传拆解报告需勾选 `breakdown`（或 `operate`）。
> 如遇大批量导出或较慢的扫码请求，可通过环境变量 `PLATFORM_API_TIMEOUT`（默认 `60` 秒）调整超时时间。

> **列表类工具返回 `{"items": [...], "count": n}`，不是裸数组。**
> 原因是 MCP SDK 的一个坑：工具返回裸 list 时它会逐个元素转内容块，
> 空 list 就转出**零个内容块**——客户端收到 `content: []` 且 `isError: false`，
> agent 分不清「确实没有数据」和「工具坏了」，会一直重试。
> 包一层后 `count: 0` 就是明确答案。

---

## 不想用 MCP？直接调 HTTP 也行

MCP 只是薄封装，能力完全等价。拿到 Key 后可直接用 curl：

```bash
curl -H "Authorization: Bearer sk-你的key" http://127.0.0.1:9100/api/skills/accounts
```

API 交互式文档：<http://127.0.0.1:9100/docs>（所有 `/api/skills/*` 端点）。

---

## 排错速查

| 现象 | 原因 / 处理 |
|------|------|
| Codex/Claude 里看不到工具 | 配置没生效 → 重启客户端；`command` 路径写错 |
| `--self-check` 报 401 | Key 无效/被吊销 → 重建 |
| 报 403 权限不足 | Key 的 scope 不够 → 建 Key 时勾上 `operate`/`admin` |
| 报 429 | 触发限流 → 调大 Key 的「限流/分」 |
| 连不上后端 | 后端没起 / `PLATFORM_API_BASE` 地址错 / 防火墙 |
| 调用记录查不到 | 「AI 接入 → 调用日志」页，`GET /api/ai/call-logs` |

> **安全提醒**：`sk-...` 等同于你的账号权限，**不要提交进 git、不要贴给别人**。
> 平台侧只存哈希，丢了只能重建，这正是为了保护你。
