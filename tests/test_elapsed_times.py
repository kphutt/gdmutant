"""Each mutant's own elapsed time is recorded, and the summary splits it by verdict."""

import dataclasses
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

import gdmutant.engine.loop as loop_mod
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.engine.loop import MutantOutcome, MutationRun, Verdict, _format_duration, _ran_secs
from gdmutant.engine.loop import run as _run
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG, TableOperator
from gdmutant.engine.report import console_summary
from gdmutant.engine.runner import SuiteResult, SuiteTimeout
from gdmutant.engine.spans import Span

_KILL_COST = 0.05
_SURVIVE_COST = 0.15

# `and` -> `or` is the one mutant the fake suite kills; the others survive. A `>` -> `))` is
# unparseable, so it is invalid, and the commented comparison is ignored.
_SRC = (
    "func f(a, b) -> bool:\n"
    "\treturn a > b and a < b\n"
    "func g(a) -> bool:\n"
    "\treturn a >= 0  # gdmutant: ignore[comparison]\n"
)


_clock = threading.local()


def _now() -> float:
    return getattr(_clock, "now", 0.0)


class _LoopTime:
    """Stands in for the `time` name inside the loop module only: its `monotonic` is the fake
    clock, everything else is the real module's. Patching `time.monotonic` itself would swap the
    clock for every module in the process, pytest's timers and the hang guard included."""

    monotonic = staticmethod(_now)

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)


@dataclass
class CostedRunner:
    """Passes the baseline at once, then "takes" a known time per mutant: shorter for a kill.

    The time is added to the calling thread's own fake clock, so nothing really sleeps and two
    `--jobs` workers cannot add to each other's measurement."""

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        text = (Path(project_dir) / "f.gd").read_text(encoding="utf-8")
        if text == _SRC:
            return SuiteResult(tests=1, failures=0, errors=0)
        killed = " or " in text
        _clock.now = _now() + (_KILL_COST if killed else _SURVIVE_COST)
        return SuiteResult(tests=1, failures=1 if killed else 0, errors=0)


@pytest.mark.parametrize("jobs", [1, 2])
def test_every_mutant_that_ran_has_its_own_elapsed_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    monkeypatch.setattr(loop_mod, "time", _LoopTime())
    path = tmp_path / "f.gd"
    path.write_text(_SRC, encoding="utf-8")
    bad = TableOperator("bad", {"<": ("))",)})
    result = _run(
        str(tmp_path),
        str(path),
        _SRC,
        CostedRunner(),
        adapter=ADAPTER,
        catalog=(*CATALOG, bad),
        jobs=jobs,
    )
    by_verdict: dict[Verdict, list[float | None]] = {}
    for outcome in result.outcomes:
        by_verdict.setdefault(outcome.verdict, []).append(outcome.elapsed_secs)
    assert {Verdict.KILLED, Verdict.SURVIVED, Verdict.IGNORED, Verdict.INVALID} <= set(by_verdict)
    # Not run in this run: no time, not zero.
    assert by_verdict[Verdict.IGNORED] == [None] * len(by_verdict[Verdict.IGNORED])
    assert by_verdict[Verdict.INVALID] == [None] * len(by_verdict[Verdict.INVALID])
    # Each mutant has exactly its own cost: a kill's shorter one, a survivor's longer one.
    assert by_verdict[Verdict.KILLED] == [pytest.approx(_KILL_COST)] * len(
        by_verdict[Verdict.KILLED]
    )
    assert by_verdict[Verdict.SURVIVED] == [pytest.approx(_SURVIVE_COST)] * len(
        by_verdict[Verdict.SURVIVED]
    )


@dataclass
class HangingRunner:
    """Passes the baseline, then every mutant hangs for a known time and times out."""

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        text = (Path(project_dir) / "f.gd").read_text(encoding="utf-8")
        if text == _SRC:
            return SuiteResult(tests=1, failures=0, errors=0)
        _clock.now = _now() + 7.0
        raise SuiteTimeout("hung", 1.0)


