"""迁移 0046：历史空转录素材回填为 no_speech，且不误伤其他状态。"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


def _cfg(db_url: str) -> Config:
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_migration_0046_backfills_empty_transcripts(tmp_path):
    url = "sqlite:///" + str(tmp_path / "mig46.db")
    command.upgrade(_cfg(url), "0045")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            assets = [
                (1, "done", "旧错误"),
                (2, "done", ""),
                (3, "done", ""),
                (4, "pending", ""),
            ]
            for asset_id, transcribe_status, error in assets:
                conn.execute(
                    text(
                        "INSERT INTO media_asset "
                        "(id, content_id, relative_path, video_file, audio_file, "
                        "download_status, transcribe_status, analyze_status, process_tier, "
                        "understand_status, error, created_at, updated_at) "
                        "VALUES (:id, 1, '', '', '', 'done', :status, 'pending', '', "
                        "'pending', :error, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"id": asset_id, "status": transcribe_status, "error": error},
                )
            transcripts = [
                (1, "  \n "),
                (2, "有一句人话"),
                (4, "  \n "),
            ]
            for asset_id, full_text in transcripts:
                conn.execute(
                    text(
                        "INSERT INTO transcript "
                        "(asset_id, language, model, segments, full_text, created_at) "
                        "VALUES (:asset_id, '', '', '[]', :full_text, CURRENT_TIMESTAMP)"
                    ),
                    {"asset_id": asset_id, "full_text": full_text},
                )
    finally:
        engine.dispose()

    command.upgrade(_cfg(url), "0046")
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, transcribe_status, error FROM media_asset ORDER BY id")
            ).fetchall()
        assert rows == [
            (1, "no_speech", ""),
            (2, "done", ""),
            (3, "done", ""),  # 没有转录行，不能当无人声
            (4, "pending", ""),  # 转录尚未完成
        ]
    finally:
        engine.dispose()

    command.downgrade(_cfg(url), "0045")
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, transcribe_status FROM media_asset ORDER BY id")
            ).fetchall()
        assert rows == [(1, "done"), (2, "done"), (3, "done"), (4, "pending")]
    finally:
        engine.dispose()
