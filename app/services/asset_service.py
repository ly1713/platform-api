"""素材生命周期状态的统一入口。

素材有四个互相独立的状态位（下载/转录/分析/理解），API 入队、入库编排、worker
收尾都在写它们。此前每个调用点自己 ``asset.xxx_status = "pending"`` 再 ``commit``，
于是出现了两类经典 bug：

- **先写 pending 再登记任务**：登记失败（例如 409）时没回滚，素材永远停在 pending；
- **跳过的步骤也写 pending**：界面上显示「排队中」，队列里其实什么都没有。

这里把「按阶段写状态」收成一处，调用方只表达结果（pending / done / failed /
skipped），由数据库层决定列名与公共字段（``updated_at``、共享 ``error`` 位）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from sqlalchemy import select

from app.models import AnalysisResult, MediaAsset, Transcript, VideoUnderstanding
from app.services import asset_state

STAGE_COLUMNS = {
    "download": "download_status",
    "transcribe": "transcribe_status",
    "analyze": "analyze_status",
    "understand": "understand_status",
}


def _column_for(stage: str) -> str:
    try:
        return STAGE_COLUMNS[stage]
    except KeyError as exc:
        raise ValueError(f"未知素材阶段: {stage!r}") from exc


def _set_status(
    db: Session,
    asset: MediaAsset,
    *,
    stage: str,
    status: str,
    error: str | None = None,
    commit: bool = False,
) -> MediaAsset:
    column = _column_for(stage)
    setattr(asset, column, status)
    # 只有下载/转录/分析共用素材级 error 位；视频理解有自己独立的错误列，
    # 失败理解不应让一条已成功下载的视频看起来像下载失败。
    if error and stage != "understand":
        asset.error = error[:500]
    asset.updated_at = datetime.utcnow()
    if commit:
        db.commit()
    return asset


def mark_pending(
    db: Session, asset: MediaAsset, *, stage: str, commit: bool = False
) -> MediaAsset:
    return _set_status(db, asset, stage=stage, status="pending", commit=commit)


def mark_done(
    db: Session, asset: MediaAsset, *, stage: str, commit: bool = False
) -> MediaAsset:
    return _set_status(db, asset, stage=stage, status="done", commit=commit)


def mark_failed(
    db: Session,
    asset: MediaAsset,
    *,
    stage: str,
    error: str | None = None,
    commit: bool = False,
) -> MediaAsset:
    return _set_status(
        db, asset, stage=stage, status="error", error=error, commit=commit
    )


def mark_skipped(
    db: Session, asset: MediaAsset, *, stage: str, commit: bool = False
) -> MediaAsset:
    return _set_status(db, asset, stage=stage, status="skipped", commit=commit)


def commit_outputs(
    db: Session, asset_id: int, outputs: dict | None, *, commit: bool = True
) -> bool:
    """成功产出的文件字段写回素材（失败路径绝不调用）。"""
    return asset_state.commit_asset_outputs(db, asset_id, outputs, commit=commit)


_RESULT_MODELS = {
    "transcribe": Transcript,
    "analyze": AnalysisResult,
    "understand": VideoUnderstanding,
}


def has_result(db: Session, asset_id: int, stage: str) -> bool:
    """该阶段是否已有产出结果行（跳过状态判定用，避免无条件写 pending）。"""
    model = _RESULT_MODELS.get(stage)
    if model is None:
        return False
    return db.scalar(select(model.id).where(model.asset_id == asset_id).limit(1)) is not None
