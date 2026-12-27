"""The mutation-run loop: select -> mutate -> run -> tally -> score.

For each mutant the adapter generates, the loop materializes it on disk, runs the target's test
suite via a `Runner`, and classifies the outcome:

* **killed** — the suite failed (a test caught the mutation),
* **survived** — the suite passed (no test caught it),
* **timeout** — the suite exceeded its time budget: a mutation-induced hang (infinite loop) *is* a
  detection, so it counts as killed (the schema's ``Timeout`` status),
* **ignored** — a ``# gdmutant: ignore`` annotation suppresses it (an equivalent/unkillable mutant);
  generated for the report but never run, and excluded from the score (the schema's ``Ignored``),
* **invalid** — the mutant didn't parse (NF-5), or the run's output said its file did not
  compile; never counted as killed,
* **error** — the runner failed to execute the mutant (e.g. a Godot crash); tallied so one bad run
  doesn't discard the whole pass, and excluded from the score.
* **no coverage**: only with coverage analysis on (``--coverage-analysis all`` or ``per-file``):
  the marker run showed that no test reaches the mutant's spot, so it is decided without running
  the suite and scored like a survivor (the schema's ``NoCoverage``). See `engine.coverage` and
  docs/decisions/0017.

With coverage analysis off, a mutant on a line no test runs is simply *survived*. Each mutant is
applied in isolation and the original restored in a ``finally`` — see docs/decisions/0003.
"""

from __future__ import annotations

import codecs
import math
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Final, Protocol

from gdmutant.engine.adapter import Adapter
from gdmutant.engine.coverage import (
    SELF_CHECK_SAMPLE,
    CoverageAnalysis,
    CoverageMap,
    Hits,
    HitsUnreadable,
    Marker,
    build_map,
    clean_run_problems,
    failed_names,
    listed_files,
    lost_hits_problems,
    read_hits,
    runnable_failed_files,
    self_check_sample,
    uncovered,
    window_problems,
)
from gdmutant.engine.journal import Journal, JournalRefused, mutant_key
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG, Operator
from gdmutant.engine.paths import resolve_or_none, resolved
from gdmutant.engine.runner import (
    FAILING,
    PASSING,
    CompileFailed,
    FileSelecting,
    KnownTests,
    MarkerRunnable,
    MemoryLimited,
    Preparable,
    Runner,
    SuiteOverMemory,
    SuiteResult,
    SuiteTimeout,
    TestId,
    allow_commands,
    commands_stopping,
    mostly_left_out,
    stop_running_commands,
)
from gdmutant.engine.saved_baseline import (
    MutantCoverage,
    SavedBaseline,
    SavedBaselineRefused,
    SavedCoverage,
)

# Per-mutant time budget, derived from the baseline run so a hanging mutant is cut off in seconds
# rather than blocking for a flat default (the #1 first-run "looks frozen" complaint). The numbers
# and how they were chosen live in docs/decisions/0020.
_MIN_TIMEOUT = 10.0  # floor: never rule a mutant a hang in under 10s (absorbs jitter/cold caches)
#: What the first pass multiplies the **test time** by. A mutant can make the tests slower; it
#: cannot make the framework's startup or the engine's boot slower, so only this part is
#: multiplied. Measured on this project's own machine: under eight concurrent Godot processes the
#: reported test time of a real game project's healthy suite grew from 3.26s to at worst 4.42s, a
#: factor of 1.36, so 2.0 covers every contention effect measured and still leaves nearly half the
#: budget for a mutant that legitimately runs slower without failing. Two other mutation testers
#: default to 1.5 and 1.25; this is deliberately looser than both, because Godot's startup variance
#: is worse than either runtime's and a false kill is the one failure this tool refuses.
_TIMEOUT_FACTOR = 2.0
#: What the **confirmation** pass multiplies the test time by instead, when a mutant runs past its
#: first budget. Ten times the test time is the old whole-wall-clock factor, now applied only to
#: the part a mutant can actually make slower. A mutant that needs more than this is hanging.
_CONFIRM_FACTOR = 10.0
#: Seconds added on top, to absorb variance and the cost of running several suites at once. This
#: is where the contention allowance lives, instead of in a multiplier on the whole budget.
#: Measured on the same real game project: the fixed cost ran 2.61–2.74s alone and 3.34–3.73s with
#: eight suites at once, so contention cost at most 1.12s above the worst solo run. 8.0s is about
#: seven times that, which covers a machine with fewer cores, a cold asset cache, or a virus
#: scanner picking exactly that moment.
_TIMEOUT_CONSTANT = 8.0
#: What a run that reported no test durations at all multiplies its whole wall-clock by. This is
#: the pre-decomposition behaviour, kept unchanged for the one case where the decomposition is
#: impossible: the exit-code `CommandRunner` has no report, so nothing can say which part of its
#: baseline was startup. Guessing would risk the false kill; multiplying everything is what this
#: tool did before and is strictly the safe direction.
_UNMEASURED_FACTOR = 10.0
_MAX_DERIVED_TIMEOUT = 600.0  # cap: a slow suite is never worse off than the historical default


def _bounded(secs: float) -> float:
    """`secs`, never below the floor and never above the cap."""
    return min(_MAX_DERIVED_TIMEOUT, max(_MIN_TIMEOUT, secs))


@dataclass(frozen=True)
class TimeBudget:
    """How long one mutant's suite may run before gdmutant treats it as a hang.

    ``factor x test time + constant + measured startup``, and **nothing here is multiplied by the
    worker count**. The three parts each answer a different question, which is the whole point of
    splitting them up (docs/decisions/0020):

    * `net` is what the baseline's own report says its tests took. A mutant can make that slower,
      so that is the part `_TIMEOUT_FACTOR` multiplies.
    * `overhead` is the baseline's wall-clock minus `net`: the framework's startup and the engine's
      boot. No mutation can make a process start up slower, so multiplying it only inflated every
      budget by a constant nobody chose. It is measured once, free, at the baseline, and added
      back unmultiplied.
    * `_TIMEOUT_CONSTANT` absorbs run-to-run variance and the cost of several suites running at
      once.

    `per_file` is how long each test file took, so a mutant that ``--coverage-analysis per-file``
    sent to three of thirty files is budgeted for those three. A file the baseline's report never
    named falls back to the whole suite's `net`, never to zero seconds: an unknown file must make
    the budget bigger or leave it alone, never smaller.

    `fixed` is an explicit ``--timeout``, which overrides all of it, including the confirmation
    pass. Someone who named a number meant that number.

    `measured` records whether the baseline's report actually carried durations. When it did not
    there is nothing to decompose, so the whole wall-clock is multiplied exactly as it was before
    this existed. That case is real, not theoretical: the exit-code runner has no report at all.
    """

    #: The whole suite's test time, from the baseline report, in seconds.
    net: float = 0.0
    #: The baseline's fixed cost: its wall-clock minus `net`.
    overhead: float = 0.0
    #: Each test file's own share of `net`, keyed the way a selection names it.
    per_file: Mapping[str, float] = field(default_factory=dict)
    #: An explicit ``--timeout``, which overrides the derivation entirely.
    fixed: float | None = None
    #: True when the baseline report really said how long its tests took.
    measured: bool = False
    #: Set only under ``--allow-failing-tests`` on a red baseline (docs/decisions/0032): what each
    #: test did there. It rides on the budget because the budget already reaches every evaluation.
    known: KnownTests | None = None

    def first(self, files: tuple[str, ...] | None = None) -> float:
        """The budget a mutant gets on its first try, running `files` (``None`` = everything)."""
        return self._with(_TIMEOUT_FACTOR, files)

    def confirmation(self, files: tuple[str, ...] | None = None) -> float | None:
        """The larger budget a mutant gets when it runs past `first`, or ``None`` for no second try.

        This is what makes a tight first budget safe. A single wall-clock budget cannot tell a true
        hang from a slow run. A loose budget does not fix that; it just hides the same guess behind
        a bigger number. Re-running only the mutants that ran long, under a budget that allows the
        tests to take ten times as long, turns the guess into an answer: a mutant that finishes was
        never hanging, and its real verdict is recorded instead.

        ``None`` in three cases, each meaning "a second run could not say anything the first did
        not". An explicit ``--timeout`` is the user's own number and is honoured exactly. An
        unmeasured baseline has no decomposition to loosen. And a budget already sitting on the
        floor or the cap cannot grow, which is what happens on a suite so fast that the floor is
        the whole budget — there, the first budget is already many times the real run.
        """
        if self.fixed is not None or not self.measured:
            return None
        larger = self._with(_CONFIRM_FACTOR, files)
        return larger if larger > self.first(files) else None

    def _with(self, factor: float, files: tuple[str, ...] | None) -> float:
        if self.fixed is not None:
            return self.fixed
        if not self.measured:
            return _bounded(_UNMEASURED_FACTOR * self.overhead)
        return _bounded(factor * self._net_of(files) + _TIMEOUT_CONSTANT + self.overhead)

    def _net_of(self, files: tuple[str, ...] | None) -> float:
        """The test time `files` is expected to take, or the whole suite's when that is unknown.

        One unknown file is enough to fall back for the whole set. Adding up the files that *are*
        known and quietly skipping the rest would hand a mutant a budget for part of its run — the
        exact shape of a check that looks like it is measuring something while measuring less than
        it claims.
        """
        if files is None:
            return self.net
        total = 0.0
        for name in files:
            seconds = self.per_file.get(name)
            if seconds is None:
                return self.net
            total += seconds
        return total


class BaselineFailed(Exception):
    """The unmutated suite failed — mutation testing a red suite is meaningless (FG-3.3)."""


class RedBaseline(BaselineFailed):
    """Tests of the unmutated suite failed, and the run was not told to leave them out."""


class CoverageRunFailed(BaselineFailed):
    """Coverage analysis could not be trusted, so the run stopped (docs/decisions/0017).

    The copy could not be marked, the marker run was not clean (see
    `engine.coverage.clean_run_problems`), or the self-check found a "no coverage" mutant that a
    real run treats differently. A subclass of `BaselineFailed` on purpose: every caller that
    already stops on a suite it cannot trust stops on this too, with no second handler to forget.
    Every message ends by naming the way out, turning coverage analysis off, which is always sound.
    """


class SourceOutsideProject(Exception):
    """A path that must stay inside the project directory does not, so gdmutant refuses.

    Two callers reuse this for the same shape of problem:
    - A file to mutate outside the project: `jobs > 1` cannot isolate it. Parallel evaluation
      works by giving each worker its own copy of the project and mutating the file *inside that
      copy*. A file outside the project is in no copy, so there is nothing to isolate and nothing
      sound to run — see `_project_relative`.
    - A JUnit report path that resolves outside the project: every run deletes whatever sits at
      that path first, so a path that escapes the project is a delete-anything primitive, not just
      a misconfiguration — see `_GodotJUnitRunner.run` in `adapters/gdscript/runner.py`.
    """


class Verdict(Enum):
    """What happened when one mutant's suite ran: caught (`KILLED`, including a suite `TIMEOUT`,
    which counts as caught — see `SuiteTimeout`), missed (`SURVIVED`), skipped without a run
    (`IGNORED`), never run as written (`INVALID`: it did not parse, or did not compile), or the
    run itself failed (`ERROR`)."""

    KILLED = "killed"
    SURVIVED = "survived"
    TIMEOUT = "timeout"
    IGNORED = "ignored"
    INVALID = "invalid"
    ERROR = "error"
    #: No test reaches the mutant's spot (coverage analysis only). Decided without running the
    #: suite, and scored as undetected, the same as `SURVIVED`.
    NO_COVERAGE = "no coverage"


@dataclass(frozen=True)
class MutantOutcome:
    """One mutant paired with the `Verdict` its evaluation reached.

    `self_checked` is true for a mutant the coverage self-check also ran against the whole suite,
    where it agreed with what coverage analysis had decided.

    `selected` is how many test files the mutant actually ran against, or ``None`` when it ran the
    whole suite (which is every mutant unless ``--coverage-analysis per-file`` is on, and also the
    ones it decided must run everything). `order_coupled` marks a mutant whose selected run looked
    like a kill, but whose chosen files do not pass on the unmutated project either: the kill was
    not trusted, and the verdict here comes from a whole-suite re-run.

    `over_budget` marks a mutant that ran past its first time budget and was re-run under the
    larger confirmation budget (`TimeBudget.confirmation`). Paired with `verdict` it says which of
    three very different things happened. A `TIMEOUT` that is `over_budget` and has no `error` is a
    hang gdmutant **checked**, not one it assumed. With an `error`, the second run was stopped for
    its memory, which confirms nothing. Anything else that is `over_budget` is a mutant the first
    budget would have called a hang and which turned out to be merely slow — the count that says
    out loud how often the tight budget was about to be wrong.

    `error` is why an `ERROR` run failed, why an `INVALID` mutant never ran, or that a `TIMEOUT`
    was stopped for its memory, and ``None`` for every other verdict.

    `elapsed_secs` is the wall time this run spent evaluating the mutant, unrounded, including any
    confirmation re-run and whole-suite fallback. It is ``None`` for a mutant that did not run in
    this run: ignored, invalid, no coverage, or a verdict resumed from the journal.
    """

    mutant: Mutant
    verdict: Verdict
    self_checked: bool = False
    selected: int | None = None
    order_coupled: bool = False
    over_budget: bool = False
    error: str | None = None
    elapsed_secs: float | None = field(default=None, compare=False)
    #: Which test files the mutant ran against, set together with `selected` (its count) and
    #: ``None`` when it ran the whole suite. Kept for the slowest-files report, which has to say
    #: which files a mutant paid for. Not compared, like `elapsed_secs`: `selected` already is.
    files: tuple[str, ...] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class MutationRun:
    """The tally of a mutation run — outcomes in the order mutants were generated (NF-1).

    `coverage_analysis` records whether the run used coverage analysis, so the summary can say how
    many mutants the self-check compared even when that is zero: an empty check must be visible,
    never a silent pass. `test_files` is how many test files the whole suite has, which is what a
    selected mutant's count is a share of, and ``0`` when nothing measured it. `order_dependent` is
    how many marked spots the two marker passes disagreed about, each of which runs everything.
    `order_coupled_sets` names the sets of test files that turned out not to pass unmutated.
    `coverage_unknown` is why the marker run could not tell which code no test reaches, and empty
    when it could. The summary gives that reason in place of a count of zero.
    """

    outcomes: tuple[MutantOutcome, ...]
    coverage_analysis: bool = False
    test_files: int = 0
    order_dependent: int = 0
    coverage_unknown: str = ""
    #: Every set of test files that did not pass on the unmutated project, so no kill from it was
    #: believed. Named in the summary, because the fix is to that suite, not to the mutated code.
    order_coupled_sets: tuple[tuple[str, ...], ...] = ()
    #: The tests that failed on the unmutated project and were left out of every verdict
    #: (``--allow-failing-tests``), sorted. Empty when the baseline was green or the flag is off.
    known_failing: tuple[TestId, ...] = ()
    #: How many tests passed there, the only ones a verdict counts. 0 with no `known_failing`.
    known_passing: int = 0
    #: How long each test file took in the baseline, from its report, keyed the way a selection
    #: names a file. Empty when the baseline's report gave none, which is always so for the command
    #: runner. The slowest-files report reads this and the outcomes' `files`.
    file_times: Mapping[str, float] = field(default_factory=dict, compare=False)

    def _count(self, verdict: Verdict) -> int:
        return sum(1 for o in self.outcomes if o.verdict is verdict)

    @property
    def killed(self) -> int:
        """Count of mutants a test caught outright (excludes timeouts, tallied separately)."""
        return self._count(Verdict.KILLED)

    @property
    def survived(self) -> int:
        """Count of mutants no test caught — the run's reportable survivors."""
        return self._count(Verdict.SURVIVED)

    @property
    def timeouts(self) -> int:
        """Count of mutants that hung the suite — a detection, so it counts toward `detected`."""
        return self._count(Verdict.TIMEOUT)

    @property
    def ignored(self) -> int:
        """Count of mutants skipped without a run, via a `# gdmutant: ignore` comment."""
        return self._count(Verdict.IGNORED)

    @property
    def invalid(self) -> int:
        """Count of mutants no test ran: they failed the re-parse guard (NF-5), or the run's output
        said the mutated file did not compile."""
        return self._count(Verdict.INVALID)

    @property
    def errors(self) -> int:
        """Count of mutants whose evaluation itself failed (a crash, a missing report, …) rather
        than reaching a kill/survive verdict."""
        return self._count(Verdict.ERROR)

    @property
    def no_coverage(self) -> int:
        """Count of mutants no test reaches (coverage analysis only). Scored like survivors."""
        return self._count(Verdict.NO_COVERAGE)

    @property
    def self_checked(self) -> int:
        """Count of mutants the self-check also ran against the whole suite, of either kind."""
        return sum(1 for o in self.outcomes if o.self_checked)

    @property
    def no_coverage_checked(self) -> int:
        """Of those, the ones the map said no test reaches, which must survive the whole suite."""
        return sum(1 for o in self.outcomes if o.self_checked and o.verdict is Verdict.NO_COVERAGE)

    @property
    def selection_checked(self) -> int:
        """Of those, the ones that ran a chosen few test files, whose verdict must match the one
        the whole suite gives."""
        return sum(
            1 for o in self.outcomes if o.self_checked and o.verdict is not Verdict.NO_COVERAGE
        )

    @property
    def selected(self) -> int:
        """Count of mutants that ran only the test files reaching them, rather than every test."""
        return sum(1 for o in self.outcomes if o.selected is not None)

    @property
    def reprieved(self) -> int:
        """Count of mutants that ran past the first time budget and then finished under the
        confirmation budget. Every one of them would have been recorded as a hang, and scored as
        killed, by a run that took the first budget's word for it. A nonzero count here is the
        tight budget being caught out, and a zero one is the only honest way to say it was not."""
        return sum(1 for o in self.outcomes if o.over_budget and o.verdict is not Verdict.TIMEOUT)

    @property
    def confirmed_timeouts(self) -> int:
        """Of the timeouts, how many were re-run under the confirmation budget and hung there too.
        The rest are timeouts nothing checked: an explicit ``--timeout``, a baseline whose report
        gave no durations, a budget already on the floor or the cap, or a stop for its memory."""
        timeouts = (o for o in self.outcomes if o.verdict is Verdict.TIMEOUT)
        return sum(1 for o in timeouts if o.over_budget and not o.error)

    @property
    def stopped_for_memory(self) -> int:
        """Of the timeouts, how many were stopped for their memory (docs/decisions/0033): the only
        timeouts that carry a reason."""
        return sum(1 for o in self.outcomes if o.error and o.verdict is Verdict.TIMEOUT)

    @property
    def order_coupled(self) -> int:
        """Count of mutants whose selected run looked like a kill the chosen files could not be
        trusted to have caused, so the whole suite decided instead. Reported apart from real kills:
        the cause is a suite whose files depend on each other, not the mutant."""
        return sum(1 for o in self.outcomes if o.order_coupled)

    @property
    def ran(self) -> tuple[MutantOutcome, ...]:
        """The mutants a suite really tested. Ignored, invalid and no-coverage ones were not, so
        they are neither a saving nor a cost, and the two places that report the saving read this
        one list rather than each deciding for themselves what counts."""
        return tuple(
            o
            for o in self.outcomes
            if o.verdict not in (Verdict.IGNORED, Verdict.INVALID, Verdict.NO_COVERAGE)
        )

    def elapsed_by_verdict(self, verdict: Verdict) -> tuple[float, ...]:
        """Each timed mutant's own elapsed seconds for `verdict`, in generation order."""
        return tuple(
            o.elapsed_secs
            for o in self.outcomes
            if o.verdict is verdict and o.elapsed_secs is not None
        )

    @property
    def selected_share(self) -> float | None:
        """The mean share of the suite's test files one mutant ran, or ``None`` when nothing ran or
        the suite's file count is unknown. A mutant that ran everything counts as a full share, so
        this is the run's real saving and not the saving on its best mutants."""
        ran = self.ran
        if not self.test_files or not ran:
            return None
        files = [self.test_files if o.selected is None else o.selected for o in ran]
        return sum(files) / (len(ran) * self.test_files)

    @property
    def file_costs(self) -> tuple[tuple[str, float, int], ...]:
        """Each timed test file's estimated cost to this run, costliest first.

        A mutant's cost is the baseline time of the files it runs: the files it was sent to, or
        the whole suite when it ran everything. A file's cost is its baseline time times the
        number of mutants that ran it, so the estimate says where the run's minutes went, not how
        slow a file is on its own. Each item is ``(file, baseline seconds, mutants)``, and the cost
        is the product of the last two. Sorted by cost, with the name as the tie-break.

        An estimate, not a measurement: it counts the mutants tested (`ran`, a resumed one too),
        not the extra whole-suite re-runs the self-check and an order-coupled kill add. A file the
        baseline's report gave no time is left out, and `untimed_files` counts them. Empty when no
        file was timed, which `file_costs_available` tells apart from a run that tested nothing.
        """
        counts: dict[str, int] = dict.fromkeys(self.file_times, 0)
        for outcome in self.ran:
            if outcome.selected is None:
                for name in counts:
                    counts[name] += 1
            else:
                # `files` is set together with `selected`, so a selected mutant always names them.
                for name in outcome.files or ():
                    if name in counts:
                        counts[name] += 1
        rows = [(name, self.file_times[name], count) for name, count in counts.items() if count]
        return tuple(sorted(rows, key=lambda r: (-r[1] * r[2], r[0])))

    @property
    def file_costs_available(self) -> bool:
        """Whether the baseline gave any test file a time, so a cost can be worked out at all."""
        return any(secs > 0.0 for secs in self.file_times.values())

    @property
    def untimed_files(self) -> int:
        """How many test files selection sent mutants to that the baseline's report has no time
        for, which are named differently there (`_budget_note` says the same of budgets). Their
        cost is unknown, so they are left out of `file_costs` and counted here instead."""
        named = {
            name for outcome in self.ran if outcome.files is not None for name in outcome.files
        }
        return len(named - set(self.file_times))

    @property
    def survivors(self) -> tuple[Mutant, ...]:
        """The mutants no test caught — the product's core output."""
        return tuple(o.mutant for o in self.outcomes if o.verdict is Verdict.SURVIVED)

    @property
    def uncovered(self) -> tuple[Mutant, ...]:
        """The mutants no test even reaches. Listed beside the survivors under their own label,
        because "nothing runs this line" and "something runs it but checks nothing" call for
        different fixes."""
        return tuple(o.mutant for o in self.outcomes if o.verdict is Verdict.NO_COVERAGE)

    @property
    def detected(self) -> int:
        """Mutants a test caught — killed outright *or* by hanging the suite (timeout)."""
        return self.killed + self.timeouts

    @property
    def mutation_score(self) -> float | None:
        """``detected / (detected + survived + no coverage)``, where detected is killed plus
        timeouts, or ``None`` when there are no killable mutants. Timeouts count as detected
        (the schema's convention): a mutation that hangs the suite was observably caught. No
        coverage counts as undetected, also that convention, so turning coverage analysis on moves
        a mutant from one undetected bucket to the other and never moves the score. invalid/error
        are excluded."""
        scored = self.detected + self.survived + self.no_coverage
        return self.detected / scored if scored else None


