# v1.0.46 发布与 NAS 真机验收证据（2026-12-23）

## 背景

v1.0.45 发布后在 NAS 生产实例出现 **heavy 车道卡死事故**，同时对 P0–P2 改动做了一轮代码审查，发现 15 条问题。本版本修复事故根因与审查发现（13 号「重复解码」决定不修、后置），并发布到 NAS 真机验证。

### 事故：heavy 车道被一条 transcribe 占死约 16 小时

**事实**（`pre-upgrade.txt`、`transcribe-acceptance.txt`）：

- v1.0.45 主栈 worker 默认 heavy 车道 1 槽（`transcribe / understand_video / creator_distill_video`）。
- job **#8221**（`transcribe`，payload `{"asset_id": 10455, "run_id": 5504, "step": "transcribe"}`）2026-12-23 02:06:02 UTC 开始，`locked_at=02:06:02`，heartbeat 一直到 18:26:53 仍在刷新（`running`）。升级前队列：`transcribe` 20 queued + 1 running（含 #8221）、`understand_video` 10 queued。
- worker 日志：02:06:03 加载 whisper 模型 `medium`（device=cpu compute=int8）→ 02:06:07 请求 HuggingFace `xet-read-token`（`08e178d4…`）后再无任何日志；`.incomplete` 停在 469,074,285 字节。
- v1.0.45 升级（重建 worker 容器）丢失了此前容器内的 HF 模型缓存，首次转写需要重新下载 `Systran/faster-whisper-medium`。

**推断 / 根因**：

- 事故直接原因是 **HF xet 下载路径挂起**，且 `faster_whisper` 的下载调用没有超时/取消 + 模型加载是同步阻塞，一条任务即可占满默认 1 槽 heavy 车道且不释放，后续所有长任务（含理解/转录/工艺视频）积压。
- worker 启动时的 `_startup_reconcile` 会 `reset_stale_running(..., older_than_minutes=30, reclaim_all=True)`，因此 v1.0.46 worker 一启动就自动回收了 #8221（「启动回收卡死任务 1 个」），没有再手工改队列。

### 修复内容（提交 `f080b79` + `8599af4`）

- **转录模型加载（`app/modules/transcription.py`、`app/config.py`）**
  - 模型缓存默认落到持久卷 `{data_dir}/whisper-models`（`PLATFORM_WHISPER_MODEL_DIR` 可覆盖；容器内 `/data/whisper-models`），重建 worker 容器不再丢缓存。
  - 已有 HF 快照（`models--<owner>--<name>/snapshots/*/model.bin`）直接本地加载、不走网络；模型名 → HF 仓库映射先读 `faster_whisper.utils._MODELS`，**失败时用内置 `_BUILTIN_MODEL_REPOS` 回退**（CI 未安装 transcribe extra 时也能命中本地缓存），再支持直接传 `owner/name` 或目录路径。
  - 导入时 `os.environ.setdefault` 关闭 HF xet（`HF_HUB_DISABLE_XET=1`）并设下载/元数据超时（30s）。
  - 模型加载（含下载）放在后台 daemon 线程，主线程按 `PLATFORM_WHISPER_LOAD_TIMEOUT_SECONDS`（默认 600s）`join` 超时快速失败；超时写明确报错并进入冷却，冷却期内后续任务直接复用同一条失败原因快速失败，不再无限占槽。
  - 报错文案给出缓存目录和预置模型目录的指引。
- **镜头取证健壮性（`app/modules/video_forensics.py`，`FORENSICS_VERSION=forensics-v2`）**
  - 缺帧镜头的 `transition_in` 不再硬写 `cut`（保持 `null`）；`assign_frames_to_shots` 不再借邻镜帧兜底；总超时预算跨步骤共享（`COLLECT_TIMEOUT_SECONDS`），CPU 密集 numpy 工作放线程池并受 `wait_for` 约束，超时写 `errors` 并降级。
  - ffmpeg 退出码非 0 但有部分输出时写 `errors` 警告而不是丢掉结果；去掉采样帧率下限（极慢/极快素材不再被强制截断/拉高），读帧按 `MAX_SAMPLE_FRAMES` 截断；`ffprobe` format 缺时长时用流时长兜底。
  - 节奏：`rhythm_detected=False` 时 `bpm` 置空（`tempo_estimate` 保留估计值），`rhythm_detected / analysis_seconds / tempo_estimate` 贯通取证 → 工艺测量 → 提示词；提示词在未检测到节拍时明确说「不要引用 BPM 或落拍比」，节拍分析只覆盖前 N 秒时提示「仅分析前 N 秒音频（其余部分未纳入）」；`cut_on_beat_ratio` 只统计已分析音频段内切点。
  - 容器元数据自由文本（`encoder/aigc_label/software` 等）清洗控制字符/换行并截断，避免提示词注入与排版破坏。
