"""The suite's work-count guard: a ratchet on the processes a whole run of the suite starts (GM-47).

The three suite legs in the budget table of `gdmutant-notes.md` (Linux CI, Windows CI, local) are
guarded by this one count. Most of the suite's time goes into starting processes, `git` and
`python` above all, so a test that starts more of them shows up here as a higher number, the same
on every run, long before it shows up as a slower CI step.

How it works: `tests/launch_budget.py` counts every process started while each test runs, through
a Python audit hook, and `conftest.py` runs the ratchet test below after every other test. The
count leaves out the env-gated files that need a real Godot (`launch_budget.ENV_GATED`), whose
work is guarded by the live suite's own check.

When the count goes up, the ratchet fails. Either cut the new launches, or accept them by adding a
line to `RATCHET_LOG` that says why. When it goes down by more than `MARGIN`, the ratchet also
fails, and asks for the lower number, so the saving cannot be spent again unseen. A count that
drops by `MARGIN` or less passes with a warning.

The ratchet counts only a whole run, the plain ``uv run pytest`` that `ci.yml`'s Verify job and
the manual pre-commit hook run. On a partial run (a file, ``-k``, ``--lf``) or in a mutation
tool's copy of the tree it skips, and says why; the tests after it pin the parts that make it
trip, and that the gate runs it whole.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import warnings
from collections import Counter
from datetime import date
from pathlib import Path

import launch_budget
import pytest
from launch_budget import COUNTER, ENV_GATED, LaunchCounter, over_or_stale, top

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent

#: Every change to the ratchet, oldest first: the date, the count on POSIX (Linux and macOS), the
#: count on Windows, and why it changed. The last line is the ratchet. Accepting a regression
#: means adding a line here, so the reason is recorded where the number lives.
RATCHET_LOG: tuple[tuple[str, int, int, str], ...] = (
    ("2026-11-29", 495, 494, "First count of a whole run, on main at f52778b."),
)

#: How far under the ratchet a run may land and still pass. Zero, because the count is exact: two
#: whole runs on Windows started the same processes, test for test.
MARGIN = 0

_PLATFORM = "nt" if os.name == "nt" else "posix"
LAUNCHES = RATCHET_LOG[-1][2] if _PLATFORM == "nt" else RATCHET_LOG[-1][1]


def partial_run(config: pytest.Config, items: list[pytest.Item]) -> str | None:
    """Why this session is not a whole run of the suite, or None when it is."""
    if launch_budget.mutation_copy(config.rootpath):
        return "this run is in a mutation tool's copy of the tree"
    for option, flag in (
        ("keyword", "-k"),
        ("markexpr", "-m"),
        ("deselect", "--deselect"),
        ("lf", "--lf"),
        ("stepwise", "--sw"),
    ):
        if config.getoption(option, None):
            return f"the run was narrowed with {flag}"
    collected = {launch_budget.node_file(item.nodeid) for item in items}
    missing = sorted(
        path.name
        for path in TESTS.glob("test_*.py")
        if path.name not in collected and path.name not in ENV_GATED
    )
    if missing:
        return f"{len(missing)} test files were not collected, among them {missing[0]}"
    return None


def test_the_suite_starts_no_more_processes_than_its_ratchet(
    request: pytest.FixtureRequest,
) -> None:
    """The guard itself. `conftest.py` runs it after every other test of the session."""
    reason = partial_run(request.config, request.session.items)
    if reason:
        pytest.skip(f"the launch ratchet counts only a whole run of the suite: {reason}")
    count = COUNTER.total()
    where = "the ratchet (RATCHET_LOG in tests/test_speed_budget.py)"
    what = f"processes the suite started on {_PLATFORM}"
    if request.session.testsfailed:
        # A failed test may have stopped before its launches, so only the upper side is fair.
        problem = over_or_stale(count, LAUNCHES, max(LAUNCHES, MARGIN), what, where)
    else:
        problem = over_or_stale(count, LAUNCHES, MARGIN, what, where)
    if problem:
        pytest.fail(f"{problem}.\nThe tests that started the most:\n{top(COUNTER.launches)}")
    if count < LAUNCHES:
        warnings.warn(
            f"{what}: {count}, {LAUNCHES - count} under the ratchet; lower it to {count}",
            UserWarning,
            stacklevel=1,
        )


# The ratchet's own regression, replayed without running the suite twice: the old 64 MB flood
# and the process-tree real-wait tests each started processes in a loop. A counter fed the same
# shape of work has to report it, and the ratchet has to fail on it.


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


def test_launches_in_the_env_gated_files_are_left_out_of_the_total() -> None:
    counter = LaunchCounter()
    counter.launches.update(
        {
            "tests/test_cli.py::test_a": 2,
            "tests/test_selftest_live.py::test_b[gut]": 40,
            "tests/test_dogfood_gdunit4.py::test_c": 7,
            launch_budget.OUTSIDE: 1,
        }
    )
    assert counter.total() == 3


def test_a_count_over_the_ratchet_fails_by_any_amount() -> None:
    problem = over_or_stale(101, 100, 5, "launches", "the ratchet")
    assert problem is not None and "over the committed 100 by 1" in problem
    assert "raise the ratchet with a new log line" in problem


def test_a_count_under_the_ratchet_by_more_than_the_margin_asks_for_the_lower_number() -> None:
    problem = over_or_stale(94, 100, 5, "launches", "the ratchet")
    assert problem is not None and "Lower the ratchet to 94" in problem
    assert over_or_stale(95, 100, 5, "launches", "the ratchet") is None
    assert over_or_stale(100, 100, 0, "launches", "the ratchet") is None


def test_a_mutation_tools_copy_of_the_tree_is_recognised(tmp_path: Path) -> None:
    assert launch_budget.mutation_copy(tmp_path / "mutants")
    assert launch_budget.mutation_copy(tmp_path / ".poodle-temp" / "run-3")
    assert not launch_budget.mutation_copy(tmp_path / "gdmutant")
    assert not launch_budget.mutation_copy(tmp_path / "mutants" / "gdmutant")  # a clone's parent


def test_gdmutant_command_lines_are_recognised() -> None:
    assert launch_budget.is_gdmutant(["python", "-m", "gdmutant.cli", "run", "x.gd"])
    assert launch_budget.is_gdmutant(["python", "-m", "gdmutant", "run"])
    assert launch_budget.is_gdmutant([Path("/venv/bin/gdmutant"), "run"])
    assert launch_budget.is_gdmutant(["C:\\venv\\Scripts\\gdmutant.exe", "run"])
    assert not launch_budget.is_gdmutant(["godot", "--headless", "-m", "gdmutantish"])
    assert not launch_budget.is_gdmutant(["git", "status"])
    assert not launch_budget.is_gdmutant([])


def test_a_gdmutant_process_is_counted_as_a_launch_and_as_a_run() -> None:
    counter = LaunchCounter()
    counter.current = "t"
    counter.audit(
        "subprocess.Popen", ("python", ["python", "-m", "gdmutant.cli", "run"], None, None)
    )
    windows = subprocess.list2cmdline([r"C:\a b\python.exe", "-m", "gdmutant.cli", "run"])
    counter.audit("subprocess.Popen", ("python", windows, None, None))  # Windows joins it first
    counter.audit("subprocess.Popen", ("git", "git status", None, None))
    counter.audit("open", ("file", "r", 0))
    counter.count_gdmutant_run()
    assert counter.launches == Counter({"t": 3})
    assert counter.gdmutant_runs == Counter({"t": 3})


# The ratchet only means something if the gate runs the whole suite, and if a change to the number
# carries its reason. These pin both.


#: Options the gate's pytest command may carry that leave the run whole. Anything else, a path,
#: ``-k`` or a flag not listed here, has to be judged and added on purpose.
_WHOLE_RUN_OPTIONS = re.compile(r"--durations=\d+|-q|-v|-ra|-rs")


def _whole_run(text: str, key: str) -> list[str]:
    """Each ``<key>: uv run pytest ...`` line in `text` that runs the whole suite."""
    found = []
    for line in text.splitlines():
        match = re.match(rf"\s+{key}: uv run pytest(?P<rest>(?:\s+\S+)*)\s*$", line)
        if match and all(_WHOLE_RUN_OPTIONS.fullmatch(word) for word in match["rest"].split()):
            found.append(line.strip())
    return found


def test_the_gate_runs_the_whole_suite_so_the_ratchet_is_checked() -> None:
    """`ci.yml`'s Verify step and the manual pre-commit hook must run the whole suite: a path or
    ``-k`` after ``uv run pytest`` would turn the ratchet into a skip in the gate itself."""
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    hooks = (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert _whole_run(ci, "run"), "Verify no longer runs the whole suite"
    assert _whole_run(hooks, "entry"), "the pytest hook no longer runs the whole suite"


def test_a_narrowed_gate_command_is_not_taken_for_a_whole_run() -> None:
    assert _whole_run("        run: uv run pytest --durations=30", "run")
    assert _whole_run("        run: uv run pytest", "run")
    assert not _whole_run("        run: uv run pytest tests/test_cli.py", "run")
    assert not _whole_run("        run: uv run pytest -k cli", "run")
    assert not _whole_run("        run: GDMUTANT_GODOT=godot uv run pytest", "run")


def test_every_change_to_the_ratchet_says_why() -> None:
    dates = [date.fromisoformat(day) for day, _, _, _ in RATCHET_LOG]
    assert dates == sorted(dates), "RATCHET_LOG is oldest first"
    for (_, *before, _), (day, *after, _why) in zip(RATCHET_LOG, RATCHET_LOG[1:], strict=False):
        assert before != after, f"the {day} line changes no number"
    assert all(len(why.split()) >= 3 for *_, why in RATCHET_LOG), "every line needs a reason"


def test_the_ratchet_test_runs_after_every_other_test(request: pytest.FixtureRequest) -> None:
    items = request.session.items
    if not any(
        item.name == "test_the_suite_starts_no_more_processes_than_its_ratchet" for item in items
    ):
        pytest.skip("the ratchet test is not in this run")
    assert items[-1].name == "test_the_suite_starts_no_more_processes_than_its_ratchet"
