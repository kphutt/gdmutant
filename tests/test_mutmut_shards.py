"""scripts/mutmut_shards.py: splitting the self mutation sweep across runners, and merging it back.

A merge that quietly dropped a shard, or counted a mutant twice, would report a score for a sweep
that never happened. So the merge has to fail on every way the shards can disagree: a missing
shard, a mutant no shard judged, a mutant two shards judged, a shard that generated different
mutants, a verdict from a shard the mutant was never assigned to, or a verdict for a mutant the
plan deferred. The plan's costs decide only where a mutant runs, so a missing or broken costs file
must still give a valid plan.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location(
    "mutmut_shards", REPO / "scripts" / "mutmut_shards.py"
)
assert _spec and _spec.loader
shards = importlib.util.module_from_spec(_spec)
sys.modules["mutmut_shards"] = shards
_spec.loader.exec_module(shards)

F, G = "gdmutant.m.x_f", "gdmutant.n.x_g"
NAMES = [f"{F}__mutmut_{i}" for i in range(1, 6)] + [f"{G}__mutmut_1"]
STATS = {
    "duration_by_test": {"tests/test_a.py::a": 2.0, "tests/test_b.py::b": 10.0},
    "tests_by_mangled_function_name": {F: ["tests/test_a.py::a"], G: ["tests/test_b.py::b"]},
}


@pytest.fixture(autouse=True)
def _no_sweep_settings_from_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    """mutation.yml sets the MUTATION_* settings for every step, the mutmut runs of this suite
    included. A test here sets what it means to and reads the script's defaults for the rest."""
    import os

    for name in [n for n in os.environ if n.startswith("MUTATION_")]:
        monkeypatch.delenv(name)


def _results(statuses: dict[str, str]) -> str:
    return "noise before\n" + "".join(f"    {n}: {s}\n" for n, s in statuses.items())


# --- costs, shard count and LPT ------------------------------------------------------------------


def test_parse_reads_every_mutant_line_and_nothing_else() -> None:
    text = _results({NAMES[0]: "not checked", NAMES[1]: "survived"}) + "    not a mutant: x\n"
    assert shards.parse_results(text) == {NAMES[0]: "not checked", NAMES[1]: "survived"}


@pytest.mark.parametrize(
    ("total", "cap", "expected"),
    [
        pytest.param(0.0, 8, 1, id="nothing-to-do-is-one-shard"),
        pytest.param(9 * 60 * 4 * 3, 8, 3, id="three-shards-of-work"),
        pytest.param(9 * 60 * 4 * 3 + 1, 8, 4, id="a-second-over-takes-another"),
        pytest.param(9 * 60 * 4 * 100, 8, 8, id="capped-at-the-runner-limit"),
    ],
)
def test_shard_count_is_the_fewest_that_fit_the_target_under_the_cap(
    total: float, cap: int, expected: int
) -> None:
    # 15 minutes of target less 6 of overhead leaves 9 minutes on 4 cores per shard.
    assert shards.shard_count(total, cap=cap, target_min=15, overhead_min=6, cores=4) == expected


def test_lpt_balances_by_cost_and_is_deterministic() -> None:
    costs = {"a": 10.0, "b": 9.0, "c": 6.0, "d": 5.0, "e": 4.0, "f": 2.0}
    parts = shards.lpt(costs, 2)
    loads = sorted(sum(costs[n] for n in p) for p in parts)
    # LPT, not an exact solver: within 4/3 of the best split (18 + 18) by its known bound.
    assert loads == [17.0, 19.0] and max(loads) <= 4 / 3 * 18
    assert sorted(n for p in parts for n in p) == sorted(costs)
    assert shards.lpt(costs, 2) == parts


# --- check-run -----------------------------------------------------------------------------------

KEPT = "    done in 85ms (0 files mutated, 0 ignored, 2 unmodified)\n"
DONE = KEPT + "Running mutation testing\n⠋ 5/5  \U0001f641 1\n\n2.50 mutations/second\n"


def _tree_plan(tmp_path: Path) -> Path:
    """A plan directory whose tree record lists two mutated .py files and one other file."""
    plan = tmp_path / "plan"
    plan.mkdir(exist_ok=True)
    files = dict.fromkeys(["pkg/a.py", "pkg/b.py", "pkg/py.typed"], {"source": "s", "mutated": "m"})
    tree = {"format": 1, "source_paths": ["pkg"], "files": files}
    (plan / "tree.json").write_text(json.dumps(tree), encoding="utf-8")
    return plan


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        pytest.param(DONE, True, id="finished"),
        pytest.param("", False, id="empty"),
        pytest.param(KEPT + "failed to collect stats. runner returned 1\n", False, id="baseline"),
        pytest.param(
            KEPT + "Running mutation testing\n⠋ 2/5  \U0001f641 0\n", False, id="cut-short"
        ),
    ],
)
def test_check_run_passes_only_a_run_that_finished(tmp_path: Path, text: str, ok: bool) -> None:
    log = tmp_path / "run.log"
    log.write_text(text, encoding="utf-8")
    assert (shards.cmd_check_run(log, _tree_plan(tmp_path)) == 0) is ok


def test_check_run_fails_on_a_missing_log_or_tree_record(tmp_path: Path) -> None:
    assert shards.cmd_check_run(tmp_path / "absent.log", _tree_plan(tmp_path)) == 1
    log = tmp_path / "run.log"
    log.write_text(DONE, encoding="utf-8")
    assert shards.cmd_check_run(log, tmp_path / "no-plan") == 1


@pytest.mark.parametrize(
    "generated",
    [
        pytest.param("(22 files mutated, 0 ignored, 0 unmodified)", id="generated-again"),
        pytest.param("(1 files mutated, 0 ignored, 1 unmodified)", id="one-generated-again"),
        pytest.param("(0 files mutated, 0 ignored, 1 unmodified)", id="kept-too-few"),
        pytest.param("(0 files mutated, 0 ignored, 3 unmodified)", id="kept-too-many"),
        pytest.param(None, id="no-generation-line"),
    ],
)
def test_check_run_fails_a_run_that_did_not_keep_the_plans_tree(
    tmp_path: Path, generated: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    # Keeping the tree is a speed-up whose loss changes no verdict, so only this check would
    # notice a mutmut that stops keeping it, or a run that generates it again.
    head = "" if generated is None else f"    done in 9ms {generated}\n"
    log = tmp_path / "run.log"
    log.write_text(head + DONE.removeprefix(KEPT), encoding="utf-8")
    assert shards.cmd_check_run(log, _tree_plan(tmp_path)) == 1
    assert "mutated tree" in capsys.readouterr().out


# --- merge ---------------------------------------------------------------------------------------


def _plan(assign: dict[str, int], deferred: tuple[str, ...] = ()) -> dict[str, Any]:
    count = max(assign.values()) + 1
    return {
        "format": shards.PLAN_FORMAT,
        "stage": "cold",
        "source": "test",
        "deferred": list(deferred),
        "mutants": {
            n: {"shard": k, "stage": "cold", "class": "new", "cost": 1.0} for n, k in assign.items()
        },
        "shards": [{"id": k, "cost": 1.0, "mutants": 1} for k in range(count)],
    }


def _meta(codes: dict[str, int | None]) -> dict[str, Any]:
    return {
        "exit_code_by_key": dict(codes),
        "durations_by_key": {n: 0.5 for n, c in codes.items() if c is not None},
        "estimated_durations_by_key": {},
        "hash_by_function_name": {"x_f": "hash-f", "x_g": "hash-g"},
    }


def _shard_results(
    assign: dict[str, int], verdict: int = 1, skip: tuple[str, ...] = ()
) -> list[dict[str, dict]]:
    """What each shard's mutants/ holds: every mutant, only its own slice judged."""
    out = []
    for k in range(max(assign.values()) + 1):
        by_file: dict[str, dict[str, int | None]] = {}
        for name in NAMES:
            rel = "gdmutant/" + name.split(".")[1] + ".py.meta"
            judged = assign[name] == k and name not in skip
            by_file.setdefault(rel, {})[name] = verdict if judged else None
        out.append({rel: _meta(codes) for rel, codes in by_file.items()})
    return out


ASSIGN = {n: i % 2 for i, n in enumerate(sorted(NAMES))}


def test_merge_takes_each_verdict_from_its_own_shard() -> None:
    merged, problems = shards.merge(_plan(ASSIGN), _shard_results(ASSIGN))
    assert problems == []
    codes = {n: c for meta in merged.values() for n, c in meta["exit_code_by_key"].items()}
    assert codes == dict.fromkeys(NAMES, 1)
    durations = {n: d for meta in merged.values() for n, d in meta["durations_by_key"].items()}
    assert set(durations) == set(NAMES)


def test_merge_keeps_a_deferred_mutant_pending_with_no_verdict_or_duration() -> None:
    held = NAMES[0]
    merged, problems = shards.merge(_plan(ASSIGN, (held,)), _shard_results(ASSIGN, skip=(held,)))
    assert problems == []
    meta = merged["gdmutant/m.py.meta"]
    assert meta["exit_code_by_key"][held] is None and held not in meta["durations_by_key"]


def test_merge_fails_when_a_deferred_mutant_got_a_verdict() -> None:
    held = NAMES[0]
    _, problems = shards.merge(_plan(ASSIGN, (held,)), _shard_results(ASSIGN))
    assert any("deferred" in p for p in problems)


def test_merge_fails_when_a_mutant_has_no_verdict() -> None:
    victim = NAMES[0]
    _, problems = shards.merge(_plan(ASSIGN), _shard_results(ASSIGN, skip=(victim,)))
    assert any(victim in p and "0 shards" in p for p in problems)


def test_merge_fails_when_two_shards_judged_one_mutant() -> None:
    results = _shard_results(ASSIGN)
    victim = NAMES[0]
    other = 1 - ASSIGN[victim]
    results[other]["gdmutant/m.py.meta"]["exit_code_by_key"][victim] = 0
    _, problems = shards.merge(_plan(ASSIGN), results)
    assert any(victim in p and "2 shards" in p for p in problems)


def test_merge_fails_when_a_verdict_comes_from_the_wrong_shard() -> None:
    swapped = {n: 1 - k for n, k in ASSIGN.items()}
    _, problems = shards.merge(_plan(ASSIGN), _shard_results(swapped))
    assert any("assigned to" in p for p in problems)


def test_merge_fails_when_shards_generated_different_mutants() -> None:
    results = _shard_results(ASSIGN)
    results[1]["gdmutant/m.py.meta"]["exit_code_by_key"][f"{F}__mutmut_99"] = None
    _, problems = shards.merge(_plan(ASSIGN), results)
    assert any("different mutants" in p for p in problems)


def test_merge_fails_when_a_shard_is_missing_a_result_file() -> None:
    results = _shard_results(ASSIGN)
    del results[1]["gdmutant/n.py.meta"]
    _, problems = shards.merge(_plan(ASSIGN), results)
    assert any("different result files" in p for p in problems)


def test_merge_fails_on_planned_mutants_nobody_generated_and_on_unplanned_ones() -> None:
    assign = dict(ASSIGN)
    assign["gdmutant.gone.x_q__mutmut_1"] = 0
    _, problems = shards.merge(_plan(assign), _shard_results(ASSIGN))
    assert any("in no result file" in p for p in problems)
    smaller = {n: k for n, k in ASSIGN.items() if n != NAMES[0]}
    _, problems = shards.merge(_plan(smaller), _shard_results(ASSIGN))
    assert any("never planned" in p for p in problems)


def test_merge_fails_with_no_shards() -> None:
    assert shards.merge(_plan(ASSIGN), [])[1] == ["no shard results to merge"]
    assert shards.merge(_plan(ASSIGN), [{}, {}])[1] == ["no shard results to merge"]


def _write_tree(root: Path, metas: dict[str, dict]) -> None:
    for rel, meta in metas.items():
        path = root / "mutants" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta), encoding="utf-8")


