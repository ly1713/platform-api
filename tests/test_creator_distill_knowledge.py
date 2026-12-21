"""博主蒸馏报告接入知识库导出：稳定条目、增量、混合分页、失败与历史问题。"""

import hashlib
import json
from datetime import datetime

import pytest
from sqlalchemy import select

from app.models import (
    ContentItem,
    CreatorDistillPublication,
    CreatorDistillRun,
    JobQueue,
    KnowledgeEntry,
    KnowledgeExport,
    MediaAsset,
    Transcript,
)
from app.services import knowledge_snapshot as service
from app.services.creator_distill_publication import (
    record_publication,
    sync_publications,
)
from app.services.knowledge_export import (
    DISTILL_ITEM_BASE,
    ExportFailure,
    clean_report_text,
    generate_distill,
    generate_distill_batch,
    knowledge_item,
    parse_knowledge_item,
)
from app.workers.handlers import HANDLERS

ROOT = "/api/knowledge"
URL = ROOT + "/exports"


def _key(client, scope="knowledge"):
    result = client.post("/api/ai/keys", json={"name": "distill-kb", "scopes": [scope]})
    assert result.status_code == 200, result.text
    return {"Authorization": "Bearer " + result.json()["api_key"]}, result.json()["id"]


def _seed_media(db):
    c = ContentItem(account_id=1, platform="douyin", external_id="m1", title="媒体作品")
    db.add(c)
    db.flush()
    a = MediaAsset(content_id=c.id, relative_path="private", transcribe_status="done")
    db.add(a)
    db.flush()
    db.add(Transcript(asset_id=a.id, full_text="媒体全文"))
    db.commit()
    return a.id


def _run(*, track="article", version="v1", author_id="W1"):
    if track == "article":
        report = {
            "contract_version": "article-playbook-v1",
            "overview": {
                "positioning": f"定位 {version}：点赞/播放双高",
                "evidence": [],
                "insufficient_evidence": True,
            },
            "pillars": [],
            "evidence_index": [],
            "confidence": 0.6,
            "uncertainties": ["样本有限"],
            "stats": [],
        }
        return CreatorDistillRun(
            platform="wechat_mp",
            author_id=author_id,
            author_name="公众号甲",
            track="article",
            status="done",
            stage="finalize",
            contract_version="article-playbook-v1",
            corpus={
                "works": [{"content_id": 11, "title": "文章一", "status": "ready"}],
                "counts": {"total": 1, "ready": 1, "selected": 1},
                "window": {"start": "2026-01-01", "end": "2026-02-01"},
            },
            report=report,
            validation={"issues": [], "repair_used": False},
            finished_at=datetime(2026, 1, 3, 12, 0, 0),
        )
    report = {
        "contract_version": "video-playbook-v1",
        "overview": {
            "positioning": f"视频定位 {version}",
            "evidence": [],
            "insufficient_evidence": True,
        },
        "pillars": [],
        "global_playbook": {},
        "evidence_index": [],
        "confidence": 0.4,
        "uncertainties": [],
        "stats": [],
    }
    return CreatorDistillRun(
        platform="bilibili",
        author_id=author_id,
        author_name="视频博主甲",
        track="video",
        status="done",
        stage="finalize",
        contract_version="video-playbook-v1",
        corpus={
            "works": [{"content_id": 21, "title": "视频一", "status": "ready"}],
            "counts": {"total": 1, "ready": 1, "selected": 1},
            "window": {"start": "2026-01-01", "end": "2026-02-01"},
        },
        report=report,
        validation={"issues": [], "repair_used": False},
        finished_at=datetime(2026, 1, 3, 12, 0, 0),
    )


def _start(client, auth, name, base=None, code=202):
    r = client.post(
        URL,
        headers={**auth, "Idempotency-Key": name},
        json={"version": 1, "checkpoint": base},
    )
    assert r.status_code == code, r.text
    return URL + "/" + r.json()["export_id"] if code == 202 else None


async def _finish(db, path):
    db.expire_all()
    batch = db.scalar(
        select(KnowledgeExport).where(KnowledgeExport.token == path.split("/")[-1])
    )
    for _ in range(20):
        if batch.status != "building":
            return batch
        job = db.get(JobQueue, batch.job_id)
        assert job.job_type == "knowledge_export"
        await HANDLERS[job.job_type](db, job.payload)
        db.expire_all()
    raise AssertionError("导出没有完成")


