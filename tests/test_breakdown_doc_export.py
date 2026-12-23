"""爆款拆解 → 文档导出（``format="breakdown"``）。

这个文件守的是一条**曾经在真实端到端链路上断掉**的能力：外部 agent（Gemini
等）拿到视频数据、做完爆款拆解之后，导出的文档里**没有任何数字、也没有拆解
结论**。原来的 ``md`` 导出只有「标题 + 摘要 + 标签 + 转录」，那是作品档案；
用户要的是「根据这些数据做拆解、再落成文档」。

断点有三处，全部被测到：

1. ``app/api/skills.py`` 里有一份与 ``assets.ExportRequest`` 同构的 ``ExportBody``，
   格式白名单只到 md/json —— MCP 转发过来的 ``breakdown`` 在那一层就被 422 拒掉。
2. ``ExportRequest`` 自己的白名单同样只到 md/json。
3. 导出实现本来就没有 breakdown 分支。

前两处属于**同一条白名单写了两份**，修法是删掉重复的那份；对应测试盯的是
「经由 skills 转发也能导出 breakdown」，防它再漂移。
"""

from datetime import datetime

import pytest


def _seed(db):
    """一条「已转录 + 已做视频理解 + 有互动指标 + 有评论 + 拆解已完成」的素材。

    直接写库：本文件测的是导出渲染，采集/转录/拆解各有自己的验收。
    """
    from app.models import (
        Comment,
        ContentItem,
        ContentMetricSnapshot,
        MediaAsset,
        ViralBreakdown,
    )

    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="doc-export-1",
        content_type="video",
        title="3 个让老板主动加薪的沟通话术",
        author_name="职场老张",
        author_id="doc-author",
        url="https://www.douyin.com/video/doc-export-1",
        duration_sec=42,
        published_at=datetime(2026, 11, 20, 19, 30, 0),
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
    db.add(
        ContentMetricSnapshot(
            content_id=content.id,
            play=1_284_000,
            like=96_400,
            comment=8_120,
            favorite=21_300,
            share=15_700,
            captured_at=datetime.utcnow(),
        )
    )
    for i, (text, likes) in enumerate(
        [("这个第三条真的救命", 12800), ("求一份话术模板", 9400), ("收藏了", 2950)]
    ):
        db.add(
            Comment(
                content_id=content.id,
                platform="douyin",
                comment_id=f"c{i}",
                nickname=f"用户{i}",
                content=text,
                like_count=likes,
                created_at=datetime.utcnow(),
            )
        )
    db.add(
        ViralBreakdown(
            asset_id=asset.id,
            status="done",
            score=91.0,
            verdict="反常识开场 + 三段可抄话术，评论区直接求模板",
            sections={
                "hook": {"hook_type": "反常识否定", "why": "制造身份认同"},
                "structure": [{"segment": "0-4s", "role": "钩子", "summary": "反常识提问"}],
                "blueprint": ["先用反常识否定开场", "每条干货给一个可抄句式"],
            },
            comment_insights={"top_themes": ["求可抄模板"], "questions": ["有没有模板"]},
            data_context={
                "play": 1_284_000,
                "like": 96_400,
                "comment": 8_120,
                "favorite": 21_300,
                "share": 15_700,
                "play_vs_median": 2.4,
                "like_vs_median": 1.8,
                "engagement_rate": 0.11,
                "percentile": 0.93,
            },
            produced_by="external:gemini",
            contract_version="ext-v1",
            created_at=datetime.utcnow(),
        )
    )
    db.commit()
    return asset.id


# ------------------------------------------------------------------
# 渲染层
# ------------------------------------------------------------------


