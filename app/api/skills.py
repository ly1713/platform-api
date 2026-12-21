"""外部 Skill API（P4）：供 AI / HTTP 客户端用 API Key 调用的高层能力。

与前端共用底层逻辑，但走 API Key 鉴权 + scope 控权 + 调用日志（红线：API 即产品）。
能力对应 MCP 工具，约 12 个：账号状态、扫码登录、采集任务、订阅同步、素材查询、转录、看板、导出。

安全边界（沿用 final-review 禁令）：
- 不开放任意路径 / 任意 shell / 任意 headers 参数。
- AI 永远拿不到明文凭证：所有返回脱敏。
"""

import time
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.assets import ExportRequest, export_assets
from app.application.commands.crawl_task import (
    CrawlTaskCommand,
    create_crawl_task,
    delete_crawl_task,
)
from app.core.authz import Action, require
from app.db import get_db
from app.models import (
    ApiCallLog,
    ApiKey,
    ContentItem,
    CrawlTask,
    MediaAsset,
    PlatformAccount,
    Subscription,
    Transcript,
)

router = APIRouter(prefix="/api/skills", tags=["skills"])


def _log(db: Session, key_id: int | None, tool: str, params: str, status: str, ms: int) -> None:
    db.add(
        ApiCallLog(
            key_id=key_id, tool=tool, params_summary=params[:500], status=status, duration_ms=ms
        )
    )
    db.commit()


# ---------- 查询类（read scope） ----------
@router.get("/accounts")
def skill_list_accounts(
    request: Request, db: Session = Depends(get_db), key: ApiKey = Depends(require(Action.SKILLS_READ))
):
    t0 = time.time()
    accounts = db.scalars(
        select(PlatformAccount).where(PlatformAccount.is_system.is_(False))
    ).all()
    out = [
        {
            "id": a.id,
            "platform": a.platform,
            "display_name": a.display_name,
            "status": a.status,
            "status_message": a.status_message,
            "last_checked_at": a.last_checked_at.isoformat() if a.last_checked_at else None,
        }
        for a in accounts
    ]
    _log(db, key.id, "list_accounts", "", "ok", int((time.time() - t0) * 1000))
    return out


