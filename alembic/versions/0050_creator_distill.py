"""博主蒸馏：运行表 + 视频工艺分析 + 视频卡片 + 文章卡片。"""

import sqlalchemy as sa

from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "creator_distill_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("platform", sa.String(32), nullable=False),
        sa.Column("author_id", sa.String(128), nullable=False),
        sa.Column("author_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("track", sa.String(16), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="waiting"),
        sa.Column("stage", sa.String(32), nullable=False, server_default=""),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("corpus", sa.JSON(), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=False),
        sa.Column("report", sa.JSON(), nullable=True),
        sa.Column("validation", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("contract_version", sa.String(32), nullable=False, server_default=""),
        sa.Column("produced_by", sa.String(32), nullable=False, server_default="platform"),
        sa.Column("corpus_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("parent_run_id", sa.Integer(), nullable=True),
        sa.Column("prior_snapshot", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_creator_distill_run_platform", "creator_distill_run", ["platform"])
    op.create_index("ix_creator_distill_run_status", "creator_distill_run", ["status"])
    op.create_index("ix_creator_distill_run_corpus_hash", "creator_distill_run", ["corpus_hash"])
    op.create_index(
        "uq_creator_distill_active",
        "creator_distill_run",
        ["platform", "author_id", "track"],
        unique=True,
        postgresql_where=sa.text("status IN ('waiting', 'queued', 'running')"),
        sqlite_where=sa.text("status IN ('waiting', 'queued', 'running')"),
    )
    op.create_index(
        "ix_creator_distill_run_lookup",
        "creator_distill_run",
        ["platform", "author_id", "track", "created_at"],
    )

    op.create_table(
        "video_craft_analysis",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("content_id", sa.Integer(), nullable=False),
        sa.Column("contract_version", sa.String(32), nullable=False, server_default=""),
        sa.Column("source_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("measurements", sa.JSON(), nullable=False),
        sa.Column("craft", sa.JSON(), nullable=False),
        sa.Column("shot_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_sec", sa.Float(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("routing", sa.JSON(), nullable=False),
        sa.Column("produced_by", sa.String(32), nullable=False, server_default="platform"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_video_craft_analysis_content_id", "video_craft_analysis", ["content_id"])
    op.create_index("ix_video_craft_analysis_source_hash", "video_craft_analysis", ["source_hash"])
    op.create_index(
        "uq_video_craft_analysis_asset_id", "video_craft_analysis", ["asset_id"], unique=True
    )

    op.create_table(
        "creator_video_card",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("content_id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=True),
        sa.Column("platform", sa.String(32), nullable=False, server_default=""),
        sa.Column("author_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("source_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("card", sa.JSON(), nullable=False),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("contract_version", sa.String(32), nullable=False, server_default=""),
        sa.Column("produced_by", sa.String(32), nullable=False, server_default="platform"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_creator_video_card_asset_id", "creator_video_card", ["asset_id"])
    op.create_index("ix_creator_video_card_author_id", "creator_video_card", ["author_id"])
    op.create_index("ix_creator_video_card_source_hash", "creator_video_card", ["source_hash"])
    op.create_index(
        "uq_creator_video_card_content_id", "creator_video_card", ["content_id"], unique=True
    )

    op.create_table(
        "creator_article_card",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("content_id", sa.Integer(), nullable=False),
        sa.Column("platform", sa.String(32), nullable=False, server_default=""),
        sa.Column("author_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("source_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("measurements", sa.JSON(), nullable=False),
        sa.Column("card", sa.JSON(), nullable=False),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("contract_version", sa.String(32), nullable=False, server_default=""),
        sa.Column("produced_by", sa.String(32), nullable=False, server_default="platform"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_creator_article_card_author_id", "creator_article_card", ["author_id"])
    op.create_index("ix_creator_article_card_source_hash", "creator_article_card", ["source_hash"])
    op.create_index(
        "uq_creator_article_card_content_id", "creator_article_card", ["content_id"], unique=True
    )


def downgrade():
    op.drop_index("uq_creator_article_card_content_id", table_name="creator_article_card")
    op.drop_index("ix_creator_article_card_source_hash", table_name="creator_article_card")
    op.drop_index("ix_creator_article_card_author_id", table_name="creator_article_card")
    op.drop_table("creator_article_card")

    op.drop_index("uq_creator_video_card_content_id", table_name="creator_video_card")
    op.drop_index("ix_creator_video_card_source_hash", table_name="creator_video_card")
    op.drop_index("ix_creator_video_card_author_id", table_name="creator_video_card")
    op.drop_index("ix_creator_video_card_asset_id", table_name="creator_video_card")
    op.drop_table("creator_video_card")

    op.drop_index("uq_video_craft_analysis_asset_id", table_name="video_craft_analysis")
    op.drop_index("ix_video_craft_analysis_source_hash", table_name="video_craft_analysis")
    op.drop_index("ix_video_craft_analysis_content_id", table_name="video_craft_analysis")
    op.drop_table("video_craft_analysis")

    op.drop_index("ix_creator_distill_run_lookup", table_name="creator_distill_run")
    op.drop_index("uq_creator_distill_active", table_name="creator_distill_run")
    op.drop_index("ix_creator_distill_run_corpus_hash", table_name="creator_distill_run")
    op.drop_index("ix_creator_distill_run_status", table_name="creator_distill_run")
    op.drop_index("ix_creator_distill_run_platform", table_name="creator_distill_run")
    op.drop_table("creator_distill_run")
