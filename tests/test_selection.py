"""Per-file test selection, Godot-free (docs/decisions/0017, step 3).

The pure rules in `engine.coverage` that step 3 adds, then the loop's two marker passes and its
selected mutant runs, driven by a fake framework that can open and close test-file windows. Real
Godot runs of the same thing live in `tests/test_selftest_live.py`.

The fake is deliberately able to *lie*: a map that credits the wrong test file, a suite whose files
only pass in one order, a set of files that fails on the unmutated source. Those are the cases the
whole step exists to survive, and a fake that could only tell the truth would prove nothing about
them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.cli import aggregate_runs
from gdmutant.engine.coverage import (
    RUN_EVERYTHING,
    CoverageAnalysis,
    CoverageMap,
    Hits,
    HitsUnreadable,
    MarkedCopy,
    build_map,
    read_hits,
    window_problems,
)
from gdmutant.engine.loop import (
    CoverageRunFailed,
    CoverageSelfCheckFailed,
    MutantOutcome,
    MutationRun,
    Verdict,
    _Trust,
    measure,
    run,
    run_paths,
)
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.report import (
    console_summary,
    job_summary_markdown,
    unreached_survivors_pointer,
)
from gdmutant.engine.runner import ReportedSuite, SuiteResult, SuiteTimeout
from gdmutant.engine.saved_baseline import load, save
from gdmutant.engine.spans import Span

A = "res://t/a.gd"
B = "res://t/b.gd"

# --- reading a hits file that carries windows ------------------------------------------------


def _write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "hits.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_the_windows_and_the_order_the_files_ran_are_read_back(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        {"hits": [0, 1, 2], "windows": {A: [0], B: [1], "": [2]}, "opened": [A, B]},
    )
    hits = read_hits(path)
    assert hits.spots == frozenset({0, 1, 2})
    assert hits.windows == {A: frozenset({0}), B: frozenset({1})}
    assert hits.load_time == frozenset({2})
    assert hits.opened == (A, B)


def test_a_file_that_runs_several_suites_is_one_file(tmp_path: Path) -> None:
    """GUT runs every inner class of a test script as a suite of its own, so one file opens a
    window several times in a row. It is still one file to hand back on a command line."""
    hits = read_hits(
        _write(tmp_path, {"hits": [0], "windows": {A: [0], B: []}, "opened": [A, A, B, A]})
    )
    assert hits.opened == (A, A, B, A)
    assert hits.files == (A, B)


def test_a_file_that_opened_a_window_and_reached_nothing_is_still_there(tmp_path: Path) -> None:
    """ "This file reaches nothing" and "the hook never fired" must stay tellable apart."""
    hits = read_hits(_write(tmp_path, {"hits": [0], "windows": {A: [0], B: []}, "opened": [A, B]}))
    assert hits.windows[B] == frozenset()
    assert hits.opened == (A, B)


def test_a_hits_file_with_no_windows_at_all_still_reads(tmp_path: Path) -> None:
    """``--coverage-analysis all`` writes no windows, and step 2 must keep working unchanged."""
    hits = read_hits(_write(tmp_path, {"hits": [4]}))
    assert hits.spots == frozenset({4})
    assert hits.windows == {}
    assert hits.opened == ()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"hits": [0], "windows": []}, "does not map test files to spot numbers"),
        ({"hits": [0], "windows": {"1": 2}}, "records a bad spot list"),
        ({"hits": [0], "windows": {"": ["x"]}}, "records a bad load-time spot list"),
        ({"hits": [0], "opened": "a"}, "does not list the test files that ran"),
        ({"hits": [0], "opened": [1]}, "does not list the test files that ran"),
    ],
)
def test_a_malformed_window_section_is_unreadable(
    tmp_path: Path, payload: object, message: str
) -> None:
    with pytest.raises(HitsUnreadable, match=message):
        read_hits(_write(tmp_path, payload))


def test_a_hits_file_that_is_not_an_object_is_unreadable(tmp_path: Path) -> None:
    path = _write(tmp_path, [1, 2])
    with pytest.raises(HitsUnreadable) as caught:
        read_hits(path)
    # In full, and quoting the file rather than the word "None": what is in there is the only
    # thing that tells a reader which run wrote it.
    assert str(caught.value) == f"the hits file at {path} is not a JSON object: [1, 2]"


def test_windows_and_opened_default_to_nothing_rather_than_to_no_value(tmp_path: Path) -> None:
    """`Hits` is read straight out of a file, so every field has to be a real value even when the
    file did not carry one. A default of ``None`` would come back as an attribute error deep inside
    `build_map` rather than as an empty map here."""
    bare = Hits(frozenset({1}))
    assert bare.windows == {}
    assert bare.load_time == frozenset()
    assert bare.opened == ()
    assert bare.files == ()


# The exact words, since a user reads them to decide what to fix, and the exact amount of a
# malformed file they quote back: enough to recognise it, not so much that it buries the sentence.


def test_the_malformed_window_messages_in_full(tmp_path: Path) -> None:
    path = _write(tmp_path, {"hits": [0], "windows": {"a": [1.5]}})
    with pytest.raises(HitsUnreadable) as caught:
        read_hits(path)
    assert str(caught.value) == (f"the hits file at {path} records a bad spot list for 'a': [1.5]")
    path = _write(tmp_path, {"hits": [0], "windows": {"": ["x"]}})
    with pytest.raises(HitsUnreadable) as load_time:
        read_hits(path)
    assert str(load_time.value) == (
        f"the hits file at {path} records a bad load-time spot list: ['x']"
    )


@pytest.mark.parametrize(
    ("payload", "what", "quoted"),
    [
        ({"hits": [0], "windows": "y" * 400}, "does not map test files to spot numbers", "y" * 400),
        ({"hits": [0], "opened": "z" * 400}, "does not list the test files that ran", "z" * 400),
    ],
)
def test_a_malformed_window_message_quotes_at_most_200_characters(
    tmp_path: Path, payload: dict[str, object], what: str, quoted: str
) -> None:
    path = _write(tmp_path, payload)
    with pytest.raises(HitsUnreadable) as caught:
        read_hits(path)
    assert str(caught.value) == f"the hits file at {path} {what}: {str(quoted)[:200]}"


def test_the_window_problem_messages_in_full() -> None:
    assert window_problems(Hits(frozenset({0})), _TWO_SUITES) == [
        "no test file opened a coverage window, so the runner's 'a test file started' hook never "
        "fired. Without it gdmutant cannot tell which test file reaches which line"
    ]


# --- the window rules -------------------------------------------------------------------------

_TWO_SUITES = SuiteResult(
    tests=4, failures=0, errors=0, suites=(ReportedSuite("a", 2), ReportedSuite("b", 2))
)


def test_a_pass_whose_windows_match_the_report_has_no_problems() -> None:
    assert window_problems(Hits(frozenset({0}), opened=(A, B)), _TWO_SUITES) == []


def test_a_hook_that_never_fired_is_a_problem() -> None:
    (problem,) = window_problems(Hits(frozenset({0})), _TWO_SUITES)
    assert "no test file opened a coverage window" in problem


def test_a_test_file_that_ran_without_opening_a_window_is_a_problem() -> None:
    (problem,) = window_problems(Hits(frozenset({0}), opened=(A,)), _TWO_SUITES)
    assert problem == (
        "1 test files opened a coverage window, but the run's own report describes 2. A test file "
        "that runs without opening a window is credited to no test, so a mutant on a line only it "
        "reaches would be run against the wrong tests"
    )


def test_more_windows_than_the_report_names_is_a_problem_too() -> None:
    assert window_problems(Hits(frozenset({0}), opened=(A, B, "c")), _TWO_SUITES)


# --- building the map from two passes -----------------------------------------------------------


def _hits(windows: Mapping[str, set[int]], load_time: set[int] | None = None) -> Hits:
    spots = {spot for spots in windows.values() for spot in spots} | (load_time or set())
    return Hits(
        spots=frozenset(spots),
        windows={name: frozenset(s) for name, s in windows.items()},
        load_time=frozenset(load_time or set()),
        opened=tuple(windows),
    )


def test_a_spot_both_passes_credit_to_the_same_files_is_selectable() -> None:
    built = build_map(_hits({A: {0}, B: {1}}), _hits({B: {1}, A: {0}}))
    assert built.files == {0: frozenset({A}), 1: frozenset({B})}
    assert built.order_dependent == frozenset()
    assert built.test_files == (A, B)


def test_a_spot_reached_with_no_test_file_running_runs_everything() -> None:
    built = build_map(_hits({A: {0}}, load_time={1}), _hits({A: {0, 1}}))
    assert built.files[1] is RUN_EVERYTHING
    # Load-time code is not order dependence: it belongs to no test in either pass.
    assert built.order_dependent == frozenset()


def test_a_load_time_spot_does_not_stop_the_map_at_the_spots_after_it() -> None:
    """Every spot either pass recorded gets an entry. A spot left out of the map reads as one no
    test reaches, which is the one answer that can turn a kill into a survivor."""
    built = build_map(_hits({A: {1, 2}}, load_time={0}), _hits({A: {1, 2}}, load_time={0}))
    assert set(built.files) == {0, 1, 2}
    assert built.files[1] == frozenset({A})


def test_load_time_in_the_reverse_pass_alone_is_enough() -> None:
    built = build_map(_hits({A: {1}}), _hits({A: {1}}, load_time={1}))
    assert built.files[1] is RUN_EVERYTHING


def test_a_spot_the_two_passes_credit_differently_runs_everything() -> None:
    """Deferred work that fires after its own test file ended lands in a different file when the
    files run backwards, which is exactly what this catches."""
    built = build_map(_hits({A: {0}, B: {0}}), _hits({B: {0}, A: set()}))
    assert built.files[0] is RUN_EVERYTHING
    assert built.order_dependent == frozenset({0})


def test_a_spot_only_one_pass_reached_runs_everything() -> None:
    built = build_map(_hits({A: {0}}), _hits({A: set()}))
    assert built.files[0] is RUN_EVERYTHING
    assert built.order_dependent == frozenset({0})


def test_a_spot_neither_pass_reached_is_absent_from_the_map() -> None:
    built = build_map(_hits({A: {0}}), _hits({A: {0}}))
    assert 7 not in built.files
    assert built.select(7) is RUN_EVERYTHING


def test_a_mutant_with_no_marker_runs_everything() -> None:
    assert build_map(_hits({A: {0}}), _hits({A: {0}})).select(None) is RUN_EVERYTHING


def test_a_spot_credited_to_no_file_by_both_passes_still_runs_everything() -> None:
    """A recorder that contradicts itself must never produce "run no tests at all"."""
    contradictory = Hits(spots=frozenset({3}), windows={A: frozenset()}, opened=(A,))
    built = build_map(contradictory, contradictory)
    assert built.files[3] is RUN_EVERYTHING


# --- confirming a selected kill -----------------------------------------------------------------


@dataclass
class _Clean:
    """A runner whose `run_selected` answer is scripted per set of files, and that counts calls."""

    answers: dict[tuple[str, ...], SuiteResult | Exception]
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def run_selected(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        self.calls.append(tuple(files))
        answer = self.answers[tuple(files)]
        if isinstance(answer, Exception):
            raise answer
        return answer

    # The rest of `FileSelecting`, never reached by these tests.
    def install_windows(self, project_dir: str, recorder_dir: str) -> None: ...  # pragma: no cover
    def run_markers_files(  # pragma: no cover
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult: ...


def test_a_set_that_passes_unmutated_is_confirmed_once_and_remembered() -> None:
    runner = _Clean({(A,): SuiteResult(2, 0, 0)})
    trust = _Trust(runner)  # type: ignore[arg-type]
    assert trust.confirms("p", (A,), 1.0)
    assert trust.confirms("p", (A,), 1.0)
    assert runner.calls == [(A,)]
    assert trust.coupled == ()


def test_a_set_that_fails_unmutated_is_not_confirmed() -> None:
    runner = _Clean({(A,): SuiteResult(2, 1, 0)})
    trust = _Trust(runner)  # type: ignore[arg-type]
    assert not trust.confirms("p", (A,), 1.0)
    assert trust.coupled == ((A,),)


def test_a_set_that_runs_no_tests_at_all_is_not_confirmed() -> None:
    trust = _Trust(_Clean({(A,): SuiteResult(0, 0, 0)}))  # type: ignore[arg-type]
    assert not trust.confirms("p", (A,), 1.0)


def test_a_confirmation_that_cannot_run_is_not_a_confirmation() -> None:
    """The way out of an unconfirmed set is the whole suite, which is always sound."""
    trust = _Trust(_Clean({(A,): RuntimeError("Godot fell over")}))  # type: ignore[arg-type]
    assert not trust.confirms("p", (A,), 1.0)


# --- the loop, driven by a fake framework ---------------------------------------------------------

_SOURCE = """extends RefCounted


