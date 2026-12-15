"""下载 handler：必须用真实 DownloadResult，且要带平台 Cookie、失败不谎报成功。

回归背景（实测发现）：
- handle_download 用 result.get(...) 读返回值，但 download() 返回的是 dataclass
  DownloadResult → 每次下载都 AttributeError 崩溃。旧测试把 download mock 成 dict，
  正好掩盖了这个 bug。
- 没把账号 Cookie 传给 yt-dlp，而抖音 extractor 明确要求 fresh cookies，
  必然下载失败。
"""

import pytest

from app.models import ContentItem, MediaAsset, PlatformAccount, StorageRoot


def _setup(session, platform="douyin"):
    acc = PlatformAccount(platform=platform, display_name="d")
    session.add(acc)
    session.commit()
    root = StorageRoot(name="r", path="/tmp/dltest")
    session.add(root)
    session.commit()
    c = ContentItem(
        account_id=acc.id,
        platform=platform, external_id="123", title="t",
        url=f"https://www.douyin.com/video/123", author_name="a", content_type="video",
    )
    session.add(c)
    session.commit()
    a = MediaAsset(content_id=c.id, storage_root_id=root.id, download_status="pending")
    session.add(a)
    session.commit()
    return acc, c, a


@pytest.mark.asyncio
async def test_download_handler_uses_dataclass_result(session, monkeypatch):
    from app.modules.media_download import DownloadResult
    from app.workers import handlers

    _acc, _c, asset = _setup(session)

    async def fake_download(url, out_dir, audio_only=False, cookie=""):
        return DownloadResult(ok=True, video_file="123.mp4", audio_file="", title="t")

    monkeypatch.setattr(handlers.media_download, "download", fake_download)
    await handlers.handle_download(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert asset.video_file == "123.mp4"
    assert asset.download_status == "done"


@pytest.mark.asyncio
async def test_download_handler_passes_cookie(session, monkeypatch):
    """账号 Cookie 必须传给下载器（抖音 yt-dlp 要 fresh cookies）。"""
    from app.core.crypto import encrypt_credential
    from app.models import AccountCredential
    from app.modules.media_download import DownloadResult
    from app.workers import handlers

    acc, _c, asset = _setup(session)
    session.add(AccountCredential(
        account_id=acc.id, ciphertext=encrypt_credential({"cookie": "sessionid=SID; ttwid=T"})
    ))
    acc.status = "active"
    session.commit()

    seen = {}

    async def fake_download(url, out_dir, audio_only=False, cookie=""):
        seen["cookie"] = cookie
        return DownloadResult(ok=True, video_file="123.mp4")

    monkeypatch.setattr(handlers.media_download, "download", fake_download)
    await handlers.handle_download(session, {"asset_id": asset.id})
    assert "sessionid=SID" in seen.get("cookie", ""), "下载必须带上账号 Cookie"


@pytest.mark.asyncio
async def test_download_failure_marks_error_not_done(session, monkeypatch):
    """下载失败要如实记 error，不能谎报 done（否则看板显示完成却没有文件）。"""
    from app.modules.media_download import DownloadResult
    from app.workers import handlers

    _acc, _c, asset = _setup(session)

    async def fake_download(url, out_dir, audio_only=False, cookie=""):
        return DownloadResult(ok=False, message="Fresh cookies are needed")

    monkeypatch.setattr(handlers.media_download, "download", fake_download)
    outcome = await handlers.handle_download(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert asset.download_status == "error"
    assert "Fresh cookies" in (asset.error or "")
    assert outcome.ok is False

@pytest.mark.asyncio
async def test_douyin_uses_direct_play_url(session, monkeypatch):
    """抖音：抓取时存了 play_addr 直链，下载应走直链(兜底 yt-dlp)。

    照抄抖小云：它把 video.play_addr 的直链存下来，下载只做一次带 Cookie 的 GET，
    不用 yt-dlp（抖音页面下载要 fresh cookies，很脆）。
    """
    from app.modules.media_download import DownloadResult
    from app.workers import handlers

    _acc, content, asset = _setup(session)
    content.extra = {"download_url": "https://www.douyin.com/aweme/v1/play/?video_id=v0200abc"}
    session.commit()

    called = {}

    async def fake_direct(url, out_dir, cookie="", **kwargs):
        called["direct"] = url
        called["mirrors"] = kwargs.get("mirror_urls")
        return DownloadResult(ok=True, video_file="v0200abc.mp4")

    async def fake_ytdlp(*a, **k):
        called["ytdlp"] = True
        return DownloadResult(ok=False, message="不该走这条路")

    monkeypatch.setattr(handlers.media_download, "download_direct", fake_direct)
    monkeypatch.setattr(handlers.media_download, "download", fake_ytdlp)

    await handlers.handle_download(session, {"asset_id": asset.id})
    assert called.get("direct", "").startswith("https://www.douyin.com/aweme/v1/play/")
    assert "ytdlp" not in called, "有直链时不应回退 yt-dlp"
    session.refresh(asset)
    assert asset.video_file == "v0200abc.mp4"
    assert asset.download_status == "done"


@pytest.mark.asyncio
async def test_douyin_without_direct_url_falls_back_to_ytdlp(session, monkeypatch):
    """没有直链时（老数据）仍应能回退 yt-dlp。"""
    from app.modules.media_download import DownloadResult
    from app.workers import handlers

    _acc, _content, asset = _setup(session)
    called = {}

    async def fake_direct(*a, **k):
        called["direct"] = True
        return DownloadResult(ok=False, message="不该走")

    async def fake_ytdlp(*a, **k):
        called["ytdlp"] = True
        return DownloadResult(ok=True, video_file="x.mp4")

    monkeypatch.setattr(handlers.media_download, "download_direct", fake_direct)
    monkeypatch.setattr(handlers.media_download, "download", fake_ytdlp)

    await handlers.handle_download(session, {"asset_id": asset.id})
    assert called.get("ytdlp") is True
    assert "direct" not in called


@pytest.mark.asyncio
async def test_redownload_failure_preserves_existing_video_file(session, monkeypatch):
    """重新下载失败不能把原本可播放的 video_file/audio_file 清空。"""
    from app.modules.media_download import DownloadResult
    from app.workers import handlers

    _acc, _c, asset = _setup(session)
    asset.video_file = "old.mp4"
    asset.audio_file = "old.m4a"
    session.commit()

    async def fake_download(url, out_dir, audio_only=False, cookie=""):
        return DownloadResult(ok=False, message="网络断了")

    monkeypatch.setattr(handlers.media_download, "download", fake_download)
    outcome = await handlers.handle_download(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert outcome.ok is False
    assert asset.video_file == "old.mp4"
    assert asset.audio_file == "old.m4a"
    assert asset.download_status == "error"


def test_commit_asset_outputs_whitelists_fields(session):
    from app.services.asset_state import commit_asset_outputs

    _acc, _c, asset = _setup(session)
    asset.video_file = "old.mp4"
    session.commit()
    changed = commit_asset_outputs(
        session,
        asset.id,
        {"video_file": "new.mp4", "audio_file": None, "unknown": "ignored"},
    )
    session.refresh(asset)
    assert changed is True
    assert asset.video_file == "new.mp4"
    assert asset.audio_file in (None, "")
    # 值没变不算改动，不重复写库。
    assert commit_asset_outputs(session, asset.id, {"video_file": "new.mp4"}) is False


def test_finalize_job_failure_does_not_commit_outputs(session):
    from app.core import queue
    from app.models import JobQueue
    from app.domain.jobs import JobFinalOutcome

    _acc, _c, asset = _setup(session)
    asset.video_file = "keep.mp4"
    asset.download_status = "downloading"
    session.commit()
    job = JobQueue(
        job_type="download",
        payload={"asset_id": asset.id},
        dedup_key=queue.dedup_key("download", {"asset_id": asset.id}),
        status="running",
        attempts=1,
        max_attempts=1,
    )
    session.add(job)
    session.commit()

    queue.finalize_job(
        session,
        job,
        JobFinalOutcome.FAILED,
        error="boom",
        retry=False,
        outputs={"video_file": "should_not_land.mp4"},
    )

    session.refresh(asset)
    session.refresh(job)
    assert job.status == "error"
    assert asset.video_file == "keep.mp4"
    assert asset.download_status == "error"
