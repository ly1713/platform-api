"""转录外移（本机 GPU agent）通道：认领 / 心跳 / 回传 / 释放 / 超时回收 / 存量补录。

钉住外部 agent 真正会走的那条路，以及几条红线：

- worker 在 ``PLATFORM_TRANSCRIBE_EXECUTOR=external`` 下不再领取 ``transcribe``；
- 只读 Key 不能认领/回传；错误 token、过期租约、非 external 模式一律 409；
- 回传结果走契约校验，坏数据 422 且租约保留（可修正重传）；
- 结果落库复用 ``transcribe_service``：Transcript、素材状态、步骤、事件、
  重试额度与内部 worker 同一套规则；
- worker 的 ``reset_stale_running`` 不能抢走租约仍有效的外部任务。
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.core import queue
from app.domain.jobs import LANE_HEAVY, LANE_LIGHT
from app.models import (
    ApiKey,
    ContentItem,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    StorageRoot,
    Transcript,
)
from app.services import external_transcribe as ext_svc
from app.services.workflow_engine import register_workflow


# --------------------------------------------------------------------------- 夹具


@pytest.fixture()
def external_mode(monkeypatch):
    monkeypatch.setattr(settings, "transcribe_executor", "external")


@pytest.fixture()
def session_factory(_engine, external_mode):
    return sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)


def _api_key(db, scopes, name="gpu-agent"):
    from app.core import api_auth

    raw, key_hash, prefix = api_auth.generate_key()
    row = ApiKey(
        name=name,
        key_hash=key_hash,
        prefix=prefix,
        scopes=list(scopes),
        enabled=True,
        rate_limit_per_min=600,
    )
    db.add(row)
    db.commit()
    return raw


def _make_asset(
    db,
    tmp_path,
    *,
    external_id="tr1",
    content_type="video",
    transcribe_status="pending",
    download_status="done",
    with_media=True,
    video_file="v.mp4",
):
    root = db.query(StorageRoot).first()
    if root is None:
        root = StorageRoot(name="root", path=str(tmp_path), is_default=True)
        db.add(root)
        db.flush()
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id=external_id,
        content_type=content_type,
        title=f"素材 {external_id}",
        url=f"https://example.test/{external_id}",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        storage_root_id=root.id,
        relative_path=f"douyin/{external_id}",
        video_file=video_file if with_media else "",
        download_status=download_status,
        transcribe_status=transcribe_status,
    )
    db.add(asset)
    db.flush()
    if with_media and video_file:
        from app.core import storage

        directory = storage.resolve_asset_dir(db, asset)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, video_file), "wb") as fh:
            fh.write(b"\x00" * 64)
    db.commit()
    return asset


def _enqueue_transcribe(db, asset_id):
    reg = register_workflow(db, asset_id, ["transcribe"], force=["transcribe"], commit=True)
    # WorkflowRegistration.queued_jobs 装的是本次入队的 PipelineStep id，
    # 任务行 id 记在步骤的 job_id 上。
    assert reg.queued_jobs, f"应当入队，实际 skipped={reg.skipped}"
    step = db.get(PipelineStep, reg.queued_jobs[0])
    assert step is not None and step.job_id, "入队步骤应绑定任务行"
    return step.job_id


def _step_of(db, asset_id, step="transcribe"):
    return db.scalar(
        select(PipelineStep)
        .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
        .where(PipelineRun.asset_id == asset_id, PipelineStep.step == step)
        .order_by(PipelineStep.id.desc())
    )


# --------------------------------------------------------------------------- 服务层


def test_claim_and_report_roundtrip(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)

    claimed = ext_svc.claim_next(session, agent_name="local-gpu", include_path=True)
    assert claimed is not None
    assert claimed["job_id"] == job_id
    assert claimed["asset_id"] == asset.id
    assert claimed["lease_token"]
    assert claimed["options"] == {}
    assert claimed["media"]["file_name"] == "v.mp4"
    assert claimed["media"]["path"].endswith("v.mp4")
    assert claimed["media"]["size_bytes"] == 64
    assert claimed["media"]["download_path"].startswith(f"/api/agent/media/{asset.id}?")
    assert claimed["heartbeat_interval_seconds"] >= 10

    session.refresh(asset)
    assert asset.transcribe_status == "transcribing"
    job = session.get(JobQueue, job_id)
    assert job.status == "running"
    assert job.payload["_claim"]["agent"] == "local-gpu"

    hb = ext_svc.heartbeat_job(session, job_id, claimed["lease_token"], lease_seconds=600)
    assert hb["status"] == "running"
    assert datetime.fromisoformat(hb["lease_until"]) > datetime.utcnow()

    out = ext_svc.report_job(
        session,
        job_id,
        token=claimed["lease_token"],
        result={
            "language": "zh",
            "model": "medium",
            "full_text": "你好世界",
            "segments": [{"start": 0, "end": 2.5, "text": " 你好世界 "}],
        },
    )
    assert out["job_status"] == "done"
    assert out["status"] == "done"
    assert out["segments"] == 1
    assert out["skip_reason"] == ""

    session.refresh(asset)
    assert asset.transcribe_status == "done"
    assert asset.process_tier == "basic"
    transcript = session.query(Transcript).filter_by(asset_id=asset.id).one()
    assert transcript.full_text == "你好世界"
    assert transcript.segments == [{"start": 0.0, "end": 2.5, "text": "你好世界"}]
    assert transcript.language == "zh"
    assert transcript.model == "medium"
    job = session.get(JobQueue, job_id)
    assert job.status == "done"
    assert "_claim" not in (job.payload or {})
    assert _step_of(session, asset.id).status == "done"
    # 队列已空
    assert ext_svc.claim_next(session, agent_name="local-gpu") is None


def test_claim_hides_absolute_path_by_default(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")
    assert claimed["media"]["path"] == ""
    assert claimed["media"]["download_path"].startswith("/api/agent/media/")


def test_claim_requires_external_executor(session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    _make_asset(session, tmp_path)
    with pytest.raises(ext_svc.TranscribeClaimError) as ei:
        ext_svc.claim_next(session, agent_name="x")
    assert ei.value.status_code == 409


def test_report_rejects_bad_contract_and_keeps_lease(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")
    token = claimed["lease_token"]

    bad_results = [
        "not an object",
        {"segments": [{"start": -1, "end": 2, "text": "x"}]},
        {"segments": [{"start": 5, "end": 1, "text": "x"}]},
        {"segments": [{"start": 0, "end": 1, "text": 123}]},
        {"full_text": 42},
    ]
    for bad in bad_results:
        with pytest.raises(ext_svc.TranscribeContractError) as ei:
            ext_svc.report_job(session, job_id, token=token, result=bad)
        assert ei.value.errors

    # 契约拒绝不消耗租约：任务仍在 running，修正后同一 token 能重传
    session.refresh(asset)
    assert asset.transcribe_status == "transcribing"
    assert session.get(JobQueue, job_id).status == "running"
    out = ext_svc.report_job(
        session,
        job_id,
        token=token,
        result={"full_text": "修正后", "segments": []},
    )
    assert out["job_status"] == "done"


def test_wrong_token_and_expired_lease_are_rejected(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")

    with pytest.raises(ext_svc.TranscribeClaimError) as ei:
        ext_svc.report_job(
            session, job_id, token="wrong-token", result={"full_text": "x"}
        )
    assert ei.value.status_code == 409

    job = session.get(JobQueue, job_id)
    job.payload = {
        **job.payload,
        "_claim": {**job.payload["_claim"], "lease_until": (datetime.utcnow() - timedelta(seconds=5)).isoformat()},
    }
    session.commit()
    with pytest.raises(ext_svc.TranscribeClaimError) as ei:
        ext_svc.heartbeat_job(session, job_id, claimed["lease_token"])
    assert ei.value.status_code == 409


def test_unknown_job_claim_error_is_404(session, external_mode):
    with pytest.raises(ext_svc.TranscribeClaimError) as ei:
        ext_svc.heartbeat_job(session, 999999, "token")
    assert ei.value.status_code == 404


def test_no_speech_result_projects_no_speech(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")

    out = ext_svc.report_job(
        session,
        job_id,
        token=claimed["lease_token"],
        result={"no_speech": True, "no_speech_reason": "自定义原因", "full_text": "不该保留"},
    )
    assert out["skip_reason"] == "no_speech"
    assert out["status"] == "no_speech"
    assert out["job_status"] == "done"
    session.refresh(asset)
    assert asset.transcribe_status == "no_speech"
    assert _step_of(session, asset.id).status == "skipped"
    transcript = session.query(Transcript).filter_by(asset_id=asset.id).one()
    assert transcript.full_text == ""
    assert transcript.segments == []


def test_empty_text_without_flag_becomes_no_speech(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")
    out = ext_svc.report_job(
        session, job_id, token=claimed["lease_token"], result={"full_text": "   ", "segments": []}
    )
    assert out["skip_reason"] == "no_speech"


def test_release_requeues_and_refunds_attempt(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")
    job = session.get(JobQueue, job_id)
    assert job.attempts == 1

    out = ext_svc.release_job(
        session, job_id, token=claimed["lease_token"], reason="gpu_busy_yield"
    )
    assert out["job_status"] == "queued"
    session.refresh(job)
    assert job.status == "queued"
    assert job.attempts == 0
    assert "_claim" not in (job.payload or {})
    session.refresh(asset)
    assert asset.transcribe_status == "pending"
    assert _step_of(session, asset.id).status == "queued"

    again = ext_svc.claim_next(session, agent_name="local-gpu")
    assert again is not None
    assert again["job_id"] == job_id
    assert again["lease_token"] != claimed["lease_token"]


def test_fail_retryable_requeues_but_consumes_attempt(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")

    out = ext_svc.fail_job(
        session, job_id, token=claimed["lease_token"], error="CUDA OOM", retryable=True
    )
    assert out["job_status"] == "queued"
    assert out["attempts"] == 1
    job = session.get(JobQueue, job_id)
    assert job.status == "queued"
    assert job.error == "CUDA OOM"
    assert job.run_after > datetime.utcnow() + timedelta(seconds=10)
    assert "_claim" not in (job.payload or {})
    assert _step_of(session, asset.id).status == "queued"
    session.refresh(asset)
    assert asset.transcribe_status == "transcribing"


def test_fail_non_retryable_marks_asset_error(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")

    out = ext_svc.fail_job(
        session,
        job_id,
        token=claimed["lease_token"],
        error="文件不存在",
        retryable=False,
        code="transcribe_file_missing",
    )
    assert out["job_status"] == "error"
    session.refresh(asset)
    assert asset.transcribe_status == "error"
    assert asset.error == "文件不存在"
    job = session.get(JobQueue, job_id)
    assert job.status == "error"
    assert job.error == "文件不存在"
    assert _step_of(session, asset.id).status == "error"


def test_claim_skips_non_video_and_not_ready_jobs(session, tmp_path, external_mode):
    non_video = _make_asset(session, tmp_path, external_id="img1", content_type="image")
    not_ready = _make_asset(session, tmp_path, external_id="err1", download_status="error")
    good = _make_asset(session, tmp_path, external_id="ok1")
    bad_job_1 = queue.enqueue(session, "transcribe", {"asset_id": non_video.id}, dedup=False)
    bad_job_2 = queue.enqueue(session, "transcribe", {"asset_id": not_ready.id}, dedup=False)
    good_id = _enqueue_transcribe(session, good.id)

    claimed = ext_svc.claim_next(session, agent_name="local-gpu")
    assert claimed is not None
    assert claimed["job_id"] == good_id

    session.refresh(non_video)
    assert non_video.transcribe_status == "skipped"
    assert session.get(JobQueue, bad_job_1.id).status == "done"
    session.refresh(not_ready)
    assert not_ready.transcribe_status == "error"
    assert "尚未下载完成" in not_ready.error
    assert session.get(JobQueue, bad_job_2.id).status == "error"


def test_deleted_asset_job_finalizes_without_claim(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    asset.deleted_at = datetime.utcnow()
    session.commit()
    assert ext_svc.claim_next(session, agent_name="local-gpu") is None
    assert session.get(JobQueue, job_id).status == "done"


def test_reset_stale_running_respects_live_external_claim(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path)
    job_id = _enqueue_transcribe(session, asset.id)
    claimed = ext_svc.claim_next(session, agent_name="local-gpu")

    # worker 启动回收（reclaim_all=True）也不能抢走租约仍有效的外部任务
    assert queue.reset_stale_running(session, older_than_minutes=30, reclaim_all=True) == 0
    assert session.get(JobQueue, job_id).status == "running"

    job = session.get(JobQueue, job_id)
    job.payload = {
        **job.payload,
        "_claim": {**job.payload["_claim"], "lease_until": (datetime.utcnow() - timedelta(seconds=5)).isoformat()},
    }
    session.commit()
    assert queue.reset_stale_running(session, older_than_minutes=30, reclaim_all=True) == 1
    job = session.get(JobQueue, job_id)
    assert job.status == "queued"
    assert "_claim" not in (job.payload or {})
    assert claimed["lease_token"]  # 用过的 token 已被清掉


def test_reclaim_expired_claims_only_touches_expired_leases(session, tmp_path, external_mode):
    asset_1 = _make_asset(session, tmp_path, external_id="r1")
    asset_2 = _make_asset(session, tmp_path, external_id="r2")
    job_1 = _enqueue_transcribe(session, asset_1.id)
    job_2 = _enqueue_transcribe(session, asset_2.id)
    claimed_1 = ext_svc.claim_next(session, agent_name="local-gpu")
    claimed_2 = ext_svc.claim_next(session, agent_name="local-gpu")
    assert {claimed_1["job_id"], claimed_2["job_id"]} == {job_1, job_2}

    assert ext_svc.reclaim_expired_claims(session) == 0

    job = session.get(JobQueue, job_1)
    job.payload = {
        **job.payload,
        "_claim": {**job.payload["_claim"], "lease_until": (datetime.utcnow() - timedelta(seconds=5)).isoformat()},
    }
    session.commit()
    assert ext_svc.reclaim_expired_claims(session) == 1
    assert session.get(JobQueue, job_1).status == "queued"
    assert session.get(JobQueue, job_2).status == "running"


def test_enqueue_pending_backfills_and_is_idempotent(session, tmp_path, external_mode):
    p1 = _make_asset(session, tmp_path, external_id="p1")
    p2 = _make_asset(session, tmp_path, external_id="p2")
    done = _make_asset(session, tmp_path, external_id="d1", transcribe_status="done")
    not_ready = _make_asset(session, tmp_path, external_id="e1", download_status="error")
    image = _make_asset(session, tmp_path, external_id="i1", content_type="image")
    already = _make_asset(session, tmp_path, external_id="a1")
    _enqueue_transcribe(session, already.id)

    first = ext_svc.enqueue_pending(session, limit=1)
    assert first["enqueued"] == 1
    assert first["remaining"] == 1
    second = ext_svc.enqueue_pending(session, limit=10)
    assert second["enqueued"] == 1
    assert second["remaining"] == 0
    third = ext_svc.enqueue_pending(session, limit=10)
    assert third["enqueued"] == 0
    assert third["remaining"] == 0

    for asset in (p1, p2, already):
        steps = session.scalars(
            select(PipelineStep)
            .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
            .where(
                PipelineRun.asset_id == asset.id,
                PipelineStep.step == "transcribe",
            )
        ).all()
        assert len(steps) == 1, f"素材 {asset.id} 应只有一条转录步骤"
    for asset in (done, not_ready, image):
        assert (
            session.scalar(
                select(PipelineStep)
                .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
                .where(PipelineRun.asset_id == asset.id, PipelineStep.step == "transcribe")
            )
            is None
        )
    queued = session.scalars(
        select(JobQueue).where(JobQueue.job_type == "transcribe", JobQueue.status == "queued")
    ).all()
    assert len(queued) == 3


def test_status_summary_counts(session, tmp_path, external_mode):
    asset = _make_asset(session, tmp_path, external_id="s1")
    _enqueue_transcribe(session, asset.id)
    picked = ext_svc.claim_next(session, agent_name="local-gpu")
    assert picked is not None
    summary = ext_svc.status_summary(session)
    assert summary["executor"] == "external"
    assert summary["external_enabled"] is True
    assert summary["running_external"] == 1
    assert summary["transcribing_assets"] == 1
    assert summary["queued_jobs"] == 0


def test_runner_lane_excludes_transcribe_in_external_mode(monkeypatch):
    from app.workers import runner

    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    assert "transcribe" in runner._lane_job_types(LANE_HEAVY)
    monkeypatch.setattr(settings, "transcribe_executor", "external")
    assert "transcribe" not in runner._lane_job_types(LANE_HEAVY)
    # 其它任务类型不受影响
    internal_light = runner._lane_job_types(LANE_LIGHT)
    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    assert runner._lane_job_types(LANE_LIGHT) == internal_light


# --------------------------------------------------------------------------- HTTP 层


def _seed_queued(client, session_factory, tmp_path, **kwargs):
    db = session_factory()
    try:
        asset = _make_asset(db, tmp_path, **kwargs)
        job_id = _enqueue_transcribe(db, asset.id)
        return asset.id, job_id
    finally:
        db.close()


def test_http_status_and_claim_report_roundtrip(
    client, external_mode, session_factory, tmp_path
):
    asset_id, job_id = _seed_queued(client, session_factory, tmp_path)
    db = session_factory()
    raw = _api_key(db, ["read", "operate"])
    db.close()
    headers = {"Authorization": f"Bearer {raw}"}

    status = client.get("/api/agent/transcribe/status", headers=headers)
    assert status.status_code == 200
    assert status.json()["executor"] == "external"
    assert status.json()["queued_jobs"] == 1

    claimed = client.post(
        "/api/agent/transcribe/claim",
        json={"agent_name": "gpu-test", "include_path": True},
        headers=headers,
    )
    assert claimed.status_code == 200, claimed.text
    job = claimed.json()["job"]
    assert job["job_id"] == job_id
    assert job["asset_id"] == asset_id
    assert job["lease_token"]
    token = job["lease_token"]

    hb = client.post(
        f"/api/agent/transcribe/{job_id}/heartbeat",
        json={"lease_token": token},
        headers=headers,
    )
    assert hb.status_code == 200, hb.text

    # 坏契约：422 且逐条给原因，租约保留
    bad = client.post(
        f"/api/agent/transcribe/{job_id}/report",
        json={"lease_token": token, "result": [1, 2, 3]},
        headers=headers,
    )
    assert bad.status_code == 422
    detail = bad.json()["detail"]
    assert detail["message"] == "结果未通过契约校验"
    assert detail["errors"]

    # 错 token：409
    wrong = client.post(
        f"/api/agent/transcribe/{job_id}/report",
        json={"lease_token": "nope", "result": {"full_text": "x"}},
        headers=headers,
    )
    assert wrong.status_code == 409

    ok = client.post(
        f"/api/agent/transcribe/{job_id}/report",
        json={
            "lease_token": token,
            "model": "medium",
            "result": {
                "language": "zh",
                "model": "medium",
                "full_text": "测试转录",
                "segments": [{"start": 0, "end": 1, "text": "测试转录"}],
            },
        },
        headers=headers,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["job_status"] == "done"
    assert ok.json()["status"] == "done"

    empty = client.post(
        "/api/agent/transcribe/claim", json={"agent_name": "gpu-test"}, headers=headers
    )
    assert empty.status_code == 200
    assert empty.json() == {"job": None}


def test_http_readonly_key_cannot_write_but_can_read(
    client, external_mode, session_factory, tmp_path
):
    _asset_id, job_id = _seed_queued(client, session_factory, tmp_path)
    db = session_factory()
    raw = _api_key(db, ["read"], name="readonly")
    db.close()
    headers = {"Authorization": f"Bearer {raw}"}

    assert client.get("/api/agent/transcribe/status", headers=headers).status_code == 200
    for path, payload in (
        ("/api/agent/transcribe/claim", {}),
        (f"/api/agent/transcribe/{job_id}/heartbeat", {"lease_token": "x"}),
        (f"/api/agent/transcribe/{job_id}/report", {"lease_token": "x", "result": {}}),
        (f"/api/agent/transcribe/{job_id}/fail", {"lease_token": "x", "error": "e"}),
        (f"/api/agent/transcribe/{job_id}/release", {"lease_token": "x"}),
        ("/api/agent/transcribe/enqueue-pending", {}),
    ):
        r = client.post(path, json=payload, headers=headers)
        assert r.status_code == 403, f"{path} 应当 403，实际 {r.status_code}"


def test_http_claim_conflict_when_internal(client, session_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    _asset_id, job_id = _seed_queued(client, session_factory, tmp_path)
    db = session_factory()
    raw = _api_key(db, ["read", "operate"])
    db.close()
    headers = {"Authorization": f"Bearer {raw}"}

    r = client.post("/api/agent/transcribe/claim", json={}, headers=headers)
    assert r.status_code == 409
    hb = client.post(
        f"/api/agent/transcribe/{job_id}/heartbeat",
        json={"lease_token": "x"},
        headers=headers,
    )
    assert hb.status_code == 409
    missing = client.post(
        "/api/agent/transcribe/999999/heartbeat", json={"lease_token": "x"}, headers=headers
    )
    assert missing.status_code == 404


def test_http_enqueue_pending(client, external_mode, session_factory, tmp_path):
    db = session_factory()
    _make_asset(db, tmp_path, external_id="h1")
    _make_asset(db, tmp_path, external_id="h2")
    raw = _api_key(db, ["read", "operate"])
    db.close()
    headers = {"Authorization": f"Bearer {raw}"}

    r = client.post(
        "/api/agent/transcribe/enqueue-pending", json={"limit": 10}, headers=headers
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enqueued"] == 2
    assert body["remaining"] == 0


# --------------------------------------------------------------------------- 系统设置页接口


def test_http_system_transcribe_settings_roundtrip(client, session, anon_client, monkeypatch):
    from app.core import transcribe_settings

    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    assert anon_client.get("/api/system/transcribe-settings").status_code == 401
    assert anon_client.put("/api/system/transcribe-settings", json={"executor": "external"}).status_code == 401

    first = client.get("/api/system/transcribe-settings")
    assert first.status_code == 200
    assert first.json() == {"executor": "internal", "source": "env", "env_default": "internal"}

    assert client.put("/api/system/transcribe-settings", json={}).status_code == 422
    assert client.put("/api/system/transcribe-settings", json={"executor": "bogus"}).status_code == 422

    saved = client.put("/api/system/transcribe-settings", json={"executor": "external"})
    assert saved.status_code == 200
    assert saved.json() == {
        "ok": True,
        "settings": {"executor": "external", "source": "setting", "env_default": "internal"},
    }
    # 设置页写入的值优先于部署环境变量。
    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    assert client.get("/api/system/transcribe-settings").json()["executor"] == "external"
    assert transcribe_settings.get_executor(session) == ("external", "setting")

    status = client.get("/api/system/transcribe-agent/status")
    assert status.status_code == 200
    assert status.json()["executor"] == "external"
    assert status.json()["executor_source"] == "setting"
    assert status.json()["external_enabled"] is True

    back = client.put("/api/system/transcribe-settings", json={"executor": "internal"})
    assert back.status_code == 200
    assert back.json()["settings"]["executor"] == "internal"
    assert back.json()["settings"]["source"] == "setting"


def test_http_system_transcribe_agent_status_and_enqueue(
    client, session, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    p1 = _make_asset(session, tmp_path, external_id="sp1")
    p2 = _make_asset(session, tmp_path, external_id="sp2")
    _make_asset(session, tmp_path, external_id="se1", download_status="error")
    _make_asset(session, tmp_path, external_id="si1", content_type="image")
    _make_asset(session, tmp_path, external_id="sd1", transcribe_status="done")

    status = client.get("/api/system/transcribe-agent/status")
    assert status.status_code == 200
    body = status.json()
    assert body["pending_assets"] == 4
    assert body["pending_ready_assets"] == 2
    assert body["queued_jobs"] == 0
    assert body["external_enabled"] is False

    first = client.post("/api/system/transcribe-agent/enqueue-pending", json={"limit": 1})
    assert first.status_code == 200
    assert first.json()["scanned"] == 1
    assert first.json()["enqueued"] == 1
    assert first.json()["remaining"] == 1
    assert first.json()["skipped"] == 0

    second = client.post("/api/system/transcribe-agent/enqueue-pending", json={"limit": 10})
    assert second.status_code == 200
    assert second.json()["enqueued"] == 1
    assert second.json()["remaining"] == 0

    third = client.post("/api/system/transcribe-agent/enqueue-pending", json={"limit": 10})
    assert third.status_code == 200
    assert third.json()["scanned"] == 0
    assert third.json()["enqueued"] == 0
    assert third.json()["remaining"] == 0

    after = client.get("/api/system/transcribe-agent/status").json()
    assert after["queued_jobs"] == 2
    assert after["pending_ready_assets"] == 0
    for asset in (p1, p2):
        step = _step_of(session, asset.id)
        assert step is not None and step.job_id


def test_runner_lane_reads_runtime_setting_from_db(session, monkeypatch):
    from app.core import transcribe_settings
    from app.workers import runner

    monkeypatch.setattr(settings, "transcribe_executor", "internal")
    assert "transcribe" in runner._lane_job_types(LANE_HEAVY, session)
    transcribe_settings.set_executor(session, "external")
    assert "transcribe" not in runner._lane_job_types(LANE_HEAVY, session)
    transcribe_settings.set_executor(session, "internal")
    assert "transcribe" in runner._lane_job_types(LANE_HEAVY, session)
