"""scripts/rehearse_release.py: the pure half, which decides what every runbook edit writes and what
the rehearsal's exit code says.

The impure half (a throwaway clone, git, uv) is exercised by running the script itself, which is
what `.github/workflows/rehearse-release.yml` does on every merge. These tests pin the decisions:
which version gets rehearsed, that each runbook edit refuses a tree that has drifted from the
runbook, and that a step which did not run can never add up to a pass.
"""

from __future__ import annotations

import importlib.util
import io
import os
import re
import subprocess
import sys
import typing
from pathlib import Path

import pytest
import yaml
from conftest import copy_of_template

REPO = Path(__file__).resolve().parent.parent
PUBLISH_WORKFLOW = REPO / ".github" / "workflows" / "publish.yml"

_spec = importlib.util.spec_from_file_location(
    "rehearse_release", REPO / "scripts" / "rehearse_release.py"
)
assert _spec and _spec.loader
rehearse_release = importlib.util.module_from_spec(_spec)
sys.modules["rehearse_release"] = rehearse_release
_spec.loader.exec_module(rehearse_release)

StepFailed = rehearse_release.StepFailed
StepNotRun = rehearse_release.StepNotRun
SHA_A = "a" * 40


# --- Which version gets rehearsed ---------------------------------------------------------------


def test_next_patch_bumps_only_the_patch_number() -> None:
    assert rehearse_release.next_patch("0.1.3") == "0.1.4"
    assert rehearse_release.next_patch("1.9.9") == "1.9.10"


@pytest.mark.parametrize("version", ["0.1", "0.1.3.4", "0.1.3rc1", "v0.1.3", ""])
def test_next_patch_refuses_anything_but_three_integers(version: str) -> None:
    with pytest.raises(StepFailed, match="X.Y.Z"):
        rehearse_release.next_patch(version)


def test_a_tagged_version_rehearses_the_next_patch() -> None:
    assert rehearse_release.rehearsal_version("0.1.3", {"v0.1.2", "v0.1.3"}) == "0.1.4"


def test_an_untagged_version_is_a_release_in_progress_and_is_rehearsed_as_is() -> None:
    assert rehearse_release.rehearsal_version("0.1.4", {"v0.1.2", "v0.1.3"}) == "0.1.4"


# --- Runbook step 1: the version ---------------------------------------------------------------


def test_the_pyproject_version_line_is_rewritten_and_its_comment_kept() -> None:
    text = '[project]\nname = "gdmutant"\nversion = "0.1.3"   # the packaged version\n'
    new = rehearse_release.set_pyproject_version(text, "0.1.4")
    assert new == '[project]\nname = "gdmutant"\nversion = "0.1.4"   # the packaged version\n'


@pytest.mark.parametrize(
    "text",
    ['name = "gdmutant"\n', 'version = "0.1.3"\n[tool.x]\nversion = "9"\n'],
    ids=["none", "two"],
)
def test_the_pyproject_edit_needs_exactly_one_version_line(text: str) -> None:
    with pytest.raises(StepFailed, match="Runbook step 1"):
        rehearse_release.set_pyproject_version(text, "0.1.4")


def test_the_real_pyproject_has_the_one_line_the_runbook_edits() -> None:
    # The edit above is only worth something if the real file still has the shape it expects.
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert "0.0.1" in rehearse_release.set_pyproject_version(text, "0.0.1")


# --- Runbook step 2: the changelog -------------------------------------------------------------


def test_the_unreleased_heading_is_dated_and_nothing_else_moves() -> None:
    text = "# Changelog\n\n## [Unreleased]\n\n- a\n\n## [0.1.3] - 2026-09-01\n"
    new = rehearse_release.date_changelog(text, "0.1.4", "2026-09-25", "0.1.3")
    assert new == "# Changelog\n\n## [0.1.4] - 2026-09-25\n\n- a\n\n## [0.1.3] - 2026-09-01\n"


def test_a_changelog_already_dated_for_this_version_is_left_alone() -> None:
    text = "## [0.1.4] - 2026-09-20\n\n- a\n"
    assert rehearse_release.date_changelog(text, "0.1.4", "2026-09-25", "0.1.3") == text


def test_a_changelog_already_dated_for_this_version_keeps_older_releases_below_it() -> None:
    # The early return must not insert a second section when the top is the rehearsed version.
    text = "# Changelog\n\n## [0.1.4] - 2026-09-20\n\n- a\n\n## [0.1.3] - 2026-09-01\n"
    assert rehearse_release.date_changelog(text, "0.1.4", "2026-09-25", "0.1.3") == text


