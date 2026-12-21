"""视频轨端到端 handlers 单测：假模型跑完整阶段链、卡片修复、失败隔离、取消、replay、修复路径。"""

import asyncio
import json
import re
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from conftest import seed_usable_models

from app.core.queue import NonRetryableJobError
from app.core.video_distill_contract import (
    PERSPECTIVES,
    VIDEO_GLOBAL_SECTION_SPEC,
    VIDEO_PILLAR_SECTION_SPEC,
)
from app.models import (
    ContentItem,
    CreatorDistillRun,
    CreatorVideoCard,
    JobQueue,
    MediaAsset,
    ModelAssignment,
    PlatformAccount,
    Transcript,
    VideoCraftAnalysis,
)
from app.services import creator_distill_service as cd
from app.services import video_distill_service as vds
from app.services.model_access_service import ModelConfigError

TEXT = "大家好，今天分享三个剪辑技巧。第一，先做钩子。第二，控制节奏。第三，留好结尾。"


# ------------------------------------------------------------------ 种子数据


def _seed_account(db, platform="douyin"):
    acc = PlatformAccount(platform=platform, display_name="账号")
    db.add(acc)
    db.flush()
    return acc


def _measurements():
    return {
        "duration_sec": 30.0,
        "fps": 25.0,
        "width": 1080,
        "height": 1920,
        "has_audio": True,
        "shot_source": "scenedetect",
        "shots": [
            {"shot_id": "s1", "start": 0.0, "end": 10.0, "duration": 10.0},
            {"shot_id": "s2", "start": 10.0, "end": 30.0, "duration": 20.0},
        ],
        "shot_stats": {
            "shot_count": 2,
            "avg_shot_length_sec": 15.0,
            "cuts_per_minute": 2.0,
            "opening_3s_shot_count": 1,
        },
        "loudness": {"loud_peaks": [], "silent_ranges": []},
        "motion": {"motion_peaks": []},
        "beat": {"available": False, "reason": "librosa 未安装"},
        "speech": {},
        "errors": [],
    }


def _craft():
    return {
        "contract_version": "craft-v1",
        "shots": [
            {
                "shot_id": "s1",
                "shot_size": "中景",
                "camera_angle": "平视",
                "camera_move": "固定",
                "subject": "主播",
                "scene": "室内",
                "composition": "居中",
                "lighting": "自然光",
                "on_screen_text": "",
                "is_talking_head": True,
                "notes": "",
            },
            {
                "shot_id": "s2",
                "shot_size": "特写",
                "camera_angle": "仰拍",
                "camera_move": "推",
                "subject": "手部",
                "scene": "桌面",
                "composition": "三分",
                "lighting": "补光",
                "on_screen_text": "",
                "is_talking_head": False,
                "notes": "",
            },
        ],
        "transitions": [
            {"from_shot_id": "s1", "to_shot_id": "s2", "time": 10.0, "type": "硬切", "note": ""}
        ],
        "editing": {
            "techniques": [{"type": "跳切", "shot_ids": ["s1"], "time": 5.0, "evidence": "节拍点"}],
            "notes": "",
        },
        "sound": {
            "model_hears_audio": True,
            "music": {"present": True, "mood": "轻快", "start": 0.0, "end": 30.0, "ducking": True, "evidence": ""},
            "sfx": [{"type": "whoosh", "time": 10.0, "role": "转场"}],
            "voice": {"present": True, "tone": "热情", "pauses": "", "emphasis": ""},
            "notes": "",
        },
        "subtitles": {
            "present": True,
            "style": "白字黑边",
            "position": "底部",
            "keyword_highlight": True,
            "word_by_word": False,
            "notes": "",
        },
        "packaging": {"title_card": "开场标题", "cover_text": "", "stickers": "", "effects": "", "intro_outro": "", "watermark": "", "aspect_ratio": "9:16", "filter": "", "notes": ""},
        "highlights": [
            {"role": "钩子", "start": 0.0, "end": 5.0, "quote": "大家好", "why": "开场"}
        ],
        "confidence": 0.8,
        "uncertainties": [],
    }


