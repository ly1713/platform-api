"""任务/工作流/告警的业务身份约束

三个长期靠「应用层自觉」维持、并发下会破的约束，改为数据库层唯一索引：

1. ``pipeline_run(asset_id, kind)`` 活动运行唯一（waiting/queued/running）。
   并发登记工作流时两个请求都查到「没有活动 run」再各插一条，于是同一条素材
   出现两条并行加工链，甚至两个步骤共享同一个 dedup job（job_id 撞车，步骤
   永远停在 queued）。迁移前先把已有重复活动 run 归并：保留最新一条，其余标
   cancelled。

2. ``alert`` 增加业务归属列 ``entity_type``/``entity_id``，并把旧告警按
   ``job-failed:{job_id}`` / ``job-stale:{job_id}`` 回填为 ``("job", job_id)``。
   新告警按 ``(kind, entity_type, entity_id)`` 归并：同一条素材的多次失败只亮
   一条，成功一次整组消除；不会因为换了 job id 就永远是「新告警」。

3. 活动告警的业务键唯一（active/acknowledged，且 entity_type 非空）。关闭后
   同一业务键再次发生会重新打开同一条（``dedup_key`` 全局唯一 + upsert）。

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-17 10:00:00.000000
"""

from datetime import datetime
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0041"
down_revision: Union[str, Sequence[str], None] = "0040"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ACTIVE_RUNS = "('waiting', 'queued', 'running')"


def _dedupe_active_pipeline_runs(bind) -> None:
    groups = bind.execute(
        sa.text(
            f"""
            SELECT asset_id, kind FROM pipeline_run
            WHERE status IN {_ACTIVE_RUNS}
            GROUP BY asset_id, kind
            HAVING COUNT(*) > 1
            """
        )
    ).fetchall()
    now = datetime.utcnow()
    for asset_id, kind in groups:
        ids = [
            int(row[0])
            for row in bind.execute(
                sa.text(
                    f"""
                    SELECT id FROM pipeline_run
                    WHERE asset_id = :asset_id AND kind = :kind
                      AND status IN {_ACTIVE_RUNS}
                    ORDER BY id
                    """
                ),
                {"asset_id": asset_id, "kind": kind},
            ).fetchall()
        ]
        for old_id in ids[:-1]:
            bind.execute(
                sa.text(
                    """
                    UPDATE pipeline_run
                    SET status = 'cancelled',
                        error = :error,
                        finished_at = :finished_at
                    WHERE id = :id
                    """
                ),
                {
                    "error": "迁移归并：同一素材存在重复的活动运行",
                    "finished_at": now,
                    "id": old_id,
                },
            )


def _backfill_alert_entities(bind) -> None:
    for prefix, kind in (("job-failed:", "job_failed"), ("job-stale:", "job_stale")):
        bind.execute(
            sa.text(
                """
                UPDATE alert
                SET entity_type = 'job',
                    entity_id = substr(dedup_key, :start),
                    dedup_key = :kind || ':job:' || substr(dedup_key, :start)
                WHERE dedup_key LIKE :pattern
                """
            ),
            {"start": len(prefix) + 1, "kind": kind, "pattern": prefix + "%"},
        )
    # 防御性去重：同一业务键若已有多条未关闭告警，保留最新一条，其余关闭。
    groups = bind.execute(
        sa.text(
            """
            SELECT kind, entity_type, entity_id FROM alert
            WHERE status IN ('active', 'acknowledged') AND entity_type IS NOT NULL
            GROUP BY kind, entity_type, entity_id
            HAVING COUNT(*) > 1
            """
        )
    ).fetchall()
    now = datetime.utcnow()
    for kind, entity_type, entity_id in groups:
        ids = [
            int(row[0])
            for row in bind.execute(
                sa.text(
                    """
                    SELECT id FROM alert
                    WHERE kind = :kind AND entity_type = :entity_type
                      AND entity_id = :entity_id
                      AND status IN ('active', 'acknowledged')
                    ORDER BY id
                    """
                ),
                {"kind": kind, "entity_type": entity_type, "entity_id": entity_id},
            ).fetchall()
        ]
        for old_id in ids[:-1]:
            bind.execute(
                sa.text(
                    "UPDATE alert SET status = 'resolved', resolved_at = :now WHERE id = :id"
                ),
                {"now": now, "id": old_id},
            )


def upgrade() -> None:
    bind = op.get_bind()
    _dedupe_active_pipeline_runs(bind)
    op.create_index(
        "uq_pipeline_run_active_asset_kind",
        "pipeline_run",
        ["asset_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status IN ('waiting', 'queued', 'running')"),
        sqlite_where=sa.text("status IN ('waiting', 'queued', 'running')"),
    )

    op.add_column("alert", sa.Column("entity_type", sa.String(length=32), nullable=True))
    op.add_column("alert", sa.Column("entity_id", sa.String(length=64), nullable=True))
    op.create_index("ix_alert_entity_type", "alert", ["entity_type"])
    _backfill_alert_entities(bind)
    op.create_index(
        "uq_alert_active_business_key",
        "alert",
        ["kind", "entity_type", "entity_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('active', 'acknowledged') AND entity_type IS NOT NULL"
        ),
        sqlite_where=sa.text(
            "status IN ('active', 'acknowledged') AND entity_type IS NOT NULL"
        ),
    )


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_index("uq_alert_active_business_key", table_name="alert")
    bind.execute(
        sa.text(
            """
            UPDATE alert
            SET dedup_key = 'job-failed:' || entity_id
            WHERE entity_type = 'job' AND kind = 'job_failed'
              AND dedup_key LIKE 'job_failed:job:%'
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE alert
            SET dedup_key = 'job-stale:' || entity_id
            WHERE entity_type = 'job' AND kind = 'job_stale'
              AND dedup_key LIKE 'job_stale:job:%'
            """
        )
    )
    op.drop_index("ix_alert_entity_type", table_name="alert")
    op.drop_column("alert", "entity_id")
    op.drop_column("alert", "entity_type")
    op.drop_index("uq_pipeline_run_active_asset_kind", table_name="pipeline_run")
