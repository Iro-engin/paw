"""Reference pytest / Coverage.py / Cosmic Ray runner for the PAW quality gate."""

import ast
import fcntl
import hashlib
import io
import itertools
import math
import json
import operator
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tokenize
import xml.etree.ElementTree as ET
from pathlib import Path


def run(argv, cwd, env=None):
    return subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def checked(argv, cwd, env=None):
    result = run(argv, cwd, env)
    if result.returncode:
        raise RuntimeError(f"{argv[0]} returned {result.returncode}\n{(result.stdout + result.stderr)[-2400:]}")
    return result.stdout


def _red_report(root, cases, code):
    """Send only case IDs and known error categories, never arbitrary pytest output."""
    messages = []
    seen = set()
    allowed = {"KeyError", "AttributeError", "ValueError", "TypeError", "NameError",
               "ModuleNotFoundError", "ImportError", "IndexError", "SyntaxError",
               "FileNotFoundError", "OperationalError", "JSONDecodeError"}
    for test in root.findall(".//testcase"):
        ids = re.findall(r"(?<![A-Za-z0-9])TC[0-9]{2,4}(?![A-Za-z0-9])",
                         test.get("name", "").upper().split("[")[0])
        if test.find("skipped") is None:
            seen.update(ids)
        for issue in test.findall("error") + test.findall("failure"):
            message = issue.get("message", "").lstrip()
            if message.startswith(("assert ", "AssertionError")) and issue.tag == "failure":
                continue
            category = message.partition(":")[0].rsplit(".", 1)[-1]
            if category not in allowed:
                category = "fixture/collection error" if issue.tag == "error" else "non-assertion failure"
            messages.append(f"{ids[0] if ids else 'collection'} {category}")
    missing = sorted(c for c in (cases or []) if re.fullmatch(r"TC[0-9]{2,4}", c) and c not in seen)
    if missing:
        messages.append("missing " + ", ".join(missing[:12]))
    if code == 0:
        messages.append("all passed: exercise the missing behavior; never force a failure")
    return messages[:12]


def assertion_failure(cwd, files, cases=None, *, diagnostics=None):
    with tempfile.TemporaryDirectory(prefix="paw-pytest-") as directory:
        report = Path(directory) / "junit.xml"
        result = run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                      "--junitxml", str(report), "--", *files], cwd,
                     {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        if not report.is_file():
            return False
        root = ET.parse(report).getroot()
        if diagnostics is not None:
            diagnostics.extend(_red_report(root, cases, result.returncode))
        if result.returncode != 1:
            return False
        failures = root.findall(".//failure")
        if cases:
            collected = set()
            failed = set()
            for test in root.findall(".//testcase"):
                if test.find("skipped") is not None:
                    continue
                ids = set(re.findall(r"(?<![A-Za-z0-9])TC[0-9]{2,4}(?![A-Za-z0-9])",
                                     test.get("name", "").upper().split("[")[0]))
                collected.update(ids)
                if test.find("failure") is not None:
                    failed.update(ids)
            if not set(cases) <= collected or not failed.intersection(cases):
                return False
        # pytest records exceptions raised in test bodies as failures too.
        return bool(failures) and not root.findall(".//error") and all(
            failure.get("message", "").lstrip().startswith(("assert ", "AssertionError"))
            for failure in failures
        )



def mutant_detected(cwd, baseline, *, diagnostics=None):
    """Run in a fresh child. Only test-body assertions or faults at the edit count."""
    import pytest

    changed = []
    for name, before in json.loads(Path(baseline).read_text()).items():
        path = cwd / name
        source = path.read_bytes()
        try:
            compile(source, str(path), "exec", dont_inherit=True)
        except SyntaxError:
            if diagnostics is not None:
                diagnostics.append("invalid_syntax")
            return False  # Never award a kill for invalid syntax or start pytest for it.
        after = source.decode().splitlines()
        if len(before) != len(after):
            changed = []
            break
        changed.extend((path.resolve(), i) for i, (a, b) in enumerate(zip(before, after), 1) if a != b)

    class Evidence:
        def __init__(self):
            self.faults = []
            self.invalid = False

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            report = (yield).get_result()
            if not report.failed:
                return
            if call.when != "call" or not call.excinfo:
                self.invalid = True
                return
            error = call.excinfo.value
            frame = call.excinfo.traceback[-1]
            self.faults.append(isinstance(error, AssertionError) or (
                isinstance(error, (TypeError, ValueError, LookupError, AttributeError, ArithmeticError))
                and len(changed) == 1 and (Path(frame.path).resolve(), frame.lineno + 1) == changed[0]))

        def pytest_collectreport(self, report):
            if report.failed:
                self.invalid = True

    evidence = Evidence()
    status = pytest.main(["-q", "-p", "no:cacheprovider", "--tb=no"], plugins=[evidence])
    if diagnostics is not None and (status != pytest.ExitCode.OK or evidence.invalid):
        diagnostics.append("unverified")
    return (status == pytest.ExitCode.TESTS_FAILED and not evidence.invalid
            and bool(evidence.faults) and all(evidence.faults))


def detected(outcome):
    # Cosmic Ray also calls timeouts and subprocess crashes "killed".
    return bool(outcome and outcome.get("test_outcome") == "killed"
                and outcome.get("worker_outcome") == "normal"
                and (outcome.get("output") or "").strip().endswith("PAW_MUTANT_DETECTED"))


_COMPARE = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
            ">": operator.gt, ">=": operator.ge}
