"""Observe real state transitions and compare successive worker samples."""

from paw.store import repo


def advance(previous, count, observed_at):
    """A baseline (including a new task after a counter reset) is not progress."""
    old_count, when = previous or (None, None)
    increased = old_count is not None and count > old_count
    return count, observed_at if increased else when


def record_work(conn, task_id, at):
    """Persist the observation inside the queue's existing write transaction."""
    key, = conn.execute("SELECT task_key FROM worker_tasks WHERE id=?", (task_id,)).fetchone()
    job_id, separator, _ = key.partition(":")
    if job_id and separator:
        repo.set_cursor(conn, "worker:last_progress:" + job_id, at)


def last_progress(conn, job_id):
    """Read the latest transition or confirmed work, without advancing any cursor."""
    row = conn.execute(
        "SELECT at FROM job_history WHERE job_id=? AND from_state IS NOT to_state "
        "ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    transition, = row or (None,)
    worker_row = conn.execute(
        "SELECT cursor FROM cursors WHERE source=?", ("worker:last_progress:" + job_id,)
    ).fetchone()
    work, = worker_row or (None,)
    return max((at for at in (transition, work) if at is not None), default=None)