def _seed_video(
    db,
    acc,
    *,
    ext,
    author_id="A1",
    author_name="博主甲",
    title=None,
    text=TEXT,
    video_file="v.mp4",
    duration=30.0,
    craft_status="done",
):
    item = ContentItem(
        account_id=acc.id,
        platform="douyin",
        external_id=ext,
        content_type="video",
        title=title or f"视频{ext}",
        author_id=author_id,
        author_name=author_name,
        published_at=datetime(2026, 1, 2, 8, 0, 0),
        duration_sec=int(duration),
    )
    db.add(item)
    db.flush()
    asset = MediaAsset(
        content_id=item.id,
        download_status="done",
        transcribe_status="done",
        video_file=video_file,
    )
    db.add(asset)
    db.flush()
    db.add(Transcript(asset_id=asset.id, full_text=text, model="whisper"))
    db.flush()
    craft_row = VideoCraftAnalysis(
        asset_id=asset.id,
        content_id=item.id,
        contract_version="craft-v1",
        source_hash=f"hash-{ext}",
        measurements=_measurements(),
        craft=_craft() if craft_status == "done" else {},
        shot_count=2,
        duration_sec=duration,
        status=craft_status,
        error="" if craft_status == "done" else "工艺拆解失败",
    )
    db.add(craft_row)
    db.flush()
    return item


def _start_run(db, *, author_id="A1", author_name="博主甲", options=None):
    if db.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis")) is None:
        seed_usable_models(db, work_types=("video_understanding", "text_analysis"))
    return cd.start_run(
        db,
        platform="douyin",
        author_id=author_id,
        author_name=author_name,
        track="video",
        options=options or {"max_works": 15},
    )


# ------------------------------------------------------------------ 假模型输出


def _ev(work_id, quote="大家好"):
    return {"work_id": work_id, "shot_ids": ["s1"], "times": [1.0], "quote": quote}


def make_card(work_id, *, quote="大家好"):
    return {
        "topic": "三个剪辑技巧",
        "content_type": "口播",
        "target_audience": "剪辑新手",
        "hook": {"type": "提问", "start_sec": 0, "end_sec": 5, "quote": quote, "why": "开场抛出问题"},
        "structure": [
            {"part": "开场", "start_sec": 0, "end_sec": 5, "role": "钩子", "summary": "抛出问题"}
        ],
        "key_points": ["先做钩子", "控制节奏"],
        "quotes": [{"text": quote, "start_sec": 0, "end_sec": 5, "why": "开场钩子"}],
        "cta": {"present": False, "text": "", "type": ""},
        "craft_digest": {
            "shot_style": "近景口播为主",
            "editing_style": "快节奏跳切",
            "sound_style": "轻快 BGM + 转场音",
            "packaging_style": "大字字幕",
            "signature_moves": ["开场大字"],
            "reusable_template": "痛点开场-三点展开",
            "boundary": "不适合长教程",
        },
        "reusable_template": {
            "name": "三点技巧模板",
            "when_to_use": "干货分享",
            "beats": ["钩子", "三点", "总结"],
            "shot_plan": "口播 + 特写",
            "sound_plan": "轻快 BGM",
        },
        "evidence": {"shot_ids": ["s1"], "times": [1.0], "quote_refs": [quote]},
        "confidence": 0.8,
        "not_covered": [],
        "uncertainties": [],
    }


