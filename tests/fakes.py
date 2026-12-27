"""In-memory stand-ins for worker tasks, git worktrees and GitHub."""

import json

from paw.orchestrator.ports import PrMeta, PrStatus, ReviewComment, TaskResult


def spec_output(touches=("textkit/slug.py",), questions=(), summary="連続するハイフンを 1 つにまとめる"):
    return "notes...\n```json\n" + json.dumps({
        "summary": summary, "acceptance": ["a-b"], "touches_paths": list(touches),
        "open_questions": list(questions), "test_command": "pytest",
    }) + "\n```\n"


class FakeAgents:
    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.outputs: dict[str, list[TaskResult]] = {}   # profile -> queued results
        self.cancelled: list[str] = []                   # job ids whose tasks were stopped

    def queue(self, profile, *results):
        self.outputs.setdefault(profile, []).extend(results)

    def ensure_task(self, key, profile, title, body, workspace=None, priority=0):
        if key not in self.tasks:
            res = self.outputs.get(profile, [])
            self.tasks[key] = {"profile": profile, "title": title, "body": body,
                               "workspace": workspace, "priority": priority,
                               "result": res.pop(0) if res else TaskResult("pending")}
        return key

    def find(self, key):
        return key if key in self.tasks else None

    def result(self, task_id):
        return self.tasks[task_id]["result"]

    def cancel_job(self, job_id):
        self.cancelled.append(job_id)

    def by_profile(self, profile):
        return [t for t in self.tasks.values() if t["profile"] == profile]


class FakeWorkspace:
    def __init__(self, changed=("textkit/slug.py", "tests/test_slug.py"), tests=(True,)):
        self.changed = list(changed)
        self.test_results = list(tests)
        self.prepared = []
        self.hooks, self.hook_results = [], [True]
        self.sync_ok, self.synced = True, 0
        self.collisions = []
        self.revert_ok, self.reverted = True, []
        self.removed = []
        self.check_results = [("passed", "")]
        self.local_ci_results = [("passed", "")]
        self.local_ci_started: list[str] = []     # run ids, once each (a real run starts once)
        self.local_ci_calls: list[tuple[str, str]] = []
        self.listed: list[tuple[str, float]] = []   # (path, last used) under the worktrees root
        self.dirty_paths: set[str] = set()
        self.failing: set[str] = set()              # paths whose removal raises
        self.foreign_sweeps: list[tuple] = []
        self.foreign_removed: list[tuple[str, str]] = []
        self.workflows_by_name: dict[str, dict] = {}
        self.base_workflows_by_name: dict[str, dict] | None = None   # None: same as the worktree
        self.gate_results = [("passed", "")]       # checks(only=...) before a push after red CI
        self.gate_calls: list[list[dict]] = []

    def remove(self, path):
        if path in self.failing:
            raise RuntimeError(f"cannot remove {path}")
        self.removed.append(path)

    def entries(self):
        return list(self.listed)

    def dirty(self, path):
        return path in self.dirty_paths

    def sweep_foreign(self, root, pr_states, now_ts, idle_s, ignore_deleted=(), base_branch=None):
        self.foreign_sweeps.append((root, dict(pr_states), now_ts, idle_s))
        self.foreign_ignored = list(ignore_deleted)
        return list(self.foreign_removed)

    def revert(self, path, sha, message):
        if self.revert_ok:
            self.reverted.append(sha)
        return self.revert_ok

    def hook(self, path, cmd):
        self.hooks.append(list(cmd))
        ok = self.hook_results.pop(0) if len(self.hook_results) > 1 else self.hook_results[0]
        return ok, "hook output: AP-4 hit in a.js"

    def sync_base(self, path, base):
        self.synced += 1
        if self.sync_ok:
            self.collisions = []            # the sync renumbers them
        return "merged" if self.sync_ok else "conflict"

    def migration_collisions(self, path, base):
        return list(self.collisions)

    def adopt_remote(self, path, branch, lease):
        return "diverged", ""

    def catch_up(self, path, base):
        self.caught_up = [*getattr(self, "caught_up", []), path]
        return "merged" if self.sync_ok else "conflict"

    def prepare(self, repo, branch, base):
        if (repo, branch, base) not in self.prepared:
            self.prepared.append((repo, branch, base))
        return f"/wt/{branch}"

    def seal(self, path, message):
        self.sealed = getattr(self, "sealed", 0) + 1

    def changed_paths(self, path, base):
        return self.changed

    def prepare_pr(self, repo, number, head_sha, base):
        return f"/wt/pr-{number}"

    def diff(self, path, base):
        return "diff --git a/" + "\ndiff --git a/".join(self.changed)

    def write_diff(self, path, base):
        f = f"{path}/.paw-review/diff.patch"
        self.diff_files = {**getattr(self, "diff_files", {}), f: self.diff(path, base)}
        return f

    def checks(self, path, base, only=None):
        if only is not None:
            self.gate_calls.append(list(only))
            res = self.gate_results
            return res.pop(0) if len(res) > 1 else res[0]
        res = self.check_results
        return res.pop(0) if len(res) > 1 else res[0]

    def workflows(self, path, ref=None):
        if ref is not None and self.base_workflows_by_name is not None:
            return dict(self.base_workflows_by_name)
        return dict(self.workflows_by_name)

    def local_ci(self, path, sha, run):
        self.local_ci_calls.append((sha, run))
        if run not in self.local_ci_started:
            self.local_ci_started.append(run)
        res = self.local_ci_results
        return res.pop(0) if len(res) > 1 else res[0]

    def run_tests(self, path):
        ok = self.test_results.pop(0) if len(self.test_results) > 1 else self.test_results[0]
        return ok, "log"


