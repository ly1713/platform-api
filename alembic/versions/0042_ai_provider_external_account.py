"""星算供应商按外部账号身份唯一

星算接入以前按 base_url 认领供应商：用户自建的 custom 供应商恰好用了同一个地址
时会被接管（密钥被覆盖、模型被删）；多个星算账号也互相覆盖。改为给
``ai_provider`` 增加 ``external_account_id``（星算登录邮箱归一化），并加部分唯一
索引：``preset_key = 'xingsuan' AND external_account_id <> ''``。历史星算行身份
为空，不参与约束；下次登录时由 provision 唯一认领并回填。

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-17 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0042"
down_revision: Union[str, Sequence[str], None] = "0041"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WHERE = "preset_key = 'xingsuan' AND external_account_id <> ''"


def upgrade() -> None:
    op.add_column(
        "ai_provider",
        sa.Column(
            "external_account_id",
            sa.String(length=255),
            nullable=False,
            server_default="",
        ),
    )
    op.create_index(
        "uq_ai_provider_xingsuan_external_account",
        "ai_provider",
        ["external_account_id"],
        unique=True,
        postgresql_where=sa.text(_WHERE),
        sqlite_where=sa.text(_WHERE),
    )


def downgrade() -> None:
    op.drop_index("uq_ai_provider_xingsuan_external_account", table_name="ai_provider")
    op.drop_column("ai_provider", "external_account_id")