def test_item_id_helpers_reject_unknown_and_overflow():
    assert knowledge_item(1) == "asset1"
    assert knowledge_item(DISTILL_ITEM_BASE + 7) == "distill7"
    assert parse_knowledge_item("asset1") == 1
    assert parse_knowledge_item("distill7") == DISTILL_ITEM_BASE + 7
    for bad in (
        "",
        "asset0",
        "distill0",
        f"asset{DISTILL_ITEM_BASE}",
        f"distill{DISTILL_ITEM_BASE}",
        "../asset1",
        "media1",
        "distill",
    ):
        assert parse_knowledge_item(bad) is None, bad


def test_distill_document_uses_media_v1_parts_and_keeps_chinese_slash(session):
    run = _run(version="工具审查")
    run.id = 3
    pub = CreatorDistillPublication(
        id=5,
        platform=run.platform,
        author_id=run.author_id,
        author_name=run.author_name,
        track=run.track,
        latest_run_id=run.id,
    )
    doc = generate_distill(pub, run)
    payload = json.loads(doc.body)
    assert payload["title"].startswith("博主蒸馏报告 · 公众号甲 · 文章轨")
    assert payload["transcript_state"] == "unknown"
    origins = [p["origin"] for p in payload["parts"]]
    assert origins[0] == "metadata"
    assert "analysis" in origins
    head = payload["parts"][0]["text"]
    assert "资料类型：博主蒸馏报告" in head
    assert "平台：wechat_mp" in head
    assert "总体置信度：0.6" in head
    text = "".join(p["text"] for p in payload["parts"])
    # 报告专用清洗不能把中文「点赞/播放」误判成本地路径
    assert "点赞/播放双高" in text
    assert "[路径已隐藏]" not in text
    assert doc.asset_id == DISTILL_ITEM_BASE + 5
    assert doc.manifest("abc123", 1)["item"] == "distill5"


def test_clean_report_text_hides_paths_and_keeps_chinese_slash():
    assert clean_report_text("点赞/播放双高，点赞/播放/收藏") == "点赞/播放双高，点赞/播放/收藏"
    cases = [
        ("保存在/home/alice/secret.txt", "保存在[路径已隐藏]"),
        ("路径是/etc/passwd", "路径是[路径已隐藏]"),
        ("见/home/alice/a 和/var/log/b", "见[路径已隐藏] 和[路径已隐藏]"),
        ("路径:/home/alice/a", "路径:[路径已隐藏]"),
        ("「/home/alice/a」", "「[路径已隐藏]」"),
        ("（/home/alice/a）", "（[路径已隐藏]）"),
        ("目录：/Users/alice/x", "目录：[路径已隐藏]"),
        ("保存在目录/home/alice/a", "保存在目录[路径已隐藏]"),
        ("C:\\Users\\alice\\x.txt", "[路径已隐藏]"),
        ("C:/Users/alice/x.txt", "[路径已隐藏]"),
        ("\\\\server\\share\\dir\\file.txt", "[路径已隐藏]"),
    ]
    for raw, expected in cases:
        assert clean_report_text(raw) == expected, raw
    redacted = clean_report_text("https://example.com/a/b?token=secret")
    assert redacted == "https://example.com/a/b"
    assert "secret" not in redacted


def test_generate_distill_batch_isolates_render_failure(session, monkeypatch):
    run = _run(version="坏报告")
    session.add(run)
    session.commit()
    pub = CreatorDistillPublication(
        id=77,
        platform=run.platform,
        author_id=run.author_id,
        author_name=run.author_name,
        track=run.track,
        latest_run_id=run.id,
    )
    session.add(pub)
    session.commit()

    def _boom(_run):
        raise RuntimeError("渲染失败")

    monkeypatch.setattr(
        "app.services.creator_distill_doc.render_report_markdown", _boom
    )
    out = list(generate_distill_batch(session, [DISTILL_ITEM_BASE + 77]))
    assert len(out) == 1
    failure = out[0]
    assert isinstance(failure, ExportFailure)
    assert failure.asset_id == DISTILL_ITEM_BASE + 77
    assert failure.code == "invalid_document"


