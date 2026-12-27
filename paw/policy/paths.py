"""Paths whose change always needs a human (requirements FR-013, §6)."""

import re

_SENSITIVE = [
    (re.compile(r"(^|/)(auth|authn|authz|oauth|sso|login)[^/]*(/|\.|$)", re.I), "authentication"),
    (re.compile(r"(^|/)(permissions?|roles?|rbac|acl|policy|policies)[^/]*(/|\.|$)", re.I), "authorization"),
    (re.compile(r"(^|/)(tenant|tenancy|subsidiar)[^/]*(/|\.|$)", re.I), "tenant boundary"),
    (re.compile(r"(^|/)migrations?/", re.I), "db migration"),
    (re.compile(r"(^|/)\.github/workflows/"), "ci workflow"),
    (re.compile(r"(^|/)(package\.json|yarn\.lock|package-lock\.json|pnpm-lock\.yaml|"
                r"pyproject\.toml|uv\.lock|requirements[^/]*\.txt|go\.mod|Cargo\.toml)$"), "dependency"),
    (re.compile(r"\.(tf|tfvars|bicep)$"), "infrastructure"),
    (re.compile(r"(^|/)(secrets?|credentials?)[^/]*$", re.I), "secrets"),
    (re.compile(r"(^|/)\.env([.\w-]*)$"), "secrets"),
]


# A test file is not sensitive because its name mentions auth or tenant.
# Secret files stay sensitive even under tests/.
_TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec)/|\.(test|spec)\.[jt]sx?$|(^|/)test_[^/]*\.py$")
_ALWAYS = frozenset({"secrets"})


def sensitive_hits(paths: list[str]) -> list[str]:
    hits = []
    for p in paths:
        is_test = bool(_TEST_FILE.search(p))
        for pattern, label in _SENSITIVE:
            if is_test and label not in _ALWAYS:
                continue
            if pattern.search(p):
                hits.append(f"{p} ({label})")
                break
    return hits
