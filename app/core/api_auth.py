"""API Key 鉴权（P4）：外部 AI / HTTP 客户端用。

- Key 形如 sk-<random>，只存 sha256 哈希，明文仅创建时返回一次。
- scope 控权：read（查询）/ operate（建任务/登录）/ admin（设置）。
- 每次调用落 api_call_log，可审计、可吊销。
- 限流：数据库按 key 每分钟计数，重启与多进程共享同一窗口。
"""

import hashlib
import secrets

from fastapi import Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import ApiKey
from app.core import security

_PREFIX = "sk-"


def generate_key() -> tuple[str, str, str]:
    """返回 (明文key, 哈希, 展示前缀)。"""
    raw = _PREFIX + secrets.token_urlsafe(32)
    key_hash = hashlib.sha256(raw.encode()).hexdigest()
    prefix = raw[:10]
    return raw, key_hash, prefix


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _minute_start(now=None):
    from datetime import datetime

    current = now or datetime.utcnow()
    return current.replace(second=0, microsecond=0)


def _check_rate(key: ApiKey, db: Session) -> bool:
    """Atomically consume one slot in the current minute.

    The conditional UPSERT is the concurrency boundary: two API workers or a
    restart can no longer both "forget" the window.  Rows are tiny and are
    pruned by the worker janitor.
    """
    return consume_rate_slot(db, key.id, key.rate_limit_per_min)


def consume_rate_slot(db: Session, key_id: int, limit: int, *, now=None) -> bool:
    """Consume one slot for ``key_id`` in ``now``'s minute.

    Exposed separately so restart and multi-process behavior can be tested
    without fabricating HTTP requests.
    """
    minute = _minute_start(now)
    # PostgreSQL and SQLite share this UPSERT shape.
    stmt = text(
        """
        INSERT INTO api_rate_window (key_id, window_start, count, updated_at)
        VALUES (:key_id, :window_start, 1, :now)
        ON CONFLICT (key_id, window_start) DO UPDATE
        SET count = api_rate_window.count + 1, updated_at = excluded.updated_at
        WHERE api_rate_window.count < :limit
        """
    )
    from datetime import datetime

    result = db.execute(
        stmt,
        {
            "key_id": key_id,
            "window_start": minute,
            "limit": limit,
            "now": now or datetime.utcnow(),
        },
    )
    db.commit()
    return (result.rowcount or 0) > 0


def authenticate(request: Request, db: Session) -> ApiKey:
    auth = request.headers.get("Authorization", "")
    raw = auth.removeprefix("Bearer ").strip()
    if not raw:
        raise HTTPException(status_code=401, detail="缺少 API Key")
    key = db.query(ApiKey).filter(ApiKey.key_hash == _hash(raw), ApiKey.enabled.is_(True)).first()
    if key is None:
        raise HTTPException(status_code=401, detail="API Key 无效或已禁用")
    if not _check_rate(key, db):
        raise HTTPException(status_code=429, detail="超出调用频率限制")
    return key


