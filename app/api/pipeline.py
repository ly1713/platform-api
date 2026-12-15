"""处理队列 API（P3）。

- 队列视图：按状态/类型筛选任务。
- 重试失败任务。
- 队列概览：各状态计数（前端流水线视图用）。
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.core import queue, security
from app.db import get_db
from app.models import ContentItem, JobQueue, MediaAsset, TaskLog
from app.core.authz import Action, require

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])


@router.get("/jobs", response_model=list[schemas.QueueJob], dependencies=[Depends(require(Action.PIPELINE_READ))])
def list_jobs(
    db: Session = Depends(get_db),
    status: str | None = None,
    job_type: str | None = None,
    limit: int = Query(100, ge=1, le=300),
    offset: int = Query(0, ge=0),
):
    stmt = select(JobQueue)
    if status:
        stmt = stmt.where(JobQueue.status == status)
    else:
        # 「清除失败任务」把行标成 dismissed 而不是删掉（失败原因要留在库里），
        # 所以默认列表必须把它排除，否则用户清完发现任务还在，等于没清。
        stmt = stmt.where(JobQueue.status != "dismissed")
    if job_type:
        stmt = stmt.where(JobQueue.job_type == job_type)
    stmt = stmt.order_by(JobQueue.id.desc()).limit(limit).offset(offset)
    jobs = db.scalars(stmt).all()

    # 关联出「这个任务在加工哪条素材」，让队列页能用人话展示在做什么，
    # 而不是只看到一个孤零零的 id。（payload 里存的是 asset_id / content_id / task_id）
    asset_ids = {int(j.payload.get("asset_id")) for j in jobs if (j.payload or {}).get("asset_id")}
    content_ids = {int(j.payload.get("content_id")) for j in jobs if (j.payload or {}).get("content_id")}
    asset_titles: dict[int, str] = {}
    content_titles: dict[int, str] = {}
    if asset_ids:
        rows = db.execute(
            select(MediaAsset.id, ContentItem.title)
            .join(ContentItem, MediaAsset.content_id == ContentItem.id)
            .where(MediaAsset.id.in_(asset_ids), MediaAsset.deleted_at.is_(None))
        ).all()
        asset_titles = {aid: (title or "") for aid, title in rows}
    if content_ids:
        rows = db.execute(
            select(ContentItem.id, ContentItem.title).where(ContentItem.id.in_(content_ids))
        ).all()
        content_titles = {cid: (title or "") for cid, title in rows}

    out = []
    from app.core.ai_schedule import AI_JOB_TYPES, ai_schedule_status, get_ai_schedule

    schedule_status = ai_schedule_status(get_ai_schedule(db))
    ai_open = bool(schedule_status["is_open"])
    for j in jobs:
        payload = j.payload or {}
        title = ""
        if payload.get("asset_id") is not None:
            title = asset_titles.get(int(payload["asset_id"]), "")
        elif payload.get("content_id") is not None:
            title = content_titles.get(int(payload["content_id"]), "")
        out.append(
            {
                "id": j.id,
                "job_type": j.job_type,
                "status": j.status,
                "attempts": j.attempts,
                "max_attempts": j.max_attempts,
                "priority": j.priority,
                "error": j.error,
                "payload": payload,
                # 供队列页展示「在加工什么」
                "target_title": title,
                "created_at": j.created_at.isoformat() if j.created_at else None,
                "locked_at": j.locked_at.isoformat() if j.locked_at else None,
                "run_after": j.run_after.isoformat() if j.run_after else None,
                # AI 任务在时段外保留 queued；给队列页一个明确的“等待窗口”标记。
                "ai_schedule_held": bool(
                    j.job_type in AI_JOB_TYPES and j.status == "queued" and not ai_open
                ),
                "ai_next_open_at": schedule_status.get("next_open_at"),
                "ai_next_open_local": schedule_status.get("next_open_local"),
                "updated_at": j.updated_at.isoformat() if j.updated_at else None,
            }
        )
    return out


@router.get("/jobs/{job_id}", response_model=schemas.JobStatusOut, dependencies=[Depends(require(Action.PIPELINE_READ))])
def get_job(job_id: int, db: Session = Depends(get_db)):
    """轻量任务状态端点：手动操作提交后，前端只轮询这一条任务。"""
    job = db.get(JobQueue, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    payload = job.payload or {}
    run_id = None
    if job.job_type == "sync" and payload.get("subscription_id") is not None:
        from app.models import SyncRun

        run_id = db.scalar(
            select(SyncRun.id)
            .where(SyncRun.job_id == job.id)
            .order_by(SyncRun.id.desc())
            .limit(1)
        )
    elif job.job_type == "crawl" and payload.get("task_id") is not None:
        from app.models import CrawlRun

        run_id = db.scalar(
            select(CrawlRun.id)
            .where(CrawlRun.job_id == job.id)
            .order_by(CrawlRun.id.desc())
            .limit(1)
        )
    return {
        "id": job.id,
        "job_type": job.job_type,
        "status": job.status,
        "error": job.error,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "run_id": run_id,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


@router.get("/jobs/{job_id}/logs", response_model=schemas.JobLogsOut, dependencies=[Depends(require(Action.PIPELINE_READ))])
def get_job_logs(
    job_id: int,
    db: Session = Depends(get_db),
    limit: int = Query(200, ge=1, le=500),
    after_id: int = Query(0, ge=0),
):
    """Structured task timeline for one queue job.

    ``after_id`` makes the endpoint usable by a live task drawer without
    re-reading the whole history on every poll.
    """
    if db.get(JobQueue, job_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    rows = db.scalars(
        select(TaskLog)
        .where(TaskLog.job_id == job_id, TaskLog.id > after_id)
        .order_by(TaskLog.id)
        .limit(limit)
    ).all()
    return {
        "job_id": job_id,
        "logs": [
            {
                "id": row.id,
                "level": row.level,
                "message": row.message,
                "detail": row.detail or {},
                "actor": row.actor,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ],
    }


@router.get("/assets/{asset_id}", response_model=schemas.AssetWorkflow, dependencies=[Depends(require(Action.PIPELINE_READ))])
def get_asset_workflow(asset_id: int, db: Session = Depends(get_db)):
    """Expose the durable processing DAG for one asset.

    The UI uses this instead of inferring prerequisites from a single queue job;
    a step can legitimately be ``waiting_prerequisite`` with no job id yet.
    """
    from app.services.workflow_engine import public_status
    from app.services.storage_lifecycle import get_live_asset

    if get_live_asset(db, asset_id) is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    # An asset that has never entered the workflow is a valid empty state, not
    # a missing resource.  Returning ``null`` forced every caller to special
    # case the shape and made the UI dereference ``steps`` on legacy assets.
    return public_status(db, asset_id) or {
        "run_id": None,
        "asset_id": asset_id,
        "kind": "content_processing",
        "status": "not_started",
        "error": "",
        "created_at": None,
        "finished_at": None,
        "steps": [],
    }


@router.get("/summary", response_model=schemas.PipelineSummaryOut, dependencies=[Depends(require(Action.PIPELINE_READ))])
def queue_summary(db: Session = Depends(get_db)):
    """各 job_type x status 的计数，前端流水线视图用。"""
    rows = db.execute(
        select(JobQueue.job_type, JobQueue.status, func.count()).group_by(JobQueue.job_type, JobQueue.status)
    ).all()
    summary: dict[str, dict[str, int]] = {}
    for job_type, status, count in rows:
        summary.setdefault(job_type, {})[status] = count
    return summary


@router.get("/alerts", response_model=schemas.QueueAlertList, dependencies=[Depends(require(Action.PIPELINE_READ))])
def list_alerts(
    db: Session = Depends(get_db),
    status: str | None = None,
    limit: int = Query(100, ge=1, le=300),
):
    from app.services import alerts

    rows = alerts.list_alerts(db, status=status, limit=limit)
    return {
        "active": alerts.active_count(db),
        "alerts": [
            {
                "id": row.id,
                "kind": row.kind,
                "severity": row.severity,
                "status": row.status,
                "title": row.title,
                "message": row.message,
                "job_id": row.job_id,
                "job_type": row.job_type,
                "occurrences": row.occurrences,
                "first_seen_at": row.first_seen_at.isoformat() if row.first_seen_at else None,
                "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
            }
            for row in rows
        ],
    }


@router.post("/alerts/{alert_id}/acknowledge", response_model=schemas.AlertActionOut, dependencies=[Depends(require(Action.PIPELINE_MANAGE))])
def acknowledge_alert(alert_id: int, db: Session = Depends(get_db)):
    from app.services import alerts

    row = alerts.acknowledge(db, alert_id)
    if row is None:
        raise HTTPException(status_code=400, detail="告警不存在或已处理")
    return {"id": row.id, "status": row.status}


@router.post("/alerts/{alert_id}/resolve", response_model=schemas.AlertActionOut, dependencies=[Depends(require(Action.PIPELINE_MANAGE))])
def resolve_alert(alert_id: int, db: Session = Depends(get_db)):
    from app.services import alerts

    row = alerts.resolve(db, alert_id)
    if row is None:
        raise HTTPException(status_code=400, detail="告警不存在或已恢复")
    return {"id": row.id, "status": row.status}


@router.post("/alerts/acknowledge-group", response_model=schemas.AlertBulkOut, dependencies=[Depends(require(Action.PIPELINE_MANAGE))])
def acknowledge_alert_group(
    db: Session = Depends(get_db),
    kind: str | None = None,
    job_type: str | None = None,
):
    """把一组告警（同 kind + job_type）一次性确认。

    处理队列页按组展示告警，组级按钮必须走一个请求：让前端拿 78 个 id 挨个
    POST，慢不说，中途失败还会留下半组已确认的中间态。
    """
    from app.services import alerts

    return {"changed": alerts.acknowledge_many(db, kind=kind, job_type=job_type)}


@router.post("/alerts/resolve-group", response_model=schemas.AlertBulkOut, dependencies=[Depends(require(Action.PIPELINE_MANAGE))])
def resolve_alert_group(
    db: Session = Depends(get_db),
    kind: str | None = None,
    job_type: str | None = None,
):
    """把一组告警一次性关闭。

    这是「任务成功才会自动消失」之外唯一的手动出口：不再重试、也不会再成功的
    任务，它的告警否则会永远亮着。
    """
    from app.services import alerts

    return {"changed": alerts.resolve_many(db, kind=kind, job_type=job_type)}


@router.get("/ai-schedule", response_model=schemas.AiScheduleOut, dependencies=[Depends(require(Action.PIPELINE_READ))])
def pipeline_ai_schedule(db: Session = Depends(get_db)):
    """队列页展示的 AI 时段状态（与系统设置读写同一份配置）。"""
    from app.core.ai_schedule import ai_schedule_status, get_ai_schedule

    return ai_schedule_status(get_ai_schedule(db))


@router.post("/jobs/{job_id}/retry", response_model=schemas.AlertActionOut, dependencies=[Depends(require(Action.PIPELINE_MANAGE))])
def retry_job(job_id: int, db: Session = Depends(get_db)):
    job = queue.retry(db, job_id)
    if job is None:
        raise HTTPException(status_code=400, detail="任务不存在或不是失败状态，无法重试")
    from app.services.workflow_engine import retry_step

    retry_step(db, job)
    db.commit()
    return {"id": job.id, "status": job.status}


@router.get("/jobs/failed/preview", response_model=schemas.QueueCleanupPreviewOut, dependencies=[Depends(require(Action.PIPELINE_READ))])
def preview_failed_cleanup(db: Session = Depends(get_db)):
    """清除前的预览：一共多少条、分别是什么类型。

    放在确认弹窗之前，是因为「清除 N 条」如果不说清 N 是什么，用户没法判断要不要点。
    """
    from app.services.queue_cleanup import counts_by_type

    by_type = counts_by_type(db)
    return {"total": sum(by_type.values()), "by_type": by_type}


@router.post("/jobs/failed/cleanup", response_model=schemas.QueueCleanupOut, dependencies=[Depends(require(Action.PIPELINE_MANAGE))])
def cleanup_failed_jobs(db: Session = Depends(get_db), job_type: str | None = None):
    """一键清除失败任务：标成 ``dismissed``，并连带收尾它们驱动着的业务状态。

    与 ``retry-failed`` 的区别是**方向相反**：重试是让这些任务再跑一遍，清除是
    承认这一批不跑了。所以清除会把对应的同步记录、工作流步骤、素材下载状态一起
    收尾（否则任务没了、素材还显示「下载中」）。任务行不删，失败原因留在库里。
    """
    from app.services.queue_cleanup import dismiss_failed

    result = dismiss_failed(db, job_type=job_type)
    return {
        "dismissed": result["dismissed"],
        "by_type": result["by_type"],
        "settled": result["settled"],
    }


@router.post("/jobs/retry-failed", response_model=schemas.RetryAllOut, dependencies=[Depends(require(Action.PIPELINE_MANAGE))])
def retry_all_failed(db: Session = Depends(get_db), job_type: str | None = None):
    """批量重试所有失败任务。"""
    ids = queue.retry_failed(db, job_type=job_type)
    if ids:
        from app.models import PipelineStep
        from app.services.workflow_engine import retry_step

        rows = db.scalars(select(JobQueue).where(JobQueue.id.in_(ids))).all()
        for job in rows:
            if db.scalar(select(PipelineStep.id).where(PipelineStep.job_id == job.id)) is not None:
                retry_step(db, job)
        db.commit()
    return {"retried": len(ids)}
