"""Route an issue, and child issues that name it as their parent, to dedicated worker profiles."""

import re

_PARENT = re.compile(r"親\s*[:：]\s*#(\d+)")


URGENT_PRIORITY = 10


def priority(ctx, repo: str, num: int, body: str) -> int:
    """Start higher-priority tasks first: the owner's urgent issues and their children."""
    urgent = set((ctx.repo_cfg.get(repo) or {}).get("urgent") or [])
    parent = _PARENT.search(body or "")
    return URGENT_PRIORITY if num in urgent or (parent and int(parent[1]) in urgent) else 0


def profile(ctx, repo: str, num: int, body: str, stage: str) -> str:
    parent = _PARENT.search(body or "")
    for role in ((ctx.repo_cfg.get(repo) or {}).get("roles") or {}).values():
        owned = set(role.get("issues", []))
        if num in owned or (parent and int(parent[1]) in owned):
            return role.get(stage) or f"paw-{stage}"
    return f"paw-{stage}"
