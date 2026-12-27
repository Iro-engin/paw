"""PR_READY -> REVIEW_WAIT -> COMPLETED. Every remote write goes through policy + outbox."""

import json
import logging
import time

from paw.effects import outbox
from paw.jobs.state import HOLD_WAIT_PREFIX, State
from paw.orchestrator import ci_freeze, ci_gate, dev_verify, lane, post_merge, push_gate, review
from paw.orchestrator.build import _base, resume_repair, retry
from paw.orchestrator.job import JobView, granted, move, note_wait, save
from paw.policy.engine import Action, Decision, Verdict
from paw.policy.merge import merge_gate
from paw.store import repo as store

log = logging.getLogger("paw.ship")

# Every text paw posts carries this marker; the account itself is shared with the owner.
BOT_MARK = "<!-- paw:"


def _owner_ok(job: JobView, gate: str, v: Verdict) -> Verdict:
    """An APPROVAL verdict the owner already granted for this job counts as AUTO."""
    if v.verdict == Decision.APPROVAL and granted(job, gate, v):
        return Verdict(Decision.AUTO, ["approved by owner", *v.reasons])
    return v


def _after_push(conn, ctx, job: JobView, repo: str) -> bool:
    """The repo's post-push check on the pushed head. Findings go
    back to the worker once; if they stay, they are marked reviewed after paw-review passed.
    False when the job went back to implementation."""
    cfg = ctx.repo_cfg.get(repo, {})
    if not cfg.get("post_push"):
        return True
    ok, out = ctx.workspace.hook(job.data["worktree"], cfg["post_push"])
    if ok:
        return True
    if "hook_retried" not in job.data:
        job.data["hook_retried"] = job.data["attempt"]
        retry(conn, ctx, job, "The repository's post-push check reported findings. Fix them; "
              "if one is a false positive, leave a one-line code comment saying why:\n"
              + out[-4000:])
        return False
    job.data["hook_needs_review_mark"] = True
    return True


SYNC_SETTLE_S = 600


_wait = note_wait


def _take_lane(conn, job: JobView, repo: str) -> bool:
    """Only the repository's merge lane holder updates its PR against the base."""
    holder = lane.take(conn, repo, job.id)
    if holder:
        _wait(conn, job, f"merge 順番待ち: {lane.holder_label(conn, holder)} が先に merge 処理中")
    return holder is None


def _sync_mechanically(conn, ctx, job: JobView, repo: str) -> bool:
    """The lane holder, reviewed and green but BEHIND: merge the base, run the local CI checks,
    push and re-run the post-push check, without a new implementation attempt. False on a
    conflict (the worker resolves it). A just-synced PR is left alone while GitHub catches up."""
    if not job.data.get("sync_unpushed"):
        if time.time() - job.data.get("synced_at", 0) < SYNC_SETTLE_S:
            return True
        job.data["synced_at"] = time.time()
        result = ctx.workspace.sync_base(job.data["worktree"], _base(ctx, repo))
        if result == "conflict":
            return False
        if result != "merged":
            save(conn, job)
            return True
        job.data["sync_unpushed"] = True
    status, log = ctx.workspace.checks(job.data["worktree"], _base(ctx, repo))
    if status == "pending":
        save(conn, job)
        return True
    job.data.pop("sync_unpushed")
    if status == "failed":
        lane.release(conn, repo, job.id)
        retry(conn, ctx, job, f"After merging origin/{_base(ctx, repo)} into this branch (already "
              "committed locally), the repository's CI checks fail (run locally, same commands as "
              f"the PR workflows). Fix them on top of that merge:\n{log[-4000:]}")
        return True
    n = job.data.get("syncs", 0) + 1
    job.data["syncs"] = n
    if not _push(conn, ctx, job, repo, f"{job.id}:sync{n}"):
        return True
    _after_push(conn, ctx, job, repo)
    save(conn, job)
    return True


def _send_back_to_merge(conn, ctx, job: JobView, repo: str, merge_state: str) -> None:
    """A real conflict (or a sync that conflicted): the worker merges the base, once per push."""
    if job.data.get("sync_attempt") == job.data["pushed_attempt"]:
        return
    job.data["sync_attempt"] = job.data["pushed_attempt"]
    base = _base(ctx, repo)
    shared = ctx.repo_cfg.get(repo, {}).get("overlap_ignore", [])
    regen = (f" Files other jobs also change ({', '.join(shared)}) are regenerated, not "
             "hand-merged: take the base version, then rerun the generator so it "
             "reflects this branch.") if shared else ""
    retry(conn, ctx, job, f"The PR is {merge_state} against {base}. Run "
          f"`git fetch origin && git merge origin/{base}`, resolve conflicts, keep "
          f"tests passing, and commit (no rebase, no force).{regen}")


