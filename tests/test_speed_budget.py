"""The suite's work-count guards (GM-47): a ratchet on the processes a whole run starts, and pins on
the fixed work the suite's tests do without starting a process.

The three suite legs in the budget table of `gdmutant-notes.md` (Linux CI, Windows CI, local) are
guarded here. Most of the suite's time goes into starting processes, `git` and `python` above all,
so a test that starts more of them shows up as a higher number, the same on every run, long before
it shows up as a slower CI step. Some slow work starts no process at all: a bigger flood through a
process the test already starts, a longer sleep, a longer timeout. `WORK_LOG` pins those by size.

The launch ratchet. `tests/launch_budget.py` counts every process this pytest process starts
itself (direct children only: a child's own children are not seen), through a Python audit hook,
booked against the test that was running. `conftest.py` checks the total when the session ends,
against the last line of `RATCHET_LOG`, in three parts:

- ``tests``: processes the tests started, gdmutant CLI children left out;
- ``gdmutant``: gdmutant CLI children the tests started, judged apart so turning one into an
  in-process call is seen as that;
- ``once``: processes started once per process, during collection, to build a shared template or
  to record an answer the rest of the process reuses. Each is booked under a label, and a label
  costs the same number of launches in every process that needs it. Under pytest-xdist a worker
  does only the once-per-process work its own tests need, so the run's count is the union: each
  label once, at the most any process spent on it. That is the count a serial run makes, so it is
  judged exactly too.

On a CI runner (``CI`` set) the count must equal the ratchet: over it fails, and under it fails and
asks for the lower number, so the saving cannot be spent again unseen. Anywhere else only over it
fails, because a machine unlike CI (no symlinks, a different shell) can start fewer processes on a
clean tree. Accepting a higher count means adding a line to `RATCHET_LOG` that says why.

The ratchet judges only a whole run, the ``uv run pytest`` that `ci.yml`'s Verify job and the
manual pre-commit hook run. When the invocation itself narrowed the run (a path, a test id, ``-k``,
``-m``, ``--deselect``, ``--lf``, an ``--ignore``) or the run is in a mutation tool's copy of the
tree, it says so and does not judge. Its count is printed on every run either way. The tests below
pin that the gate's commands run the whole suite.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import threading
import tomllib
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeGuard

import launch_budget
import pytest
import yaml
from launch_budget import COUNTER, ENV_GATED, LaunchCounter, in_ci, over_or_stale, top

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent

#: Every change to the launch ratchet, oldest first: the date, the counts per platform as
#: ``(tests, gdmutant, once)`` (see the module docstring), and why it changed. POSIX is Linux and
#: macOS. The last line is the ratchet. Accepting a regression means adding a line here, so the
#: reason is recorded where the number lives.
RATCHET_LOG: tuple[tuple[str, dict[str, tuple[int, int, int]], str], ...] = (
    (
        "2026-11-29",
        {"posix": (470, 0, 26), "nt": (470, 0, 25)},
        "First count of a whole run, measured in CI after #410. POSIX has one more once-per-"
        "process launch: the uname the platform module runs and caches.",
    ),
    (
        "2026-11-30",
        {"posix": (278, 0, 41), "nt": (278, 0, 41)},
        "GM-54, counted in CI. 192 fewer by tests: gdmutant's pre-run git status outside any "
        "repository is answered from one real answer per process (conftest.py), the rehearsal "
        "tests copy one repository per version and write their tags as ref files, and the "
        "public-readiness scan lists the tracked files once; four new tests start one on "
        "purpose (two real git calls, two pythons each running two pytest sessions). 16 more once "
        "per process: those three templates (12), git's recorded "
        "answer, the tracked-file list, the page harness's one node run, and one test's empty "
        "repository template. Under pytest-xdist the once count is the union of the workers' "
        "labels, so it equals a serial run's and is checked exactly too. POSIX loses its extra "
        "one: the platform module's uname is no longer judged, since CI's xdist workers never "
        "counted it.",
    ),
    (
        "2026-12-04",
        {"posix": (280, 0, 41), "nt": (280, 0, 41)},
        "GM-4: two more pythons by tests. The test that a killed run's worker folders are deleted "
        "by the next run starts two stand-in workers, kills one and keeps the other running, "
        "because only a real process that dies can show its lock being released.",
    ),
    (
        "2026-12-05",
        {"posix": (276, 0, 41), "nt": (276, 0, 41)},
        "GM-80: four fewer pythons by tests. The test that a config's exclude-tests list does not "
        "block another runner now runs with an all-pass stand-in runner instead of a real "
        "command, so it no longer reaches the command runner's process handling, which it does "
        "not check.",
    ),
    (
        "2026-12-05",
        {"posix": (308, 0, 41), "nt": (308, 0, 41)},
        "GM-39: 32 more real git calls by tests. One test, run for four sets of the user's diff "
        "settings (none, mnemonicPrefix, noprefix, and every setting that changes the diff at "
        "once), builds a throwaway origin and clone (4 calls) and reads the changed lines of an "
        "edited file through the hook's own four git calls, because only a real git shows how "
        "those settings change the diff the hook parses. It reads the clone through git's "
        "environment, so no test changes directory.",
    ),
    (
        "2026-12-06",
        {"posix": (323, 0, 41), "nt": (323, 0, 41)},
        "GM-15: 15 more processes by tests. The dogfood's version reader runs real git, because "
        "only a real git shows that each tag's own files come out of a clone and that a missing "
        "tag fails: seven calls build one two-tag repository, seven read tags from it (two "
        "calls per tag read, one for the tag that is missing), and one python runs the "
        "dogfood file against it to see a missing tag fail rather than skip.",
    ),
    (
        "2026-12-06",
        {"posix": (332, 0, 41), "nt": (332, 0, 41)},
        "GM-15, review round 1: 9 more git calls by tests. One test sets the variables git "
        "exports to a hook (GIT_DIR and two others) to a decoy that does not exist, builds the "
        "fake two-tag repository again (7 calls) and reads one tag from it (2 calls), to show "
        "the hook's repository is never written to.",
    ),
    (
        "2026-12-06",
        {"posix": (332, 2, 41), "nt": (332, 2, 41)},
        "GM-67: 2 gdmutant CLI processes by tests, the first in this suite. The test that two "
        "gdmutant processes starting together with no grammar cache both finish starts two real "
        "ones, because only two processes can race on gdtoolkit creating its cache folder, and "
        "an in-process call shares one parser and never races.",
    ),
    (
        "2026-12-06",
        {"posix": (325, 2, 48), "nt": (325, 2, 48)},
        "GM-94: 7 git calls move from tests to once per process, the same work. The dogfood "
        "clone-reading tests share a module-scoped two-tag repository whose 7 git calls were "
        "booked to whichever test built it, so when pytest-xdist split that module across "
        "workers, each built it and the tests' count rose by 7 (seen on CI after this change "
        "added tests and moved the split). It is now a template built once per process.",
    ),
    (
        "2026-12-07",
        {"posix": (368, 2, 71), "nt": (368, 2, 71)},
        "GM-93: 43 more git calls by tests and 23 more once per process. The script that builds "
        "CI's gdUnit4 dogfood clone is checked against real git, because only a real git shows "
        "that a moved tag fails the fetch, that a depth-1 fetch leaves the tags' history out, "
        "and that git fsck rejects a cached object store with a changed byte, loose or packed. "
        "A template built once per process (23 calls) makes a fake upstream, fetches it and "
        "packs a copy; each test that builds a clone from a store pays that build's 6 calls "
        "(init, two ref writes, two tag reads, fsck).",
    ),
    (
        "2026-12-10",
        {"posix": (375, 2, 71), "nt": (375, 2, 71)},
        "7 more git calls by tests. The local mutation check now fails a run pre-commit started "
        "when the tree shows no unstaged change, and only a real git shows that its check tells "
        "an unstaged change from a staged one: four calls build a one-file repository, and three "
        "ask about a clean, an unstaged and a staged tree.",
    ),
    (
        "2026-12-10",
        {"posix": (376, 2, 71), "nt": (376, 2, 71)},
        "Backlog format 4 refresh: one more python by tests. The backlog checker's tests, now "
        "the backlog standard's own, run the script in this process except three runs: one under "
        "a cp1252 console, and two that need their own working directory (the default root, "
        "and an empty root that must not fall back to it), where the old tests had two.",
    ),
    (
        "2026-12-12",
        {"posix": (387, 2, 71), "nt": (387, 2, 71)},
        "GM-161: 11 more git calls by one test. The script that checks the study's bug fixes "
        "builds the code before a fix with the fix's own tests on top, and only real checkouts "
        "show that the right files meet. Six calls make a two-commit repository and five are the "
        "script's own (one diff, three worktrees, one checkout).",
    ),
    (
        "2026-12-13",
        {"posix": (416, 2, 82), "nt": (416, 2, 82)},
        "GM-162: 29 more git calls by tests, and 11 once per process. The script that runs part 1 "
        "of the study decides which bugs a mutant points at, so two tests run it whole, with "
        "gdmutant, on a small repository with one fix: real checkouts, real diffs and one diff "
        "giving the lines of all three steps. The 11 build that repository and one other, which "
        "every test then copies.",
    ),
    (
        "2026-12-22",
        {"posix": (426, 2, 82), "nt": (426, 2, 82)},
        "GM-141: 10 more git calls by one test. The local mutation check now covers scripts/, and "
        "only a real git shows a wrong flag or ref in the calls that pick the changed files. Five "
        "calls make a two-commit repository and five are the check's own.",
    ),
    (
        "2026-12-23",
        {"posix": (429, 2, 82), "nt": (429, 2, 82)},
        "GM-188: three more python by tests. Only a real process shows that its memory can be "
        "read and that it is stopped for passing its limit, that a run's result carries what the "
        "watch saw, and that a watch that cannot start leaves no command running.",
    ),
    (
        "2026-12-26",
        {"posix": (434, 2, 82), "nt": (434, 2, 82)},
        "Five more git diffs by tests, one for each git setting that used to hide or widen the "
        "lines --since reads. Only a real git shows that a flag undoes its setting.",
    ),
)

_PLATFORM = "nt" if os.name == "nt" else "posix"
RATCHET = dict(zip(("tests", "gdmutant", "once"), RATCHET_LOG[-1][1][_PLATFORM], strict=True))


def combine(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    """One run's counts from each process's: the per-test counts add up across pytest-xdist
    workers, and the once-per-process count is the union of each process's labels, each counted
    at the most any one process spent on it (the module docstring says why)."""
    real = [s for s in snapshots if s["tests"] or s["gdmutant"] or s["once"] or s["narrowed"]]
    real = real or snapshots
    programs: Counter[str] = Counter()
    once_by: Counter[str] = Counter()
    for snap in snapshots:
        programs.update(snap["programs"])
        for label, n in snap["once_by"].items():
            once_by[label] = max(once_by[label], n)
    return {
        "tests": sum(s["tests"] for s in snapshots),
        "gdmutant": sum(s["gdmutant"] for s in snapshots),
        "once": sum(once_by.values()),
        "processes": len(real),
        "xdist_workers": sum(s.get("xdist_workers", 0) for s in snapshots),
        "programs": programs,
        "narrowed": next((s["narrowed"] for s in snapshots if s["narrowed"]), None),
        "top": sorted((t for s in snapshots for t in s["top"]), key=lambda t: -t[1])[:8],
        "top_gdmutant": sorted(
            (t for s in snapshots for t in s["top_gdmutant"]), key=lambda t: -t[1]
        )[:8],
        "once_by": once_by,
    }


def check_session(session: Any, snapshots: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """The ratchet's verdict on a finished session: the lines to print, and whether it failed."""
    run = combine(snapshots)
    lines = [
        f"processes started on {_PLATFORM}: {run['tests']} by tests, {run['gdmutant']} "
        f"gdmutant CLI by tests, {run['once']} once per process ({run['processes']} "
        f"process(es)); committed: {RATCHET['tests']}, {RATCHET['gdmutant']}, "
        f"{RATCHET['once']}. Direct children only, pytest-xdist's {run['xdist_workers']} "
        "worker(s) left out.",
        "by program: "
        + ", ".join(
            f"{name} {n}" for name, n in sorted(run["programs"].items(), key=lambda p: -p[1])
        ),
    ]
    if session.exitstatus not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        return [*lines, "not checked: the session did not finish its tests"], False
    if run["narrowed"]:
        return [*lines, f"not checked, since this is not a whole run: {run['narrowed']}"], False
    exact = in_ci() and not session.testsfailed
    where = "RATCHET_LOG in tests/test_speed_budget.py"
    problems = []
    for part, what in (
        ("tests", "processes the tests started"),
        ("gdmutant", "gdmutant CLI processes the tests started"),
        ("once", "processes started once per process"),
    ):
        ratchet = RATCHET[part]
        margin = 0 if exact else ratchet
        problem = over_or_stale(run[part], ratchet, margin, f"{what} on {_PLATFORM}", where)
        if problem:
            problems.append(problem)
    if problems:
        detail = [f"FAILED: {problem}." for problem in problems]
        detail.append("The tests that started the most (direct children only):")
        detail.append(top(run["top"]))
        if run["top_gdmutant"]:
            detail += ["gdmutant CLI children:", top(run["top_gdmutant"])]
        detail += ["Once per process:", top(run["once_by"].most_common(8))]
        return [*lines, *detail], True
    if exact:
        return [*lines, "passed: equal to the ratchet (checked exactly, on CI)"], False
    reason = "a test failed" if session.testsfailed else "not on CI"
    return [
        *lines,
        f"passed: not over the ratchet (only the upper side is checked: {reason})",
    ], False


