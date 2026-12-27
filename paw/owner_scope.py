"""Files only the owner can change, and the change a worker proposes for them."""

# paw reserves instruction files for the owner, regardless of the worker's filesystem access.
PROTECTED_BASENAMES = frozenset({"agents.md", "claude.md", "soul.md", ".cursorrules"})


def owner_only(paths) -> list[str]:
    return [p for p in paths or [] if p.rsplit("/", 1)[-1].lower() in PROTECTED_BASENAMES]


def worker_spec(spec: dict | None) -> tuple[dict | None, list[str]]:
    """The spec without the files a worker cannot write, and those files."""
    if not spec:
        return spec, []
    owned = owner_only(spec.get("touches_paths"))
    if not owned:
        return spec, []
    return {**spec, "touches_paths": [p for p in spec["touches_paths"] if p not in owned]}, owned


# Use a distinct heading to find a proposed change to owner-only instructions.
OWNER_CHANGES_HEADING = "## オーナーが直す変更"
OWNER_CHANGES_MAX = 4000


def owner_changes(output: str | None) -> str | None:
    """The worker's proposal for the owner's files: the text after the last heading."""
    if not output or OWNER_CHANGES_HEADING not in output:
        return None
    text = output.rsplit(OWNER_CHANGES_HEADING, 1)[1].strip()
    return text[:OWNER_CHANGES_MAX] or None
