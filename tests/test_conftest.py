"""Tests for the shared test helpers in conftest.py."""

import fnmatch
import os
import subprocess
from pathlib import Path

import conftest
import pytest
import template_cache
from conftest import copy_of_template, quiet_git, start_template_session
from launch_budget import COUNTER

from gdmutant import cli
from gdmutant.cli import _git_backup


def test_a_cwd_scratch_folder_is_made_and_removed_below_a_folder_collection_skips(
    request: pytest.FixtureRequest,
) -> None:
    # A pytest a test starts in the checkout lists every entry of the checkout while it collects.
    # A scratch folder made and removed right there by another worker once failed that collection
    # on a Windows runner. So the folder that comes and goes must sit one level down, under a kept
    # folder whose name pytest's `norecursedirs` skips, and it must still be on the working
    # directory's drive, which is what `relpath` needs.
    parent = Path.cwd() / conftest.CWD_SCRATCH
    with conftest.cwd_scratch_dir() as scratch:
        assert scratch.parent == parent
        assert scratch.is_dir()
        assert not any(scratch.iterdir())
        assert not Path(os.path.relpath(scratch)).is_absolute()
    assert not scratch.exists()
    assert parent.is_dir()
    norecurse = request.config.getini("norecursedirs")
    assert any(fnmatch.fnmatch(parent.name, pattern) for pattern in norecurse)


def test_a_template_is_built_inside_pytests_own_temporary_directory(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # pytest prunes its own directory on a later run, so a killed run cannot leave one behind.
    built: list[Path] = []
    copy_of_template(tmp_path / "copy", "test_conftest probe", built.append)
    assert built[0].is_relative_to(tmp_path_factory.getbasetemp())


def test_a_new_session_builds_its_templates_again(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # The templates this process already built are put back afterwards: forgetting them would make
    # every later test in this process build its template a second time, which the launch ratchet
    # books as once-per-process work and so would count twice.
    saved_templates = dict(template_cache._TEMPLATES)
    saved_root = list(template_cache._TEMPLATE_ROOT)
    built: list[Path] = []
    try:
        copy_of_template(tmp_path / "first", "test_conftest session probe", built.append)
        start_template_session(tmp_path_factory.mktemp("next-session"))
        copy_of_template(tmp_path / "second", "test_conftest session probe", built.append)
    finally:
        template_cache._TEMPLATES.clear()
        template_cache._TEMPLATES.update(saved_templates)
        template_cache._TEMPLATE_ROOT[:] = saved_root
    assert len(built) == 2
    assert built[1].parent.name.startswith("next-session")


def test_a_template_copy_leaves_out_a_lock_file_a_git_still_at_work_left(tmp_path: Path) -> None:
    def build(template: Path) -> None:
        (template / ".git" / "objects").mkdir(parents=True)
        (template / ".git" / "objects" / "maintenance.lock").write_text("", encoding="utf-8")
        (template / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    copy_of_template(tmp_path, "test_conftest lock probe", build)
    assert (tmp_path / ".git" / "HEAD").is_file()
    assert not (tmp_path / ".git" / "objects" / "maintenance.lock").exists()


def test_git_upkeep_is_off_for_every_git_the_suite_starts() -> None:
    settings = {
        os.environ[f"GIT_CONFIG_KEY_{i}"]: os.environ[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(int(os.environ["GIT_CONFIG_COUNT"]))
    }
    assert settings["maintenance.auto"] == "false"
    assert settings["gc.auto"] == "0"


def test_quiet_git_adds_after_existing_settings_and_never_twice() -> None:
    environ = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "gc.auto", "GIT_CONFIG_VALUE_0": "7"}
    quiet_git(environ)
    quiet_git(environ)
    assert environ == {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "gc.auto",
        "GIT_CONFIG_VALUE_0": "7",
        "GIT_CONFIG_KEY_1": "maintenance.auto",
        "GIT_CONFIG_VALUE_1": "false",
    }


def test_outside_any_repo_the_stand_in_gives_what_git_itself_gives(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    source = tmp_path / "f.gd"
    source.write_text("func f():\n\tpass\n", encoding="utf-8")
    assert conftest._outside_any_repo(str(source)), "premise: no repository above tmp_path"
    before = COUNTER.launches[request.node.nodeid]
    stood_in = cli._git_backup(str(source))
    assert COUNTER.launches[request.node.nodeid] == before, "the stand-in started a git"
    real = _git_backup(str(source))
    assert COUNTER.launches[request.node.nodeid] == before + 1, "the real call asked git"
    assert stood_in == real
    assert real.backed_up is None and "not a git repository" in real.reason


def test_a_source_inside_a_repository_gets_the_real_git_call(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    def build(template: Path) -> None:
        subprocess.run(["git", "init", "--quiet"], cwd=template, check=True)

    copy_of_template(tmp_path, "test_conftest empty repo", build)
    source = tmp_path / "f.gd"
    source.write_text("func f():\n\tpass\n", encoding="utf-8")
    before = COUNTER.launches[request.node.nodeid]
    backup = cli._git_backup(str(source))
    assert COUNTER.launches[request.node.nodeid] == before + 1
    assert backup.backed_up is False, "git itself called the untracked file not backed up"


def test_a_probe_that_could_not_get_gits_answer_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(conftest, "_NOT_A_REPO", [])
    answers = iter([subprocess.CompletedProcess([], 0, "", ""), _NOT_A_REPO_ANSWER])
    monkeypatch.setattr(conftest, "_REAL_RUN", lambda *a, **k: next(answers))
    assert conftest._not_a_repo_answer(_git_backup) is None  # exit 0: not git's answer outside
    assert conftest._not_a_repo_answer(_git_backup) is _NOT_A_REPO_ANSWER  # asked again
    assert conftest._not_a_repo_answer(_git_backup) is _NOT_A_REPO_ANSWER  # and now kept


_NOT_A_REPO_ANSWER = subprocess.CompletedProcess([], 128, "", "fatal: not a git repository\n")
