"""Count the processes the test suite starts, and the gdmutant runs the live suite makes.

This is the counting half of the work-count guards: the suite's launch ratchet, checked at the end
of every session by `conftest.py` against the numbers in `tests/test_speed_budget.py`, and the live
suite's gdmutant runs, checked at the end of its session in `tests/test_selftest_live.py`. A suite
that does more work shows it as more processes, and a count does not jitter the way a timed run
does, so a slowdown that comes from doing more work fails a check instead of waiting for someone to
notice a slower CI step.

Only the processes this pytest process starts itself are counted: its direct children. A child's
own children (the `git` a `python` child runs, the Godot a gdmutant CLI child runs) are not seen,
so work that moves from a test into a child it starts lowers the count without lowering the cost.
That is why gdmutant CLI children have a count of their own: turning one into an in-process call
removes a launch, and the work it did is judged on its own line.

Counting uses a Python audit hook (`sys.addaudithook`), not a patched `subprocess.Popen`. A test
that swaps `subprocess.Popen` or `subprocess.run` for a fake starts no process and is rightly not
counted, and no test can undo the hook by restoring what it patched.

Launches made while no test runs (collection, import-time probes), launches made while building
a shared template (`template_cache.py`) and the one ``git status`` whose answer `conftest.py` reuses
outside any repository are booked apart, as work done once per process, each under a label. Under
pytest-xdist each worker does again the part of that work its own tests need, while the per-test
counts only add up, so the two are combined differently (`tests/test_speed_budget.py`). The
workers themselves, which the controller starts, are not counted at all.

The state lives here, not in `conftest.py` or a test module, for the reason `template_cache.py`
gives: mutmut runs several pytest sessions in one process and pytest imports `conftest.py` again
for each. This module is imported by its bare name, so the process has one counter and one hook,
and `start_session` clears the counter for each new session.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
import threading
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

#: The audit events that mean this process just started another one. `subprocess.Popen` is raised
#: by `run`, `call`, `check_output` and asyncio's subprocesses alike; `os.system` does not go
#: through `Popen`, so it has its own event.
LAUNCH_EVENTS = frozenset({"subprocess.Popen", "os.system"})

#: The ``-c`` script pytest-xdist's workers start with (execnet's ``popen_bootstrapline``;
#: `tests/test_speed_budget.py` pins it to execnet's own). The controller starts one per worker,
#: so how many it starts is the ``--numprocesses`` asked for, not work the suite does.
XDIST_WORKER_BOOTSTRAP = "import sys;exec(eval(sys.stdin.readline()))"

#: Where a launch made while no test is running is booked: collection, or a hook between tests.
OUTSIDE = "<outside any test>"

#: The test files that need a real Godot or a GdUnit4 checkout and skip without one. What they
#: start depends on the machine, so the suite's ratchet never counts them; the live suite has its
#: own guard, on gdmutant runs, in `tests/test_selftest_live.py`. `tests/test_speed_budget.py`
#: pins this to the files `poodle.toml` leaves out of a mutation run.
ENV_GATED = frozenset(
    {
        "test_selftest_live.py",
        "test_selftest_parallel_determinism.py",
        "test_dogfood_gdunit4.py",
    }
)


def _words(argv: Iterable[Any]) -> list[str]:
    return [os.fsdecode(w) if isinstance(w, bytes | os.PathLike) else str(w) for w in argv]


def program(argv: Sequence[str]) -> str:
    """The program a command line starts, by its file name alone (``C:\\x\\git.exe`` -> ``git``)."""
    if not argv:
        return "?"
    name = re.split(r"[\\/]", argv[0])[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def is_xdist_worker(argv: Sequence[Any]) -> bool:
    """Whether a command line starts a pytest-xdist worker: ``python -c XDIST_WORKER_BOOTSTRAP``."""
    words = _words(argv)
    return any(
        flag == "-c" and script == XDIST_WORKER_BOOTSTRAP
        for flag, script in zip(words, words[1:], strict=False)
    )


def is_gdmutant(argv: Sequence[Any]) -> bool:
    """Whether a command line runs gdmutant itself: ``python -m gdmutant...`` or the installed
    ``gdmutant`` script."""
    words = _words(argv)
    if any(
        flag == "-m" and module.split(".")[0] == "gdmutant"
        for flag, module in zip(words, words[1:], strict=False)
    ):
        return True
    return program(words) == "gdmutant"


class LaunchCounter:
    """Processes started, and gdmutant runs made, booked against the test that was running."""

    def __init__(self) -> None:
        self.current = OUTSIDE
        #: Direct children each test started, gdmutant CLI children left out.
        self.launches: Counter[str] = Counter()
        #: gdmutant CLI children each test started.
        self.gdmutant_children: Counter[str] = Counter()
        #: Launches done once per process, by what did them.
        self.once: Counter[str] = Counter()
        #: gdmutant runs each test made: CLI children and in-process engine runs (the live suite).
        self.gdmutant_runs: Counter[str] = Counter()
        #: Every launch by the program it started, for the session summary.
        self.programs: Counter[str] = Counter()
        #: Every test collection produced, before any ``-k``, ``-m`` or ``--deselect`` dropped some.
        self.collected: set[str] = set()
        #: What each pytest-xdist worker counted, sent back to the controller.
        self.workers: list[dict[str, Any]] = []
        #: pytest-xdist workers this process started (`XDIST_WORKER_BOOTSTRAP`), never judged.
        self.xdist_workers = 0
        #: Per thread: the test `booked_to` names (``test``), and what `once_per_process` is
        #: booking (``once``), if any. Both per thread, so one thread's block never books another
        #: thread's launches.
        self._booked = threading.local()
        #: Held while a count changes, so two threads launching at once cannot lose one.
        self._lock = threading.Lock()

    def test(self) -> str:
        """The test what this thread starts now is booked against: the one `booked_to` named on
        this thread, else the test that is running."""
        return getattr(self._booked, "test", None) or self.current

    @contextmanager
    def booked_to(self, test: str) -> Iterator[None]:
        """Book what this thread starts inside the block against `test`, whatever test is running.

        The live suite runs some tests on worker threads before their turn, so their Godot runs
        overlap (`tests/test_selftest_live.py`); what each one starts is still that test's."""
        outer = getattr(self._booked, "test", None)
        self._booked.test = test
        try:
            yield
        finally:
            self._booked.test = outer

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        """The audit hook. Every audit event in the process comes through here, so the common
        case, an event that is not a launch, costs one set lookup."""
        if event not in LAUNCH_EVENTS:
            return
        try:
            argv = _argv(args) if event == "subprocess.Popen" else _split(args[0] if args else "")
        except Exception:  # an audit hook that raises stops the launch itself, so never raise
            argv = []
        with self._lock:
            self._book(program(argv), argv)

    def _book(self, name: str, argv: list[str]) -> None:
        if is_xdist_worker(argv):
            self.xdist_workers += 1
            return
        self.programs[name] += 1
        if name == "uname":
            # The `platform` module runs `uname` itself, at most once per process, and caches the
            # answer; on POSIX only. It is the stdlib's work, not the suite's, and it showed up in
            # a serial run's count but in no pytest-xdist worker's (on CI, ubuntu-24.04), so
            # whether it is counted is not the suite's to decide. It is shown, never judged.
            return
        test = self.test()
        once = getattr(self._booked, "once", None)
        if once is not None or test == OUTSIDE:
            self.once[once or OUTSIDE] += 1
        elif is_gdmutant(argv):
            self.gdmutant_children[test] += 1
            self.gdmutant_runs[test] += 1
        else:
            self.launches[test] += 1

    @contextmanager
    def once_per_process(self, what: str) -> Iterator[None]:
        """Book the launches made inside this block as work done once per process."""
        outer = getattr(self._booked, "once", None)
        self._booked.once = what
        try:
            yield
        finally:
            self._booked.once = outer

    def count_gdmutant_run(self) -> None:
        """Book one in-process gdmutant run (an engine call, which starts no gdmutant process)."""
        with self._lock:
            self.gdmutant_runs[self.test()] += 1

    def start_session(self) -> None:
        self.__init__()  # type: ignore[misc]

    def snapshot(self, narrowed: str | None) -> dict[str, Any]:
        """This process's counts, as plain data a pytest-xdist worker can send to the controller.
        The env-gated files are left out here, once."""
        tests = Counter({t: n for t, n in self.launches.items() if node_file(t) not in ENV_GATED})
        cli = Counter(
            {t: n for t, n in self.gdmutant_children.items() if node_file(t) not in ENV_GATED}
        )
        return {
            "tests": sum(tests.values()),
            "gdmutant": sum(cli.values()),
            "once": sum(self.once.values()),
            "once_by": dict(self.once),
            "programs": dict(self.programs),
            "top": tests.most_common(8),
            "top_gdmutant": cli.most_common(8),
            "xdist_workers": self.xdist_workers,
            "narrowed": narrowed,
        }


