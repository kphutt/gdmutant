"""Coverage analysis, Godot-free (docs/decisions/0017, step 2).

The pure rules in `engine.coverage`, then the loop's marker run driven by a fake marker and a fake
runner. Real Godot runs of the same thing live in `tests/test_selftest_live.py`.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conftest import HELD, hold_files, left_behind

import gdmutant.engine.loop as loop_mod
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.adapters.gdscript.markers import place_markers
from gdmutant.cli import _adapter
from gdmutant.engine.adapter import Adapter
from gdmutant.engine.coverage import (
    SELF_CHECK_SAMPLE,
    CoverageAnalysis,
    Hits,
    HitsUnreadable,
    MarkedCopy,
    _sample_key,
    clean_run_problems,
    lost_hits_problems,
    read_hits,
    self_check_sample,
    uncovered,
)
from gdmutant.engine.loop import (
    BaselineFailed,
    CoverageRunFailed,
    CoverageSelfCheckFailed,
    MutantOutcome,
    MutationRun,
    SourceOutsideProject,
    Verdict,
    _progress_plan,
    _self_check,
    measure,
    run,
    run_paths,
)
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG, TableOperator
from gdmutant.engine.runner import MarkerRunnable, ReportedSuite, SuiteResult, SuiteTimeout
from gdmutant.engine.spans import Span

# --- the pure rules -------------------------------------------------------------------------------


def test_the_option_values_are_off_all_per_file() -> None:
    assert [mode.value for mode in CoverageAnalysis] == ["off", "all", "per-file"]


def test_read_hits_returns_the_recorded_spots(tmp_path: Path) -> None:
    path = tmp_path / "hits.json"
    path.write_text(json.dumps({"hits": [3, 1, 3]}), encoding="utf-8")
    assert read_hits(path).spots == frozenset({1, 3})


def test_read_hits_accepts_an_empty_list_and_leaves_judging_it_to_the_clean_run(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hits.json"
    path.write_text('{"hits": []}', encoding="utf-8")
    assert read_hits(path).spots == frozenset()


def test_a_missing_hits_file_is_unreadable_never_nothing_reached(tmp_path: Path) -> None:
    with pytest.raises(HitsUnreadable, match="wrote no hits file") as caught:
        read_hits(tmp_path / "hits.json")
    assert "--path ." in str(caught.value)  # names the one cause a user can fix by themselves


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[1, 2]",
        '{"spots": [1]}',
        '{"hits": "1"}',
        '{"hits": [1, "2"]}',
        '{"hits": [1.5]}',
        '{"hits": [true]}',
    ],
)
def test_a_malformed_hits_file_is_unreadable(tmp_path: Path, text: str) -> None:
    path = tmp_path / "hits.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(
        HitsUnreadable,
        match=r"hits file at .* (could not be read|is not a list|is not a JSON object)",
    ):
        read_hits(path)


def test_an_unreadable_hits_path_is_unreadable(tmp_path: Path) -> None:
    with pytest.raises(HitsUnreadable, match="could not be read"):
        read_hits(tmp_path)  # a directory: an OSError other than "not found"


_CLEAN = SuiteResult(tests=4, failures=0, errors=0)


def test_a_clean_run_has_no_problems() -> None:
    assert clean_run_problems(_CLEAN, 4, Hits(frozenset({0}))) == []


def test_a_failing_test_in_the_marker_run_is_a_problem() -> None:
    result = SuiteResult(tests=4, failures=1, errors=0, detail="test_x failed")
    (problem,) = clean_run_problems(result, 4, Hits(frozenset({0})))
    assert "not every test passed" in problem
    assert "1 failed, 0 errored" in problem
    assert problem.endswith("\ntest_x failed")


def test_an_erroring_test_in_the_marker_run_is_a_problem() -> None:
    (problem,) = clean_run_problems(SuiteResult(4, 0, 2), 4, Hits(frozenset({0})))
    assert "0 failed, 2 errored" in problem
    assert not problem.endswith("\n")


def _named(*suites: ReportedSuite) -> str:
    """What the problem says after its fixed text when `suites` are what the run reported."""
    (problem,) = clean_run_problems(SuiteResult(4, 1, 0, suites=suites), 4, Hits(frozenset({0})))
    return problem.partition("passed without markers")[2]


def test_a_failing_marker_run_names_each_test_file_that_failed_once() -> None:
    assert (
        _named(
            ReportedSuite("a", 1, file="res://a.gd"),
            ReportedSuite("b", 1, failures=1, file="res://b.gd"),
            ReportedSuite("b.Inner", 1, errors=1, file="res://b.gd"),
            ReportedSuite("c", 1, errors=1, file="res://c.gd"),
        )
        == ". Failed in: res://b.gd, res://c.gd"
    )


def test_a_failing_suite_with_no_file_is_named_by_its_name() -> None:
    assert _named(ReportedSuite("a", 1, failures=1)) == ". Failed in: a"


def test_at_most_ten_failing_test_files_are_named() -> None:
    failing = [ReportedSuite(name, 1, failures=1) for name in "abcdefghijk"]
    ten = ". Failed in: a, b, c, d, e, f, g, h, i, j"
    assert _named(*failing[:10]) == ten
    assert _named(*failing) == f"{ten} and 1 more"


def test_a_failing_marker_run_with_no_failing_suite_reported_names_none() -> None:
    assert _named(ReportedSuite("a", 1, file="res://a.gd")) == ""


def test_the_failing_files_come_before_the_runners_own_detail() -> None:
    result = SuiteResult(4, 1, 0, detail="why", suites=(ReportedSuite("a", 1, failures=1),))
    (problem,) = clean_run_problems(result, 4, Hits(frozenset({0})))
    assert problem.endswith("without markers. Failed in: a\nwhy")


def test_a_script_error_in_the_marker_run_is_a_problem_even_when_every_test_passed() -> None:
    result = SuiteResult(tests=4, failures=0, errors=0, runtime_error="SCRIPT ERROR: boom")
    (problem,) = clean_run_problems(result, 4, Hits(frozenset({0})))
    assert "runtime error" in problem
    assert problem.endswith("\nSCRIPT ERROR: boom")


def test_a_test_count_that_differs_from_the_baseline_is_a_problem() -> None:
    (problem,) = clean_run_problems(SuiteResult(3, 0, 0), 4, Hits(frozenset({0})))
    assert problem == "the marker run ran 3 tests, but the baseline ran 4"


def test_more_tests_than_the_baseline_is_a_problem_too() -> None:
    assert clean_run_problems(SuiteResult(5, 0, 0), 4, Hits(frozenset({0})))


def test_zero_hits_is_a_problem_only_after_a_pass_that_had_some() -> None:
    assert clean_run_problems(_CLEAN, 4, Hits(frozenset())) == []
    assert lost_hits_problems(Hits(frozenset({0}))) == []
    assert lost_hits_problems(Hits(frozenset())) == [
        "no marker recorded a single hit, though the same tests recorded some in the forward "
        "pass, so the recorder did not work in this one"
    ]


def test_unreadable_hits_are_a_problem_with_their_own_message() -> None:
    assert clean_run_problems(_CLEAN, 4, HitsUnreadable("gone")) == ["gone"]


def test_every_problem_is_reported_not_just_the_first() -> None:
    result = SuiteResult(tests=2, failures=1, errors=0, runtime_error="SCRIPT ERROR")
    assert len(clean_run_problems(result, 4, HitsUnreadable("lost"))) == 4


def test_uncovered_is_the_mutants_whose_spot_was_never_hit() -> None:
    assert uncovered([0, 1, None, 1, 2], frozenset({0, 2})) == frozenset({1, 3})


def test_a_mutant_with_no_marker_is_never_uncovered() -> None:
    assert uncovered([None, None], frozenset()) == frozenset()


def _mutant(line: int, replacement: str = "x", path: str = "a.gd") -> Mutant:
    return Mutant(path, Span(line, 1, line, 2), "numeric", "0", replacement)


def test_the_self_check_sample_is_stable_and_capped() -> None:
    candidates = [("a.gd", i, _mutant(i + 1)) for i in range(10)]
    first = self_check_sample(candidates, 3)
    assert len(first) == 3
    assert self_check_sample(list(reversed(candidates)), 3) == first


def test_the_self_check_sample_does_not_depend_on_where_the_project_sits() -> None:
    here = [("a.gd", i, _mutant(i + 1, path="/one/a.gd")) for i in range(10)]
    there = [("a.gd", i, _mutant(i + 1, path="/two/a.gd")) for i in range(10)]
    assert self_check_sample(here, 2) == self_check_sample(there, 2)


def test_the_self_check_sample_is_not_simply_the_first_candidates() -> None:
    # A hash of something constant would keep the given order and pick the first every time.
    candidates = [("a.gd", i, _mutant(i + 1)) for i in range(40)]
    firsts = [self_check_sample(candidates[i : i + 10], 1) for i in range(0, 40, 10)]
    assert any(pick != frozenset({("a.gd", i * 10)}) for i, pick in enumerate(firsts))
    assert len(set(firsts)) == 4


def test_the_self_check_sample_keys_on_path_position_operator_and_replacement() -> None:
    base = _mutant(5)
    variants = [
        ("b.gd", base),
        ("a.gd", Mutant(base.path, Span(5, 3, 5, 4), "numeric", "0", "x")),
        ("a.gd", Mutant(base.path, Span(6, 1, 6, 2), "numeric", "0", "x")),
        ("a.gd", Mutant(base.path, base.span, "comparison", "0", "x")),
        ("a.gd", Mutant(base.path, base.span, "numeric", "0", "y")),
    ]
    keys = {_sample_key("a.gd", base), *(_sample_key(path, m) for path, m in variants)}
    assert len(keys) == 6


def test_the_self_check_takes_everything_when_asked() -> None:
    candidates = [("a.gd", i, _mutant(i + 1)) for i in range(7)]
    assert len(self_check_sample(candidates, None)) == 7


def test_the_self_check_always_takes_one_when_there_is_one() -> None:
    assert len(self_check_sample([("a.gd", 0, _mutant(1))], 0)) == 1
    assert self_check_sample([], 3) == frozenset()


def test_the_default_sample_is_a_few() -> None:
    assert SELF_CHECK_SAMPLE == 3


# --- the loop's marker run, driven by fakes -------------------------------------------------------

_SOURCE = """extends RefCounted


