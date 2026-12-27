"""Read a scheduler pulse without advancing the cursor."""
import json
import sqlite3
from contextlib import closing, suppress
from datetime import datetime, timezone

from paw.store import repo


def read_pulse(conn):
    # Keep the caller's row factory intact even for a plain SQLite connection.
    with closing(conn.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        raw = repo.get_cursor(cursor, "scheduler:last_tick")
    with suppress(ValueError, TypeError, KeyError, OverflowError):
        data = json.loads(raw)
        at = datetime.fromisoformat(data["at"])
        status = data["status"]
        if at.tzinfo is None or status not in ("running", "completed", "failed"):
            return None, "unknown"
        return at.astimezone(timezone.utc), status
    return None, "unknown"
