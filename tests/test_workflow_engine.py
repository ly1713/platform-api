"""Content workflow DAG: durable dependencies, not handler-side chaining."""

import asyncio

import pytest
from sqlalchemy import select

from app.models import (
    AnalysisResult,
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


def _asset(db, *, status="done"):
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=f"wf-{id(db)}-{status}",
        content_type="video",
        title="工作流测试",
        url="https://example.test/v",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status=status,
    )
    db.add(asset)
    db.commit()
    return content, asset


def _use_internal_breakdown(db):
    """让拆解走平台内部模型（默认执行器是外部，步骤会停在 external）。"""
    db.add(SystemSetting(key="breakdown_executor", value="internal"))
    db.commit()


def _steps(db, asset_id):
    run = db.scalar(
        select(PipelineRun).where(PipelineRun.asset_id == asset_id).order_by(PipelineRun.id.desc())
    )
    assert run is not None
    return run, {row.step: row for row in db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id))}


def test_breakdown_waits_for_transcript_and_understanding(session):
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    result = register_workflow(session, asset.id, ["breakdown"], commit=True)
    run, steps = _steps(session, asset.id)

    # The only immediately runnable step is transcribe; downstream steps stay
    # blocked and have no queue job.
    assert result.queued_jobs
    assert steps["transcribe"].status == "queued"
    assert steps["understand_video"].status == "waiting_prerequisite"
    assert steps["understand_video"].job_id is None
    assert steps["breakdown"].status == "waiting_prerequisite"
    assert steps["breakdown"].job_id is None
    assert run.status == "queued"


def test_breakdown_service_refuses_without_understanding(monkeypatch, session):
    from app.services import breakdown_service

    content, asset = _asset(session)
    session.add(Transcript(asset_id=asset.id, full_text="只有转录", language="zh", model="base"))
    session.commit()
    called = {"llm": False}

    async def fake_llm(*args, **kwargs):
        called["llm"] = True
        return {"data": {}, "usage": {}, "model": "m"}

    monkeypatch.setattr(breakdown_service.breakdown, "run_llm", fake_llm)
    with pytest.raises(breakdown_service.BreakdownInputError, match="视频理解"):
        asyncio.run(breakdown_service.run_breakdown(session, asset.id))
    assert called["llm"] is False


def test_transcribe_success_releases_understand(session):
    from app.services import workflow_engine

    _content, asset = _asset(session)
    seed_usable_models(session)
    workflow_engine.register_workflow(session, asset.id, ["breakdown"], commit=True)
    transcribe_job = session.scalar(select(JobQueue).where(JobQueue.job_type == "transcribe"))
    transcribe_job.status = "running"
    session.commit()
    workflow_engine.start_step(session, transcribe_job)
    session.commit()

    workflow_engine.complete_step(session, job=transcribe_job, failed=False)
    session.commit()
    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status == "done"
    assert steps["understand_video"].status == "queued"
    assert steps["understand_video"].job_id is not None
    assert steps["breakdown"].status == "waiting_prerequisite"


def test_transcribe_failure_does_not_release_downstream(session):
    from app.services import workflow_engine

    _content, asset = _asset(session)
    workflow_engine.register_workflow(session, asset.id, ["breakdown"], commit=True)
    job = session.scalar(select(JobQueue).where(JobQueue.job_type == "transcribe"))
    workflow_engine.complete_step(session, job=job, failed=True, error="whisper crashed")
    session.commit()

    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status == "error"
    assert steps["understand_video"].status == "waiting_prerequisite"
    assert steps["breakdown"].status == "waiting_prerequisite"
    assert session.query(JobQueue).filter_by(job_type="understand_video").count() == 0


def test_understand_success_releases_breakdown(session):
    from app.services import workflow_engine

    _content, asset = _asset(session)
    seed_usable_models(session)
    _use_internal_breakdown(session)
    session.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
    session.commit()
    workflow_engine.register_workflow(session, asset.id, ["breakdown"], commit=True)
    # Existing transcript is seeded as done, so the first queued job is
    # understand_video.
    understand_job = session.scalar(select(JobQueue).where(JobQueue.job_type == "understand_video"))
    assert understand_job is not None
    workflow_engine.complete_step(session, job=understand_job, failed=False)
    session.commit()

    _run, steps = _steps(session, asset.id)
    assert steps["breakdown"].status == "queued"
    assert steps["breakdown"].job_id is not None


