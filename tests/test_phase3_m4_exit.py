"""Phase 3 退出验收：并发重扫 / 并发认领 / 并发订阅 / 平台非 0 码 / QR 并发轮询。

对应审查发现 ACC1/ACC3/ACC4/ACC5/ACC8/ACC12/MOD6。每个用例都钉住一条
「以前会 500 / 静默吞掉 / 提前报成功」的路径，修复后必须给出可操作的
409/明确异常/正确终态，而不是把问题藏起来。
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import AccountCredential, PlatformAccount, Subscription


def _bili_cred(uid: str, sess: str = "s", jct: str = "j") -> dict:
    return {"sessdata": sess, "bili_jct": jct, "dedeuserid": uid}


def _create_account(client, platform: str, credential: dict, display_name: str = "") -> dict:
    r = client.post(
        "/api/accounts",
        json={
            "platform": platform,
            "display_name": display_name,
            "credential": credential,
            "skip_check": True,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ 并发重扫 ACC1


def test_credential_update_identity_conflict_is_409_and_keeps_original(client, session):
    """把 B 的凭证改成 A 的身份：409 可操作提示，且 B 的身份与凭证原样不动。"""
    a = _create_account(client, "bilibili", _bili_cred("UID_A"), "A")
    b = _create_account(client, "bilibili", _bili_cred("UID_B", sess="old-sess"), "B")

    session.expire_all()
    b_row = session.get(PlatformAccount, b["id"])
    before_cipher = b_row.credential.ciphertext
    before_status = b_row.status

    r = client.put(
        f"/api/accounts/{b['id']}/credential",
        json={"credential": _bili_cred("UID_A", sess="new-sess"), "skip_check": True},
    )
    assert r.status_code == 409, r.text
    assert f"#{a['id']}" in r.json()["detail"]
    assert "已绑定" in r.json()["detail"]

    session.expire_all()
    b_row = session.get(PlatformAccount, b["id"])
    assert b_row.external_id == "UID_B", "冲突后不能留下被改脏的身份"
    assert b_row.credential.ciphertext == before_cipher, "冲突时凭证不能已被覆盖"
    assert b_row.status == before_status


def test_check_identity_conflict_reverts_credential_and_identity(client, session, monkeypatch):
    """体检带回别人已占用的身份：409，身份回滚、刷新过的凭证也要回滚。"""
    from app.modules.base import CheckResult

    a = _create_account(client, "bilibili", _bili_cred("UID_A"), "A")
    b = _create_account(client, "bilibili", _bili_cred("UID_B", sess="orig"), "B")

    session.expire_all()
    b_before = session.get(PlatformAccount, b["id"])
    from app.core.crypto import decrypt_credential

    plain_before = decrypt_credential(b_before.credential.ciphertext)

    async def fake_check(self, credential):
        return CheckResult(ok=True, message="在线", external_id="UID_A", need_refresh=True)

    async def fake_refresh(self, credential):
        return {"sessdata": "refreshed", "bili_jct": "refreshed", "dedeuserid": "UID_A"}

    monkeypatch.setattr("app.modules.bilibili.BilibiliAdapter.check", fake_check)
    monkeypatch.setattr("app.modules.bilibili.BilibiliAdapter.refresh", fake_refresh)

    r = client.post(f"/api/accounts/{b['id']}/check")
    assert r.status_code == 409, r.text
    assert f"#{a['id']}" in r.json()["detail"]

    session.expire_all()
    b_row = session.get(PlatformAccount, b["id"])
    assert b_row.external_id == "UID_B"
    assert b_row.status == "error"
    assert decrypt_credential(b_row.credential.ciphertext) == plain_before


def test_deleted_identity_blocks_create_with_restore_hint_then_restore_works(client, session):
    """已停用账号仍占着身份：新建返回恢复提示；恢复入口可用；恢复后登录命中同一行。"""
    old = PlatformAccount(
        platform="douyin", display_name="旧号", external_id="SEC_OLD", status="deleted"
    )
    session.add(old)
    session.commit()
    old_id = old.id

    body = {
        "platform": "douyin",
        "display_name": "新号",
        "credential": {"cookie": "sessionid=abc", "sec_user_id": "SEC_OLD"},
        "skip_check": True,
    }
    r = client.post("/api/accounts", json=body)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "恢复" in detail and f"/api/accounts/{old_id}/restore" in detail

    # 默认列表不返回已停用账号；显式 include_deleted 才看到
    assert all(a["id"] != old_id for a in client.get("/api/accounts").json())
    assert any(a["id"] == old_id for a in client.get("/api/accounts?include_deleted=true").json())

    restored = client.post(f"/api/accounts/{old_id}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "unchecked"
    assert "恢复" in restored.json()["status_message"]

    again = client.post("/api/accounts", json=body)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == old_id
    assert session.query(PlatformAccount).filter_by(platform="douyin").count() == 1


# ------------------------------------------------------------------ 并发认领 MOD6


class _FakeClaimRow:
    def __init__(self, agent_name: str, token: str, until: datetime, attempts: int = 1):
        self.agent_name = agent_name
        self.lease_token = token
        self.lease_until = until
        self.attempts = attempts
        self.claimed_at = datetime.utcnow()


class _RaceStore:
    """模拟并发插入窗口：第一次 commit 撞唯一约束抛 ClaimRetry，重读时看到对方租约。"""

    label = "素材"

    def __init__(self, other):
        self.other = other
        self._raced = False
        self.commits = 0
        self.rollbacks = 0

    def get(self, asset_id):
        return self.other

    def lock(self, asset_id):
        return self.other if self._raced else None

    def new(self, asset_id):
        return _FakeClaimRow("", "", datetime.utcnow())

    def on_claimed(self, claim, agent_name):
        pass

    def on_renewed(self, claim, agent_name):
        pass

    def commit(self):
        if not self._raced:
            self._raced = True
            raise claim_lease_retry()
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def claim_lease_retry():
    from app.services.claim_lease import ClaimRetry

    return ClaimRetry()


def test_claim_race_loser_gets_conflict_not_integrity_error():
    """并发认领：输家撞唯一约束后重读看到赢家租约 → ClaimConflict（409），不泄 500。"""
    from app.services import claim_lease
    from app.services.claim_lease import ClaimConflict

    winner = _FakeClaimRow("a1", "tok-a1", datetime.utcnow() + timedelta(minutes=30))
    store = _RaceStore(winner)

    with pytest.raises(ClaimConflict) as err:
        claim_lease.claim(store, 1, agent_name="a2", lease_minutes=30, max_attempts=3)

    assert "已被 a1 认领" in str(err.value)
    assert "分钟" in str(err.value)
    assert winner.lease_token == "tok-a1", "输家不能改掉赢家的租约"
    assert store.commits == 0, "输家不能提交覆盖赢家的租约"


def test_claim_race_same_agent_renews_same_token():
    """同一 agent 撞上自己的并发请求：重读后幂等续租，token 不变、attempts 不增。"""
    from app.services import claim_lease

    own = _FakeClaimRow("a1", "tok-a1", datetime.utcnow() + timedelta(minutes=30), attempts=1)
    store = _RaceStore(own)

    outcome = claim_lease.claim(store, 1, agent_name="a1", lease_minutes=30, max_attempts=3)

    assert outcome.renewed is True
    assert outcome.claim.lease_token == "tok-a1"
    assert outcome.claim.attempts == 1
    assert store.commits == 1


def test_breakdown_claim_db_race_returns_conflict(session, monkeypatch):
    """库级竞态：本轮没看到已提交的租约，插入撞唯一约束 → ClaimRetry → 409 文案。"""
    from app.models import (
        BreakdownClaim,
        ContentItem,
        MediaAsset,
        PipelineRun,
        PipelineStep,
        ViralBreakdown,
    )
    from app.services import breakdown_claim

    c = ContentItem(
        account_id=1, platform="douyin", external_id="c1", content_type="video", author_id="A"
    )
    session.add(c)
    session.flush()
    asset = MediaAsset(
        content_id=c.id, relative_path="d/race", video_file="v.mp4", download_status="done"
    )
    session.add(asset)
    session.flush()
    run = PipelineRun(asset_id=asset.id, status="running")
    session.add(run)
    session.flush()
    session.add(
        PipelineStep(
            run_id=run.id,
            step="breakdown",
            status="external",
            depends_on=["transcribe", "understand_video"],
            payload={"asset_id": asset.id},
        )
    )
    session.add(ViralBreakdown(asset_id=asset.id, status="pending"))
    session.add(
        BreakdownClaim(
            asset_id=asset.id,
            agent_name="a1",
            lease_token="tok-a1",
            lease_until=datetime.utcnow() + timedelta(minutes=30),
            attempts=1,
        )
    )
    session.commit()
    asset_id = asset.id

    orig_lock = breakdown_claim._BreakdownStore.lock
    calls = {"n": 0}

    def flaky_lock(self, aid):
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # 模拟并发窗口：本轮读不到对方刚提交的行
        return orig_lock(self, aid)

    monkeypatch.setattr(breakdown_claim._BreakdownStore, "lock", flaky_lock)

    with pytest.raises(breakdown_claim.ClaimConflict) as err:
        breakdown_claim.claim_breakdown(session, asset_id, agent_name="a2")

    assert "已被 a1 认领" in str(err.value)
    assert calls["n"] >= 2, "撞约束后必须重读重判"
    row = session.scalar(select(BreakdownClaim).where(BreakdownClaim.asset_id == asset_id))
    session.refresh(row)
    assert row.lease_token == "tok-a1"
    assert row.agent_name == "a1"


# ------------------------------------------------------------------ 订阅重复/并发 ACC8 ACC12


def _active_account(session, platform: str = "bilibili", external_id: str = "UID_SUB") -> PlatformAccount:
    account = PlatformAccount(
        platform=platform, display_name="订阅号", external_id=external_id, status="active"
    )
    session.add(account)
    session.flush()
    account.credential = AccountCredential(ciphertext="x")
    session.commit()
    return account


def test_duplicate_subscription_returns_409_and_archived_hints_restore(client, session):
    account = _active_account(session)
    body = {"account_id": account.id, "source_type": "watch_later", "remote_id": "watch_later"}

    first = client.post("/api/subscriptions", json=body)
    assert first.status_code == 200, first.text
    sub_id = first.json()["id"]

    dup = client.post("/api/subscriptions", json=body)
    assert dup.status_code == 409, dup.text
    assert "订阅已存在" in dup.json()["detail"]
    assert f"#{sub_id}" in dup.json()["detail"]

    archived = client.delete(f"/api/subscriptions/{sub_id}")
    assert archived.status_code == 200, archived.text

    dup2 = client.post("/api/subscriptions", json=body)
    assert dup2.status_code == 409, dup2.text
    assert "已归档" in dup2.json()["detail"]
    assert f"/api/subscriptions/{sub_id}/restore" in dup2.json()["detail"]

    restored = client.post(f"/api/subscriptions/{sub_id}/restore")
    assert restored.status_code == 200, restored.text

    dup3 = client.post("/api/subscriptions", json=body)
    assert dup3.status_code == 409, dup3.text
    assert "订阅已存在" in dup3.json()["detail"]


def test_subscription_create_race_maps_integrity_error_to_409(client, session, monkeypatch):
    """并发窗口：预查漏掉，提交撞唯一约束 → 回读后给 409 文案，不能 500。"""
    import app.api.subscriptions as subs_api
    from app.services import subscription_service

    account = _active_account(session, external_id="UID_RACE")
    body = {"account_id": account.id, "source_type": "watch_later", "remote_id": "watch_later"}
    existing = client.post("/api/subscriptions", json=body)
    assert existing.status_code == 200, existing.text
    sub_id = existing.json()["id"]

    real_find = subscription_service.find_exact
    calls = {"n": 0}

    def flaky_find(db, account_id, source_type, remote_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # 模拟预查时还看不到对方刚提交的行
        return real_find(db, account_id, source_type, remote_id)

    monkeypatch.setattr(subs_api, "find_exact", flaky_find)

    r = client.post("/api/subscriptions", json=body)
    assert r.status_code == 409, r.text
    assert f"#{sub_id}" in r.json()["detail"]
    assert calls["n"] >= 2, "IntegrityError 之后必须回读并翻译成可操作的 409"


def test_get_singleton_prefers_active_and_converges_duplicates(client, session):
    from app.services.subscription_service import get_singleton

    account = _active_account(session, external_id="UID_SINGLE")
    a = Subscription(
        account_id=account.id,
        platform="bilibili",
        source_type="watch_later",
        remote_id="wl-old",
        enabled=True,
    )
    b = Subscription(
        account_id=account.id,
        platform="bilibili",
        source_type="watch_later",
        remote_id="wl-new",
        enabled=True,
    )
    session.add_all([a, b])
    session.commit()
    keep_id, extra_id = a.id, b.id

    got = get_singleton(session, account.id, "watch_later")
    assert got.id == keep_id

    session.expire_all()
    extra = session.get(Subscription, extra_id)
    assert extra.deleted_at is not None, "多出来的活跃重复行必须被归档"
    assert extra.enabled is False

    switches = client.get(f"/api/accounts/{account.id}/sync-switches").json()["switches"]
    watch_later = next(s for s in switches if s["key"] == "watch_later")
    assert watch_later["subscription_id"] == keep_id
    assert watch_later["enabled"] is True


def test_get_or_create_singleton_reuses_row_after_integrity_error(session, monkeypatch):
    from app.services import subscription_service
    from app.services.subscription_service import get_or_create_singleton

    account = _active_account(session, external_id="UID_GETORCREATE")
    row = Subscription(
        account_id=account.id,
        platform="bilibili",
        source_type="watch_later",
        remote_id="watch_later",
        enabled=False,
    )
    session.add(row)
    session.commit()
    row_id = row.id

    real_get = subscription_service.get_singleton
    calls = {"n": 0}

    def flaky_get(db, account_id, source_type):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return real_get(db, account_id, source_type)

    monkeypatch.setattr(subscription_service, "get_singleton", flaky_get)

    reused = get_or_create_singleton(
        session,
        account_id=account.id,
        platform="bilibili",
        source_type="watch_later",
        remote_id="watch_later",
        title="稍后再看",
    )
    assert reused.id == row_id
    assert isinstance(reused, Subscription)


# ------------------------------------------------------------------ 平台非 0 状态码 ACC3


class _FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.cookies = {}

    def json(self):
        return self._payload


class _FakeHttpClient:
    def __init__(self, resp):
        self._resp = resp

    async def get(self, *args, **kwargs):
        return self._resp


class _FakeHttpCtx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return _FakeHttpClient(self._resp)

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,exc_type",
    [
        ({"code": -101, "message": "账号未登录"}, "PlatformAuthError"),
        ({"code": -352, "message": "风控校验失败"}, "PlatformRateLimitError"),
        ({"code": 12345, "message": "服务繁忙"}, "PlatformApiError"),
    ],
)
async def test_bilibili_nonzero_envelope_code_is_not_swallowed(monkeypatch, payload, exc_type):
    """B站非 0 业务码必须抛对应异常，不能像旧实现那样静默返回 [] 当成功。"""
    from app.modules import bilibili
    from app.modules import platform_http

    expected = getattr(platform_http, exc_type)
    monkeypatch.setattr(bilibili, "_http", lambda: _FakeHttpCtx(_FakeResp(payload)))

    with pytest.raises(expected):
        await bilibili.BilibiliAdapter().list_sources(
            {"sessdata": "s", "bili_jct": "j", "dedeuserid": "42"}, "favorite"
        )


@pytest.mark.asyncio
async def test_douyin_nonzero_status_code_maps_to_platform_error():
    from app.modules.platform_http import PlatformAuthError, check_envelope

    with pytest.raises(PlatformAuthError):
        check_envelope("douyin", {"status_code": 8, "status_msg": "未登录"}, context="测试")


# ------------------------------------------------------------------ QR 并发轮询 ACC4 ACC5


def _install_qr_adapter(monkeypatch, platform, poll_result):
    from app.modules.base import QrStart

    adapter_cls = __import__(f"app.modules.{platform}", fromlist=["x"]).__dict__[
        {"douyin": "DouyinAdapter", "bilibili": "BilibiliAdapter"}[platform]
    ]

    async def fake_start(self):
        return QrStart(session_data={"k": "v"}, qr_image_b64="aGk=")

    async def fake_poll(self, session_data):
        return poll_result

    monkeypatch.setattr(adapter_cls, "qr_start", fake_start)
    monkeypatch.setattr(adapter_cls, "qr_poll", fake_poll)


def test_qr_session_begin_verify_single_winner_and_replay():
    from app.services import qr_sessions

    sid = qr_sessions.create("douyin", {"k": "v"})
    try:
        assert qr_sessions.begin_verify(sid) == "claimed"
        assert qr_sessions.begin_verify(sid) == "busy", "并发轮询不能都抢到处理权"
        assert qr_sessions.terminal_status(sid) is None, "verifying 期间不能提前给终态"

        qr_sessions.finish_qr(sid, "success", 9, "在线")
        assert qr_sessions.terminal_status(sid) == ("success", "在线", 9)
        assert qr_sessions.begin_verify(sid) == "ended"
    finally:
        qr_sessions.remove(sid)


def test_qr_poll_while_verifying_returns_pending_not_success(client, session, monkeypatch):
    """一轮正在验活落库时，并发轮询只能收到 pending「正在完成登录校验」。"""
    from app.modules.base import QrPoll
    from app.services import qr_sessions

    poll = QrPoll(
        status="success",
        message="登录成功",
        credential={"cookie": "sessionid=abc"},
        external_id="SEC_CONCURRENT",
        display_name="并发号",
    )
    _install_qr_adapter(monkeypatch, "douyin", poll)

    created = client.post("/api/accounts/qr-login", json={"platform": "douyin"})
    assert created.status_code == 200, created.text
    sid = created.json()["session_id"]

    try:
        # 另一轮已抢到处理权，正在落库/验活（尚未 finish_qr）
        assert qr_sessions.begin_verify(sid) == "claimed"

        r = client.get(f"/api/accounts/qr-login/{sid}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "pending", body
        assert "正在完成登录校验" in body["message"]
        assert body.get("account_id") is None
        assert session.scalars(select(PlatformAccount)).all() == [], "不能重复落库账号"

        qr_sessions.finish_qr(sid, "success", 7, "在线（已通过真实验证）")

        replay = client.get(f"/api/accounts/qr-login/{sid}").json()
        assert replay["status"] == "success"
        assert replay["account_id"] == 7
    finally:
        qr_sessions.remove(sid)


def test_qr_captcha_extends_shared_deadline(client, monkeypatch):
    """命中滑块时 extend_seconds 把会话绝对截止时间延后，expires_in 同步变大。"""
    from app.modules.base import QrPoll
    from app.services import qr_sessions

    poll = QrPoll(status="captcha", message="请完成安全验证", extend_seconds=300)
    _install_qr_adapter(monkeypatch, "douyin", poll)

    created = client.post("/api/accounts/qr-login", json={"platform": "douyin"})
    assert created.status_code == 200, created.text
    sid = created.json()["session_id"]
    assert created.json()["expires_in"] > 0

    try:
        # 模拟「用户很晚才碰到滑块」：会话只剩 10 秒，extend_seconds 必须把它拉回 300 秒。
        import time as _time

        qr_sessions._sessions[sid].deadline_at = _time.time() + 10

        r = client.get(f"/api/accounts/qr-login/{sid}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "captcha"
        assert body["expires_in"] >= 250, "会话截止时间必须被 captcha 延长"
        sess = qr_sessions.get(sid)
        assert sess is not None and sess.phase == "confirming"
    finally:
        qr_sessions.remove(sid)


def test_qr_terminal_error_replay_keeps_account_id(client):
    from app.services import qr_sessions

    sid = qr_sessions.create("douyin", {"k": "v"})
    try:
        qr_sessions.finish_qr(sid, "error", 12, "登录成功但验证失败")
        r = client.get(f"/api/accounts/qr-login/{sid}").json()
        assert r["status"] == "error"
        assert r["account_id"] == 12
        assert "验证失败" in r["message"]
    finally:
        qr_sessions.remove(sid)
