"""Local task handoff. Official agent sessions pull work through the queue's MCP tools."""

import json
import os
import re
import time
import uuid
from contextlib import closing
from pathlib import Path

from paw.config import worktree_root
from paw.health.progress import advance, record_work
from paw.jobs.state import State
from paw.orchestrator.ports import TaskResult
from paw.store import db, repo

QUEUE = "local-queue"
OUTPUT_LIMIT = 1_000_000
PHASES = frozenset({"working", "tool", "finishing"})
QUEUE_REQUIRED = "Set task_queue in config.yaml to enable local agent handoff."
STAGES = {
    "spec": (State.RESEARCHING, "paw-planner"),
    "resplit": (State.REVIEW_WAIT, "paw-planner"),
    "impl": (State.IMPLEMENTING, "paw-implementer"),
    "tdd-tests": (State.IMPLEMENTING, "paw-implementer"),
    "review": (State.REVIEW_WAIT, "paw-reviewer"),
    "review-local": (State.VERIFYING, "paw-reviewer"),
    "prreview": (State.REVIEWING, "paw-reviewer"),
    "devcheck": (State.DEV_VERIFYING, "paw-e2e"),
}


def repository_workspace(cfg, repository: str) -> Path:
    owner, _, name = repository.partition("/")
    if (not re.fullmatch(r"[a-zA-Z0-9-]+", owner) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name)
            or name in (".", "..") or repository not in cfg.raw.get("repos", {})):
        raise ValueError("Select an owner/repository configured in paw.")
    root = worktree_root(cfg.home.resolve(), repository)
    if root.resolve() != root:
        raise ValueError("The factory workspace must be inside the local paw worktrees directory.")
    return root


class LeaseLost(ValueError):
    """The task is no longer assigned to this session."""


def expire(conn, now):
    # A session may still have the worktree open. Do not automatically give the same task
    # to a second session after expiry.
    conn.execute(
        "UPDATE worker_tasks SET state = 'failed', output = 'Agent session lease expired.' "
        "WHERE state = 'running' AND (deadline IS NULL OR deadline <= ?)", (now,),
    )


def interrupt(conn):
    conn.execute("UPDATE worker_tasks SET state = 'failed', output = 'The operator stopped the task queue.' "
                 "WHERE state = 'running'")


def _workspace(value):
    return os.path.normcase(str(Path(value).expanduser().resolve())) if value else None


def _find(conn, key):
    return conn.execute("SELECT id FROM current_worker_tasks WHERE task_key = ?", (key,)).fetchone()


def _progress(conn, task_id, phase):
    # Only compare samples of the same task. Claims and lease heartbeats
    # update the dashboard counter but do not reset the stall timer.
    observed = phase in ("tool", "finishing")
    previous = None
    if observed:
        previous = conn.execute(
            "SELECT event_count, NULL FROM worker_progress WHERE task_id=?", (task_id,)
        ).fetchone()
    count, at = conn.execute(
        "INSERT INTO worker_progress(task_id, phase, event_count, updated_at, agent_states) "
        "VALUES (?, ?, 1, ?, '[]') ON CONFLICT(task_id) DO UPDATE SET "
        "phase = excluded.phase, event_count = worker_progress.event_count + 1, updated_at = excluded.updated_at "
        "RETURNING event_count, updated_at",
        (task_id, phase, db.now()),
    ).fetchone()
    if observed:
        _, increased_at = advance(previous, count, at)
        if increased_at is not None:
            record_work(conn, task_id, increased_at)


