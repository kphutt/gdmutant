"""The leg report (`scripts/speed.py`): reading the budgets, judging each leg, and the CI timings.

No test here touches the network or runs `gh`: every GitHub answer is a fixture handed in as the
`get` function, and a missing `gh` is a fake `subprocess.run` that raises. The module skips when
`scripts/` is absent, as it is in an unpacked source distribution.
"""

from __future__ import annotations

import importlib.util
import re
import runpy
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "speed.py"

pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(), reason="scripts/ is not in the sdist, so there is nothing to load"
)


@pytest.fixture(scope="module")
def speed() -> ModuleType:
    spec = importlib.util.spec_from_file_location("speed", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["speed"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def no_real_suite_run(
    speed: ModuleType, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """No test may time the real suite, three whole runs of it, except the tests of the timer
    itself, which hand it a fake `run`."""
    if request.node.name.startswith("test_time_suite_"):
        return

    def refuse() -> list[float]:
        raise AssertionError("a test reached the real suite timer")

    monkeypatch.setattr(speed, "time_suite", refuse)


TABLE = """\
## Speed budgets

Some text | with a pipe that is not a table row.

| Leg | Now | Budget | Guarded by |
|---|---|---|---|
| Sweep, one runner | 12 min | at most 20 min and at most 3 timeouts | a cap |
| Cost per run | 2 s | measurement only | none |
| Suite, Linux CI | 39 s | at most 60 s | the ratchet |
| Suite, local | not recorded | at most 100 s, the same as Windows CI | the ratchet |
| Cost per mutant | 1.35 s | measurement only, not a budgeted leg | none |

## Features done
| Not | a | leg | table |
"""


def _legs(speed: ModuleType) -> tuple[Any, ...]:
    return (
        speed.Leg("sweep", "Sweep", "ci"),
        speed.Leg("suite-linux", "Suite, Linux CI", "ci"),
        speed.Leg("local", "Suite, local", "local", "win32"),
    )


# --- The budget table --------------------------------------------------------------------------


def test_parse_reads_each_row_in_seconds_and_no_budget_as_none(speed: ModuleType) -> None:
    assert speed.parse_budgets(TABLE) == [
        ("Sweep, one runner", 1200.0),
        ("Cost per run", None),
        ("Suite, Linux CI", 60.0),
        ("Suite, local", 100.0),
        ("Cost per mutant", None),
    ]


def test_parse_reads_a_decimal_budget(speed: ModuleType) -> None:
    text = TABLE.replace("at most 60 s", "at most 1.5 min")
    assert ("Suite, Linux CI", 90.0) in speed.parse_budgets(text)


@pytest.mark.parametrize(
    "cell",
    ["up to 60 s", "60 s", "at most sixty s", "at most 60 seconds", "about at most 60 s", ""],
)
def test_parse_refuses_a_budget_written_any_other_way(speed: ModuleType, cell: str) -> None:
    with pytest.raises(speed.BudgetError) as caught:
        speed.parse_budgets(TABLE.replace("at most 60 s", cell))
    assert str(caught.value) == f"leg 'Suite, Linux CI': cannot read the budget {cell!r}"


def test_a_refused_budget_is_quoted_to_60_characters(speed: ModuleType) -> None:
    cell = "about " + "x" * 80
    with pytest.raises(speed.BudgetError) as caught:
        speed.parse_budgets(TABLE.replace("at most 60 s", cell))
    assert str(caught.value) == f"leg 'Suite, Linux CI': cannot read the budget {cell[:60]!r}"


def test_parse_needs_exactly_one_leg_table(speed: ModuleType) -> None:
    with pytest.raises(speed.BudgetError, match="found 0"):
        speed.parse_budgets(TABLE.replace("| Budget |", "| Limit |"))
    with pytest.raises(speed.BudgetError, match="found 2"):
        speed.parse_budgets(TABLE + "\n| Leg | Budget |\n|---|---|\n| x | at most 1 s |\n")


def test_parse_refuses_a_row_with_the_wrong_number_of_cells(speed: ModuleType) -> None:
    short = "| Suite, Linux CI | at most 60 s | the ratchet, and a long reason " + "y" * 60 + " |"
    text = TABLE.replace("| Suite, Linux CI | 39 s | at most 60 s | the ratchet |", short)
    with pytest.raises(speed.BudgetError) as caught:
        speed.parse_budgets(text)
    assert str(caught.value) == f"a leg row has 3 cells, not 4: {short[:80]}"


def test_parse_refuses_an_empty_table(speed: ModuleType) -> None:
    text = "| Leg | Now | Budget |\n|---|---|---|\n\nafter\n"
    with pytest.raises(speed.BudgetError) as caught:
        speed.parse_budgets(text)
    assert str(caught.value) == "the leg table has no rows"


def test_parse_finds_the_columns_by_name_not_position(speed: ModuleType) -> None:
    text = "| Budget | Leg |\n|---|---|\n| at most 5 s | Quick |\n"
    assert speed.parse_budgets(text) == [("Quick", 5.0)]


def test_parse_reads_a_row_with_no_closing_pipe(speed: ModuleType) -> None:
    text = "| Budget | Leg\n|---|---\n| at most 5 s | Quick X\n"
    assert speed.parse_budgets(text) == [("Quick X", 5.0)]


def test_parse_stops_at_the_end_of_the_table(speed: ModuleType) -> None:
    rows = speed.parse_budgets(TABLE)
    assert [name for name, _ in rows][-1] == "Cost per mutant"


def test_budgets_for_maps_each_leg_to_its_one_row(speed: ModuleType) -> None:
    found = speed.budgets_for(speed.parse_budgets(TABLE), _legs(speed))
    assert found == {
        "sweep": ("Sweep, one runner", 1200.0),
        "suite-linux": ("Suite, Linux CI", 60.0),
        "local": ("Suite, local", 100.0),
    }


def test_budgets_for_refuses_a_leg_with_no_row_or_two(speed: ModuleType) -> None:
    rows = speed.parse_budgets(TABLE)
    with pytest.raises(speed.BudgetError) as caught:
        speed.budgets_for(rows, (*_legs(speed), speed.Leg("gone", "Gone", "ci")))
    assert str(caught.value) == "leg 'Gone' matches 0 rows of the table, not 1"
    with pytest.raises(speed.BudgetError, match="matches 2 rows"):
        speed.budgets_for(rows, (speed.Leg("both", "Suite", "ci"),))


def test_budgets_for_refuses_a_leg_whose_row_has_no_budget(speed: ModuleType) -> None:
    rows = speed.parse_budgets(TABLE)
    legs = (*_legs(speed), speed.Leg("cost", "Cost per mutant", "ci"))
    with pytest.raises(speed.BudgetError) as caught:
        speed.budgets_for(rows, legs)
    assert str(caught.value) == "leg 'Cost per mutant' has no budget in the table"


def test_budgets_for_refuses_a_budgeted_row_no_leg_reads(speed: ModuleType) -> None:
    rows = speed.parse_budgets(TABLE)
    with pytest.raises(speed.BudgetError) as caught:
        speed.budgets_for(rows, _legs(speed)[:2])
    assert str(caught.value) == "budgeted rows this report has no source for: ['Suite, local']"


def test_every_budget_in_the_real_notes_has_a_leg(speed: ModuleType) -> None:
    """The real table reads, and every leg the report knows has a budget there."""
    notes = REPO / "gdmutant-notes.md"
    if not notes.is_file():
        pytest.skip("the notes file is not in this copy of the tree")
    found = speed.budgets_for(speed.parse_budgets(notes.read_text(encoding="utf-8")))
    assert set(found) == {leg.key for leg in speed.LEGS}
    assert all(budget > 0 for _, budget in found.values())


def test_the_ci_legs_are_the_ones_the_timings_are_read_for(speed: ModuleType) -> None:
    ci = {leg.key for leg in speed.LEGS if leg.source == "ci"}
    assert ci == {*speed.CI_LEGS, "sweep"}
    local = {(leg.key, leg.platform) for leg in speed.LEGS if leg.source == "local"}
    assert local == {("local-linux", "linux"), ("local-windows", "win32")}


def test_a_leg_cannot_be_changed_after_it_is_made(speed: ModuleType) -> None:
    import dataclasses

    with pytest.raises(dataclasses.FrozenInstanceError):
        speed.LEGS[0].row = "x"


def test_the_exit_codes_are_the_documented_ones(speed: ModuleType) -> None:
    assert (speed.EXIT_OK, speed.EXIT_RUN_FAILED, speed.EXIT_BAD_TABLE) == (0, 1, 2)


# --- Judging and ordering ------------------------------------------------------------------------


def test_the_median_is_of_the_newest_three(speed: ModuleType) -> None:
    leg = speed.LegTime("x", 60.0, [10.0, 50.0, 30.0, 1000.0])
    assert leg.median == 30.0


def test_a_leg_over_its_budget_warns_and_one_at_it_is_ok(speed: ModuleType) -> None:
    assert speed.LegTime("x", 60.0, [61.0, 61.0, 59.0]).status == "WARN"
    assert speed.LegTime("x", 60.0, [60.0, 60.0, 61.0]).status == "ok"
    assert speed.LegTime("x", 60.0, [1.0, 2.0, 3.0]).status == "ok"


def test_fewer_than_three_runs_or_a_note_is_not_judged(speed: ModuleType) -> None:
    assert speed.LegTime("x", 60.0, [99.0, 99.0]).median is None
    assert speed.LegTime("x", 60.0, [99.0, 99.0]).status == "-"
    noted = speed.LegTime("x", 60.0, [99.0, 99.0, 99.0], "unavailable: offline")
    assert noted.median is None
    assert noted.status == "-"


def test_order_puts_the_slowest_first_and_unjudged_legs_last(speed: ModuleType) -> None:
    fast = speed.LegTime("fast", 600.0, [10.0, 10.0, 10.0])
    slow = speed.LegTime("slow", 60.0, [50.0, 50.0, 50.0])
    none_a = speed.LegTime("none a", 60.0, [], "offline")
    none_b = speed.LegTime("none b", 60.0, [1.0])
    ordered = speed.order([none_a, fast, none_b, slow])
    assert [t.name for t in ordered] == ["slow", "fast", "none a", "none b"]


def test_render_prints_each_leg_slowest_first_and_names_the_slow_ones(speed: ModuleType) -> None:
    times = [
        speed.LegTime("small", 60.0, [70.0, 70.0, 70.0]),
        speed.LegTime("sweep", 1200.0, [1500.0, 1500.0, 1500.0]),
        speed.LegTime("fine", 60.0, [5.0, 6.0, 7.0]),
        speed.LegTime("ci leg", 60.0, [], "unavailable: gh is not installed"),
        speed.LegTime("thin", 60.0, [44.0]),
    ]
    lines = speed.render(times)
    body = lines[1:-1]
    assert [line.split("  ")[0].strip() for line in body] == [
        "sweep",
        "small",
        "fine",
        "ci leg",
        "thin",
    ]
    assert "20.0 min" in body[0] and "25.0 min" in body[0] and " WARN " in body[0]
    assert "70 s" in body[1] and " WARN " in body[1]
    assert " ok " in body[2] and "(5 s, 6 s, 7 s)" in body[2]
    assert body[3].endswith("unavailable: gh is not installed")
    assert body[4].endswith("only 1 run(s) found (44 s), need 3")
    assert lines[-1] == "WARN: 2 leg(s) over budget, slowest first: sweep, small"
    assert lines[0] == "leg       budget  median of 3  status"
    assert body[0] == "sweep   20.0 min     25.0 min  WARN  (25.0 min, 25.0 min, 25.0 min)"
    assert body[2] == "fine        60 s          6 s  ok  (5 s, 6 s, 7 s)"
    assert body[3] == "ci leg      60 s            -  -  unavailable: gh is not installed"


def test_render_lists_every_sample_of_a_leg_with_too_few(speed: ModuleType) -> None:
    lines = speed.render([speed.LegTime("thin", 60.0, [44.0, 45.0])])
    assert lines[1] == "thin      60 s            -  -  only 2 run(s) found (44 s, 45 s), need 3"


def test_minutes_only_for_a_budget_over_ten_minutes(speed: ModuleType) -> None:
    assert speed._fmt(600.0, 600.0) == "600 s"
    assert speed._fmt(660.0, 601.0) == "11.0 min"


def test_render_says_so_when_nothing_is_over(speed: ModuleType) -> None:
    lines = speed.render([speed.LegTime("fine", 60.0, [5.0, 6.0, 7.0])])
    assert lines[-1] == "No judged leg is over its budget."


# --- gh ------------------------------------------------------------------------------------------


def _fake_run(**result: Any) -> Any:
    def run(command: list[str], **kwargs: Any) -> Any:
        assert command == ["gh", "api", "x"]
        assert kwargs == {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 60,
        }
        if "raises" in result:
            raise result["raises"]
        return SimpleNamespace(**({"returncode": 0, "stdout": "", "stderr": ""} | result))

    return run


def test_gh_get_reads_the_json(speed: ModuleType) -> None:
    assert speed.gh_get("x", _fake_run(stdout='{"a": 1}')) == {"a": 1}


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ({"raises": FileNotFoundError()}, "gh is not installed"),
        ({"raises": subprocess.TimeoutExpired("gh", 60)}, "gh api took over 60 s"),
        (
            {"returncode": 4, "stderr": "To get started, run: gh auth login\nmore"},
            "gh api failed: To get started, run: gh auth login",
        ),
        ({"returncode": 7}, "gh api failed: exit 7"),
        ({"stdout": "<html>"}, "gh api returned something that is not JSON"),
    ],
)
def test_gh_get_says_why_it_could_not_read(
    speed: ModuleType, result: dict[str, Any], reason: str
) -> None:
    with pytest.raises(speed.Unavailable) as caught:
        speed.gh_get("x", _fake_run(**result))
    assert str(caught.value) == reason


# --- CI timings ----------------------------------------------------------------------------------


def _run(run_id: int, created: str, event: str = "push") -> dict[str, Any]:
    return {"id": run_id, "created_at": created, "event": event}


def _step(name: str, start: str, end: str, conclusion: str = "success") -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion, "started_at": start, "completed_at": end}


