"""IMPLEMENTING -> VERIFYING -> PR_READY (or back to IMPLEMENTING on failure)."""

import hashlib
import json
import re

from paw.adapters.ci_checks import failure_indices
from paw.jobs.state import State
from paw.orchestrator import prompts, quality, repair_summary, roles
from paw.orchestrator.job import JobView, ask_owner, asked, fresh, granted, move, save
from paw.policy.engine import Action, Decision
from paw.store import repo as store

REPAIR_GATE = "repair_limit"


def _base(ctx, repo: str) -> str:
    return ctx.policy.base_for(repo)


def execution_priority(ctx, job):
    repo, number = job.repo_issue
    config = ctx.repo_cfg.get(repo, {})
    if job.data.get("fixes_base") or number in (config.get("urgent") or ()):
        return 100
    return 75 if number in (config.get("priority") or ()) else 10


def implementing(conn, ctx, job: JobView) -> None:
    from paw.orchestrator import plan
    repo, num = job.repo_issue
    wt = ctx.workspace.prepare(repo, job.branch, _base(ctx, repo))
    job.data["worktree"] = wt
    config = ctx.repo_cfg.get(repo, {}).get("quality")
    if config and not quality.red_ready(conn, ctx, job, wt, config):
        return
    key = f"{job.id}:impl:{job.data['attempt']}{fresh(job)}{asked(job)}"
    task = ctx.agents.find(key)
    if task is None:
        if plan.park_for_prereq(conn, ctx, job):
            return
        plan.catch_up(conn, ctx, job, repo)
        title, body = ctx.github.issue(repo, num)
        task = ctx.agents.ensure_task(key, roles.profile(ctx, repo, num, body, "impl"),
                                      f"impl #{job.data['attempt']}",
                                      prompts.impl_body(job.data["spec"], job.data.get("feedback"),
                                                        f"# {title}\n\n{body}",
                                                        answers=job.data.get("answers"),
                                                        repo=repo, experience_db=ctx.repo_cfg.get(repo, {}).get("experience_db")),
                                      workspace=wt, priority=roles.priority(ctx, repo, num, body))
    res = ctx.agents.result(task)
    if res.status == "pending":
        return
    if res.status == "asked":
        ask_owner(conn, job, res.output)
        return
    if res.status != "done":
        move(conn, job, State.BLOCKED, f"implementation task {res.status}")
        return
    job.data["impl_note"] = (res.output or "")[-1500:]
    if (proposal := prompts.owner_changes(res.output)):
        job.data["owner_changes"] = proposal
    move(conn, job, State.VERIFYING, "implementation finished")


def verifying(conn, ctx, job: JobView) -> None:
    if resume_repair(conn, ctx, job):
        return
    repo, _ = job.repo_issue
    wt = job.data["worktree"]
    quality_enabled = bool(ctx.repo_cfg.get(repo, {}).get("quality"))
    attempt = job.data["attempt"]
    if not quality_enabled or job.data.get("quality_sealed_attempt") != attempt:
        ctx.workspace.seal(wt, f"paw: job {job.id[:8]} attempt {attempt}")
        if quality_enabled:
            job.data["quality_sealed_attempt"] = attempt
            save(conn, job)
    paths = (ctx.workspace.changed_paths(wt, _base(ctx, repo), include_renamed_source=True) if quality_enabled
             else ctx.workspace.changed_paths(wt, _base(ctx, repo)))
    if not paths:
        # Retrying resumes into this same empty verify; the worker's reason goes to the owner.
        if "no_change" in job.data.get("approved", []):
            # close_finished closes the issue (or notes its open 完了条件) from this note.
            job.data["no_change_note"] = job.data.get("impl_note") or ""
            move(conn, job, State.CANCELLED, "変更不要で終了 (承認済み)")
            return
        job.data["gate"] = "no_change"
        move(conn, job, State.HUMAN_REQUIRED, "変更なしで終わった。承認すると変更不要として終了する。"
             f"作業担当の結論: {job.data.get('impl_note') or '(記録なし)'}"[:1500])
        return
    v = ctx.policy.decide(Action("commit_branch", repo, paths, branch=job.branch))
    if v.verdict == Decision.DENY:
        move(conn, job, State.BLOCKED, "; ".join(v.reasons))
        return
    if not granted(job, "push", v):
        job.data["gate"] = "push"
        move(conn, job, State.HUMAN_REQUIRED, "; ".join(v.reasons))
        return
    isolated = bool(getattr(ctx.workspace, "execution", None))
    options = {"scope": job.id, "priority": execution_priority(ctx, job)} if isolated else {}
    if isolated:
        outcome, log = ctx.workspace.test_step(job.id, wt, options["priority"])
        if outcome == "pending":
            _execution_wait(conn, job, log)
            return
        if outcome == "unavailable":
            move(conn, job, State.BLOCKED, "隔離テストの実行基盤を確認してください: " + clip_feedback(log))
            return
        ok = outcome == "passed"
    else:
        ok, log = (ctx.workspace.run_tests(wt, suppress_bytecode=True) if quality_enabled
                   else ctx.workspace.run_tests(wt))
    if not ok:
        _verification_retry(conn, ctx, job, paths, "tests", log, "Tests failed:\n")
        return
    status, log = ctx.workspace.checks(wt, _base(ctx, repo), **options)
    if status == "pending":
        if isolated:
            _execution_wait(conn, job, log)
        return
    if isolated and status == "unavailable":
        move(conn, job, State.BLOCKED, "隔離CIチェックの実行基盤を確認してください: " + clip_feedback(log))
        return
    if status == "failed":
        _verification_retry(conn, ctx, job, paths, "ci", log,
                            "The repository's CI checks fail on this change (run locally, "
                            "same commands as the PR workflows):\n")
        return
    if quality_enabled:
        status, log = quality.green(ctx, job, repo, paths, _base(ctx, repo))
        if status == "pending":
            if isolated:
                _execution_wait(conn, job, log)
            return
        if isolated and status == "unavailable":
            move(conn, job, State.BLOCKED, "隔離品質ゲートの実行基盤を確認してください: " + clip_feedback(log))
            return
        if status != "passed":
            _verification_retry(conn, ctx, job, paths, "quality", log, "Coverage or mutation gate failed:\n")
            return
        job.data["quality_verified_sha"] = ctx.workspace.head(wt)
        job.data["quality_evidence"] = log[-1500:]
    job.data.pop("verification_failure", None)
    from paw.orchestrator import push_gate
    if push_gate.before_push(conn, ctx, job, _base(ctx, repo)) != "go":
        return
    if isolated and ctx.repo_cfg.get(repo, {}).get("review_before_push", True):
        from paw.orchestrator import review

        if not review.passed(conn, ctx, job, repo, before_push=True):
            return
    job.data["paths"] = paths
    job.data.pop("feedback", None)
    job.data.pop("execution_wait", None)
    move(conn, job, State.PR_READY, "tests passed" + _checks_note(status, log))


