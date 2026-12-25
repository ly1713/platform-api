"""数据看板（P6）+ 总览（P2+）。

- 总览：账号异常数、今日抓取、待处理/失败任务、磁盘、热门 Top。
- 看板：作者维度、关键词维度走势（靠 content_metric_snapshot 的历史快照）。
- 对标账号报告：单个作者的内容策略聚合（概览/发布节奏/Top/爆款规律/内容支柱/对标基准/缺口）。
"""

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app import schemas
from app.db import get_db
from app.domain.capabilities import metric_applies_to
from app.models import (
    ContentItem,
    ContentMetricSnapshot,
    CrawlRun,
    CreatorProfile,
    JobQueue,
    MediaAsset,
    PlatformAccount,
    StorageRoot,
)
from app.services.creator_report_service import build_creator_report
from app.services.foundation import follower_count_of
from app.services.queries import latest_snapshot_subquery as _latest_snapshot_subquery
from app.core.authz import Action, require

router = APIRouter(prefix="/api", tags=["analytics"])


@router.get("/dashboard/summary", response_model=schemas.DashboardSummary, dependencies=[Depends(require(Action.ANALYTICS_READ))])
def dashboard_summary(db: Session = Depends(get_db), account_id: int | None = None):
    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    week_ago = today - timedelta(days=7)

    content_filter = [ContentItem.account_id == account_id] if account_id is not None else []
    asset_filter = content_filter

    accounts_total = (
        db.scalar(
            select(func.count(PlatformAccount.id)).where(
                PlatformAccount.is_system.is_(False),
                *([PlatformAccount.id == account_id] if account_id is not None else []),
            )
        )
        or 0
    )
    accounts_bad = (
        db.scalar(
            select(func.count(PlatformAccount.id)).where(
                PlatformAccount.is_system.is_(False),
                PlatformAccount.status.in_(("expired", "error")),
                *([PlatformAccount.id == account_id] if account_id is not None else []),
            )
        )
        or 0
    )
    today_content = (
        db.scalar(select(func.count(ContentItem.id)).where(ContentItem.created_at >= today, *content_filter)) or 0
    )
    week_content = (
        db.scalar(select(func.count(ContentItem.id)).where(ContentItem.created_at >= week_ago, *content_filter))
        or 0
    )
    jobs_pending = (
        db.scalar(select(func.count(JobQueue.id)).where(JobQueue.status.in_(("queued", "running")))) or 0
    )
    jobs_failed = db.scalar(select(func.count(JobQueue.id)).where(JobQueue.status == "error")) or 0
    assets_total = (
        db.scalar(
            select(func.count(MediaAsset.id))
            .join(ContentItem, MediaAsset.content_id == ContentItem.id)
            .where(MediaAsset.deleted_at.is_(None), *asset_filter)
        )
        or 0
    )

    # 内容类型分布：视频 / 文章 / 图文
    by_type: dict[str, int] = {"video": 0, "article": 0, "image": 0}
    for ctype, cnt in db.execute(
        select(ContentItem.content_type, func.count(ContentItem.id))
        .where(*content_filter)
        .group_by(ContentItem.content_type)
    ).all():
        by_type[str(ctype or "video")] = int(cnt)
    video_total = by_type.get("video", 0)
    article_total = by_type.get("article", 0) + by_type.get("answer", 0) + by_type.get("image", 0)
    # ``by_type`` must sum to the same total as platform_rows; a future content
    # type would otherwise disappear from the headline library count.
    content_total = sum(by_type.values())

    # 总时长：只统计视频（文章/图文没有时长概念）
    duration_total = (
        db.scalar(
            select(func.coalesce(func.sum(ContentItem.duration_sec), 0)).where(
                ContentItem.content_type == "video",
                *content_filter,
            )
        )
        or 0
    )

    # 平台维度：条数 / 视频 / 文章 / 播放 / 点赞
    platform_rows = db.execute(
        select(
            ContentItem.platform,
            ContentItem.content_type,
            func.count(ContentItem.id),
        )
        .where(*content_filter)
        .group_by(ContentItem.platform, ContentItem.content_type)
    ).all()
    platforms: dict[str, dict] = {}
    for plat, ctype, cnt in platform_rows:
        p = platforms.setdefault(
            plat or "unknown",
            {
                "platform": plat or "unknown", "total": 0, "video": 0, "article": 0,
                "play": None, "like": None, "comment": None, "favorite": None,
                "transcribed": 0, "no_speech": 0, "categorized": 0,
            },
        )
        p["total"] += int(cnt)
        if (ctype or "video") == "video":
            p["video"] += int(cnt)
        else:
            p["article"] += int(cnt)

    # Every metric field has its own applicability rule.  A sum over only the
    # populated rows is useful, but must not turn API-wide "unknown" into 0.
    latest = _latest_snapshot_subquery()
    metric_rows = db.execute(
        select(
            ContentItem.platform,
            ContentItem.content_type,
            func.sum(ContentMetricSnapshot.play),
            func.sum(ContentMetricSnapshot.like),
            func.sum(ContentMetricSnapshot.comment),
            func.sum(ContentMetricSnapshot.favorite),
        )
        .select_from(latest)
        .join(ContentMetricSnapshot, ContentMetricSnapshot.id == latest.c.snapshot_id)
        .join(ContentItem, ContentItem.id == latest.c.content_id)
        .where(*content_filter)
        .group_by(ContentItem.platform, ContentItem.content_type)
    ).all()
    totals: dict[str, int | None] = {"play": 0, "like": 0, "comment": 0, "favorite": 0}
    known = {"play": False, "like": False, "comment": False, "favorite": False}
    for plat, ctype, play, like, comment, fav in metric_rows:
        content_type = str(ctype or "video")
        p = platforms.setdefault(
            plat or "unknown",
            {
                "platform": plat or "unknown", "total": 0, "video": 0, "article": 0,
                "play": None, "like": None, "comment": None, "favorite": None,
                "transcribed": 0, "no_speech": 0, "categorized": 0,
            },
        )
        raw_values = {"play": play, "like": like, "comment": comment, "favorite": fav}
        for key, value in raw_values.items():
            if value is None or not metric_applies_to(plat or "unknown", content_type, key):
                continue
            p[key] = int(p[key] or 0) + int(value)
            totals[key] = int(totals[key] or 0) + int(value)
            known[key] = True
    for key in totals:
        if not known[key] and platforms:
            totals[key] = None

    # 每平台加工进度：已转录（transcribe_status=done）与无人声（内容事实，单独统计）。
    transcribe_rows = db.execute(
        select(ContentItem.platform, MediaAsset.transcribe_status, func.count(MediaAsset.id))
        .join(MediaAsset, MediaAsset.content_id == ContentItem.id)
        .where(
            MediaAsset.deleted_at.is_(None),
            MediaAsset.transcribe_status.in_(("done", "no_speech")),
            *content_filter,
        )
        .group_by(ContentItem.platform, MediaAsset.transcribe_status)
    ).all()
    for plat, status, cnt in transcribe_rows:
        bucket = platforms.setdefault(
            plat or "unknown",
            {
                "platform": plat or "unknown", "total": 0, "video": 0, "article": 0,
                "play": None, "like": None, "comment": None, "favorite": None,
                "transcribed": 0, "no_speech": 0, "categorized": 0,
            },
        )
        key = "transcribed" if status == "done" else "no_speech"
        bucket[key] = int(cnt or 0)
    # 已判类只可能在「素材库里的素材」上产生（判类由视频理解/外部回传写入素材对应的
    # 内容）；图文、未下载/无素材的内容没有任何判类通道，不能算进分母，否则首页 KPI
    # 会比素材库低一截。与素材库（list_assets）一致：只统计未软删的 MediaAsset。
    categorized_rows = db.execute(
        select(ContentItem.platform, func.count(MediaAsset.id))
        .join(MediaAsset, MediaAsset.content_id == ContentItem.id)
        .where(
            MediaAsset.deleted_at.is_(None),
            ContentItem.auto_category != "",
            *asset_filter,
        )
        .group_by(ContentItem.platform)
    ).all()
    for plat, cnt in categorized_rows:
        platforms.setdefault(plat or "unknown", {"platform": plat or "unknown"})["categorized"] = int(cnt or 0)

    # 分类分布（auto_category 判类结果）
    from app.core.process_settings import get_taxonomy

    taxonomy = get_taxonomy(db)
    # 口径同上：分类分布与素材库一致，只统计有存活素材的内容。
    category_rows = db.execute(
        select(ContentItem.auto_category, func.count(MediaAsset.id))
        .join(MediaAsset, MediaAsset.content_id == ContentItem.id)
        .where(MediaAsset.deleted_at.is_(None), *asset_filter)
        .group_by(ContentItem.auto_category)
        .order_by(desc(func.count(MediaAsset.id)))
    ).all()
    categories = [
        {
            "key": key or "",
            # 判类结果可能是枚举 key（走 taxonomy 翻译）或已是中文标签（直接用）
            "label": (taxonomy.get(key) or key) if key else "未判类",
            "count": int(cnt),
        }
        for key, cnt in category_rows
    ]

    # 加工进度：已转录与无人声分开统计；无人声是已处理的内容事实，不是失败。
    transcribe_counts = {
        str(status): int(cnt or 0)
        for status, cnt in db.execute(
            select(MediaAsset.transcribe_status, func.count(MediaAsset.id))
            .join(ContentItem, MediaAsset.content_id == ContentItem.id)
            .where(
                MediaAsset.deleted_at.is_(None),
                MediaAsset.transcribe_status.in_(("done", "no_speech")),
                *asset_filter,
            )
            .group_by(MediaAsset.transcribe_status)
        ).all()
    }
    transcribed = transcribe_counts.get("done", 0)
    no_speech = transcribe_counts.get("no_speech", 0)
    understood = (
        db.scalar(
            select(func.count(MediaAsset.id))
            .join(ContentItem, MediaAsset.content_id == ContentItem.id)
            .where(MediaAsset.deleted_at.is_(None), MediaAsset.understand_status == "done", *asset_filter)
        )
        or 0
    )

    # 存储占用：按素材累加本地文件体积。
    # 逐素材 stat 是 O(素材数) 次系统调用（我们库里有 9k+ 归档素材），会把总览拖到
    # 十几秒；改成每个存储根只遍历一次目录再查表（见 storage.sizes_for_assets）。
    from app.core import storage

    asset_rows = db.execute(
        select(
            MediaAsset.id,
            MediaAsset.storage_root_id,
            MediaAsset.relative_path,
            MediaAsset.video_file,
            ContentItem.platform,
        ).join(ContentItem, MediaAsset.content_id == ContentItem.id)
        .where(MediaAsset.deleted_at.is_(None), *asset_filter)
    ).all()
    size_map = storage.sizes_for_asset_rows(
        db,
        ((asset_id, root_id, rel, video) for asset_id, root_id, rel, video, _platform in asset_rows),
    )
    used_bytes = 0
    storage_by_platform: dict[str, int] = {}
    for asset_id, _root_id, _rel, _video, platform in asset_rows:
        size = size_map.get(asset_id, 0)
        used_bytes += size
        key = platform or "unknown"
        storage_by_platform[key] = storage_by_platform.get(key, 0) + size

    roots = db.scalars(select(StorageRoot).order_by(StorageRoot.id)).all()
    storage_roots = []
    for r in roots:
        ok, detail = storage.probe_root(r.path)
        storage_roots.append(
            {
                "id": r.id,
                "name": r.name,
                "path": r.path,
                "is_default": r.is_default,
                "available": ok,
                "detail": detail,
                # 根目录总量直接用文件索引求和（同一次遍历的产物），既不额外走盘，
                # 也不会像 dir_size 那样在文件数超上限时被截断。
                "used_bytes": sum(storage.cached_root_file_sizes(r.path).values()) if ok else 0,
            }
        )

    # 近 14 天每日新增
    trend = []
    for i in range(13, -1, -1):
        day = today - timedelta(days=i)
        nxt = day + timedelta(days=1)
        cnt = (
            db.scalar(
                select(func.count(ContentItem.id)).where(
                    ContentItem.created_at >= day, ContentItem.created_at < nxt, *content_filter
                )
            )
            or 0
        )
        trend.append({"date": day.strftime("%m-%d"), "added": int(cnt)})

    # 热门 Top10（按每个内容最新快照的播放量，不按历史峰值）
    latest_hot = _latest_snapshot_subquery()
    hot_platforms = [
        platform
        for platform, info in platforms.items()
        if info["video"] > 0 and metric_applies_to(platform, "video", "play")
    ]
    hot_rows = db.execute(
        select(
            ContentItem.title,
            ContentItem.platform,
            ContentItem.content_type,
            ContentItem.author_name,
            ContentMetricSnapshot.play,
        )
        .select_from(latest_hot)
        .join(ContentMetricSnapshot, ContentMetricSnapshot.id == latest_hot.c.snapshot_id)
        .join(ContentItem, ContentItem.id == latest_hot.c.content_id)
        .where(
            ContentMetricSnapshot.play.is_not(None),
            ContentItem.content_type == "video",
            ContentItem.platform.in_(hot_platforms),
            *content_filter,
        )
        .order_by(desc(ContentMetricSnapshot.play), ContentItem.id)
        .limit(10)
    ).all()
    hot = [{"title": t, "platform": p, "author": a, "play": play} for t, p, _ctype, a, play in hot_rows]

    return {
        "accounts": {"total": accounts_total, "abnormal": accounts_bad},
        # 兼容旧前端字段
        "accounts_error": accounts_bad,
        "crawled_today": int(today_content),
        "jobs_pending": int(jobs_pending),
        "jobs_failed": int(jobs_failed),
        "hot_assets": hot,
        # 新增统计
        "today_crawled": today_content,
        "week_crawled": int(week_content),
        "jobs": {"pending": jobs_pending, "failed": jobs_failed},
        "assets_total": assets_total,
        "content": {
            "total": content_total,
            "video": video_total,
            "article": article_total,
            "duration_sec": int(duration_total),
        },
        "platforms": sorted(platforms.values(), key=lambda x: -x["total"]),
        "categories": categories,
        "processing": {
            "transcribed": int(transcribed),
            "no_speech": int(no_speech),
            "understood": int(understood),
            "pending": int(jobs_pending),
            "failed": int(jobs_failed),
        },
        "engagement": totals,
        "storage": {
            "used_bytes": used_bytes,
            "by_platform": storage_by_platform,
            "roots": storage_roots,
        },
        "trend": trend,
        "hot": hot,
    }


