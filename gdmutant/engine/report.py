"""Reporting: a console summary + the mutation-testing-elements JSON report (FG-5).

The JSON follows the mutation-testing-elements report schema (v2), so it renders in that
ecosystem's HTML viewer. Verdicts map to the schema's ``MutantStatus``:

    killed -> Killed, survived -> Survived, timeout -> Timeout, ignored -> Ignored,
    invalid -> CompileError, error -> RuntimeError, no coverage -> NoCoverage.

A suppressed (ignored) mutant carries its ``# gdmutant: ignore`` reason as the schema's optional
``statusReason`` field, so the viewer shows *why* it was ignored. An invalid or errored mutant
carries the reason it never ran or its run failed the same way, and so does a timeout that was
stopped for its memory. A **survivor** carries the same
gap/risk/start narrative the console block shows, split across the schema's ``description`` (the
gap) and ``statusReason`` (the risk + where to start), so the HTML viewer explains it too.

Locations are 1-based line + column with an exclusive end column, which is exactly what a
`Span` carries, so no coordinate conversion is needed.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from gdmutant.engine.explain import (
    ASSERT_SECTION,
    ENUM_SECTION,
    doc_url,
    passed_note,
    reference_section,
    render_survivor,
    survivor_report_fields,
)
from gdmutant.engine.htmlreport import change_note, render_html
from gdmutant.engine.loop import MutantOutcome, MutationRun, Verdict, _format_duration
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.runner import mostly_left_out

#: How a context section is named in the Markdown job summary's "Explain …" link. An operator falls
#: through to its own id; these two are not operators, so they need words.
_REFERENCE_LABEL = {
    ASSERT_SECTION: "survivors inside an `assert`",
    ENUM_SECTION: "survivors on an `enum` member",
}

SCHEMA_VERSION = "2"

_STATUS: dict[Verdict, str] = {
    Verdict.KILLED: "Killed",
    Verdict.SURVIVED: "Survived",
    Verdict.TIMEOUT: "Timeout",
    Verdict.IGNORED: "Ignored",
    Verdict.INVALID: "CompileError",
    Verdict.ERROR: "RuntimeError",
    Verdict.NO_COVERAGE: "NoCoverage",
}

#: What a no-coverage mutant says in the report, in the same two fields a survivor uses:
#: `description` for the gap, and `statusReason` for the risk and where to start, blank-line
#: separated, so the HTML page reads it back exactly the way it reads a survivor's narrative.
NO_COVERAGE_GAP = "No test reaches this line, so no test could have caught the change."
NO_COVERAGE_REASON = (
    "Nothing runs this code during the test suite, so a bug here is invisible to it. Coverage "
    "analysis recorded every spot the suite reached, and this was not one of them.\n\n"
    "Start with a test that calls the code on this line. Once one does, gdmutant can tell you "
    "whether that test also checks what the line does."
)


def _mutant_json(index: int, outcome: MutantOutcome, source_lines: list[str]) -> dict[str, Any]:
    m = outcome.mutant
    mutant: dict[str, Any] = {
        "id": str(index),
        "mutatorName": m.operator_id,
        "replacement": m.replacement,
        "location": {
            "start": {"line": m.span.line, "column": m.span.column},
            "end": {"line": m.span.end_line, "column": m.span.end_column},
        },
        "status": _STATUS[outcome.verdict],
    }
    # An ignored mutant's reason (if the annotation gave one) rides along as the schema's optional
    # statusReason — omitted when empty, so a bare `# gdmutant: ignore` adds no key.
    if outcome.verdict is Verdict.IGNORED and m.ignore_reason:
        mutant["statusReason"] = m.ignore_reason
    if outcome.verdict in (Verdict.ERROR, Verdict.INVALID, Verdict.TIMEOUT) and outcome.error:
        mutant["statusReason"] = outcome.error
    # A survivor carries the same gap/risk/start narrative the console block shows, so the HTML
    # viewer explains *why it matters* and *where to start* — not just the diff. `description` gets
    # the gap; `statusReason` gets the risk + starting point. (Killed/timeout/invalid/error mutants
    # need no such narrative; those with a reason of their own keep it above.)
    if outcome.verdict is Verdict.SURVIVED:
        # The report carries the file's own source, so the narrative gets the mutated line for
        # free — which is what lets an assert survivor explain itself in the JSON and the HTML
        # report, not only on the console.
        mutant["description"], mutant["statusReason"] = survivor_report_fields(m, source_lines)
    elif outcome.verdict is Verdict.NO_COVERAGE:
        # Its own narrative, not the survivor's: "a test runs this and checks nothing" is the
        # wrong advice for a line no test runs at all.
        mutant["description"], mutant["statusReason"] = NO_COVERAGE_GAP, NO_COVERAGE_REASON
    return mutant


def _file_entry(
    run: MutationRun, source: str, language: str, ids: Sequence[int] | None
) -> dict[str, Any]:
    """One file's entry in the report's `files` map. `ids` gives each outcome its id, in order.
    Without it the ids are 0, 1, 2 and so on, which is what a run of every mutant gives."""
    source_lines = source.split("\n")
    places = range(len(run.outcomes)) if ids is None else ids
    return {
        "language": language,
        "source": source,
        "mutants": [
            _mutant_json(index, outcome, source_lines)
            for index, outcome in zip(places, run.outcomes, strict=True)
        ],
    }


def stryker_report_multi(
    files: dict[str, tuple[MutationRun, str]],
    language: str,
    *,
    ids: Mapping[str, Sequence[int] | None] | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a merged mutation-testing-elements report for one or more files. `files` maps
    each file path to its ``(run, source)``. The schema keys `files` by path, so a whole-directory
    run renders as one report with per-file drill-down and one overall score in the viewer.

    Every key is normalized to POSIX form (forward slashes) regardless of host OS: an incoming key
    built from ``str(Path(...))`` carries the OS separator, and on Windows that made
    the JSON/HTML `files` map keyed on backslash paths. Two concrete costs that fixed: the HTML
    viewer's file-explorer tree splits each key on ``/`` to build its folders, so a backslash key
    never split and rendered as one flat entry instead of a real tree; and the same logical report
    generated on Windows and on Linux CI carried different keys for the same source tree, breaking
    the "safe to diff between attempts" guarantee `docs/agent-guide.md` documents.

    `language` is supplied by the caller (the adapter/CLI knows it) — the reporter stays
    language-neutral and carries no default.

    A ``--shard`` run passes `ids` and `config`. `ids` maps each path in `files` to its mutants'
    places in the whole run's list for that file, so each mutant keeps the id an unsharded run
    gives it (the schema's id exists to correlate a mutant across reports). `config` becomes the
    schema's free-form top-level ``config`` object: which slice this is, and what it has to agree
    on with the other slices before `engine.merge` will merge them.
    """
    report: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "thresholds": {"high": 80, "low": 60},
        "files": {
            Path(path).as_posix(): _file_entry(
                run, source, language, None if ids is None else ids[path]
            )
            for path, (run, source) in files.items()
        },
    }
    left_out = sorted({triple for run, _ in files.values() for triple in run.known_failing})
    if left_out:
        config = {**(config or {}), "knownFailingTests": [list(triple) for triple in left_out]}
    if config is not None:
        report["config"] = dict(config)
    return report


