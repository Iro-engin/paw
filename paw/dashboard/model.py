"""What the dashboard shows, built from job rows, GitHub issues and health facts. Pure: no I/O."""

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from paw.dashboard.decisions import explicit_proposal, recommendation

JST = timezone(timedelta(hours=9))
CRON_FRESH = timedelta(minutes=15)
_PARENT = re.compile(r"親\s*[:：]\s*#(\d+)")
_THREAD = re.compile(r"^(?P<kind>gh|review):(?P<repo>[^#]+)#(?P<num>\d+)$")

DECIDE = ("HUMAN_REQUIRED", "AUTH_REQUIRED", "BLOCKED", "FAILED")
FINISHED = ("COMPLETED", "CANCELLED")

STATE_JA = {
    "DISCOVERED": "順番待ち", "TRIAGED": "受付", "RESEARCHING": "仕様作成中",
    "SPEC_READY": "仕様完了", "IMPLEMENTING": "実装中", "VERIFYING": "テスト中",
    "PR_READY": "PR 準備", "REVIEW_WAIT": "PR / CI 待ち", "DEV_VERIFYING": "dev で確認中",
    "COMPLETED": "完了", "CANCELLED": "取り下げ", "HUMAN_REQUIRED": "あなたの判断待ち",
    "AUTH_REQUIRED": "dev サインイン待ち", "REVIEWING": "PR レビュー中", "BLOCKED": "停止", "FAILED": "失敗",
    "RETRY_WAIT": "保留",
}


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _teams_title(row) -> str:
    ev = row.get("event") or {}
    if row["thread_key"].startswith(("teams:", "mail:")) and ev:
        kind = "Teams" if row["thread_key"].startswith("teams:") else "メール"
        return f"{kind} {ev.get('actor', '')}: {' '.join((ev.get('body') or '').split())[:80]}"
    return row["thread_key"]


def _auto_wait(state, cp):
    """Allowlisted display labels. Never forward free-form reasons to viewers."""
    if state == "RETRY_WAIT":
        return "再試行待ち"
    if state == "REVIEW_WAIT":
        return "PR / CI 待ち"
    if state == "SPEC_READY":
        if cp.get("wip_hold") or cp.get("waiting_on") == "slot":
            return "作業枠待ち"
        if cp.get("waiting_on"):
            return "依存待ち"
    return None


def _item(row, issues) -> dict:
    thread = row["thread_key"]
    match = _THREAD.fullmatch(thread)
    repo, num, url = None, None, None
    title = _teams_title(row)
    if match:
        repo, num = match["repo"], int(match["num"])
        issue = issues.get((repo, num), {})
        is_review = match["kind"] == "review"
        title = issue.get("title") or (f"PR レビュー依頼 {repo}#{num}" if is_review else thread)
        url = issue.get("url")
        if not url and num:
            section = "pull" if is_review else "issues"
            url = f"https://github.com/{repo}/{section}/{num}"
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            url = None
    cp = json.loads(row["checkpoint"] or "{}")
    pr = cp.get("pr")
    return {
        "job": row["job_id"][:8], "job_id": row["job_id"], "version": row.get("version"),
        "repo": repo, "number": num, "workers": row.get("workers", []),
        "recommendation": recommendation(cp),
        "explicit_proposal": explicit_proposal(cp, thread, row["job_id"]),
        "spec_summary": (cp.get("spec") or {}).get("summary"),
        "title": title,
        "url": url,
        "state": row["state"], "state_ja": STATE_JA.get(row["state"], row["state"]),
        "why": (row.get("history") or [{}])[-1].get("reason"),
        "questions": cp.get("questions"), "gate": cp.get("gate"),
        "retry_queued": bool(cp.get("retry_queued")),
        "auto_wait": _auto_wait(row["state"], cp),
        "pr_url": f"https://github.com/{repo}/pull/{pr}" if pr and repo else None,
        "updated": row["updated_at"], "merged": "merged_at" in cp,
    }


def _status(health, now) -> dict:
    problems = []
    stopped = health.get("stopped")
    if stopped:
        problems.append(f"手動停止中: {stopped}")
    paused = health.get("worker_paused")
    if paused:
        problems.append(f"タスクキュー停止中: {paused}")
    last = health.get("cron_last")
    if not last or now - _t(last) > CRON_FRESH:
        problems.append("5 分ごとの見回り (cron) が 15 分以上動いていない")
    if health.get("cron_status") not in (None, "running", "completed"):
        problems.append(f"直近の見回りが失敗: {health.get('cron_status')}")
    return {"ok": not problems, "problems": problems}


