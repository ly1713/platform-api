# v1.0.49 发布与 NAS 验收证据（2026-12-25）

## 背景

用户反馈素材库判类异常：640 条视频里 526 条显示「未判类」（82.2%），首页「已判类」只有 114/712（16%），但判类模型本身正常（已完成的视频理解全部 done，主备模型都成功，没有失败告警）。大量高热度视频也停在未判类，例如 content_id=494（点赞 2,448,353、热度 2,718,469）仍是 basic + understand_status=pending。

调查确认的根因：

1. **判类只由高级档视频理解产出**，basic 档只做转录 + 文字分析，不写 `auto_category`——这是原设计。
2. **真正的问题：预算满时被挡下的候选没有「后续运行」**。`process_gate.enqueue_process_jobs()` 在在途预算用尽时直接返回，候选不落任何待定档记录；注释写着「超出部分留待后续运行再定档」，但系统里只有下载完成（batch=1）、采集结束、同步结束三个事件入口，全部只处理「本次事件碰到的内容」，没有周期扫描 / 队列泵 / job 完成回调重新评估存量。测试里假设的「后续调用」在真实运行中不存在。
3. **实际运行数据吻合**：2026-12-13 一天下载完成 570 条视频，但当天 understand_video 只完成 24 条；426 条满足门槛（点赞 ≥ 100 且 点赞 + 2×评论 ≥ 1000）却从未入队；advanced 分布在第 1~9 热度十分位，第 10 十分位为 0——选中与否取决于「下载完成时预算是否恰好有空位」，不是热度排序。批量路径还叠加 `process_top_pct=0.2`（570 → 约 114）再被 `budget=20` 截到 20 条。
4. **附带问题一**：存量因 `left_empty` 跳过理解的步骤不会随模型配置恢复自动重跑（13 条 basic skipped 中 10 条是 left_empty）。
5. **附带问题二**：首页「已判类」分母按 `ContentItem` 统计 `auto_category`，把 72 条没有 media_asset 的抖音图文也算进去，导致 KPI 分母 712 与素材库 640 不一致。

用户要求：从根源解决判类问题、确保用户可正常使用、保持项目统一架构、方便后续迭代、不要重复堆叠零散逻辑。

## 修改内容

提交 `acb25dc` `fix(process): 周期回扫存量未判类视频并统一首页判类口径`，改动 6 个文件（+358 / -52），不复制门控规则，全部复用既有 `process_gate` / `understand_dispatch` / `workflow_engine`：

- **`app/services/process_gate.py`**
  - 批量取素材与指标：`_ready_assets`（固定 1 条 SQL）替代逐条查询，`select_targets` 一次批量取最新快照，避免存量回扫 N+1。
  - 统一在途预算 `_inflight_assets`：队列里 queued/running 的 `understand_video` job 集合 ∪ 工作流 active `understand_video` 步骤（waiting_prerequisite / ready / queued / running / external）集合。
  - `enqueue_process_jobs` 预算扣减只认工作流真正接住的素材（`active_understand_reservations`），不再只看 `created_steps`；恢复已有 skipped 步骤时不会漏记预算，也不会把被闸门 skip 的算进来白占额度。
  - 新增 `_backlog_contents`（固定 1 条 SQL + `load_only`）：视频、素材已下载且未删除、未 advanced、未判类、排序/指标快照存在；排除 `transcribe_status=error` / `understand_status=error`，保留 `skipped`（含 left_empty）以便配置恢复后自动续上。
  - 新增 `replenish_process_jobs`：存量回扫入口。预算 ≤ 0 或在途已满直接返回 0；`decide_configuration(db).kind == SKIP` 时直接返回 0（执行器关闭 / 留空 / 缺模型 / 模型不可用不空转）；否则把存量候选交给同一个 `enqueue_process_jobs`，沿用同一份 `select_tier`、同一套预算和工作流登记。
