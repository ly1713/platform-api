"""仅供显式授予 knowledge 的客户端领取本密钥的资料。"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import schemas
from app.core import api_auth
from app.core.authz import Action, require
from app.db import get_db
from app.models import (
    ApiKey,
    CreatorDistillPublication,
    KnowledgeEntry,
    KnowledgeExport,
    KnowledgePair,
    utcnow,
)
from app.services import knowledge_snapshot as snapshots
from app.services.knowledge_export import (
    DISTILL_ITEM_BASE,
    knowledge_item,
    parse_knowledge_item,
)

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])
Key = Annotated[ApiKey, Depends(require(Action.KNOWLEDGE_EXPORT))]
DB = Annotated[Session, Depends(get_db)]
Token = Annotated[str, Field(pattern="^[a-f0-9]{32}$")]

PAIR_TTL = timedelta(minutes=10)
PAIR_CODE = r"^[A-Za-z0-9_-]{16,128}$"
PAIR_GONE = "授权码已失效，请在星采重新生成"


class KnowledgeCapabilities(BaseModel):
    source: str
    versions: list[int]
    page_size: int
    ttl_seconds: int


class KnowledgeStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    checkpoint: Token | None = None


class KnowledgeProgress(BaseModel):
    export_id: str
    source: str
    revision: int
    status: Literal["building", "ready", "failed", "expired"]
    expires_at: datetime
    scanned: int
    changed: int
    failed: int


class KnowledgeEntryOut(BaseModel):
    view_path: str
    item: str
    kind: Literal["document", "metrics", "error"]
    size: int
    sha256: str | None
    metrics: dict | None
    body: str | None = None
    error_code: str | None = None


class KnowledgePage(KnowledgeProgress):
    version: int = 1
    entries: list[KnowledgeEntryOut]
    next_cursor: int | None
    checkpoint: str | None


def _get(db, key, token):
    batch = db.scalar(
        select(KnowledgeExport).where(
            KnowledgeExport.token == token,
            KnowledgeExport.owner == snapshots.owner_id(key),
        )
    )
    if not batch:
        raise HTTPException(404, "导出不存在")
    if batch.expires_at <= utcnow():
        raise HTTPException(410, "导出已过期，请重新全量导入")
    return batch


def _progress(db, batch):
    return KnowledgeProgress(
        export_id=batch.token,
        source=batch.source,
        revision=batch.id,
        status=snapshots.state(db, batch),
        expires_at=batch.expires_at.replace(tzinfo=UTC),
        scanned=batch.scanned,
        changed=batch.changed,
        failed=batch.failed,
    )


class KnowledgePairCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)


class KnowledgePairCode(BaseModel):
    code: str
    expires_at: datetime


class KnowledgePairExchange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=PAIR_CODE)


@router.post("/pair", dependencies=[Depends(require(Action.AI_KEY_MANAGE))])
def create_pair(body: KnowledgePairCreate, db: DB, response: Response) -> KnowledgePairCode:
    """管理员生成一次性授权码；码本身只在这一刻返回，库里只存哈希。"""
    response.headers["Cache-Control"] = "private, no-store"
    now = utcnow()
    db.execute(delete(KnowledgePair).where(KnowledgePair.expires_at <= now - PAIR_TTL))
    code = secrets.token_urlsafe(32)
    name = body.name.strip() or "知识库只读连接"
    pair = KnowledgePair(
        code_hash=hashlib.sha256(code.encode()).hexdigest(),
        name=name[:120],
        expires_at=now + PAIR_TTL,
    )
    db.add(pair)
    db.commit()
    return KnowledgePairCode(code=code, expires_at=pair.expires_at)


@router.post("/pair/exchange")
def exchange_pair(
    body: KnowledgePairExchange, db: DB, response: Response
) -> schemas.ApiKeyCreatedOut:
    """一次性码换 knowledge 只读密钥。公开路由：凭证是随机码本身（见 PUBLIC_ROUTES）。"""
    response.headers["Cache-Control"] = "no-store"
    now = utcnow()
    digest = hashlib.sha256(body.code.encode()).hexdigest()
    pair = db.scalar(select(KnowledgePair).where(KnowledgePair.code_hash == digest))
    if not pair:
        raise HTTPException(404, "授权码无效，请在星采重新生成")
    if pair.used_at is not None or pair.expires_at <= now:
        raise HTTPException(410, PAIR_GONE)
    raw, key_hash, prefix = api_auth.generate_key()
    key = ApiKey(
        name=pair.name[:64],
        key_hash=key_hash,
        prefix=prefix,
        scopes=["knowledge"],
    )
    db.add(key)
    db.flush()
    claimed = db.execute(
        update(KnowledgePair)
        .where(
            KnowledgePair.id == pair.id,
            KnowledgePair.used_at.is_(None),
            KnowledgePair.expires_at > now,
        )
        .values(used_at=now, key_id=key.id)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise HTTPException(410, PAIR_GONE)
    db.commit()
    return schemas.ApiKeyCreatedOut(
        id=key.id, name=key.name, api_key=raw, scopes=list(key.scopes)
    )


@router.get("/capabilities")
def capabilities(db: DB, key: Key) -> KnowledgeCapabilities:
    return KnowledgeCapabilities(
        source=snapshots.source_id(db),
        versions=[1],
        page_size=100,
        ttl_seconds=int(snapshots.TTL.total_seconds()),
    )


@router.post("/exports", status_code=202)
def start(
    body: KnowledgeStart,
    db: DB,
    key: Key,
    idempotency_key: Annotated[str, Header(pattern=r"^[A-Za-z0-9_-]{8,64}$")],
) -> KnowledgeProgress:
    source = snapshots.source_id(db)
    # 同一密钥串行分配批次，数据库唯一约束兜底。
    db.scalar(select(ApiKey.id).where(ApiKey.id == key.id).with_for_update())
    owner = snapshots.owner_id(key)
    match = select(KnowledgeExport).where(
        KnowledgeExport.owner == owner, KnowledgeExport.request_id == idempotency_key
    )
    batch = db.scalar(match)
    if not batch:
        base = _get(db, key, body.checkpoint) if body.checkpoint else None
        if base and (base.source != source or base.status != "ready" or base.failed):
            raise HTTPException(409, "基线尚未成功完成")
        recent = list(
            db.scalars(
                select(KnowledgeExport)
                .where(
                    KnowledgeExport.owner == owner,
                    KnowledgeExport.expires_at > utcnow(),
                )
                .limit(25)
            )
        )
        if any(snapshots.state(db, x) == "building" for x in recent):
            raise HTTPException(409, "已有导出正在构建")
        if len(recent) >= 24:
            raise HTTPException(429, "未过期的导出批次过多")
        try:
            batch = snapshots.create(db, key, idempotency_key, base)
        except IntegrityError:
            db.rollback()
            batch = db.scalar(match)
            if not batch:
                raise
    if batch.base_token != body.checkpoint:
        raise HTTPException(409, "同一幂等键不能用于不同基线")
    if batch.expires_at <= utcnow():
        raise HTTPException(410, "请更换幂等键重建导出")
    return _progress(db, batch)


@router.get("/exports/{token}")
def page(
    token: Token,
    db: DB,
    key: Key,
    response: Response,
    cursor: int = Query(0, ge=0, le=2**63 - 1),
    limit: int = Query(100, ge=1, le=100),
    inline: bool = False,
) -> KnowledgePage:
    response.headers["Cache-Control"] = "private, no-store"
    batch = _get(db, key, token)
    progress = _progress(db, batch)
    result = KnowledgePage(
        **progress.model_dump(), entries=[], next_cursor=None, checkpoint=None
    )
    if progress.status != "ready":
        return result
    rows = list(
        db.scalars(
            select(KnowledgeEntry)
            .where(
                KnowledgeEntry.export_id == batch.id,
                KnowledgeEntry.kind != "unchanged",
                KnowledgeEntry.asset_id > cursor,
            )
            .order_by(KnowledgeEntry.asset_id)
            .limit(limit + 1)
        )
    )
    visible = rows[:limit]
    if len(rows) > limit:
        result.next_cursor = visible[-1].asset_id
    elif not batch.failed:
        result.checkpoint = batch.token
    # 批量领取短资料，控制单页原文大小；大件通过单独接口读取。
    budget = 2 * 1024 * 1024
    ids = []
    for row in visible:
        if inline and row.kind == "document" and row.size <= budget:
            ids.append(row.asset_id)
            budget -= row.size
    blobs = (
        dict(
            db.execute(
                select(KnowledgeEntry.asset_id, KnowledgeEntry.body).where(
                    KnowledgeEntry.export_id == batch.id,
                    KnowledgeEntry.asset_id.in_(ids),
                )
            ).all()
        )
        if ids
        else {}
    )
    pub_ids = [
        row.asset_id - DISTILL_ITEM_BASE
        for row in visible
        if row.asset_id >= DISTILL_ITEM_BASE
    ]
    pub_tracks = (
        dict(
            db.execute(
                select(CreatorDistillPublication.id, CreatorDistillPublication.track).where(
                    CreatorDistillPublication.id.in_(pub_ids)
                )
            ).all()
        )
        if pub_ids
        else {}
    )
    for row in visible:
        if row.asset_id >= DISTILL_ITEM_BASE:
            track = pub_tracks.get(row.asset_id - DISTILL_ITEM_BASE)
            view_path = "/#/article-distill" if track == "article" else "/#/followed-creators"
        else:
            view_path = f"/#/assets?asset_id={row.asset_id}"
        result.entries.append(
            KnowledgeEntryOut(
                item=knowledge_item(row.asset_id),
                view_path=view_path,
                kind=row.kind,
                size=row.size,
                sha256=row.sha256,
                metrics=row.metrics,
                error_code=row.error_code,
                body=blobs[row.asset_id].decode() if row.asset_id in blobs else None,
            )
        )
    return result


@router.get("/exports/{token}/items/{item}", response_class=Response)
def document(token: Token, item: str, db: DB, key: Key) -> Response:
    batch = _get(db, key, token)
    if batch.status != "ready":
        raise HTTPException(409, "导出不可领取")
    asset_id = parse_knowledge_item(item)
    if asset_id is None:
        raise HTTPException(404, "资料不存在")
    row = db.execute(
        select(KnowledgeEntry.body, KnowledgeEntry.sha256).where(
            KnowledgeEntry.export_id == batch.id,
            KnowledgeEntry.asset_id == asset_id,
            KnowledgeEntry.kind == "document",
        )
    ).first()
    if not row:
        raise HTTPException(404, "资料不存在")
    return Response(
        content=row.body,
        media_type="application/json",
        headers={"Cache-Control": "private, no-store", "ETag": f'"{row.sha256}"'},
    )


class ExportIssue(BaseModel):
    asset_id: int
    item: str = ""
    message: str
    view_path: str = ""


class ExportSummary(BaseModel):
    revision: int
    status: str
    scanned: int
    changed: int
    failed: int
    issues: list[ExportIssue]


@router.get("/history/{key_id}", dependencies=[Depends(require(Action.AI_ACCESS_READ))])
def export_history(key_id: int, db: DB) -> list[ExportSummary]:
    """管理员仅查看最近批次概况，不返回快照令牌、原文或内部异常。"""
    key = db.get(ApiKey, key_id)
    if not key or "knowledge" not in key.scopes:
        raise HTTPException(404, "知识库授权不存在")
    reasons = {
        "transcript_conflict": "无人声状态与转录冲突，请核对转录",
        "too_many_parts": "分卷过多，请缩短资料",
        "too_large": "资料超出大小限制",
        "metrics_mismatch": "指标归属异常，请重新采集",
        "distill_unavailable": "博主蒸馏报告暂不可用，请重新生成蒸馏",
    }
    result = []
    for batch in db.scalars(
        select(KnowledgeExport)
        .where(
            KnowledgeExport.owner == snapshots.owner_id(key),
            KnowledgeExport.expires_at > utcnow(),
        )
        .order_by(KnowledgeExport.id.desc())
        .limit(5)
    ):
        issues = []
        if batch.failed:
            failed_rows = list(
                db.execute(
                    select(KnowledgeEntry.asset_id, KnowledgeEntry.error_code)
                    .where(
                        KnowledgeEntry.export_id == batch.id,
                        KnowledgeEntry.kind == "error",
                    )
                    .order_by(KnowledgeEntry.asset_id)
                    .limit(5)
                )
            )
            pub_ids = [
                aid - DISTILL_ITEM_BASE
                for aid, _code in failed_rows
                if aid >= DISTILL_ITEM_BASE
            ]
            tracks = (
                dict(
                    db.execute(
                        select(
                            CreatorDistillPublication.id,
                            CreatorDistillPublication.track,
                        ).where(CreatorDistillPublication.id.in_(pub_ids))
                    ).all()
                )
                if pub_ids
                else {}
            )
            for aid, code in failed_rows:
                if aid >= DISTILL_ITEM_BASE:
                    track = tracks.get(aid - DISTILL_ITEM_BASE)
                    view_path = (
                        "/article-distill" if track == "article" else "/followed-creators"
                    )
                else:
                    view_path = f"/assets?asset_id={aid}"
                issues.append(
                    ExportIssue(
                        asset_id=aid,
                        item=knowledge_item(aid),
                        view_path=view_path,
                        message=reasons.get(code, "请检查资料格式"),
                    )
                )
        result.append(
            ExportSummary(
                revision=batch.id,
                status=snapshots.state(db, batch),
                scanned=batch.scanned,
                changed=batch.changed,
                failed=batch.failed,
                issues=issues,
            )
        )
    return result
