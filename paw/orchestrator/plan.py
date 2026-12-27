"""DISCOVERED -> TRIAGED -> RESEARCHING -> SPEC_READY -> IMPLEMENTING."""

import json
import logging
import os
import re
from contextlib import nullcontext
from pathlib import Path

from paw import control
from paw.config import TEMP_DEPENDENCY_PREFIXES
from paw.effects import outbox
from paw.events.schema import Event
from paw.jobs.state import HOLDS, TERMINAL, State
from paw.orchestrator import base_watch, ci_freeze, prompts, quality, roles, triage
from paw.orchestrator.job import JobView, ask_owner, asked, fresh, granted, load, move, save
from paw.policy.engine import Action, Decision
from paw.store import repo as store
from paw.store.db import now

log = logging.getLogger("paw.plan")

MAX_SPEC_TRIES = 3
MAX_BATCHES = 20


def _fixes_base(conn, ctx, job: JobView) -> bool:
    """Base-branch recovery work has priority over ordinary work."""
    if "fixes_base" not in job.data:
        name, number = job.repo_issue
        title, _ = ctx.github.issue(name, number)
        job.data["fixes_base"] = base_watch.recovery_title(title, ctx.policy.base_for(name))
        save(conn, job)
    return job.data["fixes_base"]


def discovered(conn, ctx, job: JobView) -> None:
    if job.row["thread_key"].startswith("review:"):
        from paw.orchestrator.pr_review import pr_of
        target = pr_of(job)
        if target is None or target[0] not in ctx.repo_cfg:
            move(conn, job, State.CANCELLED, "review repository is not allowlisted")
            return
        move(conn, job, State.REVIEWING, "review requested")
        return
    if job.repo_issue is None:
        move(conn, job, State.TRIAGED, "chat request")
        return
    repo, num = job.repo_issue
    if num in (ctx.repo_cfg.get(repo, {}).get("skip_issues") or []):
        # Left for people (external work such as ordering a diagnosis).
        move(conn, job, State.CANCELLED, "owner: paw はこの issue を扱わない (skip_issues)")
        return
    if _left_open_for_criteria(conn, job):
        move(conn, job, State.CANCELLED, "作業は完了済み。issue は完了条件の残り (人の作業) のため開けてあるだけ")
        return
    if ci_freeze.holds(conn, repo, num, job.data) and not _fixes_base(conn, ctx, job) \
            or held_by_wip(conn, ctx, job):
        return
    cfg = ctx.repo_cfg.get(repo, {})
    urgent = is_urgent(conn, ctx, repo, num)
    # Without an opt-in label to enforce, a full repo waits before spending GitHub calls.
    if not cfg.get("intake_label") and full(conn, ctx, repo, urgent=urgent):
        return
    is_pr, labels = ctx.github.issue_meta(repo, num)
    if is_pr:
        move(conn, job, State.CANCELLED, "pull request threads are followed by their issue job")
        return
    label = ctx.repo_cfg.get(repo, {}).get("intake_label")
    if label and label not in labels:
        move(conn, job, State.CANCELLED, f"issue lacks the opt-in label {label!r}")
        return
    if full(conn, ctx, repo, urgent=urgent) or (not urgent and _slot_waiting(conn, repo)):
        return
    first = ctx.repo_cfg.get(repo, {}).get("priority") or []
    if not urgent and num not in first and _priority_waiting(conn, repo, first):
        return
    move(conn, job, State.TRIAGED, "urgent (owner's top priority)" if urgent else "github request")


def is_urgent(conn, ctx, repo: str, num: int) -> bool:
    """The owner's top priority, and a broken base branch: not held by the repo cap."""
    return num in (ctx.repo_cfg.get(repo, {}).get("urgent") or []) or num in base_watch.urgent(conn, repo)


def _priority_waiting(conn, repo: str, numbers) -> bool:
    keys = [f"gh:{repo}#{n}" for n in numbers]
    if not keys:
        return False
    marks = ",".join("?" * len(keys))
    return conn.execute(
        f"SELECT 1 FROM jobs WHERE state = ? AND thread_key IN ({marks}) LIMIT 1",
        (State.DISCOVERED, *keys),
    ).fetchone() is not None


# Only a job that runs (or is about to run) a worker takes a working slot.
# SPEC_READY waits for another PR's merge or for a slot; REVIEW_WAIT for review, CI or the merge
# lane; DEV_VERIFYING for dev. None of them uses a worker until it moves back into these states.
WORKING = frozenset({State.TRIAGED, State.RESEARCHING, State.IMPLEMENTING, State.VERIFYING,
                     State.PR_READY})
SLOT_WAIT = "slot"


def busy(conn, repo: str) -> int:
    """Jobs of a repo that are being worked by a worker (a job held by the open-PR limit is not)."""
    marks = ",".join("?" * len(WORKING))
    return conn.execute(
        f"SELECT COUNT(*) FROM jobs WHERE thread_key LIKE ? AND state IN ({marks}) "
        "AND json_extract(checkpoint, '$.wip_hold') IS NULL",
        (f"gh:{repo}#%", *WORKING),
    ).fetchone()[0]


def _slot_waiting(conn, repo: str) -> bool:
    """A finished spec is ready to start and only waits for a slot: it goes before new intake."""
    for (cp,) in conn.execute("SELECT checkpoint FROM jobs WHERE thread_key LIKE ? AND state = ?",
                              (f"gh:{repo}#%", State.SPEC_READY)):
        if json.loads(cp or "{}").get("waiting_on") == SLOT_WAIT:
            return True
    return _pr_slot_waiting(conn, repo)


def _pr_slot_waiting(conn, repo: str, now_ts: float | None = None) -> bool:
    """An open PR waiting only for a slot takes priority over a new issue."""
    import time as _time
    now_ts = now_ts or _time.time()
    marks = ",".join("?" * len(WORKING))
    return conn.execute(
        f"SELECT 1 FROM jobs WHERE thread_key LIKE ? AND state = ? "
        "AND json_extract(checkpoint, '$.pr') IS NOT NULL "
        f"AND (json_extract(checkpoint, '$.slot_wait') OR (resume_state IN ({marks}) "
        "AND (json_extract(checkpoint, '$.retry_queued') "
        "OR COALESCE(json_extract(checkpoint, '$.retry_at'), 0) <= ?))) LIMIT 1",
        (f"gh:{repo}#%", State.RETRY_WAIT, *WORKING, now_ts)).fetchone() is not None


