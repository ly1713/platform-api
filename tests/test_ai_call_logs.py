"""「AI 接入 → 调用日志」人话化的契约测试。

普通用户看不懂原始日志的三个原因，各有一条测试守着：
1. ``tool`` 是英文标识（``search_assets``）→ 目录必须给每个写日志的动作配中文名，
   且扫描源码保证**新加的日志动作不会漏登记**（漏了界面会退回英文标识）。
2. 只回了 ``key_id`` 数字 → 接口必须带上 Key 的名字与前缀；Key 被删 / 网页会话
   没有 Key 行时如实回空，前端才能说人话而不是编一个名字。
3. 未知工具不编造名字：如实回显原始标识，说明留空。
"""

import ast
from pathlib import Path

from app.core import call_log_catalog
from app.models import ApiCallLog

API_DIR = Path(__file__).resolve().parents[1] / "app" / "api"

# 写调用日志的两个辅助函数签名不同，但 ``tool`` 都是第 3 个位置参数。
_LOG_HELPERS = {"_log", "_api_log"}


def _logged_tools_from_source() -> set[str]:
    found: set[str] = set()
    for path in sorted(API_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id not in _LOG_HELPERS or len(node.args) < 3:
                continue
            arg = node.args[2]
            assert isinstance(arg, ast.Constant) and isinstance(arg.value, str), (
                f"{path.name}:{node.lineno} 写日志的 tool 必须是字符串字面量，"
                "否则测试无法验证它已登记人话名"
            )
            found.add(arg.value)
    return found


def test_every_logged_tool_has_a_human_label():
    """源码里所有写日志的动作都必须在人话目录里登记（含中文短名）。"""
    logged = _logged_tools_from_source()
    assert logged, "没扫描到任何写日志的调用点——扫描逻辑或辅助函数名变了"
    missing = sorted(logged - set(call_log_catalog.CALL_ACTIONS))
    assert not missing, f"这些写日志的动作还没登记人话名（app/core/call_log_catalog.py）: {missing}"
    # 中文短名要真的是中文，不能再是一个英文标识符。
    for tool in logged:
        label = call_log_catalog.describe(tool)["label"]
        assert label != tool, f"{tool} 的中文短名不能等于原始标识"
        assert any("一" <= ch <= "鿿" for ch in label), f"{tool} 的中文短名不含中文: {label}"


def test_catalog_has_no_stale_entries():
    """目录里也不能留着源码已经不写的动作（防止改名后留一堆死条目）。"""
    logged = _logged_tools_from_source()
    stale = sorted(set(call_log_catalog.CALL_ACTIONS) - logged)
    assert not stale, f"这些目录条目在源码里已找不到对应日志调用（可能已改名）: {stale}"


def test_public_tools_carry_a_summary():
    """对外工具的动作说明来自清单 summary，不能是空的。"""
    for tool in _logged_tools_from_source():
        if tool.startswith("agent.") or tool in ("semantic_search",):
            assert call_log_catalog.describe(tool)["summary"], f"{tool} 缺少动作说明"


def test_describe_unknown_tool_falls_back_to_raw_name():
    """没登记的工具如实回显标识、不编名字、说明为空。"""
    assert call_log_catalog.describe("future_tool") == {"label": "future_tool", "summary": ""}


def _call(client, method, path, api_key):
    return client.request(method, path, headers={"Authorization": f"Bearer {api_key}"})


def test_call_logs_endpoint_returns_key_name_and_human_action(client, session):
    r = client.post("/api/ai/keys", json={"name": "我的内容助手", "scopes": ["read", "operate"]})
    assert r.status_code == 200, r.text
    key_id, raw = r.json()["id"], r.json()["api_key"]
    # 触发一条真实调用日志（GET /api/skills/accounts → tool="list_accounts"）。
    r = _call(client, "GET", "/api/skills/accounts", raw)
    assert r.status_code == 200, r.text

    logs = client.get("/api/ai/call-logs").json()
    assert logs, "调用之后应该有一条日志"
    item = logs[0]
    assert item["tool"] == "list_accounts"
    assert item["action"] == "查看账号列表"
    assert item["action_summary"], "对外工具的说明应来自清单"
    assert item["key_name"] == "我的内容助手"
    assert item["key_prefix"] and raw.startswith(item["key_prefix"])
    assert item["key_id"] == key_id
    assert item["status"] == "ok"
    assert isinstance(item["duration_ms"], int)


def test_call_logs_missing_key_and_null_key_are_null(client, session):
    """网页会话（key_id 为空）和已被删掉的 Key（查不到行）都如实回空名字。"""
    session.add_all(
        [
            ApiCallLog(key_id=None, tool="list_accounts", params_summary="", status="ok", duration_ms=3),
            ApiCallLog(key_id=987654, tool="future_tool", params_summary="", status="denied", duration_ms=1),
        ]
    )
    session.commit()

    logs = client.get("/api/ai/call-logs").json()
    by_tool = {}
    for item in logs:
        by_tool.setdefault(item["tool"], []).append(item)

    web = by_tool["list_accounts"][0]
    assert web["key_id"] is None
    assert web["key_name"] is None and web["key_prefix"] is None
    assert web["action"] == "查看账号列表"

    orphan = by_tool["future_tool"][0]
    assert orphan["key_id"] == 987654
    assert orphan["key_name"] is None and orphan["key_prefix"] is None
    assert orphan["action"] == "future_tool"  # 未知工具不编名字
    assert orphan["action_summary"] == ""
    assert orphan["status"] == "denied"


def test_call_logs_order_limit_offset_unchanged(client, session):
    session.add_all(
        [ApiCallLog(key_id=None, tool="list_accounts", params_summary=f"i={i}", status="ok", duration_ms=i) for i in range(5)]
    )
    session.commit()
    logs = client.get("/api/ai/call-logs?limit=2&offset=1").json()
    assert len(logs) == 2
    # 仍按 id 倒序：最新的在前。
    assert logs[0]["id"] > logs[1]["id"]
    assert logs[0]["params_summary"] == "i=3"
    assert logs[1]["params_summary"] == "i=2"


def test_key_lookup_is_batched_not_n_plus_one(client, session):
    """多条日志共用同一 Key 时只查一次 Key 表（防回退成逐条 get）。"""
    from sqlalchemy import event

    key = client.post("/api/ai/keys", json={"name": "批量查询", "scopes": ["read"]}).json()
    session.add_all(
        [
            ApiCallLog(key_id=key["id"], tool="list_accounts", params_summary="", status="ok", duration_ms=1)
            for _ in range(4)
        ]
    )
    session.commit()

    engine = session.get_bind()
    selects = []

    def _before(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT") and "api_key" in statement:
            selects.append(statement)

    event.listen(engine, "before_cursor_execute", _before)
    try:
        r = client.get("/api/ai/call-logs")
    finally:
        event.remove(engine, "before_cursor_execute", _before)
    assert r.status_code == 200
    assert all(x["key_name"] == "批量查询" for x in r.json() if x["key_id"] == key["id"])
    assert len(selects) == 1, f"Key 名字应一次批量查完，实际查了 {len(selects)} 次"


def test_call_logs_filters_and_total_header(client, session):
    """筛选（状态 / Key / 网页会话 / 已删除 Key）与总数必须在后端完成。"""
    session.add_all(
        [
            ApiCallLog(key_id=None, tool="list_accounts", params_summary="web-ok", status="ok", duration_ms=1),
            ApiCallLog(key_id=11, tool="list_accounts", params_summary="k11-ok", status="ok", duration_ms=1),
            ApiCallLog(key_id=11, tool="list_accounts", params_summary="k11-err", status="error", duration_ms=1),
            ApiCallLog(key_id=22, tool="list_accounts", params_summary="k22-denied", status="denied", duration_ms=1),
        ]
    )
    session.commit()

    r = client.get("/api/ai/call-logs?status=ok")
    assert r.status_code == 200
    assert r.headers["x-total-count"] == "2"
    assert {row["params_summary"] for row in r.json()} == {"web-ok", "k11-ok"}

    r = client.get("/api/ai/call-logs?key_id=web")
    assert r.status_code == 200
    assert r.headers["x-total-count"] == "1"
    assert [row["params_summary"] for row in r.json()] == ["web-ok"]

    r = client.get("/api/ai/call-logs?key_id=11&status=error")
    assert r.status_code == 200
    assert r.headers["x-total-count"] == "1"
    assert [row["params_summary"] for row in r.json()] == ["k11-err"]

    # 已删除 Key 留下的旧日志仍能按数字 key_id 查到。
    r = client.get("/api/ai/call-logs?key_id=22")
    assert r.status_code == 200
    assert [row["params_summary"] for row in r.json()] == ["k22-denied"]

    # 分页时 total 是过滤后的总数，而不是当前页条数。
    r = client.get("/api/ai/call-logs?limit=1&offset=1")
    assert r.status_code == 200
    assert r.headers["x-total-count"] == "4"
    assert len(r.json()) == 1

    assert client.get("/api/ai/call-logs?key_id=abc").status_code == 422
    assert client.get("/api/ai/call-logs?key_id=-1").status_code == 422
    assert client.get("/api/ai/call-logs?status=bogus").status_code == 422
