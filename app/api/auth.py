from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app import schemas
from app.core import security
from app.db import get_db
from app.core.authz import Action, require

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 会话 Cookie 有效期与 token 一致（7 天）。httpOnly 防脚本读取，
# SameSite=Lax 兼容局域网直接访问；HTTP 部署下不能设 Secure，否则 Cookie 不生效。
_COOKIE_MAX_AGE = 7 * 24 * 3600


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        security.SESSION_COOKIE,
        token,
        max_age=_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )


@router.get("/status", response_model=schemas.AuthStatus)
def auth_status(db: Session = Depends(get_db)):
    return schemas.AuthStatus(initialized=security.get_admin_hash(db) is not None)


@router.post("/setup", response_model=schemas.TokenResponse)
def setup(body: schemas.SetupRequest, response: Response, db: Session = Depends(get_db)):
    if security.get_admin_hash(db) is not None:
        raise HTTPException(status_code=400, detail="管理员密码已设置，请直接登录")
    if not security.initialize_admin_hash(db, body.password):
        raise HTTPException(status_code=400, detail="管理员密码已设置，请直接登录")
    token = security.issue_token(db)
    _set_session_cookie(response, token)
    return schemas.TokenResponse(token=token)


@router.post("/login", response_model=schemas.TokenResponse)
def login(
    body: schemas.LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    client_ip = security.client_ip_from_request(request)
    # 只预检 IP 桶（不计预算）：被这个 IP 自己打满后，正确密码也要等窗口过去。
    ip_allowed, retry_after = security.login_ip_allowed(db, client_ip)
    if not ip_allowed:
        raise HTTPException(
            status_code=429,
            detail="登录尝试过于频繁，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    stored = security.get_admin_hash(db)
    if stored is None:
        raise HTTPException(status_code=400, detail="尚未初始化，请先设置管理员密码")
    if security.verify_password(body.password, stored):
        # 成功不清单次预算，反而清空 IP 桶与全局桶：合法登录不受分布式失败拖累。
        security.clear_login_budget(db, client_ip)
        token = security.issue_token(db)
        _set_session_cookie(response, token)
        return schemas.TokenResponse(token=token)
    # 密码错误：全局失败预算满了就限速（分布式猜测到此为止），但正确密码仍能
    # 走上面的成功分支把全局桶清空，攻击者无法把管理员锁在门外。
    global_allowed, global_retry = security.login_global_allowed(db)
    if not global_allowed:
        raise HTTPException(
            status_code=429,
            detail="登录尝试过于频繁，请稍后再试",
            headers={"Retry-After": str(global_retry)},
        )
    security.record_login_failure(db, client_ip)
    raise HTTPException(status_code=401, detail="密码错误")


@router.post("/logout", response_model=schemas.OkOut)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip() or request.cookies.get(security.SESSION_COOKIE, "")
    security.revoke_token(db, token)
    response.delete_cookie(security.SESSION_COOKIE, path="/")
    return {"ok": True}


@router.post("/change-password", response_model=schemas.OkOut, dependencies=[Depends(require(Action.AUTH_CHANGE_PASSWORD))])
def change_password(
    body: schemas.ChangePasswordRequest,
    response: Response,
    db: Session = Depends(get_db),
    _: str = Depends(security.require_admin),
):
    stored = security.get_admin_hash(db)
    if stored is None or not security.verify_password(body.old_password, stored):
        raise HTTPException(status_code=401, detail="原密码错误")
    security.set_admin_hash(db, body.new_password)
    security.bump_session_epoch(db)
    # The password-change response itself must not leave its caller with a
    # token from the old epoch.
    response.delete_cookie(security.SESSION_COOKIE, path="/")
    return {"ok": True}
