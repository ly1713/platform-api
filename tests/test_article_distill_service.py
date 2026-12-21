"""文章轨端到端 handlers 单测：假模型跑完整阶段链、引语回填/修复、失败隔离、取消、replay、diff。"""

import asyncio
import json
import re
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from conftest import seed_usable_models

from app.core.article_distill_contract import (
    ARTICLE_GLOBAL_SECTION_SPEC,
    ARTICLE_PILLAR_SECTION_SPEC,
)
from app.core.queue import NonRetryableJobError
from app.models import (
    ContentItem,
    CreatorArticleCard,
    CreatorDistillRun,
    JobQueue,
    MediaAsset,
    ModelAssignment,
    PlatformAccount,
    Transcript,
)
from app.services import article_distill_service as ads
from app.services import creator_distill_service as cd
from app.services.model_access_service import ModelCallError, ModelConfigError

TEXT = "大家好，今天分享三个写作技巧。第一，先列大纲。第二，写好标题。第三，反复修改。"


# ------------------------------------------------------------------ 种子数据


def _seed_account(db, platform="wechat_mp"):
    acc = PlatformAccount(platform=platform, display_name="导入")
    db.add(acc)
    db.flush()
    return acc


def _seed_article(db, acc, *, ext, author_id="W1", author_name="公众号甲", title="文章", text=TEXT, published_at=None):
    item = ContentItem(
        account_id=acc.id,
        platform="wechat_mp",
        external_id=ext,
        content_type="article",
        title=title,
        author_id=author_id,
        author_name=author_name,
        published_at=published_at or datetime(2026, 1, 2, 8, 0, 0),
        extra={"html": f"<article><p>{text}</p></article>"},
    )
    db.add(item)
    db.flush()
    asset = MediaAsset(content_id=item.id, download_status="done", transcribe_status="done")
    db.add(asset)
    db.flush()
    db.add(Transcript(asset_id=asset.id, full_text=text, model="wechat_article"))
    db.flush()
    return item


def _start_run(db, *, author_id="W1", author_name="公众号甲", options=None):
    if db.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis")) is None:
        seed_usable_models(db, work_types=("text_analysis",))
    return cd.start_run(
        db,
        platform="wechat_mp",
        author_id=author_id,
        author_name=author_name,
        track="article",
        options=options or {"max_works": 20},
    )


# ------------------------------------------------------------------ 假模型输出


def _evidence(work_id):
    return {"work_id": work_id, "quote": "大家好"}


def make_card(work_id, *, quote="大家好"):
    return {
        "topic": "写作技巧",
        "target_reader": "写作新手",
        "title_formula": {"pattern": "数字+痛点", "features": "标题含三个技巧"},
        "opening_hook": {"type": "开门见山", "quote": quote, "why": "直接点题"},
        "structure": [
            {"heading": "开头", "role": "开头", "summary": "点题", "char_start": 0, "char_end": 29}
        ],
        "argumentation": [
            {"type": "引用", "quote": "先列大纲", "effect": "给出可执行建议"}
        ],
        "language_fingerprint": {
            "tone": "口语",
            "person": "第一人称",
            "sentence_habit": "短句",
            "rhetoric": "排比",
            "catchphrases": [{"text": "大家好", "why": "固定开场"}],
        },
        "quotes": [{"text": "大家好", "why": "开场"}],
        "cta": {"present": False, "type": "", "quote": ""},
        "reusable_template": {
            "name": "三点技巧模板",
            "when_to_use": "干货分享",
            "outline": ["开场", "三点", "总结"],
            "title_patterns": ["三个技巧"],
            "opening_moves": ["大家好"],
            "closing_moves": ["反复修改"],
        },
        "boundaries": {"when_not_to_use": "不适合故事类", "risks": ["可能显得枯燥"]},
        "confidence": 0.8,
        "uncertainties": ["样本少"],
    }


