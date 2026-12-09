# worker 分车道：转录/视频理解不再饿死采集 —— v1.0.34 NAS 验收

- 时间：2026-12-09 05:37（镜像构建）→ 06:04–06:07（NAS 升级与真机验证）
- 版本：v1.0.34（`git_commit=d093eda29deb9974bfbad3dbc148889aa97059cf`）
- 起因：用户原话「**转录任务与采集这种分开计算不能合并**」。前置现象是 2026-12-09
  在 NAS 上点「立即采集」什么都不发生，队列里的 crawl 一直是 `queued`。

## 症状与两层根因

**症状**：`worker_concurrency=2`，两条 `transcribe` 各跑近两小时，两个槽全被占住，
此后的 `crawl` / `download` / `fetch_comments` / `sync` 一条都领不到。

**第一层**：`queue.claim` 的 `order_by(priority, id)` 只在**已经拿到行之后**排序。
槽位不空时压根不会去领，所以给 crawl 提高优先级毫无用处。

**第二层（更隐蔽）**：`transcribe_parallel` 默认 1，转录任务在 `asyncio.to_thread`
里等 whisper 的 `threading.Semaphore`。于是两个「正在跑」的转录槽里有一个其实什么
都没干、只在等锁，却同样占着池子。**光调大 `worker_concurrency` 不解决**——加上的
新槽还是会被转录抢走。

## 判据：用 NAS 实测耗时分组，不是拍脑袋

`job_queue` 里 `status IN ('done','dismissed')` 且 `locked_at IS NOT NULL` 的真实统计
（2026-12-09 采于 NAS 生产库）：

| job_type | 条数 | avg | max |
|---|---:|---:|---:|
| transcribe | 123 | **863s** | 7886s |
| understand_video | 71 | **317s** | 1059s |
| analyze | 1 | 49s | 49s |
| download | 531 | 23s | 416s |
| probe_model | 44 | 18s | 73s |
| fetch_comments | 430 | 14s | 139s |
| sync | 1290 | 12s | 239s |
| refresh_metrics | 4 | 3s | 8s |
| breakdown | 1 | 1s | 1s |

分界线取「平均十分钟以上」：只有 `transcribe`（14 分钟）和 `understand_video`
（5 分钟）进长任务车道。`download` 的 max 到过 416s，但平均只有 23s，**必须留在
短任务车道**——否则一次大批量同步又会把采集堵在后面。

代码：`app/domain/jobs.py`（`HEAVY_JOB_TYPES` / `lane_of` / `job_types_for_lane`）。

## 车道是「领取范围」的划分，不是执行顺序的划分

```python
# app/workers/runner.py
job = queue.claim(db, job_types=job_types)   # 每条循环只在自己的类型集合里领活
```

两条车道各有独立的槽位计数（`PLATFORM_WORKER_HEAVY_SLOTS` /
`PLATFORM_WORKER_LIGHT_SLOTS`，默认 1 / 3），长任务占满不影响短任务领取，反之亦然。
同车道内仍按 `priority, id` 排序。

不按「每个 job_type 一条车道」的原因写在 `jobs.py` 的注释里：那等于给 11 种任务
各开一个池，CPU/内存摊成十几份，8 核 NAS 上反而全都慢。

**老的 `PLATFORM_WORKER_CONCURRENCY` 没被丢掉**：如果两条新车道都没配、但配了旧键，
`lane_slots()` 会按 1:(total-1) 分摊并保证各至少 1 个槽。存量用户写了
`PLATFORM_WORKER_CONCURRENCY=4`，升级后仍是合计 4 个槽，不会悄悄变成 1。
`test_legacy_concurrency_is_split_not_dropped` 就是钉这条的。

## 单元测试与变异验证

`tests/test_worker_lanes.py` 15 条 + `tests/test_deployment_contract.py::
test_compose_passes_lane_slots_to_worker` 1 条。直系回归用例：

```python
def test_crawl_claimable_while_transcribe_queue_is_backed_up(session):
    for i in range(8):
        _enqueue(session, "transcribe", priority=120, key=f"t{i}")
    _enqueue(session, "crawl", priority=100, key="c1")
    claimed = queue.claim(session, job_types=job_types_for_lane(LANE_LIGHT, HANDLERS))
    assert claimed is not None, "长任务堆满时，采集仍然必须能领到"
    assert claimed.job_type == "crawl"
```

四次变异验证（都是「改坏 → 必须变红 → 恢复 → 全绿」）：

