"""Stable job outcome contract shared by every worker handler."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Sequence


class RetryClass(StrEnum):
    NEVER = "never"
    BACKOFF = "backoff"
    RISK_COOLDOWN = "risk_cooldown"
    MANUAL = "manual"


class JobFinalOutcome(StrEnum):
    """任务进入「这一次尝试结束」时的统一结算结果。

    以前 runner / janitor / 启动回收各写一套收尾：runner 会关步骤、清告警、对账
    素材，janitor 只改任务行，于是「步骤永远停在 running」「素材永远下载中」。
    现在所有路径都调 ``queue.finalize_job``，用这一个枚举说明发生了什么。
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"       # 本次失败（可能重新排队，也可能到终态 error）
    STALE = "stale"         # 心跳超时被回收（可能重新排队，也可能判死）
    CANCELLED = "cancelled" # worker 停止/任务被取消：放回队列且退还本次尝试
    REQUEUE = "requeue"     # 主动放回队列（与 cancelled 同语义，便于调用方表达）


# ============================================================
# 任务车道（lane）：互相不能饿死
# ============================================================
#
# 为什么要有这个概念
# ------------------
# 2026-12-09 实测：NAS 上 ``worker_concurrency=2``，两条 transcribe 各跑近两小时把
# 两个槽全占了，此后的 crawl / download / fetch_comments / sync 一条都领不到。
# 优先级救不了——``priority`` 只在**有空槽**时才比较，槽位不空时再高的优先级也
# 没机会参与排序。用户能看到的现象是「点立即采集，什么都不发生」。
#
# 更细的一层原因：``transcribe_parallel`` 默认 1，而转录任务在
# ``asyncio.to_thread`` 里等 whisper 信号量。于是两个"正在跑"的转录槽里，有一个
# 其实是**空转等锁**，什么都没干，却同样占着池子。光调大 ``worker_concurrency``
# 不解决这个——加上去的新槽还是会被转录抢走。
#
# 所以拆成两条独立计数的车道：
#   - HEAVY：转录 / 视频理解。单位是「分钟到小时」，一跑就是整块时间。
#   - LIGHT：其余全部（下载、采集、同步、评论、指标、AI 分析等）。单位是「秒」。
# 各车道有自己的槽位数，HEAVY 占满不影响 LIGHT 领取，反之亦然。
#
# 车道是**领取范围**的划分，不是执行顺序的划分。同车道内仍按 priority, id 排序。
#
# 为什么不按「每个 job_type 一条车道」：那等于给 11 种任务各开一个池，CPU 与内存
# 会被摊成十几份，8 核 NAS 上反而全都慢。两条是「长任务 vs 短任务」这个真实分界。

LANE_HEAVY = "heavy"
LANE_LIGHT = "light"

#: 走 HEAVY 车道的任务类型。
#:
#: 判据是**单条任务的实际耗时量级**，不是"看起来重不重"。依据是 NAS 上的真实
#: 统计（``status IN ('done','dismissed')``，locked_at 起算）：
#:
#:   transcribe        avg 805s   max 7885s   ← 小时级
#:   understand_video  avg 317s   max 1059s   ← 十几分钟级
#:   download          avg  23s   max  416s
#:   fetch_comments    avg  14s   max  139s
#:   sync              avg  12s   max  239s
#:
#: 只把「平均在十分钟以上」的放进来。download 的 max 416s 是慢链路的个别情况，
#: 平均值只有 23s，放 LIGHT——否则一次大批量同步又会把采集堵在后面。
#: creator_distill_video：逐视频做视频理解/工艺拆解 + 多轮文字归纳，单条任务分钟级
#: （与 understand_video 同量级），放 HEAVY；文章轨只有便宜的文本调用，留 LIGHT。
HEAVY_JOB_TYPES = frozenset({"transcribe", "understand_video", "creator_distill_video"})


def lane_of(job_type: str) -> str:
    """任务类型 → 车道名。未知类型归 LIGHT：宁可让它和短任务排队，
    也不要让它去堵住小时级的那条车道。"""
    return LANE_HEAVY if job_type in HEAVY_JOB_TYPES else LANE_LIGHT


