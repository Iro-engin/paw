"""One pass over all active jobs: each advances at most one step.

A job whose step raises is isolated: the error is recorded and, after repeated
failures, the job is parked in BLOCKED. Other jobs keep moving (§5, §7.1).
"""

import logging
import os
import time

from paw import locks
from paw.jobs.state import HOLDS, TERMINAL, State
from paw.orchestrator import (base_watch, build, ci_freeze, dev_verify, gate_triage, lane, plan,
                              pr_review, schedule, ship)
from paw.orchestrator.job import load, move, save
from paw.orchestrator.ports import BrowserHung
from paw.store import repo

log = logging.getLogger("paw.tick")
MAX_STEP_ERRORS = 3
# A browser hang is the shared browser's problem, not the job's; it retries on
# the next tick. Only hours of hangs (36 ticks x 5 min) hold the job, with that reason.
MAX_BROWSER_HANGS = 36
MAX_STEPS = 4      # quick transitions per job per tick
# Only the steps before any remote write chain within a tick. After a push GitHub needs time to
# recompute mergeability and checks, so PR states wait for the next tick.
_CHAIN_INTO = frozenset({State.TRIAGED, State.RESEARCHING, State.SPEC_READY, State.IMPLEMENTING,
                         State.REVIEWING})
# Stop stepping before the cron script's 600 s limit; the rest go first next tick.
BUDGET_S = 300   # leaves room for one slow step (commands time out at 120 s)
RESUME_KEY = "tick:resume"

_STEPS = {
    State.DISCOVERED: plan.discovered,
    State.TRIAGED: plan.triaged,
    State.RESEARCHING: plan.researching,
    State.SPEC_READY: plan.spec_ready,
    State.IMPLEMENTING: build.implementing,
    State.VERIFYING: build.verifying,
    State.PR_READY: ship.pr_ready,
    State.REVIEW_WAIT: ship.review_wait,
    State.DEV_VERIFYING: dev_verify.dev_verifying,
    State.REVIEWING: pr_review.reviewing,
}


def active_job_ids(conn, ctx=None) -> list[str]:
    """Finish existing work before new intake, with an inspectable reason for each rank."""
    return [r["job"] for r in schedule.ranked(conn, getattr(ctx, "repo_cfg", None) or {})]


JOB_LOCK_TTL_S = 600


def _step(conn, ctx, job_id: str) -> str:
    """Advance one job, unless the tick or the lane watch is already stepping it."""
    holder = f"step-{os.getpid()}"
    if not locks.acquire(conn, f"job:{job_id}", holder, JOB_LOCK_TTL_S):
        return "busy"
    try:
        return _advance(conn, ctx, job_id)
    finally:
        locks.release(conn, f"job:{job_id}", holder)


def _advance(conn, ctx, job_id: str) -> str:
    """Quick transitions chain within the tick until the job waits."""
    for _ in range(MAX_STEPS):
        job = load(conn, job_id)
        state = State(job.row["state"])
        if state in TERMINAL or state in HOLDS:
            break
        try:
            _STEPS[state](conn, ctx, job)
        except BrowserHung as e:
            log.warning("browser hung: job %s in %s: %r", job_id[:8], state, e,
                        extra={"job_id": job_id, "state": state, "error": repr(e)})
            job = load(conn, job_id)
            job.data["browser_hangs"] = job.data.get("browser_hangs", 0) + 1
            job.data["last_error"] = repr(e)[:500]
            if job.data["browser_hangs"] >= MAX_BROWSER_HANGS:
                move(conn, job, State.BLOCKED, f"browser kept hanging for {MAX_BROWSER_HANGS} ticks: {e!r}"[:300])
            else:
                save(conn, job)
            return "error"
        except Exception as e:
            log.warning("step failed: job %s in %s: %r", job_id[:8], state, e,
                        extra={"job_id": job_id, "state": state, "error": repr(e)})
            job = load(conn, job_id)
            job.data["step_errors"] = job.data.get("step_errors", 0) + 1
            job.data["last_error"] = repr(e)[:500]
            # Classify before clipping the history entry. Do not multiply the
            # network budget by MAX_STEP_ERRORS or retry an explicit denial.
            if plan.is_hard_failure(repr(e)):
                move(conn, job, State.BLOCKED, f"permanent error: {e!r}"[:300])
            elif plan.is_network_failure(repr(e)):
                move(conn, job, State.BLOCKED, f"network failure: {e!r}"[:300])
            elif job.data["step_errors"] >= MAX_STEP_ERRORS:
                move(conn, job, State.BLOCKED, f"step kept failing: {e!r}"[:300])
            else:
                save(conn, job)
            return "error"
        new = load(conn, job_id).row["state"]
        if new == state or new not in _CHAIN_INTO:
            break
    return "ok"