def _ci_jobs(linux: int, windows: int | None = None, live: bool = False) -> list[dict[str, Any]]:
    """A CI run's jobs, each leg's step taking the given seconds (under one minute)."""
    jobs = [
        {
            "name": "Verify (ubuntu-24.04)",
            "steps": [
                _step("Tests + coverage", "2026-12-01T10:00:00Z", f"2026-12-01T10:00:{linux:02d}Z")
            ],
        }
    ]
    if windows is not None:
        jobs.append(
            {
                "name": "Verify (windows-2025)",
                "steps": [
                    _step(
                        "Tests + coverage",
                        "2026-12-01T10:00:00Z",
                        f"2026-12-01T10:00:{windows:02d}Z",
                    )
                ],
            }
        )
    worker_step = _step(
        "Live self-test (real Godot)", "2026-12-01T10:00:00Z", "2026-12-01T10:00:30Z"
    )
    if not live:
        worker_step["conclusion"] = "skipped"
    jobs.append({"name": "Self-test (real Godot) [worker]", "steps": [worker_step]})
    return jobs


def _sweep_jobs(minutes: int, plan: str = "success") -> list[dict[str, Any]]:
    return [
        {
            "name": "Mutation testing (mutmut) — decide whether to sweep, else run the suite once",
            "conclusion": "success",
            "started_at": "2026-12-01T10:00:00Z",
            "completed_at": "2026-12-01T10:01:00Z",
        },
        {
            "name": "Mutation sweep — plan the shards",
            "conclusion": plan,
            "started_at": "2026-12-01T10:01:00Z",
            "completed_at": "2026-12-01T10:05:00Z",
        },
        {
            "name": "Mutation sweep — shard 0",
            "conclusion": "success",
            "started_at": "2026-12-01T10:05:00Z",
            "completed_at": f"2026-12-01T10:{minutes:02d}:00Z",
        },
    ]


