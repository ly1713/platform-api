"""Reddit 平台接入离线测试：OAuth token、体检、条目映射、分页、搜索/关注/指标。"""

import contextlib

import pytest

from app.modules import reddit as rd
from app.modules.platform_http import (
    PlatformApiError,
    PlatformAuthError,
    PlatformError,
    PlatformRateLimitError,
)

_CRED = {
    "client_id": "cid123",
    "client_secret": "secret123",
    "username": "alice",
    "password": "pw123",
    "user_agent": "xsai-platform/1.0 (by /u/alice)",
}


@pytest.fixture(autouse=True)
def _clear_token_cache():
    rd.reset_token_cache()
    yield
    rd.reset_token_cache()


# ---------------------------------------------------------------- 假 HTTP


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeRedditHttp:
    """可编排的假 HTTP 客户端：记录每次请求，按 (method, url 后缀) 返回预设响应。"""

    def __init__(self):
        self.token_calls = 0
        self.get_calls = []
        self.posts = []
        self.headers_seen = []
        self.token_responses = []
        self.get_responses = []

    async def post(self, url, data=None, auth=None, **kwargs):
        self.posts.append({"url": url, "data": data, "auth": auth})
        self.token_calls += 1
        if not self.token_responses:
            return _Resp(200, {"access_token": "tok1", "token_type": "bearer", "expires_in": 86400})
        nxt = self.token_responses.pop(0)
        return nxt if isinstance(nxt, _Resp) else _Resp(**nxt)

    async def get(self, url, params=None, **kwargs):
        self.get_calls.append({"url": url, "params": params})
        if not self.get_responses:
            return _Resp(200, {"data": {"children": [], "after": None}})
        nxt = self.get_responses.pop(0)
        return nxt if isinstance(nxt, _Resp) else _Resp(**nxt)


def _patch_http(monkeypatch, fake):
    @contextlib.asynccontextmanager
    async def fake_http(platform, **kwargs):
        assert platform == "reddit"
        fake.headers_seen.append(kwargs.get("headers") or {})
        yield fake

    monkeypatch.setattr(rd.rate_limit, "http_client", fake_http)
    return fake


def _post(**overrides):
    base = {
        "id": "abc123",
        "name": "t3_abc123",
        "title": "Hello Reddit",
        "author": "bob",
        "subreddit": "rust",
        "permalink": "/r/rust/comments/abc123/hello_reddit/",
        "url": "https://www.reddit.com/r/rust/comments/abc123/hello_reddit/",
        "created_utc": 1764554400.0,
        "score": 42,
        "num_comments": 7,
        "is_video": False,
        "is_self": True,
        "selftext": "",
        "thumbnail": "self",
        "post_hint": "",
        "preview": None,
        "media": None,
        "url_overridden_by_dest": None,
    }
    base.update(overrides)
    return base


def _listing(posts, after=None):
    children = [{"kind": "t3", "data": p} for p in posts]
    return {"data": {"children": children, "after": after}}


# ---------------------------------------------------------------- 能力与凭证


def test_capability_manifest_for_reddit():
    from app.domain.capabilities import capability_for

    cap = capability_for("reddit")
    assert cap is not None
    assert cap.label == "Reddit"
    assert set(cap.source_types) == {"creator", "favorite"}
    assert cap.keyword_crawl is True
    assert cap.comments is False
    assert cap.follow_import is True
    assert set(cap.download_qualities) == {"best", "1080", "720", "audio"}
    assert set(cap.metrics) == {"like", "comment"}


def test_reddit_adapter_registered_with_oauth_fields():
    from app.modules import get_adapter

    adapter = get_adapter("reddit")
    assert adapter.platform == "reddit"
    assert adapter.label == "Reddit"
    assert adapter.supports_qr is False
    assert adapter.singleton_sync_sources == ("favorite",)
    keys = [f["key"] for f in adapter.credential_fields]
    assert keys == ["client_id", "client_secret", "username", "password", "user_agent"]


