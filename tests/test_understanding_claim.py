"""视频理解认领租约：外派后谁能做、迟到回传怎么挡、失联怎么收。"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import (
    ContentItem,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    SystemSetting,
    Transcript,
    UnderstandingClaim,
    VideoUnderstanding,
)


def _asset(db):
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=f"uc-{id(db)}",
        content_type="video",
        title="认领测试",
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
    )
    db.add(asset)
    db.flush()
    db.add(Transcript(asset_id=asset.id, full_text="转录", language="zh", model="base"))
    db.commit()
    return asset


def _set(db, key, value):
    row = db.scalar(select(SystemSetting).where(SystemSetting.key == key))
    if row is None:
        db.add(SystemSetting(key=key, value=str(value)))
    else:
        row.value = str(value)
    db.commit()


def _external_asset(db, *, fallback=True):
    """造一条「已判定外派」的素材：external 模式 + 步骤停在 external。"""
    from app.services.workflow_engine import register_workflow

    _set(db, "understand_executor", "external")
    if fallback:
        _set(db, "understand_internal_fallback", "true")
    asset = _asset(db)
    register_workflow(db, asset.id, ["breakdown"], commit=True)
    run = db.scalar(
        select(PipelineRun).where(PipelineRun.asset_id == asset.id).order_by(PipelineRun.id.desc())
    )
    step = db.scalar(
        select(PipelineStep).where(
            PipelineStep.run_id == run.id, PipelineStep.step == "understand_video"
        )
    )
    assert step.status == "external"
    return asset, run, step


def test_external_step_creates_no_job(session):
    """外派不建 job：claim() 会把 AI 类 job 整体挡在时间窗外，建了只会白等。"""
    from app.models import JobQueue

    asset, _run, _step = _external_asset(session)
    assert session.query(JobQueue).filter_by(job_type="understand_video").count() == 0
    # 但素材仍被视为「在途」，热榜门控不会为它反复建 run。
    from app.services.workflow_engine import active_understand_reservations

    assert asset.id in active_understand_reservations(session)


def test_claim_requires_external_state(session):
    """internal 模式下不该能认领：否则同一条素材会被平台和 agent 同时加工。"""
    from app.services.understanding_claim import ClaimConflict, claim_understanding
    from app.services.workflow_engine import register_workflow

    asset = _asset(session)
    register_workflow(session, asset.id, ["understand_video"], commit=True)
    with pytest.raises(ClaimConflict, match="等待外部理解"):
        claim_understanding(session, asset.id, agent_name="a1")


def test_claim_is_idempotent_for_same_agent(session):
    from app.services.understanding_claim import claim_understanding

    asset, _run, _step = _external_asset(session)
    first, _ = claim_understanding(session, asset.id, agent_name="a1")
    token = first.lease_token
    second, _ = claim_understanding(session, asset.id, agent_name="a1")
    # 换 token 会让上一次调用拿到的凭据立刻失效，是纯粹的坑。
    assert second.lease_token == token
    assert second.attempts == 1, "幂等重复认领不该增加 attempts"


def test_other_agent_is_blocked_while_lease_live(session):
    from app.services.understanding_claim import ClaimConflict, claim_understanding

    asset, _run, _step = _external_asset(session)
    claim_understanding(session, asset.id, agent_name="a1")
    with pytest.raises(ClaimConflict, match="已被 a1 认领"):
        claim_understanding(session, asset.id, agent_name="a2")


def test_takeover_after_lease_expires(session):
    from app.services.understanding_claim import claim_understanding

    asset, _run, _step = _external_asset(session)
    first, _ = claim_understanding(session, asset.id, agent_name="a1")
    # 必须先取字符串：first 与 second 是同一个 ORM 实例，换手后它也跟着变。
    first_token = first.lease_token
    later = first.lease_until + timedelta(minutes=1)
    second, _ = claim_understanding(session, asset.id, agent_name="a2", now=later)
    assert second.agent_name == "a2"
    assert second.lease_token != first_token
    assert second.attempts == 2


def test_exhausted_after_max_attempts(session):
    from app.services.understanding_claim import ClaimExhausted, claim_understanding

    _set(session, "understand_max_attempts", "2")
    asset, _run, _step = _external_asset(session)
    c1, _ = claim_understanding(session, asset.id, agent_name="a1")
    c2, _ = claim_understanding(
        session, asset.id, agent_name="a2", now=c1.lease_until + timedelta(minutes=1)
    )
    with pytest.raises(ClaimExhausted):
        claim_understanding(
            session, asset.id, agent_name="a3", now=c2.lease_until + timedelta(minutes=1)
        )


def test_stale_token_cannot_overwrite_after_takeover(session):
    """A 的租约过期后 B 接手，A 迟到的回传不能覆盖 B 的结果。"""
    from app.services.understanding_claim import (
        ClaimConflict,
        claim_understanding,
        report_understanding,
    )

    asset, _run, _step = _external_asset(session)
    first, _ = claim_understanding(session, asset.id, agent_name="a1")
    stale_token = first.lease_token
    later = first.lease_until + timedelta(minutes=1)
    claim_understanding(session, asset.id, agent_name="a2", now=later)
    with pytest.raises(ClaimConflict, match="凭据不匹配"):
        report_understanding(session, asset.id, stale_token, {"summary": "迟到"}, now=later)


def test_report_writes_provenance_and_releases_downstream(session):
    """回传要记「谁产出的、哪版契约」，并把下游拆解放行。"""
    from app.services.understanding_claim import claim_understanding, report_understanding

    asset, run, step = _external_asset(session)
    claim, _ = claim_understanding(session, asset.id, agent_name="my-agent")
    report_understanding(
        session,
        asset.id,
        claim.lease_token,
        {
            "summary": "外部理解",
            "dimensions": {"镜头语言": "手持"},
            "timeline": [{"t": 0, "event": "开场"}],
        },
        agent_name="my-agent",
    )

    row = session.scalar(select(VideoUnderstanding).where(VideoUnderstanding.asset_id == asset.id))
    assert row.status == "done"
    assert row.produced_by == "my-agent"
    assert row.contract_version == "ext-v1"
    assert row.summary == "外部理解"

    session.refresh(step)
    assert step.status == "done"
    breakdown = session.scalar(
        select(PipelineStep).where(
            PipelineStep.run_id == run.id, PipelineStep.step == "breakdown"
        )
    )
    # 理解完成 → 拆解应被放行（外派模式下拆解自己再判定，这里只关心它不再等前置）。
    assert breakdown.status in {"queued", "external", "skipped"}


def test_report_rejects_malformed_payload(session):
    from app.services.understanding_claim import claim_understanding, report_understanding

    asset, _run, _step = _external_asset(session)
    claim, _ = claim_understanding(session, asset.id, agent_name="a1")
    with pytest.raises(ValueError):
        report_understanding(session, asset.id, claim.lease_token, "不是对象")


def test_reconcile_releases_then_errors_when_exhausted(session):
    """失联是唯一出口：先还回队列，用尽次数后落成可见 error，绝不静默卡住。"""
    from app.services.understanding_claim import (
        claim_understanding,
        reconcile_claims,
    )

    _set(session, "understand_max_attempts", "1")
    asset, _run, step = _external_asset(session, fallback=False)
    claim, _ = claim_understanding(session, asset.id, agent_name="a1")

    out = reconcile_claims(session, now=claim.lease_until + timedelta(minutes=1))
    assert out["exhausted"] == 1
    session.refresh(step)
    assert step.status == "error"
    assert "均未回传" in step.error
    assert session.scalar(select(UnderstandingClaim).where(UnderstandingClaim.asset_id == asset.id)).lease_token == ""


def test_reconcile_falls_back_only_when_user_enabled_it(session):
    """兜底要显式打开：它是再压一次片（实测 313 秒），默认兜底等于悄悄烧算力。"""
    from app.models import JobQueue
    from app.services.understanding_claim import claim_understanding, reconcile_claims

    _set(session, "understand_max_attempts", "1")
    asset, _run, step = _external_asset(session, fallback=True)
    claim, _ = claim_understanding(session, asset.id, agent_name="a1")

    out = reconcile_claims(session, now=claim.lease_until + timedelta(minutes=1))
    assert out["fallback"] == 1
    session.refresh(step)
    # 兜底必须真的落成 job：只把状态改成 ready 而不入队，会一直停在「等下一次
    # settle」，而那一刻可能永远不来（没有新的入队请求）。
    assert step.status == "queued"
    assert session.query(JobQueue).filter_by(job_type="understand_video").count() == 1
