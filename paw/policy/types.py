"""Policy value types."""

from dataclasses import dataclass, field
from enum import IntEnum


class Decision(IntEnum):
    AUTO = 0
    APPROVAL = 1
    DENY = 2


@dataclass(frozen=True)
class Action:
    action_type: str
    target: str
    changed_paths: list[str] = field(default_factory=list)
    branch: str | None = None
    base: str | None = None
    template: str | None = None
    checks: tuple[str | None, ...] = ()
    merge_state: str | None = None
    admin: bool = False
    commitment: bool = False
    source_text: str = ""


@dataclass(frozen=True)
class Verdict:
    verdict: Decision
    reasons: list[str]
