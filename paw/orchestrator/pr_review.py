"""Review an allowlisted PR and track approval, check results and author follow-up."""

import json
import logging
import re

from paw.effects import outbox
from paw.jobs.state import State
from paw.orchestrator import ci_freeze, lane, prompts
from paw.orchestrator.job import JobView, ask_owner, asked, fresh, granted, move, note_wait, save
from paw.orchestrator.review import MAX_BAD_OUTPUTS, _format
from paw.orchestrator.ship import BOT_MARK, merged_unless_refused, sync_behind
from paw.policy.engine import Action, Decision, Verdict
from paw.policy.merge import merge_gate

log = logging.getLogger(__name__)
_RED = ("failure", "timed_out")
_NOT_RUN = (None, "skipped", "neutral", "cancelled", "stale")
_SUMMARY_MAX = 3000
_TAIL_LINES = 12
_TELL = {
    "red": "この PR の `{check}` が head ({sha}) で失敗しています。下の失敗を直して push してください。"
           "push すると paw がもう一度確認し、通れば merge します。\n\n```text\n{summary}\n```",
    "not_run": "この PR は承認済みですが、head ({sha}) で `{check}` がまだ走っていません。"
               "PR に `ci:run` ラベルを付けてください (付けると {check} が手元 CI と同じ検査を流します)。"
               "通れば paw が merge します。",
    "conflict": "この PR は承認済みですが、{base} と衝突しています。{base} を取り込んで衝突を解消し、"
                "push してください (paw は他の人のブランチに push しません)。解消されれば paw が merge します。",
}

_THREAD = re.compile(r"^review:(?P<repo>[^#]+)#(?P<num>\d+)$")


def pr_of(job: JobView) -> tuple[str, int] | None:
    m = _THREAD.match(job.row["thread_key"])
    return (m["repo"], int(m["num"])) if m else None


def _body(out: dict, key: str) -> str:
    must = [f for f in out["findings"] if f["severity"] == "must"]
    rest = [f for f in out["findings"] if f["severity"] != "must"]
    parts = [f"{BOT_MARK}review {key} -->", "**自動レビュー (paw-review)**", out["summary"]]
    if must:
        parts.append("### 直してほしい点 (must)\n" + _format(must))
    if rest:
        parts.append("### 任意 (should / nit)\n" + _format(rest))
    if not out["findings"]:
        parts.append("指摘はありません。")
    return "\n\n".join(parts)


CLEAN_PASSES = 2       # repo_cfg review_requests.passes overrides


def _mark(conn, ctx, job: JobView, repo: str, num: int, sha: str) -> None:
    """The repo's configured check status on the head about to merge (the author usually sets
    it; an approved PR should not wait on it)."""
    cfg = ctx.repo_cfg.get(repo) or {}
    if not cfg.get("post_push") or job.data.get("marked") == sha:
        return
    wt = ctx.workspace.prepare_pr(repo, num, sha, ctx.github.pr_meta(repo, num).base)
    ok, _ = ctx.workspace.hook(wt, cfg["post_push"])
    if not ok and cfg.get("post_push_reviewed"):
        ctx.workspace.hook(wt, cfg["post_push_reviewed"])
    job.data["marked"] = sha
    save(conn, job)


def _pr_paths(ctx, job: JobView, repo: str, num: int, head: str) -> list[str]:
    """The PR's changed paths at `head`, read once per head (a scoped freeze needs them)."""
    if job.data.get("paths_sha") != head:
        from paw.orchestrator.gate_triage import _DIFF_PATH
        meta = ctx.github.pr_meta(repo, num)
        wt = ctx.workspace.prepare_pr(repo, num, head, meta.base)
        job.data["paths"] = _DIFF_PATH.findall(ctx.workspace.diff(wt, meta.base))
        job.data["paths_sha"] = head
    return job.data["paths"]


HOLD_LABELS = {"on-hold", "hold", "do-not-merge", "wip"}
_HOLD_TITLE = re.compile(r"merge\s*しない|do not merge|don't merge", re.I)


