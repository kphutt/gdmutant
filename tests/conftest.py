"""Shared test fakes + session-wide test isolation."""

import itertools
import os
import subprocess
import sys
import tempfile
import threading
import tracemalloc
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import coverage
import pytest
from deselected_watch import DeselectedWatch, deselected_in
from hang_guard import GUARD, find_stats, stats_candidates
from launch_budget import COUNTER, OUTSIDE, narrowed
from template_cache import copy_of_template, scratch_dir, start_template_session

import gdmutant
import gdmutant.engine.loop as loop_mod
from gdmutant.adapters.gdscript import project_settings
from gdmutant.engine.runner import (
    CAPTURE_ENCODING,
    BoundedOutput,
    LineReaders,
    SuiteResult,
    _StreamTail,
)


@pytest.fixture(scope="session", autouse=True)
def _template_root(tmp_path_factory: pytest.TempPathFactory) -> None:
    start_template_session(tmp_path_factory.mktemp("templates"))


__all__ = ["copy_of_template", "start_template_session"]  # re-exported: tests import them here


#: The one folder in the working directory that tests make scratch folders in (`cwd_scratch_dir`).
CWD_SCRATCH = ".test-scratch"


@contextmanager
def cwd_scratch_dir() -> Iterator[Path]:
    """A new, empty folder on the working directory's drive, removed on exit.

    For a test that needs `os.path.relpath` from the working directory, which raises when the
    target is on another drive (a hosted Windows runner keeps the checkout on one drive and
    `tmp_path` on another). The folder is made inside `CWD_SCRATCH`, never as a direct entry of the
    working directory, and `CWD_SCRATCH` itself is kept. A pytest a test starts in the checkout
    lists every entry of the checkout while it collects, and a folder another worker is removing
    at that moment can fail that collection on Windows. A name starting with "." is in pytest's
    default `norecursedirs`, so collection never lists inside `CWD_SCRATCH`."""
    parent = Path(CWD_SCRATCH)
    parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as scratch:
        yield Path(scratch)


#: Git settings for every git the suite starts, given through git's own ``GIT_CONFIG_COUNT``
#: variables so they reach production code's git calls too. A commit can start git's background
#: upkeep, which goes on writing into the repository (``.git/objects/maintenance.lock``) after the
#: commit returns: that raced `copy_of_template` copying a fresh template, and failed a CI run.
QUIET_GIT = (("maintenance.auto", "false"), ("gc.auto", "0"))


def quiet_git(environ: Any) -> None:
    """Add `QUIET_GIT` to `environ`'s ``GIT_CONFIG_*`` settings, after any already there, unless a
    key is set there already."""
    count = int(environ.get("GIT_CONFIG_COUNT") or 0)
    have = {environ.get(f"GIT_CONFIG_KEY_{i}") for i in range(count)}
    for key, value in QUIET_GIT:
        if key not in have:
            environ[f"GIT_CONFIG_KEY_{count}"] = key
            environ[f"GIT_CONFIG_VALUE_{count}"] = value
            count += 1
    environ["GIT_CONFIG_COUNT"] = str(count)


#: The name `DeselectedWatch` is registered under, so a test can find it.
DESELECTED_WATCH = "gdmutant-deselected-watch"


def pytest_configure(config: pytest.Config) -> None:
    """Watch the tests `pyproject.toml` leaves out of the mutation sweep for gdmutant code
    (`tests/deselected_watch.py`)."""
    config.pluginmanager.register(
        DeselectedWatch(
            deselected_in(Path(__file__).resolve().parent.parent / "pyproject.toml"),
            Path(gdmutant.__file__).parent,
        ),
        DESELECTED_WATCH,
    )


