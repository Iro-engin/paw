"""Read-only observations. Keep lease and counter baselines per task and per observer."""
from collections import defaultdict
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import math
from pathlib import Path
import re
import sqlite3

from paw.health.detect import diagnose
from paw.health.progress import advance, last_progress
from paw.health.pulse import read_pulse
from paw.health.waits import classify
from paw.jobs.state import State, TERMINAL


def _time(value):
    with suppress(OSError, TypeError, ValueError, OverflowError):
        if isinstance(value, str):
            stamp = datetime.fromisoformat(value)
            return stamp.astimezone(UTC) if stamp.tzinfo else None
        # A boolean must not be accepted as a one-second epoch offset.
        if type(value) in (int, float):
            return datetime.fromtimestamp(value, UTC)
    return None


def _latest(first, second):
    """Both sources are optional; compare actual instants, not timestamp text."""
    return max((stamp for stamp in (first, second) if stamp is not None), default=None)


def _iso(stamp):
    return stamp.isoformat() if stamp is not None else None


@dataclass
class _Sample:
    deadline: float | None = None
    heartbeat: datetime | None = None
    count: int | None = None
    last_work: datetime | None = None

    def observe(self, task, now):
        lease = task["deadline"]
        # The first deadline establishes a baseline only. Never use it as
        # a heartbeat, or erase an observed heartbeat just because time passed.
        if type(lease) not in (float, int) or not math.isfinite(lease):
            self.deadline = self.heartbeat = None
        else:
            if self.deadline is None or lease < self.deadline:
                self.heartbeat = None
            elif lease > max(self.deadline, now.timestamp()):
                self.heartbeat = now
            self.deadline = lease
        count = task["event_count"]
        # A gap removes the baseline, not the time of the last known event.
        if isinstance(count, int) and count >= 0:
            previous = (self.count, self.last_work)
            self.count, candidate = advance(previous, count, _time(task["updated_at"]))
            if task["phase"] in ("tool", "finishing"):
                self.last_work = _latest(self.last_work, candidate)
        else:
            self.count = None
        return self.heartbeat, self.last_work


class Observer:
    def __init__(self, path, heartbeat_limit=60, stall_limit=120):
        if min(heartbeat_limit, stall_limit) <= 0:
            raise ValueError("limits must be positive")
        self.uri = Path(path).resolve().as_uri() + "?mode=ro"
        self.limits = heartbeat_limit, stall_limit
        self._samples = {}

    def read(self, now):
        with closing(sqlite3.connect(self.uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            pulse, status = read_pulse(conn)
            rows, active = [], {}
            tasks = defaultdict(list)
            for task in conn.execute(
                "SELECT substr(t.task_key,1,instr(t.task_key,':')-1) AS job_id,"
                "t.id,t.state,t.deadline,p.event_count,p.phase,p.updated_at "
                "FROM current_worker_tasks t LEFT JOIN worker_progress p ON p.task_id=t.id "
                "WHERE t.state IN ('running','queued') ORDER BY t.task_order"
            ):
                tasks[task["job_id"]].append(task)
            for job in conn.execute(
                "SELECT job_id,thread_key,state,json_array_length(checkpoint,'$.questions') AS asked,"
                "json_extract(checkpoint,'$.waiting_on') AS waiting_on,"
                # json_extract alone turns JSON booleans into epoch seconds 0 and 1.
                "CASE WHEN json_type(checkpoint,'$.waiting_since') IN ('integer','real','text') "
                "THEN json_extract(checkpoint,'$.waiting_since') END AS waiting_since,"
                "CASE WHEN state='RETRY_WAIT' AND json_type(checkpoint,'$.retry_at') IN ('integer','real','text') "
                "THEN json_extract(checkpoint,'$.retry_at') END AS retry_at "
                "FROM jobs WHERE state NOT IN (?,?) ORDER BY rowid", tuple(TERMINAL)
            ):
                jid = job["job_id"]
                checkpoint = {"questions": job["asked"], "waiting_on": job["waiting_on"]}
                step = conn.execute(
                    "SELECT at FROM job_history WHERE job_id=? AND from_state IS NOT to_state "
                    "ORDER BY id DESC LIMIT 1", (jid,)
                ).fetchone()
                transition = _time(step["at"]) if step else None
                progress = _time(last_progress(conn, jid))
                match = re.fullmatch(r"gh:[^#]+#([0-9]{1,12})", job["thread_key"])
                for task in tasks.get(jid, [None]):
                    reason = classify(job["state"], checkpoint, task["state"] if task else None)
                    heartbeat, work = None, progress
                    since = transition
                    # A new blocker may leave the workflow state unchanged.
                    if reason in ("capacity", "dependency"):
                        since = _time(job["waiting_since"]) or transition
                    elif task is not None and reason == "running":
                        key = task["id"]
                        sample = replace(self._samples[key]) if key in self._samples else _Sample()
                        heartbeat, observed = sample.observe(task, now)
                        active[key] = sample
                        work = _latest(progress, observed)
                    waiting = reason not in ("unknown", "running")
                    mode = "waiting" if waiting else reason
                    rows.append({
                        "issue": int(match[1]) if match else None,
                        "stage": job["state"] if job["state"] in State else "unknown",
                        "heartbeat_at": _iso(heartbeat),
                        "progress_at": _iso(work),
                        "reason": reason,
                        "wait_seconds": max(0, int((now - since).total_seconds())) if waiting and since else None,
                        "retry_at": _iso(_time(job["retry_at"])),
                        "status": diagnose(now, heartbeat, work, mode, *self.limits),
                    })
            self._samples = active
            return {"at": _iso(now), "scheduler": {"at": _iso(pulse), "status": status}, "rows": rows}
