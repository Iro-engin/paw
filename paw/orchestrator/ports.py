"""Ports the orchestrator drives. Real adapters include the local task queue, git worktree, and gh."""

from dataclasses import dataclass, field
from typing import Protocol, Callable

from paw.effects.outbox import Remote


@dataclass(frozen=True)
class TaskResult:
    status: str          # "pending" | "done" | "failed" | "asked" (the worker stopped to ask)
    output: str = ""


@dataclass(frozen=True)
class ReviewComment:
    comment_id: str
    author: str
    body: str


@dataclass(frozen=True)
class PrStatus:
    state: str                                   # "open" | "merged" | "closed"
    checks: tuple[str | None, ...] = ()
    merge_state: str | None = None
    comments: tuple[ReviewComment, ...] = field(default_factory=tuple)
    # (check name, workflow name or "") of each check that failed or timed out on the head.
    failed: tuple[tuple[str, str], ...] = ()
    named_checks: tuple[tuple[str, str | None], ...] = ()


@dataclass(frozen=True)
class PrMeta:
    state: str                                   # "open" | "merged" | "closed"
    head_sha: str
    base: str
    author: str
    draft: bool
    title: str
    labels: tuple[str, ...] = ()


class Agents(Protocol):
    def ensure_task(self, key: str, profile: str, title: str, body: str,
                    workspace: str | None = None, priority: int = 0) -> str: ...
    def result(self, task_id: str) -> TaskResult: ...
    def find(self, key: str) -> str | None: ...           # an existing task, without creating
    def cancel_job(self, job_id: str) -> None: ...        # stop the job's unfinished tasks


class Workspace(Protocol):
    def prepare(self, repo: str, branch: str, base: str) -> str: ...
    def seal(self, path: str, message: str) -> None: ...
    def changed_paths(self, path: str, base: str, *, include_renamed_source: bool = False) -> list[str]: ...
    def working_paths(self, path: str) -> list[str]: ...
    def head(self, path: str) -> str: ...
    def repair_trees(self, path: str, base: str) -> tuple[str, str] | None: ...
    def run_tests(self, path: str, *, suppress_bytecode: bool = False) -> tuple[bool, str]: ...
    # The repo's CI checks run locally: "passed" | "failed" | "unavailable" | "pending".
    # `only`: run these checks (same shape as local_checks entries) instead of the repo's own.
    def checks(self, path: str, base: str, only: list[dict] | None = None) -> tuple[str, str]: ...
    # name -> parsed workflow file under the worktree's .github/workflows, or at git `ref`
    # (e.g. "origin/main": what the base still has). A nameless workflow is keyed by its path.
    def workflows(self, path: str, ref: str | None = None) -> dict[str, dict]: ...
    # The repo's own local-ci on the PR head, once per run id: "pending" | "queued" | "passed" |
    # "failed" | "conflict" | "unavailable". On success it has also started CI on the head.
    def local_ci(self, path: str, sha: str, run: str) -> tuple[str, str]: ...
    def diff(self, path: str, base: str) -> str: ...
    def sync_base(self, path: str, base: str) -> str: ...     # "merged" | "current" | "conflict"
    def migration_collisions(self, path: str, base: str) -> list[str]: ...   # names the base took
    # Merge what others pushed onto the job branch on top of `lease`: (result, remote head),
    # result "merged" or why not ("same" | "diverged" | "rewritten" | "dirty" | "missing" | "conflict").
    def adopt_remote(self, path: str, branch: str, lease: str) -> tuple[str, str]: ...
    def hook(self, path: str, cmd: list[str]) -> tuple[bool, str]: ...
    def prepare_pr(self, repo: str, number: int, head_sha: str, base: str) -> str: ...
    def revert(self, path: str, sha: str, message: str) -> bool: ...   # False: conflict, nothing done
    def remove(self, path: str) -> None: ...                           # drop a finished job's worktree
    def entries(self) -> list[tuple[str, float]]: ...   # (dir under the worktrees root, last use)
    def dirty(self, path: str) -> bool: ...              # uncommitted / untracked work in it
    # Other tools' finished worktrees under `root` (Claude Code sessions): (path, reason) removed.
    def sweep_foreign(self, root: str, pr_states: dict[str, str], now_ts: float,
                      idle_s: float, ignore_deleted=(), base_branch: str | None = None) -> list[tuple[str, str]]: ...


class GitHub(Protocol):
    def issue(self, repo: str, number: int) -> tuple[str, str]: ...
    def issue_meta(self, repo: str, number: int) -> tuple[bool, list[str]]: ...
    def pr_status(self, repo: str, number: int) -> PrStatus: ...
    def merge_runs(self, repo: str, number: str) -> tuple[str, ...]: ...
    def merge_run_details(self, repo: str, number: str) -> list[dict]: ...
    def merge_sha(self, repo: str, number: str) -> str | None: ...
    def prerequisite_done(self, repo: str, number: int) -> bool: ...
    def pr_meta(self, repo: str, number: int) -> PrMeta: ...
    def children(self, repo: str, number: int, open_only: bool = False) -> list[int]: ...
    def commit_parents(self, repo: str, sha: str) -> list[str]: ...
    # The newest check run `name` on a commit: (state, summary of what failed), None when absent.
    def ci_check(self, repo: str, sha: str, name: str) -> tuple[str, str] | None: ...
    # Post-merge watch of the base: runs (newest first), failed job names, PRs merged in a range.
    def workflow_runs(self, repo: str, workflow: str, branch: str) -> list[dict]: ...
    def failed_jobs(self, repo: str, run_id: str) -> list[str]: ...
    # Error lines and tail of a run's failed jobs' log ("" when there is none).
    def failed_log(self, repo: str, run_id: str) -> str: ...
    def merged_prs_between(self, repo: str, good: str, bad: str) -> list[dict]: ...
    # Backend suites the run ran ("all" for a full run) and found newly red, read from its log.
    def run_suites(self, repo: str, run_id: str) -> dict: ...
    def pr_states(self, repo: str) -> dict[str, str]: ...   # branch -> OPEN | MERGED | CLOSED


class DevEnv(Protocol):
    """The shared dev deployment. Reads only: GET requests and page loads."""
    def is_live(self, merge_sha: str) -> bool: ...
    def token(self) -> str | None: ...                       # None: sign-in needed
    def smoke(self, token: str) -> tuple[bool, str]: ...
    def get(self, path: str, token: str) -> tuple[int, str]: ...
    def page(self, path: str, shot: str) -> str: ...         # visible text; screenshot to shot


@dataclass
class Ctx:
    policy: object
    agents: Agents
    workspace: Workspace
    github: GitHub
    remotes: dict[str, Remote]   # "commit_branch" (push) / "create_pr" / "merge_pr"
    me: str = ""
    max_attempts: int = 3
    repo_cfg: dict[str, dict] = field(default_factory=dict)  # intake_label / max_active
    dev: dict[str, DevEnv] = field(default_factory=dict)     # repos verified on dev after deploy
    free_memory_pct: Callable[[], float] | None = None       # host free memory, for min_free_memory_pct
    memory_allowed: dict[str, int] = field(default_factory=dict)  # this tick's active-job budget per repo
    # Other tools' worktree roots swept when finished: [{"path": ..., "repo": "owner/name"}].
    extra_worktree_roots: list[dict] = field(default_factory=list)


class BrowserHung(RuntimeError):
    """The local browser command timed out and verification can retry later."""
