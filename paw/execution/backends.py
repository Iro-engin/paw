"""Execution transports. Credentials are used only by the controller transports."""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from paw.adapters.process import detached, stop_tree

GUEST = Path(__file__).with_name("guest.py")
MAX_LOG = 12_000
MAX_RECEIPT = MAX_LOG * 6 + 1024
IMAGE = re.compile(r"(?:[a-z0-9][a-z0-9./:_-]*@)?sha256:[0-9a-f]{64}\Z")
DIGEST = re.compile(r"(?:[a-z0-9][a-z0-9./:_-]*@)sha256:[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class Result:
    code: int
    log: str


def process(argv, *, payload=None, timeout=30, env=None, limit=MAX_LOG, cwd=None):
    """Read only the tail of a sandbox log and kill its process group on timeout."""
    with tempfile.TemporaryFile() as incoming:
        if payload is not None:
            incoming.write(payload)
            incoming.seek(0)
        with subprocess.Popen(argv, stdin=incoming if payload is not None else subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, cwd=cwd,
                              **detached()) as child:
            output = bytearray()

            def drain():
                with suppress(OSError):
                    while chunk := os.read(child.stdout.fileno(), 16_384):
                        output.extend(chunk)
                        if len(output) > limit:
                            del output[:len(output) - limit]

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            timed_out = False
            try:
                child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_tree(child)
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    if os.name == "posix":
                        with suppress(ProcessLookupError):
                            os.killpg(child.pid, signal.SIGKILL)
                    else:
                        child.kill()
                    child.wait()
            finally:
                # The command may have left children behind even on normal exit.
                stop_tree(child)
                reader.join(timeout=3)
            return (Result(124, "isolated execution timed out") if timed_out
                    else Result(child.returncode, output.decode(errors="replace")))


def control(argv, *, payload=None, timeout=30):
    result = process(argv, payload=payload, timeout=timeout, limit=1024 * 1024)
    if result.code:
        raise RuntimeError(f"{argv[0]} transport failed ({result.code})")
    return result.log


def receipt(key, data):
    value = json.loads(data)
    if (not isinstance(value, dict) or value.get("key") != key or type(value.get("code")) is not int
            or not isinstance(value.get("log"), str)):
        raise ValueError("invalid execution receipt")
    return Result(value["code"], value["log"][-MAX_LOG:])


def write_receipt(key, result):
    return json.dumps({"key": key, "code": result.code, "log": result.log[-MAX_LOG:]})


class LocalBackend:
    """Native local execution only when an OS sandbox is available."""

    @staticmethod
    def ready(config):
        return Path("/usr/bin/sandbox-exec").is_file() if sys.platform == "darwin" else bool(
            sys.platform == "linux" and shutil.which("bwrap"))

    def run(self, key, bundle, timeout, config):
        with tempfile.TemporaryDirectory(prefix="paw-local-sandbox-") as folder:
            root = str(Path(folder).resolve())
            source = GUEST.read_text(encoding="utf-8")
            python = str(Path(sys.executable).resolve())
            if sys.platform == "darwin":
                paths = ("/System", "/usr/lib", "/usr/bin", "/bin", "/private/etc/localtime",
                         "/private/var/db/dyld", "/opt/homebrew/Cellar", "/opt/homebrew/opt", "/opt/homebrew/bin", root)
                reads = " ".join(f"(subpath {json.dumps(p)})" for p in paths)
                policy = (f"(version 1)(deny default)(allow process-fork process-exec sysctl-read file-read-metadata)"
                          f"(allow file-read* {reads} (literal \"/\") (literal \"/dev/null\")"
                          " (literal \"/dev/urandom\"))"
                          f"(allow file-write* (subpath {json.dumps(root)}) (literal \"/dev/null\"))"
                          "(deny network*)")
                argv = ["/usr/bin/sandbox-exec", "-p", policy, python, "-I", "-c", source]
                env = {"PAW_GUEST_WORK": root, "PAW_GUEST_PATH": "/opt/homebrew/bin:/usr/bin:/bin"}
            else:
                if not python.startswith(("/usr/", "/bin/")):
                    python = "/usr/bin/python3"
                mounts = [arg for p in ("/usr", "/bin", "/lib", "/lib64") if Path(p).exists()
                          for arg in ("--ro-bind", p, p)]
                argv = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                        *mounts, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                        "--setenv", "PAW_GUEST_WORK", "/tmp", "--chdir", "/tmp", python, "-I", "-c", source]
                env = {"PATH": "/usr/bin:/bin"}
            return process(argv, payload=bundle, timeout=timeout, env=env, cwd=root)


