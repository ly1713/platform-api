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

平台目前的远程 MCP 端点 **只支持 API Key 鉴权**（`Authorization: Bearer sk-...`）。
平台内部**没有 OAuth 授权服务器**，也没有 `/authorize`、`/token`、`/.well-known/oauth-*` 这些端点。

这直接决定了各类客户端能不能接：

| 客户端 | 能不能填自定义请求头 | 当前能否直连 |
|---|---|---|
| Claude Code（CLI） | 能（`--header`） | ✅ 能 |
| Codex（`config.toml`） | 能（`http_headers`） | ✅ 能 |
| Cursor / 其他支持 `headers` 的客户端 | 能 | ✅ 能 |
| **Gemini「设置自定义的关联应用」→ Cloud MCP** | **不能**，只给 Server URL + 可选 OAuth 客户端 ID/密钥 | ⚠️ 需前置 OAuth 转接头，见 0.1 |

### 0.1 Gemini 那种表单怎么办

Gemini 的 Cloud MCP 表单里只有两个字段：**Server URL**，以及「高级设置」里的
**OAuth 客户端 ID / 客户端密钥**。它**没有**让你填 `Authorization` 头的地方。

于是只有三条路：

**路 A（推荐，先做）：先按本清单把公网 HTTPS 打通，接 Claude Code / Codex。**
这一步做完，公网接入就成立了，Gemini 只是「换一个客户端」的问题，不影响基础设施。

**路 B（想接 Gemini 才需要）：在前面挂一个 OAuth 转接头，别改平台源码。**
OAuth 是「Gemini 这种客户端的接入形状」，不是平台能力——只有不能填请求头的客户端需要它，
做进平台本体等于让所有部署都背一张迁移和四张表。仓库里已有现成的外挂实现
`mcp-oauth-gateway/`（在 `xsai-workbench` 根目录下）：它对外演一个标准 OAuth 2.1
授权服务器，对内拿**一把普通 `sk-` Key** 转发到本平台的 `/mcp`。**本平台一行都不用改**，
它能做的严格等于那把 Key 能做的。部署见该目录的 `deploy/README.md`。

> 反代注意：OAuth 需要 `/.well-known/*`、`/register`、`/authorize`、`/token` 与
> `/mcp` **在同一个源下都可达**。若沿用只转发 `/mcp` 的规则，客户端会拿不到元数据，
> 表现为「连接失败」——而错误信息完全指不到反代配置。

**路 C（不推荐，仅明确知情时）：在反代上塞一个固定 Key。**
让 nginx 把外部请求统一加上 `Authorization: Bearer <平台Key>` 再转发。这样 Gemini 只填 URL
就能连——**但等于把一把可读可写的 Key 公开给了任何知道这个 URL 的人**。真要用，必须同时：
Key 只给 `read` scope、开 `PLATFORM_MCP_REMOTE_ALLOW_OPERATE=false`、用不可猜的 URL 路径、
并把限流压到很低。即便如此它仍是「无鉴权公网端点」，只适合短期试验，不要长期挂着。

> 本清单正文按**路 A + 路 B 的前置条件**写：先把公网链路、证书、Host 白名单做对。
> 路 B 的 OAuth 实现不在本清单范围内，下文提到时会给明确的接入点。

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

### 2.2 用独立子域名，只反代 /mcp（重要）

**不要**把整个平台暴露到公网。平台网页有管理后台、素材库、账号列表——那是给人用的，
不该出现在公网入口。做法：`mcp.example.com` 只放行 `/mcp` 一条路径，其余一律 404。

这样即使 URL 泄漏，攻击面也只有 43 个 MCP 工具，而不是整个后台。

**Caddy（推荐，证书自动签、自动续）：**

```caddy
mcp.example.com {
    # 只放行 MCP 端点；其余路径直接 404，公网碰不到平台后台
    handle /mcp* {
        reverse_proxy 127.0.0.1:9100 {
            # MCP 的 GET 是长连接 SSE 流，必须关掉缓冲，否则客户端收不到消息
            flush_interval -1
        }
    }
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
```

```bash
docker compose up -d          # 或 docker compose restart platform-api
```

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

---

## 6. 安全清单（公网暴露前逐条勾）

公网 `/mcp` 等于把 43 个工具放在互联网上，每个工具背后是你登录着的真实平台账号。
这几条不是可选的：

- [ ] `PLATFORM_MCP_REMOTE_ALLOW_OPERATE=false`（只读）
- [ ] 给公网单独建一把 **`read` scope** 的 Key，不要复用本机那把带 `operate` 的
- [ ] 那把 Key 的**每分钟限流调低**（例如 20），不要把默认 60 给公网
- [ ] 反代只放行 `/mcp`，其余路径 404（§2.2 已配）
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
| Gemini 报授权失败 | 平台没有 OAuth 服务器 | 见 §0.1，路 B 之前不要试 |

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
