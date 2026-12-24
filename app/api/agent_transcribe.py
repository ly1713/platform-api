"""转录外移 API（``/api/agent/transcribe/*``）：外部 GPU agent 认领、心跳、回传、释放。

与 ``agent_understanding`` / ``agent_breakdown`` 同构（同一套 scope 分层、同一种错误
语义、同样的调用留痕），差别在任务粒度：

- 理解/拆解按素材认领；转录直接复用平台的 ``job_queue``（``transcribe`` 类型），
  这样步骤状态、重试额度、素材状态投影、流水线收尾都只有一套规则
  （见 :mod:`app.services.external_transcribe` 与 :mod:`app.services.transcribe_service`）。
- 认领、心跳、回传都要带认领时拿到的 ``lease_token``；token 或租约过期一律 409。
- 认领回包里给了签名下载地址（``media.download_path``）；同机挂载映射的 agent 可以在
  认领时带 ``include_path=true`` 拿服务端绝对路径直接读盘，省掉一次下载。
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.authz import Action, require
from app.db import get_db
from app.models import ApiCallLog, ApiKey
from app.services import external_transcribe as ext_svc

router = APIRouter(prefix="/api/agent", tags=["agent"])

# 看队列只需 read；认领/心跳/回传/释放/补录要 operate（见 app.core.authz）。
ReadDep = require(Action.AGENT_READ)
WriteDep = require(Action.AGENT_TRANSCRIBE)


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


def _agent_name(key, explicit: str = "") -> str:
    return (explicit or getattr(key, "name", "") or "admin").strip() or "unknown"


class ClaimIn(BaseModel):
    agent_name: str = ""
    lease_seconds: int = ext_svc.DEFAULT_LEASE_SECONDS
    include_path: bool = False


class HeartbeatIn(BaseModel):
    lease_token: str
    lease_seconds: int | None = None


class ReportIn(BaseModel):
    """回传体。

    ``result`` 声明成 ``Any`` 而不是 ``dict``：与理解回传同一判断——契约层自己给出
    「result 必须是 JSON 对象」这类可自纠的原因，不走 pydantic 的通用 422 信封。
    """

    lease_token: str
    result: Any
    model: str = ""
    agent_name: str = ""
    usage: dict = {}


class FailIn(BaseModel):
    lease_token: str
    error: str = ""
    retryable: bool = True
    code: str = ""


class ReleaseIn(BaseModel):
    lease_token: str
    reason: str = ""


class EnqueueIn(BaseModel):
    limit: int = 200


def _conflict(exc: ext_svc.TranscribeClaimError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


# ============================================================
# 队列概况（read）
# ============================================================


@router.get("/transcribe/status")
def transcribe_status(
    db: Session = Depends(get_db),
    key=Depends(ReadDep),
):
    """看当前转录执行模式与队列水位。"""
    t0 = time.time()
    summary = ext_svc.status_summary(db)
    _log(db, _key_id(key), "agent.transcribe_status", f"executor={summary['executor']}", "ok", t0)
    return summary


# ============================================================
# 认领 / 心跳 / 回传 / 失败 / 释放（operate scope）
# ============================================================


@router.post("/transcribe/claim")
def claim(
    body: ClaimIn,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """认领下一条待转录任务；队列空返回 ``{"job": null}``。"""
    t0 = time.time()
    name = _agent_name(key, body.agent_name)
    try:
        job = ext_svc.claim_next(
            db,
            agent_name=name,
            lease_seconds=body.lease_seconds,
            include_path=body.include_path,
            key_id=_key_id(key),
        )
    except ext_svc.TranscribeClaimError as exc:
        _log(db, _key_id(key), "agent.claim_transcribe", f"agent={name}", "denied", t0)
        raise _conflict(exc) from exc
    if job is None:
        _log(db, _key_id(key), "agent.claim_transcribe", f"agent={name} empty", "ok", t0)
        return {"job": None}
    _log(
        db,
        _key_id(key),
        "agent.claim_transcribe",
        f"job={job['job_id']} asset={job['asset_id']} agent={name}",
        "ok",
        t0,
    )
    return {"job": job}


@router.post("/transcribe/{job_id}/heartbeat")
def heartbeat(
    job_id: int,
    body: HeartbeatIn,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """续租：长视频转录期间定期调用。"""
    t0 = time.time()
    try:
        result = ext_svc.heartbeat_job(
            db, job_id, body.lease_token, lease_seconds=body.lease_seconds
        )
    except ext_svc.TranscribeClaimError as exc:
        _log(db, _key_id(key), "agent.transcribe_heartbeat", f"job={job_id}", "denied", t0)
        raise _conflict(exc) from exc
    _log(db, _key_id(key), "agent.transcribe_heartbeat", f"job={job_id}", "ok", t0)
    return result


@router.post("/transcribe/{job_id}/report")
def report(
    job_id: int,
    body: ReportIn,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """回传转录结果：落 Transcript、投影素材状态、结算任务。"""
    t0 = time.time()
    try:
        result = ext_svc.report_job(
            db,
            job_id,
            token=body.lease_token,
            result=body.result,
            agent_name=_agent_name(key, body.agent_name),
            model=body.model,
            usage=body.usage,
        )
    except ext_svc.TranscribeClaimError as exc:
        _log(db, _key_id(key), "agent.report_transcribe", f"job={job_id}", "denied", t0)
        raise _conflict(exc) from exc
    except ext_svc.TranscribeContractError as exc:
        _log(db, _key_id(key), "agent.report_transcribe", f"job={job_id}", "error", t0)
        # 逐条原因：外部只有这一份反馈可以自纠；租约保留，可修正后重传。
        return JSONResponse(
            status_code=422,
            content={"detail": {"message": "结果未通过契约校验", "errors": exc.errors}},
        )
    _log(
        db,
        _key_id(key),
        "agent.report_transcribe",
        f"job={job_id} asset={result['asset_id']} status={result['status']}",
        "ok",
        t0,
    )
    return result


@router.post("/transcribe/{job_id}/fail")
def fail(
    job_id: int,
    body: FailIn,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """报告转录失败。``retryable=false`` 时直接落素材 error，不再重试。"""
    t0 = time.time()
    try:
        result = ext_svc.fail_job(
            db,
            job_id,
            token=body.lease_token,
            error=body.error,
            retryable=body.retryable,
            code=body.code,
        )
    except ext_svc.TranscribeClaimError as exc:
        _log(db, _key_id(key), "agent.fail_transcribe", f"job={job_id}", "denied", t0)
        raise _conflict(exc) from exc
    _log(
        db,
        _key_id(key),
        "agent.fail_transcribe",
        f"job={job_id} retryable={body.retryable}",
        "ok",
        t0,
    )
    return result


@router.post("/transcribe/{job_id}/release")
def release(
    job_id: int,
    body: ReleaseIn,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """主动释放认领（比如 GPU 要让位给高优先级服务）：任务回到队列并退还本次尝试。"""
    t0 = time.time()
    try:
        result = ext_svc.release_job(db, job_id, token=body.lease_token, reason=body.reason)
    except ext_svc.TranscribeClaimError as exc:
        _log(db, _key_id(key), "agent.release_transcribe", f"job={job_id}", "denied", t0)
        raise _conflict(exc) from exc
    _log(db, _key_id(key), "agent.release_transcribe", f"job={job_id}", "ok", t0)
    return result


# ============================================================
# 存量补录（operate scope）
# ============================================================


@router.post("/transcribe/enqueue-pending")
def enqueue_pending(
    body: EnqueueIn,
    db: Session = Depends(get_db),
    key=Depends(WriteDep),
):
    """把 ``transcribe_status=pending`` 且已下载的素材补入 ``job_queue``。

    幂等：已有排队/运行中转录步骤的素材会被跳过；返回的 ``remaining`` 为 0 即补完。
    """
    t0 = time.time()
    result = ext_svc.enqueue_pending(db, limit=body.limit)
    _log(
        db,
        _key_id(key),
        "agent.enqueue_pending_transcribe",
        f"limit={body.limit} enqueued={result['enqueued']} remaining={result['remaining']}",
        "ok",
        t0,
    )
    return result
