"""A per-test time limit for gdmutant's own mutmut sweep, so a hung mutant costs seconds, not
minutes.

mutmut gives each mutant one wall-clock limit for all its tests together: ``(the covering tests'
clean seconds + timeout_constant) * timeout_multiplier``, which is 15 times their total by default.
A function that 198 tests reach gets a limit of about 11 minutes, so one mutant that sends a single
test into an endless loop holds a worker for all of it. This module sets a limit on each test call
instead, sized from that test's own clean duration, and ends the run with mutmut's timeout status
when one is passed. See `docs/decisions/0023-a-per-test-hang-guard-for-the-self-sweep.md` for the
sizing and why it cannot turn a surviving mutant into a detected one.

It acts only inside mutmut's run of one mutant (``MUTANT_UNDER_TEST`` names a mutant), never in a
normal run, the stats run or mutmut's forced-fail run, and not when ``GDMUTANT_HANG_GUARD=0``.
Anything it cannot work out (no clean duration for a test, no stats file) leaves that test to
mutmut's own limit. Only the test call is timed: a fixture's setup or teardown that hangs still
waits out mutmut's limit.

Each run's line also names the first test that failed, in any phase, which under pytest's ``-x`` is
the test that killed the mutant: its kill witness (ADR-0024,
`docs/decisions/0024-kill-witnesses-for-the-self-sweep.md`). The line carries the sweep pass the
run belongs to, from `PASS_ENV`. Nothing reads the witness to decide a verdict yet.
"""

from __future__ import annotations

import faulthandler
import json
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The fixed part of each test's limit, in seconds: clear of the longest wait the product itself
#: makes, `--jobs auto`'s 30 s load throttle (`loop._LOAD_THROTTLE_MAX_WAIT_SECS`), which a mutant
#: can send a test into without hanging it. The suite's own minute-long commands assert they were
#: stopped within 30 s, so a mutant that removes the stop fails that assertion instead of passing
#: slowly. `tests/test_hang_guard.py` pins the margin.
FLOOR_SECS = 45.0
#: The part of each test's limit that grows with the test: this many times its clean duration.
FACTOR = 5.0
#: The exit status mutmut records as a timeout (``mutmut.stats.status_by_exit_code``).
TIMEOUT_EXIT = 36
#: Set to "0" to switch the guard off, as the merge job's re-test of a lost survivor does, so a
#: guard timeout is confirmed under mutmut's own limit, not by the same guard again.
SWITCH = "GDMUTANT_HANG_GUARD"
#: Set by the sweep's shard step to the pass a mutant's run belongs to (``cold``, the only pass for
#: now), and logged as the line's ``pass``. ADR-0024 planned a witness pass with its own tag; its
#: step 3 measurement stopped it, so it was not built.
PASS_ENV = "GDMUTANT_SWEEP_PASS"
#: Every mutant mutmut runs has this in its name; its own non-mutant runs ("stats", "fail", "")
#: do not.
_MUTANT_MARK = "__mutmut_"

#: mutmut's stats file (each test's clean duration), in its generated tree only: next to the copied
#: `tests/` folder, which is also the working directory mutmut runs every test from. A normal run
#: finds neither, and the guard stays off.
STATS_NAME = "mutmut-stats.json"
#: One line per mutant run, next to the stats: the test the guard stopped, if any, the passing test
#: that came closest to its limit, and the first test that failed.
LOG_NAME = "mutmut-hang-guard.jsonl"
#: The thread stacks at the moment the guard stopped a run, one file per mutant, next to the stats.
STACKS_NAME = "mutmut-hang-guard"


def stats_candidates() -> tuple[Path, ...]:
    """Where mutmut's stats file can be, most specific first."""
    return (Path(__file__).resolve().parents[1] / STATS_NAME, Path.cwd() / STATS_NAME)


