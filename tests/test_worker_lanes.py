"""车道隔离：转录/视频理解不能把采集/下载饿死。

回归背景（2026-12-09，用户在 NAS 上点「立即采集」什么都不发生）：

``worker_concurrency=2``，两条 transcribe 各跑了近两小时，两个槽全被占住。此后的
crawl / download / fetch_comments / sync 一条都领不到。**优先级救不了**——
``queue.claim`` 的 ``order_by(priority, id)`` 只在已经拿到行之后排序，槽位不空时
根本不会去领。

更细的一层：``transcribe_parallel`` 默认 1，转录任务在 ``asyncio.to_thread`` 里等
whisper 信号量。于是两个"正在跑"的转录槽里有一个其实什么都没干、只在等锁，却同样
占着池子。所以调大 ``worker_concurrency`` 也不解决——新加的槽还是会被转录抢走。

这些测试守的就是：**长任务占满时，短任务仍能领到活**。
"""

from datetime import datetime

import pytest
from sqlalchemy import insert

from app.core import queue
from app.domain.jobs import (
    HEAVY_JOB_TYPES,
    LANE_HEAVY,
    LANE_LIGHT,
    job_types_for_lane,
    lane_of,
)
from app.models import JobQueue
from app.workers import runner


def _enqueue(session, job_type: str, *, priority: int = 100, key: str = ""):
    now = datetime.utcnow()
    session.execute(
        insert(JobQueue),
        [
            {
                "job_type": job_type,
                "payload": {"k": key or job_type},
                "status": "queued",
                "priority": priority,
                "attempts": 0,
                "max_attempts": 3,
                "error": "",
                "run_after": now,
                "created_at": now,
                "updated_at": now,
            }
        ],
    )
    session.commit()


# ------------------------------------------------------------------ 分组本身


def test_long_jobs_are_the_ones_measured_in_minutes():
    """判据是**实测耗时量级**，不是"看起来重不重"。

    NAS 上 ``status IN ('done','dismissed')`` 的真实统计：
    transcribe avg 805s / understand_video avg 317s；down download max 到过 416s
    但平均只有 23s，所以 download 必须在短任务车道——否则一次大批量同步又会把
    采集堵在后面。
    """
    assert "transcribe" in HEAVY_JOB_TYPES
    assert "understand_video" in HEAVY_JOB_TYPES
    assert "download" not in HEAVY_JOB_TYPES
    assert "crawl" not in HEAVY_JOB_TYPES


def test_unknown_job_type_goes_to_light_lane():
    """未知类型归短任务车道：宁可它和短任务排队，也不要它去堵小时级那条。"""
    assert lane_of("crawl") == LANE_LIGHT
    assert lane_of("something_new") == LANE_LIGHT


def test_every_registered_handler_lands_in_exactly_one_lane():
    """不许有任务类型两条车道都不认领——那样它永远没人跑。"""
    from app.workers.handlers import HANDLERS

    heavy = set(job_types_for_lane(LANE_HEAVY, HANDLERS))
    light = set(job_types_for_lane(LANE_LIGHT, HANDLERS))
    assert heavy | light == set(HANDLERS)
    assert heavy & light == set()


# -------------------------------------------- 核心：长任务占满不影响短任务


def test_claim_scope_excludes_other_lane():
    """车道靠**领取范围**隔离，不是靠排序。"""
    from app.workers.handlers import HANDLERS

    light_types = job_types_for_lane(LANE_LIGHT, HANDLERS)
    heavy_types = job_types_for_lane(LANE_HEAVY, HANDLERS)
    assert "crawl" in light_types
    assert "transcribe" in heavy_types
    assert "transcribe" not in light_types


def test_crawl_claimable_while_transcribe_queue_is_backed_up(session):
    """**这条是用户那个现象的直系回归。**

    队列里排着一堆 transcribe（高优先级），又有一条 crawl（低优先级）。
    短任务车道的领取范围只看短任务，所以 crawl 立刻能领到——而不必等转录跑完。
    """
    from app.workers.handlers import HANDLERS

    for i in range(8):
        _enqueue(session, "transcribe", priority=120, key=f"t{i}")
    _enqueue(session, "crawl", priority=100, key="c1")

    light_types = job_types_for_lane(LANE_LIGHT, HANDLERS)
    claimed = queue.claim(session, job_types=light_types)

    assert claimed is not None, "长任务堆满时，采集仍然必须能领到"
    assert claimed.job_type == "crawl"
    # 而且没有顺手把转录领走——车道是互斥的。
    assert claimed.job_type not in HEAVY_JOB_TYPES


def test_light_lane_never_grabs_a_transcribe_even_if_it_is_the_only_job(session):
    """短任务车道宁可空转，也不能跨车道去领转录。

    跨车道领活就等于池子又合起来了：那条转录会占住短任务槽，采集再次被饿死。
    """
    from app.workers.handlers import HANDLERS

    _enqueue(session, "transcribe", priority=120)
    light_types = job_types_for_lane(LANE_LIGHT, HANDLERS)

    assert queue.claim(session, job_types=light_types) is None


