"""无人声/无音轨素材的转录状态与工作流传播。

真实问题：部分拉取的视频没有音频流（或只有音乐/静音，VAD 过滤后没有任何文字）。
旧行为把无音轨当成转录失败（重试 + 告警 + 红色 error），把有音轨无人声标成 done
再让下游 analyze 报错/跳过。这里验证从转录结果 → 任务终态 → 工作流步骤 →
素材状态投影 → 下游步骤的整条链路都使用 no_speech 这一内容事实状态。
"""

import asyncio

import pytest
from sqlalchemy import select

from app.models import (
    Alert,
    ContentItem,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    StorageRoot,
    Transcript,
)
from conftest import seed_usable_models


def _make_asset(db, *, transcribe_status="pending", tmp_path=None):
    if tmp_path is not None:
        db.add(StorageRoot(id=1, name="test", path=str(tmp_path), is_default=True))
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=f"no-speech-{id(db)}-{transcribe_status}",
        content_type="video",
        title="无人声测试",
        url="https://example.test/no-speech",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        storage_root_id=1 if tmp_path is not None else None,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status="done",
        transcribe_status=transcribe_status,
    )
    db.add(asset)
    db.commit()
    return asset


def _steps(db, asset_id):
    run = db.scalar(
        select(PipelineRun).where(PipelineRun.asset_id == asset_id).order_by(PipelineRun.id.desc())
    )
    assert run is not None
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    return run, {row.step: row for row in rows}


@pytest.mark.parametrize(
    ("reason", "transcribe_result"),
    [
        (
            "no_audio",
            {
                "language": "",
                "model": "",
                "segments": [],
                "full_text": "",
                "no_speech": True,
                "no_speech_reason": "no_audio",
            },
        ),
        (
            "no_speech",
            {
                "language": "zh",
                "model": "base",
                "segments": [],
                "full_text": "",
                "no_speech": True,
                "no_speech_reason": "no_speech",
            },
        ),
    ],
)
def test_transcribe_no_speech_skips_text_downstream_but_keeps_visual_understanding(
    session, tmp_path, monkeypatch, reason, transcribe_result
):
    from app.core import queue
    from app.domain.jobs import JobFinalOutcome
    from app.services import workflow_engine
    from app.workers import handlers

    seed_usable_models(session)
    asset = _make_asset(session, tmp_path=tmp_path)
    workflow_engine.register_workflow(
        session, asset.id, ["analyze", "breakdown"], commit=True
    )

    job = queue.claim(session, ["transcribe"])
    assert job is not None
    workflow_engine.start_step(session, job)
    session.commit()

    async def fake_transcribe(_path, _options):
        return transcribe_result

    monkeypatch.setattr("app.modules.transcription.transcribe", fake_transcribe)

    outcome = asyncio.run(handlers.handle_transcribe(session, job.payload))
    assert outcome.ok is True
    assert outcome.skip_reason == reason
    queue.finalize_job(
        session,
        job,
        JobFinalOutcome.SUCCEEDED,
        skip_reason=outcome.skip_reason,
        commit=True,
    )

    session.refresh(asset)
    assert asset.transcribe_status == "no_speech"
    assert asset.analyze_status == "skipped"
    # 无人声是内容事实，不是视觉理解的故障：理解仍应入队看画面/声音。
    assert asset.understand_status != "skipped"
    assert asset.process_tier == "basic"
    assert asset.error == ""
    transcript = session.scalar(select(Transcript).where(Transcript.asset_id == asset.id))
    assert transcript is not None and transcript.full_text == ""

    run, steps = _steps(session, asset.id)
    assert run.status == "queued"
    assert steps["transcribe"].status == "skipped"
    assert steps["transcribe"].skip_reason == reason
    assert steps["transcribe"].error == ""
    assert steps["analyze"].status == "skipped"
    assert steps["analyze"].skip_reason == "blocked_by:transcribe"
    assert steps["understand_video"].status == "queued"
    assert steps["understand_video"].skip_reason == ""
    assert steps["breakdown"].status == "skipped"
    assert steps["breakdown"].skip_reason == "blocked_by:transcribe"
    assert steps["breakdown"].error == ""

    # 视频理解允许「转录被跳过」作为前置，因此 public_status 不应再把它列成阻塞项。
    from app.services.workflow_engine import public_status

    status = public_status(session, asset.id)
    by_name = {row["step"]: row for row in status["steps"]}
    assert by_name["understand_video"]["blocked_by"] == []

    session.refresh(job)
    assert job.status == "done"
    assert job.error == ""
    queued = session.query(JobQueue).filter(JobQueue.job_type != "transcribe").all()
    assert [row.job_type for row in queued] == ["understand_video"]
    assert session.query(Alert).filter(Alert.status == "active").count() == 0


