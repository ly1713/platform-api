"""视频轨：语料盘点 + 工艺拆解/卡片/跨作品归纳/全局方法论/修复/交付 handlers。

视频轨（extremely complex）：逐视频确定性测量 + 九层视听工艺拆解（V2 craft，见
``video_craft_service``）→ 逐视频结构化卡片（V3 card）→ 跨作品归纳（V4 cluster →
pillar → global → repair）→ 交付（V6 report/validation）。契约与校验在
``app/core/video_craft_contract.py`` 与 ``app/core/video_distill_contract.py``，
测量在 ``app/modules/video_craft_measure.py``。

阶段（均为队列任务 ``creator_distill_video``，``payload={run_id, phase, cursor}``）：

- ``craft``：逐作品（cursor=作品下标）工艺拆解（按 source_hash 缓存）→ 卡片 →
  校验/至多一次卡片修复 → upsert ``CreatorVideoCard``；单作品失败隔离；
- ``cluster``：跨作品栏目划分 + 多视角问题清单（``normalize_cluster``）；
- ``pillar``：逐栏目（cursor=栏目下标）方法论；
- ``global``：全局方法论 playbook；
- ``repair``：硬问题定向修复一次；
- ``finalize``：合并确定性统计、对比上次运行（diff）、写 report/validation。

阶段间中间产物存放在 ``run.progress["synthesis"]``（对外 API 序列化时剥掉），
每次修改都整体重新赋值 JSON 列。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import events
from app.core.distill_playbook import issues_for_prompt, unresolved_pillar_hard_issues
from app.core.evidence import as_list, hard, soft
from app.core.queue import enqueue
from app.core.video_distill_contract import (
    VIDEO_CARD_CONTRACT_VERSION,
    VIDEO_PILLAR_SECTION_SPEC,
    VIDEO_PLAYBOOK_CONTRACT_VERSION,
    build_card_prompt,
    build_cluster_prompt,
    build_global_prompt,
    build_pillar_prompt,
    build_repair_prompt,
    normalize_cluster,
    normalize_video_pillar,
    validate_video_card,
    validate_video_playbook,
)
from app.domain.jobs import JobOutcome
from app.models import (
    ContentItem,
    CreatorDistillRun,
    CreatorVideoCard,
    MediaAsset,
    Transcript,
    VideoCraftAnalysis,
    VideoUnderstanding,
)
from app.services.creator_distill_publication import record_publication
from app.modules.json_output import parse_json_object
from app.services import video_craft_service, video_distill_stats
from app.services.creator_distill_service import (
    DISTILL_CARD_TIMEOUT_SECONDS,
    DISTILL_JOB_PRIORITY,
    DISTILL_SYNTH_TIMEOUT_SECONDS,
    MIN_USABLE_WORKS,
    VIDEO_DEFAULT_MAX_WORKS,
    _author_filter,
    _compute_corpus_hash,
    _iso,
    _latest_first_key,
    _window_of,
    lock_run,
    lock_run_status,
    set_run_error,
    update_progress,
)
from app.services.model_access_service import (
    ModelAccessService,
    ModelCallError,
    ModelConfigError,
)
from app.services.queries import latest_snapshots

TRACK = "video"
JOB_TYPE = "creator_distill_video"
_ACTIVE_STATUSES = ("waiting", "queued", "running")
_TERMINAL_STATUSES = ("done", "error", "cancelled")


class WorkDistillError(Exception):
    """单条视频的工艺拆解/卡片失败（只影响这一条，不失败整个 run）。"""

    def __init__(self, message: str, issues: list[dict] | None = None):
        super().__init__(message)
        self.message = message
        self.issues = issues or []


def _is_settled_transcribe(asset: MediaAsset) -> bool:
    return (asset.transcribe_status or "") in ("done", "no_speech", "skipped")


def resolve_corpus(
    db: Session,
    *,
    platform: str,
    author_id: str,
    author_name: str = "",
    options: dict | None = None,
    author_key: str = "",
) -> dict:
    """盘点评视频轨语料：类型过滤 → 去重 → 就绪状态 → 抽样 → 指纹。

    - 默认抽样最新优先；``selection=top`` 按最新快照播放降序；``mixed`` 一半最新一半爆款。
    - 缺视频（无素材或未下载完成）默认排除；勾选 ``auto_download_missing`` 时只纳入
      已有 ``MediaAsset`` 行、可入队 ``download`` 的作品（无素材行的仍排除并标原因）。
    - 缺转录的已下载作品标 ``need_transcribe``（start 时按 ``auto_transcribe`` 入队转录）。
    """
    opts = options or {}
    selection = str(opts.get("selection") or "recent")
    max_works = int(opts.get("max_works") or VIDEO_DEFAULT_MAX_WORKS)
    auto_download_missing = bool(opts.get("auto_download_missing", False))
    raw_author_id = (author_id or "").strip()
    raw_author_name = (author_name or "").strip()
    if raw_author_id.startswith("name:"):
        raw_author_name = raw_author_name or raw_author_id[5:]
        raw_author_id = ""
    author = {"author_id": raw_author_id, "author_name": raw_author_name}
    key = author_key or author["author_id"] or f"name:{author['author_name']}"

    cond = _author_filter(platform, author)
    items = list(db.scalars(select(ContentItem).where(cond)).all())
    items.sort(key=_latest_first_key, reverse=True)
    author_name_resolved = next((c.author_name for c in items if c.author_name), author["author_name"])

    # 素材先按全部条目加载：去重时优先保留「有可用素材」的那条（同平台同
    # external_id 的重复内容可能来自不同账号，有的下载过、有的没有）。
    all_content_ids = [c.id for c in items]
    assets: dict[int, MediaAsset] = {}
    transcripts: dict[int, Transcript] = {}
    understanding_ids: set[int] = set()
    craft_ids: set[int] = set()
    if all_content_ids:
        asset_rows = db.scalars(
            select(MediaAsset)
            .where(MediaAsset.content_id.in_(all_content_ids), MediaAsset.deleted_at.is_(None))
            .order_by(MediaAsset.id.asc())
        ).all()
        for asset in asset_rows:
            assets.setdefault(asset.content_id, asset)
        asset_ids = [a.id for a in assets.values()]
        if asset_ids:
            for tr in db.scalars(select(Transcript).where(Transcript.asset_id.in_(asset_ids))).all():
                transcripts.setdefault(tr.asset_id, tr)
            understanding_ids = set(
                db.scalars(
                    select(VideoUnderstanding.asset_id).where(VideoUnderstanding.asset_id.in_(asset_ids))
                ).all()
            )
        craft_ids = set(
            db.scalars(
                select(VideoCraftAnalysis.content_id).where(
                    VideoCraftAnalysis.content_id.in_(all_content_ids),
                    VideoCraftAnalysis.status == "done",
                )
            ).all()
        )

    excluded: list[dict] = []
    candidates: list[ContentItem] = []
    seen: dict[tuple[str, str], int] = {}
    deduped = 0
    for item in items:
        ctype = (item.content_type or "video").strip().lower() or "video"
        if ctype == "article":
            excluded.append(
                {"content_id": item.id, "title": item.title or "", "reason": "文章内容请使用文章轨"}
            )
            continue
        if ctype == "image":
            excluded.append(
                {"content_id": item.id, "title": item.title or "", "reason": "图文/图片内容不纳入视频蒸馏"}
            )
            continue
        if ctype != "video":
            excluded.append(
                {"content_id": item.id, "title": item.title or "", "reason": f"不支持的内容类型：{ctype}"}
            )
            continue
        dkey = (item.platform, item.external_id or "")
        if dkey in seen:
            deduped += 1
            idx = seen[dkey]
            kept = candidates[idx]
            # 新条目有可用素材、已保留的没有 → 换成新条目（排序位置不变）
            if item.id in assets and kept.id not in assets:
                candidates[idx] = item
                excluded.append(
                    {"content_id": kept.id, "title": kept.title or "", "reason": "重复内容（同平台同 external_id）"}
                )
            else:
                excluded.append(
                    {"content_id": item.id, "title": item.title or "", "reason": "重复内容（同平台同 external_id）"}
                )
            continue
        seen[dkey] = len(candidates)
        candidates.append(item)

    pool: list[dict] = []
    status_counts = {"ready": 0, "need_transcribe": 0, "missing_media": 0}
    for item in candidates:
        asset = assets.get(item.id)
        has_transcript = False
        status = "missing_media"
        if asset is not None:
            has_video = asset.download_status == "done" and bool((asset.video_file or "").strip())
            transcript = transcripts.get(asset.id)
            has_transcript = bool(transcript is not None and (transcript.full_text or "").strip())
            if not has_video:
                status = "missing_media"
            elif has_transcript or _is_settled_transcribe(asset):
                status = "ready"
            else:
                status = "need_transcribe"
        status_counts[status] += 1
        pool.append(
            {
                "content_id": item.id,
                "asset_id": asset.id if asset is not None else None,
                "title": item.title or "",
                "published_at": _iso(item.published_at),
                "duration_sec": int(item.duration_sec or 0),
                "status": status,
                "has_transcript": has_transcript,
                "has_understanding": bool(asset is not None and asset.id in understanding_ids),
                "has_craft": item.id in craft_ids,
                "auto_category": item.auto_category or "",
                "chars": 0,
                "error": "",
            }
        )

    eligible: list[dict] = []
    for work in pool:
        if work["status"] in ("ready", "need_transcribe"):
            eligible.append(work)
        elif work["status"] == "missing_media":
            if auto_download_missing and work["asset_id"]:
                eligible.append(work)
            else:
                if work["asset_id"]:
                    reason = "缺视频（未勾选自动下载）"
                else:
                    reason = "缺视频且无素材记录，无法自动下载"
                excluded.append(
                    {"content_id": work["content_id"], "title": work["title"], "reason": reason}
                )

    def _rec_key(work: dict) -> tuple:
        return (work["published_at"] is not None, work["published_at"] or "", work["content_id"])

    recent = sorted(eligible, key=_rec_key, reverse=True)
    snaps = latest_snapshots(db, [w["content_id"] for w in eligible]) if eligible else {}

    def _top_key(work: dict) -> tuple:
        snap = snaps.get(work["content_id"])
        play = int(snap.play) if snap is not None and snap.play is not None else -1
        return (play, *_rec_key(work))

    top = sorted(eligible, key=_top_key, reverse=True)

    if selection == "top":
        ordered = top
    elif selection == "mixed":
        half = max(1, (max_works + 1) // 2)
        ordered = []
        seen_ids: set[int] = set()
        for work in recent[:half] + top + recent:
            if work["content_id"] in seen_ids:
                continue
            seen_ids.add(work["content_id"])
            ordered.append(work)
            if len(ordered) >= max_works:
                break
    else:
        ordered = recent
    works = ordered[:max_works]

    counts = {
        "total": len(items),
        "deduped": deduped,
        "excluded": len(excluded),
        "ready": status_counts["ready"],
        "need_transcribe": status_counts["need_transcribe"],
        "missing_media": status_counts["missing_media"],
        "eligible": len(eligible),
        "selected": len(works),
        "not_sampled": max(0, len(eligible) - len(works)),
    }
    return {
        "platform": platform,
        "author_id": key,
        "author_name": author_name_resolved,
        "works": works,
        "counts": counts,
        "excluded_reasons": excluded[:100],
        "window": _window_of(works),
        "corpus_hash": _compute_corpus_hash(TRACK, platform, key, works),
    }


# ------------------------------------------------------------------ 通用工具


def _card_source_hash(
    craft_source_hash: str, transcript_text: str, understanding_summary: str, title: str
) -> str:
    """视频卡片缓存指纹：卡片契约版本 + 工艺 source_hash + 转录/理解摘要/title hash。"""

    def _h(value: str) -> str:
        return hashlib.sha256((value or "").encode("utf-8")).hexdigest()

    raw = "|".join(
        [
            VIDEO_CARD_CONTRACT_VERSION,
            craft_source_hash or "",
            _h(transcript_text),
            _h(understanding_summary),
            title or "",
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _get_synth(run: CreatorDistillRun) -> dict:
    progress = run.progress if isinstance(run.progress, dict) else {}
    synth = progress.get("synthesis")
    return dict(synth) if isinstance(synth, dict) else {}


def _set_synth(run: CreatorDistillRun, synth: dict) -> None:
    update_progress(run, synthesis=synth)


def _is_cancelled(db: Session, run_id: int) -> bool:
    status = db.scalar(select(CreatorDistillRun.status).where(CreatorDistillRun.id == run_id))
    return status == "cancelled"


def _job_id(job: Any) -> int | None:
    jid = getattr(job, "id", None)
    try:
        return int(jid) if jid is not None else None
    except (TypeError, ValueError):
        return None


def _record_usage(run: CreatorDistillRun, operation: str, result: Any) -> None:
    usage = dict(run.usage or {})
    entry = dict(usage.get(operation) or {})
    entry["calls"] = int(entry.get("calls") or 0) + 1
    raw_usage = getattr(result, "usage", None)
    if isinstance(raw_usage, dict):
        for key, val in raw_usage.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                entry[key] = entry.get(key, 0) + val
    usage[operation] = entry
    run.usage = usage
    model = getattr(result, "used_model_key", "") or ""
    if model:
        run.model = str(model)[:128]


def _parse_result_json(result: Any) -> dict | None:
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        if "__raw_text" in data:
            return parse_json_object(str(data.get("__raw_text") or ""))
        return data
    if isinstance(data, str):
        return parse_json_object(data)
    return None


def _raw_text(result: Any) -> str:
    data = getattr(result, "data", None)
    if isinstance(data, dict) and "__raw_text" in data:
        return str(data.get("__raw_text") or "")
    if isinstance(data, str):
        return data
    try:
        return json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(data)


async def _request_model(
    db: Session,
    run: CreatorDistillRun,
    *,
    operation: str,
    prompt: str,
    asset_id: int | None = None,
    job_id: int | None = None,
    temperature: float = 0.2,
) -> Any:
    timeout = (
        DISTILL_CARD_TIMEOUT_SECONDS
        if operation == "creator_distill_card"
        else DISTILL_SYNTH_TIMEOUT_SECONDS
    )
    gateway = ModelAccessService()
    result = await gateway.call_with_fallback(
        db,
        work_type="text_analysis",
        operation=operation,
        request={
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "timeout": timeout,
        },
        parse_result=lambda text: {"__raw_text": text},
        asset_id=asset_id,
        job_id=job_id,
    )
    _record_usage(run, operation, result)
    return result


def _enqueue_phase(db: Session, run: CreatorDistillRun, phase: str, cursor: str = "") -> None:
    run.stage = phase
    if not run.started_at:
        run.started_at = datetime.utcnow()
    if run.status in ("waiting", "queued"):
        run.status = "queued"
    update_progress(run, stage=phase, message=f"已入队阶段：{phase}")
    enqueue(
        db,
        JOB_TYPE,
        {"run_id": run.id, "phase": phase, "cursor": str(cursor)},
        priority=DISTILL_JOB_PRIORITY,
        commit=False,
    )
    events.publish(
        "creator_distill_status",
        {"run_id": run.id, "track": TRACK, "status": run.status, "stage": phase},
        db=db,
    )


def _fail_run(db: Session, run: CreatorDistillRun, message: str, code: str) -> None:
    if lock_run_status(db, run.id) != "running":
        db.rollback()
        return
    set_run_error(run, message, code)
    update_progress(run, stage=run.stage or "", message=message[:300])
    events.publish(
        "creator_distill_status",
        {"run_id": run.id, "track": TRACK, "status": "error", "stage": run.stage or "", "code": code},
        db=db,
    )


# ------------------------------------------------------------------ 语料 / 材料加载


def _material(db: Session, work: dict) -> dict:
    content: ContentItem | None = None
    content_id = work.get("content_id")
    if content_id is not None:
        try:
            content = db.get(ContentItem, int(content_id))
        except (TypeError, ValueError):
            content = None
    asset: MediaAsset | None = None
    asset_id = work.get("asset_id")
    if asset_id is not None:
        try:
            asset = db.get(MediaAsset, int(asset_id))
        except (TypeError, ValueError):
            asset = None
    if asset is None and content is not None:
        asset = db.scalar(
            select(MediaAsset)
            .where(MediaAsset.content_id == content.id, MediaAsset.deleted_at.is_(None))
            .order_by(MediaAsset.id.asc())
        )
    text = ""
    understanding_summary = ""
    if asset is not None:
        tr = db.scalar(select(Transcript).where(Transcript.asset_id == asset.id))
        if tr is not None and isinstance(tr.full_text, str):
            text = tr.full_text
        und = db.scalar(select(VideoUnderstanding).where(VideoUnderstanding.asset_id == asset.id))
        if und is not None:
            understanding_summary = (und.summary or "").strip()
    title = work.get("title") or (content.title if content is not None else "") or ""
    published_at = ""
    if work.get("published_at"):
        published_at = str(work.get("published_at"))
    elif content is not None and content.published_at is not None:
        published_at = content.published_at.isoformat()
    return {
        "content": content,
        "asset": asset,
        "text": text,
        "understanding_summary": understanding_summary,
        "title": title,
        "published_at": published_at,
        "asset_id": asset.id if asset is not None else (asset_id if asset_id is not None else None),
    }


def _duration_of(measurements: dict, work: dict) -> float:
    try:
        dur = float((measurements or {}).get("duration_sec") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur > 0:
        return dur
    try:
        return float((work or {}).get("duration_sec") or 0)
    except (TypeError, ValueError):
        return 0.0


def _card_work_ctx(measurements: dict, transcript_text: str, duration: float) -> dict:
    shots = (measurements or {}).get("shots") if isinstance(measurements, dict) else None
    shot_ids = [
        str(s.get("shot_id")) for s in shots or [] if isinstance(s, dict) and s.get("shot_id")
    ]
    return {"duration_sec": duration, "transcript_text": transcript_text, "shot_ids": shot_ids}


def _craft_row_for(db: Session, content_id: int, asset_id: int | None) -> VideoCraftAnalysis | None:
    if asset_id is not None:
        try:
            row = db.scalar(
                select(VideoCraftAnalysis).where(VideoCraftAnalysis.asset_id == int(asset_id))
            )
        except (TypeError, ValueError):
            row = None
        if row is not None and row.status == "done" and isinstance(row.craft, dict) and row.craft:
            return row
    row = db.scalar(
        select(VideoCraftAnalysis)
        .where(VideoCraftAnalysis.content_id == int(content_id), VideoCraftAnalysis.status == "done")
        .order_by(VideoCraftAnalysis.id.desc())
    )
    if row is not None and isinstance(row.craft, dict) and row.craft:
        return row
    return None


def _load_context(db: Session, run: CreatorDistillRun) -> dict:
    """加载当前 run 已成功卡片/工艺拆解的上下文：卡片、转录、测量、工艺。"""
    works = [w for w in (run.corpus or {}).get("works") or [] if isinstance(w, dict)]
    content_ids: list[int] = []
    for w in works:
        cid = w.get("content_id")
        if cid is None:
            continue
        try:
            content_ids.append(int(cid))
        except (TypeError, ValueError):
            continue
    rows: dict[int, CreatorVideoCard] = {}
    if content_ids:
        for row in db.scalars(
            select(CreatorVideoCard).where(CreatorVideoCard.content_id.in_(content_ids))
        ).all():
            rows[row.content_id] = row

    cards: list[dict] = []
    texts: dict[int, str] = {}
    measurements: dict[int, dict] = {}
    crafts: dict[int, dict] = {}
    work_refs: list[dict] = []
    for w in works:
        if w.get("content_id") is None or w.get("status") == "failed":
            continue
        try:
            wid = int(w["content_id"])
        except (TypeError, ValueError):
            continue
        row = rows.get(wid)
        if row is None or row.status != "done" or not isinstance(row.card, dict) or not row.card:
            continue
        material = _material(db, w)
        craft_row = _craft_row_for(db, wid, material["asset_id"])
        if craft_row is None:
            continue
        texts[wid] = material["text"]
        card = dict(row.card)
        card["work_id"] = wid
        if material["title"]:
            card["title"] = material["title"]
        cards.append(card)
        measurements[wid] = (
            dict(craft_row.measurements) if isinstance(craft_row.measurements, dict) else {}
        )
        crafts[wid] = dict(craft_row.craft) if isinstance(craft_row.craft, dict) else {}
        ref = dict(w)
        if material["title"]:
            ref["title"] = material["title"]
        work_refs.append(ref)
    return {
        "works": works,
        "cards": cards,
        "texts": texts,
        "measurements": measurements,
        "crafts": crafts,
        "work_refs": work_refs,
    }


def _compute_stats(db: Session, ctx: dict) -> list[dict]:
    stats_cards: list[dict] = []
    for card in ctx["cards"]:
        try:
            wid = int(card["work_id"])
        except (KeyError, TypeError, ValueError):
            continue
        stats_cards.append(
            {
                "work_id": wid,
                "content_id": wid,
                "craft": ctx["crafts"].get(wid) or {},
                "measurements": ctx["measurements"].get(wid) or {},
            }
        )
    return video_distill_stats.collect_video_stats(db, ctx["work_refs"], stats_cards)


def _validation_ctx(ctx: dict, stats: list[dict], pillar_ids: list[str]) -> dict:
    works_ctx: dict[int, dict] = {}
    for wid, text in ctx["texts"].items():
        meas = ctx["measurements"].get(wid) or {}
        try:
            duration = float(meas.get("duration_sec") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        shots = meas.get("shots") if isinstance(meas.get("shots"), list) else []
        shot_ids = [
            str(s.get("shot_id")) for s in shots if isinstance(s, dict) and s.get("shot_id")
        ]
        works_ctx[wid] = {
            "duration_sec": duration,
            "transcript_text": text,
            "shot_ids": shot_ids,
        }
    return {
        "works": works_ctx,
        "stat_ids": [
            str(s.get("id")) for s in stats or [] if isinstance(s, dict) and s.get("id")
        ],
        "pillar_ids": [str(p) for p in pillar_ids if str(p)],
    }


def _stored_pillars(synth: dict) -> list[dict]:
    results = synth.get("pillar_results") or {}

    def _order(key: Any) -> int:
        try:
            return int(str(key))
        except (TypeError, ValueError):
            return 0

    out: list[dict] = []
    for key in sorted(results.keys(), key=_order):
        entry = results.get(key)
        if not isinstance(entry, dict):
            continue
        pillar = entry.get("pillar")
        if isinstance(pillar, dict):
            out.append(pillar)
    return out


def _pillar_stage_issues(synth: dict) -> list[dict]:
    results = synth.get("pillar_results") or {}
    out: list[dict] = []
    for entry in results.values():
        if isinstance(entry, dict) and isinstance(entry.get("issues"), list):
            out.extend(i for i in entry["issues"] if isinstance(i, dict))
    return out


def _empty_pillar(pillar_meta: dict, pillar_id: str) -> dict:
    sections = {
        key: {"summary": "", "items": [], "evidence": [], "insufficient_evidence": True}
        for key, _label, _critical in VIDEO_PILLAR_SECTION_SPEC
    }
    return {
        "pillar_id": pillar_id,
        "name": str(pillar_meta.get("name") or ""),
        "summary": str(pillar_meta.get("summary") or ""),
        "sections": sections,
        "when_to_use": [],
        "answers": [],
        "insufficient_evidence": True,
    }


# ------------------------------------------------------------------ 工艺拆解 + 卡片阶段


def _card_repair_prompt(original_prompt: str, raw_text: str, issues: list[dict]) -> str:
    return "\n\n".join(
        [
            original_prompt,
            "【上一轮输出（未通过校验）】\n" + (raw_text or "（空）"),
            "【校验问题清单（请逐条修正后重新输出完整 JSON，只输出 JSON 对象）】\n"
            + issues_for_prompt(issues),
            "只输出一个 JSON 对象。",
        ]
    )


async def _generate_card(
    db: Session,
    run: CreatorDistillRun,
    *,
    prompt: str,
    work_ctx: dict,
    asset_id: int | None,
    job_id: int | None,
) -> tuple[dict, Any, list[dict]]:
    result = await _request_model(
        db, run, operation="creator_distill_card", prompt=prompt, asset_id=asset_id, job_id=job_id,
    )
    parsed = _parse_result_json(result)
    if parsed is None:
        normalized: dict | None = None
        issues = [hard("invalid_json", "视频卡片模型未返回合法 JSON 对象", field="card")]
    else:
        normalized, issues = validate_video_card(parsed, work_ctx)
    hard_issues = [i for i in issues if i.get("level") == "hard"]
    if hard_issues:
        repair_prompt = _card_repair_prompt(prompt, _raw_text(result), hard_issues)
        result2 = await _request_model(
            db,
            run,
            operation="creator_distill_card",
            prompt=repair_prompt,
            asset_id=asset_id,
            job_id=job_id,
        )
        parsed2 = _parse_result_json(result2)
        if parsed2 is None:
            normalized = None
            issues = [hard("invalid_json", "修复轮模型仍未返回合法 JSON 对象", field="card")]
        else:
            normalized, issues = validate_video_card(parsed2, work_ctx)
        result = result2
        hard_issues = [i for i in issues if i.get("level") == "hard"]
    if normalized is None or hard_issues:
        message = "；".join(str(i.get("message") or "") for i in hard_issues[:3]) or "视频卡片校验失败"
        raise WorkDistillError(message, issues)
    return normalized, result, issues


def _save_card_row(
    db: Session,
    run: CreatorDistillRun,
    content_id: int,
    asset_id: int | None,
    source_hash: str,
    *,
    status: str,
    card: dict,
    error: str = "",
    result: Any = None,
) -> CreatorVideoCard:
    row = db.scalar(select(CreatorVideoCard).where(CreatorVideoCard.content_id == content_id))
    if row is None:
        row = CreatorVideoCard(content_id=content_id)
        db.add(row)
    row.asset_id = int(asset_id) if asset_id is not None else None
    row.platform = run.platform or ""
    row.author_id = run.author_id or ""
    row.source_hash = source_hash
    row.status = status
    row.error = (error or "")[:2000]
    row.card = card if isinstance(card, dict) else {}
    if result is not None:
        row.model = str(getattr(result, "used_model_key", "") or "")[:128]
        raw_usage = getattr(result, "usage", None)
        row.usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
    row.contract_version = VIDEO_CARD_CONTRACT_VERSION
    row.produced_by = "platform"
    db.flush()
    return row


def _set_work_card_state(
    run: CreatorDistillRun,
    idx: int,
    *,
    status: str,
    error: str = "",
    cached: bool = False,
) -> None:
    corpus = dict(run.corpus or {})
    works = [dict(w) for w in corpus.get("works") or [] if isinstance(w, dict)]
    if 0 <= idx < len(works):
        work = works[idx]
        work["card_status"] = status
        work["card_cached"] = bool(cached)
        work["error"] = error or ""
        work["status"] = "failed" if status == "failed" else "ready"
        works[idx] = work
    corpus["works"] = works
    run.corpus = corpus
    done = sum(1 for w in works if w.get("card_status") == "done")
    failed = sum(1 for w in works if w.get("card_status") == "failed")
    update_progress(
        run,
        stage="craft",
        works_total=len(works),
        cards_done=done,
        cards_failed=failed,
        message=f"视频拆解与卡片进度 {min(idx + 1, len(works))}/{len(works)}（成功 {done}，失败 {failed}）",
    )


def _after_works_done(db: Session, run: CreatorDistillRun) -> None:
    works = [w for w in (run.corpus or {}).get("works") or [] if isinstance(w, dict)]
    done = sum(1 for w in works if w.get("card_status") == "done")
    if done < MIN_USABLE_WORKS:
        _fail_run(
            db,
            run,
            f"成功产出的视频卡片仅 {done} 条，少于 {MIN_USABLE_WORKS} 条，无法进行跨作品归纳",
            "insufficient_corpus",
        )
        return
    _enqueue_phase(db, run, "cluster", "")


def _advance_after_work(db: Session, run: CreatorDistillRun, idx: int, total: int) -> None:
    next_idx = idx + 1
    if next_idx < total:
        run.stage = "craft"
        enqueue(
            db,
            JOB_TYPE,
            {"run_id": run.id, "phase": "craft", "cursor": str(next_idx)},
            priority=DISTILL_JOB_PRIORITY,
            commit=False,
        )
    else:
        _after_works_done(db, run)


def _isolate_failure(
    db: Session,
    run: CreatorDistillRun,
    idx: int,
    content_id_int: int,
    asset_id: int | None,
    source_hash: str,
    exc: Exception,
    result: Any,
) -> None:
    """单条视频失败隔离：卡片行记 error（有指纹时），语料工作标失败，继续后续作品。"""
    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    try:
        if source_hash:
            _save_card_row(
                db,
                run,
                content_id_int,
                asset_id,
                source_hash,
                status="error",
                card={},
                error=message,
                result=result,
            )
    except Exception:
        # 记录失败行本身出错也不能拖垮整次 run
        db.rollback()
    _set_work_card_state(run, idx, status="failed", error=message[:1000])


async def _run_work(db: Session, run: CreatorDistillRun, cursor: str, job: Any) -> None:
    """逐作品单元：工艺拆解（缓存命中复用）→ 视频卡片（缓存命中复用）→ 下一作品。"""
    works = [w for w in (run.corpus or {}).get("works") or [] if isinstance(w, dict)]
    try:
        idx = int(str(cursor or "0"))
    except ValueError:
        idx = 0
    if idx < 0:
        idx = 0
    if idx >= len(works):
        _after_works_done(db, run)
        return
    work = works[idx]
    if work.get("card_status") == "done" or work.get("status") == "failed":
        _advance_after_work(db, run, idx, len(works))
        return

    content_id = work.get("content_id")
    if content_id is None:
        _set_work_card_state(run, idx, status="failed", error="缺少 content_id")
        _advance_after_work(db, run, idx, len(works))
        return
    try:
        content_id_int = int(content_id)
    except (TypeError, ValueError):
        _set_work_card_state(run, idx, status="failed", error="content_id 不合法")
        _advance_after_work(db, run, idx, len(works))
        return

    job_id = _job_id(job)
    result = None
    source_hash = ""
    measurements: dict = {}
    asset_id = work.get("asset_id")
    try:
        material = _material(db, work)
        asset = material["asset"]
        asset_id = material["asset_id"]
        if asset is None:
            raise WorkDistillError("缺少素材记录（无法读取视频）")
        if not (asset.video_file or "").strip():
            raise WorkDistillError("素材没有视频文件")
        craft_row = await video_craft_service.analyze_asset(db, asset, job_id=job_id)
        if _is_cancelled(db, run.id):
            db.rollback()
            return
        if craft_row.status != "done" or not isinstance(craft_row.craft, dict) or not craft_row.craft:
            raise WorkDistillError(craft_row.error or "视频工艺拆解失败")
        measurements = dict(craft_row.measurements or {})
        craft = dict(craft_row.craft or {})
        transcript_text = material["text"]
        source_hash = _card_source_hash(
            craft_row.source_hash or "",
            transcript_text,
            material["understanding_summary"],
            material["title"],
        )
        row = db.scalar(
            select(CreatorVideoCard).where(CreatorVideoCard.content_id == content_id_int)
        )
        if (
            row is not None
            and row.status == "done"
            and row.source_hash == source_hash
            and isinstance(row.card, dict)
            and row.card
        ):
            # 缓存命中（同工艺拆解/转录/契约版本）：不调模型
            _set_work_card_state(run, idx, status="done", cached=True)
            _advance_after_work(db, run, idx, len(works))
            return

        duration = _duration_of(measurements, work)
        work_ctx = _card_work_ctx(measurements, transcript_text, duration)
        prompt = build_card_prompt(
            work_meta={
                "content_id": content_id_int,
                "title": material["title"],
                "platform": run.platform or "",
                "published_at": material["published_at"],
                "duration_sec": round(duration, 1),
            },
            craft=craft,
            transcript_text=transcript_text,
            measurements=measurements,
        )
        card, result, _issues = await _generate_card(
            db,
            run,
            prompt=prompt,
            work_ctx=work_ctx,
            asset_id=material["asset_id"],
            job_id=job_id,
        )
        if _is_cancelled(db, run.id):
            db.rollback()
            return
        _save_card_row(
            db,
            run,
            content_id_int,
            material["asset_id"],
            source_hash,
            status="done",
            card=card,
            result=result,
        )
        _set_work_card_state(run, idx, status="done", cached=False)
    except ModelConfigError:
        raise
    except ModelCallError as exc:
        if getattr(exc, "retryable", False):
            raise
        if _is_cancelled(db, run.id):
            db.rollback()
            return
        _isolate_failure(db, run, idx, content_id_int, asset_id, source_hash, exc, result)
    except Exception as exc:  # 单条失败隔离：只把这一条标失败，继续后续作品
        if _is_cancelled(db, run.id):
            db.rollback()
            return
        _isolate_failure(db, run, idx, content_id_int, asset_id, source_hash, exc, result)
    _advance_after_work(db, run, idx, len(works))


# ------------------------------------------------------------------ 跨作品归纳 / 方法论


async def _run_cluster(db: Session, run: CreatorDistillRun, job: Any) -> None:
    ctx = _load_context(db, run)
    cards = ctx["cards"]
    if len(cards) < MIN_USABLE_WORKS:
        _fail_run(
            db,
            run,
            f"成功产出的视频卡片仅 {len(cards)} 条，少于 {MIN_USABLE_WORKS} 条，无法进行跨作品归纳",
            "insufficient_corpus",
        )
        return
    prompt = build_cluster_prompt(cards)
    result = await _request_model(
        db,
        run,
        operation="creator_distill_cluster",
        prompt=prompt,
        asset_id=None,
        job_id=_job_id(job),
    )
    if _is_cancelled(db, run.id):
        db.rollback()
        return
    parsed = _parse_result_json(result)
    if parsed is None:
        _fail_run(db, run, "栏目划分模型未返回合法 JSON 对象", "synthesis_invalid")
        return
    cluster, issues = normalize_cluster(parsed, [int(c["work_id"]) for c in cards])
    if any(i.get("level") == "hard" for i in issues):
        _fail_run(db, run, "栏目划分校验失败", "synthesis_invalid")
        return
    synth = _get_synth(run)
    synth["cluster"] = cluster
    synth["cluster_issues"] = issues
    synth.setdefault("pillar_results", {})
    _set_synth(run, synth)
    update_progress(
        run,
        stage="cluster",
        pillars_total=len(cluster.get("pillars") or []),
        questions=len(cluster.get("questions") or []),
        message=f"栏目划分完成：{len(cluster.get('pillars') or [])} 个栏目",
    )
    if cluster.get("pillars"):
        _enqueue_phase(db, run, "pillar", "0")
    else:
        _enqueue_phase(db, run, "global", "")


async def _run_pillar(db: Session, run: CreatorDistillRun, cursor: str, job: Any) -> None:
    synth = _get_synth(run)
    cluster = synth.get("cluster") if isinstance(synth.get("cluster"), dict) else {}
    pillars = [p for p in cluster.get("pillars") or [] if isinstance(p, dict)]
    try:
        idx = int(str(cursor or "0"))
    except ValueError:
        idx = 0
    if idx < 0:
        idx = 0
    if idx >= len(pillars):
        _enqueue_phase(db, run, "global", "")
        return

    pillar_meta = pillars[idx]
    pillar_id = str(pillar_meta.get("id") or f"p{idx + 1}")
    ctx = _load_context(db, run)
    stats = _compute_stats(db, ctx)
    cards_by_id = {int(c["work_id"]): c for c in ctx["cards"]}
    pillar_cards = [
        cards_by_id[int(wid)]
        for wid in pillar_meta.get("work_ids") or []
        if str(wid).isdigit() and int(wid) in cards_by_id
    ]
    pillar_ids = [str(p.get("id") or "") for p in pillars if p.get("id")]
    vctx = _validation_ctx(ctx, stats, pillar_ids)

    if not pillar_cards:
        normalized = _empty_pillar(pillar_meta, pillar_id)
        issues = [soft("pillar_no_cards", f"栏目 {pillar_id} 没有成功卡片的作品，已留空", field="pillars")]
    else:
        prompt = build_pillar_prompt(
            pillar_meta, pillar_cards, stats=stats, questions=cluster.get("questions") or []
        )
        result = await _request_model(
            db,
            run,
            operation="creator_distill_pillar",
            prompt=prompt,
            asset_id=None,
            job_id=_job_id(job),
        )
        if _is_cancelled(db, run.id):
            db.rollback()
            return
        parsed = _parse_result_json(result)
        if parsed is None:
            normalized = _empty_pillar(pillar_meta, pillar_id)
            issues = [hard("invalid_json", f"栏目 {pillar_id} 方法论模型未返回合法 JSON 对象", field="pillars")]
        else:
            normalized, issues = normalize_video_pillar(parsed, vctx)
            if not normalized.get("pillar_id"):
                normalized["pillar_id"] = pillar_id
            if not normalized.get("name"):
                normalized["name"] = str(pillar_meta.get("name") or "")

    synth = _get_synth(run)
    results = dict(synth.get("pillar_results") or {})
    results[str(idx)] = {"pillar": normalized, "issues": issues}
    synth["pillar_results"] = results
    _set_synth(run, synth)
    update_progress(
        run,
        stage="pillar",
        pillar_index=idx + 1,
        pillars_total=len(pillars),
        message=f"栏目方法论进度 {idx + 1}/{len(pillars)}",
    )
    if idx + 1 < len(pillars):
        _enqueue_phase(db, run, "pillar", str(idx + 1))
    else:
        _enqueue_phase(db, run, "global", "")


def _pillar_ids_of(synth: dict) -> list[str]:
    cluster = synth.get("cluster") if isinstance(synth.get("cluster"), dict) else {}
    return [
        str(p.get("id"))
        for p in cluster.get("pillars") or []
        if isinstance(p, dict) and p.get("id")
    ]


def _finalize(
    db: Session,
    run: CreatorDistillRun,
    *,
    playbook: dict,
    stats: list[dict],
    issues: list[dict],
    repair_used: bool,
) -> None:
    if lock_run_status(db, run.id) != "running":
        db.rollback()
        return
    diff = _compute_diff(run, stats, playbook.get("pillars") or [])
    report = dict(playbook)
    report["contract_version"] = VIDEO_PLAYBOOK_CONTRACT_VERSION
    report["stats"] = stats
    run.report = report
    run.validation = {
        "issues": issues,
        "repair_used": bool(repair_used),
        "diff": diff,
    }
    run.contract_version = VIDEO_PLAYBOOK_CONTRACT_VERSION
    run.status = "done"
    run.stage = "finalize"
    run.error = ""
    run.finished_at = datetime.utcnow()
    record_publication(db, run)
    hard_count = sum(1 for i in issues if isinstance(i, dict) and i.get("level") == "hard")
    soft_count = sum(1 for i in issues if isinstance(i, dict) and i.get("level") == "soft")
    update_progress(
        run,
        stage="finalize",
        pillars_total=len(playbook.get("pillars") or []),
        issues_hard=hard_count,
        issues_soft=soft_count,
        message="视频蒸馏完成",
    )
    events.publish(
        "creator_distill_status",
        {"run_id": run.id, "track": TRACK, "status": "done", "stage": "finalize"},
        db=db,
    )


def _compute_diff(run: CreatorDistillRun, stats: list[dict], pillars: list[dict]) -> dict:
    prior = run.prior_snapshot if isinstance(run.prior_snapshot, dict) else None
    if not prior:
        return {}
    works = [w for w in (run.corpus or {}).get("works") or [] if isinstance(w, dict)]
    cur_ids = [w.get("content_id") for w in works if w.get("content_id") is not None]
    prior_ids = [i for i in prior.get("work_ids") or [] if i is not None]
    added_works = [i for i in cur_ids if i not in prior_ids]
    removed_works = [i for i in prior_ids if i not in cur_ids]

    def _pillar_keys(items: list[Any]) -> list[str]:
        keys: list[str] = []
        for item in items or []:
            if isinstance(item, dict):
                key = item.get("pillar_id") or item.get("name")
            else:
                key = item
            if key:
                keys.append(str(key))
        return keys

    cur_keys = _pillar_keys(pillars)
    prior_keys = _pillar_keys(prior.get("pillars") or [])
    added_pillars = [k for k in cur_keys if k not in prior_keys]
    removed_pillars = [k for k in prior_keys if k not in cur_keys]

    prior_stats = prior.get("stats") if isinstance(prior.get("stats"), dict) else {}
    stat_changes: dict[str, dict] = {}
    for stat in stats or []:
        if not isinstance(stat, dict):
            continue
        sid = stat.get("id")
        val = stat.get("value")
        if not sid or isinstance(val, (dict, list)):
            continue
        if sid in prior_stats and prior_stats[sid] != val:
            stat_changes[str(sid)] = {"before": prior_stats[sid], "after": val}
    return {
        "added_works": added_works,
        "removed_works": removed_works,
        "added_pillars": added_pillars,
        "removed_pillars": removed_pillars,
        "stat_changes": stat_changes,
    }


async def _run_global(db: Session, run: CreatorDistillRun, job: Any) -> None:
    synth = _get_synth(run)
    cluster = synth.get("cluster") if isinstance(synth.get("cluster"), dict) else {}
    ctx = _load_context(db, run)
    stats = _compute_stats(db, ctx)
    pillars = _stored_pillars(synth)
    prompt = build_global_prompt(
        cards=ctx["cards"],
        pillars=pillars,
        stats=stats,
        questions=cluster.get("questions") or [],
    )
    result = await _request_model(
        db,
        run,
        operation="creator_distill_global",
        prompt=prompt,
        asset_id=None,
        job_id=_job_id(job),
    )
    if _is_cancelled(db, run.id):
        db.rollback()
        return
    parsed = _parse_result_json(result)
    if parsed is None:
        parsed = {}
    playbook_input = dict(parsed) if isinstance(parsed, dict) else {}
    if pillars:
        playbook_input["pillars"] = pillars
    vctx = _validation_ctx(ctx, stats, _pillar_ids_of(synth))
    normalized, g_issues = validate_video_playbook(playbook_input, vctx)
    issues = (
        list(synth.get("cluster_issues") or [])
        + _pillar_stage_issues(synth)
        + list(g_issues)
    )
    hard_issues = [i for i in issues if isinstance(i, dict) and i.get("level") == "hard"]
    if hard_issues:
        synth = _get_synth(run)
        synth["global_raw"] = parsed if isinstance(parsed, dict) else {}
        synth["global_issues"] = issues
        synth["repair_used"] = False
        _set_synth(run, synth)
        update_progress(
            run,
            stage="repair",
            message=f"校验发现 {len(hard_issues)} 条严重问题，进入修复",
        )
        _enqueue_phase(db, run, "repair", "1")
        return
    _finalize(db, run, playbook=normalized, stats=stats, issues=issues, repair_used=False)


async def _run_repair(db: Session, run: CreatorDistillRun, job: Any) -> None:
    synth = _get_synth(run)
    raw = synth.get("global_raw") if isinstance(synth.get("global_raw"), dict) else {}
    issues = [i for i in synth.get("global_issues") or [] if isinstance(i, dict)]
    ctx = _load_context(db, run)
    stats = _compute_stats(db, ctx)
    pillars = _stored_pillars(synth)
    to_fix = dict(raw)
    if not as_list(to_fix.get("pillars")) and pillars:
        to_fix["pillars"] = pillars
    prompt = build_repair_prompt(to_fix, issues, scope="global")
    result = await _request_model(
        db,
        run,
        operation="creator_distill_repair",
        prompt=prompt,
        asset_id=None,
        job_id=_job_id(job),
    )
    if _is_cancelled(db, run.id):
        db.rollback()
        return
    parsed = _parse_result_json(result)
    playbook_input = dict(parsed) if isinstance(parsed, dict) else {}
    if not as_list(playbook_input.get("pillars")) and pillars:
        playbook_input["pillars"] = pillars
    vctx = _validation_ctx(ctx, stats, _pillar_ids_of(synth))
    normalized, new_issues = validate_video_playbook(playbook_input, vctx)
    merged = (
        list(synth.get("cluster_issues") or [])
        + unresolved_pillar_hard_issues(synth, normalized.get("pillars") or [])
        + list(new_issues)
    )
    hard_issues = [i for i in merged if isinstance(i, dict) and i.get("level") == "hard"]
    if hard_issues:
        message = "；".join(str(i.get("message") or "") for i in hard_issues[:3]) or "校验修复失败"
        _fail_run(db, run, f"校验修复后仍有严重问题：{message}", "synthesis_invalid")
        return
    _finalize(db, run, playbook=normalized, stats=stats, issues=merged, repair_used=True)


# ------------------------------------------------------------------ 入口


async def handle_job(db: Session, payload: dict, *, job: Any = None) -> JobOutcome:
    """处理 ``creator_distill_video`` 队列任务。"""
    data = payload if isinstance(payload, dict) else {}
    try:
        run_id = int(data.get("run_id"))
    except (TypeError, ValueError):
        return JobOutcome.success()
    run = lock_run(db, run_id)
    if run is None or run.track != TRACK:
        return JobOutcome.success()
    if run.status in _TERMINAL_STATUSES:
        return JobOutcome.success()
    phase = str(data.get("phase") or "")
    cursor = str(data.get("cursor") or "")
    if not phase:
        return JobOutcome.success()

    if run.status == "waiting":
        return JobOutcome.success()
    run.status = "running"
    if run.started_at is None:
        run.started_at = datetime.utcnow()
    run.stage = phase
    update_progress(run, stage=phase, message=f"执行阶段：{phase}")
    db.commit()

    try:
        if phase == "craft":
            await _run_work(db, run, cursor, job)
        elif phase == "cluster":
            await _run_cluster(db, run, job)
        elif phase == "pillar":
            await _run_pillar(db, run, cursor, job)
        elif phase == "global":
            await _run_global(db, run, job)
        elif phase == "repair":
            await _run_repair(db, run, job)
        else:
            return JobOutcome.success()
    except ModelConfigError as exc:
        db.rollback()
        fresh = lock_run(db, run_id)
        if fresh is not None and fresh.status not in _TERMINAL_STATUSES:
            _fail_run(db, fresh, str(exc), "model_not_configured")
            db.commit()
        from app.core.queue import NonRetryableJobError

        raise NonRetryableJobError(str(exc)) from exc
    except ModelCallError as exc:
        if not getattr(exc, "retryable", False):
            from app.core.queue import NonRetryableJobError

            raise NonRetryableJobError(str(exc)) from exc
        raise
    db.commit()
    return JobOutcome.success()
