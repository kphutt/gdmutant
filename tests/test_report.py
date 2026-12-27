"""Tests for the reporter (console summary + mutation-testing-elements JSON)."""

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from gdmutant.engine.explain import ASSERT_SECTION, ENUM_SECTION, doc_url, render_survivor
from gdmutant.engine.loop import MutantOutcome, MutationRun, Verdict
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.report import (
    _code_span,
    all_survived_warning,
    console_summary,
    html_report,
    job_summary_markdown,
    stryker_report,
    unreached_survivors_pointer,
)
from gdmutant.engine.spans import Span

_SRC = "func f(a, b):\n\treturn a > b and a < b\n\treturn a + b\n"


def _run() -> MutationRun:
    return MutationRun(
        (
            MutantOutcome(
                Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="), Verdict.KILLED
            ),
            MutantOutcome(
                Mutant("f.gd", Span(2, 15, 2, 18), "boolean", "and", "or"), Verdict.SURVIVED
            ),
            MutantOutcome(
                Mutant("f.gd", Span(2, 21, 2, 22), "comparison", "<", "<="), Verdict.INVALID
            ),
            MutantOutcome(
                Mutant("f.gd", Span(3, 10, 3, 11), "arithmetic", "+", "-"), Verdict.ERROR
            ),
        )
    )


def test_stryker_report_top_level_and_file_shape() -> None:
    report = stryker_report(_run(), "f.gd", _SRC, "gdscript")
    assert report["schemaVersion"] == "2"
    assert report["thresholds"] == {"high": 80, "low": 60}
    file = report["files"]["f.gd"]
    assert file["language"] == "gdscript"
    assert file["source"] == _SRC
    assert len(file["mutants"]) == 4


def test_stryker_report_status_mapping() -> None:
    mutants = stryker_report(_run(), "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"]
    assert [m["status"] for m in mutants] == ["Killed", "Survived", "CompileError", "RuntimeError"]


def test_timeout_maps_to_timeout_status_and_counts_as_detected() -> None:
    # A timeout is a detection: it renders as "Timeout" and is counted toward the score like
    # a kill (the schema's convention), not excluded like invalid/error.
    run = MutationRun(
        (
            MutantOutcome(
                Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="), Verdict.KILLED
            ),
            MutantOutcome(Mutant("f.gd", Span(2, 15, 2, 16), "numeric", "1", "0"), Verdict.TIMEOUT),
            MutantOutcome(
                Mutant("f.gd", Span(2, 21, 2, 22), "boolean", "and", "or"), Verdict.SURVIVED
            ),
        )
    )
    statuses = [
        m["status"]
        for m in stryker_report(run, "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"]
    ]
    assert statuses == ["Killed", "Timeout", "Survived"]
    # detected = killed(1) + timeout(1) = 2; score = 2 / (2 + 1 survived)
    assert run.mutation_score == 2 / 3
    assert "timeout:  1  (counted as killed)" in console_summary(run)


def test_an_errored_mutant_carries_why_as_its_status_reason() -> None:
    run = MutationRun(
        (
            MutantOutcome(
                Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="),
                Verdict.ERROR,
                error="GdUnit4 wrote no report",
            ),
            MutantOutcome(Mutant("f.gd", Span(2, 13, 2, 14), "numeric", "0", "1"), Verdict.ERROR),
        )
    )
    mutants = stryker_report(run, "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"]
    assert mutants[0]["status"] == "RuntimeError"
    assert mutants[0]["statusReason"] == "GdUnit4 wrote no report"
    assert "statusReason" not in mutants[1]


def test_a_timeout_says_when_it_was_stopped_for_its_memory() -> None:
    mutant = Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">=")
    run = MutationRun(
        (
            MutantOutcome(mutant, Verdict.TIMEOUT, error="Stopped at 3.0 GiB of memory."),
            MutantOutcome(mutant, Verdict.TIMEOUT),
        )
    )
    mutants = stryker_report(run, "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"]
    assert [m["status"] for m in mutants] == ["Timeout", "Timeout"]
    assert mutants[0]["statusReason"] == "Stopped at 3.0 GiB of memory."
    assert "statusReason" not in mutants[1]


def test_ignored_maps_to_ignored_status_with_reason_and_excluded_from_score() -> None:
    # An ignored mutant renders as "Ignored" and carries its reason as statusReason (omitted
    # when the reason is empty); it's excluded from the score like invalid/error.
    run = MutationRun(
        (
            MutantOutcome(
                Mutant(
                    "f.gd", Span(2, 9, 2, 10), "comparison", ">", ">=", ignore_reason="equivalent"
                ),
                Verdict.IGNORED,
            ),
            MutantOutcome(
                Mutant("f.gd", Span(2, 13, 2, 14), "numeric", "0", "1", ignore_reason=""),
                Verdict.IGNORED,
            ),
            MutantOutcome(
                Mutant("f.gd", Span(2, 21, 2, 22), "boolean", "and", "or"), Verdict.SURVIVED
            ),
        )
    )
    mutants = stryker_report(run, "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"]
    assert mutants[0]["status"] == "Ignored" and mutants[0]["statusReason"] == "equivalent"
    assert mutants[1]["status"] == "Ignored" and "statusReason" not in mutants[1]  # empty → no key
    assert run.mutation_score == 0.0  # 0 detected / (0 + 1 survived); the 2 ignored are excluded
    assert "ignored:  2  (suppressed, excluded from score)" in console_summary(run)


