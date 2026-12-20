"""阶段 4：关键词采集任务显式账号 + 公平轮换 + 运行追溯。"""

import asyncio
from datetime import datetime

from sqlalchemy import select

from app.core.crypto import encrypt_credential
from app.models import (
    AccountCredential,
    ContentItem,
    CrawlRun,
    CrawlTask,
    JobQueue,
    PlatformAccount,
)


def _account(session, platform="xhs", name="号", status="active"):
    account = PlatformAccount(
        platform=platform,
        display_name=name,
        status=status,
        credential_kind="cookie",
    )
    session.add(account)
    session.flush()
    account.credential = AccountCredential(ciphertext=encrypt_credential({"cookie": "c=1"}))
    session.commit()
    return account


def _patch_search(monkeypatch, external_id="x1"):
    from app.modules import crawler

    async def fake_search(**kwargs):
        return [{"external_id": external_id, "content_type": "video", "title": "t", "url": "u"}]

    monkeypatch.setattr(crawler, "search", fake_search)


def test_create_task_with_specified_account(client, session):
    account = _account(session)
    resp = client.post(
        "/api/crawl-tasks",
        json={"platform": "xhs", "keyword": "露营", "account_id": account.id},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["account_id"] == account.id


def test_create_task_rejects_wrong_platform_or_inactive_account(client, session):
    other = _account(session, platform="douyin", name="别的平台")
    expired = _account(session, platform="xhs", name="失效", status="expired")

    wrong = client.post(
        "/api/crawl-tasks",
        json={"platform": "xhs", "keyword": "k", "account_id": other.id},
    )
    assert wrong.status_code == 422

    inactive = client.post(
        "/api/crawl-tasks",
        json={"platform": "xhs", "keyword": "k", "account_id": expired.id},
    )
    assert inactive.status_code == 422


def test_specified_account_wins_over_rotation(session, monkeypatch):
    from app.services import crawl_service

    older = _account(session, name="更久未用")
    fixed = _account(session, name="指定账号")
    task = CrawlTask(platform="xhs", keyword="k", account_id=fixed.id, enabled=True)
    session.add(task)
    session.commit()
    _patch_search(monkeypatch, "fixed-1")

    run = asyncio.run(crawl_service.run_crawl_task(session, task.id))

    assert run.status == "success"
    assert run.account_id == fixed.id, "指定账号必须优先，不能被轮换抢走"


def test_inactive_specified_account_fails_readably(session, monkeypatch):
    from app.services import crawl_service

    account = _account(session, name="先正常")
    task = CrawlTask(platform="xhs", keyword="k", account_id=account.id, enabled=True)
    session.add(task)
    session.commit()
    account.status = "expired"
    session.commit()
    _patch_search(monkeypatch, "should-not-run")

    run = asyncio.run(crawl_service.run_crawl_task(session, task.id))

    assert run.status == "skipped"
    assert "账号" in run.error
    assert session.scalar(select(CrawlRun).where(CrawlRun.id == run.id)).account_id is None


def test_rotation_never_reuses_same_account_back_to_back(session, monkeypatch):
    from app.services import crawl_service

    a = _account(session, name="A")
    b = _account(session, name="B")
    task = CrawlTask(platform="xhs", keyword="k", enabled=True)
    session.add(task)
    session.commit()
    _patch_search(monkeypatch, "rot-1")

    first = asyncio.run(crawl_service.run_crawl_task(session, task.id))
    second = asyncio.run(crawl_service.run_crawl_task(session, task.id))

    assert {first.account_id, second.account_id} == {a.id, b.id}


def test_skill_create_task_accepts_account_id(client, session):
    account = _account(session, platform="xhs", name="Skill 指定号")
    created = client.post("/api/ai/keys", json={"name": "agent", "scopes": ["operate"]})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}

    ok = client.post(
        "/api/skills/crawl-tasks",
        json={"platform": "xhs", "keyword": "k", "account_id": account.id},
        headers=headers,
    )
    assert ok.status_code == 200, ok.text

    bad = client.post(
        "/api/skills/crawl-tasks",
        json={"platform": "xhs", "keyword": "k", "account_id": 999999},
        headers=headers,
    )
    assert bad.status_code == 422


def _crawl_job(task_id, status="queued", suffix="a"):
    return JobQueue(
        job_type="crawl",
        payload={"task_id": task_id},
        status=status,
        dedup_key=f"crawl:{task_id}:{suffix}",
        locked_at=datetime.utcnow() if status == "running" else None,
        heartbeat_at=datetime.utcnow() if status == "running" else None,
    )


