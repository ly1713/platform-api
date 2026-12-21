"""知识资料的分批构建与过期清理。每页和下一页任务原子提交。"""

import hashlib
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core import queue
from app.core.db_ops import upsert
from app.models import (
    ApiKey,
    CreatorDistillPublication,
    JobQueue,
    KnowledgeChange,
    KnowledgeEntry,
    KnowledgeExport,
    MediaAsset,
    SystemSetting,
    utcnow,
)
from app.services.creator_distill_publication import distill_kb_ready, sync_publications
from app.services.knowledge_export import (
    DISTILL_ITEM_BASE,
    ExportFailure,
    generate_batch,
    generate_distill_batch,
)

PAGE_SIZE = 100
TTL = timedelta(hours=24)
SOURCE_KEY = "knowledge_source_v1"


def source_id(db: Session) -> str:
    source = db.get(SystemSetting, SOURCE_KEY)
    if not source:
        upsert(
            db,
            SystemSetting,
            {"key": SOURCE_KEY, "value": uuid4().hex},
            conflict_on=["key"],
        )
        db.commit()
        source = db.get(SystemSetting, SOURCE_KEY)
    return source.value


def owner_id(key: ApiKey) -> str:
    return f"{key.id}:" + hashlib.sha256(key.key_hash.encode()).hexdigest()[:32]


def state(db: Session, batch: KnowledgeExport) -> str:
    if batch.expires_at <= utcnow():
        return "expired"
    if batch.status == "building":
        job = db.get(JobQueue, batch.job_id)
        if not job or job.status not in ("queued", "running"):
            return "failed"
    return batch.status


def _schedule(db: Session, batch: KnowledgeExport):
    job = queue.enqueue(
        db,
        "knowledge_export",
        {"export_id": batch.id, "cursor": batch.cursor},
        priority=200,
        commit=False,
    )
    batch.job_id = job.id


def create(db: Session, key: ApiKey, request_id: str, base: KnowledgeExport | None):
    sync_publications(db)
    media_ceiling = db.scalar(select(func.max(MediaAsset.id))) or 0
    pub_ceiling = (
        db.scalar(select(func.max(CreatorDistillPublication.id))) or 0
        if distill_kb_ready(db)
        else 0
    )
    ceiling = media_ceiling
    if pub_ceiling:
        ceiling = max(ceiling, DISTILL_ITEM_BASE + pub_ceiling)
    batch = KnowledgeExport(
        owner=owner_id(key),
        request_id=request_id,
        token=uuid4().hex,
        base_token=base.token if base else None,
        source=source_id(db),
        ceiling=ceiling,
        expires_at=utcnow() + TTL,
    )
    db.add(batch)
    db.flush()
    _schedule(db, batch)
    db.commit()
    return batch


