"""Workspace port: one clone per repo, one git worktree per job branch.

The test command comes from local config per repo, never from the (LLM-written) spec.
"""

import hashlib
import json
import logging
import time
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from paw.adapters.process import detached, pid_alive
from paw.adapters.runner import CommandFailed
from paw.config import TEMP_DEPENDENCY_PREFIXES, worktree_root
from paw.execution.scheduler import Task

log = logging.getLogger("paw.workspace")

# Bound the number of simultaneous local CI runs.
DEFAULT_LOCAL_CI_MAX = 2
# Bound combined concurrency for local checks and local CI.
DEFAULT_HEAVY_MAX = 3


class GitWorkspace:
    execution = None

    def __init__(self, root: Path, run, clone_url, tests: dict[str, list[str]],
                 checks: dict[str, dict] | None = None, spawn=None,
                 local_ci: dict[str, dict] | None = None,
                 migrations: dict[str, list[str]] | None = None, execution=None,
                 execution_repos: dict[str, dict] | None = None):
        self._root = Path(root)
        self._run = _clearing_stale_locks(run)
        self._clone_url = clone_url
        self._tests = tests
        self._checks = checks or {}
        self._local_ci = local_ci or {}
        self._migrations = migrations or {}
        self._spawn = spawn or _spawn_detached
        self.execution = execution
        self._execution_repos = execution_repos or {}
        if execution:
            protected_run = self._run

            def without_hooks(cmd, *args, **kwargs):
                if cmd[0] == "git":
                    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *cmd[1:]]
                return protected_run(cmd, *args, **kwargs)

            self._run = without_hooks
        self._repo_of: dict[str, str] = {}
        self._fetched: set[str] = set()      # one fetch per repo per tick (a new instance each tick)

    def clone_dir(self, repo: str) -> str:
        return str(self._root / "repos" / repo.replace("/", "__"))

    def _ensure_clone(self, repo: str, base: str) -> str:
        d = self.clone_dir(repo)
        if not Path(d).exists():
            Path(d).parent.mkdir(parents=True, exist_ok=True)
            self._run(["git", "clone", "-q", "--filter=blob:none", self._clone_url(repo), d])
        if (d, base) not in self._fetched:
            # Only what jobs use: a full fetch of a repo with thousands of branches took minutes.
            try:
                self._run(["git", "fetch", "-q", "--prune", "origin",
                           f"+refs/heads/{base}:refs/remotes/origin/{base}",
                           "+refs/heads/paw/*:refs/remotes/origin/paw/*"], cwd=d)
            except (CommandFailed, subprocess.TimeoutExpired) as e:
                # A slow GitHub or a worker fetching in the same clone: work on the refs we
                # have; the next tick fetches again. Without the base there is nothing to use.
                if not self._remote_has(d, base):
                    raise
                log.warning("fetch failed, using existing refs", extra={"repo": repo, "error": repr(e)})
            self._fetched.add((d, base))
        if not self._has_head(d):
            # A clone killed midway (tick timeout) keeps HEAD on refs/heads/.invalid.
            self._run(["git", "remote", "set-head", "origin", "-a"], cwd=d)
            self._run(["git", "checkout", "-q", "-f", "--detach", "origin/HEAD"], cwd=d)
        return d

    def _has_head(self, clone: str) -> bool:
        try:
            self._run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=clone)
            return True
        except CommandFailed:
            return False

    def prepare(self, repo: str, branch: str, base: str) -> str:
        clone = self._ensure_clone(repo, base)
        wt = str(worktree_root(self._root, repo) / branch.replace("/", "_"))
        self._repo_of[wt] = repo
        if Path(wt).exists():
            return wt
        self._run(["git", "worktree", "prune"], cwd=clone)
        start = f"origin/{branch}" if self._remote_has(clone, branch) else f"origin/{base}"
        self._run(["git", "worktree", "add", "-q", "-B", branch, wt, start], cwd=clone)
        return wt

    def _remote_has(self, clone: str, branch: str) -> bool:
        try:
            self._run(["git", "rev-parse", "--verify", "-q", f"origin/{branch}"], cwd=clone)
            return True
        except CommandFailed:
            return False

    def seal(self, path: str, message: str) -> None:
        """Commit anything the worker left uncommitted, so push carries all of it."""
        if self._run(["git", "status", "--porcelain"], cwd=path).strip():
            self._run(["git", "add", "-A"], cwd=path)
            self._run(["git", "-c", "user.name=paw", "-c", "user.email=paw@localhost",
                       "commit", "-qm", message], cwd=path)

    def changed_paths(self, path: str, base: str, *, include_renamed_source=False) -> list[str]:
        options = ["--no-renames", "-z"] if include_renamed_source else []
        out = self._run(["git", "diff", "--name-only", *options, f"origin/{base}...HEAD"], cwd=path)
        return [p for p in (out.split("\0") if include_renamed_source else out.splitlines()) if p]

    def working_paths(self, path: str) -> list[str]:
        tracked = self._run(["git", "diff", "--no-renames", "--name-only", "-z", "HEAD"], cwd=path)
        untracked = self._run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=path)
        return sorted(set((tracked + untracked).split("\0")) - {""})

    def head(self, path: str) -> str:
        return self._run(["git", "rev-parse", "HEAD"], cwd=path).strip()

    def repair_trees(self, path: str, base: str) -> tuple[str, str] | None:
        """Match sealed content, including modes and binary files, across attempts."""
        if self.dirty(path):
            return None
        try:
            ids = self._run(["git", "rev-parse", "--revs-only", "--end-of-options",
                             f"origin/{base}^{{tree}}", "HEAD^{tree}"], cwd=path).splitlines()
        except (CommandFailed, subprocess.TimeoutExpired, OSError):
            return None
        if len(ids) == 2 and all(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", v) for v in ids):
            return ids[0], ids[1]
        return None

    def prepare_pr(self, repo: str, number: int, head_sha: str, base: str) -> str:
        """A detached worktree at the PR head, for reading only."""
        clone = self._ensure_clone(repo, base)
        wt = str(worktree_root(self._root, repo) / f"pr-{number}-{head_sha[:12]}")
        self._repo_of[wt] = repo
        if Path(wt).exists():
            os.utime(wt)          # its last use: an unused one is removed an hour later
            return wt
        self._run(["git", "fetch", "-q", "origin", f"pull/{number}/head"], cwd=clone)
        self._run(["git", "worktree", "add", "-q", "--detach", wt, head_sha], cwd=clone)
        return wt

    def remove(self, path: str) -> None:
        """Remove a clean worktree while keeping its branch and honoring Git locks."""
        target = Path(path)
        if (target.parent.parent == self._root / "worktrees" and target.name.startswith(TEMP_DEPENDENCY_PREFIXES)
                and not target.is_symlink() and not (target / ".git").exists()
                and not (target / ".git").is_symlink()):
            if target.exists():
                shutil.rmtree(target)
            return
        clone = self._clone_of(path)
        if target.exists():
            self._run(["git", "worktree", "remove", path], cwd=clone)
        if clone and Path(clone).exists():
            self._run(["git", "worktree", "prune"], cwd=clone)
        self._repo_of.pop(path, None)
        shutil.rmtree(self._checks_dir(path), ignore_errors=True)
        shutil.rmtree(self._checks_dir(path, "local-ci"), ignore_errors=True)

    def _clone_of(self, path: str) -> str | None:
        p = Path(path)
        if p.parent.parent == self._root / "worktrees":
            return self.clone_dir(self._repo_for(path))
        try:
            common = self._run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                               cwd=path).strip()
            return str(Path(common).parent)
        except (CommandFailed, OSError):
            return None

    def entries(self) -> list[tuple[str, float]]:
        """Every directory under the worktrees root (hidden ones too), with its last use: the
        newest mtime of the directory and its direct children."""
        out = []
        for repo_dir in sorted((self._root / "worktrees").glob("*")):
            if not repo_dir.is_dir():
                continue
            for d in sorted(repo_dir.iterdir()):
                if d.is_dir() and not d.is_symlink():
                    out.append((str(d), _last_touch(d, depth=1)))
        return out

    def dirty(self, path: str) -> bool:
        """Uncommitted or untracked work (ignored files do not count). Unreadable counts as dirty."""
        try:
            return bool(self._run(["git", "status", "--porcelain"], cwd=path).strip())
        except (CommandFailed, subprocess.TimeoutExpired, OSError):
            return True

    def sweep_foreign(self, root: str, pr_states: dict[str, str], now_ts: float,
                      idle_s: float, ignore_deleted=(), base_branch=None) -> list[tuple[str, str]]:
        """Remove other tools' worktrees under `root` (Claude Code sessions) that are finished:
        clean, idle for `idle_s`, not locked, and HEAD in the configured or remote default branch, or the
        branch's PR merged / closed. Never forced; the branch goes only if git calls it merged
        (`branch -d`). A deletion (` D`) of a path in `ignore_deleted` alone does not count as
        work: that file is restored from git before the plain remove. Returns (path, reason) of
        each one removed; one failure skips only it."""
        removed = []
        base = Path(root).expanduser()
        if not base.is_dir():
            return removed
        for d in sorted(p for p in base.iterdir() if p.is_dir() and not p.is_symlink()):
            try:
                reason = self._finished_foreign(str(d), pr_states, now_ts, idle_s,
                                                set(ignore_deleted), base_branch)
                if reason is None:
                    continue
                main, branch, restore = reason[1], reason[2], reason[3]
                if restore:
                    self._run(["git", "checkout", "--", *restore], cwd=str(d))
                self._run(["git", "worktree", "remove", str(d)], cwd=main)
                removed.append((str(d), reason[0]))
                if branch:
                    try:
                        self._run(["git", "branch", "-d", branch], cwd=main)
                    except CommandFailed:
                        pass        # not merged as git sees it (squash): the branch stays
            except (CommandFailed, subprocess.TimeoutExpired, OSError) as e:
                log.warning("session worktree not removed: %s (%s)", d, repr(e)[:300])
        return removed

    def _finished_foreign(self, path: str, pr_states, now_ts, idle_s, ignore_deleted, base_branch):
        """(reason, main checkout, branch, deleted files to restore) when it may go, else None."""
        try:
            gitdir = self._run(["git", "rev-parse", "--absolute-git-dir"], cwd=path).strip()
            common = self._run(["git", "rev-parse", "--path-format=absolute",
                                "--git-common-dir"], cwd=path).strip()
        except CommandFailed:
            return None                           # not a git worktree: not ours to judge
        if gitdir == common or (Path(gitdir) / "locked").exists():
            return None                           # a main checkout, or locked by its session
        # git activity (commit, checkout) shows in HEAD and its log; not in the index, which a
        # mere `git status` rewrites.
        git_touch = max((_last_touch(Path(gitdir) / f, depth=0) for f in ("HEAD", "logs/HEAD")),
                        default=0.0)
        if git_touch > now_ts - idle_s or _recently_touched(Path(path), now_ts - idle_s):
            return None
        restore = self._only_ignored_deletions(path, ignore_deleted)
        if restore is None:
            return None
        branch = self._run(["git", "branch", "--show-current"], cwd=path).strip()
        main = str(Path(common).parent)
        refs = (f"origin/{base_branch}",) if base_branch else ("origin/HEAD", "origin/main")
        for ref in refs:
            try:
                self._run(["git", "merge-base", "--is-ancestor", "HEAD", ref], cwd=path)
                return f"HEAD is in {ref}", main, branch, restore
            except CommandFailed:
                continue
        state = pr_states.get(branch) if branch else None
        if state in ("MERGED", "CLOSED"):
            return f"PR of {branch} is {state}", main, branch, restore
        return None

    def _only_ignored_deletions(self, path: str, ignore_deleted) -> list[str] | None:
        """The listed deleted files when they are the worktree's only change ([] when clean);
        None when there is any other change (or status cannot be read)."""
        try:
            out = self._run(["git", "status", "--porcelain"], cwd=path)
        except (CommandFailed, subprocess.TimeoutExpired, OSError):
            return None
        restore = []
        for line in out.splitlines():
            if not line.strip():
                continue
            if line[:2] == " D" and line[3:] in ignore_deleted:
                restore.append(line[3:])
            else:
                return None
        return restore

    def diff(self, path: str, base: str) -> str:
        return self._run(["git", "diff", f"origin/{base}...HEAD"], cwd=path)

    REVIEW_DIR = ".paw-review"

    def write_diff(self, path: str, base: str, paths: list[str] | None = None) -> str:
        """The diff against the base, written to a file inside the worktree for paw-review (it has
        file tools only, and a task body holding the diff is too large to read back). The
        directory is in the clone's info/exclude, so seal() never commits it and dirty() never
        counts it."""
        common = Path(self._run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                cwd=path).strip())
        exclude = common / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lines = exclude.read_text().splitlines() if exclude.exists() else []
        if f"/{self.REVIEW_DIR}/" not in lines:
            exclude.write_text("\n".join([*lines, f"/{self.REVIEW_DIR}/"]) + "\n")
        out = Path(path) / self.REVIEW_DIR / "diff.patch"
        out.parent.mkdir(exist_ok=True)
        patch = (self.diff(path, base) if paths is None else self._run(
            ["git", "--literal-pathspecs", "diff", f"origin/{base}...HEAD", "--", *paths], cwd=path
        ) if paths else "")
        out.write_text(patch)
        return str(out)

    def sync_base(self, path: str, base: str) -> str:
        """Merge the latest base into the worktree branch: "merged", "current" or "conflict"
        (a conflicting merge is aborted, leaving the branch as it was)."""
        repo = self._repo_of.get(path) or self._repo_for(path)
        self._fetched.discard((self.clone_dir(repo), base))
        self._ensure_clone(repo, base)
        before = self._run(["git", "rev-parse", "HEAD"], cwd=path).strip()
        try:
            self._run(["git", "-c", "user.name=paw", "-c", "user.email=paw@localhost", "merge",
                       "--no-edit", f"origin/{base}"], cwd=path)
        except CommandFailed:
            self._run(["git", "merge", "--abort"], cwd=path)
            return "conflict"
        self._renumber_migrations(path, base, self._migrations.get(repo) or [])
        return "current" if self._run(["git", "rev-parse", "HEAD"], cwd=path).strip() == before \
            else "merged"

    def adopt_remote(self, path: str, branch: str, lease: str) -> tuple[str, str]:
        """Adopt new remote commits into the worktree when the remote and local histories allow it."""
        self._run(["git", "fetch", "-q", "origin",
                   f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], cwd=path)
        try:
            remote = self._run(["git", "rev-parse", "--verify", "-q", f"origin/{branch}"],
                               cwd=path).strip()
        except CommandFailed:
            return "missing", ""
        if remote == lease:
            return "same", remote
        if not self._is_ancestor(path, lease, remote):
            return "diverged", remote
        if not self._is_ancestor(path, lease, "HEAD"):
            return "rewritten", remote
        if self.dirty(path):
            return "dirty", remote
        try:
            self._run(["git", "-c", "user.name=paw", "-c", "user.email=paw@localhost", "merge",
                       "--no-edit", "-m", f"paw: merge commits others pushed onto {branch}",
                       remote], cwd=path)
        except CommandFailed as e:
            log.warning("merge of the remote branch head conflicts; left to the owner",
                        extra={"branch": branch, "remote": remote, "error": repr(e)[:300]})
            try:
                self._run(["git", "merge", "--abort"], cwd=path)
            except CommandFailed as abort:
                log.warning("merge --abort failed", extra={"path": path, "error": repr(abort)})
            return "conflict", remote
        return "merged", remote

    def _is_ancestor(self, path: str, older: str, newer: str) -> bool:
        try:
            self._run(["git", "merge-base", "--is-ancestor", older, newer], cwd=path)
            return True
        except CommandFailed:
            return False

    def migration_collisions(self, path: str, base: str) -> list[str]:
        """Report migration numbers added on this branch that the latest base uses for different files."""
        repo = self._repo_of.get(path) or self._repo_for(path)
        dirs = self._migrations.get(repo) or []
        if not dirs:
            return []
        self._fetched.discard((self.clone_dir(repo), base))
        self._ensure_clone(repo, base)
        return sorted({Path(f).name for f in self._taken_by_base(path, base, dirs)})

    def _taken_by_base(self, path: str, base: str, dirs: list[str]) -> list[str]:
        added = [f for f in self._run(["git", "diff", "--name-only", "--diff-filter=A",
                                       f"origin/{base}...HEAD", "--", *dirs], cwd=path).split()]
        on_base = [f for f in self._run(["git", "ls-tree", "-r", "--name-only", f"origin/{base}",
                                         "--", *dirs], cwd=path).split()]
        num = re.compile(r"^(\d+)_(.+)$")
        taken = {}
        for f in on_base:
            if (m := num.match(Path(f).name)):
                taken.setdefault(m.group(1), set()).add(m.group(2))
        return [f for f in added if (m := num.match(Path(f).name))
                and m.group(2) not in taken.get(m.group(1), {m.group(2)})]

    def _renumber_migrations(self, path: str, base: str, dirs: list[str]) -> None:
        """After syncing the base, assign unused numbers to branch-only migrations with collisions."""
        if not dirs:
            return
        added = [f for f in self._run(["git", "diff", "--name-only", "--diff-filter=A",
                                       f"origin/{base}...HEAD", "--", *dirs], cwd=path).split()]
        on_base = [f for f in self._run(["git", "ls-tree", "-r", "--name-only", f"origin/{base}",
                                         "--", *dirs], cwd=path).split()]
        num = re.compile(r"^(\d+)_(.+)$")
        taken = {}
        for f in on_base:
            if (m := num.match(Path(f).name)):
                taken.setdefault(m.group(1), set()).add(m.group(2))
        everything = {int(n) for n in taken}
        for d in dirs:
            for f in (Path(path) / d).glob("*"):
                if (m := num.match(f.name)):
                    everything.add(int(m.group(1)))
        moves = {}
        for f in added:
            m = num.match(Path(f).name)
            if not m or m.group(2) in taken.get(m.group(1), {m.group(2)}) or Path(f).name in moves:
                continue
            nxt = max(everything) + 1
            everything.add(nxt)
            moves[Path(f).name] = (m.group(1), f"{nxt:0{len(m.group(1))}d}", m.group(2))
        if not moves:
            return
        changed = self._run(["git", "diff", "--name-only", f"origin/{base}...HEAD"], cwd=path).split()
        for name, (old, new, stem) in moves.items():
            new_name = f"{new}_{stem}"
            for d in dirs:
                if (Path(path) / d / name).exists():
                    self._run(["git", "mv", f"{d}/{name}", f"{d}/{new_name}"], cwd=path)
            for rel in changed + [f"{d}/{new_name}" for d in dirs]:
                f = Path(path) / rel
                if not f.is_file():
                    continue
                text = f.read_text(errors="replace")
                if name not in text and not rel.endswith(new_name):
                    continue
                text = text.replace(name, new_name)
                text = re.sub(rf"(?<!\d){old}(?!\d)", new, text)
                f.write_text(text)
            log.warning("renumbered migration %s -> %s (the base took %s)", name, new_name, old)
        self._run(["git", "add", "-A"], cwd=path)
        self._run(["git", "-c", "user.name=paw", "-c", "user.email=paw@localhost", "commit", "-q",
                   "-m", "paw: renumber migrations the base took ("
                   + ", ".join(f"{o}->{n}" for o, n, _ in moves.values()) + ")"], cwd=path)

    def catch_up(self, path: str, base: str) -> str:
        """Bring a resumed job's worktree up to the latest base: "reset" (no commits of its own:
        it starts over from the base), "merged" / "current" (sync_base), "conflict" (merge
        aborted, branch unchanged) or "dirty" (uncommitted work: left as it is). The clone's own
        detached HEAD moves to the base too, so nothing reads a months-old checkout."""
        if self.dirty(path):
            return "dirty"
        result = self.sync_base(path, base)       # fetches the base first
        clone = self.clone_dir(self._repo_of.get(path) or self._repo_for(path))
        try:
            self._run(["git", "checkout", "-q", "--detach", f"origin/{base}"], cwd=clone)
        except (CommandFailed, subprocess.TimeoutExpired) as e:
            log.warning("base clone left on its old HEAD: %s (%s)", clone, repr(e)[:300])
        if result == "conflict":
            return result
        ahead = self._run(["git", "rev-list", "--count", "--no-merges", f"origin/{base}..HEAD"],
                          cwd=path).strip()
        if ahead == "0":
            self._run(["git", "reset", "-q", "--hard", f"origin/{base}"], cwd=path)
            return "reset"
        return result

    def revert(self, path: str, sha: str, message: str) -> bool:
        """Commit `git revert` of one (squash) merge commit; False, leaving nothing, on a conflict."""
        # A merge commit (not a squash) is reverted against its first parent, the base.
        merge = len(self._run(["git", "rev-list", "--parents", "-n1", sha], cwd=path).split()) > 2
        try:
            self._run(["git", "-c", "user.name=paw", "-c", "user.email=paw@localhost", "revert",
                       "--no-edit", *(["-m", "1"] if merge else []), sha], cwd=path)
        except CommandFailed:
            self._run(["git", "revert", "--abort"], cwd=path)
            return False
        self._run(["git", "-c", "user.name=paw", "-c", "user.email=paw@localhost", "commit",
                   "--amend", "-qm", message], cwd=path)
        return True

    def hook(self, path: str, cmd: list[str]) -> tuple[bool, str]:
        if self.execution:
            return False, "move this legacy host hook to isolated local_checks"
        try:
            return True, self._run(cmd, cwd=path)
        except CommandFailed as e:
            return False, str(e)

    def run_tests(self, path: str, *, suppress_bytecode=False) -> tuple[bool, str]:
        if self.execution:
            return False, "isolated workspaces must use test_step"
        cmd = self._tests[self._repo_of.get(path) or self._repo_for(path)]
        try:
            options = {"env": {"PYTHONDONTWRITEBYTECODE": "1"}} if suppress_bytecode else {}
            return True, self._run(cmd, cwd=path, **options)
        except CommandFailed as e:
            return False, str(e)

    def execute_step(self, scope, path, argv, priority, *, timeout=120, cwd="."):
        settings = self._execution_repos.get(self._repo_of.get(path) or self._repo_for(path), {})
        if not self.execution:
            ok, output = self.hook(path, argv)
            return ("passed" if ok else "failed"), output
        return self.execution.execute(scope, path, argv, Task(
            priority=priority, timeout=timeout, memory_mb=settings.get("execution_memory_mb", 512),
            cpu_millis=settings.get("execution_cpu_millis", 500),
            allow_offhost=settings.get("allow_offhost_execution") is True,
        ), cwd=cwd)

    def test_step(self, scope, path, priority):
        repository = self._repo_of.get(path) or self._repo_for(path)
        timeout = self._execution_repos.get(repository, {}).get("test_timeout", 120)
        return self.execute_step(scope, path, self._tests[repository], priority, timeout=timeout)

    def checks(self, path: str, base: str, only: list[dict] | None = None, *,
               scope: str | None = None, priority: int = 0) -> tuple[str, str]:
        """The repo's CI checks on the worktree's HEAD: ("passed" | "failed" | "unavailable", log),
        or ("pending", "") while the background run started here is still going. With `only`,
        those checks run instead (e.g. a PR check that failed on GitHub, before the next push)."""
        cfg = self._checks.get(self._repo_of.get(path) or self._repo_for(path))
        if only is not None:
            # A rerun of the checks that failed on GitHub: pr-ci itself is not replayed again.
            cfg = {k: v for k, v in {**(cfg or {}), "checks": only}.items() if k != "pr_light"}
        if not cfg or not cfg.get("checks"):
            return "passed", ""
        if self.execution:
            from paw.adapters.ci_checks import select

            if cfg.get("pr_light") or any(c.get("node_modules") or c.get("env") for c in cfg["checks"]):
                return "unavailable", "isolated checks need preinstalled dependencies and no host environment overrides"
            paths = self.changed_paths(path, base, include_renamed_source=True)
            available = [name for name in paths if (Path(path) / name).is_file()]
            selected = select(cfg["checks"], paths, available, f"origin/{base}")
            logs = []
            for check in selected:
                status, text = self.execute_step(scope or f"worktree:{path}", path, check["argv"], priority,
                                                 timeout=check["timeout"], cwd=check["cwd"])
                if status != "passed":
                    return status, f"{check['name']}: {text}"
                logs.append(text)
            return "passed", "\n".join(logs)
        conf = json.dumps(cfg, sort_keys=True)
        head = self._run(["git", "rev-parse", "HEAD"], cwd=path).strip()
        key = f"{head}-{hashlib.sha256(conf.encode()).hexdigest()[:8]}"
        d = self._checks_dir(path)
        if not (d / f"{key}.json").exists() and not self._started(d / f"{key}.pid"):
            cap = int(cfg.get("max_concurrent") or DEFAULT_HEAVY_MAX)
            if self._running("checks") + self._running("local-ci") >= cap:
                return "pending", ""                 # waits its turn; "pending" never passes a gate
        return self._background(d, key, [
            "--worktree", path, "--base", f"origin/{base}", "--home", str(self._root),
            "--config", conf])

    def local_ci(self, path: str, sha: str, run: str) -> tuple[str, str]:
        """The repo's own local-ci on the worktree at the PR head `sha`, once per `run` id:
        "pending" | "queued" (the cap on concurrent runs is reached; not started) | "passed" |
        "failed" | "conflict" | "unavailable", with its log."""
        if self.execution:
            return "unavailable", "configure an isolated execution backend or a protected GitHub workflow"
        cfg = self._local_ci.get(self._repo_of.get(path) or self._repo_for(path))
        if not cfg:
            return "unavailable", "no local_ci configured for this repo"
        d = self._checks_dir(path, "local-ci")
        if not (d / f"{run}.json").exists() and not self._started(d / f"{run}.pid"):
            cap = int(cfg.get("max_concurrent") or DEFAULT_LOCAL_CI_MAX)
            busy = self._running("local-ci")
            if busy >= cap:
                return "queued", f"{busy} local-ci runs already going (max_concurrent {cap})"
        return self._background(d, run, ["--mode", "local-ci", "--worktree", path, "--sha", sha,
                                          "--home", str(self._root),
                                          "--config", json.dumps(cfg, sort_keys=True)])

    def workflows(self, path: str, ref: str | None = None) -> dict[str, dict]:
        return read_workflows(path, ref)

    def _running(self, kind: str) -> int:
        return sum(1 for p in (self._root / kind).glob("*/*/*.pid")
                   if not p.with_suffix(".json").exists() and self._started(p))

    @staticmethod
    def _started(pid: Path) -> bool:
        return pid.exists() and _alive(pid.read_text().strip())

    def _background(self, d: Path, key: str, args: list[str]) -> tuple[str, str]:
        """Start `python -m paw.adapters.ci_checks` once per key; read its result file back."""
        result, pid = d / f"{key}.json", d / f"{key}.pid"
        if result.exists():
            r = json.loads(result.read_text())
            if not _only_timed_out(r) or not _take_rerun(d / f"{key}.reruns"):
                return r["status"], r["log"]
            result.unlink()                          # load, not the change: run the same commit again
            pid.unlink(missing_ok=True)
        if self._started(pid):
            return "pending", ""
        d.mkdir(parents=True, exist_ok=True)
        started = self._spawn([sys.executable, "-m", "paw.adapters.ci_checks", *args,
                               "--out", str(result)], d / f"{key}.log")
        pid.write_text(str(started or ""))
        if result.exists():
            r = json.loads(result.read_text())
            return r["status"], r["log"]
        return "pending", ""

    def _checks_dir(self, path: str, kind: str = "checks") -> Path:
        return self._root / kind / Path(path).parent.name / Path(path).name

    def _repo_for(self, path: str) -> str:
        name = Path(path).parent.name
        return name.replace("__", "/", 1)


