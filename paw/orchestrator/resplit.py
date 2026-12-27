"""When review finds the work is too large for one PR, create smaller follow-up issues."""

import json

from paw.effects import outbox
from paw.jobs.state import State
from paw.orchestrator import lane, plan, prompts, roles
from paw.orchestrator.build import _base
from paw.orchestrator.job import JobView, ask_owner, asked, fresh, move, save
from paw.policy.engine import Action, Decision

MAX_TRIES = 2


def _give_up(conn, job: JobView, why: str) -> None:
    job.data.pop("resplit", None)
    move(conn, job, State.BLOCKED, f"分割し直しができず保留: {why}"[:300])


def step(conn, ctx, job: JobView, repo: str) -> None:
    rs = job.data["resplit"]
    _, num = job.repo_issue
    key = f"{job.id}:resplit:t{rs['tries']}{fresh(job)}{asked(job, 'resplit')}"
    task = ctx.agents.find(key)
    if task is None:
        title, body = ctx.github.issue(repo, num)
        from paw.orchestrator import quality

        diff_file = quality.review_diff(ctx, repo, job.data["worktree"], _base(ctx, repo))
        task = ctx.agents.ensure_task(
            key, roles.profile(ctx, repo, num, body, "spec"), f"resplit: {title}",
            prompts.with_owner_answers(
                prompts.resplit_body(repo, title, body, job.data.get("blocked_feedback", ""), diff_file),
                job.data.get("answers")),
            workspace=job.data["worktree"], priority=roles.priority(ctx, repo, num, body))
    res = ctx.agents.result(task)
    if res.status == "pending":
        return
    if res.status == "asked":
        ask_owner(conn, job, res.output, role="resplit")
        return
    spec = prompts.parse_spec(res.output) if res.status == "done" else None
    if spec is None or len(spec["split"]) < 2:
        rs["tries"] += 1
        if rs["tries"] < MAX_TRIES:
            save(conn, job)
            return
        _give_up(conn, job, "子 issue を 2 つ以上に分けた案が返らなかった")
        return
    v_issue = ctx.policy.decide(Action("create_issue", repo, []))
    v_close = ctx.policy.decide(Action("close_pr", repo, [], branch=job.branch))
    if v_issue.verdict != Decision.AUTO or v_close.verdict != Decision.AUTO:
        _give_up(conn, job, "; ".join(v_issue.reasons + v_close.reasons))
        return
    made = plan.open_children(conn, ctx, job, repo, num, spec["split"], v_issue, kind="resplit")
    pr = job.data["pr"]
    comment = (f"レビューの差し戻しが続いたため、1 本の PR には大きすぎると判断して分割し直しました "
               f"({', '.join(made)})。この PR は merge せずに閉じます。ブランチ {job.branch} は残すので、"
               "子 issue の作業で差分を使い回せます。")
    outbox.execute(conn, job.id, f"{job.id}:close_pr", "close_pr", repo,
                   json.dumps({"pr": pr, "comment": comment}, ensure_ascii=False),
                   ctx.remotes["close_pr"], v_close)
    lane.release(conn, repo, job.id)
    job.data.pop("resplit", None)
    job.data.pop("blocked_feedback", None)
    job.data["children"] = made
    move(conn, job, State.COMPLETED,
         f"分割し直し: PR #{pr} を閉じ、子 issue {len(made)} 件 ({', '.join(made)}) に分けました")
