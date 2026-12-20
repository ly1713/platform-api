"""账号级同步开关（收藏 / 稍后再看 / 关注列表）——把「要人工打开的同步」摆在最显眼处。

背景（对齐抖小云的独立 job 开关）：收藏、稍后再看、关注列表各自独立，
用户必须先手动打开某一类，系统才去同步它。本模块提供账号维度的一览与开关读写：

- ``GET  /api/accounts/{id}/sync-switches``            列出该账号的三类开关及状态
- ``PUT  /api/accounts/{id}/sync-switches/{key}``      打开/关闭某一类（收藏/稍后再看/关注列表）

约定：
- 收藏 / 稍后再看：默认**关闭**，必须手动打开；打开即建订阅（不存在时按平台的单例源创建），
  并且打开就是「同步并下载」（``auto_download`` 同期变成 true）——账号级没有第二层开关。
- 关注列表：默认**开启**（导入关注即跟踪关系），但「同步博主名下视频」是更高一级的
  手动开关，落在 ``subscription.sync_videos``，不在本模块的账号级开关里。
- 本模块只负责"开关状态"，不在这里发起拉取；"是否真的同步了"看 sync_run（含 updated）。
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import search_guard
from app.core.crypto import decrypt_credential
from app.db import get_db
from app.core.db_ops import commit_or_conflict
from app.models import PlatformAccount, Subscription
from app.modules import get_adapter
from app.modules.platform_http import (
    PlatformApiError,
    PlatformAuthError,
    PlatformRateLimitError,
)
from app.services.subscription_service import get_or_create_singleton, get_singleton
from app import schemas
from app.core.authz import Action, require

router = APIRouter(prefix="/api", tags=["sync-switches"])


class SwitchIn(BaseModel):
    enabled: bool
    only_new: bool | None = None


class SwitchListOut(BaseModel):
    account_id: int
    platform: str
    switches: list[dict]


class SwitchUpdateOut(BaseModel):
    key: str
    enabled: bool
    subscription_id: int | None = None
    only_new: bool | None = None
    affected: int | None = None


def _platform_switch_keys(platform: str) -> list[str]:
    supported = getattr(get_adapter(platform), "singleton_sync_sources", ())
    return [key for key in ("favorite", "watch_later") if key in supported] + ["creator"]


@router.get("/sync-switches/capabilities", response_model=dict[str, list[str]], dependencies=[Depends(require(Action.ACCOUNT_READ))])
def switch_capabilities():
    """Return the account-level switch keys that exist for each platform."""
    from app.modules import REGISTRY

    return {platform: _platform_switch_keys(platform) for platform in REGISTRY}

# 账号级开关的稳定 key（前端按 key 渲染，不靠顺序）
_KIND_LABELS = {
    "favorite": ("收藏同步", "把「我的收藏」里的作品同步入库"),
    "watch_later": ("稍后再看", "把 B站「稍后再看」列表同步入库"),
}
_CREATOR_LABEL = ("关注列表", "跟踪我关注的博主；博主名下视频需要在卡片上单独开启")


def _active_creator_subs(db: Session, account_id: int) -> list[Subscription]:
    return list(
        db.scalars(
            select(Subscription).where(
                Subscription.account_id == account_id,
                Subscription.source_type == "creator",
                Subscription.deleted_at.is_(None),
            )
        ).all()
    )


def _singleton_sub(db: Session, account_id: int, source_type: str) -> Subscription | None:
    """取该账号下某个「单例源」订阅（委托 subscription_service：活跃优先、收敛多行）。"""
    return get_singleton(db, account_id, source_type)


def _switch_view(db: Session, account: PlatformAccount, source_type: str) -> dict | None:
    adapter = get_adapter(account.platform)
    supported = getattr(adapter, "singleton_sync_sources", None)
    if supported is not None and source_type not in supported:
        return None
    if source_type in _KIND_LABELS:
        label, desc = _KIND_LABELS[source_type]
        sub = _singleton_sub(db, account.id, source_type)
        return {
            "key": source_type,
            "source_type": source_type,
            "label": label,
            "description": desc,
            "enabled": bool(sub.enabled) if sub else False,
            "exists": sub is not None and sub.deleted_at is None,
            "subscription_id": sub.id if sub and sub.deleted_at is None else None,
            "only_new": sub.only_new if sub else True,
            "last_sync_at": sub.last_sync_at.isoformat() if sub and sub.last_sync_at else None,
        }
    return None


@router.get("/accounts/{account_id}/sync-switches", response_model=SwitchListOut, dependencies=[Depends(require(Action.ACCOUNT_READ))])
def list_switches(account_id: int, db: Session = Depends(get_db)):
    """列出账号的同步开关。收藏/稍后再看默认关闭，关注列表默认开启。"""
    account = db.get(PlatformAccount, account_id)
    if account is None or account.status == "deleted":
        raise HTTPException(status_code=404, detail="账号不存在或已停用")

    switches: list[dict] = []
    for source_type in ("favorite", "watch_later"):
        view = _switch_view(db, account, source_type)
        if view is not None:
            switches.append(view)

    creators = _active_creator_subs(db, account_id)
    switches.append(
        {
            "key": "creator",
            "source_type": "creator",
            "label": _CREATOR_LABEL[0],
            "description": _CREATOR_LABEL[1],
            "enabled": any(c.enabled for c in creators),
            "exists": bool(creators),
            "followed_count": len(creators),
            "video_sync_count": sum(1 for c in creators if c.sync_videos),
            "last_sync_at": max(
                (c.last_sync_at for c in creators if c.last_sync_at), default=None
            ).isoformat()
            if any(c.last_sync_at for c in creators)
            else None,
        }
    )
    return {"account_id": account.id, "platform": account.platform, "switches": switches}


@router.put("/accounts/{account_id}/sync-switches/{key}", response_model=SwitchUpdateOut, dependencies=[Depends(require(Action.ACCOUNT_MANAGE))])
async def update_switch(account_id: int, key: str, body: SwitchIn, db: Session = Depends(get_db)):
    """打开/关闭一类同步开关。打开收藏/稍后再看时按需创建订阅（幂等）。"""
    account = db.get(PlatformAccount, account_id)
    if account is None or account.status == "deleted":
        raise HTTPException(status_code=404, detail="账号不存在或已停用")

    if key == "creator":
        creators = _active_creator_subs(db, account_id)
        if not creators:
            raise HTTPException(status_code=400, detail="还没有关注列表，请先点「导入我的关注」")
        for sub in creators:
            sub.enabled = body.enabled
        db.commit()
        return {"key": "creator", "enabled": body.enabled, "affected": len(creators)}

    if key not in _KIND_LABELS:
        raise HTTPException(status_code=404, detail=f"未知的同步开关: {key}")

    view = _switch_view(db, account, key)
    if view is None:
        raise HTTPException(
            status_code=400,
            detail=f"{get_adapter(account.platform).label} 的「{_KIND_LABELS[key][0]}」不是账号级单例源",
        )

    from app.domain.subscription_switches import set_sync_intent

    sub = _singleton_sub(db, account.id, key)
    if sub is None:
        # 收藏是"整个账号"级别的单例源，remote_id 由平台决定（抖音为 sec_user_id）。
        if account.is_system or account.status not in ("active", "unchecked"):
            raise HTTPException(status_code=422, detail="账号已停用、系统账号或不可用")
        if not bool(account.sync_enabled):
            from app.services.account_state import SILENT_MESSAGE

            raise HTTPException(status_code=409, detail=SILENT_MESSAGE)
        if account.credential is None:
            raise HTTPException(status_code=400, detail="账号未录入凭证，请先在账号中心登录")
        remain = search_guard.active_cooldown_remaining(db, account.platform, account.id)
        if remain > 0:
            raise HTTPException(
                status_code=429,
                detail=f"平台风控冷却中，约 {max(1, remain // 60)} 分钟后可再试",
                headers={"Retry-After": str(remain)},
            )
        adapter = get_adapter(account.platform)
        credential = decrypt_credential(account.credential.ciphertext)
        try:
            sources = await adapter.list_sources(credential, key)
        except PlatformAuthError as exc:
            account.status = "expired"
            account.status_message = str(exc)[:512]
            account.last_checked_at = datetime.utcnow()
            db.commit()
            raise HTTPException(
                status_code=409,
                detail=f"账号登录态已失效，请重新登录：{exc}",
            ) from exc
        except PlatformRateLimitError as exc:
            kind = search_guard.classify_search_failure(exc)
            remain = search_guard.record_risk_cooldown(
                db, account.platform, account.id, op="sources", kind=kind
            )
            db.commit()
            raise HTTPException(
                status_code=429 if kind == "rate_limit" else 503,
                detail=f"平台风控：{exc}（已冷却约 {max(1, remain // 60)} 分钟）",
                headers={"Retry-After": str(remain)},
            ) from exc
        except PlatformApiError as exc:
            raise HTTPException(
                status_code=503 if exc.retryable else 422,
                detail=f"拉取订阅源失败：{exc}",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            kind = search_guard.classify_search_failure(exc)
            if kind in ("risk", "rate_limit"):
                remain = search_guard.record_risk_cooldown(
                    db, account.platform, account.id, op="sources", kind=kind
                )
                db.commit()
                raise HTTPException(
                    status_code=429 if kind == "rate_limit" else 503,
                    detail=f"平台风控：{exc}（已冷却约 {max(1, remain // 60)} 分钟）",
                    headers={"Retry-After": str(remain)},
                ) from exc
            raise HTTPException(status_code=502, detail=f"拉取订阅源失败：{exc}") from exc
        if not sources:
            raise HTTPException(status_code=400, detail=f"未取到「{_KIND_LABELS[key][0]}」的来源标识，请稍后重试")
        remote_id = str(sources[0].get("remote_id") or "").strip()
        if not remote_id:
            raise HTTPException(status_code=400, detail=f"未取到「{_KIND_LABELS[key][0]}」的来源标识，请稍后重试")
        # 上面的 await 期间可能有并发请求先建了同一行：统一走 get_or_create_singleton，
        # 撞唯一约束时回读复用而不是 500（ACC8）。
        sub = get_or_create_singleton(
            db,
            account_id=account.id,
            platform=account.platform,
            source_type=key,
            remote_id=remote_id,
            title=str(sources[0].get("title") or _KIND_LABELS[key][0]),
        )
    # Account-level sources must remain independently switchable: opening it must
    # mean enabled even when a previously archived row is revived.
    sub.enabled = body.enabled
    # 打开「收藏同步」就等于要下载：只写 enabled 会造出素材库里看不见的孤儿
    # 内容（NAS 上实测 62 条全部来自收藏）。见 app/domain/subscription_switches.py。
    set_sync_intent(sub, on=body.enabled)
    # 复活被移除过的来源：唯一约束 (account_id, source_type, remote_id) 不看 deleted_at
    if sub.deleted_at is not None:
        sub.deleted_at = None
    if body.only_new is not None:
        sub.only_new = body.only_new
    commit_or_conflict(db, "订阅已存在或正在被并发修改，请刷新后重试")
    db.refresh(sub)
    return {
        "key": key,
        "enabled": sub.enabled,
        "subscription_id": sub.id,
        "only_new": sub.only_new,
    }
