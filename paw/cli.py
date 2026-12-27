"""paw scheduler, job controls, and dashboard."""

import argparse
import json
import logging
import os
import sys
import time
from contextlib import closing
from pathlib import Path

from paw import config as cfgmod
from paw import control, locks
from paw.adapters.dev_db import PsqlDevDb, keyvault_url
from paw.adapters.dev_env import AgentBrowserDev
from paw.adapters.gh import (ApproveRemote, CloseIssueRemote, ClosePrRemote, CommentIssueRemote,
                             CreateIssueRemote, GhGitHub, MergeRemote,
                             PrRemote, PushRemote, ReadyRemote, RerunRemote, ReviewRemote,
                             UpdateBranchRemote,
                             search_prs)
from paw.adapters.git_ws import GitWorkspace
from paw.adapters.host import free_memory_pct
from paw.adapters.process import pid_alive
from paw.adapters.runner import run
from paw.adapters.task_queue import QUEUE_REQUIRED, TaskQueue, interrupt, repository_workspace
from paw.effects import outbox
from paw.execution.scheduler import DEFAULT_EXECUTION, Scheduler, usage
from paw.jobs.state import TERMINAL
from paw.orchestrator import gate_triage
from paw.orchestrator.ports import Ctx
from paw.orchestrator.tick import lane_watch, tick
from paw.policy.engine import Policy
from paw.sources import github_poll, page_refresh
from paw.sources.refill import Refill
from paw.sources.scan import scan_all
from paw.sources.outlook_web import AgentBrowserOutlook, OutlookMail
from paw.sources.teams_web import AgentBrowserTeams, TeamsMentions
from paw.store import db, repo

log = logging.getLogger("paw")


def _ctx(cfg, *, issue_only=False) -> Ctx:
    execution = cfg.raw.get("execution", DEFAULT_EXECUTION if issue_only else None)
    remotes = {"commit_branch": PushRemote(run), "create_pr": PrRemote(run), "ready_pr": ReadyRemote(run),
               "merge_pr": MergeRemote(run), "review_pr": ReviewRemote(run),
               "approve_pr": ApproveRemote(run), "create_issue": CreateIssueRemote(
                   run, {r: settings.get("intake_label") for r, settings in cfg.repos.items()}),
               "update_branch": UpdateBranchRemote(run), "close_issue": CloseIssueRemote(run),
               "comment_issue": CommentIssueRemote(run), "close_pr": ClosePrRemote(run),
               "rerun_run": RerunRemote(run)}
    ws = GitWorkspace(cfg.home, run, clone_url=lambda r: f"https://github.com/{r}.git",
                      tests={r: c["test"] for r, c in cfg.repos.items()},
                      checks={r: c["local_checks"] for r, c in cfg.repos.items()
                              if c.get("local_checks")},
                      local_ci={r: c["local_ci"] for r, c in cfg.repos.items() if c.get("local_ci")},
                      migrations={r: c["migration_dirs"] for r, c in cfg.repos.items()
                                  if c.get("migration_dirs")},
                      execution=Scheduler(cfg.home, execution) if execution is not None else None,
                      execution_repos=cfg.repos)
    dev = {r: AgentBrowserDev(run, api_base=d["api"], web_base=d["web"], session=d["session"],
                              clone_dir=ws.clone_dir(r), base=c["base"], smoke_script=d.get("smoke"),
                              evidence_dir=str(cfg.home / "evidence"),
                              free_memory_pct=free_memory_pct,
                              memory_floor_pct=c.get("min_free_memory_pct"),
                              state_dir=str(cfg.home / "browser-state"),
                              token_check_path=d.get("token_check_path"), probe_path=d.get("probe_path", "/"),
                              login_path=d.get("login_path", "/login"), login_text=d.get("login_text"),
                              sign_in_button_text=d.get("sign_in_button_text"),
                              health_path=d.get("health_path", "/health"),
                              revision_field=d.get("revision_field", "revision"))
           for r, c in cfg.repos.items() if not issue_only and (d := c.get("dev_verify"))}
    for r, env in dev.items():
        # Write cases need a way back: the dev database, read from Key Vault, never stored.
        if kv := cfg.repos[r]["dev_verify"].get("db"):
            env.db = PsqlDevDb(keyvault_url(run, kv["vault"], kv["secret"]))
    return Ctx(policy=Policy.from_dict(cfg.policy_dict()),
               agents=TaskQueue(cfg),
               workspace=ws, github=GhGitHub(run), remotes=remotes, me=cfg.me,
               repo_cfg=cfg.repos, dev=dev, free_memory_pct=free_memory_pct,
               extra_worktree_roots=cfg.extra_worktree_roots)


