"""Triage pending questions and gates. Deterministic rules hold sensitive changes for the owner."""

import json
import logging
import re

from paw import control
from paw.jobs.state import State
from paw.orchestrator import prompts, push_gate, triage
from paw.orchestrator.job import JobView, load, save
from paw.orchestrator.pr_review import pr_of
from paw.orchestrator.build import REPAIR_GATE, repairs_used, retry, retry_limit
from paw.orchestrator.review import FINDINGS_GATE, MAX_DIFF, send_back_limit
from paw.orchestrator.review import _format as review_format
from paw.store import repo
from paw.store.db import now

log = logging.getLogger("paw.gate_triage")

PROFILE = "paw-triage"
DECISIONS = ("approve", "answer", "escalate")
KNOWN_GATES = frozenset({"implement", "push", "merge", "approve_pr", "file_issue", "ack",
                         push_gate.GATE, "push_rejected", "merge_hold", "ci_budget", FINDINGS_GATE, REPAIR_GATE})
# Someone pushed over paw's branch / the owner holds the merge: only the owner releases these.
# push_rejected is left only when paw could not merge what others pushed (ship._adopt).
OWNER_ONLY = {"push_rejected": "push が拒否され、他の人の push を自動で取り込めなかった "
                               "(履歴の書き換え / 衝突): オーナーが確認する",
              "merge_hold": "オーナーの merge 保留はオーナーだけが解除する",
              "ci_budget": "自動pushの上限に達したためオーナーの判断を待つ",
              REPAIR_GATE: "自動改修の上限または同じ失敗の繰り返しによりオーナーの指示を待つ"}
# Gates decided in code: a job escalated under older rules (RULES) is looked at again.
RULES = 6
RULED_GATES = frozenset({push_gate.GATE, FINDINGS_GATE})
# Approving any of these can end in a merge: push and merge follow standing approvals.
LEADS_TO_MERGE = frozenset({"implement", "push", "merge", "approve_pr"})
NEEDS_PATHS = frozenset({"merge", "approve_pr"})
RISKY_DIRS = ("terraform/", ".github/workflows/")
INFRASTRUCTURE_SUFFIXES = (".tf", ".tfvars", ".bicep")
MAX_REQUEST = 20_000
NO_MERGE_NOTE = "merge gate は承認しない"
ANSWER_MARK = "[paw triage の回答] "
_DIFF_PATH = re.compile(r"^diff --git a/(\S+)", re.MULTILINE)

POLICY = """Owner policy for held jobs: approve by default. Escalate to the owner ONLY for
(1) genuine judgment calls: policy, cost, customer impact, legal, naming or taste, or
information only the owner or a customer has;
(2) changes likely to break things: production or customer environments could go down, data
could be destroyed, or a migration is hard to reverse.
Cloud administration, permission changes, and secret operations belong to the owner: a change may describe
them for the owner, but never treat them as done.
For a monitoring alert proposed as an issue: approve when it needs investigating and is not
already tracked; escalate with the duplicate's reference when it is."""


def enabled(ctx, job: JobView) -> bool:
    """repo_cfg <repo>.triage.auto; a job without a repo follows any repo that turned it on."""
    cfgs = getattr(ctx, "repo_cfg", None) or {}

    def on(c):
        return bool(((c or {}).get("triage") or {}).get("auto"))
    r = _repo(job)
    return on(cfgs.get(r)) if r else any(on(c) for c in cfgs.values())


def _repo(job: JobView) -> str | None:
    where = job.repo_issue or pr_of(job)
    return where[0] if where else (job.data.get("proposal") or {}).get("repo")


def _due(job: JobView) -> bool:
    t = job.data.get("triage") or {}
    return t.get("version") != job.row["version"] or (
        job.data.get("gate") in RULED_GATES and t.get("rules") != RULES)


def waiting(conn) -> list[JobView]:
    """Held jobs asking for a gate or answers, not yet triaged at their current version (or, for a
    gate decided in code, under the current rules)."""
    jobs = [load(conn, r[0]) for r in conn.execute(
        "SELECT job_id FROM jobs WHERE state = ? ORDER BY created_at", (State.HUMAN_REQUIRED,))]
    return [j for j in jobs if (j.data.get("gate") or j.data.get("questions")) and _due(j)]


def task_key(job: JobView) -> str:
    return f"{job.id}:gate-triage:v{job.row['version']}"


def thread_rule(job: JobView) -> str | None:
    thread, gate = job.row["thread_key"], job.data.get("gate")
    if thread.startswith("mail:alert:") and gate == "file_issue":
        return None
    if thread.startswith(("teams:", "mail:")):
        return "Teams / メールの件はオーナーが対応する"
    if not (job.repo_issue or pr_of(job)):
        return "GitHub の issue / PR ではない"
    return None