def _last_pushed(conn, job: JobView) -> str | None:
    """The commit this job pushed last (jobs from before `pushed_sha` was kept: the outbox)."""
    if job.data.get("pushed_sha"):
        return job.data["pushed_sha"]
    row = conn.execute("SELECT remote_ref FROM outbox WHERE job_id = ? AND action_type = "
                       "'commit_branch' AND status = 'confirmed' AND remote_ref IS NOT NULL "
                       "ORDER BY updated_at DESC LIMIT 1", (job.id,)).fetchone()
    return row[0] if row else None


def _push(conn, ctx, job: JobView, repo: str, source: str, adopted: bool = False) -> bool:
    """Push the job branch. A worker may have rebased it: the push may then replace the commit
    paw pushed last (the lease), never anything else. Commits others only added on top of the
    lease are merged in and pushed once more (_adopt); any other rejection goes to the owner.
    False when the job stopped for the owner."""
    limit = ctx.repo_cfg.get(repo, {}).get("max_pr_heads")
    if limit is not None:
        key = outbox.effect_key(source, "commit_branch", repo)
        known = conn.execute("SELECT 1 FROM outbox WHERE effect_key=?", (key,)).fetchone()
        used = conn.execute("SELECT COUNT(*) FROM outbox WHERE job_id=? AND action_type='commit_branch'",
                            (job.id,)).fetchone()[0]
        if not known and used >= limit:
            job.data["gate"] = "ci_budget"
            move(conn, job, State.HUMAN_REQUIRED, f"自動pushの上限（{limit} head）に到達しました。CIは追加起動しません。")
            return False
    payload = {"branch": job.branch, "worktree": job.data["worktree"]}
    if lease := _last_pushed(conn, job):
        payload["lease"] = lease
    if job.data.get("adopted"):
        payload["keep"] = job.data["adopted"]
    push = Action("commit_branch", repo, job.data["paths"], branch=job.branch)
    try:
        job.data["pushed_sha"] = outbox.execute(
            conn, job.id, source, "commit_branch", repo, json.dumps(payload),
            ctx.remotes["commit_branch"], _owner_ok(job, "push", ctx.policy.decide(push)))
    except outbox.PushRejected as e:
        if not adopted and lease and _adopt(conn, ctx, job, lease):
            if _push(conn, ctx, job, repo, source, adopted=True):
                return True
            if job.data.get("pushed_sha") != lease:       # still held: the lease stays paw's own
                job.data["pushed_sha"] = lease
                save(conn, job)
            return False
        job.data["gate"] = "push_rejected"
        move(conn, job, State.HUMAN_REQUIRED, f"push を中止: {e}"[:300])
        return False
    return True


def _adopt(conn, ctx, job: JobView, lease: str) -> bool:
    """Adopt unexpected remote commits when safe and send new changes back through checks."""
    try:
        result, remote = ctx.workspace.adopt_remote(job.data["worktree"], job.branch, lease)
    except Exception as e:      # noqa: BLE001 - a failed fetch leaves it to the owner, as before
        log.warning("could not look at the remote branch head", extra={
            "job_id": job.id, "branch": job.branch, "error": repr(e)[:300]})
        return False
    if result != "merged":
        log.info("remote branch head not adopted", extra={
            "job_id": job.id, "branch": job.branch, "result": result, "remote": remote})
        return False
    job.data["pushed_sha"] = remote
    job.data["adopted"] = [*job.data.get("adopted", []), remote]
    save(conn, job)
    store.note(conn, job.id, f"他の人が {job.branch} に push した {remote[:12]} (paw の前回 push "
               f"{lease[:12]} の子孫) を衝突なしで merge して取り込み、push し直す")
    log.warning("adopted commits others pushed onto the job branch", extra={
        "job_id": job.id, "branch": job.branch, "lease": lease, "remote": remote})
    return True


