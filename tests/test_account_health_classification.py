"""账号体检失败分类：只有确认登录态失效才标 expired，网络/风控/未知只标 error。"""

import httpx
import pytest

from app.modules.base import (
    CHECK_FAILURE_AUTH,
    CHECK_FAILURE_RISK,
    CHECK_FAILURE_TRANSIENT,
    CHECK_FAILURE_UNKNOWN,
    CheckResult,
)


def _seed_account(session, platform="bilibili", credential=None):
    from app.core.crypto import encrypt_credential
    from app.models import AccountCredential, PlatformAccount

    account = PlatformAccount(platform=platform, display_name="t", external_id="u1")
    session.add(account)
    session.flush()
    account.credential = AccountCredential(
        ciphertext=encrypt_credential(
            credential or {"sessdata": "s" * 12, "bili_jct": "j", "sec_user_id": "SEC"}
        )
    )
    session.commit()
    return account


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (CHECK_FAILURE_AUTH, "expired"),
        (CHECK_FAILURE_RISK, "error"),
        (CHECK_FAILURE_TRANSIENT, "error"),
        (CHECK_FAILURE_UNKNOWN, "error"),
        ("", "error"),
    ],
)
async def test_check_account_maps_failure_kind(session, monkeypatch, kind, expected):
    from app.modules import get_adapter
    from app.services.account_health import check_account

    account = _seed_account(session)

    async def fake_check(self, credential):
        return CheckResult(ok=False, message="失败", failure_kind=kind)

    monkeypatch.setattr(type(get_adapter("bilibili")), "check", fake_check)

    await check_account(account)
    assert account.status == expected


def test_manual_check_transient_failure_is_error_not_expired(client, session, monkeypatch):
    from app.modules.base import CheckResult

    account = _seed_account(session)

    async def fake_check(self, credential):
        return CheckResult(
            ok=False, message="请求失败: timeout", failure_kind=CHECK_FAILURE_TRANSIENT
        )

    monkeypatch.setattr("app.modules.bilibili.BilibiliAdapter.check", fake_check)

    r = client.post(f"/api/accounts/{account.id}/check")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is False
    assert r.json()["status"] == "error"
    session.expire_all()
    assert session.get(type(account), account.id).status == "error"


class _Resp:
    def __init__(self, status_code=200, payload=None, exc=None):
        self.status_code = status_code
        self._payload = payload
        self._exc = exc
        self.text = ""

    def json(self):
        if self._exc is not None:
            raise self._exc
        return self._payload


class _Ctx:
    def __init__(self, resp):
        self.resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **k):
        return self.resp

    async def post(self, *a, **k):
        return self.resp


@pytest.mark.asyncio
async def test_xhs_check_classifies_http_errors(monkeypatch):
    from app.core import rate_limit
    from app.modules import get_adapter

    adapter = get_adapter("xhs")

    def run(resp):
        monkeypatch.setattr(rate_limit, "http_client", lambda *a, **k: _Ctx(resp))
        return adapter.check({"cookie": "web_session=x"})

    assert (await run(_Resp(500, {}))).failure_kind == CHECK_FAILURE_TRANSIENT
    assert (await run(_Resp(429, {}))).failure_kind == CHECK_FAILURE_RISK
    assert (await run(_Resp(401, {}))).failure_kind == CHECK_FAILURE_AUTH
    assert (await run(_Resp(200, {"success": True, "data": {"guest": True}}))).failure_kind == CHECK_FAILURE_AUTH


@pytest.mark.asyncio
async def test_zhihu_check_classifies_http_errors(monkeypatch):
    from app.core import rate_limit
    from app.modules import get_adapter

    adapter = get_adapter("zhihu")

    def run(resp):
        monkeypatch.setattr(rate_limit, "http_client", lambda *a, **k: _Ctx(resp))
        return adapter.check({"cookie": "z_c0=x"})

    assert (await run(_Resp(500, {}))).failure_kind == CHECK_FAILURE_TRANSIENT
    assert (await run(_Resp(429, {}))).failure_kind == CHECK_FAILURE_RISK
    assert (await run(_Resp(401, {}))).failure_kind == CHECK_FAILURE_AUTH
    assert (await run(_Resp(200, {"id": "u", "name": "n"}))).ok is True


