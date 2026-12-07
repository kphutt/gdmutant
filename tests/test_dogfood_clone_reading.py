"""The dogfood's version-reading path, proven against a tiny fake clone.

``tests/test_dogfood_gdunit4.py`` needs a real GdUnit4 clone (CI's GdUnit4 self-test worker
builds one, ``scripts/fetch_gdunit4_tags.py``), so a plain ``uv run pytest`` skips it. These tests
build a two-tag git repository in ``tmp_path`` and check what that path must do: read each tag's
own files, leave the clone's working tree alone, and fail (not skip) when a tag is missing.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import copy_of_template
from dogfood_clone import (
    ADDON_SRC,
    GDUNIT4_VERSIONS,
    TagNotInClone,
    extract_addon_src,
    git_env,
    unparseable_in_cli_selection,
)

_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(repo: Path, *args: str) -> None:
    env = {**git_env(), **_GIT_IDENTITY}
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _build_clone(root: Path) -> Path:
    """A repo with ``v1`` holding ``old.gd`` and ``v2`` holding ``new.gd``; HEAD is on v2."""
    repo = root / "clone"
    src = repo / ADDON_SRC
    src.mkdir(parents=True)
    _git(repo, "init", "-q")
    (src / "old.gd").write_text("var a = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "tag", "v1")
    (src / "old.gd").unlink()
    (src / "new.gd").write_text("var b = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two")
    _git(repo, "tag", "v2")
    return repo


@pytest.fixture(scope="module")
def fake_clone(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A copy of the two-tag repository, built once per process as a template. pytest-xdist can
    split this module's tests across workers, and each worker then builds its own, so the build's
    git calls are booked once per process (`copy_of_template`), not to whichever test ran first."""
    root = tmp_path_factory.mktemp("fake")
    copy_of_template(root, "test_dogfood_clone_reading two-tag clone", _build_template)
    return root / "clone"


def _build_template(root: Path) -> None:
    """`_build_clone` for `copy_of_template`, which must get no path inside its template back."""
    _build_clone(root)


def test_each_tag_yields_its_own_files(fake_clone: Path, tmp_path: Path) -> None:
    one = extract_addon_src(fake_clone, "v1", tmp_path / "out1")
    two = extract_addon_src(fake_clone, "v2", tmp_path / "out2")
    assert sorted(p.name for p in one.iterdir()) == ["old.gd"]
    assert sorted(p.name for p in two.iterdir()) == ["new.gd"]


def test_reading_a_tag_leaves_the_clone_working_tree_alone(
    fake_clone: Path, tmp_path: Path
) -> None:
    before = sorted(p.name for p in (fake_clone / ADDON_SRC).iterdir())
    extract_addon_src(fake_clone, "v1", tmp_path / "out")
    assert sorted(p.name for p in (fake_clone / ADDON_SRC).iterdir()) == before == ["new.gd"]


def test_a_missing_tag_fails_with_a_clear_message(fake_clone: Path, tmp_path: Path) -> None:
    with pytest.raises(TagNotInClone, match=r"tag v9\.9\.9 is not in the clone"):
        extract_addon_src(fake_clone, "v9.9.9", tmp_path / "out")


def _run_dogfood(clone: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GDMUTANT_GDUNIT4_CLONE": str(clone)}
    return subprocess.run(
        [
            sys.executable, "-m", "pytest", "tests/test_dogfood_gdunit4.py",
            "--no-cov", "-p", "no:cacheprovider", "-q", f"--basetemp={tmp_path / 'bt'}",
        ],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )  # fmt: skip


def test_the_dogfood_fails_not_skips_when_a_tag_is_missing(
    fake_clone: Path, tmp_path: Path
) -> None:
    """The fake clone has neither v6.0.0 nor v6.2.3, so the real dogfood module, pointed at it,
    must report failures and no pass-by-skip."""
    result = _run_dogfood(fake_clone, tmp_path)
    assert result.returncode != 0, result.stdout
    assert "is not in the clone" in result.stdout
    assert "skipped" not in result.stdout.splitlines()[-1]


def test_a_git_hooks_environment_does_not_redirect_the_clone_or_its_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run from a git hook, git exports GIT_DIR and friends. Building the fake clone and reading a
    tag from it must still act on the clone, so the hook's own repository is never touched. The
    decoy does not exist: a leaked GIT_DIR would make `git init` create it."""
    decoy = tmp_path / "decoy.git"
    monkeypatch.setenv("GIT_DIR", str(decoy))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "decoy_worktree"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "decoy.index"))
    clone = _build_clone(tmp_path / "fresh")
    out = extract_addon_src(clone, "v1", tmp_path / "out")
    assert sorted(p.name for p in out.iterdir()) == ["old.gd"]
    assert not decoy.exists()
    assert not (tmp_path / "decoy.index").exists()


def test_the_odd_file_decision_uses_the_files_the_cli_keeps(tmp_path: Path) -> None:
    """The CLI prints its "couldn't parse" note only for files it kept: a broken test file is
    dropped before parsing, so the dogfood must not demand a note for it, and a broken file the
    CLI does keep must count."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "real.gd").write_text("var a = 1\n", encoding="utf-8")
    (src / "broken_test.gd").write_text("var = = =\n", encoding="utf-8")
    assert unparseable_in_cli_selection(src) == []
    (src / "broken.gd").write_text("var = = =\n", encoding="utf-8")
    assert [Path(f).name for f in unparseable_in_cli_selection(src)] == ["broken.gd"]
    (src / "binary.gd").write_bytes(b"\xff\xfe\x00")
    assert sorted(Path(f).name for f in unparseable_in_cli_selection(src)) == [
        "binary.gd",
        "broken.gd",
    ]


def test_the_newest_dogfood_version_is_the_one_the_install_script_pins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GDUNIT4_VERSIONS` repeats the release `scripts/install_gdunit4.py` pins, because the
    dogfood must cover the pin. When the pin moves, this fails until the list follows it."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "scripts"))
    pin = importlib.import_module("install_gdunit4").PIN_VERSION
    assert GDUNIT4_VERSIONS[-1] == pin, (
        f"scripts/install_gdunit4.py pins {pin}, but the newest version the dogfood covers is "
        f"{GDUNIT4_VERSIONS[-1]}: update GDUNIT4_VERSIONS in tests/dogfood_clone.py"
    )