_SYMBOLS = set(_COMPARE) | set("+ - * ** / // % >> << ^ & | is in and or True False".split()) | {"is not", "not in"}
_NUMBER = re.compile(r"-?[0-9]{1,7}")


def _mutation_status(result):
    if not result:
        return "missing_result"
    if result.get("worker_outcome") != "normal":
        return "worker_error"
    output = (result.get("output") or "").strip()
    if result.get("test_outcome") == "killed" and output == "timeout":
        return "timeout"
    if result.get("test_outcome") != "survived" or output.endswith("PAW_MUTANT_UNVERIFIED"):
        return "unverified"
    if output.endswith("PAW_MUTANT_INVALID_SYNTAX"):
        return "invalid_syntax"
    return "survived"


def _boundary(left, right, old, new):
    """Only a direct name vs small integer. A witness for the comparison, not a call recipe."""
    if old not in _COMPARE or new not in _COMPARE:
        return None
    left = re.sub(r"^(?:if|elif|while|return|assert)\s+", "", left.strip())
    right = right.partition("#")[0].strip().removesuffix(":").strip()
    reverse = _NUMBER.fullmatch(left) and right.isidentifier()
    if not reverse and not (left.isidentifier() and _NUMBER.fullmatch(right)):
        return None
    if (right if reverse else left) in {"True", "False", "None"}:
        return None
    limit = int(left if reverse else right)
    for value in (limit, limit - 1, limit + 1):
        pair = (limit, value) if reverse else (value, limit)
        if _COMPARE[old](*pair) != _COMPARE[new](*pair):
            return value
    return None


# These are hypotheses about local expressions only. Never execute project code,
# infer an expected value or change a mutant's status on the strength of a hint.
_FAMILIES = ({"+", "-", "*", "/", "//", "%", "**"}, {"and", "or"}, {"True", "False"})
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Div: operator.truediv,
           ast.Pow: operator.pow}
_RELATION = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
             ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Not: operator.not_}


def _expression(source):
    text = source.strip()
    if len(text) > 256 or not text:
        raise ValueError
    if re.match(r"^(if|elif|while)\b", text):
        text = re.sub(r"^(elif|while)\b", "if", text) + "\n    pass"
    statement, = ast.parse(text).body
    if isinstance(statement, (ast.If, ast.Assert)):
        return statement.test, True
    if isinstance(statement, (ast.Expr, ast.Return, ast.Assign)) and statement.value is not None:
        return statement.value, False
    raise ValueError


def _evaluate(node, bindings):
    if isinstance(node, ast.Name):
        return bindings[node.id]
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_evaluate(node.operand, bindings))
    if isinstance(node, ast.BinOp):
        value = _BINARY[type(node.op)](_evaluate(node.left, bindings), _evaluate(node.right, bindings))
        if not abs(value) < 2**48:
            raise ArithmeticError
        return value
    if isinstance(node, ast.Compare):
        return _RELATION[type(node.ops[0])](_evaluate(node.left, bindings),
                                            _evaluate(node.comparators[0], bindings))
    if isinstance(node, ast.BoolOp):
        value = _evaluate(node.values[0], bindings)
        for part in node.values[1:]:
            if bool(value) != isinstance(node.op, ast.And):
                break
            value = _evaluate(part, bindings)
        return value
    raise ValueError


