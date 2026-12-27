"""The repo's PR checks, run locally on a worktree.

Two kinds, both repo config. `local_checks`: a list run before paw pushes, mirroring the PR
workflows: each names the paths that trigger it (the workflow's `paths:`), the changed files it is
given (`{files}`), and the command, with `{base}` for the base ref. `local_ci`: the repo's own
local-ci command (one source of truth for the checks), run on the pushed PR head when the PR is
otherwise ready to merge; it records its result on the commit and starts CI itself.

Runs in the background (`python -m`), because a related jest run outlasts a tick; the result is a
JSON file the next tick reads.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from paw.adapters.process import detached, exclusive_lock, stop_tree

log = logging.getLogger("paw.ci_checks")

DEFAULT_TIMEOUT_S = 600
INSTALL_TIMEOUT_S = 1800
_TAIL = 3000


def _glob_re(pattern: str) -> re.Pattern:
    """GitHub's `paths:` rule: `*` stays in one directory, `**` crosses them, `**/` may be empty."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def matches(path: str, globs: list[str]) -> bool:
    return any(_glob_re(g).match(path) for g in globs)


def _files(check: dict, amr: list[str]) -> list[str]:
    keep = [f for f in amr if re.search(check["files"], f)]
    if check.get("exclude"):
        keep = [f for f in keep if not re.search(check["exclude"], f)]
    strip = check.get("strip", "")
    return [f[len(strip):] if strip and f.startswith(strip) else f for f in keep]


def select(checks: list[dict], changed: list[str], amr: list[str], base: str) -> list[dict]:
    """The checks this change triggers, with their argv filled in. `changed` holds every touched
    path (deleted ones too) for the trigger; `amr` the files still present, for `{files}`."""
    out = []
    for c in checks:
        if c.get("paths") and not any(matches(p, c["paths"]) for p in changed):
            continue
        files = _files(c, amr) if c.get("files") else []
        if c.get("files") and not files:
            continue
        argv = []
        for a in c["cmd"]:
            argv += files if a == "{files}" else [a.replace("{base}", base)]
        out.append({"name": c["name"], "argv": argv, "cwd": c.get("cwd", "."),
                    "node_modules": c.get("node_modules", []),
                    "timeout": c.get("timeout", DEFAULT_TIMEOUT_S),
                    "env": {k: str(v).replace("{base}", base) for k, v in (c.get("env") or {}).items()}})
    return out


def _git_names(wt: str, *args: str) -> list[str]:
    out = subprocess.run(["git", "diff", "--name-only", *args], cwd=wt, capture_output=True,
                         text=True, check=True).stdout
    return [p for p in out.splitlines() if p]


def _shared_install(wt: Path, d: str, home: Path, install: list[str]) -> Path:
    """One install per lockfile, shared by every worktree (a frontend install is ~2 GB)."""
    src = wt / d
    h = hashlib.sha256()
    for name in ("package.json", "yarn.lock", ".yarnrc.yml"):
        if (src / name).exists():
            h.update(name.encode() + (src / name).read_bytes())
    # No "node_modules" above the install: transform rules like `node_modules/(?!pkg)` would
    # then skip packages that must be transformed (CRA jest on @fluentui ESM).
    dest = home / "deps" / f"{d.replace('/', '_')}-{h.hexdigest()[:16]}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(dest.with_suffix(".lock")):
        if not (dest / ".paw-installed").exists():
            shutil.rmtree(dest, ignore_errors=True)
            dest.mkdir()
            for name in ("package.json", "yarn.lock", ".yarnrc.yml"):
                if (src / name).exists():
                    shutil.copy2(src / name, dest / name)
            subprocess.run(install, cwd=dest, capture_output=True, text=True, check=True,
                           timeout=INSTALL_TIMEOUT_S)
            (dest / ".paw-installed").write_text(time.ctime())
    return dest / "node_modules"


_CACHE_DIRS = {".vite", ".cache"}


def _only_caches(target: Path) -> bool:
    if target.is_symlink() or not target.is_dir():
        return False
    names = {p.name for p in target.iterdir()}
    return bool(names) and names <= _CACHE_DIRS


