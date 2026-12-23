"""订阅同步服务：把某账号下的收藏夹/关注博主/合集的新内容拉进 content_item，
并按 auto_download 决定是否给 media_asset 建下载任务。

真实的"列远端源"和"拉取内容列表"由各平台适配器提供（见 modules/*.py 的
list_sources / fetch_source）。这里只做编排：取凭证 -> 调适配器 -> 去重入库 ->
建素材与下载任务 -> 写 sync_run。

注意：真实平台数据需要用户已登录的有效 Cookie 才能拉到。没有凭证或凭证失效时，
sync_run 记 error，不影响平台其他部分。
"""

import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import events
from app.core.crypto import decrypt_credential
from app.models import (
    ContentItem,
    ContentMetricSnapshot,
    ContentSource,
    MediaAsset,
    PlatformAccount,
    Subscription,
    SyncRun,
)
from app.modules import get_adapter
from app.services import content_service, foundation
from app.domain.metrics import normalize_metrics
from app.domain.runs import (
    AUTH_EXPIRED_ERROR_PREFIX,
    RATE_LIMIT_ERROR_PREFIX,
    RUN_ERROR,
    RUN_RUNNING,
    RUN_SKIPPED,
    RUN_SUCCESS,
    item_failure_status,
)

# 单次订阅同步的拉取上限（保守频率，避免触发平台风控）。
# 增量档用这个上限：只关心"最近的新内容"，多拉没有意义还更容易被风控。
_SYNC_FETCH_LIMIT = 50
# 全量档的拉取上限：与 ``subscription.max_items`` 的天花板对齐（见 subscriptions API
# 的 ``le=500``），让"全量"能真的往回翻，而不是只翻一页就报"全量完成"。
_FULL_FETCH_CEIL = 500


