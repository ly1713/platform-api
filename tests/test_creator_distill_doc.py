"""文章轨报告 Markdown 渲染：全部章节、覆盖审计、证据格式、导出头。"""

from datetime import datetime

import pytest

from app.core.article_distill_contract import (
    ARTICLE_GLOBAL_SECTION_SPEC,
    ARTICLE_PILLAR_SECTION_SPEC,
)
from app.core.video_distill_contract import (
    VIDEO_GLOBAL_SECTION_SPEC,
    VIDEO_PILLAR_SECTION_SPEC,
)
from app.models import CreatorDistillRun
from app.services.creator_distill_doc import render_report_markdown


def _section(label, evidence):
    return {
        "summary": f"{label}总结",
        "items": [
            {
                "title": f"{label}要点",
                "detail": f"{label}细节",
                "when_to_use": "写作时",
                "stat_refs": ["article.chars_avg"],
                "evidence": evidence,
                "insufficient_evidence": False,
            }
        ],
        "evidence": evidence,
        "insufficient_evidence": False,
    }


def _article_run():
    ev = {"work_id": 11, "quote": "大家好", "char_start": 0, "char_end": 3}
    pillars = [
        {
            "pillar_id": "p1",
            "name": "写作方法",
            "summary": "栏目总结",
            "sections": {
                key: _section(label, [ev]) for key, label, _crit in ARTICLE_PILLAR_SECTION_SPEC
            },
            "when_to_use": ["写干货"],
            "answers": [
                {
                    "perspective": "读者",
                    "question": "读者关心什么？",
                    "answer": "要点清晰",
                    "evidence": [ev],
                }
            ],
            "insufficient_evidence": False,
        },
        {
            "pillar_id": "p2",
            "name": "边界栏目",
            "summary": "证据不足的栏目",
            "sections": {},
            "when_to_use": [],
            "answers": [],
            "insufficient_evidence": True,
        },
    ]
    report = {
        "contract_version": "article-playbook-v1",
        "overview": {
            "positioning": "写作教练",
            "reader_persona": "新手",
            "promise": "学会三个技巧",
            "evidence": [ev],
            "insufficient_evidence": False,
        },
        "pillars": pillars,
        "language_fingerprint": {
            "tone": "口语",
            "person": "第一人称",
            "sentence_habit": "短句",
            "rhetoric": "比喻",
            "catchphrases": [
                {"text": "大家好", "work_id": 11, "char_start": 0, "char_end": 3}
            ],
            "evidence": [ev],
            "insufficient_evidence": False,
        },
        "quote_library": [
            {"work_id": 11, "text": "大家好", "char_start": 0, "char_end": 3, "why": "开场"}
        ],
        "evidence_index": [ev],
        "confidence": 0.8,
        "uncertainties": ["样本有限"],
        "stats": [
            {
                "id": "article.chars_avg",
                "label": "平均字数",
                "value": 120.5,
                "unit": "字",
                "available": True,
            },
            {
                "id": "article.avg_play",
                "label": "平均阅读/播放",
                "value": None,
                "unit": "次",
                "available": False,
                "note": "无互动快照数据",
            },
        ],
    }
    for key, label, _crit in ARTICLE_GLOBAL_SECTION_SPEC:
        report[key] = _section(label, [ev])
    report["what_would_change"] = {
        "summary": "什么会推翻结论",
        "items": [],
        "evidence": [],
        "insufficient_evidence": False,
    }
    return CreatorDistillRun(
        id=7,
        platform="wechat_mp",
        author_id="W1",
        author_name="公众号甲",
        track="article",
        status="done",
        stage="finalize",
        contract_version="article-playbook-v1",
        corpus_hash="hash-abc",
        corpus={
            "works": [
                {"content_id": 11, "title": "文章一", "status": "ready"},
                {"content_id": 12, "title": "文章二", "status": "failed", "error": "模型调用失败"},
            ],
            "counts": {
                "total": 4,
                "deduped": 0,
                "excluded": 2,
                "ready": 2,
                "need_transcribe": 0,
                "missing_media": 0,
                "selected": 2,
                "not_sampled": 0,
            },
            "window": {"start": "2026-01-01", "end": "2026-02-01"},
            "excluded_reasons": [
                {"content_id": 13, "title": "正文缺失篇", "reason": "正文缺失（未找到可用的文章文本）"}
            ],
        },
        report=report,
        validation={
            "issues": [
                {"level": "hard", "code": "x", "message": "示例严重问题"},
                {"level": "soft", "code": "quote_span_backfilled", "message": "已回填"},
            ],
            "repair_used": False,
            "diff": {
                "added_works": [11],
                "removed_works": [],
                "added_pillars": ["栏目新增"],
                "removed_pillars": [],
                "stat_changes": {"article.chars_avg": {"before": 100, "after": 120.5}},
            },
        },
        finished_at=datetime(2026, 1, 3, 12, 0, 0),
    )