def _plan_dir(tmp_path: Path, plan: dict[str, Any]) -> Path:
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    (plan_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    return plan_dir


# --- costs and summary ---------------------------------------------------------------------------


def test_summary_counts_pending_and_classes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = NAMES[0]
    plan_dir = _plan_dir(tmp_path, _plan(ASSIGN, (held,)))
    merged, _ = shards.merge(_plan(ASSIGN, (held,)), _shard_results(ASSIGN, skip=(held,)))
    _write_tree(tmp_path, merged)
    assert shards.cmd_summary(plan_dir, tmp_path) == 0
    out = capsys.readouterr().out
    assert "Pending: 1" in out and "none is shown from an earlier one" in out
    assert f"First pending: `{held}`." in out
    assert shards.cmd_summary(tmp_path / "noplan", tmp_path) == 1


def test_summary_names_the_first_pending_mutants_and_no_line_when_none_is_pending(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shards, "PENDING_NAMES_SHOWN", 2)
    (tmp_path / "some").mkdir()
    (tmp_path / "none").mkdir()
    held = tuple(sorted(NAMES)[:3])
    plan = _plan(ASSIGN, held)
    plan_dir = _plan_dir(tmp_path / "some", plan)
    merged, _ = shards.merge(plan, _shard_results(ASSIGN, skip=held))
    _write_tree(tmp_path / "some", merged)
    assert shards.cmd_summary(plan_dir, tmp_path / "some") == 0
    out = capsys.readouterr().out
    assert f"First pending: `{held[0]}`, `{held[1]}`, and 1 more." in out

    plan = _plan(ASSIGN)
    plan_dir = _plan_dir(tmp_path / "none", plan)
    merged, _ = shards.merge(plan, _shard_results(ASSIGN))
    _write_tree(tmp_path / "none", merged)
    assert shards.cmd_summary(plan_dir, tmp_path / "none") == 0
    out = capsys.readouterr().out
    assert "Pending: 0" in out and "First pending" not in out


def test_main_rejects_unknown_usage() -> None:
    assert shards.main([]) == 2
    assert shards.main(["plan", "x"]) == 2


# --- the workflow wiring -------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    return yaml.safe_load((REPO / ".github" / "workflows" / "mutation.yml").read_text("utf-8"))


def test_the_shard_matrix_comes_from_the_plan_not_a_fixed_count() -> None:
    workflow = _workflow()
    matrix = workflow["jobs"]["shard"]["strategy"]["matrix"]["shard"]
    assert matrix == "${{ fromJSON(needs.plan.outputs.shards) }}"
    assert workflow["jobs"]["shard"]["strategy"]["fail-fast"] is False
    for setting in ("MUTATION_MAX_SHARDS", "MUTATION_TARGET_MINUTES", "MUTATION_CORES"):
        assert setting in workflow["env"]


def test_the_merge_waits_for_every_shard_and_reports_pending() -> None:
    merge = _workflow()["jobs"]["merge"]
    assert merge["needs"] == "shard"
    runs = "\n".join(s.get("run", "") for s in merge["steps"])
    assert "mutmut_shards.py merge" in runs and "mutmut_shards.py summary" in runs
    assert "scripts/check_mutmut_stats.py" in runs


def test_every_shard_checks_its_run_and_uploads_its_results_even_on_failure() -> None:
    steps = _workflow()["jobs"]["shard"]["steps"]
    runs = [s.get("run", "") for s in steps]
    assert any("mutmut_shards.py check-run mutmut-run.log" in r for r in runs)
    upload = next(s for s in steps if s.get("name") == "Upload the shard's results")
    assert upload["if"] == "always()" and upload["with"]["include-hidden-files"] is True


def test_the_scheduled_sweep_has_its_own_uncancelled_concurrency_group() -> None:
    workflow = _workflow()
    concurrency = workflow["concurrency"]
    assert "schedule" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert {"schedule", "workflow_dispatch"} <= set(workflow[True])


def test_with_no_time_left_for_mutants_the_plan_uses_the_cap() -> None:
    assert shards.shard_count(1.0, cap=8, target_min=10, overhead_min=13, cores=4) == 8


def test_the_workflow_target_with_measured_plan_and_merge_times_picks_the_cap() -> None:
    env = _workflow()["env"]
    fixed = sum(
        float(env[k])
        for k in (
            "MUTATION_PLAN_MINUTES",
            "MUTATION_MERGE_MINUTES",
            "MUTATION_SHARD_OVERHEAD_MINUTES",
        )
    )
    # 148 core-minutes: cold sweep 46312995193's measured total. 104: sweep 46379816778's normal
    # shards, with the hang guard on and the timeouts on shards of their own.
    for core_minutes in (148, 104):
        count = shards.shard_count(
            core_minutes * 60,
            cap=int(env["MUTATION_MAX_SHARDS"]),
            target_min=float(env["MUTATION_TARGET_MINUTES"]),
            overhead_min=fixed,
            cores=int(env["MUTATION_CORES"]),
            spread=float(env["MUTATION_RUNNER_SPREAD"]),
        )
        assert count == int(env["MUTATION_MAX_SHARDS"]), core_minutes


def test_the_runner_spread_shrinks_what_one_shard_may_take() -> None:
    # 15 minutes less 6 leaves 9 on 4 cores: 2,160 core-seconds on a runner as fast as the costs,
    # and half that on one twice as slow. With no time left there is no budget at all.
    assert shards.shard_budget(target_min=15, overhead_min=6, cores=4, spread=1.0) == 2160
    assert shards.shard_budget(target_min=15, overhead_min=6, cores=4, spread=2.0) == 1080
    assert shards.shard_budget(target_min=15, overhead_min=6, cores=4, spread=0.5) == 2160
    assert shards.shard_budget(target_min=6, overhead_min=6, cores=4, spread=1.0) is None
    total = 9 * 60 * 4 * 3
    assert shards.shard_count(total, cap=8, target_min=15, overhead_min=6, cores=4) == 3
    assert shards.shard_count(total, cap=8, target_min=15, overhead_min=6, cores=4, spread=2) == 6


def test_known_timeouts_get_shards_of_their_own_one_per_core_balanced_by_cost() -> None:
    costs = {f"t{i}": float(100 - i) for i in range(10)} | {"a": 1.0, "b": 2.0}
    classes = dict.fromkeys(costs, "timeout") | {"a": "killed", "b": "survived"}
    shards_, left = shards.split_timeouts(costs, classes, cores=4, cap=6)
    assert sorted(len(x) for x in shards_) == [3, 3, 4]  # ten timeouts, four cores each
    assert left == []
    assert sorted(n for x in shards_ for n in x) == [f"t{i}" for i in range(10)]
    capped, left = shards.split_timeouts(costs, classes, cores=4, cap=2)
    assert [len(x) for x in capped] == [4, 4] and len(left) == 2  # the rest go to normal shards
    assert shards.split_timeouts({"a": 1.0}, {"a": "killed"}, cores=4, cap=6) == ([], [])


def test_with_a_budget_timeouts_share_the_fewest_shards_that_hold_their_cost() -> None:
    # GM-72. Twenty timeouts of 45 s each, the shape of sweep 46379816778 once its hang guard
    # stopped them: 900 core-seconds. A 600 core-second budget holds them in two shards, several
    # per core, where one per core took five.
    costs = {f"t{i:02}": 45.0 for i in range(20)} | {"a": 1.0}
    classes = dict.fromkeys(costs, "timeout") | {"a": "killed"}
    parts, left = shards.split_timeouts(costs, classes, cores=4, cap=6, budget=600)
    assert sorted(len(x) for x in parts) == [10, 10] and left == []
    assert sorted(n for x in parts for n in x) == sorted(n for n in costs if n != "a")
    # The cap still holds: what fits no shard under the budget goes to the normal shards.
    capped, left = shards.split_timeouts(costs, classes, cores=4, cap=1, budget=600)
    assert [len(x) for x in capped] == [13] and len(left) == 7
    # One timeout costlier than a whole budget still gets a shard, alone.
    big = {"huge": 5000.0, "t": 45.0}
    parts, left = shards.split_timeouts(big, dict.fromkeys(big, "timeout"), 4, 6, budget=600)
    assert sorted(parts) == [["huge"], ["t"]] and left == []
    assert shards.split_timeouts({"a": 1.0}, {"a": "killed"}, 4, 6, budget=600) == ([], [])


def test_a_timeout_that_does_not_pack_gets_another_shard_while_the_cap_has_room() -> None:
    # 18 s fits two 10 s budgets on paper, but three 6 s timeouts do not pack into two shards.
    costs = dict.fromkeys(("a", "b", "c"), 6.0)
    classes = dict.fromkeys(costs, "timeout")
    assert shards.split_timeouts(costs, classes, cores=4, cap=5, budget=10.0) == (
        [["a"], ["b"], ["c"]],
        [],
    )
    # With no room under the cap, the leftover still goes to the normal shards.
    assert shards.split_timeouts(costs, classes, cores=4, cap=2, budget=10.0) == (
        [["a"], ["b"]],
        ["c"],
    )


def test_the_merge_job_runs_the_drift_check() -> None:
    runs = "\n".join(s.get("run", "") for s in _workflow()["jobs"]["merge"]["steps"])
    assert "mutmut_shards.py drift plan/shards ." in runs


# --- costs, keyed by name and function hash ------------------------------------------------------

HASHES = {n: "hash-f" if n.startswith(F) else "hash-g" for n in NAMES}


def _costs_file(entries: dict[str, dict[str, Any]], commit: str = "c0ffee") -> dict[str, Any]:
    return {"format": shards.COSTS_FORMAT, "commit": commit, "mutants": entries}


def test_costs_carry_over_only_while_the_function_is_unchanged() -> None:
    last = _costs_file(
        {
            NAMES[0]: {"seconds": 7.5, "class": "survived", "hash": "hash-f"},
            f"{G}__mutmut_1": {"seconds": 3.0, "class": "killed", "hash": "old-g"},
        }
    )
    costs, classes, info = shards.costs_for(NAMES, STATS, last, HASHES)
    assert costs[NAMES[0]] == 7.5 and classes[NAMES[0]] == "survived"
    # g changed since: the same name is a different mutant now, so its class is not carried.
    assert costs[f"{G}__mutmut_1"] == 10.0 and classes[f"{G}__mutmut_1"] == "new"
    assert costs[NAMES[1]] == 2.0 and classes[NAMES[1]] == "new"  # mutmut's estimate
    assert (info["matched"], info["dropped_changed"], info["restored"]) == (1, 1, True)
    _, classes, info = shards.costs_for(NAMES, STATS, None, HASHES)
    assert set(classes.values()) == {"new"} and info["restored"] is False


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(None, id="none"),
        pytest.param({"mutants": {}}, id="no-format"),
        pytest.param({"format": 1, "mutants": {}}, id="old-format"),
        pytest.param({"format": 2, "mutants": []}, id="mutants-not-a-dict"),
        pytest.param(
            {"format": 2, "mutants": {"m": {"seconds": "1", "class": "killed"}}}, id="text"
        ),
        pytest.param({"format": 2, "mutants": {"m": {"seconds": -1, "class": "killed"}}}, id="neg"),
        pytest.param({"format": 2, "mutants": {"m": {"seconds": 1}}}, id="no-class"),
    ],
)
def test_a_bad_costs_file_is_refused(data: Any) -> None:
    assert shards.valid_costs(data) is None


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param({"witness": 3, "witness_seconds": 0.1}, id="witness-not-text"),
        pytest.param({"witness": "tests/t.py::a"}, id="no-witness-seconds"),
        pytest.param({"witness_seconds": 0.1}, id="no-witness"),
        pytest.param({"witness": "tests/t.py::a", "witness_seconds": "0.1"}, id="seconds-text"),
        pytest.param({"witness": "tests/t.py::a", "witness_seconds": -0.1}, id="seconds-neg"),
    ],
)
def test_a_costs_file_with_a_bad_witness_is_refused(entry: dict[str, Any]) -> None:
    data = _costs_file({NAMES[0]: {"seconds": 1.0, "class": "killed", "hash": "h", **entry}})
    assert shards.valid_costs(data) is None


#: What JSON can carry that is not a usable number of seconds, though Python's checks for a
#: non-negative number let it through: `true` is an int to Python, and NaN and Infinity compare
#: false with 0.
_NOT_SECONDS = [
    pytest.param(True, id="true"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="inf"),
]


@pytest.mark.parametrize("bad", _NOT_SECONDS)
@pytest.mark.parametrize("field", ["seconds", "witness_seconds"])
def test_a_costs_file_with_a_time_that_is_not_seconds_is_refused(bad: Any, field: str) -> None:
    entry = {"seconds": 1.0, "class": "killed", "hash": "h", "witness": "t", "witness_seconds": 0.1}
    data = json.loads(json.dumps(_costs_file({NAMES[0]: {**entry, field: bad}})))
    assert shards.valid_costs(data) is None
    assert shards.valid_costs(json.loads(json.dumps(_costs_file({NAMES[0]: entry})))) is not None


#: An int with 401 digits: JSON carries it whole, and it is too large for a float.
_HUGE = 10**400


@pytest.mark.parametrize("field", ["seconds", "witness_seconds"])
def test_a_costs_file_with_a_time_too_large_for_a_float_falls_back_to_estimates(
    tmp_path: Path, field: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert len(str(_HUGE)) == 401
    entry = {"seconds": 1.0, "class": "killed", "hash": "h", "witness": "t", "witness_seconds": 0.1}
    data = _costs_file({NAMES[0]: {**entry, field: _HUGE}})
    path = tmp_path / "costs.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert shards.valid_costs(json.loads(path.read_text(encoding="utf-8"))) is None
    assert shards._read_costs(path) is None  # the plan estimates instead of crashing
    assert "estimating every cost" in capsys.readouterr().out


@pytest.mark.parametrize("bad", _NOT_SECONDS)
def test_costs_never_write_a_time_that_is_not_seconds(tmp_path: Path, bad: Any) -> None:
    # The writer refuses what the reader refuses: a witness with such a time is left out whole, and
    # so is a mutant whose own duration is one, so the file it writes is always readable.
    codes = {NAMES[0]: 1, NAMES[1]: 1}
    meta = _meta(codes)
    meta["durations_by_key"][NAMES[1]] = bad
    _write_tree(tmp_path, {"gdmutant/m.py.meta": meta})
    log = tmp_path / "guard.jsonl"
    line = {"mutant": NAMES[0], "failed": {"test": "tests/t.py::a", "when": "call", "secs": bad}}
    log.write_text(json.dumps(line) + "\n", "utf-8")
    out = tmp_path / "costs.json"
    assert shards.cmd_costs(tmp_path, out, None, log) == 0
    data = json.loads(out.read_text())
    assert shards.valid_costs(data) is not None
    assert set(data["mutants"]) == {NAMES[0]}
    assert "witness" not in data["mutants"][NAMES[0]]
    assert "witness_seconds" not in data["mutants"][NAMES[0]]


def test_the_plan_reads_format_2_and_format_3_costs_the_same_way() -> None:
    # Format 3 only adds the witness (ADR-0024), which no plan uses; a format-2 file from a
    # sweep before it still gives costs and classes.
    entry = {"seconds": 7.5, "class": "killed", "hash": "hash-f"}
    witness = {"witness": "tests/t.py::a", "witness_seconds": 0.04}
    for data in (
        {"format": 2, "commit": "c", "mutants": {NAMES[0]: entry}},
        _costs_file({NAMES[0]: {**entry, **witness}}),
    ):
        assert shards.valid_costs(data) is data
        costs, classes, _ = shards.costs_for(NAMES, STATS, data, HASHES)
        assert costs[NAMES[0]] == 7.5 and classes[NAMES[0]] == "killed"
    assert shards.COSTS_FORMAT == 3


def test_function_hashes_follow_mutmuts_module_names() -> None:
    metas = {
        "gdmutant/engine/loop.py.meta": {
            "exit_code_by_key": {"gdmutant.engine.loop.x_run__mutmut_1": None},
            "hash_by_function_name": {"x_run": "h1"},
        },
        "gdmutant/__init__.py.meta": {
            "exit_code_by_key": {"gdmutant.x_main__mutmut_2": None},
            "hash_by_function_name": {"x_main": "h2"},
        },
    }
    assert shards.function_hashes(metas) == {
        "gdmutant.engine.loop.x_run__mutmut_1": "h1",
        "gdmutant.x_main__mutmut_2": "h2",
    }


def _plan_inputs(tmp_path: Path, costs: Any = None) -> tuple[Path, Path, Path, Path]:
    results, stats, costs_path = tmp_path / "r.txt", tmp_path / "s.json", tmp_path / "c.json"
    results.write_text(_results(dict.fromkeys(NAMES, "not checked")), encoding="utf-8")
    stats.write_text(json.dumps(STATS), encoding="utf-8")
    if costs is not None:
        costs_path.write_text(costs if isinstance(costs, str) else json.dumps(costs))
    root = tmp_path / "root"
    for rel, meta in _shard_results(dict.fromkeys(NAMES, 0))[0].items():
        path = root / "mutants" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta), encoding="utf-8")
    return results, stats, costs_path, root


