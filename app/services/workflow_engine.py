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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from app.core import queue
from app.core.events import publish
from app.domain.transcription import (
    NO_SPEECH_STATUS,
    SKIP_REASON_NO_SPEECH,
    is_transcribe_content_skip,
)
from app.domain.workflow import (
    ACTIVE_RUN_STATES,
    SKIP_REASON_NOT_VIDEO,
    STEPS,
    VIDEO_ONLY_STEPS,
    RunState,
    StepState,
    downstream_of,
    prerequisite_names,
    require_step,
    step_closure,
)
from app.models import (
    AnalysisResult,
    ContentItem,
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
_ACTIVE_RUN_STATES = ACTIVE_RUN_STATES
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
    # 并发登记（两个标签页 / 同步与手动点击同时到达）都查到「没有活动 run」时，
    # 数据库层的 ``uq_pipeline_run_active_asset_kind`` 会拦住第二条插入。这里用
    # savepoint 把冲突收在本函数内：回滚到保存点，再读一次对方已提交的活动 run。
    # 没有这一步，冲突会以 500 抛给用户，或者（更早）直接插入两条并行加工链。
    savepoint = db.begin_nested()
    try:
        run = PipelineRun(asset_id=asset_id, kind=kind, status=RunState.WAITING.value)
        db.add(run)
        db.flush()
        savepoint.commit()
        return run
    except IntegrityError:
        savepoint.rollback()
        run = active_run(db, asset_id, kind=kind)
        if run is None:
            raise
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
        # 兜底标记必须随步骤 payload 持久化：入队时会清空 row.error，仅靠
        # error 前缀会让兜底 job 在 runner 里丢失身份、再次被推回 external。
        if given.get("fallback"):
            payload["fallback"] = True
            payload["fallback_reason"] = str(given.get("fallback_reason") or "")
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
        if given.get("fallback"):
            updates["fallback"] = True
            updates["fallback_reason"] = str(given.get("fallback_reason") or "")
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
    from a stale asset flag.  A previously detected ``no_speech`` asset imports
    its transcribe step as skipped (content fact), never as done, so downstream
    steps cannot be released by an empty transcript.
    """
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    for row in rows:
        if row.status not in (
            StepState.WAITING_PREREQUISITE.value,
            StepState.READY.value,
        ) or row.job_id is not None:
            continue
        if row.step == "transcribe" and asset.transcribe_status == NO_SPEECH_STATUS:
            row.status = StepState.SKIPPED.value
            row.skip_reason = SKIP_REASON_NO_SPEECH
            row.error = ""
            row.finished_at = datetime.utcnow()
            _project_skipped_to_asset(row, SKIP_REASON_NO_SPEECH)
            continue
        if _result_exists(db, asset, row.step):
            row.status = StepState.DONE.value
            row.skip_reason = ""
            row.finished_at = datetime.utcnow()
            # 已有结果就是素材事实：历史上非视频文章被误标成 skipped /
            # 或者素材状态列落后于结果行时，借登记已有结果顺手收正，避免
            # 卡片仍显示「已跳过」而打开正文却是完整的。
            column = {
                "transcribe": "transcribe_status",
                "analyze": "analyze_status",
                "understand_video": "understand_status",
            }.get(row.step)
            if column is not None and getattr(asset, column) != "done":
                setattr(asset, column, "done")
                asset.updated_at = datetime.utcnow()
            if row.step == "transcribe":
                _heal_non_video_existing_content(db, asset)
    db.flush()


def _asset_content_type(db: Session, asset_id: int | None) -> str:
    """素材对应内容的类型；缺失数据按历史默认 ``video`` 处理。"""
    if asset_id is None:
        return "video"
    asset = db.get(MediaAsset, asset_id)
    if asset is None:
        return "video"
    content = db.get(ContentItem, asset.content_id)
    if content is None:
        return "video"
    value = (content.content_type or "video").strip().lower()
    return value or "video"


def _heal_non_video_existing_content(db: Session, asset: MediaAsset) -> None:
    """非视频正文素材的 download/transcribe 状态列若落后于 Transcript，先收正。

    文章导入时正文保存在 ``Transcript``，且两个状态列应为 ``done``。历史版本
    的强制重跑/下载按钮会把它们误写成 ``skipped``，导致工作流在入口以「素材
    尚未下载完成」拒绝速览。只要内容不是视频且正文非空，就等价于内容已就绪。
    """
    if asset.deleted_at is not None:
        return
    if _asset_content_type(db, asset.id) == "video":
        return
    transcript = db.scalar(
        select(Transcript).where(Transcript.asset_id == asset.id).limit(1)
    )
    if transcript is None or not (transcript.full_text or "").strip():
        return
    changed = False
    if asset.transcribe_status != "done":
        asset.transcribe_status = "done"
        changed = True
    if asset.download_status in ("skipped", "pending", ""):
        asset.download_status = "done"
        changed = True
    if changed:
        asset.error = ""
        asset.updated_at = datetime.utcnow()
        db.flush()


def _refresh_waiting_states(db: Session, run: PipelineRun) -> None:
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    by_name = {row.step: row for row in rows}
    content_type = _asset_content_type(db, run.asset_id)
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
        if row.step in VIDEO_ONLY_STEPS and content_type != "video":
            _mark_skipped(row, SKIP_REASON_NOT_VIDEO)
            continue
        dependencies = row.depends_on or list(prerequisite_names(row.step))
        allow_skipped = set(require_step(row.step).allow_skipped_dependencies)
        # 前置被平台跳过 → 这一步也不该等，更不该跑。留着 waiting_prerequisite 会让
        # 前台一直显示「等待前置」，而那个前置永远不会完成——这正是用户看到的「卡住」。
        # 让它跑更糟：拆解靠理解结论写报告，没有结论的拆解必然失败，等于把一次「没配置」
        # 变成一条新的运行故障（正是本次要消灭的东西）。
        #
        # 例外是该前置对本步骤只是「可选材料」（见 StepDefinition.allow_skipped_dependencies）：
        # 视频理解的转录材料在无人声素材上按内容事实 skipped，但视觉理解本身不依赖台词，
        # 放行它继续跑；analyze/breakdown 没有这项声明，仍会被 skipped 前置阻断。
        skipped_dep = next(
            (
                dep
                for dep in dependencies
                if dep not in allow_skipped
                and by_name.get(dep) is not None
                and by_name[dep].status == StepState.SKIPPED.value
            ),
            None,
        )
        if skipped_dep is not None:
            _mark_skipped(row, f"blocked_by:{skipped_dep}")
            continue
        ready = all(
            by_name.get(dep) is not None
            and (
                by_name[dep].status == StepState.DONE.value
                or (dep in allow_skipped and by_name[dep].status == StepState.SKIPPED.value)
            )
            for dep in dependencies
        )
        row.status = StepState.READY.value if ready else StepState.WAITING_PREREQUISITE.value
    db.flush()


def _superseded_by_active_run(db: Session, run: PipelineRun) -> bool:
    if run.asset_id is None:
        return False
    other = db.scalar(
        select(PipelineRun.id)
        .where(
            PipelineRun.asset_id == run.asset_id,
            PipelineRun.kind == run.kind,
            PipelineRun.status.in_(_ACTIVE_RUN_STATES),
            PipelineRun.id != run.id,
        )
        .limit(1)
    )
    return other is not None


def _refresh_run_status(db: Session, run: PipelineRun) -> None:
    # 已取消是终态：被接管的旧 run 再次刷新时不能被算回 queued/done。
    if run.status == RunState.CANCELLED.value:
        return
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
    if run.status in _ACTIVE_RUN_STATES and _superseded_by_active_run(db, run):
        # 同素材已有更新的活动运行（旧运行被手动重试等场景复活）：旧的不能再变回
        # 活动状态，否则既违反 uq_pipeline_run_active_asset_kind，也会出现两条并行
        # 加工链抢同一批步骤。
        run.status = RunState.CANCELLED.value
        run.error = run.error or "已被同一素材的新运行取代"
        run.finished_at = run.finished_at or datetime.utcnow()
    if run.status not in (RunState.ERROR.value, RunState.CANCELLED.value):
        run.error = ""
    db.flush()


def _mark_skipped(row: PipelineStep, reason: str, *, project: bool = True) -> None:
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
    if project:
        _project_skipped_to_asset(row, reason)


# 步骤名 → 素材上的状态列。跳过是有领域含义的「不做」，不是「没发生」。
_SKIPPED_ASSET_COLUMN: dict[str, str] = {
    "transcribe": "transcribe_status",
    "analyze": "analyze_status",
    "understand_video": "understand_status",
}


def _project_skipped_to_asset(row: PipelineStep, reason: str) -> None:
    """把「已跳过」同步到素材状态列；未登记状态列的步骤直接不管。

    写 ``skipped`` 而不是留空：留空在界面上读作「还没开始」，用户看不出是自己
    关的还是缺配置。转录因「无音轨/无人声」跳过是另一回事：素材状态写
    ``no_speech``，让列表/详情一眼看出是内容事实而不是故障或普通配置跳过。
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
    if row.step == "transcribe" and is_transcribe_content_skip(reason):
        asset.transcribe_status = NO_SPEECH_STATUS
        asset.error = ""
    else:
        setattr(asset, column, "skipped")
    asset.updated_at = datetime.utcnow()


def _clear_fallback_marker(row: PipelineStep) -> None:
    """清掉一次性的「改由平台兜底跑」标记（payload 与 error 前缀）。"""
    payload = dict(row.payload or {})
    if payload.pop("fallback", None) is not None or "fallback_reason" in payload:
        payload.pop("fallback_reason", None)
        row.payload = payload
    if (row.error or "").startswith(FALLBACK_ERROR_PREFIX):
        row.error = ""


def _project_error_to_asset(row: PipelineStep, error: str) -> None:
    """把外部耗尽/收尾失败同步到素材列；目前只有视频理解有独立产物状态列。"""
    if row.step != "understand_video":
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
    asset.understand_status = "error"
    asset.updated_at = datetime.utcnow()


def _park_external_step(db: Session, row: PipelineStep) -> None:
    """把步骤停在 ``external``（等外部 agent 认领/回传）。

    外派不建 job：``queue.claim`` 会把 AI 类 job 整体挡在 AI 时间窗之外，建了也只会
    在队列里白等到窗口打开才开始「等 agent」。同时把 ``job_id`` 摘掉——残留 job 收尾
    时会凭 ``job_id`` 找步骤，找不到才不会把 external 覆盖成 done。
    """
    row.status = StepState.EXTERNAL.value
    row.skip_reason = ""
    _clear_fallback_marker(row)
    row.job_id = None
    row.finished_at = None
    if row.step == "understand_video":
        run = db.get(PipelineRun, row.run_id)
        if run is not None and run.asset_id is not None:
            asset = db.get(MediaAsset, run.asset_id)
            if asset is not None:
                # 产物状态回到「未产出」：置成 pending 会让前端显示「正在理解」，
                # 而实际在等人来接。
                asset.understand_status = ""
                asset.updated_at = datetime.utcnow()


def _apply_understand_gate(db: Session, run: PipelineRun, row: PipelineStep) -> bool:
    """``understand_video`` 入队前的唯一判定点。返回 True 表示这行走完了（跳过/外派）。

    兜底豁免：``row.error`` 以 ``FALLBACK_ERROR_PREFIX`` 开头表示「外部没交作业，用户
    打开了兜底，这一步要改由平台跑」。没有这个豁免，兜底会把步骤判回 external——刚把
    它从「等外部」救回来的动作立刻又被推回去，兜底等于不存在。
    """
    from app.services.understand_dispatch import EXTERNAL, SKIP, decide

    if (row.payload or {}).get("fallback") or (row.error or "").startswith(FALLBACK_ERROR_PREFIX):
        return False

    decision = decide(db, run.asset_id)
    if decision.kind == SKIP:
        _mark_skipped(row, decision.reason)
        return True
    if decision.kind == EXTERNAL:
        _park_external_step(db, row)
        return True
    return False


def _apply_breakdown_gate(db: Session, run: PipelineRun, row: PipelineStep) -> bool:
    """``breakdown`` 入队前的外部闸门。返回 True 表示这行走完了（已停在 external）。

    - 用户把拆解执行器切到外部：登记一行 pending 报告，步骤停 ``external`` 等 agent
      回传，**不进队列**（不进队列就不会有 job 跑完把步骤标成 done）；
    - 内部执行器或显式兜底（``fallback``）：放行，由平台入队跑模型。
    """
    from app.services import breakdown_dispatch

    payload = row.payload or {}
    if payload.get("fallback") or (row.error or "").startswith(FALLBACK_ERROR_PREFIX):
        return False
    if not breakdown_dispatch.is_external(db):
        return False
    breakdown_dispatch.ensure_pending(db, run.asset_id, force=bool(payload.get("force", False)))
    _park_external_step(db, row)
    return True


def _apply_external_gate(db: Session, run: PipelineRun, row: PipelineStep) -> bool:
    """声明式外部闸门：``StepDefinition.executor == "external"`` 的步骤都从这里过。"""
    if require_step(row.step).executor != "external":
        return False
    if row.step == "understand_video":
        return _apply_understand_gate(db, run, row)
    if row.step == "breakdown":
        return _apply_breakdown_gate(db, run, row)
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


def _apply_empty_transcript_gate(db: Session, run: PipelineRun, row: PipelineStep) -> bool:
    """转录文本为空时跳过 ``analyze``，不建任务、不算失败。返回 True 表示这行走完了。

    纯音乐/无人声素材经 VAD 过滤后 ``full_text`` 为空，转录本身仍算完成（没有
    语音不是转录故障）；但 ``analyze`` 是纯文本摘要，拿不到任何文字硬跑必然抛错、
    重试三次并点亮一条活跃告警。素材没有可分析的文字是内容事实，不是运行故障——
    判成「已跳过」。``understand_video`` 不在此列：它看视频本体，转录只是补充材料，
    空转录时仍应继续（由提示词明确告知模型以画面/声音为依据）。
    """
    if row.step != "analyze":
        return False
    asset_id = run.asset_id
    if asset_id is None:
        return False
    transcript = db.scalar(select(Transcript).where(Transcript.asset_id == asset_id))
    if transcript is not None and (transcript.full_text or "").strip():
        return False
    _mark_skipped(row, "empty_transcript")
    return True


def _queue_ready_steps(db: Session, run: PipelineRun) -> list[PipelineStep]:
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    queued: list[PipelineStep] = []
    changed = False
    content_type = _asset_content_type(db, run.asset_id)
    touched_runs: set[int] = set()
    for row in rows:
        if row.status != StepState.READY.value:
            continue
        if row.step in VIDEO_ONLY_STEPS and content_type != "video":
            _mark_skipped(row, SKIP_REASON_NOT_VIDEO)
            changed = True
            continue
        if _apply_external_gate(db, run, row):
            changed = True
            continue
        if _apply_model_slot_gate(db, row):
            changed = True
            continue
        if _apply_empty_transcript_gate(db, run, row):
            changed = True
            continue
        spec = require_step(row.step)
        # 步骤身份写进 payload：任务收尾/重试时按 ``(run_id, step)`` 精确定位步骤行，
        # 并校验 ``job_id`` 归属。只按 job_id 查在两行共享同一个 job 时会改错行（或
        # 直接抛 MultipleResultsFound），让新步骤永远停在 queued。
        job_payload = dict(row.payload or {"asset_id": run.asset_id})
        job_payload["run_id"] = run.id
        job_payload["step"] = row.step
        job = queue.enqueue(
            db,
            spec.job_type,
            job_payload,
            priority=PROCESS_PRIORITY,
            commit=False,
        )
        # 去重命中时返回的可能是别的运行/旧步骤留下的活任务（同一素材同一步骤只有
        # 一件在途工作）。把所有权收到当前步骤行上：先摘掉其它仍登记着这个 job_id
        # 的步骤行，保证「一个 job 至多被一行占有」。否则两行共享 job_id，任务收尾
        # 时只能关掉其中一行，另一行永远停在 queued（审计里的 shared job_id 故障）。
        previous_owners = db.scalars(
            select(PipelineStep).where(
                PipelineStep.job_id == job.id, PipelineStep.id != row.id
            )
        ).all()
        for old_row in previous_owners:
            old_row.job_id = None
            if old_row.status in (
                StepState.QUEUED.value,
                StepState.READY.value,
                StepState.RUNNING.value,
            ):
                # 旧运行里的这一步被新运行接管：旧运行不会再推进它。旧步骤收尾
                # 不投影素材状态（素材由新运行负责），否则会把素材盖成 skipped。
                _mark_skipped(old_row, "adopted_by_new_run", project=False)
            touched_runs.add(old_row.run_id)
        if previous_owners:
            # 先把旧行的 job_id 落成 NULL，再给新行绑定同一 job，避免唯一索引
            # uq_pipeline_step_job_id 在同一批 flush 中先看到两行同 job。
            db.flush()
        row.job_id = job.id
        row.status = StepState.QUEUED.value
        row.error = ""
        row.skip_reason = ""
        queued.append(row)
    if queued or changed:
        db.flush()
    for old_run_id in touched_runs:
        if old_run_id == run.id:
            continue
        old_run = db.get(PipelineRun, old_run_id)
        if old_run is not None:
            _refresh_run_status(db, old_run)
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


def _reset_for_force(
    db: Session, run: PipelineRun, targets: set[str], *, clear_fallback: bool = True
) -> None:
    affected = set(targets)
    for target in targets:
        affected |= downstream_of(target)
    content_type = _asset_content_type(db, run.asset_id)
    rows = db.scalars(select(PipelineStep).where(PipelineStep.run_id == run.id)).all()
    for row in rows:
        if row.step not in affected:
            continue
        # 非视频素材上的视频专属步骤（转录 / 视频理解 / 拆解）没有可强制重跑的
        # 对象：重置会把文章导入时已完成的 transcribe 步骤打回 waiting，随后
        # 被 ``not_video`` 标成 skipped，连带把素材状态从 done 改成 skipped。
        # 未完成的这类步骤由 ``_settle`` 按 ``not_video`` 收尾，不需要先重置。
        if row.step in VIDEO_ONLY_STEPS and content_type != "video":
            continue
        # Never create a second concurrent job for a step already executing.
        if row.status in (StepState.QUEUED.value, StepState.RUNNING.value):
            continue
        row.status = StepState.WAITING_PREREQUISITE.value
        row.job_id = None
        row.skip_reason = ""
        row.error = ""
        if clear_fallback:
            _clear_fallback_marker(row)
        row.started_at = None
        row.finished_at = None


def _reopen_if_skipped(row: PipelineStep, *, clear_fallback: bool = True) -> None:
    """用户再次明确请求这一步时，把「平台单方面决定不跑」的状态撤销。

    - ``skipped``：之前因缺模型/关闭执行器被平台跳过；用户补齐配置后再点一次，
      应重新经闸门判定，而不是返回旧的 skipped 行；
    - ``external``：之前停在等外部 agent；用户再点一次（通常是把执行器切回了
      内部）也要重新过闸门，否则切回内部后点「开始」毫无反应。

    ``error``（跑过且失败）不走这里——那要人工点重试，语义不同。
    """
    if row.status not in (StepState.SKIPPED.value, StepState.EXTERNAL.value):
        return
    row.status = StepState.WAITING_PREREQUISITE.value
    row.skip_reason = ""
    row.error = ""
    if clear_fallback:
        _clear_fallback_marker(row)
    row.job_id = None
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
    # 先按内容事实收正历史误标的正文素材状态，再做「是否下载完成」的入口校验。
    _heal_non_video_existing_content(db, asset)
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
                _reopen_if_skipped(
                    existing[name],
                    clear_fallback=not bool((options or {}).get("fallback")),
                )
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
        _reset_for_force(
            db,
            run,
            set(force),
            clear_fallback=not bool((options or {}).get("fallback")),
        )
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


def _locate_step(
    db: Session, job: JobQueue, *, require_owner: bool = True
) -> PipelineStep | None:
    """定位任务对应的步骤行：优先按 payload 的 ``(run_id, step)``，校验 ``job_id``。

    历史任务（或测试里手工构造的行）payload 没有 ``run_id``/``step``，退回按
    ``job_id`` 查找，保证旧数据仍能收尾。``require_owner=True`` 时，步骤行的
    ``job_id`` 必须仍指向本任务：步骤被重新入队/外派摘掉后，旧任务迟到收尾不能
    误改新任务或已停在 external 的步骤。
    """
    payload = job.payload or {}
    run_id = payload.get("run_id")
    step = payload.get("step")
    if run_id is not None and step:
        try:
            run_key = int(run_id)
        except (TypeError, ValueError):
            run_key = None
        if run_key is not None:
            row = db.scalar(
                select(PipelineStep).where(
                    PipelineStep.run_id == run_key,
                    PipelineStep.step == str(step),
                )
            )
            if row is not None and (not require_owner or row.job_id == job.id):
                return row
            # payload 指向的步骤行已不再归本任务（被新运行接管 / 被外派摘掉）：
            # 先尝试按 job_id 找当前真正占有它的步骤行。外派摘掉 job_id 后没有
            # 任何行占有它，这里返回 None，external 就不会被迟到的 job 收尾覆盖。
            if row is not None:
                owner = db.scalar(
                    select(PipelineStep)
                    .where(PipelineStep.job_id == job.id)
                    .order_by(PipelineStep.id.desc())
                    .limit(1)
                )
                return owner
            return None
    row = db.scalar(
        select(PipelineStep)
        .where(PipelineStep.job_id == job.id)
        .order_by(PipelineStep.id.desc())
        .limit(1)
    )
    return row


def step_for_job(db: Session, job: JobQueue, *, require_owner: bool = True) -> PipelineStep | None:
    """任务对应的步骤行（公开查询入口，handler 兜底分流时用）。"""
    return _locate_step(db, job, require_owner=require_owner)


def park_external(db: Session, *, job: JobQueue | None = None, asset_id: int | None = None,
                  step: str | None = None) -> PipelineStep | None:
    """把某任务的步骤退回 ``external``（handler 在运行时发现执行器已切到外部时用）。

    这是闸门在看到「入队时还在内部、执行时已切外部」时的补救：步骤不能再被这个
    job 的终态写成 done，所以先摘掉 ``job_id``；随后 job 收尾时 ``_locate_step``
    校验归属失败，自然不会再改它。
    """
    row: PipelineStep | None = None
    if job is not None:
        row = _locate_step(db, job, require_owner=False)
    if row is None and asset_id is not None and step:
        row = db.scalar(
            select(PipelineStep)
            .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
            .where(
                PipelineRun.asset_id == asset_id,
                PipelineRun.status.in_(_ACTIVE_RUN_STATES),
                PipelineStep.step == step,
                PipelineStep.status.in_(
                    (
                        StepState.READY.value,
                        StepState.QUEUED.value,
                        StepState.RUNNING.value,
                        StepState.EXTERNAL.value,
                    )
                ),
            )
            .order_by(PipelineStep.id.desc())
            .limit(1)
        )
    if row is None:
        return None
    if row.status == StepState.EXTERNAL.value and row.job_id is None:
        return row
    _park_external_step(db, row)
    return row


def close_parked_external_step(
    db: Session, asset_id: int, step: str, *, error: str = ""
) -> PipelineStep | None:
    """外部回传/外部耗尽时，收尾停在 ``external`` 的那一步。

    外部路径没有队列 job，步骤状态只能由回传/回收流程自己推进：
    - 成功回传（``error=""``）→ ``done``，随后 settle 下游并刷新 run；
    - 认领耗尽 → ``error``，保证 UI 看到的是可见失败而不是永远「等待外部」。
    """
    row = db.scalar(
        select(PipelineStep)
        .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
        .where(
            PipelineRun.asset_id == asset_id,
            PipelineRun.status.in_(_ACTIVE_RUN_STATES),
            PipelineStep.step == step,
            PipelineStep.status == StepState.EXTERNAL.value,
        )
        .order_by(PipelineStep.id.desc())
        .limit(1)
    )
    if row is None:
        return None
    now = datetime.utcnow()
    run = db.get(PipelineRun, row.run_id)
    if error:
        row.status = StepState.ERROR.value
        row.error = error[:512]
        row.finished_at = now
        _project_error_to_asset(row, error)
        if run is not None:
            _refresh_run_status(db, run)
            if run.status == RunState.ERROR.value:
                run.error = error[:512]
    else:
        row.status = StepState.DONE.value
        row.error = ""
        row.skip_reason = ""
        row.finished_at = now
        if run is not None:
            if run.status != RunState.CANCELLED.value:
                _settle(db, run)
            _refresh_run_status(db, run)
    if run is not None:
        publish(
            "pipeline_status",
            {"asset_id": run.asset_id, "run_id": run.id, "status": run.status},
            db=db,
        )
    db.flush()
    return row


def start_step(db: Session, job: JobQueue) -> bool:
    """Mark the workflow step owned by ``job`` as running."""
    row = _locate_step(db, job)
    if row is None:
        return False
    row.status = StepState.RUNNING.value
    row.started_at = datetime.utcnow()
    row.skip_reason = ""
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
    skip_reason: str = "",
) -> bool:
    """Close the step owned by a terminal job and release downstream steps.

    ``skip_reason``（仅成功路径）表示任务正常完成但这一步按内容事实跳过：
    步骤记 ``skipped`` 而不是 ``done``，依赖其正文的下游因此自动
    ``blocked_by:<step>``（例如空转录不会放出分析/拆解）；若某步骤声明该前置
    只是可选材料（视频理解对转录），则仍可继续执行。
    """
    row = _locate_step(db, job)
    if row is None:
        return False
    reason = (skip_reason or "").strip()[:64] if not failed else ""
    if reason:
        row.status = StepState.SKIPPED.value
        row.skip_reason = reason
        row.error = ""
        row.finished_at = datetime.utcnow()
        _project_skipped_to_asset(row, reason)
    else:
        row.status = StepState.ERROR.value if failed else StepState.DONE.value
        row.skip_reason = ""
        row.error = error[:512] if failed else ""
        row.finished_at = datetime.utcnow()
    run = db.get(PipelineRun, row.run_id)
    if run is not None:
        if failed:
            _refresh_run_status(db, run)
            if run.status == RunState.ERROR.value:
                run.error = error[:512]
        else:
            if run.status != RunState.CANCELLED.value:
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
    row = _locate_step(db, job)
    if row is None:
        return False
    row.status = StepState.QUEUED.value
    row.skip_reason = ""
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
        allow_skipped = set(require_step(row.step).allow_skipped_dependencies)
        blocked_by = [
            name
            for name in (row.depends_on or [])
            if by_name.get(name) is None
            or (
                by_name[name].status != StepState.DONE.value
                and not (
                    name in allow_skipped
                    and by_name[name].status == StepState.SKIPPED.value
                )
            )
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