def test_report_json_survivor_carries_the_gap_risk_start_narrative() -> None:
    # A survivor's report JSON now carries the same explanation the console block shows: the gap in
    # `description`, the risk + starting point in `statusReason` — so the HTML viewer explains *why
    # it matters* and *where to start*, not just the diff (was empty for survivors before).
    survivor = stryker_report(_run(), "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"][1]
    assert survivor["status"] == "Survived"
    # description = the gap sentence (what the tests miss), for this boolean `and`->`or` survivor
    assert survivor["description"] == (
        "Your tests pass whether this needs both sides (`and`) or just one (`or`). No test covers "
        "the case that tells them apart: the operands disagreeing (one true, one false)."
    )
    # statusReason = risk (why it matters) + start (where to begin), blank-line separated
    assert survivor["statusReason"] == (
        "Your tests can't tell 'needs both' from 'needs either.' A change that loosens or tightens "
        "this guard would pass every test."
        "\n\n"
        "Add a test where exactly one of `a > b` and `a < b` is true, and assert the outcome."
    )


def test_report_json_only_survivors_get_the_narrative() -> None:
    # The narrative fields are survivor-only: killed/invalid/error mutants carry no `description`
    # and no survivor `statusReason`; the ignored mutant keeps its own ignore-reason statusReason
    # and gains no `description` — so populating survivors doesn't disturb any other verdict.
    run = MutationRun(
        (
            MutantOutcome(
                Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="), Verdict.KILLED
            ),
            MutantOutcome(
                Mutant("f.gd", Span(2, 13, 2, 14), "numeric", "0", "1", ignore_reason="equivalent"),
                Verdict.IGNORED,
            ),
            MutantOutcome(
                Mutant("f.gd", Span(2, 15, 2, 18), "boolean", "and", "or"), Verdict.SURVIVED
            ),
        )
    )
    killed, ignored, survived = stryker_report(run, "f.gd", _SRC, "gdscript")["files"]["f.gd"][
        "mutants"
    ]
    assert "description" not in killed and "statusReason" not in killed
    assert "description" not in ignored and ignored["statusReason"] == "equivalent"  # unchanged
    assert survived["description"] and survived["statusReason"]  # both populated for the survivor


def test_report_json_survivor_narrative_omits_console_only_decoration() -> None:
    # The report fields are the trimmed narrative: the three sentences, none of the console block's
    # box-drawing, caret, or the `more` docs link the HTML viewer draws for itself.
    survivor = stryker_report(_run(), "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"][1]
    blob = survivor["description"] + survivor["statusReason"]
    assert "─" not in blob and "^" not in blob and "docs/survivors" not in blob


def test_stryker_report_mutant_fields_and_location() -> None:
    first = stryker_report(_run(), "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"][0]
    assert first["id"] == "0"
    assert first["mutatorName"] == "comparison"
    assert first["replacement"] == ">="
    assert first["location"] == {
        "start": {"line": 2, "column": 9},
        "end": {"line": 2, "column": 10},
    }


def test_stryker_report_ids_are_unique() -> None:
    mutants = stryker_report(_run(), "f.gd", _SRC, "gdscript")["files"]["f.gd"]["mutants"]
    assert len({m["id"] for m in mutants}) == len(mutants)


def test_stryker_report_carries_the_given_language() -> None:
    report = stryker_report(_run(), "x.py", "pass\n", language="python")
    assert report["files"]["x.py"]["language"] == "python"


def test_console_summary_score_counts_and_survivors() -> None:
    out = console_summary(_run())  # killed=1, survived=1 -> 50.0%
    assert "Mutation score: 50.0%" in out
    assert "killed:   1" in out and "survived: 1" in out
    assert "invalid:  1" in out and "error:    1" in out
    assert "Survivors (1):" in out
    # Per-survivor explanation block: file:line/func leads, then gap/risk/start/more — no
    # redundant "survived"/operator banner, since "Survivors (1):" already says these all did.
    assert "f.gd:2" in out
    assert "gap    Your tests pass whether this needs both sides" in out


def test_console_summary_survivor_block_has_all_slots_and_the_doc_link() -> None:
    # Each survivor renders the locked 7-slot block. With no readable source file (f.gd is not on
    # disk), the code/caret/enclosing-func slots drop out gracefully and the narrative still stands.
    out = console_summary(_run())
    for label in ("  gap    ", "  risk   ", "  start  ", "  more   "):
        assert label in out, f"missing slot {label!r}"
    # the `more` link is the stable per-operator docs anchor (ShellCheck model)
    assert "docs/survivors/README.md#boolean" in out
    # f.gd is not readable here, so there is no code line or caret
    assert "2 | " not in out and "^" not in out


def test_readme_shows_the_current_console_format_not_the_retired_one() -> None:
    # The old "→ kill it" one-liner format is retired; no shipping doc may still describe it, and
    # the README's sample survivor must match what render_survivor produces — reinstates the
    # doc-sync guard removed with _kill_hint (flagged in review of the slice-1 PR). Retargeted from
    # the now-deleted docs/reading-your-first-report.md to README.md, the annotated survivor's one
    # remaining shipping home (its content moved into README's example output +
    # docs/survivors/README.md's intro).
    repo = Path(__file__).resolve().parent.parent
    readme = (repo / "README.md").read_text(encoding="utf-8")
    assert "→ kill it" not in readme
    # The README's example survivor (turn_order.gd:27, `and` -> `or`) must match the renderer's
    # real output — the WHOLE block, not just the caret line, so no slot can drift unnoticed.
    # It must also be a survivor the reader can act on: turn_order.gd:13's `<` -> `<=` used to be
    # the example and is pinned EQUIVALENT by tests/test_selftest_live.py, so its `start` line sent
    # readers to write a test that passes under the mutant. This one is a real coverage gap.
    src = (repo / "corpus" / "turn_order.gd").read_text(encoding="utf-8").splitlines()
    # The path is built from `Path`, not a hardcoded separator: the renderer POSIX-normalizes it, so
    # the README shows one form on every OS and this stays satisfiable on Windows and POSIX alike.
    m = Mutant(str(Path("corpus") / "turn_order.gd"), Span(27, 15, 27, 18), "boolean", "and", "or")
    assert "\n".join(render_survivor(m, src)) in readme
    # The transcript's tail after that block: the closing rule, the unreached-survivors pointer a
    # coverage-off run prints, then "Results". Built from the code, so a reworded or moved pointer
    # fails here until the README follows. The README's run has survivors and coverage off.
    run = MutationRun((MutantOutcome(m, Verdict.SURVIVED),))
    pointer = unreached_survivors_pointer(run)
    assert pointer is not None
    rule = render_survivor(m, src)[-1]
    assert rule.startswith("─")
    tail = f"{rule}\n\n{pointer}\n\nResults\n"
    assert tail in readme
    assert tail in console_summary(run)


