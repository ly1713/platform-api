"""SSE event stream backed by a durable outbox.

The worker and API are separate processes, so in-memory pub/sub cannot carry
worker progress to the browser.  ``publish`` remains the single call site used
by services, but now commits an ``event_outbox`` row when a database session is
available.  API SSE readers poll that table, which also makes
``Last-Event-ID`` replay possible after a reconnect.

Calling ``publish`` without a session keeps the old in-process behaviour for
unit tests and code paths that only report API-local state.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import datetime

# Each subscriber registers the event loop that owns its asyncio.Queue so a
# synchronous ``publish`` from a request thread can wake it safely.  The outbox
# remains the source of truth: the wake-up is only a latency hint.
_subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()

# Resource mapping used by the frontend invalidation bus.  The outbox stores the
# original event payload unchanged (audit/replay contract); the envelope is
# added when formatting the SSE frame.
_ASSET_EVENTS = frozenset({
    "asset_status",
    "breakdown_status",
    "breakdown_claim",
    "understanding_claim",
    "understanding_done",
})


def _wake_subscribers() -> None:
    for entry in list(_subscribers):
        loop, queue = entry
        try:
            loop.call_soon_threadsafe(_put_wake, queue)
        except RuntimeError:
            # The subscriber's loop closed between iteration and dispatch.
            _subscribers.discard(entry)


def _put_wake(queue: asyncio.Queue) -> None:
    try:
        queue.put_nowait(None)
    except asyncio.QueueFull:
        # A pending wake-up is already queued; polling will catch up.
        pass


def publish(event: str, data: dict, db=None) -> int | None:
    """Publish an event durably when ``db`` is supplied.

    Returns the outbox id on the durable path and ``None`` for the in-memory
    fallback.  Database failures must not turn a successful business operation
    into a failed one; callers that need durability can inspect the return value.
    """
    event_id = None
    if db is not None:
        from app.models import EventOutbox

        row = EventOutbox(event=event[:64], data=data, created_at=datetime.utcnow())
        db.add(row)
        # The caller is usually inside a business transaction.  Flush makes the
        # id available without committing; the event becomes visible only when
        # that transaction commits.
        db.flush()
        event_id = row.id
    _wake_subscribers()
    return event_id


def events_since(db, after_id: int, *, limit: int = 200) -> list[tuple[int, str, dict]]:
    """Read committed events after an SSE cursor."""
    from sqlalchemy import select

    from app.models import EventOutbox

    rows = db.scalars(
        select(EventOutbox)
        .where(EventOutbox.id > after_id)
        .order_by(EventOutbox.id)
        .limit(limit)
    ).all()
    return [(row.id, row.event, row.data or {}) for row in rows]


def latest_event_id(db) -> int:
    """Current maximum outbox id (used for a fresh connection without cursor)."""
    from sqlalchemy import func, select

    from app.models import EventOutbox

    return int(db.scalar(select(func.max(EventOutbox.id))) or 0)


def parse_cursor(raw: str | None) -> int | None:
    """Parse a client cursor; empty or invalid means "start from now"."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def _resource_for(event: str, data: dict) -> tuple[str | None, int | None]:
    if event == "crawl_done":
        return "crawl_task", data.get("task_id")
    if event == "sync_done":
        return "subscription", data.get("subscription_id")
    if event == "job_status":
        return "job", data.get("job_id")
    if event == "job_alert":
        return "alert", data.get("alert_id")
    if event == "pipeline_status":
        return "pipeline", data.get("asset_id")
    if event in _ASSET_EVENTS:
        return "asset", data.get("asset_id")
    # Unknown/new event types stay useful: infer from well-known payload keys.
    for key, resource in (
        ("asset_id", "asset"),
        ("task_id", "crawl_task"),
        ("subscription_id", "subscription"),
        ("job_id", "job"),
        ("alert_id", "alert"),
    ):
        if key in data:
            return resource, data.get(key)
    return "system", data.get("resource_id")


async def subscribe(
    *,
    after_id: int | None = None,
    poll_seconds: float = 1.0,
    max_poll_seconds: float | None = None,
    session_factory=None,
) -> AsyncGenerator[str, None]:
    """SSE endpoint: replay outbox rows, then poll for new committed events.

    ``after_id=None`` starts at the current maximum outbox id (fresh browser
    session must not replay the whole history).  An explicit id (including 0)
    resumes from that cursor for reconnects and tests.

    Polling is adaptive: after delivering rows we check again at the base
    interval; an idle stream backs off up to ``max_poll_seconds``.  An in-process
    ``publish`` wakes the queue immediately; events written by the worker process
    are picked up by the next poll.
    """
    if session_factory is None:
        from app.db import SessionLocal

        session_factory = SessionLocal

    base_poll = max(0.01, float(poll_seconds))
    if max_poll_seconds is None:
        max_poll_seconds = max(2.0, base_poll)
    max_poll = max(base_poll, float(max_poll_seconds))

    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    entry = (asyncio.get_running_loop(), q)
    _subscribers.add(entry)

    start_from_now = after_id is None
    cursor = 0 if after_id is None else max(0, int(after_id))
    if start_from_now:
        db = session_factory()
        try:
            cursor = latest_event_id(db)
            start_from_now = False
        except Exception:
            # Retry initialization on the first successful poll instead of
            # replaying history when the database is briefly unavailable.
            pass
        finally:
            db.close()

    current_poll = base_poll
    try:
        yield _format_hello(cursor)
        while True:
            db = session_factory()
            try:
                if start_from_now:
                    cursor = latest_event_id(db)
                    start_from_now = False
                rows = events_since(db, cursor)
            except Exception:
                # A transient database failure must not kill the browser's
                # stream; retry on the next poll after a keepalive.
                rows = []
            finally:
                db.close()
            if rows:
                current_poll = base_poll
                for event_id, event, data in rows:
                    cursor = event_id
                    yield _format_event(event, data, event_id)
                # Yield control between large backlog batches so one reconnecting
                # client cannot starve the event loop.
                await asyncio.sleep(0)
                continue
            # The in-memory queue is only a latency hint; the outbox above is
            # the source of truth.  Wait briefly for a notification, then loop
            # back to the database so events from another process are visible.
            woke = False
            try:
                await asyncio.wait_for(q.get(), timeout=current_poll)
                woke = True
            except asyncio.TimeoutError:
                pass
            if woke:
                current_poll = base_poll
            else:
                current_poll = min(max_poll, max(base_poll, current_poll * 2))
    finally:
        _subscribers.discard(entry)


def _format_hello(cursor: int) -> str:
    payload = {"ok": True, "last_event_id": cursor}
    return f"event: hello\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _format_event(event: str, data: dict, event_id: int) -> str:
    payload = dict(data) if isinstance(data, dict) else {"value": data}
    resource, resource_id = _resource_for(event, payload)
    payload.update(
        {
            "id": event_id,
            "type": event,
            "resource": resource,
            "resource_id": resource_id,
        }
    )
    # Default SSE event type (no ``event:`` line) lets Layout use one onmessage
    # handler and dispatch by the envelope's ``resource`` / ``type``.
    return f"id: {event_id}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