- **`app/services/understand_dispatch.py`**
  - 从 `decide(db, asset_id)` 拆出与素材无关的 `decide_configuration(db)`，供回扫先做一次总闸判定；优先级与行为不变（off → external → 缺模型 → run），`decide` 继续在原位置给单素材打 debug 日志。
- **`app/workers/runner.py`**
  - `_janitor` 在心跳 commit 之后、purge 日志之前调用 `replenish_process_jobs(db)`；成功入队写 info 日志，异常 `logger.exception` + `db.rollback()`，不影响本轮其他回收。这样预算一空出来，最多约 2 分钟（janitor 周期 120s）就会继续从存量按热度定档入队。
- **`app/api/analytics.py`**
  - `dashboard_summary` 的 `categorized_rows` 与 `category_rows` 改为 join 存活 `MediaAsset`、count `MediaAsset.id`（`deleted_at IS NULL`），与素材库 `list_assets` 的口径一致，排除图文与无素材内容。
- **`tests/test_process_gate.py`（+4 条）**
  - `test_replenish_process_jobs_drains_backlog_after_budget_frees`：预算 1 时先挑最热；预算满再调 0；工作流完成后额度释放，无需新事件自动接上下一条。
  - `test_replenish_process_jobs_skips_without_understanding_config`：没配模型时回扫返回 0，不建 run/step/job。
  - `test_replenish_process_jobs_recovers_left_empty_skipped_step`：因 left_empty 跳过的理解步骤在模型配置恢复后由回扫自动重开并真正入队。
  - `test_replenish_process_jobs_does_not_auto_retry_failed_assets`：transcribe/understand 已 error 的素材不被周期回扫自动重跑，健康存量正常入队。
- **`tests/test_dashboard_and_media.py`（+1 条）**
  - `test_dashboard_category_kpi_matches_asset_library`：首页分类分布只统计有存活素材的内容，与素材库总数一致。

## 本地验证

- 定向测试（`local-focused-tests.txt`）：`.venv/bin/python -m pytest tests/test_process_gate.py tests/test_dashboard_and_media.py -q --disable-warnings` → **33 passed, 482 warnings in 4.05s**，`EXIT:0`
- 全量测试（`local-full-tests.txt`）：`.venv/bin/python -m pytest tests/ -q --disable-warnings` → **2609 passed, 2 skipped, 102301 warnings in 429.37s (0:07:09)**，`EXIT:0`
- API 类型检查（`local-api-types-check.txt`）：`.venv/bin/python scripts/generate_api_types.py --check` → `API types are up to date`，`EXIT:0`
- 本地 dev 真实 HTTP 验收（`local-api-check.txt`，21:15:24Z）：提交后重启 `platform-api-dev.service`，`/api/system/version` 为 `0.1.0-dev+acb25dc` / `git_commit=acb25dc` / `db_revision=0051` / `db_in_sync=true`；`/api/dashboard/summary` `assets_total=80`、`categories_sum=80`、`/api/assets?limit=1` 的 `X-Total-Count=80` 三者一致（`KPI_DENOMINATOR_MATCHES_ASSET_LIBRARY=true`）；临时管理员会话 `logout` 200，之后旧 token 访问返回 401（已吊销）。
- 临时本地 PostgreSQL 真实库验收（`local-pg-acceptance.txt`，21:08:35Z）：独立临时库 `platform_accept_v1049` 执行真实 `alembic upgrade head`（0051），调用回扫只选中 1 条健康候选、生成 1 个 transcribe 作业，被标记 error 的素材未入队，`PG_REPLENISH_OK`、`accept_rc=0`，随后 `DROP DATABASE` 清理。
- `gate.py`：platform-api 不在该工具登记项目内（N/A，同 v1.0.47 / v1.0.48）。

## 发布