async def run_subscription_sync(
    db: Session,
    subscription: Subscription,
    *,
    force: bool = False,
    job_id: int | None = None,
) -> SyncRun:
    """执行一次订阅同步，返回 SyncRun。"""
    now = datetime.utcnow()
    run = SyncRun(
        subscription_id=subscription.id,
        job_id=job_id,
        status=RUN_RUNNING,
        started_at=now,
        heartbeat_at=now,
    )
    savepoint = db.begin_nested()
    try:
        db.add(run)
        db.flush()
        savepoint.commit()
    except IntegrityError:
        # 并发触发了同一订阅的同步：数据库部分唯一索引只允许一条 running。
        # 不再 500，也不产生第二条 running；本次尝试记为一条可读的 error run。
        savepoint.rollback()
        run = SyncRun(
            subscription_id=subscription.id,
            job_id=job_id,
            status=RUN_SKIPPED,
            started_at=now,
            finished_at=now,
            heartbeat_at=None,
            error="该订阅已有同步正在运行，本次触发已跳过",
        )
        db.add(run)
        subscription.last_attempt_at = now
        db.commit()
        db.refresh(run)
        return run
    # 无论成败都记一次尝试时间：调度器据此退避，避免失败订阅被反复入队打平台
    # （风控期尤其重要）。
    subscription.last_attempt_at = now
    db.commit()
    db.refresh(run)

    if subscription.deleted_at is not None:
        return _finish(db, run, RUN_SKIPPED, error="订阅已删除，拒绝同步")
    # 关注列表默认同步的是「关注关系」；拉取博主名下视频是二级手动开关（sync_videos）。
    # 未开启时拒绝拉取，避免"看着开着、其实没同步"的假象。
    if subscription.source_type == "creator" and not subscription.sync_videos:
        return _finish(db, run, RUN_SKIPPED, error="未开启「同步博主视频」（该开关需手动打开）")
    account = db.get(PlatformAccount, subscription.account_id)
    if account is None or account.credential is None:
        return _finish(db, run, RUN_SKIPPED, error="账号不存在或未录入凭证")
    if account.status != "active":
        return _finish(db, run, RUN_SKIPPED, error=f"账号已停用或不可用（status={account.status}）")
    if not bool(account.sync_enabled):
        from app.services.account_state import SILENT_MESSAGE

        return _finish(db, run, RUN_SKIPPED, error=SILENT_MESSAGE)

    adapter = get_adapter(subscription.platform)
    try:
        from app.domain.capabilities import require_source_type
        from app.domain.download import DownloadPolicy

        require_source_type(subscription.platform, subscription.source_type)
        DownloadPolicy(subscription.download_quality).validate_for(subscription.platform)
    except ValueError as exc:
        return _finish(db, run, RUN_SKIPPED, error=str(exc))
    fetch = getattr(adapter, "fetch_source", None)
    if fetch is None:
        return _finish(db, run, RUN_SKIPPED, error=f"{adapter.label} 暂不支持订阅同步")

    # 本次同步的条数上限。两个档位是两种意图：
    # - **增量**（only_new=True，默认）：只关心「从现在开始的新视频」，按设置页的随机
    #   批量区间取一次（照抄抖小云 BatchCount），并受 _SYNC_FETCH_LIMIT 约束。
    # - **全量**（only_new=False）：要往回翻到该来源名下所有视频，用增量那 10~18 条的
    #   批量只会每次翻到同一页最新内容，永远摸不到老视频，所以抓取范围直接顶到天花板。
    # 但「抓取范围大」不等于「一轮全塞进下载队列」：设置页的「每次同步数量」同样决定
    # 这一轮最多新排多少条下载（照抄抖小云 BatchCount：每轮只下这么多，剩下的等下一轮
    # 继续补）。否则首次全量会把几百条下载任务一次性灌进队列（实测 NAS 一轮 498 条），
    # 长时间占满下载通道、把同步任务挤在队列后面。
    full = not subscription.only_new
    from app.core.sync_settings import get_sync_settings, pick_batch_size

    batch = pick_batch_size(get_sync_settings(db))
    download_budget = batch
    if full:
        fetch_limit = _FULL_FETCH_CEIL
    else:
        fetch_limit = min(batch, _SYNC_FETCH_LIMIT)
    try:
        from app.modules.platform_http import PlatformAuthError, PlatformError, PlatformRateLimitError

        credential = decrypt_credential(account.credential.ciphertext)
        try:
            items = await _fetch_source_cached(
                db, subscription, fetch, credential, fetch_limit, force=force, full=full
            )
        except PlatformAuthError as exc:
            # 登录态失效：明确标账号 expired，后续调用于源头被拦截，等用户重新登录。
            account.status = "expired"
            account.status_message = str(exc)[:512]
            account.last_checked_at = datetime.utcnow()
            return _finish(db, run, RUN_ERROR, error=f"{AUTH_EXPIRED_ERROR_PREFIX}{exc}")
        except PlatformRateLimitError as exc:
            return _finish(db, run, RUN_ERROR, error=f"{RATE_LIMIT_ERROR_PREFIX}{exc}")
        except PlatformError as exc:
            return _finish(db, run, RUN_ERROR, error=f"拉取失败: {exc}")
    except Exception as exc:  # noqa: BLE001 网络/风控异常不应让平台崩
        return _finish(db, run, RUN_ERROR, error=f"拉取失败: {exc}")

    fetched_count = len(items)
    items = _apply_sync_settings(items, subscription, full=full)

    added = 0
    updated = 0
    attempted = 0
    failed = 0
    first_failure = ""
    downloads_queued = 0
    touched: list[ContentItem] = []
    for item in items:
        attempted += 1
        try:
            # 单条隔离：一个坏条目只回滚自己的保存点，不能把整次同步已入库的
            # 内容一起回滚，也不能让整次同步因一条脏数据直接失败。
            with db.begin_nested():
                content, is_new = _upsert_content(db, subscription, item)
                _persist_foundation(db, subscription.platform, "subscription", content, item)
                _record_metric(db, content, item)
                if (
                    is_new
                    and subscription.auto_download
                    and content.content_type == "video"
                    and downloads_queued < download_budget
                ):
                    _ensure_download(db, content, subscription.download_quality)
                    downloads_queued += 1
        except Exception as exc:  # noqa: BLE001 单条数据错误必须隔离
            failed += 1
            if not first_failure:
                ext = item.get("external_id") if isinstance(item, dict) else ""
                first_failure = f"{ext or '?'}: {exc}"
            logging.getLogger("platform.sync").exception(
                "单条内容入库失败，已跳过（external_id=%s）",
                item.get("external_id") if isinstance(item, dict) else "?",
            )
            continue
        touched.append(content)
        if is_new:
            added += 1
        elif full:
            # 全量同步会覆盖刷新已有内容：必须能观测到"确实刷新了几条"。
            updated += 1

    failure_status, failure_error = item_failure_status(attempted, failed, first_failure)
    if failure_status == RUN_ERROR:
        return _finish(
            db,
            run,
            RUN_ERROR,
            fetched=fetched_count,
            added=added,
            updated=updated,
            error=failure_error,
        )

    # 全量 = **该来源名下所有视频都要落到本地**，而不只是"这次抓到的那几条刷新了标题"。
    # 已入库但没下载（历史孤儿内容、下载失败、文件丢了）的视频在这里统一补进下载队列。
    # 增量档不碰这一步：增量的语义就是"从现在开始的新视频"。
    # 本轮新内容已经用掉的下载额度要扣掉：一轮总共最多排 batch 条，剩下的下一轮继续补。
    queued = 0
    backfill_failed = 0
    if full and subscription.auto_download:
        queued, backfill_failed = _backfill_downloads(
            db, subscription, limit=max(0, download_budget - downloads_queued)
        )
    notes = [failure_error] if failure_error else []
    if backfill_failed:
        notes.append(f"补下载有 {backfill_failed} 条失败")

    subscription.last_sync_at = datetime.utcnow()
    events.publish(
        "sync_done", {"subscription_id": subscription.id, "added": added, "queued": queued}, db=db
    )
    db.commit()
    # 评论富集：动态门控后入队（不阻塞，worker 抓）。指标快照已在上方 commit，门控才读得到。
    from app.core.comment_settings import get_comment_settings
    from app.services.comment_gate import enqueue_comment_jobs

    try:
        enqueue_comment_jobs(
            db,
            touched,
            platform=subscription.platform,
            settings=get_comment_settings(db),
            mode=subscription.comment_mode,
        )
    except Exception:  # noqa: BLE001 评论富集是增强项，失败不得翻转本次同步的成功状态
        db.rollback()
        logging.getLogger("platform.sync").exception("评论入队失败，已忽略（不影响本次同步）")
    # 动态分档加工：热度门控决定是否升到高级档后自动入队（设计 §6.1）。只对**已下载完成**的素材入队，
    # 新同步内容的视频尚未下载，将在下载完成后由 handle_download 再走一次门控。
    from app.core.process_settings import get_process_settings
    from app.services.process_gate import enqueue_process_jobs

    try:
        enqueue_process_jobs(db, touched, settings=get_process_settings(db))
    except Exception:  # noqa: BLE001 分档加工是增强项，失败不得翻转本次同步的成功状态
        db.rollback()
        logging.getLogger("platform.sync").exception("分档入队失败，已忽略（不影响本次同步）")
    return _finish(
        db,
        run,
        RUN_SUCCESS,
        fetched=fetched_count,
        added=added,
        updated=updated,
        queued=queued,
        error="；".join(notes),
    )