def _format_duration(secs: float) -> str:
    """A compact human duration: ``9s``, ``2m 15s``, ``1h 3m``. Rounds to whole seconds."""
    whole = int(round(secs))
    if whole < 60:
        return f"{whole}s"
    minutes, s = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes}m {s}s"
    hours, m = divmod(minutes, 60)
    return f"{hours}h {m}m"


class ProgressStyle(Enum):
    """How chatty the periodic heartbeat is. The *policy* (is this a terminal? is this CI?) belongs
    to the caller — the engine only takes the answer, so it reads no environment of its own."""

    #: A terminal with someone watching: a heartbeat at most every `_HEARTBEAT_SECS`.
    RICH = "rich"
    #: A log file or a CI job: rarer, so a two-hour run does not bury the build log. Both rules must
    #: be satisfied, which makes the *rarer* of the two win.
    PLAIN = "plain"
    #: No heartbeat at all. A caller that still passes a `progress` callback keeps the plan line and
    #: the closing wall-clock: those are facts about the run, not progress chatter. gdmutant's own
    #: CLI is not such a caller — under ``--progress none`` it passes no callback at all
    #: (`cli._progress_emitter`), so nothing this class governs reaches a terminal. The distinction
    #: matters here because this style alone cannot deliver silence: the emitter is what decides.
    NONE = "none"


_HEARTBEAT_SECS = 3.0  # RICH: never more often than this, so the heartbeat can't become the noise
_HEARTBEAT_SECS_PLAIN = 60.0  # PLAIN: one PHP tester's CI cadence
_HEARTBEAT_FRACTION_PLAIN = 0.10  # …and at least a tenth of the mutants, whichever is rarer
#: gdmutant forecasts **no** finish time — not up front, and not from measured throughput either. A
#: rate extrapolation was built and measured against a real Godot project before being dropped: on
#: an even workload it tracked the true finish to within 5%, but on the shape that actually matters
#: — a cluster of hanging mutants arriving after the rate has settled on the fast ones — it read
#: 3.2s at 25% done for a run that took 58.0s. That is a 95% under-read, and 18x worse than the up-
#: front estimate it was meant to replace, because a mutant that hangs costs its whole timeout and
#: by construction nothing before it hinted that it would. One JavaScript tester forecasts a
#: finish time and has the same failure the other way round: its issue
#: https://github.com/stryker-mutator/stryker-js/issues/4018 shows `remaining: ~12h 51m` on a
#: run that finished in 10m 26s, off by 74x with 913 samples behind it. So the heartbeat reports
#: only what has actually happened. Elapsed time, counts and the closing wall-clock are facts; a
#: finish time is a guess this tool has no way to make honestly.


#: How often `_wait_for_load_capacity` re-checks the load average, and how long it waits at most
#: before giving up and starting the worker anyway. `make -l` can defer a job indefinitely under
#: sustained load; gdmutant doesn't, because "looks hung" is already the #1 documented reason
#: people abandon a mutation run (`_progress_plan`), so this bounds the wait instead. A worker that
#: waited its full budget and started anyway is still covered by `TimeBudget`'s constant, which
#: holds the contention allowance, and by the confirmation pass behind it — failing toward slower,
#: never toward a lost result.
_LOAD_THROTTLE_POLL_SECS = 1.0
_LOAD_THROTTLE_MAX_WAIT_SECS = 30.0


def _load_average_allows_more_workers(threshold: float) -> bool:
    """True if the 1-minute load average is below `threshold`, or if the platform has no load
    average to check at all. `os.getloadavg` doesn't exist on Windows at all (not merely raise-y —
    the typeshed stub omits it there), which this project treats as a real deployment target
    (AGENTS.md), not just a dev machine — `getattr` (rather than a plain attribute access mypy
    would flag as undefined on that platform) is what makes this legal to even write. There, this
    always allows, the same as an explicit `--jobs N` always has (`--jobs auto` only throttles
    where it can)."""
    get_loadavg = getattr(os, "getloadavg", None)
    if get_loadavg is None:
        return True
    try:
        load1, _, _ = get_loadavg()
    except OSError:
        return True
    return bool(load1 < threshold)


def _wait_for_load_capacity(threshold: float) -> None:
    """Poll the load average for up to `_LOAD_THROTTLE_MAX_WAIT_SECS`, returning as soon as it
    drops below `threshold`. Past the cap it returns anyway — a bounded wait for a resource
    gdmutant doesn't own, not an unbounded one."""
    deadline = time.monotonic() + _LOAD_THROTTLE_MAX_WAIT_SECS
    while not _load_average_allows_more_workers(threshold) and time.monotonic() < deadline:
        time.sleep(_LOAD_THROTTLE_POLL_SECS)


def _progress_plan(
    runnable: int, total: int, jobs: int, uncovered: int = 0, resumed: int = 0
) -> str:
    """The pre-run line: **what the run is**, with no prediction of how long it will take.

    gdmutant used to print ``estimated ≈ 24s`` here, from mutant count × baseline time. The
    figure was wrong in both directions at once: too low by 1.7–3.4× on a real project (it counted
    neither gdmutant's own per-mutant work nor the timeouts, which were four minutes of one 6m24s
    run), and — because it never took `jobs` — roughly N× too high under ``--jobs N``. An estimate
    whose error direction is not even stable is worse than no estimate.

    This line used to also state the baseline's wall-clock and the per-mutant timeout cap, as the
    fact that paced the wait while nothing else did: "looks hung" is the #1 documented reason people
    abandon mutation testing, and a static number stated once was better than silence. It no longer
    carries that job: the heartbeat (`_HEARTBEAT_SECS`) now fires every few seconds instead of every
    30, so a still terminal gets live, repeated proof of life instead of one number to do the math
    on. The budget is still enforced exactly as before (`TimeBudget`), just not announced here.

    `uncovered` is how many non-ignored mutants coverage analysis already decided as "no coverage"
    without a run. They are left out of the count and named in the note instead, so the number
    announced is the number of suites that will actually run. `resumed` is how many of the rest
    already have a verdict from the run's journal, and is left out the same way.
    """
    to_run = runnable - uncovered - resumed
    unit = "mutant" if to_run == 1 else "mutants"
    ignored = total - runnable
    notes = [f"{ignored} ignored"] if ignored else []
    if uncovered:
        notes.append(f"{uncovered} with no coverage")
    if resumed:
        notes.append(f"{resumed} already in the journal")
    ignored_note = f" ({', '.join(notes)})" if notes else ""
    # Never more workers than mutants: `_run_mutants_parallel` starts `min(jobs, valid mutants)`, so
    # a 3-mutant file under a 16-worker `--jobs` must not announce 16. It is still "up to": a mutant
    # that fails the re-parse check is only found after this line prints, and needs no worker.
    workers = min(jobs, to_run)
    jobs_note = f" Running up to {workers} at a time." if workers > 1 else ""
    return f"{to_run} {unit} to run{ignored_note}.{jobs_note}"


@dataclass
class _Progress:
    """The run's own stopwatch: what has finished, how long it has taken, and the two lines nothing
    else can produce — the periodic heartbeat and the closing wall-clock.

    Two scopes, deliberately. The **heartbeat** counts one file's mutants, because that is the
    denominator that exists while the run is going (a directory run generates each file's mutants
    only when it reaches it), or under ``--jobs`` every file sharing the pool, all generated up
    front. The **closing line** covers the whole run, because that is the number
    a user takes away. `begin_file` resets the first without disturbing the second.

    Nothing here predicts a finish time, deliberately and on evidence — the note above
    `_progress_plan` has the measurement. Everything it prints is something that already happened,
    which also means ``--jobs`` needs no special case: parallel work simply makes the counts climb
    faster, and no arithmetic depends on how many workers there are.

    Under ``--jobs`` the workers call `record` while holding the loop's lock, so the counters and
    the last-beat marks are only ever touched by one thread at a time.
    """

    emit: Callable[[str], None] | None
    style: ProgressStyle
    #: Whole-run: when the first mutant work started, and what it cost.
    # A lambda, not `time.monotonic` itself: the bare function would be captured at class
    # definition, leaving `started` on a different clock from every other reading here the
    # moment a test (or a caller) substitutes one.
    started: float = field(default_factory=lambda: time.monotonic())
    ran: int = 0
    timeouts: int = 0
    timeout_secs: float = 0.0
    #: This file: the heartbeat's numerator, denominator and last-emitted marks.
    total: int = 0
    done: int = 0
    survived: int = 0
    file_timeouts: int = 0
    last_beat: float = 0.0
    last_beat_done: int = 0
    #: The total the last line printed for this file named, or ``None`` before its first line.
    last_beat_total: int | None = None

    def begin_file(self, total: int) -> None:
        """Start counting a new file's `total` runnable mutants."""
        self.total = total
        self.done = 0
        self.survived = 0
        self.file_timeouts = 0
        self.last_beat = time.monotonic()
        self.last_beat_done = 0
        self.last_beat_total = None

    def drop(self) -> None:
        """Take one mutant out of the count: it turned out invalid, so it never runs.

        A drop can come after the last mutant has run: serially when the file's last mutant is
        the invalid one, and under ``--jobs`` whenever the feeder reaches it late. The line just
        printed then reads n/(n+1), and no mutant is left to print a later one, so print it again.
        """
        self.total -= 1
        if self.done and self.done == self.total and self.last_beat_done == self.done:
            self.beat(force=True)

    def record(self, verdict: Verdict, elapsed: float) -> None:
        """Tally one finished mutant and the wall-clock it cost, then heartbeat if it is due."""
        self.done += 1
        self.ran += 1
        if verdict is Verdict.SURVIVED:
            self.survived += 1
        elif verdict is Verdict.TIMEOUT:
            self.file_timeouts += 1
            self.timeouts += 1
            # Measured, not `timeouts × budget`: a confirmed hang pays two budgets and under
            # --jobs the waits overlap, so only the real elapsed time is true on every path.
            self.timeout_secs += elapsed
        self.beat()

    def beat(self, *, force: bool = False) -> None:
        """Emit the heartbeat if it is due (or `force`d, at the end of a file).

        The forced beat is not decoration. Under `ProgressStyle.PLAIN` a whole file can finish
        inside one interval and emit nothing at all, leaving a log that never shows the work
        reaching its end — one JavaScript tester's issue
        https://github.com/stryker-mutator/stryker-js/issues/5929 is that exact bug.
        Forcing one guarantees a line at n/n for every file. It is skipped when the file's last line
        already says exactly that, so a file ends on its final count once, whichever path printed it
        first.
        """
        if self.emit is None or self.style is ProgressStyle.NONE:
            return
        if force and (self.done, self.total) == (self.last_beat_done, self.last_beat_total):
            return
        now = time.monotonic()
        if not force:
            if self.style is ProgressStyle.PLAIN:
                due_secs, due_count = _HEARTBEAT_SECS_PLAIN, _plain_beat_every(self.total)
            else:
                due_secs, due_count = _HEARTBEAT_SECS, 1
            # Both rules must pass, so the rarer of the two is what actually governs.
            if now - self.last_beat < due_secs or self.done - self.last_beat_done < due_count:
                return
        self.last_beat = now
        self.last_beat_done = self.done
        self.last_beat_total = self.total
        self.emit(self._heartbeat_line(now - self.started))

    def _heartbeat_line(self, elapsed: float) -> str:
        """Progress as measurement only — how much is done, how long it has taken, and what has
        been found so far. No finish time: see `_HEARTBEAT_SECS`' note for the run that settled
        that."""
        return (
            f"… {self.done}/{self.total} done in {_format_duration(elapsed)}: "
            f"{self.survived} survived, {self.file_timeouts} timed out."
        )

    def finish(self) -> None:
        """Emit the closing wall-clock line — the number every other test runner prints and this one
        did not, with the timeout cost broken out because that is the cost nobody can see. On the
        measured run, eight timeouts were four minutes of six and a half, invisible at both ends.

        No baseline figure here: the plan line already stated it, and this line's job is the wall
        clock and the timeout cost, not a repeat of a fact from the top of the run. And no "none
        timed out" either, when there is nothing to add: the per-verdict tally already says
        `timeout: 0`, so restating the zero case here is the same fact a third time for no reason —
        only a real, nonzero cost earns a clause, since that figure exists nowhere else."""
        if self.emit is None:
            return
        elapsed = time.monotonic() - self.started
        unit = "mutant" if self.ran == 1 else "mutants"
        cost = (
            f", {self.timeouts} timed out ({_format_duration(self.timeout_secs)} of that)"
            if self.timeouts
            else ""
        )
        self.emit(f"Done in {_format_duration(elapsed)}. {self.ran} {unit}{cost}.")


def _plain_beat_every(total: int) -> int:
    """Mutants per heartbeat under `ProgressStyle.PLAIN`: a tenth of the file, at least one."""
    return max(1, math.ceil(total * _HEARTBEAT_FRACTION_PLAIN))


def run(
    project_dir: str,
    path: str,
    source: str,
    runner: Runner,
    adapter: Adapter,
    catalog: tuple[Operator, ...] = CATALOG,
    *,
    timeout: float | None = None,
    progress: Callable[[str], None] | None = None,
    jobs: int = 1,
    jobs_auto: bool = False,
    progress_style: ProgressStyle = ProgressStyle.RICH,
    coverage: CoverageAnalysis = CoverageAnalysis.OFF,
    marker: Marker | None = None,
    self_check: int | None = SELF_CHECK_SAMPLE,
    journal: Journal | None = None,
    saved: SavedBaseline | None = None,
    allow_failing_tests: bool = False,
) -> MutationRun:
    """Run the full mutation pass over `source` (the contents of `path`) using `runner`.

    `adapter` supplies the two language-specific operations (generation + application), so the
    engine stays language-neutral (NF-3) — the caller injects it, e.g. `adapters.gdscript.ADAPTER`.

    Raises `BaselineFailed` if the unmutated suite doesn't pass first (FG-3.3). Under ``jobs > 1``
    that baseline runs in an isolated copy of the project, the same kind of copy the workers get
    (see `_baseline_needs_isolation`), so a suite that is green in the project's own directory but
    red there is refused rather than scored. The file at `path` must hold `source` when this is
    called; it is restored to `source` before returning.

    `timeout` is the per-mutant time budget in seconds. When ``None`` (the default), it is
    *derived from the baseline run itself* (`TimeBudget`): the tests' own reported time is
    multiplied, the framework startup measured alongside it is added back unmultiplied, and a
    mutant that still runs long is re-run once under a larger budget before being called a hang.
    An explicit value overrides all of that, confirmation included.

    `jobs` is the number of mutants to evaluate concurrently (default 1 = serial). With ``jobs > 1``
    the loop gives each worker its own copy of the project so in-place mutation can't collide, then
    reassembles the outcomes in generation order (ADR-0003). Process isolation makes the pass/fail
    verdict of each mutant identical to a serial run, but only because the baseline ran in that same
    kind of copy first: a baseline run in the project's own directory would have passed for suites
    whose every worker is red, and a red suite is a kill. The *timeout* verdict stays identical
    because every worker gets the same budget a serial run would give, with the contention allowance
    in its constant and the confirmation pass behind it (see `_run_mutants_parallel`).
    Exception: under `jobs_auto`, a run whose sources all sit outside `project_dir` drops to serial
    in the project's own directory, and the baseline then runs there too
    (`_baseline_needs_isolation`).

    `jobs_auto` holds off starting a worker beyond the first while the system's already under
    load, checked live via the system load average (POSIX only; a no-op elsewhere) each time the
    parallel path is about to start another one (see `_load_average_allows_more_workers`). It never
    reduces `jobs` itself, only how eagerly the run reaches for it — the caller who passed an
    explicit `jobs=N` (rather than resolving ``--jobs auto``) always gets exactly N with no
    throttling, matching every prior release's behavior.

    If `progress` is given, it is called with the baseline notice, the pre-run plan
    (`_progress_plan`), then a rate-limited heartbeat (`_Progress.beat`) as mutants finish — never
    one line per mutant: that repeated the per-mutant timeout budget over and over for no reason,
    once the plan line had already said it. The CLI wires `progress` to stderr so a long or hanging
    run shows steady output instead of looking frozen; `None` runs silently. `jobs > 1` needs no
    special case here — the heartbeat only ever reports aggregate counts, which climb the same way
    whether one worker or several produced them.

    `coverage` turns on coverage analysis (docs/decisions/0017): after the baseline, `marker` marks
    a throwaway copy of the project, the suite runs once there, and a mutant whose spot no test
    reached gets `Verdict.NO_COVERAGE` without a run. `self_check` is how many of those are also
    run against the whole suite as a standing check (``None`` runs them all). Raises
    `CoverageRunFailed` when that cannot be trusted. See `_coverage_pass`.

    `journal`, when given, records each verdict as it lands, and supplies the verdicts an earlier
    run of the same sources already recorded, which are not run again. The baseline always runs.

    `saved` (``--load-baseline``) is a coverage map `measure` worked out for a run of the same
    project: with it, the marker run does not run, and what it would find is taken from the map
    instead (docs/decisions/0029). The unmutated suite still runs here, and must be green. Raises
    `SavedBaselineRefused` when that suite ran a different number of tests than the one the map was
    saved with, or the map was made under another mode or has no entry for one of this run's
    mutants.
    """
    if _runs_in_parallel(path, project_dir, jobs, jobs_auto):
        _project_relative(path, project_dir)  # refuse a source with no place in the copies, now
    budget, baseline = _baseline(
        project_dir,
        (path,),
        runner,
        timeout,
        progress,
        adapter,
        saved,
        isolated=_baseline_needs_isolation(project_dir, (path,), jobs, jobs_auto),
        allow_failing=allow_failing_tests,
    )
    if allow_failing_tests:
        _match_journal(journal, budget.known)
    mutants, plans = _coverage_plans(
        project_dir,
        {path: source},
        runner,
        adapter,
        catalog,
        coverage,
        marker,
        self_check,
        baseline.tests,
        progress,
        saved,
    )
    _budget_note(budget, plans, progress)
    _limit_memory(runner, baseline.peak_memory)
    clock = _Progress(emit=progress, style=progress_style)
    # One per run, not one per file: a set of test files confirmed while mutating one file is
    # still confirmed while mutating the next.
    trust = (
        _Trust(runner, journal) if plans is not None and isinstance(runner, FileSelecting) else None
    )
    result = _mutate_file(
        project_dir,
        path,
        source,
        runner,
        adapter,
        budget,
        catalog,
        progress,
        jobs,
        jobs_auto,
        clock,
        mutants=None if mutants is None else mutants[path],
        trust=trust,
        coverage=None if plans is None else plans.files[path],
        test_files=0 if plans is None else plans.test_files,
        order_dependent=0 if plans is None else plans.order_dependent,
        journal=journal,
    )
    clock.finish()
    return result


