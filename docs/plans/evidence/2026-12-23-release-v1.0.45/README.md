# v1.0.45 发布与 NAS 真机验收证据（2026-12-23）

## 背景

按工作台 `docs/plans/2026-12-22-rea-video-research.md` §6 的 P0 / P1 / P2 实施「确定性镜头取证」并发布。实现是**独立重写**（`app/modules/video_forensics.py`，未复制 rea-video 代码；合规登记见工作台 `docs/license-and-usage-compliance.md`）。

- **P0 视频理解**（`app/services/understand_service.py`、`app/modules/video_forensics.py`）
  - 新增 `video_forensics.py`（`FORENSICS_VERSION="forensics-v1"`）：ffprobe 容器/转码线索、ffmpeg `scdet` 切点（与抽帧合并为单次解码）、逐镜 numpy 帧特征（`flat_ratio/palette95/axis_edge_ratio/noise_sigma/luma/static_ratio/render_score`）、保守的制作方式初判（仅强特征才给 `live`/`rendered`，其余 `uncertain`）、转场、节奏（librosa bpm/key；节拍不稳时 `cut_on_beat_ratio=null` + `reason`）、`packaging`/`audio` 诚实占位、`errors[]` 降级；`forensics_prompt_block(include_production=False)` 默认只喂确定性测量，制作方式标签只存 `signals`。
  - 理解提示词版本 `_PROMPT_VERSION` v1 → `v2`（`v2:{category}`），分块时按 span 裁剪取证；`VideoUnderstanding.signals` 保留旧键（`cut_dense/cut_times/duration/errors/loud_peaks/loudness_curve/motion_curve/motion_peaks`），新增 `forensics` 子键。
- **P1 爆款拆解**（`app/core/breakdown_contract.py`、`app/services/breakdown_service.py`、`app/services/breakdown_packet.py`、`app/services/breakdown_doc.py`、`app/modules/breakdown.py`）
  - `BREAKDOWN_CONTRACT_VERSION` ext-v1 → **ext-v2**：新增 `shot_plan` 字段（`normalize_shot_plan`，`MAX_SHOT_PLAN=60`），`pacing` 硬规则要求只引用取证数字、不确定镜头不得当已确认事实；`_PROMPT_VERSION` v2 → **v3**（默认提示词 945 字 → 1194 字，见 `old_default_prompt.txt` / `new_default_prompt.txt`）。
  - 外部 agent 路径（`/api/agent/breakdown/pending|packet|claim|report`）同步带上 `forensics` 并校验新契约；Markdown 导出渲染镜头计划。
- **P2 工艺拆解**（`app/core/video_craft_contract.py`、`app/modules/video_craft_measure.py`、`app/services/video_craft_service.py`）
  - `VIDEO_CRAFT_CONTRACT_VERSION` craft-v1 → **craft-v2**；`MEASUREMENTS_VERSION` **measure-v2**（`forensics_version` 进 `source_hash`，缓存失效后重算）；测量补制作方式分布/转场分布/跳切/运动分级/节奏合并（`enrich_shots_with_forensics` 写 `production/production_group/production_confidence/production_uncertain/transition_in/motion_score/motion_level/static_ratio`）。
- **依赖**：`pyproject.toml` 直接声明 `numpy>=1.26`（`uv.lock` 已含 macOS arm64/x86_64 等 26 个 numpy 2.4.6 macOS wheel）；`librosa` 保持可选 extra `audio`，缺失时 `_librosa_available()` 返回 False 并降级。
- 版本同时带上了此前已在 `main` 的 **creator-distill 双轨功能**（迁移 `0050`/`0051` 在本次升级首次落库）。

### 验收口径兜底（P0-2）

制作方式二分类在本机真实素材 80 个已标注镜头上**整体准确率 48.8%**（自信子集 39/42=92.9%，覆盖 52.5%），**未达 ≥85% 线**。按调研文档 §6 约定「不达标就只把确定性结果当参考字段，不进提示词」执行：制作方式标签只存 `signals.forensics.shots[].base`，理解/拆解提示词只喂确定性测量数字，不喂分类标签。

## 本地验证

