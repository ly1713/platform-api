"""转录落库规则：内部 worker 与本机 GPU agent 共用同一套。

真正跑 faster-whisper 的位置有两个：

- NAS worker 的 ``handle_transcribe``（``PLATFORM_TRANSCRIBE_EXECUTOR=internal``）；
- 本机 GPU agent 通过 ``/api/agent/transcribe/*`` 认领任务并回传结果
  （``PLATFORM_TRANSCRIBE_EXECUTOR=external``，见 ``external_transcribe``）。

「素材能不能转、失败怎么投到素材、结果怎么落到 Transcript / 素材状态 / 事件 /
语义索引」只允许这一份规则。两边各写一套最容易漂移的是：无人声算内容事实跳过、
非视频不覆盖已完成状态、``process_tier`` 不得把 advanced 降级回 basic。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.core import events
from app.core.storage import (
    StorageUnavailable,
    resolve_asset_dir,
    resolve_asset_file_path,
)
from app.domain.transcription import NO_SPEECH_STATUS, SKIP_REASON_NO_SPEECH
from app.domain.workflow import SKIP_REASON_NOT_VIDEO
from app.models import ContentItem, MediaAsset, Transcript


@dataclass(frozen=True)
class TranscribeAssetError(Exception):
    """素材在转录前就被判定为确定性不可转：不重试，如实投影到素材。"""

    message: str
    code: str

    def __str__(self) -> str:  # pragma: no cover - 只为日志可读
        return self.message


@dataclass(frozen=True)
class MediaTarget:
    """待转录文件在服务端（容器）视角下的位置。"""

    path: str
    file_name: str


def resolve_transcribe_media(db: Session, asset: MediaAsset) -> MediaTarget:
    """定位素材待转录文件；确定性不可转时抛 :class:`TranscribeAssetError`。"""
    if asset.download_status != "done":
        raise TranscribeAssetError("素材尚未下载完成，无法转录", "transcribe_not_ready")
    try:
        media_dir = resolve_asset_dir(db, asset)
    except StorageUnavailable as exc:
        raise TranscribeAssetError(str(exc), "storage_unavailable") from exc
    audio = asset.audio_file or asset.video_file
    if not audio:
        raise TranscribeAssetError("素材没有可转录的音视频文件", "transcribe_no_media")
    try:
        full_media = resolve_asset_file_path(media_dir, audio, label="转录文件名")
    except ValueError as exc:
        raise TranscribeAssetError(f"素材音视频路径不安全：{exc}", "transcribe_unsafe_path") from exc
    return MediaTarget(path=full_media, file_name=audio)


def is_video_content(db: Session, asset: MediaAsset) -> bool:
    """内容类型按视频处理（缺失 ContentItem 时沿用 handler 的宽松口径）。"""
    content = db.get(ContentItem, asset.content_id) if asset.content_id else None
    if content is None:
        return True
    return (content.content_type or "video").strip().lower() == "video"


def settle_non_video(db: Session, asset: MediaAsset, *, commit: bool = True) -> str:
    """非视频（文章正文）素材的转录取代逻辑，返回 skip_reason。

    文章正文已经作为 Transcript 存在（``transcribe_status=done``）：迟到的转录
    任务不能把完成状态改写成 skipped，否则详情页会误以为正文被清掉。
    """
    if asset.transcribe_status == "done":
        return ""
    if asset.transcribe_status != "skipped":
        asset.transcribe_status = "skipped"
        asset.error = ""
        events.publish(
            "asset_status", {"asset_id": asset.id, "transcribe": "skipped"}, db=db
        )
        if commit:
            db.commit()
    return SKIP_REASON_NOT_VIDEO


def mark_transcribing(db: Session, asset: MediaAsset, *, commit: bool = True) -> None:
    asset.transcribe_status = "transcribing"
    events.publish(
        "asset_status", {"asset_id": asset.id, "transcribe": "transcribing"}, db=db
    )
    if commit:
        db.commit()


def mark_failed(
    db: Session, asset: MediaAsset, message: str, *, code: str = "", commit: bool = True
) -> None:
    """确定性转录失败：素材投影为 error 并广播状态事件。"""
    asset.transcribe_status = "error"
    asset.error = (message or "")[:500]
    events.publish(
        "asset_status", {"asset_id": asset.id, "transcribe": "error"}, db=db
    )
    if commit:
        db.commit()


def normalize_result(result: dict) -> dict:
    """把模型输出收敛成入库结构，保证 no_speech 与 full_text 自洽。"""
    no_speech = bool(result.get("no_speech"))
    full_text = str(result.get("full_text") or "")
    if not no_speech and not full_text.strip():
        # 有音轨但一个字都没转出来：按无人声处理（内容事实，不是故障）。
        no_speech = True
        reason = str(result.get("no_speech_reason") or SKIP_REASON_NO_SPEECH)
    else:
        reason = (
            str(result.get("no_speech_reason") or SKIP_REASON_NO_SPEECH)
            if no_speech
            else ""
        )
    if no_speech:
        full_text = ""
    return {
        "language": str(result.get("language") or ""),
        "model": str(result.get("model") or ""),
        "segments": list(result.get("segments") or []),
        "full_text": full_text,
        "no_speech": no_speech,
        "no_speech_reason": reason,
    }


def apply_result(
    db: Session, asset_id: int, result: dict, *, commit: bool = True
) -> str:
    """把转录结果落到 Transcript / 素材状态 / 事件 / 语义索引，返回 skip_reason。

    无音轨 / 无人声是内容事实，不是转录失败：状态单独记为 ``no_speech``，
    让工作流跳过下游步骤，不重试、不产生告警。
    """
    asset = db.get(MediaAsset, asset_id)
    if asset is None:
        return ""
    normalized = normalize_result(result)
    no_speech = normalized["no_speech"]
    skip_reason = normalized["no_speech_reason"] if no_speech else ""

    existing = db.query(Transcript).filter(Transcript.asset_id == asset_id).first()
    if existing is None:
        existing = Transcript(asset_id=asset_id)
        db.add(existing)
    existing.language = normalized["language"]
    existing.model = normalized["model"]
    existing.segments = normalized["segments"]
    existing.full_text = normalized["full_text"]

    transcribe_status = NO_SPEECH_STATUS if no_speech else "done"
    asset.transcribe_status = transcribe_status
    # 记录「普通」档：转录即 basic。不得把高级（视频理解）降级回 basic。
    if asset.process_tier != "advanced":
        asset.process_tier = "basic"
    asset.error = ""
    events.publish(
        "asset_status", {"asset_id": asset_id, "transcribe": transcribe_status}, db=db
    )
    # 转录是「这条素材的文字变多了」的主要来源，向量的文字指纹因此过期。
    # 配了嵌入模型就顺手排一次重建（force 不需要：指纹不等自然重建）；
    # 没配则什么都不发生——这是用户的明确选择，不是失败。
    from app.services import semantic_search

    semantic_search.enqueue_asset_index(db, [asset_id])
    if commit:
        db.commit()
    return skip_reason