def _mutation_diagnostics(log):
    """Keep the complete residual identity for comparison only, outside worker prompts."""
    from paw.orchestrator.red_context import mutation_evidence

    _, evidence = mutation_evidence(log)
    if not evidence or not evidence["mutations"]:
        return log, False
    digest = evidence.pop("residual_sha256", None)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return log, False
    head, marker, tail = log.rpartition("Mutation evidence: ")
    _, newline, suffix = tail.partition("\n")
    return head + marker + json.dumps(evidence, separators=(",", ":")) + newline + suffix, True


def _verification_retry(conn, ctx, job, paths, stage, log, prefix):
    """Compare consecutive sealed attempts before spending another repair."""
    previous = job.data.pop("verification_failure", {})
    trees = getattr(ctx.workspace, "repair_trees", None)
    snapshot = trees(job.data["worktree"], _base(ctx, job.repo_issue[0])) if trees else None
    repeated = False
    visible = log
    # CommandFailed carries only a stderr tail. Never compare that wrapper,
    # a bare exit code, or pytest counts without individual failed test IDs.
    if stage == "tests" and (re.match(r"^\[.*?\] exit -?\d+:", log)
                             or not re.search(r"(?m)^(?:FAILED|ERROR) [^\s]+::[^\s]+", log)):
        snapshot = None
    if stage == "quality" and "Mutation score must be greater than 90%" in log:
        visible, complete = _mutation_diagnostics(log)
        if not complete:
            snapshot = None
    if snapshot and log.strip():
        stable = re.sub(r"(?m)^(=+ )?(\d+ failed(?:, \d+ \w+)*) in \d+(?:\.\d+)?s(?: =+)?\s*\Z",
                        r"\2", log.rstrip())
        digest = hashlib.sha256(stable.encode("utf-8", "surrogatepass")).hexdigest()
        current = dict(stage=stage, trees=list(snapshot), residual=digest)
        attempt = job.data["attempt"]
        repeated = previous == dict(current, attempt=attempt - 1)
        job.data["verification_failure"] = dict(current, attempt=attempt)
    feedback = prefix + clip_feedback(visible, focus_failures=stage != "quality")
    summary = None
    if repeated or repairs_used(job) >= retry_limit(ctx, job.repo_issue[0]):
        summary = _repair_summary(job, stage, paths, visible, previous)
    retry(conn, ctx, job, feedback, unchanged=repeated, summary=summary)


def _repair_summary(job, stage, paths, log, previous):
    # The gate still compares complete diagnostics. Show only bare test names
    # and case IDs in the history, never parameters, paths or assertion values.
    check = stage
    tests = []
    for line in log.splitlines():
        if line.startswith(("FAILED ", "ERROR ")):
            node = line.split(maxsplit=1)
            if len(node) < 2:
                continue
            target = node[1].split(maxsplit=1)[0].partition("[")[0]
            if "::" not in target:
                continue
            tests.append(target.rsplit("::", 1)[1])
            if line.startswith("FAILED ") and " - AssertionError" in line:
                check = "assertion_failed"
    if stage == "quality":
        from paw.orchestrator.red_context import mutation_evidence

        _, report = mutation_evidence(log)
        if report and any(m.get("status") == "survived" for m in report["mutations"]):
            check = "mutation_survived"
    latest = dict(job.data.get("verification_failure", {}), tests=tests)
    attempts = [previous, latest] if previous else [latest]
    cases = [m[1] for name in tests if (m := re.match(r"test_(TC[0-9]+)(?:_|$)", name))]
    result = repair_summary.summarize(check, paths, attempts, cases)
    result["attempts"] = job.data["attempt"]
    return result