- **切点评测**（3 条抖音短视频，15 个切点，人工标注）：宽松（±0.5s）F1 = **1.0**；严格（±0.1s，用 scdet 帧级分数）P=R=14/15，F1 = **0.933**。局限：只覆盖抖音短视频、1fps timeline 扫描；缺小红书/视频号/B站与带货/剧情/AI/混剪类别。
- **制作方式分类器评测**（12 条素材 80 镜，人工标注 live 60 / screen 13 / other 6 / render 1；口径：对每镜 `base.measured` 重跑当前 `classify_shot`，`group in (live, rendered)` 记为自信）：
  - 整体 39/80 = **48.8%**；自信子集 39/42 = **92.9%**，覆盖 52.5%
  - live 31/31；screen 自信 9/7 正确；other 自信 1/0 正确；render 1/1
  - 3 条误判：screen→live_action（flat 0.017/0.185，conf 0.88/0.84）；other（深底标题）→screen_capture（flat 0.791 pal 3 axis 0.665 luma 27.3，conf 0.88）
  - 结论：不达线 → 只作参考字段（见上）
- **耗时**（本机 CPU，worker 侧 forensics 阶段）：311s 视频 11.48s、473s 19.5s、546s 22.7s（5 分钟素材 11.48s ≤ 15s；更长的素材 >15s）。
- **自动化测试**（platform-api `.venv`）：
  - 定向：`218 passed, 657 warnings in 9.60s`（命令见 `local-targeted-tests.txt`，覆盖 `test_video_forensics/test_video_craft_measure/test_video_craft_service/test_breakdown*/test_understand_service` 共 10 个文件）
  - 全量：`2548 passed, 2 skipped`（340.09s）
  - `gate.py`：platform-api 不在该工具的登记项目内（N/A）
- **Mac 兼容核对**：迁移/接口无平台相关改动；`numpy` 为纯二进制 wheel（`uv.lock` 含 26 个 numpy 2.4.6 macOS arm64/x86_64 wheel，cp311–cp314/pypy）；`librosa` 不在 `pyproject.toml` 默认依赖里（extras `audio`，缺失自动降级）；桌面绿色包脚本 `scripts/build_desktop_bundle.sh` 支持 `mac-arm64`/`mac-x64` 且默认排除 transcribe 可选重依赖。镜像为多架构（linux/amd64 + linux/arm64，见下），与 Mac 无关。

## 发布

- 版本：`v1.0.45`（最高已发布 `v1.0.44` patch + 1；用户已明确授权发布）
- platform-api `main` 提交：`9e6112914788161f40b795683548f0f2c9972d50`（`feat(forensics): 确定性镜头取证接入视频理解/爆款拆解/工艺测量（P0-P2）`）
- GitHub Actions run：`51210998756`（success；`test` 00:42:59 → 00:48:45，`build` 00:48:51 → 00:57:41）
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.45（published 2026-12-23T00:57:20Z）
- 镜像 digest（多架构 index；`image-manifests.txt`、NAS `docker image inspect` 核对一致）：
  - `ghcr.io/ly1713/platform-api:v1.0.45` → index `sha256:e867c02edcddb918780fd254afe666c7e5b01a92c7a4d80f8aff77cab3172315`（amd64 `sha256:30e30bf4b6243b3682b4e9388b9e9a9e9c66784250f63db682be3279ba2588eb`，arm64 `sha256:9bf1dd3986c36385c0acdab1df9d83460f7bfab89ff36b4f4b6d408ebb3a3e26`）
  - `ghcr.io/ly1713/platform-api-updater:v1.0.45` → index `sha256:86b44ff30e990e19e9a43e078afa67f8b229ff51721fa20d1a83d3c44ecc55dd`（amd64 `sha256:ab31b3ac99842333e25fefa5873e00f8b704bd18f6597f14c790bc88317fd2d6`，arm64 `sha256:8b638a0af31887e0fb26aff3d87dea896ac50f43f2964a51893610626f00cdbf`）

## NAS 升级（手动）

