"""GitHub port and the three remote effects (push / PR / merge) via git + gh.

Hard guarantees (tested): push never forces, except `--force-with-lease` onto paw's own
`paw/*` branch whose remote head is the commit paw itself pushed last (a worker rebased it);
merge never passes --admin and is pinned to the head commit that was verified.
"""

import json
import re

from paw.adapters.pr_body import render_pr_body
from paw.adapters.runner import CommandFailed
from paw.effects.outbox import PushRejected  # noqa: F401 - raised by PushRemote
from paw.orchestrator.ports import PrMeta, PrStatus, ReviewComment

_CHECK_MAP = {"SUCCESS": "success", "FAILURE": "failure", "NEUTRAL": "neutral",
              "SKIPPED": "skipped", "CANCELLED": "cancelled", "TIMED_OUT": "timed_out",
              "ACTION_REQUIRED": "action_required", "ERROR": "failure", "PENDING": "pending"}


def _check(c: dict) -> str:
    value = c.get("conclusion") or c.get("state")
    return _CHECK_MAP.get(value or "", "pending")


_REVIEW_ASK = re.compile(r"レビュー|review|見て", re.I)


class GhGitHub:
    def __init__(self, run):
        self._run = run

    def find_open_issue(self, repo, marker):
        found = json.loads(self._run(["gh", "issue", "list", "-R", repo, "--state", "open",
                                      "--search", f'"{marker}" in:body', "--json", "number"])
                           or "[]")
        return int(found[0]["number"]) if found else None

    def issue(self, repo, number):
        d = json.loads(self._run(["gh", "issue", "view", str(number), "-R", repo,
                                  "--json", "title,body"]))
        return d["title"], d["body"]

    def issue_meta(self, repo, number):
        d = json.loads(self._run(["gh", "api", f"/repos/{repo}/issues/{number}"]))
        return "pull_request" in d, [lb["name"] for lb in d.get("labels", [])]

    def merge_runs(self, repo, number):
        return merge_runs(self._run, repo, number)

    def pr_meta(self, repo, number):
        d = json.loads(self._run(["gh", "pr", "view", str(number), "-R", repo, "--json",
                                  "state,headRefOid,baseRefName,isDraft,author,title,labels"]))
        return PrMeta(d["state"].lower(), d["headRefOid"], d["baseRefName"],
                      (d.get("author") or {}).get("login", ""), bool(d.get("isDraft")),
                      d.get("title", ""), tuple(lb["name"] for lb in d.get("labels") or []))

    def review_asked_by_mention(self, repo, number, me) -> bool:
        """Someone else's PR whose latest comment @mentioning the owner asks for a review, made
        after the owner's last review on it."""
        d = json.loads(self._run(["gh", "pr", "view", str(number), "-R", repo, "--json",
                                  "author,comments,reviews"]))
        if (d.get("author") or {}).get("login") == me:
            return False
        asks = [c["createdAt"] for c in d.get("comments") or []
                if (c.get("author") or {}).get("login") != me
                and re.search(rf"@{re.escape(me)}\b", c.get("body") or "")
                and _REVIEW_ASK.search(c.get("body") or "")]
        if not asks:
            return False
        mine = [r["submittedAt"] for r in d.get("reviews") or []
                if (r.get("author") or {}).get("login") == me and r.get("submittedAt")]
        return max(asks) > max(mine, default="")

    def ci_check(self, repo, sha, name):
        return ci_check(self._run, repo, sha, name)

    def commit_status(self, repo, sha, context):
        """The newest commit status `context` on a commit as (state, description), or None.
        local-ci reports this way, not as a check run."""
        for st in json.loads(self._run(["gh", "api", f"/repos/{repo}/commits/{sha}/statuses"]) or "[]"):
            if st.get("context") == context:           # newest first
                return st.get("state", ""), st.get("description") or ""
        return None

    def commit_parents(self, repo, sha):
        d = json.loads(self._run(["gh", "api", f"/repos/{repo}/commits/{sha}"]))
        return [p["sha"] for p in d.get("parents", [])]

    def pr_states(self, repo):
        """Branch -> state of its PR ("OPEN" | "MERGED" | "CLOSED"), from one listing of the
        repo's recent PRs. A branch with an open PR is "OPEN" whatever its older PRs were."""
        rank = {"OPEN": 2, "MERGED": 1, "CLOSED": 0}
        out: dict[str, str] = {}
        for p in json.loads(self._run(["gh", "pr", "list", "-R", repo, "--state", "all",
                                       "--limit", "2000", "--json", "headRefName,state"])
                              or "[]"):
            b, s = p["headRefName"], p["state"]
            if rank.get(s, -1) > rank.get(out.get(b), -1):
                out[b] = s
        return out

    def children(self, repo, number, open_only=False):
        found = json.loads(self._run(["gh", "issue", "list", "-R", repo, "--state",
                                      "open" if open_only else "all",
                                      "--limit", "200", "--search", f'"親: #{number}" in:body',
                                      "--json", "number"]) or "[]")
        pages = json.loads(self._run(["gh", "api", "--paginate", "--slurp",
                                      f"/repos/{repo}/issues/{number}/sub_issues"]) or "[]")
        nums = {d["number"] for d in found} | {d["number"] for page in pages for d in page
                                               if not open_only or d.get("state") == "open"}
        return sorted(nums - {number})

    def merge_run_details(self, repo, number):
        """Finished and running workflow runs of the merge commit, by workflow file name."""
        sha = _merge_sha(self._run, repo, number)
        if not sha:
            return []
        d = json.loads(self._run(["gh", "api", f"/repos/{repo}/actions/runs?head_sha={sha}"
                                  "&per_page=100"]) or "{}")
        return [{"workflow": r.get("path", "").split("@")[0].rsplit("/", 1)[-1],
                 "run_id": str(r["id"]), "url": r["html_url"], "sha": r["head_sha"],
                 "created": r.get("created_at", ""), "conclusion": _run_state(r)}
                for r in d.get("workflow_runs", []) if _after_merge(r)]

    def merge_sha(self, repo, number):
        return _merge_sha(self._run, repo, number)

    def prerequisite_done(self, repo, number) -> bool:
        """A prerequisite the owner named: a PR is done when merged, an issue when closed."""
        d = json.loads(self._run(["gh", "api", f"/repos/{repo}/issues/{number}"]) or "{}")
        if d.get("pull_request"):
            return bool(d["pull_request"].get("merged_at"))
        return d.get("state") == "closed"

    def workflow_runs(self, repo, workflow, branch):
        """Push runs of one workflow on the branch, newest first; conclusion None while running.
        Filtered by file path: `gh run list --workflow` only knows files on the default branch."""
        d = json.loads(self._run(["gh", "api", f"/repos/{repo}/actions/runs?branch={branch}"
                                  "&event=push&per_page=100"]) or "{}")
        return [{"sha": r["head_sha"], "run_id": str(r["id"]), "url": r["html_url"],
                 "created": r.get("created_at", ""),
                 "conclusion": (r.get("conclusion") or None) if r["status"] == "completed" else None}
                for r in d.get("workflow_runs", [])
                if r.get("path", "").split("@")[0] == f".github/workflows/{workflow}"]

    def failed_jobs(self, repo, run_id):
        d = json.loads(self._run(["gh", "run", "view", run_id, "-R", repo, "--json", "jobs"]))
        return [j["name"] for j in d.get("jobs", []) if j.get("conclusion") == "failure"]

    def failed_log(self, repo, run_id):
        """The error lines and the tail of a run's failed jobs, for a fix issue to start from."""
        try:
            raw = _failed_log(self._run, repo, run_id)
        except CommandFailed as e:
            return f"(ログを取得できませんでした: {str(e)[:200]})"
        return error_excerpt(raw)

    def merged_prs_between(self, repo, good, bad):
        """PRs whose merge commits are in good..bad on the base, oldest first."""
        pages = json.loads(self._run(["gh", "api", "--paginate", "--slurp",
                                      f"/repos/{repo}/compare/{good}...{bad}"]) or "[]")
        by_sha = {c["sha"]: c for page in pages for c in page.get("commits", [])}
        # Only commits made on the base itself (first parents): the branch commits of a
        # merge-commit PR are in the range too, but belong to that one PR.
        line, sha = [], bad
        while sha in by_sha:
            line.append(sha)
            parents = by_sha[sha].get("parents") or []
            sha = parents[0]["sha"] if parents else None
        out, seen = [], set()
        for sha in reversed(line):
            c = by_sha[sha]
            for p in json.loads(self._run(["gh", "api", f"/repos/{repo}/commits/{sha}/pulls"])
                                or "[]"):
                if p.get("merge_commit_sha") != sha or p["number"] in seen:
                    continue
                seen.add(p["number"])
                pages = json.loads(self._run(["gh", "api", "--paginate", "--slurp",
                                              f"/repos/{repo}/pulls/{p['number']}/files"]) or "[]")
                out.append({"number": p["number"], "merge_sha": c["sha"], "title": p["title"],
                            "files": [f["filename"] for page in pages for f in page]})
        return out

    def run_suites(self, repo, run_id):
        try:
            return suites_in_log(self._run(["gh", "run", "view", run_id, "-R", repo, "--log"]))
        except CommandFailed:
            return suites_in_log("")

    def pr_status(self, repo, number):
        d = json.loads(self._run(["gh", "pr", "view", str(number), "-R", repo, "--json",
                                  "state,mergeStateStatus,statusCheckRollup,comments,reviews"]))
        comments = [ReviewComment(c["id"], c["author"]["login"], c["body"]) for c in d["comments"]]
        comments += [ReviewComment(r["id"], r["author"]["login"], r["body"])
                     for r in d["reviews"] if r.get("body")]
        pages = json.loads(self._run(["gh", "api", "--paginate", "--slurp",
                                      f"/repos/{repo}/pulls/{number}/comments"]) or "[]")
        comments += [ReviewComment(str(c["id"]), c["user"]["login"],
                                   f"{c['path']}:{c.get('line')}: {c['body']}")
                     for page in pages for c in page]
        merge_state = d.get("mergeStateStatus")
        if d["state"] == "OPEN" and merge_state in (None, "UNKNOWN"):
            # GraphQL can report UNKNOWN for days on a conflicted PR; REST computes it on request.
            rest = json.loads(self._run(["gh", "api", f"/repos/{repo}/pulls/{number}"]) or "{}")
            if isinstance(rest, dict) and rest.get("mergeable_state"):
                merge_state = rest["mergeable_state"].upper()
        rollup = d["statusCheckRollup"]
        failed = tuple((c.get("name") or c.get("context") or "", c.get("workflowName") or "")
                       for c in rollup if _check(c) in ("failure", "timed_out"))
        return PrStatus(d["state"].lower(), tuple(_check(c) for c in rollup),
                        merge_state, tuple(comments), failed,
                        tuple((c.get("name") or c.get("context") or "", _check(c)) for c in rollup))


