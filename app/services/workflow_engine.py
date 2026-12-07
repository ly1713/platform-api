"""Dependency-aware content-processing workflow.

``job_queue`` remains the technical execution plane.  This module owns the
business workflow: which steps exist, whether prerequisites succeeded, and
which queue job is currently advancing a step.

The implementation is deliberately conservative:

- a request expands to all transitive prerequisites;
- a step is enqueued only after every prerequisite is ``done``;
- failures never release downstream steps;
- a force rerun resets only the requested step and its downstream steps, and
  still waits for prerequisites;
- concurrent requests reuse the active run and the queue's dedup behaviour.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.core import queue
from app.core.events import publish
from app.domain.workflow import (
    STEPS,
    RunState,
    StepState,
    downstream_of,
    prerequisite_names,
    require_step,
    step_closure,
)
from app.models import (
    AnalysisResult,
    JobQueue,
    MediaAsset,
    PipelineRun,
    PipelineStep,
    Transcript,
    VideoUnderstanding,
    ViralBreakdown,
)

logger = logging.getLogger("platform.workflow")

PROCESS_PRIORITY = 120

# 「这一步改由平台跑」的标记，写在 ``pipeline_step.error`` 前缀上。
# 用它而不是新增一个状态值：这是一个**临时豁免**（下一次 settle 后 error 会被正常
# 覆盖掉），而状态值是永久枚举，为一个瞬态加一个状态会让状态机多出一个谁都不认识
# 的格子。常量同时被 ``understand_dispatch.mark_step_internal`` 与
# ``understanding_claim.reconcile_claims`` 使用。
FALLBACK_ERROR_PREFIX = "fallback:"
_ACTIVE_RUN_STATES = (RunState.WAITING.value, RunState.QUEUED.value, RunState.RUNNING.value)
_ACTIVE_STEP_STATES = (
    StepState.WAITING_PREREQUISITE.value,
    StepState.READY.value,
    StepState.QUEUED.value,
    StepState.RUNNING.value,
    # 外派中的步骤仍然占着这条素材的「在途预算」：不占的话热榜门控会为同一条素材
    # 反复新建 run，而每秒都在等同一个 agent。
    StepState.EXTERNAL.value,
)


class WorkflowInputError(ValueError):
    """The requested workflow cannot be registered for this asset."""


@dataclass(frozen=True)
class WorkflowRegistration:
    run: PipelineRun
    created_steps: tuple[str, ...]
    queued_jobs: tuple[int, ...]
    # 本次请求被平台明确跳过的步骤（含原因码）。用它代替「看 created_steps 猜」：
    # 调用方需要知道「登记了但没跑」，否则会把跳过当成还没轮到。
    skipped_steps: tuple[str, ...] = ()


def active_run(db: Session, asset_id: int, *, kind: str = "content_processing") -> PipelineRun | None:
    return db.scalar(
        select(PipelineRun)
        .where(
            PipelineRun.asset_id == asset_id,
            PipelineRun.kind == kind,
            PipelineRun.status.in_(_ACTIVE_RUN_STATES),
        )
        .order_by(PipelineRun.id.desc())
        .limit(1)
    )


def get_or_create_run(db: Session, asset_id: int, *, kind: str = "content_processing") -> PipelineRun:
    if db.get(MediaAsset, asset_id) is None:
        raise WorkflowInputError(f"素材不存在: {asset_id}")
    run = active_run(db, asset_id, kind=kind)
    if run is not None:
        return run
    run = PipelineRun(asset_id=asset_id, kind=kind, status=RunState.WAITING.value)
    db.add(run)
    db.flush()
    return run


def latest_run(db: Session, asset_id: int, *, kind: str = "content_processing") -> PipelineRun | None:
    return db.scalar(
        select(PipelineRun)
        .where(PipelineRun.asset_id == asset_id, PipelineRun.kind == kind)
        .order_by(PipelineRun.id.desc())
        .limit(1)
    )


def _step_payload(step: str, asset_id: int, options: dict | None) -> dict:
    """Build the queue payload for a step from request-level options."""
    given = options or {}
    payload: dict = {"asset_id": asset_id}
    if step == "transcribe":
        if isinstance(given.get("transcribe_options"), dict):
            payload["options"] = dict(given["transcribe_options"])
    elif step == "understand_video":
        if given.get("force_category"):
            payload["force_category"] = str(given["force_category"])
        if given.get("use_cover") is not None:
            payload["use_cover"] = bool(given["use_cover"])
    elif step == "breakdown":
        payload["force"] = bool(given.get("force", False))
        # 兜底标记必须随步骤落库：它决定 worker 是「跑平台模型」还是「等外部
        # agent」。丢了它，兜底会静默退化成再登记一次待处理——用户以为平台补
        # 做了，实际什么都没发生。
        if given.get("fallback"):
            payload["fallback"] = True
            payload["fallback_reason"] = str(given.get("fallback_reason") or "")
    return payload


def _merge_step_options(row: PipelineStep, step: str, options: dict | None) -> None:
    """Refresh only explicitly supplied target options, not inherited defaults."""
    given = options or {}
    updates: dict = {}
    if step == "transcribe" and isinstance(given.get("transcribe_options"), dict):
        updates["options"] = dict(given["transcribe_options"])
    elif step == "understand_video":
        if given.get("force_category"):
            updates["force_category"] = str(given["force_category"])
        if given.get("use_cover") is not None:
            updates["use_cover"] = bool(given["use_cover"])
    elif step == "breakdown":
        if "force" in given:
            updates["force"] = bool(given.get("force"))
        if given.get("fallback"):
            updates["fallback"] = True
            updates["fallback_reason"] = str(given.get("fallback_reason") or "")
    if updates:
        row.payload = {**(row.payload or {}), **updates}


def _result_exists(db: Session, asset: MediaAsset, step: str) -> bool:
    if step == "transcribe":
        return bool(db.scalar(select(Transcript.id).where(Transcript.asset_id == asset.id)))
    if step == "analyze":
        return bool(db.scalar(select(AnalysisResult.id).where(AnalysisResult.asset_id == asset.id)))
    if step == "understand_video":
        row = db.scalar(
            select(VideoUnderstanding).where(VideoUnderstanding.asset_id == asset.id)
        )
        return bool(row is not None and row.status == "done")
    if step == "breakdown":
        row = db.scalar(select(ViralBreakdown).where(ViralBreakdown.asset_id == asset.id))
        return bool(row is not None and row.status == "done")
    return False


def _is_request_satisfied(db: Session, run: PipelineRun, requested: set[str]) -> bool:
    """True when every requested target already succeeded and needs no rerun."""
    rows = {
        row.step: row
        for row in db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    }
    return bool(requested) and all(
        rows.get(step) is not None
        and rows[step].status == StepState.DONE.value
        and rows[step].job_id is not None
        for step in requested
    )


def _import_existing_results(
    db: Session,
    run: PipelineRun,
    asset: MediaAsset,
) -> None:
    """Seed a new run from results produced before workflows existed.

    Only waiting steps are touched.  A queued/running step is never marked done
    from a stale asset flag.
    """
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    for row in rows:
        if row.status not in (
            StepState.WAITING_PREREQUISITE.value,
            StepState.READY.value,
        ) or row.job_id is not None:
            continue
        if _result_exists(db, asset, row.step):
            row.status = StepState.DONE.value
            row.finished_at = datetime.utcnow()
    db.flush()


def _refresh_waiting_states(db: Session, run: PipelineRun) -> None:
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    by_name = {row.step: row for row in rows}
    for row in rows:
        # 这几个状态是「已经定了的」，重算会把它们冲回去：``skipped`` 会变回 ready
        # 然后被重新入队（跳过等于没跳），``external`` 会变回 ready 然后被判定成
        # 「该跑」——两个都会在每次刷新时复现一次已经做过的决定。
        if row.status in (
            StepState.QUEUED.value,
            StepState.RUNNING.value,
            StepState.DONE.value,
            StepState.SKIPPED.value,
            StepState.EXTERNAL.value,
            StepState.ERROR.value,
        ):
            continue
        dependencies = row.depends_on or list(prerequisite_names(row.step))
        # 前置被平台跳过 → 这一步也不该等，更不该跑。留着 waiting_prerequisite 会让
        # 前台一直显示「等待前置」，而那个前置永远不会完成——这正是用户看到的「卡住」。
        # 让它跑更糟：拆解靠理解结论写报告，没有结论的拆解必然失败，等于把一次「没配置」
        # 变成一条新的运行故障（正是本次要消灭的东西）。
        skipped_dep = next(
            (
                dep
                for dep in dependencies
                if by_name.get(dep) is not None
                and by_name[dep].status == StepState.SKIPPED.value
            ),
            None,
        )
        if skipped_dep is not None:
            _mark_skipped(row, f"blocked_by:{skipped_dep}")
            continue
        ready = all(
            by_name.get(dep) is not None and by_name[dep].status == StepState.DONE.value
            for dep in dependencies
        )
        row.status = StepState.READY.value if ready else StepState.WAITING_PREREQUISITE.value
    db.flush()


def _refresh_run_status(db: Session, run: PipelineRun) -> None:
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    states = {row.status for row in rows}
    if not rows:
        run.status = RunState.WAITING.value
    elif StepState.ERROR.value in states:
        run.status = RunState.ERROR.value
    elif states <= {StepState.DONE.value, StepState.SKIPPED.value}:
        run.status = RunState.DONE.value
        run.finished_at = run.finished_at or datetime.utcnow()
    elif StepState.RUNNING.value in states:
        run.status = RunState.RUNNING.value
    elif StepState.EXTERNAL.value in states:
        # 等 agent 认领也要让 run 显示成「进行中」：显示成 waiting 会让用户以为整条
        # 流程还没开始，进而反复点重试。它既没排队也没在跑，只能是 running。
        run.status = RunState.RUNNING.value
    elif StepState.QUEUED.value in states or StepState.READY.value in states:
        run.status = RunState.QUEUED.value
    else:
        run.status = RunState.WAITING.value
    if run.status != RunState.ERROR.value:
        run.error = ""
    db.flush()


def _mark_skipped(row: PipelineStep, reason: str) -> None:
    """平台不做这一步，且不把它记成故障。

    ``_settle`` 多轮里也可能走到这里（第一轮入队、第二轮才发现该跳），此时调用方
    早已返回、不会再同步素材状态。素材列必须在这里一起收，否则会出现
    「步骤已跳过、素材还写着上一次的错误」——NAS 实测素材 4027：步骤
    ``skipped/left_empty``（07:31:40.972），素材 ``understand_status=error``
    （07:31:40.876），两者相差 96 毫秒。
    """
    row.status = StepState.SKIPPED.value
    row.skip_reason = reason[:64]
    row.error = ""
    row.job_id = None
    row.finished_at = datetime.utcnow()
    _project_skipped_to_asset(row, reason)


# 步骤名 → 素材上的状态列。跳过是有领域含义的「不做」，不是「没发生」。
_SKIPPED_ASSET_COLUMN: dict[str, str] = {
    "understand_video": "understand_status",
}


def _project_skipped_to_asset(row: PipelineStep, reason: str) -> None:
    """把「已跳过」同步到素材状态列；未登记状态列的步骤直接不管。

    写 ``skipped`` 而不是留空：留空在界面上读作「还没开始」，用户看不出是自己
    关的还是缺配置。这一句和 ``api/assets.py``、``process_gate.py`` 两处同源，
    三处说的必须是同一件事。
    """
    column = _SKIPPED_ASSET_COLUMN.get(row.step)
    if column is None:
        return
    session = object_session(row)
    if session is None:
        return
    run = session.get(PipelineRun, row.run_id)
    if run is None or run.asset_id is None:
        return
    asset = session.get(MediaAsset, run.asset_id)
    if asset is None:
        return
    setattr(asset, column, "skipped")
    asset.updated_at = datetime.utcnow()


def _apply_understand_gate(db: Session, run: PipelineRun, row: PipelineStep) -> bool:
    """``understand_video`` 入队前的唯一判定点。返回 True 表示这行走完了（跳过/外派）。

    兜底豁免：``row.error`` 以 ``FALLBACK_ERROR_PREFIX`` 开头表示「外部没交作业，用户
    打开了兜底，这一步要改由平台跑」。没有这个豁免，兜底会把步骤判回 external——刚把
    它从「等外部」救回来的动作立刻又被推回去，兜底等于不存在。
    """
    from app.services.understand_dispatch import EXTERNAL, SKIP, decide

    if (row.error or "").startswith(FALLBACK_ERROR_PREFIX):
        return False

    decision = decide(db, run.asset_id)
    if decision.kind == SKIP:
        _mark_skipped(row, decision.reason)
        return True
    if decision.kind == EXTERNAL:
        # 外派不建 job：``queue.claim`` 会把 AI 类 job 整体挡在 AI 时间窗之外，建了也
        # 只会在队列里白等到窗口打开才开始「等 agent」。让步骤自己说「等外部认领」。
        row.status = StepState.EXTERNAL.value
        row.skip_reason = ""
        row.error = ""
        row.job_id = None
        return True
    return False


# 每个步骤直接依赖的模型槽位。``transcribe`` 走本地 faster-whisper，不需要模型分配。
_STEP_MODEL_SLOT: dict[str, str] = {
    "analyze": "text_analysis",
    "breakdown": "text_analysis",
    # ``understand_video`` 有自己更细的闸门（见 ``_apply_understand_gate``），
    # 它要区分「没配」「配了不可用」「外派」三种情况，这里不重复判定。
}


def _apply_model_slot_gate(db: Session, row: PipelineStep) -> bool:
    """``analyze`` / ``breakdown`` 入队前的模型槽位闸门。返回 True 表示这行走完了。

    这两个步骤过去是硬依赖：槽位没模型时照旧入队，于是 worker 里抛
    ``ModelConfigError``，被记成一条**失败任务**并触发重试与告警。但「我没配文字
    分析模型」是用户的选择，不是运行故障——它应该表现为「已跳过」，和视频理解
    留空时的行为一致。

    只在这两种情况下跳过：
    - 槽位被用户**显式留空**（``left_empty``）：他明确说了不做；
    - 槽位根本没有分配：那也一样是「没打算做」。

    配了模型但那个模型停用/能力不够**不在这里兜**：那是真坏了，必须变成可见的
    失败，让人去修，不能用一个绿色的「已跳过」把它盖住。
    """
    slot = _STEP_MODEL_SLOT.get(row.step)
    if slot is None:
        return False
    from app.services.model_access_service import assignment_configured, is_left_empty

    if assignment_configured(db, slot):
        return False
    reason = "left_empty" if is_left_empty(db, slot) else "no_assignment"
    _mark_skipped(row, f"slot:{slot}:{reason}")
    return True


def _queue_ready_steps(db: Session, run: PipelineRun) -> list[PipelineStep]:
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    queued: list[PipelineStep] = []
    changed = False
    for row in rows:
        if row.status != StepState.READY.value:
            continue
        if row.step == "understand_video" and _apply_understand_gate(db, run, row):
            changed = True
            continue
        if _apply_model_slot_gate(db, row):
            changed = True
            continue
        spec = require_step(row.step)
        job = queue.enqueue(
            db,
            spec.job_type,
            dict(row.payload or {"asset_id": run.asset_id}),
            priority=PROCESS_PRIORITY,
            commit=False,
        )
        row.job_id = job.id
        row.status = StepState.QUEUED.value
        row.error = ""
        row.skip_reason = ""
        queued.append(row)
    if queued or changed:
        db.flush()
    return queued


def _settle(db: Session, run: PipelineRun) -> list[PipelineStep]:
    """反复「算前置 → 入队」直到步骤状态不再变化，返回本次入队的步骤。

    为什么要循环：闸门会在入队阶段把理解改成 ``skipped``／``external``，而前置状态是在
    那**之前**算的。只跑一轮的结果是——理解跳过了，拆解却还写着「等待视频理解」，
    一直等一个永远不会完成的前置。跑第二轮就传播开了。

    终止条件是**状态签名的变化**，不是「这轮有没有入队」：跳过/外派不产生 job，却也
    改变了签名，必须再算一轮才能把影响传下去。

    上界取步骤数 + 1：每轮要么让某个步骤定下来，要么达到稳定，DAG 深度不超过步骤总数，
    所以一定停得下来。
    """
    queued: list[PipelineStep] = []
    previous: tuple | None = None
    for _ in range(len(STEPS) + 1):
        _refresh_waiting_states(db, run)
        batch = _queue_ready_steps(db, run)
        queued.extend(batch)
        rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
        signature = tuple(sorted((row.step, row.status, row.skip_reason or "") for row in rows))
        if signature == previous:
            break
        previous = signature
    return queued


def _reset_for_force(db: Session, run: PipelineRun, targets: set[str]) -> None:
    affected = set(targets)
    for target in targets:
        affected |= downstream_of(target)
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    for row in rows:
        if row.step not in affected:
            continue
        # Never create a second concurrent job for a step already executing.
        if row.status in (StepState.QUEUED.value, StepState.RUNNING.value):
            continue
        row.status = StepState.WAITING_PREREQUISITE.value
        row.job_id = None
        row.error = ""
        row.started_at = None
        row.finished_at = None


def _reopen_if_skipped(row: PipelineStep) -> None:
    """用户再次明确请求这一步时，把「平台跳过」的决定撤销。

    没有这一条，「配好模型之后再点一次视频理解」会返回旧的 skipped 行：用户刚把缺的
    东西补上，界面却还是那句话，只能删素材重来。只撤销**平台单方面**的跳过；
    ``error``（跑过且失败）不走这里——那要人工点重试，语义不同。
    """
    if row.status != StepState.SKIPPED.value:
        return
    row.status = StepState.WAITING_PREREQUISITE.value
    row.skip_reason = ""
    row.error = ""
    row.finished_at = None


def register_workflow(
    db: Session,
    asset_id: int,
    steps: list[str] | tuple[str, ...] | set[str],
    *,
    options: dict | None = None,
    force: list[str] | tuple[str, ...] | set[str] = (),
    require_downloaded: bool = True,
    commit: bool = False,
) -> WorkflowRegistration:
    """Register requested steps and enqueue only currently-ready work."""
    asset = db.get(MediaAsset, asset_id)
    if asset is None:
        raise WorkflowInputError(f"素材不存在: {asset_id}")
    if require_downloaded and asset.download_status != "done":
        raise WorkflowInputError("素材尚未下载完成，无法开始加工")
    if asset.deleted_at is not None:
        raise WorkflowInputError("素材已删除")

    requested = set(steps)
    expanded = step_closure(requested)
    run = active_run(db, asset_id)
    if run is not None and not force and _is_request_satisfied(db, run, requested):
        # A completed target is a completed request (and a completed model call).
        # Reusing it prevents automatic flows from billing again on every sync.
        return WorkflowRegistration(run, (), ())
    if run is None:
        prior = latest_run(db, asset_id)
        if prior is not None and not force and _is_request_satisfied(db, prior, requested):
            return WorkflowRegistration(prior, (), ())
        run = get_or_create_run(db, asset_id)
    existing = {
        row.step: row
        for row in db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    }
    created: list[str] = []
    for name in expanded:
        if name in existing:
            if name in requested:
                _merge_step_options(existing[name], name, options)
                _reopen_if_skipped(existing[name])
            continue
        spec = STEPS[name]
        row = PipelineStep(
            run_id=run.id,
            step=name,
            status=StepState.WAITING_PREREQUISITE.value,
            depends_on=list(spec.depends_on),
            payload=_step_payload(name, asset_id, options),
        )
        db.add(row)
        existing[name] = row
        created.append(name)
    db.flush()

    # Existing results are reusable for both automatic and manual requests.  A
    # force request resets its target below, so it still performs the rerun.
    _import_existing_results(db, run, asset)
    if force:
        _reset_for_force(db, run, set(force))
    queued = _settle(db, run)
    _refresh_run_status(db, run)
    if queued:
        publish(
            "pipeline_status",
            {"asset_id": asset_id, "run_id": run.id, "status": run.status},
            db=db,
        )
    if commit:
        db.commit()
        db.refresh(run)
    skipped = tuple(
        sorted(row.step for row in existing.values() if row.status == StepState.SKIPPED.value)
    )
    return WorkflowRegistration(
        run, tuple(sorted(created)), tuple(job.id for job in queued), skipped
    )


def start_step(db: Session, job: JobQueue) -> bool:
    """Mark the workflow step owned by ``job`` as running."""
    row = db.scalar(select(PipelineStep).where(PipelineStep.job_id == job.id))
    if row is None:
        return False
    row.status = StepState.RUNNING.value
    row.started_at = datetime.utcnow()
    row.attempts = int(row.attempts or 0) + 1
    run = db.get(PipelineRun, row.run_id)
    if run is not None:
        _refresh_run_status(db, run)
    db.flush()
    return True


def complete_step(
    db: Session,
    *,
    job: JobQueue,
    failed: bool = False,
    error: str = "",
) -> bool:
    """Close the step owned by a terminal job and release downstream steps."""
    row = db.scalar(select(PipelineStep).where(PipelineStep.job_id == job.id))
    if row is None:
        return False
    row.status = StepState.ERROR.value if failed else StepState.DONE.value
    row.error = error[:512] if failed else ""
    row.finished_at = datetime.utcnow()
    run = db.get(PipelineRun, row.run_id)
    if run is not None:
        if failed:
            _refresh_run_status(db, run)
            if run.status == RunState.ERROR.value:
                run.error = error[:512]
        else:
            _settle(db, run)
            _refresh_run_status(db, run)
        publish(
            "pipeline_status",
            {"asset_id": run.asset_id, "run_id": run.id, "status": run.status},
            db=db,
        )
    db.flush()
    return True


def retry_step(db: Session, job: JobQueue) -> bool:
    """After a manual queue retry, return the owning step to queued."""
    row = db.scalar(select(PipelineStep).where(PipelineStep.job_id == job.id))
    if row is None:
        return False
    row.status = StepState.QUEUED.value
    row.error = ""
    row.finished_at = None
    run = db.get(PipelineRun, row.run_id)
    if run is not None:
        _refresh_run_status(db, run)
    db.flush()
    return True


def breakdown_prerequisites_done(db: Session, asset_id: int) -> bool:
    return step_prerequisites_done(db, asset_id, "breakdown")


def step_prerequisites_done(db: Session, asset_id: int, step: str) -> bool:
    """Whether a step's persisted prerequisites are all done."""
    run = active_run(db, asset_id)
    if run is None:
        return False
    rows = {
        row.step: row
        for row in db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    }
    return all(
        rows.get(name) is not None and rows[name].status == StepState.DONE.value
        for name in prerequisite_names(step)
    )


