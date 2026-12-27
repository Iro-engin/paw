"""Local, explainable scheduling. Ranking never grants permissions or reads message text."""

import json

from paw.jobs.state import HOLDS, TERMINAL, State
from paw.orchestrator import base_watch


def urgent_threads(conn, configs):
    return {f"gh:{r}#{n}" for r, c in configs.items()
            for n in [*(c.get("urgent") or []), *base_watch.urgent(conn, r)]}


def ranked(conn, configs):
    urgent = urgent_threads(conn, configs)
    preferred = {f"gh:{r}#{n}" for r, c in configs.items() for n in c.get("priority") or []}
    skip = [*TERMINAL, *HOLDS]
    marks = ",".join("?" * len(skip))
    rows = conn.execute(
        f"SELECT job_id, thread_key, state, checkpoint FROM jobs WHERE state NOT IN ({marks}) "
        "ORDER BY created_at, rowid", skip).fetchall()
    out = []
    for row in rows:
        cp = json.loads(row["checkpoint"] or "{}")
        thread, state = row["thread_key"], row["state"]
        if thread in urgent:
            rank, reason = 100, "障害復旧またはオーナー指定の緊急作業"
        elif cp.get("merged_at") or state == State.DEV_VERIFYING:
            rank, reason = 90, "マージ後の結果確認・復旧"
        elif cp.get("pr"):
            rank, reason = 80, "進行中PRの修正・レビュー・CI"
        elif thread in preferred:
            rank, reason = 75, "オーナー指定の優先Issue"
        elif thread.startswith("review:"):
            rank, reason = 70, "依頼されたPRレビュー"
        elif thread.startswith(("teams:", "mail:")):
            rank, reason = 60, "通知内容の確認・分類"
        elif state != State.DISCOVERED:
            rank, reason = 50, "着手済みIssueの継続"
        else:
            rank, reason = 10, "未着手Issue"
        out.append({"job": row["job_id"], "thread": thread, "state": state,
                    "priority": rank, "reason": reason})
    # Stable sort: oldest first within a class; IDs and notification wording confer no priority.
    return sorted(out, key=lambda r: -r["priority"])


def next_order(rows, resume):
    """A deferred non-urgent job starts the next round so lower ranks cannot starve."""
    urgent = [r for r in rows if r["priority"] == 100]
    rest = [r for r in rows if r["priority"] != 100]
    ids = [r["job"] for r in rest]
    if resume in ids:
        index = ids.index(resume)
        rest = rest[index:] + rest[:index]
    return urgent + rest
