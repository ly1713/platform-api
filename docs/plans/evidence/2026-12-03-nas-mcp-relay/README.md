# NAS 上独立运行 MCP 远程端点 + 香港中转：部署与验收记录

日期：2026-12-03
对应台账：`MCP-01`（已关闭，依据是本目录的公网端到端验收）
版本：v1.0.21

## 用户要的是什么

> 「合并 提交更新 nas 然后帮我在 nas 中起一个这个服务器 单独起一个，不需要改源码，
> 具体配置可以使用我们的 hk 服务器作为中转」

四件事：合并提交、更新 NAS、在 NAS 上**单独**起一个实例、用香港服务器做中转，
**不改源码**。

## 最终拓扑

```
客户端 ──HTTPS(443)──▶ 香港 64.90.11.56
                        nginx: mcp.xsai5.xyz，只中继 /mcp
                              │  只听 127.0.0.1:9101
                              ▼
                       SSH 反向隧道（NAS 主动拨出，systemd 守护）
                              │
                              ▼
              NAS 127.0.0.1:9101 ──▶ 容器 :9100  platform-api-mcp（独立实例）
                                              │
                                              ▼
                                      主栈 Postgres（同一个库）
```

家庭宽带没有公网入站，所以由 NAS **主动**拨出隧道。NAS 宿主防火墙不需要开
任何新端口，公网只暴露香港那台。

## 为什么单独起一个实例，而不是复用主栈

| | 主栈 `platform-api`（9100） | 独立实例 `platform-api-mcp`（9101） |
|---|---|---|
| 用途 | 日常网页、调度、worker 的数据源 | 只提供 `/mcp` 给远程 Agent |
| 暴露面 | 局域网 | 公网（经香港） |
| 前端 | 托管 | 不托管（`SERVE_FRONTEND=false`） |
| 调度 | 5 条任务 | 只有 2 条 GC |
| 迁移 | 负责（`RUN_MIGRATIONS=true`） | 不负责（`false`） |

混在一起等于把「能调 43 个工具的公网入口」和「日常网页」绑成同一个故障域——
升级网页、重启服务都会顺手打断远程 Agent。

## 三个必须处理的配置点（都是真故障，不是理论风险）

### 1. `PLATFORM_MCP_ALLOWED_HOSTS` 写裸域名不够

这是**本次验收才暴露的第 4 个缺陷**，v1.0.20 及更早版本都有。

SDK 的 Host 校验是「精确匹配 + `:*` 端口通配」，而 HTTPS 走 443 时客户端发的
Host 头**不带端口**：

```
allowed=['mcp.xsai5.xyz:*']
  Host='mcp.xsai5.xyz'      -> False   ← 走 HTTPS 就是这个，稳定 421
  Host='mcp.xsai5.xyz:443'  -> True    ← 但没人会发这个
```

也就是说：配置完全正确，每个请求却都 `421 Invalid Host header`。

修法（v1.0.21）：裸主机名展开成 `host` 与 `host:*` **两条**。只补裸名会挡掉
`:9100` 直连，只补 `:*` 会挡掉 HTTPS，两者都要。IPv6 按方括号判端口。

原来的单测 `assert build_allowed_hosts("192.168.2.4") == ["192.168.2.4:*"]`
把这个缺陷固化成了预期，已改为直接调用 SDK 的
`TransportSecurityMiddleware._validate_host` 断言放行/拒绝两端。

### 2. `PLATFORM_API_BASE` 必须是**容器内**端口

`mcp_server._base()` 在远程请求内优先用请求 Host 里的端口；HTTPS 经反代时
Host 不带端口，于是回落到 `PLATFORM_API_BASE`。

- 必须写 `http://127.0.0.1:9100`（容器回环）
- **不能**写 9101——那是宿主侧映射端口，容器回环上没有它

写错的表现极具误导性：工具调用只回一句「API Key 无效」，因为请求打到了另一个
实例、用的是另一套身份。

### 3. 两个实例共用一个 Postgres，调度必须停

`PLATFORM_ACCOUNT_CHECK_INTERVAL=0`、`PLATFORM_SUBSCRIPTION_SCAN_INTERVAL=0`。
不停就是账号体检和订阅扫描各跑两遍，等于双倍打平台接口，风控期风险翻倍。

## 验收证据

### 端到端断言（7/7 通过，从 NAS 内网与从本机经公网各跑一遍）

| 用例 | 期望 | 实测 |
|---|---|---|
| TLS 证书主体 | `CN=mcp.xsai5.xyz` | 同 |
| `/healthz` | 200 | 200 |
| 根路径 `/` | 404（不暴露 NAS 网页） | 404 |
| 无 Key 调 `/mcp` | 401 | 401 |
| 假 Key | 401 | 401 |
| 有效 Key `tools/list` | 43 个工具 | 43 |
| `list_accounts` | 返回真实账号数据 | 返回 `星算xsai5点xyz / active / 在线` |
| read Key 调写工具 | 被挡且点名开关 | 提到 `PLATFORM_MCP_REMOTE_ALLOW_OPERATE` |

