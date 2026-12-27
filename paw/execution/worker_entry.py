"""Trusted entrypoints for hosted and SSH execution workers."""

import hashlib
import io
import json
import os
import re
import sys
import zipfile
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from paw.execution.backends import DIGEST, IMAGE, DockerBackend, GUEST, process, write_receipt
from paw.execution.guest import MAX_ARCHIVE

KEY = re.compile(r"[0-9a-f]{64}\Z")
BUCKET = re.compile(r"[a-z0-9][a-z0-9_.-]{1,61}[a-z0-9]\Z")


def _key(value):
    if not KEY.fullmatch(value):
        raise ValueError("invalid execution identifier")
    return value


def _docker(key, bundle, image, timeout, memory=768, cpu=1000, *, allow_image_id=False):
    pattern = IMAGE if allow_image_id else DIGEST
    if not pattern.fullmatch(image) or not 1 <= timeout <= 20_000:
        raise ValueError("worker needs an approved immutable image and a bounded timeout")
    return write_receipt(key, DockerBackend().run(key, bundle, timeout, {"image": image, "memory_mb": memory,
                                                                        "cpu_millis": cpu}))


def _digest(bundle, expected):
    if len(bundle) > MAX_ARCHIVE or hashlib.sha256(bundle).hexdigest() != _key(expected):
        raise ValueError("execution bundle exceeds its size limit or failed its integrity check")


def github(key, bundle_path, image, timeout, expected, output):
    key = _key(key)
    with Path(bundle_path).open("rb") as file:
        bundle = file.read(MAX_ARCHIVE + 1)
    _digest(bundle, expected)
    Path(output).write_text(_docker(key, bundle, image, int(timeout), allow_image_id=True), encoding="utf-8")


def ssh():
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "").split()
    if len(command) != 2 or command[0] != "paw-isolated-executor":
        raise ValueError("this SSH key is restricted to isolated PAW execution")
    key = _key(command[1])
    bundle = sys.stdin.buffer.read(MAX_ARCHIVE + 1)
    if len(bundle) > MAX_ARCHIVE:
        raise ValueError("execution bundle exceeds its size limit")
    with zipfile.ZipFile(io.BytesIO(bundle)) as inputs:
        with inputs.open("task.json") as manifest:
            timeout = json.loads(manifest.read(32_768))["timeout"]
    print(_docker(key, bundle, os.environ["PAW_REMOTE_IMAGE"],
                  min(int(timeout), int(os.environ.get("PAW_REMOTE_TIMEOUT", "3600"))),
                  int(os.environ.get("PAW_REMOTE_MEMORY_MB", "768")),
                  int(os.environ.get("PAW_REMOTE_CPU_MILLIS", "1000"))))


def cloud_run():
    key = _key(os.environ["PAW_EXECUTION_ID"])
    bucket = os.environ["PAW_EXECUTION_BUCKET"]
    template = os.environ["PAW_SANDBOX_TEMPLATE"]
    if not BUCKET.fullmatch(bucket) or not re.fullmatch(r"[a-zA-Z0-9_-]+", template):
        raise ValueError("invalid sandbox template or transfer bucket")
    metadata = Request("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
                       headers={"Metadata-Flavor": "Google"})
    with urlopen(metadata, timeout=10) as response:
        token = json.load(response)["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    prefix = f"paw-execution/{key}"
    archive = quote(f"{prefix}/request.zip", safe="")
    with urlopen(Request(f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{archive}?alt=media",
                         headers=headers), timeout=60) as response:
        bundle = response.read(MAX_ARCHIVE + 1)
    _digest(bundle, os.environ["PAW_BUNDLE_SHA"])
    # Template mode keeps the trusted parent image, identity, mounts and environment out of the sandbox.
    result = process(["sandbox", "do", f"--template={template}", "--write", "--workdir=/tmp",
                      "--", "python3", "-I", "-c", GUEST.read_text(encoding="utf-8")],
                     payload=bundle, timeout=int(os.environ.get("PAW_EXECUTION_TIMEOUT", "3600")))
    query = urlencode({"uploadType": "media", "name": f"{prefix}/result.json"})
    report = Request(f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?{query}",
                     data=write_receipt(key, result).encode(),
                     headers={**headers, "Content-Type": "application/json"}, method="POST")
    with urlopen(report, timeout=60) as response:
        response.read(4096)


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "github":
        github(*args)
    elif mode == "ssh":
        ssh()
    elif mode == "cloud-run":
        cloud_run()
    else:
        raise SystemExit("unknown execution worker mode")