def test_external_breakdown_parks_step_without_a_job(session):
    """默认外部执行器：理解完成后拆解停在 external 等回传，不建内部 job。"""
    from app.services import workflow_engine
    from app.models import ViralBreakdown

    _content, asset = _asset(session)
    seed_usable_models(session)
    session.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
    session.commit()
    workflow_engine.register_workflow(session, asset.id, ["breakdown"], commit=True)
    understand_job = session.scalar(select(JobQueue).where(JobQueue.job_type == "understand_video"))
    assert understand_job is not None
    workflow_engine.complete_step(session, job=understand_job, failed=False)
    session.commit()

    _run, steps = _steps(session, asset.id)
    assert steps["breakdown"].status == "external"
    assert steps["breakdown"].job_id is None
    assert session.query(JobQueue).filter_by(job_type="breakdown").count() == 0
    row = session.scalar(select(ViralBreakdown).where(ViralBreakdown.asset_id == asset.id))
    assert row is not None and row.status == "pending"


def test_force_rerun_keeps_prerequisites(session):
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    register_workflow(session, asset.id, ["breakdown"], commit=True)
    register_workflow(
        session,
        asset.id,
        ["breakdown"],
        options={"force": True},
        force=["breakdown"],
        commit=True,
    )
    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status in {"queued", "running", "done"}
    assert steps["breakdown"].status == "waiting_prerequisite"
    assert steps["breakdown"].job_id is None


def test_duplicate_request_does_not_duplicate_jobs(session):
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    register_workflow(session, asset.id, ["breakdown"], commit=True)
    register_workflow(session, asset.id, ["breakdown"], commit=True)
    assert session.query(JobQueue).filter_by(job_type="transcribe").count() == 1
    assert session.query(JobQueue).filter_by(job_type="breakdown").count() == 0


def test_existing_results_are_reused_for_prerequisites(session):
    from app.services.workflow_engine import register_workflow

    content, asset = _asset(session)
    # 拆解依赖 text_analysis 槽位：没配模型时它会被标成 skipped（留空即不运行），
    # 那样测的就不是「复用已有结果」了。
    seed_usable_models(session)
    _use_internal_breakdown(session)
    session.add(Transcript(asset_id=asset.id, full_text="已有转录", language="zh", model="base"))
    session.add(
        VideoUnderstanding(
            asset_id=asset.id,
            category="other",
            summary="已有理解",
            dimensions={"visual": "画面"},
            timeline=[{"t": 1, "event": "开场"}],
            status="done",
        )
    )
    session.commit()
    result = register_workflow(session, asset.id, ["breakdown"], commit=True)
    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status == "done"
    assert steps["understand_video"].status == "done"
    assert steps["breakdown"].status == "queued"
    assert result.queued_jobs


def test_existing_target_is_not_rebilled_without_force(session):
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    seed_usable_models(session)
    _use_internal_breakdown(session)
    session.add(Transcript(asset_id=asset.id, full_text="已有转录", language="zh", model="base"))
    session.add(
        VideoUnderstanding(
            asset_id=asset.id,
            category="other",
            summary="已有理解",
            dimensions={"visual": "画面"},
            timeline=[{"t": 1, "event": "开场"}],
            status="done",
        )
    )
    session.commit()
    register_workflow(session, asset.id, ["breakdown"], commit=True)
    first = session.scalar(select(JobQueue).where(JobQueue.job_type == "breakdown"))
    assert first is not None
    first.status = "done"
    step = session.scalar(select(PipelineStep).where(PipelineStep.step == "breakdown"))
    step.status = "done"
    run = session.get(PipelineRun, step.run_id)
    run.status = "done"
    session.commit()

    register_workflow(session, asset.id, ["breakdown"], commit=True)
    assert session.query(JobQueue).filter_by(job_type="breakdown").count() == 1


def test_failed_understand_does_not_set_shared_asset_error(session):
    from app.services import workflow_engine
    from app.services.asset_state import refresh_asset_after_step

    _content, asset = _asset(session)
    seed_usable_models(session)
    workflow_engine.register_workflow(session, asset.id, ["understand_video"], commit=True)
    job = session.scalar(select(JobQueue).where(JobQueue.job_type == "transcribe"))
    job.status = "done"
    workflow_engine.complete_step(session, job=job, failed=False)
    session.commit()
    understand_job = session.scalar(select(JobQueue).where(JobQueue.job_type == "understand_video"))
    workflow_engine.complete_step(session, job=understand_job, failed=True, error="vision failed")
    refresh_asset_after_step(session, "understand_video", {"asset_id": asset.id}, failed=True, error="vision failed")
    session.refresh(asset)
    assert asset.understand_status == "error"
    assert asset.error == ""