# A log line is "job<TAB>step<TAB>timestamp message". jest prints "PASS|FAIL <suite>"; the
# baseline ratchet lists newly red suites as "✗ <suite>"; the gate prints its full-run decision.
_SUITE_RAN = re.compile(r"^(?:PASS|FAIL) +(\S+\.test\.[jt]s)$")
_SUITE_RED = re.compile(r"^ +✗ (\S+\.test\.[jt]s)$")
_FULL_RUN = re.compile(r"→ full run$")


def suites_in_log(log: str) -> dict:
    ran, red, full = set(), set(), False
    for line in (log or "").splitlines():
        msg = line.split("\t", 2)[-1].split(" ", 1)[-1] if "\t" in line else line
        if m := _SUITE_RAN.match(msg):
            ran.add(m.group(1))
        elif m := _SUITE_RED.match(msg):
            red.add(m.group(1))
        elif _FULL_RUN.search(msg) and "echo" not in msg:
            full = True
    return {"ran": sorted(ran), "red": sorted(red), "all": full}


_RUN_ID = re.compile(r"/actions/runs/(\d+)")
_LOG_TAIL = 3000
_ERROR_LINE = re.compile(r"##\[error\]|\[FAIL\]|✗|✕|^\s*FAIL\b|^\s*● (?!Console\b)|: NG —|増加: \+|"
                         r"\bERROR\b|Error:|Exception:|\bFAILED\b")