def _author_hold(meta) -> str | None:
    """The author said not to merge yet, by a label or in the title: approving is fine, merging is not."""
    if held := sorted(HOLD_LABELS & {lb.lower() for lb in meta.labels}):
        return f"作者の保留: label {', '.join(held)} が付いている間は merge しない"
    if _HOLD_TITLE.search(meta.title or ""):
        return f"作者の保留: タイトルに merge しない指示がある ({meta.title[:60]})"
    return None


def _readable(summary: str) -> str:
    """The failed steps and failed lines as they are, then the last lines of the failed log."""
    from paw.adapters.gh import clean_log
    steps, _, log = (summary or "").partition("failed log (tail):\n")
    tail = [ln for ln in clean_log(log) if ln.strip()][-_TAIL_LINES:]
    out = steps.strip() + ("\n\n末尾:\n" + "\n".join(tail) if tail else "")
    # A fence inside the log would end the comment's code block early.
    return out.replace("```", "'''")


def _tell_author(conn, ctx, job: JobView, repo: str, num: int, head: str, what: str,
                 **fill) -> None:
    """One COMMENT review per (head, reason) that tells the author what blocks the merge."""
    key = f"{job.id}:tell:{what}:{head}"
    if key in job.data.get("told", []):
        return
    author = ctx.github.pr_meta(repo, num).author
    body = (f"{BOT_MARK}tell {job.id[:8]} {what} {head[:12]} -->\n@{author} "
            + _TELL[what].format(sha=head[:8], base=ctx.policy.base_for(repo), **fill))
    try:
        outbox.execute(conn, job.id, key, "review_pr", repo,
                       json.dumps({"pr": num, "body": body}, ensure_ascii=False),
                       ctx.remotes["review_pr"], ctx.policy.decide(Action("review_pr", repo, [])))
    except Exception as e:      # a comment that did not post must not stop the merge watch
        log.warning("could not tell the author of %s#%s (%s): %s", repo, num, what, e)
        return
    job.data.setdefault("told", []).append(key)
    save(conn, job)


