"""The per-test time limit on gdmutant's own mutmut sweep (`tests/hang_guard.py`, ADR-0023)."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import hang_guard
import pytest
from hang_guard import (
    PASS_ENV,
    TIMEOUT_EXIT,
    HangGuard,
    clean_durations,
    find_stats,
    limit_secs,
    mutant_under_test,
)

MUTANT = "gdmutant.engine.loop.x__run_pool__mutmut_7"


#: Every fake clock starts here, not at 0, so a limit measured from 0 instead of from the call's
#: start is caught.
START = 1000.0


def _clock(*values: float) -> Callable[[], float]:
    """A clock that reads `values` (offsets from `START`) in turn, then keeps reading the last.
    Only the test's own thread moves it on: the watchdog sees the current value however often it
    reads."""
    it: Iterator[float] = iter(values)
    last = [START + values[0]]
    first = [True]
    test_thread = threading.current_thread()

    def now() -> float:
        if threading.current_thread() is test_thread:
            last[0] = START + (values[0] if first[0] else next(it, last[0] - START))
            if first[0]:
                first[0] = False
                next(it)
        return last[0]

    return now


def _jump() -> Callable[[], float]:
    """A clock that reads `START` once (the call's start), then 100 s later from any thread: past
    every limit."""
    calls = [0]

    def now() -> float:
        calls[0] += 1
        return START if calls[0] == 1 else START + 100.0

    return now


class _Settable:
    """A clock the test sets by hand, read the same from every thread."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


def _wake(watchdog: hang_guard.Watchdog) -> None:
    """Make a waiting watchdog look at its clock again now."""
    with watchdog._cond:
        watchdog._cond.notify()


#: How long a test gives the watchdog thread to act (or to wrongly act) on a wake.
_GRACE = 0.2


class _Exit:
    """Stands in for `os._exit`: records the status, and lets the test wait for it."""

    def __init__(self) -> None:
        self.codes: list[int] = []
        self.called = threading.Event()

    def __call__(self, code: int) -> None:
        self.codes.append(code)
        self.called.set()


def _guard(
    tmp_path: Path,
    durations: dict[str, float],
    environ: dict[str, str],
    clock: Callable[[], float],
    exit: Any = None,
) -> HangGuard:
    return HangGuard(
        durations,
        environ=environ,
        log=tmp_path / "guard.jsonl",
        stacks=tmp_path / "stacks",
        exit=exit or _Exit(),
        clock=clock,
    )


def _log(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "guard.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(MUTANT, MUTANT), ("stats", None), ("fail", None), ("", None), ("list_all_tests", None)],
)
def test_only_a_mutant_run_counts_as_one(value: str, expected: str | None) -> None:
    # mutmut's own runs (the stats run, the forced-fail run, the clean run) set other names.
    assert mutant_under_test({"MUTANT_UNDER_TEST": value}) == expected
    assert mutant_under_test({}) is None


def test_a_limit_is_the_floor_plus_five_times_the_clean_duration() -> None:
    assert limit_secs(0.0) == 45.0
    assert limit_secs(2.0) == 55.0
    assert limit_secs(6.62) == pytest.approx(78.1)


def test_the_floor_clears_the_products_own_load_wait_with_room_to_spare() -> None:
    # `--jobs auto` may wait this long for the load average, and a mutant can send any pool test
    # into that wait without hanging it; the guard must not call such a test hung.
    from gdmutant.engine import loop

    assert hang_guard.FLOOR_SECS >= loop._LOAD_THROTTLE_MAX_WAIT_SECS * 1.5


def test_the_floor_is_above_the_bound_the_suites_own_minute_long_commands_assert() -> None:
    # tests/test_bounded_output.py asserts each such command was stopped within 30 s.
    assert hang_guard.FLOOR_SECS > 30


@pytest.mark.parametrize(("value", "on"), [(None, True), ("1", True), ("", True), ("0", False)])
def test_the_guard_has_an_off_switch(tmp_path: Path, value: str | None, on: bool) -> None:
    environ = {"MUTANT_UNDER_TEST": MUTANT}
    if value is not None:
        environ[hang_guard.SWITCH] = value
    assert hang_guard.SWITCH == "GDMUTANT_HANG_GUARD"
    assert _guard(tmp_path, {"t": 0.1}, environ, _jump()).active() is on


def test_the_stats_are_looked_for_beside_the_copied_tests_and_in_the_working_directory() -> None:
    tests = Path(hang_guard.__file__).resolve().parent
    assert hang_guard.stats_candidates() == (
        tests.parent / "mutmut-stats.json",
        Path.cwd() / "mutmut-stats.json",
    )


def test_clean_durations_are_read_from_mutmuts_stats(tmp_path: Path) -> None:
    stats = tmp_path / "mutmut-stats.json"
    stats.write_text(json.dumps({"duration_by_test": {"tests/t.py::a": 1.5}}), encoding="utf-8")
    assert clean_durations(stats) == {"tests/t.py::a": 1.5}


@pytest.mark.parametrize("text", [None, "{not json", "[]", '{"duration_by_test": 3}', "{}"])
def test_stats_that_cannot_be_read_give_no_durations(tmp_path: Path, text: str | None) -> None:
    stats = tmp_path / "mutmut-stats.json"
    if text is not None:
        stats.write_text(text, encoding="utf-8")
    assert clean_durations(stats) == {}


def test_outside_a_mutant_run_the_guard_times_nothing_and_logs_nothing(tmp_path: Path) -> None:
    exit = _Exit()
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": "stats"}, _jump(), exit)
    with guard.watching("t"):
        pass
    guard.finish()
    assert not guard.active()
    assert exit.codes == []
    assert _log(tmp_path) == []


def test_with_no_durations_the_guard_is_off_even_for_a_mutant(tmp_path: Path) -> None:
    guard = _guard(tmp_path, {}, {"MUTANT_UNDER_TEST": MUTANT}, _clock(0.0))
    assert not guard.active()


def test_a_test_with_no_clean_duration_is_left_to_mutmuts_own_limit(tmp_path: Path) -> None:
    exit = _Exit()
    guard = _guard(tmp_path, {"other": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, _jump(), exit)
    with guard.watching("new"):
        assert not exit.called.wait(_GRACE)  # every reading after the first is past any limit
    guard.finish()
    assert exit.codes == []
    assert _log(tmp_path) == [
        {"mutant": MUTANT, "pass": None, "stopped": None, "closest": None, "failed": None}
    ]


def test_a_call_past_its_limit_ends_the_run_as_a_mutmut_timeout(tmp_path: Path) -> None:
    exit = _Exit()
    # Every reading after the call's start, the watchdog's too, is long past the 45.5 s limit.
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, _jump(), exit)
    with guard.watching("t"):
        assert exit.called.wait(10), "the guard never fired"
    assert exit.codes == [TIMEOUT_EXIT]
    (line,) = _log(tmp_path)
    assert line["mutant"] == MUTANT
    assert line["stopped"] == {"test": "t", "secs": 100.0, "clean": 0.1, "limit": 45.5}
    stacks = (tmp_path / "stacks" / f"{MUTANT}.txt").read_text(encoding="utf-8")
    assert stacks.startswith("t passed its limit of 45.5 s\n")
    assert "Thread" in stacks  # every thread's stack, for the diagnosis


def test_a_call_within_its_limit_is_logged_as_the_closest_call(tmp_path: Path) -> None:
    exit = _Exit()
    clock = _clock(0.0, 3.0, 10.0, 25.0)  # "a" takes 3 s of 45.5, "b" 15 s of 55
    guard = _guard(tmp_path, {"a": 0.1, "b": 2.0}, {"MUTANT_UNDER_TEST": MUTANT}, clock, exit)
    with guard.watching("a"):
        pass
    with guard.watching("b"):
        pass
    guard.finish()
    assert exit.codes == []
    assert _log(tmp_path) == [
        {
            "mutant": MUTANT,
            "pass": None,
            "stopped": None,
            "closest": {"test": "b", "secs": 15.0, "clean": 2.0, "limit": 55.0},
            "failed": None,
        }
    ]


def test_a_log_that_cannot_be_written_never_fails_the_test(tmp_path: Path) -> None:
    exit = _Exit()
    guard = HangGuard(
        {"t": 0.1},
        environ={"MUTANT_UNDER_TEST": MUTANT},
        log=tmp_path / "missing" / "guard.jsonl",
        stacks=tmp_path / "missing" / "stacks",
        exit=exit,
        clock=_jump(),
    )
    with guard.watching("t"):
        assert exit.called.wait(10)
    guard.finish()
    assert exit.codes == [TIMEOUT_EXIT]  # the verdict still stands


def test_a_forked_run_gets_a_watchdog_thread_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # mutmut forks every mutant's run from one process; a thread does not survive a fork.
    started: list[int] = []

    class Recording(threading.Thread):
        def start(self) -> None:
            started.append(1)  # never runs: only how many were started matters here

    pid = [100]
    monkeypatch.setattr(hang_guard, "_Thread", Recording)
    monkeypatch.setattr(hang_guard, "_getpid", lambda: pid[0])
    watchdog = hang_guard.Watchdog(lambda watch: None)
    watch = hang_guard.Watch("t", 0.1, 45.5, START)
    watchdog.arm(watch)
    watchdog.arm(watch)
    assert started == [1]
    pid[0] = 101
    watchdog.arm(watch)
    assert started == [1, 1]


def test_a_call_just_inside_its_limit_is_not_stopped(tmp_path: Path) -> None:
    exit = _Exit()
    clock = _Settable()
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, clock, exit)
    with guard.watching("t"):
        clock.now = START + 44.0  # 44 s into a 45.5 s limit
        _wake(guard._watchdog)
        assert not exit.called.wait(_GRACE)
    assert exit.codes == []


