"""Tests for the changed-lines filter in `scripts/check_mutation_baseline.py` (GM-39).

The hook used to mutate whole changed files and, over its cap of 50 mutants, drop whole files, so a
one-line edit to a large file was not mutation-checked at all. It now keeps only the mutants whose
lines the diff against `origin/main` adds or changes, and applies the cap after that.

These tests use fakes for git and for the poodle run. The one real poodle call is mutant
*generation* (AST parsing, no test is run), in-process.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import poodle.cli
import poodle.mutate
import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_mutation_baseline.py"
_spec = importlib.util.spec_from_file_location("check_mutation_baseline_lines", _SCRIPT)
assert _spec and _spec.loader
baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(baseline)


def _diff(name: str, *hunks: str, old: str | None = None) -> str:
    """One file's `git diff -U0` text. `hunks` are bare headers such as "@@ -3 +3 @@"."""
    old_name = old or name
    lines = [f"diff --git a/{old_name} b/{name}", "index 1111111..2222222 100644"]
    lines += [f"--- a/{old_name}", f"+++ b/{name}"]
    for hunk in hunks:
        lines += [hunk, "-old", "+new"]
    return "\n".join(lines) + "\n"


# --- mutant_on_changed_lines ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "last", "keep"),
    [
        (5, 5, True),  # exactly the changed line
        (4, 4, False),  # the line before
        (6, 6, False),  # the line after
        (3, 5, True),  # a multi-line mutant that ends on the changed line
        (5, 9, True),  # one that starts on it
        (1, 9, True),  # one that spans it
    ],
)
def test_a_mutant_is_kept_when_any_of_its_lines_changed(first: int, last: int, keep: bool) -> None:
    assert baseline.mutant_on_changed_lines(first, last, [[5, 5]]) is keep


def test_none_keeps_every_mutant_and_an_empty_list_keeps_none() -> None:
    assert baseline.mutant_on_changed_lines(1, 1, None) is True
    assert baseline.mutant_on_changed_lines(1, 1, []) is False


# --- parse_added_lines ---------------------------------------------------------------------------


def test_a_one_line_edit_is_one_range() -> None:
    assert baseline.parse_added_lines(_diff("a.py", "@@ -7 +7 @@")) == {"a.py": [[7, 7]]}


def test_a_hunk_with_a_length_covers_that_many_lines() -> None:
    assert baseline.parse_added_lines(_diff("a.py", "@@ -7,2 +7,4 @@")) == {"a.py": [[7, 10]]}


def test_several_hunks_give_several_ranges() -> None:
    got = baseline.parse_added_lines(_diff("a.py", "@@ -2 +2 @@", "@@ -9,0 +10,2 @@"))
    assert got == {"a.py": [[2, 2], [10, 11]]}


def test_a_change_that_only_deletes_lines_has_an_empty_range_list() -> None:
    # `+4,0` is git's way of saying nothing was added. The file is present, with no line.
    assert baseline.parse_added_lines(_diff("a.py", "@@ -5,3 +4,0 @@")) == {"a.py": []}


def test_a_new_file_is_all_its_lines() -> None:
    text = "diff --git a/n.py b/n.py\nnew file mode 100644\n--- /dev/null\n+++ b/n.py\n"
    text += "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n"
    assert baseline.parse_added_lines(text) == {"n.py": [[1, 3]]}


def test_a_deleted_file_adds_nothing_and_is_not_listed() -> None:
    text = "diff --git a/d.py b/d.py\ndeleted file mode 100644\n--- a/d.py\n+++ /dev/null\n"
    text += "@@ -1,2 +0,0 @@\n-a\n-b\n"
    assert baseline.parse_added_lines(text) == {}


def test_a_rename_with_an_edit_counts_only_the_edited_lines_under_the_new_name() -> None:
    text = (
        "diff --git a/old.py b/new.py\nsimilarity index 90%\nrename from old.py\nrename to new.py\n"
    )
    text += "--- a/old.py\n+++ b/new.py\n@@ -3 +3 @@\n-a\n+b\n"
    assert baseline.parse_added_lines(text) == {"new.py": [[3, 3]]}


def test_a_pure_rename_has_no_section_at_all() -> None:
    text = "diff --git a/old.py b/new.py\nsimilarity index 100%\n"
    text += "rename from old.py\nrename to new.py\n"
    assert baseline.parse_added_lines(text) == {}