func a(x: int) -> bool:
\treturn x > 1


func b(y: int) -> bool:
\treturn y < 2
"""
# Mutants, in order: line 5 `>`->`>=`, `1`->`2`, `1`->`0`, then the same three shapes on line 9.
_LINE_5 = frozenset({0, 1, 2})
_LINE_9 = frozenset({3, 4, 5})


@dataclass
class Lab:
    """A fake marker and a fake runner in one, so the runner knows where the marker put the hits.

    The marker gives every mutant on a line in `spots` that spot id (lines missing from it get no
    marker, "run everything"). The marker run writes `hits` (or nothing, when it is ``None``) and
    returns `marker_result`. A mutant run kills any mutant that turns ``x > 1`` into ``x >= 1``."""

    spots: dict[int, int] = field(default_factory=lambda: {5: 0, 9: 1})
    hits: list[int] | None = field(default_factory=lambda: [0])
    marker_result: SuiteResult = field(default_factory=lambda: SuiteResult(3, 0, 0))
    kill: str = "x >= 1"
    baseline: SuiteResult = field(default_factory=lambda: SuiteResult(3, 0, 0))
    raise_on_mark: Exception | None = None
    raise_on_markers: Exception | None = None
    marked: list[dict[str, tuple[str, list[Mutant]]]] = field(default_factory=list)
    copies: list[Path] = field(default_factory=list)
    marker_timeouts: list[float | None] = field(default_factory=list)
    runs: list[str] = field(default_factory=list)
    hits_path: Path | None = None
    target: Path | None = None

    def mark(self, copy_dir: str, files: Mapping[str, tuple[str, Sequence[Mutant]]]) -> MarkedCopy:
        if self.raise_on_mark is not None:
            raise self.raise_on_mark
        self.copies.append(Path(copy_dir))
        self.marked.append({k: (s, list(m)) for k, (s, m) in files.items()})
        self.hits_path = Path(copy_dir) / "hits.json"
        # A stale file, which the loop must delete before the run so it can never be read.
        self.hits_path.write_text('{"hits": [0, 1]}', encoding="utf-8")
        placements = {
            rel: tuple(self.spots.get(m.span.line) for m in mutants)
            for rel, (_, mutants) in files.items()
        }
        return MarkedCopy(hits_path=str(self.hits_path), placements=placements)

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.marker_timeouts.append(timeout)
        # The suite must run in the marked copy, never anywhere else.
        assert Path(project_dir) == self.copies[-1], project_dir
        assert self.hits_path is not None
        assert not self.hits_path.exists(), "the stale hits file was not removed"
        if self.raise_on_markers is not None:
            raise self.raise_on_markers
        if self.hits is not None:
            self.hits_path.write_text(json.dumps({"hits": self.hits}), encoding="utf-8")
        return self.marker_result

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        if not self.runs:
            self.runs.append("baseline")
            return self.baseline
        assert self.target is not None
        text = self.target.read_text(encoding="utf-8")
        self.runs.append(text)
        return SuiteResult(3, int(self.kill in text), 0)


def _project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    project.mkdir(parents=True)
    target = project / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    return project, target


def _run(lab: Lab, tmp_path: Path, **kwargs: object) -> MutationRun:
    project, target = _project(tmp_path)
    lab.target = target
    return run(
        str(project),
        str(target),
        _SOURCE,
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        **kwargs,  # type: ignore[arg-type]
    )


def _verdicts(result: MutationRun) -> list[Verdict]:
    return [o.verdict for o in result.outcomes]


def test_a_mutant_no_test_reaches_is_no_coverage_without_a_run(tmp_path: Path) -> None:
    lab = Lab()
    result = _run(lab, tmp_path, self_check=1)
    verdicts = _verdicts(result)
    assert verdicts[:3] == [Verdict.KILLED, Verdict.SURVIVED, Verdict.SURVIVED]
    assert verdicts[3:] == [Verdict.NO_COVERAGE] * 3
    # The baseline, the three reached mutants, and the one self-checked mutant. Nothing else ran.
    assert len(lab.runs) == 5
    assert sum(o.self_checked for o in result.outcomes) == 1
    assert result.coverage_analysis is True
    assert result.no_coverage == 3
    assert result.self_checked == 1


def test_every_reached_mutant_still_runs_the_whole_suite(tmp_path: Path) -> None:
    lab = Lab(hits=[0, 1])
    result = _run(lab, tmp_path)
    assert Verdict.NO_COVERAGE not in _verdicts(result)
    assert len(lab.runs) == 7


def test_a_mutant_with_no_marker_always_runs(tmp_path: Path) -> None:
    lab = Lab(spots={5: 0})  # line 9 cannot take a marker: run everything
    result = _run(lab, tmp_path)
    assert Verdict.NO_COVERAGE not in _verdicts(result)
    assert len(lab.runs) == 7


def test_the_score_does_not_move_when_coverage_analysis_is_on(tmp_path: Path) -> None:
    on = _run(Lab(), tmp_path / "on")
    lab = Lab()
    project, target = _project(tmp_path / "off")
    lab.target = target
    off = run(str(project), str(target), _SOURCE, lab, ADAPTER)
    assert on.mutation_score == off.mutation_score == 1 / 6
    assert off.coverage_analysis is False


def test_the_marker_run_gets_the_baseline_budget_not_a_mutants(tmp_path: Path) -> None:
    lab = Lab()
    _run(lab, tmp_path, timeout=42.0)
    assert lab.marker_timeouts == [None]  # the runner's own budget, as the baseline had


def test_the_copy_is_marked_by_project_relative_path_and_the_project_is_untouched(
    tmp_path: Path,
) -> None:
    lab = Lab()
    project, _ = _project(tmp_path / "x")
    (project / ".git").mkdir()
    (project / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    (project / "keep.txt").write_text("k", encoding="utf-8")
    lab.target = project / "t.gd"
    run(
        str(project),
        str(project / "t.gd"),
        _SOURCE,
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.ALL,
        marker=lab,
    )
    (marked,) = lab.marked
    assert list(marked) == ["t.gd"]
    assert marked["t.gd"][0] == _SOURCE
    assert len(marked["t.gd"][1]) == 6
    (copy,) = lab.copies
    assert not copy.exists()  # the throwaway copy is gone
    assert (project / "t.gd").read_text(encoding="utf-8") == _SOURCE
    assert not (project / "hits.json").exists()


def test_the_copy_leaves_git_behind(tmp_path: Path) -> None:
    seen: dict[str, bool] = {}

    @dataclass
    class Peek(Lab):
        def mark(self, copy_dir: str, files):  # type: ignore[no-untyped-def]
            seen["git"] = (Path(copy_dir) / ".git").exists()
            seen["keep"] = (Path(copy_dir) / "keep.txt").exists()
            return super().mark(copy_dir, files)

    lab = Peek()
    project, target = _project(tmp_path)
    (project / ".git").mkdir()
    (project / "keep.txt").write_text("k", encoding="utf-8")
    lab.target = target
    run(str(project), str(target), _SOURCE, lab, ADAPTER, coverage=CoverageAnalysis.ALL, marker=lab)
    assert seen == {"git": False, "keep": True}


def _fails(lab: Lab, tmp_path: Path, match: str) -> str:
    with pytest.raises(CoverageRunFailed, match=match) as caught:
        _run(lab, tmp_path)
    message = str(caught.value)
    assert message.rstrip().endswith("(--coverage-analysis off) to run without it.")
    # Stopped before any mutant ran: only the baseline did.
    assert lab.runs == ["baseline"]
    return message


def test_a_missing_hits_file_stops_the_run(tmp_path: Path) -> None:
    _fails(Lab(hits=None), tmp_path, "wrote no hits file")


def test_zero_hits_does_not_excuse_another_broken_rule(tmp_path: Path) -> None:
    lab = Lab(hits=[], marker_result=SuiteResult(2, 0, 0))
    _fails(lab, tmp_path, "ran 2 tests, but the baseline ran 3")


def test_a_script_error_in_the_marker_run_stops_the_run(tmp_path: Path) -> None:
    result = SuiteResult(3, 0, 0, runtime_error="SCRIPT ERROR: Invalid call")
    message = _fails(Lab(marker_result=result), tmp_path, "runtime error")
    assert "SCRIPT ERROR: Invalid call" in message


@pytest.mark.parametrize("hits", [[0], []])
@pytest.mark.parametrize(
    ("suites", "where"),
    [
        ((ReportedSuite("a", 2, 1, file="a.gd"), ReportedSuite("b", 1)), "in a.gd"),
        ((), "in files the runner did not name"),
    ],
)
def test_a_failing_test_in_the_one_marker_run_sends_every_mutant_to_the_whole_suite(
    tmp_path: Path, hits: list[int], suites: tuple[ReportedSuite, ...], where: str
) -> None:
    """``all`` runs no chosen files, so it goes on whether or not the runner names the file."""
    lab = Lab(hits=hits, marker_result=SuiteResult(3, 1, 0, suites=suites))
    lines: list[str] = []
    result = _run(lab, tmp_path, progress=lines.append)
    assert Verdict.NO_COVERAGE not in _verdicts(result)
    assert len(lab.runs) == 7  # the baseline and all six mutants
    (said,) = [line for line in lines if "tests that pass without markers failed" in line]
    assert said == (
        f"coverage: tests that pass without markers failed in the marker run, {where}. A failing "
        "test may stop before code it reaches, so gdmutant cannot tell which code no test "
        "reaches. Every mutant runs the whole suite, and none is reported as no coverage."
    )
    assert not any("sit where no test reaches" in line for line in lines)


def test_a_failing_test_does_not_excuse_another_broken_rule(tmp_path: Path) -> None:
    for number, lab in enumerate(
        (
            Lab(hits=None, marker_result=SuiteResult(3, 1, 0)),
            Lab(marker_result=SuiteResult(3, 1, 0, runtime_error="SCRIPT ERROR: x")),
            Lab(marker_result=SuiteResult(2, 1, 0)),
        )
    ):
        message = _fails(lab, tmp_path / str(number), "not every test passed")
        assert message.count("\n  - ") == 2


def test_a_test_count_mismatch_stops_the_run(tmp_path: Path) -> None:
    _fails(Lab(marker_result=SuiteResult(2, 0, 0)), tmp_path, "ran 2 tests, but the baseline ran 3")


def test_every_failed_rule_is_listed(tmp_path: Path) -> None:
    message = _fails(Lab(hits=None, marker_result=SuiteResult(2, 0, 0)), tmp_path, "was not clean")
    assert message.count("\n  - ") == 2


def test_a_marker_run_that_raises_stops_the_run(tmp_path: Path) -> None:
    _fails(Lab(raise_on_markers=RuntimeError("Godot crashed")), tmp_path, "Godot crashed")


def test_a_marker_run_that_hangs_stops_the_run(tmp_path: Path) -> None:
    # The message names the limit that was hit, and both ways to raise it, so a reader who has
    # never opened the docs knows what to do. The marker run uses the runner's own timeout, the one
    # `--timeout` sets, so the advice is true.
    message = _fails(
        Lab(raise_on_markers=SuiteTimeout("exceeded 9s", 9.0)), tmp_path, "ran past its 9s"
    )
    assert message == (
        "the coverage marker run ran past its 9s time limit. Raise --timeout (or the timeout "
        "key in .gdmutant.toml), which also sets the limit for every mutant, or turn coverage "
        "analysis off (--coverage-analysis off) to run without it."
    )


def test_a_copy_that_cannot_be_marked_stops_the_run(tmp_path: Path) -> None:
    lab = Lab(raise_on_mark=RuntimeError("name taken"))
    _fails(lab, tmp_path, "could not prepare the marked copy for coverage analysis: name taken")


def test_a_coverage_failure_is_a_baseline_failure_so_every_caller_stops_on_it() -> None:
    assert issubclass(CoverageRunFailed, BaselineFailed)
    assert issubclass(CoverageSelfCheckFailed, CoverageRunFailed)


@dataclass
class PlainRunner:
    """A runner with no marker run at all."""

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        return SuiteResult(3, 0, 0)


def test_a_runner_that_cannot_run_markers_is_refused(tmp_path: Path) -> None:
    project, target = _project(tmp_path)
    assert not isinstance(PlainRunner(), MarkerRunnable)
    with pytest.raises(CoverageRunFailed, match="this run has one"):
        run(
            str(project),
            str(target),
            _SOURCE,
            PlainRunner(),
            ADAPTER,
            coverage=CoverageAnalysis.ALL,
            marker=Lab(),
        )


def test_no_marker_is_refused(tmp_path: Path) -> None:
    lab = Lab()
    project, target = _project(tmp_path)
    with pytest.raises(CoverageRunFailed, match="this run has one"):
        run(str(project), str(target), _SOURCE, lab, ADAPTER, coverage=CoverageAnalysis.ALL)


def test_neither_is_refused_by_name(tmp_path: Path) -> None:
    project, target = _project(tmp_path)
    with pytest.raises(CoverageRunFailed, match="this run has neither"):
        run(
            str(project),
            str(target),
            _SOURCE,
            PlainRunner(),
            ADAPTER,
            coverage=CoverageAnalysis.ALL,
        )


def test_per_file_is_refused_not_downgraded(tmp_path: Path) -> None:
    """A runner that cannot run a named list of test files is refused, never quietly downgraded.

    A silent fallback to whole-suite runs would report the same verdicts in the same time as
    before and say nothing at all, which is the one outcome nobody could tell from selection
    working."""
    lab = Lab()
    project, target = _project(tmp_path)
    with pytest.raises(CoverageRunFailed, match="needs a runner that can run a named list"):
        run(
            str(project),
            str(target),
            _SOURCE,
            lab,
            ADAPTER,
            coverage=CoverageAnalysis.PER_FILE,
            marker=lab,
        )
    assert lab.marked == []


def test_off_never_marks_anything(tmp_path: Path) -> None:
    lab = Lab()
    project, target = _project(tmp_path)
    lab.target = target
    result = run(
        str(project), str(target), _SOURCE, lab, ADAPTER, coverage=CoverageAnalysis.OFF, marker=lab
    )
    assert lab.marked == []
    assert result.coverage_analysis is False


def test_a_source_outside_the_project_is_refused_in_coverage_words(tmp_path: Path) -> None:
    lab = Lab()
    project, _ = _project(tmp_path)
    outside = tmp_path / "elsewhere.gd"
    outside.write_text(_SOURCE, encoding="utf-8")
    lab.target = outside
    with pytest.raises(SourceOutsideProject) as caught:
        run(
            str(project),
            str(outside),
            _SOURCE,
            lab,
            ADAPTER,
            coverage=CoverageAnalysis.ALL,
            marker=lab,
        )
    message = str(caught.value)
    assert "coverage analysis cannot mark it in a copy of the project" in message
    assert message.endswith("or turn coverage analysis off (--coverage-analysis off).")


def test_the_self_check_catches_a_map_that_hides_a_killable_mutant(tmp_path: Path) -> None:
    # The broken map: the spot on line 5 really is reached, and one of its mutants is killed, but
    # the marker run says nothing reached it. Checking every no-coverage mutant must catch that.
    lab = Lab(hits=[1])
    with pytest.raises(CoverageSelfCheckFailed) as caught:
        _run(lab, tmp_path, self_check=None)
    message = str(caught.value)
    assert "t.gd:5:11 (comparison: > -> >=)" in message
    assert "gave 'killed'" in message


def test_a_no_coverage_self_check_failure_says_why_the_run_failed(tmp_path: Path) -> None:
    @dataclass
    class BrokenLab(Lab):
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            if self.runs:
                raise RuntimeError("Godot refused to load t.gd")
            return super().run(project_dir, timeout)

    with pytest.raises(CoverageSelfCheckFailed) as caught:
        _run(BrokenLab(), tmp_path, self_check=None)
    assert str(caught.value).endswith(
        "to run without it.\nThe whole-suite run failed with:\nGodot refused to load t.gd"
    )


def test_a_marker_copy_that_cannot_be_deleted_costs_a_warning_not_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    @dataclass
    class HeldLab(Lab):
        def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            (Path(project_dir) / HELD).write_text("open", encoding="utf-8")
            return super().run_markers(project_dir, timeout)

    hold_files(monkeypatch)
    result = _run(HeldLab(), tmp_path, self_check=1)
    monkeypatch.undo()
    (folder,) = left_behind(capsys.readouterr().err)
    shutil.rmtree(folder)
    assert folder.name.startswith("gdmutant-markers-")
    assert Verdict.NO_COVERAGE in _verdicts(result)


def test_the_self_check_counts_what_it_compared(tmp_path: Path) -> None:
    result = _run(Lab(), tmp_path, self_check=None)
    assert result.self_checked == 3
    assert all(o.self_checked for o in result.outcomes[3:])


def test_the_self_check_is_off_when_nothing_is_uncovered(tmp_path: Path) -> None:
    result = _run(Lab(hits=[0, 1]), tmp_path)
    assert result.self_checked == 0
    assert result.coverage_analysis is True


def test_the_parallel_path_decides_exactly_as_the_serial_one(tmp_path: Path) -> None:
    serial = _run(Lab(), tmp_path / "s", self_check=1)

    @dataclass
    class Anywhere(Lab):
        """Kills by content wherever the worker's copy is, since --jobs mutates a copy."""

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            if not self.runs:
                self.runs.append("baseline")
                return self.baseline
            text = (Path(project_dir) / "t.gd").read_text(encoding="utf-8")
            self.runs.append(text)
            return SuiteResult(3, int(self.kill in text), 0)

    lab = Anywhere()
    parallel = _run(lab, tmp_path / "p", self_check=1, jobs=2)
    assert _verdicts(parallel) == _verdicts(serial)
    assert [o.self_checked for o in parallel.outcomes] == [o.self_checked for o in serial.outcomes]
    assert len(lab.runs) == 5


