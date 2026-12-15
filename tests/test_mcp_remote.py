"""远程 MCP 端点：鉴权、Host 白名单、Key 来源、挂载路径。

为什么单独成文件：这一份守的是 ``/mcp`` 这条**新通道**。它和 stdio 版共用同一批
工具定义，但把「Key 从哪来」换成了每请求校验——换的正是最容易出错、也最危险的
那一段（校验漏一个分支，这个端点就成了「知道路径即可调用 43 个工具」）。

守五条：
1. 未启用时**不挂载**，且不因为缺 mcp SDK 就起不来；
2. Host 白名单默认只放行本机（不改配置就打开时，暴露不到局域网）；
3. 无 Key / 错 Key / 缺 scope 分别在 MCP 层**之前**拒掉，返回可读的 401/403；
4. 工具转发时用**请求携带的** Key，而不是进程级环境变量；
5. 远程模式下转发目标是本进程，不是 ``PLATFORM_API_BASE`` 的默认值。

第 5 条是真事故换来的：本机另一个开发实例占着 9100，远程工具把带本服务 Key 的
请求全发给了它，回来只有一句「API Key 无效」，完全指向不了真实原因。
"""

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app.core import mcp_remote


@pytest.fixture(autouse=True)
def _reset_built(monkeypatch):
    """每条测试前清掉缓存，避免上一条的构建结果泄漏到下一条。"""
    monkeypatch.setattr(mcp_remote, "_BUILT", {}, raising=False)
    yield
    mcp_remote._BUILT.clear()


def test_allowed_hosts_defaults_to_loopback_only():
    hosts = mcp_remote.build_allowed_hosts("")
    assert "127.0.0.1:*" in hosts
    assert "*" not in hosts, "默认放行全部等于关掉 DNS rebinding 防护"


def test_allowed_hosts_without_port_accepts_bare_and_port_host():
    """裸主机名必须同时放行「不带端口的 Host」——HTTPS 走 443 时就是这种。

    这条是踩出来的：只给裸名补 ``:*`` 时，``Host: mcp.xsai5.xyz`` 被 SDK 判无效，
    反代后面稳定 421，而配置看着完全正确。反方向也不能只顾着修它：``:9100``
    直连还得能用，所以两条都要留。
    """
    from mcp.server.transport_security import (
        TransportSecurityMiddleware,
        TransportSecuritySettings,
    )

    for configured, accepted, rejected in [
        ("mcp.xsai5.xyz", ["mcp.xsai5.xyz", "mcp.xsai5.xyz:443", "mcp.xsai5.xyz:9100"], ["mcp.evil.com"]),
        ("192.168.2.4", ["192.168.2.4", "192.168.2.4:9100"], ["192.168.2.40:9100"]),
    ]:
        mw = TransportSecurityMiddleware(
            TransportSecuritySettings(allowed_hosts=mcp_remote.build_allowed_hosts(configured))
        )
        for host in accepted:
            assert mw._validate_host(host) is True, f"{configured} 应放行 {host}"
        for host in rejected:
            assert mw._validate_host(host) is False, f"{configured} 不该放行 {host}"

    # 写了端口的只放行那一个端口，不做通配
    assert mcp_remote.build_allowed_hosts("nas.local:9100") == ["nas.local:9100"]
    assert mcp_remote.build_allowed_hosts("*") == ["*"]
    # 逗号/分号混用都要能拆
    assert mcp_remote.build_allowed_hosts("a, b; c:9") == ["a", "a:*", "b", "b:*", "c:9"]
    # IPv6 按方括号判端口：`[::1]` 是没有端口的
    assert mcp_remote.build_allowed_hosts("[::1]") == ["[::1]", "[::1]:*"]
    assert mcp_remote.build_allowed_hosts("[::1]:9100") == ["[::1]:9100"]


def test_disabled_does_not_mount(monkeypatch):
    monkeypatch.setattr("app.config.settings.mcp_remote_enabled", False)
    app = Starlette(routes=[])
    assert mcp_remote.mount_remote_mcp(app) is None
    assert not [r for r in app.routes if getattr(r, "name", "") == "mcp-remote"]


