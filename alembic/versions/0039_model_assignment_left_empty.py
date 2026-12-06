"""model_assignment 记住「用户显式留空」

四个工作槽位目前都允许留空。留空的本意是「这一步不运行」，但库里留空只表现为
``primary_model_id`` 为空，和「从来没配过」长得一模一样。于是自动推荐与星算自动
配置会把用户明确不要的模型重新填回去——用户的选择被后台任务悄悄推翻了。

``left_empty`` 把这份选择本身落库。它只回答「用户是否点过留空」，不参与
``ready`` 判定（能不能留空是静态属性，见 ``model_access_service``）。

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-06 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0039"
down_revision: Union[str, Sequence[str], None] = "0038"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("model_assignment") as batch:
        batch.add_column(
            sa.Column("left_empty", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:  # noqa: D103
    with op.batch_alter_table("model_assignment") as batch:
        batch.drop_column("left_empty")
