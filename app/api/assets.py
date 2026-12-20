"""素材库 API（P2/P3/P5/P6 共用）。

- 列表：全维度筛选（平台/作者/状态/来源）。
- 详情：元数据 + 文件位置 + 转录 + 分析。
- 入队：转录 / 分析。
- 批量导出：md / json。
"""


import json
import mimetypes
import os
import threading
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.responses import StreamingResponse
from pydantic import BaseModel, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import events, security
from app.core.authz import Action, require
from app.core.archive_avatar import ArchiveAvatarInvalid, resolve_archive_avatar
from app.core.queue import enqueue
from app.core import storage
from app.core.egress import EgressContentTypeBlocked, is_public_image_url
from app.db import get_db
from app.domain.transcription import is_transcribe_content_skip
from app.domain.workflow import SKIP_REASON_NOT_VIDEO
from app import schemas
from app.services import asset_service
from app.services import queries
from app.models import (
    AnalysisResult,
    Comment,
    ContentItem,
    ContentMetricSnapshot,
    MediaAsset,
    PipelineStep,
    Transcript,
    VideoUnderstanding,
    ViralBreakdown,
    StorageRoot,
)

router = APIRouter(prefix="/api", tags=["assets"])


def _ai_schedule_hold(db: Session) -> dict:
    """入队 AI 任务时，若当前不在运行时段，返回给前端的等待信息。"""
    from app.core.ai_schedule import ai_schedule_status, get_ai_schedule

    status = ai_schedule_status(get_ai_schedule(db))
    return {
        "ai_schedule_held": not status["is_open"],
        "ai_next_open_at": status.get("next_open_at"),
    }


def _step_skip_out(
    db: Session,
    asset: MediaAsset,
    result,
    step: str,
    *,
    stage: str,
    preserve_no_speech: bool = False,
) -> dict | None:
    """把「平台明确跳过某一步」如实回给前端，并把素材状态与步骤对齐。

    写 ``status="pending"`` 的前提是**真的排进队列**了。跳过的情形下写 pending，
    界面就会显示「排队中」直到用户永远等下去——NAS 上实测过 277 条这种。
    """
    if step not in result.skipped_steps:
        return None
    from app.services.understand_dispatch import Decision, SKIP, setup_hint

    row = db.scalar(
        select(PipelineStep)
        .where(PipelineStep.run_id == result.run.id, PipelineStep.step == step)
        .limit(1)
    )
    reason = (row.skip_reason if row is not None else "") or "skipped"
    slot = "video_understanding" if step == "understand_video" else ""
    # 转录的「无人声」是内容事实（no_speech），不能被通用的 skipped 覆盖。
    if not (preserve_no_speech and is_transcribe_content_skip(reason)):
        asset_service.mark_skipped(db, asset, stage=stage, commit=False)
    return {"skipped": reason, "hint": setup_hint(db, Decision(SKIP, reason, slot))}


def _understand_skip_out(db: Session, asset: MediaAsset, result) -> dict | None:
    """把「平台跳过了理解」如实回给前端，并把素材状态标成 ``skipped``。"""
    return _step_skip_out(db, asset, result, "understand_video", stage="understand")


# 导出格式全集。**加新格式只改这一处**：``ExportRequest`` 校验它，
# ``mcp_server`` 的工具描述也照它写。
EXPORT_FORMATS = ("md", "json", "breakdown")


class ExportRequest(BaseModel):
    asset_ids: list[int]
    # md / json：原有的「转录+摘要」导出。
    # breakdown：新增——「互动数据 + 爆款拆解结论 + 评论依据」的完整报告。
    # 用**新增枚举值**而不是改 md 的内容：md 是既有契约（前端导出按钮、外部脚本
    # 都在用），往里面塞内容会让下游的解析和 diff 全部变样。
    format: str = "md"  # md / json / breakdown

    @field_validator("asset_ids")
    @classmethod
    def _bounded_asset_ids(cls, value: list[int]) -> list[int]:
        if len(value) > 500:
            raise ValueError("单次最多导出 500 条素材")
        return value

    @field_validator("format")
    @classmethod
    def _known_format(cls, value: str) -> str:
        # 这是**唯一**一份导出格式白名单。别处（如 ``api/skills.py``）应当直接
        # 复用本模型，而不是各写一份同构模型——那份重复曾把 breakdown 挡在
        # MCP 通道之外，且错误在转发链上看不见。
        if value not in EXPORT_FORMATS:
            raise ValueError(f"format 必须是 {' / '.join(EXPORT_FORMATS)}")
        return value


class ProcessRequest(BaseModel):
    tier: str  # basic（转录）/ advanced（视频理解）
    force_category: str | None = None
    use_cover: bool | None = None


class ReclassifyRequest(BaseModel):
    # 与 ProcessRequest 同样用 Pydantic 布尔归一（"false"/"0" -> False），避免裸 dict 的 bool() 误判。
    force_category: str | None = None
    use_cover: bool | None = None


class BreakdownRequest(BaseModel):
    # Pydantic 布尔归一（"false"/"0" -> False）；已 done 时 force=True 才重跑。
    force: bool = False


class AssetDeleteRequest(BaseModel):
    reason: str = ""


_VIDEO_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}


def _guess_media_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in _VIDEO_TYPES:
        return _VIDEO_TYPES[ext]
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def _parse_range(header: str, file_size: int) -> tuple[int, int] | None:
    """解析 `Range: bytes=start-end`；不合法返回 None（忽略 Range 全量返回）。"""
    if not header or not header.startswith("bytes="):
        return None
    spec = header[len("bytes=") :].split(",")[0].strip()
    start_s, _, end_s = spec.partition("-")
    try:
        if start_s == "":
            # 后缀范围 bytes=-N
            length = int(end_s)
            if length <= 0:
                return None
            start = max(0, file_size - length)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
    except ValueError:
        return None
    if start > end or start >= file_size:
        return None
    return start, min(end, file_size - 1)