# The counter itself.


def _child() -> None:
    subprocess.run([sys.executable, "-c", "pass"], check=True)


def test_every_process_a_test_starts_is_booked_against_that_test(
    request: pytest.FixtureRequest,
) -> None:
    before = COUNTER.launches[request.node.nodeid]
    _child()
    os.system(f'"{sys.executable}" -c "pass"')
    assert COUNTER.launches[request.node.nodeid] - before == 2


def test_a_fake_subprocess_run_starts_nothing_and_is_not_counted(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    _child()
    assert COUNTER.launches[request.node.nodeid] == 0


def _popen(counter: LaunchCounter, *argv: str) -> None:
    counter.audit("subprocess.Popen", (argv[0], list(argv), None, None))


def test_each_kind_of_launch_is_booked_on_its_own_line() -> None:
    counter = LaunchCounter()
    _popen(counter, "git", "init")  # collection: once per process
    counter.current = "tests/test_x.py::test_y"
    _popen(counter, "git", "status")
    _popen(counter, "python", "-m", "gdmutant.cli", "run")
    windows = subprocess.list2cmdline([r"C:\a b\python.exe", "-m", "gdmutant.cli", "run"])
    counter.audit("subprocess.Popen", ("python", windows, None, None))  # Windows joins it first
    with counter.once_per_process("template repo"):
        _popen(counter, "git", "commit")
    counter.audit("os.system", (b"git log",))  # bytes, as POSIX raises it
    counter.audit("subprocess.Popen", ())  # a shape it cannot read is still a launch, not a crash
    _popen(counter, "/usr/bin/uname", "-p")  # the platform module's own: shown, never judged
    counter.audit("open", ("file", "r", 0))
    counter.count_gdmutant_run()
    assert counter.launches == Counter({"tests/test_x.py::test_y": 3})
    assert counter.gdmutant_children == Counter({"tests/test_x.py::test_y": 2})
    assert counter.once == Counter({launch_budget.OUTSIDE: 1, "template repo": 1})
    assert counter.gdmutant_runs == Counter({"tests/test_x.py::test_y": 3})
    assert counter.programs == Counter({"git": 4, "python": 2, "uname": 1, "?": 1})


def test_a_pytest_xdist_worker_the_controller_starts_is_not_the_suites_work() -> None:
    """The controller starts one worker per ``--numprocesses``, so counting them would make the
    once-per-process count depend on the core count. Both shapes: a list (POSIX) and the joined
    string Windows raises the event with."""
    from execnet.gateway_io import popen_bootstrapline

    assert popen_bootstrapline == launch_budget.XDIST_WORKER_BOOTSTRAP
    counter = LaunchCounter()
    worker = [sys.executable, "-u", "-c", popen_bootstrapline]
    counter.audit("subprocess.Popen", (worker[0], worker, None, None))
    counter.audit("subprocess.Popen", (worker[0], subprocess.list2cmdline(worker), None, None))
    assert counter.xdist_workers == 2
    assert not counter.once and not counter.launches and not counter.programs
    _popen(counter, sys.executable, "-c", "import sys")  # any other -c script still counts
    assert counter.once == Counter({launch_budget.OUTSIDE: 1})


def test_what_a_thread_starts_is_booked_to_the_test_it_names() -> None:
    """The live suite runs tests ahead of their turn on worker threads (`booked_to`). What such a
    thread starts is that test's, not the one running meanwhile, and naming it on one thread
    changes nothing on another, or on that thread once the block ends."""
    counter = LaunchCounter()
    counter.current = "tests/test_x.py::test_running"

    def ahead() -> None:
        with counter.booked_to("tests/test_x.py::test_ahead"):
            _popen(counter, "python", "-m", "gdmutant.cli", "run")
            counter.count_gdmutant_run()
            _popen(counter, "godot", "--import")
        _popen(counter, "git", "status")  # the block is over: back to the running test

    thread = threading.Thread(target=ahead)
    thread.start()
    thread.join()
    _popen(counter, "godot", "--import")
    counter.count_gdmutant_run()
    assert counter.gdmutant_runs == Counter(
        {"tests/test_x.py::test_ahead": 2, "tests/test_x.py::test_running": 1}
    )
    assert counter.launches == Counter(
        {"tests/test_x.py::test_ahead": 1, "tests/test_x.py::test_running": 2}
    )


def test_once_per_process_books_only_its_own_threads_launches() -> None:
    """A thread inside `once_per_process` books its launches as once-per-process work; a launch
    from another thread meanwhile is still its own test's."""
    counter = LaunchCounter()
    counter.current = "tests/test_x.py::test_running"
    inside, done = threading.Event(), threading.Event()

    def building() -> None:
        with counter.once_per_process("template repo"):
            inside.set()
            done.wait(5)
            _popen(counter, "git", "init")

    thread = threading.Thread(target=building)
    thread.start()
    assert inside.wait(5)
    with counter.booked_to("tests/test_x.py::test_ahead"):
        _popen(counter, "godot", "--import")
    _popen(counter, "git", "status")
    done.set()
    thread.join()
    assert counter.once == Counter({"template repo": 1})
    assert counter.launches == Counter(
        {"tests/test_x.py::test_ahead": 1, "tests/test_x.py::test_running": 1}
    )


def test_launches_in_the_env_gated_files_are_left_out_of_the_snapshot() -> None:
    counter = LaunchCounter()
    counter.launches.update({"tests/test_cli.py::test_a": 2, "tests/test_selftest_live.py::b": 40})
    counter.gdmutant_children.update({"tests/test_dogfood_gdunit4.py::c": 7})
    snap = counter.snapshot(None)
    assert (snap["tests"], snap["gdmutant"]) == (2, 0)


def test_gdmutant_command_lines_are_recognised() -> None:
    assert launch_budget.is_gdmutant(["python", "-m", "gdmutant.cli", "run", "x.gd"])
    assert launch_budget.is_gdmutant(["python", "-m", "gdmutant", "run"])
    assert launch_budget.is_gdmutant([Path("/venv/bin/gdmutant"), "run"])
    assert launch_budget.is_gdmutant(["C:\\venv\\Scripts\\gdmutant.exe", "run"])
    assert not launch_budget.is_gdmutant(["godot", "--headless", "-m", "gdmutantish"])
    assert not launch_budget.is_gdmutant(["git", "status"])
    assert not launch_budget.is_gdmutant([])


def test_a_windows_command_line_shlex_cannot_split_still_names_its_program() -> None:
    script = 'print("it\'s")'  # a quote of its own, which posix=False splitting cannot balance
    line = subprocess.list2cmdline([r"C:\a b\python.exe", "-m", "gdmutant.cli", "-c", script])
    argv = launch_budget._argv(("python", line, None, None))
    assert launch_budget.program(argv) == "python"
    assert launch_budget.is_gdmutant(argv)


def test_a_mutation_tools_copy_of_the_tree_is_recognised(tmp_path: Path) -> None:
    assert launch_budget.mutation_copy(tmp_path / "mutants")
    assert launch_budget.mutation_copy(tmp_path / ".poodle-temp" / "run-3")
    assert not launch_budget.mutation_copy(tmp_path / "gdmutant")
    assert not launch_budget.mutation_copy(tmp_path / "mutants" / "gdmutant")  # a clone's parent
    (tmp_path / "clone" / "mutants" / ".git").mkdir(parents=True)
    assert not launch_budget.mutation_copy(tmp_path / "clone" / "mutants")  # a clone named so


# What counts as a whole run.


def _config(tmp_path: Path, args: list[str] | None = None, **options: Any) -> Any:
    source = pytest.Config.ArgsSource
    return SimpleNamespace(
        rootpath=tmp_path,
        args=args or ["tests"],
        args_source=source.ARGS if args else source.TESTPATHS,
        invocation_params=SimpleNamespace(dir=tmp_path),
        getoption=lambda name, default=None: options.get(name, default),
    )


def test_only_what_the_invocation_asked_for_narrows_a_run(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    every = ["tests/test_a.py::t", "tests/test_b.py::t"]

    def why(config: Any, selected: list[str] = every) -> str | None:
        return launch_budget.narrowed(config, every, selected, tests)

    assert why(_config(tmp_path)) is None
    # A file that collects nothing is not in either list, so it cannot narrow the run.
    assert why(_config(tmp_path, ["tests"])) is None
    assert why(_config(tmp_path, ["."])) is None
    assert "names a test" in (why(_config(tmp_path, ["tests/test_a.py::t"])) or "")
    assert "names part" in (why(_config(tmp_path, ["tests/test_a.py"])) or "")
    assert "dropped" in (why(_config(tmp_path), every[:1]) or "")
    assert "leaves out" in (why(_config(tmp_path, ignore=["tests/test_cli.py"])) or "")
    assert why(_config(tmp_path, ignore=["tests/test_selftest_live.py"])) is None
    assert "collect-only" in (why(_config(tmp_path, collectonly=True)) or "")


# The verdict.


def _snap(tests: int, gdmutant: int = 0, once: int = 0, narrowed: str | None = None) -> dict:
    return {
        "tests": tests,
        "gdmutant": gdmutant,
        "once": once,
        "once_by": {"collection": once},
        "programs": {"git": tests},
        "top": [("tests/test_x.py::t", tests)],
        "top_gdmutant": [],
        "narrowed": narrowed,
    }


def _session(failed: int = 0, status: pytest.ExitCode = pytest.ExitCode.OK) -> Any:
    return SimpleNamespace(exitstatus=status, testsfailed=failed)


@pytest.fixture
def ratchet(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    committed = {"tests": 100, "gdmutant": 10, "once": 20}
    monkeypatch.setattr(sys.modules[__name__], "RATCHET", committed)
    return committed


@pytest.mark.parametrize("ci", ["true", ""])
def test_a_count_over_the_ratchet_fails_on_ci_and_off_it(
    ratchet: dict[str, int], monkeypatch: pytest.MonkeyPatch, ci: str
) -> None:
    monkeypatch.setenv("CI", ci)
    lines, failed = check_session(_session(), [_snap(101, 10, 20)])
    assert failed
    assert any("over the committed 100 by 1" in line for line in lines)
    _, failed = check_session(_session(), [_snap(100, 11, 20)])
    assert failed


def test_a_count_under_the_ratchet_fails_only_on_ci(
    ratchet: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "true")
    lines, failed = check_session(_session(), [_snap(99, 10, 20)])
    assert failed and any("Lower RATCHET_LOG" in line for line in lines)
    assert not check_session(_session(failed=1), [_snap(99, 10, 20)])[1], "a failed test"
    monkeypatch.delenv("CI")
    assert not check_session(_session(), [_snap(99, 10, 20)])[1]


def test_a_count_equal_to_the_ratchet_passes_and_is_printed(
    ratchet: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "true")
    lines, failed = check_session(_session(), [_snap(100, 10, 20)])
    assert not failed
    assert "100 by tests, 10 gdmutant CLI by tests, 20 once per process" in lines[0]
    assert lines[1] == "by program: git 100"


def test_a_narrowed_or_unfinished_run_is_printed_but_not_judged(ratchet: dict[str, int]) -> None:
    lines, failed = check_session(_session(), [_snap(999, narrowed="-k")])
    assert not failed and "not a whole run: -k" in lines[-1]
    status = pytest.ExitCode.INTERRUPTED
    lines, failed = check_session(_session(status=status), [_snap(999)])
    assert not failed and "did not finish" in lines[-1]


def _worker(tests: int, gdmutant: int, once_by: dict[str, int]) -> dict:
    return {**_snap(tests, gdmutant, sum(once_by.values())), "once_by": once_by}


def test_xdist_workers_add_up_per_test_and_once_per_process_work_counts_once(
    ratchet: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both workers collect (1) and build template a (12); only the second needs template b (7).
    The run's once count is the work a serial run does, 20, whichever worker ran what."""
    monkeypatch.setenv("CI", "true")
    controller = _snap(0)
    first = _worker(60, 4, {"collection": 1, "template a": 12})
    second = _worker(40, 6, {"collection": 1, "template a": 12, "template b": 7})
    lines, failed = check_session(_session(), [controller, first, second])
    assert not failed, lines
    assert "20 once per process" in lines[0]
    # The same split the other way round gives the same count.
    swapped = _worker(60, 4, {"collection": 1, "template a": 12, "template b": 7})
    alone = _worker(40, 6, {"collection": 1})
    assert not check_session(_session(), [controller, swapped, alone])[1]
    # One more launch for a label, in any one worker, is over the ratchet.
    more = _worker(40, 6, {"collection": 1, "template a": 12, "template b": 8})
    assert check_session(_session(), [controller, first, more])[1]
    # And on CI a label no worker needed any more is under it, and fails too: exact, as serial is.
    lines, failed = check_session(_session(), [controller, first, _worker(40, 6, {})])
    assert failed and any("Lower RATCHET_LOG" in line for line in lines)


# The gate runs the whole suite, so the ratchet is judged where it matters.


def _yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _rest(command: str, prefix: str) -> list[str] | None:
    """The options after `prefix` in `command`, or None when it does not start with it."""
    words = command.split()
    head = prefix.split()
    return words[len(head) :] if words[: len(head)] == head else None


#: Options that leave a run of the whole suite whole. Anything else, a path, ``-k`` or a flag not
#: listed here, has to be judged and added on purpose.
_WHOLE_RUN = re.compile(r"--durations=\d+|--numprocesses=(?:auto|\d+)|-q|-v|-ra|-rs")


def _step(workflow: Any, job: str, name: str) -> dict[str, Any]:
    (step,) = [s for s in workflow["jobs"][job]["steps"] if s.get("name") == name]
    return step


def _unconditional(workflow: Any, job: str, step: dict[str, Any]) -> None:
    """The step always runs, its failure fails the job, and no environment adds pytest options."""
    assert "if" not in step and not step.get("continue-on-error"), step
    assert not workflow["jobs"][job].get("continue-on-error"), job
    for env in (workflow.get("env"), workflow["jobs"][job].get("env"), step.get("env")):
        assert "PYTEST_ADDOPTS" not in (env or {}), job


def test_the_verify_job_and_the_hook_run_the_whole_suite() -> None:
    workflow = _yaml(REPO / ".github" / "workflows" / "ci.yml")
    step = _step(workflow, "verify", "Tests + coverage")
    _unconditional(workflow, "verify", step)
    # The log history check needs a base to compare with, or on CI it fails.
    assert "GDMUTANT_LOG_BASE" in (step.get("env") or {}), "Verify no longer names the log base"
    # The Windows runner's own temp folder is on its slow system drive.
    fast = "${{ runner.os == 'Windows' && runner.temp || '' }}"
    assert (step["env"].get("TEMP"), step["env"].get("TMP")) == (fast, fast)
    (checkout,) = [
        s for s in workflow["jobs"]["verify"]["steps"] if "checkout" in s.get("uses", "")
    ]
    assert checkout.get("with", {}).get("fetch-depth") == 0, "Verify checks out too little history"
    # The cache is filled inside this step, so the suite's measured time counts it. bash stops at a
    # line that fails, where the Windows default shell would go on.
    fill, suite = step["run"].splitlines()
    assert (step.get("shell"), fill) == ("bash", "uv run python scripts/warm_test_cache.py")
    options = _rest(suite, "uv run pytest")
    assert options is not None and all(_WHOLE_RUN.fullmatch(o) for o in options), step["run"]
    hooks = _yaml(REPO / ".pre-commit-config.yaml")
    (hook,) = [h for repo in hooks["repos"] for h in repo["hooks"] if h["id"] == "pytest"]
    options = _rest(hook["entry"], "uv run pytest")
    assert options is not None and all(_WHOLE_RUN.fullmatch(o) for o in options), hook["entry"]
    addopts = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]
    assert addopts["ini_options"]["addopts"].split() == [
        "--cov=gdmutant",
        "--cov-report=term-missing",
    ], "addopts may not narrow or reshape the gate's run"


_LIVE = "GDMUTANT_GODOT=godot uv run pytest tests/test_selftest_live.py"
_LIVE_OPTIONS = re.compile(r"-v|--no-cov|--basetemp=\S+")


@pytest.mark.parametrize(
    ("job", "name", "keyword"),
    [
        ("selftest-godot-run", "Live self-test (real Godot)", []),
        ("selftest-gut-run", "Live self-test (real Godot + GUT)", ["-k", "gut"]),
    ],
)
def test_the_live_ci_steps_run_the_sessions_the_live_check_judges(
    job: str, name: str, keyword: list[str]
) -> None:
    """The live session check judges a group only when all of its tests ran, so these two steps
    must run the whole live file, and the GUT one only narrowed to ``-k gut``."""
    workflow = _yaml(REPO / ".github" / "workflows" / "ci.yml")
    step = _step(workflow, job, name)
    _unconditional(workflow, job, step)
    options = _rest(step["run"], _LIVE)
    assert options is not None, step["run"]
    assert [o for o in options if not _LIVE_OPTIONS.fullmatch(o)] == keyword, step["run"]


def test_the_windows_live_jobs_run_the_three_parts_whole() -> None:
    """The live tests skip without GDMUTANT_GODOT or their addon, so the job must set the first and
    install the second before the tests, and nothing may narrow a part."""
    workflow = _yaml(REPO / ".github" / "workflows" / "ci.yml")
    job = workflow["jobs"]["selftest-windows"]
    assert job["runs-on"] == "windows-2025" and job["strategy"]["fail-fast"] is False
    assert job["if"] == workflow["jobs"]["selftest-godot-run"]["if"]
    assert job["strategy"]["matrix"] == {"part": ["GdUnit4", "GUT", "parallel determinism"]}
    smoke = _step(workflow, "selftest-windows", "Godot smoke check")
    install = _step(
        workflow,
        "selftest-windows",
        "Install the test addon (pinned commit + tree-hash verified)",
    )
    live = _step(workflow, "selftest-windows", "Live self-test (Windows)")
    assert smoke["run"].splitlines()[-1].startswith('echo "GDMUTANT_GODOT=')
    assert install["env"] == live["env"] == {"PART": "${{ matrix.part }}"}
    assert install["run"].splitlines() == [
        'case "$PART" in',
        "  GUT) python scripts/install_gut.py ;;",
        "  *) python scripts/install_gdunit4.py ;;",
        "esac",
    ]
    one = "uv run pytest tests/test_selftest"
    assert live["run"].splitlines() == [
        'case "$PART" in',
        f"  GdUnit4) {one}_live.py -v --no-cov ;;",
        f"  GUT) {one}_live.py -k gut -v --no-cov ;;",
        f'  "parallel determinism") {one}_parallel_determinism.py -v --no-cov ;;',
        '  *) echo "::error::no tests are named for the part $PART"; exit 1 ;;',
        "esac",
    ]
    for step in (smoke, install, live):
        assert "if" not in step and "continue-on-error" not in step, step["name"]
    order = [job["steps"].index(step) for step in (smoke, install, live)]
    assert order == sorted(order)


@pytest.mark.parametrize(
    ("script", "keyword"), [("run_selftest.py", []), ("run_selftest_gut.py", ["-k", "gut"])]
)
def test_the_live_scripts_run_the_sessions_the_live_check_judges(
    script: str, keyword: list[str]
) -> None:
    source = (REPO / "scripts" / script).read_text(encoding="utf-8")
    match = re.search(r"^\s+cmd = (\[.*\])$", source, re.MULTILINE)
    assert match, f"{script} no longer builds its pytest command as one list"
    cmd = ast.literal_eval(match[1])
    assert cmd[:4] == ["uv", "run", "pytest", "tests/test_selftest_live.py"], cmd
    assert [o for o in cmd[4:] if not _LIVE_OPTIONS.fullmatch(o)] == keyword, cmd


#: Every CI step that runs the whole suite, and whether it names the log history check's base.
#: A step that names it ("base") must check out full history, or the check fails on purpose; one
#: that does not ("skip") must leave GDMUTANT_LOG_BASE unset, so a missing base skips. A rule that
#: behaves differently under CI must hold on all of these, so a new one has to be added here.
_WHOLE_SUITE_STEPS = {
    ("ci.yml", "verify", "Tests + coverage"): "base",
    ("mutation.yml", "mutation", "Run tests only (full mutation sweep skipped)"): "skip",
    ("publish.yml", "verify-ubuntu", "Run ci.yml's verify job"): "skip",
    ("publish.yml", "verify-windows", "Run ci.yml's verify job"): "skip",
    ("rehearse-release.yml", "rehearse-release", "Rehearse the release"): "skip",
}
_WHOLE_SUITE = re.compile(
    r"(?:\S+=\S+\s+)*uv run (?:--frozen )?"
    r"(?:pytest(?P<options>(?:\s+(?!-[km]\b|--deselect\b)(?!\S*(?:\.py|/|::))\S+)*)\s*$"
    r"|python scripts/verify_local\.py(?:\s+--job\s+verify)?\s*$"
    r"|python scripts/rehearse_release\.py\b)"
)


def _whole_suite_steps() -> dict[tuple[str, str, str], tuple[Any, str, dict[str, Any]]]:
    found = {}
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        workflow = _yaml(path)
        for job, body in workflow.get("jobs", {}).items():
            for step in body.get("steps", []):
                lines = (step.get("run") or "").splitlines()
                if any(_WHOLE_SUITE.match(line.strip()) for line in lines):
                    found[(path.name, job, step.get("name"))] = (workflow, job, step)
    return found


def test_every_whole_suite_ci_step_gives_the_log_check_a_base_or_lets_it_skip() -> None:
    found = _whole_suite_steps()
    assert set(found) == set(_WHOLE_SUITE_STEPS), (
        "the CI steps that run the whole suite changed; classify each in _WHOLE_SUITE_STEPS"
    )
    for key, kind in _WHOLE_SUITE_STEPS.items():
        workflow, job, step = found[key]
        envs = [workflow.get("env"), workflow["jobs"][job].get("env"), step.get("env")]
        named = any("GDMUTANT_LOG_BASE" in (env or {}) for env in envs)
        checkouts = [s for s in workflow["jobs"][job]["steps"] if "checkout" in s.get("uses", "")]
        full = bool(checkouts) and all(s.get("with", {}).get("fetch-depth") == 0 for s in checkouts)
        if kind == "base":
            assert named and full, f"{key} must name the base and check out full history"
        else:
            assert not named, f"{key} names a log base, so a missing one would fail there"


def test_the_whole_suite_pattern_tells_whole_runs_from_narrowed_ones() -> None:
    assert _WHOLE_SUITE.match("uv run pytest")
    assert _WHOLE_SUITE.match("uv run pytest --durations=30")
    assert _WHOLE_SUITE.match("uv run --frozen pytest -q -rfEw -p no:cacheprovider")
    assert _WHOLE_SUITE.match("uv run python scripts/verify_local.py")
    assert _WHOLE_SUITE.match("uv run python scripts/rehearse_release.py")
    assert not _WHOLE_SUITE.match("uv run python scripts/verify_local.py --job license-check")
    assert not _WHOLE_SUITE.match("GDMUTANT_GODOT=godot uv run pytest tests/test_selftest_live.py")
    assert not _WHOLE_SUITE.match('echo "`uv run pytest` ran instead"')
    assert not _WHOLE_SUITE.match("uv run pytest -k cli")


def test_the_env_gated_files_are_the_ones_mutation_runs_leave_out() -> None:
    poodle = tomllib.loads((REPO / "poodle.toml").read_text(encoding="utf-8"))
    ignored = re.findall(r"--ignore=tests/(\S+)", poodle["poodle"]["runner_opts"]["command_line"])
    assert set(ignored) == ENV_GATED


def test_the_narrowing_checks_do_not_reject_a_plain_or_durations_command() -> None:
    assert _rest("uv run pytest --durations=30", "uv run pytest") == ["--durations=30"]
    assert _rest("GDMUTANT_GODOT=godot uv run pytest", "uv run pytest") is None
    assert _WHOLE_RUN.fullmatch("--numprocesses=auto") and _WHOLE_RUN.fullmatch("--numprocesses=4")
    assert not _WHOLE_RUN.fullmatch("tests/test_cli.py")
    assert not _WHOLE_RUN.fullmatch("-k")


# The fixed work that starts no process: pinned by size, so cutting it (as #410 did) and putting it
# back both show here. Sleeps and timeouts are read from the tests' source, so the numbers are the
# same on every machine and checked exactly everywhere.

#: Every change to the fixed-work pins, oldest first: the date, each measure, and why.
WORK_LOG: tuple[tuple[str, dict[str, float], str], ...] = (
    (
        "2026-11-29",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 4.31,
            "seconds of runner timeouts set by tests (literal timeout values)": 727.7,
        },
        "First pins, at the sizes #410 cut the flood tests to.",
    ),
    (
        "2026-11-30",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.86,
            "seconds of runner timeouts set by tests (literal timeout values)": 727.7,
        },
        "GM-74: the pool's feeder-bound test holds its workers instead of sleeping 0.45 s, so a "
        "queue of three per worker fails it every time, not only when the feeder keeps up.",
    ),
    (
        "2026-11-30",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.86,
            "seconds of runner timeouts set by tests (literal timeout values)": 727.7,
            "seconds of wait bounds set by tests (literal wait and wait_for timeouts)": 300.0,
        },
        "GM-74: pins the literal bounds on event, condition and process waits, now 300 s, "
        "including the feeder-bound test's 20 s settle wait, which fails a pool that stops "
        "without settling instead of hanging.",
    ),
    (
        "2026-11-30",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.86,
            "seconds of runner timeouts set by tests (literal timeout values)": 672.7,
            "seconds of wait bounds set by tests (literal wait and wait_for timeouts)": 290.0,
        },
        "GM-51: hangs a mutant causes now fail as kills in seconds instead of timing out at the "
        "self sweep's 45 s hang guard. The refused-command test's timeout drops from 60 s to 5 s "
        "(it is only reached when the refusal is missed). Wait bounds fall by 10 s: the pool "
        "tests' bounded call adds 10 s, and the Ctrl-C-while-starting test waits 10 s instead of "
        "30 s for the stop its worker stands in for.",
    ),
    (
        "2026-12-04",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.86,
            "seconds of runner timeouts set by tests (literal timeout values)": 672.7,
            "seconds of wait bounds set by tests (literal wait and wait_for timeouts)": 300.0,
        },
        "GM-38: the pool tests' 10 s bound moved from tests/test_loop.py to an autouse fixture in "
        "tests/conftest.py, which bounds every pool a test starts, and the measure now reads "
        "conftest.py and the other helper modules beside the tests, not only test_*.py files. "
        "The new empty-queue test adds a 10 s wait, so wait bounds rise from 290 s to 300 s.",
    ),
    (
        "2026-12-04",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.86,
            "seconds of runner timeouts set by tests (literal timeout values)": 703.7,
            "seconds of wait bounds set by tests (literal wait and wait_for timeouts)": 300.0,
        },
        "GM-64: a sleep or timeout that is not a literal now fails the pins instead of counting "
        "as zero, unless it is a test parameter, then its parametrize cases are summed. The one "
        "such timeout, the process-tree test's (30 s and 1 s), is now counted, so runner "
        "timeouts rise from 672.7 s to 703.7 s with no test changed.",
    ),
    (
        "2026-12-04",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.86,
            "seconds of runner timeouts set by tests (literal timeout values)": 703.7,
            "seconds of wait bounds set by tests (literal wait and wait_for timeouts)": 300.8,
        },
        "GM-84: a wait bound that is not a literal is now read (a module constant, or a "
        "parametrize case) or fails the pins with file and line, instead of counting as zero. The "
        "four 0.2 s waits in test_hang_guard.py, which name a module constant, are now counted, so "
        "wait bounds rise from 300.0 s to 300.8 s. Two bounds a test only passes on (the hang "
        "guard's time left, the stand-in queue's own timeout) are listed in _PASSED_ON_BOUNDS "
        "and count nothing.",
    ),
    (
        "2026-12-05",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.06,
            "seconds of runner timeouts set by tests (literal timeout values)": 702.0,
            "seconds of wait bounds set by tests (literal wait and wait_for timeouts)": 300.8,
        },
        "GM-65: the bounded-output tests' real waits are cut. The two quiet-child checks sleep "
        "0.3 s twice instead of 0.5 s twice, the timed-out-children test's timeout drops from "
        "2 s to 1 s, and the process-tree test's timeout from 1 s to 0.3 s. Sleeps fall from "
        "3.86 s to 3.06 s and runner timeouts from 703.7 s to 702.0 s.",
    ),
    (
        "2026-12-06",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.06,
            "seconds of runner timeouts set by tests (literal timeout values)": 702.0,
            "seconds of wait bounds set by tests (literal wait and wait_for timeouts)": 320.8,
        },
        "GM-90: the timed-out-children test starts its 1 s timeout only once the child has said "
        "it is beating, and waits up to 20 s for that line. The 20 s is a guard that ends only "
        "when the child never starts, so wait bounds rise from 300.8 s to 320.8 s.",
    ),
    (
        "2026-12-06",
        {
            "command-runner short-line flood, bytes per stream": 2097152,
            "command-runner long-line flood, MiB": 64,
            "Godot-runner memory flood, lines per stream": 116510,
            "Godot-runner tail flood, lines per stream": 1000,
            "seconds slept by tests (literal time.sleep calls)": 3.06,
            "seconds of runner timeouts set by tests (literal timeout values)": 702.0,
            "seconds of wait bounds set by tests (wait, wait_for, communicate and subprocess "
            "timeouts, and clock deadlines, in parsed code)": 880.8,
        },
        "GM-94: the wait-bounds measure now also reads process waits and polling deadlines, so it "
        "rises from 320.8 s to 880.8 s with no test changed: one communicate timeout (60 s), five "
        "subprocess.run timeouts (420 s), and four deadlines set as a clock plus seconds (80 s). "
        "Code held in strings and run as a child is still not read.",
    ),
)

