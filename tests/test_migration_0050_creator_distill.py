"""迁移 0050：博主蒸馏 4 张表 + 活动 run 部分唯一索引；可完整回退到 0049。"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


def _cfg(db_url: str) -> Config:
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


_INSERT_RUN = text(
    "INSERT INTO creator_distill_run "
    "(id, platform, author_id, author_name, track, status, stage, options, corpus, "
    "progress, validation, error, model, usage, contract_version, produced_by, "
    "corpus_hash, created_at, updated_at) "
    "VALUES (:id, 'bilibili', 'A1', '博主', :track, :status, '', '{}', '{}', '{}', '{}', "
    "'', '', '{}', 'v1', 'platform', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


def test_migration_0050_tables_and_partial_unique_index(tmp_path):
    url = "sqlite:///" + str(tmp_path / "mig50.db")
    command.upgrade(_cfg(url), "0050")
    engine = create_engine(url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert {
            "creator_distill_run",
            "video_craft_analysis",
            "creator_video_card",
            "creator_article_card",
        } <= tables

        with engine.begin() as conn:
            # 同 (platform, author_id, track) 第二个 active run 被部分唯一索引拦下
            conn.execute(_INSERT_RUN, {"id": 1, "track": "video", "status": "queued"})
            try:
                conn.execute(_INSERT_RUN, {"id": 2, "track": "video", "status": "waiting"})
                raise AssertionError("应触发部分唯一索引冲突")
            except IntegrityError:
                pass
            # waiting/queued/running 之外的状态不参与唯一约束
            conn.execute(_INSERT_RUN, {"id": 3, "track": "video", "status": "done"})
            conn.execute(_INSERT_RUN, {"id": 4, "track": "video", "status": "done"})
            # 不同轨道互不影响
            conn.execute(_INSERT_RUN, {"id": 5, "track": "article", "status": "queued"})
            rows = conn.execute(
                text("SELECT id, status FROM creator_distill_run ORDER BY id")
            ).fetchall()
        assert rows == [(1, "queued"), (3, "done"), (4, "done"), (5, "queued")]
    finally:
        engine.dispose()

    command.downgrade(_cfg(url), "0049")
    engine = create_engine(url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "creator_distill_run" not in tables
        assert "video_craft_analysis" not in tables
        assert "creator_video_card" not in tables
        assert "creator_article_card" not in tables
        with engine.connect() as conn:
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert rev == "0049"
    finally:
        engine.dispose()

    # 回退后还能再升级回来
    command.upgrade(_cfg(url), "0050")
    engine = create_engine(url)
    try:
        assert "creator_distill_run" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