func a(x: int) -> bool:
\treturn x > 1


func b(y: int) -> bool:
\treturn y < 2
"""
#: The six mutants, in order: line 5 `>`->`>=`, `1`->`2`, `1`->`0`, then line 9 `<`->`<=`,
#: `2`->`3`, `2`->`1`. Spot 0 is line 5 and spot 1 is line 9.
_KILL_5 = "x >= 1"
_KILL_9 = "y <= 2"


@dataclass
class Lab:
    """A fake marker, test framework and runner in one, with per-test-file windows.

    `forward` and `reverse` are what the recorder writes in each pass: a test file mapped to the
    spots reached while it ran. `load_time` is what each pass records with no file running.
    `killers` says which test file catches which mutated text, which is the truth the map is
    measured against: point a window at the wrong file and the map is wrong in exactly the way the
    self-check exists to catch. `dirty` is the sets of files that fail even on the unmutated
    source, which is what an order-coupled suite does.
    """

    forward: dict[str, set[int]] = field(default_factory=lambda: {A: {0}, B: {1}})
    reverse: dict[str, set[int]] | None = None
    load_time: set[int] = field(default_factory=set)
    killers: dict[str, str] = field(default_factory=lambda: {_KILL_5: A, _KILL_9: B})
    dirty: set[tuple[str, ...]] = field(default_factory=set)
    reverse_failures: int = 0
    reverse_errors: int = 0
    reverse_suites: tuple[ReportedSuite, ...] | None = None
    reverse_missing: set[str] = field(default_factory=set)
    #: What the forward and the reverse pass report, when a test gives them.
    marker_results: tuple[SuiteResult, SuiteResult] | None = None
    spots: dict[int, int] = field(default_factory=lambda: {5: 0, 9: 1})
    baseline_tests: int = 4
    target: Path | None = None
    hits_path: Path | None = None
    copy: Path | None = None
    windows_installed: list[str] = field(default_factory=list)
    marker_files: list[tuple[str, ...]] = field(default_factory=list)
    selections: list[tuple[str, ...] | None] = field(default_factory=list)
    timeouts: list[float | None] = field(default_factory=list)
    started: bool = False

    # -- the marker half
    def mark(self, copy_dir: str, files: Mapping[str, tuple[str, Sequence[Mutant]]]) -> MarkedCopy:
        self.copy = Path(copy_dir)
        recorder = Path(copy_dir) / "_rec"
        recorder.mkdir()
        self.hits_path = recorder / "hits.json"
        return MarkedCopy(
            hits_path=str(self.hits_path),
            placements={
                rel: tuple(self.spots.get(m.span.line) for m in mutants)
                for rel, (_, mutants) in files.items()
            },
            recorder_dir="_rec",
        )

    def install_windows(self, project_dir: str, recorder_dir: str) -> None:
        # The hook has to go into the copy that was marked, not somewhere near it. A real runner
        # writes a file there, so a wrong directory is a hook that never loads and a map with no
        # windows in it at all.
        assert Path(project_dir) == self.copy, project_dir
        self.windows_installed.append(recorder_dir)

    def _record(self, windows: dict[str, set[int]]) -> None:
        assert self.hits_path is not None
        spots = {s for group in windows.values() for s in group} | self.load_time
        self.hits_path.write_text(
            json.dumps(
                {
                    "hits": sorted(spots),
                    "windows": {
                        **{name: sorted(group) for name, group in windows.items()},
                        "": sorted(self.load_time),
                    },
                    "opened": list(windows),
                }
            ),
            encoding="utf-8",
        )

    def _suites(self) -> tuple[ReportedSuite, ...]:
        return tuple(ReportedSuite(name, 2) for name in self.forward)

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        assert Path(project_dir) == self.copy, project_dir
        self._record(self.forward)
        if self.marker_results is not None:
            return self.marker_results[0]
        return SuiteResult(self.baseline_tests, 0, 0, suites=self._suites())

    def run_markers_files(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        assert Path(project_dir) == self.copy, project_dir
        self.marker_files.append(tuple(files))
        # A real framework runs the files in the order it is given them, so the windows open in
        # that order too. `reverse_missing` is how a test makes one file's window go missing.
        windows = self.reverse if self.reverse is not None else self.forward
        self._record(
            {name: windows.get(name, set()) for name in files if name not in self.reverse_missing}
        )
        if self.marker_results is not None:
            return self.marker_results[1]
        suites = self.reverse_suites if self.reverse_suites is not None else self._suites()
        return SuiteResult(
            self.baseline_tests, self.reverse_failures, self.reverse_errors, suites=suites
        )

    # -- the runner half
    def _verdict(self, project_dir: str, ran: Sequence[str]) -> SuiteResult:
        # Every source inside the directory the runner was pointed at, so a ``--jobs`` worker's own
        # copy is what decides its own mutants, exactly as a real runner would see it, and a run
        # over several files sees whichever one currently holds a mutant.
        text = "".join(
            source.read_text(encoding="utf-8") for source in sorted(Path(project_dir).glob("*.gd"))
        )
        failures = sum(1 for kill, where in self.killers.items() if kill in text and where in ran)
        if tuple(ran) in self.dirty:
            failures += 1
        return SuiteResult(2 * len(ran), failures, 0)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        if not self.started:
            self.started = True
            return SuiteResult(self.baseline_tests, 0, 0, suites=self._suites())
        self.selections.append(None)
        return self._verdict(project_dir, list(self.forward))

    def run_selected(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        self.selections.append(tuple(files))
        self.timeouts.append(timeout)
        return self._verdict(project_dir, files)


def _run(lab: Lab, tmp_path: Path, **kwargs: object) -> MutationRun:
    project = tmp_path / "project"
    project.mkdir(parents=True)
    target = project / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    lab.target = target
    return run(
        str(project),
        str(target),
        _SOURCE,
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
        **kwargs,  # type: ignore[arg-type]
    )


def _verdicts(result: MutationRun) -> list[Verdict]:
    return [o.verdict for o in result.outcomes]


def test_each_mutant_runs_only_the_test_files_that_reach_it(tmp_path: Path) -> None:
    lab = Lab()
    result = _run(lab, tmp_path, self_check=0)
    assert _verdicts(result)[:1] == [Verdict.KILLED]
    assert _verdicts(result)[3:4] == [Verdict.KILLED]
    # Three line-5 mutants against a.gd and three line-9 ones against b.gd, plus one confirmation
    # run of each set, the first time that set produced a kill.
    assert lab.selections.count((A,)) == 4
    assert lab.selections.count((B,)) == 4
    assert result.selected >= 5
    assert result.test_files == 2


def test_the_window_hook_is_installed_into_the_marked_copy(tmp_path: Path) -> None:
    lab = Lab()
    _run(lab, tmp_path, self_check=0)
    assert lab.windows_installed == ["_rec"]


def test_the_second_pass_runs_the_same_files_backwards(tmp_path: Path) -> None:
    lab = Lab()
    _run(lab, tmp_path, self_check=0)
    assert lab.marker_files == [(B, A)]


def test_a_spot_no_pass_reached_is_still_no_coverage(tmp_path: Path) -> None:
    lab = Lab(forward={A: {0}, B: set()})
    result = _run(lab, tmp_path, self_check=0)
    assert _verdicts(result)[3:] == [Verdict.NO_COVERAGE] * 3
    assert result.no_coverage == 3


def test_a_load_time_spot_runs_every_test_file(tmp_path: Path) -> None:
    lab = Lab(forward={A: {0}, B: set()}, load_time={1})
    result = _run(lab, tmp_path, self_check=0)
    assert Verdict.NO_COVERAGE not in _verdicts(result)
    # The three line-9 mutants ran the whole suite, and so did the one the self-check sampled,
    # which a size of zero still keeps.
    assert lab.selections.count(None) == 4
    assert result.order_dependent == 0


def _reported(*suites: ReportedSuite) -> SuiteResult:
    return SuiteResult(4, 0, 0, suites=suites)


def test_a_spot_only_a_test_file_with_no_tests_reaches_runs_every_test_file(
    tmp_path: Path,
) -> None:
    """GUT loads a test script before asking it whether to skip, so its member variables can reach
    a line though none of its tests run. A run of that script alone has no tests to report."""
    passed = _reported(ReportedSuite("a", 4, file=A), ReportedSuite("b", 0, file=B))
    lab = Lab(marker_results=(passed, passed))
    _run(lab, tmp_path, self_check=0)
    assert set(lab.selections) == {(A,), None}


def test_a_test_file_counts_every_suite_the_report_gives_it(tmp_path: Path) -> None:
    """An inner class is a suite of its own in GUT's report, and the script around it may hold no
    test. Here the third window stands in for that second one of the same file."""
    passed = _reported(
        ReportedSuite("a", 2, file=A),
        ReportedSuite("b", 0, file=B),
        ReportedSuite("b.Inner", 2, file=B),
    )
    lab = Lab(forward={A: {0}, B: {1}, "": set()}, marker_results=(passed, passed))
    _run(lab, tmp_path, self_check=0)
    assert (B,) in lab.selections


def test_a_test_file_with_no_tests_still_runs_beside_one_that_has_some(tmp_path: Path) -> None:
    passed = _reported(ReportedSuite("a", 4, file=A), ReportedSuite("b", 0, file=B))
    lab = Lab(forward={A: {0, 1}, B: {1}}, marker_results=(passed, passed))
    _run(lab, tmp_path, self_check=0)
    assert (A, B) in lab.selections


def test_a_spot_the_passes_disagree_about_runs_every_test_file(tmp_path: Path) -> None:
    lab = Lab(forward={A: {0}, B: {0, 1}}, reverse={B: {0, 1}, A: set()})
    result = _run(lab, tmp_path, self_check=0)
    assert lab.selections.count(None) >= 3  # the three line-5 mutants
    assert result.order_dependent == 1


@pytest.mark.parametrize("failures", [0, 1], ids=["clean", "tests failed in it"])
@pytest.mark.parametrize(
    ("in_forward", "in_reverse"), [(set(), {1}), ({1}, set())], ids=["reverse only", "forward only"]
)
def test_a_spot_only_one_pass_reached_is_not_reported_as_no_coverage(
    tmp_path: Path, in_forward: set[int], in_reverse: set[int], failures: int
) -> None:
    """Some test ran the line, so "no test reaches it" is false, even when failing tests in the
    reverse pass stop gdmutant from picking tests with it."""
    lab = Lab(
        forward={A: {0}, B: in_forward},
        reverse={B: in_reverse, A: {0}},
        reverse_failures=failures,
    )
    result = _run(lab, tmp_path, self_check=0)
    assert result.no_coverage == 0
    assert lab.selections.count(None) >= 3  # the line-9 mutants run the whole suite


def test_a_kill_from_a_set_that_fails_unmutated_is_not_reported_as_a_kill_by_that_set(
    tmp_path: Path,
) -> None:
    """The suite went red and the mutant was in the tree, which is not the same as the mutant
    having done it."""
    lab = Lab(dirty={(A,)})
    result = _run(lab, tmp_path, self_check=0)
    # a.gd fails on its own whatever the source says, so all three line-5 mutants look killed by
    # it, and none of those kills is believed.
    assert result.order_coupled == 3
    coupled = [o for o in result.outcomes if o.order_coupled]
    assert all(o.selected is None for o in coupled)  # the whole suite decided in the end
    assert [o.verdict for o in coupled] == [Verdict.KILLED, Verdict.SURVIVED, Verdict.SURVIVED]


def test_a_whole_suite_fallback_that_errors_keeps_why(tmp_path: Path) -> None:
    @dataclass
    class WholeBreaks(Lab):
        """Breaks the whole suite for line 5's mutants only, the ones whose kill is untrusted."""

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            text = (Path(project_dir) / "t.gd").read_text(encoding="utf-8")
            if self.started and "y < 2" in text:
                raise RuntimeError("the whole suite broke")
            return super().run(project_dir, timeout)

    result = _run(WholeBreaks(dirty={(A,)}), tmp_path, self_check=0)
    coupled = [o for o in result.outcomes if o.order_coupled]
    assert [(o.verdict, o.error) for o in coupled] == [(Verdict.ERROR, "the whole suite broke")] * 3


