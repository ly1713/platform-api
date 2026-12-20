"""关注列表 API：把「我跟踪的源」统一到 subscription 一张表上。

设计要点（消除与订阅源的重复）：
- **不再有独立的"关注博主"表**。一条 ``source_type='creator'`` 的 ``Subscription``
  就是"我关注了谁"；``enabled`` 即"是否跟踪这段关注关系"（导入即开启），
  ``sync_videos`` 即"是否同步该博主名下的视频"（默认关闭，必须手动打开），
  ``only_new`` 即"只同步新发布"。
- 博主资料（头像/昵称/简介/粉丝）按 ``(platform, author_id)`` 存 ``creator_profile``，
  与「同步开关」这类关系状态分表，各存一份，因此不可能出现两处开关互相漂移。
- 刷新关注列表 = 把平台上"我关注的人" upsert 成 creator 订阅（默认**开启关系跟踪**，
  与抖小云一致）；但"同步该博主名下视频"是更高一级的手动开关，默认关闭。
  刷新不会改动已有记录的开关。

接口：
- GET    /api/followed-creators            列出我关注的博主（``archived=true`` 列归档）
- POST   /api/followed-creators            关注一个博主（可来自搜索结果；幂等，归档行会复原）
- POST   /api/followed-creators/refresh    从平台拉关注列表并入库（带缓存 + 风控冷却）
- PUT    /api/followed-creators/{id}       {sync_enabled, sync_videos, full_sync} → 写订阅
- POST   /api/followed-creators/{id}/sync  立即同步
- DELETE /api/followed-creators/{id}       归档（软删，可在归档弹窗里复原）
- POST   /api/followed-creators/{id}/restore  从归档复原
"""

import asyncio
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import schemas
from app.core import fetch_cache, search_guard, security
from app.core.crypto import decrypt_credential
from app.db import get_db
from app.domain.capabilities import capability_for, supported_source_types
from app.domain.subscription_switches import set_sync_intent
from app.models import ContentSource, CreatorProfile, PlatformAccount, Subscription
from app.modules import get_adapter
from app.modules.platform_http import (
    PlatformApiError,
    PlatformAuthError,
    PlatformRateLimitError,
)
from app.services.foundation import follower_count_of, upsert_creator
from app.services.subscription_service import find_exact
from app.application.commands.sync import SyncCommandError, enqueue_sync
from app.core.authz import Action, require

router = APIRouter(
    prefix="/api/followed-creators", tags=["followed-creators"],
)

# 支持「关注列表」的平台（其余平台关注列表暂未抽离）
# 同一账号的关注刷新按账号互斥：拉取（single_flight）之外的「读 existing → 插入 →
# 提交」也必须串行，否则两个并发刷新各自读到空集、都插同一批 author_id，整批撞
# 唯一约束回滚（ACC9）。多进程部署下仍由 commit_or_conflict 兜底成 409。
_refresh_locks: dict[int, asyncio.Lock] = {}


def _account_refresh_lock(account_id: int) -> asyncio.Lock:
    lock = _refresh_locks.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[account_id] = lock
    return lock


_PLATFORMS = {"bilibili", "douyin", "youtube", "x", "reddit"}

# 逐条补粉丝/获赞的上限（避免关注几百人时刷新过慢；超出留 0，UI 显示 —）
#
# 只在 B站这类「关注列表接口不返回粉丝数」的平台才需要逐条补（每次一个请求，
# 带 24h 缓存）。抖音的关注列表响应里每个用户**自带** follower_count，补全对
# 它只是重复劳动，却会把上限 60 变成「第 61 个人开始粉丝数显示 —」的假缺口。
# 因此这个上限只约束真正需要联网补的平台，不参与「拉了多少人」的判定。
_STATS_ENRICH_CAP = 60