- **工艺测量（`app/modules/video_craft_measure.py`，`MEASUREMENTS_VERSION=measure-v3`）**：合并节拍结果时真实失败原因（如「无音轨」）不被取证占位 reason 覆盖；`bpm/tempo_estimate/rhythm_detected/analysis_seconds` 同步。
- **提示词块（`app/core/video_craft_contract.py`）**：节拍未检测时输出原因并禁止引用 BPM/落拍比；`encoder/aigc_label` 经 `_one_line(..., limit=120)` 清洗。
- **拆解契约与导出（`app/core/breakdown_contract.py`、`app/services/breakdown_doc.py`）**
  - `shot_plan` 负数 `start/end` 丢弃并写 `rejected`；`start >= end` 丢弃两者并写 `rejected`；超出 `MAX_SHOT_PLAN` 截断并写 `rejected`；未知字段最多保留 8 个、字符串截 300、嵌套结构丢弃。
  - `rejected` 从 `normalize_sections` / `normalize_report` 透传。
  - Markdown 表格所有单元格转义 `|` 与换行（`_md_cell`），避免破坏表格。
- **评论门控（`app/services/comment_gate.py`）**：`like` / `comment` 为 `NULL` 时按 0 处理。生产 `content_metric_snapshot` 64220 行中 **935 行 `like` 为 NULL**（`forensics-acceptance.txt` 末段），此前 `sync` 入队会抛 `TypeError`（v1.0.45 证据里已有 2 行 worker 报错）；v1.0.46 升级后 worker 错误日志 0 行。
- **测试**：修改/新增测试（含新文件 `tests/test_transcription_model_cache.py` 8 条），覆盖上述各点。

## 本地验证

- **定向测试**（`local-targeted-tests.txt`）：
  ```
  .venv/bin/python -m pytest tests/test_video_forensics.py tests/test_video_craft_measure.py tests/test_video_craft_service.py tests/test_breakdown*.py tests/test_understand*.py tests/test_understanding*.py tests/test_agent_breakdown_api.py tests/test_agent_understanding.py tests/test_comment_gate.py tests/test_transcription_decode.py tests/test_transcription_model_cache.py tests/test_transcription_no_speech.py -q
  ```
  结果：**468 passed, 3942 warnings in 39.45s**（修复 `f080b79` 之后执行；`8599af4` 之后单独跑转录定向测试 8 passed，随后 CI 全量通过）。
- **本地全量**（修复 `f080b79` 后、`8599af4` 前）：`.venv/bin/python -m pytest tests/ -q` → **2571 passed, 2 skipped, 100670 warnings in 421.60s**。
- **`gate.py`**：platform-api 不在该工具的登记项目内（N/A，同 v1.0.45）。
- **Mac 兼容核对**：改动全是纯 Python（无新依赖、无平台相关代码、Dockerfile/前端未改）；发布镜像为多架构 index（linux/amd64 + linux/arm64，见 `image-manifests.txt`），arm64 构建随 CI 成功；桌面端绿色包脚本不受影响。

## 发布

- 版本：`v1.0.46`（最高已发布 `v1.0.45` patch + 1）
- platform-api `main` 提交：`8599af42b90c450e0ae2859bab630fef73efddae`（含前一条 `f080b79`）
- **标签重打说明**：第一次打 `v1.0.46` 在 `f080b79` 上，CI run `51406516139` 的 `test` job 失败（2 failed, 2569 passed, 2 skipped：`test_resolve_local_model_path` / `test_load_model_prefers_local_snapshot`）——原因是 CI 没装 `faster_whisper` extra，`_MODELS` 导入失败导致缓存解析不到；`build` job 被跳过，**没有产出镜像、也没有创建 GitHub Release**。修复（内置映射回退 `8599af4`）后删除远端/本地 `v1.0.46` 标签并在修复提交上重打；最终 CI run `51407954366` success（`test` 18:33:25 → 18:39:06，`build` 18:39:13 → 18:50:09）。
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.46（published 2026-12-23T18:49:36Z，`release.json`）
- 镜像 digest（多架构 index；`image-manifests.txt`、NAS `docker image inspect` 核对一致）：
  - `ghcr.io/ly1713/platform-api:v1.0.46` → index `sha256:65c3e90cb96c83aed51b2202640311f7f5c614f1db407c60b95fec297ad7816b`（amd64 `sha256:ee81db2e0957054e3727536c1f58569f9e32cd7ceb868949b79f66742b4cd6a2`，arm64 `sha256:c9eaa450aebdd7638d41f97c8687b141090b10610dd5519be76c9ee09c33ff96`）
  - `ghcr.io/ly1713/platform-api-updater:v1.0.46` → index `sha256:5f6d0ceccdc7bee4a2d9373a60acac51e5975965718510788f6100b498d06038`（amd64 `sha256:95b56c48ac5030974170257081205f0932b74ee81f17fef03a710169f9e6ece7`，arm64 `sha256:81b82bbf594002b54de14838d8b6acfff67855d687efc35404fc5262bc63589f`）

