# 语义检索（嵌入 / 重排可配置 + 素材库「按意思搜」）· NAS 生产实例 v1.0.37 验收证据

验收脚本：`platform-api/scripts/acceptance_semantic_search_nas.py`（**只读**：不分配模型、
不建索引、不改配置）

运行方式：

```bash
ACCEPTANCE_BASE=http://192.168.2.4:9100 \
ACCEPTANCE_TOKEN=<管理员会话 token> \
.venv/bin/python scripts/acceptance_semantic_search_nas.py
```

环境：NAS 自托管生产实例（`fnos`，`/vol1/1000/docker/platform-api/src`），
升级前 `v1.0.36` → 升级后 `v1.0.37`，镜像摘要：

- `ghcr.io/ly1713/platform-api:v1.0.37` → `sha256:f8859688a21f9a18fd1b403d1d8774a8a2bb71e92659117f4d3365348a1ac317`
  （`org.opencontainers.image.revision=12f574950496c0e8ddda405ecd6509cae5ccb7df`）
- `ghcr.io/ly1713/platform-api-updater:v1.0.37` → `sha256:b33f53cbca532fdad39df7889544b3bd5fa0db535d3768e1cc4cd1b4222f2dd3`
  （同上 revision）

本目录产物 `report.json`（**29 项检查全 PASS**）与 9 张截图。

## 升级步骤与结果

```text
cd /vol1/1000/docker/platform-api/src
PLATFORM_VERSION=v1.0.37 PLATFORM_UPDATER_VERSION=v1.0.37 docker compose --profile updater pull
PLATFORM_VERSION=v1.0.37 PLATFORM_UPDATER_VERSION=v1.0.37 docker compose --profile updater up -d
# 把 .env 的 PLATFORM_VERSION / PLATFORM_UPDATER_VERSION 钉到 v1.0.37（原值 v1.0.36，已备份 .env.bak-*）
```

- 3 个容器全部 `Up`（api healthy / updater healthy / worker running），镜像均为 `v1.0.37`。
- `/api/system/version`：

```json
{"app_version":"v1.0.37","git_commit":"12f574950496c0e8ddda405ecd6509cae5ccb7df",
 "build_time":"2026-12-15T06:41:54Z","version_source":"release_image",
 "db_revision":"0040","db_head":"0040","db_in_sync":true}
```

- 升级日志（api / worker）无 error / exception / traceback，无 5xx。
- 生产库状态未被验收改动：`model_assignment` 仍只有 `cover_classify/prefilter/text_analysis`
  （=32）与空的 `video_understanding`，没有 embedding/reranking 行；`asset_embedding` 0 行
  （生产素材 10100 条，索引需要按次调用付费的嵌入模型，留给用户自己决定何时建）。

## 验收覆盖（真实浏览器事件，只读）

| 段 | 验的是什么 | 结果 |
|----|-----------|------|
| 0 | 版本是 `v1.0.37`、`db_revision=0040`、`db_in_sync=true` | PASS |
| 1 | `GET /api/semantic/status` 200，字段齐全（`ready/asset_total/indexed/missing/reason`）；未配置时 `reason` = 「还没有指定嵌入模型：去「模型接入 → 工作分配」给「语义检索」选一个，然后在素材库点「建立索引」」 | PASS |
| 2 | 工作分配页出现「素材库检索」分组 + 「语义检索（向量）」「搜索结果重排」两张卡片，`.role-note` 写清作用（嵌入卡说「按意思搜」+「露营踩坑」例子 + 「标题 + 转录」；重排卡说「它只是二审，不是前提」） | PASS |
| 3 | **旧库能力维度回填生效**：真实展开下拉，嵌入槽位只列 `['qwen3-embedding-8b']`，重排槽位只列 `['qwen3-reranker-8b']`（升级前 NAS 库里的这两行 capabilities 只有旧探针的 `text/json`，不回填的话下拉会是空的）。只展开读取、不点选、不保存 | PASS |
| 4 | 未配置时素材库顶部（y=163，首屏内）显示「按意思搜 · 未启用」状态条，解释「配一个嵌入模型后，这里可以用大白话找素材：…标题 + 转录文字…」，有「去「模型接入」配置」按钮，真实点击跳到 `#/models` | PASS |
| 5 | `POST /api/semantic/search`（未配模型）回 409 而非 500，文案指向「模型接入 → 工作分配」；浏览器把它记成 console error，单独记在 `expected_409_console` | PASS |
| 6 | 回归：`/#/assets`、`/#/models`、`/#/pipeline`、`/#/followed-creators` 正常渲染；5 个关键接口全部 200（`/api/system/version`、`/api/assets?limit=1`、`/api/model-access/assignments`、`/api/jobs?limit=1`、`/api/semantic/status`） | PASS |
| 7 | 390px 窄屏无横向溢出（overflow=0），语义搜索条仍在 | PASS |
| 收尾 | 无 console error / page error / 5xx；`known_avatar_errors` 0 条 | PASS |

截图对照：

- `nas-models-retrieval-group.png` — 工作分配页「素材库检索」分组与两张卡片（含说明文字、已保存状态）
- `nas-models-embedding-dropdown.png` / `nas-models-reranker-dropdown.png` — 下拉只列对应能力型号
- `nas-assets-semantic-idle.png` — 素材库「按意思搜 · 未启用」状态条（解释 + 跳转按钮）
- `nas-assets.png` / `nas-models.png` / `nas-pipeline.png` / `nas-followed.png` — 其它页面回归
- `nas-assets-semantic-narrow.png` — 390px 窄屏

## 如实记录的非缺陷现象与未验证项

- **console 里的 1 条 409**：脚本为验证「未配置时搜索回可执行的 409」主动调了一次
  `/api/semantic/search`，浏览器记成 console error，归到 `expected_409_console`。
- **验收脚本的等待方式**：生产首页会建立常驻 SSE `/api/events/stream`，`networkidle`
  永远等不到；脚本改为 `domcontentloaded` + 固定等待（和开发实例脚本同样处理）。
- **未在生产配置模型 / 未建索引 / 未跑真实搜索**：这三步会改动用户生产配置并触发
  10100 条素材的付费嵌入调用，按计划不在 NAS 上做；完整的「配置 → 建索引 → 搜索 →
  退出」链路在开发实例的真实浏览器验收里覆盖（见 `2026-12-15-semantic-search/`，41 项 PASS）。
- **验收用临时管理员 token** 验收后已通过 `POST /api/auth/logout` 注销。
