"""Classify the most important current reason without changing job state."""


def classify(state, checkpoint, task_state) -> str:
    data = checkpoint or {}
    if state == "AUTH_REQUIRED":
        return "auth"
    if state == "HUMAN_REQUIRED":
        return "question" if data.get("questions") else "approval"
    waiting = data.get("waiting_on")
    if waiting:
        return "capacity" if waiting == "slot" else "dependency"
    if state == "RETRY_WAIT":
        return "retry"
    if task_state in ("queued", "running"):
        return task_state
    if state is None and task_state is None:
        return "idle"
    return "unknown"
