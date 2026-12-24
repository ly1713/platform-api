"""任务队列，PostgreSQL 与 SQLite 双后端。

取任务在 PostgreSQL 上用 ``SELECT ... FOR UPDATE SKIP LOCKED``；SQLite 没有该语法，
改用**条件 UPDATE 乐观锁**（同事务内 ``UPDATE ... WHERE status='queued'``，看 rowcount），
这样 api + worker 双进程共用同一个 .db 时也不会抢到同一个任务。

不引入 Redis/Celery。任务表见 models.JobQueue。
job_type: download / transcribe / analyze / sync / crawl。
"""

import logging
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import job_specs
from app.core.events import publish as _publish_event
from app.domain.jobs import JobFinalOutcome
from app.models import JobQueue

logger = logging.getLogger("platform.queue")


class NonRetryableJobError(Exception):
    """不可重试的任务失败（输入/数据问题）。worker 直接置 error，不重新排队。"""


#: 外部执行方认领任务时写入 ``payload`` 的租约元数据键（不新增表，随任务行持久化）。
EXTERNAL_CLAIM_KEY = "_claim"


def external_claim_lease_until(job: JobQueue) -> datetime | None:
    """外部认领租约的到期时间；不是外部认领（或字段损坏）返回 None。"""
    claim = (job.payload or {}).get(EXTERNAL_CLAIM_KEY)
    if not isinstance(claim, dict):
        return None
    raw = claim.get("lease_until")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def has_live_external_claim(job: JobQueue, now: datetime | None = None) -> bool:
    """外部认领租约是否仍在有效期内。"""
    until = external_claim_lease_until(job)
    return until is not None and until > (now or datetime.utcnow())


def dedup_key(job_type: str, payload: dict | None) -> str:
    """Stable identity for an active job.

    身份由 :mod:`app.core.job_specs` 里该任务类型声明的业务主键决定，不再对
    整份 payload 取哈希：``force``、质量参数、工作流运行标记等改动不会把同一个
    任务变成「另一个任务」。
    """
    return job_specs.dedup_key(job_type, payload)