def test_console_summary_wraps_each_survivor_block_exactly() -> None:
    # Pin console_summary's own wrapper (the blank separator after "Survivors" and the newline
    # join) around the render_survivor block. Survivors lead the output, so this is a prefix, not a
    # suffix: the scorecard ("Results") follows after. f.gd is not on disk, so the block renders
    # source-less.
    m = Mutant("no_such_dir/f.gd", Span(2, 15, 2, 18), "boolean", "and", "or")
    run = MutationRun((MutantOutcome(m, Verdict.SURVIVED),))
    block = "\n".join(render_survivor(m, None))
    assert console_summary(run).startswith("Survivors (1):\n\n" + block + "\n")


def test_console_summary_reads_the_real_source_for_the_code_and_caret(tmp_path: Path) -> None:
    # When the file is readable, the block shows the real source line + enclosing func — proving the
    # summary actually reads the source (not a hard-coded None).
    path = tmp_path / "m.gd"
    path.write_text("func f():\n\treturn a and b\n", encoding="utf-8")
    m = Mutant(str(path), Span(2, 11, 2, 14), "boolean", "and", "or")
    out = console_summary(MutationRun((MutantOutcome(m, Verdict.SURVIVED),)))
    assert "return a and b" in out  # the real source line (source was read, not None)
    assert "func f" in out  # enclosing function pulled from the real file


def test_console_summary_survives_a_form_feed_earlier_in_the_file(tmp_path: Path) -> None:
    # A form feed (one of str.splitlines()'s extra break characters — vertical tab, form
    # feed, \x1c-\x1e, NEL, U+2028/U+2029 are the rest) earlier in the file must NOT shift which
    # physical line the survivor block shows. The parser (gdtoolkit/lark, matching engine.spans's
    # `_NEWLINE = "\n"`) counts line 3 as `\tif x > y:`; splitlines() would instead insert a phantom
    # blank line and report line 3 as `func foo(x, y):` -- the wrong line, with no `>` on it at all.
    source = "const A = 1  # note\x0c\nfunc foo(x, y):\n\tif x > y:\n\t\treturn x\n\treturn y\n"
    path = tmp_path / "example.gd"
    path.write_text(source, encoding="utf-8")
    mutant = Mutant(str(path), Span(3, 7, 3, 8), "comparison", ">", ">=")
    out = console_summary(MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),)))
    assert "if x > y:" in out  # the real mutated line
    assert "func foo(x, y):" not in out  # the line splitlines() would wrongly show instead
    lines = out.splitlines()
    src_index = next(i for i, line in enumerate(lines) if line.strip().startswith("3 |"))
    src_display = lines[src_index].split("| ", 1)[1]
    caret_display = lines[src_index + 1].split("| ", 1)[1]
    assert src_display[caret_display.index("^")] == ">"  # caret lands on the real `>`


def test_job_summary_markdown_survives_a_form_feed_earlier_in_the_file(tmp_path: Path) -> None:
    # Same desync as the console block, through the Markdown job-summary surface
    # (`_read_source_lines` feeds both, plus the assert/enum classification — all three go wrong
    # together).
    source = "const A = 1  # note\x0c\nfunc foo(x, y):\n\tif x > y:\n\t\treturn x\n\treturn y\n"
    path = tmp_path / "example.gd"
    path.write_text(source, encoding="utf-8")
    mutant = Mutant(str(path), Span(3, 7, 3, 8), "comparison", ">", ">=")
    markdown = job_summary_markdown(MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),)))
    assert "if x > y:" in markdown
    assert "func foo(x, y):\n```" not in markdown  # not shown as the (wrong) mutated line


def test_the_first_line_of_a_file_with_a_byte_order_mark_is_shown_without_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "example.gd"
    path.write_bytes(b"\xef\xbb\xbfvar a = b > c\n")
    mutant = Mutant(str(path), Span(1, 11, 1, 12), "comparison", ">", ">=")
    out = console_summary(MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),)))
    assert "1 | var a = b > c" in out
    assert "\ufeff" not in out


def test_console_summary_start_never_suggests_an_assertion_value() -> None:
    # The safety invariant: `start` names the missing INPUT, never the expected/oracle value —
    # suggesting one could codify a bug. It must say the answer is the developer's.
    out = console_summary(
        MutationRun(
            (
                MutantOutcome(
                    Mutant("f.gd", Span(2, 8, 2, 9), "comparison", ">", ">="), Verdict.SURVIVED
                ),
            )
        )
    )
    assert "reports the gap, not it" in out  # explicitly declines to assert the answer


def test_console_summary_renders_a_deletion_survivor_without_a_dangling_arrow() -> None:
    # A deletion operator (unary-`not` removal) has an empty replacement — it must not render as a
    # dangling "-> ". The statement-deletion narrative covers the whole-line removal.
    run = MutationRun(
        (
            MutantOutcome(
                Mutant("f.gd", Span(2, 8, 2, 11), "statement-deletion", "print(x)", ""),
                Verdict.SURVIVED,
            ),
        )
    )
    out = console_summary(run)
    assert "f.gd:2" in out
    assert "gap    Your tests pass with this line removed entirely" in out
    assert "-> \n" not in out and "-> (deleted)" not in out


