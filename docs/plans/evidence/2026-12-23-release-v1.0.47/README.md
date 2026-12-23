# v1.0.47 发布与 NAS 真机验收证据（2026-12-23）

## 背景

前序调查（NAS 生产实例 v1.0.46）发现：全量同步订阅（`only_new=false`）一次同步会把来源下 500 条全部入库并**一次性排进 498 个下载任务**（`sync_run` #4659：`fetched=500 added=498 queued=2`，订阅 3「水球泡」），下载通道按 2–10 秒间隔串行消化要几小时到一天，把队列灌爆。根因：

- 全量档 `fetch_limit = _FULL_FETCH_CEIL(500)`，且循环里每个 `is_new` 视频都直接 `_ensure_download`，没有总数上限；
- 末尾 `_backfill_downloads` 每轮固定再补最多 `_BACKFILL_BATCH = 200` 条（同样不受「每次同步数量」约束）。

对照抄袭对象抖小云（dysync.net）：每轮每订阅按 `BatchCount`（默认 18、上限 30）只排这么多条下载，剩下的下一轮继续补。

用户要求（原话）：「动手 直接复用现在的每次同步条数 注意用户安装的默认值尽量做的安全些 包括我们已安装的用户此次更新也要做到全覆盖」。

## 修改内容（提交 `4b52070`）

改动文件：`app/services/sync_service.py`、`tests/test_download_scope_full_vs_incremental.py`。

- **全量同步每轮下载总预算 = 一次随机「每次同步数量」**：`batch = pick_batch_size(get_sync_settings(db))`（复用现有 `sync_batch_min/sync_batch_max`，默认 10–18，`BATCH_CEIL=30`）。抓取范围仍顶到 `_FULL_FETCH_CEIL=500`（入库照常），但这一轮最多只排 `batch` 条下载任务。
- **新内容与历史补下载共用同一份额度**：循环里 `downloads_queued < download_budget` 才 `_ensure_download`；末尾 `_backfill_downloads(..., limit=max(0, download_budget - downloads_queued))`，剩余额度为 0 时不查库直接返回。
- **`_backfill_downloads` 接收本轮剩余额度**（删除固定 `_BACKFILL_BATCH=200`），查询 `.limit(limit)`；且把已处于 `queued/running` 下载任务的素材在 SQL 里直接排除（`MediaAsset.id notin pending_assets`，无素材行的仍保留），避免它们占满本轮额度、把真正该补的历史条目挤到下一轮。
- **增量档行为不变**：增量本来就是 `fetch_limit = min(batch, _SYNC_FETCH_LIMIT)`，不超过 batch。
- **已安装用户全覆盖（无需重新保存设置/重新开关订阅）**：设置是每轮同步时实时读取的——没保存过 `sync_*` 行（NAS 生产就是）走内置默认 10–18；老库里存过超上限值（如 batch 25/99）读取侧 `resolve_sync_settings_from_rows` 自动钳到 30；`min>max` 仍自动交换。
- **新增 4 条测试**：
  - `test_full_sync_caps_downloads_per_run_and_drains_over_rounds`（batch=2、5 条：首轮 added=5/jobs=2 → 第二轮 queued=2/jobs=2 → 第三轮 queued=1/jobs=1，total assets=5）
  - `test_new_items_and_backfill_share_one_batch_budget`（batch=3：2 条新内容 + 1 条补下载 = 总 3 个 job）
  - `test_full_sync_without_saved_settings_uses_safe_default_batch`（无设置、25 条 → jobs 在 10..18）
  - `test_stored_over_ceiling_batch_is_clamped_for_existing_installs`（老库 batch_min=25/batch_max=99 → jobs 25..30）

## 本地验证

- 定向测试（`local-tests.txt`）：`.venv/bin/python -m pytest tests/test_download_scope_full_vs_incremental.py tests/test_sync_settings.py tests/test_sync_settings_api.py -q` → **41 passed in 8.01s**
- 本地全量（`local-tests.txt`，提交前同一棵树）：`.venv/bin/python -m pytest tests/ -q` → **2576 passed, 2 skipped, 101318 warnings in 481.04s (0:08:01)**，`EXIT:0`
- `gate.py`：platform-api 不在该工具登记项目内（N/A，同 v1.0.45/v1.0.46）。