def test_parse_manual_input_validates_and_defaults_user_agent():
    from app.modules import get_adapter

    adapter = get_adapter("reddit")
    parsed = adapter.parse_manual_input(
        {
            "client_id": " cid ",
            "client_secret": "sec",
            "username": " alice ",
            "password": "pw",
        }
    )
    assert parsed == {
        "client_id": "cid",
        "client_secret": "sec",
        "username": "alice",
        "password": "pw",
        "user_agent": "xsai-platform/1.0 (by /u/alice)",
    }
    explicit = adapter.parse_manual_input({**_CRED, "user_agent": "my-agent/2.0"})
    assert explicit["user_agent"] == "my-agent/2.0"

    with pytest.raises(ValueError, match="client_secret"):
        adapter.parse_manual_input({"client_id": "cid", "username": "alice", "password": "pw"})
    with pytest.raises(ValueError, match="password"):
        adapter.parse_manual_input({"client_id": "cid", "client_secret": "s", "username": "a"})


def test_require_credential_rejects_incomplete_with_auth_error():
    with pytest.raises(PlatformAuthError, match="client_id"):
        rd._require_credential({"username": "alice"})


def test_resolve_external_id_uses_reddit_username():
    import asyncio

    from app.services.account_identity import resolve_external_id

    assert asyncio.run(resolve_external_id("reddit", dict(_CRED))) == "alice"


