"""Read-only summary of pending work, dependencies and recent merges."""

import collections
import datetime
import json
import re
import time

from paw.jobs.state import State

MOVING = {State.TRIAGED, State.RESEARCHING, State.IMPLEMENTING, State.VERIFYING, State.PR_READY,
          State.REVIEWING, State.DEV_VERIFYING}
DAY_S = 86400
STUCK_S = 2 * 3600               # the same wait this long: the sweep looks at it
OLD_PR_S = 7 * DAY_S
_NUM = re.compile(r"\d+")
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


def _strip(why) -> str:
    return _NUM.sub("N", _SHA.sub("<sha>", str(why).split("\n")[0]))


def _reason(state: str, d: dict, now: float) -> str | None:
    """Why a job waits, with numbers stripped so like reasons add up; None while it moves."""
    if d.get("merged_at") and state == State.REVIEW_WAIT:
        return "merge 後の確認中"
    if state == State.HUMAN_REQUIRED:
        return f"判断待ち ({d.get('gate') or 'questions'})"
    if state in (State.AUTH_REQUIRED, State.BLOCKED, State.FAILED):
        return state
    if state == State.RETRY_WAIT and float(d.get("retry_at") or 0) > now:
        return f"再試行待ち (前回の失敗: {_strip(d.get('last_error') or '記録なし')[:80]})"
    if d.get("slot_wait") or d.get("waiting_on") == "slot":
        return "作業枠の空き待ち"
    why = d.get("merge_wait") or d.get("wip_hold") or d.get("waiting_on")
    if why:
        return _strip(why)[:80]
    if state == State.RETRY_WAIT:
        return "作業枠の空き待ち (保留明け)"           # release_held resumes it once a slot frees
    if state in MOVING:
        return None
    return f"{state} (理由の記録なし)"


def _ts(iso: str | None) -> float | None:
    try:
        return datetime.datetime.fromisoformat(iso).timestamp() if iso else None
    except ValueError:
        return None


def summary(conn, now: float | None = None) -> dict:
    now = now or time.time()
    waiting, moving, live, merged = collections.Counter(), 0, 0, 0
    stuck, old_prs = collections.defaultdict(list), []
    for job_id, state, cp, created, updated in conn.execute(
            "SELECT job_id, state, checkpoint, created_at, updated_at FROM jobs ORDER BY created_at"):
        d = json.loads(cp or "{}")
        if d.get("merged_at") and now - float(d["merged_at"]) <= DAY_S:
            merged += 1
        if state in (State.COMPLETED, State.CANCELLED):
            continue
        live += 1
        why = _reason(state, d, now)
        if why is None:
            moving += 1
        else:
            waiting[why] += 1
            # A wait on someone else (PR authors run local-ci) is not stuck.
            if not why.startswith("作成者の") and (u := _ts(updated)) is not None and now - u > STUCK_S:
                stuck[why].append(job_id[:8])
        if d.get("pr") and (c := _ts(created)) is not None and now - c > OLD_PR_S:
            old_prs.append({"job": job_id[:8], "pr": d["pr"], "days": round((now - c) / DAY_S, 1)})
    return {"live": live, "moving": moving, "merged_24h": merged,
            "waiting": dict(waiting.most_common()), "stuck_2h": dict(stuck), "prs_over_7d": old_prs}