def _split(command: str | bytes) -> list[str]:
    """A command-line string's words, quotes taken off. A string shlex cannot split (a ``-c``
    script with quotes of its own) still gives its program, the first word, and its other words
    split on spaces. ``os.system`` raises its audit event with the command as bytes on POSIX."""
    if isinstance(command, bytes):
        command = os.fsdecode(command)
    try:
        return [word.strip('"') for word in shlex.split(command, posix=False)]
    except ValueError:
        match = re.match(r'\s*(?:"([^"]*)"|(\S+))(.*)', command, re.DOTALL)
        if not match:
            return [command]
        return [match[1] if match[1] is not None else match[2], *match[3].split()]


def _argv(args: tuple[Any, ...]) -> list[str]:
    """The command line of a `subprocess.Popen` audit event: ``(executable, args, cwd, env)``.

    `args` is a list on POSIX, but on Windows the event is raised after `subprocess` has already
    joined the list into one command-line string, so a string is split back into its words."""
    command = args[1] if len(args) > 1 else ()
    if isinstance(command, bytes):
        command = os.fsdecode(command)
    if isinstance(command, str):
        return _split(command)
    return _words(command or ())


def node_file(nodeid: str) -> str:
    """The file name a pytest node id points into (``tests/test_x.py::test_y`` -> ``test_x.py``)."""
    return Path(nodeid.split("::")[0]).name


