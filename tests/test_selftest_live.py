"""Live self-test — drive the REAL gdmutant CLI against a REAL Godot binary + the corpus.

This is the end-to-end sanity check that closes the "never run against real Godot" gate:
both runner paths are exercised through the *shipped* CLI (argparse / exit codes / JSON report —
via subprocess, never in-process) and pinned to *exact* per-mutant outcomes, not just "it ran".

It is **env-gated** on ``GDMUTANT_GODOT`` (the path to a godot executable), so a plain
``uv run pytest`` — local dev and the ``verify`` CI job — auto-skips it with zero config. Run it
with, e.g.::

    GDMUTANT_GODOT=godot uv run pytest tests/test_selftest_live.py -v

The CommandRunner test needs only Godot. The GdUnit4 test additionally skips if the addon is not
installed (run ``python scripts/install_gdunit4.py`` first).

The pinned expectations below are the *observed* result of running gdmutant against the corpus on a
real Godot — the three outcome classes the fixture is designed to show:
  * **killed** — a test catches the change (e.g. line 8 ``>`` -> ``>=``);
  * **coverage-gap survivors** — ``can_act`` / ``ties_favor_earlier`` are untested, and the clamp
    boundary at line 13 is never probed;
  * **equivalent survivors** — lines 13/15 ``<``/``>`` -> ``<=``/``>=`` yield the same value at the
    boundary, so they survive *despite* coverage.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from canary_check import assert_no_canary, assert_no_canary_on_stderr
from gdtoolkit.parser import parser as gdscript_parser
from launch_budget import COUNTER, in_ci, live_group, live_verdict
from live_ahead import Ahead

from gdmutant import cli
from gdmutant.adapters.gdscript import ADAPTER, generate_mutants
from gdmutant.adapters.gdscript.marker_run import RECORDER_DIR, WRITER_AUTOLOAD, GDScriptMarker
from gdmutant.adapters.gdscript.markers import MarkedSource, RunEverything, place_markers
from gdmutant.adapters.gdscript.project_settings import isolate_user_dir, release_user_dir
from gdmutant.adapters.gdscript.runner import GdUnit4Runner, GutRunner
from gdmutant.engine import loop
from gdmutant.engine.coverage import CoverageAnalysis, MarkedCopy
from gdmutant.engine.loop import (
    CoverageRunFailed,
    CoverageSelfCheckFailed,
    MutationRun,
    Verdict,
)
from gdmutant.engine.runner import CommandRunner, Runner, SuiteResult

_GODOT = os.environ.get("GDMUTANT_GODOT")

pytestmark = pytest.mark.skipif(
    not _GODOT, reason="set GDMUTANT_GODOT=<godot path> to run the live self-test"
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS = REPO_ROOT / "corpus"
ADDON = CORPUS / "addons" / "gdUnit4"
GUT_ADDON = CORPUS / "addons" / "gut"
TARGET = "turn_order.gd"

#: Every change to the committed gdmutant runs per live session, oldest first: the date, the runs
#: made by the tests ``-k gut`` selects (the GUT job, `scripts/run_selftest_gut.py`), the runs made
#: by every other test (the GdUnit4 job, `scripts/run_selftest.py`), and why it changed. The last
#: line is the committed number. Each gdmutant run boots Godot at least once per mutant, so this is
#: the work-count guard for the two real-Godot legs in `gdmutant-notes.md` (GM-47): a change that
#: re-runs the corpus in more tests, as e4bb58f did, fails here at the end of the session instead
#: of showing up later as a slower CI job. Accepting more runs means adding a line that says why.
RUNS_LOG: tuple[tuple[str, int, int, str], ...] = (
    ("2026-11-29", 16, 27, "First count of both live sessions, on main at f52778b."),
    (
        "2026-11-29",
        14,
        24,
        "GM-50: each runner's pinned corpus run is also the markers-off half of the coverage "
        "test, one per-file run of the split fixture serves both tests that read it, and no "
        "test lost an assertion.",
    ),
    (
        "2026-12-23",
        14,
        25,
        "GM-185: one run checks that a mutant that times out leaves no Godot running. No other "
        "test here times a mutant out.",
    ),
    (
        "2026-12-26",
        18,
        25,
        "GM-89: a project's own GUT pre-run hook needs a run with every marker, a per-file run to "
        "compare with it, and one run for each way the hook can fail: it does not load, or it "
        "errors.",
    ),
)
GDMUTANT_RUNS = {"gut": RUNS_LOG[-1][1], "rest": RUNS_LOG[-1][2]}


def _counted(engine: Any) -> Any:
    """`engine`, booking one gdmutant run each time it is called."""

    def run(*args: Any, **kwargs: Any) -> Any:
        COUNTER.count_gdmutant_run()
        return engine(*args, **kwargs)

    return run


def engine_run(*args: Any, **kwargs: Any) -> MutationRun:
    """`gdmutant.engine.loop.run`, looked up at call time so the session check below counts it."""
    return loop.run(*args, **kwargs)


# Running ahead (`tests/live_ahead.py`). A test marked `_ahead` runs on a worker thread from the
# start of the session, with a tmp_path of its own, and its turn reports what it raised and prints
# what it said through `AHEAD.say`. Each project copy gets a ``user://`` of its own (`_isolated`),
# the way gdmutant's own ``--jobs`` workers do, because tests that overlap must not share one.
AHEAD = Ahead(COUNTER, live_group)
_ahead = AHEAD
_once = AHEAD.once

#: The slowest tests, slowest first, which start before the rest (which start in file order), so
#: that no long test starts last and runs on alone. Measured on CI on 2026-11-29. Where two tests
#: share a run (`_once`), only one is named, so the other does not start early only to wait.
_SLOWEST = (
    "test_deferred_code_a_test_observes_is_never_no_coverage",
    "test_coverage_analysis_gives_every_mutant_the_verdict_it_gets_without_it",
    "test_deferred_code_that_crosses_test_files_runs_every_test_file",
    "test_per_file_selection_gives_every_mutant_the_verdict_it_gets_without_it",
    "test_a_script_error_outside_every_test_stops_the_marker_run",
    "test_gdunit4_against_real_godot",
    "test_gut_against_real_godot",
    "test_a_kill_is_not_believed_when_its_test_files_fail_unmutated",
    "test_a_suite_that_depends_on_file_order_refuses_selection_and_keeps_no_coverage",
    "test_an_excluded_single_test_never_runs_in_a_per_file_run",
    "test_a_line_reached_only_at_load_time_runs_every_test_file",
    "test_each_mutant_runs_one_of_the_three_test_files",
    "test_a_mutant_only_an_excluded_suite_reaches_has_no_coverage",
    "test_command_runner_against_real_godot",
    "test_a_map_that_drops_the_file_that_kills_a_mutant_is_caught_loudly",
)


def _one_at_a_time[T](call: Callable[..., T]) -> Callable[..., T]:
    """`call`, run by one thread at a time."""
    lock = threading.Lock()

    def locked(*args: Any, **kwargs: Any) -> T:
        with lock:
            return call(*args, **kwargs)

    return locked


#: The ``user://`` directories `_isolated` handed out this session, released when it ends. Each
#: is ``<Godot's data dir>/gdmutant/live-<hex>``, beside the ``--jobs`` workers' own directories,
#: so a sweep for the workers a killed run left there (GM-4) has to spare a session's ``live-*``.
_USER_DIRS: list[str] = []


def _isolated(project: Path) -> Path:
    """`project`, given a ``user://`` no other copy shares, as a ``--jobs`` worker's copy is."""
    token = f"live-{uuid.uuid4().hex[:12]}"
    isolate_user_dir(str(project), token, file_logging=True)
    _USER_DIRS.append(token)
    return project


