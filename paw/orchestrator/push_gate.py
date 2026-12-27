"""Reproduce current failed GitHub checks locally before another push."""

import logging
import re

from paw.jobs.state import State
from paw.orchestrator import ci_gate
from paw.orchestrator.job import JobView, load, move, save  # noqa: F401 - load for callers

log = logging.getLogger("paw.push_gate")

GATE = "ci_push"
LOCAL_CI = "local_ci"
MAX_RED = 2                      # the same check red on this many pushed heads in a row: owner
_SETUP = re.compile(r"^actions/(checkout|setup-node|setup-python|cache)@")
_EXPR = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
# Expressions with a local meaning; a token expression is dropped (gh uses the owner's login).
_LOCAL = {"github.event.pull_request.base.sha": "{base}", "github.base_ref": "{base}"}
_TOKENS = {"github.token", "secrets.GITHUB_TOKEN"}
_ERROR_LINES = 12


def _fill(value, repo: str):
    """The value with known expressions filled in; None for a token, False if it cannot run here."""
    text = str(value)
    exprs = _EXPR.findall(text)
    if any(e in _TOKENS for e in exprs):
        return None if text.strip().startswith("${{") and len(exprs) == 1 else False
    local = {**_LOCAL, "github.repository": repo}
    if any(e not in local for e in exprs):
        return False
    return _EXPR.sub(lambda m: local[m[1]], text)


def _job_of(wf: dict, check: str) -> dict | None:
    jobs = wf.get("jobs") or {}
    for jid, job in jobs.items():
        name = str((job or {}).get("name") or jid)
        if check in (name, jid) or check.startswith(f"{name} ("):
            return job
    return next(iter(jobs.values())) if len(jobs) == 1 else None


def derive(wf: dict, check: str, repo: str) -> list[dict] | None:
    """The failing job's `run:` steps as one local check, or None if any step cannot run here."""
    job = _job_of(wf, check)
    if not job or job.get("if") or job.get("services") or job.get("container"):
        return None
    env, script = {}, []
    for scope in (wf.get("env") or {}, job.get("env") or {}):
        for k, v in scope.items():
            got = _fill(v, repo)
            if got is False:
                return None
            if got is not None:
                env[k] = got
    for step in job.get("steps") or []:
        if "uses" in step:
            if not _SETUP.match(str(step["uses"])):
                return None
            continue
        if step.get("if") or step.get("shell", "bash") != "bash" or "run" not in step:
            return None
        for k, v in (step.get("env") or {}).items():
            got = _fill(v, repo)
            if got is False:
                return None
            if got is not None:
                env[k] = got
        run = _fill(step["run"], repo)
        if run in (None, False):
            return None
        cwd = step.get("working-directory")
        script.append(f"(cd {cwd} && {run})" if cwd else run)
    if not script:
        return None
    return [{"name": check, "cmd": ["bash", "-e", "-o", "pipefail", "-c", "\n".join(script)],
             "env": env}]


def _table(ctx, repo: str) -> dict:
    return ctx.repo_cfg.get(repo, {}).get("ci_repro") or {}


_PR_EVENTS = frozenset({"pull_request", "pull_request_target"})


def runs_on_pr(wf: dict) -> bool:
    """The workflow starts on a PR event itself. One the base only calls from another workflow
    (workflow_call, e.g. from pr-ci) never puts a check under its own name on a new head."""
    on = wf.get(True, wf.get("on"))          # YAML 1.1 reads the key `on` as True
    events = [on] if isinstance(on, str) else list(on or [])
    return any(e in _PR_EVENTS for e in events)


def _base_workflows(ctx, job: JobView, repo: str) -> dict[str, dict]:
    """The workflows the base branch has now; the worktree's when the base cannot be read."""
    wt = job.data.get("worktree", "")
    return ctx.workspace.workflows(wt, f"origin/{ctx.policy.base_for(repo)}") \
        or ctx.workspace.workflows(wt)