def open_prs(conn, repo: str) -> int:
    """Count paw's outstanding PRs from durable job state."""
    marks = ",".join("?" * len(TERMINAL))
    return conn.execute(
        f"SELECT COUNT(*) FROM jobs WHERE thread_key LIKE ? AND state NOT IN ({marks}) "
        "AND state != ? "
        "AND json_extract(checkpoint, '$.pr') IS NOT NULL "
        "AND json_extract(checkpoint, '$.merged_at') IS NULL "
        "AND json_extract(checkpoint, '$.merge_hold') IS NULL",
        (f"gh:{repo}#%", *TERMINAL, State.HUMAN_REQUIRED)).fetchone()[0]


def wip_hold(conn, ctx, job: JobView) -> str | None:
    """Hold jobs without a PR once the repository reaches its open-PR limit."""
    if job.repo_issue is None or job.data.get("pr") or job.data.get("revert_of"):
        return None
    repo, num = job.repo_issue
    cap = ctx.repo_cfg.get(repo, {}).get("max_open_prs")
    # The repository's urgent list also bypasses the ordinary WIP cap.
    if cap is None or num in ci_freeze.broken(conn, repo).values() or is_urgent(conn, ctx, repo, num):
        return None
    n = open_prs(conn, repo)
    if n < cap:
        return None
    return f"open PR が {n} 件で上限 ({cap}) に達しているため新規着手を保留 (既存 PR の merge を優先)"


def held_by_wip(conn, ctx, job: JobView) -> bool:
    """Record (on change) why the job is held by the open-PR limit; True while it is."""
    why = wip_hold(conn, ctx, job)
    if job.data.get("wip_hold") != why:
        if why:
            job.data["wip_hold"] = why
        else:
            job.data.pop("wip_hold", None)
        save(conn, job)
    return why is not None


# Reclaim finished worktrees after a grace period.
WORKTREE_KEEP_S = 3600
CLEAN_BUDGET_S = 120              # per tick; what is left goes next tick
FOREIGN_EVERY_S = 3600            # one `gh pr list` per hour for the session worktree sweep
FOREIGN_IDLE_S = 6 * 3600         # a session worktree touched within this may still be live
FOREIGN_CURSOR = "clean:foreign"
_JOB_DIR = re.compile(r"^paw_job-(?P<id>[0-9a-f]{8})$")
_PR_DIR = re.compile(r"^pr-(?P<num>\d+)-(?P<sha>[0-9a-f]{12})$")


def clean_finished_worktrees(conn, ctx, now_ts: float | None = None,
                             budget_s: float | None = CLEAN_BUDGET_S) -> None:
    import time as _time
    now_ts = now_ts or _time.time()
    started = _time.monotonic()
    done: set[str] = set()

    def over() -> bool:
        return budget_s is not None and _time.monotonic() - started >= budget_s

    marks = ",".join("?" * len(TERMINAL))
    for (job_id,) in conn.execute(f"SELECT job_id FROM jobs WHERE state IN ({marks})",
                                  tuple(TERMINAL)).fetchall():
        if over():
            return
        job = load(conn, job_id)
        path = job.data.get("worktree")
        if not path or job.data.get("worktree_removed"):
            continue
        if now_ts - _ended(conn, job_id, job.row["updated_at"]) < WORKTREE_KEEP_S:
            continue
        if _drop(conn, ctx, path, f"job {job_id[:8]} {job.row['state']} for over an hour"):
            job.data["worktree_removed"] = True
            save(conn, job)
        done.add(path)
    for path, used in ctx.workspace.entries():
        if over():
            return
        if path in done:
            continue
        reason = _reap_reason(conn, Path(path), now_ts, used)
        if reason and _drop(conn, ctx, path, reason):
            _mark_removed(conn, path)
    _sweep_foreign(conn, ctx, now_ts)


