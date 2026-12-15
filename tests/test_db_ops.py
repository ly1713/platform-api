"""公共底座：db_ops 的 upsert 与冲突归一（Phase 0）。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db_ops import ConflictError, commit_or_conflict, flush_or_conflict, upsert
from app.models import SystemSetting


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    SystemSetting.__table__.create(engine)
    with Session(engine) as db:
        yield db
    engine.dispose()


def test_upsert_updates_on_conflict(session):
    upsert(
        session,
        SystemSetting,
        {"key": "k", "value": "old"},
        conflict_on=["key"],
    )
    session.commit()

    result = upsert(
        session,
        SystemSetting,
        {"key": "k", "value": "new"},
        conflict_on=["key"],
        update=["value"],
    )
    session.commit()

    assert result.rowcount == 1
    assert session.get(SystemSetting, "k").value == "new"


def test_upsert_do_nothing_keeps_existing_row(session):
    session.add(SystemSetting(key="k", value="keep"))
    session.commit()

    result = upsert(
        session,
        SystemSetting,
        {"key": "k", "value": "ignored"},
        conflict_on=["key"],
    )
    session.commit()

    assert result.rowcount == 0
    assert session.get(SystemSetting, "k").value == "keep"


def test_commit_or_conflict_rolls_back_and_raises(session):
    session.add(SystemSetting(key="dup", value="first"))
    session.commit()

    session.add(SystemSetting(key="dup", value="second"))
    with pytest.raises(ConflictError) as caught:
        commit_or_conflict(session, "键重复")
    assert "键重复" in str(caught.value)

    # 回滚后会话仍可用，旧数据未变
    session.expire_all()
    assert session.scalar(select(SystemSetting).where(SystemSetting.key == "dup")).value == "first"


def test_flush_or_conflict_raises_without_commit(session):
    session.add(SystemSetting(key="dup", value="first"))
    session.commit()

    session.add(SystemSetting(key="dup", value="second"))
    with pytest.raises(ConflictError):
        flush_or_conflict(session)


def test_global_handlers_map_conflicts_to_409():
    from app.main import _conflict_error_handler, _integrity_error_handler

    mini = FastAPI()
    mini.add_exception_handler(ConflictError, _conflict_error_handler)
    mini.add_exception_handler(IntegrityError, _integrity_error_handler)

    @mini.get("/conflict")
    def _conflict():
        raise ConflictError("撞车了")

    @mini.get("/integrity")
    def _integrity():
        raise IntegrityError("INSERT", {}, Exception("dup"))

    client = TestClient(mini, raise_server_exceptions=False)
    first = client.get("/conflict")
    assert first.status_code == 409
    assert first.json()["detail"] == "撞车了"

    second = client.get("/integrity")
    assert second.status_code == 409
    assert second.json()["detail"]
