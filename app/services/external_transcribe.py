"""转录外移通道：外部 GPU agent 认领 ``transcribe`` 任务、心跳、回传、释放。

背景：NAS 的 CPU 转录负载太高，转录改由本机（带 GPU）的 agent 执行
（``PLATFORM_TRANSCRIBE_EXECUTOR=external`` 时 worker 不再领取 transcribe 任务）。
外移的只是「跑模型」这一步；素材是否可转、结果如何落库、失败/无人声/非视频
如何投影，全部复用 :mod:`app.services.transcribe_service`，与内部 handler 同一套规则。

租约放在 ``job_queue.payload["_claim"]``（不新增表、不动迁移）：

- ``queue.claim(..., payload_patch=...)`` 在置 running 的同一事务里写入
  ``{agent, token, lease_until}``；
- 心跳刷新 ``heartbeat_at`` 与 ``lease_until``；
- ``finalize_job`` 是唯一收尾出口（成功/失败/释放/超时回收都走它，且会清掉
  ``_claim``）；worker 的 ``reset_stale_running`` 会跳过租约仍有效的外部任务，
  worker 重启不会抢走 agent 正在转的视频；
- 租约过期的 running 任务由 :func:`reclaim_expired_claims` 按 STALE 结算
  （与 worker 崩溃回收同语义：退还/消耗重试额度按既有规则走）。
"""

from __future__ import annotations

import logging
import math
import os
import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import queue, transcribe_settings
from app.core.events import publish as _publish_event
from app.core.media_signature import sign_media_url
from app.domain.jobs import JobFinalOutcome
from app.domain.transcription import (
    NO_SPEECH_STATUS,
    SKIP_REASON_NO_SPEECH,
    TRANSCRIBE_SKIP_REASONS,
)
from app.domain.workflow import ACTIVE_RUN_STATES, StepState
from app.models import (
    ContentItem,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
)
from app.services import asset_service
from app.services import transcribe_service as transcribe_svc

logger = logging.getLogger("platform.external_transcribe")

TRANSCRIBE_JOB_TYPE = "transcribe"

#: 外部认领默认租约长度（秒）与允许区间。长视频靠心跳续租，不靠把租约拉得很长。
DEFAULT_LEASE_SECONDS = 300
MIN_LEASE_SECONDS = 30
MAX_LEASE_SECONDS = 1800

#: 单次 claim 最多连续跳过多少个「确定性不可转」的任务（避免一个坏队列卡死）。
_MAX_CLAIM_ITERATIONS = 25

#: 回传结果的大小上限：防止坏客户端/超大 segment 撑爆数据库与内存。
MAX_RESULT_SEGMENTS = 200_000
MAX_RESULT_CHARS = 5_000_000
MAX_CONTRACT_ERRORS = 20


class TranscribeClaimError(Exception):
    """租约/时机冲突（HTTP 层映射为 404 或 409）。"""

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class TranscribeContractError(Exception):
    """回传结果不符合契约（HTTP 422，逐条给出可自纠的原因）。"""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("结果未通过契约校验")
        self.errors = list(errors)


def _utcnow() -> datetime:
    return datetime.utcnow()


def executor_mode(db: Session | None = None) -> str:
    """当前生效的转录执行方式。

    传 ``db`` 时优先读设置页写入的 ``system_setting``，缺失才回退部署环境变量；
    不传 ``db`` 时只按环境变量判定（供无数据库上下文的调用与已有单测使用）。
    """
    return transcribe_settings.get_executor(db)[0]


def is_external_executor(db: Session | None = None) -> bool:
    return executor_mode(db) == "external"


def _claim_meta(job: JobQueue) -> dict | None:
    claim = (job.payload or {}).get(queue.EXTERNAL_CLAIM_KEY)
    return claim if isinstance(claim, dict) else None