def stryker_report(
    run: MutationRun,
    path: str,
    source: str,
    language: str,
    *,
    ids: Sequence[int] | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the mutation-testing-elements report dict for a single-file `run`."""
    return stryker_report_multi(
        {path: (run, source)},
        language,
        ids={path: ids},
        config=config,
    )


def html_report(report: dict[str, Any], project_dir: str | None = None) -> str:
    """A ready-to-open HTML report — **one self-contained file**, rendered by `htmlreport`.

    Everything the page needs is inlined: styles, script, and the mascot. It opens with no network
    at all, which is what makes it usable as a CI artifact, an email attachment, or an offline read.
    The full `report` dict rides along in a non-executable
    ``<script type="application/json">`` block so the file stays machine-readable for other tooling.

    `project_dir` is the project root the run was made against. The page displays each file's path
    relative to it, because an artifact meant to be mailed should not carry the author's username
    and directory layout in every row. The `report` dict itself is untouched. Its keys are the
    paths the run was given, and other tooling reads them.
    """
    return render_html(report, project_dir)


#: Below this many surviving mutants the all-survived warning stays quiet: a 1-of-1 survivor is too
#: small a sample to tell "the tests never touched this file" apart from a single
#: genuinely-surviving mutant, so warning there would cry wolf.
_MIN_SURVIVORS_FOR_ALL_SURVIVED_WARNING = 2


def all_survived_warning(run: MutationRun) -> str | None:
    """A stderr warning for the "vacuous all-survived" case, or ``None`` when it doesn't apply.

    A ``MutationRun`` only exists once the baseline passed (`loop._run_baseline` raises otherwise),
    so a run whose every score-counting mutant survived — zero detected (``killed`` + ``timeout``),
    every scored mutant in the ``survived`` bucket — is the fingerprint of a test command that runs
    green but never actually exercises the mutated file. That reads as "your tests catch nothing"
    when the truth is "nothing was tested" — the tool's most dangerous false signal. Surface it as a
    warning (never an error: the score and exit code are unchanged) that names the mutated file and
    points at the likely fix.

    This is the cheap heuristic, not a coverage probe. It reads only the finalized tally. A "no
    coverage" mutant (coverage analysis on) is undetected just like a survivor, so it counts here
    too: otherwise turning coverage analysis on could silence this warning on the very run it most
    applies to. Stays quiet below `_MIN_SURVIVORS_FOR_ALL_SURVIVED_WARNING` undetected mutants so a
    lone one doesn't trip it.
    """
    undetected = run.survived + run.no_coverage
    if run.detected != 0 or undetected < _MIN_SURVIVORS_FOR_ALL_SURVIVED_WARNING:
        return None
    # POSIX-normalized like the survivor blocks this warning sits beside: rendered raw, a Windows
    # run named the same file `sub\a.gd` here and `sub/a.gd` in the survivor list printed with it.
    files = sorted({Path(m.path).as_posix() for m in (*run.survivors, *run.uncovered)})
    where = files[0] if len(files) == 1 else ", ".join(files)
    if left_out := len(run.known_failing):
        blamed = (
            f"1 failing test was left out. It may be the one that checks {where}. Fix it"
            if left_out == 1
            else f"{left_out} failing tests were left out. They may be the ones that check "
            f"{where}. Fix them"
        )
        return (
            f"warning: all {undetected} evaluated mutants survived, and {blamed}, or pick a "
            "script that your passing tests cover. The mutation score and exit code are unchanged."
        )
    return (
        f"warning: all {undetected} evaluated mutants survived. This usually means the test "
        f"suite ran but never exercised {where}. Check that --tests (or --command) targets it. "
        "The mutation score and exit code are unchanged."
    )


#: How many left-out tests the summary names before it only counts the rest: one game had 339.
_LEFT_OUT_SHOWN = 10

#: What both summaries say about them.
_LEFT_OUT_WHY = (
    "These failed before any mutation and were left out of every verdict. "
    "They might catch some of the survivors."
)


def console_summary(run: MutationRun) -> str:
    """A human-readable summary: each survivor's location and explanation first, the score and
    per-verdict counts last. Survivors are what needs fixing; the scorecard is the takeaway once
    you've seen them, not a headline to read before you know what it's scoring."""
    lines: list[str] = []
    if run.known_failing:
        lines += [
            f"Known failing tests ({len(run.known_failing)}): {_LEFT_OUT_WHY}",
            "",
            *(f"  {' :: '.join(t)}" for t in run.known_failing[:_LEFT_OUT_SHOWN]),
        ]
        if (more := len(run.known_failing) - _LEFT_OUT_SHOWN) > 0:
            lines.append(f"  and {more} more. A --json or --html report lists them all.")
        lines.append("")
    few = mostly_left_out(len(run.known_failing), run.known_passing)
    if few is not None:
        lines += [few, ""]
    if run.survivors:
        lines += [f"Survivors ({len(run.survivors)}):", ""]
        source_cache: dict[str, list[str] | None] = {}
        on_asserts = 0
        for m in run.survivors:
            if m.path not in source_cache:
                source_cache[m.path] = _read_source_lines(m.path)
            source_lines = source_cache[m.path]
            if reference_section(m, source_lines) == ASSERT_SECTION:
                on_asserts += 1
            lines += render_survivor(m, source_lines, bool(run.known_failing))
            lines.append("")
        note = _assert_survivor_note(on_asserts, len(run.survivors))
        if note is not None:
            lines += [note, ""]
        pointer = unreached_survivors_pointer(run)
        if pointer is not None:
            lines += [pointer, ""]
    lines += _invalid_lines(run)
    lines += _error_lines(run)
    if run.uncovered:
        lines += [
            f"No coverage ({len(run.uncovered)}): no test reaches these lines, so start with a "
            "test that runs them.",
            "",
            *(f"  {_location(m)}  {m.operator_id}  {m.describe_change()}" for m in run.uncovered),
            "",
        ]
    score = run.mutation_score
    score_str = "n/a" if score is None else f"{score * 100:.1f}%"
    lines += [
        "Results",
        "",
        f"Mutation score: {score_str}",
        f"  killed:   {run.killed}",
        f"  timeout:  {run.timeouts}  (counted as killed)",
        f"  survived: {run.survived}",
        f"  ignored:  {run.ignored}  (suppressed, excluded from score)",
        f"  invalid:  {run.invalid}",
        f"  error:    {run.errors}",
    ]
    lines += _budget_lines(run)
    lines += _time_lines(run)
    if run.coverage_unknown:
        lines.append(f"  no coverage: not reported, {run.coverage_unknown}")
    elif run.coverage_analysis or run.no_coverage:
        lines.append(f"  no coverage: {run.no_coverage}  (no test reaches it, scored as survived)")
    if run.coverage_analysis:
        lines += _selection_lines(run)
        lines += _self_check_lines(run)
    lines += _slowest_file_lines(run)
    return "\n".join(lines)


#: How many invalid mutants a summary lists before it counts the rest. A JSON report (`--json`)
#: lists them all.
_INVALID_SHOWN = 10


def _invalid_outcomes(run: MutationRun) -> list[MutantOutcome]:
    return [o for o in run.outcomes if o.verdict is Verdict.INVALID]


def _more_invalid_line(rest: int) -> str:
    """The line that counts the invalid mutants a summary does not list."""
    mutants = "mutants" if rest > 1 else "mutant"
    return f"and {rest} more invalid {mutants} (run with --json to list them all)"


def _code_span(text: str) -> str:
    """`text` as one Markdown code span on one line, whatever it holds: a fence longer than any run
    of backticks inside it, padded when the text starts or ends with a backtick. `<`, `|` and the
    rest are inert inside a code span."""
    # One pass over each whitespace run: `\s*[\r\n]\s*` retried from every space of a long run.
    text = re.sub(r"\s+", lambda run: " " if re.search("[\r\n]", run[0]) else run[0], text)
    fence = "`" * (max((len(run) for run in re.findall("`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _mutant_item(m: Mutant) -> str:
    """A mutant's list item in the job summary. The file location and the change are each one code
    span, whatever backticks they hold."""
    return f"- {_code_span(_location(m))} · {m.operator_id} · {_code_span(m.describe_change())}"


def _invalid_lines(run: MutationRun) -> list[str]:
    """Each invalid mutant's location, change and the reason it never ran, like the survivors. A
    mutant can be invalid by design (a deleted statement left a variable unused, and the project
    treats that warning as an error), so this says which ones and why, not only how many."""
    invalid = _invalid_outcomes(run)
    if not invalid:
        return []
    lines = [f"Invalid ({len(invalid)}): these never ran, so no test judged them.", ""]
    for o in invalid[:_INVALID_SHOWN]:
        m = o.mutant
        lines.append(f"  {_location(m)}  {m.operator_id}  {m.describe_change()}")
        if o.error:
            lines.append(f"    {o.error}")
    rest = len(invalid) - _INVALID_SHOWN
    if rest > 0:
        lines.append(f"  {_more_invalid_line(rest)}")
    return [*lines, ""]


def _error_items(run: MutationRun) -> tuple[list[tuple[Mutant, str]], str | None]:
    """The errored mutants a summary lists, each with the first line of its reason (the rest can be
    a long log), and the line that counts the others."""
    errored = [o for o in run.outcomes if o.verdict is Verdict.ERROR]
    items = [
        (o.mutant, next(iter((o.error or "").strip().splitlines()), ""))
        for o in errored[:_INVALID_SHOWN]
    ]
    rest = len(errored) - _INVALID_SHOWN
    if rest <= 0:
        return items, None
    mutants = "mutants" if rest > 1 else "mutant"
    return items, f"and {rest} more errored {mutants} (run with --json to list them all)"


#: What both summaries say about errored mutants.
_ERROR_WHY = "no test judged these, and they are not in the score."


def _error_lines(run: MutationRun) -> list[str]:
    """Each errored mutant's location, change and reason, listed as invalid ones are."""
    items, more = _error_items(run)
    if not items:
        return []
    lines = [f"Errors ({run.errors}): {_ERROR_WHY}", ""]
    for m, why in items:
        lines.append(f"  {_location(m)}  {m.operator_id}  {m.describe_change()}")
        if why:
            lines.append(f"    {why}")
    if more is not None:
        lines.append(f"  {more}")
    return [*lines, ""]


#: How many order-coupled sets of test files the summary names before it stops and counts the rest.
#: A handful is enough to start on; a run where every set is coupled has one problem, not fifty.
_NAMED_COUPLED_SETS = 3


def _budget_lines(run: MutationRun) -> list[str]:
    """What the per-mutant time budget did, when it did anything worth saying.

    Three facts, all about trust rather than about the score. A **reprieved** mutant ran
    past its first budget and then finished under the larger confirmation budget: it was never
    hanging, and a run that took the first budget's word for it would have recorded a kill that
    was not one. A **confirmed** timeout is the opposite: a hang that a second, much longer run
    agreed was a hang.

    Nothing is printed when neither happened, so a run with no timeouts stays as quiet as it
    always was. But a run that *had* timeouts always says how many of them were checked, including
    when the answer is none, because "no timeout was confirmed" is a real limit on what the tally
    above means and silence would read as confirmation. A mutant stopped for its **memory** gets a
    line too, or its reader would look for a time limit it never reached.
    """
    lines: list[str] = []
    if run.reprieved:
        lines.append(
            f"  reprieved: {run.reprieved}  (ran past the first budget, then finished: not hangs)"
        )
    if run.timeouts:
        checked = run.confirmed_timeouts
        how = "confirmed by a second, longer run" if checked else "not confirmed by a second run"
        lines.append(f"  of the timeouts, {checked} {how}")
    over_memory = run.stopped_for_memory
    if over_memory:
        lines.append(f"  of the timeouts, {over_memory} stopped for using too much memory")
    return lines


def _percentile(sorted_secs: list[float], share: float) -> float:
    """The nearest-rank percentile of an ascending, non-empty list."""
    rank = max(1, math.ceil(share * len(sorted_secs)))
    return sorted_secs[rank - 1]


def _time_lines(run: MutationRun) -> list[str]:
    """How long one mutant took, split by verdict, for each verdict that has timed mutants.

    Median and 90th percentile, because the question a reader asks is whether a kill costs much
    less than a survivor, and a mean would let one long hang answer it. A resumed mutant has no
    time of its own in this run, so it is left out and a fully resumed run prints nothing.
    """
    lines: list[str] = []
    for verdict in (Verdict.KILLED, Verdict.SURVIVED, Verdict.TIMEOUT):
        secs = sorted(run.elapsed_by_verdict(verdict))
        if secs:
            lines.append(
                f"  time per {verdict.value} mutant: median {statistics.median(secs):.2f}s, "
                f"90th percentile {_percentile(secs, 0.9):.2f}s  ({len(secs)} timed)"
            )
    return lines


#: How many test files the slowest-files report names before it counts the rest. A handful is the
#: list a reader can act on, and the long tail of cheap files is not.
_SLOWEST_FILES_SHOWN = 5


def _slowest_file_lines(run: MutationRun) -> list[str]:
    """Which test files cost the run the most, so a reader knows which tests make it slow.

    A mutant's cost is the baseline time of the files it ran, and a file's cost is that time times
    the mutants that ran it (`MutationRun.file_costs`). With selection off every tested mutant runs
    the whole suite, so this is each file's time times the run's mutant count and ranks the files
    by their own time; under ``--coverage-analysis per-file`` it also follows which mutants each
    file was chosen for. The block says it is an estimate, because it leaves out the whole-suite
    re-runs the self-check and an order-coupled kill add.

    Nothing is printed for a run that tested no mutant, since there is nothing to have cost
    anything. A run that did test mutants but has no per-file times says so on one line rather than
    printing nothing: the command runner never reports any, and a report that goes quiet there reads
    like a run with no slow files. Console only, like the per-verdict time lines, since the job
    summary carries no timings.
    """
    if not run.ran:
        return []
    if not run.file_costs_available:
        return [
            "",
            "Slowest test files: unavailable, the baseline's report gave no per-file test times "
            "(the command runner never reports any).",
        ]
    costs = run.file_costs
    if not costs:
        # The report has times, but none for a file any mutant ran: selection and the report
        # spell the files differently, so there is nothing to rank.
        return [
            "",
            "Slowest test files: unavailable, the baseline's report names the test files "
            "differently from selection, so none could be timed.",
        ]
    total = sum(secs * count for _, secs, count in costs)
    # When some chosen files have no time, the ranked files are only part of the cost, so the
    # header says so and no share is printed: shares of a part would add up to 100% of a whole
    # the run never measured.
    partial = run.untimed_files > 0
    kind = "a partial estimate" if partial else "an estimate"
    lines = ["", f"Slowest test files (baseline time x mutants that ran the file, {kind}):"]
    for rank, (name, secs, count) in enumerate(costs[:_SLOWEST_FILES_SHOWN], start=1):
        share = secs * count / total if total else 0.0
        unit = "mutant" if count == 1 else "mutants"
        row = f"  {rank}. {name}: {secs:.2f}s x {count} {unit} = {_format_duration(secs * count)}"
        lines.append(row if partial else f"{row}  ({share * 100:.1f}% of the estimate)")
    rest = len(costs) - _SLOWEST_FILES_SHOWN
    if rest > 0:
        lines.append(f"  and {rest} more test file{'s' if rest > 1 else ''}")
    if run.untimed_files:
        one = run.untimed_files == 1
        files = "test file" if one else "test files"
        verb, them, they = ("has", "it", "it is") if one else ("have", "them", "they are")
        lines.append(
            f"  {run.untimed_files} {files} selection chose {verb} no time in the baseline's "
            f"report, which names {them} differently, so {they} not ranked."
        )
    return lines


def _selection_lines(run: MutationRun) -> list[str]:
    """How much of the suite the run actually ran, or nothing when it ran all of it every time.

    Printed as a saving, because that is the question selection exists to answer and the one number
    a reader cannot work out from the verdict counts. Mutants that ran the whole suite are in the
    average, so this is the run's real share and not the share on its best mutants. The
    order-coupled count sits here rather than beside the kills on purpose: those mutants were not
    killed by the tests that appeared to kill them.
    """
    if not run.test_files:
        return []
    share = run.selected_share
    files = "test file" if run.test_files == 1 else "test files"
    lines = [
        f"  selected: {run.selected} of {len(run.ran)} mutants ran only the test "
        f"files chosen for them (the suite has {run.test_files} {files})"
    ]
    if share is not None:
        lines.append(f"  test files run: {share * 100:.1f}% of the suite per mutant, on average")
    if run.order_dependent:
        lines.append(
            f"  order-dependent lines: {run.order_dependent}  (reached by different test files "
            "in the two marker passes, so every test ran for them)"
        )
    if run.order_coupled:
        lines.append(
            f"  order-coupled kills: {run.order_coupled}  (the chosen test files do not pass "
            "unmutated either, so the whole suite decided instead)"
        )
        # Name them. The fix is to those test files, which only pass when something else runs
        # first, and a count alone leaves a reader with nowhere to start.
        for coupled in run.order_coupled_sets[:_NAMED_COUPLED_SETS]:
            lines.append(f"    these do not pass on their own: {', '.join(coupled)}")
        rest = len(run.order_coupled_sets) - _NAMED_COUPLED_SETS
        if rest > 0:
            lines.append(f"    and {rest} more such set{'s' if rest > 1 else ''}")
    return lines


def _location(mutant: Mutant) -> str:
    """``path:line:column``, POSIX-normalized like every other path this report prints."""
    return f"{Path(mutant.path).as_posix()}:{mutant.span.line}:{mutant.span.column}"


def _self_check_lines(run: MutationRun) -> list[str]:
    """How many mutants the self-check re-ran against the whole suite, one line per kind.

    Always printed when coverage analysis was on, zero included, so an empty check is visible
    rather than silent: a check that compared nothing looks exactly like one that found nothing
    wrong. A disagreement never reaches these lines, because it stops the run instead.
    """
    lines = []
    if run.no_coverage:
        lines.append(
            f"Coverage self-check: re-ran {run.no_coverage_checked} of the {run.no_coverage} "
            "no-coverage mutants against the whole suite, and every one survived there, as the "
            "map said."
        )
    if run.selected:
        lines.append(
            f"Coverage self-check: re-ran {run.selection_checked} of the {run.selected} mutants "
            "that ran only some test files against the whole suite, and every one got the same "
            "verdict there."
        )
    if not lines:
        return [
            "Coverage self-check: compared 0 mutants, because nothing was decided from the "
            "coverage map."
        ]
    return lines


def unreached_survivors_pointer(run: MutationRun) -> str | None:
    """The one line a run's summary ends its survivors with when coverage analysis was off or
    could not tell, or ``None`` when it does not apply (docs/decisions/0018, the improvement it left
    unbuilt).

    With the analysis off, a mutant on a line no test reaches is reported as a survivor, so some
    survivors may need a first test rather than a sharper assertion, and nothing in the run says
    which. ``--coverage-analysis all`` names those apart. It is a pointer, not a measurement: it
    does not say how many. Both settings that turn the analysis on (`all` and `per-file`) report
    the unreached lines as `no coverage`, so neither needs it, unless the marker run could not tell
    (`MutationRun.coverage_unknown`). Then the line says why, and points at no setting. The test for
    "on" is the one the summary's no-coverage count uses, so a run whose flag was dropped but which
    holds no-coverage mutants is treated as on. One function serves the console
    summary and the Markdown job summary, so the two cannot word it differently."""
    if run.survivors and run.coverage_unknown:
        return (
            "Some of these survivors may be lines no test reaches. "
            f"This run could not tell the two apart: {run.coverage_unknown}."
        )
    # Known-failing tests mean --allow-failing-tests, which refuses the setting named below.
    if not run.survivors or run.coverage_analysis or run.no_coverage or run.known_failing:
        return None
    return (
        "Some of these survivors may be lines no test reaches. "
        "`--coverage-analysis all` tells the two apart."
    )


def _assert_survivor_note(on_asserts: int, survivors: int) -> str | None:
    """A one-line count of how many survivors sit inside an `assert`, or ``None`` when none do.

    Each such survivor already explains itself, but the *proportion* is the thing a reader can only
    see in aggregate — and it is what a score means. Defensive code can put most of a file's
    survivors on assert lines, and none of those are gaps anyone can close, so a healthy-looking
    percentage over a report with nothing actionable in it is exactly the reading to head off. This
    counts and links; it never hides a mutant or moves the score."""
    if not on_asserts:
        return None
    return (
        f"note: {on_asserts} of {survivors} survivors sit inside an assert, which no in-process "
        f"test can kill.\n  They are legitimate survivors, not gaps: {doc_url(ASSERT_SECTION)}"
    )


def _change_note(mutant: Mutant) -> str:
    """A plain-language, one-line rendering of what this survivor changed — the Markdown peer of the
    caret note `render_survivor` draws. The phrasing itself is `htmlreport.change_note`, shared so
    the Markdown summary and the HTML report can't describe the same mutant two different ways;
    only the code spans around the tokens are Markdown's own."""
    return change_note(
        mutant.operator_id,
        _code_span(mutant.original),
        _code_span(mutant.replacement) if mutant.replacement else "",
    )


def _survivor_markdown(mutant: Mutant, source_lines: list[str] | None, left_out: bool) -> list[str]:
    """One survivor as Markdown lines: a heading (``path:line`` + operator), the source line in a
    fenced block with a plain note of the change, then the gap and the risk+start narrative, and the
    stable per-operator docs link. This is `render_survivor`'s content rendered as Markdown instead
    of box-drawing; the code slot drops out gracefully when the source is unreadable. The narrative
    is `survivor_report_fields` — the exact copy the console block and the JSON report carry, so
    the three surfaces can never drift (including its assert handling: an assert survivor gets the
    assert explanation and the assert link here too, exactly as it does on the console).

    That parity covers the path too: the heading renders `.as_posix()`, like the console block and
    the report's `files` keys, so a Windows run's job summary cannot disagree with the other two
    surfaces about the same survivor's path."""
    line_no = mutant.span.line
    src = None
    if source_lines is not None and 1 <= line_no <= len(source_lines):
        src = source_lines[line_no - 1]
    gap, risk_start = survivor_report_fields(mutant, source_lines)
    location = _code_span(f"{Path(mutant.path).as_posix()}:{line_no}")
    out = [f"#### {location} · {mutant.operator_id}", ""]
    if src is not None:
        out += [
            "```gdscript",
            src.expandtabs(4),
            "```",
            "",
            f"{_change_note(mutant)}: {passed_note(left_out)}.",
            "",
        ]
    anchor = reference_section(mutant, source_lines)
    label = _REFERENCE_LABEL.get(anchor, f"the `{mutant.operator_id}` operator")
    out += [
        f"**The gap.** {gap}",
        "",
        "**Why it matters, and where to start.**",
        "",
        risk_start,
        "",
        f"[Explain {label}]({doc_url(anchor)})",
        "",
    ]
    return out


#: How many survivors the job summary of a ``--since`` run shows for each changed file, so a large
#: diff does not flood the review. A dial, not a measured limit: a published study of one company's
#: changes reports a median of 7 mutants per changelist (arXiv 2102.11378), which is a count per
#: change and not a cap, and 7 is borrowed from it as a starting point. Only the summary is
#: trimmed. Generation, the score, the console summary and the JSON and HTML reports are not.
STEP_SUMMARY_SURVIVORS_PER_CHANGED_FILE = 7


def job_summary_markdown(
    run: MutationRun, note: str | None = None, max_per_file: int | None = None
) -> str:
    """Render `run` as GitHub-flavored Markdown for the Actions job summary
    (``$GITHUB_STEP_SUMMARY``): the score, the per-verdict tally, and — gdmutant's differentiator —
    each survivor's gap/risk/start *explanation*, not just its location. No established mutation
    tool surfaces the explanations in a GitHub view; this puts them right in the CI run, where
    reviewers look (the HTML artifact goes unclicked). Ends with a trailing newline so it appends
    cleanly to the summary file. `note`, when given, is a line under the heading that qualifies
    the result (a ``--shard`` run's score covers one slice of the mutants). `max_per_file`, when
    given, shows at most that many survivors from each file, in run order, and ends with a line
    counting the rest across all files. The heading, the score and the tally still cover every
    survivor."""
    score = run.mutation_score
    score_str = "n/a" if score is None else f"{score * 100:.1f}%"
    out = [
        "## gdmutant: mutation report",
        "",
        *([note, ""] if note is not None else []),
        f"**Mutation score: {score_str}**",
        "",
        f"{run.killed} killed · {run.timeouts} timeout · **{run.survived} survived** · "
        f"{run.ignored} ignored · {run.invalid} invalid · {run.errors} error"
        + (
            f" · **{run.no_coverage} no coverage**"
            if (run.coverage_analysis or run.no_coverage) and not run.coverage_unknown
            else ""
        ),
        "",
    ]
    if run.coverage_unknown:
        out += [f"No coverage: not reported, {run.coverage_unknown}.", ""]
    if run.uncovered:
        out += [
            f"### No coverage ({len(run.uncovered)})",
            "",
            "No test reaches these lines, so start with a test that runs them:",
            "",
            *(_mutant_item(m) for m in run.uncovered),
            "",
        ]
    out += _left_out_markdown(run)
    out += _invalid_markdown(run)
    out += _error_markdown(run)
    if not run.survivors:
        if not run.outcomes:
            out.append("This run had no mutants to test.")
        elif run.errors:
            out.append("No surviving mutants, but some ended as errors, so no test judged those.")
        elif not run.detected and run.no_coverage:
            out.append("Your tests caught no mutant: no test reaches the lines listed above.")
        elif not run.detected:
            out.append("No test judged any mutant, so this run says nothing about your tests.")
        else:
            out.append("No surviving mutants. Every mutant your tests could catch, they caught.")
        return "\n".join(out) + "\n"
    out += [
        f"### Surviving mutants ({len(run.survivors)})",
        "",
        "Each is a line a bug could live on that no test catches. gdmutant explains the gap, "
        "not just the location:",
        "",
    ]
    source_cache: dict[str, list[str] | None] = {}
    shown = _first_per_file(run.survivors, max_per_file)
    for mutant in shown:
        if mutant.path not in source_cache:
            source_cache[mutant.path] = _read_source_lines(mutant.path)
        out += _survivor_markdown(mutant, source_cache[mutant.path], bool(run.known_failing))
    hidden = len(run.survivors) - len(shown)
    if hidden:
        out.append(f"+{hidden} more survivor{'s' if hidden > 1 else ''} not shown")
    pointer = unreached_survivors_pointer(run)
    if pointer is not None:
        # After the count of what was left out: the count closes the list, the pointer speaks of
        # all the survivors, so it comes last, set off by a blank line.
        out += ["", pointer, ""] if hidden else [pointer, ""]
    return "\n".join(out) + "\n"


def _left_out_markdown(run: MutationRun) -> list[str]:
    """The job summary's list of tests that failed before any mutation, worded and capped like the
    console's, with the same warning when most tests are left out."""
    if not run.known_failing:
        return []
    out = [
        f"### Known failing tests ({len(run.known_failing)})",
        "",
        _LEFT_OUT_WHY,
        "",
        *(f"- {_code_span(' :: '.join(t))}" for t in run.known_failing[:_LEFT_OUT_SHOWN]),
        "",
    ]
    if (more := len(run.known_failing) - _LEFT_OUT_SHOWN) > 0:
        out += [f"And {more} more. A --json or --html report lists them all.", ""]
    few = mostly_left_out(len(run.known_failing), run.known_passing)
    return out if few is None else [*out, few, ""]


def _invalid_markdown(run: MutationRun) -> list[str]:
    """The job summary's list of invalid mutants, capped like the console's: each one's location and
    change, then the reason it never ran in a code span (the reason is Godot's own text)."""
    invalid = _invalid_outcomes(run)
    if not invalid:
        return []
    out = [
        f"### Invalid ({len(invalid)})",
        "",
        "These never ran, so no test judged them:",
        "",
    ]
    for o in invalid[:_INVALID_SHOWN]:
        m = o.mutant
        out.append(_mutant_item(m))
        if o.error:
            out.append(f"  {_code_span(o.error)}")
    rest = len(invalid) - _INVALID_SHOWN
    if rest > 0:
        # A blank line first: right after a list item the line would read as part of that item.
        out += ["", _more_invalid_line(rest)]
    return [*out, ""]


def _error_markdown(run: MutationRun) -> list[str]:
    """The job summary's list of errored mutants, like `_invalid_markdown`'s."""
    items, more = _error_items(run)
    if not items:
        return []
    out = [f"### Errors ({run.errors})", "", _ERROR_WHY[0].upper() + _ERROR_WHY[1:], ""]
    for m, why in items:
        out.append(_mutant_item(m))
        if why:
            out.append(f"  {_code_span(why)}")
    if more is not None:
        out += ["", more]
    return [*out, ""]


def _first_per_file(survivors: tuple[Mutant, ...], limit: int | None) -> list[Mutant]:
    """`survivors` with each file cut to its first `limit`, order kept; all of them for ``None``.
    A file's own count decides, so one noisy file cannot use up another file's share."""
    if limit is None:
        return list(survivors)
    seen: Counter[str] = Counter()
    kept = []
    for mutant in survivors:
        seen[mutant.path] += 1
        if seen[mutant.path] <= limit:
            kept.append(mutant)
    return kept


def _read_source_lines(path: str) -> list[str] | None:
    """The source file's lines for the survivor's code/caret context, or ``None`` if unreadable.

    Files are restored to their original source by the time the summary is rendered, so this reads
    the real line the mutant sat on. A survivor whose file has since moved still gets its
    narrative — only the code + caret + enclosing-function slots are dropped.

    Split on literal ``\\n`` only (`_file_entry`'s split, and `engine.spans._NEWLINE`'s), not
    ``str.splitlines()``: the latter also breaks on vertical tab, form feed, ``\\x1c``-``\\x1e``,
    NEL, and U+2028/U+2029, which desyncs this list's line numbers from the parser's whenever any
    of those appear earlier in the file."""
    try:
        return Path(path).read_text(encoding="utf-8-sig").split("\n")
    except OSError:
        return None