def _github(runs: dict[str, list[dict[str, Any]]], jobs: dict[int, list[dict[str, Any]]]) -> Any:
    asked: list[str] = []

    def get(path: str) -> Any:
        asked.append(path)
        if "/actions/workflows/" in path:
            workflow = path.split("/actions/workflows/")[1].split("/")[0]
            assert "branch=main&status=success&per_page=30" in path
            return {"workflow_runs": runs[workflow]}
        run_id = int(path.split("/actions/runs/")[1].split("/")[0])
        return {"jobs": jobs[run_id]}

    get.asked = asked  # type: ignore[attr-defined]
    return get


def test_ci_samples_reads_the_newest_three_passing_runs_of_each_leg(speed: ModuleType) -> None:
    runs = {
        "ci.yml": [
            _run(1, "2026-12-01T01:00:00Z"),
            _run(5, "2026-12-01T05:00:00Z"),
            _run(9, "2026-12-01T09:00:00Z", "workflow_dispatch"),  # not main's push or schedule
            _run(4, "2026-12-01T04:00:00Z", "schedule"),
            _run(3, "2026-12-01T03:00:00Z"),
            _run(2, "2026-12-01T02:00:00Z"),
        ],
        "mutation.yml": [
            _run(11, "2026-12-01T01:00:00Z"),
            _run(12, "2026-12-01T02:00:00Z"),
            _run(13, "2026-12-01T03:00:00Z"),  # its plan was skipped: no sweep
            _run(14, "2026-12-01T04:00:00Z"),
            _run(15, "2026-12-01T05:00:00Z"),
        ],
    }
    jobs = {
        1: _ci_jobs(11, 21, live=True),
        2: _ci_jobs(12, 22, live=True),
        3: _ci_jobs(13, 23, live=True),
        4: _ci_jobs(14, 24),
        5: _ci_jobs(15),
        9: _ci_jobs(59, 59, live=True),
        11: _sweep_jobs(41),
        12: _sweep_jobs(42),
        13: _sweep_jobs(43, plan="skipped"),
        14: _sweep_jobs(44),
        15: _sweep_jobs(20, plan="failure"),
    }
    get = _github(runs, jobs)
    samples = speed.ci_samples(get)
    assert samples["suite-linux"] == [15.0, 14.0, 13.0]
    assert samples["suite-windows"] == [24.0, 23.0, 22.0]
    assert samples["selftest-gdunit4"] == [30.0, 30.0, 30.0]
    assert samples["selftest-gut"] == []
    assert samples["sweep"] == [44 * 60.0, 42 * 60.0, 41 * 60.0]
    # Run 9 is never read, and the oldest run is read only for the legs that still need it.
    assert not any("/runs/9/" in path for path in get.asked)