def _match_journal(journal: Journal | None, known: KnownTests | None) -> None:
    """Hold `journal` to the tests this baseline found (`Journal.match_baseline_tests`): none of
    either kind for a green one."""
    if journal is not None:
        journal.match_baseline_tests(
            () if known is None else known.failing,
            () if known is None else known.passing,
            {} if known is None else known.unnamed,
        )


def _baseline_needs_isolation(
    project_dir: str, paths: Iterable[str], jobs: int, jobs_auto: bool
) -> bool:
    """Whether the baseline has to run in an isolated copy instead of in the project directory.

    True exactly when some file's mutants will be evaluated in parallel, because the isolated copy
    is where those mutants run and a baseline measured anywhere else is a baseline for a different
    project (`_baseline_project` says what that cost).

    The one case that is not simply ``jobs > 1``: ``--jobs auto`` drops to serial, silently, for a
    source that sits outside `project_dir` (`_mutate_file`), and those mutants then run in the
    project's own directory — so an isolated baseline would refuse a run that works. An explicit
    ``--jobs N`` raises for such a source rather than downgrading, so it keeps the isolated
    baseline. Reading the condition off `_runs_in_parallel`, the same function `_mutate_file`
    and `run_paths` decide with, is what stops them from drifting into disagreement.

    A multi-file run where only *some* files downgrade gets the isolated baseline, and that
    direction is deliberate: a baseline stricter than one path needs stops the run with a message
    naming the reason, while a baseline laxer than another path needs hands back a 100% score for a
    run whose every worker was red.
    """
    return any(_runs_in_parallel(path, project_dir, jobs, jobs_auto) for path in paths)


def _runs_in_parallel(path: str, project_dir: str, jobs: int, jobs_auto: bool) -> bool:
    """Whether `path`'s mutants run in worker copies. ``--jobs auto`` runs a source outside
    `project_dir` serially instead; an explicit ``--jobs N`` refuses it (`_project_relative`)."""
    return jobs > 1 and not (jobs_auto and not _source_is_inside_project(path, project_dir))


#: Appended to every `BaselineFailed` raised from a baseline that ran in an isolated copy. Two
#: things make this baseline red where the project's own directory is green, and the message has
#: to name both: the copy leaves out every `.git` and any link it cannot follow
#: (`_left_out_of_copy`), and it carries none of the state the run keeps outside the project.
#: Without this, the user sees a suite that passes everywhere they try it and a tool that refuses to
#: run, with nothing linking the two.
#:
#: One note for all three failures rather than a tailored sentence each, which is why it is phrased
#: as a conditional ("if this suite is fine in..."). Three variants of one explanation is three
#: places for it to go stale.
_ISOLATED_BASELINE_NOTE = (
    " The baseline ran in an isolated copy of the project, which is what every --jobs worker gets: "
    "the project directory copied without any .git (folder or file) or any link that can't be "
    "followed, and none of the state the run keeps outside it. If this suite is fine in the "
    "project's own directory, then it reads .git, such a link, or something out there "
    "that no test in the run creates. Make the suite create "
    "what it reads, or pass --jobs 1, which runs the baseline and every mutant in the project's "
    "own directory."
)


@contextmanager
def _scratch_dir(prefix: str) -> Iterator[str]:
    """A temporary directory whose failed cleanup is a warning, never the end of the run: a run's
    results are worth more than its scratch space. Deleting fails while something still holds a
    file in it, such as a timed-out command's child, or antivirus on Windows.

    ``ignore_cleanup_errors=True`` alone does not keep that promise, so the cleanup is guarded
    here too. It still raises `OSError` when it cannot reset a permission, on every Python. And on
    Linux, before Python 3.12.16, a folder whose own removal is refused sends it into a loop that
    ends in `RecursionError` (CPython gh-157579). Ubuntu 24.04's own Python is 3.12.3."""
    scratch = tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    try:
        yield scratch.name
    finally:  # a failed run is when a leftover process is likeliest
        with suppress(OSError, RecursionError):
            scratch.cleanup()
        warn_if_left_behind(scratch.name)


def warn_if_left_behind(folder: str | Path) -> None:
    """Name `folder` on stderr if it is still there, even under ``--progress none``, since nothing
    else tells anyone. Never raises: it runs during cleanup, where an error would end the run."""
    try:
        there = Path(folder).exists()
    except OSError:  # e.g. a folder Windows is still deleting: say so rather than guess
        there = True
    if there:
        with suppress(OSError, ValueError):  # stderr gone or closed (ValueError)
            print(
                f"warning: could not delete the temporary folder {folder} (something may still "
                "be using it). Delete it once nothing is.",
                file=sys.stderr,
            )


#: What every copy of the project leaves behind. `.git` is nothing a test run reads, and on a real
#: project it can be the largest thing in the tree. Other dot-directories stay: Godot's `.godot`
#: holds the import cache a suite needs.
_COPY_IGNORE = shutil.ignore_patterns(".git")

#: The links this run has already warned about, so a run that copies the project several times names
#: each one once. `_run_baseline`, which every run goes through once, empties it.
_LINKS_NAMED: set[str] = set()


def _link_cannot_be_copied(path: str) -> bool:
    """Whether `path` is a link a copy cannot follow: one that leads nowhere (a missing target, or
    links that go round in a loop), or one back to a folder the copy is already inside, which has no
    bottom. A junction is Windows' folder link.

    Every folder on the way down is checked, not only the nearest: two folders that link to each
    other lead back only through both links."""
    return (os.path.islink(path) or os.path.isjunction(path)) and (
        not os.path.exists(path)
        or any(
            Path(os.path.realpath(above)).is_relative_to(os.path.realpath(path))
            for above in Path(path).parents
        )
    )


def _left_out_of_copy(folder: str, names: list[str]) -> set[str]:
    """`shutil.copytree`'s ``ignore``: the names in `folder` a copy of the project leaves out."""
    left_out = set(_COPY_IGNORE(folder, names))
    for name in sorted(set(names) - left_out):
        path = os.path.join(folder, name)
        if _link_cannot_be_copied(path):
            left_out.add(name)
            if path not in _LINKS_NAMED:
                _LINKS_NAMED.add(path)
                print(
                    f"warning: the copies of the project this run works in leave out {path}, a "
                    "link that leads nowhere or back to a folder it is in.",
                    file=sys.stderr,
                )
    return left_out


def _copy_project(project_dir: str | Path, dest: str | Path) -> None:
    """Copy the project to `dest` for a run that will not touch the original, leaving out `.git`
    and any link that cannot be followed, which would otherwise end the run.

    The one copy rule: the baseline copy, the marker-run copy and each worker's copy all come
    through here, so they hold the same files and cannot drift apart."""
    shutil.copytree(project_dir, dest, ignore=_left_out_of_copy)


@contextmanager
def _baseline_project(
    project_dir: str,
    adapter: Adapter,
    isolated: bool,
) -> Iterator[str]:
    """Yield the directory the baseline suite runs in: the project itself, or an isolated copy.

    The baseline's job is to prove the suite is green **in the conditions the mutants will run in**
    (FG-3.3), because a suite that is red for a reason unrelated to the mutant turns every mutant
    into a false KILL. Under ``--jobs N`` those conditions are an isolated copy of the project
    (`_run_mutants_parallel`), and an isolated copy is not the same place as the project directory:
    it holds everything inside the project and none of the state the run keeps outside it. For
    Godot that state is ``user://``.

    Measured on this machine, before this existed: one project, one unreferenced mutation target,
    and a suite that reads a file under ``user://`` that no test creates. ``--jobs 1`` scored 0.0%
    and listed both survivors. ``--jobs 4`` scored 100.0% with no survivors, exit code 0, and not a
    word of warning — the baseline passed in the project's directory while every worker's suite was
    red, and a red suite is a KILL. That is the same one-directional under-reporting that giving
    each worker its own ``user://`` was there to fix, reached through the baseline instead.

    Running the baseline here makes the two agree by construction rather than by a check that has to
    be remembered: there is one `_run_baseline`, and it runs wherever the mutants will.

    The copy is made by `_copy_project`, the same function the workers' copies go through, because
    this copy exists to be the same thing they get: a different one would be a baseline for a
    project no worker runs. It costs one copy per run, against the N per file the parallel path
    already pays.
    """
    if not isolated:
        yield project_dir
        return
    with _scratch_dir("gdmutant-baseline-") as tmp:
        copy = str(Path(tmp) / "project")
        _copy_project(project_dir, copy)
        # `mkdtemp` picked `tmp`, so this token is unique on the machine and cannot collide with a
        # concurrent gdmutant run's — the same way `_run_mutants_parallel` derives its workers'.
        token = f"{Path(tmp).name}-baseline"
        adapter.isolate_copy(copy, token)
        try:
            yield copy
        finally:
            # Released even when the baseline raised: the adapter put this outside the copy, and
            # nothing else can name it. `Adapter.release_copy` promises not to raise.
            adapter.release_copy(token)


def _baseline(
    project_dir: str,
    sources: tuple[str, ...],
    runner: Runner,
    timeout: float | None,
    progress: Callable[[str], None] | None,
    adapter: Adapter,
    saved: SavedBaseline | None,
    *,
    isolated: bool,
    allow_failing: bool,
) -> tuple[TimeBudget, Baseline]:
    """Run the unmutated suite, and return the run's per-mutant time budget and its `Baseline`.

    Shared by `run` and `run_paths`, so the one-file and many-file runs hold a loaded map to the
    same rule. With `saved` (``--load-baseline``) the suite still runs here, with every check
    `_run_baseline` makes, because a green suite on the machine that saved the map says nothing
    about this one: an addon, an import cache or an environment variable can differ, and a red
    suite here would score every mutant killed (FG-3.3). It must also run as many tests as the
    suite the map was made from, or the map does not describe this suite, and `SavedBaselineRefused`
    is raised. Only the marker run is skipped.
    """
    found = _run_baseline(
        project_dir,
        sources,
        runner,
        progress,
        adapter,
        isolated=isolated,
        allow_failing=allow_failing,
    )
    if saved is not None and saved.tests != found.tests:
        raise SavedBaselineRefused(
            f"the unmutated suite ran {found.tests} tests here, and {saved.tests} where the saved "
            "baseline was made, so its coverage map does not describe this suite. Check that both "
            "machines are set up the same way, then save it again with --save-baseline."
        )
    budget = _baseline_budget(found, found.wall, timeout)
    return replace(budget, known=found.known), found


def _prepare_runner(
    runner: Runner, project_dir: str, progress: Callable[[str], None] | None
) -> None:
    """Run the runner's one-time setup, if it has one. A runner with nothing to prepare simply isn't
    `Preparable`, so the engine stays language-neutral.

    Raises `BaselineFailed` if it fails: a runner that cannot even prepare is a setup error."""
    if not isinstance(runner, Preparable):
        return
    if progress is not None:
        # Name the wait. This step is a cold-checkout asset import for the Godot runners, which
        # on a real game runs for minutes with nothing on screen — the shape a first-time user
        # reads as a hung tool. The engine stays language-neutral by describing the *cost*, not
        # what the setup is.
        progress("preparing the project (one-time; on a fresh checkout this can take minutes)")
    try:
        runner.prepare(project_dir)
    except Exception as error:  # a runner that can't even prepare is a setup error
        raise BaselineFailed(f"could not prepare {project_dir!r}: {error}") from error


def _warn(warning: str | None) -> None:
    """Print `warning` to stderr, if there is one, even under --progress none."""
    if warning is not None:
        with suppress(OSError, ValueError):  # stderr gone or closed (ValueError)
            print(warning, file=sys.stderr)


def _warn_uncompiled(others: Sequence[str]) -> None:
    """Warn that `others`, files that are not being mutated, did not compile in the baseline.

    Not refused: a broken addon may be one nobody can fix. Printed even under --progress none."""
    if others:
        _warn(
            f"warning: in the unmutated project, these files did not compile: "
            f"{', '.join(others)}. The tests that load them did not run, so a mutant only "
            "they would catch is reported as surviving."
        )


def _run_baseline(
    project_dir: str,
    sources: tuple[str, ...],
    runner: Runner,
    progress: Callable[[str], None] | None,
    adapter: Adapter,
    *,
    isolated: bool,
    allow_failing: bool = False,
) -> Baseline:
    """Run the unmutated suite once, and return what it measured: the test count the coverage
    marker run must match, and the times the per-mutant budget is derived from (`_baseline_budget`).
    Raises `BaselineFailed` if the suite can't run or is red (FG-3.3), or if one of `sources`, the
    files to mutate, did not compile. Any other file that did not compile is only warned about.

    `isolated` runs the suite in an isolated copy of the project rather than in the project
    directory, because that is where the mutants will run — see `_baseline_project` for what the
    two differ in and `_baseline_needs_isolation` for when. `adapter` is what isolates it, so the
    engine never has to know what the isolation consists of (NF-3). The run is otherwise identical
    either way, deliberately: one baseline, one set of guards below, one message per failure."""
    # One-time setup (e.g. a Godot import scan) runs BEFORE the clock starts, so its cost never
    # inflates the baseline wall-clock that derives per-mutant timeouts and the ETA.
    _LINKS_NAMED.clear()
    _prepare_runner(runner, project_dir, progress)
    if isinstance(runner, MemoryLimited):
        runner.memory_limit = None  # a runner used before still has that run's
    if progress is not None:
        progress("running the unmutated (baseline) suite ...")
    # The note names the isolated copy in every failure below. Built once here so no branch can
    # forget it, and the message keeps naming `project_dir` rather than the throwaway copy's path:
    # the project is what the reader has to go and fix.
    where = _ISOLATED_BASELINE_NOTE if isolated else ""
    with _baseline_project(project_dir, adapter, isolated) as suite_dir:
        # Inside the context and after the copy, so copying the project never lands in the
        # wall-clock that derives every per-mutant timeout — the same rule `prepare` follows above.
        started = time.monotonic()
        baseline = _unmutated_run(runner, suite_dir, project_dir, where)
        baseline_secs = time.monotonic() - started
        runs = [baseline]
        if allow_failing:
            # A test may fail only sometimes, so a green first run proves too little (ADR-0032).
            if progress is not None:
                progress("running the unmutated (baseline) suite a second time ...")
            again = f" This was the second run that --allow-failing-tests makes.{where}"
            runs.append(_unmutated_run(runner, suite_dir, project_dir, again))
        # Relative: `suite_dir` may be a copy, gone once this block ends.
        uncompiled = list(
            dict.fromkeys(_relative_to(f, suite_dir) for run in runs for f in run.uncompiled)
        )
    known: KnownTests | None = None
    if any(run.failed for run in runs):
        if allow_failing:
            # Raises BaselineFailed when the red reports cannot be split per test (ADR-0032).
            known = _known_tests(runs, project_dir, where)
            # Named now, not only in the summary: a slow suite can take hours to get there.
            names = listed_files([" :: ".join(triple) for triple in sorted(known.failing)])
            _warn(f"left out, because they already fail ({len(known.failing)}): {names}.")
            _warn(mostly_left_out(len(known.failing), len(known.passing)))
            if known.unnamed:
                hooks = listed_files([" :: ".join(key) for key in sorted(known.unnamed)])
                _warn(
                    "these also report failures that name no test, maybe from a hook such as "
                    f"after_all(), and those are left out too: {hooks}."
                )
        else:
            detail = ""
            if baseline.detail:
                detail = f":\n{baseline.detail}"
            # "In its report", not "all": GdUnit4 stops at the first failing test unless told
            # not to.
            elif failing := listed_files(failed_names(baseline)):
                detail = f". Failing test files in its report: {failing}."
            raise RedBaseline(f"the unmutated test suite failed for {project_dir!r}{detail}{where}")
    mutated = {_relative_to(path, project_dir) for path in sources}
    if broken := [file for file in uncompiled if file in mutated]:
        # Else every mutant of these files would be scored invalid, and none of them tested.
        raise BaselineFailed(
            f"in the unmutated project {project_dir!r}, these files to mutate did not compile: "
            f"{', '.join(broken)}. Fix them, then run gdmutant again.{where}"
        )
    # A baseline that ran ZERO tests is not a green baseline — it is no baseline at all, and it is
    # the quietest way this tool can lie. `SuiteResult(0, 0, 0).failed` is False, so a suite nobody
    # ran reads exactly like a suite that passed, and then every single mutant comes back SURVIVED:
    # a whole report of false survivors with no error anywhere in the run. That is gdmutant's worst
    # failure mode, produced by a typo in a path.
    #
    # **This check lives here, in the engine, on purpose** — "the baseline ran no tests" is a
    # property of a baseline, not of a language or a framework, and it is reachable under ANY runner
    # whose test path or project is misconfigured. Before this, the only such check anywhere lived
    # in one adapter (`GutRunner`), which left the other two runners unguarded; the same guard
    # copied per adapter would drift apart the moment a fourth runner is added — the adapters do
    # still keep theirs, for the reason below. Language-neutrality (NF-3) is kept because this
    # check reads only `SuiteResult.tests` and names no framework.
    #
    # The adapters still keep their own zero-test guards, and that is not duplication: this one
    # states the *condition*, while an adapter can state the *cause and the cure* — GUT's `-gdir`
    # does not recurse, GdUnit4 prints "No test cases found" — which the engine must not know. An
    # adapter that raises first simply wins with the better message, and this stays the backstop for
    # every runner that has nothing framework-specific to say (the exit-code `CommandRunner`, and
    # any runner added later).
    if any(run.tests == 0 for run in runs):
        second = "" if baseline.tests == 0 else " This was the second run."
        raise BaselineFailed(
            f"the unmutated (baseline) test suite for {project_dir!r} reported 0 tests. Nothing "
            "ran, so nothing can be detected: every mutant would come back SURVIVED and the whole "
            "report would be false. This is a discovery or configuration problem, not a red suite: "
            "check that the runner is pointed at your tests (--tests, or --command for a "
            f"custom harness) and that the suite runs on its own.{second}{where}"
        )
    # The same lie by another road: tests that all skip themselves, as a suite does that needs a
    # window and finds itself headless, also report no failure. Only the baseline is judged: a
    # mutant's run may hold only the test files that reach it, and if those skip every test, no test
    # catches that mutant and it is a true survivor.
    if any(run.checked_nothing for run in runs):
        second = "" if baseline.checked_nothing else " This was the second run."
        raise BaselineFailed(
            f"every test in the unmutated (baseline) suite for {project_dir!r} was skipped. "
            "Nothing was checked, so every mutant would come back SURVIVED. Tests that need a "
            "window often skip themselves when there is none, so point gdmutant at tests that run "
            f"without one.{second}{where}"
        )
    _warn_uncompiled([file for file in uncompiled if file not in mutated])
    return Baseline(
        tests=baseline.tests,
        wall=baseline_secs,
        reported_time=baseline.reported_time,
        file_times=baseline.file_times,
        known=known,
        peak_memory=max(run.peak_memory for run in runs),
    )


