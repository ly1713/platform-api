"""清掉队列里的失败任务（「一键清除」）。

处理队列页的失败任务会一直堆着。用户想清干净，但这里有三条不能踩的线：

1. **不物理删除任务行。** ``pipeline_step.job_id`` / ``task_log.job_id`` /
   ``alert.job_id`` 都指向它。删行要么被外键拦住，要么触发
   ``ON DELETE SET NULL``，把「哪一步失败了」这条线索一起抹掉。所以这里把
   状态改成 ``dismissed``：界面上消失、统计里不再算失败，但「为什么失败」还留
   在库里，事后能查。
2. **不能留下一条没人能再处理的活。** 把任务从队列里清掉之后，任务所代表的
   那件事如果还挂着「进行中」，worker 和素材页都会以为它还在跑。因此清除时
   要把对应的业务状态一起收尾（见 ``_settle_business_state``）——这正是「清掉
   失败任务」和「掩耳盗铃」的区别。
3. **正在跑的不许清。** 只处理 ``error``。排队中的清掉会让本轮同步/下载凭空
   消失，运行中的更危险（worker 还在写）。

清除之后用户想重做，走的是**按素材重新发起**（素材详情里的「重新转录 / 重新
理解 / 重新拆解」），不是「把这条失败任务复活」。所以这里的动作是单向的，
``dismissed`` 不会再被重试接口捡起来。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.events import publish
from app.models import (
    Alert,
    CrawlRun,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    SyncRun,
)

# 一次最多清多少条。与批量重试同样的分片思路：不把无上限的一批塞进一个事务。
_CLEAN_BATCH = 500
_CLEAN_REASON = "任务已被清理（用户在处理队列里清除失败任务）"


def _settle_business_state(
    db: Session, job: JobQueue, *, reason: str = _CLEAN_REASON
) -> dict:
    """把任务代表的业务状态收尾，别让「已清掉」的东西还显示成在跑。

    只碰**明显由这条任务驱动**的状态；拿不准的一律不动（宁可留一条待收拾的
    业务记录，也不要在用户没要求的情况下改写业务数据）。
    """
    touched: dict[str, int] = {}
    payload = job.payload or {}
    reason = reason or _CLEAN_REASON

    # 同步：SyncRun 停在 running 的话，同步历史里会永远挂一条「执行中」。
    sync_rows = db.scalars(
        select(SyncRun).where(SyncRun.job_id == job.id, SyncRun.status == "running")
    ).all()
    for run in sync_rows:
        run.status = "error"
        run.error = reason
        run.finished_at = datetime.utcnow()
        run.heartbeat_at = None
    if sync_rows:
        touched["sync_run"] = len(sync_rows)

    # 采集：CrawlRun 同理；已删除任务时 run 可能随后被级联删除，但先收尾可避免
    # 调用方在删除前观察到一个「执行中」的残影。
    crawl_rows = db.scalars(
        select(CrawlRun).where(CrawlRun.job_id == job.id, CrawlRun.status == "running")
    ).all()
    for run in crawl_rows:
        run.status = "error"
        run.error = reason
        run.finished_at = datetime.utcnow()
        run.heartbeat_at = None
    if crawl_rows:
        touched["crawl_run"] = len(crawl_rows)

    # 工作流步骤：这条任务对应的那一步标成 error，并把 run 的状态跟着收尾，
    # 否则素材页的进度条会一直停在「执行中」。
    steps = db.scalars(select(PipelineStep).where(PipelineStep.job_id == job.id)).all()
    run_ids: set[int] = set()
    for step in steps:
        if step.status in ("running", "queued", "ready"):
            step.status = "error"
            step.error = (step.error or reason)[:512]
            step.finished_at = datetime.utcnow()
        run_ids.add(step.run_id)
    if steps:
        touched["pipeline_step"] = len(steps)
    from app.services.workflow_engine import _refresh_run_status  # 同模块内部收尾逻辑

    for run_id in run_ids:
        run = db.get(PipelineRun, run_id)
        if run is not None:
            _refresh_run_status(db, run)

    # 下载：素材停在「下载中」会一直转圈，且挡住后续补下载判定。
    if job.job_type == "download":
        asset_id = payload.get("asset_id")
        if asset_id is not None:
            asset = db.get(MediaAsset, int(asset_id))
            if asset is not None and asset.download_status in ("pending", "running", "downloading"):
                asset.download_status = "error"
                asset.error = (
                    "下载任务已被清理（用户在处理队列里清除失败任务）"
                    if reason == _CLEAN_REASON
                    else reason
                )
                asset.updated_at = datetime.utcnow()
                touched["media_asset"] = 1

    # 告警：任务都没了，挂在它上面的告警不该还亮着。
    alerts = db.scalars(
        select(Alert).where(Alert.job_id == job.id, Alert.status.in_(("active", "acknowledged")))
    ).all()
    now = datetime.utcnow()
    for row in alerts:
        row.status = "resolved"
        row.resolved_at = now
    if alerts:
        touched["alert"] = len(alerts)

    return touched


def dismiss_jobs(
    db: Session,
    jobs: list[JobQueue],
    *,
    reason: str = _CLEAN_REASON,
    fill_error: bool = False,
    commit: bool = True,
) -> dict:
    """把明确失效的任务行统一置为 ``dismissed`` 并收尾业务状态。

    与 ``dismiss_failed`` 的「清用户可见的失败任务」不同，这里是**所属对象被删除时
    取消其排队中/运行中的任务**（例如删除关键词采集任务）。任务行同样不物理删除：
    历史日志/告警仍指向它；清掉 dedup_key 后同一个业务主键将来可以重新投递。
    ``fill_error=True`` 时把取消原因记进原本为空的 ``error``；已有失败原因保留。
    """
    reason = reason or _CLEAN_REASON
    dismissed: list[int] = []
    by_type: dict[str, int] = {}
    settled: dict[str, int] = {}
    for job in jobs:
        if job.status == "dismissed":
            continue
        for key, count in _settle_business_state(db, job, reason=reason).items():
            settled[key] = settled.get(key, 0) + count
        job.status = "dismissed"
        publish(
            "job_status",
            {"job_id": job.id, "job_type": job.job_type, "status": "dismissed"},
            db=db,
        )
        job.dedup_key = None
        job.locked_at = None
        job.heartbeat_at = None
        if fill_error and not (job.error or "").strip():
            job.error = reason[:2000]
        dismissed.append(job.id)
        by_type[job.job_type] = by_type.get(job.job_type, 0) + 1
    if commit:
        db.commit()
    return {
        "dismissed": len(dismissed),
        "job_ids": dismissed,
        "by_type": by_type,
        "settled": settled,
    }


def dismiss_failed(
    db: Session,
    *,
    job_type: str | None = None,
    batch_size: int = _CLEAN_BATCH,
) -> dict:
    """把所有 ``error`` 任务清出队列。返回清了哪些、连带收尾了什么。

    ``job_type`` 给定时只清这一类（例如只清“视频理解”的失败）。
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    dismissed: list[int] = []
    by_type: dict[str, int] = {}
    settled: dict[str, int] = {}
    last_id = 0
    while True:
        stmt = (
            select(JobQueue)
            .where(JobQueue.status == "error", JobQueue.id > last_id)
            .order_by(JobQueue.id)
            .limit(batch_size)
        )
        if job_type:
            stmt = stmt.where(JobQueue.job_type == job_type)
        jobs = db.scalars(stmt).all()
        if not jobs:
            break
        last_id = jobs[-1].id
        result = dismiss_jobs(db, jobs, commit=False)
        dismissed.extend(result["job_ids"])
        for key, count in result["by_type"].items():
            by_type[key] = by_type.get(key, 0) + count
        for key, count in result["settled"].items():
            settled[key] = settled.get(key, 0) + count
        db.commit()
    return {
        "dismissed": len(dismissed),
        "job_ids": dismissed,
        "by_type": by_type,
        "settled": settled,
    }


def counts_by_type(db: Session) -> dict[str, int]:
    """各类还剩多少条失败任务（给确认弹窗说清「要清的是哪些」）。"""
    from sqlalchemy import func

    rows = db.execute(
        select(JobQueue.job_type, func.count())
        .where(JobQueue.status == "error")
        .group_by(JobQueue.job_type)
    ).all()
    return {str(job_type): int(count) for job_type, count in rows}


__all__ = ["dismiss_failed", "dismiss_jobs", "counts_by_type"]