def test_skipped_understand_projects_to_asset_status(session):
    """跳过必须同步到素材列，否则素材还挂着上一次的错误。

    真实故障（2026-12-07 NAS，素材 4027）：闸门把步骤标成 ``skipped/left_empty``
    （07:31:40.972），素材 ``understand_status`` 仍是 ``error``（07:31:40.876）。
    原因是跳过发生在 ``_settle`` 的第二轮：调用方早已返回，只有**最初**那次入队
    调用会顺手同步素材，第二轮没人管。界面于是一个已完成跳过的素材显示成红色失败。
    """
    from app.services import workflow_engine

    _content, asset = _asset(session)
    asset.understand_status = "error"  # 上一次失败留下的旧值
    session.commit()
    # 不配 video_understanding 模型 = 用户留空，闸门会判 SKIP。
    workflow_engine.register_workflow(
        session, asset.id, ["transcribe", "understand_video"], commit=True
    )
    job = session.scalar(select(JobQueue).where(JobQueue.job_type == "transcribe"))
    job.status = "done"
    workflow_engine.complete_step(session, job=job, failed=False)
    session.commit()

    session.refresh(asset)
    assert asset.understand_status == "skipped"
    step = session.scalar(
        select(PipelineStep).where(PipelineStep.step == "understand_video")
    )
    assert step.status == "skipped"
    assert step.skip_reason


def test_empty_transcript_skips_analyze_without_job(session):
    """转录完成但文本为空（纯音乐/无人声）→ analyze 判成已跳过，不建任务不报错。

    真实故障（2026-12-16 NAS）：VAD 把整段无人声音频滤光，transcribe 标 done、
    full_text 为空；工作流照常放行 analyze，handler 抛错重试三次，14 条失败任务
    点亮 15 条活跃告警。空转录是内容事实，不是运行故障，应显示「已跳过」。
    """
    from app.services import workflow_engine

    seed_usable_models(session)
    _content, asset = _asset(session)
    asset.transcribe_status = "done"
    asset.analyze_status = "error"  # 上一次失败留下的旧值，跳过必须把它收干净
    session.add(Transcript(asset_id=asset.id, full_text="  \n ", language="en", model="base"))
    session.commit()

    workflow_engine.register_workflow(session, asset.id, ["analyze"], commit=True)

    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status == "done"
    assert steps["analyze"].status == "skipped"
    assert steps["analyze"].skip_reason == "empty_transcript"
    assert steps["analyze"].error == ""
    assert session.query(JobQueue).filter_by(job_type="analyze").count() == 0
    session.refresh(asset)
    assert asset.analyze_status == "skipped"


def test_non_empty_transcript_still_queues_analyze(session):
    """有文字时闸门不能误伤：analyze 照常入队。"""
    from app.services import workflow_engine

    seed_usable_models(session)
    _content, asset = _asset(session)
    asset.transcribe_status = "done"
    session.add(Transcript(asset_id=asset.id, full_text="有一句人话", language="zh", model="base"))
    session.commit()

    workflow_engine.register_workflow(session, asset.id, ["analyze"], commit=True)

    _run, steps = _steps(session, asset.id)
    assert steps["analyze"].status == "queued"
    assert session.query(JobQueue).filter_by(job_type="analyze").count() == 1


def test_public_status_explains_blockers(session):
    from app.services.workflow_engine import public_status, register_workflow

    _content, asset = _asset(session)
    register_workflow(session, asset.id, ["breakdown"], commit=True)
    status = public_status(session, asset.id)
    by_name = {row["step"]: row for row in status["steps"]}
    assert by_name["transcribe"]["status"] == "queued"
    assert by_name["understand_video"]["blocked_by"] == ["transcribe"]
    assert by_name["breakdown"]["blocked_by"] == ["transcribe", "understand_video"]


def test_unfinished_download_cannot_start_processing(session):
    from app.services.workflow_engine import WorkflowInputError, register_workflow

    _content, asset = _asset(session, status="pending")
    with pytest.raises(WorkflowInputError, match="尚未下载"):
        register_workflow(session, asset.id, ["transcribe"])