@router.get("/analytics/creators", response_model=list[schemas.CreatorStatOut], dependencies=[Depends(require(Action.ANALYTICS_READ))])
def analytics_creators(
    db: Session = Depends(get_db),
    limit: int = Query(20, ge=1, le=200),
    account_id: int | None = None,
):
    """作者维度：发布量 + 最新累计互动。优先补 creator_profile 的粉丝/认证信息。"""
    stmt = select(
            ContentItem.author_id,
            ContentItem.author_name,
            ContentItem.platform,
            func.count(ContentItem.id).label("cnt"),
        )
    stmt = stmt.where(ContentItem.author_id != "")
    if account_id is not None:
        stmt = stmt.where(ContentItem.account_id == account_id)
    stmt = (
        stmt.group_by(ContentItem.author_id, ContentItem.author_name, ContentItem.platform)
        .order_by(desc("cnt"))
        .limit(limit)
    )
    rows = db.execute(stmt).all()
    profiles = {
        (p.platform, p.author_id): p
        for p in db.scalars(
            select(CreatorProfile).where(
                CreatorProfile.author_id.in_([aid for aid, *_ in rows]) if rows else False
            )
        ).all()
    }
    out = []
    for aid, name, plat, cnt in rows:
        p = profiles.get((plat, aid))
        out.append(
            {
                "author_id": aid,
                "author_name": (p.author_name if p and p.author_name else name),
                "platform": plat,
                "content_count": cnt,
                "avatar": p.avatar if p else "",
                "avatar_url": f"/api/media/avatars/{p.id}" if p and p.avatar else "",
                "follower_count": follower_count_of(p),
                "verified": p.verified if p else False,
                "profile_id": p.id if p else None,
            }
        )
    return out


