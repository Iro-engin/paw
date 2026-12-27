"""Persistent capacity and budget reservations for isolated execution."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from paw.adapters.host import free_memory_pct
from paw.adapters.process import detached, pid_alive
from paw.execution.backends import BACKENDS, DIGEST, MAX_LOG, process
from paw.execution.bundle import build

log = logging.getLogger("paw.execution")
HOST_BACKENDS = {"local", "docker"}
DEFAULT_EXECUTION = {"backends": {"local": {}}, "monthly_budget_microusd": 0}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS execution (
    key TEXT PRIMARY KEY, scope TEXT NOT NULL, state TEXT NOT NULL,
    backend TEXT NOT NULL, month TEXT NOT NULL, charge INTEGER NOT NULL,
    memory INTEGER NOT NULL, cpu INTEGER NOT NULL, deadline REAL NOT NULL,
    timeout INTEGER NOT NULL, settings TEXT NOT NULL, pid INTEGER, log TEXT NOT NULL DEFAULT ''
);
"""


@dataclass(frozen=True)
class Task:
    priority: int
    timeout: int
    memory_mb: int = 512
    cpu_millis: int = 500
    allow_offhost: bool = False

    def __post_init__(self):
        if (type(self.priority) is not int or not 0 <= self.priority <= 100 or type(self.timeout) is not int
                or self.timeout < 1 or self.memory_mb < 1 or self.cpu_millis < 1):
            raise ValueError("invalid isolated execution limits")


def _int(cfg, name, default, minimum=0):
    value = cfg.get(name, default)
    if type(value) is not int or value < minimum:
        raise ValueError(f"execution {name} must be an integer >= {minimum}")
    return value


def _percentage(cfg, name, default):
    value = _int(cfg, name, default)
    if value > 100:
        raise ValueError(f"execution {name} must be <= 100")
    return value


def validate(cfg):
    if not isinstance(cfg, dict) or not isinstance(cfg.get("backends"), dict) or not cfg["backends"]:
        raise ValueError("execution.backends must list at least one configured backend")
    _int(cfg, "monthly_budget_microusd", 0)
    _int(cfg, "max_paid_runs_per_scope", 2)
    _percentage(cfg, "min_free_memory_pct", 20)
    _percentage(cfg, "max_cpu_pct", 80)
    fields = {
        "local": (), "docker": ("image",),
        "remote_ssh": ("host", "known_hosts", "identity_file"),
        "github_actions": ("repo", "ref", "release_tag", "workflow", "workflow_sha"),
        "cloud_run_jobs": ("project", "region", "job", "controller_image", "sandbox_image", "bucket"),
    }
    for name, settings in cfg["backends"].items():
        if name not in BACKENDS or not isinstance(settings, dict):
            raise ValueError(f"unknown or invalid execution backend {name!r}")
        for field in fields[name]:
            value = settings.get(field)
            if not isinstance(value, str) or not value.strip() or value.startswith("-"):
                raise ValueError(f"{name}.{field} must be a nonempty string")
        if name == "github_actions":
            build_image = settings.get("build_image", False)
            image = settings.get("image", "")
            if type(build_image) is not bool or not isinstance(image, str) or (
                    bool(image) if build_image else not DIGEST.fullmatch(image)):
                raise ValueError("github_actions requires build_image: true or an immutable image digest")
        _int(settings, "slots", 1, 1)
        _int(settings, "memory_mb", 768, 128)
        _int(settings, "cpu_millis", 1000, 100)
        _int(settings, "max_timeout", 3600, 1)
        _int(settings, "min_priority", 0)
        _int(settings, "queue_timeout_seconds", 600, 1)
        _int(settings, "overhead_seconds", 120)
        _int(settings, "monthly_budget_microusd", cfg.get("monthly_budget_microusd", 0))
        if name in {"github_actions", "cloud_run_jobs"}:
            _int(settings, "microusd_per_minute", 0, 1)
        else:
            _int(settings, "microusd_per_minute", 0)