# An app's own log lines in test output ("[ERROR][Scope] ...") are not what failed.
_NOISE = re.compile(r"\]\[(ERROR|WARN|INFO|DEBUG)\]\[|console\.(log|error|warn|info)")
_CONSOLE = re.compile(r"^\s*console\.(log|error|warn|info|debug)\s*$")
_LOG_PREFIX = re.compile(r"^[^\t]*\t[^\t]*\t\S+Z ")     # "job<TAB>step<TAB>timestamp "
_ANSI = re.compile(r"\x1b\[[0-9;]*m|﻿")
# A step's script echoed before it runs (cyan in the Actions log), and the step's env block.
_ECHO = re.compile(r"^\x1b\[36;1m|^\s*##\[(group|endgroup)\]|^shell: |^env:$|^\s+[A-Z_]+: ")


def clean_log(raw: str) -> list[str]:
    out = []
    for ln in raw.splitlines():
        ln = _LOG_PREFIX.sub("", ln)
        if not _ECHO.search(ln):
            out.append(_ANSI.sub("", ln)[:300])
    return out


def failure_lines(raw: str, limit: int = 30) -> list[str]:
    """The lines of a failed log that say what failed, each with the line before it (a reason is
    often printed just before the FAILED line), in log order."""
    lines = clean_log(raw)
    noise, block = set(), None       # a test's console block: `console.error` and the lines under it
    for i, ln in enumerate(lines):
        indent = len(ln) - len(ln.lstrip())
        if _CONSOLE.match(ln):
            block = indent
        elif block is not None and (indent <= block or not ln.strip()):
            block = None
        if block is not None or _NOISE.search(ln):
            noise.add(i)
    keep: list[int] = []
    for i, ln in enumerate(lines):
        if i not in noise and _ERROR_LINE.search(ln):
            keep += [k for k in (i - 1, i)
                     if k >= 0 and k not in noise and lines[k].strip() and k not in keep]
    seen, out = set(), []
    for k in keep:
        if lines[k] not in seen:
            seen.add(lines[k])
            out.append(lines[k])
    return out[-limit:]