def test_a_disarmed_watch_never_fires() -> None:
    fired = threading.Event()
    clock = _Settable()
    watchdog = hang_guard.Watchdog(lambda watch: fired.set(), clock)
    watchdog.arm(hang_guard.Watch("t", 0.1, 45.5, START))
    watchdog.disarm()
    clock.now = START + 100.0  # past the limit the watch had
    _wake(watchdog)
    assert not fired.wait(_GRACE)


def test_a_call_that_ended_never_fires_later(tmp_path: Path) -> None:
    exit = _Exit()
    clock = _Settable()
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, clock, exit)
    with guard.watching("t"):
        clock.now = START + 1.0
    clock.now = START + 100.0  # the next test's time, past the limit the ended call had
    _wake(guard._watchdog)
    assert not exit.called.wait(_GRACE)
    assert exit.codes == []


def test_the_stats_are_looked_for_beside_tests_then_in_the_working_directory(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "a" / "s.json", tmp_path / "b" / "s.json"
    assert find_stats((first, second)) is None
    second.parent.mkdir()
    second.write_text("{}", encoding="utf-8")
    assert find_stats((first, second)) == second
    first.parent.mkdir()
    first.write_text("{}", encoding="utf-8")
    assert find_stats((first, second)) == first


def test_loading_reads_the_stats_keeps_the_log_beside_them_and_skips_an_unchanged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = tmp_path / "mutmut-stats.json"
    stats.write_text(json.dumps({"duration_by_test": {"t": 0.1}}), encoding="utf-8")
    exit = _Exit()
    guard = HangGuard({}, environ={"MUTANT_UNDER_TEST": MUTANT}, exit=exit, clock=_jump())
    assert not guard.active()
    guard.load(stats)
    assert guard.active()
    reads: list[Path] = []
    monkeypatch.setattr(hang_guard, "clean_durations", lambda path: reads.append(path) or {})
    guard.load(stats)
    assert reads == []  # unchanged since it was read
    with guard.watching("t"):
        assert exit.called.wait(10)
    (text,) = (tmp_path / "mutmut-hang-guard.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(text)["stopped"]["test"] == "t"
    assert (tmp_path / "mutmut-hang-guard" / f"{MUTANT}.txt").is_file()
    guard.load(None)
    assert not guard.active()


def test_a_call_that_fails_is_not_the_closest_call(tmp_path: Path) -> None:
    # The margin is about passing tests: a failed call already makes the mutant a kill.
    exit = _Exit()
    clock = _clock(0.0, 3.0, 10.0, 50.0)  # "a" passes in 3 s of 45.5; "b" fails after 40 s of 55
    guard = _guard(tmp_path, {"a": 0.1, "b": 2.0}, {"MUTANT_UNDER_TEST": MUTANT}, clock, exit)
    with guard.watching("a"):
        pass
    with pytest.raises(AssertionError), guard.watching("b"):
        raise AssertionError("the test failed")
    guard.finish()
    assert exit.codes == []
    (line,) = _log(tmp_path)
    assert line["closest"] == {"test": "a", "secs": 3.0, "clean": 0.1, "limit": 45.5}


@pytest.mark.parametrize(
    ("key", "nodeid"),
    [
        ("tests/t.py::a", "tests/t.py::a"),
        ("mutants/tests/t.py::a", "tests/t.py::a"),
        ("tests/t.py::a", "mutants/tests/t.py::a"),
    ],
)
def test_a_test_is_matched_to_its_clean_duration_with_or_without_the_mutants_prefix(
    tmp_path: Path, key: str, nodeid: str
) -> None:
    stats = tmp_path / "mutmut-stats.json"
    stats.write_text(json.dumps({"duration_by_test": {key: 0.1}}), encoding="utf-8")
    exit = _Exit()
    guard = HangGuard({}, environ={"MUTANT_UNDER_TEST": MUTANT}, exit=exit, clock=_jump())
    guard.load(stats)
    with guard.watching(nodeid):
        assert exit.called.wait(10), "the test was not matched, so it was never timed"


# --- the kill witness (ADR-0024): the first test that failed in a mutant's run -------------------


@dataclass
class _Report:
    """What the guard reads of a `pytest.TestReport`."""

    nodeid: str
    when: str = "call"
    failed: bool = False
    duration: float = 0.25


def _reports(test: str, failed_when: str | None = None, duration: float = 0.25) -> list[_Report]:
    """The three reports pytest makes for one test, failing in phase `failed_when` if given."""
    return [
        _Report(test, when, failed=when == failed_when, duration=duration)
        for when in ("setup", "call", "teardown")
    ]


def _run(guard: HangGuard, *reports: _Report) -> None:
    """One pytest session of a mutant's run, as conftest.py drives the guard."""
    guard.start_session()
    for report in reports:
        guard.record(report)
    guard.finish()


def test_a_run_that_fails_at_its_second_test_names_that_test(tmp_path: Path) -> None:
    environ = {"MUTANT_UNDER_TEST": MUTANT, PASS_ENV: "cold"}
    guard = _guard(tmp_path, {"t": 0.1}, environ, _clock(0.0))
    _run(guard, *_reports("tests/t.py::a"), *_reports("tests/t.py::b", "call", 0.41))
    (line,) = _log(tmp_path)
    assert line["pass"] == "cold"
    assert line["failed"] == {"test": "tests/t.py::b", "when": "call", "secs": 0.41}


def test_a_run_where_nothing_fails_names_no_test(tmp_path: Path) -> None:
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, _clock(0.0))
    _run(guard, *_reports("tests/t.py::a"), *_reports("tests/t.py::b"))
    (line,) = _log(tmp_path)
    assert line["failed"] is None
    assert line["pass"] is None  # no pass tag outside the sweep's shard step


def test_only_the_first_failure_is_kept_whatever_its_phase(tmp_path: Path) -> None:
    # A failing setup is the run's first failure, and a later teardown failure does not replace it.
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, _clock(0.0))
    first = _Report("mutants/tests/t.py::a", "setup", failed=True, duration=0.0004)
    _run(guard, first, _Report("tests/t.py::a", "teardown", failed=True))
    (line,) = _log(tmp_path)
    # The `mutants/` prefix goes, as for the clean durations, so the witness is a test's own ID.
    assert line["failed"] == {"test": "tests/t.py::a", "when": "setup", "secs": 0.0}


