# 「一键清除失败任务」· 真机验收证据

对应总账条目 `UI-20`（`docs/known-issues.md`）。

验收脚本：`platform-api/scripts/acceptance_queue_cleanup.py`
本目录产物：`report.json`（**29 项检查全 PASS**）+ `qc-01`…`qc-04` 截图。

## 守的是什么

用户的原话：「那个失败的有没有一键清除」。

所以这不是"界面上多了一个按钮"的验收。这个动作**不可逆**，最容易做错的地方不是
能不能清掉，而是**清完之后留下的烂摊子**，以及反过来——清得太狠。要证明四件事：

1. 按钮真的在、真的**按类型报数**（不是只报一个总数就让人点）；
2. 点「取消」什么都不发生（不可逆动作必须先能反悔）；
3. 点「清除」后：失败数归零、默认列表里再也看不到，但
   **任务行还在库里、`error` 原文一字未变**；
4. 清掉的任务所驱动的业务状态被一起收尾，不能留下「任务没了、界面还在转圈」。

全部用真实鼠标事件驱动，断言以**后端读回的值**为准，不看前端自己怎么显示。

## 隔离实例怎么起的

| 组件 | 取值 |
|---|---|
| 数据库 | `platform_accept`（`pg_dump` 克隆自 dev），PG `127.0.0.1:5433` |
| API | `127.0.0.1:9321`，`PLATFORM_SUBSCRIPTION_SCAN_INTERVAL=0`、`PLATFORM_ACCOUNT_CHECK_INTERVAL=0` |
| worker | `python -m app.workers.runner` |
| 前端 | vite `127.0.0.1:5174`，`VITE_API_TARGET=http://127.0.0.1:9321` |
| 数据目录 | `/tmp/xsai-accept-data`（**必须**先把真 `data/secret.key` 拷进去） |

## 实测数字（全部来自 report.json）

| 项目 | 值 |
|---|---|
| 开跑前 | `error=79`、`done=50`、`dismissed=0` |
| 预览接口 | `total=79`，`by_type={下载素材:33, 抓取评论:16, 同步收藏:13, 视频理解:11, 语音转文字:2, AI 分析:2, 关键词采集:2}` |
| 按钮文本 | `清除失败（79）` |
| 确认框正文 | `将清除 79 条失败任务：下载素材 33 条、…；任务记录本身保留，失败原因仍可回查。` |
| 确认按钮 | `清除 79 条` |
| 点「取消」后 | `error=79`（一条没少） |
| 点「清除」后 | `error=0`、`dismissed=79`、`default_statuses=["done"]` |
| 界面徽标集合 | `["已完成"]`（「失败」行消失） |
| 样本任务 | id=144，`status="dismissed"`，`error` 仍为 `open() got an unexpected keyword argument 'metadata_errors'` |
| 连带收尾 | 提示语 `已清除 79 条失败任务；同时收尾了加工步骤 1 条、告警 1 条` |
| 已完成素材 | 27 条，清理前后签名完全一致 |

`console_errors=0 page_errors=0 api_5xx=0`。

## 为什么是 `dismissed` 而不是删行

`pipeline_step.job_id`、`task_log.job_id`、`alert.job_id` 三个外键都是 `ON DELETE SET NULL`。
物理删除任务行会把「这条任务是怎么失败的、跑过几次、关联哪条素材」的追踪链一起抹掉。
标成 `dismissed` 同样能让它从界面消失，但失败原因留在库里，事后还能回查。

`dedup_key` 会一并置空，但那是**卫生清理，不是「能重新投递」的原因**：
`queue.enqueue` 的去重查询只认 `status IN ('queued','running')`，一行变成 `dismissed`
就已经不在视野里了。删除验证能区分这两者——

- 把 `job.status = "dismissed"` 改回 `"error"`（等于「清了个寂寞」）→ **5 条测试失败**；
- 只去掉 `job.dedup_key = None` → **一条都不失败**。

所以别把功劳记在 dedup_key 上。这个区别是一条测试名写错才暴露出来的：
它原来叫 `test_dedup_key_is_released_so_the_same_work_can_be_enqueued_again`，
名字把因果说反了，已改名为 `test_the_same_work_can_be_enqueued_again_after_cleanup`
并在断言里把「活跃身份唯一、历史尾巴不占坑」这条真正该守的语义单独测出来。

## 回归

- `tests/test_queue_cleanup.py` → **12 passed**（覆盖：只清 `error`、排队中/已完成不动、
  失败原因留存、`dedup_key` 释放后可重新入队、`sync_run` 收尾、`pipeline_step` 收尾、
  卡住的下载素材标 error、已完成素材不动、告警 resolved、按类型过滤、预览数=清除数、幂等）；
- `tests/test_pipeline_cleanup_routes.py` → **3 passed**（路由进了 OpenAPI、
  不被 `/jobs/{job_id}` 抢走、`job_type` 参数可选）；
- 全量 `.venv/bin/python -m pytest -q` → **1710 passed, 2 skipped**；
- `cd web && npm run typecheck` 通过；`scripts/generate_api_types.py --check` → `API types are up to date`。

## 一个坑记下来

`tests/test_pipeline_cleanup_routes.py` 最初版本 `importlib.reload(app.db)` + `reload(app.main)`，
结果把**同一个 pytest 进程里后面的所有测试**污染成 `no such table`——单独跑绿、全量跑
144 failed / 171 errors。改成只读已注册的路由表（`app.openapi()["paths"]`）后消失。
测试之间不许互相影响，这个教训比那段断言本身更值钱。
