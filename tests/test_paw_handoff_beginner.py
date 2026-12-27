"""Poll with the real beginner config and a fake GitHub listing."""
from contextlib import closing
from shutil import copyfile

import socket
import subprocess
import sys

import pytest

from paw import starter
from paw.config import load
from paw.sources.github_poll import OpenIssues
from paw.sources.scan import scan_all
from paw.store import db


def test_TC01_TC02_TC03_label_pr_and_replay(tmp_path):
    copyfile("ops/config.beginner.example.yaml", tmp_path / "config.yaml")
    cfg = load(tmp_path)
    name, = cfg.repos
    label = cfg.repos[name]["intake_label"]
    assert cfg.repos[name]["intake"] == "open"
    issue = dict(number=1, title="example", html_url="https://example.org/issues/1",
                 updated_at="2026-01-01T00:00:00Z", labels=[{"name": "paw-ready"}])
    rows = [issue, dict(issue, number=2, labels=[]), dict(issue, number=3, pull_request={})]
    calls = []

    def api(path, params):
        assert path == "/repos/example-org/paw-demo/issues"
        assert params["labels"] == "paw-ready" and params["state"] == "open"
        calls.append(params["since"])
        return [row for row in rows if {"name": params["labels"]} in row["labels"]]

    with closing(db.connect(cfg.db_path)) as conn:
        source = OpenIssues(conn, api, name, label)
        for _ in range(2):
            assert scan_all(conn, {"open": source}) == {"open": "ok"}
            assert [row[0] for row in conn.execute("SELECT thread_key FROM jobs")] == [f"gh:{name}#1"]
    assert len(calls) == 2 and calls[0] is None and calls[1] is not None


def test_offline_starter_requires_both_replacements(tmp_path, monkeypatch, capsys):
    def blocked(*args, **kwargs):
        pytest.fail("Starter attempted network access or launched a process")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(subprocess, "Popen", blocked)
    config = tmp_path / "config.yaml"
    copyfile("ops/config.beginner.example.yaml", config)
    sample = config.read_text(encoding="utf-8")
    db_path = load(tmp_path).db_path
    argv = ["paw.starter", "--home", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", [*argv, "--demo"])
    starter.main()
    demo = capsys.readouterr().out
    assert "No service started" in demo
    assert "paid execution budget 0" in demo and "no automatic writes" in demo
    assert "Required issue label: paw-ready" in demo

    monkeypatch.setattr(sys, "argv", argv)
    login = sample.replace("example-user", "demo-maintainer")
    repo = sample.replace("example-org/paw-demo", "demo-maintainer/test-repo")
    for incomplete in (sample, login, repo):
        config.write_text(incomplete, encoding="utf-8")
        with pytest.raises(SystemExit) as error:
            starter.main()
        assert error.value.code == 2
        assert "Replace me and repos" in capsys.readouterr().err

    ready = repo.replace("example-user", "demo-maintainer").replace("paw-ready", "test-only")
    config.write_text(ready, encoding="utf-8")
    starter.main()
    assert "Required issue label: test-only" in capsys.readouterr().out
    assert config.read_text(encoding="utf-8") == ready
    assert not db_path.exists()