@pytest.mark.asyncio
async def test_distill_export_incremental_stable_item(client, session, monkeypatch):
    auth, _ = _key(client)
    _seed_media(session)
    run = _run(version="v1")
    session.add(run)
    session.commit()
    assert run.id == 1

    path = _start(client, auth, "request-01")
    # create() 会补登记已完成但尚未登记的 run
    session.expire_all()
    pub = session.scalar(select(CreatorDistillPublication))
    assert pub is not None and pub.latest_run_id == 1
    assert pub.platform == "wechat_mp" and pub.track == "article"

    batch = await _finish(session, path)
    assert batch.scanned == 2 and batch.changed == 2 and batch.failed == 0
    page = client.get(path + "?inline=true", headers=auth).json()
    assert [e["item"] for e in page["entries"]] == ["asset1", "distill1"]
    assert page["entries"][0]["view_path"] == "/#/assets?asset_id=1"
    distill_entry = page["entries"][1]
    assert distill_entry["kind"] == "document"
    assert distill_entry["view_path"] == "/#/article-distill"
    body = distill_entry["body"]
    assert hashlib.sha256(body.encode()).hexdigest() == distill_entry["sha256"]
    assert "定位 v1：点赞/播放双高" in body
    raw = client.get(path + "/items/distill1", headers=auth)
    assert raw.status_code == 200
    assert raw.content == body.encode()
    assert raw.headers["etag"] == f'"{distill_entry["sha256"]}"'
    # 普通素材仍按 asset 前缀读
    assert client.get(path + "/items/asset1", headers=auth).status_code == 200
    assert client.get(path + "/items/distill0", headers=auth).status_code == 404
    assert client.get(path + "/items/distill999", headers=auth).status_code == 404

    checkpoint = page["checkpoint"]
    assert checkpoint == batch.token

    # 同博主重跑：条目标识不变，内容更新为 document
    run.report = _run(version="v2").report
    session.commit()
    path2 = _start(client, auth, "request-02", checkpoint)
    await _finish(session, path2)
    page2 = client.get(path2 + "?inline=true", headers=auth).json()
    assert [e["item"] for e in page2["entries"]] == ["distill1"]
    assert page2["entries"][0]["kind"] == "document"
    assert "定位 v2：点赞/播放双高" in page2["entries"][0]["body"]
    assert not session.scalar(
        select(CreatorDistillPublication).where(CreatorDistillPublication.id != pub.id)
    )

    # 没变化：条目 unchanged，不出现在增量列表但检查点继续推进
    path3 = _start(client, auth, "request-03", page2["checkpoint"])
    await _finish(session, path3)
    page3 = client.get(path3 + "?inline=true", headers=auth).json()
    assert page3["entries"] == [] and page3["checkpoint"]
    unchanged = session.scalar(
        select(KnowledgeEntry.kind).where(
            KnowledgeEntry.export_id
            == session.scalar(
                select(KnowledgeExport.id).where(KnowledgeExport.token == page3["checkpoint"])
            ),
            KnowledgeEntry.asset_id == DISTILL_ITEM_BASE + pub.id,
        )
    )
    assert unchanged == "unchanged"

    # 新完成运行（更高 id）→ 同一条目 distill1 更新
    run2 = _run(version="v3")
    session.add(run2)
    session.commit()
    assert run2.id > run.id
    sync_publications(session)
    session.commit()
    session.expire_all()
    pub = session.get(CreatorDistillPublication, pub.id)
    assert pub.latest_run_id == run2.id

    path4 = _start(client, auth, "request-04", page3["checkpoint"])
    await _finish(session, path4)
    page4 = client.get(path4 + "?inline=true", headers=auth).json()
    assert [e["item"] for e in page4["entries"]] == ["distill1"]
    assert "定位 v3：点赞/播放双高" in page4["entries"][0]["body"]