- 升级前：主栈 `v1.0.44`（commit `de0fbf7c…`，DB `0049`，`db_in_sync=true`），MCP 栈 `v1.0.44`；主栈与 MCP `.env` 的 `PLATFORM_VERSION` 均为 `v1.0.44`（`pre-upgrade.txt`、`pre-upgrade-mcp.txt`）
- `.env` 备份（主栈 + MCP，权限保留）：`.env.bak-v1.0.45-20261223T010108Z`（`env-backup.txt`）
- 预升级备份（updater 容器 `_do_backup("v1.0.44")`，01:01:22 → 01:04:55）：`/backups/backup-v1.0.44-20261223T010122Z.tar.gz`（`backup.txt`）
  - 653821250 字节；sha256 `2b1f072a526e03ce1f3c589ded0e7a32fb195c912757dd376584133c7ae12b63`，`sha256sum -c` OK
  - 成员：`data.tar.gz`、`db.dump`、`manifest.json`；manifest `version=v1.0.44`，`db.dump` `4f47ff73…`、`data.tar.gz` `daea9c13…`
  - 宿主路径：`/vol1/docker/volumes/platform-api_platform-backups/_data/backup-v1.0.44-20261223T010122Z.tar.gz`
- `.env` pin（01:05:16Z）：主栈 `PLATFORM_VERSION=v1.0.45`、`PLATFORM_UPDATER_VERSION=v1.0.45`（updater 容器 `write_pinned_version`）；MCP `PLATFORM_VERSION=v1.0.45`（`pin.txt`）
- 拉取与重建（`pull.txt`、`upgrade.txt`）：`docker compose --profile updater pull` 01:05:21 → 01:08:03 rc=0（二次校验 pull 01:08:12 → 01:08:16 rc=0）→ `up -d` 01:08:20 → 01:09:22 rc=0（api/worker/updater Recreated，db 不动）
- 数据库迁移（启动日志）：`0049 → 0050`（博主蒸馏：运行表 + 视频工艺分析 + 视频卡片 + 文章卡片）→ `0051`（博主蒸馏：知识库发布映射表）
- 升级后版本（`/api/system/version`）：`v1.0.45` / commit `9e611291…` / build_time `2026-12-23T00:42:40Z` / `db_revision=0051` / `db_head=0051` / `db_in_sync=true`
- MCP 独立栈（`mcp-upgrade.txt`、`mcp-health.txt`）：`v1.0.44 → v1.0.45`（01:09:40 → 01:09:57 rc=0），容器 healthy，宿主回环 9101 `/api/system/version` 一致，未鉴权 `/mcp` 401，日志 `error|traceback` 0 行
- 升级后健康（`post-upgrade-health.txt`）：api/worker/updater 日志 `ERROR|Traceback` 0 行；`pg idle in transaction = 0`；`alembic_version = 0051`

## 真机触发验收（NAS，v1.0.45 生产实例）

测试对象（5 条已拆解素材）：`9014`、`9063`、`9381`、`9583`、`9657`（v1.0.44 基线：contract ext-v1 / prompt v2 / 无 shot_plan）；另加 `10444`（外部 agent 路径，理解 v2 done）。

> 临时配置（验收后已恢复）：模型分配（`model_assignment` / `PUT /api/model-access/assignments/video_understanding`）的 `video_understanding` 主模型 33 `qwen3.8-max`、备 13 `gemini-4-hydrogen`、`left_empty=false`；`system_setting` `breakdown_executor=internal`。恢复见「现场清理与安全」。

### 基准（v1.0.44，升级前触发）

- 拆解 5 条全部完成（`before-report-*.json`）：contract `ext-v1`、prompt `v2`、无 `shot_plan`；模型 `qwen3.8-27b-uncensored`；score：9014 85、9063 88、9381 92、9583 85、9657 85；耗时（job_queue）：9063 241s、9014 120s、9381 72s、9657 160s、9583 196s
- 基准 pacing 靠模型自由发挥，无取证锚点。例：9381「每 4-6 秒画面强制切换」re_engagement [3,15,45,60,90,120,150]；9014「每 30-45 秒切换一个技术层级」[30,60,90,120,150,210,240]；9583 [15,30,60,75]；9657 [20,60,90,120,150]

