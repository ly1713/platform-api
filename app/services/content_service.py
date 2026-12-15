"""内容入库统一入口：导入、采集、订阅同步共用一套「内容 + 素材」编排。

此前三条路径各写一份 ``select -> add -> flush``：

- 并发写入同一 ``(platform, external_id, account_id)`` 时后到者直接撞唯一约束，
  HTTP 层冒成 500；
- 查素材时忘了过滤 ``deleted_at``，软删的旧素材被当成「已存在」复活；
- 文章导入只建了 ``analyze_status='pending'``，却从不登记分析任务、也不排向量
  索引，界面永远显示排队中。

这里把内容去重/刷新、live 素材查找/创建、下载入队、下游分析/索引登记收成一处；
调用方仍然负责自己更大的事务（本模块默认不 commit）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db_ops import ConflictError
from app.core.queue import enqueue
from app.models import ContentItem, MediaAsset
from app.services import asset_service, foundation

logger = logging.getLogger("platform.content_service")

_REFRESH_FIELDS = ("title", "url", "cover_url", "author_name")


def parse_published_at(value) -> datetime | None:
    """把 ISO/date 发布时间解析为 naive UTC；无法解析返回 None（tz-safe）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            dt = None
            for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
        if dt is None:
            return None
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _find_content(
    db: Session, *, platform: str, external_id: str, account_id: int
) -> ContentItem | None:
    return db.scalar(
        select(ContentItem).where(
            ContentItem.platform == platform,
            ContentItem.external_id == external_id,
            ContentItem.account_id == account_id,
        )
    )


def _merge_extra(existing: dict | None, fresh: dict | None) -> dict | None:
    """全量刷新时合并 extra：本次带了就用本次的，没带保留旧值。"""
    if not isinstance(fresh, dict):
        return None
    merged = dict(existing or {})
    merged.update(fresh)
    return merged


def _refresh_existing(
    db: Session,
    content: ContentItem,
    item: dict,
    *,
    on_type_change=None,
) -> None:
    for field in _REFRESH_FIELDS:
        value = item.get(field)
        if value:
            setattr(content, field, value)
    fresh_type = item.get("content_type")
    if fresh_type and content.content_type != fresh_type:
        if on_type_change is not None:
            on_type_change(db, content, fresh_type)
        content.content_type = fresh_type
    merged = _merge_extra(content.extra, item.get("extra"))
    if merged is not None:
        content.extra = merged


def ingest(
    db: Session,
    *,
    platform: str,
    external_id: str,
    account_id: int | None,
    source_kind: str,
    source_id: int | None = None,
    item: dict | None = None,
    refresh: bool = False,
    on_type_change=None,
) -> tuple[ContentItem, bool]:
    """幂等写入一条内容，返回 ``(content, created)``。

    - 已存在：``refresh=True`` 时刷新可变字段（标题/链接/封面/作者/类型/extra）。
    - 不存在：在 SAVEPOINT 里插入；并发对手先插入了同一唯一键时回滚保存点并读取
      对方已提交的行，而不是把 IntegrityError 冒成 500。两端都读不到才抛
      :class:`ConflictError`（HTTP 409）。
    """
    if account_id is None:
        raise ValueError("内容必须有账号归属（account_id 不能为空）")
    raw = foundation.normalize_content_fields(item or {})
    external_id = str(external_id or raw.get("external_id") or "").strip()
    if not external_id:
        raise ValueError("内容缺少 external_id")

    existing = _find_content(
        db, platform=platform, external_id=external_id, account_id=account_id
    )
    if existing is not None:
        if refresh:
            _refresh_existing(db, existing, raw, on_type_change=on_type_change)
        return existing, False

    content = ContentItem(
        account_id=account_id,
        platform=platform,
        external_id=external_id,
        content_type=raw.get("content_type") or "video",
        title=raw.get("title", ""),
        author_name=raw.get("author_name", ""),
        author_id=raw.get("author_id", ""),
        url=raw.get("url", ""),
        cover_url=raw.get("cover_url", ""),
        published_at=parse_published_at(raw.get("published_at")),
        source_kind=source_kind,
        source_id=source_id,
        extra=raw.get("extra") or {},
    )
    savepoint = db.begin_nested()
    try:
        db.add(content)
        db.flush()
        savepoint.commit()
        return content, True
    except IntegrityError:
        savepoint.rollback()
    existing = _find_content(
        db, platform=platform, external_id=external_id, account_id=account_id
    )
    if existing is not None:
        if refresh:
            _refresh_existing(db, existing, raw, on_type_change=on_type_change)
        return existing, False
    raise ConflictError("内容正在被并发写入，请刷新后重试")


