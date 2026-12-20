# 海外平台接入设计（YouTube / X / Reddit）

日期：2026-12-17
分支：`feat/overseas-platforms`（独立 worktree `/home/ztb/worktrees/platform-api-overseas`）
范围：账号凭证与体检、博主关注/追更、关键词搜索、下载、指标刷新、前端平台视觉、测试。

状态（2026-12-17 收尾）：YouTube / X 已完成实现与真网验收；Reddit 代码与离线测试完成，真网验收暂跳过（待 OAuth 凭证）；分支待合入 `main`。

## 目标

在现有「平台能力清单（`app/domain/capabilities.py`）+ 适配器注册表（`app/modules/`）+ 统一抓取/下载/同步管线」上，按 **YouTube → X → Reddit** 分阶段接入三个海外平台，全链路对齐现有国内平台的使用体验；能匿名实测的先真网实测，必须账号凭证的部分如实标注「待提供凭证」。

## 平台方案总览

| 平台 | 代码 | 凭证 | 来源类型 | 搜索 | 下载 | 指标刷新 | 关注导入 |
|------|------|------|----------|------|------|----------|----------|
| YouTube | `youtube` | 整段 Cookie（含 `SAPISID` / `__Secure-3PSID` 等） | `creator` | yt-dlp `ytsearchN:`（可用 Cookie） | yt-dlp + node js runtime | 频道 RSS（需 `extra.channel_id`） | `feed/channels`（yt-dlp） |
| X | `x` | 整段 Cookie（必须含 `auth_token` 与 `ct0`） | `creator`、`favorite`（书签） | twscrape `api.search` | yt-dlp（`x.com/.../status/...`） | twscrape `tweet_details` | twscrape `following`（需 `twid`） |
| Reddit | `reddit` | OAuth script app 五字段：`client_id` / `client_secret` / `username` / `password` / `user_agent` | `creator`（`r/<sub>` 或 `u/<user>`）、`favorite`（Saved） | OAuth `oauth.reddit.com/search` | yt-dlp（reddit 帖子 URL） | 暂不刷新（`metrics=()`，抓取时仍记录初始值） | `subreddits/mine/subscriber` |

所有海外平台：`comments=False`（不加入 `comment_gate.COMMENT_PLATFORMS`，避免 worker 反复失败）；`download_qualities=("best","1080","720","audio")`；`keyword_crawl=True`；`follow_import=True`。

### 凭证与身份

- **YouTube**：`{"cookie": "<整段 Cookie>"}`。Cookie 只用于需要登录的页面/视频接口（下载、频道订阅列表）。体检：GET `https://www.youtube.com/account`（跟随重定向），最终落到 `accounts.google.com` 即登录态失效；200 留在 youtube.com 即在线，尝试从页面 `ytInitialData` 提取 `channelHandle` / `channelId` 作为昵称与 `external_id`。
- **X**：`{"cookie": "<含 auth_token + ct0 的整段 Cookie>"}`。`external_id` 从 `twid` Cookie（`u%3D<uid>`）解析，写入凭证的 `external_id` 字段供身份去重；`parse_manual_input` 校验必须含 `auth_token` 与 `ct0`。体检：用 twscrape 临时 sqlite 池（`tempfile.TemporaryDirectory`，用完即删）执行一次账号请求，再检查池内账号 `active` / `error_msg`（twscrape 对被封/失效账号会标记 inactive 并静默返回空结果，必须看池状态而不能只看返回值）。twscrape 的 Telemetry 通过 `TWS_TELEMETRY=0` 关闭，严禁意外上报。
- **Reddit**：OAuth2 password grant。`POST https://www.reddit.com/api/v1/access_token`（HTTP Basic `client_id:client_secret`，`grant_type=password`），拿到 Bearer token 后访问 `https://oauth.reddit.com`。token 内存缓存（按 `client_id + username` 的哈希做 key，不落盘、不在 key 里放明文）。凭证是分字段 dict，因此不能沿用「只传 cookie 字符串」的搜索/下载通路：
  - `crawler.search` / `client.search` 增加可选 `credential: dict | None` 参数；
  - `crawl_service.search_platform` 与 `run_crawl_task` 解密完整凭证并传入；
  - 下载由内容所属账号凭证决定，Reddit 无 Cookie 时 `_content_cookie` 返回空（公开帖 yt-dlp 可匿名下载）。