## 发布

- 版本：`v1.0.47`（最高已发布 `v1.0.46` patch + 1）
- platform-api `main` 提交：`4b5207091ed7c1a696b2c671a5f1f437082ed0da`
- CI run `51421637918`：`test` 19:41:30Z → 19:47:18Z success，`build` 19:47:25Z → 19:57:05Z success（`ci-run.json`）
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.47（published 2026-12-23T19:56:43Z，`release.json`）
- 镜像 digest（多架构 index；`image-manifests.txt`；NAS `docker image inspect` 核对 RepoDigests 一致，`pull.txt`）：
  - `ghcr.io/ly1713/platform-api:v1.0.47` → index `sha256:4f37e4981ca73637ff3ef58603a5c1152334b47b90c0a1758b92617a66190aa3`（amd64 `sha256:df575a53e40d3e81b24f0719086c7c51b2b7151002449af678e691fbeaedfea5`，arm64 `sha256:070c06b25fa6291de4ce0f60208a7875da8c376a865f01ae443759cee93cd2fc`）
  - `ghcr.io/ly1713/platform-api-updater:v1.0.47` → index `sha256:2839606cee9fcba03be9a021b614e0caef311719846a7f279684e3f0bd14a59c`（amd64 `sha256:727b4eac57bacf6a0cb456c5b6dbc4529246e1560f73954b31a4bdbb7ac0ce13`，arm64 `sha256:d4074fd3225112c0e747e8c6d92244c7db67322d8e2735c2b73bd54406eef5a6`）

## NAS 升级（手动）

- 升级前（`pre-upgrade.txt`，19:41:34Z）：主栈与 MCP 均 `v1.0.46`（commit `8599af42…`，DB `0051`，`db_in_sync=true`）；`.env` pin 均为 `v1.0.46`；`sync_*` system_setting 无行；唯一全量订阅 `3|水球泡|douyin|creator|only_new=f|auto_download=t|…`；下载队列 `done 1420 / error 1 / queued 426 / running 3`；sub 3 最新 `sync_run` `4659|success|fetched=500|added=498`；sub 201 有 62 条无素材视频（演练样本），sub 3 有 0 条无素材 / 426 pending。
- `.env` 备份（`env-backup.txt`，19:43:21Z，权限保留）：`.env.bak-v1.0.47-20261223T194321Z`（主栈 1439B 755、MCP 204B 700），备份时旧值均为 `v1.0.46`。
- 预升级备份（`backup.txt`，19:43:16Z → 19:49:29Z）：updater `_do_backup("v1.0.46")` → `/backups/backup-v1.0.46-20261223T194326Z.tar.gz`；宿主文件 2,085,523,694 字节，`sha256sum -c` OK rc=0；成员 `manifest.json / db.dump / data.tar.gz`，manifest `version=v1.0.46`，`db.dump` `95e9bca3…`、`data.tar.gz` `97fbaa62…`。
- `.env` pin（`pin.txt`，19:58:45Z）：主栈通过 updater 容器 `write_pinned_version('/compose/.env','v1.0.47', updater_version='v1.0.47')`，MCP 宿主 `sed`；权限未变（MCP 700、主栈 755）。
- 拉取（`pull.txt`）：拉起时 NAS 负载异常高（load average ~130–255，top 可见 root python PID 713759 约 360% CPU + 946 zombie，属 NAS 上其它进程，未处理），首次 ssh 会话 19:58:51Z → 20:03:30Z 因 "Timeout, server 192.168.2.4 not responding" 掉线（`first_pull_rc=255`）；随后的校验 pull 完成，输出 `platform-api Pulled` / `platform-updater Pulled`，`docker image inspect` 显示两个镜像 digest 与发布 index 一致（见上）。
- 主栈重建（`upgrade.txt`）：`docker compose --profile updater up -d` 20:12:05Z → 20:12:50Z `rc=0`（api/worker/updater Recreated，db 不动）。
- MCP 独立栈（`mcp-upgrade.txt`、`mcp-health.txt`）：20:12:53Z → 20:13:10Z `rc=0`；容器 healthy、镜像 `v1.0.47`，9101 `/api/system/version` = v1.0.47 / `4b52070`，未鉴权 `/mcp` → 401，日志错误 0 行。
- 升级后健康（`post-upgrade-health.txt`，20:13:18Z）：`/api/system/version` = `v1.0.47` / commit `4b520709…` / build_time `2026-12-23T19:41:06Z` / `version_source=release_image` / `db_revision=0051` / `db_head=0051` / `db_in_sync=true`；容器均 healthy（worker 无 healthcheck 运行中）；api/worker/updater 日志 `ERROR|Traceback` 均 0 行；`alembic_version=0051`；`pg idle in transaction=3`（既有现象）。