def _lease_seconds(value: int | None) -> int:
    try:
        parsed = int(value) if value is not None else DEFAULT_LEASE_SECONDS
    except (TypeError, ValueError):
        parsed = DEFAULT_LEASE_SECONDS
    return max(MIN_LEASE_SECONDS, min(MAX_LEASE_SECONDS, parsed))


def _require_live_claim(db: Session, job_id: int, token: str) -> tuple[JobQueue, dict]:
    """校验任务确实由该 token 的外部租约持有且未过期。"""
    job = db.get(JobQueue, job_id)
    if job is None or job.job_type != TRANSCRIBE_JOB_TYPE:
        raise TranscribeClaimError("转录任务不存在", status_code=404)
    claim = _claim_meta(job)
    if job.status != "running" or claim is None:
        raise TranscribeClaimError("任务当前未被外部 agent 持有")
    expected = str(claim.get("token") or "")
    if not expected or not token or not secrets.compare_digest(expected, str(token)):
        raise TranscribeClaimError("租约令牌不匹配")
    until = queue.external_claim_lease_until(job)
    if until is None or until <= _utcnow():
        raise TranscribeClaimError("租约已过期，请重新认领")
    return job, claim


def reclaim_expired_claims(db: Session) -> int:
    """回收租约已过期的外部认领任务（按 STALE 结算）。返回处理条数。"""
    rows = list(
        db.scalars(
            select(JobQueue).where(
                JobQueue.job_type == TRANSCRIBE_JOB_TYPE,
                JobQueue.status == "running",
            )
        ).all()
    )
    now = _utcnow()
    expired: list[JobQueue] = []
    for job in rows:
        if _claim_meta(job) is None:
            continue  # 内部 worker 任务：由 worker 心跳与自身回收机制负责
        until = queue.external_claim_lease_until(job)
        if until is None or until <= now:
            expired.append(job)
    for job in expired:
        queue.finalize_job(
            db, job, JobFinalOutcome.STALE, error="外部转录租约过期", commit=False
        )
    if expired:
        db.commit()
        logger.info("回收过期外部转录租约 %s 个", len(expired))
    return len(expired)