def test_a_changelog_whose_top_is_the_last_release_gets_a_dated_section_above_it() -> None:
    # Between releases the real changelog has no `[Unreleased]` section. That is normal, so the
    # throwaway copy gets the section a release would have, dated for the rehearsed version.
    text = "# Changelog\n\n## [0.1.3] - 2026-09-01\n"
    new = rehearse_release.date_changelog(text, "0.1.4", "2026-09-25", "0.1.3")
    assert new.startswith("# Changelog\n\n## [0.1.4] - 2026-09-25\n\n## [0.1.3] - 2026-09-01")
    assert new.count("## [") == 2


@pytest.mark.parametrize("top", ["## [Unrelased]", "## [unreleased]", "## [TBD]"])
def test_a_top_heading_that_is_neither_unreleased_nor_the_last_release_fails(top: str) -> None:
    text = "# Changelog\n\n" + top + "\n\n- a\n\n## [0.1.3] - 2026-09-01\n"
    with pytest.raises(StepFailed, match="nothing it could date"):
        rehearse_release.date_changelog(text, "0.1.4", "2026-09-25", "0.1.3")


def test_a_release_in_progress_whose_changelog_was_never_dated_fails() -> None:
    # No tag for the packaged version means `last` is None: the top heading is the previous release.
    text = "# Changelog\n\n## [0.1.3] - 2026-09-01\n"
    with pytest.raises(StepFailed, match="nothing it could date"):
        rehearse_release.date_changelog(text, "0.1.4", "2026-09-25", None)


def test_a_changelog_with_no_heading_fails() -> None:
    with pytest.raises(StepFailed, match="no `## \\[...\\]` heading"):
        rehearse_release.date_changelog("# Changelog\n", "0.1.4", "2026-09-25", "0.1.3")


def test_the_dated_changelog_passes_the_real_release_guard() -> None:
    # The two halves must agree: what the rehearsal writes is what check_release_tag.py accepts.
    spec = importlib.util.spec_from_file_location(
        "check_release_tag_for_rehearsal", REPO / "scripts" / "check_release_tag.py"
    )
    assert spec and spec.loader
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    for text in ("## [Unreleased]\n", "## [0.1.3] - 2026-09-01\n"):
        dated = rehearse_release.date_changelog(text, "0.1.4", "2026-09-25", "0.1.3")
        heading = guard.CHANGELOG_HEADING.match(dated.strip().splitlines()[0])
        assert heading, text
        assert heading.group("label") == "0.1.4" and heading.group("date") == "2026-09-25"


# --- The banner URL, fetched at the rehearsed commit -------------------------------------------


def test_the_tag_pinned_banner_url_is_fetched_at_the_commit_instead() -> None:
    url = "https://raw.githubusercontent.com/kphutt/gdmutant/v0.1.4/.github/assets/banner.png"
    expected = (
        f"https://raw.githubusercontent.com/kphutt/gdmutant/{SHA_A}/.github/assets/banner.png"
    )
    assert rehearse_release.rewrite_tag_url(url, "0.1.4", SHA_A) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://raw.githubusercontent.com/kphutt/gdmutant/v0.1.3/.github/assets/banner.png",
        "https://img.shields.io/pypi/v/gdmutant",
    ],
    ids=["another-tag", "a-badge"],
)
def test_every_other_url_is_fetched_as_written(url: str) -> None:
    assert rehearse_release.rewrite_tag_url(url, "0.1.4", SHA_A) == url


def test_the_rewrite_matches_what_the_build_writes() -> None:
    # TAGGED_RAW has to track pyproject.toml's substitution, or the rewrite silently never fires
    # and the banner is fetched at a tag that does not exist.
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    written = re.search(r"replacement = 'src=\"(?P<url>[^']+?)\.github/assets/'", pyproject)
    assert written, "pyproject.toml no longer rewrites the banner src"
    built = written.group("url").replace("$HFPR_VERSION", "0.1.4")
    assert built == rehearse_release.TAGGED_RAW.format(version="0.1.4")


# --- pytest's command line ---------------------------------------------------------------------


def test_the_full_run_keeps_the_coverage_floor() -> None:
    args = rehearse_release.pytest_args(quick=False)
    assert "--no-cov" not in args and args[-1] == "no:cacheprovider"


