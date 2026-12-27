"""Human controls (FR-062): approve, reject, stop / resume."""

import json
import re
from pathlib import Path

from paw.jobs.state import HOLD_WAIT_PREFIX, TERMINAL, State
from paw.store import repo
from paw.store.db import now


def _held(conn, job_id: str) -> tuple[dict, dict]:
    job = repo.get_job(conn, job_id)
    if job["state"] != State.HUMAN_REQUIRED:
        raise ValueError(f"{job_id} is {job['state']}, not waiting for a human")
    return job, json.loads(job["checkpoint"] or "{}")


def _save(conn, job_id, data, bump_version=False):
    conn.execute(
        "UPDATE jobs SET checkpoint = ?, requirements_version = requirements_version + ?, "
        "version = version + 1, updated_at = ? WHERE job_id = ?",
        (json.dumps(data, ensure_ascii=False), 1 if bump_version else 0, now(), job_id),
    )


_SENTENCE = re.compile(r"[^。\n.!?！？]+")
_WAIT_WORDS = re.compile(r"待|wait|merge\s*後|マージ後|after", re.I)
_REF = re.compile(r"([\w.-]+/[\w.-]+)?#(\d+)")


def _ordered(refs) -> list:
    """Numbers of the job's own repository first, then `owner/repo#N` of another repository."""
    return sorted(set(refs), key=lambda r: (isinstance(r, str), str(r) if isinstance(r, str) else r))


def waits_in(text: str) -> list:
    """Read local and fully qualified PR or issue references from requests to wait."""
    return _ordered(f"{r}#{n}" if r else int(n) for s in _SENTENCE.findall(text or "")
                    if _WAIT_WORDS.search(s) for r, n in _REF.findall(s))


def _record_waits(data: dict, text: str, thread_key: str = "") -> None:
    """Record prerequisites and exclude the job's own issue to avoid a circular wait."""
    repo_name, _, num = thread_key.removeprefix("gh:").partition("#")
    own = {int(num), f"{repo_name}#{num}"} if num.isdigit() else set()
    if prs := [p for p in waits_in(text) if p not in own]:
        data["after_prs"] = _ordered([*(data.get("after_prs") or []), *prs])


# A decided job that is not urgent goes to the hold zone (保留) instead of back
# to work; the tick resumes it as the repo's cap and free memory allow, ahead of new intake.
# Only the heavy worker states: TRIAGED is a short step (e.g. filing an alert issue), SPEC_READY
# already waits for a slot itself, VERIFYING / PR_READY only finish work already done.
PARK_STATES = frozenset({State.RESEARCHING, State.IMPLEMENTING})
PARK_REASON = "判断済み: 作業枠とメモリが空き次第、保留から再開"


def _resume_or_park(conn, job_id: str, job, data: dict, why: str, park: bool) -> None:
    back = State(job["resume_state"])
    if park and back in PARK_STATES:
        data["retry_queued"] = True
        data["parked"] = PARK_REASON
        _save(conn, job_id, data)
        repo.move(conn, job_id, State.RETRY_WAIT, why)
        return
    repo.move(conn, job_id, back, why)


def approve(conn, job_id: str, answers: str | None = None, why: str = "approved by owner",
            park: bool = False) -> None:
    job, data = _held(conn, job_id)
    data.pop("recommended_answer", None)
    if data.get("questions"):
        if not answers:
            raise ValueError("this job is waiting for answers to its questions")
        data.setdefault("answers", []).append(answers)
        data.pop("questions")
        _record_waits(data, answers, job["thread_key"])
        _save(conn, job_id, data, bump_version=True)
    elif data.get("gate"):
        gate = data.pop("gate")
        if gate == "repair_limit":
            if not answers or not answers.strip():
                raise ValueError("give an instruction for the next repair")
            data["repair_note"] = answers.strip()
        elif answers and gate == "review_findings":
            data["findings_note"] = answers          # goes to the worker with the findings
        elif answers:
            # Pass an approval note to the next task as an owner instruction.
            data.setdefault("answers", []).append(answers)
        if gate != "repair_limit":
            data.setdefault("approved", []).append(gate)
        _save(conn, job_id, data)
    _resume_or_park(conn, job_id, job, data, why, park)


def wait_for(conn, job_id: str, prs: list[int], park: bool = False) -> None:
    """The owner decided: approve the implement gate and start only after these PRs are merged.
    A held job resumes now; a job not yet at the gate keeps going and will not stop there."""
    job = repo.get_job(conn, job_id)
    if job["state"] in (State.COMPLETED, State.CANCELLED):
        raise ValueError(f"{job_id} is {job['state']}")
    data = json.loads(job["checkpoint"] or "{}")
    held = job["state"] == State.HUMAN_REQUIRED
    if held:
        data.pop("recommended_answer", None)
    asked = held and data.pop("questions", None)
    if asked:
        # Waiting is the answer to a worker's question (e.g. "PR #N is missing; wait for it?").
        data.setdefault("answers", []).append(
            (f"{' / '.join(f'#{p}' for p in prs)} の merge を待ってから着手する (オーナー判断)"
             if prs else "このまま進めてよい (オーナー判断)"))
    approved = data.setdefault("approved", [])
    gate = data.pop("gate", None) if held else None
    for g in (gate, "implement"):
        if g and g not in approved:
            approved.append(g)
    data["after_prs"] = _ordered(p if "#" in str(p) else int(p) for p in prs)
    _save(conn, job_id, data, bump_version=bool(asked))
    if held:
        _resume_or_park(conn, job_id, job, data, "approved by owner", park)


