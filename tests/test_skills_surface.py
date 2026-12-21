"""外部 Skill API 与 MCP 工具的契约测试。

守两条线，避免"UI 说有、实际 405"这类漂移：
1. **路由存在性**：每个 skills 端点都必须真实存在且方法匹配
   （历史 bug：13 个 MCP 工具里 7 个打到 405 / 错误路径）。
2. **MCP 源文件与 API 对齐**：解析 mcp_server/server.py 里的 /api/skills 路径，
   逐个在 app.routes 里核对，改一边忘改另一边直接失败。
"""

import re
from pathlib import Path

import pytest

SERVER_PY = Path(__file__).resolve().parents[1] / "mcp_server" / "server.py"


def _make_key(client, scopes=("read", "operate")):
    r = client.post("/api/ai/keys", json={"name": "surface-test", "scopes": list(scopes)})
    assert r.status_code == 200, r.text
    return r.json()["api_key"]


def _route_map():
    from app.main import app

    out = {}
    for r in app.routes:
        if hasattr(r, "methods") and hasattr(r, "path") and r.path.startswith("/api/skills"):
            out.setdefault(r.path, set()).update(m for m in r.methods if m != "HEAD")
    return out


def _norm(p):
    return re.sub(r"\{[^}]+\}", "{p}", p)


def test_mcp_source_references_only_real_routes():
    """mcp_server/server.py 里写死的 /api/skills 路径必须都能在 app 里找到，且反向也不能漏接。"""
    src = SERVER_PY.read_text(encoding="utf-8")
    paths = set(re.findall(r'"(/api/skills[^"]*)"', src))
    route_norms = {_norm(p) for p in _route_map()}
    missing = [p for p in paths if _norm(p) not in route_norms]
    assert not missing, f"MCP server 引用了不存在的 skills 路由: {missing}"
    # 双向守卫：后端新增 /api/skills/* 路由忘记在 MCP 暴露时直接红灯（防 delete_asset 历史漏接）。
    unexposed = [p for p in route_norms if p not in {_norm(x) for x in paths}]
    assert not unexposed, f"后端有 /api/skills 路由未在 MCP server 暴露: {unexposed}"


def test_mcp_tools_all_registered():
    """MCP server 必须能导入并注册全部工具（防 SDK 版本/语法导致启动即崩）。"""
    pytest.importorskip("mcp")
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    required = {
        "list_accounts", "check_account", "start_qr_login", "poll_qr_login",
        "update_cookie", "create_crawl_task", "list_crawl_tasks", "run_crawl_task",
        "update_crawl_task", "delete_crawl_task", "list_crawl_runs",
        "list_subscriptions", "trigger_sync", "list_followed_creators",
        "follow_creator", "refresh_followed_creators", "update_followed_creator",
        "list_sync_switches", "update_sync_switch",
        "search_assets", "semantic_search_assets", "get_asset_detail", "get_transcript", "get_article",
        "get_asset_comments", "get_breakdown", "get_understanding",
        "process_asset", "delete_asset", "refresh_asset_metrics",
        "get_analytics", "get_creator_analytics", "get_keyword_analytics",
        "get_content_trend", "get_creator_report",
        "list_creator_distill_runs", "get_creator_distill_report",
        "export_assets", "import_article", "list_jobs", "get_job", "retry_job",
    }
    assert required <= names, f"缺少 MCP 工具: {required - names}"


