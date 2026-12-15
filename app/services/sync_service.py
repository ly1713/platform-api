"""订阅同步服务：把某账号下的收藏夹/关注博主/合集的新内容拉进 content_item，
并按 auto_download 决定是否给 media_asset 建下载任务。

真实的"列远端源"和"拉取内容列表"由各平台适配器提供（见 modules/*.py 的
list_sources / fetch_source）。这里只做编排：取凭证 -> 调适配器 -> 去重入库 ->
建素材与下载任务 -> 写 sync_run。

注意：真实平台数据需要用户已登录的有效 Cookie 才能拉到。没有凭证或凭证失效时，
sync_run 记 error，不影响平台其他部分。
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core import events
from app.core.crypto import decrypt_credential
from app.core.queue import enqueue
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
from app.services import foundation
from app.domain.metrics import normalize_metrics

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
        status="running",
        started_at=now,
        heartbeat_at=now,
    )
    db.add(run)
    # 无论成败都记一次尝试时间：调度器据此退避，避免失败订阅被反复入队打平台
    # （风控期尤其重要）。
    subscription.last_attempt_at = now
    db.commit()
    db.refresh(run)

    if subscription.deleted_at is not None:
        return _finish(db, run, "error", error="订阅已删除，拒绝同步")
    # 关注列表默认同步的是「关注关系」；拉取博主名下视频是二级手动开关（sync_videos）。
    # 未开启时拒绝拉取，避免"看着开着、其实没同步"的假象。
    if subscription.source_type == "creator" and not subscription.sync_videos:
        return _finish(db, run, "error", error="未开启「同步博主视频」（该开关需手动打开）")
    account = db.get(PlatformAccount, subscription.account_id)
    if account is None or account.credential is None:
        return _finish(db, run, "error", error="账号不存在或未录入凭证")
    if account.status != "active":
        return _finish(db, run, "error", error=f"账号已停用或不可用（status={account.status}）")
    if not bool(account.sync_enabled):
        from app.services.account_state import SILENT_MESSAGE

        return _finish(db, run, "error", error=SILENT_MESSAGE)

    adapter = get_adapter(subscription.platform)
    try:
        from app.domain.capabilities import require_source_type
        from app.domain.download import DownloadPolicy

        require_source_type(subscription.platform, subscription.source_type)
        DownloadPolicy(subscription.download_quality).validate_for(subscription.platform)
    except ValueError as exc:
        return _finish(db, run, "error", error=str(exc))
    fetch = getattr(adapter, "fetch_source", None)
    if fetch is None:
        return _finish(db, run, "error", error=f"{adapter.label} 暂不支持订阅同步")

    # 本次同步的条数上限。两个档位是两种意图，不能用同一个上限：
    # - **增量**（only_new=True，默认）：只关心「从现在开始的新视频」，按设置页的随机
    #   批量区间取一次（照抄抖小云 BatchCount），并受 _SYNC_FETCH_LIMIT 约束。
    # - **全量**（only_new=False）：要往回翻到该来源名下所有视频，用增量那 10~18 条的
    #   批量只会每次翻到同一页最新内容，永远摸不到老视频，所以直接顶到天花板。
    full = not subscription.only_new
    from app.core.sync_settings import get_sync_settings, pick_batch_size

    if full:
        fetch_limit = _FULL_FETCH_CEIL
    else:
        batch = pick_batch_size(get_sync_settings(db))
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
            return _finish(db, run, "error", error=f"账号登录态已失效，请重新登录：{exc}")
        except PlatformRateLimitError as exc:
            return _finish(db, run, "error", error=f"平台风控冷却：{exc}")
        except PlatformError as exc:
            return _finish(db, run, "error", error=f"拉取失败: {exc}")
    except Exception as exc:  # noqa: BLE001 网络/风控异常不应让平台崩
        return _finish(db, run, "error", error=f"拉取失败: {exc}")

    fetched_count = len(items)
    items = _apply_sync_settings(items, subscription, full=full)

    added = 0
    updated = 0
    touched: list[ContentItem] = []
    for item in items:
        content, is_new = _upsert_content(db, subscription, item)
        _persist_foundation(db, subscription.platform, "subscription", content, item)
        _record_metric(db, content, item)
        touched.append(content)
        if is_new:
            added += 1
            if subscription.auto_download and content.content_type == "video":
                _ensure_download(db, content, subscription.download_quality)
        elif full:
            # 全量同步会覆盖刷新已有内容：必须能观测到"确实刷新了几条"。
            updated += 1

    # 全量 = **该来源名下所有视频都要落到本地**，而不只是"这次抓到的那几条刷新了标题"。
    # 已入库但没下载（历史孤儿内容、下载失败、文件丢了）的视频在这里统一补进下载队列。
    # 增量档不碰这一步：增量的语义就是"从现在开始的新视频"。
    queued = 0
    if full and subscription.auto_download:
        queued = _backfill_downloads(db, subscription)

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
        db, run, "success", fetched=fetched_count, added=added, updated=updated, queued=queued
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
    from app.core import fetch_cache
    from app.modules.platform_http import (
        PlatformAuthError,
        PlatformRateLimitError,
        looks_like_risk as http_looks_like_risk,
    )

    use_cache = sub.source_type == "creator"
    cache_key = f"creator_videos:{sub.platform}:{sub.account_id}:{sub.remote_id}"
    cooldown_key = f"cooldown:{sub.platform}:{sub.account_id}:videos"
    if use_cache and not (force or full):
        cached = fetch_cache.get_cache(db, cache_key)
        if cached is not None:
            return cached.get("items") or []
    if fetch_cache.is_cooling(db, cooldown_key):
        remain = fetch_cache.cooldown_remaining(db, cooldown_key)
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
    except PlatformRateLimitError:
        fetch_cache.set_cooldown(db, cooldown_key)
        db.commit()
        raise
    except Exception as exc:  # noqa: BLE001
        if fetch_cache.looks_like_risk(str(exc)) or http_looks_like_risk(str(exc)):
            fetch_cache.set_cooldown(db, cooldown_key)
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


def _parse_published_at(value) -> datetime | None:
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


# only_new=False 时允许被本次拉取值刷新的可变字段。
_REFRESH_FIELDS = ("title", "url", "cover_url", "author_name")


def _refresh_extra(existing: dict | None, fresh: dict | None) -> dict | None:
    """全量刷新时合并 extra：平台的直链会过期，必须换成这次拉的。

    不能整体覆盖：其它平台（如小红书）在 extra 里存的是自己抓取的上下文
    （``xsec_token``），本次响应不一定带，整体覆盖会把它抹掉。
    合并方向按 key 逐个来 —— 本次带了就用本次的，没带就留旧值，
    本次明确给了空值（比如图文帖的 ``download_url: ""``）也要盖上去。
    """
    if not isinstance(fresh, dict):
        return None
    merged = dict(existing or {})
    merged.update(fresh)
    return merged


def _retire_misclassified_asset(db: Session, content: ContentItem, fresh_type: str) -> None:
    """内容改了类型（视频→图文）时，把旧的"视频"素材记录作废。

    真实场景：抖音图文帖曾被当成视频，``media_asset.download_status=done``、
    ``video_file`` 实际是 2.6MB 的 m4a。只把 ``content_item.content_type`` 改对还不够
    —— 素材库会继续把那个音频文件当"视频已下载"，全量的补下载也永远碰不到它
    （状态是 done、文件名非空，不在补下载的缺口里）。

    这里把状态退回 ``pending`` 并清空文件名与错误：列表上不再谎报"完成"，
    同时它自动落进 ``_backfill_downloads`` 的缺口（``pending`` 那一支），
    由全量决定是否重下。绝不替用户删文件。
    """
    asset = db.scalar(select(MediaAsset).where(MediaAsset.content_id == content.id))
    if asset is None or asset.download_status != "done":
        return
    if fresh_type == "video":
        return  # 反向纠正（图文→视频）不带旧文件，交给补下载
    asset.download_status = "pending"
    asset.error = f"平台把这条改判为{fresh_type}，原先下载的文件作废，待重新处理"
    asset.video_file = ""
    asset.audio_file = ""
    asset.updated_at = datetime.utcnow()


def _upsert_content(db: Session, sub: Subscription, item: dict) -> tuple[ContentItem, bool]:
    # 平台返回的文案可能超长（抖音长简介上千字），先按列宽截断再入库，
    # 否则 PG 直接 StringDataRightTruncation。
    item = foundation.normalize_content_fields(item)
    existing = db.scalar(
        select(ContentItem).where(
            ContentItem.platform == sub.platform,
            ContentItem.external_id == item["external_id"],
            ContentItem.account_id == sub.account_id,
        )
    )
    if existing:
        _touch_source(db, existing.id, sub)
        if not sub.only_new:
            # 覆盖更新：用本次拉到的值刷新可变字段（空值不覆盖，避免拉取缺字段时清空）。
            for field in _REFRESH_FIELDS:
                value = item.get(field)
                if value:
                    setattr(existing, field, value)
            # content_type 与 extra 也要刷：分类是会变的（抖音图文帖曾被当成视频，
            # 直链是背景音乐）。不刷这两项，全量同步会一直拿着那条假视频反复下载，
            # 「全量 = 所有视频都下载」就永远修不干净。
            fresh_type = item.get("content_type")
            if fresh_type and existing.content_type != fresh_type:
                _retire_misclassified_asset(db, existing, fresh_type)
                existing.content_type = fresh_type
            merged = _refresh_extra(existing.extra, item.get("extra"))
            if merged is not None:
                existing.extra = merged
        return existing, False
    content = ContentItem(
        account_id=sub.account_id,
        platform=sub.platform,
        external_id=item["external_id"],
        content_type=item.get("content_type", "video"),
        title=item.get("title", ""),
        author_name=item.get("author_name", ""),
        author_id=item.get("author_id", ""),
        url=item.get("url", ""),
        cover_url=item.get("cover_url", ""),
        published_at=_parse_published_at(item.get("published_at")),
        source_kind="subscription",
        source_id=sub.id,
        extra=item.get("extra", {}),
    )
    db.add(content)
    db.flush()
    _touch_source(db, content.id, sub)
    return content, True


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
    asset = db.scalar(select(MediaAsset).where(MediaAsset.content_id == content.id))
    if asset is None:
        asset = MediaAsset(content_id=content.id, download_status="pending")
        db.add(asset)
        db.flush()
    enqueue(
        db,
        "download",
        {"asset_id": asset.id, "url": content.url, "quality": quality},
        commit=False,
    )


# 全量补下载一次最多排多少个。全量是"往回翻到全部视频"，一个老博主可能有几百条；
# 一次全塞进队列会把下载通道占满好几小时（下载是串行 + 随机间隔的）。分批推进，
# 每轮同步继续补，用户看到的是"越来越全"，而不是队列被瞬间灌爆。
_BACKFILL_BATCH = 200


def _backfill_downloads(db: Session, sub: Subscription) -> int:
    """把该订阅名下「已入库但还没有可用文件」的视频重新排进下载队列。

    全量的承诺是**所有视频都下载**，所以这里不看本次抓到了什么，而是回头查这个
    订阅的全部内容。三种情况都要补：

    - 没有 ``media_asset`` 行（历史孤儿内容：只写了 content_item）；
    - ``download_status`` 是 error / pending（下过但失败、或排了没跑）；
    - 状态写着 done 但 ``video_file`` 为空（文件记录丢了，等于没下）。

    已经在队列里（queued/running）的不重复投递：``enqueue`` 自己的 dedup 会挡住，
    这里先查一遍是为了把 ``queued`` 计数报准。
    """
    from app.models import JobQueue

    content_ids = select(ContentSource.content_id).where(
        ContentSource.subscription_id == sub.id, ContentSource.active.is_(True)
    )
    # 一次 left join 就把「压根没有素材行」和「有素材行但文件不完整」两类一起捞出来。
    # 不要写成相关子查询（``~select(...).exists()``）：SQLAlchemy 在这里会自动把
    # 外层 ContentItem 卷进子查询的 FROM，直接报 auto-correlation。
    broken_asset = or_(
        MediaAsset.id.is_(None),
        and_(
            MediaAsset.deleted_at.is_(None),
            or_(
                MediaAsset.download_status.in_(("error", "pending")),
                and_(
                    MediaAsset.download_status == "done",
                    func.coalesce(MediaAsset.video_file, "") == "",
                ),
            ),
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

    rows = db.execute(
        select(ContentItem.id, MediaAsset.id)
        .outerjoin(MediaAsset, MediaAsset.content_id == ContentItem.id)
        .where(
            ContentItem.id.in_(content_ids),
            ContentItem.content_type == "video",
            ContentItem.url != "",
            broken_asset,
        )
        .order_by(ContentItem.published_at.desc().nullslast(), ContentItem.id.desc())
        .limit(_BACKFILL_BATCH)
    ).all()

    queued = 0
    for content_id, asset_id in rows:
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
    return queued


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
