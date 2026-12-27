"""Local configuration (~/.paw/config.yaml). Secrets never live here."""

from dataclasses import dataclass, field
from pathlib import Path

import yaml

HOME = Path.home() / ".paw"
TEMP_DEPENDENCY_PREFIXES = ("nm-tmp-", "nm-bak-", ".nm_stale_")


def worktree_root(home: Path, repository: str) -> Path:
    return home / "worktrees" / repository.replace("/", "__")


@dataclass(frozen=True)
class TaskQueueConfig:
    max_concurrent: int = 1
    lease_seconds: int = 1800
    profile_instructions: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Config:
    raw: dict
    home: Path

    @property
    def db_path(self) -> Path:
        return self.home / "paw.db"

    @property
    def stop_flag(self) -> Path:
        return self.home / "STOP"

    @property
    def me(self) -> str:
        return self.raw["me"]

    @property
    def repos(self) -> dict[str, dict]:
        return self.raw["repos"]

    @property
    def task_queue(self) -> TaskQueueConfig | None:
        raw = self.raw.get("task_queue")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("task_queue must be a mapping")
        limits = {"max_concurrent": raw.get("max_concurrent", 1),
                  "lease_seconds": raw.get("lease_seconds", 1800)}
        if any(type(value) is not int or not 1 <= value <= 86400 for value in limits.values()):
            raise ValueError("task_queue limits must be integers between 1 and 86400")
        profiles = raw.get("profile_instructions") or {}
        if not isinstance(profiles, dict) or any(not isinstance(name, str) or not isinstance(path, str)
                                                 for name, path in profiles.items()):
            raise ValueError("task_queue.profile_instructions must map profile names to local files")
        return TaskQueueConfig(profile_instructions=profiles, **limits)

    @property
    def extra_worktree_roots(self) -> list[dict]:
        """Other tools' worktree roots that paw sweeps once their worktrees are finished."""
        return [{"path": str(Path(r["path"]).expanduser()), "repo": r["repo"],
                 **({"ignore_deleted_paths": list(r["ignore_deleted_paths"])}
                    if r.get("ignore_deleted_paths") else {})}
                for r in self.raw.get("extra_worktree_roots") or []]

    def policy_dict(self) -> dict:
        return {
            "repos": {r: {"base": c["base"]} for r, c in self.repos.items()},
            "teams_auto_send": self.raw.get("teams_auto_send", {}),
            "actions": self.raw.get("actions", {}),
        }


def load(home: Path = HOME) -> Config:
    cfg = Config(yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")), home)
    if "execution" in cfg.raw:
        from paw.execution.scheduler import validate

        validate(cfg.raw["execution"])
    for key in ("openai_model", "openai_keychain_service"):
        if key in cfg.raw and (not isinstance(cfg.raw[key], str) or not cfg.raw[key].strip()):
            raise ValueError(f"{key} must be a nonempty string")
    for repository, settings in (cfg.raw.get("repos") or {}).items():
        if "max_pr_heads" in settings and (type(settings["max_pr_heads"]) is not int or settings["max_pr_heads"] < 1):
            raise ValueError(f"{repository}: max_pr_heads must be a positive integer")
        if "allow_offhost_execution" in settings and type(settings["allow_offhost_execution"]) is not bool:
            raise ValueError(f"{repository}: allow_offhost_execution must be true or false")
        for resource in ("execution_memory_mb", "execution_cpu_millis", "test_timeout"):
            if resource in settings and (type(settings[resource]) is not int or settings[resource] < 1):
                raise ValueError(f"{repository}: {resource} must be a positive integer")
        if "openai_short_tasks" in settings and type(settings["openai_short_tasks"]) is not bool:
            raise ValueError(f"{repository}: openai_short_tasks must be true or false")
        checks = settings.get("required_checks", [])
        if not isinstance(checks, list) or any(not isinstance(check, str) or not check.strip() for check in checks):
            raise ValueError(f"{repository}: required_checks must be a list of check names")
        if "quality" in settings:
            quality = settings["quality"]
            review = settings.get("review")
            passes = review.get("passes") if isinstance(review, dict) else None
            if (not isinstance(quality, dict) or settings.get("openai_short_tasks") is not True
                    or type(passes) is not int or passes < 1):
                raise ValueError(f"{repository}: quality requires OpenAI planning and at least one test review")
            for key in ("test_paths", "runner", "non_code_paths"):
                values = quality.get(key, [])
                if (not isinstance(values, list) or (key != "non_code_paths" and not values)
                        or any(not isinstance(value, str) or not value.strip() for value in values)):
                    raise ValueError(f"{repository}: quality.{key} must list nonempty strings")
            memory = quality.get("min_free_memory_pct", 20)
            timeout = quality.get("timeout", 3600)
            if type(memory) is not int or not 0 <= memory <= 100 or type(timeout) is not int or timeout < 1:
                raise ValueError(f"{repository}: invalid quality memory floor or timeout")
        review = settings.get("review") or {}
        strict = review.get("block_on_all_findings", False)
        if type(strict) is not bool or (strict and (type(review.get("passes")) is not int or review["passes"] < 1)):
            raise ValueError(f"{repository}: review.block_on_all_findings requires at least one review pass")
        for section, key in (("repair", "max_retries"), ("review", "max_send_backs")):
            value = (settings.get(section) or {}).get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{repository}: {section}.{key} must be a nonnegative integer")
    return cfg