def test_console_summary_score_na_when_no_killable_mutants() -> None:
    run = MutationRun(
        (MutantOutcome(Mutant("f.gd", Span(1, 1, 1, 2), "x", "a", "b"), Verdict.INVALID),)
    )
    out = console_summary(run)
    assert "Mutation score: n/a" in out
    assert "Survivors" not in out  # none to list


def _survivor(path: str, col: int) -> MutantOutcome:
    mutant = Mutant(path, Span(2, col, 2, col + 1), "boolean", "and", "or")
    return MutantOutcome(mutant, Verdict.SURVIVED)


def test_all_survived_warning_fires_when_baseline_passed_and_every_mutant_survived() -> None:
    # The vacuous "all survived" fingerprint: zero detected, several survivors. The warning names
    # the mutated file and points at the likely fix — the tests never touched it.
    run = MutationRun((_survivor("game/board.gd", 9), _survivor("game/board.gd", 15)))
    warning = all_survived_warning(run)
    assert warning is not None
    assert "all 2 evaluated mutants survived" in warning
    assert "game/board.gd" in warning  # names the mutated file
    assert "--tests" in warning  # points at the fix


def test_all_survived_warning_names_the_file_with_the_same_posix_path_as_the_survivors(
    tmp_path: Path,
) -> None:
    """The warning prints beside the survivor blocks, so it must render the path the same way.

    The survivor blocks, per-file scores and job summary were POSIX-normalized, and this warning was
    missed: a Windows run named one file with backslashes in the warning and with forward slashes
    in the survivor list directly under it. Built with `Path`, like the three-surfaces test below,
    because a literal backslash is an ordinary filename character on POSIX and would prove nothing
    there.
    """
    path = tmp_path / "sub" / "a.gd"
    run = MutationRun((_survivor(str(path), 9), _survivor(str(path), 15)))
    warning = all_survived_warning(run)
    assert warning is not None
    expected = path.as_posix()
    assert expected in warning
    assert expected in "\n".join(render_survivor(run.survivors[0], None))
    if str(path) != expected:
        assert str(path) not in warning


def test_all_survived_warning_silent_when_a_mutant_was_detected() -> None:
    # One kill means a test does reach this file — not the vacuous case, so no warning (option A
    # only catches a *total* miss; a partial miss is a weak suite reported honestly).
    run = MutationRun(
        (
            MutantOutcome(
                Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="), Verdict.KILLED
            ),
            _survivor("f.gd", 15),
            _survivor("f.gd", 21),
        )
    )
    assert all_survived_warning(run) is None


def test_all_survived_warning_silent_on_a_single_surviving_mutant() -> None:
    # Don't cry wolf on a 1-of-1 survivor: too small a sample to tell "tests miss this file" apart
    # from one genuinely-surviving mutant.
    run = MutationRun((_survivor("f.gd", 9),))
    assert all_survived_warning(run) is None


def test_all_survived_warning_ignores_unscored_verdicts() -> None:
    # invalid/error/ignored don't count toward the score, so a run that is all-survived among its
    # scored mutants still warns even with unscored mutants mixed in.
    run = MutationRun(
        (
            _survivor("f.gd", 9),
            _survivor("f.gd", 15),
            MutantOutcome(Mutant("f.gd", Span(3, 1, 3, 2), "x", "a", "b"), Verdict.INVALID),
            MutantOutcome(Mutant("f.gd", Span(4, 1, 4, 2), "x", "a", "b"), Verdict.ERROR),
        )
    )
    assert all_survived_warning(run) is not None


def test_html_report_is_one_self_contained_file_carrying_the_report() -> None:
    # --html writes a ready-to-open page that needs NOTHING else: no CDN, no fonts, no images. The
    # JSON report rides in a non-executable <script type="application/json"> block for tooling.
    # (The page itself is covered in depth by tests/test_htmlreport.py.)
    report = stryker_report(_run(), "f.gd", _SRC, "gdscript")
    html = html_report(report)
    assert "<html" in html
    assert "unpkg" not in html
    # Every <link> the page carries must be inlined (the favicon `data:` URI), never a fetch.
    assert [tag for tag in re.findall(r"<link\b[^>]*>", html) if 'href="data:' not in tag] == []
    block = html.split('id="mutation-test-report">', 1)[1].split("</script>", 1)[0]
    assert json.loads(block) == report  # the inlined JSON parses back to the exact report


def test_html_report_escapes_script_close_in_source_so_it_cannot_break_out() -> None:
    # GDScript source containing `</script>` must not close the data block early. It's escaped to
    # `<\/script>` (valid JSON), so it never appears raw in the data yet round-trips on parse.
    report = {
        "schemaVersion": "2",
        "files": {
            "x.gd": {"language": "gdscript", "source": 'var s := "</script>"', "mutants": []}
        },
    }
    html = html_report(report)
    block = html.split('id="mutation-test-report">', 1)[1].split("</script>", 1)[0]
    assert "</script>" not in block  # never raw inside the data block
    assert json.loads(block)["files"]["x.gd"]["source"] == 'var s := "</script>"'  # restored


# --- assert survivors, across the report surfaces ------------------------------------------------


def _assert_run() -> tuple[MutationRun, str]:
    """A one-file run whose single survivor sits inside an `assert`."""
    source = "func f(value):\n\tassert(value > 0)\n\treturn value\n"
    mutant = Mutant("Foo.gd", Span(2, 15, 2, 16), "comparison", ">", ">=")
    return MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),)), source