class DockerBackend:
    @staticmethod
    def _command(config):
        if os.name != "posix":
            raise ValueError("this Docker executor requires a POSIX Unix socket")
        paths = ([Path(config["socket"]).expanduser()] if config.get("socket") else
                 [Path("/var/run/docker.sock"), Path.home() / ".docker/run/docker.sock",
                  Path.home() / ".colima/default/docker.sock", Path.home() / ".orbstack/run/docker.sock",
                  Path(f"/run/user/{os.getuid()}/docker.sock")])
        socket = next((path for path in paths if path.is_absolute() and path.is_socket()), None)
        if socket is None:
            raise ValueError("Docker execution requires a local Unix socket")
        env = {name: value for name, value in os.environ.items()
               if name not in {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}}
        return ["docker", "--host", f"unix://{socket.resolve()}"], env

    @classmethod
    def ready(cls, config):
        if not shutil.which("docker") or not IMAGE.fullmatch(config.get("image", "")):
            return False
        try:
            argv, env = cls._command(config)
        except (OSError, ValueError):
            return False
        return process([*argv, "image", "inspect", config["image"]], timeout=3, env=env).code == 0

    def run(self, key, bundle, timeout, config):
        image = config["image"]
        if not IMAGE.fullmatch(image):
            raise ValueError("isolated Docker execution requires an immutable image digest")
        memory = int(config.get("memory_mb", 768))
        cpus = int(config.get("cpu_millis", 1000)) / 1000
        name = "paw-exec-" + uuid.uuid4().hex
        docker, env = self._command(config)
        argv = [*docker, "run", "--rm", "--pull=never", "--name", name, "--interactive",
                "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--user=65532:65532", "--pids-limit=128", f"--cpus={cpus}",
                f"--memory={memory}m", f"--memory-swap={memory}m", "--log-driver=none",
                f"--tmpfs=/tmp:rw,nosuid,nodev,size={memory // 2}m,mode=1777",
                "--workdir=/tmp", "--entrypoint=python3", image, "-I", "-c", GUEST.read_text(encoding="utf-8")]
        try:
            return process(argv, payload=bundle, timeout=timeout, env=env)
        finally:
            process([*docker, "rm", "--force", name], timeout=10, env=env)


class RemoteSSHBackend:
    @staticmethod
    def ready(config):
        return bool(shutil.which("ssh") and re.fullmatch(r"[a-zA-Z0-9_.@-]+", config.get("host", ""))
                    and not config["host"].startswith("-")
                    and Path(config.get("known_hosts", "/nonexistent")).expanduser().is_file()
                    and Path(config.get("identity_file", "/nonexistent")).expanduser().is_file())

    def run(self, key, bundle, timeout, config):
        if not self.ready(config):
            raise ValueError("SSH executor needs a pinned known_hosts file and a dedicated worker host")
        result = process(["ssh", "-F", "/dev/null", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                          "-o", "StrictHostKeyChecking=yes", "-o",
                          f"UserKnownHostsFile={Path(config['known_hosts']).expanduser()}",
                          "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ClearAllForwardings=yes",
                          "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "IdentitiesOnly=yes",
                          "-i", str(Path(config["identity_file"]).expanduser()), config["host"], "paw-isolated-executor", key],
                         payload=bundle, timeout=timeout + 15, limit=MAX_RECEIPT)
        if result.code:
            raise RuntimeError(f"SSH executor did not produce a receipt ({result.code})")
        return receipt(key, result.log)


class GitHubActionsBackend:
    @staticmethod
    def ready(config):
        return bool(shutil.which("gh") and (config.get("build_image") is True
                                           or DIGEST.fullmatch(config.get("image", ""))))

    def run(self, key, bundle, timeout, config):
        repo, ref, tag, workflow = (config[name] for name in ("repo", "ref", "release_tag", "workflow"))
        repo_info = json.loads(control(["gh", "api", f"repos/{repo}"]))
        if not repo_info.get("private"):
            raise ValueError("execution bundles may only be uploaded to a private runner repository")
        sha = control(["gh", "api", f"repos/{repo}/commits/{ref}", "--jq", ".sha"]).strip()
        if sha != config["workflow_sha"]:
            raise ValueError("GitHub runner workflow ref no longer matches the configured commit")
        asset = f"paw-{key}.zip"
        with tempfile.TemporaryDirectory(prefix="paw-github-execution-") as folder:
            path = Path(folder) / asset
            path.write_bytes(bundle)
            control(["gh", "release", "upload", tag, str(path), "-R", repo], timeout=180)
            try:
                minutes = (timeout + config.get("overhead_seconds", 120) + 59) // 60
                if not 1 <= minutes <= 360:
                    raise ValueError("GitHub execution minutes must fit the hosted job timeout")
                payload = {"ref": ref, "inputs": {"key": key, "release": tag,
                                                   "timeout": str(timeout), "expected_sha": sha,
                                                   "bundle_sha": hashlib.sha256(bundle).hexdigest(),
                                                   "minutes": str(minutes)}}
                if config.get("build_image"):
                    payload["inputs"]["build_image"] = True
                else:
                    payload["inputs"]["image"] = config["image"]
                dispatch = control(["gh", "api", "--method", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10",
                                    f"repos/{repo}/actions/workflows/{workflow}/dispatches", "--input", "-"],
                                   payload=json.dumps(payload).encode())
                run_id = int(json.loads(dispatch)["workflow_run_id"])
                endpoint = f"repos/{repo}/actions/runs/{run_id}"
                deadline = time.monotonic() + timeout + config.get("queue_timeout_seconds", 600)
                while time.monotonic() < deadline:
                    info = json.loads(control(["gh", "api", endpoint, "--jq", "{head_sha, status}"]))
                    if info["head_sha"] != sha:
                        raise RuntimeError("GitHub ran a different workflow commit")
                    if info["status"] == "completed":
                        control(["gh", "run", "download", str(run_id), "-R", repo, "--name", "paw-result",
                                 "--dir", folder])
                        return receipt(key, (Path(folder) / "result.json").read_bytes()[:MAX_RECEIPT])
                    time.sleep(5)
                process(["gh", "api", "--method", "POST", endpoint + "/cancel"])
                return Result(124, "GitHub Actions execution exceeded its deadline")
            finally:
                process(["gh", "release", "delete-asset", tag, asset, "--yes", "-R", repo])


