# v1.0.41 发布与 NAS 真机验收证据（2026-12-16）

## 背景

生产库中的播放指标长期无法获得有效数据：只读核对显示 10,295 条内容中仅 1,281 条有播放快照，且这 1,281 条全部为 **0**（无一条大于 0）。总览页却把它展示成「播放指标 1,281/10,295 / 补抓缺失」，用户要求将该播放指标彻底下线删除。

本次 `v1.0.41` 移除的范围：

- **总览页（Overview）**：删除子信息栏里的「播放指标 N/M」与「补抓缺失」按钮，以及相关状态、请求函数和样式。
- **素材库（Assets）**：删除素材卡片里的「播放 · 未抓到 · 补抓」行与 `.metric-unknown` 样式；保留已有的「刷新指标」按钮（用于互动指标刷新）。
- **后端 API**：删除 `POST /api/assets/refresh-metrics/bulk` 批量补抓接口及其请求/响应模型；删除 `DashboardMetricCoverage`、`DashboardSummary.metric_coverage`、`DashboardPlatform.metric_coverage`；总览统计不再计算覆盖率。
- **类型与测试**：重新生成 `web/src/api.generated.ts`；更新受影响测试，新增断言确认批量接口已不存在、dashboard 不再返回 `metric_coverage`。

说明：本次移除的是「播放指标覆盖率统计 + 批量补抓入口」这套功能；其他既有播放量展示（如总览「热门 Top」、对标账号报告、素材拆解中的播放数值）不在本次改动范围，仍按原有接口数据显示。

## 本地验证

- 后端全量：`pytest tests/ -q` → **2141 passed, 2 skipped**（367.83s）
- 受影响定向测试：**27 passed, 1 skipped**
- 前端：`bun run check`（API 类型生成一致 + `vue-tsc`）、`bun run lint`、`bun test`（10 pass）通过
- 前端生产构建：`bun run build` 通过（1821 modules）
- 本地产物检查：`web/dist` 不再包含 `播放指标 / 补抓缺失 / refresh-metrics/bulk / metric_coverage`；OpenAPI 中批量接口、覆盖率 schema/字段均已移除

## 发布

- 版本：`v1.0.41`（最高已发布 `v1.0.40` patch + 1）
- 代码提交：`1c51168d065a992be2fca3fbc4ab4e642a022409`
- GitHub Actions run：`49889133192`（success；test 6m31s，build 11m18s）
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.41
- 镜像 digest（NAS `docker image inspect` 核对一致）：
  - `ghcr.io/ly1713/platform-api:v1.0.41` → `sha256:5806ccbd40e837314589ebc5d4ac359304470474bef764c38fe16c47f7e82d97`
  - `ghcr.io/ly1713/platform-api-updater:v1.0.41` → `sha256:33c7557f1c903773c444fb19c5e838834533ab8a2132c2dab1a7d9feea635067`

## NAS 升级

- 升级前：主栈 `v1.0.40`（commit `2770aab...`，DB `0044`，`db_in_sync=true`），MCP 栈 `v1.0.40`，`.env` 双版本号均为 `v1.0.40`
- `.env` 备份：`.env.bak-v1.0.41-20261216T200743Z`
- 升级方式：通过 updater 边车 `POST /upgrade` 走正式网页一键升级流程（备份 → 拉取 → 重建 → 健康校验 → pin）
  - 结果：`success`，`expected_commit` 校验通过（`commit_verified=true`）
  - 新备份：`backup-v1.0.41-20261216T200753Z.tar.gz`（543M，sha256 OK，含 `manifest.json` / `db.dump` / `data.tar.gz`；文件名/manifest 的 `version` 由升级引擎按目标版本标注，实际内容为升级前 `v1.0.40` 快照）
  - `.env` pin 已写入：`PLATFORM_VERSION=v1.0.41`、`PLATFORM_UPDATER_VERSION=v1.0.41`（第 9/23 行）
