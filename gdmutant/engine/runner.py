"""The test-runner interface + JUnit-XML result parsing (language-neutral).

The engine drives a `Runner` (Slice 5): apply a mutant, run the target's suite, read a
`SuiteResult`. A mutant is **killed** when the suite fails and **survives** when it passes. JUnit
XML is a cross-language standard, so its parser lives here; the concrete Godot/GdUnit4 runner is a
GDScript-adapter concern that lands with the end-to-end slice (it needs real Godot to validate).
"""

from __future__ import annotations

import codecs
import contextlib
import io
import math
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import IO, Final, Protocol, runtime_checkable
from xml.etree import ElementTree

from gdmutant.engine import process_tree

#: What a GDScript runtime error prints to stdout/stderr (verified live, Godot 4.7). GDScript has no
#: exceptions: a runtime error (a null access, an out-of-range index, …) aborts only the *current
#: function call* at that exact statement, and execution otherwise continues — the process does not
#: crash. A hand-rolled test harness that decides pass/fail purely from its own recorded assertion
#: failures (never "did every test method actually run to its end") cannot see this: a test that
#: errors out halfway through, before reaching its own assertions, looks identical to one that ran
#: clean and exits 0. `CommandRunner` checks for this literal string as a narrow, deliberate
#: exception to staying language-neutral — see docs/decisions/0015 for why it lives here rather than
#: behind a new adapter-level runner (the alternative considered and rejected).
_SCRIPT_ERROR_MARKER = "SCRIPT ERROR"

#: How every captured child-process stream in gdmutant is decoded, and what a byte that does not
#: decode becomes. Both halves are passed explicitly at every `subprocess.run` that captures output,
#: here and in the adapters, the CLI and `scripts/`.
#:
#: ``text=True`` on its own decodes with the machine's *system* code page and ``errors="strict"``.
#: Godot emits UTF-8, and on Windows the code page is usually cp1252, where five byte values —
#: 0x81, 0x8D, 0x8F, 0x90, 0x9D — have no character at all. One of them is enough to raise
#: ``UnicodeDecodeError`` inside subprocess's own reader thread, and that exception does not
#: propagate: ``subprocess.run`` returns normally with ``stdout`` set to **None**. The whole stream
#: is gone, in silence, with a zero exit code.
#:
#: That silence reaches the verdict, which is why this is not cosmetic. A lost stream takes
#: `_SCRIPT_ERROR_MARKER` with it, so a mutant whose GDScript runtime error only shows up in the
#: output is scored off its exit code alone — the one failure this tool exists to catch. Reproduced
#: on Python 3.12 and 3.13 on Windows; the same thing happens on a UTF-8 Linux locale, which also
#: decodes strictly, for any byte that is not valid UTF-8.
#:
#: ``replace`` rather than ``strict``, because a mangled byte must never be able to end a run or
#: cost the valid text around it: the marker check is a substring search, and it still finds
#: ``SCRIPT ERROR`` with a U+FFFD further along the line. ``replace`` rather than ``ignore`` so the
#: loss stays visible to whoever reads the captured output.
CAPTURE_ENCODING: Final = "utf-8"
CAPTURE_ERRORS: Final = "replace"


def with_filename(error: FileNotFoundError, attempted: str) -> FileNotFoundError:
    """`error`, guaranteed to carry a `.filename` the CLI's missing-executable hint can show the
    user.

    On POSIX, ``subprocess.run`` failing to exec a missing binary sets `.filename` to the attempted
    path. On Windows, the underlying ``CreateProcess`` failure does not — `.filename` comes back
    `None` — so the CLI's hint silently falls back to a generic "the test runner" placeholder and
    never names the actual (wrong) executable path, on the one platform this project treats as a
    deployment target (see AGENTS.md). Reusing `error`'s own errno/strerror when present keeps the
    real OS message; only the filename is patched in when it's missing.

    Lives here (language-neutral, `engine.runner`) rather than in the GDScript adapter because
    every `Runner` that shells out via `subprocess.run` hits the same Windows quirk — the adapter's
    two Godot call sites and the framework-neutral `CommandRunner` below all use it."""
    if error.filename is not None:
        return error
    return FileNotFoundError(error.errno, error.strerror, attempted)


#: A test across runs: (file, suite, test). The engine compares whole triples, never their parts.
TestId = tuple[str, str, str]

PASSING = "passed"
FAILING = "failed"
SKIPPED = "skipped"


@dataclass(frozen=True)
class KnownTests:
    """What a red baseline said about each test (docs/decisions/0032): the tests that failed, and
    the ones that passed. Skipped tests are in neither. `unnamed` is the most failures either run
    reported for each (file, suite) without naming a test."""

    failing: frozenset[TestId]
    passing: frozenset[TestId]
    unnamed: Mapping[tuple[str, str], int]


def mostly_left_out(failing: int, passing: int) -> str | None:
    """A warning when more than half the tests with a known result are left out, else ``None``."""
    if failing <= passing:
        return None
    return (
        "warning: more than half of the tests are left out because they failed: using "
        f"{passing} of {failing + passing} tests."
    )


