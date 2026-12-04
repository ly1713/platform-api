"""「打开同步 = 会下载」必须是后端不变量，而不只是前端文案。

背景：``subscription`` 有 ``sync_videos``（拉不拉内容）与 ``auto_download``（下不下）
两个字段。只打开前者时，同步会往 ``content_item`` 写行，但**不会**建 ``media_asset``；
而素材库 ``GET /api/assets`` 是 ``MediaAsset JOIN ContentItem``，于是用户看到
「同步成功」却什么都找不到。NAS 上实测曾出现 133 条这样的孤儿内容。

所以本文件守三件事，任何一条被破坏都说明收拢退化了：
1. 三个写入入口（关注博主 PUT、订阅 PATCH、Skill 通道）写 ``sync_videos`` 时，
   ``auto_download`` 必须跟着一起变；
2. 收拢之后，真的跑一次同步，内容必须在素材库里**查得到**（端到端，不是字段断言）；
3. 归档/复原不动这个意图（用户原来怎么设，复原后还是怎么设）。
"""

import asyncio

import pytest
from sqlalchemy import select

from app.models import (
    AccountCredential,
    ContentItem,
    JobQueue,
    MediaAsset,
    PlatformAccount,
    Subscription,
)
from app.services import sync_service


def _account(session, platform="douyin"):
    from app.core.crypto import encrypt_credential

    acc = PlatformAccount(
        platform=platform, display_name="主号", credential_kind="cookie", status="active"
    )
    session.add(acc)
    session.flush()
    acc.credential = AccountCredential(
        ciphertext=encrypt_credential({"cookie": "c=1", "sec_user_id": "SEC1"})
    )
    session.commit()
    session.refresh(acc)
    return acc


def _creator(session, acc, *, sync_videos=False, auto_download=False):
    sub = Subscription(
        account_id=acc.id,
        platform=acc.platform,
        source_type="creator",
        remote_id="AUTHOR1",
        title="某博主",
        enabled=True,
        sync_videos=sync_videos,
        auto_download=auto_download,
    )
    session.add(sub)
    session.commit()
    session.refresh(sub)
    return sub


def _patch_fetch(monkeypatch, platform, items):
    async def fake_fetch(self, credential, source_type, remote_id, limit):
        return list(items)

    monkeypatch.setattr(
        f"app.modules.{platform}.{platform.capitalize()}Adapter.fetch_source",
        fake_fetch,
        raising=False,
    )


def _item(ext):
    return {
        "external_id": ext,
        "content_type": "video",
        "title": f"t-{ext}",
        "url": f"https://example.invalid/{ext}.mp4",
    }


# ------------------------------------------------- 1. 三个入口：写一个等于写两个


def test_followed_creator_put_writes_both_switches(client, session):
    """关注博主接口打开 sync_videos，auto_download 必须同时为真。"""
    acc = _account(session)
    sub = _creator(session, acc)

    r = client.put(f"/api/followed-creators/{sub.id}", json={"sync_videos": True})
    assert r.status_code == 200, r.text
    assert r.json()["sync_videos"] is True

    session.expire_all()
    row = session.get(Subscription, sub.id)
    assert row.sync_videos is True and row.auto_download is True, (
        "只写 sync_videos 会造出素材库里看不见的孤儿内容"
    )


def test_subscription_patch_writes_both_switches(client, session):
    """订阅 PATCH 只带 sync_videos 时，auto_download 也要一起打开。"""
    acc = _account(session)
    sub = _creator(session, acc)

    r = client.patch(f"/api/subscriptions/{sub.id}", json={"sync_videos": True})
    assert r.status_code == 200, r.text
    session.expire_all()
    row = session.get(Subscription, sub.id)
    assert row.sync_videos is True and row.auto_download is True