def test_an_added_line_that_reads_like_a_file_header_is_not_one() -> None:
    # Added text "++ b/other.py" shows in a hunk as "+++ b/other.py". Read as a header, it would
    # move the following ranges to a file that was never changed.
    text = _diff("a.py", "@@ -1 +1 @@") + "+++ b/other.py\n@@ -9 +9 @@\n-x\n+y\n"
    assert baseline.parse_added_lines(text) == {"a.py": [[1, 1], [9, 9]]}


def test_a_line_break_character_inside_an_added_line_does_not_split_the_diff() -> None:
    # `str.splitlines` also breaks on U+2028, form feed, U+0085 and a lone CR. Added text holding
    # one could leave a fragment that starts with `diff --git `, read as a new header, and the
    # later hunk would be dropped. Only a newline ends a diff line.
    diff = (
        "diff --git a/gdmutant/x.py b/gdmutant/x.py\n--- a/gdmutant/x.py\n+++ b/gdmutant/x.py\n"
        "@@ -3 +3 @@\n-a = 1\n+a = ' diff --git '\n@@ -9 +9 @@\n-b = 1\n+b = 2\n"
    )
    assert baseline.parse_added_lines(diff) == {"gdmutant/x.py": [[3, 3], [9, 9]]}


def test_a_name_with_a_space_is_read_up_to_the_tab_git_adds_after_it() -> None:
    # git ends the `+++` name with a tab when the name holds a space, so the tab (not the space)
    # is where the name stops.
    text = _diff("gdmutant/my file.py", "@@ -2 +2 @@").replace(
        "+++ b/gdmutant/my file.py", "+++ b/gdmutant/my file.py" + chr(9)
    )
    assert baseline.parse_added_lines(text) == {"gdmutant/my file.py": [[2, 2]]}


def test_a_quoted_file_name_makes_the_whole_diff_unreadable() -> None:
    # Returning None sends every file down the keep-it-whole path instead of guessing.
    text = 'diff --git "a/we\\tird.py" "b/we\\tird.py"\n--- "a/we\\tird.py"\n+++ "b/we\\tird.py"\n'
    assert baseline.parse_added_lines(text + "@@ -1 +1 @@\n") is None


# --- changed_line_ranges -------------------------------------------------------------------------


class _Git:
    """A stand-in for the two git helpers, keyed on the subcommand."""

    def __init__(
        self, untracked: list[str], tracked: list[str], diff: str = "", merge_base: str = "abc123"
    ) -> None:
        self.untracked, self.tracked, self.diff = untracked, tracked, diff
        self.merge_base = merge_base
        self.diff_calls: list[list[str]] = []

    def lines(self, args: list[str]) -> list[str]:
        if args[0] == "merge-base":
            return [self.merge_base]
        return self.untracked if "--others" in args else self.tracked

    def text(self, args: list[str]) -> str:
        self.diff_calls.append(args)
        return self.diff


def _ranges(git: _Git, files: list[str], tmp_path: Path) -> dict[str, Any]:
    with (
        mock.patch.object(baseline, "_git_lines", side_effect=git.lines),
        mock.patch.object(baseline, "_git_text", side_effect=git.text),
    ):
        return baseline.changed_line_ranges(files)


def test_an_untracked_file_is_all_of_its_lines(tmp_path: Path) -> None:
    new = tmp_path / "new.py"
    new.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    got = _ranges(_Git([str(new)], []), [str(new)], tmp_path)
    assert got == {str(new): [[1, 3]]}


def test_an_empty_untracked_file_still_gets_a_range_instead_of_none(tmp_path: Path) -> None:
    new = tmp_path / "empty.py"
    new.write_text("", encoding="utf-8")
    assert _ranges(_Git([str(new)], []), [str(new)], tmp_path) == {str(new): [[1, 1]]}


