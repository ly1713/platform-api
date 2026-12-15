"""关键词采集服务：调 modules/crawler 搜索内容，去重入库 content_item，
存指标快照，按 to_candidate 决定是否给视频建下载素材。

抓取已全部抽离为纯 Python（bilibili/douyin/xhs/kuaishou/zhihu，见 modules/crawler/），
用账号中心的 Cookie 直接抓取；需要运行时签名的平台由受管浏览器完成。
没有可用账号或被风控时，crawl_run 记 error，不影响平台其他部分。
"""

import logging
import random
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import events
from app.core.crypto import decrypt_credential
from app.core.queue import enqueue
from app.models import (
    ContentItem,
    ContentMetricSnapshot,
    CrawlRun,
    CrawlTask,
    MediaAsset,
    PlatformAccount,
)
from app.domain.capabilities import CRAWL_PLATFORMS
from app.modules import crawler
from app.modules.platform_http import PlatformAuthError, PlatformRateLimitError
from app.services import foundation
from app.domain.metrics import normalize_metrics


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
    candidates = db.scalars(
        select(PlatformAccount).where(
            PlatformAccount.platform == platform,
            PlatformAccount.status == "active",
            PlatformAccount.is_system.is_(False),
            PlatformAccount.sync_enabled.is_(True),  # 沉默期账号不参与采集
        )
    ).all()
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


# ============================================================
# 试搜（只读，不落库）
# ============================================================


class KeywordSearchError(Exception):
    """试搜失败：没有可用账号 / 平台返回错误 / 平台不支持。

    单独一个异常类而不是复用 ``ValueError``：路由层要把它翻成 **HTTP 4xx**（用户
    写错平台名、账号掉线都属于「你这边的问题，改一下就行」），而抓取中途的真实
    网络/风控失败要翻成 502。两者混在一个 ``ValueError`` 里就没法分了。
    """

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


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

    为什么需要它（2026-12-09 用户提问「这个搜索接口 MCP 是否可以调用呢」之后加的）：

    此前**没有任何一条路**能让远程 Agent 拿到「平台上搜某个关键词有什么」。唯一沾边
    的 ``search_assets`` 是 ``media_asset JOIN content_item`` —— 搜的是**素材库已有
    内容**，不是平台。于是 Agent 只能靠 ``create_crawl_task`` 先把东西抓进库，而且
    还得开 ``to_candidate=true`` 才有素材行可见 —— 代价是每条搜索结果都真的触发一次
    视频下载。只想"看看有什么"却被迫下几个 G，这是设计缺陷，不是用法问题。

    这里是纯读：调 ``crawler.search`` → 直接返回。不写 ``content_item``、不建
    ``media_asset``、不入队任何 job。

    **限流**：平台出站请求已经全部走 ``app.core.rate_limit`` 的按平台令牌桶
    （默认 12 次/分钟，容量 1，即两次出站至少隔 5 秒），试搜不额外放行。再加上
    API Key 自身的每分钟配额（``api_key.rate_limit_per_min``，默认 60），两层
    都在，不会变成可以随便刷平台接口的公网入口。

    失败语义：
    - 平台不支持 / 空关键词 → ``KeywordSearchError(400)``，用户改输入即可；
    - 没有可用账号（没登录 / 都在沉默期）→ ``KeywordSearchError(409)``，
      这不是程序错误，是"先去登录"；
    - 平台侧抓取失败（风控、签名、网络）→ ``KeywordSearchError(502)``。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        raise KeywordSearchError("关键词不能为空")
    if platform not in CRAWL_PLATFORMS:
        raise KeywordSearchError(
            f"平台 {platform!r} 不支持关键词搜索（支持的平台：{sorted(CRAWL_PLATFORMS)}）"
        )

    # 账号选择复用采集的那一套：同一份「active + 非系统 + 非沉默期」规则，
    # 免得试搜用的是采集永远用不到的账号。
    account = _pick_crawl_account(db, platform, account_id)
    if account is None:
        want = f"指定的账号 #{account_id}" if account_id else f"该平台没有可用的 active 账号"
        raise KeywordSearchError(
            f"没有可用于搜索的账号：{want}。请先在「账号」页完成 {platform} 登录，"
            "或确认账号状态为在线且未处于沉默期。",
            status_code=409,
        )

    try:
        items = await crawler.search(
            platform=platform,
            keyword=keyword,
            sort=sort,
            limit=limit,
            with_comments=False,
            cookie=_account_cookie(account),
        )
    except PlatformAuthError as exc:
        raise KeywordSearchError(
            f"账号登录态已失效，请重新登录该平台：{exc}", status_code=502
        ) from exc
    except PlatformRateLimitError as exc:
        raise KeywordSearchError(
            f"平台风控/限流，请稍后再试：{exc}", status_code=502
        ) from exc
    except Exception as exc:  # noqa: BLE001 平台侧异常要变成可读错误，不能让调用方看成 500
        raise KeywordSearchError(f"抓取失败: {exc}", status_code=502) from exc

    return {
        "platform": platform,
        "keyword": keyword,
        "sort": sort,
        "account_id": account.id,
        "account_name": account.display_name,
        "count": len(items),
        # 原样返回归一化后的条目（external_id/标题/作者/链接/封面/指标都在），
        # 调用方不需要再二次解析。这些字段形状与入库时完全一致，所以 Agent 拿到的
        # 链接可以直接喂给 import_article 或后续建任务。
        "items": items,
    }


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
    from app.models import ContentMetricSnapshot

    stmt = select(ContentItem).where(ContentItem.source_kind == "crawl")
    if task_id is not None:
        stmt = stmt.where(ContentItem.source_id == task_id)
    if platform:
        stmt = stmt.where(ContentItem.platform == platform)
    if keyword:
        stmt = stmt.where(ContentItem.title.contains(keyword))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(ContentItem.id.desc()).limit(limit).offset(offset)).all()

    out = []
    for c in rows:
        # 最近一次指标快照（播放/点赞），没有就留空——不能因为没快照就不返回这条内容。
        snap = db.scalar(
            select(ContentMetricSnapshot)
            .where(ContentMetricSnapshot.content_id == c.id)
            .order_by(ContentMetricSnapshot.captured_at.desc(), ContentMetricSnapshot.id.desc())
            .limit(1)
        )
        asset = db.scalar(select(MediaAsset).where(MediaAsset.content_id == c.id))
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
                "has_asset": asset is not None and asset.deleted_at is None,
                "asset_id": asset.id if asset is not None and asset.deleted_at is None else None,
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
        status="running",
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
        return _finish(db, run, "error", error=f"没有可用于采集的账号：{want}")

    try:
        cookie = _account_cookie(account)
        items = await crawler.search(
            platform=task.platform,
            keyword=task.keyword,
            sort=task.sort,
            limit=task.limit_per_run,
            with_comments=False,
            cookie=cookie,
        )
    except PlatformAuthError as exc:
        account.status = "expired"
        account.status_message = str(exc)[:512]
        account.last_checked_at = datetime.utcnow()
        return _finish(db, run, "error", error=f"账号登录态已失效，请重新登录：{exc}")
    except PlatformRateLimitError as exc:
        from app.core import fetch_cache

        fetch_cache.set_cooldown(db, f"cooldown:{task.platform}:{account.id}:crawl")
        return _finish(db, run, "error", error=f"平台风控冷却：{exc}")
    except Exception as exc:  # noqa: BLE001 抓取异常不应让平台崩
        return _finish(db, run, "error", error=f"抓取失败: {exc}")

    added = 0
    touched: list[ContentItem] = []
    for item in items:
        if (
            task.min_play
            and item.get("metrics", {}).get("play") is not None
            and item["metrics"]["play"] < task.min_play
        ):
            continue
        content, is_new = _upsert(db, task, item, account.id if account else None)
        _persist_foundation(db, task.platform, "crawl", content, item)
        _record_metric(db, content, item)
        touched.append(content)
        if is_new:
            added += 1
            if task.to_candidate and content.content_type == "video":
                _ensure_download(db, content)
    task.last_run_at = datetime.utcnow()
    if account is not None:
        account.last_crawl_used_at = datetime.utcnow()
    events.publish("crawl_done", {"task_id": task.id, "added": added}, db=db)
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
    return _finish(db, run, "success", fetched=len(items), added=added)