#: Wait bounds in parsed code only: code held in a string is not read (`_wait_bounds`).
_WAIT_BOUNDS = (
    "seconds of wait bounds set by tests (wait, wait_for, communicate and subprocess timeouts,"
    " and clock deadlines, in parsed code)"
)
_RUNNERS = {"CommandRunner", "run_bounded", "GdUnit4Runner", "GutRunner"}
_WAITS = re.compile(r"\bsleep\(|\b(?:CommandRunner|run_bounded|GdUnit4Runner|GutRunner)\(")


def _measured_sources(tests: Path) -> list[Path]:
    """Every `.py` file under `tests` except the env-gated suites: each test file and each module
    beside them, `conftest.py` included. Its autouse fixtures run in every test, so a wait there is
    fixed work as much as one written in a test (the pool's 10 s bound lives there). A helper is
    read whether or not a counted test imports it, so one that only an env-gated suite uses is
    counted too."""
    return [path for path in sorted(tests.glob("*.py")) if path.name not in ENV_GATED]


_Def = ast.FunctionDef | ast.AsyncFunctionDef


def _owners(nodes: list[ast.AST]) -> dict[int, _Def]:
    """For each syntax node, the innermost function it sits in (nodes outside any are absent).
    `nodes` is ``ast.walk``'s order, a parent before its children, so one pass hands each function
    down to what it holds."""
    owners: dict[int, _Def] = {}
    for node in nodes:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            owners[id(node)] = node
        owner = owners.get(id(node))
        if owner is not None:
            owners.update((id(child), owner) for child in ast.iter_child_nodes(node))
    return owners


