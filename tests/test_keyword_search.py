"""试搜（`search_platform`）与已采集内容列表（`list_crawled_contents`）。

回归背景（2026-12-09，用户问「这个搜索接口 MCP 是否可以调用呢」之后的真机核实）：

MCP 上原本**没有任何一条路**能让远程 Agent 拿到「平台上搜某个关键词有什么」。唯一
沾边的 `search_assets` 是 `media_asset JOIN content_item` 的**内连接** —— 搜的是
素材库已有内容，不是平台。实测：

- `create_crawl_task(to_candidate=false)` + `run_crawl_task` → `list_crawl_runs`
  显示 `fetched=3 / added=3`；
- 但 `search_assets(platform=bilibili)` 返回 `count=0`；
- 把 `to_candidate` 改成 `true` 重跑，同样两个作品才出现（asset 9800/9801）。

也就是说：想"看一眼平台有什么"，被迫先建任务、跑 worker、还得出动视频下载。
这里守的就是补上的那条纯读路径 —— **必须真的把结果交回给调用方**，而不只是
"工具存在且鉴权通过"。
"""

import pytest
from sqlalchemy import select

from app.core.crypto import encrypt_credential
from app.models import (
    AccountCredential,
    ContentItem,
    ContentMetricSnapshot,
    CrawlTask,
    MediaAsset,
    PlatformAccount,
)


def _account(session, platform="bilibili", *, status="active", sync_enabled=True):
    account = PlatformAccount(
        platform=platform,
        display_name=f"probe-{platform}",
        status=status,
        sync_enabled=sync_enabled,
    )
    session.add(account)
    session.flush()
    account.credential = AccountCredential(
        ciphertext=encrypt_credential({"cookie": "SESSDATA=x"})
    )
    session.commit()
    return account


def _stub_search(monkeypatch, items):
    """拦在 `crawler.search` 边界（试搜与采集共用这一层）。"""
    from app.modules import crawler

    calls = {}

    async def fake_search(**kwargs):
        calls.update(kwargs)
        return items

    monkeypatch.setattr(crawler, "search", fake_search)
    return calls


# ---------------------------------------------------------------- 试搜：真的拿到结果


@pytest.mark.asyncio
async def test_search_platform_returns_items_to_caller(session, monkeypatch):
    """**核心断言**：搜索结果必须原样返回给调用方，不是只返回一个"成功"。"""
    from app.services.crawl_service import search_platform

    _account(session)
    _stub_search(
        monkeypatch,
        [
            {
                "external_id": "BV1aaa",
                "content_type": "video",
                "title": "露营 4K",
                "author_name": "某某",
                "author_id": "42",
                "url": "https://www.bilibili.com/video/BV1aaa",
                "cover_url": "https://i0.hdslb.com/x.jpg",
                "metrics": {"play": 12345, "like": 678, "comment": 9},
            },
            {
                "external_id": "BV1bbb",
                "content_type": "video",
                "title": "雨天露营",
                "author_name": "另一个人",
                "author_id": "43",
                "url": "https://www.bilibili.com/video/BV1bbb",
                "metrics": {"play": 5, "like": 1, "comment": 0},
            },
        ],
    )

    out = await search_platform(session, platform="bilibili", keyword="露营", limit=20)

    assert out["count"] == 2
    assert [i["external_id"] for i in out["items"]] == ["BV1aaa", "BV1bbb"]
    # 标题/链接/作者/播放量都要能读到 —— Agent 真正需要的是这些，不是一个计数。
    first = out["items"][0]
    assert first["title"] == "露营 4K"
    assert first["url"].endswith("BV1aaa")
    assert first["author_name"] == "某某"
    assert first["metrics"]["play"] == 12345
    assert out["platform"] == "bilibili"
    assert out["keyword"] == "露营"


@pytest.mark.asyncio
async def test_search_platform_writes_nothing_to_db(session, monkeypatch):
    """纯读：不许写 content_item / media_asset，不许入队任何 job。

    这是与「建采集任务」最关键的区别。如果试搜偷偷落库，那它就不是试搜了。
    """
    from app.models import JobQueue
    from app.services.crawl_service import search_platform

    _account(session)
    _stub_search(
        monkeypatch,
        [{"external_id": "BV1ccc", "title": "x", "url": "https://b/x", "metrics": {}}],
    )

    await search_platform(session, platform="bilibili", keyword="露营", limit=5)

    assert session.scalars(select(ContentItem)).all() == []
    assert session.scalars(select(MediaAsset)).all() == []
    assert session.scalars(select(JobQueue)).all() == []