def test_cmd_plan_writes_a_cost_balanced_plan_with_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("MUTATION_MAX_SHARDS", "3")
    monkeypatch.setenv("MUTATION_PLAN_MINUTES", "6.5")
    monkeypatch.setenv("MUTATION_MERGE_MINUTES", "0.5")
    monkeypatch.setenv("MUTATION_SHARD_OVERHEAD_MINUTES", "4")
    monkeypatch.setenv("MUTATION_RUNNER_SPREAD", "1")
    monkeypatch.setenv("MUTATION_TARGET_MINUTES", "11.001")  # 0.001 min left: one per shard
    results, stats, costs, root = _plan_inputs(tmp_path, "{not json")  # broken: estimate
    assert shards.cmd_plan(results, stats, costs, root, tmp_path / "plan") == 0
    printed = capsys.readouterr().out
    assert "not a costs file" in printed and "barely fire" in printed
    plan = json.loads((tmp_path / "plan" / "plan.json").read_text())
    assert len(plan["shards"]) == 3 and "shards=[0, 1, 2]" in out.read_text()
    assert set(plan["mutants"]) == set(NAMES)
    assert {m["stage"] for m in plan["mutants"].values()} == {"cold"}
    assert plan["deferred"] == [] and plan["costs"]["restored"] is False
    assert len(plan["stats_sha256"]) == 64
    lists = sorted((tmp_path / "plan").glob("shard-*.txt"))
    assert sorted(n for p in lists for n in p.read_text().split()) == sorted(NAMES)


@pytest.mark.parametrize(
    "statuses",
    [
        pytest.param({}, id="nothing-listed"),
        pytest.param({NAMES[0]: "killed", NAMES[1]: "not checked"}, id="a-verdict-already"),
    ],
)
def test_cmd_plan_refuses_an_empty_or_already_judged_list(
    tmp_path: Path, statuses: dict[str, str]
) -> None:
    results, stats, costs, root = _plan_inputs(tmp_path)
    results.write_text(_results(statuses), encoding="utf-8")
    assert shards.cmd_plan(results, stats, costs, root, tmp_path / "plan") == 1


def test_the_plan_puts_known_timeouts_in_timeout_only_shards_after_the_normal_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    timeout = NAMES[0]
    entry = {"seconds": 90.0, "class": "timeout", "hash": "hash-f"}
    results, stats, costs, root = _plan_inputs(tmp_path, _costs_file({timeout: entry}))
    assert shards.cmd_plan(results, stats, costs, root, tmp_path / "plan") == 0
    plan = json.loads((tmp_path / "plan" / "plan.json").read_text())
    kinds = [s["kind"] for s in plan["shards"]]
    assert kinds[-1] == "timeouts" and set(kinds[:-1]) == {"normal"}
    last = plan["shards"][-1]["id"]
    assert plan["mutants"][timeout]["shard"] == last
    assert (tmp_path / "plan" / f"shard-{last}.txt").read_text().split() == [timeout]
    assert plan["costs"]["matched"] == 1 and plan["costs"]["commit"] == "c0ffee"


def test_last_commit_reads_the_costs_file_and_is_empty_without_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "costs.json"
    assert shards.cmd_last_commit(path) == 0
    path.write_text(json.dumps(_costs_file({}, commit="abc123")))
    assert shards.cmd_last_commit(path) == 0
    assert capsys.readouterr().out.split() == ["abc123"]


def test_lpt_seeds_each_shard_with_a_survivor_and_stays_balanced_by_cost() -> None:
    costs = {"a": 10.0, "b": 9.0, "c": 6.0, "d": 5.0, "e": 4.0, "f": 2.0, "g": 1.0, "h": 1.0}
    survivors = {"g", "h", "f"}  # the cheapest ones are not what plain LPT puts on every shard
    plain = shards.lpt(costs, 3)
    assert not all(survivors & set(p) for p in plain)  # the fault: a shard holds none
    parts = shards.lpt(costs, 3, survivors)
    assert all(survivors & set(p) for p in parts)
    assert sorted(n for p in parts for n in p) == sorted(costs)
    loads = [sum(costs[n] for n in p) for p in parts]
    plain_loads = [sum(costs[n] for n in p) for p in plain]
    mean = sum(costs.values()) / 3  # 12.67: plain LPT tops out at 13, seeded at 14
    assert max(plain_loads) == 13.0 and max(loads) == 14.0 and max(loads) <= 1.15 * mean
    assert shards.lpt(costs, 3, survivors) == parts  # deterministic


def test_lpt_seeds_the_cheapest_survivors_and_counts_their_cost_in_the_loads() -> None:
    costs = {"p": 1.0, "q": 8.0, "r": 6.0, "u": 5.0, "v": 5.0}
    # Seeds p (1 s) and r (6 s), the two cheapest of three survivors, one per shard. Then q goes
    # to the 1 s shard, u to the 6 s one and v to the 9 s one: 14 s against 11 s. That holds only
    # if the seeds' own costs count in the loads.
    assert shards.lpt(costs, 2, {"p", "q", "r"}) == [["p", "q", "v"], ["r", "u"]]


def test_lpt_with_fewer_survivors_than_shards_places_by_cost_alone() -> None:
    costs = {"a": 10.0, "b": 9.0, "c": 6.0, "d": 5.0, "e": 1.0}
    assert shards.lpt(costs, 3, {"e", "d"}) == shards.lpt(costs, 3)


def _planned_survivor_costs(survivors: int) -> dict[str, dict[str, Any]]:
    """A last-sweep costs file whose first `survivors` F mutants survived, 3 s each."""
    return {n: {"seconds": 3.0, "class": "survived", "hash": "hash-f"} for n in NAMES[:survivors]}


def _plan_on_three_normal_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, survivors: int
) -> dict[str, Any]:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    monkeypatch.setenv("MUTATION_MAX_SHARDS", "3")
    monkeypatch.setenv("MUTATION_PLAN_MINUTES", "6.5")
    monkeypatch.setenv("MUTATION_MERGE_MINUTES", "0.5")
    monkeypatch.setenv("MUTATION_SHARD_OVERHEAD_MINUTES", "4")
    monkeypatch.setenv("MUTATION_RUNNER_SPREAD", "1")
    monkeypatch.setenv("MUTATION_TARGET_MINUTES", "11.001")  # no time left: the cap, 3 shards
    inputs = _plan_inputs(tmp_path, _costs_file(_planned_survivor_costs(survivors)))
    assert shards.cmd_plan(*inputs, tmp_path / "plan") == 0
    return json.loads((tmp_path / "plan" / "plan.json").read_text())


def _shards_holding_survivors(plan: dict[str, Any]) -> set[int]:
    return {m["shard"] for m in plan["mutants"].values() if m["class"] == "survived"}


def test_cmd_plan_puts_a_survivor_on_every_normal_shard_when_there_are_enough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Four cheap survivors, three normal shards; by cost alone the two costly non-survivors
    # (G's 10 s, F's 2 s) take shards of their own and a shard is left without a survivor.
    plan = _plan_on_three_normal_shards(tmp_path, monkeypatch, survivors=4)
    normal = [s["id"] for s in plan["shards"] if s["kind"] == "normal"]
    assert normal == [0, 1, 2]
    assert _shards_holding_survivors(plan) >= set(normal)
    placed = {n: m["shard"] for n, m in plan["mutants"].items()}
    # The first three survivors seed shards 0, 1 and 2; G's 10 s mutant, the fourth survivor and
    # F's fifth mutant (2 s) then go to the least loaded shards.
    assert placed == {
        NAMES[0]: 0,
        NAMES[1]: 1,
        NAMES[2]: 2,
        f"{G}__mutmut_1": 0,
        NAMES[3]: 1,
        NAMES[4]: 2,
    }
    assert sorted(plan["mutants"]) == sorted(NAMES)


def test_cmd_plan_with_fewer_survivors_than_shards_builds_and_only_bare_shards_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = _plan_on_three_normal_shards(tmp_path, monkeypatch, survivors=2)
    bare = sorted({0, 1, 2} - _shards_holding_survivors(plan))
    assert bare and len(bare) < 3  # fewer survivors than shards: some shards stay bare
    listed = ", ".join(map(str, bare))
    _write_tree(tmp_path, {"gdmutant/m.py.meta": _meta(dict.fromkeys(NAMES, 0))})
    capsys.readouterr()
    assert shards.cmd_drift(tmp_path / "plan", tmp_path, tmp_path / "lost.txt") == 0
    captured = capsys.readouterr()
    assert f"Normal shards that compared no survivor:** {listed}." in captured.out
    assert f"normal shard(s) {listed} compared no" in captured.err


def test_lpt_never_leaves_a_shard_empty_while_zero_cost_mutants_remain() -> None:
    parts = shards.lpt(dict.fromkeys("abcdefgh", 0.0), 4)
    assert sorted(len(p) for p in parts) == [2, 2, 2, 2]


def test_costs_record_measured_mutants_with_their_hash_and_leave_pending_ones_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_SHA", "f00d")
    codes = dict.fromkeys(NAMES, 1)
    codes[NAMES[1]] = 0
    codes[NAMES[2]] = None  # pending
    by_file: dict[str, dict] = {}
    for n, c in codes.items():
        by_file.setdefault("gdmutant/" + n.split(".")[1] + ".py.meta", {})[n] = c
    _write_tree(tmp_path, {rel: _meta(c) for rel, c in by_file.items()})
    out = tmp_path / "costs" / "costs.json"
    assert shards.cmd_costs(tmp_path, out) == 0
    data = json.loads(out.read_text())
    assert data["format"] == shards.COSTS_FORMAT and data["commit"] == "f00d"
    assert shards.valid_costs(data) is not None
    assert NAMES[2] not in data["mutants"]
    assert data["mutants"][NAMES[1]] == {"seconds": 0.5, "class": "survived", "hash": "hash-f"}
    assert shards.cmd_costs(tmp_path / "empty", out) == 1


def test_costs_keep_each_kills_witness_from_the_merged_guard_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    codes = {NAMES[0]: 1, NAMES[1]: 0, NAMES[2]: 1, NAMES[3]: 3, NAMES[4]: 1}
    _write_tree(tmp_path, {"gdmutant/m.py.meta": _meta(codes)})
    log = tmp_path / "guard.jsonl"
    failed = {"test": "tests/t.py::b", "when": "call", "secs": 0.41}
    lines = [
        {"mutant": NAMES[0], "pass": "cold", "failed": failed},
        # A survivor never has a witness, even if a line somehow named one.
        {"mutant": NAMES[1], "pass": "cold", "failed": failed},
        {"mutant": NAMES[2], "pass": "cold", "failed": None},  # killed, named nothing
        {"mutant": NAMES[4], "pass": "cold", "failed": {**failed, "secs": None}},
    ]
    log.write_text("".join(json.dumps(x) + "\n" for x in lines) + "not json\n", "utf-8")
    out = tmp_path / "costs.json"
    unconfirmed = tmp_path / "none.json"
    assert shards.main(["costs", str(tmp_path), str(out), str(unconfirmed), str(log)]) == 0
    # NAMES[4]'s witness has no usable time, so it is left out whole.
    assert "the cost of 5 mutants, 1 with a kill witness" in capsys.readouterr().out
    mutants = json.loads(out.read_text())["mutants"]
    assert mutants[NAMES[0]]["witness"] == "tests/t.py::b"
    assert mutants[NAMES[0]]["witness_seconds"] == 0.41
    for name in (NAMES[1], NAMES[2], NAMES[3], NAMES[4]):
        assert "witness" not in mutants[name] and "witness_seconds" not in mutants[name]
    assert shards.valid_costs(json.loads(out.read_text())) is not None
    # Without the log, the same sweep's costs carry no witness at all.
    assert shards.cmd_costs(tmp_path, out) == 0
    assert not any("witness" in e for e in json.loads(out.read_text())["mutants"].values())


# --- shard runs and stamps -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "moved",
    [
        "Removed 3 obsolete test names",
        "Found 2 new or changed tests, rerunning stats collection",
        "1 dependency file(s) changed; rerunning all mutants: uv.lock",
    ],
)
def test_check_run_fails_a_shard_whose_tests_moved_from_the_plans_stats(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], moved: str
) -> None:
    log = tmp_path / "run.log"
    log.write_text(f"{moved}\n" + DONE, encoding="utf-8")
    assert shards.cmd_check_run(log, _tree_plan(tmp_path)) == 1
    printed = capsys.readouterr()
    assert "mutmut changed or rebuilt the plan's stats" in printed.out + printed.err


def _stamped_dirs(tmp_path: Path, plan_dir: Path, results: list[dict[str, dict]]) -> list[Path]:
    dirs = []
    for k, metas in enumerate(results):
        d = tmp_path / f"mutmut-shard-{k}"
        _write_tree(d, metas)
        assert shards.cmd_stamp(plan_dir, k, d) == 0
        dirs.append(d)
    return dirs


def test_cmd_merge_needs_a_plan_every_shard_and_this_plans_stamps(tmp_path: Path) -> None:
    assert shards.cmd_merge(tmp_path / "noplan", tmp_path / "out", []) == 1
    plan_dir = _plan_dir(tmp_path, _plan(ASSIGN))
    dirs = _stamped_dirs(tmp_path, plan_dir, _shard_results(ASSIGN))
    assert shards.cmd_merge(plan_dir, tmp_path / "bad", dirs[:1]) == 1  # a shard went missing
    assert shards.cmd_merge(plan_dir, tmp_path / "out", dirs) == 0
    merged = json.loads((tmp_path / "out" / "mutants" / "gdmutant/m.py.meta").read_text())
    assert None not in merged["exit_code_by_key"].values()
    # A stale attempt's results, stamped with another plan, are refused.
    (dirs[1] / shards.STAMP_NAME).write_text(json.dumps({"plan_sha256": "0" * 64, "shard": 1}))
    assert shards.cmd_merge(plan_dir, tmp_path / "stale", dirs) == 1
    (dirs[1] / shards.STAMP_NAME).unlink()
    assert shards.cmd_merge(plan_dir, tmp_path / "unstamped", dirs) == 1