def test_ci_samples_stops_reading_once_every_leg_has_three(speed: ModuleType) -> None:
    runs = {
        "ci.yml": [_run(i, f"2026-12-01T0{i}:00:00Z") for i in range(1, 6)],
        "mutation.yml": [_run(10 + i, f"2026-12-01T0{i}:00:00Z") for i in range(1, 6)],
    }
    full = [
        {"name": job, "steps": [_step(step, "2026-12-01T10:00:00Z", "2026-12-01T10:00:10Z")]}
        for _, job, step in speed.CI_LEGS.values()
    ]
    jobs = dict.fromkeys(range(1, 6), full) | {10 + i: _sweep_jobs(30) for i in range(1, 6)}
    get = _github(runs, jobs)
    samples = speed.ci_samples(get)
    assert all(len(found) == 3 for found in samples.values())
    read = [path for path in get.asked if "/actions/runs/" in path]
    assert len(read) == 6  # 3 CI runs and 3 sweeps, never the two oldest of either


def test_sweep_seconds_is_first_start_to_last_end(speed: ModuleType) -> None:
    assert speed.sweep_seconds(_sweep_jobs(30)) == 30 * 60
    assert speed.sweep_seconds(_sweep_jobs(30, plan="skipped")) is None
    assert speed.sweep_seconds(_sweep_jobs(30)[:1] + _sweep_jobs(30)[2:]) is None


