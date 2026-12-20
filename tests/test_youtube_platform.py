"""YouTube 平台接入离线测试：能力清单、凭证解析、体检、频道/搜索/关注/指标映射。"""

import contextlib

import pytest

from app.modules import youtube as yt

_SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>yt:video:VID123</id>
    <yt:videoId>VID123</yt:videoId>
    <title>Hello Rust</title>
    <published>2026-12-01T10:00:00+00:00</published>
    <media:group>
      <media:thumbnail url="https://i.ytimg.com/vi/VID123/hq.jpg" width="480" height="360"/>
      <media:community>
        <media:starRating count="45" average="5.0" min="1" max="5"/>
        <media:statistics views="1234"/>
      </media:community>
    </media:group>
  </entry>
</feed>
"""


def test_capability_manifest_for_youtube():
    from app.domain.capabilities import capability_for

    cap = capability_for("youtube")
    assert cap is not None
    assert cap.label == "YouTube"
    assert cap.source_types == ("creator",)
    assert cap.keyword_crawl is True
    assert cap.follow_import is True
    assert cap.comments is False
    assert set(cap.download_qualities) == {"best", "1080", "720", "audio"}


def test_youtube_adapter_registered_and_parses_manual_input():
    from app.modules import get_adapter

    adapter = get_adapter("youtube")
    assert adapter.platform == "youtube"
    assert adapter.credential_kind == "cookie"
    assert adapter.supports_qr is False
    assert adapter.parse_manual_input({"cookie": " SAPISID=abc; SID=def "}) == {
        "cookie": "SAPISID=abc; SID=def"
    }
    with pytest.raises(ValueError):
        adapter.parse_manual_input({"cookie": "   "})


def _patch_http(monkeypatch, *, status_code=200, url="https://www.youtube.com/account", text=""):
    class Resp:
        def __init__(self):
            self.status_code = status_code
            self.url = url
            self.text = text

    class Client:
        async def get(self, target, **kwargs):
            assert target == "https://www.youtube.com/account"
            return Resp()

    @contextlib.asynccontextmanager
    async def fake_http(platform, **kwargs):
        assert platform == "youtube"
        assert "Cookie" in (kwargs.get("headers") or {})
        yield Client()

    monkeypatch.setattr(yt.rate_limit, "http_client", fake_http)


@pytest.mark.asyncio
async def test_youtube_check_online_extracts_channel_identity(monkeypatch):
    from app.modules import get_adapter

    _patch_http(
        monkeypatch,
        text=(
            '{"channelId":"UCabcdefghijklmnopqrstuv",'
            '"channelMetadataRenderer":{"title":"My Channel"}}'
        ),
    )
    res = await get_adapter("youtube").check({"cookie": "SID=x"})
    assert res.ok is True
    assert res.external_id == "UCabcdefghijklmnopqrstuv"
    assert res.display_name == "My Channel"


@pytest.mark.asyncio
async def test_youtube_check_offline_when_redirected_to_google_login(monkeypatch):
    from app.modules import get_adapter

    _patch_http(
        monkeypatch,
        status_code=200,
        url="https://accounts.google.com/ServiceLogin?continue=https://www.youtube.com/account",
        text="<html>login</html>",
    )
    res = await get_adapter("youtube").check({"cookie": "SID=x"})
    assert res.ok is False
    assert "登录态无效" in res.message


@pytest.mark.asyncio
async def test_youtube_check_reports_rate_limit(monkeypatch):
    from app.modules import get_adapter

    _patch_http(monkeypatch, status_code=429, url="https://www.youtube.com/account")
    res = await get_adapter("youtube").check({"cookie": "SID=x"})
    assert res.ok is False
    assert "限流" in res.message


def test_parse_channel_rss_extracts_metrics_and_published():
    rows = yt._parse_channel_rss(_SAMPLE_RSS)
    row = rows["VID123"]
    assert row["published_at"] == "2026-12-01T10:00:00+00:00"
    assert row["cover_url"] == "https://i.ytimg.com/vi/VID123/hq.jpg"
    assert row["play"] == 1234
    assert row["like"] == 45


@pytest.mark.asyncio
async def test_youtube_fetch_source_maps_channel_videos(monkeypatch):
    from app.modules import get_adapter

    calls = []

    async def fake_extract(url, **kwargs):
        calls.append((url, kwargs))
        return {
            "channel_id": "UC123",
            "channel": "Chan Name",
            "channel_url": "https://www.youtube.com/channel/UC123",
            "entries": [
                {
                    "id": "VID123",
                    "title": "Hello Rust",
                    "channel_id": "UC123",
                    "channel": "Chan Name",
                    "url": "https://www.youtube.com/watch?v=VID123",
                    "duration": 125,
                    "thumbnails": [
                        {"url": "https://i.ytimg.com/small.jpg", "width": 120},
                        {"url": "https://i.ytimg.com/big.jpg", "width": 1280},
                    ],
                },
                {
                    "id": "VID999",
                    "title": "Second",
                    "channel_id": "UC123",
                    "channel": "Chan Name",
                    "url": "https://www.youtube.com/watch?v=VID999",
                    "duration": 0,
                    "thumbnails": [],
                },
            ],
        }

    async def fake_rss(channel_id, cookie=""):
        assert channel_id == "UC123"
        return {
            "VID123": {
                "published_at": "2026-12-01T10:00:00+00:00",
                "cover_url": "https://i.ytimg.com/vi/VID123/hq.jpg",
                "play": 1234,
                "like": 45,
            }
        }

    monkeypatch.setattr(yt.ytdlp_util, "extract", fake_extract)
    monkeypatch.setattr(yt, "fetch_channel_rss", fake_rss)

    items = await get_adapter("youtube").fetch_source(
        {"cookie": "SID=x"}, "creator", "UC123", 2
    )
    assert len(items) == 2
    assert calls[0][0] == "https://www.youtube.com/channel/UC123/videos"
    assert calls[0][1]["platform"] == "youtube"
    assert calls[0][1]["limit"] == 2

    first = items[0]
    assert first["external_id"] == "VID123"
    assert first["content_type"] == "video"
    assert first["title"] == "Hello Rust"
    assert first["author_id"] == "UC123"
    assert first["author_name"] == "Chan Name"
    assert first["url"] == "https://www.youtube.com/watch?v=VID123"
    assert first["cover_url"] == "https://i.ytimg.com/vi/VID123/hq.jpg"
    assert first["published_at"] == "2026-12-01T10:00:00+00:00"
    assert first["duration_sec"] == 125
    assert first["metrics"] == {"play": 1234, "like": 45}
    assert first["extra"]["channel_id"] == "UC123"

    second = items[1]
    assert second["cover_url"] == "https://i.ytimg.com/vi/VID999/hqdefault.jpg"
    assert second["metrics"] == {}
    assert second["duration_sec"] is None


@pytest.mark.asyncio
async def test_youtube_fetch_source_rejects_unknown_source_type(monkeypatch):
    from app.modules import get_adapter

    items = await get_adapter("youtube").fetch_source(
        {"cookie": "SID=x"}, "favorite", "x", 5
    )
    assert items == []


def test_channel_url_variants():
    assert yt._channel_url("@Google") == "https://www.youtube.com/@Google/videos"
    assert yt._channel_url("UC123") == "https://www.youtube.com/channel/UC123/videos"
    assert yt._channel_url("Google") == "https://www.youtube.com/@Google/videos"
    assert yt._channel_url("https://www.youtube.com/@x") == "https://www.youtube.com/@x"


@pytest.mark.asyncio
async def test_youtube_search_maps_ytsearch_entries(monkeypatch):
    seen = {}

    async def fake_extract(url, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return {
            "entries": [
                {
                    "id": "VID123",
                    "title": "Hello Rust",
                    "channel_id": "UC123",
                    "channel": "Chan Name",
                    "channel_url": "https://www.youtube.com/channel/UC123",
                    "url": "https://www.youtube.com/watch?v=VID123",
                    "view_count": 77,
                    "duration": 60,
                    "thumbnails": [],
                }
            ]
        }

    monkeypatch.setattr(yt.ytdlp_util, "extract", fake_extract)
    items = await yt.search_youtube("rust tutorial", "", 5, "popular")
    assert seen["url"] == "ytsearch5:rust tutorial"
    assert seen["kwargs"]["cookie"] == ""
    assert len(items) == 1
    assert items[0]["external_id"] == "VID123"
    assert items[0]["metrics"] == {"play": 77}


@pytest.mark.asyncio
async def test_youtube_list_followings_maps_channels(monkeypatch):
    from app.modules import get_adapter

    async def fake_extract(url, **kwargs):
        assert url == "https://www.youtube.com/feed/channels"
        return {
            "entries": [
                {
                    "channel_id": "UCabc",
                    "channel": "ABC",
                    "title": "ABC",
                    "url": "https://www.youtube.com/channel/UCabc",
                    "thumbnails": [{"url": "https://i/a.jpg", "width": 88}],
                    "channel_follower_count": 12345,
                },
                {"title": "Broken entry without id"},
            ]
        }

    monkeypatch.setattr(yt.ytdlp_util, "extract", fake_extract)
    items = await get_adapter("youtube").list_followings({"cookie": "SID=x"}, limit=None)
    assert len(items) == 1
    row = items[0]
    assert row["author_id"] == "UCabc"
    assert row["author_name"] == "ABC"
    assert row["follower_count"] == 12345
    assert row["avatar"] == "https://i/a.jpg"
    assert row["home_url"] == "https://www.youtube.com/channel/UCabc"


@pytest.mark.asyncio
async def test_youtube_list_followings_requires_cookie():
    from app.modules import get_adapter
    from app.modules.platform_http import PlatformError

    with pytest.raises(PlatformError):
        await get_adapter("youtube").list_followings({"cookie": ""})


def test_parse_subscriber_text_supports_locales_and_units():
    assert yt._parse_subscriber_text("5.31亿位订阅者、1023 个视频") == 531_000_000
    assert yt._parse_subscriber_text("7.73万位订阅者") == 77_300
    assert yt._parse_subscriber_text("1.2K subscribers") == 1_200
    assert yt._parse_subscriber_text("3,400 Subscribers") == 3_400
    assert yt._parse_subscriber_text("暂无数据") == 0


@pytest.mark.asyncio
async def test_youtube_fetch_follower_count_reads_channel_page_label(monkeypatch):
    from app.modules import get_adapter

    class Resp:
        status_code = 200
        text = '{"accessibilityLabel":"1.5万位订阅者、10 个视频"}'

    class Client:
        async def get(self, target, **kwargs):
            assert target == "https://www.youtube.com/channel/UC123/videos"
            return Resp()

    @contextlib.asynccontextmanager
    async def fake_http(platform, **kwargs):
        assert platform == "youtube"
        assert "Cookie" in (kwargs.get("headers") or {})
        yield Client()

    monkeypatch.setattr(yt.rate_limit, "http_client", fake_http)
    assert await get_adapter("youtube").fetch_follower_count({"cookie": "SID=x"}, "UC123") == 15_000


@pytest.mark.asyncio
async def test_youtube_fetch_follower_count_returns_zero_on_failure(monkeypatch):
    from app.modules import get_adapter

    class Resp:
        status_code = 403
        text = ""

    class Client:
        async def get(self, target, **kwargs):
            return Resp()

    @contextlib.asynccontextmanager
    async def fake_http(platform, **kwargs):
        yield Client()

    monkeypatch.setattr(yt.rate_limit, "http_client", fake_http)
    assert await get_adapter("youtube").fetch_follower_count({"cookie": "SID=x"}, "UC123") == 0


@pytest.mark.asyncio
async def test_youtube_metrics_refresh_uses_channel_rss(monkeypatch):
    from app.modules import content_metrics

    async def fake_rss(channel_id, cookie=""):
        assert channel_id == "UC123"
        return {"VID123": {"play": 555, "like": 66}}

    monkeypatch.setattr(yt, "fetch_channel_rss", fake_rss)
    metrics = await content_metrics.fetch_metrics(
        "youtube", "VID123", "SID=x", {"channel_id": "UC123"}
    )
    assert metrics == {"play": 555, "like": 66}
    # 没有 channel_id 时无法从 RSS 定位，返回 None（不误报）
    assert await content_metrics.fetch_metrics("youtube", "VID123", "SID=x", {}) is None


@pytest.mark.asyncio
async def test_crawler_search_allows_youtube_without_cookie(monkeypatch):
    from app.modules import crawler
    from app.modules.crawler import client as crawler_client

    async def fake_search_youtube(keyword, cookie, limit, sort):
        assert keyword == "rust"
        assert cookie == ""
        return [
            {
                "external_id": "VID1",
                "content_type": "video",
                "title": "t",
                "author_id": "UC1",
                "author_name": "c",
                "url": "https://www.youtube.com/watch?v=VID1",
            }
        ]

    monkeypatch.setitem(crawler_client._SEARCHERS, "youtube", fake_search_youtube)
    items = await crawler.search(
        platform="youtube", keyword="rust", cookie="", limit=3, sort="popular"
    )
    assert [i["external_id"] for i in items] == ["VID1"]


@pytest.mark.asyncio
async def test_youtube_download_handler_uses_ytdlp_with_platform(session, monkeypatch):
    from app.core.crypto import encrypt_credential
    from app.models import AccountCredential, ContentItem, MediaAsset, PlatformAccount, StorageRoot
    from app.modules.media_download import DownloadResult
    from app.workers import handlers

    acc = PlatformAccount(platform="youtube", display_name="yt", status="active")
    session.add(acc)
    session.commit()
    session.add(
        AccountCredential(
            account_id=acc.id, ciphertext=encrypt_credential({"cookie": "SID=yt-cookie"})
        )
    )
    root = StorageRoot(name="r", path="/tmp/yt-dltest")
    session.add(root)
    session.commit()
    content = ContentItem(
        account_id=acc.id,
        platform="youtube",
        external_id="VID123",
        title="Hello",
        url="https://www.youtube.com/watch?v=VID123",
        author_name="Chan",
        content_type="video",
    )
    session.add(content)
    session.commit()
    asset = MediaAsset(content_id=content.id, storage_root_id=root.id, download_status="pending")
    session.add(asset)
    session.commit()

    seen = {}

    async def fake_download(url, out_dir, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return DownloadResult(ok=True, video_file="VID123.mp4")

    monkeypatch.setattr(handlers.media_download, "download", fake_download)
    await handlers.handle_download(session, {"asset_id": asset.id})
    assert seen["url"] == "https://www.youtube.com/watch?v=VID123"
    assert seen["kwargs"]["platform"] == "youtube"
    assert "SID=yt-cookie" in seen["kwargs"]["cookie"]
