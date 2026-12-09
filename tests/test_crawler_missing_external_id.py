"""采集条目缺 ``external_id`` 时必须丢弃，不能入库。

回归背景（2026-12-09 NAS 实测）：B 站搜索「AI编程」返回 20 条，其中一条 ``bvid``
为空。``search_bilibili`` 直接写 ``r.get("bvid", "")``，于是：

- 入库成 ``content_item.id=9941``，``external_id=''``、``url`` 是
  ``https://www.bilibili.com/video/`` 这种指不回任何作品的死链；
- 更重的是 ``content_item`` 上的唯一约束 ``(platform, external_id, account_id)``：
  空 id 会命中它，此后**任何**同样没有 id 的作品都被 ``_upsert`` 判成「已存在」
  而静默丢弃。所有无 id 条目共用一个身份，越抓越少。

当时只有 ``kuaishou._normalize_feed`` 做了 ``if not photo_id: return None``，
bilibili / douyin / xhs 都没做。修法放在 ``crawler.search()`` 这个唯一出口上，
一次覆盖全部平台。
"""

import pytest


def _client_stub(monkeypatch, items):
    """把底层 ``_client.search`` 换掉，只测入口层的过滤行为。"""
    from app.modules import crawler

    async def fake_search(**_kwargs):
        return items

    monkeypatch.setattr(crawler._client, "search", fake_search)


@pytest.mark.asyncio
async def test_search_drops_items_without_external_id(monkeypatch):
    """缺 id 的条目必须被丢弃，有 id 的原样保留。"""
    from app.modules import crawler

    _client_stub(
        monkeypatch,
        [
            {"external_id": "BV1ok", "title": "正常"},
            {"external_id": "", "title": "空 id（B 站 bvid 缺失）"},
            {"external_id": None, "title": "None id"},
            {"external_id": "   ", "title": "只有空白"},
            {"title": "压根没有这个键"},
            {"external_id": "BV2ok", "title": "也正常"},
        ],
    )

    out = await crawler.search(platform="bilibili", keyword="AI编程", cookie="x")

    assert [i["external_id"] for i in out] == ["BV1ok", "BV2ok"]
    assert all(str(i["external_id"]).strip() for i in out)


@pytest.mark.asyncio
async def test_search_keeps_numeric_external_id(monkeypatch):
    """抖音/知乎的 id 可能是数字，转成字符串后非空就不该被误杀。"""
    from app.modules import crawler

    _client_stub(monkeypatch, [{"external_id": 7300000000000000000, "title": "抖音作品"}])

    out = await crawler.search(platform="douyin", keyword="x", cookie="x")

    assert len(out) == 1
    assert str(out[0]["external_id"]) == "7300000000000000000"


@pytest.mark.asyncio
async def test_search_logs_how_many_were_dropped(monkeypatch, caplog):
    """丢弃必须留痕——静默丢内容是这条 bug 最难受的地方。"""
    import logging

    from app.modules import crawler

    _client_stub(
        monkeypatch,
        [
            {"external_id": "", "title": "a"},
            {"external_id": "", "title": "b"},
            {"external_id": "BVok", "title": "c"},
        ],
    )

    with caplog.at_level(logging.WARNING, logger="platform.crawl"):
        out = await crawler.search(platform="bilibili", keyword="露营", cookie="x")

    assert len(out) == 1
    assert any("2 条没有 external_id" in r.getMessage() for r in caplog.records), (
        f"没有记录丢弃数量：{[r.getMessage() for r in caplog.records]}"
    )


@pytest.mark.asyncio
async def test_search_does_not_log_when_everything_has_id(monkeypatch, caplog):
    """全部有条目 id 时不该刷警告。"""
    import logging

    from app.modules import crawler

    _client_stub(monkeypatch, [{"external_id": "BVok", "title": "a"}])

    with caplog.at_level(logging.WARNING, logger="platform.crawl"):
        await crawler.search(platform="bilibili", keyword="露营", cookie="x")

    assert not [r for r in caplog.records if "external_id" in r.getMessage()]


@pytest.mark.asyncio
async def test_bilibili_empty_bvid_never_reaches_upsert(monkeypatch):
    """端到端：B 站返回空 bvid 时，入口层必须拦下，别让它走到去重逻辑。

    这条是本次事故的原样复现——真实响应里 20 条有 1 条 bvid 为空。
    """
    from app.modules import crawler
    from app.modules.crawler import bili_sign, client

    async def fake_wbi(cookies=None):
        return ("a" * 32, "b" * 32)

    monkeypatch.setattr(bili_sign, "fetch_wbi_keys", fake_wbi)

    calls = {"n": 0}

    class Resp:
        def json(self):
            return {
                "code": 0,
                "data": {
                    "result": [
                        {"bvid": "BV1good", "title": "正常", "author": "A", "mid": 1,
                         "pic": "//x/y.jpg", "play": 10, "like": 1, "review": 0},
                        # 真实事故里就是这种：标题有、其他字段有，唯独 bvid 缺失
                        {"title": "小白都能学的AI编程实战", "author": "程序员鱼皮", "mid": 2,
                         "pic": "//x/z.jpg", "play": 5, "like": 1, "review": 0},
                    ]
                },
            }

    class EmptyResp:
        def json(self):
            return {"code": 0, "data": {"result": []}}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, cookies=None):
            calls["n"] += 1
            return Resp() if calls["n"] == 1 else EmptyResp()

    monkeypatch.setattr(client.httpx, "AsyncClient", FakeClient)

    items = await crawler.search(platform="bilibili", keyword="AI编程", cookie="SESSDATA=x")

    assert [i["external_id"] for i in items] == ["BV1good"]
    assert all("bilibili.com/video/" != i["url"] for i in items), "不该出现指不回作品的死链"
