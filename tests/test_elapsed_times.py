"""Each mutant's own elapsed time is recorded, and the summary splits it by verdict."""

import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

import gdmutant.engine.loop as loop_mod
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.engine.loop import MutantOutcome, MutationRun, Verdict
from gdmutant.engine.loop import run as _run
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG, TableOperator
from gdmutant.engine.report import console_summary
from gdmutant.engine.runner import SuiteResult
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
    monkeypatch.setattr(loop_mod.time, "monotonic", _now)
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