def test_the_merge_finds_shards_by_their_stamp_not_by_name_order(tmp_path: Path) -> None:
    # Sorted by name, mutmut-shard-10 comes before mutmut-shard-2. Eleven shards, the six mutants
    # on shards 5 to 10, so a mix-up puts a verdict on the wrong shard.
    assign = {n: 5 + i for i, n in enumerate(sorted(NAMES))}
    plan_dir = _plan_dir(tmp_path, _plan(assign))
    dirs = _stamped_dirs(tmp_path, plan_dir, _shard_results(assign))
    assert len(dirs) == 11
    assert shards.cmd_merge(plan_dir, tmp_path / "out", sorted(dirs, key=lambda d: d.name)) == 0
    assert shards.cmd_merge(plan_dir, tmp_path / "bad", dirs[:-1]) == 1  # shard 10 missing
    assert shards.cmd_merge(plan_dir, tmp_path / "twice", [*dirs, dirs[0]]) == 1


def test_merge_fails_when_shards_mutated_different_function_bodies() -> None:
    results = _shard_results(ASSIGN)
    results[1]["gdmutant/m.py.meta"]["hash_by_function_name"] = {"x_f": "another"}
    _, problems = shards.merge(_plan(ASSIGN), results)
    assert any("different function bodies" in p for p in problems)


# --- drift: last run's survivors, re-tested ------------------------------------------------------


def _drift_plan(classes: dict[str, str], restored: bool = True) -> dict[str, Any]:
    plan = _plan(dict.fromkeys(classes, 0))
    for name, cls in classes.items():
        plan["mutants"][name]["class"] = cls
    plan["costs"] = {"restored": restored}
    return plan


def test_any_verdict_but_survived_counts_a_survivor_as_lost() -> None:
    names = [f"{F}__mutmut_{i}" for i in range(6)]
    plan = _drift_plan(dict.fromkeys(names, "survived") | {f"{G}__mutmut_1": "killed"})
    codes = {names[0]: 0, names[1]: 1, names[2]: 36, names[3]: 35, names[4]: -11, names[5]: None}
    lost, compared = shards.lost_survivors(plan, codes)
    assert compared == 6
    assert lost == sorted(names[1:])  # killed, timeout, suspicious, segfault, no verdict


def _drift_tree(tmp_path: Path, plan: dict[str, Any], codes: dict[str, int | None]) -> Path:
    plan_dir = _plan_dir(tmp_path, plan)
    _write_tree(tmp_path, {"gdmutant/m.py.meta": _meta(codes)})
    return plan_dir


def test_cmd_drift_lists_lost_survivors_and_says_what_it_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    names = [f"{F}__mutmut_{i}" for i in range(4)]
    plan_dir = _drift_tree(
        tmp_path,
        _drift_plan(dict.fromkeys(names, "survived")),
        {names[0]: 0, names[1]: 0, names[2]: 1, names[3]: 0},
    )
    listing = tmp_path / "lost.txt"
    assert shards.cmd_drift(plan_dir, tmp_path, listing) == 0
    assert listing.read_text().split() == [names[2]]
    assert json.loads(listing.with_suffix(".json").read_text()) == {names[2]: "killed"}
    assert "compared 4 last-run survivors across 1 shard(s); 1 no longer survive" in (
        capsys.readouterr().out
    )
    assert "lost=1" in (tmp_path / "out").read_text()


def test_cmd_drift_warns_and_passes_when_restored_costs_matched_no_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    plan = _drift_plan({NAMES[0]: "killed"})
    plan["costs"] |= {"entries": 6, "survivors_in_file": 3, "matched": 1, "matched_survivors": 0}
    plan_dir = _drift_tree(tmp_path, plan, {NAMES[0]: 1})
    assert shards.cmd_drift(plan_dir, tmp_path, tmp_path / "lost.txt") == 0
    captured = capsys.readouterr()
    assert "::warning::" in captured.err and "compared nothing" in captured.err
    assert "No drift comparison this sweep" in captured.out
    # One warning, not a second per-shard one, and the one normal shard is still listed.
    assert captured.err.count("::warning::") == 1
    assert "Normal shards that compared no survivor:** 0." in captured.out


def test_cmd_drift_warns_and_passes_when_every_matched_survivor_is_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A later stage holds a matched survivor back: it has no verdict this sweep, so nothing is
    # compared. That is allowed-empty, not broken matching, and must not lock the sweep red.
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    plan = _drift_plan({NAMES[0]: "survived", NAMES[1]: "killed"})
    plan["deferred"] = [NAMES[0]]
    plan["costs"] |= {"entries": 2, "survivors_in_file": 1, "matched": 2, "matched_survivors": 1}
    plan_dir = _drift_tree(tmp_path, plan, {NAMES[1]: 1})  # no shard judged the deferred one
    listing = tmp_path / "lost.txt"
    assert shards.cmd_drift(plan_dir, tmp_path, listing) == 0
    captured = capsys.readouterr()
    assert "::warning::" in captured.err and "compared nothing" in captured.err
    assert "1 of them survivors" in captured.err and "1 mutant(s) are deferred" in captured.err
    assert "::error::" not in captured.err
    assert "compared 0 last-run survivors" in captured.out
    assert "all deferred" in captured.out
    assert listing.read_text() == ""
    assert "lost=0" in (tmp_path / "out").read_text()


def test_cmd_drift_compares_the_matched_survivors_that_are_not_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every matched survivor that is not deferred reaches the comparison, so no warning.
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    plan = _drift_plan(dict.fromkeys(NAMES[:3], "survived"))
    plan["deferred"] = [NAMES[0]]
    plan["costs"] |= {"matched": 3, "matched_survivors": 3}
    plan["mutants"][NAMES[0]]["shard"] = 1  # the deferred survivor sits on a shard of its own
    plan_dir = _drift_tree(tmp_path, plan, {NAMES[1]: 0, NAMES[2]: 1})
    listing = tmp_path / "lost.txt"
    assert shards.cmd_drift(plan_dir, tmp_path, listing) == 0
    captured = capsys.readouterr()
    # The shard count covers the same survivors as the comparison, so shard 1 is not counted.
    assert "compared 2 last-run survivors across 1 shard(s)" in captured.out
    assert "::warning::" not in captured.err and "::error::" not in captured.err
    assert listing.read_text().split() == [NAMES[2]]


def test_an_all_stale_costs_file_warns_for_one_sweep_and_the_next_compares_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every entry's function changed since (a refactor), so the plan matches nothing.
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_SHA", "sweep1")
    stale = {n: {"seconds": 3.0, "class": "survived", "hash": "old"} for n in NAMES}
    results, stats, costs, root = _plan_inputs(tmp_path, _costs_file(stale))
    assert shards.cmd_plan(results, stats, costs, root, tmp_path / "plan") == 0
    plan = json.loads((tmp_path / "plan" / "plan.json").read_text())
    assert plan["costs"]["matched"] == 0 and plan["costs"]["dropped_changed"] == len(NAMES)
    # Sweep 1: some survive, some do not; with nothing matched, drift warns and passes.
    swept = {
        "gdmutant/m.py.meta": _meta({n: 0 for n in NAMES if n.startswith(F)}),
        "gdmutant/n.py.meta": _meta({f"{G}__mutmut_1": 1}),
    }
    sweep1 = tmp_path / "sweep1"
    _write_tree(sweep1, swept)
    assert shards.cmd_drift(tmp_path / "plan", sweep1, tmp_path / "lost1.txt") == 0
    assert "compared nothing" in capsys.readouterr().err
    # Its costs are saved as usual...
    assert shards.cmd_costs(sweep1, costs) == 0
    # ...so the next plan matches again and its drift check really compares.
    assert shards.cmd_plan(results, stats, costs, root, tmp_path / "plan2") == 0
    plan2 = json.loads((tmp_path / "plan2" / "plan.json").read_text())
    assert plan2["costs"]["matched"] == len(NAMES)
    assert shards.cmd_drift(tmp_path / "plan2", sweep1, tmp_path / "lost2.txt") == 0
    assert "compared 5 last-run survivors" in capsys.readouterr().out


def test_cmd_drift_allows_a_first_sweep_and_needs_a_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert shards.cmd_drift(tmp_path / "noplan", tmp_path, tmp_path / "lost.txt") == 1
    plan_dir = _drift_tree(tmp_path, _drift_plan({NAMES[0]: "new"}, restored=False), {NAMES[0]: 1})
    assert shards.cmd_drift(plan_dir, tmp_path, tmp_path / "lost.txt") == 0
    captured = capsys.readouterr()
    assert "no survivors to compare with" in captured.out
    # The first sweep after a cost-cache loss says out loud that it has no drift guard.
    assert "No drift guard this sweep" in captured.out
    assert "::warning::" in captured.err and "no drift guard" in captured.err
    assert "::error::" not in captured.err


def _shard_kinds(plan: dict[str, Any], kinds: list[str]) -> None:
    plan["shards"] = [
        {"id": k, "kind": kind, "cost": 1.0, "mutants": 1} for k, kind in enumerate(kinds)
    ]


def test_cmd_drift_lists_and_warns_about_a_normal_shard_that_compared_no_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Normal shards 0 and 1 and a timeout-only shard 2; only shard 0 holds a last-run survivor.
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    plan = _drift_plan({NAMES[0]: "survived", NAMES[1]: "killed", NAMES[2]: "timeout"})
    plan["mutants"][NAMES[1]]["shard"] = 1
    plan["mutants"][NAMES[2]]["shard"] = 2
    _shard_kinds(plan, ["normal", "normal", "timeouts"])
    plan_dir = _drift_tree(tmp_path, plan, {NAMES[0]: 0, NAMES[1]: 1, NAMES[2]: 36})
    assert shards.cmd_drift(plan_dir, tmp_path, tmp_path / "lost.txt") == 0  # warns, never red
    captured = capsys.readouterr()
    # Exactly shard 1: not shard 0, which compared a survivor, nor timeout-only shard 2.
    assert "Normal shards that compared no survivor:** 1." in captured.out
    assert "::warning::" in captured.err and "normal shard(s) 1 compared no" in captured.err
    assert "::error::" not in captured.err
    assert "compared 1 last-run survivors across 1 shard(s)" in captured.out


def test_cmd_drift_lists_no_shard_when_every_normal_shard_compared_a_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    plan = _drift_plan({NAMES[0]: "survived", NAMES[1]: "survived"})
    plan["mutants"][NAMES[1]]["shard"] = 1
    _shard_kinds(plan, ["normal", "normal"])
    plan_dir = _drift_tree(tmp_path, plan, {NAMES[0]: 0, NAMES[1]: 0})
    assert shards.cmd_drift(plan_dir, tmp_path, tmp_path / "lost.txt") == 0
    captured = capsys.readouterr()
    assert "compared no survivor" not in captured.out
    assert "::warning::" not in captured.err


def test_cmd_drift_compared_nothing_warns_once_not_per_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    plan = _drift_plan({NAMES[0]: "killed", NAMES[1]: "killed"})
    plan["mutants"][NAMES[1]]["shard"] = 1
    _shard_kinds(plan, ["normal", "normal"])
    plan_dir = _drift_tree(tmp_path, plan, {NAMES[0]: 1, NAMES[1]: 1})
    assert shards.cmd_drift(plan_dir, tmp_path, tmp_path / "lost.txt") == 0
    captured = capsys.readouterr()
    assert "Normal shards that compared no survivor:** 0, 1." in captured.out
    assert captured.err.count("::warning::") == 1 and "compared nothing" in captured.err


def test_cmd_drift_counts_a_shard_with_no_kind_as_normal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A missing kind lists the shard rather than hiding it.
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    plan = _drift_plan({NAMES[0]: "survived", NAMES[1]: "killed"})
    plan["mutants"][NAMES[1]]["shard"] = 1
    plan["shards"] = [{"id": k, "cost": 1.0, "mutants": 1} for k in range(2)]
    plan_dir = _drift_tree(tmp_path, plan, {NAMES[0]: 0, NAMES[1]: 1})
    assert shards.cmd_drift(plan_dir, tmp_path, tmp_path / "lost.txt") == 0
    assert "Normal shards that compared no survivor:** 1." in capsys.readouterr().out


def _verify(tmp_path: Path, swept: dict[str, str], retest: dict[str, int | None]) -> int:
    listing = tmp_path / "lost.txt"
    listing.write_text("".join(f"{n}\n" for n in swept))
    listing.with_suffix(".json").write_text(json.dumps(swept))
    recheck, merged = tmp_path / "recheck", tmp_path / "merged"
    _write_tree(recheck, {"gdmutant/m.py.meta": _meta(retest)})
    sweep_codes = {n: 36 if v == "timeout" else 1 for n, v in swept.items()}
    _write_tree(merged, {"gdmutant/m.py.meta": _meta(sweep_codes)})
    return shards.cmd_drift_verify(recheck, listing, merged)


def _merged_codes(tmp_path: Path) -> dict[str, int | None]:
    return shards._codes(tmp_path / "merged")


def test_drift_verify_passes_real_kills(tmp_path: Path) -> None:
    names = [f"{F}__mutmut_{i}" for i in range(3)]
    assert _verify(tmp_path, dict.fromkeys(names, "killed"), dict.fromkeys(names, 1)) == 0


def test_drift_verify_fails_a_kill_that_survives_a_fresh_retest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [f"{F}__mutmut_{i}" for i in range(2)]
    assert _verify(tmp_path, dict.fromkeys(names, "killed"), {names[0]: 1, names[1]: 0}) == 1
    assert "reported it killed" in capsys.readouterr().out


def test_drift_verify_scores_an_unconfirmed_timeout_as_survived_and_lists_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    timeout, kill = f"{F}__mutmut_0", f"{F}__mutmut_1"
    assert _verify(tmp_path, {timeout: "timeout", kill: "killed"}, {timeout: 0, kill: 1}) == 0
    text = summary.read_text()
    assert f"unconfirmed timeout: sweep said timeout, fresh re-test survives: `{timeout}`" in text
    assert "1 unconfirmed timeout(s)" in text and "0 killed but survive" in text
    assert _merged_codes(tmp_path)[timeout] == 0  # scored as the re-test says
    assert _merged_codes(tmp_path)[kill] == 1