def test_sweep_seconds_needs_a_start_and_an_end(speed: ModuleType) -> None:
    jobs = [{"name": "Mutation sweep — plan the shards", "conclusion": "success"}]
    assert speed.sweep_seconds(jobs) is None
    started_only = [{**jobs[0], "started_at": "2026-12-01T10:00:00Z"}]
    assert speed.sweep_seconds(started_only) is None
    ended_only = [{**jobs[0], "completed_at": "2026-12-01T10:00:00Z"}]
    assert speed.sweep_seconds(ended_only) is None


def test_ci_times_says_why_when_github_cannot_be_read(speed: ModuleType) -> None:
    budgets = {leg.key: (leg.row, 60.0) for leg in speed.LEGS}

    def offline(path: str) -> Any:
        raise speed.Unavailable("gh is not installed")

    times = speed.ci_times(speed.LEGS, budgets, offline)
    assert len(times) == sum(leg.source == "ci" for leg in speed.LEGS)
    assert all(t.note == "unavailable: gh is not installed" for t in times)
    assert all(t.median is None for t in times)


def test_ci_times_says_why_when_github_answers_something_else(speed: ModuleType) -> None:
    budgets = {leg.key: (leg.row, 60.0) for leg in speed.LEGS}
    times = speed.ci_times(speed.LEGS, budgets, lambda path: {"message": "Not Found"})
    assert {t.note for t in times} == {
        "unavailable: an unexpected answer from GitHub (KeyError('workflow_runs'))"
    }


