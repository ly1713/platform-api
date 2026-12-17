"""X（Twitter）平台接入离线测试：凭证解析、体检、账号池错误翻译、推文映射、搜索/书签/关注/指标。"""

import base64
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.modules import x as xm
from app.modules.platform_http import (
    PlatformApiError,
    PlatformAuthError,
    PlatformError,
    PlatformRateLimitError,
)

from twscrape.models import (
    Media,
    MediaAnimated,
    MediaPhoto,
    MediaVideo,
    MediaVideoVariant,
)

_COOKIE = "auth_token=aaa; ct0=bbb; twid=u%3D12345"


# ---------------------------------------------------------------- 假对象


class _FakeTmp:
    def __init__(self):
        self.name = "/tmp/x-fake-session"
        self.cleaned = False

    def cleanup(self):
        self.cleaned = True


class _FakePool:
    def __init__(self, account):
        self.account = account

    async def get(self, username):
        return self.account


def _make_session(api, *, active=True, error_msg=None, locks=None):
    account = SimpleNamespace(active=active, error_msg=error_msg, locks=locks or {})
    return SimpleNamespace(
        tmp=_FakeTmp(),
        pool=_FakePool(account),
        api=api,
        username="x_fake",
    )


def _patch_session(monkeypatch, api, **account):
    session = _make_session(api, **account)

    async def fake_open(cookie):
        return session

    monkeypatch.setattr(xm, "_open_session", fake_open)
    return session


def _user(uid=42, username="alice", displayname="Alice", followers=100):
    return SimpleNamespace(
        id=uid,
        username=username,
        displayname=displayname,
        profileImageUrl="https://pbs/a.jpg",
        url=f"https://x.com/{username}",
        rawDescription="bio",
        verified=True,
        blue=False,
        followersCount=followers,
        favouritesCount=7,
        friendsCount=3,
        statusesCount=9,
    )


def _tweet(
    *,
    tid="1001",
    text="hello world",
    media=None,
    user=None,
    retweeted=None,
    date=None,
    article=None,
):
    author = user or _user()
    return SimpleNamespace(
        id=int(tid),
        id_str=str(tid),
        url=f"https://x.com/{author.username}/status/{tid}",
        date=date or datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        user=author,
        rawContent=text,
        replyCount=5,
        retweetCount=3,
        quoteCount=2,
        likeCount=10,
        bookmarkedCount=7,
        viewCount=1000,
        media=media if media is not None else Media(),
        retweetedTweet=retweeted,
        article=article,
    )


# ---------------------------------------------------------------- 能力与凭证


def test_capability_manifest_for_x():
    from app.domain.capabilities import capability_for

    cap = capability_for("x")
    assert cap is not None
    assert cap.label == "X"
    assert set(cap.source_types) == {"creator", "favorite"}
    assert cap.keyword_crawl is True
    assert cap.follow_import is True
    assert cap.comments is False
    assert set(cap.download_qualities) == {"best", "1080", "720", "audio"}
    assert set(cap.metrics) == {"play", "like", "comment", "favorite", "share"}


def test_x_adapter_registered_with_cookie_credential():
    from app.modules import get_adapter

    adapter = get_adapter("x")
    assert adapter.platform == "x"
    assert adapter.credential_kind == "cookie"
    assert adapter.supports_qr is False
    assert adapter.singleton_sync_sources == ("favorite",)
    assert [f["key"] for f in adapter.credential_fields] == ["cookie"]


def test_telemetry_is_disabled_before_twscrape_use():
    assert os.environ.get("TWS_TELEMETRY") == "0"
    assert os.environ.get("DO_NOT_TRACK") == "1"


def test_parse_manual_input_accepts_header_json_and_base64_export():
    from app.modules import get_adapter

    adapter = get_adapter("x")
    assert adapter.parse_manual_input({"cookie": f"  {_COOKIE}  "}) == {
        "cookie": _COOKIE,
        "external_id": "12345",
    }

    as_json = json.dumps({"auth_token": "a", "ct0": "c", "twid": "u%3D987"})
    parsed = adapter.parse_manual_input({"cookie": as_json})
    assert parsed == {"cookie": as_json, "external_id": "987"}

    export = {
        "cookies": [
            {"name": "auth_token", "value": "a"},
            {"name": "ct0", "value": "c"},
        ]
    }
    as_b64 = base64.b64encode(json.dumps(export).encode()).decode()
    assert adapter.parse_manual_input({"cookie": as_b64}) == {"cookie": as_b64}


