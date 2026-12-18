"""知识库增量导出批次和只读快照。"""

import sqlalchemy as sa

from alembic import op

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "knowledge_export",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("token", sa.String(32), nullable=False, unique=True),
        sa.Column("base_token", sa.String(32)),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("ceiling", sa.BigInteger(), nullable=False),
        sa.Column("cursor", sa.BigInteger(), nullable=False),
        sa.Column("scanned", sa.Integer(), nullable=False),
        sa.Column("changed", sa.Integer(), nullable=False),
        sa.Column("failed", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer()),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("owner", "request_id"),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_knowledge_export_expires_at", "knowledge_export", ["expires_at"]
    )
    op.create_table(
        "knowledge_entry",
        sa.Column(
            "export_id",
            sa.Integer(),
            sa.ForeignKey("knowledge_export.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("asset_id", sa.BigInteger(), primary_key=True),
        sa.Column("sha256", sa.String(64)),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("metrics", sa.JSON()),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("body", sa.LargeBinary()),
    )


def downgrade():
    op.drop_table("knowledge_entry")
    op.drop_table("knowledge_export")
