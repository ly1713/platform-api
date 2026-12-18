"""AI 接入管理 API（P4）：管理员侧。

- API Key 创建/列表/吊销（明文仅创建时返回一次）。
- 调用日志查询（审计）。
对外被 AI 调用的高层能力在 api/skills.py。
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import schemas
from app.core import agent_manifest, api_auth, call_log_catalog, security
from app.db import get_db
from app.models import ApiCallLog, ApiKey
from app.core.authz import Action, require

router = APIRouter(prefix="/api/ai", tags=["ai-access"])

# 合法 scope 从清单目录推导，不在这里另写一份。
# 写死过一次的后果：新增 ``understand`` 后，创建 Key 的接口仍然拒绝它，而界面上
# 已经把它列出来了——用户复制一个「界面允许、接口不接受」的 scope 只会撞 422。
_VALID_SCOPES = frozenset(agent_manifest.SCOPES)


class KeyCreate(BaseModel):
    name: str
    scopes: list[str] = ["read", "operate"]
    # 0 would make the key permanently unusable; cap protects the shared table.
    rate_limit_per_min: int = Field(default=60, ge=1, le=10000)


@router.get("/keys", response_model=list[schemas.ApiKeyOut], dependencies=[Depends(require(Action.AI_ACCESS_READ))])
def list_keys(db: Session = Depends(get_db)):
    keys = db.scalars(select(ApiKey).order_by(ApiKey.id.desc())).all()
    return [
        {
            "id": k.id,
            "name": k.name,
            "prefix": k.prefix,
            "scopes": k.scopes,
            "rate_limit_per_min": k.rate_limit_per_min,
            "enabled": k.enabled,
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
            "created_at": k.created_at.isoformat(),
        }
        for k in keys
    ]


@router.post("/keys", response_model=schemas.ApiKeyCreatedOut, dependencies=[Depends(require(Action.AI_KEY_MANAGE))])
def create_key(body: KeyCreate, db: Session = Depends(get_db)):
    if "knowledge" in body.scopes and set(body.scopes) != {"knowledge"}:
        raise HTTPException(422, "知识导出请使用单独的只读密钥")
    bad = set(body.scopes) - _VALID_SCOPES
    if bad:
        raise HTTPException(status_code=422, detail=f"非法 scope: {', '.join(bad)}")
    raw, key_hash, prefix = api_auth.generate_key()
    key = ApiKey(
        name=body.name,
        key_hash=key_hash,
        prefix=prefix,
        scopes=body.scopes,
        rate_limit_per_min=body.rate_limit_per_min,
    )
    db.add(key)
    db.commit()
    db.refresh(key)
    # 明文仅此一次返回
    return {"id": key.id, "name": key.name, "api_key": raw, "scopes": key.scopes}


@router.delete("/keys/{key_id}", response_model=schemas.OkOut, dependencies=[Depends(require(Action.AI_KEY_MANAGE))])
def revoke_key(key_id: int, db: Session = Depends(get_db)):
    key = db.get(ApiKey, key_id)
    if key is None:
        raise HTTPException(status_code=404, detail="Key 不存在")
    key.enabled = False
    db.commit()
    return {"ok": True}


@router.get(
    "/call-logs",
    response_model=list[schemas.ApiCallLogOut],
    dependencies=[Depends(require(Action.AI_ACCESS_READ))],
    responses={200: {"headers": {"X-Total-Count": {"schema": {"type": "integer"}}}}},
)
def call_logs(
    db: Session = Depends(get_db),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    status: Literal["ok", "error", "denied"] | None = Query(None),
    key_id: str | None = Query(None),
):
    filters = []
    if status:
        filters.append(ApiCallLog.status == status)
    if key_id not in (None, "", "all"):
        if key_id == "web":
            filters.append(ApiCallLog.key_id.is_(None))
        else:
            try:
                parsed_key_id = int(key_id)
            except ValueError:
                raise HTTPException(status_code=422, detail="key_id 必须是数字或 web")
            if parsed_key_id < 0:
                raise HTTPException(status_code=422, detail="key_id 必须是非负整数")
            filters.append(ApiCallLog.key_id == parsed_key_id)
    total = db.scalar(select(func.count(ApiCallLog.id)).where(*filters)) or 0
    logs = db.scalars(
        select(ApiCallLog)
        .where(*filters)
        .order_by(ApiCallLog.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    # Key 名字一次批量查出来（日志多时逐条 get 就是 N+1）。
    # 查不到 = Key 行已不在（库重置 / 日志来自旧库），前端据此显示「已删除的 Key」。
    key_ids = {x.key_id for x in logs if x.key_id is not None}
    keys = (
        {k.id: k for k in db.scalars(select(ApiKey).where(ApiKey.id.in_(key_ids))).all()}
        if key_ids
        else {}
    )
    out = []
    for x in logs:
        key = keys.get(x.key_id) if x.key_id is not None else None
        action = call_log_catalog.describe(x.tool)
        out.append(
            {
                "id": x.id,
                "key_id": x.key_id,
                "key_name": key.name if key else None,
                "key_prefix": key.prefix if key else None,
                "tool": x.tool,
                "action": action["label"],
                "action_summary": action["summary"],
                "params_summary": x.params_summary,
                "status": x.status,
                "duration_ms": x.duration_ms,
                "created_at": x.created_at.isoformat(),
            }
        )
    return JSONResponse(content=out, headers={"X-Total-Count": str(int(total))})
