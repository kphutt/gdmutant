"""Tests for the survivor job-summary reporter: `report.job_summary_markdown` (the Markdown) and
the CLI's `--report step-summary` wiring that writes it to `$GITHUB_STEP_SUMMARY` (the GitHub
Actions job summary) when set, and to stdout otherwise."""

import json
import re
from pathlib import Path

import pytest
from conftest import MarkerRunner

import gdmutant.cli as cli
from gdmutant.cli import _emit_step_summary, main, run_mutation, run_mutation_paths
from gdmutant.engine.loop import MutantOutcome, MutationRun, Verdict
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.report import job_summary_markdown, unreached_survivors_pointer
from gdmutant.engine.spans import Span

_BOOLEAN_DOC = "https://github.com/kphutt/gdmutant/blob/main/docs/survivors/README.md#boolean"


def _boolean_survivor(path: str = "f.gd") -> MutantOutcome:
    """A boolean `and`->`or` survivor at `path`:2 (the operator whose narrative the tests check)."""
    mutant = Mutant(path, Span(2, 15, 2, 18), "boolean", "and", "or")
    return MutantOutcome(mutant, Verdict.SURVIVED)


def _gd(tmp_path: Path) -> Path:
    """A tiny two-survivor GDScript file (`>`->`>=` kept by a `>=` marker; `and`/`<` survive)."""
    path = tmp_path / "f.gd"
    path.write_text("func f(a, b) -> bool:\n\treturn a > b and a < b\n", encoding="utf-8")
    return path


# --- job_summary_markdown: the Markdown itself --------------------------------


def test_job_summary_markdown_renders_score_tally_and_the_survivor_explanation() -> None:
    # The differentiator: the summary carries each survivor's gap/risk/start EXPLANATION (reused
    # from survivor_report_fields — the same copy the console block and the JSON report carry), not
    # just a location. Plus the score, the per-verdict tally, and the stable per-operator docs link.
    run = MutationRun(
        (
            MutantOutcome(
                Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="), Verdict.KILLED
            ),
            _boolean_survivor(),
        )
    )
    md = job_summary_markdown(run)
    assert md.startswith("## gdmutant: mutation report")
    assert "**Mutation score: 50.0%**" in md
    assert "1 killed · 0 timeout · **1 survived** · 0 ignored · 0 invalid · 0 error" in md
    assert "### Surviving mutants (1)" in md
    assert "#### `f.gd:2` · boolean" in md
    assert "**The gap.** Your tests pass whether this needs both sides" in md
    assert "**Why it matters, and where to start.**" in md
    assert "Add a test where exactly one side is true and the other false" in md
    assert f"[Explain the `boolean` operator]({_BOOLEAN_DOC})" in md
    assert md.endswith("\n")  # trailing newline so it appends cleanly to the summary file


def test_job_summary_markdown_includes_the_source_line_and_change_note_when_readable(
    tmp_path: Path,
) -> None:
    # A readable source file yields a fenced code block (tabs expanded to 4) plus a plain note of
    # the change — the Markdown peer of the console caret.
    path = tmp_path / "m.gd"
    path.write_text("func f(a, b):\n\treturn a and b\n", encoding="utf-8")
    m = Mutant(str(path), Span(2, 11, 2, 14), "boolean", "and", "or")
    md = job_summary_markdown(MutationRun((MutantOutcome(m, Verdict.SURVIVED),)))
    assert "```gdscript" in md
    assert "    return a and b" in md  # the tab was expanded to four spaces
    assert "Changed `and` to `or`: every test still passed." in md


def test_job_summary_markdown_shows_a_line_one_survivor_source(tmp_path: Path) -> None:
    # A survivor on line 1 still renders its source (pins the lower bound of the readable-line
    # guard: a `1 <= line_no` -> `1 < line_no` mutant would drop the code block for line 1).
    path = tmp_path / "m.gd"
    path.write_text("var ready := true\n", encoding="utf-8")
    m = Mutant(str(path), Span(1, 13, 1, 17), "constant", "true", "false")
    md = job_summary_markdown(MutationRun((MutantOutcome(m, Verdict.SURVIVED),)))
    assert "```gdscript" in md
    assert "var ready := true" in md


