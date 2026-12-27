"""Replay configured pull request workflow checks in the local worktree.

Compatible workflows label checks with `[name]` and use preparation steps to compute
their inputs. Checks requiring unsupported runner features stay on GitHub.
"""

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

log = logging.getLogger("paw.pr_light")

PREPARE = ("changed", "needs")          # ids of the steps that compute what the checks run on
SEEDED = ("pr", "merge")                # steps that resolve the PR on GitHub; their outputs are known
STEP_TIMEOUT_S = 300
BUDGET_S = 900
_TAIL = 3000
_GROUP = re.compile(r"^\[([^\]]+)\]")
_EXPR = re.compile(r"\$\{\{\s*(.*?)\s*\}\}", re.S)
_SETUP = re.compile(r"^actions/(checkout|setup-node|setup-python|cache)@")
_INSTALL = re.compile(r"\bnpm (?:install|i) -g\b|\bsudo\b|\bbrew install\b|\bapt-get\b|\bpip install\b")


class Unknown(Exception):
    """An expression needs something only GitHub has (secrets, the event, an unresolved output)."""


# --- expressions ---------------------------------------------------------------------------------

_TOKEN = re.compile(r"\s*(\(|\)|,|&&|\|\||==|!=|!|'(?:[^']|'')*'|[A-Za-z_][\w.\-]*)")


def _tokens(expr: str) -> list[str]:
    out, i = [], 0
    while i < len(expr):
        m = _TOKEN.match(expr, i)
        if not m:
            if expr[i:].strip():
                raise Unknown(f"cannot read expression: {expr!r}")
            break
        out.append(m[1])
        i = m.end()
    return out


class _Eval:
    def __init__(self, tokens: list[str], lookup):
        self.t, self.i, self.lookup = tokens, 0, lookup

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def expr(self):
        v = self.and_()
        while self.peek() == "||":
            self.take()
            r = self.and_()
            v = v if _truthy(v) else r
        return v

    def and_(self):
        v = self.unary()
        while self.peek() == "&&":
            self.take()
            r = self.unary()
            v = r if _truthy(v) else v
        return v

    def unary(self):
        if self.peek() == "!":
            self.take()
            return not _truthy(self.unary())
        return self.cmp()

    def cmp(self):
        v = self.primary()
        if self.peek() in ("==", "!="):
            op, r = self.take(), self.primary()
            same = _text(v).lower() == _text(r).lower()
            return same if op == "==" else not same
        return v

    def primary(self):
        tok = self.take()
        if tok is None:
            raise Unknown("expression ends early")
        if tok == "(":
            v = self.expr()
            self.take()
            return v
        if tok.startswith("'"):
            return tok[1:-1].replace("''", "'")
        if tok in ("true", "false"):
            return tok == "true"
        if self.peek() == "(":
            self.take()
            args = []
            while self.peek() != ")":
                args.append(self.expr())
                if self.peek() == ",":
                    self.take()
            self.take()
            return _call(tok, args)
        return self.lookup(tok)


def _call(name: str, args: list):
    if name == "cancelled" or name == "failure":
        return False
    if name in ("always", "success"):
        return True
    if name == "contains" and len(args) == 2:
        return _text(args[1]).lower() in _text(args[0]).lower()
    raise Unknown(f"function {name}()")


def _truthy(v) -> bool:
    return v not in (False, "", None, 0)


def _text(v) -> str:
    return ("true" if v else "false") if isinstance(v, bool) else str(v)


def evaluate(expr: str, lookup):
    return _Eval(_tokens(expr), lookup).expr()


# --- the replay ----------------------------------------------------------------------------------

def _git(wt: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=wt, capture_output=True, text=True,
                          check=True).stdout.strip()


def _outputs(path: Path) -> dict[str, str]:
    """GITHUB_OUTPUT / GITHUB_ENV lines: `k=v` and `k<<DELIM ... DELIM`."""
    out, lines = {}, path.read_text().splitlines() if path.exists() else []
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line and "=" not in line.split("<<", 1)[0]:
            key, delim = line.split("<<", 1)
            body, i = [], i + 1
            while i < len(lines) and lines[i] != delim:
                body.append(lines[i])
                i += 1
            out[key] = "\n".join(body)
        elif "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
        i += 1
    return out


def _job(wf: dict, name: str | None) -> dict | None:
    jobs = wf.get("jobs") or {}
    if name and name in jobs:
        return jobs[name]
    with_steps = [j for j in jobs.values() if (j or {}).get("steps")]
    return with_steps[0] if len(with_steps) == 1 else None