def test_article_markdown_contains_all_sections_and_evidence():
    run = _article_run()
    text = render_report_markdown(run)

    assert "# 博主蒸馏报告 · 公众号甲" in text
    assert "- 轨道：文章轨" in text
    assert "- 平台：wechat_mp" in text
    assert "- 契约版本：article-playbook-v1" in text
    # 覆盖审计
    assert "## 覆盖审计" in text
    assert "语料指纹：`hash-abc`" in text
    assert "语料时间窗：2026-01-01 ~ 2026-02-01" in text
    assert "失败作品（1 条）" in text
    assert "《文章二》：模型调用失败" in text
    assert "正文缺失（未找到可用的文章文本）" in text
    # 校验状态 + diff
    assert "## 校验状态" in text
    assert "严重问题（hard）：1 条" in text
    assert "是否使用过修复调用：否" in text
    assert "### 与上次完成运行相比" in text
    assert "added_works: [11]" in text
    # 统计（不可得显示）
    assert "## 后端确定性统计" in text
    assert "平均字数" in text
    assert "120.5 字" in text
    assert "不可得" in text
    assert "无互动快照数据" in text
    # 概览 + 栏目 + 全部全局章节
    assert "## 账号定位与人设" in text
    assert "**账号定位**：写作教练" in text
    assert "**读者画像**：新手" in text
    assert "### 栏目 1：写作方法" in text
    assert "**何时用**：" in text
    assert "#### 多视角问答" in text
    assert "⚠️ 该栏目证据不足" in text
    assert "## 全局方法论" in text
    for key, label, _crit in ARTICLE_GLOBAL_SECTION_SPEC:
        assert f"## {label}" in text, key
    # 证据格式：作品标题 · 字符区间 · 逐字引语
    assert "- 作品《文章一》 · 字符 [0, 3] · 引语「大家好」" in text
    assert "引用统计：article.chars_avg" in text
    # 语言指纹 / 金句库 / 证据索引 / 不确定性
    assert "## 语言风格指纹" in text
    assert "**语气**：口语" in text
    assert "「大家好」（《文章一》 · 字符 [0, 3]）" in text
    assert "## 金句库" in text
    assert "（《文章一》 · 字符 [0, 3] · 开场）" in text
    assert "## 证据索引" in text
    assert "## 不确定性与数据盲区" in text
    assert "- 样本有限" in text
    assert "总体置信度" in text


def test_article_markdown_raises_without_report():
    run = _article_run()
    run.report = None
    with pytest.raises(ValueError):
        render_report_markdown(run)


def test_article_export_endpoint_headers_and_body(client, session):
    run = _article_run()
    session.add(run)
    session.commit()

    r = client.get(f"/api/creator-distill/runs/{run.id}/export")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/markdown")
    disposition = r.headers["content-disposition"]
    assert "attachment" in disposition
    assert 'filename="creator-distill-article-7.md"' in disposition
    assert "filename*=UTF-8''" in disposition
    body = r.text
    assert "# 博主蒸馏报告 · 公众号甲" in body
    assert "## 覆盖审计" in body
    assert "## 全局方法论" in body


def test_article_export_endpoint_cleans_paths_in_markdown(client, session):
    run = _article_run()
    run.report["overview"]["positioning"] = (
        "保存在/home/alice/secret.txt，见「/var/log/secret.log」，点赞/播放双高"
    )
    session.add(run)
    session.commit()

    r = client.get(f"/api/creator-distill/runs/{run.id}/export")
    assert r.status_code == 200, r.text
    assert "保存在[路径已隐藏]" in r.text
    assert "「[路径已隐藏]」" in r.text
    assert "/home/alice" not in r.text and "/var/log" not in r.text
    assert "点赞/播放双高" in r.text


def test_render_report_markdown_tolerates_invalid_work_id():
    run = _article_run()
    run.report["evidence_index"] = [{"work_id": "bad", "quote": "大家好"}]
    run.report["quote_library"] = [
        {"work_id": "bad", "text": "大家好", "why": "开场"}
    ]
    text = render_report_markdown(run)
    assert "作品#bad" in text