def pr_ready(conn, ctx, job: JobView) -> None:
    repo, num = job.repo_issue
    base = _base(ctx, repo)
    if not _push(conn, ctx, job, repo, f"{job.id}:a{job.data['attempt']}"):
        return
    if "pr" not in job.data:
        spec = job.data["spec"]
        title, _ = ctx.github.issue(repo, num)
        pr = Action("create_pr", repo, job.data["paths"], branch=job.branch, base=base)
        payload = {"branch": job.branch, "base": base, "issue": num, "title": title[:100],
                   "spec": spec, "owner_changes": job.data.get("owner_changes")}
        if evidence := job.data.get("quality_evidence"):
            payload["quality_evidence"] = evidence
        if ctx.repo_cfg.get(repo, {}).get("draft_until_reviewed"):
            # Checks that skip drafts stay off while review may still send the work back.
            payload["draft"] = True
            job.data["draft"] = True
        job.data["pr"] = outbox.execute(
            conn, job.id, job.id, "create_pr", repo, json.dumps(payload, ensure_ascii=False),
            ctx.remotes["create_pr"], _owner_ok(job, "push", ctx.policy.decide(pr)))
    job.data["pushed_attempt"] = job.data["attempt"]
    move(conn, job, State.REVIEW_WAIT, f"PR {job.data['pr']} updated")
    if _after_push(conn, ctx, job, repo):
        save(conn, job)


# "cancelled": superseded by a newer run of the same workflow (deploy concurrency groups).
_RUN_OK = frozenset({"success", "skipped", "neutral", "cancelled"})
NO_RUNS_GRACE_S = 1800


def _merge_in_flight(conn, repo: str, job_id: str) -> bool:
    """One merge at a time per repo: the next waits until the last one's workflows finished."""
    for r in conn.execute("SELECT checkpoint FROM jobs WHERE thread_key LIKE ? AND job_id != ? "
                          "AND state = ?", (f"gh:{repo}#%", job_id, State.REVIEW_WAIT)):
        if "merged_at" in json.loads(r["checkpoint"] or "{}"):
            return True
    return False


def _after_merge(conn, ctx, job: JobView, repo: str) -> None:
    """Wait for merge workflows or the deployment revision before post-deploy verification."""
    runs = ctx.github.merge_runs(repo, job.data["pr"])
    if not runs:
        if time.time() - job.data["merged_at"] <= NO_RUNS_GRACE_S:
            return
        settings = ctx.repo_cfg.get(repo, {}).get("dev_verify") or {}
        if repo in ctx.dev and dev_verify.needs_deploy(job, settings):
            job.data["deployed_at"] = time.time()
            move(conn, job, State.DEV_VERIFYING, "merged; waiting for the deployed revision")
        else:
            move(conn, job, State.COMPLETED, "merged; no workflow ran on the merge commit")
        return
    if any(r == "pending" for r in runs):
        return
    bad = [r for r in runs if r not in _RUN_OK]
    failures = [r for r in ctx.github.merge_run_details(repo, job.data["pr"])
                if r["conclusion"] not in _RUN_OK] if bad else []
    if bad and not failures:
        move(conn, job, State.BLOCKED, f"workflow failed after merge: {bad}")
    elif bad and not post_merge.triage(conn, ctx, job, repo, failures):
        return
    else:
        done = (f"merged; {len(runs)} post-merge workflows passed" if not bad else
                f"merged; failed post-merge workflows passed again later: {bad}")
        if repo in ctx.dev:
            job.data["deployed_at"] = time.time()
            move(conn, job, State.DEV_VERIFYING, done + "; verifying on dev")
        else:
            move(conn, job, State.COMPLETED, done)


def _mark_merged(conn, job: JobView, reason: str) -> None:
    if job.repo_issue:
        lane.release(conn, job.repo_issue[0], job.id)
    job.data["merged_at"] = time.time()
    job.data["merged_reason"] = reason
    save(conn, job)


