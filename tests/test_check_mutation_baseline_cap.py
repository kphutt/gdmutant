"""Tests for the mutant cap in `scripts/check_mutation_baseline.py`.

PR #186's diff included gdmutant/engine/survivor_reference.py, almost entirely string literals,
and the resulting poodle run took about fifty minutes and produced no output before the
environment killed it. The fix caps the total mutant count and prints exactly what got dropped
instead of running long and silent. These tests pin the two pieces that decide the cap's
behaviour: resolving the configured limit, and choosing which changed files fit inside it.

Loaded by path (like test_check_release_tag.py) rather than imported as a package: scripts/ has
no __init__.py, and this module is invoked directly by pre-commit and pytest, not imported
elsewhere.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_mutation_baseline.py"
_spec = importlib.util.spec_from_file_location("check_mutation_baseline", _SCRIPT)
assert _spec and _spec.loader
check_mutation_baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_mutation_baseline)


@pytest.fixture(autouse=True)
def _no_real_line_lookup() -> object:
    """These tests name files git has never heard of, or ones the working tree leaves alone, and
    ask what `main` does with a given count. Which lines changed is tests/test_check_mutation_
    baseline_lines.py's subject; here every file is "cannot tell", which keeps it whole."""
    with mock.patch.object(
        check_mutation_baseline,
        "changed_line_ranges",
        side_effect=lambda files, **kw: dict.fromkeys(files),
    ):
        yield


# --- resolve_max_mutants -----------------------------------------------------------------------


def test_default_is_used_when_nothing_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(check_mutation_baseline.MAX_MUTANTS_ENV_VAR, raising=False)
    assert (
        check_mutation_baseline.resolve_max_mutants(None)
        == check_mutation_baseline.DEFAULT_MAX_MUTANTS
    )


def test_env_var_overrides_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(check_mutation_baseline.MAX_MUTANTS_ENV_VAR, "40")
    assert check_mutation_baseline.resolve_max_mutants(None) == 40


def test_command_line_overrides_the_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(check_mutation_baseline.MAX_MUTANTS_ENV_VAR, "40")
    assert check_mutation_baseline.resolve_max_mutants(999) == 999


def test_an_unparsable_env_var_falls_back_to_the_default_instead_of_crashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(check_mutation_baseline.MAX_MUTANTS_ENV_VAR, "not-a-number")
    assert (
        check_mutation_baseline.resolve_max_mutants(None)
        == check_mutation_baseline.DEFAULT_MAX_MUTANTS
    )


# --- select_files_within_cap --------------------------------------------------------------------


def test_everything_fits_when_the_total_is_under_the_cap() -> None:
    files = ["a.py", "b.py"]
    counts = {"a.py": 10, "b.py": 20}
    included, skipped = check_mutation_baseline.select_files_within_cap(files, counts, 100)
    assert sorted(included) == files
    assert skipped == []


def test_the_smallest_files_are_kept_and_the_rest_are_named_as_skipped() -> None:
    # PR #186's own shape: one huge string-literal file alongside ordinary small ones. The small
    # ones should still get checked, and the huge one should be named, not silently dropped.
    files = ["small_a.py", "small_b.py", "huge_strings.py"]
    counts = {"small_a.py": 10, "small_b.py": 15, "huge_strings.py": 500}
    included, skipped = check_mutation_baseline.select_files_within_cap(files, counts, 30)
    assert included == ["small_a.py", "small_b.py"]
    assert skipped == [("huge_strings.py", 500)]


def test_a_single_file_over_the_whole_cap_is_skipped_outright_not_run_partially() -> None:
    files = ["huge.py"]
    counts = {"huge.py": 500}
    included, skipped = check_mutation_baseline.select_files_within_cap(files, counts, 100)
    assert included == []
    assert skipped == [("huge.py", 500)]


def test_a_file_missing_from_counts_is_treated_as_zero_mutants_not_an_error() -> None:
    files = ["untracked.py"]
    included, skipped = check_mutation_baseline.select_files_within_cap(files, {}, 10)
    assert included == ["untracked.py"]
    assert skipped == []


# --- count_mutants_per_file (integration: talks to real poodle through `uv run`) -----------------


def test_count_mutants_per_file_matches_a_real_poodle_generation_pass() -> None:
    # gdmutant/engine/spans.py is small and stable enough to pin an exact count against poodle's
    # own mutant generation (AST parsing only, no test execution) -- if a poodle upgrade changes
    # its mutators, this fails here instead of the cap silently under- or over-counting in the
    # hook.
    counts = check_mutation_baseline.count_mutants_per_file(["gdmutant/engine/spans.py"])
    assert counts.keys() == {"gdmutant/engine/spans.py"}
    assert counts["gdmutant/engine/spans.py"] > 0


