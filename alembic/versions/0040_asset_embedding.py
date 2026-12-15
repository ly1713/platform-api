"""asset_embedding：素材文字向量表（语义检索）

为什么需要这张表：嵌入模型（``qwen3-embedding-8b`` 之类）能把素材的标题与转录
变成向量，让素材库支持「按意思找」而不是「按字面匹配标题」。平台此前只在能力
表里给这类型号贴了「非对话模型」的标签，没有任何地方真的调用过它们。

为什么不用 pgvector：本项目同时跑 PostgreSQL（NAS 生产）与 SQLite（桌面版）。
pgvector 要单独装扩展、sqlite-vec 是第三方动态库，没有一种方案能同时满足两条
后端。在实测 9266 条素材这个量级上，向量存二进制 + numpy 暴力算余弦是毫秒级，
引入扩展换来的性能在这个规模上换不到体感，却会立刻制造「桌面版用不了」的分裂。

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-07 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0040"
down_revision: Union[str, Sequence[str], None] = "0039"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "asset_embedding",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        # 产出向量的型号。换模型必须重建：不同模型的向量空间不可比。
        sa.Column("model_key", sa.String(length=200), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=True),
        sa.Column("dim", sa.Integer(), nullable=False),
        # float32 小端序拼接的原始字节。
        sa.Column("vector", sa.LargeBinary(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("source_text_chars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["asset_id"], ["media_asset.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["ai_provider.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_id", "model_key", name="uq_asset_embedding_asset_model"),
    )
    op.create_index("ix_asset_embedding_asset_id", "asset_embedding", ["asset_id"])
    op.create_index("ix_asset_embedding_model_dim", "asset_embedding", ["model_key", "dim"])


def downgrade() -> None:  # noqa: D103
    op.drop_index("ix_asset_embedding_model_dim", table_name="asset_embedding")
    op.drop_index("ix_asset_embedding_asset_id", table_name="asset_embedding")
    op.drop_table("asset_embedding")
