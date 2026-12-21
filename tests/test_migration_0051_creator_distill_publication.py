"""迁移 0051：蒸馏报告知识库发布映射表 + 唯一约束；可完整回退到 0050。"""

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


_INSERT = text(
    "INSERT INTO creator_distill_publication "
    "(platform, author_id, author_name, track, latest_run_id, created_at, updated_at) "
    "VALUES (:platform, :author_id, '博主', :track, :run_id, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


def test_migration_0051_table_and_unique_key(tmp_path):
    url = "sqlite:///" + str(tmp_path / "mig51.db")
    command.upgrade(_cfg(url), "0051")
    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        assert "creator_distill_publication" in inspector.get_table_names()
        indexes = {i["name"] for i in inspector.get_indexes("creator_distill_publication")}
        assert "ix_creator_distill_publication_latest_run_id" in indexes
        with engine.begin() as conn:
            conn.execute(
                _INSERT,
                {
                    "platform": "bilibili",
                    "author_id": "A1",
                    "track": "video",
                    "run_id": 1,
                },
            )
            try:
                conn.execute(
                    _INSERT,
                    {
                        "platform": "bilibili",
                        "author_id": "A1",
                        "track": "video",
                        "run_id": 2,
                    },
                )
                raise AssertionError("应触发唯一约束冲突")
            except IntegrityError:
                pass
            # 不同轨道 / 不同作者互不影响
            conn.execute(
                _INSERT,
                {
                    "platform": "bilibili",
                    "author_id": "A1",
                    "track": "article",
                    "run_id": 3,
                },
            )
            conn.execute(
                _INSERT,
                {
                    "platform": "bilibili",
                    "author_id": "A2",
                    "track": "video",
                    "run_id": 4,
                },
            )
            count = conn.execute(
                text("SELECT COUNT(*) FROM creator_distill_publication")
            ).scalar()
        assert count == 3
    finally:
        engine.dispose()

    command.downgrade(_cfg(url), "0050")
    engine = create_engine(url)
    try:
        assert "creator_distill_publication" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert rev == "0050"
    finally:
        engine.dispose()

    command.upgrade(_cfg(url), "0051")
    engine = create_engine(url)
    try:
        assert "creator_distill_publication" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