def test_the_count_uses_this_interpreter_when_it_already_has_poodle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fast path: no `uv run`, which inside a poodle trial rebuilt a whole venv per call.
    monkeypatch.setattr(check_mutation_baseline.importlib.util, "find_spec", lambda name: object())
    assert check_mutation_baseline._python_with_poodle() == [sys.executable]


def test_the_count_falls_back_to_uv_run_where_poodle_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # pre-commit's minimal hook environment has no poodle, which is why `uv run` exists at all.
    # A fallback that silently used this interpreter there would crash on the poodle import.
    asked: list[str] = []

    def no_poodle(name: str) -> None:
        asked.append(name)

    monkeypatch.setattr(check_mutation_baseline.importlib.util, "find_spec", no_poodle)
    assert check_mutation_baseline._python_with_poodle() == ["uv", "run", "python"]
    assert asked == ["poodle"]


# --- main: the zero-mutant case ------------------------------------------------------------------


class _FakeResult:
    def __init__(self, returncode: int, stdout: str) -> None:
        self.returncode = returncode
        self.stdout = stdout


def test_no_files_changed_still_passes() -> None:
    # Short-circuits before any counting, so this must stay a clean pass.
    with mock.patch.object(check_mutation_baseline, "changed_gdmutant_files", return_value=[]):
        assert check_mutation_baseline.main([]) == 0


def test_zero_measured_mutants_on_changed_files_fails_instead_of_reporting_a_clean_pass() -> None:
    # Files changed, but poodle's own mutant generation found nothing to mutate in any of them.
    # Running poodle here would print "0 survivors out of 0 mutants" -- a passing score that
    # measured nothing. That must not report the same clean exit code as a run that measured
    # everything and found no survivors.
    with (
        mock.patch.object(
            check_mutation_baseline,
            "changed_gdmutant_files",
            return_value=["gdmutant/engine/spans.py"],
        ),
        mock.patch.object(
            check_mutation_baseline,
            "count_mutants_per_file",
            return_value={"gdmutant/engine/spans.py": 0},
        ),
        mock.patch.object(
            check_mutation_baseline.subprocess,
            "run",
            return_value=_FakeResult(0, "no mutants found"),
        ),
    ):
        rc = check_mutation_baseline.main([])
    assert rc != 0, f"zero measured mutants on changed files must not report a clean pass, got {rc}"


def test_every_file_over_the_cap_individually_still_fails_instead_of_a_clean_pass() -> None:
    # Same "gate that passes without checking anything" shape as the zero-measured-mutants case
    # above, reached from the sibling branch: every changed file alone exceeds --max-mutants, so
    # select_files_within_cap() skips all of them, files ends up empty, and poodle never runs.
    # That must not report the same clean exit code as a run that actually measured something.
    with (
        mock.patch.object(
            check_mutation_baseline,
            "changed_gdmutant_files",
            return_value=["huge.py"],
        ),
        mock.patch.object(
            check_mutation_baseline,
            "count_mutants_per_file",
            return_value={"huge.py": 500},
        ),
    ):
        rc = check_mutation_baseline.main(["--max-mutants", "50"])
    assert rc != 0, (
        f"every changed file exceeding the cap individually must not report a clean pass "
        f"(nothing was measured), got {rc}"
    )


def test_a_real_nonzero_mutant_run_reported_clean_by_poodle_still_passes() -> None:
    # Same shape, but with a real nonzero mutant count and poodle reporting a clean run: the
    # ordinary passing case must still pass. Guards against an over-broad fix that fails every run.
    with (
        mock.patch.object(
            check_mutation_baseline,
            "changed_gdmutant_files",
            return_value=["gdmutant/engine/spans.py"],
        ),
        mock.patch.object(
            check_mutation_baseline,
            "count_mutants_per_file",
            return_value={"gdmutant/engine/spans.py": 5},
        ),
        mock.patch.object(
            check_mutation_baseline.subprocess,
            "run",
            return_value=_FakeResult(0, "poodle report: 5 mutants, 0 survivors"),
        ),
    ):
        assert check_mutation_baseline.main([]) == 0


# --- changed_gdmutant_files ---------------------------------------------------------------------


