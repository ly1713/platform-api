"""跨模块共享的批量查询层。

数据层最容易重复造轮子的两件事：

1. **每个 content 取最新一条指标快照。** 单条用相关子查询还行，列表/看板/批量补刷新
   必须一次取全；各处各写一份时，有的忘了 ``row_number() == 1``（旧 NULL 快照会反复
   占住 limit），有的把全表 ORM 拉回来再 Python 去重（``setdefault``）。
2. **按一批 asset 组装「素材 + 内容 + 转录 + 分析 + 理解 + 拆解」。** 导出、语义重排、
   语义搜索补水都逐个 id 查 4~6 张表，N 条素材就是 N 倍查询。

这里只负责「按 id 批量取」，不负责业务判断（软删过滤由调用方或参数决定）。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    AnalysisResult,
    Comment,
    ContentItem,
    ContentMetricSnapshot,
    MediaAsset,
    Transcript,
    VideoUnderstanding,
    ViralBreakdown,
)


def latest_snapshot_subquery(*, since=None):
    """每个 content 恰好一条最新快照（按 captured_at、id 取最大）。

    返回的子查询列：``snapshot_id/content_id/captured_at/play/like/comment/favorite/share``。
    在 ``since`` 给定的时候，先按时间过滤再取窗口内的最新一条。
    """
    stmt = select(
        ContentMetricSnapshot.id.label("snapshot_id"),
        ContentMetricSnapshot.content_id,
        ContentMetricSnapshot.captured_at,
        ContentMetricSnapshot.play,
        ContentMetricSnapshot.like,
        ContentMetricSnapshot.comment,
        ContentMetricSnapshot.favorite,
        ContentMetricSnapshot.share,
    )
    if since is not None:
        stmt = stmt.where(ContentMetricSnapshot.captured_at >= since)
    ranked = stmt.add_columns(
        func.row_number()
        .over(
            partition_by=ContentMetricSnapshot.content_id,
            order_by=(ContentMetricSnapshot.captured_at.desc(), ContentMetricSnapshot.id.desc()),
        )
        .label("rn")
    ).subquery()
    return select(
        ranked.c.snapshot_id,
        ranked.c.content_id,
        ranked.c.captured_at,
        ranked.c.play,
        ranked.c.like,
        ranked.c.comment,
        ranked.c.favorite,
        ranked.c.share,
    ).where(ranked.c.rn == 1).subquery()


def latest_snapshots(db: Session, content_ids: list[int]) -> dict[int, ContentMetricSnapshot]:
    """批量取最新快照行；没有快照的 content 不出现。固定 1 条 SQL。"""
    ids = [int(cid) for cid in dict.fromkeys(content_ids or [])]
    if not ids:
        return {}
    latest = latest_snapshot_subquery()
    rows = db.scalars(
        select(ContentMetricSnapshot)
        .join(latest, latest.c.snapshot_id == ContentMetricSnapshot.id)
        .where(latest.c.content_id.in_(ids))
    ).all()
    return {row.content_id: row for row in rows}


@dataclass
class AssetBundle:
    """一条素材及其全部附属行（缺的附属行为 None）。"""

    asset: MediaAsset
    content: ContentItem
    transcript: Transcript | None = None
    analysis: AnalysisResult | None = None
    understanding: VideoUnderstanding | None = None
    breakdown: ViralBreakdown | None = None

    @property
    def source_text(self) -> str:
        """与语义索引一致的向量化文本：标题 + 转录（有的话）。"""
        title = (self.content.title or "").strip() if self.content is not None else ""
        body = (self.transcript.full_text or "").strip() if self.transcript is not None else ""
        return "\n".join(part for part in (title, body) if part)


def load_assets_bundle(
    db: Session,
    asset_ids: list[int],
    *,
    include_deleted: bool = False,
) -> dict[int, AssetBundle]:
    """批量加载素材及其附属行。最多 5 条 SQL（与传入 id 数无关）。

    行不存在的 id 不会出现在返回字典里；``include_deleted=True`` 时软删素材也会
    返回（调用方自行判断 ``deleted_at``）。
    """
    ids = [int(aid) for aid in dict.fromkeys(asset_ids or [])]
    if not ids:
        return {}
    stmt = (
        select(MediaAsset, ContentItem)
        .join(ContentItem, MediaAsset.content_id == ContentItem.id)
        .where(MediaAsset.id.in_(ids))
    )
    if not include_deleted:
        stmt = stmt.where(MediaAsset.deleted_at.is_(None))
    rows = db.execute(stmt).all()
    bundles: dict[int, AssetBundle] = {
        asset.id: AssetBundle(asset=asset, content=content) for asset, content in rows
    }
    if not bundles:
        return bundles
    found_ids = list(bundles.keys())

    for model, attr in (
        (Transcript, "transcript"),
        (AnalysisResult, "analysis"),
        (VideoUnderstanding, "understanding"),
        (ViralBreakdown, "breakdown"),
    ):
        for child in db.scalars(select(model).where(model.asset_id.in_(found_ids))).all():
            bundle = bundles.get(child.asset_id)
            if bundle is not None and getattr(bundle, attr) is None:
                setattr(bundle, attr, child)
    return bundles


def load_comment_summaries(
    db: Session,
    content_ids: list[int],
    *,
    top_n: int = 10,
) -> tuple[dict[int, int], dict[int, list[Comment]]]:
    """批量取每个 content 的评论总数 + 热门前 ``top_n`` 条。固定 2 条 SQL。

    拆解导出需要「共 N 条，以下为热门 10 条」，逐条 content 查两次 count/limit
    在 500 条导出时就是 1000 次查询。
    """
    ids = [int(cid) for cid in dict.fromkeys(content_ids or [])]
    if not ids:
        return {}, {}
    totals = {
        int(content_id): int(count or 0)
        for content_id, count in db.execute(
            select(Comment.content_id, func.count())
            .where(Comment.content_id.in_(ids))
            .group_by(Comment.content_id)
        ).all()
    }
    ranked = (
        select(
            Comment.id.label("comment_id"),
            func.row_number()
            .over(
                partition_by=Comment.content_id,
                order_by=(Comment.like_count.desc(), Comment.id.asc()),
            )
            .label("rn"),
        )
        .where(Comment.content_id.in_(ids))
        .subquery()
    )
    top_rows = db.scalars(
        select(Comment)
        .join(ranked, ranked.c.comment_id == Comment.id)
        .where(ranked.c.rn <= top_n)
        .order_by(Comment.content_id, Comment.like_count.desc(), Comment.id.asc())
    ).all()
    top: dict[int, list[Comment]] = {}
    for row in top_rows:
        top.setdefault(row.content_id, []).append(row)
    return totals, top


def load_claims(db: Session, asset_ids: list[int]) -> dict[int, dict]:
    """批量构造拆解认领视图（0 或 1 条 SQL）。"""
    from app.models import BreakdownClaim

    ids = [int(aid) for aid in dict.fromkeys(asset_ids or [])]
    if not ids:
        return {}
    from datetime import datetime as _dt

    from app.services.breakdown_claim import is_live

    out: dict[int, dict] = {}
    for claim in db.scalars(
        select(BreakdownClaim).where(BreakdownClaim.asset_id.in_(ids))
    ).all():
        if not claim.lease_token or not is_live(claim):
            continue
        remaining = max(0, int((claim.lease_until - _dt.utcnow()).total_seconds() // 60))
        out[claim.asset_id] = {
            "agent_name": claim.agent_name,
            "lease_until": claim.lease_until.isoformat(),
            "remaining_minutes": remaining,
            "attempts": claim.attempts,
        }
    return out