def _housekeeping(conn, ctx):
    def hold_blocked():
        for (job_id,) in conn.execute("SELECT job_id FROM jobs WHERE state = 'BLOCKED'").fetchall():
            plan.hold_if_transient(conn, ctx, job_id)
    chores = [("resume_signed_in", lambda: dev_verify.resume_signed_in(conn, ctx)),
              ("keep_signed_in", lambda: dev_verify.keep_signed_in(conn, ctx))] if ctx.dev else []
    return chores + [
        ("watch_base", lambda: base_watch.watch(conn, ctx)),
        ("ci_freeze", lambda: ci_freeze.refresh(conn, ctx)),
        ("continue_batches", lambda: plan.continue_batches(conn, ctx)),
        ("close_finished", lambda: plan.close_finished(conn, ctx)),
        ("close_rejected_prs", lambda: plan.close_rejected_prs(conn, ctx)),
        ("stop_rejected_workers", lambda: plan.stop_rejected_workers(conn, ctx)),
        ("clean_worktrees", lambda: plan.clean_finished_worktrees(conn, ctx)),
        ("hold_blocked", hold_blocked),
        ("preapprove", lambda: plan.apply_preapprovals(conn, ctx)),
        ("triage", lambda: gate_triage.run(conn, ctx)),
        ("stale_waits", lambda: plan.flag_stale_waits(conn, ctx)),
        ("release_held", lambda: plan.release_held(conn, ctx)),
        ("release_retries", lambda: plan.release_retries(conn, ctx)),
        ("release_stale_lanes", lambda: lane.release_stale(conn)),
    ]


def tick(conn, ctx, budget_s: float = BUDGET_S) -> dict[str, str]:
    """Advance every active job within the budget, urgent issues first. A tick that runs out
    of time records where it stopped, and the next tick starts there, so every job gets a turn."""
    started = time.monotonic()
    outcome = {}
    for name, chore in _housekeeping(conn, ctx):
        try:
            chore()
        except Exception as e:                       # one broken chore must not stop every job
            log.warning("housekeeping failed: %s: %r", name, e, exc_info=True,
                        extra={"chore": name, "error": repr(e)})
    rows = schedule.next_order(schedule.ranked(conn, getattr(ctx, "repo_cfg", None) or {}),
                               repo.get_cursor(conn, RESUME_KEY))
    head = {r["job"] for r in rows if r["priority"] == 100}
    repo.set_cursor(conn, RESUME_KEY, "")
    for row in rows:
        job_id = row["job"]
        if time.monotonic() - started >= budget_s and job_id not in head:
            if not any(v == "deferred" for v in outcome.values()):
                repo.set_cursor(conn, RESUME_KEY, job_id)
            outcome[job_id] = "deferred"
            continue
        outcome[job_id] = _step(conn, ctx, job_id)
        plan.hold_if_transient(conn, ctx, job_id)
    return outcome


def lane_watch(conn, ctx) -> dict[str, str]:
    """Step the head of each repository's merge lane."""
    outcome = {}
    review = [j for j in active_job_ids(conn, ctx)
              if load(conn, j).row["state"] == State.REVIEW_WAIT]
    for repo_name in getattr(ctx, "repo_cfg", None) or {}:
        holder = lane.holder(conn, repo_name)
        line = [holder] if holder else [
            j for j in review if load(conn, j).row["thread_key"].startswith(f"gh:{repo_name}#")]
        for job_id in line:
            outcome[job_id] = _step(conn, ctx, job_id)
            plan.hold_if_transient(conn, ctx, job_id)
            if holder or lane.holder(conn, repo_name):
                break
    return outcome
