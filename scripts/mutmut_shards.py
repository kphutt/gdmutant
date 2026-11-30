#!/usr/bin/env python3
"""Split the self mutation sweep across parallel runners, and put the results back together (GM-53).

A full `mutmut run` on one runner takes about an hour: about 9,000 mutants, one core each, on four
cores. `.github/workflows/mutation.yml` runs it on several runners instead. Every shard tests its
own slice with stock `mutmut run <names>` on the same commit, and the merge job puts the verdicts
back together. No verdict is ever reused from another commit.

How the work is split, and why it is built to change:

- **Cost-balanced, not a fixed count.** Each mutant's cost is what it took last time (the
  `durations_by_key` of the previous sweep, kept as a small costs file), or mutmut's own estimate
  (the summed clean durations of the tests that reach it) when there is no last time. The plan
  picks the fewest shards that should finish within the target wall time, capped at the runner
  limit, and fills them longest job first onto the least loaded shard (the LPT rule). Costs only
  decide where a mutant runs, never what it is judged to be.
- **Classes.** Every mutant carries a class: what it was last time (killed, survived, timeout, no
  tests), or new. Version 1 runs every class in one cold stage, but schedules one class apart
  already: known timeouts get timeout-only shards (see `split_timeouts`). The plan names each
  mutant's stage, so a later stage (kill witnesses first, survivors later) can take some classes
  without a redesign.
- **Pending.** A mutant the plan defers to a later stage has no verdict in this run. The merge
  keeps it "not checked" (mutmut's name for no verdict) and the summary counts it as pending. It
  never shows an older verdict in its place. Version 1 defers nothing.

Subcommands, in the order the workflow runs them:

    plan RESULTS STATS COSTS OUT     list the mutants (`mutmut results`, all "not checked"), cost
                                     them, and write OUT/plan.json and OUT/shard-K.txt; COSTS may
                                     be missing
    check-run LOG                    fail unless a mutmut log shows a run that got through its
                                     baseline and finished
    merge PLAN_DIR OUT SHARD_DIR...  check every scheduled mutant got exactly one verdict, from its
                                     own shard, every deferred one none, and every shard saw the
                                     same mutants; write the merged `.meta` files under OUT
    drift PLAN_DIR ROOT              fail when a shard lost too many of the survivors its mutants
                                     had last time (GM-10's fault, survivors counted as killed)
    costs ROOT OUT                   write the merged run's per-mutant durations and classes, for
                                     the next plan
    summary PLAN_DIR ROOT            the job summary's plan and pending lines

Settings come from the environment: MUTATION_MAX_SHARDS (the runner cap), MUTATION_TARGET_MINUTES
(the wall time of the whole sweep, from its start to the merged score), MUTATION_PLAN_MINUTES
and MUTATION_MERGE_MINUTES (what the plan and merge jobs take, measured),
MUTATION_SHARD_OVERHEAD_MINUTES (what a shard spends before its first mutant: setup, generation,
the clean run) and MUTATION_CORES (cores per runner). What is left of the target after the
plan, the merge and a shard's own overhead is the time a shard has for mutants.
"""

from __future__ import annotations

import heapq
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

#: `mutmut results` prints one `    <name>: <status>` line per mutant it has not seen killed.
_RESULT_LINE = re.compile(r"^\s+(?P<name>\S+__mutmut_\d+): (?P<status>.+)$")

#: The two lines a finished `mutmut run` always prints, before and after its mutant phase.
_STARTED = "Running mutation testing"
_FINISHED = re.compile(r"\d+(?:\.\d+)? mutations/second")

PLAN_FORMAT = 1
#: The one stage version 1 has. A later stage would get its own name and its own shards.
COLD = "cold"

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


def estimates(names: list[str], stats: dict[str, Any]) -> dict[str, float]:
    """mutmut's own cost estimate for each mutant: the summed clean durations of its tests."""
    durations = stats.get("duration_by_test", {})
    reach = stats.get("tests_by_mangled_function_name", {})
    return {n: sum(durations.get(t, 0.0) for t in reach.get(function_of(n), ())) for n in names}


