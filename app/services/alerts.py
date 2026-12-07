"""Operational alerts: dedupe, acknowledge and recover job failures."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import events
from app.models import Alert, JobQueue


def _upsert(
    db: Session,
    *,
    kind: str,
    dedup_key: str,
    title: str,
    message: str,
    job: JobQueue,
    severity: str = "error",
) -> Alert:
    now = datetime.utcnow()
    row = db.scalar(select(Alert).where(Alert.dedup_key == dedup_key))
    if row is None:
        row = Alert(
            kind=kind,
            dedup_key=dedup_key,
            severity=severity,
            status="active",
            title=title[:160],
            message=message[:512],
            job_id=job.id,
            job_type=job.job_type,
            occurrences=1,
            first_seen_at=now,
            last_seen_at=now,
        )
        db.add(row)
        db.flush()
    else:
        row.kind = kind
        row.severity = severity
        # A new occurrence reopens a dismissed alert.  This is intentional:
        # acknowledging is not a permanent mute for a recurring failure.
        row.status = "active"
        row.title = title[:160]
        row.message = message[:512]
        row.job_id = job.id
        row.job_type = job.job_type
        row.occurrences = int(row.occurrences or 0) + 1
        row.last_seen_at = now
        row.acknowledged_at = None
        row.resolved_at = None
    events.publish(
        "job_alert",
        {
            "alert_id": row.id,
            "kind": kind,
            "status": row.status,
            "job_id": job.id,
            "job_type": job.job_type,
            "title": row.title,
        },
        db=db,
    )
    return row


def raise_job_failure(db: Session, job: JobQueue, *, message: str) -> Alert:
    return _upsert(
        db,
        kind="job_failed",
        dedup_key=f"job-failed:{job.id}",
        title=f"{job.job_type} 任务失败",
        message=message or job.error or "任务失败，可重试",
        job=job,
    )


def raise_job_stale(db: Session, job: JobQueue) -> Alert:
    return _upsert(
        db,
        kind="job_stale",
        dedup_key=f"job-stale:{job.id}",
        title=f"{job.job_type} 任务卡死",
        message="任务心跳超时，worker 可能已中断；已重新排队，请关注重试结果",
        job=job,
    )


def resolve_job_alerts(db: Session, job_id: int) -> int:
    rows = db.scalars(
        select(Alert).where(
            Alert.job_id == job_id,
            Alert.status.in_(("active", "acknowledged")),
        )
    ).all()
    now = datetime.utcnow()
    for row in rows:
        row.status = "resolved"
        row.resolved_at = now
        events.publish(
            "job_alert",
            {"alert_id": row.id, "kind": row.kind, "status": "resolved", "job_id": job_id},
            db=db,
        )
    return len(rows)


def resolve_job_stale(db: Session, job_id: int) -> int:
    """只在 ``job_stale`` 上收尾，保留同任务的 ``job_failed``。

    2026-12-08 NAS 实测：16 条 ``job_stale`` 一直亮着，指向的任务早已是 ``error``。
    原因是 ``raise_job_failure`` 只按 ``job-failed:{id}`` 找自己的那一条告警，卡死
    告警不在它视线里——任务从「卡住」走到「彻底失败」，前一个提醒就该翻篇，否则
    首页永远挂着一批指向已结束任务的「任务卡死，请关注重试结果」，把真正的故障
    淹掉。反过来不能在这里顺手 ``resolve_job_alerts``：失败告警是这次调用的产物，
    一起收掉等于刚报就关掉。
    """
    rows = db.scalars(
        select(Alert).where(
            Alert.job_id == job_id,
            Alert.kind == "job_stale",
            Alert.status.in_(("active", "acknowledged")),
        )
    ).all()
    now = datetime.utcnow()
    for row in rows:
        row.status = "resolved"
        row.resolved_at = now
        events.publish(
            "job_alert",
            {"alert_id": row.id, "kind": row.kind, "status": "resolved", "job_id": job_id},
            db=db,
        )
    return len(rows)


def acknowledge(db: Session, alert_id: int) -> Alert | None:
    row = db.get(Alert, alert_id)
    if row is None or row.status not in ("active", "acknowledged"):
        return None
    row.status = "acknowledged"
    row.acknowledged_at = datetime.utcnow()
    events.publish("job_alert", {"alert_id": row.id, "status": row.status}, db=db)
    db.commit()
    db.refresh(row)
    return row


def resolve(db: Session, alert_id: int) -> Alert | None:
    row = db.get(Alert, alert_id)
    if row is None or row.status == "resolved":
        return None
    row.status = "resolved"
    row.resolved_at = datetime.utcnow()
    events.publish("job_alert", {"alert_id": row.id, "status": row.status}, db=db)
    db.commit()
    db.refresh(row)
    return row


def acknowledge_many(
    db: Session, *, kind: str | None = None, job_type: str | None = None
) -> int:
    """把某一组告警一次性全部确认。返回实际改动的条数。

    处理队列页的告警是**按组**展示的（同一个 job_type + kind 的几十条其实是
    同一件事），所以组级操作必须先在后端落地：前端拿到 78 个 id 挨个发请求，
    既慢又会在中途失败时留下半组已确认、半组没确认的状态。

    ``kind`` / ``job_type`` 都是可选过滤器；两个都不传等价于「全部确认」。
    """
    rows = _group_rows(db, kind=kind, job_type=job_type, statuses=("active",))
    now = datetime.utcnow()
    for row in rows:
        row.status = "acknowledged"
        row.acknowledged_at = now
        events.publish("job_alert", {"alert_id": row.id, "status": row.status}, db=db)
    if rows:
        db.commit()
    return len(rows)


def resolve_many(
    db: Session, *, kind: str | None = None, job_type: str | None = None
) -> int:
    """把某一组告警一次性全部关闭。返回实际改动的条数。

    为什么需要这个：告警只有在**任务成功**时才会自动消失
    （``resolve_job_alerts``，见 worker/runner.py）。一个已经不再重试、也
    不会再成功的任务，它的告警会永远亮着，用户只能一条条点「关闭」。
    生产上实测 78 条告警只需 4 次组级关闭，而不是 78 次点击。
    """
    rows = _group_rows(db, kind=kind, job_type=job_type, statuses=("active", "acknowledged"))
    now = datetime.utcnow()
    for row in rows:
        row.status = "resolved"
        row.resolved_at = now
        events.publish("job_alert", {"alert_id": row.id, "status": row.status}, db=db)
    if rows:
        db.commit()
    return len(rows)


def _group_rows(
    db: Session, *, kind: str | None, job_type: str | None, statuses: tuple[str, ...]
) -> list[Alert]:
    stmt = select(Alert).where(Alert.status.in_(statuses))
    if kind:
        stmt = stmt.where(Alert.kind == kind)
    if job_type:
        stmt = stmt.where(Alert.job_type == job_type)
    return list(db.scalars(stmt).all())


def list_alerts(db: Session, *, status: str | None = None, limit: int = 100) -> list[Alert]:
    stmt = select(Alert).order_by(Alert.last_seen_at.desc(), Alert.id.desc()).limit(max(1, min(limit, 300)))
    if status:
        stmt = stmt.where(Alert.status == status)
    else:
        stmt = stmt.where(Alert.status.in_(("active", "acknowledged")))
    return list(db.scalars(stmt).all())


def active_count(db: Session) -> int:
    from sqlalchemy import func

    # Acknowledged alerts are still unresolved and must remain visible until
    # they are closed or the owning job succeeds.
    return int(
        db.scalar(select(func.count(Alert.id)).where(Alert.status.in_(("active", "acknowledged")))) or 0
    )
