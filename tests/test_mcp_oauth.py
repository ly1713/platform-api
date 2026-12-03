"""远程 MCP 的 OAuth 授权服务器：走真的协议，不测假的形状。

为什么要这一份
--------------
这一整套存在的唯一理由是「让只填 URL + OAuth 客户端的接入方式能连上」
（Gemini Cloud MCP 就是这种，它的表单没有放自定义请求头的位置）。所以测试必须
回答一个具体问题：**一个标准 MCP 客户端，能不能从零开始——发现元数据、动态
注册、管理员同意、换令牌、拿令牌调工具——一路走通。**

因此这里不 mock SDK 的授权端点，而是用 ``TestClient`` 打在真实路由上，按协议
一步一步发请求。任何一步的真实行为变了，这里都会红。

守七条：
1. ``/.well-known/oauth-authorization-server`` 与受保护资源元数据可发现；
2. 动态注册能拿到 client_id/secret，且拒绝非 http(s) 回调（开放重定向防线）；
3. ``/authorize`` **不**直接发码，而是把管理员导到同意页；
4. 同意页必须管理员登录；未登录 POST 不产生授权码；
5. 授权码一次性、PKCE 必验；换到的令牌能真正打开 ``/mcp``；
6. 令牌映射回 ApiKey：禁用那把 Key 后令牌立即失效；
7. 加 OAuth **不**打断已有的 API Key 通道（Claude Code / Codex 正在用）。
"""

import base64
import hashlib
import re
import secrets

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

pytest.importorskip("mcp")

from app.core import mcp_oauth, mcp_remote  # noqa: E402

_REDIRECT = "http://localhost:7777/callback"


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


@pytest.fixture(autouse=True)
def _reset_built(monkeypatch):
    """每条测试前清掉构建缓存，避免上一条的 issuer/开关泄漏到下一条。

    ``_build()`` 把子应用与路由表缓存在 ``_BUILT`` 里（重复构建会让 lifespan
    与实际在用的 session manager 不是同一个），所以改配置后必须清缓存。
    """
    monkeypatch.setattr(mcp_remote, "_BUILT", {}, raising=False)
    yield
    mcp_remote._BUILT.clear()


@pytest.fixture()
def oauth_client(_app_with_overrides, _engine, monkeypatch):
    """宿主 app：真的挂上 ``/mcp`` 与 OAuth 路由，共用 conftest 的内存库。

    关键点是 ``mcp_remote.open_db``、``_session_factory`` 与 ``get_db`` 三者指向
    同一个库。做不到就会出现「同意页说没 Key、而 /api 下明明有」——本项目已经
    在 API Key 通路上踩过一次同样的坑（见 ``test_mcp_remote.py`` 的注释）。
    """
    from sqlalchemy.orm import sessionmaker

    TestSession = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)

    def fake_open_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    monkeypatch.setattr(mcp_remote, "open_db", fake_open_db)
    monkeypatch.setattr(mcp_remote, "_session_factory", lambda: TestSession())

    # 必须在 ``_app_with_overrides`` 之后清缓存：import ``app.main`` 时就会调用
    # ``mount_remote_mcp``，而那一刻配置还没改（端点关着），``_build`` 会把
    # ``None`` 缓存进 ``_BUILT``。那只在 import 时是对的，不改配置的进程里永远
    # 用不到；但测试要在同一进程里反复改配置，必须先清掉。
    monkeypatch.setattr(mcp_remote, "_BUILT", {})

    monkeypatch.setattr("app.config.settings.mcp_remote_enabled", True)
    monkeypatch.setattr("app.config.settings.mcp_remote_path", "/mcp")
    # TestClient 发的 Host 是 ``testserver``，默认白名单只放行本机，会被 DNS
    # rebinding 防护挡成 421。这正说明防护在工作；测试显式放行它即可。
    monkeypatch.setattr("app.config.settings.mcp_allowed_hosts", "testserver")
    # OAuth 的 issuer 必须是 HTTPS，或回环地址的 HTTP。TestClient 的 Host 是
    # "testserver"（非回环），所以 public_base 写成回环地址——验证的是接线正确，
    # 不是这个地址本身。
    monkeypatch.setattr("app.config.settings.mcp_oauth_enabled", True)
    monkeypatch.setattr("app.config.settings.mcp_oauth_public_base", "http://127.0.0.1:9100")
    monkeypatch.setattr("app.config.settings.mcp_oauth_default_scopes", "")

    # 宿主必须是 FastAPI 而不是裸 Starlette：我们要把 ``/api/*`` 的 FastAPI 路由
    # 接进来，而 FastAPI 的端点依赖它自己的中间件栈（``fastapi_middleware_astack``），
    # 挂到裸 Starlette 上会 AssertionError。
    #
    # lifespan 也要接上：MCP 的 streamable-http 传输必须跑一次 session manager 的
    # ``run()``，否则每个 /mcp 请求都 500 ``Task group is not initialized``。
    # 真实 app 里由 ``app.main`` 的 ``_mcp_lifespan`` 转接，这里等价地接一遍。
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    @asynccontextmanager
    async def lifespan(_):
        async with mcp_remote.mcp_lifespan():
            yield

    host = FastAPI(lifespan=lifespan)
    mcp_remote.mount_remote_mcp(host)
    # /mcp 与 OAuth 路由挂好后，再接上 /api/*。真实 app 里 SPA 兜底在最后。
    host.router.routes.extend(_app_with_overrides.router.routes)

    with TestClient(host) as c:
        r = c.post("/api/auth/setup", json={"password": "test1234"})
        assert r.status_code == 200, r.text
        c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
        yield c


