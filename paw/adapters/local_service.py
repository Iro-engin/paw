"""Install the local Issue runner as a macOS per-user LaunchAgent."""

import os
import plistlib
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from paw.adapters.runner import run

LABEL = "ai.paw.local-issues"
LAUNCHCTL = "/bin/launchctl"


def configure_github(account):
    """Use the configured account from the Keychain without changing the ambient GH login."""
    if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        token = run(["gh", "auth", "token", "--hostname", "github.com", "--user", account]).strip()
        if not token:
            raise ValueError("No GitHub CLI credential for the configured account.")
        os.environ["GH_TOKEN"] = token
    actual = run(["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"]).strip()
    if actual.casefold() != account.casefold():
        raise ValueError("The GitHub credential must match 'me' in config.yaml.")

    count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    for offset, value in enumerate(("", "!gh auth git-credential")):
        os.environ[f"GIT_CONFIG_KEY_{count + offset}"] = "credential.https://github.com.helper"
        os.environ[f"GIT_CONFIG_VALUE_{count + offset}"] = value
    os.environ["GIT_CONFIG_COUNT"] = str(count + 2)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"


@contextmanager
def service_lock(home):
    import fcntl

    with (home / "local-issues.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("An automatic Issue runner already uses this PAW directory.") from None
        yield


def bootstrap(domain, destination):
    for delay in (0, 1, 2, 4):
        time.sleep(delay)
        try:
            run([LAUNCHCTL, "bootstrap", domain, str(destination)])
            return
        except RuntimeError as error:
            if "Bootstrap failed: 5" not in str(error) or delay == 4:
                raise


def install(cfg, pi, base_url, model, interval):
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    destination = agents / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    # Keep the virtual environment interpreter path. Resolving it would lose the venv.
    arguments = [sys.executable, "-m", "paw.adapters.local_worker", "--autonomous",
                 "--home", str(cfg.home), "--pi", str(pi), "--base-url", base_url,
                 "--model", model, "--interval", str(interval),
                 "--workers", str(cfg.task_queue.max_concurrent)]
    settings = {
        "Label": LABEL,
        "ProgramArguments": arguments,
        "WorkingDirectory": str(cfg.home),
        "EnvironmentVariables": {"PATH": os.environ["PATH"], "HOME": str(Path.home())},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "ExitTimeOut": 150,
        "StandardOutPath": str(cfg.home / "service.log"),
        "StandardErrorPath": str(cfg.home / "service.log"),
    }
    previous = destination.read_bytes() if destination.exists() else None
    loaded = subprocess.run([LAUNCHCTL, "print", target], capture_output=True, timeout=30).returncode == 0
    with tempfile.NamedTemporaryFile(dir=agents, delete=False) as temporary:
        pending = Path(temporary.name)
        plistlib.dump(settings, temporary)
    try:
        if loaded:
            run([LAUNCHCTL, "bootout", target], timeout=180)
        pending.replace(destination)
        try:
            bootstrap(domain, destination)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if previous is None:
                destination.unlink()
            else:
                destination.write_bytes(previous)
                if loaded:
                    bootstrap(domain, destination)
            raise
    finally:
        pending.unlink(missing_ok=True)
    print(f"Installed {LABEL}; log: {cfg.home / 'service.log'}", flush=True)
