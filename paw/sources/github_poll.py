"""Poll GitHub notifications. Non-allowlisted repos are dropped before anything is stored.

The cursor (latest `updated_at` seen) is committed by scan_all only after the batch
was ingested, so a crash between fetch and ingest re-reads instead of losing events.
"""

import json
import re
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlencode

from paw.events.schema import Event
from paw.store import repo

Api = Callable[[str, dict], list[dict]]
_SUBJECT_URL = re.compile(r"/repos/(?P<repo>[^/]+/[^/]+)/(?P<kind>issues|pulls)/(?P<num>\d+)$")
_WEB_KIND = {"issues": "issues", "pulls": "pull"}


def gh_command(path: str, params: dict) -> list[str]:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return ["gh", "api", "--paginate", "--slurp", f"{path}?{query}" if query else path]


def parse_slurp(stdout: str) -> list[dict]:
    return [item for page in json.loads(stdout) for item in page]


def gh_api(path: str, params: dict) -> list[dict]:
    out = subprocess.run(gh_command(path, params), capture_output=True, text=True,
                         check=True, timeout=60)
    return parse_slurp(out.stdout)


class Source:
    def __init__(self, conn, api: Api, allow_repos: set[str], name: str = "github"):
        self._conn = conn
        self._api = api
        self._allow = frozenset(allow_repos)
        self._name = name
        self._pending: str | None = None

    def __call__(self) -> list[Event]:
        since = repo.get_cursor(self._conn, self._name)
        notes = self._api("/notifications", {"participating": "true", "since": since})
        self._pending = max((n["updated_at"] for n in notes), default=None)
        return [e for n in notes if (e := self._to_event(n)) is not None]

    def commit(self) -> None:
        if self._pending is not None:
            repo.set_cursor(self._conn, self._name, self._pending)
            self._pending = None

    def _to_event(self, n: dict) -> Event | None:
        full = n["repository"]["full_name"]
        if full not in self._allow:
            return None
        m = _SUBJECT_URL.search(n["subject"].get("url") or "")
        if m is None:
            return None
        num = m["num"]
        return Event(
            event_id=f"gh:{full}:{n['reason']}:{n['subject']['type']}:{num}:{n['updated_at']}",
            source="github", kind=n["reason"], thread_key=f"gh:{full}#{num}",
            actor="", body=n["subject"]["title"], occurred_at=n["updated_at"],
            url=f"https://github.com/{full}/{_WEB_KIND[m['kind']]}/{num}",
        )


class AssignedIssues:
    """Open issues assigned to me. Needed because self-assignment sends no notification."""

    def __init__(self, conn, api: Api, repos: list[str], me: str,
                 labels: dict[str, str] | None = None):
        self._labels = labels or {}
        self._conn = conn
        self._api = api
        self._repos = list(repos)
        self._me = me
        self._pending: dict[str, str] = {}

    def __call__(self) -> list[Event]:
        events = []
        for full in self._repos:
            since = repo.get_cursor(self._conn, f"assigned:{full}")
            items = self._api(f"/repos/{full}/issues",
                              {"assignee": self._me, "state": "open", "since": since,
                               "labels": self._labels.get(full)})
            latest = max((i["updated_at"] for i in items), default=None)
            if latest:
                self._pending[full] = latest
            events += [Event(
                event_id=f"gh:{full}:assigned:Issue:{i['number']}:{i['updated_at']}",
                source="github", kind="assign", thread_key=f"gh:{full}#{i['number']}",
                actor=i["user"]["login"], body=i["title"], occurred_at=i["updated_at"],
                url=i["html_url"],
            ) for i in items if "pull_request" not in i]
        return events

    def commit(self) -> None:
        for full, cursor in self._pending.items():
            repo.set_cursor(self._conn, f"assigned:{full}", cursor)
        self._pending.clear()


class OpenIssues:
    """One job per open issue in an opted-in repository, regardless of assignee."""

    def __init__(self, conn, api: Api, repository: str, label: str | None = None):
        self._conn, self._api, self._repository, self._label = conn, api, repository, label
        self._key = f"open-issues:{repository}"
        self._latest = None

    def __call__(self) -> list[Event]:
        since = repo.get_cursor(self._conn, self._key)
        # GitHub timestamps have second precision. Re-read the boundary before deduplication.
        if since:
            since = (datetime.fromisoformat(since) - timedelta(seconds=1)).isoformat()
        full = self._repository
        issues = self._api(f"/repos/{full}/issues", {
            "state": "open", "labels": self._label, "since": since, "per_page": 100,
        })
        self._latest = max((issue["updated_at"] for issue in issues), default=None)
        return [Event(
            event_id=f"gh:{full}:open-issue:{issue['number']}", source="github", kind="open",
            thread_key=f"gh:{full}#{issue['number']}", actor=(issue.get("user") or {}).get("login", ""),
            body=issue["title"], occurred_at=issue["updated_at"], url=issue["html_url"],
        ) for issue in issues if "pull_request" not in issue]

    def commit(self) -> None:
        previous = repo.get_cursor(self._conn, self._key)
        if self._latest and (not previous or self._latest > previous):
            repo.set_cursor(self._conn, self._key, self._latest)


class ReviewRequests:
    """Open PRs where the owner's review is requested, one event per head commit, so a
    re-request after new pushes is reviewed again. Drafts wait until they are ready."""

    def __init__(self, search, meta, *, allow_repos, asked=None):
        self._search = search          # () -> [{"repository": {"nameWithOwner"}, "number"}]
        self._meta = meta              # (repo, number) -> PrMeta
        self._allow = frozenset(allow_repos)
        # (repo, number) -> True when a comment @mentions the owner asking for a review after the
        # owner's last review. : re-review asks came as mentions and were never read.
        self._asked = asked

    def _candidates(self):
        seen = set()
        for pr in self._search(["--review-requested=@me", "--state=open"]):
            key = (pr["repository"]["nameWithOwner"], pr["number"])
            seen.add(key)
            yield key
        if self._asked is None:
            return
        for pr in self._search(["--mentions=@me", "--state=open"]):
            key = (pr["repository"]["nameWithOwner"], pr["number"])
            if key not in seen and key[0] in self._allow and self._asked(*key):
                seen.add(key)
                yield key

    def __call__(self) -> list[Event]:
        events = []
        for full, num in self._candidates():
            if full not in self._allow:
                continue
            m = self._meta(full, num)
            if m.draft or m.state != "open":
                continue
            events.append(Event(
                event_id=f"ghrr:{full}#{num}:{m.head_sha}", source="github",
                kind="review_request", thread_key=f"review:{full}#{num}", actor=m.author,
                body=m.title, occurred_at="", url=f"https://github.com/{full}/pull/{num}"))
        return events
