"""转录前置检查的确定性失败语义回归。"""

import asyncio

import pytest

from app.domain.jobs import RetryClass
from app.models import ContentItem, MediaAsset, StorageRoot


def _make_asset(db, tmp_path, **asset_kwargs):
    root = StorageRoot(name="test", path=str(tmp_path))
    db.add(root)
    db.flush()
    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="tr-guard",
        content_type="video",
        title="title",
        url="https://example.test/tr-guard",
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        storage_root_id=root.id,
        relative_path="douyin/a",
        download_status="done",
        **asset_kwargs,
    )
    db.add(asset)
    db.commit()
    return asset


@pytest.mark.asyncio
async def test_transcribe_without_media_is_non_retryable(session, tmp_path):
    from app.workers import handlers

    asset = _make_asset(session, tmp_path)
    outcome = await handlers.handle_transcribe(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert outcome.ok is False
    assert outcome.retry is RetryClass.NEVER
    assert outcome.code == "transcribe_no_media"
    assert asset.transcribe_status == "error"


@pytest.mark.asyncio
async def test_transcribe_unsafe_filename_is_non_retryable(session, tmp_path):
    from app.workers import handlers

    asset = _make_asset(session, tmp_path, video_file="../escape.mp4")
    outcome = await handlers.handle_transcribe(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert outcome.ok is False
    assert outcome.retry is RetryClass.NEVER
    assert outcome.code == "transcribe_unsafe_path"
    assert asset.transcribe_status == "error"


@pytest.mark.asyncio
async def test_transcribe_missing_file_is_non_retryable(session, tmp_path, monkeypatch):
    from app.modules import transcription
    from app.workers import handlers

    async def missing(_path, _options):
        raise FileNotFoundError("file missing")

    monkeypatch.setattr(transcription, "transcribe", missing)
    asset = _make_asset(session, tmp_path, video_file="missing.mp4")
    outcome = await handlers.handle_transcribe(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert outcome.ok is False
    assert outcome.retry is RetryClass.NEVER
    assert outcome.code == "transcribe_file_missing"
    assert asset.transcribe_status == "error"


@pytest.mark.asyncio
async def test_transcribe_unavailable_storage_is_non_retryable(session, tmp_path):
    from app.workers import handlers

    asset = _make_asset(session, tmp_path, video_file="v.mp4")
    asset.storage_root_id = 99999
    session.commit()
    outcome = await handlers.handle_transcribe(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert outcome.ok is False
    assert outcome.retry is RetryClass.NEVER
    assert outcome.code == "storage_unavailable"
    assert asset.transcribe_status == "error"