def _profile_map(db: Session, rows: list[Subscription]) -> dict[tuple[str, str], CreatorProfile]:
    """按 (platform, remote_id) 取博主资料，一次性查完避免 N+1。"""
    keys = {(r.platform, r.remote_id) for r in rows if r.source_type == "creator"}
    if not keys:
        return {}
    profiles = db.scalars(
        select(CreatorProfile).where(CreatorProfile.author_id.in_([a for _p, a in keys]))
    ).all()
    return {(p.platform, p.author_id): p for p in profiles}


def _out(sub: Subscription, profile: CreatorProfile | None) -> dict:
    """把 creator 订阅 + 博主资料合成前端要的"关注博主"结构。

    这里的 ``sync_enabled`` / ``full_sync`` 都是订阅字段的**投影**，
    不再是另一份可独立写入的状态。
    """
    return {
        "id": sub.id,
        "account_id": sub.account_id,
        "platform": sub.platform,
        "author_id": sub.remote_id,
        "author_name": (profile.author_name if profile else "") or sub.title,
        # Keep the historical remote field for API clients; browsers use the
        # same-origin proxy field so they never issue cross-origin image calls.
        "avatar": profile.avatar if profile else "",
        "avatar_url": f"/api/media/avatars/{profile.id}" if profile and profile.avatar else "",
        "home_url": profile.homepage_url if profile else "",
        "signature": profile.bio if profile else "",
        "verified": bool(profile.verified) if profile else False,
        # 列值为 0 时回退原始快照：历史行不必等下次刷新就能显示真实粉丝数。
        "follower_count": follower_count_of(profile),
        "like_count": 0,
        "profile_id": profile.id if profile else None,
        # 关系状态：全部来自 subscription（唯一真相）
        "sync_enabled": sub.enabled,
        "sync_videos": sub.sync_videos,
        "full_sync": not sub.only_new,
        "last_synced_at": sub.last_sync_at.isoformat() if sub.last_sync_at else None,
        # 关注时间用「这一行第一次入库的时间」= Subscription.created_at。
        #
        # 平台没有给我们更准的东西：抖音的关注列表响应里只有粉丝数/昵称/头像，
        # 没有关注时间字段（creator_profile.raw 里 create_time 是**博主**的建号时间，
        # 不是"我关注他"的时间）；B站 list_followings 返回的 FollowedUpper 也只有
        # mid/uname/face/sign。所以这里给的是本系统首次见到这段关注的时间。
        # 首次导入之后的顺序是准的；整批历史关注的先后无法区分，只能按导入批次。
        "followed_at": sub.created_at.isoformat() if sub.created_at else None,
        "archived_at": sub.deleted_at.isoformat() if sub.deleted_at else None,
    }


def _creator_subs(db: Session, *, archived: bool = False) -> list[Subscription]:
    """creator 订阅行。``archived`` 决定看活着的还是归档的，两者绝不同时返回。

    归档 = ``deleted_at`` 非空（软删）。素材、博主资料、来源关系全部保留，
    所以复原只是把 ``deleted_at`` 清掉，不需要重建任何东西。
    """
    condition = (
        Subscription.deleted_at.is_not(None) if archived else Subscription.deleted_at.is_(None)
    )
    return list(
        db.scalars(
            select(Subscription)
            .where(Subscription.source_type == "creator", condition)
            .order_by(Subscription.id)
        ).all()
    )


