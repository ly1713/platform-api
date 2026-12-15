"""迁移 0041：活动 run 唯一索引、告警业务归属列与业务键唯一索引，升降级可逆。"""

import base64
import os
from pathlib import Path

import pytest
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


@pytest.fixture(autouse=True)
def _configured_key(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "credential_enc_key", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setattr(settings, "credential_key_file", None)
    import app.core.crypto as crypto

    crypto._key = None
    yield
    crypto._key = None


def test_migration_0041_dedupes_runs_and_backfills_alerts(tmp_path):
    url = "sqlite:///" + str(tmp_path / "mig41.db")
    command.upgrade(_cfg(url), "0040")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            # 同一素材两条活动 run（旧代码并发登记留下的脏数据）
            conn.execute(
                text(
                    "INSERT INTO pipeline_run (asset_id, kind, status) "
                    "VALUES (1, 'content_processing', 'waiting')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO pipeline_run (asset_id, kind, status) "
                    "VALUES (1, 'content_processing', 'queued')"
                )
            )
            # 旧格式告警键：job-failed:{job_id} / job-stale:{job_id}
            conn.execute(
                text(
                    "INSERT INTO alert (kind, dedup_key, status, title) "
                    "VALUES ('job_failed', 'job-failed:11', 'active', '失败')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO alert (kind, dedup_key, status, title) "
                    "VALUES ('job_stale', 'job-stale:12', 'resolved', '卡死')"
                )
            )
    finally:
        engine.dispose()

    command.upgrade(_cfg(url), "0041")
    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        assert "uq_pipeline_run_active_asset_kind" in {
            idx["name"] for idx in inspector.get_indexes("pipeline_run")
        }
        assert "uq_alert_active_business_key" in {
            idx["name"] for idx in inspector.get_indexes("alert")
        }
        assert "entity_type" in {
            col["name"] for col in inspector.get_columns("alert")
        }

        with engine.connect() as conn:
            runs = conn.execute(
                text("SELECT id, status, error FROM pipeline_run ORDER BY id")
            ).fetchall()
            assert [row[1] for row in runs] == ["cancelled", "queued"]
            assert "重复" in runs[0][2]

            alerts = conn.execute(
                text(
                    "SELECT dedup_key, entity_type, entity_id FROM alert ORDER BY id"
                )
            ).fetchall()
            assert alerts[0] == ("job_failed:job:11", "job", "11")
            assert alerts[1] == ("job_stale:job:12", "job", "12")

        # 唯一索引生效：第二条活动 run 被数据库拒绝
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO pipeline_run (asset_id, kind, status) "
                        "VALUES (1, 'content_processing', 'running')"
                    )
                )

        # 活动告警业务键唯一：同一 (kind, entity_type, entity_id) 只能有未关闭的一条
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO alert (kind, dedup_key, entity_type, entity_id, status) "
                    "VALUES ('job_failed', 'job_failed:asset:7', 'asset', '7', 'active')"
                )
            )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO alert (kind, dedup_key, entity_type, entity_id, status) "
                        "VALUES ('job_failed', 'job_failed:asset:7:dup', 'asset', '7', 'acknowledged')"
                    )
                )
        # 已关闭的同业务键告警不参与唯一约束
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO alert (kind, dedup_key, entity_type, entity_id, status) "
                    "VALUES ('job_failed', 'job_failed:asset:7:old', 'asset', '7', 'resolved')"
                )
            )
    finally:
        engine.dispose()

    command.downgrade(_cfg(url), "0040")
    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        alert_cols = {col["name"] for col in inspector.get_columns("alert")}
        assert "entity_type" not in alert_cols and "entity_id" not in alert_cols
        assert "uq_pipeline_run_active_asset_kind" not in {
            idx["name"] for idx in inspector.get_indexes("pipeline_run")
        }
        assert "uq_alert_active_business_key" not in {
            idx["name"] for idx in inspector.get_indexes("alert")
        }
        with engine.connect() as conn:
            keys = {
                row[0]
                for row in conn.execute(text("SELECT dedup_key FROM alert")).fetchall()
            }
        assert "job-failed:11" in keys
        assert "job-stale:12" in keys
    finally:
        engine.dispose()