def _parent_map(issues, declared) -> dict[tuple, tuple]:
    """child (repo, num) -> parent (repo, num): GitHub's sub-issue link, else a 親: #N line;
    config can still declare children GitHub links elsewhere."""
    out = {}
    for (repo, num), iss in issues.items():
        parent_id = iss.get("parent")
        if parent_id:
            out[(repo, num)] = (repo, parent_id)
        elif (m := _PARENT.search(iss.get("body") or "")):
            out[(repo, num)] = (repo, int(m[1]))
    for (repo, parent), kids in (declared or {}).items():
        for k in kids:
            out[(repo, k)] = (repo, parent)
    return out


def _label(c: dict, progress: dict) -> str:
    """Describe a still-open child without treating job completion as delivery."""
    state = c["job_state"]
    child_progress = progress.get(c["key"])
    if child_progress:
        done, total = child_progress
        if state == "COMPLETED" or done:
            return f"分割済み (子 {done}/{total} 完了)"
    if state == "COMPLETED":
        return "merge 済み・close 待ち" if c["merged"] else "paw は完了・issue は open"
    if state == "CANCELLED":
        return "取り下げ・issue は open"
    return c["state_ja"]


def _parents(items_by_issue, issues, parent_of) -> list[dict]:
    # Withdrawn work is neither done nor left to do. Only an issue closed as
    # not planned counts: a dropped job on an open issue may be split, on hold or an overview.
    def withdrawn(key) -> bool:
        k = issues.get(key, {})
        return k.get("state") == "CLOSED" and k.get("stateReason") == "NOT_PLANNED"

    groups: dict[tuple, list] = {}
    for child, parent in parent_of.items():
        if not withdrawn(child):
            groups.setdefault(parent, []).append(child)
    closed = {key for key, issue in issues.items() if issue.get("state") == "CLOSED"}
    # Done = closed, the same rule as GitHub's sub-issue progress.
    progress = {p: (sum(k in closed for k in kids), len(kids)) for p, kids in groups.items()}
    out = []
    for (repo, pnum), kids in sorted(groups.items(), key=lambda kv: kv[0][1], reverse=True):
        parent = issues.get((repo, pnum), {})
        done, total = progress[(repo, pnum)]
        if (repo, pnum) in closed or done == total:
            continue                                  # fully finished: off the list
        children = []
        for child_repo, number in sorted(kids, key=lambda k: k[1]):
            key = (child_repo, number)
            if key in closed:
                continue
            k = issues.get(key, {"title": f"#{number}", "state": "OPEN"})
            it = items_by_issue.get(key)
            c = {"key": key, "number": number, "title": k["title"], "url": k.get("url"),
                 "issue_state": k["state"], "job_state": it["state"] if it else None,
                 "merged": bool(it and it["merged"]),
                 "state_ja": it["state_ja"] if it else "paw 未担当"}
            c["label"] = _label(c, progress)
            children.append(c)
        out.append({"repo": repo, "number": pnum, "title": parent.get("title", f"#{pnum}"),
                    "url": parent.get("url"), "state": parent.get("state"),
                    "done": done, "total": total, "hidden_done": done,
                    "children": children})
    return out


def _working_groups(working, parents, parent_of) -> list[dict]:
    by_parent = {(p["repo"], p["number"]): p for p in parents}
    groups: dict = {}
    for it in working:
        groups.setdefault(parent_of.get((it["repo"], it["number"])), []).append(it)
    out = []
    for key in sorted((k for k in groups if k), key=lambda k: k[1], reverse=True):
        p = by_parent.get(key, {})
        out.append({"number": key[1], "title": p.get("title", f"#{key[1]}"), "url": p.get("url"),
                    "done": p.get("done", 0), "total": p.get("total", 0), "items": groups[key]})
    ungrouped = groups.get(None)
    if ungrouped:
        out.append({"number": None, "title": "親 issue なし", "url": None, "done": 0, "total": 0,
                    "items": ungrouped})
    return out


def _waiting_reason(row, by_id) -> Optional[str]:
    """Explain recorded waits without guessing at worker activity."""
    cp = json.loads(row["checkpoint"] or "{}")
    state = row["state"]
    hold = cp.get("wip_hold")
    if hold:
        return f"待ち: {hold}"
    stale = cp.get("stale_wait")
    if stale and state in ("SPEC_READY", "REVIEW_WAIT"):
        return f"長時間待ち: {stale}"
    waiting = cp.get("waiting_on")
    if state == "SPEC_READY" and waiting:
        if waiting == "slot":
            return "待ち: 作業枠の空き待ち (空きが出たら新しい issue より先に実装に入る)"
        if str(waiting).startswith("#"):
            return f"待ち: PR {waiting} の merge 後に実装に入る (判断済み)"
        other = by_id.get(waiting)
        m = _THREAD.match(other["thread_key"]) if other else None
        who = f"#{m['num']}" if m else waiting[:8]
        return f"待ち: {who} が同じファイルを変更中。その PR が merge されると実装に入る"
    retry_at = cp.get("retry_at")
    if state == "RETRY_WAIT" and retry_at:
        at = datetime.fromtimestamp(retry_at, JST).strftime("%H:%M")
        return f"保留中: {at} ごろ再開 (空きがあれば)"
    reason = cp.get("merge_wait")
    if reason:
        return f"merge 待ち: {reason}"
    return None


