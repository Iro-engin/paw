"""Assess a complete isolated run, in capture order. Never select a better subwindow."""

from paw.health.soak import INCIDENTS, SCENARIOS, day, fingerprint, observation, settings

REQUIRED_SECONDS = 168 * 3600


def evaluate(samples, manifest):
    """Return aggregate evidence only. Any malformed observation prevents a pass."""
    reasons = set()
    days = {}
    scenarios = set()
    start = last = None
    stopped = False
    config = settings(manifest)
    expected = fingerprint(config)
    if config["mode"] != "measured":
        reasons.add("not_measured")
    if config["interval"] > 86400:
        reasons.add("gap")

    for seq, record in enumerate(samples, 1):
        if not isinstance(record, dict):
            reasons.add("invalid_observation")
            continue
        try:
            row = observation(record)
        except ValueError:
            reasons.add("invalid_observation")
            continue
        if type(record.get("seq")) is not int or record["seq"] != seq:
            reasons.add("sequence")
        if record.get("config") != expected:
            reasons.add("configuration_changed")
        if record.get("flags") != []:
            reasons.add("flagged_observation")
        at = row["at"]
        if last is None:
            start = at
        elif at <= last:
            reasons.add("non_monotonic")
        elif at - last > config["interval"]:
            reasons.add("gap")
        last = at
        stopped = row["stall_s"] >= config["stop_threshold"]
        if "scenario" in row:
            scenarios.add(row["scenario"])
        reasons.update(key for key in INCIDENTS if row[key])
        if row["recovery_s"] > config["recovery_target"]:
            reasons.add("recovery_target")
        daily = days.setdefault(day(at), dict(completed=0, longest_stall_s=0,
                                max_recovery_s=0, manual_actions=0, observations=0))
        daily["observations"] += 1
        daily["completed"] += row["completed"]
        daily["longest_stall_s"] = max(daily["longest_stall_s"], row["stall_s"])
        daily["max_recovery_s"] = max(daily["max_recovery_s"], row["recovery_s"])
        daily["manual_actions"] += row["manual_actions"]

    duration = last - start if last is not None else 0
    if stopped:
        reasons.add("unrecovered_stop")
    if duration < REQUIRED_SECONDS:
        reasons.add("too_short")
    if any(not d["completed"] for d in days.values()):
        reasons.add("empty_day")
    if scenarios != SCENARIOS:
        reasons.add("missing_scenario")
    return dict(passed=not reasons, reasons=sorted(reasons), mode=config["mode"],
                duration_s=duration, days=days)