def test_enabled_mounts_exact_path_not_wildcard(monkeypatch):
    """必须挂精确路径：Mount 会把 SPA 全站吞掉或触发 307 重定向。"""
    pytest.importorskip("mcp")
    monkeypatch.setattr("app.config.settings.mcp_remote_enabled", True)
    monkeypatch.setattr("app.config.settings.mcp_remote_path", "/mcp")
    app = Starlette(routes=[])
    path = mcp_remote.mount_remote_mcp(app)
    assert path == "/mcp"
    routes = [r for r in app.routes if getattr(r, "name", "") == "mcp-remote"]
    assert len(routes) == 1
    assert routes[0].path == "/mcp"
    # 通配前缀会把 /、/index.html、/api/* 全吞进 MCP 子应用
    assert "{path" not in getattr(routes[0], "path", "")


def _guarded_app():
    """一条只回显「有没有 Key」的最小 ASGI 应用，套上 BearerGuard。"""
    async def inner(scope, receive, send):
        assert scope["type"] == "http"
        key = mcp_remote.current_api_key()
        body = f"key={key or 'NONE'}".encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    return mcp_remote.BearerGuard(inner)


class _Wrap:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


@pytest.fixture()
def mcp_client(_app_with_overrides, _engine, monkeypatch):
    """宿主 app + 一条独立的 /mcp 测试路由，共用 conftest 的内存库。

    中间件在依赖注入**之前**跑，拿不到 ``dependency_overrides``，所以这里把它
    的 ``open_db`` 指到同一份内存库。做这条间接引用本身就是被测代码要保证的
    性质：中间件和路由必须连同一个库，否则会出现「同一把 Key 在 /api 下有效、
    在 /mcp 下报无效」——最误导人的一种错误。
    """
    from fastapi import FastAPI
    from sqlalchemy.orm import sessionmaker

    TestSession = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)

    def fake_open_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    monkeypatch.setattr(mcp_remote, "open_db", fake_open_db)

    host = FastAPI()
    # /mcp 放在前面：真实 app 里 SPA 兜底是最后一条 `/{full_path:path}`，
    # 顺序反过来就会把 /mcp 吞成 index.html——这里保持与生产一致的先后。
    host.router.routes.append(
        Route("/mcp", endpoint=_Wrap(_guarded_app()), methods=["GET", "POST"])
    )
    host.router.routes.extend(_app_with_overrides.router.routes)
    with TestClient(host) as c:
        r = c.post("/api/auth/setup", json={"password": "test1234"})
        assert r.status_code == 200, r.text
        c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
        yield c


def _make_key(client, scopes):
    r = client.post("/api/ai/keys", json={"name": "mcp-test", "scopes": scopes})
    assert r.status_code == 200, r.text
    return r.json()["api_key"]


def test_missing_key_is_rejected_before_mcp(mcp_client):
    r = mcp_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r.status_code == 401
    # 必须给可读原因 + WWW-Authenticate：MCP 的 JSON-RPC 错误会被客户端显示成
    # 「工具调用失败」，用户照着改不出来。
    assert "API Key" in r.text
    assert r.headers.get("www-authenticate", "").startswith("Bearer")


