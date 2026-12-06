"""The ``--jobs`` pool starts the costliest mutants first (GM-41), Godot-free.

A mutant's cost is the baseline time of the test files it runs (`MutationRun.file_costs` adds the
same numbers up per file). The pool feeds its workers costliest first, so one slow mutant does not
end the run running alone. Only the start order moves: every verdict, count, report order and exit
code is what the serial run gives. The runs here use `test_selection.Lab`, with `a.gd` reached by
the three mutants of line 5 and `b.gd` by the three of line 9, and a baseline report that says
`b.gd` is the slow one, so the three mutants generated last must be the three that start first.
"""

from __future__ import annotations

import operator
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import reduce
from pathlib import Path

import pytest
from test_selection import _SOURCE, A, B, Lab
from test_slowest_files import TimedLab

import gdmutant.cli as cli
import gdmutant.engine.loop as loop
from gdmutant import __version__
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.engine.coverage import CoverageAnalysis
from gdmutant.engine.journal import Journal
from gdmutant.engine.loop import (
    WHOLE_SUITE,
    MutantOutcome,
    MutantPlan,
    MutationRun,
    Verdict,
    _estimated_cost,
    _FileSetup,
    _journal_entry,
    _PoolFile,
    _start_order,
)
from gdmutant.engine.loop import run as _run
from gdmutant.engine.loop import run_paths as _run_paths
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG
from gdmutant.engine.runner import SuiteResult
from gdmutant.engine.shard import Shard

#: `b.gd` is the slow one, so line 9's mutants (generated last) are the costly ones.
_TIMES = {A: 1.0, B: 4.0}
_MUTANTS = ADAPTER.generate_mutants("t.gd", _SOURCE, CATALOG)


def _setup(
    plans: dict[int, MutantPlan] | None = None,
    *,
    skip: frozenset[int] = frozenset(),
    resumed: frozenset[int] = frozenset(),
    mutants: list[Mutant] | None = None,
) -> _PoolFile:
    given = _MUTANTS if mutants is None else mutants
    held = plans or {}
    setup = _FileSetup(
        given,
        lambda index: held.get(index, WHOLE_SUITE),
        skip,
        len(given),
        len(skip),
        {index: MutantOutcome(given[index], Verdict.KILLED) for index in resumed},
    )
    return _PoolFile("t.gd", _SOURCE, setup)


_SELECTED = {
    **{index: MutantPlan(files=(A,)) for index in range(3)},
    **{index: MutantPlan(files=(B,)) for index in range(3, 6)},
}


# --- the order, case by case --------------------------------------------------------------------


def test_the_six_mutants_are_what_these_tests_assume() -> None:
    assert [m.span.line for m in _MUTANTS] == [5, 5, 5, 9, 9, 9]


def test_per_file_runs_start_the_mutants_of_the_slowest_files_first() -> None:
    order = _start_order([_setup(_SELECTED)], _TIMES)
    assert order == [(0, 3), (0, 4), (0, 5), (0, 0), (0, 1), (0, 2)]


def test_a_mutant_that_runs_several_files_costs_their_sum() -> None:
    plans = {0: MutantPlan(files=(A, B)), 1: MutantPlan(files=(B,)), 2: MutantPlan(files=(A,))}
    order = _start_order([_setup(plans)], _TIMES)
    # 5.0 s for the first and the three that run the whole suite, then 4.0 s, then 1.0 s.
    assert order == [(0, 0), (0, 3), (0, 4), (0, 5), (0, 1), (0, 2)]


def test_a_mutant_that_runs_the_whole_suite_costs_every_files_time() -> None:
    plans = {index: MutantPlan(files=(B,)) for index in range(3)}  # the rest run everything
    order = _start_order([_setup(plans)], _TIMES)
    assert order == [(0, 3), (0, 4), (0, 5), (0, 0), (0, 1), (0, 2)]
    assert _estimated_cost(None, _TIMES) == 5.0
    assert _estimated_cost((B,), _TIMES) == 4.0
    assert _estimated_cost((B, "unnamed.gd"), _TIMES) == 4.0  # a file with no time counts for none


def test_a_run_with_coverage_analysis_off_keeps_generation_order() -> None:
    """Every mutant runs the whole suite, so every cost is the same."""
    assert _start_order([_setup()], _TIMES) == [(0, i) for i in range(6)]


def test_a_run_with_coverage_analysis_all_keeps_generation_order_after_the_unreached() -> None:
    """`all` runs every reached mutant against the whole suite. The unreached one needs no run."""
    order = _start_order([_setup(skip=frozenset({1}))], _TIMES)
    assert order == [(0, 1), (0, 0), (0, 2), (0, 3), (0, 4), (0, 5)]