def test_ci_times_says_unavailable_when_a_run_has_a_null_created_at(speed: ModuleType) -> None:
    budgets = {leg.key: (leg.row, 60.0) for leg in speed.LEGS}
    runs = {"workflow_runs": [{"id": 1, "event": "push", "created_at": None}]}
    times = speed.ci_times(speed.LEGS, budgets, lambda path: runs)
    assert times
    assert all(t.note.startswith("unavailable") for t in times)


def test_ci_times_says_unavailable_when_a_job_has_a_null_name(speed: ModuleType) -> None:
    budgets = {leg.key: (leg.row, 60.0) for leg in speed.LEGS}

    def get(path: str) -> Any:
        if "/actions/workflows/" in path:
            return {"workflow_runs": [_run(1, "2026-12-01T01:00:00Z")]}
        return {"jobs": [{"name": None}]}

    times = speed.ci_times(speed.LEGS, budgets, get)
    assert times
    assert all(t.note.startswith("unavailable") for t in times)


def test_ci_times_carries_each_legs_samples(speed: ModuleType) -> None:
    budgets = {leg.key: (leg.row, 60.0) for leg in speed.LEGS}
    runs = {"ci.yml": [_run(i, f"2026-12-01T0{i}:00:00Z") for i in range(1, 4)], "mutation.yml": []}
    get = _github(runs, {i: _ci_jobs(10 + i) for i in range(1, 4)})
    times = {t.name: t for t in speed.ci_times(speed.LEGS, budgets, get)}
    assert times["Test suite, Linux CI"].samples == [13.0, 12.0, 11.0]
    assert times["Test suite, Linux CI"].note == ""


# --- Local legs ----------------------------------------------------------------------------------


