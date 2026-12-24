# v1.0.48 发布与 NAS 真机验收证据（2026-12-24）

## 背景

用户目标（原话）：「nas上的转录工作我觉得应该放在本机的gpu进行操作我们之前也是这么做的，nas自己去做对cpu的负载非常高你来做一下调整，把未完成的任务也全都接过来，有一点要额外注意的是gpu占用的问题我们的转录处于占用优先级的最底层如果其他服务需要使用gpu的话我们自动让出只在空闲的时候去工作」。

第一版实现（`dd25701`）完成后，用户追问配置入口：「你修改源码了吗这个功能只限制我们本地机器用户如果要用的话你有没有考虑到用户应该怎么去配置」，并在确认框中选择了「先补配置入口再发版」：补充设置页/入口（转录执行方式、外部执行器状态、待转录补录入队按钮）与接入说明，前端按 `frontend-design` 技能（兼容别名 `impeccable`）完成，同时写入跨平台配置文档；完成后再发版并跑本机验收。

## 修改内容

### `dd25701` feat(transcribe): 转录外移本机 GPU Agent，最低优先级空闲才占卡

改动 15 个文件（+2997 / -69），核心是外部转录执行器协议与本机 Agent：

- **外部执行器 API** `app/api/agent_transcribe.py`：`/api/agent/transcribe/status`、`claim`、`heartbeat`、`report`、`fail`、`release`、`enqueue-pending`；API Key scope 允许 `operate` / `admin`（`Action.AGENT_TRANSCRIBE`）。
- **租约与共享落库** `app/services/external_transcribe.py`、`app/services/transcribe_service.py`：任务 `payload["_claim"]` 记录认领信息，默认租约 300 秒，支持心跳续租；外部执行器回传转录结果后复用平台既有落库/收尾逻辑。
- **worker 执行方式切换** `app/workers/runner.py`、`app/workers/handlers.py`、`app/core/queue.py`：`external` 模式下 worker 不再领取 `transcribe` 任务；启动时回收卡死任务。
- **本机 GPU Agent** `scripts/gpu_transcribe_agent.py`：按可用显存选择 GPU；要求目标 GPU 无任何外来计算进程且空闲显存 ≥ `XSAI_GPU_MIN_FREE_MB`；转录期间每 `XSAI_FOREIGN_CHECK_SECONDS`（默认 2 秒）复查外来进程，出现外来 CUDA 进程即终止转录子进程、调用 `/release` 释放任务；收到 SIGTERM/SIGINT/SIGBREAK 同样终止子进程并释放任务；队列为空、GPU 不可用或平台 409 时退出，由外部调度器定时拉起。
- 新增 `tests/test_external_transcribe.py`（22 条测试）并更新 `web/src/api.generated.ts`。

### `a459687` feat(transcribe): 设置页切换外部 GPU 转录并提供跨平台 Agent 配置入口

改动 13 个文件（+1213 / -46）：

- **运行时设置优先于环境变量** `app/core/transcribe_settings.py`：`system_setting['transcribe_executor']` 优先于 `PLATFORM_TRANSCRIBE_EXECUTOR`；worker 每条车道每轮重读数据库，切换无需重启。
- **系统 API** `app/api/system.py`、`app/schemas.py`：`GET/PUT /api/system/transcribe-settings`、`GET /api/system/transcribe-agent/status`、`POST /api/system/transcribe-agent/enqueue-pending`。
- **设置页「GPU 转录」页签** `web/src/pages/Settings.vue`（按 frontend-design 技能）：转录执行方式单选（平台自己跑 / 外部 Agent 可认领）、外部执行器状态指标（队列中、运行中/外部与平台、待转录素材/可补录入队、转录中素材）、待转录补录入队按钮、接入说明；桌面与移动端验证。
- **跨平台 Agent 配置** `scripts/gpu_transcribe_agent.py`、`scripts/gpu-transcribe-agent.env.example`、`docs/gpu-transcribe-agent.md`：支持 Linux（systemd 用户服务 + timer）与 Windows（任务计划程序），macOS 不支持；支持 `XSAI_ENV_FILE`、`XSAI_PATH_MAP` 路径映射（平台容器路径 → 本机路径）、Windows 子进程/管道/信号差异处理。
- 新增 `tests/test_gpu_transcribe_agent.py` 与 `test_external_transcribe.py` 增补（合计 28 条相关测试）。