@pytest.mark.parametrize("earlier", ["fail", "stats", "", MUTANT])
def test_a_failure_in_an_earlier_session_is_not_a_later_runs_witness(
    tmp_path: Path, earlier: str
) -> None:
    # mutmut forks every mutant's run from its main process, after its forced-fail session ("fail")
    # in which every test fails. Nothing from an earlier session, even another mutant's, carries.
    environ = {"MUTANT_UNDER_TEST": earlier}
    guard = _guard(tmp_path, {"t": 0.1}, environ, _clock(0.0))
    guard.start_session()
    guard.record(_Report("tests/t.py::forced", failed=True))
    environ["MUTANT_UNDER_TEST"] = MUTANT
    _run(guard, *_reports("tests/t.py::a"))
    assert _log(tmp_path)[-1] == {
        "mutant": MUTANT,
        "pass": None,
        "stopped": None,
        "closest": None,
        "failed": None,
    }


def test_outside_a_mutant_run_a_failure_is_never_recorded(tmp_path: Path) -> None:
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": "fail"}, _clock(0.0))
    guard.start_session()
    guard.record(_Report("tests/t.py::a", failed=True))
    assert guard._failed is None


def test_a_new_session_also_forgets_the_closest_call(tmp_path: Path) -> None:
    clock = _clock(0.0, 3.0, 10.0)
    guard = _guard(tmp_path, {"a": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, clock)
    with guard.watching("a"):
        pass
    guard.start_session()
    guard.finish()
    assert _log(tmp_path)[-1]["closest"] is None


class _Spy:
    def __init__(self, calls: list[str], name: str) -> None:
        self._calls = calls
        self._name = name

    def __getattr__(self, attr: str) -> Callable[..., None]:
        return lambda *args, **kwargs: self._calls.append(f"{self._name}.{attr}")


def test_the_suite_resets_the_guard_before_loading_it_and_hands_it_every_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The wiring in conftest.py. Its end-to-end proof is the sweep's merge job, which fails when
    # kills named no witness at all (`scripts/mutmut_shards.py guard`).
    import conftest

    calls: list[str] = []
    monkeypatch.setattr(conftest, "GUARD", _Spy(calls, "guard"))
    monkeypatch.setattr(conftest, "COUNTER", _Spy(calls, "counter"))
    monkeypatch.setattr(conftest, "quiet_git", lambda environ: None)
    conftest.pytest_sessionstart(None)  # type: ignore[arg-type]
    assert [c for c in calls if c.startswith("guard.")] == ["guard.start_session", "guard.load"]
    calls.clear()
    conftest.pytest_runtest_logreport(_Report("tests/t.py::a"))  # type: ignore[arg-type]
    assert calls == ["guard.record"]
