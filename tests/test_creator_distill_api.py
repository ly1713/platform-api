"""博主蒸馏 HTTP API 单测：文章作者聚合、预览、启动、列表/详情、取消、导出。"""

from datetime import datetime

from conftest import seed_usable_models

from app.models import (
    ContentItem,
    CreatorDistillRun,
    MediaAsset,
    PlatformAccount,
    Transcript,
)


def _seed_account(session):
    acc = PlatformAccount(platform="bilibili", display_name="测试号")
    session.add(acc)
    session.flush()
    return acc


def _seed_video(session, acc, *, ext="v1", author_id="A1", author_name="博主甲", title="视频一", text="转录文本"):
    item = ContentItem(
        account_id=acc.id,
        platform=acc.platform,
        external_id=ext,
        content_type="video",
        title=title,
        author_id=author_id,
        author_name=author_name,
        published_at=datetime(2026, 1, 1, 12, 0, 0),
        duration_sec=120,
    )
    session.add(item)
    session.flush()
    asset = MediaAsset(
        content_id=item.id,
        download_status="done",
        transcribe_status="done" if text is not None else "pending",
        video_file="v.mp4",
    )
    session.add(asset)
    session.flush()
    if text:
        session.add(Transcript(asset_id=asset.id, full_text=text, model="test"))
    return item


def _seed_article(session, acc, *, ext="w1", author_id="W1", author_name="公众号甲", title="文章一", text="文章正文内容"):
    item = ContentItem(
        account_id=acc.id,
        platform="wechat_mp",
        external_id=ext,
        content_type="article",
        title=title,
        author_id=author_id,
        author_name=author_name,
        published_at=datetime(2026, 1, 2, 8, 0, 0),
    )
    session.add(item)
    session.flush()
    asset = MediaAsset(content_id=item.id, download_status="done", transcribe_status="done")
    session.add(asset)
    session.flush()
    session.add(Transcript(asset_id=asset.id, full_text=text, model="wechat_article"))
    return item


# ------------------------------------------------------------------ 文章作者

def test_article_authors_endpoint(client, session):
    acc = PlatformAccount(platform="wechat_mp", display_name="导入")
    session.add(acc)
    session.flush()
    _seed_article(session, acc, ext="w1", author_id="W1", author_name="号甲")
    _seed_article(session, acc, ext="w2", author_id="", author_name="号乙")
    session.commit()

    r = client.get("/api/creator-distill/article-authors")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2
    names = {i["author_name"] for i in body["items"]}
    assert names == {"号甲", "号乙"}
    beta = next(i for i in body["items"] if i["author_name"] == "号乙")
    assert beta["author_id_fallback"] is True
    assert beta["author_key"] == "name:号乙"

    r2 = client.get("/api/creator-distill/article-authors", params={"q": "号甲"})
    assert [i["author_name"] for i in r2.json()["items"]] == ["号甲"]


def test_article_authors_requires_auth(anon_client):
    r = anon_client.get("/api/creator-distill/article-authors")
    assert r.status_code == 401


# ------------------------------------------------------------------ 预览

