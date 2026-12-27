"""Offline checks of the trial's license notices, documentation and CI inputs."""
from hashlib import sha256
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def test_redistribution_and_metadata():
    assert sha256(read("LICENSE").encode()).hexdigest() == (
        "f712c6bf50ad4824192d4037cc4b146138b03a51a793c3601687ab952822c7c6")
    assert sha256(read("docs/notices/proxy-agent-negotiate.LICENSE").encode()).hexdigest() == (
        "626a58132caeca2cf0e9352eafbf5d3be47434fe86e2c3eb469d9780899b5052")
    project = tomllib.loads(read("pyproject.toml"))["project"]
    assert project["license"] == "LicenseRef-MITNC-1.0"
    assert project["license-files"] == ["LICENSE"]
    for name in ("README.md", "REDISTRIBUTION.md"):
        assert "source-available" in read(name) and "[MITNC-1.0](LICENSE)" in read(name)
    for package in tomllib.loads(read("uv.lock"))["package"]:
        assert package["name"].lower() in read("REDISTRIBUTION.md").lower()


def test_offline_links_and_reporting():
    for path in ROOT.glob("*.md"):
        for url in re.findall(r"\]\(([^)\s]+)\)", read(path)):
            parsed = urlsplit(url)
            if not parsed.scheme:
                target = (ROOT / parsed.path).resolve()
                assert target.is_relative_to(ROOT) and target.is_file()
    assert "[SECURITY.md](SECURITY.md)" in read("README.md")
    assert "Never use public issues" in read("SECURITY.md")
    assert "paw.starter" in read("README.md") and "--demo" in read("README.md")


def test_differential_ci_policy():
    wf = yaml.safe_load(read(".github/workflows/worker-platform.yml"))
    assert wf.get("on", wf.get(True)) == {"pull_request": {"branches": ["main"]}}
    assert wf["permissions"] == {"contents": "read"}
    assert set(wf["jobs"]) == {"mac-test", "task-queue"}
    assert wf["jobs"]["mac-test"]["runs-on"] == "macos-latest"
    assert wf["jobs"]["task-queue"]["strategy"]["matrix"]["os"] == [
        "windows-latest", "ubuntu-latest"]
    for job in wf["jobs"].values():
        assert job["timeout-minutes"] <= 5 and "permissions" not in job
        assert job["steps"][0]["with"]["persist-credentials"] is False
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"actions/(checkout|setup-python)@[a-f0-9]{40}", step["uses"])
        assert "--require-hashes" in job["steps"][-2]["run"]


def test_ci_pins_match_locked_wheels():
    packages = {p["name"]: p for p in tomllib.loads(read("uv.lock"))["package"]}
    seen = set()
    for line in read("ops/ci-requirements.txt").splitlines():
        spec, *hashes = line.split(" --hash=")
        name, version = spec.split(" ; ")[0].split("==")
        assert name not in seen
        seen.add(name)
        assert version == packages[name]["version"]
        assert hashes and set(hashes) <= {w["hash"] for w in packages[name]["wheels"]}
    assert seen == {"colorama", "iniconfig", "packaging", "pluggy", "pygments", "pytest", "pyyaml"}


def test_reporting_channel():
    policy = read("SECURITY.md")
    assert "https://github.com/Iro-engin/paw/issues/new?template=bug.yml" in policy
    assert "no verified external vulnerability reporting channel" in policy
    assert yaml.safe_load(read(".github/ISSUE_TEMPLATE/config.yml")) == {"blank_issues_enabled": False}
    fields = yaml.safe_load(read(".github/ISSUE_TEMPLATE/bug.yml"))["body"]
    warning = fields[0]["attributes"]["value"]
    assert "SECURITY.md" in warning and "This report is public." in warning
    assert [f["id"] for f in fields[1:]] == ["environment", "steps", "result", "safety"]
    assert all(f["validations"]["required"] for f in fields[1:-1])
    assert fields[-1]["attributes"]["options"][0]["required"] is True