def _make_key(client, scopes):
    r = client.post("/api/ai/keys", json={"name": "oauth-test", "scopes": scopes})
    assert r.status_code == 200, r.text
    return r.json()


def _register(client, *, redirect=_REDIRECT, scope="read breakdown operate"):
    r = client.post(
        "/register",
        json={
            "client_name": "Gemini",
            "redirect_uris": [redirect],
            "scope": scope,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _authorize(client, info, *, scope="read breakdown", redirect=_REDIRECT) -> tuple[str, str]:
    """发起 /authorize，返回 (同意页 ticket, pkce verifier)。"""
    verifier, challenge = _pkce()
    r = client.get(
        "/authorize",
        params={
            "client_id": info["client_id"],
            "redirect_uri": redirect,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": scope,
        },
        follow_redirects=False,
    )
    assert r.status_code in (302, 303, 307), r.text
    loc = r.headers["location"]
    assert "/oauth/consent" in loc, f"/authorize 应导到同意页，实际 {loc}"
    return loc.split("t=")[1], verifier


def _approve(client, ticket, key_id) -> str:
    """同意授权，返回落地页 HTML（里面含带 code 的回调 URL）。"""
    r = client.post(
        f"/oauth/consent?t={ticket}",
        data={"t": ticket, "decision": "approve", "api_key_id": str(key_id)},
    )
    assert r.status_code == 200, r.text
    return r.text


def _extract_code(html: str) -> str:
    m = re.search(r"code=([A-Za-z0-9_\-]+)", html)
    assert m, f"落地页里没有 code：{html[:400]}"
    return m.group(1)


def _token(client, info, code, verifier, *, redirect=_REDIRECT):
    return client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "redirect_uri": redirect,
            "code_verifier": verifier,
        },
    )


def _full_flow(client, *, key_scopes=("read",), request_scope="read breakdown"):
    """注册 → 授权 → 同意 → 换令牌，返回 (key_info, client_info, token_json)。"""
    key_info = _make_key(client, list(key_scopes))
    info = _register(client)
    ticket, verifier = _authorize(client, info, scope=request_scope)
    code = _extract_code(_approve(client, ticket, key_info["id"]))
    r = _token(client, info, code, verifier)
    assert r.status_code == 200, r.text
    return key_info, info, r.json()


def _rpc(client, token):
    return client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
    )


# --------------------------------------------------------------- 元数据与注册