@pytest.fixture(scope="module", autouse=True)
def _gdmutant_runs_per_session(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Any:
    """The session-end check: the gdmutant runs this session made, against `GDMUTANT_RUNS`.

    A gdmutant process (``python -m gdmutant.cli``) is counted by `tests/launch_budget.py`'s audit
    hook. An in-process engine run is counted by wrapping `loop.run` and `loop.run_paths` for the
    session, and the CLI's own references to them, so a test that imports them later (the
    benchmark's) is counted too. The same tests make the same runs, so on CI the count must equal
    the committed number; elsewhere only a count above it fails. On CI a session that checked no
    group at all fails too, since a check that judged nothing must not look like a pass.
    """
    _TEMPLATES[:] = [tmp_path_factory.mktemp("templates")]
    with pytest.MonkeyPatch.context() as patch:
        for module in (loop, cli):  # the CLI holds its own references to both
            patch.setattr(module, "run", _counted(module.run))
            patch.setattr(module, "run_paths", _counted(module.run_paths))
        # gdtoolkit parses with one shared parser (the one the adapter uses) that keeps state while
        # it works, so two tests parsing at once on different threads corrupt each other's parse.
        patch.setattr(gdscript_parser, "parse", _one_at_a_time(gdscript_parser.parse))
        # No grammar warm-up is needed before tests start gdmutant processes side by side: gdmutant
        # makes gdtoolkit's grammar cache folder itself before any parse, so two processes starting
        # at once on a fresh machine both finish (tests/test_grammar_cache.py starts two that way).
        try:
            with AHEAD.running(request.session, tmp_path_factory, sys.modules[__name__], _SLOWEST):
                yield
        finally:
            for token in _USER_DIRS:
                release_user_dir(token)
            _USER_DIRS.clear()
    line, problems = live_verdict(
        COUNTER.gdmutant_runs,
        COUNTER.collected,
        {item.nodeid for item in request.session.items},
        Path(__file__).name,
        {"gut": GUT_ADDON.is_dir(), "rest": ADDON.is_dir()},
        GDMUTANT_RUNS,
        ci=in_ci(),
        failed=bool(request.session.testsfailed),
    )
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:  # said on every run, pass or fail, so a CI log shows the count
        reporter.write_line(line)
    if problems:
        pytest.fail("\n\n".join(problems))


# The exact per-mutant outcome of running gdmutant against corpus/turn_order.gd on real Godot.
# Survivors pinned as (line, column, replacement) so a regression that flips one verdict, shifts a
# location, or drops a mutant is caught — a bare "score > 0" self-test would be worthless.
# 18 = 16 token mutants + 2 statement-deletions (the early `return 0`/`return max_value` inside
# clamp_initiative's ifs, both killed). The other 5 returns are typed sole-returns whose deletion
# Godot rejects, so the generation-time guard never emits them (docs/decisions/0007) — which is why
# there are 0 timeout/error outcomes and both runner paths still agree exactly.
EXPECTED_TOTAL = 18
EXPECTED_KILLED = 11
EXPECTED_SURVIVORS: set[tuple[int, int, str]] = {
    (13, 11, "<="),  # equivalent: value < 0  ->  value <= 0  (same clamp result)
    (13, 13, "1"),  # coverage gap: boundary at value 0 never probed
    (13, 13, "-1"),  # coverage gap
    (15, 11, ">="),  # equivalent: value > max  ->  value >= max
    (27, 15, "or"),  # coverage gap: can_act is untested
    (27, 19, ""),  # coverage gap: `not` deletion in can_act
    (32, 9, "false"),  # coverage gap: ties_favor_earlier is untested
}


#: Where `_imported_copy` keeps the one imported project each kind of copy is made from.
_TEMPLATES: list[Path] = []


def _imported_copy(
    dst: Path, key: tuple[Any, ...], build: Callable[[Path], None], addons: bool = True
) -> Path:
    """`dst`: a copy of the corpus that `build` has changed and Godot has imported.

    The import scan is what writes each ``class_name`` into
    ``.godot/global_script_class_cache.cfg``, and it is the slowest part of making a project. So it
    runs once a session per `key`, which must name everything `build` writes, on a template that
    `dst` is then copied from, ``.godot`` and all; the repo copy is never touched. ``.godot`` and
    ``reports`` from earlier local runs are left out, so every template starts clean.

    Without `addons`, the copy leaves out the installed GdUnit4 and GUT addons too: for a project
    only the command runner or a plain Godot script runs, which never loads them. Every import scan
    of a project with them in it reads every script they hold, about 4 CPU-seconds on CI, and the
    marker run's own scan of its copy pays that again.
    """

    def template() -> Path:
        made = _TEMPLATES[0] / uuid.uuid4().hex[:12]
        left_out = (".godot", "reports") if addons else (".godot", "reports", "addons")
        shutil.copytree(CORPUS, made, ignore=shutil.ignore_patterns(*left_out))
        _isolated(made)  # importing runs Godot too, beside other tests' runs
        build(made)
        # Its exit code is ignored (--import returns non-zero on benign addon/import chatter across
        # versions); the artifact actually needed is asserted instead.
        done = subprocess.run(
            [_GODOT_EXE, "--headless", "--path", str(made), "--import"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        tail = (done.stdout + done.stderr)[-1500:]
        cache = made / ".godot" / "global_script_class_cache.cfg"
        assert cache.is_file(), f"Godot --import wrote no class cache. Its output ends:\n{tail}"
        listed = cache.read_text(encoding="utf-8")
        missing = sorted(
            name
            for script in made.rglob("*.gd")
            if "addons" not in script.relative_to(made).parts
            for name in re.findall(r"^class_name (\w+)", script.read_text(encoding="utf-8"), re.M)
            if f'"{name}"' not in listed
        )
        assert not missing, f"the class cache lacks {missing}. Godot's output ends:\n{tail}"
        return made

    # An import makes no gdmutant run, so tests of either group share it.
    shutil.copytree(_once(("imported", addons, *key), template, grouped=False), dst)
    return _isolated(dst)  # a user:// of its own, not the template's


def _corpus_copy(tmp_path: Path, addons: bool = True) -> Path:
    """An imported copy of the corpus as it is (`_imported_copy`), its addons left out unless
    `addons`. GdUnit4 references TurnOrder by class_name, which only the import scan registers."""
    return _imported_copy(tmp_path / "corpus", ("corpus",), lambda _: None, addons)


def _pre_imported[R: GdUnit4Runner | GutRunner](runner: R) -> R:
    """`runner`, told the project it runs in is already imported.

    A GdUnit4 or GUT runner runs Godot's import scan once before its first suite (`prepare`), about
    4 CPU-seconds on CI each time. Every project here comes imported from its template
    (`_imported_copy`), so for a runner a test drives itself that scan only repeats one. The scan
    itself is still run, and checked, by every gdmutant CLI run in this file and by the split
    fixture's shared baseline (`_split_baseline`), which calls `prepare` itself."""
    assert hasattr(runner, "_imported"), f"{type(runner).__name__} no longer has the import latch"
    runner._imported = True
    return runner


def _run_gdmutant(project: Path, extra: list[str], out: Path) -> dict:
    """Invoke the shipped CLI via subprocess and return the parsed JSON report."""
    cmd = [
        sys.executable,
        "-m",
        "gdmutant.cli",
        "run",
        str(project / TARGET),
        "--project",
        str(project),
        "--json",
        str(out),
        *extra,
    ]
    completed = subprocess.run(
        cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=900, check=False
    )
    assert completed.returncode == 0, (
        f"gdmutant exited {completed.returncode}\n--- stdout ---\n{completed.stdout}\n"
        f"--- stderr ---\n{completed.stderr}"
    )
    assert_no_canary_on_stderr(completed.stderr)
    return json.loads(out.read_text(encoding="utf-8"))


def _assert_pinned_outcomes(report: dict) -> None:
    """Assert the report matches the pinned per-mutant outcomes exactly."""
    files = report["files"]
    assert len(files) == 1, f"expected one file in the report, got {list(files)}"
    (file_obj,) = files.values()
    mutants = file_obj["mutants"]
    counts = Counter(m["status"] for m in mutants)

    # Print the full table on any failure so a red CI run is diagnosable from the log alone.
    table = "\n".join(
        f"  {m['location']['start']['line']}:{m['location']['start']['column']}"
        f"  {m['mutatorName']}  -> {m['replacement']!r}  {m['status']}"
        for m in mutants
    )
    detail = f"\nstatus counts: {dict(counts)}\nmutants:\n{table}"

    assert len(mutants) == EXPECTED_TOTAL, f"mutant count changed{detail}"
    assert counts["CompileError"] == 0, f"a mutant failed to compile (INVALID){detail}"
    assert counts["RuntimeError"] == 0, f"a mutant errored at runtime (ERROR){detail}"
    assert counts["Killed"] == EXPECTED_KILLED, f"killed count changed{detail}"

    survivors = {
        (m["location"]["start"]["line"], m["location"]["start"]["column"], m["replacement"])
        for m in mutants
        if m["status"] == "Survived"
    }
    assert survivors == EXPECTED_SURVIVORS, f"survivor set changed{detail}"


def _pinned_args(runner: str) -> tuple[list[str], str]:
    """The shipped CLI's flags for `runner`'s pinned corpus run, and the report file it writes.
    CI's "Publish the corpus mutation report" step picks up ``gdunit_report.json`` from under the
    live tmp tree, so that name is part of the contract."""
    if runner == "command":
        command = f"{_GODOT} --headless --path . --script res://harness/run_tests.gd"
        return ["--runner", "command", "--command", command], "command_report.json"
    if runner == "gut":
        args = ["--runner", "gut", "--tests", "res://gut_test", "--godot", str(_GODOT)]
        return args, "gut_report.json"
    return ["--runner", "gdunit4", "--godot", str(_GODOT)], "gdunit_report.json"


def _corpus_report(runner: str, tmp_path: Path) -> dict[str, Any]:
    """gdmutant's report on the corpus with `runner` and the shipped CLI's default flags.

    One run a session per runner (`_once`), read by two tests: the runner's pinned test below, and
    the markers-off half of the coverage analysis test further down. The default is markers off,
    and the pinned outcome proves this run was: its three coverage-gap mutants are ``Survived``,
    which a run with markers on would report as ``NoCoverage``."""

    def make() -> dict[str, Any]:
        args, name = _pinned_args(runner)
        project = _corpus_copy(tmp_path / "pinned", addons=runner != "command")
        return _run_gdmutant(project, args, tmp_path / "pinned" / name)

    return _once(("corpus", runner), make)


@_ahead
def test_command_runner_against_real_godot(tmp_path: Path) -> None:
    """The CommandRunner path (ADR-0005, exit-code) needs NO addon, so it tells 'Godot runs'
    apart from 'GdUnit4 runs'. Drives the hand-rolled corpus/harness/run_tests.gd."""
    _assert_pinned_outcomes(_corpus_report("command", tmp_path))


@_ahead
def test_gdunit4_against_real_godot(tmp_path: Path) -> None:
    """The GdUnit4 path — the real-Godot close: exercises the real ``-s GdUnitCmdTool.gd -a res://test
    -rc 1 --ignoreHeadlessMode`` flags and reads the actual ``reports/report_1/results.xml``."""
    if not ADDON.is_dir():
        pytest.skip("GdUnit4 addon not installed — run python scripts/install_gdunit4.py")
    _assert_pinned_outcomes(_corpus_report("gdunit4", tmp_path))


@_ahead
def test_gut_against_real_godot(tmp_path: Path) -> None:
    """The GUT path — the peer JUnit adapter (ADR-0011): exercises the real ``-s gut_cmdln.gd
    -gdir=res://gut_test -gjunit_xml_file=… -gexit`` flags and reads GUT's actual JUnit report. GUT
    is a *peer* of GdUnit4 over one runner contract, so it must pin the EXACT SAME per-mutant
    outcome (18/11/7 with the identical survivor set) — mutant-for-mutant agreement across the two
    frameworks is the proof the seam is genuinely runner-agnostic, not GdUnit4-shaped."""
    if not GUT_ADDON.is_dir():
        pytest.skip("GUT addon not installed — run python scripts/install_gut.py")
    _assert_pinned_outcomes(_corpus_report("gut", tmp_path))


# An uncompilable target (a parse gdtoolkit would reject too, but here it's the file *under test*,
# not a mutant): keeps `class_name TurnOrder` so the TurnOrder-referencing suite still resolves the
# name yet fails to load, while that framework's independent suite stays healthy. Shared by both
# crash-safety probes below, so GUT and GdUnit4 are driven with the identical break.
_UNCOMPILABLE_TARGET = "class_name TurnOrder\nextends RefCounted\nfunc broken( ->:\n"


@_ahead
def test_gut_crash_safety_never_reports_a_false_survivor_at_n_gt_1(tmp_path: Path) -> None:
    """Crash-safety at **n>1** (ADR-0011) — the probe the single-file corpus could never run.

    The `tests == 0 → error` guard is only meaningful if a compile crash actually zeroes the run.
    The corpus's lone TurnOrder-referencing GUT suite guarantees that (breaking turn_order.gd breaks
    the only suite), so it proves the guard at n=1 only. A REAL multi-file suite is the risk: if a
    mutant breaks just the file(s) referencing the mutated source and GUT skips the broken file and
    runs the rest, the report carries the healthy files' green tests → a PASS → SURVIVED, a false
    survivor straight through the `tests == 0` guard.

    This drives that exact shape against real GUT, exactly as the engine would: a **healthy baseline
    run first** (which fixes the runner's expected test count), then — with a SECOND, independent
    suite (``test_independent_gut.gd``) that compiles and passes on its own — turn_order.gd is made
    uncompilable and the SAME runner is run again (the mutant scenario). The invariant is **never a
    false survivor** — the mutant run must come back a **kill** (``failures``/``errors`` > 0) or an
    **error** (the guard raises), but **never a passing `SuiteResult`**. It records which branch
    real GUT took (abort-all vs skip-and-continue vs run-and-fail) so CI documents the behavior.

    Real GUT v9.7.1 **skips-and-continues** (the broken suite is skipped, the healthy suite runs
    green), so ``tests == 0`` alone would NOT catch it — the baseline-test-count-drop guard is what
    surfaces it as an error (see `GutRunner`).
    """
    if not GUT_ADDON.is_dir():
        pytest.skip("GUT addon not installed — run python scripts/install_gut.py")
    from gdmutant.adapters.gdscript.runner import GutRunner

    project = _corpus_copy(tmp_path)
    # Sanity: the second, independent suite is present, so this is genuinely an n>1 run.
    assert (project / "gut_test" / "test_independent_gut.gd").is_file()

    runner = _pre_imported(GutRunner(test_dir="res://gut_test", godot=str(_GODOT)))
    # 1. Healthy baseline (as the engine runs first): every suite loads, fixing the expected count.
    baseline = runner.run(str(project))
    assert baseline.passed and baseline.tests >= 5, (
        f"the healthy GUT baseline should pass with both suites loaded, got {baseline}"
    )

    # 2. Break the source-under-test and run the SAME runner again (the mutant scenario).
    (project / TARGET).write_text(_UNCOMPILABLE_TARGET, encoding="utf-8")
    branch: str
    result: SuiteResult | None = None
    try:
        result = runner.run(str(project))
    except RuntimeError as error:
        branch = f"ERROR — the guard raised (zero-test or test-count drop): {error}"
    else:
        if result.failed:
            branch = (
                f"KILLED — GUT ran the broken suite and it failed at runtime "
                f"(tests={result.tests}, failures={result.failures}, errors={result.errors})"
            )
        else:
            branch = (
                f"FALSE SURVIVOR — GUT skipped the broken suite and passed the rest "
                f"(tests={result.tests}, failures={result.failures}, errors={result.errors})"
            )

    AHEAD.say(f"\n[GUT crash-safety probe] real GUT branch: {branch}")
    # The one outcome that must never happen: a clean pass off the healthy suite alone.
    assert result is None or result.failed, (
        "GUT reported a PASS for an uncompilable source-under-test at n>1 — a false survivor. "
        f"The baseline-test-count-drop guard failed to fire. Observed: {branch}"
    )
    assert_no_canary(runner)


@_ahead
def test_gdunit4_crash_safety_never_reports_a_false_survivor_at_n_gt_1(tmp_path: Path) -> None:
    """The GdUnit4 peer of the GUT probe above — and the reason ADR-0011's claim is no longer n=1.

    GdUnit4 is gdmutant's **default** runner, and it used to override nothing for crash safety: its
    whole defence was the base's "the report must reappear" guard, justified in ADR-0011 with "a
    crash writes no report". That was only ever observed against the corpus's single suite, where
    breaking ``turn_order.gd`` breaks the only suite — n=1. GUT looked exactly as safe at n=1 and
    turned out to skip-and-continue, which is a false survivor. Assuming GdUnit4 differs, on a
    single observation, on the default path, is precisely the bet that is not worth making.

    So this drives the same shape GUT gets: a **healthy baseline first**, then — with a SECOND,
    independent suite (``test_independent.gd``) that compiles and passes on its own —
    ``turn_order.gd`` is made uncompilable and the SAME runner is run again. The invariant is
    **never a false survivor**: a kill (``failures``/``errors`` > 0) or an error (a guard raises),
    but never a passing `SuiteResult`. It records which branch real GdUnit4 took so CI documents the
    behavior instead of the docs asserting it.

    Observed (GdUnit4 v6.1.3, Godot 4.7): **abort-at-discovery.** GdUnit4 loads every suite up
    front, so the unparseable one aborts the whole run — "Script errors were detected during test
    discovery!", exit 105, no report written, and the healthy suite never ran. Unlike GUT, there is
    no healthy-suites-green report for a drop guard to measure, which is why `GdUnit4Runner` has
    none. If that ever changes, this probe is what fails first.
    """
    if not ADDON.is_dir():
        pytest.skip("GdUnit4 addon not installed — run python scripts/install_gdunit4.py")
    from gdmutant.adapters.gdscript.runner import GdUnit4Runner

    project = _corpus_copy(tmp_path)
    # Sanity: the second, independent suite is present, so this is genuinely an n>1 run.
    assert (project / "test" / "test_independent.gd").is_file()

    runner = _pre_imported(GdUnit4Runner(test_path="res://test", godot=str(_GODOT)))
    # 1. Healthy baseline (as the engine runs first): every suite loads and passes.
    baseline = runner.run(str(project))
    assert baseline.passed and baseline.tests >= 5, (
        f"the healthy GdUnit4 baseline should pass with both suites loaded, got {baseline}"
    )

    # 2. Break the source-under-test and run the SAME runner again (the mutant scenario).
    (project / TARGET).write_text(_UNCOMPILABLE_TARGET, encoding="utf-8")
    branch: str
    result: SuiteResult | None = None
    try:
        result = runner.run(str(project))
    except RuntimeError as error:
        branch = f"ERROR — a guard raised (no report, or a zero-test report): {error}"
    else:
        if result.failed:
            branch = (
                f"KILLED — GdUnit4 ran the broken suite and it failed "
                f"(tests={result.tests}, failures={result.failures}, errors={result.errors})"
            )
        else:
            branch = (
                f"FALSE SURVIVOR — GdUnit4 skipped the broken suite and passed the rest "
                f"(tests={result.tests}, failures={result.failures}, errors={result.errors})"
            )

    AHEAD.say(f"\n[GdUnit4 crash-safety probe] real GdUnit4 branch: {branch}")
    # The one outcome that must never happen: a clean pass off the healthy suite alone.
    assert result is None or result.failed, (
        "GdUnit4 reported a PASS for an uncompilable source-under-test at n>1 — a false survivor, "
        f"on the DEFAULT runner. Observed: {branch}"
    )


# GDScript has no exceptions (engine.runner._SCRIPT_ERROR_MARKER's docstring): an out-of-bounds
# array access aborts only the CURRENT FUNCTION CALL at that statement and the call returns the
# declared return type's default -- bool's default is `false`. silently_wrong() never reaches
# `return true`. A test that happens to assert `is_false()`/`assert_false()` on the result would
# see a normal, passing assertion despite the function never completing -- a per-test-method
# sibling of one JavaScript tester's issue 6150 (a mutant that broke test collection was scored
# Survived because the runner only read recorded assertion results, never "did the code under
# test actually run").
# Referenced via `preload`, not `class_name`, so this probe needs no Godot import-cache warm-up:
# the file is added to the project copy AFTER `_corpus_copy`'s one-time `--import` scan runs.
_SILENTLY_WRONG_LIB = """extends RefCounted

static func silently_wrong() -> bool:
	var empty: Array = []
	var _boom = empty[0]  # out-of-bounds -> runtime SCRIPT ERROR; the call aborts HERE
	return true  # never reached if the abort above is real
"""

_GDUNIT_SCRIPT_ERROR_PROBE_SUITE = """extends GdUnitTestSuite

func test_masked_by_default_return() -> void:
	var lib = preload("res://silently_wrong_lib.gd")
	assert_bool(lib.silently_wrong()).is_false()
"""

_GUT_SCRIPT_ERROR_PROBE_SUITE = """extends GutTest

func test_masked_by_default_return():
	var lib = preload("res://silently_wrong_lib.gd")
	assert_false(lib.silently_wrong())
"""


@_ahead
def test_gdunit4_runtime_script_error_is_never_a_silent_pass(tmp_path: Path) -> None:
    """Pins the crash-safety property one level BELOW "zero tests collected" (the two probes
    above, and `GdUnit4Runner`'s class docstring): a test whose suite loads fine and whose own
    assertion nominally passes, but only because the assertion happens to match the default
    value a runtime-aborted function call returns. See the fixtures' comment for why that
    coincidence is possible at all.

    The only thing standing between this and a false SURVIVED is GdUnit4's OWN runtime-error
    interception (`GodotGdErrorMonitor`, gated by the `gdunit4/settings/report/godot/script_error`
    project setting, which `GdUnitSettings.is_report_script_errors()` defaults to `true`) turning
    the SCRIPT ERROR into a failure report before gdmutant ever reads the JUnit XML. gdmutant
    passes no flag that touches this setting, so a future GdUnit4 release shipping that default
    off would silently flip this from a kill to a false survivor with no change to gdmutant's own
    code -- this test is what would go red first.
    """
    if not ADDON.is_dir():
        pytest.skip("GdUnit4 addon not installed — run python scripts/install_gdunit4.py")
    from gdmutant.adapters.gdscript.runner import GdUnit4Runner

    project = _corpus_copy(tmp_path)
    (project / "silently_wrong_lib.gd").write_text(_SILENTLY_WRONG_LIB, encoding="utf-8")
    suite_dir = project / "test_script_error_probe"
    suite_dir.mkdir()
    (suite_dir / "test_silent_script_error.gd").write_text(
        _GDUNIT_SCRIPT_ERROR_PROBE_SUITE, encoding="utf-8"
    )

    runner = _pre_imported(
        GdUnit4Runner(test_path="res://test_script_error_probe", godot=str(_GODOT))
    )
    result = runner.run(str(project))
    assert result.failed, (
        "GdUnit4 reported a PASS for a runtime SCRIPT ERROR whose aborted-call default happened "
        f"to satisfy the test's own assertion — a false survivor: {result}"
    )
    assert result.tests == 1, f"expected exactly the probe's one test, got {result}"


@_ahead
def test_gut_runtime_script_error_is_never_a_silent_pass(tmp_path: Path) -> None:
    """The GUT peer of the GdUnit4 probe above — same question, same fixtures.

    GUT's own runtime-error interception (`GutErrorTracker`, installed via `OS.add_logger` —
    `corpus/addons/gut/error_tracker.gd`) fails a test that produced an unhandled engine/script
    error even when the test's own assertion passed, gated by `-gfailure_error_types` defaulting
    to include `engine` (`gut_config.gd`'s `failure_error_types` default). gdmutant passes no
    `-gfailure_error_types` override, so it relies entirely on that shipped default; if a future
    GUT release drops `engine` from it, this is what would go red first — before a real mutation
    run started scoring runtime-broken mutants as caught.
    """
    if not GUT_ADDON.is_dir():
        pytest.skip("GUT addon not installed — run python scripts/install_gut.py")
    from gdmutant.adapters.gdscript.runner import GutRunner

    project = _corpus_copy(tmp_path)
    (project / "silently_wrong_lib.gd").write_text(_SILENTLY_WRONG_LIB, encoding="utf-8")
    suite_dir = project / "gut_test_script_error_probe"
    suite_dir.mkdir()
    (suite_dir / "test_silent_script_error_gut.gd").write_text(
        _GUT_SCRIPT_ERROR_PROBE_SUITE, encoding="utf-8"
    )

    runner = _pre_imported(
        GutRunner(test_dir="res://gut_test_script_error_probe", godot=str(_GODOT))
    )
    result = runner.run(str(project))
    assert result.failed, (
        "GUT reported a PASS for a runtime SCRIPT ERROR whose aborted-call default happened to "
        f"satisfy the test's own assertion — a false survivor: {result}"
    )
    assert result.tests == 1, f"expected exactly the probe's one test, got {result}"
    assert_no_canary(runner)


@_ahead
def test_gdunit4_report_cleanup_never_touches_an_unrelated_directory(tmp_path: Path) -> None:
    """GdUnit4's own end-of-session cleanup (``cleanup_report_history``) deletes any directory under
    the report base path whose name starts with ``report_``, reading whatever follows the prefix
    as an integer via GDScript's ``String.to_int()`` — which silently returns ``0`` for non-numeric
    text instead of erroring. A directory that merely shares the prefix (some other tool's output, a
    manually named folder) is therefore treated as index 0 and deleted alongside GdUnit4's own old
    numbered reports, confirmed directly against real GdUnit4 v6.1.3 source.

    ``GdUnit4Runner.command``'s ``-rc 1`` flag happens to make this unreachable here: GdUnit4's own
    ``current_report_history_index`` getter is hardcoded to ``1`` whenever ``max_report_history`` is
    not greater than 1, skipping the directory scan entirely, so the cleanup threshold is always
    ``1 - 1 - 1 == -1`` and nothing can ever satisfy the deletion check. That is an accident of
    GdUnit4's own branching, not a documented guarantee, so this pins it directly against the real
    runner: an unrelated ``report_``-prefixed directory sitting next to gdmutant's own report must
    survive real, repeated GdUnit4 runs (one per mutant, in practice) untouched.
    """
    if not ADDON.is_dir():
        pytest.skip("GdUnit4 addon not installed — run python scripts/install_gdunit4.py")
    from gdmutant.adapters.gdscript.runner import GdUnit4Runner

    project = _corpus_copy(tmp_path)
    unrelated = project / "reports" / "report_coverage_html"
    unrelated.mkdir(parents=True)
    marker = unrelated / "marker.txt"
    marker.write_text("not a GdUnit4 report — some other tool's output", encoding="utf-8")

    runner = _pre_imported(GdUnit4Runner(test_path="res://test", godot=str(_GODOT)))
    # Run it more than once: gdmutant calls this once per mutant, so the property must hold across
    # repeated invocations against the same project, not just the first.
    for _ in range(2):
        result = runner.run(str(project))
        assert result.passed

    assert unrelated.is_dir(), "an unrelated report_-prefixed directory was deleted"
    assert marker.is_file(), "the unrelated directory's contents were deleted"


@_ahead
def test_gdunit4_empty_discovery_is_diagnosed_as_discovery_not_a_crash(tmp_path: Path) -> None:
    """A wrong ``--tests`` path must not be reported as a Godot crash.

    GdUnit4 exits **0** and writes no report when discovery finds no suites, so the base runner's
    "wrote no report — Godot may have failed to run" sends the user to debug a crash that is not
    happening. This pins that `GdUnit4Runner` reads GdUnit4's own "No test cases found" and says
    what to fix instead — against the real binary, because the whole hint hangs off a string only
    real GdUnit4 emits.
    """
    if not ADDON.is_dir():
        pytest.skip("GdUnit4 addon not installed — run python scripts/install_gdunit4.py")
    from gdmutant.adapters.gdscript.runner import GdUnit4Runner

    project = _corpus_copy(tmp_path)
    # res://harness holds the CommandRunner harness script — real, but not a GdUnit4 suite.
    runner = _pre_imported(GdUnit4Runner(test_path="res://harness", godot=str(_GODOT)))
    with pytest.raises(RuntimeError) as excinfo:
        runner.run(str(project))
    message = str(excinfo.value)
    assert "discovered no test suites" in message, message
    assert "--tests" in message, message
    # Never the addon hint's trigger phrase: the addon plainly loaded, it just found nothing.
    assert "wrote no report" not in message, message


@_ahead
def test_statement_deletion_mutants_all_compile_in_godot(tmp_path: Path) -> None:
    """ADR-0007's falsifiable check: every statement-deletion mutant gdmutant emits for the corpus
    must actually *load* in Godot. gdtoolkit has no return-path analysis, so if the generation-time
    return-guard is ever unsound, a deletion would fail to compile here — the exact failure the
    guard exists to prevent (a mutant that hangs one runner / errors the other). `--check-only`
    exits 0 even on a parse error, so the assertion scrapes stderr."""
    from gdmutant.adapters.gdscript import generate_mutants

    source = (CORPUS / TARGET).read_text(encoding="utf-8")
    deletions = [
        m
        for m in generate_mutants(str(CORPUS / TARGET), source)
        if m.operator_id == "statement-deletion"
    ]
    assert deletions, "the corpus should exercise the statement-deletion operator"
    for m in deletions:
        script = tmp_path / f"del_{m.span.line}.gd"
        script.write_text(m.apply(source), encoding="utf-8")
        result = subprocess.run(
            [str(_GODOT), "--headless", "--check-only", "--script", str(script)],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert "Parse Error" not in result.stderr and "SCRIPT ERROR" not in result.stderr, (
            f"statement-deletion at line {m.span.line} does not compile in Godot — the return-path "
            f"guard is unsound (ADR-0007):\n{result.stderr[-600:]}"
        )


# An adversarial source the *corpus* doesn't contain: a typed lambda (whose sole return, if deleted,
# is a Godot "not all code paths return a value" error) and property getters, which take the
# property's type, plus the cases the guard must still allow. The corpus has neither, so without
# this the live oracle would never exercise those paths.
_TYPED_LAMBDA_SOURCE = """extends Node

var _hp := 1
var typed_hp: int:
	get:
		return _hp + 1
var inferred_hp := 1:
	get:
		return _hp + 2
var untyped_hp:
	set(value):
		if value < 0:
			return
		_hp = value
	get:
		return _hp + 3


func with_typed_lambda() -> void:
	var typed := func() -> int:
		return 9
	var untyped := func():
		return 7
	print(typed.call() + untyped.call())


func typed_with_backstop(a: int) -> int:
	if a < 0:
		return 0
	return a
"""


@_ahead
def test_typed_lambda_return_deletion_is_guarded_and_emitted_deletions_compile(
    tmp_path: Path,
) -> None:
    """Closes the typed-lambda gap: a `lambda_header` carries the same `-> TYPE_HINT` as a
    function, so a typed lambda's return is a return-value requirement Godot enforces. Assert the
    guard never emits that sole return, and that every deletion it *does* emit for this adversarial
    source loads clean in real Godot (the untyped lambda's return and the backstopped early one).
    The same goes for a property's `get` body, and Godot must really refuse the one whose type is
    only inferred, or the guard would be hiding a mutant for nothing."""
    from gdmutant.adapters.gdscript import generate_mutants

    script_path = tmp_path / "typed_lambda.gd"
    deletions = [
        m
        for m in generate_mutants(str(script_path), _TYPED_LAMBDA_SOURCE)
        if m.operator_id == "statement-deletion"
    ]
    # The typed lambda's sole `return 9` must never be a deletion target.
    assert not any(m.original == "return 9" for m in deletions), (
        "the typed lambda's sole return was emitted — the guard is unsound"
    )
    # The untyped lambda's return and the typed function's backstopped early return are allowed.
    emitted = {m.original for m in deletions}
    assert "return 7" in emitted and "return 0" in emitted
    assert "_hp = value" in emitted and "return _hp + 3" in emitted
    assert "return" in emitted, "the setter's bare return was not emitted"
    assert "return _hp + 1" not in emitted and "return _hp + 2" not in emitted

    def load_errors(name: str, mutated: str) -> str:
        script = tmp_path / name
        script.write_text(mutated, encoding="utf-8")
        return subprocess.run(
            [str(_GODOT), "--headless", "--check-only", "--script", str(script)],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        ).stderr

    # Every emitted deletion must actually load in Godot.
    for m in deletions:
        stderr = load_errors(f"typed_lambda_del_{m.span.line}.gd", m.apply(_TYPED_LAMBDA_SOURCE))
        assert "Parse Error" not in stderr and "SCRIPT ERROR" not in stderr, (
            f"emitted deletion at line {m.span.line} does not compile in Godot:\n{stderr[-600:]}"
        )
    refused = load_errors(
        "inferred_getter.gd", _TYPED_LAMBDA_SOURCE.replace("return _hp + 2", "pass")
    )
    assert "Not all code paths return a value" in refused, refused[-600:]


@_ahead
def test_command_harness_fails_fast_on_an_uncompilable_target(tmp_path: Path) -> None:
    """A mutant that makes the target uncompilable must make the CommandRunner harness exit
    NON-ZERO promptly — not exit 0 (a false PASS that would let a broken mutant survive) and not
    hang. The reference harness gates on ``GDScript.can_instantiate()`` before calling the target.
    The ``timeout=`` here doubles as the hang guard: a hang raises TimeoutExpired and fails."""
    project = _corpus_copy(tmp_path, addons=False)
    harness = ["--headless", "--path", str(project), "--script", "res://harness/run_tests.gd"]

    healthy = subprocess.run(
        [str(_GODOT), *harness], capture_output=True, encoding="utf-8", errors="replace", timeout=60
    )
    assert healthy.returncode == 0, f"the healthy harness should pass:\n{healthy.stderr[-600:]}"

    # Overwrite the target with a Godot compile error (a parse gdtoolkit accepts but Godot won't).
    (project / TARGET).write_text(
        "class_name TurnOrder\nextends RefCounted\nfunc broken( ->:\n", encoding="utf-8"
    )
    broken = subprocess.run(
        [str(_GODOT), *harness], capture_output=True, encoding="utf-8", errors="replace", timeout=60
    )
    assert broken.returncode != 0, (
        "the harness exited 0 on an uncompilable target — a false PASS:\n"
        f"{(broken.stdout + broken.stderr)[-600:]}"
    )


@_ahead
def test_the_benchmarks_real_godot_scenario_does_the_documented_work() -> None:
    """`scripts/benchmark.py`'s opt-in `godot-corpus` scenario is the realistic end-to-end number.

    It lives here rather than in `tests/test_benchmark.py` because it launches Godot once per
    mutant, and this file is the one the mutation sweep leaves out. Only the work is asserted, the
    same pinned total and kill count as the runner tests above, never the time."""
    import importlib.util

    script = REPO_ROOT / "scripts" / "benchmark.py"
    spec = importlib.util.spec_from_file_location("benchmark", script)
    assert spec and spec.loader
    benchmark = importlib.util.module_from_spec(spec)
    sys.modules["benchmark"] = benchmark
    spec.loader.exec_module(benchmark)

    result = benchmark.measure_godot_corpus(str(_GODOT), repeat=1)
    assert (result.mutants, result.killed) == (EXPECTED_TOTAL, EXPECTED_KILLED)
    assert len(result.times) == 1


# Marker placement (docs/decisions/0017, Plan step 1). The ADR's bar for step 1: every marked
# corpus file parses, keeps its error line numbers, and every spot that can take a marker fires.
# Only Godot can show any of that, so these mark the corpus in a throwaway copy and run it.
#
# Nothing records hits in gdmutant yet: that is step 2. So these tests bring a stand-in recorder.
# `_GdmMarks` is a ``class_name`` script with a static ``hit``, which the marker text
# ``_GdmMarks.hit(N); `` calls exactly as it would call an autoload of that name. It is a class and
# not the autoload the ADR describes because the corpus's command harness loads the code under test
# in its ``_init``, before Godot has registered any autoload. A marker naming an autoload fails to
# compile there ("Identifier not found"), while a global class resolves. A small autoload writes the
# hits to a file when Godot exits.

_MARKER_HITS = "_gdm_hits.json"

_RECORDER = """class_name _GdmMarks
extends Object
## Stand-in marker recorder for the live test. Records each spot once.
static var hits := {}
static func hit(spot: int) -> void:
\thits[spot] = true
"""

_WRITER = f"""extends Node
## Writes the recorded spots when Godot exits, the way the ADR collects them.
func _notification(what: int) -> void:
\tif what == NOTIFICATION_PREDELETE:
\t\tvar out := FileAccess.open("res://{_MARKER_HITS}", FileAccess.WRITE)
\t\tout.store_string(JSON.stringify(_GdmMarks.hits.keys()))
"""

# A driver that calls every function in turn_order.gd, so every spot in it can fire. `_initialize`
# rather than `_init`, so it runs after the autoload that writes the hits exists.
_CALL_EVERYTHING = """extends SceneTree
func _initialize() -> void:
\tvar t: GDScript = load("res://turn_order.gd")
\tt.acts_before(5, 3)
\tt.clamp_initiative(-3, 10)
\tt.clamp_initiative(12, 10)
\tt.clamp_initiative(6, 10)
\tt.is_adjacent(1, 1, 1, 2)
\tt.can_act(true, false)
\tt.ties_favor_earlier()
\tquit()
"""

# The elif rule's proof case: `n > 50` -> `n >= 50` is killed by grade(50), whose path evaluates
# the elif condition and never enters the elif body.
_GRADE = """extends RefCounted
static func grade(n: int) -> String:
\tif n > 90:
\t\treturn "A"
\telif n > 50:
\t\treturn str(n - 1)
\treturn "C"
"""
_CALL_GRADE_50 = """extends SceneTree
func _initialize() -> void:
\tvar g: GDScript = load("res://grade.gd")
\tprint("GRADE|", g.grade(50))
\tquit()
"""

# Line 7 fails at runtime, and line 4 of `bad.gd` fails to compile. Both lines hold a mutant, so
# both get a marker in front of them, and the error must still name the same line.
_RUNTIME_ERROR = """extends RefCounted
static func boom(n: int) -> int:
\tvar total := n + 1
\tif total > 1:
\t\tvar missing: Variant = null
\t\tprint(total - 1)
\t\treturn missing.size() + total
\treturn total
"""
_COMPILE_ERROR = """extends RefCounted
static func f(a: int) -> int:
\tvar b := a + 1
\tvar s: String = b - 1
\treturn b
"""
_CALL_BOOM = """extends SceneTree
func _initialize() -> void:
\tvar b: GDScript = load("res://boom.gd")
\tb.boom(5)
\tload("res://bad.gd")
\tquit()
"""


def _marker_project(
    tmp_path: Path, name: str, extra: dict[str, str], marked: bool, addons: bool = True
) -> Path:
    """A copy of the corpus with `extra` files added, the recorder installed, and, if `marked`,
    every .gd file that has mutants replaced by its marked source. The unmarked copy gets the same
    recorder so the markers are the only difference between the two."""

    def build(project: Path) -> None:
        for relative, text in extra.items():
            (project / relative).write_text(text, encoding="utf-8", newline="\n")
        (project / "_gdm_marks.gd").write_text(_RECORDER, encoding="utf-8", newline="\n")
        (project / "_gdm_writer.gd").write_text(_WRITER, encoding="utf-8", newline="\n")
        settings = project / "project.godot"
        settings.write_text(
            settings.read_text(encoding="utf-8")
            + '\n[autoload]\n\n_GdmHitsWriter="*res://_gdm_writer.gd"\n',
            encoding="utf-8",
            newline="\n",
        )
        if marked:
            for target in ["turn_order.gd", *extra]:
                path = project / target
                source = path.read_text(encoding="utf-8")
                result = place_markers(source, generate_mutants(target, source))
                path.write_text(result.source, encoding="utf-8", newline="\n")

    key = ("marker", tuple(sorted(extra.items())), marked)
    return _imported_copy(tmp_path / name, key, build, addons)


def _marked_corpus_file(relative: str) -> MarkedSource:
    source = (CORPUS / relative).read_text(encoding="utf-8")
    return place_markers(source, generate_mutants(relative, source))


def _run_scene(project: Path, script: str) -> str:
    """Run a SceneTree script in `project` and return its combined output."""
    assert _GODOT is not None
    done = subprocess.run(
        [_GODOT, "--headless", "--path", str(project), "--script", script],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    return done.stdout + done.stderr


def _marker_hits(project: Path) -> set[int]:
    """The spots the last run recorded. The file is written at exit even when nothing was hit,
    so a missing file means the writer never ran, never that no spot fired."""
    path = project / _MARKER_HITS
    assert path.is_file(), f"no {_MARKER_HITS}: the hit writer did not run"
    hits = {int(spot) for spot in json.loads(path.read_text(encoding="utf-8"))}
    path.unlink()
    return hits


def _marker_runners() -> list[tuple[str, Runner]]:
    assert _GODOT is not None
    harness = [_GODOT, "--headless", "--path", ".", "--script", "res://harness/run_tests.gd"]
    runners: list[tuple[str, Runner]] = [("command", CommandRunner(command=harness))]
    if (CORPUS / "addons" / "gdUnit4").is_dir():
        runners.append(("gdunit4", _pre_imported(GdUnit4Runner(godot=_GODOT))))
    if (CORPUS / "addons" / "gut").is_dir():
        runners.append(("gut", _pre_imported(GutRunner(test_dir="res://gut_test", godot=_GODOT))))
    return runners


@pytest.mark.parametrize("runner_name", ["command", "gdunit4", "gut"])
@_ahead
def test_the_marked_corpus_passes_its_tests_exactly_as_before(
    tmp_path: Path, runner_name: str
) -> None:
    runners = dict(_marker_runners())
    if runner_name not in runners:
        pytest.skip(f"{runner_name} addon not installed")
    runner = runners[runner_name]
    results: dict[bool, SuiteResult] = {}
    hits: dict[bool, set[int]] = {}
    for marked in (False, True):
        project = _marker_project(tmp_path, f"{runner_name}-{marked}", {}, marked)
        results[marked] = runner.run(str(project))
        hits[marked] = _marker_hits(project)
    plain, marked_result = results[False], results[True]
    assert plain.passed, plain.detail
    assert (marked_result.tests, marked_result.failures, marked_result.errors) == (
        plain.tests,
        plain.failures,
        plain.errors,
    ), marked_result.detail
    assert plain.tests > 0
    assert hits[False] == set()  # no markers, no hits: the writer reports only what fired
    # The corpus tests leave can_act and ties_favor_earlier untested on purpose. Their spots must
    # stay silent, and every other spot must fire.
    spots = {spot.line: spot.id for spot in _marked_corpus_file("turn_order.gd").spots}
    untested = {spots[27], spots[32]}
    assert hits[True] == set(spots.values()) - untested
    assert_no_canary(runner)


@_ahead
def test_every_spot_fires_when_every_function_is_called(tmp_path: Path) -> None:
    project = _marker_project(
        tmp_path, "all", {"_call.gd": _CALL_EVERYTHING}, marked=True, addons=False
    )
    output = _run_scene(project, "res://_call.gd")
    assert "SCRIPT ERROR" not in output, output
    result = _marked_corpus_file("turn_order.gd")
    assert not any(isinstance(p, RunEverything) for p in result.placements)
    assert _marker_hits(project) == {spot.id for spot in result.spots}


@_ahead
def test_an_elif_condition_marker_fires_on_a_path_that_skips_the_elif_body(
    tmp_path: Path,
) -> None:
    project = _marker_project(
        tmp_path,
        "elif",
        {"grade.gd": _GRADE, "_call.gd": _CALL_GRADE_50},
        marked=True,
        addons=False,
    )
    output = _run_scene(project, "res://_call.gd")
    assert "GRADE|C" in output, output
    mutants = generate_mutants("grade.gd", _GRADE)
    result = place_markers(_GRADE, mutants)
    (elif_spot,) = {
        placement
        for mutant, placement in zip(mutants, result.placements, strict=True)
        if mutant.span.line == 5 and mutant.original == ">"
    }
    body_spot = next(spot.id for spot in result.spots if spot.line == 6)
    hits = _marker_hits(project)
    assert elif_spot in hits
    assert body_spot not in hits  # the path really did skip the elif body


@_ahead
def test_marked_code_reports_errors_on_the_same_lines(tmp_path: Path) -> None:
    files = {"boom.gd": _RUNTIME_ERROR, "bad.gd": _COMPILE_ERROR, "_call.gd": _CALL_BOOM}
    lines: dict[bool, list[tuple[str, str]]] = {}
    for marked in (False, True):
        project = _marker_project(tmp_path, f"errors-{marked}", files, marked, addons=False)
        output = _run_scene(project, "res://_call.gd")
        lines[marked] = re.findall(r"res://(boom|bad)\.gd:(\d+)", output)
    # Both errors really happened, on the lines the fixtures put them on.
    assert ("boom", "7") in lines[False]
    assert ("bad", "4") in lines[False]
    assert lines[True] == lines[False]
    # And the marked copy did put a marker on both of those lines.
    for name, text, line in (("boom.gd", _RUNTIME_ERROR, 7), ("bad.gd", _COMPILE_ERROR, 4)):
        spots = place_markers(text, generate_mutants(name, text)).spots
        assert line in {spot.line for spot in spots}


# Coverage analysis (docs/decisions/0017, Plan step 2): the marker run and the "no coverage"
# verdict, through the shipped CLI and the engine, against real Godot. The bar is the ADR's
# two-sided evidence. With markers on, every mutant must get the verdict it gets with markers off,
# except that "no coverage" may stand in for "survived" and nothing else. And a broken map, or a
# recorder that never ran, must be caught rather than reported.

_GODOT_EXE = _GODOT or ""


def _coverage_project(
    tmp_path: Path, name: str, extra: dict[str, str], autoloads: str = "", addons: bool = True
) -> Path:
    """A corpus copy with `extra` files and any `autoloads` lines added, then imported."""

    def build(project: Path) -> None:
        for relative, text in extra.items():
            path = project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        if autoloads:
            settings = project / "project.godot"
            settings.write_text(
                settings.read_text(encoding="utf-8") + f"\n[autoload]\n\n{autoloads}\n",
                encoding="utf-8",
                newline="\n",
            )

    key = ("coverage", tuple(sorted(extra.items())), autoloads)
    return _imported_copy(tmp_path / name, key, build, addons)


def _fixtures(tmp_path: Path, name: str, framework: str) -> Path:
    """A corpus copy holding every fixture of the deferred and per-file tests below, with
    `framework`'s test folders, imported (`_coverage_project`).

    One project serves them all, not one each, because each different project costs one more
    import scan (`_imported_copy`), and each test points its runner at a folder of its own, so the
    other folders never run. No fixture here adds an autoload, which would run under every test;
    the tests whose fixtures do keep projects of their own."""
    return _coverage_project(tmp_path, name, _fixture_files(framework))


def _fixture_files(framework: str) -> dict[str, str]:
    """Every file `_fixtures` writes for `framework`, by path."""
    ordered = "ordered_test" if framework == "gdunit4" else "ordered_gut"
    seed_body, _ = _shared_bodies(framework)
    seeder = _suite(framework, "seeds", "\tShared.seed()\n" + seed_body)
    return {
        "split.gd": _SPLIT,
        **_split_tests(framework),
        "deferred.gd": _DEFERRED,
        **(_DEFERRED_GDUNIT if framework == "gdunit4" else _DEFERRED_GUT),
        "crossing.gd": _CROSSING,
        **_crossing_tests(framework),
        "shared.gd": _SHARED,
        **_coupled_tests(framework, "coupled_test" if framework == "gdunit4" else "coupled_gut"),
        f"{ordered}/test_a_one.gd": seeder,
        f"{ordered}/test_b_two.gd": seeder,
    }


def _runner_args(runner: str, tests: str | None = None) -> list[str]:
    if runner == "command":
        return [
            "--runner",
            "command",
            "--command",
            f"{_GODOT_EXE} --headless --path . --script res://harness/run_tests.gd",
            "--godot",
            _GODOT_EXE,
        ]
    if runner == "gut":
        return ["--runner", "gut", "--tests", tests or "res://gut_test", "--godot", _GODOT_EXE]
    return ["--runner", "gdunit4", "--tests", tests or "res://test", "--godot", _GODOT_EXE]


def _gdmutant(
    project: Path, target: str, extra: list[str], out: Path
) -> tuple[subprocess.CompletedProcess[str], dict | None]:
    """Run the shipped CLI and return the process and the JSON report (None if none was written)."""
    cmd = [sys.executable, "-m", "gdmutant.cli", "run", str(project / target)]
    cmd += ["--project", str(project), "--json", str(out), *extra]
    done = subprocess.run(
        cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=1800, check=False
    )
    assert_no_canary_on_stderr(done.stderr)
    report = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else None
    return done, report


def _statuses(report: dict) -> dict[tuple[int, int, str, str], str]:
    ((_, entry),) = report["files"].items()
    return {
        (
            m["location"]["start"]["line"],
            m["location"]["start"]["column"],
            m["mutatorName"],
            m["replacement"],
        ): m["status"]
        for m in entry["mutants"]
    }


def _assert_two_sided(off: dict, on: dict) -> set[tuple[int, int, str, str]]:
    """Every mutant's verdict with markers on equals its verdict with markers off, except that a
    mutant reported NoCoverage must have SURVIVED with markers off. Returns the NoCoverage keys."""
    before, after = _statuses(off), _statuses(on)
    assert before.keys() == after.keys(), "markers changed which mutants exist"
    uncovered = {key for key, status in after.items() if status == "NoCoverage"}
    for key, status in after.items():
        if key in uncovered:
            assert before[key] == "Survived", (
                f"{key} is NoCoverage with markers on but {before[key]} with markers off: a "
                "mutant a real run treats differently was hidden"
            )
        else:
            assert status == before[key], f"{key}: {before[key]} off, {status} on"
    return uncovered


def _both_ways(
    tmp_path: Path, project: Path, target: str, args: list[str]
) -> tuple[dict, dict, str, dict[str, float]]:
    """Run gdmutant on `target` with markers off, then on. Returns both reports, the markers-on
    stdout, and the wall-clock of each run."""
    times: dict[str, float] = {}
    reports: dict[str, dict] = {}
    stdout = ""
    for mode in ("off", "all"):
        started = time.monotonic()
        done, report = _gdmutant(
            project, target, [*args, "--coverage-analysis", mode], tmp_path / f"{mode}.json"
        )
        times[mode] = time.monotonic() - started
        assert done.returncode == 0, f"{mode}: exit {done.returncode}\n{done.stdout}\n{done.stderr}"
        assert report is not None
        reports[mode] = report
        stdout = done.stdout
    return reports["off"], reports["all"], stdout, times


@pytest.mark.parametrize("runner", ["command", "gdunit4", "gut"])
@_ahead
def test_coverage_analysis_gives_every_mutant_the_verdict_it_gets_without_it(
    tmp_path: Path, runner: str
) -> None:
    if runner == "gdunit4" and not ADDON.is_dir():
        pytest.skip("GdUnit4 addon not installed")
    if runner == "gut" and not GUT_ADDON.is_dir():
        pytest.skip("GUT addon not installed")
    project = _corpus_copy(tmp_path, addons=runner != "command")
    args = [*_runner_args(runner), "--coverage-analysis", "all"]
    started = time.monotonic()
    done, on = _gdmutant(project, TARGET, args, tmp_path / "all.json")
    seconds = time.monotonic() - started
    assert done.returncode == 0, f"all: exit {done.returncode}\n{done.stdout}\n{done.stderr}"
    assert on is not None
    # Markers off is the pinned corpus run, shared with that runner's pinned test above, and read
    # second so this test seldom waits for it. Were it ever a run with markers on, its three
    # coverage-gap mutants would read NoCoverage on both sides and `_assert_two_sided` would fail
    # on them, rather than pass by comparing a run to one like it.
    off = _corpus_report(runner, tmp_path)
    uncovered = _assert_two_sided(off, on)
    # Not vacuous: can_act and ties_favor_earlier are untested on purpose, so their three mutants
    # are exactly the ones no test reaches, and every one of them is self-checked.
    assert {(line, col) for line, col, _, _ in uncovered} == {(27, 15), (27, 19), (32, 9)}
    # And the run with markers on scores the corpus exactly: a runner that let every mutant
    # survive would agree with itself both ways, and pass the check above.
    assert Counter(_statuses(on).values()) == {
        "Killed": EXPECTED_KILLED,
        "Survived": len(EXPECTED_SURVIVORS) - len(uncovered),
        "NoCoverage": len(uncovered),
    }
    assert (
        "Coverage self-check: re-ran 3 of the 3 no-coverage mutants against the whole suite"
        in done.stdout
    )
    AHEAD.say(f"\n{runner}: markers on {seconds:.1f}s")


class _Sabotaged:
    """Wraps the real marker, then breaks the copy after marking: the ADR's "a hook that never
    fires, a dropped credit". `drop_spot` makes the recorder ignore one spot, `no_writer` removes
    the autoload that writes the hits file."""

    def __init__(self, drop_spot: int | None = None, no_writer: bool = False) -> None:
        self.inner = GDScriptMarker(godot=_GODOT_EXE)
        self.drop_spot = drop_spot
        self.no_writer = no_writer

    def mark(self, copy_dir: str, files: Any) -> MarkedCopy:
        marked = self.inner.mark(copy_dir, files)
        copy = Path(copy_dir)
        if self.drop_spot is not None:
            marks = copy / RECORDER_DIR / "marks.gd"
            text = marks.read_text(encoding="utf-8")
            broken = text.replace(
                "static func _record(spot: int) -> void:\n\tlast[spot] = window",
                "static func _record(spot: int) -> void:\n"
                f"\tif spot == {self.drop_spot}:\n"
                "\t\treturn\n"
                "\tlast[spot] = window",
            )
            assert broken != text, "the recorder no longer has the shape this sabotage edits"
            marks.write_text(broken, encoding="utf-8", newline="\n")
        if self.no_writer:
            settings = copy / "project.godot"
            kept = [
                line
                for line in settings.read_text(encoding="utf-8").split("\n")
                if not line.startswith(WRITER_AUTOLOAD)
            ]
            settings.write_text("\n".join(kept), encoding="utf-8", newline="\n")
        return marked


def _engine_run(project: Path, marker: _Sabotaged, self_check: int | None) -> MutationRun:
    harness = [_GODOT_EXE, "--headless", "--path", ".", "--script", "res://harness/run_tests.gd"]
    target = project / TARGET
    return engine_run(
        str(project),
        str(target),
        target.read_text(encoding="utf-8"),
        CommandRunner(command=harness),
        ADAPTER,
        coverage=CoverageAnalysis.ALL,
        marker=marker,
        self_check=self_check,
    )


@_ahead
def test_a_map_missing_one_hit_is_caught_by_the_self_check(tmp_path: Path) -> None:
    project = _corpus_copy(tmp_path, addons=False)
    # The first spot is acts_before's `return`, whose `>` -> `>=` mutant the suite kills. Dropping
    # its hit makes the map call a killable mutant "no coverage".
    spots = _marked_corpus_file(TARGET).spots
    assert spots[0].line == 8
    with pytest.raises(CoverageSelfCheckFailed, match=r"turn_order\.gd:8:.*gave 'killed'"):
        _engine_run(project, _Sabotaged(drop_spot=spots[0].id), self_check=None)
    # And the project was left exactly as it was.
    assert (project / TARGET).read_text(encoding="utf-8") == (CORPUS / TARGET).read_text(
        encoding="utf-8"
    )


@_ahead
def test_a_recorder_that_never_writes_its_hits_fails_the_marker_run(tmp_path: Path) -> None:
    project = _corpus_copy(tmp_path, addons=False)
    with pytest.raises(CoverageRunFailed, match="wrote no hits file"):
        _engine_run(project, _Sabotaged(no_writer=True), self_check=None)


# Code that runs at load time, from an autoload's `_init`, is reached before any test, so its
# mutants are never "no coverage". A class-level `var` cannot take a marker at all, so it always
# runs. Only `_unused`, which nothing calls, is unreached. No test checks any of it, so with markers
# off every mutant here survives, and the two-sided check pins what markers on may change.
_BOOT = """extends Node

var booted := 10


func _init() -> void:
\tbooted = _compute(4)


func _compute(n: int) -> int:
\treturn n * 3


func _unused() -> int:
\treturn 5
"""


@_ahead
def test_load_time_code_is_reached_and_class_level_code_always_runs(tmp_path: Path) -> None:
    project = _coverage_project(
        tmp_path, "boot", {"boot.gd": _BOOT}, autoloads='Boot="*res://boot.gd"', addons=False
    )
    off, on, _, _ = _both_ways(tmp_path, project, "boot.gd", _runner_args("command"))
    uncovered = _assert_two_sided(off, on)
    assert uncovered, "nothing was uncovered, so the markers never ran"
    assert {line for line, _, _, _ in uncovered} == {15}  # `_unused` alone
    class_level = {key: s for key, s in _statuses(on).items() if key[0] == 3}
    assert class_level and set(class_level.values()) == {"Survived"}  # it ran the whole suite


# Deferred code: a `call_deferred` a test awaits, and a timer one test file starts without waiting
# that a later file observes. Both are killable only if the map credits them, so neither may be
# "no coverage". A hit anywhere in the marker run counts as reached in step 2 (per-file windows,
# where crossing files matters, are step 3). The two counters are typed rather than set to 0, which
# is the same value with no number in it to mutate: those mutants say nothing about deferred code,
# and each one cost a Godot run in both halves of the check.
_DEFERRED = """class_name Deferred
extends RefCounted

static var value: int
static var ticks: int


static func start() -> void:
\t_fire.call_deferred()


static func _fire() -> void:
\tvalue = 7


static func start_timer() -> void:
\tvar tree := Engine.get_main_loop() as SceneTree
\ttree.create_timer(0.05).timeout.connect(_tick)


static func _tick() -> void:
\tticks = 3
"""
_DEFERRED_GDUNIT = {
    "deferred_test/test_a_deferred.gd": """extends GdUnitTestSuite


func test_a_deferred_call_lands() -> void:
\tDeferred.start()
\tawait get_tree().process_frame
\tassert_int(Deferred.value).is_equal(7)


func test_b_starts_a_timer_it_does_not_wait_for() -> void:
\tDeferred.start_timer()
""",
    # The observer starts the timer itself if nothing has yet. GdUnit4's discovery order is not
    # alphabetical on every platform (Linux runs these two the other way round), so a file that
    # only ever observes would fail outright whenever it happened to run first.
    "deferred_test/test_b_observer.gd": """extends GdUnitTestSuite


func test_the_timer_started_in_another_file_fired() -> void:
\tif Deferred.ticks == 0:
\t\tDeferred.start_timer()
\tawait get_tree().create_timer(0.5).timeout
\tassert_int(Deferred.ticks).is_equal(3)
""",
}
_DEFERRED_GUT = {
    "deferred_gut/test_a_deferred.gd": """extends GutTest


func test_a_deferred_call_lands() -> void:
\tDeferred.start()
\tawait wait_frames(1)
\tassert_eq(Deferred.value, 7)


func test_b_starts_a_timer_it_does_not_wait_for() -> void:
\tDeferred.start_timer()
\tpass_test("the timer is observed by another file")
""",
    "deferred_gut/test_b_observer.gd": """extends GutTest


func test_the_timer_started_in_another_file_fired() -> void:
\tif Deferred.ticks == 0:
\t\tDeferred.start_timer()
\tawait wait_seconds(0.5)
\tassert_eq(Deferred.ticks, 3)
""",
}


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_deferred_code_a_test_observes_is_never_no_coverage(tmp_path: Path, runner: str) -> None:
    if not (ADDON if runner == "gdunit4" else GUT_ADDON).is_dir():
        pytest.skip(f"{runner} addon not installed")
    tests = _DEFERRED_GDUNIT if runner == "gdunit4" else _DEFERRED_GUT
    test_dir = "res://" + next(iter(tests)).split("/")[0]
    project = _fixtures(tmp_path, "deferred", runner)
    off, on, _, _ = _both_ways(tmp_path, project, "deferred.gd", _runner_args(runner, test_dir))
    _assert_two_sided(off, on)
    statuses = _statuses(on)
    # value = 7 in _fire, and ticks = 3 in _tick: killed both ways, never hidden.
    for line in (13, 22):
        verdicts = {s for (ln, _, _, _), s in statuses.items() if ln == line}
        assert verdicts == {"Killed"}, (line, verdicts)


# A SCRIPT ERROR outside every test: an autoload's `_ready` reads a null. Both JUnit frameworks run
# the suite green anyway, so the baseline passes, but the marker run must stop, because an error
# like this can cut short code a test would have reached.
_NOISY = """extends Node


func _ready() -> void:
\tvar missing: Variant = null
\tmissing.size()
"""
#: What the run without markers mutates: two mutants that no test reaches, each run while the
#: autoload above still errors, which is all that run is there to show. The corpus's 18 would show
#: the same thing 18 times.
_QUIET = """extends RefCounted


static func one() -> int:
\treturn 1
"""


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_script_error_outside_every_test_stops_the_marker_run(
    tmp_path: Path, runner: str
) -> None:
    if not (ADDON if runner == "gdunit4" else GUT_ADDON).is_dir():
        pytest.skip(f"{runner} addon not installed")
    project = _coverage_project(
        tmp_path,
        "noisy",
        {"noisy.gd": _NOISY, "quiet.gd": _QUIET},
        autoloads='Noisy="*res://noisy.gd"',
    )
    args = [*_runner_args(runner), "--coverage-analysis", "all"]
    done, report = _gdmutant(project, TARGET, args, tmp_path / "noisy.json")
    assert done.returncode == 1, done.stdout + done.stderr
    assert report is None
    assert "the coverage marker run was not clean" in done.stderr
    assert "runtime error" in done.stderr
    assert "SCRIPT ERROR" in done.stderr
    assert "--coverage-analysis off" in done.stderr
    # The same project without markers runs to completion: only the marker run scans for it.
    plain, plain_report = _gdmutant(
        project, "quiet.gd", _runner_args(runner), tmp_path / "plain.json"
    )
    assert plain.returncode == 0, plain.stderr
    assert plain_report is not None
    assert set(_statuses(plain_report).values()) == {"Survived"}  # both mutants ran, error and all


_CLIMB = """class_name Climb
extends RefCounted


static func to(top: int) -> int:
\tvar at := 0
\twhile at < Beat.cap(top):
\t\tat = Beat.after(at)
\treturn at
"""

#: `Beat.cap` writes one line each time `Climb.to`'s loop goes round, and slows the loop down. A
#: loop nobody stopped ends its own process after two minutes, and its last line says so.
_BEAT = """class_name Beat
extends RefCounted


static func after(at: int) -> int:
\treturn at + 1


static func cap(top: int) -> int:
\tvar unstopped := Time.get_ticks_msec() > 120000
\t_write("unstopped" if unstopped else "beat")
\tif unstopped:
\t\tOS.kill(OS.get_process_id())
\tOS.delay_msec(50)
\treturn top


static func _write(line: String) -> void:
\tvar path := "BEATS"
\tvar mode := FileAccess.READ_WRITE if FileAccess.file_exists(path) else FileAccess.WRITE
\tvar file := FileAccess.open(path, mode)
\tfile.seek_end()
\tfile.store_line("%d %s" % [OS.get_process_id(), line])
"""

_CLIMB_HARNESS = """extends SceneTree


func _initialize() -> void:
\tquit(0 if Climb.to(3) == 3 else 1)
"""


@_ahead
def test_a_timed_out_mutant_leaves_no_godot_running(tmp_path: Path) -> None:
    """Deleting the loop's only step makes it endless. gdmutant has to report that mutant as timed
    out, and stop the Godot running it instead of waiting for it to end."""
    beats = tmp_path / "beats.txt"
    harness = "harness/climb.gd"
    files = {"climb.gd": _CLIMB, "beat.gd": _BEAT, harness: _CLIMB_HARNESS}
    project = _coverage_project(tmp_path, "climb", files, addons=False)
    # Written after the import, so the shared template never holds this test's own path.
    (project / "beat.gd").write_text(_BEAT.replace("BEATS", beats.as_posix()), encoding="utf-8")
    # Godot is a child of the command, as in #365, so stopping only the command is not enough.
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import subprocess, sys\nsys.exit(subprocess.call(sys.argv[1:]))\n", encoding="utf-8"
    )
    godot = f"{_GODOT_EXE} --headless --path . --script res://{harness}"
    command = f"{sys.executable} {wrapper.as_posix()} {godot}"

    done, report = _gdmutant(
        project,
        "climb.gd",
        ["--runner", "command", "--command", command, "--timeout", "20"],
        tmp_path / "climb.json",
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert report is not None
    statuses = {(line, new): status for (line, _, _, new), status in _statuses(report).items()}
    assert statuses.pop((8, "pass")) == "Timeout", statuses
    assert set(statuses.values()) == {"Killed", "Survived"}, statuses
    written = beats.read_text(encoding="utf-8")
    rounds = Counter(line.split()[0] for line in written.splitlines())
    assert max(rounds.values()) > 20, f"no loop ran on until its timeout: {rounds}"
    assert "unstopped" not in written, "a timed-out Godot ran until it ended itself"
    time.sleep(1.0)  # 20 rounds: a Godot still running would have written
    assert beats.read_text(encoding="utf-8") == written, "a timed-out Godot is still running"


# Per-file test selection (docs/decisions/0017, Plan step 3), against real Godot and both JUnit
# frameworks. The bar is the same two-sided evidence step 2 had, with a harder question behind it: a
# mutant no longer runs every test, so a map that drops the one test file that could kill it would
# turn a kill into a survivor and nothing else in the run would say so. Every test below is either
# that check or one of the ways the ADR says the map can be wrong.

#: Three functions, one per test file below, so every mutant is reached by exactly one file and
#: killed by that file alone. A map that credited any of them to the wrong file would report a
#: survivor, which is what makes the selected runs here worth measuring.
_SPLIT = """class_name Split
extends RefCounted


static func earlier(a: int, b: int) -> bool:
\treturn a > b


static func under(value: int, cap: int) -> bool:
\treturn value < cap


static func tripled(value: int) -> int:
\treturn value * 3
"""
#: Each mutated line of `_SPLIT`, and the function it sits in.
_SPLIT_LINES = {6: "earlier", 10: "under", 14: "tripled"}


def _suite(framework: str, name: str, body: str) -> str:
    """One test suite for `framework`, holding a single test called `name` with `body`."""
    head = "extends GdUnitTestSuite" if framework == "gdunit4" else "extends GutTest"
    return f"{head}\n\n\nfunc test_{name}() -> void:\n{body}\n"


def _split_tests(framework: str) -> dict[str, str]:
    """One suite per function of `_SPLIT`, each in its own file."""
    if framework == "gdunit4":
        bodies = {
            "earlier": "\tassert_bool(Split.earlier(5, 3)).is_true()\n"
            "\tassert_bool(Split.earlier(3, 3)).is_false()",
            "under": "\tassert_bool(Split.under(1, 4)).is_true()\n"
            "\tassert_bool(Split.under(4, 4)).is_false()",
            "tripled": "\tassert_int(Split.tripled(2)).is_equal(6)",
        }
        folder = "split_test"
    else:
        bodies = {
            "earlier": "\tassert_true(Split.earlier(5, 3))\n\tassert_false(Split.earlier(3, 3))",
            "under": "\tassert_true(Split.under(1, 4))\n\tassert_false(Split.under(4, 4))",
            "tripled": "\tassert_eq(Split.tripled(2), 6)",
        }
        folder = "split_gut"
    return {
        f"{folder}/test_{name}.gd": _suite(framework, name, body) for name, body in bodies.items()
    }


def _live_runner(runner: str, tests: str, imported: bool = True) -> Runner:
    """The shipped runner for `runner`, pointed at the test directory `tests`, and unless
    `imported` is false, told its project is already imported (`_pre_imported`)."""
    live: GdUnit4Runner | GutRunner
    if runner == "gdunit4":
        live = GdUnit4Runner(test_path=tests, godot=_GODOT_EXE)
    else:
        live = GutRunner(test_dir=tests, godot=_GODOT_EXE)
    return _pre_imported(live) if imported else live


def _per_file_run(
    project: Path, runner: str, tests: str, self_check: int | None = 3, target: str = "split.gd"
) -> MutationRun:
    """Drive the engine itself with ``--coverage-analysis per-file``.

    The two-sided check below goes through the CLI, because that is what ships. This is for the
    questions the JSON report cannot answer: how many test files a given mutant actually ran,
    whether its kill was trusted, and how many marked lines the two passes disagreed about.
    """
    source = (project / target).read_text(encoding="utf-8")
    live = _live_runner(runner, tests)
    result = engine_run(
        str(project),
        str(project / target),
        source,
        live,
        ADAPTER,
        coverage=CoverageAnalysis.PER_FILE,
        marker=GDScriptMarker(godot=_GODOT_EXE),
        self_check=self_check,
    )
    assert_no_canary(live)
    return result


def _skip_without(runner: str) -> None:
    if not (ADDON if runner == "gdunit4" else GUT_ADDON).is_dir():
        pytest.skip(f"{runner} addon not installed")


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_per_file_selection_gives_every_mutant_the_verdict_it_gets_without_it(
    tmp_path: Path, runner: str
) -> None:
    """The ADR's two-sided check, with the self-check on every mutant, through the shipped CLI.

    Not vacuous: each of the three functions is reached and killed by one test file alone, so a map
    that dropped that file would report a survivor while the run still looked perfectly healthy.
    """
    _skip_without(runner)
    tests = _split_tests(runner)
    test_dir = "res://" + next(iter(tests)).split("/")[0]
    project = _fixtures(tmp_path, f"split-{runner}", runner)
    args = _runner_args(runner, test_dir)
    off, off_report = _gdmutant(project, "split.gd", args, tmp_path / f"{runner}-off.json")
    assert off.returncode == 0, off.stdout + off.stderr
    on, on_report = _gdmutant(
        project,
        "split.gd",
        [*args, "--coverage-analysis", "per-file", "--coverage-self-check", "all"],
        tmp_path / f"{runner}-on.json",
    )
    assert on.returncode == 0, on.stdout + on.stderr
    assert off_report is not None and on_report is not None
    assert not _assert_two_sided(off_report, on_report), "every line here is reached"
    killed = {key for key, status in _statuses(on_report).items() if status == "Killed"}
    assert {line for line, _, _, _ in killed} == set(_SPLIT_LINES)
    assert "mutants ran only the test files chosen for them (the suite has 3 test files)" in (
        on.stdout
    )
    assert "mutants that ran only some test files against the whole suite" in on.stdout


def _split_per_file(runner: str, tmp_path: Path) -> tuple[MutationRun, list[str]]:
    """The split fixture under per-file selection with no self-check, and every progress line the
    engine printed. One run a session per runner (`_once`), read by the two tests that need exactly
    this run: `test_each_mutant_runs_one_of_the_three_test_files` and
    `test_a_real_per_file_run_budgets_each_mutant_for_its_own_files`."""

    def make() -> tuple[MutationRun, list[str]]:
        tests = _split_tests(runner)
        test_dir = "res://" + next(iter(tests)).split("/")[0]
        project = _fixtures(tmp_path, f"share-{runner}", runner)
        messages: list[str] = []
        live = _live_runner(runner, test_dir)
        result = engine_run(
            str(project),
            str(project / "split.gd"),
            (project / "split.gd").read_text(encoding="utf-8"),
            live,
            ADAPTER,
            coverage=CoverageAnalysis.PER_FILE,
            marker=GDScriptMarker(godot=_GODOT_EXE),
            self_check=0,
            progress=messages.append,
        )
        assert_no_canary(live)
        return result, messages

    return _once(("split per-file", runner), make)


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_each_mutant_runs_one_of_the_three_test_files(tmp_path: Path, runner: str) -> None:
    """The saving itself, measured: every mutant ran a third of the suite, not all of it."""
    _skip_without(runner)
    result, _ = _split_per_file(runner, tmp_path)
    assert result.test_files == 3
    ran = [o for o in result.outcomes if o.verdict is not Verdict.INVALID]
    assert ran, "no mutant ran"
    assert {o.selected for o in ran} == {1}
    assert result.order_dependent == 0
    assert result.order_coupled == 0


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_line_reached_only_at_load_time_runs_every_test_file(tmp_path: Path, runner: str) -> None:
    """The static-mutant rule one JavaScript tester uses, live: an autoload's ``_init`` runs before
    any test file opens a window, so nothing may be credited with it and every test has to run.

    With GUT it also holds a script that skips itself. GUT makes its instance first, so `_seen` is
    reached in the window of a file that runs no test, and every test has to run for that too."""
    _skip_without(runner)
    tests = _split_tests(runner)
    test_dir = "res://" + next(iter(tests)).split("/")[0]
    boot = _BOOT
    if runner == "gut":
        boot += "\n\nfunc _seen() -> int:\n\treturn 7\n"
        tests["split_gut/test_idle.gd"] = (
            "extends GutTest\n\nvar seen: int = Boot._seen()\n\n\n"
            'func should_skip_script():\n\treturn "not today"\n\n\n'
            "func test_seen() -> void:\n\tassert_eq(seen, 7)\n"
        )
    project = _coverage_project(
        tmp_path,
        f"boot-{runner}",
        {"boot.gd": boot, "split.gd": _SPLIT, **tests},
        autoloads='Boot="*res://boot.gd"',
    )
    result = _per_file_run(project, runner, test_dir, self_check=0, target="boot.gd")
    by_line: dict[int, set[int | None]] = {}
    for outcome in result.outcomes:
        by_line.setdefault(outcome.mutant.span.line, set()).add(outcome.selected)
    # `_compute`, called from `_init`, is reached with no test file running: every test ran for it.
    assert by_line[11] == {None}
    # `_unused` is called by nothing at all, which is a different answer from "runs everything".
    assert {o.verdict for o in result.outcomes if o.mutant.span.line == 15} == {Verdict.NO_COVERAGE}
    if runner == "gut":
        seen = {(o.selected, o.verdict) for o in result.outcomes if o.mutant.span.line == 19}
        assert seen == {(None, Verdict.SURVIVED)}


#: `prime` is called by the project's own GUT pre-run hook alone, and the test sees what it did:
#: `turns = 4` fails it. `unused` is called by nothing. The test also passes with no hook at all, so
#: a marker run that drops the hook looks healthy and reports the line in `prime` as unreached.
_PRIMED = """class_name Primed
extends RefCounted

static var turns: int


static func prime() -> void:
\tturns = 3


static func unused() -> int:
\treturn 1
"""
_PRIMED_TEST = "primed_gut/test_primed.gd"


def _hooked_project(tmp_path: Path, name: str, run: str) -> Path:
    """A GUT project whose `.gutconfig.json` names a pre-run hook with the body `run`, and a
    post-run hook that asks GUT for the pre-run one, as GUT's own docs show. Any other instance has
    no `started`, so the post-run hook would print a `SCRIPT ERROR`, which stops a marker run.
    The config also asks GUT to put a timestamp in its report's name, which must not stop a run."""
    return _coverage_project(
        tmp_path,
        name,
        {
            "primed.gd": _PRIMED,
            _PRIMED_TEST: _suite("gut", "primed", "\tassert_true(Primed.turns < 4)"),
            ".gutconfig.json": '{"pre_run_script": "res://project_hook.gd", '
            '"post_run_script": "res://project_after.gd", "junit_xml_timestamp": true}\n',
            "project_hook.gd": "extends GutHookScript\n\nvar started := true\n\n\n"
            f"func run() -> void:\n{run}",
            "project_after.gd": "extends GutHookScript\n\n\nfunc run() -> void:\n"
            "\tprint(gut.get_pre_run_script_instance().started)\n",
        },
    )


@_ahead
def test_a_gut_projects_own_pre_run_hook_runs_in_a_per_file_run(tmp_path: Path) -> None:
    """GUT takes one pre-run hook, and gdmutant names its own on the command line, which replaces
    the one in `.gutconfig.json`. The hook here waits a frame, as a project's hook may."""
    _skip_without("gut")
    log = tmp_path / "hook-runs.txt"
    body = (
        "\tawait gut.get_tree().process_frame\n"
        "\tPrimed.prime()\n"
        f'\tvar path := "{log.as_posix()}"\n'
        "\tvar again := FileAccess.file_exists(path)\n"
        "\tvar out := FileAccess.open(\n"
        "\t\tpath, FileAccess.READ_WRITE if again else FileAccess.WRITE\n"
        "\t)\n"
        "\tout.seek_end()\n"
        '\tout.store_line(" ".join(OS.get_cmdline_args()))\n'
    )
    project = _hooked_project(tmp_path, "hooked", body)
    args = [*_runner_args("gut", "res://primed_gut"), "--coverage-analysis"]
    reports = {}
    for mode in ("all", "per-file"):
        log.unlink(missing_ok=True)
        done, report = _gdmutant(project, "primed.gd", [*args, mode], tmp_path / f"{mode}.json")
        assert done.returncode == 0, done.stdout + done.stderr
        assert report is not None
        reports[mode] = _statuses(report)
    # What `log` holds now is the per-file run's. Only its two marker passes name gdmutant's hook.
    runs = log.read_text(encoding="utf-8").splitlines()
    assert sum("gut_windows.gd" in line for line in runs) == 2, runs
    assert reports["per-file"] == reports["all"]
    by_line = {line: set[str]() for line in (8, 12)}
    for (line, _, _, _), status in reports["all"].items():
        by_line[line].add(status)
    assert "Killed" in by_line[8]
    assert "NoCoverage" not in by_line[8]
    assert by_line[12] == {"NoCoverage"}


@pytest.mark.parametrize(
    ("name", "body"),
    [
        # The baseline run is the first to load the hook, and this one breaks its own file, so the
        # marked copy, made later, holds a hook that does not load.
        (
            "gone-bad",
            '\tvar own := FileAccess.open("res://project_hook.gd", FileAccess.WRITE)\n'
            '\town.store_string("extends GutHookScript\\nfunc run( -> void:\\n")\n',
        ),
        ("erroring", "\tvar missing: Variant = null\n\tmissing.size()\n"),
    ],
)
@_ahead
def test_a_gut_projects_hook_that_fails_stops_the_marker_run(
    tmp_path: Path, name: str, body: str
) -> None:
    _skip_without("gut")
    project = _hooked_project(tmp_path, name, body)
    args = [*_runner_args("gut", "res://primed_gut"), "--coverage-analysis", "per-file"]
    done, report = _gdmutant(project, "primed.gd", args, tmp_path / f"{name}.json")
    assert done.returncode == 1, done.stdout + done.stderr
    assert report is None
    assert "the coverage marker run" in done.stderr
    assert "res://project_hook.gd" in done.stderr
    assert "--coverage-analysis off" in done.stderr


#: A timer one test file starts and never waits for, whose callback therefore fires while some
#: *other* file is running. Nothing asserts `ticks`, on purpose: this fixture is about which file
#: the hit is credited to, and a test that also checked the value would make the suite depend on
#: the order its files run in, which is a different rule with a different answer.
_CROSSING = """class_name Crossing
extends RefCounted

static var ticks: int


static func start_timer() -> void:
\tvar tree := Engine.get_main_loop() as SceneTree
\ttree.create_timer(0.6).timeout.connect(_tick)


static func started() -> bool:
\treturn ticks >= 0


static func _tick() -> void:
\tticks = 3
"""
#: The two lines of `_CROSSING` the test below is about, found in the fixture rather than counted
#: by hand, so editing the fixture cannot leave the test asserting about a blank line.
_TICK_LINE = _CROSSING.split("\n").index("\tticks = 3") + 1
_TIMER_LINE = next(
    number for number, line in enumerate(_CROSSING.split("\n"), 1) if "create_timer" in line
)


def _crossing_tests(framework: str) -> dict[str, str]:
    """Two files that each start a timer and then wait for less time than it needs, and one that
    touches nothing.

    Each timer therefore fires after its own file's window has closed, whichever order the
    framework runs them in, and lands either inside the other file's window or after every window.
    Both of those make the line it sets one no single file can be credited with, so this does not
    depend on which file the framework decides to run first. It does not on every platform:
    GdUnit4's discovery order is not alphabetical on Linux.

    The third file exists so that selection has something to leave out, which is what makes the
    assertion about the timer's own line worth making.
    """
    if framework == "gdunit4":
        folder = "cross_test"
        starts = "\tCrossing.start_timer()\n\tawait get_tree().create_timer(0.4).timeout"
        starts += "\n\tassert_bool(Crossing.started()).is_true()"
        idle = "\tassert_bool(true).is_true()"
    else:
        folder = "cross_gut"
        starts = "\tCrossing.start_timer()\n\tawait wait_seconds(0.4)"
        starts += "\n\tassert_true(Crossing.started())"
        idle = "\tassert_true(true)"
    return {
        f"{folder}/test_a_starts.gd": _suite(framework, "starts_a_timer", starts),
        f"{folder}/test_b_starts.gd": _suite(framework, "starts_another_timer", starts),
        f"{folder}/test_c_idle.gd": _suite(framework, "touches_nothing", idle),
    }


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_deferred_code_that_crosses_test_files_runs_every_test_file(
    tmp_path: Path, runner: str
) -> None:
    """A timer's callback belongs to no single test file, and gdmutant must not pretend it does.

    Each of two files starts a timer and then waits for less time than the timer needs, so every
    callback fires after its own file's window has closed: either inside another file's window,
    where the forward and reverse passes cannot agree about which, or after every window, which is
    load-time code. Either way the line it sets runs every test rather than the one file that
    happened to be on screen when it went off.
    """
    _skip_without(runner)
    tests = _crossing_tests(runner)
    test_dir = "res://" + next(iter(tests)).split("/")[0]
    project = _fixtures(tmp_path, f"cross-{runner}", runner)
    result = _per_file_run(project, runner, test_dir, self_check=0, target="crossing.gd")
    by_line: dict[int, set[int | None]] = {}
    verdicts: dict[int, set[Verdict]] = {}
    for outcome in result.outcomes:
        by_line.setdefault(outcome.mutant.span.line, set()).add(outcome.selected)
        verdicts.setdefault(outcome.mutant.span.line, set()).add(outcome.verdict)
    # `ticks = 3`, set from the timer's callback, is the line no single file can be credited with.
    assert by_line[_TICK_LINE] == {None}
    assert Verdict.NO_COVERAGE not in verdicts[_TICK_LINE], (
        "a line a timer reaches is not unreached"
    )
    # Not vacuous: the timer's own line is reached inside the two starters' own windows and is
    # selected to just those two of the three files, so this project does select, and the line the
    # callback sets is specifically the one it will not.
    assert result.test_files == 3
    assert by_line[_TIMER_LINE] == {2}


#: Shared state one suite can seed and another can depend on. `seed` returns its value so a suite
#: can call it from a class-level `static var`, which Godot runs when it *loads* the script rather
#: than when it runs a test.
_SHARED = """class_name Shared
extends RefCounted

static var seeded: int


static func seed() -> int:
\tseeded = 4
\treturn seeded


static func doubled(value: int) -> int:
\treturn value * 2
"""
#: The line of `_SHARED` only the dependent suite below reaches, found in the fixture rather than
#: counted by hand.
_DOUBLED_LINE = _SHARED.split("\n").index("\treturn value * 2") + 1


def _shared_bodies(framework: str) -> tuple[str, str]:
    """The seeding suite's test body and the dependent suite's, for `framework`."""
    if framework == "gdunit4":
        return (
            "\tassert_int(Shared.seeded).is_equal(4)",
            "\tassert_int(Shared.seeded).is_equal(4)\n\tassert_int(Shared.doubled(3)).is_equal(6)",
        )
    return (
        "\tassert_eq(Shared.seeded, 4)",
        "\tassert_eq(Shared.seeded, 4)\n\tassert_eq(Shared.doubled(3), 6)",
    )


def _coupled_tests(framework: str, folder: str) -> dict[str, str]:
    """A suite that seeds shared state **when its script loads**, and one that needs it.

    Loading is what makes this independent of run order: both frameworks load every suite they were
    given before they run any of them, so the dependent suite passes wherever it lands. Run it on
    its own, though, and the seeding suite is never loaded, so it fails for a reason that has
    nothing to do with any mutant. That is order coupling neither marker pass can see, which is
    what the confirmation of a kill is for.
    """
    seed_body, user_body = _shared_bodies(framework)
    head = "extends GdUnitTestSuite" if framework == "gdunit4" else "extends GutTest"
    seeder = (
        f"{head}\n\nstatic var _seeded := Shared.seed()\n\n\n"
        f"func test_seeded() -> void:\n{seed_body}\n"
    )
    return {
        f"{folder}/test_a_seed.gd": seeder,
        f"{folder}/test_b_user.gd": _suite(framework, "uses", user_body),
    }


def _run_order(project: Path, runner: str, test_dir: str) -> list[str]:
    """The test files of `test_dir`, by file stem, in the order this framework runs them here.

    Asked rather than assumed. GdUnit4's discovery order is alphabetical on Windows and is not on
    Linux, and a fixture that needs one file to run before another has to know which way round it
    will be on the machine it is running on.
    """
    live = _live_runner(runner, test_dir)
    result = live.run(str(project))
    assert_no_canary(live)
    return [Path(suite.name.split(".")[0]).stem for suite in result.suites]


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_kill_is_not_believed_when_its_test_files_fail_unmutated(
    tmp_path: Path, runner: str
) -> None:
    """One file reaches `doubled` and nothing else does, so a mutant there runs against that file
    alone, where it fails because the file that seeds its shared state was never loaded. The kill is
    confirmed against the unmutated source, found not to be the mutant's, and the whole suite
    decides instead."""
    _skip_without(runner)
    folder = "coupled_test" if runner == "gdunit4" else "coupled_gut"
    project = _fixtures(tmp_path, f"coupled-{runner}", runner)
    result = _per_file_run(project, runner, f"res://{folder}", self_check=0, target="shared.gd")
    doubled = [o for o in result.outcomes if o.mutant.span.line == _DOUBLED_LINE]
    assert doubled, "the fixture no longer has a line only the dependent file reaches"
    assert result.order_coupled >= 1
    coupled = [o for o in doubled if o.order_coupled]
    assert coupled
    assert {o.selected for o in coupled} == {None}  # the whole suite had the last word


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_suite_that_depends_on_file_order_refuses_selection_and_keeps_no_coverage(
    tmp_path: Path, runner: str
) -> None:
    """Selection is unsound for such a suite, so gdmutant says so and stops selecting for that run.

    The fixture is built in two steps, because a suite that only passes one way round has to know
    which way round this framework runs it: two seeding suites go in, the framework is asked which
    one it runs last, and that one is rewritten to depend on the other having gone first.

    It is not an error: the run still reports `no coverage` for a mutant neither pass reached."""
    _skip_without(runner)
    folder = "ordered_test" if runner == "gdunit4" else "ordered_gut"
    _, user_body = _shared_bodies(runner)
    # Two seeding suites, `test_a_one` and `test_b_two`, are in the fixture project already.
    project = _fixtures(tmp_path, f"ordered-{runner}", runner)
    last = _run_order(project, runner, f"res://{folder}")[-1]
    (project / folder / f"{last}.gd").write_text(
        _suite(runner, "uses", user_body), encoding="utf-8", newline="\n"
    )
    args = [*_runner_args(runner, f"res://{folder}"), "--coverage-analysis", "per-file"]
    done, report = _gdmutant(project, "shared.gd", args, tmp_path / f"ordered-{runner}.json")
    assert done.returncode == 0, done.stdout + done.stderr
    assert report is not None
    assert "depends on the order its files run in" in done.stderr
    assert "will not select tests for this run" in done.stderr
    assert "selected:" not in done.stdout
    assert "Mutation score:" in done.stdout


class _Blindfolded:
    """Wraps the real marker, then makes the recorder credit one test file's hits to another.

    That is the ADR's "a dropped credit", in the one direction that matters. The file still runs,
    still passes and still opens its window, so nothing about the marker run looks wrong: the suite
    is green, the windows are all there, the hits file is written. The only consequence is that the
    mutants that file alone could kill are run against a file that cannot kill them.

    Mis-crediting rather than simply dropping is the point. A dropped hit makes the line look
    unreached, which the "no coverage" half of the self-check already catches. This is the half
    that only step 3 needs: a line that really is reached, run against the wrong tests."""

    def __init__(self, blind_to: str, credit_to: str) -> None:
        self.inner = GDScriptMarker(godot=_GODOT_EXE)
        self.blind_to = blind_to
        self.credit_to = credit_to

    def mark(self, copy_dir: str, files: Any) -> MarkedCopy:
        marks = Path(copy_dir) / RECORDER_DIR / "marks.gd"
        marked = self.inner.mark(copy_dir, files)
        text = marks.read_text(encoding="utf-8")
        broken = text.replace(
            "static func _record(spot: int) -> void:\n\tlast[spot] = window",
            "static func _record(spot: int) -> void:\n"
            "\tvar credited := window\n"
            f'\tif credited.ends_with("{self.blind_to}"):\n'
            f'\t\tcredited = "{self.credit_to}"\n'
            "\tlast[spot] = credited",
        ).replace(
            "\tif not windows.has(window):\n"
            "\t\twindows[window] = {}\n"
            "\twindows[window][spot] = true",
            "\tif not windows.has(credited):\n"
            "\t\twindows[credited] = {}\n"
            "\twindows[credited][spot] = true",
        )
        assert "credited" in broken, "the recorder no longer has the shape this sabotage edits"
        assert "windows[window][spot]" not in broken
        marks.write_text(broken, encoding="utf-8", newline="\n")
        return marked


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_map_that_drops_the_file_that_kills_a_mutant_is_caught_loudly(
    tmp_path: Path, runner: str
) -> None:
    """The failure this whole step has to survive, built on purpose.

    Nothing else in the run notices: the suite is green, every file opens its window, the hits file
    is there, and the mutant simply reads as survived. Only the self-check, which runs it against
    the whole suite as well, can tell."""
    _skip_without(runner)
    tests = _split_tests(runner)
    test_dir = "res://" + next(iter(tests)).split("/")[0]
    project = _fixtures(tmp_path, f"blind-{runner}", runner)
    live = _live_runner(runner, test_dir)
    with pytest.raises(CoverageSelfCheckFailed) as caught:
        engine_run(
            str(project),
            str(project / "split.gd"),
            _SPLIT,
            live,
            ADAPTER,
            coverage=CoverageAnalysis.PER_FILE,
            marker=_Blindfolded("test_earlier.gd", f"{test_dir}/test_under.gd"),
            self_check=None,
        )
    assert "gave 'survived'" in str(caught.value)
    assert "running it against the whole suite gave 'killed'" in str(caught.value)
    # And the project was left exactly as it was.
    assert (project / "split.gd").read_text(encoding="utf-8") == _SPLIT
    assert_no_canary(live)


# --- the per-mutant time budget, against a real framework --------------------------------------
# Everything below this point exists because the budget's two inputs come from a real framework
# and nothing in a unit test can prove a real framework supplies them. A report that carried no
# durations, or filed them under names no selection asks for, would leave the whole decomposition
# switched off while every test in tests/test_loop.py still passed. See docs/decisions/0020.


def _split_baseline(runner: str, tmp_path: Path) -> tuple[SuiteResult, dict[str, str]]:
    """One real, prepared run of the split fixture's whole suite, and the test files it ran. Made
    once a session per runner (`_once`) for the tests that read it: the two right below, which
    read different parts of the same report, and, for GdUnit4, the excluded-suite test's run with
    nothing excluded."""

    def make() -> tuple[SuiteResult, dict[str, str]]:
        tests = _split_tests(runner)
        test_dir = "res://" + next(iter(tests)).split("/")[0]
        project = _fixtures(tmp_path, f"budget-{runner}", runner)
        live = _live_runner(runner, test_dir, imported=False)
        live.prepare(str(project))
        result = live.run(str(project))
        assert_no_canary(live)
        return result, tests

    return _once(("split baseline", runner), make)


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_real_baseline_report_says_how_long_its_tests_took(tmp_path: Path, runner: str) -> None:
    """The measurement the per-mutant budget rests on, taken from a real run.

    Without it `TimeBudget.measured` is False and gdmutant falls back to multiplying the whole
    wall-clock, exactly as it did before the decomposition existed. That fallback is sound, which
    is precisely why nothing else would notice it had taken over.
    """
    _skip_without(runner)
    result, _ = _split_baseline(runner, tmp_path)

    assert result.tests > 0
    assert result.reported_time > 0.0, "the report carried no durations at all"
    # And the tests are a *part* of the run, not the whole of it: what is left over is the
    # framework startup and the engine boot, which is the number the budget adds back
    # unmultiplied. If this ever came out as zero, multiplying the test time alone would be
    # multiplying the whole run again.
    assert result.reported_time < 100.0


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_real_report_names_its_files_the_way_a_selection_does(
    tmp_path: Path, runner: str
) -> None:
    """The gate against a feature that is alive in tests and dead in the product.

    A framework's reporter and its "a test file started" event are different halves of the same
    tool and need not spell a file the same way. Selection uses the event's spelling; the per-file
    durations are filed under the reporter's. When they disagree, every selected mutant silently
    falls back to the whole suite's time and the run looks identical. So the two are pinned to the
    real files on disk here, live, rather than to a fixture that would agree with itself.
    """
    _skip_without(runner)
    result, tests = _split_baseline(runner, tmp_path)

    assert set(result.file_times) == {f"res://{name}" for name in tests}
    assert all(seconds >= 0.0 for seconds in result.file_times.values())


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
@_ahead
def test_a_real_per_file_run_budgets_each_mutant_for_its_own_files(
    tmp_path: Path, runner: str
) -> None:
    """End to end: selection is on, and gdmutant does not report that budgeting fell back.

    `_budget_note` is the engine saying out loud that per-file budgets could not be used. Its
    absence here is what says they were, which is the only way a passing test can tell a live
    feature from a dead one.
    """
    _skip_without(runner)
    result, messages = _split_per_file(runner, tmp_path)

    assert result.selected > 0, "no mutant ran a chosen set of test files, so nothing was budgeted"
    assert not [line for line in messages if line.startswith("budget:")], messages


@pytest.mark.parametrize("entry", ["test_tripled", "res://split_test/test_tripled.gd"])
@_ahead
def test_an_excluded_suite_never_runs_in_the_whole_suite(tmp_path: Path, entry: str) -> None:
    """GdUnit4's ``-i`` takes a bare suite name or a ``res://`` path, and both leave it out."""
    _skip_without("gdunit4")
    project = _fixtures(tmp_path, "exclude", "gdunit4")
    # The same suite with nothing left out is the split fixture's shared whole-suite run.
    whole, _ = _split_baseline("gdunit4", tmp_path)
    assert whole.tests == 3
    excluded = _pre_imported(
        GdUnit4Runner(test_path="res://split_test", godot=_GODOT_EXE, exclude_tests=(entry,))
    )
    result = excluded.run(str(project))
    assert result.tests == 2
    assert "test_tripled" not in {suite.name for suite in result.suites}


@_ahead
def test_a_mutant_only_an_excluded_suite_reaches_has_no_coverage(tmp_path: Path) -> None:
    """Per-file coverage never runs an excluded suite, so a line only it reaches is no coverage,
    and every other mutant still runs only the one file that reaches it."""
    _skip_without("gdunit4")
    project = _fixtures(tmp_path, "excl-cov", "gdunit4")
    source = (project / "split.gd").read_text(encoding="utf-8")
    result = engine_run(
        str(project),
        str(project / "split.gd"),
        source,
        _pre_imported(
            GdUnit4Runner(
                test_path="res://split_test", godot=_GODOT_EXE, exclude_tests=("test_tripled",)
            )
        ),
        ADAPTER,
        coverage=CoverageAnalysis.PER_FILE,
        marker=GDScriptMarker(godot=_GODOT_EXE),
        self_check=0,
    )
    assert result.test_files == 2
    by_line: dict[int, set[Verdict]] = {}
    for outcome in result.outcomes:
        by_line.setdefault(outcome.mutant.span.line, set()).add(outcome.verdict)
    assert by_line[14] == {Verdict.NO_COVERAGE}
    assert by_line[6] | by_line[10] <= {Verdict.KILLED, Verdict.INVALID}
    assert {o.selected for o in result.ran} == {1}


@_ahead
def test_an_excluded_single_test_never_runs_in_a_per_file_run(tmp_path: Path) -> None:
    """A ``suite:test`` entry leaves its suite in the report, so the reverse pass and every
    selected run must carry the exclusion too. The excluded test fails, so running it anywhere
    shows up as a refused marker run or a killed mutant that should have survived."""
    _skip_without("gdunit4")
    slow = "\n\nfunc test_slow() -> void:\n\tassert_bool(false).is_true()\n"
    project = _fixtures(tmp_path, "excl-one", "gdunit4")
    tripled = project / "split_test" / "test_tripled.gd"
    tripled.write_text(tripled.read_text(encoding="utf-8") + slow, encoding="utf-8", newline="\n")
    source = (project / "split.gd").read_text(encoding="utf-8")
    result = engine_run(
        str(project),
        str(project / "split.gd"),
        source,
        _pre_imported(
            GdUnit4Runner(
                test_path="res://split_test",
                godot=_GODOT_EXE,
                exclude_tests=("test_tripled:test_slow",),
            )
        ),
        ADAPTER,
        coverage=CoverageAnalysis.PER_FILE,
        marker=GDScriptMarker(godot=_GODOT_EXE),
        self_check=0,
    )
    assert result.test_files == 3
    assert {o.selected for o in result.ran} == {1}
    assert {o.verdict for o in result.ran} == {Verdict.KILLED}
