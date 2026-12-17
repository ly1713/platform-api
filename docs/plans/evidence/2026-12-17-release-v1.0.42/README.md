# v1.0.42 发布与 NAS 真机验收证据（2026-12-17）

## 背景

本次发布合并搜索风控底座与「搜索结果一键关注」改造：

- **搜索风控底座**：关键词试搜接入数据库缓存（普通 TTL 600s / 空结果 120s）、跨进程 single-flight（`SearchInflight`）、共享令牌桶（平台桶 + 账号桶，按预估上游页数扣费）、平台/账号冷却键；失败按 `auth / business / risk / rate_limit / network` 分类，返回 `Retry-After`、`X-Search-Error-Code`、`X-Search-Retryable`，状态码覆盖 400 / 409 / 429 / 502 / 503 / 504。
- **搜索后关注闭环**：
  - Web：`POST /api/followed-creators`、`POST /api/crawl-tasks/search`；
  - Skills API：`GET /api/skills/crawl-tasks/search`、`GET|POST /api/skills/followed-creators`；
  - MCP：新增 `search_platform`、`follow_creator`、`list_followed_creators`，对外工具清单共 53 个；
  - 搜索结果动态标注 `followed` / `followed_creator_id`；缓存只存未标注原始条目，命中缓存时重新标注；关注幂等复用既有 `Subscription`，归档行可复原，快手等无 creator 能力平台返回 422。
- **前端修复**：修复 `Crawl.vue` 试搜弹窗 `platformLabel` 未解包 computed 导致的运行时错误；试搜弹窗展示平台/条数提示与「已关注 / 关注博主」操作区。
- **数据库迁移**：`0045_search_risk_control` 新增 `rate_limit_bucket`、`search_inflight` 表。

## 本地验证

- 后端全量测试：`pytest tests/ -q` → **2176 passed, 2 skipped**
- 前端：`bun run check`、`bun run lint` 与生产构建通过
- 本地隔离环境 API / Skills / MCP / Playwright 真机链路验收通过，期间发现并修复前端 `platformLabel` bug

## 发布

- 版本：`v1.0.42`（最高已发布 `v1.0.41` patch + 1）
- 代码提交：`cd259ff1d09c80e56878a302c0fbd1004ab890b8`（`feat(search): 搜索风控底座与搜索结果一键关注`）
- GitHub Actions run：`49993996235`（success；test 5m18s，build 11m32s）
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.42
- 镜像 digest（NAS `docker image inspect` 核对一致）：
  - `ghcr.io/ly1713/platform-api:v1.0.42` → `sha256:f69bf2a12a8278f778dbe52aa94f2467ea05830f84d3a983650a4c1d617fa349`
  - `ghcr.io/ly1713/platform-api-updater:v1.0.42` → `sha256:c3e5ea6b25d89aea6c056d338b12b47449510f75a4bcda48274f5e4d80fe8d6e`

## NAS 升级

- 升级前：主栈 `v1.0.41`（commit `1c51168d065a992be2fca3fbc4ab4e642a022409`，DB `0044`，`db_in_sync=true`），MCP 栈 `v1.0.41`，`.env` 双版本号均为 `v1.0.41`
- `.env` 备份：`.env.bak-v1.0.42-20261217T065752Z`
- 主栈通过升级接口 `POST /api/system/upgrade`（`{"version":"v1.0.42","expected_commit":"cd259ff..."}`）走正式一键升级链路（备份 → 拉取 → 重建 → 健康校验 → pin）
  - 结果：`status=success`，`commit_verified=true`，`reversible=true`
  - 预升级备份：`backup-v1.0.42-20261217T065803Z.tar.gz`（548M，sha256 `414d75adc774228bd2a2badd0ff64ccaf1c12e085fd6af11fc49048f7391196b`，`sha256sum -c` OK，含 `manifest.json` / `db.dump` / `data.tar.gz`；文件名/manifest 的 `version` 由升级引擎按目标版本标注，实际快照为升级前 `v1.0.41` 内容）
  - `.env` pin 已写入：`PLATFORM_VERSION=v1.0.42`、`PLATFORM_UPDATER_VERSION=v1.0.42`（第 9/23 行）