@dataclass(frozen=True)
class ReportedSuite:
    """One test file as a run's own report describes it.

    `name` is whatever the report calls it, so only the runner that produced it may turn that back
    into something to pass on a command line. The engine reads `failed` and counts these, never
    interprets a name.
    """

    name: str
    tests: int
    failures: int = 0
    errors: int = 0
    #: How long the report says this suite's tests took, in seconds, or ``0.0`` when the report
    #: does not say. This is the part of a run a mutant can make slower: it excludes the framework
    #: startup and the engine boot that surround it, which no mutation can touch. The engine
    #: multiplies this, and only this, to set a per-mutant time budget (`engine.loop.TimeBudget`).
    time: float = 0.0
    #: The test **file** this suite belongs to, spelled the way a selection names it, or ``""``
    #: when the runner that produced the report has no such spelling. A framework may report one
    #: file as several suites (an inner class is one), so several `ReportedSuite`s may share a
    #: `file` and their times add up. Filled by the runner, because only the runner knows how its
    #: framework's reporter and its command line spell the same file — the engine hands these
    #: strings straight back and never parses one (NF-3).
    file: str = ""
    #: How many failures and errors the suite counts beyond those its test cases show. A failed
    #: suite hook is one, and so is a test's second failed assertion where a report shows only the
    #: first. Read only under ``--allow-failing-tests`` (docs/decisions/0032).
    unnamed: int = field(default=0, compare=False)

    @property
    def failed(self) -> bool:
        """True if any test in this file failed or errored."""
        return self.failures > 0 or self.errors > 0


class SuiteTimeout(Exception):
    """The test suite exceeded its time budget.

    Distinct from a generic runner error: a mutation that makes the suite *hang* (an infinite loop)
    is a **detection** — the change altered behavior observably — so the loop counts a timeout as
    killed (the schema's ``Timeout`` status), not as an ``error``. Runners raise this instead of
    letting ``subprocess.TimeoutExpired`` leak, so the engine stays subprocess-agnostic.

    `seconds` is the limit that was hit, so a message that stops a run can name it.
    """

    def __init__(self, message: str, seconds: float) -> None:
        super().__init__(message)
        self.seconds = seconds


class SuiteOverMemory(SuiteTimeout):
    """The run was stopped for using more memory than its limit (docs/decisions/0033). A loop that
    never ends and keeps allocating is a hang that can take the machine down before its time limit,
    so it is counted as one, and `reason` says it was stopped for its memory."""

    def __init__(self, used: int, limit: int, seconds: float) -> None:
        self.reason = (
            f"Stopped at {used / _GIB:.1f} GiB of memory. The limit for this run was "
            f"{limit / _GIB:.1f} GiB, worked out from the unmutated suite."
        )
        super().__init__(self.reason, seconds)


