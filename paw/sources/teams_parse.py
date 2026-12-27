"""Turn an accessibility snapshot of the Teams activity feed into mention events.

The screen layout is described by a profile (DEFAULT_PROFILE or YAML), so a Teams UI
update means editing the profile, not the code. Element shape: {"role", "name"}.
"""

import hashlib
import re
from dataclasses import dataclass

from paw.events.schema import Event

DEFAULT_PROFILE = {
    "login_markers": ["Sign in", "Pick an account", "サインイン", "アカウントを選択"],
    "feed_anchor": {"role": "list", "name": r"(Activity|アクティビティ)"},
    "item_role": "listitem",
    "mention_patterns": [
        r"^(?P<sender>.+?) mentioned you in (?P<chat>.+?), (?P<time>[^,]+), (?P<body>.*)$",
        r"^(?P<sender>.+?) さんが (?P<chat>.+?) であなたをメンションしました, (?P<time>[^,]+), (?P<body>.*)$",
    ],
    "non_mention_patterns": [r" reacted to ", r" liked ", r"リアクション"],
}


# New Teams on the web (teams.cloud.microsoft), read through an agent-browser snapshot.
# Items read "<sender> さんが[スレッドで|チャットで]あなたにメンションしました <body> <team> <channel> <time>".
WEB_PROFILE = {
    "login_markers": DEFAULT_PROFILE["login_markers"],
    "feed_anchor": {"role": "listbox", "name": r"^アクティビティ$"},
    "item_role": "option",
    "mention_patterns": [
        r"^(?P<sender>.+?) さんが(?:スレッドで|チャットで)?あなたにメンションしました "
        r"(?P<body>.+) (?P<chat>\S+ \S+) (?P<time>\S+)$",
    ],
    "non_mention_patterns": [r" さんが .+ をメンションしました", r"リアクション", r"返信しました",
                             r"いいね"],
}


class AuthRequired(RuntimeError):
    pass


class UiChanged(RuntimeError):
    pass


@dataclass(frozen=True)
class Mention:
    sender: str
    chat: str
    time: str
    body: str


def parse_mentions(elements: list[dict], profile: dict) -> list[Mention]:
    names = [e.get("name", "") for e in elements]
    if any(n.strip() in profile["login_markers"] for n in names):
        raise AuthRequired("Teams is showing a sign-in screen")

    anchor = profile["feed_anchor"]
    if not any(e.get("role") == anchor["role"] and re.search(anchor["name"], e.get("name", ""))
               for e in elements):
        raise UiChanged("activity feed anchor not found")

    patterns = [re.compile(p) for p in profile["mention_patterns"]]
    skip = [re.compile(p) for p in profile["non_mention_patterns"]]
    items = [e["name"] for e in elements if e.get("role") == profile["item_role"]]
    mentions, unknown = [], 0
    for text in items:
        m = next((m for p in patterns if (m := p.match(text))), None)
        if m:
            mentions.append(Mention(**{k: m[k].strip() for k in ("sender", "chat", "time", "body")}))
        elif not any(s.search(text) for s in skip):
            unknown += 1
    if items and not mentions and unknown == len(items):
        raise UiChanged(f"{unknown} feed items match no known layout")
    return mentions


def _fingerprint(m: Mention) -> str:
    # Relative times ("10:32" -> "Yesterday") change daily, so they are excluded.
    raw = "\x1f".join([m.chat, m.sender, " ".join(m.body.split())])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def to_events(mentions: list[Mention]) -> list[Event]:
    return [
        Event(event_id=f"teams:{_fingerprint(m)}", source="teams", kind="mention",
              thread_key=f"teams:chat:{m.chat}", actor=m.sender, body=m.body,
              occurred_at=m.time, url="")
        for m in mentions
    ]
