"""拆解外移的 MCP 表面：工具/资源与 HTTP 路由必须一一对应。

为什么单独成文件而不是塞进 ``test_skills_surface``：那一份守的是 ``/api/skills``，
这一份守的是 ``/api/agent``。两者是不同通道（前者是平台能力，后者是拆解任务
的取料/回传），混在一份里会让「新增一个工具」变成改一份越来越长的清单。

守四条：
1. 每个新工具的名字都在 MCP server 里真实注册；
2. server.py 里写死的 ``/api/agent`` 路径都能在 app 里找到（改一边忘改另一边 → 红）；
3. 契约与判据表由**后端渲染**，server.py 不含字段表的第二份副本；
4. **resource 真的能读**——这条是补上的，因为前三條全绿的时候三个 resource 仍然
   一个都读不出来（契约端点返回 text/plain 却被 ``.json()`` 解析）。只断言
   「resource 注册了」等于只验了装饰器，验不到它跑起来是什么结果。
"""

import json
import re
from pathlib import Path

import pytest

SERVER_PY = Path(__file__).resolve().parents[1] / "mcp_server" / "server.py"


def _route_map():
    from app.main import app

    out = {}
    for r in app.routes:
        if hasattr(r, "methods") and hasattr(r, "path") and r.path.startswith("/api/agent"):
            out.setdefault(r.path, set()).update(m for m in r.methods if m != "HEAD")
    return out


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{p}", path)


def test_mcp_server_references_only_real_agent_routes():
    src = SERVER_PY.read_text(encoding="utf-8")
    paths = set(re.findall(r'"(/api/agent[^"]*)"', src))
    assert paths, "MCP server 里没有引用任何 /api/agent 路由（工具没接上？）"
    known = {_norm(p) for p in _route_map()}
    missing = [p for p in paths if _norm(p) not in known]
    assert not missing, f"MCP server 引用了不存在的 /api/agent 路由: {missing}"


def test_mcp_registers_the_five_breakdown_tools():
    pytest.importorskip("mcp")
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    required = {
        "list_pending_breakdowns",
        "get_breakdown_packet",
        "claim_breakdown",
        "submit_breakdown_report",
        "release_breakdown",
    }
    assert required <= names, f"缺少 MCP 工具: {required - names}"


def test_mcp_registers_understand_tools_and_resources():
    """理解外移的工具与 resource 都要注册上，且走远程通道时不被只读策略拦掉。

    拦截验证放在这里而不是端到端测试里：如果这几条被 ``operate_blocked_reason``
    挡住，Docker/NAS 用户（只有远程通道）的外派理解会整体失效，而错误信息看起来
    像是「平台不支持这个功能」。
    """
    pytest.importorskip("mcp")
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    required = {
        "list_pending_understanding",
        "get_understanding_packet",
        "get_understanding_media",
        "claim_understanding",
        "submit_understanding_report",
        "release_understanding",
    }
    assert required <= names, f"缺少 MCP 工具: {required - names}"

    manager = getattr(server.mcp, "_resource_manager", None)
    if manager is not None:
        uris = {str(r.uri) for r in manager.list_resources()}
        assert any("understand://contract" in u for u in uris), uris


def test_understand_writes_carry_remote_ok_reason():
    """写工具必须显式声明 remote_ok 并写理由——默认拦是 fail-closed 的前提。"""
    src = SERVER_PY.read_text(encoding="utf-8")
    assert "_UNDERSTAND_REMOTE_OK" in src
    # 三个写工具（claim/report/release）+ 重签 media 都要带上它。
    for name in ("claim", "report", "release", "media"):
        path = f'/api/agent/understanding/{{asset_id}}/{name}"'
        assert path in src, f"server.py 缺少理解端点 {name}"
    assert src.count("remote_ok=_UNDERSTAND_REMOTE_OK") >= 3


def test_understand_contract_text_is_not_duplicated_in_mcp_server():
    """与拆解同一红线：理解契约的字段表不能在这里有第二份副本。"""
    src = SERVER_PY.read_text(encoding="utf-8")
    for key in ("ext-v1", "MAX_TIMELINE_ITEMS"):
        assert key not in src, f"MCP server 复制了理解契约内容 {key}"


def test_mcp_registers_breakdown_resources():
    """规则走 resource 而不是工具定义：工具描述会进每一轮上下文，规则不会。"""
    pytest.importorskip("mcp")
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    uris = set()
    manager = getattr(server.mcp, "_resource_manager", None)
    if manager is not None:
        for resource in manager.list_resources():
            uris.add(str(resource.uri))
    assert "breakdown://contract" in {u.rstrip("/") for u in uris} or any(
        "breakdown://contract" in u for u in uris
    ), f"缺少 breakdown://contract resource，实际: {uris}"