def test_a_tracked_file_gets_its_changed_lines_from_one_diff_against_the_merge_base(
    tmp_path: Path,
) -> None:
    git = _Git([], ["gdmutant/a.py", "gdmutant/b.py"], _diff("gdmutant/a.py", "@@ -7 +7 @@"))
    got = _ranges(git, ["gdmutant/a.py", "gdmutant/b.py"], tmp_path)
    # b.py is tracked and in the list but the diff does not mention it: nothing in it changed.
    assert got == {"gdmutant/a.py": [[7, 7]], "gdmutant/b.py": []}
    # One diff for every file, numbered in the working tree and against the merge base, so a line
    # edited after a commit is counted once, at today's line number.
    assert len(git.diff_calls) == 1
    assert "abc123" in git.diff_calls[0]
    assert "-M" in git.diff_calls[0]
    # -U0 so a hunk is exactly the changed lines, no context. quotepath off so a non-ASCII name is
    # not quoted into something that no longer matches the path.
    assert "-U0" in git.diff_calls[0]
    assert "core.quotepath=off" in git.diff_calls[0]


def test_only_the_changed_lines_of_a_script_are_read_from_the_diff(tmp_path: Path) -> None:
    git = _Git([], ["scripts/s.py", "scripts/t.py"], _diff("scripts/s.py", "@@ -4 +4 @@"))
    asked: list[list[str]] = []

    def lines(args: list[str]) -> list[str]:
        asked.append(args)
        return git.lines(args)

    with (
        mock.patch.object(baseline, "_git_lines", side_effect=lines),
        mock.patch.object(baseline, "_git_text", side_effect=git.text),
    ):
        got = baseline.changed_line_ranges(["scripts/s.py", "scripts/t.py"])
    assert got == {"scripts/s.py": [[4, 4]], "scripts/t.py": []}
    # Both listings and the diff are limited to the covered folders, so a script is read and
    # tests/ never is.
    folders = list(baseline.MUTATED_FOLDERS)
    listings = [a for a in asked if a[0] == "ls-files"]
    assert len(listings) == 2
    for call in [*listings, git.diff_calls[0]]:
        assert call[call.index("--") + 1 :] == folders


def test_a_file_with_a_lone_cr_is_kept_whole_because_poodle_counts_lines_differently(
    tmp_path: Path,
) -> None:
    # git numbers lines by newline only, while poodle's numbers come from `ast`, which also breaks
    # on a lone CR. Below a CR inside this docstring the two are a line apart, so a range from git
    # would keep a mutant on an unchanged line and drop the edited one. Valid Python on purpose.
    tracked = tmp_path / "cr.py"
    tracked.write_bytes(b'"""one\rtwo"""\nx = 1\ny = 2\n')
    fresh = tmp_path / "fresh.py"
    fresh.write_bytes(b'"""one\rtwo"""\nz = 3\n')
    diff = _diff(str(tracked), "@@ -3 +3 @@")
    got = _ranges(_Git([str(fresh)], [str(tracked)], diff), [str(tracked), str(fresh)], tmp_path)
    assert got == {str(tracked): None, str(fresh): None}
    compile(tracked.read_bytes(), "cr.py", "exec")  # the file really parses


def test_a_file_with_only_crlf_line_ends_is_still_narrowed(tmp_path: Path) -> None:
    # CRLF is one line break to git and to `ast` alike, so it needs no special case.
    crlf = tmp_path / "crlf.py"
    crlf.write_bytes(b"x = 1\r\ny = 2\r\n")
    lf = tmp_path / "lf.py"
    lf.write_bytes(b"x = 1\ny = 2\n")
    diff = _diff(str(crlf), "@@ -2 +2 @@") + _diff(str(lf), "@@ -1 +1 @@")
    got = _ranges(_Git([], [str(crlf), str(lf)], diff), [str(crlf), str(lf)], tmp_path)
    assert got == {str(crlf): [[2, 2]], str(lf): [[1, 1]]}


def test_a_file_git_does_not_know_is_kept_whole_not_narrowed(tmp_path: Path) -> None:
    got = _ranges(_Git([], []), ["gdmutant/mystery.py"], tmp_path)
    assert got == {"gdmutant/mystery.py": None}


def test_an_unreadable_diff_keeps_tracked_files_whole(tmp_path: Path) -> None:
    quoted = 'diff --git "a/x" "b/x"\n+++ "b/x"\n'
    got = _ranges(_Git([], ["gdmutant/a.py"], quoted), ["gdmutant/a.py"], tmp_path)
    assert got == {"gdmutant/a.py": None}


