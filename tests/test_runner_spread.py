"""`scripts/runner_spread.py` turns a sweep's shard job times into the runner spread.

The `gh` layer needs the network, so no test runs it. These feed the pure functions job lists in
the shape `gh run view --json jobs` returns, and fake the `gh` layer for the walk over runs.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "runner_spread.py"

pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(), reason="scripts/ is not in the sdist, so there is nothing to load"
)


@pytest.fixture(scope="module")
def rs() -> ModuleType:
    spec = importlib.util.spec_from_file_location("runner_spread", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["runner_spread"] = module
    spec.loader.exec_module(module)
    return module


PLAN = "Mutation sweep — plan the shards"


def _job(name: str, seconds: int | None, conclusion: str = "success") -> dict[str, Any]:
    if seconds is None:
        return {"name": name, "startedAt": "", "completedAt": "", "conclusion": conclusion}
    return {
        "name": name,
        "startedAt": "2026-12-01T10:00:00Z",
        "completedAt": f"2026-12-01T10:{seconds // 60:02d}:{seconds % 60:02d}Z",
        "conclusion": conclusion,
    }


def _sweep(*seconds: int) -> list[dict[str, Any]]:
    jobs = [_job("Mutation sweep \u2014 plan the shards", 30)]
    jobs += [_job(f"Mutation sweep \u2014 shard {i}", s) for i, s in enumerate(seconds)]
    jobs.append(_job("Mutation testing (mutmut) \u2014 every mutant judged once", 20))
    return jobs


def test_a_sweep_ratio_is_its_slowest_shard_over_its_fastest(rs: ModuleType) -> None:
    assert rs.sweep_ratio(_sweep(100, 150, 200), 0) == 2.0
    assert rs.sweep_ratio(_sweep(300, 200), 0) == 1.5


def test_a_shard_name_may_carry_more_after_its_number(rs: ModuleType) -> None:
    # GitHub adds a matrix job's values to its name.
    jobs = [_job("Mutation sweep — shard 1 (extra)", 100), _job("shard 2", 150)]
    assert rs.sweep_ratio(jobs, 0) == 1.5


def test_a_job_that_only_ends_in_shard_and_a_number_is_not_a_shard(rs: ModuleType) -> None:
    jobs = _sweep(100, 150) + [_job("reshard 3", 900)]
    assert rs.sweep_ratio(jobs, 0) == 1.5


def test_a_one_shard_sweep_has_a_ratio_of_one(rs: ModuleType) -> None:
    assert rs.sweep_ratio(_sweep(100), 0) == 1.0


def test_two_sweeps_give_their_median_and_maximum(rs: ModuleType) -> None:
    ratios = [rs.sweep_ratio(_sweep(100, 200), 0), rs.sweep_ratio(_sweep(100, 150), 0)]
    assert ratios == [2.0, 1.5]
    assert rs.summarize(ratios) == (1.75, 2.0)


def test_the_median_of_an_odd_count_is_the_middle_one(rs: ModuleType) -> None:
    assert rs.summarize([3.0, 1.0, 2.0]) == (2.0, 3.0)
    assert rs.summarize([1.5]) == (1.5, 1.5)


def test_a_sweep_with_no_shard_jobs_fails_instead_of_counting_zero(rs: ModuleType) -> None:
    only_plan = [_job("Mutation sweep \u2014 plan the shards", 30)]
    with pytest.raises(ValueError, match="no shard jobs"):
        rs.sweep_ratio(only_plan, 0)


def test_a_shard_with_no_times_fails(rs: ModuleType) -> None:
    jobs = _sweep(100, 200) + [_job("Mutation sweep \u2014 shard 9", None)]
    with pytest.raises(ValueError, match="no start or end"):
        rs.sweep_ratio(jobs, 0)


def test_a_zero_length_shard_fails(rs: ModuleType) -> None:
    with pytest.raises(ValueError, match="not positive"):
        rs.sweep_ratio(_sweep(0, 100), 0)


def test_a_shard_missing_either_time_fails(rs: ModuleType) -> None:
    for missing in ("startedAt", "completedAt"):
        shard = _job("Mutation sweep — shard 9", 100)
        shard[missing] = ""
        with pytest.raises(ValueError, match="no start or end"):
            rs.sweep_ratio([*_sweep(100, 200), shard], 0)


def test_a_one_second_shard_counts(rs: ModuleType) -> None:
    assert rs.sweep_ratio(_sweep(1, 2), 0) == 2.0


def test_the_overhead_comes_off_each_shard_before_the_ratio(rs: ModuleType) -> None:
    # 150 and 240 seconds are 1.6 times apart whole, but 60 and 150 once 90 seconds of setup is
    # off each: 2.5, the spread of the time the shard budget divides.
    assert rs.sweep_ratio(_sweep(150, 240), 1.5) == 2.5
    assert rs.sweep_ratio(_sweep(240, 150), 1.5) == 2.5


def test_a_shard_no_longer_than_the_overhead_fails(rs: ModuleType) -> None:
    with pytest.raises(ValueError, match="no longer than the overhead"):
        rs.sweep_ratio(_sweep(90, 200), 1.5)
    with pytest.raises(ValueError, match="'Mutation sweep — shard 1' is no longer"):
        rs.sweep_ratio(_sweep(200, 60), 1.5)
    assert rs.sweep_ratio(_sweep(91, 200), 1.5) == 110.0


def test_collect_takes_the_overhead_off(rs: ModuleType) -> None:
    assert rs.collect([1], lambda _id: _sweep(150, 240), wanted=1, overhead_min=1.5) == [2.5]


def test_the_overhead_default_is_the_shard_overhead_default_in_mutmut_shards(
    rs: ModuleType,
) -> None:
    source = (SCRIPT.parent / "mutmut_shards.py").read_text(encoding="utf-8")
    found = re.findall(r'_env_float\("MUTATION_SHARD_OVERHEAD_MINUTES", ([0-9.]+)\)', source)
    assert len(found) == 1, found
    assert float(found[0]) == rs.OVERHEAD_MINUTES


def test_the_median_ignores_an_outlier(rs: ModuleType) -> None:
    assert rs.summarize([1.0, 1.0, 10.0]) == (1.0, 10.0)


def test_no_ratios_fail(rs: ModuleType) -> None:
    with pytest.raises(ValueError, match="no sweeps"):
        rs.summarize([])


def test_a_run_is_a_sweep_only_when_its_plan_job_ran(rs: ModuleType) -> None:
    assert rs.is_sweep(_sweep(100, 200))
    skipped = [_job("Mutation sweep \u2014 plan the shards", None, "skipped")]
    assert not rs.is_sweep(skipped)
    assert not rs.is_sweep([_job("Mutation testing (mutmut) \u2014 decide", 10)])
    assert not rs.is_sweep([])
    renamed = [_job(PLAN + " (retry)", 30)]
    assert rs.is_sweep(renamed)
    assert not rs.is_sweep([_job("old " + PLAN, 30)])
    assert not rs.is_sweep([_job("Mutation sweep — plan the shard", 30)])


def test_collect_walks_runs_newest_first_and_stops_at_the_wanted_count(rs: ModuleType) -> None:
    runs = {
        1: _sweep(100, 200),
        2: [_job("Mutation sweep \u2014 plan the shards", None, "skipped")],
        3: _sweep(100, 150),
        4: _sweep(100, 300),
    }
    seen: list[int] = []

    def jobs_of(run_id: int) -> list[dict[str, Any]]:
        seen.append(run_id)
        return runs[run_id]

    assert rs.collect([1, 2, 3, 4], jobs_of, wanted=2, overhead_min=0) == [2.0, 1.5]
    assert seen == [1, 2, 3]


def test_collect_fails_when_there_are_fewer_sweeps_than_wanted(rs: ModuleType) -> None:
    with pytest.raises(ValueError, match="found 1 sweeps, wanted 2"):
        rs.collect([1], lambda _id: _sweep(100, 200), wanted=2, overhead_min=0)


def test_collect_fails_when_asked_for_no_sweeps(rs: ModuleType) -> None:
    with pytest.raises(ValueError, match="wanted 0"):
        rs.collect([1], lambda _id: _sweep(100, 200), wanted=0, overhead_min=0)


def test_collect_fails_on_a_sweep_with_no_shards(rs: ModuleType) -> None:
    broken = {1: [_job("Mutation sweep \u2014 plan the shards", 30)]}
    with pytest.raises(ValueError, match="no shard jobs"):
        rs.collect([1], broken.__getitem__, wanted=1, overhead_min=0)


def test_main_prints_the_median_and_maximum(
    rs: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(rs, "list_run_ids", lambda: [7, 8])
    monkeypatch.setattr(rs, "run_jobs", lambda _id: _sweep(100, 200 if _id == 7 else 150))
    assert rs.main(["--sweeps", "2", "--overhead-minutes", "0"]) == 0
    out = capsys.readouterr().out
    assert "median 1.75" in out
    assert "max 2.00" in out
    assert "2 sweeps" in out


def test_main_takes_a_fractional_overhead(
    rs: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Half a minute off 100 and 200 seconds leaves 70 and 170: 2.43.
    monkeypatch.setattr(rs, "list_run_ids", lambda: [7])
    monkeypatch.setattr(rs, "run_jobs", lambda _id: _sweep(100, 200))
    assert rs.main(["--sweeps", "1", "--overhead-minutes", "0.5"]) == 0
    assert "median 2.43" in capsys.readouterr().out


def test_main_defaults_to_ten_sweeps_and_lists_each_ratio(
    rs: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(rs, "list_run_ids", lambda: list(range(10)))
    # 150 and 240 seconds less the default 90 of overhead: 60 and 150, a ratio of 2.5.
    monkeypatch.setattr(rs, "run_jobs", lambda _id: _sweep(150, 240))
    assert rs.main([]) == 0
    out = capsys.readouterr().out
    assert "10 sweeps" in out
    assert "ratios: " + ", ".join(["2.50"] * 10) in out


def test_main_exits_one_when_gh_fails(
    rs: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> list[int]:
        raise RuntimeError("gh is down")

    monkeypatch.setattr(rs, "list_run_ids", broken)
    assert rs.main([]) == 1
    assert "gh is down" in capsys.readouterr().err


def test_main_exits_one_on_an_empty_sweep(
    rs: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(rs, "list_run_ids", lambda: [7])
    monkeypatch.setattr(
        rs, "run_jobs", lambda _id: [_job("Mutation sweep \u2014 plan the shards", 30)]
    )
    assert rs.main(["--sweeps", "1"]) == 1
    assert "no shard jobs" in capsys.readouterr().err


def test_the_gh_layer_parses_what_gh_prints(
    rs: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    kwargs: list[dict[str, Any]] = []

    class Done:
        returncode = 0
        stdout = '[{"databaseId": 5}, {"databaseId": 4}]'
        stderr = ""

    def fake_run(cmd: list[str], **kw: Any) -> Done:
        calls.append(cmd)
        kwargs.append(kw)
        return Done()

    monkeypatch.setattr(rs.subprocess, "run", fake_run)
    assert rs.list_run_ids() == [5, 4]
    Done.stdout = '{"jobs": [{"name": "x"}]}'
    assert rs.run_jobs(5) == [{"name": "x"}]
    assert calls[0] == [
        *["gh", "run", "list", "--repo", "kphutt/gdmutant", "--workflow", "mutation.yml"],
        *["--branch", "main", "--status", "success", "--limit", "100", "--json", "databaseId"],
    ]
    assert calls[1] == ["gh", "run", "view", "5", "--repo", "kphutt/gdmutant", "--json", "jobs"]
    assert kwargs[0]["capture_output"] is True and kwargs[0]["errors"] == "replace"


def test_the_gh_layer_fails_when_gh_fails(rs: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    class Bad:
        returncode = 1
        stdout = ""
        stderr = "no login"

    monkeypatch.setattr(rs.subprocess, "run", lambda *_a, **_k: Bad())
    with pytest.raises(RuntimeError, match="no login"):
        rs.list_run_ids()