def _link_node_modules(wt: Path, dirs: set[str], home: Path, install: list[str]) -> list[Path]:
    """Share dependency installs and track temporary links so they can be removed after the run."""
    made = []
    for d in sorted(dirs):
        target = wt / d / "node_modules"
        if _only_caches(target):
            shutil.rmtree(target)                    # left by a test run (.vite / .cache), not an install
        if target.is_symlink():
            shared = _shared_install(wt, d, home, install)
            if target.resolve() != shared.resolve():
                target.unlink()
                target.symlink_to(shared, target_is_directory=True)
            continue
        if target.exists():
            continue
        target.symlink_to(_shared_install(wt, d, home, install), target_is_directory=True)
        made.append(target)
    return made


TIMED_OUT = "timed out after"
# node_modules is a link to one shared install: node must resolve from the link, or module-alias
# takes the install as the app root and `@utils/...` fails in CLI scripts.
_NODE_ENV = {"NODE_PRESERVE_SYMLINKS": "1"}


def _run_one(wt: Path, c: dict) -> tuple[bool, str]:
    try:
        p = subprocess.run(c["argv"], cwd=wt / c["cwd"], capture_output=True, text=True,
                           timeout=c["timeout"], stdin=subprocess.DEVNULL,
                           env={**os.environ, "TZ": "UTC", **_NODE_ENV, **(c.get("env") or {})})
    except subprocess.TimeoutExpired:
        return False, f"{TIMED_OUT} {c['timeout']} s"
    except OSError as e:
        return False, f"could not start: {e}"
    out = p.stdout + p.stderr
    return p.returncode == 0, out


# Preserve useful error lines even when a check emits a long log.
_FAILURE_LINE = re.compile(
    r"(✗|✕|^\s*FAIL\b|\[FAIL\]|^(\d+[:-])?\s*● (?!Console\b)|^(Tests|Test Suites):|"
    r"^\s*\d+:\d+\s+(error|warning)\s|✖ \d+ problem|ESLint found|error TS\d+|"
    r"^\s*(E|ERROR)\s{1,2}\S|Traceback|AssertionError|blocking\)|timed out after)")
_NOISE = re.compile(r"\]\[(ERROR|WARN|INFO|DEBUG)\]\[|console\.(log|error|warn|info)")
_MAX_FAILURE_LINES = 25


def failure_indices(lines: list[str]):
    return (i for i, line in enumerate(lines) if _FAILURE_LINE.search(line) and not _NOISE.search(line))


def _failure_lines(out: str) -> list[str]:
    lines = out.splitlines()
    return [lines[i].strip()[:300] for i in failure_indices(lines)][:_MAX_FAILURE_LINES]


def _summary(bad: list[dict]) -> str:
    """Put a named summary of each failed check at the beginning of the combined log."""
    parts = ["## Failed checks (summary)"]
    for r in bad:
        lines = r.get("failure_lines") or ["(no failure line found; see its output below)"]
        parts.append(f"### {r['name']}\n" + "\n".join(lines))
    return "\n".join(parts)


def run(worktree: str, base: str, cfg: dict, home: Path) -> dict:
    wt = Path(worktree)
    changed = _git_names(worktree, "--no-renames", f"{base}...HEAD")
    amr = _git_names(worktree, "--diff-filter=AMR", f"{base}...HEAD")
    chosen = select(cfg.get("checks") or [], changed, amr, base)
    results, made = [], []
    install = cfg.get("install") or ["yarn", "install", "--frozen-lockfile", "--ignore-engines"]
    try:
        made = _link_node_modules(wt, {d for c in chosen for d in c["node_modules"]}, Path(home),
                                  install)
        for c in chosen:
            started = time.monotonic()
            ok, out = _run_one(wt, c)
            results.append({"name": c["name"], "ok": ok, "secs": round(time.monotonic() - started, 1),
                            "timed_out": not ok and out.startswith(TIMED_OUT),
                            "output": out[-_TAIL:],
                            "failure_lines": [] if ok else _failure_lines(out)})
    except (subprocess.SubprocessError, OSError) as e:
        # Not the change's fault: the push goes ahead and CI stays the authority.
        return {"status": "unavailable", "log": f"node_modules install failed: {e}"[-_TAIL:],
                "checks": []}
    finally:
        for m in made:
            m.unlink()
    bad = [r for r in results if not r["ok"]]
    log = "\n\n".join(f"## {r['name']} (CI check run locally) failed\n{r['output']}" for r in bad)
    if bad:
        log = _summary(bad) + "\n\n" + log
    light = _pr_light(wt, base, cfg, Path(home), {c["name"] for c in cfg.get("checks") or []})
    if light and light["status"] == "failed":
        log = "\n\n".join(x for x in (log, light["log"]) if x)
    return {"status": "failed" if bad or (light and light["status"] == "failed") else "passed",
            "log": log, "checks": [{k: r[k] for k in ("name", "ok", "secs")} | ({"timed_out": True} if r["timed_out"] else {})
                       for r in results],
            "pr_light": light and {k: light[k] for k in ("status", "ran", "skipped")}}