def test_an_uncovered_mutant_that_does_not_parse_stays_invalid(tmp_path: Path) -> None:
    # Validity comes first, so coverage analysis never moves a mutant out of `invalid`.
    @dataclass
    class Invalid:
        generate_mutants = staticmethod(ADAPTER.generate_mutants)

        @staticmethod
        def apply_mutant(mutant: Mutant, source: str) -> tuple[str, bool]:
            mutated, _ = ADAPTER.apply_mutant(mutant, source)
            return mutated, mutant.span.line != 9

    lab = Lab()
    project, target = _project(tmp_path)
    lab.target = target
    result = run(
        str(project),
        str(target),
        _SOURCE,
        lab,
        Invalid(),  # type: ignore[arg-type]
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        jobs=1,
    )
    assert _verdicts(result)[3:] == [Verdict.INVALID] * 3
    assert result.self_checked == 0


def test_the_parallel_path_keeps_an_uncovered_invalid_mutant_invalid(tmp_path: Path) -> None:
    @dataclass
    class Invalid:
        generate_mutants = staticmethod(ADAPTER.generate_mutants)
        # The real pair, not a no-op: this test drives the parallel path, which isolates every
        # worker copy it makes, so a fake that could not be isolated would be testing a shape the
        # engine never runs.
        isolate_copy = staticmethod(ADAPTER.isolate_copy)
        release_copy = staticmethod(ADAPTER.release_copy)

        @staticmethod
        def apply_mutant(mutant: Mutant, source: str) -> tuple[str, bool]:
            mutated, _ = ADAPTER.apply_mutant(mutant, source)
            return mutated, mutant.replacement != "3"

    lab = Lab()
    project, target = _project(tmp_path)
    lab.target = target
    result = run(
        str(project),
        str(target),
        _SOURCE,
        lab,
        Invalid(),  # type: ignore[arg-type]
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        jobs=2,
        self_check=1,
    )
    verdicts = _verdicts(result)
    assert verdicts[4] is Verdict.INVALID
    assert verdicts.count(Verdict.NO_COVERAGE) == 2


