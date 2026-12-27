"""TRIAGED for a Teams mention: paw-triage sorts it.

dev_task -> a proposed issue the owner approves before paw files it (assigned to the owner,
so paw can work it); human -> waits for the owner with a summary; info -> closed.
Nothing is ever posted to Teams.
"""

import hashlib
import json

from paw.effects import outbox
from paw.jobs.state import State
from paw.orchestrator import prompts
from paw.orchestrator.job import JobView, ask_owner, asked, fresh, move, save
from paw.policy.engine import Decision, Verdict
from paw.store import repo

KINDS = ("dev_task", "human", "info")

_ALERT_PREFIX = "mail:alert:"


def _alert_marker(thread_key: str) -> str | None:
    """Stable marker per alert thread, so repeat firings dedup to the same open issue."""
    return f"<!-- paw:alert {thread_key} -->" if thread_key.startswith(_ALERT_PREFIX) else None


def _mention(conn, job: JobView) -> tuple[str, str]:
    rows = conn.execute("SELECT payload FROM events WHERE job_id = ? ORDER BY rowid",
                        (job.id,)).fetchall()
    messages = [json.loads(row["payload"]) for row in rows]
    if len(messages) == 1:
        return messages[0].get("actor", ""), messages[0].get("body", "")
    return "複数の通知", json.dumps([
        {k: p.get(k, "") for k in ("event_id", "actor", "body", "occurred_at", "url")}
        for p in messages], ensure_ascii=False)


def _seal_messages(conn, job: JobView) -> str:
    if "triage_events" not in job.data:
        with repo.tx(conn):
            job.data["triage_events"] = [r[0] for r in conn.execute(
                "SELECT event_id FROM events WHERE job_id = ? ORDER BY rowid", (job.id,))]
            # An old task/proposal may have read just the first message. Re-evaluate
            # the entire batch; a previous approval is not permission for new input.
            job.data["approved"] = [a for a in job.data.get("approved", [])
                                     if a not in {"ack", "file_issue"}]
            job.data.pop("proposal", None)
            job.data.pop("gate", None)
            save(conn, job)
    raw = json.dumps(job.data["triage_events"]).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def parse(output: str, repos) -> dict | None:
    blocks = prompts._JSON_BLOCK.findall(output or "")
    try:
        d = json.loads(blocks[-1]) if blocks else None
    except json.JSONDecodeError:
        return None
    if not (isinstance(d, dict) and d.get("kind") in KINDS and isinstance(d.get("summary"), str)):
        return None
    if d["kind"] == "dev_task" and not (
            d.get("repo") in repos and all(isinstance(d.get(k), str) and d[k].strip()
                                           for k in ("title", "body"))):
        return None
    return d


def _body(sender: str, text: str, repos) -> str:
    return "\n\n".join([
        "Sort this message to the owner (a Teams mention or an email, possibly a monitoring "
        "alert). Do not reply to anyone. An alert that needs investigation or a fix is a "
        "dev_task: make the issue body say what fired, when, and what to check first.",
        prompts._GUARD,
        f"From {sender}:\n" + prompts._fence(text),
        "kind: dev_task = a concrete software change in one of these repositories: "
        + ", ".join(sorted(repos)) + " (then give repo, an issue title and a self-contained "
        "issue body in Japanese with acceptance criteria); human = needs the owner personally "
        "(a decision, an answer, an admin or account task); info = nothing to do.",
        "Finish with a fenced JSON code block containing this object: "
        '{"kind": "dev_task|human|info", "summary": "one line in Japanese", '
        '"repo": "...", "title": "...", "body": "..."}',
    ])


def teams_mention(conn, ctx, job: JobView) -> None:
    batch = _seal_messages(conn, job)
    approved = job.data.get("approved", [])
    if "ack" in approved:
        move(conn, job, State.COMPLETED, "owner handled it")
        return
    if "file_issue" in approved:
        p = job.data["proposal"]
        marker = _alert_marker(job.row["thread_key"]) or f"<!-- paw:teams {job.id[:8]} -->"
        ref = outbox.execute(conn, job.id, job.id, "create_issue", p["repo"], json.dumps(
            {"title": p["title"], "body": p["body"], "assignee": ctx.me,
             "marker": marker}, ensure_ascii=False),
            ctx.remotes["create_issue"], Verdict(Decision.AUTO, ["approved by owner"]))
        src = "mail" if job.row["thread_key"].startswith("mail:") else "a Teams mention"
        move(conn, job, State.COMPLETED, f"filed {ref} from {src}")
        return
    sender, text = _mention(conn, job)
    key = f"{job.id}:triage:e{batch}{fresh(job)}{asked(job, 'triage')}"
    prompt = prompts.with_owner_answers(_body(sender, text, ctx.repo_cfg), job.data.get("answers"))
    task = ctx.agents.ensure_task(key, "paw-triage", f"triage: {sender}"[:80], prompt)
    res = ctx.agents.result(task)
    if res.status == "pending":
        return
    if res.status == "asked":
        ask_owner(conn, job, res.output, role="triage")
        return
    d = parse(res.output, ctx.repo_cfg) if res.status == "done" else None
    if d is None:
        move(conn, job, State.BLOCKED, f"triage task {res.status} without a usable answer")
        return
    job.data["summary"] = d["summary"]
    if d["kind"] == "info":
        move(conn, job, State.COMPLETED, f"info only: {d['summary']}")
    elif d["kind"] == "human":
        job.data["gate"] = "ack"
        move(conn, job, State.HUMAN_REQUIRED, f"Teams {sender}: {d['summary']}")
    else:
        marker = _alert_marker(job.row["thread_key"])
        if marker:
            existing = getattr(ctx.github, "find_open_issue", lambda *_: None)(d["repo"], marker)
            if existing:
                move(conn, job, State.COMPLETED,
                     f"同じ alert の open issue #{existing} で追跡中のため新規起票しない")
                return
            d["body"] = f"{d['body']}\n\n{marker}"
        job.data["proposal"] = {k: d[k] for k in ("repo", "title", "body")}
        job.data["gate"] = "file_issue"
        move(conn, job, State.HUMAN_REQUIRED, f"issue にしますか ({d['repo']}): {d['title']}")