async def _fetch_source_cached(
    db: Session,
    sub: Subscription,
    fetch,
    credential,
    limit: int,
    *,
    force: bool = False,
    full: bool = False,
) -> list[dict]:
    """带缓存 + 风控冷却的抓取（仅订阅同步路径用）。

    - 15 分钟 TTL：频繁的手动同步不会重复打平台（仅 creator 订阅启用缓存；
      favorite/collection 保持直取，避免把「内容变化」也缓存住）。
    - 风控冷却：**所有来源类型**命中风控后都进入冷却，冷却期内直接读缓存
      （无缓存则抛 :class:`PlatformRateLimitError`，不硬重试）。
    - ``full=True``（全量档）不读缓存：缓存里只有上一次**浅翻**的那十几条，
      拿它做"全量"等于把已经抓过的最新一页再刷一遍，老视频永远进不来。
    """
    from app.core import fetch_cache, search_guard
    from app.modules.platform_http import (
        PlatformAuthError,
        PlatformRateLimitError,
        looks_like_risk as http_looks_like_risk,
    )

    use_cache = sub.source_type == "creator"
    cache_key = f"creator_videos:{sub.platform}:{sub.account_id}:{sub.remote_id}"
    if use_cache and not (force or full):
        cached = fetch_cache.get_cache(db, cache_key)
        if cached is not None:
            return cached.get("items") or []
    # 平台级与账号级共用同一套冷却：搜索/采集/关注页命中的风控，同步也不再硬打。
    remain = search_guard.active_cooldown_remaining(db, sub.platform, sub.account_id)
    if remain > 0:
        raise PlatformRateLimitError(
            f"平台风控冷却中，约 {max(1, remain // 60)} 分钟后重试",
            platform=sub.platform,
        )

    async def _do():
        return await _call_fetch(fetch, credential, sub, limit, full)

    try:
        items = await fetch_cache.single_flight(cache_key, _do)
    except PlatformAuthError:
        raise
    except PlatformRateLimitError as exc:
        kind = search_guard.classify_search_failure(exc)
        search_guard.record_risk_cooldown(
            db, sub.platform, sub.account_id, op="videos", kind=kind
        )
        db.commit()
        raise
    except Exception as exc:  # noqa: BLE001
        if fetch_cache.looks_like_risk(str(exc)) or http_looks_like_risk(str(exc)):
            search_guard.record_risk_cooldown(
                db, sub.platform, sub.account_id, op="videos", kind="risk"
            )
            db.commit()
        raise
    # 全量抓到的是深页结果，写回缓存会让下一次增量同步"看到"一堆老视频而误判为
    # 新内容；只让增量档维护这份缓存。
    if use_cache and not full:
        fetch_cache.set_cache(
            db, cache_key, {"items": items}, ttl_seconds=fetch_cache.TTL_CREATOR_VIDEOS
        )
        db.commit()
    return items


