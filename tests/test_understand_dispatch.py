"""视频理解「该不该跑」的判定：没配置就跳过，不记成故障。

用 NAS 上的真实分布做验收基线（见 docs/plans/2026-12-05-understand-executor-and-degradation-design.md）：
292 条理解失败里 277 条（95%）是「配置还没做」，被记成了「系统坏了」。本文件盯住这批。
"""

import pytest
from sqlalchemy import select

from app.models import ContentItem, JobQueue, MediaAsset, PipelineStep, SystemSetting
from conftest import seed_usable_models


def _asset(db, *, status="done", transcript=True):
    """视频已下载（默认还已有转录）。

    健康路径下理解的前置是转录；没有转录时理解只停在 waiting_prerequisite，根本走不到
    判定点。所以默认把转录也置为已完成，让 understand_video 一登记就是 ready。
    """
    from app.models import Transcript

    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=f"ud-{id(db)}-{status}",
        content_type="video",
        title="理解判定测试",
        url="https://example.test/v",
        duration_sec=600,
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
    db.flush()
    if transcript:
        db.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
    db.commit()
    return content, asset


def _step(db, asset_id):
    from app.models import PipelineRun

    run = db.scalar(
        select(PipelineRun)
        .where(PipelineRun.asset_id == asset_id)
        .order_by(PipelineRun.id.desc())
    )
    assert run is not None
    return run, db.scalar(
        select(PipelineStep).where(
            PipelineStep.run_id == run.id, PipelineStep.step == "understand_video"
        )
    )


def _set(db, key, value):
    row = db.scalar(select(SystemSetting).where(SystemSetting.key == key))
    if row is None:
        db.add(SystemSetting(key=key, value=str(value)))
    else:
        row.value = str(value)
    db.commit()


# ------------------------------------------------------------------ decide()


def test_decide_runs_when_both_slots_usable(session):
    from app.services.understand_dispatch import RUN, decide

    seed_usable_models(session)
    _content, asset = _asset(session)
    assert decide(session, asset.id).kind == RUN


def test_decide_skips_when_primary_slot_missing(session):
    from app.services.understand_dispatch import (
        REASON_NO_ASSIGNMENT,
        SKIP,
        decide,
    )

    # 只配封面判类，缺视频理解主槽位。
    seed_usable_models(session, work_types=("cover_classify",))
    _content, asset = _asset(session)
    decision = decide(session, asset.id)
    assert decision.kind == SKIP
    assert decision.reason == REASON_NO_ASSIGNMENT
    assert decision.slot == "video_understanding"


def test_missing_cover_classify_does_not_block_understanding(session):
    """判类槽位没配不该拦住视频理解：它只是「选专属提示词」的优化。

    这里曾经断言「缺 cover_classify 就跳过整个理解」。那是旧语义——四个槽位里
    有两个被当成硬前置。现在留空是用户的合法选择：判类猜不出来就走通用模板
    （``_classify_category`` 已按此降级），不理解整个功能。

    仍然**要求** ``video_understanding``：没有它就没有理解本身。
    """
    from app.services.understand_dispatch import RUN, decide

    seed_usable_models(session, work_types=("video_understanding",))
    _content, asset = _asset(session)
    decision = decide(session, asset.id)
    assert decision.kind == RUN


def test_missing_video_slot_still_skips_and_names_the_slot(session):
    """主槽位没配仍然跳过，并指出是哪个槽位（前端据此给「去配置模型」）。"""
    from app.services.understand_dispatch import (
        REASON_NO_ASSIGNMENT,
        SKIP,
        decide,
    )

    _content, asset = _asset(session)
    decision = decide(session, asset.id)
    assert decision.kind == SKIP
    assert decision.reason == REASON_NO_ASSIGNMENT
    assert decision.slot == "video_understanding"


def test_classify_disabled_drops_the_second_slot_requirement(session):
    """关掉判类后，cover_classify 的配置与本次调用无关，不该继续拦。"""
    from app.services.understand_dispatch import RUN, decide

    seed_usable_models(session, work_types=("video_understanding",))
    _set(session, "process_classify_enabled", "false")
    _content, asset = _asset(session)
    assert decide(session, asset.id).kind == RUN