def test_job_summary_markdown_drops_the_code_block_when_source_is_unreadable() -> None:
    # With no readable source (path not on disk) the code block and change note drop out gracefully,
    # and the explanation still stands.
    md = job_summary_markdown(MutationRun((_boolean_survivor(path="no_such_dir/f.gd"),)))
    assert "```gdscript" not in md
    assert "every test still passed" not in md  # the change note rides with the (absent) code block
    assert "**The gap.**" in md  # the narrative is always present


def test_job_summary_markdown_renders_a_deletion_change_note(tmp_path: Path) -> None:
    # A statement-deletion survivor is phrased as a whole-line removal, not a dangling `x -> `.
    path = tmp_path / "m.gd"
    path.write_text("func f():\n\tprint(x)\n", encoding="utf-8")
    m = Mutant(str(path), Span(2, 2, 2, 10), "statement-deletion", "print(x)", "")
    md = job_summary_markdown(MutationRun((MutantOutcome(m, Verdict.SURVIVED),)))
    assert "This whole line was removed: every test still passed." in md


def test_job_summary_markdown_renders_a_removal_change_note_for_an_empty_replacement(
    tmp_path: Path,
) -> None:
    # A dropped-token survivor (a `not` removed, empty replacement) reads as a removal, not
    # a dangling `not -> `.
    path = tmp_path / "m.gd"
    path.write_text("func f(a):\n\treturn not a\n", encoding="utf-8")
    m = Mutant(str(path), Span(2, 9, 2, 12), "logical-not", "not", "")
    md = job_summary_markdown(MutationRun((MutantOutcome(m, Verdict.SURVIVED),)))
    assert "Removed `not`: every test still passed." in md


