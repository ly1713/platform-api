"""博主蒸馏 API：文章作者聚合、预览、启动、运行记录、取消、导出。

路由前缀 ``/api/creator-distill``；读接口需要 ``creator_distill.read``，
启动/取消需要 ``creator_distill.manage``（当前均为管理员）。
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app import schemas
from app.core.authz import Action, require
from app.db import get_db
from app.services import creator_distill_service as service
from app.services.creator_distill_doc import render_report_markdown
from app.services.knowledge_export import clean_report_text

router = APIRouter(prefix="/api/creator-distill", tags=["creator-distill"])


def _conflict(exc: service.DistillConflictError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.run_id:
        detail["run_id"] = exc.run_id
    return HTTPException(status_code=409, detail=detail)


def _input_error(exc: service.DistillInputError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get(
    "/article-authors",
    response_model=schemas.CreatorDistillAuthorListOut,
    dependencies=[Depends(require(Action.CREATOR_DISTILL_READ))],
)
def article_authors(
    q: str = "",
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    items = service.article_authors(db, q=q, limit=limit)
    return {"items": items, "count": len(items)}


@router.post(
    "/preview",
    response_model=schemas.CreatorDistillPreviewOut,
    dependencies=[Depends(require(Action.CREATOR_DISTILL_READ))],
)
def preview(body: schemas.CreatorDistillPreviewIn, db: Session = Depends(get_db)):
    try:
        return service.preview(
            db,
            platform=body.platform,
            author_id=body.author_id,
            author_name=body.author_name,
            track=body.track,
            options=body.options.model_dump(),
        )
    except service.DistillInputError as exc:
        raise _input_error(exc)


@router.post(
    "/runs",
    status_code=202,
    response_model=schemas.CreatorDistillStartOut,
    dependencies=[Depends(require(Action.CREATOR_DISTILL_MANAGE))],
)
def start_run(body: schemas.CreatorDistillStartIn, db: Session = Depends(get_db)):
    try:
        run = service.start_run(
            db,
            platform=body.platform,
            author_id=body.author_id,
            author_name=body.author_name,
            track=body.track,
            options=body.options.model_dump(),
        )
    except service.DistillInputError as exc:
        raise _input_error(exc)
    except service.DistillConflictError as exc:
        raise _conflict(exc)
    return {"run_id": run.id, "status": run.status}


@router.get(
    "/runs",
    response_model=schemas.CreatorDistillRunListOut,
    dependencies=[Depends(require(Action.CREATOR_DISTILL_READ))],
)
def list_runs(
    platform: str | None = None,
    author_id: str | None = None,
    track: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    runs = service.list_runs(db, platform=platform, author_id=author_id, track=track, limit=limit)
    items = [service.run_summary(run) for run in runs]
    return {"items": items, "count": len(items)}


@router.get(
    "/runs/{run_id}",
    response_model=schemas.CreatorDistillRunDetailOut,
    dependencies=[Depends(require(Action.CREATOR_DISTILL_READ))],
)
def get_run(run_id: int, db: Session = Depends(get_db)):
    run = service.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")
    return service.run_detail(run)


@router.post(
    "/runs/{run_id}/cancel",
    response_model=schemas.CreatorDistillCancelOut,
    dependencies=[Depends(require(Action.CREATOR_DISTILL_MANAGE))],
)
def cancel_run(run_id: int, db: Session = Depends(get_db)):
    run = service.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")
    try:
        run = service.cancel_run(db, run)
    except service.DistillConflictError as exc:
        raise _conflict(exc)
    return {"run_id": run.id, "status": run.status, "cancelled": True}


@router.get(
    "/runs/{run_id}/export",
    response_class=Response,
    responses={
        200: {
            "description": "Markdown 报告文件",
            "content": {"text/markdown": {"schema": {"type": "string"}}},
        }
    },
    dependencies=[Depends(require(Action.CREATOR_DISTILL_READ))],
)
def export_run(run_id: int, db: Session = Depends(get_db)):
    run = service.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")
    if not run.report:
        raise HTTPException(
            status_code=409,
            detail={"code": "report_not_ready", "message": "报告尚未生成，无法导出"},
        )
    markdown = clean_report_text(render_report_markdown(run))
    ascii_name = f"creator-distill-{run.track}-{run.id}.md"
    utf8_name = quote(f"博主蒸馏-{(run.author_name or run.author_id or '作者')}-{run.track}-{run.id}.md")
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}"
    }
    return Response(content=markdown, media_type="text/markdown; charset=utf-8", headers=headers)