def job_types_for_lane(lane: str, all_types) -> list[str]:
    """给定车道，从 ``all_types`` 里挑出该车道负责的任务类型。

    ``all_types`` 由调用方给（worker 传 ``HANDLERS.keys()``），这样车道模块本身
    不需要反向依赖 handler 注册表——测试里也能用假类型验证分组。
    """
    return [t for t in all_types if lane_of(t) == lane]


@dataclass(frozen=True)
class PartResult:
    """一条任务内部多个子项（如多P视频的每一P）的结果。"""

    key: str
    ok: bool
    outputs: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    code: str = ""
    retryable: bool = True


@dataclass(frozen=True)
class JobOutcome:
    ok: bool
    retry: RetryClass = RetryClass.NEVER
    code: str = ""
    message: str = ""
    #: 要写回业务实体的输出（例如 ``video_file`` / ``audio_file``）。
    #: **只在 ok=True 时由 finalize_job 的 commit_asset_outputs 落库**，失败时
    #: 绝不覆盖已有文件——老实现失败路径清空 video_file，把可播放素材变成空壳。
    outputs: dict[str, Any] = field(default_factory=dict)
    #: 多子项任务的逐项结果，用于汇总成败与定位是哪一P失败。
    parts: tuple[PartResult, ...] = ()
    #: 成功但该步骤按内容事实跳过（例如素材没有音轨/没有人声）。不是失败：
    #: 任务行为 done、不重试、不告警，工作流步骤与素材状态按跳过语义投影。
    skip_reason: str = ""
    #: 需要延后重试时的最小等待秒数（如平台风控冷却剩余时间）。runner 优先使用它，
    #: 避免 RISK_COOLDOWN 被立即重排、在冷却期内空转烧完重试额度。
    retry_after_seconds: int | None = None

    def __post_init__(self) -> None:
        if self.ok and self.retry is not RetryClass.NEVER:
            raise ValueError("成功的任务不能携带重试策略")
        if self.skip_reason and not self.ok:
            raise ValueError("只有成功的任务可以携带跳过原因")

    @property
    def retry_allowed(self) -> bool:
        return not self.ok and self.retry is not RetryClass.NEVER

    @classmethod
    def success(
        cls,
        *,
        outputs: dict[str, Any] | None = None,
        parts: Sequence[PartResult] = (),
        skip_reason: str = "",
    ) -> "JobOutcome":
        return cls(
            ok=True,
            outputs=dict(outputs or {}),
            parts=tuple(parts),
            skip_reason=(skip_reason or "").strip()[:64],
        )

    @classmethod
    def failure(
        cls,
        message: str,
        *,
        retry: RetryClass = RetryClass.BACKOFF,
        code: str = "",
        outputs: dict[str, Any] | None = None,
        parts: Sequence[PartResult] = (),
        retry_after_seconds: int | None = None,
    ) -> "JobOutcome":
        return cls(
            ok=False,
            retry=retry,
            code=code,
            message=message,
            outputs=dict(outputs or {}),
            parts=tuple(parts),
            retry_after_seconds=(
                max(1, int(retry_after_seconds)) if retry_after_seconds is not None else None
            ),
        )

    @classmethod
    def aggregate_parts(
        cls,
        parts: Sequence[PartResult],
        *,
        retry: RetryClass = RetryClass.BACKOFF,
        code: str = "parts_failed",
        empty_message: str = "没有可处理的子项",
    ) -> "JobOutcome":
        """汇总多个子项：全成功才算成功，任一失败即失败并列出失败项。"""
        items = tuple(parts)
        if not items:
            return cls.failure(empty_message, retry=retry, code=code)
        failed = [part for part in items if not part.ok]
        if failed:
            detail = "; ".join(
                f"{part.key}: {part.error or part.code or '失败'}" for part in failed
            )
            return cls.failure(detail, retry=retry, code=code, parts=items)
        merged: dict[str, Any] = {}
        for part in items:
            merged.update(part.outputs or {})
        return cls.success(outputs=merged, parts=items)