def mutation_copy(rootdir: Path) -> bool:
    """Whether this run is in a mutation tool's copy of the tree rather than a real checkout:
    mutmut's ``mutants/`` or one of poodle's ``.poodle-temp/run-N/`` (AGENTS.md, recurring bug
    three), neither of which holds a ``.git``. A mutant there that starts fewer processes, with
    every test still passing, would otherwise be killed by the ratchet instead of being reported as
    the survivor it is."""
    root = rootdir.resolve()
    named = root.name == "mutants" or root.parent.name == ".poodle-temp"
    return named and not (root / ".git").exists()


def narrowed(
    config: pytest.Config, collected: Iterable[str], selected: Iterable[str], tests_dir: Path
) -> str | None:
    """Why this session's own invocation ran less than the whole suite, or None when it did not.

    Only what the invocation asked for counts: a path or test id, an ``--ignore``, or tests dropped
    after collection (``-k``, ``-m``, ``--deselect``, ``--lf``, ``--sw``). A file that collects
    nothing does not narrow a run, so it cannot turn the ratchet off by itself."""
    if mutation_copy(config.rootpath):
        return "this run is in a mutation tool's copy of the tree"
    if config.getoption("collectonly", False):
        return "--collect-only runs no tests"
    if config.args_source is not pytest.Config.ArgsSource.TESTPATHS:
        whole = {tests_dir.resolve(), config.rootpath.resolve()}
        for arg in config.args:
            if "::" in arg:
                return f"the run names a test, {arg}"
            if (config.invocation_params.dir / arg).resolve() not in whole:
                return f"the run names part of the suite, {arg}"
    for option in ("ignore", "ignore_glob"):
        left_out = {Path(path).name for path in config.getoption(option, None) or ()}
        if left_out - ENV_GATED:
            return f"the run leaves out {sorted(left_out - ENV_GATED)[0]}"
    dropped = set(collected) - set(selected)
    if dropped:
        return f"{len(dropped)} collected tests were dropped (-k, -m, --deselect, --lf or --sw)"
    return None