def _unmutated_run(runner: Runner, suite_dir: str, project_dir: str, where: str) -> SuiteResult:
    """One run of the unmutated suite in `suite_dir`. Raises `BaselineFailed` if it hangs or
    cannot run; `where` ends the message."""
    try:
        return runner.run(suite_dir)
    except SuiteTimeout as error:
        # `--timeout` sets the runner's own limit, which is the one that was hit here.
        raise BaselineFailed(
            f"the unmutated suite for {project_dir!r} ran past its {error.seconds:g}s time "
            "limit. Raise --timeout (or the timeout key in .gdmutant.toml), which also sets "
            f"the limit for every mutant, then run gdmutant again.{where}"
        ) from error
    except Exception as error:  # a runner that can't run the unmutated suite is a setup error
        raise BaselineFailed(
            f"could not run the unmutated suite for {project_dir!r}: {error}{where}"
        ) from error


def _known_tests(runs: Sequence[SuiteResult], project_dir: str, where: str) -> KnownTests:
    """Split a red baseline's runs into failing and passing tests, or refuse it
    (docs/decisions/0032), checking in the ADR's order: unreadable per test, nothing failing by
    name, nothing passing. A test that failed in any run is failing, and one is passing only if it
    passed in every run. One skipped or missing in a run, and failing in none, is in neither."""
    if any(run.tests == 0 for run in runs):
        raise BaselineFailed(
            f"the unmutated test suite for {project_dir!r} failed, and one of its two runs "
            f"reported 0 tests.{where}"
        )
    if any(run.cases_unreadable for run in runs):
        raise BaselineFailed(
            f"the unmutated test suite for {project_dir!r} failed, and --allow-failing-tests "
            "cannot tell its tests apart: its report has a test with no file, suite or name, or "
            f"two tests with the same file, suite and name.{where}"
        )
    failed = [frozenset(t for t, outcome in run.cases if outcome == FAILING) for run in runs]
    passed = [frozenset(t for t, outcome in run.cases if outcome == PASSING) for run in runs]
    failing = frozenset().union(*failed)
    passing = passed[0].intersection(*passed[1:])
    # A red run that names no failing test failed in a way no list of tests can leave out.
    if any(run.failed and not names for run, names in zip(runs, failed, strict=True)):
        raise BaselineFailed(
            f"the unmutated test suite for {project_dir!r} failed, but no test in its report "
            f"failed, so --allow-failing-tests cannot name what to leave out.{where}"
        )
    if not passing:
        raise BaselineFailed(
            f"in the unmutated test suite for {project_dir!r} no test passed, so nothing could "
            f"catch a mutant even with --allow-failing-tests.{where}"
        )
    unnamed = {
        key: max(run.unnamed.get(key, 0) for run in runs) for run in runs for key in run.unnamed
    }
    return KnownTests(failing=failing, passing=passing, unnamed=unnamed)


@dataclass(frozen=True)
class Baseline:
    """What the unmutated baseline measured, which is everything a run needs from it.

    `wall` is its wall-clock, `reported_time` the test time its own report gave, and `file_times`
    that report's time per test file: the per-mutant time budget is worked out from these three.
    `tests` is how many tests it ran, which the coverage marker run must match, and so must a
    loaded map's. `peak_memory` is the most memory it used, in bytes, or 0 if nothing measured it.
    """

    tests: int
    wall: float
    reported_time: float
    file_times: Mapping[str, float]
    known: KnownTests | None
    peak_memory: int = 0


#: A mutant's memory limit: this many times what the unmutated suite used, and never less than the
#: floor (docs/decisions/0033). A limit that is too low scores a mutant that would have finished as
#: detected, so both numbers are generous.
_MEMORY_FACTOR: Final = 4
_MEMORY_FLOOR: Final = 2 << 30


def _limit_memory(runner: Runner, baseline_peak: int) -> None:
    """Give `runner` the memory limit every mutant runs under, if it can hold a run to one. Called
    after the marker run, which is not a mutant and has no limit."""
    if isinstance(runner, MemoryLimited):
        runner.memory_limit = max(_MEMORY_FLOOR, _MEMORY_FACTOR * baseline_peak)


class _Timed(Protocol):
    """What `_baseline_budget` reads: the `Baseline` the unmutated suite measured."""

    @property
    def reported_time(self) -> float: ...

    @property
    def file_times(self) -> Mapping[str, float]: ...


def _baseline_budget(baseline: _Timed, wall: float, timeout: float | None) -> TimeBudget:
    """The run's `TimeBudget`, read off the baseline that just finished.

    This is the whole measurement the budget rests on, and it costs nothing extra: the baseline had
    to run anyway, and its report already says how long its tests took. What is left of the
    wall-clock after that is the framework's startup and the engine's boot, per project and per
    framework, measured rather than guessed at.

    `net` is clamped to the wall-clock and `overhead` floored at zero, because a framework may
    report more test time than the run took (tests that overlap), and a negative fixed cost is not
    a thing. Both keep the arithmetic on numbers that mean something.
    """
    reported = baseline.reported_time
    net = min(reported, wall)
    if timeout is not None:
        # The user's number sets every budget, but the per-file times still describe the baseline
        # and the slowest-files report reads them. `fixed` is checked before any of these.
        return TimeBudget(fixed=timeout, per_file=baseline.file_times)
    return TimeBudget(
        net=net,
        overhead=max(0.0, wall - net),
        per_file=baseline.file_times,
        # A report that named no durations is indistinguishable from one that named zero, and both
        # mean the same thing: nothing here says how much of the baseline was tests. So the
        # decomposition is switched off rather than applied to a zero it invented, and the whole
        # wall-clock is multiplied exactly as it was before any of this existed.
        measured=reported > 0.0,
    )


@dataclass(frozen=True)
class MutantPlan:
    """What coverage analysis decided for one mutant.

    `files` is the test files it runs, or ``None`` for the whole suite, which is what every mutant
    does with selection off and what a mutant whose spot has no trustworthy file set does with it
    on. `no_coverage` means no test reaches its spot, so it needs no run at all. `self_check` means
    run it against the whole suite anyway and check that the answer matches, which is why a sampled
    no-coverage mutant carries ``files=None``: it is about to run everything like any other mutant.
    """

    files: tuple[str, ...] | None = None
    no_coverage: bool = False
    self_check: bool = False


#: What a mutant with nothing decided about it does: the whole suite, unchecked. It is the plan for
#: every mutant with coverage analysis off, and for any index a file's plans do not mention.
WHOLE_SUITE = MutantPlan()


@dataclass(frozen=True)
class _FileCoverage:
    """Coverage analysis's decisions for one file's mutants, by index into its mutant list.

    Only indexes that differ from `WHOLE_SUITE` are held, so an ordinary mutant costs nothing.
    `unknown` is `MutationRun.coverage_unknown`, the same for every file of a run.
    """

    plans: Mapping[int, MutantPlan]
    unknown: str = ""

    def plan(self, index: int) -> MutantPlan:
        """What to do with the mutant at `index`."""
        return self.plans.get(index, WHOLE_SUITE)

    @property
    def skip(self) -> frozenset[int]:
        """The mutants decided without any run at all: no test reaches them, and the self-check did
        not pick them. A sampled one is deliberately absent, because it does run."""
        return frozenset(
            index for index, plan in self.plans.items() if plan.no_coverage and not plan.self_check
        )


def _budget_note(
    budget: TimeBudget,
    plans: _RunCoverage | None,
    progress: Callable[[str], None] | None,
) -> None:
    """Say so when per-file time budgets cannot be used, and say nothing when they can.

    Selection hands a mutant a list of test files, and the budget looks each one up among the
    durations the baseline's report gave. Those two lists are produced by different halves of a
    framework — the recorder reads the "a test file started" event, the report comes from the
    reporter — and nothing makes them spell a file the same way. When they do not, every selected
    mutant quietly falls back to the whole suite's time. That is sound, and it is invisible: the
    run is exactly as correct and the saving simply never happens.

    Invisible is the problem. A capability that silently does nothing is the shape this project
    keeps finding (AGENTS.md's first recurring bug), so it is stated once instead. Both halves are
    named because the two causes have different cures: a report with no durations at all, and a
    report whose durations are filed under names no selection asks for.

    Called by `run` and `run_paths` alike, from one place, so the single-file and many-file runs
    cannot end up saying different things about the same run.
    """
    if progress is None or plans is None or budget.fixed is not None:
        # An explicit --timeout is the user's own number and is used for every mutant whatever the
        # report said, so neither half of this has anything to report. Saying the report gave no
        # durations would be true and misleading at once: it is not what set the budget.
        return
    if not budget.measured:
        progress(
            "budget: the baseline's report did not say how long its tests took, so the whole "
            "baseline wall-clock sets each mutant's time budget rather than the test time alone."
        )
        return
    wanted = {
        name
        for file_plans in plans.files.values()
        for plan in file_plans.plans.values()
        if plan.files is not None
        for name in plan.files
    }
    unknown = wanted - set(budget.per_file)
    if unknown:
        progress(
            f"budget: {len(unknown)} of the {len(wanted)} test files selection chose are named "
            "differently in the baseline's report, so a selected mutant is budgeted for the whole "
            "suite's test time rather than its own files'. Verdicts are unaffected."
        )


def _coverage_plans(
    project_dir: str,
    sources: dict[str, str],
    runner: Runner,
    adapter: Adapter,
    catalog: tuple[Operator, ...],
    coverage: CoverageAnalysis,
    marker: Marker | None,
    self_check: int | None,
    baseline_tests: int,
    progress: Callable[[str], None] | None,
    saved: SavedBaseline | None = None,
) -> tuple[dict[str, list[Mutant]] | None, _RunCoverage | None]:
    """With coverage analysis on, every file's mutants and the run's `_RunCoverage`. With it off,
    ``(None, None)``, and the run is exactly what it always was.

    Shared by `run` and `run_paths`, so the one-file and many-file runs cannot differ in what they
    check. The mutants are generated here, once, before any runs, because the marker run needs all
    of them up front, and they are handed on so no file's mutants are generated twice.

    With `saved` (``--load-baseline``), what the marker run would find is read from its coverage
    map instead, and no marker run happens. Either way the self-check sample is taken here, over
    this run's own mutants, so a slice that loaded the map samples exactly what one that ran the
    marker run itself would.
    """
    if coverage is CoverageAnalysis.OFF:
        return None, None
    _coverage_refusals(runner, marker, coverage, saved)
    mutants = {
        path: adapter.generate_mutants(path, source, catalog) for path, source in sources.items()
    }
    files = {path: (sources[path], mutants[path]) for path in sources}
    rel, classified = _classification(
        project_dir, files, runner, marker, coverage, baseline_tests, progress, saved
    )
    return mutants, _plans(files, rel, classified, self_check, progress)


def _coverage_refusals(
    runner: Runner, marker: Marker | None, coverage: CoverageAnalysis, saved: SavedBaseline | None
) -> None:
    """Refuse coverage analysis this run cannot do, before any mutant is generated.

    The same for a marker run and a saved map, except that a saved map needs no marker: a run that
    cannot select is refused whether or not the map it would select from was saved elsewhere."""
    if saved is None and (marker is None or not isinstance(runner, MarkerRunnable)):
        # Both are wiring, not user input, so this is not expected to happen. It is still loud:
        # quietly running without markers would report no "no coverage" mutants and look fine.
        raise CoverageRunFailed(
            "coverage analysis needs a language adapter that can place markers and a runner that "
            "can run them, and this run has "
            + ("neither" if marker is None and not isinstance(runner, MarkerRunnable) else "one")
            + ". Turn coverage analysis off (--coverage-analysis off)."
        )
    if coverage is CoverageAnalysis.PER_FILE and not isinstance(runner, FileSelecting):
        # The CLI refuses this before a run starts, for the one runner that cannot select. This is
        # the backstop for a caller that built the runner itself: a quiet downgrade to whole-suite
        # runs would report the same verdicts at the same speed as before and say nothing.
        raise CoverageRunFailed(
            "--coverage-analysis per-file needs a runner that can run a named list of test files, "
            "and this one cannot. Use --coverage-analysis all for the no coverage verdict, or off."
        )


def _classification(
    project_dir: str,
    files: dict[str, tuple[str, list[Mutant]]],
    runner: Runner,
    marker: Marker | None,
    coverage: CoverageAnalysis,
    baseline_tests: int,
    progress: Callable[[str], None] | None,
    saved: SavedBaseline | None,
) -> tuple[dict[str, str], _Classified]:
    """Each file's path relative to the project, and what coverage analysis found for every one of
    `files`' mutants: from a marker run, or from `saved`'s coverage map when it is given. With no
    mutant in `files` and no `saved`, nothing, and no marker run. `_coverage_refusals` must have
    passed first."""
    rel = {
        path: _project_relative(
            path,
            project_dir,
            why="coverage analysis cannot mark it in a copy of the project",
            fix="turn coverage analysis off (--coverage-analysis off)",
        )
        for path in files
    }
    if saved is not None:
        classified = _saved_classification(project_dir, files, saved, coverage)
        if progress is not None:
            progress("using the saved coverage map, so the marker run does not run again ...")
            _say_failing(classified, progress)
        return rel, classified
    if not any(mutants for _, mutants in files.values()):
        # With no mutant there is no marker to place and nothing to say about any, so this ends
        # as the same run with coverage analysis off would.
        if progress is not None:
            progress("coverage: there are no mutants, so the marker run does not run ...")
        return rel, _whole_suite(files, failing=None)
    assert marker is not None and isinstance(runner, MarkerRunnable)  # `_coverage_refusals`
    classified = _coverage_pass(
        project_dir,
        rel,
        files,
        runner,
        marker,
        baseline_tests,
        progress,
        per_file=coverage is CoverageAnalysis.PER_FILE,
    )
    if progress is not None:
        _say_failing(classified, progress)
    return rel, classified


def _say_failing(classified: _Classified, progress: Callable[[str], None]) -> None:
    """Say what tests that failed only in the marker run cost this run, when any did."""
    if classified.failing is None:
        return
    where = (
        f"in {listed_files(classified.failing)}"
        if classified.failing
        else "in files the runner did not name"
    )
    cost = (
        "Every mutant runs those files too"
        if classified.selecting
        else "Every mutant runs the whole suite"
    )
    progress(
        f"coverage: tests that pass without markers failed in the marker run, {where}. A failing "
        "test may stop before code it reaches, so gdmutant cannot tell which code no test "
        f"reaches. {cost}, and none is reported as no coverage."
    )


def _saved_classification(
    project_dir: str,
    files: dict[str, tuple[str, list[Mutant]]],
    saved: SavedBaseline,
    coverage: CoverageAnalysis,
) -> _Classified:
    """What `saved`'s coverage map says about each of `files`' mutants, as a `_Classified`.

    Refused (`SavedBaselineRefused`) when the map was made under another coverage mode, or holds no
    entry for one of these mutants. Neither may quietly read as "run the whole suite": that would
    look exactly like a run that worked."""
    found = saved.coverage
    if found is None or found.mode != coverage.value:
        raise SavedBaselineRefused(
            "the saved baseline was made with --coverage-analysis "
            f"{'off' if found is None else found.mode}, and this run asks for {coverage.value}. "
            "Save it again with the same setting."
        )
    entries: dict[str, list[MutantCoverage]] = {
        path: [found.find(project_dir, mutant) for mutant in mutants]
        for path, (_, mutants) in files.items()
    }
    return _Classified(
        spots={path: tuple(entry.spot for entry in found_) for path, found_ in entries.items()},
        missed={
            path: frozenset(index for index, entry in enumerate(found_) if not entry.reached)
            for path, found_ in entries.items()
        },
        selected={
            path: {
                index: entry.files
                for index, entry in enumerate(found_)
                if found.selecting and entry.reached and entry.files is not None
            }
            for path, found_ in entries.items()
        },
        selecting=found.selecting,
        test_files=found.test_files,
        order_dependent=found.order_dependent,
        failing=found.failing,
    )


#: How a message names the pass that went wrong. There is nothing to name when only one pass runs
#: (``--coverage-analysis all``), so it says nothing then, and names it when there are two to tell
#: apart. The strings carry their own leading space, so a message is written the same way either
#: way rather than growing a branch for the blank case.
_ONE_PASS = ""
_FORWARD = " (forward pass)"
_REVERSE = " (reverse pass)"


def _marker_pass(
    hits_path: Path,
    run: Callable[[], SuiteResult],
    which: str,
) -> tuple[SuiteResult, Hits | HitsUnreadable]:
    """One pass of the suite on the marked copy, and what the recorder wrote.

    The hits file is deleted first, so whatever is read back was written by this pass and not left
    over by the one before it. That is the same freshness rule the JUnit runners use for their
    reports, and here it is what keeps the forward pass's map from being read a second time as the
    reverse pass's.
    """
    hits_path.unlink(missing_ok=True)
    try:
        # The baseline's budget, not a mutant's: this is the same whole suite, and markers in a
        # hot loop can make it several times slower than the baseline that derived that budget.
        result = run()
    except SuiteTimeout as error:
        # The runner's own limit, the one `--timeout` sets, and the one the baseline ran under.
        raise CoverageRunFailed(
            f"the coverage marker run{which} ran past its {error.seconds:g}s time limit. "
            "Raise --timeout (or the timeout key in .gdmutant.toml), which also sets the limit "
            "for every mutant, or turn coverage analysis off (--coverage-analysis off) to run "
            "without it."
        ) from error
    except Exception as error:
        raise CoverageRunFailed(
            f"the coverage marker run could not run the suite{which}: {error}\n"
            "Turn coverage analysis off (--coverage-analysis off) to run without it."
        ) from error
    try:
        return result, read_hits(hits_path)
    except HitsUnreadable as unreadable:
        return result, unreadable