def costs_for(
    names: list[str], stats: dict[str, Any], last: dict[str, Any] | None
) -> tuple[dict[str, float], dict[str, str], str]:
    """(cost per mutant in core-seconds, class per mutant, where the costs came from)."""
    guess = estimates(names, stats)
    known = (last or {}).get("mutants", {})
    costs = {}
    classes = {}
    for n in names:
        entry = known.get(n)
        if entry and entry.get("seconds") is not None:
            costs[n] = float(entry["seconds"])
            classes[n] = entry.get("class", "new")
        else:
            costs[n] = guess[n]
            classes[n] = "new"
    reused = sum(1 for n in names if n in known)
    source = (
        f"last run's durations for {reused} of {len(names)} mutants, mutmut's estimate for the rest"
    )
    return costs, classes, source


def shard_count(
    total: float, *, cap: int, target_min: float, overhead_min: float, cores: int
) -> int:
    """The fewest shards whose mutants fit in the target once `overhead_min` (everything that is
    not testing mutants: the plan, the merge, a shard's setup) is taken off, capped at the runner
    limit. With no time left for mutants at all, that is the cap."""
    left = target_min - overhead_min
    if left <= 0:
        return max(1, cap)
    budget = max(1.0, left * 60 * cores)  # core-seconds one shard can do
    return max(1, min(cap, math.ceil(total / budget)))


def lpt(costs: dict[str, float], shards: int) -> list[list[str]]:
    """Longest processing time first: each mutant, costliest first, onto the least loaded shard.
    Ties break on the name, so the same costs always give the same plan."""
    heap = [(0.0, k) for k in range(shards)]
    parts: list[list[str]] = [[] for _ in range(shards)]
    for name in sorted(costs, key=lambda n: (-costs[n], n)):
        load, k = heapq.heappop(heap)
        parts[k].append(name)
        heapq.heappush(heap, (load + costs[name], k))
    return [sorted(p) for p in parts]


