"""Summarize structured repair evidence without reading or returning raw logs."""
import re

_CATEGORIES = {
    "missing_dependency": "environment",
    "runner_unavailable": "environment",
    "assertion_failed": "implementation",
    "mutation_survived": "implementation",
    "missing_acceptance": "specification",
    "ambiguous_requirement": "specification",
}
_TEST = re.compile(r"test_[a-zA-Z0-9_]{1,64}")
_CASE = re.compile(r"TC[0-9]{1,6}")
_PRIVATE = re.compile(r"secret|token|password|passwd|bearer|api_?key|private|gh[pousr]_|github_pat_", re.I)


def _identifiers(values, pattern, limit):
    result = []
    if isinstance(values, (list, tuple)):
        for name in values:
            if (isinstance(name, str) and pattern.fullmatch(name)
                    and not _PRIVATE.search(name) and name not in result):
                result.append(name)
                if len(result) == limit:
                    break
    return result


def _identity(record):
    """Use the same sealed tree pair and residual as the verification gate."""
    if not isinstance(record, dict) or type(record.get("attempt")) is not int or record["attempt"] < 1:
        return None
    pair = record.get("trees")
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return None
    values = (record.get("stage"), *pair, record.get("residual"))
    if all(isinstance(v, str) and v.strip() for v in values):
        return values
    return None


def summarize(check, changed_paths, attempts, remaining):
    """Use explicit diagnostic codes, consecutive attempt snapshots and outstanding TC IDs.

    The last snapshot may also supply bare test function names. Paths are only
    counted. Missing evidence cannot establish an unchanged failure.
    """
    comparison = "unknown"
    last = attempts[-1] if attempts else {}
    if len(attempts) >= 2:
        previous = attempts[-2]
        before, after = _identity(previous), _identity(last)
        if before and after and last["attempt"] == previous["attempt"] + 1:
            comparison = "unchanged" if before == after else "changed"
    tests = last.get("tests") if isinstance(last, dict) else None
    return {
        "category": _CATEGORIES.get(check, "unknown") if isinstance(check, str) else "unknown",
        "changed_files": len(changed_paths),
        "attempts": len(attempts),
        "comparison": comparison,
        "remaining": _identifiers(remaining, _CASE, 20),
        "tests": _identifiers(tests, _TEST, 10),
    }