TICK_LEASE_S = 660   # just over the cron script's 600 s limit
LAST_TICK = "scheduler:last_tick"


def _holder_alive(conn) -> bool:
    """A tick killed by the time limit leaves its lock behind; its process is gone."""
    row = conn.execute("SELECT holder FROM locks WHERE name = 'tick'").fetchone()
    try:
        return pid_alive(int(row["holder"].rsplit("-", 1)[1]))
    except (TypeError, ValueError):
        return False


def cmd_tick(cfg, conn, args, *, issue_only=False) -> dict:
    if control.stopped(cfg.stop_flag):
        return {"stopped": cfg.stop_flag.read_text()}
    if not cfg.task_queue:
        return {"blocked": QUEUE_REQUIRED}
    holder = f"tick-{os.getpid()}"
    if not locks.acquire(conn, "tick", holder, TICK_LEASE_S):
        if _holder_alive(conn):
            return {"skipped": "another tick is running"}
        conn.execute("DELETE FROM locks WHERE name = 'tick'")
        locks.acquire(conn, "tick", holder, TICK_LEASE_S)
    try:
        started = db.now()
        repo.set_cursor(conn, LAST_TICK, json.dumps({"at": started, "status": "running"}))
        try:
            result = _tick(cfg, conn, issue_only=issue_only)
        except Exception:
            repo.set_cursor(conn, LAST_TICK, json.dumps({"at": started, "status": "failed"}))
            raise
        repo.set_cursor(conn, LAST_TICK, json.dumps({"at": started, "status": "completed"}))
        return result
    finally:
        locks.release(conn, "tick", holder)


def _tick(cfg, conn, *, issue_only=False) -> dict:
    ctx = _ctx(cfg, issue_only=True) if issue_only else _ctx(cfg)
    rec = outbox.reconcile(conn, ctx.remotes)
    allow = set(cfg.repos)
    open_repos = {r for r, c in cfg.repos.items() if c.get("intake") == "open"}
    sources = {} if issue_only else _other_sources(cfg, conn, ctx, allow - open_repos)
    sources["assigned"] = github_poll.AssignedIssues(
        conn, github_poll.gh_api, sorted(allow - open_repos), cfg.me,
        labels={r: c["intake_label"] for r, c in cfg.repos.items() if c.get("intake_label")})
    for full in sorted(open_repos):
        sources[f"open:{full}"] = github_poll.OpenIssues(
            conn, github_poll.gh_api, full, cfg.repos[full].get("intake_label"))
    scanned = scan_all(conn, sources)
    jobs = tick(conn, ctx)
    return {"reconciled": rec, "scan": scanned, "jobs": jobs, "tasks": TaskQueue(cfg).counts(conn)}


def _other_sources(cfg, conn, ctx, allow):
    top = page_refresh.top_once(run)
    return {
        "refill": Refill(github_poll.gh_api, {r: cfg.repos[r] for r in allow}, me=cfg.me,
                         queued=lambda r: _queued(conn, r), has_job=lambda r, n: _has_job(conn, r, n),
                         assign=_assign_to(cfg.me)),
        "notifications": github_poll.Source(conn, github_poll.gh_api, allow_repos={
            r for r in allow if cfg.repos[r].get("intake") != "assigned"}),
        **({"teams": TeamsMentions(conn, AgentBrowserTeams(
            run, cfg.raw["teams"]["session"], page_refresh.from_config(conn, cfg.raw["teams"], top)))}
           if cfg.raw.get("teams", {}).get("session") else {}),
        **({"outlook": OutlookMail(conn, AgentBrowserOutlook(
            run, cfg.raw["outlook"]["session"],
            page_refresh.from_config(conn, cfg.raw["outlook"], top)))}
           if cfg.raw.get("outlook", {}).get("session") else {}),
        "review_requests": github_poll.ReviewRequests(
            search_prs(run), lambda r, n: ctx.github.pr_meta(r, n), allow_repos=set(cfg.repos),
            asked=lambda r, n: ctx.github.review_asked_by_mention(r, n, cfg.me)),
    }


