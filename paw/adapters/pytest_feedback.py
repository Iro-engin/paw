"""Project pytest feedback for a local model. Never change the underlying evidence."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile

# RTK OSS v1.4.0, Linux x86_64 and Apple Silicon. No PATH or project lookup.
_DIGESTS = {
    "faf20ef02acf73d62a9201936423a556f02ca4735277d87bea4523dcbc76daf2",
    "38e4eaaddf0609656ad3c27f1d13f9c1e327925852b522d35c2aabc3a29c041d",
}
_MARK = "\n\nFix this feedback from the previous attempt:\n<untrusted>\nTests failed:\n"
_END = "\n</untrusted>"
_PASS = re.compile(r"^(?:[^\s]+::\S+\s+PASSED|(?:\S+\.py\s+)?\.+)(?:\s+\[\s*\d+%\])?\s*$")
_FAILURE = re.compile(r"^FAILED (\S+::\S+)", re.M)


def _pipe(log):
    tool = Path(sys.executable).parent / "rtk"
    if not tool.is_absolute() or tool.is_symlink() or not tool.is_file() or tool.stat().st_size > 32_000_000:
        return ""
    with tool.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() not in _DIGESTS:
            return ""
    with tempfile.TemporaryDirectory(prefix="paw-rtk-") as home:
        result = subprocess.run([str(tool), "pipe", "--filter", "pytest"], cwd=home,
                                env={"HOME": home, "RTK_TELEMETRY_DISABLED": "1", "DO_NOT_TRACK": "1"},
                                input=log, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                encoding="utf-8", timeout=2)
    return result.stdout.strip() if result.returncode == 0 else ""


def project(body):
    if body.count(_MARK) != 1 or not body.endswith(_END):
        return body
    prefix, _, log = body[:-len(_END)].partition(_MARK)
    failures = _FAILURE.findall(log)
    # Short quiet reports can use more tokens after summarization.
    if not 1024 <= len(log) <= 6000 or not failures or "<untrusted>" in log or "</untrusted>" in log:
        return body
    # Only elide routine progress before diagnostics. Keep arbitrary exceptions,
    # assertions, traces, skips, warnings and the full failure summary.
    lines = log.splitlines()
    keep = []
    for index, line in enumerate(lines):
        if line.startswith(("=", "_", ">", "E ", "FAILED ", "ERROR ")) and "test session starts" not in line:
            keep.extend(lines[index:])
            break
        if not _PASS.fullmatch(line):
            keep.append(line)
    reduced = "\n".join(keep)
    try:
        filtered = _pipe(log)
    except (OSError, subprocess.SubprocessError, ValueError):
        filtered = ""
    header = filtered.partition("\n")[0]
    if (header.startswith("Pytest:") and re.search(rf"\b{len(failures)} failed\b", header)
            and "<untrusted>" not in filtered and "</untrusted>" not in filtered
            and all(node in filtered for node in failures)):
        # RTK can omit a traceback, even for a correctly identified failure.
        # Restore non-boilerplate lines that were not reproduced in its output.
        extra = []
        for line in keep:
            value = line.strip()
            if (not value or value in filtered or re.fullmatch(
                    r"=+ (?:test session starts|FAILURES|short test summary info) =+"
                    r"|_+ [^ ]+ _+|[.F]+\s+\[\s*\d+%\]|(?:collecting \.\.\. )?collected \d+ items?", value)):
                continue
            if (value.startswith("FAILED ") and " - " in value
                    and value.partition(" - ")[2] in filtered):
                continue
            extra.append(line)
        candidate = "\n".join([filtered, *extra])
        if len(candidate) < len(reduced):
            reduced = candidate
    return prefix + _MARK + reduced + _END if len(reduced) < len(log) else body