def test_a_failing_git_diff_surfaces_instead_of_reading_as_no_change() -> None:
    boom = subprocess.CalledProcessError(128, ["git", "diff"])
    git = _Git([], ["gdmutant/a.py"])
    with (
        mock.patch.object(baseline, "_git_lines", side_effect=git.lines),
        mock.patch.object(baseline, "_git_text", side_effect=boom),
        pytest.raises(subprocess.CalledProcessError),
    ):
        baseline.changed_line_ranges(["gdmutant/a.py"])


def test_no_files_means_no_ranges_and_no_diff(tmp_path: Path) -> None:
    git = _Git([], [])
    assert _ranges(git, [], tmp_path) == {}
    assert git.diff_calls == []


# --- the filter in front of poodle ---------------------------------------------------------------


def _fake_mutants(count: int) -> list[Any]:
    return [SimpleNamespace(lineno=n, end_lineno=n) for n in range(1, count + 1)]


@pytest.mark.usefixtures("poodle_restored")
def test_a_multi_line_mutant_is_kept_when_either_end_is_on_a_changed_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spanning = SimpleNamespace(lineno=10, end_lineno=12)
    monkeypatch.setattr(poodle.mutate, "create_mutants_for_file", lambda w, d, f: [spanning])
    baseline._install_line_filter({"gdmutant/x.py": [[12, 12]], "gdmutant/y.py": [[10, 10]]})
    for name in ("x", "y"):
        made = poodle.mutate.create_mutants_for_file(None, Path("."), Path(f"gdmutant/{name}.py"))
        assert made == [spanning]
    # Keyed by the repo-relative path, so a file in a folder is matched, not just a bare name.
    baseline._install_line_filter({"gdmutant/z.py": [[1, 1]]})
    assert poodle.mutate.create_mutants_for_file(None, Path("."), Path("gdmutant/z.py")) == []


@pytest.fixture
def poodle_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    # `_install_line_filter` replaces a poodle function for good. Setting it here first makes
    # pytest put the original back after the test.
    monkeypatch.setattr(
        poodle.mutate, "create_mutants_for_file", poodle.mutate.create_mutants_for_file
    )


@pytest.mark.usefixtures("poodle_restored")
def test_the_installed_filter_keeps_only_the_changed_lines_of_a_listed_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        poodle.mutate, "create_mutants_for_file", lambda w, d, f: _fake_mutants(200)
    )
    baseline._install_line_filter({"big.py": [[120, 121]], "gone.py": [], "all.py": None})
    made = poodle.mutate.create_mutants_for_file(None, Path("."), Path("big.py"))
    assert [m.lineno for m in made] == [120, 121]
    assert poodle.mutate.create_mutants_for_file(None, Path("."), Path("gone.py")) == []
    assert len(poodle.mutate.create_mutants_for_file(None, Path("."), Path("all.py"))) == 200
    # A file with no entry is left whole, never silently emptied.
    assert len(poodle.mutate.create_mutants_for_file(None, Path("."), Path("other.py"))) == 200


@pytest.mark.usefixtures("poodle_restored")
def test_the_run_pass_installs_the_filter_and_hands_poodle_its_own_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_poodle_main(args: list[str], prog_name: str) -> None:
        seen["args"] = args
        seen["made"] = poodle.mutate.create_mutants_for_file(None, Path("."), Path("big.py"))

    monkeypatch.setattr(
        poodle.mutate, "create_mutants_for_file", lambda w, d, f: _fake_mutants(200)
    )
    monkeypatch.setattr(poodle.cli, "main", fake_poodle_main)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"big.py": [[3, 3]]})))
    baseline._poodle_run_main(["-c", "poodle.toml", "--only", "big.py"])
    assert seen["args"] == ["-c", "poodle.toml", "--only", "big.py"]
    assert [m.lineno for m in seen["made"]] == [3]


# --- GM-39's point: a one-line edit in a file over the cap still runs -----------------------------


def _big_project(root: Path) -> tuple[str, str]:
    """A project of one 120-line file, and the (config path, file key) poodle reports it under.

    The source folder is absolute, so nothing here moves the test process to another directory.
    poodle then names the file by its absolute posix path, and that is the key a range needs."""
    config = root / "poodle.toml"
    config.write_text(f'[poodle]\nsource_folders = ["{root.as_posix()}"]\n', encoding="utf-8")
    body = "".join(f'value_{n} = "text {n}"\n' for n in range(1, 121))
    (root / "big.py").write_text(body, encoding="utf-8")
    return str(config), (root / "big.py").as_posix()


