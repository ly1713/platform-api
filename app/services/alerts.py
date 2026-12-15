"""Operational alerts: dedupe, acknowledge and recover job failures.

告警按**业务键**归并：``(kind, entity_type, entity_id)``，而不是按单个任务行。
以前 dedup_key 是 ``job-failed:{job.id}``：同一条素材重试三次失败就是三条不同
告警，旧任务失败告警也永远不会被新任务的成功消解——首页会一直亮着一批指向
历史任务的提醒。现在同一条素材反复失败只保留一条（``occurrences`` 递增），
成功一次就把该实体的告警整组关掉。

``dedup_key`` 全局唯一且不随关闭改变：关闭后同一业务键再次发生会**重新打开同
一条**并清空确认时间——确认不是永久静音。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core import events
from app.core.db_ops import upsert
from app.core.job_specs import alert_dedup_key, business_entity
from app.domain.jobs import JobFinalOutcome
from app.models import Alert, JobQueue


def _entity_of_job(job: JobQueue) -> tuple[str, str]:
    return business_entity(job.job_type, job.payload or {}, job.id)


def _upsert(
    db: Session,
    *,
    kind: str,
    entity_type: str,
    entity_id: str,
    title: str,
    message: str,
    job: JobQueue,
    severity: str = "error",
) -> Alert:
    now = datetime.utcnow()
    dedup_key = alert_dedup_key(kind, entity_type, entity_id)
    values = {
        "kind": kind,
        "dedup_key": dedup_key,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "severity": severity,
        "status": "active",
        "title": title[:160],
        "message": message[:512],
        "job_id": job.id,
        "job_type": job.job_type,
        "occurrences": 1,
        "first_seen_at": now,
        "last_seen_at": now,
        "created_at": now,
        "updated_at": now,
    }
    # 先走数据库原生 INSERT ... ON CONFLICT DO NOTHING，把并发插入的竞态下沉到
    # uq_alert_dedup_key；rowcount 为 0 说明已有同业务键的告警行，走更新/重开。
    result = upsert(db, Alert, values, conflict_on=["dedup_key"], update=None)
    row = db.scalar(select(Alert).where(Alert.dedup_key == dedup_key))
    if row is None and result.rowcount == 0:
        row = db.scalar(
            select(Alert).where(
                Alert.kind == kind,
                Alert.entity_type == entity_type,
                Alert.entity_id == entity_id,
            )
        )
    if row is None:
        raise RuntimeError("告警写入后未能读回记录")
    if result.rowcount == 0:
        row.kind = kind
        row.entity_type = entity_type
        row.entity_id = entity_id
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
        row.updated_at = now
    db.flush()
    events.publish(
        "job_alert",
        {
            "alert_id": row.id,
            "kind": kind,
            "status": row.status,
            "job_id": job.id,
            "job_type": job.job_type,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "title": row.title,
        },
        db=db,
    )
    return row


def raise_job_failure(db: Session, job: JobQueue, *, message: str) -> Alert:
    entity_type, entity_id = _entity_of_job(job)
    return _upsert(
        db,
        kind="job_failed",
        entity_type=entity_type,
        entity_id=entity_id,
        title=f"{job.job_type} 任务失败",
        message=message or job.error or "任务失败，可重试",
        job=job,
    )


def raise_job_stale(db: Session, job: JobQueue) -> Alert:
    entity_type, entity_id = _entity_of_job(job)
    return _upsert(
        db,
        kind="job_stale",
        entity_type=entity_type,
        entity_id=entity_id,
        title=f"{job.job_type} 任务卡死",
        message="任务心跳超时，worker 可能已中断；已重新排队，请关注重试结果",
        job=job,
    )


def _job_alert_rows(
    db: Session,
    job_id: int,
    *,
    kinds: tuple[str, ...] | None = None,
) -> list[Alert]:
    """与某个任务相关的未关闭告警：同业务实体 或 仍登记在该任务名下。"""
    job = db.get(JobQueue, job_id)
    if job is not None:
        entity_type, entity_id = _entity_of_job(job)
        stmt = select(Alert).where(
            Alert.status.in_(("active", "acknowledged")),
            or_(
                Alert.job_id == job_id,
                and_(Alert.entity_type == entity_type, Alert.entity_id == entity_id),
            ),
        )
    else:
        stmt = select(Alert).where(
            Alert.status.in_(("active", "acknowledged")),
            Alert.job_id == job_id,
        )
    if kinds:
        stmt = stmt.where(Alert.kind.in_(kinds))
    return list(db.scalars(stmt).all())


def _resolve_rows(db: Session, rows: list[Alert], *, job_id: int | None = None) -> int:
    now = datetime.utcnow()
    for row in rows:
        row.status = "resolved"
        row.resolved_at = now
        events.publish(
            "job_alert",
            {
                "alert_id": row.id,
                "kind": row.kind,
                "status": "resolved",
                "job_id": job_id if job_id is not None else row.job_id,
            },
            db=db,
        )
    return len(rows)


def resolve_entity_alerts(
    db: Session,
    entity_type: str,
    entity_id: str,
    *,
    kinds: tuple[str, ...] | None = None,
    commit: bool = False,
) -> int:
    stmt = select(Alert).where(
        Alert.entity_type == entity_type,
        Alert.entity_id == entity_id,
        Alert.status.in_(("active", "acknowledged")),
    )
    if kinds:
        stmt = stmt.where(Alert.kind.in_(kinds))
    rows = list(db.scalars(stmt).all())
    count = _resolve_rows(db, rows)
    if count:
        db.flush()
    if commit and count:
        db.commit()
    return count


def resolve_job_alerts(db: Session, job_id: int) -> int:
    rows = _job_alert_rows(db, job_id)
    count = _resolve_rows(db, rows, job_id=job_id)
    if count:
        db.flush()
    return count


def resolve_job_stale(db: Session, job_id: int) -> int:
    """只在 ``job_stale`` 上收尾，保留同实体的 ``job_failed``。

    任务从「卡住」走到「彻底失败」，前一个提醒就该翻篇；失败告警是这次调用的
    产物，不能一起收掉（否则刚报就关掉）。
    """
    rows = _job_alert_rows(db, job_id, kinds=("job_stale",))
    count = _resolve_rows(db, rows, job_id=job_id)
    if count:
        db.flush()
    return count


def report_outcome(
    db: Session,
    job: JobQueue,
    outcome: JobFinalOutcome | str,
    *,
    error: str = "",
    commit: bool = False,
) -> int:
    """按最终结算结果维护告警：成功消解、终态失败报警、卡死重排报卡死。"""
    value = outcome.value if isinstance(outcome, JobFinalOutcome) else str(outcome)
    touched = 0
    if value == JobFinalOutcome.SUCCEEDED.value:
        touched = resolve_job_alerts(db, job.id)
    elif value == JobFinalOutcome.FAILED.value:
        if job.status == "error":
            raise_job_failure(db, job, message=error or job.error or "任务失败")
            resolve_job_stale(db, job.id)
            touched = 1
    elif value == JobFinalOutcome.STALE.value:
        if job.status == "error":
            raise_job_failure(db, job, message=error or job.error or "任务失败")
            resolve_job_stale(db, job.id)
            touched = 1
        else:
            raise_job_stale(db, job)
            touched = 1
    # CANCELLED / REQUEUE 是「这次不算数」，不产生也不消解告警。
    if commit and touched:
        db.commit()
    return touched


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
    """把某一组告警一次性全部确认。返回实际改动的条数。"""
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
    """把某一组告警一次性全部关闭。返回实际改动的条数。"""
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
    # they are closed or the owning entity succeeds.
    return int(
        db.scalar(select(func.count(Alert.id)).where(Alert.status.in_(("active", "acknowledged")))) or 0
    )
