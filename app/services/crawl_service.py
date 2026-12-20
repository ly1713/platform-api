"""关键词采集服务：调 modules/crawler 搜索内容，去重入库 content_item，
存指标快照，按 to_candidate 决定是否给视频建下载素材。

抓取已全部抽离为纯 Python（bilibili/douyin/xhs/kuaishou/zhihu，见 modules/crawler/），
用账号中心的 Cookie 直接抓取；需要运行时签名的平台由受管浏览器完成。
没有可用账号或被风控时，crawl_run 记 error，不影响平台其他部分。
"""

import asyncio
import logging
import math
import random
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.core import events, search_guard
from app.core.crypto import decrypt_credential
from app.models import (
    ContentItem,
    ContentMetricSnapshot,
    CrawlRun,
    CrawlTask,
    MediaAsset,
    PlatformAccount,
    Subscription,
)
from app.domain.capabilities import CRAWL_PLATFORMS
from app.modules import crawler
from app.modules.platform_http import PlatformAuthError, PlatformRateLimitError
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


def _eligible_crawl_accounts(db: Session, platform: str) -> list[PlatformAccount]:
    """所有可参与采集/试搜的账号：active + 非系统 + 非沉默期。"""
    return list(
        db.scalars(
            select(PlatformAccount).where(
                PlatformAccount.platform == platform,
                PlatformAccount.status == "active",
                PlatformAccount.is_system.is_(False),
                PlatformAccount.sync_enabled.is_(True),  # 沉默期账号不参与采集
            )
        ).all()
    )


def _pick_crawl_account(db: Session, platform: str, requested_id: int | None = None) -> PlatformAccount | None:
    """选本次采集账号：指定优先；否则最久未用优先、随机打散，避免固定用一个。"""
    if requested_id is not None:
        return db.scalar(
            select(PlatformAccount).where(
                PlatformAccount.id == requested_id,
                PlatformAccount.platform == platform,
                PlatformAccount.status == "active",
                PlatformAccount.is_system.is_(False),
                PlatformAccount.sync_enabled.is_(True),  # 沉默期账号不参与采集
            )
        )
    candidates = _eligible_crawl_accounts(db, platform)
    if not candidates:
        return None
    random.shuffle(candidates)
    candidates.sort(key=lambda a: (a.last_crawl_used_at is not None, a.last_crawl_used_at or datetime.min))
    return candidates[0]


def _account_cookie(account: PlatformAccount | None) -> str:
    if account is None or account.credential is None:
        return ""
    cred = decrypt_credential(account.credential.ciphertext)
    # B站凭证是分字段的，拼成 cookie 串；其余平台本就存整段 cookie
    if "sessdata" in cred:
        parts = [f"SESSDATA={cred.get('sessdata','')}", f"bili_jct={cred.get('bili_jct','')}",
                 f"buvid3={cred.get('buvid3','')}", f"DedeUserID={cred.get('dedeuserid','')}"]
        return "; ".join(p for p in parts if not p.endswith("="))
    return cred.get("cookie", "")


def _account_credential(account: PlatformAccount | None) -> dict:
    """账号凭证明文 dict（供分字段凭证的平台使用，如 Reddit OAuth）；无凭证返回空 dict。"""
    if account is None or account.credential is None:
        return {}
    cred = decrypt_credential(account.credential.ciphertext)
    return cred if isinstance(cred, dict) else {}


# ============================================================
# 试搜（只读，不落库）
# ============================================================