def enqueue(
    db: Session,
    job_type: str,
    payload: dict,
    *,
    priority: int = 100,
    max_attempts: int = 3,
    run_after: datetime | None = None,
    dedup: bool = True,
    commit: bool = True,
) -> JobQueue:
    """投递一个任务。dedup=True 时，相同 job_type+payload 的未完成任务不重复投递。

    commit=False 时只 flush 不提交，便于调用方在一个事务里批量投递后统一 commit。
    """
    payload = job_specs.validate_job_payload(job_type, payload)
    key = dedup_key(job_type, payload) if dedup else None
    if key is not None:
        existing = db.scalar(
            select(JobQueue).where(
                JobQueue.dedup_key == key,
                JobQueue.status.in_(("queued", "running")),
            )
        )
        if existing is not None:
            return existing
    job = JobQueue(
        job_type=job_type,
        payload=payload,
        dedup_key=key,
        priority=priority,
        max_attempts=max_attempts,
        run_after=run_after or datetime.utcnow(),
    )
    values = {
        "job_type": job_type,
        "payload": payload,
        "dedup_key": key,
        "status": "queued",
        "priority": priority,
        "attempts": 0,
        "max_attempts": max_attempts,
        "error": "",
        "run_after": job.run_after,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    dialect = db.get_bind().dialect.name
    index = next(
        idx for idx in JobQueue.__table__.indexes if idx.name == "uq_job_queue_active_dedup_key"
    )
    if key is not None and dialect == "postgresql":
        stmt = pg_insert(JobQueue).values(**values).on_conflict_do_nothing(
            index_elements=["dedup_key"],
            index_where=index.dialect_options["postgresql"]["where"],
        )
    elif key is not None and dialect == "sqlite":
        stmt = sqlite_insert(JobQueue).values(**values).on_conflict_do_nothing(
            index_elements=["dedup_key"],
            index_where=index.dialect_options["sqlite"]["where"],
        )
    else:
        stmt = None
    if stmt is not None:
        result = db.execute(stmt)
        if result.rowcount == 0:
            existing = db.scalar(
                select(JobQueue).where(
                    JobQueue.dedup_key == key,
                    JobQueue.status.in_(("queued", "running")),
                )
            )
            if existing is None:
                raise RuntimeError("enqueue conflict without an active row")
            if commit:
                db.commit()
            return existing
        inserted_id = result.inserted_primary_key[0]
        job = db.get(JobQueue, inserted_id)
    else:
        db.add(job)
        db.flush()
    if commit:
        db.commit()
        db.refresh(job)
    return job


def claim(
    db: Session,
    job_types: list[str] | None = None,
    *,
    schedule: dict | None = None,
    payload_patch: dict | None = None,
) -> JobQueue | None:
    """原子领取一个待执行任务并标记 running。无任务时返回 None。

    用 FOR UPDATE SKIP LOCKED 避免多 worker 抢同一行。SQLite 不支持该语法，
    测试环境降级为普通查询（单线程，无并发竞争）。

    ``payload_patch`` 与「置 running」在同一事务内合并进 payload：外部 agent
    认领时把租约元数据写进去，不存在「已认领但租约没落库」的中间态。

    AI 时段关闭时，调用大模型的任务留在 queued，其它任务照常领取。任务在领取
    前被门控，不会出现跑到一半被中断。
    """
    from app.core.ai_schedule import AI_JOB_TYPES, get_ai_schedule, is_ai_allowed

    schedule = schedule if schedule is not None else get_ai_schedule(db)
    blocked_types: frozenset[str] = frozenset()
    if not is_ai_allowed(schedule):
        blocked_types = AI_JOB_TYPES
        if job_types and set(job_types) <= blocked_types:
            return None

    if job_types:
        effective_types = [t for t in job_types if t not in blocked_types]
        if not effective_types:
            return None
    else:
        effective_types = None

    is_sqlite = db.bind.dialect.name == "sqlite"
    stmt = (
        select(JobQueue)
        .where(
            JobQueue.status == "queued",
            JobQueue.run_after <= datetime.utcnow(),
        )
        .order_by(JobQueue.priority, JobQueue.id)
        .limit(1)
    )
    if effective_types:
        stmt = stmt.where(JobQueue.job_type.in_(effective_types))
    elif blocked_types:
        stmt = stmt.where(JobQueue.job_type.notin_(tuple(blocked_types)))
    if not is_sqlite:
        stmt = stmt.with_for_update(skip_locked=True)

    job = db.scalar(stmt)
    if job is None:
        return None

    if is_sqlite:
        # SQLite 没有 FOR UPDATE SKIP LOCKED，直接「读到就改」会让多个进程抢到同一行：
        # 实测 3 进程并发 claim，20 个任务被领取 30 次，同一个任务最多被执行 3 遍
        # （重复下载、重复调用大模型计费）。桌面版是 api + worker 双进程共用同一个
        # .db，这个降级分支不再是「测试专用」，必须真正串行化。
        #
        # 做法：把状态变更写成**条件 UPDATE**（只有仍是 queued 才置 running），
        # 用 rowcount 判断自己是否抢到。整个 SELECT+UPDATE 在同一事务内，配合
        # WAL + busy_timeout，命中 0 行说明别人先抢走了，直接放弃本次领取。
        now = datetime.utcnow()
        claimed = db.execute(
            update(JobQueue)
            .where(
                JobQueue.id == job.id,
                JobQueue.status == "queued",  # 关键：乐观锁条件
            )
            .values(
                status="running",
                locked_at=now,
                heartbeat_at=now,
                attempts=JobQueue.attempts + 1,
            )
        )
        if claimed.rowcount != 1:
            # 被其它进程抢先，回滚掉本次读到的快照，交给下一轮轮询。
            db.rollback()
            return None
        if payload_patch:
            job.payload = {**(job.payload or {}), **payload_patch}
        db.commit()
        db.refresh(job)
        return job

    job.status = "running"
    job.locked_at = datetime.utcnow()
    job.heartbeat_at = job.locked_at
    job.attempts += 1
    if payload_patch:
        job.payload = {**(job.payload or {}), **payload_patch}
    db.commit()
    db.refresh(job)
    return job


def _publish_job_finished(db: Session, job: JobQueue, outcome: JobFinalOutcome) -> None:
    entity_type, entity_id = job_specs.business_entity(
        job.job_type, job.payload or {}, job.id
    )
    _publish_event(
        "job_finished",
        {
            "job_id": job.id,
            "job_type": job.job_type,
            "status": job.status,
            "outcome": outcome.value,
            "resource": entity_type,
            "resource_id": entity_id,
            "error": (job.error or "")[:300],
        },
        db=db,
    )


def finalize_job(
    db: Session,
    job: JobQueue,
    outcome: JobFinalOutcome | str,
    *,
    error: str = "",
    retry: bool = True,
    retry_delay_seconds: int = 60,
    outputs: dict | None = None,
    skip_reason: str = "",
    commit: bool = True,
) -> JobFinalOutcome:
    """任务本次尝试结束的**唯一出口**：runner、janitor、启动回收、手动队列操作共用。

    以前终态处理散在 runner 和 reset_stale_running 两处：runner 会关工作流步骤、
    对账素材、消解告警；janitor 只改任务行，于是被回收的任务步骤永远停在 running，
    素材永远「下载中」。这里统一按结果做四件事（hook 由 JobSpec 声明）：

    1. 任务行状态迁移（attempts 重试判定只在这里）；
    2. 工作流步骤收尾/重排（按 payload 的 ``(run_id, step)`` 定位并校验 job_id）；
    3. 素材/运行记录/探测记录投影与 ``commit_asset_outputs``（**仅成功时**）；
    4. 告警业务键维护 + ``job_finished`` 事件。

    全部改动在同一事务内，最后由 ``commit=True`` 一次提交。
    """
    final = outcome if isinstance(outcome, JobFinalOutcome) else JobFinalOutcome(str(outcome))
    # 任务行可能已被外部取消（例如删除采集任务时把 running job 置为 dismissed）。
    # 正在跑的 worker 手里拿的是旧内存对象；迟到结算绝不能把它改回 done/error，
    # 也不能重新投影素材/步骤/告警。先读一次数据库里的真实状态再说。
    live_status = db.scalar(select(JobQueue.status).where(JobQueue.id == job.id))
    if live_status == "dismissed":
        job.status = "dismissed"
        job.error = (job.error or "")  # 保留取消原因
        return final
    skip_reason = (skip_reason or "").strip()[:64] if final is JobFinalOutcome.SUCCEEDED else ""
    job_type = job.job_type
    payload = dict(job.payload or {})
    # 本次尝试已结束，外部认领租约元数据必须随任务行一起清掉：重新排队后
    # 新租约由下一次 claim 重新写入，不能被旧 token/旧到期时间污染。
    if EXTERNAL_CLAIM_KEY in payload:
        payload.pop(EXTERNAL_CLAIM_KEY, None)
        job.payload = payload
    spec = job_specs.get_spec(job_type)
    hooks = set(spec.outcome_hooks) if spec is not None else {
        "workflow", "asset_state", "alerts", "events", "run_reconciler",
    }

    if final is JobFinalOutcome.SUCCEEDED:
        job.status = "done"
        job.error = ""
        job.locked_at = None
        job.heartbeat_at = None
        terminal = False
    elif final is JobFinalOutcome.FAILED:
        job.error = (error or "")[:2000]
        if not retry or job.attempts >= job.max_attempts:
            job.status = "error"
            job.dedup_key = None
            job.locked_at = None
            job.heartbeat_at = None
        else:
            job.status = "queued"
            job.locked_at = None
            job.heartbeat_at = None
            job.run_after = datetime.utcnow() + timedelta(seconds=retry_delay_seconds)
        terminal = job.status == "error"
    elif final is JobFinalOutcome.STALE:
        # 与 fail() 同一条判据：这次心跳过期不是「第一次崩」，而是额度已经烧完。
        # 不这样做，running 行被回收一次就等于多领一次，max_attempts 形同虚设。
        if job.attempts >= job.max_attempts:
            job.status = "error"
            job.dedup_key = None
            job.locked_at = None
            job.heartbeat_at = None
            job.error = (error or job.error or "").strip() or (
                f"任务被中断 {job.attempts} 次且已达重试上限 {job.max_attempts}，"
                "不再自动重试"
            )
        else:
            job.status = "queued"
            job.locked_at = None
            job.heartbeat_at = None
        terminal = job.status == "error"
    elif final in (JobFinalOutcome.CANCELLED, JobFinalOutcome.REQUEUE):
        # worker 退出/任务被取消：放回队列并退还本次领取消耗的那一次尝试，
        # 让「谁也没出错」的取消不占用 max_attempts 额度。
        job.status = "queued"
        job.attempts = max(0, int(job.attempts or 0) - 1)
        job.locked_at = None
        job.heartbeat_at = None
        job.run_after = datetime.utcnow()
        job.error = ""
        terminal = False
    else:  # pragma: no cover - 枚举已穷举
        raise ValueError(f"未知任务结算结果: {final!r}")

    succeeded = job.status == "done"

    if "run_reconciler" in hooks and final in (JobFinalOutcome.FAILED, JobFinalOutcome.STALE):
        from app.services.run_reconciler import reconcile_terminal_run

        reconcile_terminal_run(
            db,
            job_type,
            payload,
            job_id=job.id,
            error=job.error or error,
            commit=False,
        )

    # 带工作流身份（payload 含 run_id+step）的任务，其终态只有在仍然占有对应
    # 步骤行时才有资格投影到素材。步骤被外派摘掉 job_id、被新运行接管或已被
    # 外部路径收尾后，旧任务迟到的成功/失败都不能再覆盖素材状态——否则「等外部
    # agent」的素材会被旧 job 写成 done/error。
    has_workflow_identity = payload.get("run_id") is not None and bool(payload.get("step"))
    workflow_hook_owned: bool | None = None

    if "workflow" in hooks:
        from app.services import workflow_engine

        if succeeded:
            owned = workflow_engine.complete_step(
                db, job=job, failed=False, skip_reason=skip_reason
            )
        elif terminal:
            owned = workflow_engine.complete_step(
                db, job=job, failed=True, error=job.error or "任务失败"
            )
        else:
            # 可重试失败 / 卡死重排 / 取消：步骤保持 queued，下游继续等待。
            owned = workflow_engine.retry_step(db, job)
        if has_workflow_identity:
            workflow_hook_owned = bool(owned)

    if "asset_state" in hooks and workflow_hook_owned is not False:
        from app.services import asset_state

        if succeeded:
            asset_state.commit_asset_outputs(
                db, payload.get("asset_id"), outputs, commit=False
            )
            asset_state.refresh_asset_after_step(
                db,
                job_type,
                payload,
                failed=False,
                skip_reason=skip_reason,
                commit=False,
            )
        elif terminal:
            asset_state.refresh_asset_after_step(
                db,
                job_type,
                payload,
                failed=True,
                error=job.error,
                commit=False,
            )
            asset_state.reconcile_job_terminal(
                db, job_type, payload, failed=True, commit=False
            )
            asset_state.reconcile_domain_terminal(
                db, job_type, payload, error=job.error, commit=False
            )
            if job_type == "probe_model":
                asset_state.reconcile_model_probe_terminal(db, payload, commit=False)

    if "alerts" in hooks:
        from app.services import alerts

        alerts.report_outcome(
            db, job, final, error=job.error or error, commit=False
        )

    if "creator_distill" in hooks and terminal and job.status == "error":
        from app.services import creator_distill_service

        creator_distill_service.on_distill_job_terminal(db, job, error=job.error or error)

    if "creator_distill_supplement" in hooks and (succeeded or terminal):
        from app.services import creator_distill_service

        creator_distill_service.on_supplement_job_finished(db, job_type, payload)

    if "events" in hooks:
        _publish_job_finished(db, job, final)

    if commit:
        db.commit()
    return final


def complete(db: Session, job: JobQueue, *, outputs: dict | None = None) -> None:
    finalize_job(db, job, JobFinalOutcome.SUCCEEDED, outputs=outputs, commit=True)


def fail(
    db: Session,
    job: JobQueue,
    error: str,
    *,
    retry_delay_seconds: int = 60,
    retry: bool = True,
) -> None:
    """失败处理：未超重试上限则重新排队（延后 run_after），否则置 error。

    `retry=False` 表示不可重试的失败（如输入/数据问题），直接置 error，不占用重试额度。
    """
    finalize_job(
        db,
        job,
        JobFinalOutcome.FAILED,
        error=error,
        retry=retry,
        retry_delay_seconds=retry_delay_seconds,
        commit=True,
    )


def heartbeat(db: Session, job_id: int, *, now: datetime | None = None) -> bool:
    """刷新运行中任务的心跳；不是 running 时返回 False。"""
    job = db.get(JobQueue, job_id)
    if job is None or job.status != "running":
        return False
    job.heartbeat_at = now or datetime.utcnow()
    db.commit()
    return True


def reset_stale_running(
    db: Session,
    *,
    older_than_minutes: int = 30,
    reclaim_all: bool = False,
) -> int:
    """把心跳过期的 running 任务重新排队或判死。返回处理条数。

    只按 ``locked_at`` 判断会把仍在执行的长任务误回收；优先使用 worker 周期刷新的
    ``heartbeat_at``，存量行没有心跳时才退回领取时间。

    ``reclaim_all=True`` 供 worker **启动**时使用：刚崩溃的进程留下的心跳可能是几秒
    前刷的，等 30 分钟 janitor 才回收意味着重启后队列空转半小时。启动回收立即接管
    所有 running 行（单 worker 部署约定；多 worker 同时启动时多台都会尝试，靠队列
    状态条件兜底）。janitor 仍按心跳阈值判断。

    **回收不能白送重试额度**（2026-12-08 NAS 生产事故）：统一走 ``finalize_job``，
    额度用完的判 ``error`` 并把步骤/素材/告警一起收尾；未用完的重新排队并保留
    dedup_key。重试判定只存在于 finalize_job 一处。
    """
    stmt = select(JobQueue).where(JobQueue.status == "running")
    if not reclaim_all:
        cutoff = datetime.utcnow() - timedelta(minutes=older_than_minutes)
        stmt = stmt.where(
            func.coalesce(JobQueue.heartbeat_at, JobQueue.locked_at, JobQueue.updated_at)
            < cutoff
        )
    rows = db.scalars(stmt).all()
    if not rows:
        return 0
    now = datetime.utcnow()
    processed = 0
    for job in rows:
        # 外部 GPU agent 持有且租约未过期的任务：worker 启动/回收不得抢走它，
        # 否则 agent 还在转的视频会被判 stale 重排（甚至重复消耗重试额度）。
        if has_live_external_claim(job, now):
            continue
        finalize_job(db, job, JobFinalOutcome.STALE, commit=False)
        processed += 1
    db.commit()
    return processed


def retry(db: Session, job_id: int, *, commit: bool = True) -> JobQueue | None:
    """手动重试一个 error 任务（处理队列页用）。"""
    job = db.get(JobQueue, job_id)
    if job is None or job.status != "error":
        return None
    job.status = "queued"
    job.dedup_key = dedup_key(job.job_type, job.payload or {})
    job.attempts = 0
    job.locked_at = None
    job.heartbeat_at = None
    job.error = ""
    job.run_after = datetime.utcnow()
    bind = db.connection()
    savepoint = bind.begin_nested()
    try:
        db.flush()
        savepoint.commit()
    except IntegrityError:
        # The same command is already queued/running.  Returning the failed
        # duplicate would misreport it as retryable; leave it in error.
        savepoint.rollback()
        return None
    if commit:
        db.commit()
        db.refresh(job)
    return job


def retry_failed(
    db: Session,
    *,
    job_type: str | None = None,
    batch_size: int = 500,
) -> list[int]:
    """Retry all failed jobs in bounded transactions.

    A single transaction for an unbounded failure set can hold locks for too
    long.  Each batch is one commit, preserving atomicity within the batch
    while bounding the transaction size.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    retried: list[int] = []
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
        keys = {job.id: dedup_key(job.job_type, job.payload or {}) for job in jobs}
        occupied = set(
            db.scalars(
                select(JobQueue.dedup_key).where(
                    JobQueue.dedup_key.in_(keys.values()),
                    JobQueue.status.in_(("queued", "running")),
                )
            ).all()
        )
        for job in jobs:
            last_id = job.id
            key = keys[job.id]
            if key in occupied:
                continue
            occupied.add(key)
            job.status = "queued"
            job.attempts = 0
            job.locked_at = None
            job.heartbeat_at = None
            job.error = ""
            job.run_after = datetime.utcnow()
            job.dedup_key = key
            retried.append(job.id)
        db.commit()
    return retried