- 版本：`v1.0.49`（按规则取最高已发布 `v1.0.48` 的 patch + 1；未由用户指定版本号）
- platform-api `main` 提交：`acb25dc73d9faa29f4fb1bcf1f6597dbc8430756`（父提交 `6cb02e542c02cec29a906173846e74b1d6788ffe`，`commit.txt`）
- CI run `51849107175`（`ci-run.json`）：`test` 21:15:47Z → 21:20:52Z success；`build` 21:20:58Z → 21:29:38Z success，其中包含「镜像内真实转录 smoke」成功。
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.49（published 2026-12-25T21:29:16Z，`release.json`）
- 镜像 digest（`image-manifests.txt`；NAS 拉取后的 RepoDigests 见 `pull-digests.txt`，与发布 index digest 一致）：
  - `ghcr.io/ly1713/platform-api:v1.0.49` → index `sha256:46dd909f4545731fa1c3dd58937d64866ab1472bd646e545b9809a8d0067df84`（amd64 `sha256:c67efea52bdb8555dc2db178ea171603f81b7f32dfc340c1e88da152e15337b0`，arm64 `sha256:a4942b8a29cd565027612e6ac3854857a02255a5e93da7d4a3f656d003871c1c`）
  - `ghcr.io/ly1713/platform-api-updater:v1.0.49` → index `sha256:07615201f4688bd563d29b0d3e72644c5c0ac085005f57756c16b8c7640c5bea`（amd64 `sha256:506b689b610052da8b855f2df392b4ec26619baa87ac3bebca270f2cfe52617f`，arm64 `sha256:2c5ec91602626ecce4629a1f153bb9402e047f6dfc948934ffa1058f3198e935`）

## NAS 升级

- 升级前基线（`nas-pre-upgrade.txt`，21:11:20Z）：主栈与 MCP 均 `v1.0.48`（commit `a459687…`，build_time `2026-12-24T18:59:40Z`），`db_revision=0051`、`db_in_sync=true`；素材 `assets_total=11181`，内容表判类 `t=75 / f=11106`；process_tier × understand_status：空档 pending 10334、basic pending 445、basic skipped 297、advanced done 48、空档 skipped 30、advanced skipped 27；understand_video job_queue `dismissed 417 / done 80 / error 17`；understand_video pipeline_step `skipped left_empty 5416`、`error 315`、`waiting_prerequisite 224`、`done 91`、`skipped executor_off 6`；设置 `process_budget=20 / min_heat=1000 / min_likes_floor=100 / top_pct=0.2 / understand_executor=internal`；`model_assignment.video_understanding` `left_empty=t`（primary/fallback NULL）。
- 升级前 API 基线（`nas-api-before.txt`，21:11:34Z）：dashboard `assets_total=11181`、`categories_sum=11348`（旧口径把无素材内容也算进分类分母）、未判 11273；`/api/assets?limit=1` 的 `X-Total-Count=11181`；临时会话已 logout 且旧 token 返回 401。
- `.env` 备份（`env-backup.txt`，21:15:53Z）：主栈 `/vol1/1000/docker/platform-api/src/.env.bak-v1.0.49-20261225T211552Z`（mode 755，1478B，sha256 `9bae5344…`，与备份前一致）；MCP `/vol1/1000/docker/platform-api-mcp/.env.bak-v1.0.49-20261225T211552Z`（mode 700，204B，sha256 `4d6e5be8…`）。备份内容未输出到证据。
- 预升级备份（`backup.txt`、`backup-verify.txt`）：updater `_do_backup("v1.0.48")` 生成 `/backups/backup-v1.0.48-20261225T211559Z.tar.gz`（2,137,173,994B），宿主 `sha256sum -c` 结果 `OK`，`BACKUP_EXIT:0`。
- `.env` pin（`pin.txt`，21:30:20Z）：主栈 `PLATFORM_VERSION=v1.0.49`、`PLATFORM_UPDATER_VERSION=v1.0.49`（保留 `PLATFORM_TRANSCRIBE_EXECUTOR=external`）；MCP `PLATFORM_VERSION=v1.0.49`；权限与大小保持不变（755/1478B、700/204B）。
- 拉取与主栈重建：`pull.txt` `PULL_EXIT:0`；`pull-digests.txt` 与发布 index digest 一致；`upgrade.txt` `UPGRADE_EXIT:0`（api/worker/updater Recreated，db 保持运行）。
- MCP 独立栈（`mcp-upgrade.txt`）：pull + up 成功，`MCP_UPGRADE_EXIT:0`。
- 升级后健康（`post-upgrade-health.txt`，21:32:47Z；`post-upgrade-health-final.txt`，21:35:41Z）：`/api/system/version` = `v1.0.49` / `acb25dc73…` / build_time `2026-12-25T21:15:06Z` / `version_source=release_image` / `db_revision=0051` / `db_head=0051` / `db_in_sync=true`；主栈与 MCP 容器均 `v1.0.49` 且 healthy；MCP 9101 `/api/system/version` 同为 `v1.0.49`；`alembic_version=0051`；api/worker/updater/mcp 日志 `ERROR|Traceback` 均 0 行；worker 启动日志「转录执行方式：external（worker 不领取 transcribe，由本机 GPU agent 认领）」；worker 心跳由 21:32:28 更新到 21:34:29，说明 janitor 第二轮已执行且回扫无异常。
- 升级后业务数据（`nas-post-check.txt`，21:32:53Z）：`assets_total=11181` 不变；内容表判类 `f=11273 / t=75`；process_tier × understand_status、understand_video job_queue（`dismissed 417 / done 80 / error 17`）、pipeline_step 分布、设置与模型分配均与升级前一致（`video_understanding` 仍 `left_empty=t`，因此回扫按设计空转，未新建任何 understand_video 任务、未报错）；按回扫同条件统计的存量候选为 **2118** 条。