- 边车：`platform-updater` 另行 `pull` + `--force-recreate` 升级到 `v1.0.41`（healthy）
- MCP 独立栈：`.env` 备份（`.env.bak-v1.0.41-20261216T201326Z`）后 `v1.0.40 → v1.0.41`，容器 healthy
- 升级后：`/api/system/version` → `v1.0.41` / commit `1c51168...` / `db_revision=0044` / `db_head=0044` / `db_in_sync=true`；api / worker / updater / db / mcp 均正常；api、worker、updater、mcp 最近日志 `error_lines=0`；`pg_stat_activity` 中 `idle in transaction` 为 0

## 真机验证结果

- **API**
  - `/api/dashboard/summary`：200，顶层与 `platforms[]` 均无 `metric_coverage`
  - `POST /api/assets/refresh-metrics/bulk`：不再存在；NAS 生产环境下返回 `405 Method Not Allowed`（`Allow: GET, HEAD`），与任意未知 `POST /api/does-not-exist` 的 SPA 回退行为一致；OpenAPI 中无该 path
  - `/openapi.json`：批量接口、`DashboardMetricCoverage`、`BulkRefreshOut`、`DashboardSummary.metric_coverage` 均不存在；单素材 `POST /api/assets/{asset_id}/refresh-metrics` 仍在
- **真实浏览器（NAS 生产页面，Playwright Chromium，1440×900）**
  - 总览页：`播放指标`、`补抓缺失`、`1,281/10,295` 均不存在；`.ov-coverage` 元素数为 0
  - 素材库：`未抓到`、`补抓` 均不存在；`.metric-unknown` 数为 0；`刷新指标` 按钮仍存在（60 个）；
  - 页面 console_errors=0
  - 截图：`ui-overview-no-play-coverage.png`、`ui-assets-no-play-backfill.png`
- **只读验收脚本**：`acceptance_release_nas.py` → `passed=true`，checks 41/41 通过，`console_errors=0`、`page_errors=0`、`api_5xx=0`，17 张截图（`release/report.json` 与 `release/`）
- **登出**：临时管理员 token 已 `POST /api/auth/logout`（`{"ok":true}`），随后接口返回 401；token 未写入任何证据文件，本地临时 token 文件已删除

## 未验证 / 遗留

- 未在 NAS 实机点击单素材「刷新指标」（会产生写任务，为保持只读验收未触发）；已通过 OpenAPI 确认路由保留，本地测试覆盖单素材刷新路径。
- 未删除历史 `content_metric_snapshot` 指标数据（破坏性操作，未执行）；本次只下线展示入口与批量补抓/覆盖率接口。
- 未做真实恢复演练；新备份只做了 sha256、成员与 manifest 校验。
- 其他播放量展示（热门 Top、对标报告、素材拆解里的播放数值）未改动；若需一并移除，需另行确认后发新版本。

## 文件索引

- `pre-upgrade.txt`：升级前版本、容器、`.env` pin、备份列表
- `env-backup.txt`：升级前 `.env` 备份记录
- `upgrade-trigger.txt` / `upgrade-status.txt`：updater 升级触发与步骤/终态记录
- `post-upgrade-pre-updater.txt`：API/worker 升级完成、边车重建前的状态
- `updater-recreate.txt`：updater 边车升级到 `v1.0.41`
- `backup.txt`：预升级备份文件、sha256 校验、成员与 manifest
- `post-upgrade-health.txt`：升级后版本、容器、digest、日志错误扫描、MCP 版本、数据库会话采样
- `feature-removed-api.txt`：dashboard/OpenAPI/批量接口移除验证
- `feature-removed-ui.txt` + `ui-*.png`：真实浏览器页面移除验证与截图
- `release-acceptance.txt` + `release/`：只读验收摘要、报告 JSON 与 17 张截图
- `release.json`：GitHub Release 元数据
- `mcp-upgrade.txt`：MCP 独立栈升级记录
- `logout.txt`：临时 token 注销与失效验证