def test_every_skill_route_reachable_with_key(client):
    """每个 skills 路由都不能是 405（方法/路径存在性）。"""
    raw = _make_key(client)
    H = {"Authorization": f"Bearer {raw}"}
    probes = [
        ("GET", "/api/skills/accounts", None, None),
        ("POST", "/api/skills/accounts/1/check", {}, None),
        ("POST", "/api/skills/accounts/qr-login", None, {"platform": "bilibili"}),
        ("GET", "/api/skills/accounts/qr-login/nope", None, None),
        ("POST", "/api/skills/accounts/cookie", {"platform": "bilibili", "cookie": "SESSDATA=a; bili_jct=b"}, None),
        ("GET", "/api/skills/accounts/1/sync-switches", None, None),
        ("POST", "/api/skills/accounts/1/sync-switches", {"key": "account", "enabled": True}, None),
        ("POST", "/api/skills/crawl-tasks", {"platform": "douyin", "keyword": "x"}, None),
        ("GET", "/api/skills/crawl-tasks", None, None),
        ("POST", "/api/skills/crawl-tasks/1/run", {}, None),
        ("POST", "/api/skills/crawl-tasks/1/update", {"enabled": False}, None),
        ("POST", "/api/skills/crawl-tasks/1/delete", {"confirm": False}, None),
        ("GET", "/api/skills/crawl-tasks/1/runs", None, {"limit": 5}),
        ("GET", "/api/skills/subscriptions", None, None),
        ("POST", "/api/skills/subscriptions/1/sync", {}, None),
        ("GET", "/api/skills/followed-creators", None, None),
        ("POST", "/api/skills/followed-creators", {"platform": "bilibili", "author_id": "u1"}, None),
        ("POST", "/api/skills/followed-creators/refresh", {"account_id": 1}, None),
        ("POST", "/api/skills/followed-creators/1/update", {"sync_enabled": True}, None),
        ("GET", "/api/skills/assets", None, {"limit": 5, "keyword": "test", "category": "tech", "author_id": "u1", "sort": "like_count"}),
        ("GET", "/api/skills/assets/1", None, None),
        ("GET", "/api/skills/assets/1/transcript", None, None),
        ("GET", "/api/skills/assets/1/article", None, None),
        ("GET", "/api/skills/assets/1/comments", None, {"limit": 10}),
        ("GET", "/api/skills/assets/1/breakdown", None, None),
        ("GET", "/api/skills/assets/1/understanding", None, None),
        ("POST", "/api/skills/assets/1/process", {"action": "download"}, None),
        ("POST", "/api/skills/assets/1/delete", {"confirm": False}, None),
        ("POST", "/api/skills/assets/1/refresh-metrics", {}, None),
        ("GET", "/api/skills/analytics", None, None),
        ("GET", "/api/skills/analytics/creators", None, {"limit": 5}),
        ("GET", "/api/skills/analytics/keywords", None, {"limit": 5}),
        ("GET", "/api/skills/analytics/content/1/trend", None, None),
        ("GET", "/api/skills/analytics/creator/u1/report", None, None),
        ("GET", "/api/skills/creator-distill/runs", None, {"limit": 5, "track": "article"}),
        ("GET", "/api/skills/creator-distill/runs/1", None, {"include_markdown": True}),
        ("POST", "/api/skills/assets/export", {"asset_ids": [1], "format": "md"}, None),
        # 非微信域名：在触网前就被 422 拦下，用于验证路由存在性而不联网
        ("POST", "/api/skills/import-article", {"url": "https://example.com/s/x"}, None),
        ("GET", "/api/skills/jobs", None, {"limit": 5}),
        ("GET", "/api/skills/jobs/1", None, {"include_logs": True}),
        ("POST", "/api/skills/jobs/1/retry", {}, None),
    ]
    for method, path, body, params in probes:
        if method == "GET":
            r = client.get(path, headers=H, params=params)
        else:
            r = client.post(path, json=body, headers=H, params=params)
        assert r.status_code != 405, f"{method} {path} -> 405（路由不存在或方法不匹配）"


def test_new_operate_skill_routes_enforce_scope(client):
    """新增写操作接口必须拦截只读 Key（403）。"""
    raw = _make_key(client, scopes=("read",))
    H = {"Authorization": f"Bearer {raw}"}
    assert client.post("/api/skills/assets/1/process", json={"action": "download"}, headers=H).status_code == 403
    assert client.post("/api/skills/crawl-tasks/1/run", json={}, headers=H).status_code == 403
    assert client.post("/api/skills/crawl-tasks/1/update", json={"enabled": False}, headers=H).status_code == 403
    assert client.post("/api/skills/crawl-tasks/1/delete", json={"confirm": True}, headers=H).status_code == 403
    assert client.post("/api/skills/followed-creators", json={"platform": "bilibili", "author_id": "u1"}, headers=H).status_code == 403
    assert client.post("/api/skills/followed-creators/refresh", json={"account_id": 1}, headers=H).status_code == 403
    assert client.post("/api/skills/followed-creators/1/update", json={"sync_enabled": True}, headers=H).status_code == 403
    assert client.post("/api/skills/accounts/1/sync-switches", json={"key": "account", "enabled": True}, headers=H).status_code == 403
    assert client.post("/api/skills/assets/1/refresh-metrics", json={}, headers=H).status_code == 403
    assert client.post("/api/skills/jobs/1/retry", json={}, headers=H).status_code == 403
    assert client.post("/api/skills/assets/1/delete", json={"confirm": True}, headers=H).status_code == 403


def test_mcp_cookie_and_qr_tools_expose_target_parameters():
    source = SERVER_PY.read_text(encoding="utf-8")
    assert "def update_cookie(" in source
    start = source.index("def update_cookie(")
    end = source.index("# ---------- 采集/同步 ----------", start)
    signature = source[start:end]
    assert "account_id" in signature and "external_id" in signature
    assert "def start_qr_login(platform: str, account_id:" in source


def test_mcp_search_assets_exposes_keyword_and_filter_parameters():
    """search_assets 必须透传后端已支持的关键词与筛选/排序/分页参数。"""
    import inspect
    pytest.importorskip("mcp")
    import os

    os.environ.setdefault("PLATFORM_API_KEY", "dummy-for-import")
    from mcp_server import server

    params = set(inspect.signature(server.search_assets).parameters)
    required = {
        "platform", "keyword", "account_id", "author_id", "category", "content_type",
        "download_status", "transcribe_status", "analyze_status",
        "sort", "limit", "offset",
    }
    assert required <= params, f"search_assets 缺少参数: {required - params}"