_DIAGNOSIS = {"stopped": ("停止", "bad"), "stalled": ("停滞", "warn"),
              "unknown": ("観測不足", "unknown"), "healthy": ("正常", "ok"),
              "waiting": ("待機", "")}
_REASONS = {"question": "回答待ち", "approval": "承認待ち", "retry": "再試行待ち",
            "capacity": "空き枠待ち", "dependency": "依存待ち", "auth": "認証待ち",
            "running": "実行中", "queued": "順番待ち", "idle": "アイドル"}


def _clock(value):
    if isinstance(value, str):
        try:
            stamp = _t(value)
            if stamp.tzinfo is not None:
                return stamp.astimezone(JST).strftime("%m/%d %H:%M:%S")
        except (ValueError, OverflowError):
            pass
    return None


def _diagnostic(row):
    # Reports may contain multiple tasks with the same issue number.
    issue, wait = row.get("issue"), row.get("wait_seconds")
    label, tone = _DIAGNOSIS.get(str(row.get("status")), _DIAGNOSIS["unknown"])
    return {
        "issue": f"#{issue}" if type(issue) is int and issue > 0 else "番号なし",
        "stage": STATE_JA.get(str(row.get("stage")), "工程不明"),
        "reason": _REASONS.get(str(row.get("reason")), "理由不明"),
        "label": label, "tone": tone,
        "heartbeat": _clock(row.get("heartbeat_at")), "progress": _clock(row.get("progress_at")),
        "wait": wait if type(wait) is int and wait >= 0 else None,
        "retry": _clock(row.get("retry_at")),
    }


def build_model(jobs, issue_list, health, now_iso, declared=None, report=None) -> dict:
    """Build the dashboard model for mobile view."""
    now = _t(now_iso)
    issues = {(i["repo"], i["number"]): i for i in issue_list}
    by_id = {r["job_id"]: r for r in jobs}
    items = []
    for r in jobs:
        it = _item(r, issues)
        it["why"] = _waiting_reason(r, by_id) or it["why"]
        items.append(it)
    latest = {}
    for it in sorted(items, key=lambda i: i["updated"] or ""):
        latest[(it["repo"], it["number"])] = it
    decide = [i for i in items if i["state"] in DECIDE and not i["retry_queued"]]
    queued = [i for i in items if i["state"] == "DISCOVERED" or i["retry_queued"]]
    held = [i for i in items if i["state"] == "RETRY_WAIT" and not i["retry_queued"]]
    working = [i for i in items if not i["retry_queued"] and i["state"] not in (*DECIDE, *FINISHED, "DISCOVERED", "RETRY_WAIT")]
    finished = sorted((i for i in items if i["state"] in FINISHED),
                      key=lambda i: i["updated"] or "", reverse=True)
    parent_of = _parent_map(issues, declared)
    parents = _parents(latest, issues, parent_of)
    today = now.astimezone(JST).date()
    merged_today = sum(1 for i in finished if i["state"] == "COMPLETED" and i["merged"]
                       and i["updated"] and _t(i["updated"]).astimezone(JST).date() == today)
    # Preserve the orchestrator groups for local callers. A phone shows
    # automatic waits separately from active work and owner decisions.
    active = [i for i in working if not i["auto_wait"]]
    waiting = held + [i for i in working if i["auto_wait"]]
    status = _status(health, now)
    extra = {}
    if report is not None:
        rows = report.get("rows") if isinstance(report, dict) else None
        if not isinstance(rows, (list, tuple)) or not all(isinstance(r, dict) for r in rows):
            extra["diagnostics"] = None
            status["problems"].append("診断を取得できません")
        else:
            extra["diagnostics"] = [_diagnostic(row) for row in rows]
            if any(item["tone"] in ("bad", "warn", "unknown") for item in extra["diagnostics"]):
                status["problems"].append("稼働診断を確認してください")
        status["ok"] = not status["problems"]
    return {
        **extra,
        "active_groups": _working_groups(active, parents, parent_of),
        "waiting": waiting,
        "snapshot": now.isoformat(),
        "now": now.astimezone(JST).strftime("%m/%d %H:%M"),
        "status": status, "health": health,
        "counts": {"decide": len(decide), "working": len(working), "held": len(held),
                   "queued": len(queued),
                   "merged_today": merged_today},
        "decide": decide, "working": working, "held": held, "recent": finished[:10],
        "parents": parents,
        "working_groups": _working_groups(working, parents, parent_of),
    }
