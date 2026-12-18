import hashlib
from datetime import timedelta
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select

from alembic import command
from app.models import (
    ContentItem,
    ContentMetricSnapshot,
    JobQueue,
    KnowledgeEntry,
    KnowledgeExport,
    MediaAsset,
    Transcript,
    utcnow,
)
from app.services import knowledge_snapshot as service
from app.workers.handlers import HANDLERS

ROOT = "/api/knowledge"
URL = ROOT + "/exports"


def key(client, scope="knowledge"):
    result = client.post("/api/ai/keys", json={"name": "test", "scopes": [scope]})
    assert result.status_code == 200, result.text
    return {"Authorization": "Bearer " + result.json()["api_key"]}, result.json()["id"]


def seed(db, count=2):
    for i in range(count):
        c = ContentItem(
            account_id=1, platform="douyin", external_id=str(i), title="作品"
        )
        db.add(c)
        db.flush()
        a = MediaAsset(
            content_id=c.id, relative_path="private", transcribe_status="done"
        )
        db.add(a)
        db.flush()
        db.add(Transcript(asset_id=a.id, full_text=f"全文 {i}"))
    db.commit()


def start(client, auth, name="request1", base=None, code=202):
    r = client.post(
        URL,
        headers={**auth, "Idempotency-Key": name},
        json={"version": 1, "checkpoint": base},
    )
    assert r.status_code == code, r.text
    if code == 202:
        return URL + "/" + r.json()["export_id"]


async def finish(db, path):
    db.expire_all()
    batch = db.scalar(
        select(KnowledgeExport).where(KnowledgeExport.token == path.split("/")[-1])
    )
    for _ in range(10):
        if batch.status != "building":
            return batch
        job = db.get(JobQueue, batch.job_id)
        assert job.job_type == "knowledge_export"
        await HANDLERS[job.job_type](db, job.payload)
        db.expire_all()
    raise AssertionError("job did not finish")


@pytest.mark.asyncio
async def test_export_round_trip(client, session, monkeypatch):
    auth, _ = key(client)
    seed(session, 3)
    monkeypatch.setattr(service, "PAGE_SIZE", 1)
    source = client.get(ROOT + "/capabilities", headers=auth).json()["source"]
    path = start(client, auth)
    assert start(client, auth) == path
    start(client, auth, "parallel", code=409)
    assert client.get(path, headers=auth).json()["entries"] == []
    batch = session.scalar(select(KnowledgeExport))
    service.build_page(session, batch.id, 0)
    service.build_page(session, batch.id, 0)
    assert session.get(KnowledgeExport, batch.id).scanned == 1
    batch = await finish(session, path)
    assert batch.scanned == batch.changed == 3
    first = client.get(path + "?limit=1&inline=true", headers=auth).json()
    assert first["source"] == source and first["checkpoint"] is None
    entry = first["entries"][0]
    assert entry["view_path"] == "/#/assets?asset_id=" + entry["item"][5:]
    item = path + "/items/" + entry["item"]
    raw = client.get(item, headers=auth)
    assert raw.headers["cache-control"] == "private, no-store"
    assert raw.content == entry["body"].encode()
    assert hashlib.sha256(raw.content).hexdigest() == entry["sha256"]
    assert len(raw.content) == entry["size"]
    assert b"private" not in raw.content
    second = client.get(
        path, params={"cursor": first["next_cursor"]}, headers=auth
    ).json()
    assert len(second["entries"]) == 2
    cp = second["checkpoint"]
    assert cp == batch.token
    start(client, auth, base=cp, code=409)
    nxt = start(client, auth, "request2", cp)
    await finish(session, nxt)
    same = client.get(nxt, headers=auth).json()
    assert same["entries"] == [] and same["checkpoint"]
    session.get(Transcript, 1).full_text = "新文字"
    session.add(ContentMetricSnapshot(content_id=2, like=19))
    session.commit()
    assert client.get(item, headers=auth).content == raw.content
    delta = start(client, auth, "request3", same["checkpoint"])
    await finish(session, delta)
    entries = client.get(delta + "?inline=true", headers=auth).json()["entries"]
    assert [e["kind"] for e in entries] == ["document", "metrics"]
    assert "新文字" in entries[0]["body"]
    assert entries[1]["metrics"]["like"] == 19 and entries[1]["body"] is None
    assert client.get(delta + "/items/asset2", headers=auth).status_code == 404


