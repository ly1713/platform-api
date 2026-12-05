"""sync_run 记录全量补下载的条数

「全量」从「刷新已有内容的标题」变成「该来源名下所有视频都下载到本地」之后，
一次全量同步干了多少活不再只有 ``added``/``updated`` 两个数字能说明：补排进下载
队列的条数必须自己能看见，否则界面上「全量同步完成：新增 0 条」看起来像什么都没做。

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-05 16:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0038"
down_revision: Union[str, Sequence[str], None] = "0037"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("sync_run") as batch:
        batch.add_column(
            sa.Column("queued", sa.Integer(), nullable=False, server_default="0")
        )


def downgrade() -> None:  # noqa: D103
    with op.batch_alter_table("sync_run") as batch:
        batch.drop_column("queued")
