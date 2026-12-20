"""知识库一次性配对码。"""

import sqlalchemy as sa

from alembic import op

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "knowledge_pair",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime()),
        sa.Column("key_id", sa.Integer()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_knowledge_pair_expires_at", "knowledge_pair", ["expires_at"])


def downgrade():
    op.drop_index("ix_knowledge_pair_expires_at", table_name="knowledge_pair")
    op.drop_table("knowledge_pair")