class KeywordSearchError(Exception):
    """搜索失败：携带 HTTP 状态码、机器可读错误码、是否可重试与 Retry-After。

    路由层会把这些字段翻成 HTTP 响应头；MCP 再把它们转成可读提示，避免 Agent
    把「风控冷却中」误当成普通 500 立刻重试。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = "SEARCH_FAILED",
        retryable: bool = False,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds

    def headers(self) -> dict[str, str]:
        headers = {
            "X-Search-Error-Code": self.code,
            "X-Search-Retryable": "true" if self.retryable else "false",
        }
        if self.retry_after_seconds is not None:
            headers["Retry-After"] = str(max(1, int(self.retry_after_seconds)))
        return headers


def _search_account_error_message(platform: str, account_id: int | None) -> str:
    want = f"指定的账号 #{account_id}" if account_id is not None else "该平台没有可用的 active 账号"
    return (
        f"没有可用于搜索的账号：{want}。请先在「账号」页完成 {platform} 登录，"
        "或确认账号状态为在线且未处于沉默期。"
    )


def _annotate_follow_state(db: Session, response: dict) -> dict:
    """给搜索结果逐条补关注状态，供 UI 显示「已关注」、供 Agent 决定是否 follow。

    判断维度是**本次搜索使用的账号**（``response.account_id``）：同一位博主可能被
    账号 A 关注、账号 B 未关注。归档行不算已关注（重新 follow 会将其复原）。
    只读查询，不改变搜索结果本身；缓存里存的是原始条目，每次返回时动态补状态，
    因此关注后即使命中搜索缓存也能立刻看到 ``followed=true``。
    """
    raw_items = response.get("items") or []
    items = [dict(raw) if isinstance(raw, dict) else raw for raw in raw_items]
    response["items"] = items

    platform = str(response.get("platform") or "")
    try:
        account_pk = int(response.get("account_id")) if response.get("account_id") is not None else None
    except (TypeError, ValueError):
        account_pk = None
    followed: dict[str, int] = {}
    if platform and account_pk is not None:
        author_ids = {
            str(item.get("author_id") or "").strip()
            for item in items
            if isinstance(item, dict)
        }
        author_ids.discard("")
        if author_ids:
            rows = db.execute(
                select(Subscription.id, Subscription.remote_id).where(
                    Subscription.account_id == account_pk,
                    Subscription.platform == platform,
                    Subscription.source_type == "creator",
                    Subscription.deleted_at.is_(None),
                    Subscription.remote_id.in_(author_ids),
                )
            ).all()
            followed = {str(remote_id): sub_id for sub_id, remote_id in rows}

    for item in items:
        if not isinstance(item, dict):
            continue
        author_id = str(item.get("author_id") or "").strip()
        item["followed"] = author_id in followed
        item["followed_creator_id"] = followed.get(author_id)
    return response


async def search_platform(
    db: Session,
    *,
    platform: str,
    keyword: str,
    sort: str = "popular",
    limit: int = 20,
    account_id: int | None = None,
) -> dict:
    """给「平台 + 关键词」，**直接把平台搜索结果返回给调用方，不落库、不建任务**。

    这是纯读路径：``crawler.search`` → 直接返回，不写 ``content_item``、不建
    ``media_asset``、不入队任何 job。

    搜索风控底座（见 ``app.core.search_guard``）：
    - 同平台同关键词同排序同条数在 TTL 内直接回缓存（``cached=True``），不耗预算；
    - 同 key 跨进程 single-flight，只有一个进程真正打上游；
    - 跨进程共享令牌桶按预估上游页数扣平台桶与账号桶；
    - 命中风控/限流后写平台级+账号级冷却，冷却期内不换账号硬试，有缓存仍回缓存；
    - 失败按 auth / risk / rate_limit / network 分类，带 ``Retry-After`` 与错误码。

    失败语义：
    - 平台不支持 / 空关键词 → 400；没有可用账号 → 409；
    - 账号登录态失效 → 409 + 账号置 expired，需要重新登录；
    - 平台风控冷却 → 503；限流/预算不足 → 429；都带 Retry-After；
    - 单次超时 → 504；其他上游/网络异常 → 502（可重试）。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        raise KeywordSearchError("关键词不能为空", code="INVALID_KEYWORD")
    if platform not in CRAWL_PLATFORMS:
        raise KeywordSearchError(
            f"平台 {platform!r} 不支持关键词搜索（支持的平台：{sorted(CRAWL_PLATFORMS)}）",
            code="UNSUPPORTED_PLATFORM",
        )

    warnings: list[str] = []
    if limit < 1:
        limit = 1
    max_limit = max(1, int(settings.search_max_limit))
    if limit > max_limit:
        warnings.append(f"limit 已从 {limit} 截断为 {max_limit}，避免深翻页放大上游请求")
        limit = max_limit

    cache_key = search_guard.search_cache_key(platform, keyword, sort, limit)

    def _cached_response(cached: dict) -> dict:
        items = cached.get("items") or []
        warn = list(warnings)
        platform_cd = search_guard.platform_cooldown_remaining(db, platform)
        if platform_cd > 0:
            warn.append(
                f"平台 {platform} 处于风控冷却中（约 {max(1, math.ceil(platform_cd / 60))} 分钟后恢复），"
                "当前返回的是缓存结果"
            )
        return _annotate_follow_state(db, {
            "platform": cached.get("platform", platform),
            "keyword": cached.get("keyword", keyword),
            "sort": cached.get("sort", sort),
            "account_id": cached.get("account_id"),
            "account_name": cached.get("account_name", ""),
            "count": len(items),
            # 原样返回归一化后的条目（external_id/标题/作者/链接/封面/指标都在），
            # 调用方不需要再二次解析。
            "items": items,
            "cached": True,
            "pages": 0,
            "warning": "；".join(w for w in warn if w),
        })

    # 1) 缓存优先：命中零出站、不占账号预算；即使平台正在冷却也可以回缓存。
    cached = search_guard.load_search_cache(db, cache_key)
    if cached is not None:
        return _cached_response(cached)

    # 2) 平台冷却：没有缓存时直接拒绝，不换账号硬试。
    def _raise_if_platform_cooling() -> None:
        remain = search_guard.platform_cooldown_remaining(db, platform)
        if remain <= 0:
            return
        minutes = max(1, math.ceil(remain / 60))
        raise KeywordSearchError(
            f"平台 {platform} 处于风控冷却中，约 {minutes} 分钟后恢复；"
            "期间不发起新的搜索请求，请稍后再试。",
            status_code=503,
            code="PLATFORM_RISK_COOLDOWN",
            retryable=True,
            retry_after_seconds=remain,
        )

    _raise_if_platform_cooling()

    # 3) 跨进程 single-flight：同 key 只让一个进程真正打上游，其余等缓存。
    owner: str | None = None
    while owner is None:
        owner = search_guard.claim_inflight(db, cache_key)
        if owner is not None:
            break
        cached = await search_guard.wait_for_search_cache_or_release(db, cache_key)
        if cached is not None:
            return _cached_response(cached)
        # 占位者可能是撞风控/限流失败的：它释放后先重新看平台冷却，别立刻再打一次。
        _raise_if_platform_cooling()
        # 占位者结束了但没留下缓存（例如失败/无账号）：回到循环尝试自己占位。
    try:
        # 拿到占位后重查一次缓存：极短竞态下前一个请求可能刚写好缓存并释放。
        cached = search_guard.load_search_cache(db, cache_key)
        if cached is not None:
            return _cached_response(cached)
        _raise_if_platform_cooling()

        # 4) 选账号：跳过冷却中的账号；全都在冷却就直接报 429，不轮换硬试。
        if account_id is not None:
            account = _pick_crawl_account(db, platform, account_id)
            if account is None:
                raise KeywordSearchError(
                    _search_account_error_message(platform, account_id),
                    status_code=409,
                    code="NO_ACCOUNT",
                )
            remain = search_guard.account_cooldown_remaining(db, platform, account.id)
            if remain > 0:
                minutes = max(1, math.ceil(remain / 60))
                raise KeywordSearchError(
                    f"账号 #{account.id} 正处于搜索限流/风控冷却中，约 {minutes} 分钟后恢复；"
                    "请稍后再试或换用其他账号。",
                    status_code=429,
                    code="ACCOUNT_COOLDOWN",
                    retryable=True,
                    retry_after_seconds=remain,
                )
        else:
            eligible = _eligible_crawl_accounts(db, platform)
            if not eligible:
                raise KeywordSearchError(
                    _search_account_error_message(platform, None),
                    status_code=409,
                    code="NO_ACCOUNT",
                )
            cooling = {
                a.id: search_guard.account_cooldown_remaining(db, platform, a.id)
                for a in eligible
            }
            usable = [a for a in eligible if cooling[a.id] <= 0]
            if not usable:
                min_remain = min(cooling.values())
                minutes = max(1, math.ceil(min_remain / 60))
                raise KeywordSearchError(
                    f"平台 {platform} 的所有可用账号都在限流/风控冷却中，约 {minutes} 分钟后恢复；"
                    "期间不会换账号硬试。",
                    status_code=429,
                    code="ALL_ACCOUNTS_COOLDOWN",
                    retryable=True,
                    retry_after_seconds=min_remain,
                )
            random.shuffle(usable)
            usable.sort(
                key=lambda a: (
                    a.last_crawl_used_at is not None,
                    a.last_crawl_used_at or datetime.min,
                )
            )
            account = usable[0]

        # 5) 按预估上游页数扣共享搜索预算（账号桶 → 平台全局桶）。
        pages = search_guard.estimate_search_pages(platform, limit)
        try:
            await search_guard.acquire_search_budget(
                db,
                platform=platform,
                account_id=account.id,
                pages=pages,
            )
        except search_guard.SearchBudgetError as exc:
            raise KeywordSearchError(
                f"搜索频率受限（{exc}），请 {exc.retry_after_seconds} 秒后再试。",
                status_code=429,
                code="SEARCH_BUDGET_EXHAUSTED",
                retryable=True,
                retry_after_seconds=exc.retry_after_seconds,
            ) from exc

        # 6) 真正打上游：总超时要短于 MCP 客户端默认 60s。
        timeout = max(1, int(settings.search_timeout_seconds))
        try:
            items = await asyncio.wait_for(
                crawler.search(
                    platform=platform,
                    keyword=keyword,
                    sort=sort,
                    limit=limit,
                    with_comments=False,
                    cookie=_account_cookie(account),
                    credential=_account_credential(account),
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise KeywordSearchError(
                f"搜索超时（超过 {timeout}s），已中止本次上游请求，请稍后重试或缩小 limit。",
                status_code=504,
                code="SEARCH_TIMEOUT",
                retryable=True,
                retry_after_seconds=10,
            ) from exc
        except Exception as exc:  # noqa: BLE001 平台侧异常要变成可读错误，不能让调用方看成 500
            kind = search_guard.classify_search_failure(exc)
            if kind == "auth":
                account.status = "expired"
                account.status_message = f"搜索时发现登录态失效：{exc}"[:512]
                account.last_checked_at = datetime.utcnow()
                db.commit()
                raise KeywordSearchError(
                    f"账号登录态已失效，请重新登录该平台：{exc}",
                    status_code=409,
                    code="ACCOUNT_AUTH_EXPIRED",
                    retryable=False,
                ) from exc

            if kind == "business":
                raise KeywordSearchError(
                    f"平台业务错误：{exc}",
                    status_code=400,
                    code="PLATFORM_BUSINESS_ERROR",
                    retryable=False,
                ) from exc

            if kind in ("risk", "rate_limit"):
                remain = search_guard.record_risk_cooldown(
                    db, platform, account.id, op="search", kind=kind
                )
                db.commit()
                minutes = max(1, math.ceil(remain / 60))
                if kind == "risk":
                    raise KeywordSearchError(
                        f"平台风控已触发，已暂停 {platform} 搜索约 {minutes} 分钟"
                        f"（期间不换账号硬试）：{exc}",
                        status_code=503,
                        code="PLATFORM_RISK_CONTROL",
                        retryable=True,
                        retry_after_seconds=remain,
                    ) from exc
                raise KeywordSearchError(
                    f"平台限流，已暂停 {platform} 搜索约 {minutes} 分钟：{exc}",
                    status_code=429,
                    code="PLATFORM_RATE_LIMITED",
                    retryable=True,
                    retry_after_seconds=remain,
                ) from exc

            raise KeywordSearchError(
                f"抓取失败（网络/平台异常）: {exc}",
                status_code=502,
                code="UPSTREAM_ERROR",
                retryable=True,
                retry_after_seconds=5,
            ) from exc

        # 7) 成功：写缓存 + 更新账号最近使用时间（与采集轮换口径一致）。
        # 缓存是增强项：即使结果里有极少数不可 JSON 序列化的字段，也不能让搜索本身失败。
        response = {
            "platform": platform,
            "keyword": keyword,
            "sort": sort,
            "account_id": account.id,
            "account_name": account.display_name,
            "count": len(items),
            "items": items,
            "cached": False,
            "pages": pages,
            "warning": "；".join(warnings),
        }
        account.last_crawl_used_at = datetime.utcnow()
        try:
            search_guard.save_search_cache(
                db,
                cache_key,
                {
                    "platform": platform,
                    "keyword": keyword,
                    "sort": sort,
                    "account_id": account.id,
                    "account_name": account.display_name,
                    "items": items,
                    "pages": pages,
                },
            )
        except Exception:  # noqa: BLE001 缓存失败不得把已成功的搜索翻成 500
            logging.getLogger("platform.crawl").warning(
                "写搜索缓存失败，已忽略（不影响本次返回）", exc_info=True
            )
            db.rollback()
        return _annotate_follow_state(db, response)
    finally:
        search_guard.release_inflight(db, cache_key, owner)


def list_crawled_contents(
    db: Session,
    *,
    task_id: int | None = None,
    platform: str | None = None,
    keyword: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """列出**已采集入库**的内容（``source_kind='crawl'``），不管有没有素材行。

    这是 ``search_assets`` 的补位。``search_assets`` 是
    ``MediaAsset JOIN ContentItem`` 的**内连接**，于是 ``to_candidate=false`` 抓进来
    的内容、以及 144 条订阅来源但没有素材行的内容，在 MCP 上完全不可见 ——
    实测 ``fetched=3 / added=3`` 但 ``search_assets`` 返回 ``count=0``。

    这里查 ``content_item`` 本身，按 ``source_id``（= ``crawl_task.id``）可回溯
    "这个任务抓到了什么"，这是 ``list_crawl_runs`` 给出 ``fetched/added`` 数字之后
    缺的那一半。
    """
    stmt = select(ContentItem).where(ContentItem.source_kind == "crawl")
    if task_id is not None:
        stmt = stmt.where(ContentItem.source_id == task_id)
    if platform:
        stmt = stmt.where(ContentItem.platform == platform)
    if keyword:
        stmt = stmt.where(ContentItem.title.contains(keyword))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(ContentItem.id.desc()).limit(limit).offset(offset)).all()

    from app.services import queries

    row_ids = [c.id for c in rows]
    snaps = queries.latest_snapshots(db, row_ids)
    live_assets: dict[int, MediaAsset] = {}
    if row_ids:
        for asset in db.scalars(
            select(MediaAsset)
            .where(
                MediaAsset.content_id.in_(row_ids),
                MediaAsset.deleted_at.is_(None),
            )
            .order_by(MediaAsset.id.asc())
        ).all():
            live_assets.setdefault(asset.content_id, asset)
    out = []
    for c in rows:
        # 最近一次指标快照（播放/点赞），没有就留空——不能因为没快照就不返回这条内容。
        snap = snaps.get(c.id)
        asset = live_assets.get(c.id)
        out.append(
            {
                "content_id": c.id,
                "task_id": c.source_id,
                "platform": c.platform,
                "external_id": c.external_id,
                "content_type": c.content_type,
                "title": c.title,
                "author_name": c.author_name,
                "author_id": c.author_id,
                "url": c.url,
                "cover_url": c.cover_url,
                "published_at": c.published_at.isoformat() if c.published_at else None,
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "play": snap.play if snap else None,
                "like": snap.like if snap else None,
                "comment": snap.comment if snap else None,
                # has_asset 明确告诉调用方「这条能不能用 search_assets / get_asset_detail 拿到」，
                # 省得它拿 content_id 去当 asset_id 试。
                "has_asset": asset is not None,
                "asset_id": asset.id if asset is not None else None,
            }
        )
    return {"items": out, "count": len(out), "total": total}


async def run_crawl_task(db: Session, task_id: int, *, job_id: int | None = None) -> CrawlRun:
    task = db.get(CrawlTask, task_id)
    if task is None:
        raise ValueError("采集任务不存在")
    if task.platform not in CRAWL_PLATFORMS:
        raise ValueError(f"平台 {task.platform} 不支持关键词采集")

    now = datetime.utcnow()
    run = CrawlRun(
        task_id=task.id,
        job_id=job_id,
        status=RUN_RUNNING,
        started_at=now,
        heartbeat_at=now,
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    account = _pick_crawl_account(db, task.platform, task.account_id)
    run.account_id = account.id if account else None
    db.commit()

    if account is None:
        want = f"指定的账号 #{task.account_id}" if task.account_id else "该平台没有可用的 active 账号"
        return _finish(db, run, RUN_SKIPPED, error=f"没有可用于采集的账号：{want}")

    # 统一冷却闸门：平台级或账号级命中风控/限流后，采集任务不再出站。
    # 自动选号时优先换一个未冷却的账号；全部冷却或指定账号冷却则记失败并延后。
    platform_remain = search_guard.platform_cooldown_remaining(db, task.platform)
    if platform_remain > 0:
        minutes = max(1, math.ceil(platform_remain / 60))
        return _finish(
            db,
            run,
            RUN_ERROR,
            error=f"{RATE_LIMIT_ERROR_PREFIX}平台 {task.platform} 处于风控冷却中，约 {minutes} 分钟后恢复",
        )
    account_remain = search_guard.account_cooldown_remaining(db, task.platform, account.id)
    if account_remain > 0 and task.account_id is None:
        usable = [
            a
            for a in _eligible_crawl_accounts(db, task.platform)
            if a.id != account.id
            and search_guard.account_cooldown_remaining(db, task.platform, a.id) <= 0
        ]
        if usable:
            random.shuffle(usable)
            usable.sort(
                key=lambda a: (
                    a.last_crawl_used_at is not None,
                    a.last_crawl_used_at or datetime.min,
                )
            )
            account = usable[0]
            run.account_id = account.id
            db.commit()
            account_remain = 0
    if account_remain > 0:
        minutes = max(1, math.ceil(account_remain / 60))
        return _finish(
            db,
            run,
            RUN_ERROR,
            error=(
                f"{RATE_LIMIT_ERROR_PREFIX}账号 #{account.id} 处于风控冷却中，"
                f"约 {minutes} 分钟后恢复"
            ),
        )

    try:
        cookie = _account_cookie(account)
        items = await crawler.search(
            platform=task.platform,
            keyword=task.keyword,
            sort=task.sort,
            limit=task.limit_per_run,
            with_comments=False,
            cookie=cookie,
            credential=_account_credential(account),
        )
    except PlatformAuthError as exc:
        account.status = "expired"
        account.status_message = str(exc)[:512]
        account.last_checked_at = datetime.utcnow()
        return _finish(db, run, RUN_ERROR, error=f"{AUTH_EXPIRED_ERROR_PREFIX}{exc}")
    except Exception as exc:  # noqa: BLE001 抓取异常不应让平台崩
        kind = search_guard.classify_search_failure(exc)
        if kind == "auth":
            account.status = "expired"
            account.status_message = str(exc)[:512]
            account.last_checked_at = datetime.utcnow()
            return _finish(db, run, RUN_ERROR, error=f"{AUTH_EXPIRED_ERROR_PREFIX}{exc}")
        if kind in ("risk", "rate_limit"):
            search_guard.record_risk_cooldown(
                db, task.platform, account.id, op="crawl", kind=kind
            )
            db.commit()
            return _finish(db, run, RUN_ERROR, error=f"{RATE_LIMIT_ERROR_PREFIX}{exc}")
        return _finish(db, run, RUN_ERROR, error=f"抓取失败: {exc}")

    added = 0
    attempted = 0
    failed = 0
    first_failure = ""
    touched: list[ContentItem] = []
    for item in items:
        try:
            if task.min_play:
                metrics = item.get("metrics") if isinstance(item, dict) else None
                play = metrics.get("play") if isinstance(metrics, dict) else None
                if play is not None and play < task.min_play:
                    continue
        except Exception as exc:  # noqa: BLE001 脏条目的门槛判断失败也只算该条失败
            attempted += 1
            failed += 1
            if not first_failure:
                first_failure = f"min_play 判断失败: {exc}"
            logging.getLogger("platform.crawl").exception("单条采集结果门槛判断失败，已跳过")
            continue
        attempted += 1
        try:
            # 单条隔离：坏条目只回滚自己的保存点，已入库条目和任务继续推进。
            with db.begin_nested():
                content, is_new = _upsert(db, task, item, account.id if account else None)
                _persist_foundation(db, task.platform, "crawl", content, item)
                _record_metric(db, content, item)
                if is_new and task.to_candidate and content.content_type == "video":
                    _ensure_download(db, content)
        except Exception as exc:  # noqa: BLE001 单条数据错误必须隔离
            failed += 1
            if not first_failure:
                ext = item.get("external_id") if isinstance(item, dict) else ""
                first_failure = f"{ext or '?'}: {exc}"
            logging.getLogger("platform.crawl").exception(
                "单条采集结果入库失败，已跳过（external_id=%s）",
                item.get("external_id") if isinstance(item, dict) else "?",
            )
            continue
        touched.append(content)
        if is_new:
            added += 1
    failure_status, failure_error = item_failure_status(attempted, failed, first_failure)
    if failure_status == RUN_ERROR:
        return _finish(
            db,
            run,
            RUN_ERROR,
            fetched=len(items),
            added=added,
            error=failure_error,
        )
    task.last_run_at = datetime.utcnow()
    if account is not None:
        account.last_crawl_used_at = datetime.utcnow()
    events.publish(
        "crawl_done", {"task_id": task.id, "added": added, "failed": failed}, db=db
    )
    db.commit()
    # 评论富集：动态门控后入队（不阻塞，worker 抓）。指标快照已在上方 commit，门控才读得到。
    from app.core.comment_settings import get_comment_settings
    from app.services.comment_gate import enqueue_comment_jobs

    try:
        enqueue_comment_jobs(
            db,
            touched,
            platform=task.platform,
            settings=get_comment_settings(db),
            mode=task.comment_mode,
        )
    except Exception:  # noqa: BLE001 评论富集是增强项，失败不得翻转本次采集的成功状态
        db.rollback()
        logging.getLogger("platform.crawl").exception("评论入队失败，已忽略（不影响本次采集）")
    # 动态分档加工：热度门控决定是否升到高级档后自动入队（设计 §6.1）。只对**已下载完成**的素材入队，
    # 新采内容的视频尚未下载，将在下载完成后由 handle_download 再走一次门控。
    from app.core.process_settings import get_process_settings
    from app.services.process_gate import enqueue_process_jobs

    try:
        enqueue_process_jobs(db, touched, settings=get_process_settings(db))
    except Exception:  # noqa: BLE001 分档加工是增强项，失败不得翻转本次采集的成功状态
        db.rollback()
        logging.getLogger("platform.crawl").exception("分档入队失败，已忽略（不影响本次采集）")
    return _finish(
        db, run, RUN_SUCCESS, fetched=len(items), added=added, error=failure_error
    )


def _upsert(
    db: Session, task: CrawlTask, item: dict, account_id: int | None
) -> tuple[ContentItem, bool]:
    if account_id is None:
        raise RuntimeError("没有可用于采集的账号（跨账号独立素材要求内容必须有账号归属）")
    return content_service.ingest(
        db,
        platform=task.platform,
        external_id=item["external_id"],
        account_id=account_id,
        source_kind="crawl",
        source_id=task.id,
        item=item,
        refresh=False,
    )


def _persist_foundation(
    db: Session, platform: str, source: str, content: ContentItem, item: dict
) -> None:
    """地基写入（creator_profile + raw_payload）。

    增强项：失败只记日志，**绝不翻转本次采集的成功状态**。隔离靠 foundation 内部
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
    except Exception:  # noqa: BLE001 地基写入是增强项，失败不得翻转本次采集的成功状态
        foundation.rollback_if_broken(db)
        logging.getLogger("platform.crawl").exception("地基写入失败，已忽略（不影响本次采集）")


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


def _ensure_download(db: Session, content: ContentItem) -> None:
    content_service.ensure_download(db, content)


def _finish(
    db: Session, run: CrawlRun, status: str, fetched: int = 0, added: int = 0, error: str = ""
) -> CrawlRun:
    now = datetime.utcnow()
    run.status = status
    run.fetched = fetched
    run.added = added
    run.error = error[:500]
    run.finished_at = now
    run.heartbeat_at = None
    db.commit()
    db.refresh(run)
    return run
