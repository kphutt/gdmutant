"""Re-collect the speed report's CSVs in `docs/data/` from the GitHub Actions API.

Read only: it calls `gh api` (GET requests only) and writes the CSVs. It needs a logged-in `gh`
and network access, so no test runs it; `tests/test_plot_speed_history.py` checks only what is
drawn and quoted from the CSVs it writes. After running it, redraw the charts:

    uv run python scripts/fetch_speed_history.py
    uv run python scripts/plot_speed_history.py

What it collects, for the report's fixed window (`SINCE` to `UNTIL`, UTC):

- Each main-branch leg: every completed `CI` run on `main` from a push or a schedule in which the
  leg's step ran (it started and ended). `seconds` is that step's end minus its start.
- The sweep on `main`: the same for the `Mutation` workflow's `Run mutmut (report mode)` step,
  plus the highest `tested/total` mutant count its job log shows, and whether GitHub stopped the
  job at its time limit. From #423 on, a `main` run with a plan job is a sharded sweep instead: it
  is timed from the first job's start to the last job's end, like the sharded branch runs, with
  `source` `main-sharded`. A `main` run with no plan job goes the one-runner way and is recorded
  if its step ran.
- The sweep on two branches, from `workflow_dispatch` runs: `gm53-mutmut-cache` (one runner, the
  same step) and `gm53-shard` (several shards, timed from the first job's start to the last job's
  end; `wait_seconds` is the run's creation to its first job's start).

Runs that were cancelled or failed are kept, with their conclusion, so nothing that started is
dropped, with one exception: a run whose plan job was skipped decided not to sweep, so it is not
a sweep and is skipped. A branch that has since been deleted still has its
runs; a log GitHub no longer keeps (after 90 days) leaves the mutant columns empty.
"""

from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "docs" / "data"
API = "repos/kphutt/gdmutant"
SINCE = "2026-10-01T00:00:00Z"
UNTIL = "2026-12-07T11:30:00Z"

#: leg -> (workflow name, job name, step name)
MAIN_LEGS = {
    "suite-linux": ("CI", "Verify (ubuntu-24.04)", "Tests + coverage"),
    "suite-windows": ("CI", "Verify (windows-2025)", "Tests + coverage"),
    "selftest-gdunit4": (
        "CI",
        "Self-test (real Godot) [worker] (4.7.2)",
        "Live self-test (real Godot)",
    ),
    "selftest-gut": (
        "CI",
        "Self-test (real Godot + GUT) [worker]",
        "Live self-test (real Godot + GUT)",
    ),
}
SWEEP_JOB = "Mutation testing (mutmut)"  # job names start with this; the rest changed over time
SWEEP_STEP = "Run mutmut (report mode)"
PLAN_JOB = "Mutation sweep — plan the shards"  # present only in a sharded sweep
ONE_RUNNER_BRANCH = "gm53-mutmut-cache"
SHARDED_BRANCH = "gm53-shard"

LEG_FIELDS = ["date_utc", "run_id", "head_sha", "event", "run_conclusion", "seconds"]
SWEEP_FIELDS = [
    "date_utc",
    "run_id",
    "head_sha",
    "branch",
    "event",
    "run_conclusion",
    "seconds",
    "mutants_tested",
    "mutants_total",
    "timed_out",
    "source",
    "wait_seconds",
    "shards",
]


def gh(path: str, *, raw: bool = False) -> Any:
    """One GET from the GitHub API through `gh`."""
    out = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if out.returncode != 0:
        raise RuntimeError(f"gh api {path} failed: {out.stderr.strip()}")
    return out.stdout if raw else json.loads(out.stdout)


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _secs(start: str | None, end: str | None) -> int | None:
    if not start or not end:
        return None
    return int((_when(end) - _when(start)).total_seconds())


def runs(**query: str) -> list[dict[str, Any]]:
    """Every completed workflow run in the window matching `query`, oldest first."""
    found: list[dict[str, Any]] = []
    page = 1
    while True:
        params = "&".join(f"{k}={v}" for k, v in query.items())
        batch = gh(
            f"{API}/actions/runs?{params}&created={SINCE}..{UNTIL}"
            f"&status=completed&per_page=100&page={page}"
        )["workflow_runs"]
        found += batch
        if len(batch) < 100:
            return sorted(found, key=lambda r: r["created_at"])
        page += 1


def jobs(run_id: int) -> list[dict[str, Any]]:
    return gh(f"{API}/actions/runs/{run_id}/jobs?per_page=100&filter=latest")["jobs"]


#: Earlier names of a leg's job, so runs from before a rename still count. The GdUnit4 worker
#: became a matrix over Godot versions, and GitHub adds a matrix job's values to its name; the
#: leg times the latest version's cell, which before the matrix was the whole job.
FORMER_JOB_NAMES = {
    "Self-test (real Godot) [worker] (4.7.2)": ("Self-test (real Godot) [worker]",),
}


