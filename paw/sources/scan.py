"""Run every source; a failure in one is recorded and never stops the others."""

import logging
from collections.abc import Callable

from paw.events.schema import Event
from paw.sources.teams_parse import AuthRequired, UiChanged
from paw.store import repo
from paw.store.db import now

log = logging.getLogger("paw.scan")


def scan_all(conn, sources: dict[str, Callable[[], list[Event]]]) -> dict[str, str]:
    result = {}
    for name, fetch in sources.items():
        status, detail = "ok", None
        try:
            created = sum(repo.ingest_event(conn, e)[1] for e in fetch())
            detail = f"new_jobs={created}"
            commit = getattr(fetch, "commit", None)
            if commit is not None:
                commit()
        except AuthRequired as e:
            status, detail = "auth_required", str(e)
        except UiChanged as e:
            status, detail = "ui_changed", str(e)
        except Exception as e:
            status, detail = "error", repr(e)
            log.warning("scan failed", extra={"source": name, "error": repr(e)})
        _record(conn, name, status, detail)
        result[name] = status
    return result


def _record(conn, source, status, detail):
    conn.execute(
        "INSERT INTO source_health(source, status, detail, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET status = excluded.status, "
        "detail = excluded.detail, updated_at = excluded.updated_at",
        (source, status, detail, now()),
    )