def test_metadata_discoverable(oauth_client):
    """RFC 8414 / 9728 元数据必须存在且自洽。

    这是 Gemini 接入的第一步：它只拿到 Server URL，其余信息全靠这两个端点。
    少一条就表现为「填完 URL 一直转圈」，而服务端日志里什么都没有。
    """
    r = oauth_client.get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200, r.text
    data = r.json()
    # issuer 带末尾斜杠是 pydantic ``AnyHttpUrl`` 的规范化结果（空 path → "/"），
    # 而 RFC 8414 要求 issuer 是**精确字符串**比对，所以客户端拿到的就是带斜杠的形式。
    # 改成不带斜杠会让客户端与元数据不一致，反而更糟。
    assert data["issuer"] == "http://127.0.0.1:9100/"
    assert data["authorization_endpoint"] == "http://127.0.0.1:9100/authorize"
    assert data["token_endpoint"] == "http://127.0.0.1:9100/token"
    assert data["registration_endpoint"] == "http://127.0.0.1:9100/register"
    assert data["code_challenge_methods_supported"] == ["S256"]
    assert "refresh_token" in data["grant_types_supported"]

    r = oauth_client.get("/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["resource"] == "http://127.0.0.1:9100/mcp"
    # 同上：authorization_servers 里的 issuer 也带规范化后的末尾斜杠。
    assert res["authorization_servers"] == ["http://127.0.0.1:9100/"]


def test_register_returns_credentials(oauth_client):
    info = _register(oauth_client)
    assert info["client_id"]
    assert info["client_secret"], "confidential 客户端必须拿到 secret，否则 token 端点无法认证"
    assert info["token_endpoint_auth_method"] == "client_secret_post"


def test_register_rejects_non_http_redirect(oauth_client):
    """``javascript:`` 回调 = 开放重定向升级成 XSS，必须挡在注册这一步。"""
    r = oauth_client.post(
        "/register",
        json={
            "redirect_uris": ["javascript:alert(1)"],
            "response_types": ["code"],
            "grant_types": ["authorization_code"],
            "client_name": "evil",
        },
    )
    assert r.status_code == 400, r.text


# ------------------------------------------------------------------ 授权与同意


def test_authorize_redirects_to_consent_not_client(oauth_client):
    """``/authorize`` 不能直接回客户端：那样拿到 client_id 就等于拿到令牌。"""
    info = _register(oauth_client)
    _ticket, _verifier = _authorize(oauth_client, info)

    r = oauth_client.get(
        "/authorize",
        params={
            "client_id": info["client_id"],
            "redirect_uri": _REDIRECT,
            "response_type": "code",
            "code_challenge": _pkce()[1],
            "code_challenge_method": "S256",
            "scope": "read",
        },
        follow_redirects=False,
    )
    loc = r.headers["location"]
    assert "localhost:7777" not in loc
    assert "code=" not in loc


def test_consent_page_requires_login(oauth_client):
    """未登录时 POST 不能产生授权码。同意页是「人来拍板」的地方。"""
    info = _register(oauth_client)
    ticket, _verifier = _authorize(oauth_client, info)

    anon = TestClient(oauth_client.app)  # 不带 Authorization 头
    r = anon.post(
        f"/oauth/consent?t={ticket}",
        data={"t": ticket, "decision": "approve", "api_key_id": "1"},
    )
    assert r.status_code == 401, r.text
    assert "登录" in r.text


def test_consent_page_lists_keys_without_secrets(oauth_client):
    """同意页要能选 Key，但绝不能把哈希或明文带进页面。

    这一页会被截图、会被贴进工单，任何一次疏忽都是密钥泄漏。
    """
    key_info = _make_key(oauth_client, ["read"])
    info = _register(oauth_client)
    ticket, _verifier = _authorize(oauth_client, info)

    html = oauth_client.get(f"/oauth/consent?t={ticket}").text
    assert "Gemini" in html
    assert key_info["api_key"] not in html, "同意页泄漏了 API Key 明文"

    from app.models import ApiKey

    with mcp_remote._session_factory() as db:
        key = db.get(ApiKey, key_info["id"])
        assert key.key_hash not in html, "同意页泄漏了 API Key 哈希"


def test_deny_consent_redirects_with_access_denied(oauth_client):
    """拒绝要回 ``access_denied``，不能静默什么都不发生。"""
    _make_key(oauth_client, ["read"])
    info = _register(oauth_client)
    ticket, _verifier = _authorize(oauth_client, info)

    r = oauth_client.post(
        f"/oauth/consent?t={ticket}",
        data={"t": ticket, "decision": "deny"},
    )
    assert r.status_code == 200, r.text
    assert "access_denied" in r.text
    assert _REDIRECT in r.text


# ----------------------------------------------------------------- 完整链路


def test_full_flow_reaches_mcp_with_token(oauth_client):
    """注册 → 授权 → 同意 → 换令牌 → 用令牌调 /mcp。

    这一条是整个改动的验收：它跑通了，Gemini 那种只填 URL + OAuth 的接法才成立。
    """
    _key_info, _info, tok = _full_flow(oauth_client)
    assert tok["access_token"] and tok["refresh_token"]
    assert tok["token_type"] == "Bearer"

    r = _rpc(oauth_client, tok["access_token"])
    assert r.status_code == 200, r.text
    assert "xsai-platform" in r.text


def test_authorization_code_is_single_use(oauth_client):
    """授权码重放必须被拒。"""
    key_info = _make_key(oauth_client, ["read"])
    info = _register(oauth_client)
    ticket, verifier = _authorize(oauth_client, info)
    code = _extract_code(_approve(oauth_client, ticket, key_info["id"]))

    assert _token(oauth_client, info, code, verifier).status_code == 200

    r = _token(oauth_client, info, code, verifier)
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_grant"


def test_wrong_pkce_verifier_rejected(oauth_client):
    """PKCE 必须真的校验：公开客户端的唯一保护就是它。"""
    key_info = _make_key(oauth_client, ["read"])
    info = _register(oauth_client)
    ticket, _verifier = _authorize(oauth_client, info)
    code = _extract_code(_approve(oauth_client, ticket, key_info["id"]))

    r = _token(oauth_client, info, code, "wrong-verifier-wrong-verifier-wrong-verifier")
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_grant"


def test_wrong_client_secret_rejected(oauth_client):
    """client secret 必须真的比对：否则动态注册的 secret 形同虚设。"""
    key_info = _make_key(oauth_client, ["read"])
    info = _register(oauth_client)
    ticket, verifier = _authorize(oauth_client, info)
    code = _extract_code(_approve(oauth_client, ticket, key_info["id"]))

    r = oauth_client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": info["client_id"],
            "client_secret": "not-the-real-secret",
            "redirect_uri": _REDIRECT,
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 401, r.text


def test_refresh_rotates_and_old_refresh_dies(oauth_client):
    """刷新必须轮换：旧刷新令牌要立刻作废，否则一次泄漏等于永久访问。"""
    key_info = _make_key(oauth_client, ["read"])
    info = _register(oauth_client)
    ticket, verifier = _authorize(oauth_client, info)
    code = _extract_code(_approve(oauth_client, ticket, key_info["id"]))
    tok = _token(oauth_client, info, code, verifier).json()

    r = oauth_client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
        },
    )
    assert r.status_code == 200, r.text
    new_tok = r.json()
    assert new_tok["refresh_token"] != tok["refresh_token"], "刷新令牌没有轮换"

    # 旧刷新令牌必须已失效
    r = oauth_client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
        },
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_grant"

    # 旧的 access token 也必须一起作废：不这么做，"已轮换" 只是个说法。
    r = _rpc(oauth_client, tok["access_token"])
    assert r.status_code == 401, "刷新后旧 access token 仍然可用"


