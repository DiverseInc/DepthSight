# tests/test_task_status_reconciliation.py
"""A task that has FINISHED must never read as "still queued" forever.

THE DEFECT THIS PINS
---------------------
Measured in production on 2026-12-19: GET /api/v1/tasks/all returned three
backtest tasks that were stuck FOREVER as status "PENDING", months after they
had finished:

    131b8d91-aa73-4439-89fb-783b0ed2a475  (2026-08-23)
    246d5b1b-b6fa-44e4-a298-397d20bf5420  (2026-09-25)
    e2ec99d9-e6b7-4240-9e77-164d99874c8b  (2026-10-27)

Each of them carried BOTH a non-null `completed_at` AND an error_message
("Failed to load historical data for BTCUSDT."), while the status column still
said PENDING.

The cause was in the task-list path (api/routes/tasks.py): it read Celery's
live state and then trusted the DB ONLY when the DB status was already one of
COMPLETED / SUCCESS / FAILURE / STOPPED. A row whose DB status was still
PENDING was therefore reported as PENDING -- "still queued" -- forever. Celery
cannot correct it: the task id is unknown to the broker, and Celery's own
state for an unknown id IS PENDING.

THE INVARIANT THAT MAKES IT FIXABLE
------------------------------------
`completed_at IS NOT NULL` => the task is TERMINAL.
`crud.update_task_status` (api/crud.py:2185) writes `completed_at` in the same
write as a terminal status, and every call site passes COMPLETED or FAILED, so
`completed_at` is only ever set on a task that has finished.

So a row whose status column says PENDING while `completed_at` is set is a
TORN write, and it is reported as the terminal status it really is: FAILURE
when it carries the error message that explains the failure, COMPLETED when it
does not. A row that is genuinely still PENDING (`completed_at IS NULL`) keeps
reporting PENDING -- a task queued behind a busy worker is not a zombie.
"""

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from api import models
import tasks


# Celery's answer for a task id the broker has never heard of. This is the
# state the three production rows got forever: the ids are unknown to the
# broker, and Celery's state for an unknown id IS PENDING.
class _UnknownToCelery:
    def __init__(self, *args, **kwargs):
        self.state = "PENDING"
        self.info = None
        self.result = None


class _NoWorkers:
    """Stands in for `celery_app.control.inspect()` with no worker attached."""

    def active(self):
        return {}


def _make_task(
    db,
    user,
    *,
    status="PENDING",
    completed_at=None,
    error_message=None,
):
    """One `tasks` row, exactly as production has it."""
    task = models.Task(
        user_id=user.id,
        task_id=f"task-{uuid.uuid4().hex[:8]}",
        task_type="backtest",
        status=status,
        parameters={"symbol": "BTCUSDT", "strategy_name": "VolumeBreakout"},
        completed_at=completed_at,
        error_message=error_message,
    )
    db.add(task)
    return task


async def _reported_task(client, task_id):
    """The task as GET /api/v1/tasks/all reports it."""
    response = await client.get("/api/v1/tasks/all")
    assert response.status_code == 200, response.text
    body = response.json()
    for reported in body["data"]["tasks"]:
        if reported["task_id"] == task_id:
            return reported
    raise AssertionError(f"Task {task_id} is not in the reported task list.")


async def test_a_torn_row_with_an_error_message_is_reported_as_failure(
    db_session, pro_user, authenticated_client, mocker
):
    """PENDING + completed_at + error_message => FAILURE, and the error shows.

    This is the exact shape of the three production rows.
    """
    mocker.patch("api.routes.tasks.AsyncResult", _UnknownToCelery)

    task = _make_task(
        db_session,
        pro_user,
        status="PENDING",
        completed_at=datetime.now(timezone.utc) - timedelta(days=30),
        error_message="Failed to load historical data for BTCUSDT.",
    )
    await db_session.commit()

    reported = await _reported_task(authenticated_client, task.task_id)

    assert reported["status"] == "FAILURE", reported
    assert reported["error_message"] == "Failed to load historical data for BTCUSDT."
    assert reported["completed_at"] is not None


async def test_a_torn_row_without_an_error_message_is_reported_as_completed(
    db_session, pro_user, authenticated_client, mocker
):
    """PENDING + completed_at and NO error => COMPLETED."""
    mocker.patch("api.routes.tasks.AsyncResult", _UnknownToCelery)

    task = _make_task(
        db_session,
        pro_user,
        status="PENDING",
        completed_at=datetime.now(timezone.utc) - timedelta(days=2),
        error_message=None,
    )
    await db_session.commit()

    reported = await _reported_task(authenticated_client, task.task_id)

    assert reported["status"] == "COMPLETED", reported
    assert reported["error_message"] is None