## NAS 升级（手动）

- 升级前：主栈 `v1.0.45`（commit `9e611291…`，DB `0051`，`db_in_sync=true`），MCP 栈 `v1.0.45`；主栈/MCP `.env` 的 `PLATFORM_VERSION` 均为 `v1.0.45`（`pre-upgrade.txt`、`env-backup.txt`）
- `.env` 备份（主栈 755 + MCP 700，权限保留）：`.env.bak-v1.0.46-20261223T182709Z`（`env-backup.txt`）
- **模型预置（持久卷）**：把本机已有的 `~/.cache/huggingface/hub/models--Systran--faster-whisper-medium`（1.5G）rsync 到 `/vol1/docker/volumes/platform-api_platform-data/_data/whisper-models/models--Systran--faster-whisper-medium`，容器内验证 `/data/whisper-models/.../snapshots/08e178d4…/model.bin` = 1,527,906,378 字节（`pre-upgrade.txt` 末段）。这是 v1.0.46 默认缓存路径，后续重建 worker 容器可直接复用。
- 预升级备份（updater `_do_backup("v1.0.45")`，18:33:28 → 18:37:54）：`/backups/backup-v1.0.45-20261223T183337Z.tar.gz`（`backup.txt`）
  - 2,078,864,394 字节；sha256 `16d7aa6f293e655e963bd345ef8e7e371fa5f571f89a7de5c42a59b28f949ef2`，`sha256sum -c` OK
  - 成员 `manifest.json / db.dump / data.tar.gz`；manifest `version=v1.0.45`，`db.dump` `9922b31b…`、`data.tar.gz` `6fc6c9ac…`
  - 宿主路径：`/vol1/docker/volumes/platform-api_platform-backups/_data/backup-v1.0.45-20261223T183337Z.tar.gz`
- `.env` pin（18:50:37Z）：主栈 `PLATFORM_VERSION=v1.0.46`、`PLATFORM_UPDATER_VERSION=v1.0.46`；MCP `PLATFORM_VERSION=v1.0.46`（`pin.txt`，MCP `.env` 权限仍 700）
- 拉取与重建（`pull.txt`、`upgrade.txt`）：`docker compose --profile updater pull` 18:50:43 → 18:52:44 rc=0（二次校验 pull rc=0）→ `up -d` 18:52:54 → 18:53:30 rc=0（api/worker/updater Recreated，db 不动）
- 升级后版本（`/api/system/version`）：`v1.0.46` / commit `8599af42…` / build_time `2026-12-23T18:33:07Z` / `db_revision=0051` / `db_head=0051` / `db_in_sync=true`（`post-upgrade-health.txt`）
- MCP 独立栈（`mcp-upgrade.txt`、`mcp-health.txt`）：18:54:01 → 18:54:18 rc=0，容器 healthy，宿主回环 9101 版本 `v1.0.46 / 8599af42…`，未鉴权 `/mcp` → 401，日志错误 0 行
- 升级后健康（`post-upgrade-health.txt`，18:55:02Z）：api/worker/updater 日志 `ERROR|Traceback` 均 0 行；`alembic_version=0051`；`pg idle in transaction = 1`（与 v1.0.45 验收时相同，见「未验证 / 遗留」）

## 真机触发验收（NAS，v1.0.46 生产实例）

### 1. 卡死任务自动回收 + 本地缓存加载（`transcribe-acceptance.txt`）