def _upsert(
    db: Session, task: CrawlTask, item: dict, account_id: int | None
) -> tuple[ContentItem, bool]:
    if account_id is None:
        raise RuntimeError("没有可用于采集的账号（跨账号独立素材要求内容必须有账号归属）")
    # 同 sync：长文案按列宽截断，避免超长写库报错。
    item = foundation.normalize_content_fields(item)
    existing = db.scalar(
        select(ContentItem).where(
            ContentItem.platform == task.platform,
            ContentItem.external_id == item["external_id"],
            ContentItem.account_id == account_id,
        )
    )
    if existing:
        return existing, False
    content = ContentItem(
        account_id=account_id,
        platform=task.platform,
        external_id=item["external_id"],
        content_type=item.get("content_type", "video"),
        title=item.get("title", ""),
        author_name=item.get("author_name", ""),
        author_id=item.get("author_id", ""),
        url=item.get("url", ""),
        cover_url=item.get("cover_url", ""),
        published_at=item.get("published_at"),
        source_kind="crawl",
        source_id=task.id,
        extra=item.get("extra", {}),
    )
    db.add(content)
    db.flush()
    return content, True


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
    asset = db.scalar(select(MediaAsset).where(MediaAsset.content_id == content.id))
    if asset is None:
        asset = MediaAsset(content_id=content.id, download_status="pending")
        db.add(asset)
        db.flush()
    enqueue(db, "download", {"asset_id": asset.id, "url": content.url}, commit=False)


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
