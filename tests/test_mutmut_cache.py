"""scripts/mutmut_cache.py: which cached mutmut verdicts a sweep may reuse (GM-53).

A cached verdict that should have been thrown away is the worst outcome this script can produce: a
"killed" that a change no longer earns, reported as a score nobody re-checks. So most of these
tests build a small fake cache, change one thing, and check that every verdict that change can move
is dropped, and that anything the script cannot judge drops them all.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import shutil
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

# Three source files: b imports a, c imports b (so c reaches a only through b), d stands alone.
A, B, C, D = "gdmutant/a.py", "gdmutant/b.py", "gdmutant/c.py", "gdmutant/d.py"
SOURCES = {
    "gdmutant/__init__.py": "",
    A: "TABLE = {1: 2}\n\n\ndef f(x):\n    return TABLE.get(x, x) + 1\n",
    B: "from gdmutant.a import f\n\n\ndef g(x):\n    return f(x) * 2\n",
    C: "from . import b\n\n\ndef h(x):\n    return b.g(x) - 1\n",
    D: "def k(x):\n    return x\n",
}
F, G, H, K = "gdmutant.a.x_f", "gdmutant.b.x_g", "gdmutant.c.x_h", "gdmutant.d.x_k"
T_F = "tests/test_f.py::test_f"  # reaches f
T_G = "tests/test_g.py::test_g"  # reaches g, and f through it
T_H = "tests/test_h.py::test_h"  # reaches h, g and f
T_K = "tests/test_k.py::test_k"  # reaches k only
MODULES = ["tests/test_f.py", "tests/test_g.py", "tests/test_h.py", "tests/test_k.py"]
MUTANTS = {
    A: {f"{F}__mutmut_1": 1, f"{F}__mutmut_2": 0},
    B: {f"{G}__mutmut_1": 1},
    C: {f"{H}__mutmut_1": 0},
    D: {f"{K}__mutmut_1": 1},
}
MAPPING = {F: [T_F, T_G, T_H], G: [T_G, T_H], H: [T_H], K: [T_K]}


def _project(root: Path) -> dict[str, str]:
    """A tiny tree mutmut would copy, and its inventory."""
    for rel, text in SOURCES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    for module in MODULES:
        (root / module).write_text(f"# {module}\n", encoding="utf-8")
    (root / "tests" / "conftest.py").write_text("# conftest\n", encoding="utf-8")
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "lib.py").write_text("# lib\n", encoding="utf-8")
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
    (root / "docs" / "other.md").write_text("other\n", encoding="utf-8")
    return _inventory(root)


def _inventory(root: Path) -> dict[str, str]:
    return cache.inventory(root, ["gdmutant", "tests", "docs", "scripts"])


def _reads(**modules: Any) -> dict[str, Any]:
    entries: dict[str, Any] = {m: {"reads": [], "wildcard": False, "closure": []} for m in MODULES}
    entries["tests/test_k.py"]["reads"] = ["docs/guide.md"]
    entries["tests/test_mutation_baseline_inputs.py"] = {
        "reads": ["pyproject.toml"],
        "wildcard": False,
        "closure": [],
    }
    entries.update(modules)
    return {
        "version": cache.READS_FORMAT,
        "global": [],
        "global_wildcard": False,
        "modules": entries,
        "files": {},
        "wildcard_files": [],
    }


def _cached(files: dict[str, str], reads: Any = None) -> Any:
    manifest = {
        "schema": cache.SCHEMA,
        "key": "k",
        "commit": "abc",
        "files": files,
        "reads": _reads() if reads is None else reads,
    }
    stats = {
        "tests_by_mangled_function_name": {f: list(ts) for f, ts in MAPPING.items()},
        "duration_by_test": {T_F: 0.1, T_G: 0.1, T_H: 0.1, T_K: 0.1},
        "stats_time": 1.0,
        "function_hashes": {},
        "function_dependencies": {},
        "config_fingerprint": {},
        "watched_file_hashes": {},
        "git_commit": "abc",
    }
    metas = {
        rel: {
            "exit_code_by_key": dict(codes),
            "hash_by_function_name": {},
            "durations_by_key": {},
            "estimated_durations_by_key": {},
        }
        for rel, codes in MUTANTS.items()
    }
    return cache.Cached(manifest, stats, metas)


def _plan(root: Path, reads: Any = None, change: Any = None) -> tuple[Any, dict[str, Any]]:
    """Build the fake cache, apply `change(root)`, and plan. Returns the plan and the verdicts."""
    cached = _cached(_project(root), reads)
    if change is not None:
        change(root)
    plan, trimmed = cache.build_plan(root, cached, _inventory(root))
    codes = {m: c for meta in trimmed.metas.values() for m, c in meta["exit_code_by_key"].items()}
    return plan, codes


def _write(rel: str, text: str) -> Any:
    def change(root: Path) -> None:
        (root / rel).write_text(text, encoding="utf-8")

    return change


def _reset(codes: dict[str, Any]) -> set[str]:
    return {cache.function_of(m) for m, c in codes.items() if c is None}


# --- nothing changed ------------------------------------------------------------------------------


def test_an_unchanged_tree_reuses_every_verdict_and_has_nothing_to_do(tmp_path: Path) -> None:
    plan, codes = _plan(tmp_path)
    assert (plan.mode, plan.reused, plan.reset, plan.total, plan.required) == ("warm", 5, 0, 5, 0)
    assert plan.nothing_to_do
    assert None not in codes.values()


def test_a_file_no_test_reads_changes_nothing(tmp_path: Path) -> None:
    plan, codes = _plan(tmp_path, change=_write("docs/other.md", "changed\n"))
    assert plan.nothing_to_do and plan.reset == 0


# --- A1/A2/A5: source changes reset the file and everything that imports it --------------------


def test_a_changed_callee_resets_its_callers_in_other_files(tmp_path: Path) -> None:
    # g (in b) calls f (in a); only f changes. g's verdict was judged against the old f.
    plan, codes = _plan(tmp_path, change=_write(A, SOURCES[A].replace("+ 1", "+ 2")))
    assert _reset(codes) >= {F, G, H}  # a, b imports a, c imports b
    assert codes[f"{K}__mutmut_1"] == 1  # d imports nothing that changed
    assert set(plan.reset_files) == {A, B, C}


def test_a_changed_constant_table_resets_the_file_and_its_importers(tmp_path: Path) -> None:
    plan, codes = _plan(tmp_path, change=_write(A, SOURCES[A].replace("{1: 2}", "{1: 3}")))
    assert _reset(codes) >= {F, G, H}


def test_a_changed_byte_that_moves_no_function_hash_still_resets(tmp_path: Path) -> None:
    # A comment or a `# pragma: no mutate` changes no AST hash, but can change which mutants exist.
    plan, codes = _plan(tmp_path, change=_write(D, SOURCES[D] + "# pragma: no mutate\n"))
    assert codes[f"{K}__mutmut_1"] is None
    assert D in plan.reset_files


def test_a_change_resets_every_mutant_its_tests_reach(tmp_path: Path) -> None:
    # Only c changes, and nothing imports c. But T_H reaches h, g and f, so it is touched, and every
    # mutant it reaches is judged again: their verdicts were partly T_H's.
    plan, codes = _plan(tmp_path, change=_write(C, SOURCES[C].replace("- 1", "- 2")))
    assert plan.reset_files == [C]
    assert T_H in plan.recollect
    assert _reset(codes) == {F, G, H}
    assert codes[f"{K}__mutmut_1"] == 1


def test_a_deleted_source_file_resets_whatever_still_names_it(tmp_path: Path) -> None:
    def change(root: Path) -> None:
        (root / A).unlink()

    plan, codes = _plan(tmp_path, change=change)
    assert f"{F}__mutmut_1" not in codes  # its own results are dropped
    assert G in _reset(codes)  # b still imports it


def test_a_source_file_that_does_not_parse_starts_cold(tmp_path: Path) -> None:
    with pytest.raises(cache.Unplannable):
        _plan(tmp_path, change=_write(D, "def (\n"))


# --- the import graph -----------------------------------------------------------------------------


def test_the_import_graph_follows_every_import_form(tmp_path: Path) -> None:
    files = {
        "gdmutant/__init__.py": "",
        "gdmutant/engine/__init__.py": "",
        "gdmutant/engine/x.py": "from .y import Y\nfrom . import z\n",
        "gdmutant/engine/y.py": "def f():\n    import gdmutant.engine.w\n",
        "gdmutant/engine/z.py": "from ..top import T\n",
        "gdmutant/engine/w.py": "",
        "gdmutant/top.py": "from gdmutant.engine import x\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    graph = cache.import_graph(tmp_path, files)
    init, engine = "gdmutant/__init__.py", "gdmutant/engine/__init__.py"
    assert graph["gdmutant/engine/x.py"] == {
        init,
        engine,
        "gdmutant/engine/y.py",
        "gdmutant/engine/z.py",
    }
    assert "gdmutant/engine/w.py" in graph["gdmutant/engine/y.py"]  # an import inside a function
    assert "gdmutant/top.py" in graph["gdmutant/engine/z.py"]  # `..` from inside a package
    assert "gdmutant/engine/x.py" in graph["gdmutant/top.py"]  # `from package import submodule`
    # w changes: y imports it, x imports y, z imports top which imports x, top imports x.
    assert cache.importers_closure({"gdmutant/engine/w.py"}, graph) == {
        "gdmutant/engine/w.py",
        "gdmutant/engine/y.py",
        "gdmutant/engine/x.py",
        "gdmutant/top.py",
        "gdmutant/engine/z.py",
    }
    # A package's __init__ runs before every module in it.
    assert engine in cache.importers_closure({engine}, graph)
    assert "gdmutant/engine/w.py" in cache.importers_closure({engine}, graph)


def test_the_real_package_import_graph_builds() -> None:
    sources = [p.relative_to(REPO).as_posix() for p in (REPO / "gdmutant").rglob("*.py")]
    graph = cache.import_graph(REPO, sources)
    assert "gdmutant/engine/loop.py" in cache.importers_closure(
        {"gdmutant/engine/runner.py"}, graph
    )


# --- test changes, and what tests read ------------------------------------------------------------


def test_a_changed_test_module_resets_every_mutant_its_tests_reach(tmp_path: Path) -> None:
    plan, codes = _plan(tmp_path, change=_write("tests/test_g.py", "# weakened\n"))
    assert plan.affected_modules == ["tests/test_g.py"]
    assert _reset(codes) == {F, G}
    assert T_G in plan.recollect
    assert plan.old_reach[T_G] == [F, G]


def test_a_deleted_test_module_resets_what_it_reached(tmp_path: Path) -> None:
    def change(root: Path) -> None:
        (root / "tests" / "test_k.py").unlink()

    plan, codes = _plan(tmp_path, change=change)
    assert codes[f"{K}__mutmut_1"] is None


def test_a_changed_data_file_resets_what_its_readers_reach(tmp_path: Path) -> None:
    plan, codes = _plan(tmp_path, change=_write("docs/guide.md", "changed\n"))
    assert plan.affected_modules == ["tests/test_k.py"]
    assert _reset(codes) == {K}


def test_a_test_reading_source_as_text_is_affected_by_a_source_change(tmp_path: Path) -> None:
    reads = _reads(**{"tests/test_k.py": {"reads": [D], "wildcard": False, "closure": []}})
    plan, codes = _plan(tmp_path, reads, _write(D, SOURCES[D] + "\n# comment\n"))
    assert "tests/test_k.py" in plan.affected_modules


def test_a_read_cached_inside_an_imported_helper_counts_for_every_importer(
    tmp_path: Path,
) -> None:
    # test_f filled scripts/lib.py's cache (the read was recorded against lib.py); test_k imports
    # lib and got the cached value without reading anything itself.
    reads = _reads(
        **{"tests/test_k.py": {"reads": [], "wildcard": False, "closure": ["scripts/lib.py"]}}
    )
    reads["files"]["scripts/lib.py"] = ["docs/other.md"]
    plan, codes = _plan(tmp_path, reads, _write("docs/other.md", "changed\n"))
    assert "tests/test_k.py" in plan.affected_modules
    assert codes[f"{K}__mutmut_1"] is None


def test_a_changed_helper_module_affects_every_module_that_imports_it(tmp_path: Path) -> None:
    reads = _reads(
        **{"tests/test_k.py": {"reads": [], "wildcard": False, "closure": ["scripts/lib.py"]}}
    )
    plan, codes = _plan(tmp_path, reads, _write("scripts/lib.py", "# changed\n"))
    assert plan.affected_modules == ["tests/test_k.py"]


def test_a_listed_directory_covers_a_file_added_to_it(tmp_path: Path) -> None:
    reads = _reads(**{"tests/test_f.py": {"reads": ["docs/"], "wildcard": False, "closure": []}})
    plan, codes = _plan(tmp_path, reads, _write("docs/new.md", "new\n"))
    assert "tests/test_f.py" in plan.affected_modules


def test_a_module_that_starts_a_process_reads_everything(tmp_path: Path) -> None:
    reads = _reads(**{"tests/test_f.py": {"reads": [], "wildcard": True, "closure": []}})
    plan, codes = _plan(tmp_path, reads, _write("docs/other.md", "changed\n"))
    assert plan.affected_modules == ["tests/test_f.py"]


def test_a_module_missing_from_the_record_counts_as_reading_everything(tmp_path: Path) -> None:
    reads = _reads()
    del reads["modules"]["tests/test_h.py"]
    plan, codes = _plan(tmp_path, reads, _write("docs/other.md", "changed\n"))
    assert "tests/test_h.py" in plan.affected_modules


# --- when in doubt, start cold --------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"global": ["docs/other.md"]}, id="global-read"),
        pytest.param({"global": ["docs/"]}, id="global-listing"),
        pytest.param({"global_wildcard": True}, id="global-process-or-recorder-error"),
    ],
)
def test_a_change_read_outside_any_module_starts_cold(tmp_path: Path, extra: dict) -> None:
    with pytest.raises(cache.Cold):
        _plan(tmp_path, {**_reads(), **extra}, _write("docs/other.md", "changed\n"))


def test_a_changed_test_helper_starts_cold(tmp_path: Path) -> None:
    with pytest.raises(cache.Cold, match="helper"):
        _plan(tmp_path, change=_write("tests/conftest.py", "# changed\n"))


@pytest.mark.parametrize(
    "reads",
    [
        pytest.param(None, id="missing"),
        pytest.param({"version": 1, "modules": {}, "files": {}}, id="old-format"),
        pytest.param({"version": 2, "modules": {}, "files": {}}, id="no-sentinel"),
    ],
)
def test_any_change_without_a_trusted_record_starts_cold(tmp_path: Path, reads: Any) -> None:
    files = _project(tmp_path)
    cached = _cached(files)
    cached.manifest["reads"] = reads
    (tmp_path / "docs" / "other.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(cache.Cold, match="trusted record"):
        cache.build_plan(tmp_path, cached, _inventory(tmp_path))


def _write_cache(root: Path, cached: Any) -> None:
    (root / cache.CACHE_DIR).mkdir(parents=True, exist_ok=True)
    (root / cache.CACHE_DIR / cache.MANIFEST_NAME).write_text(json.dumps(cached.manifest))
    cache.install(cached, root / cache.CACHE_DIR / cache.MUTANTS)


def test_load_cache_refuses_a_missing_a_foreign_and_a_broken_cache(tmp_path: Path) -> None:
    with pytest.raises(cache.Cold, match="no cache"):
        cache.load_cache(tmp_path / cache.CACHE_DIR, "k")
    _write_cache(tmp_path, _cached(_project(tmp_path)))
    assert cache.load_cache(tmp_path / cache.CACHE_DIR, "k").metas
    with pytest.raises(cache.Cold, match="different environment"):
        cache.load_cache(tmp_path / cache.CACHE_DIR, "other-key")
    next((tmp_path / cache.CACHE_DIR).rglob("*.meta")).write_text("{not json", encoding="utf-8")
    with pytest.raises(cache.Cold, match="unreadable"):
        cache.load_cache(tmp_path / cache.CACHE_DIR, "k")


def test_load_cache_refuses_an_older_schema(tmp_path: Path) -> None:
    cached = _cached(_project(tmp_path))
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


# --- saving and restoring, end to end ------------------------------------------------------------


def _mutmut_project(root: Path) -> None:
    _project(root)
    (root / "pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths = ["gdmutant"]\nalso_copy = ["docs", "scripts"]\n',
        encoding="utf-8",
    )
    for name in cache.KEY_FILES:
        if not (root / name).exists():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("x", encoding="utf-8")


def _staged(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("GITHUB_SHA", "f" * 40)
    _mutmut_project(root)
    cache.install(_cached({}), root / cache.MUTANTS)
    work = root / cache.WORK_DIR
    work.mkdir()
    (work / cache.READS_NAME).write_text(json.dumps(_reads()))
    assert cache.cmd_stage(root) == 0
    shutil.rmtree(root / cache.MUTANTS)  # the next run: mutmut's tree is gone, the cache is back
    return work


def test_stage_refuses_without_a_trusted_record_of_reads(tmp_path: Path) -> None:
    _mutmut_project(tmp_path)
    cache.install(_cached({}), tmp_path / cache.MUTANTS)
    assert cache.cmd_stage(tmp_path) == 1
    work = tmp_path / cache.WORK_DIR
    work.mkdir()
    (work / cache.READS_NAME).write_text("{not json")
    assert cache.cmd_stage(tmp_path) == 1


def test_stage_refuses_when_mutants_holds_no_results(tmp_path: Path) -> None:
    _mutmut_project(tmp_path)
    work = tmp_path / cache.WORK_DIR
    work.mkdir()
    (work / cache.READS_NAME).write_text(json.dumps(_reads()))
    assert cache.cmd_stage(tmp_path) == 1


def test_a_staged_cache_restores_warm_and_a_key_change_restores_cold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = _staged(tmp_path, monkeypatch)
    assert cache.cmd_cache_commit(tmp_path) == 0
    assert cache.cmd_prepare(tmp_path, expect=False) == 0
    plan = cache.Plan.load(work)
    assert plan.mode == "warm", plan.reason
    assert plan.reused == 5 and plan.nothing_to_do
    assert (tmp_path / cache.MUTANTS / cache.STATS_NAME).is_file()
    shutil.rmtree(tmp_path / cache.MUTANTS)
    (tmp_path / "uv.lock").write_text("bumped", encoding="utf-8")
    assert cache.cmd_prepare(tmp_path, expect=False) == 0
    plan = cache.Plan.load(work)
    assert plan.mode == "cold" and "environment" in plan.reason
    assert not (tmp_path / cache.MUTANTS).exists()


def test_a_crash_while_planning_starts_cold_instead_of_blocking_every_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = _staged(tmp_path, monkeypatch)

    def broken(*_: Any) -> Any:
        raise RuntimeError("a restored cache this script did not expect")

    monkeypatch.setattr(cache, "build_plan", broken)
    assert cache.cmd_prepare(tmp_path, expect=False) == 0
    plan = cache.Plan.load(work)
    assert plan.mode == "cold" and "planning failed" in plan.reason
    assert not (tmp_path / cache.MUTANTS).exists()


def test_the_cache_commit_is_empty_without_a_cache(tmp_path: Path, capsys: Any) -> None:
    assert cache.cmd_cache_commit(tmp_path) == 0
    assert capsys.readouterr().out.strip() == ""


def test_the_real_tree_inventory_covers_what_mutmut_copies() -> None:
    entries = cache.copied_paths(REPO)
    assert {"gdmutant", "tests", "docs", "corpus", "pyproject.toml"} <= set(entries)


# --- reconcile: tests that started or stopped reaching a function --------------------------------


def test_moved_functions_are_the_ones_a_watched_test_gained_or_lost(tmp_path: Path) -> None:
    plan, _ = _plan(tmp_path, change=_write("tests/test_k.py", "# changed\n"))  # T_K watched
    stats = {"tests_by_mangled_function_name": {F: [T_F, T_K], K: []}}
    assert cache.moved_functions(plan, stats) == {F, K}


def test_reconcile_resets_only_reused_mutants_whose_tests_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _project(tmp_path)
    cached = _cached(files)
    (tmp_path / "tests" / "test_k.py").write_text("# changed\n", encoding="utf-8")
    plan, trimmed = cache.build_plan(tmp_path, cached, _inventory(tmp_path))
    plan.save(tmp_path / cache.WORK_DIR)
    cache.install(trimmed, tmp_path / cache.MUTANTS)
    # After the first pass, T_K turns out to reach f too. f's verdicts were reused, so they move.
    # A new mutant of f (tested in the first pass, not reused) must not be re-run.
    stats = {"tests_by_mangled_function_name": {F: [T_F, T_G, T_H, T_K], K: [T_K]}}
    (tmp_path / cache.MUTANTS / cache.STATS_NAME).write_text(json.dumps(stats))
    meta_path = tmp_path / cache.MUTANTS / (A + ".meta")
    meta = json.loads(meta_path.read_text())
    meta["exit_code_by_key"][f"{F}__mutmut_3"] = 1
    meta_path.write_text(json.dumps(meta))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert cache.cmd_reconcile(tmp_path) == 0
    rerun = (tmp_path / cache.WORK_DIR / cache.RERUN_NAME).read_text().split()
    assert sorted(rerun) == [f"{F}__mutmut_1", f"{F}__mutmut_2"]


def test_reconcile_on_a_cold_run_reruns_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.Plan(mode="cold", reason="no cache").save(tmp_path / cache.WORK_DIR)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert cache.cmd_reconcile(tmp_path) == 0
    assert (tmp_path / cache.WORK_DIR / cache.RERUN_NAME).read_text() == ""


# --- the logs and the results ---------------------------------------------------------------------

FROWN = "\U0001f641"


def _progress(done: int, total: int, survived: int) -> str:
    counters = f"\U0001f389 1 \U0001fae5 0  ⏰ 0  \U0001f914 0  {FROWN} {survived}"
    return f"\r⠋ {done}/{total}  {counters}  \U0001f507 0"


def _log(first: int, last: int, total: int = 100) -> str:
    return (
        "    done\nRunning mutation testing\n"
        + _progress(first, total, 10)
        + _progress(last, total, 12)
        + "\n\n2.50 mutations/second\n"
    )


def test_a_complete_log_passes_and_counts_only_what_this_run_tested() -> None:
    assert cache.run_problem(_log(90, 100)) is None
    assert cache.retested(_log(90, 100)) == 10  # it started with 90 verdicts in place


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("failed to collect stats. runner returned 1\n", "baseline", id="stats"),
        pytest.param("Running clean tests\nFailed to run clean test\n", "baseline", id="clean"),
        pytest.param("", "baseline", id="empty"),
        pytest.param("Running mutation testing\n" + _progress(5, 100, 0), "finish", id="cut"),
    ],
)
def test_a_run_that_never_tested_or_never_finished_fails(text: str, reason: str) -> None:
    problem = cache.run_problem(text)
    assert problem is not None and reason in problem


def _codes(n: int, missing: int = 0) -> dict[str, int | None]:
    codes: dict[str, int | None] = {f"m.x_f__mutmut_{i}": 1 for i in range(n)}
    for i in range(missing):
        codes[f"m.x_f__mutmut_{i}"] = None
    return codes


def test_check_results_fails_a_run_that_left_a_mutant_without_a_verdict() -> None:
    plan = cache.Plan(mode="cold")
    assert cache.check_results(plan, _log(0, 100), _codes(100)) == []
    assert "no verdict" in cache.check_results(plan, _log(0, 100), _codes(100, missing=1))[0]
    assert cache.check_results(plan, _log(0, 0), {}) != []


def test_check_results_fails_a_warm_run_that_tested_less_than_the_plan_required() -> None:
    plan = cache.Plan(mode="warm", total=100, required=10)
    assert cache.check_results(plan, _log(90, 100), _codes(100)) == []
    problems = cache.check_results(plan, _log(95, 100), _codes(100))
    assert any("tested 5" in p for p in problems)


def test_check_results_fails_a_warm_run_that_silently_retested_everything() -> None:
    plan = cache.Plan(mode="warm", total=100, required=10)
    problems = cache.check_results(plan, _log(0, 100), _codes(100))
    assert any("cache missed" in p for p in problems)
    # New mutants (a new function) are allowed on top of what the plan required.
    assert cache.check_results(plan, _log(90, 105, 105), _codes(105)) == []


def test_check_results_ignores_the_plan_on_a_reference_sweep() -> None:
    plan = cache.Plan(mode="warm", total=100, required=0, expect=True)
    assert cache.check_results(plan, _log(0, 100), _codes(100)) == []


def test_check_run_fails_without_logs_and_on_any_bad_log(tmp_path: Path) -> None:
    assert cache.cmd_check_run(tmp_path, []) == 1
    cache.Plan(mode="cold").save(tmp_path / cache.WORK_DIR)
    cache.install(_cached({}), tmp_path / cache.MUTANTS)
    good, bad = tmp_path / "good.log", tmp_path / "bad.log"
    good.write_text(_log(0, 5, 5), encoding="utf-8")
    bad.write_text("Failed to run clean test\n", encoding="utf-8")
    assert cache.cmd_check_run(tmp_path, [str(good)]) == 0
    assert cache.cmd_check_run(tmp_path, [str(good), str(bad)]) == 1


def test_check_run_says_when_the_flat_stretch_check_could_not_fire(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache.Plan(mode="cold").save(tmp_path / cache.WORK_DIR)
    cache.install(_cached({}), tmp_path / cache.MUTANTS)
    log = tmp_path / "run.log"
    log.write_text(_log(0, 5, 5), encoding="utf-8")
    cache.cmd_check_run(tmp_path, [str(log)])
    assert "could not fire" in capsys.readouterr().out


def test_the_summary_reports_the_retested_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    cache.Plan(mode="warm", restored_from="abcdef", reused=90, total=100).save(
        tmp_path / cache.WORK_DIR
    )
    log = tmp_path / "mutmut-run.log"
    log.write_text(_log(90, 100), encoding="utf-8")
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


def _reference(root: Path, expected: dict[str, int], fresh: dict[str, int]) -> Path:
    work = root / cache.WORK_DIR
    cache.Plan(mode="cold", reason="no cache was restored", expect=True).save(work)
    cached = _cached({})
    for meta in cached.metas.values():
        for mutant in list(meta["exit_code_by_key"]):
            meta["exit_code_by_key"][mutant] = fresh.get(mutant, 1)
    cache.install(cached, root / cache.MUTANTS)
    (work / cache.EXPECTED_NAME).write_text(json.dumps(expected))
    return work


def _outputs(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines() if path.exists() else []
    return dict(line.split("=", 1) for line in lines)


def _run_compare(root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    out = root / "out.txt"
    out.unlink(missing_ok=True)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert cache.cmd_compare(root, final=False) == 0
    assert cache.cmd_compare(root, final=True) == 0  # never fails itself; see the workflow
    return _outputs(out)


def test_the_reference_check_fails_on_a_confirmed_disagreement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    killed = {m: 1 for codes in MUTANTS.values() for m in codes}
    _reference(tmp_path, killed, {f"{F}__mutmut_1": 0})
    outputs = _run_compare(tmp_path, monkeypatch)
    assert outputs["disagree"] == "1"
    assert "disagree" in outputs["failed"]
    assert "would have reused **5**" in capsys.readouterr().out


def test_the_reference_check_drops_a_disagreement_the_recheck_did_not_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed = {m: 1 for codes in MUTANTS.values() for m in codes}
    work = _reference(tmp_path, killed, {f"{F}__mutmut_1": 0})
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out.txt"))
    assert cache.cmd_compare(tmp_path, final=False) == 0
    # The recheck re-ran it and got "killed" this time: a flake in the fresh sweep.
    meta_path = tmp_path / cache.MUTANTS / (A + ".meta")
    meta = json.loads(meta_path.read_text())
    meta["exit_code_by_key"][f"{F}__mutmut_1"] = 1
    meta_path.write_text(json.dumps(meta))
    assert cache.cmd_compare(tmp_path, final=True) == 0
    assert _outputs(tmp_path / "out.txt")["failed"] == ""
    assert work.exists()


def test_the_reference_check_fails_when_it_compared_too_little(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = {f"gone.x_q__mutmut_{i}": 1 for i in range(10)}  # none of these exist any more
    _reference(tmp_path, expected, {})
    assert "too little" in _run_compare(tmp_path, monkeypatch)["failed"]


def test_the_reference_check_passes_empty_only_with_no_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _reference(tmp_path, {}, {})
    assert _run_compare(tmp_path, monkeypatch)["failed"] == ""
    assert "would have reused **0**" in capsys.readouterr().out


# --- pins on the mutmut internals this script relies on ------------------------------------------


def test_mutmut_is_the_version_this_script_was_written_against() -> None:
    from importlib.metadata import version

    assert version("mutmut") == "3.8.1"  # a bump changes the cache key; re-read these pins then


def test_mutmut_meta_and_stats_files_have_the_layout_read_here() -> None:
    from mutmut import stats
    from mutmut.mutation import data

    save = inspect.getsource(data.SourceFileMutationData.save)
    load = inspect.getsource(data.SourceFileMutationData.load)
    for key in ("exit_code_by_key", "hash_by_function_name", "durations_by_key"):
        assert key in save and key in load
    assert 'Path("mutants") / (str(path) + ".meta")' in inspect.getsource(data)
    save_stats = inspect.getsource(stats.save_stats)
    for key in ("tests_by_mangled_function_name", "duration_by_test", "mutants/mutmut-stats.json"):
        assert key in save_stats


def _mutmut_source(module: str) -> str:
    # Read, not imported: mutmut.__main__ and its workers need os.fork and `resource`, which
    # Windows lacks, and this suite runs on Windows too.
    spec = importlib.util.find_spec(module)
    assert spec and spec.origin
    return Path(spec.origin).read_text(encoding="utf-8")


def test_mutmut_prints_the_log_lines_and_sets_the_phases_read_here() -> None:
    from mutmut import stats

    source = _mutmut_source("mutmut.__main__")
    for text in (
        cache._STARTED,
        "mutations/second",
        "failed to collect stats",
        "Failed to run clean test",
        'set_mutant_under_test("stats")',
        'set_mutant_under_test("list_all_tests")',
        'set_mutant_under_test("")',
        # A named mutant is re-tested even with a verdict (the second pass and the recheck).
        "if not mutant_names and result is not None:",
        # A test it has never seen gets its stats collected: forgetting a test's stats relies on it.
        "new_tests = all_tests_result.new_tests()",
    ):
        assert text in source, text
    printer = inspect.getsource(stats.print_stats)
    assert "{(s.total - s.not_checked)}/{s.total}" in printer and FROWN in printer


def test_mutmut_exit_codes_mean_what_the_reference_check_groups_them_as() -> None:
    from mutmut.stats import status_by_exit_code

    assert {status_by_exit_code[c] for c in cache.DETECTED} == {"killed", "timeout"}
    assert {status_by_exit_code[c] for c in cache.SURVIVED} == {"survived"}
    assert {status_by_exit_code[c] for c in cache.NO_TESTS} == {"no tests"}


def test_mutmut_runs_the_clean_tests_in_process_under_fork_isolation() -> None:
    # The read recorder only sees the clean run if it happens in the process that installed it.
    from mutmut.configuration import ProcessIsolation, _load_config

    assert "process_isolation" not in (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert callable(_load_config)
    assert ProcessIsolation.FORK.value == "fork"
    isolation = _mutmut_source("mutmut.workers.isolation")
    fork = isolation[isolation.index("class ForkRunner") :]
    clean = fork[fork.index("def run_clean_tests") :].split("def ", 2)[1]
    assert "self.test_runner.run_tests" in clean


def test_mutmut_helpers_used_here_behave_as_assumed() -> None:
    from mutmut.mutation.file_mutation import compute_function_hashes
    from mutmut.utils.format_utils import get_module_from_key, get_mutant_name

    assert set(compute_function_hashes(SOURCES[A])) == {"x_f"}
    assert get_mutant_name(Path(A), "x_f") == F
    assert get_mutant_name(Path("gdmutant/__init__.py"), "x_f") == "gdmutant.x_f"
    assert get_module_from_key("gdmutant.a.xǁCǁm") == "gdmutant.a"
    assert cache.module_name("gdmutant/__init__.py") == "gdmutant"
    assert cache.mutant_module(f"{F}__mutmut_1") == cache.module_name(A)


# --- the workflow wiring -------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    return yaml.safe_load((REPO / ".github" / "workflows" / "mutation.yml").read_text("utf-8"))


def _steps() -> list[dict[str, Any]]:
    return _workflow()["jobs"]["mutation"]["steps"]


def _step(step_id: str) -> dict[str, Any]:
    return next(s for s in _steps() if s.get("id") == step_id)


def test_every_step_has_an_id() -> None:
    named = [s for s in _steps() if "name" in s]
    assert all("id" in s for s in named), [s["name"] for s in named if "id" not in s]


def test_the_cache_is_saved_only_after_every_check_and_before_the_reference_verdict() -> None:
    ids = [s.get("id") for s in _steps()]
    save = ids.index("save")
    for check in ("mutmut", "progress", "reconcile", "checkrun", "summary", "compare", "stage"):
        assert ids.index(check) < save, check
    assert ids.index("reference_verdict") > save
    assert _step("save")["if"].startswith("success()")
    assert _step("stage")["if"].startswith("success()")
    assert "nothing" in _step("save")["if"]


def test_the_reference_check_itself_never_fails_before_the_save() -> None:
    assert "compare --first" in _step("compare_first")["run"]
    assert "compare --final" in _step("compare")["run"]
    assert "failed" in _step("reference_verdict")["if"]


def test_the_workflow_records_reads_on_the_first_pass_only() -> None:
    assert "GDMUTANT_RECORD_READS" in _step("mutmut")["env"]
    for later in ("reconcile", "recheck"):
        assert "GDMUTANT_RECORD_READS" not in _step(later).get("env", {})


def test_the_sweep_is_skipped_when_the_plan_has_nothing_to_do() -> None:
    for step_id in ("mutmut", "progress", "reconcile", "checkrun"):
        assert "steps.prepare.outputs.nothing != 'true'" in _step(step_id)["if"], step_id


def test_the_score_diff_starts_from_the_restored_cache() -> None:
    ids = [s.get("id") for s in _steps()]
    assert ids.index("restore") < ids.index("cachecommit") < ids.index("scope")
    assert "CACHE_COMMIT" in _step("scope")["env"]


def test_the_workflow_never_caches_the_mutants_tree_itself() -> None:
    for step_id in ("restore", "save"):
        assert _step(step_id)["with"]["path"] == str(cache.CACHE_DIR)


def test_the_uploaded_results_include_the_hidden_work_dir_even_on_failure() -> None:
    upload = _step("upload")
    assert upload["if"].startswith("always()")
    assert upload["with"]["include-hidden-files"] is True
    assert str(cache.WORK_DIR) in upload["with"]["path"]


def test_the_reference_sweep_has_its_own_uncancelled_concurrency_group() -> None:
    workflow = _workflow()
    concurrency = workflow["concurrency"]
    assert "schedule" in concurrency["group"] and "reference" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "schedule" in workflow[True]


def test_a_read_through_a_tests_helper_counts_for_every_module(tmp_path: Path) -> None:
    # conftest's fixtures and helpers serve modules that never import them.
    reads = _reads()
    reads["files"]["tests/conftest.py"] = ["docs/other.md"]
    plan, _ = _plan(tmp_path, reads, _write("docs/other.md", "changed\n"))
    assert set(MODULES) <= set(plan.affected_modules)


def test_a_process_started_inside_imported_code_makes_its_importers_wildcards(
    tmp_path: Path,
) -> None:
    entry = {"reads": [], "wildcard": False, "closure": ["scripts/lib.py"]}
    reads = _reads(**{"tests/test_k.py": entry})
    reads["wildcard_files"] = ["scripts/lib.py"]
    plan, _ = _plan(tmp_path, reads, _write("docs/other.md", "changed\n"))
    assert plan.affected_modules == ["tests/test_k.py"]