def reject(conn, job_id: str, reason: str, close: bool = False, *, close_pr: bool = True) -> None:
    """Cancel a job and stop its tasks. Set close to close the issue and close_pr to close its open PR."""
    job = repo.get_job(conn, job_id)
    if job["state"] in TERMINAL:
        raise ValueError(f"{job_id} is {job['state']}; it has already finished")
    data = json.loads(job["checkpoint"] or "{}")
    if close_pr and data.get("pr") and "merged_at" not in data:
        data["reject_pr"] = reason
    if close:
        data["resolved_by_owner"] = reason
    data["reject_stop"] = True
    _save(conn, job_id, data)
    repo.move(conn, job_id, State.CANCELLED,
              f"rejected by owner{' (solved)' if close else ''}: {reason}")


def stop(flag: Path, reason: str) -> None:
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(reason)


def resume(flag: Path) -> None:
    flag.unlink(missing_ok=True)


def stopped(flag: Path) -> bool:
    return flag.exists()


def retry(conn, job_id: str) -> None:
    job = repo.get_job(conn, job_id)
    if job["state"] not in (State.BLOCKED, State.FAILED, State.RETRY_WAIT):
        raise ValueError(f"{job_id} is {job['state']}; only blocked/failed jobs can be retried")
    data = json.loads(job["checkpoint"] or "{}")
    data.pop("step_errors", None)
    if data.pop("network_exhausted", False):
        data.pop("network_retries", None)
    # A resumed job uses fresh task keys. Its repair count stays with the job.
    data["fresh"] = data.get("fresh", 0) + 1
    # The worktree catches up with the base before the next worker task (it fell far behind).
    data["catch_up"] = True
    # The one CI fix / base sync per pushed attempt is granted again, or a resumed PR waits forever.
    for k in ("spec_tries", "spec_reject", "plan_tries", "plan_reject", "retry_queued", "parked",
              "ci_fixed_attempt", "sync_attempt", "merge_wait", "dev_fix"):
        data.pop(k, None)
    _save(conn, job_id, data)
    repo.move(conn, job_id, State(job["resume_state"]), "保留から再開")


def grant(conn, job_id: str, gate: str) -> None:
    """The owner approves a gate ahead of time (e.g. "implement" for a plan already agreed)."""
    job = repo.get_job(conn, job_id)
    if job["state"] in (State.COMPLETED, State.CANCELLED):
        raise ValueError(f"{job_id} is {job['state']}")
    data = json.loads(job["checkpoint"] or "{}")
    if gate not in data.setdefault("approved", []):
        data["approved"].append(gate)
    _save(conn, job_id, data)


def note(conn, job_id: str, text: str) -> None:
    """Owner context for a job that is not asking: its spec prompt reads it with the answers."""
    job = repo.get_job(conn, job_id)
    if job["state"] in (State.COMPLETED, State.CANCELLED):
        raise ValueError(f"{job_id} is {job['state']}")
    data = json.loads(job["checkpoint"] or "{}")
    data.setdefault("answers", []).append(text)
    _record_waits(data, text, job["thread_key"])
    _save(conn, job_id, data, bump_version=True)


def queue_retry(conn, job_id: str) -> None:
    """Retry later: the tick resumes queued jobs one by one as the repo's cap allows."""
    job = repo.get_job(conn, job_id)
    if job["state"] not in (State.BLOCKED, State.FAILED, State.RETRY_WAIT):
        raise ValueError(f"{job_id} is {job['state']}; only blocked/failed jobs can be retried")
    data = json.loads(job["checkpoint"] or "{}")
    data["retry_queued"] = True
    _save(conn, job_id, data)


def hold_merge(conn, job_id: str, reason: str) -> None:
    """The owner says this PR must not merge yet (e.g. a legal review): everything else goes on."""
    job = repo.get_job(conn, job_id)
    data = json.loads(job["checkpoint"] or "{}")
    data["merge_hold"] = reason
    _save(conn, job_id, data)


def release_merge(conn, job_id: str) -> None:
    job = repo.get_job(conn, job_id)
    data = json.loads(job["checkpoint"] or "{}")
    if data.pop("merge_hold", None) is not None:
        if str(data.get("merge_wait", "")).startswith(HOLD_WAIT_PREFIX):
            data.pop("merge_wait", None)
            data.pop("merge_wait_since", None)
        _save(conn, job_id, data)


def unqueue_retry(conn, job_id: str) -> None:
    """Take a job off the retry queue: it stays held until retried again."""
    job = repo.get_job(conn, job_id)
    data = json.loads(job["checkpoint"] or "{}")
    if data.pop("retry_queued", None):
        _save(conn, job_id, data)
