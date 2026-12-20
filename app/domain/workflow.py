"""Declarative content-processing workflow graph.

The graph is deliberately data-only: it does not import SQLAlchemy or read
configuration.  API routes, the workflow engine, worker handlers and tests all
share this definition, so a new processing stage has one place to declare its
prerequisites and one place to make it reachable from a request.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class StepState(StrEnum):
    WAITING_PREREQUISITE = "waiting_prerequisite"
    READY = "ready"
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    # 平台不打算做这一步（没配模型 / 用户关闭 / 前置被跳过），且**不会**因此报错。
    SKIPPED = "skipped"
    # 平台不做，但等外部 agent 认领后回传。与 SKIPPED 的区别只有一点：它还会完成。
    EXTERNAL = "external"


class RunState(StrEnum):
    WAITING = "waiting"
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"


#: 仍会推进/接管步骤的运行状态。外部认领、清单、回收都必须以「活动运行里的
#: external 步骤」为准，不能只看历史行，否则已取消/已完成的旧步骤会被再次外放。
ACTIVE_RUN_STATES: tuple[str, ...] = (
    RunState.WAITING.value,
    RunState.QUEUED.value,
    RunState.RUNNING.value,
)


@dataclass(frozen=True)
class StepDefinition:
    name: str
    job_type: str
    depends_on: tuple[str, ...] = ()
    #: 执行方声明：``internal`` 只由平台入队执行；``external`` 表示这一步在入队前
    #: 还要经过外部闸门（用户可把执行器切到外部 agent，或平台按配置跳过）。
    #: 闸门本身在 ``workflow_engine._apply_external_gate``，这里只声明「这步有闸门」，
    #: 不再由调用方按步骤名手写 if。
    executor: str = "internal"
    #: 允许「被跳过」而不阻断本步骤的前置。默认空：前置被平台跳过会连带本步骤
    #: 标成 ``blocked_by:<dep>``。只有「该前置对本步骤是可选材料」时才声明，
    #: 例如视频理解依赖转录只为拿到更准的补充材料；素材无人声时转录按内容事实
    #: 跳过，视觉理解仍应继续跑，而不是跟着一起跳过。
    allow_skipped_dependencies: tuple[str, ...] = ()


# One graph for every local content-processing operation.  ``download`` stays
# outside the graph because a run is only created after a usable local file is
# present; that keeps the pre-download state machine unchanged.
STEPS: dict[str, StepDefinition] = {
    "transcribe": StepDefinition("transcribe", "transcribe"),
    "analyze": StepDefinition("analyze", "analyze", ("transcribe",)),
    "understand_video": StepDefinition(
        "understand_video",
        "understand_video",
        ("transcribe",),
        executor="external",
        # 转录是视频理解的补充材料（判类/提示词参考），不是必需前置：
        # 无音轨/无人声时 transcribe 按内容事实 skipped，视觉理解仍可继续。
        # analyze/breakdown 依赖转录正文，不声明此项，仍会被 blocked_by 阻断。
        allow_skipped_dependencies=("transcribe",),
    ),
    "breakdown": StepDefinition(
        "breakdown", "breakdown", ("transcribe", "understand_video"), executor="external"
    ),
}

STEP_LABELS: dict[str, str] = {
    "transcribe": "语音转文字",
    "analyze": "分析速览",
    "understand_video": "视频理解",
    "breakdown": "爆款拆解",
}

#: 内容事实原因码：素材不是视频时，视频专用步骤（转写/视频理解/拆解）不适用。
#: 与缺少模型等配置原因不同——补齐配置也不会让它变成可运行。
SKIP_REASON_NOT_VIDEO = "not_video"

#: 只有视频才成立的步骤。文章（content_type="article"）自带正文，可直接做
#: text_analysis；转写、视觉理解和基于视频的爆款拆解对它都不适用。
VIDEO_ONLY_STEPS: frozenset[str] = frozenset({"transcribe", "understand_video", "breakdown"})


def require_step(name: str) -> StepDefinition:
    try:
        return STEPS[name]
    except KeyError as exc:
        raise ValueError(f"未知加工步骤: {name!r}") from exc


def step_closure(requested: list[str] | tuple[str, ...] | set[str]) -> set[str]:
    """Return ``requested`` plus every transitive prerequisite."""
    out: set[str] = set()

    def visit(name: str) -> None:
        definition = require_step(name)
        if name in out:
            return
        out.add(name)
        for dependency in definition.depends_on:
            visit(dependency)

    for name in requested:
        visit(name)
    return out


def downstream_of(name: str) -> set[str]:
    """Return steps that directly or transitively depend on ``name``."""
    out: set[str] = set()
    changed = True
    while changed:
        changed = False
        for candidate, definition in STEPS.items():
            if candidate in out:
                continue
            if name in definition.depends_on or any(dep in out for dep in definition.depends_on):
                out.add(candidate)
                changed = True
    return out


def prerequisite_names(name: str) -> tuple[str, ...]:
    return require_step(name).depends_on