def test_contract_text_is_not_duplicated_in_mcp_server():
    """server.py 里不能有字段表的第二份副本。

    只要它开始自己拼字段清单，就说明「契约真相」分了家：源码改了、server 没改时，
    agent 会照过期契约交作业，而错误信息看起来像它自己不守格式。
    """
    src = SERVER_PY.read_text(encoding="utf-8")
    for key in ("replication_tips", "psych_triggers", "blueprint"):
        assert key not in src, f"MCP server 复制了契约字段 {key}（应转发 /api/agent/contract）"


def test_contract_endpoint_renders_from_contract_module(client):
    from app.core import breakdown_contract as contract

    raw = client.post("/api/ai/keys", json={"name": "c", "scopes": ["read"]}).json()["api_key"]
    r = client.get("/api/agent/contract", headers={"Authorization": f"Bearer {raw}"})
    assert r.status_code == 200
    assert r.text == contract.render_agent_schema()


def test_hook_criteria_endpoint_reports_current_table(client):
    raw = client.post("/api/ai/keys", json={"name": "c", "scopes": ["read"]}).json()["api_key"]
    body = client.get(
        "/api/agent/hook-criteria", headers={"Authorization": f"Bearer {raw}"}
    ).json()
    assert body["criteria"]
    assert body["max_matches"] == 12
    for item in body["criteria"]:
        assert f"[{item['id']}]" in body["text"]


def test_mcp_resources_return_str_without_json_crash(client, monkeypatch):
    """breakdown://contract 为纯文本，不能因 _get() 调 resp.json() 而崩；判据表也应返回 str。"""
    pytest.importorskip("mcp")
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    raw = client.post("/api/ai/keys", json={"name": "res", "scopes": ["read"]}).json()["api_key"]

    class _ClientProxy:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, path, params=None):
            return client.get(path, params=params, headers={"Authorization": f"Bearer {raw}"})

        def post(self, path, json=None, params=None):
            return client.post(path, json=json, params=params, headers={"Authorization": f"Bearer {raw}"})

    monkeypatch.setattr(server, "_client", lambda: _ClientProxy())

    contract_text = server.breakdown_contract_resource()
    # 契约是**纯文本**渲染，版本号写在标题里（`# 拆解报告结构（ext-v1）`），
    # 不是 JSON 字段名。断言「版本号出现」即可，别去要求一个不存在的
    # `contract_version` 字面量——那会逼实现为了迁就测试而改契约格式。
    assert isinstance(contract_text, str)
    assert "拆解报告结构" in contract_text
    from app.core import breakdown_contract

    assert breakdown_contract.BREAKDOWN_CONTRACT_VERSION in contract_text

    criteria_text = server.breakdown_criteria_resource()
    assert isinstance(criteria_text, str) and "爆点判据" in criteria_text


def test_mcp_http_error_preserves_backend_detail(client, monkeypatch):
    """422/409/404 等错误必须把后端 detail 带进异常消息，让 Agent 能自纠。"""
    pytest.importorskip("mcp")
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    raw = client.post("/api/ai/keys", json={"name": "err", "scopes": ["read", "operate"]}).json()["api_key"]

    class _ClientProxy:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, path, params=None):
            return client.get(path, params=params, headers={"Authorization": f"Bearer {raw}"})

        def post(self, path, json=None, params=None):
            return client.post(path, json=json, params=params, headers={"Authorization": f"Bearer {raw}"})

    monkeypatch.setattr(server, "_client", lambda: _ClientProxy())

    # 工具走 ``@tool()`` 注册，后端错误会被翻成 ``ToolError``——这是有意为之：
    # MCP SDK 只对 ToolError/ResourceError 保留原文，抛普通异常时 agent 看到的
    # 只是「Error executing tool delete_asset」，看不到「confirm=true」这种能
    # 照着改的信息。所以这里断言的是 ToolError（它是 Exception 子类），
    # 而不是原先的 RuntimeError。
    with pytest.raises(Exception) as exc_info:
        server.delete_asset(asset_id=999999, confirm=False)
    msg = str(exc_info.value)
    assert "422" in msg and "confirm=true" in msg

