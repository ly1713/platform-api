"""博主蒸馏：知识库发布映射表（稳定条目标识 ``distill{id}``）。"""

import sqlalchemy as sa

from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "creator_distill_publication",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("platform", sa.String(32), nullable=False),
        sa.Column("author_id", sa.String(128), nullable=False),
        sa.Column("author_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("track", sa.String(16), nullable=False),
        sa.Column("latest_run_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "platform",
            "author_id",
            "track",
            name="uq_creator_distill_publication_key",
        ),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_creator_distill_publication_latest_run_id",
        "creator_distill_publication",
        ["latest_run_id"],
    )


def downgrade():
    op.drop_index(
        "ix_creator_distill_publication_latest_run_id",
        table_name="creator_distill_publication",
    )
    op.drop_table("creator_distill_publication")
