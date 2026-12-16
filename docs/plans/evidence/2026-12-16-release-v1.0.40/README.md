# v1.0.40 发布与 NAS 真机验收证据（2026-12-16）

## 背景

生产巡检发现 5 个问题（A–E），本次修复其中 A/B/E 并发布 `v1.0.40`；C 通过预升级新鲜备份缓解；D 通过把 MCP 独立栈同步升到 `v1.0.40` 解决。

| 项 | 问题 | 处理 |
|----|------|------|
| A | 空转录（纯音乐/无人声经 VAD 过滤后 `full_text` 为空）仍入队 `analyze`，重试 3 次后失败并产生告警 | 工作流新增 `empty_transcript` 门禁：转录为空时 `analyze` 跳过、不建任务；`handle_analyze` 兜底改为不可重试；前端显示「已跳过 / 转录结果为空」；12 条历史错误素材重新登记为 `skipped`，14 条 `job_failed/analyze` 告警按组关闭 |
| B | `/api/events/stream` 等流式路由鉴权依赖持有请求级 DB 会话，整条流期间 Postgres 会话停在 `idle in transaction`（实测 15 分钟+） | `authz.require(..., release_session=True)` 鉴权后立即 `db.close()`；SSE、归档头像、视频流、签名下载路由接入；媒体下载在返回流式响应前显式释放会话 |
| C | 最近一次自动备份停留在 12-03，手动升级未触发新备份 | 升级前通过 updater 侧车生成新鲜备份（v1.0.39，541M，sha256 校验通过，manifest 含 db.dump + data.tar.gz） |
| D | MCP 独立栈固定在 `v1.0.34`，与主栈 `v1.0.39`（DB revision 0044）版本不一致 | 备份 MCP `.env` 后升级到 `v1.0.40`，版本接口 `db_head=0044`、`db_in_sync=true`，健康检查通过 |
| E | 未知 `/api/*` 路径落入 SPA 回退，返回 200 `text/html` | SPA 回退前拦截 `api` / `api/*`，返回 JSON 404 |

另修复 `tests/test_web_hardening.py` 中篡改签名用例的随机假失败（原签名末位恰为 `0` 时再拼 `0` 等于未篡改）。

## 发布

- 版本：`v1.0.40`（最高已发布 `v1.0.39` patch + 1）
- 代码提交：`2770aabc68d11f6d33cc48b188ef4e28f6942b80`
- GitHub Actions run：`49870405187`（success）
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.40
- 镜像 digest：
  - `ghcr.io/ly1713/platform-api:v1.0.40` → `sha256:07a87101edaa573b70fe4619ac6c2cacb8a396608e332ed0e1938d72a0addafa`
  - `ghcr.io/ly1713/platform-api-updater:v1.0.40` → `sha256:ac381eacae09ad052ef1c098dd3164c63ca67616caa76931f8e7fcb63487200b`
- 本地验证：后端全量 `pytest tests/ -q` → **2143 passed, 2 skipped**（321.21s）；前端 `bun run check` / `bun run lint` / `bun test` 通过（10 pass）。

## NAS 升级

- 备份：`.env.bak-v1.0.40-20261216T182021Z`；新备份 `backup-v1.0.39-20261216T182022Z.tar.gz`（541M，sha256 OK，manifest version `v1.0.39`）
- `.env` pin：`PLATFORM_VERSION=v1.0.40`、`PLATFORM_UPDATER_VERSION=v1.0.40`
- 容器：`platform-api` / `platform-worker` / `platform-updater` / `db` 均为 v1.0.40 健康运行；api、worker、updater 最近日志 `error_lines=0`
- `/api/system/version`：`v1.0.40` / commit `2770aab...` / `db_revision=0044` / `db_head=0044` / `db_in_sync=true`

## 真机验证结果