def make_cluster(work_ids):
    wids = list(dict.fromkeys(int(w) for w in work_ids))
    if len(wids) >= 2:
        mid = max(1, len(wids) // 2)
        pillars = [
            {"id": "p1", "name": "栏目一", "work_ids": wids[:mid], "summary": "剪辑方法"},
            {"id": "p2", "name": "栏目二", "work_ids": wids[mid:], "summary": "其他话题"},
        ]
    else:
        pillars = [{"id": "p1", "name": "栏目一", "work_ids": wids, "summary": "剪辑方法"}]
    questions = [
        {"perspective": p, "question": f"{p}关心什么？"}
        for p in PERSPECTIVES
    ]
    return {"pillars": pillars, "questions": questions}


def make_pillar(pillar_id, work_ids, name=""):
    ev = _ev(work_ids[0])
    sections = {}
    for key, label, _critical in VIDEO_PILLAR_SECTION_SPEC:
        sections[key] = {
            "summary": f"{label}概述",
            "items": [
                {
                    "title": f"{label}标题",
                    "detail": f"{label}细节",
                    "when_to_use": "创作时",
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
        "when_to_use": ["做干货"],
        "answers": [
            {"perspective": p, "question": f"{p}关心什么？", "answer": "要点清晰", "evidence": [ev]}
            for p in PERSPECTIVES
        ],
        "insufficient_evidence": False,
    }


def make_playbook(work_id, *, broken=False):
    ev = _ev(work_id)
    gsections = {}
    for key, label, _critical in VIDEO_GLOBAL_SECTION_SPEC:
        bad = broken and key == "shot_language"
        gsections[key] = {
            "summary": "" if bad else f"{label}概述",
            "items": [],
            "evidence": [] if bad else [ev],
            "insufficient_evidence": False,
        }
    return {
        "overview": {
            "positioning": "剪辑教练",
            "audience": "剪辑新手",
            "promise": "学会三个技巧",
            "platform_fit": "抖音竖屏",
            "evidence": [ev],
            "insufficient_evidence": False,
        },
        "global_playbook": gsections,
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
        self.invalid_pillar_ids: set[str] = set()
        self.cluster_queue: list = []
        self.pillar_queue: list = []
        self.global_queue: list = []
        self.repair_queue: list = []
        self.config_error = False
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
                raise RuntimeError("该视频模型调用失败")
            queue = self.card_queue.get(wid)
            if queue:
                payload = queue.pop(0)
                return _result(payload)
            return _result(make_card(wid))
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
    monkeypatch.setattr(vds, "ModelAccessService", lambda: r)

    async def _analyze(db, asset, *, job_id=None):
        return db.scalar(
            select(VideoCraftAnalysis).where(VideoCraftAnalysis.asset_id == asset.id)
        )

    monkeypatch.setattr(vds.video_craft_service, "analyze_asset", _analyze)
    return r


def _next_job(db):
    db.expire_all()
    return db.scalar(
        select(JobQueue)
        .where(JobQueue.job_type == vds.JOB_TYPE, JobQueue.status == "queued")
        .order_by(JobQueue.id.asc())
    )


def _drain(db):
    seen = 0
    while True:
        job = _next_job(db)
        if job is None:
            break
        job_id = job.id
        job.status = "running"
        db.commit()
        try:
            outcome = asyncio.run(vds.handle_job(db, job.payload, job=job))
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
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    w2 = _seed_video(session, acc, ext="v2", title="视频二")
    w3 = _seed_video(session, acc, ext="v3", title="视频三")
    session.commit()

    run = _start_run(session)
    assert run.status == "queued" and run.stage == "craft"
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    assert run.stage == "finalize"
    assert run.finished_at is not None
    assert run.contract_version == "video-playbook-v1"
    assert run.report is not None
    for key, _label, _critical in VIDEO_GLOBAL_SECTION_SPEC:
        assert key in run.report["global_playbook"]
    assert run.report["pillars"]
    assert run.report["stats"]
    stat_ids = {s["id"] for s in run.report["stats"]}
    assert "video.work_count" in stat_ids
    assert run.validation["repair_used"] is False
    hard = [i for i in run.validation["issues"] if i.get("level") == "hard"]
    assert hard == []

    for w in (w1, w2, w3):
        row = session.scalar(select(CreatorVideoCard).where(CreatorVideoCard.content_id == w.id))
        assert row is not None and row.status == "done"
        assert row.contract_version == "video-card-v1"
        assert row.model == "fake-model"
        assert row.card["topic"] == "三个剪辑技巧"

    # 3 卡片 + cluster + 2 pillar + global
    assert router.count("creator_distill_card") == 3
    assert router.count("creator_distill_cluster") == 1
    assert router.count("creator_distill_pillar") == 2
    assert router.count("creator_distill_global") == 1
    assert router.count("creator_distill_repair") == 0
    # 超时预算：卡片走卡片超时，跨作品归纳走更长的综合超时（带推理模型 300 秒不够）
    timeouts = dict(router.timeouts)
    assert timeouts["creator_distill_card"] == cd.DISTILL_CARD_TIMEOUT_SECONDS
    assert timeouts["creator_distill_cluster"] == cd.DISTILL_SYNTH_TIMEOUT_SECONDS
    assert timeouts["creator_distill_pillar"] == cd.DISTILL_SYNTH_TIMEOUT_SECONDS
    assert timeouts["creator_distill_global"] == cd.DISTILL_SYNTH_TIMEOUT_SECONDS
    assert run.usage["creator_distill_card"]["calls"] == 3
    assert run.model == "fake-model"

    # 对外进度不暴露 synthesis 中间产物
    assert "synthesis" not in cd.run_summary(run)["progress"]
    assert "synthesis" not in cd.run_detail(run)["progress"]
    assert cd.run_detail(run)["report"] is not None


def test_card_quote_repair_after_hard_issue(session, router):
    acc = _seed_account(session)
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    w2 = _seed_video(session, acc, ext="v2", title="视频二")
    w3 = _seed_video(session, acc, ext="v3", title="视频三")
    session.commit()
    router.card_queue[w1.id] = [make_card(w1.id, quote="转录里没有的句子")]

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    assert router.count("creator_distill_card") == 4
    repair_prompts = [
        p for op, p in router.calls if op == "creator_distill_card" and "校验问题清单" in p
    ]
    assert len(repair_prompts) == 1
    assert "quote_not_verbatim" in repair_prompts[0]
    row = session.scalar(select(CreatorVideoCard).where(CreatorVideoCard.content_id == w1.id))
    assert row.status == "done"
    assert row.card["hook"]["quote"] == "大家好"


def test_single_work_failure_is_isolated(session, router):
    acc = _seed_account(session)
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    w2 = _seed_video(session, acc, ext="v2", title="视频二")
    w3 = _seed_video(session, acc, ext="v3", title="视频三")
    w4 = _seed_video(session, acc, ext="v4", title="视频四")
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
    row2 = session.scalar(select(CreatorVideoCard).where(CreatorVideoCard.content_id == w2.id))
    assert row2 is not None and row2.status == "error"
    assert "模型调用失败" in row2.error
    assert run.progress["cards_failed"] == 1
    assert router.count("creator_distill_card") == 4
    assert run.report is not None


def test_craft_failure_is_isolated(session, router):
    """工艺拆解本身失败（status=error）也要隔离，不记录卡片行，继续后续作品。"""
    acc = _seed_account(session)
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    w2 = _seed_video(session, acc, ext="v2", title="视频二", craft_status="error")
    w3 = _seed_video(session, acc, ext="v3", title="视频三")
    w4 = _seed_video(session, acc, ext="v4", title="视频四")
    session.commit()

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    works = {w["content_id"]: w for w in run.corpus["works"]}
    assert works[w2.id]["status"] == "failed"
    assert "工艺拆解失败" in works[w2.id]["error"]
    row2 = session.scalar(select(CreatorVideoCard).where(CreatorVideoCard.content_id == w2.id))
    assert row2 is None
    assert router.count("creator_distill_card") == 3
    assert run.report is not None


def test_all_cards_failed_marks_insufficient_corpus(session, router):
    acc = _seed_account(session)
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    w2 = _seed_video(session, acc, ext="v2", title="视频二")
    w3 = _seed_video(session, acc, ext="v3", title="视频三")
    session.commit()
    router.raise_for_work.update({w1.id, w2.id, w3.id})

    run = _start_run(session, options={"max_works": 5})
    _drain(session)
    session.refresh(run)

    assert run.status == "error"
    assert "insufficient_corpus" in run.error
    assert router.count("creator_distill_cluster") == 0


def test_cancel_midway_stops_before_next_work(session, router):
    acc = _seed_account(session)
    _seed_video(session, acc, ext="v1", title="视频一")
    _seed_video(session, acc, ext="v2", title="视频二")
    _seed_video(session, acc, ext="v3", title="视频三")
    session.commit()

    run = _start_run(session)
    job = _next_job(session)
    assert job.payload["phase"] == "craft" and job.payload["cursor"] == "0"
    job.status = "running"
    session.commit()
    asyncio.run(vds.handle_job(session, job.payload, job=job))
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
    second_cid = run.corpus["works"][1]["content_id"]
    row_second = session.scalar(
        select(CreatorVideoCard).where(CreatorVideoCard.content_id == second_cid)
    )
    assert row_second is None


def test_replay_uses_cached_cards_and_diff(session, router):
    acc = _seed_account(session)
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    w2 = _seed_video(session, acc, ext="v2", title="视频二")
    w3 = _seed_video(session, acc, ext="v3", title="视频三")
    session.commit()

    run1 = _start_run(session)
    _drain(session)
    session.refresh(run1)
    assert run1.status == "done", run1.error
    assert router.count("creator_distill_card") == 3

    w4 = _seed_video(session, acc, ext="v4", title="视频四")
    session.commit()
    calls_before = router.count("creator_distill_card")
    run2 = _start_run(session)
    assert run2.parent_run_id == run1.id
    assert run2.prior_snapshot is not None
    _drain(session)
    session.refresh(run2)

    assert run2.status == "done", run2.error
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
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    _seed_video(session, acc, ext="v2", title="视频二")
    _seed_video(session, acc, ext="v3", title="视频三")
    session.commit()
    router.global_queue = [lambda wids: make_playbook(w1.id, broken=True)]
    router.repair_queue = [lambda prompt: make_playbook(w1.id)]

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "done", run.error
    assert router.count("creator_distill_repair") == 1
    assert run.validation["repair_used"] is True
    repair_prompt = [p for op, p in router.calls if op == "creator_distill_repair"][0]
    assert "问题清单" in repair_prompt
    assert "shot_language" in repair_prompt


def test_repair_still_invalid_marks_synthesis_invalid(session, router):
    acc = _seed_account(session)
    w1 = _seed_video(session, acc, ext="v1", title="视频一")
    _seed_video(session, acc, ext="v2", title="视频二")
    _seed_video(session, acc, ext="v3", title="视频三")
    session.commit()
    router.global_queue = [lambda wids: make_playbook(w1.id, broken=True)]
    router.repair_queue = [lambda prompt: make_playbook(w1.id, broken=True)]

    run = _start_run(session)
    _drain(session)
    session.refresh(run)

    assert run.status == "error"
    assert "synthesis_invalid" in run.error
    assert run.report is None
    assert router.count("creator_distill_repair") == 1


def test_invalid_pillar_not_washed_by_repair_fallback(session, router):
    acc = _seed_account(session)
    _seed_video(session, acc, ext="v1", title="视频一")
    _seed_video(session, acc, ext="v2", title="视频二")
    _seed_video(session, acc, ext="v3", title="视频三")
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
    _seed_video(session, acc, ext="v1", title="视频一")
    _seed_video(session, acc, ext="v2", title="视频二")
    _seed_video(session, acc, ext="v3", title="视频三")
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
        platform="douyin",
        author_id="A9",
        author_name="博主乙",
        track="video",
        status="running",
        stage="global",
        corpus={"works": [{"content_id": 1, "title": "视频"}], "counts": {}},
        options={},
    )
    session.add(run)
    session.commit()
    cd.cancel_run(session, run)
    vds._finalize(
        session,
        run,
        playbook={"overview": {}, "pillars": []},
        stats=[],
        issues=[],
        repair_used=False,
    )
    session.commit()
    session.refresh(run)
    assert run.status == "cancelled"
    assert run.report is None

    vds._fail_run(session, run, "不应覆盖取消状态", "boom")
    session.commit()
    session.refresh(run)
    assert run.status == "cancelled"
    assert run.error == ""


def test_model_config_error_marks_run_error_without_retry(session, router):
    acc = _seed_account(session)
    _seed_video(session, acc, ext="v1", title="视频一")
    session.commit()
    router.config_error = True

    run = _start_run(session, options={"max_works": 5})
    _drain(session)
    session.refresh(run)

    assert run.status == "error"
    assert "model_not_configured" in run.error
    jobs = list(
        session.scalars(
            select(JobQueue).where(JobQueue.job_type == vds.JOB_TYPE).order_by(JobQueue.id.asc())
        ).all()
    )
    assert jobs and jobs[0].status == "error"