def test_force_transcribe_creates_new_job_after_done(session):
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    register_workflow(session, asset.id, ["transcribe"], commit=True)
    first = session.scalar(select(JobQueue).where(JobQueue.job_type == "transcribe"))
    first.status = "done"
    workflow_row = session.scalar(
        select(PipelineStep).where(PipelineStep.step == "transcribe")
    )
    workflow_row.status = "done"
    run = session.get(PipelineRun, workflow_row.run_id)
    run.status = "done"
    session.commit()

    register_workflow(
        session, asset.id, ["transcribe"], force=["transcribe"], commit=True
    )
    jobs = session.scalars(select(JobQueue).where(JobQueue.job_type == "transcribe")).all()
    assert len(jobs) == 2
    assert jobs[-1].status == "queued"


def test_force_understand_does_not_hide_unfinished_transcript(session):
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    seed_usable_models(session)
    session.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
    session.commit()
    register_workflow(session, asset.id, ["understand_video"], commit=True)
    # Mark legacy transcript-derived step done, but transaction is still in
    # flight; a forced understand rerun must remain queued for the step but
    # cannot bypass its declared prerequisite.
    register_workflow(
        session,
        asset.id,
        ["understand_video"],
        force=["understand_video"],
        commit=True,
    )
    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status == "done"
    assert steps["understand_video"].status == "queued"


def test_workflow_api_exposes_waiting_prerequisite(client, session):
    from app.services.workflow_engine import register_workflow

    content, asset = _asset(session)
    register_workflow(session, asset.id, ["breakdown"], commit=True)
    body = client.get(f"/api/pipeline/assets/{asset.id}").json()
    by_name = {row["step"]: row for row in body["steps"]}
    assert by_name["breakdown"]["status"] == "waiting_prerequisite"
    assert by_name["breakdown"]["job_id"] is None


def test_workflow_api_returns_empty_contract_for_legacy_asset(client, session):
    _content, asset = _asset(session)
    response = client.get(f"/api/pipeline/assets/{asset.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["asset_id"] == asset.id
    assert body["run_id"] is None
    assert body["status"] == "not_started"
    assert body["steps"] == []


def test_runner_releases_next_step_only_after_success(_engine, monkeypatch):
    """Real runner path: transcribe success advances understanding exactly once."""
    import asyncio

    from sqlalchemy.orm import sessionmaker

    import app.workers.runner as runner
    from app.services.workflow_engine import register_workflow

    Session = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    db = Session()
    content, asset = _asset(db)
    seed_usable_models(db)
    register_workflow(db, asset.id, ["breakdown"], commit=True)
    db.close()

    calls: list[str] = []

    async def fake_transcribe(db, payload, job=None):
        calls.append("transcribe")
        db.add(Transcript(asset_id=payload["asset_id"], full_text="真实转录", language="zh", model="base"))
        db.commit()

    monkeypatch.setattr(runner, "SessionLocal", Session)
    monkeypatch.setattr(
        runner,
        "HANDLERS",
        {"transcribe": fake_transcribe, "understand_video": lambda *a, **k: _unexpected()},
    )
    assert asyncio.run(runner._run_one()) is True

    db = Session()
    _run, steps = _steps(db, asset.id)
    assert calls == ["transcribe"]
    assert steps["transcribe"].status == "done"
    assert steps["understand_video"].status == "queued"
    assert db.query(JobQueue).filter_by(job_type="understand_video").count() == 1
    db.close()


def _unexpected():
    raise AssertionError("downstream handler must not run in the same runner turn")


def test_park_external_fallback_only_touches_active_run(session):
    """按 asset_id 兜底找步骤时，不能命中已结束的旧 run 里的 external 步骤。"""
    from app.services import workflow_engine

    _content, asset = _asset(session)
    old_run = PipelineRun(asset_id=asset.id, status="cancelled")
    session.add(old_run)
    session.flush()
    old_step = PipelineStep(
        run_id=old_run.id, step="breakdown", status="external", job_id=None
    )
    session.add(old_step)
    session.commit()

    assert (
        workflow_engine.park_external(
            session, asset_id=asset.id, step="breakdown"
        )
        is None
    )
    session.refresh(old_step)
    assert old_step.status == "external"

    active_run = PipelineRun(asset_id=asset.id, status="running")
    session.add(active_run)
    session.flush()
    active_step = PipelineStep(
        run_id=active_run.id, step="breakdown", status="ready", job_id=None
    )
    session.add(active_step)
    session.commit()

    parked = workflow_engine.park_external(
        session, asset_id=asset.id, step="breakdown"
    )

    assert parked is not None
    assert parked.id == active_step.id
    assert parked.status == "external"
    assert parked.job_id is None