def test_parse_manual_input_rejects_missing_auth_cookies():
    from app.modules import get_adapter

    adapter = get_adapter("x")
    with pytest.raises(ValueError, match="auth_token"):
        adapter.parse_manual_input({"cookie": "auth_token=only"})
    with pytest.raises(ValueError, match="ct0"):
        adapter.parse_manual_input({"cookie": "ct0=only"})
    with pytest.raises(ValueError):
        adapter.parse_manual_input({"cookie": "   "})
    with pytest.raises(ValueError):
        adapter.parse_manual_input({"cookie": "garbage-without-equals"})


def test_uid_from_twid_cookie_variants():
    assert xm._uid_from_cookies({"twid": "u%3D555"}) == "555"
    assert xm._uid_from_cookies({"twid": "u=777"}) == "777"
    assert xm._uid_from_cookies({"twid": "v=1&u=888"}) == "888"
    assert xm._uid_from_cookies({}) == ""


# ---------------------------------------------------------------- 会话与错误翻译


@pytest.mark.asyncio
async def test_call_uses_ephemeral_twscrape_pool_and_cleans_up():
    seen = {}

    async def fn(session):
        seen["username"] = session.username
        seen["tmp_dir"] = session.tmp.name
        assert session.username.startswith("x_")
        account = await session.pool.get(session.username)
        assert account.active is True
        assert os.path.exists(os.path.join(session.tmp.name, "accounts.db"))
        return "ok"

    assert await xm._call(_COOKIE, fn) == "ok"
    assert not os.path.exists(seen["tmp_dir"])


@pytest.mark.asyncio
async def test_call_rejects_cookie_without_required_keys():
    async def fn(session):  # pragma: no cover - 不应执行
        raise AssertionError("should not run")

    with pytest.raises(PlatformAuthError, match="auth_token"):
        await xm._call("auth_token=only", fn)


@pytest.mark.asyncio
async def test_call_translates_twscrape_errors(monkeypatch):
    import twscrape

    cases = [
        (
            twscrape.ApiError(
                "API error: (88) Rate limit exceeded",
                ["(88) Rate limit exceeded"],
            ),
            PlatformRateLimitError,
        ),
        (twscrape.GqlFeaturesOutdatedError("features outdated"), PlatformApiError),
        (twscrape.AbortReqError("Blocked by Cloudflare: 403"), PlatformRateLimitError),
        (twscrape.AbortReqError("(32) Could not authenticate you"), PlatformAuthError),
        (twscrape.XClIdParseError("parse failed"), PlatformError),
        (twscrape.NoAccountError("No account available"), PlatformAuthError),
        (RuntimeError("unexpected boom"), PlatformError),
    ]
    for exc, expected in cases:
        session = _make_session(SimpleNamespace())

        async def fake_open(cookie, s=session):
            return s

        monkeypatch.setattr(xm, "_open_session", fake_open)

        async def fn(s, e=exc):
            raise e

        with pytest.raises(expected):
            await xm._call(_COOKIE, fn)


@pytest.mark.asyncio
async def test_call_swallows_empty_result_into_auth_error_when_pool_inactive(monkeypatch):
    """twscrape 把认证失效吞成空结果：正常返回也要回读账号池判断。"""
    _patch_session(monkeypatch, SimpleNamespace(), active=False, error_msg="(32) expired")

    async def fn(session):
        return []

    with pytest.raises(PlatformAuthError, match="登录态无效"):
        await xm._call(_COOKIE, fn)


@pytest.mark.asyncio
async def test_call_swallows_empty_result_into_rate_limit_when_locked(monkeypatch):
    _patch_session(
        monkeypatch,
        SimpleNamespace(),
        active=True,
        locks={"SearchTimeline": datetime.now(timezone.utc) + timedelta(minutes=5)},
    )

    async def fn(session):
        return []

    with pytest.raises(PlatformRateLimitError, match="限流"):
        await xm._call(_COOKIE, fn)


# ---------------------------------------------------------------- 体检


@pytest.mark.asyncio
async def test_check_ok_returns_identity_from_twid(monkeypatch):
    from app.modules import get_adapter

    api = SimpleNamespace()

    async def user_by_id(uid):
        assert uid == 12345
        return SimpleNamespace(id=12345, displayname="Alice", username="alice")

    api.user_by_id = user_by_id
    _patch_session(monkeypatch, api)
    res = await get_adapter("x").check({"cookie": _COOKIE})
    assert res.ok is True
    assert res.external_id == "12345"
    assert res.display_name == "Alice"


