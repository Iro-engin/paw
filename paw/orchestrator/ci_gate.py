"""Run configured local CI when a PR is ready and wait for its required check on that head."""

import time

from paw.orchestrator import lane
from paw.orchestrator.build import retry
from paw.orchestrator.job import JobView, note_wait, save

RETRY_S = 1800
# Red runs that are not the change's do not cost an attempt.
# CI checked out an older base than local-ci merged (GitHub's merge ref lagged): run local-ci again.
STALE_BASE = "祖先ではありません"
# The job `ci` failing only at this step means the local-ci status was not on
# the head (or the merge ref lagged), not that the change fails a check: run local-ci again.
VERIFY_STEP = "[local-ci] Verify"
_FAILED_STEP = "failed step: "
MAX_RERUNS = 2
RERUN_SETTLE_S = 600          # after a rerun, the old red check is still the newest for a while
# A jest test timing out on a loaded host is run once more before it is blamed on the change.
_TIMEOUT = "Exceeded timeout"
# A branch cut before the repo had local-ci cannot run it: the base must be merged in.
_NO_SCRIPT = ("Cannot find module", "local-ci.js")
CHECK_TIMEOUT_S = 3600        # labelled, but no check on the head after this: run local-ci again
_GO, _WAIT, _BACK, CONFLICT = "go", "wait", "back", "conflict"


def _cfg(ctx, repo: str) -> dict | None:
    return ctx.repo_cfg.get(repo, {}).get("local_ci")


def _check_name(cfg: dict) -> str:
    return cfg.get("check") or "pr-ci"


def _send_back(conn, ctx, job: JobView, repo: str, ci: dict, feedback: str) -> str:
    ci.update(state="failed", feedback=feedback)
    lane.release(conn, repo, job.id)
    retry(conn, ctx, job, feedback)
    return _BACK


def gate(conn, ctx, job: JobView, repo: str) -> str:
    """"go" (CI passed on the head), "wait", "back" (sent to the worker) or "conflict" (local-ci
    cannot merge the base: the caller sends it back to merge the base)."""
    cfg = _cfg(ctx, repo)
    if not cfg:
        return _GO
    sha = ctx.github.pr_meta(repo, job.data["pr"]).head_sha
    ci = job.data.get("ci") or {}
    if ci.get("sha") != sha:
        ci = {"sha": sha, "try": 0, "state": "local"}
        job.data["ci"] = ci
        save(conn, job)
    if ci["state"] == "failed":
        return _send_back(conn, ctx, job, repo, ci, ci["feedback"])
    if ci["state"] == "unavailable":
        if time.time() - ci["at"] < RETRY_S:
            return _WAIT
        ci["state"] = "local"
        ci["try"] += 1
    if ci["state"] == "local":
        r = _local_ci(conn, ctx, job, repo, ci)
        if r:
            return r
    return _ci_check(conn, ctx, job, repo, cfg, ci)


def _local_ci(conn, ctx, job: JobView, repo: str, ci: dict) -> str | None:
    sha = ci["sha"]
    status, log = ctx.workspace.local_ci(job.data["worktree"], sha, f"{sha[:12]}-{ci['try']}")
    if status == "queued":
        note_wait(conn, job, f"local-ci 順番待ち (同時実行の上限): {log}")
        return _WAIT
    if status == "pending":
        note_wait(conn, job, f"local-ci 実行中: {sha[:9]}")
        return _WAIT
    if status == "passed":
        ci.update(state="dispatched", at=time.time())
        save(conn, job)
        return None
    if status == "failed" and _TIMEOUT in log and not ci.get("timeout_rerun"):
        ci.update(state="unavailable", at=time.time(), timeout_rerun=True)
        note_wait(conn, job, f"local-ci の jest がタイムアウト (負荷の可能性)。{RETRY_S // 60} 分後に再実行")
        return _WAIT
    if status == "failed":
        return _send_back(conn, ctx, job, repo, ci, (
            f"The repository's local-ci (`local-ci.js run`, the PR's heavy checks on {sha[:9]} "
            f"merged with the base) fails. Fix it; CI was not started:\n{log[-4000:]}"))
    if status == "conflict" or (status == "unavailable" and all(k in log for k in _NO_SCRIPT)):
        ci.update(state="local")
        return CONFLICT
    ci.update(state="unavailable", at=time.time())
    note_wait(conn, job, f"local-ci を実行できない (環境の問題。{RETRY_S // 60} 分後に再実行): "
                         f"{log.strip()[-300:]}")
    return _WAIT


def _ci_check(conn, ctx, job: JobView, repo: str, cfg: dict, ci: dict) -> str:
    name = _check_name(cfg)
    got = ctx.github.ci_check(repo, ci["sha"], name)
    if got is None or got[0] == "pending":
        if time.time() - ci["at"] > CHECK_TIMEOUT_S:
            ci.update(state="unavailable", at=time.time() - RETRY_S)
            note_wait(conn, job, f"{name} が {CHECK_TIMEOUT_S // 60} 分付かない: local-ci を再実行")
            return _WAIT
        note_wait(conn, job, f"CI ({name}) 待ち: {ci['sha'][:9]}")
        return _WAIT
    if got[0] == "success":
        return _GO
    if _settling(ci):
        note_wait(conn, job, f"CI ({name}) 待ち (local-ci 再実行後): {ci['sha'][:9]}")
        return _WAIT
    if _stale_rerun(conn, job, name, ci, got[1]):
        return _WAIT
    return _send_back(conn, ctx, job, repo, ci, _ci_feedback(name, ci["sha"], got[1]))