def _require_clean(problems: Sequence[str], which: str) -> None:
    """Stop the run unless `problems` is empty, listing every rule that failed."""
    if not problems:
        return
    listed = "\n".join(f"  - {problem}" for problem in problems)
    raise CoverageRunFailed(
        f"the coverage marker run was not clean{which}, so gdmutant cannot tell which code no "
        f"test reaches:\n{listed}\n"
        "Turn coverage analysis off (--coverage-analysis off) to run without it."
    )


def _only_tests_failed(result: SuiteResult, problems: Sequence[str]) -> bool:
    """Whether failing tests are all that is wrong with a marker pass, given its `problems`."""
    return result.failed and len(problems) == 1


@dataclass(frozen=True)
class _RunCoverage:
    """Coverage analysis's decisions for a whole run.

    `files` is one `_FileCoverage` per source file being mutated. `test_files` is how many test
    files the suite has, and `order_dependent` how many marked spots the two passes disagreed
    about; both are facts about the run that the summary reports.
    """

    files: dict[str, _FileCoverage]
    test_files: int = 0
    order_dependent: int = 0


@dataclass(frozen=True)
class _Classified:
    """What coverage analysis found for every mutant of a run, before any is sampled.

    Keyed by source path, then by index into that file's mutants: `spots` is the marker spot of
    each (``None`` when none could be placed), `missed` the mutants no test reaches, and `selected`
    the test files that reach a mutant, for each mutant whose files can be trusted. `selecting` is
    whether a per-file map was built at all, `test_files` how many test files the suite has, and
    `order_dependent` the spots the two marker passes disagreed about. Without a per-file map those
    two are 0 and empty. `failing` is ``None`` unless tests failed in the forward marker pass and
    the run went on. Then it names their files, or is empty when the runner named none, and no
    mutant is missed. Every field is given each time, so neither source can leave one out.

    One shape for both sources of the answer, a marker run (`_coverage_pass`) and a saved map
    (`_saved_classification`), so everything after it (`_plans`) cannot tell them apart.
    """

    spots: dict[str, tuple[int | None, ...]]
    missed: dict[str, frozenset[int]]
    selected: dict[str, dict[int, tuple[str, ...]]]
    selecting: bool
    test_files: int
    order_dependent: frozenset[int]
    failing: tuple[str, ...] | None


def _reverse_pass(
    copy: Path,
    hits_path: Path,
    runner: FileSelecting,
    forward: Hits,
    baseline_tests: int,
    progress: Callable[[str], None] | None,
    failing: tuple[str, ...] | None,
) -> tuple[Hits, bool]:
    """The second marker pass, the same files in the opposite order, and whether to select with it.

    The hits count even when selection stops: a spot this pass reached is a spot some test reaches,
    whatever else went wrong, so no mutant there may read "no coverage".

    Two things come out of running the suite backwards. Deferred work that fires after the test
    file that started it has ended is credited to whichever file is running then, and reversing the
    order makes that a *different* file, so the spot's two file sets cannot match and `build_map`
    flags it. And a suite whose files only pass in one order says so by failing here.

    That failure is not an error. It means selection is unsound for this project, not that the run
    is broken, so it answers ``False``: the caller still reports "no coverage" where neither pass
    reached, and runs every other mutant against the whole suite as before.
    Everything else a marker pass can get wrong is still an error, exactly as in the forward pass.

    `failing` is the test files that failed in the forward pass, or ``None`` when it was clean. When
    given, this pass must fail the same files. Any other set means the failure depends on the order
    the files run in, so the answer is ``False`` too, and the caller keeps no "no coverage" verdict.

    One more thing only this pass can check: that the runner ran the files it was given, and only
    those, in the order it was given them. That is also answered with ``False``, for the same
    reason.
    """
    if progress is not None:
        progress("running the suite once more, files in reverse order ...")
    asked = tuple(reversed(forward.files))
    result, hits = _marker_pass(
        hits_path,
        lambda: runner.run_markers_files(str(copy), asked),
        _REVERSE,
    )
    if failing is None and result.failed and not isinstance(hits, HitsUnreadable):
        # Checked before the general rules, so the one failure with a way forward is not reported
        # as the generic "not every test passed". A lost hits file still stops the run below.
        failed = listed_files(failed_names(result))
        named = f" ({failed})" if failed else ""
        if progress is not None:
            progress(
                f"coverage: {result.failures + result.errors} tests failed when the same files "
                f"ran in the opposite order{named}, so this suite depends on the order its files "
                "run in. Running only some of them could change a verdict, so gdmutant will not "
                "select tests for this run. It still reports the mutants no test reaches."
            )
        return hits, False
    problems = [
        *clean_run_problems(result, baseline_tests, hits),
        *(
            [*lost_hits_problems(hits), *window_problems(hits, result)]
            if not isinstance(hits, HitsUnreadable)
            else []
        ),
    ]
    if not (failing is not None and _only_tests_failed(result, problems)):
        _require_clean(problems, _REVERSE)
    assert not isinstance(hits, HitsUnreadable)  # one of `problems`, so it raised
    if failing is not None and runnable_failed_files(result, hits) != failing:
        if progress is not None:
            now = listed_files(failed_names(result))
            if not now:
                now = "files the runner did not name" if result.failed else "no file"
            progress(
                f"coverage: tests failed in {listed_files(failing)} in the first marker run, and "
                f"in {now} when the same files ran in the opposite order. The failures depend on "
                "the order the files run in, so gdmutant will not select tests for this run."
            )
        return hits, False
    if hits.files != asked:
        # The reverse pass is the one place gdmutant can tell whether a runner really runs the test
        # files it is given, and only those, because it is the one pass whose expected answer is
        # known: the forward pass's files, backwards. A runner that ran something else would run
        # everything for every mutant too, which costs no verdict but makes every saving this run
        # reports a fiction. So say so and stop selecting, rather than report a saving that did not
        # happen. Found on a real project whose test framework reads a config file naming its test
        # directories, which it adds to whatever it is told on the command line.
        if progress is not None:
            kept = "It still reports the mutants no test reaches. " if failing is None else ""
            progress(
                f"coverage: the runner was asked for {len(asked)} test files in a set order and "
                f"ran {len(hits.files)} in another, so it does not run only the test files it is "
                "given. Running fewer tests for a mutant would change nothing, so gdmutant will "
                f"not select tests for this run. {kept}"
                "A test framework that reads its own configuration file is the usual cause: check "
                "whether it names test directories of its own there."
            )
        return hits, False
    return hits, True


def _coverage_pass(
    project_dir: str,
    rel: dict[str, str],
    files: dict[str, tuple[str, list[Mutant]]],
    runner: MarkerRunnable,
    marker: Marker,
    baseline_tests: int,
    progress: Callable[[str], None] | None,
    per_file: bool,
) -> _Classified:
    """The marker run: mark a throwaway copy, run the suite there, and say what it found about each
    mutant. `rel` names each file the way the copy holds it.

    With `per_file` off this is step 2 of docs/decisions/0017: one forward pass, and a mutant whose
    spot no test reached gets `Verdict.NO_COVERAGE`. With it on, a second pass runs the same files
    backwards and the two together say which test files reach each spot, so every other mutant runs
    only those (step 3).

    Stops the run with `CoverageRunFailed` unless every clean-run rule holds
    (`engine.coverage.clean_run_problems`, plus `engine.coverage.window_problems` when selecting),
    listing each one that failed. One exception: when failing tests are the only problem, the run
    goes on, because each file that failed is then run for every mutant as if it reached every spot.
    That needs the failing files' names, so with `per_file` a failure the report puts in no file
    still stops the run. With `per_file` off every mutant runs the whole suite, which needs no name.
    Either way no mutant is missed.

    When no mutant could take a marker, the suite does not run on the copy, and every mutant runs
    the whole suite. When a clean run records no hit, every mutant runs the whole suite too: no test
    reaching the marked lines and a recorder that never ran look the same, and running everything
    gives the right verdict in both cases. The copy is deleted before this returns unless something
    still holds a file in it (`_scratch_dir`), and the project itself is never touched.
    """
    forward_label = _FORWARD if per_file else _ONE_PASS
    if progress is not None:
        progress("running the suite once with coverage markers ...")
    with _scratch_dir("gdmutant-markers-") as tmp:
        copy = Path(tmp) / "project"
        _copy_project(project_dir, copy)
        try:
            marked = marker.mark(str(copy), {rel[p]: files[p] for p in files})
            if per_file:
                # The adapter owns the recorder; the runner owns how its framework announces that a
                # test file started. Installing the hook here, once the copy is marked, is what
                # keeps those two halves from having to know about each other.
                assert isinstance(runner, FileSelecting)  # checked in `_coverage_refusals`
                runner.install_windows(str(copy), marked.recorder_dir)
        except Exception as error:
            raise CoverageRunFailed(
                f"could not prepare the marked copy for coverage analysis: {error}\n"
                "Turn coverage analysis off (--coverage-analysis off) to run without it."
            ) from error
        if all(spot is None for spots in marked.placements.values() for spot in spots):
            # No marker was placed, so the marked files are the originals and the recorder can
            # never fire. Every mutant has no spot, so every one runs the whole suite, exactly as
            # with coverage analysis off.
            if progress is not None:
                progress(
                    "coverage: no mutant could take a marker, so the suite does not run with "
                    "markers after all, and every mutant runs the whole suite ..."
                )
            return _whole_suite(files, failing=None)
        hits_path = Path(marked.hits_path)
        result, hits = _marker_pass(hits_path, lambda: runner.run_markers(str(copy)), forward_label)
        problems = [
            *clean_run_problems(result, baseline_tests, hits),
            *(
                window_problems(hits, result)
                if per_file and not isinstance(hits, HitsUnreadable)
                else []
            ),
        ]
        failing: tuple[str, ...] | None = None
        if not isinstance(hits, HitsUnreadable) and _only_tests_failed(result, problems):
            failing = runnable_failed_files(result, hits) if per_file else failed_names(result)
        if failing is None:
            _require_clean(problems, forward_label)
        assert not isinstance(hits, HitsUnreadable)  # one of `problems`, so it raised
        if not hits.spots:
            # Dropping the spots, not keeping them as missed, is what makes this safe: no verdict
            # rests on a marker run that cannot show its recorder worked.
            if progress is not None:
                progress(
                    "coverage: no test reached any marked line, so gdmutant cannot tell a line no "
                    "test reaches from a recorder that did not run. Every mutant runs the whole "
                    "suite, as with --coverage-analysis off, and none is reported as no "
                    "coverage ..."
                )
            return _whole_suite(files, failing)
        reached = hits.spots
        coverage_map = None
        if per_file:
            assert isinstance(runner, FileSelecting)  # checked in `_coverage_refusals`
            reverse, select = _reverse_pass(
                copy, hits_path, runner, hits, baseline_tests, progress, failing
            )
            reached |= reverse.spots
            if select:
                coverage_map = build_map(hits, reverse)
    ran = frozenset(suite.file for suite in result.suites if suite.tests)
    idle = frozenset(suite.file for suite in result.suites) - ran
    return _classify(files, rel, reached, marked.placements, coverage_map, failing, idle)


def _whole_suite(
    files: dict[str, tuple[str, list[Mutant]]], failing: tuple[str, ...] | None
) -> _Classified:
    """A `_Classified` that claims nothing about any mutant, so each one runs the whole suite.
    `failing` is `_Classified.failing`."""
    return _Classified(
        spots={path: (None,) * len(mutants) for path, (_, mutants) in files.items()},
        missed=dict.fromkeys(files, frozenset()),
        selected={path: {} for path in files},
        selecting=False,
        test_files=0,
        order_dependent=frozenset(),
        failing=failing,
    )


def _classify(
    files: dict[str, tuple[str, list[Mutant]]],
    rel: dict[str, str],
    reached: frozenset[int],
    placements: Mapping[str, tuple[int | None, ...]],
    coverage_map: CoverageMap | None,
    failing: tuple[str, ...] | None,
    idle: frozenset[str],
) -> _Classified:
    """Turn the marker run's map into a `_Classified`.

    A mutant whose spot no pass reached is missed. A mutant whose spot has a trustworthy set of
    test files is selected, with those files. Every other mutant runs the whole suite, which is
    also the entire answer when `coverage_map` is ``None`` (selection off, or refused).

    With `failing` files, each of them counts as reaching every spot, so no mutant is missed. One no
    pass reached is selected with the failing files alone, or runs the whole suite without a map.

    `idle` files are test files that ran no test, such as a script that skips itself. A run of those
    alone looks like one whose tests failed to load, so a mutant only they reach runs the whole
    suite.
    """
    missed = {
        path: uncovered(placements[rel[path]], reached) if failing is None else frozenset()
        for path in files
    }
    selected: dict[str, dict[int, tuple[str, ...]]] = {path: {} for path in files}
    if coverage_map is not None:
        for path, (_, mutants) in files.items():
            spots = placements[rel[path]]
            for index in range(len(mutants)):
                if index in missed[path]:
                    continue
                spot = spots[index]
                reaching = coverage_map.select(spot)
                if failing is not None and spot is not None and spot not in coverage_map.files:
                    reaching = frozenset()
                if reaching is not None:
                    chosen = reaching.union(failing or ())
                    if not chosen <= idle:
                        selected[path][index] = tuple(sorted(chosen))
    return _Classified(
        spots={path: tuple(placements[rel[path]]) for path in files},
        missed=missed,
        selected=selected,
        selecting=coverage_map is not None,
        test_files=len(coverage_map.test_files) if coverage_map is not None else 0,
        order_dependent=coverage_map.order_dependent if coverage_map is not None else frozenset(),
        failing=failing,
    )


def _plans(
    files: dict[str, tuple[str, list[Mutant]]],
    rel: dict[str, str],
    classified: _Classified,
    self_check: int | None,
    progress: Callable[[str], None] | None,
) -> _RunCoverage:
    """Turn what coverage analysis found into one `MutantPlan` per mutant that needs one.

    Three kinds of mutant come out of this, and the order they are decided in matters. A mutant
    whose spot no pass reached is "no coverage" and runs nothing. A mutant whose spot has a
    trustworthy set of test files runs only those. Every other mutant runs the whole suite.

    The self-check samples both of the first two kinds, by the same stable hash, so the same
    project re-checks the same mutants every run. Each sample keeps at least one mutant whenever
    there is one to keep, because a check that quietly compared nothing is the failure it exists to
    prevent.

    The order-dependent count is of this run's own spots, so a ``--shard`` slice that loaded a map
    made for the whole run counts what one that ran its own marker run would.
    """
    missed = classified.missed
    selected = classified.selected
    uncovered_candidates = [
        (rel[path], index, files[path][1][index])
        for path in files
        for index in sorted(missed[path])
        if files[path][1][index].ignore_reason is None
    ]
    selected_candidates = [
        (rel[path], index, files[path][1][index])
        for path in files
        for index in sorted(selected[path])
        if files[path][1][index].ignore_reason is None
    ]
    uncovered_sample = self_check_sample(uncovered_candidates, self_check)
    selected_sample = self_check_sample(selected_candidates, self_check)
    own_spots = {spot for path in files for spot in classified.spots[path] if spot is not None}
    unknown = ""
    if classified.failing is not None:
        unknown = "tests failed in the marker run"
    elif not own_spots and any(mutants for _, mutants in files.values()):
        # No test reached a marker, or none of these mutants could take one. A saved map can't tell
        # those apart, so the reason has to hold for both.
        unknown = "no marker recorded a hit for any of these mutants"
    plans: dict[str, _FileCoverage] = {}
    for path in files:
        one: dict[int, MutantPlan] = {}
        for index in missed[path]:
            one[index] = MutantPlan(
                no_coverage=True, self_check=(rel[path], index) in uncovered_sample
            )
        for index, chosen in selected[path].items():
            one[index] = MutantPlan(files=chosen, self_check=(rel[path], index) in selected_sample)
        plans[path] = _FileCoverage(plans=one, unknown=unknown)
    order_dependent = len(classified.order_dependent & own_spots)
    # With failing files and no map, `_say_failing` has already said all there is.
    if progress is not None and (classified.selecting or classified.failing is None):
        total = sum(len(mutants) for _, mutants in files.values())
        checked = len(uncovered_sample) + len(selected_sample)
        lines = [
            f"coverage: {len(uncovered_candidates)} of {total} mutants sit where no test reaches, "
            "so they need no run."
        ]
        also = ""
        if classified.failing is not None:
            lines = [f"coverage: of {total} mutants,"]
            also = " and the ones that failed"
        if classified.selecting:
            everything = total - len(uncovered_candidates) - len(selected_candidates)
            lines.append(
                f"{len(selected_candidates)} run only the test files that reach them{also}, out of "
                f"{classified.test_files}, and {everything} run the whole suite "
                f"({order_dependent} marked lines were reached differently in "
                "the two passes)."
            )
        lines.append(f"The self-check runs {checked} of them against the whole suite anyway.")
        progress(" ".join(lines))
    return _RunCoverage(
        files=plans,
        test_files=classified.test_files,
        order_dependent=order_dependent,
    )


def _mutate_file(
    project_dir: str,
    path: str,
    source: str,
    runner: Runner,
    adapter: Adapter,
    budget: TimeBudget,
    catalog: tuple[Operator, ...],
    progress: Callable[[str], None] | None,
    jobs: int,
    jobs_auto: bool,
    clock: _Progress,
    *,
    is_last_file: bool = True,
    mutants: list[Mutant] | None,
    coverage: _FileCoverage | None,
    trust: _Trust | None,
    test_files: int,
    order_dependent: int,
    journal: Journal | None = None,
) -> MutationRun:
    """Generate and run every mutant for a single file (the baseline is assumed already green). The
    file at `path` must hold `source`; it is restored before returning. `jobs > 1` evaluates mutants
    concurrently on per-worker project copies, then reassembles them in generation order.

    `is_last_file` (default `True`, since `run()`'s single-file caller has nothing after it) gates
    the forced end-of-file heartbeat: `run_paths` passes `False` for every file but the last, since
    that beat's job is proving the file reached n/n before the *next* file's plan line, and reaching
    the whole run's actual end is `_Progress.finish`'s job — a forced beat immediately followed by
    `finish` on the same numbers is pure restatement, not a second fact.

    `--jobs auto` (`jobs_auto`) picks its own worker count, so it must not hand a user an error an
    explicit `--jobs N` never would have: a source outside `--project` can't be parallelized at all
    (`SourceOutsideProject`), a legitimate and documented layout (`--project ../my-project`, this
    engine's own README). An auto run downgrades to serial for that file instead — silently, before
    the pre-run line below is even printed, so what's announced and what actually runs never
    disagree. An explicit `--jobs N>1` still raises exactly as before: the user asked for isolation
    by name, so gdmutant tells them it can't deliver it rather than quietly doing less.

    `mutants`, when given, are this file's mutants, already generated (coverage analysis generates
    them all before the marker run). `coverage` is that analysis's plan for this file: a mutant no
    test reaches gets `Verdict.NO_COVERAGE` without a run, unless the self-check sampled it, in
    which case it runs against the whole suite like any other mutant and must survive there
    (`_self_check`); a mutant with a set of test files runs only those (`_evaluate`). `trust` is
    what confirms such a mutant's kill, and belongs to the whole run rather than to one file, so
    a set of test files is confirmed once however many of the run's files send mutants to it.
    """
    setup = _file_setup(path, source, adapter, catalog, mutants, coverage, journal)
    clock.begin_file(setup.to_run)
    if not _runs_in_parallel(path, project_dir, jobs, jobs_auto):
        jobs = 1
    if progress is not None:
        progress(
            _progress_plan(setup.valid, len(setup.mutants), jobs, setup.skipped, len(setup.resumed))
        )
    if jobs > 1 and setup.mutants:
        outcomes = _run_mutants_parallel(
            project_dir, path, source, runner, adapter, setup, budget, jobs, jobs_auto, clock, trust
        )
    else:
        outcomes = _run_mutants_serial(
            project_dir, path, source, runner, adapter, setup, budget, clock, trust
        )
    if not is_last_file:
        clock.beat(force=True)  # a non-last file ends on a line that shows it reached n/n
    return _file_run(
        outcomes, coverage, trust, test_files, order_dependent, budget.per_file, budget.known
    )


