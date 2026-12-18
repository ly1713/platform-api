"""历史空转录素材回填为 no_speech

旧逻辑把「有音轨但整段被 VAD 滤光、没有产出任何文字」的素材记成
``transcribe_status='done'`` + ``transcript.full_text=''``。这类素材的内容事实是
「无人声」，不是「转录成功但没有文字」；新版本新增 ``no_speech`` 状态统一表达。
这里把已有历史行回填，避免升级后列表里仍混着旧的空 done。

只改「状态 done 且已有转录行但文本为空」的素材：没有转录行的历史数据不动，
避免把未完成转录的素材误标成无人声。

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-19 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0046"
down_revision: Union[str, Sequence[str], None] = "0045"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT asset_id, full_text FROM transcript")).fetchall()
    # 用 Python 的 strip() 与运行时判定保持一致：SQL 的 TRIM 在 SQLite/PostgreSQL
    # 默认都不去掉换行符，会漏掉只有换行的空转录。
    empty_asset_ids = [
        int(asset_id) for asset_id, full_text in rows if not (full_text or "").strip()
    ]
    for start in range(0, len(empty_asset_ids), 500):
        chunk = empty_asset_ids[start : start + 500]
        placeholders = ", ".join(f":id{i}" for i in range(len(chunk)))
        params = {f"id{i}": value for i, value in enumerate(chunk)}
        bind.execute(
            sa.text(
                f"UPDATE media_asset SET transcribe_status = 'no_speech', error = '' "
                f"WHERE transcribe_status = 'done' AND id IN ({placeholders})"
            ),
            params,
        )


def downgrade() -> None:
    # 旧版本不认识 no_speech；回退时把无人声素材还原成旧的空 done 状态。
    op.execute(
        """
        UPDATE media_asset
        SET transcribe_status = 'done'
        WHERE transcribe_status = 'no_speech'
        """
    )
