"""Fill an opted-in issue queue with eligible unassigned work."""

import logging
from collections.abc import Callable

from paw.sources.github_poll import Api

log = logging.getLogger("paw.refill")


class Refill:
    def __init__(self, api: Api, repo_cfg: dict[str, dict], *, me: str,
                 queued: Callable[[str], int], has_job: Callable[[str, int], bool],
                 assign: Callable[[str, int], None]):
        self._api, self._cfg, self._me = api, repo_cfg, me
        self._queued, self._has_job, self._assign = queued, has_job, assign

    def __call__(self) -> list:
        for full, c in self._cfg.items():
            if c.get("refill"):
                self._fill(full, c["refill"], set(c.get("skip_issues") or []))
        return []

    def _fill(self, full: str, rc: dict, skip: set) -> None:
        items = [i for i in self._api(f"/repos/{full}/issues",
                                      {"assignee": "none", "state": "open", "per_page": 100})
                 if self._eligible(full, i, rc, skip)]
        bots = [i for i in items if _is_bot(i)]
        taken = self._take(full, bots, "alert")
        room = min(int(rc.get("max_per_tick", 3)) - taken,
                   int(rc.get("min_queued", 0)) - self._queued(full) - taken)
        big = [i for i in items if not _is_bot(i) and _is_big(i, rc)]
        if room > 0:
            self._take(full, big[:room], "split")

    def _eligible(self, full: str, i: dict, rc: dict, skip: set) -> bool:
        if "pull_request" in i or i.get("assignees") or i["number"] in skip:
            return False
        if _labels(i) & set(rc.get("exclude_labels") or []):
            return False
        if any(p in i["title"] for p in rc.get("exclude_title_patterns") or []):
            return False
        return not self._has_job(full, i["number"])

    def _take(self, full: str, items: list, kind: str) -> int:
        n = 0
        for i in items:
            try:
                self._assign(full, i["number"])
            except Exception as e:  # noqa: BLE001 - one failed assign must not stop the others
                log.warning("refill assign failed",
                            extra={"repo": full, "issue": i["number"], "error": repr(e)})
                continue
            log.info("refill assigned", extra={"repo": full, "issue": i["number"], "kind": kind})
            n += 1
        return n


def _labels(i: dict) -> set:
    return {lb["name"] for lb in i.get("labels") or []}


def _is_bot(i: dict) -> bool:
    user = i.get("user") or {}
    return user.get("type") == "Bot" or user.get("login", "").endswith("[bot]")


def _is_big(i: dict, rc: dict) -> bool:
    return bool(_labels(i) & set(rc.get("split_labels") or [])) or any(
        p in i["title"] for p in rc.get("split_title_patterns") or [])
