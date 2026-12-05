"""理解执行方：步骤跳过原因 + 认领租约表 + 产出方

P0 只用到 ``pipeline_step.skip_reason`` 一列；同一条迁移里把认领相关的对象一次建好，
是因为它们同属「视频理解从无线程池独占变成可外派」这一件事，拆成两条迁移会让
``alembic upgrade`` 的中间态出现「有原因码但没地方记认领」的半成品。

``pipeline_step.status`` 新增的 ``external`` 取值不需要迁移：它是字符串列，已有
``skipped`` 就在同一个 24 字符列里，长度也够。

``understanding_claim`` 的形状对齐 ``breakdown_claim``（0035），差别只在名字——两张表
装的是同一种东西（谁认领了、租约到什么时候、被认领过几次），写法不一致只会让人以为
它们有语义差别。

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-05 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0037"
down_revision: Union[str, Sequence[str], None] = "0036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("pipeline_step") as batch:
        batch.add_column(
            sa.Column("skip_reason", sa.String(length=64), nullable=False, server_default="")
        )

    with op.batch_alter_table("video_understanding") as batch:
        batch.add_column(
            sa.Column("produced_by", sa.String(length=64), nullable=False, server_default="")
        )
        batch.add_column(
            sa.Column("contract_version", sa.String(length=32), nullable=False, server_default="")
        )

    op.create_table(
        "understanding_claim",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("agent_name", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("lease_token", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("claimed_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("lease_until", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["asset_id"], ["media_asset.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    # 一素材一租约：让「两个 agent 同时认领」由数据库裁决，而不是靠应用层看谁先读到。
    op.create_index("ix_understanding_claim_asset_id", "understanding_claim", ["asset_id"], unique=True)
    op.create_index("ix_understanding_claim_lease_until", "understanding_claim", ["lease_until"])


def downgrade() -> None:  # noqa: D103
    op.drop_index("ix_understanding_claim_lease_until", table_name="understanding_claim")
    op.drop_index("ix_understanding_claim_asset_id", table_name="understanding_claim")
    op.drop_table("understanding_claim")
    with op.batch_alter_table("video_understanding") as batch:
        batch.drop_column("contract_version")
        batch.drop_column("produced_by")
    with op.batch_alter_table("pipeline_step") as batch:
        batch.drop_column("skip_reason")
