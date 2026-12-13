#!/usr/bin/env python3
"""Split the self mutation sweep across parallel runners, and put the results back together (GM-53).

A full `mutmut run` on one runner takes about an hour: about 9,000 mutants, one core each, on four
cores. `.github/workflows/mutation.yml` runs it on several runners instead. Every shard tests its
own slice with stock `mutmut run <names>` on the same commit, and the merge job puts the verdicts
back together. No verdict is ever reused from another commit.

How the work is split, and why it is built to change:

- **Cost-balanced, not a fixed count.** Each mutant's cost is what it took last time (the
  `durations_by_key` of the previous sweep, kept as a small costs file), or mutmut's own estimate
  (the summed clean durations of the tests that reach it) when there is no last time. A costs entry
  is keyed by the mutant's name and its function's hash, so an entry for a function that has since
  changed is dropped. The plan picks the fewest shards that should bring the sweep in within the
  target wall time, capped at the runner limit, and fills them longest job first onto the least
  loaded shard (the LPT rule), after giving each normal shard one last-run survivor when there are
  enough, so the drift re-test has one to compare on every shard. Costs only decide where a mutant
  runs, never what it is judged to be.
- **Classes.** Every mutant carries a class: what it was last time (killed, survived, timeout, no
  tests), or new. Version 1 runs every class in one cold stage, but schedules one class apart
  already: known timeouts get timeout-only shards (see `split_timeouts`). The plan names each
  mutant's stage, so a later stage (kill witnesses first, survivors later) can take some classes
  without a redesign.
- **Pending.** A mutant the plan defers to a later stage has no verdict in this run. The merge
  keeps it "not checked" (mutmut's name for no verdict) and the summary counts it as pending. It
  never shows an older verdict in its place. Version 1 defers nothing.
- **Drift.** GM-10's fault, survivors counted as killed, shows as mutants that survived last time
  and no longer do. The merge job lists those and re-tests them in a fresh process. One the sweep
  called killed that survives there fails the sweep. One it called a timeout (or suspicious, or a
  crash) that survives is listed as unconfirmed and scored survived (decided 2026-11-30). The
  re-test runs with the hang guard off, so a timeout the guard called is confirmed under mutmut's
  own limit.

Subcommands, in the order the workflow runs them:

    last-commit COSTS                 print the commit the last sweep's costs were measured at
    plan RESULTS STATS COSTS ROOT OUT list the mutants (`mutmut results`, all "not checked"), cost
                                      them, and write OUT/plan.json and OUT/shard-K.txt; COSTS may
                                      be missing; ROOT holds the freshly generated `mutants/`
    tree OUT ROOT                     record each source file's hash and its mutated copy's in
                                      OUT/tree.json, and make the stats run's bytecode for the
                                      mutated tree hash-checked, so a shard can keep both
    check-tree PLAN_DIR ROOT          fail unless ROOT/mutants holds the plan's mutated tree for
                                      ROOT's own source, then date it now so mutmut keeps it
    check-run LOG PLAN_DIR            fail unless a mutmut log shows a run that kept every one of
                                      the plan's mutated .py files, generated none, got through its
                                      baseline, kept the plan's stats, and finished
    stamp PLAN_DIR SHARD OUT          record which plan and shard a shard's results belong to
    merge PLAN_DIR OUT SHARD_DIR...   check every scheduled mutant got exactly one verdict, from its
                                      own shard, every deferred one none, and every shard generated
                                      the same mutants from the same functions; write the merged
                                      `.meta` files under OUT
    summary PLAN_DIR ROOT             the job summary's plan and pending lines
    drift PLAN_DIR ROOT LIST          list the last run's survivors that no longer survive
    check-stats PLAN_DIR STATS        fail unless a shard holds the plan's own stats file
    drift-prepare RECHECK LIST        clear the listed verdicts in the re-test's copy
    drift-verify RECHECK LIST MERGED
                                      fail when one the sweep called killed survives a fresh
                                      re-test under RECHECK; score any other survivor of it as
                                      survived in MERGED, and list it as unconfirmed
    costs ROOT OUT [UNCONFIRMED [GUARD_LOG]]
                                      write the merged run's per-mutant durations and classes, for
                                      the next plan, with each kill's witness from GUARD_LOG
    guard ROOT OUT SHARD_DIR...       fail unless every mutant that ended through pytest or the
                                      hang guard has a line in some shard's hang-guard log, so an
                                      inert guard is loud; print the closest passing call and how
                                      many kills named their witness (failing when kills named
                                      none); write the logs together to OUT

Settings come from the environment: MUTATION_MAX_SHARDS (the cap on normal shards),
MUTATION_MAX_TIMEOUT_SHARDS (the cap on timeout-only shards), MUTATION_TARGET_MINUTES (the wall time
of the whole sweep, from its start to the merged score), MUTATION_PLAN_MINUTES and
MUTATION_MERGE_MINUTES (what the plan and merge jobs take, measured),
MUTATION_SHARD_OVERHEAD_MINUTES (what a shard spends before its first mutant: setup, checking the
plan's tree, the clean run), MUTATION_RUNNER_SPREAD (how much slower than the costs the slowest
runner of a sweep runs) and MUTATION_CORES (cores per runner). What is left of the target after
the plan, the merge and a shard's own overhead, on that slowest runner, is the time a shard has
for mutants.

- **One mutated tree.** The plan generates mutmut's mutated copy of the source once, and every
  shard and the drift re-test keep it (`tree`, `check-tree`) instead of generating it again, with
  the bytecode the plan's stats run compiled for it. A shard runs only on a tree whose every file
  matches the plan's record and whose source matches its own checkout, so it tests the same bytes
  it would have generated.
"""

from __future__ import annotations

import contextlib
import hashlib
import heapq
import importlib.util
import json
import math
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

#: `mutmut results` prints one `    <name>: <status>` line per mutant it has not seen killed.
_RESULT_LINE = re.compile(r"^\s+(?P<name>\S+__mutmut_\d+): (?P<status>.+)$")

#: The two lines a finished `mutmut run` always prints, before and after its mutant phase.
_STARTED = "Running mutation testing"
_FINISHED = re.compile(r"\d+(?:\.\d+)? mutations/second")
#: The line mutmut prints when it has generated (or kept) the mutated tree.
_GENERATED = re.compile(
    r"done in \d+ms \((?P<mutated>\d+) files mutated, \d+ ignored, (?P<kept>\d+) unmodified\)"
)
#: Lines mutmut prints when it changes or rebuilds the stats it loaded, so this shard's map of
#: which tests reach which mutant is no longer the plan's.
_STATS_MOVED = re.compile(
    r"Removed \d+ obsolete test names|Found \d+ new or changed tests"
    r"|dependency file\(s\) changed; rerunning all mutants"
)

PLAN_FORMAT = 2
#: Format 3 adds each killed mutant's kill witness (ADR-0024); the plan still reads format 2, whose
#: entries simply have none.
COSTS_FORMAT = 3
READABLE_COSTS_FORMATS = (2, 3)
#: The one stage version 1 has. A later stage would get its own name and its own shards.
COLD = "cold"

#: How many pending mutants the job summary names beside the pending count (ADR-0024).
PENDING_NAMES_SHOWN = 10

#: GM-10's whole-sweep limit (scripts/check_mutmut_progress.py), which every shard also applies.
FLAT_STRETCH_LIMIT = 640

#: mutmut's exit codes, grouped into the classes the plan schedules by (mutmut's stats.py).
CLASS_OF_CODE = {1: "killed", 3: "killed", 0: "survived", 5: "no tests", 33: "no tests"}
CLASS_OF_CODE.update(dict.fromkeys((36, -24, 24, 152, 255), "timeout"))


def class_of(code: int | None) -> str:
    if code is None:
        return "pending"
    return CLASS_OF_CODE.get(code, "other")


def parse_results(text: str) -> dict[str, str]:
    """Mutant name -> status, from `mutmut results` output."""
    found = {}
    for line in text.splitlines():
        match = _RESULT_LINE.match(line)
        if match:
            found[match["name"]] = match["status"].strip()
    return found


