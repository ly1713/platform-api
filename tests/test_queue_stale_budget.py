"""心跳过期回收不能白送重试额度。

回归背景（2026-12-08 NAS 生产事故）：``reset_stale_running`` 把心跳过期的
``running`` 任务一律改回 ``queued``，完全不看 ``attempts``。于是一个每次都会把
worker 打进 OOM 的 110 分钟视频转录被内核杀掉 → 心跳停 → janitor 回收 → 再领取
→ 再 OOM，在 NAS 上循环了 81 次（``max_attempts`` 只有 3），每次都要等 30 分钟
回收阈值 + 2 分钟轮询，看起来像「任务永远跑不完」。

下面的用例盯住三件事：额度用完必须判死、额度还有必须真能重跑、判死要顺手把
素材的领域状态收尾（否则界面永远转圈）。
"""

from datetime import datetime, timedelta

from sqlalchemy import select

from app.core import queue as q
from app.models import Alert, ContentItem, JobQueue, MediaAsset, PlatformAccount


def _stale_job(session, *, attempts, max_attempts=3, job_type="transcribe", payload=None):
    body = payload if payload is not None else {"asset_id": 1}
    job = JobQueue(
        job_type=job_type,
        payload=body,
        # 真实运行中的行一定带着 dedup_key（enqueue/claim 时写入），夹具也必须带上，
        # 否则「回收后名额还在不在」这条断言测的是夹具自己。
        dedup_key=q.dedup_key(job_type, body),
        status="running",
        attempts=attempts,
        max_attempts=max_attempts,
        locked_at=datetime.utcnow() - timedelta(hours=2),
        heartbeat_at=datetime.utcnow() - timedelta(hours=2),
    )
    session.add(job)
    session.commit()
    return job


def test_reclaim_stops_at_max_attempts(session):
    """attempts 已到上限时回收必须判 error，而不是再排一次队。"""
    job = _stale_job(session, attempts=3, max_attempts=3)

    assert q.reset_stale_running(session, older_than_minutes=30) == 1

    session.refresh(job)
    assert job.status == "error"
    assert job.heartbeat_at is None and job.locked_at is None
    assert "3" in job.error and "上限" in job.error
    # 判死后必须释放 dedup 名额，否则同一素材再也投不进新任务
    assert job.dedup_key is None


def test_reclaim_beyond_max_attempts_still_dies(session):
    """已经超额的存量行（如事故中的 81 次）同样要收敛，不能因为 `>` 判据漏掉。"""
    job = _stale_job(session, attempts=81, max_attempts=3)

    q.reset_stale_running(session, older_than_minutes=30)

    session.refresh(job)
    assert job.status == "error"


def test_reclaim_within_budget_requeues(session):
    """额度没用完时仍要能重跑——回收本身不能变成「一崩就判死」。"""
    job = _stale_job(session, attempts=1, max_attempts=3)

    q.reset_stale_running(session, older_than_minutes=30)

    session.refresh(job)
    assert job.status == "queued"
    assert job.locked_at is None and job.heartbeat_at is None
    # 仍在预算内，dedup 名额必须保留，避免同一任务被重复投递
    assert job.dedup_key is not None
    assert session.scalars(select(Alert)).one().kind == "job_stale"


def test_reclaim_exhausted_raises_failure_alert(session):
    """判死要留一条「失败」告警，不能只在队列里悄悄变成 error。"""
    job = _stale_job(session, attempts=3, max_attempts=3)

    q.reset_stale_running(session, older_than_minutes=30)

    alert = session.scalars(select(Alert)).one()
    assert alert.kind == "job_failed"
    assert alert.job_id == job.id


