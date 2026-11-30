"""Shared test fakes + session-wide test isolation."""

import os
import subprocess
import tempfile
import tracemalloc
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import coverage
import pytest
import read_recorder
from launch_budget import COUNTER, OUTSIDE, narrowed
from template_cache import copy_of_template, start_template_session

from gdmutant.engine.runner import (
    CAPTURE_ENCODING,
    BoundedOutput,
    LineReaders,
    SuiteResult,
    _StreamTail,
)


def pytest_configure(config: pytest.Config) -> None:
    """Turn on the read recorder when the mutation workflow asks for it (see `read_recorder.py`)."""
    out = os.environ.get(read_recorder.ENV_VAR)
    if out:
        read_recorder.install(Path(__file__).resolve().parent.parent, Path(out))


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Any:
    """Reads made while a test module is collected (its import, its parametrize lists) are its."""
    if isinstance(collector, pytest.Module):
        with read_recorder.in_module(collector.nodeid, collecting=True):
            report = yield
        module = getattr(collector, "_obj", None)  # set once pytest imported it without an error
        if module is not None:
            read_recorder.note_closure(collector.nodeid, module)
        return report
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef[Any]) -> Any:
    """A session- or package-scoped fixture serves every module, so what it reads is global."""
    if fixturedef.scope in ("session", "package"):
        with read_recorder.global_scope():
            return (yield)
    return (yield)


@pytest.fixture(scope="session", autouse=True)
def _template_root(tmp_path_factory: pytest.TempPathFactory) -> None:
    start_template_session(tmp_path_factory.mktemp("templates"))


__all__ = ["copy_of_template", "start_template_session"]  # re-exported: tests import them here


def pytest_sessionstart(session: pytest.Session) -> None:
    """Start this session's launch count from zero (`tests/launch_budget.py`)."""
    COUNTER.start_session()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> object:
    """Book every process started during a test's setup, call and teardown against that test,
    and attribute every file it reads to its module (`read_recorder.py`)."""
    COUNTER.current = item.nodeid
    try:
        with read_recorder.in_module(item.nodeid.split("::")[0]):
            return (yield)
    finally:
        COUNTER.current = OUTSIDE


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
    the whole run. The verdict is printed on every run, and a broken ratchet fails the session.
    The read recorder writes what it has so far here too, whatever the ratchet says."""
    read_recorder.write()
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
def _isolate_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: scrub inherited GIT_* location vars so any git subprocess a test drives (production
    code included) acts on its own tmp repo, never the repo of a hook that spawned pytest."""
    for var in _GIT_ENV_LEAKS:
        monkeypatch.delenv(var, raising=False)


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
    if it ever is not."""
    tracer = coverage.Coverage.current()
    if tracer is not None:
        tracer.stop()
    tracemalloc.start()
    try:
        return run(), tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        if tracer is not None:
            tracer.start()
