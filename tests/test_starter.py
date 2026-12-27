"""Run the shipped profile against fake GitHub inputs and a temporary queue."""
from contextlib import closing
from pathlib import Path
from shutil import copyfile

import pytest

from fakes import FakeAgents, FakeGitHub, FakeWorkspace
from paw.config import load
from paw.events.schema import Event
from paw.orchestrator.ports import Ctx
from paw.orchestrator.tick import tick
from paw.policy.engine import Policy
from paw.starter import validate
from paw.store import db, repo


@pytest.fixture(params=["config.local-issues.example.yaml", "config.example.yaml"])
def sample(request, tmp_path):
    copyfile(Path("ops") / request.param, tmp_path / "config.yaml")
    return load(tmp_path)


@pytest.mark.parametrize("labels", [[], ["bug"], ["paw-ready"]])
def test_offline_intake(sample, labels):
    settings = validate(sample, demo=True)
    name, = sample.repos
    assert settings["intake_label"] == "paw-ready"
    gh = FakeGitHub({(name, 1): ("Test", "Example")}, labels={(name, 1): labels})
    ctx = Ctx(policy=Policy.from_dict(sample.policy_dict()), agents=FakeAgents(),
              workspace=FakeWorkspace(), github=gh, remotes={}, me=sample.me, repo_cfg=sample.repos)
    with closing(db.connect(sample.db_path)) as conn:
        event = Event("demo", "github", "assign", f"gh:{name}#1", sample.me,
                      "Test", "Example", "https://example.org/issues/1")
        job, _ = repo.ingest_event(conn, event)
        for _ in range(3):
            tick(conn, ctx)
        accepted = "paw-ready" in labels
        assert repo.get_job(conn, job)["state"] == ("RESEARCHING" if accepted else "CANCELLED")
        assert bool(ctx.agents.tasks) == accepted


def test_preflight_requires_real_names_and_blocks_automatic_writes(sample):
    with pytest.raises(ValueError, match="Replace"):
        validate(sample)
    sample.raw["me"] = "demo-user"
    sample.repos["demo-org/sandbox"] = sample.repos.pop("example-org/example-repo")
    validate(sample)
    sample.raw["actions"]["merge_pr"] = "auto"
    with pytest.raises(ValueError, match="merge_pr"):
        validate(sample)


@pytest.mark.parametrize("field", ["intake_label", "test", "base"])
def test_no_blank_settings(sample, field):
    next(iter(sample.repos.values()))[field] = ""
    with pytest.raises(ValueError, match=field):
        validate(sample, demo=True)


def test_placeholder_tick_exits_before_polling(sample, capsys):
    from paw.cli import main
    with pytest.raises(SystemExit) as exc:
        main(["--home", str(sample.home), "tick"])
    assert exc.value.code == 2
    assert "Replace me and repos" in capsys.readouterr().err
    assert not sample.db_path.exists()
