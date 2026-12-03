# v1.0.20 NAS 升级前基线

时间：2026-12-03（升级前）
NAS 现版本：`v1.0.19`（commit `4bf11d7`，`db_in_sync=true`，revision 0036）

## 数据量（用于升级后回归对比）

| 表 | 行数 |
|---|---|
| platform_account | 2 |
| content_item | 9399 |
| media_asset | 9266 |
| creator_profile | 749 |
| sync_run | 660 |
| job_queue | 1281 |
| ai_provider | 2 |
| ai_model | 44 |

> `sync_run` 从上一轮记录的 370 涨到 660，是正常同步任务在跑，不是数据损失。

## 模型能力现状（这就是 v1.0.20 要修的东西）

```
probe_status 分布:  failed=22  partial=10  passed=12
capabilities 来源:  probe/v2 = 127 条（全部）
```

**127 条能力，100% 是 v2 旧探针写下的结论，没有任何一条来自能力表。**
这就是 v1.0.19 引入的能力表在 NAS 上完全看不见的原因：
`capabilities_of()` 的「实测优先」规则让旧结论压在上面，能力表够不着。

原始快照：`before-models.psv`（44 行，`model_key|probe_status|capabilities`）

## 期望（升级后）

- `probe_status` 大部分变成 `catalogued`
- `capabilities` 里 `source` 出现 `catalog`
- `probe_error` 被清空
- 能力条数只增不减（**不允许出现能力被降级**）