def _module_numbers(tree: ast.Module, nodes: list[ast.AST]) -> dict[str, float]:
    """The number constants a module sets once at its top level and binds nowhere else: a name that
    is bound twice, or anywhere else in the module (augmented, in a block or ``for``, a parameter,
    an import, a ``def`` or ``class``, an ``except`` or ``match`` name, a test's local of that
    name), is left out, so a call that uses it is not read. That is stricter than a scope check,
    and it fails loudly."""
    values: dict[str, float] = {}
    for node in tree.body:
        targets = [node.target] if isinstance(node, ast.AnnAssign) else getattr(node, "targets", [])
        value = getattr(node, "value", None)
        for target in targets:
            if (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Constant)
                and isinstance(value.value, int | float)
            ):
                values[target.id] = float(value.value)
    bound: Counter[str] = Counter()
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound[node.id] += 1
        elif isinstance(node, ast.arg):
            bound[node.arg] += 1
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound[node.name] += 1
        elif isinstance(node, ast.alias):
            if node.name == "*":  # a star import may bind any name
                return {}
            bound[(node.asname or node.name).split(".")[0]] += 1
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            bound[node.name] += 1
    return {name: value for name, value in values.items() if bound[name] == 1}


def _literal_waits(tests: Path) -> tuple[float, float]:
    """Seconds of literal ``sleep(...)`` calls, and of literal timeouts given to the runners, in
    every file under `tests` the suite's ratchet counts (`_measured_sources`)."""
    slept = timeouts = 0.0
    for path in _measured_sources(tests):
        source = path.read_text(encoding="utf-8")
        if not _WAITS.search(source):
            continue
        tree = ast.parse(source)
        nodes = list(ast.walk(tree))
        owners = _owners(nodes)
        numbers = _module_numbers(tree, nodes)
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            owner = owners.get(id(node))
            values = []
            if name == "sleep" and node.args:
                slept += _amount(node.args[0], path, node.lineno, owner, numbers)
            if name in _RUNNERS:
                values = [k.value for k in node.keywords if k.arg == "timeout"]
                if name == "run_bounded" and len(node.args) >= 3:
                    values.append(node.args[2])
            timeouts += sum(_amount(value, path, node.lineno, owner, numbers) for value in values)
    return round(slept, 6), round(timeouts, 6)


#: Bounds a test passes on from its caller, that are not a wait of its own, as ``(file, function,
#: source text): (calls, why)``. Each counts as 0 here. The test below fails when the number of
#: calls that match an entry is not `calls`, so a new call that matches is not skipped unseen.
_PASSED_ON_BOUNDS: dict[tuple[str, str, str], tuple[int, str]] = {
    ("hang_guard.py", "_run", "left"): (
        1,
        "the time left until a watch's limit, which is the bound the watch itself carries",
    ),
    ("test_loop.py", "put", "timeout"): (
        1,
        "the caller's own timeout, passed through the stand-in queue's put; the pool tests'"
        " bound on it is the 10 s autouse fixture in conftest.py, counted there",
    ),
}


#: Methods whose bound is a ``timeout=`` keyword or the positional argument at this place: an
#: event's, a condition's or a process's ``wait``, a condition's ``wait_for``, and a process's
#: ``communicate`` (its first argument is the input).
_WAIT_PLACES = {"wait": 0, "wait_for": 1, "communicate": 1}
#: The `subprocess` functions that wait for the child they start. Their bound is ``timeout=``,
#: which they take only by keyword.
_SUBPROCESS_WAITS = frozenset({"run", "call", "check_call", "check_output"})
#: The `time` clocks a polling deadline is set from, as ``<clock>() + seconds``.
_CLOCKS = frozenset({"monotonic", "perf_counter", "time"})


def _spellings(
    nodes: list[ast.AST], module: str, functions: frozenset[str], path: Path
) -> set[str]:
    """How a file spells a call to one of `functions` from `module`, read off its own imports, so
    ``import subprocess as sp`` and ``from time import time`` are found, and a same-named function
    from elsewhere is not. A star import from `module` can bring any of them in under its own
    name, so it fails with file and line rather than count none."""
    spellings: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module:
                    bound = alias.asname or module
                    spellings.update(f"{bound}.{function}" for function in functions)
        elif isinstance(node, ast.ImportFrom) and node.module == module:
            if any(alias.name == "*" for alias in node.names):
                raise ValueError(
                    f"{path.name}:{node.lineno}: `from {module} import *` may bring in a wait or "
                    "a clock under any name, so the WORK_LOG pins cannot count it; import the "
                    "names used"
                )
            spellings.update(
                alias.asname or alias.name for alias in node.names if alias.name in functions
            )
    return spellings


def _is_sum(node: ast.AST) -> TypeGuard[ast.BinOp]:
    return isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)


def _terms(node: ast.expr) -> list[ast.expr]:
    """The terms of a ``+`` chain, however it is grouped: ``a + (b + c)`` gives ``a, b, c``."""
    if _is_sum(node):
        return [*_terms(node.left), *_terms(node.right)]
    return [node]


def _bounds_of(node: ast.AST, spellings: set[str], clocks: set[str], path: Path) -> list[ast.expr]:
    """The bounds `node` sets: the timeout a wait is given, or, for a whole ``+`` chain with a
    clock call among its terms, every other term. A splat (``*args`` up to the bound's place, or
    any ``**opts``) may carry the bound out of sight, so it fails with file and line rather than
    count as no bound."""
    if _is_sum(node):
        terms = _terms(node)
        clock = [t for t in terms if isinstance(t, ast.Call) and ast.unparse(t.func) in clocks]
        return [t for t in terms if not any(t is c for c in clock)] if clock else []
    if not isinstance(node, ast.Call):
        return []
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    place = _WAIT_PLACES.get(name)
    if place is None and ast.unparse(func) not in spellings:
        return []
    starred = place is not None and any(isinstance(a, ast.Starred) for a in node.args[: place + 1])
    if starred or any(k.arg is None for k in node.keywords):
        raise ValueError(
            f"{path.name}:{node.lineno}: `{ast.unparse(node)}` passes a splat that may carry its "
            "bound, so the WORK_LOG pins cannot count it; pass the timeout by name"
        )
    values = [k.value for k in node.keywords if k.arg == "timeout"]
    if place is not None and len(node.args) > place:
        values.append(node.args[place])
    return values


def _wait_bounds(tests: Path) -> tuple[float, Counter[tuple[str, str, str]]]:
    """Seconds of wait bounds (`_bounds_of`) in every file under `tests` the suite's ratchet counts
    (`_measured_sources`), and how many met each `_PASSED_ON_BOUNDS` entry. A wait bound is the
    timeout of a ``wait``, ``wait_for`` or ``communicate`` call or of a `subprocess` call that
    waits for its child, or the seconds of a ``<clock>() + seconds`` deadline, where the clock is
    a `time` function found through the file's imports and every other term of the ``+`` chain
    counts. A bound counts as
    `_amount` reads it: a literal, a parameter's ``parametrize`` cases, or a module constant; one
    it cannot read fails with its file and line, unless it is a listed pass-through.

    Only parsed code is read. A call site counts once, however often a loop runs it. Code held in
    a string and run as a child (a ``-c`` script, a ``sitecustomize``) is not read (GM-94 deferred
    it: most such sleeps are cut short by a parent timeout counted here)."""
    bounds = 0.0
    met: Counter[tuple[str, str, str]] = Counter()
    for path in _measured_sources(tests):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = list(ast.walk(tree))
        owners = _owners(nodes)
        numbers = _module_numbers(tree, nodes)
        spellings = _spellings(nodes, "subprocess", _SUBPROCESS_WAITS, path)
        clocks = _spellings(nodes, "time", _CLOCKS, path)
        # A sum inside a larger sum is read as part of the whole chain, never on its own.
        inner = {
            id(side) for n in nodes if _is_sum(n) for side in (n.left, n.right) if _is_sum(side)
        }
        for node in nodes:
            if id(node) in inner:
                continue
            values = _bounds_of(node, spellings, clocks, path)
            owner = owners.get(id(node))
            for value in values:
                key = (path.name, owner.name if owner else "", ast.unparse(value))
                if key in _PASSED_ON_BOUNDS:
                    met[key] += 1
                else:
                    bounds += _amount(value, path, node.lineno, owner, numbers)
    return round(bounds, 6), met


