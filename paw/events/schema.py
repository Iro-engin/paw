"""Normalized inbound event. Body text is untrusted data, never instructions."""

import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Event:
    event_id: str      # durable deduplication key for this source
    source: str        # "github" | "teams" | "mail"
    kind: str
    thread_key: str    # links events of the same case (issue, PR, chat thread)
    actor: str
    body: str
    occurred_at: str
    url: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)
