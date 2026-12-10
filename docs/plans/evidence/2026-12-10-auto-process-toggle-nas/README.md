# v1.0.36 · NAS 升级 + 真机验收

对应总账 `CFG-36`（`docs/known-issues.md`，在 workbench 根仓库）。
发布：tag `v1.0.36` → CI 成功 → GHCR 镜像 → Release
<https://github.com/ly1713/platform-api/releases/tag/v1.0.36>

## 发布链

| 步骤 | 结果 |
|---|---|
| `git push origin main`（platform-api + workbench） | `df00eca..bc1c94b` / `1ae9b1c..3cdde55` |
| `git push origin v1.0.36` | `* [new tag] v1.0.36` |
| CI `release` 工作流 | `conclusion=success`（run 48626361822） |
| Release | `v1.0.36`，publishedAt `2026-12-10T19:31:48Z` |
| 镜像 | `ghcr.io/ly1713/platform-api:v1.0.36`、`ghcr.io/ly1713/platform-api-updater:v1.0.36` 均存在 |

## NAS 升级

部署目录 `/vol1/1000/docker/platform-api/src`（pg 容器 `platform-api-db-1`）。

```bash
# 主栈与边车成对升，两个变量都钉住
PLATFORM_VERSION=v1.0.36
PLATFORM_UPDATER_VERSION=v1.0.36
docker compose --profile updater pull
docker compose --profile updater up -d
```

`GET /api/system/version`：

```json
{"app_version":"v1.0.36","git_commit":"bc1c94b87a9f0408ca646b8283392c89fcc2e80d",
 "build_time":"2026-12-10T18:38:42Z","version_source":"release_image",
 "db_revision":"0039","db_head":"0039","db_in_sync":true}
```

容器：

```
platform-api-platform-api-1        v1.0.36  Up (healthy)
platform-api-platform-worker-1     v1.0.36  Up
platform-api-platform-updater-1    v1.0.36  Up (healthy)
```

`.env` 里两个版本号都钉在 `v1.0.36`。

## 本变更在 NAS 上的真实行为（不是"页面显示对了"）

升级后**正在实时下载新素材**，正好把这条链路的真行为抓了现行：

```
 asset_id |    step    |        status        
----------+------------+----------------------
     9970 | analyze    | done
     9970 | transcribe | done
     9971 | analyze    | waiting_prerequisite
     9971 | transcribe | running
     9972 | analyze    | waiting_prerequisite
     9972 | transcribe | running
```

三件事同时被证明：

1. **新素材下载完自动进转录**——9971/9972 的 `transcribe` 是 `running`，没有人工触发；
2. **速览依赖转录成立**——两条 `analyze` 是 `waiting_prerequisite` 而不是抢跑，
   9970 的转录一完成就转 `done`（`job_id=3740`）；
3. **没有变成"一升级就烧钱"**——转录是本地 whisper，`analyze` 走的是已配好的文字分析槽位。

生产库两个键在升级前就是 `True`（用户自己开的），所以本轮升级对它们的可见效果是
**位置变了、默认值兜底变了**，而不是状态被翻转：

```
 process_auto_transcribe | True
 process_auto_analyze    | True
```

## 浏览器验收（只读，14/14 PASS）

脚本 `platform-api/scripts/acceptance_auto_process_toggle_nas.py`，`report.json` 见本目录。

**这个脚本刻意只读**：隔离实例那个脚本负责点开关验「点击 → 落库」；生产上是用户的真实
配置，所以只验渲染与默认状态，不点、不改。

| 检查 | 实测 |
|---|---|
| `app_version == v1.0.36` | ✅ |
| `db_in_sync` | `true` |
| 生产库两个键 | 都是 `true` |
| 队列页有自动加工条、首屏内 | 1 个，`y+height <= 1000` |
| 界面两个开关 | 都是「开」 |
| 设置页视频理解 pane | 指路牌 1 个，`.el-switch` 0 个 |
| 390px | 无横向溢出 |
| console / pageerror / 5xx | 全空 |

## 升级后回归

| 项目 | 结果 |
|---|---|
| 关键接口（version / process-settings / assets / pipeline queue / model-access / diagnostics） | 全部 200 |
| 10 分钟内任务完成数 | 15 |
| 10 分钟内任务失败数 | **0** |
| API / worker 容器日志 | 无 error / traceback |
| `pipeline_step` running | 2（正常在跑） |

## 没做的事（明确记录）

- **MCP 中转容器仍是 v1.0.34**。它在 `/vol1/1000/docker/platform-api-mcp`，是**独立
  compose 工程、独立故障域**——升级它会中断公网 Agent（`docs/plans/evidence/2026-12-03-nas-mcp-relay/README.md`
  记录的既有结论：把两者混在一起等于把公网入口和日常网页绑成同一个故障域）。
  本轮变更不涉及 MCP 表面，故不重启它。要单独升的话按那份文档的步骤走。
- **没有点生产上的开关**。原因见上（只读验收）。
