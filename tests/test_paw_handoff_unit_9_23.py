"""The beginner profile must be safe before configuring any accounts."""
from pathlib import Path
from shutil import copyfile

import pytest

from paw.config import load
from paw.policy.engine import Action, Decision, Policy
from paw.starter import validate


@pytest.fixture
def sample(tmp_path):
    copyfile(Path("ops/config.beginner.example.yaml"), tmp_path / "config.yaml")
    return load(tmp_path)


def test_TC01_load(sample):
    assert list(sample.repos) == ["example-org/paw-demo"]
    assert validate(sample, demo=True)["intake_label"] == "paw-ready"
    sample.raw["me"] = "operator"
    with pytest.raises(ValueError, match="Replace"):
        validate(sample)


def test_TC02_local_only(sample):
    cfg = sample.repos["example-org/paw-demo"]
    assert cfg["openai_short_tasks"] is cfg["allow_offhost_execution"] is False
    assert set(sample.raw["execution"]["backends"]) == {"local"}
    assert sample.raw["execution"]["monthly_budget_microusd"] == 0


@pytest.mark.parametrize("action", ["commit_branch", "create_pr", "merge_pr"])
def test_TC03_human(sample, action):
    policy = Policy.from_dict(sample.policy_dict())
    decision = policy.decide(Action(action, "example-org/paw-demo", branch="paw/demo",
                                    base="main", checks=("success",), merge_state="CLEAN"))
    assert decision.verdict != Decision.AUTO
    assert sample.raw["actions"][action] == "approval"