def over_or_stale(count: int, ratchet: int, margin: int, what: str, where: str) -> str | None:
    """Why `count` breaks its `ratchet`, or None when it does not.

    Over the ratchet by any amount fails. Under it by more than `margin` fails too, because a
    ratchet left high is room for the next regression to hide in; `where` names the constant to
    lower. Under it by up to `margin` passes."""
    if count > ratchet:
        return (
            f"{what}: {count}, over the committed {ratchet} by {count - ratchet}. Something now "
            f"does more work than it did. Cut it, or, if the new work is worth its time, raise "
            f"{where} with a new log line that says why"
        )
    if count < ratchet - margin:
        return (
            f"{what}: {count}, under the committed {ratchet} by {ratchet - count}, more than the "
            f"margin of {margin}. Lower {where} to {count} with a new log line, so the saving "
            f"cannot be spent again unseen"
        )
    return None


def top(counts: Iterable[tuple[str, int]]) -> str:
    """Tests and their counts, one per line, for a failure message."""
    return "\n".join(f"  {count:5d}  {test}" for test, count in counts)


def live_group(nodeid: str) -> str:
    """Which committed number a live test's gdmutant runs count toward: ``gut`` for a test
    ``-k gut`` selects (its name says gut), ``rest`` for every other."""
    return "gut" if "gut" in nodeid.split("::")[-1].lower() else "rest"


def live_verdict(
    runs_by_test: Counter[str],
    collected: Iterable[str],
    selected: Iterable[str],
    here: str,
    addons: dict[str, bool],
    committed: dict[str, int],
    *,
    ci: bool,
    failed: bool,
) -> tuple[str, list[str]]:
    """The live suite's session-end check (`tests/test_selftest_live.py`): the line to print, and
    what is wrong, if anything.

    A group (``gut``, ``rest``) is judged only when its addon is installed and every one of its
    tests in `here` was collected and kept, whatever narrowed the run, since a short run's count is
    short. On CI the count must equal the committed number, and a session that judged no group
    fails too; elsewhere, or after a failed test, only a count over it fails."""
    kept = set(selected)
    runs: Counter[str] = Counter()
    by_test: dict[str, Counter[str]] = {"gut": Counter(), "rest": Counter()}
    for test, n in runs_by_test.items():
        if node_file(test) == here:  # another live file in the session has its own check
            runs[live_group(test)] += n
            by_test[live_group(test)][test] += n
    names = {"gut": "GUT", "rest": "GdUnit4"}
    groups = {}
    for group, name in names.items():
        tests = {t for t in collected if node_file(t) == here and live_group(t) == group}
        if addons.get(group) and tests and tests <= kept:
            groups[group] = f"the {name} addon is installed and all {len(tests)} of its tests ran"
    exact = ci and not failed
    problems = []
    if not groups and ci:
        problems.append(
            "a live session on CI checked no group: an addon is missing, or the step no longer "
            "runs every test of a group, so its gdmutant runs went unjudged"
        )
    for group, why in groups.items():
        margin = 0 if exact else committed[group]
        what = f"gdmutant runs by the {group} tests this session ({why})"
        problem = over_or_stale(runs[group], committed[group], margin, what, "RUNS_LOG")
        if problem:
            most = top(by_test[group].most_common(8))
            problems.append(f"{problem}.\nThe tests that ran gdmutant most:\n{most}")
    line = (
        f"gdmutant runs this session: {dict(runs)}; committed: {committed}; groups checked: "
        f"{', '.join(groups) or 'none'} ({'exactly' if exact else 'upper side only'})"
    )
    return line, problems


def in_ci() -> bool:
    """Whether this run is on a CI runner, which sets ``CI`` (GitHub Actions sets ``true``)."""
    return os.environ.get("CI", "").strip().lower() in ("true", "1", "yes")


COUNTER = LaunchCounter()
sys.addaudithook(COUNTER.audit)