def test_drift_verify_names_every_retested_mutant_with_both_verdicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two mutants drift (one a kill that survives, one a timeout that survives) and one is killed
    # again. All three are named, so a reader sees the whole drift, not only the failures.
    false_kill, timeout, again = (f"{F}__mutmut_{i}" for i in range(3))
    swept = {false_kill: "killed", timeout: "timeout", again: "killed"}
    assert _verify(tmp_path, swept, {false_kill: 0, timeout: 0, again: 1}) == 1
    out = capsys.readouterr().out
    assert f"- re-tested `{false_kill}`: sweep killed, re-test survived" in out
    assert f"- re-tested `{timeout}`: sweep timeout, re-test survived" in out
    assert f"- re-tested `{again}`: sweep killed, re-test killed" in out
    assert out.count("- re-tested `") == 3
    named = [line.split("`")[1] for line in out.splitlines() if line.startswith("- re-tested `")]
    assert named == [false_kill, timeout, again]  # the listing's order
    # What was already reported stays: the error line and the summary counts.
    assert f"::error::{false_kill}: the sweep reported it killed" in out
    assert "3 re-tested; 1 still do not survive (real changes); 1 killed but survive" in out


def test_drift_verify_names_a_mutant_the_retest_never_judged_or_the_sweep_never_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    unjudged, unlisted, survives = (f"{F}__mutmut_{i}" for i in range(3))
    listing = tmp_path / "lost.txt"
    listing.write_text("".join(f"{n}\n" for n in (unjudged, unlisted, survives)))
    recheck = tmp_path / "recheck"  # no lost-survivors.json beside the listing
    _write_tree(recheck, {"gdmutant/m.py.meta": _meta({unjudged: None, unlisted: 1, survives: 0})})
    assert shards.cmd_drift_verify(recheck, listing, tmp_path / "merged") == 1
    out = capsys.readouterr().out
    assert f"- re-tested `{unjudged}`: sweep unknown, judged as killed, re-test no verdict" in out
    assert f"- re-tested `{unlisted}`: sweep unknown, judged as killed, re-test killed" in out
    # The error line below judges it as killed, so the line above says so instead of "unknown".
    assert f"- re-tested `{survives}`: sweep unknown, judged as killed, re-test survived" in out
    assert f"::error::{survives}: the sweep reported it killed" in out


def test_drift_verify_fails_a_lost_survivor_the_retest_never_judged(tmp_path: Path) -> None:
    name = f"{F}__mutmut_0"
    assert _verify(tmp_path, {name: "killed"}, {name: None}) == 1


def test_the_merge_scores_after_the_drift_retest_whatever_it_finds_and_saves_costs_last() -> None:
    steps = [s.get("name", "") for s in _workflow()["jobs"]["merge"]["steps"]]
    drift = steps.index("List last run's survivors that no longer survive")
    retest = steps.index("Re-test them in a fresh process")
    score = steps.index("Summarize the mutation score")
    save = steps.index("Save the mutant costs")
    assert drift < retest < score < save
    score_step = _workflow()["jobs"]["merge"]["steps"][score]
    assert score_step["if"].startswith("always()")  # written whatever the re-test found
    runs = "\n".join(s.get("run", "") for s in _workflow()["jobs"]["merge"]["steps"])
    assert "drift-verify .recheck lost-survivors.txt ." in runs


def test_the_scope_diffs_from_the_last_swept_commit() -> None:
    steps = _workflow()["jobs"]["mutation"]["steps"]
    scope = next(s for s in steps if s.get("id") == "scope")
    assert scope["env"]["LAST_SWEPT"] == "${{ steps.lastswept.outputs.commit }}"
    assert 'BASE="${LAST_SWEPT:-$GH_EVENT_BEFORE}"' in scope["run"]


def test_a_shards_results_are_stamped_and_replace_a_stale_attempts() -> None:
    steps = _workflow()["jobs"]["shard"]["steps"]
    runs = "\n".join(s.get("run", "") for s in steps)
    assert "mutmut_shards.py stamp shards" in runs
    upload = next(s for s in steps if s.get("name") == "Upload the shard's results")
    assert upload["with"]["overwrite"] is True and "shard-stamp.json" in upload["with"]["path"]


def test_the_locked_mutmut_is_the_version_these_scripts_were_checked_against() -> None:
    lock = (REPO / "uv.lock").read_text(encoding="utf-8")
    version = re.search(r'name = "mutmut"\nversion = "([^"]+)"', lock)
    assert version and version.group(1) == "3.10.0", (
        "mutmut moved. Before you update this test, re-check what scripts/mutmut_shards.py reads "
        "from it: the `mutmut results` line format, the `.meta` keys (exit_code_by_key, "
        "durations_by_key, hash_by_function_name), the log lines it greps (Running mutation "
        "testing, mutations/second, Removed N obsolete test names, Found N new or changed "
        "tests, dependency file(s) changed; rerunning all mutants, failed to "
        "collect stats, Failed to run clean test, Filtered for specific mutants, "
        "but nothing matches), the exit codes in CLASS_OF_CODE, that `mutmut run <names>` "
        "re-tests named mutants and loads saved stats, and that it tests named "
        "mutants fastest estimate first. mutmut also rebuilds the stats, and prints no line, when "
        "the pytest settings in [tool.mutmut] differ from the ones the stats were saved with, so "
        "the plan and the shards must read the same settings."
    )


# --- the re-test's own guards, from the design review --------------------------------------------


def test_drift_prepare_clears_the_listed_verdicts_so_an_unrun_retest_cannot_read_as_a_kill(
    tmp_path: Path,
) -> None:
    names = [f"{F}__mutmut_{i}" for i in range(3)]
    listing = tmp_path / "lost.txt"
    listing.write_text(f"{names[0]}\n{names[1]}\n")
    recheck = tmp_path / "recheck"
    _write_tree(recheck, {"gdmutant/m.py.meta": _meta(dict.fromkeys(names, 1))})
    assert shards.cmd_drift_prepare(recheck, listing) == 0
    meta = json.loads((recheck / "mutants" / "gdmutant/m.py.meta").read_text())
    assert meta["exit_code_by_key"] == {names[0]: None, names[1]: None, names[2]: 1}
    assert names[0] not in meta["durations_by_key"]
    # Left as it is, mutmut not re-testing one now fails drift-verify instead of passing it.
    listing.with_suffix(".json").write_text(json.dumps(dict.fromkeys(names[:2], "killed")))
    assert shards.cmd_drift_verify(recheck, listing, tmp_path) == 1


def test_drift_prepare_fails_on_an_empty_list_or_a_name_in_no_result(tmp_path: Path) -> None:
    recheck = tmp_path / "recheck"
    _write_tree(recheck, {"gdmutant/m.py.meta": _meta({NAMES[0]: 1})})
    listing = tmp_path / "lost.txt"
    assert shards.cmd_drift_prepare(recheck, listing) == 1  # missing
    listing.write_text("")
    assert shards.cmd_drift_prepare(recheck, listing) == 1  # empty
    listing.write_text("gdmutant.gone.x_q__mutmut_1\n")
    assert shards.cmd_drift_prepare(recheck, listing) == 1


def test_drift_verify_fails_without_a_list(tmp_path: Path) -> None:
    assert shards.cmd_drift_verify(tmp_path, tmp_path / "absent.txt", tmp_path) == 1


def test_an_unconfirmed_timeout_is_recorded_survived_but_scheduled_as_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    timeout = f"{F}__mutmut_0"
    assert _verify(tmp_path, {timeout: "timeout"}, {timeout: 0}) == 0
    unconfirmed = tmp_path / "lost.unconfirmed.json"
    assert json.loads(unconfirmed.read_text()) == {timeout: "timeout"}
    out = tmp_path / "costs.json"
    assert shards.cmd_costs(tmp_path / "merged", out, unconfirmed) == 0
    entry = json.loads(out.read_text())["mutants"][timeout]
    assert entry["class"] == "survived" and entry["schedule"] == "timeout"
    # The next plan compares it as a survivor and still gives it a timeout-only shard.
    _, classes, _ = shards.costs_for(
        [timeout], STATS, json.loads(out.read_text()), {timeout: "hash-f"}
    )
    assert classes[timeout] == "survived"
    assert shards.schedule_classes(classes)[timeout] == "timeout"
    timeout_shards, _ = shards.split_timeouts(
        {timeout: 9.0}, shards.schedule_classes(classes), 4, 6
    )
    assert timeout_shards == [[timeout]]


def test_check_stats_needs_the_plans_own_stats_file(tmp_path: Path) -> None:
    stats = tmp_path / "stats.json"
    stats.write_text('{"a": 1}')
    plan = _plan(ASSIGN) | {"stats_sha256": shards.hashlib.sha256(b'{"a": 1}').hexdigest()}
    plan_dir = _plan_dir(tmp_path, plan)
    assert shards.cmd_check_stats(plan_dir, stats) == 0
    stats.write_text('{"a": 2}')
    assert shards.cmd_check_stats(plan_dir, stats) == 1
    assert shards.cmd_check_stats(plan_dir, tmp_path / "absent.json") == 1


def test_an_earlier_attempts_extra_shard_is_ignored_while_this_plans_shards_are_all_there(
    tmp_path: Path,
) -> None:
    plan_dir = _plan_dir(tmp_path, _plan(ASSIGN))
    dirs = _stamped_dirs(tmp_path, plan_dir, _shard_results(ASSIGN))
    stale = tmp_path / "mutmut-shard-7"
    _write_tree(stale, _shard_results(ASSIGN)[0])
    (stale / shards.STAMP_NAME).write_text(json.dumps({"plan_sha256": "0" * 64, "shard": 7}))
    assert shards.cmd_merge(plan_dir, tmp_path / "out", [*dirs, stale]) == 0


def test_the_merge_saves_costs_only_after_a_passing_retest_and_checks_the_retest_log_first() -> (
    None
):
    steps = _workflow()["jobs"]["merge"]["steps"]
    for name in ("Record the mutant costs for the next plan", "Save the mutant costs"):
        step = next(s for s in steps if s.get("name") == name)
        assert "always()" not in step.get("if", ""), name  # never from a failed re-test
    retest = next(s for s in steps if s.get("name") == "Re-test them in a fresh process")
    assert retest["if"] == "steps.drift.outputs.lost != '0'"
    run = retest["run"]
    order = ["drift-prepare", 'mutmut" run', "check-run mutmut-recheck.log", "drift-verify"]
    positions = [run.index(part) for part in order]
    assert positions == sorted(positions)


def test_every_shard_checks_the_plans_stats_before_mutmut_runs() -> None:
    names = [s.get("name", "") for s in _workflow()["jobs"]["shard"]["steps"]]
    assert names.index("Check this shard holds the plan's stats") < names.index(
        "Run mutmut (report mode)"
    )


def test_a_missing_sweep_verdict_is_treated_as_killed_so_a_survive_fails(tmp_path: Path) -> None:
    name = f"{F}__mutmut_0"
    listing = tmp_path / "lost.txt"
    listing.write_text(f"{name}\n")  # no .json beside it
    recheck = tmp_path / "recheck"
    _write_tree(recheck, {"gdmutant/m.py.meta": _meta({name: 0})})
    assert shards.cmd_drift_verify(recheck, listing, tmp_path) == 1


def test_the_flat_stretch_limit_here_is_the_progress_checks_own() -> None:
    spec = importlib.util.spec_from_file_location(
        "check_mutmut_progress", REPO / "scripts" / "check_mutmut_progress.py"
    )
    assert spec and spec.loader
    progress = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(progress)
    assert shards.FLAT_STRETCH_LIMIT == progress.FLAT_STRETCH_LIMIT


def test_the_small_shard_warning_shows_only_without_last_run_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    entry = {"seconds": 3.0, "class": "survived", "hash": "hash-f"}
    results, stats, costs, root = _plan_inputs(tmp_path, _costs_file({NAMES[0]: entry}))
    assert shards.cmd_plan(results, stats, costs, root, tmp_path / "plan") == 0
    assert "barely fire" not in capsys.readouterr().out
    costs.unlink()
    assert shards.cmd_plan(results, stats, costs, root, tmp_path / "plan") == 0
    assert "barely fire" in capsys.readouterr().out


# --- the hang guard's log (tests/hang_guard.py, ADR-0023) ----------------------------------------


def _guard_root(tmp_path: Path, codes: dict[str, int | None]) -> Path:
    root = tmp_path / "merged"
    meta = root / "mutants" / "gdmutant" / "m.py.meta"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"exit_code_by_key": codes}), encoding="utf-8")
    return root


def _guard_log(shard: Path, lines: list[dict[str, Any]]) -> None:
    log = shard / "mutants" / "mutmut-hang-guard.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("".join(json.dumps(line) + "\n" for line in lines) + "not json\n", "utf-8")


def _call(test: str, secs: float, limit: float) -> dict[str, Any]:
    return {"test": test, "secs": secs, "clean": 0.1, "limit": limit}


def test_the_guard_check_names_a_mutant_that_ran_tests_but_left_no_line() -> None:
    codes = {"a": 0, "b": 1, "c": 36, "d": 3, "e": -24, "f": 33, "g": None}
    lines = [{"mutant": "a", "stopped": None, "closest": None}]
    missing, share, call = shards.guard_problems(codes, lines)
    # mutmut's own limit (-24), no tests (33) and no verdict (None) never get to write a line.
    assert missing == ["b", "c", "d"]
    assert share is None and call is None


def test_the_guard_check_reports_the_closest_call_of_a_run_it_did_not_stop() -> None:
    lines = [
        {"mutant": "a", "stopped": None, "closest": _call("t1", 3.0, 45.0)},
        {"mutant": "b", "stopped": None, "closest": _call("t2", 9.0, 45.0)},
        {"mutant": "c", "stopped": _call("t3", 50.0, 45.0), "closest": _call("t4", 40.0, 45.0)},
    ]
    missing, share, call = shards.guard_problems({"a": 1, "b": 0, "c": 36}, lines)
    assert missing == []
    assert share == pytest.approx(0.2)
    assert call == {"mutant": "b", **_call("t2", 9.0, 45.0)}


