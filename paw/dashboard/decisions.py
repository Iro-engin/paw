"""Apply a card to the exact revision the owner reviewed."""

import json
import re

from paw import control
from paw.jobs.state import State
from paw.store import repo


def recommendation(data):
    if data.get("questions"):
        answer = data.get("recommended_answer")
        return (answer.strip(), answer.strip()) if isinstance(answer, str) and answer.strip() else None
    if data.get("gate") == "review_findings":
        return ("指摘の修正と再レビューをもう1回行う", "指摘を修正して再レビューしてください。")
    if data.get("gate") == "repair_limit":
        return ("失敗内容を確認して改修をもう1回行う", "直前の失敗内容に沿って改修し、再検証してください。")
    if data.get("gate") == "implement" and (data.get("spec") or {}).get("summary"):
        return ("提示された計画で実装を進める", None)
    return None


def explicit_proposal(data, thread, job_id):
    """Describe only recognized operations with a concrete target. Never swipe to accept."""
    if data.get("questions") or data.get("retry_queued"):
        return None
    gate = data.get("gate")
    if gate == "approve_pr":
        match = re.fullmatch(r"review:([^#]+)#([1-9][0-9]*)", thread)
        sha = data.get("sha")
        if match and isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha):
            return f"{match[1]} の PR #{match[2]}（{sha}）を承認し、条件を満たせばマージする"
        return None
    if not re.fullmatch(r"gh:[^#]+#[1-9][0-9]*", thread):
        return None
    target = thread.removeprefix("gh:")
    if gate == "no_change":
        return f"{target} を変更不要として終了する（Issue が閉じる場合があります）"
    if gate == "push":
        return f"{target} の paw/job-{job_id[:8]} への push と PR 作成・更新を許可する"
    if gate == "merge" and re.fullmatch("[1-9][0-9]*", str(data.get("pr"))):
        return f"{target} に対応する PR #{data['pr']} を既存の検証条件に従ってマージする"
    return None


def apply(conn, job_id, version, action, answer, park):
    if (not isinstance(job_id, str) or type(version) is not int
            or action not in ("recommended", "answer", "reject", "approve_gate")
            or not isinstance(answer, str) or len(answer) > 4000):
        raise ValueError("Invalid decision")
    with repo.tx(conn):
        job = repo.get_job(conn, job_id)
        if job["state"] != State.HUMAN_REQUIRED or job["version"] != version:
            raise repo.StaleJob(job_id)
        data = json.loads(job["checkpoint"] or "{}")
        if data.get("retry_queued") or not (data.get("questions") or data.get("gate")):
            raise repo.StaleJob(job_id)
        if action == "reject":
            control.reject(conn, job_id, answer.strip() or "確認トレイから却下", close_pr=False)
            repo.cancel_worker_tasks(conn, job_id)
            return
        if action == "approve_gate":
            if answer or not explicit_proposal(data, job["thread_key"], job_id):
                raise ValueError("No explicit proposal for this card")
            answer = None
        elif action == "recommended":
            suggested = recommendation(data)
            if suggested is None:
                raise ValueError("No recommendation for this card")
            answer = suggested[1]
        else:
            answer = answer.strip()
            if not answer:
                raise ValueError("An answer is required")
            if data.get("gate"):
                # Store owner context without releasing the gate or granting permission.
                # note bumps the version, so the next decision must use a refreshed card.
                control.note(conn, job_id, answer)
                return
        control.approve(conn, job_id, answer, park=park(conn, job_id))