- worker 启动日志：18:53:41 `车道：长任务 1 槽…` → 18:53:43 **「启动回收卡死任务 1 个」** → 18:53:43 处理任务 **#8221 transcribe（第 2 次）**（即事故任务）。
- 18:53:49 `加载 whisper 模型 medium（本地缓存 /data/whisper-models/models--Systran--faster-whisper-medium/snapshots/08e178d4…, device=cpu compute=int8）`——**不再联网下载**。
- 18:54:16 解码音频 12.307s → 18:54:24「素材 #10455 无人声（no_speech），转录步骤按内容事实跳过」→ job #8221 `done`（attempts=2），`media_asset 10455 transcribe_status=no_speech`，`transcript 7703`（en/medium/len 0）落库。
- 从开始处理到完成约 **42 秒**（18:53:43 → 18:54:25），对比事故前 16 小时无进展。
- 队列快照（18:56:39）：`transcribe queued 22`、`understand_video queued 8 running 1`。

### 2. forensics-v2 容器内真实素材实测（`forensics-acceptance.txt`）

在升级后的 worker 容器（`ghcr.io/ly1713/platform-api:v1.0.46`）内对挂载素材真实视频（12.307s）调用 `video_forensics.collect_forensics`：

- `version=forensics-v2`、`errors=[]`、`shots=3`、`transitions=[null,"cut","cut"]`
- `rhythm`：`bpm=104.17`、`tempo_estimate=104.17`、`cut_on_beat_ratio=0.0`、`key="A minor"`、`rhythm_detected=true`、`analysis_seconds=12.307`
- `provenance`：`encoder="Lavf58.76.100"`、`transcoded=true`（v2 清洗后的单行文本）
- `forensics_prompt_block` 输出含「仅分析前 12 秒音频（其余部分未纳入）」，镜头表 `0.0-4.6s | 入镜转场：未知` 不再对首/缺帧镜头虚构 `cut`。

### 3. 评论门控 NULL 数据背景（`forensics-acceptance.txt` 末段）

- 生产 `content_metric_snapshot`：`null_metrics|like_null=935|comment_null=0|total=64220`（`like` 有 935 行为 NULL，正是 `comment_gate.py` 修复所针对的数据）；升级后 worker 日志错误 0 行（含 18:55–18:56 完成的 `sync` 任务 #8499/#8500）。

### 4. 升级后后续观测（`post-acceptance-health.txt`、`transcribe-followup.txt`、`cleanup.txt`）

- 收尾健康（19:34:26Z）：主栈与 MCP 均 `v1.0.46 / 8599af42… / db_revision 0051 / db_in_sync=true`；api/worker/updater/mcp 容器健康（worker 无 healthcheck 运行中）；升级后日志 `ERROR|Traceback`：api 0、worker 0、updater 0、mcp 0；MCP 未鉴权 `/mcp` → 401；`alembic_version=0051`。
- **understand_video 10 条全部失败（EXEC-11）**：升级后队列里的 `understand_video`（#8231–#8241 共 10 条）逐条先做视频压缩预处理（实测每条 60–317s）再报「视频理解没有配置可用模型」错误，从 18:54:25 到 19:22:05 共占用 heavy 车道约 28 分钟。
- **后续 transcribe 连续成功 + 模型复用**（`transcribe-followup.txt`）：10 条 understand 结束后 worker 继续处理 transcribe：`#8321`（asset 10459，8:45 音频按窗口拆成 5:00 + 3:45.6 两段）19:22:05 → 19:33:20 done（约 11m15s），transcript 7704（zh / medium / 3103 字）；`#8327`（asset 10460，2:51 音频，VAD 过滤掉 2:36.0 只剩约 15s 语音）19:33:20 → 19:33:43 done（23s），transcript 7705（en / medium / 128 字）；`#8333`（asset 10461，4:27 音频）19:33:44 开始。这三次都没有「加载 whisper 模型」日志——worker 复用了 #8221 已加载到内存的 medium 模型，无重新下载。
- **队列观察**：收尾时 `transcribe queued 145 / running 1`、`download queued 458 / running 3`、`fetch_comments queued 36`、`sync queued 1`、`analyze queued 2`。transcribe 排队从 22 涨到 145 是期间持续同步/下载新素材入队（不是失败堆积）；heavy 车道 1 槽按序处理。
- **`pg idle in transaction = 3`**：3 个连接都来自 worker 容器（172.25.0.4），事务停在 `SELECT system_setting…` 后空闲（xact_age 58.9s / 9m31s / 8.8s），与 worker 长任务期间持有 DB 会话一致（v1.0.45 验收时观测 1 个同类）；属既有模式，本次未改。