# A result that failed only because checks hit their timeout is run again on the same commit, this
# Bound the local CI wait and keep diagnostics for failures.
TIMEOUT_RERUNS = 2


def _only_timed_out(r: dict) -> bool:
    failed = [c for c in r.get("checks") or [] if not c.get("ok")]
    light_failed = (r.get("pr_light") or {}).get("status") == "failed"
    return r.get("status") == "failed" and bool(failed) and not light_failed \
        and all(c.get("timed_out") for c in failed)


def _take_rerun(counter: Path) -> bool:
    n = int(counter.read_text() or 0) if counter.exists() else 0
    if n >= TIMEOUT_RERUNS:
        return False
    counter.write_text(str(n + 1))
    return True


_WF_DIR = ".github/workflows"
_REF_WORKFLOWS: dict[str, dict[str, dict]] = {}     # commit sha -> its workflows (immutable)


def _parse_workflow(rel: str, text: str) -> tuple[str, dict] | None:
    """(key, workflow): GitHub names a run by the workflow's `name:`, or by its path without one."""
    import yaml
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    try:
        wf = yaml.load(text, Loader=loader)  # a safe loader
    except yaml.YAMLError:
        log.warning("workflow file not readable: %s", rel)
        return None
    if not isinstance(wf, dict):
        return None
    wf["_path"] = rel                                 # which file: a freeze reads its push paths
    return (str(wf["name"]) if wf.get("name") else rel), wf


