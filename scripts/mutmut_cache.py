#!/usr/bin/env python3
"""Keep mutmut's verdicts between mutation sweeps, and drop every one that may be stale (GM-53).

A full sweep re-tests about 9,000 mutants and takes over 90 minutes, even when a push changed one
function. mutmut can skip unchanged work by itself: it keeps a hash of each mutated function in
`mutants/`, and re-tests only the mutants of functions whose hash moved. A CI run starts without
`mutants/`, so `.github/workflows/mutation.yml` saves mutmut's results with actions/cache and this
script decides which of them a new run may reuse.

What mutmut 3.8 already does on its own, read from its source:

- re-tests a mutant when its own function's hash changed (it hashes the function's AST);
- resets everything when its pytest arguments change, and the timeouts when the timeout settings do;
- collects stats for tests it has never seen.

What it does not do, and this script adds:

- **A changed test.** mutmut ignores an edit to an existing test entirely, so a weakened test keeps
  its old "killed" verdicts. Here, every mutant that a changed test module can reach is re-tested.
- **A changed file a test reads.** Tests read docs, the corpus, workflow files and scripts.
  `tests/read_recorder.py` records which files each test module really reads (and which start a
  subprocess into the tree, which counts as reading everything). A change to one of those files
  re-tests every mutant its readers reach.
- **Module-level code.** mutmut hashes functions only. A changed constant or import in a
  `gdmutant/` file re-tests every mutant in that file.
- **Which tests reach which function.** mutmut keeps that map from the last full run, so a change
  that makes a test start (or stop) reaching a function leaves that function's verdicts standing.
  Here, the stats for every test touched by a change are collected again, and once the run has the
  new map, `reconcile` names every mutant whose set of tests moved, for a second, short pass.
- **Everything else.** The Python and mutmut versions, the lockfile, `pyproject.toml` (mutmut's
  config and the dependencies), this script and the workflow go into the cache key, so a change to
  any of them starts cold. A change to `conftest.py` or any other helper under `tests/` also starts
  cold, as does any doubt: a missing or unreadable cache file, or no record of what the tests read.

The scheduled reference sweep runs with no cache and then `compare`s its fresh verdicts with the
ones a cached run would have reused at the same commit. Any disagreement fails that run.

Subcommands, in the order the workflow runs them:

    key                   print the cache key's environment part
    prepare [--expect]    turn the restored cache into mutants/ (or, with --expect, only list what
                          a cached run would reuse, for compare)
    reconcile             after the first pass: reset the mutants whose tests moved, list them
    check-run LOG...      fail unless every mutmut log shows a run that got through its baseline
                          and finished
    summary LOG...        the job summary's cache section (how many mutants were re-tested)
    stage                 copy this run's results and records into the cache directory
    compare               the reference sweep's check against the expected verdicts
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
SCHEMA = 1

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

#: The package mutmut mutates (`[tool.mutmut] source_paths`).
SOURCE_DIR = "gdmutant"

#: Files whose change must start cold, beyond what the code below decides. They go into the key.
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


# --- hashing -------------------------------------------------------------------------------------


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


def module_skeleton(source: str) -> str:
    """A hash of everything in a module that is not inside a function (constants, imports, class
    bodies), which mutmut's per-function hashes do not see."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "unparseable:" + sha256(source.encode())

    class Strip(ast.NodeTransformer):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
            return ast.Name(id="def " + node.name)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
            return ast.Name(id="async def " + node.name)

    return sha256(ast.dump(Strip().visit(tree), annotate_fields=False).encode())[:16]


def function_hashes(source: str) -> dict[str, str]:
    """mutmut's own per-function hashes (the same function it uses), keyed by mangled name."""
    from mutmut.mutation.file_mutation import compute_function_hashes

    return compute_function_hashes(source)