## 本地验证

- 定向测试（`local-config-verify.txt`）：`.venv/bin/python -m pytest tests/test_external_transcribe.py tests/test_gpu_transcribe_agent.py -q --disable-warnings` → **28 passed, 841 warnings in 4.62s**，`pytest_rc=0`
- API 类型检查（同上）：`scripts/generate_api_types.py --check` → up to date，`api_check_rc=0`
- Web 类型检查 / 构建（同上）：`npm run typecheck` rc=0；`npm run build` rc=0，built in 15.41s
- 本地全量（`local-full-tests.txt`）：`.venv/bin/python -m pytest tests/ -q --disable-warnings` → **2604 passed, 2 skipped, 102202 warnings in 556.33s**，`EXIT:0`
- 本地设置页 Playwright smoke（`local-ui-check.json`、截图 `local-settings-gpu-transcribe.png`、`local-settings-gpu-transcribe-mobile.png`）：桌面版全部区块存在、badge `平台内部转录`、`overflowX=false`；移动端 390px 指标两列、`overflowX=false`；`errors=[]`。
- `gate.py`：platform-api 不在该工具登记项目内（N/A，同 v1.0.47）。

## 发布

- 版本：`v1.0.48`（最高已发布 `v1.0.47` patch + 1）
- platform-api `main` 提交：`a459687fa257ad5b9113d966d7870d971d43be9c`（父提交 `dd25701`）
- CI run `51648660896`（`ci-run.json`）：`test` 19:00:01Z → 19:05:29Z success；`build` 19:05:37Z → 19:17:54Z success，其中包含「镜像内真实转录 smoke」步骤。
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.48（published 2026-12-24T19:17:32Z，`release.json`）
- 镜像 digest（`release.json` 记录的 index digest；架构 digest 见 `image-manifests.txt`）：
  - `ghcr.io/ly1713/platform-api:v1.0.48` → index `sha256:bf6e7a894a858e26941ec1daeea9ac7a7c06091d3fb7f2ed03590f31ad76c6d0`（amd64 `sha256:4e04668f30a19874813504b613007bb7655035496f498d49acd68d38e4746f9b`，arm64 `sha256:0faeaff285ce7be72fe0dc5a73d932c972983754c437eb42dfabc8087d5dbe62`）
  - `ghcr.io/ly1713/platform-api-updater:v1.0.48` → index `sha256:888038964ed62a9425ab93c1f408100c8b8cdfa0f8bdfb79f1110ec3c6c14272`（amd64 `sha256:b363e9fdf4ad1c3e7e5bf243e0caa80de813ba6f8daa285159a75df51014c705`，arm64 `sha256:3d6861b654fa5443c37f0ecda7d776c7af1e326a281fa006c251a896abf2ed0c`）

## NAS 升级

