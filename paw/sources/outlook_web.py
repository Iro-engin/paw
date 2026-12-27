"""Outlook web inbox read through agent-browser in a visible window (headless Outlook renders no
message list). Reads only: nothing is sent, moved, flagged or marked read.

GitHub notification mails are skipped (GitHub is read directly). Azure Monitor alerts share one
thread per alert rule, so a rule firing every few minutes adds to one open job instead of many.
"""

import hashlib
import json
import re

from paw.events.schema import Event
from paw.sources.page_refresh import swap_page
from paw.sources.teams_parse import AuthRequired
from paw.store import repo

SEEN_KEY = "mail:seen"
KEEP = 1000
_PREFIX = re.compile(r"^(?:(?:未読|折りたたみ済み|フラグ付き|重要度 高|添付ファイルあり)\s+)+")
_GITHUB = re.compile(r"\[[\w.-]+/[\w.-]+\]")
_ALERT = re.compile(r"Azure Monitor Alert (?P<rule>\S+) on ")


def _fingerprint(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:32]


def parse_items(items: list[dict]) -> list[Event]:
    events = []
    for it in items:
        label = _PREFIX.sub("", it.get("label") or "").strip()
        if not label or _GITHUB.search(label):
            continue
        alert = _ALERT.search(label)
        if alert:
            thread, sender = f"mail:alert:{alert['rule']}", "Azure Monitor"
        else:
            thread = f"mail:conv:{it.get('id') or _fingerprint(label)}"
            sender = label.split(" ", 2)[0] + (" " + label.split(" ", 2)[1] if " " in label else "")
        events.append(Event(event_id=f"mail:{_fingerprint(label)}", source="mail", kind="mail",
                            thread_key=thread, actor=sender, body=label, occurred_at="", url=""))
    return events


class OutlookMail:
    def __init__(self, conn, fetch):
        self._conn, self._fetch = conn, fetch
        self._pending = None

    def __call__(self):
        events = parse_items(self._fetch())
        raw = repo.get_cursor(self._conn, SEEN_KEY)
        seen = json.loads(raw) if raw else None
        ids = [e.event_id for e in events]
        self._pending = json.dumps(([*seen, *ids] if seen is not None else ids)[-KEEP:])
        if seen is None:
            return []
        known = set(seen)
        return [e for e in events if e.event_id not in known]

    def commit(self):
        if self._pending is not None:
            repo.set_cursor(self._conn, SEEN_KEY, self._pending)
            self._pending = None


_READ_LIST = ('JSON.stringify([...document.querySelectorAll("[role=option]")].map(e => '
              '({id: e.getAttribute("data-convid") || "", label: (e.getAttribute("aria-label") || "")'
              '.replace(/\\s+/g, " ")})))')


class AgentBrowserOutlook:
    """Read the already-open inbox; open it (in a visible window) only when it is not there."""

    URL = "https://outlook.office.com/mail/inbox"

    def __init__(self, run, session="outlook", refresh=None):
        self._run, self._session, self._refresh = run, session, refresh

    def _ab(self, *args):
        return self._run(["agent-browser", "--session", self._session,
                          "--session-name", self._session, *args])

    def _url(self):
        try:
            url = self._ab("get", "url")
        except Exception:
            url = ""
        if "login.microsoftonline.com" in url:
            raise AuthRequired("Outlook is signed out: sign in to the agent-browser outlook session")
        return url

    def __call__(self):
        swap_page(self._ab, self._refresh, self._session)
        if "/mail" not in self._url():
            self._ab("--headed", "open", self.URL)
            self._ab("wait", "4000")
            self._url()
        out = json.loads(self._ab("eval", _READ_LIST))
        return json.loads(out) if isinstance(out, str) else out
