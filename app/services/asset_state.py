"""素材状态对账：把「卡在进行中」的素材拉回真实状态。

背景（实测发现的真 bug）：
``handle_download`` 在真正下载**之前**就把 ``download_status`` 置为 ``downloading`` 并提交，
这样前端能立刻看到进度。但如果 worker 进程崩溃、被 kill，或 handler 直接抛异常，
这行素材就永远停在 ``downloading``——队列里那条 job 已经 error/消失，却没有任何东西去复位它。
转录（transcribing）、分析（analyzing）同理。

对账规则（诚实优先，绝不谎报成功）：
对每个「进行中」状态的素材，若既没有对应的 queued/running 任务、且状态已超过阈值时间没更新，
说明这份工作不会再发生 → 复位为 ``error``，并写一条可读原因，让用户能显式重试。
"""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.transcription import NO_SPEECH_STATUS, is_transcribe_content_skip
from app.models import AiModel, CrawlRun, JobQueue, MediaAsset, SyncRun

# 进行中状态 → 负责推进它的 job_type
_IN_PROGRESS = {
    "download_status": ("downloading", "download"),
    "transcribe_status": ("transcribing", "transcribe"),
    "analyze_status": ("analyzing", "analyze"),
    "understand_status": ("doing", "understand_video"),
}

_STALE_MESSAGE = "任务中断（worker 异常或重启），可重新触发"

# 兜底阈值：超过这么久还没更新、且队列里也没有活任务，就判定为中断。
DEFAULT_STALE_MINUTES = 30