def review_wait(conn, ctx, job: JobView) -> None:
    repo, _ = job.repo_issue
    if "merged_at" in job.data:
        _after_merge(conn, ctx, job, repo)
        return
    st = ctx.github.pr_status(repo, job.data["pr"])
    if st.state == "merged":
        _mark_merged(conn, job, "merged by a human")
        return
    if st.state == "closed":
        move(conn, job, State.CANCELLED, "PR closed without merge")
        return
    if resume_repair(conn, ctx, job):
        return
    if job.data.get("resplit"):
        from paw.orchestrator import resplit
        resplit.step(conn, ctx, job, repo)
        return
    if fb := job.data.pop("blocked_feedback", None):
        retry(conn, ctx, job, fb)          # resumed with a fresh budget: the send-back it ran out on
        return

    seen = set(job.data.get("seen_comments", []))
    fresh = [c for c in st.comments if c.comment_id not in seen and BOT_MARK not in c.body]
    if fresh:
        job.data["seen_comments"] = sorted(seen | {c.comment_id for c in fresh})
        save(conn, job)
        retry(conn, ctx, job, "Review comments:\n" + "\n---\n".join(c.body for c in fresh))
        return
    # CI cannot run at all (e.g. Actions billing): red checks are not this job's fault, so review
    # goes on but nothing is sent back for CI and nothing merges.
    paused = ctx.repo_cfg.get(repo, {}).get("ci_unavailable")
    red = not paused and any(c in ("failure", "timed_out", "cancelled") for c in st.checks)
    # A check of a workflow still in the branch is this change's to fix, never "old red" to sync.
    live = red and push_gate.live(ctx, job, repo, st.failed)
    if red and not live and ci_gate.old_red_only(ctx, job, repo):
        _wait(conn, job, "古い CI の赤だけが残る head: ベースブランチを取り込んで新しい head にする")
        if not _sync_mechanically(conn, ctx, job, repo):
            _send_back_to_merge(conn, ctx, job, repo, "conflicting")
        return
    if red and not ci_gate.rerunning(conn, ctx, job, repo):
        lane.release(conn, repo, job.id)     # a red PR never holds the merge lane
        if job.data.get("ci_fixed_attempt") != job.data["pushed_attempt"]:
            # No push until the failed check passes locally (push_gate).
            if push_gate.stops(conn, ctx, job, repo, st.failed):
                return
            job.data["ci_fixed_attempt"] = job.data["pushed_attempt"]
            retry(conn, ctx, job, ci_gate.failed_check_feedback(ctx, job, repo)
                  or f"CI checks failed: {list(st.checks)}")
        return
    if not red:
        push_gate.clear(conn, job)
    if st.merge_state == "DIRTY":
        _send_back_to_merge(conn, ctx, job, repo, st.merge_state)
        return
    # BEHIND alone is no reason to touch the PR: it is brought up to date on its merge turn only.
    if not review.passed(conn, ctx, job, repo):
        return
    if job.data.get("draft"):
        ready = Action("ready_pr", repo, job.data["paths"], branch=job.branch)
        outbox.execute(conn, job.id, f"{job.id}:ready", "ready_pr", repo,
                       json.dumps({"pr": job.data["pr"]}), ctx.remotes["ready_pr"],
                       _owner_ok(job, "push", ctx.policy.decide(ready)))
        job.data.pop("draft")
        save(conn, job)
        return
    if paused:
        _wait(conn, job, f"CI 停止中のため merge しない: {paused}")
        return
    if job.data.pop("hook_needs_review_mark", None):
        reviewed = ctx.repo_cfg.get(repo, {}).get("post_push_reviewed")
        if reviewed:
            ctx.workspace.hook(job.data["worktree"], reviewed)
        save(conn, job)
        return
    waits = ctx.repo_cfg.get(repo, {}).get("merge_waits_for_deploy", True)
    if waits and _merge_in_flight(conn, repo, job.id):
        return
    if frozen := ci_freeze.holds(conn, repo, job.repo_issue[1], job.data):
        _wait(conn, job, frozen)
        return
    # Ready but for CI: the repo's local-ci + CI run here, once per head (repo config local_ci).
    gate = ci_gate.gate(conn, ctx, job, repo)
    if gate == ci_gate.CONFLICT:
        _send_back_to_merge(conn, ctx, job, repo, "conflicting (local-ci could not merge it)")
    if gate != "go":
        return
    if any(c in (None, "pending") for c in st.checks):
        _wait(conn, job, "CI 実行中: 終わってから merge の順番に並ぶ")
        return
    successful = {name for name, state in st.named_checks if state == "success"}
    missing = set(ctx.repo_cfg.get(repo, {}).get("required_checks") or ()) - successful
    if missing:
        _wait(conn, job, "必須チェックの成功待ち: " + ", ".join(sorted(missing)))
        return
    if ctx.repo_cfg.get(repo, {}).get("quality"):
        from paw.orchestrator import quality

        wt = job.data["worktree"]
        pushed = _last_pushed(conn, job)
        if not pushed or ctx.workspace.head(wt) != pushed:
            _wait(conn, job, "品質ゲートの検証対象とPRのコミットが一致していません")
            return
        if job.data.get("quality_verified_sha") != pushed:
            paths = ctx.workspace.changed_paths(wt, _base(ctx, repo), include_renamed_source=True)
            status, log = quality.green(ctx, job, repo, paths, _base(ctx, repo))
            if status == "pending":
                _wait(conn, job, "マージ対象の品質ゲート実行待ち")
                return
            if status != "passed":
                retry(conn, ctx, job, "Merge head failed the coverage or mutation gate:\n" + log)
                return
            job.data.update(paths=paths, quality_verified_sha=pushed, quality_evidence=log[-1500:])
            save(conn, job)
    if hold := job.data.get("merge_hold"):
        lane.release(conn, repo, job.id)
        _wait(conn, job, f"{HOLD_WAIT_PREFIX}{hold}")
        return
    if not _take_lane(conn, job, repo):
        return
    behind = st.merge_state == "BEHIND"
    # Sync migration numbers with the base before merging.
    if behind and (sync_behind(ctx, repo)
                   or ctx.workspace.migration_collisions(job.data["worktree"], _base(ctx, repo))):
        if not _sync_mechanically(conn, ctx, job, repo):
            _send_back_to_merge(conn, ctx, job, repo, st.merge_state)
        return
    if not behind:
        job.data.pop("behind_refused", None)
    elif job.data.get("behind_refused"):
        lane.release(conn, repo, job.id)
        return
    # Without sync_behind the base does not require up-to-date branches: BEHIND merges as is.
    merge = Action("merge_pr", repo, job.data["paths"], branch=job.branch, base=_base(ctx, repo),
                   checks=st.checks, merge_state="CLEAN" if behind else st.merge_state)
    v = _owner_ok(job, "merge", ctx.policy.decide(merge))
    if v.verdict == Decision.APPROVAL and merge_gate(merge).verdict == Decision.AUTO:
        # CI passed but the change is sensitive: the owner decides, and is told so.
        job.data["gate"] = "merge"
        move(conn, job, State.HUMAN_REQUIRED, "CI は通過。慎重に扱う変更なので merge の承認待ち: "
             + "; ".join(v.reasons))
        return
    if v.verdict != Decision.AUTO:
        if job.data.get("merge_wait") != "; ".join(v.reasons):
            job.data["merge_wait"] = "; ".join(v.reasons)
            save(conn, job)
        return
    job.data.pop("merge_wait", None)
    verified_sha = _last_pushed(conn, job)
    if not verified_sha:
        lane.release(conn, repo, job.id)
        _wait(conn, job, "検証したpushのコミット記録がありません。再検証が必要です")
        return
    if not merged_unless_refused(conn, job, repo, behind, lambda: outbox.execute(
            conn, job.id, job.id, "merge_pr", repo, json.dumps({"pr": job.data["pr"], "sha": verified_sha}),
            ctx.remotes["merge_pr"], v)):
        return
    _mark_merged(conn, job, f"merged PR {job.data['pr']} ({'; '.join(v.reasons)})")