def _park(cfg, conn, job_id: str) -> bool:
    """An approved job waits for a slot unless it is on an urgent list or repairs the base branch."""
    from paw.orchestrator import base_watch
    key = repo.get_job(conn, job_id)["thread_key"]
    full, _, num = key.removeprefix("gh:").partition("#")
    if not num.isdigit():
        return True
    urgent = (cfg.repos.get(full) or {}).get("urgent") or []
    return not (int(num) in urgent or int(num) in base_watch.urgent(conn, full))


def _queued(conn, full: str) -> int:
    """Jobs of a repo waiting to start (順番待ち)."""
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE thread_key LIKE ? AND state = 'DISCOVERED'",
                        (f"gh:{full}#%",)).fetchone()[0]


def _has_job(conn, full: str, num: int) -> bool:
    return conn.execute("SELECT 1 FROM jobs WHERE thread_key = ? LIMIT 1",
                        (f"gh:{full}#{num}",)).fetchone() is not None


def _assign_to(me: str):
    def assign(full: str, num: int) -> None:
        run(["gh", "api", "-X", "POST", f"/repos/{full}/issues/{num}/assignees",
             "-f", f"assignees[]={me}"])
    return assign


def cmd_status(cfg, conn, args) -> list[dict]:
    rows = conn.execute("SELECT job_id, state, thread_key, checkpoint FROM jobs "
                        "ORDER BY updated_at DESC").fetchall()
    out = []
    for r in rows:
        if r["state"] in TERMINAL and not args.all:
            continue
        cp = json.loads(r["checkpoint"] or "{}")
        last = repo.history(conn, r["job_id"])[-1]
        out.append({"job": r["job_id"][:8], "state": r["state"], "thread": r["thread_key"],
                    "why": cp.get("wip_hold") or cp.get("execution_wait") or last["reason"], "questions": cp.get("questions"),
                    "pr": cp.get("pr"), "triage": cp.get("triage"), "hold": cp.get("wip_hold")})
    return out


def cmd_queue(cfg, conn, args) -> list[dict]:
    """Read-only scheduling preview: no browser, remote request or agent startup."""
    from paw.orchestrator import schedule
    from paw.orchestrator.tick import RESUME_KEY
    return schedule.next_order(schedule.ranked(conn, cfg.repos), repo.get_cursor(conn, RESUME_KEY))


def cmd_flow(cfg, conn, args) -> dict:
    """What is moving, what waits and on what, merges in the last 24 h (read only)."""
    from paw.flow import summary
    return summary(conn)


def cmd_show(cfg, conn, args) -> dict:
    job = repo.get_job(conn, _full_id(conn, args.job))
    cp = json.loads(job["checkpoint"] or "{}")
    spec = cp.get("spec") or {}
    return {"job": job["job_id"][:8], "state": job["state"], "thread": job["thread_key"],
            "why": repo.history(conn, job["job_id"])[-1]["reason"],
            "questions": cp.get("questions"), "gate": cp.get("gate"),
            "summary": spec.get("summary"), "acceptance": spec.get("acceptance"),
            "touches": spec.get("touches_paths"), "pr": cp.get("pr"),
            "dev_report": cp.get("dev_report"), "triage": cp.get("triage")}


def cmd_triage(cfg, conn, args) -> list[dict] | dict:
    """Only the triage step of the tick; --dry-run decides without acting or starting workers."""
    if not args.dry_run and control.stopped(cfg.stop_flag):
        return {"stopped": cfg.stop_flag.read_text()}
    if not args.dry_run and not cfg.task_queue:
        return {"blocked": QUEUE_REQUIRED}
    return gate_triage.run(conn, _ctx(cfg), dry_run=args.dry_run)