class FakeRemote:
    def __init__(self, name):
        self.name = name
        self.done: dict[str, str] = {}
        self.payloads: dict[str, str] = {}
        self.calls = 0

    def find_existing(self, key, target, payload):
        return self.done.get(key)

    def perform(self, key, target, payload):
        self.calls += 1
        self.payloads[key] = payload
        self.done[key] = f"{self.name}-{len(self.done) + 1}"
        return self.done[key]


class FakeGitHub:
    def __init__(self, issues, prs=(), labels=None):
        self.issues = issues
        self.prs = set(prs)                     # (repo, number) that are pull requests
        self.labels = labels or {}              # (repo, number) -> [label]
        self.pr = PrStatus("open", ("success",), "CLEAN")
        self.post_merge: tuple[str, ...] = ("success",)
        self.metas: dict = {}                   # (repo, number) -> PrMeta
        self.children_of: dict = {}             # (repo, number) -> [child numbers]
        self.parents: dict = {}                 # sha -> [parent shas]
        self.runs: list[dict] = []              # post-merge check runs on the base, newest first
        self.failed: dict = {}                  # run_id -> [failed job names]
        self.between: list[dict] = []           # PRs merged between two base commits
        self.suites: dict = {}                  # run_id -> {"red": [...], "ran": [...], "all": bool}
        self.merge_failures: list[dict] = []    # runs of the merge commit, with workflow names
        self.unmerged: set = set()              # (repo, number) of PRs not merged yet
        self.open_kids: set = set()             # (repo, number) of child issues still open
        self.head_fn = None                     # () -> head sha of paw's PR, when set
        self.ci: dict = {}                      # (sha, check name) -> (state, summary)
        self.ci_asked: list[tuple[str, str]] = []
        self.open_by_marker: dict = {}          # (repo, marker) -> issue number of an open issue
        self.logs: dict = {}                    # run_id -> error excerpt of its failed jobs

    def ci_check(self, repo, sha, name):
        self.ci_asked.append((sha, name))
        return self.ci.get((sha, name))

    def workflow_runs(self, repo, workflow, branch):
        return list(self.runs)

    def failed_jobs(self, repo, run_id):
        return list(self.failed.get(run_id, []))

    def failed_log(self, repo, run_id):
        return self.logs.get(run_id, "")

    def merged_prs_between(self, repo, good, bad):
        return list(self.between)

    def run_suites(self, repo, run_id):
        return self.suites.get(run_id, {"red": [], "ran": [], "all": False})

    def merge_runs(self, repo, pr):
        return self.post_merge

    def merge_run_details(self, repo, pr):
        return list(self.merge_failures)

    def commit_parents(self, repo, sha):
        return self.parents.get(sha, [])

    def children(self, repo, number, open_only=False):
        kids = self.children_of.get((repo, number), [])
        return [k for k in kids if (repo, k) in self.open_kids] if open_only else kids

    def pr_meta(self, repo, number):
        if self.head_fn and (repo, number) not in self.metas:
            return PrMeta("open", self.head_fn(), "main", "me", False, "t")
        return self.metas[(repo, number)]

    def merge_sha(self, repo, pr):
        return None if (repo, pr) in self.unmerged else "m1"

    def prerequisite_done(self, repo, number):
        return (repo, number) not in self.unmerged

    def issue_meta(self, repo, number):
        return (repo, number) in self.prs, list(self.labels.get((repo, number), []))

    def issue(self, repo, number):
        return self.issues[(repo, number)]

    def find_open_issue(self, repo, marker):
        return self.open_by_marker.get((repo, marker))

    def pr_status(self, repo, number):
        return self.pr

    def review(self, *comments):
        self.pr = PrStatus(self.pr.state, self.pr.checks, self.pr.merge_state,
                           tuple(ReviewComment(f"c{i}", "reviewer", b)
                                 for i, b in enumerate(comments, 1)))


