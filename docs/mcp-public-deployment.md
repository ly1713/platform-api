# 把 MCP 端点开到公网（交给 Agent 执行的配置清单）

> **这份文档是给 Agent 用的。** 用户把整份内容粘给 Claude Code / Codex，说「按这个帮我部署」，
> Agent 就照下面一步步做、每步验证、最后跑验收。
> 用户自己看也可以，但里面假定执行者会敲命令。
>
> 目标：让**不在同一个局域网**的 AI 客户端（Gemini 这类云端 Agent、公司电脑上的 Claude Code、
> 手机上的客户端）能连上自家的 MCP 端点。
>
> 预计耗时：30~60 分钟，主要花在域名解析生效和证书签发上。

---

## 0. 先读这一段：能力边界（决定你能走哪条路）

**本平台的远程 MCP 端点只支持一种鉴权方式：API Key**（`Authorization: Bearer sk-...`）。
能自己填请求头的客户端（Claude Code / Codex / Cursor）直接可用。

只能填 Server URL 的客户端（Gemini 的 Cloud MCP）需要一个**外挂的 OAuth 转接头**：
单独跑一个进程（`mcp-oauth-gateway/`），对外演标准 OAuth 2.1 授权服务器，对内用一把
普通 `sk-` Key 访问本平台的 `/mcp`。平台源码不参与、也不需要。

| 客户端 | 能不能填自定义请求头 | 接法 |
|---|---|---|
| Claude Code（CLI） | 能（`--header`） | ✅ 能 |
| Codex（`config.toml`） | 能（`http_headers`） | ✅ 能 |
| Cursor / 其他支持 `headers` 的客户端 | 能 | ✅ 能 |
| **Gemini「设置自定义的关联应用」→ Cloud MCP** | **不能**，只给 Server URL + 可选 OAuth 客户端 ID/密钥 | 需前置 OAuth 转接头，见 0.1 |

> 两条通道共用一套权限：OAuth 令牌背后指定一把现成的 API Key，限流窗口、审计日志、
> scope 判断、远程写开关全部原样复用。禁用那把 Key，令牌立即失效——这是唯一需要记住的撤销方式。

### 0.1 Gemini 那种表单怎么填

Gemini 的 Cloud MCP 表单里只有两个字段：**Server URL**，以及「高级设置」里的
**OAuth 客户端 ID / 客户端密钥**。它**没有**让你填 `Authorization` 头的地方。

**本平台只认 API Key。** Gemini 那种表单要靠一个 OAuth 转接头：仓库里已有现成的
`mcp-oauth-gateway/`（`xsai-workbench` 根目录下），单独跑一个进程，对外演标准 OAuth 2.1
授权服务器，对内拿**一把普通 `sk-` Key** 转发到本平台的 `/mcp`。

为什么不内置：OAuth 是「Gemini 这种客户端的接入形状」，不是平台能力。做进本体意味着
所有部署（包括不接 Gemini 的）都背一张迁移和四张表；做成独立进程则删掉即回滚，
平台保持单一身份路径。它能做的严格等于那把 Key 能做的，不放大权限。

部署见 `mcp-oauth-gateway/deploy/README.md`。要点只有三条：

1. 网关的 `GATEWAY_PUBLIC_BASE` 必须等于 Gemini 实际访问的那个公网地址（逐字符一致）；
2. `GATEWAY_UPSTREAM_KEY` 填在「AI 接入」页建的那把 Key（scope 就是整条链的权限上限）；
3. Gemini 里的两个 OAuth 格子**留空**——网关支持动态注册，它会自己去注册。

> 反代注意：OAuth 需要 `/.well-known/*`、`/register`、`/authorize`、`/token` 与
> `/mcp` **在同一个源下都可达**。若沿用只转发 `/mcp` 的规则，客户端会拿不到元数据，
> 表现为「连接失败」——而错误信息完全指不到反代配置。