def _count_in_process(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> dict[str, int]:
    """What `count_mutants_per_file` gets from its child process, without starting one."""
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "stdout", out)
    assert baseline._poodle_count_main() == 0
    counts: dict[str, int] = json.loads(out.getvalue())
    return counts


@pytest.mark.usefixtures("poodle_restored")
def test_a_one_line_change_in_a_file_over_the_cap_still_gets_its_mutants_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config, key = _big_project(tmp_path)
    base = {"config": config, "files": ["big.py"]}
    generate = poodle.mutate.create_mutants_for_file  # poodle's own, before any filter
    whole = _count_in_process(monkeypatch, {**base, "ranges": {}})[key]
    assert whole > baseline.DEFAULT_MAX_MUTANTS, "the fixture must be over the cap on its own"
    monkeypatch.setattr(poodle.mutate, "create_mutants_for_file", generate)  # drop first filter

    ranges = {key: [[60, 60]]}
    on_line = _count_in_process(monkeypatch, {**base, "ranges": ranges})[key]
    assert 1 <= on_line < baseline.DEFAULT_MAX_MUTANTS

    main_ranges = {"big.py": ranges[key]}  # what `main` sees: repo-relative names
    launched: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        launched.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(returncode=0, stdout="poodle: clean")

    monkeypatch.undo()  # drop the stdin/stdout fakes above; patch only what main needs
    with (
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=["big.py"]),
        mock.patch.object(baseline, "changed_line_ranges", return_value=main_ranges),
        mock.patch.object(baseline, "count_mutants_per_file", return_value={"big.py": on_line}),
        mock.patch.object(baseline.subprocess, "run", side_effect=fake_run),
    ):
        assert baseline.main([]) == 0
    assert len(launched) == 1
    assert launched[0]["cmd"][-2:] == ["--only", "big.py"]
    assert baseline._POODLE_RUN_FLAG in launched[0]["cmd"]
    assert (
        json.loads(launched[0]["input"]) == main_ranges
    )  # the run keeps the same lines the count did


def test_the_same_file_is_skipped_when_counted_whole(tmp_path: Path) -> None:
    # The control for the test above: with no line information, the file's whole count is over the
    # cap and the hook refuses it (every changed file over the cap fails closed).
    with (
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=["big.py"]),
        mock.patch.object(baseline, "changed_line_ranges", return_value={"big.py": None}),
        mock.patch.object(baseline, "count_mutants_per_file", return_value={"big.py": 120}),
    ):
        assert baseline.main([]) != 0


def test_the_cap_is_applied_to_the_changed_lines_of_every_file_together() -> None:
    # Two files: the big one's whole count (500) is over the cap, its changed lines (6) are not.
    launched: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        launched.append(cmd)
        return SimpleNamespace(returncode=0, stdout="clean")

    ranges = {"big.py": [[9, 9]], "small.py": [[1, 40]]}
    with (
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=["big.py", "small.py"]),
        mock.patch.object(baseline, "changed_line_ranges", return_value=ranges),
        mock.patch.object(
            baseline, "count_mutants_per_file", return_value={"big.py": 6, "small.py": 40}
        ),
        mock.patch.object(baseline.subprocess, "run", side_effect=fake_run),
    ):
        assert baseline.main([]) == 0
    assert "big.py" in launched[0]
    assert "small.py" in launched[0]


# --- the cases around it -------------------------------------------------------------------------


def test_a_change_that_only_deletes_lines_fails_the_zero_mutant_rule_and_says_why(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # No added line, so no mutants. That is the gate's empty-input rule, not an allowed-empty
    # case: files changed, nothing was measured, and a pass would read like a clean run.
    with (
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=["gdmutant/a.py"]),
        mock.patch.object(baseline, "changed_line_ranges", return_value={"gdmutant/a.py": []}),
        mock.patch.object(baseline, "count_mutants_per_file", return_value={"gdmutant/a.py": 0}),
        mock.patch.object(baseline.subprocess, "run") as run,
    ):
        assert baseline.main([]) == 1
    run.assert_not_called()
    assert "gdmutant/a.py: no line was added or changed" in capsys.readouterr().out


