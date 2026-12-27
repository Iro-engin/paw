"""Job state machine. The transition table here is the only source of truth."""

from enum import StrEnum


class State(StrEnum):
    DISCOVERED = "DISCOVERED"
    TRIAGED = "TRIAGED"
    RESEARCHING = "RESEARCHING"
    SPEC_READY = "SPEC_READY"
    IMPLEMENTING = "IMPLEMENTING"
    VERIFYING = "VERIFYING"
    PR_READY = "PR_READY"
    REVIEW_WAIT = "REVIEW_WAIT"
    DEV_VERIFYING = "DEV_VERIFYING"
    REVIEWING = "REVIEWING"
    COMPLETED = "COMPLETED"
    HUMAN_REQUIRED = "HUMAN_REQUIRED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    BLOCKED = "BLOCKED"
    RETRY_WAIT = "RETRY_WAIT"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class InvalidTransition(ValueError):
    pass


_FORWARD: dict[State, frozenset[State]] = {
    State.DISCOVERED: frozenset({State.TRIAGED, State.REVIEWING}),
    State.REVIEWING: frozenset({State.COMPLETED}),
    State.TRIAGED: frozenset({State.RESEARCHING, State.COMPLETED}),
    State.RESEARCHING: frozenset({State.SPEC_READY, State.COMPLETED}),
    State.SPEC_READY: frozenset({State.IMPLEMENTING}),
    State.IMPLEMENTING: frozenset({State.VERIFYING}),
    State.VERIFYING: frozenset({State.PR_READY, State.IMPLEMENTING}),
    State.PR_READY: frozenset({State.REVIEW_WAIT}),
    State.REVIEW_WAIT: frozenset({State.IMPLEMENTING, State.DEV_VERIFYING, State.COMPLETED}),
    State.DEV_VERIFYING: frozenset({State.COMPLETED}),
}

# A hold pauses a working state; leaving it returns to exactly that state.
HOLDS = frozenset({
    State.HUMAN_REQUIRED, State.AUTH_REQUIRED, State.BLOCKED,
    State.RETRY_WAIT, State.FAILED,
})

# The wait reason an owner-held merge records; releasing the hold drops a reason that starts with it.
HOLD_WAIT_PREFIX = "オーナー指示で merge 保留: "
TERMINAL = frozenset({State.COMPLETED, State.CANCELLED})


def transition(
    current: State, resume: State | None, target: State
) -> tuple[State, State | None]:
    """Return (new_state, new_resume_state) or raise InvalidTransition."""
    if current in TERMINAL:
        raise InvalidTransition(f"{current} is terminal")
    if target == State.CANCELLED:
        return target, None

    if current in HOLDS:
        if resume is None:
            raise InvalidTransition(f"{current} has no resume state")
        if target in HOLDS and target != current:
            return target, resume
        if target == resume:
            return target, None
        raise InvalidTransition(f"{current} may only resume to {resume}, not {target}")

    if target in HOLDS:
        return target, current
    if target in _FORWARD.get(current, frozenset()):
        return target, None
    raise InvalidTransition(f"{current} -> {target} is not allowed")