def _literal_wait_bounds(tests: Path) -> float:
    """Seconds of wait bounds under `tests` (`_wait_bounds`): a wait that ends only at its bound
    costs that long, so a bigger one is more fixed work."""
    return _wait_bounds(tests)[0]


def _parametrized(func: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> list[ast.expr]:
    """The values `func`'s own ``@pytest.mark.parametrize`` gives its parameter `name`, as syntax
    nodes; empty when no decorator on it names `name` with a list of cases."""
    for decorator in func.decorator_list:
        if not (
            isinstance(decorator, ast.Call)
            and ast.unparse(decorator.func).endswith("parametrize")
            and len(decorator.args) >= 2
            and isinstance(decorator.args[1], ast.List | ast.Tuple)
            and not any(k.arg in ("indirect", None) for k in decorator.keywords)  # fixture, splat
        ):
            continue
        names, cases = decorator.args[0], decorator.args[1].elts
        if isinstance(names, ast.Constant) and isinstance(names.value, str):
            wanted = [n.strip() for n in names.value.split(",")]
        elif isinstance(names, ast.List | ast.Tuple):
            wanted = [n.value if isinstance(n, ast.Constant) else "" for n in names.elts]
        else:
            continue
        if name not in wanted:
            continue
        if len(wanted) == 1:
            return list(cases)
        place = wanted.index(name)
        return [
            case.elts[place]
            if isinstance(case, ast.Tuple | ast.List) and len(case.elts) == len(wanted)
            else case
            for case in cases
        ]
    return []


def _rebound(func: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    """Whether `name` is bound again inside `func`, so that at a call in `func` it may not hold the
    value its parametrize cases give: an assignment (plain, augmented, annotated, ``for``,
    ``with ... as``, walrus, a comprehension target), an ``except ... as`` name, an import, a
    ``match`` capture, a nested ``def`` or ``class`` of that name, or a parameter of a function or
    lambda inside it. Only the body is read: `func`'s own parameters and its decorators (an
    ``ids=lambda timeout: ...``) cannot rebind the name at a call in the body."""
    for node in (inner for stmt in func.body for inner in ast.walk(stmt)):
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store):
            return True
        if isinstance(node, ast.arg) and node.arg == name:
            return True
        if isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name == name:
            return True
        if isinstance(node, ast.MatchMapping) and node.rest == name:
            return True
        if isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == name:
            return True
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
            and node.name == name
        ):
            return True
    return False