def test_run_paths_marks_every_file_in_one_marker_run(tmp_path: Path) -> None:
    lab = Lab(spots={5: 0, 9: 1})
    project, first = _project(tmp_path)
    second = project / "sub" / "u.gd"
    second.parent.mkdir()
    second.write_text(_SOURCE, encoding="utf-8")
    lab.target = first  # every mutant run reads the first file, so the second's all survive
    runs = run_paths(
        str(project),
        {str(first): _SOURCE, str(second): _SOURCE},
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        self_check=None,
    )
    (marked,) = lab.marked
    assert sorted(marked) == ["sub/u.gd", "t.gd"] or sorted(marked) == [
        str(Path("sub/u.gd")),
        "t.gd",
    ]
    assert lab.marker_timeouts and len(lab.marker_timeouts) == 1
    for file_run in runs.values():
        assert _verdicts(file_run)[3:] == [Verdict.NO_COVERAGE] * 3
        assert file_run.coverage_analysis is True
    assert sum(r.self_checked for r in runs.values()) == 6


def test_run_paths_with_coverage_off_is_unchanged(tmp_path: Path) -> None:
    lab = Lab()
    project, target = _project(tmp_path)
    lab.target = target
    runs = run_paths(str(project), {str(target): _SOURCE}, lab, ADAPTER, marker=lab)
    assert lab.marked == []
    assert Verdict.NO_COVERAGE not in _verdicts(runs[str(target)])