def make_cluster(work_ids):
    wids = list(dict.fromkeys(int(w) for w in work_ids))
    if len(wids) >= 2:
        mid = max(1, len(wids) // 2)
        pillars = [
            {"id": "p1", "name": "栏目一", "work_ids": wids[:mid], "summary": "写作方法"},
            {"id": "p2", "name": "栏目二", "work_ids": wids[mid:], "summary": "其他话题"},
        ]
    else:
        pillars = [{"id": "p1", "name": "栏目一", "work_ids": wids, "summary": "写作方法"}]
    questions = [
        {"perspective": p, "question": f"{p}关心什么？"}
        for p in ("读者", "平台分发", "写作执行", "语言风格", "商业转化")
    ]
    return {"pillars": pillars, "questions": questions}


def make_pillar(pillar_id, work_ids, name=""):
    ev = _evidence(work_ids[0])
    sections = {}
    for key, label, _critical in ARTICLE_PILLAR_SECTION_SPEC:
        sections[key] = {
            "summary": f"{label}概述",
            "items": [
                {
                    "title": f"{label}标题",
                    "detail": f"{label}细节",
                    "when_to_use": "写作时",
                    "stat_refs": [],
                    "evidence": [ev],
                    "insufficient_evidence": False,
                }
            ],
            "evidence": [ev],
            "insufficient_evidence": False,
        }
    return {
        "pillar_id": pillar_id,
        "name": name or f"栏目{pillar_id}",
        "summary": "栏目总结",
        "sections": sections,
        "when_to_use": ["写干货"],
        "answers": [
            {"perspective": "读者", "question": "读者关心什么？", "answer": "要点清晰", "evidence": [ev]}
        ],
        "insufficient_evidence": False,
    }


def make_playbook(work_id, *, broken=False):
    ev = _evidence(work_id)
    sections = {}
    for key, label, _critical in ARTICLE_GLOBAL_SECTION_SPEC:
        sections[key] = {
            "summary": "" if broken and key == "column_matrix" else f"{label}概述",
            "items": [],
            "evidence": [] if broken and key == "column_matrix" else [ev],
            "insufficient_evidence": False,
        }
    return {
        "overview": {
            "positioning": "写作教练",
            "reader_persona": "新手",
            "promise": "学会三个技巧",
            "evidence": [ev],
            "insufficient_evidence": False,
        },
        "pillars": [],
        **sections,
        "language_fingerprint": {
            "tone": "口语",
            "person": "第一人称",
            "sentence_habit": "短句",
            "rhetoric": "比喻",
            "catchphrases": [{"work_id": work_id, "text": "大家好"}],
            "evidence": [ev],
            "insufficient_evidence": False,
        },
        "quote_library": [{"work_id": work_id, "text": "大家好", "why": "开场"}],
        "evidence_index": [ev],
        "confidence": 0.8,
        "uncertainties": ["样本有限"],
    }


def _result(payload):
    return SimpleNamespace(
        data={"__raw_text": json.dumps(payload, ensure_ascii=False)},
        used_model_key="fake-model",
        usage={"total_tokens": 10},
    )


class FakeRouter:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.card_queue: dict[int, list] = {}
        self.raise_for_work: set[int] = set()
        self.model_call_errors: dict[int, Exception] = {}
        self.invalid_pillar_ids: set[str] = set()
        self.cluster_queue: list = []
        self.pillar_queue: list = []
        self.global_queue: list = []
        self.repair_queue: list = []
        self.config_error = False
        self.card_quote = "大家好"
        self.timeouts: list[tuple[str, object]] = []

    async def call_with_fallback(self, db, **kwargs):
        if self.config_error:
            raise ModelConfigError(
                "模型未配置",
                attempt_group_id="",
                primary_model_id=None,
                primary_model_key="",
                fallback_model_id=None,
                fallback_model_key="",
                primary_error_class="config",
                primary_error_message="未配置",
                fallback_error_class="",
                fallback_error_message="",
            )
        op = kwargs["operation"]
        prompt = kwargs["request"]["messages"][0]["content"]
        self.calls.append((op, prompt))
        self.timeouts.append((op, kwargs["request"].get("timeout")))
        if op == "creator_distill_card":
            wid = int(re.search(r"work_id=(\d+)", prompt).group(1))
            if wid in self.raise_for_work:
                raise RuntimeError("该篇模型调用失败")
            if wid in self.model_call_errors:
                raise self.model_call_errors[wid]
            queue = self.card_queue.get(wid)
            if queue:
                payload = queue.pop(0)
                return _result(payload)
            return _result(make_card(wid, quote=self.card_quote))
        if op == "creator_distill_cluster":
            wids = [int(x) for x in re.findall(r'"work_id":\s*(\d+)', prompt)]
            payload = self.cluster_queue.pop(0) if self.cluster_queue else make_cluster(wids)
            if callable(payload):
                payload = payload(wids)
            return _result(payload)
        if op == "creator_distill_pillar":
            pid = re.search(r"【栏目】([^\s·]+)", prompt).group(1)
            if pid in self.invalid_pillar_ids:
                return SimpleNamespace(
                    data={"__raw_text": "not a json object"},
                    used_model_key="fake-model",
                    usage={"total_tokens": 10},
                )
            wids = [int(x) for x in re.findall(r'"work_id":\s*(\d+)', prompt)]
            payload = self.pillar_queue.pop(0) if self.pillar_queue else make_pillar(pid, wids)
            if callable(payload):
                payload = payload(pid, wids)
            return _result(payload)
        if op == "creator_distill_global":
            wids = [int(x) for x in re.findall(r'"work_id":\s*(\d+)', prompt)]
            payload = self.global_queue.pop(0) if self.global_queue else make_playbook(wids[0])
            if callable(payload):
                payload = payload(wids)
            return _result(payload)
        if op == "creator_distill_repair":
            if self.repair_queue:
                payload = self.repair_queue.pop(0)
                if callable(payload):
                    payload = payload(prompt)
                return _result(payload)
            wids = [int(x) for x in re.findall(r'"work_id":\s*(\d+)', prompt)]
            return _result(make_playbook(wids[0]))
        raise AssertionError(f"unexpected operation {op}")

    def count(self, op):
        return sum(1 for o, _ in self.calls if o == op)


@pytest.fixture()
def router(monkeypatch):
    r = FakeRouter()
    monkeypatch.setattr(ads, "ModelAccessService", lambda: r)
    return r


def _next_job(db):
    db.expire_all()
    return db.scalar(
        select(JobQueue)
        .where(JobQueue.job_type == ads.JOB_TYPE, JobQueue.status == "queued")
        .order_by(JobQueue.id.asc())
    )


def _drain(db):
    """逐个消费 creator_distill_article 队列任务（模拟 worker）。"""
    seen = 0
    while True:
        job = _next_job(db)
        if job is None:
            break
        job_id = job.id
        job.status = "running"
        db.commit()
        try:
            outcome = asyncio.run(ads.handle_job(db, job.payload, job=job))
            assert outcome is not None
        except NonRetryableJobError as exc:
            job = db.get(JobQueue, job_id)
            job.status = "error"
            job.error = str(exc)
            db.commit()
            continue
        job = db.get(JobQueue, job_id)
        job.status = "done"
        db.commit()
        seen += 1
        assert seen < 200, "队列没有收敛"
    return seen


# ------------------------------------------------------------------ 完整链路


def test_full_chain_done_and_sections(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    w2 = _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    assert run.stage == "finalize"
    assert run.finished_at is not None
    assert run.contract_version == "article-playbook-v1"
    assert run.report is not None
    for key, _label, _critical in ARTICLE_GLOBAL_SECTION_SPEC:
        assert key in run.report
    assert run.report["stats"]
    assert run.report["pillars"]
    assert len(run.report["pillars"]) == 2
    assert run.validation["repair_used"] is False
    hard = [i for i in run.validation["issues"] if i.get("level") == "hard"]
    assert hard == []
    # 引语区间自动回填（卡片）
    row = session.scalar(select(CreatorArticleCard).where(CreatorArticleCard.content_id == w1.id))
    assert row is not None and row.status == "done"
    assert row.contract_version == "article-card-v1"
    assert row.card["opening_hook"]["char_start"] == 0
    assert row.card["opening_hook"]["char_end"] == 3
    row2 = session.scalar(select(CreatorArticleCard).where(CreatorArticleCard.content_id == w2.id))
    assert row2 is not None and row2.status == "done"
    # 调用次数：3 卡片 + cluster + 2 pillar + global
    assert router.count("creator_distill_card") == 3
    assert router.count("creator_distill_cluster") == 1
    assert router.count("creator_distill_pillar") == 2
    assert router.count("creator_distill_global") == 1
    assert router.count("creator_distill_repair") == 0
    # 超时预算：卡片走卡片超时，跨篇归纳走更长的综合超时（带推理模型 300 秒不够）
    timeouts = dict(router.timeouts)
    assert timeouts["creator_distill_card"] == cd.DISTILL_CARD_TIMEOUT_SECONDS
    assert timeouts["creator_distill_cluster"] == cd.DISTILL_SYNTH_TIMEOUT_SECONDS
    assert timeouts["creator_distill_pillar"] == cd.DISTILL_SYNTH_TIMEOUT_SECONDS
    assert timeouts["creator_distill_global"] == cd.DISTILL_SYNTH_TIMEOUT_SECONDS
    assert run.usage["creator_distill_card"]["calls"] == 3
    assert run.model == "fake-model"
    # 对外进度不暴露 synthesis 中间产物
    summary = cd.run_summary(run)
    assert "synthesis" not in summary["progress"]
    detail = cd.run_detail(run)
    assert "synthesis" not in detail["progress"]
    assert detail["report"] is not None
    # 首次运行 diff 为空
    assert detail["diff"] in (None, {})


def test_card_quote_repair_after_hard_issue(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()
    router.card_queue[w1.id] = [make_card(w1.id, quote="正文里没有的句子")]
    # 第二次（修复轮）返回合法卡片（队列空了用默认 make_card）

    run = _start_run(session, options={"max_works": 5})
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    assert router.count("creator_distill_card") == 4
    repair_prompts = [
        p
        for op, p in router.calls
        if op == "creator_distill_card" and "校验问题清单" in p
    ]
    assert len(repair_prompts) == 1
    repair_prompt = repair_prompts[0]
    assert "quote_not_verbatim" in repair_prompt
    row = session.scalar(select(CreatorArticleCard).where(CreatorArticleCard.content_id == w1.id))
    assert row.status == "done"
    assert row.card["opening_hook"]["quote"] == "大家好"
    assert row.card["opening_hook"]["char_start"] == 0


def test_single_work_failure_is_isolated(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    w2 = _seed_article(session, acc, ext="w2", title="文章二")
    w3 = _seed_article(session, acc, ext="w3", title="文章三")
    w4 = _seed_article(session, acc, ext="w4", title="文章四")
    session.commit()
    router.raise_for_work.add(w2.id)

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    works = {w["content_id"]: w for w in run.corpus["works"]}
    assert works[w1.id]["status"] == "ready"
    assert works[w1.id]["card_status"] == "done"
    assert works[w2.id]["status"] == "failed"
    assert works[w2.id]["card_status"] == "failed"
    assert "模型调用失败" in works[w2.id]["error"]
    assert works[w3.id]["card_status"] == "done"
    assert works[w4.id]["card_status"] == "done"
    row2 = session.scalar(select(CreatorArticleCard).where(CreatorArticleCard.content_id == w2.id))
    assert row2.status == "error"
    assert "模型调用失败" in row2.error
    # 三篇成功卡片（达到下限 3）→ 所有归纳仍跑完
    assert run.progress["cards_failed"] == 1
    assert router.count("creator_distill_card") == 4
    assert run.report is not None


def test_all_cards_failed_marks_insufficient_corpus(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    session.commit()
    router.raise_for_work.add(w1.id)

    run = _start_run(session, options={"max_works": 5})
    _drain(session)
    session.refresh(run)

    assert run.status == "error"
    assert "insufficient_corpus" in run.error
    assert router.count("creator_distill_cluster") == 0


def test_cancel_midway_stops_before_next_work(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    w2 = _seed_article(session, acc, ext="w2", title="文章二")
    session.commit()

    run = _start_run(session)
    # 只执行第一个 card 任务
    job = _next_job(session)
    assert job.payload["phase"] == "card" and job.payload["cursor"] == "0"
    job.status = "running"
    session.commit()
    asyncio.run(ads.handle_job(session, job.payload, job=job))
    job = session.get(JobQueue, job.id)
    job.status = "done"
    session.commit()

    cd.cancel_run(session, run)
    _drain(session)
    session.refresh(run)
    assert run.status == "cancelled"
    assert run.report is None
    assert router.count("creator_distill_card") == 1
    assert router.count("creator_distill_cluster") == 0
    # 第二篇（按抽样顺序）尚未处理，不能留下卡片行
    second_cid = run.corpus["works"][1]["content_id"]
    row_second = session.scalar(
        select(CreatorArticleCard).where(CreatorArticleCard.content_id == second_cid)
    )
    assert row_second is None


def test_replay_uses_cached_cards_and_diff(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    w2 = _seed_article(session, acc, ext="w2", title="文章二")
    w3 = _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()

    run1 = _start_run(session)
    _drain(session)
    session.refresh(run1)
    assert run1.status == "done", run1.error
    assert router.count("creator_distill_card") == 3

    # 新增第四篇后再次蒸馏
    w4 = _seed_article(session, acc, ext="w4", title="文章四")
    session.commit()
    calls_before = router.count("creator_distill_card")
    run2 = _start_run(session)
    assert run2.parent_run_id == run1.id
    assert run2.prior_snapshot is not None
    _drain(session)
    session.refresh(run2)

    assert run2.status == "done", run2.error
    # 只给新文章调了卡片模型
    assert router.count("creator_distill_card") == calls_before + 1
    works = {w["content_id"]: w for w in run2.corpus["works"]}
    assert works[w1.id]["card_cached"] is True
    assert works[w2.id]["card_cached"] is True
    assert works[w3.id]["card_cached"] is True
    assert works[w4.id]["card_cached"] is False
    diff = run2.validation["diff"]
    assert diff["added_works"] == [w4.id]
    assert diff["removed_works"] == []
    assert "added_pillars" in diff
    assert "stat_changes" in diff


def test_global_hard_issue_repair_path(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()
    router.global_queue = [lambda wids: make_playbook(wids[0], broken=True)]
    router.repair_queue = [lambda prompt: make_playbook(w1.id)]

    run = _start_run(session, options={"max_works": 5})
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    assert router.count("creator_distill_repair") == 1
    assert run.validation["repair_used"] is True
    repair_prompt = [p for op, p in router.calls if op == "creator_distill_repair"][0]
    assert "问题清单" in repair_prompt
    assert "column_matrix" in repair_prompt


def test_repair_still_invalid_marks_synthesis_invalid(session, router):
    acc = _seed_account(session)
    w1 = _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()
    router.global_queue = [lambda wids: make_playbook(wids[0], broken=True)]
    router.repair_queue = [lambda prompt: make_playbook(w1.id, broken=True)]

    run = _start_run(session, options={"max_works": 5})
    _drain(session)
    session.refresh(run)

    assert run.status == "error"
    assert "synthesis_invalid" in run.error
    assert run.report is None
    assert router.count("creator_distill_repair") == 1


def test_two_usable_cards_marks_insufficient_corpus(session, router):
    acc = _seed_account(session)
    _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    session.commit()

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "error"
    assert "insufficient_corpus" in run.error
    assert run.report is None
    assert router.count("creator_distill_card") == 2
    assert router.count("creator_distill_cluster") == 0


def _retryable_error() -> ModelCallError:
    return ModelCallError(
        "瞬时网络错误",
        attempt_group_id="g1",
        primary_model_id=1,
        primary_model_key="fake-model",
        fallback_model_id=None,
        fallback_model_key="",
        primary_error_class="timeout",
        primary_error_message="timeout",
        fallback_error_class="",
        fallback_error_message="",
    )


def test_retryable_model_call_error_is_not_swallowed(session, router):
    acc = _seed_account(session)
    _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()

    run = _start_run(session)
    first_cid = run.corpus["works"][0]["content_id"]
    router.model_call_errors[first_cid] = _retryable_error()
    job = _next_job(session)
    assert job.payload["phase"] == "card"
    job.status = "running"
    session.commit()

    with pytest.raises(ModelCallError):
        asyncio.run(ads.handle_job(session, job.payload, job=job))
    session.rollback()
    session.expire_all()

    fresh = session.get(CreatorDistillRun, run.id)
    assert fresh.status == "running"
    works = {w["content_id"]: w for w in fresh.corpus["works"]}
    assert works[first_cid].get("card_status") != "failed"
    assert session.scalar(
        select(CreatorArticleCard).where(CreatorArticleCard.content_id == first_cid)
    ) is None


def test_invalid_pillar_not_washed_by_repair_fallback(session, router):
    acc = _seed_account(session)
    _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()
    router.invalid_pillar_ids.add("p1")

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "error", run.error
    assert "synthesis_invalid" in run.error
    assert run.report is None
    assert router.count("creator_distill_repair") == 1


def test_repair_replaces_invalid_pillar_placeholder(session, router):
    acc = _seed_account(session)
    _seed_article(session, acc, ext="w1", title="文章一")
    _seed_article(session, acc, ext="w2", title="文章二")
    _seed_article(session, acc, ext="w3", title="文章三")
    session.commit()
    router.invalid_pillar_ids.add("p1")

    def _repair(prompt):
        wids = [int(x) for x in re.findall(r'"work_id":\s*(\d+)', prompt)]
        playbook = make_playbook(wids[0])
        playbook["pillars"] = [
            make_pillar("p1", [wids[0]]),
            make_pillar("p2", [wids[-1]]),
        ]
        return playbook

    router.repair_queue = [_repair]
    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    assert router.count("creator_distill_repair") == 1
    assert run.validation["repair_used"] is True


def test_finalize_and_fail_run_do_not_overwrite_cancelled_run(session):
    run = CreatorDistillRun(
        platform="wechat_mp",
        author_id="W9",
        author_name="公众号乙",
        track="article",
        status="running",
        stage="global",
        corpus={"works": [{"content_id": 1, "title": "文章"}], "counts": {}},
        options={},
    )
    session.add(run)
    session.commit()
    cd.cancel_run(session, run)
    playbook = {"overview": {"positioning": "定位", "evidence": []}, "pillars": []}
    ads._finalize(session, run, playbook=playbook, stats=[], issues=[], repair_used=False)
    session.commit()
    session.refresh(run)
    assert run.status == "cancelled"
    assert run.report is None

    ads._fail_run(session, run, "不应覆盖取消状态", "boom")
    session.commit()
    session.refresh(run)
    assert run.status == "cancelled"
    assert run.error == ""


def test_model_config_error_marks_run_error_without_retry(session, router):
    acc = _seed_account(session)
    _seed_article(session, acc, ext="w1", title="文章一")
    session.commit()
    router.config_error = True

    run = _start_run(session, options={"max_works": 5})
    _drain(session)
    session.refresh(run)

    assert run.status == "error"
    assert "model_not_configured" in run.error
    jobs = list(
        session.scalars(
            select(JobQueue).where(JobQueue.job_type == ads.JOB_TYPE).order_by(JobQueue.id.asc())
        ).all()
    )
    assert jobs and jobs[0].status == "error"