@router.get("/analytics/keywords", response_model=list[schemas.KeywordStatOut], dependencies=[Depends(require(Action.ANALYTICS_READ))])
def analytics_keywords(db: Session = Depends(get_db), limit: int = Query(20, ge=1, le=200)):
    """关键词维度：各采集任务近期新增内容量。"""
    rows = db.execute(
        select(CrawlRun.task_id, func.sum(CrawlRun.added).label("added"), func.count(CrawlRun.id).label("runs"))
        .group_by(CrawlRun.task_id)
        .order_by(desc("added"))
        .limit(limit)
    ).all()
    return [{"task_id": tid, "total_added": added or 0, "runs": runs} for tid, added, runs in rows]


@router.get("/analytics/content/{content_id}/trend", response_model=list[schemas.MetricSnapshotOut], dependencies=[Depends(require(Action.ANALYTICS_READ))])
def content_trend(content_id: int, db: Session = Depends(get_db)):
    """单条内容的互动走势（画趋势图用）。"""
    snaps = db.scalars(
        select(ContentMetricSnapshot)
        .where(ContentMetricSnapshot.content_id == content_id)
        .order_by(ContentMetricSnapshot.captured_at)
    ).all()
    return [
        {
            "captured_at": s.captured_at.isoformat(),
            "play": s.play,
            "like": s.like,
            "comment": s.comment,
            "favorite": s.favorite,
            "share": s.share,
        }
        for s in snaps
    ]


# ============================================================
# 对标账号拆解（实时聚合，不调 LLM、不新增表）
# ============================================================


@router.get("/analytics/creator/{author_id}/report", response_model=schemas.CreatorReportOut, dependencies=[Depends(require(Action.ANALYTICS_READ))])
def creator_report(author_id: str, platform: str | None = None, db: Session = Depends(get_db)):
    """对标账号拆解：单个作者的内容策略聚合（确定性、实时计算）。

    主体逻辑抽到 ``app.services.creator_report_service.build_creator_report``，
    供看板与博主蒸馏统计共用；找不到作者返回 404。
    """
    try:
        return build_creator_report(db, author_id, platform=platform)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