def hard_rule(job: JobView, paths: list[str] | None,
              review_paths: tuple[str, ...] = ()) -> str | None:
    gate = job.data.get("gate")
    if not gate:
        return None
    if gate not in KNOWN_GATES:
        return f"自動判断しない gate: {gate[:120]}"
    if gate in OWNER_ONLY:
        return OWNER_ONLY[gate]
    if gate not in LEADS_TO_MERGE:
        return None
    if hold := job.data.get("merge_hold"):
        return f"オーナーが merge を保留中: {str(hold)[:120]}"
    if paths is None and gate in NEEDS_PATHS:
        return "変更ファイルが分からないため merge を自動承認しない"
    risky = [p for p in paths or [] if p.startswith(RISKY_DIRS)
             or p.endswith(INFRASTRUCTURE_SUFFIXES)]
    if risky:
        return "インフラ / CI の変更は merge につながる承認をオーナーが行う: " + ", ".join(risky[:5])
    if manual := [p for p in paths or [] if any(
            p == prefix.rstrip("/") or p.startswith(prefix.rstrip("/") + "/") for prefix in review_paths)]:
        return "リポジトリ設定によりオーナーが変更を確認する: " + ", ".join(manual[:5])
    if any(NO_MERGE_NOTE in a for a in job.data.get("answers", [])):
        return f"オーナーのメモ: {NO_MERGE_NOTE}"
    return None


def _changes(ctx, job: JobView) -> tuple[list[str] | None, str]:
    """Changed paths (None when unknown) and the diff, if the job has a branch or PR."""
    if pr := pr_of(job):
        meta = ctx.github.pr_meta(*pr)
        wt = ctx.workspace.prepare_pr(pr[0], pr[1], meta.head_sha, meta.base)
        diff = ctx.workspace.diff(wt, meta.base)
        return _DIFF_PATH.findall(diff), diff
    if not job.repo_issue:
        return None, ""
    wt = job.data.get("worktree")
    diff = ctx.workspace.diff(wt, ctx.policy.base_for(job.repo_issue[0])) if wt else ""
    paths = job.data.get("paths") or (job.data.get("spec") or {}).get("touches_paths")
    return (list(paths) if paths else None), diff


def _cut(text: str) -> str:
    if len(text) <= MAX_REQUEST:
        return text
    return text[:MAX_REQUEST] + f"\n\n(以下省略: 全 {len(text)} 文字のうち先頭 {MAX_REQUEST} 文字)"


def _request(conn, ctx, job: JobView) -> str:
    return _cut(_full_request(conn, ctx, job))


def _full_request(conn, ctx, job: JobView) -> str:
    if job.repo_issue:
        title, body = ctx.github.issue(*job.repo_issue)
        return f"# {title}\n\n{body}"
    if pr := pr_of(job):
        meta = ctx.github.pr_meta(*pr)
        review = (job.data.get("review") or {}).get("summary", "")
        return f"# {meta.title}\n(PR by {meta.author})\n\npaw-review: {review}"
    sender, text = triage._mention(conn, job)
    return f"From {sender}:\n{text}\n\nProposed issue:\n" + json.dumps(
        job.data.get("proposal") or {}, ensure_ascii=False)


_FORMAT = (
    "Open questions take decision answer (answers: the answers in Japanese, one per question) or "
    "escalate; a gate takes approve or escalate. reason: one line in Japanese. Finish with exactly "
    "one of these objects in a fenced JSON code block (key `decision`):\n"
    '{"decision": "answer", "answers": "...", "reason": "..."}\n'
    '{"decision": "approve", "answers": "", "reason": "..."}\n'
    '{"decision": "escalate", "answers": "", "reason": "..."}'
)
_LOOK = (
    "Before escalating a question whose answer can be found, look it up yourself (read only): "
    "read and search the repository files{where}, and use the CI evidence below. Escalate only "
    "what needs the owner's judgment or what you cannot find."
)


def _ask(conn, job: JobView) -> str:
    if qs := job.data.get("questions"):
        return "Open questions (answer them, or escalate):\n" + "\n".join(f"- {q}" for q in qs)
    held_for = repo.history(conn, job.id)[-1]["reason"]
    return f"Gate waiting for approval: {job.data.get('gate')}\nWhy it is held: {held_for}"


def _pr_number(job: JobView) -> tuple[str, str] | None:
    if pr := pr_of(job):
        return pr[0], str(pr[1])
    if job.repo_issue and job.data.get("pr"):
        return job.repo_issue[0], str(job.data["pr"])
    return None