def test_a_self_checked_mutant_that_errors_both_ways_keeps_why(tmp_path: Path) -> None:
    @dataclass
    class AlwaysBreaks(Lab):
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            if self.started:
                raise RuntimeError("both broke")
            return super().run(project_dir, timeout)

        def run_selected(
            self, project_dir: str, files: Sequence[str], timeout: float | None = None
        ) -> SuiteResult:
            raise RuntimeError("both broke")

    result = _run(AlwaysBreaks(), tmp_path, self_check=None)
    checked = [o for o in result.outcomes if o.self_checked]
    assert checked
    assert {(o.verdict, o.error) for o in checked} == {(Verdict.ERROR, "both broke")}


def test_a_set_is_confirmed_once_however_many_mutants_it_kills(tmp_path: Path) -> None:
    lab = Lab(killers={_KILL_5: A, "x > 2": A, _KILL_9: B})
    _run(lab, tmp_path, self_check=0)
    # Three line-5 mutants run against a.gd, two of them killed, and a.gd is confirmed once
    # between those two rather than once each.
    assert lab.selections.count((A,)) == 3 + 1


def test_the_reverse_pass_failing_refuses_selection_and_keeps_no_coverage(
    tmp_path: Path,
) -> None:
    lines: list[str] = []
    lab = Lab(forward={A: {0}, B: set()}, reverse_failures=2)
    result = _run(lab, tmp_path, self_check=0, progress=lines.append)
    assert result.no_coverage == 3  # neither pass reached these
    assert result.selected == 0
    assert result.test_files == 0
    assert any("depends on the order its files run in" in line for line in lines)