def test_uncommitted_and_untracked_changes_are_mutated_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The regression: this gate used to read a commit-range diff only.

    Mutation testing here is a manual definition-of-done ("run it on changed logic before merge"),
    so the natural moment to run it locally is with the work still dirty -- and `base...HEAD` sees
    nothing then. It printed "nothing to mutate" and exited 0, which cannot be told apart from a
    real pass: this repo's recurring bug one, in the script hardened against that very shape by
    #260. Found 2026-09-07, when three genuinely-changed files were reported as no change.
    """
    committed = tmp_path / "committed.py"
    dirty = tmp_path / "dirty.py"
    brand_new = tmp_path / "brand_new.py"
    for path in (committed, dirty, brand_new):
        path.write_text("x = 1\n", encoding="utf-8")

    def fake_git(args: list[str]) -> list[str]:
        if "ls-files" in args:
            return [str(brand_new)]
        # The commit-range form passes one "base...HEAD" element; the working-tree form a bare
        # "HEAD". Matching on "HEAD" alone would not tell them apart.
        if any("..." in arg for arg in args):
            return [str(committed)]
        return [str(dirty)]

    with mock.patch.object(check_mutation_baseline, "_git_lines", side_effect=fake_git):
        found = check_mutation_baseline.changed_gdmutant_files()

    # All three sources, or the gate measures less than the change it claims to cover.
    assert set(found) == {str(committed), str(dirty), str(brand_new)}


def _git_over(root: Path, by_source: dict[str, list[str]]) -> Any:
    """A stand-in for `_git_lines` that, like git, keeps only the paths under the named folders.
    Each of the three sources names its own files, so one that stops asking for a folder loses
    its file. It answers with absolute paths, so no test has to change directory."""

    def fake_git(args: list[str]) -> list[str]:
        folders = args[args.index("--") + 1 :]
        if "--others" in args:
            source = "untracked"
        elif any("..." in arg for arg in args):
            source = "committed"
        else:
            source = "uncommitted"
        return [
            str(root / f)
            for f in by_source[source]
            if any(f.startswith(folder + "/") for folder in folders)
        ]

    return fake_git


def test_a_changed_script_is_selected_from_each_source_and_tests_or_docs_are_not(
    tmp_path: Path,
) -> None:
    by_source = {
        "committed": ["scripts/c.py", "gdmutant/c.py", "tests/c.py", "docs/c.py"],
        "uncommitted": ["scripts/u.py", "scripts/notes.md", "tests/u.py"],
        "untracked": ["scripts/n.py", "docs/n.py"],
    }
    for names in by_source.values():
        for name in names:
            (tmp_path / name).parent.mkdir(exist_ok=True)
            (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    fake = _git_over(tmp_path, by_source)
    with mock.patch.object(check_mutation_baseline, "_git_lines", side_effect=fake):
        found = check_mutation_baseline.changed_gdmutant_files()
    # A .py file under each covered folder, from every source; not a non-Python file, and not
    # tests/ or docs/.
    assert sorted(found) == sorted(
        str(tmp_path / f) for f in ("scripts/c.py", "gdmutant/c.py", "scripts/u.py", "scripts/n.py")
    )


def test_the_nothing_to_mutate_message_names_every_covered_folder(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with mock.patch.object(check_mutation_baseline, "changed_gdmutant_files", return_value=[]):
        assert check_mutation_baseline.main([]) == 0
    assert "no gdmutant/ or scripts/ .py files changed" in capsys.readouterr().out


def test_the_covered_folders_are_gdmutant_and_scripts() -> None:
    assert check_mutation_baseline.MUTATED_FOLDERS == ("gdmutant", "scripts")


def test_a_file_named_by_two_sources_is_mutated_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A file both committed on the branch AND edited again since appears in two of the three
    # sources. Mutating it twice would double its cost against the cap for no extra coverage.
    same = tmp_path / "same.py"
    same.write_text("x = 1\n", encoding="utf-8")

    with mock.patch.object(check_mutation_baseline, "_git_lines", return_value=[str(same)]):
        assert check_mutation_baseline.changed_gdmutant_files() == [str(same)]


def test_the_poodle_run_forces_utf8_so_the_report_can_be_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without UTF-8, poodle finishes every mutant and then dies writing its own report.

    `poodle/reporters/basic.py` echoes each surviving mutant's unified diff. A diff carrying any
    non-ASCII character raises `UnicodeEncodeError` out of `cp1252.py` on a default Windows console,
    after all the work is done, so the run looks like it hangs or fails at the end rather than like
    an encoding bug. Observed 2026-09-15 on a 278-mutant sweep: it crashed there without these two
    variables, and wrote its full report with them.
    """
    captured: dict[str, dict[str, str]] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> mock.Mock:
        captured["env"] = kwargs.get("env")  # type: ignore[assignment]
        return mock.Mock(returncode=0, stdout="")

    src = tmp_path / "one.py"
    src.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(check_mutation_baseline, "changed_gdmutant_files", lambda: [str(src)])
    monkeypatch.setattr(
        check_mutation_baseline, "count_mutants_per_file", lambda files, **kw: {str(src): 1}
    )
    monkeypatch.setattr(check_mutation_baseline.subprocess, "run", fake_run)

    check_mutation_baseline.main([])

    env = captured.get("env")
    assert env is not None, "the poodle run must pass an explicit env, not inherit the console's"
    assert env.get("PYTHONUTF8") == "1"
    assert env.get("PYTHONIOENCODING") == "utf-8"
    # And the machine's global git hooks are neutralised for the sweep: tests that commit to a
    # throwaway repo would otherwise run the operator's secret-scan gate once per mutant, which
    # cannot change a verdict and more than doubled the plain suite's run time when measured.
    assert env.get("GIT_CONFIG_COUNT") == "1"
    assert env.get("GIT_CONFIG_KEY_0") == "core.hooksPath"
    assert env.get("GIT_CONFIG_VALUE_0") == os.devnull