def test_the_marker_run_announces_itself_and_its_result(tmp_path: Path) -> None:
    lines: list[str] = []
    _run(Lab(), tmp_path, progress=lines.append, self_check=1)
    assert "running the suite once with coverage markers ..." in lines
    assert (
        "coverage: 3 of 6 mutants sit where no test reaches, so they need no run. The self-check "
        "runs 1 of them against the whole suite anyway."
    ) in lines
    assert "4 mutants to run (2 with no coverage)." in lines


def test_the_plan_line_counts_only_what_will_run() -> None:
    assert (
        _progress_plan(10, 12, 1, uncovered=3)
        == "7 mutants to run (2 ignored, 3 with no coverage)."
    )
    assert _progress_plan(4, 4, 1, uncovered=3) == "1 mutant to run (3 with no coverage)."
    assert _progress_plan(10, 10, 8, uncovered=7) == "3 mutants to run (7 with no coverage). " + (
        "Running up to 3 at a time."
    )


def _outcome(verdict: Verdict, line: int = 1) -> MutantOutcome:
    return MutantOutcome(_mutant(line), verdict)


def test_self_check_turns_a_survivor_into_confirmed_no_coverage() -> None:
    (checked,) = _self_check([_outcome(Verdict.SURVIVED)], frozenset({0}))
    assert checked.verdict is Verdict.NO_COVERAGE
    assert checked.self_checked is True


@pytest.mark.parametrize("verdict", [Verdict.INVALID, Verdict.IGNORED])
def test_self_check_leaves_a_mutant_that_never_ran_alone(verdict: Verdict) -> None:
    (checked,) = _self_check([_outcome(verdict)], frozenset({0}))
    assert checked == _outcome(verdict)


@pytest.mark.parametrize("verdict", [Verdict.KILLED, Verdict.TIMEOUT, Verdict.ERROR])
def test_self_check_fails_on_any_other_verdict(verdict: Verdict) -> None:
    with pytest.raises(CoverageSelfCheckFailed, match=f"gave '{verdict.value}'"):
        _self_check([_outcome(verdict)], frozenset({0}))


def test_self_check_touches_only_the_sample() -> None:
    outcomes = [_outcome(Verdict.KILLED, 1), _outcome(Verdict.SURVIVED, 2)]
    checked = _self_check(outcomes, frozenset({1}))
    assert checked[0] == outcomes[0]
    assert checked[1].verdict is Verdict.NO_COVERAGE


def test_the_score_counts_no_coverage_as_undetected() -> None:
    outcomes = (
        _outcome(Verdict.KILLED),
        _outcome(Verdict.SURVIVED),
        _outcome(Verdict.NO_COVERAGE),
        _outcome(Verdict.NO_COVERAGE),
    )
    result = MutationRun(outcomes)
    assert result.mutation_score == 0.25
    assert result.no_coverage == 2
    assert len(result.uncovered) == 2
    assert result.survivors == (outcomes[1].mutant,)


def test_a_run_of_only_no_coverage_scores_zero_not_none() -> None:
    assert MutationRun((_outcome(Verdict.NO_COVERAGE),)).mutation_score == 0.0


def test_the_heartbeat_counts_only_the_mutants_that_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On a slow machine a timed progress line would come before the one at the end of the file.
    monkeypatch.setattr("gdmutant.engine.loop._HEARTBEAT_SECS", float("inf"))
    lab = Lab()
    project, first = _project(tmp_path)
    second = project / "u.gd"
    second.write_text(_SOURCE, encoding="utf-8")
    lab.target = first
    lines: list[str] = []
    run_paths(
        str(project),
        {str(first): _SOURCE, str(second): _SOURCE},
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        self_check=1,
        progress=lines.append,
    )
    # The many-file run announces the marker run exactly as the one-file run does.
    assert "running the suite once with coverage markers ..." in lines
    assert any(line.startswith("coverage: 6 of 12 mutants") for line in lines)
    # The first file ends on a forced heartbeat, whose count must reach its own total.
    beat = next(line for line in lines if " done in " in line)
    done, total = beat.split(" ")[1].split("/")
    assert done == total


# The exact words, since a user reads them to decide what to fix.


def test_the_missing_hits_message_in_full(tmp_path: Path) -> None:
    path = tmp_path / "hits.json"
    with pytest.raises(HitsUnreadable) as caught:
        read_hits(path)
    assert str(caught.value) == (
        f"the recorder wrote no hits file at {path}. It writes one when the suite's Godot process "
        "exits normally, so the run crashed, was killed, or ran a different project directory "
        "than the marked copy it was started in (a --command that names the project by an "
        "absolute path instead of --path . does that)"
    )


def test_the_unreadable_hits_message_in_full(tmp_path: Path) -> None:
    with pytest.raises(HitsUnreadable) as caught:
        read_hits(tmp_path)
    assert str(caught.value).startswith(f"the hits file at {tmp_path} could not be read: ")