@pytest.mark.asyncio
async def test_access_and_revocation(client, session):
    seed(session)
    auth, kid = key(client)
    other, _ = key(client)
    read, _ = key(client, "read")
    assert client.get(ROOT + "/capabilities", headers=read).status_code == 403
    assert (
        client.get(ROOT + "/capabilities", headers={"Authorization": ""}).status_code
        == 401
    )
    assert client.get("/api/assets", headers=auth).status_code in (401, 403)
    path = start(client, auth)
    await finish(session, path)
    for url in (path, path + "/items/asset1"):
        assert client.get(url, headers=other).status_code == 404
    start(client, other, base=path.split("/")[-1], code=404)
    next_path = start(client, auth, "request2")
    client.delete(f"/api/ai/keys/{kid}")
    assert client.get(path, headers=auth).status_code == 401
    assert (await finish(session, next_path)).status == "failed"


@pytest.mark.asyncio
async def test_expiry_and_partial(client, session):
    seed(session)
    auth, _ = key(client)
    path = start(client, auth)
    batch = await finish(session, path)
    cp = batch.token
    session.get(MediaAsset, 1).transcribe_status = "no_speech"
    session.commit()
    path2 = start(client, auth, "request2", cp)
    batch.expires_at = utcnow() - timedelta(seconds=5)
    session.commit()
    assert client.get(path, headers=auth).status_code == 410
    service.purge_expired(session)
    assert session.get(KnowledgeExport, 1)
    await finish(session, path2)
    page = client.get(path2, headers=auth).json()
    assert page["failed"] == 1 and not page["checkpoint"]
    assert page["entries"][0]["kind"] == "error"
    assert page["entries"][0]["error_code"] == "transcript_conflict"
    start(client, auth, "request3", path2.split("/")[-1], 409)
    service.purge_expired(session)
    assert not session.get(KnowledgeExport, 1)
    assert not session.scalar(
        select(KnowledgeEntry).where(KnowledgeEntry.export_id == 1)
    )


def test_knowledge_migration(tmp_path):
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    url = "sqlite:///" + str(tmp_path / "snapshot.db")
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)
    command.upgrade(cfg, "0047")
    assert inspect(engine).has_table("knowledge_entry")
    command.downgrade(cfg, "0046")
    assert not inspect(engine).has_table("knowledge_export")
    command.upgrade(cfg, "0047")
    assert inspect(engine).has_table("knowledge_export")
    engine.dispose()


