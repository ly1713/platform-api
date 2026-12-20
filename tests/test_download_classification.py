"""下载失败分类、内容校验与 handler 重试策略回归。"""

import asyncio

import pytest

from app.domain.download import (
    DOWNLOAD_ERR_HTTP,
    DOWNLOAD_ERR_INVALID_CONTENT,
    DOWNLOAD_ERR_NETWORK,
    DOWNLOAD_ERR_RATE_LIMITED,
)
from app.domain.jobs import RetryClass
from app.modules import media_download


def _patch_http_custom(monkeypatch, responses):
    class _Resp:
        def __init__(self, status, content_type, body):
            self.status_code = status
            self.headers = {"content-type": content_type}
            self._body = body

        async def aiter_bytes(self, n):
            yield self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url):
            status, ctype, body = responses[url]
            return _Resp(status, ctype, body)

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


def test_direct_download_rejects_html_error_page_and_preserves_existing_file(tmp_path, monkeypatch):
    url = "https://www.douyin.com/aweme/v1/play/?video_id=bad"
    _patch_http_custom(
        monkeypatch,
        {url: (200, "text/html; charset=utf-8", "<html><body>登录后查看</body></html>".encode())},
    )
    target = tmp_path / f"{media_download._guess_name(url)}.mp4"
    target.write_bytes(b"existing-video")

    result = asyncio.run(media_download.download_direct(url, tmp_path))

    assert result.ok is False
    assert result.error_code == DOWNLOAD_ERR_INVALID_CONTENT
    assert result.retryable is False
    assert target.read_bytes() == b"existing-video", "失败重下不得删除/覆盖已有正式文件"
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def test_direct_download_sniffs_json_error_hiding_in_octet_stream(tmp_path, monkeypatch):
    url = "https://www.douyin.com/aweme/v1/play/?video_id=json"
    _patch_http_custom(
        monkeypatch,
        {url: (200, "application/octet-stream", b'{"code": -1, "message": "denied"}')},
    )

    result = asyncio.run(media_download.download_direct(url, tmp_path))

    assert result.ok is False
    assert result.error_code == DOWNLOAD_ERR_INVALID_CONTENT
    assert result.retryable is False


def test_direct_download_classifies_rate_limit_and_http_error(tmp_path, monkeypatch):
    rate_url = "https://www.douyin.com/aweme/v1/play/?video_id=rate"
    http_url = "https://www.douyin.com/aweme/v1/play/?video_id=404"
    _patch_http_custom(
        monkeypatch,
        {
            rate_url: (429, "text/plain", b"slow down"),
            http_url: (404, "text/html", b"missing"),
        },
    )

    rate = asyncio.run(media_download.download_direct(rate_url, tmp_path))
    assert rate.error_code == DOWNLOAD_ERR_RATE_LIMITED
    assert rate.retryable is True

    missing = asyncio.run(media_download.download_direct(http_url, tmp_path))
    assert missing.error_code == DOWNLOAD_ERR_HTTP
    assert missing.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result_kwargs", "expected_retry"),
    [
        (
            {"error_code": DOWNLOAD_ERR_INVALID_CONTENT, "retryable": False},
            RetryClass.NEVER,
        ),
        (
            {"error_code": DOWNLOAD_ERR_RATE_LIMITED, "retryable": True},
            RetryClass.RISK_COOLDOWN,
        ),
        (
            {"error_code": DOWNLOAD_ERR_NETWORK, "retryable": True},
            RetryClass.BACKOFF,
        ),
    ],
)
async def test_download_handler_maps_retry_class(
    session, monkeypatch, tmp_path, result_kwargs, expected_retry
):
    from app.models import ContentItem, MediaAsset, PlatformAccount, StorageRoot
    from app.workers import handlers

    account = PlatformAccount(platform="douyin", display_name="d")
    session.add(account)
    session.commit()
    root = StorageRoot(name="r", path=str(tmp_path))
    session.add(root)
    session.commit()
    content = ContentItem(
        account_id=account.id,
        platform="douyin",
        external_id="123",
        title="t",
        url="https://www.douyin.com/video/123",
        content_type="video",
        extra={"download_url": "https://www.douyin.com/aweme/v1/play/?video_id=v"},
    )
    session.add(content)
    session.commit()
    asset = MediaAsset(
        content_id=content.id,
        storage_root_id=root.id,
        relative_path="douyin/a",
        download_status="pending",
    )
    session.add(asset)
    session.commit()

    async def fake_direct(url, out_dir, **kwargs):
        return media_download.DownloadResult(ok=False, message="失败", **result_kwargs)

    monkeypatch.setattr(media_download, "download_direct", fake_direct)
    outcome = await handlers.handle_download(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert outcome.ok is False
    assert outcome.retry is expected_retry
    assert outcome.code == result_kwargs["error_code"]
    assert asset.download_status == "error"


@pytest.mark.asyncio
async def test_download_handler_missing_url_is_deterministic(session):
    from app.models import ContentItem, MediaAsset
    from app.workers import handlers

    content = ContentItem(
        account_id=1, platform="douyin", external_id="nourl", title="t",
        url="", content_type="video",
    )
    session.add(content)
    session.commit()
    asset = MediaAsset(content_id=content.id, download_status="pending")
    session.add(asset)
    session.commit()

    outcome = await handlers.handle_download(session, {"asset_id": asset.id})
    session.refresh(asset)
    assert outcome.ok is False
    assert outcome.retry is RetryClass.NEVER
    assert outcome.code == "content_missing"
    assert asset.download_status == "error"
