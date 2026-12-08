"""Measure the runner spread of a sweep: its slowest shard over its fastest.

The median over several sweeps is what `MUTATION_RUNNER_SPREAD` is set to.

Read only: it calls `gh run list` and `gh run view` and prints the median and the maximum over the
last finished sweeps of `mutation.yml` on `main`. It needs a logged-in `gh` and network access, so
no test runs that layer; `tests/test_runner_spread.py` feeds the pure functions job lists.

    uv run python scripts/runner_spread.py [--sweeps 10]

A run whose plan job did not run is not a sweep and is skipped by name. A sweep with no shard jobs
fails the script instead of counting as zero.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

REPO = "kphutt/gdmutant"
WORKFLOW = "mutation.yml"
PLAN_JOB = "Mutation sweep \u2014 plan the shards"
LOOKBACK = 100  # finished runs listed; most `main` runs do not sweep


def gh(args: list[str]) -> Any:
    """One read-only call to `gh`, its JSON parsed."""
    out = subprocess.run(
        ["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if out.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {out.stderr.strip()}")
    return json.loads(out.stdout)


def list_run_ids() -> list[int]:
    """Finished successful `main` runs of the mutation workflow, newest first."""
    runs = gh(
        ["run", "list", "--repo", REPO, "--workflow", WORKFLOW, "--branch", "main"]
        + ["--status", "success", "--limit", str(LOOKBACK), "--json", "databaseId"]
    )
    return [r["databaseId"] for r in runs]


def run_jobs(run_id: int) -> list[dict[str, Any]]:
    return gh(["run", "view", str(run_id), "--repo", REPO, "--json", "jobs"])["jobs"]


def is_sweep(jobs: list[dict[str, Any]]) -> bool:
    plan = next((j for j in jobs if j["name"].startswith(PLAN_JOB)), None)
    return plan is not None and plan.get("conclusion") != "skipped"


def _seconds(job: dict[str, Any]) -> float:
    if not job.get("startedAt") or not job.get("completedAt"):
        raise ValueError(f"shard job {job['name']!r} has no start or end time")
    start = datetime.fromisoformat(job["startedAt"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(job["completedAt"].replace("Z", "+00:00"))
    seconds = (end - start).total_seconds()
    if seconds <= 0:
        raise ValueError(f"shard job {job['name']!r} took {seconds} seconds, not positive")
    return seconds


def sweep_ratio(jobs: list[dict[str, Any]]) -> float:
    """The slowest shard's time over the fastest shard's, for one sweep's job list."""
    shards = [j for j in jobs if re.search(r"\bshard \d+", j["name"])]
    if not shards:
        raise ValueError("sweep has no shard jobs")
    times = [_seconds(j) for j in shards]
    return max(times) / min(times)


def summarize(ratios: Sequence[float]) -> tuple[float, float]:
    if not ratios:
        raise ValueError("no sweeps to summarize")
    return statistics.median(ratios), max(ratios)


def collect(
    run_ids: Sequence[int], jobs_of: Callable[[int], list[dict[str, Any]]], wanted: int
) -> list[float]:
    """Ratios of the first `wanted` sweeps among `run_ids` (newest first)."""
    ratios: list[float] = []
    for run_id in run_ids:
        jobs = jobs_of(run_id)
        if not is_sweep(jobs):
            continue
        ratios.append(sweep_ratio(jobs))
        if len(ratios) == wanted:
            return ratios
    raise ValueError(f"found {len(ratios)} sweeps, wanted {wanted}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sweeps", type=int, default=10, help="how many sweeps to measure")
    args = parser.parse_args(argv)
    try:
        ratios = collect(list_run_ids(), run_jobs, args.sweeps)
        median, highest = summarize(ratios)
    except (ValueError, RuntimeError) as err:
        print(f"runner_spread: {err}", file=sys.stderr)
        return 1
    print(f"{len(ratios)} sweeps: median {median:.2f}, max {highest:.2f}")
    print("ratios: " + ", ".join(f"{r:.2f}" for r in ratios))
    return 0


if __name__ == "__main__":
    sys.exit(main())