- 升级前（`pre-upgrade.txt`，18:33:23Z）：主栈与 MCP 均 `v1.0.47`（commit `4b52070…`），DB `0051`，`db_in_sync=true`；transcribe 队列 `dismissed 204 / done 728 / error 1 / queued 16 / running 1`；素材 `done 7820 / error 1 / no_speech 49 / pending 3279 / transcribing 1`。
- `.env` 备份（`env-backup.txt`，18:33:31Z）：主栈 `.env.bak-v1.0.48-20261224T183500Z`（1439B，755）、MCP 同名备份（204B，700），sha256 与备份前一致。
- Compose 透传（`compose-edit.txt`，18:35:02Z）：NAS 主栈 `docker-compose.yml` 原文件没有 env 透传，手工加入 `PLATFORM_BROWSE_ROOTS` 与 `PLATFORM_TRANSCRIBE_EXECUTOR`；备份 `docker-compose.yml.bak-v1.0.48-20261224T183800Z`（sha256 `f63afabd…`），改后 `docker compose config` 校验通过（`compose_config_ok`）。
- 预升级备份（`backup.txt`，18:33:37Z → 18:40:42Z）：updater 备份 `/backups/backup-v1.0.47-20261224T183346Z.tar.gz`，宿主 `sha256sum -c` 结果 `OK`，rc=0。
- `.env` pin（`pin.txt`，19:24:33Z）：主栈 `PLATFORM_VERSION=v1.0.48`、`PLATFORM_UPDATER_VERSION=v1.0.48`、新增 `PLATFORM_TRANSCRIBE_EXECUTOR=external`（1478B，755，备份 `.env.bak-v1.0.48-20261224T192433Z`）；MCP `PLATFORM_VERSION=v1.0.48`（204B，700，备份同名）。
- 拉取（`pull.txt`）：19:26:58Z 完成，NAS `docker image inspect` 的 RepoDigests 与发布 index digest 一致（`pull.txt` 行 2282-2283）。
- 主栈重建（`upgrade.txt`）：19:27:03Z → 19:27:59Z，`upgrade_rc=0`（api/worker/updater Recreated，db 不动）。
- MCP 独立栈（`mcp-upgrade.txt`）：19:28:03Z → 19:28:21Z，`mcp_upgrade_rc=0`。
- 升级后健康（`post-upgrade-health.txt`，19:28:26Z）：`/api/system/version` = `v1.0.48` / `a459687fa…` / build_time `2026-12-24T18:59:40Z` / `version_source=release_image` / `db_revision=0051` / `db_in_sync=true`；worker 日志「转录执行方式：external（worker 不领取 transcribe，由本机 GPU agent 认领）」；「启动回收卡死任务 1 个」；api/worker/updater/mcp 日志 `ERROR|Traceback` 均 0 行；`alembic_version=0051`；`pg active|1 idle|5`。
- MCP 首次 curl 时容器仍 `health: starting` 连接失败；稍后 `mcp-health.txt`（19:37:05Z）确认 9101 `/api/system/version` 返回 `v1.0.48`，MCP 容器 healthy，日志错误 0 行。
- 升级时队列变化：transcribe `done 728→735 / queued 16→12 / running 1→0`（升级前旧 worker 完成 7 个任务；启动回收 1 个卡死任务）；素材 `done 7820→7826 / no_speech 49→50 / pending 3279→3273 / transcribing 1` 不变（资产 10701 仍挂在 transcribing）。

## 真机验收（NAS 生产实例 + 本机 GPU Agent）

### 1. 设置页真实浏览器验收

- 真实 Playwright 打开 NAS 设置页（`nas-ui-check.json`，截图 `nas-settings-gpu-transcribe.png`）：标题、执行方式、状态、补录入队、接入说明全部存在；模式 badge `外部 Agent 可认领`；指标 `队列中 12`、`运行中 0（外部 0 · 平台 0）`、`待转录素材 3274（可补录入队 3262）`、`转录中素材 1`；`executorNote=true`；`overflowX=false`；`errors=[]`。
- 真实浏览器点击「补录入队」按钮（`nas-ui-enqueue.json`，截图 `nas-settings-gpu-transcribe-queued.png`）：点击前后指标不变（队列中 3274、运行中 0、待转录 3274（可补录 0）、转录中 1）；结果为「扫描 0 条，入队 0 条，跳过 0 条，剩余 0 条待补录。」；successToast「扫描 0 条，入队 0 条，剩余 0 条」；`errorToast=""`、`errors=[]`、`overflowX=false`。证明 UI 按钮真实工作且幂等。
- 设置保存按钮 mock 联调（`nas-ui-save-mock.json`）：为避免把生产切到 `internal` 让 NAS worker 抢走 3274 条队列，用 Playwright `page.route` 拦截 `PUT /api/system/transcribe-settings` 返回 mock 200；选中「平台自己跑」后保存按钮可用，捕获请求体 `{"executor":"internal"}`，toast「已保存，立即生效」，`errors=[]`；随后真实 `GET /api/system/transcribe-settings` 仍为 `{"executor":"external","source":"setting","env_default":"external"}`（生产未被修改）。**说明**：生产环境的外部模式保存是通过系统 API PUT 完成的（见下）， UI 保存按钮到生产服务的端到端点击未做（用 mock 替代）。

