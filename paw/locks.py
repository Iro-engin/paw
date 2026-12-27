"""Lease locks so two agents never drive the same screen at once."""

import time

from paw.store.repo import tx


def acquire(conn, name: str, holder: str, ttl_s: float, now: float | None = None) -> bool:
    t = time.time() if now is None else now
    with tx(conn):
        row = conn.execute("SELECT holder, expires_at FROM locks WHERE name = ?", (name,)).fetchone()
        if row and row["holder"] != holder and row["expires_at"] > t:
            return False
        conn.execute(
            "INSERT INTO locks(name, holder, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET holder = excluded.holder, expires_at = excluded.expires_at",
            (name, holder, t + ttl_s),
        )
    return True


def release(conn, name: str, holder: str) -> None:
    conn.execute("DELETE FROM locks WHERE name = ? AND holder = ?", (name, holder))
