"""The leg report: each speed leg with a budget, slowest first, warning when one is over.

Each leg is one timed part of gdmutant's own checks (see docs/speed.md). Its budget is read from
the one place budgets live, the "Budget" column of the leg table in the Speed budgets section of
`gdmutant-notes.md`. Nothing here restates a budget.

Timing is too noisy to gate on (20 back-to-back runs on a loaded Windows machine spread 1.7x to
4.3x), so this report only warns. A leg over its budget prints `WARN` and the report still exits 0.

Where each leg's time comes from:

- The CI legs (the Linux and Windows suites, the live self-tests and the full mutation sweep)
  are read from GitHub Actions job timings on `main`, through `gh api` (GET requests only): the
  newest 3 passing runs in which the leg ran, by the step and job names in `CI_LEGS` below (the
  sweep is timed over its whole run). With no network, no `gh` or no `gh` login, each CI
  leg prints as unavailable with the reason, and the report goes on.
- The local suite legs are measured on this machine, with no network: `--suite` runs the whole
  suite serially 3 times (`python -m pytest -q`, a few minutes) and takes the median. Without
  `--suite` they print as not measured, because a report that ran the suite three times on every
  call would be the slowest thing in the gate. Each local leg names the platform it is for (the
  Linux one on Linux, the Windows dev machine one on Windows); on any other platform it prints as
  not measured here.
- A local timed sample from `scripts/benchmark.py`: the `run` and `run-jobs4` scenarios on the
  corpus file, repeat 3, about a second. It has no budget, so it is printed after the legs as a
  trend signal, never judged.

Each judged leg prints its budget, the median of 3 and `ok` or `WARN`. A leg with fewer than 3
runs is not judged: it prints as unavailable with what was found.

Usage, from the repo root:

    uv run python scripts/speed.py            # CI legs, the local sample, local suite legs listed
    uv run python scripts/speed.py --suite    # also time the local suite leg, 3 serial runs

Exit codes: 0 when the report printed, a slow leg and an unavailable CI leg included. 1 when the
local sample or a timed suite run crashed or failed, since a number from a broken run means
nothing. 2 when the budget table cannot be read: no leg table, a Budget cell that is neither
`at most N s`, `at most N min` nor `measurement only`, a leg here with no row, or a budgeted row no
leg here reads, so a new budget cannot drop out of the report unseen.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:  # the two sibling scripts below, also when loaded by a test
    sys.path.insert(0, str(SCRIPTS))

from fetch_speed_history import (  # noqa: E402
    API,
    MAIN_LEGS,
    PLAN_JOB,
    _secs,
    _when,
    find_job,
    step_seconds,
)

NOTES = REPO / "gdmutant-notes.md"
RUNS = 3  # the median of at least 3 runs, the rule every budget is judged by
SCAN = 30  # how many recent passing runs of each workflow to look through for a leg's 3
SAMPLE_SCENARIOS = ("run", "run-jobs4")

#: Exit codes.
EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_BAD_TABLE = 2


class BudgetError(Exception):
    """The budget table cannot be read, or does not match the legs this report knows."""


class Unavailable(Exception):
    """CI timings could not be read: no `gh`, no login, no network, or an unreadable answer."""


@dataclass(frozen=True)
class Leg:
    """One budgeted leg: the start of its row's Leg cell, and where its time comes from."""

    key: str
    row: str
    source: str  # "ci" or "local"
    platform: str = ""  # for a local leg, the `sys.platform` it is measured on


#: Each step-timed CI leg -> (workflow, job name, step name). The live Windows legs are here and not
#: in MAIN_LEGS, because the history that script collects ended before those jobs existed.
CI_LEGS = {
    **MAIN_LEGS,
    "windows-gdunit4": (
        "CI",
        "Self-test on Windows (GdUnit4)",
        "Live self-test (Windows)",
    ),
    "windows-gut": ("CI", "Self-test on Windows (GUT)", "Live self-test (Windows)"),
    "windows-parallel": (
        "CI",
        "Self-test on Windows (parallel determinism)",
        "Live self-test (Windows)",
    ),
}