def test_local_times_times_only_this_platforms_leg_and_only_when_asked(speed: ModuleType) -> None:
    legs = (
        speed.Leg("a", "Linux one", "local", "linux"),
        speed.Leg("b", "Windows one", "local", "win32"),
        speed.Leg("c", "CI one", "ci"),
    )
    budgets = {"a": ("Linux one", 60.0), "b": ("Windows one", 100.0), "c": ("CI one", 1.0)}
    calls: list[int] = []

    def timer() -> list[float]:
        calls.append(1)
        return [1.0, 2.0, 3.0]

    asked = speed.local_times(legs, budgets, suite=True, platform="win32", timer=timer)
    assert [(t.name, t.samples) for t in asked] == [
        ("Linux one", []),
        ("Windows one", [1.0, 2.0, 3.0]),
    ]
    assert asked[0].note == "not measured here: it is a linux leg"
    assert asked[1].note == "" and asked[1].median == 2.0
    assert calls == [1]
    unasked = speed.local_times(legs, budgets, suite=False, platform="linux", timer=timer)
    assert unasked[0].note == "not measured: pass --suite (3 serial runs)"
    assert unasked[1].note == "not measured here: it is a win32 leg"
    assert calls == [1]


def test_time_suite_times_each_run_serially(speed: ModuleType) -> None:
    ticks = iter([0.0, 10.0, 10.0, 25.0, 25.0, 45.0])
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> Any:
        commands.append(command)
        return SimpleNamespace(returncode=0)

    assert speed.time_suite(run, lambda: next(ticks)) == [10.0, 15.0, 20.0]
    assert len(commands) == 3
    assert commands[0] == [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]


def test_time_suite_refuses_the_time_of_a_failed_run(speed: ModuleType) -> None:
    with pytest.raises(RuntimeError) as caught:
        speed.time_suite(lambda *a, **k: SimpleNamespace(returncode=1), lambda: 0.0)
    assert str(caught.value) == "the suite failed (exit 1), so its time means nothing"


# --- The whole report ----------------------------------------------------------------------------


