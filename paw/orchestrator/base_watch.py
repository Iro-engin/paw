"""Detect failed base-branch checks and route recovery through the normal PR flow."""

import json
import uuid
from datetime import datetime

from paw.effects import outbox
from paw.jobs.state import TERMINAL, State
from paw.orchestrator import ci_freeze
from paw.orchestrator.build import _base
from paw.orchestrator.job import load, save
from paw.policy.engine import Action
from paw.store import repo as store
from paw.store.db import now

TITLE_PREFIX = "【ベースブランチ検証失敗】"


def recovery_title(title: str, base: str) -> bool:
    return title.startswith((TITLE_PREFIX, f"【{base} 破損】"))


def _key(repo: str, what: str) -> str:
    return f"base_watch:{what}:{repo}"


def urgent(conn, repo: str) -> set[int]:
    """Issues filed here, worked ahead of everything else like the owner's urgent list."""
    return set(json.loads(store.get_cursor(conn, _key(repo, "urgent")) or "[]"))


def mark_urgent(conn, repo: str, number: int) -> None:
    store.set_cursor(conn, _key(repo, "urgent"), json.dumps(sorted(urgent(conn, repo) | {number})))


def watch(conn, ctx) -> None:
    for repo, cfg in ctx.repo_cfg.items():
        if cfg.get("ci_unavailable"):
            continue  # every run fails while CI cannot run; that says nothing about the base
        if w := cfg.get("post_merge_check"):
            _watch(conn, ctx, repo, w)


def _reverts(conn, repo: str) -> tuple[bool, float]:
    """(a revert is still open, when the last revert merged). A run started before that merge
    still carries the reverted PR, so its failure says nothing new."""
    open_, last = False, 0.0
    for r in conn.execute("SELECT state, checkpoint FROM jobs WHERE thread_key LIKE ?",
                          (f"gh:{repo}#%",)):
        cp = json.loads(r["checkpoint"] or "{}")
        if "revert_of" not in cp:
            continue
        open_ = open_ or (r["state"] not in TERMINAL and "merged_at" not in cp)
        last = max(last, cp.get("merged_at", 0.0))
    return open_, last


def _started(run: dict) -> float:
    try:
        return datetime.fromisoformat(run.get("created", "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _watch(conn, ctx, repo: str, w: dict) -> None:
    done = [r for r in ctx.github.workflow_runs(repo, w["workflow"], _base(ctx, repo))
            if r["conclusion"] in ("success", "failure")]
    if not done or done[0]["conclusion"] == "success":
        return
    bad = done[0]
    open_, merged = _reverts(conn, repo)
    if store.get_cursor(conn, _key(repo, "seen")) == bad["sha"] or open_ or _started(bad) < merged:
        return
    if ci_freeze.fix_under_way(conn, repo, ci_freeze.broken(conn, repo).get(w["workflow"])):
        store.set_cursor(conn, _key(repo, "seen"), bad["sha"])   # the open fix covers this run too
        return
    good = next((r for r in done[1:] if r["conclusion"] == "success"), None)
    prs = ctx.github.merged_prs_between(repo, good["sha"], bad["sha"]) if good else []
    failed = ctx.github.failed_jobs(repo, bad["run_id"])
    suspects = _narrow(prs, failed, w.get("areas") or {})
    unvouched = _unvouched(ctx, repo, bad, good) if len(suspects) == 1 else []
    base = _base(ctx, repo)
    migration_dirs = ctx.repo_cfg[repo].get("migration_dirs") or []
    body = _issue_body(base, bad, good, failed, prs, suspects, migration_dirs, unvouched)
    title = (f"{TITLE_PREFIX}{w['workflow']} が {bad['sha'][:8]} で失敗"
             + (f" (候補 {', '.join(f'#{p['number']}' for p in suspects)})" if suspects else ""))
    issue = int(outbox.execute(
        conn, _anchor(conn, repo, bad), f"base_watch:{repo}:{bad['sha']}", "create_issue", repo,
        json.dumps({"title": title[:120], "body": body, "assignee": ctx.me,
                    "marker": f"<!-- paw:base-watch {bad['sha']} -->"}, ensure_ascii=False),
        ctx.remotes["create_issue"], ctx.policy.decide(Action("create_issue", repo, ())),
    ).lstrip("#"))
    store.set_cursor(conn, _key(repo, "seen"), bad["sha"])
    ci_freeze.mark(conn, repo, w["workflow"], issue,
                   paths=ci_freeze.base_paths(conn, ctx, repo, w["workflow"]))
    culprit = suspects[0] if len(suspects) == 1 and not unvouched else None
    if (w.get("auto_revert") is not True or culprit is None
            or not _revertible(culprit, base, migration_dirs)
            or not _seed_revert(conn, ctx, repo, issue, culprit)):
        mark_urgent(conn, repo, issue)


def _anchor(conn, repo: str, bad: dict) -> str:
    """A finished job that records the failure and owns the issue it filed (outbox rows need one)."""
    job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"paw-base-watch:{repo}:{bad['sha']}"))
    with store.tx(conn):
        if conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone() is None:
            ts = now()
            conn.execute("INSERT INTO jobs(job_id, state, source_event_id, thread_key, created_at, "
                         "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                         (job_id, State.COMPLETED, f"base_watch:{bad['sha']}",
                          f"base-check-failed:{repo}:{bad['sha'][:8]}", ts, ts))
            store._log(conn, job_id, None, State.COMPLETED, f"post-merge check failed: {bad['url']}")
    return job_id