def test_render_contains_data_verdict_and_comments():
    """渲染出的 Markdown 必须同时有：真实数字、拆解结论、评论依据。"""
    from app.services.breakdown_doc import render_breakdown_markdown

    md = render_breakdown_markdown(
        title="标题",
        breakdown={
            "verdict": "结论原文",
            "score": 91.0,
            "data_context": {"play": 1_284_000, "like": 96_400, "engagement_rate": 0.11},
            "sections": {"hook": {"hook_type": "反常识"}},
            "comment_insights": {"top_themes": ["求模板"]},
            "produced_by": "external:gemini",
        },
        comments=[{"nickname": "用户0", "like_count": 12800, "content": "救命"}],
        comment_total=5,
    )
    # 千分位是给人看的；1384 型裸数字不算「有数据」。
    assert "1,284,000" in md
    assert "96,400" in md
    assert "11.0%" in md
    assert "结论原文" in md
    assert "反常识" in md
    assert "救命" in md
    assert "共 5 条" in md
    assert "external:gemini" in md


def test_render_shows_unknown_rather_than_zero_for_missing_metrics():
    """缺数据写「未知」，**不能**写 0——0 是真实数据，混为一谈会让读者误判。"""
    from app.services.breakdown_doc import render_breakdown_markdown

    md = render_breakdown_markdown(
        title="标题",
        breakdown={"verdict": "结论", "data_context": {"play": 0}},
    )
    assert "未知" in md
    # play=0 是真实值，必须如实出现
    assert "| 播放 | 0 |" in md


def test_render_never_crashes_on_partial_report():
    """外部 agent 回传的报告常常只有结论，其余是 None。

    渲染层是导出的最后一道关：这里抛异常＝整批素材导不出来。
    """
    from app.services.breakdown_doc import render_breakdown_markdown

    md = render_breakdown_markdown(
        title="",
        breakdown={
            "verdict": None,
            "sections": {"hook": None, "structure": None, "pacing": None},
            "comment_insights": None,
            "data_context": None,
        },
    )
    assert "（无标题）" in md
    assert "（无结论）" in md


def test_render_renders_shot_plan_table():
    """ext-v2 的镜头计划要落进导出文档；脏数据收进 raw 而不崩。"""
    from app.services.breakdown_doc import render_breakdown_markdown

    md = render_breakdown_markdown(
        title="标题",
        breakdown={
            "verdict": "结论",
            "sections": {
                "shot_plan": [
                    {"shot_id": "s1", "start": 0.0, "end": 2.4, "production": "实拍",
                     "role": "钩子", "note": "开场吸睛"},
                    {"shot_id": "s2", "production": "不确定"},
                    {"raw": "脏数据"},
                ]
            },
        },
    )
    assert "## 镜头计划" in md
    assert "| s1 | 0.0-2.4s | 实拍 | 钩子 | 开场吸睛 |" in md
    assert "| s2 | — | 不确定 | — | — |" in md
    assert "脏数据" in md


# ------------------------------------------------------------------
# 端点
# ------------------------------------------------------------------