class TaskQueue:
    def __init__(self, cfg):
        self._cfg = cfg
        self._db = cfg.db_path
        self._home = cfg.home
        self._stop = cfg.stop_flag
        self._settings = cfg.task_queue

    def find(self, key):
        with closing(db.connect(self._db)) as conn:
            row = _find(conn, key)
            return row["id"] if row else None

    def ensure_task(self, key, profile, title, body, workspace=None, priority=0):
        if self._settings is None:
            raise RuntimeError(QUEUE_REQUIRED)
        if known := self.find(key):
            return known
        if instructions := self._settings.profile_instructions.get(profile):
            content = (self._home / Path(instructions).expanduser()).read_text(encoding="utf-8")
            body = f"Worker instructions configured by the host operator:\n{content}\n\n{body}"
        with closing(db.connect(self._db)) as conn, repo.tx(conn):
            if row := _find(conn, key):
                return row["id"]
            task_id = uuid.uuid4().hex
            job_id, _, _ = key.partition(":")
            job = conn.execute("SELECT state FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            state = "cancelled" if job and job["state"] == "CANCELLED" else "queued"
            conn.execute(
                "INSERT INTO worker_tasks(id, task_key, backend, profile, title, body, workspace, priority, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, key, QUEUE, profile, title, body, _workspace(workspace), priority, state),
            )
            return task_id

    def result(self, task_id):
        with closing(db.connect(self._db)) as conn:
            expire(conn, time.time())
            row = conn.execute("SELECT state, output FROM worker_tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return TaskResult("failed", "Task could not be found. Retry it in paw.")
        if row["state"] in ("queued", "running"):
            return TaskResult("pending")
        return TaskResult("failed" if row["state"] == "cancelled" else row["state"], row["output"])

    def cancel_job(self, job_id):
        with closing(db.connect(self._db)) as conn:
            repo.cancel_worker_tasks(conn, job_id)

    def pending(self, conn):
        return [dict(row) for row in conn.execute(
            "SELECT id, profile, title, workspace, priority FROM current_worker_tasks WHERE state = 'queued' "
            "ORDER BY priority DESC, task_order"
        )]

    def counts(self, conn):
        expire(conn, time.time())
        counts = dict(conn.execute(
            "SELECT state, COUNT(*) FROM current_worker_tasks WHERE state IN ('queued', 'running') GROUP BY state"
        ))
        return {state: counts.get(state, 0) for state in ("queued", "running")}

    def claim(self, owner, workspace, *, repository=None):
        if self._settings is None:
            raise ValueError(QUEUE_REQUIRED)
        root = _workspace(workspace)
        repository_root = repository_workspace(self._cfg, repository) if repository is not None else None
        with closing(db.connect(self._db)) as conn, repo.tx(conn):
            if self._stop.exists():
                return None
            now = time.time()
            expire(conn, now)
            active = conn.execute("SELECT workspace FROM worker_tasks WHERE state = 'running'").fetchall()
            busy = {_workspace(row["workspace"]) for row in active if row["workspace"]}
            if len(active) >= self._settings.max_concurrent or root in busy:
                return None
            if repository_root is not None:
                task = self._repository_candidate(conn, repository, repository_root, busy)
            else:
                candidates = conn.execute(
                    "SELECT id, task_key, profile, title, body, workspace FROM current_worker_tasks "
                    "WHERE state = 'queued' AND ((workspace IS NULL OR workspace = '') = ?) "
                    "ORDER BY priority DESC, task_order", (root is None,),
                )
                task = next((row for row in candidates if _workspace(row["workspace"]) == root), None)
            if task is None:
                return None
            stage = _stage(task["task_key"])
            writable = stage in ("impl", "tdd-tests")
            path = _workspace(task["workspace"])
            if (writable and path is None) or (path is not None and not Path(path).is_dir()):
                raise ValueError("The task's local worktree is unavailable.")
            deadline = now + self._settings.lease_seconds
            conn.execute("UPDATE worker_tasks SET state = 'running', deadline = ? WHERE id = ?",
                         (deadline, task["id"]))
            conn.execute("INSERT INTO task_claims(task_id, owner) VALUES (?, ?)", (task["id"], owner))
            _progress(conn, task["id"], "claimed")
            return {"id": task["id"], "profile": task["profile"], "title": task["title"],
                    "body": task["body"], "workspace": path, "writable": writable, "stage": stage,
                    "agent": STAGES[stage][1] if stage in STAGES else None,
                    "lease_seconds": self._settings.lease_seconds}

    @staticmethod
    def _repository_candidate(conn, repository, root, busy):
        issue_prefix, review_prefix = f"gh:{repository}#", f"review:{repository}#"
        candidates = conn.execute(
            "SELECT t.id, t.task_key, t.profile, t.title, t.body, t.workspace, j.state AS job_state "
            "FROM current_worker_tasks t JOIN jobs j ON j.job_id = substr(t.task_key, 1, instr(t.task_key, ':') - 1) "
            "WHERE t.state = 'queued' AND t.workspace IS NOT NULL AND t.workspace <> '' "
            "AND (substr(j.thread_key, 1, ?) = ? OR substr(j.thread_key, 1, ?) = ?) "
            "ORDER BY t.priority DESC, t.task_order",
            (len(issue_prefix), issue_prefix, len(review_prefix), review_prefix),
        )
        for task in candidates:
            path = Path(task["workspace"])
            stage = STAGES.get(_stage(task["task_key"]))
            if (stage and task["job_state"] == stage[0] and path.parent == root and _workspace(path) not in busy
                    and not path.is_symlink() and (path / ".git").is_file()):
                return task
        return None

    def report(self, owner, task_id, phase):
        if not isinstance(phase, str) or phase not in PHASES:
            raise ValueError("Choose working, tool, or finishing.")
        with closing(db.connect(self._db)) as conn, repo.tx(conn):
            self._verify_lease(conn, owner, task_id)
            conn.execute("UPDATE worker_tasks SET deadline = ? WHERE id = ?",
                         (time.time() + self._settings.lease_seconds, task_id))
            _progress(conn, task_id, phase)

    def release(self, owner, task_id):
        """Return work to the queue after the local runner has stopped its child process."""
        with closing(db.connect(self._db)) as conn, repo.tx(conn):
            self._verify_lease(conn, owner, task_id)
            conn.execute("DELETE FROM task_claims WHERE task_id = ?", (task_id,))
            conn.execute("UPDATE worker_tasks SET state = 'queued', deadline = NULL WHERE id = ?", (task_id,))

    def finish(self, owner, task_id, status, output, recommendation=""):
        if status not in ("done", "asked", "failed") or not isinstance(output, str):
            raise ValueError("Submit done, asked, or failed with a text result.")
        output = output.strip()
        if not output or len(output) > OUTPUT_LIMIT or (status == "asked" and len(output) > 4000):
            raise ValueError("Submit a non-empty result within the tool's length limit.")
        if not isinstance(recommendation, str) or len(recommendation) > 4000 or (recommendation and status != "asked"):
            raise ValueError("A recommendation may accompany a question.")
        if recommendation.strip():
            output += "\nPAW_RECOMMENDATION: " + recommendation.strip()
        elif status == "done" and output.startswith("{"):
            try:
                json.loads(output)
            except ValueError:
                pass
            else:
                output = f"```json\n{output}\n```"
        with closing(db.connect(self._db)) as conn, repo.tx(conn):
            existing = conn.execute(
                "SELECT t.state, t.output FROM worker_tasks t JOIN task_claims c ON c.task_id = t.id "
                "WHERE t.id = ? AND c.owner = ?", (task_id, owner),
            ).fetchone()
            if existing and tuple(existing) == (status, output):
                return
            self._verify_lease(conn, owner, task_id)
            conn.execute("UPDATE worker_tasks SET state = ?, output = ?, deadline = NULL WHERE id = ?",
                         (status, output, task_id))
            if status == "done":
                record_work(conn, task_id, db.now())

    def _verify_lease(self, conn, owner, task_id):
        if self._settings is None or self._stop.exists():
            raise LeaseLost("The paw queue is paused. Stop this subagent's work.")
        if not conn.execute(
            "SELECT 1 FROM worker_tasks t JOIN task_claims c ON c.task_id = t.id "
            "WHERE t.id = ? AND c.owner = ? AND t.state = 'running' AND t.deadline > ?",
            (task_id, owner, time.time()),
        ).fetchone():
            raise LeaseLost("This session no longer holds the task. Stop this subagent's work.")


def _stage(key: str) -> str:
    return key.partition(":")[2].partition(":")[0]
