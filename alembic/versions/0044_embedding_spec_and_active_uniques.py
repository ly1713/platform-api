"""嵌入规格（EmbeddingSpec）+ 活动运行唯一约束

1. ``asset_embedding`` 增加 ``embedding_spec`` 外键：向量空间的身份是
   ``(provider_id, model_key, dimensions)``，而不是仅有 ``model_key``。同名模型
   换了维度或供应商后，旧向量不再混用。迁移只回填元数据（spec 引用），不重算
   向量；旧行 spec 为空视为未索引。

2. ``pipeline_step.job_id`` 非空时唯一：一个队列任务不能同时被两个步骤持有。

3. ``sync_run`` 同一订阅活动（running）唯一：并发触发不会出现两条 running。

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-18 18:00:00.000000
"""

from datetime import datetime
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0044"
down_revision: Union[str, Sequence[str], None] = "0043"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _backfill_embedding_specs(bind) -> None:
    rows = bind.execute(
        sa.text("SELECT DISTINCT provider_id, model_key, dim FROM asset_embedding")
    ).fetchall()
    now = datetime.utcnow()
    spec_ids: dict[tuple, int] = {}
    for provider_id, model_key, dim in rows:
        if provider_id is None:
            cond = "provider_id IS NULL"
            params = {"model_key": model_key, "dimensions": dim}
        else:
            cond = "provider_id = :provider_id"
            params = {
                "provider_id": provider_id,
                "model_key": model_key,
                "dimensions": dim,
            }
        existing = bind.execute(
            sa.text(
                f"SELECT id FROM embedding_spec WHERE {cond} "
                "AND model_key = :model_key AND dimensions = :dimensions"
            ),
            params,
        ).fetchone()
        if existing is not None:
            spec_ids[(provider_id, model_key, dim)] = int(existing[0])
            continue
        bind.execute(
            sa.text(
                "INSERT INTO embedding_spec "
                "(provider_id, model_key, dimensions, created_at) "
                "VALUES (:provider_id, :model_key, :dimensions, :created_at)"
            ),
            {
                "provider_id": provider_id,
                "model_key": model_key,
                "dimensions": dim,
                "created_at": now,
            },
        )
        new_id = bind.execute(
            sa.text(
                f"SELECT id FROM embedding_spec WHERE {cond} "
                "AND model_key = :model_key AND dimensions = :dimensions"
            ),
            params,
        ).scalar()
        spec_ids[(provider_id, model_key, dim)] = int(new_id)
    for (provider_id, model_key, dim), spec_id in spec_ids.items():
        if provider_id is None:
            cond = "provider_id IS NULL"
            params = {"spec_id": spec_id, "model_key": model_key, "dimensions": dim}
        else:
            cond = "provider_id = :provider_id"
            params = {
                "spec_id": spec_id,
                "provider_id": provider_id,
                "model_key": model_key,
                "dimensions": dim,
            }
        bind.execute(
            sa.text(
                f"UPDATE asset_embedding SET spec_id = :spec_id WHERE {cond} "
                "AND model_key = :model_key AND dim = :dimensions"
            ),
            params,
        )


def _dedupe_pipeline_step_jobs(bind) -> None:
    bind.execute(
        sa.text(
            """
            UPDATE pipeline_step SET job_id = NULL
            WHERE job_id IS NOT NULL AND id NOT IN (
                SELECT MAX(id) FROM pipeline_step
                WHERE job_id IS NOT NULL
                GROUP BY job_id
            )
            """
        )
    )


def _dedupe_active_sync_runs(bind) -> None:
    now = datetime.utcnow()
    bind.execute(
        sa.text(
            """
            UPDATE sync_run
            SET status = 'error',
                error = :error,
                finished_at = :now,
                heartbeat_at = NULL
            WHERE status = 'running' AND id NOT IN (
                SELECT MAX(id) FROM sync_run
                WHERE status = 'running'
                GROUP BY subscription_id
            )
            """
        ),
        {"error": "迁移归并：同一订阅存在重复的运行中同步", "now": now},
    )


def upgrade() -> None:
    bind = op.get_bind()

    op.create_table(
        "embedding_spec",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=True),
        sa.Column("model_key", sa.String(length=200), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["provider_id"], ["ai_provider.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider_id", "model_key", "dimensions", name="uq_embedding_spec_identity"
        ),
    )

    with op.batch_alter_table("asset_embedding") as batch:
        batch.add_column(sa.Column("spec_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_asset_embedding_spec_id",
            "embedding_spec",
            ["spec_id"],
            ["id"],
            ondelete="CASCADE",
        )
    _backfill_embedding_specs(bind)

    with op.batch_alter_table("asset_embedding") as batch:
        batch.drop_constraint("uq_asset_embedding_asset_model", type_="unique")
        batch.create_unique_constraint(
            "uq_asset_embedding_asset_spec", ["asset_id", "spec_id"]
        )
    op.drop_index("ix_asset_embedding_model_dim", table_name="asset_embedding")
    op.create_index(
        "ix_asset_embedding_spec_dim",
        "asset_embedding",
        ["spec_id", "dim"],
    )

    _dedupe_pipeline_step_jobs(bind)
    op.create_index(
        "uq_pipeline_step_job_id",
        "pipeline_step",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text("job_id IS NOT NULL"),
        sqlite_where=sa.text("job_id IS NOT NULL"),
    )

    _dedupe_active_sync_runs(bind)
    op.create_index(
        "uq_sync_run_active_subscription",
        "sync_run",
        ["subscription_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
        sqlite_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_index("uq_sync_run_active_subscription", table_name="sync_run")
    op.drop_index("uq_pipeline_step_job_id", table_name="pipeline_step")

    op.drop_index("ix_asset_embedding_spec_dim", table_name="asset_embedding")
    op.create_index(
        "ix_asset_embedding_model_dim",
        "asset_embedding",
        ["model_key", "dim"],
    )
    # 同一 (asset_id, model_key) 在升级后可能有多条不同规格的向量；回退旧唯一键
    # 之前只保留最新一条，避免 downgrade 撞唯一约束。
    bind.execute(
        sa.text(
            """
            DELETE FROM asset_embedding
            WHERE id NOT IN (
                SELECT MAX(id) FROM asset_embedding
                GROUP BY asset_id, model_key
            )
            """
        )
    )
    with op.batch_alter_table("asset_embedding") as batch:
        batch.drop_constraint("uq_asset_embedding_asset_spec", type_="unique")
        batch.drop_constraint("fk_asset_embedding_spec_id", type_="foreignkey")
        batch.drop_column("spec_id")
        batch.create_unique_constraint(
            "uq_asset_embedding_asset_model", ["asset_id", "model_key"]
        )
    op.drop_table("embedding_spec")