def _approve_and_merge(conn, ctx, job: JobView, repo: str, num: int, head: str) -> None:
    """After the owner's approval: approve the reviewed commit, bring it up to date with the base
    if GitHub requires that (GitHub's own update-branch, pinned to the reviewed commit), and merge
    once CI is green and GitHub reports it mergeable. Never admin. Any other new commit on the PR
    stops the merge: it was not reviewed."""
    owner = Verdict(Decision.AUTO, ["approved by owner"])
    sha = job.data["sha"]
    target = job.data.get("merge_sha", sha)
    if head != target:
        parents = ctx.github.commit_parents(repo, head)
        # A merge of the base into the reviewed commit (ours or the author's) adds no new code
        # to review; anything else is new work and is reviewed again.
        if len(parents) == 2 and target in parents:
            job.data["merge_sha"] = target = head
            save(conn, job)
        else:
            # The author pushed after the review: review the new head from scratch.
            for k in ("review", "sha", "last", "passes", "merge_sha", "updated_from", "merge_wait"):
                job.data.pop(k, None)
            job.data["approved"] = [g for g in job.data.get("approved", []) if g != "approve_pr"]
            job.data["rereviews"] = job.data.get("rereviews", 0) + 1
            save(conn, job)
            return
    # Approve only once the head is known to be the reviewed commit (or its merge with the base):
    # GitHub refuses a pinned approval of a commit the PR has moved past.
    outbox.execute(conn, job.id, f"{job.id}:{target}", "approve_pr", repo,
                   json.dumps({"pr": num, "sha": target}),
                   ctx.remotes["approve_pr"], owner)
    _mark(conn, ctx, job, repo, num, target)
    if hold := _author_hold(ctx.github.pr_meta(repo, num)):
        if job.data.get("merge_wait") != hold:
            job.data["merge_wait"] = hold
            save(conn, job)
        return
    st = ctx.github.pr_status(repo, num)
    if st.merge_state == "DIRTY":
        # Waiting for the author is a wait, not the owner's decision. Every tick
        # looks again: the author's merge of the base goes on to merge, new code is reviewed again.
        note_wait(conn, job, f"PR {num} は {ctx.policy.base_for(repo)} と衝突: 作者 ({ctx.github.pr_meta(repo, num).author}) の"
                  "解消待ち (paw は他の人のブランチに push しない)")
        _tell_author(conn, ctx, job, repo, num, head, "conflict")
        return
    behind_ok = st.merge_state == "BEHIND" and not sync_behind(ctx, repo)
    if st.merge_state == "BEHIND" and st.state == "open" and not behind_ok:
        if any(c in ("failure", "timed_out", "cancelled") for c in st.checks):
            # Red for its own reasons: updating it would only spend another CI run.
            lane.release(conn, repo, job.id)
            job.data["merge_wait"] = f"CI が失敗しているため ベースブランチに追いつかせない: {list(st.checks)}"
            save(conn, job)
            return
        if any(c in (None, "pending") for c in st.checks):
            job.data["merge_wait"] = "CI 実行中: 終わってから ベースブランチに追いつかせる"
            save(conn, job)
            return
        holder = lane.take(conn, repo, job.id)
        if holder:
            job.data["merge_wait"] = f"merge 順番待ち: {lane.holder_label(conn, holder)} が先に merge 処理中"
            save(conn, job)
            return
        if job.data.get("updated_from") != target:
            outbox.execute(conn, job.id, f"{job.id}:update:{target}", "update_branch", repo,
                           json.dumps({"pr": num, "sha": target}), ctx.remotes["update_branch"], owner)
            job.data["updated_from"] = target
            save(conn, job)
        return
    if st.state == "merged":
        move(conn, job, State.COMPLETED, f"PR {num} approved; merged by someone else")
        return
    if ci_freeze.holds(conn, repo, None) and (frozen := ci_freeze.holds(
            conn, repo, None, {"paths": _pr_paths(ctx, job, repo, num, head)})):
        if job.data.get("merge_wait") != frozen:
            job.data["merge_wait"] = frozen
            save(conn, job)
        return
    if not behind_ok:
        job.data.pop("behind_refused", None)
    elif job.data.get("behind_refused"):
        return
    # Paw does not run local-ci on someone else's PR; its author does.
    lci = ctx.repo_cfg.get(repo, {}).get("local_ci")
    check = (lci or {}).get("check") or "pr-ci"
    got = ctx.github.ci_check(repo, head, check) if lci and st.merge_state != "CLEAN" else None
    ran = got[0] if got else None
    if lci and st.merge_state != "CLEAN" and ran in _NOT_RUN:
        why = f"作成者の Local CI 待ち: {check} が head に無い (paw は他の人の PR で local-ci を回さない)"
        if job.data.get("merge_wait") != why:
            job.data["merge_wait"] = why
            save(conn, job)
        _tell_author(conn, ctx, job, repo, num, head, "not_run", check=check)
        return
    if ran in _RED:
        why = f"作成者の修正待ち: {check} が head で失敗"
        if job.data.get("merge_wait") != why:
            job.data["merge_wait"] = why
            save(conn, job)
        # Nothing to show (=an old red with no log, the latest run cancelled): a comment with no
        # failure in it only confuses the author, so wait for the next run instead ).
        if detail := _readable(got[1]):
            _tell_author(conn, ctx, job, repo, num, head, "red", check=check,
                         summary=detail[-_SUMMARY_MAX:])
        return
    gate = merge_gate(Action("merge_pr", repo, [], checks=st.checks,
                             merge_state="CLEAN" if behind_ok else st.merge_state))
    if gate.verdict != Decision.AUTO:
        job.data["merge_wait"] = "; ".join(gate.reasons)
        save(conn, job)
        return
    if not merged_unless_refused(conn, job, repo, behind_ok, lambda: outbox.execute(
            conn, job.id, job.id, "merge_pr", repo, json.dumps({"pr": str(num), "sha": target}),
            ctx.remotes["merge_pr"], gate)):
        return
    lane.release(conn, repo, job.id)
    move(conn, job, State.COMPLETED, f"approved and merged PR {num} for the owner")