def test_reclaim_exhausted_closes_stale_alert(session):
    """卡死告警在任务判死后必须关闭，但失败告警要留着。

    NAS 实测 16 条 ``job_stale`` 一直 active，指向的任务早已 ``error``：任务从
    「卡住、还在重试」走到「彻底失败」，前一条提醒就该翻篇。反过来如果连刚生成的
    失败告警一起收掉，等于报完立刻关掉，等于没报。
    """
    job = _stale_job(session, attempts=1, max_attempts=3)
    # 第一次回收：还有额度 → 产生 job_stale
    q.reset_stale_running(session, older_than_minutes=30)
    assert session.scalars(select(Alert)).one().kind == "job_stale"

    # 紧接着额度被烧完（真实场景里是再次崩溃后被判死）
    job.attempts = job.max_attempts
    job.heartbeat_at = datetime.utcnow() - timedelta(hours=2)
    job.status = "running"
    session.commit()
    q.reset_stale_running(session, older_than_minutes=30)

    session.refresh(job)
    assert job.status == "error"
    kinds = {row.kind: row.status for row in session.scalars(select(Alert)).all()}
    assert kinds["job_stale"] == "resolved"
    assert kinds["job_failed"] == "active"


def test_reclaim_exhausted_settles_asset_state(session):
    """任务判死时素材不能停在 transcribing，否则界面一直转圈等 janitor。"""
    acc = PlatformAccount(platform="douyin", display_name="d")
    session.add(acc)
    session.commit()
    content = ContentItem(
        account_id=acc.id, platform="douyin", external_id="v1", title="t", url="u"
    )
    session.add(content)
    session.commit()
    asset = MediaAsset(content_id=content.id, transcribe_status="transcribing")
    session.add(asset)
    session.commit()

    _stale_job(session, attempts=3, max_attempts=3, payload={"asset_id": asset.id})
    q.reset_stale_running(session, older_than_minutes=30)

    session.refresh(asset)
    assert asset.transcribe_status == "error"
    assert asset.error


def test_reclaim_within_budget_leaves_asset_state_alone(session):
    """还有额度时只是重新排队，不能提前把素材标成 error。"""
    acc = PlatformAccount(platform="douyin", display_name="d")
    session.add(acc)
    session.commit()
    content = ContentItem(
        account_id=acc.id, platform="douyin", external_id="v2", title="t", url="u"
    )
    session.add(content)
    session.commit()
    asset = MediaAsset(content_id=content.id, transcribe_status="transcribing")
    session.add(asset)
    session.commit()

    _stale_job(session, attempts=1, max_attempts=3, payload={"asset_id": asset.id})
    q.reset_stale_running(session, older_than_minutes=30)

    session.refresh(asset)
    assert asset.transcribe_status == "transcribing"


def _workflow_asset(session, *, job_type):
    """带活动工作流步骤的素材：步骤正被 stale job 推进。"""
    from app.models import PipelineRun, PipelineStep

    acc = PlatformAccount(platform="douyin", display_name="d")
    session.add(acc)
    session.commit()
    content = ContentItem(
        account_id=acc.id, platform="douyin", external_id=f"wf-{id(session)}", title="t", url="u"
    )
    session.add(content)
    session.commit()
    asset = MediaAsset(content_id=content.id, video_file="v.mp4", download_status="done")
    if job_type == "understand_video":
        asset.understand_status = "doing"
    else:
        asset.transcribe_status = "transcribing"
    session.add(asset)
    session.commit()

    run = PipelineRun(asset_id=asset.id, kind="content_processing", status="running")
    session.add(run)
    session.flush()
    payload = {"asset_id": asset.id, "run_id": run.id, "step": job_type}
    job = JobQueue(
        job_type=job_type,
        payload=payload,
        dedup_key=q.dedup_key(job_type, payload),
        status="running",
        attempts=0,
        max_attempts=3,
        locked_at=datetime.utcnow() - timedelta(hours=2),
        heartbeat_at=datetime.utcnow() - timedelta(hours=2),
    )
    session.add(job)
    session.flush()
    step = PipelineStep(
        run_id=run.id,
        step=job_type,
        status="running",
        job_id=job.id,
        payload={"asset_id": asset.id},
    )
    session.add(step)
    session.commit()
    return asset, run, step, job