LEGS = (
    Leg("sweep", "Full mutation sweep", "ci"),
    Leg("suite-linux", "Test suite, Linux CI", "ci"),
    Leg("suite-windows", "Test suite, Windows CI", "ci"),
    Leg("selftest-gdunit4", "Real-Godot self-test, GdUnit4", "ci"),
    Leg("selftest-gut", "Real-Godot self-test, GUT", "ci"),
    Leg("windows-gdunit4", "Live self-test on Windows, GdUnit4", "ci"),
    Leg("windows-gut", "Live self-test on Windows, GUT", "ci"),
    Leg("windows-parallel", "Live self-test on Windows, parallel determinism", "ci"),
    Leg("local-linux", "Test suite, local (serial, Linux)", "local", "linux"),
    Leg("local-windows", "Test suite, local (Windows dev machine", "local", "win32"),
)

_BUDGET = re.compile(r"at most (\d+(?:\.\d+)?) (s|min)\b")
_NO_BUDGET = "measurement only"


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def parse_budgets(text: str) -> list[tuple[str, float | None]]:
    """Each row of the leg table as (its Leg cell, its budget in seconds, or None for no budget).

    The leg table is the one whose header has both a `Leg` and a `Budget` column. A Budget cell
    must start with `at most N s`, `at most N min` or `measurement only`; anything else raises,
    rather than reading a budget written some other way as no budget."""
    lines = text.splitlines()
    headers = [
        i
        for i, line in enumerate(lines)
        if line.startswith("|") and {"Leg", "Budget"} <= set(_cells(line))
    ]
    if len(headers) != 1:
        raise BudgetError(
            f"expected one leg table with Leg and Budget columns, found {len(headers)}"
        )
    start = headers[0]
    columns = _cells(lines[start])
    leg_at, budget_at = columns.index("Leg"), columns.index("Budget")
    rows: list[tuple[str, float | None]] = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        cells = _cells(line)
        if len(cells) != len(columns):
            raise BudgetError(f"a leg row has {len(cells)} cells, not {len(columns)}: {line[:80]}")
        leg, budget = cells[leg_at], cells[budget_at]
        if budget.startswith(_NO_BUDGET):
            rows.append((leg, None))
            continue
        match = _BUDGET.match(budget)
        if not match:
            raise BudgetError(f"leg {leg!r}: cannot read the budget {budget[:60]!r}")
        value = float(match.group(1))
        rows.append((leg, value * 60 if match.group(2) == "min" else value))
    if not rows:
        raise BudgetError("the leg table has no rows")
    return rows


def budgets_for(
    rows: list[tuple[str, float | None]], legs: tuple[Leg, ...] = LEGS
) -> dict[str, tuple[str, float]]:
    """Each leg's key to (its row's Leg cell, its budget in seconds).

    Every leg must match exactly one row, and that row must have a budget. Every row with a budget
    must be matched by a leg, so a budget added to the table without a source here fails loudly."""
    found: dict[str, tuple[str, float]] = {}
    claimed: set[str] = set()
    for leg in legs:
        matches = [(name, budget) for name, budget in rows if name.startswith(leg.row)]
        if len(matches) != 1:
            raise BudgetError(f"leg {leg.row!r} matches {len(matches)} rows of the table, not 1")
        name, budget = matches[0]
        if budget is None:
            raise BudgetError(f"leg {leg.row!r} has no budget in the table")
        found[leg.key] = (name, budget)
        claimed.add(name)
    unread = [name for name, budget in rows if budget is not None and name not in claimed]
    if unread:
        raise BudgetError(f"budgeted rows this report has no source for: {unread}")
    return found


@dataclass
class LegTime:
    """One leg's line in the report."""

    name: str
    budget: float
    samples: list[float]
    note: str = ""  # why the leg is not judged, when it is not

    @property
    def median(self) -> float | None:
        if self.note or len(self.samples) < RUNS:
            return None
        return statistics.median(self.samples[:RUNS])

    @property
    def status(self) -> str:
        median = self.median
        if median is None:
            return "-"
        return "WARN" if median > self.budget else "ok"