`list_accounts` 返回真实数据这一条是关键：它证明 Key 校验与工具转发打的是
**本实例自己的库**，不是主栈——如果 `PLATFORM_API_BASE` 配错，这里会变成
「API Key 无效」。

### 真实 MCP 客户端握手（不是 curl）

用 MCP SDK 的 `streamable_http_client` 走公网 HTTPS：

```
服务端: xsai-platform
工具数: 43
前 5 个: ['list_accounts', 'check_account', 'start_qr_login', 'poll_qr_login', 'update_cookie']
list_accounts: { "items": [ { "id": 1, "platform": "douyin", ...
isError: False
```

### Host 校验没有被放宽

| 请求 | 结果 |
|---|---|
| `Host: mcp.xsai5.xyz`（白名单内） | 200 |
| `Host: evil.example.com`（伪造） | **421** |
| 直连 `127.0.0.1:9101`（不在白名单） | **421** |

说明修复的是「该放行的没放行」，不是「把校验关掉了」。

### 调度器没有重复

- 独立实例：`cleanup_browser_sessions`、`cleanup_fetch_cache`（仅 2 条）
- 主实例：`check_all_accounts`、`enqueue_due_subscriptions`、
  `enqueue_due_crawl_tasks`、`cleanup_browser_sessions`、`cleanup_fetch_cache`（5 条）
- 启动日志：`调度器已启动，体检间隔 0 分钟`

### 自助恢复演练

| 演练 | 操作 | 结果 |
|---|---|---|
| 隧道断链 | 香港侧 `pkill -u mcptunnel sshd` | systemd 10 秒内重连，端口恢复监听 |
| 整机重启等价 | `systemctl restart docker` | 主栈 4 个容器 + 独立实例全部自动恢复 |
| 恢复后复验 | 再跑一遍 7 项断言 | 7/7 通过 |

> 顺带记一个 Docker 语义：`restart: unless-stopped` 下 `docker kill` **不会**
> 触发重启（Docker 视为手动停止）。因为这个实例是基础设施（远程 Agent 唯一
> 入口），改成了 `restart: always`——万一有人手动 stop 过，机器重启后仍会拉起。

### 主栈回归（升级 v1.0.20 → v1.0.21）

- `/api/overview`、`/accounts`、`/subscriptions`、`/crawl-tasks`、`/ai/providers`、
  `/agent/manifest` 全部 200
- worker 正常运行
- `/api/system/version`：`app_version=v1.0.21`、`git_commit=6a29a44`、
  `db_revision=0036`、`db_head=0036`、`db_in_sync=true`
  （v1.0.21 没有新迁移，所以 revision 不变）

事实快照见 `facts.md`。

## 安全姿态

| 项 | 设置 | 理由 |
|---|---|---|
| 远程写操作 | **关闭** | 写包含「替你扫码登录」，开到公网等于把登录能力交给任何拿到 Key 的人 |
| nginx 中继路径 | 只有 `/mcp`，其余 404 | 不让人顺着这个域名摸到 NAS 上的网页 |
| 隧道账号 `mcptunnel` | 密码锁定、`restrict`、只能 `permitlisten="9101"`、远程命令锁成 `/bin/false` | 即使私钥泄漏，也拿不到 shell、开不了别的端口 |
| 香港监听地址 | `127.0.0.1:9101`（`GatewayPorts no`） | 不对外开新端口 |
| DNS | `mcp.xsai5.xyz` 灰云直连 | Cloudflare 代理会切长连接，MCP 流式响应经代理容易断 |
| 凭证加密密钥 | 与主栈同一把 | 否则已存的平台凭证全解不开 |

## 未覆盖 / 限制（如实记录）

1. **公网入口是单点。** 香港那台机器挂了，远程通道就断；NAS → 香港这一段
   SSH 隧道是唯一链路。没有做双节点或备用通道。
2. **平台只认 API Key**，所以 Gemini「Cloud MCP」那种只填 Server URL 的接法
   不能直连。解法是在前面挂一个外挂 OAuth 转接头（`mcp-oauth-gateway/`，独立进程，
   平台源码不改），见 `docs/mcp-public-deployment.md` §0.1。本记录里的公网链路
   （域名 / 反代 / 隧道）可以复用它，但反代需从「只转发 `/mcp`」改成全量转发。
3. **远程通道默认只读**，NAS 上保持关闭。需要写操作的场景目前得走局域网。
4. **没有做公网压测 / 长时间稳定性观察。** 验收是功能性的，不是容量性的。
5. 本目录的 `facts.md` 是采集时刻快照，容器 `Up` 时间等会随时间变化。