def test_no_speech_asset_reused_for_new_workflow_runs_visual_understanding_without_transcribe_job(session):
    from app.services import workflow_engine

    seed_usable_models(session)
    asset = _make_asset(session, transcribe_status="no_speech")
    session.add(Transcript(asset_id=asset.id, full_text="", language="", model=""))
    session.commit()

    result = workflow_engine.register_workflow(
        session, asset.id, ["analyze", "understand_video"], commit=True
    )
    assert len(result.queued_jobs) == 1
    session.refresh(asset)
    assert asset.transcribe_status == "no_speech"
    assert asset.analyze_status == "skipped"
    assert asset.understand_status != "skipped"

    run, steps = _steps(session, asset.id)
    assert run.status == "queued"
    assert steps["transcribe"].status == "skipped"
    assert steps["transcribe"].skip_reason == "no_speech"
    assert steps["analyze"].status == "skipped"
    assert steps["analyze"].skip_reason == "blocked_by:transcribe"
    assert steps["understand_video"].status == "queued"
    jobs = session.query(JobQueue).all()
    assert [job.job_type for job in jobs] == ["understand_video"]


def test_force_transcribe_after_no_speech_requeues_and_clears_skip(session):
    from app.services import workflow_engine

    asset = _make_asset(session, transcribe_status="no_speech")
    session.add(Transcript(asset_id=asset.id, full_text="", language="", model=""))
    session.commit()
    workflow_engine.register_workflow(session, asset.id, ["transcribe"], commit=True)
    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status == "skipped"

    result = workflow_engine.register_workflow(
        session, asset.id, ["transcribe"], force=["transcribe"], commit=True
    )
    assert len(result.queued_jobs) == 1
    _run, steps = _steps(session, asset.id)
    assert steps["transcribe"].status == "queued"
    assert steps["transcribe"].skip_reason == ""
    assert steps["transcribe"].job_id is not None


def test_runner_forwards_success_skip_reason(_engine, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.workers.runner as runner
    from app.domain.jobs import JobOutcome
    from app.services import workflow_engine

    Session = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    db = Session()
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="runner-no-speech",
        content_type="video",
        title="无人声 runner",
        url="https://example.test/runner-no-speech",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(content_id=content.id, download_status="done")
    db.add(asset)
    db.commit()
    asset_id = asset.id
    workflow_engine.register_workflow(db, asset_id, ["transcribe"], commit=True)
    db.close()

    async def fake_transcribe(_db, _payload, job=None):
        return JobOutcome.success(skip_reason="no_audio")

    monkeypatch.setattr(runner, "SessionLocal", Session)
    monkeypatch.setattr(runner, "HANDLERS", {"transcribe": fake_transcribe})
    assert asyncio.run(runner._run_one()) is True

    db = Session()
    step = db.scalar(
        select(PipelineStep)
        .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
        .where(PipelineRun.asset_id == asset_id, PipelineStep.step == "transcribe")
    )
    job = db.scalar(select(JobQueue).where(JobQueue.job_type == "transcribe"))
    asset = db.get(MediaAsset, asset_id)
    assert step.status == "skipped"
    assert step.skip_reason == "no_audio"
    assert job.status == "done" and job.error == ""
    assert asset.transcribe_status == "no_speech"
    assert asset.error == ""
    db.close()