async def test_a_genuinely_pending_row_is_still_reported_as_pending(
    db_session, pro_user, authenticated_client, mocker
):
    """PENDING + completed_at NULL => still PENDING. It is merely queued."""
    mocker.patch("api.routes.tasks.AsyncResult", _UnknownToCelery)

    task = _make_task(
        db_session,
        pro_user,
        status="PENDING",
        completed_at=None,
        error_message=None,
    )
    await db_session.commit()

    reported = await _reported_task(authenticated_client, task.task_id)

    assert reported["status"] == "PENDING", reported
    assert reported["completed_at"] is None


async def test_a_terminal_row_is_still_reported_from_the_db(
    db_session, pro_user, authenticated_client, mocker
):
    """The pre-existing rule is unchanged: a terminal DB status still wins."""
    mocker.patch("api.routes.tasks.AsyncResult", _UnknownToCelery)

    task = _make_task(
        db_session,
        pro_user,
        status="COMPLETED",
        completed_at=datetime.now(timezone.utc) - timedelta(days=1),
        error_message=None,
    )
    await db_session.commit()

    reported = await _reported_task(authenticated_client, task.task_id)

    assert reported["status"] == "COMPLETED", reported


async def test_the_single_task_endpoint_reports_a_torn_row_as_failure(
    db_session, pro_user, authenticated_client, mocker
):
    """The detail endpoint the UI polls reports the same truth as the list."""
    mocker.patch("api.routes.tasks.AsyncResult", _UnknownToCelery)

    task = _make_task(
        db_session,
        pro_user,
        status="PENDING",
        completed_at=datetime.now(timezone.utc) - timedelta(days=30),
        error_message="Failed to load historical data for BTCUSDT.",
    )
    await db_session.commit()

    response = await authenticated_client.get(f"/api/v1/tasks/{task.task_id}")

    assert response.status_code == 200, response.text
    reported = response.json()["data"]
    assert reported["status"] == "FAILURE", reported
    assert reported["error_message"] == "Failed to load historical data for BTCUSDT."


async def _run_watchdog(db_session, mocker):
    """Run the real watchdog against the test DB, with no Celery/Redis."""
    mocker.patch.object(tasks, "redis_client_for_tasks", None)
    mocker.patch.object(
        tasks.celery_app, "control", type("_C", (), {"inspect": lambda self: _NoWorkers()})()
    )

    @asynccontextmanager
    async def fake_session_ctx():
        yield db_session

    mocker.patch.object(tasks, "get_isolated_worker_session", fake_session_ctx)

    await tasks._async_watchdog_logic()


async def test_the_watchdog_does_not_fail_a_pending_row_without_completed_at(
    db_session, pro_user, mocker
):
    """A task merely queued behind a busy worker is not a zombie."""
    task = _make_task(
        db_session,
        pro_user,
        status="PENDING",
        completed_at=None,
        error_message=None,
    )
    await db_session.commit()

    await _run_watchdog(db_session, mocker)

    await db_session.refresh(task)
    assert task.status == "PENDING", task.status
    assert task.completed_at is None
    assert task.error_message is None


async def test_the_watchdog_reaps_a_torn_row_and_keeps_its_error_message(
    db_session, pro_user, mocker
):
    """PENDING + completed_at => reaped, FAILED, and the error is kept.

    The error message is the fact that explains the failure, so the watchdog
    must not overwrite it with its own generic text.
    """
    task = _make_task(
        db_session,
        pro_user,
        status="PENDING",
        completed_at=datetime.now(timezone.utc) - timedelta(days=30),
        error_message="Failed to load historical data for BTCUSDT.",
    )
    await db_session.commit()
    # Read the timestamp back the way it is STORED (SQLite hands it back
    # without a tzinfo), so the comparison below is stored-vs-stored.
    await db_session.refresh(task)
    completed_at = task.completed_at

    await _run_watchdog(db_session, mocker)

    await db_session.refresh(task)
    assert task.status == "FAILED", task.status
    assert task.error_message == "Failed to load historical data for BTCUSDT."
    # The true completion time is not overwritten.
    assert task.completed_at == completed_at


async def test_the_watchdog_reaps_a_torn_row_without_an_error_as_completed(
    db_session, pro_user, mocker
):
    """PENDING + completed_at and no error => COMPLETED, the same truth the
    read path reports. The two can never disagree."""
    task = _make_task(
        db_session,
        pro_user,
        status="PENDING",
        completed_at=datetime.now(timezone.utc) - timedelta(days=2),
        error_message=None,
    )
    await db_session.commit()

    await _run_watchdog(db_session, mocker)

    await db_session.refresh(task)
    assert task.status == "COMPLETED", task.status
    assert task.error_message is None
