"""The per-test time limit on gdmutant's own mutmut sweep (`tests/hang_guard.py`, ADR-0023)."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import hang_guard
import pytest
from hang_guard import (
    TIMEOUT_EXIT,
    HangGuard,
    clean_durations,
    find_stats,
    limit_secs,
    mutant_under_test,
)

MUTANT = "gdmutant.engine.loop.x__run_pool__mutmut_7"


def _clock(*values: float) -> Callable[[], float]:
    """A clock that reads `values` in turn, then keeps reading the last one. Only the test's own
    thread moves it on: the watchdog's readings see the current value, however many it takes."""
    it: Iterator[float] = iter(values)
    last = [values[0]]
    first = [True]
    test_thread = threading.current_thread()

    def now() -> float:
        if threading.current_thread() is test_thread:
            last[0] = values[0] if first[0] else next(it, last[0])
            if first[0]:
                first[0] = False
                next(it)
        return last[0]

    return now


def _jump() -> Callable[[], float]:
    """A clock that reads 0 once (the call's start), then 100 from any thread: past every limit."""
    calls = [0]

    def now() -> float:
        calls[0] += 1
        return 0.0 if calls[0] == 1 else 100.0

    return now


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
    assert limit_secs(0.0) == 30.0
    assert limit_secs(2.0) == 40.0
    assert limit_secs(6.62) == pytest.approx(63.1)


def test_the_floor_is_above_every_bound_the_suites_own_waits_assert() -> None:
    # A test whose command sleeps a minute asserts it was stopped within 30 s
    # (tests/test_bounded_output.py), so a passing test never needs longer than the floor gives.
    assert hang_guard.FLOOR_SECS >= 30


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
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": "stats"}, _clock(0.0, 1e9), exit)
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
    guard = _guard(tmp_path, {"other": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, _clock(0.0, 1e9), exit)
    with guard.watching("new"):
        pass
    guard.finish()
    assert exit.codes == []
    assert _log(tmp_path) == [{"mutant": MUTANT, "stopped": None, "closest": None}]


def test_a_call_past_its_limit_ends_the_run_as_a_mutmut_timeout(tmp_path: Path) -> None:
    exit = _Exit()
    # Starts at 0; every later reading, the watchdog's too, is long past the 30.5 s limit.
    guard = _guard(tmp_path, {"t": 0.1}, {"MUTANT_UNDER_TEST": MUTANT}, _jump(), exit)
    with guard.watching("t"):
        assert exit.called.wait(10), "the guard never fired"
    assert exit.codes == [TIMEOUT_EXIT]
    (line,) = _log(tmp_path)
    assert line["mutant"] == MUTANT
    assert line["stopped"] == {"test": "t", "secs": 100.0, "clean": 0.1, "limit": 30.5}
    stacks = (tmp_path / "stacks" / f"{MUTANT}.txt").read_text(encoding="utf-8")
    assert stacks.startswith("t passed its limit of 30.5 s\n")
    assert "Thread" in stacks  # every thread's stack, for the diagnosis


def test_a_call_within_its_limit_is_logged_as_the_closest_call(tmp_path: Path) -> None:
    exit = _Exit()
    clock = _clock(0.0, 3.0, 10.0, 25.0)  # "a" takes 3 s of 30.5, "b" 15 s of 40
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
            "stopped": None,
            "closest": {"test": "b", "secs": 15.0, "clean": 2.0, "limit": 40.0},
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
    watch = hang_guard.Watch("t", 0.1, 30.5, 0.0)
    watchdog.arm(watch)
    watchdog.arm(watch)
    assert started == [1]
    pid[0] = 101
    watchdog.arm(watch)
    assert started == [1, 1]


def test_a_disarmed_watch_never_fires(tmp_path: Path) -> None:
    fired: list[str] = []
    ticks = iter([0.0])
    watchdog = hang_guard.Watchdog(lambda watch: fired.append(watch.test), lambda: next(ticks, 0.0))
    watchdog.arm(hang_guard.Watch("t", 0.1, 3600.0, 0.0))
    watchdog.disarm()
    assert fired == []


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


def test_a_normal_run_finds_no_stats_so_the_guard_stays_off() -> None:
    # Neither beside `tests/` nor in the working directory outside mutmut's generated tree.
    assert find_stats(hang_guard.stats_candidates()) is None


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