def test_delete_crawl_task_dismisses_only_its_active_jobs(session):
    from app.application.commands.crawl_task import delete_crawl_task

    task = CrawlTask(platform="xhs", keyword="k", enabled=True)
    other = CrawlTask(platform="xhs", keyword="other", enabled=True)
    session.add_all([task, other])
    session.commit()
    queued = _crawl_job(task.id, "queued", "q")
    running = _crawl_job(task.id, "running", "r")
    other_job = _crawl_job(other.id, "queued", "q")
    other_type = JobQueue(
        job_type="sync",
        payload={"task_id": task.id},
        status="queued",
        dedup_key=f"sync:{task.id}",
    )
    session.add_all([queued, running, other_job, other_type])
    session.commit()

    result = delete_crawl_task(session, task)

    assert result["dismissed"] == 2
    session.expire_all()
    assert session.get(CrawlTask, task.id) is None
    assert session.get(CrawlTask, other.id) is not None
    for job in (queued, running):
        row = session.get(JobQueue, job.id)
        assert row.status == "dismissed"
        assert row.error == "采集任务已删除，任务已取消"
        assert row.dedup_key is None
        assert row.locked_at is None
        assert row.heartbeat_at is None
    assert session.get(JobQueue, other_job.id).status == "queued"
    assert session.get(JobQueue, other_type.id).status == "queued"


def test_rest_delete_crawl_task_cancels_its_queued_job(client, session):
    task = CrawlTask(platform="xhs", keyword="rest", enabled=True)
    session.add(task)
    session.commit()
    task_id = task.id
    job = _crawl_job(task_id, "queued", "rest")
    session.add(job)
    session.commit()
    job_id = job.id

    resp = client.delete(f"/api/crawl-tasks/{task_id}")

    assert resp.status_code == 200, resp.text
    session.expire_all()
    assert session.get(CrawlTask, task_id) is None
    assert session.get(JobQueue, job_id).status == "dismissed"


def test_skill_delete_crawl_task_cancels_its_active_job(client, session):
    task = CrawlTask(platform="xhs", keyword="skill", enabled=True)
    session.add(task)
    session.commit()
    task_id = task.id
    job = _crawl_job(task_id, "running", "skill")
    session.add(job)
    session.commit()
    job_id = job.id
    created = client.post("/api/ai/keys", json={"name": "agent", "scopes": ["operate"]})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}

    resp = client.post(
        f"/api/skills/crawl-tasks/{task_id}/delete",
        json={"confirm": True},
        headers=headers,
    )

    assert resp.status_code == 200, resp.text
    session.expire_all()
    assert session.get(CrawlTask, task_id) is None
    assert session.get(JobQueue, job_id).status == "dismissed"


def test_crawl_single_item_failure_is_isolated(session, monkeypatch):
    from app.modules import crawler
    from app.services import crawl_service

    account = _account(session)
    task = CrawlTask(
        platform="xhs", keyword="k", account_id=account.id, enabled=True
    )
    session.add(task)
    session.commit()

    async def fake_search(**kwargs):
        return [
            {"external_id": "good", "content_type": "video", "title": "ok", "url": "https://example.test/good"},
            {"external_id": "bad", "content_type": "video", "title": "bad", "url": "https://example.test/bad"},
        ]

    monkeypatch.setattr(crawler, "search", fake_search)
    original = crawl_service._record_metric

    def flaky_metric(db, content, item):
        if item.get("external_id") == "bad":
            raise RuntimeError("metrics boom")
        return original(db, content, item)

    monkeypatch.setattr(crawl_service, "_record_metric", flaky_metric)

    run = asyncio.run(crawl_service.run_crawl_task(session, task.id))

    assert run.status == "success"
    assert run.fetched == 2
    assert run.added == 1
    assert "部分失败" in run.error and "1/2" in run.error and "metrics boom" in run.error
    ids = {c.external_id for c in session.scalars(select(ContentItem)).all()}
    assert ids == {"good"}
    session.refresh(task)
    assert task.last_run_at is not None


def test_crawl_all_items_failed_marks_run_error(session, monkeypatch):
    from app.modules import crawler
    from app.services import crawl_service

    account = _account(session)
    task = CrawlTask(
        platform="xhs", keyword="all-bad", account_id=account.id, enabled=True
    )
    session.add(task)
    session.commit()

    async def fake_search(**kwargs):
        return [
            {"external_id": "bad1", "content_type": "video", "title": "b1", "url": "u1"},
            {"external_id": "bad2", "content_type": "video", "title": "b2", "url": "u2"},
        ]

    monkeypatch.setattr(crawler, "search", fake_search)

    def always_fail(db, content, item):
        raise RuntimeError("metrics boom")

    monkeypatch.setattr(crawl_service, "_record_metric", always_fail)

    run = asyncio.run(crawl_service.run_crawl_task(session, task.id))

    assert run.status == "error"
    assert run.fetched == 2
    assert run.added == 0
    assert "全部内容处理失败" in run.error and "2/2" in run.error
    assert session.scalars(select(ContentItem)).all() == []
    session.refresh(task)
    assert task.last_run_at is None