def test_the_poodle_run_sets_no_variable_to_an_empty_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Windows cannot keep an empty variable once Python writes it back.

    A child process inherits an empty `GIT_CONFIG_VALUE_0`, but on Windows `os.environ[name] = ""`
    deletes the variable from the real process environment. So a test that sets that variable with
    `monkeypatch` and has it put back leaves `GIT_CONFIG_COUNT=1` with no value, and every later
    git call in the trial fails with "missing config value GIT_CONFIG_VALUE_0". The real-git test
    in test_check_mutation_baseline_lines.py does exactly that, so the clean run failed on Windows
    before any mutant ran."""
    captured: dict[str, dict[str, str]] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> mock.Mock:
        captured["env"] = kwargs.get("env")  # type: ignore[assignment]
        return mock.Mock(returncode=0, stdout="")

    src = tmp_path / "one.py"
    src.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(check_mutation_baseline, "changed_gdmutant_files", lambda: [str(src)])
    monkeypatch.setattr(
        check_mutation_baseline, "count_mutants_per_file", lambda files, **kw: {str(src): 1}
    )
    monkeypatch.setattr(check_mutation_baseline.subprocess, "run", fake_run)

    check_mutation_baseline.main([])

    added = {k: v for k, v in captured["env"].items() if os.environ.get(k) != v}
    assert added, "the poodle run adds its own variables"
    assert [k for k, v in added.items() if v == ""] == []


def test_the_poodle_run_never_gets_the_callers_github_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Some scripts change live repository settings through `gh`, and a mutant can drop the guard
    that keeps a test away from it. `gh` uses GH_TOKEN before a stored login, so that one wins."""
    monkeypatch.setenv("GH_TOKEN", "the caller's own")
    seen: list[dict[str, str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> mock.Mock:
        seen.append(kwargs["env"])
        return mock.Mock(returncode=0, stdout="")

    src = tmp_path / "one.py"
    src.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(check_mutation_baseline, "changed_gdmutant_files", lambda: [str(src)])
    monkeypatch.setattr(
        check_mutation_baseline, "count_mutants_per_file", lambda files, **kw: {str(src): 1}
    )
    monkeypatch.setattr(check_mutation_baseline.subprocess, "run", fake_run)

    check_mutation_baseline.main([])

    assert seen[-1]["GH_TOKEN"] == "no-github-access-in-a-mutation-trial"


def test_the_poodle_run_goes_through_uv_run_so_its_pytest_comes_from_the_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Poodle's trials run `pytest` by name from PATH. A bare interpreter (`.venv/bin/python`,
    no activated venv) would find some other pytest, so the run step always starts `uv run`,
    even where this interpreter could already import poodle."""
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> mock.Mock:
        captured["cmd"] = cmd
        return mock.Mock(returncode=0, stdout="")

    src = tmp_path / "one.py"
    src.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(check_mutation_baseline, "changed_gdmutant_files", lambda: [str(src)])
    monkeypatch.setattr(
        check_mutation_baseline, "count_mutants_per_file", lambda files, **kw: {str(src): 1}
    )
    monkeypatch.setattr(check_mutation_baseline, "_python_with_poodle", lambda: [sys.executable])
    monkeypatch.setattr(check_mutation_baseline.subprocess, "run", fake_run)

    check_mutation_baseline.main([])

    assert captured["cmd"][:3] == ["uv", "run", "python"]
