"""拆解认领租约：外部 agent 的「我在做这条」凭据与回收规则。

为什么需要租约而不是「谁回传算谁的」：外部 agent 拿料后可能失联、可能超时、
也可能两个 agent 同时在做同一条。没有租约时这些问题都以「报告莫名其妙被覆盖」
的形式暴露，事后无从追溯。租约把这三件事变成可查询的事实：

- **谁在做**：``agent_name`` + ``claimed_at``；
- **做到什么时候**：``lease_until``，过期即可被接管；
- **试过几次**：``attempts``，超过上限就不再外放，落成**可见**的 error。

回传必须带 ``lease_token``：A 的租约过期后 B 接手，A 迟到的回传不能覆盖 B 的结果。

红线：本模块只碰 ``breakdown_claim`` 与 ``viral_breakdown.status``；报告内容
的归一化在 ``core.breakdown_contract``，料包组装在 ``services.breakdown_packet``。

租约的**算法**在 ``services.claim_lease``（与视频理解共用同一套）；本模块只负责
拆解特有的部分：认领时把报告置成 ``doing``、发事件、过期后是兜底还是报错。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import events
from app.core.breakdown_settings import get_breakdown_settings
from app.domain.workflow import ACTIVE_RUN_STATES, StepState
from app.models import (
    BreakdownClaim,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    ViralBreakdown,
)
from app.services import claim_lease
from app.services.claim_lease import (
    ClaimConflict,
    ClaimExhausted,
    ClaimRetry,
    is_live,
    lease_deadline,
    now_utc,
)

__all__ = [
    "ClaimConflict",
    "ClaimExhausted",
    "claim_breakdown",
    "complete_claim",
    "expired_claims",
    "get_claim",
    "is_live",
    "reconcile_claims",
    "release_claim",
    "verify_lease",
]

# 兼容旧名字：本模块历史上导出了这两个下划线函数，测试与调用方可能还在用。
_now = now_utc
_lease_deadline = lease_deadline


def get_claim(db: Session, asset_id: int) -> BreakdownClaim | None:
    return db.scalar(select(BreakdownClaim).where(BreakdownClaim.asset_id == asset_id))


def _external_step(db: Session, asset_id: int) -> PipelineStep | None:
    """该素材当前停在 ``external`` 的拆解步骤（必须属于活动运行）。

    认领/回收都必须以这个步骤为唯一真相：只看 ``viral_breakdown`` 会把已取消
    运行留下的旧步骤、或内部处理中的素材再次外放，导致两边同时写同一份报告。
    """
    return db.scalar(
        select(PipelineStep)
        .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
        .where(
            PipelineRun.asset_id == asset_id,
            PipelineRun.status.in_(ACTIVE_RUN_STATES),
            PipelineStep.step == "breakdown",
            PipelineStep.status == StepState.EXTERNAL.value,
        )
        .order_by(PipelineStep.id.desc())
        .limit(1)
    )


def _ensure_breakdown_row(db: Session, asset_id: int) -> ViralBreakdown:
    """确保存在一行待拆解记录（外部模式下的入队产物）。"""
    row = db.scalar(select(ViralBreakdown).where(ViralBreakdown.asset_id == asset_id))
    if row is None:
        row = ViralBreakdown(asset_id=asset_id, status="pending")
        db.add(row)
    return row


class _BreakdownStore:
    """把 ``breakdown_claim`` 接进通用租约算法（事务边界由本类掌握）。"""

    label = "素材"

    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, asset_id: int) -> BreakdownClaim | None:
        return get_claim(self.db, asset_id)

    def lock(self, asset_id: int) -> BreakdownClaim | None:
        # PostgreSQL 下 FOR UPDATE 会把并发认领串行化；SQLite 忽略该子句，
        # 冲突由 asset_id 唯一约束兜底（见 commit 的 ClaimRetry）。
        return self.db.scalar(
            select(BreakdownClaim)
            .where(BreakdownClaim.asset_id == asset_id)
            .with_for_update()
        )

    def new(self, asset_id: int) -> BreakdownClaim:
        row = BreakdownClaim(asset_id=asset_id)
        self.db.add(row)
        return row

    def on_claimed(self, claim: BreakdownClaim, agent_name: str) -> None:
        row = _ensure_breakdown_row(self.db, claim.asset_id)
        # doing 表示「有人在做」：UI 与 workflow_engine 都认这个状态，不必认识租约。
        if row.status in ("pending", "error"):
            row.status = "doing"
            row.error = ""
        # events.publish 会 flush 整个 session，因此并发插入撞上唯一约束时
        # IntegrityError 可能在 publish 里就抛出——必须和 _flush 包在同一层
        # 捕获里，统一回滚并转成 ClaimRetry，交给通用算法重读重判（MOD6）。
        try:
            events.publish(
                "breakdown_claim",
                {
                    "asset_id": claim.asset_id,
                    "agent": agent_name,
                    "lease_until": claim.lease_until.isoformat(),
                },
                db=self.db,
            )
            self.db.flush()
        except IntegrityError as exc:
            self.db.rollback()
            raise ClaimRetry() from exc

    def on_renewed(self, claim: BreakdownClaim, agent_name: str) -> None:
        _ensure_breakdown_row(self.db, claim.asset_id)
        self._flush()

    def _flush(self) -> None:
        try:
            self.db.flush()
        except IntegrityError as exc:
            self.db.rollback()
            raise ClaimRetry() from exc

    def commit(self) -> None:
        try:
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise ClaimRetry() from exc

    def rollback(self) -> None:
        self.db.rollback()


def claim_breakdown(
    db: Session,
    asset_id: int,
    *,
    agent_name: str,
    settings_map: dict | None = None,
    now: datetime | None = None,
) -> tuple[BreakdownClaim, bool]:
    """认领一条素材，返回 ``(认领行, 是否新建/续租成功)``。

    语义见 ``services.claim_lease.claim``；本函数只负责拆解特有的两个前提：
    素材必须存在且未删除，租期/上限取自拆解设置。
    """
    current = now or now_utc()
    s = settings_map if settings_map is not None else get_breakdown_settings(db)
    asset = db.get(MediaAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        raise ClaimConflict(f"素材不存在: {asset_id}")

    if _external_step(db, asset_id) is None:
        raise ClaimConflict(
            f"素材 {asset_id} 当前不在「等待外部拆解」状态（可能已由平台完成或被关闭）"
        )

    outcome = claim_lease.claim(
        _BreakdownStore(db),
        asset_id,
        agent_name=agent_name,
        lease_minutes=int(s.get("claim_lease_min") or 30),
        max_attempts=int(s.get("max_attempts") or 3),
        now=current,
    )
    return outcome.claim, True


def verify_lease(
    db: Session, asset_id: int, lease_token: str, *, now: datetime | None = None
) -> BreakdownClaim:
    """回传前的租约校验：token 必须匹配且未过期。"""
    return claim_lease.verify(_BreakdownStore(db), asset_id, lease_token, now=now)


def release_claim(
    db: Session, asset_id: int, lease_token: str, *, reason: str = "", now: datetime | None = None
) -> None:
    """主动放弃：清空 token（保留 attempts 计数），报告回到 pending 等人接。"""
    claim = verify_lease(db, asset_id, lease_token, now=now)
    claim_lease.clear(claim, now=now)
    row = db.scalar(select(ViralBreakdown).where(ViralBreakdown.asset_id == asset_id))
    if (
        row is not None
        and row.status == "doing"
        and _external_step(db, asset_id) is not None
    ):
        row.status = "pending"
        row.error = reason[:512] if reason else ""
    db.commit()


def complete_claim(db: Session, asset_id: int) -> None:
    """回传成功后释放租约（保留 attempts：它记的是「交给外部几次」，是历史事实）。"""
    claim = get_claim(db, asset_id)
    if claim is None:
        return
    claim_lease.clear(claim)


def expired_claims(db: Session, *, now: datetime | None = None) -> list[BreakdownClaim]:
    """所有「有 token 但已过期」的认领（回收流程用）。"""
    current = now or now_utc()
    rows = db.scalars(
        select(BreakdownClaim).where(
            BreakdownClaim.lease_token != "", BreakdownClaim.lease_until <= current
        )
    ).all()
    return list(rows)


def _reclaimable_claims(
    db: Session, *, now: datetime, max_attempts: int
) -> list[BreakdownClaim]:
    """过期租约 + 「已释放但次数已用尽」的认领（后者不能永远卡在 pending）。"""
    return list(
        db.scalars(
            select(BreakdownClaim).where(
                or_(
                    and_(
                        BreakdownClaim.lease_token != "",
                        BreakdownClaim.lease_until <= now,
                    ),
                    and_(
                        BreakdownClaim.lease_token == "",
                        BreakdownClaim.attempts >= max_attempts,
                    ),
                )
            )
        ).all()
    )


def reconcile_claims(db: Session, *, now: datetime | None = None) -> dict[str, int]:
    """回收过期租约：还回队列，或用尽次数后落成可见 error / 兜底。

    这是「外部 agent 认领后失联」的唯一出口。没有它，那条素材会永远显示
    「等待外部 Agent 处理」，用户既不知道发生了什么，也没法处理。

    返回 ``{"released": n, "exhausted": m, "fallback": k}``。
    """
    from app.services import breakdown_dispatch as dispatch

    current = now or now_utc()
    settings_map = get_breakdown_settings(db)
    max_attempts = int(settings_map.get("max_attempts") or 3)
    out = {"released": 0, "exhausted": 0, "fallback": 0}

    for claim in _reclaimable_claims(
        db, now=current, max_attempts=max_attempts
    ):
        attempts = claim.attempts or 0
        agent = claim.agent_name or "unknown"
        had_live_token = bool(claim.lease_token)
        claim_lease.clear(claim, now=current)

        # 步骤已不在活动运行的 external（已回传/被取消/执行器切回内部）：迟到的
        # 过期认领只清 token，不能把步骤或报告改回 pending / 触发兜底。
        if _external_step(db, claim.asset_id) is None:
            db.commit()
            continue

        row = db.scalar(select(ViralBreakdown).where(ViralBreakdown.asset_id == claim.asset_id))
        if row is not None and row.status == "done":
            db.commit()
            continue  # 已有人回传过（迟到的过期行），不动结果

        if attempts < max_attempts:
            if row is not None and row.status == "doing":
                row.status = "pending"
            if had_live_token:
                out["released"] += 1
            db.commit()
            continue

        reason = f"外部 agent「{agent}」认领 {attempts} 次均未回传"
        if dispatch.fallback_to_internal(db, claim.asset_id, reason=reason):
            out["fallback"] += 1
            db.commit()
            continue
        dispatch.mark_external_exhausted(db, claim.asset_id, attempts=attempts)
        out["exhausted"] += 1
        db.commit()

    return out
