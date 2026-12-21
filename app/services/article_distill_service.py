"""文章轨：语料盘点 + 卡片/跨篇归纳/全局方法论/修复/交付 handlers。

文章轨（公众号导入内容）：正文在 ``Transcript.full_text``（导入时写入）、HTML 在
``ContentItem.extra["html"]``；通常没有播放/点赞快照，统计里一律输出「不可得」。
契约与校验在 ``app/core/article_distill_contract.py``，确定性测量在
``app/modules/article_distill_measure.py``，确定性统计在
``app/services/article_distill_stats.py``。

阶段（均为队列任务 ``creator_distill_article``，``payload={run_id, phase, cursor}``）：

- ``card``：逐篇（cursor=作品下标）测量 → 缓存检查 → 卡片提示词 → 模型 →
  校验/至多一次卡片修复 → upsert ``CreatorArticleCard``；单篇失败隔离；
- ``cluster``：跨篇栏目划分 + 多视角问题清单（``normalize_cluster``）；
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
from app.core.article_distill_contract import (
    ARTICLE_CARD_CONTRACT_VERSION,
    ARTICLE_PILLAR_SECTION_SPEC,
    ARTICLE_PLAYBOOK_CONTRACT_VERSION,
    build_card_prompt,
    build_cluster_prompt,
    build_global_prompt,
    build_pillar_prompt,
    build_repair_prompt,
    normalize_article_pillar,
    normalize_cluster,
    validate_article_card,
    validate_article_playbook,
)
from app.core.distill_playbook import dumps, issues_for_prompt, unresolved_pillar_hard_issues
from app.core.evidence import as_list, hard, soft
from app.core.queue import enqueue
from app.domain.jobs import JobOutcome
from app.models import (
    ContentItem,
    CreatorArticleCard,
    CreatorDistillRun,
    MediaAsset,
    Transcript,
)
from app.services.creator_distill_publication import record_publication
from app.modules.article_distill_measure import measure_article
from app.modules.json_output import parse_json_object
from app.services import article_distill_stats
from app.services.creator_distill_service import (
    ARTICLE_DEFAULT_MAX_WORKS,
    DISTILL_CARD_TIMEOUT_SECONDS,
    DISTILL_JOB_PRIORITY,
    DISTILL_SYNTH_TIMEOUT_SECONDS,
    MIN_USABLE_WORKS,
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

TRACK = "article"
JOB_TYPE = "creator_distill_article"

_ACTIVE_STATUSES = ("waiting", "queued", "running")
_TERMINAL_STATUSES = ("done", "error", "cancelled")


class CardGenerationError(Exception):
    """单篇文章卡片生成/校验失败（只影响这一篇，不失败整个 run）。"""

    def __init__(self, message: str, issues: list[dict] | None = None):
        super().__init__(message)
        self.message = message
        self.issues = issues or []


# ------------------------------------------------------------------ 语料盘点

def resolve_corpus(
    db: Session,
    *,
    platform: str,
    author_id: str,
    author_name: str = "",
    options: dict | None = None,
    author_key: str = "",
) -> dict:
    """盘点文章轨语料：按作者聚合的已导入文章 → 正文就绪检查 → 最新优先抽样。

    - 只认 ``content_type='article'``；
    - 正文缺失（无素材或无 Transcript 文本）的作品排除并写明原因；
    - 抽样固定 ``published_at DESC NULLS LAST, id DESC``（公众号无互动数据，不做爆款排序）。
    """
    opts = options or {}
    max_works = int(opts.get("max_works") or ARTICLE_DEFAULT_MAX_WORKS)
    raw_author_id = (author_id or "").strip()
    raw_author_name = (author_name or "").strip()
    if raw_author_id.startswith("name:"):
        raw_author_name = raw_author_name or raw_author_id[5:]
        raw_author_id = ""
    author = {"author_id": raw_author_id, "author_name": raw_author_name}
    key = author_key or author["author_id"] or f"name:{author['author_name']}"

    cond = _author_filter(platform, author)
    items = list(
        db.scalars(select(ContentItem).where(cond, ContentItem.content_type == "article")).all()
    )
    items.sort(key=_latest_first_key, reverse=True)
    author_name_resolved = next((c.author_name for c in items if c.author_name), author["author_name"])

    content_ids = [c.id for c in items]
    assets: dict[int, MediaAsset] = {}
    transcripts: dict[int, Transcript] = {}
    if content_ids:
        asset_rows = db.scalars(
            select(MediaAsset)
            .where(MediaAsset.content_id.in_(content_ids), MediaAsset.deleted_at.is_(None))
            .order_by(MediaAsset.id.asc())
        ).all()
        for asset in asset_rows:
            assets.setdefault(asset.content_id, asset)
        asset_ids = [a.id for a in assets.values()]
        if asset_ids:
            for tr in db.scalars(select(Transcript).where(Transcript.asset_id.in_(asset_ids))).all():
                transcripts.setdefault(tr.asset_id, tr)

    excluded: list[dict] = []
    eligible: list[dict] = []
    for item in items:
        asset = assets.get(item.id)
        transcript = transcripts.get(asset.id) if asset is not None else None
        text = (transcript.full_text or "") if transcript is not None else ""
        if asset is None:
            excluded.append(
                {"content_id": item.id, "title": item.title or "", "reason": "缺素材记录（无正文）"}
            )
            continue
        if not text.strip():
            excluded.append(
                {"content_id": item.id, "title": item.title or "", "reason": "正文缺失（未找到可用的文章文本）"}
            )
            continue
        eligible.append(
            {
                "content_id": item.id,
                "asset_id": asset.id,
                "title": item.title or "",
                "published_at": _iso(item.published_at),
                "duration_sec": 0,
                "status": "ready",
                "has_transcript": True,
                "has_understanding": False,
                "has_craft": False,
                "auto_category": item.auto_category or "",
                "chars": len(text),
                "error": "",
            }
        )

    works = eligible[:max_works]
    counts = {
        "total": len(items),
        "deduped": 0,
        "excluded": len(excluded),
        "ready": len(eligible),
        "need_transcribe": 0,
        "missing_media": 0,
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


def _source_hash(html: str, text: str, title: str) -> str:
    def _h(value: str) -> str:
        return hashlib.sha256((value or "").encode("utf-8")).hexdigest()

    raw = "|".join([ARTICLE_CARD_CONTRACT_VERSION, _h(html), _h(text), title or ""])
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
    if asset is not None:
        tr = db.scalar(select(Transcript).where(Transcript.asset_id == asset.id))
        if tr is not None and isinstance(tr.full_text, str):
            text = tr.full_text
    html = ""
    if content is not None and isinstance(content.extra, dict):
        raw_html = content.extra.get("html")
        if isinstance(raw_html, str):
            html = raw_html
    title = work.get("title") or (content.title if content is not None else "") or ""
    published_at = ""
    if content is not None and content.published_at is not None:
        published_at = content.published_at.isoformat()
    return {
        "content": content,
        "asset": asset,
        "text": text,
        "html": html,
        "title": title,
        "published_at": published_at,
        "asset_id": asset.id if asset is not None else (asset_id if asset_id is not None else None),
    }


def _load_context(db: Session, run: CreatorDistillRun) -> dict:
    """加载当前 run 已成功卡片的上下文：卡片、正文、测量。"""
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
    rows: dict[int, CreatorArticleCard] = {}
    if content_ids:
        for row in db.scalars(
            select(CreatorArticleCard).where(CreatorArticleCard.content_id.in_(content_ids))
        ).all():
            rows[row.content_id] = row

    cards: list[dict] = []
    texts: dict[int, str] = {}
    measurements: dict[int, dict] = {}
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
        texts[wid] = material["text"]
        card = dict(row.card)
        card["work_id"] = wid
        if material["title"]:
            card["title"] = material["title"]
        cards.append(card)
        if isinstance(row.measurements, dict) and row.measurements:
            measurements[wid] = dict(row.measurements)
        ref = dict(w)
        if material["title"]:
            ref["title"] = material["title"]
        work_refs.append(ref)
    return {
        "works": works,
        "cards": cards,
        "texts": texts,
        "measurements": measurements,
        "work_refs": work_refs,
    }


def _compute_stats(db: Session, ctx: dict) -> list[dict]:
    return article_distill_stats.collect_article_stats(
        db, ctx["work_refs"], ctx["cards"], ctx["measurements"],
    )


def _validation_ctx(ctx: dict, stats: list[dict], pillar_ids: list[str]) -> dict:
    return {
        "works": {wid: {"text": text} for wid, text in ctx["texts"].items()},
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
        for key, _label, _critical in ARTICLE_PILLAR_SECTION_SPEC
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


# ------------------------------------------------------------------ 卡片阶段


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
    text: str,
    measurements: dict,
    asset_id: int | None,
    job_id: int | None,
) -> tuple[dict, Any, list[dict]]:
    result = await _request_model(
        db, run, operation="creator_distill_card", prompt=prompt, asset_id=asset_id, job_id=job_id,
    )
    parsed = _parse_result_json(result)
    if parsed is None:
        normalized: dict | None = None
        issues = [hard("invalid_json", "文章卡片模型未返回合法 JSON 对象", field="card")]
    else:
        normalized, issues = validate_article_card(parsed, text, measurements)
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
            normalized, issues = validate_article_card(parsed2, text, measurements)
        result = result2
        hard_issues = [i for i in issues if i.get("level") == "hard"]
    if normalized is None or hard_issues:
        message = "；".join(str(i.get("message") or "") for i in hard_issues[:3]) or "文章卡片校验失败"
        raise CardGenerationError(message, issues)
    return normalized, result, issues


def _save_card_row(
    db: Session,
    run: CreatorDistillRun,
    content_id: int,
    source_hash: str,
    measurements: dict,
    *,
    status: str,
    card: dict,
    error: str = "",
    result: Any = None,
) -> CreatorArticleCard:
    row = db.scalar(select(CreatorArticleCard).where(CreatorArticleCard.content_id == content_id))
    if row is None:
        row = CreatorArticleCard(content_id=content_id)
        db.add(row)
    row.platform = run.platform or ""
    row.author_id = run.author_id or ""
    row.source_hash = source_hash
    row.status = status
    row.error = (error or "")[:2000]
    row.measurements = measurements if isinstance(measurements, dict) else {}
    row.card = card if isinstance(card, dict) else {}
    if result is not None:
        row.model = str(getattr(result, "used_model_key", "") or "")[:128]
        raw_usage = getattr(result, "usage", None)
        row.usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
    row.contract_version = ARTICLE_CARD_CONTRACT_VERSION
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
        stage="card",
        works_total=len(works),
        cards_done=done,
        cards_failed=failed,
        message=f"文章卡片进度 {min(idx + 1, len(works))}/{len(works)}（成功 {done}，失败 {failed}）",
    )


def _after_cards_done(db: Session, run: CreatorDistillRun) -> None:
    works = [w for w in (run.corpus or {}).get("works") or [] if isinstance(w, dict)]
    done = sum(1 for w in works if w.get("card_status") == "done")
    if done < MIN_USABLE_WORKS:
        _fail_run(
            db,
            run,
            f"成功产出的文章卡片仅 {done} 篇，少于 {MIN_USABLE_WORKS} 篇，无法进行跨篇归纳",
            "insufficient_corpus",
        )
        return
    _enqueue_phase(db, run, "cluster", "")


def _advance_after_card(db: Session, run: CreatorDistillRun, idx: int, total: int) -> None:
    next_idx = idx + 1
    if next_idx < total:
        run.stage = "card"
        enqueue(
            db,
            JOB_TYPE,
            {"run_id": run.id, "phase": "card", "cursor": str(next_idx)},
            priority=DISTILL_JOB_PRIORITY,
            commit=False,
        )
    else:
        _after_cards_done(db, run)


async def _run_card(db: Session, run: CreatorDistillRun, cursor: str, job: Any) -> None:
    works = [w for w in (run.corpus or {}).get("works") or [] if isinstance(w, dict)]
    try:
        idx = int(str(cursor or "0"))
    except ValueError:
        idx = 0
    if idx >= len(works):
        _after_cards_done(db, run)
        return
    if idx < 0:
        idx = 0
    work = works[idx]
    if work.get("card_status") == "done" or work.get("status") == "failed":
        _advance_after_card(db, run, idx, len(works))
        return

    content_id = work.get("content_id")
    if content_id is None:
        _set_work_card_state(run, idx, status="failed", error="缺少 content_id")
        _advance_after_card(db, run, idx, len(works))
        return
    try:
        content_id_int = int(content_id)
    except (TypeError, ValueError):
        _set_work_card_state(run, idx, status="failed", error="content_id 不合法")
        _advance_after_card(db, run, idx, len(works))
        return

    job_id = _job_id(job)
    result = None
    measurements: dict = {}
    source_hash = ""
    try:
        material = _material(db, work)
        if not material["text"].strip():
            raise CardGenerationError("正文缺失（文章可能已被删除或未导入正文）")
        measurements = measure_article(
            material["html"], material["text"], material["title"], material["published_at"] or None
        )
        source_hash = _source_hash(material["html"], material["text"], material["title"])
        row = db.scalar(
            select(CreatorArticleCard).where(CreatorArticleCard.content_id == content_id_int)
        )
        if (
            row is not None
            and row.status == "done"
            and row.source_hash == source_hash
            and isinstance(row.card, dict)
            and row.card
        ):
            # 缓存命中（同正文同契约版本）：不调模型
            if isinstance(row.measurements, dict) and row.measurements:
                measurements = dict(row.measurements)
            _set_work_card_state(run, idx, status="done", cached=True)
            _advance_after_card(db, run, idx, len(works))
            return

        prompt = build_card_prompt(
            work_meta={
                "content_id": content_id_int,
                "title": material["title"],
                "platform": run.platform or "",
                "published_at": material["published_at"],
            },
            text=material["text"],
            measurements=measurements,
        )
        card, result, _issues = await _generate_card(
            db,
            run,
            prompt=prompt,
            text=material["text"],
            measurements=measurements,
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
            source_hash,
            measurements,
            status="done",
            card=card,
            result=result,
        )
        _set_work_card_state(run, idx, status="done", cached=False)
    except ModelConfigError:
        raise
    except Exception as exc:  # 单篇失败隔离：只把这一篇标失败，继续后续作品
        if isinstance(exc, ModelCallError) and getattr(exc, "retryable", False):
            raise
        if _is_cancelled(db, run.id):
            db.rollback()
            return
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        try:
            if source_hash:
                _save_card_row(
                    db,
                    run,
                    content_id_int,
                    source_hash,
                    measurements,
                    status="error",
                    card={},
                    error=message,
                    result=result,
                )
        except Exception:
            # 记录失败行本身出错也不能拖垮整次 run
            db.rollback()
        _set_work_card_state(run, idx, status="failed", error=message[:1000])
    _advance_after_card(db, run, idx, len(works))


# ------------------------------------------------------------------ 跨篇归纳 / 方法论


async def _run_cluster(db: Session, run: CreatorDistillRun, job: Any) -> None:
    ctx = _load_context(db, run)
    cards = ctx["cards"]
    if len(cards) < MIN_USABLE_WORKS:
        _fail_run(
            db,
            run,
            f"成功产出的文章卡片仅 {len(cards)} 篇，少于 {MIN_USABLE_WORKS} 篇，无法进行跨篇归纳",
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
            normalized, issues = normalize_article_pillar(parsed, vctx)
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
    report["contract_version"] = ARTICLE_PLAYBOOK_CONTRACT_VERSION
    report["stats"] = stats
    run.report = report
    run.validation = {
        "issues": issues,
        "repair_used": bool(repair_used),
        "diff": diff,
    }
    run.contract_version = ARTICLE_PLAYBOOK_CONTRACT_VERSION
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
        message="文章蒸馏完成",
    )
    events.publish(
        "creator_distill_status",
        {"run_id": run.id, "track": TRACK, "status": "done", "stage": "finalize"},
        db=db,
    )


def _compute_diff(
    run: CreatorDistillRun, stats: list[dict], pillars: list[dict]
) -> dict:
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
    normalized, g_issues = validate_article_playbook(playbook_input, vctx)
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
    prompt = build_repair_prompt(to_fix, issues, scope="global", cards=ctx["cards"])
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
    normalized, new_issues = validate_article_playbook(playbook_input, vctx)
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
    """处理 ``creator_distill_article`` 队列任务。"""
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
        if phase == "card":
            await _run_card(db, run, cursor, job)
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