- **ext-v1 旧报告兼容**（`ext-v1-read-after-upgrade.json`，升级后 01:10Z、重跑前抓取）：5 条旧报告 GET `/api/assets/{id}/breakdown` 均 200，仍报 `contract_version=ext-v1` / `prompt_version=v2`，`sections` 按新契约补齐 `shot_plan=null`，旧字段原样返回。

### 升级后 - 视频理解（reclassify，6 条）

触发：`POST /api/assets/{id}/reclassify {}` → 200（job 11034/11036/11038/11040/11042/11044，run 5489–5494）。

v2 理解结果（`after-understand-summary.json`；9381 完整理解另存 `understanding-9381.json`）：

| asset | status | prompt_version | model | forensics shots | bpm | cut_on_beat_ratio | forensics errors |
|---|---|---|---|---|---|---|---|
| 9063 | done | `v2:knowledge` | qwen3.8-max | 15 | 133.93 | null（未检测到稳定节拍，0.006<0.2） | [] |
| 9014 | done | `v2:opinion` | qwen3.8-max | 12 | 144.23 | null（0.014<0.2） | [] |
| 9657 | done | `v2:knowledge` | gemini-4-hydrogen（主模型 empty_response 后回退） | 6 | 98.68 | null（0.022<0.2） | [] |
| 9583 | done | `v2:commerce` | qwen3.8-max | 9 | 104.17 | null（0.166<0.2） | [] |
| 10444 | done | `v2:opinion` | qwen3.8-max | 13 | 98.68 | null（0.021<0.2） | [] |
| 9381 | done（首次 error，重试后成功） | `v2:tutorial` | qwen3.8-max（重试） | 2 | 110.29 | null（0.059<0.2） | [] |

- 旧键全部保留：每个资产 `signals` 均含 `cut_dense, cut_times, duration, errors, loud_peaks, loudness_curve, motion_curve, motion_peaks` + 新增 `forensics`；`forensics` 子键 `audio, duration, errors, packaging, provenance, rhythm, shots, version, video_context`。
- 取证阶段（workers 日志，非 LLM 阶段含容器 ffmpeg 压缩）：约 45–124s/条（9063 ~124s、9014 ~81s、9657 ~64s、9583 ~47s、10444 ~108s）；NAS 上明显慢于本机（见「未验证 / 遗留」）。
- 失败与重试记录：9381 / 9657 主模型 qwen3.8-max 首次出现 `empty_response`（HTTP 200 无 choices，耗时 ~141s）；9381 回退 gemini-4-hydrogen 返回 `invalid_json`，首次理解失败（run 5491 `status=error`，signals 无 forensics）；9657 回退 gemini 成功。9381 再次 `POST /api/assets/9381/reclassify`（run 5505 / job 8222；验收时临时把该 job `priority` 120→119 让它先跑，01:55:40 开始、01:57:09 done），重试后主模型 qwen3.8-max 成功，`v2:tutorial`、forensics 2 镜（167.4s 视频只有 1 个切点 @16.63s）、`errors=[]`。全部 6 条理解均为 v2 + forensics。

### 升级后 - 爆款拆解（executor internal，force）

触发：`POST /api/assets/{id}/breakdown {"force": true}`（9063/9014/9657/9583；job 8223–8226，run 5506–5509；01:33:29 入队）。

| asset | status | contract | prompt | model | produced_by | shot_plan | 耗时 | data_context |
|---|---|---|---|---|---|---|---|---|
| 9063 | done | ext-v2 | v3 | qwen3.8-27b-uncensored | internal | 15（与 forensics 15 镜 0.1s 对齐） | 71s | 正常（11 键） |
| 9014 | done | ext-v2 | v3 | qwen3.8-27b-uncensored | internal | 12（12 镜对齐） | 140s | 正常 |
| 9657 | done | ext-v2 | v3 | deepseek-v4.1-flash-free（主模型 timeout 回退） | internal | 6（6 镜对齐） | 321s | 正常 |
| 9583 | done | ext-v2 | v3 | qwen3.8-27b-uncensored | internal | 9（9 镜对齐） | 195s | 正常 |
| 9381 | done | ext-v2 | v3 | qwen3.8-27b-uncensored | internal | 2（2 镜对齐） | 54.6s | 正常 |

