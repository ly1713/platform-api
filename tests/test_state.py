"""公共底座：状态迁移校验（Phase 0）。"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.core.db_ops import ConflictError
from app.core.state import InvalidTransition, can_transition, transition


def test_transition_updates_field_and_timestamp():
    row = SimpleNamespace(status="queued", updated_at=None)
    now = datetime(2026, 12, 16, 10, 0, 0)

    transition(row, "status", "running", {"queued"}, timestamp_field="updated_at", now=now)

    assert row.status == "running"
    assert row.updated_at == now


def test_transition_rejects_disallowed_source_state():
    row = SimpleNamespace(status="done")

    with pytest.raises(InvalidTransition) as caught:
        transition(row, "status", "running", {"queued"})

    assert row.status == "done"
    assert isinstance(caught.value, ConflictError)
    assert "done" in str(caught.value)


def test_can_transition_does_not_mutate():
    row = SimpleNamespace(status="queued")
    assert can_transition(row, "status", "running", {"queued"})
    assert not can_transition(row, "status", "running", {"done"})
    assert row.status == "queued"