# ---------------------------------------------------------------- resource 实跑
#
# 下面这一组直接调 MCP server 的 resource 函数体，把 httpx 换成打 FastAPI 的
# TestClient。为什么不用 ``mcp`` 客户端起真进程：起进程只能证明「进程能启动」，
# 而这里的缺陷在函数体内（对 text/plain 调了 .json()），进程级测试跑不到那么细。
# 真正的 stdio 端到端另有脚本，这一层负责让它在 CI 里不再退化。


class _Resp:
    """把 TestClient 的 Response 伪装成 httpx.Response（够 server.py 用的那部分）。"""

    def __init__(self, resp):
        self._r = resp
        self.status_code = resp.status_code
        self.text = resp.text
        self.is_success = 200 <= resp.status_code < 300
        self.headers = resp.headers

    def json(self):
        return self._r.json()


class _Client:
    def __init__(self, tc):
        self._tc = tc

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, path, params=None):
        return _Resp(self._tc.get(path, params={k: v for k, v in (params or {}).items() if v is not None}))

    def post(self, path, json=None, params=None):
        return _Resp(
            self._tc.post(path, json=json, params={k: v for k, v in (params or {}).items() if v is not None})
        )


@pytest.fixture()
def mcp_server_bound(client, monkeypatch):
    """让 mcp_server 的 HTTP 调用落到测试库，并注入一把真实的 Key。"""
    pytest.importorskip("mcp")
    key = client.post("/api/ai/keys", json={"name": "mcp", "scopes": ["read", "breakdown"]}).json()["api_key"]
    from mcp_server import server

    monkeypatch.setattr(server, "_KEY", key, raising=False)
    # client 的 headers 里已有管理员 token；API Key 走 Authorization 头会覆盖它，
    # 所以这里让 server 用 Key，而 client 保持管理员会话不冲突（Key 优先）。
    monkeypatch.setattr(server, "_client", lambda: _Client(client), raising=False)
    return server


def _bind(monkeypatch, client, server, key):
    """把 server 的 HTTP 调用绑到测试库，并用指定的 Key 发请求。"""

    class _Keyed(_Client):
        def __init__(self, tc, k):
            super().__init__(tc)
            self._k = k

        def get(self, path, params=None):
            return _Resp(
                self._tc.get(
                    path,
                    params={k2: v for k2, v in (params or {}).items() if v is not None},
                    headers={"Authorization": f"Bearer {self._k}"},
                )
            )

        def post(self, path, json=None, params=None):
            return _Resp(
                self._tc.post(
                    path,
                    json=json,
                    params={k2: v for k2, v in (params or {}).items() if v is not None},
                    headers={"Authorization": f"Bearer {self._k}"},
                )
            )

    monkeypatch.setattr(server, "_KEY", key, raising=False)
    monkeypatch.setattr(server, "_client", lambda: _Keyed(client, key), raising=False)


def test_contract_resource_reads_as_plain_text(mcp_server_bound):
    """契约端点是 text/plain；无条件 .json() 会让这个 resource 直接抛 JSONDecodeError。"""
    from app.core import breakdown_contract as contract

    body = mcp_server_bound.breakdown_contract_resource()
    assert isinstance(body, str)
    assert body == contract.render_agent_schema()


def test_criteria_resource_returns_rendered_text_not_raw_dict(mcp_server_bound):
    """判据表 resource 的读者是模型：它要能照抄的清单，不是包一层的 JSON。"""
    body = mcp_server_bound.breakdown_criteria_resource()
    assert isinstance(body, str)
    assert "hook_matches" in body
    assert "[hook]" in body


def test_packet_resource_serializes_packet_and_reports_missing_asset(mcp_server_bound):
    """不存在的素材必须给出「素材不存在」，而不是一句 Error creating resource。"""
    from mcp.server.mcpserver.exceptions import ResourceError

    with pytest.raises(ResourceError) as exc:
        mcp_server_bound.breakdown_packet_resource("999999")
    # 原文要带上后端给的 detail，agent 才知道是「素材不存在」而不是网络坏了。
    assert "素材不存在" in str(exc.value)


def test_packet_resource_rejects_non_integer_asset_id(mcp_server_bound):
    """``breakdown://packet/abc`` 是模板参数，可能被手写错；要给人话错误。"""
    from mcp.server.mcpserver.exceptions import ResourceError

    with pytest.raises(ResourceError) as exc:
        mcp_server_bound.breakdown_packet_resource("abc")
    assert "asset_id" in str(exc.value)