def list_followed_creators_projection(
    db: Session,
    *,
    platform: str | None = None,
    account_id: int | None = None,
    archived: bool = False,
) -> list[dict]:
    """「关注博主」列表的**纯业务函数**：不碰 FastAPI 参数解析，可直接调用。

    为什么单独抽出来：``/api/skills/followed-creators`` 要复用同一套投影
    （保证 AI 看到的 id 与前端一致），而**直接调用一个路由函数**是错的——
    FastAPI 只在走 HTTP 时才解析参数，直接调用拿到的是 ``Query(False)``
    这种**对象**，它恒为真。历史上就因此走了「只看归档」分支，线上 238 个
    博主始终返回空列表，HTTP 200、无任何报错（MCP 的
    ``list_followed_creators`` 长期 ``count=0``）。

    结论：路由函数只做「解析参数 → 调这里 → 返回」，跨端点复用一律走本函数。
    """
    rows = _creator_subs(db, archived=archived)
    if platform:
        rows = [r for r in rows if r.platform == platform]
    if account_id:
        rows = [r for r in rows if r.account_id == account_id]
    profiles = _profile_map(db, rows)
    if archived:
        # 归档弹窗按"最近归档的在前"排，刚归档的那位一眼能看到。
        rows.sort(key=lambda r: (r.deleted_at, r.id), reverse=True)
    else:
        # 列表顺序交给前端按用户选的排序键处理；这里只保证稳定输出。
        rows.sort(key=lambda r: r.id)
    return [_out(r, profiles.get((r.platform, r.remote_id))) for r in rows]


@router.get("", response_model=list[schemas.FollowedCreatorOut], dependencies=[Depends(require(Action.FOLLOWED_CREATOR_READ))])
def list_followed_creators(
    platform: str | None = None,
    account_id: int | None = None,
    archived: bool = Query(False, description="true = 列出已归档的博主（用于归档弹窗）"),
    db: Session = Depends(get_db),
):
    return list_followed_creators_projection(
        db, platform=platform, account_id=account_id, archived=archived
    )


class FollowCreatorIn(BaseModel):
    platform: str
    author_id: str
    author_name: str = ""
    # 不传/0 时自动选该平台一个可用账号；传入必须是同平台的 active 非系统账号。
    account_id: int | None = None
    # 默认只建立关注关系（不拉视频）；显式 true 才开启「同步并下载」，与页面开关语义一致。
    sync_videos: bool = False