def test_the_malformed_hits_message_quotes_at_most_200_characters(tmp_path: Path) -> None:
    path = tmp_path / "hits.json"
    path.write_text(json.dumps({"spots": "x" * 400}), encoding="utf-8")
    with pytest.raises(HitsUnreadable) as caught:
        read_hits(path)
    quoted = str({"spots": "x" * 400})[:200]
    assert str(caught.value) == (f"the hits file at {path} is not a list of spot numbers: {quoted}")


def test_the_clean_run_messages_in_full() -> None:
    result = SuiteResult(tests=2, failures=1, errors=0, runtime_error="SCRIPT ERROR: x")
    assert clean_run_problems(result, 4, Hits(frozenset())) == [
        "not every test passed in the marker run (1 failed, 0 errored), though the same suite "
        "passed without markers",
        "the marker run's output holds a runtime error, which aborts the function it happens in "
        "and can make code a test reaches look unreached:\nSCRIPT ERROR: x",
        "the marker run ran 2 tests, but the baseline ran 4",
    ]


def test_the_self_check_key_is_path_line_column_operator_replacement() -> None:
    import hashlib

    mutant = _mutant(7)
    expected = hashlib.sha256(b"a.gd:7:1:numeric:x").hexdigest()
    assert _sample_key("a.gd", mutant) == expected


# Exact words and exact wiring for the coverage decisions, pinned after a mutation run showed the
# looser assertions above let a reworded or rewired message through.

_TURN_OFF = "Turn coverage analysis off (--coverage-analysis off) to run without it."


def test_the_copy_is_a_project_directory_in_a_named_temporary_directory(tmp_path: Path) -> None:
    lab = Lab()
    _run(lab, tmp_path)
    (copy,) = lab.copies
    assert copy.name == "project"
    assert copy.parent.name.startswith("gdmutant-markers-")


def test_the_refusals_before_marking_say_exactly_what_is_missing(tmp_path: Path) -> None:
    project, target = _project(tmp_path)
    with pytest.raises(CoverageRunFailed) as per_file:
        run(
            str(project),
            str(target),
            _SOURCE,
            Lab(),
            ADAPTER,
            coverage=CoverageAnalysis.PER_FILE,
            marker=Lab(),
        )
    assert str(per_file.value) == (
        "--coverage-analysis per-file needs a runner that can run a named list of test files, "
        "and this one cannot. Use --coverage-analysis all for the no coverage verdict, or off."
    )
    with pytest.raises(CoverageRunFailed) as neither:
        run(
            str(project),
            str(target),
            _SOURCE,
            PlainRunner(),
            ADAPTER,
            coverage=CoverageAnalysis.ALL,
        )
    assert str(neither.value) == (
        "coverage analysis needs a language adapter that can place markers and a runner that "
        "can run them, and this run has neither. Turn coverage analysis off "
        "(--coverage-analysis off)."
    )


def test_the_marker_run_gets_the_same_catalog_as_the_mutant_run(tmp_path: Path) -> None:
    from gdmutant.engine.operators import CATALOG

    lab = Lab()
    project, target = _project(tmp_path)
    lab.target = target
    only_comparison = tuple(op for op in CATALOG if op.id == "comparison")
    result = run(
        str(project),
        str(target),
        _SOURCE,
        lab,
        ADAPTER,
        only_comparison,
        coverage=CoverageAnalysis.ALL,
        marker=lab,
    )
    (marked,) = lab.marked
    assert [m.operator_id for m in marked["t.gd"][1]] == ["comparison", "comparison"]
    assert len(result.outcomes) == 2


def test_the_not_clean_message_in_full(tmp_path: Path) -> None:
    with pytest.raises(CoverageRunFailed) as caught:
        _run(Lab(marker_result=SuiteResult(2, 0, 0)), tmp_path)
    assert str(caught.value) == (
        "the coverage marker run was not clean, so gdmutant cannot tell which code no test "
        f"reaches:\n  - the marker run ran 2 tests, but the baseline ran 3\n{_TURN_OFF}"
    )


def test_the_could_not_run_and_could_not_mark_messages_in_full(tmp_path: Path) -> None:
    with pytest.raises(CoverageRunFailed) as ran:
        _run(Lab(raise_on_markers=RuntimeError("boom")), tmp_path / "a")
    assert str(ran.value) == f"the coverage marker run could not run the suite: boom\n{_TURN_OFF}"
    with pytest.raises(CoverageRunFailed) as marked:
        _run(Lab(raise_on_mark=RuntimeError("taken")), tmp_path / "b")
    assert str(marked.value) == (
        f"could not prepare the marked copy for coverage analysis: taken\n{_TURN_OFF}"
    )


def test_the_outside_project_message_in_full(tmp_path: Path) -> None:
    lab = Lab()
    project, _ = _project(tmp_path)
    outside = tmp_path / "elsewhere.gd"
    outside.write_text(_SOURCE, encoding="utf-8")
    lab.target = outside
    with pytest.raises(SourceOutsideProject) as caught:
        run(
            str(project),
            str(outside),
            _SOURCE,
            lab,
            ADAPTER,
            coverage=CoverageAnalysis.ALL,
            marker=lab,
        )
    assert str(caught.value) == (
        f"{outside.as_posix()} is not inside the project directory {project}, so coverage "
        "analysis cannot mark it in a copy of the project. Point --project at a directory "
        "containing it, or turn coverage analysis off (--coverage-analysis off)."
    )


def test_the_self_check_message_in_full() -> None:
    with pytest.raises(CoverageSelfCheckFailed) as caught:
        _self_check([_outcome(Verdict.KILLED, 7)], frozenset({0}))
    assert str(caught.value) == (
        "the coverage self-check failed: the marker run found no test reaching a.gd:7:1 "
        "(numeric: 0 -> x), so its verdict should be 'no coverage', but running it against the "
        "whole suite gave 'killed'. The coverage map is wrong, so no 'no coverage' verdict in "
        f"this run can be trusted. {_TURN_OFF}"
    )


@dataclass
class CopyLab(Lab):
    """A `Lab` whose mutant runs read the target inside the `project_dir` they are handed, so it
    sees what a `--jobs` worker wrote to its own copy."""

    rel: str = "t.gd"

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        if not self.runs:
            self.runs.append("baseline")
            return self.baseline
        text = (Path(project_dir) / self.rel).read_text(encoding="utf-8")
        self.runs.append(text)
        return SuiteResult(3, int(self.kill in text), 0)