def test_main_with_no_network_prints_every_leg_and_exits_0(
    speed: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(speed, "local_sample", lambda: ["sample a", "sample b"])

    def offline(path: str) -> Any:
        raise speed.Unavailable("gh api failed: no network")

    assert speed.main([], get=offline) == speed.EXIT_OK
    out = capsys.readouterr().out
    for leg in speed.LEGS:
        assert leg.row in out
    assert out.count("unavailable: gh api failed: no network") == len(speed.CI_LEGS) + 1
    assert out.endswith("over its budget.\n\nsample a\nsample b\n")
    assert out.splitlines()[0].startswith("leg ")
    assert out.splitlines()[1].startswith("Full mutation sweep")


def test_main_exits_0_with_a_leg_over_budget(
    speed: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(speed, "local_sample", lambda: [])
    monkeypatch.setattr(speed, "ci_samples", lambda get: {"suite-linux": [999.0, 999.0, 999.0]})
    assert speed.main([], get=lambda path: None) == speed.EXIT_OK
    assert "WARN: 1 leg(s) over budget" in capsys.readouterr().out


def test_main_exits_2_when_the_budget_table_is_unreadable(
    speed: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text(TABLE.replace("at most 60 s", "sixty seconds"), encoding="utf-8")
    monkeypatch.setattr(speed, "NOTES", notes)
    assert speed.main([], get=lambda path: None) == speed.EXIT_BAD_TABLE
    assert capsys.readouterr().err == (
        "speed: cannot read the budgets in notes.md: "
        "leg 'Suite, Linux CI': cannot read the budget 'sixty seconds'\n"
    )
    monkeypatch.setattr(speed, "NOTES", tmp_path / "missing.md")
    assert speed.main([], get=lambda path: None) == speed.EXIT_BAD_TABLE


def test_main_exits_1_when_a_local_run_fails(
    speed: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> list[str]:
        raise RuntimeError("the sample crashed")

    monkeypatch.setattr(speed, "local_sample", broken)
    monkeypatch.setattr(speed, "ci_samples", lambda get: {})
    assert speed.main([], get=lambda path: None) == speed.EXIT_RUN_FAILED
    captured = capsys.readouterr()
    assert captured.err == "speed: a local timing run failed: the sample crashed\n"
    assert "median of 3" not in captured.out


def test_main_times_the_suite_only_with_the_flag(
    speed: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(speed, "local_sample", lambda: [])
    monkeypatch.setattr(speed, "ci_samples", lambda get: {})
    calls: list[bool] = []

    def local_times(legs: Any, budgets: Any, suite: bool) -> list[Any]:
        calls.append(suite)
        return []

    monkeypatch.setattr(speed, "local_times", local_times)
    speed.main([], get=lambda path: None)
    speed.main(["--suite"], get=lambda path: None)
    assert calls == [False, True]


def test_main_reads_the_command_line_when_given_no_arguments(
    speed: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(speed, "local_sample", lambda: [])
    monkeypatch.setattr(speed, "ci_samples", lambda get: {})
    monkeypatch.setattr(sys, "argv", ["speed.py"])
    assert speed.main(get=lambda path: None) == speed.EXIT_OK


def test_help_names_the_report_and_the_flag(
    speed: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        speed.main(["--help"], get=lambda path: None)
    out = " ".join(capsys.readouterr().out.split())
    assert speed.__doc__.splitlines()[0] in out
    assert re.search(r"--suite\s+time this platform's local suite leg, 3 serial runs\s", out + " ")


def test_local_sample_prints_each_scenario_in_one_line(
    speed: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = SimpleNamespace(name="corpus")
    calls: list[tuple[str, int]] = []

    def measure(scenario: str, workload: Any, repeat: int) -> Any:
        assert workload is corpus
        calls.append((scenario, repeat))
        return SimpleNamespace(times=[0.1, 0.25, 0.2], median=0.2)

    fake = SimpleNamespace(workloads=lambda sizes: [corpus] if sizes == () else [], measure=measure)
    monkeypatch.setitem(sys.modules, "benchmark", fake)
    assert speed.local_sample() == [
        "Local timed sample (scripts/benchmark.py, corpus, repeat 3; no budget):",
        "  run        median 0.200 s  (0.100 s, 0.250 s, 0.200 s)",
        "  run-jobs4  median 0.200 s  (0.100 s, 0.250 s, 0.200 s)",
    ]
    assert calls == [("run", 3), ("run-jobs4", 3)]


def test_local_sample_times_two_scenarios_three_times(speed: ModuleType) -> None:
    lines = speed.local_sample()
    assert lines[0].startswith("Local timed sample") and "repeat 3" in lines[0]
    assert [line.split()[0] for line in lines[1:]] == ["run", "run-jobs4"]
    assert all(line.count(" s") == 4 for line in lines[1:])


def test_ci_runs_the_same_command_report_only() -> None:
    """The decide job of mutation.yml runs the report, on the runs that do not sweep, so it never
    adds to a sweep's time. It is not a required check, and its failure gates nothing."""
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "mutation.yml").read_text("utf-8"))
    steps = [s for s in workflow["jobs"]["mutation"]["steps"] if "speed.py" in s.get("run", "")]
    assert len(steps) == 1
    (step,) = steps
    assert step["run"].strip() == "uv run python scripts/speed.py"
    assert "steps.scope.outputs.run_full == 'false'" in step["if"]
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert workflow["permissions"] == {"contents": "read"}


def test_local_times_uses_the_suite_timer_by_default(speed: ModuleType) -> None:
    """With no timer handed in, the leg is timed by `time_suite` (here the fixture's refusal)."""
    legs = (speed.Leg("a", "Windows one", "local", "win32"),)
    with pytest.raises(AssertionError, match="real suite timer"):
        speed.local_times(legs, {"a": ("Windows one", 100.0)}, suite=True, platform="win32")


def test_the_script_runs_main_and_exits_with_its_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run as a script, it calls `main` and exits with its code. `gh` is faked as missing, so no
    process starts and no network is touched. The benchmark is faked too:
    `test_local_sample_times_two_scenarios_three_times` runs the real one."""

    def no_gh(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError

    fake = SimpleNamespace(
        workloads=lambda sizes: [SimpleNamespace(name="corpus")],
        measure=lambda scenario, workload, repeat: SimpleNamespace(times=[0.1], median=0.1),
    )
    monkeypatch.setitem(sys.modules, "benchmark", fake)
    monkeypatch.setattr(subprocess, "run", no_gh)
    monkeypatch.setattr(sys, "argv", ["speed.py"])
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert caught.value.code == 0