@router.get("/assets")
def skill_search_assets(
    request: Request,
    platform: str | None = None,
    account_id: int | None = None,
    author_id: str | None = None,
    keyword: str | None = None,
    category: str | None = None,
    content_type: str | None = None,
    download_status: str | None = None,
    transcribe_status: str | None = None,
    analyze_status: str | None = None,
    sort: str = Query("latest", pattern="^(latest|published_at|synced_at|like_count)$"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    from app.models import ContentMetricSnapshot

    t0 = time.time()
    stmt = select(MediaAsset, ContentItem).join(ContentItem, MediaAsset.content_id == ContentItem.id)
    stmt = stmt.where(MediaAsset.deleted_at.is_(None))
    if platform:
        stmt = stmt.where(ContentItem.platform == platform)
    if account_id is not None:
        stmt = stmt.where(ContentItem.account_id == account_id)
    if author_id:
        stmt = stmt.where(ContentItem.author_id == author_id)
    if keyword:
        stmt = stmt.where(ContentItem.title.contains(keyword))
    if category:
        stmt = stmt.where(ContentItem.auto_category == category)
    if content_type:
        stmt = stmt.where(ContentItem.content_type == content_type)
    if download_status:
        stmt = stmt.where(MediaAsset.download_status == download_status)
    if transcribe_status:
        stmt = stmt.where(MediaAsset.transcribe_status == transcribe_status)
    if analyze_status:
        stmt = stmt.where(MediaAsset.analyze_status == analyze_status)
    if sort == "published_at":
        stmt = stmt.order_by(ContentItem.published_at.desc().nullslast(), MediaAsset.id.desc())
    elif sort == "synced_at":
        stmt = stmt.order_by(MediaAsset.updated_at.desc(), MediaAsset.id.desc())
    elif sort == "like_count":
        latest_like = (
            select(ContentMetricSnapshot.like)
            .where(ContentMetricSnapshot.content_id == ContentItem.id)
            .order_by(ContentMetricSnapshot.captured_at.desc())
            .limit(1)
            .correlate(ContentItem)
            .scalar_subquery()
        )
        stmt = stmt.order_by(latest_like.desc().nullslast(), MediaAsset.id.desc())
    else:
        stmt = stmt.order_by(MediaAsset.id.desc())
    stmt = stmt.limit(limit).offset(offset)
    rows = db.execute(stmt).all()
    out = [
        {
            "asset_id": a.id,
            "content_id": c.id,
            "title": c.title,
            "platform": c.platform,
            "account_id": c.account_id,
            "author_id": c.author_id,
            "author_name": c.author_name,
            "content_type": c.content_type or "video",
            "auto_category": c.auto_category or "",
            "download_status": a.download_status,
            "transcribe_status": a.transcribe_status,
            "analyze_status": a.analyze_status,
            "understand_status": a.understand_status,
            "published_at": c.published_at.isoformat() if c.published_at else None,
        }
        for a, c in rows
    ]
    _log(db, key.id, "search_assets", f"platform={platform} kw={keyword} cat={category} sort={sort}", "ok", int((time.time() - t0) * 1000))
    return out


@router.get("/semantic-search")
async def skill_semantic_search(
    query: str = Query(..., min_length=1, max_length=500, description="自然语言查询，比如「露营踩坑」"),
    platform: str | None = None,
    account_id: int | None = None,
    category: str | None = None,
    content_type: str | None = None,
    transcribe_status: str | None = None,
    top_k: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """按**意思**搜索素材库（语义检索），与 ``search_assets`` 的字面匹配互补。

    ``search_assets`` 只能匹配标题里出现的字；这条能把「讲装备翻车」的视频搜出来
    即使标题里一个字都没提到。筛选条件（平台/账号/分类/类型/转录状态）与
    ``search_assets`` 同义：先收窄再按相似度排。

    依赖「模型接入 → 工作分配」里配好嵌模型并把素材建过索引。没配时返回 409 并
    说明去哪配——那是**用户的选择**，不是错误。
    """
    from app.api.semantic import attach_asset_cards
    from app.services import semantic_search

    t0 = time.time()
    candidates = semantic_search.candidate_asset_ids(
        db,
        platform=platform,
        account_id=account_id,
        category=category,
        content_type=content_type,
        transcribe_status=transcribe_status,
    )
    try:
        result = await semantic_search.semantic_search(
            db, query, top_k=top_k, candidates=candidates
        )
    except semantic_search.SemanticSearchUnavailable as exc:
        _log(
            db, key.id, "semantic_search", f"q={query[:80]}", "error",
            int((time.time() - t0) * 1000),
        )
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    hits = result.pop("items", [])
    result["items"] = attach_asset_cards(db, hits)
    result["count"] = len(result["items"])
    _log(
        db, key.id, "semantic_search", f"q={query[:80]} n={result['count']}", "ok",
        int((time.time() - t0) * 1000),
    )
    return result


@router.get("/crawl-tasks")
def skill_list_crawl_tasks(
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """列出关键词采集任务（与前端 /api/crawl-tasks 对齐，只读视图）。"""
    t0 = time.time()
    tasks = db.scalars(select(CrawlTask).order_by(CrawlTask.id.desc())).all()
    out = [
        {
            "id": t.id,
            "platform": t.platform,
            "keyword": t.keyword,
            "sort": t.sort,
            "limit_per_run": t.limit_per_run,
            "enabled": t.enabled,
            "comment_mode": t.comment_mode,
            "interval_minutes": t.interval_minutes,
            "last_run_at": t.last_run_at.isoformat() if t.last_run_at else None,
        }
        for t in tasks
    ]
    _log(db, key.id, "list_crawl_tasks", "", "ok", int((time.time() - t0) * 1000))
    return out


@router.get("/crawl-tasks/search")
async def skill_search_platform(
    platform: str = Query(..., description="bilibili / douyin / xhs / kuaishou / zhihu"),
    keyword: str = Query(..., min_length=1, max_length=256),
    sort: str = Query("popular", pattern="^(popular|latest)$"),
    limit: int = Query(20, ge=1, le=100),
    account_id: int | None = None,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """试搜平台关键词，**直接返回搜索结果，不落库、不建任务、不触发下载**。

    这是 MCP 上唯一一条「搜平台上有什么」的路。此前只有 `search_assets`，而它是
    `media_asset JOIN content_item` 的内连接 —— 搜的是**素材库里已有的内容**，
    不是平台。于是 Agent 想"看看 B 站露营视频有什么"，只能先建任务抓进库，还要
    开 `to_candidate=true` 才有素材行可见，代价是每条结果都真的下一次视频。

    只读：不写 content_item / media_asset，不入队 job。出站请求照旧走按平台的
    令牌桶限速（默认 12 次/分钟），叠加 Key 自身每分钟配额。
    """
    from app.services.crawl_service import KeywordSearchError, search_platform

    t0 = time.time()
    try:
        data = await search_platform(
            db, platform=platform, keyword=keyword, sort=sort, limit=limit, account_id=account_id
        )
    except KeywordSearchError as exc:
        _log(
            db, key.id, "search_platform", f"{platform}:{keyword} code={exc.code}", "error",
            int((time.time() - t0) * 1000),
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail=str(exc),
            headers=exc.headers(),
        ) from exc
    _log(
        db, key.id, "search_platform",
        f"{platform}:{keyword} n={data['count']} cached={data.get('cached')} pages={data.get('pages')}",
        "ok",
        int((time.time() - t0) * 1000),
    )
    return data


@router.get("/crawl-tasks/contents")
def skill_list_crawled_contents(
    task_id: int | None = Query(None, description="只看某个采集任务抓到的内容"),
    platform: str | None = None,
    keyword: str | None = Query(None, description="按标题模糊匹配"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """列出已采集入库的内容（`source_kind='crawl'`），**有没有素材行都能查到**。

    补 `search_assets` 的洞：那边是内连接 `media_asset`，`to_candidate=false`
    抓进来的内容一条都看不见。实测过 `fetched=3 / added=3` 但 `search_assets`
    返回 `count=0`。`list_crawl_runs` 给「抓了几条」，这条给「抓到了什么」。
    """
    from app.services.crawl_service import (
        list_crawled_contents as _list_crawled_contents,
    )

    t0 = time.time()
    data = _list_crawled_contents(
        db, task_id=task_id, platform=platform, keyword=keyword, limit=limit, offset=offset
    )
    _log(
        db, key.id, "list_crawled_contents", f"task={task_id} n={data['count']}", "ok",
        int((time.time() - t0) * 1000),
    )
    return data


@router.get("/analytics")
def skill_get_analytics(
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """数据看板摘要（复用与前端 /api/dashboard/summary 相同的聚合逻辑）。"""
    from app.api.analytics import dashboard_summary

    t0 = time.time()
    data = dashboard_summary(db)
    _log(db, key.id, "get_analytics", "", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/followed-creators")
def skill_list_followed_creators(
    platform: str | None = None,
    account_id: int | None = None,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """列出关注博主及同步状态（供 AI 决策"该同步谁"）。

    复用前端 /api/followed-creators 的投影逻辑（creator 订阅 + 博主资料），
    保证 AI 看到的 id 与前端一致，可直接用于 trigger_sync / 博主同步。
    """
    # 调**投影函数**而不是路由函数：路由函数的 ``archived: bool = Query(False)``
    # 只有走 HTTP 才被 FastAPI 解析，直接调用会拿到恒为真的 Query 对象，静默
    # 变成「只看归档」（历史 bug，线上 238 个博主返回空）。
    from app.api.followed_creators import list_followed_creators_projection

    t0 = time.time()
    rows = list_followed_creators_projection(db, platform=platform, account_id=account_id)
    _log(db, key.id, "list_followed_creators", f"platform={platform}", "ok", int((time.time() - t0) * 1000))
    return rows


@router.get("/assets/{asset_id}/transcript")
def skill_get_transcript(
    asset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    t0 = time.time()
    from app.services.storage_lifecycle import get_live_asset

    asset = get_live_asset(db, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="素材不存在或已删除")
    transcript = db.scalar(select(Transcript).where(Transcript.asset_id == asset_id))
    if transcript is None:
        _log(db, key.id, "get_transcript", f"asset={asset_id}", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=404, detail="该素材尚无转录")
    _log(db, key.id, "get_transcript", f"asset={asset_id}", "ok", int((time.time() - t0) * 1000))
    return {"language": transcript.language, "full_text": transcript.full_text, "segments": transcript.segments}


@router.post("/crawl-tasks")
def skill_create_crawl_task(
    body: CrawlTaskCommand,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    t0 = time.time()
    try:
        task = create_crawl_task(db, body)
    except ValueError as exc:
        _log(db, key.id, "create_crawl_task", "invalid", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _log(db, key.id, "create_crawl_task", f"{body.platform}:{body.keyword}", "ok", int((time.time() - t0) * 1000))
    return {"task_id": task.id}


@router.post("/subscriptions/{subscription_id}/sync")
def skill_trigger_sync(
    subscription_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    t0 = time.time()
    from app.application.commands.sync import SyncCommandError, enqueue_sync

    try:
        job = enqueue_sync(db, subscription_id, force=True)
    except SyncCommandError as exc:
        _log(db, key.id, "trigger_sync", f"sub={subscription_id}", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _log(db, key.id, "trigger_sync", f"sub={subscription_id}", "ok", int((time.time() - t0) * 1000))
    return {"job_id": job.id, "status": "queued"}


@router.post("/accounts/qr-login")
async def skill_start_qr_login(
    platform: str,
    account_id: int | None = None,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """发起扫码登录，返回 session_id + 二维码 base64（AI 直接展示给用户）。"""
    t0 = time.time()
    from app.config import settings
    from app.modules import get_adapter
    from app.modules.browser_qr import BrowserQrUnavailable
    from app.services import qr_sessions

    try:
        adapter = get_adapter(platform)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not adapter.supports_qr:
        raise HTTPException(status_code=400, detail=f"{adapter.label} 不支持扫码，请用 update_cookie")
    try:
        start = await adapter.qr_start()
    except BrowserQrUnavailable as exc:
        _log(db, key.id, "start_qr_login", platform, "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        _log(db, key.id, "start_qr_login", platform, "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=502, detail=f"发起扫码失败: {exc}") from exc
    session_id = qr_sessions.create(platform, start.session_data, account_id=account_id)
    _log(db, key.id, "start_qr_login", platform, "ok", int((time.time() - t0) * 1000))
    return {
        "session_id": session_id,
        "platform": platform,
        "qr_image_base64": start.qr_image_b64,
        "expires_in": settings.qr_session_ttl,
        "qr_image_expires_in": start.qr_image_expires_in,
    }


@router.get("/accounts/qr-login/{session_id}")
async def skill_poll_qr_login(
    session_id: str,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """轮询扫码状态：pending/scanned/success/expired。

    与前端 /api/accounts/qr-login/{id} 完全等价（复用同一逻辑），
    成功后账号自动入库，返回 account_id。
    """
    from app.api.accounts import qr_login_poll

    t0 = time.time()
    try:
        result = await qr_login_poll(session_id, db)
    except HTTPException as exc:
        _log(db, key.id, "poll_qr_login", session_id, "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "poll_qr_login", session_id, "ok", int((time.time() - t0) * 1000))
    return result.model_dump() if hasattr(result, "model_dump") else result


class CookieUpdateBody(BaseModel):
    platform: str
    cookie: str
    display_name: str = ""
    account_id: int | None = None
    external_id: str = ""


class CookieUpdateOut(BaseModel):
    account_id: int
    platform: str
    status: str


@router.post("/accounts/cookie", response_model=CookieUpdateOut)
def skill_update_cookie(
    body: CookieUpdateBody,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """手动用 Cookie 录入/更新账号（扫码不可用时的兜底，与前端录入等价）。

    body: { platform, cookie, display_name?, account_id?, external_id? }
    Multi-account platforms require an explicit target; a single existing
    account may be updated without one.
    """
    from datetime import datetime

    from app.api.accounts import _save_credential
    from app.modules import get_adapter

    t0 = time.time()
    platform = body.platform
    cookie = body.cookie
    display_name = body.display_name
    try:
        adapter = get_adapter(platform)
    except ValueError as exc:
        _log(db, key.id, "update_cookie", platform, "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        # Skills accept a browser "Name=value; Name=value" cookie string, while
        # adapters expose structured credential fields.  Parse at this boundary
        # and let the adapter apply its own platform-specific validation.
        raw = {"cookie": cookie}
        if platform == "bilibili":
            for part in cookie.split(";"):
                key_name, sep, value = part.strip().partition("=")
                if sep and key_name:
                    raw[key_name.strip().lower()] = value.strip()
            raw["cookie"] = cookie
        plain = adapter.parse_manual_input(raw)
    except ValueError as exc:
        _log(db, key.id, "update_cookie", platform, "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.account_id is not None:
        account = db.get(PlatformAccount, body.account_id)
        if account is None or account.is_system or account.status == "deleted":
            _log(db, key.id, "update_cookie", platform, "error", int((time.time() - t0) * 1000))
            raise HTTPException(status_code=409, detail="目标账号不存在或已停用")
        if account.platform != platform:
            _log(db, key.id, "update_cookie", platform, "error", int((time.time() - t0) * 1000))
            raise HTTPException(status_code=409, detail="目标账号平台不匹配")
    elif body.external_id:
        account = db.scalar(
            select(PlatformAccount).where(
                PlatformAccount.platform == platform,
                PlatformAccount.external_id == body.external_id,
                PlatformAccount.is_system.is_(False),
                PlatformAccount.status != "deleted",
            )
        )
        if account is None:
            _log(db, key.id, "update_cookie", platform, "error", int((time.time() - t0) * 1000))
            raise HTTPException(status_code=409, detail="未找到指定 external_id 的账号")
    else:
        candidates = db.scalars(
            select(PlatformAccount)
            .where(
                PlatformAccount.platform == platform,
                PlatformAccount.is_system.is_(False),
                PlatformAccount.status != "deleted",
            )
            .order_by(PlatformAccount.id)
        ).all()
        if len(candidates) > 1:
            _log(db, key.id, "update_cookie", platform, "error", int((time.time() - t0) * 1000))
            raise HTTPException(
                status_code=409,
                detail="该平台有多个账号，请显式提供 account_id 或 external_id，禁止隐式覆盖第一个",
            )
        account = candidates[0] if candidates else None
    if account is None:
        account = PlatformAccount(
            platform=platform, display_name=display_name, credential_kind=adapter.credential_kind
        )
        db.add(account)
        db.flush()
    elif display_name:
        account.display_name = display_name
    _save_credential(db, account, plain)
    account.status, account.status_message = "unchecked", ""
    db.commit()
    db.refresh(account)
    _log(db, key.id, "update_cookie", platform, "ok", int((time.time() - t0) * 1000))
    return {"account_id": account.id, "platform": account.platform, "status": account.status}


@router.post("/accounts/{account_id}/check")
async def skill_check_account(
    account_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """立即对某账号做一次登录态体检。"""
    from app.api.accounts import _run_check

    t0 = time.time()
    account = db.get(PlatformAccount, account_id)
    if account is None or account.is_system or account.status == "deleted":
        _log(db, key.id, "check_account", f"id={account_id}", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=404, detail="账号不存在")
    result = await _run_check(db, account, actor=f"apikey:{key.id}")
    _log(db, key.id, "check_account", f"id={account_id}", "ok", int((time.time() - t0) * 1000))
    return result.model_dump() if hasattr(result, "model_dump") else result


@router.post("/assets/export")
def skill_export_assets(
    body: ExportRequest,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """导出素材文档（md / json / breakdown），与前端 /api/assets/export 等价。

    请求体**直接复用** ``assets.ExportRequest``，不再本地定义一份同构模型。此前
    这里有一份逐字复制的 ``ExportBody``，格式白名单只到 md/json；新增
    ``breakdown`` 时只改了 ``assets.py``，于是 MCP 的导出在**这一层**被 422 拒掉
    ——而错误详情在转发链上看不见，表现为「导出成功但文档是空的」，白查了很久。
    两份同构模型就是漂移的来源，删掉重复的那份是唯一稳的修法。

    用模型做参数（而不是 ``dict``）还有两个附带好处：FastAPI 照旧把校验失败转成
    422，以及生成的 TS 类型仍然是具名接口而不是 ``Record<string, unknown>``。
    """
    t0 = time.time()
    result = export_assets(body, db)
    _log(
        db,
        key.id,
        "export_assets",
        f"n={len(body.asset_ids)} fmt={body.format}",
        "ok",
        int((time.time() - t0) * 1000),
    )
    return result


@router.post("/import-article")
async def skill_import_article(
    request: Request,
    body: dict,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """导入单篇公众号文章（API Key 通道，与前端能力对等）。"""
    from app.modules.article_import import ArticleImportError
    from app.services.import_service import import_wechat_article

    t0 = time.time()
    url = (body or {}).get("url", "")
    try:
        asset, _created = await import_wechat_article(db, url)
        _log(db, key.id, "import_article", url[:200], "ok", int((time.time() - t0) * 1000))
        return {"asset_id": asset.id, "content_id": asset.content_id}
    except ArticleImportError as exc:
        _log(db, key.id, "import_article", url[:200], "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/assets/{asset_id}/delete")
def skill_delete_asset(
    asset_id: int,
    body: dict,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """外部 Agent 删除素材：必须 confirm=true；软删除后由 worker 清理文件。"""
    from app.services.storage_lifecycle import request_asset_deletion

    t0 = time.time()
    if (body or {}).get("confirm") is not True:
        raise HTTPException(status_code=422, detail="删除素材必须显式确认：confirm=true")
    try:
        _asset, audit, job = request_asset_deletion(
            db,
            asset_id,
            actor=f"apikey:{key.id}",
            reason=str((body or {}).get("reason") or ""),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="素材不存在或已删除") from exc
    _log(db, key.id, "delete_asset", f"asset_id={asset_id} job={job.id}", "ok", int((time.time() - t0) * 1000))
    return {"ok": True, "asset_id": asset_id, "confirmed": True, "audit_id": audit.id, "job_id": job.id}


# ---------- 素材详情 / 正文 / 评论 / 拆解 / 理解 / 加工 ----------
@router.get("/assets/{asset_id}")
def skill_get_asset_detail(
    asset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """获取单条素材详情（元数据、互动指标、状态、转录与 AI 摘要/标签）。"""
    from app.api.assets import get_asset

    t0 = time.time()
    try:
        data = get_asset(asset_id, db=db)
    except HTTPException:
        _log(db, key.id, "get_asset_detail", f"asset={asset_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "get_asset_detail", f"asset={asset_id}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/assets/{asset_id}/article")
def skill_get_article(
    asset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """读取文章类素材（如公众号）的正文与元数据。"""
    from app.api.assets import get_article

    t0 = time.time()
    try:
        data = get_article(asset_id, db=db)
    except HTTPException:
        _log(db, key.id, "get_article", f"asset={asset_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "get_article", f"asset={asset_id}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/assets/{asset_id}/comments")
def skill_get_asset_comments(
    asset_id: int,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """分页读取素材的热门评论。"""
    from app.api.assets import list_comments

    t0 = time.time()
    try:
        data = list_comments(asset_id, db=db, limit=limit, offset=offset)
    except HTTPException:
        _log(db, key.id, "get_asset_comments", f"asset={asset_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "get_asset_comments", f"asset={asset_id}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/assets/{asset_id}/breakdown")
def skill_get_breakdown(
    asset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """查询素材已生成的爆款拆解报告或当前处理/认领状态。"""
    from app.api.assets import get_breakdown

    t0 = time.time()
    try:
        data = get_breakdown(asset_id, db=db)
    except HTTPException:
        _log(db, key.id, "get_breakdown", f"asset={asset_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "get_breakdown", f"asset={asset_id}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/assets/{asset_id}/understanding")
def skill_get_understanding(
    asset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """查询素材的高级档视频理解结果。"""
    from app.api.assets import get_understanding

    t0 = time.time()
    try:
        data = get_understanding(asset_id, db=db)
    except HTTPException:
        _log(db, key.id, "get_understanding", f"asset={asset_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "get_understanding", f"asset={asset_id}", "ok", int((time.time() - t0) * 1000))
    return data


class SkillProcessBody(BaseModel):
    action: str
    force: bool = False
    force_category: str | None = None
    use_cover: bool | None = None

    @field_validator("action")
    @classmethod
    def _known_action(cls, value: str) -> str:
        act = (value or "").strip().lower()
        if act not in ("download", "transcribe", "analyze", "understand", "breakdown"):
            raise ValueError("action 必须是 download/transcribe/analyze/understand/breakdown 之一")
        return act


@router.post("/assets/{asset_id}/process")
def skill_process_asset(
    asset_id: int,
    body: SkillProcessBody,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """触发素材加工：download / transcribe / analyze / understand / breakdown。"""
    from app.api.assets import (
        BreakdownRequest,
        ProcessRequest,
        enqueue_analyze,
        enqueue_breakdown,
        enqueue_download,
        enqueue_process,
        enqueue_transcribe,
    )

    t0 = time.time()
    try:
        if body.action == "download":
            result = enqueue_download(asset_id, db=db)
        elif body.action == "transcribe":
            result = enqueue_transcribe(asset_id, db=db)
        elif body.action == "analyze":
            result = enqueue_analyze(asset_id, db=db)
        elif body.action == "understand":
            result = enqueue_process(
                asset_id,
                ProcessRequest(
                    tier="advanced",
                    force_category=body.force_category,
                    use_cover=body.use_cover,
                ),
                db=db,
            )
        else:
            result = enqueue_breakdown(asset_id, BreakdownRequest(force=body.force), db=db)
    except HTTPException:
        _log(db, key.id, "process_asset", f"asset={asset_id} action={body.action}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "process_asset", f"asset={asset_id} action={body.action}", "ok", int((time.time() - t0) * 1000))
    return {"action": body.action, **result}


# ---------- 订阅源 / 采集运行 / 处理队列 ----------
@router.get("/subscriptions")
def skill_list_subscriptions(
    platform: str | None = None,
    account_id: int | None = None,
    source_type: str | None = None,
    enabled: bool | None = None,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """列出所有活跃订阅源（收藏夹/点赞/合集/关注），返回的 id 可直接用于 trigger_sync。"""
    t0 = time.time()
    stmt = select(Subscription).where(Subscription.deleted_at.is_(None))
    if platform:
        stmt = stmt.where(Subscription.platform == platform)
    if account_id is not None:
        stmt = stmt.where(Subscription.account_id == account_id)
    if source_type:
        stmt = stmt.where(Subscription.source_type == source_type)
    if enabled is not None:
        stmt = stmt.where(Subscription.enabled.is_(enabled))
    subs = db.scalars(stmt.order_by(Subscription.id)).all()
    out = [
        {
            "id": s.id,
            "account_id": s.account_id,
            "platform": s.platform,
            "source_type": s.source_type,
            "remote_id": s.remote_id,
            "title": s.title,
            "enabled": s.enabled,
            "sync_videos": s.sync_videos,
            "auto_download": s.auto_download,
            "interval_minutes": s.interval_minutes,
            "last_sync_at": s.last_sync_at.isoformat() if s.last_sync_at else None,
        }
        for s in subs
    ]
    _log(db, key.id, "list_subscriptions", f"platform={platform} type={source_type}", "ok", int((time.time() - t0) * 1000))
    return out


@router.post("/crawl-tasks/{task_id}/run")
def skill_run_crawl_task(
    task_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """立即触发一个已有的关键词采集任务执行。"""
    from app.application.commands.crawl import CrawlCommandError, enqueue_crawl

    t0 = time.time()
    try:
        job = enqueue_crawl(db, task_id)
    except CrawlCommandError as exc:
        _log(db, key.id, "run_crawl_task", f"task={task_id}", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _log(db, key.id, "run_crawl_task", f"task={task_id}", "ok", int((time.time() - t0) * 1000))
    return {"job_id": job.id, "status": "queued"}


@router.get("/jobs")
def skill_list_jobs(
    status: str | None = None,
    job_type: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """列出处理队列任务（复用 /api/pipeline/jobs）。"""
    from app.api.pipeline import list_jobs

    t0 = time.time()
    rows = list_jobs(db=db, status=status, job_type=job_type, limit=limit, offset=offset)
    _log(db, key.id, "list_jobs", f"status={status} type={job_type}", "ok", int((time.time() - t0) * 1000))
    return rows


@router.get("/jobs/{job_id}")
def skill_get_job(
    job_id: int,
    include_logs: bool = False,
    log_limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """查看单条队列任务的进度、错误信息与可选执行日志。"""
    from app.api.pipeline import get_job, get_job_logs

    t0 = time.time()
    try:
        data = get_job(job_id, db=db)
        if include_logs:
            data = {**data, "logs": get_job_logs(job_id, db=db, limit=log_limit, after_id=0)["logs"]}
    except HTTPException:
        _log(db, key.id, "get_job", f"job={job_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "get_job", f"job={job_id}", "ok", int((time.time() - t0) * 1000))
    return data


@router.post("/jobs/{job_id}/retry")
def skill_retry_job(
    job_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """重试一条失败的处理队列任务。"""
    from app.api.pipeline import retry_job

    t0 = time.time()
    try:
        result = retry_job(job_id, db=db)
    except HTTPException:
        _log(db, key.id, "retry_job", f"job={job_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "retry_job", f"job={job_id}", "ok", int((time.time() - t0) * 1000))
    return result


# ---------- P1: 采集任务管理 / 关注刷新与同步开关 / 深度分析与指标刷新 ----------
class SkillCrawlTaskUpdateBody(BaseModel):
    platform: str | None = None
    keyword: str | None = None
    account_id: int | None = None
    sort: str | None = None
    limit_per_run: int | None = None
    comment_mode: str | None = None
    to_candidate: bool | None = None
    min_play: int | None = None
    interval_minutes: int | None = None
    enabled: bool | None = None


@router.post("/crawl-tasks/{task_id}/update")
def skill_update_crawl_task(
    task_id: int,
    body: SkillCrawlTaskUpdateBody,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """局部更新或启停一个关键词采集任务（仅传需要修改的字段）。"""
    from app.api.crawl_tasks import _out as _crawl_out
    from app.application.commands.crawl_task import apply_crawl_task_command

    t0 = time.time()
    task = db.get(CrawlTask, task_id)
    if task is None:
        _log(db, key.id, "update_crawl_task", f"task={task_id}", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=404, detail="任务不存在")
    merged = {
        "platform": task.platform,
        "keyword": task.keyword,
        "account_id": task.account_id,
        "sort": task.sort,
        "limit_per_run": task.limit_per_run,
        "comment_mode": task.comment_mode,
        "to_candidate": task.to_candidate,
        "min_play": task.min_play,
        "interval_minutes": task.interval_minutes,
        "enabled": task.enabled,
    }
    changes = body.model_dump(exclude_unset=True)
    merged.update(changes)
    try:
        cmd = CrawlTaskCommand(**merged)
        task = apply_crawl_task_command(db, task, cmd)
    except ValueError as exc:
        _log(db, key.id, "update_crawl_task", f"task={task_id}", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _log(db, key.id, "update_crawl_task", f"task={task_id} keys={sorted(changes)}", "ok", int((time.time() - t0) * 1000))
    return _crawl_out(task)


@router.post("/crawl-tasks/{task_id}/delete")
def skill_delete_crawl_task(
    task_id: int,
    body: dict,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """删除一个关键词采集任务（必须显式传 confirm=true）。"""
    t0 = time.time()
    if (body or {}).get("confirm") is not True:
        raise HTTPException(status_code=422, detail="删除采集任务必须显式确认：confirm=true")
    task = db.get(CrawlTask, task_id)
    if task is None:
        _log(db, key.id, "delete_crawl_task", f"task={task_id}", "error", int((time.time() - t0) * 1000))
        raise HTTPException(status_code=404, detail="任务不存在")
    result = delete_crawl_task(db, task)
    _log(
        db,
        key.id,
        "delete_crawl_task",
        f"task={task_id} jobs_dismissed={result.get('dismissed', 0)}",
        "ok",
        int((time.time() - t0) * 1000),
    )
    return {"ok": True, "task_id": task_id, "confirmed": True}


@router.get("/crawl-tasks/{task_id}/runs")
def skill_list_crawl_runs(
    task_id: int,
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """查看某个关键词采集任务的历次运行记录。"""
    from app.api.crawl_tasks import list_runs

    t0 = time.time()
    rows = list_runs(task_id, db=db, limit=limit)
    _log(db, key.id, "list_crawl_runs", f"task={task_id}", "ok", int((time.time() - t0) * 1000))
    return rows


class SkillFollowCreatorBody(BaseModel):
    platform: str
    author_id: str
    author_name: str = ""
    account_id: int | None = None
    sync_videos: bool = False


@router.post("/followed-creators")
def skill_follow_creator(
    body: SkillFollowCreatorBody,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """关注一个博主（通常来自 search_platform 返回的 platform + author_id）。

    幂等：已关注时复用同一行；归档过的会恢复关注；默认只建立关注关系，
    ``sync_videos=true`` 才同时开启视频同步并下载。
    """
    from app.api.followed_creators import follow_creator_projection

    t0 = time.time()
    summary = f"{body.platform}:{body.author_id}"
    try:
        result = follow_creator_projection(
            db,
            platform=body.platform,
            author_id=body.author_id,
            author_name=body.author_name,
            account_id=body.account_id,
            sync_videos=body.sync_videos,
        )
    except HTTPException:
        _log(db, key.id, "follow_creator", summary, "error", int((time.time() - t0) * 1000))
        raise
    _log(
        db, key.id, "follow_creator", f"{summary} fc={result['id']}", "ok",
        int((time.time() - t0) * 1000),
    )
    return result


class SkillRefreshFollowsBody(BaseModel):
    account_id: int
    force: bool = False


@router.post("/followed-creators/refresh")
async def skill_refresh_followed_creators(
    body: SkillRefreshFollowsBody,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """刷新指定账号的关注博主列表（带缓存与风控冷却保护）。"""
    from app.api.followed_creators import RefreshIn, refresh

    t0 = time.time()
    try:
        result = await refresh(RefreshIn(account_id=body.account_id, force=body.force), db=db)
    except HTTPException:
        _log(db, key.id, "refresh_followed_creators", f"account={body.account_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "refresh_followed_creators", f"account={body.account_id}", "ok", int((time.time() - t0) * 1000))
    return result


class SkillFollowedCreatorToggleBody(BaseModel):
    sync_enabled: bool | None = None
    sync_videos: bool | None = None
    full_sync: bool | None = None


@router.post("/followed-creators/{fc_id}/update")
def skill_update_followed_creator(
    fc_id: int,
    body: SkillFollowedCreatorToggleBody,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """切换单个关注博主的跟踪/同步视频/全量同步开关。"""
    from app.api.followed_creators import ToggleIn, update_followed_creator

    t0 = time.time()
    try:
        result = update_followed_creator(
            fc_id,
            ToggleIn(
                sync_enabled=body.sync_enabled,
                sync_videos=body.sync_videos,
                full_sync=body.full_sync,
            ),
            db=db,
        )
    except HTTPException:
        _log(db, key.id, "update_followed_creator", f"fc={fc_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "update_followed_creator", f"fc={fc_id}", "ok", int((time.time() - t0) * 1000))
    return result


@router.get("/accounts/{account_id}/sync-switches")
def skill_list_sync_switches(
    account_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """查看账号总开关（沉默期）以及收藏/稍后再看/关注列表同步开关状态。"""
    from app.api.sync_switches import list_switches

    t0 = time.time()
    try:
        data = list_switches(account_id, db=db)
    except HTTPException:
        _log(db, key.id, "list_sync_switches", f"account={account_id}", "error", int((time.time() - t0) * 1000))
        raise
    account = db.get(PlatformAccount, account_id)
    data = {**data, "account_sync_enabled": bool(account.sync_enabled) if account else False}
    _log(db, key.id, "list_sync_switches", f"account={account_id}", "ok", int((time.time() - t0) * 1000))
    return data


class SkillSyncSwitchBody(BaseModel):
    key: str  # account / favorite / watch_later / creator
    enabled: bool
    only_new: bool | None = None


@router.post("/accounts/{account_id}/sync-switches")
async def skill_update_sync_switch(
    account_id: int,
    body: SkillSyncSwitchBody,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """切换账号级同步开关：key='account' 控制沉默期总开关，或 favorite/watch_later/creator。"""
    from app import schemas
    from app.api.accounts import update_account_sync_enabled
    from app.api.sync_switches import SwitchIn, update_switch

    t0 = time.time()
    try:
        if body.key == "account":
            out = update_account_sync_enabled(
                account_id, schemas.AccountSyncToggle(enabled=body.enabled), db=db
            )
            result = {"key": "account", "account_id": account_id, "enabled": bool(out.sync_enabled)}
        else:
            result = await update_switch(
                account_id, body.key, SwitchIn(enabled=body.enabled, only_new=body.only_new), db=db
            )
    except HTTPException:
        _log(db, key.id, "update_sync_switch", f"account={account_id} key={body.key}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "update_sync_switch", f"account={account_id} key={body.key} enabled={body.enabled}", "ok", int((time.time() - t0) * 1000))
    return result


@router.get("/analytics/creators")
def skill_get_creator_analytics(
    limit: int = Query(20, ge=1, le=200),
    account_id: int | None = None,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """作者维度排行榜（发布量、粉丝、认证信息）。"""
    from app.api.analytics import analytics_creators

    t0 = time.time()
    data = analytics_creators(db=db, limit=limit, account_id=account_id)
    _log(db, key.id, "get_creator_analytics", f"limit={limit}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/analytics/keywords")
def skill_get_keyword_analytics(
    limit: int = Query(20, ge=1, le=200),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """关键词采集任务产出统计排行。"""
    from app.api.analytics import analytics_keywords

    t0 = time.time()
    data = analytics_keywords(db=db, limit=limit)
    _log(db, key.id, "get_keyword_analytics", f"limit={limit}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/analytics/content/{content_id}/trend")
def skill_get_content_trend(
    content_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """单条内容的历史互动指标趋势快照。"""
    from app.api.analytics import content_trend

    t0 = time.time()
    data = content_trend(content_id, db=db)
    _log(db, key.id, "get_content_trend", f"content={content_id}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/analytics/creator/{author_id}/report")
def skill_get_creator_report(
    author_id: str,
    platform: str | None = None,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """单个对标博主的内容策略深度报告（概览/节奏/Top/爆款规律/支柱/基准/缺口）。"""
    from app.api.analytics import creator_report

    t0 = time.time()
    try:
        data = creator_report(author_id, platform=platform, db=db)
    except HTTPException:
        _log(db, key.id, "get_creator_report", f"author={author_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "get_creator_report", f"author={author_id}", "ok", int((time.time() - t0) * 1000))
    return data


@router.get("/creator-distill/runs")
def skill_list_creator_distill_runs(
    platform: str | None = None,
    author_id: str | None = None,
    track: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """列出博主蒸馏运行记录（可按平台/作者/轨道筛选），看哪些博主已有蒸馏报告。"""
    from app.services import creator_distill_service as distill

    t0 = time.time()
    try:
        runs = distill.list_runs(
            db, platform=platform, author_id=author_id, track=track, limit=limit
        )
    except distill.DistillInputError as exc:
        _log(
            db,
            key.id,
            "list_creator_distill_runs",
            f"platform={platform} author={author_id} track={track}",
            "error",
            int((time.time() - t0) * 1000),
        )
        raise HTTPException(status_code=400, detail=str(exc))
    items = [distill.run_summary(run) for run in runs]
    _log(
        db,
        key.id,
        "list_creator_distill_runs",
        f"platform={platform} author={author_id} track={track}",
        "ok",
        int((time.time() - t0) * 1000),
    )
    return {"items": items, "count": len(items)}


@router.get("/creator-distill/runs/{run_id}")
def skill_get_creator_distill_report(
    run_id: int,
    include_markdown: bool = False,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_READ)),
):
    """读取指定编号的博主蒸馏报告：结构化方法论、证据校验、语料覆盖。

    ``include_markdown=true`` 时附带与导出接口一致的完整 Markdown。
    """
    from app.services import creator_distill_service as distill
    from app.services.creator_distill_doc import render_report_markdown
    from app.services.knowledge_export import clean_report_text

    t0 = time.time()
    run = distill.get_run(db, run_id)
    if run is None:
        _log(
            db,
            key.id,
            "get_creator_distill_report",
            f"run={run_id}",
            "error",
            int((time.time() - t0) * 1000),
        )
        raise HTTPException(status_code=404, detail="运行不存在")
    data = distill.run_detail(run)
    if include_markdown:
        if not run.report:
            _log(
                db,
                key.id,
                "get_creator_distill_report",
                f"run={run_id} md=true",
                "error",
                int((time.time() - t0) * 1000),
            )
            raise HTTPException(
                status_code=409,
                detail={"code": "report_not_ready", "message": "报告尚未生成"},
            )
        data["markdown"] = clean_report_text(render_report_markdown(run))
    _log(
        db,
        key.id,
        "get_creator_distill_report",
        f"run={run_id} md={include_markdown}",
        "ok",
        int((time.time() - t0) * 1000),
    )
    return data


@router.post("/assets/{asset_id}/refresh-metrics")
def skill_refresh_asset_metrics(
    asset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require(Action.SKILLS_WRITE)),
):
    """按需入队刷新单条素材的最新互动指标（播放/点赞/评论/收藏/分享）。"""
    from app.api.assets import enqueue_refresh_metrics

    t0 = time.time()
    try:
        result = enqueue_refresh_metrics(asset_id, db=db)
    except HTTPException:
        _log(db, key.id, "refresh_asset_metrics", f"asset={asset_id}", "error", int((time.time() - t0) * 1000))
        raise
    _log(db, key.id, "refresh_asset_metrics", f"asset={asset_id}", "ok", int((time.time() - t0) * 1000))
    return result