def test_stryker_report_carries_the_assert_explanation_not_the_operator_one() -> None:
    # The JSON is what the HTML report and any consuming agent read. It carries the file's own
    # source, so the narrative gets the mutated line for free — no reason for this surface to be
    # the one that still hands out impossible advice.
    run, source = _assert_run()
    entry = stryker_report(run, "Foo.gd", source, "gdscript")["files"]["Foo.gd"]["mutants"][0]
    assert "sits inside an `assert`" in entry["description"]
    assert "two equal operands" not in entry["description"] + entry["statusReason"]


def test_console_summary_counts_assert_survivors_and_links_the_explanation(
    tmp_path: Path,
) -> None:
    # The proportion is the thing no single survivor can show, and it is what a score means: a
    # file whose survivors are nearly all asserts scores healthily with nothing actionable behind
    # it. Counted and linked — never hidden, and the score is untouched.
    source = "func f(value):\n\tassert(value > 0)\n\treturn value\n"
    path = tmp_path / "Foo.gd"
    path.write_text(source, encoding="utf-8")
    mutant = Mutant(str(path), Span(2, 15, 2, 16), "comparison", ">", ">=")
    run = MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),))
    out = console_summary(run)
    assert "note: 1 of 1 survivors sit inside an assert, which no in-process test can kill." in out
    assert doc_url(ASSERT_SECTION) in out
    assert "Mutation score: 0.0%" in out  # counted exactly as before


def test_console_summary_has_no_assert_note_without_assert_survivors(tmp_path: Path) -> None:
    source = "func f(a, b):\n\treturn a > b\n"
    path = tmp_path / "Foo.gd"
    path.write_text(source, encoding="utf-8")
    mutant = Mutant(str(path), Span(2, 11, 2, 12), "comparison", ">", ">=")
    run = MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),))
    assert "sit inside an assert" not in console_summary(run)


def test_job_summary_markdown_links_an_assert_survivor_to_the_assert_section(
    tmp_path: Path,
) -> None:
    source = "func f(value):\n\tassert(value > 0)\n\treturn value\n"
    path = tmp_path / "Foo.gd"
    path.write_text(source, encoding="utf-8")
    mutant = Mutant(str(path), Span(2, 15, 2, 16), "comparison", ">", ">=")
    run = MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),))
    markdown = job_summary_markdown(run)
    assert f"[Explain survivors inside an `assert`]({doc_url(ASSERT_SECTION)})" in markdown
    assert "sits inside an `assert`" in markdown


def test_job_summary_markdown_links_an_enum_survivor_to_the_enum_section(tmp_path: Path) -> None:
    # The Markdown surface names each context in words, because "Explain the `enum-member`
    # operator" would be a lie: enum-member is not an operator, and the mutant's own operator
    # (numeric) is not what the reader needs to read about.
    source = "extends Node\n\nenum Cell { WALL = 0, FLOOR = 1 }\n"
    path = tmp_path / "Foo.gd"
    path.write_text(source, encoding="utf-8")
    mutant = Mutant(str(path), Span(3, 20, 3, 21), "numeric", "0", "1")
    run = MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),))
    markdown = job_summary_markdown(run)
    assert f"[Explain survivors on an `enum` member]({doc_url(ENUM_SECTION)})" in markdown
    assert "boundary" not in markdown  # the numeric advice that makes no sense for an enum tag


def test_stryker_report_carries_the_enum_explanation(tmp_path: Path) -> None:
    source = "extends Node\n\nenum Cell { WALL = 0, FLOOR = 1 }\n"
    mutant = Mutant("Foo.gd", Span(3, 20, 3, 21), "numeric", "0", "1")
    run = MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),))
    entry = stryker_report(run, "Foo.gd", source, "gdscript")["files"]["Foo.gd"]["mutants"][0]
    assert "changes an `enum` member's value" in entry["description"]
    # Still SURVIVED, still scored: the explanation changed, the accounting did not.
    assert entry["status"] == "Survived"
    assert run.mutation_score == 0.0


def test_all_three_survivor_surfaces_render_the_same_posix_path(tmp_path: Path) -> None:
    """The job summary, the console block and the report keys must agree on a survivor's path.

    `_survivor_markdown`'s own docstring promises the three surfaces "can never drift", but the
    path was not part of that parity: it printed `mutant.path` raw while the other two had been
    moved to `.as_posix()`, so a Windows run's job summary disagreed with its own console output
    about the same survivor. Caught in review, after a fix that closed two of the three.

    The path is built with `Path` rather than a hardcoded separator: `str()` renders a backslash on
    Windows and a forward slash on POSIX, so a literal would make this unsatisfiable on one of them.
    """
    source = "func can_act():\n\treturn alive and not stunned\n"
    nested = tmp_path / "corpus"
    nested.mkdir()
    path = nested / "turn_order.gd"
    path.write_text(source, encoding="utf-8")
    mutant = Mutant(str(path), Span(2, 15, 2, 18), "boolean", "and", "or")
    run = MutationRun((MutantOutcome(mutant, Verdict.SURVIVED),))

    markdown = job_summary_markdown(run)
    console = "\n".join(render_survivor(mutant, source.splitlines()))

    expected = Path(path).as_posix()
    assert f"#### `{expected}:2`" in markdown
    assert expected in console
    # And no host-separator rendering: on Windows `str(path)` is the backslash form the job summary
    # used to print, which must now appear in neither surface. On POSIX the two forms are equal, so
    # the guard is skipped rather than asserting something trivially true.
    if str(path) != expected:
        assert str(path) not in markdown
        assert str(path) not in console


def _budget_run(*outcomes: MutantOutcome) -> MutationRun:
    return MutationRun(outcomes)


def _mutant(column: int) -> Mutant:
    return Mutant("f.gd", Span(2, column, 2, column + 1), "numeric", "1", "0")