def test_revoke_kills_token(oauth_client):
    """RFC 7009 撤销必须让令牌立刻不可用。"""
    _key_info, info, tok = _full_flow(oauth_client)
    assert _rpc(oauth_client, tok["access_token"]).status_code == 200

    r = oauth_client.post(
        "/revoke",
        data={
            "token": tok["access_token"],
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
        },
    )
    assert r.status_code == 200, r.text
    assert _rpc(oauth_client, tok["access_token"]).status_code == 401


# ------------------------------------------------------- 与既有通道的关系


def test_disabling_api_key_kills_token(oauth_client):
    """禁用背后的 ApiKey 必须让已发出的令牌立刻失效。

    管理员在 UI 上禁用 Key 时不会去翻 OAuth 表；如果令牌只看自己那张表，
    「禁用 Key」对已经发出去的令牌就是无效操作——而用户以为已经断开了。
    """
    key_info, _info, tok = _full_flow(oauth_client)
    assert _rpc(oauth_client, tok["access_token"]).status_code == 200

    assert oauth_client.delete(f"/api/ai/keys/{key_info['id']}").status_code == 200
    assert _rpc(oauth_client, tok["access_token"]).status_code == 401


def test_api_key_path_still_works(oauth_client):
    """加了 OAuth 不能打断已经在用的 API Key 通道。

    Claude Code / Codex 现在就是用 ``sk-...`` 接的。这条如果红了，说明 OAuth
    把默认通道挤掉了——一个「加了新功能、断了老功能」的经典事故。
    """
    key_info = _make_key(oauth_client, ["read"])
    r = _rpc(oauth_client, key_info["api_key"])
    assert r.status_code == 200, r.text


def test_scope_narrowed_to_selected_key(oauth_client):
    """令牌的 scope 必须收窄到所选 Key 的实际权限。

    否则令牌上写着 operate 而背后的 Key 只有 read，真正的拒绝发生在
    ``/api/skills/*``，报「权限不足」，指不到「你选错了 Key」。
    """
    from app.models import ApiKey

    read_only = _make_key(oauth_client, ["read"])
    with mcp_remote._session_factory() as db:
        key = db.get(ApiKey, read_only["id"])
        granted = mcp_oauth.scopes_for_key(key, ["read", "operate", "admin"])
    assert granted == ["read"]


def test_oauth_disabled_says_so(oauth_client, monkeypatch):
    """没开 OAuth 时，报错要说「本部署未启用」，而不是含糊的「令牌无效」。"""
    monkeypatch.setattr("app.config.settings.mcp_oauth_enabled", False)
    r = _rpc(oauth_client, "not-a-key-not-a-token")
    assert r.status_code == 401
    assert "PLATFORM_MCP_OAUTH_ENABLED" in r.text