def sync_behind(ctx, repo: str) -> bool:
    """The base requires up-to-date branches (GitHub's strict), so BEHIND blocks a merge."""
    return bool(ctx.repo_cfg.get(repo, {}).get("sync_behind"))


def merged_unless_refused(conn, job: JobView, repo: str, behind: bool, merge) -> bool:
    """Run `merge`; False when GitHub refused a BEHIND PR, which then waits (no sync push)."""
    try:
        merge()
    except (outbox.Ambiguous, outbox.NeedsHuman):
        raise
    except RuntimeError as e:
        if not behind:
            raise
        _refused_behind(conn, job, repo, e)
        return False
    return True


def _refused_behind(conn, job: JobView, repo: str, e: Exception) -> None:
    """GitHub still wants it up to date (strict back on?): wait for CLEAN. The owner turns
    `sync_behind` on if that is the new rule."""
    log.warning("merge of a BEHIND PR refused; waiting without a sync",
                extra={"job_id": job.id, "repo": repo, "error": repr(e)[:300]})
    lane.release(conn, repo, job.id)
    job.data["behind_refused"] = True
    job.data["merge_wait"] = (f"GitHub がベースブランチに追いついていない PR の merge を拒否 (not up to date): "
                              f"{str(e)[:200]}。sync_behind が off のため同期せず待機")
    save(conn, job)
