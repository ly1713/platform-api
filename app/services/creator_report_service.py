"""对标账号拆解（creator report）：单个作者的确定性内容策略聚合。

从 ``app/api/analytics.py`` 原样抽出成服务函数，供两处复用：
- 看板路由 ``GET /api/analytics/creator/{author_id}/report``；
- 博主蒸馏（视频轨/文章轨）里的确定性统计与发布节奏。

红线：只做确定性聚合，不调模型、不写库；找不到作者抛 ``LookupError``，由 API 层
转 404。
"""

from __future__ import annotations

from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.breakdown_settings import get_breakdown_settings
from app.models import ContentItem, MediaAsset, VideoUnderstanding
from app.services.queries import latest_snapshots as _latest_snapshots

_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_PLATFORM_SCAN_LIMIT = 5000  # 平台基准/缺口扫描上限，避免超大库拖垮实时报告


def _median(values: list[float]) -> float:
    """稳健中位数：空列表 0；偶数个取中间两值平均。"""
    vals = sorted(values)
    n = len(vals)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return float(vals[mid])
    return (float(vals[mid - 1]) + float(vals[mid])) / 2.0


def _category_map(db: Session, content_ids: list[int]) -> dict[int, str]:
    """content_id -> L3 判类（video_understanding.category）；缺 / other 不收录，调用方回退 auto_category。"""
    if not content_ids:
        return {}
    asset_rows = db.execute(
        select(MediaAsset.id, MediaAsset.content_id).where(
            MediaAsset.content_id.in_(content_ids),
            MediaAsset.deleted_at.is_(None),
        )
    ).all()
    asset_ids = [aid for aid, _ in asset_rows]
    ua = (
        dict(
            db.execute(
                select(VideoUnderstanding.asset_id, VideoUnderstanding.category).where(
                    VideoUnderstanding.asset_id.in_(asset_ids)
                )
            ).all()
        )
        if asset_ids
        else {}
    )
    out: dict[int, str] = {}
    for aid, cid in asset_rows:
        cat = ua.get(aid)
        if cat and cat != "other" and cid not in out:
            out[cid] = cat
    return out


