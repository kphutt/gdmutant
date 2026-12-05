"""The end-of-run list of the slowest test files and what each cost the run (GM-28), Godot-free.

A mutant's cost is the baseline time of the files it runs, so a file's cost is its baseline time
times the mutants that ran it. The runs here use `test_selection.Lab`, the fake framework with two
test files, `a.gd` reached by three mutants and `b.gd` by the other three, but with a baseline
report that carries per-file times.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from test_selection import _SOURCE, A, B, Lab, _run, _run_many

from gdmutant import __version__
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.cli import aggregate_runs
from gdmutant.engine.coverage import CoverageAnalysis
from gdmutant.engine.journal import Journal
from gdmutant.engine.loop import (
    WHOLE_SUITE,
    MutantOutcome,
    MutantPlan,
    MutationRun,
    Verdict,
    _journal_entry,
    _resumed,
    run,
)
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.report import console_summary
from gdmutant.engine.runner import ReportedSuite, SuiteResult
from gdmutant.engine.spans import Span

_HEADER = "Slowest test files (baseline time x mutants that ran the file, an estimate):"
_UNAVAILABLE = (
    "Slowest test files: unavailable, the baseline's report gave no per-file test times "
    "(the command runner never reports any)."
)


@dataclass
class TimedLab(Lab):
    """`Lab` whose baseline report says how long each test file took."""

    times: dict[str, float] = field(default_factory=lambda: {A: 4.0, B: 1.0})

    def _suites(self) -> tuple[ReportedSuite, ...]:
        return tuple(
            ReportedSuite(name, 2, time=self.times.get(name, 0.0), file=name)
            for name in self.forward
        )


def _tail(run_: MutationRun) -> list[str]:
    """The slowest-files block of the console summary, or an empty list when there is none."""
    text = console_summary(run_)
    marker = "\n\nSlowest test files"
    return text[text.index(marker) + 2 :].split("\n") if marker in text else []


def _plain_run(lab: Lab, tmp_path: Path, **kwargs: object) -> MutationRun:
    project = tmp_path / "project"
    project.mkdir(parents=True)
    target = project / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    lab.target = target
    return run(str(project), str(target), _SOURCE, lab, ADAPTER, **kwargs)  # type: ignore[arg-type]


# --- every coverage mode ----------------------------------------------------------------------


def test_with_selection_off_every_mutant_pays_for_the_whole_suite(tmp_path: Path) -> None:
    result = _plain_run(TimedLab(), tmp_path)
    assert result.selected == 0
    assert result.file_costs == ((A, 4.0, 6), (B, 1.0, 6))
    assert _tail(result) == [
        _HEADER,
        f"  1. {A}: 4.00s x 6 mutants = 24s  (80.0% of the estimate)",
        f"  2. {B}: 1.00s x 6 mutants = 6s  (20.0% of the estimate)",
    ]


def test_with_coverage_all_a_no_coverage_mutant_costs_nothing(tmp_path: Path) -> None:
    # Spot 1 is never reached, so the three line-9 mutants are never run.
    lab = TimedLab(forward={A: {0}, B: set()})
    result = _plain_run(lab, tmp_path, coverage=CoverageAnalysis.ALL, marker=lab, self_check=0)
    assert [o.verdict for o in result.outcomes][3:] == [Verdict.NO_COVERAGE] * 3
    assert result.file_costs == ((A, 4.0, 3), (B, 1.0, 3))


def test_per_file_selection_charges_each_mutant_only_the_files_it_ran(tmp_path: Path) -> None:
    result = _run(TimedLab(), tmp_path, self_check=0)
    assert result.selected == 6
    assert result.file_costs == ((A, 4.0, 3), (B, 1.0, 3))
    assert _tail(result)[1:] == [
        f"  1. {A}: 4.00s x 3 mutants = 12s  (80.0% of the estimate)",
        f"  2. {B}: 1.00s x 3 mutants = 3s  (20.0% of the estimate)",
    ]


def test_a_file_chosen_for_no_mutant_is_not_listed_under_per_file(tmp_path: Path) -> None:
    lab = TimedLab(forward={A: {0, 1}, B: set()})
    result = _run(lab, tmp_path, self_check=0)
    assert [name for name, _, _ in result.file_costs] == [A]


def test_an_order_coupled_mutant_is_charged_the_whole_suite(tmp_path: Path) -> None:
    # a.gd fails on its own, so its three mutants fall back to the whole suite.
    result = _run(TimedLab(dirty={(A,)}), tmp_path, self_check=0)
    assert result.order_coupled == 3
    # a.gd's three mutants now run everything (3 each), b.gd's own three run b.gd alone.
    assert result.file_costs == ((A, 4.0, 3), (B, 1.0, 3 + 3))


def test_the_cost_does_not_change_a_verdict(tmp_path: Path) -> None:
    timed = _run(TimedLab(), tmp_path / "x", self_check=0)
    untimed = _run(TimedLab(times={}), tmp_path / "y", self_check=0)
    assert [o.verdict for o in timed.outcomes] == [o.verdict for o in untimed.outcomes]
    assert timed.mutation_score == untimed.mutation_score


def test_an_explicit_timeout_still_reports_the_files(tmp_path: Path) -> None:
    # --timeout replaces the budget, not the baseline's report of what each file took.
    result = _run(TimedLab(), tmp_path, self_check=0, timeout=30.0)
    assert result.file_costs == ((A, 4.0, 3), (B, 1.0, 3))


def test_a_many_file_run_adds_up_every_files_mutants(tmp_path: Path) -> None:
    runs = _run_many(TimedLab(), tmp_path, self_check=0)
    total = aggregate_runs(runs, CoverageAnalysis.PER_FILE)
    assert total.file_costs == ((A, 4.0, 6), (B, 1.0, 6))
    assert _tail(total)[1].startswith(f"  1. {A}: 4.00s x 6 mutants = 24s")


def test_the_shared_pool_gives_each_files_run_the_baselines_times(tmp_path: Path) -> None:
    # Two files with --jobs go through one shared pool, which builds its runs on its own path.
    runs = _run_many(TimedLab(), tmp_path, self_check=0, jobs=2)
    assert [r.file_times for r in runs.values()] == [{A: 4.0, B: 1.0}] * 2
    total = aggregate_runs(runs, CoverageAnalysis.PER_FILE)
    assert total.file_costs == ((A, 4.0, 6), (B, 1.0, 6))


def test_a_many_file_run_with_no_times_says_unavailable(tmp_path: Path) -> None:
    runs = _run_many(TimedLab(times={}), tmp_path, self_check=0)
    assert _tail(aggregate_runs(runs, CoverageAnalysis.PER_FILE)) == [_UNAVAILABLE]


# --- no per-file times -------------------------------------------------------------------------


def test_a_report_without_times_says_so_instead_of_going_quiet(tmp_path: Path) -> None:
    # The suites name their files but the report gave no durations: GUT and GdUnit4 can do this.
    result = _run(TimedLab(times={}), tmp_path, self_check=0)
    assert result.file_costs_available is False
    assert _tail(result) == [_UNAVAILABLE]


@dataclass
class _NoReport:
    """A runner like the command runner: an exit code and a test count, no report at all."""

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        text = "".join(p.read_text(encoding="utf-8") for p in Path(project_dir).glob("*.gd"))
        return SuiteResult(1, 1 if ">= 1" in text else 0, 0)


def test_the_command_runner_has_no_per_file_times(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    target = project / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    result = run(str(project), str(target), _SOURCE, _NoReport(), ADAPTER)
    assert result.file_times == {}
    assert result.killed >= 1
    assert _tail(result) == [_UNAVAILABLE]


def test_zero_second_files_count_as_no_times() -> None:
    run_ = MutationRun((_outcome(Verdict.KILLED),), file_times={A: 0.0, B: 0.0})
    assert run_.file_costs_available is False
    assert _tail(run_) == [_UNAVAILABLE]


def test_a_run_that_tested_nothing_prints_no_block() -> None:
    assert _tail(MutationRun((), file_times={A: 1.0})) == []
    ignored = MutationRun((_outcome(Verdict.IGNORED),), file_times={A: 1.0})
    assert _tail(ignored) == []
    assert _tail(MutationRun((_outcome(Verdict.NO_COVERAGE),))) == []


# --- the arithmetic and the layout, on hand-built runs --------------------------------------------

_MUTANT = Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">=")


def _outcome(verdict: Verdict, files: tuple[str, ...] | None = None) -> MutantOutcome:
    return MutantOutcome(
        _MUTANT, verdict, selected=None if files is None else len(files), files=files
    )


def test_a_file_chosen_for_one_mutant_reads_as_singular() -> None:
    run_ = MutationRun((_outcome(Verdict.KILLED, (A,)),), file_times={A: 2.0, B: 9.0})
    assert _tail(run_) == [_HEADER, f"  1. {A}: 2.00s x 1 mutant = 2s  (100.0% of the estimate)"]


def test_ties_are_broken_by_name() -> None:
    run_ = MutationRun((_outcome(Verdict.KILLED),), file_times={"b.gd": 1.0, "a.gd": 1.0})
    assert [name for name, _, _ in run_.file_costs] == ["a.gd", "b.gd"]


def test_cost_ranks_above_baseline_time() -> None:
    # A quick file that many mutants run outweighs a slow file that one mutant runs.
    outcomes = (
        _outcome(Verdict.KILLED, ("quick.gd",)),
        _outcome(Verdict.KILLED, ("quick.gd",)),
        _outcome(Verdict.KILLED, ("quick.gd",)),
        _outcome(Verdict.KILLED, ("slow.gd",)),
    )
    run_ = MutationRun(outcomes, file_times={"quick.gd": 2.0, "slow.gd": 5.0})
    assert [name for name, _, _ in run_.file_costs] == ["quick.gd", "slow.gd"]


def test_a_long_list_stops_at_five_and_counts_the_rest() -> None:
    times = {f"t{n}.gd": float(n) for n in range(1, 8)}
    lines = _tail(MutationRun((_outcome(Verdict.SURVIVED),), file_times=times))
    assert len(lines) == 1 + 5 + 1
    assert lines[1].startswith("  1. t7.gd: 7.00s x 1 mutant = 7s")
    assert lines[5].startswith("  5. t3.gd: 3.00s")
    assert lines[6] == "  and 2 more test files"
    times.pop("t1.gd")
    one_more = _tail(MutationRun((_outcome(Verdict.SURVIVED),), file_times=times))
    assert one_more[-1] == "  and 1 more test file"
    times.pop("t2.gd")
    exact = _tail(MutationRun((_outcome(Verdict.SURVIVED),), file_times=times))
    assert len(exact) == 1 + 5 and not exact[-1].startswith("  and")


_PARTIAL = "Slowest test files (baseline time x mutants that ran the file, a partial estimate):"


def test_a_selected_file_the_report_does_not_name_is_counted_not_ranked() -> None:
    run_ = MutationRun(
        (_outcome(Verdict.KILLED, (A, "res://other.gd")),),
        file_times={A: 2.0},
    )
    assert run_.untimed_files == 1
    # Singular subject, singular verb. Some cost is unranked, so the header says "partial" and
    # no share is printed that would add up to a whole nobody measured.
    assert _tail(run_) == [
        _PARTIAL,
        f"  1. {A}: 2.00s x 1 mutant = 2s",
        "  1 test file selection chose has no time in the baseline's report, which names it "
        "differently, so it is not ranked.",
    ]
    two = MutationRun(
        (_outcome(Verdict.KILLED, (A, "x.gd", "y.gd")),),
        file_times={A: 2.0},
    )
    assert two.untimed_files == 2
    assert _tail(two)[-1] == (
        "  2 test files selection chose have no time in the baseline's report, which names them "
        "differently, so they are not ranked."
    )
    # A file that no mutant that ran chose is not counted: an ignored mutant never ran.
    ignored_only = MutationRun(
        (_outcome(Verdict.KILLED, (A,)), _outcome(Verdict.IGNORED, ("x.gd",))),
        file_times={A: 2.0},
    )
    assert ignored_only.untimed_files == 0


def test_when_no_chosen_file_has_a_time_there_is_no_list() -> None:
    # The report has times, but under other names than the ones selection chose.
    run_ = MutationRun((_outcome(Verdict.KILLED, (A,)),), file_times={"res://x.gd": 2.0})
    assert run_.file_costs_available is True
    assert run_.file_costs == ()
    assert _tail(run_) == [
        "Slowest test files: unavailable, the baseline's report names the test files "
        "differently from selection, so none could be timed."
    ]


def test_a_few_fallback_mutants_do_not_make_a_partial_list_read_as_complete() -> None:
    # One mutant fell back to the whole suite and ranks a.gd; a hundred more ran files the report
    # names differently, so most of the cost is unranked.
    outcomes = (
        _outcome(Verdict.KILLED),
        *(_outcome(Verdict.KILLED, ("zz.gd",)) for _ in range(100)),
    )
    lines = _tail(MutationRun(outcomes, file_times={A: 2.0}))
    assert lines[0] == _PARTIAL
    assert "%" not in "".join(lines)
    assert lines[-1].startswith("  1 test file selection chose has no time")


def test_files_that_cost_nothing_share_a_zero_estimate_without_dividing_by_it() -> None:
    # a.gd has a time but no mutant ran it, so the only file listed took 0 seconds.
    run_ = MutationRun((_outcome(Verdict.KILLED, (B,)),), file_times={A: 2.0, B: 0.0})
    assert _tail(run_) == [_HEADER, f"  1. {B}: 0.00s x 1 mutant = 0s  (0.0% of the estimate)"]


def test_minutes_are_written_the_way_the_eta_writes_them() -> None:
    run_ = MutationRun(tuple(_outcome(Verdict.KILLED) for _ in range(100)), file_times={A: 1.5})
    assert _tail(run_)[1] == f"  1. {A}: 1.50s x 100 mutants = 2m 30s  (100.0% of the estimate)"


def test_the_block_comes_last_and_leaves_the_results_alone() -> None:
    run_ = MutationRun((_outcome(Verdict.KILLED),), file_times={A: 1.0})
    text = console_summary(run_)
    assert text.index("Mutation score: 100.0%") < text.index("Slowest test files")
    assert text.endswith("(100.0% of the estimate)")
    assert "\n\nSlowest test files" in text
    assert run_.mutation_score == 1.0


# --- resuming ----------------------------------------------------------------------------------


def _journal(tmp_path: Path) -> Journal:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    (project / "f.gd").write_text(_SOURCE, encoding="utf-8")
    return Journal.open(
        str(tmp_path / "run.journal"),
        str(project),
        {str(project / "f.gd"): _SOURCE},
        {"runner": "fake"},
        __version__,
    )


def test_a_resumed_mutant_keeps_the_files_its_plan_named(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    plan = MutantPlan(files=(A, B))
    journal.record(
        _MUTANT, _journal_entry(MutantOutcome(_MUTANT, Verdict.KILLED, selected=2), plan)
    )
    resumed = _resumed(journal, _MUTANT, plan)
    assert resumed is not None
    assert resumed.files == (A, B)
    journal.close()


def test_a_resumed_order_coupled_mutant_is_a_whole_suite_mutant(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    plan = MutantPlan(files=(A,))
    coupled = MutantOutcome(_MUTANT, Verdict.KILLED, order_coupled=True)
    journal.record(_MUTANT, _journal_entry(coupled, plan))
    resumed = _resumed(journal, _MUTANT, plan)
    assert resumed is not None
    assert (resumed.selected, resumed.files) == (None, None)
    journal.close()


def test_a_whole_suite_mutant_resumes_with_no_files(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    journal.record(_MUTANT, _journal_entry(MutantOutcome(_MUTANT, Verdict.KILLED), WHOLE_SUITE))
    resumed = _resumed(journal, _MUTANT, WHOLE_SUITE)
    assert resumed is not None and resumed.files is None
    journal.close()
