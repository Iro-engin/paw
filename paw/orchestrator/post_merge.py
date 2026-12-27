"""Handle the first failed run and track a recovery issue for repeated failures."""

import json
import logging
import time

from paw.effects import outbox
from paw.orchestrator import base_watch, ci_freeze
from paw.orchestrator.build import _base
from paw.orchestrator.job import JobView, save
from paw.policy.engine import Action
from paw.store import repo as store

log = logging.getLogger(__name__)
# After a rerun is asked for, the run still lists its old failure for a while.
RERUN_SETTLE_S = 600


def _key(repo: str, workflow: str) -> str:
    return f"post_merge_fail:{repo}:{workflow}"


def triage(conn, ctx, job: JobView, repo: str, failures: list[dict]) -> bool:
    """True when every failure has since gone green. Otherwise the job waits on the fix issue."""
    waits = []
    left = job.data.setdefault("left_red", [])
    own = job.repo_issue[1] if job.repo_issue else None
    for f in failures:
        if f["workflow"] in left:
            continue
        history = ctx.github.workflow_runs(repo, f["workflow"], _base(ctx, repo))
        ids = [r["run_id"] for r in history]
        found = f["run_id"] in ids
        # A run missing from the listing is older than every run listed.
        at = ids.index(f["run_id"]) if found else len(history)
        if any(r["conclusion"] == "success" for r in history[:at]):
            continue
        older = history[at + 1:] if found else []
        if _rerunning(conn, ctx, job, repo, f, older):
            waits.append(f"merge 後の {f['workflow']} が失敗: 失敗した job を再実行中 ({f['url']})")
            continue
        issue = _fix_issue(conn, ctx, job, repo, f, older)
        if issue == own:
            # this job's own fix merged and the workflow is still red. Waiting on
            # itself never ends; what is left is a new breakage with its own issue.
            issue = _fix_issue(conn, ctx, job, repo, f, [], left_by=own)
            ci_freeze.mark(conn, repo, f["workflow"], issue, replace=True,
                           paths=ci_freeze.base_paths(conn, ctx, repo, f["workflow"]))
            left.append(f["workflow"])
            save(conn, job)
            continue
        ci_freeze.mark(conn, repo, f["workflow"], issue,
                       paths=ci_freeze.base_paths(conn, ctx, repo, f["workflow"]))
        waits.append(f"merge 後の {f['workflow']} が失敗: #{issue} の修正を待つ")
    if not waits:
        return True
    if job.data.get("merge_wait") != "; ".join(waits):
        job.data["merge_wait"] = "; ".join(waits)
        save(conn, job)
    return False


def _streak(conn, repo: str, failed: dict, older: list[dict]) -> tuple[list[dict], dict]:
    """The failing runs this run's streak is made of, newest first, and the streak on record.
    `older`: the workflow's earlier runs on the base, newest first."""
    seen = json.loads(store.get_cursor(conn, _key(repo, failed["workflow"])) or "{}")
    streak = [failed]
    for r in older:
        # A streak recorded from a later run (=a fix left the workflow red) ends there.
        if r["conclusion"] == "success" or streak[-1]["run_id"] == seen.get("since"):
            break
        if r["conclusion"] == "failure":
            streak.append(r)
    return streak, seen


def _rerunning(conn, ctx, job: JobView, repo: str, failed: dict, older: list[dict]) -> bool:
    """True while the failed jobs of a first failure are being run once more."""
    streak, seen = _streak(conn, repo, failed, older)
    if len(streak) > 1 or seen.get("since") == failed["run_id"] or "rerun_run" not in ctx.remotes:
        return False
    key = f"post_merge_rerun:{repo}:{failed['run_id']}"
    asked = store.get_cursor(conn, key)
    if asked is None:
        try:
            outbox.execute(conn, job.id, key, "rerun_run", repo,
                           json.dumps({"run_id": failed["run_id"]}), ctx.remotes["rerun_run"],
                           ctx.policy.decide(Action("rerun_run", repo, ())))
        except Exception as e:      # too old to rerun, not permitted, gh down: ask for a fix
            log.warning("rerun of %s did not start: %s", failed["url"], e)
            store.set_cursor(conn, key, "0")
            return False
        asked = str(time.time())
        store.set_cursor(conn, key, asked)
        log.info("rerunning the failed jobs of %s", failed["url"])
    return time.time() - float(asked) < RERUN_SETTLE_S


def _fix_issue(conn, ctx, job: JobView, repo: str, failed: dict, older: list[dict],
               left_by: int | None = None) -> int:
    """The issue for the failing streak this run belongs to, filed once per streak."""
    streak, seen = _streak(conn, repo, failed, older)
    first = streak[-1]
    if seen.get("since") == first["run_id"]:
        return seen["issue"]
    pr = job.data.get("pr")
    ours = first["run_id"] == failed["run_id"]
    jobs = ctx.github.failed_jobs(repo, first["run_id"])
    rerun = store.get_cursor(conn, f"post_merge_rerun:{repo}:{failed['run_id']}")
    base = _base(ctx, repo)
    lines = [f"`{base}` に merge した後の `{failed['workflow']}` が失敗しました。"
             + ("その後の merge でも失敗が続いています。" if len(streak) > 1 else "")
             + ("失敗した job を 1 回再実行しましたが、また失敗しました。" if rerun not in (None, "0")
                else "") + "\n",
             f"- 失敗し始めた run: {first['url']} (commit {first['sha'][:8]})",
             f"- 失敗した job: {', '.join(jobs) or '(取得できず)'}"]
    if ours and pr:
        lines.append(f"- 失敗し始めた merge: #{pr}")
    if not ours:
        lines.append(f"- 最新の失敗: {failed['url']}")
    if left_by:
        lines.append(f"- #{left_by} の修正を merge した後も失敗が残っています (=別の原因)")
    if excerpt := ctx.github.failed_log(repo, failed["run_id"]):
        lines.append(f"\n## 失敗したログ ({failed['url']})\n```text\n{excerpt}\n```")
    lines.append(f"\n## やること\nrun のログから原因を特定し、この workflow が `{base}` で成功する状態に"
                 "戻してください。直す PR を merge した後、この workflow が成功した run の URL を"
                 "貼ってください。\n\nこの失敗が続いている間に merge された paw の job は、"
                 "この workflow が成功するまで完了を待っています。")
    title = (f"{base_watch.TITLE_PREFIX}merge 後の {failed['workflow']} が"
             + ("失敗し続けている" if len(streak) > 1 else "失敗した"))
    number = int(outbox.execute(
        conn, job.id, f"post_merge_fail:{repo}:{first['run_id']}", "create_issue", repo,
        json.dumps({"title": title[:120], "body": "\n".join(lines), "assignee": ctx.me,
                    "marker": f"<!-- paw:post-merge-fail {first['run_id']} -->"}, ensure_ascii=False),
        ctx.remotes["create_issue"], ctx.policy.decide(Action("create_issue", repo, ())),
    ).lstrip("#"))
    store.set_cursor(conn, _key(repo, failed["workflow"]),
                     json.dumps({"issue": number, "since": first["run_id"]}))
    base_watch.mark_urgent(conn, repo, number)
    return number
