"""Tests for the pre-commit guard in `scripts/check_mutation_baseline.py`.

`pre-commit run`, without `--all-files` or `--files`, sets every unstaged change aside before a hook
runs and puts it back after. A change that was only unstaged is then not in the tree the hook
reads, so the hook printed "nothing to mutate" and passed, or mutated fewer lines than changed.
The guard fails such a run unless the tree still shows an unstaged change, which proves nothing was
set aside.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_mutation_baseline.py"
_spec = importlib.util.spec_from_file_location("check_mutation_baseline_stash", _SCRIPT)
assert _spec and _spec.loader
baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(baseline)


def _git_diff_answers(returncode: int) -> Any:
    """A fake `subprocess.run` whose `git diff --quiet` exits with `returncode`."""

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        # pre-commit's own check skips submodules, so a dirty one proves nothing either way.
        assert cmd == [
            "git",
            "diff",
            "--quiet",
            "--ignore-submodules",
            "--no-ext-diff",
            "--no-textconv",
        ]
        assert "GIT_EXTERNAL_DIFF" not in kwargs["env"]  # the hook's other git calls agree
        return SimpleNamespace(returncode=returncode, stdout="", stderr="")

    return fake_run


def test_the_suite_runs_without_pre_commits_variable() -> None:
    # conftest drops it, so a suite a hook started still decides the tests above by their fakes.
    assert "PRE_COMMIT" not in os.environ


def test_a_pre_commit_run_that_sees_no_unstaged_change_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The hollow pass: pre-commit set the only change aside, so no changed file is found.
    monkeypatch.setenv("PRE_COMMIT", "1")
    with (
        mock.patch.object(baseline.subprocess, "run", side_effect=_git_diff_answers(0)),
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=[]),
    ):
        assert baseline.main([]) == 1
    out = capsys.readouterr().out
    assert "uv run python scripts/check_mutation_baseline.py" in out
    assert "nothing to mutate" not in out


def test_a_pre_commit_run_that_still_sees_an_unstaged_change_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `--all-files` sets nothing aside, so an unstaged change is still there to see.
    monkeypatch.setenv("PRE_COMMIT", "1")
    with (
        mock.patch.object(baseline.subprocess, "run", side_effect=_git_diff_answers(1)),
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=[]),
    ):
        assert baseline.main([]) == 0


def test_a_run_outside_pre_commit_does_not_ask_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRE_COMMIT", raising=False)
    with (
        mock.patch.object(baseline.subprocess, "run", side_effect=AssertionError("git called")),
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=[]),
    ):
        assert baseline.main([]) == 0


def test_a_git_error_is_read_as_neither_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRE_COMMIT", "1")
    with (
        mock.patch.object(baseline.subprocess, "run", side_effect=_git_diff_answers(128)),
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=[]),
        pytest.raises(subprocess.CalledProcessError),
    ):
        baseline.main([])


def test_real_git_tells_an_unstaged_change_from_a_staged_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """pre-commit's set-aside leaves staged changes in place, so only an unstaged one proves it
    did not run. The real git, with the user's own git settings kept out."""
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(name, os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.com")
    monkeypatch.setenv("PRE_COMMIT", "1")
    module = tmp_path / "m.py"
    module.write_text("x = 1\n", "utf-8")
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "base"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))

    assert baseline.pre_commit_may_have_hidden_changes() is True  # a clean tree
    module.write_text("x = 2\n", "utf-8")
    assert baseline.pre_commit_may_have_hidden_changes() is False  # unstaged: in plain sight
    subprocess.run(["git", "add", "m.py"], cwd=tmp_path, check=True, capture_output=True)
    assert baseline.pre_commit_may_have_hidden_changes() is True  # staged only