def pytest_sessionstart(session: pytest.Session) -> None:
    """Start this session's launch count from zero (`tests/launch_budget.py`), and turn off git's
    background upkeep for every git started from here on (`QUIET_GIT`). Under mutmut, also load the
    hang guard's clean durations (`tests/hang_guard.py`), after it forgets any earlier session."""
    COUNTER.start_session()
    quiet_git(os.environ)
    GUARD.start_session()
    GUARD.load(find_stats(stats_candidates()))  # finds nothing outside mutmut's generated tree


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> object:
    """Book every process started during a test's setup, call and teardown against that test."""
    COUNTER.current = item.nodeid
    try:
        return (yield)
    finally:
        COUNTER.current = OUTSIDE


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> object:
    """Under mutmut's run of one mutant, end the run as a timeout once a test call runs past its
    limit (`tests/hang_guard.py`). Anywhere else this only runs the test."""
    with GUARD.watching(item.nodeid):
        return (yield)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Under mutmut's run of one mutant, note the first test that failed, the kill's witness
    (`tests/hang_guard.py`, ADR-0024). Anywhere else this does nothing."""
    GUARD.record(report)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    """Note every test collection produces, so a run that dropped some after collection (``-k``,
    ``-m``, ``--deselect``, ``--lf``) can be told from a whole one."""
    if report.passed:
        COUNTER.collected.update(n.nodeid for n in report.result if isinstance(n, pytest.Item))


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object) -> None:
    """Under pytest-xdist, take what a worker counted back to the controller."""
    counted = getattr(node, "workeroutput", {}).get("launch_budget")
    if counted is not None:
        COUNTER.workers.append(counted)


_VERDICT: list[str] = []


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """The suite's launch ratchet (`tests/test_speed_budget.py`), checked once the session is over.

    A pytest-xdist worker only sends its counts to the controller, which adds them up and judges
    the whole run. The verdict is printed on every run, and a broken ratchet fails the session."""
    GUARD.finish()  # under mutmut's run of one mutant only: its closest call, for the sweep's log
    from test_speed_budget import check_session

    selected = [item.nodeid for item in session.items]
    reason = narrowed(session.config, COUNTER.collected, selected, Path(__file__).parent)
    snapshot = COUNTER.snapshot(reason)
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["launch_budget"] = snapshot
        return
    lines, failed = check_session(session, [snapshot, *COUNTER.workers])
    _VERDICT[:] = lines
    if failed and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if _VERDICT:
        failed = any(line.startswith("FAILED") for line in _VERDICT)
        terminalreporter.write_sep("=", "launch ratchet", red=failed, green=not failed)
        for line in _VERDICT:
            terminalreporter.write_line(line)


def pytest_report_header() -> str:
    """Say, before the first test runs, which of this suite's env-gated guards are going to run at
    all: the private-vocabulary half of the public-readiness guard, and the live parallel gate.

    This is the loud half of `tests/test_public_readiness.py`'s three-state contract. That guard has
    two halves: shape rules, which name nothing and run on every machine, and a vocabulary rule,
    which needs a private word list that cannot ship with a repository meant to go public. On a CI
    runner or a fresh clone there is no list, and the vocabulary rule legitimately does not run.

    The hazard is not that it does not run. It is that a green suite then *looks* like a fully
    checked one, and somebody flips the repository public on the strength of it. pytest prints this
    line at the top of every run on every machine, so the state is on screen in the CI log and in
    the terminal, whether or not anybody reads a skip reason at the bottom.

    Deliberately not a failure: making CI fail for lacking a file it must never be given would just
    get the guard deleted. Announced, not enforced.

    The second line is the same idea for a different check. The parallel-determinism gate needs a
    real Godot and the GdUnit4 addon, and without them it skips -- legitimately, on a CI runner and
    on a fresh clone. What it must never do is let a run that never checked ``--jobs`` look like a
    run that did, because the defect that gate exists to catch reports *fewer* survivors than exist.
    So the state goes on screen either way, next to the other one. pytest hides report headers
    under ``-q``, which is the mode a quick local run and `poodle.toml` use, so the header is not
    the only voice: the vocabulary guard also raises a ``UserWarning`` when it skips, and the
    parallel gate does the same in `_require_preconditions`, so in that mode both states still
    reach the warnings summary.
    """
    # Imported here rather than at module scope: a collection-time error in a guard should be
    # reported as that test module failing to import, not as conftest taking the whole run down.
    from tests.test_public_readiness import vocabulary_state
    from tests.test_selftest_parallel_determinism import GDUNIT4_ADDON, missing_preconditions

    state, said = vocabulary_state()
    missing = missing_preconditions(os.environ.get("GDMUTANT_GODOT"), GDUNIT4_ADDON)
    gate = f"WILL NOT RUN: {'; '.join(missing)}" if missing else "ready"
    return f"public-readiness vocabulary [{state}]: {said}\nparallel-determinism gate: {gate}"


# Location vars git exports into a hook's environment (e.g. pre-push). If pytest is spawned from
# such a hook, inheriting them makes EVERY git call — the test helpers AND gdmutant's production git
# calls (`_git_backup`, `_changed_lines` in cli.py, exercised by the --since /
# require-clean tests) — operate on the hook's repo instead of each test's throwaway tmp repo,
# failing those tests only under the hook. Scrub them once, session-wide (generalizes the per-helper
# scrub in test_cli.py so the production paths are isolated too). Tests never depend on ambient git
# env, so removing these is always safe.
_GIT_ENV_LEAKS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)


@pytest.fixture(autouse=True)
def _idle_load_average(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: the machine's load average reads idle, wherever the platform has one.

    `--jobs auto` waits up to 30 s for the real load average before each extra worker. A test
    that means to reach that wait patches the reading itself. Any other test could still reach it
    through a mutant (one that turns the throttle on for every run, say), and then its time would
    depend on how busy the runner was, which is how no-op mutants once timed out under mutmut and
    counted as detected (docs/decisions/0023-a-per-test-hang-guard-for-the-self-sweep.md)."""
    if hasattr(os, "getloadavg"):
        monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))