def _execution_wait(conn, job, log):
    if log and job.data.get("execution_wait") != log:
        job.data["execution_wait"] = log
        save(conn, job)


FEEDBACK_HEAD, FEEDBACK_TAIL = 3000, 2000
PYTEST_FAILURE_HEADER = re.compile(
    r"^(?:=+\s+(?:FAILURES|ERRORS|short test summary info)\s+=+|_{3,}\s+\S.*\s+_{3,})$")


def clip_feedback(log: str, *, focus_failures=False) -> str:
    """Preserve failure context in repair prompts and fall back to the raw log boundaries."""
    if len(log) <= FEEDBACK_HEAD + FEEDBACK_TAIL:
        return log
    fallback = log[:FEEDBACK_HEAD] + "\n...\n" + log[-FEEDBACK_TAIL:]
    if not focus_failures:
        return fallback
    lines = log.splitlines()
    markers = set(failure_indices(lines))
    if not markers:
        return fallback
    markers.update(i for i, line in enumerate(lines) if PYTEST_FAILURE_HEADER.fullmatch(line))
    # Keep the check labels in combined CI logs and the final test totals.
    markers.update(i for i, line in enumerate(lines) if line.startswith(("## ", "### ")))
    keep = {i for marker in markers for i in range(max(0, marker - 3), min(len(lines), marker + 4))}
    keep.update(range(max(0, len(lines) - 3), len(lines)))
    excerpts = ["Test log excerpts (routine output omitted):"]
    previous = -1
    for i in sorted(keep):
        if i > previous + 1:
            excerpts.append("...")
        excerpts.append(lines[i])
        previous = i
    compact = "\n".join(excerpts)
    return compact if len(compact) < len(fallback) else fallback


def _checks_note(status: str, log: str) -> str:
    return "" if status == "passed" else f"; local CI checks {status}: {log[:200]}"


def retry_limit(ctx, repo: str) -> int:
    limit = (ctx.repo_cfg.get(repo, {}).get("repair") or {}).get("max_retries")
    return ctx.max_attempts if limit is None else limit


def repairs_used(job: JobView) -> int:
    return max(0, job.data.get("attempt", 1) - 1)


def resume_repair(conn, ctx, job: JobView) -> bool:
    if not (note := job.data.pop("repair_note", None)):
        return False
    feedback = job.data.pop("repair_feedback")
    job.data.pop("repair_summary", None)
    retry(conn, ctx, job, f"Owner direction for this repair:\n{note}\n\n{feedback}", owner=True)
    return True


def retry(conn, ctx, job: JobView, feedback: str, *, owner: bool = False,
          unchanged: bool = False, summary: dict | None = None) -> None:
    if note := job.data.pop("gate_note", None):
        feedback = f"The owner's note on this send-back:\n{note}\n\n{feedback}"
    limit = retry_limit(ctx, job.repo_issue[0])
    if not owner and (unchanged or repairs_used(job) >= limit):
        job.data["repair_feedback"] = clip_feedback(feedback)
        job.data["gate"] = REPAIR_GATE
        if summary is not None:
            job.data["repair_summary"] = summary
            detail = json.dumps(summary, ensure_ascii=False)
        else:
            detail = job.data["repair_feedback"]
        reason = (f"自動改修の上限（{limit} 回）に達しました。" if repairs_used(job) >= limit
                  else "前回と検査・残件・コードに変化がないため、自動改修を保留しました。")
        move(conn, job, State.HUMAN_REQUIRED,
             f"{reason}次の対応を指示してください。\n{detail}")
        return
    state = store.get_job(conn, job.id)["state"]
    if state not in {State.IMPLEMENTING, State.VERIFYING} and _wait_for_slot(conn, ctx, job, feedback):
        return
    job.data["attempt"] += 1
    job.data["feedback"] = feedback
    if state == State.IMPLEMENTING:
        save(conn, job)
        store.note(conn, job.id, f"retry before implementation (attempt {job.data['attempt']})")
        return
    move(conn, job, State.IMPLEMENTING, f"attempt {job.data['attempt']}")


def _wait_for_slot(conn, ctx, job: JobView, feedback: str) -> bool:
    """A waiting PR sent back to the worker takes a slot like new work: without one it is held,
    resumed ahead of new intake when one frees, and the wait costs no attempt."""
    from paw.orchestrator import plan
    if job.repo_issue is None:
        return False
    repo, num = job.repo_issue
    if not plan.full(conn, ctx, repo, urgent=plan.is_urgent(conn, ctx, repo, num)):
        return False
    job.data["slot_wait"] = True
    job.data["retry_at"] = 0
    job.data["feedback"] = feedback
    move(conn, job, State.RETRY_WAIT, "作業枠の空き待ち (修正を実装する前)")
    return True