def test_operate_blocked_even_with_oauth_token(oauth_client, monkeypatch):
    """OAuth 令牌不能绕过「远程只读」开关。

    ``operate_blocked_reason`` 原本靠「请求里有没有 API Key」判断是否远程；
    OAuth 通道下 Key 明文是空串，若还按那个判据，远程写开关会被静默绕过。
    """
    import mcp_server.server as srv

    monkeypatch.setattr("app.config.settings.mcp_remote_allow_operate", False)
    _key_info, _info, tok = _full_flow(oauth_client)

    identity_token = mcp_remote._REQUEST_IDENTITY.set((1, ("read", "operate")))
    remote_token = mcp_remote._IN_REMOTE_REQUEST.set(True)
    key_token = mcp_remote._REQUEST_API_KEY.set("")
    try:
        with pytest.raises(srv.BackendError) as exc:
            srv._post("/api/skills/accounts/qr-login", None)
    finally:
        mcp_remote._REQUEST_API_KEY.reset(key_token)
        mcp_remote._IN_REMOTE_REQUEST.reset(remote_token)
        mcp_remote._REQUEST_IDENTITY.reset(identity_token)

    assert exc.value.status == 403
    assert "PLATFORM_MCP_REMOTE_ALLOW_OPERATE" in str(exc.value)


# ------------------------------------------------------------ issuer 配置


class _CapturedLog:
    """自己挂一个 handler 收集日志，不用 pytest 的 ``caplog``。

    ``caplog`` 依赖 logger 的全局状态（``disabled`` / ``level`` / root handlers），
    而本项目有测试会改动这些（``app.main`` 里的 ``logging.basicConfig``、pytest 的
    ``_disable_loggers``）。结果是这两条在全量跑时失败、单跑却通过——测的其实是
    「谁最后动了全局日志」，不是被测行为。自带 handler 只碰这一个 logger，不受影响。
    """

    def __init__(self, name: str) -> None:
        import logging

        self._logging = logging
        self.logger = logging.getLogger(name)
        self.records: list[logging.LogRecord] = []
        self._handler = logging.Handler()
        self._handler.emit = self.records.append  # type: ignore[method-assign]

    def __enter__(self):
        self._saved = (self.logger.disabled, self.logger.level, self.logger.propagate)
        # 这三项可能被别的测试改过，显式恢复成「正常输出」再收集。
        self.logger.disabled = False
        self.logger.setLevel(self._logging.DEBUG)
        self.logger.propagate = False
        self.logger.addHandler(self._handler)
        return self

    def __exit__(self, *exc):
        self.logger.removeHandler(self._handler)
        self.logger.disabled, level, self.logger.propagate = self._saved
        self.logger.setLevel(level)
        return False

    def text(self) -> str:
        # ``record.getMessage()`` 才是插值后的文本；``record.message`` 在惰性
        # 格式化（``logger.error("...%s", exc)``）下只是模板本身。
        return "\n".join(r.getMessage() for r in self.records)


def test_oauth_without_public_base_logs_and_skips(monkeypatch):
    """配了开关却没配对外地址：OAuth 不启用，但服务必须起得来。

    用户此刻更需要的是一个能打开网页去改配置的服务，而不是一个连不上的服务。
    """
    monkeypatch.setattr("app.config.settings.mcp_oauth_enabled", True)
    monkeypatch.setattr("app.config.settings.mcp_oauth_public_base", "")
    monkeypatch.setattr(mcp_remote, "_BUILT", {})

    with _CapturedLog("platform.mcp_remote") as cap:
        routes = mcp_remote._oauth_wiring(__import__("app.config", fromlist=["settings"]).settings)

    assert routes == []
    assert "PLATFORM_MCP_OAUTH_PUBLIC_BASE" in cap.text()


def test_http_public_base_rejected_for_non_loopback(monkeypatch):
    """非回环地址必须 HTTPS：RFC 8414 要求，SDK 会拒。

    这里守的是「报错要指到配置项」——否则用户只看到「OAuth 不生效」。
    """
    monkeypatch.setattr("app.config.settings.mcp_oauth_enabled", True)
    monkeypatch.setattr("app.config.settings.mcp_oauth_public_base", "http://mcp.example.com")
    monkeypatch.setattr(mcp_remote, "_BUILT", {})

    with _CapturedLog("platform.mcp_remote") as cap:
        routes = mcp_remote._oauth_wiring(__import__("app.config", fromlist=["settings"]).settings)

    assert routes == []
    assert "HTTPS" in cap.text()