def _prepare_claimed_job(
    db: Session,
    job: JobQueue,
    claim_meta: dict,
    lease_seconds: int,
    *,
    include_path: bool,
    key_id: int | None,
) -> dict | None:
    """认领后服务端预检素材并构造认领响应。

    素材已删除 / 非视频 / 确定性不可转时按内部 handler 同语义直接结算本任务并返回
    None，由调用方继续领取下一条（外部 agent 永远只拿到真正能转的素材）。
    """
    try:
        asset_id = int((job.payload or {}).get("asset_id"))
    except (TypeError, ValueError):
        queue.finalize_job(
            db, job, JobFinalOutcome.FAILED, error="转录任务缺少 asset_id", retry=False
        )
        return None
    asset = db.get(MediaAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        queue.finalize_job(db, job, JobFinalOutcome.SUCCEEDED)
        return None
    if not transcribe_svc.is_video_content(db, asset):
        skip_reason = transcribe_svc.settle_non_video(db, asset)
        queue.finalize_job(db, job, JobFinalOutcome.SUCCEEDED, skip_reason=skip_reason)
        return None
    try:
        target = transcribe_svc.resolve_transcribe_media(db, asset)
    except transcribe_svc.TranscribeAssetError as exc:
        transcribe_svc.mark_failed(db, asset, exc.message, code=exc.code, commit=False)
        queue.finalize_job(
            db, job, JobFinalOutcome.FAILED, error=exc.message, retry=False
        )
        return None

    transcribe_svc.mark_transcribing(db, asset)
    content = db.get(ContentItem, asset.content_id) if asset.content_id else None
    try:
        size_bytes = os.path.getsize(target.path)
    except OSError:
        size_bytes = 0
    signed = sign_media_url(asset_id, key_id=key_id)
    payload = dict(job.payload or {})
    return {
        "job_id": job.id,
        "job_type": job.job_type,
        "asset_id": asset_id,
        "lease_token": claim_meta["token"],
        "lease_until": claim_meta["lease_until"],
        "lease_seconds": lease_seconds,
        "heartbeat_interval_seconds": max(10, min(30, lease_seconds // 4)),
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "options": dict(payload.get("options") or {}),
        "media": {
            "file_name": target.file_name,
            "size_bytes": size_bytes,
            # 绝对路径默认不外发；同机挂载映射的 agent 认领时显式带 include_path=true。
            "path": target.path if include_path else "",
            "download_path": signed["path"],
            "download_expires_at": signed["expires_at"],
            "download_expires_in": signed["expires_in"],
        },
        "asset": {
            "title": (content.title if content else "") or "",
            "platform": (content.platform if content else "") or "",
            "duration_sec": content.duration_sec if content else None,
            "content_type": (content.content_type if content else "video") or "video",
        },
    }


def claim_next(
    db: Session,
    *,
    agent_name: str,
    lease_seconds: int | None = None,
    include_path: bool = False,
    key_id: int | None = None,
) -> dict | None:
    """认领下一条待转录任务；队列空返回 None。"""
    if not is_external_executor(db):
        raise TranscribeClaimError(
            "当前转录执行方式不是「外部 GPU Agent」（可在系统设置切换，或检查 PLATFORM_TRANSCRIBE_EXECUTOR）"
        )
    lease = _lease_seconds(lease_seconds)
    reclaim_expired_claims(db)
    for _ in range(_MAX_CLAIM_ITERATIONS):
        token = secrets.token_urlsafe(24)
        lease_until = _utcnow() + timedelta(seconds=lease)
        claim_meta = {
            "agent": agent_name,
            "token": token,
            "lease_until": lease_until.isoformat(),
        }
        job = queue.claim(
            db,
            [TRANSCRIBE_JOB_TYPE],
            payload_patch={queue.EXTERNAL_CLAIM_KEY: claim_meta},
        )
        if job is None:
            return None
        prepared = _prepare_claimed_job(
            db,
            job,
            claim_meta,
            lease,
            include_path=include_path,
            key_id=key_id,
        )
        if prepared is not None:
            return prepared
    return None


def heartbeat_job(
    db: Session, job_id: int, token: str, lease_seconds: int | None = None
) -> dict:
    """续租：刷新心跳与租约到期时间。"""
    job, claim = _require_live_claim(db, job_id, token)
    lease = _lease_seconds(lease_seconds)
    now = _utcnow()
    until = now + timedelta(seconds=lease)
    updated = {**claim, "lease_until": until.isoformat()}
    job.payload = {**(job.payload or {}), queue.EXTERNAL_CLAIM_KEY: updated}
    job.heartbeat_at = now
    job.updated_at = now
    db.commit()
    return {
        "job_id": job.id,
        "asset_id": (job.payload or {}).get("asset_id"),
        "lease_until": until.isoformat(),
        "heartbeat_at": now.isoformat(),
        "status": job.status,
    }


def validate_result_payload(result: Any) -> dict:
    """校验并规范化回传的转录结果；不合法抛 :class:`TranscribeContractError`。"""
    if not isinstance(result, dict):
        raise TranscribeContractError(["result 必须是 JSON 对象"])

    errors: list[str] = []

    language = result.get("language", "")
    if language is None:
        language = ""
    if not isinstance(language, str):
        errors.append("language 必须是字符串")
        language = ""
    else:
        language = language.strip()[:32]

    model = result.get("model", "")
    if model is None:
        model = ""
    if not isinstance(model, str):
        errors.append("model 必须是字符串")
        model = ""
    else:
        model = model.strip()[:128]

    full_text = result.get("full_text", "")
    if full_text is None:
        full_text = ""
    if not isinstance(full_text, str):
        errors.append("full_text 必须是字符串")
        full_text = ""
    elif len(full_text) > MAX_RESULT_CHARS:
        errors.append(f"full_text 过长（超过 {MAX_RESULT_CHARS} 字符）")
        full_text = ""

    raw_segments = result.get("segments", [])
    if raw_segments is None:
        raw_segments = []
    if not isinstance(raw_segments, list):
        errors.append("segments 必须是数组")
        raw_segments = []
    elif len(raw_segments) > MAX_RESULT_SEGMENTS:
        errors.append(f"segments 条数超过上限 {MAX_RESULT_SEGMENTS}")
        raw_segments = []

    segments: list[dict] = []
    for idx, item in enumerate(raw_segments):
        if len(errors) >= MAX_CONTRACT_ERRORS:
            break
        if not isinstance(item, dict):
            errors.append(f"segments[{idx}] 必须是对象")
            continue
        start = item.get("start")
        end = item.get("end")
        text = item.get("text")
        if (
            isinstance(start, bool)
            or not isinstance(start, (int, float))
            or not math.isfinite(start)
            or start < 0
        ):
            errors.append(f"segments[{idx}].start 必须是非负数字")
            continue
        if (
            isinstance(end, bool)
            or not isinstance(end, (int, float))
            or not math.isfinite(end)
            or end < start
        ):
            errors.append(f"segments[{idx}].end 必须是不小于 start 的数字")
            continue
        if not isinstance(text, str):
            errors.append(f"segments[{idx}].text 必须是字符串")
            continue
        segments.append(
            {
                "start": round(float(start), 2),
                "end": round(float(end), 2),
                "text": text.strip(),
            }
        )

    if errors:
        raise TranscribeContractError(errors[:MAX_CONTRACT_ERRORS])

    no_speech = result.get("no_speech")
    if no_speech is None:
        no_speech = not full_text.strip()
    no_speech = bool(no_speech)
    reason = result.get("no_speech_reason") or ""
    if not isinstance(reason, str):
        reason = ""
    reason = reason.strip()[:64]
    if no_speech and reason not in TRANSCRIBE_SKIP_REASONS:
        # 跳过原因只认领域枚举：自造值会让步骤/素材投影对不上（no_speech 被写成 done）。
        reason = SKIP_REASON_NO_SPEECH
    if not no_speech:
        reason = ""
    return transcribe_svc.normalize_result(
        {
            "language": language,
            "model": model,
            "segments": segments,
            "full_text": full_text,
            "no_speech": no_speech,
            "no_speech_reason": reason,
        }
    )


def report_job(
    db: Session,
    job_id: int,
    *,
    token: str,
    result: Any,
    agent_name: str = "",
    model: str = "",
    usage: dict | None = None,
) -> dict:
    """回传转录结果并结算任务（SUCCEEDED）。"""
    job, _claim = _require_live_claim(db, job_id, token)
    normalized = validate_result_payload(result)
    try:
        asset_id = int((job.payload or {}).get("asset_id"))
    except (TypeError, ValueError):
        asset_id = 0
    asset = db.get(MediaAsset, asset_id) if asset_id else None
    skip_reason = ""
    if asset is not None and asset.deleted_at is None:
        if not transcribe_svc.is_video_content(db, asset):
            skip_reason = transcribe_svc.settle_non_video(db, asset)
        else:
            skip_reason = transcribe_svc.apply_result(db, asset_id, normalized)
    queue.finalize_job(db, job, JobFinalOutcome.SUCCEEDED, skip_reason=skip_reason)
    asset_status = ""
    if asset is not None:
        db.refresh(asset)
        asset_status = asset.transcribe_status or ""
    db.refresh(job)
    return {
        "job_id": job.id,
        "asset_id": asset_id,
        "job_status": job.status,
        "status": asset_status
        or (NO_SPEECH_STATUS if normalized["no_speech"] else "done"),
        "skip_reason": skip_reason,
        "segments": len(normalized["segments"]),
        "chars": len(normalized["full_text"]),
    }


def fail_job(
    db: Session,
    job_id: int,
    *,
    token: str,
    error: str,
    retryable: bool = True,
    code: str = "",
    retry_delay_seconds: int = 60,
) -> dict:
    """报告转录失败。``retryable=False`` 与内部确定性失败同语义（素材投影 error）。"""
    job, _claim = _require_live_claim(db, job_id, token)
    message = (error or "外部转录失败").strip()[:2000]
    try:
        asset_id = int((job.payload or {}).get("asset_id"))
    except (TypeError, ValueError):
        asset_id = 0
    if not retryable:
        asset = db.get(MediaAsset, asset_id) if asset_id else None
        if asset is not None and asset.deleted_at is None:
            transcribe_svc.mark_failed(db, asset, message, code=code, commit=False)
        queue.finalize_job(
            db, job, JobFinalOutcome.FAILED, error=message, retry=False
        )
    else:
        queue.finalize_job(
            db,
            job,
            JobFinalOutcome.FAILED,
            error=message,
            retry=True,
            retry_delay_seconds=retry_delay_seconds,
        )
    db.refresh(job)
    return {
        "job_id": job.id,
        "asset_id": asset_id,
        "job_status": job.status,
        "retryable": bool(retryable),
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
    }


def release_job(db: Session, job_id: int, *, token: str, reason: str = "") -> dict:
    """主动释放认领（GPU 让位等）：任务放回队列并退还本次尝试额度。"""
    job, _claim = _require_live_claim(db, job_id, token)
    try:
        asset_id = int((job.payload or {}).get("asset_id"))
    except (TypeError, ValueError):
        asset_id = 0
    asset = db.get(MediaAsset, asset_id) if asset_id else None
    if (
        asset is not None
        and asset.deleted_at is None
        and asset.transcribe_status == "transcribing"
    ):
        asset_service.mark_pending(db, asset, stage="transcribe", commit=False)
        _publish_event(
            "asset_status", {"asset_id": asset_id, "transcribe": "pending"}, db=db
        )
    queue.finalize_job(db, job, JobFinalOutcome.REQUEUE)
    db.refresh(job)
    return {
        "job_id": job.id,
        "asset_id": asset_id,
        "released": True,
        "job_status": job.status,
        "reason": (reason or "")[:200],
    }


def _pending_ready_filters() -> list:
    """待补录素材的筛选条件（已下载、视频、待转录、且没有在途转录步骤）。"""
    active_transcribe_run = (
        select(PipelineRun.id)
        .join(PipelineStep, PipelineStep.run_id == PipelineRun.id)
        .where(
            PipelineRun.asset_id == MediaAsset.id,
            PipelineRun.status.in_(tuple(ACTIVE_RUN_STATES)),
            PipelineStep.step == TRANSCRIBE_JOB_TYPE,
            PipelineStep.status.in_(
                (StepState.QUEUED.value, StepState.RUNNING.value)
            ),
        )
        .exists()
    )
    video_content = func.lower(
        func.trim(func.coalesce(ContentItem.content_type, "video"))
    ).in_(("", "video"))
    return [
        MediaAsset.deleted_at.is_(None),
        MediaAsset.transcribe_status == "pending",
        MediaAsset.download_status == "done",
        video_content,
        ~active_transcribe_run,
    ]


def enqueue_pending(db: Session, *, limit: int = 200) -> dict:
    """把 ``transcribe_status=pending`` 且已下载完成、尚无排队转录步骤的素材补入队。

    存量积压（例如历史上只标了 pending 从未入队）靠它一次性接管。可重复调用：
    已入队的素材有 queued/running 的 transcribe 步骤，会被排除，不会重复投递。
    """
    limit = max(1, min(2000, int(limit or 200)))
    base_filters = _pending_ready_filters()
    candidate_ids = list(
        db.scalars(
            select(MediaAsset.id)
            .join(ContentItem, ContentItem.id == MediaAsset.content_id)
            .where(*base_filters)
            .order_by(MediaAsset.id.asc())
            .limit(limit)
        ).all()
    )

    from app.services.workflow_engine import WorkflowInputError, register_workflow

    enqueued = 0
    skipped = 0
    skipped_reasons: dict[str, int] = {}
    for asset_id in candidate_ids:
        asset = db.get(MediaAsset, asset_id)
        try:
            reg = register_workflow(
                db, asset_id, [TRANSCRIBE_JOB_TYPE], force=[TRANSCRIBE_JOB_TYPE], commit=False
            )
            if reg.queued_jobs and asset is not None:
                asset_service.mark_pending(db, asset, stage="transcribe", commit=False)
                db.commit()
                enqueued += 1
            else:
                db.commit()
                skipped += 1
                skipped_reasons["no_job_queued"] = (
                    skipped_reasons.get("no_job_queued", 0) + 1
                )
        except WorkflowInputError as exc:
            db.rollback()
            skipped += 1
            key = str(exc)[:80]
            skipped_reasons[key] = skipped_reasons.get(key, 0) + 1
        except Exception as exc:  # noqa: BLE001 单条异常不得拖垮整批补录
            db.rollback()
            skipped += 1
            key = f"{type(exc).__name__}: {exc}"[:80]
            skipped_reasons[key] = skipped_reasons.get(key, 0) + 1
            logger.exception("补录素材 #%s 转录任务失败，已跳过", asset_id)

    remaining = db.scalar(
        select(func.count())
        .select_from(MediaAsset)
        .join(ContentItem, ContentItem.id == MediaAsset.content_id)
        .where(*base_filters)
    )
    return {
        "scanned": len(candidate_ids),
        "enqueued": enqueued,
        "skipped": skipped,
        "remaining": int(remaining or 0),
        "skipped_reasons": skipped_reasons,
    }


def status_summary(db: Session) -> dict:
    """给 agent / 运维看的队列概况。"""
    queued_jobs = (
        db.scalar(
            select(func.count())
            .select_from(JobQueue)
            .where(
                JobQueue.job_type == TRANSCRIBE_JOB_TYPE,
                JobQueue.status == "queued",
            )
        )
        or 0
    )
    running = list(
        db.scalars(
            select(JobQueue).where(
                JobQueue.job_type == TRANSCRIBE_JOB_TYPE,
                JobQueue.status == "running",
            )
        ).all()
    )
    running_external = sum(1 for job in running if _claim_meta(job) is not None)
    pending_assets = (
        db.scalar(
            select(func.count())
            .select_from(MediaAsset)
            .where(
                MediaAsset.deleted_at.is_(None),
                MediaAsset.transcribe_status == "pending",
            )
        )
        or 0
    )
    pending_ready_assets = (
        db.scalar(
            select(func.count())
            .select_from(MediaAsset)
            .join(ContentItem, ContentItem.id == MediaAsset.content_id)
            .where(*_pending_ready_filters())
        )
        or 0
    )
    transcribing_assets = (
        db.scalar(
            select(func.count())
            .select_from(MediaAsset)
            .where(
                MediaAsset.deleted_at.is_(None),
                MediaAsset.transcribe_status == "transcribing",
            )
        )
        or 0
    )
    executor, source = transcribe_settings.get_executor(db)
    return {
        "executor": executor,
        "executor_source": source,
        "env_default": transcribe_settings.env_executor(),
        "external_enabled": executor == "external",
        "queued_jobs": int(queued_jobs),
        "running_jobs": len(running),
        "running_external": running_external,
        "running_internal": len(running) - running_external,
        "pending_assets": int(pending_assets),
        "pending_ready_assets": int(pending_ready_assets),
        "transcribing_assets": int(transcribing_assets),
        "lease_default_seconds": DEFAULT_LEASE_SECONDS,
    }