def order(times: list[LegTime]) -> list[LegTime]:
    """Judged legs slowest first, then the legs with no median, in table order."""
    judged = [(median, t) for t in times if (median := t.median) is not None]
    rest = [t for t in times if t.median is None]
    return [t for _, t in sorted(judged, key=lambda pair: -pair[0])] + rest


def _fmt(seconds: float, budget: float) -> str:
    """A time in the unit its leg's budget reads best in: minutes for a budget over 10 minutes."""
    return f"{seconds / 60:.1f} min" if budget > 600 else f"{seconds:.0f} s"


def render(times: list[LegTime]) -> list[str]:
    """The report's lines: one per leg, slowest first, then the legs over budget, slowest first."""
    width = max(len(t.name) for t in times)
    lines = [f"{'leg':{width}}  {'budget':>8}  {'median of 3':>11}  status"]
    ordered = order(times)
    for t in ordered:
        budget = _fmt(t.budget, t.budget)
        median = t.median
        if median is None:
            shown = ", ".join(_fmt(s, t.budget) for s in t.samples)
            why = t.note or f"only {len(t.samples)} run(s) found ({shown}), need {RUNS}"
            lines.append(f"{t.name:{width}}  {budget:>8}  {'-':>11}  -  {why}")
            continue
        runs = ", ".join(_fmt(s, t.budget) for s in t.samples[:RUNS])
        middle = _fmt(median, t.budget)
        lines.append(f"{t.name:{width}}  {budget:>8}  {middle:>11}  {t.status}  ({runs})")
    over = [t.name for t in ordered if t.status == "WARN"]
    if over:
        lines.append(f"WARN: {len(over)} leg(s) over budget, slowest first: {', '.join(over)}")
    else:
        lines.append("No judged leg is over its budget.")
    return lines


# --- CI legs, from GitHub Actions job timings ------------------------------------------------


