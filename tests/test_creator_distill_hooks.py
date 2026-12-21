"""博主蒸馏队列钩子与车道/时段注册单测。"""

from datetime import datetime

from sqlalchemy import select

from app.core import ai_schedule
from app.core.queue import enqueue
from app.domain.jobs import HEAVY_JOB_TYPES, lane_of
from app.models import (
    ContentItem,
    CreatorDistillRun,
    EventOutbox,
    JobQueue,
    MediaAsset,
    PlatformAccount,
    Transcript,
)
from app.services import creator_distill_service as cd


def test_job_type_registration_and_lanes():
    assert "creator_distill_video" in HEAVY_JOB_TYPES
    assert "creator_distill_article" not in HEAVY_JOB_TYPES
    assert lane_of("creator_distill_video") == "heavy"
    assert lane_of("creator_distill_article") == "light"
    assert "creator_distill_video" in ai_schedule.AI_JOB_TYPES
    assert "creator_distill_article" in ai_schedule.AI_JOB_TYPES
    # ai_schedule_status 遍历 AI_JOB_TYPES 取 label，缺 key 会 KeyError
    for job_type in ai_schedule.AI_JOB_TYPES:
        assert ai_schedule.AI_JOB_LABELS.get(job_type)


def _account(db):
    acc = PlatformAccount(platform="bilibili", display_name="测试号")
    db.add(acc)
    db.flush()
    return acc


def _work(db, acc, ext, *, with_transcript: bool):
    item = ContentItem(
        account_id=acc.id,
        platform=acc.platform,
        external_id=ext,
        content_type="video",
        title=f"视频{ext}",
        author_id="A1",
        author_name="博主甲",
        published_at=datetime(2026, 1, 1),
        duration_sec=60,
    )
    db.add(item)
    db.flush()
    asset = MediaAsset(
        content_id=item.id,
        download_status="done",
        transcribe_status="done" if with_transcript else "pending",
        video_file="v.mp4",
    )
    db.add(asset)
    db.flush()
    if with_transcript:
        db.add(Transcript(asset_id=asset.id, full_text="转录文本", model="test"))
        db.flush()
    return item, asset


def _supplement_run(db, works):
    corpus_works = [
        {
            "content_id": w.id,
            "asset_id": a.id,
            "title": w.title,
            "status": "need_transcribe",
        }
        for w, a in works
    ]
    run = CreatorDistillRun(
        platform="bilibili",
        author_id="A1",
        author_name="博主甲",
        track="video",
        status="waiting",
        stage="supplement",
        options={"selection": "recent", "max_works": 5, "auto_transcribe": True, "auto_download_missing": False},
        corpus={"works": corpus_works, "counts": {"selected": len(corpus_works)}},
    )
    db.add(run)
    db.flush()
    return run


def test_supplement_advances_to_craft_when_transcribe_completes(session):
    acc = _account(session)
    w1, _a1 = _work(session, acc, "1", with_transcript=True)
    w2, _a2 = _work(session, acc, "2", with_transcript=True)
    w3, a3 = _work(session, acc, "3", with_transcript=False)
    run = _supplement_run(session, [(w1, _a1), (w2, _a2), (w3, a3)])

    job = enqueue(
        session,
        "transcribe",
        {"asset_id": a3.id},
        commit=False,
    )
    session.commit()

    # 转录任务还在排队 → 继续等待
    cd.on_supplement_job_finished(session, "transcribe", {"asset_id": a3.id})
    session.commit()
    session.refresh(run)
    assert run.status == "waiting"
    assert run.stage == "supplement"
    assert session.query(JobQueue).filter_by(job_type="creator_distill_video").count() == 0

    # 模拟转录成功：任务完成 + 转录落库
    job.status = "done"
    a3.transcribe_status = "done"
    session.add(Transcript(asset_id=a3.id, full_text="新转录", model="test"))
    session.flush()

    cd.on_supplement_job_finished(session, "transcribe", {"asset_id": a3.id})
    session.commit()
    session.refresh(run)
    assert run.status == "queued"
    assert run.stage == "craft"
    assert run.corpus["counts"]["usable"] == 3
    assert all(w["status"] == "ready" for w in run.corpus["works"])
    craft_job = session.query(JobQueue).filter_by(job_type="creator_distill_video").one()
    assert craft_job.payload == {"run_id": run.id, "phase": "craft", "cursor": "0"}
    assert craft_job.priority == cd.DISTILL_JOB_PRIORITY

    # 幂等：再调一次不会重复入队
    cd.on_supplement_job_finished(session, "transcribe", {"asset_id": a3.id})
    session.commit()
    assert session.query(JobQueue).filter_by(job_type="creator_distill_video").count() == 1


