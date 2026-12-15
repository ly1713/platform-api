"""四个模型槽位全部可留空：留空即「跳过」，绝不记成失败任务。

这是「所有模型都必须能留空」这条要求的可执行版本。留空有三种错误实现方式，
本文件逐个钉死：

1. 留空后照旧入队，worker 里抛 ``ModelConfigError`` → 变成一条失败任务
   （正是要消灭的东西：把「我没要这个功能」放大成重试 + 告警）；
2. 留空后步骤永远停在 ``waiting_prerequisite`` → 界面显示「等待前置」，用户
   一直等一个不会来的加工；
3. 留空后连带把不依赖它的步骤也拖下水（例如判类留空拖垮视频理解）。

对应地，每个用例都断言：步骤状态是 ``skipped``、**没有** job 被创建、
下游步骤跟着跳过而不是卡住。
"""

import pytest
from sqlalchemy import select

from app.models import (
    ContentItem,
    JobQueue,
    MediaAsset,
    ModelAssignment,
    PipelineRun,
    PipelineStep,
    SystemSetting,
    Transcript,
)
from conftest import seed_usable_models


def _asset(db, *, transcript=True):
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=f"le-{id(db)}",
        content_type="video",
        title="留空语义测试",
        url="https://example.test/v",
        duration_sec=600,
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path=f"douyin/{content.id}",
        video_file="v.mp4",
        download_status="done",
        transcribe_status="done" if transcript else "",
    )
    db.add(asset)
    db.flush()
    if transcript:
        db.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
    db.commit()
    return asset


def _leave_empty(db, *work_types):
    """模拟用户在界面上对某些槽位点「留空」。"""
    for work_type in work_types:
        db.add(ModelAssignment(work_type=work_type, left_empty=True))
    db.commit()


def _steps(db, asset_id):
    run = db.scalar(
        select(PipelineRun)
        .where(PipelineRun.asset_id == asset_id)
        .order_by(PipelineRun.id.desc())
    )
    assert run is not None
    return {
        row.step: row
        for row in db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    }


def _job_count(db, job_type):
    return db.query(JobQueue).filter_by(job_type=job_type).count()


def test_text_analysis_left_empty_skips_analyze_without_a_job(session):
    """文字分析留空 → 「分析速览」标成已跳过，不建 job，更不产生失败任务。"""
    from app.services.workflow_engine import register_workflow

    _leave_empty(session, "text_analysis")
    asset = _asset(session)
    register_workflow(session, asset.id, ["analyze"], commit=True)

    steps = _steps(session, asset.id)
    assert steps["analyze"].status == "skipped"
    assert steps["analyze"].skip_reason == "slot:text_analysis:left_empty"
    assert steps["analyze"].error == ""
    assert _job_count(session, "analyze") == 0
    # 转录照常跑：它不依赖任何模型槽位（本地 faster-whisper）。
    assert steps["transcribe"].status in {"queued", "running", "done"}


def test_text_analysis_never_configured_also_skips(session):
    """「从来没配」与「主动留空」后果一样，但原因码不同（前者去配，后者已决定）。"""
    from app.services.workflow_engine import register_workflow

    asset = _asset(session)
    register_workflow(session, asset.id, ["analyze"], commit=True)

    steps = _steps(session, asset.id)
    assert steps["analyze"].status == "skipped"
    assert steps["analyze"].skip_reason == "slot:text_analysis:no_assignment"
    assert _job_count(session, "analyze") == 0


def test_breakdown_left_empty_skips_instead_of_failing(session):
    """文字分析留空 → 爆款拆解跟着跳过（它靠文字分析出报告），不报错。

    拆解的前置是视频理解，所以要先让理解完成，拆解才会进入 READY 并走到闸门。
    """
    from app.services.workflow_engine import complete_step, register_workflow

    seed_usable_models(session, work_types=("video_understanding", "cover_classify"))
    session.add(SystemSetting(key="breakdown_executor", value="internal"))
    _leave_empty(session, "text_analysis")
    asset = _asset(session)
    register_workflow(session, asset.id, ["breakdown"], commit=True)

    understand_job = session.scalar(
        select(JobQueue).where(JobQueue.job_type == "understand_video")
    )
    assert understand_job is not None
    complete_step(session, job=understand_job, failed=False)
    session.commit()

    steps = _steps(session, asset.id)
    assert steps["breakdown"].status == "skipped"
    assert steps["breakdown"].skip_reason == "slot:text_analysis:left_empty"
    assert steps["breakdown"].error == ""
    assert _job_count(session, "breakdown") == 0


