"""搜索风控底座：跨进程共享令牌桶 + single-flight 占位

搜索请求需要跨 API / worker 进程共享预算与并发占位，不能只靠进程内桶。
本迁移新增两张小表：

1. ``rate_limit_bucket``：按 key（平台全局桶、平台+账号桶）存令牌数与更新时间。
2. ``search_inflight``：同一搜索缓存 key 同时只允许一个进程打上游。

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-19 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0045"
down_revision: Union[str, Sequence[str], None] = "0044"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_bucket",
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column("tokens", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_table(
        "search_inflight",
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column("owner", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def downgrade() -> None:
    op.drop_table("search_inflight")
    op.drop_table("rate_limit_bucket")
