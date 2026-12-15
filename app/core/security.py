"""单管理员认证与会话边界。

- 管理员密码哈希存 system_setting（PBKDF2-SHA256），首次启动必须先设置密码。
- 登录成功签发随机 session token，有效期 7 天；token 只以 SHA-256 摘要落库，
  因此 API 重启、多个进程和反向代理后的多个 worker 看到的是同一份会话状态。
- token 绑定数据库中的非秘密 session epoch；改密/登出立即撤销。
- 登录失败预算与 API Key 限流一样落库，避免重启或多副本绕过。
"""

import hashlib
import ipaddress
import secrets
import threading
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AdminSession, AuthRateEvent, SystemSetting

_PBKDF2_ITERATIONS = 200_000
_TOKEN_TTL = 7 * 24 * 3600
_LOGIN_WINDOW_SECONDS = 5 * 60
_LOGIN_PER_IP_LIMIT = 5
_LOGIN_GLOBAL_LIMIT = 25

ADMIN_PASSWORD_KEY = "admin_password_hash"
SESSION_EPOCH_KEY = "session_epoch"
# 会话 Cookie 名；视频等标签无法带 Authorization 头，靠它鉴权。
SESSION_COOKIE = "xsai_session"
_SQLITE_LOGIN_LOCK = threading.Lock()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
    return f"{salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split("$")
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), _PBKDF2_ITERATIONS)
    return secrets.compare_digest(dk.hex(), dk_hex)


def get_admin_hash(db: Session) -> str | None:
    row = db.get(SystemSetting, ADMIN_PASSWORD_KEY)
    return row.value if row else None


def set_admin_hash(db: Session, password: str) -> None:
    row = db.get(SystemSetting, ADMIN_PASSWORD_KEY)
    if row is None:
        row = SystemSetting(key=ADMIN_PASSWORD_KEY)
        db.add(row)
    row.value = hash_password(password)
    db.commit()


def initialize_admin_hash(db: Session, password: str) -> bool:
    """Atomically claim the single-admin slot.

    Checking ``get_admin_hash`` and then writing is racy: two first-run requests
    can both observe an empty table.  The primary key on ``SystemSetting.key``
    is the actual serialization point; only the request that inserts it wins.
    """
    from sqlalchemy.exc import IntegrityError

    db.add(SystemSetting(key=ADMIN_PASSWORD_KEY, value=hash_password(password)))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _epoch(db: Session) -> int:
    row = db.get(SystemSetting, SESSION_EPOCH_KEY)
    try:
        return int(row.value) if row is not None else 0
    except (TypeError, ValueError):
        return 0


def utcnow() -> datetime:
    return datetime.utcnow()


def _session_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def _login_cutoff(now: datetime) -> datetime:
    return now - timedelta(seconds=_LOGIN_WINDOW_SECONDS)


def _login_keys(client_ip: str) -> tuple[str, str]:
    ip_key = "ip:" + hashlib.sha256((client_ip or "unknown").encode()).hexdigest()
    return ip_key, "global"


def _lock_login_keys(db: Session, keys: list[str]) -> None:
    """Serialize count-and-insert across API processes.

    PostgreSQL gets transaction-scoped advisory locks, released automatically at
    commit.  SQLite is only supported for development/tests; a process lock keeps
    threaded tests honest and does not pretend to provide multi-host atomicity.
    """
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        from sqlalchemy import text

        # Fixed lock namespace derived from the key.  Sorting makes the lock
        # order deterministic, avoiding deadlocks between IP and global locks.
        for key in sorted(keys):
            token = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") & 0x7FFF_FFFF_FFFF_FFFF
            db.execute(text("SELECT pg_advisory_xact_lock(:token)"), {"token": token})


def _count_events(db: Session, key: str, cutoff: datetime) -> int:
    from sqlalchemy import func, select

    return int(
        db.scalar(
            select(func.count(AuthRateEvent.id)).where(
                AuthRateEvent.key == key,
                AuthRateEvent.created_at > cutoff,
            )
        )
        or 0
    )


def _oldest_event_at(db: Session, key: str, cutoff: datetime) -> datetime | None:
    from sqlalchemy import select

    return db.scalar(
        select(AuthRateEvent.created_at)
        .where(AuthRateEvent.key == key, AuthRateEvent.created_at > cutoff)
        .order_by(AuthRateEvent.created_at)
        .limit(1)
    )