def live_asset_for_content(db: Session, content_id: int) -> MediaAsset | None:
    """内容的 live 素材（软删的不算存在）。"""
    return db.scalar(
        select(MediaAsset)
        .where(
            MediaAsset.content_id == content_id,
            MediaAsset.deleted_at.is_(None),
        )
        .order_by(MediaAsset.id.asc())
        .limit(1)
    )


def ensure_asset(
    db: Session,
    content: ContentItem,
    *,
    download_status: str = "pending",
    transcribe_status: str = "pending",
    analyze_status: str = "pending",
    understand_status: str = "pending",
    relative_path: str = "",
) -> tuple[MediaAsset, bool]:
    """取内容的 live 素材；没有（或只有软删的）就新建一条。"""
    asset = live_asset_for_content(db, content.id)
    if asset is not None:
        return asset, False
    asset = MediaAsset(
        content_id=content.id,
        relative_path=relative_path,
        download_status=download_status,
        transcribe_status=transcribe_status,
        analyze_status=analyze_status,
        understand_status=understand_status,
    )
    db.add(asset)
    db.flush()
    return asset, True


def ensure_download(
    db: Session,
    content: ContentItem,
    *,
    quality: str | None = None,
) -> tuple[MediaAsset, bool]:
    """确保内容有 live 素材并排入下载任务。只对 live 素材操作。"""
    asset, created = ensure_asset(db, content, download_status="pending")
    payload: dict = {
        "asset_id": asset.id,
        "url": content.url,
    }
    if quality is not None:
        payload["quality"] = quality
    enqueue(db, "download", payload, commit=False)
    # 先入队再写 pending；已在下载中/已完成的不要被覆盖回 pending。
    if asset.download_status not in ("downloading", "done"):
        asset_service.mark_pending(db, asset, stage="download", commit=False)
    return asset, created


def retire_misclassified_asset(
    db: Session, content: ContentItem, fresh_type: str
) -> None:
    """内容从视频改判为图文时，把旧视频素材退回待处理（不碰软删素材）。"""
    asset = live_asset_for_content(db, content.id)
    if asset is None or asset.download_status != "done":
        return
    if fresh_type == "video":
        return
    asset.download_status = "pending"
    asset.error = f"平台把这条改判为{fresh_type}，原先下载的文件作废，待重新处理"
    asset.video_file = ""
    asset.audio_file = ""
    asset.updated_at = datetime.utcnow()


def register_analyze(db: Session, asset: MediaAsset) -> int | None:
    """为已可用素材登记分析步骤；只按实际入队/跳过写状态。返回 job_id（或 None）。"""
    if asset.deleted_at is not None or asset.download_status != "done":
        return None
    from app.services.workflow_engine import WorkflowInputError, register_workflow

    try:
        result = register_workflow(db, asset.id, ["analyze"], commit=False)
    except WorkflowInputError:
        return None
    if result.queued_jobs:
        asset_service.mark_pending(db, asset, stage="analyze", commit=False)
        return result.queued_jobs[0]
    if "analyze" in result.skipped_steps:
        asset_service.mark_skipped(db, asset, stage="analyze", commit=False)
        return None
    if asset_service.has_result(db, asset.id, "analyze"):
        asset_service.mark_done(db, asset, stage="analyze", commit=False)
    return None


def register_embedding(db: Session, asset: MediaAsset) -> bool:
    """配了嵌入模型就为该素材排一次索引（未提交）。"""
    if asset.deleted_at is not None:
        return False
    from app.services import semantic_search

    return semantic_search.enqueue_asset_index(db, [asset.id])


def register_downstream(db: Session, asset: MediaAsset) -> int | None:
    """素材内容就绪后的统一下游登记：分析 + 向量索引。"""
    job_id = register_analyze(db, asset)
    register_embedding(db, asset)
    return job_id
