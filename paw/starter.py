"""Offline demo and preflight for an explicitly selected starter profile."""
import argparse
from pathlib import Path
import re

from paw.config import load
from paw.policy.engine import Action, Decision, Policy

WRITES = ("commit_branch", "create_pr", "ready_pr", "merge_pr", "review_pr",
          "approve_pr", "comment_pr", "create_issue", "close_issue", "comment_issue",
          "close_pr", "rerun_run")


def validate(cfg, *, demo=False):
    if cfg.raw.get("starter") is not True or not isinstance(cfg.raw.get("repos"), dict) or len(cfg.repos) != 1:
        raise ValueError("Use the starter profile with exactly one test repository.")
    name, settings = next(iter(cfg.repos.items()))
    if not isinstance(cfg.raw.get("me"), str) or not re.fullmatch(r"[A-Za-z0-9-]+", cfg.me):
        raise ValueError("Set me to your GitHub login.")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", name):
        raise ValueError("Set repos to the test owner/repository.")
    if not demo and (cfg.me.casefold() == "example-user" or name.casefold() in {
            "example-org/example-repo", "example-org/paw-demo"}):
        raise ValueError("Replace me and repos in your private config.yaml before starting.")
    for key in ("base", "intake_label"):
        if not isinstance(settings.get(key), str) or not settings[key].strip():
            raise ValueError(f"Set {key} before starting.")
    command = settings.get("test")
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg.strip() for arg in command):
        raise ValueError("Supply test as an argument list.")
    execution = cfg.raw.get("execution", {})
    if (set(execution.get("backends", {})) != {"local"} or execution.get("monthly_budget_microusd") != 0
            or settings.get("allow_offhost_execution") or settings.get("openai_short_tasks")
            or settings.get("standing_approvals") or cfg.task_queue is None):
        raise ValueError("Starter requires a local queue, zero budget and no standing approvals.")
    policy = Policy.from_dict(cfg.policy_dict())
    for kind in WRITES:
        action = Action(kind, name, branch="paw/demo", base=settings["base"],
                        checks=("success",), merge_state="CLEAN")
        if policy.decide(action).verdict == Decision.AUTO:
            raise ValueError(f"Require approval or deny {kind}.")
    return settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--demo", action="store_true", help="Allow example names for offline checks only")
    args = parser.parse_args()
    try:
        cfg = load(args.home)
        settings = validate(cfg, demo=args.demo)
    except (ValueError, KeyError, OSError) as error:
        parser.error(str(error))
    print("Offline starter check passed. No service started.")
    print("Local tests | paid execution budget 0 | no automatic writes")
    print("Required issue label:", settings["intake_label"])


if __name__ == "__main__":
    main()