def test_the_quick_run_drops_coverage_and_names_only_existing_tests() -> None:
    args = rehearse_release.pytest_args(quick=True)
    assert "--no-cov" in args
    for name in rehearse_release.QUICK_TESTS:
        assert name in args and (REPO / name).is_file(), name


def test_pytest_prints_the_warning_lines_step_10_reads() -> None:
    flags = next(arg for arg in rehearse_release.PYTEST if arg.startswith("-r"))
    assert "w" in flags and "f" in flags


# --- Why a failed command failed ---------------------------------------------------------------


def _result(stdout: str, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 1, stdout, stderr)


def test_pytest_failures_are_named_rather_than_the_coverage_table() -> None:
    out = "FAILED tests/a.py::t1\nERROR tests/b.py::t2\nTOTAL 100%\n1 failed, 1 error"
    assert rehearse_release.evidence(_result(out)) == (
        "FAILED tests/a.py::t1\nERROR tests/b.py::t2\n1 failed, 1 error"
    )


def test_a_failed_verify_job_names_which_of_its_steps_went_red() -> None:
    """verify_local.py indents its per-step verdicts, so an unindented match reported only
    `FAILED (1/6)` -- a count, with the one thing the reader needs left out of the report."""
    out = (
        "[5/6] Tests + coverage\n  ok\n\n[6/6] Supply-chain audit (pip-audit)\n"
        "  FAILED: Supply-chain audit (pip-audit)\n\n"
        "------\nFAILED (1/6):\n  - Supply-chain audit (pip-audit)"
    )
    shown = rehearse_release.evidence(_result(out))
    assert "FAILED: Supply-chain audit (pip-audit)" in shown
    assert "FAILED (1/6):" in shown


def test_other_failures_show_the_end_of_the_output() -> None:
    out = "\n".join(f"line {n}" for n in range(30))
    shown = rehearse_release.evidence(_result(out, "boom")).splitlines()
    assert shown[-1] == "boom" and len(shown) == 15


def test_pytest_summary_is_the_last_nonblank_line() -> None:
    assert rehearse_release.pytest_summary(_result("a\n5 passed\n\n")) == "5 passed"
    assert rehearse_release.pytest_summary(_result("")) == "pytest printed nothing"


# --- The verdict: nothing that did not run adds up to a pass ------------------------------------


def _passes() -> str:
    return "fine"


def _fails() -> str:
    raise StepFailed("broken")


def _cannot() -> str:
    raise StepNotRun("no network")


def _crashes() -> str:
    raise KeyError("x")


def test_all_passing_steps_exit_zero() -> None:
    rehearsal = rehearse_release.Rehearsal()
    assert rehearsal.run("a", _passes) and rehearsal.run("b", _passes)
    assert rehearsal.exit_code() == rehearse_release.OK
    assert rehearsal.report().endswith("the release path is clear")


def test_a_failed_step_stops_the_chain_and_exits_one() -> None:
    rehearsal = rehearse_release.Rehearsal()
    assert rehearsal.run("a", _passes)
    assert not rehearsal.run("b", _fails)
    assert rehearsal.exit_code() == rehearse_release.FAILED
    assert "FAIL   b" in rehearsal.report() and "broken" in rehearsal.report()


def test_a_step_that_could_not_run_lets_the_chain_go_on_but_is_never_a_pass() -> None:
    rehearsal = rehearse_release.Rehearsal()
    assert rehearsal.run("a", _cannot)
    assert rehearsal.run("b", _passes)
    assert rehearsal.exit_code() == rehearse_release.NOT_RUN
    assert rehearsal.report().endswith("so this is not a pass")


def test_a_failure_outranks_a_step_that_did_not_run() -> None:
    rehearsal = rehearse_release.Rehearsal()
    rehearsal.run("a", _cannot)
    rehearsal.run("b", _fails)
    assert rehearsal.exit_code() == rehearse_release.FAILED


def test_a_crash_is_a_failure_not_a_traceback() -> None:
    rehearsal = rehearse_release.Rehearsal()
    assert not rehearsal.run("a", _crashes)
    assert rehearsal.steps[0].state == "FAIL" and "KeyError" in rehearsal.steps[0].detail