def _pr_light(wt: Path, base: str, cfg: dict, home: Path, names: set[str]) -> dict | None:
    """Replay configured workflow checks while excluding checks that already ran locally."""
    spec = cfg.get("pr_light")
    if not spec:
        return None
    import yaml
    from paw.adapters import pr_light
    try:
        shown = subprocess.run(["git", "show", f"{base}:{spec['workflow']}"], cwd=wt,
                               capture_output=True, text=True)
    except OSError as e:
        log.warning("pr light checks: worktree %s not readable", wt, exc_info=True)
        return {"status": "unavailable", "log": repr(e)[-500:], "ran": [], "skipped": []}
    if shown.returncode != 0:
        return {"status": "unavailable", "log": shown.stderr[-500:], "ran": [], "skipped": []}
    wf = yaml.safe_load(shown.stdout) or {}
    groups = {m[1] for s in ((wf.get("jobs") or {}).get(spec.get("job", "ci")) or {}).get("steps") or []
              for m in [pr_light._GROUP.match(str(s.get("name") or ""))] if m}
    already = {g for g in groups if any(n == g or n.startswith(f"{g} ") for n in names)}
    made = []
    try:
        made = _link_node_modules(wt, set(spec.get("node_modules") or []), home,
                                  cfg.get("install") or ["yarn", "install", "--frozen-lockfile",
                                                         "--ignore-engines"])
        return pr_light.run(wf, wt, base, spec.get("repo", ""), already=already,
                            job=spec.get("job", "ci"),
                            budget_s=float(spec.get("budget_s", pr_light.BUDGET_S)),
                            step_timeout_s=int(spec.get("step_timeout_s", pr_light.STEP_TIMEOUT_S)))
    except (subprocess.SubprocessError, OSError) as e:
        log.warning("pr light checks could not run; CI stays the authority", exc_info=True)
        return {"status": "unavailable", "log": repr(e)[-500:], "ran": [], "skipped": []}
    finally:
        for m in made:
            m.unlink()


LOCAL_CI_TIMEOUT_S = 5400
_FAILED_GROUP = re.compile(r"^\[local-ci\] \S+: FAILED.*$", re.M)


_GROUP_END = re.compile(r"^\[local-ci\] \S+: (?:ok|FAILED)\b.*$", re.M)
_SECTION_TAIL = 1500


def _failed_sections(out: str) -> str:
    """Keep a separate output tail for each failed group."""
    parts, start = [], 0
    for m in _GROUP_END.finditer(out):
        if "FAILED" in m.group(0):
            parts.append(f"{m.group(0)} (its output):\n{out[start:m.start()][-_SECTION_TAIL:]}\n")
        start = m.end()
    return "".join(f"{p}\n" for p in parts)


def local_ci_outcome(returncode: int, out: str) -> tuple[str, str]:
    """What local-ci's exit says: "passed", "failed" (the change fails a check), "conflict" (it
    cannot be merged with the base) or "unavailable" (local-ci could not run: not the change)."""
    if returncode == 0:
        return "passed", out[-_TAIL:]
    if "conflict します" in out:
        return "conflict", out[-_TAIL:]
    if re.search(r"local-ci = failure", out):
        failed = "\n".join(_FAILED_GROUP.findall(out))
        return "failed", f"{failed}\n\n{_failed_sections(out)}{out[-_TAIL:]}"
    return "unavailable", out[-_TAIL:]