def qualified(rel: str, mangled: str) -> str:
    """`gdmutant/engine/loop.py` + `x_run` -> `gdmutant.engine.loop.x_run`, as mutmut names it."""
    from mutmut.utils.format_utils import get_mutant_name

    return get_mutant_name(Path(rel), mangled)


def function_of(mutant: str) -> str:
    """`gdmutant.engine.loop.x_run__mutmut_3` -> `gdmutant.engine.loop.x_run`."""
    return mutant.partition("__mutmut_")[0]


def source_details(root: Path, files: Iterable[str]) -> dict[str, dict[str, Any]]:
    details = {}
    for rel in files:
        if is_source(rel):
            text = (root / rel).read_text(encoding="utf-8")
            details[rel] = {"skeleton": module_skeleton(text), "functions": function_hashes(text)}
    return details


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
    if not isinstance(reads, dict) or not isinstance(reads.get("modules"), dict):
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


# --- the plan ------------------------------------------------------------------------------------


@dataclass
class Plan:
    mode: str = "cold"
    reason: str = ""
    restored_from: str | None = None
    changed: list[str] = field(default_factory=list)
    affected_modules: list[str] = field(default_factory=list)
    changed_functions: list[str] = field(default_factory=list)
    reset: int = 0
    reused: int = 0
    total: int = 0
    # Kept for reconcile.
    recollect: list[str] = field(default_factory=list)
    old_reach: dict[str, list[str]] = field(default_factory=dict)
    old_tests: list[str] = field(default_factory=list)
    retested_functions: list[str] = field(default_factory=list)

    def save(self, work_dir: Path) -> None:
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / PLAN_NAME).write_text(json.dumps(self.__dict__, indent=1), encoding="utf-8")

    @classmethod
    def load(cls, work_dir: Path) -> Plan:
        return cls(**_load_json(work_dir / PLAN_NAME))


def affected_by_data(
    changed: Iterable[str], reads: dict[str, Any], present_modules: set[str]
) -> set[str]:
    """Test modules whose verdicts a changed non-source file can move. Raises Cold when one of
    them is read outside any module, so every test may depend on it."""
    modules = reads["modules"]
    hit: set[str] = set()
    for path in changed:
        if reads.get("global_wildcard") or any(path_matches(path, r) for r in reads["global"]):
            raise Cold(f"{path} changed and is read outside any one test module")
        for module, entry in modules.items():
            if entry.get("wildcard") or any(path_matches(path, r) for r in entry["reads"]):
                hit.add(module)
        # A module the record does not know about (it was renamed, or the recorder missed it) is
        # assumed to read everything.
        hit |= present_modules - set(modules)
    return hit