@pytest.mark.asyncio
async def test_check_without_twid_probes_bookmarks(monkeypatch):
    from app.modules import get_adapter

    called = {"bookmarks": False}
    api = SimpleNamespace()

    async def bookmarks(limit=-1):
        called["bookmarks"] = True
        if False:  # pragma: no cover
            yield None

    api.bookmarks = bookmarks
    _patch_session(monkeypatch, api)
    res = await get_adapter("x").check({"cookie": "auth_token=a; ct0=c"})
    assert res.ok is True
    assert called["bookmarks"] is True


@pytest.mark.asyncio
async def test_check_reports_auth_failure_when_pool_inactive(monkeypatch):
    from app.modules import get_adapter

    api = SimpleNamespace()

    async def user_by_id(uid):
        return None

    api.user_by_id = user_by_id
    _patch_session(monkeypatch, api, active=False, error_msg="(32) Could not authenticate you")
    res = await get_adapter("x").check({"cookie": _COOKIE})
    assert res.ok is False
    assert "登录态无效" in res.message


@pytest.mark.asyncio
async def test_check_reports_rate_limit_when_locked(monkeypatch):
    from app.modules import get_adapter

    api = SimpleNamespace()

    async def user_by_id(uid):
        return SimpleNamespace(id=12345, displayname="Alice", username="alice")

    api.user_by_id = user_by_id
    _patch_session(
        monkeypatch,
        api,
        active=True,
        locks={"UserByRestId": datetime.now(timezone.utc) + timedelta(minutes=5)},
    )
    res = await get_adapter("x").check({"cookie": _COOKIE})
    assert res.ok is False
    assert "限流" in res.message


@pytest.mark.asyncio
async def test_check_rejects_bad_cookie_without_network():
    from app.modules import get_adapter

    res = await get_adapter("x").check({"cookie": "auth_token=only"})
    assert res.ok is False
    assert "auth_token" in res.message


# ---------------------------------------------------------------- 推文映射


def test_tweet_to_item_maps_video():
    variants = [
        MediaVideoVariant(contentType="video/mp4", bitrate=832000, url="https://v/1.mp4"),
        MediaVideoVariant(contentType="video/mp4", bitrate=2176000, url="https://v/2.mp4"),
        MediaVideoVariant(contentType="application/x-mpegURL", bitrate=99, url="https://v/x.m3u8"),
    ]
    video = MediaVideo(
        thumbnailUrl="https://pbs/thumb.jpg", variants=variants, duration=12400
    )
    item = xm._tweet_to_item(_tweet(media=Media(videos=[video])))
    assert item["external_id"] == "1001"
    assert item["content_type"] == "video"
    assert item["title"] == "hello world"
    assert item["author_id"] == "42"
    assert item["author_name"] == "Alice"
    assert item["url"] == "https://x.com/alice/status/1001"
    assert item["cover_url"] == "https://pbs/thumb.jpg"
    assert item["published_at"] == "2026-12-01T10:00:00+00:00"
    assert item["duration_sec"] == 12
    assert item["metrics"] == {
        "play": 1000,
        "like": 10,
        "comment": 5,
        "favorite": 7,
        "share": 5,
    }
    assert item["extra"] == {"username": "alice", "download_url": "https://v/2.mp4"}


def test_tweet_to_item_maps_photo_text_and_animated():
    photo_media = Media(photos=[MediaPhoto(url="https://pbs/1.jpg")])
    photo_item = xm._tweet_to_item(_tweet(media=photo_media, text="a photo"))
    assert photo_item["content_type"] == "image"
    assert photo_item["cover_url"] == "https://pbs/1.jpg"
    assert "download_url" not in photo_item["extra"]
    assert photo_item["duration_sec"] is None

    text_item = xm._tweet_to_item(_tweet(text="  just \n text  "))
    assert text_item["content_type"] == "article"
    assert text_item["title"] == "just text"
    assert text_item["cover_url"] == ""

    gif = MediaAnimated(thumbnailUrl="https://pbs/gif.jpg", videoUrl="https://v/gif.mp4")
    gif_item = xm._tweet_to_item(_tweet(media=Media(animated=[gif])))
    assert gif_item["content_type"] == "video"
    assert gif_item["cover_url"] == "https://pbs/gif.jpg"
    assert gif_item["extra"]["download_url"] == "https://v/gif.mp4"
    assert gif_item["duration_sec"] is None