def _run_cmd(argv: list[str], cwd: Path, timeout: int,
             extra_env: dict | None = None) -> tuple[int | None, str]:
    """None on timeout; the whole process group goes (local-ci starts jest / postgres children)."""
    # postgres on macOS will not start without LANG / LC_ALL
    # Use UTC to match CI.
    env = {"LANG": "en_US.UTF-8", **os.environ, "TZ": "UTC", **_NODE_ENV,
           **{k: str(v) for k, v in (extra_env or {}).items()}}
    p = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         stdin=subprocess.DEVNULL, env=env, **detached())
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        stop_tree(p)
        out, _ = p.communicate()
        return None, out or ""


def _script_from_base(wt: Path, cfg: dict, home: Path) -> tuple[list[str], Path | None]:
    """Use the configured files from the base branch for a local CI entry point."""
    spec = cfg.get("script_from")
    if not spec:
        return cfg["cmd"], None
    ref = spec.get("ref") or "origin/HEAD"
    remote, _, branch = ref.partition("/")
    subprocess.run(["git", "fetch", "--quiet", remote, branch], cwd=wt, capture_output=True,
                   text=True, timeout=120)        # best effort: an unreachable remote keeps the last fetch
    home.mkdir(parents=True, exist_ok=True)
    d = Path(tempfile.mkdtemp(prefix="local-ci-script-", dir=home))
    for f in spec["files"]:
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_bytes(subprocess.run(["git", "show", f"{ref}:{f}"], cwd=wt,
                                           capture_output=True, check=True).stdout)
    return [str(d / a) if a in spec["files"] else a for a in cfg["cmd"]], d


def _fast_forward(wt: Path, sha: str) -> str | None:
    """Fetch the current PR head and fast-forward only if it descends from the local head."""
    def git(*a):
        return subprocess.run(["git", *a], cwd=wt, capture_output=True, text=True)
    branch = git("branch", "--show-current").stdout.strip()
    if not branch or git("fetch", "-q", "origin", branch).returncode != 0:
        return None
    if git("merge", "--ff-only", "-q", sha).returncode != 0:
        log.warning("worktree %s cannot fast-forward to the PR head %s", wt, sha[:9])
        return None
    return git("rev-parse", "HEAD").stdout.strip()


def run_local_ci(worktree: str, sha: str, cfg: dict, home: Path) -> dict:
    wt = Path(worktree)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True,
                          check=True).stdout.strip()
    if head != sha:
        head = _fast_forward(wt, sha) or head
    if head != sha:
        return {"status": "unavailable", "sha": sha,
                "log": f"worktree HEAD {head} is not the PR head {sha}; not run"}
    install = cfg.get("install") or ["yarn", "install", "--frozen-lockfile", "--ignore-engines"]
    made, scripts = [], None
    try:
        made = _link_node_modules(wt, set(cfg.get("node_modules") or []), Path(home), install)
        cmd, scripts = _script_from_base(wt, cfg, Path(home))
        code, out = _run_cmd(cmd, wt, int(cfg.get("timeout") or LOCAL_CI_TIMEOUT_S), cfg.get("env"))
    except (subprocess.SubprocessError, OSError) as e:
        return {"status": "unavailable", "sha": sha, "log": f"local-ci could not start: {e}"[-_TAIL:]}
    finally:
        for m in made:
            m.unlink()
        if scripts:
            shutil.rmtree(scripts, ignore_errors=True)
    if code is None:
        return {"status": "unavailable", "sha": sha,
                "log": f"local-ci timed out after {cfg.get('timeout') or LOCAL_CI_TIMEOUT_S} s\n{out[-_TAIL:]}"}
    status, log = local_ci_outcome(code, out)
    return {"status": status, "sha": sha, "log": log}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="paw-ci-checks")
    for name in ("--worktree", "--home", "--out", "--config"):
        ap.add_argument(name, required=True)
    ap.add_argument("--base", default="")
    ap.add_argument("--sha", default="")
    ap.add_argument("--mode", choices=("checks", "local-ci"), default="checks")
    a = ap.parse_args(argv)
    try:
        if a.mode == "local-ci":
            result = run_local_ci(a.worktree, a.sha, json.loads(a.config), Path(a.home))
        else:
            result = run(a.worktree, a.base, json.loads(a.config), Path(a.home))
    except Exception as e:                       # the waiting job must get an answer either way
        result = {"status": "unavailable", "log": f"local {a.mode} crashed: {e!r}", "checks": []}
    out = Path(a.out)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False))
    tmp.replace(out)


if __name__ == "__main__":
    main(sys.argv[1:])
