"""The dogfood's version-reading path, proven against a tiny fake clone.

CI never sets ``GDMUTANT_GDUNIT4_CLONE`` (a real GdUnit4 clone is a download), so
``tests/test_dogfood_gdunit4.py`` only runs on a machine that has one. These tests build a
two-tag git repository in ``tmp_path`` and check what that path must do: read each tag's own files,
leave the clone's working tree alone, and fail (not skip) when a tag is missing.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from dogfood_clone import ADDON_SRC, TagNotInClone, extract_addon_src

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=_GIT_ENV)


@pytest.fixture(scope="module")
def fake_clone(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repo with ``v1`` holding ``old.gd`` and ``v2`` holding ``new.gd``; HEAD is on v2."""
    repo = tmp_path_factory.mktemp("fake") / "clone"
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