def _video_run():
    ev = {"work_id": 21, "shot_ids": ["s1", "s2"], "times": [3.0,8.5], "quote": "大家好"}
    pillars = [
        {
            "pillar_id": "p1",
            "name": "剪辑教学",
            "summary": "栏目总结",
            "sections": {
                key: _section(label, [ev]) for key, label, _crit in VIDEO_PILLAR_SECTION_SPEC
            },
            "when_to_use": ["剪短视频"],
            "answers": [
                {
                    "perspective": "镜头剪辑",
                    "question": "钩子怎么剪？",
                    "answer": "前 3 秒给冲突",
                    "evidence": [ev],
                }
            ],
            "insufficient_evidence": False,
        },
    ]
    report = {
        "contract_version": "video-playbook-v1",
        "overview": {
            "positioning": "剪辑教练",
            "audience": "新手剪辑师",
            "promise": "学会钩子",
            "platform_fit": "抖音竖屏",
            "evidence": [ev],
            "insufficient_evidence": False,
        },
        "pillars": pillars,
        "global_playbook": {
            key: _section(label, [ev])
            for key, label, _crit in VIDEO_GLOBAL_SECTION_SPEC
        },
        "evidence_index": [ev],
        "confidence": 0.7,
        "uncertainties": ["未听到音频"],
        "stats": [
            {
                "id": "video.work_count",
                "label": "纳入作品数",
                "value": 3,
                "available": True,
            },
            {
                "id": "video.beat_cut_ratio",
                "label": "卡点剪辑占比",
                "value": None,
                "available": False,
                "note": "librosa 未安装",
            },
        ],
    }
    return CreatorDistillRun(
        id=8,
        platform="douyin",
        author_id="A1",
        author_name="视频博主甲",
        track="video",
        status="done",
        stage="finalize",
        contract_version="video-playbook-v1",
        corpus_hash="hash-vid",
        corpus={
            "works": [
                {"content_id": 21, "title": "视频一", "status": "ready"},
                {"content_id": 22, "title": "视频二", "status": "failed", "error": "视频工艺拆解失败"},
            ],
            "counts": {
                "total": 5,
                "deduped": 0,
                "excluded": 1,
                "ready": 4,
                "need_transcribe": 0,
                "missing_media": 1,
                "selected": 2,
                "not_sampled": 2,
            },
            "window": {"start": "2026-01-01", "end": "2026-02-01"},
            "excluded_reasons": [],
        },
        report=report,
        validation={"issues": [], "repair_used": True, "diff": {}},
        finished_at=datetime(2026, 1, 4, 12, 0, 0),
    )


def test_video_markdown_contains_video_sections_and_evidence():
    run = _video_run()
    text = render_report_markdown(run)

    assert "# 博主蒸馏报告 · 视频博主甲" in text
    assert "- 轨道：视频轨" in text
    assert "- 平台：douyin" in text
    assert "- 契约版本：video-playbook-v1" in text
    assert "缺视频 1" in text
    assert "失败作品（1 条）" in text
    assert "《视频二》：视频工艺拆解失败" in text
    assert "是否使用过修复调用：是" in text
    # 统计
    assert "纳入作品数 (`video.work_count`) | 3" in text
    assert "卡点剪辑占比 (`video.beat_cut_ratio`) | 不可得" in text
    assert "librosa 未安装" in text
    # 视频概览字段（无读者画像）
    assert "**账号定位**：剪辑教练" in text
    assert "**目标受众**：新手剪辑师" in text
    assert "**价值承诺**：学会钩子" in text
    assert "**平台适配**：抖音竖屏" in text
    assert "读者画像" not in text
    # 栏目：视频轨 7 节
    assert "### 栏目 1：剪辑教学" in text
    for key, label, _crit in VIDEO_PILLAR_SECTION_SPEC:
        assert f"#### {label}" in text, key
    assert "#### 多视角问答" in text
    # 全局：视频轨 16 节
    assert "## 全局方法论" in text
    for key, label, _crit in VIDEO_GLOBAL_SECTION_SPEC:
        assert f"## {label}" in text, key
    # 视频证据：镜头 + 时间点 + 引语
    assert "- 作品《视频一》 · 镜头 s1, s2 · 时间点 0:03, 0:08.5 · 引语「大家好」" in text
    # 视频轨不渲染文章专属章节
    assert "## 语言风格指纹" not in text
    assert "## 金句库" not in text
    assert "## 证据索引" in text
    assert "## 不确定性与数据盲区" in text
    assert "- 未听到音频" in text


def test_video_export_endpoint_headers(client, session):
    run = _video_run()
    session.add(run)
    session.commit()

    r = client.get(f"/api/creator-distill/runs/{run.id}/export")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/markdown")
    assert 'filename="creator-distill-video-8.md"' in r.headers["content-disposition"]