def test_a_reprieved_mutant_is_named_in_the_summary() -> None:
    # The run's own honesty check: tracking mutants that were almost mislabeled as hangs. This
    # mutant ran past its first time budget and then finished under the larger confirmation
    # budget, so it was never hanging. A tool that took the first budget's word for it would have
    # recorded a kill here, silently, and the mutation score would have gone up for nothing.
    run = _budget_run(
        MutantOutcome(_mutant(9), Verdict.SURVIVED, over_budget=True),
        MutantOutcome(_mutant(15), Verdict.KILLED),
    )
    assert run.reprieved == 1
    assert "reprieved: 1  (ran past the first budget, then finished: not hangs)" in console_summary(
        run
    )


def test_a_confirmed_timeout_says_it_was_confirmed() -> None:
    run = _budget_run(MutantOutcome(_mutant(9), Verdict.TIMEOUT, over_budget=True))
    assert run.confirmed_timeouts == 1
    assert "of the timeouts, 1 confirmed by a second, longer run" in console_summary(run)


def test_an_unconfirmed_timeout_says_so_rather_than_staying_quiet() -> None:
    # An explicit --timeout, or a baseline whose report gave no durations, leaves a timeout
    # unchecked. Saying nothing would read as confirmation, and the tally above would look like it
    # meant more than it does. So the zero case is stated out loud.
    run = _budget_run(MutantOutcome(_mutant(9), Verdict.TIMEOUT))
    assert run.confirmed_timeouts == 0
    assert "of the timeouts, 0 not confirmed by a second run" in console_summary(run)
    assert "memory" not in console_summary(run)


def test_the_summary_counts_the_mutants_stopped_for_their_memory() -> None:
    run = _budget_run(
        MutantOutcome(_mutant(9), Verdict.TIMEOUT, error="Stopped at 3.0 GiB of memory."),
        MutantOutcome(_mutant(15), Verdict.TIMEOUT),
        MutantOutcome(_mutant(20), Verdict.ERROR, error="crashed"),
    )
    assert "  of the timeouts, 1 stopped for using too much memory" in console_summary(run)


def test_a_mutant_stopped_for_its_memory_in_the_second_run_is_not_a_confirmed_hang() -> None:
    # It ran out of its first time budget, then passed the memory limit in the longer run.
    stopped = MutantOutcome(
        _mutant(9), Verdict.TIMEOUT, over_budget=True, error="Stopped at 3.0 GiB of memory."
    )
    hung = MutantOutcome(_mutant(15), Verdict.TIMEOUT, over_budget=True)
    assert _budget_run(stopped).confirmed_timeouts == 0
    assert _budget_run(stopped, hung).confirmed_timeouts == 1


def test_a_run_with_no_timeouts_says_nothing_about_budgets() -> None:
    # A run where none of this happened stays exactly as quiet as it always was.
    summary = console_summary(_budget_run(MutantOutcome(_mutant(9), Verdict.SURVIVED)))
    assert "reprieved" not in summary
    assert "of the timeouts" not in summary


def _invalid(column: int, error: str | None) -> MutantOutcome:
    span = Span(4, column, 4, column + 7)
    m = Mutant("sub/f.gd", span, "statement_deletion", "var x = 1", "pass")
    return MutantOutcome(m, Verdict.INVALID, error=error)


def test_an_invalid_mutant_carries_its_error_as_the_status_reason() -> None:
    run = MutationRun((_invalid(1, "Parse Error: unused"), _invalid(2, None)))
    report = stryker_report(run, "sub/f.gd", "x", "gdscript")
    mutants = report["files"]["sub/f.gd"]["mutants"]
    assert [(m["status"], m.get("statusReason")) for m in mutants] == [
        ("CompileError", "Parse Error: unused"),
        ("CompileError", None),
    ]


def test_console_summary_lists_each_invalid_mutant_with_its_error() -> None:
    run = MutationRun((_invalid(1, "Parse Error: unused"), _invalid(2, None)))
    out = console_summary(run)
    assert "Invalid (2): these never ran, so no test judged them." in out
    assert "  sub/f.gd:4:1  statement_deletion  " in out
    assert "\n    Parse Error: unused\n" in out
    assert out.index("Invalid (2)") < out.index("Results")
    assert "judged them.\n\n  sub/f.gd:4:1" in out
    assert re.search(r"statement_deletion  [^\n]*\n\n", out.split("Invalid (2)")[1])
    assert "invalid:  2" in out


def test_console_summary_caps_the_invalid_list_and_counts_the_rest() -> None:
    run = MutationRun(tuple(_invalid(c, "e") for c in range(1, 14)))
    out = console_summary(run)
    assert out.count("statement_deletion") == 10
    assert "  and 3 more invalid mutants (run with --json to list them all)" in out
    ten = console_summary(MutationRun(tuple(_invalid(c, "e") for c in range(1, 11))))
    assert "more invalid" not in ten
    eleven = console_summary(MutationRun(tuple(_invalid(c, "e") for c in range(1, 12))))
    assert "  and 1 more invalid mutant (run with --json to list them all)" in eleven
    twelve = console_summary(MutationRun(tuple(_invalid(c, "e") for c in range(1, 13))))
    assert "  and 2 more invalid mutants (run with --json to list them all)" in twelve


def test_console_summary_has_no_invalid_section_without_invalid_mutants() -> None:
    assert "Invalid (" not in console_summary(MutationRun((_survivor("f.gd", 1),)))


def _invalid_run(count: int, error: str | None = "e") -> MutationRun:
    return MutationRun(tuple(_invalid(c, error) for c in range(1, count + 1)))


def _errored_run(count: int, error: str | None = "why\nlog") -> MutationRun:
    outcomes = _invalid_run(count, error).outcomes
    return MutationRun(tuple(replace(o, verdict=Verdict.ERROR) for o in outcomes))


