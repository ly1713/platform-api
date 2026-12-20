"""视频理解外移 API（``/api/agent/understanding/*``）：外部 agent 取料、认领、回传。

与 ``agent_breakdown`` 同构（同一套 scope 分层、同一种错误语义、同一份清单目录），
差别只在材料：这边发的是**视频本体**，所以多两件事——

1. 签名下载通道（``/api/agent/media/{asset_id}``）：agent 的下载器带不了自定义头，
   那一步必须无鉴权，于是改用短时签名（设计 §8.3）。
2. 类型可改判（``reported_category``）：平台判类只看标题/转录，外部的眼睛更好。
   允许它改判但要落库，否则库里记的类型与报告内容永远不符。

错误语义与拆解一致：``403`` scope 不足或签名无效、``404`` 素材不存在、``409`` 时机
冲突（不在外派状态 / 被他人持有 / 租约过期 / 次数用尽）、``422`` 未通过契约校验。
"""

from __future__ import annotations

import os
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import agent_manifest as catalog
from app.core import storage
from app.core.authz import Action, require
from app.core import understand_contract as contract
from app.core.media_signature import sign_media_url, verify_media_signature
from app.core.process_settings import get_taxonomy
from app.core.understand_settings import get_understand_settings
from app.db import get_db
from app.domain.workflow import ACTIVE_RUN_STATES, StepState
from app.models import ApiCallLog, ApiKey, ContentItem, MediaAsset, PipelineRun, PipelineStep
from app.services import claim_lease
from app.services import understanding_claim as claim_svc
from app.services import understanding_packet as packet_svc
from app.services.storage_lifecycle import get_live_asset

router = APIRouter(prefix="/api/agent", tags=["agent"])

# 取料只需 read（先看再决定接不接）；认领/回传/放弃要 understand（见 app.core.authz）。
ReadDep = require(Action.AGENT_READ)
WriteDep = require(Action.AGENT_UNDERSTAND)


def _log(db: Session, key_id: int | None, tool: str, params: str, status: str, t0: float) -> None:
    db.add(
        ApiCallLog(
            key_id=key_id,
            tool=tool,
            params_summary=params[:500],
            status=status,
            duration_ms=int((time.time() - t0) * 1000),
        )
    )
    db.commit()


def _key_id(key) -> int | None:
    """管理员通道没有 ApiKey 行（``require`` 返回 ``"admin"``）。"""
    return key.id if isinstance(key, ApiKey) else None


