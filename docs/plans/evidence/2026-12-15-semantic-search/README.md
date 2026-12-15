# 嵌入 / 重排模型可配置 + 素材库「按意思搜」· 验收证据

验收脚本：`platform-api/scripts/acceptance_semantic_search_ui.py`
运行方式：

```bash
ACCEPTANCE_BASE=http://127.0.0.1:5173 \
ACCEPTANCE_TOKEN=<管理员会话 token> \
.venv/bin/python scripts/acceptance_semantic_search_ui.py
```

环境：开发实例（FastAPI `platform-api-dev.service` 127.0.0.1:9100 + Vite 5173）、
PG 容器 `platform-pg-dev`(5433)、开发库 76 条素材；本目录产物 `report.json`
（**41 项检查全 PASS**）与 10 张截图。

## 用户问题 → 这次改了什么

用户原来在「工作分配」页看不到嵌入/重排模型，也不知道它们是干什么的。三处原因：

1. **检索类槽位被过滤掉了**——`ModelAccess.vue` 的 `processingAssignments` 只渲染
   加工类工作类型，`RETRIEVAL_WORK_TYPES = ("embedding", "reranking")` 在可见列表之外。
2. **没有调用方**——`semantic_search.py` 有协议层（`/v1/embeddings`、`/v1/rerank`）但没有
   索引、没有搜索接口、没有界面入口，配了也看不到效果。
3. **说明文字缺失**——卡片只有名字和下拉框，没有说「这个模块是干什么的」。

对应改动：

- **模型可配置**：`模型接入 → 工作分配` 新增「素材库检索」分组，两张卡片
  「语义检索（向量）」「搜索结果重排」，卡片上有 `.role-note` 说明各自动什么；
  每张卡片可在「指定模型 / 不用」间切换；候选下拉只列出具备 `embedding` / `rerank`
  能力的型号（`app/services/model_probe.py` 的目录能力表 + 导入时写入）。
- **可用的语义搜索**：新表 `asset_embedding`（float32 向量，余弦相似度，按
  `(asset_id, model_key)` 唯一、`content_hash` 判过期）；`embed_assets` 队列任务分批
  把素材的「标题 + 转录文字」向量化；`/api/semantic/status|search|index`；
  素材库顶部新增「按意思搜」状态条（未配置时是解释 + 去模型页按钮，配好后是输入框 +
  「已索引 N / 共 M 条」）；搜索返回**与列表同一种完整卡片**（可播放/详情/勾选），
  卡片带「相关度」、结果旁写明 `向量召回 … → 重排 …`；退出恢复正常列表。
- **重排的稳定性修复（真机探测发现的真实缺陷）**：一次把 20~60 条候选送给本地
  `qwen3-reranker-8b`（GPU 显存剩 ~100MB）会直接 `502 CUDA OOM`。改为每批 10 条、
  每条文档截断到 512 字、召回上限 120（`RERANK_BATCH_SIZE` / `RERANK_MAX_CHARS` /
  `RECALL_MAX`）；实测 50 条 7~10 秒零失败。展示的相关度改用重排分（而不是向量余弦），
  否则用户会看到两套量纲并排。

## 验收覆盖（真实浏览器事件）

| 段 | 验的是什么 | 结果 |
|----|-----------|------|
| 0 | 基线：语义检索未启用（`ready=false, indexed=0, missing=76`） | PASS |
| A | 工作分配页有「素材库检索」分组 + 两张槽位卡片 + 卡片写清作用 | PASS |
| B | 未配时素材库是「未启用」+ 解释用途 + 「去模型接入配置」真实点击跳到 `#/models`；`POST /api/semantic/search` 回 409（非 500）且文案指向配置处 | PASS |
| C | **在页面上真实点击**：点「指定模型」→ 展开下拉 → 断言下拉只有 `qwen3-embedding-8b` / `qwen3-reranker-8b` → 点中 → 点「保存」；接口读回两个槽位 `primary_model_id` 生效 | PASS |
| C+ | 排队 `/api/semantic/index {all:true}`，worker 建索引到 `indexed=76 / missing=0` | PASS |
| D | 素材库显示「按意思搜」+「已索引 76 / 76 条」+ 用法示例 | PASS |
| E | 真实键盘输入「露营装备怎么选」+ 回车：返回 60 张完整卡片，页头「找到 60 条 · 按相关度排序」，首条是 `露营新手必看：装备清单大公开`，卡片有「相关度」，`.sem-how` = `向量召回 qwen3-embedding-8b → 重排 qwen3-reranker-8b` | PASS |
| F | 真实点击「退出语义搜索」→ 页头回「共 76 条」、分页条回来 | PASS |
| G | 390px 窄屏无横向溢出、搜索条仍在 | PASS |
| 收尾 | 无 console error / page error / 5xx | PASS |

截图对照：

- `models-retrieval-group.png` — 「素材库检索」分组两张卡片（含说明文字）
- `models-embedding-dropdown.png` / `models-rerank-dropdown.png` — 候选下拉过滤生效
- `models-retrieval-configured.png` — 界面保存后的「当前生效」
- `assets-semantic-idle.png` — 未启用态的解释与按钮
- `assets-semantic-ready.png` — 已启用态（已索引 76 / 76 条）
- `assets-semantic-typing.png` — 真实键入
- `assets-semantic-results.png` / `assets-semantic-cards.png` — 搜索结果完整卡片 + 相关度 + `向量召回 → 重排`
- `assets-semantic-narrow.png` — 390px 窄屏

## 如实记录的非缺陷现象

- **console 里的 28 条 422**：都是 `/api/media/avatars/<id>`——开发库模拟账号的
  头像地址指向解析不了的 `demo.example.com`，图片代理如实回 422。和本次改动无关，
  `report.json` 单独记在 `known_avatar_errors`，不计入 `console_errors`。
- **1 条 409 console**：脚本为验证「未配置时搜索回可执行的 409」主动调了一次
  `/api/semantic/search`，浏览器把它记成 console error，记在 `expected_409_console`。
- **搜索耗时**：本机到网关 `192.168.2.7:19000` 在嵌入/重排模型之间切换有冷启动，
  首次重排实测 37~115 秒（纯上游行为，非产品缺陷）；验收等待窗放到 240 秒。
- **基线恢复**：验收结束时两个槽位保持「已配置」（即可用状态）；设
  `ACCEPTANCE_RESTORE=1` 可把槽位恢复为开头基线。
