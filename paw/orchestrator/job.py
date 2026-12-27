"""Per-job working data stored in jobs.checkpoint (JSON), plus small helpers."""

import json
import re
from dataclasses import dataclass

from paw.jobs.state import HOLDS, State
from paw.policy.engine import Decision, Verdict
from paw.store import repo
from paw.store.db import now

_GH_THREAD = re.compile(r"^gh:(?P<repo>[^#]+)#(?P<num>\d+)$")


@dataclass
class JobView:
    row: dict
    data: dict

    @property
    def id(self) -> str:
        return self.row["job_id"]

    @property
    def repo_issue(self) -> tuple[str, int] | None:
        m = _GH_THREAD.match(self.row["thread_key"])
        return (m["repo"], int(m["num"])) if m else None

    @property
    def branch(self) -> str:
        return f"paw/job-{self.id[:8]}"


def load(conn, job_id: str) -> JobView:
    row = repo.get_job(conn, job_id)
    return JobView(row, json.loads(row["checkpoint"] or "{}"))


def save(conn, job: JobView) -> None:
    conn.execute(
        "UPDATE jobs SET checkpoint = ?, version = version + 1, updated_at = ? WHERE job_id = ?",
        (json.dumps(job.data, ensure_ascii=False), now(), job.id),
    )


def move(conn, job: JobView, target: State, reason: str) -> None:
    # Polling or resuming from a hold is not progress.
    if job.row["state"] not in HOLDS and target not in HOLDS:
        job.data.pop("network_retries", None)
    save(conn, job)
    repo.move(conn, job.id, target, reason)


def note_wait(conn, job: JobView, why: str) -> None:
    """Why a job in REVIEW_WAIT is not moving (shown on the dashboard); saved only on change."""
    if job.data.get("merge_wait") != why:
        import time
        job.data["merge_wait"] = why
        job.data["merge_wait_since"] = time.time()
        job.data.pop("stale_wait", None)
        save(conn, job)


def fresh(job: JobView) -> str:
    """Suffix for worker task keys after a resume, so the job gets new tasks, not old results."""
    n = job.data.get("fresh", 0)
    return f":f{n}" if n else ""


def ask_owner(conn, job: JobView, question: str, *, role: str | None = None) -> None:
    """A worker stopped to ask (a decision, or a prerequisite it found missing): the owner answers.
    The next worker task gets a new key, so the answer reaches a fresh worker."""
    if role is None:
        job.data["asks"] = job.data.get("asks", 0) + 1
    else:
        counts = job.data.setdefault("role_asks", {})
        counts[role] = counts.get(role, 0) + 1
    question, _, suggested = question.partition("\nPAW_RECOMMENDATION:")
    job.data["questions"] = [question.strip()[:4000]]
    suggested = suggested.strip()
    if 0 < len(suggested) <= 4000:
        job.data["recommended_answer"] = suggested
    else:
        job.data.pop("recommended_answer", None)
    move(conn, job, State.HUMAN_REQUIRED, f"worker からの質問: {question}"[:300])


def asked(job: JobView, role: str | None = None) -> str:
    """Task-key suffix after a worker question was answered."""
    n = job.data.get("asks", 0) if role is None else job.data.get("role_asks", {}).get(role, 0)
    return f":q{n}" if n else ""


def granted(job: JobView, gate: str, v: Verdict) -> bool:
    """APPROVAL verdicts pass once a human approved this gate; DENY never does."""
    if v.verdict == Decision.AUTO:
        return True
    return v.verdict == Decision.APPROVAL and gate in job.data.get("approved", [])