def test_supplement_ignores_unrelated_asset_and_job_types(session):
    acc = _account(session)
    w1, a1 = _work(session, acc, "1", with_transcript=True)
    w2, a2 = _work(session, acc, "2", with_transcript=True)
    w3, a3 = _work(session, acc, "3", with_transcript=False)
    run = _supplement_run(session, [(w1, a1), (w2, a2), (w3, a3)])
    other, other_asset = _work(session, acc, "9", with_transcript=False)
    session.commit()

    cd.on_supplement_job_finished(session, "transcribe", {"asset_id": other_asset.id})
    session.commit()
    session.refresh(run)
    assert run.status == "waiting"

    # 非 download/transcribe 的任务类型不触发
    cd.on_supplement_job_finished(session, "analyze", {"asset_id": a3.id})
    session.commit()
    session.refresh(run)
    assert run.status == "waiting"

    # 非 dict payload 不炸
    cd.on_supplement_job_finished(session, "transcribe", None)  # type: ignore[arg-type]
    cd.on_supplement_job_finished(session, "transcribe", {})
    session.commit()
    session.refresh(run)
    assert run.status == "waiting"


def test_supplement_fails_run_when_usable_below_minimum(session):
    acc = _account(session)
    w1, a1 = _work(session, acc, "1", with_transcript=True)
    w2, a2 = _work(session, acc, "2", with_transcript=False)
    w2_asset = a2
    # 补料开始就失败：模拟 asset 转录 error
    w2_asset.transcribe_status = "error"
    w2_asset.error = "转码失败"
    run = _supplement_run(session, [(w1, a1), (w2, w2_asset)])
    session.commit()

    cd.on_supplement_job_finished(session, "transcribe", {"asset_id": w2_asset.id})
    session.commit()
    session.refresh(run)
    assert run.status == "error"
    assert "insufficient_corpus" in run.error
    assert run.finished_at is not None
    statuses = {w["content_id"]: w["status"] for w in run.corpus["works"]}
    assert statuses[w2.id] == "failed"
    # 失败也发了状态事件
    ev = session.scalars(
        select(EventOutbox).where(EventOutbox.event == "creator_distill_status")
    ).all()
    assert any(isinstance(e.data, dict) and e.data.get("status") == "error" for e in ev)


def test_on_distill_job_terminal_marks_run_error_without_committing(session):
    acc = _account(session)
    w1, a1 = _work(session, acc, "1", with_transcript=True)
    run = CreatorDistillRun(
        platform="bilibili",
        author_id="A1",
        author_name="博主甲",
        track="video",
        status="running",
        stage="craft",
        corpus={"works": [{"content_id": w1.id, "asset_id": a1.id, "status": "ready"}]},
    )
    session.add(run)
    session.flush()
    job = JobQueue(
        job_type="creator_distill_video",
        payload={"run_id": run.id, "phase": "craft", "cursor": "0"},
        status="error",
        error="模型调用失败",
        attempts=3,
        max_attempts=3,
    )
    session.add(job)
    session.commit()
    run_id = run.id

    cd.on_distill_job_terminal(session, job, error="模型调用失败")
    assert run.status == "error"
    assert "模型调用失败" in run.error
    assert run.finished_at is not None
    # 钩子不提交：回滚后数据库里仍是 running
    session.rollback()
    reloaded = session.get(CreatorDistillRun, run_id)
    assert reloaded is not None
    assert reloaded.status == "running"


def test_on_distill_job_terminal_ignores_finished_or_missing_run(session):
    acc = _account(session)
    w1, a1 = _work(session, acc, "1", with_transcript=True)
    done_run = CreatorDistillRun(
        platform="bilibili",
        author_id="A1",
        track="video",
        status="done",
        stage="finalize",
    )
    session.add(done_run)
    session.flush()
    job = JobQueue(
        job_type="creator_distill_video",
        payload={"run_id": done_run.id},
        status="error",
        error="late failure",
        attempts=1,
        max_attempts=1,
    )
    session.add(job)
    session.flush()
    cd.on_distill_job_terminal(session, job, error="late failure")
    assert done_run.status == "done"

    # payload 没有 run_id / run 不存在 → 不抛异常
    no_run_job = JobQueue(job_type="creator_distill_video", payload={}, status="error")
    session.add(no_run_job)
    session.flush()
    cd.on_distill_job_terminal(session, no_run_job, error="x")
    missing_job = JobQueue(job_type="creator_distill_video", payload={"run_id": 999999}, status="error")
    session.add(missing_job)
    session.flush()
    cd.on_distill_job_terminal(session, missing_job, error="x")
    assert a1.id is not None