def split_timeouts(
    costs: dict[str, float], classes: dict[str, str], cores: int, cap: int
) -> tuple[list[list[str]], list[str]]:
    """(timeout-only shards, known timeouts left for the normal shards).

    mutmut tests the named mutants fastest estimate first, so a known timeout (a mutant whose last
    verdict was a timeout) whose tests are quick on paper starts late and then holds its runner long
    after the rest are done. A shard that holds only known timeouts, at most one per core, starts
    every one of them at once and runs nothing else, so the order cannot matter and no core is
    shared. They are balanced by their measured cost. Beyond ``cap`` such shards, the rest of the
    known timeouts go to the normal shards. Only where a mutant runs changes, never how it is
    judged.
    """
    known = sorted((n for n in costs if classes.get(n) == "timeout"), key=lambda n: (-costs[n], n))
    count = min(cap, math.ceil(len(known) / cores)) if cores > 0 else 0
    shards: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count
    left = []
    for name in known:
        open_shards = [k for k in range(count) if len(shards[k]) < cores]
        if not open_shards:
            left.append(name)
            continue
        k = min(open_shards, key=lambda j: (loads[j], j))
        shards[k].append(name)
        loads[k] += costs[name]
    return [sorted(x) for x in shards], left


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _set_output(name: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def cmd_plan(results: Path, stats_path: Path, costs_path: Path, out: Path) -> int:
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
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    try:
        last = json.loads(costs_path.read_text(encoding="utf-8")) if costs_path.is_file() else None
    except ValueError:
        last = None  # a broken costs file only costs balance, never correctness
    names = sorted(statuses)
    costs, classes, source = costs_for(names, stats, last)
    cap = _env_int("MUTATION_MAX_SHARDS", 8)
    target = _env_float("MUTATION_TARGET_MINUTES", 15)
    plan_min = _env_float("MUTATION_PLAN_MINUTES", 6.5)
    merge_min = _env_float("MUTATION_MERGE_MINUTES", 0.5)
    shard_min = _env_float("MUTATION_SHARD_OVERHEAD_MINUTES", 4)
    timeout_cap = _env_int("MUTATION_MAX_TIMEOUT_SHARDS", 6)
    overhead = plan_min + merge_min + shard_min
    cores = _env_int("MUTATION_CORES", 4)
    timeout_parts, left = split_timeouts(costs, classes, cores, timeout_cap)
    held = {n for part in timeout_parts for n in part}
    rest = {n: c for n, c in costs.items() if n not in held}
    count = min(
        shard_count(
            sum(rest.values()), cap=cap, target_min=target, overhead_min=overhead, cores=cores
        ),
        len(rest),
    )
    parts = lpt(rest, count) + timeout_parts
    kinds = ["normal"] * count + ["timeouts"] * len(timeout_parts)
    plan = {
        "format": PLAN_FORMAT,
        "stage": COLD,
        "source": source,
        "settings": {
            "max_shards": cap,
            "target_minutes": target,
            "plan_minutes": plan_min,
            "merge_minutes": merge_min,
            "shard_overhead_minutes": shard_min,
            "cores": cores,
            "max_timeout_shards": timeout_cap,
        },
        "timeouts_in_normal_shards": sorted(left),
        "deferred": [],  # version 1 runs every class now; a later stage lists what it holds back
        "mutants": {
            n: {"shard": k, "stage": COLD, "class": classes[n], "cost": round(costs[n], 3)}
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
        f"timeout-only shard(s) ({source})."
    )
    for shard in plan["shards"]:
        print(
            f"  shard {shard['id']} ({shard['kind']}): {shard['mutants']} mutants, "
            f"{shard['cost'] / 60:.1f} core-minutes"
        )
    return 0


def run_problem(text: str) -> str | None:
    """None when a mutmut log shows a run that passed its baseline and finished, else why not."""
    if _STARTED not in text:
        return "mutmut never reached its mutation phase (the baseline did not complete)"
    if not _FINISHED.search(text):
        return "mutmut started testing mutants but did not finish"
    return None


def cmd_check_run(log: Path) -> int:
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"::error::cannot read the mutmut log {log}: {exc}")
        return 1
    problem = run_problem(text)
    if problem:
        print(f"::error::{log}: {problem}")
        return 1
    print(f"{log}: mutmut got through its baseline and finished.")
    return 0


def _metas(root: Path) -> dict[str, dict]:
    """Relative `.meta` path -> contents, under `root/mutants/`."""
    base = root / "mutants"
    return {
        p.relative_to(base).as_posix(): json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(base.rglob("*.meta"))
    }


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
        for k, metas in enumerate(shards):
            if set(metas.get(rel, {}).get("exit_code_by_key", {})) != keys:
                problems.append(f"{rel}: shard {k} generated different mutants than shard 0")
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
    by_id = {}
    for d in shard_dirs:
        tail = d.name.rsplit("-", 1)[-1]
        if tail.isdigit():
            by_id[int(tail)] = d
    if sorted(by_id) != list(range(expected)):
        print(
            f"::error::the plan has shards 0 to {expected - 1} but these came back: "
            f"{sorted(by_id)} (from {len(shard_dirs)} directories)"
        )
        return 1
    merged, problems = merge(plan, [_metas(by_id[k]) for k in range(expected)])
    for problem in problems[:50]:
        print(f"::error::{problem}")
    if problems:
        print(f"::error::{len(problems)} problem(s) merging {len(shard_dirs)} shards")
        return 1
    for rel, meta in merged.items():
        target = out / "mutants" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    pending = len(plan.get("deferred", ()))
    print(
        f"Merged {len(plan['mutants'])} mutants from {len(shard_dirs)} shards; {pending} pending."
    )
    return 0


#: A shard fails the drift check when more than this share of the mutants that survived last time
#: are killed now. Run 41665692646, the fault GM-10 caught, lost about half its survivors (464
#: reported where a clean replay found 901); a push that adds real tests kills survivors too, but
#: the plan spreads each module across shards, so one push rarely kills a quarter of any shard's.
DRIFT_LIMIT = 0.25
#: Below this many survivors last time, a shard's share is too noisy to judge.
DRIFT_MIN_SURVIVORS = 20


def drift(plan: dict[str, Any], codes: dict[str, int | None]) -> tuple[list[str], list[str]]:
    """(report lines, problems): per shard, how many of last run's survivors are killed now."""
    rows: dict[int, list[int]] = {}
    for name, entry in plan["mutants"].items():
        if entry.get("class") != "survived":
            continue
        row = rows.setdefault(entry["shard"], [0, 0])
        row[0] += 1
        if class_of(codes.get(name)) == "killed":
            row[1] += 1
    lines, problems = [], []
    for k in sorted(rows):
        expected, lost = rows[k]
        lines.append(f"shard {k}: {lost} of {expected} last-run survivors killed now")
        if expected >= DRIFT_MIN_SURVIVORS and lost > DRIFT_LIMIT * expected:
            problems.append(
                f"shard {k} killed {lost} of the {expected} mutants that survived last time, over "
                f"{DRIFT_LIMIT:.0%}: mutmut is probably counting surviving mutants as killed "
                "(GM-10), or a change killed an unusual share of one shard's survivors"
            )
    return lines, problems


def cmd_drift(plan_dir: Path, root: Path) -> int:
    plan = _load_plan(plan_dir)
    if plan is None:
        print("::error::no readable plan to check")
        return 1
    codes = {n: c for meta in _metas(root).values() for n, c in meta["exit_code_by_key"].items()}
    if not any(m.get("class") == "survived" for m in plan["mutants"].values()):
        # Allowed-empty, on purpose: a first sweep has no last verdicts to compare with. The
        # per-shard flat-stretch check still ran on every shard.
        print("No last-run verdicts in the plan, so there are no survivors to compare with.")
        return 0
    lines, problems = drift(plan, codes)
    for line in lines:
        print(line)
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


def cmd_costs(root: Path, out: Path) -> int:
    """The merged run's measured cost and class per mutant. A pending mutant gets no entry, so
    the next plan estimates it instead of carrying an old number forward."""
    mutants = {}
    for meta in _metas(root).values():
        durations = meta.get("durations_by_key", {})
        for name, code in meta["exit_code_by_key"].items():
            if code is not None and name in durations:
                mutants[name] = {
                    "seconds": round(float(durations[name]), 3),
                    "class": class_of(code),
                }
    if not mutants:
        print("::error::no measured mutant to record a cost for")
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"format": 1, "mutants": mutants}), encoding="utf-8")
    print(f"Recorded the cost of {len(mutants)} mutants for the next plan.")
    return 0


