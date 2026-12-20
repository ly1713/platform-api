"""清掉失败任务：清得干净，而且不留一条「没人再管、界面上还在跑」的活。

用户要的是「失败的有没有一键清除」。这个动作最容易做错的地方不是能不能清掉，
而是**清掉之后留下的烂摊子**：任务行没了、同步记录还挂着「执行中」、素材还在
转圈、告警还亮着。下面每条测试都盯着一个这样的后果。
"""

from datetime import datetime

from sqlalchemy import select

from app.models import (
    Alert,
    CrawlRun,
    CrawlTask,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    SyncRun,
)


def _failed_job(db, job_type="download", payload=None, error="boom"):
    job = JobQueue(
        job_type=job_type,
        payload=payload or {},
        status="error",
        error=error,
        attempts=3,
        max_attempts=3,
    )
    db.add(job)
    db.flush()
    return job


def _asset(db, video_file=""):
    asset = MediaAsset(
        content_id=1,
        relative_path="a/b",
        video_file=video_file,
        download_status="pending",
    )
    db.add(asset)
    db.flush()
    return asset


def test_only_failed_jobs_are_dismissed(session):
    """排队中和已完成的一条都不能动。"""
    from app.services.queue_cleanup import dismiss_failed

    failed = _failed_job(session)
    queued = JobQueue(job_type="sync", payload={}, status="queued")
    done = JobQueue(job_type="sync", payload={}, status="done")
    session.add_all([queued, done])
    session.commit()

    result = dismiss_failed(session)

    assert result["dismissed"] == 1
    assert result["job_ids"] == [failed.id]
    session.expire_all()
    assert session.get(JobQueue, failed.id).status == "dismissed"
    assert session.get(JobQueue, queued.id).status == "queued"
    assert session.get(JobQueue, done.id).status == "done"


def test_failure_reason_survives_the_cleanup(session):
    """任务行不删：清了以后还要能回答「当初为什么失败」。"""
    from app.services.queue_cleanup import dismiss_failed

    job = _failed_job(session, error="上游 HTTP 502：origin timeout")
    session.commit()

    dismiss_failed(session)

    session.expire_all()
    row = session.get(JobQueue, job.id)
    assert row is not None, "任务行必须留在库里（外键和历史都指着它）"
    assert row.error.startswith("上游 HTTP 502")
    # dedup_key 置空是卫生动作（不是「能重新入队」的原因，见下一条测试的说明），
    # 但它确实该清：留着旧身份会让后续按 key 排查的人误以为这条还活着。
    assert row.dedup_key is None


def test_the_same_work_can_be_enqueued_again_after_cleanup(session):
    """清掉旧账之后，同一件事必须还能重新排队——否则用户以为清干净了却卡死。

    真正让这件事成立的是**状态改写**，不是 `dedup_key = None`：
    `queue.enqueue` 的去重查询只看 `status IN ('queued','running')`，
    一行的状态变成 `dismissed` 就已经不在它的视野里了。把状态改回 `error`
    （也就是「清了个寂寞」）会让本条失败，而只去掉 `dedup_key = None`
    本条照样通过——所以别把功劳记在 dedup_key 上，它只是顺手清理的卫生动作。
    """
    from app.core import queue
    from app.services.queue_cleanup import dismiss_failed

    payload = {"asset_id": 42}
    old = _failed_job(session, job_type="transcribe", payload=payload)
    old.dedup_key = queue.dedup_key("transcribe", payload)
    session.commit()
    session.expire_all()

    # 前提核对：状态是 error 时它本来就不在去重视野里（去重只认 queued/running），
    # 所以「清掉后能重投」不是 dedup_key 的功劳。这里先证明同一件事在清理前
    # 也投得进来，免得把一条永远成立的断言当成回归保护。
    assert queue.enqueue(session, "transcribe", payload).id != old.id
    session.rollback()

    dismiss_failed(session)
    session.expire_all()

    fresh = queue.enqueue(session, "transcribe", payload)
    assert fresh.id != old.id
    assert fresh.status == "queued"

    # 真正会被旧账卡住的场景：同一件事**正在排队**时，清掉历史失败不能连累它。
    # 这条才是 dedup_key 该对得上的语义——活跃身份唯一，历史尾巴不占坑。
    session.rollback()
    active = queue.enqueue(session, "transcribe", payload)
    session.commit()
    again = queue.enqueue(session, "transcribe", payload)
    assert again.id == active.id, "同一件事正在排队时不能再投一条"


