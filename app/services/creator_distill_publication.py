"""博主蒸馏报告的知识库发布映射。

知识库协议要求条目标识稳定且不复用：同一博主重跑蒸馏不能让接收端看到一条
「新资料」，否则增量导入会重复建文档。因此这里把 ``(平台, 作者键, 轨道)`` 映射为
一行 :class:`CreatorDistillPublication`，其自增 ``id`` 组成稳定条目
``distill{id}``；真正内容永远取 ``latest_run_id`` 指向的最新完成运行。

两个入口共用本模块：

- 蒸馏 finalize 时调用 :func:`record_publication`，当次事务内登记；
- 知识库导出创建快照时调用 :func:`sync_publications`，把迁移前已完成、尚未登记
  的 run 补登记（并刷新每个博主的最新 run）。
"""

from __future__ import annotations

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.core.db_ops import upsert
from app.models import CreatorDistillPublication, CreatorDistillRun, utcnow


def distill_kb_ready(db: Session) -> bool:
    """当前库是否已有蒸馏发布表（兼容测试里停在 0048 等旧版本的库）。

    必须复用 session 当前连接而不是 ``inspect(db.get_bind())``：后者会另取
    连接，在 SQLite StaticPool / 单连接测试场景下归还连接会回滚当前未提交事务。
    """
    try:
        inspector = inspect(db.connection())
        return inspector.has_table("creator_distill_run") and inspector.has_table(
            "creator_distill_publication"
        )
    except Exception:
        return False


def _has_report(run: CreatorDistillRun) -> bool:
    return run.status == "done" and isinstance(run.report, dict) and bool(run.report)


def record_publication(db: Session, run: CreatorDistillRun) -> None:
    """登记/推进一个已完成 run 的发布记录（不 commit，调用方提交事务）。"""
    if not _has_report(run):
        return
    existing = db.scalar(
        select(CreatorDistillPublication).where(
            CreatorDistillPublication.platform == run.platform,
            CreatorDistillPublication.author_id == run.author_id,
            CreatorDistillPublication.track == run.track,
        )
    )
    if existing is not None and existing.latest_run_id is not None:
        if existing.latest_run_id == run.id:
            return
        if run.id < existing.latest_run_id:
            return
    now = utcnow()
    values = {
        "platform": run.platform,
        "author_id": run.author_id,
        "author_name": run.author_name or "",
        "track": run.track,
        "latest_run_id": run.id,
        "created_at": existing.created_at if existing is not None else now,
        "updated_at": now,
    }
    update_cols = ["latest_run_id", "updated_at"]
    if run.author_name:
        update_cols.append("author_name")
    upsert(
        db,
        CreatorDistillPublication,
        values,
        conflict_on=["platform", "author_id", "track"],
        update=update_cols,
    )


def sync_publications(db: Session) -> None:
    """把所有已完成 run 的最新报告补登记到发布映射（不 commit）。"""
    if not distill_kb_ready(db):
        return
    latest: dict[tuple[str, str, str], CreatorDistillRun] = {}
    for run in db.scalars(
        select(CreatorDistillRun)
        .where(CreatorDistillRun.status == "done")
        .order_by(CreatorDistillRun.id.asc())
    ):
        if not _has_report(run):
            continue
        key = (run.platform, run.author_id, run.track)
        prior = latest.get(key)
        if prior is None or run.id > prior.id:
            latest[key] = run
    for run in latest.values():
        record_publication(db, run)
    db.flush()
