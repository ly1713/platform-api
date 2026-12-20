"""关注博主富列表（list_followings）专项测试：真实头像/昵称/主页 + 粉丝数（mock httpx）。"""

import pytest


@pytest.fixture(autouse=True)
def _no_pace(monkeypatch):
    """测试里把抖音翻页随机等待调成 0。"""
    from app.modules import douyin
    monkeypatch.setattr(douyin, "_PAGE_DELAY_RANGE", (0.0, 0.0), raising=False)


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, routes, calls):
        self._routes = routes
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None, cookies=None):
        self._calls.append({"url": url, "params": params or {}})
        for key, payload in self._routes.items():
            if key in url:
                if isinstance(payload, Exception):
                    raise payload
                # 粉丝接口按 vmid 区分
                if callable(payload):
                    return _FakeResp(payload((params or {}).get("vmid") or (params or {}).get("sec_user_id")))
                return _FakeResp(payload)
        raise AssertionError(f"未预置的 URL: {url}")


def _patch_client(monkeypatch, module, routes):
    calls: list[dict] = []
    monkeypatch.setattr(module, "_client", lambda *a, **k: _FakeClient(routes, calls))
    return calls


# ---------------------------------------------------------------- B站


@pytest.mark.asyncio
async def test_bilibili_list_followings_rich(monkeypatch):
    from app.modules import bilibili

    followings = {
        "code": 0,
        "data": {
            "total": 2,
            "list": [
                {"mid": 1001, "uname": "老饭骨", "face": "http://i0.hdslb.com/av1.jpg",
                 "sign": "好好吃饭", "attribute": 0},
                {"mid": 1002, "uname": "影视飓风", "face": "http://i0.hdslb.com/av2.jpg",
                 "sign": "影像科技", "attribute": 0},
            ],
        },
    }

    def stat(vmid):
        return {"code": 0, "data": {"mid": int(vmid), "follower": 123456}}

    calls = _patch_client(
        monkeypatch, bilibili, {"relation/followings": followings, "relation/stat": stat}
    )
    adapter = bilibili.BilibiliAdapter()
    out = await adapter.list_followings({"dedeuserid": "999", "sessdata": "s", "bili_jct": "j"})

    assert [c["author_id"] for c in out] == ["1001", "1002"]
    c0 = out[0]
    assert c0["author_name"] == "老饭骨"
    assert c0["avatar"] == "http://i0.hdslb.com/av1.jpg"
    assert c0["signature"] == "好好吃饭"
    assert c0["home_url"] == "https://space.bilibili.com/1001"
    # 粉丝数由 API 层带 24h 缓存补全（适配器只负责列表），此处不再内联请求
    assert c0["follower_count"] == 0
    # 分页参数
    fcall = next(c for c in calls if "relation/followings" in c["url"])
    assert str(fcall["params"]["pn"]) == "1" and int(fcall["params"]["ps"]) >= 20 and fcall["params"]["mid"] == "999"


@pytest.mark.asyncio
async def test_bilibili_list_followings_pagination(monkeypatch):
    from app.modules import bilibili

    pages = {
        1: {"code": 0, "data": {"total": 3, "list": [
            {"mid": 1, "uname": "a", "face": "f1"},
            {"mid": 2, "uname": "b", "face": "f2"},
        ]}},
        2: {"code": 0, "data": {"total": 3, "list": [{"mid": 3, "uname": "c", "face": "f3"}]}},
    }

    class _Pag:
        def __init__(self, calls):
            self.calls = calls

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, cookies=None):
            self.calls.append({"url": url, "params": params or {}})
            if "relation/followings" in url:
                return _FakeResp(pages[int((params or {}).get("pn", 1))])
            return _FakeResp({"code": 0, "data": {"follower": 10}})

    calls: list[dict] = []
    monkeypatch.setattr(bilibili, "_client", lambda *a, **k: _Pag(calls))
    adapter = bilibili.BilibiliAdapter()
    out = await adapter.list_followings({"dedeuserid": "999"}, limit=50)
    assert [c["author_id"] for c in out] == ["1", "2", "3"]
    got_pages = sorted(int(c["params"]["pn"]) for c in calls if "relation/followings" in c["url"])
    assert got_pages == [1, 2]


