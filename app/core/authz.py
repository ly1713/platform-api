"""路由访问控制的唯一策略表（默认拒绝）。

路由不再各自拼 ``require_admin_or_scope(...)`` / ``require_scope(...)``，只声明
``Depends(require(Action.XXX))``。每个 Action 的访问者集合集中在 :data:`POLICY`：

- ``admin_session=True``：管理员会话（Bearer session token 或 httpOnly Cookie）可用；
- ``scopes``：API Key 需要具备其中至少一个 scope；空集表示不接受 API Key。

依赖返回值保持既有约定：管理员会话返回 ``"admin"``，API Key 返回 ``ApiKey`` 对象
（调用日志用它记录 key_id）。

``require(action)`` 生成的依赖函数带 ``__authz_action__`` 标记，架构测试
（``tests/architecture/test_route_authz_coverage.py``）据此检查每个受保护路由都
声明了策略，未声明即失败。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.core import api_auth, security
from app.core.agent_manifest import BREAKDOWN_SCOPE, UNDERSTAND_SCOPE
from app.db import get_db


class Action(str, Enum):
    """业务动作。一个路由至少声明一个 Action。"""

    # --- 认证 / 系统 ---
    AUTH_CHANGE_PASSWORD = "auth.change_password"
    EVENTS_READ = "events.read"
    SYSTEM_READ = "system.read"
    SYSTEM_MANAGE = "system.manage"
    UPGRADE_RUN = "upgrade.run"

    # --- 账号中心 ---
    ACCOUNT_READ = "account.read"
    ACCOUNT_MANAGE = "account.manage"

    # --- 订阅 / 关注列表 ---
    SUBSCRIPTION_READ = "subscription.read"
    SUBSCRIPTION_MANAGE = "subscription.manage"
    FOLLOWED_CREATOR_READ = "followed_creator.read"
    FOLLOWED_CREATOR_MANAGE = "followed_creator.manage"

    # --- 素材 / 采集 / 导入 ---
    ASSET_READ = "asset.read"
    ASSET_MANAGE = "asset.manage"
    CRAWL_TASK_READ = "crawl_task.read"
    CRAWL_TASK_MANAGE = "crawl_task.manage"
    CRAWL_RUN = "crawl.run"
    IMPORT_MANAGE = "import.manage"
    MEDIA_READ = "media.read"
    ANALYTICS_READ = "analytics.read"

    # --- AI 接入 / 流水线 ---
    AI_ACCESS_READ = "ai_access.read"
    AI_KEY_MANAGE = "ai_access.key_manage"
    PIPELINE_READ = "pipeline.read"
    PIPELINE_MANAGE = "pipeline.manage"
    PLATFORM_READ = "platform.read"

    # --- 外部 Agent（管理员会话，或对应 scope 的 API Key）---
    AGENT_READ = "agent.read"
    AGENT_BREAKDOWN = "agent.breakdown"
    AGENT_UNDERSTAND = "agent.understand"

    # --- 语义检索 ---
    SEMANTIC_READ = "semantic.read"
    SEMANTIC_INDEX = "semantic.index"

    # --- 模型接入（凭据与地址绑定、供应商配置一律要求 admin）---
    PROVIDER_READ = "model.provider_read"
    PROVIDER_MANAGE = "model.provider_manage"
    MODEL_MANAGE = "model.manage"
    MODEL_PROBE = "model.probe"
    MODEL_ASSIGN = "model.assign"

    # --- Skills API（只接受 API Key，不接受管理员 Cookie/Bearer 会话）---
    SKILLS_READ = "skills.read"
    SKILLS_WRITE = "skills.write"


@dataclass(frozen=True)
class Policy:
    """一个 Action 的访问者集合。"""

    scopes: frozenset[str] = frozenset()
    admin_session: bool = True

    def __post_init__(self) -> None:
        if not self.admin_session and not self.scopes:
            raise ValueError("Policy 必须至少允许管理员会话或一个 API Key scope")


_ADMIN_ONLY = Policy(scopes=frozenset(), admin_session=True)
_READ_OPERATE_ADMIN = Policy(scopes=frozenset({"read", "operate", "admin"}), admin_session=True)
_OPERATE_ADMIN = Policy(scopes=frozenset({"operate", "admin"}), admin_session=True)
_ADMIN_SCOPE = Policy(scopes=frozenset({"admin"}), admin_session=True)


POLICY: dict[Action, Policy] = {
    # 认证 / 系统：管理员会话专用
    Action.AUTH_CHANGE_PASSWORD: _ADMIN_ONLY,
    Action.EVENTS_READ: _ADMIN_ONLY,
    Action.SYSTEM_READ: _ADMIN_ONLY,
    Action.SYSTEM_MANAGE: _ADMIN_ONLY,
    Action.UPGRADE_RUN: _ADMIN_ONLY,
    # 账号 / 订阅 / 关注 / 素材 / 采集 / 导入 / 媒体 / 分析：管理员会话专用
    Action.ACCOUNT_READ: _ADMIN_ONLY,
    Action.ACCOUNT_MANAGE: _ADMIN_ONLY,
    Action.SUBSCRIPTION_READ: _ADMIN_ONLY,
    Action.SUBSCRIPTION_MANAGE: _ADMIN_ONLY,
    Action.FOLLOWED_CREATOR_READ: _ADMIN_ONLY,
    Action.FOLLOWED_CREATOR_MANAGE: _ADMIN_ONLY,
    Action.ASSET_READ: _ADMIN_ONLY,
    Action.ASSET_MANAGE: _ADMIN_ONLY,
    Action.CRAWL_TASK_READ: _ADMIN_ONLY,
    Action.CRAWL_TASK_MANAGE: _ADMIN_ONLY,
    Action.CRAWL_RUN: _ADMIN_ONLY,
    Action.IMPORT_MANAGE: _ADMIN_ONLY,
    Action.MEDIA_READ: _ADMIN_ONLY,
    Action.ANALYTICS_READ: _ADMIN_ONLY,
    # AI 接入 / 流水线
    Action.AI_ACCESS_READ: _ADMIN_ONLY,
    Action.AI_KEY_MANAGE: _ADMIN_ONLY,
    Action.PIPELINE_READ: _ADMIN_ONLY,
    Action.PIPELINE_MANAGE: _ADMIN_ONLY,
    Action.PLATFORM_READ: _ADMIN_ONLY,
    # 外部 Agent：读类 read/operate/admin，交作业类需 breakdown/understand
    Action.AGENT_READ: _READ_OPERATE_ADMIN,
    Action.AGENT_BREAKDOWN: Policy(scopes=frozenset({BREAKDOWN_SCOPE, "operate", "admin"})),
    Action.AGENT_UNDERSTAND: Policy(scopes=frozenset({UNDERSTAND_SCOPE, "operate", "admin"})),
    # 语义检索
    Action.SEMANTIC_READ: _READ_OPERATE_ADMIN,
    Action.SEMANTIC_INDEX: _OPERATE_ADMIN,
    # 模型接入：读类可 read；任何凭证/地址/模型目录/工作分配变更只给 admin
    Action.PROVIDER_READ: _READ_OPERATE_ADMIN,
    Action.PROVIDER_MANAGE: _ADMIN_SCOPE,
    Action.MODEL_MANAGE: _ADMIN_SCOPE,
    Action.MODEL_PROBE: _ADMIN_SCOPE,
    Action.MODEL_ASSIGN: _ADMIN_SCOPE,
    # Skills：只接受 API Key（外部 Agent 通道）
    Action.SKILLS_READ: Policy(scopes=frozenset({"read", "operate", "admin"}), admin_session=False),
    Action.SKILLS_WRITE: Policy(scopes=frozenset({"operate", "admin"}), admin_session=False),
}


def action_of(dep) -> Action | None:
    """取依赖函数上标记的 Action；未标记返回 None。"""
    action = getattr(dep, "__authz_action__", None)
    return action if isinstance(action, Action) else None


def _make_admin_session_dep():
    def dep(request: Request, db: Session = Depends(get_db)) -> str:
        return security.require_admin(request, db)

    return dep


def require(action: Action):
    """依赖工厂：按 :data:`POLICY` 校验 ``action`` 的访问者。"""
    if action not in POLICY:
        raise ValueError(f"Action 未在 POLICY 中声明：{action}")
    policy = POLICY[action]
    if policy.admin_session and not policy.scopes:
        dep = _make_admin_session_dep()
    elif policy.admin_session:
        dep = api_auth.require_admin_or_scope(*sorted(policy.scopes))
    else:
        dep = api_auth.require_scope(*sorted(policy.scopes))
    dep.__authz_action__ = action
    return dep