def error_excerpt(raw: str, errors: int = 30, tail: int = 15) -> str:
    """`gh run view --log-failed` cut to the lines that say what failed and its last lines."""
    lines = clean_log(raw)
    hits = failure_lines(raw, errors)
    out = (["エラー行:", *hits, ""] if hits else []) + ["末尾:", *lines[-tail:]]
    return "\n".join(out) if lines else ""


def ci_check(run, repo: str, sha: str, name: str) -> tuple[str, str] | None:
    """The newest check run `name` on a commit; for a red one, what failed: the failed steps of its
    workflow run, the other red checks on the commit, and the tail of the failed steps' log."""
    runs = json.loads(run(["gh", "api", f"/repos/{repo}/commits/{sha}/check-runs?per_page=100"])
                      or "{}").get("check_runs", [])
    mine = sorted((r for r in runs if r["name"] == name), key=lambda r: r["id"])
    if not mine:
        return None
    state = _run_state(mine[-1])
    if state in ("pending", "success"):
        return state, ""
    lines = []
    # A check posted by a workflow step links to itself, not to its run: use a failed job's run.
    m = _RUN_ID.search(mine[-1].get("details_url") or "") or next(
        (x for r in runs if r["name"] != name and _run_state(r) in ("failure", "timed_out")
         for x in [_RUN_ID.search(r.get("details_url") or "")] if x), None)
    if m:
        jobs = json.loads(run(["gh", "api", f"/repos/{repo}/actions/runs/{m[1]}/jobs"]) or "{}")
        lines += [f"failed step: {j['name']} / {st['name']}" for j in jobs.get("jobs", [])
                  for st in j.get("steps", []) if st.get("conclusion") == "failure"]
    # A failed check with no summary says nothing (=only "failed check: ci: "): leave it out.
    lines += [f"failed check: {r['name']}: {said}"
              for r in runs if r["name"] != name and _run_state(r) not in ("pending", "success",
                                                                            "skipped", "neutral")
              for said in [((r.get('output') or {}).get('summary') or '').strip()[:300]] if said]
    if m:
        try:
            log = _failed_log(run, repo, m[1], jobs.get("jobs", []))
        except CommandFailed as e:         # logs can be gone or not ready; the steps still say it
            log = f"(failed log not available: {str(e)[:200]})"
        if hits := failure_lines(log):
            lines.append("failed lines:\n" + "\n".join(hits))
        lines.append(f"failed log (tail):\n{log[-_LOG_TAIL:]}")
    return state, "\n".join(lines)