def _accepts_full(fetch) -> bool:
    """该 fetch_source 是否接受 ``full`` 关键字。

    适配器签名演进不该把测试替身和老适配器一起弄挂：四参数版本照样能干活，
    只是拿不到"全量"这个提示。用签名判断而不是 try/except TypeError，避免把
    适配器内部真正的 TypeError 当成"签名不匹配"吞掉。
    """
    import inspect

    try:
        params = inspect.signature(fetch).parameters
    except (TypeError, ValueError):
        return False
    if "full" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


async def _call_fetch(fetch, credential, sub: Subscription, limit: int, full: bool) -> list[dict]:
    """调适配器拉内容，把「全量/增量」这个档位带下去。

    档位要作为参数传，不能让适配器自己读订阅：适配器不认识 Subscription，而同一份
    适配器代码还要被手动同步、MCP、单测等各种入口调用。
    """
    if _accepts_full(fetch):
        return await fetch(credential, sub.source_type, sub.remote_id, limit, full=full)
    return await fetch(credential, sub.source_type, sub.remote_id, limit)


def _apply_sync_settings(items: list[dict], sub: Subscription, *, full: bool = False) -> list[dict]:
    """按订阅设置过滤 + 截断本次拉取结果（确定性逻辑，便于测试）。

    - ``min_play``：有指标且播放量低于门槛的丢弃（无指标的条目保留）。
    - ``publish_after_days``：>0 且条目带可解析发布时间时，丢弃早于 N 天前的条目。
    - ``max_items``：截断到 1..500（越界值按边界钳制，防脏数据绕过上限）。
      全量档不截断到 ``max_items``：那个字段的本意是「单次同步最多入库几条」，
      是增量的节流阀；全量的承诺是**该来源名下所有视频都下载**，用同一个阀门
      卡住就等于「打开全量，实际还是只拿 50 条」。
    """
    min_play = sub.min_play or 0
    if min_play > 0:
        items = [
            it
            for it in items
            if not (it.get("metrics") and (it["metrics"].get("play") is not None) and it["metrics"]["play"] < min_play)
        ]
    days = sub.publish_after_days or 0
    if days > 0:
        cutoff = datetime.utcnow() - timedelta(days=days)
        kept = []
        for it in items:
            published = _parse_published_at(it.get("published_at"))
            if published is not None and published < cutoff:
                continue
            kept.append(it)
        items = kept
    if full:
        return items[:_FULL_FETCH_CEIL]
    limit = min(max(sub.max_items or 0, 1), 500)
    return items[:limit]