def _consume_sliding_attempts(
    db: Session,
    keys_and_limits: list[tuple[str, int]],
    *,
    now: datetime,
) -> tuple[bool, int]:
    from sqlalchemy import delete

    cutoff = _login_cutoff(now)
    keys = [key for key, _limit in keys_and_limits]
    _lock_login_keys(db, keys)

    # Prune expired rows inside the same transaction.  This keeps the table
    # bounded even if the worker janitor is temporarily stopped.
    db.execute(
        delete(AuthRateEvent).where(
            AuthRateEvent.key.in_(keys),
            AuthRateEvent.created_at <= cutoff,
        )
    )
    blocked: list[tuple[datetime, int]] = []
    for key, limit in keys_and_limits:
        if _count_events(db, key, cutoff) >= limit:
            oldest = _oldest_event_at(db, key, cutoff)
            if oldest is not None:
                retry = int((oldest + timedelta(seconds=_LOGIN_WINDOW_SECONDS) - now).total_seconds())
                blocked.append((oldest, max(1, retry)))
    if blocked:
        db.rollback()
        return False, max(retry for _oldest, retry in blocked)

    db.add_all([AuthRateEvent(key=key, created_at=now) for key, _limit in keys_and_limits])
    db.commit()
    return True, 0


def consume_login_attempt(db: Session, client_ip: str, *, now: datetime | None = None) -> tuple[bool, int]:
    """Reserve a login attempt for one IP and the deployment-wide budget.

    The IP bucket prevents one host from burning the global budget; the global
    bucket prevents an attacker from rotating addresses forever.  A successful
    login clears only the IP bucket, so a legitimate retry is not punished by
    its own earlier typos while distributed guessing remains bounded.
    """
    current = now or utcnow()
    ip_key, global_key = _login_keys(client_ip)
    if db.get_bind().dialect.name != "postgresql":
        with _SQLITE_LOGIN_LOCK:
            return _consume_sliding_attempts(
                db,
                [(ip_key, _LOGIN_PER_IP_LIMIT), (global_key, _LOGIN_GLOBAL_LIMIT)],
                now=current,
            )
    return _consume_sliding_attempts(
        db,
        [(ip_key, _LOGIN_PER_IP_LIMIT), (global_key, _LOGIN_GLOBAL_LIMIT)],
        now=current,
    )


def login_allowed(db: Session, client_ip: str, *, now: datetime | None = None) -> tuple[bool, int]:
    """Read-only view used by tests/diagnostics; login consumes via the call above."""
    current = now or utcnow()
    cutoff = _login_cutoff(current)
    ip_key, global_key = _login_keys(client_ip)
    ip_count = _count_events(db, ip_key, cutoff)
    global_count = _count_events(db, global_key, cutoff)
    if ip_count < _LOGIN_PER_IP_LIMIT and global_count < _LOGIN_GLOBAL_LIMIT:
        return True, 0
    oldest = _oldest_event_at(db, ip_key if ip_count >= _LOGIN_PER_IP_LIMIT else global_key, cutoff)
    retry = 1
    if oldest is not None:
        retry = max(1, int((oldest + timedelta(seconds=_LOGIN_WINDOW_SECONDS) - current).total_seconds()))
    return False, retry


def _bucket_allowed(
    db: Session, key: str, limit: int, current: datetime
) -> tuple[bool, int]:
    cutoff = _login_cutoff(current)
    if _count_events(db, key, cutoff) < limit:
        return True, 0
    oldest = _oldest_event_at(db, key, cutoff)
    retry = 1
    if oldest is not None:
        retry = max(1, int((oldest + timedelta(seconds=_LOGIN_WINDOW_SECONDS) - current).total_seconds()))
    return False, retry


def login_ip_allowed(
    db: Session, client_ip: str, *, now: datetime | None = None
) -> tuple[bool, int]:
    """IP 桶只读预检：该 IP 是否还有登录机会（不计入预算）。"""
    current = now or utcnow()
    ip_key, _global_key = _login_keys(client_ip)
    return _bucket_allowed(db, ip_key, _LOGIN_PER_IP_LIMIT, current)


def login_global_allowed(
    db: Session, *, now: datetime | None = None
) -> tuple[bool, int]:
    """全局（管理员身份）失败预算只读预检。"""
    current = now or utcnow()
    _ip_key, global_key = _login_keys("")
    return _bucket_allowed(db, global_key, _LOGIN_GLOBAL_LIMIT, current)


def _record_sliding_failures(db: Session, keys: list[str], *, now: datetime) -> None:
    from sqlalchemy import delete

    cutoff = _login_cutoff(now)
    _lock_login_keys(db, keys)
    db.execute(
        delete(AuthRateEvent).where(
            AuthRateEvent.key.in_(keys),
            AuthRateEvent.created_at <= cutoff,
        )
    )
    db.add_all([AuthRateEvent(key=key, created_at=now) for key in keys])
    db.commit()