def test_a_rename_with_no_edit_fails_the_same_way() -> None:
    # git lists the new name, and the diff has no hunk for it: ranges are [] like a deletion.
    with (
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=["gdmutant/new.py"]),
        mock.patch.object(baseline, "changed_line_ranges", return_value={"gdmutant/new.py": []}),
        mock.patch.object(baseline, "count_mutants_per_file", return_value={"gdmutant/new.py": 0}),
    ):
        assert baseline.main([]) == 1


def test_a_deletion_only_file_does_not_stop_a_file_that_has_mutants() -> None:
    ranges = {"gdmutant/a.py": [], "gdmutant/b.py": [[4, 4]]}
    with (
        mock.patch.object(
            baseline, "changed_gdmutant_files", return_value=["gdmutant/a.py", "gdmutant/b.py"]
        ),
        mock.patch.object(baseline, "changed_line_ranges", return_value=ranges),
        mock.patch.object(
            baseline,
            "count_mutants_per_file",
            return_value={"gdmutant/a.py": 0, "gdmutant/b.py": 2},
        ),
        mock.patch.object(
            baseline.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="")
        ),
    ):
        assert baseline.main([]) == 0


def test_a_deleted_file_is_not_in_the_list_and_alone_it_is_the_no_change_pass(
    tmp_path: Path,
) -> None:
    gone = str(tmp_path / "gone.py")  # named by the diff, absent on disk
    with mock.patch.object(baseline, "_git_lines", return_value=[gone]):
        assert baseline.changed_gdmutant_files() == []
    with mock.patch.object(baseline, "changed_gdmutant_files", return_value=[]):
        assert baseline.main([]) == 0


def test_a_new_file_asks_the_count_and_the_run_for_all_of_its_lines(tmp_path: Path) -> None:
    new = tmp_path / "new.py"
    new.write_text("a = 1\nb = 2\n", encoding="utf-8")
    seen: dict[str, Any] = {}

    def fake_count(files: list[str], **kwargs: Any) -> dict[str, int]:
        seen["ranges"] = kwargs["line_ranges"]
        return {str(new): 4}

    with (
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=[str(new)]),
        mock.patch.object(baseline, "_git_lines", return_value=[str(new)]),
        mock.patch.object(baseline, "count_mutants_per_file", side_effect=fake_count),
        mock.patch.object(
            baseline.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="")
        ),
    ):
        assert baseline.main([]) == 0
    assert seen["ranges"] == {str(new): [[1, 2]]}


def test_a_failing_line_lookup_fails_the_gate_instead_of_widening_or_skipping() -> None:
    boom = subprocess.CalledProcessError(128, ["git", "diff"])
    with (
        mock.patch.object(baseline, "changed_gdmutant_files", return_value=["gdmutant/a.py"]),
        mock.patch.object(baseline, "changed_line_ranges", side_effect=boom),
        pytest.raises(subprocess.CalledProcessError),
    ):
        baseline.main([])


# --- the two poodle-side entry points, and how the count asks for them ------------


def test_the_count_sends_poodle_the_ranges_and_an_empty_map_when_there_are_none() -> None:
    sent: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        sent.append({"cmd": cmd, "input": json.loads(kwargs["input"])})
        return SimpleNamespace(returncode=0, stdout='{"a.py": 2}')

    with mock.patch.object(baseline.subprocess, "run", side_effect=fake_run):
        assert baseline.count_mutants_per_file(["a.py"], line_ranges={"a.py": [[3, 4]]}) == {
            "a.py": 2
        }
        baseline.count_mutants_per_file(["a.py"])
    assert sent[0]["input"]["ranges"] == {"a.py": [[3, 4]]}
    assert sent[1]["input"]["ranges"] == {}
    assert baseline._POODLE_COUNT_FLAG in sent[0]["cmd"]


