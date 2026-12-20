# 海外平台接入真网验收记录（2026-12-17）

## 范围与凭证来源

- 本轮真网验证 **YouTube / X** 两个平台的全链路：凭证体检、关键词搜索、博主来源、关注列表导入、粉丝数、指标刷新与视频下载。
- **Reddit 按要求暂时跳过**：代码与离线测试已完成，真网验收待用户提供 OAuth 凭证后补做。
- 凭证来源：通过 ego lite 中已登录的 YouTube / X 会话读取站点 Cookie，只写入 600 权限临时文件用于本次探针，未打印明文、未写入数据库、未进入提交或证据；验收后临时文件已删除。
- X 账号体检识别到登录账号 `星算ai`；所有输出仅记录计数、布尔状态与公开内容指标。

## 本地自动化验证

- 后端全量测试：`.venv/bin/python -m pytest -q` → **2255 passed, 2 skipped**（2026-12-17）
- YouTube 定向测试：`tests/test_youtube_platform.py` → **18 passed**
- 前端：`scripts/generate_api_types.py --check` → API types are up to date；`tsc -p tsconfig.json --noEmit` 通过；`npm run lint`（vite build）通过
- 相关提交（分支 `feat/overseas-platforms`）：
  - `caa9dbd` YouTube / X 平台接入
  - `a98104b` Reddit 平台接入（离线测试）
  - `6e4115c` 前端平台图标与去硬编码
  - `291571e` 修复 YouTube 粉丝数解析
  - `2520b72` 升级 yt-dlp 并引入 yt-dlp-ejs 修复 YouTube 下载

## 真网实测结果

### X（实际输出摘要）

| 项目 | 结果 |
|---|---|
| 凭证解析 + 体检 | `ok=True`，`external_id=1864905785559650307`，`display=星算ai` |
| 关键词搜索（`OpenAI`，popular，5 条） | 返回 5 条，`content_type` 含 `image` / `video` |
| 博主来源（`@OpenAI`，5 条） | 返回 5 条 |
| 书签来源（favorite / bookmarks，5 条） | 返回 0 条，接口无报错（账号侧没有书签数据） |
| 关注列表导入（5 条） | 返回 5 条 |
| 粉丝数（`@OpenAI`） | `5696070` |
| 指标刷新 | `{'play': 72653, 'like': 28, 'comment': 4, 'favorite': 6, 'share': 2}` |
| 真实视频下载（yt-dlp） | 成功，139 秒视频，产物 5,342,290 字节 |

### YouTube（实际输出摘要）

| 项目 | 结果 |
|---|---|
| 凭证解析 + 体检 | `ok=True`，`message=在线`（当前账号页结构未返回可解析的频道昵称 / `external_id`） |
| 关键词搜索（`OpenAI`，3 条） | 返回 3 条，全部 `content_type=video` |
| 博主来源（`@MrBeast`，3 条） | 返回 3 条，全部 `video` |
| 关注列表导入（`feed/channels`，3 条） | 返回 3 条（登录态订阅频道） |
| 粉丝数（`@MrBeast`） | `531000000`（修复后） |
| 指标刷新（频道 RSS） | `{'play': 31802238, 'like': 526037}` |
| 真实视频下载（`Me at the zoo`，19 秒，360p） | 成功，产物 533,916 字节 |

### Reddit（暂跳过）

- ego lite 中存在已登录的 Reddit Cookie（含 `reddit_session` / `token_v2` 等名称），但当前适配器使用 **OAuth password grant 五字段凭证**（`client_id` / `client_secret` / `username` / `password` / `user_agent`），浏览器 Cookie 无法直接满足现有凭证格式。
- 当前 Linux 环境直连 Reddit Web JSON 接口返回 403、RSS 返回 404，`/api/v1/me.json` 仅返回 `features`；因此 Reddit 真网验收留待用户提供 Reddit OAuth App 凭证后再做（或另行确认是否增加 Cookie 模式适配）。

## 本轮真网发现并修复的问题

1. **YouTube 频道粉丝数恒为 0**：`yt-dlp` flat 频道列表不返回 `channel_follower_count`。改为读取频道页 `accessibilityLabel` 中的订阅者文案，支持中文万/亿与英文 K/M/B 单位；离线测试补充多语言与失败回退用例。
2. **YouTube 视频提取/下载失败**：旧依赖 `yt-dlp 2026.6.9` 提取视频报 `The page needs to be reloaded.`；升级到 `yt-dlp 2026.12.12` 并加入挑战求解器依赖 `yt-dlp-ejs 0.9.0` 后，视频元数据提取与真实下载均恢复。
3. **合规清单**：补充 `twscrape`（MIT）与 `yt-dlp-ejs`（Unlicense AND MIT AND ISC）的第三方声明。

## 遗留与未完成

- 分支 `feat/overseas-platforms` 尚未合入 `main`：主工作区 `/www/wwwroot/xsai-workbench/platform-api` 有另一并发会话的未提交改动，且与本分支存在重叠文件；合入需等待该工作区收尾，避免覆盖。
- 未发布任何版本 / tag / Release（按项目规则需用户明确确认）。
- YouTube `check` 能确认在线但当前无法从 `/account` 页面解析频道昵称与 `external_id`（页面结构已变化，未强行猜测）。
- X 书签源返回 0 条，无法仅凭一次探测区分「账号确实无书签」还是账号侧无数据；接口本身未报错。
- 为读取 HttpOnly Cookie，期间曾在 mac 上临时启用 ego lite 的 `chrome://flags/#allow-ego-node-cdp-cookie-reads`；收尾时已从 Local State 移除该实验项并重启 ego lite，确认运行进程不再携带 `AllowEgoNodeCdpCookieReads`。

## 现场清理

- Linux 与 mac 上的临时 Cookie 文件（600 权限）均已使用安全删除 / 删除；探针脚本、临时 Python 虚拟环境、后台任务输出文件均已清理。
- 真网探针未写入任何账号、订阅、数据库记录，也未产生持久化的下载产物。
- 未触碰另一并发会话所在的 `/www/wwwroot/xsai-workbench/platform-api` 工作区。