def ensure_breakdown_prerequisites(db: Session, asset_id: int, *, force: bool = False) -> PipelineRun:
    """Make a direct service call obey the same dependency graph as the API."""
    return register_workflow(
        db,
        asset_id,
        ["breakdown"],
        options={"force": force},
        force=["breakdown"] if force else (),
    ).run


def public_status(db: Session, asset_id: int) -> dict | None:
    run = db.scalar(
        select(PipelineRun)
        .where(PipelineRun.asset_id == asset_id)
        .order_by(PipelineRun.id.desc())
        .limit(1)
    )
    if run is None:
        return None
    order = {"transcribe": 0, "analyze": 1, "understand_video": 2, "breakdown": 3}
    rows = sorted(
        db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all(),
        key=lambda row: (order.get(row.step, 99), row.id or 0),
    )
    by_name = {row.step: row for row in rows}
    steps = []
    for row in rows:
        blocked_by = [
            name
            for name in (row.depends_on or [])
            if by_name.get(name) is None or by_name[name].status != StepState.DONE.value
        ]
        steps.append(
            {
                "step": row.step,
                "status": row.status,
                # 跳过原因码（前端翻译成"为什么没做"），非 skipped 时为空串。
                "skip_reason": row.skip_reason or "",
                "depends_on": row.depends_on or [],
                "blocked_by": blocked_by,
                "job_id": row.job_id,
                "attempts": row.attempts,
                "error": row.error or "",
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            }
        )
    return {
        "run_id": run.id,
        "asset_id": run.asset_id,
        "kind": run.kind,
        "status": run.status,
        "error": run.error or "",
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "steps": steps,
    }


def active_understand_reservations(db: Session) -> set[int]:
    """Assets whose advanced step is already reserved by the workflow."""
    rows = db.execute(
        select(PipelineRun.asset_id)
        .join(PipelineStep, PipelineStep.run_id == PipelineRun.id)
        .where(
            PipelineRun.status.in_(_ACTIVE_RUN_STATES),
            PipelineStep.step == "understand_video",
            PipelineStep.status.in_(_ACTIVE_STEP_STATES),
        )
    ).all()
    return {int(asset_id) for (asset_id,) in rows}
