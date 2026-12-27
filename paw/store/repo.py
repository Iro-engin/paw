"""Job / event persistence. All writes go through BEGIN IMMEDIATE transactions."""

import sqlite3
import uuid
from contextlib import contextmanager, nullcontext

from paw.events.schema import Event
from paw.jobs.state import TERMINAL, State, transition
from paw.store.db import now


class StaleJob(RuntimeError):
    pass


@contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _open_job_for(conn, thread_key: str, *, messages: bool = False) -> str | None:
    marks = ",".join("?" * len(TERMINAL))
    # A triage task owns an immutable batch. Later messages keep their thread but
    # start another durable job, rather than disappearing behind an old proposal.
    unsealed = "AND json_extract(checkpoint, '$.triage_events') IS NULL " if messages else ""
    row = conn.execute(
        f"SELECT job_id FROM jobs WHERE thread_key = ? AND state NOT IN ({marks}) "
        + unsealed +
        "ORDER BY created_at DESC LIMIT 1",
        (thread_key, *TERMINAL),
    ).fetchone()
    return row["job_id"] if row else None


def ingest_event(conn, event: Event) -> tuple[str, bool]:
    """Store the event once. Returns (job_id, created_new_job)."""
    with tx(conn):
        seen = conn.execute(
            "SELECT job_id FROM events WHERE event_id = ?", (event.event_id,)
        ).fetchone()
        if seen:
            return seen["job_id"], False

        job_id = _open_job_for(conn, event.thread_key, messages=event.source in {"teams", "mail"})
        created = job_id is None
        if created:
            job_id = str(uuid.uuid4())
            ts = now()
            conn.execute(
                "INSERT INTO jobs(job_id, state, source_event_id, thread_key, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, State.DISCOVERED, event.event_id, event.thread_key, ts, ts),
            )
            _log(conn, job_id, None, State.DISCOVERED, f"event {event.event_id}")
        conn.execute(
            "INSERT INTO events(event_id, source, kind, thread_key, job_id, received_at, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (event.event_id, event.source, event.kind, event.thread_key,
             job_id, now(), event.to_json()),
        )
        return job_id, created


def move(conn, job_id: str, target: State, reason: str,
         expected_version: int | None = None) -> dict:
    with (nullcontext() if conn.in_transaction else tx(conn)):
        job = get_job(conn, job_id)
        if expected_version is not None and job["version"] != expected_version:
            raise StaleJob(f"{job_id} is at v{job['version']}, expected v{expected_version}")
        resume = State(job["resume_state"]) if job["resume_state"] else None
        new_state, new_resume = transition(State(job["state"]), resume, target)
        conn.execute(
            "UPDATE jobs SET state = ?, resume_state = ?, version = version + 1, updated_at = ? "
            "WHERE job_id = ? AND version = ?",
            (new_state, new_resume, now(), job_id, job["version"]),
        )
        _log(conn, job_id, job["state"], new_state, reason)
    return get_job(conn, job_id)


def note(conn, job_id: str, reason: str) -> None:
    """A history entry for something paw did without changing the job's state."""
    state = get_job(conn, job_id)["state"]
    _log(conn, job_id, state, state, reason)


def _log(conn, job_id, from_state, to_state, reason):
    conn.execute(
        "INSERT INTO job_history(job_id, from_state, to_state, reason, at) VALUES (?, ?, ?, ?, ?)",
        (job_id, from_state, to_state, reason, now()),
    )


def get_job(conn, job_id: str) -> dict:
    row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise KeyError(job_id)
    return dict(row)


def history(conn, job_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT from_state, to_state, reason FROM job_history WHERE job_id = ? ORDER BY id",
        (job_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def cancel_worker_tasks(conn, job_id: str) -> None:
    prefix = f"{job_id}:"
    conn.execute("UPDATE worker_tasks SET state = 'cancelled' WHERE state IN ('queued', 'running')"
                 " AND (task_key = ? OR substr(task_key, 1, ?) = ?)", (job_id, len(prefix), prefix))


def get_cursor(conn, source: str) -> str | None:
    row = conn.execute("SELECT cursor FROM cursors WHERE source = ?", (source,)).fetchone()
    return row["cursor"] if row else None


def set_cursor(conn, source: str, cursor: str) -> None:
    conn.execute(
        "INSERT INTO cursors(source, cursor, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
        (source, cursor, now()),
    )
