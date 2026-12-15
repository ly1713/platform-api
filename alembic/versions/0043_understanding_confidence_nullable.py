"""视频理解置信度允许为空（外部回传未知 ≠ 0）

外部 agent 回传理解结果时不一定给出自评置信度。之前的列 NOT NULL DEFAULT 0
把「没给」写成 0，拆解据此在提示词里注入「置信度 0.00，画面结论可能不准」，
把未知当成极低置信。改为可空：有值存 0-1，没有存 NULL。

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-17 13:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0043"
down_revision: Union[str, Sequence[str], None] = "0042"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("video_understanding") as batch:
        batch.alter_column(
            "understanding_confidence",
            existing_type=sa.Float(),
            nullable=True,
            server_default=None,
        )


def downgrade() -> None:
    op.execute(
        "UPDATE video_understanding SET understanding_confidence = 0 "
        "WHERE understanding_confidence IS NULL"
    )
    with op.batch_alter_table("video_understanding") as batch:
        batch.alter_column(
            "understanding_confidence",
            existing_type=sa.Float(),
            nullable=False,
            server_default="0",
        )