def _integer(node):
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) is int):
        return _UNARY[type(node.op)](node.operand.value)


def _preimages(tree):
    """Propose integer inputs near simple comparison boundaries. Validate in _points."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            continue
        expr, literal = node.left, node.comparators[0]
        if isinstance(literal, ast.BinOp):
            expr, literal = literal, expr
        target = _integer(literal)
        if not isinstance(expr, ast.BinOp) or target is None:
            continue
        left, right = expr.left, expr.right
        reverse = not isinstance(left, ast.Name)
        if reverse:
            left, right = right, left
        if not isinstance(left, ast.Name):
            continue
        n = _integer(right)
        square = (isinstance(expr.op, ast.Mult) and isinstance(right, ast.Name)
                  and left.id == right.id)
        if square or (not reverse and isinstance(expr.op, ast.Pow) and n == 2):
            if target >= 0:
                root = math.isqrt(target)
                yield root
                yield -root
        elif n is not None:
            if isinstance(expr.op, ast.Add):
                yield target - n
            elif isinstance(expr.op, ast.Sub):
                yield n - target if reverse else target + n
            elif isinstance(expr.op, ast.Mult) and n:
                yield target // n
            elif isinstance(expr.op, ast.FloorDiv) and not reverse and n:
                yield target * n


def _domain(trees):
    names, numbers = None, {}
    boolean = True
    for tree in trees:
        positions = {}
        for index, node in enumerate(ast.walk(tree)):
            if index >= 40:
                raise ValueError
            if isinstance(node, ast.Name):
                positions[node.id] = min(positions.get(node.id, node.col_offset), node.col_offset)
            elif isinstance(node, ast.Constant):
                if type(node.value) is int and abs(node.value) <= 9_999_999:
                    numbers[node.value] = None
                    boolean = False
                elif type(node.value) is not bool:
                    raise ValueError
            elif isinstance(node, ast.Compare):
                if len(node.ops) != 1:
                    raise ValueError
                boolean = False
            elif isinstance(node, ast.BinOp) or type(node) in (ast.USub, ast.UAdd):
                if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
                    if not (isinstance(node.right, ast.Constant) and type(node.right.value) is int
                            and 0 <= node.right.value <= 8):
                        raise ValueError
                boolean = False
            elif type(node) not in (ast.UnaryOp, ast.BoolOp, ast.Load, ast.And, ast.Or,
                                    *_BINARY, *_UNARY, *_RELATION):
                raise ValueError
        if names is not None and names.keys() != positions.keys():
            raise ValueError
        names = positions
    if not 1 <= len(names) <= 2:
        raise ValueError
    values = [False, True] if boolean else [0, 1, -1, 2, -2]
    for n in numbers:
        values.extend((n, n - 1, n + 1, -n, -n - 1, -n + 1))
    if not boolean and len(names) == 1:
        for tree in trees:
            for x in _preimages(tree):
                values.extend(v for v in (x, x - 1, x + 1) if abs(v) <= 9_999_999)
        # A literal need not be its own preimage, e.g. x*x == 49.
        values.extend(v for n in range(3, 65) for v in (n, -n))
    limit = 225 if len(names) == 1 else 15
    return sorted(names, key=names.get), list(dict.fromkeys(values))[:limit]


def _points(before, after, *, need_boundary=False):
    """Up to 225 trials. Check both complete expressions, including short circuiting."""
    try:
        a, predicate = _expression(before)
        b, other = _expression(after)
        if predicate != other:
            return None
        names, values = _domain((a, b))
        if need_boundary and (len(names) != 1 or next(_preimages(a), None) is None):
            return
        for point in itertools.product(values, repeat=len(names)):
            env = dict(zip(names, point))
            try:
                x, y = _evaluate(a, env), _evaluate(b, env)
            except ArithmeticError:
                continue
            if predicate:
                x, y = bool(x), bool(y)
            if x != y:
                yield point
    except (SyntaxError, ValueError, RecursionError):
        return


def _input(point):
    return point[0] if len(point) == 1 else list(point)


def _witness(before, after):
    point = next(_points(before, after), None)
    return _input(point) if point else None


def _edit_tokens(lines):
    """Only complete, single physical statements. No edits inside strings or comments."""
    if len(lines) > 6000 or sum(map(len, lines)) > 200_000:
        return set()
    spans = set()
    pending = []
    try:
        for token in tokenize.generate_tokens(io.StringIO("\n".join(lines)).readline):
            if token.type == tokenize.NEWLINE:
                if pending and pending[0].start[0] == token.end[0]:
                    spans.update((t.start[0], t.start[1], t.end[1]) for t in pending
                                 if t.type in (tokenize.OP, tokenize.NUMBER, tokenize.NAME))
                pending.clear()
            elif token.type not in (tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT, tokenize.NL):
                pending.append(token)
    except (tokenize.TokenError, SyntaxError, ValueError):
        return set()
    return spans


def _mutation_detail(change, result, lines, tokens=None, *, extend=True, choices=None):
    line, start = change["start_pos"]
    row = dict(file=change["module_path"], line=line, status=_mutation_status(result))
    # Do not expose source lines, the diff or pytest output. Require the recorded
    # edit span and the frozen source to agree with a single-line replacement.
    end_line, end = change.get("end_pos") or (0, 0)
    if line != end_line or not 1 <= line <= len(lines):
        return row
    original = lines[line - 1]
    if not 0 <= start < end <= len(original) <= 4096:
        return row
    diff = ((result or {}).get("diff") or "").splitlines()
    edits = [v for v in diff if v.startswith(("+", "-")) and not v.startswith(("--- ", "+++ "))]
    if len(edits) != 2 or edits[0] != "-" + original or not edits[1].startswith("+"):
        return row
    left, old, right = original[:start], original[start:end].strip(), original[end:]
    after = edits[1][1:]
    if not after.startswith(left) or not after.endswith(right) or len(after) < len(left) + len(right):
        return row
    new = after[start:len(after) - len(right)].strip()
    if old == new:
        return row
    if old in _SYMBOLS and new in _SYMBOLS:
        row.update(original_operator=old, mutated_operator=new)
    elif _NUMBER.fullmatch(old) and _NUMBER.fullmatch(new):
        row.update(original_value=int(old), mutated_value=int(new))
    else:
        return row
    if row["status"] != "survived":
        return row
    if tokens is None:
        tokens = _edit_tokens(lines)
    if (line, start, end) not in tokens:
        return row
    comparison = old in _COMPARE and new in _COMPARE
    value = _boundary(left, right, old, new) if comparison else None
    if value is None and extend and (
            comparison or "mutated_value" in row or any(old in g and new in g for g in _FAMILIES)):
        points = _points(original, after, need_boundary=comparison)
        if choices is None:
            first = next(points, None)
            value = _input(first) if first else None
        else:
            choices.extend(points)
            value = _input(choices[0]) if choices else None
    if value is not None:
        if choices is not None and not choices:
            choices.extend(_points(original, after))
        row["candidate_input"] = value
        if isinstance(value, list):
            row["input_order"] = "first_use"
    return row


def _group_survivors(entries):
    """Greedy set cover within one frozen expression. Only use proven points.

    Edits preserve the same names in the same order. Keep distinct edits at
    distinct columns, and never conflate Python's True/1 or False/0.
    """
    if len(entries) < 2:
        return [row for row, _, _ in entries]
    covers = {}
    edits = {}
    for index, (row, column, points) in enumerate(entries):
        if not points:
            continue
        kind = "operator" if "mutated_operator" in row else "value"
        edit = (column, row["original_" + kind], row["mutated_" + kind])
        for point in points:
            covers.setdefault((type(point[0]), point), {}).setdefault(edit, index)
        edits[index] = edit
    used = set()
    grouped = []
    while covers:
        # Dict order is the deterministic tie-breaker. A group has at most ten edits.
        winner = max(covers, key=lambda key: len(covers[key]))
        indices = list(covers[winner].values())[:10]
        if len(indices) < 2:
            break
        first, *others = indices
        row = entries[first][0]
        grouped.append(dict(row, column=edits[first][0], candidate_input=_input(winner[1]),
                            also_distinguishes=[edits[i] for i in others]))
        used.update(indices)
        for covered in covers.values():
            for i in indices:
                covered.pop(edits[i], None)
    return grouped + [row for i, (row, _, _) in enumerate(entries) if i not in used]


def mutation_feedback(mutants, baseline):
    """Bound the payload and prefer actionable examples across distinct source lines."""
    details = []
    # Process one module at a time so token indexes do not accumulate.
    by_file = {}
    residuals = []
    for job, outcome in mutants:
        if detected(outcome):
            continue
        # Display rows never carry the entire edit identity, even when none
        # are omitted. Include columns and unsupported replacements as well.
        for change in job["mutations"]:
            identity = [change, _mutation_status(outcome), (outcome or {}).get("diff")]
            encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            residuals.append(hashlib.sha256(encoded).digest())
            path = change["module_path"]
            if path in baseline:
                by_file.setdefault(path, []).append((change, outcome))
    remaining = 128  # AST analysis budget, independent of the score denominator.
    for path, entries in by_file.items():
        lines = baseline[path]
        tokens = _edit_tokens(lines)
        locations = {}
        for change, outcome in entries:
            points = [] if remaining else None
            row = _mutation_detail(change, outcome, lines, tokens, extend=remaining > 0, choices=points)
            if remaining and row["status"] == "survived":
                remaining -= 1
            locations.setdefault(row["line"], []).append((row, change["start_pos"][1], points))
        for location in locations.values():
            details.extend(_group_survivors(location))
    details.sort(key=lambda r: ("candidate_input" not in r,
                                r["status"] != "survived", r.get("original_operator") not in _COMPARE,
                                "mutated_operator" not in r and "mutated_value" not in r))
    seen = set()
    first, rest = [], []
    for row in details:
        key = (row["file"], row["line"])
        (rest if key in seen else first).append(row)
        seen.add(key)
    payload = {"mutations": [], "omitted": len(residuals)}
    budget = 1650  # Reserve space for the full residual identity.
    for row in first + rest:
        cost = len(json.dumps(row, separators=(",", ":"))) + 1
        if cost > budget:
            continue
        payload["mutations"].append(row)
        payload["omitted"] -= 1 + len(row.get("also_distinguishes", ()))
        budget -= cost
        if len(payload["mutations"]) == 10:
            break
    payload["residual_sha256"] = hashlib.sha256(b"".join(sorted(residuals))).hexdigest()
    return json.dumps(payload, separators=(",", ":"))


def _cosmic_main():
    """Keep discovery and execution on identical operator indices in the local distributor."""
    from importlib.metadata import version
    from cosmic_ray.cli import main

    if version("cosmic-ray") == "8.9.0":
        from cosmic_ray.operators import binary_operator_replacement as binary

        # Only direct children of a parameter list are separators. Arithmetic in
        # defaults and bodies has its own expression parent and stays eligible.
        binary._NON_BINARY_PARENTS.add("parameters")
    return main()


def green(cwd, files):
    if not files or any(Path(name).suffix != ".py" for name in files):
        raise RuntimeError("The Python quality runner needs changed Python production files.")
    lock_path = Path(os.environ["PAW_MUTATION_LOCK"])
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock, tempfile.TemporaryDirectory(prefix="paw-quality-") as directory:
        fcntl.flock(lock, fcntl.LOCK_EX)
        root = Path(directory).resolve()
        source = root / "source"
        source.mkdir()
        if os.environ.get("PAW_EXECUTION_SANDBOX") == "1":
            shutil.copytree(cwd, source, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        else:
            snapshot = root / "source.tar"
            checked(["git", "archive", "--format=tar", "-o", str(snapshot), "HEAD"], cwd)
            with tarfile.open(snapshot) as archive:
                archive.extractall(source, filter="data")
        if any(not (source / name).is_file() or (source / name).is_symlink()
               or not (source / name).resolve().is_relative_to(source) for name in files):
            raise RuntimeError("A changed production file is missing or is a symlink in the test snapshot.")
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (source, source / "src"))),
               "PYTHONDONTWRITEBYTECODE": "1", "COVERAGE_FILE": str(root / "coverage.db")}
        for secret in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
            env.pop(secret, None)
        conf = root / "coveragerc"
        conf.write_text("[run]\nbranch = True\nrelative_files = True\n")
        coverage = [sys.executable, "-m", "coverage"]
        checked([*coverage, "run", f"--rcfile={conf}", "-m", "pytest", "-q"], source, env)
        report = root / "coverage.json"
        checked([*coverage, "json", f"--rcfile={conf}", "-o", str(report), *files], source, env)
        measured = json.loads(report.read_text())
        measurements = measured["files"]
        missing = [name for name in files if name not in measurements or not measured["meta"]["branch_coverage"]
                   or measurements[name]["missing_lines"] or measurements[name]["missing_branches"]
                   or measurements[name]["excluded_lines"]]
        if missing:
            gaps = []
            for name in missing:
                entry = measurements.get(name, {})
                gaps.append(f"{name} lines={entry.get('missing_lines', [])[:15]} "
                            f"branches={entry.get('missing_branches', [])[:10]} "
                            f"excluded={entry.get('excluded_lines', [])[:10]}")
            raise RuntimeError("Coverage below 100% or unmeasured/excluded code: " + "; ".join(gaps))

        config = root / "cosmic-ray.toml"
        session = root / "mutation.sqlite"
        cosmic = [sys.executable, "-IB", str(Path(__file__).resolve()), "cosmic-ray"]
        baseline = root / "baseline.json"
        baseline.write_text(json.dumps({name: (source / name).read_text().splitlines() for name in files}))
        test_command = shlex.join([sys.executable, str(Path(__file__).resolve()), "mutant", json.dumps(str(baseline))])
        config.write_text("[cosmic-ray]\nmodule-path = " + json.dumps(files) + "\ntimeout = 60.0\n"
                          "excluded-modules = []\ntest-command = " + json.dumps(test_command)
                          + '\n[cosmic-ray.distributor]\nname = "local"\n')
        checked([*cosmic, "init", str(config), str(session)], source, env)
        checked([*cosmic, "exec", str(config), str(session)], source, env)
        dump = checked([*cosmic, "dump", str(session)], source, env)
        mutants = [json.loads(line) for line in dump.splitlines() if line.strip()]
        observed = {mutation["module_path"] for job, _ in mutants for mutation in job["mutations"]}
        if not set(files).issubset(observed):
            raise RuntimeError("Mutation results missing for: " + ", ".join(sorted(set(files) - observed)))
        killed = sum(detected(outcome) for _, outcome in mutants)
        total = len(mutants)
        if not total or killed * 100 <= total * 90:
            report = mutation_feedback(mutants, json.loads(baseline.read_text()))
            raise RuntimeError(f"Mutation score must be greater than 90%: {killed}/{total} detected.\n"
                               f"Mutation evidence: {report}")
        return f"Line and branch coverage: 100% for {len(files)} changed files. Mutation score: {killed}/{total}."


def main():
    phase, encoded = sys.argv[1:]
    files = json.loads(encoded)
    cwd = Path.cwd()
    if phase == "mutant":
        # Collection errors or a crash cannot count as detecting a mutant.
        diagnostics = []
        if mutant_detected(cwd, files, diagnostics=diagnostics):
            print("PAW_MUTANT_DETECTED", flush=True)
            raise SystemExit(1)
        if diagnostics:
            print("PAW_MUTANT_" + diagnostics[0].upper(), flush=True)
        return
    if phase == "red":
        cases = files.get("cases") if isinstance(files, dict) else None
        if isinstance(files, dict):
            files = files["files"]
        diagnostics = []
        if not files or not assertion_failure(cwd, files, cases, diagnostics=diagnostics):
            raise SystemExit("RED requires a collected test to fail without collection or infrastructure errors. Check case IDs, missing imports, skipped tests and assertions on the unchanged product. " + "; ".join(diagnostics))
        print("RED: assertion failure reproduced on the code before implementation")
    elif phase == "green":
        try:
            print(green(cwd, files))
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            raise SystemExit(str(error)) from None
    else:
        raise SystemExit("Unknown quality phase")


if __name__ == "__main__":
    if sys.argv[1:2] == ["cosmic-ray"]:
        sys.argv.pop(1)
        raise SystemExit(_cosmic_main())
    main()
