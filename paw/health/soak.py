"""Single-writer journal for an isolated soak run. All times are UTC seconds."""

from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path


INCIDENTS = ("lost_jobs", "duplicate_operations", "unauthorized_charges",
             "permission_violations", "unexplained_stops", "forced_recoveries")
METRICS = ("at", "completed", "stall_s", "recovery_s", "manual_actions", *INCIDENTS)
SCENARIOS = frozenset({"interruption", "network", "question", "repair_limit"})
MODES = ("simulation", "rehearsal", "measured")


def _number(value, minimum=0):
    if type(value) is not int or value < minimum or value > 2**63 - 1:
        raise ValueError("Invalid soak counter or duration")
    return value


def day(at):
    if _number(at) > 253402300799:
        raise ValueError("Invalid observation time")
    return datetime.fromtimestamp(at, UTC).date().isoformat()


def _digest(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing run identifier")
    return hashlib.sha256(value.encode()).hexdigest()


def settings(manifest):
    """Persist only the chosen settings. Never serialize the caller's whole object."""
    mode = manifest.get("mode")
    if mode not in MODES:
        raise ValueError("Unknown run mode")
    return dict(version_sha256=_digest(manifest.get("version")), load_sha256=_digest(manifest.get("load")),
                interval=_number(manifest.get("interval"), 1),
                stop_threshold=_number(manifest.get("stop_threshold"), 1),
                recovery_target=_number(manifest.get("recovery_target"), 1), mode=mode)


def fingerprint(config):
    return _digest(json.dumps(config, sort_keys=True, separators=(",", ":")))


def observation(sample):
    row = {key: _number(sample.get(key)) for key in METRICS}
    day(row["at"])
    scenario = sample.get("scenario")
    if scenario is not None:
        if not isinstance(scenario, str) or scenario not in SCENARIOS:
            raise ValueError("Unknown scenario")
        row["scenario"] = scenario
    return row


def _tail(path):
    # Read only the last bounded line per UTC day, including days revisited
    # after a clock reversal. Never overwrite a torn write on restart.
    with path.open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4096))
        tail = stream.read()
    if not tail.endswith(b"\n"):
        raise ValueError("Incomplete journal, preserve evidence for inspection")
    last = json.loads(tail.splitlines()[-1])
    return _number(last["seq"], 1), _number(last["at"])


def _write(path, mode, data):
    with path.open(mode, encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(data, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def record(sample, manifest):
    """Append a sanitized observation in a dedicated directory with one writer."""
    row = observation(sample)
    current = settings(manifest)
    root = Path(manifest["directory"])
    root.mkdir(parents=True, exist_ok=True)
    pin = root / "manifest.json"
    files = list(root.glob("????-??-??.jsonl"))
    if any(path.is_symlink() or not path.is_file() for path in files) or pin.is_symlink():
        raise ValueError("Expected regular files in a private run directory")
    if not pin.exists():
        if files:
            raise ValueError("Existing observations have no baseline")
        _write(pin, "x", current)
    baseline = json.loads(pin.read_text(encoding="utf-8"))
    seq, previous = max((_tail(file) for file in files), default=(0, None))
    flags = []
    if current != baseline:
        flags.append("configuration_changed")
    if previous is not None:
        delta = row["at"] - previous
        if delta < 0:
            flags.append("clock_reversal")
        elif delta == 0:
            flags.append("duplicate_time")
        elif delta > baseline["interval"]:
            flags.append("gap")
    row.update(seq=seq + 1, config=fingerprint(current), flags=flags)
    _write(root / (day(row["at"]) + ".jsonl"), "a", row)
    return row
