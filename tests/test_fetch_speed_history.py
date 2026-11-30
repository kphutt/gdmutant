"""The fetch script keeps a run only if it really swept.

`scripts/fetch_speed_history.py` needs `gh` and the network, so no test runs it. This checks the one
piece that decides which `main` runs count as sweeps, with the job list of a run that skipped its
sweep (run 46421474690): the plan job is listed as skipped, and the shard matrix is one job named
with its unexpanded template, so no job is a numbered shard. The module skips when `scripts/` is
absent, as it is in an unpacked source distribution.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "fetch_speed_history.py"

pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(), reason="scripts/ is not in the sdist, so there is nothing to load"
)


@pytest.fixture(scope="module")
def fetch() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fetch_speed_history", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["fetch_speed_history"] = module
    spec.loader.exec_module(module)
    return module


RUN = {
    "created_at": "2026-11-30T12:44:12Z",
    "id": 1,
    "head_sha": "da95d6d0000",
    "head_branch": "main",
    "event": "push",
    "conclusion": "success",
}


def _job(name: str, start: str, end: str, conclusion: str = "success") -> dict[str, str]:
    day = "2026-11-30T"
    return {
        "name": name,
        "started_at": day + start + "Z",
        "completed_at": day + end + "Z",
        "conclusion": conclusion,
    }


def _skipped_sweep_jobs(fetch: ModuleType, decide: str) -> list[dict[str, str]]:
    """A run that decided not to sweep: the plan job and the shard template are skipped."""
    return [
        _job("Mutation testing (mutmut) — decide whether to sweep", "12:44:15", "12:49:40", decide),
        _job(fetch.PLAN_JOB, "12:49:41", "12:49:41", "skipped"),
        _job("Mutation sweep — shard ${{ matrix.shard }}", "12:49:42", "12:49:42", "skipped"),
    ]


def test_a_run_that_skipped_its_sweep_gives_no_row(fetch: ModuleType) -> None:
    assert fetch._sharded(RUN, _skipped_sweep_jobs(fetch, "success"), "main-sharded") == []


def test_a_failed_run_that_skipped_its_sweep_gives_no_row(fetch: ModuleType) -> None:
    # The decide job runs the suite when it skips the sweep, and that suite can fail.
    failed = {**RUN, "conclusion": "failure"}
    assert fetch._sharded(failed, _skipped_sweep_jobs(fetch, "failure"), "main-sharded") == []


def test_a_failed_run_whose_plan_job_ran_is_kept(fetch: ModuleType) -> None:
    jobs = [_job(fetch.PLAN_JOB, "02:00:00", "02:05:00", "failure")]
    (row,) = fetch._sharded({**RUN, "conclusion": "failure"}, jobs, "branch-sharded")
    assert (row["run_conclusion"], row["shards"], row["seconds"]) == ("failure", 0, 300)


def test_a_run_with_numbered_shards_gives_one_row(fetch: ModuleType) -> None:
    jobs = [
        _job(fetch.PLAN_JOB, "12:00:00", "12:05:00"),
        _job("Mutation sweep — shard 0", "12:05:01", "12:10:00"),
        _job("Mutation sweep — shard 1", "12:05:01", "12:12:00"),
    ]
    (row,) = fetch._sharded(RUN, jobs, "main-sharded")
    assert (row["seconds"], row["shards"], row["source"]) == (720, 2, "main-sharded")