def test_assigning_text_model_makes_the_same_request_run(session):
    """配好模型后，同一条请求真的会跑——跳过不是死路。"""
    from app.services.workflow_engine import register_workflow

    asset = _asset(session)
    register_workflow(session, asset.id, ["analyze"], commit=True)
    assert _steps(session, asset.id)["analyze"].status == "skipped"

    seed_usable_models(session, work_types=("text_analysis",))
    register_workflow(session, asset.id, ["analyze"], commit=True)
    steps = _steps(session, asset.id)
    assert steps["analyze"].status in {"queued", "running", "done"}
    assert _job_count(session, "analyze") == 1


def test_cover_classify_left_empty_still_runs_understanding(session):
    """判类留空 → 视频理解照跑（降级用通用模板），不被一个可选项拦住。

    ``cover_classify`` 只是「按类型挑专属提示词」的优化。把它当硬前置，
    等于用用户明确不要的东西惩罚他明确要的功能。
    """
    from app.services.workflow_engine import register_workflow

    seed_usable_models(session, work_types=("video_understanding",))
    _leave_empty(session, "cover_classify")
    asset = _asset(session)
    register_workflow(session, asset.id, ["understand_video"], commit=True)

    steps = _steps(session, asset.id)
    assert steps["understand_video"].status in {"queued", "running"}
    assert _job_count(session, "understand_video") == 1


def test_video_understanding_left_empty_skips_and_releases_breakdown(session):
    """视频理解留空 → 理解跳过，拆解跟着跳过，而不是卡在「等待前置」。"""
    from app.services.workflow_engine import register_workflow

    seed_usable_models(session, work_types=("text_analysis", "cover_classify"))
    _leave_empty(session, "video_understanding")
    asset = _asset(session)
    register_workflow(session, asset.id, ["breakdown"], commit=True)

    steps = _steps(session, asset.id)
    assert steps["understand_video"].status == "skipped"
    # 下游不能停在 waiting_prerequisite：那个前置永远不会完成。
    assert steps["breakdown"].status == "skipped"
    assert steps["breakdown"].skip_reason == "blocked_by:understand_video"
    assert _job_count(session, "understand_video") == 0


def test_all_slots_left_empty_produces_no_failed_jobs(session):
    """全部留空 → 整条加工全部跳过，队列里一条失败都没有。"""
    from app.services.workflow_engine import register_workflow

    _leave_empty(
        session, "text_analysis", "cover_classify", "video_understanding", "prefilter"
    )
    asset = _asset(session)
    # 请求 analyze + breakdown：前者验证独立步骤，后者验证「理解也留空」的连锁跳过。
    register_workflow(session, asset.id, ["analyze", "breakdown"], commit=True)

    steps = _steps(session, asset.id)
    for name in ("analyze", "understand_video", "breakdown"):
        assert steps[name].status == "skipped", f"{name} 应该是已跳过"
        assert steps[name].error == ""
    assert session.query(JobQueue).filter_by(status="error").count() == 0


def test_left_empty_does_not_hide_a_broken_assignment(session):
    """留空标记不能盖住「配了模型但那个模型坏了」——那是真失败，必须可见。"""
    from app.services.workflow_engine import register_workflow

    # 配了一个不存在的模型 id：分配存在但不可用。
    session.add(ModelAssignment(work_type="text_analysis", primary_model_id=999999))
    session.commit()
    asset = _asset(session)
    register_workflow(session, asset.id, ["analyze"], commit=True)

    steps = _steps(session, asset.id)
    # 仍然入队：由 worker 报出「模型不可用」，变成可见的失败，而不是绿色「已跳过」。
    assert steps["analyze"].status in {"queued", "running"}
    assert _job_count(session, "analyze") == 1