def test_assets_export_breakdown_returns_full_document(client, session):
    """``POST /api/assets/export`` ``format="breakdown"`` 返回数据 + 结论。"""
    asset_id = _seed(session)
    r = client.post(
        "/api/assets/export",
        json={"asset_ids": [asset_id], "format": "breakdown"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["format"] == "breakdown"
    assert body["exported"] == [asset_id]
    assert body["skipped"] == []
    assert "1,284,000" in body["content"]
    assert "反常识开场 + 三段可抄话术" in body["content"]


def test_skills_export_forwards_breakdown(client, session):
    """**经 ``/api/skills/assets/export`` 转发**也要能导出 breakdown。

    这条是本次回归的靶心：skills 曾持有一份独立的格式白名单（只到 md/json），
    MCP 通道的 ``breakdown`` 在那一层被 422 掉，而错误在转发链上看不见，
    表现为「导出成功但文档是空的」。
    """
    from app.core.api_auth import generate_key
    from app.models import ApiKey

    asset_id = _seed(session)
    raw, key_hash, prefix = generate_key()
    session.add(ApiKey(name="doc-test", key_hash=key_hash, prefix=prefix, scopes=["read"]))
    session.commit()

    r = client.post(
        "/api/skills/assets/export",
        json={"asset_ids": [asset_id], "format": "breakdown"},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["format"] == "breakdown"
    assert body["exported"] == [asset_id]
    assert "1,284,000" in body["content"]


def test_skills_export_rejects_unknown_format_with_422(client, session):
    """未知 format 必须是 422 而不是 500。

    ``skill_export_assets`` 手动构造 ``ExportRequest``，FastAPI 不再自动兜住
    校验错误；不显式转成 HTTPException 就是 500，调用方看不出是自己传错了。
    """
    from app.core.api_auth import generate_key
    from app.models import ApiKey

    raw, key_hash, prefix = generate_key()
    session.add(ApiKey(name="doc-test-422", key_hash=key_hash, prefix=prefix, scopes=["read"]))
    session.commit()

    r = client.post(
        "/api/skills/assets/export",
        json={"asset_ids": [1], "format": "docx"},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert r.status_code == 422
    assert "format" in r.text


def test_export_skips_unfinished_breakdown_explicitly(client, session):
    """拆解没做完的素材进 ``skipped`` 并给出原因，而不是悄悄消失。

    悄悄少导一条比报错更糟：读者会以为那条视频没有爆点。
    """
    from app.models import ViralBreakdown

    asset_id = _seed(session)
    row = session.query(ViralBreakdown).filter_by(asset_id=asset_id).one()
    row.status = "pending"
    session.commit()

    r = client.post(
        "/api/assets/export",
        json={"asset_ids": [asset_id], "format": "breakdown"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["exported"] == []
    assert body["content"] == ""
    assert [s["asset_id"] for s in body["skipped"]] == [asset_id]
    assert "pending" in body["skipped"][0]["reason"]


def test_export_breakdown_reports_missing_asset(client, session):
    """不存在的 id 也进 ``skipped``：批量导出不能因为一条坏 id 整批失败。"""
    r = client.post(
        "/api/assets/export",
        json={"asset_ids": [999999], "format": "breakdown"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["skipped"][0]["asset_id"] == 999999


@pytest.mark.parametrize("fmt", ["md", "json"])
def test_existing_formats_unchanged(client, session, fmt):
    """``md`` / ``json`` 的既有形状不能被 breakdown 改动破坏。

    ``md`` 是既有契约（前端导出按钮、外部脚本都在用），所以新格式是**新增
    枚举值**，不是往 md 里塞内容。
    """
    asset_id = _seed(session)
    r = client.post("/api/assets/export", json={"asset_ids": [asset_id], "format": fmt})
    assert r.status_code == 200, r.text
    body = r.json()
    if fmt == "json":
        assert isinstance(body, list)
        assert body[0]["title"] == "3 个让老板主动加薪的沟通话术"
    else:
        assert body["format"] == "md"
        assert "## 转录全文" in body["content"]
        # md 里**不该**出现拆解结论：它是作品档案，不是分析报告。
        assert "反常识开场 + 三段可抄话术" not in body["content"]


def test_render_escapes_pipes_and_newlines_in_tables():
    """表格单元格里的 | 和换行不能把 Markdown 表格撑破。"""
    from app.services.breakdown_doc import render_breakdown_markdown

    md = render_breakdown_markdown(
        title="标题",
        breakdown={
            "verdict": "结论",
            "sections": {
                "shot_plan": [
                    {"shot_id": "s1", "start": 0.0, "end": 2.0, "production": "实拍",
                     "role": "钩子", "note": "含|竖线\n第二行"}
                ],
                "structure": {"raw": "a | b\nc"},
            },
        },
    )
    assert "含\\|竖线 第二行" in md
    assert "a \\| b c" in md
    for line in md.splitlines():
        if line.startswith("| s1"):
            assert line.replace("\\|", "").count("|") == 6  # 5 列 + 首尾
