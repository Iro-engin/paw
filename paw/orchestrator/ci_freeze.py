"""Prioritize base recovery and pause jobs affected by the failed workflow."""

import json

from paw.orchestrator.build import _base
from paw.store import repo as store


def _key(repo: str) -> str:
    return f"ci_broken:{repo}"


def _records(conn, repo: str) -> dict[str, dict]:
    """workflow file name -> {"issue": n, "paths": [...] or None} (older records hold the issue)."""
    raw = json.loads(store.get_cursor(conn, _key(repo)) or "{}")
    return {wf: (v if isinstance(v, dict) else {"issue": v, "paths": None}) for wf, v in raw.items()}


def broken(conn, repo: str) -> dict[str, int]:
    """workflow file name -> the fix issue being worked for it."""
    return {wf: r["issue"] for wf, r in _records(conn, repo).items()}


def fix_under_way(conn, repo: str, issue: int | None) -> bool:
    """Check whether the current recovery issue has an active job."""
    if issue is None:
        return False
    return conn.execute("SELECT 1 FROM jobs WHERE thread_key = ? AND state NOT IN (?, ?) LIMIT 1",
                        (f"gh:{repo}#{issue}", "COMPLETED", "CANCELLED")).fetchone() is not None


def mark(conn, repo: str, workflow: str, issue: int, paths: list[str] | None = None,
         replace: bool = False) -> None:
    """`replace`: the recorded fix merged and left the workflow red, so `issue` takes over."""
    now = _records(conn, repo)
    # Keep an existing active recovery issue instead of replacing it with each failure.
    if not replace and workflow in now and fix_under_way(conn, repo, now[workflow]["issue"]):
        issue = now[workflow]["issue"]
    rec = {"issue": issue, "paths": paths or (now.get(workflow) or {}).get("paths")}
    if now.get(workflow) != rec:
        store.set_cursor(conn, _key(repo), json.dumps({**now, workflow: rec}))


def push_paths(workflows: dict[str, dict], workflow_file: str) -> list[str] | None:
    """The `on.push.paths` of the workflow file (YAML reads `on:` as True); None for any push."""
    for wf in workflows.values():
        if str(wf.get("_path", "")).rsplit("/", 1)[-1] != workflow_file:
            continue
        on = wf.get(True, wf.get("on"))
        push = on.get("push") if isinstance(on, dict) else None
        paths = push.get("paths") if isinstance(push, dict) else None
        return [str(x) for x in paths] if paths else None
    return None


def base_paths(conn, ctx, repo: str, workflow_file: str) -> list[str] | None:
    """The push paths of the base's copy of the workflow, read through any live job worktree."""
    from pathlib import Path
    for (cp,) in conn.execute("SELECT checkpoint FROM jobs WHERE thread_key LIKE ? AND "
                              "state NOT IN ('COMPLETED', 'CANCELLED')", (f"gh:{repo}#%",)):
        wt = json.loads(cp or "{}").get("worktree")
        if wt and Path(wt).is_dir():
            return push_paths(ctx.workspace.workflows(wt, f"origin/{_base(ctx, repo)}") or {},
                              workflow_file)
    return None


def refresh(conn, ctx) -> None:
    """Lift each broken workflow whose newest finished run on the base passed; give a freeze
    recorded without paths its workflow's push paths."""
    for repo in ctx.repo_cfg:
        now = broken(conn, repo)
        if not now:
            continue
        for wf, r in _records(conn, repo).items():
            if r["paths"] is None and (paths := base_paths(conn, ctx, repo, wf)):
                mark(conn, repo, wf, r["issue"], paths=paths)
        still = {}
        for wf, issue in now.items():
            done = [r for r in ctx.github.workflow_runs(repo, wf, _base(ctx, repo))
                    if r["conclusion"] in ("success", "failure")]
            if not done or done[0]["conclusion"] != "success":
                still[wf] = issue
        if still != now:
            recs = _records(conn, repo)
            store.set_cursor(conn, _key(repo), json.dumps({wf: recs[wf] for wf in still}))


def holds(conn, repo: str, number: int | None, data: dict | None = None) -> str | None:
    """Why this work waits, or None when it may go ahead (no breakage, the fix, a revert, or a
    change that misses every path the broken workflows run on)."""
    from paw.adapters.ci_checks import matches
    recs = _records(conn, repo)
    data = data or {}
    if not recs or number in {r["issue"] for r in recs.values()} or data.get("revert_of") \
            or data.get("fixes_base"):
        return None
    mine = data.get("paths") or (data.get("spec") or {}).get("touches_paths") or []
    hit = {wf: r for wf, r in recs.items()
           if not (r["paths"] and mine and not any(matches(p, r["paths"]) for p in mine))}
    if not hit:
        return None
    return "ベースブランチの CI 復旧待ち: " + ", ".join(f"{wf} (#{r['issue']})" for wf, r in hit.items())