def _resolve_follow_account(
    db: Session, platform: str, account_id: int | None
) -> PlatformAccount:
    if account_id:
        account = db.get(PlatformAccount, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        if account.platform != platform:
            raise HTTPException(
                status_code=422,
                detail=f"账号 #{account_id} 属于 {account.platform}，与要关注的平台 {platform} 不一致",
            )
        if account.is_system or account.status != "active":
            raise HTTPException(status_code=422, detail="账号已停用、系统账号或不可用，无法关注博主")
        return account
    account = db.scalar(
        select(PlatformAccount)
        .where(
            PlatformAccount.platform == platform,
            PlatformAccount.status == "active",
            PlatformAccount.is_system.is_(False),
        )
        .order_by(PlatformAccount.sync_enabled.desc(), PlatformAccount.id)
    )
    if account is None:
        raise HTTPException(
            status_code=409,
            detail=f"没有可用于关注博主的 {platform} 账号，请先在账号中心登录并保持账号在线",
        )
    return account


def _reactivate_creator_sources(db: Session, subscription_id: int) -> None:
    sources = db.scalars(
        select(ContentSource).where(ContentSource.subscription_id == subscription_id)
    ).all()
    for source in sources:
        source.active = True


def follow_creator_projection(
    db: Session,
    *,
    platform: str,
    author_id: str,
    author_name: str = "",
    account_id: int | None = None,
    sync_videos: bool = False,
) -> dict:
    """关注一个博主（搜索结果 → 关注列表/追更写路径的纯业务函数）。

    - 只支持能力清单里具备 ``creator`` 来源的平台（B站/抖音/小红书/知乎）；
      快手等只能关键词采集的平台返回可读 422，不静默建一条永远不会同步的订阅。
    - ``(account_id, 'creator', author_id)`` 有唯一约束：已有活跃行直接复用并确保
      ``enabled=True``，已归档行按用户显式关注意图复原（同时重新启用来源关系）；
      重复调用幂等，不覆盖用户自定义标题，也不会把已开的视频同步关掉。
    - 只有显式传 ``sync_videos=True`` 才调用 ``set_sync_intent`` 同时打开
      ``sync_videos`` 与 ``auto_download``，避免只拉不下载的孤儿内容。
    - 同时按 ``(platform, author_id)`` upsert ``creator_profile``，关注列表立刻有
      昵称可显示；资料失败不影响订阅关系本身。
    """
    platform = (platform or "").strip().lower()
    cap = capability_for(platform)
    if cap is None:
        from app.domain.capabilities import CAPABILITIES

        known = " / ".join(
            p for p, c in CAPABILITIES.items() if "creator" in c.source_types
        )
        raise HTTPException(
            status_code=422,
            detail=f"未知平台 {platform!r}，支持按博主关注的平台：{known}",
        )
    if "creator" not in supported_source_types(platform):
        raise HTTPException(
            status_code=422,
            detail=f"{cap.label}暂不支持按博主关注/追更，只能在关键词采集里查看内容",
        )
    author_id = str(author_id or "").strip()
    if not author_id:
        raise HTTPException(
            status_code=422, detail="author_id 不能为空（请使用搜索结果里的 author_id）"
        )
    if len(author_id) > 128:
        raise HTTPException(status_code=422, detail="author_id 过长（最多 128 字符）")
    author_name = str(author_name or "").strip()

    account = _resolve_follow_account(db, platform, account_id)
    account_pk = account.id

    last_exc: IntegrityError | None = None
    for attempt in range(2):
        existing = find_exact(db, account_pk, "creator", author_id)
        if existing is not None:
            sub = existing
            if sub.deleted_at is not None:
                # 显式关注 = 用户主动要重新建立关系，归档行直接复原而不是报 409。
                sub.deleted_at = None
                _reactivate_creator_sources(db, sub.id)
            sub.enabled = True
            if author_name and (not sub.title or sub.title == sub.remote_id):
                sub.title = author_name[:256]
            if sync_videos:
                set_sync_intent(sub, on=True)
            profile = upsert_creator(db, platform, author_id, author_name=author_name)
            try:
                db.commit()
            except IntegrityError as exc:
                db.rollback()
                last_exc = exc
                if attempt == 0:
                    continue
                break
            db.refresh(sub)
            if profile is not None:
                db.refresh(profile)
            return _out(sub, profile)

        sub = Subscription(
            account_id=account_pk,
            platform=platform,
            source_type="creator",
            remote_id=author_id,
            title=(author_name or author_id)[:256],
            enabled=True,
        )
        if sync_videos:
            set_sync_intent(sub, on=True)
        db.add(sub)
        try:
            db.flush()
        except IntegrityError as exc:
            # 并发：另一个请求刚插入同一 (account, 'creator', author_id)。
            # 回滚后下一轮会读到那一行并复用，保持幂等。
            db.rollback()
            last_exc = exc
            if attempt == 0:
                continue
            break
        profile = upsert_creator(db, platform, author_id, author_name=author_name)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            last_exc = exc
            if attempt == 0:
                continue
            break
        db.refresh(sub)
        if profile is not None:
            db.refresh(profile)
        return _out(sub, profile)

    raise HTTPException(status_code=409, detail="关注创建冲突，请刷新后重试") from last_exc


@router.post("", response_model=schemas.FollowedCreatorOut, dependencies=[Depends(require(Action.FOLLOWED_CREATOR_MANAGE))])
def follow_creator(body: FollowCreatorIn, db: Session = Depends(get_db)):
    return follow_creator_projection(
        db,
        platform=body.platform,
        author_id=body.author_id,
        author_name=body.author_name,
        account_id=body.account_id,
        sync_videos=body.sync_videos,
    )


class RefreshIn(BaseModel):
    account_id: int
    force: bool = False  # 跳过缓存强制拉取（仍受风控冷却限制）


def _followings_key(account) -> str:
    return f"followings:{account.platform}:{account.id}"


async def _enrich_stats(db: Session, adapter, account, credential, items: list[dict]) -> None:
    """按 24h 缓存补全粉丝数（仅对有该能力的平台）。

    这是**增强**而非覆盖：平台自己在关注列表响应里带回的 follower_count 是权威值，
    只有补到了更大的数字才覆盖。取不到就保留原值，
    绝不能因为一次补全失败就把真实粉丝数写成 0。
    """
    fetcher = getattr(adapter, "fetch_follower_count", None)
    if fetcher is None:
        return
    for item in items[:_STATS_ENRICH_CAP]:
        author_id = str(item.get("author_id") or "").strip()
        if not author_id:
            continue
        key = f"stats:{account.platform}:{author_id}"
        cached = fetch_cache.get_cache(db, key)
        if cached is not None:
            # 命中缓存：同样只在缓存里有有效数字时才覆盖
            cached_count = int(cached.get("follower_count") or 0)
            if cached_count:
                item["follower_count"] = cached_count
            continue
        try:
            count = int(await fetcher(credential, author_id))
        except Exception:  # noqa: BLE001 统计是增强项，失败不影响关注列表
            continue                      # 保留关注列表自带的粉丝数，不写 0
        if count:
            item["follower_count"] = count
            fetch_cache.set_cache(db, key, {"follower_count": count}, ttl_seconds=fetch_cache.TTL_STATS)
    db.commit()


@router.post("/refresh", response_model=schemas.FollowedRefreshOut, dependencies=[Depends(require(Action.FOLLOWED_CREATOR_MANAGE))])
async def refresh(body: RefreshIn, db: Session = Depends(get_db)):
    """刷新关注列表：默认走 6h 缓存（不频繁拉取）；风控冷却期内只读缓存。

    只做「新增没见过的关注」+「更新已有关注的资料」，**不碰用户已设的开关**：
    新导入的关注默认开启关系跟踪（关注列表默认同步），但绝不改动已有记录的开关。
    平台列表可能因分页/风控只返回一部分，据此判取关会误关用户开着的同步。
    返回 ``cached``/``cooling`` 供 UI 提示。
    """
    account = db.get(PlatformAccount, body.account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    if account.platform not in _PLATFORMS:
        raise HTTPException(status_code=400, detail=f"暂不支持拉取 {account.platform} 的关注列表")
    # ``unchecked`` 是刚新建/刚换凭证、尚未体检的状态：用户主动点「刷新关注」
    # 时允许尝试（真实调用会验证登录态并标 expired），但已经明确不可用的
    # deleted/expired/error 必须挡在源头，不能拿废凭证反复出站。
    if account.is_system or account.status not in ("active", "unchecked"):
        raise HTTPException(status_code=422, detail="账号已停用、系统账号或不可用")
    if not bool(account.sync_enabled):
        from app.services.account_state import SILENT_MESSAGE

        raise HTTPException(status_code=409, detail=SILENT_MESSAGE)
    if account.credential is None:
        raise HTTPException(status_code=400, detail="账号未录入凭证，请先在账号中心登录")

    adapter = get_adapter(account.platform)
    lister = getattr(adapter, "list_followings", None)
    if lister is None:
        raise HTTPException(status_code=400, detail=f"{adapter.label} 暂不支持拉取关注列表")

    cache_key = _followings_key(account)
    cached = fetch_cache.get_cache(db, cache_key)
    remain = search_guard.active_cooldown_remaining(db, account.platform, account.id)
    cooling = remain > 0

    from_cache = False
    if cached is not None and (not body.force or remain > 0):
        items = cached.get("items") or []
        from_cache = True
    elif remain > 0:
        raise HTTPException(
            status_code=429,
            detail=f"平台风控冷却中，约 {max(1, remain // 60)} 分钟后可再拉取（当前无缓存可展示）",
            headers={"Retry-After": str(remain)},
        )
    else:
        credential = decrypt_credential(account.credential.ciphertext)

        async def _fetch():
            # 显式传 ``limit=None`` = 拉全，不依赖适配器默认值。这里曾经是
            # ``lister(credential)``：适配器默认 limit=200，于是关注 508 人的
            # 账号只入库前 200 个（线上实测 id 1–200 同一批创建），剩下的既不
            # 报错也永远进不来。**「取我的全部关注」是一个不允许有上限的操作**，
            # 依赖别人给的默认值就等于把上限藏起来了。
            return await lister(credential, limit=None)

        def _mark_expired(exc: Exception) -> None:
            account.status = "expired"
            account.status_message = str(exc)[:512]
            account.last_checked_at = datetime.utcnow()

        def _cool_and_raise(exc: Exception, kind: str) -> None:
            remain = search_guard.record_risk_cooldown(
                db, account.platform, account.id, op="followings", kind=kind
            )
            db.commit()
            raise HTTPException(
                status_code=429 if kind == "rate_limit" else 503,
                detail=f"平台风控：{exc}（已冷却约 {max(1, remain // 60)} 分钟）",
                headers={"Retry-After": str(remain)},
            )

        try:
            items = await fetch_cache.single_flight(cache_key, _fetch)
        except PlatformAuthError as exc:
            # 登录态失效：明确标账号 expired，等用户重新登录。
            _mark_expired(exc)
            db.commit()
            raise HTTPException(
                status_code=409,
                detail=f"账号登录态已失效，请重新登录：{exc}",
            ) from exc
        except PlatformRateLimitError as exc:
            _cool_and_raise(exc, search_guard.classify_search_failure(exc))
        except PlatformApiError as exc:
            raise HTTPException(
                status_code=503 if exc.retryable else 422,
                detail=f"拉取关注列表失败：{exc}",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            kind = search_guard.classify_search_failure(exc)
            if kind == "auth":
                _mark_expired(exc)
                db.commit()
                raise HTTPException(
                    status_code=409,
                    detail=f"账号登录态已失效，请重新登录：{exc}",
                ) from exc
            if kind in ("risk", "rate_limit"):
                _cool_and_raise(exc, kind)
            raise HTTPException(status_code=502, detail=f"拉取关注列表失败: {exc}") from exc
        try:
            await _enrich_stats(db, adapter, account, credential, items)
        except Exception:  # noqa: BLE001 统计是增强项
            db.rollback()
        fetch_cache.set_cache(db, cache_key, {"items": items}, ttl_seconds=fetch_cache.TTL_FOLLOWINGS)
        db.commit()

    async with _account_refresh_lock(account.id):
        # 已入库的 creator 订阅：按 remote_id 索引，用于判断"新增还是更新"。
        # 必须包含**软删**的行：唯一约束 (account_id, source_type, remote_id) 不看 deleted_at，
        # 若把它排除在外，重复关注同一个博主时既建不了新行、又不会复活旧行，会永久消失。
        existing = {
            s.remote_id: s
            for s in db.scalars(
                select(Subscription).where(
                    Subscription.account_id == account.id, Subscription.source_type == "creator"
                )
            ).all()
        }

        count = 0
        archived_seen = 0
        for item in items:
            author_id = str(item.get("author_id") or "").strip()
            if not author_id:
                continue
            count += 1
            sub = existing.get(author_id)
            if sub is not None and sub.deleted_at is not None:
                # 平台仍在关注、但用户归档过：计入「保持归档」的提示人数，
                # 让前端能解释「拉了多少人 / 其中多少在归档里」。
                archived_seen += 1
            if sub is None:
                # 新关注：默认**开启关注关系跟踪**（对齐抖小云：关注列表默认同步），
                # 但「同步该博主名下视频」（sync_videos）默认关闭，需要用户手动打开。
                sub = Subscription(
                    account_id=account.id,
                    platform=account.platform,
                    source_type="creator",
                    remote_id=author_id,
                    title=str(item.get("author_name") or author_id),
                    enabled=True,
                )
                db.add(sub)
                # 同一页里同一个 author_id 重复出现时，后面的迭代必须命中这一行，
                # 否则会重复 INSERT 撞唯一约束（或同一页生成两条）。
                existing[author_id] = sub
            else:
                # **归档是用户意图，刷新不许推翻。**
                #
                # 这里原来会无脑复活软删行（``sub.deleted_at = None``），理由是"平台
                # 侧还在关注，所以不是取关"。但「归档」按钮在界面上明确写着
                # 「归档后它不再出现在关注列表」——用户点归档就是要求它别回来。
                # 两者的区别不是数据，而是**意图**：这条行只会在用户点归档时被软删，
                # 平台上真取关我们从来不去动它（见函数末尾"不回收已取关的人"）。
                # 所以「有软删时间戳」= 用户归档过，与平台是否还关注无关。
                #
                # 这个缺陷被"只拉前 200 个"长期掩盖：关注 500+、归档 34 个时，大部分
                # 归档的人根本不在前 200 条里，永远遇不到。一旦取数改成拉全（本次
                # 修复），下一次刷新就会把 33 个归档博主一次性全部拽回列表。
                # 保持归档状态，只更新资料（昵称/头像可能变了），不动 deleted_at。
                if not sub.title:
                    sub.title = str(item.get("author_name") or author_id)
            # 顺带补一次标题（昵称可能改过）
            if item.get("author_name"):
                sub.title = str(item["author_name"])
            # 博主资料写 creator_profile（与关系状态分表，各存一份）
            upsert_creator(
                db,
                account.platform,
                author_id,
                author_name=str(item.get("author_name") or ""),
                avatar=str(item.get("avatar") or ""),
                bio=str(item.get("signature") or ""),
                follower_count=int(item.get("follower_count") or 0),
                verified=bool(item.get("verified", False)),
                homepage_url=str(item.get("home_url") or ""),
                raw=item.get("raw") or {},
            )

        # 不再回收已取关的人：刷新只负责"新增 + 更新"，**绝不动用户设置的同步开关**。
        # 原因：平台关注列表可能因为分页/风控只返回一部分，若据此判定"取关了"并关闭同步，
        # 会把用户明明开着的同步误关掉。要停止跟踪某个人，请显式「移除」。
        from app.core.db_ops import commit_or_conflict

        commit_or_conflict(db)
    return {"count": count, "cached": from_cache, "cooling": cooling, "archived": archived_seen}


class ToggleIn(BaseModel):
    sync_enabled: bool | None = None
    full_sync: bool | None = None
    # 二级开关：是否同步该博主名下视频（与"关注关系"分开，默认关闭）。
    sync_videos: bool | None = None


def _get_creator_sub(fc_id: int, db: Session, *, allow_archived: bool = False) -> Subscription:
    """取一条 creator 订阅。默认只接受"活着"的行。

    ``allow_archived`` 给归档/复原用：这两个动作本来就是针对已归档的行，
    若沿用默认过滤，归档接口会对一条已经归档的行返回 404（重复点击就报错），
    复原接口则永远找不到要复原的那一行。
    """
    sub = db.get(Subscription, fc_id)
    if sub is None or sub.source_type != "creator":
        raise HTTPException(status_code=404, detail="关注博主不存在")
    if not allow_archived and sub.deleted_at is not None:
        raise HTTPException(status_code=404, detail="关注博主不存在")
    return sub


@router.put("/{fc_id}", response_model=schemas.FollowedCreatorOut, dependencies=[Depends(require(Action.FOLLOWED_CREATOR_MANAGE))])
def update_followed_creator(fc_id: int, body: ToggleIn, db: Session = Depends(get_db)):
    """改同步开关。直接写 subscription —— 前端两个入口读写的是同一行，不可能漂移。"""
    from app.domain.subscription_switches import set_sync_intent

    sub = _get_creator_sub(fc_id, db)
    if body.sync_enabled is not None:
        sub.enabled = body.sync_enabled
    if body.sync_videos is not None:
        # 「同步博主视频」是一个意图，不是两个：写它必须**同时**写 auto_download。
        # 只写 sync_videos 会造出「内容进了 content_item、media_asset 里没有」的
        # 孤儿数据，素材库（MediaAsset JOIN ContentItem）里永远看不到。
        set_sync_intent(sub, on=body.sync_videos)
        # 打开"同步博主视频"必然要先跟踪这段关注关系，否则同步会被直接拒绝。
        if body.sync_videos:
            sub.enabled = True
    if body.full_sync is not None:
        sub.only_new = not body.full_sync
    db.commit()
    db.refresh(sub)
    profiles = _profile_map(db, [sub])
    return _out(sub, profiles.get((sub.platform, sub.remote_id)))


@router.post("/{fc_id}/sync", status_code=202, response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.FOLLOWED_CREATOR_MANAGE))])
async def sync_now(fc_id: int, db: Session = Depends(get_db)):
    """立即同步该博主：先确保同步开启，再提交一个同步任务。"""
    from app.domain.subscription_switches import set_sync_intent

    sub = _get_creator_sub(fc_id, db)
    # 立即同步等于是用户显式要这个博主的视频：把同步意图整组打开，再跑一次。
    sub.enabled = True
    set_sync_intent(sub, on=True)
    db.commit()
    db.refresh(sub)
    try:
        job = enqueue_sync(db, sub.id, force=True)
    except SyncCommandError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"job_id": job.id, "status": "queued"}


