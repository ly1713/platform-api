"""博主蒸馏报告的 AI 只读入口：/api/skills/creator-distill/* + manifest + 调用日志。"""

from datetime import datetime

from sqlalchemy import select

from app.models import ApiCallLog, CreatorDistillRun


def _key(client, scopes=("read",)):
    r = client.post("/api/ai/keys", json={"name": "distill-ai", "scopes": list(scopes)})
    assert r.status_code == 200, r.text
    body = r.json()
    return {"Authorization": "Bearer " + body["api_key"]}, body["id"]


def _report(version="v1"):
    return {
        "contract_version": "article-playbook-v1",
        "overview": {
            "positioning": f"定位 {version}：用工程视角拆解 AI 进展",
            "evidence": [],
            "insufficient_evidence": True,
        },
        "pillars": [],
        "evidence_index": [],
        "confidence": 0.6,
        "uncertainties": ["样本只有 3 篇，结论待验证"],
        "stats": [],
    }


def _add_run(session, *, track="article", report=None, status="done"):
    run = CreatorDistillRun(
        platform="wechat_mp" if track == "article" else "bilibili",
        author_id="W1" if track == "article" else "A1",
        author_name="公众号甲" if track == "article" else "视频博主甲",
        track=track,
        status=status,
        stage="finalize" if status == "done" else "start",
        contract_version="article-playbook-v1" if track == "article" else "video-playbook-v1",
        corpus={
            "works": [{"content_id": 11, "title": "文章一", "status": "ready"}],
            "counts": {"total": 1, "ready": 1, "selected": 1},
            "window": {"start": "2026-01-01", "end": "2026-02-01"},
        },
        report=report if report is not None else _report(),
        validation={"issues": [], "repair_used": False},
        finished_at=datetime(2026, 1, 3, 12, 0, 0) if status == "done" else None,
    )
    session.add(run)
    session.commit()
    return run


def test_skills_list_and_detail_with_markdown(client, session):
    headers, key_id = _key(client)
    done = _add_run(session)

    r = client.get("/api/skills/creator-distill/runs", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 1
    item = body["items"][0]
    assert item["id"] == done.id
    assert item["author_name"] == "公众号甲"
    assert item["track"] == "article"
    assert item["has_report"] is True
    assert item["counts"]["selected"] == 1
    assert "report" not in item

    # 筛选透传
    r = client.get(
        "/api/skills/creator-distill/runs",
        headers=headers,
        params={"platform": "wechat_mp", "author_id": "W1", "track": "article", "limit": 5},
    )
    assert r.status_code == 200 and r.json()["count"] == 1
    r = client.get(
        "/api/skills/creator-distill/runs",
        headers=headers,
        params={"track": "video"},
    )
    assert r.status_code == 200 and r.json()["count"] == 0

    r = client.get(f"/api/skills/creator-distill/runs/{done.id}", headers=headers)
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["report"]["overview"]["positioning"].startswith("定位 v1")
    assert detail["corpus"]["works"][0]["title"] == "文章一"
    assert detail["validation"] == {"issues": [], "repair_used": False}
    assert "markdown" not in detail

    r = client.get(
        f"/api/skills/creator-distill/runs/{done.id}",
        headers=headers,
        params={"include_markdown": True},
    )
    assert r.status_code == 200, r.text
    markdown = r.json()["markdown"]
    assert markdown.startswith("# 博主蒸馏报告 · 公众号甲")
    assert "定位 v1：用工程视角拆解 AI 进展" in markdown
    assert "样本只有 3 篇" in markdown

    logs = list(
        session.scalars(
            select(ApiCallLog)
            .where(ApiCallLog.key_id == key_id)
            .order_by(ApiCallLog.id.asc())
        )
    )
    tools = [log.tool for log in logs]
    assert "list_creator_distill_runs" in tools
    assert "get_creator_distill_report" in tools
    assert all(log.status == "ok" for log in logs)


def test_skills_markdown_cleans_local_paths(client, session):
    headers, _ = _key(client)
    run = _add_run(session)
    report = dict(run.report)
    overview = dict(report["overview"])
    overview["positioning"] = "保存在/home/alice/secret.txt，点赞/播放双高"
    report["overview"] = overview
    run.report = report
    session.commit()

    r = client.get(
        f"/api/skills/creator-distill/runs/{run.id}",
        headers=headers,
        params={"include_markdown": True},
    )
    assert r.status_code == 200, r.text
    markdown = r.json()["markdown"]
    assert "保存在[路径已隐藏]" in markdown
    assert "/home/alice" not in markdown
    assert "点赞/播放双高" in markdown


def test_skills_detail_errors_are_safe_and_logged(client, session):
    headers, key_id = _key(client)
    pending = _add_run(session, report=None, status="running")
    # 显式清空 report（上面 helper 用默认报告语义，这里改成无报告）
    pending.report = None
    session.commit()

    r = client.get("/api/skills/creator-distill/runs/99999", headers=headers)
    assert r.status_code == 404
    assert "运行不存在" in r.json()["detail"]

    r = client.get(
        f"/api/skills/creator-distill/runs/{pending.id}",
        headers=headers,
        params={"include_markdown": True},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "report_not_ready"

    # 无报告时仍可看结构化详情（report=None），不强行要 markdown
    r = client.get(f"/api/skills/creator-distill/runs/{pending.id}", headers=headers)
    assert r.status_code == 200 and r.json()["report"] is None

    r = client.get(
        "/api/skills/creator-distill/runs",
        headers=headers,
        params={"track": "audio"},
    )
    assert r.status_code == 400
    assert "未知轨道" in r.json()["detail"]

    logs = list(
        session.scalars(
            select(ApiCallLog)
            .where(ApiCallLog.key_id == key_id)
            .order_by(ApiCallLog.id.asc())
        )
    )
    by_tool = [(log.tool, log.status) for log in logs]
    assert ("get_creator_distill_report", "error") in by_tool
    assert ("list_creator_distill_runs", "error") in by_tool


def test_skills_require_read_scope_and_manifest_exposes_tools(client):
    assert client.get("/api/skills/creator-distill/runs").status_code in (401, 403)
    headers, _ = _key(client, scopes=("knowledge",))
    assert client.get("/api/skills/creator-distill/runs", headers=headers).status_code == 403

    read_headers, _ = _key(client)
    manifest = client.get("/api/agent/manifest", headers=read_headers)
    assert manifest.status_code == 200, manifest.text
    body = manifest.json()
    names = {tool["name"] for tool in body["tools"]}
    assert {"list_creator_distill_runs", "get_creator_distill_report"} <= names
    tools = {tool["name"]: tool for tool in body["tools"]}
    assert tools["list_creator_distill_runs"]["path"] == "/api/skills/creator-distill/runs"
    assert tools["get_creator_distill_report"]["path"] == "/api/skills/creator-distill/runs/{run_id}"
    assert tools["get_creator_distill_report"]["scope"] == "read"