def cmd_summary(plan_dir: Path, root: Path) -> int:
    plan = _load_plan(plan_dir)
    if plan is None:
        print("::error::no readable plan to summarize")
        return 1
    codes = {n: c for meta in _metas(root).values() for n, c in meta["exit_code_by_key"].items()}
    classes: dict[str, dict[str, float]] = {}
    for entry in plan["mutants"].values():
        row = classes.setdefault(entry["class"], {"mutants": 0, "cost": 0.0})
        row["mutants"] += 1
        row["cost"] += entry["cost"]
    pending = sorted(n for n in plan["mutants"] if codes.get(n) is None)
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
    lines.append("")
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print("\n".join(lines))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 5 and argv[0] == "plan":
        return cmd_plan(Path(argv[1]), Path(argv[2]), Path(argv[3]), Path(argv[4]))
    if len(argv) == 2 and argv[0] == "check-run":
        return cmd_check_run(Path(argv[1]))
    if len(argv) >= 3 and argv[0] == "merge":
        return cmd_merge(Path(argv[1]), Path(argv[2]), [Path(a) for a in argv[3:]])
    if len(argv) == 3 and argv[0] == "drift":
        return cmd_drift(Path(argv[1]), Path(argv[2]))
    if len(argv) == 3 and argv[0] == "costs":
        return cmd_costs(Path(argv[1]), Path(argv[2]))
    if len(argv) == 3 and argv[0] == "summary":
        return cmd_summary(Path(argv[1]), Path(argv[2]))
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