def _two_file_coverage_run(
    root: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> tuple[dict[str, MutationRun], list[str]]:
    monkeypatch.setattr(loop_mod, "_HEARTBEAT_SECS", float("inf"))  # a heartbeat after every mutant
    project, first = _project(root)
    second = project / "u.gd"
    second.write_text(_SOURCE, encoding="utf-8")
    lab = CopyLab()
    lines: list[str] = []
    runs = run_paths(
        str(project),
        {str(first): _SOURCE, str(second): _SOURCE},
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        self_check=1,  # most uncovered mutants never run, so the plan lines must say so
        jobs=jobs,
        progress=lines.append,
    )
    return runs, [
        line.replace(str(project), "<p>").replace(project.as_posix(), "<p>") for line in lines
    ]


@pytest.mark.parametrize("jobs", [1, 4])
def test_an_invalid_mutant_no_test_reaches_leaves_the_heartbeat_total_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    # Line 5 is uncovered and decided first, so a wrong total shows in line 9's heartbeats.
    monkeypatch.setattr(loop_mod, "_HEARTBEAT_SECS", float("inf"))  # a heartbeat after every mutant
    project, first = _project(tmp_path)
    second = project / "u.gd"
    second.write_text(_SOURCE, encoding="utf-8")
    lab = CopyLab(hits=[1])
    lines: list[str] = []
    run_paths(
        str(project),
        {str(first): _SOURCE, str(second): _SOURCE},
        lab,
        ADAPTER,
        catalog=(TableOperator("cmp", {">": (">=", "))", "(("), "<": ("<=", "))", "((")}),),
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        self_check=0,
        jobs=jobs,
        progress=lines.append,
    )
    beats = [line.split()[1].rstrip(":").split("/") for line in lines if line.startswith("… ")]
    assert beats
    assert all(int(done) <= int(total) for done, total in beats), beats


@pytest.mark.parametrize("jobs", [1, 4])
def test_an_invalid_mutant_a_test_reaches_still_leaves_the_heartbeat_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    # Coverage on, and every file keeps a skipped mutant: line 5 is uncovered and has two, and the
    # self-check takes only one of the run's four. Line 9 is covered, and its unparseable mutant
    # comes first, so the valid one after it is what reaches the final count.
    monkeypatch.setattr(loop_mod, "_HEARTBEAT_SECS", float("inf"))  # a heartbeat after every mutant
    project, first = _project(tmp_path)
    second = project / "u.gd"
    second.write_text(_SOURCE, encoding="utf-8")
    lab = CopyLab(hits=[1], kill="no mutant has this")
    lines: list[str] = []
    runs = run_paths(
        str(project),
        {str(first): _SOURCE, str(second): _SOURCE},
        lab,
        ADAPTER,
        catalog=(TableOperator("cmp", {">": (">=", "<"), "<": ("))", "<=")}),),
        coverage=CoverageAnalysis.ALL,
        marker=lab,
        self_check=0,
        jobs=jobs,
        progress=lines.append,
    )
    for result in runs.values():
        assert [o.verdict for o in result.outcomes] == [
            Verdict.NO_COVERAGE,
            Verdict.NO_COVERAGE,
            Verdict.INVALID,
            Verdict.SURVIVED,
        ]
    beats = [line.split()[1].rstrip(":").split("/") for line in lines if line.startswith("… ")]
    assert beats
    done, total = beats[-1]
    assert done == total, beats


def test_the_shared_jobs_pool_keeps_coverage_analysis_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serial, serial_lines = _two_file_coverage_run(tmp_path / "s", monkeypatch, jobs=1)
    pooled, pooled_lines = _two_file_coverage_run(tmp_path / "p", monkeypatch, jobs=4)
    for one, other in zip(serial.values(), pooled.values(), strict=True):
        assert _verdicts(other) == _verdicts(one)
        assert (other.coverage_analysis, other.test_files, other.order_dependent) == (
            one.coverage_analysis,
            one.test_files,
            one.order_dependent,
        )
    assert Verdict.NO_COVERAGE in _verdicts(next(iter(pooled.values())))

    def plan(lines: list[str]) -> list[str]:
        return [line for line in lines if line.startswith("mutating ") or " to run" in line]

    assert plan(pooled_lines) == plan(serial_lines)  # each file's own lines, as a serial run gives
    planned = sum(int(line.split()[0]) for line in plan(serial_lines) if " to run" in line)
    beats = [line for line in pooled_lines if line.startswith("… ")]
    assert beats[-1].startswith(f"… {planned}/{planned} done")  # one count across the pool


# --- a run with nothing to mutate (GM-151) --------------------------------------------------------


@dataclass
class SelectingLab(Lab):
    """A `Lab` that can also run a named list of test files, so ``per-file`` is not refused."""

    def install_windows(self, project_dir: str, recorder_dir: str) -> None:
        pass

    def run_markers_files(  # pragma: no cover - only the reverse pass calls it
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        return self.marker_result

    def run_selected(  # pragma: no cover - only a selected mutant calls it
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        return self.run(project_dir, timeout)


_NOTHING_TO_MUTATE = "extends RefCounted\n"


def _empty_lab(coverage: CoverageAnalysis) -> Lab:
    # No hit at all, as a run with no mutant would record.
    return SelectingLab(hits=[]) if coverage is CoverageAnalysis.PER_FILE else Lab(hits=[])


def _changed_line_1(target: Path) -> Adapter:
    """The adapter a ``--since`` run builds when only line 1, which holds no mutant, changed."""
    return _adapter({str(target.resolve()): {1}}, godot_file_logging=False)


@pytest.mark.parametrize("coverage", [CoverageAnalysis.ALL, CoverageAnalysis.PER_FILE])
def test_a_source_with_no_mutants_skips_the_marker_run(
    tmp_path: Path, coverage: CoverageAnalysis
) -> None:
    lab = _empty_lab(coverage)
    project, target = _project(tmp_path / "on")
    target.write_text(_NOTHING_TO_MUTATE, encoding="utf-8")
    lab.target = target
    lines: list[str] = []
    result = run(
        str(project),
        str(target),
        _NOTHING_TO_MUTATE,
        lab,
        ADAPTER,
        coverage=coverage,
        marker=lab,
        progress=lines.append,
    )
    off_lab = Lab()
    project, target = _project(tmp_path / "off")
    target.write_text(_NOTHING_TO_MUTATE, encoding="utf-8")
    off_lab.target = target
    off = run(str(project), str(target), _NOTHING_TO_MUTATE, off_lab, ADAPTER)
    assert lab.marked == []
    assert list(result.outcomes) == list(off.outcomes) == []
    assert lab.runs == off_lab.runs == ["baseline"]
    assert "coverage: there are no mutants, so the marker run does not run ..." in lines
    assert "running the suite once with coverage markers ..." not in lines
    assert result.coverage_unknown == ""


@pytest.mark.parametrize("coverage", [CoverageAnalysis.ALL, CoverageAnalysis.PER_FILE])
def test_a_since_run_whose_changed_lines_hold_no_mutant_skips_the_marker_run(
    tmp_path: Path, coverage: CoverageAnalysis
) -> None:
    def since_run(root: Path, lab: Lab, coverage: CoverageAnalysis) -> dict[str, MutationRun]:
        project, target = _project(root)
        lab.target = target
        return run_paths(
            str(project),
            {str(target): _SOURCE},
            lab,
            _changed_line_1(target),
            coverage=coverage,
            marker=lab,
        )

    lab = _empty_lab(coverage)
    runs = since_run(tmp_path / "on", lab, coverage)
    off = since_run(tmp_path / "off", Lab(), CoverageAnalysis.OFF)
    assert lab.marked == []
    assert [list(r.outcomes) for r in runs.values()] == [list(r.outcomes) for r in off.values()]
    assert [len(r.outcomes) for r in runs.values()] == [0]


@pytest.mark.parametrize("coverage", [CoverageAnalysis.ALL, CoverageAnalysis.PER_FILE])
def test_saving_a_baseline_with_no_mutants_skips_the_marker_run(
    tmp_path: Path, coverage: CoverageAnalysis
) -> None:
    lab = _empty_lab(coverage)
    project, target = _project(tmp_path)
    lab.target = target
    saved = measure(
        str(project),
        {str(target): _SOURCE},
        lab,
        _changed_line_1(target),
        coverage=coverage,
        marker=lab,
    )
    assert lab.marked == []
    assert saved.coverage is not None
    assert saved.coverage.mode == coverage.value
    assert saved.coverage.mutants == {}
    assert (saved.coverage.selecting, saved.coverage.test_files) == (False, 0)
    assert saved.coverage.order_dependent == frozenset()


@dataclass
class PlacingLab(SelectingLab):
    """A `SelectingLab` whose placements come from the real `place_markers`, as the GDScript marker
    computes them, so a mutant no marker can cover gets ``None``."""

    def mark(self, copy_dir: str, files: Mapping[str, tuple[str, Sequence[Mutant]]]) -> MarkedCopy:
        copy = super().mark(copy_dir, files)
        placements: dict[str, tuple[int | None, ...]] = {}
        next_spot = 0
        for rel, (source, mutants) in files.items():
            marked = place_markers(source, mutants, first_spot=next_spot)
            next_spot += len(marked.spots)
            placements[rel] = tuple(p if isinstance(p, int) else None for p in marked.placements)
        return MarkedCopy(hits_path=copy.hits_path, placements=placements)


_CONST_ONLY = "extends RefCounted\n\nconst LIMIT = 5\n"


def test_a_const_has_mutants_but_takes_no_marker() -> None:
    mutants = ADAPTER.generate_mutants("t.gd", _CONST_ONLY, CATALOG)
    assert mutants
    assert place_markers(_CONST_ONLY, mutants).spots == ()


@pytest.mark.parametrize("coverage", [CoverageAnalysis.ALL, CoverageAnalysis.PER_FILE])
def test_a_since_run_whose_mutants_take_no_marker_runs_each_against_the_whole_suite(
    tmp_path: Path, coverage: CoverageAnalysis
) -> None:
    def since_run(
        root: Path, lab: Lab, coverage: CoverageAnalysis, lines: list[str]
    ) -> dict[str, MutationRun]:
        project, target = _project(root)
        target.write_text(_CONST_ONLY, encoding="utf-8")
        lab.target = target
        return run_paths(
            str(project),
            {str(target): _CONST_ONLY},
            lab,
            _adapter({str(target.resolve()): {3}}, godot_file_logging=False),
            coverage=coverage,
            marker=lab,
            self_check=None,
            progress=lines.append,
        )

    lab = PlacingLab(hits=[])  # no marker placed, so no hit can ever be recorded
    lines: list[str] = []
    lab_runs = since_run(tmp_path / "on", lab, coverage, lines)
    off_lab = Lab()
    off = since_run(tmp_path / "off", off_lab, CoverageAnalysis.OFF, [])
    (on_run,) = lab_runs.values()
    (off_run,) = off.values()
    assert on_run.outcomes
    assert _verdicts(on_run) == _verdicts(off_run)
    assert Verdict.NO_COVERAGE not in _verdicts(on_run)
    assert lab.runs == off_lab.runs  # the baseline, then every mutant against the whole suite
    assert len(lab.marked) == 1
    assert lab.marker_timeouts == []  # the suite never ran on the marked copy
    assert (
        "coverage: no mutant could take a marker, so the suite does not run with "
        "markers after all, and every mutant runs the whole suite ..."
    ) in lines


@pytest.mark.parametrize("coverage", [CoverageAnalysis.ALL, CoverageAnalysis.PER_FILE])
def test_saving_a_baseline_whose_mutants_take_no_marker_runs_every_one_whole(
    tmp_path: Path, coverage: CoverageAnalysis
) -> None:
    lab = PlacingLab(hits=[])
    project, target = _project(tmp_path)
    target.write_text(_CONST_ONLY, encoding="utf-8")
    lab.target = target
    saved = measure(
        str(project), {str(target): _CONST_ONLY}, lab, ADAPTER, coverage=coverage, marker=lab
    )
    assert lab.marker_timeouts == []
    assert saved.coverage is not None
    assert saved.coverage.mutants
    assert all(
        (entry.spot, entry.reached, entry.files) == (None, True, None)
        for entry in saved.coverage.mutants.values()
    )
    assert (saved.coverage.selecting, saved.coverage.test_files) == (False, 0)


_NO_TEST_REACHED = (
    "coverage: no test reached any marked line, so gdmutant cannot tell a line no test reaches "
    "from a recorder that did not run. Every mutant runs the whole suite, as with "
    "--coverage-analysis off, and none is reported as no coverage ..."
)


@dataclass
class UnreachedLab(SelectingLab):
    """A clean marker run whose one test file opened its window and reached no marker."""

    hits: list[int] | None = field(default_factory=list)
    marker_result: SuiteResult = field(
        default_factory=lambda: SuiteResult(3, 0, 0, suites=(ReportedSuite("a_test.gd", 3),))
    )

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        result = super().run_markers(project_dir, timeout)
        assert self.hits_path is not None
        payload = {"hits": self.hits, "windows": {"a_test.gd": []}, "opened": ["a_test.gd"]}
        self.hits_path.write_text(json.dumps(payload), encoding="utf-8")
        return result


@pytest.mark.parametrize("coverage", [CoverageAnalysis.ALL, CoverageAnalysis.PER_FILE])
def test_a_run_whose_marked_lines_no_test_reaches_ends_as_one_with_coverage_off(
    tmp_path: Path, coverage: CoverageAnalysis
) -> None:
    def changed_run(
        root: Path, lab: Lab, coverage: CoverageAnalysis, lines: list[str]
    ) -> dict[str, MutationRun]:
        project, target = _project(root)
        empty = project / "e.gd"
        empty.write_text(_NOTHING_TO_MUTATE, encoding="utf-8")
        lab.target = target
        return run_paths(
            str(project),
            {str(empty): _NOTHING_TO_MUTATE, str(target): _SOURCE},
            lab,
            ADAPTER,
            coverage=coverage,
            marker=lab,
            self_check=None,
            progress=lines.append,
        )

    lab, off_lab = UnreachedLab(), Lab()
    lines: list[str] = []
    on = changed_run(tmp_path / "on", lab, coverage, lines)
    off = changed_run(tmp_path / "off", off_lab, CoverageAnalysis.OFF, [])
    assert [_verdicts(r) for r in on.values()] == [_verdicts(r) for r in off.values()]
    found = [verdict for r in on.values() for verdict in _verdicts(r)]
    assert Verdict.SURVIVED in found and Verdict.KILLED in found
    assert Verdict.NO_COVERAGE not in found
    assert lab.runs == off_lab.runs  # the baseline, then every mutant against the whole suite
    assert len(lab.marker_timeouts) == 1
    assert _NO_TEST_REACHED in lines
    assert "running the suite once more, files in reverse order ..." not in lines


@pytest.mark.parametrize("coverage", [CoverageAnalysis.ALL, CoverageAnalysis.PER_FILE])
def test_saving_a_baseline_no_marked_line_was_reached_in_runs_every_mutant_whole(
    tmp_path: Path, coverage: CoverageAnalysis
) -> None:
    """With nobody listening. A ``--shard`` slice that loads the saved map must not read "no
    coverage" out of it either."""
    lab = UnreachedLab()
    project, target = _project(tmp_path)
    lab.target = target
    saved = measure(
        str(project), {str(target): _SOURCE}, lab, ADAPTER, coverage=coverage, marker=lab
    )
    assert saved.coverage is not None
    assert saved.coverage.mutants
    assert all(
        (entry.spot, entry.reached, entry.files) == (None, True, None)
        for entry in saved.coverage.mutants.values()
    )
    assert (saved.coverage.selecting, saved.coverage.test_files) == (False, 0)