def _ts(stamp: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _ended(conn, job_id: str, updated_at: str) -> float:
    """When the job reached its terminal state. Not updated_at: a finished job is saved again
    later (issue closed, next batch queued), which kept pushing its hour back."""
    marks = ",".join("?" * len(TERMINAL))
    row = conn.execute(f"SELECT MAX(at) FROM job_history WHERE job_id = ? AND to_state IN ({marks})",
                       (job_id, *TERMINAL)).fetchone()
    return _ts(row[0] or updated_at)


def _drop(conn, ctx, path: str, reason: str) -> bool:
    """Remove one worktree unless it holds uncommitted work; a failure is logged, not raised."""
    try:
        if conn.execute("SELECT 1 FROM worker_tasks WHERE workspace = ? AND state = 'running' LIMIT 1",
                        (os.path.normcase(str(Path(path).resolve())),)).fetchone():
            return False
        if not Path(path).name.startswith(TEMP_DEPENDENCY_PREFIXES) and ctx.workspace.dirty(path):
            log.warning("worktree kept: uncommitted work: %s (%s)", path, reason)
            return False
        ctx.workspace.remove(path)
    except Exception:  # noqa: BLE001 - one stuck worktree must not stop the rest
        log.warning("worktree removal failed: %s (%s)", path, reason, exc_info=True)
        return False
    log.info("worktree removed: %s (%s)", path, reason)
    return True


def _reap_reason(conn, path: Path, now_ts: float, used: float) -> str | None:
    """Why the directory under the worktrees root may go now, or None to keep it."""
    name, repo_name = path.name, path.parent.name.replace("__", "/", 1)
    idle = now_ts - used >= WORKTREE_KEEP_S
    if name.startswith(TEMP_DEPENDENCY_PREFIXES):
        return "temp node_modules leftover unused for an hour" if idle else None
    if m := _JOB_DIR.match(name):
        rows = conn.execute("SELECT job_id, state, updated_at FROM jobs WHERE job_id LIKE ?",
                            (m["id"] + "%",)).fetchall()
        if not rows:
            return "no job owns it; unused for an hour" if idle else None
        if any(r["state"] not in TERMINAL for r in rows):
            return None
        if all(now_ts - _ended(conn, r["job_id"], r["updated_at"]) >= WORKTREE_KEEP_S
               for r in rows):
            return f"job {rows[0]['state']} for over an hour"
        return None
    if m := _PR_DIR.match(name):
        if not idle:
            return None
        rows = conn.execute("SELECT job_id, state, resume_state, updated_at, checkpoint FROM jobs WHERE thread_key = ?",
                            (f"review:{repo_name}#{m['num']}",)).fetchall()
        for r in rows:
            cp = json.loads(r["checkpoint"] or "{}")
            head = cp.get("reviewing_sha") or cp.get("sha")
            if head and not head.startswith(m["sha"]):
                continue
            if head and State.REVIEWING in (r["state"], r["resume_state"]):
                return None
            if (r["state"] in TERMINAL
                    and now_ts - _ended(conn, r["job_id"], r["updated_at"]) < WORKTREE_KEEP_S):
                return None
        return "PR worktree unused for an hour"
    return None                               # node_modules (shared cache) and anything unknown


def _mark_removed(conn, path: str) -> None:
    for (job_id,) in conn.execute("SELECT job_id FROM jobs WHERE json_extract(checkpoint, "
                                  "'$.worktree') = ?", (path,)).fetchall():
        job = load(conn, job_id)
        job.data["worktree_removed"] = True
        save(conn, job)


def _sweep_foreign(conn, ctx, now_ts: float) -> None:
    roots = getattr(ctx, "extra_worktree_roots", None) or []
    last = store.get_cursor(conn, FOREIGN_CURSOR)
    if not roots or (last and now_ts - float(last) < FOREIGN_EVERY_S):
        return
    store.set_cursor(conn, FOREIGN_CURSOR, str(now_ts))
    states: dict[str, dict[str, str]] = {}
    for r in roots:
        try:
            if r["repo"] not in states:
                states[r["repo"]] = ctx.github.pr_states(r["repo"])
            for path, reason in ctx.workspace.sweep_foreign(
                    r["path"], states[r["repo"]], now_ts, FOREIGN_IDLE_S,
                    ignore_deleted=r.get("ignore_deleted_paths") or [],
                    base_branch=ctx.repo_cfg.get(r["repo"], {}).get("base")):
                log.info("worktree removed: %s (%s)", path, reason)
        except Exception:  # noqa: BLE001 - one root must not stop the others
            log.warning("session worktree sweep failed: %s", r.get("path"), exc_info=True)


def full(conn, ctx, repo: str, *, urgent: bool = False) -> bool:
    """Check repository concurrency and available memory before starting a job."""
    cfg = ctx.repo_cfg.get(repo, {})
    cap = cfg.get("max_active")
    if not urgent and cap is not None and busy(conn, repo) >= cap:
        return True
    floor = cfg.get("min_free_memory_pct")
    if floor is None or ctx.free_memory_pct is None:
        return False
    per_job = cfg.get("memory_per_job_pct")
    allowed = ctx.memory_allowed.get(repo) if per_job else None
    if allowed is None:
        try:
            free = ctx.free_memory_pct()
        except Exception:  # noqa: BLE001 - an unreadable reading must not stop the worker
            log.warning("free memory reading failed; not holding work back", exc_info=True)
            return False
        if not per_job:
            return free < floor
        # The number of jobs follows the memory budget. One reading per tick
        # fixes how many may be active; a job started this tick counts before its memory shows.
        allowed = busy(conn, repo) + max(0, int((free - floor) // per_job))
        ctx.memory_allowed[repo] = allowed
    return busy(conn, repo) >= allowed


# A stop must not land on the owner. A stopped job goes straight back to work
# (fresh worker tasks), or, without room, is held (RETRY_WAIT) and resumed with growing pauses,
# ahead of new intake. Hard stops and exhausted network retries stay with the owner.
HOLD_BACKOFF_S = (0, 180, 600, 1800, 3600)
LONG_HOLD_S = 6 * 3600
# Network failures use a fixed pause and preserve the hold count.
NETWORK_HOLD_S = 180
MAX_NETWORK_RETRIES = 3
_NETWORK = ("error connecting to api.github.com", "dial tcp", "connection reset", "TLS handshake",
            "i/o timeout", "HTTP 502", "HTTP 503", "HTTP 504")
_HARD = ("never automated", "forbidden", "not an allowlisted repo", "only writes",
         "admin (protection", "paid execution budget or per-issue limit")
# tick stores exception reprs as well as plain messages. Classify explicit
# denials before network text without treating time budgets as spending limits.
_HARD_FAILURE = re.compile(
    r"\b(?:HTTP 40[13]|unauthorized|bad credentials|authentication failed|permanent error)\b"
    r"|(?:^|[:'\"]\s*|\b(?:cost|billing|monthly|execution|spending) )budget (?:exceeded|exhausted)\b"
    r"|認証切れ|予算超過|恒久エラー",
    re.IGNORECASE,
)
# A failed dev check filed a fix issue: re-running it before that fix lands fails the same way.
_DEV_FIX = re.compile(r"dev verification failed: .*; fix issue #(\d+)")


def is_hard_failure(reason: str) -> bool:
    folded = reason.casefold()
    return any(h in folded for h in _HARD) or bool(_HARD_FAILURE.search(reason))


def is_network_failure(reason: str) -> bool:
    folded = reason.casefold()
    return folded.startswith("network failure:") or any(m.casefold() in folded for m in _NETWORK)


def _network_hold(conn, job: JobView, now_ts: float) -> None:
    # Commit the reservation and transition together, even across competing ticks.
    with (nullcontext() if conn.in_transaction else store.tx(conn)):
        if store.get_job(conn, job.id)["version"] != job.row["version"]:
            return
        used = job.data.get("network_retries", 0)
        job.data.pop("step_errors", None)
        if used >= MAX_NETWORK_RETRIES:
            job.data.pop("retry_at", None)
            job.data.pop("retry_queued", None)
            job.data["network_exhausted"] = True
            reason = f"通信エラーの自動再試行が上限 {MAX_NETWORK_RETRIES} 回に到達。復旧確認後に手動再開"
            job.data["last_error"] = reason
            save(conn, job)
            store.note(conn, job.id, reason)
            return
        job.data["network_retries"] = used + 1
        job.data["retry_at"] = now_ts + NETWORK_HOLD_S
        move(conn, job, State.RETRY_WAIT,
             f"通信エラーで保留 (再試行 {used + 1}/{MAX_NETWORK_RETRIES})")


def hold_if_transient(conn, ctx, job_id: str, now_ts: float | None = None) -> None:
    import time as _time
    job = load(conn, job_id)
    if job.row["state"] != State.BLOCKED or job.data.get("network_exhausted"):
        return
    # Same-state notes do not replace the cause of the stop.
    reason = next((h["reason"] or "" for h in reversed(store.history(conn, job_id))
                   if h["from_state"] != h["to_state"]), "")
    if is_hard_failure(reason):
        return
    n = job.data.get("holds", 0)
    job.data["last_error"] = reason[:300]              # `paw flow` shows why it is held
    if is_network_failure(reason):
        _network_hold(conn, job, _time.time() if now_ts is None else now_ts)
        return
    fix = _DEV_FIX.search(reason)
    if fix:
        job.data["dev_fix"] = int(fix.group(1))
        job.data["retry_at"] = (now_ts or _time.time()) + PREREQ_RECHECK_S
        job.data.pop("step_errors", None)
        move(conn, job, State.RETRY_WAIT,
             f"修正 #{fix.group(1)} の close 待ち (close 後に dev を再確認): {reason}"[:300])
        return
    delay = HOLD_BACKOFF_S[n] if n < len(HOLD_BACKOFF_S) else LONG_HOLD_S
    job.data["holds"] = n + 1
    job.data["retry_at"] = (now_ts or _time.time()) + delay
    job.data.pop("step_errors", None)
    label = "長期保留" if n >= len(HOLD_BACKOFF_S) else f"保留 {n + 1}"
    move(conn, job, State.RETRY_WAIT, f"{label}: {reason}"[:300])


def _has_room(conn, ctx, job: JobView) -> bool:
    if job.repo_issue and full(conn, ctx, job.repo_issue[0],
                               urgent=is_urgent(conn, ctx, *job.repo_issue)):
        return False
    room = getattr(ctx.agents, "has_room", None)
    return room() if room else True


def release_held(conn, ctx, now_ts: float | None = None) -> None:
    """Resume held jobs whose pause is over, oldest due first, while there is room. A retry the
    owner queued does not sit out the pause, and an urgent issue does not wait for room."""
    import time as _time
    now_ts = _time.time() if now_ts is None else now_ts
    held = []
    for (job_id,) in conn.execute("SELECT job_id FROM jobs WHERE state = ?", (State.RETRY_WAIT,)):
        job = load(conn, job_id)
        due = 0 if job.data.get("retry_queued") else job.data.get("retry_at", 0)
        if due <= now_ts:
            held.append((due, job))
    # Work on an open PR takes a slot first.
    for _, _, job in sorted(((not job.data.get("pr"), due, job) for due, job in held),
                            key=lambda x: x[:2]):
        if job.data.get("slot_wait") and job.repo_issue and _ci_went_green(ctx, job):
            for k in ("slot_wait", "feedback", "retry_at", "retry_queued", "ci_fixed_attempt"):
                job.data.pop(k, None)
            back = job.row["resume_state"]
            move(conn, job, State.REVIEW_WAIT if back in WORKING else State(back),
                 "CI が後から緑になったので修正せず merge へ")
            continue
        if _dev_fix_open(ctx, job, now_ts):
            save(conn, job)
            continue
        if job.data.get("dev_fixes_closed"):
            save(conn, job)          # resume reloads the job; keep the closed fixes it recorded
        # A job that resumes into a wait (review / CI / merge lane, another PR, dev) needs no slot.
        if needs_worker(job) and (held_by_wip(conn, ctx, job) or held_by_prereq(conn, ctx, job)
                                  or not _has_room(conn, ctx, job)):
            continue
        resume(conn, job)


def _dev_fix_open(ctx, job: JobView, now_ts: float) -> bool:
    """True while the fix issue a failed dev check filed is open; an owner-queued retry runs anyway."""
    n = job.data.get("dev_fix")
    if n is None or job.data.get("retry_queued") or not job.repo_issue:
        return False
    try:
        done = ctx.github.prerequisite_done(job.repo_issue[0], n)
    except Exception:  # noqa: BLE001 - unreadable counts as open; the next look retries
        log.warning("fix issue #%s of job %s not readable; still waiting", n, job.id[:8],
                    exc_info=True)
        done = False
    if done:
        closed = job.data.setdefault("dev_fixes_closed", [])
        if n not in closed:
            closed.append(n)      # a failure after this files a new fix issue, not this one again
        return False
    job.data["retry_at"] = now_ts + PREREQ_RECHECK_S
    return True


def _ci_went_green(ctx, job: JobView) -> bool:
    from paw.orchestrator import ci_gate
    try:
        return ci_gate.went_green(ctx, job, job.repo_issue[0])
    except Exception as e:  # noqa: BLE001 - unreadable PR/check: keep waiting, the next tick looks again
        log.warning("CI recheck failed for job %s: %s", job.id, e)
        return False


def needs_worker(job: JobView) -> bool:
    return job.row["resume_state"] in WORKING or bool(job.data.get("slot_wait"))


# A job told to start after other PRs merge (after_prs) waits for them on every
# way into implementation, not only at SPEC_READY: a retry or resume used to start it, take a slot
# and park it again. The spec itself (read-only) may be written while it waits.
PREREQ_RECHECK_S = 600


def _prereq_ref(own_repo: str, ref) -> tuple[str, int]:
    """`N` is in the job's own repository, `owner/repo#N` in that one."""
    if isinstance(ref, str) and "#" in ref:
        other, n = ref.rsplit("#", 1)
        return other, int(n)
    return own_repo, int(ref)


def prereq_label(ref) -> str:
    return ref if isinstance(ref, str) and "#" in ref else f"#{ref}"


def prereq_pending(ctx, job: JobView) -> int | str | None:
    """The first prerequisite (PR not merged / issue not closed) the job still waits for."""
    if not job.repo_issue:
        return None
    for n in job.data.get("after_prs") or []:
        try:
            if not ctx.github.prerequisite_done(*_prereq_ref(job.repo_issue[0], n)):
                return n
        except Exception:  # noqa: BLE001 - unreadable counts as not done; the next look retries
            log.warning("prerequisite #%s of job %s not readable; still waiting", n, job.id[:8],
                        exc_info=True)
            return n
    return None


def _note_prereq(conn, job: JobView, n: int) -> None:
    _wait_on(conn, job, prereq_label(n))


def held_by_prereq(conn, ctx, job: JobView) -> bool:
    """A held job that would go back to a worker before its PR exists: it stays held."""
    if job.data.get("pr") or job.row["resume_state"] != State.IMPLEMENTING:
        return False
    n = prereq_pending(ctx, job)
    if n is not None:
        _note_prereq(conn, job, n)
    return n is not None


def park_for_prereq(conn, ctx, job: JobView) -> bool:
    """Before a worker task starts: with a prerequisite still open the job is held (no slot, no
    task) and looked at again when it is due. True when it was parked."""
    import time as _time
    if job.data.get("pr") or not job.data.get("after_prs"):
        return False
    n = prereq_pending(ctx, job)
    if n is None:
        return False
    _note_prereq(conn, job, n)
    job.data["retry_at"] = _time.time() + PREREQ_RECHECK_S
    move(conn, job, State.RETRY_WAIT, f"前提 {prereq_label(n)} の merge 待ち (merge 後に再開)")
    return True


def resume(conn, job: JobView) -> None:
    """A job held only for a slot goes to the worker with the feedback it was sent back with
    (its attempts are not reset: the wait spent none); any other held job is retried fresh."""
    if not job.data.pop("slot_wait", None):
        control.retry(conn, job.id)
        return
    job.data.pop("retry_queued", None)
    job.data.pop("retry_at", None)
    job.data["catch_up"] = True
    move(conn, job, State(job.row["resume_state"]), "作業枠が空いたので再開")
    if job.row["resume_state"] != State.IMPLEMENTING:
        job.data["attempt"] = job.data.get("attempt", 0) + 1
        move(conn, job, State.IMPLEMENTING, f"attempt {job.data['attempt']}")


def release_retries(conn, ctx) -> None:
    """Resume owner-queued retries oldest first, ahead of new intake but behind priority
    issues, within each repo's cap."""
    for job_id in [r[0] for r in conn.execute(
            "SELECT job_id FROM jobs WHERE state = ? ORDER BY created_at", (State.BLOCKED,))]:
        job = load(conn, job_id)
        if not job.data.get("retry_queued"):
            continue
        if needs_worker(job) and (held_by_wip(conn, ctx, job) or held_by_prereq(conn, ctx, job)):
            continue
        if needs_worker(job) and job.repo_issue:
            repo_name, num = job.repo_issue
            urgent = is_urgent(conn, ctx, repo_name, num)
            if full(conn, ctx, repo_name, urgent=urgent):
                continue
            if not urgent:
                if not job.data.get("pr") and _pr_slot_waiting(conn, repo_name):
                    continue
                first = ctx.repo_cfg.get(repo_name, {}).get("priority") or []
                if num not in first and _priority_waiting(conn, repo_name, first):
                    continue
        job.data.pop("retry_queued")
        save(conn, job)
        control.retry(conn, job_id)


CHILDREN_RECHECK_S = 3600
# Cap the number of parent issues rechecked on each tick to limit GitHub searches.
CHILD_CHECKS_PER_TICK = 6


def _umbrella(conn, job: JobView) -> bool:
    """paw split the issue into children, or found it already had some (an overview)."""
    if job.data.get("children"):
        return True
    return (store.history(conn, job.id)[-1]["reason"] or "").startswith("overview of")


def _owner_finished(job: JobView) -> bool:
    """The owner approved "no change needed" or rejected the job as already solved."""
    return "no_change_note" in job.data or "resolved_by_owner" in job.data


def _close_comment(conn, ctx, job: JobView, repo_name: str, num: int, now_ts: float,
                   looked: dict) -> str | None:
    """Give the reason a finished issue can close, including completion of its child issues."""
    if "merged_at" in job.data:
        return f"PR #{job.data.get('pr')} で対応しました (merge 済み)。 paw が自動で閉じています。"
    if "resolved_by_owner" in job.data:
        return f"オーナー判断で解決済みとして閉じます: {job.data['resolved_by_owner']}"
    if "no_change_note" in job.data:
        note = job.data["no_change_note"].strip()[:800]
        return ("変更不要として閉じます (オーナー承認済み)。"
                + (f"\n\n作業担当の結論: {note}" if note else ""))
    if not _umbrella(conn, job) or now_ts - job.data.get("kids_checked_at", 0) < CHILDREN_RECHECK_S:
        return None
    if num not in looked:
        if looked.get(None) or sum(1 for k in looked if k is not None) >= CHILD_CHECKS_PER_TICK:
            return None                               # the rest go on a later tick
        try:
            kids = ctx.github.children(repo_name, num)
            looked[num] = kids, bool(kids) and bool(ctx.github.children(repo_name, num, open_only=True))
        except Exception:  # noqa: BLE001 - GitHub refused (rate limit): stop looking this pass
            log.warning("child issues of #%s not readable; closing checks resume next tick", num,
                        exc_info=True)
            looked[None] = True
            return None
    job.data["kids_checked_at"] = now_ts
    save(conn, job)
    kids, still_open = looked[num]
    if not kids or still_open:
        return None
    return (f"子 issue ({', '.join(f'#{k}' for k in kids)}) がすべて閉じたため閉じます。"
            " paw が自動で閉じています。")


_CRITERIA_HEADING = re.compile(r"^#{1,6}\s*(完了条件|受け入れ条件|受入条件|Acceptance criteria)\b",
                               re.IGNORECASE)
_HEADING = re.compile(r"^#{1,6}\s")
_OPEN_BOX = re.compile(r"^\s*[-*]\s+\[ \]\s+(.+?)\s*$")


def _left_open_for_criteria(conn, job: JobView) -> bool:
    """Remember the job that left an issue open for unchecked acceptance criteria."""
    for (cp,) in conn.execute("SELECT checkpoint FROM jobs WHERE thread_key = ? AND job_id != ? "
                              "AND state IN (?, ?)",
                              (job.row["thread_key"], job.id, State.COMPLETED, State.CANCELLED)):
        d = json.loads(cp or "{}")
        if d.get("issue_closed") and (d.get("spec") or {}).get("open_criteria"):
            return True
    return False


def open_completion_items(body: str | None) -> list[str]:
    """Read unchecked items under an acceptance or completion heading."""
    out, inside = [], False
    for line in (body or "").splitlines():
        if _HEADING.match(line):
            inside = bool(_CRITERIA_HEADING.match(line))
            continue
        if inside and (m := _OPEN_BOX.match(line)):
            out.append(m.group(1))
    return out


def _note_open_criteria(conn, ctx, job: JobView, repo_name: str, num: int,
                        left: list[str] | None = None) -> None:
    left = left or (job.data.get("spec") or {}).get("open_criteria") or []
    if "comment_issue" in ctx.remotes:
        body = (f"<!-- paw:open-criteria {job.id[:8]} -->\n"
                "この issue の作業は終わりましたが、完了条件に未完了の項目があるため、"
                "paw は issue を閉じません。\n\n" + "\n".join(f"- [ ] {x}" for x in left))
        outbox.execute(conn, job.id, f"{job.id}:open-criteria", "comment_issue", repo_name,
                       json.dumps({"issue": num, "body": body}, ensure_ascii=False),
                       ctx.remotes["comment_issue"], ctx.policy.decide(Action("comment_issue", repo_name, [])))
    job.data["issue_closed"] = True                  # looked at: never closed or noted again
    save(conn, job)


def _criteria_left(ctx, repo_name: str, num: int) -> list[str] | None:
    """Check current acceptance items before closing a completed or parent issue."""
    try:
        _, body = ctx.github.issue(repo_name, num)
    except Exception:  # noqa: BLE001 - unreadable now: do not close blind, look again next tick
        log.warning("issue #%s not readable; not closing it this tick", num, exc_info=True)
        return None
    return open_completion_items(body)


def close_finished(conn, ctx, now_ts: float | None = None) -> None:
    """Close completed issues even when their PR targeted a non-default branch."""
    import time as _time
    now_ts = now_ts or _time.time()
    looked: dict = {}
    for (job_id, state) in conn.execute("SELECT job_id, state FROM jobs WHERE state IN (?, ?)",
                                         (State.COMPLETED, State.CANCELLED)).fetchall():
        job = load(conn, job_id)
        if job.repo_issue is None or job.data.get("issue_closed"):
            continue
        # A cancelled job closes its issue only when the owner decided it is finished.
        if state == State.CANCELLED and not _owner_finished(job):
            continue
        if (job.data.get("spec") or {}).get("more_after_this") or "close_issue" not in ctx.remotes:
            continue
        repo_name, num = job.repo_issue
        if (job.data.get("spec") or {}).get("open_criteria"):
            _note_open_criteria(conn, ctx, job, repo_name, num)
            continue
        v = ctx.policy.decide(Action("close_issue", repo_name, []))
        if v.verdict != Decision.AUTO:
            continue
        comment = _close_comment(conn, ctx, job, repo_name, num, now_ts, looked)
        if comment is None:
            continue
        left = _criteria_left(ctx, repo_name, num)
        if left is None:
            continue
        if left:
            _note_open_criteria(conn, ctx, job, repo_name, num, left)
            continue
        outbox.execute(conn, job.id, f"{job.id}:close", "close_issue", repo_name,
                       json.dumps({"issue": num, "comment": comment}, ensure_ascii=False),
                       ctx.remotes["close_issue"], v)
        job.data["issue_closed"] = True
        save(conn, job)


def close_rejected_prs(conn, ctx) -> None:
    """The owner rejected a job whose PR was still open: the PR is closed with the reason, once."""
    if "close_pr" not in ctx.remotes:
        return
    for (job_id,) in conn.execute(
            "SELECT job_id FROM jobs WHERE state = ? AND json_extract(checkpoint, '$.reject_pr') "
            "IS NOT NULL AND json_extract(checkpoint, '$.reject_pr_closed') IS NULL",
            (State.CANCELLED,)).fetchall():
        job = load(conn, job_id)
        if job.repo_issue is None:
            continue
        repo_name, _ = job.repo_issue
        v = ctx.policy.decide(Action("close_pr", repo_name, [], branch=job.branch))
        if v.verdict != Decision.AUTO:
            # Once: the owner closes it by hand; warning every tick would bury other warnings.
            log.warning("rejected job's PR not closed", extra={"job_id": job.id,
                                                               "reasons": v.reasons})
            job.data["reject_pr_closed"] = "manual"
            save(conn, job)
            continue
        comment = f"オーナーの判断で取り下げたため、merge せずに閉じます: {job.data['reject_pr']}"
        outbox.execute(conn, job.id, f"{job.id}:reject_pr", "close_pr", repo_name,
                       json.dumps({"pr": job.data["pr"], "comment": comment}, ensure_ascii=False),
                       ctx.remotes["close_pr"], v)
        job.data["reject_pr_closed"] = True
        save(conn, job)


def stop_rejected_workers(conn, ctx) -> None:
    """A rejected job's worker tasks are stopped, once."""
    for (job_id,) in conn.execute(
            "SELECT job_id FROM jobs WHERE state = ? AND json_extract(checkpoint, '$.reject_stop') "
            "= 1", (State.CANCELLED,)).fetchall():
        job = load(conn, job_id)
        ctx.agents.cancel_job(job.id)
        job.data["reject_stop"] = "done"
        save(conn, job)


def continue_batches(conn, ctx) -> None:
    """A finished batch of a multi-PR issue queues the next batch as a new job on the same
    thread, carrying the owner's notes, until the spec says it is the last or the cap is hit."""
    for job_id in [r[0] for r in conn.execute(
            "SELECT job_id FROM jobs WHERE state = ?", (State.COMPLETED,))]:
        job = load(conn, job_id)
        if not (job.data.get("spec") or {}).get("more_after_this") or job.data.get("continued"):
            continue
        job.data["continued"] = True
        save(conn, job)
        batch = job.data.get("batch", 1) + 1
        repo_name = job.repo_issue[0] if job.repo_issue else None
        if batch > ctx.repo_cfg.get(repo_name, {}).get("max_batches", MAX_BATCHES):
            continue
        thread = job.row["thread_key"]
        nxt, _ = store.ingest_event(conn, Event(f"{thread}:batch:{batch}", "paw", "batch", thread,
                                               "paw", f"batch {batch}", now(), ""))
        follow = load(conn, nxt)
        follow.data.update(batch=batch, answers=list(job.data.get("answers", [])))
        save(conn, follow)


def catch_up(conn, ctx, job: JobView, repo: str) -> None:
    """Sync the job worktree to the configured base; start over for a branch with no commits."""
    if not job.data.pop("catch_up", None) or not job.data.get("worktree"):
        return
    base = ctx.policy.base_for(repo)
    result = ctx.workspace.catch_up(job.data["worktree"], base)
    log.info("worktree caught up with %s: %s (job %s)", base, result, job.id[:8])
    if result == "conflict":
        note = (f"origin/{base} could not be merged into this branch automatically. Run `git fetch "
                f"origin && git merge origin/{base}`, resolve the conflicts and commit (no rebase, "
                "no force) before the change.")
        job.data["feedback"] = "\n\n".join(x for x in (job.data.get("feedback"), note) if x)
    save(conn, job)


def triaged(conn, ctx, job: JobView) -> None:
    if job.row["thread_key"].startswith(("teams:", "mail:")):
        triage.teams_mention(conn, ctx, job)
        return
    if job.repo_issue is None:
        job.data["questions"] = ["Which repository / issue does this request belong to?"]
        move(conn, job, State.HUMAN_REQUIRED, "no linked repository")
        return
    if held_by_wip(conn, ctx, job):
        return
    move(conn, job, State.RESEARCHING, "start spec")


def researching(conn, ctx, job: JobView) -> None:
    repo, num = job.repo_issue
    if not job.data.get("children_checked"):
        if kids := ctx.github.children(repo, num):
            move(conn, job, State.COMPLETED, f"overview of {len(kids)} child issues; they are "
                 "worked as their own jobs")
            return
        job.data["children_checked"] = True
        save(conn, job)
    tries = job.data.get("spec_tries", 0)
    key = f"{job.id}:spec:v{job.row['requirements_version']}:t{tries}{fresh(job)}{asked(job)}"
    task = ctx.agents.find(key)
    # Wait for an explicitly named prerequisite before requesting a fresh spec.
    if task is None and job.data.get("answers") and park_for_prereq(conn, ctx, job):
        return
    if task is None and held_by_wip(conn, ctx, job):
        return
    if task is None:
        title, body = ctx.github.issue(repo, num)
        wt = ctx.workspace.prepare(repo, job.branch, ctx.policy.base_for(repo))
        # Recorded here too: a job that ends at the spec stage still leaves this worktree.
        if job.data.get("worktree") != wt:
            job.data["worktree"] = wt
            save(conn, job)
        catch_up(conn, ctx, job, repo)
        task = ctx.agents.ensure_task(key, roles.profile(ctx, repo, num, body, "spec"),
                                      f"spec: {title}",
                                      prompts.spec_body(repo, title, body, job.data.get("answers"),
                                                        job.data.get("spec_reject"),
                                                        experience_db=ctx.repo_cfg.get(repo, {}).get("experience_db")),
                                      workspace=wt, priority=roles.priority(ctx, repo, num, body))
    res = ctx.agents.result(task)
    if res.status == "pending":
        return
    # A recommendation without a question must not create an owner decision.
    if res.status == "asked" and res.output.partition("\nPAW_RECOMMENDATION:")[0].strip():
        ask_owner(conn, job, res.output)
        return
    if res.status == "failed" and ctx.repo_cfg.get(repo, {}).get("quality"):
        failures = job.data.get("quality_spec_failures", 0) + 1
        job.data["quality_spec_failures"] = failures
        if failures >= 2:
            ask_owner(conn, job, "仕様とテスト仕様の照合が2回完了しませんでした。"
                      "Issueの受け入れ条件またはOpenAIの設定を確認し、再開する場合は変更点を指示してください。")
        else:
            move(conn, job, State.BLOCKED, "spec task failed without a usable spec")
        return
    spec = prompts.parse_spec(res.output) if res.status == "done" else None
    if spec is None:
        if res.status in ("done", "asked") and tries + 1 < MAX_SPEC_TRIES:
            job.data["spec_tries"] = tries + 1
            job.data["spec_reject"] = ("it did not contain a valid spec object (summary and "
                                         "split titles/bodies must be written in Japanese / 日本語).")
            save(conn, job)
            return
        move(conn, job, State.BLOCKED, f"spec task {res.status} without a usable spec")
        return
    job.data.pop("spec_reject", None)
    job.data.pop("quality_spec_failures", None)
    _, issue_body = ctx.github.issue(repo, num)
    spec["open_criteria"] = open_completion_items(issue_body)
    job.data["spec"] = spec
    if spec["split"]:
        _create_children(conn, ctx, job, repo, num, spec["split"])
        return
    spec["open_questions"] = [q for q in spec["open_questions"] if q.strip()]
    if not spec["open_questions"]:
        spec.pop("recommended_answer", None)
    if spec["open_questions"]:
        job.data["questions"] = spec["open_questions"]
        if answer := spec.get("recommended_answer"):
            job.data["recommended_answer"] = answer
        else:
            job.data.pop("recommended_answer", None)
        move(conn, job, State.HUMAN_REQUIRED, f"{len(spec['open_questions'])} open questions")
        return
    if ctx.repo_cfg.get(repo, {}).get("quality") and not quality.approved_spec(spec):
        move(conn, job, State.BLOCKED, "仕様書とテスト仕様書の対応を確認できませんでした")
        return
    move(conn, job, State.SPEC_READY, "spec ready")


def _create_children(conn, ctx, job: JobView, repo: str, num: int, children) -> None:
    v = ctx.policy.decide(Action("create_issue", repo, []))
    if v.verdict != Decision.AUTO:
        move(conn, job, State.BLOCKED, "; ".join(v.reasons))
        return
    made = open_children(conn, ctx, job, repo, num, children, v)
    job.data["children"] = made
    move(conn, job, State.COMPLETED, f"split into {len(made)} child issues: {', '.join(made)}")


def open_children(conn, ctx, job: JobView, repo: str, num: int, children, v,
                  kind: str = "child") -> list:
    """Create the child issues; `kind` goes into the marker (a resplit child is not split again)."""
    made = []
    for i, c in enumerate(children):
        made.append(outbox.execute(
            conn, job.id, f"{job.id}:{kind}{i}", "create_issue", repo,
            json.dumps({"title": c["title"], "body": f"親: #{num}\n\n{c['body']}",
                        "assignee": ctx.me, "marker": f"<!-- paw:{kind} {job.id[:8]}-{i} -->",
                        "parent": num},
                       ensure_ascii=False),
            ctx.remotes["create_issue"], v))
    return made


def spec_ready(conn, ctx, job: JobView) -> None:
    repo, _ = job.repo_issue
    worker_spec, _ = prompts.worker_spec(job.data["spec"])
    v = ctx.policy.decide(Action("commit_branch", repo, list(worker_spec["touches_paths"]),
                                 branch=job.branch))
    if v.verdict == Decision.DENY:
        move(conn, job, State.BLOCKED, "; ".join(v.reasons))
    elif not granted(job, "implement", v):
        job.data["gate"] = "implement"
        move(conn, job, State.HUMAN_REQUIRED, "; ".join(v.reasons))
    elif (pending := prereq_pending(ctx, job)) is not None:
        _wait_on(conn, job, prereq_label(pending))
    elif frozen := ci_freeze.holds(conn, repo, job.repo_issue[1], job.data):
        _wait_on(conn, job, frozen)
    elif held_by_wip(conn, ctx, job):
        pass
    elif (not ctx.repo_cfg.get(repo, {}).get("parallel_overlaps")
          and (other := _overlapping(conn, job, repo,
                                     set(ctx.repo_cfg.get(repo, {}).get("overlap_ignore", []))))):
        # With parallel_overlaps each job works in its own worktree and a
        # conflict is resolved at merge time (DIRTY -> worker merges the base -> review).
        _wait_on(conn, job, other)
    elif (full(conn, ctx, repo, urgent=(urgent := is_urgent(conn, ctx, repo, job.repo_issue[1])))
          or (not urgent and _pr_slot_waiting(conn, repo))):
        _wait_on(conn, job, SLOT_WAIT)
    else:
        job.data.pop("waiting_on", None)
        job.data.pop("waiting_since", None)
        job.data.pop("stale_wait", None)
        # Apply configured standing approvals after implementation is approved.
        for gate in ctx.repo_cfg.get(repo, {}).get("standing_approvals", []):
            if gate not in job.data.setdefault("approved", []):
                job.data["approved"].append(gate)
        job.data["attempt"] = job.data.get("attempt", 0) + 1
        move(conn, job, State.IMPLEMENTING, f"attempt {job.data['attempt']}")


def _wait_on(conn, job: JobView, what: str) -> None:
    """Record what a ready spec waits on; the clock restarts when that changes."""
    import time as _time
    if job.data.get("waiting_on") != what:
        job.data["waiting_on"] = what
        job.data["waiting_since"] = _time.time()
        job.data.pop("stale_wait", None)
        save(conn, job)


# A wait must not be left forever. After STALE_WAIT_S on the same reason the
# job says so (dashboard), and a held paw job it waits on is queued to resume first.
STALE_WAIT_S = 6 * 3600


def flag_stale_waits(conn, ctx, now_ts: float | None = None) -> None:
    import time as _time
    now_ts = now_ts or _time.time()
    for (job_id,) in conn.execute("SELECT job_id FROM jobs WHERE state IN (?, ?)",
                                  (State.SPEC_READY, State.REVIEW_WAIT)).fetchall():
        job = load(conn, job_id)
        what, since = ((job.data.get("waiting_on"), job.data.get("waiting_since"))
                       if job.row["state"] == State.SPEC_READY else
                       (job.data.get("merge_wait"), job.data.get("merge_wait_since")))
        if not what or since is None or now_ts - since < STALE_WAIT_S:
            continue
        hours = int((now_ts - since) // 3600)
        note = f"{hours} 時間同じ理由で待機中: {what}"
        blocker = _held_blocker(conn, job, what)
        # An old waiter is not owner consent to release a stop or skip a network pause.
        if (blocker is not None and blocker.row["state"] == State.RETRY_WAIT
                and not blocker.data.get("network_retries") and not blocker.data.get("retry_queued")):
            blocker.data["retry_queued"] = True
            save(conn, blocker)
            note += f" (待ち先の保留中ジョブ {blocker.id[:8]} を先に再開)"
        if job.data.get("stale_wait") != note:
            log.warning("job waits too long", extra={"job_id": job.id, "wait": what,
                                                     "hours": hours})
            job.data["stale_wait"] = note
            save(conn, job)


def _held_blocker(conn, job: JobView, what: str) -> JobView | None:
    """The held paw job behind a wait: the owner of PR #N, or the overlapping job by id."""
    if not job.repo_issue:
        return None
    marks = ",".join("?" * len(HOLDS))
    if what.startswith("#") and what[1:].isdigit():
        rows = conn.execute(f"SELECT job_id FROM jobs WHERE thread_key LIKE ? AND state IN ({marks}) "
                            "AND json_extract(checkpoint, '$.pr') = ?",
                            (f"gh:{job.repo_issue[0]}#%", *HOLDS, what[1:])).fetchall()
    else:
        rows = conn.execute(f"SELECT job_id FROM jobs WHERE job_id = ? AND state IN ({marks})",
                            (what, *HOLDS)).fetchall()
    return load(conn, rows[0][0]) if rows else None


_IN_FLIGHT = (State.IMPLEMENTING, State.VERIFYING, State.PR_READY, State.REVIEW_WAIT)


def _overlapping(conn, job: JobView, repo: str, shared: set[str]) -> str | None:
    """Another unmerged job of the repo that will change any of this job's files. Files listed
    as shared (regenerated by every job, e.g. a ratchet baseline) do not count."""
    mine = set(job.data["spec"]["touches_paths"]) - shared
    marks = ",".join("?" * len(_IN_FLIGHT))
    for r in conn.execute(f"SELECT job_id, checkpoint FROM jobs WHERE thread_key LIKE ? AND "
                          f"job_id != ? AND state IN ({marks})",
                          (f"gh:{repo}#%", job.id, *_IN_FLIGHT)):
        cp = json.loads(r["checkpoint"] or "{}")
        theirs = set(cp.get("paths") or (cp.get("spec") or {}).get("touches_paths") or [])
        if "merged_at" not in cp and mine & theirs:
            return r["job_id"]
    return None


def apply_preapprovals(conn, ctx) -> None:
    """Apply repository-configured owner preapprovals when a job reaches the relevant gate."""
    from paw import control
    for r, cfg in (getattr(ctx, "repo_cfg", None) or {}).items():
        for n in cfg.get("preapproved") or []:
            for (job_id,) in conn.execute(
                    "SELECT job_id FROM jobs WHERE thread_key = ? AND state NOT IN (?, ?)",
                    (f"gh:{r}#{n}", State.COMPLETED, State.CANCELLED)).fetchall():
                job = load(conn, job_id)
                if "implement" in (job.data.get("approved") or []):
                    continue
                if job.row["state"] == State.HUMAN_REQUIRED and job.data.get("gate") not in (None, "implement"):
                    continue          # only the implement decision was given ahead; others go to triage
                control.wait_for(conn, job_id, [])
                log.info("pre-approved %s#%s (job %s)", r, n, job_id[:8])
