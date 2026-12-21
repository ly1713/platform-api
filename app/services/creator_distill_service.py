"""博主蒸馏共享壳层：运行表、预览/启动/取消、补料推进、队列钩子与序列化。

设计文档 §3「共享壳层」：视频轨与文章轨各自独立的契约/提示词/卡片/校验/统计都
在各自 service 里；这里只放两轨共用的部分——

- 语料作者键与 ``article_authors`` 聚合（文章轨独立入口用）；
- ``preview``：按轨调各自 ``resolve_corpus``，合并模型就绪检查、活动 run、
  上次完成 run 摘要与预计模型调用次数；
- ``start_run``：校验后建 run 并入队首阶段任务（视频轨缺料时先走 supplement
  阶段等转录/下载钩子推进）；
- ``cancel_run`` / ``list_runs`` / ``get_run``；
- 队列钩子 ``on_distill_job_terminal`` / ``on_supplement_job_finished``
  （由 ``queue.finalize_job`` 调用，**不得自行 commit**，与结算同一事务）。

红线：本模块不调模型；预览与启动只读库 + 入队，不写业务内容表。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import events
from app.core.article_distill_contract import ARTICLE_PLAYBOOK_CONTRACT_VERSION
from app.core.queue import enqueue
from app.core.video_distill_contract import VIDEO_PLAYBOOK_CONTRACT_VERSION
from app.models import (
    ContentItem,
    CreatorDistillRun,
    JobQueue,
    MediaAsset,
    Transcript,
)

TRACK_VIDEO = "video"
TRACK_ARTICLE = "article"
TRACKS = (TRACK_VIDEO, TRACK_ARTICLE)

#: 与 workflow_engine.PROCESS_PRIORITY 同级：用户手动发起的蒸馏优先于常规加工。
DISTILL_JOB_PRIORITY = 120

ACTIVE_RUN_STATUSES = ("waiting", "queued", "running")
ACTIVE_RUN_STATUSES_SET = frozenset(ACTIVE_RUN_STATUSES)

#: 视频轨每块视频模型输入上限（秒）——用于预计调用次数，与 P2 分块口径一致。
VIDEO_CHUNK_SECONDS = 300
#: 每轨成功下限：实际可用作品 < 3 时整次 run 失败（insufficient_corpus）。
MIN_USABLE_WORKS = 3

VIDEO_DEFAULT_MAX_WORKS = 15
VIDEO_MAX_WORKS_RANGE = (5, 30)
ARTICLE_DEFAULT_MAX_WORKS = 20
ARTICLE_MAX_WORKS_RANGE = (5, 40)

#: 单篇作品卡片（含至多一次卡片修复）单次模型调用超时（秒）。
#: 带推理模型输出一张卡片实测约 2~4 分钟。
DISTILL_CARD_TIMEOUT_SECONDS = 600
#: 跨篇归纳（cluster / pillar / global / repair）单次模型调用超时（秒）。
#: 栏目/全局方法论输入多张卡片、输出十几节长 JSON，带推理模型实测超过 300 秒；
#: 300 秒会把「模型在思考」误判成超时，触发整阶段重试直到 run 失败
#: （与 breakdown_settings.breakdown_timeout_sec 的教训一致）。
DISTILL_SYNTH_TIMEOUT_SECONDS = 1200

SELECTIONS = ("recent", "top", "mixed")

_TRACK_REQUIRED_WORK_TYPES = {
    TRACK_VIDEO: ("video_understanding", "text_analysis"),
    TRACK_ARTICLE: ("text_analysis",),
}
_TRACK_CONTRACT_VERSION = {
    TRACK_VIDEO: VIDEO_PLAYBOOK_CONTRACT_VERSION,
    TRACK_ARTICLE: ARTICLE_PLAYBOOK_CONTRACT_VERSION,
}


class DistillInputError(ValueError):
    """请求参数不合法（API 层转 400）。"""


class DistillConflictError(Exception):
    """状态冲突：模型未配置 / 已有活动 run / 语料不足（API 层转 409）。

    ``code`` 供前端区分处理（例如 active_run 直接跳到该 run 的进度页），
    ``run_id`` 在活动 run 冲突时带上。
    """

    def __init__(self, code: str, message: str, *, run_id: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.run_id = run_id


# ------------------------------------------------------------------ 工具


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _latest_first_key(item: ContentItem) -> tuple:
    """最新优先：``published_at DESC NULLS LAST, id DESC``（Python 排序，跨方言一致）。"""
    return (
        item.published_at is not None,
        item.published_at or datetime.min,
        item.id or 0,
    )


def _compute_corpus_hash(track: str, platform: str, author_key: str, works: list[dict]) -> str:
    """语料指纹：只看纳入作品的身份与核心元数据，选项变化不影响指纹。"""
    payload = {
        "track": track,
        "platform": platform,
        "author_key": author_key,
        "works": [
            [
                w.get("content_id"),
                w.get("asset_id"),
                w.get("title") or "",
                w.get("published_at"),
                int(w.get("duration_sec") or 0),
            ]
            for w in works
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _window_of(works: list[dict]) -> dict:
    times = [dt for dt in (_parse_dt(w.get("published_at")) for w in works) if dt is not None]
    if not times:
        return {"start": None, "end": None}
    return {"start": _iso(min(times)), "end": _iso(max(times))}


# ------------------------------------------------------------------ 作者键（文章轨）


def _resolve_author_key(platform: str, author_id: str, author_name: str) -> dict:
    """归一化作者身份。

    公众号等文章作者可能没有稳定 ``author_id``：此时按昵称兜底分组，run 上存
    ``name:<昵称>`` 作为稳定键；调用方也可以直接把该键当 ``author_id`` 传回来。
    """
    aid = (author_id or "").strip()
    name = (author_name or "").strip()
    if aid.startswith("name:"):
        name = name or aid[5:]
        aid = ""
    if not aid and not name:
        raise DistillInputError("缺少作者标识：author_id 与 author_name 至少提供一个")
    key = aid or f"name:{name}"
    return {"key": key, "author_id": aid, "author_name": name}


def _author_filter(platform: str, author: dict):
    from sqlalchemy import and_

    if author["author_id"]:
        return and_(
            ContentItem.platform == platform,
            ContentItem.author_id == author["author_id"],
        )
    return and_(
        ContentItem.platform == platform,
        ContentItem.author_name == author["author_name"],
    )


def article_authors(db: Session, *, q: str = "", limit: int = 50) -> list[dict]:
    """已导入文章按作者聚合（文章轨独立入口）。

    按 ``(platform, author_id)`` 分组；``author_id`` 为空时按 ``author_name`` 兜底，
    响应里用 ``author_id_fallback=True`` 与 ``author_key="name:<昵称>"`` 标明。
    """
    rows = list(
        db.scalars(select(ContentItem).where(ContentItem.content_type == "article")).all()
    )
    needle = (q or "").strip().casefold()
    groups: dict[tuple[str, str], dict] = {}
    for item in rows:
        aid = (item.author_id or "").strip()
        name = (item.author_name or "").strip()
        if not aid and not name:
            continue
        key = aid or f"name:{name}"
        gkey = (item.platform, key)
        group = groups.get(gkey)
        if group is None:
            group = {
                "platform": item.platform,
                "author_id": aid,
                "author_name": name,
                "author_key": key,
                "author_id_fallback": not bool(aid),
                "article_count": 0,
                "latest_published_at": None,
                "latest_title": "",
                "_latest": None,
            }
            groups[gkey] = group
        group["article_count"] += 1
        if name and not group["author_name"]:
            group["author_name"] = name
        latest = _latest_first_key(item)
        if group["_latest"] is None or latest > group["_latest"]:
            group["_latest"] = latest
            group["latest_published_at"] = _iso(item.published_at)
            group["latest_title"] = item.title or ""

    items = []
    for group in groups.values():
        item = {k: v for k, v in group.items() if k != "_latest"}
        if needle and needle not in (item["author_name"] or "").casefold() and needle not in (
            item["author_id"] or ""
        ).casefold():
            continue
        items.append(item)
    items.sort(
        key=lambda g: (
            g["latest_published_at"] is not None,
            g["latest_published_at"] or "",
            g["article_count"],
        ),
        reverse=True,
    )
    cap = max(1, min(int(limit or 50), 200))
    return items[:cap]


# ------------------------------------------------------------------ 选项归一


def normalize_track(track: str) -> str:
    value = (track or "").strip().lower()
    if value not in TRACKS:
        raise DistillInputError(f"未知轨道：{track!r}（应为 video 或 article）")
    return value


def normalize_options(track: str, options: dict | None) -> dict:
    """校验并归一蒸馏选项（默认值见设计 §8.3）。"""
    opts = dict(options or {})
    if track == TRACK_VIDEO:
        default_max, (lo, hi) = VIDEO_DEFAULT_MAX_WORKS, VIDEO_MAX_WORKS_RANGE
    else:
        default_max, (lo, hi) = ARTICLE_DEFAULT_MAX_WORKS, ARTICLE_MAX_WORKS_RANGE
    max_works = opts.get("max_works")
    if max_works is None:
        max_works = default_max
    try:
        max_works = int(max_works)
    except (TypeError, ValueError) as exc:
        raise DistillInputError("max_works 必须是整数") from exc
    if max_works < lo or max_works > hi:
        raise DistillInputError(f"max_works 需在 {lo}–{hi} 之间（收到 {max_works}）")

    selection = str(opts.get("selection") or "recent").strip().lower()
    if selection not in SELECTIONS:
        raise DistillInputError(f"未知抽样方式：{opts.get('selection')!r}")
    if track == TRACK_ARTICLE and selection != "recent":
        # 文章轨只按发布时间最新抽样（设计 §5.1）；不做爆款排序是因为公众号通常没有互动数据。
        raise DistillInputError("文章轨仅支持 selection=recent")

    return {
        "selection": selection,
        "max_works": max_works,
        "auto_transcribe": bool(opts.get("auto_transcribe", True)),
        "auto_download_missing": bool(opts.get("auto_download_missing", False)),
    }


# ------------------------------------------------------------------ 模型就绪


def _model_readiness(db: Session, track: str) -> dict:
    from app.services.model_access_service import _assignment_usable, assignment_configured

    required = []
    for work_type in _TRACK_REQUIRED_WORK_TYPES[track]:
        required.append(
            {
                "work_type": work_type,
                "configured": bool(assignment_configured(db, work_type)),
                "usable": bool(_assignment_usable(db, work_type)),
            }
        )
    return {"ready": all(item["usable"] for item in required), "required": required}


# ------------------------------------------------------------------ 运行查询


def _active_run(db: Session, platform: str, author_key: str, track: str) -> CreatorDistillRun | None:
    return db.scalar(
        select(CreatorDistillRun)
        .where(
            CreatorDistillRun.platform == platform,
            CreatorDistillRun.author_id == author_key,
            CreatorDistillRun.track == track,
            CreatorDistillRun.status.in_(ACTIVE_RUN_STATUSES),
        )
        .order_by(CreatorDistillRun.id.desc())
        .limit(1)
    )


def _last_done_run(db: Session, platform: str, author_key: str, track: str) -> CreatorDistillRun | None:
    return db.scalar(
        select(CreatorDistillRun)
        .where(
            CreatorDistillRun.platform == platform,
            CreatorDistillRun.author_id == author_key,
            CreatorDistillRun.track == track,
            CreatorDistillRun.status == "done",
        )
        .order_by(CreatorDistillRun.id.desc())
        .limit(1)
    )


def get_run(db: Session, run_id: int) -> CreatorDistillRun | None:
    return db.get(CreatorDistillRun, int(run_id))


def lock_run(db: Session, run_id: int) -> CreatorDistillRun | None:
    """按 id 加行锁读取运行记录；PG 用 FOR UPDATE，SQLite 退化为普通读取。"""
    try:
        rid = int(run_id)
    except (TypeError, ValueError):
        return None
    return db.scalar(
        select(CreatorDistillRun)
        .where(CreatorDistillRun.id == rid)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def lock_run_status(db: Session, run_id: int) -> str | None:
    """仅加锁读取当前状态，避免覆盖本会话里尚未提交的 run 变更。"""
    try:
        rid = int(run_id)
    except (TypeError, ValueError):
        return None
    return db.scalar(
        select(CreatorDistillRun.status)
        .where(CreatorDistillRun.id == rid)
        .with_for_update()
    )


def list_runs(
    db: Session,
    *,
    platform: str | None = None,
    author_id: str | None = None,
    track: str | None = None,
    limit: int = 20,
) -> list[CreatorDistillRun]:
    stmt = select(CreatorDistillRun)
    if platform:
        stmt = stmt.where(CreatorDistillRun.platform == platform)
    if author_id:
        stmt = stmt.where(CreatorDistillRun.author_id == author_id)
    if track:
        stmt = stmt.where(CreatorDistillRun.track == normalize_track(track))
    cap = max(1, min(int(limit or 20), 100))
    stmt = stmt.order_by(CreatorDistillRun.id.desc()).limit(cap)
    return list(db.scalars(stmt).all())


# ------------------------------------------------------------------ 进度工具


def update_progress(run: CreatorDistillRun, **kw) -> None:
    """合并进度字段（JSON 列需整体重新赋值，SQLAlchemy 才会发现变化）。"""
    progress = dict(run.progress or {})
    progress.update(kw)
    progress["updated_at"] = datetime.utcnow().isoformat()
    run.progress = progress


def set_run_error(run: CreatorDistillRun, message: str, code: str = "") -> None:
    """把 run 置为失败终态（不提交）；错误文案以 ``[code]`` 开头便于排查。"""
    text = (message or "蒸馏失败").strip()
    if code:
        text = f"[{code}] {text}"
    run.status = "error"
    run.error = text[:2000]
    run.finished_at = datetime.utcnow()


# ------------------------------------------------------------------ 预览


def _resolve_corpus(db: Session, track: str, platform: str, author: dict, options: dict) -> dict:
    if track == TRACK_VIDEO:
        from app.services import video_distill_service

        return video_distill_service.resolve_corpus(
            db,
            platform=platform,
            author_id=author["author_id"],
            author_name=author["author_name"],
            options=options,
            author_key=author["key"],
        )
    from app.services import article_distill_service

    return article_distill_service.resolve_corpus(
        db,
        platform=platform,
        author_id=author["author_id"],
        author_name=author["author_name"],
        options=options,
        author_key=author["key"],
    )


def _estimate_calls(track: str, corpus: dict) -> dict:
    """预计模型调用（不算钱：平台不掌握各供应商价格）。"""
    works = corpus.get("works") or []
    n = len(works)
    cats = {w.get("auto_category") for w in works if w.get("auto_category")}
    pillar_est = max(1, min(len(cats) or 3, 6))
    video_calls = 0
    if track == TRACK_VIDEO:
        for w in works:
            duration = float(w.get("duration_sec") or 0)
            video_calls += max(1, math.ceil(duration / VIDEO_CHUNK_SECONDS)) if duration > 0 else 1
    # 文字调用：每工作 1 次卡片 + 合成固定 3 次（cluster / global / 预留一次修复）+ 每栏目 1 次
    text_calls = n + 3 + pillar_est
    return {"video_calls": video_calls, "text_calls": text_calls, "works": n}


def public_progress(progress: dict | None) -> dict:
    """对外展示的进度字段：剥掉阶段间中间产物（``synthesis``），避免响应过大。"""
    return {k: v for k, v in dict(progress or {}).items() if k != "synthesis"}


def _run_brief(run: CreatorDistillRun) -> dict:
    return {
        "id": run.id,
        "status": run.status,
        "stage": run.stage or "",
        "progress": public_progress(run.progress),
        "created_at": _iso(run.created_at),
        "finished_at": _iso(run.finished_at),
    }


def _last_done_brief(run: CreatorDistillRun) -> dict:
    return {
        "run_id": run.id,
        "status": run.status,
        "finished_at": _iso(run.finished_at),
        "corpus_hash": run.corpus_hash or "",
        "works_count": len((run.corpus or {}).get("works") or []),
        "contract_version": run.contract_version or "",
    }


def preview(
    db: Session,
    *,
    platform: str,
    author_id: str = "",
    author_name: str = "",
    track: str,
    options: dict | None = None,
) -> dict:
    """就绪盘点 + 抽样预估 + 模型/活动 run 检查（不写库、不调模型）。"""
    track = normalize_track(track)
    if not (platform or "").strip():
        raise DistillInputError("缺少平台 platform")
    platform = platform.strip()
    opts = normalize_options(track, options)
    author = _resolve_author_key(platform, author_id, author_name)
    corpus = _resolve_corpus(db, track, platform, author, opts)
    models = _model_readiness(db, track)
    active = _active_run(db, platform, author["key"], track)
    last = _last_done_run(db, platform, author["key"], track)
    estimate = _estimate_calls(track, corpus)

    blockers: list[str] = []
    if not models["ready"]:
        blockers.append("model_not_configured")
    if active is not None:
        blockers.append("active_run")
    if int((corpus.get("counts") or {}).get("selected") or 0) < 1:
        blockers.append("empty_corpus")

    return {
        "track": track,
        "platform": platform,
        "author_id": author["key"],
        "author_name": corpus.get("author_name") or author["author_name"],
        "options": opts,
        "corpus": corpus,
        "models": models,
        "active_run": _run_brief(active) if active is not None else None,
        "last_done_run": _last_done_brief(last) if last is not None else None,
        "estimate": estimate,
        "can_start": not blockers,
        "blockers": blockers,
    }


# ------------------------------------------------------------------ 启动


def _prior_snapshot(prior: CreatorDistillRun) -> dict:
    works = (prior.corpus or {}).get("works") or []
    report = prior.report if isinstance(prior.report, dict) else {}
    pillar_keys: list[str] = []
    for pillar in report.get("pillars") or []:
        if not isinstance(pillar, dict):
            continue
        key = pillar.get("pillar_id") or pillar.get("name")
        if key:
            pillar_keys.append(str(key))
    stats_map: dict[str, Any] = {}
    for stat in report.get("stats") or []:
        if not isinstance(stat, dict):
            continue
        sid = stat.get("id")
        val = stat.get("value")
        if sid and isinstance(val, (int, float, str, bool)) and not isinstance(val, (dict, list)):
            stats_map[str(sid)] = val
    return {
        "run_id": prior.id,
        "corpus_hash": prior.corpus_hash or "",
        "finished_at": _iso(prior.finished_at),
        "contract_version": prior.contract_version or "",
        "work_ids": [w.get("content_id") for w in works if w.get("content_id") is not None],
        "pillars": pillar_keys,
        "stats": stats_map,
    }


def _active_asset_ids(db: Session, job_types: set[str]) -> set[int]:
    rows = db.execute(
        select(JobQueue.job_type, JobQueue.payload).where(
            JobQueue.job_type.in_(tuple(job_types)),
            JobQueue.status.in_(("queued", "running")),
        )
    ).all()
    ids: set[int] = set()
    for _job_type, payload in rows:
        if isinstance(payload, dict) and payload.get("asset_id") is not None:
            try:
                ids.add(int(payload["asset_id"]))
            except (TypeError, ValueError):
                continue
    return ids


def _queue_video_supplement(db: Session, works: list[dict], opts: dict) -> None:
    """为视频轨缺料作品入队补料任务：缺转录 → transcribe（经工作流），缺视频 → download。"""
    from app.services import asset_service
    from app.services.workflow_engine import WorkflowInputError, register_workflow

    auto_transcribe = bool(opts.get("auto_transcribe", True))
    auto_download = bool(opts.get("auto_download_missing", False))
    for work in works:
        asset_id = work.get("asset_id")
        if not asset_id:
            continue
        asset = db.get(MediaAsset, int(asset_id))
        if asset is None or asset.deleted_at is not None:
            continue
        if work.get("status") == "missing_media" and auto_download:
            content = db.get(ContentItem, int(work["content_id"]))
            if content is not None:
                from app.services import content_service

                content_service.ensure_download(db, content)
        elif work.get("status") == "need_transcribe" and auto_transcribe:
            try:
                register_workflow(db, asset.id, ["transcribe"], force=["transcribe"], commit=False)
            except WorkflowInputError as exc:
                work["error"] = str(exc)[:200]
                continue
            asset_service.mark_pending(db, asset, stage="transcribe", commit=False)


def _work_supplement_state(
    db: Session,
    work: dict,
    *,
    auto_transcribe: bool,
    auto_download: bool,
    active_download: set[int],
    active_transcribe: set[int],
) -> tuple[str, str]:
    """逐作品评估补料状态：返回 (ok|pending|failed, 错误说明)。"""
    asset_id = work.get("asset_id")
    asset = db.get(MediaAsset, int(asset_id)) if asset_id else None
    if asset is None or asset.deleted_at is not None:
        return "failed", "无可用素材记录"
    has_video = asset.download_status == "done" and bool((asset.video_file or "").strip())
    if not has_video:
        if asset.download_status == "error" and asset.id not in active_download:
            return "failed", (asset.error or "下载失败")[:200]
        if asset.download_status == "done":
            return "failed", "已下载但没有视频文件"
        if asset.id in active_download:
            return "pending", ""
        if not auto_download:
            return "failed", "视频未下载（未勾选自动下载）"
        return "failed", "下载任务不存在或已结束"
    transcript = db.scalar(select(Transcript).where(Transcript.asset_id == asset.id))
    if transcript is not None and (transcript.full_text or "").strip():
        return "ok", ""
    if asset.transcribe_status in ("done", "no_speech", "skipped"):
        return "ok", ""
    if asset.transcribe_status == "error" and asset.id not in active_transcribe:
        return "failed", (asset.error or "转录失败")[:200]
    if asset.id in active_transcribe:
        return "pending", ""
    if not auto_transcribe:
        # 用户明确不自动补转录：无转录也继续（工艺拆解只靠画面/声音，卡片会标盲区）。
        return "ok", ""
    if asset.transcribe_status in ("pending", "transcribing"):
        return "failed", "转录任务不存在或已结束"
    return "failed", "缺少转录且未启动转录"


def _maybe_advance_supplement(db: Session, run: CreatorDistillRun) -> bool:
    """检查视频轨 supplement 阶段是否全部落定；落定则推进到 craft 或标失败。

    幂等：可被多个补料任务结算钩子重复调用。**不提交**（由调用方的
    ``finalize_job`` 统一提交）。返回是否发生了状态推进。
    """
    if (
        run.track != TRACK_VIDEO
        or run.stage != "supplement"
        or run.status not in ("waiting", "queued")
    ):
        return False
    corpus = copy.deepcopy(run.corpus or {})
    works = corpus.get("works") or []
    opts = run.options or {}
    auto_transcribe = bool(opts.get("auto_transcribe", True))
    auto_download = bool(opts.get("auto_download_missing", False))
    active_download = _active_asset_ids(db, {"download"})
    active_transcribe = _active_asset_ids(db, {"transcribe"})

    pending = 0
    usable = 0
    for work in works:
        state, error = _work_supplement_state(
            db,
            work,
            auto_transcribe=auto_transcribe,
            auto_download=auto_download,
            active_download=active_download,
            active_transcribe=active_transcribe,
        )
        work.pop("error", None)
        if state == "ok":
            work["status"] = "ready"
            usable += 1
        elif state == "pending":
            pending += 1
        else:
            work["status"] = "failed"
            work["error"] = error
    counts = dict(corpus.get("counts") or {})
    counts["usable"] = usable
    corpus["counts"] = counts
    run.corpus = corpus

    if pending:
        update_progress(run, stage="supplement", message=f"等待补料完成：{pending} 条待处理")
        return False

    if usable < MIN_USABLE_WORKS:
        set_run_error(
            run,
            f"补料后可用作品仅 {usable} 条，少于 {MIN_USABLE_WORKS} 条，无法蒸馏",
            "insufficient_corpus",
        )
        update_progress(run, stage="supplement", message=run.error)
        events.publish(
            "creator_distill_status",
            {"run_id": run.id, "track": run.track, "status": "error", "stage": "supplement"},
            db=db,
        )
        return True

    run.stage = "craft"
    run.status = "queued"
    run.started_at = run.started_at or datetime.utcnow()
    update_progress(run, stage="craft", message="已入队视频工艺拆解", works_total=len(works))
    enqueue(
        db,
        "creator_distill_video",
        {"run_id": run.id, "phase": "craft", "cursor": "0"},
        priority=DISTILL_JOB_PRIORITY,
        commit=False,
    )
    events.publish(
        "creator_distill_status",
        {"run_id": run.id, "track": run.track, "status": "queued", "stage": "craft"},
        db=db,
    )
    return True


def start_run(
    db: Session,
    *,
    platform: str,
    author_id: str = "",
    author_name: str = "",
    track: str,
    options: dict | None = None,
) -> CreatorDistillRun:
    """启动一次蒸馏：校验模型/语料/活动 run → 建 run → 入队首阶段任务。

    失败抛 :class:`DistillInputError`（400）或 :class:`DistillConflictError`（409）。
    成功时已 commit（调用方无需再提交）。
    """
    track = normalize_track(track)
    if not (platform or "").strip():
        raise DistillInputError("缺少平台 platform")
    platform = platform.strip()
    opts = normalize_options(track, options)
    author = _resolve_author_key(platform, author_id, author_name)

    models = _model_readiness(db, track)
    if not models["ready"]:
        missing = [m["work_type"] for m in models["required"] if not m["usable"]]
        raise DistillConflictError(
            "model_not_configured",
            f"缺少可用的模型分配（{', '.join(missing)}），请先到「模型接入」配置并启用对应模型",
        )
    existing = _active_run(db, platform, author["key"], track)
    if existing is not None:
        raise DistillConflictError(
            "active_run",
            f"该博主已有进行中的蒸馏任务（#{existing.id}，状态 {existing.status}）",
            run_id=existing.id,
        )
    corpus = _resolve_corpus(db, track, platform, author, opts)
    if int((corpus.get("counts") or {}).get("selected") or 0) < 1:
        raise DistillConflictError(
            "empty_corpus", "没有可处理的语料：至少需要 1 条可用作品才能启动蒸馏"
        )
    prior = _last_done_run(db, platform, author["key"], track)

    run = CreatorDistillRun(
        platform=platform,
        author_id=author["key"],
        author_name=corpus.get("author_name") or author["author_name"],
        track=track,
        status="queued",
        stage="",
        options=opts,
        corpus=corpus,
        progress={},
        validation={},
        error="",
        model="",
        usage={},
        contract_version=_TRACK_CONTRACT_VERSION[track],
        produced_by="platform",
        corpus_hash=corpus.get("corpus_hash") or "",
        parent_run_id=prior.id if prior is not None else None,
        prior_snapshot=_prior_snapshot(prior) if prior is not None else None,
    )
    db.add(run)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise DistillConflictError(
            "active_run", "该博主已有进行中的蒸馏任务，请刷新后重试"
        ) from exc

    works = corpus.get("works") or []
    if track == TRACK_ARTICLE:
        run.stage = "card"
        update_progress(run, stage="card", message="已入队文章卡片阶段", works_total=len(works))
        enqueue(
            db,
            "creator_distill_article",
            {"run_id": run.id, "phase": "card", "cursor": "0"},
            priority=DISTILL_JOB_PRIORITY,
            commit=False,
        )
        events.publish(
            "creator_distill_status",
            {"run_id": run.id, "track": track, "status": "queued", "stage": "card"},
            db=db,
        )
    else:
        need_supplement = any(
            (w.get("status") == "need_transcribe" and opts["auto_transcribe"])
            or (w.get("status") == "missing_media" and opts["auto_download_missing"])
            for w in works
        )
        if need_supplement:
            run.stage = "supplement"
            run.status = "waiting"
            _queue_video_supplement(db, works, opts)
            run.corpus = corpus
            update_progress(run, stage="supplement", message="等待补料（转录/下载）", works_total=len(works))
            events.publish(
                "creator_distill_status",
                {"run_id": run.id, "track": track, "status": "waiting", "stage": "supplement"},
                db=db,
            )
            _maybe_advance_supplement(db, run)
        else:
            run.stage = "craft"
            update_progress(run, stage="craft", message="已入队视频工艺拆解", works_total=len(works))
            enqueue(
                db,
                "creator_distill_video",
                {"run_id": run.id, "phase": "craft", "cursor": "0"},
                priority=DISTILL_JOB_PRIORITY,
                commit=False,
            )
            events.publish(
                "creator_distill_status",
                {"run_id": run.id, "track": track, "status": "queued", "stage": "craft"},
                db=db,
            )

    db.commit()
    db.refresh(run)
    return run


def cancel_run(db: Session, run: CreatorDistillRun) -> CreatorDistillRun:
    """协作式取消：只改运行状态，不删队列任务（handler 每个单元开始前自查）。"""
    locked = lock_run(db, run.id)
    if locked is None:
        raise DistillConflictError("not_active", "任务不存在，无法取消")
    if locked.status not in ACTIVE_RUN_STATUSES_SET:
        raise DistillConflictError(
            "not_active", f"任务当前状态为 {locked.status}，无法取消"
        )
    locked.status = "cancelled"
    locked.error = ""
    locked.finished_at = datetime.utcnow()
    update_progress(locked, message="已取消")
    events.publish(
        "creator_distill_status",
        {"run_id": locked.id, "track": locked.track, "status": "cancelled", "stage": locked.stage or ""},
        db=db,
    )
    db.commit()
    db.refresh(locked)
    return locked


# ------------------------------------------------------------------ 队列钩子


def on_distill_job_terminal(db: Session, job: JobQueue, *, error: str = "") -> None:
    """``creator_distill`` 钩子：蒸馏任务终态失败时把 active run 置 error。

    由 ``finalize_job`` 在结算事务内调用，**不得自行 commit**。
    """
    payload = dict(getattr(job, "payload", None) or {})
    run_id = payload.get("run_id")
    if run_id is None:
        return
    try:
        run = db.get(CreatorDistillRun, int(run_id))
    except (TypeError, ValueError):
        return
    if run is None or run.status not in ACTIVE_RUN_STATUSES_SET:
        return
    message = (error or "蒸馏任务终态失败").strip()[:1000]
    run.status = "error"
    run.error = message
    run.finished_at = datetime.utcnow()
    update_progress(run, message=message[:300])
    events.publish(
        "creator_distill_status",
        {
            "run_id": run.id,
            "track": run.track,
            "status": "error",
            "stage": run.stage or "",
            "error": message[:300],
        },
        db=db,
    )


def on_supplement_job_finished(db: Session, job_type: str, payload: dict) -> None:
    """``creator_distill_supplement`` 钩子：补料任务结束（成功或终态失败）后推进 run。

    幂等：按 payload 的 ``asset_id`` 找内容，扫描仍处 supplement 阶段的视频 run，
    命中语料则重新评估补料状态。由 ``finalize_job`` 调用，**不得自行 commit**。
    """
    if job_type not in ("download", "transcribe"):
        return
    if not isinstance(payload, dict):
        return
    asset_id = payload.get("asset_id")
    if asset_id is None:
        return
    try:
        asset = db.get(MediaAsset, int(asset_id))
    except (TypeError, ValueError):
        return
    if asset is None:
        return
    content_id = asset.content_id
    runs = list(
        db.scalars(
            select(CreatorDistillRun).where(
                CreatorDistillRun.track == TRACK_VIDEO,
                CreatorDistillRun.stage == "supplement",
                CreatorDistillRun.status == "waiting",
            )
        ).all()
    )
    for run in runs:
        works = (run.corpus or {}).get("works") or []
        matched = False
        for work in works:
            if not isinstance(work, dict):
                continue
            if work.get("content_id") is not None and int(work["content_id"]) == int(content_id):
                matched = True
                break
            if work.get("asset_id") is not None and int(work["asset_id"]) == int(asset.id):
                matched = True
                break
        if matched:
            _maybe_advance_supplement(db, run)


# ------------------------------------------------------------------ 序列化


def run_summary(run: CreatorDistillRun) -> dict:
    corpus = run.corpus or {}
    return {
        "id": run.id,
        "platform": run.platform,
        "author_id": run.author_id,
        "author_name": run.author_name or "",
        "track": run.track,
        "status": run.status,
        "stage": run.stage or "",
        "progress": public_progress(run.progress),
        "error": run.error or "",
        "contract_version": run.contract_version or "",
        "produced_by": run.produced_by or "platform",
        "model": run.model or "",
        "corpus_hash": run.corpus_hash or "",
        "parent_run_id": run.parent_run_id,
        "counts": dict(corpus.get("counts") or {}),
        "window": dict(corpus.get("window") or {}),
        "has_report": bool(run.report),
        "created_at": _iso(run.created_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "updated_at": _iso(run.updated_at),
    }


def run_detail(run: CreatorDistillRun) -> dict:
    summary = run_summary(run)
    validation = dict(run.validation or {})
    summary.update(
        {
            "options": dict(run.options or {}),
            "corpus": dict(run.corpus or {}),
            "validation": validation,
            "report": run.report if isinstance(run.report, dict) else None,
            "usage": dict(run.usage or {}),
            "diff": validation.get("diff"),
            "prior_snapshot": run.prior_snapshot if isinstance(run.prior_snapshot, dict) else None,
        }
    )
    return summary
