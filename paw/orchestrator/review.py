"""Review gate for paw's own PRs: independent review passes over the pushed attempt.

A blocking finding sends the job back to implementation. The PR may merge only after
`passes` clean reviews of the same pushed attempt.
"""

from paw.jobs.state import State
from paw.orchestrator import prompts, quality
from paw.orchestrator.build import _base, repairs_used, retry, retry_limit
from paw.orchestrator.job import JobView, ask_owner, asked, fresh, move, save

MAX_DIFF = 150_000
MAX_BAD_OUTPUTS = 3
FINDINGS_GATE = "review_findings"


def send_back_limit(ctx, repo: str) -> int:
    settings = ctx.repo_cfg.get(repo, {}).get("review") or {}
    configured = settings.get("max_send_backs")
    return retry_limit(ctx, repo) if configured is None else configured


def _hold_findings(conn, ctx, job, repo, findings):
    job.data.setdefault("review", {})["unresolved"] = findings
    job.data["review_limit_reached"] = True
    job.data["gate"] = FINDINGS_GATE
    move(conn, job, State.HUMAN_REQUIRED,
         f"未解決のレビュー指摘が残っています。差し戻し {job.data.get('send_backs', 0)}/{send_back_limit(ctx, repo)} 回、"
         f"全体の改修 {repairs_used(job)}/{retry_limit(ctx, repo)} 回。次の対応を指示してください。\n"
         + _format(findings))


def _format(findings) -> str:
    return "\n".join(f"- [{f['severity']}/{f['lens']}] {f['path']}: {f['issue']} -> {f['fix']}"
                     for f in findings)


def passed(conn, ctx, job: JobView, repo: str, *, before_push=False) -> bool:
    attempt = job.data.get("attempt") if before_push else job.data.get("pushed_attempt")
    head = ctx.workspace.head(job.data["worktree"]) if getattr(ctx.workspace, "execution", None) else None
    settings = ctx.repo_cfg.get(repo, {}).get("review") or {}
    block_all = settings.get("block_on_all_findings", False)
    rv = job.data.get("review") or {}
    note = job.data.pop("findings_note", None)
    if note and rv.get("unresolved"):
        unresolved = rv.pop("unresolved")
        job.data.pop("review_limit_reached", None)
        retry(conn, ctx, job, f"The owner's answer on the reviewer findings:\n{note}\n\n"
              "Reviewer findings (fix them, or record in the PR body why the owner's answer "
              "makes them moot):\n" + _format(unresolved), owner=True)
        return False
    if rv.get("unresolved") and rv.get("attempt") == attempt and rv.get("head") == head:
        _hold_findings(conn, ctx, job, repo, rv["unresolved"])
        return False
    need = settings.get("passes")
    if not need:
        return True
    if rv.get("attempt") != attempt or rv.get("head") != head or rv.get("block_all", False) != block_all:
        # Advance the task key when the review policy changes on an already reviewed head.
        next_pass = rv.get("pass", 0) if rv.get("attempt") == attempt and rv.get("head") == head else 0
        rv = {"attempt": attempt, "head": head, "pass": next_pass, "clean": 0, "bad": 0,
              "block_all": block_all}
        job.data["review"] = rv
    if rv["clean"] >= need:
        return True

    _, num = job.repo_issue
    stage = "review-local" if before_push else "review"
    head_key = f":h{head}" if head else ""
    key = f"{job.id}:{stage}:a{attempt}{head_key}:p{rv['pass']}{fresh(job)}{asked(job, 'review')}"
    task = ctx.agents.find(key)
    if task is None:
        title, body = ctx.github.issue(repo, num)
        diff_file = quality.review_diff(ctx, repo, job.data["worktree"], _base(ctx, repo))
        task = ctx.agents.ensure_task(
            key, "paw-review", f"review: {title}",
            prompts.review_body(f"# {title}\n\n{body}", job.data.get("spec"), diff_file=diff_file,
                                answers=job.data.get("answers"),
                                tests_only=bool(ctx.repo_cfg.get(repo, {}).get("quality"))),
            workspace=job.data["worktree"])
    res = ctx.agents.result(task)
    if res.status == "pending":
        save(conn, job)
        return False
    if res.status == "asked":
        ask_owner(conn, job, res.output, role="review")
        return False
    out = prompts.parse_review(res.output) if res.status == "done" else None
    rv["pass"] += 1
    if out is None:
        rv["bad"] += 1
        if rv["bad"] >= MAX_BAD_OUTPUTS:
            move(conn, job, State.BLOCKED, f"review task {res.status} without a usable review")
        else:
            save(conn, job)
        return False
    rv["last"] = out
    blocking = [f for f in out["findings"] if block_all or f["severity"] == "must"]
    if blocking:
        if (job.data.get("send_backs", 0) >= send_back_limit(ctx, repo)
                or repairs_used(job) >= retry_limit(ctx, repo)):
            _hold_findings(conn, ctx, job, repo, blocking)
        else:
            job.data["send_backs"] = job.data.get("send_backs", 0) + 1
            retry(conn, ctx, job, "Reviewer findings you must fix:\n" + _format(blocking))
        return False
    rv["clean"] += 1
    save(conn, job)
    return rv["clean"] >= need
