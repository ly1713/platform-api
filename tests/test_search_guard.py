"""关键词搜索风控底座：缓存 / 跨进程 single-flight / 共享预算 / 冷却 / 结构化错误。"""

from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.core import fetch_cache, rate_limit, search_guard
from app.core.crypto import encrypt_credential
from app.models import (
    AccountCredential,
    PlatformAccount,
    RateLimitBucket,
    SearchInflight,
)


def _account(session, platform="bilibili", *, display_name="probe", status="active", sync_enabled=True):
    account = PlatformAccount(
        platform=platform,
        display_name=display_name,
        status=status,
        sync_enabled=sync_enabled,
    )
    session.add(account)
    session.flush()
    account.credential = AccountCredential(ciphertext=encrypt_credential({"cookie": "SESSDATA=x"}))
    session.commit()
    return account


def _stub_search(monkeypatch, items=None, exc_factory=None):
    from app.modules import crawler

    calls: list[dict] = []

    async def fake_search(**kwargs):
        calls.append(kwargs)
        if exc_factory is not None:
            raise exc_factory()
        return list(items or [])

    monkeypatch.setattr(crawler, "search", fake_search)
    return calls


_ITEMS = [
    {
        "external_id": "BV1guard",
        "content_type": "video",
        "title": "露营 4K",
        "author_name": "某某",
        "url": "https://www.bilibili.com/video/BV1guard",
        "metrics": {"play": 123},
    }
]


@pytest.fixture()
def enabled_rate_limit():
    rate_limit.reset()
    rate_limit.enable()
    yield
    rate_limit.reset()
    rate_limit.disable()


# ------------------------------------------------------------ 缓存


@pytest.mark.asyncio
async def test_search_cache_hit_skips_crawler_and_charges_zero_pages(session, monkeypatch):
    from app.services.crawl_service import search_platform

    _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)

    first = await search_platform(session, platform="bilibili", keyword="露营", limit=20)
    assert first["cached"] is False
    assert first["pages"] == 1
    assert len(calls) == 1

    # 空白归一后命中同一缓存：不再打上游、pages=0。
    second = await search_platform(session, platform="bilibili", keyword="  露营  ", limit=20)
    assert second["cached"] is True
    assert second["pages"] == 0
    assert second["count"] == 1
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_search_cache_is_visible_across_sessions(session, monkeypatch):
    """模拟另一个 API 进程：新 Session 也能读到缓存，不重复打上游。"""
    from app.services.crawl_service import search_platform

    _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)
    await search_platform(session, platform="bilibili", keyword="跨进程缓存", limit=20)
    assert len(calls) == 1

    Other = sessionmaker(bind=session.get_bind(), autoflush=False, expire_on_commit=False)
    with Other() as other:
        out = await search_platform(other, platform="bilibili", keyword="跨进程缓存", limit=20)
    assert out["cached"] is True
    assert out["items"][0]["external_id"] == "BV1guard"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_cached_result_still_returned_during_platform_cooldown(session, monkeypatch):
    from app.services.crawl_service import search_platform

    _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)
    await search_platform(session, platform="bilibili", keyword="缓存冷却", limit=20)

    fetch_cache.set_cooldown(session, search_guard.platform_risk_key("bilibili"), seconds=600)
    session.commit()

    out = await search_platform(session, platform="bilibili", keyword="缓存冷却", limit=20)
    assert out["cached"] is True
    assert "风控冷却" in out["warning"]
    assert len(calls) == 1


# ------------------------------------------------------------ 冷却与错误分类


@pytest.mark.asyncio
async def test_platform_cooldown_blocks_new_search_with_503_and_retry_after(session, monkeypatch):
    from app.services.crawl_service import KeywordSearchError, search_platform

    _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)
    fetch_cache.set_cooldown(session, search_guard.platform_risk_key("bilibili"), seconds=1800)
    session.commit()

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="新关键词", limit=20)

    assert exc.value.status_code == 503
    assert exc.value.code == "PLATFORM_RISK_COOLDOWN"
    assert exc.value.retryable is True
    assert 1700 <= exc.value.retry_after_seconds <= 1800
    assert calls == []