@pytest.mark.asyncio
async def test_search_platform_passes_keyword_and_sort_through(session, monkeypatch):
    """关键词/排序/条数必须真的传给抓取层，别在中途被换成默认值。"""
    from app.services.crawl_service import search_platform

    _account(session)
    calls = _stub_search(monkeypatch, [])

    await search_platform(session, platform="bilibili", keyword="仓鼠", sort="latest", limit=7)

    assert calls["keyword"] == "仓鼠"
    assert calls["sort"] == "latest"
    assert calls["limit"] == 7
    assert calls["platform"] == "bilibili"


@pytest.mark.asyncio
async def test_search_platform_uses_account_cookie(session, monkeypatch):
    """试搜必须带账号 Cookie —— 不带就是匿名请求，B站搜索结果会不一样甚至被挡。"""
    from app.services.crawl_service import search_platform

    _account(session)
    calls = _stub_search(monkeypatch, [])

    await search_platform(session, platform="bilibili", keyword="x")

    assert calls["cookie"], "试搜没有带 cookie，等于匿名搜索"


@pytest.mark.asyncio
async def test_search_platform_without_account_is_actionable_409(session, monkeypatch):
    """没有可用账号要给「去登录」这类可操作信息，而不是 500。"""
    from app.services.crawl_service import KeywordSearchError, search_platform

    _stub_search(monkeypatch, [])

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="x")

    assert exc.value.status_code == 409
    assert "登录" in str(exc.value)


@pytest.mark.asyncio
async def test_search_platform_skips_dormant_account(session, monkeypatch):
    """沉默期账号不参与采集，也不该参与试搜 —— 用的是同一份账号选择规则。"""
    from app.services.crawl_service import KeywordSearchError, search_platform

    _account(session, sync_enabled=False)
    _stub_search(monkeypatch, [])

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="x")

    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_search_platform_rejects_unknown_platform(session, monkeypatch):
    from app.services.crawl_service import KeywordSearchError, search_platform

    _account(session)
    _stub_search(monkeypatch, [])

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="youtube", keyword="x")

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_search_platform_rejects_blank_keyword(session, monkeypatch):
    from app.services.crawl_service import KeywordSearchError, search_platform

    _account(session)
    _stub_search(monkeypatch, [])

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="   ")

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_search_platform_turns_scrape_failure_into_structured_error(session, monkeypatch):
    """平台侧风控要变成带错误码/Retry-After 的 503，不是裸 500，也不是可立刻重试的 502。"""
    from app.modules import crawler
    from app.services.crawl_service import KeywordSearchError, search_platform

    _account(session)

    async def boom(**_kwargs):
        raise RuntimeError("B站搜索失败: -412 请求被拦截")

    monkeypatch.setattr(crawler, "search", boom)

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="x")

    assert exc.value.status_code == 503
    assert exc.value.code == "PLATFORM_RISK_CONTROL"
    assert exc.value.retryable is True
    assert exc.value.retry_after_seconds and exc.value.retry_after_seconds > 0
    assert "-412" in str(exc.value)


# ------------------------------------------- 已采集内容：没有素材行也要查得到


def _content(session, account, *, task_id=1, external_id="BV1x", title="t", url="https://b/x"):
    item = ContentItem(
        account_id=account.id,
        platform=account.platform,
        external_id=external_id,
        title=title,
        author_name="作者",
        author_id="9",
        url=url,
        source_kind="crawl",
        source_id=task_id,
    )
    session.add(item)
    session.commit()
    return item


def test_list_crawled_contents_sees_items_without_asset_row(session):
    """**这条是原缺陷的直接回归**：没有 media_asset 行的内容必须查得到。

    修复前 `search_assets` 是内连接，`to_candidate=false` 抓进来的内容一条都看不见。
    """
    from app.services.crawl_service import list_crawled_contents

    account = _account(session)
    _content(session, account, external_id="BV1noasset", title="没有素材行的内容")

    out = list_crawled_contents(session, platform="bilibili")

    assert out["count"] == 1
    assert out["total"] == 1
    assert out["items"][0]["external_id"] == "BV1noasset"
    assert out["items"][0]["has_asset"] is False
    assert out["items"][0]["asset_id"] is None


def test_list_crawled_contents_reports_asset_when_present(session):
    """有素材行时要把 asset_id 一起给出来，调用方才不用拿 content_id 去试。"""
    from app.services.crawl_service import list_crawled_contents

    account = _account(session)
    item = _content(session, account, external_id="BV1asset")
    asset = MediaAsset(content_id=item.id, download_status="pending")
    session.add(asset)
    session.commit()

    out = list_crawled_contents(session, platform="bilibili")

    assert out["items"][0]["has_asset"] is True
    assert out["items"][0]["asset_id"] == asset.id


