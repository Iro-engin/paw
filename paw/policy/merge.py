"""Check mergeability and CI without bypassing repository protection."""

from paw.policy.types import Action, Decision, Verdict

_PASSED = frozenset({"success"})
_IGNORABLE = frozenset({"skipped", "neutral"})
_FAILED = frozenset({"failure", "timed_out", "cancelled", "action_required", "error"})


def merge_gate(a: Action) -> Verdict:
    # UNSTABLE: only checks GitHub does not require are pending or failing.
    # mergeable once the basic checks pass, so pending optional checks do not hold it.
    if a.merge_state == "UNSTABLE":
        failed = [c for c in a.checks if c in _FAILED]
        if failed:
            return Verdict(Decision.DENY, [f"checks failed: {failed}"])
        return Verdict(Decision.AUTO, ["required checks passed (optional checks still running)"])
    if a.merge_state != "CLEAN":
        return Verdict(Decision.DENY, [f"GitHub merge state is {a.merge_state!r}, not CLEAN"])
    bad = [c for c in a.checks if c not in _PASSED | _IGNORABLE]
    if bad:
        return Verdict(Decision.DENY, [f"checks not passed: {bad}"])
    if not any(c in _PASSED for c in a.checks):
        return Verdict(Decision.APPROVAL, ["no check actually ran; a human must judge"])
    return Verdict(Decision.AUTO, [f"{len(a.checks)} checks passed"])