@pytest.mark.asyncio
async def test_bilibili_list_followings_no_mid_returns_empty():
    from app.modules import bilibili

    adapter = bilibili.BilibiliAdapter()
    assert await adapter.list_followings({"sessdata": "s"}) == []


# ---------------------------------------------------------------- 抖音


@pytest.mark.asyncio
async def test_douyin_list_followings_rich(monkeypatch):
    from app.modules import douyin

    payload = {
        "status_code": 0,
        "has_more": False,
        "followings": [
            {
                "sec_uid": "SEC1", "nickname": "老饭骨",
                "signature": "国宴大师",
                "enterprise_verify_reason": "官方认证",
                "follower_count": 4928841,
                "avatar_larger": {"url_list": ["https://p3.douyinpic.com/av1.jpeg"]},
            },
            {
                "sec_uid": "SEC2", "nickname": "帕梅拉",
                "avatar_larger": {"url_list": ["https://p3.douyinpic.com/av2.jpeg"]},
            },
        ],
    }
    calls = _patch_client(monkeypatch, douyin, {"following/list": payload})
    adapter = douyin.DouyinAdapter()
    out = await adapter.list_followings({"cookie": "c=1", "sec_user_id": "SELF"})

    assert [c["author_id"] for c in out] == ["SEC1", "SEC2"]
    c0 = out[0]
    assert c0["author_name"] == "老饭骨"
    assert c0["avatar"] == "https://p3.douyinpic.com/av1.jpeg"
    assert c0["signature"] == "国宴大师"
    assert c0["verified"] is True
    assert c0["home_url"] == "https://www.douyin.com/user/SEC1"
    # 关注列表响应自带 follower_count，直接取用（缺失才为 0）
    assert c0["follower_count"] == 4928841
    assert out[1]["follower_count"] == 0
    assert c0["like_count"] == 0


@pytest.mark.asyncio
async def test_douyin_list_followings_no_secuid_returns_empty():
    from app.modules import douyin

    adapter = douyin.DouyinAdapter()
    assert await adapter.list_followings({"cookie": "c=1"}) == []


@pytest.mark.asyncio
async def test_douyin_list_followings_raises_typed_error(monkeypatch):
    import httpx
    import pytest

    from app.modules import douyin
    from app.modules.platform_http import PlatformApiError

    _patch_client(monkeypatch, douyin, {"following/list": httpx.ConnectError("boom")})
    adapter = douyin.DouyinAdapter()
    # 网络异常不能再伪装成「没有关注」的空列表
    with pytest.raises(PlatformApiError) as excinfo:
        await adapter.list_followings({"cookie": "c=1", "sec_user_id": "SELF"})
    assert excinfo.value.retryable is True


# ---------------------------------------------------------------- 深分页（回归）


def _paged_douyin(monkeypatch, *, total_pages: int, per_page: int = 20, total: int | None = None):
    """构造一个会真翻页的抖音关注列表替身，记录翻了几页。"""
    from app.modules import douyin

    state = {"page": 0, "requests": 0}

    async def fake_following_list(cookie, sec_user_id, offset="0", count="20"):
        state["requests"] += 1
        page = int(offset) // per_page
        state["page"] = page
        start = page * per_page
        rows = [
            {
                "sec_uid": f"SEC{start + i}",
                "nickname": f"博主{start + i}",
                "follower_count": 100 + start + i,
                "avatar_larger": {"url_list": [f"https://a/{start + i}.jpg"]},
            }
            for i in range(per_page)
        ]
        has_more = page + 1 < total_pages
        return {
            "status_code": 0,
            "followings": rows,
            "has_more": has_more,
            "offset": start + per_page,
            "total": total if total is not None else total_pages * per_page,
        }

    monkeypatch.setattr(douyin, "following_list", fake_following_list)
    return douyin, state