ISSUES_EVERY_S = 120


def cmd_dashboard(cfg, args) -> None:
    import sqlite3
    from datetime import datetime

    from paw.health.report import Observer
    from paw.dashboard import decisions, sources
    from paw.dashboard.model import build_model
    from paw.dashboard.server import Cached, make_server

    hide_evidence = args.viewer or args.no_evidence
    observer = Observer(cfg.db_path)
    slow = {"issues": [], "rows": None}
    declared = {(r, int(p)): [int(k) for k in kids] for r, c in cfg.repos.items()
                for p, kids in (c.get("parents") or {}).items()}

    def issues_loop():
        while True:
            if slow["rows"] is not None:
                try:
                    slow["issues"] = sources.issues(run, slow["rows"], set(cfg.repos), cfg.me,
                                                    declared)
                except Exception:
                    log.exception("dashboard issue fetch failed; keeping the previous issues")
                time.sleep(ISSUES_EVERY_S)
            else:
                time.sleep(1)

    def build(now):
        conn = db.connect(cfg.db_path)
        try:
            rows = sources.jobs(conn)
            last = json.loads(repo.get_cursor(conn, LAST_TICK) or "{}")
            health = sources.local_health(conn, last, cfg.stop_flag,
                                          None if cfg.task_queue else QUEUE_REQUIRED)
        finally:
            conn.close()
        if hide_evidence:
            # A stop file can contain arbitrary operator text.
            for key in ("stopped", "worker_paused"):
                if health.get(key):
                    health[key] = "停止"
        slow["rows"] = rows
        try:
            report = observer.read(datetime.fromisoformat(now))
        except (sqlite3.Error, ValueError, OSError):
            report = {}
        return build_model(rows, slow["issues"], health, now, declared, report=report)

    def decide(job_id, version, action, answer):
        with closing(db.connect(cfg.db_path)) as conn:
            decisions.apply(conn, job_id, version, action, answer,
                            park=lambda conn, job_id: _park(cfg, conn, job_id))

    import threading
    page = Cached(build)
    try:
        srv = make_server(page, args.port, evidence_dir=None if hide_evidence else cfg.home / "evidence",
                          decision_token=os.environ.get("PAW_DASHBOARD_TOKEN") if args.decisions else None,
                          decide=decide if args.decisions else None)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    threading.Thread(target=issues_loop, daemon=True).start()
    page.start()
    log.info("dashboard on 127.0.0.1:%s", args.port)
    srv.serve_forever()