def test_skipped_steps_are_reported_with_the_reason() -> None:
    rehearsal = rehearse_release.Rehearsal()
    rehearsal.run("a", _fails)
    rehearsal.skip_rest(["b", "c"], "an earlier step failed (a)")
    assert [s.state for s in rehearsal.steps] == ["FAIL", "NOTRUN", "NOTRUN"]
    assert rehearsal.steps[2].detail == "an earlier step failed (a)"


def test_an_empty_rehearsal_is_not_a_pass() -> None:
    assert rehearse_release.Rehearsal().exit_code() == rehearse_release.NOT_RUN


def test_the_exit_codes_are_the_numbers_the_workflow_and_the_runbook_promise() -> None:
    """The one thing about this script that another program reads.

    `.github/workflows/rehearse-release.yml` passes or fails the job on the process exit status,
    and the module docstring and docs/releasing.md each tell a reader what the three numbers mean.
    Every other test in this section compares a verdict against these constants, so all of them
    would still pass with the values swapped or shifted. A mutation sweep found exactly that:
    three surviving mutants, one on each of these three lines, and nothing else in the pure half.
    Pinned to the literals here, because the literals are what the contract is.
    """
    assert (rehearse_release.OK, rehearse_release.FAILED, rehearse_release.NOT_RUN) == (0, 1, 2)
    # The half CI acts on: exactly one of the three is a passing exit status.
    assert [rehearse_release.OK, rehearse_release.FAILED, rehearse_release.NOT_RUN].count(0) == 1


def test_a_missing_tool_stops_before_anything_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rehearse_release.shutil, "which", lambda tool: None)
    rehearsal = rehearse_release.rehearse(quick=True, keep=False)
    assert rehearsal.exit_code() == rehearse_release.NOT_RUN
    assert rehearsal.steps[0].detail == "`git` is not on PATH"