def test_a_run_with_no_per_file_times_keeps_generation_order() -> None:
    """The command runner reports none, and a file the report names differently has none."""
    for times in ({}, {"elsewhere.gd": 9.0}, {A: 0.0, B: 0.0}):
        assert _start_order([_setup(_SELECTED)], times) == [(0, i) for i in range(6)]


def test_equal_costs_keep_generation_order_whatever_order_the_files_are_named_in() -> None:
    """Adding 0.1, 0.2 and 0.3 gives 0.6000000000000001 one way round and 0.6 the other."""
    times = {A: 0.1, B: 0.2, "c.gd": 0.3}
    plans = {0: MutantPlan(files=("c.gd", B, A)), 1: MutantPlan(files=(A, B, "c.gd"))}
    one_way = reduce(operator.add, (times[n] for n in ("c.gd", B, A)))
    other_way = reduce(operator.add, (times[n] for n in (A, B, "c.gd")))
    assert one_way != other_way  # plain addition tells the two apart
    assert _estimated_cost(("c.gd", B, A), times) == _estimated_cost((A, B, "c.gd"), times)
    assert _start_order([_setup(plans)], times)[:2] == [(0, 0), (0, 1)]


def test_mutants_that_need_no_run_come_first_in_generation_order() -> None:
    """Resumed ones, those no test reaches, and ignored ones: there is nothing to start."""
    ignored = [
        Mutant(m.path, m.span, m.operator_id, m.original, m.replacement, ignore_reason="why")
        if i == 1
        else m
        for i, m in enumerate(_MUTANTS)
    ]
    pool = _setup(_SELECTED, skip=frozenset({0}), resumed=frozenset({5}), mutants=ignored)
    order = _start_order([pool], _TIMES)
    # Each of the three would start in the cost order if it were treated like the rest. The
    # ignored one (the cheap `a.gd`) and the unreached one are cheap, so they would move to the end.
    # The resumed one is the last costly `b.gd` mutant, so treated as costed it would stay behind
    # the other two instead of coming first.
    assert order[:3] == [(0, 0), (0, 1), (0, 5)]
    assert order[3:] == [(0, 3), (0, 4), (0, 2)]


def test_the_order_runs_across_files_and_ties_go_to_the_earlier_file() -> None:
    first = _setup({index: MutantPlan(files=(A,)) for index in range(6)})
    second = _setup(_SELECTED)
    order = _start_order([first, second], _TIMES)
    assert order[:3] == [(1, 3), (1, 4), (1, 5)]
    assert order[3:] == [(0, i) for i in range(6)] + [(1, i) for i in range(3)]


def test_every_mutant_is_in_the_order_exactly_once() -> None:
    pool = _setup(_SELECTED, skip=frozenset({2}), resumed=frozenset({4}))
    order = _start_order([pool, pool], _TIMES)
    assert sorted(order) == [(f, i) for f in range(2) for i in range(6)]


# --- runs ---------------------------------------------------------------------------------------