def authenticate_scope(raw: str, db: Session, needed: tuple[str, ...] = ()) -> ApiKey:
    """按**明文 Key** 校验并检查 scope，不依赖 FastAPI ``Request``。

    存在的理由：远程 MCP 端点的鉴权发生在 ASGI 中间件里，那里拿到的是裸
    ``Authorization`` 头而不是 ``Request`` 对象。抽这一层是为了让两条通道
    （``/api/skills/*`` 与 ``/mcp``）走**逐字相同**的校验——同一张表、同一份
    限流窗口、同样的错误语义。复制一份很容易在后续改动里漂移，而漂移的后果
    是远程端点变成一个不落限流的旁路。
    """
    token = (raw or "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="缺少 API Key")
    key = db.query(ApiKey).filter(ApiKey.key_hash == _hash(token), ApiKey.enabled.is_(True)).first()
    if key is None:
        raise HTTPException(status_code=401, detail="API Key 无效或已禁用")
    if not _check_rate(key, db):
        raise HTTPException(status_code=429, detail="超出调用频率限制")
    if needed and not any(scope in (key.scopes or []) for scope in needed):
        raise HTTPException(status_code=403, detail=f"权限不足，需要 scope: {', '.join(needed)}")
    from datetime import datetime

    key.last_used_at = datetime.utcnow()
    db.commit()
    return key


def _oauth_identity_key(db: Session, needed: tuple[str, ...], request: Request | None = None) -> ApiKey:
    """当前请求的 OAuth 身份能否满足 ``needed``，能则返回它代表的那把 ApiKey。

    背景：OAuth 通道转发到 ``/api/skills/*`` 时请求里**没有** ``Authorization``
    头——令牌不是 API Key，不能当 Bearer 发给后端；而 Key 明文从来没有落库，
    也拿不到。身份通过进程内 ContextVar 传下来（``mcp_remote.current_identity``）。

    为什么依然返回 ApiKey 行而不是造一个假对象：``/api/skills/*`` 的路由会读
    ``key.id`` 落审计日志、读 ``key.name`` 记报告产出方。返回真的那一行，审计与
    限流窗口就和 API Key 通道完全同源——否则「谁调了什么」会分裂成两套。

    **两处来源，顺序固定**：

    1. 进程内 ContextVar（同一次 ASGI 调用链内的直连场景）；
    2. 请求头 ``IDENTITY_HEADER``（工具层经 httpx 转发到本进程回环端口时）。

    第 2 条不是冗余：转发是**真的发一次 HTTP 请求**，那是一次新的 ASGI 调用，
    后端看不到调用方的 ContextVar。只靠第 1 条时，OAuth 握手全绿、``/mcp``
    放行，但每个工具调用都 401「缺少 API Key」——看起来像令牌没生效，实际是
    身份没跟过去。头里的身份带本进程 HMAC 签名且密钥随机，外部伪造不了。

    **身份是空就返回 None**，调用方据此回落到正常的 Bearer 校验，不改变任何
    既有行为（stdio 与 API Key 通道走的还是原路）。
    """
    try:
        from app.core.mcp_remote import current_identity, identity_from_header
    except ImportError:  # 单独部署的极简环境没有 mcp_remote
        return None
    identity = current_identity()
    if identity is None and request is not None:
        from app.core.mcp_remote import IDENTITY_HEADER

        identity = identity_from_header(request.headers.get(IDENTITY_HEADER))
    if identity is None:
        return None
    api_key_id, scopes = identity
    if needed and not any(s in scopes for s in needed):
        raise HTTPException(status_code=403, detail=f"权限不足，需要 scope: {', '.join(needed)}")
    key = db.query(ApiKey).filter(ApiKey.id == api_key_id, ApiKey.enabled.is_(True)).first()
    if key is None:
        # 令牌有效但背后的 Key 被删/禁用：必须拒绝。管理员在 UI 上禁用一把 Key
        # 时不会去翻 OAuth 表，这条路径是那个动作真正生效的地方。
        raise HTTPException(status_code=401, detail="授权所用的 API Key 已失效，请重新授权")
    if not _check_rate(key, db):
        raise HTTPException(status_code=429, detail="超出调用频率限制")
    from datetime import datetime

    key.last_used_at = datetime.utcnow()
    db.commit()
    return key


def require_scope(*needed: str):
    """依赖工厂：要求 key 具备指定 scope 之一。

    同时认两种身份：请求头里的 ``sk-...``，以及远程 MCP 的 OAuth 身份。
    """

    def dep(request: Request, db: Session = Depends(get_db)) -> ApiKey:
        oauth = _oauth_identity_key(db, tuple(needed), request)
        if oauth is not None:
            return oauth
        key = authenticate(request, db)
        if needed and not any(s in key.scopes for s in needed):
            raise HTTPException(status_code=403, detail=f"权限不足，需要 scope: {', '.join(needed)}")
        from datetime import datetime

        key.last_used_at = datetime.utcnow()
        db.commit()
        return key

    return dep


def require_admin_or_scope(*needed: str):
    """管理员 session 或 API Key scope 任一满足即可的依赖工厂。

    注意：多个 FastAPI ``Depends`` 是 AND 关系，不能把 require_admin 与
    require_scope 同时挂在路由上。
    """

    def dep(request: Request, db: Session = Depends(get_db)):
        # OAuth 身份优先于请求头：远程 MCP 经 OAuth 转发过来时压根没有
        # Authorization 头，只有进程内身份（或签名身份头）。
        oauth = _oauth_identity_key(db, tuple(needed), request)
        if oauth is not None:
            return oauth

        raw = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if raw.startswith(_PREFIX):
            key = (
                db.query(ApiKey)
                .filter(ApiKey.key_hash == _hash(raw), ApiKey.enabled.is_(True))
                .first()
            )
            if key is None:
                raise HTTPException(status_code=401, detail="API Key 无效或已禁用")
            if not _check_rate(key, db):
                raise HTTPException(status_code=429, detail="超出调用频率限制")
            if needed and not any(scope in key.scopes for scope in needed):
                raise HTTPException(status_code=403, detail=f"权限不足，需要 scope: {', '.join(needed)}")
            from datetime import datetime

            key.last_used_at = datetime.utcnow()
            db.commit()
            return key

        # 非 sk- 的 Bearer 视为管理员 session；管理员 Cookie 只在这里兜底，
        # 对已识别的 API Key 通道永远不构成冲突。
        token = raw or request.cookies.get(security.SESSION_COOKIE, "")
        if not security.token_valid(token, db):
            raise HTTPException(status_code=401, detail="未登录或会话已过期")
        return "admin"

    return dep
