"""Select PAW test files from the checkout diff without importing the code under test."""

import argparse
import ast
from collections import defaultdict
from importlib.util import resolve_name
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
# Only these tests have been designated for the Windows/Linux matrix.
PORTABLE = {
    "tests/test_ci_diff.py", "tests/test_release.py", "tests/test_starter.py",
    "tests/test_paw_handoff_beginner.py", "tests/test_paw_handoff_unit_9_23.py",
}


def changed(root, base):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    commit = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip().decode()
    paths = git("diff", "--no-renames", "--name-only", "-z", commit, "--")
    paths += git("ls-files", "--others", "--exclude-standard", "-z")
    return {os.fsdecode(p) for p in paths.split(b"\0") if p}


def module(path):
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def imports(path, tree):
    package = module(path) if path.endswith("/__init__.py") else module(path).rpartition(".")[0]
    loaders = {"__import__"}
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            calls.append(node)
        if isinstance(node, ast.Import):
            yield from (item.name for item in node.names)
        if isinstance(node, ast.ImportFrom):
            if node.module == "importlib" and not node.level:
                loaders.update(item.asname or item.name for item in node.names if item.name == "import_module")
            name = resolve_name("." * node.level + (node.module or ""), package)
            yield name
            for item in node.names:
                yield name + "." + item.name

    # Collect literal dynamic imports without importing or evaluating test code.
    for call in calls:
        func = call.func
        if not ((isinstance(func, ast.Name) and func.id in loaders) or
                (isinstance(func, ast.Attribute) and func.attr == "import_module")):
            continue
        args = dict(zip(("name", "package"), call.args))
        args.update({kw.arg: kw.value for kw in call.keywords})
        name = getattr(args.get("name"), "value", None)
        if isinstance(name, str):
            if name.startswith("."):
                anchor = getattr(args.get("package"), "value", None)
                if not isinstance(anchor, str):
                    continue
                try:
                    name = resolve_name(name, anchor)
                except ImportError:
                    continue  # An invalid relative import cannot load a module.
            yield name


def select(root, changes):
    files = {p.relative_to(root).as_posix() for folder in ("paw", "tests")
             for p in (root / folder).rglob("*.py") if p.is_file()}
    tests = {p for p in files if p.startswith("tests/") and
             (Path(p).name.startswith("test_") or p.endswith("_test.py"))}
    sources = {p for p in files | changes if p.endswith(".py")}
    names = {module(p): p for p in sources}
    names.update({module(p)[6:]: p for p in sources if p.startswith("tests/")})
    users = defaultdict(set)
    # pytest implicitly loads ancestor conftests, even with no explicit imports.
    # Include deleted fixtures by traversing the test paths rather than the disk.
    for test in tests:
        for folder in Path(test).parents:
            users[(folder / "conftest.py").as_posix()].add(test)
    for path in files:
        tree = ast.parse((root / path).read_bytes(), filename=path)
        for name in imports(path, tree):
            while name:
                if name in names:
                    users[names[name]].add(path)
                name = name.rpartition(".")[0]
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in changes:
                users[node.value].add(path)
    selected = set()
    for path in sorted(changes):
        seen, pending = set(), [path]
        while pending:
            current = pending.pop()
            if current not in seen:
                seen.add(current)
                pending.extend(users[current])
        related = seen & tests
        if path in ("ops/ci_diff.py", ".github/workflows/worker-platform.yml"):
            related.add("tests/test_ci_diff.py")
        if path.startswith(".github/ISSUE_TEMPLATE/") or path.endswith(".md") or path in {"LICENSE", "docs/notices/proxy-agent-negotiate.LICENSE",
                                                "pyproject.toml", "ops/ci-requirements.txt", "uv.lock"}:
            related.add("tests/test_release.py")
        if path in {"ops/config.local-issues.example.yaml", "ops/config.example.yaml"}:
            related.add("tests/test_starter.py")
        if not related or not related <= tests:
            raise ValueError(f"No verified test mapping for {path!r}. Add focused coverage.")
        selected.update(related)
    if not selected or selected == tests:
        raise ValueError("Empty or full-suite selection. Review the diff and test mapping.")
    return selected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.getenv("PR_BASE") or "HEAD^1")
    parser.add_argument("--portable", action="store_true")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    try:
        targets = select(ROOT, changed(ROOT, args.base))
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.portable:
        targets &= PORTABLE
    print(f"Selected {len(targets)} test files", flush=True)
    if not targets:
        raise SystemExit("No portable test mapping for this change")
    if args.list:
        for path in sorted(targets):
            print(path)
        return 0
    return subprocess.call([sys.executable, "-m", "pytest", "--", *sorted(targets)], cwd=ROOT)


if __name__ == "__main__":
    sys.exit(main())