def _avg(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def build_creator_report(db: Session, author_id: str, platform: str | None = None) -> dict:
    """对标账号拆解：单个作者的内容策略聚合（确定性、实时计算）。

    板块：账号概览 / 发布节奏 / Top 作品 / 爆款规律 / 内容支柱 / 对标基准 / 缺口提示。
    爆款 = 播放 ≥ 该账号自身中位数 × 阈值（阈值来自 breakdown 配置，避免大号普通内容误判）。
    platform 省略时取该作者内容最多的平台（一个作者的快照口径必须一致）。
    """
    items = list(db.scalars(select(ContentItem).where(ContentItem.author_id == author_id)).all())
    if platform:
        items = [c for c in items if c.platform == platform]
    if not items:
        raise LookupError("未找到该作者内容")
    if not platform:
        platform = Counter(c.platform for c in items).most_common(1)[0][0]
        items = [c for c in items if c.platform == platform]

    content_ids = [c.id for c in items]
    latest = _latest_snapshots(db, content_ids)
    cat_map = _category_map(db, content_ids)
    viral_multiple = get_breakdown_settings(db)["viral_multiple"]
    author_name = next((c.author_name for c in items if c.author_name), "")
    by_id = {c.id: c for c in items}

    # 中位数口径：只统计「有快照」的内容，未拍到的作品不以 0 计入分母（否则拉低中位数、虚高倍数）。
    snapshot_ids = [cid for cid in content_ids if cid in latest]
    plays = [float(latest[cid].play) for cid in snapshot_ids if latest[cid].play is not None]
    median_play = _median(plays)

    asset_rows = db.execute(
        select(MediaAsset.id, MediaAsset.content_id).where(
            MediaAsset.content_id.in_(content_ids),
            MediaAsset.deleted_at.is_(None),
        )
    ).all()
    asset_by_content: dict[int, int] = {}
    for aid, cid in asset_rows:
        asset_by_content.setdefault(cid, aid)

    def category_of(c: ContentItem) -> str:
        return cat_map.get(c.id) or c.auto_category or "未分类"

    def row_of(c: ContentItem) -> dict:
        m = latest.get(c.id)
        play = m.play if m and m.play is not None else None
        like = m.like if m and m.like is not None else None
        comment = m.comment if m and m.comment is not None else None
        favorite = m.favorite if m and m.favorite is not None else None
        share = m.share if m and m.share is not None else None
        return {
            "content_id": c.id,
            "asset_id": asset_by_content.get(c.id),
            "title": c.title,
            "url": c.url,
            "platform": c.platform,
            "published_at": c.published_at.isoformat() if c.published_at else None,
            "duration_sec": c.duration_sec,
            "category": category_of(c),
            "play": play,
            "like": like,
            "comment": comment,
            "favorite": favorite,
            "share": share,
            "engagement_rate": (
                (like + comment + favorite + share) / play
                if play and None not in (like, comment, favorite, share)
                else None
            ),
            "viral": bool(median_play and play is not None and play >= median_play * viral_multiple),
        }

    rows = [row_of(c) for c in items]
    n = len(items)

    published = [(c, c.published_at) for c in items if c.published_at]
    timespan = {}
    if published:
        times = [t for _, t in published]
        timespan = {"start": min(times).isoformat(), "end": max(times).isoformat()}

    overview = {
        "content_count": n,
        "snapshot_count": len(snapshot_ids),
        "avg_play": _avg(plays),
        "median_play": median_play,
        # 均值口径与 avg_play 一致：只统计有快照的内容，避免无快照作品以 0 拉低均值。
        "avg_like": _avg([float(latest[cid].like) for cid in snapshot_ids if latest[cid].like is not None]),
        "avg_comment": _avg([float(latest[cid].comment) for cid in snapshot_ids if latest[cid].comment is not None]),
        "avg_engagement_rate": _avg(
            [
                (
                    float(latest[cid].like)
                    + float(latest[cid].comment)
                    + float(latest[cid].favorite)
                    + float(latest[cid].share)
                ) / float(latest[cid].play)
                for cid in snapshot_ids
                if latest[cid].play
                and None not in (latest[cid].like, latest[cid].comment, latest[cid].favorite, latest[cid].share)
            ]
        ),
        "timespan": timespan,
    }

    # 发布节奏：按星期几 / 按小时（找发文习惯）。
    weekday = [0] * 7
    hour = [0] * 24
    for _, t in published:
        weekday[t.weekday()] += 1
        hour[t.hour] += 1
    cadence = {
        "by_weekday": [{"weekday": _WEEKDAYS[i], "count": weekday[i]} for i in range(7)],
        "by_hour": [{"hour": h, "count": hour[h]} for h in range(24)],
        "best_hours": sorted([h for h in range(24) if hour[h]], key=lambda h: -hour[h])[:3],
    }

    top = sorted(rows, key=lambda r: (r["play"] is not None, r["play"] or 0), reverse=True)[:10]

    # 爆款规律：爆款的类型分布 / 时长 / 发布时段共性。
    virals = [r for r in rows if r["viral"]]
    viral_hours: Counter[int] = Counter(
        by_id[r["content_id"]].published_at.hour
        for r in virals
        if by_id[r["content_id"]].published_at is not None
    )
    viral_rules = {
        "threshold_multiple": viral_multiple,
        "count": len(virals),
        "type_distribution": dict(Counter(r["category"] for r in virals)),
        "avg_duration_sec": _avg([float(r["duration_sec"] or 0) for r in virals]),
        "avg_play": _avg([float(r["play"]) for r in virals if r["play"] is not None]),
        "top_hours": [h for h, _ in viral_hours.most_common(3)],
        "items": virals,
    }

    # 内容支柱：该账号内容类型分布（L3 判类优先，回退 auto_category）。
    pillar = Counter(r["category"] for r in rows)
    content_pillars = [{"category": k, "count": v, "share": v / n} for k, v in pillar.most_common()]

    # 对标基准：该账号 vs 同平台全体（各自内容的最新播放中位数）。
    platform_items = list(
        db.scalars(
            select(ContentItem)
            .where(ContentItem.platform == platform)
            .order_by(ContentItem.id.desc())  # 取最近的内容做基准，避免大库下只扫到最旧一批而失真
            .limit(_PLATFORM_SCAN_LIMIT)
        ).all()
    )
    platform_ids = [c.id for c in platform_items]
    plat_latest = _latest_snapshots(db, platform_ids)
    plat_snapshot_ids = [cid for cid in platform_ids if cid in plat_latest]
    plat_plays = [float(plat_latest[cid].play) for cid in plat_snapshot_ids if plat_latest[cid].play is not None]
    platform_median = _median(plat_plays)
    benchmark = {
        "platform": platform,
        "author_median_play": median_play,
        "platform_median_play": platform_median,
        "author_vs_platform": (median_play / platform_median) if platform_median else 0.0,
        "platform_content_count": len(platform_ids),
        "platform_snapshot_count": len(plat_snapshot_ids),
    }

    # 缺口提示：平台整体「高热度类型」（中位播放 ≥ 平台整体中位数）里，该账号没做的类型。
    plat_cat_map = _category_map(db, platform_ids)
    plat_by_id = {c.id: c for c in platform_items}
    plat_cat_plays: dict[str, list[float]] = {}
    for cid in plat_snapshot_ids:
        c = plat_by_id.get(cid)
        if c is None:
            continue
        cat = plat_cat_map.get(cid) or c.auto_category or "未分类"
        if plat_latest[cid].play is not None:
            plat_cat_plays.setdefault(cat, []).append(float(plat_latest[cid].play))
    plat_cat_median = {k: _median(v) for k, v in plat_cat_plays.items()}
    base = platform_median or _median([v for v in plat_cat_median.values()])
    author_cats = set(pillar.keys())
    gaps = [
        {"category": k, "platform_median_play": med, "author_done": False}
        for k, med in sorted(plat_cat_median.items(), key=lambda kv: -kv[1])
        if med >= base and k != "未分类" and k not in author_cats
    ]

    return {
        "author_id": author_id,
        "author_name": author_name,
        "platform": platform,
        "overview": overview,
        "cadence": cadence,
        "top": top,
        "viral_rules": viral_rules,
        "content_pillars": content_pillars,
        "benchmark": benchmark,
        "gaps": gaps,
    }