def _live_asset_or_404(db: Session, asset_id: int) -> MediaAsset:
    asset = get_live_asset(db, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    return asset


class ReportIn(BaseModel):
    """回传体。

    ``result`` 声明成 ``Any`` 而不是 ``dict``：定成 dict 时数组/字符串会被 pydantic
    用一套通用 422 信封挡掉，而契约层本来能给「理解结果不是 JSON 对象」这种可自纠的
    原因。同一种错误不该有两种格式（与拆解回传同一判断）。

    ``reported_category`` 可选：外部看完视频认为类型判错时填，平台据此修正内容行。
    """

    lease_token: str
    result: Any = Field(description="理解结果对象，结构见 understand://contract")
    reported_category: str = ""
    model: str = ""
    usage: dict = {}
    # 外部对「画面描述有多可信」的自评（0-1）；不提供时入库为 NULL（未知），
    # 不伪造成 0 让拆解误判（MOD8）。
    confidence: float | None = None


class ReleaseIn(BaseModel):
    lease_token: str
    reason: str = ""


class MediaOut(BaseModel):
    asset_id: int
    download_path: str
    expires_at: int | None = None
    expires_in: int = 0
    size_bytes: int = 0
    note: str = ""


# ============================================================
# 队列与料包（read）
# ============================================================


def _pending_steps(db: Session, *, limit: int) -> list[PipelineStep]:
    """正在等外部理解的步骤。

    判定条件是**步骤状态** ``external``，不是 ``understand_status``：后者是产物状态
    （pending/done），同一个 pending 既可能表示「内部排队跑」也可能表示「等外部」。
    拿它筛外部队列会把内部任务一起外放，导致两边同时加工同一条素材。
    """
    return list(
        db.scalars(
            select(PipelineStep)
            .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
            .join(MediaAsset, MediaAsset.id == PipelineRun.asset_id)
            .where(
                PipelineRun.status.in_(ACTIVE_RUN_STATES),
                PipelineStep.step == "understand_video",
                PipelineStep.status == StepState.EXTERNAL.value,
                MediaAsset.deleted_at.is_(None),
            )
            .order_by(PipelineStep.id.asc())
            .limit(limit * 3)
        ).all()
    )


def _asset_id_of(db: Session, step: PipelineStep) -> int:
    run = db.get(PipelineRun, step.run_id)
    return run.asset_id if run is not None else 0


@router.get("/understanding/pending")
def list_pending(
    request: Request,
    limit: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    key=Depends(ReadDep),
):
    """列出等着外部理解的素材（未认领 / 租约过期且认领次数未用尽）。"""
    t0 = time.time()
    max_attempts = int(get_understand_settings(db).get("max_attempts") or 3)
    now = claim_lease.now_utc()

    out: list[dict] = []
    for step in _pending_steps(db, limit=limit):
        asset_id = _asset_id_of(db, step)
        if not asset_id:
            continue
        claim = claim_svc.get_claim(db, asset_id)
        if claim is not None and claim_lease.is_live(claim, now):
            continue  # 别人正在做
        if claim is not None and (claim.attempts or 0) >= max_attempts:
            continue  # 次数用尽，等回收流程落 error，不再外放
        out.append(
            {
                "asset_id": asset_id,
                "attempts": claim.attempts if claim is not None else 0,
                "since": step.started_at.isoformat() if step.started_at else None,
            }
        )
        if len(out) >= limit:
            break
    _log(db, _key_id(key), "agent.list_pending_understanding", f"limit={limit}", "ok", t0)
    return {"items": out, "count": len(out), "max_attempts": max_attempts}


@router.get("/understanding/{asset_id}/packet")
def get_packet(
    asset_id: int,
    request: Request,
    max_chars: int | None = Query(default=None, description="转录字符上限"),
    db: Session = Depends(get_db),
    key=Depends(ReadDep),
):
    """取料包（不认领、不建租约）。签名视频链接 15 分钟有效。"""
    t0 = time.time()
    _live_asset_or_404(db, asset_id)
    try:
        packet = packet_svc.build_packet(
            db,
            asset_id,
            max_chars=max_chars or packet_svc.DEFAULT_MAX_CHARS,
            key_id=_key_id(key),
        )
    except packet_svc.UnderstandPacketError as exc:
        _log(db, _key_id(key), "agent.get_understanding_packet", f"asset={asset_id}", "error", t0)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _log(db, _key_id(key), "agent.get_understanding_packet", f"asset={asset_id}", "ok", t0)
    return packet


@router.post("/understanding/{asset_id}/media", response_model=MediaOut)
def issue_media(
    asset_id: int,
    request: Request,
    db: Session = Depends(get_db),
    key=Depends(ReadDep),
):
    """重新签发视频下载地址（料包里的链接过期时用，不必重取整份料包）。"""
    t0 = time.time()
    asset = _live_asset_or_404(db, asset_id)
    path = storage.resolve_asset_file(db, asset)
    if not path:
        _log(db, _key_id(key), "agent.issue_understanding_media", f"asset={asset_id}", "error", t0)
        raise HTTPException(status_code=409, detail="该素材没有可下载的视频文件")
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    signed = sign_media_url(asset_id, key_id=_key_id(key))
    _log(db, _key_id(key), "agent.issue_understanding_media", f"asset={asset_id}", "ok", t0)
    return {
        "asset_id": asset_id,
        "download_path": signed["path"],
        "expires_at": signed["expires_at"],
        "expires_in": signed["expires_in"],
        "size_bytes": size,
        "note": "拼上你的 base_url 后下载；链接只认签名，不带 Authorization 头。",
    }


# ============================================================
# 签名下载通道（无鉴权，只认签名）
# ============================================================


@router.get("/media/{asset_id}")
def download_media(
    asset_id: int,
    request: Request,
    exp: int = Query(default=0, description="过期时刻（unix 秒）"),
    sig: str = Query(default="", description="HMAC 签名"),
    key: int = Query(default=0, description="签发链接的 ApiKey id，0 表示管理员通道"),
    db: Session = Depends(get_db),
):
    """按签名下载视频。**不校验会话/Cookie**——agent 的下载器带不了自定义头。

    这是全仓唯一一条**故意公开**的业务路由，因此列在
    ``tests/test_route_security.py`` 的白名单里并写明理由：凭证是签名本身。
    签名绑死 ``asset_id`` + ``key_id`` + 过期时刻，改任一项都 403，且 15 分钟后失效。

    三个查询参数声明成带默认值的可选参数，是为了让「没带签名」也走同一条 403，
    而不是被 FastAPI 当成参数校验错误返回 422。差别不只是状态码：声明成必填时，
    这条路的安全性来自**参数校验的副产品**——哪天有人把参数改宽松，它就悄悄变成
    公开下载整库素材的接口，而代码上看不出任何变化。
    """
    if not verify_media_signature(asset_id, key_id=key or None, expires_at=exp, signature=sig):
        # 不区分「过期」与「签名错」：区分等于告诉对方「改哪里能骗过校验」。
        raise HTTPException(status_code=403, detail="链接无效或已过期，请重新获取料包")
    asset = _live_asset_or_404(db, asset_id)
    path = storage.resolve_asset_file(db, asset)
    if not path:
        raise HTTPException(status_code=404, detail="该素材没有可下载的视频文件")
    filename = asset.video_file or f"{asset_id}.mp4"
    # 大文件下载可能持续数分钟：先释放查询事务再开始发送文件。
    db.close()
    return FileResponse(path, filename=filename)


# ============================================================
# 认领 / 回传 / 放弃（understand scope）
# ============================================================


@router.post("/understanding/{asset_id}/claim")
def claim(
    asset_id: int,
    request: Request,
    agent_name: str = Query(default="", description="执行方名字，用于留痕与 UI 展示"),
    max_chars: int | None = Query(default=None),
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """认领：返回租约 + 完整料包（一次拿全，避免二次往返丢上下文）。"""
    t0 = time.time()
    _live_asset_or_404(db, asset_id)
    name = (agent_name or getattr(key, "name", "") or "admin").strip() or "unknown"
    try:
        row, _ok = claim_svc.claim_understanding(db, asset_id, agent_name=name)
    except claim_lease.ClaimConflict as exc:
        # ClaimExhausted 是 ClaimConflict 的子类：两者对外的正确处理相同（409 + 原因）。
        _log(db, _key_id(key), "agent.claim_understanding", f"asset={asset_id}", "denied", t0)
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    try:
        packet = packet_svc.build_packet(
            db, asset_id, max_chars=max_chars or packet_svc.DEFAULT_MAX_CHARS, key_id=_key_id(key)
        )
    except packet_svc.UnderstandPacketError as exc:
        # 认领了却给不出料包：立刻释放，别让一条拿不到材料的租约占着素材。
        claim_svc.release_claim(db, asset_id, row.lease_token, reason=f"料包不可用：{exc}")
        _log(db, _key_id(key), "agent.claim_understanding", f"asset={asset_id}", "error", t0)
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    _log(db, _key_id(key), "agent.claim_understanding", f"asset={asset_id} agent={name}", "ok", t0)
    return {
        "asset_id": asset_id,
        "agent_name": row.agent_name,
        "lease_token": row.lease_token,
        "lease_until": row.lease_until.isoformat(),
        "attempts": row.attempts,
        "contract_version": contract.UNDERSTAND_CONTRACT_VERSION,
        "packet": packet,
    }


def _apply_reported_category(db: Session, asset_id: int, reported: str) -> str:
    """把外部的改判写进内容行，返回实际生效的类型（空串=未改判）。

    不改的话库里记的类型与理解结果对不上：报告按「萌宠」作答，设置页却按「知识」
    展示维度名，用户看到一堆对不上的字段。
    """
    reported = (reported or "").strip()
    if not reported or reported not in get_taxonomy(db):
        return ""  # 未知枚举不采纳，也不报错：理解结果本身仍然有效
    asset = db.get(MediaAsset, asset_id)
    content = db.get(ContentItem, asset.content_id) if asset is not None else None
    if content is None:
        return ""
    content.auto_category = reported
    return reported


@router.post("/understanding/{asset_id}/report")
def submit_report(
    asset_id: int,
    body: ReportIn,
    request: Request,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """回传理解结果：必须带认领时拿到的 ``lease_token``。"""
    t0 = time.time()
    _live_asset_or_404(db, asset_id)
    rejected: list[str] = []
    reported = (body.reported_category or "").strip()
    if reported and reported not in get_taxonomy(db):
        reported = ""
    try:
        row = claim_svc.report_understanding(
            db,
            asset_id,
            body.lease_token,
            body.result,
            agent_name=body.model or getattr(key, "name", "") or "",
            reported_category=reported,
            confidence=body.confidence,
            usage=body.usage,
            model=body.model,
            rejected=rejected,
        )
    except claim_lease.ClaimConflict as exc:
        _log(db, _key_id(key), "agent.submit_understanding_report", f"asset={asset_id}", "denied", t0)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        _log(db, _key_id(key), "agent.submit_understanding_report", f"asset={asset_id}", "error", t0)
        # 逐条原因：外部只有这一份反馈可以自纠。
        raise HTTPException(
            status_code=422,
            detail={"message": "结果未通过契约校验", "errors": [str(exc), *rejected]},
        ) from exc

    category = _apply_reported_category(db, asset_id, reported)
    if category:
        db.commit()
    elif row.category and row.category != "other":
        category = row.category

    _log(db, _key_id(key), "agent.submit_understanding_report", f"asset={asset_id}", "ok", t0)
    return {
        "asset_id": asset_id,
        "status": row.status,
        "produced_by": row.produced_by,
        "contract_version": row.contract_version,
        "dimensions": len(row.dimensions or {}),
        "timeline": len(row.timeline or []),
        "category": category,
        # 部分条目被丢弃不算失败：结果已入库，但外部要知道哪几条没被采纳。
        "dropped_entries": rejected,
    }


@router.post("/understanding/{asset_id}/release")
def release(
    asset_id: int,
    body: ReleaseIn,
    request: Request,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """主动放弃认领：素材回到待外部队列，已用次数保留。"""
    t0 = time.time()
    _live_asset_or_404(db, asset_id)
    try:
        claim_svc.release_claim(db, asset_id, body.lease_token, reason=body.reason)
    except claim_lease.ClaimConflict as exc:
        _log(db, _key_id(key), "agent.release_understanding", f"asset={asset_id}", "denied", t0)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _log(db, _key_id(key), "agent.release_understanding", f"asset={asset_id}", "ok", t0)
    return {"asset_id": asset_id, "released": True}


# ============================================================
# 契约（read）：MCP resource 直接转发，不在客户端复制字段表
# ============================================================


@router.get("/understanding/contract", response_class=PlainTextResponse)
def get_contract(
    request: Request,
    key=Depends(ReadDep),
):
    """渲染好的理解输出契约（文本）。MCP ``understand://contract`` 直接转发它。"""
    return contract.render_agent_schema()
