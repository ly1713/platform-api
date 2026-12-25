"""worker 主循环：轮询 PG 任务队列，按 job_type 分发给 handler。

独立进程运行：python -m app.workers.runner
- 单进程内可配多个并发槽（asyncio），下载/转录默认低并发避免风控与资源争抢。
- 领取任务用 queue.claim（FOR UPDATE SKIP LOCKED），多 worker 实例安全。
- 失败交给 queue.fail 处理重试；崩溃遗留的 running 任务由 reset_stale_running 回收。
"""

import asyncio
import inspect
import logging
import signal
from datetime import datetime

from app.config import settings
from app.core import proc, queue
from app.core.proc import CancelToken
from app.db import SessionLocal
from app.domain.jobs import (
    LANE_HEAVY,
    LANE_LIGHT,
    JobFinalOutcome,
    JobOutcome,
    RetryClass,
    job_types_for_lane,
)
from app.services import foundation
from app.workers.handlers import HANDLERS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("platform.worker")

_stop = asyncio.Event()

#: 正在执行的任务 → 取消令牌。worker 收到停止信号时先置令牌让 handler 协作收尾
#: （杀掉 ffmpeg/子进程、把任务放回队列），超过宽限时间才强制 cancel。
_active_tokens: dict[int, CancelToken] = {}

#: 收到停止信号后等正在跑的任务自行收尾的秒数。超过就强杀；被强杀的任务行由
#: 启动回收（reclaim_all=True）改回 queued，不会永久卡在 running。
_SHUTDOWN_GRACE_SECONDS = 15.0


def _log(db, job, level: str, message: str, detail: dict | None = None) -> None:
    """写一条结构化任务日志（claim/完成/失败）。

    增强项：日志写入失败只记日志，**绝不影响任务结果**。
    """
    try:
        foundation.log_task(db, job.id, job.job_type, level, message, detail=detail)
        db.commit()
    except Exception:  # noqa: BLE001 日志写入是增强项，失败不得翻转任务状态
        foundation.rollback_if_broken(db)
        logger.exception("任务日志写入失败，已忽略（不影响任务 #%s）", getattr(job, "id", None))