def _settling(ci: dict) -> bool:
    return bool(ci.get("reruns")) and ci.get("state") == "dispatched" \
        and time.time() - ci["at"] < RERUN_SETTLE_S


def not_the_change(summary: str) -> bool:
    """A red required check whose cause is local-ci's record, not the change: CI saw an older base,
    or the only failed step is local-ci's verify (its status missing on the head)."""
    steps = [ln for ln in summary.splitlines() if ln.startswith(_FAILED_STEP)]
    return STALE_BASE in summary or bool(steps) and all(VERIFY_STEP in ln for ln in steps)


def _stale_rerun(conn, job: JobView, name: str, ci: dict, summary: str) -> bool:
    """CI checked an older base than local-ci merged, or local-ci's status was not on the head:
    run local-ci again on this head (no attempt)."""
    if not not_the_change(summary) or ci.get("reruns", 0) >= MAX_RERUNS:
        return False
    ci.update(state="local", reruns=ci.get("reruns", 0) + 1, **{"try": ci["try"] + 1})
    save(conn, job)
    note_wait(conn, job, f"{name} が古いベースブランチ で検査した: local-ci を流し直す")
    return True


def rerunning(conn, ctx, job: JobView, repo: str) -> bool:
    """A red rollup that is not the change's: CI saw an older base, so local-ci is (being) run
    again on this head. The caller lets the ready-to-merge path go on instead of sending it back."""
    cfg = _cfg(ctx, repo)
    if not cfg or "pr" not in job.data:
        return False
    sha = ctx.github.pr_meta(repo, job.data["pr"]).head_sha
    ci = job.data.get("ci") or {}
    if ci.get("sha") != sha:
        # A head paw holds no record for (CI was started before this job version): the run ids
        # start from the clock so they never reuse an earlier run's cached result.
        ci = {"sha": sha, "try": int(time.time()), "state": "dispatched", "at": time.time()}
        got = ctx.github.ci_check(repo, sha, _check_name(cfg))
        if not (got and got[0] not in ("pending", "success") and not_the_change(got[1])):
            return False
        job.data["ci"] = ci
        return _stale_rerun(conn, job, _check_name(cfg), ci, got[1])
    if ci.get("reruns") and (ci["state"] in ("local", "unavailable") or _settling(ci)):
        return True
    got = ctx.github.ci_check(repo, sha, _check_name(cfg))
    return bool(got and got[0] not in ("pending", "success")
                and _stale_rerun(conn, job, _check_name(cfg), ci, got[1]))


def old_red_only(ctx, job: JobView, repo: str) -> bool:
    """On repositories with local CI, distinguish the current required check from retired workflows."""
    cfg = _cfg(ctx, repo)
    if not cfg or "pr" not in job.data:
        return False
    sha = ctx.github.pr_meta(repo, job.data["pr"]).head_sha
    got = ctx.github.ci_check(repo, sha, _check_name(cfg))
    return got is None or got[0] == "success"


def _ci_feedback(name: str, sha: str, summary: str) -> str:
    return (f"CI ({name}) failed on {sha[:9]}:\n{summary[-4000:]}\n\nIf it only says the base moved "
            "over this PR's files or local-ci must run again, merge the base branch and commit: the "
            "new head gets local-ci and CI again.")


def went_green(ctx, job: JobView, repo: str) -> bool:
    """A PR sent back for its red required check, whose check is green now on the same head (a
    false red run again): the send-back is moot. Marks the CI as passed for the merge path."""
    cfg, ci = _cfg(ctx, repo), job.data.get("ci") or {}
    if not cfg or ci.get("state") != "failed" or "pr" not in job.data:
        return False
    if ctx.github.pr_meta(repo, job.data["pr"]).head_sha != ci.get("sha"):
        return False
    got = ctx.github.ci_check(repo, ci["sha"], _check_name(cfg))
    if not got or got[0] != "success":
        return False
    job.data["ci"] = {"sha": ci["sha"], "try": ci.get("try", 0), "state": "dispatched",
                      "at": time.time()}
    return True


def failed_check_feedback(ctx, job: JobView, repo: str) -> str | None:
    """For a red rollup on a local-ci repo: what the required check says failed, or None."""
    cfg = _cfg(ctx, repo)
    if not cfg or "pr" not in job.data:
        return None
    sha = ctx.github.pr_meta(repo, job.data["pr"]).head_sha
    got = ctx.github.ci_check(repo, sha, _check_name(cfg))
    if not got or got[0] in ("pending", "success"):
        return _local_ci_feedback(ctx, cfg, repo, sha)
    job.data["ci"] = {"sha": sha, "try": 0, "state": "failed",
                      "feedback": _ci_feedback(_check_name(cfg), sha, got[1])}
    return job.data["ci"]["feedback"]


def _local_ci_feedback(ctx, cfg: dict, repo: str, sha: str) -> str | None:
    """local-ci's own red mark on the head (a commit status): which local checks failed."""
    status = getattr(ctx.github, "commit_status", None)
    got = status(repo, sha, cfg.get("mark") or "local-ci") if status else None
    if not got or got[0] not in ("failure", "error"):
        return None
    return (f"local-ci failed on {sha[:9]} ({got[1]}). Run the failed checks locally "
            f"({' '.join(cfg.get('cmd') or ['local-ci'])} runs them all), fix them, and push "
            "only when they pass.")
