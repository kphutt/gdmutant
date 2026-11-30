#!/usr/bin/env python3
"""Keep mutmut's verdicts between mutation sweeps, and drop every one that may be stale (GM-53).

A full sweep re-tests about 9,000 mutants and takes over 90 minutes, even when a push changed one
function. A CI run starts without mutmut's `mutants/` folder, so `.github/workflows/mutation.yml`
saves mutmut's results with actions/cache, and this script decides which of them a new run may
reuse. A wrong reuse is the failure that matters: a "killed" verdict that a change no longer
earns, reported as a score nobody re-checks. So the rules below are deliberately coarse. They give
up re-use wherever a finer rule would need an argument about what Python code can do.

What mutmut 3.8.1 does on its own, read from its source: it re-tests a mutant whose own function's
AST hash changed, resets results when its pytest arguments or timeouts change, and collects stats
for tests it has never seen. It does not notice an edited test, a changed file a test reads, a
changed callee, a changed module constant, a deleted test, or a test that now reaches different
functions. So, on top of that:

- **Any change to a `gdmutant/` file** (a byte of it, not just a function hash) resets every mutant
  in that file and in every `gdmutant/` file that imports it, directly or not (a static import
  graph). A test that reaches any function in those files is touched as well, below.
- **A touched test**: one in a changed or deleted test module, one in a module that reads a changed
  file, or one that reaches a function in a reset file. Every mutant any touched test reaches is
  reset, and mutmut collects the touched tests' stats again. Which files a module reads, and which
  code it depends on, comes from `tests/read_recorder.py`, which records it while mutmut runs the
  unmutated suite. A module that starts a subprocess counts as reading everything.
- **A test that now reaches different code**: after the first pass, `reconcile` compares the fresh
  stats with the old ones and names every reused mutant whose set of reaching tests moved, for a
  second, short pass.
- **Everything else starts cold**: a change to Python, mutmut, the lockfile, `pyproject.toml`, the
  workflow or this script (they are the cache key); a change to a helper under `tests/`; a changed
  file that some code read outside any one test module; a missing, unreadable or untrusted record;
  and any error while planning.

The daily reference sweep runs with no cache and checks the verdicts a cached run would have
reused against its own fresh ones. A disagreement that survives one re-run fails that sweep, and its
fresh results replace the cache either way.

Subcommands, in the order the workflow runs them:

    key                   print the cache key's environment part
    cache-commit          print the commit the restored cache was built at (empty if none)
    prepare [--expect]    turn the restored cache into mutants/ (or, with --expect, only list what
                          a cached run would reuse, for compare)
    reconcile             after the first pass: reset the reused mutants whose tests moved
    check-run LOG...      fail unless the run got through its baseline, finished, and left every
                          mutant with a verdict, and tested what the plan said it had to
    summary LOG...        the job summary's cache section (how many mutants were re-tested)
    compare --first|--final   the reference sweep's check against the expected verdicts
    stage                 copy this run's results and records into the cache directory
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any

#: Bumped whenever this script changes what it stores or how it reads it.
SCHEMA = 2

#: What actions/cache saves and restores. Never `mutants/` itself: a restored copy of a deleted
#: test file would still run there, so the tree is always rebuilt and only results come back.
CACHE_DIR = Path(".mutmut-cache")
#: This run's own records: the plan, the reads, the expected verdicts. Uploaded, never cached.
WORK_DIR = Path(".mutmut-work")
MUTANTS = Path("mutants")
STATS_NAME = "mutmut-stats.json"
MANIFEST_NAME = "manifest.json"
READS_NAME = "reads.json"
PLAN_NAME = "plan.json"
EXPECTED_NAME = "expected.json"
RERUN_NAME = "rerun.txt"
DISAGREE_NAME = "disagree.json"

#: The package mutmut mutates (`[tool.mutmut] source_paths`).
SOURCE_DIR = "gdmutant"

#: Files whose change must start cold. They go into the cache key.
KEY_FILES = (
    "uv.lock",
    "pyproject.toml",
    ".python-version",
    ".github/workflows/mutation.yml",
    "scripts/mutmut_cache.py",
)

#: A record of the suite's reads is only trusted when it holds this read: the module that checks
#: mutmut's copy list reads `pyproject.toml`. A recorder that stopped working records nothing, and
#: nothing recorded would otherwise mean "no test reads anything", the most dangerous answer.
READS_SENTINEL = ("tests/test_mutation_baseline_inputs.py", "pyproject.toml")
READS_FORMAT = 3

#: scripts/check_mutmut_progress.py's limit. A run that re-tests fewer mutants than this cannot
#: produce a flat stretch that long, so that check cannot fire on it.
FLAT_STRETCH_LIMIT = 640

#: The reference check fails when it could compare less than this share of what it expected.
MIN_COMPARED_SHARE = 0.5

# mutmut's exit codes, grouped the way the reference check compares them (mutmut's stats.py).
DETECTED = frozenset({1, 3, 36, -24, 24, 152, 255})  # killed or timed out
SURVIVED = frozenset({0})
NO_TESTS = frozenset({5, 33})


def outcome_class(code: int | None) -> str | None:
    """`detected`, `survived` or `no tests`, or None for a verdict too noisy to compare."""
    if code in DETECTED:
        return "detected"
    if code in SURVIVED:
        return "survived"
    if code in NO_TESTS:
        return "no tests"
    return None


# --- hashing and the tree ------------------------------------------------------------------------


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def environment_key(root: Path) -> str:
    """Everything that makes a cached verdict worthless when it changes."""
    parts = [
        f"schema={SCHEMA}",
        f"python={sys.version}",
        f"machine={platform.machine()}",
        f"mutmut={version('mutmut')}",
    ]
    for name in KEY_FILES:
        path = root / name
        digest = sha256(path.read_bytes()) if path.is_file() else "absent"
        parts.append(f"{name}={digest}")
    return sha256("\n".join(parts).encode())[:24]


def copied_paths(root: Path) -> list[str]:
    """The top-level entries mutmut copies into `mutants/`, asked of mutmut itself."""
    from mutmut.configuration import _load_config

    previous = Path.cwd()
    os.chdir(root)
    try:
        config = _load_config()
    finally:
        os.chdir(previous)
    entries = {Path(p).as_posix().rstrip("/") for p in config.also_copy + config.source_paths}
    return sorted(entries)


def _walk(root: Path, entry: str) -> Iterator[Path]:
    path = root / entry
    if path.is_file():
        yield path
    elif path.is_dir():
        for child in sorted(path.rglob("*")):
            if child.is_file() and "__pycache__" not in child.parts and child.suffix != ".pyc":
                yield child


def inventory(root: Path, entries: Iterable[str]) -> dict[str, str]:
    """Content hash of every file mutmut puts in `mutants/`, keyed by posix path."""
    files: dict[str, str] = {}
    for entry in entries:
        for path in _walk(root, entry):
            files[path.relative_to(root).as_posix()] = sha256(path.read_bytes())
    return files


def is_source(rel: str) -> bool:
    return rel.startswith(SOURCE_DIR + "/") and rel.endswith(".py")


def is_test_module(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return rel.startswith("tests/") and name.startswith("test_") and name.endswith(".py")


def is_test_helper(rel: str) -> bool:
    """Code under `tests/` that is not a test module: conftest and what it imports."""
    return rel.startswith("tests/") and rel.endswith(".py") and not is_test_module(rel)


def module_name(rel: str) -> str:
    """`gdmutant/engine/loop.py` -> `gdmutant.engine.loop`; a package's `__init__.py` is the
    package."""
    parts = rel.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def mutant_module(mutant_or_function: str) -> str:
    """The module of a mutmut key such as `gdmutant.engine.loop.x_run__mutmut_3`."""
    from mutmut.utils.format_utils import get_module_from_key

    return get_module_from_key(function_of(mutant_or_function))


def function_of(mutant: str) -> str:
    """`gdmutant.engine.loop.x_run__mutmut_3` -> `gdmutant.engine.loop.x_run`."""
    return mutant.partition("__mutmut_")[0]


# --- the import graph ----------------------------------------------------------------------------


class Unplannable(Exception):
    """Something the planner cannot judge; the message says what."""


def import_graph(root: Path, sources: Iterable[str]) -> dict[str, set[str]]:
    """Each source file -> the source files it imports, read statically from its AST.

    Every form counts, at any depth (inside a function, under `if TYPE_CHECKING`): `import a.b`
    depends on `a.b` and its parent packages, `from a import b` on `a` and on the submodule `a.b`
    when there is one, and relative imports resolve against the file's own package. Every file also
    depends on its own parent packages, whose `__init__` runs first.
    """
    files = sorted(sources)
    by_module = {module_name(rel): rel for rel in files}
    graph: dict[str, set[str]] = {}

    def with_parents(name: str) -> set[str]:
        parts = name.split(".")
        return {".".join(parts[:i]) for i in range(1, len(parts) + 1)}

    for rel in files:
        text = (root / rel).read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            raise Unplannable(f"{rel} does not parse, so its imports are unknown") from exc
        own = module_name(rel)
        package = own if rel.endswith("__init__.py") else own.rpartition(".")[0]
        wanted = with_parents(package) if package else set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    wanted |= with_parents(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base_parts = package.split(".") if package else []
                    if node.level > 1:
                        base_parts = base_parts[: len(base_parts) - (node.level - 1)]
                    base = ".".join(base_parts + ([node.module] if node.module else []))
                else:
                    base = node.module or ""
                if base:
                    wanted |= with_parents(base)
                for alias in node.names:
                    wanted.add(f"{base}.{alias.name}" if base else alias.name)
        graph[rel] = {by_module[name] for name in wanted if name in by_module} - {rel}
    return graph


def importers_closure(start: Iterable[str], graph: dict[str, set[str]]) -> set[str]:
    """`start` plus every file that imports one of them, directly or through others."""
    reverse: dict[str, set[str]] = {}
    for rel, deps in graph.items():
        for dep in deps:
            reverse.setdefault(dep, set()).add(rel)
    seen = set(start)
    todo = list(seen)
    while todo:
        for importer in reverse.get(todo.pop(), ()):
            if importer not in seen:
                seen.add(importer)
                todo.append(importer)
    return seen


def deleted_module_importers(
    deleted: Iterable[str], root: Path, graph: dict[str, set[str]]
) -> set[str]:
    """Current files that still name a deleted module in an import (they are broken or changed)."""
    names = {module_name(rel) for rel in deleted}
    hits = set()
    for rel in graph:
        text = (root / rel).read_text(encoding="utf-8")
        if any(name in text or name.rpartition(".")[2] in text for name in names):
            hits.add(rel)
    return hits


# --- reading the cache ---------------------------------------------------------------------------


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class Cached:
    manifest: dict[str, Any]
    stats: dict[str, Any]
    metas: dict[str, dict[str, Any]]  # source path -> meta contents


class Cold(Exception):
    """The cache cannot be used; the message says why."""


def load_cache(cache_dir: Path, key: str) -> Cached:
    manifest_path = cache_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise Cold("no cache was restored")
    try:
        manifest = _load_json(manifest_path)
        if manifest.get("schema") != SCHEMA:
            raise Cold(f"the cache was written by schema {manifest.get('schema')}, not {SCHEMA}")
        if manifest.get("key") != key:
            raise Cold("the cache was built in a different environment (key mismatch)")
        stats = _load_json(cache_dir / MUTANTS / STATS_NAME)
        metas = {}
        for meta in sorted((cache_dir / MUTANTS).rglob("*.meta")):
            rel = meta.relative_to(cache_dir / MUTANTS).as_posix().removesuffix(".meta")
            metas[rel] = _load_json(meta)
    except (OSError, ValueError) as exc:
        raise Cold(f"the cache is unreadable ({exc})") from exc
    if not metas:
        raise Cold("the cache holds no mutant results")
    return Cached(manifest, stats, metas)


def reads_are_trusted(reads: Any) -> bool:
    if not isinstance(reads, dict) or reads.get("version") != READS_FORMAT:
        return False
    if not isinstance(reads.get("modules"), dict) or not isinstance(reads.get("files"), dict):
        return False
    module, path = READS_SENTINEL
    return path in reads["modules"].get(module, {}).get("reads", [])


def path_matches(changed: str, read: str) -> bool:
    """Whether a recorded read covers a changed path. A read ending in `/` (a listed directory)
    covers everything under it, and `""` is the root."""
    if read == "":
        return True
    if read.endswith("/"):
        return changed.startswith(read)
    return changed == read


def module_footprint(module: str, reads: dict[str, Any]) -> tuple[set[str], set[str], bool]:
    """(what a test module reads, the code files it depends on, whether it reads everything).

    A read is recorded against every code file on the stack when it happens, so a cache inside an
    imported helper that only its first caller fills still counts for every module that imports it.
    The helpers under `tests/` (conftest and what it imports) serve every module, imported or not,
    so their reads count for every module too. A process started inside imported code makes every
    module that imports it read everything.
    """
    entry = reads["modules"][module]
    closure = set(entry.get("closure", ())) | {module}
    helpers = {code for code in reads["files"] if is_test_helper(code)}
    footprint = set(entry["reads"])
    for code in closure | helpers:
        footprint |= set(reads["files"].get(code, ()))
    wildcard = bool(entry.get("wildcard")) or bool(closure & set(reads.get("wildcard_files", ())))
    return footprint, closure, wildcard


def affected_by_data(
    changed: Iterable[str], reads: dict[str, Any], present_modules: set[str]
) -> set[str]:
    """Test modules whose verdicts a changed file can move. Raises Cold when the file was read
    outside any one module, so every test may depend on it."""
    if reads.get("global_wildcard"):
        why = "; ".join(reads.get("global_reasons", [])[:3]) or "no reason recorded"
        raise Cold(f"the record says some code read unknowably outside any one test module ({why})")
    footprints = {m: module_footprint(m, reads) for m in reads["modules"]}
    hit: set[str] = set()
    changed = list(changed)
    for path in changed:
        if any(path_matches(path, r) for r in reads["global"]):
            raise Cold(f"{path} changed and is read outside any one test module")
        for module, (footprint, closure, wildcard) in footprints.items():
            if wildcard or path in closure or any(path_matches(path, r) for r in footprint):
                hit.add(module)
    if changed:
        # A module the record does not know about (new, renamed, or missed) reads everything.
        hit |= present_modules - set(reads["modules"])
    return hit


# --- the plan ------------------------------------------------------------------------------------


@dataclass
class Plan:
    mode: str = "cold"
    reason: str = ""
    expect: bool = False  # the reference sweep: the plan is only what a cached run would do
    restored_from: str | None = None
    nothing_to_do: bool = False
    changed: list[str] = field(default_factory=list)
    affected_modules: list[str] = field(default_factory=list)
    reset_files: list[str] = field(default_factory=list)
    reset: int = 0
    reused: int = 0
    total: int = 0
    required: int = 0  # mutants left without a verdict, which the run must test
    # Kept for reconcile.
    recollect: list[str] = field(default_factory=list)
    old_reach: dict[str, list[str]] = field(default_factory=dict)
    old_tests: list[str] = field(default_factory=list)
    reused_keys: list[str] = field(default_factory=list)

    def save(self, work_dir: Path) -> None:
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / PLAN_NAME).write_text(json.dumps(self.__dict__, indent=1), encoding="utf-8")

    @classmethod
    def load(cls, work_dir: Path) -> Plan:
        return cls(**_load_json(work_dir / PLAN_NAME))


def build_plan(root: Path, cached: Cached, current: dict[str, str]) -> tuple[Plan, Cached]:
    """Work out what a run may reuse from `cached`. Returns the plan and the trimmed results."""
    manifest = cached.manifest
    old_files: dict[str, str] = manifest["files"]
    every = old_files.keys() | current.keys()
    changed = sorted(p for p in every if old_files.get(p) != current.get(p))
    plan = Plan(mode="warm", restored_from=manifest.get("commit"), changed=changed)

    helpers = [p for p in changed if is_test_helper(p)]
    if helpers:
        raise Cold(f"test helper code changed ({', '.join(helpers)}), which every test may use")

    present_modules = {p for p in current if is_test_module(p)}
    affected: set[str] = set()
    if changed:
        reads = manifest.get("reads")
        if not reads_are_trusted(reads):
            raise Cold("files changed and there is no trusted record of what the tests read")
        # Every changed path, `gdmutant/` source included: a test can read source as text.
        affected = affected_by_data(changed, reads, present_modules)
    affected |= {p for p in changed if is_test_module(p)}

    # Any changed source file, and everything that imports it, is reset whole.
    sources = sorted(p for p in current if is_source(p))
    graph = import_graph(root, sources)
    dirty = {p for p in changed if is_source(p)}
    deleted = {p for p in dirty if p not in current}
    reset_files = importers_closure(dirty & set(sources), graph)
    reset_files |= importers_closure(deleted_module_importers(deleted, root, graph), graph)
    reset_files |= deleted
    reset_modules = {module_name(p) for p in reset_files}

    mapping: dict[str, list[str]] = cached.stats["tests_by_mangled_function_name"]
    old_tests = set(cached.stats["duration_by_test"]) | {t for ts in mapping.values() for t in ts}
    recollect = {t for t in old_tests if t.split("::")[0] in affected}
    for function, tests in mapping.items():
        if mutant_module(function) in reset_modules:
            recollect |= set(tests)

    # Results for a source file that no longer exists would never be read again; drop them.
    cached.metas = {rel: meta for rel, meta in cached.metas.items() if rel in current}
    reused_keys: list[str] = []
    for rel, meta in cached.metas.items():
        whole = rel in reset_files
        codes = meta["exit_code_by_key"]
        for mutant, code in codes.items():
            plan.total += 1
            touched = recollect.intersection(mapping.get(function_of(mutant), ()))
            if code is not None and (whole or touched):
                codes[mutant] = None
                plan.reset += 1
            if codes[mutant] is None:
                plan.required += 1
            else:
                reused_keys.append(mutant)
    plan.reused = len(reused_keys)

    plan.old_reach = {
        t: sorted(f for f, ts in mapping.items() if t in ts) for t in sorted(recollect)
    }
    # Forgetting a test's stats makes mutmut treat it as new and collect them again.
    cached.stats["duration_by_test"] = {
        t: d for t, d in cached.stats["duration_by_test"].items() if t not in recollect
    }
    cached.stats["tests_by_mangled_function_name"] = {
        f: [t for t in ts if t not in recollect] for f, ts in mapping.items()
    }
    plan.affected_modules = sorted(affected)
    plan.reset_files = sorted(reset_files)
    plan.recollect = sorted(recollect)
    plan.old_tests = sorted(old_tests)
    plan.reused_keys = sorted(reused_keys)
    plan.nothing_to_do = not (affected or reset_files or recollect or plan.required)
    return plan, cached


def install(cached: Cached, mutants: Path) -> None:
    """Put the trimmed results where mutmut looks for them. mutmut rebuilds the rest."""
    if mutants.exists():
        shutil.rmtree(mutants)
    mutants.mkdir(parents=True)
    (mutants / STATS_NAME).write_text(json.dumps(cached.stats, indent=1), encoding="utf-8")
    for rel, meta in cached.metas.items():
        path = mutants / (rel + ".meta")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta, indent=1), encoding="utf-8")


def expected_verdicts(plan: Plan, cached: Cached) -> dict[str, int]:
    """The verdicts a cached run would have reused without testing again."""
    return {
        mutant: code
        for meta in cached.metas.values()
        for mutant, code in meta["exit_code_by_key"].items()
        if code is not None
    }


def cmd_prepare(root: Path, expect: bool) -> int:
    cached: Cached | None = None
    try:
        key = environment_key(root)
        current = inventory(root, copied_paths(root))
        cached = load_cache(root / CACHE_DIR, key)
        plan, cached = build_plan(root, cached, current)
    except Cold as cold:
        plan, cached = Plan(mode="cold", reason=str(cold)), None
    except Exception as exc:  # noqa: BLE001 - any planning error must start cold, not block runs
        reason = f"planning failed ({type(exc).__name__}: {exc})"
        plan, cached = Plan(mode="cold", reason=reason), None
    if expect:
        expected = expected_verdicts(plan, cached) if cached else {}
        (root / WORK_DIR).mkdir(parents=True, exist_ok=True)
        (root / WORK_DIR / EXPECTED_NAME).write_text(json.dumps(expected), encoding="utf-8")
        print(f"Reference sweep: a cached run would have reused {len(expected)} verdicts.")
        plan.nothing_to_do = False  # the reference sweep always tests everything
        plan.expect = True
    elif cached is not None:
        install(cached, root / MUTANTS)
    plan.save(root / WORK_DIR)
    if plan.mode == "cold":
        print(f"Cache: cold. {plan.reason}. Every mutant is tested.")
    else:
        print(
            f"Cache: warm, from {plan.restored_from}. {len(plan.changed)} input file(s) changed, "
            f"{len(plan.affected_modules)} test module(s) affected, {len(plan.reset_files)} "
            f"source file(s) reset. Reused {plan.reused} of {plan.total} verdicts, reset "
            f"{plan.reset}; {plan.required} to test; stats are collected again for "
            f"{len(plan.recollect)} test(s)."
        )
        if plan.nothing_to_do:
            print("Nothing a change can reach: the cached score stands and mutmut does not run.")
    _set_output("mode", plan.mode)
    _set_output("nothing", "true" if plan.nothing_to_do else "false")
    return 0


def cmd_cache_commit(root: Path) -> int:
    try:
        commit = _load_json(root / CACHE_DIR / MANIFEST_NAME).get("commit") or ""
    except (OSError, ValueError):
        commit = ""
    print(commit)
    _set_output("commit", commit)
    return 0


def _set_output(name: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


# --- after the first pass ------------------------------------------------------------------------


def moved_functions(plan: Plan, stats: dict[str, Any]) -> set[str]:
    """Functions whose set of reaching tests changed for a test the plan touched, or for a test
    that did not exist before. Their cached verdicts were judged by a different set of tests."""
    mapping: dict[str, list[str]] = stats["tests_by_mangled_function_name"]
    new_reach: dict[str, set[str]] = {}
    for function, tests in mapping.items():
        for test in tests:
            new_reach.setdefault(test, set()).add(function)
    watched = set(plan.recollect) | (set(new_reach) - set(plan.old_tests))
    moved: set[str] = set()
    for test in watched:
        moved |= new_reach.get(test, set()) ^ set(plan.old_reach.get(test, ()))
    return moved


def cmd_reconcile(root: Path) -> int:
    plan = Plan.load(root / WORK_DIR)
    rerun: list[str] = []
    if plan.mode == "warm" and not plan.nothing_to_do:
        stats = _load_json(root / MUTANTS / STATS_NAME)
        moved = moved_functions(plan, stats)
        reused = set(plan.reused_keys)
        for meta_path in sorted((root / MUTANTS).rglob("*.meta")):
            meta = _load_json(meta_path)
            codes = meta["exit_code_by_key"]
            # Per mutant: only a verdict this run reused, not one it tested itself.
            hits = [
                m
                for m, c in codes.items()
                if m in reused and c is not None and function_of(m) in moved
            ]
            if hits:
                for mutant in hits:
                    codes[mutant] = None
                meta_path.write_text(json.dumps(meta), encoding="utf-8")
                rerun.extend(hits)
    (root / WORK_DIR).mkdir(parents=True, exist_ok=True)
    (root / WORK_DIR / RERUN_NAME).write_text("".join(f"{m}\n" for m in rerun), encoding="utf-8")
    print(f"{len(rerun)} mutant(s) need a second pass: the tests that reach them changed.")
    _set_output("rerun", str(len(rerun)))
    return 0


# --- checks on the logs and the results ----------------------------------------------------------

_FINISHED = re.compile(r"\d+(?:\.\d+)? mutations/second")
_STARTED = "Running mutation testing"


def run_problem(text: str) -> str | None:
    """None when a mutmut log shows a run that passed its baseline and finished, else why not.

    This matters more with a cache than without. A cached run starts with thousands of verdicts
    already in place, so a run whose baseline failed still exports a full set of outcomes, and
    `check_mutmut_stats.py` would count them. Only the log says whether this run tested anything.
    """
    if _STARTED not in text:
        return "mutmut never reached its mutation phase (the baseline did not complete)"
    if not _FINISHED.search(text):
        return "mutmut started testing mutants but did not finish"
    return None


def _progress_points(text: str) -> list[tuple[int, int]]:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_mutmut_progress import parse_progress

    return parse_progress(text)


def retested(text: str) -> int:
    """How many mutants a run tested itself, from its progress lines: the last count of mutants
    with a verdict, less the first (the ones it started with)."""
    points = _progress_points(text)
    return points[-1][0] - points[0][0] if points else 0


def _read_logs(paths: Iterable[str]) -> list[tuple[str, str]]:
    return [(p, Path(p).read_text(encoding="utf-8", errors="replace")) for p in paths]


def _meta_codes(mutants: Path) -> dict[str, int | None]:
    codes: dict[str, int | None] = {}
    for meta in mutants.rglob("*.meta"):
        codes.update(_load_json(meta)["exit_code_by_key"])
    return codes


def check_results(plan: Plan, first_log: str, codes: dict[str, int | None]) -> list[str]:
    """What is wrong with a finished run's results, given its plan. Empty when nothing is."""
    problems = []
    if not codes:
        problems.append("mutants/ holds no results at all")
    missing = sorted(m for m, c in codes.items() if c is None)
    if missing:
        problems.append(
            f"{len(missing)} mutant(s) still have no verdict after the run, e.g. {missing[0]}"
        )
    tested = retested(first_log)
    if plan.mode == "warm" and not plan.expect:
        new = max(0, len(codes) - plan.total)  # mutants of new or grown functions
        if tested < plan.required:
            problems.append(
                f"the plan left {plan.required} mutant(s) to test but the run tested {tested}"
            )
        if tested > plan.required + new:
            problems.append(
                f"the run tested {tested} mutant(s) where the plan allowed {plan.required + new}: "
                "mutmut threw away cached verdicts the plan meant to keep, so the cache missed"
            )
    return problems


