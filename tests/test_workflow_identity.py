"""工作流运行/步骤身份：活动 run 唯一、步骤按 (run_id, step) 定位、单所有者。"""

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models import (
    ContentItem,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    SystemSetting,
    Transcript,
    VideoUnderstanding,
)
from conftest import seed_usable_models


def _asset(db, *, with_results=True):
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=f"id-{id(db)}",
        content_type="video",
        title="身份测试",
        url="https://example.test/v",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status="done",
        transcribe_status="done" if with_results else "",
    )
    db.add(asset)
    db.flush()
    if with_results:
        db.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
        db.add(
            VideoUnderstanding(
                asset_id=asset.id,
                category="other",
                summary="理解",
                dimensions={"visual": "画面"},
                timeline=[{"t": 1, "event": "开场"}],
                status="done",
            )
        )
    db.commit()
    return asset


def test_get_or_create_run_reuses_active_run(session):
    from app.services import workflow_engine

    asset = _asset(session, with_results=False)
    first = workflow_engine.get_or_create_run(session, asset.id)
    session.commit()
    second = workflow_engine.get_or_create_run(session, asset.id)
    assert second.id == first.id


def test_unique_index_blocks_second_active_run(session):
    asset = _asset(session, with_results=False)
    session.add(PipelineRun(asset_id=asset.id, kind="content_processing", status="waiting"))
    session.commit()
    session.add(PipelineRun(asset_id=asset.id, kind="content_processing", status="queued"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_get_or_create_run_recovers_from_concurrent_insert(session, monkeypatch):
    """两个请求同时查到「没有活动 run」时，后者撞唯一索引后应读回已有 run。"""
    from app.services import workflow_engine

    asset = _asset(session, with_results=False)
    existing = PipelineRun(asset_id=asset.id, kind="content_processing", status="waiting")
    session.add(existing)
    session.commit()

    real_active = workflow_engine.active_run
    calls = {"n": 0}

    def racing_active(db, asset_id, *, kind="content_processing"):
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # 第一次查询时对方还没提交
        return real_active(db, asset_id, kind=kind)

    monkeypatch.setattr(workflow_engine, "active_run", racing_active)
    run = workflow_engine.get_or_create_run(session, asset.id)
    assert run.id == existing.id
    assert calls["n"] == 2
    assert session.query(PipelineRun).filter_by(asset_id=asset.id).count() == 1


def test_step_ownership_adopted_by_new_run_leaves_single_owner(session):
    """去重命中旧运行遗留的活任务时，所有权转给新步骤，旧步骤不再挂着同一 job。"""
    from app.core import queue
    from app.services import workflow_engine

    seed_usable_models(session)
    session.add(SystemSetting(key="breakdown_executor", value="internal"))
    asset = _asset(session)

    old_run = PipelineRun(asset_id=asset.id, kind="content_processing", status="cancelled")
    session.add(old_run)
    session.flush()
    existing_job = queue.enqueue(
        session,
        "breakdown",
        {"asset_id": asset.id, "run_id": old_run.id, "step": "breakdown"},
        commit=True,
    )
    old_step = PipelineStep(
        run_id=old_run.id,
        step="breakdown",
        status="queued",
        job_id=existing_job.id,
        payload={"asset_id": asset.id},
    )
    session.add(old_step)
    session.commit()

    new_run = PipelineRun(asset_id=asset.id, kind="content_processing", status="waiting")
    session.add(new_run)
    session.flush()
    new_step = PipelineStep(
        run_id=new_run.id,
        step="breakdown",
        status="ready",
        depends_on=[],
        payload={"asset_id": asset.id},
    )
    session.add(new_step)
    session.commit()

    workflow_engine._queue_ready_steps(session, new_run)
    session.commit()

    session.refresh(old_step)
    session.refresh(new_step)
    assert new_step.status == "queued"
    assert new_step.job_id == existing_job.id
    assert old_step.job_id is None
    assert old_step.status == "skipped"
    assert old_step.skip_reason == "adopted_by_new_run"
    owners = session.scalars(
        select(PipelineStep).where(PipelineStep.job_id == existing_job.id)
    ).all()
    assert [row.id for row in owners] == [new_step.id]


def test_complete_step_rejects_job_not_owning_step(session):
    from app.core import queue
    from app.services import workflow_engine

    asset = _asset(session, with_results=False)
    run = PipelineRun(asset_id=asset.id, kind="content_processing", status="running")
    session.add(run)
    session.flush()
    other_job = JobQueue(job_type="transcribe", payload={"asset_id": asset.id}, status="running")
    session.add(other_job)
    session.flush()
    step = PipelineStep(
        run_id=run.id,
        step="transcribe",
        status="running",
        job_id=other_job.id,
        payload={"asset_id": asset.id},
    )
    session.add(step)
    session.commit()

    stale_job = queue.enqueue(
        session,
        "transcribe",
        {"asset_id": asset.id, "run_id": run.id, "step": "transcribe"},
        commit=True,
    )
    assert stale_job.id != other_job.id
    # payload 指向的步骤行仍归 other_job，不能改它。
    assert workflow_engine.complete_step(session, job=stale_job, failed=False) is False
    session.refresh(step)
    assert step.status == "running"


def test_late_job_completion_does_not_overwrite_parked_external_step(session):
    from app.core import queue
    from app.services import workflow_engine

    asset = _asset(session)
    run = PipelineRun(asset_id=asset.id, kind="content_processing", status="running")
    session.add(run)
    session.flush()
    job = queue.enqueue(
        session,
        "breakdown",
        {"asset_id": asset.id, "run_id": run.id, "step": "breakdown"},
        commit=True,
    )
    step = PipelineStep(
        run_id=run.id,
        step="breakdown",
        status="external",
        job_id=None,
        payload={"asset_id": asset.id},
    )
    session.add(step)
    session.commit()

    assert workflow_engine.complete_step(session, job=job, failed=False) is False
    session.refresh(step)
    assert step.status == "external"
    assert step.job_id is None


def test_external_breakdown_handler_and_finalize_leave_step_parked(session):
    """内部模式下入队的拆解任务，执行时执行器已切外部：步骤保持 external，不被标 done。"""
    from app.core import queue
    from app.workers import handlers
    from app.services import workflow_engine
    from app.models import ViralBreakdown

    seed_usable_models(session)
    session.add(SystemSetting(key="breakdown_executor", value="internal"))
    asset = _asset(session)

    workflow_engine.register_workflow(session, asset.id, ["breakdown"], commit=True)
    job = session.scalar(select(JobQueue).where(JobQueue.job_type == "breakdown"))
    assert job is not None

    # 任务已入队后，用户把执行器切到外部
    row = session.get(SystemSetting, "breakdown_executor")
    row.value = "external"
    job.status = "running"
    session.commit()
    workflow_engine.start_step(session, job)
    session.commit()

    outcome = asyncio.run(handlers.handle_breakdown(session, job.payload, job=job))
    assert outcome.ok
    queue.finalize_job(session, job, "succeeded")

    step = session.scalar(
        select(PipelineStep).where(PipelineStep.step == "breakdown")
    )
    session.refresh(step)
    assert step.status == "external"
    assert step.job_id is None
    breakdown = session.scalar(
        select(ViralBreakdown).where(ViralBreakdown.asset_id == asset.id)
    )
    assert breakdown is not None and breakdown.status == "pending"