@pytest.mark.asyncio
async def test_video_distill_view_path_and_mixed_pagination(client, session, monkeypatch):
    auth, _ = _key(client)
    _seed_media(session)
    video = _run(track="video")
    session.add(video)
    session.commit()
    monkeypatch.setattr(service, "PAGE_SIZE", 1)

    path = _start(client, auth, "request-p1")
    batch = await _finish(session, path)
    assert batch.scanned == 2 and batch.changed == 2

    first = client.get(path, headers=auth, params={"limit": 1}).json()
    assert [e["item"] for e in first["entries"]] == ["asset1"]
    assert first["next_cursor"] == 1 and first["checkpoint"] is None
    second = client.get(
        path, headers=auth, params={"cursor": first["next_cursor"], "limit": 1}
    ).json()
    assert [e["item"] for e in second["entries"]] == ["distill1"]
    assert second["entries"][0]["view_path"] == "/#/followed-creators"
    assert second["next_cursor"] is None
    assert second["checkpoint"] == batch.token


@pytest.mark.asyncio
async def test_distill_failure_reports_error_and_history_issue(client, session):
    auth, kid = _key(client)
    run = _run(version="v1")
    session.add(run)
    session.commit()
    record_publication(session, run)
    session.commit()
    # 发布后报告不可用（例如被回退/损坏）→ 应稳定报错且不给检查点
    run.status = "error"
    session.commit()

    path = _start(client, auth, "request-e1")
    batch = await _finish(session, path)
    # 与普通素材一致：error 条目也计入 changed（表示相对基线有变化），同时记 failed
    assert batch.scanned == 1 and batch.changed == 1 and batch.failed == 1
    page = client.get(path + "?inline=true", headers=auth).json()
    assert page["checkpoint"] is None
    assert page["entries"][0]["item"] == "distill1"
    assert page["entries"][0]["kind"] == "error"
    assert page["entries"][0]["error_code"] == "distill_unavailable"
    assert page["entries"][0]["view_path"] == "/#/article-distill"

    history = client.get(f"{ROOT}/history/{kid}")
    assert history.status_code == 200, history.text
    row = history.json()[0]
    assert row["failed"] == 1
    issue = row["issues"][0]
    assert issue["asset_id"] == DISTILL_ITEM_BASE + 1
    assert issue["item"] == "distill1"
    assert issue["view_path"] == "/article-distill"
    assert "蒸馏" in issue["message"]
    assert "report" not in issue and "body" not in issue


def test_publication_record_is_monotonic_and_finalize_hooks(session):
    run1 = _run(version="v1")
    run1.id = 5
    session.add(run1)
    session.commit()
    record_publication(session, run1)
    session.commit()
    pub = session.scalar(select(CreatorDistillPublication))
    assert pub.latest_run_id == run1.id

    # 旧 run 晚登记不回退最新指针
    older = _run(version="v0")
    older.id = 4
    record_publication(session, older)
    session.commit()
    session.expire_all()
    assert session.get(CreatorDistillPublication, pub.id).latest_run_id == run1.id

    # 未完成/无报告不登记
    pending = _run(version="v2")
    pending.status = "running"
    pending.report = None
    session.add(pending)
    session.commit()
    record_publication(session, pending)
    session.commit()
    assert session.scalar(
        select(CreatorDistillPublication).where(
            CreatorDistillPublication.latest_run_id == pending.id
        )
    ) is None


def test_article_finalize_records_publication(session):
    from app.services import article_distill_service

    run = CreatorDistillRun(
        platform="wechat_mp",
        author_id="W9",
        author_name="新公众号",
        track="article",
        status="running",
        stage="model",
        corpus={"works": [{"content_id": 1, "title": "文章"}], "counts": {}},
        options={},
    )
    session.add(run)
    session.commit()
    playbook = {"overview": {"positioning": "定位", "evidence": []}, "pillars": []}
    article_distill_service._finalize(
        session, run, playbook=playbook, stats=[], issues=[], repair_used=False
    )
    session.commit()
    pub = session.scalar(
        select(CreatorDistillPublication).where(
            CreatorDistillPublication.platform == "wechat_mp",
            CreatorDistillPublication.author_id == "W9",
            CreatorDistillPublication.track == "article",
        )
    )
    assert pub is not None
    assert pub.latest_run_id == run.id
    assert pub.author_name == "新公众号"
