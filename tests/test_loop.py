"""Tests for the mutation-run loop (no Godot — fake runners drive killed/survived)."""

import inspect
import io
import itertools
import os
import queue
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import FrozenInstanceError, dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import (
    HELD,
    MarkerRunner,
    hold_files,
    left_behind,
    releases_nothing,
    returns_in_time,
    shares_nothing,
)

import gdmutant.engine.loop as loop_mod
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.engine.adapter import Adapter
from gdmutant.engine.loop import (
    _ISOLATED_BASELINE_NOTE,
    BaselineFailed,
    MutantPlan,
    ProgressStyle,
    SourceOutsideProject,
    SourceWriteFailed,
    TimeBudget,
    Verdict,
    _baseline_budget,
    _baseline_needs_isolation,
    _budget_note,
    _byte_order_mark,
    _evaluate,
    _Evaluation,
    _FileCoverage,
    _format_duration,
    _line_endings,
    _load_average_allows_more_workers,
    _plain_beat_every,
    _Progress,
    _progress_plan,
    _RunCoverage,
    _Trust,
    _wait_for_load_capacity,
    _with_endings,
    _write_source,
)
from gdmutant.engine.loop import run as _run
from gdmutant.engine.loop import run_paths as _run_paths
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG, TableOperator
from gdmutant.engine.runner import (
    CompileFailed,
    ReportedSuite,
    SuiteOverMemory,
    SuiteResult,
    SuiteTimeout,
    parse_junit_xml,
)
from gdmutant.engine.spans import Span


# These tests drive the engine with fake runners against real GDScript, so they inject the real
# GDScript adapter once here (NF-3) rather than threading it through every call.
def run(*args, **kwargs):  # type: ignore[no-untyped-def]
    return _run(*args, adapter=ADAPTER, **kwargs)


def run_paths(*args, **kwargs):  # type: ignore[no-untyped-def]
    return _run_paths(*args, adapter=ADAPTER, **kwargs)


@dataclass
class RaiseAfterBaselineRunner:
    """Passes the baseline (first call), then raises — to test the ERROR verdict + restore."""

    calls: int = 0

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.calls += 1
        if self.calls == 1:
            return SuiteResult(tests=1, failures=0, errors=0)
        raise RuntimeError("runner boom")


@dataclass
class ScriptedRunner:
    """Returns or raises per call, from a fixed script — for exercising mid-run failures."""

    script: list[SuiteResult | Exception]
    calls: int = 0

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        item = self.script[self.calls]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        return item


@dataclass
class ProjectDirRecordingRunner:
    """Records every project_dir it is handed (all-pass, so all mutants survive)."""

    seen: list[str] = field(default_factory=list)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.seen.append(project_dir)
        return SuiteResult(tests=1, failures=0, errors=0)


@dataclass
class TimeoutRecordingRunner:
    """Records the timeout handed to each run() call (baseline, then one per mutant); all-pass."""

    seen: list[float | None] = field(default_factory=list)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.seen.append(timeout)
        return SuiteResult(tests=1, failures=0, errors=0)


@dataclass
class PreparingRunner:
    """A `Preparable` runner over a fake clock: `prepare` and `run` each advance `clock` by a fixed
    cost, and every handed-in timeout is recorded — so a test can prove prepare's cost is excluded
    from the baseline wall-clock that derives per-mutant timeouts."""

    clock: list[float]
    prepare_cost: float
    suite_cost: float
    log: list[str] = field(default_factory=list)
    prepared_with: list[str] = field(default_factory=list)
    seen_timeouts: list[float | None] = field(default_factory=list)

    def prepare(self, project_dir: str) -> None:
        self.log.append("prepare")
        self.prepared_with.append(project_dir)
        self.clock[0] += self.prepare_cost

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.log.append("run")
        self.seen_timeouts.append(timeout)
        self.clock[0] += self.suite_cost
        return SuiteResult(tests=1, failures=0, errors=0)


def _write(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_prepare_runs_before_baseline_and_its_cost_is_excluded_from_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Preparable runner's one-time setup (e.g. a Godot import scan) must run BEFORE the baseline
    # clock starts, so its cost never inflates the derived per-mutant timeout or the ETA.
    # A slow prepare (5s) + a fast suite (0.05s): every mutant's timeout must be derived from the
    # 0.05s suite alone (→ the 10s floor), NOT 5.05s (→ 50.5s).
    from gdmutant.engine import loop as loop_mod

    clock = [0.0]
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: clock[0])
    runner = PreparingRunner(clock=clock, prepare_cost=5.0, suite_cost=0.05)
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    messages: list[str] = []

    run(str(tmp_path), path, src, runner, progress=messages.append)

    assert runner.log[0] == "prepare"  # prepare precedes the first (baseline) run
    assert runner.log.count("prepare") == 1  # once, not per mutant
    assert runner.prepared_with == [str(tmp_path)]  # handed the real project dir, not None
    # The notice names the cost, not just the step: this is the Godot asset import, which on a
    # cold checkout runs for minutes with nothing on screen and gets read as a hang.
    assert "preparing the project (one-time; on a fresh checkout this can take minutes)" in messages
    # baseline_secs = suite_cost only (prepare excluded); mutant timeouts derive from it.
    mutant_timeouts = runner.seen_timeouts[1:]
    assert mutant_timeouts, "the source should produce at least one runnable mutant"
    # This runner's result names no test suites, so nothing says how much of the baseline was
    # tests and the whole wall-clock is multiplied, exactly as it was before the decomposition.
    assert all(t == TimeBudget(overhead=0.05).first() for t in mutant_timeouts)
    assert all(t != TimeBudget(overhead=5.05).first() for t in mutant_timeouts)  # prepare left out


def test_prepare_failure_becomes_baseline_failed(tmp_path: Path) -> None:
    # A runner that can't even prepare (e.g. Godot missing during the import scan) is a setup error,
    # surfaced as BaselineFailed — not a raw exception. Called with no progress callback, so this
    # also covers the prepare path when progress is None.
    @dataclass
    class FailPrepareRunner:
        def prepare(self, project_dir: str) -> None:
            raise RuntimeError("import boom")

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            return SuiteResult(tests=1, failures=0, errors=0)  # never reached

    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    with pytest.raises(BaselineFailed, match="could not prepare"):
        run(str(tmp_path), path, src, FailPrepareRunner())


