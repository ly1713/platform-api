"""Operational alerts: dedupe, acknowledgement and recovery."""

import asyncio

from datetime import datetime, timedelta

from sqlalchemy import select

from app.models import Alert, EventOutbox, JobQueue
from app.services import alerts


def _job(session, *, status="error", job_type="download", asset_id=1):
    row = JobQueue(job_type=job_type, payload={"asset_id": asset_id}, status=status, error="boom")
    session.add(row)
    session.commit()
    return row


def test_failure_alert_dedupes_same_job(session):
    job = _job(session)
    first = alerts.raise_job_failure(session, job, message="首次失败")
    session.commit()
    second = alerts.raise_job_failure(session, job, message="再次失败")
    session.commit()
    assert first.id == second.id
    assert second.occurrences == 2
    assert second.status == "active"
    assert session.scalars(select(Alert)).all() == [second]
    assert len(session.scalars(select(EventOutbox)).all()) == 2


def test_acknowledged_alert_reopens_on_new_occurrence(session):
    job = _job(session)
    row = alerts.raise_job_failure(session, job, message="失败")
    session.commit()
    assert alerts.acknowledge(session, row.id).status == "acknowledged"
    assert alerts.active_count(session) == 1
    reopened = alerts.raise_job_failure(session, job, message="再次失败")
    session.commit()
    assert reopened.status == "active"
    assert reopened.acknowledged_at is None


def test_success_resolves_alerts(session):
    job = _job(session)
    row = alerts.raise_job_failure(session, job, message="失败")
    session.commit()
    assert alerts.resolve_job_alerts(session, job.id) == 1
    session.commit()
    session.refresh(row)
    assert row.status == "resolved" and row.resolved_at is not None
    assert alerts.active_count(session) == 0


def test_alert_api_acknowledge_and_resolve(client, session):
    job = _job(session)
    row = alerts.raise_job_failure(session, job, message="失败")
    session.commit()
    body = client.get("/api/pipeline/alerts").json()
    assert body["active"] == 1 and body["alerts"][0]["id"] == row.id
    assert client.post(f"/api/pipeline/alerts/{row.id}/acknowledge").json()["status"] == "acknowledged"
    assert client.post(f"/api/pipeline/alerts/{row.id}/resolve").json()["status"] == "resolved"
    assert client.get("/api/pipeline/alerts").json()["alerts"] == []


def test_stale_job_creates_one_alert(session):
    from app.core import queue

    job = JobQueue(
        job_type="download",
        payload={"asset_id": 1},
        status="running",
        locked_at=datetime.utcnow() - timedelta(hours=2),
        heartbeat_at=datetime.utcnow() - timedelta(hours=2),
    )
    session.add(job)
    session.commit()
    assert queue.reset_stale_running(session, older_than_minutes=30) == 1
    assert session.scalars(select(Alert)).one().kind == "job_stale"
    assert queue.reset_stale_running(session, older_than_minutes=30) == 0
    assert session.scalars(select(Alert)).one().occurrences == 1


def test_worker_failure_creates_alert_and_success_resolves_it(_engine, monkeypatch):
    import app.workers.runner as runner
    from sqlalchemy.orm import sessionmaker

    Session = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    db = Session()
    job = JobQueue(job_type="download", payload={"asset_id": 5}, max_attempts=1)
    db.add(job)
    db.commit()
    job_id = job.id
    db.close()

    async def boom(db, payload):
        raise RuntimeError("worker boom")

    monkeypatch.setattr(runner, "SessionLocal", Session)
    monkeypatch.setattr(runner, "HANDLERS", {"download": boom})
    assert asyncio.run(runner._run_one()) is True
    db = Session()
    alert = db.scalars(select(Alert)).one()
    assert alert.status == "active" and alert.job_id == job_id
    db.close()


