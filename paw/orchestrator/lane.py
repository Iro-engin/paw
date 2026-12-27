"""One merge lane per repo: only one PR at a time is brought up to date with the base and merged.

Taken only on a PR's merge turn (reviewed, its checks green). When the base requires PRs to be up
to date (`sync_behind`), updating several at once makes them race: each merge leaves the others
behind again and their CI runs are wasted. Others wait in line.
"""

from paw import locks
from paw.jobs.state import State

LANE_TTL_S = 90 * 60
_IN_FLIGHT = (State.REVIEW_WAIT, State.REVIEWING)


def _name(repo: str) -> str:
    return f"merge:{repo}"


def take(conn, repo: str, job_id: str) -> str | None:
    """None when this job holds the lane; otherwise the job that holds it."""
    if locks.acquire(conn, _name(repo), job_id, LANE_TTL_S):
        return None
    row = conn.execute("SELECT holder FROM locks WHERE name = ?", (_name(repo),)).fetchone()
    return row["holder"] if row else None


def holder(conn, repo: str) -> str | None:
    row = conn.execute("SELECT holder FROM locks WHERE name = ?", (_name(repo),)).fetchone()
    return row["holder"] if row else None


def release(conn, repo: str, job_id: str) -> None:
    locks.release(conn, _name(repo), job_id)


def release_stale(conn) -> None:
    """Free lanes whose holder finished or left the merge stage."""
    marks = ",".join("?" * len(_IN_FLIGHT))
    conn.execute(
        f"DELETE FROM locks WHERE name LIKE 'merge:%' AND holder NOT IN "
        f"(SELECT job_id FROM jobs WHERE state IN ({marks}))", _IN_FLIGHT)


def holder_label(conn, holder: str) -> str:
    row = conn.execute("SELECT thread_key FROM jobs WHERE job_id = ?", (holder,)).fetchone()
    return f"#{row['thread_key'].rsplit('#', 1)[1]}" if row else holder[:8]