def _full_id(conn, prefix: str) -> str:
    ids = [r[0] for r in conn.execute("SELECT job_id FROM jobs WHERE job_id LIKE ?", (prefix + "%",))]
    if len(ids) != 1:
        raise SystemExit(f"job prefix {prefix!r} matches {len(ids)} jobs")
    return ids[0]


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="paw")
    p.add_argument("--home", type=Path, dest="default_home",
                   help="paw config and database directory")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    sub.add_parser("lane-watch", help="step only each merge lane's head (run every minute)")
    tr = sub.add_parser("triage", help="approve low-risk held jobs; escalate the rest")
    tr.add_argument("--dry-run", action="store_true")
    health = sub.add_parser("health", help="observe local health without scheduling work")
    health.add_argument("--heartbeat-limit", type=int, default=60, metavar="SECONDS")
    health.add_argument("--stall-limit", type=int, default=120, metavar="SECONDS")
    health.add_argument("--interval", type=int, metavar="SECONDS", help="repeat observations")
    st = sub.add_parser("status")
    sub.add_parser("queue", help="show next processing order and priority reasons (read only)")
    sub.add_parser("tasks", help="show queued tasks and the workspace that can claim them")
    sub.add_parser("execution-budget", help="show isolated execution reservations for the current UTC month")
    factory = sub.add_parser("factory", help="prepare a local project for an official client's scheduled task")
    factory.add_argument("repository", help="owner/repository as configured in paw")
    factory.add_argument("--client", required=True, choices=("codex", "claude"))
    factory.add_argument("--home", type=Path, help="paw config and database directory")
    mcp = sub.add_parser("mcp", help="serve the task queue over local stdio MCP")
    mcp.add_argument("--home", type=Path, help="paw config and database directory")
    scope = mcp.add_mutually_exclusive_group()
    scope.add_argument("--workspace", type=Path, help="limit claims to this local workspace")
    scope.add_argument("--intake", action="store_true", help="allow only tasks without a workspace")
    scope.add_argument("--repo", help="claim tasks from managed worktrees of this configured repository")
    sub.add_parser("flow", help="moving / waiting by reason / merged in 24 h (read only)")
    st.add_argument("--all", action="store_true")
    sh = sub.add_parser("show")
    sh.add_argument("job")
    ap = sub.add_parser("approve")
    ap.add_argument("job")
    ap.add_argument("--answers")
    gr = sub.add_parser("grant")
    gr.add_argument("job")
    gr.add_argument("gate", choices=["implement", "push", "merge"])
    wt = sub.add_parser("wait", help="approve a held job; start it after these PRs merge")
    wt.add_argument("job")
    wt.add_argument("prs", nargs="*", help="N in the job's repo, or owner/repo#N")
    nt = sub.add_parser("note")
    nt.add_argument("job")
    nt.add_argument("text")
    rt = sub.add_parser("retry")
    rt.add_argument("job", nargs="+")
    rt.add_argument("--queue", action="store_true",
                    help="resume one by one as the repo's max_active allows")
    hm = sub.add_parser("hold-merge", help="keep a job's PR from merging (everything else goes on)")
    hm.add_argument("job")
    hm.add_argument("reason")
    rm = sub.add_parser("release-merge", help="let a held PR merge again")
    rm.add_argument("job")
    uq = sub.add_parser("unqueue", help="take jobs off the retry queue (they stay held)")
    uq.add_argument("job", nargs="+")
    rj = sub.add_parser("reject")
    rj.add_argument("job")
    rj.add_argument("reason")
    rj.add_argument("--close", action="store_true",
                    help="the issue is already solved: close it with the reason")
    sp = sub.add_parser("stop")
    sp.add_argument("reason", nargs="?", default="manual stop")
    sub.add_parser("resume")
    dash = sub.add_parser("dashboard")
    dash.add_argument("--port", type=int, default=8787)
    dash.add_argument("--no-evidence", action="store_true",
                      help="disable screenshot URLs and hide operator stop text")
    mode = dash.add_mutually_exclusive_group()
    mode.add_argument("--viewer", action="store_true", help="summary only, without evidence or decisions")
    mode.add_argument("--decisions", action="store_true", help="enable the authenticated decision inbox")
    args = p.parse_args(argv)

    if args.cmd == "factory":
        from paw.adapters.factory import setup

        try:
            result = setup(cfgmod.load(args.home or args.default_home or cfgmod.HOME), args.repository, args.client)
        except ValueError as exc:
            p.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.cmd == "mcp":
        from paw.adapters.queue_mcp import serve

        cfg = cfgmod.load(args.home or args.default_home or cfgmod.HOME)
        if cfg.task_queue is None:
            raise SystemExit(QUEUE_REQUIRED)
        if args.repo is not None:
            try:
                repository_workspace(cfg, args.repo)
            except ValueError as exc:
                p.error(str(exc))
        workspace = (None if args.intake or args.repo is not None else
                     (args.workspace or os.getenv("CLAUDE_PROJECT_DIR") or Path.cwd()))
        serve(TaskQueue(cfg), workspace, sys.stdin.buffer, sys.stdout.buffer, repository=args.repo)
        return
    if args.cmd == "health":
        import sqlite3
        from datetime import UTC, datetime
        from yaml import YAMLError
        from paw.health.report import Observer

        if min(args.heartbeat_limit, args.stall_limit) <= 0 or (args.interval is not None and args.interval <= 0):
            p.error("health intervals must be positive")
        try:
            home = args.default_home.expanduser().resolve() if args.default_home else cfgmod.HOME
            observer = Observer(cfgmod.load(home).db_path, args.heartbeat_limit, args.stall_limit)
        except (OSError, YAMLError, AttributeError, TypeError, ValueError):
            p.error("health configuration unavailable")
        while True:
            try:
                snapshot = observer.read(datetime.now(UTC))
            except (sqlite3.Error, ValueError):
                p.error("health observations unavailable")
            print(json.dumps(snapshot), flush=True)
            if args.interval is None:
                return
            time.sleep(args.interval)
    cfg = cfgmod.load(args.default_home.expanduser().resolve()) if args.default_home else cfgmod.load()
    if cfg.raw.get("starter") is True and args.cmd in {"tick", "lane-watch", "triage"}:
        from paw.starter import validate
        try:
            validate(cfg)
        except ValueError as error:
            p.error(str(error))
    logging.basicConfig(filename=cfg.home / "paw.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.cmd == "dashboard":
        cmd_dashboard(cfg, args)
        return
    if args.cmd == "execution-budget":
        print(json.dumps(usage(cfg.home), ensure_ascii=False, indent=2))
        return
    conn = db.connect(cfg.db_path)
    if args.cmd == "tick":
        result = cmd_tick(cfg, conn, args)
    elif args.cmd == "lane-watch":
        if control.stopped(cfg.stop_flag):
            result = {"stopped": cfg.stop_flag.read_text()}
        elif not cfg.task_queue:
            result = {"blocked": QUEUE_REQUIRED}
        else:
            result = lane_watch(conn, _ctx(cfg))
    elif args.cmd == "triage":
        result = cmd_triage(cfg, conn, args)
    elif args.cmd == "status":
        result = cmd_status(cfg, conn, args)
    elif args.cmd == "queue":
        result = cmd_queue(cfg, conn, args)
    elif args.cmd == "tasks":
        result = TaskQueue(cfg).pending(conn)
    elif args.cmd == "flow":
        result = cmd_flow(cfg, conn, args)
    elif args.cmd == "show":
        result = cmd_show(cfg, conn, args)
    elif args.cmd == "approve":
        job_id = _full_id(conn, args.job)
        with repo.tx(conn):
            control.approve(conn, job_id, args.answers, park=_park(cfg, conn, job_id))
        result = {"approved": args.job}
    elif args.cmd == "grant":
        control.grant(conn, _full_id(conn, args.job), args.gate)
        result = {"granted": args.gate, "job": args.job}
    elif args.cmd == "wait":
        job_id = _full_id(conn, args.job)
        with repo.tx(conn):
            control.wait_for(conn, job_id, args.prs, park=_park(cfg, conn, job_id))
        result = {"waiting": args.job, "after_prs": args.prs}
    elif args.cmd == "note":
        control.note(conn, _full_id(conn, args.job), args.text)
        result = {"noted": args.job}
    elif args.cmd == "retry":
        for j in args.job:
            (control.queue_retry if args.queue else control.retry)(conn, _full_id(conn, j))
        result = {"queued" if args.queue else "retried": args.job}
    elif args.cmd == "hold-merge":
        control.hold_merge(conn, _full_id(conn, args.job), args.reason)
        result = {"merge_held": args.job, "reason": args.reason}
    elif args.cmd == "release-merge":
        control.release_merge(conn, _full_id(conn, args.job))
        result = {"merge_released": args.job}
    elif args.cmd == "unqueue":
        for j in args.job:
            control.unqueue_retry(conn, _full_id(conn, j))
        result = {"unqueued": args.job}
    elif args.cmd == "reject":
        job_id = _full_id(conn, args.job)
        with repo.tx(conn):
            control.reject(conn, job_id, args.reason, close=args.close)
            repo.cancel_worker_tasks(conn, job_id)
        result = {"rejected": args.job}
    elif args.cmd == "stop":
        with repo.tx(conn):
            control.stop(cfg.stop_flag, args.reason)
            interrupt(conn)
        result = {"stopped": args.reason}
    else:
        control.resume(cfg.stop_flag)
        result = {"resumed": True}
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