## 真机验收

1. **真实 HTTP 接口验收**（`nas-api-after.txt`，21:33:04Z）
   - `/api/dashboard/summary`：`assets_total=11181`、`categories_sum=11181`（已判类 75 + 未判类 11106，和素材库总数一致，`KPI_DENOMINATOR_MATCHES_ASSET_LIBRARY=true`）；`/api/assets?limit=1` 的 `X-Total-Count=11181`；平台统计 douyin total 11299 / categorized 75、bilibili total 49 / categorized 0。
   - 临时管理员会话调用 `POST /api/auth/logout` 返回 200，之后旧 token 访问 `/api/dashboard/summary` 返回 401（已吊销，证据未记录 token）。
2. **真实浏览器只读回归**（`nas-ui-acceptance.txt`、`report.json`、17 张截图）
   - 检查 **40/41 通过**（`console_errors=0`、`known_avatar_errors=0`、`page_errors=0`、`api_5xx=0`，17 张 screenshot）。
   - 唯一失败项：`页面 assets@390 渲染且无横向溢出`，`scrollWidth=401 > innerWidth=390`（桌面 1440 与其余 390 页面均通过，包括总览页 390）。
   - 总览页真实截图（`1440-overview.png`）可见：`已分类 75 · 未判 11,106`、`共 11,181 条`，与素材库和 `/api/assets` 的总数一致。
   - 溢出定位（`nas-ui-overflow-debug.txt`）：390px 下 `article.asset` 卡片 `left=42, right=401, width=359`，导致 `body scrollWidth=401`；同一素材库页面在本地开发环境 390px 下 `scrollWidth=390`、无溢出卡片（`local-assets390-overflow.txt`）。本次发布未改任何前端文件（v1.0.49 与 v1.0.48 使用相同前端构建），也未改 `/api/assets` 接口，因此判断为与数据/样式相关的存量响应式问题，未纳入本次后端修复；未在升级前对 NAS 跑同一浏览器检查，故「存量」是基于差异的推断而非升级前实测。
3. **本机验证补充**：见上面「本地验证」；`gate.py` 不适用（platform-api 不在登记项目内）。