- **E（未知 /api 404）**：`/api/does-not-exist`、`/api/system/health`、`/api` 均为 `404 application/json {"detail":"Not Found"}`；`/api/system/version` 200；`/` 200 HTML。
- **B（流式会话释放）**：升级前基线存在 pid 889672 `idle in transaction` 15 分 14 秒；升级后打开真实 SSE 流 12 秒、视频流 10 秒，采样时连接仍活着，但 `pg_stat_activity` 的 `idle in transaction` 均为 **0 行**，关闭后仍为 0 行。
- **A（空转录跳过）**：
  - 升级前：`media_asset.analyze_status` = done 124 / error 12 / pending 10014；12 条 error 全部为空转录；`job_queue` analyze = done 124 / error 14。
  - 对 12 条历史错误素材（9950, 9986, 10016, 10017, 10067, 10073, 10074, 10075, 10105, 10115, 10117, 10135）调用正式 API `POST /api/assets/{id}/analyze`：全部返回 `job_id: null`，工作流 `analyze` 步骤 `status=skipped`、`skip_reason=empty_transcript`、`error=""`，素材 `analyze_status=skipped`。
  - 升级后：`analyze_status` = done 124 / pending 10014 / skipped 12； analyze 任务仍为 done 124 / error 14（未新增任务）。
  - 关闭 14 条 `job_failed/analyze` 告警（`changed=14`），当前 active 告警仅剩 1 条与本次无关的 sync DNS 告警。
- **只读验收**：`acceptance_release_nas.py` → `passed=true`，checks 41/41 通过，`console_errors=0`、`page_errors=0`、`api_5xx=0`，17 张截图。
- **MCP 栈**：`v1.0.34 → v1.0.40`，容器 healthy；版本接口 `v1.0.40` / `db_revision=0044` / `db_head=0044` / `db_in_sync=true`（升级前 head 0039、sync false）；`/mcp` 对两个 Host 无鉴权返回 401；升级后日志有 `POST /mcp 200` 实际流量且 `error_lines=0`；`mcp-oauth-gateway` healthy。
- **登出**：临时管理员 token 已 `POST /api/auth/logout`（`{"ok":true}`），随后接口返回 401；token 未写入任何证据文件，本地临时文件已删除。

## 遗留 / 未验证

- **1 条 active 告警未处理**：id 564 `job_failed/sync`「拉取失败: `[Errno -3] Temporary failure in name resolution`」（首次出现 2026-12-13，升级前已存在，与本次修复无关）。
- **历史数据未删除**：`job_queue` 中 14 条历史 analyze error 行保留；12 条素材保留记录并标为 `skipped`。删除属破坏性操作，未执行。
- **未执行恢复演练**：新备份仅做了 sha256 与 manifest 校验，未做真实恢复演练；未执行生产故障回滚演练（沿用 v1.0.39 做法，回滚路径由自动化测试覆盖）。
- **MCP 验收范围**：做了健康、版本、鉴权、`/mcp` 可达性与日志检查，未跑完整浏览器页面验收。
- 升级重启后曾出现 2 条 `job_stale/sync` 告警（id 573/574，18:39:16），已自动 `resolved`。

## 文件索引

- `pre-upgrade.txt`：升级前版本、容器、.env pin、备份列表与镜像 digest
- `sse-baseline.txt`：修复前 `idle in transaction` 基线
- `backup.txt`：预升级备份、校验和、manifest
- `pin.txt`：`.env` 版本 pin 记录
- `pull.txt` / `upgrade.txt`：镜像拉取与容器重建输出
- `post-upgrade-health.txt`：升级后版本、容器、digest、日志与错误扫描
- `api-404.txt`：未知 `/api/*` 返回 JSON 404 验证
- `session-release.txt`：SSE / 视频流期间 `pg_stat_activity` 采样
- `fix-a-empty-transcript.txt`：空转录跳过与告警清理验证
- `release-acceptance.txt` + `release/`：只读验收摘要、报告 JSON 与截图
- `release.json`：GitHub Release 元数据
- `logout.txt`：临时 token 注销与失效验证
- `mcp-upgrade.txt`：MCP 栈升级与验证