def find_job(jobs: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """The job called `name`, or by one of its `FORMER_JOB_NAMES`, or None."""
    names = (name, *FORMER_JOB_NAMES.get(name, ()))
    return next((j for j in jobs if j["name"] in names), None)


def step_seconds(job: dict[str, Any], step: str) -> int | None:
    for item in job.get("steps") or []:
        if item["name"] == step and item.get("conclusion") != "skipped":
            return _secs(item.get("started_at"), item.get("completed_at"))
    return None


LOG_TRIES = 4  # one fetch plus three retries
LOG_BACKOFF = 2.0  # seconds before the first retry; doubles each time
_GONE = re.compile(r"\bHTTP (?:404|410)\b")  # GitHub keeps a job log 90 days, then drops it


def mutant_count(
    job_id: int,
    fetch: Callable[[str], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """The highest `tested/total` progress count in a job's log.

    A log GitHub has dropped (404 or 410) gives two blanks, which the module docstring promises.
    Any other failed fetch is retried `LOG_TRIES` times in all, then raises: a row whose log
    should have counts never gets a blank.
    """
    get = fetch or (lambda path: gh(path, raw=True))
    path = f"{API}/actions/jobs/{job_id}/logs"
    for attempt in range(LOG_TRIES):
        try:
            log = get(path)
            break
        except RuntimeError as err:
            if _GONE.search(str(err)):
                return "", ""
            if attempt == LOG_TRIES - 1:
                raise RuntimeError(
                    f"job {job_id}: log fetch failed {LOG_TRIES} times, so no row is written "
                    f"with a blank count; last error: {err}"
                ) from err
            sleep(LOG_BACKOFF * 2**attempt)
    best: tuple[int, int] | None = None
    for tested, total in re.findall(r"\b(\d+)/(\d+)\b", log):
        a, b = int(tested), int(total)
        if 1000 <= b <= 100_000 and a <= b and (best is None or a > best[0]):
            best = (a, b)
    return (str(best[0]), str(best[1])) if best else ("", "")


def hit_time_limit(job_id: int) -> bool:
    notes = gh(f"{API}/check-runs/{job_id}/annotations")
    return any("maximum execution time" in (n.get("message") or "") for n in notes)


def _base(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "date_utc": run["created_at"],
        "run_id": run["id"],
        "head_sha": run["head_sha"][:7],
        "branch": run["head_branch"],
        "event": run["event"],
        "run_conclusion": run["conclusion"] or "",
    }


def collect() -> dict[str, list[dict[str, Any]]]:
    main_runs = [r for r in runs(branch="main") if r["event"] in ("push", "schedule")]
    tables: dict[str, list[dict[str, Any]]] = {leg: [] for leg in MAIN_LEGS}
    sweep: list[dict[str, Any]] = []
    for run in main_runs:
        if run["name"] not in ("CI", "Mutation"):
            continue
        run_jobs = jobs(run["id"])
        if run["name"] == "CI":
            for leg, (_, job_name, step) in MAIN_LEGS.items():
                job = find_job(run_jobs, job_name)
                seconds = step_seconds(job, step) if job else None
                if seconds is not None:
                    tables[leg].append({**_base(run), "seconds": seconds})
            continue
        if any(j["name"].startswith(PLAN_JOB) for j in run_jobs):
            sweep += _sharded(run, run_jobs, "main-sharded")
        else:
            sweep += _one_runner(run, run_jobs, "main")
    for run in runs(branch=ONE_RUNNER_BRANCH, event="workflow_dispatch"):
        if run["name"] == "Mutation":
            sweep += _one_runner(run, jobs(run["id"]), "branch-one-runner")
    for run in runs(branch=SHARDED_BRANCH, event="workflow_dispatch"):
        if run["name"] == "Mutation":
            sweep += _sharded(run, jobs(run["id"]), "branch-sharded")
    tables["sweep"] = sorted(sweep, key=lambda r: r["date_utc"])
    return tables


def _one_runner(run: dict[str, Any], run_jobs: list[dict[str, Any]], source: str) -> list[dict]:
    job = next((j for j in run_jobs if j["name"].startswith(SWEEP_JOB)), None)
    seconds = step_seconds(job, SWEEP_STEP) if job else None
    if job is None or seconds is None:
        return []
    tested, total = mutant_count(job["id"])
    row = {
        **_base(run),
        "seconds": seconds,
        "mutants_tested": tested,
        "mutants_total": total,
        "timed_out": "yes" if hit_time_limit(job["id"]) else "no",
        "source": source,
    }
    return [row]


def _sharded(run: dict[str, Any], run_jobs: list[dict[str, Any]], source: str) -> list[dict]:
    started = [j["started_at"] for j in run_jobs if j.get("started_at")]
    ended = [j["completed_at"] for j in run_jobs if j.get("completed_at")]
    if not started or not ended:
        return []
    first, last = min(started, key=_when), max(ended, key=_when)
    shards = [j for j in run_jobs if re.search(r"\bshard \d+", j["name"])]
    # A skipped plan job means the run decided not to sweep, whatever its conclusion (the decide
    # job runs the suite instead, and that suite can fail). A plan job that ran and failed is kept,
    # like every other failed run.
    plan = next((j for j in run_jobs if j["name"].startswith(PLAN_JOB)), None)
    if plan is not None and plan.get("conclusion") == "skipped":
        return []
    return [
        {
            **_base(run),
            "seconds": _secs(first, last),
            "timed_out": "no",
            "source": source,
            "wait_seconds": _secs(run["created_at"], first),
            "shards": len(shards),
        }
    ]


def write(name: str, fields: list[str], rows: list[dict[str, Any]]) -> None:
    with (DATA / f"speed-{name}.csv").open("w", encoding="utf-8", newline="\n") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fields})


def main() -> int:
    try:
        tables = collect()
    except RuntimeError as err:
        print(f"fetch_speed_history: stopped, no CSV written: {err}", file=sys.stderr)
        return 1
    for leg in MAIN_LEGS:
        write(leg, LEG_FIELDS, tables[leg])
    write("sweep", SWEEP_FIELDS, tables["sweep"])
    for name, rows in tables.items():
        print(f"speed-{name}.csv: {len(rows)} runs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