def function_of(mutant: str) -> str:
    return mutant.partition("__mutmut_")[0]


def module_prefix(meta_rel: str) -> str:
    """`gdmutant/engine/loop.py.meta` -> `gdmutant.engine.loop.`, as mutmut names a module's
    mutants (a package's `__init__.py` is the package itself)."""
    parts = meta_rel.removesuffix(".meta").removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) + "."


def function_hashes(metas: dict[str, dict]) -> dict[str, str | None]:
    """Mutant -> the hash mutmut keeps for the function it is in, from its `.meta` files."""
    found: dict[str, str | None] = {}
    for rel, meta in metas.items():
        prefix = module_prefix(rel)
        hashes = meta.get("hash_by_function_name", {})
        for mutant in meta.get("exit_code_by_key", {}):
            found[mutant] = hashes.get(function_of(mutant)[len(prefix) :])
    return found


def estimates(names: list[str], stats: dict[str, Any]) -> dict[str, float]:
    """mutmut's own cost estimate for each mutant: the summed clean durations of its tests."""
    durations = stats.get("duration_by_test", {})
    reach = stats.get("tests_by_mangled_function_name", {})
    return {n: sum(durations.get(t, 0.0) for t in reach.get(function_of(n), ())) for n in names}


def is_seconds(value: Any) -> bool:
    """Whether `value` is a usable number of seconds: a finite, non-negative int or float. A bool is
    an int to Python, and NaN or infinity compare false with 0, so each is ruled out by name. So is
    an int too large for a float, which `math.isfinite` cannot convert."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:  # an int too large for a float
        return False


def valid_costs(data: Any) -> dict[str, Any] | None:
    """`data` when it is a costs file this version can read, else None (the plan then estimates)."""
    if not isinstance(data, dict) or data.get("format") not in READABLE_COSTS_FORMATS:
        return None
    mutants = data.get("mutants")
    if not isinstance(mutants, dict):
        return None
    for entry in mutants.values():
        if not isinstance(entry, dict):
            return None
        if not is_seconds(entry.get("seconds")):
            return None
        if not isinstance(entry.get("class"), str):
            return None
        if "witness" in entry or "witness_seconds" in entry:
            if not isinstance(entry.get("witness"), str):
                return None
            if not is_seconds(entry.get("witness_seconds")):
                return None
    return data


def costs_for(
    names: list[str],
    stats: dict[str, Any],
    last: dict[str, Any] | None,
    hashes: dict[str, str | None],
) -> tuple[dict[str, float], dict[str, str], dict[str, Any]]:
    """(cost per mutant in core-seconds, class per mutant, how the costs file matched).

    A mutant's class is what the last sweep scored it, which the drift check compares with. Its
    entry may also name a `schedule` class, what the sweep itself saw: an unconfirmed timeout is
    scored survived but still scheduled as a timeout, so it keeps a timeout-only shard. The plan
    keeps that as `schedule` (see `schedule_classes`)."""
    guess = estimates(names, stats)
    known = (last or {}).get("mutants", {})
    costs: dict[str, float] = {}
    classes: dict[str, str] = {}
    SCHEDULE.clear()
    matched = changed = 0
    for n in names:
        entry = known.get(n)
        # A name can come back for a different mutant once its function changes: the class and
        # the cost only carry over while the function's hash is the one they were measured on.
        if entry is not None and entry.get("hash") == hashes.get(n) and hashes.get(n) is not None:
            costs[n] = float(entry["seconds"])
            classes[n] = entry["class"]
            if isinstance(entry.get("schedule"), str):
                SCHEDULE[n] = entry["schedule"]
            matched += 1
        else:
            changed += entry is not None
            costs[n] = guess[n]
            classes[n] = "new"
    info = {
        "restored": last is not None,
        "commit": (last or {}).get("commit"),
        "entries": len(known),
        "survivors_in_file": sum(1 for e in known.values() if e.get("class") == "survived"),
        "matched": matched,
        "matched_survivors": sum(1 for n in names if classes[n] == "survived"),
        "dropped_changed": changed,
        "source": (
            f"last run's durations for {matched} of {len(names)} mutants "
            f"({changed} dropped for a changed function), mutmut's estimate for the rest"
            if last is not None
            else f"mutmut's estimate for all {len(names)} mutants (no costs from a last sweep)"
        ),
    }
    return costs, classes, info


#: Mutant -> the class to schedule it by, when that differs from its class (see `costs_for`).
SCHEDULE: dict[str, str] = {}


def schedule_classes(classes: dict[str, str]) -> dict[str, str]:
    return {n: SCHEDULE.get(n, c) for n, c in classes.items()}


def shard_budget(
    *, target_min: float, overhead_min: float, cores: int, spread: float
) -> float | None:
    """Core-seconds of measured mutant cost one shard can take and still finish inside the target,
    or None when the overheads alone fill it.

    `spread` is how much slower than the costs say the slowest runner of a sweep is. The costs are
    each mutant's own time on whichever runner ran it last, and runners differ: in run 46379816778
    every mutant of the slowest shard took a median 1.69 times its cost and the fastest 0.77. A
    shard sized at 1.0 lands on a slow runner as often as not, and the whole sweep waits for it."""
    left = target_min - overhead_min
    if left <= 0:
        return None
    return max(1.0, left * 60 * cores / max(spread, 1.0))


def shard_count(
    total: float,
    *,
    cap: int,
    target_min: float,
    overhead_min: float,
    cores: int,
    spread: float = 1.0,
) -> int:
    """The fewest shards whose mutants fit in the target once `overhead_min` (everything that is
    not testing mutants: the plan, the merge, a shard's setup) is taken off, on the slowest runner
    `spread` allows for (`shard_budget`), capped at the runner limit. With no time left for mutants
    at all, that is the cap."""
    budget = shard_budget(
        target_min=target_min, overhead_min=overhead_min, cores=cores, spread=spread
    )
    if budget is None:
        return max(1, cap)
    return max(1, min(cap, math.ceil(total / budget)))


def lpt(
    costs: dict[str, float], shards: int, survivors: frozenset[str] | set[str] = frozenset()
) -> list[list[str]]:
    """Longest processing time first: each mutant, costliest first, onto the least loaded shard.
    Ties break on how many mutants a shard holds and then its number, so zero-cost mutants spread
    out, no shard is left empty while another holds two, and the same costs give the same plan.

    `survivors` are the mutants the last sweep scored survived. When there are at least as many as
    shards, each shard is first given one, the cheapest ones in name order, so the drift re-test
    has something to compare on every shard (GM-79); the cheapest add the least imbalance, and
    the greedy placement of everything else then evens the loads out. With fewer, nothing is
    seeded and the placement is by cost alone."""
    held = sorted((n for n in survivors if n in costs), key=lambda n: (costs[n], n))
    seeds = held[:shards] if shards > 0 and len(held) >= shards else []
    parts: list[list[str]] = [[] for _ in range(shards)]
    loads = [0.0] * shards
    for k, name in enumerate(seeds):
        parts[k].append(name)
        loads[k] += costs[name]
    heap = [(loads[k], len(parts[k]), k) for k in range(shards)]
    heapq.heapify(heap)
    for name in sorted((n for n in costs if n not in seeds), key=lambda n: (-costs[n], n)):
        load, count, k = heapq.heappop(heap)
        parts[k].append(name)
        heapq.heappush(heap, (load + costs[name], count + 1, k))
    return [sorted(p) for p in parts]


def split_timeouts(
    costs: dict[str, float],
    classes: dict[str, str],
    cores: int,
    cap: int,
    budget: float | None = None,
) -> tuple[list[list[str]], list[str]]:
    """(timeout-only shards, known timeouts left for the normal shards).

    mutmut tests the named mutants fastest estimate first, so a known timeout (a mutant whose last
    verdict was a timeout) whose tests are quick on paper starts late and then holds its runner long
    after the rest are done. A shard that holds only known timeouts runs nothing else, so none of
    them waits behind cheaper mutants. Only where a mutant runs changes, never how it is judged.

    With a `budget` (what one timeout-only shard may take, `timeout_budget`), the timeouts get the
    fewest such shards that hold their measured cost inside it, at most ``cap``, filled longest
    first onto the least loaded one. When that packing leaves one over, it is tried again with one
    more shard, up to ``cap``. A timeout now ends in about 45 s (ADR-0023's hang guard), so
    a shard holds as many as fit, several per core one after another, rather than one per core:
    GM-72 measured five one-per-core shards in run 46379816778 that each did 1.6 to 3.1
    core-minutes of work behind about 2.6 minutes of setup. A timeout that fits no shard (every one
    is already at the budget and the cap is reached) goes to the normal shards.

    With no budget (the overheads alone fill the target), each shard holds at most one timeout per
    core, so all of them start at once, and the rest go to the normal shards.
    """
    known = sorted((n for n in costs if classes.get(n) == "timeout"), key=lambda n: (-costs[n], n))
    if not known or cap <= 0 or cores <= 0:
        return [], known
    if budget is None:
        count = min(cap, math.ceil(len(known) / cores))
        room = cores
    else:
        count = min(cap, max(1, math.ceil(sum(costs[n] for n in known) / budget)))
        room = len(known)

    def pack(count: int) -> tuple[list[list[str]], list[str]]:
        shards: list[list[str]] = [[] for _ in range(count)]
        loads = [0.0] * count
        left = []
        for name in known:
            open_shards = [k for k in range(count) if len(shards[k]) < room]
            if budget is not None:
                open_shards = [
                    k for k in open_shards if not shards[k] or loads[k] + costs[name] <= budget
                ]
            if not open_shards:
                left.append(name)
                continue
            k = min(open_shards, key=lambda j: (loads[j], j))
            shards[k].append(name)
            loads[k] += costs[name]
        return [sorted(x) for x in shards if x], left

    shards, left = pack(count)
    # A total that fits `count` budgets can still fail to pack into them (three 6 s timeouts in
    # two 10 s budgets), so a leftover gets one more shard while the cap has room.
    while budget is not None and left and count < cap:
        count += 1
        shards, left = pack(count)
    return shards, left


def timeout_budget(
    costs: dict[str, float],
    schedules: dict[str, str],
    budget: float | None,
    *,
    cap: int,
    target_min: float,
    overhead_min: float,
    cores: int,
    spread: float,
) -> float | None:
    """What one timeout-only shard may hold: the shard budget, or what each normal shard will
    hold anyway, whichever is more. The normal shards set the sweep's wall time once the cap binds
    them, so a timeout-only shard filled to their load finishes no later, and a known timeout
    that spills into a normal shard instead runs late there. Run 46390227714's plan spilled 4 of
    its 20 timeouts with the bare budget (353 core-seconds); its normal shards held 537 each."""
    if budget is None:
        return None
    rest = sum(c for n, c in costs.items() if schedules.get(n) != "timeout")
    count = shard_count(
        rest,
        cap=cap,
        target_min=target_min,
        overhead_min=overhead_min,
        cores=cores,
        spread=spread,
    )
    return max(budget, rest / count)


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _set_output(name: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def _read_costs(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    costs = valid_costs(data)
    if costs is None:
        # A bad costs file only costs balance, never correctness: say so and estimate instead.
        print(f"::warning::{path} is not a costs file this version wrote; estimating every cost")
    return costs


def cmd_last_commit(costs_path: Path) -> int:
    costs = _read_costs(costs_path)
    commit = (costs or {}).get("commit") or ""
    print(commit)
    _set_output("commit", commit)
    return 0


def cmd_plan(results: Path, stats_path: Path, costs_path: Path, root: Path, out: Path) -> int:
    statuses = parse_results(results.read_text(encoding="utf-8"))
    if not statuses:
        print("::error::`mutmut results` listed no mutants, so there is nothing to shard")
        return 1
    checked = sorted(n for n, s in statuses.items() if s != "not checked")
    if checked:
        print(
            f"::error::{len(checked)} mutant(s) already have a verdict before any shard ran "
            f"(e.g. {checked[0]}); a plan must start from nothing"
        )
        return 1
    stats_bytes = stats_path.read_bytes()
    stats = json.loads(stats_bytes)
    last = _read_costs(costs_path)
    names = sorted(statuses)
    costs, classes, info = costs_for(names, stats, last, function_hashes(_metas(root)))
    # The defaults are mutation.yml's own settings (a test holds them equal).
    cap = _env_int("MUTATION_MAX_SHARDS", 10)
    target = _env_float("MUTATION_TARGET_MINUTES", 12)
    plan_min = _env_float("MUTATION_PLAN_MINUTES", 6)
    merge_min = _env_float("MUTATION_MERGE_MINUTES", 2)
    shard_min = _env_float("MUTATION_SHARD_OVERHEAD_MINUTES", 1.5)
    timeout_cap = _env_int("MUTATION_MAX_TIMEOUT_SHARDS", 2)
    spread = _env_float("MUTATION_RUNNER_SPREAD", 2.16)
    overhead = plan_min + merge_min + shard_min
    cores = _env_int("MUTATION_CORES", 4)
    budget = shard_budget(target_min=target, overhead_min=overhead, cores=cores, spread=spread)
    timeout_parts, left = split_timeouts(
        costs,
        schedule_classes(classes),
        cores,
        timeout_cap,
        timeout_budget(
            costs,
            schedule_classes(classes),
            budget,
            cap=cap,
            target_min=target,
            overhead_min=overhead,
            cores=cores,
            spread=spread,
        ),
    )
    held = {n for part in timeout_parts for n in part}
    rest = {n: c for n, c in costs.items() if n not in held}
    count = min(
        shard_count(
            sum(rest.values()),
            cap=cap,
            target_min=target,
            overhead_min=overhead,
            cores=cores,
            spread=spread,
        ),
        len(rest),
    )
    survivors = {n for n in rest if classes[n] == "survived"}
    parts = lpt(rest, count, survivors) + timeout_parts
    kinds = ["normal"] * count + ["timeouts"] * len(timeout_parts)
    plan = {
        "format": PLAN_FORMAT,
        "stage": COLD,
        "source": info["source"],
        "costs": {k: v for k, v in info.items() if k != "source"},
        "stats_sha256": hashlib.sha256(stats_bytes).hexdigest(),
        "settings": {
            "max_shards": cap,
            "target_minutes": target,
            "plan_minutes": plan_min,
            "merge_minutes": merge_min,
            "shard_overhead_minutes": shard_min,
            "cores": cores,
            "max_timeout_shards": timeout_cap,
            "runner_spread": spread,
        },
        "timeouts_in_normal_shards": sorted(left),
        "deferred": [],  # version 1 runs every class now; a later stage lists what it holds back
        "mutants": {
            n: {
                "shard": k,
                "stage": COLD,
                "class": classes[n],
                "schedule": SCHEDULE.get(n, classes[n]),
                "cost": round(costs[n], 3),
            }
            for k, part in enumerate(parts)
            for n in part
        },
        "shards": [
            {
                "id": k,
                "kind": kinds[k],
                "cost": round(sum(costs[n] for n in part), 1),
                "mutants": len(part),
            }
            for k, part in enumerate(parts)
        ],
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps(plan, indent=1), encoding="utf-8")
    for k, part in enumerate(parts):
        (out / f"shard-{k}.txt").write_text("".join(f"{n}\n" for n in part), encoding="utf-8")
    _set_output("shards", json.dumps(list(range(len(parts)))))
    print(
        f"Planned {len(names)} mutants onto {count} normal and {len(timeout_parts)} "
        f"timeout-only shard(s) ({info['source']})."
    )
    for shard in plan["shards"]:
        print(
            f"  shard {shard['id']} ({shard['kind']}): {shard['mutants']} mutants, "
            f"{shard['cost'] / 60:.1f} core-minutes"
        )
    small = [
        s["id"]
        for s in plan["shards"]
        if s["kind"] == "normal" and s["mutants"] < 2 * FLAT_STRETCH_LIMIT
    ]
    # Only when it matters: with last-run verdicts, the merge job's drift re-test guards every
    # shard that holds a last-run survivor (cmd_drift names the normal shards that hold none);
    # without them (a first sweep), the flat-stretch check is all a shard has.
    if small and not info["restored"]:
        print(
            f"::warning::{len(small)} normal shard(s) hold fewer than {2 * FLAT_STRETCH_LIMIT} "
            f"mutants, so the {FLAT_STRETCH_LIMIT}-mutant flat-stretch check can barely fire on "
            "them, and with no last sweep's verdicts the drift re-test has nothing to compare: "
            "this sweep has no per-shard guard against survivors counted as killed"
        )
    return 0


def run_problem(text: str, kept: int) -> str | None:
    """None when a mutmut log shows a run that kept the plan's `kept` mutated `.py` files, passed
    its baseline, kept the plan's stats and finished, else why not.

    Keeping the plan's tree is only a speed-up, so when it stops working (a mutmut whose keep rule
    is no longer "the mutated copy is newer than its source", or a run that generates the tree
    again for any other reason) every verdict is still sound and nothing else would say so. This
    makes it loud instead."""
    generated = _GENERATED.search(text)
    if generated is None:
        return "mutmut's log does not say how it got its mutated tree"
    if int(generated["mutated"]) != 0 or int(generated["kept"]) != kept:
        return (
            f"mutmut did not keep the plan's mutated tree: it generated {generated['mutated']} "
            f"file(s) and kept {generated['kept']}, where it should have kept all {kept} of the "
            "plan's mutated .py files and generated none"
        )
    if _STARTED not in text:
        return "mutmut never reached its mutation phase (the baseline did not complete)"
    moved = _STATS_MOVED.search(text)
    if moved:
        return (
            f"mutmut's test list differed from the plan's stats ({moved.group(0)}), so this shard "
            "judged its mutants against a different map of which tests reach them"
        )
    if not _FINISHED.search(text):
        return "mutmut started testing mutants but did not finish"
    return None


def cmd_check_run(log: Path, plan_dir: Path) -> int:
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"::error::cannot read the mutmut log {log}: {exc}")
        return 1
    tree = _read_tree(plan_dir)
    if tree is None:
        return 1
    kept = sum(1 for rel in tree["files"] if rel.endswith(".py"))
    problem = run_problem(text, kept)
    if problem:
        print(f"::error::{log}: {problem}")
        return 1
    print(
        f"{log}: mutmut kept the plan's {kept} mutated files, got through its baseline, kept the "
        "plan's stats, and finished."
    )
    return 0


def _metas(root: Path) -> dict[str, dict]:
    """Relative `.meta` path -> contents, under `root/mutants/`."""
    return _metas_in(root / "mutants")


def _metas_in(base: Path) -> dict[str, dict]:
    """Relative `.meta` path -> contents, under `base` (a `mutants/` directory)."""
    return {
        p.relative_to(base).as_posix(): json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(base.rglob("*.meta"))
    }


def _codes(root: Path) -> dict[str, int | None]:
    return mutant_codes(root / "mutants")


def mutant_codes(mutants_dir: Path) -> dict[str, int | None]:
    """Each mutant's exit code (None: no verdict), from the `.meta` files under `mutants_dir`."""
    return {
        n: c
        for meta in _metas_in(mutants_dir).values()
        for n, c in meta["exit_code_by_key"].items()
    }


def pending_mutants(root: Path) -> list[str]:
    """The mutants under `root/mutants/` with no verdict (see `pending_of`)."""
    return pending_of(_codes(root))


def pending_of(codes: dict[str, int | None]) -> list[str]:
    """The mutants with no verdict: exit code None in their `.meta` file, which mutmut calls "not
    checked" (ADR-0024's pending). The one definition of pending, used by this script's summary
    and by `check_mutmut_stats.py`'s score. It is read from the exit codes, not from mutmut's stats
    file, whose `total` also counts verdicts it writes no bucket for (a mutant its type check
    caught, exit 37, in mutmut 3.10.0)."""
    return sorted(n for n, c in codes.items() if c is None)


def _plan_sha(plan_dir: Path) -> str:
    return hashlib.sha256((plan_dir / "plan.json").read_bytes()).hexdigest()


def cmd_check_stats(plan_dir: Path, stats: Path) -> int:
    """Fail unless `stats` is the stats file the plan was made from, byte for byte. mutmut quietly
    collects its own when the file it finds is unreadable, and would judge this shard's mutants
    against a different map of which tests reach them."""
    plan = _load_plan(plan_dir)
    try:
        actual = hashlib.sha256(stats.read_bytes()).hexdigest()
    except OSError as exc:
        print(f"::error::cannot read {stats}: {exc}")
        return 1
    if plan is None or plan.get("stats_sha256") != actual:
        print(f"::error::{stats} is not the stats file this shard's plan was made from")
        return 1
    print(f"{stats} matches the plan's stats.")
    return 0


#: The plan's record of the mutated tree it generated, next to plan.json.
TREE_NAME = "tree.json"
TREE_FORMAT = 1


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _source_paths(root: Path) -> list[str]:
    """mutmut's `source_paths` from `root/pyproject.toml`: the directories it mutates."""
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    paths = config.get("tool", {}).get("mutmut", {}).get("source_paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise ValueError(f"{root / 'pyproject.toml'} names no [tool.mutmut] source_paths")
    return paths


def _sources(root: Path, dirs: list[str], pattern: str = "*") -> list[str]:
    """Every file under `dirs` that mutmut copies or mutates (all of them, `.py` or not), relative
    to `root`, as posix paths. Bytecode caches are left out: they are not source."""
    return sorted(
        p.relative_to(root).as_posix()
        for d in dirs
        for p in (root / d).rglob(pattern)
        if p.is_file() and "__pycache__" not in p.relative_to(root).parts
    )


def relabel_pyc(source: Path) -> bool:
    """Turn the bytecode the plan's stats run wrote for `source` into a hash-checked one (PEP 552),
    so a shard can use it although its copy of `source` has a new modification time.

    Python trusts a timestamp-checked `.pyc` while its header names the source's modification
    second and size, and only then: that is the check this repeats before it changes anything,
    with one more, that the `.pyc` was written strictly after the source (a rewrite inside the
    same second, at the same size, passes Python's own check). Strictly, because a file clock
    ticks coarsely: on a Windows runner a source rewritten just after its `.pyc` was written
    carried the very same timestamp in 32 of 200 tries, so a tie cannot tell which came first and
    is refused. The plan compiles long after it generates, so its `.pyc` files are never tied. The
    compiled code is kept byte for byte; only the header changes, to the form `py_compile`'s
    ``CHECKED_HASH`` mode writes, which makes every later import hash the source and recompile on
    any difference. A `.pyc` that fails the check is removed, so nothing stale is handed on.
    Returns whether `source` now has a hash-checked `.pyc`."""
    pyc = Path(importlib.util.cache_from_source(str(source)))
    try:
        data = pyc.read_bytes()
    except OSError:
        return False
    stat = source.stat()
    header_ok = (
        pyc.stat().st_mtime_ns > stat.st_mtime_ns
        and len(data) > 16
        and data[:4] == importlib.util.MAGIC_NUMBER
        and int.from_bytes(data[4:8], "little") == 0
        and int.from_bytes(data[8:12], "little") == int(stat.st_mtime) & 0xFFFFFFFF
        and int.from_bytes(data[12:16], "little") == stat.st_size & 0xFFFFFFFF
    )
    if not header_ok:
        pyc.unlink()
        return False
    checked_hash = 0b11  # PEP 552: hash-based, and checked against the source on every import
    flags = checked_hash.to_bytes(4, "little")
    pyc.write_bytes(data[:4] + flags + importlib.util.source_hash(source.read_bytes()) + data[16:])
    return True


def cmd_tree(out: Path, root: Path) -> int:
    """Record the mutated tree the plan generated, so a shard can keep it instead of generating
    it again: each source file's hash, and the hash of mutmut's mutated copy of it.

    mutmut skips generating a file whose mutated copy is newer than its source, so a shard that
    has the plan's copies runs on exactly the bytes the plan generated, from the same commit.
    `check-tree` proves that before mutmut sees them. Also makes the bytecode the stats run left
    hash-checked (`relabel_pyc`), so a shard does not compile the mutated tree again either."""
    dirs = _source_paths(root)
    files = {}
    pycs = {}
    for rel in _sources(root, dirs):
        mutated = root / "mutants" / rel
        if not mutated.is_file():
            print(f"::error::{rel} has no mutated copy under {root / 'mutants'}")
            return 1
        files[rel] = {"source": _sha256(root / rel), "mutated": _sha256(mutated)}
        if rel.endswith(".py") and relabel_pyc(mutated):
            pyc = _pyc_of(mutated)
            pycs[pyc.relative_to(root / "mutants").as_posix()] = _sha256(pyc)
    if not files:
        print(f"::error::no source file under {dirs}, so there is no mutated tree to record")
        return 1
    out.mkdir(parents=True, exist_ok=True)
    tree = {
        "format": TREE_FORMAT,
        "source_paths": dirs,
        "files": files,
        "python": sys.version,
        "pycs": pycs,
    }
    (out / TREE_NAME).write_text(json.dumps(tree, indent=1), encoding="utf-8")
    print(
        f"Recorded {len(files)} mutated files; {len(pycs)} of them keep hash-checked bytecode "
        "for the shards."
    )
    return 0


def _pyc_of(source: Path) -> Path:
    return Path(importlib.util.cache_from_source(str(source)))


def drop_unrecorded_pycs(tree: dict[str, Any], root: Path) -> tuple[int, int]:
    """(bytecode files kept, removed) under `root/mutants/`'s source paths.

    A `.pyc` is kept only when the plan recorded it, byte for byte, and this is the Python that
    compiled it (`sys.version`, patch release included). Its header proves only which source it
    claims to be for; a `.pyc` with that header and another module's code in it would import
    the wrong code. Anything else is removed so Python compiles the source again: a damaged cache
    costs time, never a verdict."""
    recorded = tree.get("pycs") if tree.get("python") == sys.version else None
    if not isinstance(recorded, dict):
        recorded = {}
    base = root / "mutants"
    kept = removed = 0
    for directory in tree.get("source_paths", []):
        for pyc in sorted((base / directory).rglob("*.pyc")):
            if recorded.get(pyc.relative_to(base).as_posix()) == _sha256(pyc):
                kept += 1
            else:
                pyc.unlink()
                removed += 1
    return kept, removed


def tree_problems(tree: dict[str, Any], root: Path) -> list[str]:
    """Why the mutated tree under `root/mutants/` is not the plan's own for this checkout."""
    if tree.get("format") != TREE_FORMAT or not isinstance(tree.get("files"), dict):
        return ["the plan's tree record is not one this version wrote"]
    files: dict[str, dict[str, str]] = tree["files"]
    if not files:
        return ["the plan's tree record lists no file"]
    problems = []
    here = set(_sources(root, list(tree.get("source_paths", []))))
    for rel in sorted(here - set(files)):
        problems.append(f"{rel} is in this checkout but not in the plan's tree")
    copies = set(_sources(root / "mutants", list(tree.get("source_paths", [])), "*.py"))
    for rel in sorted(copies - set(files)):
        problems.append(f"{rel} is in the mutated tree but is no source file the plan recorded")
    for rel, want in sorted(files.items()):
        source, mutated = root / rel, root / "mutants" / rel
        if not source.is_file():
            problems.append(f"{rel} is in the plan's tree but not in this checkout")
        elif _sha256(source) != want.get("source"):
            problems.append(f"{rel} differs from the source the plan generated its mutants from")
        if not mutated.is_file():
            problems.append(f"{rel}'s mutated copy did not arrive with the plan")
        elif _sha256(mutated) != want.get("mutated"):
            problems.append(f"{rel}'s mutated copy is not the one the plan generated")
    return problems


def cmd_check_tree(plan_dir: Path, root: Path) -> int:
    """Fail unless `root/mutants/` holds the plan's mutated tree for exactly this checkout's
    source, then date every mutated copy now, so mutmut keeps it rather than generating it again.

    Each mutated file is checked against the hash the plan recorded and each source file against
    the source it was generated from, so a shard tests exactly the mutants the plan listed, and no
    copy is kept for a source that differs. A file the check cannot vouch for fails the job: it
    could only come from a different commit or a damaged download."""
    tree = _read_tree(plan_dir)
    if tree is None:
        return 1
    problems = tree_problems(tree, root)
    if problems:
        for problem in problems:
            print(f"::error::{problem}")
        return 1
    for rel in tree["files"]:
        os.utime(root / "mutants" / rel)
    kept, removed = drop_unrecorded_pycs(tree, root)
    if removed:
        print(
            f"::warning::removed {removed} bytecode file(s) the plan did not record; "
            "this shard compiles them again"
        )
    print(
        f"Kept the plan's {len(tree['files'])} mutated files: each matches the plan, from the "
        f"same source as this checkout. Kept {kept} bytecode file(s) the plan recorded, and "
        f"removed {removed} it did not, for Python to compile again."
    )
    return 0


def _read_tree(plan_dir: Path) -> dict[str, Any] | None:
    try:
        tree = json.loads((plan_dir / TREE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"::error::cannot read the plan's tree record in {plan_dir}: {exc}")
        return None
    if not isinstance(tree, dict) or not isinstance(tree.get("files"), dict):
        print(f"::error::{plan_dir / TREE_NAME} is not a tree record this version wrote")
        return None
    return tree


STAMP_NAME = "shard-stamp.json"


def cmd_stamp(plan_dir: Path, shard: int, out: Path) -> int:
    """Say which plan and shard these results are for, so a merge can refuse results from another
    attempt's plan."""
    out.mkdir(parents=True, exist_ok=True)
    stamp = {"plan_sha256": _plan_sha(plan_dir), "shard": shard}
    (out / STAMP_NAME).write_text(json.dumps(stamp), encoding="utf-8")
    return 0


def merge(plan: dict[str, Any], shards: list[dict[str, dict]]) -> tuple[dict[str, dict], list[str]]:
    """The merged `.meta` contents, and every problem found."""
    problems: list[str] = []
    if not shards or not any(shards):
        return {}, ["no shard results to merge"]
    assigned = {n: m["shard"] for n, m in plan["mutants"].items()}
    deferred = set(plan.get("deferred", ()))
    files = set(shards[0])
    for k, metas in enumerate(shards):
        if set(metas) != files:
            problems.append(f"shard {k} has different result files than shard 0")
    merged: dict[str, dict] = {}
    seen: set[str] = set()
    for rel in sorted(files):
        base = json.loads(json.dumps(shards[0].get(rel, {"exit_code_by_key": {}})))
        keys = set(base["exit_code_by_key"])
        hashes = base.get("hash_by_function_name", {})
        for k, metas in enumerate(shards):
            if set(metas.get(rel, {}).get("exit_code_by_key", {})) != keys:
                problems.append(f"{rel}: shard {k} generated different mutants than shard 0")
            if metas.get(rel, {}).get("hash_by_function_name", {}) != hashes:
                problems.append(f"{rel}: shard {k} mutated different function bodies than shard 0")
        for mutant in sorted(keys):
            seen.add(mutant)
            decided = [
                (k, metas[rel]["exit_code_by_key"][mutant])
                for k, metas in enumerate(shards)
                if rel in metas and metas[rel]["exit_code_by_key"].get(mutant) is not None
            ]
            base["exit_code_by_key"][mutant] = None
            for field in ("durations_by_key", "estimated_durations_by_key"):
                base.get(field, {}).pop(mutant, None)
            if mutant in deferred:
                # Pending: no verdict this run, and none from an earlier one either.
                if decided:
                    problems.append(f"{mutant}: deferred to a later stage, yet a shard judged it")
                continue
            if len(decided) != 1:
                problems.append(
                    f"{mutant}: {len(decided)} shards gave it a verdict, not exactly one"
                )
                continue
            k, verdict = decided[0]
            if assigned.get(mutant) != k:
                problems.append(
                    f"{mutant}: verdict from shard {k}, "
                    f"but it was assigned to {assigned.get(mutant)}"
                )
            base["exit_code_by_key"][mutant] = verdict
            for field in ("durations_by_key", "estimated_durations_by_key"):
                value = shards[k][rel].get(field, {}).get(mutant)
                if value is not None:
                    base.setdefault(field, {})[mutant] = value
        merged[rel] = base
    missing = sorted(set(assigned) - seen)
    if missing:
        problems.append(
            f"{len(missing)} planned mutant(s) are in no result file, e.g. {missing[0]}"
        )
    extra = sorted(seen - set(assigned))
    if extra:
        problems.append(f"{len(extra)} mutant(s) were never planned, e.g. {extra[0]}")
    return merged, problems


def _load_plan(plan_dir: Path) -> dict[str, Any] | None:
    try:
        plan = json.loads((plan_dir / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return plan if plan.get("format") == PLAN_FORMAT and plan.get("mutants") else None


def cmd_merge(plan_dir: Path, out: Path, shard_dirs: list[Path]) -> int:
    plan = _load_plan(plan_dir)
    if plan is None:
        print(f"::error::no readable plan under {plan_dir}")
        return 1
    expected = len(plan["shards"])
    plan_sha = _plan_sha(plan_dir)
    by_id: dict[int, Path] = {}
    problems: list[str] = []
    for d in shard_dirs:
        try:
            stamp = json.loads((d / STAMP_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            problems.append(f"{d.name}: no readable {STAMP_NAME}, so its plan is unknown")
            continue
        if stamp.get("plan_sha256") != plan_sha:
            # An earlier attempt's upload under a name this attempt's plan does not use (it made
            # fewer shards). Never used; every shard this plan made must still come back below.
            print(f"Ignoring {d.name}: results from another plan (an earlier attempt).")
            continue
        if stamp.get("shard") in by_id:
            problems.append(f"{d.name}: a second result for shard {stamp.get('shard')}")
            continue
        by_id[stamp.get("shard")] = d
    if not problems and sorted(by_id) != list(range(expected)):
        problems.append(
            f"the plan has shards 0 to {expected - 1} but these came back: {sorted(by_id)}"
        )
    merged: dict[str, dict] = {}
    if not problems:
        merged, problems = merge(plan, [_metas(by_id[k]) for k in range(expected)])
    for problem in problems[:50]:
        print(f"::error::{problem}")
    if problems:
        print(f"::error::{len(problems)} problem(s) merging {len(shard_dirs)} shard result(s)")
        return 1
    for rel, meta in merged.items():
        target = out / "mutants" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    pending = len(plan.get("deferred", ()))
    print(f"Merged {len(plan['mutants'])} mutants from {expected} shards; {pending} pending.")
    return 0


def lost_survivors(plan: dict[str, Any], codes: dict[str, int | None]) -> tuple[list[str], int]:
    """(the last run's survivors that no longer survive, how many last-run survivors there were).
    Anything but "survived" counts as lost: killed, timed out, suspicious, a crash. A deferred
    mutant has no verdict yet and is not compared."""
    deferred = set(plan.get("deferred", ()))
    survivors = [
        n for n, m in plan["mutants"].items() if m.get("class") == "survived" and n not in deferred
    ]
    lost = sorted(n for n in survivors if class_of(codes.get(n)) != "survived")
    return lost, len(survivors)


def cmd_drift(plan_dir: Path, root: Path, out: Path) -> int:
    plan = _load_plan(plan_dir)
    if plan is None:
        print("::error::no readable plan to check")
        return 1
    codes = _codes(root)
    lost, compared = lost_survivors(plan, codes)
    # The same survivors lost_survivors compares: a deferred one has no verdict and no shard.
    deferred = set(plan.get("deferred", ()))
    shards_with = {
        m["shard"]
        for n, m in plan["mutants"].items()
        if m.get("class") == "survived" and n not in deferred
    }
    new_killed = sum(
        1
        for n, m in plan["mutants"].items()
        if m.get("class") == "new" and class_of(codes.get(n)) == "killed"
    )
    out.write_text("".join(f"{n}\n" for n in lost), encoding="utf-8")
    # The sweep's own verdicts, so a failed re-test can say what the sweep reported instead.
    out.with_suffix(".json").write_text(
        json.dumps({n: class_of(codes.get(n)) for n in lost}), encoding="utf-8"
    )
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(
        f"- **Drift:** compared {compared} last-run survivors across {len(shards_with)} shard(s); "
        f"{len(lost)} no longer survive and are re-tested in a fresh process. {new_killed} mutants "
        "with no last verdict were killed; they have nothing to compare with."
    )
    info = plan.get("costs", {})
    _set_output("lost", str(len(lost)))
    # The drift re-test guards a shard only through the survivors it compares there. A normal
    # shard with none has only the flat-stretch backstop this sweep, so name it. A plan without
    # a shard's kind counts it as normal, so a missing field lists more, never less.
    bare = [
        s["id"]
        for s in plan.get("shards", [])
        if s.get("kind", "normal") == "normal" and s["id"] not in shards_with
    ]
    if bare:
        print(
            f"- **Normal shards that compared no survivor:** {', '.join(map(str, bare))}. "
            "The drift re-test does not guard them this sweep; the flat-stretch check is all "
            "they have."
        )
    if info.get("restored") and compared and bare:
        # A warning, never a failure: the planner gives each normal shard a survivor whenever
        # there are at least as many as shards, so a shard can hold none only when there are
        # fewer last-run survivors than normal shards, and a red sweep would save no costs to
        # fix it with.
        print(
            f"::warning::the restored costs file is in use, yet normal shard(s) "
            f"{', '.join(map(str, bare))} compared no last-run survivor, so the drift re-test "
            "does not guard them this sweep",
            file=sys.stderr,
        )
    if info.get("restored") and compared == 0:
        # Loud for one sweep, never red for good. Either every restored entry is stale (a
        # refactor, a mutmut bump that renames mutants), the last sweep had no survivor in an
        # unchanged function, or every one it had is deferred to a later stage. No error branch
        # for "the plan matched survivors, yet none were compared": the plan's classes and
        # matched_survivors come from one costs_for call and this check reads that same
        # plan.json, so the two cannot disagree, and such an error could only ever fire on
        # deferred survivors, red for good. This sweep's costs are saved as usual, so the next
        # one compares again.
        print(
            f"::warning::the restored costs file ({info.get('entries', 0)} entries, "
            f"{info.get('survivors_in_file', 0)} survivors) matched {info.get('matched', 0)} "
            f"mutant(s), {info.get('matched_survivors', 0)} of them survivors in unchanged "
            f"functions, and {len(deferred)} mutant(s) are deferred, so this sweep's drift check "
            "compared nothing; the next sweep compares against this one's verdicts",
            file=sys.stderr,
        )
        print(
            "- **No drift comparison this sweep:** no last-run survivor in an unchanged "
            "function has a verdict this sweep (all stale, none survived, or all deferred)."
        )
        return 0
    if not info.get("restored"):
        # Allowed-empty, on purpose: a first sweep, or the first after the cost cache is lost,
        # has no last verdicts to compare with. Loud, so the missing guard is seen, never red.
        print(
            "::warning::no costs from a last sweep, so this sweep has no drift guard: the "
            "flat-stretch check is every shard's only guard against survivors counted as killed",
            file=sys.stderr,
        )
        print(
            "- **No drift guard this sweep:** no costs from a last sweep, so there were no "
            "survivors to compare with; the flat-stretch check is every shard's only guard."
        )
    return 0


def _summary(line: str) -> None:
    """Print a line, and add it to the job summary when there is one."""
    print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


#: Exit codes a mutant's run ends with when pytest finished it or the hang guard stopped it: each
#: of these runs writes a line to the hang-guard log (`tests/hang_guard.py`). mutmut's own limit
#: (SIGXCPU) and a crash end the process before it can.
GUARD_LOGGED = frozenset({0, 1, 3, 36})
#: A passing call that used more than this share of its limit means the limit is close to wrong.
GUARD_WARN_SHARE = 0.5


def guard_problems(
    codes: dict[str, int | None], lines: list[dict[str, Any]]
) -> tuple[list[str], float | None, dict[str, Any] | None]:
    """The mutants that should have a hang-guard line and have none, the largest closest-call
    share of a run the guard did not stop, and that call. A share of ``None`` with lines present
    means the guard ran but timed no call at all."""
    logged = {line.get("mutant") for line in lines}
    missing = sorted(n for n, c in codes.items() if c in GUARD_LOGGED and n not in logged)
    best: tuple[float, dict[str, Any]] | None = None
    for line in lines:
        call = line.get("closest")
        if line.get("stopped") or not call or not call.get("limit"):
            continue
        share = float(call["secs"]) / float(call["limit"])
        if best is None or share > best[0]:
            best = (share, {"mutant": line.get("mutant"), **call})
    return missing, (best[0] if best else None), (best[1] if best else None)


def witnesses(lines: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Mutant -> its kill witness: the first failed test its hang-guard line names (ADR-0024), as
    ``{"test", "when", "secs"}``. A line with no failed test names none."""
    found: dict[str, dict[str, Any]] = {}
    for line in lines:
        failed = line.get("failed")
        mutant = line.get("mutant")
        if (
            isinstance(mutant, str)
            and isinstance(failed, dict)
            and isinstance(failed.get("test"), str)
        ):
            found[mutant] = failed
    return found


def witness_report(
    codes: dict[str, int | None], lines: list[dict[str, Any]]
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, int]]:
    """(every killed mutant, the witness of each one that named a test, and how many distinct
    witnesses each function with a killed mutant has). Recorded only: nothing judges by it yet."""
    found = witnesses(lines)
    kills = sorted(n for n, c in codes.items() if class_of(c) == "killed")
    named = {n: found[n] for n in kills if n in found}
    tests_by_function: dict[str, set[str]] = {}
    for n in kills:
        tests = tests_by_function.setdefault(function_of(n), set())
        if n in named:
            tests.add(named[n]["test"])
    return kills, named, {f: len(t) for f, t in tests_by_function.items()}


def _witness_summary(kills: list[str], named: dict[str, Any], per_function: dict[str, int]) -> None:
    share = 100.0 * len(named) / len(kills) if kills else 0.0
    _summary(
        f"Kill witnesses: {len(named)} of {len(kills)} killed mutant(s) ({share:.2f}%) named the "
        "test that killed them (recorded only; no verdict uses them yet)."
    )
    counts = sorted(per_function.values())
    if counts:
        most = max(per_function, key=lambda f: (per_function[f], f))
        p90 = counts[min(len(counts) - 1, math.ceil(0.9 * len(counts)) - 1)]
        _summary(
            f"Witnesses per function: {len(counts)} function(s) with a killed mutant; distinct "
            f"witnesses per function median {counts[len(counts) // 2]}, 90th percentile {p90}, "
            f"most {per_function[most]} (`{most}`); {counts.count(0)} with none."
        )
    unnamed = [n for n in kills if n not in named]
    if unnamed:
        _summary(f"<details><summary>{len(unnamed)} kill(s) named no test</summary>\n")
        for name in unnamed:
            _summary(f"- `{name}`")
        _summary("\n</details>\n")


def cmd_guard(root: Path, out: Path, shard_dirs: list[Path]) -> int:
    """Check the hang guard ran on every mutant of the merged results under `root`, and report the
    kill witnesses its lines name."""
    lines: list[dict[str, Any]] = []
    for shard in shard_dirs:
        for log in sorted(shard.rglob("mutmut-hang-guard.jsonl")):
            for text in log.read_text(encoding="utf-8").splitlines():
                with contextlib.suppress(ValueError):
                    lines.append(json.loads(text))
    out.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    codes = _codes(root)
    kills, named, per_function = witness_report(codes, lines)
    _witness_summary(kills, named, per_function)
    missing, share, call = guard_problems(codes, lines)
    stopped = sum(1 for line in lines if line.get("stopped"))
    _summary(f"Hang guard: {len(lines)} run(s) logged, {stopped} stopped at their limit.")
    if share is not None and call is not None:
        _summary(
            f"Hang guard: closest passing call used {share:.3f} of its limit "
            f"({call['secs']} s of {call['limit']} s, `{call['test']}` under `{call['mutant']}`)."
        )
        if share > GUARD_WARN_SHARE:
            print(f"::warning::a passing call used {share:.3f} of its hang-guard limit")
    if missing:
        print(
            f"::error::{len(missing)} mutant(s) ran tests but left no hang-guard line, "
            f"e.g. {missing[0]}: the guard did not run"
        )
        return 1
    if lines and share is None and not stopped:
        # Every line is `closest: null, stopped: null`: the guard ran, but no test ID matched a
        # clean duration (a moved root or a prefix), so it timed nothing.
        print(
            f"::error::the hang guard logged {len(lines)} run(s) but timed no call in any of them: "
            "no test ID matched mutmut's clean durations"
        )
        return 1
    if kills and not named:
        # A kill always has a failing test unless pytest itself broke (exit 3): none at all means
        # the recording hook did not run.
        print(
            f"::error::{len(kills)} mutant(s) were killed but no hang-guard line named a failing "
            "test: the kill-witness hook in tests/conftest.py did not run"
        )
        return 1
    return 0


def cmd_drift_prepare(recheck: Path, listing: Path) -> int:
    """Clear the verdicts the re-test is meant to decide in its copy of the results, so a mutant
    mutmut does not re-test stays without a verdict, which `drift-verify` fails, instead of keeping
    the sweep's verdict and reading as a confirmed one."""
    lost = set(listing.read_text(encoding="utf-8").split()) if listing.is_file() else set()
    if not lost:
        print(f"::error::{listing} lists no mutant to re-test")
        return 1
    cleared = 0
    for meta_path in sorted((recheck / "mutants").rglob("*.meta")):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        hits = [n for n in meta["exit_code_by_key"] if n in lost]
        for name in hits:
            meta["exit_code_by_key"][name] = None
            for field in ("durations_by_key", "estimated_durations_by_key"):
                meta.get(field, {}).pop(name, None)
        if hits:
            meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")
            cleared += len(hits)
    if cleared != len(lost):
        print(
            f"::error::cleared {cleared} of {len(lost)} listed mutants; the rest are in no result"
        )
        return 1
    print(f"Cleared {cleared} verdict(s) for the re-test to decide.")
    return 0


def cmd_drift_verify(recheck: Path, listing: Path, merged: Path) -> int:
    """Judge the re-test of the last run's lost survivors.

    Decided 2026-11-30 (run 46357366289). A mutant the sweep called killed that survives a fresh
    re-test is GM-10's signature, survivors counted as killed, and fails the sweep. One the sweep
    called anything else (a timeout, suspicious, a crash) that survives the re-test does not fail:
    the re-test runs with the hang guard off (``GDMUTANT_HANG_GUARD=0``, `tests/hang_guard.py`),
    under mutmut's own limit only, so a timeout the guard called that survives there did survive,
    and a process-handling mutant can also time out under load. It is listed as unconfirmed and
    scored as the re-test says, survived, by rewriting its verdict in the merged results under
    `merged`, so it cannot raise the score.
    """
    lost = listing.read_text(encoding="utf-8").split() if listing.is_file() else []
    if not lost:
        # The step runs only when drift listed something, so an empty list here is a wiring fault.
        print(f"::error::{listing} lists no mutant, so the re-test judged nothing")
        return 1
    codes = _codes(recheck)
    try:
        swept = json.loads(listing.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        swept = {}
    survive = sorted(n for n in lost if class_of(codes.get(n)) == "survived")
    untested = sorted(n for n in lost if codes.get(n) is None)
    false_kills = [n for n in survive if swept.get(n, "killed") == "killed"]
    unconfirmed = [n for n in survive if n not in false_kills]
    # One line per re-tested mutant, both verdicts side by side, so the whole drift reads at once.
    for name in lost:
        retest = "no verdict" if codes.get(name) is None else class_of(codes.get(name))
        # A mutant with no sweep verdict is judged as killed above, so the line says so.
        said = swept.get(name, "unknown, judged as killed")
        print(f"- re-tested `{name}`: sweep {said}, re-test {retest}")
    for name in false_kills[:50]:
        print(f"::error::{name}: the sweep reported it killed, a fresh re-test says it survives")
    if untested:
        print(
            f"::error::{len(untested)} lost survivor(s) got no verdict in the re-test, "
            f"e.g. {untested[0]}"
        )
    for name in unconfirmed:
        _summary(
            f"- unconfirmed {swept.get(name)}: sweep said {swept.get(name)}, "
            f"fresh re-test survives: `{name}`"
        )
    # Kept for the costs file: scored survived, still scheduled as what the sweep saw.
    listing.with_suffix(".unconfirmed.json").write_text(
        json.dumps({n: swept.get(n) for n in unconfirmed}), encoding="utf-8"
    )
    if unconfirmed:
        # Score them as the re-test says.
        for meta_path in sorted((merged / "mutants").rglob("*.meta")):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            hits = [n for n in unconfirmed if n in meta["exit_code_by_key"]]
            for name in hits:
                meta["exit_code_by_key"][name] = 0
            if hits:
                meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    _summary(
        f"- **Drift re-test:** {len(lost)} re-tested; {len(lost) - len(survive) - len(untested)} "
        f"still do not survive (real changes); {len(false_kills)} killed but survive (GM-10); "
        f"{len(unconfirmed)} unconfirmed timeout(s) or other verdicts scored as survived; "
        f"{len(untested)} without a verdict."
    )
    if false_kills:
        print(
            f"::error::{len(false_kills)} mutant(s) the sweep called killed survive in a fresh "
            "process: the sweep counted surviving mutants as killed (GM-10)"
        )
    return 1 if false_kills or untested else 0


def _read_guard_log(path: Path | None) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    if path is not None and path.is_file():
        for text in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                lines.append(json.loads(text))
    return lines


def cmd_costs(
    root: Path, out: Path, unconfirmed_path: Path | None = None, guard_log: Path | None = None
) -> int:
    """The merged run's measured cost, class and function hash per mutant. A pending mutant gets no
    entry, so the next plan estimates it instead of carrying an old number forward. An unconfirmed
    timeout (scored survived after a re-test) also gets `schedule`, what the sweep saw. A killed
    mutant whose line in the merged hang-guard log (`guard_log`) names a failing test also gets
    `witness` and `witness_seconds`, that test and its failing phase's seconds (ADR-0024), which no
    plan uses yet."""
    unconfirmed: dict[str, str] = {}
    if unconfirmed_path is not None and unconfirmed_path.is_file():
        unconfirmed = json.loads(unconfirmed_path.read_text(encoding="utf-8"))
    found = witnesses(_read_guard_log(guard_log))
    metas = _metas(root)
    hashes = function_hashes(metas)
    mutants = {}
    for meta in metas.values():
        durations = meta.get("durations_by_key", {})
        for name, code in meta["exit_code_by_key"].items():
            if (
                code is not None
                and is_seconds(durations.get(name))
                and hashes.get(name) is not None
            ):
                mutants[name] = {
                    "seconds": round(float(durations[name]), 3),
                    "class": class_of(code),
                    "hash": hashes[name],
                }
                if name in unconfirmed and isinstance(unconfirmed[name], str):
                    mutants[name]["schedule"] = unconfirmed[name]
                witness = found.get(name)
                # A witness without a usable time is left out whole, so the pair stays matched.
                if (
                    class_of(code) == "killed"
                    and witness is not None
                    and is_seconds(witness.get("secs"))
                ):
                    mutants[name]["witness"] = witness["test"]
                    mutants[name]["witness_seconds"] = round(float(witness["secs"]), 3)
    if not mutants:
        print("::error::no measured mutant to record a cost for")
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    data = {"format": COSTS_FORMAT, "commit": os.environ.get("GITHUB_SHA", ""), "mutants": mutants}
    out.write_text(json.dumps(data), encoding="utf-8")
    named = sum(1 for entry in mutants.values() if "witness" in entry)
    print(
        f"Recorded the cost of {len(mutants)} mutants, {named} with a kill witness, "
        "for the next plan."
    )
    return 0


def cmd_summary(plan_dir: Path, root: Path) -> int:
    plan = _load_plan(plan_dir)
    if plan is None:
        print("::error::no readable plan to summarize")
        return 1
    classes: dict[str, dict[str, float]] = {}
    for entry in plan["mutants"].values():
        row = classes.setdefault(entry["class"], {"mutants": 0, "cost": 0.0})
        row["mutants"] += 1
        row["cost"] += entry["cost"]
    pending = pending_mutants(root)
    lines = ["### Sweep plan", ""]
    lines.append(
        f"- **{len(plan['shards'])} shard(s)**, stage `{plan['stage']}`; "
        f"costs from {plan['source']}."
    )
    lines.append(
        "- Planned cost by last verdict: "
        + ", ".join(
            f"{c} {int(r['mutants'])} ({r['cost'] / 60:.0f} core-min)"
            for c, r in sorted(classes.items())
        )
        + "."
    )
    lines.append(
        f"- **Pending: {len(pending)}** mutant(s) have no verdict from this run, and none is shown "
        "from an earlier one."
    )
    if pending:
        # ADR-0024: a pending mutant is listed as pending, by name, never with a verdict.
        shown = ", ".join(f"`{n}`" for n in pending[:PENDING_NAMES_SHOWN])
        more = len(pending) - PENDING_NAMES_SHOWN
        lines.append(f"  First pending: {shown}" + (f", and {more} more." if more > 0 else "."))
    lines.append("")
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print("\n".join(lines))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "last-commit":
        return cmd_last_commit(Path(argv[1]))
    if len(argv) == 6 and argv[0] == "plan":
        return cmd_plan(*(Path(a) for a in argv[1:]))
    if len(argv) == 3 and argv[0] == "check-run":
        return cmd_check_run(Path(argv[1]), Path(argv[2]))
    if len(argv) == 4 and argv[0] == "stamp":
        return cmd_stamp(Path(argv[1]), int(argv[2]), Path(argv[3]))
    if len(argv) >= 3 and argv[0] == "merge":
        return cmd_merge(Path(argv[1]), Path(argv[2]), [Path(a) for a in argv[3:]])
    if len(argv) == 4 and argv[0] == "drift":
        return cmd_drift(Path(argv[1]), Path(argv[2]), Path(argv[3]))
    if len(argv) == 4 and argv[0] == "drift-verify":
        return cmd_drift_verify(Path(argv[1]), Path(argv[2]), Path(argv[3]))
    if len(argv) in (3, 4, 5) and argv[0] == "costs":
        extra = [Path(a) for a in argv[3:]]
        return cmd_costs(Path(argv[1]), Path(argv[2]), *extra)
    if len(argv) == 3 and argv[0] == "check-stats":
        return cmd_check_stats(Path(argv[1]), Path(argv[2]))
    if len(argv) == 3 and argv[0] == "drift-prepare":
        return cmd_drift_prepare(Path(argv[1]), Path(argv[2]))
    if len(argv) >= 3 and argv[0] == "guard":
        return cmd_guard(Path(argv[1]), Path(argv[2]), [Path(a) for a in argv[3:]])
    if len(argv) == 3 and argv[0] == "tree":
        return cmd_tree(Path(argv[1]), Path(argv[2]))
    if len(argv) == 3 and argv[0] == "check-tree":
        return cmd_check_tree(Path(argv[1]), Path(argv[2]))
    if len(argv) == 3 and argv[0] == "summary":
        return cmd_summary(Path(argv[1]), Path(argv[2]))
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