@pytest.mark.asyncio
async def test_real_queue_to_http(client, session, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from app.workers import runner

    auth, _ = key(client)
    seed(session, 3)
    monkeypatch.setattr(service, "PAGE_SIZE", 2)
    monkeypatch.setattr(
        runner,
        "SessionLocal",
        sessionmaker(bind=session.bind, expire_on_commit=False, autoflush=False),
    )
    path = start(client, auth)
    assert await runner._run_one(["knowledge_export"])
    progress = client.get(path, headers=auth).json()
    assert progress["status"] == "building" and progress["scanned"] == 2
    assert await runner._run_one(["knowledge_export"])
    assert not await runner._run_one(["knowledge_export"])
    assert client.get(path, headers=auth).json()["status"] == "ready"
    assert [job.status for job in session.scalars(select(JobQueue))] == ["done", "done"]


def test_empty_and_terminal_job(client, session):
    auth, _ = key(client)
    path = start(client, auth)
    job = session.scalar(select(JobQueue))
    job.status = "error"
    session.commit()
    assert client.get(path, headers=auth).json()["status"] == "failed"
    retry = start(client, auth, "request2")
    service.build_page(session, 2, 0)
    result = client.get(retry, headers=auth).json()
    assert (
        result["status"] == "ready" and not result["entries"] and result["checkpoint"]
    )


@pytest.mark.asyncio
async def test_large_document_is_fetched_separately(client, session):
    auth, _ = key(client)
    seed(session)
    session.get(Transcript, 1).full_text = "测" * 710_000
    session.commit()
    path = start(client, auth)
    await finish(session, path)
    entries = client.get(path + "?inline=true", headers=auth).json()["entries"]
    large, small = entries
    assert large["size"] > 2 * 1024 * 1024
    assert large["body"] is None and small["body"]
    raw = client.get(path + "/items/" + large["item"], headers=auth)
    assert len(raw.content) == large["size"]
    assert hashlib.sha256(raw.content).hexdigest() == large["sha256"]


def test_failed_page_rolls_back_without_advancing(client, session, monkeypatch):
    auth, _ = key(client)
    seed(session)
    start(client, auth)
    batch = session.scalar(select(KnowledgeExport))
    monkeypatch.setattr(service, "PAGE_SIZE", 1)

    def interrupt(*args):
        raise RuntimeError("simulated interruption")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_schedule", interrupt)
        with pytest.raises(RuntimeError, match="interruption"):
            service.build_page(session, batch.id, 0)
        session.rollback()
    assert batch.cursor == 0 and batch.scanned == 0
    assert not session.scalar(select(KnowledgeEntry))
    service.build_page(session, batch.id, 0)
    assert batch.cursor == 1 and batch.scanned == 1


def check_change_tracking(engine, monkeypatch):
    from sqlalchemy.orm import Session
    from app.models import (
        ApiKey,
        PlatformAccount,
        AnalysisResult,
        VideoUnderstanding,
        ViralBreakdown,
    )

    batches = []
    original = service.generate_batch

    def counted(db, page):
        batches.append(page)
        return original(db, page)

    monkeypatch.setattr(service, "generate_batch", counted)
    with Session(engine) as db:
        db.add(PlatformAccount(id=999, platform="douyin", display_name="fixture"))
        db.flush()
        k = ApiKey(name="fixture", scopes=["knowledge"], key_hash="fake")
        db.add(k)
        for i in range(3):
            content = ContentItem(
                account_id=999, platform="douyin", external_id=str(i), title="标题"
            )
            db.add(content)
            db.flush()
            db.add(
                MediaAsset(
                    content_id=content.id, relative_path="a", transcribe_status="done"
                )
            )
        db.commit()
        ids = list(db.scalars(select(MediaAsset.id).order_by(MediaAsset.id)))
        asset = db.get(MediaAsset, ids[1])

        def build(base, seq):
            job = service.create(db, k, f"fixture{seq}", base)
            service.build_page(db, job.id, 0)
            assert job.status == "ready"
            return job

        first = build(None, 1)
        assert batches == [ids]
        current = build(first, 2)
        assert batches == [ids] and current.changed == 0
        for i, obj in enumerate(
            [
                Transcript(asset_id=asset.id, full_text="材料"),
                AnalysisResult(asset_id=asset.id, tags=["标签"]),
                VideoUnderstanding(
                    asset_id=asset.id, status="done", category_reason="判断"
                ),
                ViralBreakdown(asset_id=asset.id, status="done", verdict="结论"),
                ContentMetricSnapshot(content_id=asset.content_id, like=11),
            ],
            3,
        ):
            db.add(obj)
            db.commit()
            current = build(current, i)
            assert current.changed == 1 and batches[-1] == [asset.id]
        db.delete(obj)
        db.commit()
        current = build(current, 8)
        assert current.changed == 1
        db.get(ContentItem, asset.content_id).title = "新标题"
        db.commit()
        current = build(current, 9)
        assert current.changed == 1
        asset.transcribe_status = "error"
        db.commit()
        current = build(current, 10)
        assert len(batches) == 9 and batches[-1] == [asset.id]
        assert db.get(KnowledgeEntry, (current.id, asset.id)).kind == "unchanged"


def test_change_tracking_migration(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    url = "sqlite:///" + str(tmp_path / "incremental.db")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0048")
    engine = create_engine(url)
    try:
        check_change_tracking(engine, monkeypatch)
    finally:
        engine.dispose()
    command.downgrade(cfg, "0047")
    command.upgrade(cfg, "0048")


@pytest.mark.asyncio
async def test_knowledge_history_is_admin_only_and_safe(client, session):
    assert (
        client.post(
            "/api/ai/keys", json={"name": "unsafe", "scopes": ["knowledge", "operate"]}
        ).status_code
        == 422
    )
    auth, kid = key(client)
    seed(session)
    session.get(MediaAsset, 1).transcribe_status = "no_speech"
    session.commit()
    path = start(client, auth)
    batch = await finish(session, path)
    url = f"{ROOT}/history/{kid}"
    assert client.get(url, headers=auth).status_code in (401, 403)
    response = client.get(url)
    assert response.status_code == 200
    row = response.json()[0]
    assert row["failed"] == 1 and "转录冲突" in row["issues"][0]["message"]
    assert batch.token not in response.text and "全文" not in response.text