def host_resources():
    """Available memory, current CPU usage and total CPU capacity."""
    cores = os.cpu_count() or 1
    if sys.platform == "darwin":
        memory = process(["/usr/sbin/sysctl", "-n", "hw.memsize"], timeout=3)
        stats = process(["/usr/bin/top", "-l", "1", "-n", "0"], timeout=5)
        idle = re.search(r"CPU usage:.*?([0-9.]+)% idle", stats.log)
        if memory.code or stats.code or idle is None:
            raise ValueError("could not measure local CPU and memory")
        megabytes = int(memory.log) / (1024 * 1024)
        free_pct = free_memory_pct()
        return megabytes * free_pct / 100, free_pct, 100 - float(idle[1]), cores * 1000
    if sys.platform == "linux":
        def sample():
            data = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
            return sum(data), sum(data[3:5])
        total_before, idle_before = sample()
        time.sleep(.15)
        total, idle = sample()
        if total == total_before:
            raise ValueError("CPU counter did not advance")
        mem = next(s for s in Path("/proc/meminfo").read_text().splitlines() if s.startswith("MemTotal:"))
        free_pct = free_memory_pct()
        return int(mem.split()[1]) / 1024 * free_pct / 100, free_pct, 100 * (
            1 - (idle - idle_before) / (total - total_before)), cores * 1000
    raise ValueError("host resource measurement is unsupported on this platform")


def _spawn(home, key):
    with (home / f"{key}.worker.log").open("ab") as output:
        return subprocess.Popen([sys.executable, "-m", "paw.execution.scheduler", str(home), key],
                                stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                **detached()).pid


class Scheduler:
    def __init__(self, home, config, *, resources=host_resources, spawn=_spawn):
        validate(config)
        self.home = Path(home).resolve() / "executions"
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config, self.resources, self.spawn = config, resources, spawn

    def execute(self, scope, worktree, argv, task, *, cwd="."):
        try:
            bundle = build(worktree, argv, task.timeout, cwd)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return "unavailable", str(error)
        key = hashlib.sha256(scope.encode() + b"\0" + bundle).hexdigest()
        with closing(_connect(self.home)) as conn:
            known = conn.execute("SELECT * FROM execution WHERE key=?", (key,)).fetchone()
        if known:
            return self._known(known)
        local = None
        if HOST_BACKENDS & self.config["backends"].keys():
            try:
                local = self.resources()
            except (OSError, ValueError, subprocess.SubprocessError):
                log.info("no reliable local execution resource reading")
        possible = []
        for order, (name, cfg) in enumerate(self.config["backends"].items()):
            if self._eligible(name, cfg, task, local) and BACKENDS[name].ready(cfg):
                charge = ((task.timeout + cfg.get("overhead_seconds", 120) + 59) // 60
                          * cfg.get("microusd_per_minute", 0))
                possible.append((name not in HOST_BACKENDS, charge, order, name, cfg))
        if not possible:
            return "pending", "waiting for an eligible isolated backend and sufficient resources"

        now = time.time()
        period = datetime.fromtimestamp(now, UTC)
        month = period.strftime("%Y-%m")
        start = period.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        path = self.home / f"{key}.zip"
        with closing(_connect(self.home)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            known = conn.execute("SELECT * FROM execution WHERE key=?", (key,)).fetchone()
            if known:
                conn.rollback()
                return self._known(known)
            status = conn.execute("SELECT * FROM execution WHERE deadline>? AND "
                                  "(state IN ('reserved','running') OR state='unavailable' AND charge>0)",
                                  (now,)).fetchall()
            spent = conn.execute("SELECT COALESCE(SUM(charge), 0) FROM execution WHERE month=? OR "
                                 "(month<? AND deadline>=?)", (month, month, start)).fetchone()[0]
            paid = conn.execute("SELECT COUNT(*) FROM execution WHERE scope=? AND charge>0", (scope,)).fetchone()[0]
            budget_wait = False
            for _, charge, _, name, cfg in sorted(possible):
                if not self._has_capacity(name, cfg, task, local, status):
                    continue
                used = conn.execute("SELECT COALESCE(SUM(charge), 0) FROM execution WHERE backend=? AND "
                                    "(month=? OR (month<? AND deadline>=?))", (name, month, month, start)).fetchone()[0]
                limit = self.config.get("monthly_budget_microusd", 0)
                if (charge + spent > limit or charge + used > cfg.get("monthly_budget_microusd", limit)
                        or charge > 0 and paid >= self.config.get("max_paid_runs_per_scope", 2)):
                    budget_wait = True
                    continue
                with open(path, "wb", opener=lambda file, flags: os.open(file, flags, 0o600)) as output:
                    output.write(bundle)
                deadline = now + task.timeout + cfg.get("queue_timeout_seconds", 600) + 360
                run_settings = {**cfg, "memory_mb": task.memory_mb, "cpu_millis": task.cpu_millis} if name == "docker" else cfg
                conn.execute("INSERT INTO execution VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    key, scope, "reserved", name, month, charge, task.memory_mb, task.cpu_millis,
                    deadline, task.timeout, json.dumps(run_settings), None, "",
                ))
                conn.commit()
                break
            else:
                reason = "paid execution budget or per-issue limit" if budget_wait else "isolated execution capacity"
                return "pending", f"waiting for {reason}"
        try:
            pid = self.spawn(self.home, key)
        except OSError:
            with closing(_connect(self.home)) as conn:
                conn.execute("UPDATE execution SET state='unavailable', log=? WHERE key=? AND state='reserved'",
                             ("isolated worker could not start", key))
            path.unlink(missing_ok=True)
            return "unavailable", "isolated worker could not start"
        with closing(_connect(self.home)) as conn:
            conn.execute("UPDATE execution SET pid=? WHERE key=? AND state IN ('reserved','running')", (pid, key))
        return "pending", f"isolated execution queued on {name} (reserved {charge} micro-USD)"

    def _eligible(self, name, cfg, task, local):
        return ((name in HOST_BACKENDS or task.allow_offhost) and task.priority >= cfg.get("min_priority", 0)
                and task.timeout <= cfg.get("max_timeout", 3600) and task.memory_mb <= cfg.get("memory_mb", 768)
                and task.cpu_millis <= cfg.get("cpu_millis", 1000)
                and (name not in HOST_BACKENDS or local is not None
                     and local[1] >= self.config.get("min_free_memory_pct", 20)
                     and local[2] <= self.config.get("max_cpu_pct", 80)))

    def _has_capacity(self, name, cfg, task, local, active):
        if sum(row["backend"] == name for row in active) >= cfg.get("slots", 1):
            return False
        if name not in HOST_BACKENDS:
            return True
        peers = [row for row in active if row["backend"] in HOST_BACKENDS]
        return (local[0] >= task.memory_mb + sum(row["memory"] for row in peers)
                and local[3] * (100 - local[2]) / 100 >= task.cpu_millis + sum(row["cpu"] for row in peers))

    def _known(self, row):
        if row["state"] not in {"reserved", "running"}:
            return row["state"], row["log"]
        if row["deadline"] <= time.time() or row["pid"] and not pid_alive(row["pid"]):
            with closing(_connect(self.home)) as conn:
                conn.execute("UPDATE execution SET state='unavailable', log=? WHERE key=? AND state IN ('reserved','running')",
                             ("isolated execution outcome unknown; automatic resubmission disabled", row["key"]))
                current = conn.execute("SELECT state,log FROM execution WHERE key=?", (row["key"],)).fetchone()
            return current["state"], current["log"]
        return "pending", f"isolated execution running on {row['backend']}"