def cmd_check_run(root: Path, logs: list[str]) -> int:
    if not logs:
        print("::error::no mutmut log given, so no run could be checked")
        return 1
    failed = False
    read = _read_logs(logs)
    for path, text in read:
        problem = run_problem(text)
        if problem:
            print(f"::error::{path}: {problem}")
            failed = True
    if failed:
        return 1
    plan = Plan.load(root / WORK_DIR)
    for problem in check_results(plan, read[0][1], _meta_codes(root / MUTANTS)):
        print(f"::error::{problem}")
        failed = True
    tested = sum(retested(t) for _, t in read)
    if tested < FLAT_STRETCH_LIMIT:
        print(
            f"Note: this run tested {tested} mutant(s), fewer than {FLAT_STRETCH_LIMIT}, so the "
            "flat-survivor check (scripts/check_mutmut_progress.py) could not fire on it. The "
            "daily uncached reference sweep is what checks these verdicts."
        )
    return 1 if failed else 0


def cmd_summary(root: Path, logs: list[str]) -> int:
    plan = Plan.load(root / WORK_DIR)
    counts = [(p, retested(t)) for p, t in _read_logs(logs)]
    total = sum(n for _, n in counts)
    lines = ["### Results cache", ""]
    if plan.mode == "cold":
        lines.append(f"- **Cold:** {plan.reason}.")
    else:
        lines.append(
            f"- **Warm**, from `{(plan.restored_from or '?')[:12]}`: {len(plan.changed)} input "
            f"file(s) changed, {len(plan.affected_modules)} test module(s) affected, "
            f"{len(plan.reset_files)} source file(s) reset."
        )
        lines.append(
            f"- **Reused** {plan.reused} of {plan.total} cached verdicts; reset {plan.reset}."
        )
        if plan.nothing_to_do:
            lines.append(
                "- **Nothing to test:** no change reaches any mutant; this is the cached score."
            )
    passes = ", ".join(f"{Path(p).name}: {n}" for p, n in counts) or "mutmut did not run"
    lines.append(f"- **Re-tested:** {total} mutant(s) ({passes}).")
    lines.append("")
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print("\n".join(lines))
    _set_output("retested", str(total))
    return 0