def test_sync_run_left_running_is_closed(session):
    """清掉同步任务却让同步记录一直显示「执行中」，等于掩耳盗铃。"""
    from app.services.queue_cleanup import dismiss_failed

    job = _failed_job(session, job_type="sync", payload={"subscription_id": 7})
    run = SyncRun(
        subscription_id=7,
        job_id=job.id,
        status="running",
        started_at=datetime.utcnow(),
        heartbeat_at=datetime.utcnow(),
    )
    session.add(run)
    session.commit()

    result = dismiss_failed(session)

    session.expire_all()
    row = session.get(SyncRun, run.id)
    assert row.status == "error"
    assert "清理" in row.error
    assert row.finished_at is not None
    assert row.heartbeat_at is None
    assert result["settled"]["sync_run"] == 1


def test_workflow_step_and_run_are_settled(session):
    """素材页的进度条不能停在「执行中」。"""
    from app.services.queue_cleanup import dismiss_failed

    asset = _asset(session, video_file="v.mp4")
    job = _failed_job(session, job_type="understand_video", payload={"asset_id": asset.id})
    run = PipelineRun(asset_id=asset.id, status="running")
    session.add(run)
    session.flush()
    step = PipelineStep(run_id=run.id, step="understand_video", status="running", job_id=job.id)
    session.add(step)
    session.commit()

    dismiss_failed(session)

    session.expire_all()
    assert session.get(PipelineStep, step.id).status == "error"
    assert session.get(PipelineRun, run.id).status == "error"


def test_download_asset_stuck_in_pending_is_marked_failed(session):
    """下载任务没了、素材还显示「下载中」，用户会一直等一个不会发生的下载。"""
    from app.services.queue_cleanup import dismiss_failed

    asset = _asset(session)
    job = _failed_job(session, job_type="download", payload={"asset_id": asset.id})
    session.commit()

    result = dismiss_failed(session)

    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.download_status == "error"
    assert "清理" in row.error
    assert result["settled"]["media_asset"] == 1


def test_download_asset_stuck_in_downloading_is_marked_failed(session):
    """handler 真正写入的进行中状态是 downloading，也必须被清理收尾。"""
    from app.services.queue_cleanup import dismiss_failed

    asset = _asset(session)
    asset.download_status = "downloading"
    job = _failed_job(session, job_type="download", payload={"asset_id": asset.id})
    session.commit()

    result = dismiss_failed(session)

    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.download_status == "error"
    assert "清理" in row.error
    assert result["settled"]["media_asset"] == 1


def test_finished_download_asset_is_not_touched(session):
    """已经下好的素材不能因为清掉一条失败任务就被改坏。"""
    from app.services.queue_cleanup import dismiss_failed

    asset = _asset(session, video_file="v.mp4")
    asset.download_status = "done"
    job = _failed_job(session, job_type="download", payload={"asset_id": asset.id})
    session.commit()

    dismiss_failed(session)

    session.expire_all()
    row = session.get(MediaAsset, asset.id)
    assert row.download_status == "done"
    assert row.error in (None, "")


def test_alerts_attached_to_dismissed_jobs_are_resolved(session):
    """任务都清了，挂在它上面的告警不该还亮着。"""
    from app.services.queue_cleanup import dismiss_failed

    job = _failed_job(session)
    alert = Alert(
        kind="job_failed",
        dedup_key="job-failed:1",
        severity="error",
        status="active",
        title="下载失败",
        message="boom",
        job_id=job.id,
        job_type="download",
    )
    session.add(alert)
    session.commit()

    dismiss_failed(session)

    session.expire_all()
    assert session.get(Alert, alert.id).status == "resolved"


def test_job_type_filter_only_clears_that_type(session):
    from app.services.queue_cleanup import dismiss_failed

    keep = _failed_job(session, job_type="transcribe")
    drop = _failed_job(session, job_type="understand_video")
    session.commit()

    result = dismiss_failed(session, job_type="understand_video")

    assert result["job_ids"] == [drop.id]
    assert result["by_type"] == {"understand_video": 1}
    session.expire_all()
    assert session.get(JobQueue, keep.id).status == "error"