def _iter_file(path: str, start: int, end: int, chunk: int = 1024 * 256):
    with open(path, "rb") as fh:
        fh.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            data = fh.read(min(chunk, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def _range_file_response(path: str, request: Request, media_type: str):
    """支持 Range 的文件响应：视频可拖动进度条，不把整段视频读进内存。"""
    file_size = storage.file_size(path)
    range_header = request.headers.get("range")
    rng = _parse_range(range_header, file_size) if range_header else None
    if rng is None:
        return FileResponse(path, media_type=media_type, headers={"Accept-Ranges": "bytes"})
    start, end = rng
    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
    }
    return StreamingResponse(
        _iter_file(path, start, end),
        status_code=206,
        media_type=media_type,
        headers=headers,
    )


def _latest_metric(db: Session, content_id: int) -> ContentMetricSnapshot | None:
    return queries.latest_snapshots(db, [content_id]).get(content_id)


def _latest_metrics(db: Session, content_ids: list[int]) -> dict[int, ContentMetricSnapshot]:
    """最新快照批量加载（共享查询层，固定 1 条 SQL）。"""
    return queries.latest_snapshots(db, content_ids)


def _live_asset_or_404(db: Session, asset_id: int) -> MediaAsset:
    """Return a visible asset or raise 404; soft-deleted rows are not addressable."""
    from app.services.storage_lifecycle import get_live_asset

    asset = get_live_asset(db, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    return asset


def _content_type_of(content: ContentItem | None) -> str:
    """内容类型；缺失数据按历史默认 ``video`` 处理，与工作流引擎同一口径。"""
    if content is None:
        return "video"
    value = (content.content_type or "video").strip().lower()
    return value or "video"


def _is_video_content(content: ContentItem | None) -> bool:
    return _content_type_of(content) == "video"


def _non_video_transcribe_out(db: Session, asset: MediaAsset) -> dict:
    """非视频内容没有可转录的音视频：不建任务，也不覆盖已有的正文转录。

    文章导入时正文就写在 ``Transcript`` 且 ``transcribe_status=done``；过去
    手动「重新转录」会强制重跑 workflow，把完成步骤重置成 ``not_video``，
    素材状态随之从 done 变成 skipped，阅读页的正文看起来像被清掉了。这里把
    「内容不是视频」作为终态直接回答，并顺手修复历史上被误标成 skipped、
    但实际已有正文的行。
    """
    from app.services.understand_dispatch import Decision, SKIP, setup_hint

    if not _is_video_content(db.get(ContentItem, asset.content_id)):
        transcript = db.scalar(
            select(Transcript).where(Transcript.asset_id == asset.id).limit(1)
        )
        has_text = transcript is not None and bool((transcript.full_text or "").strip())
        if asset.transcribe_status == "done":
            pass
        elif has_text:
            asset_service.mark_done(db, asset, stage="transcribe", commit=False)
            # 文本类内容的正文已经保存在 Transcript 里，等价于「内容已就绪」；
            # 历史上被下载按钮误标成 skipped 的正文素材顺手补回 done。
            if asset.download_status in ("skipped", "pending", ""):
                asset_service.mark_done(db, asset, stage="download", commit=False)
            events.publish(
                "asset_status", {"asset_id": asset.id, "transcribe": "done"}, db=db
            )
            db.commit()
        elif asset.transcribe_status != "no_speech":
            asset_service.mark_skipped(db, asset, stage="transcribe", commit=False)
            asset.error = ""
            events.publish(
                "asset_status", {"asset_id": asset.id, "transcribe": "skipped"}, db=db
            )
            db.commit()
    return {
        "job_id": None,
        "run_id": None,
        "skipped": SKIP_REASON_NOT_VIDEO,
        "hint": setup_hint(db, Decision(SKIP, SKIP_REASON_NOT_VIDEO)),
    }


@router.get(
    "/assets",
    response_model=list[schemas.AssetCard],
    responses={200: {"headers": {"X-Total-Count": {"schema": {"type": "integer"}}}}},
    dependencies=[Depends(require(Action.ASSET_READ))],
)
def list_assets(
    response: Response,
    db: Session = Depends(get_db),
    platform: str | None = None,
    account_id: int | None = None,
    author_id: str | None = None,
    content_type: str | None = None,
    category: str | None = None,
    download_status: str | None = None,
    transcribe_status: str | None = None,
    source_kind: str | None = None,
    sort: str = Query("latest", pattern="^(latest|published_at|synced_at|like_count)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    stmt = select(MediaAsset, ContentItem).join(ContentItem, MediaAsset.content_id == ContentItem.id)
    stmt = stmt.where(MediaAsset.deleted_at.is_(None))
    if platform:
        stmt = stmt.where(ContentItem.platform == platform)
    if account_id is not None:
        stmt = stmt.where(ContentItem.account_id == account_id)
    if author_id:
        stmt = stmt.where(ContentItem.author_id == author_id)
    if content_type:
        stmt = stmt.where(ContentItem.content_type == content_type)
    if category:
        stmt = stmt.where(ContentItem.auto_category == category)
    if source_kind:
        stmt = stmt.where(ContentItem.source_kind == source_kind)
    if download_status:
        stmt = stmt.where(MediaAsset.download_status == download_status)
    if transcribe_status:
        stmt = stmt.where(MediaAsset.transcribe_status == transcribe_status)
    # 排序（全部倒序）：默认「最新」（本地入库顺序），另可选发布时间 / 同步时间 / 点赞数。
    if sort == "published_at":
        stmt = stmt.order_by(ContentItem.published_at.desc().nullslast(), MediaAsset.id.desc())
    elif sort == "synced_at":
        stmt = stmt.order_by(MediaAsset.updated_at.desc(), MediaAsset.id.desc())
    elif sort == "like_count":
        # 点赞数取该内容最新一条指标快照（每条内容存多行趋势），用相关子查询。
        latest_like = (
            select(ContentMetricSnapshot.like)
            .where(ContentMetricSnapshot.content_id == ContentItem.id)
            .order_by(ContentMetricSnapshot.captured_at.desc())
            .limit(1)
            .correlate(ContentItem)
            .scalar_subquery()
        )
        stmt = stmt.order_by(latest_like.desc().nullslast(), MediaAsset.id.desc())
    else:  # latest：本次入库顺序（默认）
        stmt = stmt.order_by(MediaAsset.id.desc())
    # Keep the array body for existing Skills/HTTP clients, and expose the true
    # filtered count in a header so "共 N 条" is not the current page length.
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    response.headers["X-Total-Count"] = str(total)
    stmt = stmt.limit(limit).offset(offset)
    rows = db.execute(stmt).all()
    return build_asset_cards(db, rows)


def build_asset_cards(db: Session, rows: list[tuple[MediaAsset, ContentItem]]) -> list[dict]:
    """把 ``(MediaAsset, ContentItem)`` 行组装成列表页卡片。

    抽成函数是为了让语义检索复用同一份组装逻辑：搜出来的结果必须和普通列表
    长得一模一样（同一张卡片、同样的封面/指标/状态），否则用户会在两个入口
    看到两种素材。任何新增的卡片字段只改这一处。
    """
    # 作者头像/主页：统一走 creator_profile（关注博主资料也写在这里，只此一处）
    from app.models import CreatorProfile

    authors = {(c.platform, c.author_id) for _a, c in rows if c.author_id}
    author_meta: dict[tuple[str, str], dict] = {}
    if authors:
        for cp in db.scalars(
            select(CreatorProfile).where(
                CreatorProfile.author_id.in_([aid for _p, aid in authors])
            )
        ).all():
            author_meta.setdefault(
                (cp.platform, cp.author_id),
                {
                    "avatar": cp.avatar,
                    "avatar_url": f"/api/media/avatars/{cp.id}" if cp.avatar else "",
                    "home_url": cp.homepage_url,
                    "name": cp.author_name,
                },
            )

    out = []
    metrics = _latest_metrics(db, [content.id for _asset, content in rows])
    # File sizes are resolved from the per-root file index once, not by
    # resolving the storage root and stat-ing a file for every row.
    size_map = storage.sizes_for_assets(db, [asset for asset, _content in rows])
    all_roots = db.scalars(select(StorageRoot).order_by(StorageRoot.id)).all()
    roots = {root.id: root.path for root in all_roots}
    default_root = next((root.path for root in all_roots if root.is_default), None)
    for asset, content in rows:
        metric = metrics.get(content.id)
        root_path = roots.get(asset.storage_root_id) if asset.storage_root_id is not None else None
        if root_path is None:
            root_path = default_root
        try:
            video_path = (
                storage.resolve_asset_file_path(
                    storage.join_root(root_path, asset.relative_path or ""),
                    asset.video_file,
                    label="视频文件名",
                )
                if root_path and asset.video_file
                else ""
            )
        except ValueError:
            video_path = ""
        has_file = bool(video_path) and os.path.isfile(video_path)
        size_bytes = size_map.get(asset.id, 0)
        meta = author_meta.get((content.platform, content.author_id), {})
        out.append(
            {
                "asset_id": asset.id,
                "content_id": content.id,
                "platform": content.platform,
                "account_id": content.account_id,
                "content_type": content.content_type or "video",
                "title": content.title,
                "author_name": content.author_name,
                "author_id": content.author_id,
                "author_avatar": meta.get("avatar", ""),
                "author_avatar_url": meta.get("avatar_url", ""),
                "author_home_url": meta.get("home_url", ""),
                # 归档导入的素材没有 CDN cover_url，只有本地封面缓存；老前端
                # （v1.0.2 及以前）只看 cover_url 是否非空来决定渲不渲染 <img>，
                # 所以这里给个非空哨兵值让它照样渲染（真实地址由 /cover 代理按
                # asset_id 拼，与 cover_url 内容无关）。
                "cover_url": content.cover_url
                or (f"/api/assets/{asset.id}/cover" if _has_cached_cover(asset.id) else ""),
                # 新前端直接看这个：CDN 地址或本地缓存任一存在即为 true。
                # Only render <img> for a URL that passes the same SSRF policy
                # used by the proxy; otherwise the browser logs a failed 422
                # resource even though the UI would fall back to a placeholder.
                "cover_allowed": bool(content.cover_url) and is_public_image_url(content.cover_url),
                "has_cover": (bool(content.cover_url) and is_public_image_url(content.cover_url)) or _has_cached_cover(asset.id),
                "url": content.url,
                "published_at": content.published_at.isoformat() if content.published_at else None,
                # 同步时间＝本地入库时间（含落盘），与「发布时间」区分
                "created_at": content.created_at.isoformat() if content.created_at else None,
                "synced_at": asset.updated_at.isoformat() if asset.updated_at else None,
                "duration_sec": content.duration_sec or 0,
                "auto_category": content.auto_category or "",
                "category_confidence": content.category_confidence or 0,
                "source_kind": content.source_kind or "",
                "size_bytes": size_bytes,
                # 视频可播放＝本地文件确实存在；文章走正文接口
                "playable": has_file,
                "tier": asset.process_tier or "",
                "download_status": asset.download_status,
                # 失败原因：列表页也要能看到"为什么失败"，否则只有一个"失败"标签没法排查。
                "error": asset.error or "",
                "transcribe_status": asset.transcribe_status,
                "analyze_status": asset.analyze_status,
                "understand_status": asset.understand_status,
                "metrics": {
                    "play": metric.play if metric else None,
                    "like": metric.like if metric else None,
                    "comment": metric.comment if metric else None,
                    "favorite": metric.favorite if metric else None,
                    "share": metric.share if metric else None,
                }
                if metric
                else None,
            }
        )
    return out


@router.get("/assets/{asset_id}", response_model=schemas.AssetDetail, dependencies=[Depends(require(Action.ASSET_READ))])
def get_asset(asset_id: int, db: Session = Depends(get_db)):
    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    transcript = db.scalar(select(Transcript).where(Transcript.asset_id == asset_id))
    analysis = db.scalar(select(AnalysisResult).where(AnalysisResult.asset_id == asset_id))
    metric = _latest_metric(db, content.id) if content else None
    return {
        "asset_id": asset.id,
        "content": {
            "id": content.id,
            "platform": content.platform,
            "content_type": _content_type_of(content),
            "title": content.title,
            "author_name": content.author_name,
            "author_id": content.author_id,
            "url": content.url,
            "published_at": content.published_at.isoformat() if content.published_at else None,
        }
        if content
        else None,
        "file": {
            "relative_path": asset.relative_path,
            "video_file": asset.video_file,
            "audio_file": asset.audio_file,
            # 保留字段名以兼容已有客户端，但只返回相对的素材目录；API 永不返回服务器绝对路径。
            "full_dir": asset.relative_path,
        },
        "status": {
            "download": asset.download_status,
            "transcribe": asset.transcribe_status,
            "analyze": asset.analyze_status,
            "tier": asset.process_tier,
            "understand": asset.understand_status,
            "error": asset.error,
        },
        "metrics": {
            "play": metric.play if metric else None,
            "like": metric.like if metric else None,
            "comment": metric.comment if metric else None,
            "favorite": metric.favorite if metric else None,
            "share": metric.share if metric else None,
        }
        if metric
        else None,
        "transcript": {
            "language": transcript.language,
            "model": transcript.model,
            "segments": transcript.segments,
            "full_text": transcript.full_text,
        }
        if transcript
        else None,
        "analysis": {
            "summary": analysis.summary,
            "tags": analysis.tags,
            "model": analysis.model,
        }
        if analysis
        else None,
    }


@router.get("/assets/{asset_id}/model-calls", response_model=list[schemas.AssetModelCallOut], dependencies=[Depends(require(Action.ASSET_READ))])
def get_asset_model_calls(asset_id: int, db: Session = Depends(get_db)):
    """素材详情里的模型调用审计：按 attempt_group 展示主备尝试。"""
    from app.models import ModelCallAttempt

    _live_asset_or_404(db, asset_id)
    rows = db.scalars(
        select(ModelCallAttempt)
        .where(ModelCallAttempt.asset_id == asset_id)
        .order_by(ModelCallAttempt.id.desc())
    ).all()
    return [
        {
            "id": row.id,
            "attempt_group_id": row.attempt_group_id,
            "work_type": row.work_type,
            "operation": row.operation,
            "role": row.role,
            "provider_name": row.provider_name,
            "model_id": row.model_id,
            "model_key": row.model_key,
            "status": row.status,
            "error_class": row.error_class,
            "error_message": row.error_message,
            "http_status": row.http_status,
            "duration_ms": row.duration_ms,
            "usage": row.usage or {},
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        }
        for row in rows
    ]


@router.delete("/assets/{asset_id}", status_code=202, response_model=schemas.AssetDeleteOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def delete_asset(asset_id: int, body: AssetDeleteRequest | None = None, db: Session = Depends(get_db)):
    """管理员删除素材：先软删除，worker 清理文件后再物理删除。"""
    from app.services.storage_lifecycle import request_asset_deletion

    try:
        _asset, audit, job = request_asset_deletion(
            db,
            asset_id,
            actor="admin",
            reason=(body.reason if body else ""),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="素材不存在或已删除") from exc
    return {"ok": True, "asset_id": asset_id, "audit_id": audit.id, "job_id": job.id, "status": "pending"}


@router.get("/assets/{asset_id}/media", dependencies=[Depends(require(Action.ASSET_READ))])
def stream_media(asset_id: int, request: Request, db: Session = Depends(get_db)):
    """视频流式播放：支持 HTTP Range（拖动进度条），未下载则 404。

    只服务 storage_root 内的本机文件；不暴露任何绝对路径。
    鉴权走全局 require_admin，它同时接受 Authorization 头与会话 Cookie
    （``<video>`` 标签无法自定义请求头，只能靠 Cookie）。
    """
    asset = _live_asset_or_404(db, asset_id)
    path = storage.resolve_asset_file(db, asset)
    if not path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="本地没有可播放的视频文件")
    media_type = _guess_media_type(path)
    # 视频流可能持续几分钟；先释放查询会话再返回，否则请求级会话的事务会一直
    # 挂到流结束（idle in transaction）。
    db.close()
    resp = _range_file_response(path, request, media_type)
    # 私有内容，禁止代理缓存
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


_cover_cache_ready: set[str] = set()
_cover_cache_lock = threading.Lock()


def _cover_cache_dir():
    """封面缓存目录：落在 data_dir 下（不进 git，可随时重建）。

    路径统一由 ``StoragePaths.current()`` 给出，不再各处手拼 data_dir。
    目录只在进程内首次访问某个路径时创建一次：列表页每行都要 ``_has_cached_cover``，
    每行一次 ``mkdir`` 等于每页几十次无意义的系统调用。
    """
    from app.core.workspace import StoragePaths

    path = StoragePaths.current().cover_cache
    key = str(path)
    if key not in _cover_cache_ready:
        with _cover_cache_lock:
            if key not in _cover_cache_ready:
                path.mkdir(parents=True, exist_ok=True)
                _cover_cache_ready.add(key)
    return path


def _has_cached_cover(asset_id: int) -> bool:
    """本地封面缓存是否存在（只查 meta，不读图片）。

    归档导入的素材没有 CDN cover_url，封面只在本地缓存里；前端要据此决定是否渲染
    <img>，否则会把有封面的素材也画成占位符。
    """
    try:
        return (_cover_cache_dir() / f"{asset_id}.json").exists()
    except OSError:
        return False


def _read_cached_cover(asset_id: int) -> tuple[str, bytes] | None:
    meta = _cover_cache_dir() / f"{asset_id}.json"
    if not meta.exists():
        return None
    try:
        data = json.loads(meta.read_text("utf-8"))
        body = (_cover_cache_dir() / data["file"]).read_bytes()
        # Validate pre-existing cache entries too; older builds only trusted
        # the remote Content-Type and may have cached HTML/SVG bytes.
        # ``EgressContentTypeBlocked`` 必须在**模块级**导入：写在 try 里，下面那个
        # ``except`` 子句求值时它还是个未绑定的局部名，于是每次走到这里都
        # ``UnboundLocalError`` → 有封面缓存的素材全部 500。
        from app.core.egress import validate_image_bytes

        return validate_image_bytes(
            body, str(data.get("type") or ""), allow_missing_type=True
        ), body
    except (OSError, ValueError, KeyError, EgressContentTypeBlocked):
        return None


def _write_cached_cover(asset_id: int, ctype: str, body: bytes) -> None:
    """增强项：写缓存失败不影响本次响应。"""
    try:
        name = f"{asset_id}.bin"
        (_cover_cache_dir() / name).write_bytes(body)
        (_cover_cache_dir() / f"{asset_id}.json").write_text(
            json.dumps({"file": name, "type": ctype}), "utf-8"
        )
    except OSError:
        pass


def _read_article_image_cache(asset_id: int, index: int, source: str) -> tuple[str, bytes] | None:
    from app.core import media_cache

    return media_cache.read("article", asset_id, index, source)


def _write_article_image_cache(asset_id: int, index: int, source: str, ctype: str, body: bytes) -> None:
    from app.core import media_cache

    media_cache.write("article", asset_id, index, source, content_type=ctype, body=body)


@router.get("/assets/{asset_id}/cover", dependencies=[Depends(require(Action.ASSET_READ))])
async def proxy_cover(asset_id: int, db: Session = Depends(get_db)):
    """封面图代理：服务端带 Referer/UA 拉取后回传，避免前端直连被签名/防盗链卡住。

    抖音封面是**带 sign 的 CDN 地址会过期**，B站封面也有防盗链（缺 Referer 直接 403）。
    照抄抖小云把封面落到本地；web 场景下用服务端代理等效解决：浏览器只请求我们的
    /api/assets/{id}/cover，由服务端补 Referer 去取，过期/失效时也有明确回退。
    """
    from app.core.egress import EgressBlocked, EgressContentTypeBlocked, fetch_image

    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    url = (content.cover_url if content else "") or ""
    # 本地缓存优先：导入的归档素材没有 CDN cover_url，但有本地海报缓存。
    cached = _read_cached_cover(asset_id)
    if cached is not None:
        ctype, body = cached
        return StreamingResponse(
            iter([body]),
            media_type=ctype,
            headers={"Cache-Control": "private, max-age=86400"},
        )
    if not url:
        raise HTTPException(status_code=404, detail="该素材没有封面")
    platform = content.platform if content else ""
    referer = "https://www.douyin.com/" if platform == "douyin" else "https://www.bilibili.com/"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": referer,
    }
    # 说明：封面 CDN **不带 Cookie**（公开图片地址），不构成"账号被封"的风险，
    # 因此不走 API 限速桶（否则 5 秒/张会把素材页拖垮）。真正的风险是"每次翻页都
    # 重打一遍 CDN" —— 用本地缓存解决：每张封面只在首次请求时取一次。
    try:
        image = await fetch_image(url, purpose="cover", platform=platform, headers=headers, timeout=20)
    except EgressContentTypeBlocked as exc:
        raise HTTPException(status_code=422, detail=f"封面内容不是图片: {exc}") from exc
    except EgressBlocked as exc:
        raise HTTPException(status_code=422, detail=f"封面地址不允许访问: {exc}") from exc
    except OSError as exc:
        raise HTTPException(status_code=502, detail=f"封面获取失败: {exc}") from exc
    if image.status_code != 200 or not image.content:
        raise HTTPException(status_code=502, detail=f"封面获取失败：HTTP {image.status_code}")
    ctype = image.content_type
    _write_cached_cover(asset_id, ctype, image.content)
    return StreamingResponse(
        iter([image.content]),
        media_type=ctype,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/assets/{asset_id}/article", response_model=schemas.AssetArticle, dependencies=[Depends(require(Action.ASSET_READ))])
def get_article(asset_id: int, db: Session = Depends(get_db)):
    """文章正文：公众号等文本内容的阅读视图数据源。"""
    from bs4 import BeautifulSoup

    from app.modules.article_import import rewrite_article_images, sanitize_article_html

    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    transcript = db.scalar(select(Transcript).where(Transcript.asset_id == asset_id))
    extra = content.extra if content and isinstance(content.extra, dict) else {}
    raw_html = str(extra.get("html") or "")
    # 存量文章可能早于入库清洗；API 是所有客户端（页面、MCP、导出）的共同出口，
    # 不能只依赖前端 SafeHtml 兜底。
    soup = BeautifulSoup(raw_html, "html.parser") if raw_html else None
    safe_html = ""
    if soup is not None:
        sanitize_article_html(soup)
        rewrite_article_images(soup, asset_id=asset_id)
        safe_html = sanitize_article_html(soup)
    return {
        "asset_id": asset_id,
        "title": content.title if content else "",
        "author_name": content.author_name if content else "",
        "platform": content.platform if content else "",
        "url": content.url if content else "",
        "published_at": content.published_at.isoformat() if content and content.published_at else None,
        "cover_url": content.cover_url if content else "",
        "html": safe_html,
        "text": transcript.full_text if transcript else "",
    }


@router.get("/articles/{asset_id}/images/{index}", dependencies=[Depends(require(Action.ASSET_READ))])
async def get_article_image(
    asset_id: int, index: int, sig: str = "", exp: int = 0, db: Session = Depends(get_db)
):
    """Serve one article image through the SSRF-safe egress boundary."""
    from bs4 import BeautifulSoup

    from app.core.egress import EgressBlocked, EgressContentTypeBlocked, fetch_image
    from app.core.media_signature import verify_article_image_signature
    from app.modules.article_import import rewrite_article_images, sanitize_article_html

    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    if content is None:
        raise HTTPException(status_code=404, detail="文章不存在")
    extra = content.extra if isinstance(content.extra, dict) else {}
    source = ""
    soup = BeautifulSoup(str(extra.get("html") or ""), "html.parser")
    # Match the display pipeline exactly: unsafe attributes/tags are removed
    # before image indexes are assigned, so a malicious first image cannot shift
    # the signature of a later safe image.
    sanitize_article_html(soup)
    sources = rewrite_article_images(soup, asset_id=None)
    if 0 <= index < len(sources):
        source = sources[index]
    if not source or not verify_article_image_signature(
        asset_id, index, signature=sig, expires_at=exp
    ):
        raise HTTPException(status_code=404, detail="图片不存在")
    if source.startswith("/"):
        raise HTTPException(status_code=404, detail="图片不存在")
    cached = _read_article_image_cache(asset_id, index, source)
    if cached is not None:
        ctype, body = cached
        return StreamingResponse(iter([body]), media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})
    try:
        image = await fetch_image(source, purpose="article", platform=content.platform, timeout=20)
    except EgressContentTypeBlocked as exc:
        raise HTTPException(status_code=422, detail=f"文章图片内容不是图片: {exc}") from exc
    except EgressBlocked as exc:
        raise HTTPException(status_code=422, detail=f"文章图片地址不允许访问: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"文章图片获取失败: {exc}") from exc
    if image.status_code != 200 or not image.content:
        raise HTTPException(status_code=502, detail=f"文章图片获取失败：HTTP {image.status_code}")
    _write_article_image_cache(asset_id, index, source, image.content_type, image.content)
    return StreamingResponse(
        iter([image.content]),
        media_type=image.content_type,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/assets/{asset_id}/comments", response_model=schemas.AssetCommentPage, dependencies=[Depends(require(Action.ASSET_READ))])
def list_comments(
    asset_id: int,
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    asset = _live_asset_or_404(db, asset_id)
    base = select(Comment).where(Comment.content_id == asset.content_id)
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.scalars(
        base.order_by(Comment.like_count.desc(), Comment.id).limit(limit).offset(offset)
    ).all()
    return {
        "total": int(total or 0),
        "comments": [
            {
                "comment_id": c.comment_id,
                "nickname": c.nickname,
                "avatar": c.avatar,
                "content": c.content,
                "like_count": c.like_count,
                "ip_location": c.ip_location,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in rows
        ],
    }


@router.post("/assets/{asset_id}/transcribe", response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def enqueue_transcribe(asset_id: int, db: Session = Depends(get_db)):
    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    if content is not None and not _is_video_content(content):
        return _non_video_transcribe_out(db, asset)
    from app.services.workflow_engine import WorkflowInputError, register_workflow

    try:
        result = register_workflow(
            db, asset_id, ["transcribe"], force=["transcribe"], commit=False
        )
    except WorkflowInputError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    skipped = _step_skip_out(
        db, asset, result, "transcribe", stage="transcribe", preserve_no_speech=True
    )
    if result.queued_jobs and skipped is None:
        asset_service.mark_pending(db, asset, stage="transcribe", commit=False)
    db.commit()
    return {
        "job_id": result.queued_jobs[0] if result.queued_jobs else None,
        "run_id": result.run.id,
        **(skipped or {}),
    }


@router.post("/assets/{asset_id}/analyze", response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def enqueue_analyze(asset_id: int, db: Session = Depends(get_db)):
    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    if content is not None and not _is_video_content(content):
        transcript = db.scalar(
            select(Transcript).where(Transcript.asset_id == asset.id).limit(1)
        )
        if transcript is None or not (transcript.full_text or "").strip():
            # 非视频且没有正文（例如纯图片）：没有可做速览的文本，直接按
            # empty_transcript 终态回答，不让入口校验报「尚未下载」让人以为能补。
            from app.services.understand_dispatch import Decision, SKIP, setup_hint

            if asset.analyze_status != "done":
                asset_service.mark_skipped(db, asset, stage="analyze", commit=False)
                asset.error = ""
                events.publish(
                    "asset_status",
                    {"asset_id": asset_id, "analyze": "skipped"},
                    db=db,
                )
                db.commit()
            return {
                "job_id": None,
                "run_id": None,
                "skipped": "empty_transcript",
                "hint": setup_hint(db, Decision(SKIP, "empty_transcript")),
            }
    from app.services.workflow_engine import WorkflowInputError, register_workflow

    # 顺序不能反：先登记任务，成功排队后才把素材标成 pending。反过来写时，
    # 登记失败（409，比如素材未下载完）会把 pending 留在素材上永远没人清。
    try:
        result = register_workflow(
            db, asset_id, ["analyze"], force=["analyze"], commit=False
        )
    except WorkflowInputError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    skipped = _step_skip_out(db, asset, result, "analyze", stage="analyze")
    if result.queued_jobs and skipped is None:
        asset_service.mark_pending(db, asset, stage="analyze", commit=False)
    db.commit()
    return {
        "job_id": result.queued_jobs[0] if result.queued_jobs else None,
        "run_id": result.run.id,
        **(skipped or {}),
        **_ai_schedule_hold(db),
    }


@router.post("/assets/{asset_id}/download", response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def enqueue_download(asset_id: int, db: Session = Depends(get_db)):
    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    if content is None:
        raise HTTPException(status_code=404, detail="素材内容不存在")
    if not _is_video_content(content):
        # 文章等非视频内容没有可下载的视频本体：和 workflow 的 not_video 保持
        # 同一语义，不建必然失败的下载任务，也不把素材留在 pending。
        # 但文章导入时 download_status 已是 done（抓取即下载），不能因为用户
        # 误点重新下载就把 done 抹成 skipped。
        if asset.download_status not in ("done", "skipped"):
            asset.download_status = "skipped"
            asset.error = ""
            events.publish("asset_status", {"asset_id": asset_id, "download": "skipped"}, db=db)
            db.commit()
        from app.services.understand_dispatch import Decision, SKIP, setup_hint

        return {
            "job_id": None,
            "skipped": SKIP_REASON_NOT_VIDEO,
            "hint": setup_hint(db, Decision(SKIP, SKIP_REASON_NOT_VIDEO)),
        }
    if not (content.url or "").strip():
        raise HTTPException(status_code=409, detail="内容缺少可下载 URL")
    quality = "best"
    from app.models import Subscription

    sub = (
        db.get(Subscription, content.source_id)
        if content.source_kind == "subscription" and content.source_id
        else None
    )
    if sub is not None:
        quality = sub.download_quality
    job = enqueue(
        db,
        "download",
        {"asset_id": asset_id, "url": content.url, "quality": quality},
        commit=False,
    )
    # 先拿到 job（真正排进队列）再写 pending；写入与入队同一个事务提交。
    asset_service.mark_pending(db, asset, stage="download", commit=False)
    db.commit()
    return {"job_id": job.id}


@router.post("/assets/{asset_id}/refresh-metrics", response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def enqueue_refresh_metrics(asset_id: int, db: Session = Depends(get_db)):
    """按需刷新该素材的互动指标（worker 拉平台详情后写入新快照）。"""
    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    if content is None:
        raise HTTPException(status_code=404, detail="素材内容不存在")
    job = enqueue(db, "refresh_metrics", {"content_id": content.id})
    return {"job_id": job.id}


@router.get("/assets/{asset_id}/understanding", response_model=schemas.UnderstandingOut, dependencies=[Depends(require(Action.ASSET_READ))])
def get_understanding(asset_id: int, db: Session = Depends(get_db)):
    """高级档视频理解结果；尚未生成时返回 status=pending（含素材当前状态）。"""
    asset = _live_asset_or_404(db, asset_id)
    content = db.get(ContentItem, asset.content_id)
    is_video = _is_video_content(content)
    row = db.scalar(select(VideoUnderstanding).where(VideoUnderstanding.asset_id == asset_id))
    if row is None or (not is_video and row.status != "done"):
        from app.services.workflow_engine import public_status

        pipeline = public_status(db, asset_id)
        step = next(
            (s for s in ((pipeline or {}).get("steps") or []) if s["step"] == "understand_video"),
            None,
        )
        if not is_video:
            reason = (
                (step.get("skip_reason") or "")
                if step is not None and step["status"] == "skipped"
                else ""
            )
            return {
                "asset_id": asset_id,
                "status": "skipped",
                "skip_reason": reason or SKIP_REASON_NOT_VIDEO,
                "process_tier": asset.process_tier,
                "understand_status": asset.understand_status,
                "error": "",
            }
        status = "pending"
        skip_reason = ""
        error = asset.error or ""
        if step is not None and step["status"] == "skipped":
            status = "skipped"
            skip_reason = step.get("skip_reason") or ""
            error = ""
        elif asset.understand_status == "skipped":
            status = "skipped"
            skip_reason = (step.get("skip_reason") or "") if step is not None else ""
            error = ""
        elif asset.understand_status == "error":
            status = "error"
        return {
            "asset_id": asset_id,
            "status": status,
            "skip_reason": skip_reason,
            "process_tier": asset.process_tier,
            "understand_status": asset.understand_status,
            "error": error,
        }
    return {
        "asset_id": asset_id,
        "status": row.status,
        "process_tier": asset.process_tier,
        "understand_status": asset.understand_status,
        "skip_reason": "",
        "category": row.category,
        "category_confidence": row.category_confidence,
        "category_reason": row.category_reason,
        "low_confidence": row.low_confidence,
        "understanding_confidence": row.understanding_confidence,
        "evidence_class": row.evidence_class or "words",
        "signals": row.signals,
        "moments": row.moments or [],
        "chunk_count": row.chunk_count or 1,
        "chunk_plan": row.chunk_plan or [],
        "dimensions": row.dimensions,
        "summary": row.summary,
        "timeline": row.timeline,
        "model": row.model,
        "prompt_version": row.prompt_version,
        "usage": row.usage,
        "error": row.error or asset.error or "",
    }


_UNSET = object()


def _breakdown_payload(db: Session, row: ViralBreakdown, *, claim=_UNSET) -> dict:
    """把 ViralBreakdown 行序列化为 API 响应（含报告全部字段与认领状态）。

    历史/外部数据里的 sections 可能是旧形状或坏类型（MOD7）：读出时先经
    ``normalize_sections`` 归一，坏数据保留在 ``raw`` 扩展位而不是让端点 500。
    """
    from app.core.breakdown_contract import normalize_sections

    raw_sections = row.sections if isinstance(row.sections, dict) else {}
    sections = normalize_sections(raw_sections)
    if "hook_matches" in raw_sections:
        sections["hook_matches"] = (
            raw_sections["hook_matches"] if isinstance(raw_sections["hook_matches"], list) else []
        )
    if not isinstance(row.sections, dict) and row.sections not in (None, "", {}):
        # 整块 sections 是坏类型（字符串/数组/数字）时也别丢原文。
        sections["raw"] = row.sections
    return {
        "asset_id": row.asset_id,
        "status": row.status,
        "score": row.score,
        "verdict": row.verdict,
        "sections": sections,
        "comment_insights": row.comment_insights if isinstance(row.comment_insights, dict) else {},
        "data_context": row.data_context if isinstance(row.data_context, dict) else {},
        "understanding_available": row.understanding_available,
        "model": row.model,
        "prompt_version": row.prompt_version,
        "usage": row.usage if isinstance(row.usage, dict) else {},
        "error": row.error or "",
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "produced_by": row.produced_by or "",
        "contract_version": row.contract_version or "",
        # 认领信息：让前端能显示「已被谁接管、剩余多久」，而不必另调一个接口。
        "claim": _claim_view(db, row.asset_id) if claim is _UNSET else claim,
    }


def _claim_view(db: Session, asset_id: int) -> dict | None:
    """当前认领状态（无人认领返回 None）。

    前端拿到它就能说清「等待外部 Agent 处理」与「已被 X 接管，剩余 N 分钟」的
    区别——这两个状态对用户意味着完全不同的等待预期。
    """
    from app.models import BreakdownClaim

    claim = db.scalar(select(BreakdownClaim).where(BreakdownClaim.asset_id == asset_id))
    if claim is None or not claim.lease_token:
        return None
    from app.services.breakdown_claim import is_live

    if not is_live(claim):
        return None
    from datetime import datetime as _dt

    remaining = max(0, int((claim.lease_until - _dt.utcnow()).total_seconds() // 60))
    return {
        "agent_name": claim.agent_name,
        "lease_until": claim.lease_until.isoformat(),
        "remaining_minutes": remaining,
        "attempts": claim.attempts,
    }


@router.post("/assets/{asset_id}/breakdown", response_model=schemas.BreakdownDispatchOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def enqueue_breakdown(
    asset_id: int, body: BreakdownRequest | None = None, db: Session = Depends(get_db)
):
    """入队爆款拆解；素材不存在 404，force 非布尔 422。

    按设置里的执行器分流（``services.breakdown_dispatch``，唯一判定点）：

    - ``internal``：建 job 跑平台自己的模型（改造前的行为）；
    - ``external``：登记待处理记录，**不建 job**，等外部 agent 认领。
      响应里 ``job_id`` 为 ``null`` 是正确结果，``executor`` 如实告知走了哪条路。
    """
    _live_asset_or_404(db, asset_id)
    force = bool(body.force) if body else False
    from app.services.breakdown_dispatch import dispatch

    result = dispatch(db, asset_id, force=force)
    return {**result, **_ai_schedule_hold(db)}


@router.get(
    "/assets/{asset_id}/breakdown",
    response_model=schemas.BreakdownPending | schemas.BreakdownReport,
    dependencies=[Depends(require(Action.ASSET_READ))],
)
def get_breakdown(asset_id: int, db: Session = Depends(get_db)):
    """读取爆款拆解报告；素材不存在 404，尚未生成返回 ``{"status":"pending"}``。"""
    asset = _live_asset_or_404(db, asset_id)
    from app.services import breakdown_dispatch as dispatch_mod
    from app.services.workflow_engine import public_status

    pipeline = public_status(db, asset_id)
    row = db.scalar(select(ViralBreakdown).where(ViralBreakdown.asset_id == asset_id))
    if row is None or row.status != "done":
        # 未生成 / 进行中 / 失败 / 不适用：给轻量状态（失败附 error 与认领信息），
        # 不返回半成品报告。步骤被平台跳过时以步骤为准，避免没有 row 时永远
        # 显示 pending（例如文章、前置被跳过、没配模型）。
        step = next(
            (s for s in ((pipeline or {}).get("steps") or []) if s["step"] == "breakdown"),
            None,
        )
        status = row.status if row is not None else "pending"
        skip_reason = ""
        error = (row.error or "") if row is not None else ""
        if step is not None and step["status"] == "skipped":
            status = "skipped"
            skip_reason = step.get("skip_reason") or ""
            error = ""
        elif not _is_video_content(db.get(ContentItem, asset.content_id)):
            status = "skipped"
            skip_reason = SKIP_REASON_NOT_VIDEO
            error = ""
        return {
            "claim": _claim_view(db, asset_id),
            "asset_id": asset_id,
            "status": status,
            "skip_reason": skip_reason,
            "error": error,
            "pipeline": pipeline,
            "executor": dispatch_mod.current_executor(db),
        }
    payload = _breakdown_payload(db, row)
    payload["pipeline"] = pipeline
    return payload


def _known_categories(db: Session) -> set[str]:
    from app.core.process_settings import get_taxonomy

    return set(get_taxonomy(db).keys())


@router.post("/assets/{asset_id}/process", response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def enqueue_process(asset_id: int, body: ProcessRequest, db: Session = Depends(get_db)):
    """手动分档加工：basic → 转录；advanced → 视频理解（可 force_category / use_cover 覆盖）。"""
    asset = _live_asset_or_404(db, asset_id)
    tier = (body.tier or "").strip().lower()
    if tier not in ("basic", "advanced"):
        raise HTTPException(status_code=422, detail="tier 仅支持 basic / advanced")

    if tier == "basic":
        content = db.get(ContentItem, asset.content_id)
        if content is not None and not _is_video_content(content):
            return {**_non_video_transcribe_out(db, asset), "tier": tier}
        from app.services.workflow_engine import WorkflowInputError, register_workflow

        try:
            result = register_workflow(
                db, asset_id, ["transcribe"], force=["transcribe"], commit=False
            )
        except WorkflowInputError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        skipped = _step_skip_out(
            db, asset, result, "transcribe", stage="transcribe", preserve_no_speech=True
        )
        if result.queued_jobs and skipped is None:
            asset_service.mark_pending(db, asset, stage="transcribe", commit=False)
        # 记录「普通」档（不得把已完成的「高级」降级回 basic）。
        if asset.process_tier != "advanced":
            asset.process_tier = "basic"
        db.commit()
        return {
            "job_id": result.queued_jobs[0] if result.queued_jobs else None,
            "run_id": result.run.id,
            "tier": tier,
            **(skipped or {}),
        }

    payload: dict = {"asset_id": asset_id}
    if body.force_category:
        if body.force_category not in _known_categories(db):
            raise HTTPException(status_code=422, detail=f"未知视频类型: {body.force_category}")
        payload["force_category"] = body.force_category
    if body.use_cover is not None:
        payload["use_cover"] = body.use_cover
    from app.services.workflow_engine import WorkflowInputError, register_workflow

    try:
        result = register_workflow(
            db,
            asset_id,
            ["understand_video"],
            options={"force_category": body.force_category, "use_cover": body.use_cover},
            force=["understand_video"],
        )
    except WorkflowInputError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    skipped = _understand_skip_out(db, asset, result)
    if result.queued_jobs and skipped is None:
        asset_service.mark_pending(db, asset, stage="understand", commit=False)
    db.commit()
    return {
        "job_id": result.queued_jobs[0] if result.queued_jobs else None,
        "run_id": result.run.id,
        "tier": tier,
        **(skipped or {}),
        **_ai_schedule_hold(db),
    }


@router.post("/assets/{asset_id}/reclassify", response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.ASSET_MANAGE))])
def enqueue_reclassify(
    asset_id: int, body: ReclassifyRequest | None = None, db: Session = Depends(get_db)
):
    """按当前设置重跑判类与视频理解（忽略已有结果）。"""
    asset = _live_asset_or_404(db, asset_id)
    body = body or ReclassifyRequest()
    payload: dict = {"asset_id": asset_id}
    force = body.force_category
    if force:
        if force not in _known_categories(db):
            raise HTTPException(status_code=422, detail=f"未知视频类型: {force}")
        payload["force_category"] = force
    if body.use_cover is not None:
        payload["use_cover"] = body.use_cover
    from app.services.workflow_engine import WorkflowInputError, register_workflow

    try:
        result = register_workflow(
            db,
            asset_id,
            ["understand_video"],
            options={"force_category": force, "use_cover": body.use_cover},
            force=["understand_video"],
        )
    except WorkflowInputError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    skipped = _understand_skip_out(db, asset, result)
    if result.queued_jobs and skipped is None:
        asset_service.mark_pending(db, asset, stage="understand", commit=False)
    db.commit()
    return {
        "job_id": result.queued_jobs[0] if result.queued_jobs else None,
        "run_id": result.run.id,
        **(skipped or {}),
        **_ai_schedule_hold(db),
    }


@router.post("/assets/export", response_model=schemas.ExportOut | list[schemas.ExportDoc], response_model_exclude_none=True, dependencies=[Depends(require(Action.ASSET_READ))])
def export_assets(body: ExportRequest, db: Session = Depends(get_db)):
    # 拆解导出走独立分支：它的内容形态与下面的「转录+摘要」完全不同（一份是作品
    # 档案，一份是分析报告），硬塞进同一个 docs 列表只会让两边都变糊。
    if body.format == "breakdown":
        return _export_breakdown_docs(body, db)

    docs = []
    # 一次批量取全（最多 5 条 SQL），不再逐条 db.get/scalar 造成 N+1。
    bundles = queries.load_assets_bundle(db, body.asset_ids)
    for asset_id in body.asset_ids:
        bundle = bundles.get(asset_id)
        if bundle is None:
            # Export is a bulk operation: skip stale/deleted ids instead of
            # failing the whole request because one selection vanished.
            continue
        asset = bundle.asset
        content = bundle.content
        transcript = bundle.transcript
        analysis = bundle.analysis
        raw_tags = analysis.tags if analysis else []
        if isinstance(raw_tags, list):
            tags = [str(tag) for tag in raw_tags if tag not in (None, "")]
        elif isinstance(raw_tags, str) and raw_tags.strip():
            tags = [raw_tags.strip()]
        else:
            tags = []
        docs.append(
            {
                "title": content.title if content else "",
                "platform": content.platform if content else "",
                "author": content.author_name if content else "",
                "url": content.url if content else "",
                "transcript": transcript.full_text if transcript else "",
                "summary": analysis.summary if analysis else "",
                "tags": tags,
            }
        )
    if body.format == "json":
        return JSONResponse(content=docs)
    # markdown
    parts = []
    for d in docs:
        parts.append(
            f"# {d['title']}\n\n"
            f"- 平台: {d['platform']}\n- 作者: {d['author']}\n- 链接: {d['url']}\n\n"
            f"## 摘要\n\n{d['summary']}\n\n"
            f"## 标签\n\n{', '.join(d['tags'])}\n\n"
            f"## 转录全文\n\n{d['transcript']}\n"
        )
    md = "\n\n---\n\n".join(parts)
    return JSONResponse(content={"format": "md", "content": md})


def _export_breakdown_docs(body: ExportRequest, db: Session) -> JSONResponse:
    """导出「互动数据 + 爆款拆解结论」文档。

    这是「文档落入」这条链的最后一公里：外部 agent（Gemini 等）拿到视频数据、
    做完拆解之后，需要一份能直接带走的结果。原 ``md`` 导出只有转录与摘要，
    不包含任何拆解结论——分析做完了却带不走，等于没做。

    只导出**已完成**的拆解：``pending`` / ``error`` 的素材不会出现在文档里，
    由 ``skipped`` 如实列出。悄悄导出一份空报告比少导几条更糟，读者会以为
    那条视频没有爆点。
    """
    from app.services.breakdown_doc import render_breakdown_markdown

    parts: list[str] = []
    skipped: list[dict] = []
    exported: list[int] = []

    bundles = queries.load_assets_bundle(db, body.asset_ids)
    claims = queries.load_claims(db, body.asset_ids)
    content_ids = [
        bundles[aid].content.id for aid in body.asset_ids if aid in bundles
    ]
    totals, top_comments = queries.load_comment_summaries(db, content_ids, top_n=10)

    for asset_id in body.asset_ids:
        bundle = bundles.get(asset_id)
        if bundle is None:
            skipped.append({"asset_id": asset_id, "reason": "素材不存在或已删除"})
            continue
        asset = bundle.asset
        row = bundle.breakdown
        if row is None or row.status != "done":
            skipped.append(
                {
                    "asset_id": asset_id,
                    "reason": f"拆解未完成（status={(row.status if row else 'pending')}）",
                }
            )
            continue

        content = bundle.content
        payload = _breakdown_payload(db, row, claim=claims.get(asset_id))
        total = totals.get(asset.content_id, 0)
        top = top_comments.get(asset.content_id, [])
        comments = [
            {"nickname": c.nickname, "like_count": c.like_count, "content": c.content}
            for c in top
        ]
        parts.append(
            render_breakdown_markdown(
                title=(content.title if content else "") or f"素材 #{asset_id}",
                breakdown=payload,
                comments=comments,
                comment_total=int(total or 0),
                source={
                    "platform": content.platform if content else "",
                    "author": content.author_name if content else "",
                    "url": content.url if content else "",
                },
            )
        )
        exported.append(asset_id)

    return JSONResponse(
        content={
            "format": "breakdown",
            "content": "\n\n---\n\n".join(parts),
            "exported": exported,
            "skipped": skipped,
        }
    )


# ---------- 归档博主头像（本地缓存，来自抖小云 .actors） ----------
@router.get("/archive/avatar/{name}", dependencies=[Depends(require(Action.MEDIA_READ, release_session=True))])
def archive_avatar(name: str):
    """服务索引阶段从 .actors 复制出的博主头像；name 已做安全化，限制在本目录内。"""
    from app.config import settings

    try:
        path = resolve_archive_avatar(name, settings.data_dir)
    except ArchiveAvatarInvalid as exc:
        raise HTTPException(status_code=404, detail="头像不存在") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="头像不存在")
    return FileResponse(str(path), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