- **对齐**：4 条 after 报告的 `sections.shot_plan` 起止时间与 `signals.forensics.shots` 逐条一致（0.1s 精度，`comparison-summary.json` 的 `alignment_exact_01s=true`）；`shot_plan` 中不确定镜头被标注「不确定」，未虚构切点。9381 after 拆解于 01:57:24 触发（job 8242 / run 5521），01:58:18 done（54.6s），`shot_plan` 2 镜（0–16.6 / 16.6–167.4）与 forensics 2 镜 0.1s 对齐；模型在 note 里指出「系统测得仅 2 个镜头，但文案自述每 4-6 秒画面变化」——说明硬规则 4 + `shot_plan` 起到了约束作用，但 pacing 仍照抄了视频自述（见缺口）。
- **sections**：after 比 before 多 `shot_plan` 键（其余键相同：blueprint, cta, hook, hook_matches, pacing, psych_triggers, replication_tips, script, structure）。
- **pacing 对比**（详见 `comparison-summary.json` 的 before/after pacing）：after 引用实测锚点，不再凭空写切点密度；但也有不完全精确的概括，例如 9014 after 写「每15-20秒切换一个技术环节」，实际 forensics 中段切点为 11.0/6.2/2.8/36.4s。属于「引用不重算」的软约束仍有漏。

### 外部 agent 路径（asset 10444，`external-10444.json`）

- `PUT /api/system/breakdown-settings {"executor":"external"}` → 200（临时）
- `POST /api/assets/10444/breakdown {"force": true}` → 200 `status=external`，run 5517
- `GET /api/agent/breakdown/pending` → 200 `count=1`（asset 10444）
- `GET /api/agent/breakdown/10444/packet` → 200，`contract_version=ext-v2`，packet 含 `forensics`（13 镜）、`rules`（含 `output_schema/hard_rules/...`）、`metrics`、`transcript`、`understanding`
- `POST /api/agent/breakdown/10444/claim?agent_name=nas-acceptance` → 200（lease_token 已脱敏，`attempts=1`，`contract_version=ext-v2`）
- `POST /api/agent/breakdown/10444/report`（带 `shot_plan` 3 条，起止取自 packet forensics 前 3 镜）→ 200 `status=done`、`score=80`、`produced_by=external:nas-acceptance`、`contract_version=ext-v2`、`dropped_entries=[]`（无 422）
- 终态 `GET /api/assets/10444/breakdown`：`produced_by=external:nas-acceptance`、`contract_version=ext-v2`、`shot_plan` 3 条；`data_context` 与 packet `metrics` 公共键完全相等（`peer_sample_size` 只在 packet metrics 里由后端自用）→ 后端重算口径一致
- 未发现 422/校验失败。

### 通用只读回归

- `scripts/acceptance_release_nas.py`（系统 Chrome `/usr/bin/google-chrome` headless）→ `passed=true`，checks **41/41** 通过，`console_errors=0`、`page_errors=0`、`api_5xx=0`、`known_avatar_errors=0`，17 张截图（`release/report.json` 与 `release/`）
- 覆盖版本 `v1.0.45` / commit `9e611291…` / DB `0051` / `db_in_sync=true`

### 容器内 P2 实测（`container-craft-check.txt`）

- 容器内库版本：numpy 2.4.6、librosa 1.0.1、scenedetect 0.7.4、ffmpeg/ffprobe 7.1.6
- 对 `/mnt/douyin-archive/叶秋大大/…/7656073528520772900.mp4`（121.0s）调用 `video_craft_measure.collect_measurements`：
  - 耗时 58.79s（NAS 8 核、验收时 load average 8.31，worker 容器无 CPU 限制）
  - `shot_source=scenedetect`，15 镜；`errors=[]`；`forensics.available=true`、`version=forensics-v1`、`errors=[]`
  - shots 带 `production`（实拍/不确定）、`motion_level`（高/中/低）、`transition_in`（首镜/硬切/淡入淡出）、`production_confidence`、`static_ratio`、`motion_score`
  - `forensics` 汇总带 `production_share`、`transition_distribution`、`motion_grade`、`jump_cut_count`、`rhythm`
  - beat 可用（bpm 93.75，185 拍）

