"""Stable job outcome contract shared by every worker handler."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class RetryClass(StrEnum):
    NEVER = "never"
    BACKOFF = "backoff"
    RISK_COOLDOWN = "risk_cooldown"
    MANUAL = "manual"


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
HEAVY_JOB_TYPES = frozenset({"transcribe", "understand_video"})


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
class JobOutcome:
    ok: bool
    retry: RetryClass = RetryClass.NEVER
    code: str = ""
    message: str = ""

    def __post_init__(self) -> None:
        if self.ok and self.retry is not RetryClass.NEVER:
            raise ValueError("成功的任务不能携带重试策略")

    @property
    def retry_allowed(self) -> bool:
        return not self.ok and self.retry is not RetryClass.NEVER

    @classmethod
    def success(cls) -> "JobOutcome":
        return cls(ok=True)

    @classmethod
    def failure(
        cls,
        message: str,
        *,
        retry: RetryClass = RetryClass.BACKOFF,
        code: str = "",
    ) -> "JobOutcome":
        return cls(ok=False, retry=retry, code=code, message=message)