| 变异 | 预期 | 实际 |
|---|---|---|
| `_start_lane_loops` 给两条车道都传 `list(HANDLERS)` | 池子又合回去，必须红 | 红（车道类型清单断言咬住） |
| `job_types_for_lane` 返回全部类型（无视 lane） | 跨车道领取 | 红（`test_light_lane_never_grabs_a_transcribe` 等） |
| `lane_slots()` 忽略旧的 `worker_concurrency` | 存量用户从 4 槽掉到 1 槽 | 红（`test_legacy_concurrency_is_split_not_dropped`） |
| compose 漏掉 `PLATFORM_WORKER_*_SLOTS` 透传 | 用户改了 `.env` 却不生效 | 红（`test_compose_passes_lane_slots_to_worker`） |

> 其中「起出来的循环数量对不对」一开始是弱断言——变异下只挂在赋值上，没挂在类型
> 清单上，已改成逐车道断言「长任务车道不该领采集 / 短任务车道不该领转录」后重跑确认。

## v1.0.34 NAS 真机验证

升级后版本与环境（`.env` 已 pin）：

```
{"app_version":"v1.0.34","git_commit":"d093eda29deb9974bfbad3dbc148889aa97059cf",
 "db_revision":"0039","db_head":"0039","db_in_sync":true}
PLATFORM_VERSION=v1.0.34
```

worker 自己的启动日志（生产容器 `platform-api-platform-worker-1`）：

```
2026-12-09 06:04:16,780 INFO platform.worker worker 启动，车道：长任务 1 槽
（transcribe, understand_video），短任务 3 槽（analyze, breakdown, crawl, delete_asset,
download, fetch_comments, probe_model, refresh_metrics, sync）
```

### 现场正好是原来的故障场景

验证时 NAS 队列自然处于原 bug 的形态：**3 条 `transcribe` 在跑**（长任务车道 1 个
槽在真跑，另外 2 条挂在 whisper 锁上），**同时 3 条 `sync` 在跑**（短任务车道 3 个
槽全部在用）。这在旧版是不可能的——总共只有 2 个槽，且全被转录占住。

在这个状态里通过 MCP 建了真实采集任务，时间线（job 3143）：

```
06:06:05 job3143=queued
06:06:11 job3143=running
06:06:17 job3143=done      ← 6 秒
```

结果落库：

```
 id | task_id | job_id | status  | fetched | added
----+---------+--------+---------+---------+-------
 13 |      15 |   3143 | success |       3 |     3

  id   | external_id  |                                title
-------+--------------+----------------------------------------------------------------------
 10014 | BV1qeaGz8EZ2 | 基于深度学习的车道线检测项目实战，全流程详解
 10015 | BV1K5411m7bd | 低成本不靠谱视觉自动驾驶:可行驶区域+目标检测+车道线检测+单目深度估计
 10016 | BV18VX5BsEX7 | YOLOv8+OpenCV的车道线检测、仿HUD车距识别可视化效果展示
```

对比：旧版里这条 job 会一直 `queued`，直到那条约两小时的转录结束。

## 收工清场

验证产生的数据已全部删除，NAS 回到干净状态：

```
DELETE 3   -- content_metric_snapshot
DELETE 3   -- content_item (source_kind='crawl' AND source_id=15)
DELETE 1   -- crawl_run (task_id=15)
DELETE 1   -- crawl_task (id=15)
DELETE 1   -- job_queue (id=3143)

 t | r | c
---+---+---
 0 | 0 | 0
```

临时探针文件（本地 `/tmp/lane_probe.py`、NAS 同路径、worker 容器内 `/tmp/lp.py`、
`/tmp/acc_crawl_only_worker.py`）同步清理。

## 没验到的部分（不许当已验）

- **长任务车道本身没有在 v1.0.34 上跑过一次成功的转录**。验证的是「转录占着槽时采集
  照样能跑」，不是「转录在新版里能跑通」。转录在 NAS 上长期失败是另一条独立问题，
  本次未触碰。
- `understand_video` 只是被分进了长任务车道（按实测耗时），**没有真机跑过一次**。
- 并发上调后的资源压力（内存/CPU/whisper 线程）只在默认 (1,3) 下观察过；把
  `PLATFORM_WORKER_LIGHT_SLOTS` 调大时的表现未测。
- 只在 bilibili 采集链路上验证；douyin / xhs / kuaishou / zhihu 未跑。