### 内容条目映射（统一契约）

- **YouTube**：`external_id=videoId`，`content_type="video"`，`author_id=channel_id`（`UC...`），`author_name=频道名`，`url=https://www.youtube.com/watch?v=<id>`，`cover_url` 取缩略图，`published_at`/`metrics.play`/`metrics.like` 由频道 RSS（`feeds/videos.xml?channel_id=`，最新约 15 条）补齐，`extra={"channel_id": ...}`（供后续指标刷新复用）。
- **X**：`external_id=str(tweet.id)`，含视频 → `"video"`，含图片 → `"image"`，纯文字 → `"article"`；`author_id=str(user.id)`，`author_name=displayname || username`，`url=tweet.url`，`cover_url` 取视频缩略图/首图，`published_at=tweet.date`，`duration_sec=视频毫秒/1000`，`metrics={play,like,comment,favorite,share}`（share=retweet+quote），`extra` 保留最佳 mp4 variant 直链与用户名。
- **Reddit**：`external_id=t3_<id>`，`is_video`/`reddit_video` → `"video"`，图片帖 → `"image"`，其余 → `"article"`；`author_id="r/<subreddit>"`（关注粒度是版块），`author_name="r/<subreddit>"`，`url=https://www.reddit.com<permalink>`，`cover_url` 取缩略图/预览图，`published_at=created_utc`，`metrics={like:score, comment:num_comments}`，`extra={"subreddit","author","download_url"}`。

### 出站与风控

- HTTP 统一走 `rate_limit.http_client(platform)` / `egress.managed_client`（架构护栏禁止裸 httpx）。HTTP 代理按平台取 `egress.proxy_for(platform)`（yt-dlp / twscrape 也显式传）。
- yt-dlp 调用统一封装在 `app/modules/ytdlp_util.py`：安全选项、`socket_timeout`、`retries=1`、node js runtime（存在时设置 `js_runtimes={"node": {}}`）、`asyncio.to_thread`、每次调用前 `rate_limit.acquire(platform)`；异常文本映射为 `PlatformAuthError` / `PlatformRateLimitError` / `PlatformError`。
- 搜索风控底座 `search_guard._PAGE_SIZES` 增加 youtube=20、x=20、reddit=100；平台/账号冷却与预算复用同一套。
- 下载：`handlers._download_content` 补上「其它平台通用 yt-dlp fallback」（原本代码只有抖音/B 站两分支，其它平台返回 None 是预存缺陷）；`media_download.download(..., platform=...)` 按内容平台选代理，`_build_opts` 增加 node js runtime。

### 关注与订阅

- `followed_creators._PLATFORMS` 加入 `youtube`、`x`、`reddit`，错误文案按能力清单动态生成。
- 账号级开关：X 的 `favorite`（书签）与 Reddit 的 `favorite`（Saved）通过适配器 `list_sources` 返回单例 `remote_id`（`bookmarks` / `saved`）与 `singleton_sync_sources=("favorite",)`。YouTube 只有 `creator`，不开收藏开关。
- 刷新关注列表：三平台均实现 `list_followings`；X 依赖 `twid`，缺失时返回空列表并给可读错误。`fetch_follower_count` 三平台均实现（频道/用户/版块粉丝数）。

### 前端（先调用 frontend-design / impeccable 技能）

- `web/src/brand/platforms.ts` 增加 `youtube`（`#FF0000`）、`x`（`#000000`）、`reddit`（`#FF4500`）的 simple-icons 24×24 路径；所有页面自动生效。
- 去掉 `FollowedCreators.vue` 的硬编码 `PLATFORM_LABELS` / `SUPPORTED`，改为从 `/api/platforms` 能力清单 + `brand/platforms.ts` 推导；`Overview.vue`、`Assets.vue` 的本地 `PLATFORM_LABELS` 改用共享 `platformLabel`。
- `Accounts.vue` 已按 `credential_fields` 动态渲染，Reddit 五字段表单无需新增组件，只需保证 `parse_manual_input` 字段名与 `credential_fields` 一致。