def _failed_log(run, repo: str, run_id: str, jobs: list[dict] | None = None) -> str:
    """`gh run view --log-failed`, or each failed job's log when the whole view fails: a job a step
    posted (`pr-ci`) has no log, and gh then refuses the whole run."""
    try:
        return run(["gh", "run", "view", run_id, "-R", repo, "--log-failed"]) or ""
    except CommandFailed:
        if jobs is None:
            jobs = json.loads(run(["gh", "api", f"/repos/{repo}/actions/runs/{run_id}/jobs"])
                              or "{}").get("jobs", [])
        parts = []
        for j in jobs:
            if j.get("conclusion") != "failure" or not j.get("id"):
                continue
            try:
                parts.append(run(["gh", "run", "view", "--job", str(j["id"]), "-R", repo,
                                  "--log-failed"]) or "")
            except CommandFailed:
                continue                     # this job has no log either
        if not any(parts):
            raise
        return "\n".join(p for p in parts if p)


def _run_state(r: dict) -> str:
    if r.get("status") != "completed":
        return "pending"
    return (r.get("conclusion") or "failure").lower()


def _merge_sha(run, repo: str, number: str) -> str | None:
    pr = json.loads(run(["gh", "pr", "view", str(number), "-R", repo, "--json", "mergeCommit"]))
    return (pr.get("mergeCommit") or {}).get("oid")


def merge_runs(run, repo: str, number: str) -> tuple[str, ...]:
    sha = _merge_sha(run, repo, number)
    if not sha:
        return ()
    runs = json.loads(run(["gh", "run", "list", "-R", repo, "--commit", sha,
                           "--json", "status,conclusion,event"]) or "[]")
    return tuple(_run_state(r) for r in runs if _after_merge(r))


def _after_merge(r: dict) -> bool:
    """A run the merge started. local-ci dispatches other PRs' pr-ci with `--ref <base>`, so while
    the base head is this merge commit those runs share its head_sha."""
    return r.get("event", "push") == "push"


# The hint is matched too: CommandFailed keeps only the tail of stderr, which can cut the
# "! [rejected] ... (fetch first)" line off when the remote URL is long.
_NON_FF = ("non-fast-forward", "fetch first", "stale info", "Updates were rejected because")


