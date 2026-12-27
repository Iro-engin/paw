"""Send a Teams message through a screen driver with pre/post checks (FR-043).

Teams posts carry no id we can read, so "did it land?" is answered by finding our
own message with the same text in the chat. Auto-send templates must therefore
include a job / PR identifier so two different sends never share a body.
"""

import hashlib
from typing import Protocol

from paw.effects.outbox import Ambiguous
from paw.policy.engine import TEAMS_SELF
from paw.sources.teams_parse import UiChanged


class SendUnverified(Ambiguous):
    pass


class TargetForbidden(PermissionError):
    pass


class ScreenDriver(Protocol):
    def open_chat(self, chat: str) -> str: ...
    def recent_messages(self, chat: str) -> list[tuple[str, str]]: ...
    def send(self, text: str) -> None: ...


def _ref(chat: str, text: str) -> str:
    return f"teams:{chat}:{hashlib.sha256(text.encode()).hexdigest()[:16]}"


class TeamsRemote:
    """Send only to the owner's authenticated self-chat."""

    def __init__(self, driver: ScreenDriver, me: str, self_chat: str):
        self._d = driver
        self._me = me
        self._self_chat = self_chat

    def _chat_for(self, target: str) -> str:
        if target != TEAMS_SELF:
            raise TargetForbidden(f"Teams target {target!r} is not the owner's self-chat")
        return self._self_chat

    def find_existing(self, effect_key: str, target: str, payload: str) -> str | None:
        chat = self._chat_for(target)
        mine = [t for who, t in self._d.recent_messages(chat) if who == self._me]
        return _ref(target, payload) if payload in mine else None

    def perform(self, effect_key: str, target: str, payload: str) -> str:
        chat = self._chat_for(target)
        header = self._d.open_chat(chat)
        if header != chat:
            raise UiChanged(f"expected chat {chat!r}, screen shows {header!r}")
        self._d.send(payload)
        if self.find_existing(effect_key, target, payload) is None:
            raise SendUnverified(f"message to {target!r} not visible after sending")
        return _ref(target, payload)