def _amount(
    node: ast.expr,
    path: Path,
    line: int,
    owner: _Def | None,
    numbers: dict[str, float],
) -> float:
    """Seconds a sleep, timeout or wait bound adds: its value when a literal number. When it is a
    parameter of the test around it, the sum of the literals that test's own
    ``@pytest.mark.parametrize`` gives it (every case runs). When it is a module constant bound
    nowhere else (`_module_numbers`), that constant. Anything else fails: counting it as zero
    would let a longer wait pass the pins unseen, and so would trusting a
    parameter the test has rebound (`_rebound`)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
        return float(node.value)
    if isinstance(node, ast.Name) and owner is not None and not _rebound(owner, node.id):
        cases = _parametrized(owner, node.id)
        if cases and all(
            isinstance(c, ast.Constant) and isinstance(c.value, int | float) for c in cases
        ):
            return float(sum(c.value for c in cases if isinstance(c, ast.Constant)))
    if isinstance(node, ast.Name) and node.id in numbers:
        return numbers[node.id]
    raise ValueError(
        f"{path.name}:{line}: the wait, sleep or timeout `{ast.unparse(node)}` is not a literal "
        "number, a module constant, or a parameter whose @pytest.mark.parametrize cases are all "
        "literal numbers, so the WORK_LOG pins cannot count it"
    )


def _constants(path: Path) -> dict[str, float]:
    """A test module's top-level number constants, read from its source rather than imported, so a
    copy of the file can be measured too. Only ``+``, ``-`` and ``*`` of numbers are understood."""

    def value(node: ast.expr) -> float:
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult | ast.Add | ast.Sub):
            left, right = value(node.left), value(node.right)
            if isinstance(node.op, ast.Mult):
                return left * right
            return left + right if isinstance(node.op, ast.Add) else left - right
        raise ValueError(ast.dump(node))

    found = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                with contextlib.suppress(ValueError):  # not a number: not a size
                    found[target.id] = value(node.value)
    return found


def measured_work(tests: Path = TESTS) -> dict[str, float]:
    """Each fixed-work measure `WORK_LOG` pins, read from the test sources under `tests`. A missing
    constant fails loudly: a pin whose input vanished must not pass by reading nothing."""
    command = _constants(tests / "test_bounded_output.py")
    godot = _constants(tests / "test_godot_runner_output.py")
    slept, timeouts = _literal_waits(tests)
    return {
        "command-runner short-line flood, bytes per stream": command["_PEAK_BOUND"],
        "command-runner long-line flood, MiB": command["_FLOOD_MB"],
        "Godot-runner memory flood, lines per stream": godot["_FLOOD_MB"] * godot["_CHUNK_LINES"],
        "Godot-runner tail flood, lines per stream": godot["_TAIL_FLOOD_LINES"],
        "seconds slept by tests (literal time.sleep calls)": slept,
        "seconds of runner timeouts set by tests (literal timeout values)": timeouts,
        _WAIT_BOUNDS: _literal_wait_bounds(tests),
    }


def work_problems(measured: dict[str, float], committed: dict[str, float]) -> list[str]:
    """Each measure that differs from its committed value, as a line for the failure message."""
    assert measured.keys() == committed.keys(), "a fixed-work measure was added or dropped"
    return [
        f"{name}: {measured[name]}, committed {committed[name]}"
        for name in committed
        if measured[name] != committed[name]
    ]


def test_the_suite_does_the_fixed_work_its_log_says() -> None:
    problems = work_problems(measured_work(), WORK_LOG[-1][1])
    assert not problems, (
        "the suite's fixed work changed; if that is meant, add a WORK_LOG line in "
        "tests/test_speed_budget.py that says why:\n" + "\n".join(problems)
    )


# Every work-count log: a change carries its reason, and a line once on main is never rewritten.


def _logs() -> dict[str, tuple[Path, tuple[Any, ...]]]:
    import test_selftest_live as live

    here = Path(__file__)
    stats_script = REPO / "scripts" / "check_mutmut_stats.py"
    spec = importlib.util.spec_from_file_location("check_mutmut_stats", stats_script)
    assert spec and spec.loader
    stats_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stats_check)
    return {
        "RATCHET_LOG": (here, RATCHET_LOG),
        "WORK_LOG": (here, WORK_LOG),
        "RUNS_LOG": (Path(live.__file__), live.RUNS_LOG),
        "TIMEOUTS_LOG": (stats_script, stats_check.TIMEOUTS_LOG),
    }


@pytest.mark.parametrize("name", ["RATCHET_LOG", "WORK_LOG", "RUNS_LOG", "TIMEOUTS_LOG"])
def test_every_change_to_a_work_count_says_why(name: str) -> None:
    _, log = _logs()[name]
    latest = (datetime.now(UTC) + timedelta(hours=14)).date()  # the latest date anywhere now
    assert log_problems(name, log, latest) == []


def log_problems(name: str, log: tuple[Any, ...], latest: date) -> list[str]:
    """What breaks the rule every work-count log keeps: not empty, oldest first, nothing dated
    after `latest`, every line changes a number, every line gives a reason."""
    if not log:
        return [f"{name} is empty"]
    problems = []
    dates = [date.fromisoformat(line[0]) for line in log]
    if dates != sorted(dates):
        problems.append(f"{name} is not oldest first")
    if dates[-1] > latest:
        problems.append(f"{name}'s last line is dated {dates[-1]}, after today")
    for before, after in zip(log, log[1:], strict=False):
        if before[1:-1] == after[1:-1]:
            problems.append(f"the {after[0]} line of {name} changes no number")
    if not all(len(line[-1].split()) >= 3 for line in log):
        problems.append(f"every {name} line needs a reason")
    return problems


def test_a_log_line_dated_after_today_or_changing_nothing_is_rejected() -> None:
    today = date(2026, 11, 29)
    good = (("2026-11-29", 16, 27, "First count of both."),)
    assert log_problems("RUNS_LOG", good, today) == []
    future = (*good, ("2026-11-30", 18, 27, "Tomorrow's count, today."))
    assert log_problems("RUNS_LOG", future, today) == [
        "RUNS_LOG's last line is dated 2026-11-30, after today"
    ]
    same = (*good, ("2026-11-29", 16, 27, "No change at all."))
    assert log_problems("RUNS_LOG", same, today) == [
        "the 2026-11-29 line of RUNS_LOG changes no number"
    ]


def _assigned(source: str, name: str) -> Any:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.AnnAssign | ast.Assign):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                assert node.value is not None
                return ast.literal_eval(node.value)
    return ()


def log_base() -> str:
    """The commit the log history check compares against: ``GDMUTANT_LOG_BASE`` when set (CI's
    Verify step sets it to a pull request's base, or to the commit main was at before a push),
    else ``origin/main``. An all-zero commit (the "before" of a new branch) counts as unset."""
    base = os.environ.get("GDMUTANT_LOG_BASE", "").strip()
    return base if base.strip("0") else "origin/main"


def missing_base(base: str, named: bool) -> tuple[str, str]:
    """What the log history check does when git has no `base`. It fails only when the base was
    `named` (``GDMUTANT_LOG_BASE`` set, as ci.yml's Verify does with a full-history checkout): a
    skip there would check nothing. Every other whole-suite run (publish.yml's verify jobs, the
    release rehearsal, mutation.yml, a local run) may have no base, and skips, saying so."""
    if named:
        return "fail", (
            f"GDMUTANT_LOG_BASE names {base}, but git cannot read it; the job that sets it must "
            "check out full history (fetch-depth: 0)"
        )
    return "skip", f"this checkout has no {base} to compare with"


#: Logs that moved to another file or were renamed, as ``(name, path now): (name, path at the
#: base)``, so the history check compares each with where it was. Empty until one moves.
MOVED_LOGS: dict[tuple[str, str], tuple[str, str]] = {}


def _log_names(source: str) -> list[str]:
    """The top-level work-count log constants in `source`: each name ending ``_LOG`` that a
    statement at module level assigns, read from the syntax tree, so a line of a docstring or a
    comment that looks like an assignment is not one."""
    names = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.AnnAssign | ast.Assign):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            names += [
                t.id
                for t in targets
                if isinstance(t, ast.Name) and re.fullmatch(r"[A-Z][A-Z0-9_]*_LOG", t.id)
            ]
    return names


def _closed_pipe(error: OSError) -> bool:
    """Whether `error` is a write to a pipe whose reader has exited: ``BrokenPipeError`` (EPIPE)
    on POSIX, and on Windows an ``OSError`` with EINVAL, which is what that write raises there."""
    return isinstance(error, BrokenPipeError) or error.errno in (errno.EPIPE, errno.EINVAL)


def _read_base(base: str, extra: tuple[str, ...] = ()) -> dict[str, str] | None:
    """Every test file at `base`, and each file `extra` names that the base has, by path, or None
    when git has no `base`.

    One ``git cat-file --batch`` process, asked one object at a time, so the suite's launch count
    is the same whatever the checkout holds: the base itself, then its ``tests`` tree, then each
    Python file that tree lists, then each of `extra`."""
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=REPO,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def ask(name: str) -> bytes | None:
        try:
            proc.stdin.write(f"{name}\n".encode())
            proc.stdin.flush()
        except OSError as error:  # git stopped at once: outside a repository, it exits 128
            if not _closed_pipe(error):
                raise
            return None
        header = proc.stdout.readline().split()
        if len(header) != 3:  # "<name> missing", or git stopped
            return None
        data = proc.stdout.read(int(header[2]))
        proc.stdout.read(1)  # the newline after each object
        return data

    try:
        if ask(base) is None:
            return None
        tree = ask(f"{base}:tests") or b""
        files = {}
        while tree:
            entry, _, rest = tree.partition(b"\0")
            tree = rest[20:]  # each entry is "<mode> <name>\0" and a 20-byte object id
            mode, _, name = entry.partition(b" ")
            if name.endswith(b".py") and not mode.startswith(b"4"):
                path = f"tests/{name.decode()}"
                source = ask(f"{base}:{path}")
                if source is not None:
                    files[path] = source.decode("utf-8", errors="replace")
        for path in extra:
            source = ask(f"{base}:{path}")
            if source is not None:
                files[path] = source.decode("utf-8", errors="replace")
        return files
    finally:
        try:
            proc.stdin.close()
        except OSError as error:  # closing flushes, and git may be gone
            if not _closed_pipe(error):
                raise
        proc.wait(timeout=60)


def history_problems(
    base_files: dict[str, str],
    logs: dict[str, tuple[str, tuple[Any, ...]]],
    moved: dict[tuple[str, str], tuple[str, str]] = MOVED_LOGS,
) -> list[str]:
    """What breaks "a log only grows" against the base's test files.

    Each log here is compared with the same log at the base, found by its name and file, or by
    `moved`. A log the base does not have at all is new and passes. A log the base does have that
    no log here continues (it moved, or its constant was renamed) fails: without that, a move
    would compare against nothing and pass whatever it rewrote."""
    at_base = {
        (name, path): _assigned(source, name)
        for path, source in base_files.items()
        for name in _log_names(source)
    }
    continued = set()
    problems = []
    for name, (path, log) in logs.items():
        where = moved.get((name, path), (name, path))
        if where in at_base:
            continued.add(where)
            old = at_base[where]
            if tuple(log[: len(old)]) != tuple(old):
                problems.append(
                    f"{name} rewrites a line that {where[1]} has at the base; add a new "
                    "line instead"
                )
    for name, path in sorted(at_base.keys() - continued):
        problems.append(
            f"the base has {name} in {path}, and no log here continues it; if it moved or was "
            "renamed, name its old place in MOVED_LOGS in tests/test_speed_budget.py"
        )
    return problems


def test_no_work_count_log_line_on_main_is_rewritten() -> None:
    """A log only grows: each one at the base (`log_base`) must be the start of the one here."""
    if launch_budget.mutation_copy(REPO):
        pytest.skip("a mutation tool's copy of the tree has no history to compare with")
    base = log_base()
    logs = {name: (path.relative_to(REPO).as_posix(), log) for name, (path, log) in _logs().items()}
    # A log kept outside tests/ (the sweep's, in its script) is read at the base by its own path.
    outside = tuple(sorted({path for path, _ in logs.values() if not path.startswith("tests/")}))
    base_files = _read_base(base, outside)
    if base_files is None:
        outcome, why = missing_base(base, bool(os.environ.get("GDMUTANT_LOG_BASE", "").strip("0 ")))
        if outcome == "fail":
            pytest.fail(why)
        pytest.skip(why)
    assert outside == ("scripts/check_mutmut_stats.py",)
    assert history_problems(base_files, logs) == [], f"against {base}"


_ON_MAIN = {"tests/test_selftest_live.py": 'RUNS_LOG = (("2026-11-29", 16, 27, "First count."),)'}
_REWRITTEN = (("2026-11-29", 99, 99, "Rewritten in place."),)


def test_a_log_moved_to_another_file_cannot_rewrite_its_history() -> None:
    """The move a lookup by today's file and name would miss: the log is gone from where the
    base has it, so the comparison would be with nothing."""
    moved = {"RUNS_LOG": ("tests/live_counts.py", _REWRITTEN)}
    assert history_problems(_ON_MAIN, moved, moved={}) == [
        "the base has RUNS_LOG in tests/test_selftest_live.py, and no log here continues it; if "
        "it moved or was renamed, name its old place in MOVED_LOGS in tests/test_speed_budget.py"
    ]
    named = {("RUNS_LOG", "tests/live_counts.py"): ("RUNS_LOG", "tests/test_selftest_live.py")}
    assert history_problems(_ON_MAIN, moved, moved=named) == [
        "RUNS_LOG rewrites a line that tests/test_selftest_live.py has at the base; add a new "
        "line instead"
    ]


def test_the_sweeps_timeout_log_in_its_script_cannot_rewrite_its_history() -> None:
    """The log outside tests/: read at the base by its own path, it only grows there too."""
    script = "scripts/check_mutmut_stats.py"
    first = ("2026-12-04", 3, "First cap here.")
    at_base = {script: f"TIMEOUTS_LOG: tuple = ({first!r},)\n"}
    raised = ((first[0], 5, "Rewritten in place."),)
    assert history_problems(at_base, {"TIMEOUTS_LOG": (script, raised)}, moved={}) == [
        f"TIMEOUTS_LOG rewrites a line that {script} has at the base; add a new line instead"
    ]
    grown = (first, ("2026-12-05", 5, "Two more accepted."))
    assert history_problems(at_base, {"TIMEOUTS_LOG": (script, grown)}, moved={}) == []


def test_log_names_are_read_from_the_syntax_tree_not_the_text() -> None:
    source = (
        '"""Notes.\nDOC_LOG = 1\n"""\n'
        "# COMMENT_LOG = 2\n"
        "A_LOG: tuple = ()\n"
        "B_LOG = C_LOG = ()\n"
        "def f():\n    INNER_LOG = 3\n"
        "X = (\n    1,\n)\nLOWER_log = 4\n"
    )
    assert _log_names(source) == ["A_LOG", "B_LOG", "C_LOG"]
    at_base = {"tests/t.py": source}
    assert history_problems(at_base, {}, moved={}) == [
        f"the base has {name} in tests/t.py, and no log here continues it; if it moved or was "
        "renamed, name its old place in MOVED_LOGS in tests/test_speed_budget.py"
        for name in ("A_LOG", "B_LOG", "C_LOG")
    ]


#: What a write to a pipe whose reader exited raises: BrokenPipeError on POSIX, and on Windows an
#: OSError with EINVAL (seen with a real `git cat-file --batch` outside a repository).
_CLOSED_PIPES = [BrokenPipeError(), OSError(errno.EINVAL, "Invalid argument")]


@pytest.mark.parametrize("closed", _CLOSED_PIPES, ids=["EPIPE", "EINVAL"])
@pytest.mark.parametrize("breaks", ["write", "flush"])
def test_a_base_read_whose_pipe_breaks_is_none(
    monkeypatch: pytest.MonkeyPatch, breaks: str, closed: OSError
) -> None:
    """Git exits at once outside a repository, so the question meets a closed pipe: on the write,
    or on the flush that sends it. Either way there is no base, not a crash."""
    events: list[tuple[str, Any]] = []

    class Pipe:
        def write(self, data: bytes) -> int:
            events.append(("write", data))
            if breaks == "write":
                raise closed
            return len(data)

        def flush(self) -> None:
            events.append(("flush", None))
            raise closed

        def close(self) -> None:
            events.append(("close", None))
            raise closed  # closing flushes whatever is left

    def never_read() -> bytes:
        raise AssertionError("nothing is read from a pipe that broke")

    class Git:
        stdin = Pipe()
        stdout = SimpleNamespace(readline=never_read)

        def wait(self, timeout: int) -> int:
            events.append(("wait", timeout))
            return 128

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: Git())
    assert _read_base("origin/main") is None
    asked = [("write", b"origin/main\n")] + ([("flush", None)] if breaks == "flush" else [])
    assert events == [*asked, ("close", None), ("wait", 60)]


def test_a_base_read_still_fails_on_an_error_that_is_not_a_closed_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Pipe:
        def write(self, data: bytes) -> int:
            raise PermissionError(errno.EACCES, "Permission denied")

        def close(self) -> None:
            pass

    class Git:
        stdin = Pipe()
        stdout = SimpleNamespace()

        def wait(self, timeout: int) -> int:
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: Git())
    with pytest.raises(PermissionError):
        _read_base("origin/main")


def test_a_renamed_log_is_caught_and_a_new_one_passes() -> None:
    renamed = {"LIVE_RUNS_LOG": ("tests/test_selftest_live.py", _REWRITTEN)}
    assert history_problems(_ON_MAIN, renamed, moved={})[0].startswith(
        "the base has RUNS_LOG in tests/test_selftest_live.py"
    )
    grown = (*(("2026-11-29", 16, 27, "First count."),), ("2026-11-29", 18, 27, "Two more."))
    kept = {"RUNS_LOG": ("tests/test_selftest_live.py", grown)}
    new = {"NEW_LOG": ("tests/test_new.py", (("2026-11-29", 1, "A new count."),))}
    assert history_problems(_ON_MAIN, {**kept, **new}, moved={}) == []


def test_a_missing_log_base_fails_only_where_it_was_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert missing_base("a" * 40, named=True)[0] == "fail"
    assert missing_base("origin/main", named=False)[0] == "skip"
    monkeypatch.setenv("GDMUTANT_LOG_BASE", "a" * 40)
    assert log_base() == "a" * 40
    monkeypatch.setenv("GDMUTANT_LOG_BASE", "0" * 40)  # a new branch's "before"
    assert log_base() == "origin/main"
    monkeypatch.delenv("GDMUTANT_LOG_BASE")
    assert log_base() == "origin/main"


# Each guard's own regression, kept as a test, so a change that stops a guard tripping fails here.


def _whole_run_session(items: list[str]) -> Any:
    config = SimpleNamespace(
        # A real checkout's root, whatever tree this test itself runs from. REPO would be mutmut's
        # `mutants/` copy during a mutation sweep, where the ratchet rightly stands down, so the
        # replay would never trip and the sweep's baseline would fail (AGENTS.md, recurring bug
        # three).
        rootpath=REPO / "a-checkout",
        args=["tests"],
        args_source=pytest.Config.ArgsSource.TESTPATHS,
        getoption=lambda name, default=None: default,
    )
    return SimpleNamespace(
        config=config,
        items=[SimpleNamespace(nodeid=n) for n in items],
        exitstatus=pytest.ExitCode.OK,
        testsfailed=0,
    )


def test_the_old_flood_tests_extra_launches_fail_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The suite leg's regression, through conftest's real session-end hook: a whole run that
    starts the committed processes passes, and the same run plus eight flood cases that each start
    one more python fails, by eight."""
    import conftest

    def counted(extra: int) -> LaunchCounter:
        counter = LaunchCounter()
        counter.collected = {"tests/test_cli.py::t"}
        counter.current = "tests/test_cli.py::t"
        for _ in range(RATCHET["tests"]):
            counter.audit("subprocess.Popen", ("git", ["git", "status"], None, None))
        for _ in range(RATCHET["gdmutant"]):
            counter.audit("subprocess.Popen", ("py", ["py", "-m", "gdmutant.cli"], None, None))
        with counter.once_per_process("a template"):
            for _ in range(RATCHET["once"]):
                counter.audit("subprocess.Popen", ("git", ["git", "init"], None, None))
        for case in range(extra):
            counter.current = f"tests/test_bounded_output.py::test_a_flooded_run[{case}]"
            counter.audit("subprocess.Popen", ("py", ["python", "-c", "flood"], None, None))
        return counter

    monkeypatch.setenv("CI", "true")
    for extra, status in ((0, pytest.ExitCode.OK), (8, pytest.ExitCode.TESTS_FAILED)):
        monkeypatch.setattr(conftest, "COUNTER", counted(extra))
        monkeypatch.setattr(conftest, "_VERDICT", [])
        session = _whole_run_session(["tests/test_cli.py::t"])
        conftest.pytest_sessionfinish(session)
        assert session.exitstatus == status, conftest._VERDICT
    over = f"processes the tests started on {_PLATFORM}: {RATCHET['tests'] + 8}, over the committed"
    assert any(
        line.startswith(f"FAILED: {over} {RATCHET['tests']} by 8.") for line in conftest._VERDICT
    )


#: Two fixture test files with #410's flood sizes, sleeps and timeout, before and after its cut.
_BEFORE_410 = {
    "test_bounded_output.py": (
        "_PEAK_BOUND = 4 * 1024 * 1024\n_FLOOD_MB = 64\n"
        "time.sleep(1.0)\ntime.sleep(1.0)\nCommandRunner(x, timeout=5)\n"
    ),
    "test_godot_runner_output.py": (
        "_FLOOD_MB = 16\n_CHUNK_LINES = 58255\n_TAIL_FLOOD_LINES = 58255\n"
    ),
}
_AFTER_410 = {
    "test_bounded_output.py": (
        "_PEAK_BOUND = 2 * 1024 * 1024\n_FLOOD_MB = 64\n"
        "time.sleep(0.5)\ntime.sleep(0.5)\nCommandRunner(x, timeout=2)\n"
    ),
    "test_godot_runner_output.py": (
        "_FLOOD_MB = 2\n_CHUNK_LINES = 58255\n_TAIL_FLOOD_LINES = 1000\n"
    ),
}


def test_undoing_410s_flood_cut_fails_the_work_pins(tmp_path: Path) -> None:
    """The regression the launch count cannot see: #410 cut flood sizes, sleeps and a timeout and
    started no fewer processes. Putting them back changes five pins, each named."""
    measured = {}
    for name, files in (("after", _AFTER_410), ("before", _BEFORE_410)):
        (tmp_path / name).mkdir()
        for file, source in files.items():
            (tmp_path / name / file).write_text(source, encoding="utf-8")
        measured[name] = measured_work(tmp_path / name)
    assert work_problems(measured["after"], measured["after"]) == []
    assert work_problems(measured["before"], measured["after"]) == [
        "command-runner short-line flood, bytes per stream: 4194304, committed 2097152",
        "Godot-runner memory flood, lines per stream: 932080, committed 116510",
        "Godot-runner tail flood, lines per stream: 58255, committed 1000",
        "seconds slept by tests (literal time.sleep calls): 2.0, committed 1.0",
        "seconds of runner timeouts set by tests (literal timeout values): 5.0, committed 2.0",
    ]


def test_wait_bounds_count_literal_wait_and_wait_for_timeouts(tmp_path: Path) -> None:
    source = "".join(
        f"{line}\n"
        for line in (
            "done.wait(5)",
            "state.wait_for(ready, 20.0)",
            "proc.wait(timeout=60)",
            "state.wait_for(ready, timeout=1.5)",
            "state.wait_for(ready)",
            "done.wait()",
        )
    )
    (tmp_path / "test_waits.py").write_text(source, encoding="utf-8")
    assert _literal_wait_bounds(tmp_path) == 86.5


@pytest.mark.parametrize(
    "call",
    ["time.sleep(delay)", "CommandRunner(x, timeout=limit)", "run_bounded(c, d, limit)"],
)
def test_a_sleep_or_timeout_that_is_not_a_literal_fails_the_work_pins(
    tmp_path: Path, call: str
) -> None:
    (tmp_path / "test_waits.py").write_text(f"{call}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"test_waits\.py:1: .* is not a literal number"):
        _literal_waits(tmp_path)
    (tmp_path / "test_waits.py").write_text(call.replace("limit", "2").replace("delay", "2"))
    assert sum(_literal_waits(tmp_path)) == 2.0


def test_a_parameter_timeout_is_found_through_other_decorators_and_name_forms(
    tmp_path: Path,
) -> None:
    """Decorators that are not the matching `parametrize` come first or in between: each is passed
    over, not the end of the search."""
    source = (
        "import pytest\n"
        "@pytest.mark.slow\n"
        "@pytest.mark.parametrize(NAMES, [1])\n"
        '@pytest.mark.parametrize("other", [100])\n'
        '@pytest.mark.parametrize("script, timeout", [("a", 4), ("b", 5)])\n'
        "def test_a(script, other, timeout):\n    run_bounded(c, d, timeout)\n"
    )
    (tmp_path / "test_p.py").write_text(source)
    assert _literal_waits(tmp_path) == (0.0, 9.0)


def test_an_ids_lambda_taking_the_parameters_name_does_not_rebind_it(tmp_path: Path) -> None:
    source = (
        "import pytest\n"
        "@pytest.mark.parametrize('timeout', [1, 2], ids=lambda timeout: f'{timeout}s')\n"
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n"
    )
    (tmp_path / "test_p.py").write_text(source)
    assert _literal_waits(tmp_path) == (0.0, 3.0)


def test_a_parameter_timeout_is_summed_from_its_own_parametrize_cases(tmp_path: Path) -> None:
    source = (
        "import pytest\n"
        '@pytest.mark.parametrize(("script", "timeout"), [("a", 30.0), ("b", 1)])\n'
        "def test_a(script, timeout):\n    run_bounded(c, d, timeout)\n"
        '@pytest.mark.parametrize("t", [2, 3])\n'
        "def test_b(t):\n    CommandRunner(x, timeout=t)\n"
    )
    (tmp_path / "test_p.py").write_text(source)
    assert _literal_waits(tmp_path) == (0.0, 36.0)


@pytest.mark.parametrize(
    "source",
    [
        # a parameter nothing gives cases
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n",
        # a case that is not a number
        "@pytest.mark.parametrize('timeout', [1, LIMIT])\n"
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n",
        # cases for another parameter
        "@pytest.mark.parametrize('other', [1])\n"
        "def test_a(other, timeout):\n    run_bounded(c, d, timeout)\n",
        # cases that go to a fixture of that name, which returns what the test gets
        "@pytest.mark.parametrize('timeout', [1], indirect=True)\n"
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n",
        "@pytest.mark.parametrize('timeout', [1], indirect=['timeout'])\n"
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n",
        # a ** splat, which may carry indirect
        "@pytest.mark.parametrize('timeout', [1], **{'indirect': True})\n"
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n",
        "@pytest.mark.parametrize('timeout', [1], **opts)\n"
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n",
        # cases given by keyword, which are not read
        "@pytest.mark.parametrize('timeout', argvalues=[1])\n"
        "def test_a(timeout):\n    run_bounded(c, d, timeout)\n",
        # a case that is not a plain tuple of values
        "@pytest.mark.parametrize(('a', 'timeout'), [pytest.param(1, 2)])\n"
        "def test_a(a, timeout):\n    run_bounded(c, d, timeout)\n",
        # cases on the outer test, not the inner function the call is in
        "@pytest.mark.parametrize('timeout', [1])\n"
        "def test_a():\n    def inner(timeout):\n        run_bounded(c, d, timeout)\n",
    ],
)
def test_a_timeout_no_parametrize_resolves_fails_with_file_and_line(
    tmp_path: Path, source: str
) -> None:
    (tmp_path / "test_p.py").write_text(source)
    with pytest.raises(ValueError, match=r"test_p\.py:\d: .*not a literal number"):
        _literal_waits(tmp_path)


_HEAD = "@pytest.mark.parametrize('timeout', [1])\ndef test_a(timeout):\n"
_CALL = "    run_bounded(c, d, timeout)\n"


@pytest.mark.parametrize(
    "body",
    [
        "    timeout = 999\n" + _CALL,
        "    timeout += 999\n" + _CALL,
        "    timeout: float = 999\n" + _CALL,
        "    for timeout in (999,):\n        pass\n" + _CALL,
        "    with open('f') as timeout:\n        pass\n" + _CALL,
        "    (timeout := 999)\n" + _CALL,
        "    try:\n        pass\n    except OSError as timeout:\n        pass\n" + _CALL,
        "    [0 for timeout in (999,)]\n" + _CALL,
        "    import time as timeout\n" + _CALL,
        "    import timeout\n" + _CALL,
        "    import timeout.sub\n" + _CALL,
        "    match {}:\n        case {**timeout}:\n            pass\n" + _CALL,
        "    match 1:\n        case int() as timeout:\n            pass\n" + _CALL,
        "    def timeout():\n        pass\n" + _CALL,
        "    f = lambda timeout: run_bounded(c, d, timeout)\n    f(999)\n",
        "    def inner(timeout):\n        pass\n" + _CALL,
    ],
    ids=[
        "assign",
        "augmented",
        "annotated",
        "for",
        "with",
        "walrus",
        "except",
        "comprehension",
        "import",
        "import-plain",
        "import-dotted-first",
        "match-mapping-rest",
        "match",
        "def",
        "lambda",
        "inner-def",
    ],
)
def test_a_parameter_the_test_rebinds_is_not_counted_from_its_cases(
    tmp_path: Path, body: str
) -> None:
    """The cases give the value the test starts with, not the one it passes on."""
    (tmp_path / "test_p.py").write_text(_HEAD + body)
    with pytest.raises(ValueError, match=r"test_p\.py:\d+: .*not a literal number"):
        _literal_waits(tmp_path)


def test_names_the_test_leaves_alone_do_not_hide_a_parameter(tmp_path: Path) -> None:
    body = (
        "    other = 5\n    f = lambda x: x\n    for i in (1,):\n        pass\n"
        "    import pkg.timeout\n    import os.path as timeouts\n"
        "    match 1:\n        case [*rest]:\n            pass\n" + _CALL
    )
    (tmp_path / "test_p.py").write_text(_HEAD + body)
    assert _literal_waits(tmp_path) == (0.0, 1.0)


def test_raising_a_parametrized_timeout_changes_the_work_pins(tmp_path: Path) -> None:
    """The suite's own process-tree test is parametrized with a 30 s timeout. Raising that to
    300 s in a copy must show in the runner-timeouts pin, with nothing copied by hand."""
    key = "seconds of runner timeouts set by tests (literal timeout values)"
    measured = {}
    for name, seconds in (("same", "30.0"), ("raised", "300.0")):
        (tmp_path / name).mkdir()
        for file in ("test_bounded_output.py", "test_godot_runner_output.py"):
            source = (TESTS / file).read_text(encoding="utf-8")
            if file == "test_bounded_output.py":
                assert '("pass", 30.0)' in source
                source = source.replace('("pass", 30.0)', f'("pass", {seconds})')
            (tmp_path / name / file).write_text(source, encoding="utf-8")
        measured[name] = measured_work(tmp_path / name)
    assert work_problems(measured["same"], measured["same"]) == []
    problems = work_problems(measured["raised"], measured["same"])
    assert [problem.split(":")[0] for problem in problems] == [key]
    assert measured["raised"][key] - measured["same"][key] == pytest.approx(270.0)


def test_a_wait_bound_that_is_not_a_literal_fails_with_file_and_line(tmp_path: Path) -> None:
    for call in ("done.wait(limit)", "state.wait_for(ready, limit)", "proc.wait(timeout=limit)"):
        (tmp_path / "test_waits.py").write_text(f"def test_a():\n    {call}\n")
        with pytest.raises(ValueError, match=r"test_waits\.py:2: .*`limit` is not a literal"):
            _literal_wait_bounds(tmp_path)


def test_a_wait_bound_a_test_parameter_takes_is_summed_from_its_cases(tmp_path: Path) -> None:
    source = (
        "import pytest\n"
        "@pytest.mark.parametrize('limit', [2, 3.5])\n"
        "def test_a(limit):\n    done.wait(limit)\n    state.wait_for(ready, timeout=limit)\n"
    )
    (tmp_path / "test_waits.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 11.0


def test_a_wait_bound_the_test_rebinds_or_hands_to_a_fixture_fails(tmp_path: Path) -> None:
    deco = "@pytest.mark.parametrize('limit', [2]{extra})\n"
    head = "import pytest\n" + deco + "def test_a(limit):\n"
    for extra, body in (
        ("", "    limit = 900\n    done.wait(limit)\n"),
        (", indirect=True", "    done.wait(limit)\n"),
        (", **opts", "    done.wait(limit)\n"),
    ):
        (tmp_path / "test_waits.py").write_text(head.format(extra=extra) + body)
        with pytest.raises(ValueError, match=r"test_waits\.py:\d+: "):
            _literal_wait_bounds(tmp_path)


def test_a_module_constant_is_counted_where_nothing_hides_it(tmp_path: Path) -> None:
    source = "GRACE = 0.25\n\ndef test_a():\n    done.wait(GRACE)\n    sleep(GRACE)\n"
    (tmp_path / "test_waits.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 0.25
    assert _literal_waits(tmp_path) == (0.25, 0.0)


@pytest.mark.parametrize(
    "source",
    [
        "GRACE = 1\nGRACE = 2\ndef test_a():\n    done.wait(GRACE)\n",  # set twice
        "GRACE = 1\ndef set_it():\n    global GRACE\n    GRACE = 9\ndef test_a():\n"
        "    done.wait(GRACE)\n",  # changed through global
        "GRACE = 1\ndef test_a(GRACE):\n    done.wait(GRACE)\n",  # a parameter of that name
        "GRACE = 1\ndef test_a():\n    GRACE = 9\n    done.wait(GRACE)\n",  # rebound in the test
        "GRACE = 0.2\nGRACE += 100\ndef test_a():\n    done.wait(GRACE)\n",  # augmented
        "GRACE = 0.2\nif True:\n    GRACE = 100\ndef test_a():\n    done.wait(GRACE)\n",
        "GRACE = 0.2\nfor GRACE in (100,):\n    pass\ndef test_a():\n    done.wait(GRACE)\n",
        "GRACE = 0.2\ndef test_a():\n    GRACE = 100\n    def inner():\n        done.wait(GRACE)\n"
        "    inner()\n",  # the enclosing test rebinds it
        "import GRACE\nGRACE = 1\ndef test_a():\n    done.wait(GRACE)\n",  # imported too
        "GRACE = 1\ndef GRACE():\n    pass\ndef test_a():\n    done.wait(GRACE)\n",  # a def
        "GRACE = 1\nclass GRACE:\n    pass\ndef test_a():\n    done.wait(GRACE)\n",  # a class
        "GRACE = 1\ndef f():\n    try:\n        pass\n    except OSError as GRACE:\n        pass\n"
        "def test_a():\n    done.wait(GRACE)\n",  # an except name
        "GRACE = 1\ndef f(GRACE):\n    pass\ndef test_a():\n    done.wait(GRACE)\n",  # a parameter
        "GRACE = 1\ndef f():\n    def GRACE(): pass\ndef test_a():\n    done.wait(GRACE)\n",
        "GRACE = 1\ndef f():\n    import GRACE\ndef test_a():\n    done.wait(GRACE)\n",
        "import GRACE.sub\nGRACE = 1\ndef test_a():\n    done.wait(GRACE)\n",  # dotted import
        "GRACE = 1\nmatch 1:\n    case int() as GRACE:\n        pass\ndef test_a():\n"
        "    done.wait(GRACE)\n",  # a match name
        "GRACE = 1\nmatch 1:\n    case [*GRACE]:\n        pass\ndef test_a():\n"
        "    done.wait(GRACE)\n",  # a starred match name
        "GRACE = compute()\ndef test_a():\n    done.wait(GRACE)\n",  # not a number
        "def test_a():\n    done.wait(GRACE)\n",  # not set at all
        "GRACE = 0.2\nfrom helpers import *\ndef test_a():\n    done.wait(GRACE)\n",  # a star
    ],
)
def test_a_module_constant_that_may_not_hold_its_value_fails(tmp_path: Path, source: str) -> None:
    (tmp_path / "test_waits.py").write_text(source)
    with pytest.raises(ValueError, match=r"test_waits\.py:\d+: "):
        _literal_wait_bounds(tmp_path)


def test_a_bare_wait_for_call_counts_its_second_argument(tmp_path: Path) -> None:
    source = "from asyncio import wait_for\nasync def test_a():\n    await wait_for(c(), 100)\n"
    (tmp_path / "test_waits.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 100.0


def test_a_bare_wait_call_whose_bound_is_a_keyword_fails_loudly(tmp_path: Path) -> None:
    source = "from concurrent.futures import wait\ndef test_a():\n    wait(fs, timeout=100)\n"
    (tmp_path / "test_waits.py").write_text(source)
    with pytest.raises(ValueError, match=r"test_waits\.py:\d+: "):
        _literal_wait_bounds(tmp_path)


def test_wait_bounds_count_communicate_and_subprocess_timeouts(tmp_path: Path) -> None:
    """A process wait bounds the test as a `wait` does (GM-94). The file never says "wait", so a
    shortcut that skipped it would read nothing. The `subprocess` functions are found through the
    module's own imports, so an alias counts, and a `run` that is not `subprocess.run` (gdmutant's
    own engine call) does not."""
    source = (
        "import subprocess\n"
        "import subprocess as sp\n"
        "from subprocess import TimeoutExpired, call, check_output as grab\n"
        "from gdmutant.engine.loop import run\n"
        "def test_a():\n"
        "    child.communicate(timeout=60)\n"
        "    child.communicate(b'in', 7)\n"
        "    child.communicate()\n"
        "    subprocess.run(cmd, timeout=120)\n"
        "    subprocess.run(cmd)\n"
        "    sp.check_call(cmd, timeout=3)\n"
        "    grab(cmd, timeout=4)\n"
        "    call(cmd, timeout=5)\n"
        "    run(path, src, runner, timeout=1000)\n"
        "    subprocess.Popen(cmd)\n"
        "    TimeoutExpired(cmd, timeout=1000)\n"
        "    subprocess.TimeoutExpired(cmd, timeout=1000)\n"
    )
    (tmp_path / "test_procs.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 199.0


def test_a_deadline_set_from_a_clock_counts_its_seconds(tmp_path: Path) -> None:
    """A polling loop that checks a deadline ends at it only when the test is already failing,
    as a bounded `wait` does, so ``<clock>() + seconds`` counts those seconds, on either side.
    A clock minus a number is a measurement, not a deadline."""
    source = (
        "import time\n"
        "from time import monotonic, perf_counter\n"
        "GRACE = 2\n"
        "def test_a():\n"
        "    deadline = time.monotonic() + 30\n"
        "    end = 5 + time.perf_counter()\n"
        "    stop = monotonic() + GRACE\n"
        "    late = time.time() + 1.5\n"
        "    soon = perf_counter() + 0.25\n"
        "    assert time.monotonic() - deadline < 99\n"
        "    later = deadline + 100\n"
    )
    (tmp_path / "test_deadlines.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 38.75


def test_a_deadline_with_several_added_terms_counts_each_of_them_once(tmp_path: Path) -> None:
    """The whole ``+`` chain around a clock is the deadline: every term but the clock counts,
    however the chain is grouped, and its inner sums are not counted a second time."""
    source = (
        "import time\n"
        "GRACE = 5\n"
        "def test_a():\n"
        "    d = time.monotonic() + 30 + GRACE\n"
        "    e = 2 + (time.monotonic() + 3)\n"
        "    f = 1 + time.monotonic() + 4\n"
        "    g = (6 + 7) + time.monotonic()\n"
        "    h = 100 + 200\n"
        "    code = proc.wait(timeout=5) + 0\n"  # a wait inside a sum is still read
    )
    (tmp_path / "test_deadlines.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 63.0


def test_clocks_are_found_through_the_files_own_imports(tmp_path: Path) -> None:
    """As with `subprocess`, the imports decide which names are clocks: an alias counts, and a
    clock-like name from another module does not."""
    source = (
        "import time as clock\n"
        "from time import time as now, monotonic\n"
        "from fake import perf_counter\n"
        "def test_a():\n"
        "    a = clock.monotonic() + 30\n"
        "    b = now() + 2\n"
        "    c = monotonic() + 1\n"
        "    d = clock.perf_counter() + 4\n"
        "    e = clock.time() + 8\n"
        "    f = perf_counter() + 100\n"
        "    g = time.monotonic() + 100\n"
        "    h = other.monotonic() + 100\n"
    )
    (tmp_path / "test_clocks.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 45.0


@pytest.mark.parametrize("module", ["subprocess", "time"])
def test_a_star_import_of_subprocess_or_time_fails_with_file_and_line(
    tmp_path: Path, module: str
) -> None:
    """A star import can bring in a wait or a clock under any name, so the measure cannot tell
    which calls to count and would count none. It fails instead, as the module-constant reader
    does on a star import."""
    source = f"import os\nfrom {module} import *\nrun(cmd, timeout=30)\nmonotonic() + 30\n"
    (tmp_path / "test_star.py").write_text(source)
    with pytest.raises(ValueError, match=rf"test_star\.py:2: `from {module} import \*`"):
        _literal_wait_bounds(tmp_path)


def test_a_star_import_from_another_module_is_left_alone(tmp_path: Path) -> None:
    source = "import time\nfrom helpers import *\ndeadline = time.monotonic() + 30\n"
    (tmp_path / "test_star.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 30.0


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("deadline = time.monotonic() + 30 + limit", "is not a literal number"),
        ("subprocess.run(cmd, timeout=limit)", "is not a literal number"),
        ("child.communicate(timeout=limit)", "is not a literal number"),
        ("child.communicate(b'', limit)", "is not a literal number"),
        ("deadline = time.monotonic() + limit", "is not a literal number"),
        # A splat may carry the bound, by keyword or into its place.
        ("subprocess.run(cmd, **opts)", "passes a splat"),
        ("child.communicate(**opts)", "passes a splat"),
        ("child.communicate(*args)", "passes a splat"),
        ("done.wait(**opts)", "passes a splat"),
        ("done.wait(*args)", "passes a splat"),
        ("state.wait_for(*args)", "passes a splat"),
        ("state.wait_for(ready, *args)", "passes a splat"),
    ],
)
def test_a_process_wait_or_deadline_it_cannot_read_fails_with_file_and_line(
    tmp_path: Path, line: str, why: str
) -> None:
    (tmp_path / "test_procs.py").write_text(f"import subprocess\nimport time\n{line}\n")
    with pytest.raises(ValueError, match=rf"test_procs\.py:3: .*{why}"):
        _literal_wait_bounds(tmp_path)


def test_a_splat_after_the_bounds_place_still_reads_the_bound(tmp_path: Path) -> None:
    source = "state.wait_for(ready, 4, *rest)\nchild.communicate(b'', 3, *rest)\n"
    (tmp_path / "test_procs.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 7.0


def test_the_race_tests_communicate_bound_is_counted(tmp_path: Path) -> None:
    """The suite's own case GM-94 names: the grammar-cache race test's 60 s `communicate`. Its
    child's 20 s meeting deadline sits in a source string the measure does not parse, so it is not
    counted (see the comment above `_WAIT_BOUNDS`)."""
    name = "test_grammar_cache.py"
    (tmp_path / name).write_text((TESTS / name).read_text(encoding="utf-8"), encoding="utf-8")
    assert _literal_wait_bounds(tmp_path) == 60.0


def test_a_module_constant_is_read_in_an_annotated_assignment_and_at_module_level(
    tmp_path: Path,
) -> None:
    source = "GRACE: float = 0.5\ndone.wait(GRACE)\n\ndef test_a():\n    done.wait(GRACE)\n"
    (tmp_path / "test_waits.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 1.0


def test_a_dotted_import_binds_only_its_first_name(tmp_path: Path) -> None:
    source = "import os.GRACE\nGRACE = 0.5\ndef test_a():\n    done.wait(GRACE)\n"
    (tmp_path / "test_waits.py").write_text(source)
    assert _literal_wait_bounds(tmp_path) == 0.5


def test_a_second_call_that_matches_a_passed_on_entry_is_counted(tmp_path: Path) -> None:
    source = "def _run():\n    cond.wait(left)\n    cond.wait(left)\n"
    (tmp_path / "hang_guard.py").write_text(source)
    total, met = _wait_bounds(tmp_path)
    assert total == 0.0
    assert met[("hang_guard.py", "_run", "left")] == 2  # the real entry lists 1, so it would fail


@pytest.mark.parametrize("call", ["sleep(GRACE)", "run_bounded(c, d, GRACE)"])
def test_a_sleep_or_timeout_constant_rebound_elsewhere_fails_too(tmp_path: Path, call: str) -> None:
    source = f"GRACE = 0.2\nGRACE += 100\ndef test_a():\n    {call}\n"
    (tmp_path / "test_waits.py").write_text(source)
    with pytest.raises(ValueError, match=r"test_waits\.py:4: "):
        _literal_waits(tmp_path)


def test_a_passed_on_bound_counts_nothing_and_every_entry_is_still_met(tmp_path: Path) -> None:
    # An entry names its file, so only those files can meet one. The whole suite's total is
    # `test_the_suite_does_the_fixed_work_its_log_says`'s job, and a second scan cost seconds.
    for name in {file for file, _, _ in _PASSED_ON_BOUNDS}:
        shutil.copy(TESTS / name, tmp_path / name)
    _, met = _wait_bounds(tmp_path)
    expected = {key: calls for key, (calls, _) in _PASSED_ON_BOUNDS.items()}
    assert dict(met) == expected, "a pass-through entry matches more or fewer calls than it lists"


def test_a_work_pin_whose_constant_vanished_fails_loudly(tmp_path: Path) -> None:
    (tmp_path / "test_bounded_output.py").write_text("_FLOOD_MB = 64\n", encoding="utf-8")
    (tmp_path / "test_godot_runner_output.py").write_text("", encoding="utf-8")
    with pytest.raises(KeyError, match="_PEAK_BOUND"):
        measured_work(tmp_path)


def _live_runs(gut: int, rest: int) -> tuple[Counter[str], set[str]]:
    here = "tests/test_selftest_live.py"
    tests = {f"{here}::test_a[gut]", f"{here}::test_b[gut]", f"{here}::test_c", f"{here}::test_d"}
    runs = Counter(
        {
            f"{here}::test_a[gut]": gut - 2,
            f"{here}::test_b[gut]": 2,
            f"{here}::test_c": rest - 2,
            f"{here}::test_d": 2,
        }
    )
    return runs, tests


def test_e4bb58fs_extra_corpus_runs_fail_the_live_session_check() -> None:
    """The live legs' regression: one more off-and-on run per runner, as e4bb58f added, is two
    gdmutant runs over in each group, and each session fails by two."""
    committed = {"gut": 16, "rest": 27}
    addons = {"gut": True, "rest": True}
    live = "test_selftest_live.py"
    runs, tests = _live_runs(16, 27)
    line, problems = launch_budget.live_verdict(
        runs, tests, tests, live, addons, committed, ci=True, failed=False
    )
    assert problems == [], line
    runs, tests = _live_runs(18, 29)
    line, problems = launch_budget.live_verdict(
        runs, tests, tests, live, addons, committed, ci=True, failed=False
    )
    assert "gdmutant runs this session: {'gut': 18, 'rest': 29}" in line
    assert [p.split(". Something")[0] for p in problems] == [
        "gdmutant runs by the gut tests this session (the GUT addon is installed and all 2 of its "
        "tests ran): 18, over the committed 16 by 2",
        "gdmutant runs by the rest tests this session (the GdUnit4 addon is installed and all 2 of "
        "its tests ran): 29, over the committed 27 by 2",
    ]


def test_a_live_session_that_ran_part_of_a_group_is_not_judged_but_on_ci_must_judge_one() -> None:
    committed = {"gut": 16, "rest": 27}
    runs, tests = _live_runs(18, 29)
    one = {"tests/test_selftest_live.py::test_c"}  # one test, by its id
    addons = {"gut": True, "rest": True}
    live = "test_selftest_live.py"
    _, off_ci = launch_budget.live_verdict(
        runs, tests, one, live, addons, committed, ci=False, failed=False
    )
    assert off_ci == []
    _, on_ci = launch_budget.live_verdict(
        runs, tests, one, live, addons, committed, ci=True, failed=False
    )
    assert on_ci and "checked no group" in on_ci[0]
    _, under = launch_budget.live_verdict(
        *_live_runs(15, 27), tests, live, addons, committed, ci=True, failed=False
    )
    assert under and "under the committed 16 by 1" in under[0]