#: The test files that run real Godot, which must find each worker's ``user://`` where Godot puts
#: it: the machine's own data directory, not a stand-in.
_REAL_DATA_DIR_MODULES = frozenset({"test_selftest_live", "test_selftest_parallel_determinism"})


@pytest.fixture(autouse=True)
def _private_godot_data_dir(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Autouse: Godot's data directory is a folder of this test's own, for this process and the
    gdmutant processes it starts, and every ``user://`` lock a test took is let go at the end.

    Isolating a copy locks a file in ``<data dir>/gdmutant/`` and sweeps that folder for dead
    runs' leftovers (GM-4). Pointed at the real one, a test would leave lock files in the profile
    of whoever runs the suite, and two test processes isolating the same token would wait on each
    other. A test that never releases what it isolated would also keep the file open."""
    if request.module.__name__ in _REAL_DATA_DIR_MODULES:
        yield
        return
    data = tmp_path_factory.getbasetemp() / f"godot-data-{next(_DATA_DIRS)}"
    monkeypatch.setenv("APPDATA", str(data))  # Windows
    monkeypatch.setenv("XDG_DATA_HOME", str(data))  # Linux and the BSDs
    # macOS derives it from the home folder, which is not worth moving: this covers this process.
    monkeypatch.setattr(project_settings, "godot_data_path", lambda: data)
    yield
    _let_go_of_every_lock()


def _let_go_of_every_lock() -> None:
    for token in list(project_settings._HELD):
        project_settings._let_go(token, delete=True)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Let go of a test's ``user://`` locks before mutmut files the code that ran under that test.

    mutmut's stats run files the functions a test ran in its own ``pytest_runtest_teardown``, which
    comes before fixtures are torn down. Left to `_private_godot_data_dir`'s teardown, the release
    would be filed under the next test, so that test would look as if it reached the lock code and
    a sweep would run it for every mutant there (GM-80). The fixture's own release then finds
    nothing left to let go."""
    module = getattr(item, "module", None)
    if module is not None and module.__name__ not in _REAL_DATA_DIR_MODULES:
        _let_go_of_every_lock()


_DATA_DIRS = itertools.count()


#: `threading.Thread` as the suite found it: a test may swap the pool's own for a fake.
_REAL_THREAD = threading.Thread


def _fail_beside_a_spinning_thread(message: str) -> NoReturn:
    """Fail the test, quickly, while a thread it started spins with no end.

    Some hung pools spin rather than wait: a join that catches its own error retries at once. A
    spinning thread takes the interpreter lock back after every system call the test's thread
    makes, for up to the switch interval (5 ms) each, so the many calls in formatting a traceback,
    tearing down fixtures and ending the session took 15 s or more. A short interval and no
    traceback keep the kill well inside the time this saves. The interval is left short: this
    process has a thread that will never end, and the test has failed."""
    sys.setswitchinterval(0.0001)
    pytest.fail(message, pytrace=False)


def returns_in_time[T](call: Callable[[], T]) -> T:
    """`call()`, run on a thread of its own: its result, or what it raised, raised again here. It
    fails if `call` has not returned in 10 s, which no pool test comes near.

    A pool whose end-of-work markers are lost, or whose join retries for good, never returns. Run
    on the test's own thread, that hang ran the test to the self sweep's hang guard and was
    recorded as a timeout, 45 s each (GM-51). Bounded here, the same mutant fails as a kill in
    10 s. The pool's threads are left running then, which is harmless: the test has already
    failed, and mutmut ends the process without waiting for them. The thread is a daemon, so the
    threads the call starts are daemons too."""
    result: list[T] = []
    raised: list[BaseException] = []
    done = threading.Event()

    def target() -> None:
        try:
            result.append(call())
        except BaseException as exc:  # noqa: BLE001 — raised again on the test's own thread
            raised.append(exc)
        finally:
            done.set()

    _REAL_THREAD(target=target, daemon=True).start()
    if not done.wait(10.0):
        _fail_beside_a_spinning_thread("the call did not return in 10 s: the pool hangs")
    if raised:
        raise raised[0]
    return result[0]


@pytest.fixture(autouse=True)
def _pool_returns_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: every `--jobs` pool a test starts is bounded by `returns_in_time`.

    mutmut runs a mutant's tests fastest first and stops at the first failure, so the first pool
    test in that order decides the verdict. Bounding only some of them left the verdict to which
    one came first: a mutant that loses the pool's work, or makes its join retry for good, hung an
    unbounded test until mutmut's own limit for `_run_pool`, about 44 s, and was recorded as a
    timeout (GM-38). Bounding the pool itself covers every test that reaches it, in any order,
    including new ones."""
    pool = loop_mod._run_pool

    def bounded(*args: Any, **kwargs: Any) -> Any:
        return returns_in_time(lambda: pool(*args, **kwargs))

    monkeypatch.setattr(loop_mod, "_run_pool", bounded)


@pytest.fixture(autouse=True)
def _isolate_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: scrub inherited GIT_* location vars so any git subprocess a test drives (production
    code included) acts on its own tmp repo, never the repo of a hook that spawned pytest."""
    for var in _GIT_ENV_LEAKS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _not_under_pre_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: drop the PRE_COMMIT variable pre-commit gives a hook. A suite started by a hook
    (the manual pytest hook, or each trial of the mutation hook) inherits it, and
    `check_mutation_baseline.main` then asks git about the real tree, which would decide tests
    that call it with fakes. A test that wants it sets it."""
    monkeypatch.delenv("PRE_COMMIT", raising=False)


#: `subprocess.run` as the suite found it, so a test that swapped it for a fake can be told apart.
_REAL_RUN = subprocess.run

#: What git answered, once per process, when `cli._git_backup` asked about a file in a directory
#: with no repository above it. Empty until git has given that answer: a probe that could not get
#: it (git missing, or the temporary directory sits inside a repository) is tried again next time,
#: so one failure cannot change how the rest of a process runs.
_NOT_A_REPO: list[subprocess.CompletedProcess[str]] = []


def _outside_any_repo(path: str) -> bool:
    """Whether no directory from `path`'s own up to the root holds a ``.git``. git then has no
    repository to find, so its answer cannot depend on the file: it is "not a git repository"."""
    folder = Path(os.path.realpath(path)).parent
    return not any((d / ".git").exists() for d in (folder, *folder.parents))


def _not_a_repo_answer(git_backup: Callable[[str], Any]) -> subprocess.CompletedProcess[str] | None:
    """git's real answer to `git_backup` (the real `cli._git_backup`) outside any repository,
    recorded once per process, or None when it could not be had this time."""
    if not _NOT_A_REPO:
        from gdmutant import cli

        probe = scratch_dir() / "probe.gd"
        probe.write_text("", encoding="utf-8")
        recorded: list[subprocess.CompletedProcess[str]] = []

        def record(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            recorded.append(_REAL_RUN(*args, **kwargs))
            return recorded[-1]

        if _outside_any_repo(str(probe)):
            with COUNTER.once_per_process("git's answer outside any repository"):
                _with_run(cli, record, lambda: git_backup(str(probe)))
            if recorded and recorded[0].returncode != 0:
                _NOT_A_REPO.append(recorded[0])
    return _NOT_A_REPO[0] if _NOT_A_REPO else None


def _with_run[T](module: Any, run: Callable[..., Any], call: Callable[[], T]) -> T:
    """`call()` with `module`'s own name `subprocess` pointing at a stand-in whose `run` is `run`.
    Only that module's view changes, so a thread elsewhere starting a process is unaffected."""
    real = module.subprocess
    module.subprocess = type("RecordedSubprocess", (), {"run": staticmethod(run)})
    try:
        return call()
    finally:
        module.subprocess = real


@pytest.fixture(autouse=True)
def _git_status_outside_a_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: answer gdmutant's pre-run ``git status`` for a source with no repository above it
    from git's own answer, recorded once per process, instead of starting git again.

    Most tests run gdmutant on a file in a bare temporary directory, so before each run
    `cli._git_backup` asks git about it and git says "not a git repository", the same every time:
    the suite started git over a hundred times for that one answer. The function itself still runs
    whole, in-process, on the recorded result, so every decision it makes from git's answer is the
    one it makes for real. A source with a ``.git`` anywhere above it, and any test that swapped
    `subprocess.run` for a fake or spy of its own, gets the real call. The tests of `_git_backup`
    itself import it by name, so they always run git for real."""
    from gdmutant import cli

    real = cli._git_backup

    def backup(source_path: str) -> Any:
        if subprocess.run is not _REAL_RUN or not _outside_any_repo(source_path):
            return real(source_path)
        answer = _not_a_repo_answer(real)
        if answer is None:
            return real(source_path)

        def run(command: Sequence[str], *args: Any, **kwargs: Any) -> Any:
            if list(command[:2]) != ["git", "status"]:
                return _REAL_RUN(command, *args, **kwargs)
            return answer

        return _with_run(cli, run, lambda: real(source_path))

    monkeypatch.setattr(cli, "_git_backup", backup)


_TWO_SESSIONS = """
import sys
import pytest

args = ["--no-cov", "-p", "no:cacheprovider", "-q", sys.argv[1]]
first = int(pytest.main(args))
exec(sys.argv[2])
second = int(pytest.main(args))
print("CODES", first, second)
"""


def two_sessions(test: str, between: str) -> tuple[int, int]:
    """The exit codes of two pytest sessions run on `test` in one new Python process, the way
    mutmut runs the suite, with the Python statements `between` run between them.

    A test cache that outlived the first session (AGENTS.md) would hand the second what the first
    computed. So `between` plants a mutant, and a second session that still passes never ran
    the mutated code. Run in a child process so neither session disturbs this one."""
    done = subprocess.run(
        [sys.executable, "-c", _TWO_SESSIONS, test, between],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    codes = [line.split()[1:] for line in done.stdout.splitlines() if line.startswith("CODES ")]
    assert len(codes) == 1, done.stdout[-3000:] + done.stderr[-3000:]
    first, second = (int(code) for code in codes[0])
    return first, second


def shares_nothing(_copy_dir: str, _token: str) -> None:
    """`Adapter.isolate_copy` for a fake adapter: a language whose test run touches nothing outside
    the project directory, so a copy of the project already is an isolated copy.

    A deliberate no-op rather than an unset field, which is the distinction that field asks for. The
    fakes here drive the engine with a `MarkerRunner` that reads a file and returns a verdict -- it
    starts no process, writes nothing to the machine, and so has nothing for two workers to collide
    over."""


def releases_nothing(_token: str) -> None:
    """`Adapter.release_copy` for a fake adapter: `shares_nothing` created nothing to clean up."""


@dataclass
class MarkerRunner:
    """A fake suite that 'catches' (fails on) any mutation producing `kill_marker` in the target
    file. Reads the file each call, so it reacts to whatever the loop wrote to disk."""

    target: str
    kill_marker: str
    tests: int = 3

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        content = Path(self.target).read_text(encoding="utf-8")
        return SuiteResult(tests=self.tests, failures=int(self.kill_marker in content), errors=0)


#: The file name `hold_files` makes undeletable, as a process still using it would on Windows.
HELD = "held-by-a-leftover-process.lock"


def hold_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make deleting any file named `HELD` fail as Windows does while a process still has it open
    (WinError 32 is a `PermissionError`), on every platform."""
    unlink = os.unlink

    def held(path: Any, *args: Any, **kwargs: Any) -> None:
        if os.path.basename(os.fsdecode(path)) == HELD:
            raise PermissionError(32, "The process cannot access the file", os.fsdecode(path))
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", held)


def left_behind(stderr: str) -> list[Path]:
    """The folders the cleanup warnings in `stderr` name, so a test can delete them itself."""
    marker = "warning: could not delete the temporary folder "
    return [
        Path(line[len(marker) :].split(" (something may")[0])
        for line in stderr.splitlines()
        if line.startswith(marker)
    ]


def bounded_output(
    returncode: int,
    stdout: str = "",
    stderr: str = "",
    watch: Sequence[str] = (),
    lines: LineReaders | None = None,
) -> BoundedOutput:
    """What `run_bounded` keeps of a command that printed `stdout` and `stderr`: each is read
    through `_StreamTail.drain`, as a real run's pipe is."""
    tails = []
    for text in (stdout, stderr):
        tail = _StreamTail(watch, lines() if lines else None)
        with tempfile.TemporaryFile() as file:  # a file, not a pipe: a long text cannot block
            file.write(text.encode(CAPTURE_ENCODING))
            file.seek(0)
            tail.drain(file)
        if tail.error is not None:
            raise tail.error
        tails.append(tail)
    return BoundedOutput(returncode, *tails)


def patch_run(monkeypatch: pytest.MonkeyPatch, module: Any, fake: Callable[..., Any]) -> None:
    """Route a fake `subprocess.run` through `run_bounded`, which `module` runs Godot with, and
    through `subprocess.run` itself, which it uses for anything else."""

    def bounded(
        command: Sequence[str],
        cwd: str,
        timeout: float,
        watch: Sequence[str] = (),
        lines: LineReaders | None = None,
        memory_limit: int | None = None,
    ) -> BoundedOutput:
        done = fake(list(command), cwd=cwd, timeout=timeout)
        if not isinstance(done, subprocess.CompletedProcess):  # a fake with nothing to print
            done = subprocess.CompletedProcess(command, 0, "", "")
        return bounded_output(done.returncode, done.stdout or "", done.stderr or "", watch, lines)

    monkeypatch.setattr(module.subprocess, "run", fake)
    monkeypatch.setattr(module, "run_bounded", bounded)


def peak_traced_bytes[T](run: Callable[[], T]) -> tuple[T, int]:
    """What `run` returns, and the most memory Python allocations reached while it ran.

    tracemalloc sees every Python allocation, the reader threads' included, which is where a run
    holding the whole of a flooded output would show up. Coverage is paused meanwhile, when the
    suite runs under it. Its tracer adds its own allocations to the count, and in CI it made a
    flood of short lines cost about 2 s a MiB, each line passing through traced Python code. The
    code these tests run is also run, and covered, by smaller tests, and the coverage gate fails
    if it ever is not.

    Every started Coverage is stopped, not only the newest. A pytest-xdist worker has two, the
    older paused under the newer, and stopping the newer resumes the older: with only the newest
    stopped, these tests still ran traced, about 6 s each instead of under 1 s."""
    tracers = []
    while (tracer := coverage.Coverage.current()) is not None:
        tracer.stop()
        tracers.append(tracer)
    import gc
    import threading
    import time

    kind = os.environ.get("PEAK_KIND", "plain")
    done = threading.Event()
    lines: list[str] = []
    collections: list[str] = []

    def sample() -> None:
        while not done.wait(0.005):
            if tracemalloc.get_traced_memory()[0] > 2_000_000:
                for stat in tracemalloc.take_snapshot().statistics("lineno")[:10]:
                    lines.append(f"  {stat}")
                return

    def collected(phase: str, info: dict[str, int]) -> None:
        if phase == "stop":
            size = tracemalloc.get_traced_memory()[0]
            collections.append(f"g{info['generation']}:{info['collected']}@{size}")

    before = [t.name for t in threading.enumerate()]
    sampler = threading.Thread(target=sample, daemon=True)
    gc.callbacks.append(collected)
    began = time.monotonic()
    tracemalloc.start()
    try:
        if kind == "sample":
            sampler.start()
        result = run()
        size, peak = tracemalloc.get_traced_memory()
        done.set()
        gc.callbacks.remove(collected)
        took = time.monotonic() - began
        log = os.environ.get("PEAK_LOG")
        if log:
            after = [t.name for t in threading.enumerate()]
            head = f"PEAK {peak} end {size} {kind} {took:.2f}s gc {gc.isenabled()} {gc.get_count()}"
            rows = [head, f"  before {before}", f"  after {after}", f"  {collections[:40]}", *lines]
            with open(log, "a", encoding="utf-8") as out:
                out.write("\n".join(rows) + "\n")
        return result, peak
    finally:
        tracemalloc.stop()
        for tracer in reversed(tracers):
            tracer.start()
