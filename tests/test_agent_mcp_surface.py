"""拆解外移的 MCP 表面：工具/资源与 HTTP 路由必须一一对应。

为什么单独成文件而不是塞进 ``test_skills_surface``：那一份守的是 ``/api/skills``，
这一份守的是 ``/api/agent``。两者是不同通道（前者是平台能力，后者是拆解任务
的取料/回传），混在一份里会让「新增一个工具」变成改一份越来越长的清单。

守三条：
1. 每个新工具的名字都在 MCP server 里真实注册；
2. server.py 里写死的 ``/api/agent`` 路径都能在 app 里找到（改一边忘改另一边 → 红）；
3. 契约与判据表由**后端渲染**，server.py 不含字段表的第二份副本。
"""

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

    with pytest.raises(RuntimeError) as exc_info:
        server.delete_asset(asset_id=999999, confirm=False)
    msg = str(exc_info.value)
    assert "422" in msg and "confirm=true" in msg
