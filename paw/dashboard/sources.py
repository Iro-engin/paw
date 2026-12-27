"""Facts for the dashboard: paw's job rows, the GitHub issues they belong to, and health."""

import json
import re
import time
from pathlib import Path

from paw.adapters.runner import CommandFailed
from paw.store import repo as store

_FIELDS = "number,title,state,stateReason,body,url"
_PARENT = re.compile(r"親\s*[:：]\s*#(\d+)")


def jobs(conn) -> list[dict]:
    rows = [dict(r) for r in conn.execute(
        "SELECT job_id, state, thread_key, checkpoint, version, updated_at FROM jobs ORDER BY created_at")]
    workers = {}
    for row in conn.execute(
        "SELECT substr(t.task_key, 1, instr(t.task_key, ':') - 1) AS job_id, t.profile, t.state,"
        " p.phase, p.event_count, p.updated_at, p.agent_states FROM current_worker_tasks t "
        "LEFT JOIN worker_progress p ON p.task_id = t.id "
        "WHERE t.state = 'queued' OR (t.state = 'running' AND t.deadline >= ?) ORDER BY t.task_order",
        (time.time(),),
    ):
        worker = dict(row)
        worker["agent_states"] = json.loads(worker["agent_states"] or "[]")
        workers.setdefault(row["job_id"], []).append(worker)
    for r in rows:
        r["workers"] = workers.get(r["job_id"], [])
        r["history"] = store.history(conn, r["job_id"])[-1:]
        ev = conn.execute("SELECT payload FROM events WHERE job_id = ? ORDER BY received_at "
                          "LIMIT 1", (r["job_id"],)).fetchone()
        r["event"] = json.loads(ev["payload"]) if ev else {}
    return rows


def _issue(run, repo, num) -> dict | None:
    try:
        d = json.loads(run(["gh", "issue", "view", str(num), "-R", repo, "--json", _FIELDS]))
    except (CommandFailed, ValueError):
        return None
    return {**d, "repo": repo}


_SUB_FIELDS = "number title state stateReason body url"


def _relations(run, repo, nums) -> dict[int, dict]:
    """GitHub's parent and sub-issues for each issue, a few dozen per GraphQL call."""
    owner, name = repo.split("/", 1)
    out = {}
    nums = sorted(nums)
    for i in range(0, len(nums), 40):
        parts = " ".join(f"i{n}: issue(number: {n}) {{ number parent {{ number }} "
                         f"subIssues(first: 100) {{ nodes {{ {_SUB_FIELDS} }} }} }}"
                         for n in nums[i:i + 40])
        q = f'query={{ repository(owner: "{owner}", name: "{name}") {{ {parts} }} }}'
        try:
            data = json.loads(run(["gh", "api", "graphql", "-f", q]))
        except (CommandFailed, ValueError):
            continue
        for node in ((data.get("data") or {}).get("repository") or {}).values():
            if node:
                out[node["number"]] = node
    return out


def _add_github_relations(run, found: dict) -> None:
    """Sub-issues are the source of truth for parent and child: the parent's progress is GitHub's
    count of closed sub-issues, so the dashboard reads the same links. Parents found this way are
    fetched too, with their sub-issues."""
    seen: set[tuple] = set()
    while todo := {k for k in found if k not in seen}:
        seen |= todo
        by_repo: dict[str, set[int]] = {}
        for repo, n in todo:
            by_repo.setdefault(repo, set()).add(n)
        for repo, nums in by_repo.items():
            for n, node in _relations(run, repo, nums).items():
                if node.get("parent"):
                    found[(repo, n)]["parent"] = node["parent"]["number"]
                    p = node["parent"]["number"]
                    if (repo, p) not in found and (d := _issue(run, repo, p)):
                        found[(repo, p)] = d
                for kid in node["subIssues"]["nodes"]:
                    found.setdefault((repo, kid["number"]), {**kid, "repo": repo})
                    found[(repo, kid["number"])]["parent"] = n


def issues(run, job_rows, repos, me, declared=None) -> list[dict]:
    """Issues behind the jobs, their parents, and every child that names one of those parents."""
    wanted: dict[str, set[int]] = {}
    for r in job_rows:
        m = re.match(r"^gh:([^#]+)#(\d+)$", r["thread_key"])
        if m and m[1] in repos:
            wanted.setdefault(m[1], set()).add(int(m[2]))
    found: dict[tuple, dict] = {}
    for repo, nums in wanted.items():
        listed = json.loads(run(["gh", "issue", "list", "-R", repo, "--assignee", me, "--state",
                                 "all", "--limit", "500", "--json", _FIELDS]))
        for d in listed:
            if d["number"] in nums:
                found[(repo, d["number"])] = {**d, "repo": repo}
        for n in nums - {d["number"] for d in listed}:
            if (d := _issue(run, repo, n)):
                found[(repo, n)] = d
    for (repo, parent), kids in (declared or {}).items():
        for n in (parent, *kids):
            if (repo, n) not in found and (d := _issue(run, repo, n)):
                found[(repo, n)] = d
    _add_github_relations(run, found)
    parents = {(repo, int(m[1])) for (repo, _), d in found.items()
               if "parent" not in d and (m := _PARENT.search(d.get("body") or ""))}
    for repo, p in parents:
        if (repo, p) not in found and (d := _issue(run, repo, p)):
            found[(repo, p)] = d
        kids = json.loads(run(["gh", "issue", "list", "-R", repo, "--state", "all", "--limit",
                               "100", "--search", f'"親: #{p}" in:body', "--json", _FIELDS]))
        for d in kids:
            found.setdefault((repo, d["number"]), {**d, "repo": repo})
    return list(found.values())


def local_health(conn, last_tick: dict, stop_flag: Path, worker_paused: str | None) -> dict:
    running = conn.execute("SELECT COUNT(*) FROM current_worker_tasks WHERE state = 'running' AND deadline >= ?",
                           (time.time(),)).fetchone()[0]
    try:
        stopped = stop_flag.read_text()
    except FileNotFoundError:
        stopped = None
    return {"cron_last": last_tick.get("at"), "cron_status": last_tick.get("status"),
            "stopped": stopped, "workers_running": running, "worker_paused": worker_paused}
