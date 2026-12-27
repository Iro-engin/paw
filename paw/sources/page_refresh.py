"""Keep a long-lived agent-browser page's memory bounded by swapping it for a fresh page in the
same session.

Re-opening or reloading the same URL keeps the same renderer process, and its memory only grows
(measured on Teams: a reload took the renderer from 875 MB to 1.1 GB). Opening about:blank first
makes Chrome start a new renderer and end the old one; the caller then opens its URL again as on
any tick. The session, its profile and the sign-in are untouched: the session is never closed
(that can lose the sign-in) and its state is never copied anywhere.

Memory is the footprint `top` reports (the MEM column, as Activity Monitor shows), which counts
compressed memory; RSS does not.
"""

import logging
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from paw.store import repo

log = logging.getLogger("paw.page_refresh")

PID_DIR = Path.home() / ".agent-browser"
TOP = ["top", "-l", "1", "-stats", "pid,ppid,mem,command"]
_ROW = re.compile(r"^\s*(\d+)\s+(\d+)\s+([\d.]+)([BKMGT])[+-]?\s+(.*)$")
_MB = {"B": 1 / 1024 / 1024, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}


def parse_top(text: str) -> list[tuple[int, int, float, str]]:
    rows = []
    for line in text.splitlines():
        m = _ROW.match(line)
        if m:
            rows.append((int(m[1]), int(m[2]), float(m[3]) * _MB[m[4]], m[5]))
    return rows


def tree_mem_mb(rows, daemon_pid: int) -> int:
    """The Chrome the agent-browser daemon started plus every process under it."""
    inside = {pid for pid, ppid, _, cmd in rows if ppid == daemon_pid and "Chrom" in cmd}
    grew = True
    while grew:
        more = {pid for pid, ppid, _, _ in rows if ppid in inside and pid not in inside}
        inside |= more
        grew = bool(more)
    return round(sum(mb for pid, _, mb, _ in rows if pid in inside))


def top_once(run) -> Callable[[], list]:
    """One `top` read shared by every session in a tick (it takes about a second)."""
    cache = []

    def read():
        if not cache:
            cache.append(parse_top(run(TOP)))
        return cache[0]
    return read


def session_mem(top: Callable[[], list], session: str, pid_dir: Path = PID_DIR) -> Callable:
    def measure():
        return tree_mem_mb(top(), int((pid_dir / f"{session}.pid").read_text().strip()))
    return measure


class CursorStamp:
    """When the page was last swapped, kept across ticks (each tick is a new process)."""

    def __init__(self, conn, key):
        self._conn, self._key = conn, key

    def get(self) -> float | None:
        raw = repo.get_cursor(self._conn, self._key)
        return float(raw) if raw else None

    def set(self, value: float) -> None:
        repo.set_cursor(self._conn, self._key, repr(value))


class PageRefresh:
    def __init__(self, stamp, every_s=None, limit_mb=None, mem_mb=None, clock=None):
        self._stamp, self._every, self._limit = stamp, every_s, limit_mb
        self._mem, self._clock = mem_mb, clock or time.time

    def due(self) -> str | None:
        now, last = self._clock(), self._stamp.get()
        if last is None:
            self._stamp.set(now)
        elif self._every and now - last >= self._every:
            return f"open for {round((now - last) / 60)} min"
        if self._limit and self._mem is not None:
            try:
                mb = self._mem()
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
                log.warning("page memory unreadable, no refresh this tick: %r", e)
                return None
            if mb > self._limit:
                return f"memory {mb} MB over {self._limit} MB"
        return None

    def done(self) -> None:
        self._stamp.set(self._clock())


def swap_page(ab: Callable, refresh: PageRefresh | None, session: str) -> bool:
    """Blank the page when a refresh is due; the caller re-opens its URL right after."""
    reason = refresh.due() if refresh else None
    if reason is None:
        return False
    log.info("refreshing the %s page (%s)", session, reason)
    ab("open", "about:blank")
    refresh.done()
    return True


def from_config(conn, section: dict, top: Callable[[], list], pid_dir: Path = PID_DIR,
                clock=None) -> PageRefresh | None:
    every_min, limit = section.get("refresh_every_min"), section.get("mem_limit_mb")
    if not every_min and not limit:
        return None
    session = section["session"]
    return PageRefresh(CursorStamp(conn, f"{session}:refreshed_at"),
                       every_s=every_min * 60 if every_min else None, limit_mb=limit,
                       mem_mb=session_mem(top, session, pid_dir), clock=clock)
