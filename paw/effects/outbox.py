"""Single-host serialization and recovery of side effects (Teams post, PR comment, push, PR create).

Protocol: record `sent` and commit BEFORE touching the remote. After any crash the
row is `sent`, so the next attempt first asks the remote whether the effect landed
(`find_existing`) and only performs it again if it did not.
"""

import hashlib
import logging
from pathlib import Path
from threading import Lock
from typing import Protocol

from paw.adapters.process import exclusive_lock
from paw.policy.engine import Decision, Verdict
from paw.store.db import now
from paw.store.repo import tx


class NotPermitted(PermissionError):
    pass


class Ambiguous(RuntimeError):
    """The remote may or may not have applied the effect; retrying could duplicate it."""


class NeedsHuman(RuntimeError):
    pass


class PushRejected(NeedsHuman):
    """The remote branch moved in a way paw may not overwrite: the owner decides."""


class Remote(Protocol):
    def find_existing(self, effect_key: str, target: str, payload: str) -> str | None: ...
    def perform(self, effect_key: str, target: str, payload: str) -> str: ...


def effect_key(source_event_id: str, action_type: str, target: str) -> str:
    return f"{source_event_id}:{action_type}:{target}"


_MEMORY_LOCKS = tuple(Lock() for _ in range(64))


def _guard(conn, key):
    # A DB transaction must not span network I/O. Serialize the whole
    # check/send/confirm interval using crash-released, host-local locks.
    # A bounded set of stripes avoids creating a file per historical event.
    slot = hashlib.sha256(key.encode()).digest()[0] % len(_MEMORY_LOCKS)
    filename = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    if not filename:  # shared in-memory SQLite connections are process-local
        return _MEMORY_LOCKS[slot]
    path = Path(filename)
    return exclusive_lock(path.with_name(f".{path.name}.outbox-{slot:02d}.lock"))


def execute(conn, job_id, source_event_id, action_type, target, payload,
            remote: Remote, verdict: Verdict) -> str:
    if verdict.verdict != Decision.AUTO:
        raise NotPermitted(f"{action_type} on {target}: {verdict.verdict.name} {verdict.reasons}")
    key = effect_key(source_event_id, action_type, target)

    with _guard(conn, key):
        return _execute_locked(conn, key, job_id, action_type, target, payload, remote)


def _execute_locked(conn, key, job_id, action_type, target, payload, remote):
    with tx(conn):
        row = conn.execute("SELECT status, remote_ref FROM outbox WHERE effect_key = ?",
                           (key,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO outbox(effect_key, job_id, action_type, target, payload, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (key, job_id, action_type, target, payload, now()),
            )
    if row is not None and row["status"] == "confirmed":
        return row["remote_ref"]
    if row is not None and row["status"] == "unverified":
        raise NeedsHuman(f"{key}: earlier attempt has an unknown outcome")

    landed = remote.find_existing(key, target, payload)
    if landed is not None:
        _confirm(conn, key, landed)
        return landed

    conn.execute(
        "UPDATE outbox SET status = 'sent', attempts = attempts + 1, updated_at = ? WHERE effect_key = ?",
        (now(), key),
    )
    try:
        ref = remote.perform(key, target, payload)
    except Ambiguous as e:
        conn.execute("UPDATE outbox SET status = 'unverified', last_error = ?, updated_at = ? "
                     "WHERE effect_key = ?", (repr(e)[:500], now(), key))
        raise
    except Exception as e:
        conn.execute("UPDATE outbox SET last_error = ?, updated_at = ? WHERE effect_key = ?",
                     (repr(e)[:500], now(), key))
        raise
    _confirm(conn, key, ref)
    return ref


def _confirm(conn, key: str, ref: str) -> None:
    conn.execute(
        "UPDATE outbox SET status = 'confirmed', remote_ref = ?, last_error = NULL, updated_at = ? "
        "WHERE effect_key = ?",
        (ref, now(), key),
    )


def reconcile(conn, remotes: dict[str, Remote]) -> dict[str, int]:
    """Confirm effects that already landed and leave unreachable remotes for retry."""
    result = {"confirmed": 0, "retry": 0}
    rows = conn.execute(
        "SELECT effect_key FROM outbox WHERE status IN ('pending', 'sent')"
    ).fetchall()
    for row in rows:
        key = row["effect_key"]
        with _guard(conn, key):
            # A sender may have confirmed or parked this effect since the scan.
            r = conn.execute(
                "SELECT effect_key, action_type, target, payload FROM outbox "
                "WHERE effect_key = ? AND status IN ('pending', 'sent')", (key,),
            ).fetchone()
            if r is None:
                continue
            try:
                ref = remotes[r["action_type"]].find_existing(r["effect_key"], r["target"], r["payload"])
            except Exception:  # noqa: BLE001 - asked again next tick
                # Record why the key is held without copying remote exception details.
                conn.execute(
                    "UPDATE outbox SET last_error = ?, updated_at = ? "
                    "WHERE effect_key = ? AND status IN ('pending', 'sent') "
                    "AND (last_error IS NULL OR last_error = '')",
                    ("Remote lookup failed; outcome unknown", now(), r["effect_key"]),
                )
                logging.getLogger("paw.outbox").warning(
                    "Remote lookup failed, leaving the effect for the next tick")
                result["retry"] += 1
                continue
            if ref is None:
                result["retry"] += 1
            else:
                _confirm(conn, r["effect_key"], ref)
                result["confirmed"] += 1
    return result