### 现场清理与安全

- 配置恢复（`final-db.txt`）：`model_assignment.video_understanding` 恢复为 `primary=null / fallback=null / left_empty=true`；`PUT /api/system/breakdown-settings {"executor":"external"}` 恢复外部执行器（接口返回 `executor=external`）。恢复调用会在 `system_setting` 写入 `breakdown_executor=external` 一行，而升级前**没有**这一行（`db-snapshot.txt` 原始只有 `understand_executor|internal` 等键）→ 已 `DELETE FROM system_setting WHERE key='breakdown_executor'`，最终 `system_setting` 仅剩 `understand_executor|internal`（2026-12-05 原始行）。
- 队列：仅调整过测试 job 8222 的 `priority`（120→119），该 job 已 done；验收后无任何验收素材的 queued/running job（`final-db.txt`「any queued/running job of acceptance assets」为空；仍在队列的 15+1 个 understand 与 1 个 transcribe 是生产/同步产生的其它素材任务）。
- 管理员 token（`logout.txt`）：`POST /api/auth/logout` → 200 `{"ok": true}`；旧 token 再 `GET /api/assets` → **401**（`未登录或会话已过期`），`GET /api/system/version`（公开）仍 200；本地 `/tmp/nas-v1045/.token` 已删除。
- 验收后健康（`post-acceptance-health.txt`，02:00Z 左右）：4 个容器 healthy（api/updater/mcp/db；worker 无 healthcheck，运行中）；主栈与 MCP `/api/system/version` 均 `v1.0.45 / 9e611291… / db_revision 0051 / db_in_sync true`；MCP 未鉴权 `/mcp` → 401；日志扫描（since 90m）api 0、updater 0、mcp 0；worker 2 行 = 既有 `sync` 评论入队 `comment_gate.py:53` TypeError（与本改动无关，见下）。`pg idle in transaction` 观测：1 个连接（`SELECT storage_root…` 后空闲，约 3–3.5 分钟仍在），与升级后 `mcp-health.txt` 观测一致，疑似在跑的理解 job 事务会话；未进一步排查，如实记录。

## 未验证 / 遗留

- **制作方式分类器不达标**：整体 48.8%（自信子集 92.9%），按兜底只作参考字段不进提示词；「是不是 AI 生成 / 录屏还是实拍」目前只能当弱参考。若要进提示词，需要扩充标注（小红书/视频号/B站；带货/剧情/AI/混剪）并调阈值/特征。
- **评测样本局限**：切点 F1 只在 3 条抖音短视频 15 个切点、单标注人；分类器 12 条 80 镜。未覆盖其他平台与全部内容类别。
- **NAS 上耗时超标**：本机 5 分钟素材 11.48s 达标，但 NAS 上现场取证+压缩 45–124s/条（CPU/负载较慢），容器内直接测 121s 素材 58.79s（load 8.31/8 核）。`≤15s` 只在开发机 CPU 成立；NAS/低配环境需考虑异步或缓存（`measure-v2` 已进 source_hash，缓存失效会重算）。
- **模型不稳定**：主模型 `qwen3.8-max` 对 9381/9657 出现 HTTP 200 但无 choices 的 `empty_response`（约 141s）；`gemini-4-hydrogen` 对 9381 返回 `invalid_json`；9381 重试后主模型成功；9657 breakdown 主模型 timeout 回退 `deepseek-v4.1-flash-free`。
- **9381 特例**：167.4s 视频 forensics 只测到 2 个镜头（1 个切点 @16.63s），`shot_plan` 也是 2 镜；pacing 仍照抄文案自述「每 4-6 秒画面必须变化一次」。说明对「长镜头内画面元素高频切换」这类素材，基于切点的镜头计划看不出内部变化（属媒体误差，不是模型幻觉）。
- **外部理解回传路径**（`/api/agent/understanding/*` 的 claim/report）不计算/不写 `signals.forensics`；只有内部 understand 写 `forensics`；外部 breakdown packet 有 `forensics`。
- **`packaging` / `audio` 取证仍是占位**：OCR 字幕、贴纸、音效分离、人声/BGM 分离尚未接入（`available=false` + `reason`）。
- **快速切点去重**：<0.35s 的极短镜头被合并（9657 出现 0.1s 首镜）；对快剪素材可能丢失切点。
- **`pacing` 软约束不完美**：模型仍会写概括性的「每 X 秒」表述，与实际切点不完全一致（如 9014 中段）；只有 `shot_plan` 与数字字段是严格对齐取证的。
- **前端 `shot_plan` 展示未做**（API 与 Markdown 导出已渲染；Web 页面未新增镜头计划视图）。
- **人工盲评未做**：5 条素材 before/after 拆解报告的优劣需用户主观评价；本证据只记录结构/对齐/数值层面的差异。
- **与本次无关的既有问题**（未修）：NAS worker 日志里 `sync` 评论入队抛 `TypeError: '<' not supported between instances of 'NoneType' and 'int'`（`app/services/comment_gate.py:53`，`m.like` 为 None）；`comment_gate.py` 最后改动在 `c765160`（v1.0.44 之前），与本次改动无关。
- 未在 NAS 上触发 creator-distill 视频工艺整链路（NAS 无 `video_craft_analysis` 数据）；P2 仅在容器内直接跑 `collect_measurements` 验证。