@dataclass(frozen=True)
class _FileSetup:
    """One file's mutants and coverage analysis's decisions for them, before any of them runs.
    `valid` counts the mutants not ignored, and `skipped` those of them no test reaches.
    `resumed` holds the verdicts the journal already has, by index, and `journal` is where the
    file's new verdicts go."""

    mutants: Sequence[Mutant]
    plans: Callable[[int], MutantPlan]
    skip: frozenset[int]
    valid: int
    skipped: int
    resumed: Mapping[int, MutantOutcome] = field(default_factory=dict)
    journal: Journal | None = None

    @property
    def to_run(self) -> int:
        return self.valid - self.skipped - len(self.resumed)


def _file_setup(
    path: str,
    source: str,
    adapter: Adapter,
    catalog: tuple[Operator, ...],
    mutants: Sequence[Mutant] | None,
    coverage: _FileCoverage | None,
    journal: Journal | None = None,
) -> _FileSetup:
    """`path`'s `_FileSetup`, generating its mutants unless coverage analysis already did."""
    generated = adapter.generate_mutants(path, source, catalog) if mutants is None else mutants
    skip = frozenset() if coverage is None else coverage.skip
    plans: Callable[[int], MutantPlan] = (
        (lambda index: WHOLE_SUITE) if coverage is None else coverage.plan
    )
    resumed: dict[int, MutantOutcome] = {}
    if journal is not None:
        for index, mutant in enumerate(generated):
            if mutant.ignore_reason is None and index not in skip:
                outcome = _resumed(journal, mutant, plans(index))
                if outcome is not None:
                    resumed[index] = outcome
    return _FileSetup(
        generated,
        plans,
        skip,
        sum(1 for m in generated if m.ignore_reason is None),
        sum(1 for index in skip if generated[index].ignore_reason is None),
        resumed,
        journal,
    )


def _plan_entry(plan: MutantPlan) -> dict[str, Any]:
    return {
        "files": None if plan.files is None else list(plan.files),
        "no_coverage": plan.no_coverage,
        "self_check": plan.self_check,
    }


def _journal_entry(outcome: MutantOutcome, plan: MutantPlan) -> dict[str, Any]:
    """What the journal keeps of a mutant's verdict, with the plan it was reached under."""
    return {
        "verdict": outcome.verdict.value,
        "self_checked": outcome.self_checked,
        "selected": outcome.selected,
        "order_coupled": outcome.order_coupled,
        "over_budget": outcome.over_budget,
        "error": outcome.error,
        "plan": _plan_entry(plan),
    }


def _resumed(journal: Journal, mutant: Mutant, plan: MutantPlan) -> MutantOutcome | None:
    """The verdict the journal holds for `mutant`, if it was reached under the same `plan`.

    A different plan means coverage analysis decided otherwise this time, so the mutant runs again,
    as does one whose run failed (`ERROR`).
    """
    entry = journal.recorded(mutant)
    if entry is None or entry.get("plan") != _plan_entry(plan):
        return None
    try:
        verdict = Verdict(entry["verdict"])
        flags = {name: entry[name] for name in ("self_checked", "order_coupled", "over_budget")}
        selected, error = entry["selected"], entry["error"]
    except (KeyError, ValueError):
        verdict, flags, selected, error = Verdict.ERROR, {"unreadable": None}, None, None
    if (
        any(type(flag) is not bool for flag in flags.values())
        or not (selected is None or type(selected) is int)
        or not (error is None or isinstance(error, str))
    ):
        raise JournalRefused(f"{journal.path} has a verdict this version cannot read: {entry}")
    if verdict is Verdict.ERROR:  # the run failed, so there is no verdict to keep
        return None
    # A selected mutant ran the files its plan names. An order-coupled one fell back to the whole
    # suite, which the journal records as `selected` None whatever the plan said.
    files = plan.files if selected is not None else None
    if verdict is Verdict.INVALID and error is None:  # recorded before invalid mutants had one
        error = _NOT_COMPILED
    return MutantOutcome(mutant, verdict, selected=selected, files=files, error=error, **flags)


def _file_run(
    outcomes: list[MutantOutcome],
    coverage: _FileCoverage | None,
    trust: _Trust | None,
    test_files: int,
    order_dependent: int,
    file_times: Mapping[str, float],
    known: KnownTests | None,
) -> MutationRun:
    """One file's `MutationRun` from its outcomes in generation order, after the self-check."""
    if coverage is not None:
        outcomes = _self_check(
            outcomes,
            frozenset(
                index
                for index, plan in coverage.plans.items()
                if plan.no_coverage and plan.self_check
            ),
        )
    return MutationRun(
        tuple(outcomes),
        coverage_analysis=coverage is not None,
        coverage_unknown="" if coverage is None else coverage.unknown,
        test_files=test_files,
        order_dependent=order_dependent,
        order_coupled_sets=() if trust is None else trust.coupled,
        known_failing=() if known is None else tuple(sorted(known.failing)),
        known_passing=0 if known is None else len(known.passing),
        file_times=file_times,
    )


def _mutate_pooled(
    project_dir: str,
    sources: dict[str, str],
    runner: Runner,
    adapter: Adapter,
    budget: TimeBudget,
    catalog: tuple[Operator, ...],
    progress: Callable[[str], None] | None,
    jobs: int,
    jobs_auto: bool,
    clock: _Progress,
    *,
    mutants: dict[str, list[Mutant]] | None,
    plans: _RunCoverage | None,
    trust: _Trust | None,
    journal: Journal | None = None,
) -> dict[str, MutationRun]:
    """Run every file's mutants through one shared `_run_pool`, so no worker sits idle while
    another file's mutants are still waiting. Returns a `MutationRun` per file, in `sources` order.
    Raises `SourceOutsideProject` before any mutant runs if a file has no place in the copies."""
    files: list[_PoolFile] = []
    for path, source in sources.items():
        coverage = None if plans is None else plans.files[path]
        given = None if mutants is None else mutants[path]
        setup = _file_setup(path, source, adapter, catalog, given, coverage, journal)
        if progress is not None:
            progress(f"mutating {Path(path).as_posix()} ...")
            progress(
                _progress_plan(
                    setup.valid, len(setup.mutants), 1, setup.skipped, len(setup.resumed)
                )
            )
        files.append(_PoolFile(_project_relative(path, project_dir), source, setup))
    to_run = sum(share.setup.to_run for share in files)
    workers = min(jobs, to_run)
    if progress is not None and workers > 1:
        busy = sum(1 for share in files if share.setup.to_run)
        unit = "file" if busy == 1 else "files"
        progress(f"Running up to {workers} at a time across {busy} {unit}.")
    clock.begin_file(to_run)
    outcomes = _run_pool(project_dir, runner, adapter, budget, jobs, jobs_auto, clock, trust, files)
    return {
        path: _file_run(
            [outcomes[file, index] for index in range(len(files[file].setup.mutants))],
            None if plans is None else plans.files[path],
            trust,
            0 if plans is None else plans.test_files,
            0 if plans is None else plans.order_dependent,
            budget.per_file,
            budget.known,
        )
        for file, path in enumerate(sources)
    }


