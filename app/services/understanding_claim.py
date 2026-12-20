"""视频理解的认领租约：外部 agent 的「这条我在做」凭据与回收。

租约算法本身在 ``services.claim_lease``（与拆解共用）；本模块只负责理解特有的部分：

- 认领成功后把 pipeline_step 从 ``external`` 之外的东西补齐（步骤必须已经是
  ``external``——那是 ``understand_dispatch`` 判定「该外派」的产物，不是这里造的）；
- 回传时写 ``video_understanding`` 并把步骤推到 ``done``，让下游拆解能继续；
- 过期回收：还回队列，或用尽次数后落成**可见** error。

为什么不复用 ``breakdown_claim``：两者的产物状态机完全不同。拆解写
``viral_breakdown.status``，理解写 ``pipeline_step`` + ``video_understanding``，
硬塞进同一个模块的结果是每处都要 ``if kind == "breakdown"``。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import events
from app.core.understand_contract import (
    UNDERSTAND_CONTRACT_VERSION,
    normalize_result,
)
from app.core.evidence_class import evidence_class_of
from app.core.process_settings import get_process_settings
from app.core.understand_settings import get_understand_settings
from app.domain.workflow import ACTIVE_RUN_STATES, StepState
from app.models import (
    ContentItem,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    UnderstandingClaim,
    VideoUnderstanding,
)
from app.services import claim_lease
from app.services.claim_lease import (
    ClaimConflict,
    ClaimExhausted,
    ClaimRetry,
    is_live,
    now_utc,
)

__all__ = [
    "ClaimConflict",
    "ClaimExhausted",
    "claim_understanding",
    "complete_claim",
    "expired_claims",
    "get_claim",
    "is_live",
    "reconcile_claims",
    "release_claim",
    "report_understanding",
    "verify_lease",
]


def get_claim(db: Session, asset_id: int) -> UnderstandingClaim | None:
    return db.scalar(
        select(UnderstandingClaim).where(UnderstandingClaim.asset_id == asset_id)
    )


def _external_step(db: Session, asset_id: int) -> PipelineStep | None:
    """该素材当前停在 ``external`` 的理解步骤（必须属于活动运行）。"""
    return db.scalar(
        select(PipelineStep)
        .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
        .where(
            PipelineRun.asset_id == asset_id,
            PipelineRun.status.in_(ACTIVE_RUN_STATES),
            PipelineStep.step == "understand_video",
            PipelineStep.status == StepState.EXTERNAL.value,
        )
        .order_by(PipelineStep.id.desc())
        .limit(1)
    )


class _UnderstandStore:
    label = "素材"

    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, asset_id: int) -> UnderstandingClaim | None:
        return get_claim(self.db, asset_id)

    def lock(self, asset_id: int) -> UnderstandingClaim | None:
        # 与拆解同口径：事务内锁行，让并发认领串行化（MOD6）。
        return self.db.scalar(
            select(UnderstandingClaim)
            .where(UnderstandingClaim.asset_id == asset_id)
            .with_for_update()
        )

    def new(self, asset_id: int) -> UnderstandingClaim:
        row = UnderstandingClaim(asset_id=asset_id)
        self.db.add(row)
        return row

    def on_claimed(self, claim: UnderstandingClaim, agent_name: str) -> None:
        # 同 breakdown：publish 的 flush 也可能先撞唯一约束，捕获范围要覆盖它。
        try:
            events.publish(
                "understanding_claim",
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

    def on_renewed(self, claim: UnderstandingClaim, agent_name: str) -> None:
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


def claim_understanding(
    db: Session,
    asset_id: int,
    *,
    agent_name: str,
    settings_map: dict | None = None,
    now: datetime | None = None,
) -> tuple[UnderstandingClaim, bool]:
    """认领一条待外部理解的素材。

    只允许认领**已经判定为外派**的素材（步骤处于 ``external``）。在 ``internal``
    模式下绕过来认领，会让同一条素材同时被平台和 agent 加工，两边都写结果。
    """
    current = now or now_utc()
    asset = db.get(MediaAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        raise ClaimConflict(f"素材不存在: {asset_id}")

    step = _external_step(db, asset_id)
    if step is None:
        raise ClaimConflict(
            f"素材 {asset_id} 当前不在「等待外部理解」状态（可能已由平台完成或被关闭）"
        )

    s = settings_map if settings_map is not None else get_understand_settings(db)
    outcome = claim_lease.claim(
        _UnderstandStore(db),
        asset_id,
        agent_name=agent_name,
        # 30 分钟默认覆盖实测最长理解（含 313 秒压片），见 understand_settings 注释。
        lease_minutes=int(s.get("claim_lease_min") or 30),
        max_attempts=int(s.get("max_attempts") or 3),
        now=current,
    )
    return outcome.claim, True


def verify_lease(
    db: Session, asset_id: int, lease_token: str, *, now: datetime | None = None
) -> UnderstandingClaim:
    return claim_lease.verify(_UnderstandStore(db), asset_id, lease_token, now=now)


def _optional_confidence(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return max(0.0, min(1.0, num))


def report_understanding(
    db: Session,
    asset_id: int,
    lease_token: str,
    payload: object,
    *,
    agent_name: str = "",
    reported_category: str = "",
    confidence: float | None = None,
    usage: dict | None = None,
    model: str = "",
    now: datetime | None = None,
    rejected: list[str] | None = None,
) -> VideoUnderstanding:
    """外部回传理解结果：校验租约 → 归一化 → 落库 → 放行下游。

    ``produced_by`` 记「谁产出的」，``contract_version`` 记「按哪版契约产出的」。
    同一条素材可能先后走过内部/外部两条路径，不记就解释不了「这次的结论为什么和上次
    不一样」。``produced_by`` 为空表示「本次改造之前的报告，由平台内部产出」。

    ``rejected`` 由调用方提供时，逐条收集被丢弃的条目：外部只有这一份反馈可以自纠，
    只回一句「格式不对」等于让它盲改。

    外部回传同样补齐类别、证据等级、置信度、用量、模型等字段（MOD8）：
    缺少置信度时存 ``None``（未知），不伪造 0。
    """
    claim = verify_lease(db, asset_id, lease_token, now=now)
    # 归一化在契约层：内部链路与外部回传必须走同一套校验，否则同一份非法输入会出现
    # 「内部被拒、外部入库」这种无从解释的分歧。
    normalized = normalize_result(payload, rejected=rejected)

    row = db.scalar(select(VideoUnderstanding).where(VideoUnderstanding.asset_id == asset_id))
    if row is None:
        row = VideoUnderstanding(asset_id=asset_id)
        db.add(row)
    row.summary = normalized["summary"]
    row.dimensions = normalized["dimensions"]
    row.timeline = normalized["timeline"]

    asset = db.get(MediaAsset, asset_id)
    content = db.get(ContentItem, asset.content_id) if asset is not None else None
    category = (reported_category or "").strip()
    if not category:
        category = (content.auto_category if content is not None else "") or row.category or "other"
    category = category[:32] or "other"
    row.category = category
    row.evidence_class = evidence_class_of(category)

    raw_confidence: object = confidence
    if raw_confidence is None and isinstance(payload, dict):
        raw_confidence = payload.get("confidence")
    conf = _optional_confidence(raw_confidence)
    row.understanding_confidence = conf
    if conf is None:
        row.low_confidence = False
    else:
        try:
            threshold = float(get_process_settings(db).get("low_confidence_threshold", 0.6))
        except (TypeError, ValueError):
            threshold = 0.6
        row.low_confidence = bool(conf < threshold)
    row.usage = dict(usage) if isinstance(usage, dict) else {}
    row.status = "done"
    row.error = ""
    producer = agent_name or claim.agent_name or "external"
    row.produced_by = producer[:64]
    row.contract_version = UNDERSTAND_CONTRACT_VERSION
    row.model = (model or producer)[:200]

    # 未知字段保留在 routing.external.extra 扩展位，便于后续字段演进不丢数据。
    external_meta: dict = {
        "reported_category": category,
        "confidence": conf,
        "usage": row.usage,
    }
    if isinstance(payload, dict):
        known = {"summary", "dimensions", "timeline", "confidence", "category"}
        extra = {key: value for key, value in payload.items() if key not in known}
        if extra:
            external_meta["extra"] = extra
    routing = dict(row.routing or {}) if isinstance(row.routing, dict) else {}
    routing["external"] = external_meta
    row.routing = routing

    # 步骤推进：让阻塞在「等理解」上的下游（拆解）继续。
    step = _external_step(db, asset_id)
    if step is not None:
        step.status = StepState.DONE.value
        step.error = ""
        step.skip_reason = ""
        step.finished_at = now or now_utc()
        from app.services.workflow_engine import _refresh_run_status, _settle

        run = db.get(PipelineRun, step.run_id)
        if run is not None:
            _settle(db, run)
            _refresh_run_status(db, run)

    if asset is not None:
        asset.understand_status = "done"
        asset.process_tier = "advanced"

    claim_lease.clear(claim)
    events.publish(
        "understanding_done",
        {"asset_id": asset_id, "produced_by": row.produced_by},
        db=db,
    )
    db.commit()
    db.refresh(row)
    return row


def release_claim(
    db: Session, asset_id: int, lease_token: str, *, reason: str = "", now: datetime | None = None
) -> None:
    """主动放弃：清空租约但**不**改步骤状态（它仍是 external，等下一个 agent）。"""
    claim = verify_lease(db, asset_id, lease_token, now=now)
    claim_lease.clear(claim, now=now)
    db.commit()


def complete_claim(db: Session, asset_id: int) -> None:
    claim = get_claim(db, asset_id)
    if claim is not None:
        claim_lease.clear(claim)


def expired_claims(db: Session, *, now: datetime | None = None) -> list[UnderstandingClaim]:
    current = now or now_utc()
    return list(
        db.scalars(
            select(UnderstandingClaim).where(
                UnderstandingClaim.lease_token != "",
                UnderstandingClaim.lease_until <= current,
            )
        ).all()
    )


def _reclaimable_claims(
    db: Session, *, now: datetime, max_attempts: int
) -> list[UnderstandingClaim]:
    """需要回收的认领：过期租约，以及「已释放但次数已用尽」的认领。

    第二种是原来的盲区：``release_claim`` 清空 token 但保留 attempts，次数刚好
    用尽时既不再出现在 ``expired_claims``（token 为空），又被 ``list_pending``
    按 attempts 上限隐藏，于是步骤永远停在 external、素材永远等外部。
    """
    return list(
        db.scalars(
            select(UnderstandingClaim).where(
                or_(
                    and_(
                        UnderstandingClaim.lease_token != "",
                        UnderstandingClaim.lease_until <= now,
                    ),
                    and_(
                        UnderstandingClaim.lease_token == "",
                        UnderstandingClaim.attempts >= max_attempts,
                    ),
                )
            )
        ).all()
    )


def reconcile_claims(db: Session, *, now: datetime | None = None) -> dict[str, int]:
    """回收过期租约：还回队列，或用尽次数后落成可见 error。

    与拆解的差别：理解**没有** internal 兜底默认值（见 understand_settings 注释——
    兜底要再压一次视频，默认兜底等于悄悄烧算力）。所以这里只在用户显式打开
    ``internal_fallback`` 时回退，否则把步骤标成 error 让人看得见。
    """
    current = now or now_utc()
    settings = get_understand_settings(db)
    max_attempts = int(settings.get("max_attempts") or 3)
    out = {"released": 0, "exhausted": 0, "fallback": 0}

    for claim in _reclaimable_claims(
        db, now=current, max_attempts=max_attempts
    ):
        attempts = claim.attempts or 0
        agent = claim.agent_name or "unknown"
        had_live_token = bool(claim.lease_token)
        claim_lease.clear(claim, now=current)

        step = _external_step(db, claim.asset_id)
        if step is None:
            db.commit()
            continue  # 步骤已被别人推进（迟到的过期行），不动结果

        if attempts < max_attempts:
            # 只有仍在有效期内的认领过期才需要「还回待认领」计数；已释放的认领
            # 本身就在待认领状态，不重复计数。
            if had_live_token:
                out["released"] += 1
            db.commit()
            continue

        reason = f"外部 agent「{agent}」认领 {attempts} 次均未回传视频理解"
        if settings.get("internal_fallback"):
            from app.services.understand_dispatch import mark_step_internal
            from app.services.workflow_engine import _queue_ready_steps

            mark_step_internal(db, step, reason=reason)
            # 只改状态不落 job 的话，步骤会停在 ready 直到下一次有人跑 _settle——而
            # 那一刻可能永远不会来（没有新的入队请求）。兜底的意义是「接得住」，所以
            # 这里直接把 job 建出来交给正常队列。
            run = db.get(PipelineRun, step.run_id)
            if run is not None:
                _queue_ready_steps(db, run)
            out["fallback"] += 1
            db.commit()
            continue

        # 用 error 而不是 skipped：这条不是「平台选择不做」，是「说好要做的人没做」，
        # 用户需要看到并处理。skipped 会被 run 当成正常完成，把问题藏起来。
        # 通过统一收尾入口同步步骤/运行/素材状态（外部路径没有 job，素材列只能
        # 由这里显式投影，否则素材会停在「等待外部」/空状态）。
        from app.services.workflow_engine import close_parked_external_step

        close_parked_external_step(
            db, claim.asset_id, "understand_video", error=reason
        )
        understanding = db.scalar(
            select(VideoUnderstanding).where(VideoUnderstanding.asset_id == claim.asset_id)
        )
        if understanding is None:
            understanding = VideoUnderstanding(asset_id=claim.asset_id)
            db.add(understanding)
        understanding.status = "error"
        understanding.error = reason[:512]
        out["exhausted"] += 1
        db.commit()

    return out