### 2. 执行方式 API、Agent Key 与待转录补录

- 系统设置 API（`settings-api.txt`）：初始 GET `{"executor":"external","source":"env","env_default":"external"}`；`PUT {"executor":"external"}` 返回 `{"ok":true,"settings":{"executor":"external","source":"setting","env_default":"external"}}`；再 GET 为 `source=setting`。切换前后状态均为 `queued_jobs=12 / pending_assets=3274 / pending_ready_assets=3262 / transcribing_assets=1`。
- 创建 Agent API Key（`api-key.txt`，已脱敏）：`id=13, name=local-gpu-agent, scopes=["read","operate"]`；明文只写入本机 `~/.config/platform-transcribe-agent/env`（mode 600，仓库外），证据中仅记录 `api_key_len=46`，不保存明文。
- 用 Agent API Key 调用 `GET /api/agent/transcribe/status`（`agent-api-check.txt`，19:38:39Z）：HTTP 200，`executor=external / source=setting / queued_jobs=3274 / pending_assets=3274 / pending_ready_assets=0 / transcribing_assets=1`。
- 待转录补录（`enqueue.txt`，19:29:36Z → 19:33:10Z）：7 次 API 调用（limit 500），`enqueued` 依次 500×6 + 262 = **3262**，`remaining` 从 2762 → 0；补录后 `queued_jobs=3274 / pending_assets=3274 / pending_ready_assets=0`。

### 3. 本机 GPU Agent 配置与最低优先级让出

- 本机配置：`/home/ztb/.config/platform-transcribe-agent/env`（目录 700、文件 600，仓库外，18 行；`agent-start.txt` 已脱敏）。关键配置：`XSAI_API_BASE=http://192.168.2.4:9100`、`XSAI_GPU_INDEX=auto`、`XSAI_GPU_MIN_FREE_MB=4000`、`XSAI_LEASE_SECONDS=300`、`XSAI_FOREIGN_CHECK_SECONDS=2`、`XSAI_PATH_MAP=/mnt/douyin-archive=/mnt/nas-sucai/星算运营库/04_素材资产库/原始素材/抖音案例库`、`PLATFORM_WHISPER_MODEL=medium`、`PLATFORM_WHISPER_DEVICE=cuda`、`PLATFORM_WHISPER_COMPUTE_TYPE=float16`、`PLATFORM_WHISPER_MODEL_DIR=/home/ztb/.cache/huggingface/hub`、`HF_HUB_OFFLINE=1`。
- 路径映射实测（`path-map-check.txt`，19:39:46Z）：生产库样例 asset 10701（`transcribing`）与 asset 36（`pending`）按平台路径映射到本机后 `exists=True`。
- 本机 whisper CUDA 环境（`local-gpu-env.txt`）：Python 3.12.3，`faster_whisper 1.2.1`、`ctranslate2 4.8.0`（`cuda_device_count=2`）、`av 17.1.0`、`numpy 2.4.6`，medium 模型本地 snapshot 存在；两张 RTX 3060（12288 MiB）。
- systemd 用户单元（`agent-start.txt`）：`platform-transcribe-agent.service`（`EnvironmentFile=%h/.config/platform-transcribe-agent/env`、`Nice=10`、`Restart=on-failure`）与 `platform-transcribe-agent.timer`（`OnBootSec=30s`、`OnUnitInactiveSec=60s`、`AccuracySec=5s`）均已启用；`Linger=yes`；timer `enabled` / `active`，每 60 秒拉起一次。
- 最低优先级让出实测（`agent-start.txt`、`gpu-occupancy.txt`、`post-agent-health.txt`）：19:35:37 手动及 19:35:54、19:36:55、19:37:56、19:38:56、19:39:57、19:40:57、19:41:58、19:42:58 timer 拉起；每次均「已加载配置文件」后记录「GPU 不可用或被占用，让出并退出：GPU0 有其它进程：…」，`ExecMainStatus=0`，未认领任何任务（`running_external=0`）。
- 占用来源不是本次改动、也未停止任何高优先级服务：19:35 时 GPU0 被 IOPaint（308 MiB）与 `local-llm-haru-bridge`（llama 11556 MiB）占用；19:38:40 haru 停止后，`local-llm-embed.service`（GPU0）与 `local-llm-embed-b.service`（GPU1）各加载 llama-server 9260 MiB；19:39:38Z 起 GPU0 used 9596 / free 2317，GPU1 used 9283 / free 2630，均低于 `XSAI_GPU_MIN_FREE_MB=4000` 且 GPU 上有外来进程。期间 `local-llm-embed` 曾因 haru 占卡出现 ABRT 重启（19:33–19:34、19:38:40），19:38:45 恢复并正常处理 embedding 请求（环境既有现象，未处理）。