def test_the_files_that_failed_in_reverse_are_named(tmp_path: Path) -> None:
    lines: list[str] = []
    lab = Lab(
        reverse_failures=1,
        reverse_suites=(ReportedSuite(B, 2, failures=1), ReportedSuite(A, 2)),
    )
    _run(lab, tmp_path, self_check=0, progress=lines.append)
    assert any(f"({B})" in line for line in lines)


class _Stubborn(Lab):
    """A runner that runs its own idea of the suite whatever file list it is handed."""

    def run_markers_files(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        return super().run_markers_files(project_dir, list(self.forward), timeout)


def _stubborn() -> Lab:
    return _Stubborn()


def test_a_runner_that_ignores_the_file_list_refuses_selection(tmp_path: Path) -> None:
    """Such a runner would run everything for every mutant while the summary claimed a saving. The
    reverse pass is the one place that can be seen, because it is the one pass whose answer is
    known in advance."""
    lines: list[str] = []
    result = _run(_stubborn(), tmp_path, self_check=0, progress=lines.append)
    assert result.selected == 0
    assert result.test_files == 0
    assert any("does not run only the test files it is given" in line for line in lines)
    assert any("configuration file" in line for line in lines)


def test_a_runner_that_ignores_the_file_list_still_counts_what_the_reverse_pass_reached(
    tmp_path: Path,
) -> None:
    """Selection stops, but a line only the reverse pass reached is still a line a test reaches."""
    lab = _Stubborn(forward={A: {0}, B: set()}, reverse={B: {1}, A: {0}})
    result = _run(lab, tmp_path, self_check=0)
    assert result.selected == 0
    assert result.no_coverage == 0


def test_neither_refusal_needs_anyone_listening(tmp_path: Path) -> None:
    """A run with no progress callback still refuses selection, quietly and correctly."""
    for lab in (Lab(reverse_failures=1), _stubborn()):
        result = _run(lab, tmp_path / f"quiet-{id(lab)}", self_check=0)
        assert result.selected == 0
        assert result.test_files == 0


def test_the_progress_line_says_what_the_map_bought(tmp_path: Path) -> None:
    lines: list[str] = []
    _run(Lab(forward={A: {0}, B: set()}), tmp_path, self_check=0, progress=lines.append)
    assert any("run only the test files that reach them, out of 2" in line for line in lines)
    assert any("marked lines were reached differently in the two passes" in line for line in lines)


def test_a_reverse_pass_that_is_broken_some_other_way_still_stops_the_run(
    tmp_path: Path,
) -> None:
    lab = Lab(reverse_missing={B})  # one window fewer than its report names
    with pytest.raises(CoverageRunFailed) as caught:
        _run(lab, tmp_path, self_check=0)
    assert "not clean (reverse pass)" in str(caught.value)
    assert "1 test files opened a coverage window" in str(caught.value)


def test_a_forward_pass_whose_hook_never_fired_stops_the_run(tmp_path: Path) -> None:
    lab = Lab(forward={}, load_time={0, 1})
    with pytest.raises(CoverageRunFailed, match="no test file opened a coverage window"):
        _run(lab, tmp_path, self_check=0)


def test_a_map_that_credits_the_wrong_test_file_is_caught_by_the_self_check(
    tmp_path: Path,
) -> None:
    """The dangerous direction, built on purpose: the one test that can kill a mutant is not in
    the map, so a selected run reports it as survived while the whole suite kills it."""
    lab = Lab(forward={A: {1}, B: {0}})  # both spots credited to the wrong file
    with pytest.raises(CoverageSelfCheckFailed) as caught:
        _run(lab, tmp_path, self_check=None)
    assert "against the 1 test files the marker run chose for it gave 'survived'" in str(
        caught.value
    )
    assert "running it against the whole suite gave 'killed'" in str(caught.value)


def test_the_self_check_passes_when_the_map_is_right(tmp_path: Path) -> None:
    lab = Lab()
    result = _run(lab, tmp_path, self_check=None)
    assert result.selection_checked == 6
    assert result.no_coverage_checked == 0
    assert _verdicts(result) == [
        Verdict.KILLED,
        Verdict.SURVIVED,
        Verdict.SURVIVED,
        Verdict.KILLED,
        Verdict.SURVIVED,
        Verdict.SURVIVED,
    ]


def test_the_self_check_covers_both_kinds_at_once(tmp_path: Path) -> None:
    # b.gd reaches nothing, so it catches nothing either: the three line-9 mutants really are
    # unreached, and the whole suite must agree by letting them survive.
    lab = Lab(forward={A: {0}, B: set()}, killers={_KILL_5: A})
    result = _run(lab, tmp_path, self_check=None)
    assert result.no_coverage_checked == 3
    assert result.selection_checked == 3


def test_selection_survives_the_parallel_path_too(tmp_path: Path) -> None:
    lab = Lab()
    result = _run(lab, tmp_path, self_check=0, jobs=2)
    assert _verdicts(result)[0] is Verdict.KILLED
    assert result.selected >= 5


# --- what the summary says ----------------------------------------------------------------------


def _outcome(
    verdict: Verdict, selected: int | None = None, coupled: bool = False, checked: bool = False
) -> MutantOutcome:
    mutant = Mutant("f.gd", Span(1, 1, 1, 2), "numeric", "0", "1")
    return MutantOutcome(
        mutant, verdict, self_checked=checked, selected=selected, order_coupled=coupled
    )


def test_the_summary_reports_the_share_of_the_suite_each_mutant_ran() -> None:
    summary = console_summary(
        MutationRun(
            (_outcome(Verdict.KILLED, 2), _outcome(Verdict.SURVIVED, None)),
            coverage_analysis=True,
            test_files=10,
        )
    )
    assert "  selected: 1 of 2 mutants ran only the test files chosen for them" in summary
    assert "(the suite has 10 test files)" in summary
    # One mutant ran 2 of 10 files and one ran all 10, so 60% of the suite per mutant.
    assert "  test files run: 60.0% of the suite per mutant, on average" in summary


def test_the_summary_names_one_test_file_in_the_singular() -> None:
    summary = console_summary(
        MutationRun((_outcome(Verdict.KILLED, 1),), coverage_analysis=True, test_files=1)
    )
    assert "(the suite has 1 test file)" in summary


def test_the_summary_counts_order_dependent_lines_and_order_coupled_kills() -> None:
    summary = console_summary(
        MutationRun(
            (_outcome(Verdict.KILLED, None, coupled=True),),
            coverage_analysis=True,
            test_files=4,
            order_dependent=2,
            order_coupled_sets=((A, B),),
        )
    )
    assert "  order-dependent lines: 2" in summary
    assert "  order-coupled kills: 1" in summary
    assert f"    these do not pass on their own: {A}, {B}" in summary


@pytest.mark.parametrize(("count", "tail"), [(4, "and 1 more such set"), (5, "and 2 more such")])
def test_the_summary_names_a_few_coupled_sets_and_counts_the_rest(count: int, tail: str) -> None:
    """A run where every set is coupled has one problem, not fifty, so the list is capped."""
    summary = console_summary(
        MutationRun(
            (_outcome(Verdict.KILLED, None, coupled=True),),
            coverage_analysis=True,
            test_files=9,
            order_coupled_sets=tuple((f"res://t/{n}.gd",) for n in range(count)),
        )
    )
    assert summary.count("these do not pass on their own") == 3
    assert tail in summary


def test_the_summary_says_nothing_about_selection_when_there_was_none() -> None:
    summary = console_summary(MutationRun((_outcome(Verdict.KILLED),), coverage_analysis=True))
    assert "selected:" not in summary
    assert "test files run:" not in summary


def test_the_share_is_unknown_when_no_mutant_ran() -> None:
    run_ = MutationRun((_outcome(Verdict.IGNORED),), coverage_analysis=True, test_files=3)
    assert run_.selected_share is None
    assert "test files run:" not in console_summary(run_)


def test_the_share_is_unknown_without_a_suite_to_be_a_share_of() -> None:
    assert MutationRun((_outcome(Verdict.KILLED, 2),)).selected_share is None


def test_the_summary_reports_both_halves_of_the_self_check() -> None:
    summary = console_summary(
        MutationRun(
            (
                _outcome(Verdict.NO_COVERAGE, checked=True),
                _outcome(Verdict.KILLED, 2, checked=True),
                _outcome(Verdict.SURVIVED, 2),
            ),
            coverage_analysis=True,
            test_files=5,
        )
    )
    assert "re-ran 1 of the 1 no-coverage mutants against the whole suite" in summary
    assert (
        "\nCoverage self-check: re-ran 1 of the 2 mutants that ran only some test files against "
        "the whole suite, and every one got the same verdict there.\n"
    ) in summary + "\n"


def test_an_empty_map_is_an_empty_map_and_says_so() -> None:
    summary = console_summary(MutationRun((_outcome(Verdict.KILLED),), coverage_analysis=True))
    assert "compared 0 mutants, because nothing was decided from the coverage map" in summary


def test_the_map_carries_the_suites_own_file_list() -> None:
    built = CoverageMap(files={}, order_dependent=frozenset(), test_files=(A, B))
    assert built.test_files == (A, B)


# --- what the run is told, word for word --------------------------------------------------------
#
# A message a run stops on, or changes what it does on, is read by a person deciding what to fix,
# so each one is pinned whole rather than by a phrase out of it. One assertion per message also
# happens to be the cheapest way to hold a whole sentence against a mutation run.


def test_the_line_that_says_the_second_pass_is_starting(tmp_path: Path) -> None:
    """The only thing said between two passes that each take as long as the whole suite. A run
    that goes quiet there is the shape people read as hung."""
    lines: list[str] = []
    _run(Lab(), tmp_path, self_check=0, progress=lines.append)
    assert "running the suite once more, files in reverse order ..." in lines


def test_the_refusal_names_no_files_when_the_report_named_none(tmp_path: Path) -> None:
    """A framework can report a failure without saying which file it was in. The sentence has to
    read as a sentence then, rather than trailing an empty bracket."""
    lines: list[str] = []
    _run(Lab(reverse_failures=2), tmp_path, self_check=0, progress=lines.append)
    (said,) = [line for line in lines if "opposite order" in line]
    assert said == (
        "coverage: 2 tests failed when the same files ran in the opposite order, so this suite "
        "depends on the order its files run in. Running only some of them could change a verdict, "
        "so gdmutant will not select tests for this run. It still reports the mutants no test "
        "reaches."
    )


def test_the_refusal_tells_apart_two_files_whose_suites_share_a_name(tmp_path: Path) -> None:
    # A GdUnit4 suite's name is only the file's stem.
    lines: list[str] = []
    same = tuple(ReportedSuite("t", 2, failures=1, file=file) for file in (B, A, A))
    _run(
        Lab(reverse_failures=3, reverse_suites=same), tmp_path, self_check=0, progress=lines.append
    )
    (said,) = [line for line in lines if "opposite order" in line]
    assert f"opposite order ({A}, {B}), so" in said


def test_the_refusal_for_an_order_dependent_suite_in_full(tmp_path: Path) -> None:
    lines: list[str] = []
    # One failure and one error, so a message that added them and one that subtracted them
    # cannot both read as 2.
    lab = Lab(
        reverse_failures=1,
        reverse_errors=1,
        reverse_suites=(ReportedSuite(B, 2, failures=1), ReportedSuite(A, 2, errors=1)),
    )
    _run(lab, tmp_path, self_check=0, progress=lines.append)
    (said,) = [line for line in lines if "opposite order" in line]
    assert said == (
        f"coverage: 2 tests failed when the same files ran in the opposite order ({A}, {B}), so "
        "this suite depends on the order its files run in. Running only some of them could change "
        "a verdict, so gdmutant will not select tests for this run. It still reports the mutants "
        "no test reaches."
    )


def test_the_refusal_for_a_runner_that_ignores_the_list_in_full(tmp_path: Path) -> None:
    lines: list[str] = []
    _run(_stubborn(), tmp_path, self_check=0, progress=lines.append)
    (said,) = [line for line in lines if "does not run only" in line]
    assert said == (
        "coverage: the runner was asked for 2 test files in a set order and ran 2 in another, so "
        "it does not run only the test files it is given. Running fewer tests for a mutant would "
        "change nothing, so gdmutant will not select tests for this run. It still reports the "
        "mutants no test reaches. A test framework that reads its own configuration file is the "
        "usual cause: check whether it names test directories of its own there."
    )


def test_what_the_map_bought_in_full(tmp_path: Path) -> None:
    lines: list[str] = []
    _run(Lab(forward={A: {0}, B: set()}), tmp_path, self_check=1, progress=lines.append)
    (said,) = [line for line in lines if line.startswith("coverage: ")]
    assert said == (
        "coverage: 3 of 6 mutants sit where no test reaches, so they need no run. 3 run only the "
        "test files that reach them, out of 2, and 0 run the whole suite (0 marked lines were "
        "reached differently in the two passes). The self-check runs 2 of them against the whole "
        "suite anyway."
    )


def test_the_self_checks_disagreement_message_in_full(tmp_path: Path) -> None:
    lab = Lab(forward={A: {1}, B: {0}})  # both spots credited to the wrong file
    with pytest.raises(CoverageSelfCheckFailed) as caught:
        _run(lab, tmp_path, self_check=None)
    assert str(caught.value).endswith(
        " against the 1 test files the marker run chose for it gave 'survived', but running it "
        "against the whole suite gave 'killed'. Some test that can tell the difference is not in "
        "the map, so no selected verdict in this run can be trusted. Turn coverage analysis off "
        "(--coverage-analysis off), or use --coverage-analysis all, to run without it."
    )
    assert str(caught.value).startswith("the coverage self-check failed: running ")


def test_which_pass_a_marker_run_failed_in_is_named(tmp_path: Path) -> None:
    """Two passes, two chances to fail, and a message that does not say which one is a message
    that sends a reader to read the wrong half of the run."""
    forward = Lab(forward={}, load_time={0, 1})
    with pytest.raises(CoverageRunFailed) as first:
        _run(forward, tmp_path / "forward", self_check=0)
    assert "not clean (forward pass)" in str(first.value)

    lost = Lab(reverse={B: set(), A: set()})
    with pytest.raises(CoverageRunFailed) as no_hit:
        _run(lost, tmp_path / "lost", self_check=0)
    assert "not clean (reverse pass)" in str(no_hit.value)
    assert "no marker recorded a single hit, though" in str(no_hit.value)

    class Broken(Lab):
        def run_markers_files(
            self, project_dir: str, files: Sequence[str], timeout: float | None = None
        ) -> SuiteResult:
            raise RuntimeError("Godot fell over")

    with pytest.raises(CoverageRunFailed) as second:
        _run(Broken(), tmp_path / "reverse", self_check=0)
    assert str(second.value).startswith(
        "the coverage marker run could not run the suite (reverse pass): Godot fell over"
    )

    class Slow(Lab):
        def run_markers_files(
            self, project_dir: str, files: Sequence[str], timeout: float | None = None
        ) -> SuiteResult:
            raise SuiteTimeout("exceeded 9s", 9.0)

    with pytest.raises(CoverageRunFailed) as third:
        _run(Slow(), tmp_path / "slow", self_check=0)
    assert str(third.value).startswith(
        "the coverage marker run (reverse pass) ran past its 9s time limit. "
    )


# --- a test that fails only in the marker run ---------------------------------------------------

C = "res://t/c.gd"


def _pass(*failed: str, file: bool = True, **more: Any) -> SuiteResult:
    """A marker pass over a.gd, b.gd and c.gd, two tests each, in which one test of each of
    `failed` fails. With `file` off the report names no suite's file."""
    suites = tuple(
        ReportedSuite(name, 2, int(name in failed), file=name if file else "") for name in (A, B, C)
    )
    return SuiteResult(more.pop("tests", 6), len(failed), 0, suites=suites, **more)


def _failing(first: SuiteResult, second: SuiteResult | None = None, **more: Any) -> Lab:
    """A lab where a.gd reaches line 5, nothing reaches line 9, and c.gd is what kills line 9."""
    more.setdefault("forward", {A: {0}, B: set(), C: set()})
    more.setdefault("killers", {_KILL_5: A, _KILL_9: C})
    return Lab(baseline_tests=6, marker_results=(first, second or first), **more)


def _warning(lines: list[str]) -> str:
    (said,) = [line for line in lines if "tests that pass without markers failed" in line]
    return said


_NO_VERDICT = (
    "coverage: tests that pass without markers failed in the marker run, in {}. A failing test may "
    "stop before code it reaches, so gdmutant cannot tell which code no test reaches. "
)
_WHOLE = "Every mutant runs the whole suite, and none is reported as no coverage."


def test_a_file_that_failed_only_in_the_marker_run_runs_for_every_mutant(tmp_path: Path) -> None:
    lines: list[str] = []
    lab = _failing(_pass(C))
    result = _run(lab, tmp_path, self_check=0, progress=lines.append)
    # The reached mutants run their own file and the failing one. The unreached ones run the
    # failing one, which is what catches the first of them: "no coverage" would have been wrong.
    assert [o.files for o in result.outcomes] == [(A, C)] * 3 + [(C,)] * 3
    assert _verdicts(result) == [Verdict.KILLED, Verdict.SURVIVED, Verdict.SURVIVED] * 2
    assert _warning(lines) == _NO_VERDICT.format(C) + (
        "Every mutant runs those files too, and none is reported as no coverage."
    )
    assert (
        "coverage: of 6 mutants, 6 run only the test files that reach them and the ones that "
        "failed, out of 3, and 0 run the whole suite (0 marked lines were reached differently in "
        "the two passes). The self-check runs 1 of them against the whole suite anyway."
    ) in lines


def test_every_verdict_past_a_failing_file_matches_the_whole_suite(tmp_path: Path) -> None:
    result = _run(_failing(_pass(C)), tmp_path, self_check=None)  # it raises on a disagreement
    assert result.self_checked == 6


def test_a_failing_file_that_fails_without_a_mutant_kills_nothing(tmp_path: Path) -> None:
    """The failing files are judged in an unmarked copy like any others. When they fail there on
    their own, with no mutant, the whole suite decides."""
    lab = _failing(_pass(C), dirty={(C,)})
    result = _run(lab, tmp_path, self_check=0)
    assert _verdicts(result)[3:] == [Verdict.KILLED, Verdict.SURVIVED, Verdict.SURVIVED]
    assert [o.order_coupled for o in result.outcomes] == [False] * 3 + [True] * 3


@pytest.mark.parametrize(
    "lab",
    [
        _failing(_pass(C), load_time={1}),
        _failing(_pass(C), reverse={A: {0}, B: {1}, C: set()}),
        _failing(_pass(C), spots={5: 0}),
    ],
    ids=["load time", "reached in one pass only", "no marker"],
)
def test_a_mutant_that_ran_the_whole_suite_still_does_past_a_failing_file(
    tmp_path: Path, lab: Lab
) -> None:
    result = _run(lab, tmp_path, self_check=0)
    assert [o.files for o in result.outcomes] == [(A, C)] * 3 + [None] * 3
    assert result.no_coverage == 0


def _runs_everything(lab: Lab, tmp_path: Path) -> list[str]:
    """Run `lab`, check every mutant ran the whole suite, and return what the run said."""
    lines: list[str] = []
    result = _run(lab, tmp_path, self_check=0, progress=lines.append)
    assert lab.selections == [None] * 6
    assert Verdict.NO_COVERAGE not in _verdicts(result)
    assert _warning(lines) == _NO_VERDICT.format(C) + _WHOLE
    assert not any("sit where no test reaches" in line for line in lines)
    assert not any("still reports the mutants no test reaches" in line for line in lines)
    return lines


def test_a_failing_file_in_a_marker_run_with_no_hit_runs_everything(tmp_path: Path) -> None:
    lab = _failing(_pass(C), forward={A: set(), B: set(), C: set()})
    lines = _runs_everything(lab, tmp_path)
    assert any("no test reached any marked line" in line for line in lines)
    assert lab.marker_files == []  # no second pass


@pytest.mark.parametrize(
    ("reverse", "named"),
    [
        (_pass(B), B),
        (_pass(B, C), f"{B}, {C}"),
        (_pass(), "no file"),
        (_pass(C, file=False), C),
        (SuiteResult(6, 1, 0, suites=_pass().suites), "files the runner did not name"),
    ],
)
def test_a_reverse_pass_that_fails_other_files_stops_selecting(
    tmp_path: Path, reverse: SuiteResult, named: str
) -> None:
    lines = _runs_everything(_failing(_pass(C), reverse), tmp_path)
    assert (
        f"coverage: tests failed in {C} in the first marker run, and in {named} when the same "
        "files ran in the opposite order. The failures depend on the order the files run in, so "
        "gdmutant will not select tests for this run."
    ) in lines


def test_a_runner_that_ignores_the_list_past_a_failing_file_runs_everything(
    tmp_path: Path,
) -> None:
    more = {"forward": {A: {0}, B: set(), C: set()}, "killers": {_KILL_9: C}}
    results = (_pass(C), _pass(C))
    lab = _Stubborn(baseline_tests=6, marker_results=results, **more)  # type: ignore[arg-type]
    lines = _runs_everything(lab, tmp_path)
    (said,) = [line for line in lines if "does not run only the test files it is given" in line]
    assert "will not select tests for this run. A test framework that reads" in said


def test_no_failing_file_rule_needs_anyone_listening(tmp_path: Path) -> None:
    for name, reverse in (("same", _pass(C)), ("other", _pass(B))):
        result = _run(_failing(_pass(C), reverse), tmp_path / name, self_check=0)
        assert result.no_coverage == 0


@pytest.mark.parametrize(
    "forward",
    [
        _pass(C, file=False),
        SuiteResult(6, 1, 0, suites=_pass().suites),
        # One failure with a file and one without, and a file no window opened for.
        replace(_pass(B, C), suites=(*_pass(B).suites[:2], ReportedSuite(C, 2, 1))),
        replace(_pass(C), suites=(*_pass().suites[:2], ReportedSuite("c", 2, 1, file="c.gd"))),
    ],
)
def test_a_failure_with_no_file_to_run_still_stops_the_run(
    tmp_path: Path, forward: SuiteResult
) -> None:
    lab = _failing(forward)
    with pytest.raises(CoverageRunFailed, match="not every test passed in the marker run"):
        _run(lab, tmp_path, self_check=0)
    assert lab.selections == []


@pytest.mark.parametrize(
    ("broken", "said"),
    [
        (_pass(C, runtime_error="SCRIPT ERROR: x"), "holds a runtime error"),
        (_pass(C, tests=5), "ran 5 tests, but the baseline ran 6"),
        (replace(_pass(C), suites=_pass(C).suites[1:]), "3 test files opened a coverage window"),
    ],
)
@pytest.mark.parametrize("pass_name", ["forward", "reverse"])
def test_any_other_broken_rule_still_stops_a_run_with_a_failing_file(
    tmp_path: Path, broken: SuiteResult, said: str, pass_name: str
) -> None:
    lab = _failing(*((broken, None) if pass_name == "forward" else (_pass(C), broken)))
    with pytest.raises(CoverageRunFailed) as caught:
        _run(lab, tmp_path, self_check=0)
    assert f"not clean ({pass_name} pass)" in str(caught.value)
    assert said in str(caught.value)
    assert "not every test passed" in str(caught.value)


@dataclass
class _LosesHits(Lab):
    """A run whose `lost` pass ends without its hits file, as a crash at exit leaves it."""

    lost: str = "forward"

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        result = super().run_markers(project_dir, timeout)
        if self.lost == "forward":
            self._lose()
        return result

    def run_markers_files(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        result = super().run_markers_files(project_dir, files, timeout)
        self._lose()
        return result

    def _lose(self) -> None:
        assert self.hits_path is not None
        self.hits_path.unlink()


@pytest.mark.parametrize("failed", [(), (C,)], ids=["every test passed", "a test failed"])
@pytest.mark.parametrize("lost", ["forward", "reverse"])
def test_a_pass_that_lost_its_hits_file_stops_the_run(
    tmp_path: Path, lost: str, failed: tuple[str, ...]
) -> None:
    """A failing test has a way forward, but not in a pass that recorded nothing readable."""
    results = (_pass(*failed) if lost == "forward" else _pass(), _pass(*failed))
    lab = _LosesHits(
        forward={A: {0}, B: set(), C: set()}, baseline_tests=6, marker_results=results, lost=lost
    )
    with pytest.raises(CoverageRunFailed) as caught:
        _run(lab, tmp_path, self_check=0)
    assert f"not clean ({lost} pass)" in str(caught.value)
    assert "the recorder wrote no hits file" in str(caught.value)
    assert ("not every test passed" in str(caught.value)) == bool(failed)
    assert lab.selections == []


def test_a_reverse_pass_with_no_hit_still_stops_a_run_with_a_failing_file(tmp_path: Path) -> None:
    lab = _failing(_pass(C), reverse={A: set(), B: set(), C: set()})
    with pytest.raises(CoverageRunFailed, match="no marker recorded a single hit"):
        _run(lab, tmp_path, self_check=0)


def test_a_saved_map_keeps_the_failing_files_and_the_warning(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    target = project / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    sources = {str(target): _SOURCE}
    saving: list[str] = []
    state = measure(
        str(project),
        sources,
        lab := _failing(_pass(C)),
        ADAPTER,
        progress=saving.append,
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
    )
    path = tmp_path / "baseline.json"
    save(str(path), state, str(project), sources, {}, "v", [])
    loaded = load(str(path), str(project), sources, {}, "v", [])
    assert loaded == state
    lines: list[str] = []
    result = _run(
        _failing(_pass(C)), tmp_path / "slice", self_check=0, saved=loaded, progress=lines.append
    )
    assert [o.files for o in result.outcomes] == [(A, C)] * 3 + [(C,)] * 3
    assert _warning(lines) == _warning(saving)
    assert result.coverage_unknown == "tests failed in the marker run"


_NO_HIT = "no marker recorded a hit for any of these mutants"


@pytest.mark.parametrize(
    ("why", "lab"),
    [
        ("tests failed in the marker run", _failing(_pass(C), killers={})),
        (_NO_HIT, _failing(_pass(), killers={}, forward={A: set(), B: set(), C: set()})),
        (_NO_HIT, _failing(_pass(), killers={}, spots={})),
    ],
    ids=["a test failed", "no hit", "no marker could be placed"],
)
def test_both_summaries_say_when_the_marker_run_could_not_tell(
    tmp_path: Path, why: str, lab: Lab
) -> None:
    result = _run(lab, tmp_path, self_check=0)
    assert result.coverage_unknown == why
    assert aggregate_runs({"f.gd": result}, CoverageAnalysis.PER_FILE).coverage_unknown == why
    pointer = (
        "Some of these survivors may be lines no test reaches. This run could not tell the two "
        f"apart: {why}."
    )
    console = console_summary(result).splitlines()
    assert f"  no coverage: not reported, {why}" in console
    assert not any("no coverage: 0" in line for line in console)
    assert pointer in console
    markdown = job_summary_markdown(result).splitlines()
    at = markdown.index(f"No coverage: not reported, {why}.")
    assert markdown[0] == "## gdmutant: mutation report"
    assert (markdown[at - 1], markdown[at + 1]) == ("", "")
    assert not any("0 no coverage" in line for line in markdown)
    assert pointer in markdown


def test_a_run_with_no_survivor_still_says_the_marker_run_could_not_tell() -> None:
    result = MutationRun((), coverage_analysis=True, coverage_unknown="tests failed")
    assert unreached_survivors_pointer(result) is None
    assert "  no coverage: not reported, tests failed" in console_summary(result)


def test_a_clean_marker_run_still_counts_no_coverage(tmp_path: Path) -> None:
    result = _run(_failing(_pass(), killers={}), tmp_path, self_check=0)
    assert result.coverage_unknown == ""
    assert "  no coverage: 3  (no test reaches it" in console_summary(result)
    assert "**3 no coverage**" in job_summary_markdown(result)
    assert unreached_survivors_pointer(result) is None


# --- what a selected run is handed --------------------------------------------------------------


def test_a_selected_run_gets_the_per_mutant_budget(tmp_path: Path) -> None:
    """The budget is derived from the baseline and scaled for the workers, so a selected run that
    fell back to the runner's own default would call a hang a pass."""
    lab = Lab()
    _run(lab, tmp_path, self_check=0, timeout=12.5)
    assert lab.timeouts
    assert set(lab.timeouts) == {12.5}


def test_the_marked_copy_is_what_the_hook_and_both_passes_are_pointed_at(tmp_path: Path) -> None:
    """The fake asserts it on every call; this is the test that says so out loud, and that fails
    if any of those calls ever stops being made."""
    lab = Lab()
    _run(lab, tmp_path, self_check=0)
    assert lab.copy is not None
    assert lab.windows_installed == ["_rec"]
    assert lab.marker_files == [(B, A)]


# --- the verdict a selected mutant ends up with -------------------------------------------------


def test_a_hang_under_selection_and_a_kill_from_the_whole_suite_are_one_answer(
    tmp_path: Path,
) -> None:
    """Killed and timeout both mean a test caught it, and a smaller set of files can legitimately
    turn a hang into a plain failure. The self-check must not call that a disagreement."""

    class Hangs(Lab):
        def run_selected(
            self, project_dir: str, files: Sequence[str], timeout: float | None = None
        ) -> SuiteResult:
            result = super().run_selected(project_dir, files, timeout)
            if result.failed:
                raise SuiteTimeout("the selected files hung", 1.0)
            return result

    result = _run(Hangs(), tmp_path, self_check=None)
    assert result.outcomes[0].verdict is Verdict.TIMEOUT
    assert result.outcomes[0].self_checked


def test_a_self_check_disagreement_says_why_the_selected_run_failed(tmp_path: Path) -> None:
    class SelectedBreaks(Lab):
        def run_selected(
            self, project_dir: str, files: Sequence[str], timeout: float | None = None
        ) -> SuiteResult:
            raise RuntimeError("the selected files broke")

    with pytest.raises(CoverageSelfCheckFailed) as caught:
        _run(SelectedBreaks(), tmp_path, self_check=None)
    assert str(caught.value).endswith("\nThe selected run failed with:\nthe selected files broke")


def test_a_self_check_disagreement_says_why_the_whole_suite_run_failed(tmp_path: Path) -> None:
    class WholeBreaks(Lab):
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            if self.started:
                raise RuntimeError("the whole suite broke")
            return super().run(project_dir, timeout)

    with pytest.raises(CoverageSelfCheckFailed) as caught:
        _run(WholeBreaks(), tmp_path, self_check=None)
    assert str(caught.value).endswith(
        "to run without it.\nThe whole-suite run failed with:\nthe whole suite broke"
    )


def test_a_self_checked_mutant_keeps_its_own_identity_and_its_file_count(tmp_path: Path) -> None:
    result = _run(Lab(), tmp_path, self_check=None)
    assert [o.mutant for o in result.outcomes] == [o.mutant for o in result.outcomes if o.mutant]
    assert result.selected == 6  # every one of them ran one file, self-checked or not
    assert {o.selected for o in result.outcomes} == {1}


def test_an_order_coupled_kill_stays_order_coupled_when_the_self_check_reruns_it(
    tmp_path: Path,
) -> None:
    """The two paths meet here: a mutant can be both, and the self-check's whole-suite run must not
    quietly drop what the confirmation found."""
    result = _run(Lab(dirty={(A,)}), tmp_path, self_check=None)
    assert result.order_coupled == 3
    assert {o.selected for o in result.outcomes if o.order_coupled} == {None}


def test_the_sets_that_failed_unmutated_reach_the_run(tmp_path: Path) -> None:
    result = _run(Lab(dirty={(A,)}), tmp_path, self_check=0)
    assert result.order_coupled_sets == ((A,),)


def test_a_kill_is_confirmed_on_the_parallel_path_too(tmp_path: Path) -> None:
    """``--jobs`` workers share one cache of confirmed sets, so the confirmation has to reach them
    at all. A worker that never got it would believe a kill its own files cannot be trusted for."""
    result = _run(Lab(dirty={(A,)}), tmp_path, self_check=0, jobs=2)
    assert result.order_coupled == 3
    assert result.order_coupled_sets == ((A,),)


# --- what the plan says about mutants after the first unreached one -----------------------------


def test_an_unreached_mutant_does_not_stop_the_ones_after_it_being_selected(
    tmp_path: Path,
) -> None:
    """The first mutants of the file are the unreached ones here, so a scan that stopped at one
    would leave everything after it running the whole suite while the summary said otherwise."""
    lab = Lab(forward={A: set(), B: {1}}, killers={_KILL_9: B})
    result = _run(lab, tmp_path, self_check=0, progress=None)
    assert result.no_coverage == 3  # the three line-5 mutants
    assert result.selected == 3  # and the three line-9 ones still ran only b.gd
    assert lab.selections.count((B,)) == 3 + 1  # three runs plus the one confirmation


def test_a_refused_selection_reports_no_order_dependent_lines(tmp_path: Path) -> None:
    """There is no map to have disagreed about anything, so the count is zero rather than a
    leftover from a map that was never built."""
    result = _run(Lab(reverse_failures=1), tmp_path, self_check=0)
    assert result.order_dependent == 0
    assert result.test_files == 0


# --- the many-file entry point ------------------------------------------------------------------


def _run_many(lab: Lab, tmp_path: Path, **kwargs: object) -> dict[str, MutationRun]:
    """`run_paths` over two files of the same shape, with selection on."""
    project = tmp_path / "project"
    project.mkdir(parents=True)
    sources = {}
    for name in ("t.gd", "u.gd"):
        target = project / name
        target.write_text(_SOURCE, encoding="utf-8")
        sources[str(target)] = _SOURCE
    lab.target = project / "t.gd"
    return run_paths(
        str(project),
        sources,
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
        **kwargs,  # type: ignore[arg-type]
    )


def test_a_many_file_run_selects_for_every_file(tmp_path: Path) -> None:
    lab = Lab()
    runs = _run_many(lab, tmp_path, self_check=0)
    assert len(runs) == 2
    for run_ in runs.values():
        assert run_.test_files == 2
        assert run_.selected == 6  # every mutant of every file ran one test file


def test_a_set_confirmed_for_one_file_is_not_confirmed_again_for_the_next(
    tmp_path: Path,
) -> None:
    """The confirmation is a whole extra suite run, and a set that passed unmutated while the first
    file's mutants ran has not changed by the time the second file's do."""
    lab = Lab()
    _run_many(lab, tmp_path, self_check=0)
    # Two files, three line-5 mutants each against a.gd, and a.gd confirmed once between them.
    assert lab.selections.count((A,)) == 6 + 1


def test_every_files_run_carries_the_marker_runs_own_facts(tmp_path: Path) -> None:
    """One marker run covers every file, so each file's run reports the same suite size and the
    same count of lines the two passes disagreed about."""
    lab = Lab(forward={A: {0}, B: {0, 1}}, reverse={B: {0, 1}, A: set()})
    runs = _run_many(lab, tmp_path, self_check=0)
    assert [run_.test_files for run_ in runs.values()] == [2, 2]
    assert [run_.order_dependent for run_ in runs.values()] == [1, 1]


def test_a_single_file_run_without_coverage_analysis_claims_no_suite_size(
    tmp_path: Path,
) -> None:
    """The same rule as the many-file run below, on the entry point that has its own copy of it:
    nothing measured the suite, so nothing may report a size for it."""
    project = tmp_path / "project"
    project.mkdir(parents=True)
    target = project / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    lab = Lab()
    lab.target = target
    result = run(str(project), str(target), _SOURCE, lab, ADAPTER)
    assert (result.test_files, result.order_dependent) == (0, 0)
    assert result.coverage_analysis is False
    assert result.order_coupled_sets == ()


def test_a_many_file_run_without_coverage_analysis_claims_no_suite_size(tmp_path: Path) -> None:
    """Nothing measured the suite, so nothing may report a size for it. A number here would make
    the summary state a saving on a run that never selected anything."""
    project = tmp_path / "project"
    project.mkdir(parents=True)
    sources = {}
    for name in ("t.gd", "u.gd"):
        target = project / name
        target.write_text(_SOURCE, encoding="utf-8")
        sources[str(target)] = _SOURCE
    lab = Lab()
    lab.target = project / "t.gd"
    runs = run_paths(str(project), sources, lab, ADAPTER)
    assert [run_.test_files for run_ in runs.values()] == [0, 0]
    assert [run_.order_dependent for run_ in runs.values()] == [0, 0]
    assert [run_.coverage_analysis for run_ in runs.values()] == [False, False]


def test_every_files_run_carries_the_sets_that_failed_unmutated(tmp_path: Path) -> None:
    runs = _run_many(Lab(dirty={(A,)}), tmp_path, self_check=0)
    assert [run_.order_coupled for run_ in runs.values()] == [3, 3]
    assert list(runs.values())[-1].order_coupled_sets == ((A,),)


# --- what the aggregate report is built from ----------------------------------------------------


def _run_with(**kwargs: object) -> MutationRun:
    return MutationRun((_outcome(Verdict.KILLED, 1),), coverage_analysis=True, **kwargs)  # type: ignore[arg-type]


def test_the_aggregate_merges_the_coupled_sets_and_keeps_the_run_level_facts() -> None:
    """The marker run covers every file at once, so the file counts are the same on each run and
    the first one has them. The coupled sets are found as the run goes, so they are not."""
    runs = {
        "a.gd": _run_with(test_files=7, order_dependent=2, order_coupled_sets=((A,),)),
        "b.gd": _run_with(test_files=7, order_dependent=2, order_coupled_sets=((A,), (B,))),
    }
    merged = aggregate_runs(runs, CoverageAnalysis.PER_FILE)
    assert merged.test_files == 7
    assert merged.order_dependent == 2
    assert merged.order_coupled_sets == ((A,), (B,))
    assert len(merged.outcomes) == 2


def test_the_aggregate_of_nothing_is_empty_rather_than_an_error() -> None:
    merged = aggregate_runs({}, CoverageAnalysis.OFF)
    assert merged.coverage_unknown == ""
    assert (merged.outcomes, merged.test_files, merged.order_coupled_sets) == ((), 0, ())
    assert merged.order_dependent == 0
    assert merged.coverage_analysis is False


# --- the per-mutant time budget, from both entry points ----------------------------------------


def _budget_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("budget:")]


def test_a_run_says_when_the_baselines_report_gave_no_durations(tmp_path: Path) -> None:
    """The budget's own "this did not work" line, from the one-file entry point.

    `Lab`'s report carries no `time` attributes, which is exactly the case the note exists for:
    nothing says how much of the baseline was tests, so the whole wall-clock is multiplied and
    every per-file budget falls back. That is sound and completely invisible, which is why it is
    said out loud instead."""
    lines: list[str] = []
    _run(Lab(), tmp_path, self_check=0, progress=lines.append)
    assert _budget_lines(lines) == [
        "budget: the baseline's report did not say how long its tests took, so the whole "
        "baseline wall-clock sets each mutant's time budget rather than the test time alone."
    ]


def test_a_many_file_run_says_it_too(tmp_path: Path) -> None:
    """The same line from `run_paths`. Two entry points, one helper, and this is what stops them
    drifting: a note wired into one of them would leave the other silent about the same fact."""
    lines: list[str] = []
    _run_many(Lab(), tmp_path, self_check=0, progress=lines.append)
    assert len(_budget_lines(lines)) == 1


def test_a_many_file_run_hands_an_explicit_timeout_to_every_mutant(tmp_path: Path) -> None:
    """`run_paths(timeout=...)` has to reach the runner, and it means more than it used to: an
    explicit budget is also what turns the confirmation pass off, so a timeout that went missing
    here would quietly give every mutant a derived budget and a second run the caller never
    asked for."""
    lab = Lab()
    _run_many(lab, tmp_path, self_check=0, timeout=4.0)
    assert lab.timeouts  # the selected runs, one per mutant that ran a chosen set of files
    assert set(lab.timeouts) == {4.0}