def test_reclaim_exhausted_closes_workflow_step_and_run(session):
    from app.models import PipelineRun, PipelineStep

    asset, run, step, job = _workflow_asset(session, job_type="transcribe")
    job.attempts = job.max_attempts
    session.commit()

    assert q.reset_stale_running(session, older_than_minutes=30) == 1

    session.refresh(job)
    session.refresh(step)
    session.refresh(run)
    session.refresh(asset)
    assert job.status == "error"
    assert step.status == "error"
    assert step.error
    assert run.status == "error" and run.error
    assert asset.transcribe_status == "error"


def test_reclaim_within_budget_keeps_workflow_step_queued(session):
    asset, run, step, job = _workflow_asset(session, job_type="transcribe")
    job.attempts = 1
    session.commit()

    assert q.reset_stale_running(session, older_than_minutes=30) == 1

    session.refresh(job)
    session.refresh(step)
    session.refresh(run)
    session.refresh(asset)
    assert job.status == "queued"
    assert step.status == "queued"
    assert step.error == ""
    assert run.status == "queued"
    assert asset.transcribe_status == "transcribing"


def test_reclaim_exhausted_sets_understand_status_without_shared_error(session):
    asset, run, step, job = _workflow_asset(session, job_type="understand_video")
    job.attempts = job.max_attempts
    session.commit()

    q.reset_stale_running(session, older_than_minutes=30)

    session.refresh(asset)
    session.refresh(step)
    assert step.status == "error"
    assert asset.understand_status == "error"
    # 理解失败有自己的 error 列，不污染共享素材错误位。
    assert asset.error == ""


def test_startup_reclaim_all_takes_fresh_running_job(session):
    """worker 启动回收立即接管刚中断的 running 行，不等 30 分钟心跳阈值。"""
    job = _stale_job(session, attempts=1)
    job.heartbeat_at = datetime.utcnow()
    job.locked_at = datetime.utcnow()
    session.commit()

    # janitor 口径：心跳新鲜，不动它。
    assert q.reset_stale_running(session, older_than_minutes=30) == 0
    session.refresh(job)
    assert job.status == "running"

    # worker 启动口径：立即回收。
    assert q.reset_stale_running(session, older_than_minutes=30, reclaim_all=True) == 1
    session.refresh(job)
    assert job.status == "queued"
    assert job.locked_at is None and job.heartbeat_at is None
    assert job.dedup_key is not None


def test_worker_cancellation_requeues_job_and_refunds_attempt(_engine, monkeypatch):
    """停机协作取消：任务放回队列、退还本次领取额度，不留 locked/running。"""
    import asyncio

    import app.workers.runner as runner
    from app.core import proc
    from sqlalchemy.orm import sessionmaker

    Session = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    db = Session()
    payload = {"asset_id": 9}
    job = JobQueue(
        job_type="download",
        payload=payload,
        dedup_key=q.dedup_key("download", payload),
        max_attempts=3,
    )
    db.add(job)
    db.commit()
    job_id = job.id
    db.close()

    started = asyncio.Event()

    async def slow_handler(db, payload):
        started.set()
        token = proc.current_cancel()
        assert token is not None
        await token.wait()
        proc.check_cancelled()

    monkeypatch.setattr(runner, "SessionLocal", Session)
    monkeypatch.setattr(runner, "HANDLERS", {"download": slow_handler})

    async def scenario():
        task = asyncio.create_task(runner._run_one())
        await started.wait()
        assert job_id in runner._active_tokens
        runner._active_tokens[job_id].cancel("worker 停止")
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("取消后应向上抛出 CancelledError")

    asyncio.run(scenario())

    db = Session()
    row = db.get(JobQueue, job_id)
    assert row.status == "queued"
    assert row.attempts == 0
    assert row.locked_at is None and row.heartbeat_at is None
    assert row.error == ""
    assert row.dedup_key is not None
    db.close()