def _connect(home):
    database = home / "ledger.sqlite3"
    with suppress(FileExistsError):
        os.close(os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    conn = sqlite3.connect(database, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(_SCHEMA)
    return conn


def usage(home):
    month = datetime.now(UTC).strftime("%Y-%m")
    root = Path(home) / "executions"
    if not (root / "ledger.sqlite3").is_file():
        return {"month_utc": month, "backends": []}
    with closing(_connect(root)) as conn:
        rows = conn.execute("SELECT backend, state, COUNT(*) AS executions, SUM(charge) AS reserved_microusd "
                            "FROM execution WHERE month=? GROUP BY backend,state ORDER BY backend,state", (month,))
        return {"month_utc": month, "backends": [dict(row) for row in rows]}


def worker(home, key):
    with closing(_connect(home)) as conn:
        if not conn.execute("UPDATE execution SET state='running',pid=? WHERE key=? AND state='reserved' AND deadline>?",
                            (os.getpid(), key, time.time())).rowcount:
            return
        row = conn.execute("SELECT * FROM execution WHERE key=?", (key,)).fetchone()
        archive = home / f"{key}.zip"
        try:
            result = BACKENDS[row["backend"]]().run(key, archive.read_bytes(), row["timeout"],
                                                    json.loads(row["settings"]))
            infrastructure = result.code in (124, 125, 126, 127) or result.code < 0
            state = "passed" if result.code == 0 else "unavailable" if infrastructure else "failed"
            output = result.log
        except Exception as error:
            state, output = "unavailable", f"{row['backend']} execution failed: {type(error).__name__}: {error}"
        conn.execute("UPDATE execution SET state=?,log=? WHERE key=? AND state='running'",
                     (state, output[-MAX_LOG:], key))
        archive.unlink(missing_ok=True)


if __name__ == "__main__":
    worker(Path(sys.argv[1]), sys.argv[2])