def test_preview_counts_match_what_cleanup_removes(session):
    """确认弹窗里说的数字必须就是真的会被清掉的数字。"""
    from app.services.queue_cleanup import counts_by_type, dismiss_failed

    _failed_job(session, job_type="transcribe")
    _failed_job(session, job_type="transcribe")
    _failed_job(session, job_type="understand_video")
    session.add(JobQueue(job_type="sync", payload={}, status="queued"))
    session.commit()

    preview = counts_by_type(session)
    assert preview == {"transcribe": 2, "understand_video": 1}
    assert sum(preview.values()) == 3

    result = dismiss_failed(session)
    assert result["dismissed"] == 3
    assert result["by_type"] == preview
    assert counts_by_type(session) == {}


def test_cleanup_is_idempotent(session):
    """连点两下不能报错，也不能重复收尾。"""
    from app.services.queue_cleanup import dismiss_failed

    _failed_job(session)
    session.commit()

    first = dismiss_failed(session)
    second = dismiss_failed(session)

    assert first["dismissed"] == 1
    assert second["dismissed"] == 0
    assert second["job_ids"] == []


def test_dismissed_jobs_disappear_from_the_default_queue_listing(session):
    """清完之后队列页必须看不到它，否则用户会以为没清掉。"""
    from app.services.queue_cleanup import dismiss_failed

    job = _failed_job(session)
    session.commit()
    dismiss_failed(session)
    session.expire_all()

    visible = session.scalars(
        select(JobQueue).where(JobQueue.status != "dismissed")
    ).all()
    assert job.id not in {row.id for row in visible}

    # 但按 status 精确筛 "error" 时也不该出现
    errors = session.scalars(select(JobQueue).where(JobQueue.status == "error")).all()
    assert errors == []


def test_dismiss_jobs_cancels_active_crawl_job_and_settles_run(session):
    """删除采集任务时取消活跃 job：置 dismissed、写取消原因、收尾 CrawlRun。"""
    from app.services.queue_cleanup import dismiss_jobs

    task = CrawlTask(platform="xhs", keyword="k", enabled=True)
    session.add(task)
    session.flush()
    job = JobQueue(
        job_type="crawl",
        payload={"task_id": task.id},
        status="running",
        dedup_key=f"crawl:{task.id}",
        locked_at=datetime.utcnow(),
        heartbeat_at=datetime.utcnow(),
    )
    session.add(job)
    session.flush()
    run = CrawlRun(
        task_id=task.id,
        job_id=job.id,
        status="running",
        started_at=datetime.utcnow(),
        heartbeat_at=datetime.utcnow(),
    )
    session.add(run)
    session.commit()

    result = dismiss_jobs(
        session,
        [job],
        reason="采集任务已删除，任务已取消",
        fill_error=True,
    )

    assert result["dismissed"] == 1
    assert result["settled"]["crawl_run"] == 1
    session.expire_all()
    row = session.get(JobQueue, job.id)
    assert row.status == "dismissed"
    assert row.error == "采集任务已删除，任务已取消"
    assert row.dedup_key is None
    assert row.locked_at is None
    assert row.heartbeat_at is None
    crawl_run = session.get(CrawlRun, run.id)
    assert crawl_run.status == "error"
    assert crawl_run.error == "采集任务已删除，任务已取消"
    assert crawl_run.finished_at is not None
    assert crawl_run.heartbeat_at is None


def test_dismiss_jobs_keeps_existing_error_and_skips_already_dismissed(session):
    from app.services.queue_cleanup import dismiss_jobs

    queued = JobQueue(job_type="crawl", payload={"task_id": 1}, status="queued")
    already = JobQueue(job_type="crawl", payload={"task_id": 1}, status="dismissed")
    session.add_all([queued, already])
    session.commit()

    result = dismiss_jobs(session, [queued, already], fill_error=True)

    assert result["dismissed"] == 1
    session.expire_all()
    assert session.get(JobQueue, queued.id).status == "dismissed"
    assert session.get(JobQueue, queued.id).error
    assert session.get(JobQueue, already.id).status == "dismissed"