def find_stats(candidates: tuple[Path, ...]) -> Path | None:
    """The first of `candidates` that is a file, or ``None``."""
    return next((path for path in candidates if path.is_file()), None)


# Taken now, while nothing is patched: a test may replace any of these while its call runs.
_Thread = threading.Thread
_Condition = threading.Condition
_monotonic = time.monotonic
_getpid = os.getpid
_exit = os._exit


def mutant_under_test(environ: Mapping[str, str]) -> str | None:
    """The mutant mutmut is running, or ``None`` outside a mutant's run."""
    name = environ.get("MUTANT_UNDER_TEST", "")
    return name if _MUTANT_MARK in name else None


def limit_secs(clean_secs: float) -> float:
    """A test's limit: the floor plus `FACTOR` times its clean duration."""
    return FLOOR_SECS + FACTOR * clean_secs


def _test_id(nodeid: str) -> str:
    """A test's ID without a leading ``mutants/``. mutmut keys its clean durations by the node ID
    pytest reports from inside ``mutants/`` (``tests/...``, as ``--rootdir=.`` there makes it), and
    strips that prefix itself only where it records which tests reach a function. Stripping it on
    both sides keeps the two matched should the root ever move up a folder."""
    return nodeid.removeprefix("mutants/")


def clean_durations(stats: Path) -> dict[str, float]:
    """Each test's clean call duration from mutmut's stats file, or nothing if it cannot be read."""
    try:
        durations = json.loads(stats.read_text(encoding="utf-8"))["duration_by_test"]
        return {_test_id(str(test)): float(secs) for test, secs in durations.items()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


@dataclass(frozen=True)
class Watch:
    """One test call being timed."""

    test: str
    clean_secs: float
    limit_secs: float
    started: float


class Watchdog:
    """One daemon thread that calls `fire` with the watched test once its limit has passed.

    The thread and its lock are made in the process that first arms it: mutmut forks each mutant's
    run from a process that imported this module, and neither a thread nor a lock's state belongs
    to a fork."""

    def __init__(self, fire: Callable[[Watch], None], clock: Callable[[], float] = _monotonic):
        self._fire = fire
        self._clock = clock
        self._pid: int | None = None
        self._cond = _Condition()
        self._watch: Watch | None = None

    def arm(self, watch: Watch) -> None:
        if self._pid != _getpid():
            self._pid = _getpid()
            self._cond = _Condition()
            self._watch = None
            _Thread(target=self._run, name="gdmutant-hang-guard", daemon=True).start()
        with self._cond:
            self._watch = watch
            self._cond.notify()

    def disarm(self) -> None:
        with self._cond:
            self._watch = None
            self._cond.notify()

    def _run(self) -> None:
        cond = self._cond
        with cond:
            while True:
                watch = self._watch
                if watch is None:
                    cond.wait()
                    continue
                left = watch.started + watch.limit_secs - self._clock()
                if left > 0:
                    cond.wait(left)
                    continue
                self._watch = None
                self._fire(watch)


class HangGuard:
    """The guard the suite's ``conftest.py`` drives: a limit on each test call of a mutant's run."""

    def __init__(
        self,
        durations: Mapping[str, float],
        environ: Mapping[str, str] = os.environ,
        log: Path = Path(LOG_NAME),
        stacks: Path = Path(STACKS_NAME),
        exit: Callable[[int], Any] = _exit,
        clock: Callable[[], float] = _monotonic,
    ) -> None:
        self._durations = durations
        self._environ = environ
        self._log = log
        self._stacks = stacks
        self._exit = exit
        self._clock = clock
        self._watchdog = Watchdog(self._stop, clock)
        self._loaded: tuple[Path, int] | None = None
        #: The passing test that came closest to its limit, as ``(share of limit, record)``.
        self._closest: tuple[float, dict[str, Any]] | None = None
        #: The first report of this session that failed, while a mutant was active: the witness.
        self._failed: dict[str, Any] | None = None

    def start_session(self) -> None:
        """Forget what an earlier session in this process saw. mutmut forks every mutant's run from
        its main process, which has already run the forced-fail session, so without this a fork
        could inherit that session's failing test as its own witness."""
        self._closest = None
        self._failed = None

    def record(self, report: Any) -> None:
        """Keep the first failed report (setup, call or teardown) of a mutant's run. With ``-x``
        the session stops there, so it names the test that killed the mutant."""
        if self._failed is not None or not report.failed:
            return
        if mutant_under_test(self._environ) is None:
            return
        self._failed = {
            "test": _test_id(report.nodeid),
            "when": report.when,
            "secs": round(float(report.duration), 3),
        }

    def load(self, stats: Path | None) -> None:
        """Read the clean durations from `stats` (none for ``None``) and keep the log beside it.
        A file already read, unchanged since, is not read again: under mutmut every mutant's run
        is forked from a process that read it once."""
        try:
            key = (stats, stats.stat().st_mtime_ns) if stats is not None else None
        except OSError:
            key = None
        if key == self._loaded:
            return
        self._loaded = key
        self._durations = clean_durations(stats) if stats is not None and key else {}
        if stats is not None:
            self._log = stats.with_name(LOG_NAME)
            self._stacks = stats.with_name(STACKS_NAME)

    def active(self) -> bool:
        return (
            bool(self._durations)
            and mutant_under_test(self._environ) is not None
            and self._environ.get(SWITCH) != "0"
        )

    @contextmanager
    def watching(self, test: str) -> Iterator[None]:
        """Time one test call against its limit; a call that passes it ends the run as a timeout."""
        clean = self._durations.get(_test_id(test)) if self.active() else None
        if clean is None:
            yield
            return
        watch = Watch(test, clean, limit_secs(clean), self._clock())
        self._watchdog.arm(watch)
        try:
            yield
        finally:
            self._watchdog.disarm()
        # Reached only when the call returned: a failed call re-raises out of the `finally` above,
        # so only passing calls are recorded, and the margin that matters is how close one came.
        secs = self._clock() - watch.started
        share = secs / watch.limit_secs
        if self._closest is None or share > self._closest[0]:
            self._closest = (share, _record(watch, secs))

    def finish(self) -> None:
        """Log the run's closest passing call, once the session is over."""
        if self.active():
            self._write(stopped=None)

    def _stop(self, watch: Watch) -> None:
        mutant = mutant_under_test(self._environ) or ""
        try:
            self._stacks.mkdir(exist_ok=True)
            with open(self._stacks / f"{mutant}.txt", "w", encoding="utf-8") as out:
                out.write(f"{watch.test} passed its limit of {watch.limit_secs:.1f} s\n")
                out.flush()
                faulthandler.dump_traceback(out, all_threads=True)
        except OSError:
            pass
        self._write(stopped=_record(watch, self._clock() - watch.started))
        self._exit(TIMEOUT_EXIT)

    def _write(self, stopped: dict[str, Any] | None) -> None:
        line = {
            "mutant": mutant_under_test(self._environ),
            "pass": self._environ.get(PASS_ENV) or None,
            "stopped": stopped,
            "closest": self._closest[1] if self._closest else None,
            "failed": self._failed,
        }
        try:
            # One short append per run: whole on POSIX even with mutmut's workers writing at once.
            with open(self._log, "a", encoding="utf-8") as out:
                out.write(json.dumps(line) + "\n")
        except OSError:
            pass


def _record(watch: Watch, secs: float) -> dict[str, Any]:
    return {
        "test": watch.test,
        "secs": round(secs, 3),
        "clean": round(watch.clean_secs, 3),
        "limit": round(watch.limit_secs, 3),
    }


#: The suite's one guard. `conftest.py` loads it at the start of every session, which under mutmut
#: includes the collection run in the process every mutant's run is forked from.
GUARD = HangGuard({})