def run(wf: dict, worktree, base: str, repo: str, already: set[str] = frozenset(),
        job: str | None = "ci", budget_s: float = BUDGET_S, step_timeout_s: int = STEP_TIMEOUT_S,
        env: dict | None = None) -> dict:
    """{"status": "passed" | "failed" | "unavailable", "log", "ran": [group], "skipped": [(group, why)]}."""
    wt = Path(worktree)
    steps = (_job(wf, job) or {}).get("steps") or []
    base_ref = base.split("/", 1)[1] if base.startswith("origin/") else base
    head = _git(wt, "rev-parse", "HEAD")
    state: dict[str, dict] = {
        "pr": {"outcome": "success", "outputs": {"base_ref": base_ref, "head_sha": head}},
        "merge": {"outcome": "success", "outputs": {"base_sha": _git(wt, "merge-base", base, "HEAD")}},
    }
    tmp = Path(tempfile.mkdtemp(prefix="paw-pr-light-"))
    wf_env: dict[str, str] = {}
    persist: dict[str, str] = {}
    ran, skipped, failed = [], [], []
    started = time.monotonic()

    def lookup(name: str):
        parts = name.split(".")
        if parts[0] == "steps" and len(parts) >= 3:
            st = state.get(parts[1])
            if parts[2] in ("outcome", "conclusion"):
                return st["outcome"] if st else ""
            if parts[2] == "outputs" and len(parts) == 4:
                outs = (st or {}).get("outputs") or {}
                if parts[3] in outs:
                    return outs[parts[3]]
                if parts[1] in SEEDED:
                    raise Unknown(f"{name} is only known on GitHub")
                return ""
        if name == "github.repository":
            return repo
        if name == "github.base_ref":
            return base_ref
        if name == "runner.temp":
            return str(tmp)
        if parts[0] == "env" and len(parts) == 2:
            return wf_env.get(parts[1], persist.get(parts[1], ""))
        raise Unknown(f"{name} is only known on GitHub")

    def fill(value) -> str:
        return _EXPR.sub(lambda m: _text(evaluate(m[1], lookup)), str(value))

    def skip(group, why):
        if group and all(g != group for g, _ in skipped):
            skipped.append((group, why))
            log.info("pr light check [%s] skipped: %s", group, why)

    try:
        for k, v in (wf.get("env") or {}).items():
            try:
                wf_env[k] = fill(v)
            except Unknown:
                pass
        for i, step in enumerate(steps):
            name = str(step.get("name") or "")
            m = _GROUP.match(name)
            group, sid = (m[1] if m else None), step.get("id") or f"_{i}"
            if group is None and sid not in PREPARE:
                continue
            if group and group in already:
                skip(group, "paw already runs it from its own config")
                state[sid] = {"outcome": "skipped"}
                continue
            try:
                if not _truthy(evaluate(_EXPR.sub(lambda x: x[1], str(step.get("if") or "success()")),
                                        lookup)):
                    state[sid] = {"outcome": "skipped"}     # not for this change: nothing to say
                    continue
            except Unknown as e:
                skip(group, f"needs GitHub context ({e})")
                state[sid] = {"outcome": "skipped"}
                continue
            if "uses" in step:
                ok = bool(_SETUP.match(str(step["uses"])))
                state[sid] = {"outcome": "success" if ok else "skipped"}
                if not ok:
                    skip(group, f"GitHub action {str(step['uses']).split('@')[0]}")
                continue
            if group and time.monotonic() - started > budget_s:
                skip(group, f"time budget ({budget_s:.0f} s) used up")
                state[sid] = {"outcome": "skipped"}
                continue
            try:
                step_env = {k: fill(v) for k, v in (step.get("env") or {}).items()}
                script = fill(step.get("run") or "")
            except Unknown as e:
                skip(group, f"needs GitHub context ({e})")
                state[sid] = {"outcome": "skipped"}
                continue
            if step.get("shell", "bash") != "bash" or not script.strip():
                skip(group, f"shell {step.get('shell')} cannot run here")
                state[sid] = {"outcome": "skipped"}
                continue
            if _INSTALL.search(script):
                state[sid] = {"outcome": "success"}     # tools come from this machine instead
                continue
            out_file, env_file = tmp / f"out-{i}", tmp / f"env-{i}"
            proc_env = {**os.environ, **(env or {}), **wf_env, **persist, **step_env,
                        "TZ": "UTC", "CI": "true", "RUNNER_TEMP": str(tmp),
                        "GITHUB_OUTPUT": str(out_file), "GITHUB_ENV": str(env_file),
                        "GITHUB_STEP_SUMMARY": str(tmp / "summary.md"),
                        "GITHUB_REPOSITORY": repo, "GITHUB_WORKSPACE": str(wt), "GITHUB_BASE_REF": base_ref}
            cwd = wt / step["working-directory"] if step.get("working-directory") else wt
            try:
                p = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                                   cwd=cwd, env=proc_env, capture_output=True, text=True,
                                   timeout=step_timeout_s, stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                skip(group, f"timed out after {step_timeout_s} s")
                state[sid] = {"outcome": "failure"}
                continue
            outputs = _outputs(out_file)
            persist.update(_outputs(env_file))
            state[sid] = {"outcome": "success" if p.returncode == 0 else "failure", "outputs": outputs}
            text = (p.stdout + p.stderr)[-_TAIL:]
            if group is None:
                if p.returncode != 0:
                    return {"status": "unavailable", "ran": ran, "skipped": skipped,
                            "log": f"preparing step {name!r} failed:\n{text}"}
                continue
            if p.returncode == 127:
                skip(group, f"a tool it uses is not installed here: {text.strip()[-200:]}")
                continue
            if group not in ran:
                ran.append(group)
            if p.returncode != 0:
                failed.append(f"## [{group}] {name[m.end():].strip()} (workflow check run locally) "
                              f"failed\n{text}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    log.info("pr light checks: ran %s, skipped %s, failed %d", ran, [g for g, _ in skipped], len(failed))
    return {"status": "failed" if failed else "passed", "log": "\n\n".join(failed),
            "ran": ran, "skipped": skipped}
