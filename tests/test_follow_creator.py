"""搜索后的关注/追更写路径：搜索结果 → 关注博主（web / skills / MCP）。

守几条真实使用约束：
- 结果里的 platform + author_id 能直接关注，并落 creator_profile，关注列表立刻可见；
- 幂等：重复关注不建第二行，不覆盖已有同步开关/自定义标题；
- 归档行按用户显式关注意图复原，并重新启用来源关系；
- 快手等无 creator 能力的平台明确 422，不建「永远不会同步」的僵尸订阅；
- 搜索缓存命中时也要动态显示 followed，关注后立即可见。
"""

from datetime import datetime

import pytest
from sqlalchemy import select

from app.models import (
    AccountCredential,
    ApiCallLog,
    ContentItem,
    ContentSource,
    CreatorProfile,
    PlatformAccount,
    Subscription,
)


def _account(
    session,
    platform="bilibili",
    *,
    display_name="主号",
    status="active",
    sync_enabled=True,
    is_system=False,
    with_credential=False,
):
    acc = PlatformAccount(
        platform=platform,
        display_name=display_name,
        credential_kind="cookie",
        status=status,
        sync_enabled=sync_enabled,
        is_system=is_system,
    )
    session.add(acc)
    session.commit()
    session.refresh(acc)
    if with_credential:
        from app.core.crypto import encrypt_credential

        session.add(
            AccountCredential(
                account_id=acc.id,
                ciphertext=encrypt_credential({"cookie": "SESSDATA=x"}),
            )
        )
        session.commit()
    return acc


def _follow_body(acc, **extra):
    body = {
        "platform": acc.platform,
        "author_id": "42",
        "author_name": "老饭骨",
        "account_id": acc.id,
    }
    body.update(extra)
    return body


@pytest.mark.parametrize("platform", ["bilibili", "douyin", "xhs", "zhihu", "youtube", "x", "reddit"])
def test_follow_creator_accepts_all_creator_platforms(client, session, platform):
    acc = _account(session, platform=platform)

    r = client.post("/api/followed-creators", json=_follow_body(acc))

    assert r.status_code == 200, r.text
    data = r.json()
    assert data["id"] > 0
    assert data["account_id"] == acc.id
    assert data["platform"] == platform
    assert data["author_id"] == "42"
    assert data["author_name"] == "老饭骨"
    assert data["sync_enabled"] is True
    assert data["sync_videos"] is False
    assert data["full_sync"] is False
    assert data["profile_id"] is not None

    sub = session.get(Subscription, data["id"])
    assert sub is not None
    assert sub.source_type == "creator"
    assert sub.enabled is True
    assert sub.sync_videos is False
    assert sub.auto_download is False
    profile = session.scalar(
        select(CreatorProfile).where(
            CreatorProfile.platform == platform, CreatorProfile.author_id == "42"
        )
    )
    assert profile is not None and profile.author_name == "老饭骨"

    listed = client.get(f"/api/followed-creators?account_id={acc.id}").json()
    assert [row["id"] for row in listed] == [data["id"]]