def test_the_guard_step_fails_an_inert_guard_and_passes_a_logged_sweep(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _guard_root(tmp_path, {"a": 0, "b": 36})
    one, two = tmp_path / "s1", tmp_path / "s2"
    _guard_log(one, [{"mutant": "a", "stopped": None, "closest": _call("t", 30.0, 45.0)}])
    out = tmp_path / "all.jsonl"
    assert shards.main(["guard", str(root), str(out), str(one)]) == 1
    assert "left no hang-guard line, e.g. b" in capsys.readouterr().out
    _guard_log(two, [{"mutant": "b", "stopped": _call("t", 46.0, 45.0), "closest": None}])
    assert shards.main(["guard", str(root), str(out), str(one), str(two)]) == 0
    said = capsys.readouterr().out
    assert "2 run(s) logged, 1 stopped" in said
    assert "closest passing call used 0.667 of its limit" in said
    assert "::warning::" in said  # above half its limit
    assert [json.loads(t)["mutant"] for t in out.read_text("utf-8").splitlines()] == ["a", "b"]


def _failed(test: str) -> dict[str, Any]:
    return {"test": test, "when": "call", "secs": 0.01}


def test_the_witness_report_counts_named_kills_and_witnesses_per_function() -> None:
    f1, f2, f3, f4 = (f"{F}__mutmut_{i}" for i in (1, 2, 3, 4))
    g1 = f"{G}__mutmut_1"
    codes = {f1: 1, f2: 1, f3: 3, f4: 0, g1: 1}
    lines = [
        {"mutant": f1, "failed": _failed("tests/t.py::a")},
        {"mutant": f2, "failed": _failed("tests/t.py::b")},
        {"mutant": f3, "failed": None},  # pytest's internal error: no test to name
        {"mutant": f4, "failed": _failed("tests/t.py::c")},  # survived: not a kill
        {"mutant": g1, "failed": {"when": "call"}},  # no test in it
        {"mutant": None, "failed": _failed("tests/t.py::d")},
    ]
    kills, named, per_function = shards.witness_report(codes, lines)
    assert kills == sorted([f1, f2, f3, g1])
    assert sorted(named) == [f1, f2]
    assert per_function == {F: 2, G: 0}


def test_the_guard_step_prints_the_witnesses_and_lists_the_kills_with_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _guard_root(tmp_path, {"a__mutmut_1": 1, "a__mutmut_2": 1, "b__mutmut_1": 0})
    shard = tmp_path / "s1"
    call = _call("t", 3.0, 45.0)
    _guard_log(
        shard,
        [
            {"mutant": "a__mutmut_1", "stopped": None, "closest": call, "failed": _failed("x")},
            {"mutant": "a__mutmut_2", "stopped": None, "closest": call, "failed": None},
            {"mutant": "b__mutmut_1", "stopped": None, "closest": call, "failed": None},
        ],
    )
    assert shards.main(["guard", str(root), str(tmp_path / "all.jsonl"), str(shard)]) == 0
    said = capsys.readouterr().out
    assert "Kill witnesses: 1 of 2 killed mutant(s) (50.00%) named the test" in said
    assert "1 function(s) with a killed mutant" in said
    assert "most 1 (`a`); 0 with none" in said
    assert "1 kill(s) named no test" in said and "- `a__mutmut_2`" in said


def test_the_guard_step_fails_when_kills_named_no_witness_at_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # What a hook that never ran looks like: the guard's lines are all there, and name nothing.
    root = _guard_root(tmp_path, {"a": 1, "b": 0})
    shard = tmp_path / "s1"
    call = _call("t", 3.0, 45.0)
    _guard_log(shard, [{"mutant": n, "stopped": None, "closest": call} for n in ("a", "b")])
    assert shards.main(["guard", str(root), str(tmp_path / "all.jsonl"), str(shard)]) == 1
    assert "kill-witness hook in tests/conftest.py did not run" in capsys.readouterr().out


def test_the_shards_tag_their_pass_and_the_costs_keep_the_witnesses() -> None:
    shard = _workflow()["jobs"]["shard"]["steps"]
    run = next(s for s in shard if s.get("name") == "Run mutmut (report mode)")
    assert run["env"]["GDMUTANT_SWEEP_PASS"] == "cold"
    merge = _workflow()["jobs"]["merge"]["steps"]
    names = [s.get("name", "") for s in merge]
    costs = merge[names.index("Record the mutant costs for the next plan")]["run"]
    assert costs.split()[-1] == "mutmut-hang-guard.jsonl"
    assert names.index("Check the hang guard ran on every mutant") < names.index(
        "Record the mutant costs for the next plan"
    )


def test_the_guard_step_with_no_logs_at_all_fails(tmp_path: Path) -> None:
    root = _guard_root(tmp_path, {"a": 1})
    assert shards.main(["guard", str(root), str(tmp_path / "all.jsonl")]) == 1


def test_the_sweep_keeps_the_guards_evidence_checks_it_and_retests_without_it() -> None:
    shard_steps = _workflow()["jobs"]["shard"]["steps"]
    upload = next(s for s in shard_steps if s.get("name") == "Upload the shard's results")
    assert "mutants/mutmut-hang-guard.jsonl" in upload["with"]["path"]
    assert "mutants/mutmut-hang-guard/" in upload["with"]["path"]
    merge = _workflow()["jobs"]["merge"]["steps"]
    names = [s.get("name", "") for s in merge]
    guard = names.index("Check the hang guard ran on every mutant")
    assert names.index("Merge the shards") < guard < names.index("Re-test them in a fresh process")
    assert "mutmut_shards.py guard . mutmut-hang-guard.jsonl" in merge[guard]["run"]
    retest = merge[names.index("Re-test them in a fresh process")]
    assert retest["env"]["GDMUTANT_HANG_GUARD"] == "0"


def test_the_guard_step_fails_a_guard_that_ran_but_timed_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # What a test ID that no longer matches mutmut's clean durations looks like: a line per run,
    # every one empty.
    root = _guard_root(tmp_path, {"a": 0, "b": 1})
    shard = tmp_path / "s1"
    _guard_log(shard, [{"mutant": n, "stopped": None, "closest": None} for n in ("a", "b")])
    assert shards.main(["guard", str(root), str(tmp_path / "all.jsonl"), str(shard)]) == 1
    assert "timed no call in any of them" in capsys.readouterr().out


# --- the plan's mutated tree, kept by every shard ------------------------------------------------


def _tree_root(tmp_path: Path, name: str = "root") -> Path:
    """A checkout with mutmut's settings, two source files, and mutmut's copy of each."""
    root = tmp_path / name
    (root / "pkg").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["pkg"]\n')
    (root / "pkg" / "m.py").write_text("def f():\n    return 1\n")
    (root / "pkg" / "py.typed").write_text("")
    (root / "mutants" / "pkg").mkdir(parents=True)
    (root / "mutants" / "pkg" / "m.py").write_text("def f():\n    return 2  # mutated\n")
    (root / "mutants" / "pkg" / "py.typed").write_text("")
    return root


def test_check_tree_keeps_a_tree_that_matches_and_dates_it_now(tmp_path: Path) -> None:
    root = _tree_root(tmp_path)
    plan = tmp_path / "plan"
    assert shards.main(["tree", str(plan), str(root)]) == 0
    tree = json.loads((plan / "tree.json").read_text())
    assert sorted(tree["files"]) == ["pkg/m.py", "pkg/py.typed"]
    mutated = root / "mutants" / "pkg" / "m.py"
    old = 946684800  # 2000-01-01: older than the source, so mutmut would generate it again
    shards.os.utime(mutated, (old, old))
    assert shards.main(["check-tree", str(plan), str(root)]) == 0
    # mutmut keeps a mutated copy only while it is newer than its source.
    assert mutated.stat().st_mtime > (root / "pkg" / "m.py").stat().st_mtime


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param(
            lambda r: (r / "pkg" / "m.py").write_text("def f():\n    return 3\n"),
            "differs from the source",
            id="a-different-source",
        ),
        pytest.param(
            lambda r: (r / "mutants" / "pkg" / "m.py").write_text("damaged"),
            "is not the one the plan generated",
            id="a-damaged-mutated-copy",
        ),
        pytest.param(
            lambda r: (r / "mutants" / "pkg" / "py.typed").write_text("x"),
            "is not the one the plan generated",
            id="a-changed-copied-file",
        ),
        pytest.param(
            lambda r: (r / "mutants" / "pkg" / "m.py").unlink(),
            "did not arrive with the plan",
            id="a-missing-mutated-copy",
        ),
        pytest.param(
            lambda r: (r / "pkg" / "new.py").write_text(""),
            "in this checkout but not in the plan's tree",
            id="a-new-source-file",
        ),
        pytest.param(
            lambda r: (r / "pkg" / "m.py").unlink(),
            "not in this checkout",
            id="a-removed-source-file",
        ),
        pytest.param(
            lambda r: (r / "mutants" / "pkg" / "stale.py").write_text(""),
            "no source file the plan recorded",
            id="a-mutated-module-with-no-source",
        ),
    ],
)
def test_check_tree_fails_on_any_tree_it_cannot_vouch_for(
    tmp_path: Path, change: Any, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree_root(tmp_path)
    plan = tmp_path / "plan"
    assert shards.main(["tree", str(plan), str(root)]) == 0
    change(root)
    capsys.readouterr()
    assert shards.main(["check-tree", str(plan), str(root)]) == 1
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(None, id="no-record"),
        pytest.param("{not json", id="unreadable"),
        pytest.param(json.dumps({"format": 1, "source_paths": ["pkg"], "files": {}}), id="empty"),
        pytest.param(json.dumps({"format": 99, "files": {"a": {}}}), id="another-format"),
    ],
)
def test_check_tree_fails_without_a_record_to_check_against(
    tmp_path: Path, record: str | None
) -> None:
    root = _tree_root(tmp_path)
    plan = tmp_path / "plan"
    plan.mkdir()
    if record is not None:
        (plan / "tree.json").write_text(record)
    assert shards.main(["check-tree", str(plan), str(root)]) == 1


def test_the_tree_record_fails_on_a_source_without_a_mutated_copy_or_no_source(
    tmp_path: Path,
) -> None:
    root = _tree_root(tmp_path)
    (root / "mutants" / "pkg" / "m.py").unlink()
    assert shards.main(["tree", str(tmp_path / "plan"), str(root)]) == 1
    empty = _tree_root(tmp_path, "empty")
    for path in (empty / "pkg").iterdir():
        path.unlink()
    assert shards.main(["tree", str(tmp_path / "plan2"), str(empty)]) == 1


#: A source date safely before any .pyc a test compiles now, so the two never share a clock tick.
SOURCE_DATE_NS = 1_700_000_000 * 10**9


def _timestamp_pyc(source: Path) -> Path:
    """Compile `source` the way an import does, after dating it in the past, as the plan's sources
    are: generated long before the stats run compiles them. Without the date, a file clock that
    ticks coarsely (Windows) can give the source and its .pyc the same timestamp."""
    import py_compile

    shards.os.utime(source, ns=(SOURCE_DATE_NS, SOURCE_DATE_NS))
    stamp = py_compile.PycInvalidationMode.TIMESTAMP
    return Path(py_compile.compile(str(source), doraise=True, invalidation_mode=stamp))


def test_relabel_keeps_the_code_and_makes_the_pyc_hash_checked(tmp_path: Path) -> None:
    source = tmp_path / "m.py"
    source.write_text("VALUE = 41 + 1\n")
    pyc = _timestamp_pyc(source)
    before = pyc.read_bytes()
    assert shards.relabel_pyc(source) is True
    after = pyc.read_bytes()
    assert after[:4] == before[:4] and after[16:] == before[16:]  # same magic, same code
    assert int.from_bytes(after[4:8], "little") == 0b11  # hash-based and checked (PEP 552)
    assert after[8:16] == importlib.util.source_hash(source.read_bytes())
    # Python's own loader now takes it whatever the source's date, and refuses it once the
    # source's bytes change: that is what lets a shard trust it after a download re-dates it.
    shards.os.utime(source, (1, 1))
    loader = importlib.machinery.SourceFileLoader("m", str(source))
    namespace: dict[str, Any] = {}
    exec(loader.get_code("m"), namespace)  # noqa: S102 - the module this test just wrote
    assert namespace["VALUE"] == 42
    assert pyc.read_bytes() == after  # read from the pyc, not compiled and written again
    source.write_text("VALUE = 0\n")
    namespace = {}
    exec(loader.get_code("m"), namespace)  # noqa: S102
    assert namespace["VALUE"] == 0


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda s, _: s.write_text("VALUE = 43\n"), id="source-rewritten"),
        pytest.param(lambda s, _: shards.os.utime(s, (5, 5)), id="source-redated"),
        pytest.param(
            lambda s, pyc: (
                s.write_text("VALUE = 43\n"),
                shards.os.utime(s, ns=(SOURCE_DATE_NS, SOURCE_DATE_NS)),
                shards.os.utime(pyc, ns=(SOURCE_DATE_NS, SOURCE_DATE_NS)),
            ),
            id="source-rewritten-in-the-same-tick",
        ),
    ],
)
def test_relabel_removes_a_pyc_python_would_not_trust(tmp_path: Path, change: Any) -> None:
    # The last case is the one Python's own check passes: same second, same size, and a .pyc
    # dated exactly as its source, which a coarse file clock gives a rewrite right after compiling.
    source = tmp_path / "m.py"
    source.write_text("VALUE = 42\n")
    pyc = _timestamp_pyc(source)
    change(source, pyc)
    assert shards.relabel_pyc(source) is False
    assert not pyc.exists()


def test_relabel_without_a_pyc_does_nothing(tmp_path: Path) -> None:
    source = tmp_path / "m.py"
    source.write_text("VALUE = 42\n")
    assert shards.relabel_pyc(source) is False