def test_create_reddit_account_binds_username_identity(client):
    body = {
        "platform": "reddit",
        "display_name": "Reddit",
        "credential": _CRED,
        "skip_check": True,
    }
    resp = client.post("/api/accounts", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["platform"] == "reddit"
    assert data["external_id"] == "alice"

    # 同一份凭证重复录入按 username 去重更新，不新建账号
    resp2 = client.post("/api/accounts", json=body)
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["id"] == data["id"]


# ---------------------------------------------------------------- OAuth 与体检


@pytest.mark.asyncio
async def test_check_online_fetches_token_and_caches_it(monkeypatch):
    from app.modules import get_adapter

    fake = _patch_http(monkeypatch, _FakeRedditHttp())
    fake.get_responses = [_Resp(200, {"name": "alice", "id": "u1"})]
    adapter = get_adapter("reddit")

    res = await adapter.check(_CRED)
    assert res.ok is True
    assert res.external_id == "alice"
    assert res.display_name == "alice"

    assert fake.token_calls == 1
    post = fake.posts[0]
    assert post["url"] == "https://www.reddit.com/api/v1/access_token"
    assert post["auth"] == ("cid123", "secret123")
    assert post["data"]["grant_type"] == "password"
    assert post["data"]["username"] == "alice"
    assert post["data"]["password"] == "pw123"
    assert fake.get_calls[0]["url"] == "https://oauth.reddit.com/api/v1/me"
    assert fake.headers_seen[0]["User-Agent"] == _CRED["user_agent"]
    assert fake.headers_seen[1]["Authorization"] == "Bearer tok1"

    # 第二次调用命中缓存，不再打 token 接口
    fake.get_responses = [_Resp(200, {"name": "alice"})]
    res2 = await adapter.check(_CRED)
    assert res2.ok is True
    assert fake.token_calls == 1


@pytest.mark.asyncio
async def test_check_reports_invalid_grant(monkeypatch):
    from app.modules import get_adapter

    fake = _patch_http(monkeypatch, _FakeRedditHttp())
    fake.token_responses = [_Resp(401, {"error": "invalid_grant"})]
    res = await get_adapter("reddit").check(_CRED)
    assert res.ok is False
    assert "凭证无效" in res.message


@pytest.mark.asyncio
async def test_check_refreshes_token_once_on_401(monkeypatch):
    from app.modules import get_adapter

    fake = _patch_http(monkeypatch, _FakeRedditHttp())
    fake.token_responses = [
        _Resp(200, {"access_token": "tok1", "expires_in": 86400}),
        _Resp(200, {"access_token": "tok2", "expires_in": 86400}),
    ]
    fake.get_responses = [_Resp(401, {"message": "Unauthorized"}), _Resp(200, {"name": "alice"})]

    res = await get_adapter("reddit").check(_CRED)
    assert res.ok is True
    assert fake.token_calls == 2
    assert fake.headers_seen[1]["Authorization"] == "Bearer tok1"
    assert fake.headers_seen[3]["Authorization"] == "Bearer tok2"


@pytest.mark.asyncio
async def test_check_reports_rate_limit_on_429(monkeypatch):
    from app.modules import get_adapter

    fake = _patch_http(monkeypatch, _FakeRedditHttp())
    fake.get_responses = [_Resp(429, {"message": "Too Many Requests"})]
    res = await get_adapter("reddit").check(_CRED)
    assert res.ok is False
    assert "限流" in res.message


@pytest.mark.asyncio
async def test_get_json_raises_rate_limit_and_api_error(monkeypatch):
    fake = _patch_http(monkeypatch, _FakeRedditHttp())
    fake.get_responses = [_Resp(429, {"message": "Too Many Requests"})]
    with pytest.raises(PlatformRateLimitError):
        await rd._get_json(rd._require_credential(_CRED), "/search", context="Reddit 搜索失败")

    rd.reset_token_cache()
    fake.get_responses = [_Resp(200, {"error": 429, "message": "Too Many Requests"})]
    with pytest.raises(PlatformRateLimitError):
        await rd._get_json(rd._require_credential(_CRED), "/search", context="Reddit 搜索失败")


@pytest.mark.asyncio
async def test_get_json_403_is_api_error_not_auth_error(monkeypatch):
    fake = _patch_http(monkeypatch, _FakeRedditHttp())
    fake.get_responses = [_Resp(403, None, "Forbidden")]
    with pytest.raises(PlatformApiError) as exc:
        await rd._get_json(rd._require_credential(_CRED), "/r/private/new", context="Reddit 社区拉取失败")
    assert not isinstance(exc.value, PlatformAuthError)
    assert "403" in str(exc.value)


# ---------------------------------------------------------------- 条目映射


def test_post_to_item_maps_video():
    post = _post(
        is_video=True,
        media={"reddit_video": {"fallback_url": "https://v.redd.it/abc/DASH_720.mp4"}},
        thumbnail="https://b.thumbs.redditmedia.com/thumb.jpg",
    )
    item = rd._post_to_item(post)
    assert item["external_id"] == "t3_abc123"
    assert item["content_type"] == "video"
    assert item["title"] == "Hello Reddit"
    assert item["author_name"] == "r/rust"
    assert item["author_id"] == "rust"
    assert item["url"] == "https://www.reddit.com/r/rust/comments/abc123/hello_reddit/"
    assert item["cover_url"] == "https://b.thumbs.redditmedia.com/thumb.jpg"
    assert item["published_at"] == "2025-12-01T02:00:00+00:00"
    assert item["duration_sec"] is None
    assert item["metrics"] == {"like": 42, "comment": 7}
    assert item["extra"]["subreddit"] == "rust"
    assert item["extra"]["author"] == "bob"
    assert item["extra"]["permalink"] == "/r/rust/comments/abc123/hello_reddit/"
    assert "download_url" not in item["extra"]


def test_post_to_item_maps_image_with_unescaped_preview():
    post = _post(
        title="A picture",
        is_self=False,
        post_hint="image",
        url="https://i.redd.it/pic.png",
        url_overridden_by_dest="https://i.redd.it/pic.png",
        thumbnail="https://b.thumbs.redditmedia.com/t.jpg",
        preview={
            "images": [
                {
                    "source": {
                        "url": "https://preview.redd.it/pic.png?width=1080&amp;auto=webp"
                    }
                }
            ]
        },
    )
    item = rd._post_to_item(post)
    assert item["content_type"] == "image"
    assert item["cover_url"] == "https://preview.redd.it/pic.png?width=1080&auto=webp"
    assert item["extra"]["download_url"] == "https://i.redd.it/pic.png"


def test_post_to_item_maps_self_article_and_title_fallback():
    post = _post(title="", selftext="just some thoughts", is_self=True)
    item = rd._post_to_item(post)
    assert item["content_type"] == "article"
    assert item["title"] == "just some thoughts"
    assert item["cover_url"] == ""

    assert rd._post_to_item(_post(id="")) is None


def test_parse_target_variants():
    assert rd._parse_target("rust") == ("subreddit", "rust")
    assert rd._parse_target("r/rust") == ("subreddit", "rust")
    assert rd._parse_target("/r/rust/") == ("subreddit", "rust")
    assert rd._parse_target("https://www.reddit.com/r/rust/") == ("subreddit", "rust")
    assert rd._parse_target("u/bob") == ("user", "bob")
    assert rd._parse_target("user/bob") == ("user", "bob")
    assert rd._parse_target("@bob") == ("user", "bob")
    assert rd._parse_target("https://www.reddit.com/user/bob/") == ("user", "bob")
    assert rd._parse_target("  ") == ("subreddit", "")


# ---------------------------------------------------------------- 来源 / 翻页


@pytest.mark.asyncio
async def test_fetch_source_creator_subreddit_paginates(monkeypatch):
    from app.modules import get_adapter

    calls = []
    pages = [
        _listing([_post(id="p1"), _post(id="p2")], after="t3_p2"),
        _listing([_post(id="p3")], after=None),
    ]

    async def fake_get(credential, path, params=None, *, context=""):
        calls.append((path, dict(params or {}), context))
        return pages.pop(0)

    monkeypatch.setattr(rd, "_get_json", fake_get)
    items = await get_adapter("reddit").fetch_source(_CRED, "creator", "r/rust", 3)
    assert [i["external_id"] for i in items] == ["t3_p1", "t3_p2", "t3_p3"]
    assert calls[0][0] == "/r/rust/new"
    assert calls[0][1]["limit"] == 3
    assert "after" not in calls[0][1]
    assert calls[1][1]["limit"] == 1
    assert calls[1][1]["after"] == "t3_p2"


@pytest.mark.asyncio
async def test_fetch_source_creator_user_and_favorite_paths(monkeypatch):
    from app.modules import get_adapter

    paths = []

    async def fake_get(credential, path, params=None, *, context=""):
        paths.append(path)
        return _listing([_post(id=path.strip("/").replace("/", "_"))])

    monkeypatch.setattr(rd, "_get_json", fake_get)
    adapter = get_adapter("reddit")
    await adapter.fetch_source(_CRED, "creator", "u/bob", 5)
    await adapter.fetch_source(_CRED, "favorite", "saved", 5)
    assert paths == ["/user/bob/submitted", "/user/alice/saved"]

    assert await adapter.list_sources(_CRED, "favorite") == [
        {"remote_id": "saved", "title": "我的收藏"}
    ]
    assert await adapter.list_sources(_CRED, "creator") == []


@pytest.mark.asyncio
async def test_fetch_source_unknown_type_returns_empty_without_network(monkeypatch):
    from app.modules import get_adapter

    async def fail_get(*args, **kwargs):  # pragma: no cover
        raise AssertionError("不应发起请求")

    monkeypatch.setattr(rd, "_get_json", fail_get)
    assert await get_adapter("reddit").fetch_source({}, "watch_later", "x", 5) == []


@pytest.mark.asyncio
async def test_fetch_source_full_requests_large_target(monkeypatch):
    from app.modules import get_adapter

    seen = []

    async def fake_get(credential, path, params=None, *, context=""):
        seen.append(dict(params or {}))
        return _listing([_post(id=f"p{n}") for n in range(100)], after=None)

    monkeypatch.setattr(rd, "_get_json", fake_get)
    items = await get_adapter("reddit").fetch_source(_CRED, "creator", "rust", 20, full=True)
    assert len(items) == 100
    assert seen[0]["limit"] == 100


# ---------------------------------------------------------------- 搜索


@pytest.mark.asyncio
async def test_search_reddit_maps_sort_and_params(monkeypatch):
    calls = []

    async def fake_get(credential, path, params=None, *, context=""):
        calls.append((path, dict(params or {})))
        return _listing([_post(id="s1")], after=None)

    monkeypatch.setattr(rd, "_get_json", fake_get)
    items = await rd.search_reddit("rust async", _CRED, 5, "popular")
    assert [i["external_id"] for i in items] == ["t3_s1"]
    assert calls[0][0] == "/search"
    assert calls[0][1]["q"] == "rust async"
    assert calls[0][1]["sort"] == "relevance"
    assert calls[0][1]["type"] == "link"
    assert calls[0][1]["limit"] == 5

    await rd.search_reddit("rust async", _CRED, 3, "latest")
    assert calls[1][1]["sort"] == "new"
    assert calls[1][1]["limit"] == 3


@pytest.mark.asyncio
async def test_crawler_search_dispatches_reddit_with_credential(monkeypatch):
    from app.modules import crawler
    from app.modules.crawler import client as crawler_client

    seen = {}

    async def fake_reddit(keyword, credential, limit, sort):
        seen.update(keyword=keyword, credential=credential, limit=limit, sort=sort)
        return [{"external_id": "t3_x", "content_type": "article", "title": "t", "url": "u"}]

    monkeypatch.setitem(crawler_client._SEARCHERS, "reddit", fake_reddit)
    with pytest.raises(PlatformAuthError):
        await crawler.search(platform="reddit", keyword="rust", cookie="", limit=5)
    with pytest.raises(PlatformError):  # 空 credential 也拒绝
        await crawler.search(
            platform="reddit", keyword="rust", cookie="", limit=5, credential={}
        )

    items = await crawler.search(
        platform="reddit", keyword="rust", cookie="", limit=5, credential=_CRED
    )
    assert [i["external_id"] for i in items] == ["t3_x"]
    assert seen["credential"] == _CRED
    assert seen["limit"] == 5


# ---------------------------------------------------------------- 关注 / 粉丝 / 指标


@pytest.mark.asyncio
async def test_list_followings_maps_subreddits(monkeypatch):
    from app.modules import get_adapter

    seen = {}
    payload = {
        "data": {
            "children": [
                {
                    "kind": "t5",
                    "data": {
                        "display_name": "rust",
                        "public_description": "Rust language",
                        "icon_img": "https://styles.redditmedia.com/icon.png?a=1&amp;b=2",
                        "subscribers": 350000,
                        "over18": False,
                    },
                },
                {"kind": "t1", "data": {"id": "comment"}},
            ],
            "after": None,
        }
    }

    async def fake_get(credential, path, params=None, *, context=""):
        seen["path"] = path
        seen["params"] = dict(params or {})
        return payload

    monkeypatch.setattr(rd, "_get_json", fake_get)
    items = await get_adapter("reddit").list_followings(_CRED, limit=5)
    assert seen["path"] == "/subreddits/mine/subscriber"
    assert seen["params"]["limit"] == 5
    assert len(items) == 1
    row = items[0]
    assert row["author_id"] == "rust"
    assert row["author_name"] == "r/rust"
    assert row["home_url"] == "https://www.reddit.com/r/rust"
    assert row["avatar"] == "https://styles.redditmedia.com/icon.png?a=1&b=2"
    assert row["signature"] == "Rust language"
    assert row["follower_count"] == 350000
    assert row["verified"] is False
    assert row["raw"]["over18"] is False


@pytest.mark.asyncio
async def test_list_followings_respects_limit(monkeypatch):
    from app.modules import get_adapter

    payload = {
        "data": {
            "children": [
                {"kind": "t5", "data": {"display_name": f"sub{n}"}} for n in range(5)
            ],
            "after": "t5_cursor",
        }
    }

    async def fake_get(credential, path, params=None, *, context=""):
        return payload

    monkeypatch.setattr(rd, "_get_json", fake_get)
    items = await get_adapter("reddit").list_followings(_CRED, limit=2)
    assert [i["author_id"] for i in items] == ["sub0", "sub1"]


@pytest.mark.asyncio
async def test_fetch_follower_count_for_subreddit_and_user(monkeypatch):
    from app.modules import get_adapter

    seen = []

    async def fake_get(credential, path, params=None, *, context=""):
        seen.append(path)
        if path == "/r/rust/about":
            return {"data": {"subscribers": 4321}}
        raise PlatformApiError("boom")

    monkeypatch.setattr(rd, "_get_json", fake_get)
    adapter = get_adapter("reddit")
    assert await adapter.fetch_follower_count(_CRED, "r/rust") == 4321
    assert await adapter.fetch_follower_count(_CRED, "u/bob") == 0
    assert await adapter.fetch_follower_count(_CRED, "missing") == 0
    assert seen == ["/r/rust/about", "/r/missing/about"]


@pytest.mark.asyncio
async def test_metrics_refresh_uses_by_id_and_credential(monkeypatch):
    from app.modules import content_metrics

    seen = []

    async def fake_get(credential, path, params=None, *, context=""):
        seen.append(path)
        return _listing([_post(id="abc123", score=99, num_comments=12)], after=None)

    monkeypatch.setattr(rd, "_get_json", fake_get)
    metrics = await content_metrics.fetch_metrics("reddit", "t3_abc123", "", {}, credential=_CRED)
    assert metrics == {"like": 99, "comment": 12}
    assert seen == ["/by_id/t3_abc123"]

    # 没有 credential 时返回 None（不抛异常）
    assert await content_metrics.fetch_metrics("reddit", "t3_abc123", "", {}) is None
    assert await rd.fetch_metrics_reddit("", _CRED) is None