def test_tweet_to_item_uses_article_title_and_fallback_title():
    article = SimpleNamespace(title="Long form title")
    item = xm._tweet_to_item(_tweet(text="", article=article))
    assert item["content_type"] == "article"
    assert item["title"] == "Long form title"

    fallback = xm._tweet_to_item(_tweet(text="", user=_user(username="", displayname="")))
    assert fallback["title"] == "@42 的推文"


def test_tweet_to_item_unwraps_retweet_to_original_tweet():
    original = _tweet(
        tid="2002",
        text="original",
        user=_user(uid=77, username="bob", displayname="Bob"),
    )
    outer = _tweet(tid="3003", text="RT @bob: original")
    outer.retweetedTweet = original
    item = xm._tweet_to_item(outer)
    assert item["external_id"] == "2002"
    assert item["author_id"] == "77"
    assert item["author_name"] == "Bob"
    assert item["url"] == "https://x.com/bob/status/2002"
    assert item["title"] == "original"


# ---------------------------------------------------------------- 搜索 / 来源 / 关注


@pytest.mark.asyncio
async def test_search_x_maps_sort_to_product(monkeypatch):
    calls = []
    api = SimpleNamespace()

    async def search(q, limit=-1, kv=None):
        calls.append((q, limit, kv))
        yield _tweet(tid="55")

    api.search = search
    _patch_session(monkeypatch, api)
    items = await xm.search_x("rust", _COOKIE, 5, "popular")
    assert calls == [("rust", 5, {"product": "Top"})]
    assert [i["external_id"] for i in items] == ["55"]
    await xm.search_x("rust", _COOKIE, 3, "latest")
    assert calls[1] == ("rust", 3, {"product": "Latest"})


@pytest.mark.asyncio
async def test_search_x_requires_cookie():
    with pytest.raises(PlatformAuthError):
        await xm.search_x("rust", "", 5, "latest")


@pytest.mark.asyncio
async def test_crawler_search_x_requires_cookie():
    from app.modules import crawler

    with pytest.raises(PlatformAuthError):
        await crawler.search(platform="x", keyword="rust", cookie="", limit=5)


@pytest.mark.asyncio
async def test_fetch_source_creator_resolves_handle(monkeypatch):
    from app.modules import get_adapter

    seen = {}
    api = SimpleNamespace()

    async def user_by_login(login):
        seen["login"] = login
        return SimpleNamespace(id=999, username=login)

    async def user_tweets(uid, limit=-1):
        seen["uid"] = uid
        seen["limit"] = limit
        yield _tweet(tid="700", user=_user(uid=999, username="mkbhd", displayname="MKBHD"))

    api.user_by_login = user_by_login
    api.user_tweets = user_tweets
    _patch_session(monkeypatch, api)
    items = await get_adapter("x").fetch_source(
        {"cookie": _COOKIE}, "creator", "@mkbhd", 7
    )
    assert seen == {"login": "mkbhd", "uid": 999, "limit": 7}
    assert [i["external_id"] for i in items] == ["700"]


@pytest.mark.asyncio
async def test_fetch_source_creator_numeric_uid(monkeypatch):
    from app.modules import get_adapter

    seen = {}
    api = SimpleNamespace()

    async def user_by_id(uid):
        seen["uid"] = uid
        return SimpleNamespace(id=uid, username="someone")

    async def user_tweets(uid, limit=-1):
        yield _tweet(tid="701", user=_user(uid=uid, username="someone", displayname="S"))

    api.user_by_id = user_by_id
    api.user_tweets = user_tweets
    _patch_session(monkeypatch, api)
    items = await get_adapter("x").fetch_source({"cookie": _COOKIE}, "creator", "123", 5)
    assert seen["uid"] == 123
    assert items[0]["author_id"] == "123"


@pytest.mark.asyncio
async def test_fetch_source_creator_missing_user_raises_platform_error(monkeypatch):
    from app.modules import get_adapter

    api = SimpleNamespace()

    async def user_by_login(login):
        return None

    api.user_by_login = user_by_login
    _patch_session(monkeypatch, api)
    with pytest.raises(PlatformError, match="找不到 X 用户"):
        await get_adapter("x").fetch_source({"cookie": _COOKIE}, "creator", "ghost", 5)