async def _run_one(job_types: list[str] | None = None) -> bool:
    """领取并执行一个任务。返回 True 表示处理了任务，False 表示队列空。

    ``job_types`` 限定本次领取的范围，也就是**车道**。传 None 表示不限（旧行为，
    仅测试与兜底用）。车道划分见 ``app/domain/jobs.py`` 的说明：长任务与短任务各自
    计数，长任务占满不会让采集/下载领不到活。

    所有结束路径（成功/失败/不可重试/异常/取消）都汇到 ``queue.finalize_job``
    这一个出口，任务行状态、工作流步骤、素材投影、告警、事件一次结算。
    """
    db = SessionLocal()
    try:
        job = queue.claim(
            db, job_types=job_types if job_types is not None else list(HANDLERS.keys())
        )
        if job is None:
            return False
        _log(db, job, "info", f"领取任务 {job.job_type}")
        handler = HANDLERS.get(job.job_type)
        if handler is None:
            queue.finalize_job(
                db,
                job,
                JobFinalOutcome.FAILED,
                error=f"未知任务类型: {job.job_type}",
                retry=False,
                commit=True,
            )
            _log(db, job, "error", f"未知任务类型: {job.job_type}")
            return True
        from app.services import workflow_engine

        workflow_engine.start_step(db, job)
        db.commit()
        logger.info("处理任务 #%s %s (第 %s 次)", job.id, job.job_type, job.attempts)
        job_id = job.id
        token = CancelToken()
        _active_tokens[job_id] = token
        heartbeat_task: asyncio.Task | None = None
        try:
            with proc.cancel_scope(token):
                heartbeat_task = asyncio.create_task(_heartbeat_job(job_id))
                # 兼容签名在分发前判断，绝不用捕获 TypeError 再执行一次：
                # handler 内部真实的 TypeError 若被误判，会导致一次任务产生两次副作用。
                try:
                    signature = inspect.signature(handler)
                    accepts_job = len(signature.parameters) >= 3 or any(
                        p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
                        for p in signature.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_job = False
                if accepts_job:
                    outcome = await handler(db, job.payload, job)
                else:
                    outcome = await handler(db, job.payload)
        except asyncio.CancelledError:
            # 停止 worker 或任务被取消：本次执行丢弃，任务放回队列并退还一次尝试
            # 额度（finalize_job CANCELLED/REQUEUE 分支）。必须在全新的干净事务里
            # 写，handler 可能已经把 session 弄脏或留下未提交的中间改动。
            logger.info("任务 #%s 被取消，放回队列", job_id)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001 回滚失败也要尝试重新结算
                logger.warning("任务 #%s 取消后回滚失败", job_id, exc_info=True)
            try:
                fresh = db.get(type(job), job_id)
                if fresh is not None and fresh.status == "running":
                    queue.finalize_job(
                        db, fresh, JobFinalOutcome.REQUEUE, commit=True
                    )
                    _log(db, fresh, "warning", "任务被取消，已放回队列")
            except Exception:  # noqa: BLE001 结算失败留给启动回收
                logger.exception("任务 #%s 取消后结算失败", job_id)
            raise
        except queue.NonRetryableJobError as exc:
            logger.warning("任务 #%s 不可重试失败: %s", job_id, exc)
            _rollback_after_handler_error(db, job_id)
            fresh = db.get(type(job), job_id)
            if fresh is not None and fresh.status == "running":
                queue.finalize_job(
                    db, fresh, JobFinalOutcome.FAILED, error=str(exc), retry=False, commit=True
                )
                _log(
                    db,
                    fresh,
                    "error",
                    f"不可重试失败: {exc}",
                    detail={"error": str(exc)[:2000]},
                )
            else:
                logger.warning(
                    "任务 #%s 不可重试失败时状态已是 %s，跳过结算",
                    job_id,
                    getattr(fresh, "status", "missing"),
                )
        except Exception as exc:  # noqa: BLE001 任务失败不应让 worker 崩
            logger.exception("任务 #%s 失败", job_id)
            # 失败可能发生在 session 已被弄脏/事务已中断之后；先在干净事务里
            # 重新定位任务行再结算，否则 finalize_job 的查询/提交会连带失败，
            # 任务永远卡在 running。
            _rollback_after_handler_error(db, job_id)
            fresh = db.get(type(job), job_id)
            if fresh is not None and fresh.status == "running":
                # A first retryable attempt is queued again; only the terminal
                # attempt is an operational alert.
                queue.finalize_job(
                    db, fresh, JobFinalOutcome.FAILED, error=str(exc), retry=True, commit=True
                )
                _log(
                    db,
                    fresh,
                    "error",
                    f"任务失败: {exc}",
                    detail={"error": str(exc)[:2000]},
                )
            else:
                logger.warning(
                    "任务 #%s 失败时状态已是 %s，跳过结算",
                    job_id,
                    getattr(fresh, "status", "missing"),
                )
        else:
            if isinstance(outcome, JobOutcome) and not outcome.ok:
                message = outcome.message or outcome.code or "任务失败"
                if outcome.retry_after_seconds is not None:
                    retry_delay = outcome.retry_after_seconds
                elif outcome.retry is RetryClass.RISK_COOLDOWN:
                    retry_delay = int(settings.search_rate_limit_cooldown_seconds)
                else:
                    retry_delay = 60
                queue.finalize_job(
                    db,
                    job,
                    JobFinalOutcome.FAILED,
                    error=message,
                    retry=outcome.retry_allowed,
                    retry_delay_seconds=retry_delay,
                    outputs=outcome.outputs,
                    commit=True,
                )
                _log(
                    db,
                    job,
                    "error",
                    message,
                    detail={"code": outcome.code, "retry": str(outcome.retry)},
                )
            else:
                outputs = outcome.outputs if isinstance(outcome, JobOutcome) else None
                skip_reason = outcome.skip_reason if isinstance(outcome, JobOutcome) else ""
                queue.finalize_job(
                    db,
                    job,
                    JobFinalOutcome.SUCCEEDED,
                    outputs=outputs,
                    skip_reason=skip_reason,
                    commit=True,
                )
                _log(
                    db,
                    job,
                    "info",
                    f"任务完成 {job.job_type}"
                    + (f"（跳过：{skip_reason}）" if skip_reason else ""),
                )
        finally:
            _active_tokens.pop(job_id, None)
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
        return True
    finally:
        db.close()


def _rollback_after_handler_error(db, job_id: int) -> None:
    """handler 抛异常后先回滚到干净事务；回滚失败只记日志，仍继续尝试结算。"""
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 回滚失败也要尝试重新定位任务
        logger.warning("任务 #%s 失败后回滚 session 失败", job_id, exc_info=True)


async def _heartbeat_job(job_id: int) -> None:
    """Refresh job heartbeat while a handler is running, using its own session."""
    while True:
        await asyncio.sleep(30)
        db = SessionLocal()
        try:
            queue.heartbeat(db, job_id)
        except Exception:  # noqa: BLE001 心跳是增强项，数据库瞬断交给正式失败路径
            logger.warning("任务 #%s 心跳刷新失败", job_id, exc_info=True)
        finally:
            db.close()


async def _worker_loop(slot: int, lane: str = "", job_types: list[str] | None = None) -> None:
    """一条车道的槽位循环。

    ``lane`` / ``job_types`` 只影响**领什么**，不影响执行逻辑。两条车道各有自己的
    槽位计数，所以长任务（转录）跑满不会让短任务（采集/下载）领不到活。

    执行方式（internal / external）可以在系统设置里在线切换，所以带 ``lane`` 的
    循环每轮都重新解析一次领取范围；``job_types`` 只在没有 lane 的测试/兜底路径
    里直接使用。
    """
    idle_sleep = 2.0
    label = f"{lane or 'all'}#{slot}"
    while not _stop.is_set():
        try:
            effective_types = job_types
            if lane:
                db = SessionLocal()
                try:
                    effective_types = _lane_job_types(lane, db)
                finally:
                    db.close()
            did = await _run_one(effective_types)
        except Exception:  # noqa: BLE001 数据库瞬断等，歇一下重试
            logger.exception("worker 槽 %s 循环异常", label)
            did = False
        await asyncio.sleep(0 if did else idle_sleep)


async def _janitor() -> None:
    """周期回收卡死的 running 任务，并把中断的素材状态拉回真实值。

    ``reset_stale_running`` 只处理任务行；素材行上的 ``downloading/transcribing/analyzing``
    是 handler 在干活前写下的，worker 崩溃后没人复位 → 前端永远显示"下载中"。
    这里一并对账（见 services/asset_state）。
    """
    from app.services.asset_state import clear_success_error, reset_stale_assets
    from app.services.run_reconciler import reconcile_runs
    from app.services.storage_lifecycle import recover_pending_deletions

    while not _stop.is_set():
        db = SessionLocal()
        try:
            n = queue.reset_stale_running(db, older_than_minutes=30)
            if n:
                logger.info("回收卡死任务 %s 个", n)
            runs = reconcile_runs(db, older_than_minutes=30)
            if runs:
                logger.info("对账卡死运行记录 %s", runs)
            fixed = reset_stale_assets(db, older_than_minutes=30)
            if fixed:
                logger.info("复位中断的素材状态 %s", fixed)
            cleaned = clear_success_error(db)
            if cleaned:
                logger.info("清理成功素材上的残留错误 %s 条", cleaned)
            from app.services.knowledge_snapshot import purge_expired

            purge_expired(db)
            recovered = recover_pending_deletions(db)
            if recovered:
                logger.info("恢复中断的素材删除任务 %s 个", recovered)
            # 外部 agent 认领后失联的素材：还回队列，或用尽次数后落成可见 error /
            # 平台兜底。没有这一步，那条素材会永远显示「等待外部 Agent 处理」。
            from app.services.breakdown_claim import reconcile_claims

            claims = reconcile_claims(db)
            if any(claims.values()):
                logger.info(
                    "拆解租约回收 released=%s exhausted=%s fallback=%s",
                    claims["released"], claims["exhausted"], claims["fallback"],
                )
            # 视频理解同理：外派后失联的素材也必须有人回收，否则「等外部 Agent」
            # 会变成一条永久状态，用户既看不出问题也没有下一步按钮。
            from app.services.understanding_claim import (
                reconcile_claims as reconcile_understand,
            )

            uclaims = reconcile_understand(db)
            if any(uclaims.values()):
                logger.info(
                    "理解租约回收 released=%s exhausted=%s fallback=%s",
                    uclaims["released"], uclaims["exhausted"], uclaims["fallback"],
                )
            # 转录外移（本机 GPU agent）的租约回收：租约只有几分钟，不能等 30 分钟
            # 的 reset_stale_running。过期未续租的任务按 STALE 结算，重新回到队列。
            from app.services import external_transcribe

            expired_claims = external_transcribe.reclaim_expired_claims(db)
            if expired_claims:
                logger.info("回收过期外部转录租约 %s 个", expired_claims)
            from app.services.foundation import purge_old_task_logs

            # 无任务时也要留下存活证据：诊断页用最后心跳判断“worker 在但空闲”
            # 和“worker 根本没启动”，两者对用户是完全不同的处理动作。
            from datetime import datetime as _dt
            from app.models import SystemSetting as _Setting

            hb = db.get(_Setting, "worker_last_heartbeat")
            if hb is None:
                hb = _Setting(key="worker_last_heartbeat")
                db.add(hb)
            hb.value = _dt.utcnow().isoformat()
            db.commit()

            # 预算空出来后给存量未判类视频继续定档：下载/采集/同步事件只在当时评估一次，
            # 被在途预算挡下的候选不会再被任何事件碰到，必须靠周期回扫续上。
            # 与事件路径共用 process_gate.enqueue_process_jobs（同一套门控/预算/workflow）。
            try:
                from app.services.process_gate import replenish_process_jobs

                refilled = replenish_process_jobs(db)
                if refilled:
                    logger.info("存量分档回扫入队 %s 条", refilled)
            except Exception:  # noqa: BLE001 回扫失败不影响本轮其他回收
                logger.exception("存量分档回扫异常")
                db.rollback()

            logs, purged_events, purged_windows = purge_old_task_logs(db, older_than_days=30)
            if logs:
                logger.info(
                    "清理过期任务日志 %s 条、事件 %s 条、限流窗口 %s 条",
                    logs,
                    purged_events,
                    purged_windows,
                )
        except Exception:  # noqa: BLE001
            logger.exception("janitor 异常")
        finally:
            db.close()
        await asyncio.sleep(120)


async def _startup_reconcile() -> None:
    """启动时先对账一次：worker 重启往往正是上一次崩溃的现场，早复位早可见。"""
    from app.services.asset_state import clear_success_error, reset_stale_assets
    from app.services.run_reconciler import reconcile_runs
    from app.services.storage_lifecycle import recover_pending_deletions

    from app.services.legacy_llm_migration import bootstrap_legacy_llm

    claim = bootstrap_legacy_llm()
    if claim is not None:
        logger.info("旧模型配置：%s", claim.message)

    db = SessionLocal()
    try:
        # 启动时所有 running 行都不可能是本进程持有的（本进程刚起来），立即接管：
        # 刚崩溃的进程留下的心跳可能只有几秒前，按 30 分钟阈值要空转半小时。
        n = queue.reset_stale_running(db, older_than_minutes=30, reclaim_all=True)
        if n:
            logger.info("启动回收卡死任务 %s 个", n)
        runs = reconcile_runs(db, older_than_minutes=30)
        if runs:
            logger.info("启动对账卡死运行记录 %s", runs)
        fixed = reset_stale_assets(db, older_than_minutes=30)
        if fixed:
            logger.info("启动复位中断的素材状态 %s", fixed)
        cleaned = clear_success_error(db)
        if cleaned:
            logger.info("启动清理成功素材上的残留错误 %s 条", cleaned)
        recovered = recover_pending_deletions(db)
        if recovered:
            logger.info("启动恢复中断的素材删除任务 %s 个", recovered)
        from app.services.breakdown_claim import reconcile_claims
        from app.services.understanding_claim import (
            reconcile_claims as reconcile_understand,
        )

        claims = reconcile_claims(db)
        if any(claims.values()):
            logger.info(
                "启动拆解租约回收 released=%s exhausted=%s fallback=%s",
                claims["released"], claims["exhausted"], claims["fallback"],
            )
        uclaims = reconcile_understand(db)
        if any(uclaims.values()):
            logger.info(
                "启动理解租约回收 released=%s exhausted=%s fallback=%s",
                uclaims["released"], uclaims["exhausted"], uclaims["fallback"],
            )
        from app.models import SystemSetting

        hb = db.get(SystemSetting, "worker_last_heartbeat")
        if hb is None:
            hb = SystemSetting(key="worker_last_heartbeat")
            db.add(hb)
        hb.value = datetime.utcnow().isoformat()
        db.commit()
    except Exception:  # noqa: BLE001 启动对账失败不应阻止 worker 起来
        logger.exception("启动对账异常")
    finally:
        db.close()


#: 两条车道在**没有任何配置**时的默认槽位数。
_DEFAULT_HEAVY_SLOTS = 1
_DEFAULT_LIGHT_SLOTS = 3


def lane_slots() -> tuple[int, int]:
    """解析出 (长任务槽位, 短任务槽位)。

    优先级：
      1. 两条车道各自显式配置（新部署应该用这个）；
      2. 只配了一条 → 那条用配置值，另一条用默认值；
      3. 一条都没配但配了旧的 ``worker_concurrency`` → 按 1:2 分摊（至少各 1）。
         这是为了老部署脚本不失效：``PLATFORM_WORKER_CONCURRENCY=4`` 拿到
         (1, 3)，合计仍是 4 个槽，行为不会比升级前更差。
      4. 什么都没有 → (1, 3)。

    绝不把任何一条车道解析成 0：那等于静默停掉一整类任务，而且不会有任何报错，
    只会表现为「点了没反应」——正是这套改动要消灭的现象。
    """
    heavy = settings.worker_heavy_slots
    light = settings.worker_light_slots
    legacy = settings.worker_concurrency

    if heavy is None and light is None and legacy is not None:
        total = max(2, int(legacy))
        heavy = 1
        light = total - heavy
    if heavy is None:
        heavy = _DEFAULT_HEAVY_SLOTS
    if light is None:
        light = _DEFAULT_LIGHT_SLOTS
    return max(1, int(heavy)), max(1, int(light))


def _heavy_slots() -> int:
    return lane_slots()[0]


def _light_slots() -> int:
    return lane_slots()[1]


def _lane_job_types(lane: str, db=None) -> list[str]:
    """该车道当前实际领取的任务类型。

    执行方式为 ``external`` 时转录由带 GPU 的外部 agent 认领
    （``/api/agent/transcribe/*``），worker 不再领 ``transcribe``，否则 NAS CPU
    又会接着跑重转录。传 ``db`` 时读取设置页保存的执行方式（缺失回退环境变量
    ``PLATFORM_TRANSCRIBE_EXECUTOR``）；不传时只看环境变量，便于无数据库上下文的单测。
    """
    from app.services import external_transcribe

    types = list(job_types_for_lane(lane, HANDLERS))
    if "transcribe" in types and external_transcribe.is_external_executor(db):
        types = [t for t in types if t != "transcribe"]
    return types


def _start_lane_loops() -> list[asyncio.Task]:
    """按车道起槽位，返回已经 create_task 的循环（由 main 负责收尾）。

    单独抽成函数是为了能在测试里直接调：断言「长任务占满时短任务仍能领到活」需要
    真的起这两组循环，而不是只验配置数字。
    """
    tasks: list[asyncio.Task] = []
    for lane, slots in ((LANE_HEAVY, _heavy_slots()), (LANE_LIGHT, _light_slots())):
        types = _lane_job_types(lane)
        if not types:
            continue
        for i in range(slots):
            tasks.append(asyncio.create_task(_worker_loop(i, lane, types)))
    return tasks


async def main() -> None:
    tasks = _start_lane_loops()
    from app.services import external_transcribe

    db = SessionLocal()
    try:
        heavy_types = _lane_job_types(LANE_HEAVY, db)
        light_types = _lane_job_types(LANE_LIGHT, db)
        external = external_transcribe.is_external_executor(db)
    except Exception:  # noqa: BLE001 启动日志读设置失败不应阻止 worker 起来
        logger.warning("读取转录执行方式失败，日志按环境变量默认值显示", exc_info=True)
        heavy_types = _lane_job_types(LANE_HEAVY)
        light_types = _lane_job_types(LANE_LIGHT)
        external = external_transcribe.is_external_executor()
    finally:
        db.close()
    logger.info(
        "worker 启动，车道：长任务 %s 槽（%s），短任务 %s 槽（%s）",
        _heavy_slots(),
        ", ".join(sorted(heavy_types)),
        _light_slots(),
        ", ".join(sorted(light_types)),
    )
    if external:
        logger.info("转录执行方式：external（worker 不领取 transcribe，由本机 GPU agent 认领）")
    else:
        logger.info("转录执行方式：internal（worker 自己领取 transcribe）")
    await _startup_reconcile()

    loop = asyncio.get_running_loop()
    registered = 0
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop.set)
            registered += 1
        except NotImplementedError:
            # Windows 的 ProactorEventLoop 不支持 add_signal_handler。以前这里静默
            # pass，结果 _stop 永远等不到 → 桌面版上 worker 关不掉，只能杀进程（然后
            # 留下"卡在 running"的任务）。改用 signal.signal 注册同步处理器，把停止
            # 事件塞回事件循环线程。
            try:
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(_stop.set))
                registered += 1
            except (ValueError, OSError):
                # 非主线程注册信号会被拒；桌面版由启动器在主线程拉起，正常能成功。
                pass

    if registered == 0:
        # 一个都没注册上（理论上不该发生）。至少保证 KeyboardInterrupt 能收尾，
        # 而不是让进程只能被强杀。
        logger.warning("未能注册任何停止信号，Ctrl+C 可能无法优雅退出")

    tasks.append(asyncio.create_task(_janitor()))
    await _stop.wait()
    logger.info("收到停止信号，等待当前任务结束…")
    # 第一步：给正在跑的任务发协作取消令牌（handler 里的 run_tool 会杀掉子进程并
    # 抛 CancelledError，任务随即放回队列），最多等宽限期。
    for token in list(_active_tokens.values()):
        token.cancel("worker 停止")
    deadline = loop.time() + _SHUTDOWN_GRACE_SECONDS
    while _active_tokens and loop.time() < deadline:
        await asyncio.sleep(0.1)
    # 第二步：宽限期后还没结束的（卡在纯 Python/网络等待）强制 cancel；它们
    # 早已在 except CancelledError 里把任务放回队列，最差也由下次启动回收接管。
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