def test_the_summary_lists_each_errored_mutant_with_the_first_line_of_its_reason() -> None:
    assert console_summary(_errored_run(1)).startswith(
        "Errors (1): no test judged these, and they are not in the score.\n\n"
        "  sub/f.gd:4:1  statement_deletion  var x = 1 -> pass\n    why\n\nResults\n"
    )
    md = job_summary_markdown(_errored_run(1))
    assert md.endswith(
        "\n\n### Errors (1)\n\nNo test judged these, and they are not in the score.\n\n"
        "- `sub/f.gd:4:1` · statement_deletion · `var x = 1 -> pass`\n  `why`\n\n"
        "No surviving mutants, but some ended as errors, so no test judged those.\n"
    )


@pytest.mark.parametrize("error", [None, "", " \n"])
def test_an_errored_mutant_without_a_reason_gets_no_empty_line_for_it(error: str | None) -> None:
    run = _errored_run(1, error)
    assert "var x = 1 -> pass\n\nResults" in console_summary(run)
    assert "var x = 1 -> pass`\n\nNo surviving" in job_summary_markdown(run)


@pytest.mark.parametrize(
    ("count", "more"),
    [
        (10, None),
        (11, "and 1 more errored mutant (run with --json to list them all)"),
        (12, "and 2 more errored mutants (run with --json to list them all)"),
    ],
)
def test_the_summaries_list_ten_errored_mutants_and_count_the_rest(
    count: int, more: str | None
) -> None:
    text, md = (render(_errored_run(count)) for render in (console_summary, job_summary_markdown))
    assert text.count("    why\n") == md.count("  `why`\n") == 10
    if more is None:
        assert "more errored" not in text + md
    else:
        assert f"    why\n  {more}\n\nResults" in text
        assert f"  `why`\n\n{more}\n\nNo surviving" in md


def test_a_run_without_errors_has_no_error_section() -> None:
    run = MutationRun((_survivor("f.gd", 1),))
    assert "Errors (" not in console_summary(run) + job_summary_markdown(run)


def test_job_summary_has_no_invalid_section_without_invalid_mutants() -> None:
    assert "Invalid (" not in job_summary_markdown(MutationRun((_survivor("f.gd", 1),)))


def test_job_summary_lists_an_invalid_mutant_with_its_reason_above_the_closing_line() -> None:
    md = job_summary_markdown(MutationRun((_invalid(1, "Parse Error: unused"),)))
    assert "### Invalid (1)\n\nThese never ran, so no test judged them:\n\n" in md
    assert "- `sub/f.gd:4:1` · statement_deletion · `var x = 1 -> pass`\n" in md
    assert "\n  `Parse Error: unused`\n" in md
    assert "1 invalid" in md
    closing = "\n\nNo test judged any mutant, so this run says nothing about your tests.\n"
    assert md.index("### Invalid (1)") < md.index(closing)
    assert md.endswith(closing)


@pytest.mark.parametrize("verdict", [Verdict.INVALID, Verdict.IGNORED])
def test_job_summary_claims_nothing_was_caught_when_no_test_judged_a_mutant(
    verdict: Verdict,
) -> None:
    unjudged = replace(_invalid(1, None), verdict=verdict)
    md = job_summary_markdown(MutationRun((unjudged,)))
    assert "No test judged any mutant" in md and "they caught" not in md


def test_job_summary_says_no_test_reaches_the_code_when_that_is_why_none_was_caught() -> None:
    invalid = _invalid(1, None)
    unreached = replace(invalid, verdict=Verdict.NO_COVERAGE)
    md = job_summary_markdown(MutationRun((invalid, unreached)))
    closing = "\n\nYour tests caught no mutant: no test reaches the lines listed above.\n"
    assert md.endswith(closing)
    assert md.index("### No coverage (1)") < md.index(closing)


@pytest.mark.parametrize("verdict", [Verdict.KILLED, Verdict.TIMEOUT])
def test_job_summary_says_all_caught_once_a_test_judged_one(verdict: Verdict) -> None:
    unjudged = _invalid(1, None)
    md = job_summary_markdown(MutationRun((unjudged, replace(unjudged, verdict=verdict))))
    assert md.endswith("Every mutant your tests could catch, they caught.\n")


def test_job_summary_lists_invalid_mutants_above_the_survivors() -> None:
    run = MutationRun((_survivor("f.gd", 1), _invalid(1, "Parse Error: unused")))
    md = job_summary_markdown(run)
    assert md.index("### Invalid (1)") < md.index("### Surviving mutants (1)")


def test_job_summary_lists_an_invalid_mutant_that_has_no_reason_without_an_empty_line() -> None:
    md = job_summary_markdown(_invalid_run(1, None))
    assert "- `sub/f.gd:4:1` · statement_deletion · `var x = 1 -> pass`\n\n" in md
    assert "  ``" not in md


def test_job_summary_shows_ten_invalid_mutants_and_no_more_line() -> None:
    md = job_summary_markdown(_invalid_run(10))
    assert md.count("statement_deletion") == 10
    assert "more invalid" not in md


def test_job_summary_says_one_more_invalid_mutant_in_the_singular() -> None:
    md = job_summary_markdown(_invalid_run(11))
    assert md.count("statement_deletion") == 10
    assert "\nand 1 more invalid mutant (run with --json to list them all)\n" in md


def test_job_summary_says_more_invalid_mutants_in_the_plural() -> None:
    md = job_summary_markdown(_invalid_run(12))
    assert "\nand 2 more invalid mutants (run with --json to list them all)\n" in md


def _lines_around_more_invalid(md: str) -> tuple[list[str], int]:
    lines = md.split("\n")
    at = next(
        i for i, line in enumerate(lines) if line.startswith("and ") and "more invalid" in line
    )
    return lines, at