def _narrow(prs: list[dict], failed: list[str], areas: dict) -> list[dict]:
    """The PRs that touched what a failed job checks; all of them when that says nothing."""
    prefixes = [p for name in failed for k, ps in areas.items() if k in name for p in ps]
    if not prefixes:
        return prs
    hit = [p for p in prs if any(f.startswith(x) for f in p["files"] for x in prefixes)]
    return hit or prs


def _unvouched(ctx, repo: str, bad: dict, good: dict | None) -> list[str]:
    """Find failed suites absent from the previous green run before considering a revert."""
    if good is None:
        return []
    red = ctx.github.run_suites(repo, bad["run_id"])["red"]
    if not red:
        return []
    ran = ctx.github.run_suites(repo, good["run_id"])
    return [] if ran["all"] else [s for s in red if s not in ran["ran"]]


def _revertible(pr: dict, base: str, migration_dirs: list[str]) -> bool:
    prefixes = tuple(path.rstrip("/") + "/" for path in migration_dirs)
    return not recovery_title(pr["title"], base) and not any(
        path.startswith(prefixes)
        or any(part.casefold() in {"migration", "migrations"} for part in path.split("/")[:-1])
        for path in pr["files"]
    )


def _issue_body(base, bad, good, failed, prs, suspects, migration_dirs, unvouched=()) -> str:
    lines = [f"`{base}` に merge した後の検査が失敗しました。\n\n- 失敗した run: {bad['url']}",
             f"- 失敗した検査: {', '.join(failed) or '(取得できず)'}"]
    if good is None:
        lines.append("- 前回の成功した run が見つからないため、原因の PR を絞れません。")
    else:
        lines.append(f"- 前回の成功: {good['url']} ({good['sha'][:8]})")
        lines.append("\n## この間に merge された PR\n" + "\n".join(
            f"- #{p['number']} {p['title']}" + (" ← 失敗した検査の対象に触れている" if p in suspects
                                                and len(suspects) < len(prs) else "")
            for p in prs))
    if unvouched:
        lines.append("\n新しく赤くなった " + ", ".join(f"`{s}`" for s in unvouched)
                     + " は、前回の成功した run では走っていません (=関連 test だけを走らせた run)。"
                     "前回の成功はこの suite が通ることを示さないので、もっと前の merge で壊れた"
                     "可能性があり、自動では戻しません。")
    if len(suspects) == 1 and not _revertible(suspects[0], base, migration_dirs):
        lines.append("\nmigration を含む PR、または戻す PR 自体は、自動では戻しません "
                     "(dev の DB に適用済みの migration を消すと、次の migrate が壊れるため)。")
    lines.append(f"\n## やること\n原因を特定し、`{base}` の検査が通る状態に戻してください。"
                 "原因の PR を戻すのが早ければ戻し、直す方が早ければ直します。")
    return "\n".join(lines)


def _seed_revert(conn, ctx, repo: str, issue: int, p: dict) -> bool:
    """A job already at PR_READY whose branch holds `git revert` of the culprit's merge commit.
    False when the revert does not apply cleanly."""
    job_id = str(uuid.uuid4())
    branch = f"paw/job-{job_id[:8]}"
    wt = ctx.workspace.prepare(repo, branch, _base(ctx, repo))
    if not ctx.workspace.revert(wt, p["merge_sha"], f"Revert #{p['number']}: {p['title']}"[:100]):
        return False
    ts = now()
    with store.tx(conn):
        conn.execute("INSERT INTO jobs(job_id, state, source_event_id, thread_key, created_at, "
                     "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                     (job_id, State.PR_READY, f"base_watch:{repo}:{issue}", f"gh:{repo}#{issue}",
                      ts, ts))
        store._log(conn, job_id, None, State.PR_READY,
                   f"base broke; reverting #{p['number']} ({p['merge_sha'][:8]})")
    job = load(conn, job_id)
    need = (ctx.repo_cfg.get(repo, {}).get("review") or {}).get("passes") or 0
    job.data.update({
        "revert_of": p["number"], "worktree": wt, "paths": p["files"], "attempt": 1,
        "approved": ["push", "merge"],
        "review": {"attempt": 1, "pass": 0, "clean": need, "bad": 0},
        "spec": {"summary": f"`{_base(ctx, repo)}` の検査を壊した #{p['number']} を戻します (`git revert "
                            f"{p['merge_sha'][:8]}`)。直した版は元の作者が出し直してください。",
                 "acceptance": [f"`{_base(ctx, repo)}` に merge した後の検査が通ること"],
                 "touches_paths": p["files"]},
    })
    save(conn, job)
    return True
