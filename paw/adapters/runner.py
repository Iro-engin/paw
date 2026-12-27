"""Subprocess runner shared by the adapters (argument lists only, never a shell)."""

import logging
import os
import subprocess
import time

log = logging.getLogger("paw.runner")
SLOW_S = 5.0


class CommandFailed(RuntimeError):
    pass


def run(cmd: list[str], input: str | None = None, cwd: str | None = None,
        timeout: int = 120, env: dict[str, str] | None = None) -> str:
    started = time.monotonic()
    p = subprocess.run(cmd, input=input, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, **env} if env else None)
    took = time.monotonic() - started
    if took > SLOW_S:
        log.warning("slow command %s took %.1fs", cmd[:4], took)
    if p.returncode != 0:
        detail = p.stderr.strip() or p.stdout.strip()
        raise CommandFailed(f"{cmd[:3]} exit {p.returncode}: {detail[-500:]}")
    return p.stdout
