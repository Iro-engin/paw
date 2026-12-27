"""Diff selection runs on synthetic source trees. No nested pytest launches."""

import subprocess
import sys

import pytest
import yaml

from ops import ci_diff as ci


@pytest.fixture
def tree(tmp_path):
    files = {
        "paw/core.py": "def work(): pass",
        "paw/bridge.py": "from .core import work",
        "tests/helpers.py": "from paw import bridge",
        "tests/test_one.py": "from helpers import bridge",
        "tests/test_two.py": "import paw.core",
        "tests/test_other.py": "pass",
    }
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return tmp_path


def test_transitive_relative_and_direct_imports_and_changed_tests(tree):
    assert ci.select(tree, {"paw/core.py"}) == {"tests/test_one.py", "tests/test_two.py"}
    assert ci.select(tree, {"paw/bridge.py"}) == {"tests/test_one.py"}
    assert ci.select(tree, {"tests/test_other.py"}) == {"tests/test_other.py"}
    (tree / "paw/core.py").unlink()
    assert ci.select(tree, {"paw/core.py"}) == {"tests/test_one.py", "tests/test_two.py"}


@pytest.mark.parametrize("changes", [set(), {"unexpected.file"}, {"paw/core.py", "tests/test_other.py"}])
def test_no_implicit_full_run_or_success_on_unmapped_changes(tree, changes):
    with pytest.raises(ValueError):
        ci.select(tree, changes)


def test_git_includes_renames_deletions_and_new_tests(tree):
    def git(*args):
        subprocess.run(["git", *args], cwd=tree, check=True, capture_output=True)

    git("init")
    git("add", "paw", "tests")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "base")
    (tree / "paw/core.py").rename(tree / "paw/new name.py")
    (tree / "tests/test_two.py").unlink()
    git("add", "-A")
    (tree / "tests/test_added.py").write_text("pass", encoding="utf-8")
    assert ci.changed(tree, "HEAD") == {
        "paw/core.py", "paw/new name.py", "tests/test_two.py", "tests/test_added.py",
    }


def test_exact_arguments_and_error_propagation(monkeypatch, tree):
    calls = []
    monkeypatch.setattr(ci, "ROOT", tree)
    monkeypatch.setattr(ci, "changed", lambda root, base: {"paw/bridge.py"})
    monkeypatch.setattr(sys, "argv", ["ci_diff.py"])
    monkeypatch.setattr(subprocess, "call", lambda args, cwd: calls.append(args) or 7)
    assert ci.main() == 7
    assert calls == [[sys.executable, "-m", "pytest", "--", "tests/test_one.py"]]
    monkeypatch.setattr(sys, "argv", ["ci_diff.py", "--portable"])
    with pytest.raises(SystemExit, match="No portable"):
        ci.main()
    assert len(calls) == 1


def test_both_workflow_jobs_use_the_diff():
    wf = yaml.safe_load((ci.ROOT / ".github/workflows/worker-platform.yml").read_bytes())
    assert "pull_request.base.sha" in wf["env"]["PR_BASE"]
    for job, suffix in (("mac-test", ""), ("task-queue", " --portable")):
        steps = wf["jobs"][job]["steps"]
        assert steps[0]["with"]["fetch-depth"] == 2
        assert steps[-1]["run"] == "python ops/ci_diff.py" + suffix
        assert not any("-m pytest" in step.get("run", "") for step in steps)


def test_imported_only_by_fixture_selects_its_subtree(tree):
    folder = tree / "tests/nested"
    folder.mkdir()
    (folder / "conftest.py").write_text("from paw.bridge import work")
    (folder / "api_test.py").write_text("pass")
    (folder / "test_next.py").write_text("pass")
    expected = {"tests/nested/api_test.py", "tests/nested/test_next.py"}
    assert ci.select(tree, {"paw/bridge.py"}) == expected | {"tests/test_one.py"}
    (folder / "conftest.py").unlink()
    assert ci.select(tree, {"tests/nested/conftest.py"}) == expected


def test_shared_fixture_never_enables_a_full_suite(tree):
    (tree / "tests/conftest.py").write_text("import paw.bridge")
    with pytest.raises(ValueError, match="full-suite"):
        ci.select(tree, {"paw/bridge.py"})


@pytest.mark.parametrize("statement", [
    "__import__('paw.bridge')",
    "import importlib as il\nil.import_module('paw.bridge')",
    "from importlib import import_module as get\nget('paw.bridge')",
    "import importlib\nimportlib.import_module('.bridge', 'paw')",
])
def test_literal_dynamic_imports_are_included_without_execution(tree, statement):
    (tree / "tests/test_dynamic.py").write_text("raise SystemExit\n" + statement)
    assert ci.select(tree, {"paw/bridge.py"}) == {"tests/test_one.py", "tests/test_dynamic.py"}


def test_invalid_relative_import_in_negative_case_does_not_break_selection(tree):
    (tree / "tests/test_other.py").write_text("import importlib\nimportlib.import_module('..bad', 'paw')")
    assert ci.select(tree, {"paw/bridge.py"}) == {"tests/test_one.py"}