@dataclass
class _Trust:
    """Confirms that a selected set of test files passes on the **unmutated** project.

    Running fewer test files can make a test fail that passes with the whole suite, because it
    relied on state a file that was not selected left behind. That failure is indistinguishable
    from a kill: the suite went red, and the mutant was in the tree. So the first time a set of
    files kills a mutant, the same set runs once on the unmutated project. If it fails there, the
    kill is not the mutant's, and the caller re-runs the mutant against the whole suite.

    The answer is cached per set, not per mutant, because a project's mutants land on a handful of
    distinct sets and the confirmation is a whole extra suite run. Two ``--jobs`` workers reaching
    the same new set at the same moment can both run it, which costs one extra run and cannot give
    two different answers: the lock is held around the cache, never around a suite run, because
    holding it across a Godot launch would serialize the very thing ``--jobs`` exists to overlap.

    A confirmation that cannot run at all counts as **not** confirmed. The way out of an
    unconfirmed set is the whole suite, which is always sound, so an unreachable answer costs time
    and never a verdict.
    """

    runner: FileSelecting
    #: Where an earlier run's answers are read from. New ones wait in `take_unrecorded`.
    journal: Journal | None = None
    _clean: dict[tuple[str, ...], bool] = field(default_factory=dict)
    _unrecorded: list[tuple[tuple[str, ...], bool]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        if self.journal is not None:
            self._clean.update(self.journal.confirmations)

    def confirms(self, project_dir: str, files: tuple[str, ...], timeout: float) -> bool:
        """True if `files` passes on the unmutated project at `project_dir`."""
        with self._lock:
            known = self._clean.get(files)
        if known is not None:
            return known
        try:
            result = self.runner.run_selected(project_dir, files, timeout=timeout)
            clean = result.passed and result.tests > 0
        except Exception:  # noqa: BLE001 - any failure to confirm means "not confirmed"
            clean = False
        with self._lock:
            if files in self._clean:
                return self._clean[files]
            self._clean[files] = clean
            self._unrecorded.append((files, clean))
        return clean

    def take_unrecorded(self) -> list[tuple[tuple[str, ...], bool]]:
        """The answers found since the last call, for the journal."""
        with self._lock:
            taken, self._unrecorded = self._unrecorded, []
        return taken

    @property
    def coupled(self) -> tuple[tuple[str, ...], ...]:
        """Every set of test files that did not pass unmutated, in the order they were found."""
        with self._lock:
            return tuple(files for files, clean in self._clean.items() if not clean)


#: The two verdicts that both mean "a test caught this mutant". The self-check treats them as one
#: answer, because which of them a run lands on is about how the mutant fails, not about whether it
#: was detected, and a smaller set of test files can legitimately turn a hang into a plain failure.
_DETECTED = (Verdict.KILLED, Verdict.TIMEOUT)


@dataclass(frozen=True)
class _Ran:
    """One suite run's answer, why it failed if it is `ERROR`, why it never ran if it is
    `INVALID` or how it was stopped for its memory if it is `TIMEOUT`, and whether the
    confirmation pass had to be used to get it."""

    verdict: Verdict
    over_budget: bool = False
    error: str | None = None


@dataclass(frozen=True)
class _Evaluation:
    """Everything one mutant's evaluation needs that does not change from mutant to mutant.

    Built per worker under ``--jobs``, since each worker mutates its own copy of the project, so
    `project_dir` and `path` are that worker's.
    """

    project_dir: str
    path: str
    source: str
    runner: Runner
    budget: TimeBudget
    trust: _Trust | None

    def once(self, mutated: str, files: tuple[str, ...] | None) -> _Ran:
        """Run `mutated` against `files` (``None`` = the whole suite), confirming any hang.

        A mutant that runs past its first budget is not called a hang on that evidence. It is run
        again, alone, under `TimeBudget.confirmation`, and whatever *that* run says is the answer.
        Only the mutants that ran long pay for this, and the payment buys the one thing a
        wall-clock budget cannot give on its own: the difference between a suite that is stuck and
        a suite that is merely slower than expected.

        The confirmation lives here, at the innermost run, rather than up in `_evaluate`. Every
        road to a verdict goes through this method — the selected run, the whole-suite fallback
        behind an unconfirmed kill, and the self-check's second run — so putting it here is what
        makes those roads agree. A confirmation wired into one of them would leave the others
        recording an unchecked hang, and no test comparing one road to itself would ever notice.
        """
        known = self.budget.known
        verdict, error = _run_one(
            self.project_dir,
            self.path,
            self.source,
            mutated,
            self.runner,
            self.budget.first(files),
            files,
            known,
        )
        if verdict is not Verdict.TIMEOUT:
            return _Ran(verdict, error=error)
        if error is not None:  # a stop for memory: no re-run
            return _timeout_ran(known, False, error)
        confirmation = self.budget.confirmation(files)
        if confirmation is None:
            return _timeout_ran(known, False)
        verdict, error = _run_one(
            self.project_dir,
            self.path,
            self.source,
            mutated,
            self.runner,
            confirmation,
            files,
            known,
        )
        if verdict is Verdict.TIMEOUT:
            return _timeout_ran(known, True, error)
        return _Ran(verdict, over_budget=True, error=error)


#: Why a hang is `ERROR` while a known-failing test exists (docs/decisions/0032).
_TIMEOUT_WITH_KNOWN_FAILING = "timed out, and a known-failing test may be the one that hung"


def _timeout_ran(known: KnownTests | None, over_budget: bool, stopped: str | None = None) -> _Ran:
    """A hang's `_Ran`: a timeout as ever, or `ERROR` when the baseline had known-failing tests,
    since the run wrote no report and cannot say a baseline-passing test was the one that hung.
    `stopped` is why the run was stopped for its memory, if it was: the same doubt holds there."""
    if known is None:
        return _Ran(Verdict.TIMEOUT, over_budget=over_budget, error=stopped)
    why = _TIMEOUT_WITH_KNOWN_FAILING
    if stopped is not None:
        why = f"{stopped} A known-failing test may be the one that used it."
    # Never over budget here: that is how the summary counts runs that finished on a second try.
    return _Ran(Verdict.ERROR, error=why)


def _evaluate(ctx: _Evaluation, mutant: Mutant, mutated: str, plan: MutantPlan) -> MutantOutcome:
    """One mutant's verdict, under whatever coverage analysis decided for it.

    Three things happen here that a whole-suite run does not need, in this order:

    1. The mutant runs against its own test files, if it has a set of them.
    2. A kill from such a run is confirmed (`_Trust`). An unconfirmed one is not reported as a kill
       off those files: the mutant runs the whole suite instead and that verdict stands, with the
       mutant marked order-coupled so the summary can say so apart from real kills.
    3. If the self-check sampled this mutant, it runs the whole suite too and the two answers must
       match. They are the same run when step 2 already fell back to the whole suite.
    """
    started = time.monotonic()
    files = plan.files
    ran = ctx.once(mutated, files)
    verdict = ran.verdict
    over_budget = ran.over_budget
    error = ran.error
    if (
        files is not None
        and verdict in _DETECTED
        and ctx.trust is not None
        and not ctx.trust.confirms(ctx.project_dir, files, ctx.budget.first(files))
    ):
        files = None
        ran = ctx.once(mutated, None)
        verdict = ran.verdict
        over_budget = over_budget or ran.over_budget
        error = ran.error
    # Read off what happened rather than tracked while it happened: order-coupled *is* "this
    # mutant had its own test files and does not have them any more", and a flag set in one branch
    # is a second place for that fact to live and disagree from.
    coupled = plan.files is not None and files is None
    if plan.self_check and not plan.no_coverage:
        if files is None:
            whole, whole_error = verdict, error
        else:
            whole_ran = ctx.once(mutated, None)
            whole, whole_error = whole_ran.verdict, whole_ran.error
            over_budget = over_budget or whole_ran.over_budget
        if not (whole is verdict or (whole in _DETECTED and verdict in _DETECTED)):
            raise CoverageSelfCheckFailed(
                "the coverage self-check failed: running "
                f"{Path(mutant.path).as_posix()}:{mutant.span.line}:{mutant.span.column} "
                f"({mutant.operator_id}: {mutant.describe_change()}) against the "
                f"{len(files or ())} test files the marker run chose for it gave "
                f"'{verdict.value}', but running it against the whole suite gave "
                f"'{whole.value}'. Some test that can tell the difference is not in the map, so "
                "no selected verdict in this run can be trusted. Turn coverage analysis off "
                "(--coverage-analysis off), or use --coverage-analysis all, to run without it."
                + _failed_with("selected", error)
                + _failed_with("whole-suite", whole_error)
            )
    outcome = MutantOutcome(
        mutant,
        verdict,
        self_checked=plan.self_check and not plan.no_coverage,
        selected=None if files is None else len(files),
        files=files,
        order_coupled=coupled,
        over_budget=over_budget,
        error=error,
        elapsed_secs=time.monotonic() - started,
    )
    return outcome


@dataclass
class _Recorder:
    """Writes verdicts, and `trust`'s new answers, to `journal` one run behind.

    A stopped run can kill the suites still going, and what a killed suite reports looks like a
    verdict. So a verdict is written only once a later run has ended, and never once a stop began
    (`commands_stopping`). The caller writes the last one with `flush` once the run ended normally.
    """

    journal: Journal | None
    trust: _Trust | None
    _held: list[tuple[MutantOutcome, MutantPlan]] = field(default_factory=list)

    def hold(self, outcome: MutantOutcome, plan: MutantPlan) -> None:
        """Write what was held, now that `outcome`'s run has ended too, then hold `outcome`."""
        if self.journal is not None:
            self.flush()
            self._held.append((outcome, plan))

    def flush(self) -> None:
        """Write everything held, unless a stop has begun."""
        if self.journal is None:
            return
        # Taken before the check: an answer from a stopped suite is only added after the stop began.
        confirmations = [] if self.trust is None else self.trust.take_unrecorded()
        held, self._held = self._held, []
        if commands_stopping():
            return
        for files, clean in confirmations:
            self.journal.confirm(files, clean)
        for outcome, plan in held:
            self.journal.record(outcome.mutant, _journal_entry(outcome, plan))


def _failed_with(run: str, error: str | None) -> str:
    """The self-check message's account of why one of its runs failed, if it did."""
    return "" if error is None else f"\nThe {run} run failed with:\n{error}"


class CoverageSelfCheckFailed(CoverageRunFailed):
    """The self-check ran a mutant both ways, and coverage analysis was wrong about it.

    Two shapes, one meaning. A "no coverage" mutant that did not survive the whole suite: the map
    said no test reaches its spot, so the mutated program should have behaved exactly like the
    original for every test, and it did not. Or a selected mutant whose chosen test files gave a
    different answer from the whole suite: a test that can tell the difference was left out of the
    map. Either way the map is wrong, and every verdict it decided in the run is suspect with it.
    This is the tripwire one PHP tester's silent per-test map breakage never had
    (docs/decisions/0017)."""


def _self_check(outcomes: list[MutantOutcome], check: frozenset[int]) -> list[MutantOutcome]:
    """Compare each self-checked mutant's real verdict with the map's "no coverage".

    Only `SURVIVED` agrees, since that is what an unreached mutant must do. It becomes
    `NO_COVERAGE`, marked `self_checked`. A mutant that turned out invalid or ignored was never
    tested, so it was not compared and is left as it is. Anything else, killed, timed out or
    errored, is a disagreement: with markers off that mutant would have scored differently, so the
    run stops with both verdicts shown rather than report a map it has just proved wrong."""
    checked = list(outcomes)
    for index in sorted(check):
        outcome = outcomes[index]
        if outcome.verdict is Verdict.SURVIVED:
            checked[index] = MutantOutcome(outcome.mutant, Verdict.NO_COVERAGE, self_checked=True)
        elif outcome.verdict not in (Verdict.INVALID, Verdict.IGNORED):
            m = outcome.mutant
            raise CoverageSelfCheckFailed(
                "the coverage self-check failed: the marker run found no test reaching "
                f"{Path(m.path).as_posix()}:{m.span.line}:{m.span.column} "
                f"({m.operator_id}: {m.describe_change()}), so its verdict should be 'no "
                "coverage', but running it against the whole suite gave "
                f"'{outcome.verdict.value}'. "
                "The coverage map is wrong, so no 'no coverage' verdict in this run can be "
                "trusted. Turn coverage analysis off (--coverage-analysis off) to run without it."
                + _failed_with("whole-suite", outcome.error)
            )
    return checked


def _run_mutants_serial(
    project_dir: str,
    path: str,
    source: str,
    runner: Runner,
    adapter: Adapter,
    setup: _FileSetup,
    budget: TimeBudget,
    clock: _Progress,
    trust: _Trust | None,
) -> list[MutantOutcome]:
    """Evaluate every mutant one at a time against the real project file (the trusted default).

    A valid mutant whose index is in `skip` gets `Verdict.NO_COVERAGE` without a run: coverage
    analysis showed no test reaches it. The validity check comes first on purpose, so a mutant that
    does not parse stays `INVALID` (outside the score) exactly as it is with coverage off, and
    turning coverage analysis on can move a mutant only from survived to no coverage.

    `plans` says what coverage analysis decided for each index, and `trust` confirms a selected
    kill. `_evaluate` is what reads both, so this path and the parallel one cannot end up applying
    different rules to the same mutant.

    No per-mutant line here on purpose — only `clock.record`'s own rate-limited heartbeat
    (`_Progress.beat`, via `clock.emit`) reports progress. A line for every mutant repeated the
    per-mutant timeout budget over and over (the old "running (<=Ns) ..."), which is noise once
    the pre-run plan line has already said it once; the heartbeat already answers "is this still
    going" without repeating a number nobody needs restated per mutant.
    """
    ctx = _Evaluation(project_dir, path, source, runner, budget, trust)
    recorder = _Recorder(setup.journal, trust)
    outcomes: list[MutantOutcome] = []
    for index, mutant in enumerate(setup.mutants):
        if index in setup.resumed:
            outcomes.append(setup.resumed[index])
            continue
        outcome, mutated = _prepare(adapter, mutant, index, source, setup.skip)
        if outcome is None:
            outcome = _evaluate(ctx, mutant, mutated, setup.plans(index))
            recorder.hold(outcome, setup.plans(index))
            # Only a mutant that actually ran is a sample for the measured rate.
            clock.record(outcome.verdict, _ran_secs(outcome))
        elif outcome.verdict is Verdict.INVALID and index not in setup.skip:
            clock.drop()  # a skipped one was never in the total
        outcomes.append(outcome)
    recorder.flush()
    return outcomes


def _ran_secs(outcome: MutantOutcome) -> float:
    """The time a mutant that ran took: the same `elapsed_secs` the report carries, so the
    progress clock and the per-verdict times cannot disagree. A mutant that ran always has one."""
    if outcome.elapsed_secs is None:
        raise ValueError(f"mutant {outcome.mutant!r} ran but has no elapsed time")
    return outcome.elapsed_secs


def _prepare(
    adapter: Adapter, mutant: Mutant, index: int, source: str, skip: frozenset[int]
) -> tuple[MutantOutcome | None, str]:
    """A mutant's verdict if it needs no run (ignored, invalid, or in `skip`), else ``None`` and
    its applied source. One thread at a time: gdtoolkit's re-parse in `apply_mutant` keeps shared
    lexer state."""
    if mutant.ignore_reason is not None:
        return MutantOutcome(mutant, Verdict.IGNORED), ""
    mutated, valid = adapter.apply_mutant(mutant, source)
    if not valid:
        return MutantOutcome(mutant, Verdict.INVALID, error=_NOT_PARSED), ""
    if index in skip:
        return MutantOutcome(mutant, Verdict.NO_COVERAGE), ""
    return None, mutated


def _project_relative(
    path: str,
    project_dir: str,
    *,
    why: str = "--jobs cannot give it an isolated copy to mutate",
    fix: str = "drop --jobs to run serially",
) -> str:
    """Where `path` sits inside `project_dir`, as a relative path. Raises if it sits outside.

    Each parallel worker mutates ``<its copy of the project>/<this>``. That address is only inside
    the copy while the file is genuinely under the project, and nothing used to check: the relative
    path was taken as-is, so a source outside the project produced one starting with ``..`` and the
    worker wrote *through* its own copy and out the other side.

    What that cost was not a stray file so much as a wrong answer. The mutation never landed in the
    copy the tests were about to run against, so every mutant came back SURVIVED — gdmutant's worst
    failure mode, a survivor report that is quietly false. Every worker also computed the *same*
    outside address, so they raced each other on one file. And the further out the file sat, the
    further out the write went: enough ``..`` segments and it left the temporary directory
    altogether, landing wherever that resolved to.

    Refusing is the honest answer rather than a silent repair. There is no copy of this file for a
    worker to mutate, so there is no isolated run to be had — only a serial one, against the real
    file, which is what `jobs=1` already does.

    Coverage analysis marks its own copy of the project for the same reason, and refuses the same
    way. `why` and `fix` let the message name the feature that needed the copy, and the way out.
    """
    source = resolve_or_none(path)
    project = resolve_or_none(project_dir)
    if source is None or project is None:
        raise SourceOutsideProject(
            f"{Path(path).as_posix()} or the project directory {project_dir} cannot be resolved "
            f"(a symlink loop), so {why}. Fix the link, or {fix}."
        )
    try:
        return str(source.relative_to(project))
    except ValueError:
        # relative_to covers both "outside the project" and Windows' separate-drive case, which
        # os.path.relpath used to raise on unhandled, taking the whole run down with a traceback.
        # The source path is POSIX-normalized like the "mutating ..." line printed just before this,
        # since a directory run found it rather than anyone typing it. `project_dir` was typed, so
        # it is echoed as given.
        raise SourceOutsideProject(
            f"{Path(path).as_posix()} is not inside the project directory {project_dir}, so {why}. "
            f"Point --project at a directory containing it, or {fix}."
        ) from None


def _source_is_inside_project(path: str, project_dir: str) -> bool:
    """The same check `_project_relative` enforces by raising, as a non-raising sibling — for a
    caller (`--jobs auto`'s fallback in `_mutate_file`) that wants to decide *before* committing to
    the parallel path, rather than attempt it and handle the failure. Delegates to
    `_project_relative` itself rather than re-deriving the relative-path logic, so the two can't
    silently drift apart on what "inside the project" means."""
    try:
        _project_relative(path, project_dir)
    except SourceOutsideProject:
        return False
    return True


def _run_mutants_parallel(
    project_dir: str,
    path: str,
    source: str,
    runner: Runner,
    adapter: Adapter,
    setup: _FileSetup,
    budget: TimeBudget,
    jobs: int,
    jobs_auto: bool,
    clock: _Progress,
    trust: _Trust | None,
) -> list[MutantOutcome]:
    """Evaluate one file's mutants in a pool of its own, and return them in generation order (NF-1).
    `_mutate_pooled` puts several files in one pool through the same `_run_pool`."""
    share = _PoolFile(_project_relative(path, project_dir), source, setup)
    outcomes = _run_pool(
        project_dir, runner, adapter, budget, jobs, jobs_auto, clock, trust, [share]
    )
    return [outcomes[0, index] for index in range(len(setup.mutants))]


@dataclass(frozen=True)
class _PoolFile:
    """One file in a `_run_pool`: its path inside each worker's copy, the source restored there
    after each mutant, and its mutants with coverage analysis's decisions for them."""

    rel: str
    source: str
    setup: _FileSetup


#: How often a waiting worker or feeder looks again for work, or for the stop signal.
_POLL_SECS = 0.1


def _estimated_cost(files: tuple[str, ...] | None, file_times: Mapping[str, float]) -> float:
    """What a mutant is estimated to cost: the baseline seconds of the test files it runs, or of
    the whole suite when `files` is ``None``. The same estimate `MutationRun.file_costs` adds up per
    file. A file the baseline gave no time counts for nothing. `fsum`, so the same files in another
    order are the same number and a tie stays a tie."""
    names = file_times if files is None else files
    return math.fsum(file_times.get(name, 0.0) for name in names)


def _start_order(
    files: Sequence[_PoolFile], file_times: Mapping[str, float]
) -> list[tuple[int, int]]:
    """The ``(file, index)`` of every mutant in `files`, in the order a `_run_pool` feeds them.

    A mutant that needs no run (resumed, ignored, or decided by coverage analysis) comes first, in
    generation order, since there is nothing to start. The rest come costliest first
    (`_estimated_cost`), so a slow mutant starts early and does not end the run running alone while
    every other worker sits idle. Mutants of equal cost, which is every mutant when coverage
    analysis is off or `all` (each runs the whole suite) or when `file_times` is empty (the command
    runner reports none), keep generation order: file by file, then by index. That makes the order
    a function of the run's inputs and never of timing. It moves only when each mutant starts: a
    verdict, a count and the order of every report are keyed by ``(file, index)``, not by this."""
    free: list[tuple[int, int]] = []
    costed: list[tuple[float, int, int]] = []
    for file, share in enumerate(files):
        setup = share.setup
        for index, mutant in enumerate(setup.mutants):
            if index in setup.resumed or mutant.ignore_reason is not None or index in setup.skip:
                free.append((file, index))
            else:
                cost = _estimated_cost(setup.plans(index).files, file_times)
                costed.append((-cost, file, index))
    costed.sort()
    return free + [(file, index) for _, file, index in costed]


def _run_pool(
    project_dir: str,
    runner: Runner,
    adapter: Adapter,
    budget: TimeBudget,
    jobs: int,
    jobs_auto: bool,
    clock: _Progress,
    trust: _Trust | None,
    files: Sequence[_PoolFile],
) -> dict[tuple[int, int], MutantOutcome]:
    """Evaluate every mutant of `files` concurrently, each worker on its OWN copy of the project so
    the in-place file mutation (`_run_one`) can never collide. The pass/fail/timeout verdict of
    each mutant is identical to the serial path — only the wall-clock changes. Results are keyed
    by ``(file, index)``. A worker runs one mutant at a time and `_run_one` restores its file
    afterwards, so mutants of different files can share a worker's copy.

    The feeder takes the mutants in `_start_order`: costliest first by the baseline's per-file
    times, so a slow mutant starts early. Only when each one starts changes, never a verdict.

    A feeder thread applies each mutant (`_prepare`, the only caller of gdtoolkit here) into a
    small queue while the workers' copies are made, so memory holds a few mutated sources, not
    every one. The first error stops every worker after its current mutant.

    Runners are stateless (keyed on `project_dir` per call), so the one instance is shared across
    workers; each passes its own copy's dir. The Godot import cache (`.godot/`) is copied along with
    the project, so a worker doesn't pay a cold re-scan.

    **A copy is not isolation on its own**, which is why every worker's copy is handed to
    `Adapter.isolate_copy` with a token unique to that worker before its thread starts. Copying the
    project separates everything *inside* the project directory and nothing outside it, and a test
    run reaches outside: for Godot, ``user://`` is resolved from the project's name settings rather
    than its path, so N copies of one project share one directory on the machine. Two workers
    writing to the same fixed-name file there make the suite red, a red suite is a kill, and the run
    reports fewer survivors than exist. `release_copy` undoes it per worker in the `finally` below,
    because the engine deletes the copies and only the adapter knows what it put anywhere else.

    **Every worker uses the same `TimeBudget` the serial path uses.** The budget used to be
    multiplied by the worker count, on the reasoning that W workers contend and each suite runs
    up to ~Wx slower. Measured, that reasoning was wrong by an order of magnitude: on a real game
    project, eight concurrent Godot processes made a healthy suite take 28% longer, not 700%. And
    the multiplier cancelled the parallelism exactly where it was needed — N hanging mutants across
    W workers, each allowed W x budget, take the same wall-clock as running them one at a time. So
    the contention allowance lives in `TimeBudget`'s constant, sized from that measurement, and a
    mutant that still runs long is re-run under the confirmation budget rather than assumed to be
    hanging (`_Evaluation.once`). That is what keeps a genuinely passing suite from being recorded
    as a TIMEOUT: a check, not a bigger guess.

    `jobs_auto` (set only by `--jobs auto`, never by an explicit `--jobs N`) holds off starting
    worker index 1 and up while the load average is at or above `jobs` itself, polling via
    `_wait_for_load_capacity`. `jobs` IS the CPU ceiling here, not a separate figure to keep in
    sync: `--jobs auto` resolves to `_cpu_worker_ceiling()` once in `cli.py` and that value flows
    down as `jobs` through every layer, so the throttle threshold is read off the parameter already
    in scope rather than recomputed from `os.cpu_count()` a second time — two independently
    hardcoded copies of the same formula would agree today by coincidence and silently drift the
    moment either one changed. Worker 0 always starts immediately regardless — an auto run should
    never do *less* than a serial one would. `worker_count` is still computed from the full `jobs`
    ceiling up front, and the budget does not depend on it at all, so a worker delayed by load runs
    against exactly the same budget every other worker got.

    Which mutants reach a worker is `_prepare`'s decision, as it is on the serial path. `plans`
    (each file's own) and `trust` are read inside the worker by `_evaluate`, the same function the
    serial path calls, so a selected mutant is decided identically either way. `trust` is shared
    across workers on purpose: a set of test files confirmed by one worker never has to be
    confirmed again by another.
    """
    outcomes: dict[tuple[int, int], MutantOutcome] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()
    stop = threading.Event()
    journal = next((share.setup.journal for share in files if share.setup.journal), None)
    recorders: list[_Recorder] = []

    def produce(put: Callable[[tuple[int, int, Mutant, str]], bool]) -> None:
        for file, index in _start_order(files, budget.per_file):
            share = files[file]
            mutant = share.setup.mutants[index]
            if index in share.setup.resumed:
                with lock:
                    outcomes[file, index] = share.setup.resumed[index]
                continue
            outcome, mutated = _prepare(adapter, mutant, index, share.source, share.setup.skip)
            if outcome is None:
                if not put((file, index, mutant, mutated)):
                    return
                continue
            with lock:
                outcomes[file, index] = outcome
                if outcome.verdict is Verdict.INVALID and index not in share.setup.skip:
                    clock.drop()  # a skipped one was never in the total

    candidates = sum(share.setup.to_run for share in files)
    if not candidates:  # every mutant is ignored or uncovered: no Godot run needed
        produce(lambda item: True)
        return outcomes

    worker_count = min(jobs, candidates)
    work: queue.Queue[tuple[int, int, Mutant, str] | None] = queue.Queue(maxsize=2 * worker_count)

    def put(item: tuple[int, int, Mutant, str] | None) -> bool:
        while not stop.is_set():
            try:
                work.put(item, timeout=_POLL_SECS)
            except queue.Full:
                continue
            return True
        return False

    def feed() -> None:
        try:
            produce(put)
        except BaseException as exc:  # noqa: BLE001 — capture + re-raise in the main thread
            with lock:
                errors.append(exc)
            stop.set()
        finally:
            for _ in range(worker_count):  # one end-of-work marker per worker
                put(None)

    def worker(worker_dir: str) -> None:
        """Run mutants from `work` against this worker's own project copy at `worker_dir` until
        the end-of-work marker, or until any thread stops the pool with an error."""
        contexts: dict[int, _Evaluation] = {}
        recorder = _Recorder(journal, trust)
        with lock:
            recorders.append(recorder)
        while not stop.is_set():
            try:
                item = work.get(timeout=_POLL_SECS)
            except queue.Empty:
                continue
            if item is None:
                return
            file, index, mutant, mutated = item
            share = files[file]
            if file not in contexts:
                target = str(Path(worker_dir) / share.rel)
                contexts[file] = _Evaluation(
                    worker_dir, target, share.source, runner, budget, trust
                )
            try:
                outcome = _evaluate(contexts[file], mutant, mutated, share.setup.plans(index))
                recorder.hold(outcome, share.setup.plans(index))
                ran = _ran_secs(outcome)
            except BaseException as exc:  # noqa: BLE001 — capture + re-raise in the main thread
                with lock:
                    errors.append(exc)
                stop.set()
                return
            with lock:
                outcomes[file, index] = outcome
                # clock.record emits the rate-limited heartbeat itself; no per-mutant line here
                # (see _run_mutants_serial's docstring). Inside the same lock so the counters and
                # the last-beat marks are only ever touched by one worker at a time.
                clock.record(outcome.verdict, ran)

    load_threshold = float(jobs)
    with _scratch_dir("gdmutant-jobs-") as tmp:
        # Unique per run on this machine (mkdtemp picked it), so two gdmutant runs going at once
        # cannot hand their workers the same isolation token.
        run_id = Path(tmp).name
        feeder = threading.Thread(target=feed)
        threads: list[threading.Thread] = []
        isolated: list[str] = []
        started_ok = True
        try:
            feeder.start()  # inside the `try`: a Ctrl-C just after must still stop it
            for w in range(worker_count):
                if stop.is_set():  # an error already: start no more workers
                    break
                if jobs_auto and w > 0:
                    _wait_for_load_capacity(load_threshold)
                worker_dir = str(Path(tmp) / f"w{w}")
                _copy_project(project_dir, worker_dir)
                # Before the thread starts, never after: the copy is only isolated once this
                # returns, and a suite run against a copy that is not yet isolated is exactly the
                # collision this prevents.
                token = f"{run_id}-w{w}"
                isolated.append(token)  # recorded first, so an interrupt cannot skip its release
                adapter.isolate_copy(worker_dir, token)
                thread = threading.Thread(target=worker, args=(worker_dir,))
                threads.append(thread)  # likewise for its join
                thread.start()
        except BaseException:
            started_ok = False
            raise
        finally:
            # Join inside the `finally`, so a failure part way through starting the workers still
            # waits for the ones already running. Leaving this to the normal path meant an
            # exception here (a copy that would not copy) fell straight out of the `with`, which
            # then deleted the tree the running workers were reading from.
            try:
                try:
                    _join_workers(threads, stop, stopping=not started_ok)
                except BaseException:  # it can land on the way in, before any waiting is done
                    _join_workers(threads, stop, stopping=True)
                    raise
            finally:
                try:
                    stop.set()  # no worker is left to take what the feeder still holds
                    with suppress(RuntimeError):  # it never started
                        feeder.join()
                    for token in isolated:
                        adapter.release_copy(token)
                finally:
                    allow_commands()
    if errors:
        raise errors[0]
    for recorder in recorders:  # each worker's last verdict, now that the run ended normally
        recorder.flush()
    return outcomes


def _join_workers(
    threads: list[threading.Thread], stop: threading.Event, stopping: bool = False
) -> None:
    """Wait for every worker. On Ctrl-C (only this thread gets it), any other interrupt, or with
    `stopping` set, stop the workers and every command they run, and keep waiting."""
    interrupted: BaseException | None = None
    while True:
        try:
            if stopping:  # inside the `try`, so a Ctrl-C here is caught too
                stop.set()
                stop_running_commands()
            for thread in threads:
                while thread.is_alive():
                    thread.join(_POLL_SECS)  # in slices, so a Ctrl-C is noticed promptly
            break
        except BaseException as exc:  # their copies must outlive them, whatever ends the wait
            interrupted = interrupted or exc
            stopping = True
    if interrupted is not None:
        raise interrupted


def run_paths(
    project_dir: str,
    sources: dict[str, str],
    runner: Runner,
    adapter: Adapter,
    catalog: tuple[Operator, ...] = CATALOG,
    *,
    timeout: float | None = None,
    progress: Callable[[str], None] | None = None,
    jobs: int = 1,
    jobs_auto: bool = False,
    progress_style: ProgressStyle = ProgressStyle.RICH,
    coverage: CoverageAnalysis = CoverageAnalysis.OFF,
    marker: Marker | None = None,
    self_check: int | None = SELF_CHECK_SAMPLE,
    journal: Journal | None = None,
    saved: SavedBaseline | None = None,
    allow_failing_tests: bool = False,
) -> dict[str, MutationRun]:
    """Mutate several files against one project — the baseline runs **once**, then each file's
    mutants run in turn. `sources` maps each file path to its contents (each held on entry,
    restored after its own mutants). `adapter` is the injected language adapter (NF-3, like `run`).
    `jobs` (and `jobs_auto`) run every file's mutants through one shared pool
    (`_mutate_pooled`), and `coverage`, `marker` and `self_check` turn on coverage analysis exactly
    as they do for `run`,
    with one marker run covering every file, and `journal` records and resumes verdicts as it
    does for `run`, and so does `saved`. Returns ``{path: MutationRun}`` in `sources` order.
    Raises `BaselineFailed` (like `run`) if the baseline can't run or is red.
    """
    parallel = [path for path in sources if _runs_in_parallel(path, project_dir, jobs, jobs_auto)]
    for path in parallel:
        _project_relative(path, project_dir)  # refuse a source with no place in the copies, now
    budget, baseline = _baseline(
        project_dir,
        tuple(sources),
        runner,
        timeout,
        progress,
        adapter,
        saved,
        isolated=_baseline_needs_isolation(project_dir, sources, jobs, jobs_auto),
        allow_failing=allow_failing_tests,
    )
    if allow_failing_tests:
        _match_journal(journal, budget.known)
    mutants, plans = _coverage_plans(
        project_dir,
        sources,
        runner,
        adapter,
        catalog,
        coverage,
        marker,
        self_check,
        baseline.tests,
        progress,
        saved,
    )
    _budget_note(budget, plans, progress)
    _limit_memory(runner, baseline.peak_memory)
    clock = _Progress(emit=progress, style=progress_style)
    # One per run, not one per file: a set of test files confirmed while mutating one file is
    # still confirmed while mutating the next.
    trust = (
        _Trust(runner, journal) if plans is not None and isinstance(runner, FileSelecting) else None
    )
    pooled = {path: sources[path] for path in parallel}
    if len(pooled) < 2:
        pooled = {}
    serial = [path for path in sources if path not in pooled]
    runs: dict[str, MutationRun] = {}
    for path in serial:
        if progress is not None:
            # POSIX-normalized like the per-file score lines and survivor blocks of the same run.
            progress(f"mutating {Path(path).as_posix()} ...")
        runs[path] = _mutate_file(
            project_dir,
            path,
            sources[path],
            runner,
            adapter,
            budget,
            catalog,
            progress,
            jobs,
            jobs_auto,
            clock,
            is_last_file=path == serial[-1] and not pooled,
            mutants=None if mutants is None else mutants[path],
            trust=trust,
            coverage=None if plans is None else plans.files[path],
            test_files=0 if plans is None else plans.test_files,
            order_dependent=0 if plans is None else plans.order_dependent,
            journal=journal,
        )
    if pooled:
        runs |= _mutate_pooled(
            project_dir,
            pooled,
            runner,
            adapter,
            budget,
            catalog,
            progress,
            jobs,
            jobs_auto,
            clock,
            mutants=mutants,
            plans=plans,
            trust=trust,
            journal=journal,
        )
    # One closing line for the whole run, not one per file: the wall-clock a user takes away is
    # "how long did that take", and every file's mutants are part of the same wait.
    clock.finish()
    return {path: runs[path] for path in sources}


def measure(
    project_dir: str,
    sources: dict[str, str],
    runner: Runner,
    adapter: Adapter,
    catalog: tuple[Operator, ...] = CATALOG,
    *,
    progress: Callable[[str], None] | None = None,
    coverage: CoverageAnalysis = CoverageAnalysis.OFF,
    marker: Marker | None = None,
) -> SavedBaseline:
    """Run the baseline, and the marker run when `coverage` is on, and return what they found, for
    ``--save-baseline``: the baseline's test count and the coverage map. No mutant runs.

    This is the start of `run_paths` and nothing else: the same `_run_baseline`, refusals and
    `_coverage_pass`, so a slice that loads the map gets what a slice that ran the marker run would
    (docs/decisions/0029). Each slice still runs its own baseline, and refuses the map when that
    baseline's test count differs. Two things differ here, both because the answer is for every
    slice. The baseline always runs in an isolated copy, the stricter of the two places a baseline
    can run, since a slice may run with any ``--jobs``. And the coverage map covers every mutant of
    the run, keyed by `journal.mutant_key`, so each slice finds its own in it. The self-check is not
    sampled here: each slice samples its own mutants when it loads the map.

    Raises `BaselineFailed` (`CoverageRunFailed` included) exactly as `run_paths` does.
    """
    for path in sources:
        _project_relative(
            path,
            project_dir,
            why="--save-baseline cannot name its mutants the same way on every machine",
            fix="drop --save-baseline",
        )
    baseline = _run_baseline(project_dir, tuple(sources), runner, progress, adapter, isolated=True)
    if coverage is CoverageAnalysis.OFF:
        return SavedBaseline(baseline.tests)
    _coverage_refusals(runner, marker, coverage, None)
    files = {
        path: (source, adapter.generate_mutants(path, source, catalog))
        for path, source in sources.items()
    }
    _, found = _classification(
        project_dir, files, runner, marker, coverage, baseline.tests, progress, None
    )
    return SavedBaseline(
        baseline.tests,
        SavedCoverage(
            mode=coverage.value,
            selecting=found.selecting,
            test_files=found.test_files,
            order_dependent=found.order_dependent,
            failing=found.failing,
            mutants={
                mutant_key(project_dir, mutant): MutantCoverage(
                    spot=found.spots[path][index],
                    reached=index not in found.missed[path],
                    files=found.selected[path].get(index),
                )
                for path, (_, mutants) in files.items()
                for index, mutant in enumerate(mutants)
            },
        ),
    )


_LINE_ENDING_RE = re.compile(rb"\r\n|\r|\n")


def _line_endings(target: Path) -> list[str]:
    """Each line ending in `target` as it is on disk, in order. Empty when it can't be read."""
    try:
        return [found.decode() for found in _LINE_ENDING_RE.findall(target.read_bytes())]
    except OSError:
        return []


def _byte_order_mark(target: Path) -> str:
    """The mark `target` starts with, to put back on each write, or nothing. Source is read without
    it, because the parser refuses it."""
    try:
        with open(target, "rb") as handle:
            return "\ufeff" if handle.read(3) == codecs.BOM_UTF8 else ""
    except OSError:
        return ""


def _with_endings(text: str, source: str, endings: Sequence[str]) -> str:
    """`text`, which is `source` or one mutant of it, with the line endings `source` has on disk.

    Callers hand us source that was read with `read_text`, which turns every ending into LF. A file
    can mix endings, so each line gets its own back: that is what makes "never leave the project
    mutated" true of the bytes, and keeps a string that spans lines as the author wrote it. A mutant
    edits within one line (`engine.spans`), so its lines match the source's one for one."""
    lines = text.split("\n")
    # The file was unreadable or changed since `source` was read, or the line counts differ.
    if not len(endings) == source.count("\n") == len(lines) - 1:
        return text.replace("\n", "\r\n" if "\r\n" in endings else "\n")
    return "".join(line + ending for line, ending in zip(lines, [*endings, ""], strict=True))


#: How many times to try the final rename before giving up. Windows refuses it while another
#: process holds the destination open (see `_write_source`), and those holders — a virus scanner,
#: a search indexer, an editor reloading the file — let go in milliseconds, so a handful of short
#: retries turn almost every one of them into a non-event.
_REPLACE_ATTEMPTS = 6
#: Seconds to wait after the first failed rename; each further wait grows by this much again, so
#: the whole budget is about a second and a half.
_REPLACE_BACKOFF = 0.1


class SourceWriteFailed(Exception):
    """gdmutant could not write a source file — and did not damage it trying.

    Raised only where the destination is still exactly as it was a moment ago, so this write left
    nothing half-written behind: it is raised *instead of* attempting a write that could.

    That is a promise about the **write**, not about the **run**. `_write_source` runs twice per
    mutant, once to put the mutant in and once to put the original back, and a failure on the
    second one leaves the mutant on disk — whole, readable, and not what the user wrote. So
    "undamaged" can still mean "holding a mutant". Every message raised with this therefore says
    which of the two is sitting there and points at git, and a caller must not report it as
    reassurance that the user's own source survived.
    """


def _replace_with_retry(temp: Path, dest: Path) -> None:
    """Move `temp` onto `dest`, retrying briefly while the destination is locked.

    ``os.replace`` is the atomic step, but on Windows it raises ``PermissionError`` whenever
    another process has the destination open — *even just for reading*, which an editor, an
    antivirus scanner, or the test engine that gdmutant itself just launched all do routinely. On
    POSIX the same call simply succeeds. The retries cover the transient Windows holders; a lock
    that outlasts them lets the error escape, and `_write_source` turns that into a clean refusal
    rather than a write it cannot make safely.
    """
    for attempt in range(_REPLACE_ATTEMPTS - 1):
        try:
            os.replace(temp, dest)
            return
        except PermissionError:
            time.sleep(_REPLACE_BACKOFF * (attempt + 1))
    os.replace(temp, dest)


def _write_source(target: Path, body: str) -> None:
    """Write `body` to `target` as it is, line endings included, or leave `target` untouched.

    `target` is the user's own source file, and a mutation run rewrites it twice per mutant. A
    plain in-place write truncates the file to nothing before putting anything back, so a crash, a
    power cut, or a hard kill landing in that window destroys the file outright — not "left
    holding a mutant", which a reader can see and undo, but left empty or cut off mid-token. The
    window is small and it is hit constantly: the run spends most of its time between those two
    writes.

    So the bytes go to a temporary file beside the target, get flushed all the way to the disk,
    and are then moved onto the target with ``os.replace``. A rename within one directory is a
    single filesystem operation, so at every instant the path holds either the whole old file or
    the whole new one.

    Four details make that hold in practice:

    * The temporary file is created in the target's **own directory**, so the move never crosses a
      filesystem — across one it would degrade to a copy, which is exactly the non-atomic write
      being avoided.
    * A temporary file is created private to its owner, so its permissions are copied from the
      target first; otherwise the rename would quietly tighten the source file's permissions.
    * ``os.replace`` would swap a **symbolic link** for a regular file and leave the file it names
      untouched, so a link is resolved to its destination up front and the real file is the one
      rewritten — matching what a plain in-place write does.
    * A rename needs write permission on the *directory*, not on the file, so it would happily
      replace a file the user marked **read-only** — which a plain write refuses to do. That
      permission is a deliberate instruction, so it is checked first and honoured.

    **There is no degraded path.** Anything that stops the staged write — no room for a temporary
    file, a failed flush, a lock that outlasts the retries — raises `SourceWriteFailed` with the
    destination untouched. An earlier version fell back to writing in place, on the reasoning that
    a write as unsafe as the old one still beat no write at all. That was wrong, and a review
    proved it: one persistent fault, a full disk being the obvious one, hits the staged write and
    the fallback alike, and the fallback had already truncated the file by the time its own write
    failed. A tool promising never to leave your source half-written cannot keep a path that does
    exactly that. Failing loudly with the file intact is the honest answer.
    """
    # Resolve a symlink to the file it points at: the rename below replaces whatever sits at the
    # path it is given, and replacing the link itself would leave the real source unwritten.
    dest = Path(os.path.realpath(target))
    exists = dest.exists()
    if exists and not os.access(dest, os.W_OK):
        # The same disambiguation the other two refusals carry, and needed here for the same
        # reason. This helper is also what restores the original after a mutant, so a file that
        # turns read-only between those two writes fails on the restore, and the mutant is what is
        # left sitting there. Nothing in "is read-only" tells the reader that.
        raise SourceWriteFailed(
            f"{dest} is read-only. gdmutant rewrites the files it mutates, so it will not "
            "silently override that. Make the file writable, or leave it out of the run. "
            "Nothing was written, so the file still holds whatever was in it a moment ago. "
            "If gdmutant had already put a mutant there, the mutant is what is on disk now, "
            "not your original. Restore the file from git before trusting it."
        )
    try:
        handle_fd, temp_name = tempfile.mkstemp(
            dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp"
        )
    except OSError as error:
        # Same care as the rename failure below, and for the same reason: "left untouched" is true
        # of this write, but a reader takes it as a promise about their *original*, and this same
        # helper is what puts the original back after a mutant. Say which of the two is there.
        raise SourceWriteFailed(
            f"could not create a temporary file next to {dest} ({error}), so {dest.name} could "
            "not be rewritten safely. Nothing was written, so the file still holds whatever was "
            "in it a moment ago. If gdmutant had already put a mutant there, the mutant is what "
            "is on disk now, not your original. Restore the file from git before trusting it."
        ) from error
    temp = Path(temp_name)
    try:
        with open(handle_fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(body)
            handle.flush()
            # Push the bytes past the OS cache before the rename: without this the rename can land
            # first and a power cut would expose a file that is atomically... empty.
            os.fsync(handle.fileno())
        if exists:
            shutil.copymode(dest, temp)
        _replace_with_retry(temp, dest)
    except OSError as error:
        # Deliberately NOT "left exactly as it was": true of this write, but a reader takes it as a
        # promise about their *original*, and this same helper is what puts the original back after
        # a mutant. A restore that fails here leaves the mutant on disk, so say that plainly.
        raise SourceWriteFailed(
            f"could not rewrite {dest} ({error}). This write changed nothing, so the file still "
            "holds whatever was in it a moment ago. If gdmutant had already put a mutant there, "
            "the mutant is what is on disk now, not your original. Restore the file from git "
            "before trusting it."
        ) from error
    finally:
        # A successful rename consumed the temporary file; this clears it after a failure.
        temp.unlink(missing_ok=True)


def _run_one(
    project_dir: str,
    path: str,
    source: str,
    mutated: str,
    runner: Runner,
    timeout: float,
    files: tuple[str, ...] | None,
    known: KnownTests | None,
) -> tuple[Verdict, str | None]:
    """One mutant's verdict, and why the run failed if it is `ERROR`, why it never ran if it is
    `INVALID`, or that it was stopped for its memory if it was: write it, run the suite, read the
    result, put the original back.

    `files` restricts the run to those test files (`engine.runner.FileSelecting.run_selected`); it
    is ``None`` for the whole suite, which is every run unless ``--coverage-analysis per-file``
    chose otherwise. Everything after the run is identical either way, deliberately: a selected run
    is a second road to a verdict, and the zero-test backstop and timeout rule below are the ones
    that must not be road-specific.
    """
    target = Path(path)
    # Sample before the first write, while the file still holds the unmutated source.
    endings = _line_endings(target)
    mark = _byte_order_mark(target)
    try:
        _write_source(target, mark + _with_endings(mutated, source, endings))
        try:
            if files is None:
                result = runner.run(project_dir, timeout=timeout)
            else:
                # Only a FileSelecting runner is ever handed a file list: the engine refuses
                # per-file coverage analysis up front for one that is not (`_coverage_plans`).
                assert isinstance(runner, FileSelecting)
                result = runner.run_selected(project_dir, files, timeout=timeout)
        except SuiteOverMemory as stopped:  # a hang that also allocates
            return Verdict.TIMEOUT, stopped.reason
        except SuiteTimeout:
            # The mutation hung the suite — a detection, not a crash. Count it as killed
            # (the schema's Timeout status), distinct from ERROR below.
            return Verdict.TIMEOUT, None
        except Exception as failure:
            if isinstance(failure, CompileFailed) and _names(failure.files, target):
                return Verdict.INVALID, _compile_reason(failure.reasons, target)
            # The runner failed to execute this mutant (e.g. a Godot crash). Tally it as ERROR and
            # carry on — one bad run must not discard the whole pass (FG-4.1).
            return Verdict.ERROR, str(failure) or type(failure).__name__
        if _names(result.uncompiled, target):
            # The tests ran without it, so they say nothing about it.
            return Verdict.INVALID, _compile_reason(result.uncompiled_reasons, target)
        if result.tests == 0 and not result.failed:
            # Zero tests, no failures — the same silent lie the baseline guard refuses, one mutant
            # at a time. The baseline already proved this project collects tests (`_run_baseline`
            # refuses a zero-test baseline), so a mutant run that collects none did not "pass": test
            # collection collapsed, most likely because the mutant broke a file the suites load. A
            # SURVIVED verdict here is a false survivor. ERROR is the honest one — the same verdict
            # a raising runner gets, and it is excluded from the score rather than inflating it.
            #
            # Language-neutral, and the counterpart of the baseline check above: it reads only
            # `SuiteResult.tests`, so it covers any runner whose framework zeroes a run *without*
            # raising. An adapter that can recognise the shape still raises first with a better
            # message (`GutRunner` does); this catches the ones that cannot.
            #
            # Deliberately unreachable for every runner that ships TODAY: both JUnit adapters raise
            # on a zero-test report before returning one, and `CommandRunner` reports `tests=1` for
            # any exit-0 run because an exit code carries no count. It is the backstop a fourth
            # runner inherits without having to know it exists — which is the whole reason the
            # check moved here instead of being copied into a third adapter.
            return Verdict.ERROR, "the run collected 0 tests and reported no failures"
        if known is not None:
            return _per_test_verdict(result, known)
        return (Verdict.KILLED if result.failed else Verdict.SURVIVED), None
    finally:
        interrupted: KeyboardInterrupt | None = None
        while True:  # never leave the project mutated
            try:
                _write_source(target, mark + _with_endings(source, source, endings))
                break
            except KeyboardInterrupt as stopped:  # it can land inside this write, each time
                interrupted = stopped
        if interrupted is not None:
            raise interrupted


def _per_test_verdict(result: SuiteResult, known: KnownTests) -> tuple[Verdict, str | None]:
    """A mutant's verdict from one run, judged per test against a red baseline, in the order of
    docs/decisions/0032. A known-failing test changes nothing."""
    if result.cases_unreadable:
        return Verdict.ERROR, "the report cannot be read per test"
    outcomes = dict(result.cases)
    for triple in sorted(known.passing):
        if outcomes.get(triple) not in (PASSING, FAILING):
            return Verdict.ERROR, (
                "a test that passed in the baseline is missing or skipped: " + " :: ".join(triple)
            )
    if any(outcomes[triple] == FAILING for triple in known.passing):
        return Verdict.KILLED, None
    failing = {triple for triple, outcome in outcomes.items() if outcome == FAILING}
    if unknown := sorted(failing - known.failing):
        # The mutant may have caused it, so surviving would be a guess.
        return Verdict.ERROR, (
            "a failing test neither passed nor failed in the baseline: " + " :: ".join(unknown[0])
        )
    for key, count in sorted(result.unnamed.items()):
        # Any other number, not only a larger one: a known-failing test that now passes can take
        # away as many as a hook adds (docs/decisions/0032).
        if count != known.unnamed.get(key, 0):
            return Verdict.ERROR, (
                "not the same number of failures that name no test as in the baseline, maybe from "
                "a hook such as after_all(): " + " :: ".join(key)
            )
    return Verdict.SURVIVED, None


def _relative_to(file: str, directory: str) -> str:
    """`file` relative to `directory`, with forward slashes, or as given if it is outside it."""
    with suppress(ValueError):
        return resolved(file).relative_to(resolved(directory)).as_posix()
    return file


#: Why an invalid mutant is invalid when nothing better is known.
_NOT_PARSED = "the mutated source did not parse"
_NOT_COMPILED = "the mutated file did not compile"


def _compile_reason(reasons: Mapping[str, str], target: Path) -> str:
    """What the output said about `target`'s own compile error, else a plain statement of it."""
    here = resolved(target)
    for file, reason in reasons.items():
        if reason and resolved(file) == here:
            return reason
    return _NOT_COMPILED


def _names(files: tuple[str, ...], target: Path) -> bool:
    """Whether `files` (absolute paths) include `target`."""
    here = resolved(target)
    return any(resolved(file) == here for file in files)
