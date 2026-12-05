"""Product tests for the work the speed ADRs took out of a run, each pinned as an exact count.

ADR-0016, 0017, 0019 and 0020 each removed work from a mutation run: parses, test files run,
Godot launches. Nothing else pins that work as a number, so a change that quietly brings it back
(a second parse per mutant, a mutant run against files that do not reach it, an extra launch, a
confirmation run for a mutant that never hung) would leave every verdict right and the run slower.
These tests read the counts straight off the code paths with the suite's own fakes, so none of
them needs a real Godot. They are product tests, not budget guards: the numbers they pin are what
the ADRs say a run costs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conftest import MarkerRunner
from gdtoolkit.parser import parser as gdparser
from test_loop import SlowRunner, _measured_baseline
from test_selection import Lab, _run

import gdmutant.adapters.gdscript as gdscript
from gdmutant.adapters.gdscript import ADAPTER, generate_mutants
from gdmutant.engine.loop import TimeBudget, Verdict, run
from gdmutant.engine.runner import SuiteResult

CORPUS = Path(__file__).resolve().parent.parent / "corpus" / "turn_order.gd"

# --- ADR-0016: one validity parse per mutant, one metadata parse per file ---------------------


def test_adr_0016_a_run_parses_each_mutant_once_without_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every mutant costs exactly one parse, and that parse skips the metadata.

    The metadata-free validity parse is the work ADR-0016 took out of the per-mutant path. The
    metadata parses belong to generation and do not grow with the number of mutants: the corpus
    file is parsed with metadata twice, once to find the mutation sites and once to find the
    statements that can be deleted.
    """
    parses: list[bool] = []
    real = gdparser.parse

    def counted(source: str, gather_metadata: bool = False, **kwargs: object) -> object:
        parses.append(gather_metadata)
        return real(source, gather_metadata=gather_metadata, **kwargs)

    monkeypatch.setattr(gdparser, "parse", counted)
    source = CORPUS.read_text(encoding="utf-8")
    target = tmp_path / "turn_order.gd"
    target.write_text(source, encoding="utf-8")

    result = run(str(tmp_path), str(target), source, MarkerRunner(str(target), ">="), ADAPTER)

    assert len(result.outcomes) == 18
    assert parses.count(False) == 18  # one validity parse per mutant, none with metadata
    assert parses.count(True) == 2  # generation only: the sites, then the deletable statements
    assert len(parses) == 20


# --- ADR-0017: the test files run are the files each mutant selected --------------------------


def test_adr_0017_the_test_files_run_are_exactly_the_files_each_mutant_selected(
    tmp_path: Path,
) -> None:
    """Six mutants, each reached by one of two test files, run six files, not twelve.

    The two extra file runs are the confirmations: each selected set that produced a kill is run
    once more against the unmutated source. No mutant falls back to the whole suite.
    """
    lab = Lab()
    result = _run(lab, tmp_path, self_check=0)

    selected = [o.selected or 0 for o in result.outcomes]
    assert selected == [1] * 6
    confirmations = 2  # (A,) and (B,), once each
    files_run = sum(len(files) for files in lab.selections if files is not None)
    assert files_run == sum(selected) + confirmations == 8
    assert lab.selections.count(None) == 1  # the self-check's sample, the only whole-suite run
    # The whole suite is two files, so running it for each of the six mutants would be twelve.
    assert files_run < len(lab.forward) * len(result.outcomes) == 12


# --- ADR-0019: one Godot launch per mutant, and no more ---------------------------------------


@dataclass
class _CountedLab(Lab):
    """`Lab`, counting every call that stands for starting a Godot process."""

    launches: list[str] = field(default_factory=list)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.launches.append("whole suite")
        return super().run(project_dir, timeout)

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.launches.append("marker pass")
        return super().run_markers(project_dir, timeout)

    def run_markers_files(
        self, project_dir: str, files: object, timeout: float | None = None
    ) -> SuiteResult:
        self.launches.append("marker pass")
        return super().run_markers_files(project_dir, files, timeout)  # type: ignore[arg-type]

    def run_selected(
        self, project_dir: str, files: object, timeout: float | None = None
    ) -> SuiteResult:
        self.launches.append("selected run")
        return super().run_selected(project_dir, files, timeout)  # type: ignore[arg-type]


def test_adr_0019_a_whole_suite_run_launches_the_baseline_and_one_per_mutant(
    tmp_path: Path,
) -> None:
    launches: list[str] = []

    @dataclass
    class Counting(MarkerRunner):
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            launches.append("run")
            return super().run(project_dir, timeout)

    source = CORPUS.read_text(encoding="utf-8")
    target = tmp_path / "turn_order.gd"
    target.write_text(source, encoding="utf-8")

    result = run(str(tmp_path), str(target), source, Counting(str(target), ">="), ADAPTER)

    mutants = len(generate_mutants(str(target), source))
    assert mutants == 18
    assert len(result.outcomes) == mutants
    assert len(launches) == 1 + mutants == 19  # the baseline, then one launch per mutant


def test_adr_0019_a_per_file_run_launches_baseline_markers_mutants_confirmations_and_the_self_check(
    tmp_path: Path,
) -> None:
    lab = _CountedLab()
    result = _run(lab, tmp_path, self_check=0)

    mutants = len(result.outcomes)
    confirmations = 2  # one per selected set that produced a kill
    # The baseline, and the one mutant the coverage self-check also runs against the whole suite.
    assert lab.launches.count("whole suite") == 1 + 1
    assert lab.launches.count("marker pass") == 2  # the forward pass and the reverse pass
    assert lab.launches.count("selected run") == mutants + confirmations
    assert len(lab.launches) == 2 + 2 + mutants + confirmations == 12


# --- ADR-0020: k hangs cost exactly k confirmation runs ---------------------------------------

_HANG_SOURCE = "func f(a, b) -> bool:\n\treturn a > b and a < b and a != b\n"


@pytest.mark.parametrize("hangs", [0, 1, 3])
def test_adr_0020_k_hanging_mutants_cost_exactly_k_confirmation_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hangs: int
) -> None:
    clock = [0.0]
    monkeypatch.setattr("gdmutant.engine.loop.time.monotonic", lambda: clock[0])
    target = tmp_path / "f.gd"
    target.write_text(_HANG_SOURCE, encoding="utf-8")
    mutated = [
        text
        for text in (m.apply(_HANG_SOURCE) for m in generate_mutants(str(target), _HANG_SOURCE))
        if gdscript.is_valid_gdscript(text)
    ]
    hanging = set(mutated[:hangs])

    @dataclass
    class HangsOn(SlowRunner):
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            self.cost = 10_000.0 if target.read_text(encoding="utf-8") in hanging else 0.0
            return super().run(project_dir, timeout)

    runner = HangsOn(cost=0.0, baseline=_measured_baseline(40.0), clock=clock, wall=50.0)
    budget = TimeBudget(net=40.0, overhead=10.0, measured=True)

    result = run(str(tmp_path), str(target), _HANG_SOURCE, runner, ADAPTER)

    assert len(mutated) == 5
    assert len(result.outcomes) == len(mutated)
    # Every mutant runs once on the first budget, and only a mutant that ran past it runs again.
    assert runner.budgets.count(budget.first()) == len(mutated)
    assert runner.budgets.count(budget.confirmation()) == hangs
    assert len(runner.budgets) == len(mutated) + hangs
    assert result.confirmed_timeouts == hangs
    assert result.reprieved == 0
    assert [o.verdict for o in result.outcomes].count(Verdict.TIMEOUT) == hangs