def reviewing(conn, ctx, job: JobView) -> None:
    repo, num = pr_of(job)
    if repo not in ctx.repo_cfg:
        move(conn, job, State.CANCELLED, "review repository is no longer allowlisted")
        return
    meta = ctx.github.pr_meta(repo, num)
    if meta.state == "merged":
        move(conn, job, State.COMPLETED, f"PR {num} was merged (by its author or another reviewer)")
        return
    if meta.state != "open":
        move(conn, job, State.CANCELLED, f"PR is {meta.state}")
        return
    saved_findings = (job.data.get("review") or {}).get("findings", [])
    if any(f["severity"] == "must" for f in saved_findings):
        job.data["approved"] = [a for a in job.data.get("approved", []) if a != "approve_pr"]
        move(conn, job, State.COMPLETED, "saved must-fix review remains unresolved; no automatic approval")
        return
    if "approve_pr" in job.data.get("approved", []):
        _approve_and_merge(conn, ctx, job, repo, num, meta.head_sha)
        return
    if "review" in job.data:
        return

    rv = job.data.setdefault("passes", {"n": 0, "clean": 0})
    key = f"{job.id}:prreview:r{job.data.get('rereviews', 0)}:p{rv['n']}{fresh(job)}{asked(job, 'prreview')}"
    task = ctx.agents.find(key)
    if task is None:
        wt = ctx.workspace.prepare_pr(repo, num, meta.head_sha, meta.base)
        # The commit this task reads: the head may move before its result comes back.
        job.data["reviewing_sha"] = meta.head_sha
        save(conn, job)
        task = ctx.agents.ensure_task(
            key, "paw-review", f"review PR {repo}#{num}",
            prompts.review_body(f"# {meta.title}\n(PR by {meta.author})", None,
                                diff_file=ctx.workspace.write_diff(wt, meta.base), answers=job.data.get("answers")),
            workspace=wt)
    res = ctx.agents.result(task)
    if res.status == "pending":
        return
    if res.status == "asked":
        ask_owner(conn, job, res.output, role="prreview")
        return
    out = prompts.parse_review(res.output) if res.status == "done" else None
    rv["n"] += 1
    if out is None:
        rv["bad"] = rv.get("bad", 0) + 1
        if rv["bad"] >= MAX_BAD_OUTPUTS:
            move(conn, job, State.BLOCKED, f"review task {res.status} without a usable review")
        else:
            save(conn, job)
        return
    rr = (ctx.repo_cfg.get(repo) or {}).get("review_requests") or {}
    passes = rr.get("passes", CLEAN_PASSES)
    must = sum(f["severity"] == "must" for f in out["findings"])
    rv["clean"] = 0 if must else rv["clean"] + 1
    job.data["last"] = out if out["findings"] or "last" not in job.data else job.data["last"]
    if not must and rv["clean"] < passes:
        save(conn, job)
        return
    posted = job.data["last"] if not must else out
    outbox.execute(conn, job.id, job.id, "review_pr", repo,
                   json.dumps({"pr": num, "body": _body(posted, job.id[:8])}, ensure_ascii=False),
                   ctx.remotes["review_pr"], ctx.policy.decide(Action("review_pr", repo, [])))
    job.data.update(review=posted, sha=job.data.get("reviewing_sha", meta.head_sha))
    if must:
        # Legacy approve_with_findings must not turn a known defect into an approval.
        move(conn, job, State.COMPLETED, f"posted review with {must} must-fix findings")
        return
    if rr.get("auto_approve"):
        # A PR with nothing must-fix after the review loop may be approved
        # and merged without asking.
        job.data.setdefault("approved", []).append("approve_pr")
        save(conn, job)
        return
    job.data["gate"] = "approve_pr"
    move(conn, job, State.HUMAN_REQUIRED, f"{CLEAN_PASSES} 回連続で must 指摘なし: 承認して merge しますか")