def build_page(db: Session, export_id: int, cursor: int):
    batch = db.scalar(
        select(KnowledgeExport).where(KnowledgeExport.id == export_id).with_for_update()
    )
    if not batch or batch.status != "building" or batch.cursor != cursor:
        return
    key = db.get(ApiKey, int(batch.owner.partition(":")[0]))
    if (
        batch.expires_at <= utcnow()
        or not key
        or not key.enabled
        or owner_id(key) != batch.owner
        or "knowledge" not in key.scopes
    ):
        batch.status = "failed"
        db.commit()
        return
    ids = list(
        db.scalars(
            select(MediaAsset.id)
            .where(
                MediaAsset.id > cursor,
                MediaAsset.id <= batch.ceiling,
                MediaAsset.deleted_at.is_(None),
            )
            .order_by(MediaAsset.id)
            .limit(PAGE_SIZE + 1)
        )
    )
    all_ids = list(ids)
    if len(ids) <= PAGE_SIZE and batch.ceiling >= DISTILL_ITEM_BASE:
        remaining = PAGE_SIZE + 1 - len(ids)
        synthetic = CreatorDistillPublication.id + DISTILL_ITEM_BASE
        distill_ids = list(
            db.scalars(
                select(synthetic)
                .where(synthetic > cursor, synthetic <= batch.ceiling)
                .order_by(CreatorDistillPublication.id)
                .limit(remaining)
            )
        )
        all_ids.extend(distill_ids)
    page = all_ids[:PAGE_SIZE]
    media_page = [aid for aid in page if aid < DISTILL_ITEM_BASE]
    distill_page = [aid for aid in page if aid >= DISTILL_ITEM_BASE]
    prior = {}
    if batch.base_token:
        # 过期批次清理时会保留仍有构建任务依赖的基线。
        base = db.scalar(
            select(KnowledgeExport.id).where(
                KnowledgeExport.owner == batch.owner,
                KnowledgeExport.token == batch.base_token,
            )
        )
        if base is None:
            batch.status = "failed"
            db.commit()
            return
        prior = {
            e.asset_id: e
            for e in db.scalars(
                select(KnowledgeEntry).where(
                    KnowledgeEntry.export_id == base, KnowledgeEntry.asset_id.in_(page)
                )
            )
        }
    # Read the change marker BEFORE the payload. If a writer commits between
    # these reads, the next pass sees a new marker and checks the item again.
    stamps = (
        dict(
            db.execute(
                select(KnowledgeChange.asset_id, KnowledgeChange.stamp).where(
                    KnowledgeChange.asset_id.in_(media_page)
                )
            ).all()
        )
        if media_page
        else {}
    )
    pending = []
    for aid in media_page:
        old = prior.get(aid)
        if not old or not old.stamp or stamps.get(aid) != old.stamp:
            pending.append(aid)
            continue
        batch.scanned += 1
        db.add(
            KnowledgeEntry(
                export_id=batch.id,
                asset_id=aid,
                stamp=old.stamp,
                kind="unchanged",
                sha256=old.sha256,
                size=old.size,
                metrics=old.metrics,
            )
        )
    for doc in generate_batch(db, pending) if pending else ():
        batch.scanned += 1
        row = KnowledgeEntry(
            export_id=batch.id, asset_id=doc.asset_id, stamp=stamps.get(doc.asset_id)
        )
        if isinstance(doc, ExportFailure):
            row.kind = "error"
            row.error_code = doc.code
            batch.failed += 1
        else:
            manifest = doc.manifest(batch.source, batch.id)
            row.sha256 = manifest["sha256"]
            row.size = manifest["size"]
            row.metrics = doc.metrics
            old = prior.get(doc.asset_id)
            if not old or old.sha256 != row.sha256:
                row.kind = "document"
                row.body = doc.body
            elif old.metrics != doc.metrics:
                row.kind = "metrics"
            else:
                row.kind = "unchanged"
        if row.kind != "unchanged":
            batch.changed += 1
        db.add(row)
    # 蒸馏报告没有 KnowledgeChange 行：每次按内容哈希与基线比对，语义与素材
    # 「文档变了 → document，没变 → unchanged」一致。失败会持续报错直到修好。
    for doc in generate_distill_batch(db, distill_page) if distill_page else ():
        batch.scanned += 1
        row = KnowledgeEntry(export_id=batch.id, asset_id=doc.asset_id)
        old = prior.get(doc.asset_id)
        if isinstance(doc, ExportFailure):
            row.kind = "error"
            row.error_code = doc.code
            batch.failed += 1
        else:
            manifest = doc.manifest(batch.source, batch.id)
            row.sha256 = manifest["sha256"]
            row.size = manifest["size"]
            row.metrics = doc.metrics
            if old and old.kind != "error" and old.sha256 == row.sha256:
                row.kind = "unchanged"
            else:
                row.kind = "document"
                row.body = doc.body
        if row.kind != "unchanged":
            batch.changed += 1
        db.add(row)
    if page:
        batch.cursor = page[-1]
    if len(all_ids) > PAGE_SIZE:
        _schedule(db, batch)
    else:
        batch.status = "ready"
    db.commit()


def purge_expired(db: Session):
    now = utcnow()
    pinned = select(KnowledgeExport.base_token).where(
        KnowledgeExport.base_token.is_not(None),
        KnowledgeExport.status == "building",
        KnowledgeExport.expires_at > now,
    )
    ids = list(
        db.scalars(
            select(KnowledgeExport.id)
            .where(
                KnowledgeExport.expires_at <= now, KnowledgeExport.token.not_in(pinned)
            )
            .limit(4)
            .with_for_update(skip_locked=True)
        )
    )
    if ids:
        db.execute(delete(KnowledgeEntry).where(KnowledgeEntry.export_id.in_(ids)))
        db.execute(delete(KnowledgeExport).where(KnowledgeExport.id.in_(ids)))
        db.commit()