class PushRemote:
    def __init__(self, run):
        self._run = run

    def _heads(self, payload):
        p = json.loads(payload)
        local = self._run(["git", "rev-parse", "HEAD"], cwd=p["worktree"]).strip()
        remote = self._run(["git", "ls-remote", "origin", f"refs/heads/{p['branch']}"],
                           cwd=p["worktree"]).split("\t")[0].strip()
        return p, local, remote

    def find_existing(self, key, target, payload):
        _, local, remote = self._heads(payload)
        return local if remote == local else None

    def perform(self, key, target, payload):
        p, local, remote = self._heads(payload)
        ref = f"HEAD:refs/heads/{p['branch']}"
        try:
            self._run(["git", "push", "origin", ref], cwd=p["worktree"])
        except CommandFailed as e:
            if not any(w in str(e) for w in _NON_FF):
                raise
            lease = p.get("lease")
            if not (p["branch"].startswith("paw/") and lease and remote == lease):
                raise PushRejected(
                    f"push of {p['branch']} rejected (non-fast-forward); the remote head "
                    f"{remote[:12] or '(none)'} is not the commit paw pushed last "
                    f"({(lease or '(unknown)')[:12]}), so paw does not overwrite it") from e
            # paw's own branch, rewritten locally (a worker rebased it): replace only the commit
            # paw pushed itself; the lease fails if anyone pushed in between. Commits paw merged
            # in from others (`keep`, see GitWorkspace.adopt_remote) must survive the rewrite.
            if dropped := [k for k in p.get("keep") or [] if not self._contains(p, k)]:
                raise PushRejected(
                    f"push of {p['branch']} rejected (non-fast-forward); the local head no longer "
                    f"holds {', '.join(k[:12] for k in dropped)} that others pushed onto the "
                    "branch, so paw does not force it") from e
            self._run(["git", "push", f"--force-with-lease=refs/heads/{p['branch']}:{lease}",
                       "origin", ref], cwd=p["worktree"])
        return local

    def _contains(self, p: dict, sha: str) -> bool:
        try:
            self._run(["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=p["worktree"])
            return True
        except CommandFailed:
            return False


class PrRemote:
    def __init__(self, run):
        self._run = run

    def find_existing(self, key, target, payload):
        p = json.loads(payload)
        found = json.loads(self._run(["gh", "pr", "list", "-R", target, "--head", p["branch"],
                                      "--state", "all", "--json", "number"]) or "[]")
        return str(found[0]["number"]) if found else None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        url = self._run(["gh", "pr", "create", "-R", target, "--base", p["base"],
                         "--head", p["branch"], "--title", p["title"], "--body-file", "-",
                         *(["--draft"] if p.get("draft") else [])],
                        input=render_pr_body(p))
        return url.strip().rsplit("/", 1)[-1]


class ReadyRemote:
    """Mark a draft PR ready for review (paw's own PR, after its review passed)."""

    def __init__(self, run):
        self._run = run

    def find_existing(self, key, target, payload):
        pr = json.loads(payload)["pr"]
        d = json.loads(self._run(["gh", "pr", "view", pr, "-R", target, "--json", "isDraft"]))
        return pr if not d.get("isDraft") else None

    def perform(self, key, target, payload):
        pr = json.loads(payload)["pr"]
        self._run(["gh", "pr", "ready", pr, "-R", target])
        return pr


class MergeRemote:
    def __init__(self, run):
        self._run = run

    def _view(self, target, pr):
        return json.loads(self._run(["gh", "pr", "view", pr, "-R", target,
                                     "--json", "state,headRefOid"]))

    def find_existing(self, key, target, payload):
        pr = json.loads(payload)["pr"]
        return pr if self._view(target, pr)["state"] == "MERGED" else None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        pr = p["pr"]
        head = p.get("sha")
        if not isinstance(head, str) or not head:
            raise ValueError("merge requires a verified commit; current remote head is not evidence")
        self._run(["gh", "pr", "merge", pr, "-R", target, "--squash",
                   "--match-head-commit", head])
        return pr


def search_prs(run):
    """`gh search prs` with the given filters, as dicts with repository and number."""
    def search(filters):
        return json.loads(run(["gh", "search", "prs", *filters, "--limit", "100",
                               "--json", "repository,number,title"]) or "[]")
    return search


class ReviewRemote:
    """A COMMENT review on someone else's PR. The body carries a per-job marker to find it again."""

    def __init__(self, run):
        self._run = run

    def find_existing(self, key, target, payload):
        p = json.loads(payload)
        marker = p["body"].split("\n", 1)[0]
        pages = json.loads(self._run(["gh", "api", "--paginate", "--slurp",
                                      f"/repos/{target}/pulls/{p['pr']}/reviews"]) or "[]")
        for r in (r for page in pages for r in page):
            if (r.get("body") or "").startswith(marker):
                return str(r["id"])
        return None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        self._run(["gh", "pr", "review", str(p["pr"]), "-R", target, "--comment",
                   "--body-file", "-"], input=p["body"])
        return f"review:{p['pr']}"


class ApproveRemote:
    """Approve only the commit that was reviewed; a newer head means it needs a new review."""

    def __init__(self, run):
        self._run = run

    def _head(self, target, pr):
        return json.loads(self._run(["gh", "pr", "view", str(pr), "-R", target,
                                     "--json", "headRefOid"]))["headRefOid"]

    def find_existing(self, key, target, payload):
        return None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        if self._head(target, p["pr"]) != p["sha"]:
            raise RuntimeError(f"PR {p['pr']} moved past the reviewed commit {p['sha']}")
        self._run(["gh", "pr", "review", str(p["pr"]), "-R", target, "--approve",
                   "--body", "paw のレビューで修正必須の指摘が無かったため、オーナーの方針に沿って承認します。"])
        return f"approve:{p['pr']}"


class CreateIssueRemote:
    """A child issue assigned to the owner; its body carries a marker to find it again. With a
    `parent` it becomes a GitHub sub-issue of it, so the parent's progress follows its state."""

    def __init__(self, run, labels=None):
        self._run = run
        self._labels = labels or {}

    def find_existing(self, key, target, payload):
        marker = json.loads(payload)["marker"]
        found = json.loads(self._run(["gh", "issue", "list", "-R", target, "--state", "all",
                                      "--search", f'"{marker}" in:body', "--json", "number"])
                           or "[]")
        return f"#{found[0]['number']}" if found else None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        args = ["gh", "issue", "create", "-R", target, "--title", p["title"],
                "--assignee", p["assignee"], "--body-file", "-"]
        if label := self._labels.get(target):
            args.extend(["--label", label])
        url = self._run(args, input=f"{p['body']}\n\n{p['marker']}")
        num = url.strip().rsplit("/", 1)[-1]
        if p.get("parent"):
            issue_id = self._run(["gh", "api", "--jq", ".id", f"/repos/{target}/issues/{num}"])
            self._run(["gh", "api", "-X", "POST", f"/repos/{target}/issues/{p['parent']}/sub_issues",
                       "-F", f"sub_issue_id={issue_id.strip()}"])
        return "#" + num


class UpdateBranchRemote:
    """GitHub's update-branch (merges the base into the PR), only if the head is still `sha`."""

    def __init__(self, run):
        self._run = run

    def find_existing(self, key, target, payload):
        return None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        self._run(["gh", "api", "-X", "PUT", f"/repos/{target}/pulls/{p['pr']}/update-branch",
                   "-f", f"expected_head_sha={p['sha']}"])
        return f"update:{p['pr']}"


class RerunRemote:
    """Run the failed jobs of a workflow run once more (`gh run rerun --failed`)."""

    def __init__(self, run):
        self._run = run

    def find_existing(self, key, target, payload):
        run_id = json.loads(payload)["run_id"]
        d = json.loads(self._run(["gh", "api", f"/repos/{target}/actions/runs/{run_id}"]) or "{}")
        return f"run:{run_id}#{d['run_attempt']}" if (d.get("run_attempt") or 1) > 1 else None

    def perform(self, key, target, payload):
        run_id = json.loads(payload)["run_id"]
        self._run(["gh", "run", "rerun", run_id, "-R", target, "--failed"])
        return f"run:{run_id}"


class CloseIssueRemote:
    """Close an issue paw finished, with a comment. Nothing else is edited: the parent's progress
    is GitHub's own count of its closed sub-issues."""

    def __init__(self, run):
        self._run = run

    def _view(self, target, n, fields):
        return json.loads(self._run(["gh", "issue", "view", str(n), "-R", target, "--json", fields]))

    def find_existing(self, key, target, payload):
        n = json.loads(payload)["issue"]
        return f"#{n}" if self._view(target, n, "state")["state"] == "CLOSED" else None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        n = p["issue"]
        self._run(["gh", "issue", "close", str(n), "-R", target, "--comment", p["comment"]])
        return f"#{n}"


class ClosePrRemote:
    """Close paw's own PR unmerged, with a comment. The branch stays so the work can be reused."""

    def __init__(self, run):
        self._run = run

    def find_existing(self, key, target, payload):
        n = json.loads(payload)["pr"]
        st = json.loads(self._run(["gh", "pr", "view", str(n), "-R", target, "--json", "state"]))
        # `gh pr close` fails on a merged PR; it is as finished as a closed one.
        return f"#{n}" if st["state"] in ("CLOSED", "MERGED") else None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        self._run(["gh", "pr", "close", str(p["pr"]), "-R", target, "--comment", p["comment"]])
        return f"#{p['pr']}"


class CommentIssueRemote:
    """A comment from paw on an issue it works on; the first line is a marker to find it again."""

    def __init__(self, run):
        self._run = run

    def find_existing(self, key, target, payload):
        p = json.loads(payload)
        marker = p["body"].split("\n", 1)[0]
        pages = json.loads(self._run(["gh", "api", "--paginate", "--slurp",
                                      f"/repos/{target}/issues/{p['issue']}/comments"]) or "[]")
        for c in (c for page in pages for c in page):
            if (c.get("body") or "").startswith(marker):
                return str(c["id"])
        return None

    def perform(self, key, target, payload):
        p = json.loads(payload)
        self._run(["gh", "issue", "comment", str(p["issue"]), "-R", target, "--body-file", "-"],
                  input=p["body"])
        return f"comment:{p['issue']}"