@pytest.mark.asyncio
async def test_douyin_list_followings_default_is_unlimited(monkeypatch):
    """默认（limit=None）必须拉全平台所有关注，不能被隐藏的 200 截断。

    这是线上真实故障的回归：关注 508 人，库里只有 200 行同一批创建。
    根因是适配器默认 `limit=200` + 调用方不传参。
    """
    douyin, state = _paged_douyin(monkeypatch, total_pages=26)   # 26 页 × 20 = 520
    adapter = douyin.DouyinAdapter()

    out = await adapter.list_followings({"cookie": "c=1", "sec_user_id": "SELF"})

    assert len(out) == 520, "默认调用必须拉全，不能停在 200"
    assert state["requests"] == 26, "应翻完 26 页"
    assert out[0]["author_id"] == "SEC0"
    assert out[-1]["author_id"] == "SEC519", "最后一页的博主也要在"


@pytest.mark.asyncio
async def test_douyin_list_followings_explicit_limit_still_honored(monkeypatch):
    """显式传 limit 仍然要生效（控量能力不能被这次改动弄丢）。"""
    douyin, state = _paged_douyin(monkeypatch, total_pages=26)
    adapter = douyin.DouyinAdapter()

    out = await adapter.list_followings({"cookie": "c=1", "sec_user_id": "SELF"}, limit=45)

    assert len(out) == 45
    assert state["requests"] == 3, "45 条只需翻 3 页（20+20+5）"


@pytest.mark.asyncio
async def test_douyin_list_followings_stops_when_offset_does_not_advance(monkeypatch):
    """平台 offset 不前进时必须停，否则就是对平台无限请求（等于自爆风控）。"""
    from app.modules import douyin

    state = {"requests": 0}

    async def stuck_offset(cookie, sec_user_id, offset="0", count="20"):
        state["requests"] += 1
        return {
            "status_code": 0,
            "followings": [{"sec_uid": "SEC_SAME", "nickname": "重复"}],
            "has_more": True,       # 一直说有下一页
            "offset": 0,            # 但 offset 永远不动
            "total": 999,
        }

    monkeypatch.setattr(douyin, "following_list", stuck_offset)
    adapter = douyin.DouyinAdapter()
    out = await adapter.list_followings({"cookie": "c=1", "sec_user_id": "SELF"})

    assert state["requests"] == 1, "offset 不前进，第二次请求就不该发出去"
    assert [c["author_id"] for c in out] == ["SEC_SAME"]


@pytest.mark.asyncio
async def test_douyin_list_followings_has_page_cap(monkeypatch):
    """has_more 恒真 + offset 一直涨时的页数闸门（防止无限翻页）。"""
    from app.modules import douyin

    async def endless(cookie, sec_user_id, offset="0", count="20"):
        n = int(offset)
        return {
            "status_code": 0,
            "followings": [{"sec_uid": f"S{n}", "nickname": f"n{n}"}],
            "has_more": True,
            "offset": n + 1,        # 每次都前进，但永远没有尽头
            "total": 10 ** 9,
        }

    monkeypatch.setattr(douyin, "following_list", endless)
    adapter = douyin.DouyinAdapter()
    out = await adapter.list_followings({"cookie": "c=1", "sec_user_id": "SELF"})

    assert len(out) == 300, "300 页闸门：不能真的无限翻下去"


# ---------------------------------------------------------------- B站默认不限


@pytest.mark.asyncio
async def test_bilibili_list_followings_default_is_unlimited(monkeypatch):
    """B站同一个坑：默认 limit 也必须是「不限」，不能停在 200。"""
    from app.modules import bilibili

    page_size = 50
    pages_total = 6          # 6 × 50 = 300 > 200
    state = {"requests": 0}

    class _Pag:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, cookies=None):
            state["requests"] += 1
            pn = int((params or {}).get("pn", 1))
            start = (pn - 1) * page_size
            return _FakeResp({
                "code": 0,
                "data": {
                    "total": pages_total * page_size,
                    "list": [
                        {"mid": start + i, "uname": f"up{start + i}", "face": ""}
                        for i in range(page_size)
                    ],
                },
            })

    monkeypatch.setattr(bilibili, "_client", lambda *a, **k: _Pag())
    adapter = bilibili.BilibiliAdapter()
    out = await adapter.list_followings({"dedeuserid": "999"})

    assert len(out) == 300, "默认必须拉全 300，不能停在 200"
    assert state["requests"] == pages_total