def _live_asset_ids(db: Session, job_type: str) -> set[int]:
    """当前 queued/running 任务覆盖的 asset_id 集合。"""
    rows = db.scalars(
        select(JobQueue).where(
            JobQueue.job_type == job_type,
            JobQueue.status.in_(("queued", "running")),
        )
    ).all()
    out: set[int] = set()
    for job in rows:
        raw = (job.payload or {}).get("asset_id")
        try:
            out.add(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def clear_success_error(db: Session) -> int:
    """清掉「已成功」素材上残留的 error。

    ``media_asset.error`` 是共享错误位。历史上有别的阶段（视频理解等）把自己的失败
    写进这里，导致 download_status='done' 的素材在前端显示一条失败信息。
    这里把"下载成功后仍挂着 error"的行修正回干净状态。
    """
    rows = db.scalars(
        select(MediaAsset).where(
            MediaAsset.download_status == "done",
            MediaAsset.error != "",
            MediaAsset.deleted_at.is_(None),
        )
    ).all()
    cleaned = 0
    for asset in rows:
        # 只在各加工阶段都没有以 error 收尾时才清共享错误位；否则会把转录/分析
        # 自己的失败原因一并抹掉，前端看到「下载成功、无错误」却不知道加工为什么失败。
        if "error" in (
            asset.transcribe_status,
            asset.analyze_status,
            asset.understand_status,
        ):
            continue
        asset.error = ""
        cleaned += 1
    if cleaned:
        db.commit()
    return cleaned


def commit_asset_outputs(
    db: Session, asset_id, outputs: dict | None, *, commit: bool = True
) -> bool:
    """把 handler 成功产出的文件字段写回素材；**失败路径绝不调用**。

    以前的 ``handle_download`` 在判断 ``result.ok`` 之前就把 ``video_file`` /
    ``audio_file`` 赋成返回值：重新下载失败时（DownloadResult 两个字段都是空串）
    会把原本可播放的文件名清空，素材变成「有记录没文件」的空壳。现在文件输出
    只能通过这里在成功时提交，白名单之外的键一律忽略。
    """
    if not outputs:
        return False
    try:
        aid = int(asset_id)
    except (TypeError, ValueError):
        return False
    asset = db.get(MediaAsset, aid)
    if asset is None:
        return False
    changed = False
    for field_name in ("video_file", "audio_file"):
        if field_name not in outputs:
            continue
        value = outputs[field_name]
        if value is None:
            continue
        value = str(value)
        if getattr(asset, field_name) != value:
            setattr(asset, field_name, value)
            changed = True
    if changed:
        asset.updated_at = datetime.utcnow()
        if commit:
            db.commit()
    return changed


def reconcile_job_terminal(
    db: Session, job_type: str, payload: dict, *, failed: bool, commit: bool = True
) -> None:
    """任务进入终态时立即对账对应领域状态，避免 UI 等 30 分钟 janitor。

    handler 正常返回 ``JobOutcome`` 失败时由 runner 调用；handler 抛异常时同样必须
    走这里，否则 asset 会停在 downloading/transcribing/analyzing。
    """
    if not failed:
        return
    asset_id = (payload or {}).get("asset_id")
    try:
        asset_id = int(asset_id)
    except (TypeError, ValueError):
        return
    asset = db.get(MediaAsset, asset_id)
    if asset is None:
        return
    column, status = {
        "download": ("download_status", "downloading"),
        "transcribe": ("transcribe_status", "transcribing"),
        "analyze": ("analyze_status", "analyzing"),
        "understand_video": ("understand_status", "doing"),
    }.get(job_type, ("", ""))
    if not column:
        return
    if getattr(asset, column) == status:
        setattr(asset, column, "error")
        if job_type != "understand_video" and not (asset.error or "").strip():
            asset.error = "任务失败，可重新触发"
        asset.updated_at = datetime.utcnow()
        if commit:
            db.commit()


def reconcile_model_probe_terminal(
    db: Session, payload: dict, *, error: str = "模型探测失败，可重新检测", commit: bool = True
) -> None:
    """探测任务失败后把 testing 收敛到 failed；成功路径由 probe_model 自己写入。"""
    model_id = (payload or {}).get("model_id")
    try:
        model_id = int(model_id)
    except (TypeError, ValueError):
        return
    model = db.get(AiModel, model_id)
    if model is not None and model.probe_status == "testing":
        model.probe_status = "failed"
        if not (model.probe_error or "").strip():
            model.probe_error = error
        model.probe_started_at = None
        if commit:
            db.commit()


def refresh_asset_after_step(
    db: Session,
    job_type: str,
    payload: dict,
    *,
    failed: bool = False,
    error: str = "",
    skip_reason: str = "",
    commit: bool = True,
) -> None:
    """把工作流终态同步到素材的状态投影。

    下载仍由 handler 自己维护；加工步骤完成后，即使结果行已写好，也要把对应
    ``*_status`` 从 pending 收敛为 done/error，避免详情页显示“排队中”而实际已完成。
    A retryable step must stay in its in-progress projection until it succeeds or
    reaches a terminal error.

    ``skip_reason`` 表示任务成功但步骤按内容事实跳过：转录的无人声/无音轨投影为
    ``no_speech``，其他步骤投影为 ``skipped``，都不能被覆盖成 ``done``。
    """
    asset_id = (payload or {}).get("asset_id")
    try:
        asset_id = int(asset_id)
    except (TypeError, ValueError):
        return
    asset = db.get(MediaAsset, asset_id)
    if asset is None:
        return
    column = {
        "transcribe": "transcribe_status",
        "analyze": "analyze_status",
        "understand_video": "understand_status",
    }.get(job_type)
    if column is None:
        return
    if failed:
        status_value = "error"
    elif job_type == "transcribe" and is_transcribe_content_skip(skip_reason):
        status_value = NO_SPEECH_STATUS
    elif skip_reason:
        status_value = "skipped"
    else:
        status_value = "done"
    setattr(asset, column, status_value)
    if status_value == NO_SPEECH_STATUS:
        asset.error = ""
    # Video understanding has its own error column; keep the shared asset error
    # slot clean so a failed understand does not make a successfully downloaded
    # video look like a failed download.
    if failed and job_type != "understand_video" and not (asset.error or "").strip():
        asset.error = (error or "任务失败，可重新触发")[:500]
    asset.updated_at = datetime.utcnow()
    if commit:
        db.commit()


def reconcile_domain_terminal(
    db: Session,
    job_type: str,
    payload: dict,
    *,
    error: str = "",
    commit: bool = True,
) -> None:
    """任务进入终态失败时，把领域结果行也收敛到 error。

    服务层只在确定性失败时提前写 error；可重试失败保持 doing 等待重试。因此
    「重试耗尽后最终失败」必须在这里补一刀，否则 VideoUnderstanding /
    ViralBreakdown 行会永远停在 doing，用户看不到最终失败原因。
    """
    asset_id = (payload or {}).get("asset_id")
    try:
        asset_id = int(asset_id)
    except (TypeError, ValueError):
        return
    from app.core import events
    from app.models import VideoUnderstanding, ViralBreakdown

    message = (error or "").strip() or "任务失败，可重新触发"
    if job_type == "understand_video":
        if db.get(MediaAsset, asset_id) is None:
            return
        row = db.scalar(
            select(VideoUnderstanding).where(VideoUnderstanding.asset_id == asset_id)
        )
        if row is None:
            row = VideoUnderstanding(asset_id=asset_id)
            db.add(row)
        row.status = "error"
        row.error = message[:512]
        events.publish("asset_status", {"asset_id": asset_id, "understand": "error"}, db=db)
    elif job_type == "breakdown":
        row = db.scalar(select(ViralBreakdown).where(ViralBreakdown.asset_id == asset_id))
        if row is None or row.status == "done":
            return
        row.status = "error"
        row.error = message[:512]
        events.publish("breakdown_status", {"asset_id": asset_id, "status": "error"}, db=db)
    else:
        return
    if commit:
        db.commit()


def reset_stale_assets(
    db: Session, *, older_than_minutes: int = DEFAULT_STALE_MINUTES
) -> dict[str, int]:
    """把中断的进行中素材复位为 error。返回每个状态各修了几条。"""
    cutoff = datetime.utcnow() - timedelta(minutes=max(1, older_than_minutes))
    fixed: dict[str, int] = {}
    for column, (in_progress, job_type) in _IN_PROGRESS.items():
        live = _live_asset_ids(db, job_type)
        assets = db.scalars(
            select(MediaAsset).where(
                getattr(MediaAsset, column) == in_progress,
                MediaAsset.updated_at < cutoff,
                MediaAsset.deleted_at.is_(None),
            )
        ).all()
        count = 0
        for asset in assets:
            if asset.id in live:
                continue  # 队列里还有活任务，交给它推进
            setattr(asset, column, "error")
            if column != "understand_status" and not (asset.error or "").strip():
                asset.error = _STALE_MESSAGE
            count += 1
        if count:
            fixed[column] = count
    if fixed:
        db.commit()
    return fixed
