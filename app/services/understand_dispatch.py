"""视频理解到底该不该跑——**唯一**的判定点。

在这之前，「跑不跑」是隐式的：五个入队入口各自判断素材够不够热、够不够长、是不是
人工点的，然后把 ``understand_video`` 交给 ``workflow_engine``，由它无条件入队。于是
「用户还没配模型」这种**正常状态**，走到了 worker 里才炸，被记成一条
``视频理解调用失败`` 的运行故障。

NAS 上实测 292 条理解失败里，277 条（95%）是这个形状：158 条缺「封面判类」分配、
119 条缺 Base URL。它们都是「配置还没做」，不是「系统坏了」，却被记成后者——用户看到
一片红，去查日志，什么也查不到。

本模块把判定提前到**入队之前**，并把它收敛到一处。任何新的入队入口只要经过
``workflow_engine._queue_ready_steps``，就不可能绕过这里。

三种「不做」是**不同的事**，见 ``Decision.kind``：

============  ========================  ==================  ==========================
kind          含义                      是否配置问题        用户下一步
============  ========================  ==================  ==========================
``run``       平台跑                     —                   等结果
``skip``      这台机器上不会跑           是（或用户主动关）  去配模型 / 去开关
``external``  交给外部 agent 认领        否（用户的选择）    去接 agent
============  ========================  ==================  ==========================

三者优先级固定为 ``off`` → ``external`` → 缺模型 → ``run``。顺序不是随手排的：

- ``off`` 排最前：用户说「我不用这个功能」时，配没配模型已经不重要，也不该外派给
  任何 agent——否则「关掉」会被外部通道悄悄绕过。
- ``external`` 排在缺模型前：外派时平台不调模型，因此平台侧的模型配置与它无关。若反
  过来先查模型，「外派」就变成了「必须先把模型配全才能外派」——与设计意图相反。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.core.process_settings import get_process_settings
from app.core.understand_settings import (
    EXECUTOR_EXTERNAL,
    EXECUTOR_OFF,
    get_understand_settings,
)

logger = logging.getLogger("platform.understand_dispatch")

# Decision.kind
RUN = "run"
SKIP = "skip"
EXTERNAL = "external"

# 稳定原因码：写进 ``pipeline_step.skip_reason``，前端按码翻译文案，不做字符串匹配。
# 改这些值是破坏性变更（历史行会解释不了），只能加新的。
REASON_EXECUTOR_OFF = "executor_off"
REASON_NO_ASSIGNMENT = "no_assignment"
REASON_LEFT_EMPTY = "left_empty"
REASON_NO_BASE_URL = "no_base_url"
REASON_MODEL_UNUSABLE = "model_unusable"
REASON_BLOCKED_BY = "blocked_by"


@dataclass(frozen=True)
class Decision:
    """一个素材的 ``understand_video`` 该不该跑。

    ``slot`` 只在 ``skip`` 且原因是「某个槽位缺配置」时有值，供前端直接高亮到对应
    那一行（「封面判类没有可用模型」比「视频理解不能跑」可操作得多）。
    """

    kind: str
    reason: str = ""
    slot: str = ""

    @property
    def should_run(self) -> bool:
        return self.kind == RUN


@dataclass(frozen=True)
class _SlotState:
    """一个槽位的配置状态：没分配 / 有分配但没用 / 能用。"""

    slot: str
    assigned: bool
    usable: bool
    left_empty: bool = False


def required_slots(db: Session) -> tuple[str, ...]:
    """本次理解**必须**有可用模型的槽位：只有 ``video_understanding``。

    四个槽位都允许留空，所以「必须」只能指「这一步本身用到的那个」：没有
    ``video_understanding`` 就没有理解。

    ``cover_classify`` 刻意不在里面。判类是「先猜类型、再选专属提示词」的优化，
    猜不出来完全可以退回通用模板继续跑（``_classify_category`` 已按此降级）。
    把它列成硬前置会让「用户主动留空判类」直接把整个视频理解跳过——用他明确不要的
    那个可选项，惩罚他明确要的这个功能。
    """
    return ("video_understanding",)


def _slot_state(db: Session, slot: str) -> _SlotState:
    from app.services.model_access_service import (
        _assignment_usable,
        assignment_configured,
    )

    from app.services.model_access_service import is_left_empty

    assigned = assignment_configured(db, slot)
    return _SlotState(
        slot=slot,
        assigned=assigned,
        usable=bool(assigned and _assignment_usable(db, slot)),
        left_empty=is_left_empty(db, slot),
    )


def decide_configuration(db: Session) -> Decision:
    """只按平台侧配置判定（与具体素材无关），供批量入口先做一次总闸判断。

    例如存量回扫要判断「现在整批候选有没有必要跑」：执行器关了 / 槽位留空 /
    模型不可用时，直接返回 SKIP，避免给上万条候选反复建 skipped 步骤。
    """
    settings = get_understand_settings(db)
    executor = settings["executor"]

    # ① 用户主动关闭：不跑，也不外派。
    if executor == EXECUTOR_OFF:
        return Decision(SKIP, REASON_EXECUTOR_OFF)

    # ② 外派：平台上本来就不调模型，先看模型会把「外派」变成「先配齐模型」。
    if executor == EXECUTOR_EXTERNAL:
        return Decision(EXTERNAL)

    # ③ 内部执行，但硬性槽位没有可用模型：跳过而不是报错。
    #    三种原因分开给码，因为该做的事完全不同：
    #    - 用户主动留空：他明确说了不做，界面不该催他去配；
    #    - 从没配过：要去「模型接入」分配；
    #    - 配了但不可用（停用/能力不够）：要去修那一条。
    for slot in required_slots(db):
        state = _slot_state(db, slot)
        if state.usable:
            continue
        if state.left_empty:
            reason = REASON_LEFT_EMPTY
        elif not state.assigned:
            reason = REASON_NO_ASSIGNMENT
        else:
            reason = REASON_MODEL_UNUSABLE
        logger.debug(
            "understand config skipped slot=%s assigned=%s left_empty=%s reason=%s",
            slot,
            state.assigned,
            state.left_empty,
            reason,
        )
        return Decision(SKIP, reason, slot)

    return Decision(RUN)


def decide(db: Session, asset_id: int) -> Decision:
    """判定 ``asset_id`` 的 ``understand_video`` 现在该跑、该跳、还是该外派。

    只读，不写库、不入队。调用方（``workflow_engine._queue_ready_steps``）负责把结果
    落成步骤状态——保持「判定」与「记账」分离，才能在不建 run 的情况下单独测试判定。
    """
    decision = decide_configuration(db)
    if decision.kind == SKIP:
        logger.debug(
            "understand skipped asset=%s slot=%s reason=%s",
            asset_id,
            decision.slot,
            decision.reason,
        )
    return decision


def mark_step_internal(db: Session, step, *, reason: str = "") -> None:
    """把一条停在 ``external`` 的理解步骤改回「由平台自己跑」。

    只有用户在设置里显式打开 ``internal_fallback`` 才会走到这里。它必须是**显式**的：
    视频理解的兜底要再压一次片（实测 18 分钟压到 15MB 需 313 秒），默认兜底等于在外
    部没接上时悄悄烧算力。

    ``error`` 带上 ``FALLBACK_ERROR_PREFIX``：否则紧接着调用的 ``_queue_ready_steps``
    会再跑一次判定，此刻设置仍是 external，于是把它原路推回 external——兜底白做。
    这个标记也让 ``handle_understand_video`` 认出「要平台跑」，不会二次分流。
    """
    from app.domain.workflow import StepState
    from app.services.workflow_engine import FALLBACK_ERROR_PREFIX

    step.status = StepState.READY.value
    step.skip_reason = ""
    step.error = f"{FALLBACK_ERROR_PREFIX}{reason}"[:512]
    # 入队会清 row.error；把兜底身份同时写进 payload，job 执行时才能认出
    # 「这是平台兜底，不是普通内部任务」。
    step.payload = {
        **(step.payload or {}),
        "fallback": True,
        "fallback_reason": str(reason or "")[:512],
    }
    step.finished_at = None


def _slot_label(slot: str) -> str:
    from app.services.model_access_service import _WORK_TYPE_LABELS

    return _WORK_TYPE_LABELS.get(slot, slot) or "视频理解"


def setup_hint(db: Session, decision: Decision) -> str:
    """给步骤行一句人能直接执行的话（前端优先用自己的文案，这里供日志/接口兜底）。

    必须覆盖所有会写进 ``skip_reason`` 的码（配置原因 ``no_assignment``/``left_empty``、
    ``slot:*``、内容/依赖原因 ``not_video``/``empty_transcript``/``blocked_by:*``）。
    否则会拼出「的模型当前不可用」这种没有主语的病句。
    """
    from app.domain.workflow import SKIP_REASON_NOT_VIDEO, STEP_LABELS

    if decision.kind == EXTERNAL:
        return "等待外部 agent 认领视频理解任务"
    reason = (decision.reason or "").strip()
    if reason == REASON_EXECUTOR_OFF:
        return "视频理解已关闭（设置 → 加工 → 视频理解执行方）"
    if reason == SKIP_REASON_NOT_VIDEO:
        return "这条内容不是视频，这一步不适用"
    if reason == "empty_transcript":
        return "素材没有可分析的文本（无人声或空转录），这一步不运行"
    if reason.startswith(f"{REASON_BLOCKED_BY}:"):
        dep = reason.split(":", 1)[1]
        label = STEP_LABELS.get(dep, dep)
        return f"前置「{label}」已跳过，这一步不会运行"
    if reason.startswith("slot:"):
        parts = reason.split(":")
        slot = parts[1] if len(parts) > 1 and parts[1] else decision.slot
        why = parts[2] if len(parts) > 2 else ""
        label = _slot_label(slot)
        if why == REASON_LEFT_EMPTY:
            return f"{label}已留空，这一步不运行（去「模型接入」分配就会跑）"
        if why == REASON_NO_ASSIGNMENT:
            return f"{label}没有分配模型，已跳过（去「模型接入」分配）"
        return f"{label}的模型当前不可用，已跳过（去「模型接入」修复）"

    label = _slot_label(decision.slot)
    if reason == REASON_LEFT_EMPTY:
        return f"{label}已留空，这一步不运行（去「模型接入」分配就会跑）"
    if reason == REASON_NO_ASSIGNMENT:
        return f"{label}没有分配模型，已跳过（去「模型接入」分配）"
    if reason == REASON_NO_BASE_URL:
        return f"{label}未配置 Base URL，已跳过（去「模型接入」补全）"
    if reason == REASON_MODEL_UNUSABLE:
        return f"{label}的模型当前不可用，已跳过（去「模型接入」修复）"
    if reason:
        return f"这一步已跳过（原因：{reason}）"
    return "这一步已跳过"