def local_ci_checks(ctx, repo: str, failed) -> set[str]:
    """Failed checks local-ci reproduces: the table's "local_ci" entries, the repo's required
    local-ci check, local-ci's own mark on the head, and every check of the workflow that
    required check comes from."""
    table = _table(ctx, repo)
    cfg = ctx.repo_cfg.get(repo, {}).get("local_ci")
    own = {cfg.get("check") or "pr-ci", cfg.get("mark") or "local-ci"} if cfg else set()

    def mapped(name, wf):
        return name in own or LOCAL_CI in (table.get(name), table.get(wf))
    wfs = {wf for name, wf in failed if wf and mapped(name, wf)}
    return {name for name, wf in failed if mapped(name, wf) or (wf and wf in wfs)}


def live(ctx, job: JobView, repo: str, failed) -> list[tuple[str, str]]:
    """The failed checks that are this change's to fix: mapped to local-ci or named in the table,
    or from a workflow the base branch still has."""
    table = _table(ctx, repo)
    wfs = {name for name, wf in _base_workflows(ctx, job, repo).items() if runs_on_pr(wf)}
    lci = local_ci_checks(ctx, repo, failed)
    return [(name, wf) for name, wf in failed
            if name in lci or name in table or (wf and (wf in table or wf in wfs))]


def commands(ctx, job: JobView, repo: str, name: str, workflow: str,
             lci: set[str] = frozenset()) -> list[dict] | None:
    """Local checks that reproduce one failed check; [] when local-ci covers it; None: none."""
    table = _table(ctx, repo)
    entry = table.get(name, table.get(workflow))
    if entry == LOCAL_CI or name in lci:
        return []
    if entry:
        return [{"name": name, "cmd": list(cmd)} for cmd in entry]
    wt = job.data.get("worktree", "")
    wf = ctx.workspace.workflows(wt).get(workflow) or _base_workflows(ctx, job, repo).get(workflow)
    return derive(wf, name, repo) if wf else None


def _error_lines(ctx, job: JobView, repo: str, name: str) -> str:
    try:
        sha = ctx.github.pr_meta(repo, job.data["pr"]).head_sha
        got = ctx.github.ci_check(repo, sha, name)
        status = getattr(ctx.github, "commit_status", None)
        if not (got and got[1]) and status:
            got = status(repo, sha, name)       # local-ci: a commit status, not a check run
    except Exception as e:  # noqa: BLE001 - the stop must happen even without the log
        log.warning("failed check log not readable", extra={"job_id": job.id, "error": repr(e)})
        return "(エラーログを取得できませんでした)"
    lines = [ln for ln in (got[1] if got else "").splitlines() if ln.strip()]
    return "\n".join(lines[-_ERROR_LINES:]) or "(エラーログなし)"


def stops(conn, ctx, job: JobView, repo: str, failed) -> bool:
    """Called once per pushed head that has red checks, before the worker gets the failure.
    True when the job went to the owner instead; otherwise the local checks to pass before the
    next push are recorded in job.data["push_gate"]."""
    red = live(ctx, job, repo, failed)
    if not red:
        return False
    if job.data.get("ci_fails_at") != job.data["pushed_attempt"]:
        before = job.data.get("ci_fails") or {}
        job.data["ci_fails"] = {n: before.get(n, 0) + 1 for n, _ in red}
        job.data["ci_fails_at"] = job.data["pushed_attempt"]
    lci = local_ci_checks(ctx, repo, failed)
    plan = {n: commands(ctx, job, repo, n, wf, lci) for n, wf in red}
    again = [n for n, _ in red if job.data["ci_fails"][n] >= MAX_RED]
    unmapped = [n for n, cmds in plan.items() if cmds is None]
    if (again or unmapped) and GATE in job.data.get("approved", []):
        job.data["approved"].remove(GATE)           # the owner let it try once more
        again, unmapped = [], []
    if again or unmapped:
        name = (again or unmapped)[0]
        cause = (f"GitHub で {MAX_RED} 回続けて失敗した" if name in again else
                 "手元で再現できない (ci_repro の対応表に無く、workflow の run: も手元で実行できない)")
        job.data["gate"] = GATE
        move(conn, job, State.HUMAN_REQUIRED,
             f"PR の check「{name}」が{cause}ため push を止めた。承認すると修正を 1 回だけ再開する。"
             f"\n直近のエラー:\n{_error_lines(ctx, job, repo, name)}")
        return True
    job.data["push_gate"] = [c for cmds in plan.values() for c in cmds or []]
    save(conn, job)
    return False