def gh_get(path: str, run: Callable[..., Any] = subprocess.run) -> Any:
    """One GET from the GitHub API through `gh`, or Unavailable with the reason."""
    try:
        out = run(
            ["gh", "api", path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except FileNotFoundError:
        raise Unavailable("gh is not installed") from None
    except subprocess.TimeoutExpired:
        raise Unavailable("gh api took over 60 s") from None
    if out.returncode != 0:
        reason = (out.stderr or "").strip().splitlines()
        raise Unavailable(
            f"gh api failed: {reason[0] if reason else 'exit ' + str(out.returncode)}"
        )
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        raise Unavailable("gh api returned something that is not JSON") from None


def _passing_runs(get: Callable[[str], Any], workflow: str) -> list[dict[str, Any]]:
    """The newest passing push or schedule runs of `workflow` on main, newest first."""
    found = get(
        f"{API}/actions/workflows/{workflow}/runs?branch=main&status=success&per_page={SCAN}"
    )["workflow_runs"]
    kept = [r for r in found if r["event"] in ("push", "schedule")]
    return sorted(kept, key=lambda r: _when(r["created_at"]), reverse=True)


def _jobs(get: Callable[[str], Any], run: dict[str, Any]) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = get(
        f"{API}/actions/runs/{run['id']}/jobs?per_page=100&filter=latest"
    )["jobs"]
    return jobs


def sweep_seconds(jobs: list[dict[str, Any]]) -> int | None:
    """A sharded sweep's time, first job start to last job end, or None when the run did not sweep
    (no plan job, or a plan job that did not pass)."""
    plan = next((j for j in jobs if j["name"].startswith(PLAN_JOB)), None)
    if plan is None or plan.get("conclusion") != "success":
        return None
    started = [j["started_at"] for j in jobs if j.get("started_at")]
    ended = [j["completed_at"] for j in jobs if j.get("completed_at")]
    if not started or not ended:
        return None
    return _secs(min(started, key=_when), max(ended, key=_when))


def ci_samples(get: Callable[[str], Any]) -> dict[str, list[float]]:
    """Each CI leg's times on its newest passing runs on main, newest first, at most RUNS each."""
    samples: dict[str, list[float]] = {leg: [] for leg in (*CI_LEGS, "sweep")}
    for run in _passing_runs(get, "ci.yml"):
        if all(len(samples[leg]) >= RUNS for leg in CI_LEGS):
            break
        jobs = _jobs(get, run)
        for leg, (_, job_name, step) in CI_LEGS.items():
            if len(samples[leg]) >= RUNS:
                continue
            job = find_job(jobs, job_name)
            seconds = step_seconds(job, step) if job else None
            if seconds is not None:
                samples[leg].append(float(seconds))
    for run in _passing_runs(get, "mutation.yml"):
        if len(samples["sweep"]) >= RUNS:
            break
        seconds = sweep_seconds(_jobs(get, run))
        if seconds is not None:
            samples["sweep"].append(float(seconds))
    return samples


# --- Local legs, measured on this machine ----------------------------------------------------


def time_suite(
    run: Callable[..., Any] = subprocess.run, clock: Callable[[], float] = time.perf_counter
) -> list[float]:
    """The whole suite, serially, RUNS times. Raises when a run fails, so no time of a broken suite
    is ever reported."""
    times = []
    for _ in range(RUNS):
        start = clock()
        out = run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=REPO)
        times.append(clock() - start)
        if out.returncode != 0:
            raise RuntimeError(
                f"the suite failed (exit {out.returncode}), so its time means nothing"
            )
    return times


def local_times(
    legs: tuple[Leg, ...],
    budgets: dict[str, tuple[str, float]],
    suite: bool,
    platform: str = sys.platform,
    timer: Callable[[], list[float]] | None = None,
) -> list[LegTime]:
    """The local legs' lines. Only the leg for this platform is timed, and only with `suite`.
    `timer` defaults to `time_suite`, looked up when called so a test can replace it."""
    times = []
    for leg in legs:
        if leg.source != "local":
            continue
        name, budget = budgets[leg.key]
        if not platform.startswith(leg.platform):
            times.append(
                LegTime(name, budget, [], f"not measured here: it is a {leg.platform} leg")
            )
        elif not suite:
            times.append(LegTime(name, budget, [], "not measured: pass --suite (3 serial runs)"))
        else:
            times.append(LegTime(name, budget, (timer or time_suite)()))
    return times


def ci_times(
    legs: tuple[Leg, ...], budgets: dict[str, tuple[str, float]], get: Callable[[str], Any]
) -> list[LegTime]:
    """The CI legs' lines. When the timings cannot be read, every CI leg says why."""
    try:
        samples = ci_samples(get)
        note = ""
    except Unavailable as err:
        samples, note = {}, f"unavailable: {err}"
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        samples, note = {}, f"unavailable: an unexpected answer from GitHub ({err!r})"
    return [
        LegTime(*budgets[leg.key], samples.get(leg.key, []), note)
        for leg in legs
        if leg.source == "ci"
    ]


def local_sample() -> list[str]:
    """The benchmark's engine loop on the corpus file, serial and with 4 jobs, repeat 3."""
    import benchmark

    (corpus,) = benchmark.workloads(())
    lines = [f"Local timed sample (scripts/benchmark.py, {corpus.name}, repeat {RUNS}; no budget):"]
    for scenario in SAMPLE_SCENARIOS:
        result = benchmark.measure(scenario, corpus, RUNS)
        runs = ", ".join(f"{t:.3f} s" for t in result.times)
        lines.append(f"  {scenario:10} median {result.median:.3f} s  ({runs})")
    return lines


def main(argv: list[str] | None = None, get: Callable[[str], Any] = gh_get) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--suite", action="store_true", help="time this platform's local suite leg, 3 serial runs"
    )
    args = parser.parse_args(argv)
    try:
        budgets = budgets_for(parse_budgets(NOTES.read_text(encoding="utf-8")))
    except (BudgetError, OSError) as err:
        print(f"speed: cannot read the budgets in {NOTES.name}: {err}", file=sys.stderr)
        return EXIT_BAD_TABLE
    times = ci_times(LEGS, budgets, get)
    try:
        times += local_times(LEGS, budgets, args.suite)
        sample = local_sample()
    except Exception as err:  # a crashed local run: report it, never a number from it
        print(f"speed: a local timing run failed: {err}", file=sys.stderr)
        return EXIT_RUN_FAILED
    print("\n".join(render(times)))
    print()
    print("\n".join(sample))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