- 边车：`platform-updater` 手动 `pull` + `--force-recreate` 升级至 `v1.0.42`（healthy）
- MCP 独立栈：`.env` 备份（`.env.bak-v1.0.42-20261217T070359Z`）后 `v1.0.41 → v1.0.42`，容器 healthy
- 升级后：`/api/system/version` → `v1.0.42` / commit `cd259ff...` / `db_revision=0045` / `db_head=0045` / `db_in_sync=true`；api / worker / updater / db / mcp 全部正常；api、worker、updater、mcp 升级后日志 `error_lines=0`；`pg_stat_activity` 中 `idle in transaction` 为 0
- 数据库迁移：`alembic 0045`，`rate_limit_bucket` 与 `search_inflight` 表已创建
- 说明：NAS 主栈 compose 文件是本地定制版（含 NAS 专属挂载），本次未覆盖；新增搜索风控配置项均有应用默认值，旧 compose 可直接运行

## 真机验证结果

### 通用只读回归

- `scripts/acceptance_release_nas.py` → `passed=true`，checks **41/41** 通过
- `console_errors=0`、`known_avatar_errors=0`、`page_errors=0`、`api_5xx=0`，17 张截图（`release/report.json` 与 `release/`）

### 搜索风控 / 关注闭环专项验收（22/22 通过）

- **基础契约**：版本接口 `v1.0.42` / commit / DB `0045` / `db_in_sync=true`；`/api/agent/manifest` 工具数 53 且 `follow_creator` 为 operate `POST /api/skills/followed-creators`；OpenAPI 含 `POST /api/followed-creators`、搜索字段 `cached/pages/warning` 与条目字段 `followed/followed_creator_id`
- **临时验收任务**：生产库原有 0 个采集任务，验收前创建 1 个**临时禁用**任务（id 17，bilibili，热门优先，关键词 `露营装备`，`enabled=false`，`to_candidate=false`），仅用于试搜验证；验收结束已硬删除（`DELETE` → HTTP 200 `{"ok":true}`），任务数恢复为 `0`，DB `crawl_task=0`
- **真实试搜**：返回 20 条真实结果，每条都带 `followed` / `followed_creator_id`；首次调用 `cached=false, pages=1`；同参数第二次调用 `cached=true, pages=0` 且 `external_id` 集合一致
- **错误响应契约**：非法平台 `__invalid__` → HTTP 400，`X-Search-Error-Code: UNSUPPORTED_PLATFORM`，`X-Search-Retryable: false`
- **Web 关注接口**：关注列表 427 条；对既有博主重复 `POST /api/followed-creators` 幂等复用同一行（id 1），总数仍 427，`sync_enabled/sync_videos` 未被误改；快手平台返回 422 且不建空订阅
- **Skills API（临时 API Key）**：关注列表 200 且条数与管理员一致（427）；试搜 `cached=true, pages=0`，20 条；幂等关注正常；调用日志落审计 3 条（`search_platform` / `list_followed_creators` / `follow_creator`），`follow_creator` 中文动作=「关注博主」
- **MCP**：工具数 53 且包含 `search_platform` / `follow_creator` / `list_followed_creators`；`search_platform` 命中缓存（`cached=true, pages=0`）且条目带 `followed`；`follow_creator` 幂等返回既有 id 1；`list_followed_creators` 含该行；非法平台返回 `isError=true` 且透出 `UNSUPPORTED_PLATFORM` 可读原因
- **真实浏览器 UI（NAS 生产页面，Playwright Chromium，1440×900）**
  - 打开 `/#/crawl`，按关键词 + 平台文案 + 排序文案找到任务卡片并点击「试搜」
  - 弹窗渲染 20 条 `.trial-item`，与后端 `expected_count=20` 一致；提示含平台文案 `bilibili` 与 `共 20 条`
  - 关注操作区 20 个 `.trial-act` = 0 个已关注 badge + 20 个「关注博主」按钮
  - `pageerror=0`、`/api` 4xx+5xx=0、JS console error=0、无 `platforms.find` 崩溃
  - 截图：`ui-search-trial.png`
  - 另见「未验证 / 遗留」中的封面图 CSP 已知问题（已单独计数为 20 条外部资源加载失败，不计入 JS/API 错误）