def test_killed_survived_and_score(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"
    path = _write(tmp_path, "f.gd", src)
    # The "test" only catches the mutation that yields ">=", i.e. the '>' -> '>=' comparison mutant.
    result = run(str(tmp_path), path, src, MarkerRunner(target=path, kill_marker=">="))

    assert (result.killed, result.survived, result.invalid) == (1, 2, 0)
    assert result.mutation_score == pytest.approx(1 / 3)
    (killed,) = [o.mutant for o in result.outcomes if o.verdict is Verdict.KILLED]
    assert (killed.original, killed.replacement) == (">", ">=")
    # Ordered, not a set: survivors are reported in the order mutants were generated (NF-1), which
    # the report's mutant ids and the console survivor list both depend on.
    assert [(m.original, m.replacement) for m in result.survivors] == [("and", "or"), ("<", "<=")]
    assert all(m.path == path for m in result.survivors)  # the real path flows to each mutant
    assert Path(path).read_text(encoding="utf-8") == src  # restored


def test_invalid_mutant_is_nf5_classified(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    bad = TableOperator("bad", {">": ("))",)})  # produces unparseable GDScript
    result = run(str(tmp_path), path, src, MarkerRunner(path, "ZZZ"), catalog=(bad,))

    assert [o.verdict for o in result.outcomes] == [Verdict.INVALID]
    invalid = result.outcomes[0].mutant  # the outcome carries the real mutant, not a placeholder
    assert (invalid.original, invalid.replacement) == (">", "))")
    assert (result.killed, result.survived, result.invalid) == (0, 0, 1)
    assert result.mutation_score is None  # no killable mutants
    assert Path(path).read_text(encoding="utf-8") == src  # invalid short-circuits before any write


def test_invalid_mutant_does_not_stop_later_mutants(tmp_path: Path) -> None:
    # An invalid mutant must `continue` to the next mutant, not `break` the whole pass: the '>'
    # mutates to unparseable "))" (invalid), but the later '5' -> '6' mutant must still be run.
    src = "func f(a) -> bool:\n\treturn a > 5\n"
    path = _write(tmp_path, "f.gd", src)
    catalog = (TableOperator("x", {">": ("))",), "5": ("6",)}),)
    result = run(str(tmp_path), path, src, MarkerRunner(path, "ZZZ"), catalog=catalog)
    assert [o.verdict for o in result.outcomes] == [Verdict.INVALID, Verdict.SURVIVED]
    assert {(o.mutant.original, o.mutant.replacement) for o in result.outcomes} == {
        (">", "))"),
        ("5", "6"),
    }


def test_runner_receives_the_real_project_dir_for_every_call(tmp_path: Path) -> None:
    # Both the baseline and each mutant run must be handed the real project_dir — never a
    # placeholder — so a mutant that passes None through is caught.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    runner = ProjectDirRecordingRunner()
    run(str(tmp_path), path, src, runner)
    assert len(runner.seen) >= 2  # baseline + at least one mutant
    assert all(seen == str(tmp_path) for seen in runner.seen)


def test_baseline_failure_raises(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    # The marker is present in the ORIGINAL source, so the unmutated baseline "fails". `$`-anchored
    # on the project-dir repr: with no runner detail the message ends cleanly at the quote (catches
    # a mutant that appends junk in the empty-detail branch).
    with pytest.raises(BaselineFailed, match=r"the unmutated test suite failed for '.+'$"):
        run(str(tmp_path), path, src, MarkerRunner(target=path, kill_marker=">"))
    assert Path(path).read_text(encoding="utf-8") == src


def test_baseline_failure_message_includes_suite_detail(tmp_path: Path) -> None:
    # When the baseline fails, any runner-supplied `detail` (e.g. a failing command's output) is
    # surfaced in the BaselineFailed message so a first run that can't go green is debuggable.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)

    @dataclass
    class DetailRunner:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            return SuiteResult(tests=1, failures=1, errors=0, detail="harness said: boom")

    with pytest.raises(BaselineFailed, match=r"boom"):
        run(str(tmp_path), path, src, DetailRunner())


@pytest.mark.parametrize("detail", ["", "boom"])
def test_baseline_failure_names_the_failing_test_files(tmp_path: Path, detail: str) -> None:
    # A runner with a report knows which files failed, so the message says so: each file once, the
    # passing ones left out, and a long list cut short. A runner's own words come instead of it.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    suites = [ReportedSuite("ok", tests=1, file="res://test/ok.gd")]
    for number in range(12):
        file = f"res://test/t{number:02}.gd"
        suites += [ReportedSuite(f"t{number}", tests=1, failures=1, file=file)] * 2

    @dataclass
    class ReportingRunner:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            return SuiteResult(tests=25, failures=24, errors=0, suites=tuple(suites), detail=detail)

    with pytest.raises(BaselineFailed) as caught:
        run(str(tmp_path), path, src, ReportingRunner())
    shown = ", ".join(f"res://test/t{number:02}.gd" for number in range(10))
    named = f". Failing test files in its report: {shown} and 2 more."
    assert str(caught.value) == (
        f"the unmutated test suite failed for {str(tmp_path)!r}"
        f"{':' + chr(10) + detail if detail else named}"
    )


def test_a_zero_test_baseline_is_refused(tmp_path: Path) -> None:
    # SuiteResult(0, 0, 0).failed is False, so a baseline that ran NOTHING reads exactly like one
    # that passed — and then every mutant survives, producing a whole report of false survivors with
    # no error anywhere. The quietest way this tool can lie, and reachable from a typo in --tests.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    # Pinned the way its sibling `test_baseline_failure_raises` pins the red-baseline message: the
    # whole opening clause including the project-dir repr, not just the distinctive words. Matching
    # on "reported 0 tests" alone left the prefix untested, so a mutant that stopped naming *which*
    # project failed survived (caught by the line-scoped mutation run for this change).
    with pytest.raises(
        BaselineFailed, match=r"the unmutated \(baseline\) test suite for '.+' reported 0 tests"
    ):
        run(str(tmp_path), path, src, ScriptedRunner([SuiteResult(tests=0, failures=0, errors=0)]))
    assert Path(path).read_text(encoding="utf-8") == src


def test_a_baseline_whose_tests_were_all_skipped_is_refused(tmp_path: Path) -> None:
    # Such a suite reports no failure, so without this every mutant came back as a survivor.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    runner = ScriptedRunner([SuiteResult(tests=4, failures=0, errors=0, skipped=4)])
    with pytest.raises(BaselineFailed) as refused:
        run(str(tmp_path), path, src, runner)
    assert str(refused.value) == (
        f"every test in the unmutated (baseline) suite for {str(tmp_path)!r} was skipped. Nothing "
        "was checked, so every mutant would come back SURVIVED. Tests that need a window often "
        "skip themselves when there is none, so point gdmutant at tests that run without one."
    )


def test_an_all_skipped_baseline_in_an_isolated_copy_says_it_ran_in_one(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    runner = ScriptedRunner([SuiteResult(tests=4, failures=0, errors=0, skipped=4)])
    with pytest.raises(BaselineFailed) as refused:
        run(str(tmp_path), path, src, runner, jobs=2)
    assert str(refused.value).endswith("that run without one." + _ISOLATED_BASELINE_NOTE)


def test_one_test_that_was_not_skipped_makes_a_baseline(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    baseline = SuiteResult(tests=4, failures=0, errors=0, skipped=3)
    assert baseline.skipped_after_asserting is False
    killed = SuiteResult(tests=4, failures=1, errors=0, skipped=3)
    result = run(str(tmp_path), path, src, ScriptedRunner([baseline, killed]))
    assert result.killed == 1


def _gut_report(*cases: str, skipped: int) -> SuiteResult:
    body = "".join(f'<testcase name="t{index}" {case}' for index, case in enumerate(cases))
    return parse_junit_xml(
        f'<testsuites><testsuite name="s" tests="{len(cases)}" failures="0" skipped="{skipped}">'
        f"{body}</testsuite></testsuites>"
    )


@pytest.mark.parametrize(
    ("baseline", "accepted"),
    [
        # GUT counts each call to `pending()`, so one test with three rows adds three.
        (_gut_report('assertions="0"><skipped/></testcase>', "/>", skipped=3), True),
        (
            _gut_report(
                'assertions="2"><skipped/></testcase>', "><skipped/></testcase>", skipped=2
            ),
            True,
        ),
        (_gut_report('assertions="0"><skipped/></testcase>', skipped=1), False),
        (_gut_report("><skipped/></testcase>", "><skipped/></testcase>", skipped=0), False),
    ],
    ids=["skips-counted-per-call", "asserted-before-skipping", "gut", "no-assertion-count"],
)
def test_a_baseline_is_judged_by_its_test_cases(
    tmp_path: Path, baseline: SuiteResult, accepted: bool
) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    killed = SuiteResult(tests=2, failures=1, errors=0)
    refused = nullcontext() if accepted else pytest.raises(BaselineFailed, match="was skipped")
    with refused:
        assert run(str(tmp_path), path, src, ScriptedRunner([baseline, killed])).killed == 1


def test_the_zero_test_baseline_guard_is_language_neutral(tmp_path: Path) -> None:
    # It lives in the engine (NF-3), so its message must describe the CONDITION and never a
    # framework: naming GdUnit4/GUT/-gdir here would be a GDScript assumption in engine/, and the
    # check exists precisely because it must cover every runner, including ones not written yet.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    with pytest.raises(BaselineFailed) as excinfo:
        run(str(tmp_path), path, src, ScriptedRunner([SuiteResult(tests=0, failures=0, errors=0)]))
    message = str(excinfo.value)
    for framework_word in ("GdUnit4", "GUT", "-gdir", "godot", "Godot", "GDScript"):
        assert framework_word not in message, f"engine message names {framework_word}: {message}"


def test_a_zero_test_baseline_is_refused_by_run_paths(tmp_path: Path) -> None:
    # The multi-file entry point shares `_run_baseline`, so it must refuse identically — a guard
    # that covered only `run` would leave the directory path (the common CLI invocation) exposed.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    with pytest.raises(BaselineFailed, match="reported 0 tests"):
        run_paths(
            str(tmp_path), {path: src}, ScriptedRunner([SuiteResult(tests=0, failures=0, errors=0)])
        )


def test_a_zero_test_mutant_run_is_an_error_not_a_survivor(tmp_path: Path) -> None:
    # The mutant-side half of the same guard. The baseline proved this project collects tests, so a
    # later run collecting none did not "pass" — collection collapsed, most likely because the
    # mutant broke a file the suites load. SURVIVED there is a false survivor; ERROR is honest, and
    # is excluded from the score rather than inflating it.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"  # one mutant: '>'
    path = _write(tmp_path, "f.gd", src)
    runner = ScriptedRunner(
        [
            SuiteResult(tests=3, failures=0, errors=0),  # healthy baseline
            SuiteResult(tests=0, failures=0, errors=0),  # mutant: nothing collected
        ]
    )
    result = run(str(tmp_path), path, src, runner)
    assert [o.verdict for o in result.outcomes] == [Verdict.ERROR]
    assert (result.survived, result.errors) == (0, 1)
    assert result.outcomes[0].error == "the run collected 0 tests and reported no failures"
    assert result.mutation_score is None  # errors are excluded, never scored as detected


def test_a_zero_test_mutant_run_that_also_failed_stays_a_kill(tmp_path: Path) -> None:
    # The zero-test check must not steal a genuine detection: a run reporting no tests but a real
    # error/failure already surfaced the mutation, so it stays KILLED. Guards the check's `and not
    # result.failed` clause, which a naive `tests == 0` would drop.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    runner = ScriptedRunner(
        [
            SuiteResult(tests=3, failures=0, errors=0),  # healthy baseline
            SuiteResult(tests=0, failures=0, errors=2),  # mutant: the suite errored out
        ]
    )
    result = run(str(tmp_path), path, src, runner)
    assert [o.verdict for o in result.outcomes] == [Verdict.KILLED]


_ONE_MUTANT = "func f(a, b) -> bool:\n\treturn a > b\n"


@pytest.mark.parametrize("raised", [True, False], ids=["no report", "tests failed"])
def test_a_mutant_whose_file_did_not_compile_is_invalid(tmp_path: Path, raised: bool) -> None:
    # It never ran, so neither a failed run nor failing tests say anything about it.
    path = _write(tmp_path, "f.gd", _ONE_MUTANT)
    named = (str(tmp_path / "f.gd"), str(tmp_path / "test_f.gd"))
    mutant_run: SuiteResult | Exception = (
        CompileFailed("no report", named)
        if raised
        else SuiteResult(tests=3, failures=3, errors=0, uncompiled=named)
    )
    runner = ScriptedRunner([SuiteResult(tests=3, failures=0, errors=0), mutant_run])
    result = run(str(tmp_path), path, _ONE_MUTANT, runner)
    assert [(o.verdict, o.error) for o in result.outcomes] == [
        (Verdict.INVALID, "the mutated file did not compile")
    ]
    assert result.mutation_score is None


@pytest.mark.parametrize("raised", [True, False], ids=["no report", "tests failed"])
def test_an_invalid_mutant_carries_godots_error_for_its_own_file(
    tmp_path: Path, raised: bool
) -> None:
    path = _write(tmp_path, "f.gd", _ONE_MUTANT)
    mine, other = str(tmp_path / "f.gd"), str(tmp_path / "test_f.gd")
    reasons = {other: "Parse Error: not mine", mine: "Parse Error: unused variable"}
    mutant_run: SuiteResult | Exception = (
        CompileFailed("no report", (other, mine), reasons)
        if raised
        else SuiteResult(
            tests=3, failures=3, errors=0, uncompiled=(other, mine), uncompiled_reasons=reasons
        )
    )
    runner = ScriptedRunner([SuiteResult(tests=3, failures=0, errors=0), mutant_run])
    result = run(str(tmp_path), path, _ONE_MUTANT, runner)
    assert [(o.verdict, o.error) for o in result.outcomes] == [
        (Verdict.INVALID, "Parse Error: unused variable")
    ]


def test_a_mutant_that_does_not_parse_says_so() -> None:
    mutant = Mutant("f.gd", Span(2, 9, 2, 14), "x", "a > b", "a >")
    adapter = replace(ADAPTER, apply_mutant=lambda m, source: (source, False))
    outcome, mutated = loop_mod._prepare(adapter, mutant, 0, "src", frozenset())
    assert outcome is not None
    assert mutated == ""
    assert (outcome.verdict, outcome.error) == (
        Verdict.INVALID,
        "the mutated source did not parse",
    )


@dataclass
class _BrokenBeforeMutation:
    """A baseline whose output says `files` (relative to the project it ran in) did not compile."""

    files: tuple[str, ...]

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        named = tuple(str(Path(project_dir) / file) for file in self.files)
        return SuiteResult(tests=3, failures=0, errors=0, uncompiled=named)


@pytest.mark.parametrize("jobs", [1, 2])
def test_a_baseline_in_which_a_file_to_mutate_did_not_compile_is_refused(
    tmp_path: Path, jobs: int, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every mutant of it would be scored invalid, and none of them tested.
    path = _write(tmp_path, "f.gd", _ONE_MUTANT)
    runner = _BrokenBeforeMutation(("src/a.gd", "f.gd", "g.gd"))
    with pytest.raises(
        BaselineFailed, match=r"'.+', these files to mutate did not compile: f\.gd, g\.gd\. Fix"
    ):
        run_paths(
            str(tmp_path),
            {path: _ONE_MUTANT, str(tmp_path / "g.gd"): _ONE_MUTANT},
            runner,
            jobs=jobs,
        )
    assert "src/a.gd" not in capsys.readouterr().err


@pytest.mark.parametrize("jobs", [1, 2])
def test_other_files_that_did_not_compile_in_the_baseline_are_warned_about(
    tmp_path: Path, jobs: int, capsys: pytest.CaptureFixture[str]
) -> None:
    # A broken addon nobody can fix must not stop the run, but its tests did not run.
    path = _write(tmp_path, "f.gd", _ONE_MUTANT)
    outside = str(tmp_path.parent / "elsewhere.gd")
    runner = _BrokenBeforeMutation(("addons/x/a.gd", "b.gd", outside))
    result = run(str(tmp_path), path, _ONE_MUTANT, runner, jobs=jobs)
    assert [o.verdict for o in result.outcomes] == [Verdict.SURVIVED]
    err = capsys.readouterr().err
    assert (
        f"warning: in the unmutated project, these files did not compile: addons/x/a.gd, b.gd, "
        f"{outside}. The tests that load them did not run" in err
    )


def test_a_baseline_with_every_file_compiled_warns_of_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, "f.gd", _ONE_MUTANT)
    run(str(tmp_path), path, _ONE_MUTANT, _BrokenBeforeMutation(()))
    assert "did not compile" not in capsys.readouterr().err


def test_a_source_path_spelled_differently_still_matches_the_file_that_did_not_compile(
    tmp_path: Path,
) -> None:
    # The runner names files by resolved path; the engine can be handed another spelling.
    _write(tmp_path, "f.gd", _ONE_MUTANT)
    (tmp_path / "sub").mkdir()
    failed = CompileFailed("no report", (str(tmp_path.resolve() / "f.gd"),))
    runner = ScriptedRunner([SuiteResult(tests=3, failures=0, errors=0), failed])
    result = run(str(tmp_path), str(tmp_path / "sub" / ".." / "f.gd"), _ONE_MUTANT, runner)
    assert [o.verdict for o in result.outcomes] == [Verdict.INVALID]


def test_a_failed_run_whose_compile_errors_name_other_files_stays_an_error(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path, "f.gd", _ONE_MUTANT)
    failed = CompileFailed("no report", (str(tmp_path / "other.gd"),))
    runner = ScriptedRunner([SuiteResult(tests=3, failures=0, errors=0), failed])
    result = run(str(tmp_path), path, _ONE_MUTANT, runner)
    assert [(o.verdict, o.error) for o in result.outcomes] == [(Verdict.ERROR, "no report")]


def test_failing_tests_with_compile_errors_in_other_files_still_kill(tmp_path: Path) -> None:
    path = _write(tmp_path, "f.gd", _ONE_MUTANT)
    killed = SuiteResult(tests=3, failures=1, errors=0, uncompiled=(str(tmp_path / "other.gd"),))
    runner = ScriptedRunner([SuiteResult(tests=3, failures=0, errors=0), killed])
    result = run(str(tmp_path), path, _ONE_MUTANT, runner)
    assert [o.verdict for o in result.outcomes] == [Verdict.KILLED]


def test_a_jobs_worker_matches_the_uncompiled_file_in_its_own_copy(tmp_path: Path) -> None:
    @dataclass
    class FileNeverCompiles:
        lock: threading.Lock = field(default_factory=threading.Lock)
        calls: int = 0

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            with self.lock:
                self.calls += 1
                if self.calls == 1:
                    return SuiteResult(tests=1, failures=0, errors=0)
            raise CompileFailed("no report", (str(Path(project_dir) / "f.gd"),))

    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    result = run(str(tmp_path), path, _TWO_RUNNABLE, FileNeverCompiles(), jobs=2)
    assert len(result.outcomes) > 1
    assert {o.verdict for o in result.outcomes} == {Verdict.INVALID}


def test_baseline_runner_exception_becomes_baseline_failed(tmp_path: Path) -> None:
    # A runner that can't even run the unmutated suite (e.g. a missing godot binary) surfaces as
    # BaselineFailed, not a raw traceback.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    # Pinned end to end, the way its sibling `test_a_zero_test_baseline_is_refused` is and for the
    # same reason: matching the distinctive words alone left the clause around them untested, so a
    # mutant that mangled the prefix or dropped the runner's own words survived. The `$` is load
    # bearing too -- it is what says a serial run's failure carries no isolated-copy note, since
    # a serial baseline runs in the project directory and the note would be a lie there.
    with pytest.raises(
        BaselineFailed, match=r"^could not run the unmutated suite for '.+': godot missing$"
    ):
        run(str(tmp_path), path, src, ScriptedRunner([RuntimeError("godot missing")]))


def test_baseline_that_runs_past_its_limit_names_the_limit_and_the_way_to_raise_it(
    tmp_path: Path,
) -> None:
    # The limit that was hit is the runner's own timeout, the one `--timeout` (or the `timeout` key
    # in .gdmutant.toml) sets, so the advice is true. Pinned in full, `$` included.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    with pytest.raises(
        BaselineFailed,
        match=(
            r"^the unmutated suite for '.+' ran past its 600s time limit\. Raise --timeout "
            r"\(or the timeout key in \.gdmutant\.toml\), which also sets the limit for every "
            r"mutant, then run gdmutant again\.$"
        ),
    ):
        run(
            str(tmp_path), path, src, ScriptedRunner([SuiteTimeout("gut run exceeded 600s", 600.0)])
        )


def test_a_baseline_past_its_limit_in_an_isolated_copy_says_it_ran_in_one(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    runner = ScriptedRunner([SuiteTimeout("gut run exceeded 600s", 600.0)])
    with pytest.raises(BaselineFailed) as caught:
        run(str(tmp_path), path, src, runner, jobs=2)
    assert str(caught.value).endswith("then run gdmutant again." + _ISOLATED_BASELINE_NOTE)


def test_runner_exception_is_tallied_as_error_and_file_restored(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"  # one mutant: '>'
    path = _write(tmp_path, "f.gd", src)
    result = run(str(tmp_path), path, src, RaiseAfterBaselineRunner())
    assert [o.verdict for o in result.outcomes] == [Verdict.ERROR]
    assert result.errors == 1 and result.mutation_score is None
    assert result.outcomes[0].error == "runner boom"
    assert Path(path).read_text(encoding="utf-8") == src  # restored despite the runner error


def test_a_runner_error_in_a_jobs_worker_keeps_why(tmp_path: Path) -> None:
    @dataclass
    class FailsEveryMutant:
        lock: threading.Lock = field(default_factory=threading.Lock)
        calls: int = 0

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            with self.lock:
                self.calls += 1
                if self.calls == 1:
                    return SuiteResult(tests=1, failures=0, errors=0)
            raise RuntimeError("worker boom")

    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    result = run(str(tmp_path), path, _TWO_RUNNABLE, FailsEveryMutant(), jobs=2)
    assert len(result.outcomes) > 1
    assert {(o.verdict, o.error) for o in result.outcomes} == {(Verdict.ERROR, "worker boom")}


def test_suite_timeout_is_tallied_as_timeout_and_counts_as_detected(tmp_path: Path) -> None:
    # A mutation that hangs the suite (runner raises SuiteTimeout) is a DETECTION, not an error:
    # tallied TIMEOUT, distinct from ERROR, and counted toward the score like a kill.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"  # one mutant: '>'
    path = _write(tmp_path, "f.gd", src)
    ok = SuiteResult(tests=1, failures=0, errors=0)
    runner = ScriptedRunner([ok, SuiteTimeout("hung", 1.0)])  # baseline ok; mutant hangs
    result = run(str(tmp_path), path, src, runner)
    assert [o.verdict for o in result.outcomes] == [Verdict.TIMEOUT]
    assert (result.timeouts, result.killed, result.errors) == (1, 0, 0)
    assert result.detected == 1
    assert result.mutation_score == 1.0  # timeout counts as detected → 1/1
    assert Path(path).read_text(encoding="utf-8") == src  # restored despite the timeout


def test_budget_multiplies_the_test_time_and_adds_the_measured_startup_back() -> None:
    # The whole formula, in one place: factor x the tests' own reported time, plus a constant,
    # plus the startup measured alongside them. The startup is added back UNMULTIPLIED, which is
    # the error the old `baseline x 10` made: a mutant cannot make a process boot slower, so
    # multiplying the boot inflated every budget by a number nobody chose.
    budget = TimeBudget(net=4.0, overhead=20.0, measured=True)
    assert budget.first() == 2.0 * 4.0 + 8.0 + 20.0  # 36.0, not 10 x 24 = 240
    assert budget.confirmation() == 10.0 * 4.0 + 8.0 + 20.0  # 68.0


def test_budget_is_floored_and_capped() -> None:
    assert TimeBudget(net=0.0, overhead=0.0, measured=True).first() == 10.0  # floor
    assert TimeBudget(net=0.01, overhead=0.5, measured=True).first() == 10.0  # 8.52 -> floored
    assert TimeBudget(net=1000.0, overhead=5.0, measured=True).first() == 600.0  # capped


def test_a_budget_on_the_floor_or_the_cap_gets_no_confirmation_run() -> None:
    # A confirmation that cannot allow more time than the first try already did would only repeat
    # it, so it is not run at all. That is the whole rule: a second run has to be able to say
    # something the first could not.
    assert TimeBudget(net=0.01, overhead=0.5, measured=True).confirmation() is None  # both floored
    assert TimeBudget(net=1000.0, overhead=5.0, measured=True).confirmation() is None  # both capped
    assert TimeBudget(net=4.0, overhead=20.0, measured=True).confirmation() == 68.0  # room to grow


def test_an_unmeasured_baseline_multiplies_the_whole_wall_clock() -> None:
    # The exit-code runner has no report, so nothing says which part of its baseline was tests.
    # Guessing zero would set the budget to the constant alone and turn slow suites into false
    # hangs, so the decomposition switches off and the pre-decomposition behaviour is kept.
    unmeasured = TimeBudget(net=0.0, overhead=24.0, measured=False)
    assert unmeasured.first() == 240.0
    assert unmeasured.confirmation() is None  # nothing to loosen, so nothing to confirm with


def test_an_explicit_timeout_overrides_everything_including_the_confirmation() -> None:
    # Someone who names a number meant that number, on every run and on every road to a verdict.
    fixed = TimeBudget(net=4.0, overhead=20.0, measured=True, fixed=3.0)
    assert fixed.first() == 3.0
    assert fixed.first(("a.gd",)) == 3.0
    assert fixed.confirmation() is None


def test_selected_files_are_budgeted_for_their_own_time() -> None:
    budget = TimeBudget(
        net=30.0, overhead=5.0, per_file={"a.gd": 1.0, "b.gd": 2.0, "c.gd": 27.0}, measured=True
    )
    assert budget.first(("a.gd", "b.gd")) == 2.0 * 3.0 + 8.0 + 5.0  # 19.0, not 2 x 30 + 13
    assert budget.first() == 2.0 * 30.0 + 8.0 + 5.0  # 73.0: no selection, so the whole suite


def test_a_mutant_with_no_selection_falls_back_to_the_whole_suite() -> None:
    # Every mutant unless --coverage-analysis per-file is on, and the ones it decided must run
    # everything anyway. `None` is the whole suite, and it must not be read as "no files, no time".
    budget = TimeBudget(net=30.0, overhead=5.0, per_file={"a.gd": 1.0}, measured=True)
    assert budget.first(None) == budget.first()
    assert budget.first(None) == 2.0 * 30.0 + 8.0 + 5.0


def test_an_unknown_selected_file_falls_back_to_the_whole_suite_not_to_zero() -> None:
    # A file the baseline's report never named has no known duration. Skipping it and adding up
    # the rest would hand the mutant a budget for part of its run while looking like a
    # measurement, which is the shape of a check that quietly measures less than it claims. One
    # unknown file is enough to fall back for the whole set.
    budget = TimeBudget(net=30.0, overhead=5.0, per_file={"a.gd": 1.0}, measured=True)
    assert budget.first(("a.gd", "mystery.gd")) == budget.first()
    assert budget.first(("mystery.gd",)) == budget.first()
    # And the fallback is genuinely bigger than the zero-seconds answer would have been.
    assert budget.first(("mystery.gd",)) > 2.0 * 0.0 + 8.0 + 5.0


def test_derived_timeout_is_handed_to_each_mutant_when_unset(tmp_path: Path) -> None:
    # No explicit timeout -> the loop derives one from the (instant) baseline and passes it to each
    # mutant run; the baseline itself is called with the runner's own budget (timeout=None).
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"  # 3 mutants
    path = _write(tmp_path, "f.gd", src)
    runner = TimeoutRecordingRunner()
    run(str(tmp_path), path, src, runner)
    assert runner.seen[0] is None  # baseline uses the runner's configured budget
    assert runner.seen[1:] == [10.0, 10.0, 10.0]  # instant baseline -> derived floor of 10s


def test_explicit_timeout_overrides_derivation_for_each_mutant(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"  # 3 mutants
    path = _write(tmp_path, "f.gd", src)
    runner = TimeoutRecordingRunner()
    run(str(tmp_path), path, src, runner, timeout=25.0)
    assert runner.seen[0] is None  # baseline still uses the runner's own budget
    assert runner.seen[1:] == [25.0, 25.0, 25.0]  # explicit value, not derived


def test_ignored_mutant_is_tallied_ignored_not_run_and_excluded_from_score(tmp_path: Path) -> None:
    # `ignore[comparison]` suppresses the two comparison mutants (`>`, `<`) — generated, NEVER run
    # (no suite call), tallied IGNORED, excluded from the score. The `and` mutant still runs and
    # survives (all-pass runner). Typed sole return, so no statement-deletion mutant is generated.
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b  # gdmutant: ignore[comparison]\n"
    path = _write(tmp_path, "f.gd", src)
    runner = ProjectDirRecordingRunner()  # records one entry per actual run() call
    result = run(str(tmp_path), path, src, runner)

    assert {o.mutant.original: o.verdict for o in result.outcomes} == {
        ">": Verdict.IGNORED,
        "and": Verdict.SURVIVED,
        "<": Verdict.IGNORED,
    }
    assert (result.ignored, result.survived, result.killed) == (2, 1, 0)
    assert result.mutation_score == 0.0  # ignored excluded: 0 detected / (0 + 1 survived)
    assert len(runner.seen) == 2  # baseline + the `and` mutant only — the 2 ignored never ran
    assert Path(path).read_text(encoding="utf-8") == src


def test_runner_error_on_a_later_mutant_preserves_earlier_verdicts(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"  # 3 mutants: >, and, <
    path = _write(tmp_path, "f.gd", src)
    ok = SuiteResult(tests=1, failures=0, errors=0)
    kill = SuiteResult(tests=1, failures=1, errors=0)
    # baseline ok; mutant 1 killed; mutant 2 raises mid-run; mutant 3 survived.
    runner = ScriptedRunner([ok, kill, RuntimeError("boom"), ok])
    result = run(str(tmp_path), path, src, runner)
    assert [o.verdict for o in result.outcomes] == [Verdict.KILLED, Verdict.ERROR, Verdict.SURVIVED]
    assert (result.killed, result.errors, result.survived) == (1, 1, 1)
    assert Path(path).read_text(encoding="utf-8") == src


def test_progress_has_no_per_mutant_line_only_plan_heartbeat_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A timed line on a slow machine would be one line too many.
    monkeypatch.setattr("gdmutant.engine.loop._HEARTBEAT_SECS", float("inf"))
    # No "[i/N] path:line  a -> b  ... verdict" line per mutant anymore — on purpose. Progress is
    # just: the baseline notice, the pre-run plan, and the closing wall-clock. A single file's
    # forced end-of-file heartbeat is suppressed (`_mutate_file`'s `is_last_file`, default True): it
    # would restate the same numbers `finish` is about to print right after it. Source has 3
    # mutants: >, and, <. Explicit timeout keeps the run deterministic.
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"
    path = _write(tmp_path, "f.gd", src)
    lines: list[str] = []
    runner = MarkerRunner(target=path, kill_marker=">=")
    run(str(tmp_path), path, src, runner, timeout=10.0, progress=lines.append)
    assert lines[0] == "running the unmutated (baseline) suite ..."
    assert lines[1] == "3 mutants to run."
    assert lines[2].startswith("Done in ") and lines[2].endswith("3 mutants.")
    assert len(lines) == 3  # nothing per-mutant, no redundant close-of-file beat: plan, then close


def test_progress_counts_invalid_and_error_verdicts_without_naming_them(tmp_path: Path) -> None:
    # Every verdict still reaches the tally (checked via the closing count), but no per-mutant line
    # names which specific one was invalid or errored anymore — that detail now lives only in the
    # post-run report, not the live progress stream.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    invalid: list[str] = []
    bad = TableOperator("bad", {">": ("))",)})
    run(
        str(tmp_path), path, src, MarkerRunner(path, "ZZZ"), catalog=(bad,), progress=invalid.append
    )
    # An invalid mutant never runs, so it is not a timing *sample* either: counting a mutant that
    # never reached the suite would make the closing wall-clock's "N mutants" a fiction.
    assert invalid[0] == "running the unmutated (baseline) suite ..."
    assert invalid[1].startswith("1 mutant to run.")
    assert invalid[-1].startswith("Done in ") and invalid[-1].endswith("0 mutants.")

    # An erroring mutant DID run (and DOES count as a sample), so it reaches the closing tally even
    # though nothing names it as the one that errored.
    errored: list[str] = []
    run(str(tmp_path), path, src, RaiseAfterBaselineRunner(), timeout=10.0, progress=errored.append)
    assert errored[0] == "running the unmutated (baseline) suite ..."
    assert errored[1].startswith("1 mutant to run.")
    assert errored[-1].startswith("Done in ") and errored[-1].endswith("1 mutant.")


def test_format_duration_scales_seconds_minutes_hours() -> None:
    assert _format_duration(0) == "0s"
    assert _format_duration(9) == "9s"
    assert _format_duration(59.4) == "59s"  # rounds to whole seconds
    assert _format_duration(60) == "1m 0s"
    assert _format_duration(135) == "2m 15s"  # the issue's own example
    assert _format_duration(3780) == "1h 3m"


def test_format_duration_switches_to_hours_exactly_at_one_hour() -> None:
    # Pins the `minutes < 60` switch from both sides, so a shifted or loosened comparison
    # (`< 59`, `<= 58`, `<= 60`) changes an answer here.
    assert _format_duration(3539) == "58m 59s"
    assert _format_duration(3540) == "59m 0s"
    assert _format_duration(3599) == "59m 59s"
    assert _format_duration(3599.4) == "59m 59s"
    assert _format_duration(3599.6) == "1h 0m"  # rounds up across the boundary
    assert _format_duration(3600) == "1h 0m"
    assert _format_duration(3601) == "1h 0m"  # seconds drop out once hours show
    assert _format_duration(3660) == "1h 1m"


def test_progress_plan_states_the_work_without_forecasting() -> None:
    # The pre-run line is facts only: what will run, nothing about how long it will take. It used to
    # also state the baseline wall-clock and the per-mutant timeout cap, as the fact that paced the
    # wait while nothing else did — now that the heartbeat itself fires every few seconds
    # (`_HEARTBEAT_SECS`), that job is live and repeated instead of a static number stated once.
    line = _progress_plan(runnable=18, total=18, jobs=1)
    assert line == "18 mutants to run."


def test_progress_plan_counts_ignored_separately() -> None:
    line = _progress_plan(runnable=18, total=21, jobs=1)
    assert line == "18 mutants to run (3 ignored)."


def test_progress_plan_names_the_worker_count() -> None:
    line = _progress_plan(runnable=18, total=18, jobs=4)
    assert line.endswith(" Running up to 4 at a time.")


def test_progress_plan_never_announces_more_workers_than_mutants() -> None:
    # The parallel path starts `min(jobs, mutants)` workers, so a small file under a large --jobs
    # (--jobs auto picks the CPU count) used to announce "Running 16 at a time" for 3 mutants.
    assert _progress_plan(runnable=3, total=3, jobs=16).endswith(" Running up to 3 at a time.")
    # One mutant runs one at a time, which the serial wording already says by saying nothing.
    assert "at a time" not in _progress_plan(runnable=1, total=4, jobs=16)


def test_progress_plan_is_singular_for_one_mutant() -> None:
    line = _progress_plan(runnable=1, total=1, jobs=1)
    assert line == "1 mutant to run."


def test_progress_plan_never_predicts_a_finish_time() -> None:
    # The core design choice: no duration forecast before the work starts. Pin the absence so it
    # cannot creep back.
    line = _progress_plan(runnable=99, total=99, jobs=1)
    for forecast in ("estimated", "≈", "at least", "left", "ETA"):
        assert forecast not in line


def test_the_worker_count_does_not_multiply_the_budget() -> None:
    # The budget takes no worker count at all, and that is the point. Multiplying it by W cancelled
    # the parallelism exactly where it was needed: N hanging mutants across W workers, each allowed
    # W x budget, cost the same wall-clock as running them one at a time. The contention allowance
    # lives in the constant instead, sized from measurement (docs/decisions/0020).
    budget = TimeBudget(net=4.0, overhead=20.0, measured=True)
    assert budget.first() == 36.0
    assert set(inspect.signature(budget.first).parameters) == {"files"}
    assert set(inspect.signature(budget.confirmation).parameters) == {"files"}


def _clock(style: ProgressStyle, total: int, lines: list[str]) -> _Progress:
    clock = _Progress(emit=lines.append, style=style)
    clock.begin_file(total)
    return clock


def test_heartbeat_reports_measured_progress_and_no_finish_time() -> None:
    # A rate extrapolation was built, measured against a real Godot project, and dropped: on a run
    # whose hanging mutants arrived late it read 3.2s at 25% done for a run that took 58.0s (95%
    # under). So the heartbeat states only what has already happened.
    lines: list[str] = []
    clock = _clock(ProgressStyle.RICH, total=18, lines=lines)
    for verdict in [Verdict.KILLED, Verdict.SURVIVED, Verdict.TIMEOUT]:
        clock.record(verdict, 1.0)
    clock.beat(force=True)
    assert lines[-1] == "… 3/18 done in 0s: 1 survived, 1 timed out."
    assert "left" not in lines[-1] and "~" not in lines[-1]


def test_heartbeat_waits_for_its_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    # At most one line every _HEARTBEAT_SECS, so the heartbeat can never become the noise it exists
    # to prevent.
    from gdmutant.engine import loop as loop_mod

    now = [1000.0]
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: now[0])
    lines: list[str] = []
    clock = _clock(ProgressStyle.RICH, total=100, lines=lines)
    clock.record(Verdict.KILLED, 1.0)
    assert lines == []  # far too soon
    now[0] += loop_mod._HEARTBEAT_SECS
    clock.record(Verdict.KILLED, 1.0)
    assert lines == [f"… 2/100 done in {int(loop_mod._HEARTBEAT_SECS)}s: 0 survived, 0 timed out."]


def test_plain_style_needs_both_the_slower_clock_and_a_tenth_of_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Non-TTY / CI: 60s AND at least a tenth of the mutants. Requiring both makes the RARER rule
    # govern, which is what keeps a two-hour run from burying a build log.
    from gdmutant.engine import loop as loop_mod

    now = [1000.0]
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: now[0])
    lines: list[str] = []
    clock = _clock(ProgressStyle.PLAIN, total=100, lines=lines)
    now[0] += 600.0  # long past the 60s clock …
    clock.record(Verdict.KILLED, 1.0)
    assert lines == []  # … but only 1 of the 10 mutants that rule also wants
    for _ in range(9):
        clock.record(Verdict.KILLED, 1.0)
    assert lines == ["… 10/100 done in 10m 0s: 0 survived, 0 timed out."]


def test_plain_beat_every_is_a_tenth_of_the_file_but_never_zero() -> None:
    assert _plain_beat_every(100) == 10
    assert _plain_beat_every(18) == 2  # rounds up, so it can't stall
    assert _plain_beat_every(1) == 1
    assert _plain_beat_every(0) == 1  # never zero: that would beat on every mutant


def test_a_forced_heartbeat_always_closes_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    # One JavaScript tester's issue 5929: a progress reporter that never shows the work reaching
    # its end. Under PLAIN a whole file can finish inside one interval and emit nothing at
    # all, so the end of a file forces a line — that is the only guarantee a log gets one.
    from gdmutant.engine import loop as loop_mod

    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: 1000.0)
    lines: list[str] = []
    clock = _clock(ProgressStyle.PLAIN, total=4, lines=lines)
    for _ in range(4):
        clock.record(Verdict.KILLED, 1.0)
    assert lines == []  # no interval elapsed
    clock.beat(force=True)
    assert lines == ["… 4/4 done in 0s: 0 survived, 0 timed out."]


def test_progress_style_none_silences_the_heartbeat_but_not_the_closing_line() -> None:
    lines: list[str] = []
    clock = _clock(ProgressStyle.NONE, total=2, lines=lines)
    clock.record(Verdict.KILLED, 1.0)
    clock.beat(force=True)
    assert lines == []
    clock.finish()
    assert lines[0].startswith("Done in ")  # a fact about the run, not progress chatter


def test_a_clock_with_no_emitter_does_nothing() -> None:
    clock = _Progress(emit=None, style=ProgressStyle.RICH)
    clock.begin_file(3)
    clock.record(Verdict.TIMEOUT, 5.0)
    clock.beat(force=True)
    clock.finish()  # must not raise
    assert clock.timeouts == 1


def test_closing_line_breaks_out_the_timeout_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    # The number every other test runner prints and this one did not — with the timeout cost split
    # out, because that is the cost nobody can see. On the measured run eight timeouts were four
    # minutes of six and a half, invisible before the run and after it.
    from gdmutant.engine import loop as loop_mod

    now = [1000.0]
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: now[0])
    lines: list[str] = []
    clock = _clock(ProgressStyle.NONE, total=18, lines=lines)
    for _ in range(10):
        clock.record(Verdict.KILLED, 14.0)
    for _ in range(8):
        clock.record(Verdict.TIMEOUT, 30.0)
    now[0] += 392.0
    clock.finish()
    assert lines == ["Done in 6m 32s. 18 mutants, 8 timed out (4m 0s of that)."]


def test_closing_line_adds_nothing_extra_when_nothing_timed_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `timeout: 0` already lives in the per-verdict tally, so the zero case earns no clause here —
    # only a real, nonzero cost does, since that figure (the wall-clock those timeouts cost) exists
    # nowhere else.
    from gdmutant.engine import loop as loop_mod

    now = [1000.0]
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: now[0])
    lines: list[str] = []
    clock = _clock(ProgressStyle.NONE, total=1, lines=lines)
    clock.record(Verdict.KILLED, 2.0)
    now[0] += 25.0
    clock.finish()
    assert lines == ["Done in 25s. 1 mutant."]


def test_timeout_cost_is_measured_not_multiplied_out() -> None:
    # `timeouts × budget` would be wrong on the --jobs path, where the budget is scaled by the
    # worker count and the waits overlap. Only the real elapsed time is true on both paths.
    clock = _Progress(emit=None, style=ProgressStyle.NONE)
    clock.begin_file(2)
    clock.record(Verdict.TIMEOUT, 12.5)
    clock.record(Verdict.TIMEOUT, 7.5)
    assert clock.timeout_secs == 20.0


def test_a_run_ends_with_the_closing_wall_clock(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    lines: list[str] = []
    run(str(tmp_path), path, src, MarkerRunner(path, ">="), timeout=10.0, progress=lines.append)
    assert lines[1].startswith("1 mutant to run.")
    assert lines[-1].startswith("Done in ") and lines[-1].endswith("1 mutant.")


def test_a_multi_file_run_closes_once_for_the_whole_run(tmp_path: Path) -> None:
    # One wall-clock for the run, not one per file: "how long did that take" is a question about
    # the wait, and every file's mutants were part of the same wait.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    first = _write(tmp_path, "a.gd", src)
    second = _write(tmp_path, "b.gd", src)
    lines: list[str] = []
    run_paths(
        str(tmp_path),
        {first: src, second: src},
        MarkerRunner(first, ">="),
        timeout=10.0,
        progress=lines.append,
    )
    assert [line for line in lines if line.startswith("Done in ")] == [
        line for line in lines if line.startswith("Done in ")
    ][:1]
    assert sum(line.startswith("Done in ") for line in lines) == 1
    assert sum(line.startswith("1 mutant to run.") for line in lines) == 2  # one plan line per file


def test_only_a_non_last_file_gets_the_forced_end_of_file_beat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A timed line on a slow machine would be one line too many.
    monkeypatch.setattr("gdmutant.engine.loop._HEARTBEAT_SECS", float("inf"))
    # The first file's forced beat still fires (it closes out that file before "mutating <next> ..."
    # announces the next one), but the last file's would only restate what `finish` is about to say,
    # so `_mutate_file` skips it there.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    first = _write(tmp_path, "a.gd", src)
    second = _write(tmp_path, "b.gd", src)
    lines: list[str] = []
    run_paths(
        str(tmp_path),
        {first: src, second: src},
        MarkerRunner(first, ">="),
        timeout=10.0,
        progress=lines.append,
    )
    beats = [line for line in lines if line.startswith("… ")]
    assert len(beats) == 1
    assert beats[0].startswith("… 1/1 done in ")


def test_progress_defaults_to_silent(tmp_path: Path) -> None:
    # Omitting progress must run without error and produce the same outcomes — it is opt-in.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    result = run(str(tmp_path), path, src, MarkerRunner(path, ">="))
    assert [o.verdict for o in result.outcomes] == [Verdict.KILLED]


def test_run_is_deterministic(tmp_path: Path) -> None:
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"
    path = _write(tmp_path, "f.gd", src)
    r1 = run(str(tmp_path), path, src, MarkerRunner(target=path, kill_marker=">="))
    r2 = run(str(tmp_path), path, src, MarkerRunner(target=path, kill_marker=">="))
    assert r1.outcomes == r2.outcomes


def test_run_paths_runs_baseline_once_then_mutates_each_file(tmp_path: Path) -> None:
    # Multi-file: the baseline suite runs ONCE, then each file's mutants run in turn. A
    # "mutating <path> ..." line marks each file; each file is restored after its own mutants.
    src_a = "func f(x) -> bool:\n\treturn x > 0\n"
    src_b = "func g(x) -> bool:\n\treturn x < 0\n"
    a = _write(tmp_path, "a.gd", src_a)
    b = _write(tmp_path, "b.gd", src_b)
    lines: list[str] = []
    runs = run_paths(
        str(tmp_path), {a: src_a, b: src_b}, ProjectDirRecordingRunner(), progress=lines.append
    )
    assert (
        lines.count("running the unmutated (baseline) suite ...") == 1
    )  # baseline once, not per file
    # POSIX-normalized, like the score lines and survivors printed with it. On Windows `a` is the
    # backslash form, so this also proves the host separator is gone. On POSIX the two are equal.
    posix_a, posix_b = Path(a).as_posix(), Path(b).as_posix()
    assert f"mutating {posix_a} ..." in lines and f"mutating {posix_b} ..." in lines
    if a != posix_a:
        assert f"mutating {a} ..." not in lines
    assert set(runs) == {a, b}  # one MutationRun per file, keyed by path
    assert runs[a].outcomes and all(
        o.verdict is Verdict.SURVIVED for o in runs[a].outcomes
    )  # all-pass
    assert Path(a).read_text(encoding="utf-8") == src_a  # restored
    assert Path(b).read_text(encoding="utf-8") == src_b


def test_run_paths_raises_baseline_failed_before_mutating_any_file(tmp_path: Path) -> None:
    # A red baseline aborts the whole multi-file pass (mutation-testing a red suite is meaningless),
    # and no file is left mutated. The marker is in the ORIGINAL source, so the baseline "fails".
    src = "func f(x) -> bool:\n\treturn x > 0\n"
    a = _write(tmp_path, "a.gd", src)
    with pytest.raises(BaselineFailed):
        run_paths(str(tmp_path), {a: src}, MarkerRunner(target=a, kill_marker=">"))
    assert Path(a).read_text(encoding="utf-8") == src


def test_run_paths_runs_silently_without_progress(tmp_path: Path) -> None:
    # `progress=None` (the default) must run without error — the "mutating <path>" line is opt-in.
    src = "func f(x) -> bool:\n\treturn x > 0\n"
    a = _write(tmp_path, "a.gd", src)
    runs = run_paths(str(tmp_path), {a: src}, ProjectDirRecordingRunner())
    assert set(runs) == {a} and runs[a].outcomes


# --- NF-3: the engine is language-neutral (the adapter is injected, never imported) ---------------


def test_no_engine_module_imports_a_language_adapter() -> None:
    # The whole point of the Adapter seam: importing the engine must never drag in a language
    # adapter. Statically assert that no `gdmutant/engine/*.py` imports `gdmutant.adapters`.
    import ast

    from gdmutant.engine import loop as _engine_loop

    engine_dir = Path(_engine_loop.__file__).parent
    offenders: list[str] = []
    for module_file in engine_dir.rglob("*.py"):
        tree = ast.parse(module_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                "gdmutant.adapters"
            ):
                offenders.append(f"{module_file.name}: from {node.module}")
            if isinstance(node, ast.Import):
                offenders += [
                    f"{module_file.name}: import {n.name}"
                    for n in node.names
                    if n.name.startswith("gdmutant.adapters")
                ]
    assert not offenders, f"engine must not import an adapter (NF-3): {offenders}"


def test_run_drives_a_custom_non_gdscript_adapter(tmp_path: Path) -> None:
    # Behavioral proof of injection: the engine runs against a *fake* adapter (not gdscript). It
    # must call the injected `generate_mutants`, so the loop is genuinely adapter-agnostic.
    src = "func f(x) -> bool:\n\treturn x > 0\n"
    path = _write(tmp_path, "f.gd", src)
    seen: list[tuple[str, str]] = []

    def fake_generate(p: str, s: str, catalog: object) -> list[Mutant]:
        seen.append((p, s))
        return []  # no mutants → only the baseline runs; proves generate was reached

    def fake_apply(mutant: Mutant, s: str) -> tuple[str, bool]:
        raise AssertionError("apply_mutant must not run when there are no mutants")

    fake = Adapter(
        generate_mutants=fake_generate,
        apply_mutant=fake_apply,
        isolate_copy=shares_nothing,
        release_copy=releases_nothing,
    )
    result = _run(
        str(tmp_path), path, src, MarkerRunner(target=path, kill_marker="ZZZ"), adapter=fake
    )
    assert seen == [(path, src)]  # the engine used the injected adapter, not gdscript
    assert result.outcomes == ()


def test_the_adapter_seam_cannot_be_rebound_mid_run() -> None:
    """`Adapter` is frozen on purpose. The engine builds one and hands the same object to every
    worker for a whole run, so nothing may swap a callable on it halfway through: a worker that
    isolated its copy with one `isolate_copy` and released it with another would leak the
    directory the first one made. Without this test, `frozen=True` is a decorator argument no
    test would notice losing."""

    def generate(p: str, s: str, catalog: object) -> list[Mutant]:
        return []

    def apply(mutant: Mutant, s: str) -> tuple[str, bool]:
        return s, True

    adapter = Adapter(
        generate_mutants=generate,
        apply_mutant=apply,
        isolate_copy=shares_nothing,
        release_copy=releases_nothing,
    )
    with pytest.raises(FrozenInstanceError):
        adapter.release_copy = releases_nothing  # type: ignore[misc]
    # `replace` is still how a caller derives a variant: frozen forbids mutation, not derivation.
    assert replace(adapter, release_copy=releases_nothing) is not adapter


@dataclass
class ProjectRelMarkerRunner:
    """Like MarkerRunner, but reads the target relative to the `project_dir` it is handed each call
    — so it reacts to whatever a parallel worker wrote to ITS OWN project copy, not a fixed path.
    This mirrors the real runners (CommandRunner/GdUnit4Runner both operate on the given dir)."""

    relname: str
    kill_marker: str
    tests: int = 3

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        content = (Path(project_dir) / self.relname).read_text(encoding="utf-8")
        return SuiteResult(tests=self.tests, failures=int(self.kill_marker in content), errors=0)


def _outcome_key(result: object) -> list[tuple[int, int, str, str, Verdict]]:
    # Order-preserving fingerprint of a run: (line, col, original, replacement, verdict) per mutant.
    return [
        (
            o.mutant.span.line,
            o.mutant.span.column,
            o.mutant.original,
            o.mutant.replacement,
            o.verdict,
        )
        for o in result.outcomes  # type: ignore[attr-defined]
    ]


def test_parallel_matches_serial_verdicts_and_order(tmp_path: Path) -> None:
    # The core correctness guarantee: --jobs is sound. A parallel run must produce byte-identical
    # verdicts to the serial oracle, in the same generation order (NF-1) — process isolation on
    # per-worker copies means concurrency changes only the wall-clock, never a verdict.
    src = (
        "func f(a, b) -> bool:\n"
        "\tvar hi = a > b\n"  # '>' -> '>=' killed by the ">=" marker
        # 'and' -> 'or' survives (no ">=" produced); the '<' comparison mutant is ignored.
        "\treturn hi and a < b  # gdmutant: ignore[comparison]\n"
    )
    serial_dir = tmp_path / "serial"
    serial_dir.mkdir()
    serial_path = _write(serial_dir, "f.gd", src)
    serial = run(str(serial_dir), serial_path, src, ProjectRelMarkerRunner("f.gd", ">="))

    parallel_dir = tmp_path / "parallel"
    parallel_dir.mkdir()
    parallel_path = _write(parallel_dir, "f.gd", src)
    lines: list[str] = []
    parallel = run(
        str(parallel_dir),
        parallel_path,
        src,
        ProjectRelMarkerRunner("f.gd", ">="),
        jobs=4,  # more jobs than mutants: exercises the min(jobs, total) worker cap
        progress=lines.append,
    )

    # This covers pass/fail/ignored/invalid verdicts + ordering for a deterministic runner; the
    # timeout axis (a budget scaled under contention) is pinned separately below — this fake runner
    # is instant and never times out.
    assert _outcome_key(parallel) == _outcome_key(serial)  # identical verdicts AND order
    verdicts = {v for *_, v in _outcome_key(serial)}
    assert verdicts == {
        Verdict.KILLED,
        Verdict.SURVIVED,
        Verdict.IGNORED,
    }  # a real mix ran parallel
    assert any(line.startswith("Done in ") for line in lines)  # parallel still reaches the close
    # The original project file is NEVER mutated in the parallel path — only the worker copies are.
    assert Path(parallel_path).read_text(encoding="utf-8") == src


#: Two mutants are runnable here, so `jobs=2` really starts two workers.
_TWO_RUNNABLE = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"


def test_a_temporary_folder_that_cannot_be_deleted_costs_a_warning_not_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A test command's child that outlives a timeout keeps a file in its folder open on Windows.
    @dataclass
    class LeavesAHeldFile:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            (Path(project_dir) / HELD).write_text("open", encoding="utf-8")
            return SuiteResult(tests=1, failures=0, errors=0)

    hold_files(monkeypatch)
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    # No `progress`, as under --progress none: the warning must still reach stderr.
    result = run(str(tmp_path), path, _TWO_RUNNABLE, LeavesAHeldFile(), jobs=2)
    monkeypatch.undo()
    err = capsys.readouterr().err
    leftovers = left_behind(err)
    for folder in leftovers:
        shutil.rmtree(folder)
    assert {o.verdict for o in result.outcomes} == {Verdict.SURVIVED}
    assert sorted(folder.name.split("-")[1] for folder in leftovers) == ["baseline", "jobs"]
    assert err.count("(something may still be using it). Delete it once nothing is.") == 2


def test_a_temporary_folder_left_by_a_failed_run_is_still_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    @dataclass
    class FailsHoldingAFile:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            (Path(project_dir) / HELD).write_text("open", encoding="utf-8")
            raise KeyboardInterrupt

    hold_files(monkeypatch)
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    with pytest.raises(KeyboardInterrupt):
        run(str(tmp_path), path, _TWO_RUNNABLE, FailsHoldingAFile(), jobs=2)
    monkeypatch.undo()
    (folder,) = left_behind(capsys.readouterr().err)
    shutil.rmtree(folder)
    assert folder.name.startswith("gdmutant-baseline-")


def test_a_temporary_folder_that_was_never_made_is_not_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_space(*args: object, **kwargs: object) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(loop_mod.tempfile, "mkdtemp", no_space)
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    with pytest.raises(OSError, match="No space"):
        run(str(tmp_path), path, _TWO_RUNNABLE, ScriptedRunner([SuiteResult(1, 0, 0)]), jobs=2)
    assert "warning:" not in capsys.readouterr().err


def test_a_temporary_folder_that_is_deleted_says_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    run(str(tmp_path), path, _TWO_RUNNABLE, ScriptedRunner([SuiteResult(1, 0, 0)] * 3), jobs=2)
    assert "warning:" not in capsys.readouterr().err


def test_a_temporary_folder_whose_own_removal_fails_is_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A leftover process whose working directory is the folder blocks removing the folder itself.
    rmdir = os.rmdir
    held: list[str] = []

    def held_open(path: Any, *args: Any, **kwargs: Any) -> None:
        if os.path.basename(os.fsdecode(path)).startswith("gdmutant-probe-"):
            held.append(os.fsdecode(path))
            raise PermissionError(32, "The process cannot access the file", os.fsdecode(path))
        rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", held_open)
    with loop_mod._scratch_dir("gdmutant-probe-") as tmp:
        (Path(tmp) / "f").write_text("x", encoding="utf-8")
    monkeypatch.undo()
    (folder,) = left_behind(capsys.readouterr().err)
    shutil.rmtree(folder)
    assert held and str(folder) == tmp


def test_a_temporary_folder_whose_permissions_cannot_be_reset_is_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `TemporaryDirectory` answers a refused removal by resetting the folder's permissions. When
    # that is refused too (a folder another user owns), it raises despite ignore_cleanup_errors.
    rmdir = os.rmdir

    def held_open(path: Any, *args: Any, **kwargs: Any) -> None:
        if os.path.basename(os.fsdecode(path)).startswith("gdmutant-probe-"):
            raise PermissionError(32, "The process cannot access the file", os.fsdecode(path))
        rmdir(path, *args, **kwargs)

    def not_yours(path: Any, *args: Any, **kwargs: Any) -> None:
        raise PermissionError(1, "Operation not permitted", os.fsdecode(path))

    monkeypatch.setattr(os, "rmdir", held_open)
    monkeypatch.setattr(os, "chmod", not_yours)
    with loop_mod._scratch_dir("gdmutant-probe-") as tmp:
        pass
    monkeypatch.undo()
    (folder,) = left_behind(capsys.readouterr().err)
    shutil.rmtree(folder)
    assert str(folder) == tmp


def test_a_cleanup_that_recurses_forever_does_not_end_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stands in for CPython gh-157579 on the Pythons that have its fix, so this is pinned on
    # every interpreter, not only on Linux before 3.12.16 (where the test above hits it for real).
    cleanup = tempfile.TemporaryDirectory.cleanup

    def recurses(self: tempfile.TemporaryDirectory[str]) -> None:
        cleanup(self)
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", recurses)
    with loop_mod._scratch_dir("gdmutant-probe-") as tmp:
        pass
    assert not os.path.exists(tmp)


@pytest.mark.parametrize("failure", ["exists", "stderr", "closed"])
def test_naming_a_leftover_folder_never_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    def denied(*args: object, **kwargs: object) -> bool:
        raise PermissionError(5, "Access is denied")

    class Closed:
        def write(self, text: str) -> int:
            raise OSError(32, "Broken pipe")

        def flush(self) -> None:
            raise OSError(32, "Broken pipe")

    if failure == "exists":
        monkeypatch.setattr(loop_mod.Path, "exists", denied)
    elif failure == "stderr":
        monkeypatch.setattr(loop_mod.sys, "stderr", Closed())
    else:
        closed = io.StringIO()
        closed.close()  # writing to a closed stream raises ValueError, not OSError
        monkeypatch.setattr(loop_mod.sys, "stderr", closed)
    loop_mod.warn_if_left_behind(tmp_path)  # tmp_path exists, so it is named
    if failure == "exists":  # unsure whether it is there: name it rather than stay silent
        assert left_behind(capsys.readouterr().err) == [tmp_path]


@dataclass
class RefusesAnUnisolatedCopy:
    """A runner that will not score a project copy the adapter has not isolated yet.

    The ordering is the whole point: `Adapter.isolate_copy` has to finish before the first suite
    runs in that copy, because a suite that runs against a copy still sharing the machine's state
    is the collision `--jobs` has to be free of. A fake that merely *counted* isolate calls could
    not tell "isolated first" from "isolated afterwards, with one suite already poisoned", so this
    reads the sentinel the fake isolation leaves behind and raises when it is missing. A raising
    runner is an ERROR verdict rather than an exception out of the run (FG-4.1), which is exactly
    what the caller asserts on: no mutant may come back ERROR.

    `project_dir` is the original project, which is exempt only because nothing runs there any
    more under `jobs > 1`: the baseline gets an isolated copy of its own, so every suite this fake
    sees is a copy that had to be isolated first. Keeping the exemption is what lets the same fake
    drive a serial run, where the project directory *is* where the baseline and every mutant run.
    """

    project_dir: str
    kill_marker: str
    sentinel: str
    tests: int = 3

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        copy = Path(project_dir) != Path(self.project_dir)
        if copy and not (Path(project_dir) / self.sentinel).is_file():
            raise AssertionError(f"{project_dir} ran a suite before it was isolated")
        content = (Path(project_dir) / "f.gd").read_text(encoding="utf-8")
        return SuiteResult(tests=self.tests, failures=int(self.kill_marker in content), errors=0)


def _recording_isolation(sentinel: str) -> tuple[Adapter, list[tuple[str, str]], list[str]]:
    """An adapter whose isolation writes `sentinel` into each copy, plus the call logs.

    Both logs are appended from the main thread only — the engine isolates each copy before it
    starts that worker's thread, and releases after every thread has joined — so neither needs a
    lock to be read back here."""
    isolated: list[tuple[str, str]] = []
    released: list[str] = []

    def isolate(copy_dir: str, token: str) -> None:
        isolated.append((copy_dir, token))
        (Path(copy_dir) / sentinel).write_text(token, encoding="utf-8")

    def release(token: str) -> None:
        released.append(token)

    adapter = replace(ADAPTER, isolate_copy=isolate, release_copy=release)
    return adapter, isolated, released


def test_each_parallel_worker_copy_is_isolated_before_use_and_released_after(
    tmp_path: Path,
) -> None:
    # A copy of the project is not isolation on its own: a Godot suite writes to `user://`, which
    # every copy of one project resolves to the same directory, and two workers colliding there
    # turn a survivor into a kill. So each worker copy goes through the adapter's isolation, with a
    # token of its own, before anything runs in it — and is released afterwards, because the engine
    # deletes the copies and only the adapter knows what it put outside them.
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    adapter, isolated, released = _recording_isolation("ISOLATED")
    result = _run(
        str(tmp_path),
        path,
        _TWO_RUNNABLE,
        RefusesAnUnisolatedCopy(str(tmp_path), kill_marker=">=", sentinel="ISOLATED"),
        adapter=adapter,
        jobs=2,
    )
    assert {v for *_, v in _outcome_key(result)} == {Verdict.KILLED, Verdict.SURVIVED}
    directories = [copy_dir for copy_dir, _ in isolated]
    tokens = [token for _, token in isolated]
    # Three, not two: the baseline runs in an isolated copy of its own under `jobs > 1`, because
    # that is where the mutants run and a baseline measured in the project directory is a baseline
    # for a project no worker sees (`_baseline_project`). The first one is it, since the baseline
    # finishes before any worker starts.
    assert len(isolated) == 3, f"one isolated copy per worker, plus the baseline, got {isolated}"
    # The token's exact shape, not just that it says "baseline": `Adapter.release_copy` builds a
    # filesystem path out of it, and it is the one thing naming a leftover directory after an
    # interrupted run. The prefix is the temporary directory `mkdtemp` named, which is what makes
    # the token unique on the machine; the suffix is what tells it apart from a worker's.
    assert tokens[0].startswith("gdmutant-baseline-") and tokens[0].endswith("-baseline"), (
        f"the baseline was not the first copy isolated, or its token changed shape: {tokens}"
    )
    assert len(set(directories)) == 3, f"two of the copies were the same directory: {directories}"
    assert len(set(tokens)) == 3, f"two of the copies shared an isolation token: {tokens}"
    assert sorted(released) == sorted(tokens), f"isolated {tokens}, released {released}"


def test_the_baseline_and_worker_copies_leave_git_behind_and_keep_the_rest(
    tmp_path: Path,
) -> None:
    # `.git` can be the biggest thing in a real project and no test run reads it, so neither the
    # baseline's copy nor a worker's carries it (the marker run's copy already did not:
    # test_coverage.py::test_the_copy_leaves_git_behind). `.godot` is another dot-directory and a
    # Godot suite needs it, so it must still be there, as must the project's ordinary files.
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    (tmp_path / ".godot").mkdir()
    (tmp_path / ".godot" / "cache").write_text("c", encoding="utf-8")
    seen: list[tuple[str, bool, bool, bool]] = []

    def isolate(copy_dir: str, token: str) -> None:
        copy = Path(copy_dir)
        seen.append(
            (
                token,
                (copy / ".git").exists(),
                (copy / ".godot" / "cache").is_file(),
                (copy / "f.gd").is_file(),
            )
        )
        (copy / "ISOLATED").write_text(token, encoding="utf-8")

    adapter = replace(ADAPTER, isolate_copy=isolate, release_copy=lambda token: None)
    _run(
        str(tmp_path),
        path,
        _TWO_RUNNABLE,
        RefusesAnUnisolatedCopy(str(tmp_path), kill_marker=">=", sentinel="ISOLATED"),
        adapter=adapter,
        jobs=2,
    )
    kinds = {"baseline" if token.endswith("-baseline") else "worker" for token, *_ in seen}
    assert kinds == {"baseline", "worker"}, f"expected both copy kinds, got {seen}"
    assert all(rest == [False, True, True] for _, *rest in seen), (
        f"a copy held .git, or lost .godot or the project's files: {seen}"
    )
    assert (tmp_path / ".git" / "HEAD").is_file(), "the original project's .git was touched"


def test_a_copy_that_cannot_be_made_waits_for_the_workers_already_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Starting the workers is a loop, and it can fail part way through: a disk that fills up, a
    # file the copy cannot read. Everything that cleans up after a parallel run used to sit after
    # that loop, so an exception in it fell straight out of the `with` block that deletes the
    # temporary tree — out from under the workers already reading from it, with their isolation
    # never released. Both now happen in a `finally`.
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    adapter, isolated, released = _recording_isolation("ISOLATED")
    real_copytree = loop_mod.shutil.copytree

    def copytree_that_fails_on_the_second_worker(*args: Any, **kwargs: Any) -> Any:
        # Keyed on the destination, not on a call count: the baseline takes an isolated copy of its
        # own before the first worker does, so counting calls would now blow up the baseline's copy
        # instead and this test would pass while checking nothing about the worker loop.
        if Path(args[1]).name == "w1":
            raise OSError("no space left on device")
        return real_copytree(*args, **kwargs)

    monkeypatch.setattr(loop_mod.shutil, "copytree", copytree_that_fails_on_the_second_worker)
    with pytest.raises(OSError, match="no space left on device"):
        _run(
            str(tmp_path),
            path,
            _TWO_RUNNABLE,
            RefusesAnUnisolatedCopy(str(tmp_path), kill_marker=">=", sentinel="ISOLATED"),
            adapter=adapter,
            jobs=2,
        )
    # The baseline's own isolated copy comes first and is released before the workers start, so
    # what is left here is worker 0: the second worker's copy never happened, so nothing isolated
    # it. Both of the two that did get isolated are released, which is the thing under test.
    workers = [token for _, token in isolated if "baseline" not in token]
    assert len(workers) == 1, f"the second copy never happened, so nothing isolated it: {isolated}"
    assert released == [token for _, token in isolated], (
        f"isolated {isolated}, released {released}: the first worker was left unreleased"
    )


#: The file an isolated copy carries in `_isolation_with_private_state`, naming that copy's own
#: private stand-in for the state a test run keeps outside the project directory. A project the
#: adapter never isolated has no such file, so it reads the shared one.
_STATE_POINTER = "WHERE_MY_STATE_IS"


@dataclass
class NeedsStateOutsideTheProject:
    """A runner whose suite is green only where the state it reads from *outside* the project is.

    This is the engine-level model of what the live parallel gate drives with a real Godot: a suite
    that reads a file under ``user://`` which no test in the run creates. ``user://`` sits outside
    the project directory, so copying the project does not carry it, and a copy the adapter gave a
    ``user://`` of its own gets a fresh and empty one.

    Red here is red for a reason that has nothing to do with the mutant, which is exactly what
    makes every mutant a false KILL if the run is allowed to carry on.
    """

    shared_state: Path
    kill_marker: str
    seen: list[str] = field(default_factory=list)
    tests: int = 3

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.seen.append(project_dir)
        pointer = Path(project_dir) / _STATE_POINTER
        state = (
            Path(pointer.read_text(encoding="utf-8")) if pointer.is_file() else self.shared_state
        )
        if not (state / "seed.txt").is_file():
            return SuiteResult(tests=self.tests, failures=self.tests, errors=0)
        content = (Path(project_dir) / "f.gd").read_text(encoding="utf-8")
        return SuiteResult(tests=self.tests, failures=int(self.kill_marker in content), errors=0)


def _isolation_with_private_state(root: Path) -> tuple[Adapter, list[str], list[str]]:
    """An adapter whose isolation gives each copy a private, EMPTY stand-in for ``user://``.

    What the GDScript adapter really does, with the two Godot settings swapped for a file naming a
    directory, so this runs under `verify` with no Godot anywhere. Returns both token logs, because
    a baseline that fails must still release what its isolation created.
    """
    isolated: list[str] = []
    released: list[str] = []

    def isolate(copy_dir: str, token: str) -> None:
        isolated.append(token)
        private = root / token
        private.mkdir(parents=True, exist_ok=True)
        (Path(copy_dir) / _STATE_POINTER).write_text(str(private), encoding="utf-8")

    def release(token: str) -> None:
        released.append(token)
        shutil.rmtree(root / token, ignore_errors=True)

    return replace(ADAPTER, isolate_copy=isolate, release_copy=release), isolated, released


def test_a_serial_baseline_runs_where_a_serial_run_mutates(tmp_path: Path) -> None:
    # `--jobs 1` evaluates every mutant in the project directory, so the baseline belongs there
    # too: a suite that reads state outside the project is green, and the run reports the survivors
    # it really has. Isolating this baseline would refuse a run that works.
    project = tmp_path / "project"
    project.mkdir()
    shared = tmp_path / "shared-state"
    shared.mkdir()
    (shared / "seed.txt").write_text("written by hand, long before this run", encoding="utf-8")
    path = _write(project, "f.gd", _TWO_RUNNABLE)
    adapter, isolated, released = _isolation_with_private_state(tmp_path / "private")
    runner = NeedsStateOutsideTheProject(shared, kill_marker=">=")
    result = _run(str(project), path, _TWO_RUNNABLE, runner, adapter=adapter, jobs=1)
    assert runner.seen[0] == str(project), f"the baseline did not run in the project: {runner.seen}"
    assert isolated == [] and released == [], f"a serial run isolates nothing: {isolated}"
    assert Verdict.SURVIVED in {v for *_, v in _outcome_key(result)}


@dataclass
class ReadsGit:
    """A runner whose suite is green only where the project's own `.git` is, like a harness that
    runs `git describe` or `test -d .git` under ``--runner command``."""

    kill_marker: str
    seen: list[str] = field(default_factory=list)
    tests: int = 3

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.seen.append(project_dir)
        if not (Path(project_dir) / ".git").is_dir():
            return SuiteResult(tests=self.tests, failures=self.tests, errors=0)
        content = (Path(project_dir) / "f.gd").read_text(encoding="utf-8")
        return SuiteResult(tests=self.tests, failures=int(self.kill_marker in content), errors=0)


def test_a_parallel_baseline_names_git_when_the_suite_reads_it(tmp_path: Path) -> None:
    # Every copy leaves `.git` out, so a suite that reads it is green in the project directory and
    # red in the baseline's copy. The message has to name `.git` as the cause, or it blames state
    # outside the project that this suite never touches.
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    serial = ReadsGit(kill_marker=">=")
    adapter = replace(
        ADAPTER, isolate_copy=lambda copy_dir, token: None, release_copy=lambda t: None
    )
    result = _run(str(tmp_path), path, _TWO_RUNNABLE, serial, adapter=adapter, jobs=1)
    assert serial.seen[0] == str(tmp_path), f"a serial baseline left the project: {serial.seen}"
    assert Verdict.SURVIVED in {v for *_, v in _outcome_key(result)}
    parallel = ReadsGit(kill_marker=">=")
    with pytest.raises(BaselineFailed) as excinfo:
        _run(str(tmp_path), path, _TWO_RUNNABLE, parallel, adapter=adapter, jobs=2)
    message = str(excinfo.value)
    causes = "reads .git, such a link, or something out there"
    assert causes in message, f"the message omits a cause: {message}"
    rule = "without any .git (folder or file) or any link that can't be followed"
    assert rule in message, f"no copy rule: {message}"
    assert "--jobs 1" in message, f"the message omits the way out: {message}"
    assert len(parallel.seen) == 1 and parallel.seen[0] != str(tmp_path), parallel.seen


def test_a_parallel_baseline_refuses_a_suite_that_reads_state_no_test_creates(
    tmp_path: Path,
) -> None:
    # The whole defect, in one test. `--jobs N` evaluates every mutant in an isolated copy, whose
    # state outside the project starts empty. A suite that reads state it never created is green in
    # the project directory and red in every worker, and a red suite is a KILL — so a baseline
    # measured in the project directory let the run score 100% with no survivors while nothing was
    # tested (measured with real Godot: `--jobs 1` 0.0% and two survivors, `--jobs 4` 100.0% and
    # none). The baseline now runs where the mutants run, so it goes red and the run stops.
    project = tmp_path / "project"
    project.mkdir()
    shared = tmp_path / "shared-state"
    shared.mkdir()
    (shared / "seed.txt").write_text("written by hand, long before this run", encoding="utf-8")
    path = _write(project, "f.gd", _TWO_RUNNABLE)
    adapter, isolated, released = _isolation_with_private_state(tmp_path / "private")
    runner = NeedsStateOutsideTheProject(shared, kill_marker=">=")
    with pytest.raises(BaselineFailed) as excinfo:
        _run(str(project), path, _TWO_RUNNABLE, runner, adapter=adapter, jobs=4)
    message = str(excinfo.value)
    # `repr`, because the message builds the path with `!r` and a Windows path's backslashes come
    # back doubled. Comparing the plain string is a check no correct implementation can satisfy on
    # the platform this is developed on.
    assert repr(str(project)) in message, f"the failure must name the project: {message}"
    # The isolation is the only thing that makes this baseline red, so the message has to name it,
    # and has to name the way out. A reader whose suite passes everywhere they try it has nothing
    # to go on otherwise.
    assert message.endswith(_ISOLATED_BASELINE_NOTE), (
        f"the failure does not carry the isolated-copy note, whole: {message}"
    )
    # The note's opening spelled out here rather than compared against the constant: a check that
    # reads the very constant it is checking cannot fail, however that constant gets rewritten.
    # This sentence is the one the whole fix exists to say, so it is worth a literal.
    assert _ISOLATED_BASELINE_NOTE.startswith(" The baseline ran in an isolated copy of the "), (
        f"the note stopped naming the isolation: {_ISOLATED_BASELINE_NOTE}"
    )
    assert "--jobs 1" in _ISOLATED_BASELINE_NOTE, "the note stopped naming the way out"
    assert len(runner.seen) == 1, f"the run went on past a red baseline: {runner.seen}"
    assert runner.seen[0] != str(project), "the baseline ran in the project, not an isolated copy"
    assert released == isolated, f"the failed baseline left its isolation behind: {isolated}"
    assert len(isolated) == 1, f"only the baseline was isolated: {isolated}"
    assert not (tmp_path / "private").is_dir() or not list((tmp_path / "private").iterdir()), (
        "the failed baseline's private state was not cleaned up"
    )


def test_a_parallel_baseline_keeps_passing_a_suite_that_needs_nothing_outside(
    tmp_path: Path,
) -> None:
    # The other half of the pair, and the one that stops the fix from being a refusal machine: a
    # suite that depends on nothing outside the project is green in an isolated copy, so `--jobs`
    # still runs and still reaches the serial verdicts.
    project = tmp_path / "project"
    project.mkdir()
    path = _write(project, "f.gd", _TWO_RUNNABLE)
    adapter, isolated, released = _isolation_with_private_state(tmp_path / "private")
    runner = ProjectRelMarkerRunner("f.gd", ">=")
    serial = _run(str(project), path, _TWO_RUNNABLE, runner, adapter=adapter)
    parallel = _run(str(project), path, _TWO_RUNNABLE, runner, adapter=adapter, jobs=4)
    assert _outcome_key(parallel) == _outcome_key(serial)
    # Every copy that was isolated was released, and one of them was the baseline's: the serial
    # run isolates nothing, so a parallel run's log is the baseline plus one token per worker.
    assert released == isolated, f"isolated {isolated}, released {released}"
    assert sum("baseline" in token for token in isolated) == 1, (
        f"a parallel run isolates exactly one baseline copy: {isolated}"
    )
    assert len(isolated) > 1, f"no worker copy was isolated at all: {isolated}"


@pytest.mark.parametrize(
    ("jobs", "jobs_auto", "inside", "expected"),
    [
        # Serial: the mutants run in the project directory, so the baseline must as well.
        (1, False, True, False),
        (1, True, True, False),
        # Parallel: the mutants run in isolated copies, so the baseline must too.
        (2, False, True, True),
        (8, True, True, True),
        # `--jobs auto` drops to serial for a source outside the project and runs those mutants in
        # the project directory, so an isolated baseline there would refuse a run that works.
        (8, True, False, False),
        # An explicit `--jobs N` raises for that source instead of downgrading, so it keeps the
        # isolated baseline: the user asked for isolation by name.
        (8, False, False, True),
    ],
)
def test_baseline_isolation_follows_where_the_mutants_will_actually_run(
    tmp_path: Path, jobs: int, jobs_auto: bool, inside: bool, expected: bool
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    path = str((project if inside else tmp_path) / "f.gd")
    assert _baseline_needs_isolation(str(project), (path,), jobs, jobs_auto) is expected


def test_a_mixed_multi_file_auto_run_isolates_the_baseline(tmp_path: Path) -> None:
    # One file inside the project and one outside, under `--jobs auto`: the inside file's mutants
    # run in isolated copies and the outside file's run in the project directory, so no single
    # baseline matches both. It isolates, which is the safe direction of the two — a baseline
    # stricter than one path needs stops the run and says why, while a laxer one hands back a score
    # for a run whose every worker was red.
    project = tmp_path / "project"
    project.mkdir()
    paths = (str(project / "inside.gd"), str(tmp_path / "outside.gd"))
    assert _baseline_needs_isolation(str(project), paths, 8, True) is True
    # Every path outside is the case that downgrades wholesale, and it must not isolate.
    assert _baseline_needs_isolation(str(project), paths[1:], 8, True) is False


def test_parallel_gives_every_worker_the_unscaled_budget(tmp_path: Path) -> None:
    # Soundness on the timeout axis, the other way round from how it used to be argued. The budget
    # used to be multiplied by the worker count, on the reasoning that W workers contend so each
    # suite runs ~Wx slower. Measured on a real project, eight concurrent Godot processes cost 28%,
    # not 700%, and the multiplier cancelled the parallelism on exactly the mutants that hang. The
    # contention allowance now lives in the budget's constant, and a mutant that still runs long is
    # re-run before it is called a hang (docs/decisions/0020).
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"  # 3 runnable mutants
    path = _write(tmp_path, "f.gd", src)
    runner = TimeoutRecordingRunner()
    run(str(tmp_path), path, src, runner, timeout=5.0, jobs=2)
    baseline, *mutant_timeouts = runner.seen
    assert baseline is None  # the baseline still uses the runner's own budget
    assert len(mutant_timeouts) == 3  # every mutant ran
    assert all(t == 5.0 for t in mutant_timeouts)  # 5.0, not 5.0 x min(jobs=2, mutants=3)


def test_load_average_allows_more_workers_with_no_getloadavg_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Windows has no os.getloadavg at all (not merely raise-y) — the platform gdmutant treats as a
    # real deployment target must still get a plain answer, not a crash.
    monkeypatch.delattr(os, "getloadavg", raising=False)
    assert _load_average_allows_more_workers(4.0) is True


def test_load_average_allows_more_workers_below_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (1.0, 1.0, 1.0), raising=False)
    assert _load_average_allows_more_workers(4.0) is True


def test_load_average_blocks_more_workers_at_or_above_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (4.0, 4.0, 4.0), raising=False)
    assert _load_average_allows_more_workers(4.0) is False


def test_load_average_allows_more_workers_when_getloadavg_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A platform that HAS getloadavg but can't answer right now (OSError is documented) must fail
    # open, the same as no signal at all — never block a run over the tool's own uncertainty.
    def boom() -> tuple[float, float, float]:
        raise OSError("load average unavailable")

    monkeypatch.setattr(os, "getloadavg", boom, raising=False)
    assert _load_average_allows_more_workers(4.0) is True


def test_wait_for_load_capacity_returns_immediately_once_load_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gdmutant.engine import loop as loop_mod

    monkeypatch.setattr(loop_mod, "_load_average_allows_more_workers", lambda threshold: True)

    def polled(seconds: float) -> None:
        # Fails at the first poll: a wait that kept polling with capacity there would otherwise
        # spin until its 30 s cap, a timeout in the self sweep rather than a kill (GM-51).
        raise AssertionError(f"polled for {seconds} s although capacity was already there")

    monkeypatch.setattr(loop_mod.time, "sleep", polled)
    _wait_for_load_capacity(4.0)


def test_wait_for_load_capacity_gives_up_after_the_bounded_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Never blocks forever under sustained load (unlike `make -l`, which can defer a job
    # indefinitely) — "looks hung" is already the #1 documented reason people abandon a run.
    from gdmutant.engine import loop as loop_mod

    monkeypatch.setattr(loop_mod, "_load_average_allows_more_workers", lambda threshold: False)
    monkeypatch.setattr(loop_mod, "_LOAD_THROTTLE_MAX_WAIT_SECS", 0.05)
    monkeypatch.setattr(loop_mod, "_LOAD_THROTTLE_POLL_SECS", 0.01)
    started = time.monotonic()
    _wait_for_load_capacity(4.0)
    assert time.monotonic() - started < 2.0  # bounded, not indefinite


def test_jobs_auto_holds_off_every_worker_but_the_first_under_load(tmp_path: Path) -> None:
    # --jobs auto (jobs_auto=True) must check load before starting worker 1 and up, but never
    # before worker 0 — an auto run should never do LESS than a serial one would.
    from gdmutant.engine import loop as loop_mod

    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"  # 3 runnable mutants
    path = _write(tmp_path, "f.gd", src)
    calls: list[float] = []
    original = loop_mod._wait_for_load_capacity

    def counting(threshold: float) -> None:
        calls.append(threshold)
        original(threshold)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(loop_mod, "_wait_for_load_capacity", counting)
        m.setattr(loop_mod, "_load_average_allows_more_workers", lambda threshold: True)
        run(str(tmp_path), path, src, TimeoutRecordingRunner(), jobs=3, jobs_auto=True)
    # worker_count = min(jobs=3, mutants=3) = 3 workers, so 2 are checked (index 1 and 2), never 0.
    assert len(calls) == 2


def test_explicit_jobs_never_throttles_even_with_more_workers_than_cores(tmp_path: Path) -> None:
    # An explicit --jobs N (jobs_auto=False, the default) must behave exactly as every prior
    # release did: no load check at all, ever — only 'auto' opts in to throttling.
    from gdmutant.engine import loop as loop_mod

    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"  # 3 runnable mutants
    path = _write(tmp_path, "f.gd", src)
    calls: list[float] = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr(loop_mod, "_wait_for_load_capacity", lambda threshold: calls.append(threshold))
        run(str(tmp_path), path, src, TimeoutRecordingRunner(), jobs=3)
    assert calls == []


def test_a_parallel_worker_is_given_the_same_budget_a_serial_run_would_give(
    tmp_path: Path,
) -> None:
    # The budget a `--jobs N` worker actually enforces is the serial one, unscaled. It used to be
    # multiplied by the worker count, which made N hanging mutants across N workers cost exactly
    # what running them one at a time would have (see `_run_mutants_parallel`). Checked against a
    # real parallel run rather than against the arithmetic alone, because the arithmetic living in
    # the right place proves nothing about which number reaches the runner.
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"  # 3 runnable mutants
    path = _write(tmp_path, "f.gd", src)

    parallel = TimeoutRecordingRunner()
    run(str(tmp_path), path, src, parallel, timeout=5.0, jobs=2)
    serial = TimeoutRecordingRunner()
    run(str(tmp_path), path, src, serial, timeout=5.0)

    _, *under_jobs = parallel.seen  # drop the baseline, which uses the runner's own budget
    _, *alone = serial.seen
    assert under_jobs and all(t == 5.0 for t in under_jobs)
    assert under_jobs == alone


def test_parallel_classifies_an_invalid_mutant_like_serial(tmp_path: Path) -> None:
    # The INVALID (NF-5) branch must resolve identically under --jobs: a mutant that doesn't parse
    # is never run, in parallel just as in serial.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    bad = TableOperator("bad", {">": ("))",)})  # unparseable GDScript
    serial_dir = tmp_path / "serial"
    serial_dir.mkdir()
    sp = _write(serial_dir, "f.gd", src)
    serial = run(str(serial_dir), sp, src, ProjectRelMarkerRunner("f.gd", "ZZZ"), catalog=(bad,))
    par_dir = tmp_path / "parallel"
    par_dir.mkdir()
    pp = _write(par_dir, "f.gd", src)
    parallel = run(
        str(par_dir), pp, src, ProjectRelMarkerRunner("f.gd", "ZZZ"), catalog=(bad,), jobs=2
    )
    assert _outcome_key(parallel) == _outcome_key(serial)
    assert [v for *_, v in _outcome_key(parallel)] == [Verdict.INVALID]


def test_parallel_apply_error_propagates(tmp_path: Path) -> None:
    # Applying a mutant (gdtoolkit) runs single-threaded in the parallel path's serial pre-pass —
    # NOT thread-safe, so it must not run in workers. If it raises, that propagates straight out
    # (no worker has started yet), so a real adapter bug fails loud.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)

    def fake_generate(p: str, s: str, _catalog: object) -> tuple[Mutant, ...]:
        return (Mutant(p, Span(2, 9, 2, 10), "comparison", ">", ">="),)

    def fake_apply(_mutant: Mutant, _source: str) -> tuple[str, bool]:
        raise RuntimeError("apply boom")

    adapter = Adapter(
        generate_mutants=fake_generate,
        apply_mutant=fake_apply,
        isolate_copy=shares_nothing,
        release_copy=releases_nothing,
    )
    with pytest.raises(RuntimeError, match="apply boom"):
        _run(
            str(tmp_path),
            path,
            src,
            ProjectRelMarkerRunner("f.gd", "ZZZ"),
            adapter=adapter,
            jobs=2,
        )


def test_parallel_worker_run_error_is_reraised_in_the_main_thread(tmp_path: Path) -> None:
    # A BaseException raised inside a worker's test run (which _run_one's `except Exception`
    # deliberately does NOT swallow) must be captured and re-raised on the main thread — never lost
    # in a dead worker, which would silently drop a mutant from the report.
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)

    class WorkerBoom(BaseException):
        pass

    @dataclass
    class BoomRunner:
        calls: int = 0

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            self.calls += 1
            if self.calls == 1:
                return SuiteResult(tests=1, failures=0, errors=0)  # baseline passes
            raise WorkerBoom("worker boom")

    with pytest.raises(WorkerBoom, match="worker boom"):
        run(str(tmp_path), path, src, BoomRunner(), jobs=2)


def test_a_run_restores_the_file_byte_for_byte_including_its_line_endings(
    tmp_path: Path,
) -> None:
    # _run_one's finally-block promises "never leave the project mutated". That promise was only
    # true at the TEXT level: source arrives normalised to LF (read_text does that), and write_text
    # translates LF back to os.linesep -- so on Windows every run silently rewrote the target with
    # CRLF. Against a project declaring `eol=lf` in .gitattributes, that leaves each mutated file
    # permanently "modified" with an empty diff.
    #
    # Asserting on bytes rather than text is what makes this catch the bug at all.
    #
    # This test and its LF twin below are a PAIR, and neither is redundant: each catches the
    # regression on the platform where the other cannot. Verified by reverting the fix:
    #   - here (CRLF fixture): fails on Linux/macOS, where write_text would restore LF into a
    #     file that should be CRLF. On Windows the bug accidentally produces the right answer,
    #     so this one passes there.
    #   - the LF twin: fails on Windows, where write_text turns LF into CRLF.
    # CI runs Linux, so this is the one that guards the build; the twin guards the dev machine.
    # Deleting either leaves half the platforms unprotected.
    path = tmp_path / "crlf.gd"
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_bytes(src.replace("\n", "\r\n").encode("utf-8"))
    before = path.read_bytes()
    assert b"\r\n" in before  # fixture sanity: the file really is CRLF

    result = run(str(tmp_path), str(path), src, MarkerRunner(str(path), "a >= b"))

    assert result.outcomes, "expected the loop to have produced and run mutants"
    assert path.read_bytes() == before, "the run did not restore the file byte-for-byte"


def test_a_file_that_mixes_line_endings_gets_each_one_back(tmp_path: Path) -> None:
    # One CRLF used to turn every line of the file into CRLF, for the mutants and for good.
    path = tmp_path / "mixed.gd"
    before = b"var a = 1\r\nvar b = 2\nfunc f(a, b) -> bool:\r\treturn a > b\r\n"
    path.write_bytes(before)
    source = path.read_text(encoding="utf-8")
    seen: list[bytes] = []

    class Reads(MarkerRunner):
        def run(self, project_dir: str, *, timeout: float | None = None) -> SuiteResult:
            seen.append(path.read_bytes())
            return super().run(project_dir, timeout=timeout)

    run(str(tmp_path), str(path), source, Reads(str(path), "a >= b"))

    assert path.read_bytes() == before
    assert before.replace(b"a > b", b"a >= b") in seen


def test_a_byte_order_mark_is_kept_in_every_mutant_and_after_the_run(tmp_path: Path) -> None:
    path = tmp_path / "marked.gd"
    before = b"\xef\xbb\xbffunc f(a, b) -> bool:\r\n\treturn a > b\r\n"
    path.write_bytes(before)
    source = path.read_text(encoding="utf-8-sig")  # what the CLI hands over
    seen: list[bytes] = []

    class Reads(MarkerRunner):
        def run(self, project_dir: str, *, timeout: float | None = None) -> SuiteResult:
            seen.append(path.read_bytes())
            return super().run(project_dir, timeout=timeout)

    run(str(tmp_path), str(path), source, Reads(str(path), "a >= b"))

    assert path.read_bytes() == before
    assert before.replace(b"a > b", b"a >= b") in seen


def test_a_file_that_cannot_be_read_has_no_byte_order_mark() -> None:
    assert _byte_order_mark(Path("no", "such", "file.gd")) == ""


def test_a_mutant_with_another_line_count_gets_one_kind_of_ending() -> None:
    # No operator adds or deletes a line today. It must still be written whole, not crash the run.
    assert _with_endings("a\nb\nc\n", "a\nc\n", ["\n", "\r\n"]) == "a\r\nb\r\nc\r\n"
    assert _with_endings("a\n", "a\nc\n", ["\n", "\r\n"]) == "a\r\n"


@pytest.mark.parametrize(
    ("endings", "written"),
    [([], "a\nb\n"), (["\n"], "a\nb\n"), (["\n", "\r\n", "\n"], "a\r\nb\r\n")],
    ids=["unreadable", "changed, LF", "changed, some CRLF"],
)
def test_endings_that_do_not_fit_the_source_fall_back_to_one_kind(
    endings: list[str], written: str
) -> None:
    # The file is gone, or an editor saved it after gdmutant read it. The write goes ahead anyway.
    assert _with_endings("a\nb\n", "a\nb\n", endings) == written


def test_line_endings_of_a_file_that_cannot_be_read_are_none() -> None:
    assert _line_endings(Path("no", "such", "file.gd")) == []


def test_an_lf_file_stays_lf_after_a_run(tmp_path: Path) -> None:
    # The other direction: preserving CRLF must not mean introducing it. A project that is LF on
    # disk has to come back LF, whatever OS the run happened on.
    path = tmp_path / "lf.gd"
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_bytes(src.encode("utf-8"))
    before = path.read_bytes()

    run(str(tmp_path), str(path), src, MarkerRunner(str(path), "a >= b"))

    after = path.read_bytes()
    assert b"\r\n" not in after, "an LF file must not gain carriage returns"
    assert after == before


# --- A worker only ever writes inside its own copy of the project ----------------------------
#
# `--jobs N` gives each worker a private copy of the project and mutates the file inside it. The
# address it wrote to was the source's path taken relative to the project, used as-is -- so a
# source that was not under the project produced one beginning with "..", and the worker wrote
# through its own copy and out the other side. The mutation then never reached the copy the tests
# were about to run against, and every mutant came back SURVIVED.


#: A one-comparison source, so the parallel tests below produce a small, predictable mutant set.
SAFE_SRC = "func f(a, b) -> bool:\n\treturn a > b\n"


def _project_and_outside_source(tmp_path: Path) -> tuple[Path, Path]:
    """A project directory, and a .gd file that is its sibling rather than inside it."""
    project = tmp_path / "godot-project"
    project.mkdir()
    (project / "project.godot").write_text("[application]\n", encoding="utf-8")
    outside = tmp_path / "shared.gd"
    outside.write_text("func f(a, b) -> bool:\n\treturn a > b\n", encoding="utf-8")
    return project, outside


def test_a_source_outside_the_project_is_refused_rather_than_written_outside_the_copy(
    tmp_path: Path,
) -> None:
    # The regression test. Against the old address arithmetic this run finished quietly and
    # reported every mutant as SURVIVED -- a false survivor report, which is the single worst
    # thing this tool can produce -- while writing the mutants to a path outside every worker's
    # copy. Refusing is the honest answer: there is no copy of this file to isolate.
    project, outside = _project_and_outside_source(tmp_path)
    src = outside.read_text(encoding="utf-8")

    with pytest.raises(SourceOutsideProject, match="is not inside the project directory") as exc:
        run(str(project), str(outside), src, ProjectDirRecordingRunner(), jobs=4)
    # Named the way the "mutating ..." line printed just before it names the file. On POSIX the
    # two forms are equal, so the second check only bites on Windows.
    assert str(exc.value).startswith(f"{outside.as_posix()} is not inside")
    if str(outside) != outside.as_posix():
        assert str(outside) not in str(exc.value)


def test_the_refusal_says_how_to_proceed(tmp_path: Path) -> None:
    # A dead end with no way out is barely better than the wrong answer it replaced.
    project, outside = _project_and_outside_source(tmp_path)

    with pytest.raises(SourceOutsideProject) as caught:
        run(
            str(project),
            str(outside),
            outside.read_text(encoding="utf-8"),
            ProjectDirRecordingRunner(),
            jobs=2,
        )

    message = str(caught.value)
    assert "--project" in message
    assert "serially" in message


def test_a_source_on_another_drive_is_refused_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows only: a source and a project on different drives have no relative path at all, and
    # the old call raised a bare ValueError straight out of the run. Simulated rather than
    # requiring a second drive, so it guards the behaviour on every platform CI runs.
    project, outside = _project_and_outside_source(tmp_path)

    def no_common_root(self: Path, *args: object) -> Path:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(Path, "relative_to", no_common_root)
    with pytest.raises(SourceOutsideProject):
        run(
            str(project),
            str(outside),
            outside.read_text(encoding="utf-8"),
            ProjectDirRecordingRunner(),
            jobs=2,
        )


def test_a_source_inside_the_project_still_runs_in_parallel(tmp_path: Path) -> None:
    # The containment check must not cost the feature it protects: the ordinary layout, where the
    # source lives under the project, keeps working and each worker gets its own copy.
    project = tmp_path / "godot-project"
    (project / "src").mkdir(parents=True)
    inside = project / "src" / "player.gd"
    src = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"
    inside.write_text(src, encoding="utf-8")
    runner = ProjectDirRecordingRunner()

    result = run(str(project), str(inside), src, runner, jobs=2)

    assert result.outcomes, "the source should produce mutants"
    assert inside.read_text(encoding="utf-8") == src, "the real source must come back unchanged"
    worker_dirs = {seen for seen in runner.seen if seen != str(project)}
    assert worker_dirs, "mutants should have run in worker copies, not the real project"
    assert all(str(project) not in d or Path(d) != project for d in worker_dirs)


def test_a_source_outside_the_project_still_runs_serially(tmp_path: Path) -> None:
    # Serial evaluation mutates the real file in place and never needed a copy, so it is not
    # affected -- the refusal is scoped to the parallel path, not a new restriction on the tool.
    project, outside = _project_and_outside_source(tmp_path)
    src = outside.read_text(encoding="utf-8")

    result = run(str(project), str(outside), src, MarkerRunner(str(outside), "a >= b"))

    assert result.killed == 1
    assert outside.read_text(encoding="utf-8") == src


def test_a_deeply_nested_project_cannot_walk_back_onto_the_real_source_file(
    tmp_path: Path,
) -> None:
    # The worst case, and the reason this is not merely untidy. The `..` chain is as long as the
    # source's distance from the project, so a deeply nested --project produces more of them than
    # the temporary directory has depth. The walk then clamps at the drive (or filesystem) root and
    # the tail rebuilds the source's own absolute path -- so the write lands on the REAL file,
    # every worker races on it at once, and "never leave the project mutated" is void.
    real = tmp_path / "player.gd"
    src = SAFE_SRC
    real.write_text(src, encoding="utf-8")
    deep = tmp_path / "a" / "b" / "c" / "d" / "e" / "f" / "g" / "h" / "project"
    deep.mkdir(parents=True)

    with pytest.raises(SourceOutsideProject):
        run(str(deep), str(real), src, ProjectDirRecordingRunner(), jobs=4)

    assert real.read_text(encoding="utf-8") == src


# --- The source file is only ever replaced whole (crash-safe restore) -------------------------
#
# A mutation run rewrites the user's own source twice per mutant, and spends nearly all of its
# time between those two writes. Writing in place emptied the file before putting anything back,
# so a hard kill, a power cut, or a Ctrl-C landing in that window destroyed it. `_write_source`
# now stages the bytes in a sibling temporary file and renames it over the target, so the path
# always holds one complete version or the other.


class ProcessKilled(Exception):
    """Stands in for the process dying mid-write (a hard kill, a power cut, a Ctrl-C).

    Not an `OSError`, so nothing in `_write_source`'s fallback path swallows it -- it ends the
    write where it was raised, which is what a real kill does.
    """


def _kill_on_truncating_open(target: Path, real_open: Callable[..., Any]) -> Callable[..., Any]:
    """A stand-in for `open` that kills the process the instant `target` is opened for writing.

    Opening a file for ``"w"`` empties it before a single byte can be written back, so that
    instant *is* the window in which the user's source exists nowhere on disk. This stand-in makes
    the window fatal, so a write that still has one cannot pass.
    """

    def opener(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, Path)) and Path(file) == target and "w" in mode:
            real_open(file, mode, *args, **kwargs).close()  # truncate, as the real call would
            raise ProcessKilled("killed mid-write")
        return real_open(file, mode, *args, **kwargs)

    return opener


def test_a_write_never_opens_the_source_file_in_a_truncating_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The regression test, and the whole guarantee in one line: there is no moment at which the
    # user's source file has been emptied and not yet rewritten. The stand-in above makes any such
    # moment fatal.
    #
    # Against the old in-place write this fails outright -- the write opens the target for "w",
    # the stand-in fires, and the file is left at zero bytes, which is what a hard kill did to real
    # source code. The staged write opens only a sibling temporary file and renames it over the
    # target, so the stand-in never fires and the new content arrives whole.
    path = tmp_path / "player.gd"
    path.write_text("func f(a, b) -> bool:\n\treturn a > b\n", encoding="utf-8", newline="")
    mutated = "func f(a, b) -> bool:\n\treturn a >= b\n"

    monkeypatch.setattr("builtins.open", _kill_on_truncating_open(path, open))
    _write_source(path, mutated)
    monkeypatch.undo()

    assert path.read_text(encoding="utf-8") == mutated


def test_a_write_keeps_the_targets_permission_bits(tmp_path: Path) -> None:
    # A temporary file is created private to its owner. Renaming it over the target without
    # copying the target's mode across would silently tighten the source file's permissions -- a
    # file the whole team could read becoming owner-only, as a side effect of a test run.
    path = tmp_path / "modes.gd"
    path.write_text("func f(a, b) -> bool:\n\treturn a > b\n", encoding="utf-8", newline="")
    os.chmod(path, 0o644)
    before = stat.S_IMODE(path.stat().st_mode)

    _write_source(path, "func f(a, b) -> bool:\n\treturn a >= b\n")

    assert stat.S_IMODE(path.stat().st_mode) == before


def test_a_completed_run_leaves_no_temporary_file_behind(tmp_path: Path) -> None:
    # The staging file lives beside the source, inside the user's own project. A completed run
    # must leave that directory exactly as it found it -- no stray files for the game engine to
    # scan or for the user to wonder about.
    path = tmp_path / "clean.gd"
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_text(src, encoding="utf-8", newline="")

    run(str(tmp_path), str(path), src, MarkerRunner(str(path), "a >= b"))

    assert sorted(p.name for p in tmp_path.iterdir()) == ["clean.gd"]


def test_a_rename_blocked_by_another_process_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On Windows the rename fails with PermissionError while ANY other process holds the target
    # open -- even only for reading, which an editor, an antivirus scanner, or the very test
    # engine gdmutant just launched all do routinely. Those holders let go in milliseconds, so a
    # couple of retries turn the common case into a non-event instead of a degraded write.
    path = tmp_path / "locked.gd"
    path.write_text("func f(a, b) -> bool:\n\treturn a > b\n", encoding="utf-8", newline="")
    real_replace = os.replace
    attempts: list[int] = []

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError(13, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr("gdmutant.engine.loop.os.replace", flaky_replace)
    monkeypatch.setattr("gdmutant.engine.loop._REPLACE_BACKOFF", 0.0)
    _write_source(path, "func f(a, b) -> bool:\n\treturn a >= b\n")

    assert len(attempts) == 3, "the blocked rename should have been retried, not given up on"
    assert path.read_text(encoding="utf-8") == "func f(a, b) -> bool:\n\treturn a >= b\n"


def test_a_rename_that_never_unblocks_refuses_rather_than_writing_unsafely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A lock that outlasts the retries used to fall back to the plain in-place write, on the
    # reasoning that a write as unsafe as the old one still beat no write at all. It does not: the
    # fallback truncates first, so it can leave the file empty (see the persistent-fault test
    # below). Refusing with the file intact is the only answer consistent with this module's
    # promise.
    path = tmp_path / "stuck.gd"
    original = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_text(original, encoding="utf-8", newline="")

    def always_blocked(src: Any, dst: Any) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr("gdmutant.engine.loop.os.replace", always_blocked)
    monkeypatch.setattr("gdmutant.engine.loop._REPLACE_BACKOFF", 0.0)
    with pytest.raises(SourceWriteFailed, match="This write changed nothing"):
        _write_source(path, "func f(a, b) -> bool:\n\treturn a >= b\n")

    assert path.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["stuck.gd"], "no temporary file left"


def test_the_retry_budget_is_six_tries_spread_over_about_a_second_and_a_half(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The two tests above prove the retry loop retries and that it eventually gives up. Neither
    # looks at the two numbers that decide whether the retries are worth having: how many tries,
    # and how long apart. A budget that spends one try, or that sleeps zero, still passes both --
    # and so does one that stalls the run for minutes. That is not a detail. Six tries spaced by
    # waits that grow one _REPLACE_BACKOFF at a time is what makes a virus scanner or a search
    # indexer holding the file a non-event rather than a failed run, and holding the total near a
    # second and a half is what keeps a genuinely stuck file from costing that much per mutant,
    # thousands of times over.
    #
    # Both numbers are read off a lock that never lets go, because that is the only case that
    # spends the whole budget. Nothing sleeps for real: time.sleep is replaced by a recorder, so
    # the schedule is checked at its true values instead of being zeroed out for speed.
    path = tmp_path / "held.gd"
    original = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_text(original, encoding="utf-8", newline="")
    tries = 0
    waits: list[float] = []

    def always_blocked(src: Any, dst: Any) -> None:
        nonlocal tries
        tries += 1
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr("gdmutant.engine.loop.os.replace", always_blocked)
    monkeypatch.setattr("gdmutant.engine.loop.time.sleep", waits.append)

    with pytest.raises(SourceWriteFailed):
        _write_source(path, "func f(a, b) -> bool:\n\treturn a >= b\n")

    assert tries == 6, "five tries inside the retry loop, then one last one that is allowed to fail"
    assert waits == pytest.approx([0.1, 0.2, 0.3, 0.4, 0.5]), (
        "each wait is one _REPLACE_BACKOFF longer than the last, so the whole budget is 1.5s"
    )
    assert path.read_text(encoding="utf-8") == original


def test_a_persistent_write_fault_leaves_the_source_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The regression test for the defect this module exists to prevent, reached from the other
    # side. A full disk fails the staged write's flush; the old code then fell back to the plain
    # in-place write, which truncates the file BEFORE writing, so the same full disk failed that
    # write too and left the user's source at zero bytes. One fault, both paths -- they write to
    # the same filesystem, so a single cause hitting both is the expected case, not a coincidence.
    #
    # Against the fallback this test fails with the file empty: the exact outcome the PR's title
    # promises can never happen.
    path = tmp_path / "fullDisk.gd"
    original = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_text(original, encoding="utf-8", newline="")

    def disk_full(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("gdmutant.engine.loop.os.fsync", disk_full)
    with pytest.raises(SourceWriteFailed):
        _write_source(path, "func f(a, b) -> bool:\n\treturn a >= b\n")

    assert path.read_bytes() == original.encode(), "a failed write must not touch the source"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["fullDisk.gd"]


def test_a_directory_that_cannot_hold_a_temporary_file_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With no staging file there is no safe write to make, and the unsafe one is not on offer any
    # more. Refuse -- and name what is on disk rather than calling it untouched. Nothing was
    # opened, so the file is whole, but this helper is also what restores the original after a
    # mutant, and on that call "whole" means the mutant is still there.
    path = tmp_path / "notemp.gd"
    original = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_text(original, encoding="utf-8", newline="")

    def no_temp_files(*args: Any, **kwargs: Any) -> tuple[int, str]:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr("gdmutant.engine.loop.tempfile.mkstemp", no_temp_files)
    with pytest.raises(SourceWriteFailed, match="not your original"):
        _write_source(path, "func f(a, b) -> bool:\n\treturn a >= b\n")

    assert path.read_text(encoding="utf-8") == original


def test_a_read_only_source_is_refused_rather_than_replaced(tmp_path: Path) -> None:
    # A rename needs write permission on the DIRECTORY, not on the file, so the staged write would
    # happily replace a file whose permissions say "do not modify me" -- something the plain write
    # it replaces refused to do. Marking a file read-only is a deliberate instruction (Perforce
    # checkouts do it to every unopened file), so it is honoured.
    path = tmp_path / "readonly.gd"
    original = "func f(a, b) -> bool:\n\treturn a > b\n"
    path.write_text(original, encoding="utf-8", newline="")
    os.chmod(path, stat.S_IREAD)
    if os.access(path, os.W_OK):  # pragma: no cover - root ignores permission bits entirely
        pytest.skip("this account can write read-only files, so the bit proves nothing here")

    try:
        with pytest.raises(SourceWriteFailed, match="read-only"):
            _write_source(path, "func f(a, b) -> bool:\n\treturn a >= b\n")
        assert path.read_text(encoding="utf-8") == original
    finally:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)  # let tmp_path clean up


def test_a_source_that_turns_read_only_mid_mutant_says_the_mutant_is_the_one_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The read-only refusal is the third thing that raises SourceWriteFailed, and it used to be the
    # one that told the user nothing about what they were left with. It is reached from the restore
    # write as readily as from the mutate write: _write_source runs twice per mutant, so a file
    # whose read-only bit is set in the window between them fails on the way back, with the mutant
    # sitting on disk. That window is not hypothetical on a machine where Perforce reverts a
    # checkout or a build step marks generated sources read-only, and "your file is read-only" is
    # a sentence a reader takes as being about their own source.
    #
    # Driven through the real two-write sequence, so the assertion is about the case a user hits
    # rather than about one isolated call. os.access is forced rather than the bit being chmod'ed,
    # because a real chmod proves nothing under an account that ignores permission bits, and the
    # test above skips there. A test that skips where it matters is this change's own subject.
    path = tmp_path / "checkedout.gd"
    original = "func f(a, b) -> bool:\n\treturn a > b\n"
    mutant = "func f(a, b) -> bool:\n\treturn a >= b\n"
    path.write_text(original, encoding="utf-8", newline="")

    _write_source(path, mutant)  # what _run_one does first: put the mutant in

    real_access = os.access

    def read_only_now(target: Any, mode: int) -> bool:
        if Path(target) == path.resolve() and mode == os.W_OK:
            return False
        return real_access(target, mode)

    monkeypatch.setattr("gdmutant.engine.loop.os.access", read_only_now)

    with pytest.raises(SourceWriteFailed) as refusal:
        _write_source(path, original)  # what _run_one does in its finally: put it back

    assert path.read_text(encoding="utf-8") == mutant, (
        "the premise of this test: the restore failed, so the MUTANT is what is sitting there"
    )
    message = str(refusal.value)
    assert "the mutant is what is on disk now" in message, (
        "the refusal must name what the user is actually left holding"
    )
    assert "not your original" in message, "and say plainly that it is not their own source"
    assert "from git" in message, "and point at the one place the original can be got back"


def test_a_missing_target_is_still_written(tmp_path: Path) -> None:
    # The permission check and the mode copy both only apply to a file that is actually there.
    # A target that does not exist yet is simply created -- no mode to preserve, nothing to refuse.
    path = tmp_path / "brandnew.gd"

    _write_source(path, "func f(a, b) -> bool:\n\treturn a > b\n")

    assert path.read_text(encoding="utf-8") == "func f(a, b) -> bool:\n\treturn a > b\n"


def _link_or_skip(link: Path, target: str, folder: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=folder)
    except (OSError, NotImplementedError):
        pytest.skip("this platform or account cannot create symlinks")


def test_the_project_copy_leaves_out_links_it_cannot_follow_and_names_each_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`shutil.copytree` follows links, so one that leads nowhere raised, and one to a folder that
    holds it copied the project into itself until the path ran out."""
    project = tmp_path / "project"
    (project / "a" / ".git").mkdir(parents=True)
    (project / "b").mkdir()
    (project / "a" / "real.gd").write_text("real", encoding="utf-8")
    (project / "b" / "other.gd").write_text("other", encoding="utf-8")
    # These two lead somewhere, so they are copied as what they lead to.
    _link_or_skip(project / "a" / "near.gd", "real.gd")
    _link_or_skip(project / "a" / "b", os.path.join("..", "b"), folder=True)
    left_out = {
        project / "a" / "loop.gd": ("loop.gd", False),
        project / "a" / "gone.gd": ("missing.gd", False),
        project / "a" / "self": (".", True),
        project / "up": ("..", True),
    }
    for link, (target, folder) in left_out.items():
        _link_or_skip(link, target, folder)

    for n in (1, 2):
        loop_mod._copy_project(project, tmp_path / f"copy{n}")
        copied = {
            p.relative_to(tmp_path / f"copy{n}").as_posix()
            for p in (tmp_path / f"copy{n}").rglob("*")
        }
        assert copied == {"a", "a/real.gd", "a/near.gd", "a/b", "a/b/other.gd", "b", "b/other.gd"}
    assert (tmp_path / "copy1" / "a" / "near.gd").read_text(encoding="utf-8") == "real"
    warned = capsys.readouterr().err.splitlines()
    assert sorted(warned) == sorted(
        f"warning: the copies of the project this run works in leave out {link}, a link that leads "
        "nowhere or back to a folder it is in."
        for link in left_out
    )


def test_the_project_copy_ends_at_folders_that_link_to_each_other(tmp_path: Path) -> None:
    # Neither link points at a folder that holds it. Only the whole way down shows the loop.
    project = tmp_path / "project"
    for here, there in (("a", "b"), ("b", "a")):
        (project / here).mkdir(parents=True)
        (project / here / f"{here}.gd").write_text(here, encoding="utf-8")
        _link_or_skip(project / here / f"to_{there}", os.path.join("..", there), folder=True)
    loop_mod._copy_project(project, tmp_path / "copy")
    copied = {p.relative_to(tmp_path / "copy").as_posix() for p in (tmp_path / "copy").rglob("*")}
    assert copied == {
        "a",
        "a/a.gd",
        "a/to_b",
        "a/to_b/b.gd",
        "b",
        "b/b.gd",
        "b/to_a",
        "b/to_a/a.gd",
    }


def test_each_run_names_a_link_it_leaves_out_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    _link_or_skip(tmp_path / "gone.gd", "missing.gd")
    for _ in range(2):
        runner = ScriptedRunner([SuiteResult(1, 0, 0)] * 3)
        run(str(tmp_path), path, _TWO_RUNNABLE, runner, jobs=2)
        assert capsys.readouterr().err.count("gone.gd") == 1


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows folder link")
def test_the_project_copy_leaves_out_a_junction_back_into_the_project(tmp_path: Path) -> None:
    import _winapi

    project = tmp_path / "project"
    project.mkdir()
    (project / "f.gd").write_text("real", encoding="utf-8")
    _winapi.CreateJunction(str(project), str(project / "again"))
    loop_mod._copy_project(project, tmp_path / "copy")
    assert [p.name for p in (tmp_path / "copy").iterdir()] == ["f.gd"]


def test_a_symlinked_source_is_written_through_rather_than_replaced(tmp_path: Path) -> None:
    # Renaming over a symlink swaps the LINK for a regular file and leaves the file it names
    # untouched -- so a project that symlinks a shared script would have the link silently
    # destroyed and the real source never mutated, nor restored. Resolving the link first keeps
    # the behaviour the plain in-place write had, which wrote straight through it.
    real = tmp_path / "real.gd"
    real.write_text("func f(a, b) -> bool:\n\treturn a > b\n", encoding="utf-8", newline="")
    link = tmp_path / "link.gd"
    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError):  # pragma: no cover - unprivileged Windows
        pytest.skip("this platform or account cannot create symlinks")

    _write_source(link, "func f(a, b) -> bool:\n\treturn a >= b\n")

    assert link.is_symlink(), "the symlink itself must survive the write"
    assert real.read_text(encoding="utf-8") == "func f(a, b) -> bool:\n\treturn a >= b\n"


@dataclass
class SlowRunner:
    """A runner whose suite takes `cost` seconds of make-believe: it raises `SuiteTimeout` for any
    budget under that and passes for any budget over it. Its baseline run advances `clock` by
    `wall`, so the engine measures a real-looking wall-clock to decompose.

    This is the whole question a wall-clock budget cannot answer on its own. A suite that needs 40s
    and a suite that needs forever both look identical to a 20s budget — indistinguishable without
    a second, longer run."""

    cost: float
    baseline: SuiteResult
    clock: list[float]
    wall: float
    budgets: list[float | None] = field(default_factory=list)
    failing: bool = False

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        if timeout is None:  # the baseline, run on the runner's own budget
            self.clock[0] += self.wall
            return self.baseline
        self.budgets.append(timeout)
        if timeout < self.cost:
            raise SuiteTimeout(f"took longer than {timeout:g}s", timeout)
        return SuiteResult(tests=1, failures=1 if self.failing else 0, errors=0)


def _slow(
    monkeypatch: pytest.MonkeyPatch, cost: float, *, net: float = 40.0, failing: bool = False
) -> SlowRunner:
    """A `SlowRunner` on a fake clock, whose baseline takes 50s of which `net` was tests.

    The clock is what makes the decomposition real here: `TimeBudget` clamps the reported test
    time to the wall-clock it was measured against, so a baseline that returns instantly would
    have no startup to measure and every budget would land on the floor.
    """
    from gdmutant.engine import loop as loop_mod

    clock = [0.0]
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: clock[0])
    return SlowRunner(
        cost=cost, baseline=_measured_baseline(net), clock=clock, wall=50.0, failing=failing
    )


def _measured_baseline(net: float) -> SuiteResult:
    """A baseline result whose report says its tests took `net` seconds, as a real one does."""
    return SuiteResult(
        tests=1,
        failures=0,
        errors=0,
        suites=(ReportedSuite("only", tests=1, time=net, file="res://test/only.gd"),),
    )


def _one_mutant(tmp_path: Path) -> tuple[str, str]:
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    return src, _write(tmp_path, "f.gd", src)


def test_a_mutant_that_runs_long_is_re_run_before_it_is_called_a_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The mutant needs more time than the first budget allows and less than the confirmation
    # budget. Without re-running, it would be recorded as a kill. gdmutant runs it again and finds
    # out it was never hanging, so the verdict is the real one: SURVIVED.
    src, path = _one_mutant(tmp_path)
    budget = TimeBudget(net=40.0, overhead=10.0, measured=True)  # a 50s baseline, 40s of it tests
    assert budget.first() < 120.0 < budget.confirmation()  # 98.0 < 120.0 < 418.0
    runner = _slow(monkeypatch, cost=120.0)

    result = run(str(tmp_path), path, src, runner)

    assert [o.verdict for o in result.outcomes] == [Verdict.SURVIVED]
    assert result.reprieved == 1  # it would have been a false kill
    assert result.timeouts == 0
    assert runner.budgets == [budget.first(), budget.confirmation()]  # exactly two runs, no more


def test_a_mutant_that_hangs_through_both_budgets_stays_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The other half of the same rule. A real hang pays the first budget and then the confirmation
    # budget, and is recorded as a TIMEOUT that something actually checked.
    src, path = _one_mutant(tmp_path)
    runner = _slow(monkeypatch, cost=10_000.0)

    result = run(str(tmp_path), path, src, runner)

    assert [o.verdict for o in result.outcomes] == [Verdict.TIMEOUT]
    assert result.confirmed_timeouts == 1
    assert result.reprieved == 0


def test_a_confirmation_run_reports_the_verdict_it_reaches_not_just_a_reprieve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A reprieved mutant is not automatically a survivor. Whatever the second run says is the
    # answer, kills included, so the score is built from the run that finished.
    src, path = _one_mutant(tmp_path)
    runner = _slow(monkeypatch, cost=120.0, failing=True)

    result = run(str(tmp_path), path, src, runner)

    assert [o.verdict for o in result.outcomes] == [Verdict.KILLED]
    assert result.reprieved == 1


def test_a_confirmation_run_that_fails_keeps_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, path = _one_mutant(tmp_path)
    slow = _slow(monkeypatch, cost=120.0)

    @dataclass
    class BreaksWhenGivenTime(SlowRunner):
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            result = super().run(project_dir, timeout)  # a SuiteTimeout under the cost
            if timeout is not None:
                raise RuntimeError("Godot crashed late")
            return result

    runner = BreaksWhenGivenTime(slow.cost, slow.baseline, slow.clock, slow.wall)
    result = run(str(tmp_path), path, src, runner)
    (outcome,) = result.outcomes
    assert (outcome.verdict, outcome.error, outcome.over_budget) == (
        Verdict.ERROR,
        "Godot crashed late",
        True,
    )


def test_a_verdict_that_is_not_an_error_carries_no_error(tmp_path: Path) -> None:
    src, path = _one_mutant(tmp_path)
    runner = ScriptedRunner([SuiteResult(1, 0, 0), SuiteResult(1, 1, 0)])
    assert [(o.verdict, o.error) for o in run(str(tmp_path), path, src, runner).outcomes] == [
        (Verdict.KILLED, None)
    ]


def test_a_runner_error_with_no_message_is_named_by_its_type(tmp_path: Path) -> None:
    src, path = _one_mutant(tmp_path)
    runner = ScriptedRunner([SuiteResult(1, 0, 0), RuntimeError()])
    assert run(str(tmp_path), path, src, runner).outcomes[0].error == "RuntimeError"


def test_an_explicit_timeout_is_never_second_guessed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Someone who names a number meant it. The mutant runs once, on that number, and a timeout
    # there stands unconfirmed rather than quietly buying itself a longer run.
    src, path = _one_mutant(tmp_path)
    runner = _slow(monkeypatch, cost=120.0)

    result = run(str(tmp_path), path, src, runner, timeout=30.0)

    assert [o.verdict for o in result.outcomes] == [Verdict.TIMEOUT]
    assert result.confirmed_timeouts == 0  # nothing checked it, and the summary says so
    assert runner.budgets == [30.0]


def test_the_overhead_is_measured_from_the_report_not_assumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The measurement the whole formula rests on. Two baselines take the SAME wall-clock; they
    # differ only in what their reports say the tests took. The budgets must differ accordingly,
    # which is only possible if the startup is read off the report rather than guessed at.
    from gdmutant.engine import loop as loop_mod

    src, path = _one_mutant(tmp_path)

    def budget_for(net: float) -> float:
        clock = [0.0]
        monkeypatch.setattr(loop_mod.time, "monotonic", lambda: clock[0])

        @dataclass
        class Ticking:
            result: SuiteResult
            seen: list[float | None] = field(default_factory=list)

            def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
                self.seen.append(timeout)
                clock[0] += 50.0  # every run, baseline included, takes 50s of wall-clock
                return self.result if timeout is None else SuiteResult(1, 0, 0)

        runner = Ticking(_measured_baseline(net))
        run(str(tmp_path), path, src, runner)
        _, first, *_ = runner.seen
        assert first is not None
        return first

    # Same 50s wall-clock both times. 40s of tests leaves 10s of startup; 5s of tests leaves 45s.
    assert budget_for(40.0) == 2.0 * 40.0 + 8.0 + 10.0  # 98.0
    assert budget_for(5.0) == 2.0 * 5.0 + 8.0 + 45.0  # 63.0
    # And neither is the old answer, which multiplied the startup along with everything else.
    assert 2.0 * 40.0 + 8.0 + 10.0 != 10.0 * 50.0


def _coverage_with_selection(*file_sets: tuple[str, ...]) -> _RunCoverage:
    """A coverage plan whose mutants were sent to `file_sets`, and one that runs everything."""
    plans: dict[int, MutantPlan] = {index: MutantPlan(files=f) for index, f in enumerate(file_sets)}
    plans[len(file_sets)] = MutantPlan()  # a whole-suite mutant, which asks for no file's time
    return _RunCoverage(files={"f.gd": _FileCoverage(plans=plans)})


def test_the_run_says_nothing_when_per_file_budgets_work() -> None:
    # The quiet case, and the one that has to stay quiet: every file selection chose has a
    # duration, so a selected mutant really is budgeted for its own files.
    lines: list[str] = []
    budget = TimeBudget(net=10.0, overhead=2.0, per_file={"a.gd": 1.0, "b.gd": 2.0}, measured=True)
    _budget_note(budget, _coverage_with_selection(("a.gd",), ("a.gd", "b.gd")), lines.append)
    assert lines == []


def test_the_run_says_so_when_the_report_named_no_durations() -> None:
    lines: list[str] = []
    _budget_note(TimeBudget(overhead=5.0), _coverage_with_selection(("a.gd",)), lines.append)
    assert lines == [
        "budget: the baseline's report did not say how long its tests took, so the whole "
        "baseline wall-clock sets each mutant's time budget rather than the test time alone."
    ]


def test_the_run_says_so_when_a_selected_file_has_no_known_duration() -> None:
    # The failure this exists to make visible. The recorder's spelling of a test file and the
    # report's need not match, and when they do not, every selected mutant quietly falls back to
    # the whole suite's time: the run stays correct and the saving simply never happens. A
    # capability that silently does nothing is the shape this project keeps finding.
    lines: list[str] = []
    budget = TimeBudget(net=10.0, overhead=2.0, per_file={"a.gd": 1.0}, measured=True)
    _budget_note(budget, _coverage_with_selection(("a.gd", "b.gd"), ("c.gd",)), lines.append)
    assert lines == [
        "budget: 2 of the 3 test files selection chose are named differently in the baseline's "
        "report, so a selected mutant is budgeted for the whole suite's test time rather than "
        "its own files'. Verdicts are unaffected."
    ]


def test_the_budget_note_is_silent_under_an_explicit_timeout() -> None:
    # The user named a number and every mutant gets it, so neither half of the note applies.
    # Reporting that the baseline's report gave no durations would be true and misleading at once:
    # it is not what set the budget.
    lines: list[str] = []
    _budget_note(TimeBudget(fixed=30.0), _coverage_with_selection(("a.gd",)), lines.append)
    assert lines == []


def test_the_budget_note_is_silent_with_no_coverage_analysis_or_no_progress() -> None:
    # Coverage analysis off means no selection, so there is nothing about per-file budgets to say.
    # And a caller with no progress callback asked for silence.
    lines: list[str] = []
    _budget_note(TimeBudget(overhead=5.0), None, lines.append)
    assert lines == []
    _budget_note(TimeBudget(overhead=5.0), _coverage_with_selection(("a.gd",)), None)


# --- the budget read off a real baseline, and the flags that survive a second run ---------------
# Everything below was added because a mutation run found the line it covers could be changed
# with the whole suite staying green. A budget nothing pins is a budget that can be wrong.


def _reported(*suites: ReportedSuite) -> SuiteResult:
    return SuiteResult(tests=sum(s.tests for s in suites), failures=0, errors=0, suites=suites)


def test_the_budget_carries_the_reports_per_file_times() -> None:
    # Without this the whole per-file half of the budget is inert: every selected mutant falls
    # back to the whole suite's time and the run looks exactly the same.
    baseline = _reported(
        ReportedSuite("a", tests=1, time=1.0, file="res://a.gd"),
        ReportedSuite("b", tests=1, time=3.0, file="res://b.gd"),
    )
    budget = _baseline_budget(baseline, wall=10.0, timeout=None)

    assert budget.per_file == {"res://a.gd": 1.0, "res://b.gd": 3.0}
    # And the map is really used: this mutant is budgeted for a.gd alone, not for all 4 seconds.
    assert budget.first(("res://a.gd",)) == 2.0 * 1.0 + 8.0 + 6.0  # 16.0
    assert budget.first() == 2.0 * 4.0 + 8.0 + 6.0  # 22.0


def test_the_startup_floors_at_zero_when_a_report_claims_more_time_than_the_run_took() -> None:
    # A framework may report more test time than the wall-clock (tests that overlap). The startup
    # is then zero, not some minimum: inventing one would add seconds to every budget on every
    # project that does it, which is the kind of number nobody chose and nobody can defend.
    budget = _baseline_budget(_reported(ReportedSuite("a", tests=1, time=9.0)), 5.0, timeout=None)

    assert budget.net == 5.0  # clamped to the wall-clock it was measured against
    assert budget.overhead == 0.0
    assert budget.first() == 2.0 * 5.0 + 8.0 + 0.0  # 18.0


def test_any_reported_time_at_all_counts_as_measured() -> None:
    # The line between "this report said how long its tests took" and "it did not" is exactly
    # zero, and both sides of it change the whole formula. A report saying nothing must fall back
    # to multiplying the wall-clock. A report saying a fraction of a second must not: GUT really
    # does report 0.0004 s for a small suite, so a threshold anywhere above zero would switch the
    # decomposition off on a framework that supports it.
    silent = _baseline_budget(_reported(ReportedSuite("a", tests=1)), 5.0, timeout=None)
    assert silent.measured is False
    assert silent.first() == 10.0 * 5.0  # the whole wall-clock, multiplied, as it always was

    tiny = _baseline_budget(_reported(ReportedSuite("a", tests=1, time=0.5)), 5.0, timeout=None)
    assert tiny.measured is True
    assert tiny.first() == 2.0 * 0.5 + 8.0 + 4.5  # 13.5


@dataclass
class _SelectingSlow:
    """A `FileSelecting` runner whose suite needs `cost` seconds: any smaller budget times out.

    Records every (files, budget) pair it was handed, which is how a test can see *which* budget
    reached the runner rather than only what verdict came back.
    """

    cost: float
    failures: int = 0
    budgets: list[tuple[tuple[str, ...] | None, float | None]] = field(default_factory=list)

    def _answer(self, files: tuple[str, ...] | None, timeout: float | None) -> SuiteResult:
        self.budgets.append((files, timeout))
        if timeout is not None and timeout < self.cost:
            raise SuiteTimeout(f"needed {self.cost:g}s", self.cost)
        return SuiteResult(tests=2, failures=self.failures, errors=0)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        return self._answer(None, timeout)

    def run_selected(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        return self._answer(tuple(files), timeout)

    # The rest of `FileSelecting`, never reached by these tests.
    def install_windows(self, project_dir: str, recorder_dir: str) -> None: ...  # pragma: no cover
    def run_markers_files(  # pragma: no cover
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult: ...


@dataclass
class _TrustSpy:
    """Stands in for the runner a `_Trust` confirms against, and records the budget it was given.

    Separate from the runner under test on purpose: in production they are one object, and a test
    that shared them could not tell a confirmation run apart from a mutant's own run, which is the
    one thing these tests are looking at.
    """

    clean: bool = True
    budgets: list[float | None] = field(default_factory=list)

    def run_selected(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        self.budgets.append(timeout)
        return SuiteResult(tests=2, failures=0 if self.clean else 1, errors=0)

    def install_windows(self, project_dir: str, recorder_dir: str) -> None: ...  # pragma: no cover
    def run_markers_files(  # pragma: no cover
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult: ...


#: A budget where the two scopes are far apart, so a test can tell which one reached the runner.
#: first(("a.gd",)) = 15.0, confirmation = 23.0; first(None) = 73.0, confirmation = 313.0.
_SPLIT_BUDGET = TimeBudget(net=30.0, overhead=5.0, per_file={"a.gd": 1.0}, measured=True)


def _selected_mutant(tmp_path: Path, runner: object, trust: object) -> _Evaluation:
    src, path = _one_mutant(tmp_path)
    return _Evaluation(str(tmp_path), path, src, runner, _SPLIT_BUDGET, trust)  # type: ignore[arg-type]


_A_MUTANT = Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">=")
_MUTATED = "func f(a, b) -> bool:\n\treturn a >= b\n"


def test_a_selected_kill_is_confirmed_on_its_own_files_budget(tmp_path: Path) -> None:
    # The confirmation runs the same chosen test files, so it gets the budget those files earn,
    # not the whole suite's. Handing it the whole suite's would let a set that really is too slow
    # pass confirmation, and the mutant's kill would be believed off files that cannot be trusted.
    assert _SPLIT_BUDGET.first(("a.gd",)) == 15.0
    assert _SPLIT_BUDGET.first() == 73.0
    runner = _SelectingSlow(cost=0.0, failures=1)  # a kill, which is what sends it to the trust
    spy = _TrustSpy(clean=True)
    ctx = _selected_mutant(tmp_path, runner, _Trust(spy))  # type: ignore[arg-type]

    outcome = _evaluate(ctx, _A_MUTANT, _MUTATED, MutantPlan(files=("a.gd",)))

    assert spy.budgets == [15.0]
    assert outcome.verdict is Verdict.KILLED
    assert outcome.order_coupled is False


def test_running_past_the_budget_is_remembered_across_an_order_coupled_fallback(
    tmp_path: Path,
) -> None:
    # The selected run goes over its budget and the confirmation pass rescues it, then the chosen
    # files turn out not to pass unmutated so the whole suite decides instead. The second run was
    # comfortably inside its budget, and the fact that the first one was not must survive: it is
    # the count that says how close the tight budget came to being wrong.
    runner = _SelectingSlow(cost=20.0, failures=1)
    ctx = _selected_mutant(tmp_path, runner, _Trust(_TrustSpy(clean=False)))  # type: ignore[arg-type]

    outcome = _evaluate(ctx, _A_MUTANT, _MUTATED, MutantPlan(files=("a.gd",)))

    assert [b for _, b in runner.budgets] == [15.0, 23.0, 73.0]  # over, rescued, then everything
    assert outcome.verdict is Verdict.KILLED
    assert outcome.order_coupled is True
    assert outcome.over_budget is True


def test_running_past_the_budget_is_remembered_across_the_self_check(tmp_path: Path) -> None:
    # Same fact on the other road to a verdict. A self-checked mutant runs the whole suite a
    # second time, well inside its budget, and that must not erase the reprieve the first run
    # earned.
    runner = _SelectingSlow(cost=20.0, failures=0)
    ctx = _selected_mutant(tmp_path, runner, None)

    outcome = _evaluate(ctx, _A_MUTANT, _MUTATED, MutantPlan(files=("a.gd",), self_check=True))

    assert [b for _, b in runner.budgets] == [15.0, 23.0, 73.0]  # over, rescued, then the check
    assert outcome.verdict is Verdict.SURVIVED
    assert outcome.self_checked is True
    assert outcome.over_budget is True


# --- --jobs shares one pool across every file of a run_paths call ----------------------------

_POOL_SOURCES = {
    "a.gd": "func f(a, b) -> bool:\n\treturn a > b\n",
    "b.gd": "func g(a, b) -> bool:\n\treturn a < b and b > 0\n",
    "c.gd": "func h(a) -> bool:\n\treturn a >= 0  # gdmutant: ignore[comparison]\n",
}


def _pool_project(root: Path) -> dict[str, str]:
    root.mkdir()
    return {_write(root, name, src): src for name, src in _POOL_SOURCES.items()}


@dataclass
class PeakRunner:
    """All-pass, and each mutant run waits (up to 10s) until `target` runs are going at once, so a
    pool that never reaches `target` workers shows up as `peak < target`, not as a timing flake."""

    target: int
    active: int = 0
    peak: int = 0
    calls: int = 0
    lock: threading.Condition = field(default_factory=threading.Condition)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        with self.lock:
            self.calls += 1
            if self.calls == 1:  # the baseline
                return SuiteResult(tests=1, failures=0, errors=0)
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.lock.notify_all()
            self.lock.wait_for(lambda: self.peak >= self.target, timeout=10)
            self.active -= 1
        return SuiteResult(tests=1, failures=0, errors=0)


def test_jobs_runs_every_files_mutants_in_one_pool(tmp_path: Path) -> None:
    sources = _pool_project(tmp_path / "p")
    per_file = [
        sum(1 for m in ADAPTER.generate_mutants(p, s, CATALOG) if m.ignore_reason is None)
        for p, s in sources.items()
    ]
    target = sum(per_file)
    assert max(per_file) < target <= 8  # more workers busy at once than any one file has mutants
    runner = PeakRunner(target)
    lines: list[str] = []
    run_paths(str(tmp_path / "p"), sources, runner, jobs=8, progress=lines.append)
    assert runner.peak == target
    assert f"Running up to {target} at a time across 3 files." in lines
    assert not any(line.endswith(" at a time.") and "across" not in line for line in lines)
    assert sum(line.startswith("Done in ") for line in lines) == 1


@dataclass
class AnyFileMarkerRunner:
    """Kills when any of `relnames`, read inside the `project_dir` it is handed, holds `marker`."""

    relnames: tuple[str, ...]
    marker: str

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        texts = [(Path(project_dir) / name).read_text(encoding="utf-8") for name in self.relnames]
        return SuiteResult(tests=3, failures=int(any(self.marker in t for t in texts)), errors=0)


def test_the_shared_pool_gives_every_file_the_verdicts_a_serial_run_gives(tmp_path: Path) -> None:
    runner = AnyFileMarkerRunner(tuple(_POOL_SOURCES), "<=")
    serial = run_paths(str(tmp_path / "s"), _pool_project(tmp_path / "s"), runner, jobs=1)
    pooled_sources = _pool_project(tmp_path / "p")
    pooled = run_paths(str(tmp_path / "p"), pooled_sources, runner, jobs=4)
    assert [_outcome_key(r) for r in pooled.values()] == [_outcome_key(r) for r in serial.values()]
    assert {(r.coverage_analysis, r.test_files, r.order_dependent) for r in pooled.values()} == {
        (False, 0, 0)
    }
    verdicts = {o.verdict for r in serial.values() for o in r.outcomes}
    assert {Verdict.KILLED, Verdict.SURVIVED, Verdict.IGNORED} <= verdicts
    assert [Path(p).name for p in pooled] == list(_POOL_SOURCES)  # `sources` order
    for path, src in pooled_sources.items():  # the real files are never mutated in the pool
        assert Path(path).read_text(encoding="utf-8") == src


def test_explicit_jobs_refuses_a_file_outside_the_project_before_the_baseline(
    tmp_path: Path,
) -> None:
    project, outside = _project_and_outside_source(tmp_path)
    inside = _write(project, "a.gd", _POOL_SOURCES["a.gd"])
    sources = {inside: _POOL_SOURCES["a.gd"], str(outside): outside.read_text(encoding="utf-8")}
    runner = ProjectDirRecordingRunner()
    with pytest.raises(SourceOutsideProject):
        run_paths(str(project), sources, runner, jobs=4)
    assert runner.seen == []  # not even the baseline
    assert Path(inside).read_text(encoding="utf-8") == _POOL_SOURCES["a.gd"]


def test_explicit_jobs_refuses_a_single_file_outside_the_project_before_the_baseline(
    tmp_path: Path,
) -> None:
    # `run` and `run_paths` must refuse at the same point, before a baseline that can take minutes.
    project, outside = _project_and_outside_source(tmp_path)
    runner = ProjectDirRecordingRunner()
    with pytest.raises(SourceOutsideProject):
        run(str(project), str(outside), outside.read_text(encoding="utf-8"), runner, jobs=4)
    assert runner.seen == []  # not even the baseline


def test_jobs_auto_runs_a_file_outside_the_project_serially_and_pools_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `--jobs auto` waits for the machine's real load average before starting a second worker, up
    # to 30 s. A busy machine (this suite under pytest-xdist on a 4-core runner) made this test
    # wait out the whole 30 s. The throttle has tests of its own; this one is about the pool.
    monkeypatch.setattr(loop_mod, "_load_average_allows_more_workers", lambda threshold: True)
    project, outside = _project_and_outside_source(tmp_path)
    inside = {_write(project, n, _POOL_SOURCES[n]): _POOL_SOURCES[n] for n in ("a.gd", "b.gd")}
    sources = {str(outside): outside.read_text(encoding="utf-8"), **inside}
    runner = ProjectDirRecordingRunner()
    lines: list[str] = []
    runs = run_paths(str(project), sources, runner, jobs=2, jobs_auto=True, progress=lines.append)
    assert list(runs) == list(sources)
    assert all(r.outcomes for r in runs.values())
    assert "Running up to 2 at a time across 2 files." in lines
    # Only the outside file's mutants ran in the real project; the baseline ran in a copy.
    assert runner.seen.count(str(project)) == len(runs[str(outside)].ran)


def test_a_single_file_under_jobs_keeps_its_own_plan_line(tmp_path: Path) -> None:
    src = _POOL_SOURCES["b.gd"]
    path = _write(tmp_path, "b.gd", src)
    lines: list[str] = []
    run_paths(
        str(tmp_path), {path: src}, ProjectDirRecordingRunner(), jobs=8, progress=lines.append
    )
    assert any(line.endswith(" at a time.") and "across" not in line for line in lines)


def test_a_pool_that_needs_one_worker_does_not_announce_one(tmp_path: Path) -> None:
    sources = _pool_project(tmp_path / "p")
    lines: list[str] = []
    catalog = (TableOperator("only", {"and": ("or",)}),)  # one mutant, in b.gd alone
    runs = run_paths(
        str(tmp_path / "p"),
        sources,
        ProjectDirRecordingRunner(),
        catalog=catalog,
        jobs=8,
        progress=lines.append,
    )
    assert sum(len(r.ran) for r in runs.values()) == 1
    assert not any("at a time" in line for line in lines)


def test_jobs_1_ends_every_file_but_the_last_on_a_full_heartbeat(tmp_path: Path) -> None:
    sources = _pool_project(tmp_path / "p")
    lines: list[str] = []
    run_paths(
        str(tmp_path / "p"),
        sources,
        ProjectDirRecordingRunner(),
        progress=lines.append,
        progress_style=ProgressStyle.PLAIN,
    )
    starts = [i for i, line in enumerate(lines) if line.startswith("mutating ")]
    for start, nxt in itertools.pairwise(starts):
        beats = [line for line in lines[start:nxt] if line.startswith("… ")]
        done, total = beats[-1].split()[1].split("/")
        assert done == total.rstrip(":")


def test_the_first_error_stops_every_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An error the engine can't tally as a verdict (a source it can't write back, say) ends the
    # run; the other workers must not go on through every remaining mutant first.
    sources = _pool_project(tmp_path / "p")
    total = sum(len(ADAPTER.generate_mutants(p, s, CATALOG)) for p, s in sources.items())
    real_evaluate = loop_mod._evaluate
    calls = 0
    lock = threading.Lock()

    def evaluate(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        with lock:
            calls += 1
            call = calls
        if call == 1:
            raise OSError("could not write the source back")
        time.sleep(0.05)
        return real_evaluate(*args, **kwargs)

    monkeypatch.setattr(loop_mod, "_evaluate", evaluate)
    with pytest.raises(OSError, match="could not write the source back"):
        run_paths(str(tmp_path / "p"), sources, ProjectDirRecordingRunner(), jobs=2)
    assert total > 6
    assert calls <= 3  # the failure, and at most one more per worker


_MANY = "func f(a, b) -> bool:\n" + "".join(f"\tvar x{i} = a > b\n" for i in range(10))


def test_the_feeder_stays_exactly_two_mutants_per_worker_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Applied but not yet run is what memory holds; it must stay bounded by the worker count, at
    # two queued per worker. Every worker is held inside its first mutant's run until the feeder
    # waits on a full queue: then nothing can move, and the count is read with no race. It was a
    # timing test once (sleeps, then the largest gap seen), and a queue of three per worker passed
    # it whenever the feeder fell behind, so a loaded sweep killed that mutant and a quiet one did
    # not (GM-74). Three workers, so two per worker is the only size that gives the count: at two
    # workers, 2 * w, 2 + w, w + 2 and w * w are all 4.
    root = tmp_path / "p"
    root.mkdir()
    sources = {_write(root, name, _MANY): _MANY for name in ("a.gd", "b.gd")}
    catalog = (TableOperator("gt", {">": (">=",)}),)
    jobs, total = 3, 20
    state = threading.Condition()
    applied = inside = runs = 0
    feeder_waiting = ended = stuck = False
    pools: list[queue.Queue[Any]] = []
    counted: list[int] = []
    real_apply = ADAPTER.apply_mutant

    class Watched(queue.Queue[Any]):
        """The pool's queue, waiting on `state` when full, so a test thread can see the feeder
        wait. Its timeout is the pool's own, so the pool's stop checks still run."""

        def __init__(self, maxsize: int = 0) -> None:
            super().__init__(maxsize)
            pools.append(self)

        def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
            nonlocal feeder_waiting, ended
            with state:
                feeder_waiting = self.full()
                state.notify_all()
                room = state.wait_for(lambda: not self.full(), timeout)
                feeder_waiting = False
            if not room:
                raise queue.Full
            super().put(item, block=False)
            if item is None:  # an end-of-work marker: the feeder has nothing more to apply
                with state:
                    ended = True
                    state.notify_all()

        def get(self, block: bool = True, timeout: float | None = None) -> Any:
            item = super().get(block, timeout)
            with state:
                state.notify_all()  # room for the feeder
            return item

    def apply(mutant: Mutant, source: str) -> tuple[str, bool]:
        nonlocal applied
        with state:
            applied += 1
            state.notify_all()
        return real_apply(mutant, source)

    def settled() -> bool:
        """Every worker holds a mutant in its run and the feeder waits with one more on a full
        queue, so nothing else can be applied; or the feeder has queued its end-of-work marker,
        so nothing else will be."""
        held = inside == jobs and feeder_waiting and any(pool.full() for pool in pools)
        return held or ended or applied == total

    @dataclass
    class Held:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            nonlocal inside, runs, stuck
            with state:
                runs += 1
                if runs > 1 and not counted and not stuck:  # the first run is the baseline
                    inside += 1
                    state.notify_all()
                    # Bounded only for a pool that stops without ever settling (its stop flag set
                    # early, so the feeder gives up without a marker): fail, never hang.
                    if not state.wait_for(lambda: bool(counted) or stuck or settled(), 20.0):
                        stuck = True
                    if not counted and not stuck:
                        counted.append(applied)
                    state.notify_all()
            return SuiteResult(tests=1, failures=0, errors=0)

    adapter = replace(ADAPTER, apply_mutant=apply)
    monkeypatch.setattr(
        loop_mod, "queue", SimpleNamespace(Queue=Watched, Empty=queue.Empty, Full=queue.Full)
    )
    try:
        _run_paths(str(root), sources, Held(), adapter, catalog=catalog, jobs=jobs)
    finally:  # a pool that never settled often raises too; name the real cause first
        assert not stuck, "the pool never settled: no full queue and no end-of-work marker in 20 s"
    assert runs == 1 + total  # the baseline and every mutant
    # One in each of the 3 workers' hands, 6 queued, and the one the feeder waits to queue.
    assert counted == [10]


def test_a_poll_that_times_out_loses_no_mutant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The feeder's put and each worker's get wait in slices, so a stop is seen; a slice that runs
    # out is retried, never taken as the end of the work. Each worker's first get and the feeder's
    # first put here end as a timed-out slice would, at once, so the retry runs every time.
    root = tmp_path / "p"
    root.mkdir()
    sources = {_write(root, name, _MANY): _MANY for name in ("a.gd", "b.gd")}
    catalog = (TableOperator("gt", {">": (">=",)}),)
    lock = threading.Lock()
    timed_out: set[object] = set()

    class OnceTimedOut(queue.Queue[Any]):
        def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
            with lock:
                first = "put" not in timed_out
                timed_out.add("put")
            if first:
                raise queue.Full
            super().put(item, block, timeout)

        def get(self, block: bool = True, timeout: float | None = None) -> Any:
            with lock:
                first = threading.get_ident() not in timed_out
                timed_out.add(threading.get_ident())
            if first:
                raise queue.Empty
            return super().get(block, timeout)

    monkeypatch.setattr(
        loop_mod, "queue", SimpleNamespace(Queue=OnceTimedOut, Empty=queue.Empty, Full=queue.Full)
    )
    runner = ProjectDirRecordingRunner()
    result = _run_paths(str(root), sources, runner, ADAPTER, catalog=catalog, jobs=2)
    assert len(timed_out) == 3  # the feeder's put and both workers' gets
    assert len(runner.seen) == 21  # the baseline and every mutant, each once
    assert sum(len(run.outcomes) for run in result.values()) == 20


def test_a_worker_waiting_on_an_empty_queue_still_sees_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stop puts nothing in the queue: once it is set, the feeder's end-of-work markers are never
    # put. So a worker already waiting for work must see the stop from inside its wait, or the pool
    # never returns. Here the feeder fails only once the worker is waiting on the empty queue, so
    # the order is fixed, not raced. A worker whose wait had no end hung this test until mutmut's
    # own limit, and the mutant was recorded as a timeout, or as a survivor when the stop happened
    # to land outside the wait (GM-38).
    src = "func f(a, b) -> bool:\n\treturn a > b\n"
    path = _write(tmp_path, "f.gd", src)
    waiting = threading.Event()

    class Watched(queue.Queue[Any]):
        def get(self, block: bool = True, timeout: float | None = None) -> Any:
            waiting.set()
            return super().get(block, timeout)

    def fake_generate(p: str, s: str, _catalog: object) -> tuple[Mutant, ...]:
        return (Mutant(p, Span(2, 9, 2, 10), "comparison", ">", ">="),)

    def apply_once_the_worker_waits(_mutant: Mutant, _source: str) -> tuple[str, bool]:
        assert waiting.wait(10), "the worker never waited for work"
        raise RuntimeError("apply boom")

    monkeypatch.setattr(
        loop_mod, "queue", SimpleNamespace(Queue=Watched, Empty=queue.Empty, Full=queue.Full)
    )
    adapter = Adapter(
        generate_mutants=fake_generate,
        apply_mutant=apply_once_the_worker_waits,
        isolate_copy=shares_nothing,
        release_copy=releases_nothing,
    )
    with pytest.raises(RuntimeError, match="apply boom"):
        _run(
            str(tmp_path),
            path,
            src,
            ProjectRelMarkerRunner("f.gd", "ZZZ"),
            adapter=adapter,
            jobs=2,
        )


def test_a_feeder_waiting_on_a_full_queue_still_sees_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The twin of the empty-queue case: once every worker has stopped, nothing takes from the
    # queue again, so a feeder already waiting to put on a full one must see the stop from inside
    # its wait, or the pool never returns. Here each worker fails only once the feeder waits on a
    # full queue, so the order is fixed, not raced. A put with no timeout was caught only when
    # another test's error happened to land while the feeder waited, so a loaded sweep killed it
    # and a quiet re-test of the same mutant saw it survive (GM-10). The worker's own wait has no
    # bound of its own: the whole pool is already bounded at 10 s (`_pool_returns_in_time`).
    root = tmp_path / "p"
    root.mkdir()
    sources = {_write(root, "a.gd", _MANY): _MANY}
    catalog = (TableOperator("gt", {">": (">=",)}),)
    feeder_waiting = threading.Event()

    class Watched(queue.Queue[Any]):
        def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
            if self.full():
                feeder_waiting.set()
            super().put(item, block, timeout)

    def fail_once_the_feeder_waits(*_args: Any, **_kwargs: Any) -> Any:
        feeder_waiting.wait()
        raise OSError("could not write the source back")

    monkeypatch.setattr(
        loop_mod, "queue", SimpleNamespace(Queue=Watched, Empty=queue.Empty, Full=queue.Full)
    )
    monkeypatch.setattr(loop_mod, "_evaluate", fail_once_the_feeder_waits)
    # Ten mutants, two workers, four queue places: the feeder fills the queue whatever the order.
    with pytest.raises(OSError, match="could not write the source back"):
        _run_paths(
            str(root), sources, ProjectDirRecordingRunner(), ADAPTER, catalog=catalog, jobs=2
        )
    assert feeder_waiting.is_set()


def test_the_pool_line_counts_only_files_with_mutants_to_run(tmp_path: Path) -> None:
    sources = _pool_project(tmp_path / "p")  # c.gd has no ">" for this catalog to change
    lines: list[str] = []
    catalog = (TableOperator("gt", {">": (">=",)}),)
    run_paths(
        str(tmp_path / "p"),
        sources,
        ProjectDirRecordingRunner(),
        catalog=catalog,
        jobs=8,
        progress=lines.append,
    )
    assert "Running up to 2 at a time across 2 files." in lines


@pytest.mark.parametrize("jobs", [1, 4])
def test_the_heartbeat_reaches_its_total_when_some_mutants_are_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    monkeypatch.setattr(loop_mod, "_HEARTBEAT_SECS", 0.0)  # a heartbeat after every mutant
    sources = _pool_project(tmp_path / "p")
    lines: list[str] = []
    catalog = (TableOperator("gt", {">": (">=", "))")}),)  # one valid, one unparseable, per ">"
    runs = run_paths(
        str(tmp_path / "p"),
        sources,
        ProjectDirRecordingRunner(),
        catalog=catalog,
        jobs=jobs,
        progress=lines.append,
    )
    assert any(o.verdict is Verdict.INVALID for r in runs.values() for o in r.outcomes)
    last = [line for line in lines if line.startswith("… ")][-1]
    done, total = last.split()[1].rstrip(":").split("/")
    assert done == total


@pytest.mark.parametrize("jobs", [1, 4])
def test_the_last_heartbeat_reaches_its_total_when_the_last_mutant_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    # The file's last mutant is unparseable. Serially it is dropped after the last valid one
    # records. The pool's feeder can drop it that late too, so it is made to wait for every
    # mutant it already handed out to finish first.
    monkeypatch.setattr(loop_mod, "_HEARTBEAT_SECS", 0.0)  # a heartbeat after every mutant
    finished = threading.Condition()
    handed_out = recorded = 0
    real_prepare, real_record = loop_mod._prepare, loop_mod._Progress.record

    def prepare(*args: Any) -> tuple[Any, str]:
        nonlocal handed_out
        outcome, mutated = real_prepare(*args)
        if outcome is None:
            handed_out += 1
        elif outcome.verdict is Verdict.INVALID:
            with finished:
                assert finished.wait_for(lambda: recorded == handed_out, timeout=10)
        return outcome, mutated

    def record(self: Any, verdict: Verdict, elapsed: float) -> None:
        nonlocal recorded
        real_record(self, verdict, elapsed)
        with finished:
            recorded += 1
            finished.notify_all()

    monkeypatch.setattr(loop_mod, "_prepare", prepare)
    monkeypatch.setattr(loop_mod._Progress, "record", record)
    src = _POOL_SOURCES["b.gd"]
    path = _write(tmp_path, "b.gd", src)
    lines: list[str] = []
    result = run(
        str(tmp_path),
        path,
        src,
        ProjectDirRecordingRunner(),
        catalog=(TableOperator("gt", {">": (">=", "))")}),),  # valid, then unparseable
        jobs=jobs,
        progress=lines.append,
    )
    assert [o.verdict for o in result.outcomes] == [Verdict.SURVIVED, Verdict.INVALID]
    beats = [line for line in lines if line.startswith("… ")]
    assert beats and beats[-1].startswith("… 1/1 done"), beats


@pytest.mark.parametrize(
    ("heartbeat_secs", "steps", "want"),
    [
        (0.0, "rd", ["1/2", "1/1"]),  # the line printed at 1 named a total that just shrank
        (0.0, "d", []),  # nothing has run: no line to correct
        (0.0, "rdr", ["1/3", "2/2"]),  # a mutant is still to run, and its own line will be right
        (3600.0, "rd", []),  # no line was printed at 1, so none is wrong
    ],
)
def test_a_drop_reprints_only_a_final_line_it_made_wrong(
    monkeypatch: pytest.MonkeyPatch, heartbeat_secs: float, steps: str, want: list[str]
) -> None:
    monkeypatch.setattr(loop_mod, "_HEARTBEAT_SECS", heartbeat_secs)
    lines: list[str] = []
    clock = _Progress(emit=lines.append, style=ProgressStyle.RICH)
    clock.begin_file(len(steps))
    for step in steps:
        if step == "r":
            clock.record(Verdict.SURVIVED, 0.0)
        else:
            clock.drop()
    assert [line.split()[1].rstrip(":") for line in lines] == want


@pytest.mark.parametrize(
    "replacements",
    [(">=", "))"), ("))", ">=")],
    ids=["invalid-last", "valid-last"],
)
def test_a_serial_file_prints_its_final_count_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacements: tuple[str, str]
) -> None:
    # Each file but the last ends on a forced beat. When the file's own last line already reads
    # n/n, from its last mutant or from a drop after it, that beat would only print it again.
    monkeypatch.setattr(loop_mod, "_HEARTBEAT_SECS", 0.0)  # a heartbeat after every mutant
    sources = _pool_project(tmp_path / "p")
    lines: list[str] = []
    run_paths(
        str(tmp_path / "p"),
        sources,
        ProjectDirRecordingRunner(),
        catalog=(TableOperator("gt", {">": replacements}),),
        jobs=1,
        progress=lines.append,
    )
    counts = [line.split()[1] if line.startswith("… ") else None for line in lines]
    assert counts.count("1/1") == 2, lines  # a.gd and b.gd each reach their end
    assert all(a is None or a != b for a, b in itertools.pairwise(counts)), lines


def test_a_new_file_gets_its_own_final_line_even_with_the_same_count() -> None:
    # Skipping a repeat is per file. Two files with nothing to run each still end on a line.
    lines: list[str] = []
    clock = _Progress(emit=lines.append, style=ProgressStyle.RICH)
    for _ in range(2):
        clock.begin_file(0)
        clock.beat(force=True)
        clock.beat(force=True)
    assert [line.split()[1] for line in lines] == ["0/0", "0/0"]


def test_a_pool_with_nothing_to_run_decides_every_mutant_without_a_worker(tmp_path: Path) -> None:
    src = _POOL_SOURCES["a.gd"].replace("a > b", "a > b  # gdmutant: ignore")
    path = _write(tmp_path, "f.gd", src)
    runner = ProjectDirRecordingRunner()
    result = run(str(tmp_path), path, src, runner, jobs=4)
    assert result.outcomes and {o.verdict for o in result.outcomes} == {Verdict.IGNORED}
    assert len(runner.seen) == 1  # the baseline only


def test_ctrl_c_under_jobs_stops_the_running_commands_before_the_copies_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ctrl-C reaches only the main thread, which is waiting for the workers at the time. Here the
    # pool runs on the thread that bounds it (conftest's `returns_in_time`), so the Ctrl-C lands on
    # whichever thread waits for the workers, and a worker is told apart by the thread class the
    # pool started it with, not by not being the main thread.
    stopped = threading.Event()
    finished: list[bool] = []
    copies: list[Path] = []
    lock = threading.Lock()

    running = threading.Barrier(3)  # both workers mid-run, and the test
    fired: list[bool] = []

    @dataclass
    class InterruptedMidRun:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            # a pool thread; only workers call run
            if isinstance(threading.current_thread(), CtrlCWhileWaiting):
                with lock:
                    copies.append(Path(project_dir))
                running.wait(30)
                stopped.wait(30)  # stands in for a command only stop_running_commands ends
                time.sleep(0.5)  # a killed command takes a moment to exit; its copy must wait
                finished.append(Path(project_dir).exists())
            return SuiteResult(tests=1, failures=0, errors=0)

    class CtrlCWhileWaiting(threading.Thread):
        def join(self, timeout: float | None = None) -> None:
            if not isinstance(threading.current_thread(), CtrlCWhileWaiting) and not fired:
                if len(copies) < 2:  # a worker still starting: let it, then press Ctrl-C
                    super().join(timeout)
                    return
                fired.append(True)
                raise KeyboardInterrupt
            super().join(timeout)

    allowed: list[bool] = []
    monkeypatch.setattr(loop_mod, "stop_running_commands", stopped.set)
    monkeypatch.setattr(loop_mod, "allow_commands", lambda: allowed.append(stopped.is_set()))
    monkeypatch.setattr(loop_mod.threading, "Thread", CtrlCWhileWaiting)
    threading.Thread(target=lambda: running.wait(30), daemon=True).start()
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    with pytest.raises(KeyboardInterrupt):
        run(str(tmp_path), path, _TWO_RUNNABLE, InterruptedMidRun(), jobs=2)
    assert stopped.is_set(), "the running commands were not stopped"
    assert finished and all(finished), "a worker's copy was deleted while it was still running"
    assert not any(copy.exists() for copy in copies)
    assert allowed == [True], "commands stay refused after the stopped run"


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_a_second_ctrl_c_while_waiting_still_waits_for_every_worker(
    monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    @dataclass
    class Worker:
        """Two interrupts land while waiting for it; it finishes on the third wait."""

        waits: int = 0
        alive: bool = True

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float | None = None) -> None:
            # In slices: on Windows a Ctrl-C is only seen between them.
            assert timeout == loop_mod._POLL_SECS
            self.waits += 1
            if self.waits <= 2:
                raise interrupt
            self.alive = False

    stops: list[int] = []

    def stop_once_interrupted() -> None:
        stops.append(1)
        if len(stops) == 1:  # a Ctrl-C while stopping is caught too
            raise KeyboardInterrupt

    monkeypatch.setattr(loop_mod, "stop_running_commands", stop_once_interrupted)
    worker = Worker()
    stop = threading.Event()
    # Both kinds are caught here: a KeyboardInterrupt that got past this line would stop pytest
    # itself (exit 2), and a sweep would file the mutant that caused it as interrupted, not killed.
    with pytest.raises((KeyboardInterrupt, SystemExit)) as raised:
        returns_in_time(lambda: loop_mod._join_workers([worker], stop))  # type: ignore[list-item]
    assert raised.type is interrupt
    assert not worker.alive, "the wait ended before the worker did"
    assert stop.is_set()
    assert len(stops) == 3  # after each of the two Ctrl-Cs, and again after the interrupted stop


def test_ctrl_c_while_workers_start_stops_the_ones_already_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = threading.Event()
    finished: list[bool] = []
    copytree = shutil.copytree
    copies: list[str] = []

    def interrupted_copy(src: str, dst: str, *args: Any, **kwargs: Any) -> Any:
        copies.append(dst)
        if Path(dst).name == "w1":  # the second worker's copy: Ctrl-C lands here
            deadline = time.monotonic() + 10
            while not finished_started and time.monotonic() < deadline:
                time.sleep(0.01)
            raise KeyboardInterrupt
        return copytree(src, dst, *args, **kwargs)

    finished_started: list[bool] = []

    class NeverStopped(BaseException):
        pass

    @dataclass
    class WaitsToBeStopped:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            if threading.current_thread() is not threading.main_thread():
                finished_started.append(True)
                # Stands in for a command only stop_running_commands ends. A pool that never stops
                # it fails here in 10 s, rather than running this worker's every mutant to its
                # bound and the test into the self sweep's hang guard (GM-51). A BaseException, so
                # `_run_one` does not take it as the run's own error and go on to the next mutant.
                if not stopped.wait(10):
                    raise NeverStopped("the running command was never stopped")
                time.sleep(0.5)
                finished.append(Path(project_dir).exists())
            return SuiteResult(tests=1, failures=0, errors=0)

    monkeypatch.setattr(loop_mod, "stop_running_commands", stopped.set)
    monkeypatch.setattr(loop_mod.shutil, "copytree", interrupted_copy)
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    with pytest.raises(KeyboardInterrupt):
        run(str(tmp_path), path, _TWO_RUNNABLE, WaitsToBeStopped(), jobs=2)
    assert stopped.is_set(), "the running commands were not stopped"
    assert finished == [True], "the first worker's copy went before it finished"


def test_ctrl_c_while_releasing_the_copies_still_lets_commands_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed: list[bool] = []

    def interrupted(token: str) -> None:
        if not token.endswith("-baseline"):  # a worker's copy: the pool's own cleanup
            raise KeyboardInterrupt

    monkeypatch.setattr(loop_mod, "allow_commands", lambda: allowed.append(True))
    path = _write(tmp_path, "f.gd", _TWO_RUNNABLE)
    with pytest.raises(KeyboardInterrupt):
        _run(
            str(tmp_path),
            path,
            _TWO_RUNNABLE,
            ScriptedRunner([SuiteResult(1, 0, 0)] * 3),
            adapter=replace(ADAPTER, release_copy=interrupted),
            jobs=2,
        )
    assert allowed == [True], "every later run would refuse to start any command"


@dataclass
class MemoryRunner:
    """A runner that can hold a run to a memory limit. Records the limit each run was given; the
    unmutated suite uses `peak` bytes, and every mutant is stopped for its memory."""

    peak: int
    memory_limit: int | None = 1  # left over from an earlier run
    limits: list[int | None] = field(default_factory=list)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.limits.append(self.memory_limit)
        if len(self.limits) == 1:
            return SuiteResult(tests=1, failures=0, errors=0, peak_memory=self.peak)
        raise SuiteOverMemory(3 << 30, self.memory_limit or 0, timeout or 0.0)


@pytest.mark.parametrize(
    ("peak", "limit"),
    [(0, 2 << 30), (512 << 20, 2 << 30), ((512 << 20) + 1, (2 << 30) + 4), (1 << 30, 4 << 30)],
)
@pytest.mark.parametrize("whole_paths", [False, True])
def test_a_mutant_may_use_four_times_the_baseline_s_memory_and_at_least_2_gib(
    tmp_path: Path, peak: int, limit: int, whole_paths: bool
) -> None:
    src, path = _one_mutant(tmp_path)
    runner = MemoryRunner(peak)
    if whole_paths:
        run_paths(str(tmp_path), {path: src}, runner)
    else:
        run(str(tmp_path), path, src, runner)
    assert runner.limits == [None, limit]  # and the one mutant ran once: no second, longer run


def test_a_mutant_stopped_for_its_memory_is_a_timeout_that_says_so(tmp_path: Path) -> None:
    src, path = _one_mutant(tmp_path)
    [outcome] = run(str(tmp_path), path, src, MemoryRunner(0)).outcomes
    assert outcome.verdict is Verdict.TIMEOUT
    assert not outcome.over_budget
    assert outcome.error is not None
    assert outcome.error.startswith("Stopped at 3.0 GiB of memory.")