@pytest.mark.asyncio
async def test_kuaishou_check_classifies_http_errors(monkeypatch):
    from app.core import rate_limit
    from app.modules import get_adapter

    adapter = get_adapter("kuaishou")

    def run(resp):
        monkeypatch.setattr(rate_limit, "http_client", lambda *a, **k: _Ctx(resp))
        return adapter.check({"cookie": "did=x"})

    assert (await run(_Resp(500, {}))).failure_kind == CHECK_FAILURE_TRANSIENT
    assert (await run(_Resp(412, {}))).failure_kind == CHECK_FAILURE_RISK
    offline = await run(_Resp(200, {"data": {"visionProfileUserList": {"result": 0}}}))
    assert offline.failure_kind == CHECK_FAILURE_AUTH


@pytest.mark.asyncio
async def test_bilibili_check_classifies_envelope_codes(monkeypatch):
    from app.modules import bilibili, get_adapter

    adapter = get_adapter("bilibili")

    def run(payload, status=200):
        monkeypatch.setattr(
            bilibili, "_http", lambda: _Ctx(_Resp(status, payload))
        )
        return adapter.check({"sessdata": "s" * 12, "bili_jct": "j"})

    assert (await run({"code": -101, "message": "账号未登录"})).failure_kind == CHECK_FAILURE_AUTH
    assert (await run({"code": -352, "message": "风控校验失败"})).failure_kind == CHECK_FAILURE_RISK
    assert (await run({}, status=500)).failure_kind == CHECK_FAILURE_TRANSIENT
    ok = await run({"code": 0, "data": {"refresh": False}})
    assert ok.ok is True


@pytest.mark.asyncio
async def test_douyin_check_classifies_platform_errors(monkeypatch):
    from app.modules import douyin, get_adapter
    from app.modules.platform_http import PlatformAuthError, PlatformRateLimitError

    adapter = get_adapter("douyin")

    async def raise_auth(cookie, sec_user_id):
        raise PlatformAuthError("未登录", platform="douyin")

    async def raise_risk(cookie, sec_user_id):
        raise PlatformRateLimitError("风控", platform="douyin")

    async def raise_net(cookie, sec_user_id):
        raise httpx.ConnectError("timeout")

    monkeypatch.setattr(douyin, "following_list", raise_auth)
    assert (await adapter.check({"cookie": "c", "sec_user_id": "S"})).failure_kind == CHECK_FAILURE_AUTH

    monkeypatch.setattr(douyin, "following_list", raise_risk)
    assert (await adapter.check({"cookie": "c", "sec_user_id": "S"})).failure_kind == CHECK_FAILURE_RISK

    monkeypatch.setattr(douyin, "following_list", raise_net)
    assert (
        await adapter.check({"cookie": "c", "sec_user_id": "S"})
    ).failure_kind == CHECK_FAILURE_TRANSIENT


@pytest.mark.asyncio
async def test_wechat_check_classifies_ret_and_http(monkeypatch):
    from app.core import egress
    from app.modules import get_adapter

    adapter = get_adapter("wechat_mp")

    def run(resp):
        monkeypatch.setattr(egress, "managed_client", lambda *a, **k: _Ctx(resp))
        return adapter.check({"token": "t", "cookie": "c"})

    assert (await run(_Resp(200, {"base_resp": {"ret": 200003}}))).failure_kind == CHECK_FAILURE_AUTH
    assert (await run(_Resp(200, {"base_resp": {"ret": -1, "err_msg": "busy"}}))).failure_kind == CHECK_FAILURE_UNKNOWN
    assert (await run(_Resp(500, {}))).failure_kind == CHECK_FAILURE_TRANSIENT
    assert (await run(_Resp(200, {"base_resp": {"ret": 0}}))).ok is True