### 现场清理与安全

- 临时 API Key（id 9）：`DELETE /api/ai/keys/9` → HTTP 200 `{"ok":true}`；该接口为软吊销（`api_key.enabled=false`，行保留用于审计）；旧 Key 调用 Skills API → HTTP 401
- 临时管理员 token：`POST /api/auth/logout` → HTTP 200 `{"ok":true}`；旧 token 调用受保护接口 → HTTP 401
- token / API key 明文未写入任何证据文件；本地临时 token / key / 验收脚本文件已删除
- 临时采集任务已硬删除；旧 SSH 隧道进程已清理，无残留验收进程
- 验收后健康：`search_inflight=0`、`crawl_task=0`、`rate_limit_bucket=2`（真实试搜令牌桶记录，属预期）、`alembic 0045`、`api_key id=9 enabled=False`、`idle_in_tx=0`；容器全部正常；日志扫描仅出现 2 条**故意构造的非法平台 MCP 测试**失败审计（`UNSUPPORTED_PLATFORM`），无其他异常

## 未验证 / 遗留

- **封面图 CSP 已知问题（不阻塞本次搜索/关注链路）**：试搜弹窗的封面 `<img>` 使用平台外链，生产 CSP `img-src 'self' data: blob:` 会拦截 Bilibili 封面 CDN，使用户看到破图占位，并产生 20 条 CSP 违例记录（已作为 `external_resource_errors` 单独记录，不计入 JS / API 错误）。后续可复用同源图片代理思路新增封面代理接口修复；本次未在 `v1.0.42` 中改动。
- 未在生产搜索弹窗点击「关注博主」按钮以避免写入真实关注数据；生产通过既有博主幂等关注（Web / Skills / MCP）验证，真实浏览器点击流程在本地隔离环境已验证。
- 未在生产主动触发平台风控冷却 / 429 / single-flight 竞态（避免影响真实上游风控状态）；缓存命中和错误响应头已在生产验证，其余风控分支由本地自动化测试覆盖。
- 未做真实备份恢复演练；备份只做了 sha256、成员与 manifest 校验。
- NAS 主栈本地定制 compose 未改动；若后续要自定义搜索风控环境变量，需要在 NAS 侧单独维护。

## 文件索引

- `pre-upgrade.txt`：升级前版本、容器、`.env` pin、备份列表
- `env-backup.txt`：升级前 `.env` 备份记录
- `upgrade-trigger.txt` / `upgrade-status.txt`：升级触发与步骤/终态记录（含 `commit_verified=true`）
- `post-upgrade-pre-updater.txt`：API/worker 升级完成、边车重建前的状态
- `updater-recreate.txt`：updater 边车升级到 `v1.0.42`
- `backup.txt`：预升级备份文件、sha256 校验、成员与 manifest
- `post-upgrade-health.txt`：升级后版本、容器、digest、日志错误扫描、MCP 版本、数据库会话采样
- `db-migration.txt`：迁移 `0045` 与新表结构
- `release-acceptance.txt` + `release/`：通用只读验收摘要、报告 JSON 与 17 张截图
- `search-follow-acceptance.txt` / `search-follow-acceptance.json` + `ui-search-trial.png`：搜索风控与关注闭环专项验收（22/22）与截图
- `release.json`：GitHub Release 元数据
- `mcp-upgrade.txt`：MCP 独立栈升级记录
- `key-revoke.txt`：临时 API Key 吊销与失效验证
- `logout.txt`：临时 token 注销与失效验证
- `post-acceptance-health.txt`：验收后容器、数据库计数、日志异常扫描与清理核对
