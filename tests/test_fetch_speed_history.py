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


_LOG = "noise 5/12\nmutmut 1500/2000\nmutmut 2000/2000\n"


def test_a_log_fetch_that_fails_once_still_gives_counts(fetch: ModuleType) -> None:
    calls: list[str] = []
    waits: list[float] = []

    def flaky(path: str) -> str:
        calls.append(path)
        if len(calls) == 1:
            raise RuntimeError("gh api failed: HTTP 502")
        return _LOG

    assert fetch.mutant_count(7, fetch=flaky, sleep=waits.append) == ("2000", "2000")
    assert len(calls) == 2 and waits == [2.0]


def test_a_log_fetch_that_always_fails_raises_instead_of_blanking(fetch: ModuleType) -> None:
    calls: list[str] = []
    waits: list[float] = []

    def down(path: str) -> str:
        calls.append(path)
        raise RuntimeError("gh api failed: HTTP 502")

    with pytest.raises(RuntimeError, match="no row is written"):
        fetch.mutant_count(7, fetch=down, sleep=waits.append)
    assert len(calls) == fetch.LOG_TRIES
    assert waits == [2.0, 4.0, 8.0]


@pytest.mark.parametrize("status", ["404", "410"])
def test_a_log_github_no_longer_keeps_gives_blanks_without_retrying(
    fetch: ModuleType, status: str
) -> None:
    calls: list[str] = []

    def gone(path: str) -> str:
        calls.append(path)
        raise RuntimeError(f"gh api failed: gh: Not Found (HTTP {status})")

    assert fetch.mutant_count(7, fetch=gone, sleep=lambda _s: None) == ("", "")
    assert len(calls) == 1


def test_main_exits_non_zero_and_writes_nothing_when_collection_fails(
    fetch: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def boom() -> None:
        raise RuntimeError("log fetch failed")

    monkeypatch.setattr(fetch, "collect", boom)
    monkeypatch.setattr(fetch, "DATA", tmp_path)
    assert fetch.main() == 1
    assert list(tmp_path.iterdir()) == []


def test_a_sweep_row_is_never_written_with_a_blank_count(
    fetch: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gh(path: str, *, raw: bool = False) -> object:
        if path.endswith("/logs"):
            assert raw, "a job log is text, so it is fetched raw"
            raise RuntimeError(f"gh api {path} failed: HTTP 502")
        return []

    monkeypatch.setattr(fetch, "gh", gh)
    monkeypatch.setattr(fetch, "LOG_BACKOFF", 0.0)
    step = {
        "name": fetch.SWEEP_STEP,
        "conclusion": "success",
        "started_at": "2026-10-01T00:00:00Z",
        "completed_at": "2026-10-01T00:10:00Z",
    }
    job = {"id": 7, "name": fetch.SWEEP_JOB, "steps": [step]}
    with pytest.raises(RuntimeError, match="no row is written"):
        fetch._one_runner(RUN, [job], "main")