def test_skill_channel_writes_both_switches(client, session):
    """AI/MCP 的 Skill 通道走的是同一条逻辑，不能成为旁路。"""
    acc = _account(session)
    sub = _creator(session, acc)
    raw = client.post("/api/ai/keys", json={"name": "sync-intent", "scopes": ["operate"]}).json()[
        "api_key"
    ]
    H = {"Authorization": f"Bearer {raw}"}

    r = client.post(
        f"/api/skills/followed-creators/{sub.id}/update",
        json={"sync_videos": True},
        headers=H,
    )
    assert r.status_code == 200, r.text
    session.expire_all()
    row = session.get(Subscription, sub.id)
    assert row.sync_videos is True and row.auto_download is True


def test_turning_sync_off_closes_both_switches(client, session):
    acc = _account(session)
    sub = _creator(session, acc, sync_videos=True, auto_download=True)

    client.put(f"/api/followed-creators/{sub.id}", json={"sync_videos": False})
    session.expire_all()
    row = session.get(Subscription, sub.id)
    assert row.sync_videos is False and row.auto_download is False


def test_favorite_subscription_has_no_second_switch(client, session):
    """收藏夹只有一个开关，收拢逻辑不该给它凭空加一层。"""
    acc = _account(session)
    sub = Subscription(
        account_id=acc.id, platform=acc.platform, source_type="favorite",
        remote_id="FAV1", title="收藏夹", enabled=True, auto_download=True,
    )
    session.add(sub)
    session.commit()
    session.refresh(sub)

    client.patch(f"/api/subscriptions/{sub.id}", json={"enabled": True})
    session.expire_all()
    row = session.get(Subscription, sub.id)
    assert row.sync_videos is False, "收藏夹没有 sync_videos 语义，不能被顺手打开"
    assert row.auto_download is True


# ------------------ 1b. 收藏 / 稍后再看：账号级开关打开也要会下载（62 条孤儿的来源）


def test_account_favorite_switch_on_means_download_too(client, session):
    """账号级「收藏同步」打开后，auto_download 必须同时为真。

    NAS 上 133 条孤儿内容里有 62 条来自收藏——账号级开关只写了 ``enabled``，
    同步照常往 ``content_item`` 写行，却不建 ``media_asset``。用户界面上只有
    「收藏同步」一个开关，所以它必须等于「同步并下载」。
    """
    acc = _account(session)

    r = client.put(f"/api/accounts/{acc.id}/sync-switches/favorite", json={"enabled": True})
    assert r.status_code == 200, r.text

    session.expire_all()
    row = session.scalars(select(Subscription).where(Subscription.source_type == "favorite")).one()
    assert row.enabled is True
    assert row.auto_download is True, "账号级收藏开关只写 enabled 会造出素材库看不见的孤儿"


def test_account_favorite_switch_off_also_stops_downloads(client, session):
    acc = _account(session)
    client.put(f"/api/accounts/{acc.id}/sync-switches/favorite", json={"enabled": True})
    client.put(f"/api/accounts/{acc.id}/sync-switches/favorite", json={"enabled": False})

    session.expire_all()
    row = session.scalars(select(Subscription).where(Subscription.source_type == "favorite")).one()
    assert row.enabled is False and row.auto_download is False

    # 再打开：复用同一行，两个字段一起回来
    client.put(f"/api/accounts/{acc.id}/sync-switches/favorite", json={"enabled": True})
    session.expire_all()
    row = session.get(Subscription, row.id)
    assert row.enabled is True and row.auto_download is True


def test_watch_later_switch_on_means_download_too(client, session):
    """B站「稍后再看」是同一套账号级开关，必须同样收拢。"""
    acc = _account(session, platform="bilibili")
    sub = Subscription(
        account_id=acc.id, platform="bilibili", source_type="watch_later",
        remote_id="WL1", title="稍后再看", enabled=False,
    )
    session.add(sub)
    session.commit()

    client.put(f"/api/accounts/{acc.id}/sync-switches/watch_later", json={"enabled": True})
    session.expire_all()
    row = session.scalars(
        select(Subscription).where(Subscription.source_type == "watch_later")
    ).one()
    assert row.enabled is True and row.auto_download is True
    assert row.sync_videos is False, "稍后再看没有第二层开关，不该被顺手打开"


