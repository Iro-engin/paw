"""Evaluate worker liveness independently of scheduler ticks."""


def diagnose(now, heartbeat, progress, mode, heartbeat_limit, stall_limit) -> str:
    if mode in ("waiting", "idle"):
        return "waiting"
    if mode != "running" or heartbeat is None or progress is None:
        return "unknown"
    if heartbeat > now or progress > now:
        return "unknown"
    if (now - heartbeat).total_seconds() >= heartbeat_limit:
        return "stopped"
    if (now - progress).total_seconds() >= stall_limit:
        return "stalled"
    return "healthy"
