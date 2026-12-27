"""Build a deterministic snapshot of exactly the code given to an executor."""

import io
import json
import re
import stat
import subprocess
import zipfile
from pathlib import Path

from paw.execution.guest import MAX_ARCHIVE, MAX_FILES, MAX_SOURCE

_SECRET_NAMES = {".git", ".ssh", ".tailscale", ".npmrc", ".pypirc", ".netrc", ".git-credentials",
                 "credentials", "secrets", ".aws", ".azure", ".config", ".gnupg", ".docker", ".venv"}
_SECRET_TEXT = re.compile(rb"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|"
                          rb"\b(?:sk-proj-|github_pat_|gh[pousr]_|xox[baprs]-|AKIA)[A-Za-z0-9_-]{16,}")


def _entry(archive, name, content, executable=False):
    item = zipfile.ZipInfo(name)
    item.create_system = 3
    item.external_attr = (stat.S_IFREG | (0o700 if executable else 0o600)) << 16
    archive.writestr(item, content, compress_type=zipfile.ZIP_DEFLATED)


def build(worktree, argv, timeout, cwd="."):
    root = Path(worktree).resolve(strict=True)
    if not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv) or Path(cwd).is_absolute():
        raise ValueError("isolated execution needs an argument list and a relative working directory")
    if not (root / cwd).resolve().is_relative_to(root):
        raise ValueError("execution directory is outside the worktree")
    listed = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                     cwd=root, timeout=30).decode()
    names = sorted(set(listed.split("\0")) - {""})
    if len(names) > MAX_FILES - 2:
        raise ValueError("execution snapshot has too many files")
    output = io.BytesIO()
    total = 0
    with zipfile.ZipFile(output, "w") as archive:
        for name in names:
            path = root / name
            if any(part.lower() in _SECRET_NAMES or part.lower() == ".env" or part.lower().startswith(".env.")
                   for part in Path(name).parts) or path.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}:
                continue
            if not path.exists() and not path.is_symlink():
                continue
            if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError(f"execution snapshot cannot include symlinks or special files: {name}")
            size = path.stat().st_size
            total += size
            if total > MAX_SOURCE:
                raise ValueError("execution snapshot exceeds its uncompressed size limit")
            with path.open("rb") as source:
                contents = source.read(size + 1)
            if len(contents) != size:
                raise ValueError("source changed while preparing execution")
            if _SECRET_TEXT.search(contents):
                raise ValueError(f"credential-like material in execution snapshot: {name}")
            _entry(archive, f"source/{name}", contents, bool(path.stat().st_mode & 0o111))
        runner = Path(__file__).resolve().parents[1] / "adapters" / "python_quality.py"
        argv = ["{trusted_python_quality}" if arg == str(runner) else arg for arg in argv]
        _entry(archive, "task.json", json.dumps({"argv": argv, "cwd": cwd, "timeout": timeout}).encode())
        _entry(archive, "trusted/python_quality.py", runner.read_bytes())
    bundle = output.getvalue()
    if len(bundle) > MAX_ARCHIVE:
        raise ValueError("execution snapshot exceeds its compressed size limit")
    return bundle