## 真机验收（NAS，v1.0.47 部署镜像内）

### 1. 容器内场景验收（`acceptance_container_budget.py` / `acceptance_container_budget.txt`）

在升级后的 API 容器（`ghcr.io/ly1713/platform-api:v1.0.47`）内、用**独立临时 SQLite**（绝不连生产库）跑 `run_subscription_sync`：

- 默认无保存设置、25 条新视频全量：`added=25`，`download_jobs=15`（在 10..18 内）→ ok
- 配置 `sync_batch_min=sync_batch_max=2`、5 条：首轮 `added=5, download_jobs=2`；第二轮（无新内容）`queued=2, download_jobs=2`；第三轮 `queued=1, download_jobs=1`；`assets_total=5` → ok
- 输出 `ALL_OK`，rc=0。

### 2. 生产库只读演练（`acceptance_prod_dryrun.py` / `acceptance_prod_dryrun.txt`）

在部署镜像内用容器默认生产库连接（单事务，结束 `db.rollback()`，不落库；脚本内 `_backfill_downloads` / `ensure_download` / `enqueue` 均 `commit=False`，`begin_nested` 只是 SAVEPOINT）：

- `resolved_sync_settings` = `{interval_min_minutes: 300, interval_max_minutes: 360, batch_min: 10, batch_max: 18, download_gap_min_seconds: 2.0, download_gap_max_seconds: 10.0}` —— 已安装实例无需保存设置即拿到安全默认；
- `pick_batch_size x1000`：`min=10 max=18`；
- 用生产订阅 201（真实有 62 条无素材视频）跑 `_backfill_downloads(..., limit=batch)`：`batch=18, queued=18, failed=0`；`jobs_before=1850 → jobs_mid=1868 → jobs_after_rollback=1850`；`assets_before=11116 → assets_mid=11134 → assets_after_rollback=11116`；
- 输出 `DRY_RUN_OK`，rc=0。证明真实生产数据下每轮只排 batch 条，且事务回滚后无残留。

### 3. 升级后运行观测（`post-acceptance-health.txt`，20:13:57Z）

- 主栈与 MCP 版本均 `v1.0.47 / 4b520709… / db_revision=0051 / db_in_sync=true`；容器均 healthy；api/worker/updater/mcp 日志 `ERROR|Traceback` 全部 0 行。
- worker 20:13:04 启动，20:13:06「启动回收卡死任务 4 个」（启动 reconcile，既有机制），随后继续处理下载任务 #8897/#8900/#8902/#8903、transcribe #8393（`加载 whisper 模型 medium（本地缓存 …）` → `Detected language 'zh'`，未重新下载）。
- 下载队列 `done 1482 / error 1 / queued 364 / running 3`（升级前 `1420 / 1 / 426 / 3`）：**升级前那次 498 条爆发留下的待下载在按 2–10 秒间隔继续消化，升级没有新增爆发**（本次未触发新同步）。
- `sync_*` system_setting 仍无行；`alembic_version=0051`；`pg idle in transaction=3`。

## 未验证 / 遗留