@pytest.mark.usefixtures("poodle_restored")
def test_the_script_run_as_main_dispatches_each_poodle_side_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import runpy

    calls: list[str] = []
    monkeypatch.setattr(poodle.cli, "main", lambda args, prog_name: calls.append(" ".join(args)))
    monkeypatch.setattr(sys, "argv", ["x", baseline._POODLE_RUN_FLAG, "-c", "p.toml"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    with pytest.raises(SystemExit) as run_exit:
        runpy.run_path(str(_SCRIPT), run_name="__main__")
    assert run_exit.value.code == 0
    assert calls == ["-c p.toml"]

    config, key = _big_project(tmp_path)
    payload = {"config": config, "files": ["big.py"], "ranges": {key: [[5, 5]]}}
    monkeypatch.setattr(sys, "argv", ["x", baseline._POODLE_COUNT_FLAG])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    with pytest.raises(SystemExit) as count_exit:
        runpy.run_path(str(_SCRIPT), run_name="__main__")
    assert count_exit.value.code == 0
    assert 1 <= json.loads(capsys.readouterr().out)[key] < baseline.DEFAULT_MAX_MUTANTS
    assert calls == ["-c p.toml"]  # the count flag never reached poodle's own command line


def test_the_script_run_with_no_arguments_runs_the_hook_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import runpy

    class _Reached(Exception):
        pass

    # `main` is the first thing to ask git anything, so this is how to tell it was reached. A bare
    # `python check_mutation_baseline.py` is how pre-commit starts the hook.
    monkeypatch.setattr(sys, "argv", ["check_mutation_baseline.py"])
    with (
        mock.patch.object(subprocess, "run", side_effect=_Reached),
        pytest.raises(_Reached),
    ):
        runpy.run_path(str(_SCRIPT), run_name="__main__")


# --- real git: the user's own diff settings must not change what the hook reads ------------------


def _real_git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


#: Every setting here changes the diff the hook reads, and the last case sets all of them at once
#: (one case, not one per key: each case costs eight git launches on the launch ratchet). Settings
#: that need a working directory inside the repository (`diff.relative`) or a `.gitattributes`
#: file (`diff.<driver>.textconv`) cannot be shown through this clone; their flags are pinned by
#: `test_the_diff_call_pins_every_setting_that_changes_what_the_parser_reads`.
_EVERYTHING = {
    "diff.mnemonicPrefix": "true",
    "diff.noprefix": "true",
    "diff.interHunkContext": "5",
    "diff.external": "no-such-diff-program",
    "diff.renames": "copies",
    "diff.context": "9",
    "diff.suppressBlankEmpty": "true",
    "diff.algorithm": "patience",
    "color.ui": "always",
    "color.diff": "always",
}


@pytest.mark.parametrize(
    "diff_config",
    [{}, {"diff.mnemonicPrefix": "true"}, {"diff.noprefix": "true"}, _EVERYTHING],
    ids=["no-config", "mnemonicPrefix", "noprefix", "everything"],
)
def test_real_git_reports_the_edited_lines_whatever_the_users_diff_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, diff_config: dict[str, str]
) -> None:
    """`diff.mnemonicPrefix` and `diff.noprefix` rewrite the `+++ b/` header the parser reads.

    Without explicit prefixes every file then reads as having no changed line, and the hook fails
    with a message that names the wrong cause. This is the real git, in a throwaway clone of a
    throwaway origin, with the user's own git settings kept out of the setup."""
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(name, os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.com")
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    (origin / "gdmutant").mkdir(parents=True)
    (origin / "gdmutant" / "m.py").write_text("".join(f"x{n} = {n}\n" for n in range(10)), "utf-8")
    _real_git("init", "-q", "-b", "main", cwd=origin)
    _real_git("add", ".", cwd=origin)
    _real_git("commit", "-q", "-m", "base", cwd=origin)
    _real_git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    edited = clone / "gdmutant" / "m.py"
    lines = edited.read_text("utf-8").splitlines(keepends=True)
    # A lone CR inside an added line: text-mode reading would turn it into a newline, and the
    # fragment after it, `diff --git ...`, would read as a new file header and drop later hunks.
    lines[2] = "x2 = '\rdiff --git '\n"
    lines[4] = "x4 = 'edited'\n"
    lines[8] = "x8 = 'edited'\n"  # four lines on: `diff.interHunkContext` would fuse the two
    edited.write_text("".join(lines), "utf-8")

    # Read from the clone through git's own environment, so this process never changes directory.
    monkeypatch.setenv("GIT_DIR", str(clone / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(clone))
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(diff_config)))
    for n, (key, value) in enumerate(diff_config.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", value)
    if diff_config is _EVERYTHING:
        # The two environment variables that change the diff text, which beat `-U0` or name
        # another program. The hook leaves them out of the environment it gives git.
        monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=3")
        monkeypatch.setenv("GIT_EXTERNAL_DIFF", "no-such-diff-program")

    got = baseline.changed_line_ranges(["gdmutant/m.py"])
    assert got == {"gdmutant/m.py": [[3, 3], [5, 5], [9, 9]]}


def test_real_git_finds_a_changed_script_from_each_source_and_no_ignored_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The other tests answer in git's place, so a wrong flag or ref in a git call passes them."""
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(name, os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.com")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (tmp_path / ".gitignore").write_text("scripts/ignored.py\n", "utf-8")
    (scripts / "edited.py").write_text("x = 1\n", "utf-8")
    (scripts / "same.py").write_text("x = 1\n", "utf-8")
    _real_git("init", "-q", "-b", "main", cwd=tmp_path)
    _real_git("add", ".", cwd=tmp_path)
    _real_git("commit", "-q", "-m", "base", cwd=tmp_path)
    (scripts / "committed.py").write_text("x = 1\n", "utf-8")
    _real_git("add", ".", cwd=tmp_path)
    _real_git("commit", "-q", "-m", "work", cwd=tmp_path)
    (scripts / "edited.py").write_text("x = 2\n", "utf-8")
    (scripts / "untracked.py").write_text("x = 1\n", "utf-8")
    (scripts / "ignored.py").write_text("x = 1\n", "utf-8")
    # Read through git's own environment, so this process never changes directory.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setattr(baseline, "Path", lambda name: tmp_path / name)

    assert baseline.changed_gdmutant_files("HEAD~1") == [
        "scripts/committed.py",
        "scripts/edited.py",
        "scripts/untracked.py",
    ]
    # Git does not list an ignored file, so the check can't tell its changed lines: whole file.
    assert baseline.changed_line_ranges(["scripts/ignored.py"]) == {"scripts/ignored.py": None}


def test_the_diff_call_pins_every_setting_that_changes_what_the_parser_reads(
    tmp_path: Path,
) -> None:
    # The settings the real-git case cannot reach (a folder inside the repository, attributes) are
    # held by their flags, so a flag cannot be dropped unseen.
    git = _Git([], ["gdmutant/a.py"], _diff("gdmutant/a.py", "@@ -7 +7 @@"))
    _ranges(git, ["gdmutant/a.py"], tmp_path)
    call = git.diff_calls[0]
    for flag in (
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-relative",
        "--text",
        "--inter-hunk-context=0",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "-U0",
        "-M",
    ):
        assert flag in call


def test_the_hook_gives_git_an_environment_without_the_variables_that_change_the_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=3")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "some-program")
    monkeypatch.setenv("GIT_DIR", "kept")
    env = baseline._git_env()
    assert "GIT_DIFF_OPTS" not in env
    assert "GIT_EXTERNAL_DIFF" not in env
    assert env["GIT_DIR"] == "kept"


def test_both_git_helpers_run_git_with_that_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=3")
    seen: list[dict[str, str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        seen.append(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="x" if "encoding" in kwargs else b"x")

    with mock.patch.object(baseline.subprocess, "run", side_effect=fake_run):
        baseline._git_lines(["status"])
        baseline._git_text(["diff"])
    assert len(seen) == 2
    assert all("GIT_DIFF_OPTS" not in env for env in seen)


def test_git_text_keeps_a_lone_carriage_return_and_survives_bytes_that_are_not_utf8() -> None:
    # A file holding a stray byte (latin-1 text) must not crash the hook, and a lone CR must reach
    # the parser untouched, so the call asks for bytes and decodes them itself.
    raw = b"+a\rb\n+caf\xc3\xa9\n+\xe9\n"
    with mock.patch.object(
        baseline.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=raw)
    ) as run:
        got = baseline._git_text(["diff"])
    assert got == "+a\rb\n+caf\u00e9\n+\ufffd\n"
    assert "encoding" not in run.call_args.kwargs
    assert "text" not in run.call_args.kwargs
