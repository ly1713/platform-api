"""流式路由不得把数据库事务挂在整条响应上。

回归背景（2026-12-16 NAS 生产实测）：``/api/events/stream`` 的鉴权依赖走
``Depends(get_db)``，FastAPI 要等 SSE 流结束才执行收尾；浏览器一条连接挂了
4 分多钟，pg_stat_activity 里对应的会话一直是 ``idle in transaction``，占着
连接、压住 vacuum 水位，还拿 ACCESS SHARE 锁挡住 admin_session 的 DDL。
"""

import pytest
from fastapi.routing import APIRoute

from app.core import authz, security
from app.core.authz import Action
from app.main import app


def _route_authz_deps(route: APIRoute):
    found = []
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        if authz.action_of(dep.call) is not None:
            found.append(dep.call)
        stack.extend(dep.dependencies)
    return found


class _SpySession:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


def test_release_session_dependency_closes_db_after_auth(monkeypatch):
    monkeypatch.setattr(security, "require_admin", lambda request, db: "admin")
    dep = authz.require(Action.EVENTS_READ, release_session=True)
    db = _SpySession()
    assert dep(request=None, db=db) == "admin"
    assert db.closed == 1
    assert authz.action_of(dep) == Action.EVENTS_READ


def test_default_auth_dependency_does_not_close_early(monkeypatch):
    """普通 JSON 路由共享请求级会话给 endpoint 用，不能提前关掉。"""
    monkeypatch.setattr(security, "require_admin", lambda request, db: "admin")
    dep = authz.require(Action.EVENTS_READ)
    db = _SpySession()
    assert dep(request=None, db=db) == "admin"
    assert db.closed == 0


def test_events_stream_route_uses_releasing_auth_dependency():
    route = next(
        r
        for r in app.routes
        if isinstance(r, APIRoute) and r.path == "/api/events/stream"
    )
    deps = _route_authz_deps(route)
    assert deps, "SSE 路由必须保留 authz 依赖（架构护栏要求）"
    assert all(getattr(dep, "__release_session__", False) for dep in deps)


def test_release_session_only_supported_for_admin_only_actions():
    with pytest.raises(ValueError):
        authz.require(Action.AGENT_READ, release_session=True)
    with pytest.raises(ValueError):
        authz.require(Action.SKILLS_READ, release_session=True)