### 4. 本机 GPU 真实认领 → 转录 → 回写（未完成）

**未验证**：因为整个验收窗口（19:35–19:43Z）本机两张 GPU 持续被更高优先级的 `local-llm-embed.service` / `local-llm-embed-b.service`（及此前 IOPaint/haru）占用，Agent 始终按设计忙时让出，没有出现空闲 GPU 窗口。因此以下真机链路尚未执行：

- 未发生外层 `POST /api/agent/transcribe/claim` 的真实成功认领；
- 未真实启动 faster-whisper CUDA 转录并 `report` 回写（素材状态未发生由 Agent 推进的变化）；
- 未实测「转录过程中出现外来 CUDA 进程 → 2 秒内终止子进程 + `/release`」以及「SIGTERM 停止信号 → 终止子进程 + 释放任务」的真机行为（该路径目前只有单元测试覆盖）。

Agent timer 保持启用，未改动让出策略，也没有为测试停止或干扰其他高优先级 GPU 服务；GPU 真正空闲后下一分钟 timer 会自动拉起 Agent 处理队列。

## 未验证 / 遗留

- **本机 GPU 真实转录与转录中让出未跑通**（原因与范围见上）：当前 3274 条 transcribe 任务仍为 `queued`，`running_external=0`；素材 10701 仍为 `transcribing`；这是本次唯一未完成的验收项。
- **1 条 `pending|error` 素材**（bilibili 下载失败、无可用本地文件）无法补录入队，保持原状。
- **`local-llm-embed` / `local-llm-embed-b` 长期占用两张 GPU**：需要等本地模型服务释放/切换后 Agent 才能开工；本机 `local-llm` 的让位列表已包含 `platform-transcribe-agent.service`（本机环境配置，不在 platform-api 仓库内），但高优先级服务自身不会自动停服。用户若希望立即触发，需在不用本地 LLM 时停掉占用 GPU 的服务（本次未操作）。
- **GPU0 长期有 IOPaint（308 MiB）计算进程**：Agent 要求目标卡无外来计算进程，因此 GPU0 不可用时会自动改看 GPU1（`XSAI_GPU_INDEX=auto`）。
- **MCP 首次 curl 失败**只是容器处于 health starting，后续 `mcp-health.txt` 已确认 200/healthy。
- **设置页保存按钮未对生产做真实点击**：用 mock 验证了 UI 请求体与 toast，生产保存走 PUT API；避免误切 `internal` 让 NAS worker 抢队列。
- `local-llm-embed` 的 ABRT 重启为环境既有现象，时间窗口与本任务重叠，非本次代码改动，未处理。