- **升级后未在 NAS 上真实触发一次全量同步**：触发同步属于生产写操作，本次未做（会在下次调度周期自然发生）。「全量同步按 batch 排下载」的行为证据来自部署镜像内容器场景 + 生产库真实数据只读回滚演练；**上线后第一个观察点**：订阅 3 下次全量 `sync_run` 的 `queued` + 本轮新内容下载任务数应 ≤ 18（实际每轮在 10–18），下载队列不再一轮增加几百。
- **HTTP 鉴权后的 `GET /api/system/sync-settings` 未用临时 token 验证**：为不在生产库创建临时 token，改在部署镜像内直接调用同一函数 `get_sync_settings` / `pick_batch_size` 验证默认值，结果同上。
- **升级前已灌入队列的 426+3 条下载仍在消化**（20:13:57Z 剩 `queued 364 / running 3`）：这是旧版本遗留的存量，不会被新代码加速/取消，按 2–10 秒间隔自然跑完。
- **`pg idle in transaction=3`**：与 v1.0.46 验收时相同（worker 持有，既有现象，本次未改）。
- **NAS 主机高负载**：升级拉取期间 load average 130–255（有其它 root python 进程与 946 个 zombie 进程，非本次变更、未处理），导致首次 ssh 拉取会话超时；镜像最终拉取/升级成功且 digest 核对一致。
- **前端未改**：本次无 UI 变更，不需要 `frontend-design` 技能。
- 增量档逻辑未改，行为与旧版一致（既有单测 `tests/test_download_scope_full_vs_incremental.py` 覆盖）。

## 现场清理与安全

- 未创建临时管理员 token，未改动任何 `system_setting` / `model_assignment` 配置；`sync_*` 行仍为空（`cleanup.txt`）。
- `.env` 备份保留在 NAS（主栈/MCP `.env.bak-v1.0.47-20261223T194321Z`，权限未变）；
- 预升级备份 `backup-v1.0.46-20261223T194326Z.tar.gz` 保留在 NAS 备份卷。
- 本机临时文件已删除（`/tmp/ci-v1047-watch.log`、`/tmp/v1047-backup.log`、`/tmp/ci-run-v1047.json`、`/tmp/release-v1047.json`、`/tmp/pytest-platform-api.log`）。
- 容器内验收脚本生成的临时目录 `/tmp/acc-sync-budget-*` 已删除（`cleanup.txt`）。
- 无 SSH 隧道/后台测试进程遗留。

## 文件索引

- `pre-upgrade.txt`：升级前容器/`.env` pin/版本接口/`sync_*` 行/全量订阅/下载队列/`sync_run`/演练样本
- `env-backup.txt`：升级前主栈与 MCP `.env` 备份记录
- `backup.txt`：预升级备份文件、sha256 校验、成员与 manifest
- `pin.txt`：主栈与 MCP `.env` 版本 pin 写回与权限
- `pull.txt`：镜像拉取记录（含首次 ssh 超时说明）与 digest 核对
- `upgrade.txt` / `mcp-upgrade.txt`：主栈与 MCP 独立栈重建记录
- `post-upgrade-health.txt` / `mcp-health.txt`：升级后版本/容器/日志错误扫描/迁移版本/idle-in-tx/MCP 健康
- `acceptance_container_budget.py` / `acceptance_container_budget.txt`：部署镜像内分轮下载场景验收（独立 SQLite）
- `acceptance_prod_dryrun.py` / `acceptance_prod_dryrun.txt`：生产库只读回滚演练（默认设置 + sub 201 真实数据 ≤ batch）
- `post-acceptance-health.txt`：升级后运行观测（worker 启动/下载消化/transcribe/队列/日志）
- `cleanup.txt`：现场清理、备份保留、配置未变记录
- `image-manifests.txt`：多架构镜像 manifest（index/amd64/arm64 digest）
- `release.json` / `ci-run.json`：GitHub Release 元数据与 Actions run `51421637918`
- `local-tests.txt`：本机定向测试（41 passed）与全量（2576 passed / 2 skipped）记录
