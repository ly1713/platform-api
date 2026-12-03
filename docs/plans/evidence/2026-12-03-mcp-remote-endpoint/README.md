# 远程 MCP 端点（局域网 / 反向代理）：实现与验收记录

日期：2026-12-03
对应台账：`MCP-01`（未勾选，NAS 侧未验）

## 做了什么

把同一批 MCP 工具（43 个，定义仍只有 `mcp_server/server.py` 一份）额外挂成
本服务的 `/mcp` 端点，客户端只填「URL + API Key」即可接入，不再需要平台源码目录。
这是 Docker / NAS 用户唯一可行的接入方式，因为容器里没有 `uv`、也不该往容器里装工具链。

- 新增 `app/core/mcp_remote.py`：`BearerGuard` 逐请求校验 + `ContextVar` 传 Key + 精确 `Route` 挂载 + 子应用 lifespan 转接
- 新增 `app/core/api_auth.py::authenticate_scope`：让中间件与 `/api/skills/*` 走逐字相同的校验（同表、同 scope、同限流、同审计）
- 修改 `mcp_server/server.py`：`_effective_key()` / `_base()` 按通道取 Key 与转发地址；写操作开关放在 `_post`
- 修改 `app/main.py`：转接子应用 lifespan；在 SPA 兜底路由**之前**挂载
- 修改 `app/config.py` / `.env.example`：4 个开关，默认全关
- 修改 `Dockerfile`：补 `COPY mcp_server/` 与 `--extra mcp`
- 修改 `app/api/agent_breakdown.py`：`/api/agent/manifest` 增 `remote` 字段
- 修改 `web/src/pages/AiAccess.vue`：接入向导增「本机进程 / 远程 URL」两种方式
- 新增 `docs/mcp-public-deployment.md`、`scripts/acceptance_mcp_remote_ui.py`

## 关键设计决定（附理由）

| 决定 | 为什么 |
|---|---|
| 用精确 `Route` 而非 `Mount` | `Mount("/mcp", sub)` + 子应用 `"/"` 会 307 到 `/mcp/`，MCP 客户端不跟随 POST 重定向；`Mount("/", sub)` 是通配前缀，把 SPA 整站吞成 404。两种都实测过 |
| 端点必须是类实例不是函数 | Starlette `Route` 用 `inspect.isfunction` 区分「端点函数」与「ASGI 应用」，传函数只收到一个 `request`，报 `missing 2 required positional arguments` |
| 复用 `api_auth` 而非另写一套 | 远程 MCP 不能变成绕过限流与审计的旁路。复制一份校验逻辑必然在后续改动里漂移 |
| Key 走 `ContextVar` 而非工具形参 | 形参会出现在 MCP 工具 schema 里，模型会看到一个「要填密钥」的参数——既荒谬又诱发瞎填 |
| 转发地址取请求 Host 而非 `settings.port` | `settings.port` 是配置默认值（9100），`uvicorn --port 9331` 时仍是 9100。实测踩过：请求全打到本机另一个实例，回来只有「API Key 无效」 |
| 默认只放行回环 Host | 不改配置就打开端点时不能暴露到局域网。要局域网必须显式写地址 |
| 远程默认禁止写操作 | 写权限包含「替你扫码登录」，开放到网络等于开放给任何拿到 Key 的人。开关放在 `_post`（43 个工具所有写的唯一出口），新增工具不可能漏 |

## 验收证据

### 端点行为（隔离实例，`127.0.0.1:9331`）

| 用例 | 期望 | 实测 |
|---|---|---|
| 不带 Key | 401 + `WWW-Authenticate` | 401 |
| 假 Key | 401「API Key 无效或已禁用」 | 401 |
| 有效 read Key | 200，43 个工具 | 200，43 个工具 |
| `list_accounts` | `{"items":[],"count":0}` | 同 |
| read Key 调写工具 | 403「需要 scope: operate, admin」 | 403 |
| operate Key 调写工具 | 成功 | 成功 |
| 伪造 Host 头 | 421 Invalid Host header | 421 |

### 前端两种模式（真 Chromium，真实点击）

`enabled.json`（端点开启，`:9331`）与 `disabled.json`（端点关闭，`:9334`）各 11 项断言，**全 PASS**，
`console_errors` / `page_errors` / `api_5xx` 全空。

关键断言：
- 远程模式提示词**不含** `uv sync`、**不含**「platform-api 目录」
- 远程配置用 `url =` + `Authorization` 头，**不含** `command =`
- 端点地址跟随「平台地址」变化：`http://127.0.0.1:9331/mcp` → `http://10.0.0.23:9100/mcp`
- **未启用告警与后端状态一致**：断言写成「告警出现与否 == 后端 `remote.enabled` 取反」，
  而不是固定「不该出现」——固定写法只能在一个实例上成立，是假断言
- 窄屏 390px 无横向溢出

### 验收中发现并修掉的三个真实缺陷

1. **`_build()` 先 import mcp SDK 再判开关**：默认镜像不装 `mcp` extra，于是「关着的功能」会在
   启动时把整个服务带崩。改为先判开关、缺 SDK 时 `logger.error` 降级，其余功能照常。
2. **端点地址输入框绑空 ref**：框里显示空，而生成的配置里已有地址——用户以为没配好。
   改为绑生效值（`:model-value` + `@update:model-value`）。
3. **`.gfield-note` 用 flex**：长变量名（`PLATFORM_MCP_REMOTE_ENABLED`）作为 flex item 不肯收缩，
   把窄屏撑到 691px（视口 390px）。改回普通行内流 + `overflow-wrap: anywhere`，复测 390 = 390。

### 回归

- `python -m pytest -q` → **1573 passed, 2 skipped**（基线 1558 + 新增 15，无回归）
- `npm run build:release` 成功
- `python scripts/generate_api_types.py` 无漂移
- `check_known_issues.py` → ledger OK

## 未覆盖 / 限制（如实记录）

1. **NAS 上没跑过。** 本条台账不勾选，原因与 CFG-32 相同：只有本地隔离实例验证。
2. **平台没有 OAuth 授权服务器。** 无 `/authorize`、`/token`、`/.well-known/oauth-*`。
   Gemini「设置自定义的关联应用 → Cloud MCP」只提供 Server URL + OAuth 客户端 ID/密钥，
   **没有填自定义请求头的地方**，因此在补 OAuth 之前，Gemini 那种接法无法直接连通。
   `docs/mcp-public-deployment.md` §0.1 把这条边界面写在最前面，并给出三条路及各自风险。
3. **公网部署涉及的域名、证书、内网穿透全部是文档，未实测。** 本机没有公网环境，
   `docs/mcp-public-deployment.md` 里的命令与配置未经端到端验证。