def build_plan(root: Path, cached: Cached, current: dict[str, str]) -> tuple[Plan, Cached]:
    """Work out what a run may reuse from `cached`. Returns the plan and the trimmed results."""
    manifest = cached.manifest
    old_files: dict[str, str] = manifest["files"]
    changed = sorted(
        p for p in old_files.keys() | current.keys() if old_files.get(p) != current.get(p)
    )
    plan = Plan(mode="warm", restored_from=manifest.get("commit"), changed=changed)

    helpers = [p for p in changed if is_test_helper(p)]
    if helpers:
        raise Cold(f"test helper code changed ({', '.join(helpers)}), which every test may use")

    source_changed = [p for p in changed if is_source(p)]
    data_changed = [p for p in changed if not is_source(p)]
    present_modules = {p for p in current if is_test_module(p)}
    affected: set[str] = set()
    if data_changed:
        reads = manifest.get("reads")
        if not reads_are_trusted(reads):
            raise Cold("non-source files changed and there is no trusted record of what tests read")
        affected = affected_by_data(data_changed, reads, present_modules)
    # A changed test module is a changed reader of itself; a new one has no old verdicts to reset.
    affected |= {p for p in data_changed if is_test_module(p)}

    # Functions whose own code changed: mutmut re-tests those itself, but the tests that reach them
    # may now reach other functions too, so their stats are collected again.
    old_source: dict[str, dict[str, Any]] = manifest["source"]
    new_source = source_details(root, [p for p in source_changed if p in current])
    changed_functions: set[str] = set()
    whole_files: set[str] = set()
    for rel in source_changed:
        old = old_source.get(rel, {"skeleton": None, "functions": {}})
        new = new_source.get(rel, {"skeleton": None, "functions": {}})
        names = old["functions"].keys() | new["functions"].keys()
        if old["skeleton"] != new["skeleton"]:
            whole_files.add(rel)
            changed_functions |= {qualified(rel, n) for n in names}
        else:
            changed_functions |= {
                qualified(rel, n)
                for n in names
                if old["functions"].get(n) != new["functions"].get(n)
            }

    mapping: dict[str, list[str]] = cached.stats["tests_by_mangled_function_name"]
    old_tests = set(cached.stats["duration_by_test"]) | {t for ts in mapping.values() for t in ts}
    reset_tests = {t for t in old_tests if t.split("::")[0] in affected}
    recollect = set(reset_tests)
    for function in changed_functions:
        recollect |= set(mapping.get(function, ()))

    # Results for a source file that no longer exists would never be read again; drop them.
    cached.metas = {rel: meta for rel, meta in cached.metas.items() if rel in current}
    retested: set[str] = set(changed_functions)
    for rel, meta in cached.metas.items():
        file_reset = rel in whole_files
        codes = meta["exit_code_by_key"]
        for mutant, code in codes.items():
            plan.total += 1
            function = function_of(mutant)
            if code is None:
                retested.add(function)
                continue
            if file_reset or reset_tests.intersection(mapping.get(function, ())):
                codes[mutant] = None
                plan.reset += 1
                retested.add(function)
            elif function not in changed_functions:
                plan.reused += 1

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
    plan.changed_functions = sorted(changed_functions)
    plan.recollect = sorted(recollect)
    plan.old_tests = sorted(old_tests)
    plan.retested_functions = sorted(retested)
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
    changed = set(plan.changed_functions)
    return {
        mutant: code
        for meta in cached.metas.values()
        for mutant, code in meta["exit_code_by_key"].items()
        if code is not None and function_of(mutant) not in changed
    }


def cmd_prepare(root: Path, expect: bool) -> int:
    key = environment_key(root)
    current = inventory(root, copied_paths(root))
    try:
        cached = load_cache(root / CACHE_DIR, key)
        plan, cached = build_plan(root, cached, current)
    except Cold as cold:
        plan = Plan(mode="cold", reason=str(cold))
        cached = None
    if expect:
        expected = expected_verdicts(plan, cached) if cached else {}
        (root / WORK_DIR).mkdir(parents=True, exist_ok=True)
        (root / WORK_DIR / EXPECTED_NAME).write_text(json.dumps(expected), encoding="utf-8")
        print(f"Reference sweep: a cached run would have reused {len(expected)} verdicts.")
    elif cached is not None:
        install(cached, root / MUTANTS)
    plan.save(root / WORK_DIR)
    if plan.mode == "cold":
        print(f"Cache: cold. {plan.reason}. Every mutant is tested.")
    else:
        print(
            f"Cache: warm, from {plan.restored_from}. {len(plan.changed)} input file(s) changed, "
            f"{len(plan.affected_modules)} test module(s) affected, "
            f"{len(plan.changed_functions)} function(s) changed. Reused {plan.reused} of "
            f"{plan.total} verdicts, reset {plan.reset}; stats are collected again for "
            f"{len(plan.recollect)} test(s)."
        )
    _set_output("mode", plan.mode)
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
    old_tests = set(plan.old_tests)
    watched = set(plan.recollect) | (set(new_reach) - old_tests)
    moved: set[str] = set()
    for test in watched:
        moved |= new_reach.get(test, set()) ^ set(plan.old_reach.get(test, ()))
    return moved