## 现场清理与安全

- 临时管理员会话已吊销：`POST /api/auth/logout` → `{"ok":true}` HTTP 200；随后带旧 token 访问 `/api/system/transcribe-agent/status` → HTTP 401（`cleanup.txt`）。
- 本任务创建的 19 个 `/tmp` 临时文件（含 token、Agent env 临时副本、Playwright 脚本、日志、`hold_gpu.py` 等）已全部删除，复查 `remaining_task_temp_files=0`；`/tmp/xsai-gemini-chain-*`（14 个目录）及其他任务的临时文件/进程未动。
- 未遗留 `hold_gpu.py` 进程、Playwright/本任务 Chrome 进程；既有的 Hermes/Playwright MCP 进程未操作。
- 保留（Agent 运行所需）：`/home/ztb/.config/platform-transcribe-agent/env`（目录 700、文件 600，仓库外）、Agent API Key `id=13`（read+operate）、`platform-transcribe-agent.timer`（enabled/active）、`Linger=yes`。
- 保留（NAS 回滚所需）：主栈/MCP `.env.bak-v1.0.48-20261224T183500Z`、`.env.bak-v1.0.48-20261224T192433Z`、`docker-compose.yml.bak-v1.0.48-20261224T183800Z`、预升级备份 `backup-v1.0.47-20261224T183346Z.tar.gz`。
- 仓库内无 `.env`、API Key、token、本地数据库或生成媒体；证据目录已扫描确认不含 API Key 明文与管理员 token 明文（`api-key.txt` 仅含 key 元数据）。
- 生产配置保持：`executor=external, source=setting`；MCP/主栈均 `v1.0.48`；未提交任何本机 `local-llm` 改动（不属于 platform-api 仓库）。

## 文件索引

- `pre-upgrade.txt`：升级前版本、`.env`、容器、transcribe 队列/素材状态、本机 GPU 基线
- `env-backup.txt`：升级前 `.env` 备份与权限/sha256
- `backup.txt`：预升级备份记录与 sha256 校验
- `compose-edit.txt`：NAS 主栈 compose 增加 env 透传、备份与校验
- `pin.txt`：主栈/MCP `.env` 版本 pin 与备份
- `pull.txt`：镜像拉取与 digest 核对（大文件）
- `upgrade.txt` / `mcp-upgrade.txt`：主栈与 MCP 升级记录
- `post-upgrade-health.txt` / `mcp-health.txt`：升级后版本、容器、worker external、日志错误扫描、迁移版本、队列/素材计数
- `release.json` / `ci-run.json` / `image-manifests.txt`：Release、Actions run `51648660896`、多架构 digest
- `local-full-tests.txt` / `local-config-verify.txt`：全量测试与定向测试/类型检查/前端构建
- `local-ui-check.json`、`local-settings-gpu-transcribe*.png`：本机桌面/移动端设置页 smoke 与截图
- `nas-ui-check.json`、`nas-settings-gpu-transcribe.png`：NAS 设置页真实浏览器验收
- `nas-ui-enqueue.json`、`nas-settings-gpu-transcribe-queued.png`：真实点击补录入队按钮验收
- `nas-ui-save-mock.json`：UI 保存按钮 mock 联调（不触碰生产）
- `settings-api.txt`：执行方式 API 切换与状态
- `enqueue.txt`：待转录补录 3262 条、队列 3274 记录
- `api-key.txt`、`agent-api-check.txt`：Agent Key 元数据（脱敏）与 Agent API 200 验证
- `agent-start.txt`、`gpu-occupancy.txt`、`post-agent-health.txt`：本机 Agent 配置/权限/timer、GPU 占用与 busy-yield、最终健康状态
- `local-gpu-env.txt`：本机 whisper/CUDA 环境与模型缓存就绪情况
- `path-map-check.txt`：生产样例素材路径映射存在性检查
- `cleanup.txt`：临时会话吊销、临时文件删除与保留项记录