@pytest.mark.asyncio
async def test_risk_error_sets_platform_and_account_cooldown_then_short_circuits(session, monkeypatch):
    from app.services.crawl_service import KeywordSearchError, search_platform

    account = _account(session)
    calls = _stub_search(
        monkeypatch,
        exc_factory=lambda: RuntimeError("B站搜索失败: -412 请求被拦截"),
    )

    with pytest.raises(KeywordSearchError) as first:
        await search_platform(session, platform="bilibili", keyword="触发风控", limit=20)
    assert first.value.status_code == 503
    assert first.value.code == "PLATFORM_RISK_CONTROL"
    assert first.value.retryable is True
    assert first.value.retry_after_seconds > 0
    assert len(calls) == 1

    remain = fetch_cache.cooldown_remaining(
        session, f"cooldown:bilibili:{account.id}:search"
    )
    assert remain > 0

    # 第二次换关键词也不能换账号硬试，冷却期内直接 503。
    with pytest.raises(KeywordSearchError) as second:
        await search_platform(session, platform="bilibili", keyword="另一个词", limit=20)
    assert second.value.status_code == 503
    assert second.value.code == "PLATFORM_RISK_COOLDOWN"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_explicit_429_is_classified_as_rate_limit_not_risk(session, monkeypatch):
    from app.modules.platform_http import PlatformRateLimitError
    from app.services.crawl_service import KeywordSearchError, search_platform

    _account(session)
    _stub_search(
        monkeypatch,
        exc_factory=lambda: PlatformRateLimitError("too many requests", http_status=429),
    )

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="限流", limit=20)

    assert exc.value.status_code == 429
    assert exc.value.code == "PLATFORM_RATE_LIMITED"
    assert exc.value.retryable is True
    assert exc.value.retry_after_seconds is not None


@pytest.mark.asyncio
async def test_auth_error_marks_account_expired_and_returns_409(session, monkeypatch):
    from app.modules.platform_http import PlatformAuthError
    from app.services.crawl_service import KeywordSearchError, search_platform

    account = _account(session)
    _stub_search(
        monkeypatch,
        exc_factory=lambda: PlatformAuthError("登录已过期，请重新登录"),
    )

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="掉线", limit=20)

    assert exc.value.status_code == 409
    assert exc.value.code == "ACCOUNT_AUTH_EXPIRED"
    assert exc.value.retryable is False
    assert account.status == "expired"
    assert "登录" in str(exc.value)


@pytest.mark.asyncio
async def test_account_cooldown_is_skipped_when_picking_another_account(session, monkeypatch):
    from app.services.crawl_service import KeywordSearchError, search_platform

    hot = _account(session, display_name="hot")
    healthy = _account(session, display_name="healthy")
    calls = _stub_search(monkeypatch, _ITEMS)

    fetch_cache.set_cooldown(session, f"cooldown:bilibili:{hot.id}:search", seconds=600)
    session.commit()

    out = await search_platform(session, platform="bilibili", keyword="换账号", limit=20)
    assert out["account_id"] == healthy.id

    # 两个都在冷却：全部冷却时直接 429，不再尝试上游。
    fetch_cache.set_cooldown(session, f"cooldown:bilibili:{healthy.id}:search", seconds=600)
    session.commit()
    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="全都冷却", limit=20)
    assert exc.value.status_code == 429
    assert exc.value.code == "ALL_ACCOUNTS_COOLDOWN"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_explicit_account_in_cooldown_returns_429(session, monkeypatch):
    from app.services.crawl_service import KeywordSearchError, search_platform

    account = _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)
    fetch_cache.set_cooldown(session, f"cooldown:bilibili:{account.id}:search", seconds=600)
    session.commit()

    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(
            session, platform="bilibili", keyword="指定账号", limit=20, account_id=account.id
        )
    assert exc.value.status_code == 429
    assert exc.value.code == "ACCOUNT_COOLDOWN"
    assert calls == []


