"""scripts/mutmut_cache.py: which cached mutmut verdicts a sweep may reuse (GM-53).

A cached verdict that should have been thrown away is the worst outcome this script can produce: a
"killed" that a weakened test no longer earns, reported as a score nobody re-checks. So most of
these tests build a small fake cache and change one thing at a time, and check that exactly the
verdicts that thing can move are dropped, and that anything the script cannot judge drops them all.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location("mutmut_cache", REPO / "scripts" / "mutmut_cache.py")
assert _spec and _spec.loader
cache = importlib.util.module_from_spec(_spec)
sys.modules["mutmut_cache"] = cache  # dataclasses look their module up while it loads
_spec.loader.exec_module(cache)

MOD = "gdmutant/mod.py"
SOURCE = "LIMIT = 3\n\n\ndef f(x):\n    return x + 1\n\n\ndef g(x):\n    return x * 2\n"
F, G = "gdmutant.mod.x_f", "gdmutant.mod.x_g"
T_F = "tests/test_f.py::test_f"  # reaches f
T_G = "tests/test_g.py::test_g"  # reaches g
T_BOTH = "tests/test_both.py::test_both"  # reaches both


def _project(root: Path, source: str = SOURCE) -> dict[str, str]:
    """A tiny tree mutmut would copy, and its inventory."""
    (root / "gdmutant").mkdir(parents=True, exist_ok=True)
    (root / MOD).write_text(source, encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    for name in ("test_f.py", "test_g.py", "test_both.py"):
        (root / "tests" / name).write_text(f"# {name}\n", encoding="utf-8")
    (root / "tests" / "conftest.py").write_text("# conftest\n", encoding="utf-8")
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
    (root / "docs" / "other.md").write_text("other\n", encoding="utf-8")
    return cache.inventory(root, ["gdmutant", "tests", "docs"])


def _reads(**modules: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "tests/test_f.py": {"reads": [], "wildcard": False},
        "tests/test_g.py": {"reads": ["docs/guide.md"], "wildcard": False},
        "tests/test_both.py": {"reads": [], "wildcard": False},
        "tests/test_mutation_baseline_inputs.py": {"reads": ["pyproject.toml"], "wildcard": False},
    }
    base.update(modules)
    return {"version": 1, "global": [], "global_wildcard": False, "modules": base}


def _cached(root: Path, files: dict[str, str], reads: Any = None) -> Any:
    manifest = {
        "schema": cache.SCHEMA,
        "key": "k",
        "commit": "abc",
        "files": files,
        "source": cache.source_details(root, files),
        "reads": _reads() if reads is None else reads,
    }
    stats = {
        "tests_by_mangled_function_name": {F: [T_F, T_BOTH], G: [T_G, T_BOTH]},
        "duration_by_test": {T_F: 0.1, T_G: 0.1, T_BOTH: 0.2},
        "stats_time": 1.0,
        "function_hashes": {},
        "function_dependencies": {},
        "config_fingerprint": {},
        "watched_file_hashes": {},
        "git_commit": "abc",
    }
    metas = {
        MOD: {
            "exit_code_by_key": {f"{F}__mutmut_1": 1, f"{F}__mutmut_2": 0, f"{G}__mutmut_1": 1},
            "hash_by_function_name": {},
            "durations_by_key": {},
            "estimated_durations_by_key": {},
        }
    }
    return cache.Cached(manifest, stats, metas)


def _codes(cached: Any) -> dict[str, int | None]:
    return dict(cached.metas[MOD]["exit_code_by_key"])


# --- nothing changed, one thing changed ----------------------------------------------------------


def test_an_unchanged_tree_reuses_every_verdict(tmp_path: Path) -> None:
    files = _project(tmp_path)
    plan, trimmed = cache.build_plan(tmp_path, _cached(tmp_path, files), files)
    assert plan.mode == "warm"
    assert (plan.reused, plan.reset, plan.total) == (3, 0, 3)
    assert plan.recollect == []
    assert None not in _codes(trimmed).values()


def test_a_changed_test_module_drops_every_verdict_its_tests_reach(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / "tests" / "test_g.py").write_text("# weakened\n", encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert plan.affected_modules == ["tests/test_g.py"]
    codes = _codes(trimmed)
    assert codes[f"{G}__mutmut_1"] is None  # test_g reaches g
    assert codes[f"{F}__mutmut_1"] == 1  # nothing that reaches f changed
    assert plan.reset == 1
    # Its stats are forgotten, so mutmut collects them again and finds what it reaches now.
    assert T_G in plan.recollect
    assert T_G not in trimmed.stats["duration_by_test"]
    assert all(T_G not in ts for ts in trimmed.stats["tests_by_mangled_function_name"].values())
    assert plan.old_reach[T_G] == [G]


def _project_inventory(root: Path) -> dict[str, str]:
    return cache.inventory(root, ["gdmutant", "tests", "docs"])


def test_a_deleted_test_module_drops_its_verdicts(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / "tests" / "test_both.py").unlink()
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert set(_codes(trimmed).values()) == {None}  # test_both reached f and g
    assert plan.reused == 0


def test_a_changed_data_file_drops_the_verdicts_its_readers_reach(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / "docs" / "guide.md").write_text("changed\n", encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert plan.affected_modules == ["tests/test_g.py"]
    assert _codes(trimmed)[f"{G}__mutmut_1"] is None
    assert _codes(trimmed)[f"{F}__mutmut_1"] == 1


def test_a_data_file_nobody_reads_drops_nothing(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / "docs" / "other.md").write_text("changed\n", encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert plan.affected_modules == []
    assert plan.reset == 0


def test_a_listed_directory_covers_a_file_added_to_it(tmp_path: Path) -> None:
    files = _project(tmp_path)
    reads = _reads(**{"tests/test_f.py": {"reads": ["docs/"], "wildcard": False}})
    cached = _cached(tmp_path, files, reads)
    (tmp_path / "docs" / "new.md").write_text("new\n", encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert plan.affected_modules == ["tests/test_f.py"]
    assert _codes(trimmed)[f"{F}__mutmut_1"] is None


def test_a_module_that_starts_a_subprocess_into_the_tree_reads_everything(tmp_path: Path) -> None:
    files = _project(tmp_path)
    reads = _reads(**{"tests/test_f.py": {"reads": [], "wildcard": True}})
    cached = _cached(tmp_path, files, reads)
    (tmp_path / "docs" / "other.md").write_text("changed\n", encoding="utf-8")
    plan, _ = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert plan.affected_modules == ["tests/test_f.py"]


def test_a_test_module_the_record_does_not_know_counts_as_reading_everything(
    tmp_path: Path,
) -> None:
    files = _project(tmp_path)
    reads = _reads()
    del reads["modules"]["tests/test_both.py"]
    cached = _cached(tmp_path, files, reads)
    (tmp_path / "docs" / "other.md").write_text("changed\n", encoding="utf-8")
    plan, _ = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert "tests/test_both.py" in plan.affected_modules


# --- when in doubt, start cold --------------------------------------------------------------------


@pytest.mark.parametrize(
    "reads",
    [
        pytest.param({"global": ["docs/guide.md"], "global_wildcard": False}, id="global-read"),
        pytest.param({"global": ["docs/"], "global_wildcard": False}, id="global-listing"),
        pytest.param({"global": [], "global_wildcard": True}, id="global-subprocess"),
    ],
)
def test_a_change_read_outside_any_module_starts_cold(
    tmp_path: Path, reads: dict[str, Any]
) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files, {**_reads(), **reads})
    (tmp_path / "docs" / "guide.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(cache.Cold, match="outside any one test module"):
        cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))


def test_a_changed_test_helper_starts_cold(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / "tests" / "conftest.py").write_text("# changed\n", encoding="utf-8")
    with pytest.raises(cache.Cold, match="helper"):
        cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))


@pytest.mark.parametrize(
    "reads",
    [
        pytest.param(None, id="missing"),
        pytest.param({"modules": {}}, id="empty"),
        pytest.param(
            {"modules": {"tests/test_mutation_baseline_inputs.py": {"reads": []}}}, id="no-sentinel"
        ),
    ],
)
def test_a_changed_data_file_without_a_trusted_record_starts_cold(
    tmp_path: Path, reads: Any
) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    cached.manifest["reads"] = reads
    (tmp_path / "docs" / "other.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(cache.Cold, match="trusted record"):
        cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))


def _write_cache(root: Path, cached: Any) -> None:
    (root / cache.CACHE_DIR).mkdir(parents=True, exist_ok=True)
    (root / cache.CACHE_DIR / cache.MANIFEST_NAME).write_text(json.dumps(cached.manifest))
    cache.install(cached, root / cache.CACHE_DIR / cache.MUTANTS)


def test_load_cache_refuses_a_missing_a_foreign_and_a_broken_cache(tmp_path: Path) -> None:
    with pytest.raises(cache.Cold, match="no cache"):
        cache.load_cache(tmp_path / cache.CACHE_DIR, "k")
    files = _project(tmp_path)
    _write_cache(tmp_path, _cached(tmp_path, files))
    assert cache.load_cache(tmp_path / cache.CACHE_DIR, "k").metas
    with pytest.raises(cache.Cold, match="different environment"):
        cache.load_cache(tmp_path / cache.CACHE_DIR, "other-key")
    meta = next((tmp_path / cache.CACHE_DIR).rglob("*.meta"))
    meta.write_text("{not json", encoding="utf-8")
    with pytest.raises(cache.Cold, match="unreadable"):
        cache.load_cache(tmp_path / cache.CACHE_DIR, "k")


def test_load_cache_refuses_an_older_schema(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    cached.manifest["schema"] = cache.SCHEMA - 1
    _write_cache(tmp_path, cached)
    with pytest.raises(cache.Cold, match="schema"):
        cache.load_cache(tmp_path / cache.CACHE_DIR, "k")


def test_the_environment_key_moves_with_every_key_file(tmp_path: Path) -> None:
    for name in cache.KEY_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("a", encoding="utf-8")
    before = cache.environment_key(tmp_path)
    assert cache.environment_key(tmp_path) == before
    for name in cache.KEY_FILES:
        (tmp_path / name).write_text("b", encoding="utf-8")
        after = cache.environment_key(tmp_path)
        assert after != before, name
        before = after


def test_the_key_files_cover_the_lockfile_the_config_and_the_workflow() -> None:
    # Only names: `.python-version` is not copied into mutmut's tree, where this test also runs.
    assert {"uv.lock", "pyproject.toml", ".github/workflows/mutation.yml"} <= set(cache.KEY_FILES)


# --- source changes ------------------------------------------------------------------------------


def test_a_changed_function_is_left_to_mutmut_and_its_tests_are_recollected(
    tmp_path: Path,
) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / MOD).write_text(SOURCE.replace("x + 1", "x + 2"), encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert plan.changed_functions == [F]
    assert set(plan.recollect) == {T_F, T_BOTH}  # whatever reaches f may now reach more
    assert plan.reset == 0  # mutmut resets f's own mutants from its function hash
    assert plan.reused == 1  # only g's verdict is counted as reused
    assert F in plan.retested_functions


def test_a_changed_module_constant_drops_every_verdict_in_that_file(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / MOD).write_text(SOURCE.replace("LIMIT = 3", "LIMIT = 4"), encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert set(plan.changed_functions) == {F, G}
    assert set(_codes(trimmed).values()) == {None}


def test_the_module_skeleton_sees_constants_but_not_function_bodies() -> None:
    base = cache.module_skeleton(SOURCE)
    assert cache.module_skeleton(SOURCE.replace("x + 1", "x - 1")) == base
    assert cache.module_skeleton(SOURCE.replace("LIMIT = 3", "LIMIT = 9")) != base
    assert cache.module_skeleton(SOURCE + "\nimport os\n") != base
    assert cache.module_skeleton("def (") != base  # unparseable still hashes


def test_function_hashes_are_mutmuts_own() -> None:
    from mutmut.mutation.file_mutation import compute_function_hashes

    assert cache.function_hashes(SOURCE) == compute_function_hashes(SOURCE)
    assert set(cache.function_hashes(SOURCE)) == {"x_f", "x_g"}
    assert cache.qualified(MOD, "x_f") == F
    assert cache.function_of(f"{F}__mutmut_12") == F


# --- reconcile: tests that started or stopped reaching a function --------------------------------


def _plan_after_test_change(tmp_path: Path) -> Any:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / MOD).write_text(SOURCE.replace("x * 2", "x * 3"), encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    return plan, trimmed


def test_moved_functions_are_the_ones_a_watched_test_gained_or_lost(tmp_path: Path) -> None:
    plan, _ = _plan_after_test_change(tmp_path)  # g changed: T_G and T_BOTH are watched
    stats = {"tests_by_mangled_function_name": {F: [T_F, T_G], G: [T_BOTH]}}
    # T_G swapped g for f; T_BOTH stopped reaching f. Both functions' test sets moved (reconcile
    # then skips g, whose mutants the first pass already re-tested because g itself changed).
    assert cache.moved_functions(plan, stats) == {F, G}


def test_a_brand_new_test_moves_everything_it_reaches(tmp_path: Path) -> None:
    plan, _ = _plan_after_test_change(tmp_path)
    stats = {
        "tests_by_mangled_function_name": {
            F: [T_F, T_BOTH, "tests/test_new.py::test_new"],
            G: [T_G, T_BOTH],
        }
    }
    assert cache.moved_functions(plan, stats) == {F}


def test_reconcile_resets_and_lists_the_moved_mutants_not_already_retested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, trimmed = _plan_after_test_change(tmp_path)
    plan.save(tmp_path / cache.WORK_DIR)
    cache.install(trimmed, tmp_path / cache.MUTANTS)
    stats = {"tests_by_mangled_function_name": {F: [T_F, T_G], G: [T_BOTH]}}
    (tmp_path / cache.MUTANTS / cache.STATS_NAME).write_text(json.dumps(stats))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert cache.cmd_reconcile(tmp_path) == 0
    rerun = (tmp_path / cache.WORK_DIR / cache.RERUN_NAME).read_text().split()
    assert sorted(rerun) == [f"{F}__mutmut_1", f"{F}__mutmut_2"]
    meta = json.loads(next((tmp_path / cache.MUTANTS).rglob("*.meta")).read_text())
    assert meta["exit_code_by_key"][f"{F}__mutmut_1"] is None


def test_reconcile_on_a_cold_run_reruns_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.Plan(mode="cold", reason="no cache").save(tmp_path / cache.WORK_DIR)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert cache.cmd_reconcile(tmp_path) == 0
    assert (tmp_path / cache.WORK_DIR / cache.RERUN_NAME).read_text() == ""


# --- the logs ------------------------------------------------------------------------------------

FROWN = "\U0001f641"


def _progress(done: int, total: int, survived: int) -> str:
    counters = f"\U0001f389 1 \U0001fae5 0  \u23f0 0  \U0001f914 0  {FROWN} {survived}"
    return f"\r\u280b {done}/{total}  {counters}  \U0001f507 0"


COMPLETE = (
    "    done\nRunning mutation testing\n"
    + _progress(90, 100, 10)
    + _progress(95, 100, 11)
    + _progress(100, 100, 12)
    + "\n\n2.50 mutations/second\n"
)


def test_a_complete_log_passes_and_counts_only_what_this_run_tested() -> None:
    assert cache.run_problem(COMPLETE) is None
    assert cache.retested(COMPLETE) == 10  # it started with 90 verdicts in place


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param(
            "Running stats\nfailed to collect stats. runner returned 1\n", "baseline", id="stats"
        ),
        pytest.param("Running clean tests\nFailed to run clean test\n", "baseline", id="clean"),
        pytest.param("", "baseline", id="empty"),
        pytest.param(
            "Running mutation testing\n" + _progress(5, 100, 0), "did not finish", id="cut"
        ),
    ],
)
def test_a_run_that_never_tested_or_never_finished_fails(text: str, reason: str) -> None:
    problem = cache.run_problem(text)
    assert problem is not None and reason in problem


def test_check_run_fails_without_logs_and_on_any_bad_log(tmp_path: Path) -> None:
    assert cache.cmd_check_run([]) == 1
    good, bad = tmp_path / "good.log", tmp_path / "bad.log"
    good.write_text(COMPLETE, encoding="utf-8")
    bad.write_text("Failed to run clean test\n", encoding="utf-8")
    assert cache.cmd_check_run([str(good)]) == 0
    assert cache.cmd_check_run([str(good), str(bad)]) == 1


def test_a_log_with_no_progress_retested_nothing() -> None:
    assert cache.retested("") == 0


def test_the_summary_reports_the_retested_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    cache.Plan(mode="warm", restored_from="abcdef", reused=90, total=100).save(
        tmp_path / cache.WORK_DIR
    )
    log = tmp_path / "mutmut-run.log"
    log.write_text(COMPLETE, encoding="utf-8")
    assert cache.cmd_summary(tmp_path, [str(log)]) == 0
    assert "Re-tested:** 10" in capsys.readouterr().out
    assert "retested=10" in out.read_text()


# --- the reference check -------------------------------------------------------------------------


def test_compare_flags_a_cached_kill_the_fresh_sweep_does_not_confirm() -> None:
    expected = {"a__mutmut_1": 1, "a__mutmut_2": 0, "a__mutmut_3": 1, "b__mutmut_1": 0}
    fresh = {"a__mutmut_1": 36, "a__mutmut_2": 0, "a__mutmut_3": 0, "b__mutmut_1": 1}
    compared, mismatches = cache.compare(expected, fresh, moved={"b"})
    assert compared == 3  # b moved, so its old verdict was never going to be reused
    assert mismatches == [("a__mutmut_3", "detected", "survived")]  # killed vs timeout agree


def test_compare_skips_noisy_verdicts_and_vanished_mutants() -> None:
    expected = {"a__mutmut_1": 35, "a__mutmut_2": 1}
    compared, mismatches = cache.compare(expected, {"a__mutmut_1": 1}, moved=set())
    assert (compared, mismatches) == (0, [])


def test_cmd_compare_fails_on_a_disagreement_and_passes_when_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    cache.install(cached, tmp_path / cache.MUTANTS)
    work = tmp_path / cache.WORK_DIR
    cache.Plan(mode="cold", reason="no cache was restored").save(work)
    (work / cache.EXPECTED_NAME).write_text("{}")
    assert cache.cmd_compare(tmp_path) == 0  # allowed-empty, and says so
    assert "Nothing to compare" in capsys.readouterr().out
    (work / cache.EXPECTED_NAME).write_text(json.dumps({f"{F}__mutmut_2": 1}))  # fresh: survived
    assert cache.cmd_compare(tmp_path) == 1
    (work / cache.EXPECTED_NAME).write_text(json.dumps({f"{F}__mutmut_2": 0}))
    assert cache.cmd_compare(tmp_path) == 0


def test_expected_verdicts_leave_out_reset_and_changed_ones(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / "tests" / "test_g.py").write_text("# changed\n", encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert cache.expected_verdicts(plan, trimmed) == {f"{F}__mutmut_1": 1, f"{F}__mutmut_2": 0}


# --- saving and restoring, end to end ------------------------------------------------------------


def _mutmut_project(root: Path) -> None:
    _project(root)
    (root / "pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths = ["gdmutant"]\nalso_copy = ["docs"]\n', encoding="utf-8"
    )
    for name in cache.KEY_FILES:
        if not (root / name).exists():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("x", encoding="utf-8")


def test_stage_refuses_without_a_trusted_record_of_reads(tmp_path: Path) -> None:
    _mutmut_project(tmp_path)
    cache.install(_cached(tmp_path, {}), tmp_path / cache.MUTANTS)
    assert cache.cmd_stage(tmp_path) == 1
    work = tmp_path / cache.WORK_DIR
    work.mkdir()
    (work / cache.READS_NAME).write_text(json.dumps({"modules": {}}))
    assert cache.cmd_stage(tmp_path) == 1


def test_stage_refuses_when_mutants_holds_no_results(tmp_path: Path) -> None:
    _mutmut_project(tmp_path)
    work = tmp_path / cache.WORK_DIR
    work.mkdir()
    (work / cache.READS_NAME).write_text(json.dumps(_reads()))
    assert cache.cmd_stage(tmp_path) == 1


def test_a_staged_cache_restores_warm_and_reuses_everything_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("GITHUB_SHA", "f" * 40)
    _mutmut_project(tmp_path)
    cache.install(_cached(tmp_path, {}), tmp_path / cache.MUTANTS)
    work = tmp_path / cache.WORK_DIR
    work.mkdir()
    (work / cache.READS_NAME).write_text(json.dumps(_reads()))
    assert cache.cmd_stage(tmp_path) == 0
    manifest = json.loads((tmp_path / cache.CACHE_DIR / cache.MANIFEST_NAME).read_text())
    assert manifest["commit"] == "f" * 40
    assert MOD in manifest["files"] and "docs/guide.md" in manifest["files"]
    # The next run: mutmut's tree is gone, only the cache came back.
    import shutil

    shutil.rmtree(tmp_path / cache.MUTANTS)
    assert cache.cmd_prepare(tmp_path, expect=False) == 0
    plan = cache.Plan.load(work)
    assert plan.mode == "warm", plan.reason
    assert plan.reused == 3
    assert (tmp_path / cache.MUTANTS / cache.STATS_NAME).is_file()
    # And with a changed key file, it starts cold and leaves mutants/ alone.
    shutil.rmtree(tmp_path / cache.MUTANTS)
    (tmp_path / "uv.lock").write_text("bumped", encoding="utf-8")
    assert cache.cmd_prepare(tmp_path, expect=False) == 0
    plan = cache.Plan.load(work)
    assert plan.mode == "cold" and "environment" in plan.reason
    assert not (tmp_path / cache.MUTANTS).exists()


def test_the_real_tree_inventory_covers_what_mutmut_copies() -> None:
    entries = cache.copied_paths(REPO)
    assert {"gdmutant", "tests", "docs", "corpus", "pyproject.toml"} <= set(entries)


# --- the workflow wiring -------------------------------------------------------------------------


def _steps() -> list[dict[str, Any]]:
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "mutation.yml").read_text("utf-8"))
    return workflow["jobs"]["mutation"]["steps"]


def _step(prefix: str) -> dict[str, Any]:
    return next(s for s in _steps() if s.get("name", "").startswith(prefix))


def test_the_workflow_saves_the_cache_only_after_every_check_passed() -> None:
    names = [s.get("name", "") for s in _steps()]
    save = names.index("Save the results cache")
    for check in (
        "Run mutmut",
        "Check the survivor count",
        "Re-test the mutants",
        "Check that every mutmut pass",
        "Summarize the mutation score",
        "Check the cached verdicts",
        "Stage the results",
    ):
        assert any(n.startswith(check) for n in names[:save]), check
    assert _step("Save the results cache")["if"].startswith("success()")
    assert _step("Stage the results")["if"].startswith("success()")


def test_the_workflow_records_reads_on_the_first_pass_only() -> None:
    assert "GDMUTANT_RECORD_READS" in _step("Run mutmut")["env"]
    assert "GDMUTANT_RECORD_READS" not in _step("Re-test the mutants").get("env", {})


def test_the_workflow_checks_runs_and_reports_the_retested_count() -> None:
    assert "mutmut_cache.py check-run" in _step("Check that every mutmut pass")["run"]
    assert "mutmut_cache.py summary" in _step("Summarize the mutation score")["run"]
    assert "mutmut_cache.py compare" in _step("Check the cached verdicts")["run"]
    assert "reference" in _step("Check the cached verdicts")["if"]


def test_the_workflow_never_caches_the_mutants_tree_itself() -> None:
    for prefix in ("Restore the results cache", "Save the results cache"):
        assert _step(prefix)["with"]["path"] == str(cache.CACHE_DIR)


def test_the_uploaded_results_survive_a_failed_or_cancelled_run() -> None:
    assert _step("Upload the sweep's results")["if"].startswith("always()")


def test_the_reference_sweep_has_its_own_uncancelled_concurrency_group() -> None:
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "mutation.yml").read_text("utf-8"))
    concurrency = workflow["concurrency"]
    assert "schedule" in concurrency["group"] and "reference" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "schedule" in workflow[True]


def test_results_for_a_deleted_source_file_are_dropped(tmp_path: Path) -> None:
    files = _project(tmp_path)
    cached = _cached(tmp_path, files)
    (tmp_path / MOD).unlink()
    plan, trimmed = cache.build_plan(tmp_path, cached, _project_inventory(tmp_path))
    assert trimmed.metas == {}
    assert (plan.total, plan.reused) == (0, 0)
