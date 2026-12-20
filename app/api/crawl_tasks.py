"""关键词采集任务 API（P5）。"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import schemas
from app.application.commands.crawl import CrawlCommandError, enqueue_crawl
from app.application.commands.crawl_task import (
    CrawlTaskCommand,
    apply_crawl_task_command,
    create_crawl_task,
    delete_crawl_task,
)
from app.db import get_db
from app.models import CrawlRun, CrawlTask
from app.core.authz import Action, require

router = APIRouter(prefix="/api/crawl-tasks", tags=["crawl"])


class CrawlTaskIn(CrawlTaskCommand):
    @model_validator(mode="before")
    @classmethod
    def _translate_legacy_comment_bool(cls, data):
        if isinstance(data, dict) and "with_comments" in data and "comment_mode" not in data:
            data = dict(data)
            data["comment_mode"] = "force" if data.pop("with_comments") else "off"
        return data


def _out(t: CrawlTask) -> dict:
    return {
        "id": t.id,
        "platform": t.platform,
        "account_id": t.account_id,
        "keyword": t.keyword,
        "sort": t.sort,
        "limit_per_run": t.limit_per_run,
        "comment_mode": t.comment_mode,
        "to_candidate": t.to_candidate,
        "min_play": t.min_play,
        "interval_minutes": t.interval_minutes,
        "enabled": t.enabled,
        "last_run_at": t.last_run_at.isoformat() if t.last_run_at else None,
        "last_attempt_at": t.last_attempt_at.isoformat() if t.last_attempt_at else None,
    }


@router.get("", response_model=list[schemas.CrawlTaskOut], dependencies=[Depends(require(Action.CRAWL_TASK_READ))])
def list_tasks(db: Session = Depends(get_db)):
    tasks = db.scalars(select(CrawlTask).order_by(CrawlTask.id.desc())).all()
    return [_out(t) for t in tasks]


@router.post("", response_model=schemas.CrawlTaskOut, dependencies=[Depends(require(Action.CRAWL_TASK_MANAGE))])
def create_task(body: CrawlTaskIn, db: Session = Depends(get_db)):
    try:
        task = create_crawl_task(db, body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _out(task)


@router.put("/{task_id}", response_model=schemas.CrawlTaskOut, dependencies=[Depends(require(Action.CRAWL_TASK_MANAGE))])
def update_task(task_id: int, body: CrawlTaskIn, db: Session = Depends(get_db)):
    task = db.get(CrawlTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        task = apply_crawl_task_command(db, task, body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _out(task)


@router.delete("/{task_id}", response_model=schemas.OkOut, dependencies=[Depends(require(Action.CRAWL_TASK_MANAGE))])
def delete_task(task_id: int, db: Session = Depends(get_db)):
    task = db.get(CrawlTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    delete_crawl_task(db, task)
    return {"ok": True}


@router.post("/{task_id}/run", response_model=schemas.JobRefOut, dependencies=[Depends(require(Action.CRAWL_RUN))])
def run_task(task_id: int, db: Session = Depends(get_db)):
    try:
        job = enqueue_crawl(db, task_id)
    except CrawlCommandError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"job_id": job.id, "status": "queued"}


@router.get("/{task_id}/runs", response_model=list[schemas.CrawlRunOut], dependencies=[Depends(require(Action.CRAWL_TASK_READ))])
def list_runs(task_id: int, db: Session = Depends(get_db), limit: int = Query(20, ge=1, le=100)):
    runs = db.scalars(
        select(CrawlRun).where(CrawlRun.task_id == task_id).order_by(CrawlRun.id.desc()).limit(limit)
    ).all()
    return [
        {
            "id": r.id,
            "job_id": r.job_id,
            "status": r.status,
            "account_id": r.account_id,
            "fetched": r.fetched,
            "added": r.added,
            "error": r.error,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "heartbeat_at": r.heartbeat_at.isoformat() if r.heartbeat_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        }
        for r in runs
    ]


# 试搜与内容列表。两条都是**静态路径段**（`/search`、`/contents`），与上面
# `/{task_id}/run`、`/{task_id}/runs` 的段数不同，今天不会互相抢匹配。但将来若有人
# 加一条 `GET /{task_id}`，FastAPI 按注册顺序匹配，`/search` 就会被当成
# `task_id="search"` 吃掉 —— 那时请把这两条挪到 `/{task_id}` 系列**之前**。
# （现在挪不挪都一样，注释写在这里是为了那一刻有人能看见。）


@router.get("/search", response_model=schemas.KeywordSearchOut, dependencies=[Depends(require(Action.CRAWL_TASK_READ))])
async def search_platform(
    platform: str = Query(..., description="bilibili / douyin / xhs / kuaishou / zhihu"),
    keyword: str = Query(..., min_length=1, max_length=256),
    sort: str = Query("popular", pattern="^(popular|latest)$"),
    limit: int = Query(20, ge=1, le=100),
    account_id: int | None = Query(None, description="指定采集账号；不传则自动选"),
    db: Session = Depends(get_db),
):
    """**试搜**：拿平台搜索结果直接返回，不落库、不建任务、不触发下载。

    与 `POST /api/crawl-tasks`（建任务）的区别是这里有返回值可读。此前只能靠
    「建任务 → 跑 worker → search_assets 翻素材库」才能看到搜到什么，而且还得开
    `to_candidate=true` 才看得见 —— 等于为了"看一眼"先下几个 G 的视频。
    """
    from app.services.crawl_service import KeywordSearchError, search_platform as _search

    try:
        return await _search(
            db, platform=platform, keyword=keyword, sort=sort, limit=limit, account_id=account_id
        )
    except KeywordSearchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=str(exc),
            headers=exc.headers(),
        ) from exc


@router.get("/contents", response_model=schemas.CrawledContentListOut, dependencies=[Depends(require(Action.CRAWL_TASK_READ))])
def list_crawled_contents(
    task_id: int | None = Query(None, description="只看某个采集任务抓到的内容"),
    platform: str | None = None,
    keyword: str | None = Query(None, description="按标题模糊匹配"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """列出**已采集入库**的内容（`source_kind='crawl'`），有没有素材行都能查到。

    `search_assets` 是 `media_asset JOIN content_item` 的内连接，`to_candidate=false`
    抓进来的内容在那边一条都看不到。这条补的是那一半：`list_crawl_runs` 告诉你
    「抓了几条」，这里告诉你「抓到了什么」。
    """
    from app.services.crawl_service import list_crawled_contents as _list

    return _list(
        db, task_id=task_id, platform=platform, keyword=keyword, limit=limit, offset=offset
    )