@pytest.mark.asyncio
async def test_fetch_source_favorite_uses_bookmarks_and_list_sources(monkeypatch):
    from app.modules import get_adapter

    seen = {}
    api = SimpleNamespace()

    async def bookmarks(limit=-1):
        seen["limit"] = limit
        yield _tweet(tid="800")

    api.bookmarks = bookmarks
    _patch_session(monkeypatch, api)
    adapter = get_adapter("x")
    items = await adapter.fetch_source({"cookie": _COOKIE}, "favorite", "bookmarks", 9)
    assert seen["limit"] == 9
    assert [i["external_id"] for i in items] == ["800"]
    assert await adapter.list_sources({"cookie": _COOKIE}, "favorite") == [
        {"remote_id": "bookmarks", "title": "我的书签"}
    ]
    assert await adapter.list_sources({"cookie": _COOKIE}, "creator") == []


@pytest.mark.asyncio
async def test_fetch_source_unknown_type_returns_empty_without_session(monkeypatch):
    from app.modules import get_adapter

    async def fail_open(cookie):  # pragma: no cover
        raise AssertionError("不应打开会话")

    monkeypatch.setattr(xm, "_open_session", fail_open)
    assert await get_adapter("x").fetch_source({"cookie": ""}, "watch_later", "x", 5) == []


@pytest.mark.asyncio
async def test_list_followings_maps_users_and_requires_twid(monkeypatch):
    from app.modules import get_adapter

    api = SimpleNamespace()

    async def following(uid, limit=-1):
        assert uid == 12345
        assert limit == -1
        yield _user(uid=5, username="bob", displayname="Bob", followers=321)
        yield SimpleNamespace(id=6, username="", displayname="", profileImageUrl="",
                              url="", rawDescription="", verified=False, blue=False,
                              followersCount=0, favouritesCount=0, friendsCount=0,
                              statusesCount=0)

    api.following = following
    _patch_session(monkeypatch, api)
    adapter = get_adapter("x")
    items = await adapter.list_followings({"cookie": _COOKIE}, limit=None)
    assert [row["author_id"] for row in items] == ["5", "6"]
    row = items[0]
    assert row["author_name"] == "Bob"
    assert row["avatar"] == "https://pbs/a.jpg"
    assert row["home_url"] == "https://x.com/bob"
    assert row["signature"] == "bio"
    assert row["verified"] is True
    assert row["follower_count"] == 321
    assert row["like_count"] == 7
    assert row["raw"]["screen_name"] == "bob"

    with pytest.raises(PlatformAuthError, match="twid"):
        await adapter.list_followings({"cookie": "auth_token=a; ct0=b"})


@pytest.mark.asyncio
async def test_list_followings_respects_limit(monkeypatch):
    from app.modules import get_adapter

    ids = iter(range(10))
    api = SimpleNamespace()

    async def following(uid, limit=-1):
        assert limit == 2
        for _ in range(5):
            n = next(ids)
            yield _user(uid=n, username=f"u{n}")

    api.following = following
    _patch_session(monkeypatch, api)
    items = await get_adapter("x").list_followings({"cookie": _COOKIE}, limit=2)
    assert len(items) == 2


@pytest.mark.asyncio
async def test_fetch_follower_count_by_handle_and_failure_returns_zero(monkeypatch):
    from app.modules import get_adapter

    api = SimpleNamespace()

    async def user_by_login(login):
        assert login == "bob"
        return SimpleNamespace(followersCount=888)

    api.user_by_login = user_by_login
    _patch_session(monkeypatch, api)
    adapter = get_adapter("x")
    assert await adapter.fetch_follower_count({"cookie": _COOKIE}, "bob") == 888

    _patch_session(monkeypatch, api, active=False, error_msg="(32) expired")
    assert await adapter.fetch_follower_count({"cookie": _COOKIE}, "bob") == 0


# ---------------------------------------------------------------- 指标


@pytest.mark.asyncio
async def test_metrics_refresh_uses_tweet_details(monkeypatch):
    from app.modules import content_metrics

    api = SimpleNamespace()

    async def tweet_details(twid):
        assert twid == 1001
        return _tweet(tid="1001")

    api.tweet_details = tweet_details
    _patch_session(monkeypatch, api)
    metrics = await content_metrics.fetch_metrics("x", "1001", _COOKIE, {})
    assert metrics == {
        "play": 1000,
        "like": 10,
        "comment": 5,
        "favorite": 7,
        "share": 5,
    }
    assert await content_metrics.fetch_metrics("x", "1001", "", {}) is None
    assert await content_metrics.fetch_metrics("x", "not-a-number", _COOKIE, {}) is None