def test_job_summary_markdown_says_all_caught_when_there_are_no_survivors() -> None:
    run = MutationRun(
        (MutantOutcome(Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="), Verdict.KILLED),)
    )
    md = job_summary_markdown(run)
    assert "**Mutation score: 100.0%**" in md
    assert "No surviving mutants" in md
    assert "### Surviving mutants" not in md  # no survivor section when there are none


def test_job_summary_markdown_score_is_na_when_no_killable_mutants() -> None:
    run = MutationRun(
        (MutantOutcome(Mutant("f.gd", Span(1, 1, 1, 2), "x", "a", "b"), Verdict.INVALID),)
    )
    assert "**Mutation score: n/a**" in job_summary_markdown(run)


# --- _emit_step_summary: where the Markdown goes ------------------------------


def test_emit_step_summary_writes_markdown_to_the_github_step_summary_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With $GITHUB_STEP_SUMMARY set, the reporter writes the survivor Markdown to that file.
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _emit_step_summary(MutationRun((_boolean_survivor(),)))
    written = summary.read_text(encoding="utf-8")
    assert "## gdmutant: mutation report" in written
    assert "**The gap.**" in written  # the explanation, not just a list


def test_emit_step_summary_appends_rather_than_truncating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GitHub accumulates the job summary across steps, so the reporter must APPEND — an earlier
    # step's content must survive.
    summary = tmp_path / "summary.md"
    summary.write_text("PRIOR STEP\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _emit_step_summary(MutationRun((_boolean_survivor(),)))
    written = summary.read_text(encoding="utf-8")
    assert written.startswith("PRIOR STEP\n")  # the earlier step's content is preserved
    assert "## gdmutant: mutation report" in written


def test_emit_step_summary_prints_to_stdout_when_the_env_var_is_unset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # No $GITHUB_STEP_SUMMARY (running locally) -> the Markdown goes to stdout instead.
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _emit_step_summary(MutationRun((_boolean_survivor(),)))
    assert "## gdmutant: mutation report" in capsys.readouterr().out


def test_emit_step_summary_warns_and_continues_on_a_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The reporter is advisory: an unwritable summary path (its parent dir doesn't exist) warns on
    # stderr rather than crashing the run.
    bad = tmp_path / "no_such_dir" / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(bad))
    _emit_step_summary(MutationRun((_boolean_survivor(),)))
    assert "could not write the job summary" in capsys.readouterr().err


# --- CLI wiring: run_mutation / run_mutation_paths / main ---------------------


def test_run_mutation_step_summary_writes_survivors_to_the_summary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _gd(tmp_path)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rc = run_mutation(str(path), str(tmp_path), MarkerRunner(str(path), ">="), step_summary=True)
    assert rc == 0
    written = summary.read_text(encoding="utf-8")
    assert "## gdmutant: mutation report" in written
    assert "Surviving mutants" in written


def test_run_mutation_writes_nothing_to_the_summary_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # step_summary defaults False: with the env var set but the flag off, the summary is untouched.
    path = _gd(tmp_path)
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    run_mutation(str(path), str(tmp_path), MarkerRunner(str(path), ">="))
    assert summary.read_text(encoding="utf-8") == ""  # untouched


def test_run_mutation_paths_step_summary_writes_aggregate_survivors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The multi-file path emits ONE aggregate summary listing survivors across every file.
    a = tmp_path / "a.gd"
    a.write_text("func f(x, y) -> bool:\n\treturn x > y\n", encoding="utf-8")
    b = tmp_path / "b.gd"
    b.write_text("func g(x, y) -> bool:\n\treturn x < y\n", encoding="utf-8")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    # This test checks which survivors the summary lists, not how a change is worded, so the
    # wording is a stand-in and the HTML report's phrasing code stays out of this test.
    monkeypatch.setattr("gdmutant.engine.report.change_note", lambda *args: "a change")
    # A marker never present in the source -> every mutant across both files survives.
    rc = run_mutation_paths(
        [str(a), str(b)], str(tmp_path), MarkerRunner(str(a), "ZZZ"), step_summary=True
    )
    assert rc == 0
    written = summary.read_text(encoding="utf-8")
    assert "Surviving mutants" in written
    assert "a.gd" in written and "b.gd" in written  # both files' survivors in one summary


def test_main_report_step_summary_writes_the_job_summary_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `--report step-summary` threads step_summary=True all the way through main().
    path = _gd(tmp_path)
    monkeypatch.setattr(cli, "GdUnit4Runner", lambda **kwargs: MarkerRunner(str(path), ">="))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rc = main(
        [
            "run",
            str(path),
            "--project",
            str(tmp_path),
            "--runner",
            "gdunit4",
            "--report",
            "step-summary",
        ]
    )
    assert rc == 0
    written = summary.read_text(encoding="utf-8")
    assert "## gdmutant: mutation report" in written
    assert "Surviving mutants" in written


def test_dry_run_notes_that_report_is_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # --dry-run runs no tests, so there's nothing to summarize; --report is flagged as ignored.
    path = _gd(tmp_path)
    rc = main(["run", str(path), "--report", "step-summary", "--dry-run"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "--report" in err and "ignored" in err


# --- the No coverage list: a change or location that holds a backtick -----------------------------


def _no_coverage_md(path: str, original: str, replacement: str) -> str:
    mutant = Mutant(path, Span(1, 1, 1, 12), "string_literal", original, replacement)
    return job_summary_markdown(MutationRun((MutantOutcome(mutant, Verdict.NO_COVERAGE),)))


def test_no_coverage_change_holding_a_backtick_renders_as_one_code_span() -> None:
    md = _no_coverage_md("a.gd", 'print("`")', "pass")
    assert '- `a.gd:1:1` · string_literal · ``print("`") -> pass``\n' in md


def test_no_coverage_location_holding_a_backtick_renders_as_one_code_span() -> None:
    md = _no_coverage_md("sub/a`b.gd", "var x = 1", "pass")
    assert "- ``sub/a`b.gd:1:1`` · string_literal · `var x = 1 -> pass`\n" in md


@pytest.mark.parametrize(
    ("original", "replacement", "span"),
    [
        ("`x` + 1", "pass", "`` `x` + 1 -> pass ``"),  # a leading backtick is padded
        ("a | b", "``c``", "``` a | b -> ``c`` ```"),  # a pipe is inert; the fence beats a run of 2
        ("a", "`", "`` a -> ` ``"),  # a trailing backtick is padded
    ],
)
def test_no_coverage_change_is_fenced_past_any_run_of_backticks(
    original: str, replacement: str, span: str
) -> None:
    md = _no_coverage_md("a.gd", original, replacement)
    assert f" \u00b7 string_literal \u00b7 {span}\n" in md


def test_no_coverage_change_holding_a_newline_stays_on_one_line() -> None:
    md = _no_coverage_md("a.gd", "a\n  b", "pass")
    assert " · string_literal · `a b -> pass`\n" in md


def test_survivor_heading_holding_a_backtick_renders_as_one_code_span() -> None:
    m = Mutant("sub/a`b.gd", Span(2, 1, 2, 4), "boolean", "and", "or")
    md = job_summary_markdown(MutationRun((MutantOutcome(m, Verdict.SURVIVED),)))
    assert "#### ``sub/a`b.gd:2`` \u00b7 boolean\n" in md


def test_survivor_change_note_holding_a_backtick_renders_as_one_code_span(tmp_path: Path) -> None:
    path = tmp_path / "m.gd"
    path.write_text('func f():\n\tvar s = "`"\n', encoding="utf-8")
    m = Mutant(str(path), Span(2, 10, 2, 13), "string_literal", '"`"', '""')
    md = job_summary_markdown(MutationRun((MutantOutcome(m, Verdict.SURVIVED),)))
    assert 'Changed ``"`"`` to `""`: every test still passed.' in md


# --- the survivor cap: `--since` runs show at most 7 survivors per changed file ------------------
#
# A large diff would otherwise flood the job summary. The cap trims only what the summary shows: the
# score, the tally, the console summary and the JSON and HTML reports keep every survivor.

# The count line in both forms: "+1 more survivor not shown" and "+3 more survivors not shown".
_NOTE = re.compile(r"\+\d+ more survivors? not shown")


def _survivors(count: int) -> MutationRun:
    return MutationRun(tuple(_boolean_survivor() for _ in range(count)))


def _many_survivors_gd(path: Path, funcs: int = 6) -> Path:
    """A file with a lot of survivors under a marker that never matches (every mutant survives)."""
    body = "".join(f"func f{n}(a, b) -> bool:\n\treturn a > b and a < b\n\n" for n in range(funcs))
    path.write_text(body, encoding="utf-8")
    return path


def _all_lines(path: Path) -> set[int]:
    return set(range(1, len(path.read_text(encoding="utf-8").splitlines()) + 1))


def _survivor_headings(markdown: str) -> int:
    return markdown.count("#### `")


def _survivors_in(path: str, count: int) -> list[MutantOutcome]:
    return [_boolean_survivor(path) for _ in range(count)]


def test_cap_applies_to_each_file_so_a_noisy_file_cannot_hide_another() -> None:
    run = MutationRun(tuple(_survivors_in("a.gd", 18) + _survivors_in("b.gd", 3)))
    md = job_summary_markdown(run, max_per_file=7)
    assert md.count("`a.gd") == 7
    assert md.count("`b.gd") == 3  # all of b.gd's survivors show
    assert "+11 more survivors not shown\n" in md


def test_cap_keeps_run_order_when_files_interleave() -> None:
    run = MutationRun(
        tuple(_survivors_in("a.gd", 2) + _survivors_in("b.gd", 1) + _survivors_in("a.gd", 2))
    )
    md = job_summary_markdown(run, max_per_file=2)
    assert md.count("`a.gd") == 2
    assert md.count("`b.gd") == 1
    assert "+2 more survivors not shown\n" in md


def test_cap_shows_only_the_cap_and_ends_with_the_count_left_out() -> None:
    md = job_summary_markdown(_survivors(10), max_per_file=3)
    assert _survivor_headings(md) == 3
    assert "### Surviving mutants (10)" in md  # the heading still says how many there are
    assert "+7 more survivors not shown\n" in md


def test_the_hidden_count_is_singular_for_one_survivor_and_plural_for_more() -> None:
    one = job_summary_markdown(_survivors_in_one_file(8), max_per_file=7)
    assert "+1 more survivor not shown\n" in one
    two = job_summary_markdown(_survivors_in_one_file(9), max_per_file=7)
    assert "+2 more survivors not shown\n" in two


def _survivors_in_one_file(count: int) -> MutationRun:
    return MutationRun(tuple(_survivors_in("a.gd", count)))


def test_the_count_of_hidden_survivors_comes_before_the_unreached_pointer() -> None:
    run = _survivors(10)
    pointer = unreached_survivors_pointer(run)
    assert pointer is not None  # coverage analysis is off in this run
    md = job_summary_markdown(run, max_per_file=3)
    assert md.endswith(f"+7 more survivors not shown\n\n{pointer}\n\n")
    # With nothing hidden the pointer still closes the list, with no count line.
    whole = job_summary_markdown(run, max_per_file=10)
    assert whole.endswith(f"{pointer}\n\n")
    assert f"\n\n\n{pointer}" not in whole  # one blank line before it, not two
    assert not _NOTE.search(whole)


def test_cap_adds_no_note_when_the_survivors_fit_or_exactly_fill_it() -> None:
    assert not _NOTE.search(job_summary_markdown(_survivors(2), max_per_file=3))
    exact = job_summary_markdown(_survivors(3), max_per_file=3)
    assert not _NOTE.search(exact)
    assert _survivor_headings(exact) == 3


def test_cap_is_off_without_a_cap_given() -> None:
    md = job_summary_markdown(_survivors(10))
    assert _survivor_headings(md) == 10
    assert not _NOTE.search(md)


def test_cap_leaves_the_score_and_tally_unchanged() -> None:
    run = _survivors(10)
    capped = job_summary_markdown(run, max_per_file=1)
    uncapped = job_summary_markdown(run)
    head = "**Mutation score:"
    assert (
        capped[capped.index(head) : capped.index("### Surviving")]
        == (uncapped[uncapped.index(head) : uncapped.index("### Surviving")])
    )


def test_cap_applies_to_a_one_file_since_run_and_leaves_the_json_report_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _many_survivors_gd(tmp_path / "f.gd")
    summary, report = tmp_path / "summary.md", tmp_path / "report.json"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rc = run_mutation(
        str(path),
        str(tmp_path),
        MarkerRunner(str(path), "ZZZ"),
        changed={str(path): _all_lines(path)},
        step_summary=True,
        json_path=str(report),
    )
    assert rc == 0
    mutants = json.loads(report.read_text(encoding="utf-8"))["files"][Path(path).as_posix()][
        "mutants"
    ]
    total = sum(1 for m in mutants if m["status"] == "Survived")
    assert total > 7  # the file really does hold more than one file's cap
    written = summary.read_text(encoding="utf-8")
    assert _survivor_headings(written) == 7
    assert f"+{total - 7} more survivors not shown\n" in written


def test_cap_is_per_file_on_a_several_file_since_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _many_survivors_gd(tmp_path / "a.gd")
    b = _many_survivors_gd(tmp_path / "b.gd")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rc = run_mutation_paths(
        [str(a), str(b)],
        str(tmp_path),
        MarkerRunner(str(a), "ZZZ"),
        changed={str(a): _all_lines(a), str(b): _all_lines(b)},
        step_summary=True,
    )
    assert rc == 0
    written = summary.read_text(encoding="utf-8")
    assert _survivor_headings(written) == 14
    assert written.count("a.gd") == 7 and written.count("b.gd") == 7


def test_cap_shows_a_small_file_beside_a_noisy_one_on_a_since_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _many_survivors_gd(tmp_path / "a.gd", funcs=6)
    b = _many_survivors_gd(tmp_path / "b.gd", funcs=1)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rc = run_mutation_paths(
        [str(a), str(b)],
        str(tmp_path),
        MarkerRunner(str(a), "ZZZ"),
        changed={str(a): _all_lines(a), str(b): _all_lines(b)},
        step_summary=True,
    )
    assert rc == 0
    written = summary.read_text(encoding="utf-8")
    assert "b.gd" in written  # a.gd's survivors did not use up b.gd's share
    assert written.count("a.gd") == 7


def test_cap_does_not_apply_without_since(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _many_survivors_gd(tmp_path / "f.gd")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rc = run_mutation(str(path), str(tmp_path), MarkerRunner(str(path), "ZZZ"), step_summary=True)
    assert rc == 0
    written = summary.read_text(encoding="utf-8")
    assert _survivor_headings(written) > 7
    assert not _NOTE.search(written)


def test_cap_leaves_the_console_summary_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))  # keep it off stdout
    path = _many_survivors_gd(tmp_path / "f.gd")
    rc = run_mutation(
        str(path),
        str(tmp_path),
        MarkerRunner(str(path), "ZZZ"),
        changed={str(path): _all_lines(path)},
        step_summary=True,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert not _NOTE.search(out)
    listed = out.count("  gap")
    heading = re.search(r"Survivors \((\d+)\)", out)
    assert heading is not None
    total = int(heading.group(1))
    assert total > 7
    assert listed == total


def test_cap_is_named_in_the_report_option_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["run", "--help"])
    text = " ".join(capsys.readouterr().out.split())  # the help wraps its lines
    assert (
        "With --since it lists at most 7 survivors per changed file, then counts the rest." in text
    )