# --- saving --------------------------------------------------------------------------------------


def git_head(root: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip() or None


def cmd_stage(root: Path) -> int:
    """Copy this run's results, with what the cache needs to judge them later, into CACHE_DIR."""
    reads_path = root / WORK_DIR / READS_NAME
    try:
        reads = _load_json(reads_path) if reads_path.is_file() else None
    except ValueError:
        reads = None
    if not reads_are_trusted(reads):
        module, path = READS_SENTINEL
        print(
            f"::error::the record of what the tests read ({reads_path}) is missing, unreadable or "
            f"does not show {module} reading {path}; saving it would let a cached run ignore "
            "changed files"
        )
        return 1
    stats = root / MUTANTS / STATS_NAME
    metas = sorted((root / MUTANTS).rglob("*.meta"))
    if not stats.is_file() or not metas:
        print("::error::mutants/ holds no results to save")
        return 1
    cache = root / CACHE_DIR
    if cache.exists():
        shutil.rmtree(cache)
    (cache / MUTANTS).mkdir(parents=True)
    shutil.copy2(stats, cache / MUTANTS / STATS_NAME)
    for meta in metas:
        target = cache / meta.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(meta, target)
    files = inventory(root, copied_paths(root))
    manifest = {
        "schema": SCHEMA,
        "key": environment_key(root),
        "commit": os.environ.get("GITHUB_SHA") or git_head(root),
        "files": files,
        "reads": reads,
    }
    (cache / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    print(f"Staged {len(metas)} result file(s) and a manifest of {len(files)} input file(s).")
    return 0


# --- the reference check -------------------------------------------------------------------------


def compare(
    expected: dict[str, int], fresh: dict[str, int | None], moved: set[str]
) -> tuple[int, list[tuple[str, str, str]]]:
    """(verdicts compared, disagreements as (mutant, cached, fresh))."""
    compared = 0
    mismatches = []
    for mutant, code in sorted(expected.items()):
        if function_of(mutant) in moved or mutant not in fresh:
            continue
        before, after = outcome_class(code), outcome_class(fresh[mutant])
        if before is None or after is None:
            continue
        compared += 1
        if before != after:
            mismatches.append((mutant, before, after))
    return compared, mismatches


def cmd_compare(root: Path, final: bool) -> int:
    """The reference sweep's check. Never exits non-zero: the verdict goes to the `failed` output,
    so the sweep's fresh results are saved first and a later step fails the job."""
    work = root / WORK_DIR
    expected = _load_json(work / EXPECTED_NAME)
    plan = Plan.load(work)
    fresh = _meta_codes(root / MUTANTS)
    moved = (
        moved_functions(plan, _load_json(root / MUTANTS / STATS_NAME))
        if plan.mode == "warm"
        else set()
    )
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if not final:
        compared, mismatches = compare(expected, fresh, moved)
        (work / DISAGREE_NAME).write_text(
            json.dumps({"compared": compared, "mismatches": mismatches}), encoding="utf-8"
        )
        names = "".join(f"{m}\n" for m, _, _ in mismatches)
        (work / RERUN_NAME).write_text(names, encoding="utf-8")
        print(f"{len(mismatches)} of {compared} compared verdict(s) disagree; re-testing once.")
        _set_output("disagree", str(len(mismatches)))
        return 0
    first = _load_json(work / DISAGREE_NAME)
    compared = first["compared"]
    # A disagreement counts only when the re-run still disagrees with the cached verdict.
    confirmed = [
        (m, before, outcome_class(fresh.get(m)) or "unclear")
        for m, before, _ in first["mismatches"]
        if outcome_class(fresh.get(m)) != before
    ]
    flaky = len(first["mismatches"]) - len(confirmed)
    print("### Cached verdicts against this uncached sweep\n")
    failure = ""
    if not expected:
        # Allowed-empty, on purpose: with no cache from this environment, no cached run could have
        # reused anything, so there is nothing a cached run could have got wrong.
        print(f"- A cached run would have reused **0** verdicts ({plan.reason or 'no cache'}).\n")
    else:
        reused = len(expected)
        print(f"- A cached run would have reused **{reused}** verdicts ({compared} compared).")
        if compared < MIN_COMPARED_SHARE * len(expected):
            failure = (
                f"only {compared} of {len(expected)} expected verdicts could be compared, so the "
                "check says too little"
            )
        if flaky:
            print(f"- {flaky} disagreement(s) went away when re-tested (flaky), not counted.")
        if confirmed:
            failure = (
                f"{len(confirmed)} cached verdict(s) disagree with the uncached sweep, twice; a "
                "cached run would have reported a wrong score"
            )
            print(f"- **{len(confirmed)} disagree.** The first ones:\n")
            print("| Mutant | Cached | This sweep |\n|---|---|---|")
            for mutant, before, after in confirmed[:50]:
                print(f"| `{mutant}` | {before} | {after} |")
        elif not failure:
            print("- All of them agree with this sweep.")
    print()
    _set_output("failed", failure)
    if failure:
        print(f"::error::{failure}", file=sys.stderr)
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("key")
    sub.add_parser("cache-commit")
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--expect", action="store_true")
    sub.add_parser("reconcile")
    check = sub.add_parser("check-run")
    check.add_argument("logs", nargs="*")
    summary = sub.add_parser("summary")
    summary.add_argument("logs", nargs="*")
    sub.add_parser("stage")
    comp = sub.add_parser("compare")
    comp.add_argument("--final", action="store_true")
    comp.add_argument("--first", action="store_true")
    args = parser.parse_args(argv)
    root = Path.cwd()
    if args.command == "key":
        key = environment_key(root)
        print(key)
        _set_output("key", key)
        return 0
    if args.command == "cache-commit":
        return cmd_cache_commit(root)
    if args.command == "prepare":
        return cmd_prepare(root, args.expect)
    if args.command == "reconcile":
        return cmd_reconcile(root)
    if args.command == "check-run":
        return cmd_check_run(root, args.logs)
    if args.command == "summary":
        return cmd_summary(root, args.logs)
    if args.command == "stage":
        return cmd_stage(root)
    return cmd_compare(root, final=args.final)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