def test_every_shard_and_the_retest_keep_the_plans_tree_and_check_it_first() -> None:
    workflow = _workflow()
    plan = workflow["jobs"]["plan"]["steps"]
    runs = [s.get("run", "") for s in plan]
    stats = next(i for i, r in enumerate(runs) if "mutmut run" in r)
    tree = next(i for i, r in enumerate(runs) if "mutmut_shards.py tree shards ." in r)
    assert stats < tree  # after the stats run, whose bytecode it hands on
    upload = next(s for s in plan if s.get("name") == "Upload the plan")
    assert "mutants/gdmutant/" in upload["with"]["path"]
    shard = workflow["jobs"]["shard"]["steps"]
    runs = [s.get("run", "") for s in shard]
    check = next(i for i, r in enumerate(runs) if "mutmut_shards.py check-tree shards ." in r)
    assert check < next(i for i, r in enumerate(runs) if "mutmut run" in r)
    merge = workflow["jobs"]["merge"]["steps"]
    retest = next(s for s in merge if s.get("name") == "Re-test them in a fresh process")["run"]
    copy = retest.index("cp -r plan/mutants/gdmutant .recheck/mutants/")
    assert copy < retest.index("check-tree plan/shards .recheck") < retest.index('mutmut" run')


def test_the_scripts_defaults_are_the_workflows_settings() -> None:
    import inspect

    source = inspect.getsource(shards.cmd_plan)
    env = _workflow()["env"]
    for name, value in env.items():
        if not name.startswith("MUTATION_") or name == "MUTATION_CORES":
            continue
        default = re.search(rf'"{name}", ([0-9.]+)\)', source)
        assert default, name
        assert float(default.group(1)) == float(value), name


def test_a_timeout_shard_may_hold_what_a_normal_shard_will() -> None:
    # Run 46390227714's plan: 20 known timeouts (865.8 core-seconds) and 5,373.9 core-seconds of
    # everything else on ten normal shards. The bare budget (353 core-seconds) held 16 of the
    # timeouts in two shards and spilled 4 into normal shards; a normal shard's own load (537)
    # holds all 20 in the same two.
    timeouts = [48.8, 48.5, 48.5, 46.6, 46.5] + [45.3] * 3 + [45.2] * 9 + [45.1, 19.6, 19.5]
    costs = {f"t{i:02}": c for i, c in enumerate(timeouts)}
    costs |= {f"n{i:04}": 5373.9 / 880 for i in range(880)}
    schedules = {n: "timeout" if n.startswith("t") else "killed" for n in costs}
    settings = {"cap": 10, "target_min": 12, "overhead_min": 9.5, "cores": 4, "spread": 1.7}
    budget = shards.shard_budget(target_min=12, overhead_min=9.5, cores=4, spread=1.7)
    assert budget is not None and round(budget) == 353
    spilled = shards.split_timeouts(costs, schedules, 4, 2, budget)
    assert [len(p) for p in spilled[0]] == [8, 8] and len(spilled[1]) == 4
    sized = shards.timeout_budget(costs, schedules, budget, **settings)
    assert sized is not None and round(sized) == 537
    parts, left = shards.split_timeouts(costs, schedules, 4, 2, sized)
    assert sorted(len(p) for p in parts) == [10, 10] and left == []
    assert shards.timeout_budget(costs, schedules, None, **settings) is None


def test_check_tree_removes_bytecode_the_plan_did_not_record(tmp_path: Path) -> None:
    # A .pyc keeps a header that names its source and its source's hash, so a .pyc with the plan's
    # header and other code in it would pass any header check and import the wrong code.
    import py_compile

    root = _tree_root(tmp_path)
    mutated = root / "mutants" / "pkg" / "m.py"
    stamp = py_compile.PycInvalidationMode.TIMESTAMP
    pyc = _timestamp_pyc(mutated)
    plan = tmp_path / "plan"
    assert shards.main(["tree", str(plan), str(root)]) == 0
    recorded = json.loads((plan / "tree.json").read_text())["pycs"]
    assert list(recorded) == [pyc.relative_to(root / "mutants").as_posix()]
    # The recorded one is kept, and Python's loader takes it.
    assert shards.main(["check-tree", str(plan), str(root)]) == 0
    assert pyc.exists()
    # Another module's code behind the plan's header: removed, so the source compiles again.
    other = tmp_path / "o.py"
    other.write_text("def f():\n    return 999\n")
    foreign = Path(py_compile.compile(str(other), doraise=True, invalidation_mode=stamp))
    pyc.write_bytes(pyc.read_bytes()[:16] + foreign.read_bytes()[16:])
    stray = pyc.with_name("stray.cpython-312.pyc")
    stray.write_bytes(b"not recorded")
    assert shards.main(["check-tree", str(plan), str(root)]) == 0
    assert not pyc.exists() and not stray.exists()
    namespace: dict[str, Any] = {}
    exec(importlib.machinery.SourceFileLoader("m", str(mutated)).get_code("m"), namespace)  # noqa: S102
    assert namespace["f"]() == 2


def test_check_tree_removes_bytecode_another_python_compiled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree_root(tmp_path)
    mutated = root / "mutants" / "pkg" / "m.py"
    pyc = _timestamp_pyc(mutated)
    plan = tmp_path / "plan"
    assert shards.main(["tree", str(plan), str(root)]) == 0
    record = json.loads((plan / "tree.json").read_text())
    assert record["python"] == sys.version
    record["python"] = "3.12.0 (another build)"
    (plan / "tree.json").write_text(json.dumps(record))
    capsys.readouterr()
    assert shards.main(["check-tree", str(plan), str(root)]) == 0
    assert not pyc.exists()
    # Not fatal, since it costs time and never a verdict, but loud: an annotation in the summary.
    assert "::warning::removed 1 bytecode file(s)" in capsys.readouterr().out
    # A run that removes nothing warns about nothing.
    record["python"] = sys.version
    (plan / "tree.json").write_text(json.dumps(record))
    assert shards.main(["check-tree", str(plan), str(root)]) == 0
    assert "::warning::" not in capsys.readouterr().out


# --- what each command is given, and what a refusal says -----------------------------------------


def _record_command(monkeypatch: pytest.MonkeyPatch, function: str) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def record(*args: Any) -> int:
        calls.append(args)
        return 7

    monkeypatch.setattr(shards, function, record)
    return calls


@pytest.mark.parametrize(
    ("command", "count"),
    [
        ("last-commit", 1),
        ("plan", 5),
        ("check-run", 2),
        ("drift", 3),
        ("drift-verify", 3),
        ("check-stats", 2),
        ("drift-prepare", 2),
        ("tree", 2),
        ("check-tree", 2),
        ("summary", 2),
    ],
)
def test_main_hands_each_command_its_paths_in_order_and_refuses_another_count(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str, count: int
) -> None:
    # Swapped paths would check the wrong directory, and could pass.
    calls = _record_command(monkeypatch, "cmd_" + command.replace("-", "_"))
    names = [f"p{i}" for i in range(count)]
    assert shards.main([command, *names]) == 7
    assert calls == [tuple(Path(n) for n in names)]
    for wrong in (names[:-1], [*names, "extra"]):
        capsys.readouterr()
        assert shards.main([command, *wrong]) == 2
        assert shards.__doc__ in capsys.readouterr().err
    assert len(calls) == 1