## 未验证 / 遗留

- **视频理解模型未配置（既有问题 EXEC-11，未改用户配置）**：生产 `model_assignment.video_understanding` 仍为空（`left_empty=true`，`cleanup.txt` 确认未改动）。升级后 10 条 `understand_video`（#8231–#8241）逐条先做 60–317s 视频压缩后失败「视频理解没有配置可用模型」，空占 heavy 车道约 28 分钟并压在 transcribe 之前。因此本版本**未在 NAS 上跑通「真实 understand_video 全链路（含 LLM）」来验证 forensics-v2**；forensics-v2 只做了容器内真实素材直接调用验证 + 单测。配置如何填需用户决定；后续可考虑在预处理前先检查模型可用性以避免空耗。
- **transcribe 队列与吞吐**：截至 19:34:26Z `transcribe` 145 queued（持续同步新入队）且每秒 1 槽串行；连续 2 条已成功（#8321 8:45 音频约 11m15s、#8327 2:51 音频 VAD 后约 15s 语音 23s），无卡死，但 backlog 很大（`post-acceptance-health.txt`、`transcribe-followup.txt`）。8:45 音频 11m15s 是在同时有下载任务抢 CPU 的 NAS 上测得的，吞吐基线未做系统评测。
- **`pg idle in transaction = 3`**：均由 worker 容器持有，事务停在 `SELECT system_setting…` 后空闲（最长 9m31s；v1.0.45 验收时观测到 1 个同类），与长任务期间不释放 DB 会话一致；属既有现象，本次未修。
- **P2 工艺测量未在 NAS 重跑前后对比**：`measure-v3` 合并逻辑只有单测覆盖；未在 NAS 上重跑 creator-distill / `collect_measurements` 对比。
- **人工盲评未做**：P2 craft 前后对比与 AI 拆解人工评价未做。
- **前端 `shot_plan` 展示未做**（v1.0.45 遗留）。
- **审查发现 13 未修**：`collect_signals` 与 `collect_forensics` 重复解码，后置优化。
- **known-issues 账本（rc=1）**：后置。
- **xet 挂起未在真实网络复现验证**：本版本通过关闭 xet、本地缓存优先、后台线程 + 超时冷却三重防护解决；无网络时的实际 xet 行为未复现测试。
- 预置在持久卷的模型（1.5G）未做版本校验/更新流程，目前是手工同步。

## 现场清理与安全

- 未创建临时管理员 token，未做任何临时配置改动（`model_assignment`、`system_setting` 均未动）；所有接口检查为本机回环只读访问。
- `.env` 备份保留在 NAS（主栈/MCP），权限未变（主栈 755、MCP 700）。
- 本机临时文件 `/tmp/pull-v1046.txt` 已删除；本地复用模型缓存不改动。
- 预置到 NAS 持久卷的 whisper 模型缓存属于功能所需（默认缓存目录），保留。

## 文件索引

- `pre-upgrade.txt`：升级前版本/容器/`.env` pin/队列与卡死任务 #8221/worker 事故日志摘录/模型预置记录
- `env-backup.txt`：升级前主栈与 MCP `.env` 备份记录
- `backup.txt`：预升级备份文件、sha256 校验、成员与 manifest
- `pin.txt`：主栈与 MCP `.env` 版本 pin 写回与权限
- `pull.txt` / `upgrade.txt`：镜像拉取与主栈重建记录
- `post-upgrade-health.txt`：升级后版本/容器/日志错误扫描/迁移版本/idle-in-tx
- `mcp-upgrade.txt` / `mcp-health.txt`：MCP 独立栈升级与升级后健康
- `image-manifests.txt`：多架构镜像 manifest（index/amd64/arm64 digest）
- `release.json` / `ci-run.json`：GitHub Release 元数据与终版 Actions run `51407954366`（含 test/build job 结果）
- `local-targeted-tests.txt`：本机定向测试命令与结果（468 passed, 39.45s）
- `transcribe-acceptance.txt`：卡死任务回收、本地缓存加载、#8221 完成与队列快照
- `transcribe-followup.txt`：后续 #8321/#8327/#8333 连续 transcribe 日志、job/transcript 行、队列快照
- `forensics-acceptance.txt`：容器内真实素材 forensics-v2 输出、prompt block、NULL 指标统计
- `post-acceptance-health.txt`：验收收尾时容器/版本/MCP/日志扫描/idle-in-tx/队列状态
- `cleanup.txt`：现场清理、配置未变与模型缓存保留记录