> **不要用「反代塞固定 Key」那条路。** 让 nginx 给所有请求统一加
> `Authorization: Bearer <平台Key>`，等于把一把凭证公开给任何知道 URL 的人。
> Gemini 请走上文的外挂网关，它是真正做鉴权的。

---

## 1. 判断你家网络属于哪种情况

这一步决定用「端口映射」还是「内网穿透」。**先问清楚再动手**，选错方向后面全要返工。

```bash
# 1) 你家宽带有没有公网 IP？拿到的 IP 和路由器 WAN 口的 IP 一样吗？
curl -s https://api.ipify.org; echo
# 然后登录路由器管理页看 WAN 口 IP，两者相同 = 有公网 IP（可能是动态的）

# 2) 即使相同，也常被运营商封 80/443。用手机流量（不连 WiFi）试：
curl -s -m 5 http://<你的公网IP>:80 ; echo "exit=$?"
```

三种结果：

| 情况 | 特征 | 走哪节 |
|---|---|---|
| **有公网 IP + 能开端口** | 上一步 curl 有响应 | [§2 端口映射 + 域名 + Let's Encrypt](#2-路线一有公网-ip端口映射--域名--证书) |
| **有公网 IP 但 80/443 被封** | 内网能访问，外网超时 | 也用 §2，但证书走 DNS-01 验证（文档里给了） |
| **大内网 / CGNAT（多数家宽和 5G）** | 公网 IP 和路由器 WAN 不一致，或压根没有 | [§3 内网穿透](#3-路线二没有公网-ip内网穿透) |

> **别跳过这步。** 「配了半天连不上」十次里有八次是在 CGNAT 上做端口映射——
> 数据包根本没到你家路由器。

---

## 2. 路线一：有公网 IP（端口映射 + 域名 + 证书）

### 2.1 域名

**为什么需要域名**：Gemini 这类云服务要求 `https://` 开头的 URL，而 Let's Encrypt
不给裸 IP 签证书。所以必须有域名。

- 已有域名：加一条 A 记录 `mcp.example.com` → 你的公网 IP。
- 动态 IP：加 DDNS。Cloudflare 用户用 API 更新 A 记录即可（下面给了脚本思路，也可用
  `ddclient` / 花生壳 / 路由器自带 DDNS）。
- 没有域名：买一个（.top/.xyz 一年几块到几十块），或改用 §3 的 Cloudflare Tunnel
  （它送你一个 `*.trycloudflare.com` 域名，不用买）。

验证解析生效（可能要等 1~10 分钟）：

```bash
dig +short mcp.example.com
# 应输出你的公网 IP
```

### 2.2 用独立子域名，只反代 MCP 相关路径（重要）

**不要**把整个平台暴露到公网。平台网页有管理后台、素材库、账号列表——那是给人用的，
不该出现在公网入口。做法：`mcp.example.com` 只放行 MCP 和 OAuth 相关的几条路径，
其余一律 404。

这样即使 URL 泄漏，攻击面也只有 43 个 MCP 工具和一套授权端点，而不是整个后台。

**要放行的路径（缺一条，对应功能就整个不可用）：**

| 路径 | 用途 | 缺了会怎样 |
|---|---|---|
| `/mcp` | MCP 端点本体 | 什么都连不上 |
| `/.well-known/*` | OAuth 元数据发现（RFC 8414 / 9728） | Gemini 一直转圈，不知道去哪授权 |
| `/authorize` | 发起授权 | 点连接直接失败 |
| `/token` | 换令牌 | 授权完成后拿不到 access_token |
| `/register` | 动态客户端注册 | 客户端拿不到 client_id |
| `/revoke` | 撤销令牌 | 断开连接后令牌仍然有效 |
| `/oauth/consent` | 管理员同意页（**人来点的那一页**） | 授权流程断在这里，永远换不到令牌 |

> 只用 API Key（Claude Code / Codex）的话，只放行 `/mcp` 就够；但既然反代都写了，
> 建议一次配全——将来要接 Gemini 时不用回头改反代。

**Caddy（推荐，证书自动签、自动续）：**

```caddy
mcp.example.com {
    # MCP 端点：SSE 长连接必须关掉缓冲，否则客户端收不到消息
    handle /mcp* {
        reverse_proxy 127.0.0.1:9100 {
            flush_interval -1
        }
    }
    # OAuth 协议面 + 同意页
    handle /oauth/* { reverse_proxy 127.0.0.1:9100 }
    handle /.well-known/* { reverse_proxy 127.0.0.1:9100 }
    handle /authorize { reverse_proxy 127.0.0.1:9100 }
    handle /token { reverse_proxy 127.0.0.1:9100 }
    handle /register { reverse_proxy 127.0.0.1:9100 }
    handle /revoke { reverse_proxy 127.0.0.1:9100 }
    handle {
        respond 404
    }
}
```

**nginx（如果已有 nginx）：**

```nginx
server {
    listen 443 ssl http2;
    server_name mcp.example.com;

    ssl_certificate     /etc/letsencrypt/live/mcp.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mcp.example.com/privkey.pem;

    location /mcp {
        proxy_pass http://127.0.0.1:9100;
        proxy_http_version 1.1;
        proxy_set_header Host $host;              # Host 必须原样传，见 §4
        proxy_set_header X-Forwarded-Proto $scheme;

        # SSE 长连接：三个都要，缺一个就会出现「连上了但收不到工具结果」
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }

    # OAuth 协议面 + 同意页（要接 Gemini 就必须有这几条）
    location ~ ^/(oauth/|\.well-known/|authorize|token|register|revoke) {
        proxy_pass http://127.0.0.1:9100;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
    }

    location / { return 404; }
}
```

证书：

```bash
# 80 端口可用（普通情况）
sudo certbot --nginx -d mcp.example.com

# 80/443 被封（运营商封锁）：用 DNS-01 验证，不需要开 80 端口
sudo certbot certonly --manual --preferred-challenges dns -d mcp.example.com
# Cloudflare 域名可自动化：
#   sudo certbot certonly --dns-cloudflare -d mcp.example.com
```

### 2.3 路由器端口映射

在路由器「端口转发 / 虚拟服务器」里加：外网 `443` → 内网 `<平台机器IP>:443`（Caddy/nginx 所在机器）。
`80` 只在首次签证书时需要，签完可以关掉。

---

## 3. 路线二：没有公网 IP（内网穿透）

### 3.1 选哪个

| 方案 | 要花钱吗 | 能绑自己域名 | HTTPS | 适合 |
|---|---|---|---|---|
| **Cloudflare Tunnel** | 免费 | 能（域名托管在 CF） | 自动 | **首选**，最省事，不用开任何端口 |
| frp | 要一台 VPS（约 ¥10/月） | 能 | 自己配证书 | 有 VPS、想完全自控 |
| Tailscale Funnel | 免费 | 只能 `*.ts.net` | 自动 | 已用 Tailscale |
| ngrok | 免费版域名随机 | 付费才行 | 自动 | 临时试验 |
| 花生壳 / Lucky / NPS | 部分收费 | 部分能 | 看方案 | 国内访问速度好 |

### 3.2 Cloudflare Tunnel（推荐路径）

前提：域名托管在 Cloudflare（免费套餐够用）。

```bash
# 在平台所在机器上装 cloudflared
# Debian/Ubuntu:
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o /tmp/cf.deb
sudo dpkg -i /tmp/cf.deb

# 登录并创建隧道（会打开浏览器让你选域名）
cloudflared tunnel login
cloudflared tunnel create xsai-mcp
# 记下输出的 Tunnel ID

# 绑定域名
cloudflared tunnel route dns xsai-mcp mcp.example.com
```

配置文件 `~/.cloudflared/config.yml`：

```yaml
tunnel: <上一步的 Tunnel ID>
credentials-file: /home/<用户>/.cloudflared/<Tunnel ID>.json
ingress:
  # 只暴露 /mcp；path 匹配其余请求直接 404，公网碰不到平台后台
  - hostname: mcp.example.com
    path: /mcp.*
    service: http://127.0.0.1:9100
  - service: http_status:404
```

```bash
sudo cloudflared service install          # 装成系统服务，开机自启
sudo systemctl enable --now cloudflared
cloudflared tunnel info xsai-mcp          # 应该有 CONNECTOR 在线
```

HTTPS 由 Cloudflare 自动处理，本机不需要证书。

### 3.3 frp（有 VPS 时）

VPS 侧 `frps.toml`：

```toml
bindPort = 7000
vhostHTTPSPort = 443
```

家里机器 `frpc.toml`：

```toml
serverAddr = "<VPS IP>"
serverPort = 7000
auth.token = "<自己生成一串>"

[[proxies]]
name = "xsai-mcp"
type = "https"
customDomains = ["mcp.example.com"]
localPort = 9100
```

VPS 上仍需按 §2.2 配 nginx/Caddy 终结 TLS（frp 自身不做证书）。

---

## 4. 打开服务端开关（两条路线都要做）

编辑部署目录的 `.env`（或 `docker-compose.yml` 的 environment），然后重启：

```dotenv
PLATFORM_MCP_REMOTE_ENABLED=true
# 关键：写**外部访问的域名**。反代会把 Host 原样带过来，这里不写就是 421。
PLATFORM_MCP_ALLOWED_HOSTS=mcp.example.com
# 公网场景务必保持 false：默认只允许读
PLATFORM_MCP_REMOTE_ALLOW_OPERATE=false

# 要接 Gemini（或任何只能填 URL 的客户端）才需要下面三行。
# 不需要就用 API Key 接，留空即不启用 OAuth。
PLATFORM_MCP_OAUTH_ENABLED=true
# 必须与客户端访问 /mcp 用的地址**完全同源**（协议+主机+端口）。
# 这一行是 OAuth 最容易配错的一项：issuer、回调、同意页 URL、受保护资源元数据
# 全由它拼出来，客户端还会拿 issuer 做精确字符串比对。写成内网地址
# （http://127.0.0.1:9100）会让客户端报「invalid issuer」，指不到配置。
PLATFORM_MCP_OAUTH_PUBLIC_BASE=https://mcp.example.com
# 可选：授权时默认勾选的 scope，逗号分隔；留空只给 read。
PLATFORM_MCP_OAUTH_DEFAULT_SCOPES=read
```

```bash
docker compose up -d          # 或 docker compose restart platform-api
```

### 4.1 两个必须知道的约束

**issuer 必须是 HTTPS。** RFC 8414 要求，SDK 会直接拒绝非 HTTPS 的 issuer
（`localhost` / `127.0.0.1` 除外，仅供本机调试）。所以 OAuth **必须**在第 2/3 节的
证书配好之后才能启用；公网 IP 直连 + 自签证书是走不通的。

**`PLATFORM_MCP_OAUTH_PUBLIC_BASE` 写成内网地址是最常见的失败。** 典型症状是
Gemini 点连接后一直转圈或报「无法连接授权服务器」。日志里会有一行
`远程 MCP 的 OAuth 已启用：issuer=...`——核对它是不是你浏览器地址栏里那个域名。

### 为什么 `PLATFORM_MCP_ALLOWED_HOSTS` 是最容易错的一行

MCP 协议要求服务端校验 `Host` 头（防 DNS rebinding）。SDK 是**精确匹配，不支持通配**：

| 你写的 | 实际效果 |
|---|---|
| 留空 | 只允许 `127.0.0.1` / `localhost`，公网访问一律 **421** |
| `mcp.example.com` | 正确 |
| `mcp.example.com:443` | 也正确（带端口的精确值） |
| `*.example.com` | **错**，通配不生效，会一直 421 |
| `*` | 不校验（安全性交给反代/防火墙，公网场景不建议） |

报错长这样：`421 Invalid Host header`。**看到 421 就是这一行写错了，不是 Key 的问题。**

---

## 5. 验收（每一步都要有输出，不能只看「应该好了」）

### 5.1 链路通不通

```bash
# 1) DNS
dig +short mcp.example.com

# 2) 证书是否有效（应输出 SSL verification ok 并显示到期日）
curl -svI https://mcp.example.com/mcp 2>&1 | grep -E "subject:|expire|SSL"

# 3) 未授权请求必须被拒（期望 401，且带 WWW-Authenticate）
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://mcp.example.com/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}'
# 401 = 对；421 = Host 白名单错；404 = 反代路径没匹配上；200 = 危险，鉴权没生效

# 4) 平台后台不该从公网可达（期望 404）
curl -s -o /dev/null -w "%{http_code}\n" https://mcp.example.com/api/accounts

# 5) 带正确 Key 应该能初始化
curl -s -X POST https://mcp.example.com/mcp \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-你的key" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}'
# 期望返回 result.protocolVersion 与 serverInfo
```

### 5.2 真客户端连一次

```bash
# Claude Code
claude mcp add --transport http xsai-public https://mcp.example.com/mcp \
  --header "Authorization: Bearer sk-你的key"
claude
# 输入 /mcp 应该看到 xsai-platform 及 43 个工具
```

让 AI 跑一句 `list_accounts`。返回 `{"items": [...], "count": n}` 就是真通了
（**注意 `count: 0` 也是成功**——说明端点通了只是还没账号，别误判成失败）。

### 5.3 必须验的负面用例

| 用例 | 期望 |
|---|---|
| 不带 Key | 401 + `WWW-Authenticate: Bearer` |
| 假 Key | 401「API Key 无效或已禁用」 |
| 只有 `read` scope 的 Key 调写工具（建采集任务） | 403，且报错里提到 `PLATFORM_MCP_REMOTE_ALLOW_OPERATE` |
| 把子域名换成 IP 直连（若端口映射也开着） | 421（Host 不在白名单）——这是对的行为 |

### 5.4 OAuth 那条路（要接 Gemini 就必验）

```bash
HOST=https://mcp.example.com

# 1) 授权服务器元数据（RFC 8414）——Gemini 接入的第一步，少了它就一直转圈
curl -s $HOST/.well-known/oauth-authorization-server | jq '{issuer, authorization_endpoint, token_endpoint, registration_endpoint}'
# issuer 必须与 PLATFORM_MCP_OAUTH_PUBLIC_BASE 一致（末尾斜杠是规范化的，正常）

# 2) 受保护资源元数据（RFC 9728）——客户端据此知道该找谁换令牌
curl -s $HOST/.well-known/oauth-protected-resource/mcp | jq

# 3) 动态注册能拿到 client_id/secret
curl -s -X POST $HOST/register -H 'Content-Type: application/json' -d '{
  "client_name":"probe","redirect_uris":["http://localhost:7777/callback"],
  "grant_types":["authorization_code","refresh_token"],"response_types":["code"],
  "token_endpoint_auth_method":"client_secret_post","scope":"read"
}' | jq '{client_id, token_endpoint_auth_method}'

# 4) /authorize 必须把你导到同意页，而不是直接回客户端
curl -s -o /dev/null -w "%{redirect_url}\n" "$HOST/authorize?client_id=<上一步的>&response_type=code&redirect_uri=http://localhost:7777/callback&code_challenge=abc&code_challenge_method=S256&scope=read"
# 期望 .../oauth/consent?t=...（不是你的回调地址，也不是带 code= 的回调）
```

浏览器里走一遍第 4 步给出的同意页链接：应看到「授权一个应用访问你的工作台」、
应用名、权限列表、API Key 下拉框。**未登录时页面提示要登录，且点同意不会产生授权码。**

| OAuth 负面用例 | 期望 |
|---|---|
| 不带凭证访问 `/mcp` | 401 + `WWW-Authenticate: Bearer` |
| `PLATFORM_MCP_OAUTH_ENABLED=false` 时用 OAuth 令牌 | 401，提示里出现 `PLATFORM_MCP_OAUTH_ENABLED` |
| 未登录就在同意页点「同意」 | 401，页面仍显示并提示去登录 |
| 注册时 `redirect_uris` 写 `javascript:` | 400 `invalid_redirect_uri` |
| 授权码用第二次 | 400 `invalid_grant` |
| 禁用授权时选的那把 API Key | 已发出的令牌立即 401 |
| 用 OAuth 令牌调写工具（`ALLOW_OPERATE=false`） | 403，提示 `PLATFORM_MCP_REMOTE_ALLOW_OPERATE` |
| 同上，但调 `claim_breakdown` / `submit_breakdown_report` / `release_breakdown` / `export_assets` | **成功**——这四条是外置拆解协议本体与导出，不碰登录态，不随后者被拦 |

### 5.5 整条链：拿数据 → 做爆款拆解 → 落成文档

接上之后最常要做的一件事。**不需要懂工具名**，直接对 Gemini 说：

> 「看看素材库里最新那条视频的点赞、评论数据，帮我做一次爆款拆解，最后给我一份文档。」

它背后会依次调这几个工具，顺序是固定的：

| 步骤 | 工具 | 拿到什么 |
|---|---|---|
| 1 | `search_assets` | 素材 id |
| 2 | `get_asset_detail` | 播放/点赞/评论/收藏/分享 |
| 3 | `get_asset_comments` | 评论原文 + 点赞数（返回 `{items,count,total}`） |
| 4 | `get_transcript` | 转录全文（拆解的依据） |
| 5 | `list_pending_breakdowns` | 待拆解队列 |
| 6 | `get_breakdown_packet` | **料包**：指标 + 评论 + 转录 + 拆解规则 + 契约版本 |
| 7 | `claim_breakdown` | 认领（拿到 lease，防两个 agent 抢同一条） |
| 8 | `submit_breakdown_report` | 回传结论（打分 / 一句话结论 / 结构 / 钩子 / 复刻步骤） |
| 9 | `get_breakdown` | 读回确认 |
| 10 | `export_assets(..., format="breakdown")` | **文档本体** |

第 10 步的 `format` 有三种，别用错：

- `md` —— 标题 / 摘要 / 标签 / 转录全文。这是**作品档案**，里面没有拆解结论；
- `json` —— 同上，机器可读；
- `breakdown` —— **互动数据 + 爆款拆解结论 + 评论依据**。做完拆解要文档，用这个。

> 这一步最容易踩的坑：用 `md` 导出，然后发现文档里一个数字都没有。不是拆解丢了，
> 是 `md` 本来就不含拆解——它是为「存档」设计的，`breakdown` 才是为「分析报告」。

验证整条链能不能跑通，本地直接跑仓库里的验收脚本（它起真 uvicorn、用真 MCP 客户端
SDK、走真 OAuth 握手，共 11 步）：

```bash
cd platform-api && .venv/bin/python scripts/acceptance_gemini_chain.py
# 期望最后一行：总体: PASS
# 证据落盘在 docs/plans/evidence/<日期>-gemini-chain/
```

每条拆解未完成的素材在导出时会进 `skipped` 并写明原因（例如
`拆解未完成（status=pending）`），不会悄悄从文档里消失。

---

## 6. 安全清单（公网暴露前逐条勾）

公网 `/mcp` 等于把 43 个工具放在互联网上，每个工具背后是你登录着的真实平台账号。
这几条不是可选的：

- [ ] `PLATFORM_MCP_REMOTE_ALLOW_OPERATE=false`（只读）
- [ ] 给公网单独建一把 **`read` scope** 的 Key，不要复用本机那把带 `operate` 的
- [ ] 那把 Key 的**每分钟限流调低**（例如 20），不要把默认 60 给公网
- [ ] 反代只放行 `/mcp` 与 OAuth 相关路径，其余 404（§2.2 已配）
- [ ] 接 Gemini 时确认 `PLATFORM_MCP_OAUTH_PUBLIC_BASE` 与访问域名完全同源（§4.1）
- [ ] 强制 HTTPS，HTTP 跳转或直接拒绝
- [ ] 平台机器防火墙只放行 443，`9100` 不对公网开放
- [ ] 确认公网入口碰不到平台后台：`curl https://mcp.example.com/api/accounts` 应为 404
- [ ] 记下这把 Key 放在哪，能随时在「AI 接入」页吊销
- [ ] 定期看「API Key」页的调用审计，发现异常调用立刻吊销

> 想更进一步：把 `PLATFORM_MCP_ALLOWED_HOSTS` 收到只有那个域名，
> 再在反代上加 IP 白名单或 Cloudflare Access（仅允许指定邮箱登录后再访问）。

---

## 7. 常见故障对照表

| 现象 | 真正原因 | 怎么改 |
|---|---|---|
| `421 Invalid Host header` | `PLATFORM_MCP_ALLOWED_HOSTS` 没写外部域名 | §4 |
| `404`，且能访问到平台网页 | 反代路径没匹配 `/mcp`，请求落到了平台 SPA 兜底 | §2.2 |
| `502 Bad Gateway` | 反代指向的地址/端口错了，或平台没起 | `docker compose ps`、`curl 127.0.0.1:9100/api/system/version` |
| 连上但工具调用一直超时 | 反代缓冲了 SSE 流 | 加 `proxy_buffering off` / `flush_interval -1` |
| `401` 但 Key 明明是对的 | Key 复制时带了空格/换行；或用了 `admin` 之外的 scope 却调写工具 | 重新建一把；核对 scope |
| `307` 重定向到 `/mcp/` | 用了旧版本（Mount 挂载方式） | 升级到带精确路由的版本 |
| 证书签不下来 | 80 端口被封 | 用 DNS-01 验证（§2.2） |
| Gemini 报「无法连接授权服务器」/ 一直转圈 | `PLATFORM_MCP_OAUTH_PUBLIC_BASE` 写成了内网地址，或 OAuth 没启用 | §4、§4.1 |
| 同意页打不开 / 白屏 | 反代没放行 `/oauth/consent` | 反代要转发 `/mcp`、`/oauth/*`、`/.well-known/*`、`/authorize`、`/token`、`/register`、`/revoke` |
| 同意页提示要登录，登录后还是提示 | 登录用的是**另一个域名**，会话 Cookie 不共享 | 用与 `PLATFORM_MCP_OAUTH_PUBLIC_BASE` 同一个域名登录 |
| `invalid issuer` | issuer 与客户端访问的地址不同源 | 核对 `PLATFORM_MCP_OAUTH_PUBLIC_BASE` 与地址栏域名一致 |

---

## 8. 收工检查

```bash
# 服务端确认开关生效（日志里应有一行「远程 MCP 端点已启用」）
docker compose logs platform-api | grep "远程 MCP"

# 确认版本
curl -s https://mcp.example.com/ 2>/dev/null | head -c 200
```

把这一节的三项结果（DNS 输出、401/200 的 curl 状态码、真客户端 `list_accounts` 的返回）
贴给用户，并在报告里明确写清：

1. 用的是哪条路线（端口映射 / Cloudflare Tunnel / frp）；
2. 域名是什么、证书到期时间；
3. **Gemini 目前接不了**（除非已实现 OAuth）——如果你走了路 C，必须写明「这是无鉴权公网端点」的风险。