_parse_published_at = content_service.parse_published_at


def _upsert_content(db: Session, sub: Subscription, item: dict) -> tuple[ContentItem, bool]:
    content, created = content_service.ingest(
        db,
        platform=sub.platform,
        external_id=item["external_id"],
        account_id=sub.account_id,
        source_kind="subscription",
        source_id=sub.id,
        item=item,
        refresh=not sub.only_new,
        on_type_change=content_service.retire_misclassified_asset,
    )
    _touch_source(db, content.id, sub)
    return content, created


def _touch_source(db: Session, content_id: int, sub: Subscription) -> None:
    """同一账号内记录内容的所有订阅来源；取消订阅只停用来源，不删素材。"""
    source = db.scalar(
        select(ContentSource).where(
            ContentSource.content_id == content_id,
            ContentSource.subscription_id == sub.id,
        )
    )
    if source is None:
        source = ContentSource(
            content_id=content_id,
            account_id=sub.account_id,
            subscription_id=sub.id,
            link_kind="subscription",
            source_ref="",
            active=True,
            first_seen_at=datetime.utcnow(),
            last_seen_at=datetime.utcnow(),
        )
        db.add(source)
    else:
        source.active = True
        source.last_seen_at = datetime.utcnow()


def _persist_foundation(
    db: Session, platform: str, source: str, content: ContentItem, item: dict
) -> None:
    """地基写入（creator_profile + raw_payload）。

    增强项：失败只记日志，**绝不翻转本次同步的成功状态**。隔离靠 foundation 内部
    的 SAVEPOINT + 这里兜底的 try/except（防 helper 自身异常）。
    """
    try:
        foundation.upsert_creator(
            db,
            platform,
            item.get("author_id", ""),
            author_name=item.get("author_name", ""),
            avatar=item.get("avatar", ""),
            bio=item.get("bio", ""),
            follower_count=item.get("follower_count", 0),
            following_count=item.get("following_count", 0),
            verified=item.get("verified", False),
            homepage_url=item.get("homepage_url", ""),
            # 只认 author_raw（作者级快照）。绝不用 item["extra"] 兜底：那是**内容级**
            # 附加数据（如抖音播放地址、小红书 xsec_token），写进 creator_profile.raw
            # 会把真实作者资料（含粉丝数）覆盖成下载链接。
            raw=item.get("author_raw") or {},
        )
        foundation.record_raw(
            db, platform, source, item.get("external_id", ""), item, content_id=content.id
        )
    except Exception:  # noqa: BLE001 地基写入是增强项，失败不得翻转本次同步的成功状态
        foundation.rollback_if_broken(db)
        logging.getLogger("platform.sync").exception("地基写入失败，已忽略（不影响本次同步）")


def _record_metric(db: Session, content: ContentItem, item: dict) -> None:
    m = item.get("metrics")
    if not m:
        return
    values = normalize_metrics(m)
    db.add(
        ContentMetricSnapshot(
            content_id=content.id,
            **values,
        )
    )


def _ensure_download(db: Session, content: ContentItem, quality: str = "best") -> None:
    content_service.ensure_download(db, content, quality=quality)