@dataclass
class _Gated(TimedLab):
    """A `TimedLab` whose first two runs wait for each other, so with two workers both have taken
    their mutant before either goes on, and the first two taken are the first two fed.

    `first_two` is what those two runs were given, written down before the gate opens. Read that,
    not `selections[:2]`: `selections` is written after the gate, when the two released workers
    race, and one of them can finish its mutant and start the next before the other writes its
    first. That is how a run fed `b.gd` then `a.gd` once showed `a.gd` twice."""

    times: dict[str, float] = field(default_factory=lambda: dict(_TIMES))
    gate: threading.Barrier = field(default_factory=lambda: threading.Barrier(2, timeout=30))
    first_two: list[tuple[str, ...]] = field(default_factory=list)
    _seen: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def run_selected(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        with self._lock:
            self._seen += 1
            first_two = self._seen <= 2
            if first_two:
                self.first_two.append(tuple(files))
        if first_two:
            self.gate.wait()
        return super().run_selected(project_dir, files, timeout)


def _per_file(lab: Lab, root: Path, **kwargs: object) -> MutationRun:
    root.mkdir(parents=True, exist_ok=True)
    target = root / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    lab.target = target
    return _run(
        str(root),
        str(target),
        _SOURCE,
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
        self_check=0,
        **kwargs,  # type: ignore[arg-type]
    )


def test_two_workers_start_the_costliest_mutants_first(tmp_path: Path) -> None:
    lab = _Gated()
    _per_file(lab, tmp_path / "p", jobs=2)
    assert lab.first_two == [(B,), (B,)]  # generation order starts with `a.gd`'s


def _facts(result: MutationRun) -> list[tuple[object, ...]]:
    """Everything an outcome says but where the project sat, which differs between two roots."""
    return [
        (
            o.mutant.span,
            o.mutant.operator_id,
            o.mutant.replacement,
            o.verdict,
            o.selected,
            o.order_coupled,
            o.over_budget,
            o.self_checked,
            o.error,
            o.files,
        )
        for o in result.outcomes
    ]


def test_the_verdicts_the_report_and_the_score_are_the_serial_runs(tmp_path: Path) -> None:
    serial = _per_file(TimedLab(times=dict(_TIMES)), tmp_path / "s", jobs=1)
    pooled = _per_file(TimedLab(times=dict(_TIMES)), tmp_path / "p", jobs=2)
    assert [o.mutant.span for o in pooled.outcomes] == [o.mutant.span for o in serial.outcomes]
    assert _facts(pooled) == _facts(serial)
    assert [o.verdict for o in serial.outcomes].count(Verdict.KILLED) == 2
    assert pooled.mutation_score == serial.mutation_score
    assert pooled.file_costs == serial.file_costs
    assert [m.span for m in pooled.survivors] == [m.span for m in serial.survivors]


def test_one_job_does_not_order_anything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object) -> list[tuple[int, int]]:
        raise AssertionError("the serial path asked for a start order")

    monkeypatch.setattr(loop, "_start_order", refuse)
    lab = TimedLab(times=dict(_TIMES))
    _per_file(lab, tmp_path / "p", jobs=1)
    selections = [s for s in lab.selections if s is not None]
    assert selections[:3] == [(A,), (A,), (A,)]  # generation order


def test_a_whole_suite_pool_runs_the_serial_runs_verdicts(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (root / "t.gd").write_text(_SOURCE, encoding="utf-8")
    results = []
    for jobs in (1, 2):
        lab = TimedLab(times=dict(_TIMES))
        lab.target = root / "t.gd"
        results.append(_run(str(root), str(root / "t.gd"), _SOURCE, lab, ADAPTER, jobs=jobs))
    assert results[0].outcomes == results[1].outcomes


def test_a_resumed_mutant_is_not_run_and_the_rest_start_costliest_first(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    target = root / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    mutants = ADAPTER.generate_mutants(str(target), _SOURCE, CATALOG)
    journal = Journal.open(
        str(root / "run.journal"),
        str(root),
        {str(target): _SOURCE},
        {"runner": "fake"},
        __version__,
    )
    plan = MutantPlan(files=(B,))
    journal.record(
        mutants[3], _journal_entry(MutantOutcome(mutants[3], Verdict.KILLED, selected=1), plan)
    )
    lab = _Gated()
    result = _per_file(lab, root, jobs=2, journal=journal)
    journal.close()
    assert result.outcomes[3].elapsed_secs is None  # taken from the journal, not run
    assert lab.first_two == [(B,), (B,)]  # the other two of `b.gd`, before `a.gd`'s


def test_a_shard_orders_its_own_slice(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    target = root / "t.gd"
    target.write_text(_SOURCE, encoding="utf-8")
    adapter, count = cli._shard_scoped(ADAPTER, {str(target): _SOURCE}, str(root), Shard(1, 2))
    lab = _Gated()
    lab.target = target
    result = _run(
        str(root),
        str(target),
        _SOURCE,
        lab,
        adapter,
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
        self_check=0,
        jobs=2,
    )
    assert (count.kept, count.total) == (3, 6)
    lines = [o.mutant.span.line for o in result.outcomes]
    assert lines == sorted(lines)  # the slice's report is still in generation order
    slow = lines.count(9)
    assert 0 < slow < 3  # this slice holds both kinds, so the order has something to decide
    # The two workers take their first mutants together, so the pair has no order of its own.
    expected = [(B,)] * min(slow, 2) + [(A,)] * (2 - min(slow, 2))
    assert sorted(lab.first_two, key=str) == sorted(expected, key=str)


def test_several_files_share_one_pool_costliest_first(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    sources = {}
    for name in ("one.gd", "two.gd"):
        (root / name).write_text(_SOURCE, encoding="utf-8")
        sources[str(root / name)] = _SOURCE
    lab = _Gated()
    lab.target = root
    runs = _run_paths(
        str(root),
        sources,
        lab,
        ADAPTER,
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
        self_check=0,
        jobs=2,
    )
    assert lab.first_two == [(B,), (B,)]
    assert [len(run.outcomes) for run in runs.values()] == [6, 6]