@pytest.mark.parametrize("error", ["e", None])
@pytest.mark.parametrize("survivors", [False, True])
def test_job_summary_sets_the_more_invalid_line_off_the_list_with_blank_lines(
    error: str | None, survivors: bool
) -> None:
    mutants = tuple(_invalid(c, error) for c in range(1, 12))
    run = MutationRun((*mutants, _survivor("f.gd", 1)) if survivors else mutants)
    lines, at = _lines_around_more_invalid(job_summary_markdown(run))
    # A non-blank line right after a list item is read as part of that item (lazy continuation),
    # so the line sits alone: blank above it and blank below it.
    assert lines[at - 1] == ""
    assert lines[at - 2].startswith(("- ", "  "))
    assert lines[at + 1] == ""
    assert lines[at + 2] == (
        "### Surviving mutants (1)"
        if survivors
        else "No test judged any mutant, so this run says nothing about your tests."
    )


def test_job_summary_keeps_a_change_holding_a_backtick_in_one_code_span() -> None:
    m = Mutant("a.gd", Span(1, 1, 1, 12), "string_literal", 'print("`")', "pass")
    md = job_summary_markdown(
        MutationRun((MutantOutcome(m, Verdict.INVALID, error="Parse Error: e"),))
    )
    assert '- `a.gd:1:1` · string_literal · ``print("`") -> pass``\n  `Parse Error: e`\n' in md


def test_job_summary_keeps_a_reason_with_markup_inert() -> None:
    reason = "Parse Error: a <b>|</b> `tick` ``two``"
    md = job_summary_markdown(MutationRun((_invalid(1, reason),)))
    assert "\n  ``` " + reason + " ```\n" in md


def test_job_summary_puts_a_multiline_reason_on_one_line() -> None:
    md = job_summary_markdown(MutationRun((_invalid(1, "one\n  two"),)))
    assert "\n  `one two`\n" in md


def test_job_summary_of_a_shard_keeps_its_note_and_its_invalid_list() -> None:
    md = job_summary_markdown(_invalid_run(1), note="Shard 1 of 2")
    assert md.index("Shard 1 of 2") < md.index("### Invalid (1)")


def test_job_summary_pads_a_reason_that_starts_with_a_backtick() -> None:
    md = job_summary_markdown(MutationRun((_invalid(1, "`x` is bad"),)))
    assert "\n  `` `x` is bad ``\n" in md


@pytest.mark.parametrize("original", ['var s := "a  b"', "var x    = 1", 'var s := "a\tb"'])
def test_a_change_with_runs_of_blanks_reads_the_same_in_the_console_and_the_job_summary(
    original: str,
) -> None:
    m = Mutant("a.gd", Span(1, 1, 1, 12), "statement_deletion", original, "pass")
    run = MutationRun((MutantOutcome(m, Verdict.INVALID, error="Parse Error: e"),))
    assert f"{original} -> pass" in console_summary(run)
    assert f"`{original} -> pass`" in job_summary_markdown(run)


def test_job_summary_keeps_double_spaces_and_tabs_inside_a_reason() -> None:
    md = job_summary_markdown(MutationRun((_invalid(1, "Parse Error: a  b\tc"),)))
    assert "\n  `Parse Error: a  b\tc`\n" in md


def test_job_summary_keeps_a_location_holding_a_backtick_in_one_code_span() -> None:
    m = Mutant("sub/a`b.gd", Span(1, 1, 1, 5), "statement_deletion", "var x = 1", "pass")
    md = job_summary_markdown(MutationRun((MutantOutcome(m, Verdict.INVALID, error="e"),)))
    assert "- ``sub/a`b.gd:1:1`` · statement_deletion · `var x = 1 -> pass`\n" in md


# `_code_span` turns each run of whitespace that holds a line break into one space. The expected
# values below were taken from the version that used `re.sub(r"\s*[\r\n]\s*", " ", text)`.
@pytest.mark.parametrize(
    ("text", "span"),
    [
        ("a\nb", "`a b`"),
        ("a \r\n  b", "`a b`"),
        ("a\tb", "`a\tb`"),
        ("a   b", "`a   b`"),
        ("  a  ", "`  a  `"),
        ("\nx\n", "` x `"),
        ("a \t \n \t b", "`a b`"),
        ("a\x0bb", "`a\x0bb`"),
        ("a\u2028b", "`a\u2028b`"),
        ("a\x85b", "`a\x85b`"),
        ("x\r\ry", "`x y`"),
        ("a\xa0\nb", "`a b`"),
        ("`\n`", "`` ` ` ``"),
        ("a  b\n\n  c   d", "`a  b c   d`"),
        ("", "``"),
    ],
)
def test_code_span_turns_whitespace_around_a_line_break_into_one_space(
    text: str, span: str
) -> None:
    assert _code_span(text) == span


def test_code_span_matches_the_old_rule_on_varied_input() -> None:
    import random

    rng = random.Random(142)
    alphabet = ["a", "`", " ", " ", "\t", "\n", "\r", "\x0b", "\xa0", "\u2028", "\x85"]
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 14)))
        old = re.sub(r"\s*[\r\n]\s*", " ", text)
        fence = "`" * (max((len(run) for run in re.findall("`+", old)), default=0) + 1)
        pad = " " if old.startswith("`") or old.endswith("`") else ""
        assert _code_span(text) == f"{fence}{pad}{old}{pad}{fence}", repr(text)


def test_code_span_takes_linear_time_on_a_long_run_of_spaces() -> None:
    # The old rule took about 35 s on this line; the fix takes a few milliseconds. The 5 s limit
    # leaves a wide margin for a slow machine.
    import time

    text = "a" + " " * 100_000 + "b"
    start = time.perf_counter()
    assert _code_span(text) == f"`{text}`"
    assert time.perf_counter() - start < 5
