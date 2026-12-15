"""语义检索 API：建索引、看覆盖、按意思搜。

与素材库 API 的分工：素材库回答「按条件筛出哪些」，这里回答「按意思像哪些」。
两个能力可以叠加——``semantic_search`` 接受素材库当前筛选出的候选集，只在这个
子集里按语义排序。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import schemas
from app.core import queue as queue_mod
from app.core.authz import Action, require
from app.db import get_db
from app.models import ContentItem, MediaAsset
from app.services import semantic_search

# 鉴权由策略表统一声明（app.core.authz）：读类 SEMANTIC_READ，建/清索引 SEMANTIC_INDEX。
# 架构测试会核对每个路由都带 Action 标记，新增端点漏挂会直接失败。
router = APIRouter(prefix="/api/semantic", tags=["semantic"])


class SemanticSearchBody(BaseModel):
    query: str = Field(default="", max_length=500)
    top_k: int = Field(default=semantic_search.DEFAULT_TOP_K, ge=1, le=100)
    # 先按素材库当前筛选条件收窄，再在这个子集里按语义排序。
    platform: str | None = None
    account_id: int | None = None
    category: str | None = None
    content_type: str | None = None
    transcribe_status: str | None = None


class IndexBody(BaseModel):
    asset_ids: list[int] = Field(default_factory=list)
    all: bool = False
    force: bool = False


@router.get("/status", response_model=schemas.SemanticStatusOut, dependencies=[Depends(require(Action.SEMANTIC_READ))])
def semantic_status(db: Session = Depends(get_db)):
    """语义检索就绪状态与索引覆盖情况。

    页面靠 ``ready`` 决定要不要展示搜索入口。``ready=false`` 时下面还带着
    ``reason``——直接说清「缺的是哪一步」，而不是给一个点不动的灰按钮。
    """
    stats: dict = semantic_search.embedding_index_stats(db)
    rerank = semantic_search.resolve_retrieval_model(db, "reranking")
    stats["rerank_model_key"] = rerank[0].model_key if rerank else ""
    if not stats["ready"]:
        stats["reason"] = (
            "还没有指定嵌入模型：去「模型接入 → 工作分配」给「语义检索」选一个，"
            "然后在素材库点「建立索引」"
        )
    elif stats["needs_rebuild"]:
        stats["reason"] = "嵌入模型已变更，旧索引不可用，请点「建立索引」全量重建"
    elif stats["indexed"] == 0:
        stats["reason"] = "嵌入模型已就绪，但还没有任何素材建立索引"
    else:
        stats["reason"] = ""
    return stats


@router.post("/search", response_model=schemas.SemanticSearchOut, dependencies=[Depends(require(Action.SEMANTIC_READ))])
async def semantic_search_api(body: SemanticSearchBody, db: Session = Depends(get_db)):
    """按意思搜索素材。未配置向量模型时返回 409（可执行的冲突），而不是 500。

    返回的是**和列表页同一种卡片**（外加 ``score`` 相关度），不是一个精简的
    「标题 + 分数」列表。语义搜索是素材库的另一种排序方式，不是另一个功能：
    用户搜到的每一条都该能直接播放/看详情/加勾选，否则还得自己回去再找一遍。
    """
    candidates = _candidate_ids(db, body)
    try:
        result = await semantic_search.semantic_search(
            db, body.query, top_k=body.top_k, candidates=candidates
        )
    except semantic_search.SemanticSearchUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    hits = result.pop("items", [])
    result["items"] = attach_asset_cards(db, hits)
    return result


def attach_asset_cards(db: Session, hits: list[dict]) -> list[dict]:
    """按搜索结果顺序给每条命中补一份完整卡片，并把 ``score`` 贴在卡片上。

    顺序必须沿用 ``hits``（相似度/重排序），不能用 SQL 的返回顺序——重排的意义
    就在于顺序，取回时打乱等于白做。
    """
    from app.api.assets import build_asset_cards

    ids = [int(hit["asset_id"]) for hit in hits]
    if not ids:
        return []
    rows = db.execute(
        select(MediaAsset, ContentItem)
        .join(ContentItem, MediaAsset.content_id == ContentItem.id)
        .where(MediaAsset.id.in_(ids), MediaAsset.deleted_at.is_(None))
    ).all()
    cards = {card["asset_id"]: card for card in build_asset_cards(db, list(rows))}
    out = []
    for hit in hits:
        card = cards.get(int(hit["asset_id"]))
        if card is None:
            continue
        # 相关度 = 这次向量（或重排）算出来的分，不是点赞数那种业务指标。
        card["score"] = hit.get("score", 0)
        card["source_text_chars"] = hit.get("source_text_chars", 0)
        out.append(card)
    return out


def _candidate_ids(db: Session, body: SemanticSearchBody) -> list[int] | None:
    """把筛选条件交给 service（HTTP 与 MCP 两条通道共用同一份筛选语义）。"""
    return semantic_search.candidate_asset_ids(
        db,
        platform=body.platform,
        account_id=body.account_id,
        category=body.category,
        content_type=body.content_type,
        transcribe_status=body.transcribe_status,
    )


@router.post("/index", response_model=schemas.SemanticIndexOut)
def semantic_index_api(
    body: IndexBody,
    db: Session = Depends(get_db),
    actor=Depends(require(Action.SEMANTIC_INDEX)),
):
    """排队建立向量索引。返回排了什么、跳过了什么。

    不在这里同步跑：建 9k 条索引要打 600 多次外部请求，放在 HTTP 请求里会
    超时，也挡住了页面的其他操作。入队后由 worker 分批处理。
    """
    if not body.all and not body.asset_ids:
        raise HTTPException(status_code=422, detail="需要 asset_ids 或 all=true")
    if semantic_search.resolve_retrieval_model(db, "embedding") is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "没有可用的向量模型：请到「模型接入 → 工作分配」给「语义检索」"
                "指定一个嵌入模型（例如 qwen3-embedding-8b）"
            ),
        )
    payload: dict = {"force": bool(body.force)}
    if body.all:
        payload["all"] = True
    else:
        payload["asset_ids"] = body.asset_ids
    job = queue_mod.enqueue(db, "embed_assets", payload, priority=200)
    db.commit()
    return {"ok": True, "job_id": job.id, "queued": len(body.asset_ids) if not body.all else 0}


@router.delete("/index", response_model=schemas.SemanticClearOut)
def semantic_clear_index(
    db: Session = Depends(get_db),
    actor=Depends(require(Action.SEMANTIC_INDEX)),
    model_key: str | None = None,
):
    """清空向量索引（换嵌入模型后必须清，否则新旧向量空间混在一起）。"""
    removed = semantic_search.clear_index(db, model_key)
    return {"ok": True, "removed": removed}