# ------------------------------------------------------------ 共享预算（跨进程令牌桶）


def test_shared_bucket_is_cross_session_and_allows_large_page_cost(session):
    key = search_guard.account_bucket_key("bilibili", 1)
    # 容量 2 但请求要 4 页：大请求应能临时按 4 的容量起步，否则永远拿不到令牌。
    wait = search_guard._try_consume_bucket(
        session, key=key, cost=4, capacity=2, per_minute=60
    )
    assert wait == 0

    row = session.get(RateLimitBucket, key)
    session.refresh(row)
    assert row.tokens == pytest.approx(0.0, abs=1e-6)

    Other = sessionmaker(bind=session.get_bind(), autoflush=False, expire_on_commit=False)
    with Other() as other:
        wait2 = search_guard._try_consume_bucket(
            other, key=key, cost=1, capacity=2, per_minute=60
        )
    assert wait2 > 0, "另一个 Session（模拟另一个进程）必须共享同一个桶"


@pytest.mark.asyncio
async def test_budget_acquire_refunds_account_token_when_platform_bucket_fails(
    session, monkeypatch, enabled_rate_limit
):
    monkeypatch.setattr(settings, "search_account_budget_capacity", 2)
    monkeypatch.setattr(settings, "search_budget_capacity", 1)
    monkeypatch.setattr(settings, "search_account_rate_limit_per_minute", 60)
    monkeypatch.setattr(settings, "search_rate_limit_per_minute", 60)

    await search_guard.acquire_search_budget(
        session, platform="bilibili", account_id=9, pages=1, timeout_seconds=1
    )
    # 账号桶还剩 1 颗、平台桶已空；第二次账号能扣但平台会超时，必须把账号令牌退回。
    with pytest.raises(search_guard.SearchBudgetError):
        await search_guard.acquire_search_budget(
            session, platform="bilibili", account_id=9, pages=1, timeout_seconds=0.01
        )

    acct_key = search_guard.account_bucket_key("bilibili", 9)
    row = session.get(RateLimitBucket, acct_key)
    session.refresh(row)
    assert row.tokens == pytest.approx(1.0, abs=0.05)


@pytest.mark.asyncio
async def test_search_platform_returns_429_when_budget_exhausted(
    session, monkeypatch, enabled_rate_limit
):
    from app.services.crawl_service import KeywordSearchError, search_platform

    _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)
    monkeypatch.setattr(settings, "search_account_budget_capacity", 1)
    monkeypatch.setattr(settings, "search_account_rate_limit_per_minute", 1)
    monkeypatch.setattr(settings, "search_budget_wait_seconds", 0)

    await search_platform(session, platform="bilibili", keyword="预算一", limit=20)
    with pytest.raises(KeywordSearchError) as exc:
        await search_platform(session, platform="bilibili", keyword="预算二", limit=20)

    assert exc.value.status_code == 429
    assert exc.value.code == "SEARCH_BUDGET_EXHAUSTED"
    assert exc.value.retryable is True
    assert exc.value.retry_after_seconds > 0
    assert len(calls) == 1


# ------------------------------------------------------------ single-flight


def test_claim_inflight_is_exclusive_across_sessions_and_expires(session):
    key = "search:bilibili:test-inflight"
    owner = search_guard.claim_inflight(session, key)
    assert owner

    Other = sessionmaker(bind=session.get_bind(), autoflush=False, expire_on_commit=False)
    with Other() as other:
        assert search_guard.claim_inflight(other, key) is None
        assert search_guard.is_inflight(other, key) is True

    search_guard.release_inflight(session, key, owner)
    with Other() as other:
        owner2 = search_guard.claim_inflight(other, key)
        assert owner2
        assert search_guard.is_inflight(session, key) is True

        # 模拟进程崩溃留下的过期占位：下一次 claim 要能清掉它并接手。
        row = other.get(SearchInflight, key)
        row.expires_at = datetime.utcnow() - timedelta(seconds=10)
        other.commit()
        owner3 = search_guard.claim_inflight(session, key)
        assert owner3
        search_guard.release_inflight(session, key, owner3)


