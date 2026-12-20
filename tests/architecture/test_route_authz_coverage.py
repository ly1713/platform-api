"""护栏：每个受保护路由都必须声明 authz Action；公开路由必须在显式白名单里。

未声明 Action 的路由就是「忘了加鉴权」或「绕开策略表」的同义词。白名单只允许
缩小：新增未声明路由会直接失败，缩小后要同步删掉白名单条目。
"""

from __future__ import annotations

from fastapi.routing import APIRoute

from app.core import authz
from app.main import app
from baselines import LEGACY_UNMARKED_ROUTES

# 唯一允许匿名访问的 /api 路由（与 tests/test_route_security.py 的公开白名单一致）
PUBLIC_ROUTES: frozenset[str] = frozenset({
    "GET /api/agent/media/{asset_id}",  # 短时签名 URL（凭证在 URL 里）
    "GET /api/auth/status",
    "GET /api/system/capabilities",
    "GET /api/system/version",
    "POST /api/auth/login",
    "POST /api/auth/logout",
    "POST /api/auth/setup",
    # 知识库一键导入：凭证是管理员生成的一次性随机码本身（短 TTL、用一次即废），
    # 换取 knowledge 只读密钥；长期密钥不走公开口。见 app/api/knowledge.py。
    "POST /api/knowledge/pair/exchange",
})


def _iter_route_keys():
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api"):
            continue
        methods = sorted(m for m in (route.methods or set()) if m not in ("HEAD", "OPTIONS"))
        for method in methods:
            yield f"{method} {route.path}", route


def _actions_for(route: APIRoute) -> set[authz.Action]:
    found: set[authz.Action] = set()
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        action = authz.action_of(dep.call)
        if action is not None:
            found.add(action)
        stack.extend(dep.dependencies)
    return found


def test_policy_table_covers_every_action():
    assert set(authz.POLICY) == set(authz.Action)
    for action, policy in authz.POLICY.items():
        assert policy.admin_session or policy.scopes, f"{action} 没有任何访问者"
        assert policy.scopes <= {"read", "operate", "admin", "breakdown", "understand", "knowledge"}, action


def test_require_marks_dependency_with_action():
    for action in authz.Action:
        dep = authz.require(action)
        assert authz.action_of(dep) == action


def test_every_protected_route_declares_authz_action():
    unmarked: set[str] = set()
    public_seen: set[str] = set()
    for key, route in _iter_route_keys():
        actions = _actions_for(route)
        if key in PUBLIC_ROUTES:
            public_seen.add(key)
            assert not actions, f"公开路由不应再挂 authz 依赖：{key}"
            continue
        if not actions:
            unmarked.add(key)
            continue
        assert len(actions) == 1, f"{key} 声明了多个 Action：{sorted(a.value for a in actions)}"
        for action in actions:
            assert action in authz.POLICY, f"{key} 的 Action 不在策略表：{action}"

    assert public_seen == set(PUBLIC_ROUTES), (
        "公开白名单里有不存在的路由（或方法不对）："
        + ", ".join(sorted(set(PUBLIC_ROUTES) - public_seen))
    )

    legacy = set(LEGACY_UNMARKED_ROUTES)
    new_offenders = sorted(unmarked - legacy)
    stale = sorted(legacy - unmarked)
    assert not new_offenders and not stale, (
        "受保护路由的 Action 声明与现状白名单不一致：\n"
        f"  新增未声明（必须补 authz.require）：{new_offenders}\n"
        f"  已迁移但白名单未缩小：{stale}"
    )
