"""Optional local navigation for implementation tasks. No file contents in the prompt."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import stat

from paw.index.structure import occurrences

_FIELDS = "[1-based touches_paths index,D=def/R=ref,lines...]. Verify by reading.\n"
_IDENTIFIER = re.compile(r"`([A-Za-z_]\w{1,47})`|(?<!\w)([A-Za-z_]\w{1,47})\(", re.ASCII)
_LIMIT = 65536


def _snapshot(root, path):
    # The worker runs outside Pi's sandbox. Open one component at a time and
    # pin directory descriptors so a symlink swap cannot redirect a read.
    if not isinstance(path, str) or len(path) > 240 or not path.endswith(
            (".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")):
        return
    parts = path.split("/")
    if any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", p)
           or p.lower() in {"credentials", "secrets"} for p in parts):
        return
    flags = os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = None
        for directory in (root, *parts[:-1]):
            parent = os.open(directory, flags | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _LIMIT:
                return
            data = file.read(_LIMIT + 1)
            if len(data) <= _LIMIT:
                return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def hint(root: Path, body: str) -> str:
    """Return a compact, optional set of locations for explicitly named symbols."""
    marker = "\n\nSpec:\n"
    if os.open not in os.supports_dir_fd or body.count(marker) != 1:
        return ""
    try:
        spec, _ = json.JSONDecoder().raw_decode(body.split(marker, 1)[1])
    except (ValueError, RecursionError):
        return ""
    if not isinstance(spec, dict) or not isinstance(spec.get("touches_paths"), list):
        return ""
    criteria = spec.get("acceptance", [])
    if not isinstance(criteria, list):
        return ""
    names = {}
    for text in [spec.get("summary"), *criteria[:12]]:
        if isinstance(text, str):
            for match in _IDENTIFIER.finditer(text[:2048]):
                names[match[1] or match[2]] = None
    if not names:
        return ""
    rows = set()
    for number, path in enumerate(spec["touches_paths"][:6], 1):
        try:
            source = _snapshot(root, path)
            if not source:
                continue
            sites = occurrences(path, source)
        except (OSError, ValueError, RecursionError, SyntaxError, OverflowError):
            continue
        for name in list(names)[:4]:
            for hit in sites.get(name, ()):
                rows.add((hit.kind != "definition", number, hit.line, name))
    return _grouped(rows)


def _grouped(rows):
    """Pack complete line numbers only, keeping definitions ahead of references."""
    if not rows:
        return ""
    names = {row[3] for row in rows}
    single = len(names) == 1
    label = f"{next(iter(names))} sites" if single else "sites by name"
    prefix = f"Optional {label} {_FIELDS}"
    groups = {}
    by_name = {}
    packed = ""
    for ref, number, line, name in sorted(rows):
        key = (name, number, ref)
        if key not in groups:
            groups[key] = [number, "R" if ref else "D"]
            by_name.setdefault(name, []).append(groups[key])
        groups[key].append(line)
        # Bound serialization work even for thousands of hits in one file.
        data = by_name[name] if single else by_name
        candidate = json.dumps(data, separators=(",", ":"))
        if len(prefix) + len(candidate) > 256:  # identifiers and JSON are ASCII
            prefix = f"Partial {label} {_FIELDS}"
            break
        packed = candidate
    return prefix + packed if packed else ""