def test_favorite_switch_actually_produces_visible_assets(client, session, monkeypatch):
    """端到端：账号级收藏开关打开 → 跑真实同步 → 素材库查得到。"""
    acc = _account(session)
    _patch_fetch(monkeypatch, "douyin", [_item("fav1"), _item("fav2")])

    assert client.put(
        f"/api/accounts/{acc.id}/sync-switches/favorite", json={"enabled": True}
    ).status_code == 200
    session.expire_all()
    sub = session.scalars(select(Subscription).where(Subscription.source_type == "favorite")).one()

    asyncio.run(sync_service.run_subscription_sync(session, sub))

    assert len(session.scalars(select(ContentItem)).all()) == 2
    assert len(session.scalars(select(MediaAsset)).all()) == 2
    rows = client.get("/api/assets").json()
    listed = rows["items"] if isinstance(rows, dict) else rows
    assert len(listed) == 2, f"收藏同步后素材库应看到 2 条，实际 {len(listed)} 条"


# ------------------------------------- 2. 端到端：收拢之后素材库里真的查得到


def test_sync_after_toggle_makes_content_visible_in_asset_library(
    client, session, monkeypatch
):
    """真实跑一次同步：打开同步 → 内容进 content_item **且** media_asset。"""
    acc = _account(session)
    sub = _creator(session, acc)
    _patch_fetch(monkeypatch, "douyin", [_item("v1"), _item("v2")])

    # 通过接口打开（模拟用户点开关），而不是直接改字段
    assert client.put(
        f"/api/followed-creators/{sub.id}", json={"sync_videos": True}
    ).status_code == 200
    session.expire_all()

    asyncio.run(sync_service.run_subscription_sync(session, session.get(Subscription, sub.id)))

    contents = session.scalars(select(ContentItem)).all()
    assets = session.scalars(select(MediaAsset)).all()
    assert len(contents) == 2
    assert len(assets) == 2, "每条内容都必须有 media_asset，否则素材库是空的"
    assert {a.content_id for a in assets} == {c.id for c in contents}

    jobs = session.scalars(select(JobQueue).where(JobQueue.job_type == "download")).all()
    assert len(jobs) == 2

    # 素材库接口（MediaAsset JOIN ContentItem）真的能列出来
    rows = client.get("/api/assets").json()
    listed = rows["items"] if isinstance(rows, dict) else rows
    assert len(listed) == 2, f"素材库应看到 2 条，实际 {len(listed)} 条"


def test_legacy_half_state_is_still_explained_not_silently_empty(
    client, session, monkeypatch
):
    """历史上「只拉不下载」的行仍存在：这是范围边界，不是本次要改的行为。

    明确记录：本次收拢只保证**今后**不再产生半吊子状态；存量孤儿内容需要一次
    回填（补 ``auto_download`` 或补 ``media_asset``），不在本测试的覆盖里。
    """
    acc = _account(session)
    sub = _creator(session, acc, sync_videos=True, auto_download=False)
    _patch_fetch(monkeypatch, "douyin", [_item("legacy1")])

    asyncio.run(sync_service.run_subscription_sync(session, session.get(Subscription, sub.id)))

    assert len(session.scalars(select(ContentItem)).all()) == 1
    assert session.scalars(select(MediaAsset)).all() == []


# ----------------------------------------------- 3. 归档/复原不猜用户的意图


@pytest.mark.parametrize("archived_intent", [True, False])
def test_archive_restore_keeps_sync_intent(client, session, archived_intent):
    acc = _account(session)
    sub = _creator(
        session, acc, sync_videos=archived_intent, auto_download=archived_intent
    )

    assert client.delete(f"/api/followed-creators/{sub.id}").status_code == 200
    assert client.post(f"/api/followed-creators/{sub.id}/restore").status_code == 200

    session.expire_all()
    row = session.get(Subscription, sub.id)
    assert row.sync_videos is archived_intent
    assert row.auto_download is archived_intent