def _backfill_downloads(db: Session, sub: Subscription, *, limit: int) -> tuple[int, int]:
    """把该订阅名下「已入库但还没有可用文件」的视频按本轮剩余额度补进下载队列。

    全量的承诺是**所有视频都下载**，所以这里不看本次抓到了什么，而是回头查这个
    订阅的全部内容。三种情况都要补：

    - 没有 ``media_asset`` 行（历史孤儿内容：只写了 content_item）；
    - ``download_status`` 是 error / pending（下过但失败、或排了没跑）；
    - 状态写着 done 但 ``video_file`` 为空（文件记录丢了，等于没下）。

    ``limit`` 是本轮剩余的「每次同步数量」额度（见 ``run_subscription_sync``）：
    一次全量最多补这么多，其余按最新优先留到下一轮继续补，避免把下载队列瞬间灌爆。
    额度为 0 直接返回，不查库。

    已经在队列里（queued/running）的不重复投递：在 SQL 里直接排除掉，否则它们会
    占满 ``limit``（本轮额度），把真正该补的历史条目挤到下一轮。
    """
    from app.models import JobQueue

    if limit <= 0:
        return 0, 0

    content_ids = select(ContentSource.content_id).where(
        ContentSource.subscription_id == sub.id, ContentSource.active.is_(True)
    )
    # 一次 left join 就把「压根没有素材行」和「有素材行但文件不完整」两类一起捞出来。
    # 不要写成相关子查询（``~select(...).exists()``）：SQLAlchemy 在这里会自动把
    # 外层 ContentItem 卷进子查询的 FROM，直接报 auto-correlation。
    broken_asset = or_(
        MediaAsset.id.is_(None),
        MediaAsset.download_status.in_(("error", "pending")),
        and_(
            MediaAsset.download_status == "done",
            func.coalesce(MediaAsset.video_file, "") == "",
        ),
    )

    # 队列里已有的下载任务：``enqueue`` 的 dedup 会挡住重复投递，但这里要先把
    # 「这一轮到底新排了几个」算准，否则同步结果里那个数字会虚高。
    pending_assets: set[int] = set()
    for payload in db.scalars(
        select(JobQueue.payload).where(
            JobQueue.job_type == "download", JobQueue.status.in_(("queued", "running"))
        )
    ):
        try:
            pending_assets.add(int((payload or {}).get("asset_id")))
        except (TypeError, ValueError):
            continue
    if pending_assets:
        broken_asset = and_(
            broken_asset,
            or_(MediaAsset.id.is_(None), MediaAsset.id.notin_(pending_assets)),
        )

    rows = db.execute(
        select(ContentItem.id, MediaAsset.id)
        .outerjoin(
            MediaAsset,
            and_(
                MediaAsset.content_id == ContentItem.id,
                MediaAsset.deleted_at.is_(None),
            ),
        )
        .where(
            ContentItem.id.in_(content_ids),
            ContentItem.content_type == "video",
            ContentItem.url != "",
            broken_asset,
        )
        .order_by(ContentItem.published_at.desc().nullslast(), ContentItem.id.desc())
        .limit(limit)
    ).all()

    queued = 0
    failed = 0
    for content_id, asset_id in rows:
        try:
            with db.begin_nested():
                content = db.get(ContentItem, content_id)
                if content is None:
                    continue
                asset = db.get(MediaAsset, asset_id) if asset_id is not None else None
                if asset is not None:
                    if asset.id in pending_assets:
                        continue
                    # 失败过的把状态退回 pending 再排：否则 worker 成功写 done 之前，
                    # 素材库会一直显示上一次的红色失败。
                    asset.download_status = "pending"
                    asset.error = ""
                _ensure_download(db, content, sub.download_quality)
            queued += 1
        except Exception:  # noqa: BLE001 单条补下载失败不得中断整轮全量同步
            failed += 1
            logging.getLogger("platform.sync").exception(
                "全量补下载入队失败，已跳过（content_id=%s）", content_id
            )
    return queued, failed


def _finish(
    db: Session,
    run: SyncRun,
    status: str,
    fetched: int = 0,
    added: int = 0,
    error: str = "",
    updated: int = 0,
    queued: int = 0,
) -> SyncRun:
    now = datetime.utcnow()
    run.status = status
    run.fetched = fetched
    run.added = added
    run.updated = updated
    run.queued = queued
    run.error = error[:500]
    run.finished_at = now
    run.heartbeat_at = None
    db.commit()
    db.refresh(run)
    return run