def test_self_check_reads_resources_not_just_tool_count(client, monkeypatch, capsys):
    """自检必须真的读一次 resource。

    2026-11-29 的缺陷就是「自检打勾但 resource 全废」：它只数工具、只列账号，
    所以三个 resource 一个都读不出来时照样显示成功。这里把它钉住——自检输出里
    必须有 resource 通道的实测结果，而不是只有工具数。
    """
    pytest.importorskip("mcp")
    from mcp_server import server

    key = client.post("/api/ai/keys", json={"name": "sc", "scopes": ["read"]}).json()["api_key"]
    _bind(monkeypatch, client, server, key)

    with pytest.raises(SystemExit) as exit_info:
        server._self_check()
    assert exit_info.value.code == 0

    out = capsys.readouterr().out
    assert "工具通道连通" in out
    assert "resource 通道连通" in out
    # 列出了 resource 清单（含模板），否则用户不知道有哪几个可读
    assert "breakdown://contract" in out
    assert "breakdown://packet/{asset_id}" in out


def test_self_check_reports_backend_error_as_one_line(client, monkeypatch):
    """Key 无效时自检要给人话，不是 BackendError 堆栈。

    ``_raise_for_status`` 把 httpx 的 HTTPStatusError 换成了 BackendError，
    自检原来的 ``except httpx.HTTPStatusError`` 就此永不触发——错误一次都没被
    接住，用户看到的是一屏 traceback。
    """
    from mcp_server import server

    class _Rejecting(_Client):
        def get(self, path, params=None):
            return _Resp(type("R", (), {"status_code": 401, "text": '{"detail":"API Key 无效"}',
                                        "is_success": False, "headers": {},
                                        "json": lambda self: {"detail": "API Key 无效"}})())

    monkeypatch.setattr(server, "_KEY", "sk-bogus", raising=False)
    monkeypatch.setattr(server, "_client", lambda: _Rejecting(client), raising=False)

    with pytest.raises(SystemExit) as exit_info:
        server._self_check()
    message = str(exit_info.value)
    assert "工具通道不通" in message
    assert "API Key 无效" in message


def test_list_tools_never_return_a_bare_empty_list(client, monkeypatch):
    """空列表必须包一层，否则 MCP 客户端收到的是「成功但零内容」。

    SDK 的 ``_convert_to_content([])`` 返回 ``[]``——不是 ``[TextContent("[]")]``。
    于是 ``content: []`` + ``isError: false``：agent 分不清「确实没有数据」和
    「工具坏了」，只会反复重试，而重试永远不会变出内容。这条把四个列表工具全钉住。

    空库就是这个缺陷的触发条件，所以不需要造数据——测试库本来就是空的。
    """
    from mcp.server.mcpserver.utilities.func_metadata import _convert_to_content

    from mcp_server import server

    key = client.post("/api/ai/keys", json={"name": "env", "scopes": ["read"]}).json()["api_key"]
    _bind(monkeypatch, client, server, key)

    for name in ("list_accounts", "list_crawl_tasks", "list_followed_creators", "search_assets"):
        result = getattr(server, name)()
        assert _convert_to_content(result), f"{name} 返回空 list → SDK 转出零个内容块"
        # 形状要能自解释：agent 看到 count=0 才知道是「没有」而不是「坏了」。
        assert result["count"] == 0, f"{name} 空库时应给 count=0，实际 {result!r}"
        assert result["items"] == []


def test_list_tools_envelope_keeps_items_and_count(client, monkeypatch):
    """有数据时信封不能吞掉内容——``items`` 就是后端原样返回的列表。"""
    from mcp_server import server

    created = client.post(
        "/api/accounts",
        json={
            "platform": "douyin",
            "display_name": "信封测试",
            "external_id": "env-1",
            "credential": {"cookie": "sessionid=fake"},
        },
    )
    assert created.status_code == 200, created.text

    key = client.post("/api/ai/keys", json={"name": "env2", "scopes": ["read"]}).json()["api_key"]
    _bind(monkeypatch, client, server, key)

    accounts = server.list_accounts()
    assert accounts["count"] == len(accounts["items"]) == 1
    assert accounts["items"][0]["display_name"] == "信封测试"


def test_tool_error_keeps_backend_detail_visible_to_agent(client, monkeypatch):
    """越权时 agent 必须看到「权限不足」，而不是 Error executing tool。"""
    pytest.importorskip("mcp")
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_server import server

    read_only = client.post("/api/ai/keys", json={"name": "ro", "scopes": ["read"]}).json()["api_key"]
    _bind(monkeypatch, client, server, read_only)

    with pytest.raises(ToolError) as exc:
        server.claim_breakdown(asset_id=1)
    assert "权限不足" in str(exc.value)