def test_assigned_but_unusable_is_a_different_reason(session):
    """有分配但模型不可用 ≠ 没分配：前者是"配错了"，后者是"还没配"。"""
    from app.models import ModelAssignment
    from app.services.understand_dispatch import (
        REASON_MODEL_UNUSABLE,
        SKIP,
        decide,
    )

    _content, asset = _asset(session)
    # 分配指向一个不存在的模型：已配置但不可用。
    session.add(ModelAssignment(work_type="video_understanding", primary_model_id=999999))
    session.add(ModelAssignment(work_type="cover_classify", primary_model_id=999999))
    session.commit()
    decision = decide(session, asset.id)
    assert decision.kind == SKIP
    assert decision.reason == REASON_MODEL_UNUSABLE


def test_off_beats_everything(session):
    """用户关掉功能时，即使模型齐全也不跑、也不外派。"""
    from app.services.understand_dispatch import EXECUTOR_OFF, REASON_EXECUTOR_OFF, SKIP, decide

    seed_usable_models(session)
    _set(session, "understand_executor", EXECUTOR_OFF)
    _content, asset = _asset(session)
    decision = decide(session, asset.id)
    assert decision.kind == SKIP
    assert decision.reason == REASON_EXECUTOR_OFF


def test_external_does_not_require_platform_models(session):
    """外派时平台不调模型：先查模型会把"外派"变成"先配齐模型"。"""
    from app.services.understand_dispatch import EXECUTOR_EXTERNAL, EXTERNAL, decide

    _set(session, "understand_executor", EXECUTOR_EXTERNAL)
    _content, asset = _asset(session)
    assert decide(session, asset.id).kind == EXTERNAL


# ------------------------------------------------------------------- 闸门接线


def test_enqueue_skips_without_models_and_creates_no_job(session):
    """P0 验收：无模型时点理解 → 不建 job、步骤 skipped、原因码落库。"""
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    result = register_workflow(session, asset.id, ["understand_video"], commit=True)
    _run, step = _step(session, asset.id)

    assert result.queued_jobs == ()
    assert "understand_video" in result.skipped_steps
    assert step.status == "skipped"
    assert step.skip_reason == "no_assignment"
    assert step.error == ""
    # 一条理解 job 都不能有：有 job 就意味着 worker 会去失败一次。
    assert session.query(JobQueue).filter_by(job_type="understand_video").count() == 0


def test_skip_is_stable_across_refreshes(session):
    """刷新不能把 skipped 冲回 ready——否则跳过等于没跳。"""
    from app.services.workflow_engine import _refresh_waiting_states, register_workflow

    _content, asset = _asset(session)
    register_workflow(session, asset.id, ["understand_video"], commit=True)
    run, _step_row = _step(session, asset.id)
    for _ in range(3):
        _refresh_waiting_states(session, run)
        session.commit()
    _run, step = _step(session, asset.id)
    assert step.status == "skipped"
    assert session.query(JobQueue).filter_by(job_type="understand_video").count() == 0


def test_downstream_is_skipped_not_stuck_waiting(session):
    """理解被跳过 → 拆解也不该永远等一个永远不会完成的前置。"""
    from app.models import PipelineRun
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    register_workflow(session, asset.id, ["breakdown"], commit=True)
    run, step = _step(session, asset.id)
    assert step.status == "skipped"

    rows = {
        row.step: row
        for row in session.scalars(
            select(PipelineStep).where(PipelineStep.run_id == run.id)
        ).all()
    }
    assert rows["breakdown"].status == "skipped"
    assert rows["breakdown"].skip_reason == "blocked_by:understand_video"
    # run 整体应算完成：不再有等待中的步骤，用户不会看到「卡住」。
    assert session.get(PipelineRun, run.id).status == "done"


def test_configuring_models_makes_the_same_request_run(session):
    """配好模型后，同一个请求要真的跑起来（而不是继续返回旧的 skipped）。"""
    from app.services.workflow_engine import register_workflow

    _content, asset = _asset(session)
    register_workflow(session, asset.id, ["understand_video"], commit=True)
    _run, step = _step(session, asset.id)
    assert step.status == "skipped"
    assert session.query(JobQueue).filter_by(job_type="understand_video").count() == 0

    # 把缺的东西补上，再请求一次：跳过必须被撤销并真的入队。
    seed_usable_models(session)
    result = register_workflow(session, asset.id, ["understand_video"], commit=True)
    _run, step = _step(session, asset.id)
    assert step.status == "queued"
    assert step.skip_reason == ""
    assert step.job_id is not None
    assert result.queued_jobs