@pytest.mark.parametrize("jobs", [1, 2])
def test_progress_clock_reads_the_same_elapsed_time_as_the_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    monkeypatch.setattr(loop_mod, "time", _LoopTime())
    path = tmp_path / "f.gd"
    path.write_text(_SRC, encoding="utf-8")
    lines: list[str] = []
    result = _run(
        str(tmp_path),
        str(path),
        _SRC,
        HangingRunner(),
        adapter=ADAPTER,
        jobs=jobs,
        progress=lines.append,
    )
    hung = [o.elapsed_secs for o in result.outcomes if o.verdict is Verdict.TIMEOUT]
    assert len(hung) >= 2
    assert all(t is not None for t in hung)
    total = sum(t for t in hung if t is not None)
    assert total > 0
    assert f"{len(hung)} timed out ({_format_duration(total)} of that)." in lines[-1]


class _TickingTime(_LoopTime):
    """Every clock reading costs a second, so two readings around a mutant differ from the one
    the outcome carries."""

    @staticmethod
    def monotonic() -> float:
        _clock.now = _now() + 1.0
        return _clock.now


@pytest.mark.parametrize("jobs", [1, 2])
def test_clock_gets_exactly_elapsed_secs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    monkeypatch.setattr(loop_mod, "time", _TickingTime())
    seen: list[float] = []
    record = loop_mod._Progress.record

    def spy(self: loop_mod._Progress, verdict: Verdict, elapsed: float) -> None:
        seen.append(elapsed)
        record(self, verdict, elapsed)

    monkeypatch.setattr(loop_mod._Progress, "record", spy)
    path = tmp_path / "f.gd"
    path.write_text(_SRC, encoding="utf-8")
    result = _run(
        str(tmp_path),
        str(path),
        _SRC,
        HangingRunner(),
        adapter=ADAPTER,
        jobs=jobs,
        progress=lambda _: None,
    )
    timed = [o.elapsed_secs for o in result.outcomes if o.elapsed_secs is not None]
    assert len(timed) >= 2
    assert sorted(seen) == sorted(timed)


@pytest.mark.parametrize("jobs", [1, 2])
def test_missing_elapsed_is_loud_on_both_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    real = loop_mod._evaluate
    monkeypatch.setattr(
        loop_mod,
        "_evaluate",
        lambda *a, **k: dataclasses.replace(real(*a, **k), elapsed_secs=None),
    )
    path = tmp_path / "f.gd"
    path.write_text(_SRC, encoding="utf-8")
    with pytest.raises(ValueError, match="ran but has no elapsed time"):
        _run(str(tmp_path), str(path), _SRC, CostedRunner(), adapter=ADAPTER, jobs=jobs)


def test_a_mutant_that_ran_without_an_elapsed_time_is_an_error() -> None:
    with pytest.raises(ValueError, match="ran but has no elapsed time"):
        _ran_secs(_outcome(Verdict.KILLED, None))
    assert _ran_secs(_outcome(Verdict.KILLED, 2.5)) == 2.5


def _outcome(verdict: Verdict, secs: float | None) -> MutantOutcome:
    return MutantOutcome(
        Mutant("f.gd", Span(2, 9, 2, 10), "comparison", ">", ">="), verdict, elapsed_secs=secs
    )


def test_summary_splits_median_and_p90_by_verdict() -> None:
    run = MutationRun(
        (
            *(_outcome(Verdict.KILLED, t) for t in (1.0, 2.0, 3.0, 4.0, 10.0)),
            *(_outcome(Verdict.SURVIVED, t) for t in (6.0, 8.0)),
            _outcome(Verdict.TIMEOUT, 30.0),
            _outcome(Verdict.IGNORED, None),
        )
    )
    out = console_summary(run)
    assert "time per killed mutant: median 3.00s, 90th percentile 10.00s  (5 timed)" in out
    assert "time per survived mutant: median 7.00s, 90th percentile 8.00s  (2 timed)" in out
    assert "time per timeout mutant: median 30.00s, 90th percentile 30.00s  (1 timed)" in out


def test_summary_prints_no_time_lines_when_nothing_was_timed() -> None:
    run = MutationRun((_outcome(Verdict.KILLED, None), _outcome(Verdict.SURVIVED, None)))
    assert "time per" not in console_summary(run)