STALE_LOCK_S = 15 * 60          # git holds index.lock for seconds; one this old is a crashed git's


def _clear_stale_index_lock(cwd) -> None:
    """Clear a stale Git index lock after checking that no process owns it."""
    if not cwd:
        return
    dot = Path(cwd) / ".git"
    try:
        gitdir = Path(dot.read_text().split("gitdir:", 1)[1].strip()) if dot.is_file() else dot
        lock = gitdir / "index.lock"
        if lock.exists() and time.time() - lock.stat().st_mtime > STALE_LOCK_S:
            lock.unlink()
            log.warning("removed a stale git index.lock: %s", lock)
    except (OSError, IndexError):
        return


def _clearing_stale_locks(run):
    def wrapped(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git":
            _clear_stale_index_lock(kwargs.get("cwd"))
        return run(cmd, *args, **kwargs)
    return wrapped


def _git_out(path: str, *args: str) -> str | None:
    p = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True, check=False)
    return p.stdout if p.returncode == 0 else None


def _workflows_at(path: str, ref: str) -> dict[str, dict]:
    """The workflows of `ref` (e.g. origin/main) as the repo has them, not the worktree's."""
    sha = (_git_out(path, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}") or "").strip()
    if not sha:
        return {}
    if sha not in _REF_WORKFLOWS:
        out = {}
        for rel in (_git_out(path, "ls-tree", "--name-only", sha, f"{_WF_DIR}/") or "").split():
            text = _git_out(path, "show", f"{sha}:{rel}") if rel.endswith((".yml", ".yaml")) else None
            if text and (got := _parse_workflow(rel, text)):
                out[got[0]] = got[1]
        _REF_WORKFLOWS[sha] = out
    return dict(_REF_WORKFLOWS[sha])


def read_workflows(path: str, ref: str | None = None) -> dict[str, dict]:
    """GitHub workflows by the name their checks carry: the worktree's files, or `ref`'s (an
    unreadable file is skipped; an unknown ref or a missing worktree gives {})."""
    if not path:
        return {}
    if ref is not None:
        return _workflows_at(path, ref) if Path(path).is_dir() else {}
    out = {}
    for f in sorted((Path(path) / _WF_DIR).glob("*.y*ml")):
        try:
            text = f.read_text()
        except OSError:
            log.warning("workflow file not readable: %s", f)
            continue
        if got := _parse_workflow(f"{_WF_DIR}/{f.name}", text):
            out[got[0]] = got[1]
    return out


def _spawn_detached(argv: list[str], log: Path) -> int:
    """Outlives the tick that starts it; the result file is the only thing read back."""
    with open(log, "w") as out:
        return subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                **detached()).pid


def _alive(pid: str) -> bool:
    if not pid.isdigit():
        return True               # started by a stand-in that returns no pid; never re-spawned
    return pid_alive(int(pid))


_SKIP_WALK = {"node_modules", ".git"}


def _last_touch(d: Path, depth: int) -> float:
    """Newest mtime of `d` and of what lies within `depth` levels below it."""
    try:
        newest = d.stat().st_mtime
    except OSError:
        return 0.0
    if depth <= 0:
        return newest
    try:
        children = list(d.iterdir())
    except OSError:
        return newest
    for c in children:
        try:
            newest = max(newest, _last_touch(c, depth - 1) if c.is_dir() and not c.is_symlink()
                         else c.lstat().st_mtime)
        except OSError:
            continue
    return newest


def _recently_touched(d: Path, since: float) -> bool:
    """Any file (outside node_modules and .git) modified after `since`; stops at the first."""
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if x not in _SKIP_WALK]
        for name in files:
            try:
                if os.lstat(os.path.join(root, name)).st_mtime > since:
                    return True
            except OSError:
                continue
    return False