def test_heavy_lane_never_grabs_crawl(session):
    """反向同理：长任务车道的槽不该被短任务消耗掉。"""
    from app.workers.handlers import HANDLERS

    _enqueue(session, "crawl")
    heavy_types = job_types_for_lane(LANE_HEAVY, HANDLERS)

    assert queue.claim(session, job_types=heavy_types) is None


# ------------------------------------------------------------- 槽位配置


def test_lane_slots_are_independent_settings(monkeypatch):
    """两条车道的槽位数各自独立，互不推导。"""
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", 2)
    monkeypatch.setattr("app.config.settings.worker_light_slots", 5)

    assert runner._heavy_slots() == 2
    assert runner._light_slots() == 5


def test_lane_slots_floor_at_one(monkeypatch):
    """配 0 或负数时不能把某条车道彻底关死——那等于静默停掉一类任务。"""
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", 0)
    monkeypatch.setattr("app.config.settings.worker_light_slots", -3)

    assert runner._heavy_slots() == 1
    assert runner._light_slots() == 1


def test_only_one_lane_configured_keeps_the_other_default(monkeypatch):
    """只配了一条车道时，另一条不能变成 0。"""
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", 2)
    monkeypatch.setattr("app.config.settings.worker_light_slots", None)
    monkeypatch.setattr("app.config.settings.worker_concurrency", None)
    assert runner.lane_slots() == (2, 3)


def test_legacy_concurrency_is_split_not_dropped(monkeypatch):
    """老部署脚本只写了 ``PLATFORM_WORKER_CONCURRENCY=4``，升级后不能变成单槽。

    这条是给存量用户的：他们的 .env 里没有新键，如果这里解析错，升级等于把并发
    从 4 悄悄降成 1，比不升级还慢。合计必须仍是 4 个槽。
    """
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", None)
    monkeypatch.setattr("app.config.settings.worker_light_slots", None)
    monkeypatch.setattr("app.config.settings.worker_concurrency", 4)

    heavy, light = runner.lane_slots()
    assert heavy + light == 4, f"合计槽位变了：{heavy}+{light}"
    assert heavy >= 1 and light >= 1


def test_legacy_concurrency_of_one_still_gives_both_lanes_a_slot(monkeypatch):
    """老配置写 1 时，合计会被抬到 2——两条车道各至少 1 个，否则必然饿死一边。"""
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", None)
    monkeypatch.setattr("app.config.settings.worker_light_slots", None)
    monkeypatch.setattr("app.config.settings.worker_concurrency", 1)

    assert runner.lane_slots() == (1, 1)


def test_new_lane_settings_win_over_legacy(monkeypatch):
    """显式配了车道就以车道为准，旧的 worker_concurrency 不再参与。"""
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", 2)
    monkeypatch.setattr("app.config.settings.worker_light_slots", 5)
    monkeypatch.setattr("app.config.settings.worker_concurrency", 99)

    assert runner.lane_slots() == (2, 5)


@pytest.mark.asyncio
async def test_start_lane_loops_spawns_one_loop_per_slot(monkeypatch):
    """起出来的循环数量 = 两条车道槽位数之和，且各自带着自己的领取范围。"""
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", 1)
    monkeypatch.setattr("app.config.settings.worker_light_slots", 3)

    started: list[tuple] = []

    async def fake_loop(slot, lane="", job_types=None):
        started.append((slot, lane, tuple(job_types or ())))
        return

    monkeypatch.setattr(runner, "_worker_loop", fake_loop)
    tasks = runner._start_lane_loops()
    for t in tasks:
        await t  # fake 立刻返回

    import asyncio

    await asyncio.gather(*tasks, return_exceptions=True)

    lanes = [s[1] for s in started]
    assert lanes.count(LANE_HEAVY) == 1
    assert lanes.count(LANE_LIGHT) == 3

    # 每条车道起出来的循环必须带着**自己那份**类型清单。只断言"起了几条"是不够的：
    # 两条车道都传 `list(HANDLERS)` 时数量照样对，但池子其实又合回去了。
    for _slot, lane, types in started:
        if lane == LANE_HEAVY:
            assert "transcribe" in types
            assert "crawl" not in types, "长任务车道不该领采集"
        else:
            assert "crawl" in types
            assert "transcribe" not in types, "短任务车道不该领转录"


def test_light_lane_default_is_wider_than_heavy(monkeypatch):
    """短任务单位是秒，槽位便宜；默认必须比长任务车道宽，否则排队没意义。

    断言的是**解析后**的结果，不是原始配置值——默认值由 ``lane_slots`` 给，
    config 里那三个字段默认都是 None（None = 走默认，不是 0）。
    """
    monkeypatch.setattr("app.config.settings.worker_heavy_slots", None)
    monkeypatch.setattr("app.config.settings.worker_light_slots", None)
    monkeypatch.setattr("app.config.settings.worker_concurrency", None)

    heavy, light = runner.lane_slots()
    assert light > heavy, f"短任务车道默认该更宽：heavy={heavy} light={light}"