def _ci_evidence(ctx, job: JobView) -> str:
    """What CI says on the job's PR head, read by paw (the worker has no gh): the failed checks
    and, for the repo's required local-ci check, its failed steps and log tail."""
    if not (where := _pr_number(job)):
        return ""
    repo, num = where
    try:
        st = ctx.github.pr_status(repo, num)
        lines = [f"PR #{num}: {st.state}, merge state {st.merge_state}"]
        lines += [f"failed check: {n} ({wf or 'status'})" for n, wf in st.failed]
        cfg = ctx.repo_cfg.get(repo, {}).get("local_ci")
        if st.failed and cfg:
            sha = ctx.github.pr_meta(repo, num).head_sha
            got = ctx.github.ci_check(repo, sha, cfg.get("check") or "pr-ci")
            if got:
                lines.append(f"required check on {sha[:9]}: {got[0]}\n{got[1][-6000:]}")
    except Exception as e:  # noqa: BLE001 - evidence is a help, not a precondition
        log.warning("CI evidence not readable", extra={"job_id": job.id, "error": repr(e)[:300]})
        return ""
    return "\n".join(lines)


def _worktree(ctx, job: JobView) -> str | None:
    if pr := pr_of(job):
        meta = ctx.github.pr_meta(*pr)
        return ctx.workspace.prepare_pr(pr[0], pr[1], meta.head_sha, meta.base)
    return job.data.get("worktree")


def body(conn, ctx, job: JobView, paths: list[str] | None, diff: str,
         worktree: str | None = None) -> str:
    spec = job.data.get("spec") or {}
    notes = job.data.get("answers") or []
    evidence = _ci_evidence(ctx, job) if job.data.get("questions") else ""
    return "\n\n".join([
        (f"Triage a job paw is holding for its owner ({job.row['thread_key']}). Read only: do "
         "not edit files, push, comment, approve or contact anyone."),
        POLICY,
        prompts._GUARD,
        "Request:\n" + prompts._fence(_request(conn, ctx, job)),
        "Spec: " + json.dumps({k: spec.get(k) for k in ("summary", "acceptance")},
                              ensure_ascii=False),
        _ask(conn, job),
        *([_LOOK.format(where=f" under {worktree} (the job's worktree)" if worktree else "")]
          if job.data.get("questions") else []),
        *(["CI evidence (read by paw):\n" + prompts._fence(evidence)] if evidence else []),
        *(["Owner notes (authoritative):\n" + "\n".join(f"- {a}" for a in notes)] if notes else []),
        "Changed paths: " + (", ".join(paths) if paths else "unknown"),
        *(["Diff:\n" + prompts._fence(diff[:MAX_DIFF])] if diff else []),
        _FORMAT,
    ])


def parse(output: str, job: JobView) -> dict | None:
    """Read the final triage decision, accepting a verdict alias and answers supplied with an approval."""
    blocks = prompts._JSON_BLOCK.findall(output or "")
    try:
        d = json.loads(blocks[-1]) if blocks else None
    except json.JSONDecodeError:
        return None
    if not isinstance(d, dict):
        return None
    d = dict(d)
    if "decision" not in d and isinstance(d.get("verdict"), str):
        d["decision"] = d["verdict"]
    if isinstance(d.get("decision"), str):
        d["decision"] = d["decision"].strip().lower()
    if d.get("reason") is None:
        d["reason"] = str(d.get("summary") or d.get("caveat") or "")
    if not (d.get("decision") in DECISIONS and isinstance(d.get("reason"), str)):
        return None
    if job.data.get("questions") and d["decision"] == "approve" \
            and isinstance(d.get("answers"), str) and d["answers"].strip():
        d["decision"] = "answer"
    fits = ("answer", "escalate") if job.data.get("questions") else ("approve", "escalate")
    if d["decision"] not in fits:
        return None
    if d["decision"] == "answer" and not (isinstance(d.get("answers"), str) and d["answers"].strip()):
        return None
    return d


def _row(job: JobView, decision: str, reason: str) -> dict:
    return {"job": job.id[:8], "thread": job.row["thread_key"],
            "gate": job.data.get("gate") or "questions", "decision": decision, "reason": reason}


def _record(conn, job: JobView, decision: str, reason: str) -> None:
    # save() bumps the version by one: the record names the version it leaves the job at.
    job.data["triage"] = {"decision": decision, "reason": reason, "at": now(),
                          "version": job.row["version"] + 1, "rules": RULES}
    save(conn, job)


def _moved_on(conn, job: JobView) -> bool:
    """Detect when the owner or another transition superseded the snapshot used for triage."""
    row = conn.execute("SELECT state, version FROM jobs WHERE job_id = ?", (job.id,)).fetchone()
    return row is None or row[0] != State.HUMAN_REQUIRED or row[1] != job.row["version"]