def test_a_crash_deciding_what_to_rehearse_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Working out the version used to happen outside the step machinery, so a tree it could not
    read exited 1 with a traceback and no report at all -- the one exit code the docstring
    reserves for "a step ran and found something wrong"."""

    def boom(repo: Path = REPO) -> rehearse_release.Plan:
        raise RuntimeError("pyproject.toml is unreadable")

    monkeypatch.setattr(rehearse_release, "plan_rehearsal", boom)
    rehearsal = rehearse_release.rehearse(quick=True, keep=False)
    assert [step.name for step in rehearsal.steps] == ["preconditions"]
    assert rehearsal.steps[0].state == "FAIL"
    assert "RuntimeError" in rehearsal.steps[0].detail
    assert rehearsal.exit_code() == rehearse_release.FAILED


# --- Refusing to start, rather than rehearsing something that is not the release path -----------


def _repo(
    path: Path, version: str = "0.1.3", tags: tuple[str, ...] = (), *, then_commit: bool = False
) -> Path:
    """`path` turned into a repository whose one commit packages `version`, with `tags` on that
    commit and, when `then_commit`, an empty commit on top of them.

    These tests are about what `plan_rehearsal` and `make_origin` read from the tags, not about
    making them. So the commit is built once per test run for each version and copied per test
    (`copy_of_template` in conftest.py), and each tag is written as the loose ref file that
    `git tag NAME` writes for a lightweight tag: ``.git/refs/tags/NAME``, holding the commit's
    hash. That saves three git launches per test, and one more per tag.

    A loose ref file is what git reads only with its default ``files`` ref store. ``git init
    --ref-format=files`` would say so outright, but needs git 2.45 or later, newer than some
    machines this suite runs on, so the build checks for the other store, ``.git/reftable``,
    instead and fails there, naming it, rather than letting every tag go unseen."""
    commit = ["git", *rehearse_release.COMMITTER, "commit", "--quiet"]

    def build(template: Path) -> str:
        subprocess.run(["git", "init", "--quiet", "-b", "main"], cwd=template, check=True)
        assert not (template / ".git" / "reftable").exists(), (
            "this git keeps refs in a reftable, so the tag files `_repo` writes would be ignored"
        )
        (template / "pyproject.toml").write_text(
            f'[project]\nversion = "{version}"\n', encoding="utf-8"
        )
        subprocess.run(["git", "add", "-A"], cwd=template, check=True)
        subprocess.run([*commit, "-m", "first"], cwd=template, check=True)
        return rehearse_release.run(["git", "rev-parse", "HEAD"], template).stdout.strip()

    head = copy_of_template(path, f"test_rehearse_release repo {version}", build)
    for tag in tags:
        (path / ".git" / "refs" / "tags" / tag).write_text(f"{head}\n", encoding="ascii")
    if then_commit:
        subprocess.run([*commit, "--allow-empty", "-m", "next"], cwd=path, check=True)
    return path


def test_a_checkout_with_tags_plans_the_next_release(tmp_path: Path) -> None:
    # The positive control: the two refusals below mean nothing if the happy path never runs.
    work = _repo(tmp_path / "ok", tags=("v0.1.3",), then_commit=True)
    plan = rehearse_release.plan_rehearsal(work)
    assert (plan.version, plan.last, plan.tag) == ("0.1.4", "0.1.3", "v0.1.4")
    assert not plan.released_here


def test_a_commit_carrying_its_own_versions_tag_is_rehearsed_as_that_release(
    tmp_path: Path,
) -> None:
    """Release day: the tag is pushed, and the release guard wants a green rehearsal of this commit.
    Planning the next patch here can never pass (the changelog is already dated for this version),
    so a re-run after the tag would be red forever. It is the release in progress instead."""
    work = _repo(tmp_path / "released", tags=("v0.1.2", "v0.1.3"))
    plan = rehearse_release.plan_rehearsal(work)
    assert (plan.version, plan.last, plan.tag, plan.released_here) == (
        "0.1.3",
        None,
        "v0.1.3",
        True,
    )


@pytest.mark.parametrize("released_here", [True, False])
def test_the_throwaway_origin_drops_only_a_released_commits_own_tag(
    tmp_path: Path, released_here: bool
) -> None:
    """The other half of the release-day fix. A kept tag makes the rehearsal's own `git tag`
    fail, so every re-run after the tag push would be red. An earlier release's tag must stay:
    it is what tells the rehearsal which version comes next."""
    work = _repo(tmp_path / "src", tags=("v0.1.2", "v0.1.3") if released_here else ("v0.1.2",))
    plan = rehearse_release.plan_rehearsal(work)
    assert plan.released_here is released_here
    origin = tmp_path / "origin.git"
    rehearse_release.make_origin(work, origin, plan)
    tags = subprocess.run(
        ["git", "tag", "--list"],
        cwd=origin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.split()
    assert tags == ["v0.1.2"]


def test_only_the_packaged_versions_own_tag_counts_as_this_release(tmp_path: Path) -> None:
    # Packaged 0.1.3, with another tag on HEAD as well as its own.
    work = _repo(tmp_path / "other-tag", tags=("v0.1.3", "v9.9.9"))
    assert rehearse_release.plan_rehearsal(work).released_here
    work = _repo(tmp_path / "older", version="0.1.4", tags=("v0.1.3",))  # not 0.1.4's own tag
    plan = rehearse_release.plan_rehearsal(work)
    assert (plan.version, plan.released_here) == ("0.1.4", False)


def test_a_tagless_checkout_refuses_rather_than_rehearsing_a_shipped_version(
    tmp_path: Path,
) -> None:
    """A tagless fetch is indistinguishable from a repository before its first release, and the
    guess it invites is the quiet one: every edit becomes a no-op and the rehearsal passes having
    walked nothing at all."""
    work = _repo(tmp_path / "tagless")
    with pytest.raises(StepNotRun, match="fetch-depth: 0"):
        rehearse_release.plan_rehearsal(work)


def test_an_unpacked_copy_with_no_git_at_all_refuses_to_start(tmp_path: Path) -> None:
    """An unpacked sdist is a tree with no `.git` anywhere above it. `git rev-parse HEAD` there
    used to raise straight out of the rehearsal, past every step the report is made of."""
    copy = tmp_path / "gdmutant-0.1.3"
    copy.mkdir()
    (copy / "pyproject.toml").write_text('[project]\nversion = "0.1.3"\n', encoding="utf-8")
    with pytest.raises(StepNotRun, match="not the root of a git checkout"):
        rehearse_release.plan_rehearsal(copy)


def test_a_mutation_tools_copy_inside_the_checkout_refuses_too(tmp_path: Path) -> None:
    """The case `--is-inside-work-tree` got wrong, and the reason this asks for the toplevel
    instead: mutmut's `mutants/` and a poodle run's temp directory live INSIDE the repository, so
    they are inside a work tree. They are still copies, with a `pyproject.toml` of their own and
    no commit of their own, and a rehearsal there would rehearse the copy."""
    checkout = _repo(tmp_path / "checkout", tags=("v0.1.3",))
    copy = checkout / "mutants"
    copy.mkdir()
    (copy / "pyproject.toml").write_text('[project]\nversion = "0.1.3"\n', encoding="utf-8")
    inside = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=copy,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert inside.stdout.strip() == "true", "the premise of this test: the copy IS inside the tree"
    with pytest.raises(StepNotRun, match="not the root of a git checkout"):
        rehearse_release.plan_rehearsal(copy)


# --- The rehearsal's own commits ----------------------------------------------------------------


def test_the_committer_is_passed_per_command_and_never_stored(tmp_path: Path) -> None:
    """The bug this pins turned the suite step red on every single run.

    tests/test_public_readiness.py scans every tracked file for the clone's LOCAL git identity,
    and the rehearsal's own name is in the tree, so an identity written into the clone with
    `git config` made that test find the rehearsal's own source. Reproduced on the branch that
    added this script: four hits, one of them the `git config` line itself.
    """
    work = _repo(tmp_path / "work")
    (work / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(rehearse_release.commit_args("second"), cwd=work, check=True)
    stored = subprocess.run(
        ["git", "config", "--local", "--get", "user.name"],
        cwd=work,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert stored.stdout.strip() == "", (
        "the rehearsal stored a git identity in the clone, which the suite it runs will find"
    )
    # Named, not merely non-empty: this machine has an ambient identity, so a `commit_args` that
    # had dropped the per-command committer would still have produced a commit with an author.
    author = subprocess.run(
        ["git", "log", "-1", "--format=%an"],
        cwd=work,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    wanted = rehearse_release.COMMITTER[1].removeprefix("user.name=")
    assert author.stdout.strip() == wanted


def test_a_clone_that_stored_an_identity_is_refused_with_the_reason() -> None:
    rehearse_release.refuse_a_stored_identity("")  # the shape the clone must have
    with pytest.raises(StepFailed, match="scans every tracked file"):
        rehearse_release.refuse_a_stored_identity("a release dry run")


@pytest.mark.parametrize(
    ("dirty", "last"),
    [(True, "0.1.3"), (True, None), (False, None)],
    ids=["bumped", "bumped-mid-release", "release-in-progress"],
)
def test_an_unchanged_version_bump_is_fine_only_mid_release(dirty: bool, last: str | None) -> None:
    rehearse_release.refuse_an_unchanged_version_bump(dirty, last, "v0.1.4")


def test_a_version_bump_that_changed_nothing_when_it_had_to_fails() -> None:
    with pytest.raises(StepFailed, match="changed nothing at all"):
        rehearse_release.refuse_an_unchanged_version_bump(False, "0.1.3", "v0.1.4")


def test_the_edit_helper_keeps_line_endings_it_was_given(tmp_path: Path) -> None:
    """Python on Windows turns each LF written by `write_text` into CRLF. The helper must not."""
    lf = tmp_path / "lf.txt"
    lf.write_bytes(b"a\nb\n")
    rehearse_release.rewrite_text(lf, lambda text: text.replace("a", "x"))
    assert lf.read_bytes() == b"x\nb\n"
    crlf = tmp_path / "crlf.txt"
    crlf.write_bytes(b"a\r\nb\r\n")
    rehearse_release.rewrite_text(crlf, lambda text: text)
    assert crlf.read_bytes() == b"a\r\nb\r\n"
    utf8 = tmp_path / "utf8.txt"
    utf8.write_bytes("café — a\n".encode())
    rehearse_release.rewrite_text(utf8, lambda text: text.replace("a\n", "b\n"))
    assert utf8.read_bytes() == "café — b\n".encode()


def _repo_with_windows_checkout_settings(tmp_path: Path) -> Path:
    """A committed LF file in a clone configured the way Git for Windows is: `autocrlf=true`.
    Built once per test run and copied per test (`copy_of_template` in conftest.py)."""

    def build(template: Path) -> None:
        for args in (["init", "--quiet"], ["config", "core.autocrlf", "true"]):
            rehearse_release.run(["git", *args], template)
        (template / "f.txt").write_bytes(b"one\ntwo\n")
        rehearse_release.run(["git", "add", "f.txt"], template)
        rehearse_release.run(
            ["git", *rehearse_release.COMMITTER, "commit", "--quiet", "-m", "base"], template
        )

    work = tmp_path / "work"
    copy_of_template(work, "test_rehearse_release autocrlf repo", build)
    return work


def test_a_rewrite_that_changes_nothing_leaves_the_tree_unchanged(tmp_path: Path) -> None:
    """The release-in-progress state: every edit writes back what is already there. Both the
    helper and the dirtiness check have to agree that nothing moved, and the guard has to fire."""
    work = _repo_with_windows_checkout_settings(tmp_path)
    rehearse_release.rewrite_text(work / "f.txt", lambda text: text)
    assert rehearse_release.tree_has_changes(work) is False
    with pytest.raises(StepFailed, match="changed nothing at all"):
        rehearse_release.refuse_an_unchanged_version_bump(
            rehearse_release.tree_has_changes(work), "0.1.3", "v0.1.4"
        )


def test_the_dirtiness_check_ignores_a_line_ending_only_rewrite(tmp_path: Path) -> None:
    """Defence in depth: even if a future edit does rewrite line endings, `git status` would call
    the file modified while `git commit --all` finds nothing. Content is what the commit sees."""
    work = _repo_with_windows_checkout_settings(tmp_path)
    (work / "f.txt").write_bytes(b"one\r\ntwo\r\n")
    status = rehearse_release.run(["git", "status", "--porcelain"], work).stdout.strip()
    assert status, "premise: git status reports the CRLF rewrite as a modification"
    assert rehearse_release.tree_has_changes(work) is False


def test_the_dirtiness_check_sees_a_staged_edit(tmp_path: Path) -> None:
    """Without `HEAD`, `git diff --quiet` compares the index and misses a staged change."""
    work = _repo_with_windows_checkout_settings(tmp_path)
    rehearse_release.rewrite_text(work / "f.txt", lambda text: text.replace("two", "three"))
    rehearse_release.run(["git", "add", "f.txt"], work)
    assert rehearse_release.tree_has_changes(work) is True


def test_the_dirtiness_check_refuses_to_answer_outside_a_repository(tmp_path: Path) -> None:
    """git exits 129 here. Reading any non-zero exit as "changes" made the guard fail open."""
    with pytest.raises(StepFailed, match="could not be inspected"):
        rehearse_release.tree_has_changes(tmp_path)


def test_the_dirtiness_check_refuses_to_answer_in_a_repository_with_no_head(
    tmp_path: Path,
) -> None:
    """git exits 128 here, the state a fresh clone of an empty origin is in."""
    rehearse_release.run(["git", "init", "--quiet"], tmp_path)
    with pytest.raises(StepFailed, match="could not be inspected"):
        rehearse_release.tree_has_changes(tmp_path)


def test_the_dirtiness_check_sees_a_real_edit(tmp_path: Path) -> None:
    work = _repo_with_windows_checkout_settings(tmp_path)
    rehearse_release.rewrite_text(work / "f.txt", lambda text: text.replace("two", "three"))
    assert rehearse_release.tree_has_changes(work) is True


def test_only_the_version_bump_commit_may_be_empty() -> None:
    """A release already in progress has had every step 1-2 edit made by its release pull request,
    so that commit is genuinely empty and `git commit` exits 1 on it. No other commit gets that
    allowance."""
    assert "--allow-empty" in rehearse_release.commit_args("m", allow_empty=True)
    assert "--allow-empty" not in rehearse_release.commit_args("m")


# --- What the tagged commit is checked with, against what publish.yml checks it with ------------


def _publish_run_steps(job: str) -> list[str]:
    jobs = yaml.safe_load(PUBLISH_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return [step["run"].strip() for step in jobs[job]["steps"] if "run" in step]


@pytest.mark.parametrize(
    ("job", "command"),
    [("verify-ubuntu", rehearse_release.VERIFY), ("license-check", rehearse_release.LICENSE_CHECK)],
    ids=["verify", "license-check"],
)
def test_the_tagged_commit_runs_what_publish_yml_gates_the_upload_on(
    job: str, command: tuple[str, ...]
) -> None:
    """Recurring bug two, pinned: the rehearsal and the real gate are a pair, and the rehearsal is
    the half that can quietly check less. It ran bare `pytest` while publish.yml ran the whole
    `verify` job, so ruff, gdlint, mypy, pip-audit and the license gate were never rehearsed --
    and pip-audit is the one a release can newly fail on its own, because a release regenerates
    `uv.lock`. Both halves now go through scripts/verify_local.py, which reads ci.yml.
    """
    wanted = " ".join(command[command.index("python") :])
    assert any(wanted in step for step in _publish_run_steps(job)), (
        f"publish.yml's {job} job no longer runs `{wanted}`, so the rehearsal is now checking "
        "something other than the gate it exists to rehearse"
    )


def _toolchain(steps: list[dict[str, typing.Any]]) -> list[tuple[str, dict[str, typing.Any]]]:
    """Every action a job sets up, with its settings. Checkout is left out: the rehearsal needs
    full history and the gate checks out one commit, so their checkouts differ on purpose."""
    return [
        (step["uses"], step.get("with", {}))
        for step in steps
        if "uses" in step and not step["uses"].startswith("actions/checkout@")
    ]


def test_the_rehearsal_sets_up_the_toolchain_publish_yml_gates_the_upload_on() -> None:
    """The same pair, one layer down. With no setup-python step, uv took the runner image's own
    Python 3.12.3, while publish.yml's verify-ubuntu got the newest 3.12 (3.12.16 at the time),
    so the two disagreed about one commit's suite: CPython gh-157579 is a fix 3.12.3 lacks. Node
    had the same gap, so this compares every setup step, not one."""
    rehearsal = REPO / ".github" / "workflows" / "rehearse-release.yml"
    (job,) = yaml.safe_load(rehearsal.read_text(encoding="utf-8"))["jobs"].values()
    publish = yaml.safe_load(PUBLISH_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    wanted = _toolchain(publish["verify-ubuntu"]["steps"])
    assert len(wanted) >= 3 and _toolchain(job["steps"]) == wanted


def test_the_quick_run_never_claims_the_gate_it_skipped() -> None:
    quick = rehearse_release.gate_args(quick=True)
    assert "scripts/verify_local.py" not in quick and "--no-cov" in quick


def test_step_summary_names_how_many_verify_steps_ran() -> None:
    out = "verify - Linux\n[1/6] Lint\n  ok\nAll 6 steps of jobs.verify passed on Linux.\nNote: CI"
    assert (
        rehearse_release.step_summary(_result(out)) == "All 6 steps of jobs.verify passed on Linux."
    )


def test_step_summary_falls_back_to_pytests_own_last_line() -> None:
    assert rehearse_release.step_summary(_result("a\n5 passed\n")) == "5 passed"


# --- Windows: a report that cannot be printed is not a report -----------------------------------


def test_the_report_prints_on_a_console_that_cannot_encode_it() -> None:
    """gdmutant already shipped a Windows bug where console output crashed under the legacy cp1252
    code page. This is the far end of a chain that starts one function away: `run` decodes a child
    with ``errors="replace"``, which turns a byte it cannot read into U+FFFD -- a character cp1252
    cannot encode. Printing the report would then raise instead of printing the verdict.

    An em dash is not the test for this. cp1252 encodes that one fine (0x97), which is why the
    first version of this test passed against a `print` that would still have crashed.
    """
    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    rehearse_release.say("a step said � this", console)
    console.flush()
    written = typing.cast(io.BytesIO, console.buffer).getvalue()
    assert written.replace(b"\r\n", b"\n") == b"a step said ? this\n"


def test_every_child_runs_in_utf8_and_without_the_machines_git_hooks() -> None:
    """Two measured traps, both already fixed one script over in check_mutation_baseline.py: a
    child writing cp1252 bytes that this script decodes as UTF-8, and a global `core.hooksPath`
    firing the operator's own pre-commit gate on every throwaway commit the suite makes."""
    assert rehearse_release.CHILD_ENV["PYTHONUTF8"] == "1"
    assert rehearse_release.CHILD_ENV["PYTHONIOENCODING"] == "utf-8"
    assert rehearse_release.CHILD_ENV["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert rehearse_release.CHILD_ENV["GIT_CONFIG_VALUE_0"] == os.devnull
    assert "" not in rehearse_release.CHILD_ENV.values()
    assert rehearse_release.CHILD_ENV["GIT_CONFIG_COUNT"] == "1"


def test_a_child_whose_output_is_not_utf8_is_read_rather_than_raising(tmp_path: Path) -> None:
    script = tmp_path / "noise.py"
    script.write_text(
        "import sys\nsys.stdout.buffer.write(b'before\\xff after')\n", encoding="utf-8"
    )
    result = rehearse_release.run([sys.executable, str(script)], tmp_path)
    assert "before" in result.stdout and "after" in result.stdout
