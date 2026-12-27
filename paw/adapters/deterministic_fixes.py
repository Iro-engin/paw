"""Conservative fixes for a freshly generated, unreviewed Python test draft."""
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import tempfile

from paw.orchestrator import red_context, tdd


@dataclass(frozen=True)
class Fix:
    rule: str
    before: str
    content: bytes


def propose(source, name):
    """An exact Markdown envelope is transport noise. Never guess at Python edits."""
    if len(source) > 32_000 or not re.fullmatch(tdd.FILE, name):
        return None
    wrapper = re.fullmatch(rb"```(?:python|py)\r?\n(.+?\n)```(?:\r?\n)?", source, re.S)
    if not wrapper or b"```" in wrapper[1]:
        return None
    try:
        compile(wrapper[1], name, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return Fix("unwrap_python_test", sha256(source).hexdigest(), wrapper[1])


def repair_new_red(workspace, target, request):
    """Called only for an initially absent RED target. Always followed by regular gates."""
    if not re.fullmatch(tdd.FILE, target) or request.startswith("Review saved RED "):
        return False
    root = Path(workspace).resolve()
    path = root / target
    if not path.is_file() or path.resolve() != path:
        return False
    info = path.stat()
    if info.st_nlink != 1 or info.st_size > 32_000:
        return False
    fix = propose(path.read_bytes(), target)
    if not fix or red_context.preflight(root, target, request) != "RED_SYNTAX:1":
        return False
    # Do not import or execute the draft, and never stage a candidate in the source tree.
    with tempfile.TemporaryDirectory(prefix="paw-red-check-") as tmp:
        check = Path(tmp).resolve()
        candidate = check / target
        candidate.parent.mkdir()
        candidate.write_bytes(fix.content)
        if red_context.constant_lines(candidate):
            return False
        # Resolve imports against the actual product through the normal preflight below.
        if red_context.preflight(root, target, request, draft_root=check):
            return False
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".paw-draft-", delete=False) as out:
        pending = Path(out.name)
        out.write(fix.content)
    try:
        pending.chmod(stat.S_IMODE(info.st_mode) & 0o777)
        if (path.resolve() != path or path.stat().st_nlink != 1
                or path.stat().st_ino != info.st_ino or sha256(path.read_bytes()).hexdigest() != fix.before):
            return False
        os.replace(pending, path)
        return True
    finally:
        pending.unlink(missing_ok=True)
