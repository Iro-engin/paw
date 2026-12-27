"""Small, non-executable interface hints for test authors."""
import ast
import json
import re
from pathlib import Path


def interfaces(worktree, paths):
    root = Path(worktree).resolve()
    hints = {}
    for name in (paths or [])[:8]:
        if not isinstance(name, str) or not re.fullmatch(r"paw/(?:\w+/)*\w+\.py", name):
            continue
        path = root / name
        try:
            if path.resolve() != path or not path.is_file() or path.stat().st_size > 200_000:
                continue
            tree = ast.parse(path.read_bytes())
        except (OSError, ValueError, SyntaxError, RecursionError, RuntimeError):
            continue
        public = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
                args = node.args
                names = [a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]]
                public.append([node.name[:80], [a[:48] for a in names[:10]]])
        if public:
            hints[name] = public[:10]
    return hints


def mutation_evidence(feedback):
    """Decode a bounded runner report only as data inside the untrusted context."""
    header, marker, tail = feedback.rpartition("Mutation evidence: ")
    if not marker or "Mutation score must be greater than 90%" not in header:
        return feedback, None
    encoded, sep, suffix = tail.partition("\n")
    if len(encoded) > 2000:
        return feedback, None
    try:
        report = json.loads(encoded)
    except (ValueError, RecursionError):
        return feedback, None
    if not isinstance(report, dict) or not isinstance(report.get("mutations"), list):
        return feedback, None
    rows = report["mutations"]
    if len(rows) > 10 or any(not isinstance(row, dict) or type(row.get("line")) is not int
                             or not isinstance(row.get("file"), str) for row in rows):
        return feedback, None
    return (header.rstrip() + sep + suffix).strip(), report


def gap_functions(worktree, paths, feedback, *, mutations=()):
    """Bind measured line numbers to scoped source. Hints only, never coverage evidence."""
    root = Path(worktree).resolve()
    hints = {}
    for name in (paths or [])[:8]:
        if not isinstance(name, str) or not re.fullmatch(r"paw/(?:\w+/)*\w+\.py", name):
            continue
        match = re.search(r"(?<![\w./])" + re.escape(name) + r" lines=\[([0-9, ]{1,180})\]", feedback)
        numbers = {row["line"] for row in mutations
                   if row["file"] == name and row.get("status") == "survived"}
        if not match and not numbers:
            continue
        file = root / name
        try:
            if match:
                numbers.update(int(n) for n in match[1].split(","))
            if file.resolve() != file or not file.is_file() or file.stat().st_size > 200_000:
                continue
            tree = ast.parse(file.read_bytes())
        except (OSError, ValueError, SyntaxError, RecursionError, RuntimeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for n in sorted(numbers):
                    if node.lineno <= n <= node.end_lineno:
                        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                        hints.setdefault(name, {})[n] = [node.name[:80], start, node.end_lineno - start + 1]
                        if sum(map(len, hints.values())) >= 20:
                            return hints
    return hints


def constant_lines(path):
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 32000:
            return []
        tree = ast.parse(path.read_bytes())
    except (OSError, ValueError, SyntaxError, RecursionError):
        return []
    return sorted(n.lineno for n in ast.walk(tree)
                  if isinstance(n, ast.Assert) and isinstance(n.test, ast.Constant))


def preflight(root, target, request, *, draft_root=None):
    """Check generated handoff tests before paying for a separate semantic pass."""
    from paw.orchestrator import tdd

    _, marker, payload = request.rpartition("<untrusted>\n")
    if not marker:
        return None  # Old tasks still undergo the scheduler's full checks.
    try:
        data = json.loads(payload.partition("\n</untrusted>")[0])
        if not isinstance(data, dict) or "red_scope" not in data:
            return None
        tests = draft_root or root
        path = tests / target
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 32000:
            return "RED_CASES"
        source = path.read_bytes()
        try:
            # ast.parse alone accepts e.g. return outside a function.
            compile(source, target, "exec", dont_inherit=True)
        except SyntaxError as error:
            return f"RED_SYNTAX:{error.lineno or 0}"
        tree = ast.parse(source)
        scope = data["red_scope"]
        if not tdd.relevant(tests, target, scope):
            return "RED_SCOPE"
        if not tdd.cases(tests, [target], data):
            return "RED_CASES"
        missing = {name[:-3].replace("/", ".") for name in scope
                   if name.endswith(".py") and not (root / name).is_file()}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module in missing:
                return "RED_IMPORT"
            if isinstance(node, ast.Import) and any(alias.name in missing for alias in node.names):
                return "RED_IMPORT"
        from paw.orchestrator.red_static import diagnose

        return diagnose(root, tree, data)
    except (SyntaxError, ValueError, OSError, RecursionError, RuntimeError, KeyError, TypeError):
        return "RED_CASES"
