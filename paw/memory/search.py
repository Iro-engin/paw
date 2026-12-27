"""Bounded read-only lookup on the controller's configured experience database."""
from contextlib import closing
from datetime import UTC, datetime
from heapq import nlargest
from pathlib import Path
import re
import sqlite3

from paw.memory.store import _CREDENTIAL


def references(database, repo, query):
    """Return up to three cited examples or abstain. No prompt-derived database paths."""
    if not database or not repo:
        return []
    terms = list(dict.fromkeys(re.findall(r"\w{3,64}", query[:4096].casefold())))[:24]
    if not terms:
        return []
    try:
        path = Path(database)
        if not path.is_absolute() or path.resolve() != path or not path.is_file():
            return []
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            budget = iter(range(2000))
            db.set_progress_handler(lambda: int(next(budget, None) is None), 1000)
            rows = db.execute("""
                SELECT id, kind, citing, "commit", source, expires_at
                FROM experiences WHERE repo COLLATE BINARY = ? AND approved=1
                AND length(source) BETWEEN 1 AND 320 AND length(citing) BETWEEN 1 AND 160
                AND length(kind) BETWEEN 1 AND 40 AND length("commit") BETWEEN 1 AND 64
                AND length(expires_at) BETWEEN 1 AND 48
            """, (repo,))
            return [item for _, _, item in nlargest(3, _rank(rows, terms, datetime.now(UTC)),
                                                   key=lambda entry: entry[:2])]
    except (ValueError, TypeError, OSError, RuntimeError, sqlite3.Error):
        return []


def _rank(rows, terms, now):
    for key, kind, citing, commit, source, expiry in rows:
        fields = (kind, citing, commit, source, expiry)
        if any(not isinstance(v, str) or "\x00" in v or not v.strip() or _CREDENTIAL.search(v) for v in fields):
            continue
        try:
            if datetime.fromisoformat(expiry) <= now:
                continue
        except (ValueError, TypeError):
            continue
        text = " ".join((kind, citing, source)).casefold()
        score = sum(term in text for term in terms)
        if score:
            yield score, key, dict(kind=kind, citing=citing, commit=commit, source=source)