@pytest.mark.asyncio
async def test_search_platform_waits_for_inflight_cache_and_uses_it(session, monkeypatch):
    """同 key 正在被别的进程搜索时，等待方拿到它写出的缓存，不再重复打上游。"""
    from app.services.crawl_service import search_platform

    account = _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)
    key = search_guard.search_cache_key("bilibili", "并发", "popular", 20)
    owner = search_guard.claim_inflight(session, key)
    assert owner

    async def fake_wait(db, cache_key, **_kwargs):
        payload = {
            "platform": "bilibili",
            "keyword": "并发",
            "sort": "popular",
            "account_id": account.id,
            "account_name": account.display_name,
            "items": _ITEMS,
            "pages": 1,
        }
        fetch_cache.set_cache(db, cache_key, payload, ttl_seconds=600)
        db.commit()
        return payload

    monkeypatch.setattr(search_guard, "wait_for_search_cache_or_release", fake_wait)
    try:
        out = await search_platform(session, platform="bilibili", keyword="并发", limit=20)
    finally:
        search_guard.release_inflight(session, key, owner)

    assert out["cached"] is True
    assert out["count"] == 1
    assert calls == []


# ------------------------------------------------------------ limit 截断 / HTTP 头


@pytest.mark.asyncio
async def test_search_limit_is_capped_and_warned(session, monkeypatch):
    from app.services.crawl_service import search_platform

    _account(session)
    calls = _stub_search(monkeypatch, _ITEMS)

    out = await search_platform(session, platform="bilibili", keyword="大 limit", limit=100)
    assert calls[0]["limit"] == settings.search_max_limit == 50
    # 50 条按 B 站 20 条/页 = 3 页预算
    assert out["pages"] == 3
    assert "截断" in out["warning"]


def test_search_http_route_exposes_retry_after_and_error_code_headers(session, client):
    _account(session)
    fetch_cache.set_cooldown(session, search_guard.platform_risk_key("bilibili"), seconds=600)
    session.commit()

    raw = client.post("/api/ai/keys", json={"name": "guard", "scopes": ["read"]}).json()["api_key"]
    resp = client.get(
        "/api/skills/crawl-tasks/search",
        params={"platform": "bilibili", "keyword": "冷却头"},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert resp.status_code == 503, resp.text
    assert resp.headers["X-Search-Error-Code"] == "PLATFORM_RISK_COOLDOWN"
    assert resp.headers["X-Search-Retryable"] == "true"
    assert int(resp.headers["Retry-After"]) >= 1


# ------------------------------------------------------------ MCP 错误可读性


def test_mcp_raise_for_status_surfaces_retry_after_and_code():
    pytest.importorskip("mcp")
    import mcp_server.server as srv

    request = httpx.Request("GET", "http://test/api/skills/crawl-tasks/search")
    resp = httpx.Response(
        429,
        request=request,
        json={"detail": "平台限流，请稍后再试"},
        headers={
            "Retry-After": "1800",
            "X-Search-Error-Code": "PLATFORM_RATE_LIMITED",
            "X-Search-Retryable": "true",
        },
    )

    with pytest.raises(srv.BackendError) as exc:
        srv._raise_for_status(resp)

    msg = str(exc.value)
    assert exc.value.status == 429
    assert "429" in msg
    assert "1800" in msg
    assert "PLATFORM_RATE_LIMITED" in msg
    assert "retryable=true" in msg
    assert "不要立刻重试" in msg