def dev_plan_output(api=(("list", "/api/items?limit=1", 200, None),), ui=(), not_verifiable=(),
                    flows=(), tables=(), input_rules=()):
    """flows: (name, steps) read-only normal cases, or full flow dicts. Kinds without a case get a
    not-applicable reason, as a planner must give one."""
    fl = [f if isinstance(f, dict) else {"name": f[0], "kind": "normal", "writes": False,
                                          "steps": list(f[1])} for f in flows]
    return "plan\n```json\n" + json.dumps({
        "api": [{"name": n, "method": "GET", "path": p, "expect_status": s, "expect_contains": c}
                for n, p, s, c in api],
        "ui": [{"name": n, "path": p, "expect_text": t} for n, p, t in ui],
        "flows": fl,
        "input_rules": list(input_rules),
        "not_applicable": {k: "この変更には該当しない" for k in ("normal", "abnormal", "boundary")
                           if not any(f["kind"] == k for f in fl)},
        "data": {"tables": list(tables)},
        "not_verifiable": list(not_verifiable),
    }, ensure_ascii=False) + "\n```\n"


class FakeDb:
    """Dev database: rows per table; a test flow may change them, restore puts back what was saved."""

    def __init__(self, tables=None):
        self.tables = {t: [dict(r) for r in rows] for t, rows in (tables or {}).items()}
        self.snapshots: list[tuple[str, str, str]] = []
        self.applied: list[list[str]] = []
        self.restore_works = True
        self.fail_apply = False
        self._saved = None
        self.keys: dict[str, list[str]] = {}      # table -> primary key columns (default: "id")

    def primary_key(self, table):
        return self.keys.get(table, ["id"])

    def snapshot(self, table, key, where):
        self.snapshots.append((table, key, where))
        if self._saved is None:
            self._saved = {t: [dict(r) for r in rows] for t, rows in self.tables.items()}
        return [dict(r) for r in self.tables.get(table, [])]

    def apply(self, statements):
        if self.fail_apply:
            raise RuntimeError("connection refused")
        self.applied.append(list(statements))
        if self.restore_works and self._saved is not None:
            self.tables = {t: [dict(r) for r in rows] for t, rows in self._saved.items()}


class FakeDev:
    """Dev environment: deployed revision, sign-in token, smoke, GET-only API, UI pages."""

    def __init__(self):
        self.live = True
        self.signed_in = True
        self.smoke_ok = True
        self.responses: dict[str, tuple[int, str]] = {}
        self.pages: dict[str, str] = {}
        self.gets: list[str] = []
        self.opened: list[str] = []
        self.smokes = 0
        self.token_calls = 0

    def is_live(self, merge_sha):
        return self.live

    def open_for_sign_in(self):
        self.sign_in_windows = getattr(self, "sign_in_windows", 0) + 1

    def sign_in_in_progress(self):
        return getattr(self, "signing_in", False)

    def token(self):
        self.token_calls += 1
        return "tok" if self.signed_in else None

    def smoke(self, token):
        self.smokes += 1
        return self.smoke_ok, "smoke log"

    def get(self, path, token):
        self.gets.append(path)
        return self.responses.get(path, (200, "{}"))

    def page(self, path, shot):
        self.opened.append(path)
        return self.pages.get(path, "")

    db = None

    def flow(self, steps, shot):
        """Pretend run: an expect passes when its text is in self.screen (cumulative)."""
        self.flows = getattr(self, "flows", []) + [steps]
        if getattr(self, "on_flow", None):
            self.on_flow(steps)
        for i, st in enumerate(steps):
            if "expect" in st and st["expect"] not in getattr(self, "screen", ""):
                return {"result": "fail", "failed_step": i, "screenshot": shot,
                        "evidence": getattr(self, "screen", "")[:300]}
            if "expect_absent" in st and st["expect_absent"] in getattr(self, "screen", ""):
                return {"result": "fail", "failed_step": i, "screenshot": shot, "evidence": ""}
        return {"result": "pass", "failed_step": None, "screenshot": shot, "evidence": ""}