def test_invalid_key_is_rejected(mcp_client):
    r = mcp_client.post(
        "/mcp",
        headers={"Authorization": "Bearer sk-not-a-real-key"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert r.status_code == 401
    assert "无效" in r.text


def test_valid_key_reaches_tool_with_that_key(mcp_client):
    """工具里读到的必须是**这个请求**的 Key，不是进程级环境变量。

    若走环境变量，所有远程调用者会以同一个身份落审计日志，「谁调了什么」被抹平。
    """
    key = _make_key(mcp_client, ["read"])
    r = mcp_client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {key}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert r.status_code == 200
    assert key in r.text


def test_key_does_not_leak_after_request(mcp_client):
    """请求结束后 ContextVar 必须复位，否则下一个请求会继承上一个的身份。"""
    key = _make_key(mcp_client, ["read"])
    mcp_client.post("/mcp", headers={"Authorization": f"Bearer {key}"}, json={})
    assert mcp_remote.current_api_key() is None


def test_scope_less_key_cannot_reach_tool(mcp_client):
    """连 read 都没有的 Key 不该能用这个端点。"""
    key = _make_key(mcp_client, [])
    resp = mcp_client.post("/mcp", headers={"Authorization": f"Bearer {key}"}, json={})
    assert resp.status_code == 403


def test_remote_base_points_at_self_not_default_port(client, monkeypatch):
    """远程模式下转发目标是本进程端口，不能是 PLATFORM_API_BASE 的默认 9100。"""
    import mcp_server.server as srv

    key = _make_key(client, ["read"])
    token = mcp_remote._REQUEST_API_KEY.set(key)
    port_token = mcp_remote._SELF_PORT.set("9331")
    try:
        assert srv._base() == "http://127.0.0.1:9331"
        # 两个通道各自用各自的身份：远程用请求里的，stdio 用环境变量
        assert srv._effective_key() == key
    finally:
        mcp_remote._SELF_PORT.reset(port_token)
        mcp_remote._REQUEST_API_KEY.reset(token)


def test_stdio_base_unchanged_without_remote_request(monkeypatch):
    """不在远程请求内时，必须回落到 PLATFORM_API_BASE（stdio 场景不能被打断）。"""
    import mcp_server.server as srv

    monkeypatch.setattr(srv, "_BASE", "http://127.0.0.1:9100")
    assert srv._base() == "http://127.0.0.1:9100"


def test_remote_write_blocked_by_default(monkeypatch):
    """远程通道默认只能读：写开关没开时 _post 必须在发请求前就拒掉。"""
    import mcp_server.server as srv

    monkeypatch.setattr("app.config.settings.mcp_remote_allow_operate", False)
    # 「是不是远程请求」由「请求里有没有 Key」表示：stdio 场景下它始终是 None。
    token = mcp_remote._REQUEST_API_KEY.set("sk-someone-elses-key")
    try:
        with pytest.raises(srv.BackendError) as exc:
            srv._post("/api/skills/accounts/qr-login", None)
    finally:
        mcp_remote._REQUEST_API_KEY.reset(token)
    assert exc.value.status == 403
    # 报错要说清是哪个开关，否则用户照着「权限不足」永远找不着
    assert "PLATFORM_MCP_REMOTE_ALLOW_OPERATE" in str(exc.value)


def test_remote_write_allowed_when_enabled(monkeypatch):
    """开关打开后不再拦——拦截必须是配置驱动，不能变成写功能永远不可用。"""
    import mcp_server.server as srv

    monkeypatch.setattr("app.config.settings.mcp_remote_allow_operate", True)
    token = mcp_remote._REQUEST_API_KEY.set("sk-key")
    try:
        assert mcp_remote.operate_blocked_reason() is None
    finally:
        mcp_remote._REQUEST_API_KEY.reset(token)


def test_stdio_write_never_blocked(monkeypatch):
    """stdio（本机小进程）不受远程开关限制，否则本机用法直接残废。"""
    monkeypatch.setattr("app.config.settings.mcp_remote_allow_operate", False)
    assert mcp_remote.operate_blocked_reason() is None


@pytest.mark.parametrize(
    "tool,path",
    [
        ("claim_breakdown", "/claim"),
        ("submit_breakdown_report", "/report"),
        ("release_breakdown", "/release"),
        ("export_assets", "/api/skills/assets/export"),
    ],
)
def test_remote_breakdown_write_reaches_backend(monkeypatch, tool, path):
    """认领/回传/放弃在**远程**通道下必须真的发出去。

    这一条是本轮的核心：远程 + 外置拆解是设计好的组合，而被测代码按「是不是
    _post」一刀切拦写，把这组全挡在了发请求之前——报错还是那句「让管理员打开
    PLATFORM_MCP_REMOTE_ALLOW_OPERATE」，指向完全无关的开关。

    判据取「有没有真的走到 httpx」，而不是「异常类型对不对」：拦在 _post 里和
    拦在工具里，异常类型可能一样，只有请求有没有发出能区分。
    """
    import mcp_server.server as srv

    monkeypatch.setattr("app.config.settings.mcp_remote_allow_operate", False)
    sent: list[tuple[str, dict | None, dict | None]] = []

    class _Resp:
        status_code = 200
        is_success = True
        text = "{}"

        @staticmethod
        def json():
            return {"ok": True}

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, params=None):
            sent.append((url, json, params))
            return _Resp()

    monkeypatch.setattr(srv, "_client", lambda: _Ctx())

    # 模拟「远程请求」：有 Key（stdio 场景下恒为 None）。
    token = mcp_remote._REQUEST_API_KEY.set("sk-remote-caller")
    try:
        if tool == "claim_breakdown":
            srv.claim_breakdown(7)
        elif tool == "submit_breakdown_report":
            srv.submit_breakdown_report(7, "lease-abc", {"verdict": "x", "score": 1})
        elif tool == "export_assets":
            srv.export_assets([7], "md")
        else:
            srv.release_breakdown(7, "lease-abc")
    finally:
        mcp_remote._REQUEST_API_KEY.reset(token)

    assert sent, f"{tool} 在远程通道下被拦住了，请求根本没发出去"
    assert sent[0][0].endswith(path), sent[0][0]


def test_remote_account_write_still_blocked(monkeypatch):
    """放宽拆解不能顺手放宽账号类写：扫码登录/改 Cookie 仍必须拦。

    这是上一条的对照组。没有它，将来有人为了让某个工具「能用」而把
    ``remote_ok`` 加错地方，测试也照样绿。
    """
    import mcp_server.server as srv

    monkeypatch.setattr("app.config.settings.mcp_remote_allow_operate", False)
    called: list[str] = []
    monkeypatch.setattr(srv, "_client", lambda: called.append("should-not-happen"))

    token = mcp_remote._REQUEST_API_KEY.set("sk-remote-caller")
    try:
        # 工具已经被 ``@tool()`` 包过，业务错误会翻成 SDK 的 ToolError（只有它能
        # 原样送到 agent 眼前）。这里只断言「说的是那个开关」+「请求没发出去」。
        for call in (lambda: srv.start_qr_login("douyin"), lambda: srv.update_cookie("douyin", "x=1")):
            with pytest.raises(Exception) as exc:
                call()
            assert "PLATFORM_MCP_REMOTE_ALLOW_OPERATE" in str(exc.value)
    finally:
        mcp_remote._REQUEST_API_KEY.reset(token)

    assert not called, "账号类写操作在远程通道下不该发到后端"


def test_scope_less_key_is_the_only_scope_rejected_here(mcp_client):
    """有任意非空 scope（如 breakdown / understand）就允许进入 MCP 层；
    具体接口由后端 authz 策略表判定，不在网关这一层提前误杀。"""
    key = _make_key(mcp_client, ["breakdown"])
    resp = mcp_client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {key}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert resp.status_code == 200, resp.text
    assert key in resp.text


def test_scope_port_uses_asgi_server_not_host_header(monkeypatch):
    """端口取 ASGI scope["server"]，不受 Host 头影响。"""
    monkeypatch.setattr("app.config.settings.port", 9100)
    scope = {"type": "http", "server": ("127.0.0.1", 9331), "headers": [(b"host", b"evil.example:1234")]}
    assert mcp_remote._scope_port(scope) == "9331"

    # 没有 server 信息时退回配置端口，而不是请求头里的端口
    scope_without_server = {"type": "http", "headers": [(b"host", b"evil.example:1234")]}
    assert mcp_remote._scope_port(scope_without_server) == "9100"