class CompileFailed(RuntimeError):
    """A run that failed after its output said `files` (absolute paths) did not compile. A mutant
    whose own file is among them never ran, so the engine scores it invalid, not an error."""

    def __init__(
        self, message: str, files: tuple[str, ...], reasons: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.files = files
        #: What the output said for each of `files`, where it said anything.
        self.reasons: Mapping[str, str] = reasons or {}


@dataclass(frozen=True)
class SuiteResult:
    """The aggregate outcome of running a test suite once."""

    tests: int
    failures: int
    errors: int
    skipped: int = 0
    #: Optional runner-supplied diagnostic (e.g. a failing command's captured output). Surfaced in
    #: the *baseline*-failure message so a first run that can't even go green is debuggable; ignored
    #: for per-mutant results, so it adds no noise during the run.
    detail: str = ""
    #: Non-empty when the runner saw, in the run's own output, that some code aborted part way
    #: while the run went on (for Godot, a ``SCRIPT ERROR``). It says what was seen. Read only by
    #: the coverage marker run (docs/decisions/0017), where a function cut short can make code it
    #: would have reached look unreached. A per-mutant run ignores it, exactly as before.
    runtime_error: str = ""
    #: One `ReportedSuite` per test file the run's report describes, in report order. Empty for a
    #: runner with no report to read (the exit-code `CommandRunner`). The engine counts these, to
    #: check that every test file the report names also opened a coverage window, and reads which
    #: of them failed, to name the files when the baseline or the marker run fails
    #: (docs/decisions/0017). A report that names no files and a runner that has none to name are
    #: deliberately the same empty tuple. The window check runs only for a runner that selects test
    #: files, and such a runner always has a report. A failed baseline or marker run of any runner
    #: reads this too, and there an empty tuple means the message names no files.
    suites: tuple[ReportedSuite, ...] = ()
    #: Source files the run's output said did not compile, as absolute paths. A mutant whose own
    #: file is among them never ran, so the engine scores it invalid whatever the tests reported.
    uncompiled: tuple[str, ...] = ()
    #: The first error the output gave for each file in `uncompiled`, where it gave one. Read only
    #: to say why a mutant is invalid, so it is not part of what makes two results equal.
    uncompiled_reasons: Mapping[str, str] = field(default_factory=dict, compare=False)
    #: The most memory the run was seen using, in bytes, or 0 where nothing could measure it.
    peak_memory: int = field(default=0, compare=False)
    #: Every test case the report names, as ((file, suite, test), outcome), in report order.
    #: Empty for a runner with no per-test report (the exit-code `CommandRunner`). Read only under
    #: ``--allow-failing-tests`` (docs/decisions/0032), and by `checked_nothing`.
    cases: tuple[tuple[TestId, str], ...] = field(default=(), compare=False)
    #: True when the report shows a skipped test that made assertions before it skipped itself.
    skipped_after_asserting: bool = False

    @property
    def checked_nothing(self) -> bool:
        """True when every test was skipped, and none made an assertion first.

        Read from the cases where the report has them: `skipped` can count calls that skip, not
        tests, so one parameterized test can add several."""
        if self.cases:
            all_skipped = all(outcome == SKIPPED for _, outcome in self.cases)
        else:
            all_skipped = self.skipped >= self.tests
        return all_skipped and not self.skipped_after_asserting

    @property
    def cases_unreadable(self) -> bool:
        """True when a triple has an empty part, or two cases share one (docs/decisions/0032)."""
        triples = [triple for triple, _ in self.cases]
        return any(not all(triple) for triple in triples) or len(set(triples)) != len(triples)

    @property
    def unnamed(self) -> dict[tuple[str, str], int]:
        """Each (file, suite) that counts failures no test case shows, and how many."""
        found: dict[tuple[str, str], int] = {}
        for suite in self.suites:
            if suite.unnamed:
                key = (suite.file, suite.name)
                found[key] = found.get(key, 0) + suite.unnamed
        return found

    @property
    def failed(self) -> bool:
        """True if any test failed or errored — the signal that a mutant was killed."""
        return self.failures > 0 or self.errors > 0

    @property
    def passed(self) -> bool:
        """True if no test failed or errored — the signal that a mutant survived."""
        return not self.failed

    @property
    def reported_time(self) -> float:
        """The run's own test time: every `ReportedSuite`'s `time`, added up.

        ``0.0`` both for a runner with no report to read and for a report that carries no
        durations. The engine treats that one answer as "this run did not say", and falls back to
        multiplying the whole wall-clock rather than pretending the tests took no time
        (`engine.loop.TimeBudget`). Reading zero as a measurement would set every budget to the
        constant alone and turn slow suites into false hangs, which is the one direction this tool
        must never fail in.
        """
        return sum(suite.time for suite in self.suites)

    @property
    def file_times(self) -> dict[str, float]:
        """How long each test **file** took, keyed the way a selection names it.

        A framework may report one file as several suites, so their times are added rather than
        overwritten — the same rule the GUT adapter's per-file test counts already use, for the
        same reason. A suite whose runner gave it no `ReportedSuite.file` is left out entirely,
        which is what makes an unknown file fall back to the whole suite's time downstream instead
        of silently counting as zero seconds.
        """
        per_file: dict[str, float] = {}
        for suite in self.suites:
            if suite.file:
                per_file[suite.file] = per_file.get(suite.file, 0.0) + suite.time
        return per_file


@runtime_checkable
class Runner(Protocol):
    """Runs a target project's test suite once and reports the aggregate result.

    `timeout` overrides the runner's own budget for this call (seconds); ``None`` uses the runner's
    configured default. The engine derives a per-mutant budget from the baseline run and passes it
    here, so a hanging mutant is cut off in seconds rather than blocking for the full default.

    **Crash-safety contract (the property every runner must uphold).** A mutation that makes a test
    file fail to *load or compile* must surface as a **kill or an error** — **never** a silent
    zero-test *pass*. A runner that returned "0 tests, 0 failures" for such a crash would mark the
    responsible mutant SURVIVED, gdmutant's single worst failure mode (a wrong survivor report).
    Each concrete adapter upholds this in the way its framework fails:
      * ``CommandRunner`` — a non-zero exit is a failure (killed); a command that can't be executed
        at all raises (the engine tallies ``error``); a `_SCRIPT_ERROR_MARKER` in the captured
        output is an ``error`` regardless of exit code — the clearest instance of this contract for
        this runner, since a run that hit it did not actually finish (docs/decisions/0015).
      * ``GdUnit4Runner`` — GdUnit4 loads every suite during discovery, so one that fails to parse
        aborts the whole run and writes *no* report, caught by the "the report must reappear"
        freshness guard (it raises → ``error``). Measured at n>1 against a two-suite corpus, not
        assumed. It also raises on a zero-test report, so the contract does not depend on that
        measurement holding for every future GdUnit4.
      * ``GutRunner`` — GUT *skips* a suite that fails to load and runs the rest green (exit 0), so
        it raises on both ``tests == 0`` *and* a drop below the healthy baseline's test count (a
        skipped suite) → ``error``, never a false survivor.

    **The engine backstops all of them, and covers the one hole an adapter cannot.** A run reporting
    zero tests is refused by the engine itself — as a `loop.BaselineFailed` for the baseline, and
    as ``error`` (never SURVIVED) for a mutant — because "nothing ran" is a property of a result,
    not of a framework, and a per-adapter check would leave every runner that lacks one unguarded.

    That backstop is **counts-based, so the exit-code path is outside it**: `CommandRunner` reports
    ``tests=1`` for any exit-0 run, because an exit code cannot say how many tests ran. A harness
    that discovers no tests and exits 0 is therefore indistinguishable from one that passed, and
    nothing gdmutant can read tells them apart. This is an irreducible limit of the exit-code
    contract rather than a gap to be closed: a harness used with ``--runner command`` must exit
    non-zero when it finds no tests. The JUnit adapters have real counts and are fully covered.
    """

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        """Run `project_dir`'s test suite once and return the aggregate result, upholding the
        crash-safety contract documented on this class."""
        ...


@runtime_checkable
class Preparable(Protocol):
    """A runner that needs a one-time, potentially slow setup step before the baseline run.

    The engine calls `prepare` once, *before* it starts timing the baseline — so the setup cost
    never leaks into the baseline wall-clock that derives per-mutant timeouts and the progress ETA.
    Optional: a runner that needs no setup simply doesn't implement it (the engine skips it via an
    ``isinstance`` check), so this stays language-neutral (NF-3) — the engine never names what the
    setup *is*. `prepare` must be idempotent: it may also be called defensively from ``run``.
    """

    def prepare(self, project_dir: str) -> None:
        """Run this runner's one-time, potentially slow setup for `project_dir`, before the engine
        starts timing the baseline. Must be idempotent."""
        ...


@runtime_checkable
class MemoryLimited(Protocol):
    """A runner that can stop a run for using too much memory (docs/decisions/0033).

    Optional, like `Preparable`. The engine clears `memory_limit` for the unmutated suite, reads
    that run's `SuiteResult.peak_memory`, and sets the limit in bytes before the first mutant. A
    run that passes it raises `SuiteOverMemory`.
    """

    memory_limit: int | None


@runtime_checkable
class MarkerRunnable(Protocol):
    """A runner that can do the coverage marker run (docs/decisions/0017, step 2).

    Optional (checked via ``isinstance``, like `Preparable`). A runner without it cannot be used
    with coverage analysis, and the engine refuses the run up front rather than guessing.
    `run_markers` runs the whole suite once in `project_dir` (the marked copy) and returns its
    result, with two differences from `Runner.run`. It asks the framework to keep going after a
    failing test, so the result shows how much of the suite really ran. And it fills
    `SuiteResult.runtime_error` when the output shows code aborting part way, anywhere in the run,
    including outside every test.
    """

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        """Run the whole suite once in the marked copy `project_dir`, for the marker run."""
        ...


@runtime_checkable
class FileSelecting(Protocol):
    """A runner that can run a named list of test files (docs/decisions/0017, step 3).

    Optional, like `Preparable` and `MarkerRunnable`, and checked the same way. It is what
    ``--coverage-analysis per-file`` needs on top of `MarkerRunnable`: a runner without it is
    refused up front rather than quietly downgraded, because a run that silently stopped selecting
    would look identical to one that did.

    A **test file** here is an opaque string. The engine never builds one, parses one or compares
    one to a path on disk: it gets them from `install_windows`' own recorder and hands the same
    strings straight back. So a framework may name its files however it likes, and the engine stays
    language-neutral (NF-3).

    Both run methods must keep every check the whole-suite path keeps. A selected run is a second
    road to a verdict, so a guard it skips is a guard the run does not have (`engine.runner.Runner`
    spells out what those guards are). Where a guard compares against the whole suite's numbers,
    the runner rescales it to the files it was given: GUT's drop-below-baseline guard is the one
    that needs it, since every selected run has fewer tests than the whole suite.
    """

    def install_windows(self, project_dir: str, recorder_dir: str) -> None:
        """Install this framework's "a test file started / ended" hook into the marked copy.

        `project_dir` is the marked copy and `recorder_dir` is the copy-relative directory the
        language adapter put its recorder in. Called once, after the copy is marked and before any
        pass runs. A framework whose hook needs nothing installed may do nothing here.
        """
        ...

    def run_markers_files(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        """`MarkerRunnable.run_markers`, restricted to `files` and running them **in that order**.

        The reverse marker pass is what needs the order: running the same files backwards is how a
        hit that leaked out of its own test file into a later one is caught (docs/decisions/0017).
        """
        ...

    def run_selected(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        """`Runner.run`, restricted to `files`: one mutant against only the tests that reach it."""
        ...


@runtime_checkable
class RunWarning(Protocol):
    """A runner that may surface a single **run-level warning** once the whole mutation run ends.

    Optional (checked via ``isinstance``, exactly like `Preparable`), so the engine/CLI stays
    language-neutral (NF-3): a runner with nothing to say simply doesn't implement it. `run_warning`
    is called once, *after* a mutation run ends, and returns a stderr warning string, or ``None``
    when nothing is amiss. A run ends when it finishes, or when it stops on an error (a baseline
    error, or a source, journal or saved baseline it cannot use), which can come before any
    measurement and after some, and before the runner has run at all (a refused journal or saved
    baseline), so it must return, not raise, then, whatever state the runner is in. A run refused
    before that (an unreadable source, a bad ``--project``) does not call it. ``--save-baseline``
    calls it once the baseline is measured, on its exit that writes the file and its exit that
    cannot, and when it stops on a baseline error.

    Unlike a per-mutant error, this **never** changes the mutation score or the exit code — it flags
    a condition the operator should investigate (e.g. `GutRunner`'s non-determinism canary: test
    collection that varies run-to-run, degrading the crash-safety drop-guard), on the same stderr
    surface as the "all mutants survived" warning.
    """

    def run_warning(self) -> str | None:
        """A stderr warning to print once the whole mutation run ends, or `None` if there's
        nothing to flag. Never affects the mutation score or the exit code."""
        ...


@dataclass
class CommandRunner:
    """Runs an arbitrary test command and maps its **exit code** to a `SuiteResult`: exit 0 means
    the suite passed, any non-zero exit means it failed.

    For projects whose test harness signals pass/fail via the exit code and produces no JUnit XML —
    e.g. a hand-rolled ``godot --headless --script res://tests/run_tests.gd`` runner. This is
    language- and framework-neutral (it only shells out and reads the exit code), so it lives in the
    engine, not an adapter. The convention is documented in docs/decisions/0005.

    The exit code is a coarser signal than JUnit XML: it can't separate a *test failure* from the
    harness itself *erroring* (both are non-zero), so a mutant that makes the run crash counts as
    killed. The NF-5 re-parse guard still filters mutants that don't parse before they ever run, and
    a command that can't be executed at all raises (the engine tallies that as ERROR).

    It also can't count tests, which is why ``tests=1`` is reported for a passing run: one suite as
    one pass/fail unit. That number is a placeholder, not a measurement, so the engine's zero-test
    guards (see `Runner`) can never fire for this runner — a harness that finds no tests and exits 0
    looks exactly like one that passed. **A command used here must exit non-zero when it discovers
    no tests**; nothing downstream can recover that distinction once the exit code is 0.

    **One narrow, deliberate exception to staying language-neutral:** a `_SCRIPT_ERROR_MARKER` in
    the command's captured output is treated as a failure regardless of exit code (see its own
    docstring, and docs/decisions/0015). Found dogfooding this runner against a real Godot project's
    hand-rolled harness: GDScript has no exceptions, so a runtime error mid-test can leave the
    harness's own exit code at 0 even though the test never finished. This one check can never fire
    for a non-Godot command (the string simply never appears), so it costs those callers nothing —
    it just isn't fully general the way the rest of this class is.
    """

    command: Sequence[str]
    timeout: float = 600.0
    memory_limit: int | None = None

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        """Run `self.command` in `project_dir` and map its result to a `SuiteResult`: exit 0 is a
        pass (`tests=1`, a placeholder, since an exit code can't count tests), and non-zero is a
        failure, unless a `_SCRIPT_ERROR_MARKER` appears in the captured output, which is an error
        regardless of exit code (see the class docstring). Raises `SuiteTimeout` on a hang and
        `FileNotFoundError` if the command can't be executed.
        """
        budget = self.timeout if timeout is None else timeout
        try:
            run = run_bounded(self.command, project_dir, budget, memory_limit=self.memory_limit)
        except subprocess.TimeoutExpired as expired:
            # A mutation-induced hang is a detection, not a crash — surface it distinctly so the
            # engine tallies Timeout (killed), not error. `run_bounded` has already killed
            # the child process by the time it raises.
            raise SuiteTimeout(f"test command exceeded {budget:g}s", budget) from expired
        except FileNotFoundError as error:
            # On Windows this arrives with .filename == None (see `with_filename`), so the CLI's
            # missing-executable hint would otherwise fall back to a generic placeholder instead of
            # naming the actual bad command — the same Windows quirk the GdUnit4/GUT call sites
            # patch around.
            raise with_filename(error, self.command[0]) from error
        if run.stdout.excerpt is not None or run.stderr.excerpt is not None:
            # Regardless of exit code (see the class docstring), and `errors`, not `failures`: the
            # run itself cannot be trusted. The newline keeps a last stdout line with no newline of
            # its own from running into stderr's first line.
            output = f"{run.stdout.tail}\n{run.stderr.tail}"
            return SuiteResult(
                tests=1,
                failures=0,
                errors=1,
                detail=(
                    f"the command's output contains a Godot {_SCRIPT_ERROR_MARKER!r} "
                    f"(exit code {run.returncode}). GDScript has no exceptions, so a "
                    "runtime error aborts only the current function call at that statement: a "
                    "test harness that only checks its own recorded assertion failures can read "
                    f"a half-executed test as a pass. Output:\n{output.strip()[-2000:]}"
                ),
                runtime_error=run.script_error(),
            )
        if run.returncode == 0:
            return SuiteResult(tests=1, failures=0, errors=0, peak_memory=run.peak_memory)
        # One suite as a single pass/fail unit — per-test counts aren't available without a report.
        # Keep the command's own output so a *baseline* failure (a first-run misconfiguration, the
        # common case) can be diagnosed instead of vanishing. Stderr if it said anything at all.
        return SuiteResult(tests=1, failures=1, errors=0, detail=run.detail()[-2000:])

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        """The marker run (`MarkerRunnable`): the same command as `run`. An exit code has no
        "keep going" switch to pass, and `run` already fills `SuiteResult.runtime_error` whenever
        the output holds a `_SCRIPT_ERROR_MARKER`."""
        return self.run(project_dir, timeout)


def script_error_excerpt(output: str) -> str:
    """The first `_SCRIPT_ERROR_MARKER` line in `output` and the three after it, or ``""`` if
    there is none.

    Shared by every runner's marker run, so all three describe the same fault the same way. Godot
    prints the message first, then the script and line it happened on, so those few lines are what
    locates it."""
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if _SCRIPT_ERROR_MARKER in line:
            return "\n".join(lines[index : index + _EXCERPT_LINES]).strip()
    return ""


#: Bounds on what `_StreamTail` keeps. Text and the whitespace after it are bounded apart, so
#: trailing whitespace cannot push out the text a message shows.
_TAIL_CHARS: Final = 4000
_LINE_CHARS: Final = 4000
#: How much of a long line each piece repeats from the end of the one before it, so text shorter
#: than this that a cut splits is whole in one piece. Longer than any text a line reader looks for.
_LINE_OVERLAP: Final = 64
_EXCERPT_LINES: Final = 4
_READ_BYTES: Final = 64 * 1024
#: How long to wait for the pipes after a kill: a grandchild can hold them open for good.
_KILL_GRACE_SECS: Final = 5.0
#: How often a running command's memory is read. A loop measured on a real project grew about
#: 100 MB a second, so it passes its limit by about 50 MB before it is stopped. A loop that doubles
#: a value can pass it by gigabytes.
_MEMORY_POLL_SECS: Final = 0.5
_GIB: Final = 1 << 30


def _ends_with_break(text: str) -> bool:
    """Whether `text` ends on a line break `str.splitlines` recognises."""
    parts = text.splitlines(keepends=True)
    return bool(parts) and parts[-1].splitlines()[0] != parts[-1]


def _after_last_break(text: str) -> str:
    """The part of `text` after its last `str.splitlines` line break (all of it if it has none)."""
    parts = text.splitlines(keepends=True)
    return "" if not parts or _ends_with_break(text) else parts[-1]


class _StreamTail:
    """One output stream in bounded memory: whether it said anything, its tail, its first lines,
    and its first `_SCRIPT_ERROR_MARKER` line with the lines after it (``None`` until one is seen).
    Lines are split the way `script_error_excerpt` splits them. `found` holds each of `watch` that
    appeared anywhere in the stream."""

    def __init__(
        self, watch: Sequence[str] = (), lines: Callable[[str, bool], None] | None = None
    ) -> None:
        self.seen = False
        #: Given every line as it is read, so a caller can find what the bounded part may not keep.
        self._lines = lines
        self.found: set[str] = set()
        self._watch = tuple(watch)
        #: The end of what was read, long enough to find a watched string cut by a read.
        self._carry = ""
        self._text = ""
        self._trailing = ""
        self.head: list[str] = []
        self.excerpt: list[str] | None = None
        #: Set if reading the stream failed, so the run can refuse to trust what was kept.
        self.error: Exception | None = None
        self._line = ""
        #: Whether `_line` goes on with a line already taken in part.
        self._continued = False

    @property
    def tail(self) -> str:
        return self._text + self._trailing

    def drain(self, pipe: IO[bytes]) -> None:
        """Read `pipe` to its end, then close it. Run on a thread of its own, one per stream."""
        # Newlines become ``\n`` as in text-mode `subprocess.run`, also a ``\r\n`` split by a read.
        decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder(CAPTURE_ENCODING)(errors=CAPTURE_ERRORS), translate=True
        )
        try:
            with pipe:
                fd = pipe.fileno()
                while chunk := os.read(fd, _READ_BYTES):
                    self._feed(decoder.decode(chunk))
            self._feed(decoder.decode(b"", final=True))
            if self._line:
                self._take(self._line, self._continued)
        except Exception as error:  # kept for the caller: a thread's exception would only print
            self.error = error

    def _feed(self, text: str) -> None:
        if not text:
            return
        self.seen = True
        if stripped := text.rstrip():
            self._text = (self._text + self._trailing + stripped)[-_TAIL_CHARS:]
            self._trailing = text[len(stripped) :]
        else:
            self._trailing = (self._trailing + text)[-_TAIL_CHARS:]
        if self._watch:
            window = self._carry + text
            self.found.update(needle for needle in self._watch if needle in window)
            keep = max(map(len, self._watch)) - 1
            self._carry = window[max(0, len(window) - keep) :]
        if self._lines is None and self.excerpt is not None and len(self.excerpt) == _EXCERPT_LINES:
            return  # the excerpt is complete, and so is `head`: from here only the tail changes
        *lines, self._line = (self._line + text).split("\n")
        for line in lines:
            self._take(line, self._continued, terminated=True)
            self._continued = False
        # A line with no end in sight is taken a piece at a time, the pieces counting as one line.
        # Each overlaps the next by `_LINE_OVERLAP` characters, so text a cut splits is found.
        while len(self._line) > _LINE_CHARS:
            piece = self._line[:_LINE_CHARS]
            self._take(piece, self._continued)
            # A piece that ends on a line break (one `splitlines` knows, not only "\n") leaves the
            # next piece starting a new line, not going on with this one.
            self._continued = not _ends_with_break(piece)
            # The overlap stops at the last line break in it: a marker cannot span one, and the text
            # before it was already counted with the piece above, so repeating it would count twice.
            keep = _LINE_CHARS - _LINE_OVERLAP
            self._line = _after_last_break(self._line[keep:_LINE_CHARS]) + self._line[_LINE_CHARS:]

    def _take(self, line: str, continued: bool, terminated: bool = False) -> None:
        # `or [""]`: an empty line is still a line, as it is in `splitlines` of the whole stream.
        pieces = line.splitlines() or [""]
        # A newline straight after another break ends an empty line of its own in `splitlines`.
        if terminated and _ends_with_break(line):
            pieces.append("")
        for piece in pieces:
            if self._lines is not None:
                self._lines(piece, continued)
            if continued:  # more of a line already kept, so it can only start the excerpt
                continued = False
                if self.excerpt is None and _SCRIPT_ERROR_MARKER in piece:
                    self.excerpt = [piece]
                continue
            if len(self.head) < _EXCERPT_LINES - 1:
                self.head.append(piece)
            if self.excerpt is None:
                if _SCRIPT_ERROR_MARKER in piece:
                    self.excerpt = [piece]
            elif len(self.excerpt) < _EXCERPT_LINES:
                self.excerpt.append(piece)


def _joined_excerpt(out: _StreamTail, err: _StreamTail) -> str:
    """`script_error_excerpt` of stdout and stderr joined by a newline, rebuilt from the two tails.
    That newline adds an empty line after a stdout that ends in a line break."""
    if out.excerpt is None:
        return "\n".join(err.excerpt or []).strip()
    bridge = [""] if out.tail[-1:].splitlines() == [""] else []
    return "\n".join([*out.excerpt, *bridge, *err.head][:_EXCERPT_LINES]).strip()


@dataclass(frozen=True)
class BoundedOutput:
    """A finished command's exit code and the bounded part of its output `run_bounded` kept."""

    returncode: int
    stdout: _StreamTail
    stderr: _StreamTail
    #: The most memory the command and all it started were seen using, in bytes. 0 = not measured.
    peak_memory: int = 0

    def detail(self) -> str:
        """The end of stderr if it said anything, else of stdout, stripped."""
        return (self.stderr if self.stderr.seen else self.stdout).tail.strip()

    def script_error(self) -> str:
        """`script_error_excerpt` of stdout and stderr joined by a newline."""
        return _joined_excerpt(self.stdout, self.stderr)

    def saw(self, needle: str) -> bool:
        """Whether either stream contained `needle`. Raises ``ValueError`` if it was not watched,
        since the answer would then always be no."""
        if needle not in self.stdout._watch:
            raise ValueError(f"{needle!r} was not watched, so it could never be seen")
        return needle in self.stdout.found or needle in self.stderr.found


#: Every command `run_bounded` is waiting on. Only the main thread gets Ctrl-C, but under --jobs
#: worker threads run the commands, so the main thread stops them through this.
_RUNNING: list[process_tree.ProcessTree] = []
_RUNNING_LOCK = threading.Lock()
_stopping = False


class CommandsStopped(Exception):
    """`run_bounded` was asked to run a command after `stop_running_commands`."""


def stop_running_commands() -> None:
    """Stop every command `run_bounded` is waiting on, in any thread, and all each one started,
    and stop any it starts from now until `allow_commands`."""
    global _stopping
    with _RUNNING_LOCK:
        _stopping = True
        running = list(_RUNNING)
    for tree in running:
        with contextlib.suppress(OSError):
            tree.kill()


def commands_stopping() -> bool:
    """True from `stop_running_commands` until `allow_commands`. It is set before any command is
    stopped, so a result read after a stopped command ended always finds it set."""
    with _RUNNING_LOCK:
        return _stopping


def allow_commands() -> None:
    """Let `run_bounded` run commands again after `stop_running_commands`."""
    global _stopping
    with _RUNNING_LOCK:
        _stopping = False


#: Called once per stream, stdout first, before it is read. What it returns is given each line of
#: that stream in order; a line longer than `_LINE_CHARS` arrives in pieces overlapping by
#: `_LINE_OVERLAP` characters, each after the first flagged as going on with the line before it.
LineReaders = Callable[[], Callable[[str, bool], None]]


def run_bounded(
    command: Sequence[str],
    cwd: str,
    timeout: float,
    watch: Sequence[str] = (),
    lines: LineReaders | None = None,
    memory_limit: int | None = None,
) -> BoundedOutput:
    """Run `command` in `cwd`, keeping a bounded part of each stream, and noting which of `watch`
    either one printed. `lines`, if given, sees every line of both. Raises ``TimeoutExpired``
    after stopping the child and everything it started, also when a grandchild holds the pipes
    past `timeout`, `SuiteOverMemory` after stopping them all for using more than `memory_limit`
    bytes, and ``RuntimeError`` if a stream could not be read, since it could hide a
    marker."""
    command = list(command)
    refused = CommandsStopped(f"gdmutant is stopping, so {command[0]} was not run")
    with _RUNNING_LOCK:
        if _stopping:
            raise refused
    tree = process_tree.start(command, cwd)
    with _RUNNING_LOCK:
        stopping = _stopping
        if not stopping:
            _RUNNING.append(tree)
    if stopping:  # a stop began while it started, after the snapshot: stop it here
        try:
            tree.kill()
            tree.process.wait()
            for pipe in filter(None, (tree.process.stdout, tree.process.stderr)):
                pipe.close()  # not read: a grandchild may still hold them
        finally:
            tree.close()
        raise refused
    try:
        return _wait_bounded(tree, command, timeout, watch, lines, memory_limit)
    finally:
        with _RUNNING_LOCK:
            _RUNNING.remove(tree)
        tree.close()


class _MemoryWatch(threading.Thread):
    """Reads how much memory `tree` uses while it runs, and stops it if that passes `limit`."""

    def __init__(self, tree: process_tree.ProcessTree, limit: int | None) -> None:
        super().__init__(daemon=True)
        self._tree = tree
        self._limit = limit
        self._ended = threading.Event()
        self.peak = 0
        #: The limit it passed, or None while it has not.
        self.over: int | None = None

    def run(self) -> None:
        ended = False
        while (used := self._tree.memory()) is not None:
            self.peak = max(self.peak, used)
            if ended:  # read once more after the end: Windows still knows the job's peak
                return
            if self._limit is not None and used > self._limit:
                self.over = self._limit
                self._tree.kill()
                return
            ended = self._ended.wait(_MEMORY_POLL_SECS)

    def finish(self) -> None:
        self._ended.set()
        with contextlib.suppress(RuntimeError):  # it never started
            self.join()


def _wait_bounded(
    tree: process_tree.ProcessTree,
    command: list[str],
    timeout: float,
    watch: Sequence[str],
    lines: LineReaders | None,
    memory_limit: int | None,
) -> BoundedOutput:
    process = tree.process
    memory = _MemoryWatch(tree, memory_limit)
    # Made in order, so `lines` is called for stdout first.
    streams = (
        _StreamTail(watch, lines() if lines else None),
        _StreamTail(watch, lines() if lines else None),
    )
    readers: list[threading.Thread] = []
    deadline = time.monotonic() + timeout
    try:
        memory.start()
        for stream, pipe in zip(streams, (process.stdout, process.stderr), strict=True):
            reader = threading.Thread(target=stream.drain, args=(pipe,), daemon=True)
            reader.start()
            readers.append(reader)
        process.wait(timeout=timeout)
        for reader in readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        if any(reader.is_alive() for reader in readers):
            raise subprocess.TimeoutExpired(command, timeout)
    except BaseException:
        # A timeout, or Ctrl-C: never leave the child, or anything it started, running.
        tree.kill()
        process.wait()
        for reader in readers:
            reader.join(_KILL_GRACE_SECS)
        raise
    finally:
        memory.finish()  # before the caller closes the job this reads
    if memory.over is not None:
        raise SuiteOverMemory(memory.peak, memory.over, timeout)
    for stream in streams:
        if stream.error is not None:
            raise RuntimeError(
                f"could not read the command's output: {stream.error}"
            ) from stream.error
    return BoundedOutput(process.returncode, *streams, peak_memory=memory.peak)


def suite_seconds(raw: str | None) -> float:
    """A JUnit ``time`` attribute as seconds, or ``0.0`` when it does not say a usable number.

    Every unusable shape collapses to the one answer "this report did not say": absent, blank,
    not a number, negative, or an infinity/NaN a plain ``float()`` would happily accept. That
    matters because the caller multiplies this to decide when a mutant is hanging, and a NaN
    propagates through every comparison as False — the budget would end up neither floored nor
    capped, and every mutant would be ruled a hang the moment it started. Refusing here keeps
    that arithmetic on real numbers, and the caller already treats ``0.0`` as "fall back to the
    whole wall-clock", which is the safe direction.
    """
    if raw is None:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return value if math.isfinite(value) and value > 0.0 else 0.0


def parse_junit_xml(
    xml: str,
    *,
    file_of: Callable[[str, str], str] | None = None,
    test_of: Callable[[str], str] | None = None,
) -> SuiteResult:
    """Parse JUnit XML (as GdUnit4 emits) into a `SuiteResult`, summing every ``<testsuite>``.

    The XML is the test runner's own output with a fixed structure (no DTD/entities), so stdlib
    ElementTree is used. Raises ``xml.etree.ElementTree.ParseError`` on malformed XML and
    ``ValueError`` if it contains no ``<testsuite>``.

    `file_of` is how the calling runner spells the test **file** a suite belongs to, given the
    suite's ``name`` and ``package`` attributes. Only the runner knows that, since it is the same
    runner that later passes those strings back on a command line, so this parser stays
    language-neutral and simply asks. Left out (the default), every `ReportedSuite.file` is empty
    and nothing downstream can select a per-file duration — the whole suite's time is used instead.

    `test_of` turns a ``<testcase>``'s name into the part that stays the same from run to run, for
    a runner whose names also hold values. Left out, the name is kept as it is.
    """
    root = ElementTree.fromstring(xml)
    # Sum direct <testsuite> elements only: a root <testsuite> itself, or the children of a
    # <testsuites>. A <testsuite> may nest child <testsuite>s whose totals already roll up into the
    # parent's attributes, so descending (`.iter`) would double-count `tests`/`skipped`.
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites:
        raise ValueError("no <testsuite> element in JUnit XML")
    tests = failures = errors = skipped = 0
    named: list[ReportedSuite] = []
    cases: list[tuple[TestId, str]] = []
    asserted = False
    for suite in suites:
        name = suite.get("name", "")
        suite_failures = int(suite.get("failures", "0"))
        suite_errors = int(suite.get("errors", "0"))
        shown = len(suite.findall("testcase/failure")) + len(suite.findall("testcase/error"))
        one = ReportedSuite(
            name=name,
            tests=int(suite.get("tests", "0")),
            failures=suite_failures,
            errors=suite_errors,
            time=suite_seconds(suite.get("time")),
            file="" if file_of is None else file_of(name, suite.get("package", "")),
            unnamed=max(0, suite_failures + suite_errors - shown),
        )
        tests += one.tests
        failures += one.failures
        errors += one.errors
        skipped += int(suite.get("skipped", "0"))
        named.append(one)
        for case in suite.findall("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                outcome = FAILING
            elif case.find("skipped") is not None:
                outcome = SKIPPED
                asserted = asserted or case.get("assertions", "0") != "0"
            else:
                outcome = PASSING
            test = case.get("name", "")
            cases.append(((one.file, name, test if test_of is None else test_of(test)), outcome))
    return SuiteResult(
        tests=tests,
        failures=failures,
        errors=errors,
        skipped=skipped,
        suites=tuple(named),
        cases=tuple(cases),
        skipped_after_asserting=asserted,
    )