## 文件索引

- `pre-upgrade.txt` / `pre-upgrade-mcp.txt`：升级前版本、容器、`.env` pin、数据库快照
- `env-backup.txt`：升级前主栈与 MCP `.env` 备份记录（已脱敏）
- `backup.txt`：预升级备份文件、sha256 校验、成员与 manifest
- `pin.txt`：主栈与 MCP `.env` 版本 pin 写回记录
- `pull.txt` / `upgrade.txt`：镜像拉取与主栈重建记录
- `post-upgrade-health.txt`：升级后版本、容器、digest、启动日志（含迁移 0049→0050→0051）、日志错误扫描与 idle-in-tx
- `mcp-upgrade.txt` / `mcp-health.txt`：MCP 独立栈升级与升级后健康
- `image-manifests.txt`：多架构镜像 manifest（index/amd64/arm64 digest）
- `release.json` / `ci-run.json`：GitHub Release 元数据与 Actions run `51210998756`
- `release-acceptance.txt` + `release/`：通用只读验收摘要、`report.json` 与 17 张截图
- `local-targeted-tests.txt`：本机定向测试命令与结果
- `old_default_prompt.txt` / `new_default_prompt.txt`：拆解默认提示词 v2 → v3（945 → 1194 字）
- `before-report-9014.json` / `before-report-9063.json` / `before-report-9381.json` / `before-report-9583.json` / `before-report-9657.json`：v1.0.44 基准拆解报告（ext-v1）
- `after-report-9014.json` / `after-report-9063.json` / `after-report-9381.json` / `after-report-9583.json` / `after-report-9657.json`：v1.0.45 拆解报告（ext-v2 / prompt v3）
- `comparison-summary.json`：before/after 结构、pacing、shot_plan 与 forensics 对齐、耗时汇总（5 条：9063/9014/9381/9583/9657）
- `after-understand-summary.json`：v2 理解结果摘要（6 条：prompt_version、forensics 镜头数/节奏/错误、旧键保留）
- `understanding-9381.json`：9381 重试成功后的完整理解结果（v2:tutorial，forensics 2 镜）
- `ext-v1-read-after-upgrade.json`：v1.0.45 读取旧 ext-v1 拆解报告的兼容性证据（200 / shot_plan=null）
- `external-10444.json`：外部 agent 路径（pending → packet → claim → report → final，lease_token 已脱敏，packet 仅摘要）
- `container-craft-check.txt`：NAS worker 容器内 `collect_measurements` 实测（measure-v2 / forensics-v1）
- `logout.txt`：临时 token 注销与失效验证
- `post-acceptance-health.txt`：验收后容器/版本/MCP/日志扫描/idle-in-tx/队列状态
- `final-db.txt`：验收后数据库状态（迁移版本、临时配置已恢复、队列状态）