def test_list_crawled_contents_filters_by_task(session):
    """按 task_id 回溯「这个任务抓到了什么」—— list_crawl_runs 缺的那一半。"""
    from app.services.crawl_service import list_crawled_contents

    account = _account(session)
    _content(session, account, task_id=1, external_id="BV1t1")
    _content(session, account, task_id=2, external_id="BV1t2")

    out = list_crawled_contents(session, task_id=2)

    assert [i["external_id"] for i in out["items"]] == ["BV1t2"]
    assert out["items"][0]["task_id"] == 2


def test_list_crawled_contents_includes_latest_metrics(session):
    """播放/点赞要带出来，否则返回的只是标题列表，仍然答不了"什么火"。"""
    from app.services.crawl_service import list_crawled_contents

    account = _account(session)
    item = _content(session, account, external_id="BV1m")
    session.add(ContentMetricSnapshot(content_id=item.id, play=999, like=88, comment=7))
    session.commit()

    out = list_crawled_contents(session, platform="bilibili")

    assert out["items"][0]["play"] == 999
    assert out["items"][0]["like"] == 88


def test_list_crawled_contents_excludes_subscription_items(session):
    """只管关键词采集的内容；订阅来源有自己的列表接口，混进来会让人误判来源。"""
    from app.services.crawl_service import list_crawled_contents

    account = _account(session)
    sub = ContentItem(
        account_id=account.id,
        platform=account.platform,
        external_id="BV1sub",
        title="订阅来的",
        source_kind="subscription",
        source_id=5,
    )
    session.add(sub)
    session.commit()

    out = list_crawled_contents(session)

    assert out["count"] == 0


def test_list_crawled_contents_matches_title_keyword(session):
    from app.services.crawl_service import list_crawled_contents

    account = _account(session)
    _content(session, account, external_id="BV1y", title="连续四天暴雨露营")
    _content(session, account, external_id="BV1z", title="完全无关的标题")

    out = list_crawled_contents(session, keyword="露营")

    assert [i["external_id"] for i in out["items"]] == ["BV1y"]


# ------------------------------------------------------------- HTTP 层：能手调用到


def test_search_endpoint_returns_items(session, client, monkeypatch):
    """走真实 HTTP 路由：`/api/skills/crawl-tasks/search` 必须把条目交回来。

    只测服务层不够 —— 路径写错、鉴权接错，服务层测试全绿也照样拿不到结果。
    `session` 与 `client` 共享同一个内存引擎，所以这里种的数据 HTTP 层能读到。
    """
    from app.modules import crawler

    _account(session)  # 与 client 同库

    async def fake_search(**_kwargs):
        return [
            {
                "external_id": "BV1http",
                "content_type": "video",
                "title": "HTTP 层能拿到",
                "url": "https://www.bilibili.com/video/BV1http",
                "metrics": {"play": 7},
            }
        ]

    monkeypatch.setattr(crawler, "search", fake_search)

    raw = client.post("/api/ai/keys", json={"name": "s", "scopes": ["read"]}).json()["api_key"]
    resp = client.get(
        "/api/skills/crawl-tasks/search",
        params={"platform": "bilibili", "keyword": "露营"},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 1
    assert body["items"][0]["title"] == "HTTP 层能拿到"
    assert body["items"][0]["external_id"] == "BV1http"


def test_contents_endpoint_returns_asset_less_items(session, client):
    """`/api/skills/crawl-tasks/contents` 同样要能拿到没有素材行的内容。"""
    account = _account(session)
    _content(session, account, external_id="BV1httpnone", title="HTTP 无素材行")

    raw = client.post("/api/ai/keys", json={"name": "s3", "scopes": ["read"]}).json()["api_key"]
    resp = client.get(
        "/api/skills/crawl-tasks/contents",
        params={"platform": "bilibili"},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 1
    assert body["items"][0]["external_id"] == "BV1httpnone"
    assert body["items"][0]["has_asset"] is False


def test_search_endpoint_maps_no_account_to_409(client):
    raw = client.post("/api/ai/keys", json={"name": "s2", "scopes": ["read"]}).json()["api_key"]
    resp = client.get(
        "/api/skills/crawl-tasks/search",
        params={"platform": "bilibili", "keyword": "露营"},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert resp.status_code == 409
    assert "登录" in resp.json()["detail"]