## 未验证 / 遗留

- **NAS 上判类暂不会自动恢复，因为视频理解槽位仍留空**：升级后 `model_assignment.video_understanding` 仍是 `left_empty=true`（primary/fallback 均为 NULL），回扫总闸 `decide_configuration` 返回 `SKIP(left_empty)`，按设计不重开 skipped 步骤、不入队，也不产生报错日志。库里有 2118 条符合回扫筛选的存量候选；用户需要到「模型接入」为「视频理解」分配可用模型后，回扫才会自动开始消耗存量（每 120 秒最多按预算续入一批）。本次未修改生产模型配置，也未触发任何付费模型调用。
- 回扫仍遵循既有门控：`process_top_pct=0.2`、热度门槛 `min_heat=1000`、`min_likes_floor=100` 与在途预算 `process_budget=20`；低于门槛的 basic 视频按原设计仍不自动判类。已 `error` 的转录/理解不会被周期回扫自动重试（需人工重试），避免模型故障时重复失败计费。
- NAS 素材库页 390px 横向溢出（见上，网页只读回归 40/41）未修；属前端响应式样式/数据相关存量问题，本版未改前端。
- 没有在 NAS 上实际触发「视频理解模型配置恢复 → 自动判类」全链路（需用户先配置模型；本次仅用本地测试与临时 PG 库验证回扫与 left_empty 恢复路径）。

## 现场清理与安全

- 所有临时管理员会话均已注销并验证旧 token 返回 401：本机 dev 两轮检查、NAS API 检查、两次 NAS 浏览器验收与溢出定位检查（对应证据文件均记录了 logout/401）。
- 临时本地 PostgreSQL 验收库 `platform_accept_v1049` 已 `DROP DATABASE`（`local-pg-acceptance.txt`），无残留；本机临时截图 `/tmp/390-assets-top.png`、`/tmp/overview-kpi.png` 已删除。
- 证据目录未保存任何 token、Cookie、`.env` 明文或密钥（已扫描无 token-like 字符串）；`.env` 备份与预升级备份只保留在 NAS 上用于回滚：主栈/MCP `.env.bak-v1.0.49-20261225T211552Z`、`backup-v1.0.48-20261225T211559Z.tar.gz` 及 `.sha256`。
- 未改动 NAS 上的 `model_assignment`、`system_setting` 等业务配置；仅按发布流程更新版本 pin 与容器镜像。

## 文件索引

- `README.md`：本文件
- `commit.txt`：发布 tag / commit / CI run 记录
- `ci-run.json`、`release.json`、`image-manifests.txt`：CI、GitHub Release 与多架构镜像清单
- `local-focused-tests.txt`、`local-full-tests.txt`、`local-api-types-check.txt`：本地定向/全量测试与 API 类型检查
- `local-api-check.txt`、`local-pg-acceptance.txt`：本地真实 HTTP 验收与临时 PG 真实库验收
- `local-assets390-overflow.txt`、`nas-ui-overflow-debug.txt`：390px 素材库溢出对照定位
- `nas-pre-upgrade.txt`、`nas-api-before.txt`：NAS 升级前基线与 API 基线
- `env-backup.txt`、`backup.txt`、`backup-verify.txt`、`pin.txt`：NAS 环境备份、预升级备份与版本 pin
- `pull.txt`、`pull-digests.txt`、`upgrade.txt`、`mcp-upgrade.txt`：NAS 镜像拉取与主栈/MCP 升级记录
- `post-upgrade-health.txt`、`post-upgrade-health-final.txt`、`nas-post-check.txt`、`nas-api-after.txt`：升级后健康、数据与真实 HTTP 验收
- `nas-ui-acceptance.txt`、`report.json`、`1440-*.png`、`390-*.png`：真实浏览器只读回归与截图
- `ci-watch.txt`：后台 CI 观察日志（辅助记录）