def cmd_reconcile(root: Path) -> int:
    plan = Plan.load(root / WORK_DIR)
    rerun: list[str] = []
    if plan.mode == "warm":
        stats = _load_json(root / MUTANTS / STATS_NAME)
        targets = moved_functions(plan, stats) - set(plan.retested_functions)
        for meta_path in sorted((root / MUTANTS).rglob("*.meta")):
            meta = _load_json(meta_path)
            codes = meta["exit_code_by_key"]
            hits = [m for m, c in codes.items() if c is not None and function_of(m) in targets]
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


# --- checks on the logs --------------------------------------------------------------------------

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


def cmd_check_run(logs: list[str]) -> int:
    if not logs:
        print("::error::no mutmut log given, so no run could be checked")
        return 1
    failed = False
    for path, text in _read_logs(logs):
        problem = run_problem(text)
        if problem:
            print(f"::error::{path}: {problem}")
            failed = True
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
            f"{len(plan.changed_functions)} function(s) changed."
        )
        lines.append(
            f"- **Reused** {plan.reused} of {plan.total} cached verdicts; reset {plan.reset}."
        )
    passes = ", ".join(f"{Path(p).name}: {n}" for p, n in counts)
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
    reads = _load_json(reads_path) if reads_path.is_file() else None
    if not reads_are_trusted(reads):
        module, path = READS_SENTINEL
        print(
            f"::error::the record of what the tests read ({reads_path}) is missing or does not "
            f"show {module} reading {path}; saving it would let a cached run ignore changed files"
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
        "source": source_details(root, files),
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


def cmd_compare(root: Path) -> int:
    expected = _load_json(root / WORK_DIR / EXPECTED_NAME)
    plan = Plan.load(root / WORK_DIR)
    fresh: dict[str, int | None] = {}
    for meta in (root / MUTANTS).rglob("*.meta"):
        fresh.update(_load_json(meta)["exit_code_by_key"])
    moved = (
        moved_functions(plan, _load_json(root / MUTANTS / STATS_NAME))
        if plan.mode == "warm"
        else set()
    )
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print("### Cached verdicts against this uncached sweep\n")
    if not expected:
        # Allowed-empty, on purpose: with no cache from this environment, no cached run could have
        # reused anything, so there is nothing a cached run could have got wrong.
        print(f"- Nothing to compare: {plan.reason or 'no cached verdicts'}.\n")
        return 0
    compared, mismatches = compare(expected, fresh, moved)
    print(f"- Compared **{compared}** verdicts a cached run would have reused.")
    if not mismatches:
        print("- All of them agree with this sweep.\n")
        return 0
    print(f"- **{len(mismatches)} disagree.** The first ones:\n")
    print("| Mutant | Cached | This sweep |\n|---|---|---|")
    for mutant, before, after in mismatches[:50]:
        print(f"| `{mutant}` | {before} | {after} |")
    print()
    # stderr: stdout goes into the job summary, and the error annotation belongs in the log.
    print(
        f"::error::{len(mismatches)} cached verdict(s) disagree with the uncached sweep; "
        "a cached run would have reported a wrong score",
        file=sys.stderr,
    )
    return 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("key")
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--expect", action="store_true")
    sub.add_parser("reconcile")
    check = sub.add_parser("check-run")
    check.add_argument("logs", nargs="*")
    summary = sub.add_parser("summary")
    summary.add_argument("logs", nargs="*")
    sub.add_parser("stage")
    sub.add_parser("compare")
    args = parser.parse_args(argv)
    root = Path.cwd()
    if args.command == "key":
        key = environment_key(root)
        print(key)
        _set_output("key", key)
        return 0
    if args.command == "prepare":
        return cmd_prepare(root, args.expect)
    if args.command == "reconcile":
        return cmd_reconcile(root)
    if args.command == "check-run":
        return cmd_check_run(args.logs)
    if args.command == "summary":
        return cmd_summary(root, args.logs)
    if args.command == "stage":
        return cmd_stage(root)
    return cmd_compare(root)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