def record_login_failure(db: Session, client_ip: str, *, now: datetime | None = None) -> None:
    """一次**失败**登录同时计入 IP 桶与全局桶。

    成功登录从不预扣预算，只由本函数在密码错误时计数；因此正常的重试不会被
    自己的失败拖累，攻击者的失败才消耗额度。
    """
    current = now or utcnow()
    ip_key, global_key = _login_keys(client_ip)
    keys = [ip_key, global_key]
    if db.get_bind().dialect.name != "postgresql":
        with _SQLITE_LOGIN_LOCK:
            _record_sliding_failures(db, keys, now=current)
        return
    _record_sliding_failures(db, keys, now=current)


def clear_login_budget(db: Session, client_ip: str, *, now: datetime | None = None) -> None:
    """成功登录后清空 IP 桶与全局桶。

    清全局桶是必要的：否则攻击者用 25 次失败（可轮换 IP）就能把管理员锁在门外
    直到窗口过期——真正的管理员用正确密码登录必须能立即恢复并清零失败记录。
    """
    from sqlalchemy import delete

    ip_key, global_key = _login_keys(client_ip)
    db.execute(delete(AuthRateEvent).where(AuthRateEvent.key.in_((ip_key, global_key))))
    db.commit()


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    from app.config import settings

    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in (settings.trusted_proxies or "").replace(";", ",").split(","):
        item = part.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return networks


def _ip_in_networks(address: str, networks: list) -> bool:
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return False
    return any(ip in network for network in networks)


def client_ip_from_request(request) -> str:
    """取客户端 IP；只有来自受信反向代理的请求才采信转发头。

    默认（``trusted_proxies`` 为空）直接用 TCP 对端地址，客户端伪造
    ``X-Forwarded-For`` / ``X-Real-IP`` 不影响登录限流桶。配置了受信代理后，
    从 XFF 右侧往左跳过受信代理，取第一个不受信的地址（真实客户端）。
    """
    peer = request.client.host if request.client else "unknown"
    networks = _trusted_proxy_networks()
    if not networks or not _ip_in_networks(peer, networks):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        candidates = [part.strip() for part in forwarded.split(",") if part.strip()]
        for candidate in reversed(candidates):
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if not _ip_in_networks(candidate, networks):
                return candidate
        if candidates:
            return candidates[0]
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        try:
            ipaddress.ip_address(real_ip)
            return real_ip
        except ValueError:
            pass
    return peer


def issue_token(db: Session | None = None) -> str:
    if db is None:
        from app.db import SessionLocal

        with SessionLocal() as local:
            return issue_token(local)
    token = f"{_epoch(db)}.{secrets.token_urlsafe(32)}"
    now = utcnow()
    db.add(
        AdminSession(
            token_hash=_session_hash(token),
            expires_at=now + timedelta(seconds=_TOKEN_TTL),
            created_at=now,
        )
    )
    db.commit()
    return token


def revoke_token(db: Session | None = None, token: str = "") -> None:
    if db is None:
        from app.db import SessionLocal

        with SessionLocal() as local:
            revoke_token(local, token)
        return
    row = db.get(AdminSession, _session_hash(token))
    if row is not None:
        row.revoked_at = utcnow()
        db.commit()


def bump_session_epoch(db: Session | None = None) -> None:
    """Invalidate every token issued in the previous epoch.

    The epoch is persisted in ``SystemSetting`` so another API process sees the
    invalidation immediately, without storing any credential material there.
    """
    if db is None:
        from app.db import SessionLocal

        with SessionLocal() as local:
            bump_session_epoch(local)
        return
    row = db.get(SystemSetting, SESSION_EPOCH_KEY)
    epoch = _epoch(db) + 1
    if row is None:
        row = SystemSetting(key=SESSION_EPOCH_KEY)
        db.add(row)
    row.value = str(epoch)
    db.commit()
    from sqlalchemy import delete

    db.execute(delete(AdminSession))
    db.commit()


def token_valid(token: str, db: Session | None = None) -> bool:
    """Validate a persisted session, shared by every API process."""
    if not token:
        return False
    if db is None:
        from app.db import SessionLocal

        with SessionLocal() as local:
            return token_valid(token, local)
    prefix, _, _secret = token.partition(".")
    try:
        issued_epoch = int(prefix)
    except ValueError:
        return False
    if issued_epoch != _epoch(db):
        return False
    row = db.get(AdminSession, _session_hash(token))
    if row is None or row.revoked_at is not None or row.expires_at < utcnow():
        return False
    return True


def require_admin(request: Request, db: Session = Depends(get_db)) -> str:
    """FastAPI 依赖：校验 Authorization: Bearer <token>，或会话 Cookie。

    接受 Cookie 是为了让 ``<video src>`` 这类无法自定义请求头的标签也能鉴权
    （登录时同时下发 httpOnly Cookie）。
    """
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip()
    if not token:
        token = request.cookies.get(SESSION_COOKIE, "")
    if not token_valid(token, db):
        raise HTTPException(status_code=401, detail="未登录或会话已过期")
    return "admin"
