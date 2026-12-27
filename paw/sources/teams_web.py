"""Teams mentions from the web client's Activity feed, read with agent-browser (reads only).

The first scan records the feed as already seen, so old mentions do not become jobs.
"""

import json

from paw.sources.page_refresh import swap_page
from paw.sources.teams_parse import WEB_PROFILE, AuthRequired, UiChanged, parse_mentions, to_events
from paw.store import repo

SEEN_KEY = "teams:seen"
FEED_TRIES = 4      # the feed renders a moment after the Activity click
KEEP = 500


class TeamsMentions:
    def __init__(self, conn, fetch, profile=WEB_PROFILE):
        self._conn, self._fetch, self._profile = conn, fetch, profile
        self._pending = None

    def __call__(self):
        events = to_events(parse_mentions(self._fetch(), self._profile))
        raw = repo.get_cursor(self._conn, SEEN_KEY)
        seen = json.loads(raw) if raw else None
        ids = [e.event_id for e in events]
        self._pending = json.dumps(([*seen, *ids] if seen is not None else ids)[-KEEP:])
        if seen is None:
            return []
        return [e for e in events if e.event_id not in set(seen)]

    def commit(self):
        if self._pending is not None:
            repo.set_cursor(self._conn, SEEN_KEY, self._pending)
            self._pending = None


class AgentBrowserTeams:
    """Open the Activity feed in the owner's signed-in `teams` session and return its elements."""

    URL = "https://teams.cloud.microsoft/"

    def __init__(self, run, session="teams", refresh=None):
        self._run, self._session, self._refresh = run, session, refresh

    def _ab(self, *args):
        return self._run(["agent-browser", "--session", self._session,
                          "--session-name", self._session, *args])

    def _refs(self, *flags):
        return json.loads(self._ab("snapshot", *flags, "--json"))["data"]["refs"]

    def __call__(self):
        swap_page(self._ab, self._refresh, self._session)
        self._ab("open", self.URL)
        self._ab("wait", "--load", "networkidle")
        if "login.microsoftonline.com" in self._ab("get", "url"):
            raise AuthRequired("Teams web is signed out: sign in to the agent-browser teams session")
        button = next((r for r, e in self._refs("-i").items()
                       if e.get("role") == "button" and e.get("name", "").startswith("アクティビティ")),
                      None)
        if button is None:
            raise UiChanged("Activity button not found")
        self._ab("click", f"@{button}")
        for _ in range(FEED_TRIES):
            self._ab("wait", "1500")
            elements = list(self._refs().values())
            if any(e.get("role") == "listbox" and e.get("name") == "アクティビティ" for e in elements):
                return elements
        return elements