def clear(conn, job: JobView) -> None:
    """No red check on the head: the run of failures is over."""
    keys = ("ci_fails", "ci_fails_at", "ci_push_auto")
    unused = GATE in job.data.get("approved", [])     # granted for a red that went away by itself
    if unused or any(k in job.data for k in keys):
        for k in keys:
            job.data.pop(k, None)
        if unused:
            job.data["approved"] = [g for g in job.data["approved"] if g != GATE]
        save(conn, job)


AUTO_TRIES = 1               # gate triage lets a reproducible failure try this many more times


def assess(ctx, job: JobView, repo: str) -> dict:
    """What a held ci_push job needs now, by the current rules (gate triage):
    approve when no failed check gates any more (stale workflow, gone green), when the failure is
    the known local-ci record problem, or once for a failure reproducible here; escalate a check
    that cannot be reproduced here, or a reproducible one that failed again after that approval.
    `counts`: the approval uses up the automatic try."""
    def out(decision, reason, counts=False):
        return {"decision": decision, "reason": reason, "counts": counts}
    st = ctx.github.pr_status(repo, job.data["pr"])
    if st.state != "open":
        return out("approve", f"PR は {st.state}: 通常の処理に戻す")
    red = live(ctx, job, repo, st.failed)
    if not red:
        return out("approve", "今の head で push を止める check が無い (ベースブランチで廃止された workflow の赤か、解消済み)")
    lci = local_ci_checks(ctx, repo, st.failed)
    if any(n in lci for n, _ in red):
        cfg = ctx.repo_cfg.get(repo, {}).get("local_ci") or {}
        sha = ctx.github.pr_meta(repo, job.data["pr"]).head_sha
        got = ctx.github.ci_check(repo, sha, cfg.get("check") or "pr-ci") if cfg else None
        if got and got[0] not in ("pending", "success") and ci_gate.not_the_change(got[1]):
            return out("approve", "local-ci の status が head に無い / 古いベースブランチ で検査した (既知の事象): "
                                  "local-ci を流し直す")
    unmapped = [n for n, wf in red if commands(ctx, job, repo, n, wf, lci) is None]
    if unmapped:
        return out("escalate", f"PR の check「{unmapped[0]}」は手元で再現できない")
    if job.data.get("ci_push_auto", 0) >= AUTO_TRIES:
        names = ", ".join(n for n, _ in red)
        return out("escalate", f"手元で再現できる check ({names}) が自動承認の後も GitHub で失敗を繰り返した")
    return out("approve", "失敗した check は手元で再現できる: 修正を 1 回再開する", counts=True)


def before_push(conn, ctx, job: JobView, base: str) -> str:
    """Run the recorded local checks: "go" (none, or they pass), "wait" (running), "back" (sent
    to the worker) or "stop" (they cannot run: the owner decides)."""
    from paw.orchestrator.build import retry
    gate = job.data.get("push_gate")
    if gate is None:
        return "go"
    if GATE in job.data.get("approved", []):
        job.data["approved"].remove(GATE)          # the owner let it push without the local pass
        gate = []
    if gate:
        status, out = ctx.workspace.checks(job.data["worktree"], base, gate)
        if status == "pending":
            return "wait"
        if status == "failed":
            names = ", ".join(c["name"] for c in gate)
            retry(conn, ctx, job, f"The PR check that failed on GitHub ({names}) still fails when "
                  f"run locally; nothing was pushed. Fix it:\n{out[-4000:]}")
            return "back"
        if status != "passed":
            job.data["gate"] = GATE
            move(conn, job, State.HUMAN_REQUIRED, "GitHub で失敗した check を手元で実行できなかったため "
                 f"push を止めた ({status}):\n{out.strip()[-800:]}")
            return "stop"
    job.data.pop("push_gate")
    return "go"