### 合规与依赖

- 新增依赖 `twscrape`（MIT）与 `yt-dlp-ejs`（Unlicense AND MIT AND ISC，YouTube JS 挑战求解器）；`yt-dlp` 最低版本提升到 `2026.12.12`。已在 `docs/license-and-usage-compliance.md` 摘要、工作台权威副本与 `THIRD_PARTY_NOTICES.md` 补充条目。
- yt-dlp（Unlicense）、simple-icons（CC0）已在现有合规清单内。

## 分阶段与验证

1. **Phase 1 YouTube**：能力清单、适配器（凭证/体检/频道视频/RSS 指标/关注列表/粉丝数）、yt-dlp 工具层、搜索、下载 fallback、单测、可匿名真网实测（搜索、频道列表、RSS、`/account` 重定向）。下载/登录态依赖 Cookie，标注待凭证。
2. **Phase 2 X**：引入 twscrape、适配器（凭证解析/体检/推文拉取/书签/关注列表/粉丝数/指标）、搜索、下载 fallback、单测。全部需要 Cookie，标注待凭证。
3. **Phase 3 Reddit**：OAuth 客户端、五字段凭证、体检/搜索/版块&用户拉取/Saved/订阅版块/粉丝数、搜索凭证传参扩展、下载 fallback、单测。需要 Reddit API 应用与账号凭证，标注待凭证；本机 IP 访问 reddit web 受限，可通过 `PLATFORM_PLATFORM_PROXIES` 按平台代理。
4. **Phase 4 前端 + 文档 + 回归**：前端平台视觉与去硬编码、合规文档、全量测试（含架构护栏）、`bun run check/lint`、提交。
5. 之后：用户可见验收通过后合回 `main` 并删除临时分支；**未经用户明确确认不发布版本**。

## 已知边界

- YouTube 视频详情/下载无 Cookie 会被「Sign in to confirm you're not a bot」拦截；频道列表与 RSS、搜索可匿名。
- X 的 twscrape 在账号被锁/限流时会静默返回空结果，因此每次调用后都检查池内账号状态并映射为鉴权/风控错误。
- Reddit 的指标刷新、评论抓取不在本轮范围（能力清单如实声明）。
- 所有真实凭证相关验收项在没有用户提供凭证前只做离线 mock 测试，并在交付说明中逐条列明「待提供凭证」。

## 交付记录（2026-12-17 收尾）

- **已提交**：
  - `caa9dbd` feat(platforms): 接入 YouTube 与 X 平台（凭证体检/来源同步/搜索/下载/指标）
  - `a98104b` feat(platforms): 接入 Reddit 平台（OAuth 凭证/社区与用户来源/收藏/搜索/指标）
  - `6e4115c` feat(web): 接入 YouTube/X/Reddit 平台图标并清理前端硬编码平台清单
  - `291571e` fix(youtube): 从频道页解析订阅者数量
  - `2520b72` fix(deps): 升级 yt-dlp 并引入 yt-dlp-ejs 修复 YouTube 下载
- **真网验收**：YouTube / X 已完成（使用 ego lite 已登录会话凭证，凭证未落库、未进提交，临时文件已清理）；Reddit 暂跳过。详见 [验收记录](evidence/2026-12-17-overseas-platforms/README.md)。
- **测试**：后端全量 `2255 passed, 2 skipped`；`tests/test_youtube_platform.py` 18 passed；API 类型检查、`tsc` 与前端构建 lint 通过。
- **真网实测修复**：YouTube 粉丝数改为解析频道页订阅文案；YouTube 下载依赖升级为 `yt-dlp>=2026.12.12` + `yt-dlp-ejs>=0.9.0`。
- **未完成 / 遗留**：
  - Reddit 真网验收等待 Reddit OAuth App 五字段凭证（或另行确认是否增加 Cookie 模式适配）。
  - 分支尚未合入 `main`：主工作区 `/www/wwwroot/xsai-workbench/platform-api` 被另一并发会话占用且有未提交改动，合并前需先等该工作区收尾。
  - 未发布版本 / tag / Release（按规则需用户明确确认）。