def test_follow_creator_is_idempotent_and_preserves_existing_switch_and_title(client, session):
    acc = _account(session)
    first = client.post("/api/followed-creators", json=_follow_body(acc)).json()

    # 用户先打开视频同步，并给订阅加了自定义标题
    assert client.put(
        f"/api/followed-creators/{first['id']}", json={"sync_videos": True}
    ).status_code == 200
    sub = session.get(Subscription, first["id"])
    session.refresh(sub)
    sub.title = "我的备注"
    session.commit()

    second = client.post(
        "/api/followed-creators",
        json=_follow_body(acc, author_name="新昵称", sync_videos=False),
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["id"] == first["id"]
    assert body["sync_videos"] is True
    assert body["author_name"] == "新昵称"

    session.expire_all()
    rows = session.scalars(select(Subscription)).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.enabled is True
    assert row.sync_videos is True and row.auto_download is True
    assert row.title == "我的备注"


def test_follow_creator_sync_videos_opens_both_flags(client, session):
    acc = _account(session)
    r = client.post(
        "/api/followed-creators", json=_follow_body(acc, sync_videos=True)
    )
    assert r.status_code == 200, r.text
    assert r.json()["sync_videos"] is True
    sub = session.get(Subscription, r.json()["id"])
    assert sub.enabled is True
    assert sub.sync_videos is True and sub.auto_download is True


def test_follow_creator_revives_archived_creator_and_reactivates_sources(client, session):
    acc = _account(session)
    fc = client.post("/api/followed-creators", json=_follow_body(acc)).json()

    content = ContentItem(
        platform=acc.platform,
        external_id="bv1",
        title="视频",
        account_id=acc.id,
    )
    session.add(content)
    session.flush()
    source = ContentSource(
        content_id=content.id,
        account_id=acc.id,
        subscription_id=fc["id"],
        active=True,
    )
    session.add(source)
    session.commit()

    assert client.delete(f"/api/followed-creators/{fc['id']}").status_code == 200
    session.expire_all()
    assert session.get(Subscription, fc["id"]).deleted_at is not None
    assert session.get(ContentSource, source.id).active is False

    r = client.post("/api/followed-creators", json=_follow_body(acc))
    assert r.status_code == 200, r.text
    assert r.json()["id"] == fc["id"]
    assert r.json()["archived_at"] is None

    session.expire_all()
    row = session.get(Subscription, fc["id"])
    assert row.deleted_at is None and row.enabled is True
    assert session.get(ContentSource, source.id).active is True
    assert session.query(Subscription).count() == 1
    assert client.get("/api/followed-creators", params={"archived": "true"}).json() == []


@pytest.mark.parametrize("platform", ["kuaishou", "wechat_mp", "myspace"])
def test_follow_creator_rejects_unsupported_platforms(client, session, platform):
    if platform in {"kuaishou", "wechat_mp"}:
        _account(session, platform=platform)
    r = client.post(
        "/api/followed-creators",
        json={"platform": platform, "author_id": "42", "author_name": "作者"},
    )
    assert r.status_code == 422, r.text
    assert session.query(Subscription).count() == 0


def test_follow_creator_validates_author_id(client, session):
    acc = _account(session)
    blank = client.post(
        "/api/followed-creators",
        json={"platform": "bilibili", "author_id": "   ", "account_id": acc.id},
    )
    assert blank.status_code == 422
    assert "author_id" in blank.json()["detail"]

    too_long = client.post(
        "/api/followed-creators",
        json={"platform": "bilibili", "author_id": "x" * 129, "account_id": acc.id},
    )
    assert too_long.status_code == 422
    assert session.query(Subscription).count() == 0


def test_follow_creator_validates_account(client, session):
    acc = _account(session, platform="bilibili")

    unknown = client.post(
        "/api/followed-creators",
        json={"platform": "bilibili", "author_id": "42", "account_id": 99999},
    )
    assert unknown.status_code == 404

    mismatch = client.post(
        "/api/followed-creators",
        json={"platform": "douyin", "author_id": "42", "account_id": acc.id},
    )
    assert mismatch.status_code == 422
    assert "不一致" in mismatch.json()["detail"]

    inactive = _account(session, platform="douyin", display_name="停用", status="disabled")
    r = client.post(
        "/api/followed-creators",
        json={"platform": "douyin", "author_id": "42", "account_id": inactive.id},
    )
    assert r.status_code == 422

    system = _account(session, platform="xhs", display_name="系统", is_system=True)
    r = client.post(
        "/api/followed-creators",
        json={"platform": "xhs", "author_id": "42", "account_id": system.id},
    )
    assert r.status_code == 422
    assert session.query(Subscription).count() == 0


def test_follow_creator_without_account_is_actionable_409(client):
    r = client.post(
        "/api/followed-creators",
        json={"platform": "bilibili", "author_id": "42", "author_name": "老饭骨"},
    )
    assert r.status_code == 409, r.text
    assert "登录" in r.json()["detail"]


def test_follow_creator_auto_picks_active_sync_enabled_account(client, session):
    dormant = _account(
        session, platform="bilibili", display_name="沉默期", sync_enabled=False
    )
    online = _account(session, platform="bilibili", display_name="在线", sync_enabled=True)

    r = client.post(
        "/api/followed-creators",
        json={"platform": "bilibili", "author_id": "42", "author_name": "老饭骨"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["account_id"] == online.id
    assert r.json()["account_id"] != dormant.id


def test_follow_creator_skills_endpoint_requires_write_scope_and_logs(client, session):
    acc = _account(session)
    read_key = client.post(
        "/api/ai/keys", json={"name": "read-only", "scopes": ["read"]}
    ).json()["api_key"]
    read_headers = {"Authorization": f"Bearer {read_key}"}
    denied = client.post(
        "/api/skills/followed-creators",
        json=_follow_body(acc),
        headers=read_headers,
    )
    assert denied.status_code == 403

    write_key = client.post(
        "/api/ai/keys", json={"name": "operator", "scopes": ["operate"]}
    ).json()["api_key"]
    write_headers = {"Authorization": f"Bearer {write_key}"}
    ok = client.post(
        "/api/skills/followed-creators",
        json=_follow_body(acc),
        headers=write_headers,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["author_id"] == "42"

    log = session.scalar(
        select(ApiCallLog).where(ApiCallLog.tool == "follow_creator").order_by(ApiCallLog.id.desc())
    )
    assert log is not None and log.status == "ok"


@pytest.mark.asyncio
async def test_search_results_show_follow_state_even_from_cache(session, monkeypatch):
    from app.modules import crawler
    from app.api.followed_creators import follow_creator_projection
    from app.services.crawl_service import search_platform

    acc = _account(session, with_credential=True)

    async def fake_search(**_kwargs):
        return [
            {
                "external_id": "BV1",
                "content_type": "video",
                "title": "露营 4K",
                "author_id": "42",
                "author_name": "老饭骨",
                "url": "https://www.bilibili.com/video/BV1",
                "metrics": {"play": 10},
            },
            {
                "external_id": "BV2",
                "content_type": "video",
                "title": "雨天露营",
                "author_id": "43",
                "author_name": "另一个人",
                "url": "https://www.bilibili.com/video/BV2",
                "metrics": {"play": 5},
            },
        ]

    monkeypatch.setattr(crawler, "search", fake_search)

    first = await search_platform(session, platform="bilibili", keyword="露营", limit=20)
    assert [item["followed"] for item in first["items"]] == [False, False]
    assert all(item["followed_creator_id"] is None for item in first["items"])

    fc = follow_creator_projection(
        session,
        platform="bilibili",
        author_id="42",
        author_name="老饭骨",
        account_id=acc.id,
    )
    second = await search_platform(session, platform="bilibili", keyword="露营", limit=20)
    assert second["cached"] is True
    assert second["items"][0]["followed"] is True
    assert second["items"][0]["followed_creator_id"] == fc["id"]
    assert second["items"][1]["followed"] is False

    # 归档后不算已关注（再点 follow 会走复原）
    sub = session.get(Subscription, fc["id"])
    sub.deleted_at = datetime.utcnow()
    sub.enabled = False
    session.commit()
    third = await search_platform(session, platform="bilibili", keyword="露营", limit=20)
    assert third["items"][0]["followed"] is False


def test_mcp_follow_creator_exposes_params_and_posts_expected_body(monkeypatch):
    pytest.importorskip("mcp")
    import inspect
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    params = set(inspect.signature(server.follow_creator).parameters)
    assert {"platform", "author_id", "author_name", "account_id", "sync_videos"} <= params

    calls = []

    def fake_post(path, body=None, params=None, **kwargs):
        calls.append({"path": path, "body": body})
        return {"id": 7}

    monkeypatch.setattr(server, "_post", fake_post)

    assert server.follow_creator(
        platform="bilibili",
        author_id="42",
        author_name="老饭骨",
        account_id=3,
        sync_videos=True,
    ) == {"id": 7}
    assert calls[0] == {
        "path": "/api/skills/followed-creators",
        "body": {
            "platform": "bilibili",
            "author_id": "42",
            "author_name": "老饭骨",
            "sync_videos": True,
            "account_id": 3,
        },
    }

    server.follow_creator(platform="zhihu", author_id="token1")
    assert calls[1]["body"] == {
        "platform": "zhihu",
        "author_id": "token1",
        "author_name": "",
        "sync_videos": False,
    }