def test_main_gives_stamp_its_shard_as_a_number(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_command(monkeypatch, "cmd_stamp")
    assert shards.main(["stamp", "plan", "3", "out"]) == 7
    assert calls == [(Path("plan"), 3, Path("out"))]
    assert shards.main(["stamp", "plan", "3"]) == 2
    assert shards.main(["stamp", "plan", "3", "out", "extra"]) == 2


@pytest.mark.parametrize("command", ["merge", "guard"])
def test_main_gives_merge_and_guard_every_shard_directory(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    calls = _record_command(monkeypatch, f"cmd_{command}")
    assert shards.main([command, "a", "b", "s0", "s1"]) == 7
    assert shards.main([command, "a", "b"]) == 7
    a, b = Path("a"), Path("b")
    assert calls == [(a, b, [Path("s0"), Path("s1")]), (a, b, [])]
    assert shards.main([command, "a"]) == 2


def test_the_guard_step_fails_when_it_timed_nothing_though_every_kill_named_its_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, shard = _guard_root(tmp_path, {"a": 1}), tmp_path / "s1"
    failed = {"test": "tests/test_a.py::a", "when": "call", "secs": 0.1}
    _guard_log(shard, [{"mutant": "a", "stopped": None, "closest": None, "failed": failed}])
    assert shards.main(["guard", str(root), str(tmp_path / "all.jsonl"), str(shard)]) == 1
    assert "timed no call in any of them" in capsys.readouterr().out


def test_main_gives_costs_its_two_optional_files(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_command(monkeypatch, "cmd_costs")
    names = ["root", "out", "unconfirmed", "log"]
    for count in (2, 3, 4):
        assert shards.main(["costs", *names[:count]]) == 7
    assert calls == [tuple(Path(n) for n in names[:count]) for count in (2, 3, 4)]
    assert shards.main(["costs", "root"]) == 2
    assert shards.main(["costs", *names, "extra"]) == 2


def test_the_merge_says_what_it_merged_and_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = NAMES[0]
    plan_dir = _plan_dir(tmp_path, _plan(ASSIGN, (held,)))
    dirs = _stamped_dirs(tmp_path, plan_dir, _shard_results(ASSIGN, skip=(held,)))
    # The stale one comes first, so the shards after it still have to be read.
    stale = tmp_path / "mutmut-shard-7"
    stale.mkdir()
    (stale / shards.STAMP_NAME).write_text(json.dumps({"plan_sha256": "0" * 64, "shard": 7}))
    assert shards.cmd_merge(plan_dir, tmp_path / "out", [stale, *dirs]) == 0
    # Every result file is written, not only the first.
    assert shards._codes(tmp_path / "out") == {n: None if n == held else 1 for n in NAMES}
    assert capsys.readouterr().out.splitlines() == [
        "Ignoring mutmut-shard-7: results from another plan (an earlier attempt).",
        "Merged 6 mutants from 2 shards; 1 pending.",
    ]


def test_the_merge_names_every_shard_it_cannot_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_dir = _plan_dir(tmp_path, _plan(ASSIGN))
    dirs = _stamped_dirs(tmp_path, plan_dir, _shard_results(ASSIGN))
    out = tmp_path / "out"
    unstamped = [tmp_path / "no-stamp-a", tmp_path / "no-stamp-b"]
    assert shards.cmd_merge(plan_dir, out, [*unstamped, dirs[0], dirs[0], dirs[1], dirs[1]]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "::error::no-stamp-a: no readable shard-stamp.json, so its plan is unknown",
        "::error::no-stamp-b: no readable shard-stamp.json, so its plan is unknown",
        "::error::mutmut-shard-0: a second result for shard 0",
        "::error::mutmut-shard-1: a second result for shard 1",
        "::error::4 problem(s) merging 6 shard result(s)",
    ]
    assert shards.cmd_merge(plan_dir, out, dirs[1:]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "::error::the plan has shards 0 to 1 but these came back: [1]",
        "::error::1 problem(s) merging 1 shard result(s)",
    ]
    assert shards.cmd_merge(tmp_path / "gone", out, dirs) == 1
    assert capsys.readouterr().out == f"::error::no readable plan under {tmp_path / 'gone'}\n"
    assert not out.exists()


def test_the_merge_prints_fifty_problems_and_counts_them_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_dir = _plan_dir(tmp_path, _plan(ASSIGN))
    missing = [tmp_path / f"s{i}" for i in range(60)]
    assert shards.cmd_merge(plan_dir, tmp_path / "out", missing) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 51
    assert lines[-1] == "::error::60 problem(s) merging 60 shard result(s)"


def test_merge_reports_every_bad_mutant_and_names_the_first_missing_and_unplanned() -> None:
    skipped = tuple(sorted(NAMES)[:2])
    _, problems = shards.merge(_plan(ASSIGN), _shard_results(ASSIGN, skip=skipped))
    assert problems == [f"{n}: 0 shards gave it a verdict, not exactly one" for n in skipped]
    gone = {f"gdmutant.gone.x_q__mutmut_{i}": 0 for i in (1, 2)}
    _, problems = shards.merge(_plan(ASSIGN | gone), _shard_results(ASSIGN))
    assert problems == [
        "2 planned mutant(s) are in no result file, e.g. gdmutant.gone.x_q__mutmut_1"
    ]
    smaller = {n: k for n, k in ASSIGN.items() if n not in skipped}
    _, problems = shards.merge(_plan(smaller), _shard_results(ASSIGN))
    assert problems[-1] == f"2 mutant(s) were never planned, e.g. {skipped[0]}"


def test_merge_compares_with_shard_0_and_drops_a_time_without_a_verdict() -> None:
    results = _shard_results(ASSIGN)
    del results[0]["gdmutant/n.py.meta"]
    assert (
        "shard 1 has different result files than shard 0" in shards.merge(_plan(ASSIGN), results)[1]
    )
    # A judged mutant keeps both of its shard's times.
    results = _shard_results(ASSIGN)
    judged = NAMES[1]
    results[ASSIGN[judged]]["gdmutant/m.py.meta"]["estimated_durations_by_key"][judged] = 7.0
    meta = shards.merge(_plan(ASSIGN), results)[0]["gdmutant/m.py.meta"]
    assert meta["durations_by_key"][judged] == 0.5
    assert meta["estimated_durations_by_key"][judged] == 7.0
    # A held-back mutant keeps no time from an earlier run, whichever field it is in.
    held = NAMES[0]
    results = _shard_results(ASSIGN, skip=(held,))
    for metas in results:
        meta = metas["gdmutant/m.py.meta"]
        meta["durations_by_key"][held] = meta["estimated_durations_by_key"][held] = 9.0
    merged, problems = shards.merge(_plan(ASSIGN, (held,)), results)
    assert problems == []
    assert held not in merged["gdmutant/m.py.meta"]["durations_by_key"]
    assert held not in merged["gdmutant/m.py.meta"]["estimated_durations_by_key"]


@pytest.mark.parametrize("change", [{"format": 0}, {"mutants": {}}])
def test_a_plan_of_another_format_or_with_no_mutant_is_no_plan(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    assert shards._load_plan(_plan_dir(tmp_path, _plan(ASSIGN))) == _plan(ASSIGN)
    assert shards._load_plan(_plan_dir(tmp_path, _plan(ASSIGN) | change)) is None


def test_a_stamp_names_its_plan_and_makes_its_directory(tmp_path: Path) -> None:
    plan_dir = _plan_dir(tmp_path, _plan(ASSIGN))
    out = tmp_path / "new" / "shard"
    assert shards.cmd_stamp(plan_dir, 1, out) == 0
    want = shards.hashlib.sha256((plan_dir / "plan.json").read_bytes()).hexdigest()
    assert json.loads((out / "shard-stamp.json").read_text()) == {"plan_sha256": want, "shard": 1}


def test_check_stats_says_which_file_is_wrong_and_needs_a_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stats = tmp_path / "stats.json"
    stats.write_text("{}")
    plan = _plan(ASSIGN) | {"stats_sha256": shards.hashlib.sha256(b"{}").hexdigest()}
    plan_dir = _plan_dir(tmp_path, plan)
    assert shards.cmd_check_stats(plan_dir, stats) == 0
    assert capsys.readouterr().out == f"{stats} matches the plan's stats.\n"
    refusal = f"::error::{stats} is not the stats file this shard's plan was made from\n"
    assert shards.cmd_check_stats(tmp_path / "no-plan", stats) == 1
    assert capsys.readouterr().out == refusal
    stats.write_text("{ }")
    assert shards.cmd_check_stats(plan_dir, stats) == 1
    assert capsys.readouterr().out == refusal
    stats.unlink()
    assert shards.cmd_check_stats(plan_dir, stats) == 1
    assert capsys.readouterr().out.startswith(f"::error::cannot read {stats}: ")


def test_check_run_says_what_it_found(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log, plan = tmp_path / "run.log", _tree_plan(tmp_path)
    assert shards.cmd_check_run(log, plan) == 1
    assert capsys.readouterr().out.startswith(f"::error::cannot read the mutmut log {log}: ")
    log.write_text(DONE, encoding="utf-8")
    assert shards.cmd_check_run(log, plan) == 0
    assert capsys.readouterr().out == (
        f"{log}: mutmut kept the plan's 2 mutated files, got through its baseline, kept the "
        "plan's stats, and finished.\n"
    )
    log.write_text(DONE.replace("0 files mutated", "4 files mutated"), encoding="utf-8")
    assert shards.cmd_check_run(log, plan) == 1
    assert "it generated 4 file(s) and kept 2, where it should have kept all 2" in (
        capsys.readouterr().out
    )
    for text, problem in (
        ("nothing useful\n", "mutmut's log does not say how it got its mutated tree"),
        (KEPT + "failed to collect stats\n", "mutmut never reached its mutation phase"),
        (KEPT + "Running mutation testing\n", "mutmut started testing mutants but did not finish"),
    ):
        log.write_text(text, encoding="utf-8")
        assert shards.cmd_check_run(log, plan) == 1
        assert problem in capsys.readouterr().out


@pytest.mark.parametrize("settings", ["", "source_paths = []\n", 'source_paths = "pkg"\n'])
def test_the_tree_record_needs_source_paths(tmp_path: Path, settings: str) -> None:
    root = _tree_root(tmp_path)
    (root / "pyproject.toml").write_text("[tool.mutmut]\n" + settings)
    with pytest.raises(ValueError, match="names no .tool.mutmut. source_paths"):
        shards.cmd_tree(tmp_path / "plan", root)


def test_last_commit_sets_the_step_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    costs, output = tmp_path / "costs.json", tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    costs.write_text(json.dumps(_costs_file({}, commit="abc123")))
    assert shards.cmd_last_commit(costs) == 0
    assert output.read_text().split() == ["commit=abc123"]


def test_check_tree_says_what_it_kept_and_why_a_record_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree_root(tmp_path)
    plan = tmp_path / "new" / "plan"  # the record makes its own directories
    for base in (root, root / "mutants"):
        (base / "pkg" / "n.py").write_text("N = 1\n")
    for name in ("m.py", "n.py"):
        _timestamp_pyc(root / "mutants" / "pkg" / name)
    assert shards.cmd_tree(plan, root) == 0
    assert capsys.readouterr().out == (
        "Recorded 3 mutated files; 2 of them keep hash-checked bytecode for the shards.\n"
    )
    strays = [root / "mutants" / "pkg" / f"stray{i}.pyc" for i in range(2)]
    for stray in strays:
        stray.write_bytes(b"not recorded")
    copies = [root / "mutants" / "pkg" / name for name in ("m.py", "n.py", "py.typed")]
    for copy in copies:
        shards.os.utime(copy, (1, 1))
    assert shards.cmd_check_tree(plan, root) == 0
    assert all(copy.stat().st_mtime > 1 for copy in copies)  # an old copy is generated again
    out = capsys.readouterr().out
    assert "::warning::removed 2 bytecode file(s) the plan did not record" in out
    assert "Kept the plan's 3 mutated files" in out and "Kept 2 bytecode file(s)" in out
    assert shards.cmd_tree(plan, root) == 0  # a second record replaces the first
    capsys.readouterr()
    record = plan / "tree.json"
    for text in ("[]", '{"format": 1, "files": []}'):
        record.write_text(text)
        assert shards.cmd_check_tree(plan, root) == 1
        want = f"::error::{record} is not a tree record this version wrote\n"
        assert capsys.readouterr().out == want
    for change, reason in (
        ({"format": 99}, "is not one this version wrote"),
        ({"files": {}}, "lists no file"),
    ):
        assert shards.cmd_tree(plan, root) == 0
        record.write_text(json.dumps(json.loads(record.read_text()) | change))
        capsys.readouterr()
        assert shards.cmd_check_tree(plan, root) == 1
        assert capsys.readouterr().out == f"::error::the plan's tree record {reason}\n"
    record.unlink()
    assert shards.cmd_check_tree(plan, root) == 1
    assert capsys.readouterr().out.startswith(
        f"::error::cannot read the plan's tree record in {plan}: "
    )


def test_a_plan_a_tree_and_a_cost_file_need_something_to_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    results, out = tmp_path / "results.txt", tmp_path / "out"
    unread = tmp_path / "unread"  # the refusal comes before any other file is opened
    results.write_text("")
    assert shards.cmd_plan(results, unread, unread, tmp_path, out) == 1
    assert capsys.readouterr().out == (
        "::error::`mutmut results` listed no mutants, so there is nothing to shard\n"
    )
    results.write_text(f"    {NAMES[1]}: killed\n    {NAMES[0]}: survived\n")
    assert shards.cmd_plan(results, unread, unread, tmp_path, out) == 1
    assert capsys.readouterr().out == (
        f"::error::2 mutant(s) already have a verdict before any shard ran (e.g. {NAMES[0]}); "
        "a plan must start from nothing\n"
    )
    root = _tree_root(tmp_path)
    (root / "mutants" / "pkg" / "m.py").unlink()
    assert shards.cmd_tree(out, root) == 1
    assert capsys.readouterr().out == (
        f"::error::pkg/m.py has no mutated copy under {root / 'mutants'}\n"
    )
    for name in ("m.py", "py.typed"):
        (root / "pkg" / name).unlink()
    assert shards.cmd_tree(out, root) == 1
    assert capsys.readouterr().out == (
        "::error::no source file under ['pkg'], so there is no mutated tree to record\n"
    )
    assert shards.cmd_costs(tmp_path / "gone", out) == 1
    assert capsys.readouterr().out == "::error::no measured mutant to record a cost for\n"
    assert not out.exists()


def test_check_tree_names_every_file_the_plan_does_not_know(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, plan = _tree_root(tmp_path), tmp_path / "plan"
    assert shards.cmd_tree(plan, root) == 0
    capsys.readouterr()
    for name in ("a", "b"):
        (root / "pkg" / f"{name}.txt").write_text("")
        (root / "mutants" / "pkg" / f"{name}.py").write_text("")
    assert shards.cmd_check_tree(plan, root) == 1
    assert capsys.readouterr().out.splitlines() == [
        "::error::pkg/a.txt is in this checkout but not in the plan's tree",
        "::error::pkg/b.txt is in this checkout but not in the plan's tree",
        "::error::pkg/a.py is in the mutated tree but is no source file the plan recorded",
        "::error::pkg/b.py is in the mutated tree but is no source file the plan recorded",
    ]


def test_drift_prepare_counts_across_files_and_says_what_it_could_not_clear(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f, g = NAMES[0], NAMES[-1]
    listing = tmp_path / "lost.txt"
    assert shards.cmd_drift_prepare(tmp_path, listing) == 1
    assert capsys.readouterr().out == f"::error::{listing} lists no mutant to re-test\n"
    metas = {"gdmutant/m.py.meta": _meta({f: 1}), "gdmutant/n.py.meta": _meta({g: 1})}
    # A listed mutant with a verdict and no time is cleared too.
    metas["gdmutant/n.py.meta"]["durations_by_key"] = {}
    metas["gdmutant/m.py.meta"]["estimated_durations_by_key"][f] = 0.5
    _write_tree(tmp_path, metas)
    listing.write_text(f"{f}\n{g}\n")
    assert shards.cmd_drift_prepare(tmp_path, listing) == 0
    assert capsys.readouterr().out == "Cleared 2 verdict(s) for the re-test to decide.\n"
    assert shards._codes(tmp_path) == {f: None, g: None}
    left = json.loads((tmp_path / "mutants" / "gdmutant" / "m.py.meta").read_text())
    assert left["durations_by_key"] == left["estimated_durations_by_key"] == {}
    listing.write_text(f"{f}\ngdmutant.gone.x_q__mutmut_1\n")
    assert shards.cmd_drift_prepare(tmp_path, listing) == 1
    assert capsys.readouterr().out == (
        "::error::cleared 1 of 2 listed mutants; the rest are in no result\n"
    )


def test_drift_verify_counts_each_outcome_and_names_the_first_with_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    real, false_a, false_b, late_a, late_b, none_a, none_b = (f"{F}__mutmut_{i}" for i in range(7))
    timeouts = {late_a: "timeout", late_b: "timeout"}
    swept = dict.fromkeys((real, false_a, false_b, none_a, none_b), "killed") | timeouts
    retest = {real: 1, none_a: None, none_b: None}
    retest |= dict.fromkeys((false_a, false_b, late_a, late_b), 0)
    assert _verify(tmp_path, swept, retest) == 1
    out = capsys.readouterr().out
    # Two of each, so a loop that stops after the first shows.
    for name in (false_a, false_b):
        assert f"::error::{name}: the sweep reported it killed, a fresh re-test says it s" in out
    for name in (late_a, late_b):
        assert f"sweep said timeout, fresh re-test survives: `{name}`" in out
        assert _merged_codes(tmp_path)[name] == 0
    assert json.loads((tmp_path / "lost.unconfirmed.json").read_text()) == timeouts
    assert out.count("- re-tested `") == 7
    assert f"::error::2 lost survivor(s) got no verdict in the re-test, e.g. {none_a}\n" in out
    assert (
        "7 re-tested; 1 still do not survive (real changes); 2 killed but survive (GM-10); "
        "2 unconfirmed timeout(s) or other verdicts scored as survived; 2 without a verdict."
    ) in out
    assert "::error::2 mutant(s) the sweep called killed survive in a fresh process: " in out
    absent = tmp_path / "absent.txt"
    assert shards.cmd_drift_verify(tmp_path, absent, tmp_path) == 1
    assert capsys.readouterr().out == (
        f"::error::{absent} lists no mutant, so the re-test judged nothing\n"
    )


def test_drift_verify_rescores_an_unconfirmed_timeout_in_every_result_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    f, g = NAMES[0], NAMES[-1]
    for tree, code in (("recheck", 0), ("merged", 36)):
        metas = {"gdmutant/m.py.meta": _meta({f: code}), "gdmutant/n.py.meta": _meta({g: code})}
        _write_tree(tmp_path / tree, metas)
    listing = tmp_path / "lost.txt"
    listing.write_text(f"{f}\n{g}\n")
    listing.with_suffix(".json").write_text(json.dumps({f: "timeout", g: "timeout"}))
    assert shards.cmd_drift_verify(tmp_path / "recheck", listing, tmp_path / "merged") == 0
    # Each file keeps only its own mutant: one written to both would be counted twice.
    for name, module in ((f, "m"), (g, "n")):
        meta = tmp_path / "merged" / "mutants" / "gdmutant" / f"{module}.py.meta"
        assert json.loads(meta.read_text())["exit_code_by_key"] == {name: 0}


def test_drift_lists_every_lost_survivor_and_counts_the_new_kills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    names = [f"{F}__mutmut_{i}" for i in range(7)]
    old = ["survived", "killed", "new", "new", "new", "survived", "survived"]
    classes = dict(zip(names, old, strict=True))
    codes = dict(zip(names, [0, 0, 1, 1, 0, 1, 36], strict=True))
    plan_dir = _drift_tree(tmp_path, _drift_plan(classes), codes)
    assert shards.cmd_drift(plan_dir, tmp_path, tmp_path / "lost.txt") == 0
    # Every lost survivor is listed, not only the first: the re-test reads this file.
    assert (tmp_path / "lost.txt").read_text() == f"{names[5]}\n{names[6]}\n"
    swept = json.loads((tmp_path / "lost.json").read_text())
    assert swept == {names[5]: "killed", names[6]: "timeout"}
    assert (tmp_path / "out").read_text() == "lost=2\n"
    assert "2 mutants with no last verdict were killed" in capsys.readouterr().out
    assert shards.cmd_drift(tmp_path / "gone", tmp_path, tmp_path / "lost.txt") == 1
    assert capsys.readouterr().out == "::error::no readable plan to check\n"


def test_the_summary_adds_up_the_planned_cost_of_each_class(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = _plan(ASSIGN)
    for i, entry in enumerate(plan["mutants"].values()):
        entry["class"], entry["cost"] = ("killed", 6000.0) if i < 2 else ("new", 1500.0)
    plan_dir = _plan_dir(tmp_path, plan)
    _write_tree(tmp_path, shards.merge(plan, _shard_results(ASSIGN))[0])
    assert shards.cmd_summary(plan_dir, tmp_path) == 0
    assert capsys.readouterr().out == (
        "### Sweep plan\n\n"
        "- **2 shard(s)**, stage `cold`; costs from test.\n"
        "- Planned cost by last verdict: killed 2 (200 core-min), new 4 (100 core-min).\n"
        "- **Pending: 0** mutant(s) have no verdict from this run, and none is shown "
        "from an earlier one.\n\n"
    )
    assert shards.cmd_summary(tmp_path / "gone", tmp_path) == 1
    assert capsys.readouterr().out == "::error::no readable plan to summarize\n"
