"""Security regression tests for transport-level boundaries."""

import re

from app.main import app


def test_events_stream_requires_admin(anon_client):
    response = anon_client.get("/api/events/stream")
    assert response.status_code == 401


def test_every_non_public_api_route_rejects_anonymous_requests(anon_client):
    """A newly added router must not become public by forgetting a dependency.

    GET probes are enough to prove the authentication dependency runs before the
    handler; mutating methods use an empty body because authentication precedes
    body validation on these routes.  The explicit public allowlist is tiny and
    reviewed here rather than duplicated in every router.
    """
    public = {
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/setup",
        "/api/auth/logout",
        "/api/system/version",
        # 运行能力探测：前端点「转录」前先查它，才能立刻给出"这个环境能不能转 /
        # 缺什么 / 怎么补"。挡在 require_admin 后面会让首次进入/会话过期的用户
        # 只拿到 401，表现为交互黑洞。返回内容只有组件名与可用性，无凭证。
        "/api/system/capabilities",
        # 外部 agent 的签名下载通道：凭证是 URL 里的 HMAC 签名，不是会话。挂在
        # require_admin 后面这条路就没意义（下载器带不了自定义头），放开又不安全，
        # 所以用「绑死 asset_id + key_id + 过期时刻」的短时签名（15 分钟）。
        # 未带签名一律 403，不会退化成 422——参数声明成可选就是为了这个。
        "/api/agent/media/{asset_id}",
        # 知识库一次配对码换只读密钥：凭证是随机码本身，不是会话（见
        # tests/architecture/test_route_authz_coverage.py 同步登记）。
        "/api/knowledge/pair/exchange",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
    failures = []
    seen = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = {m for m in getattr(route, "methods", set()) if m not in ("HEAD", "OPTIONS")}
        if not path.startswith("/api") or path in public or path in seen:
            continue
        seen.add(path)
        probe_path = re.sub(r"\{[^}]+\}", "1", path)
        for method in methods:
            response = anon_client.request(
                method,
                probe_path,
                json={} if method in ("POST", "PUT", "PATCH") else None,
            )
            if response.status_code not in (401, 403):
                failures.append(f"{method} {probe_path} -> {response.status_code}")
    assert not failures, "未鉴权即可到达的业务路由: " + ", ".join(failures)