def _skipped(job: JobView) -> dict:
    log.info("triage skipped: job changed during the pass", extra={"job_id": job.id})
    return _row(job, "skipped", "判定中にオーナーが先に判断した (古い内容では書かない)")


def _park(conn, ctx, job: JobView) -> bool:
    """Leave an approved non-urgent job waiting for an available slot."""
    from paw.orchestrator.plan import is_urgent
    return not (job.repo_issue and is_urgent(conn, ctx, *job.repo_issue))


def _act(conn, job: JobView, d: dict, dry_run: bool, park: bool = False) -> dict:
    if dry_run:
        return _row(job, d["decision"], d["reason"])
    with repo.tx(conn):
        if _moved_on(conn, job):
            return _skipped(job)
        if d.get("counts") and d["decision"] == "approve":
            job.data["ci_push_auto"] = job.data.get("ci_push_auto", 0) + 1
        _record(conn, job, d["decision"], d["reason"])
        if d["decision"] == "approve":
            control.approve(conn, job.id, why=f"auto-approved by triage: {d['reason']}", park=park)
        elif d["decision"] == "answer":
            control.approve(conn, job.id, ANSWER_MARK + d["answers"].strip(),
                            why=f"auto-answered by triage: {d['reason']}", park=park)
    log.info("triaged", extra={"job_id": job.id, "decision": d["decision"]})
    return _row(job, d["decision"], d["reason"])


def _escalate(conn, job: JobView, reason: str, dry_run: bool) -> dict:
    return _act(conn, job, {"decision": "escalate", "reason": reason}, dry_run)


def _send_back(conn, ctx, job: JobView, dry_run: bool) -> dict:
    repository = _repo(job)
    n = job.data.get("send_backs", 0)
    limit = send_back_limit(ctx, repository)
    if job.data.get("review_limit_reached") or n >= limit or repairs_used(job) >= retry_limit(ctx, repository):
        return _escalate(conn, job, f"修正必須の指摘が {n} 回の差し戻し後も残っている", dry_run)
    reason = f"修正必須の指摘を作業担当へ差し戻す ({n + 1}/{limit} 回目)"
    if dry_run:
        return _row(job, "send_back", reason)
    with repo.tx(conn):
        if _moved_on(conn, job):
            return _skipped(job)
        must = (job.data.get("review") or {}).pop("unresolved", None) or []
        feedback = "Reviewer findings you must fix:\n" + review_format(must)
        job.data["send_backs"] = n + 1
        _record(conn, job, "approve", reason)
        control.approve(conn, job.id, why=f"auto-approved by triage: {reason}")
    retry(conn, ctx, load(conn, job.id), feedback)
    log.info("triaged", extra={"job_id": job.id, "decision": "send_back"})
    return _row(job, "send_back", reason)


def _triage(conn, ctx, job: JobView, dry_run: bool) -> dict:
    if why := thread_rule(job):
        return _escalate(conn, job, why, dry_run)
    if job.data.get("gate") == push_gate.GATE and _pr_number(job):
        return _act(conn, job, push_gate.assess(ctx, job, _repo(job)), dry_run)
    if job.data.get("gate") == FINDINGS_GATE:
        return _send_back(conn, ctx, job, dry_run)
    paths, diff = _changes(ctx, job)
    triage_cfg = ctx.repo_cfg.get(_repo(job), {}).get("triage") or {}
    if why := hard_rule(job, paths, tuple(triage_cfg.get("review_paths") or ())):
        return _escalate(conn, job, why, dry_run)
    task = ctx.agents.find(task_key(job))
    if task is None:
        if dry_run:
            return _row(job, "worker", "worker の判断待ち (dry-run では worker を起動しない)")
        wt = _worktree(ctx, job)
        task = ctx.agents.ensure_task(task_key(job), PROFILE, f"gate triage: {job.id[:8]}",
                                      body(conn, ctx, job, paths, diff, wt), workspace=wt)
    res = ctx.agents.result(task)
    if res.status == "pending":
        return _row(job, "pending", "worker 実行中")
    d = parse(res.output, job) if res.status == "done" else None
    if d is None:
        log.warning("triage worker gave no usable decision",
                    extra={"job_id": job.id, "status": res.status})
        return _escalate(conn, job, f"triage worker {res.status} without a usable decision",
                         dry_run)
    return _act(conn, job, d, dry_run, park=_park(conn, ctx, job))


def run(conn, ctx, dry_run: bool = False) -> list[dict]:
    """One triage pass. A job whose triage raises stays held and is tried again next tick."""
    out = []
    for job in waiting(conn):
        if not enabled(ctx, job):
            continue
        try:
            out.append(_triage(conn, ctx, job, dry_run))
        except Exception as e:
            log.warning("triage failed", extra={"job_id": job.id, "error": repr(e)})
    return out
