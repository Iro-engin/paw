"""Trusted guest entrypoint. Its standard input is a PAW execution bundle."""

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_SOURCE = 128 * 1024 * 1024
MAX_FILES = 25_000


def extract(bundle, root):
    if len(bundle) > MAX_ARCHIVE:
        raise ValueError("execution archive exceeds its size limit")
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_FILES or sum(item.file_size for item in entries) > MAX_SOURCE:
            raise ValueError("execution workspace exceeds its size limit")
        seen = set()
        for item in entries:
            path = PurePosixPath(item.filename)
            mode = item.external_attr >> 16
            if (path.is_absolute() or ".." in path.parts or "\\" in item.filename or path in seen
                    or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or not path.parts
                    or (path.parts[0] not in {"source", "trusted"} and path.as_posix() != "task.json")):
                raise ValueError("invalid execution archive entry")
            seen.add(path)
            destination = root.joinpath(*path.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as contents, destination.open("xb") as output:
                shutil.copyfileobj(contents, output)
            destination.chmod(0o700 if mode & 0o111 else 0o600)


def launch(root):
    # Hosts import the archive limits too. Only the Unix guest needs resource.
    import resource

    task = json.loads((root / "task.json").read_text())
    source = root / "source"
    source.mkdir(exist_ok=True)
    argv = [str(root / "trusted" / "python_quality.py") if arg == "{trusted_python_quality}" else arg
            for arg in task["argv"]]
    home = root / "home"
    home.mkdir()
    working = source / task["cwd"]
    if not working.resolve().is_relative_to(source.resolve()):
        raise ValueError("working directory escapes the execution workspace")
    executable = argv[0]
    if executable.startswith("./"):
        executable = str(working / executable)
    elif "/" in executable or "\\" in executable or executable.startswith("-"):
        raise ValueError("use a command name or a workspace-relative executable")
    timeout = task["timeout"]
    resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    env = {
        "HOME": str(home), "TMPDIR": str(root), "LANG": "C.UTF-8", "TZ": "UTC",
        "PATH": os.environ.get("PAW_GUEST_PATH", "/usr/local/bin:/usr/bin:/bin"),
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PAW_EXECUTION_SANDBOX": "1", "PAW_MUTATION_LOCK": str(root / "mutation.lock"),
    }
    os.chdir(working)
    os.execvpe(executable, argv, env)


if __name__ == "__main__":
    root = Path(tempfile.mkdtemp(prefix="workspace-", dir=os.environ.get("PAW_GUEST_WORK", "/tmp"))).resolve()
    extract(sys.stdin.buffer.read(MAX_ARCHIVE + 1), root)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    launch(root)
