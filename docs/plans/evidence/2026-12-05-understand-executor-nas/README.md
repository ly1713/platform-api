# P7 · NAS 验收：**未执行**（基线已量，卡在发版）

## 结论先说

设计稿 P7 的门槛（「真实数据上重复执行两次确认净变化为零」）**这一轮没做**，
原因是它在设计里就写明「发布后按既有硬规则」：NAS 上跑的是 `v1.0.22`，而本轮改动
（执行方开关、跳过语义、外派通道）全部还没发版。要验就得先发版，而发版需要用户
明确确认——没有确认就不发，这是仓库的硬规则，不是我偷懒。

所以总账 `EXEC-11` 保持 `[ ]`，关闭记录里也写的是「等 P7」。

## 已经量的基线（只读，未改 NAS 任何数据）

`baseline.txt`，采集于 2026-12-05，NAS 运行 `v1.0.22`（`db_revision=0036`，`db_in_sync=true`）：

| 指标 | 值 |
|---|---|
| `understand_video` 失败 job | **292**（封面判类缺模型 158 / 缺 Base URL 119 / 上游 502 15） |
| `media_asset` 里 `video_file` 非空且 `deleted_at is null` 的素材 | 9279（其中 `understand_status=error` 13、`pending` **9253**） |
| `video_understanding` 行 | 13 |
| `pipeline_step`（`understand_video`） | `waiting_prerequisite` 207 / `error` 173 |
| `model_assignment` | `video_understanding` 1、`cover_classify` 1、`text_analysis` 1 |
| `system_setting` 中 `understand%` | **一条都没有**（说明执行方开关确实还没发到 NAS） |

那 9253 条 `pending` 正是本条要治的形态：界面显示「排队中」，队列里却没有对应 job。
发版后它应该变成「已跳过 + 原因」而不是继续挂着。

## 为什么「净变化为零」不能用总数下降来判

历史失败行不会因为修好而消失，292 条会一直在库里。判定标准是**不再新增**：
发版后对同一素材重复触发两次理解，`job_queue`（`understand_video` 且 `status='error'`）、
`media_asset.understand_status`、`video_understanding` 三处的行数与字段都不动。
拿「292 → 0」当证据就是自欺，设计稿 §12 已经写明这一点。

## 发版后要跑的命令（照抄即可）

```bash
# 1. 更新到新版本（用户确认版本号后）
ssh fnos 'cd <deploy dir> && PLATFORM_VERSION=<ver> docker compose --profile updater pull \
  && PLATFORM_VERSION=<ver> docker compose --profile updater up -d'
curl -s http://<nas>:9100/api/system/version   # app_version / db_in_sync / db_revision

# 2. 两次重复执行 + 三处计数对比
ssh fnos 'docker exec platform-api-db-1 psql -U platform -d platform -At -F"|" -c "
  select count(*) from job_queue where job_type=''understand_video'' and status=''error'';
  select coalesce(nullif(understand_status,''''),''<empty>'')||''|''||count(*) from media_asset group by 1;
  select count(*) from video_understanding;"'

# 3. 真浏览器：设置 → 视频理解 → 三个选项；素材详情「已跳过」为中性色
```

需要 NAS 管理员口令的步骤不在本文件里记录（凭据不进仓库）。