def test_acknowledge_many_only_touches_matching_group(session):
    """组级确认只能动这一组，不能顺手把别的类型也确认了。"""
    # 告警按业务实体归并：不同素材才会是两条独立告警，同一素材的同类型
    # 失败本来就应该合并成一条（见 test_failure_alert_dedupes_same_job）。
    t1 = _job(session, job_type="transcribe", asset_id=1)
    t2 = _job(session, job_type="understand_video", asset_id=2)
    a = alerts.raise_job_stale(session, t1)
    b = alerts.raise_job_stale(session, t2)
    session.commit()

    assert alerts.acknowledge_many(session, kind="job_stale", job_type="transcribe") == 1
    session.refresh(a)
    session.refresh(b)
    assert a.status == "acknowledged"
    assert b.status == "active"


def test_resolve_many_closes_acknowledged_alerts_too(session):
    """已经确认过的告警仍然占着列表位，组级关闭必须一起收掉。

    只处理 active 会让「先确认、再关闭」的第二下变成空操作，用户看到按钮点了
    没反应，和这次的缺陷是同一类。
    """
    job = _job(session)
    row = alerts.raise_job_failure(session, job, message="失败")
    session.commit()
    alerts.acknowledge(session, row.id)

    assert alerts.resolve_many(session, kind="job_failed") == 1
    session.refresh(row)
    assert row.status == "resolved" and row.resolved_at is not None
    assert alerts.active_count(session) == 0


def test_resolve_many_without_filter_closes_everything(session):
    a = alerts.raise_job_failure(session, _job(session, job_type="download"), message="x")
    b = alerts.raise_job_stale(session, _job(session, status="running", job_type="transcribe"))
    session.commit()
    assert alerts.resolve_many(session) == 2
    session.refresh(a)
    session.refresh(b)
    assert a.status == b.status == "resolved"


def test_alert_group_api_endpoints(client, session):
    job = _job(session, job_type="transcribe")
    alerts.raise_job_failure(session, job, message="失败")
    alerts.raise_job_stale(session, job)
    session.commit()

    body = client.post(
        "/api/pipeline/alerts/acknowledge-group", params={"kind": "job_stale"}
    ).json()
    assert body["changed"] == 1
    body = client.post("/api/pipeline/alerts/resolve-group").json()
    # 剩一条 active（job_failed）+ 刚确认的一条，组级关闭要把两条都收掉
    assert body["changed"] == 2
    assert client.get("/api/pipeline/alerts").json()["alerts"] == []


def test_resolved_group_is_not_counted_active(client, session):
    job = _job(session)
    alerts.raise_job_failure(session, job, message="失败")
    session.commit()
    assert client.get("/api/pipeline/alerts").json()["active"] == 1
    client.post("/api/pipeline/alerts/resolve-group")
    assert client.get("/api/pipeline/alerts").json()["active"] == 0


def test_failures_of_same_asset_merge_across_job_types(session):
    """同一素材不同阶段失败共享业务键：只保留一条告警，成功一次整组消解。"""
    download = _job(session, job_type="download", asset_id=7)
    transcribe = _job(session, job_type="transcribe", asset_id=7)
    first = alerts.raise_job_failure(session, download, message="下载失败")
    session.commit()
    second = alerts.raise_job_failure(session, transcribe, message="转录失败")
    session.commit()
    assert second.id == first.id
    assert second.occurrences == 2
    assert second.entity_type == "asset" and second.entity_id == "7"
    assert second.job_type == "transcribe"

    assert alerts.resolve_job_alerts(session, download.id) == 1
    session.commit()
    session.refresh(second)
    assert second.status == "resolved"
    assert alerts.active_count(session) == 0


def test_resolved_business_alert_reopens_on_new_failure(session):
    job = _job(session, asset_id=9)
    row = alerts.raise_job_failure(session, job, message="失败")
    session.commit()
    alerts.resolve(session, row.id)
    again = alerts.raise_job_failure(session, job, message="又失败")
    session.commit()
    assert again.id == row.id
    assert again.status == "active"
    assert again.resolved_at is None
    assert again.acknowledged_at is None
    assert again.occurrences == 2
