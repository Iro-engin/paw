"""Deterministic action policy.

Two tiers:
- hard rules (forbidden actions, repo allowlist, sensitive paths, Teams allowlist)
  live in code and config can never loosen them;
- soft defaults for routine actions, which config may set in either direction.
`source_text` is kept for audit only and is never read when deciding.
"""

from paw.owner_scope import owner_only
from paw.policy.merge import merge_gate
from paw.policy.paths import sensitive_hits
from paw.policy.types import Action, Decision, Verdict

__all__ = ["Action", "Decision", "Policy", "Verdict", "TEAMS_SELF"]


_HARD_DENY = frozenset({
    "deploy_prod", "change_branch_protection", "bypass_auth",
    "attendance_report", "send_secret",
})
# Teams writes are restricted to the authenticated owner's self-chat.
TEAMS_SELF = "chat:self"
_REPO_WRITES = frozenset({"commit_branch", "create_pr", "ready_pr", "comment_pr", "merge_pr",
                          "create_issue", "close_issue", "comment_issue", "close_pr",
                          "rerun_run"})
_BRANCH_WRITES = frozenset({"commit_branch", "create_pr", "ready_pr", "merge_pr", "close_pr"})
_BASE_CHECKED = frozenset({"create_pr", "merge_pr"})
# The worker only ever writes branches it created; human and shared branches are off limits.
OWN_BRANCH_PREFIX = "paw/"
_SOFT_DEFAULTS = {
    "read": Decision.AUTO,
    "draft_spec": Decision.AUTO,
    "commit_branch": Decision.AUTO,
    "create_pr": Decision.AUTO,
    # Mark paw's own draft PR ready once its review passed (CI runs from then on).
    "ready_pr": Decision.AUTO,
    "comment_pr": Decision.APPROVAL,
    "merge_pr": Decision.AUTO,
    # Requested reviews on other people's PRs: a COMMENT review only. Approving always
    # waits for the owner; pushing, merging or requesting changes there is never done.
    "review_pr": Decision.AUTO,
    # Child issues of an umbrella issue the spec worker split (allowlisted repos only).
    "create_issue": Decision.AUTO,
    # Rerun failed workflow jobs once after a merge.
    "rerun_run": Decision.AUTO,
    # Close an issue paw finished (merged, verified) and tick it on the parent.
    "close_issue": Decision.AUTO,
    # Post paw's dev verification result on the issue it worked on.
    "comment_issue": Decision.AUTO,
    # Close paw's own PR unmerged once its work was split into child issues.
    "close_pr": Decision.AUTO,
    "approve_pr": Decision.APPROVAL,
}
_NAMES = {"auto": Decision.AUTO, "approval": Decision.APPROVAL, "deny": Decision.DENY}


class Policy:
    def __init__(self, repos: dict[str, dict], teams_recipients, teams_templates, overrides):
        self._repos = repos
        self._recipients = frozenset(teams_recipients)
        self._templates = frozenset(teams_templates)
        self._overrides = overrides

    @classmethod
    def from_dict(cls, cfg: dict) -> "Policy":
        teams = cfg.get("teams_auto_send", {})
        overrides = {k: _NAMES[v] for k, v in cfg.get("actions", {}).items()}
        return cls(dict(cfg.get("repos", {})), teams.get("recipients", []),
                   teams.get("templates", []), overrides)

    def base_for(self, repo: str) -> str:
        return self._repos[repo]["base"]

    def decide(self, a: Action) -> Verdict:
        t = a.action_type
        if a.admin:
            return Verdict(Decision.DENY, ["admin (protection-bypassing) operations are forbidden"])
        if t in _HARD_DENY:
            return Verdict(Decision.DENY, [f"{t} is never automated"])
        if t == "teams_send":
            return self._at_least(t, self._teams(a))
        if t not in _SOFT_DEFAULTS:
            return Verdict(Decision.DENY, [f"unknown action {t}"])
        if t in _REPO_WRITES and a.target not in self._repos:
            return Verdict(Decision.DENY, [f"{a.target} is not an allowlisted repo"])
        if t in _BRANCH_WRITES:
            denied = self._branch_rule(a)
            if denied:
                return Verdict(Decision.DENY, [denied])
        if t == "commit_branch" and (owned := owner_only(a.changed_paths)):
            return Verdict(Decision.DENY, [f"owner-only instruction file: {path}" for path in owned])

        level = self._overrides.get(t, _SOFT_DEFAULTS[t])
        if t == "merge_pr":
            gate = merge_gate(a)
            if gate.verdict == Decision.DENY or gate.verdict > level:
                return gate
        hits = sensitive_hits(a.changed_paths)
        if hits and level < Decision.APPROVAL:
            return Verdict(Decision.APPROVAL, [f"sensitive change: {h}" for h in hits])
        return Verdict(level, [f"{t} is {level.name.lower()} by policy"])

    def _branch_rule(self, a: Action) -> str | None:
        if not a.branch or not a.branch.startswith(OWN_BRANCH_PREFIX):
            return f"branch {a.branch!r} is not a {OWN_BRANCH_PREFIX}* branch"
        if a.action_type in _BASE_CHECKED:
            want = self._repos[a.target].get("base")
            if a.base is None or a.base != want:
                return f"PR base {a.base!r} must be {want!r} for {a.target}"
        return None

    def _teams(self, a: Action) -> Verdict:
        if a.target != TEAMS_SELF:
            return Verdict(Decision.DENY, [f"Teams posts to {a.target!r} are forbidden; self-chat only"])
        if a.commitment:
            return Verdict(Decision.APPROVAL, ["message makes a commitment"])
        if a.target in self._recipients and a.template in self._templates:
            return Verdict(Decision.AUTO, ["allowlisted recipient and template"])
        return Verdict(Decision.APPROVAL, ["recipient or template not allowlisted"])

    def _at_least(self, t: str, v: Verdict) -> Verdict:
        """Config may only tighten a hard-rule verdict."""
        o = self._overrides.get(t)
        if o is not None and o > v.verdict:
            return Verdict(o, [*v.reasons, f"config requires {o.name.lower()}"])
        return v