class CloudRunJobsBackend:
    @staticmethod
    def ready(config):
        return bool(shutil.which("gcloud") and DIGEST.fullmatch(config.get("controller_image", ""))
                    and DIGEST.fullmatch(config.get("sandbox_image", "")))

    def run(self, key, bundle, timeout, config):
        job = [config["job"], "--project", config["project"], "--region", config["region"]]
        data = json.loads(control(["gcloud", "beta", "run", "jobs", "describe", *job, "--format=json"]))
        spec = data["spec"]["template"]["spec"]
        task = spec["template"]["spec"]
        containers = task["containers"]
        if (len(containers) != 1 or containers[0].get("sandboxLauncher") is not True
                or containers[0].get("image") != config["controller_image"]
                or containers[0].get("command") or containers[0].get("args")
                or int(task.get("maxRetries", 3)) != 0 or int(spec.get("taskCount", 1)) != 1
                or not task.get("serviceAccountName")):
            raise ValueError("Cloud Run Job must use the pinned controller, sandbox launcher, one task and zero retries")
        values = {env["name"]: env.get("value") for env in containers[0].get("env", [])}
        if (values.get("PAW_EXECUTION_BUCKET") != config["bucket"] or not values.get("PAW_SANDBOX_TEMPLATE")
                or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,61}[a-z0-9]", config["bucket"])):
            raise ValueError("Cloud Run Job needs the approved transfer bucket and sandbox image template")
        template = next((entry for entry in task.get("sandboxes", {}).get("templates", [])
                         if entry.get("name") == values["PAW_SANDBOX_TEMPLATE"]), {})
        if template.get("image") != config["sandbox_image"] or template.get("volumeMounts") or template.get("env"):
            raise ValueError("Cloud Run sandbox template must use the pinned guest image without mounts or environment")
        bucket = json.loads(control(["gcloud", "storage", "buckets", "describe", f"gs://{config['bucket']}", "--format=json"]))
        if bucket.get("public_access_prevention") != "enforced":
            raise ValueError("Cloud Run execution bucket must enforce public access prevention")
        prefix = f"gs://{config['bucket']}/paw-execution/{key}"
        with tempfile.TemporaryDirectory(prefix="paw-cloud-execution-") as folder:
            archive = Path(folder) / "request.zip"
            archive.write_bytes(bundle)
            result = Path(folder) / "result.json"
            control(["gcloud", "storage", "cp", str(archive), f"{prefix}/request.zip"], timeout=180)
            try:
                control(["gcloud", "run", "jobs", "execute", *job, "--wait", "--tasks=1",
                         f"--task-timeout={timeout + 30}s",
                         f"--update-env-vars=PAW_EXECUTION_ID={key},PAW_EXECUTION_TIMEOUT={timeout},"
                         f"PAW_BUNDLE_SHA={hashlib.sha256(bundle).hexdigest()}",
                         "--format=json"], timeout=timeout + 150)
                control(["gcloud", "storage", "cp", f"{prefix}/result.json", str(result)], timeout=60)
                return receipt(key, result.read_bytes()[:MAX_RECEIPT])
            finally:
                process(["gcloud", "storage", "rm", f"{prefix}/request.zip", f"{prefix}/result.json"], timeout=60)


BACKENDS = {"local": LocalBackend, "docker": DockerBackend, "github_actions": GitHubActionsBackend,
            "cloud_run_jobs": CloudRunJobsBackend, "remote_ssh": RemoteSSHBackend}