def test_preview_video_and_article(client, session):
    acc = _seed_account(session)
    _seed_video(session, acc)
    session.commit()

    r = client.post(
        "/api/creator-distill/preview",
        json={"platform": "bilibili", "author_id": "A1", "track": "video", "options": {"max_works": 5}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["track"] == "video"
    assert body["author_id"] == "A1"
    assert body["can_start"] is False
    assert "model_not_configured" in body["blockers"]
    assert body["corpus"]["counts"]["selected"] == 1
    assert body["estimate"]["works"] == 1

    # 文章预览走 wechat_mp
    acc2 = PlatformAccount(platform="wechat_mp", display_name="导入")
    session.add(acc2)
    session.flush()
    _seed_article(session, acc2)
    session.commit()
    r2 = client.post(
        "/api/creator-distill/preview",
        json={"platform": "wechat_mp", "author_id": "W1", "track": "article"},
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["track"] == "article"
    assert b2["options"]["max_works"] == 20
    assert b2["corpus"]["counts"]["selected"] == 1


def test_preview_invalid_track_returns_400(client):
    r = client.post(
        "/api/creator-distill/preview",
        json={"platform": "bilibili", "author_id": "A1", "track": "audio"},
    )
    assert r.status_code == 400


# ------------------------------------------------------------------ 启动 / 列表 / 详情 / 取消 / 导出

def test_start_conflict_without_models(client, session):
    acc = _seed_account(session)
    _seed_video(session, acc)
    session.commit()
    r = client.post(
        "/api/creator-distill/runs",
        json={"platform": "bilibili", "author_id": "A1", "author_name": "博主甲", "track": "video"},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "model_not_configured"
    assert "message" in detail


def test_start_list_get_cancel_and_active_conflict(client, session):
    acc = _seed_account(session)
    _seed_video(session, acc)
    seed_usable_models(session, work_types=("video_understanding", "text_analysis"))
    session.commit()

    r = client.post(
        "/api/creator-distill/runs",
        json={"platform": "bilibili", "author_id": "A1", "author_name": "博主甲", "track": "video"},
    )
    assert r.status_code == 202, r.text
    body = r.json()
    run_id = body["run_id"]
    assert body["status"] == "queued"

    # 再次启动 → 409 active_run 且带 run_id
    r2 = client.post(
        "/api/creator-distill/runs",
        json={"platform": "bilibili", "author_id": "A1", "track": "video"},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "active_run"
    assert r2.json()["detail"]["run_id"] == run_id

    # 列表
    rl = client.get("/api/creator-distill/runs", params={"platform": "bilibili"})
    assert rl.status_code == 200
    lst = rl.json()
    assert lst["count"] == 1
    assert lst["items"][0]["id"] == run_id
    assert lst["items"][0]["has_report"] is False
    assert lst["items"][0]["track"] == "video"

    # 详情
    rd = client.get(f"/api/creator-distill/runs/{run_id}")
    assert rd.status_code == 200, rd.text
    detail = rd.json()
    assert detail["id"] == run_id
    assert detail["report"] is None
    assert detail["corpus"]["works"]
    assert detail["options"]["max_works"] == 15

    # 不存在的 run → 404
    assert client.get("/api/creator-distill/runs/999999").status_code == 404

    # 没报告时导出 → 409
    re_ = client.get(f"/api/creator-distill/runs/{run_id}/export")
    assert re_.status_code == 409
    assert re_.json()["detail"]["code"] == "report_not_ready"

    # 取消
    rc = client.post(f"/api/creator-distill/runs/{run_id}/cancel")
    assert rc.status_code == 200, rc.text
    assert rc.json() == {"run_id": run_id, "status": "cancelled", "cancelled": True}

    # 再取消 → 409 not_active
    rc2 = client.post(f"/api/creator-distill/runs/{run_id}/cancel")
    assert rc2.status_code == 409
    assert rc2.json()["detail"]["code"] == "not_active"

    assert client.post("/api/creator-distill/runs/999999/cancel").status_code == 404
    assert client.get("/api/creator-distill/runs/999999/export").status_code == 404


def test_export_markdown_report(client, session):
    run = CreatorDistillRun(
        platform="bilibili",
        author_id="A1",
        author_name="博主甲",
        track="video",
        status="done",
        stage="finalize",
        contract_version="video-playbook-v1",
        corpus_hash="abc123",
        corpus={
            "works": [{"content_id": 1, "title": "视频一", "status": "ready"}],
            "counts": {"total": 1, "selected": 1},
            "window": {"start": None, "end": None},
            "excluded_reasons": [],
        },
        report={
            "contract_version": "video-playbook-v1",
            "overview": {"positioning": "定位", "audience": "受众", "promise": "承诺", "platform_fit": "适配", "evidence": [], "insufficient_evidence": True},
            "pillars": [],
            "global_playbook": {
                "signature_moves": {
                    "summary": "招牌动作",
                    "items": [],
                    "evidence": [{"work_id": 1, "shot_ids": ["s1"], "times": [3.5], "quote": ""}],
                    "insufficient_evidence": False,
                }
            },
            "evidence_index": [{"work_id": 1, "shot_ids": ["s1"], "times": [0], "quote": "你好"}],
            "confidence": 0.8,
            "uncertainties": ["样本少"],
        },
        validation={"issues": [], "repair_used": False},
        finished_at=datetime(2026, 1, 3, 12, 0, 0),
    )
    session.add(run)
    session.commit()

    r = client.get(f"/api/creator-distill/runs/{run.id}/export")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/markdown")
    assert "attachment" in r.headers["content-disposition"]
    text = r.text
    assert "# 博主蒸馏报告 · 博主甲" in text
    assert "覆盖审计" in text
    assert "招牌动作" in text
    assert "作品《视频一》" in text
    assert "0:03.5" in text
    assert "样本少" in text


# ------------------------------------------------------------------ 文章轨端到端

def test_article_run_e2e_start_drain_detail_export(client, session, monkeypatch):
    from test_article_distill_service import FakeRouter, _drain, _seed_account, _seed_article

    from app.services import article_distill_service as ads

    acc = _seed_account(session)
    _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    seed_usable_models(session, work_types=("text_analysis",))
    session.commit()

    router = FakeRouter()
    monkeypatch.setattr(ads, "ModelAccessService", lambda: router)

    r = client.post(
        "/api/creator-distill/runs",
        json={
            "platform": "wechat_mp",
            "author_id": "W1",
            "author_name": "公众号甲",
            "track": "article",
        },
    )
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]

    _drain(session)
    session.expire_all()

    rd = client.get(f"/api/creator-distill/runs/{run_id}")
    assert rd.status_code == 200, rd.text
    detail = rd.json()
    assert detail["status"] == "done", detail.get("error")
    assert detail["report"]["pillars"]
    assert "synthesis" not in detail["progress"]
    assert detail["validation"]["repair_used"] is False
    assert detail["diff"] in (None, {})
    assert router.count("creator_distill_card") == 3

    re_ = client.get(f"/api/creator-distill/runs/{run_id}/export")
    assert re_.status_code == 200, re_.text
    assert re_.headers["content-type"].startswith("text/markdown")
    assert 'filename="creator-distill-article-' in re_.headers["content-disposition"]
    body = re_.text
    assert "# 博主蒸馏报告 · 公众号甲" in body
    assert "## 覆盖审计" in body
    assert "## 全局方法论" in body
    assert "## 证据索引" in body