@router.delete("/{fc_id}", response_model=schemas.UnfollowOut, dependencies=[Depends(require(Action.FOLLOWED_CREATOR_MANAGE))])
def unfollow(fc_id: int, db: Session = Depends(get_db)):
    """归档：软删该 creator 订阅，并停用其来源关系（已入库素材一律保留）。

    与 `DELETE /api/subscriptions/{id}` 保持同一保留策略（设计 v0.4「删得稳」）：
    归档/删订阅/删账号都只停用来源，绝不物理删除素材或内容。

    归档**不动** ``sync_videos``：复原时要回到用户原来设的样子，
    这个开关是用户的意图，不是归档状态的一部分。``enabled`` 会被置 False
    （停掉对这段关注关系的跟踪），复原时恢复为 True。
    """
    sub = _get_creator_sub(fc_id, db, allow_archived=True)
    sources = db.scalars(
        select(ContentSource).where(ContentSource.subscription_id == sub.id)
    ).all()
    for source in sources:
        source.active = False
    sub.enabled = False
    # 重复归档不应刷新时间戳：否则归档弹窗里那条"归档于"会一直往后跳。
    if sub.deleted_at is None:
        sub.deleted_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "deactivated_sources": len(sources), "kept_contents": len(sources)}


@router.post("/{fc_id}/restore", response_model=schemas.FollowedCreatorOut, dependencies=[Depends(require(Action.FOLLOWED_CREATOR_MANAGE))])
def restore(fc_id: int, db: Session = Depends(get_db)):
    """从归档复原：清掉 ``deleted_at``，恢复跟踪关系并重新启用来源关系。

    - 复活订阅行：不需要新建任何东西，素材、博主资料、历史同步记录都还在原位。
    - 重新启用该订阅产生的 ``ContentSource``：归档时被停用，复原要一起恢复，
      否则素材虽然还在库里，却不再算作这段关注的来源。
    - ``sync_videos`` 保持原值：归档不修改它，复原也不该顺手打开
      「同步博主名下视频」这个更重的开关。
    """
    sub = _get_creator_sub(fc_id, db, allow_archived=True)
    if sub.deleted_at is None:
        raise HTTPException(status_code=409, detail="该博主不在归档中，无需复原")
    sub.deleted_at = None
    sub.enabled = True
    sources = db.scalars(
        select(ContentSource).where(ContentSource.subscription_id == sub.id)
    ).all()
    for source in sources:
        source.active = True
    db.commit()
    db.refresh(sub)
    profiles = _profile_map(db, [sub])
    return _out(sub, profiles.get((sub.platform, sub.remote_id)))
