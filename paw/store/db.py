"""SQLite (WAL) connection. SQL stays within the PostgreSQL-compatible subset."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

_MIGRATIONS = Path(__file__).parent / "migrations"


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    for sql in sorted(_MIGRATIONS.glob("*.sql")):
        conn.executescript(sql.read_text())
    return conn


def now() -> str:
    return datetime.now(UTC).isoformat()
