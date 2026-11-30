#!/usr/bin/env python3
"""Measure ADR-0024's kill-witness pass beside the cold sweep: rollout step 3's go or no-go.

An experiment, run only on a dispatched branch sweep. It changes no verdict: every shard first runs
its cold pass exactly as `mutation.yml` does, and its results are stamped and uploaded before this
script starts. Then, in a separate copy of the tree (`.wit/`, a fresh download of the plan's
mutated tree, so the cold pass's results are never touched), the shard runs the two-pass shape
ADR-0024 plans for step 4 and times it:

1. **The witness pass.** `mutmut run <witness mutants and controls>` against a cut-down stats file,
   in which each function's test list is only the recorded witnesses of that function's killed
   mutants (from the costs file the plan restored) that the plan's own stats still say reach it.
   `duration_by_test` stays whole. A witness mutant is a mutant of this shard that the last sweep
   scored killed with a witness. One whose last cold time is above the limit this pass would give
   it is left out (it would only time out and run cold).
2. **Negative controls.** Last-sweep survivors of this shard, in functions with witnesses, placed in
   mutmut's own run order (computed here with mutmut's own functions on this runner's tree): the
   first and last place in the pass are controls, and no run of 50 or more witness mutants lacks
   one. Witness mutants no placement covers leave the pass. A control that does not survive voids
   the pass.
3. **The void rules.** The pass is void when its clean run fails, when its log shows it did not
   keep the tree, moved the stats or did not finish, or when mutmut replaced the cut-down stats.
   An empty pass is skipped, never run (`mutmut run` with no names tests every mutant).
4. **The reduced cold pass.** The plan's full stats are put back and checked against the plan's
   hash, and `mutmut run <this shard's mutants less the hits>` runs, as step 4 would.

A hit is a witness mutant whose witness-pass run ended with exit 1 and whose hang-guard line, tagged
`witness`, names a failing test from its cut-down list. Anything else is a miss.

Subcommands:

    shard PLAN_DIR SHARD WORK ROOT OUT
        run the measurement for one shard; PLAN_DIR holds plan.json, shard-K.txt and
        witness-costs.json; WORK is the shard's workspace, whose `mutants/` holds the scored cold
        pass's results and whose cold-start.txt and cold-end.txt time that pass; ROOT is the copy
        tree; write OUT (JSON)
    report MERGED_ROOT OUT MEASURE_JSON...
        add the shards' measurements up against the merged cold verdicts; print a summary, write OUT
    wall JOBS_JSON OUT MEASURE_JSON...
        the paired wall times of one run, from `gh api .../runs/ID/jobs` saved as JOBS_JSON
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mutmut_shards import (  # noqa: E402
    _metas_in,
    _read_tree,
    function_of,
    run_problem,
)

#: At most this many witness mutants in a row between two controls (ADR-0024: 49).
GAP = 49
#: mutmut's per-mutant limit is (the summed clean seconds of its tests + this) * MULTIPLIER.
TIMEOUT_CONSTANT = 1.0
TIMEOUT_MULTIPLIER = 15.0
#: mutmut's exit codes that count as agreement with a kill: killed, timeout or a crash.
KILLED = {1, 3}
TIMEOUT = {36, -24, 24, 152, 255}
CRASH = {-11, -9}
PASS_WITNESS = "witness"
PASS_COLD = "cold"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _durations_in(base: Path) -> tuple[dict[str, int | None], dict[str, float]]:
    codes: dict[str, int | None] = {}
    durations: dict[str, float] = {}
    for meta in _metas_in(base).values():
        codes.update(meta["exit_code_by_key"])
        durations.update(meta.get("durations_by_key", {}))
    return codes, durations


def cut_stats(full: dict[str, Any], costs: dict[str, Any]) -> dict[str, Any]:
    """The plan's stats with each function's test list cut to its killed mutants' recorded
    witnesses that the plan's stats still say reach it (rule 1). Functions with none are left out.
    `duration_by_test` stays whole."""
    reach = full["tests_by_mangled_function_name"]
    witnesses: dict[str, set[str]] = {}
    for name, entry in costs.get("mutants", {}).items():
        test = entry.get("witness")
        if entry.get("class") != "killed" or not isinstance(test, str):
            continue
        function = function_of(name)
        if test in reach.get(function, ()):
            witnesses.setdefault(function, set()).add(test)
    cut = dict(full)
    cut["tests_by_mangled_function_name"] = {f: sorted(t) for f, t in sorted(witnesses.items())}
    return cut


def place_controls(order: list[str], witness: set[str], controls: set[str], gap: int = GAP):
    """(the pass's names in order, the chosen controls, the witness mutants left out).

    `order` is mutmut's run order over every candidate. The first and last place of the pass are
    controls, and no run of more than `gap` witness mutants lacks one. Fewest controls: from each
    chosen control, the farthest next control within reach. Witness mutants no control can cover
    leave the pass."""
    places = [n for n in order if n in witness or n in controls]
    control_at = [i for i, n in enumerate(places) if n in controls]
    if not control_at:
        return [], [], sorted(witness)
    chosen = [control_at[0]]
    kept: list[int] = [control_at[0]]
    j = 0
    while j < len(control_at) - 1:
        here = control_at[j]
        best = None
        for k in range(j + 1, len(control_at)):
            between = sum(1 for i in range(here + 1, control_at[k]) if places[i] in witness)
            if between <= gap:
                best = k
            else:
                break
        if best is None:
            best = j + 1  # the nearest control is out of reach: keep `gap` witnesses before it
        between_idx = [i for i in range(here + 1, control_at[best]) if places[i] in witness]
        kept.extend(between_idx[:gap])
        kept.append(control_at[best])
        chosen.append(control_at[best])
        j = best
    kept_set = set(kept)
    names = [places[i] for i in sorted(kept_set)]
    dropped = sorted(n for n in witness if n not in set(names))
    return names, [places[i] for i in chosen], dropped


def mutmut_order(root: Path, names: list[str]) -> list[str]:
    """mutmut 3.8.1's run order for `names` under `root`, with the stats file now in
    `root/mutants/`: its own file and key order, stable-sorted by its own estimate."""
    here = Path.cwd()
    os.chdir(root)
    try:
        from mutmut.__main__ import (  # type: ignore[import-untyped]
            collect_source_file_mutation_data,
            estimated_worst_case_time,
        )
        from mutmut.stats import load_stats  # type: ignore[import-untyped]

        assert load_stats(), "mutmut could not load the witness stats"
        mutants, _ = collect_source_file_mutation_data(mutant_names=names)
        ordered = sorted(mutants, key=lambda x: estimated_worst_case_time(x[1]))
        return [name for _, name, _ in ordered]
    finally:
        os.chdir(here)


def run_mutmut(root: Path, names: list[str], pass_tag: str, log: Path) -> dict[str, Any]:
    """Run stock `mutmut run <names>` in `root`, streaming its output to `log` with times."""
    mutmut = Path(sys.executable).with_name("mutmut")
    env = dict(os.environ, PYTHONUNBUFFERED="1", GDMUTANT_SWEEP_PASS=pass_tag)
    start = time.time()
    marks: dict[str, float] = {}
    with log.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            [str(mutmut), "run", *names],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            out.write(line)
            if "Running mutation testing" in line and "mutation_start" not in marks:
                marks["mutation_start"] = time.time()
            if "mutations/second" in line:
                marks["mutation_end"] = time.time()
        code = proc.wait()
    end = time.time()
    return {
        "exit": code,
        "secs": round(end - start, 3),
        "setup_secs": round(marks["mutation_start"] - start, 3)
        if "mutation_start" in marks
        else None,
        "mutation_secs": (
            round(marks["mutation_end"] - marks["mutation_start"], 3)
            if "mutation_start" in marks and "mutation_end" in marks
            else None
        ),
        "names": len(names),
    }


def _guard_lines(root: Path, pass_tag: str) -> dict[str, dict[str, Any]]:
    path = root / "mutants" / "mutmut-hang-guard.jsonl"
    found: dict[str, dict[str, Any]] = {}
    if path.is_file():
        for text in path.read_text(encoding="utf-8").splitlines():
            try:
                line = json.loads(text)
            except ValueError:
                continue
            if line.get("pass") == pass_tag and isinstance(line.get("mutant"), str):
                found[line["mutant"]] = line
    return found


def agreement(code: int | None) -> str:
    if code in KILLED:
        return "killed"
    if code in TIMEOUT:
        return "timeout"
    if code in CRASH:
        return "crash"
    if code == 0:
        return "survived"
    return f"other:{code}"


def cmd_shard(plan_dir: Path, shard: int, work: Path, root: Path, out: Path) -> int:
    plan = json.loads((plan_dir / "plan.json").read_text(encoding="utf-8"))
    names = (plan_dir / f"shard-{shard}.txt").read_text(encoding="utf-8").split()
    kind = plan["shards"][shard]["kind"]
    cold_secs = float((work / "cold-end.txt").read_text()) - float(
        (work / "cold-start.txt").read_text()
    )
    cold_codes, cold_durations = _durations_in(work / "mutants")
    result: dict[str, Any] = {
        "shard": shard,
        "kind": kind,
        "mutants": len(names),
        "cold_pass_secs": round(cold_secs, 3),
        "costs_commit": None,
        "skipped": None,
        "void": None,
        "witness_pass": None,
        "reduced_pass": None,
        "witness": {},
        "controls": {},
        "dropped": [],
        "too_slow": [],
        "no_witness_kills": 0,
    }

    def finish() -> int:
        out.write_text(json.dumps(result, indent=1), encoding="utf-8")
        print(json.dumps({k: v for k, v in result.items() if not isinstance(v, (dict, list))}))
        return 0

    costs_path = plan_dir / "witness-costs.json"
    if not costs_path.is_file():
        result["skipped"] = "no costs file from a last sweep"
        return finish()
    costs = json.loads(costs_path.read_text(encoding="utf-8"))
    result["costs_commit"] = costs.get("commit")
    full_path = root / "mutants" / "mutmut-stats.json"
    if _sha(full_path) != plan["stats_sha256"]:
        print("::error::the copy tree does not hold the plan's stats")
        return 1
    full_bytes = full_path.read_bytes()
    full = json.loads(full_bytes)
    cut = cut_stats(full, costs)
    reach = cut["tests_by_mangled_function_name"]
    durations = full["duration_by_test"]
    known = costs.get("mutants", {})

    witness: set[str] = set()
    for n in names:
        entry = known.get(n)
        if not entry or entry.get("class") != "killed":
            continue
        tests = reach.get(function_of(n), [])
        if not isinstance(entry.get("witness"), str) or entry["witness"] not in tests:
            result["no_witness_kills"] += 1
            continue
        limit = (sum(durations[t] for t in tests) + TIMEOUT_CONSTANT) * TIMEOUT_MULTIPLIER
        if float(entry["seconds"]) > limit:
            result["too_slow"].append(n)
            continue
        witness.add(n)
    controls = {
        n for n in names if plan["mutants"][n]["class"] == "survived" and reach.get(function_of(n))
    }
    result["witness_candidates"] = len(witness)
    result["control_candidates"] = len(controls)
    if not witness:
        result["skipped"] = "no witness mutant in this shard"
        return finish()
    if not controls:
        result["skipped"] = "no control available"
        result["dropped"] = sorted(witness)
        return finish()

    cut_path = root / "mutants" / "mutmut-stats.json"
    cut_path.write_text(json.dumps(cut, indent=4), encoding="utf-8")
    t0 = time.time()
    order = mutmut_order(root, sorted(witness | controls))
    result["order_secs"] = round(time.time() - t0, 3)
    pass_names, chosen, dropped = place_controls(order, witness, controls)
    result["dropped"] = dropped
    result["chosen_controls"] = chosen
    if not pass_names:
        result["skipped"] = "the placement left an empty pass"
        return finish()

    tree = _read_tree(plan_dir)
    assert tree is not None
    kept = sum(1 for rel in tree["files"] if rel.endswith(".py"))
    wlog = out.with_name(out.stem + "-witness.log")
    result["witness_pass"] = run_mutmut(root, pass_names, PASS_WITNESS, wlog)
    problem = run_problem(wlog.read_text(encoding="utf-8", errors="replace"), kept)
    after = json.loads(cut_path.read_text(encoding="utf-8"))
    if problem:
        result["void"] = f"witness pass: {problem}"
    elif any(
        sorted(after["tests_by_mangled_function_name"].get(f, [])) != t for f, t in reach.items()
    ):
        result["void"] = "mutmut replaced the cut-down stats"
    wcodes, wdurations = _durations_in(root / "mutants")
    lines = _guard_lines(root, PASS_WITNESS)
    hits: list[str] = []
    for n in pass_names:
        if n in controls:
            code = wcodes.get(n)
            result["controls"][n] = {
                "code": code,
                "secs": wdurations.get(n),
                "cold_code": cold_codes.get(n),
                "cold_secs": cold_durations.get(n),
            }
            if code != 0 and result["void"] is None:
                result["void"] = f"control {n} did not survive (exit {code})"
            continue
        code = wcodes.get(n)
        failed = (lines.get(n) or {}).get("failed")
        test = failed.get("test") if isinstance(failed, dict) else None
        if code == 1 and isinstance(test, str) and test in reach.get(function_of(n), []):
            outcome = "hit"
        elif code == 1:
            outcome = "miss: no failing test named"
        else:
            outcome = f"miss: exit {code}"
        result["witness"][n] = {
            "code": code,
            "secs": wdurations.get(n),
            "test": test,
            "own_witness": test == known[n]["witness"],
            "outcome": outcome,
            "cold_code": cold_codes.get(n),
            "cold_verdict": agreement(cold_codes.get(n)),
            "cold_secs": cold_durations.get(n),
        }
        if outcome == "hit":
            hits.append(n)

    # Put the plan's full stats back for the cold pass, as step 4 would.
    full_path.write_bytes(full_bytes)
    if _sha(full_path) != plan["stats_sha256"]:
        print("::error::could not put the plan's stats back")
        return 1
    if result["void"] is not None:
        hits = []
    result["hits"] = len(hits)
    reduced = [n for n in names if n not in set(hits)]
    if result["void"] is not None:
        # The cold pass of a void shard is the whole shard, the run the scored pass already made.
        result["reduced_pass"] = {"reused_cold_pass": True, "secs": round(cold_secs, 3)}
        return finish()
    clog = out.with_name(out.stem + "-cold.log")
    result["reduced_pass"] = run_mutmut(root, reduced, PASS_COLD, clog)
    rproblem = run_problem(clog.read_text(encoding="utf-8", errors="replace"), kept)
    result["reduced_pass"]["problem"] = rproblem
    rcodes, _ = _durations_in(root / "mutants")
    result["reduced_vs_cold_disagree"] = sorted(
        n for n in reduced if agreement(rcodes.get(n)) != agreement(cold_codes.get(n))
    )
    return finish()


def _sum(values: Any) -> float:
    return float(sum(v for v in values if isinstance(v, (int, float))))


def cmd_report(merged: Path, out: Path, measures: list[Path]) -> int:
    shards = [json.loads(p.read_text(encoding="utf-8")) for p in measures]
    merged_codes, _ = _durations_in(merged / "mutants")
    tried = [(s["shard"], n, w) for s in shards for n, w in s["witness"].items()]
    hits = [(k, n, w) for k, n, w in tried if w["outcome"] == "hit" and not shards_void(shards, k)]
    w_secs = _sum(w["secs"] for _, _, w in tried)
    c_secs = _sum(w["cold_secs"] for _, _, w in tried)
    ctrl_secs = _sum(c["secs"] for s in shards for c in s["controls"].values())
    cores = int(os.environ.get("MUTATION_CORES", "4"))
    fixed = _sum(
        (s["witness_pass"]["secs"] - (s["witness_pass"]["mutation_secs"] or 0))
        for s in shards
        if s.get("witness_pass")
    )
    disagree = [
        (n, w["cold_verdict"], agreement(merged_codes.get(n)))
        for _, n, w in hits
        if w["cold_verdict"] not in ("killed", "timeout", "crash")
    ]
    report = {
        "shards": len(shards),
        "skipped": {s["shard"]: s["skipped"] for s in shards if s["skipped"]},
        "void": {s["shard"]: s["void"] for s in shards if s["void"]},
        "witness_tried": len(tried),
        "hits": len(hits),
        "hit_rate": round(len(hits) / len(tried), 4) if tried else None,
        "dropped_uncovered": sum(len(s["dropped"]) for s in shards),
        "too_slow": sum(len(s["too_slow"]) for s in shards),
        "kills_without_usable_witness": sum(s["no_witness_kills"] for s in shards),
        "controls": sum(len(s["controls"]) for s in shards),
        "controls_survived": sum(
            1 for s in shards for c in s["controls"].values() if c["code"] == 0
        ),
        "witness_mutant_core_min": round(w_secs / 60, 3),
        "control_core_min": round(ctrl_secs / 60, 3),
        "witness_fixed_wall_min": round(fixed / 60, 3),
        "witness_fixed_core_min": round(fixed * cores / 60, 3),
        "same_kills_cold_core_min": round(c_secs / 60, 3),
        "ratio_mutants_only": round(w_secs / c_secs, 4) if c_secs else None,
        "ratio_with_controls_and_fixed": (
            round((w_secs + ctrl_secs + fixed * cores) / c_secs, 4) if c_secs else None
        ),
        "hit_cold_verdicts": _count(w["cold_verdict"] for _, _, w in hits),
        "hit_disagreements": disagree,
        "own_witness_share_of_hits": (
            round(sum(1 for _, _, w in hits if w["own_witness"]) / len(hits), 4) if hits else None
        ),
        "miss_reasons": _count(w["outcome"] for _, _, w in tried if w["outcome"] != "hit"),
        "reduced_vs_cold_disagree": sorted(
            n for s in shards for n in s.get("reduced_vs_cold_disagree", [])
        ),
        "median_witness_secs_hit": (
            statistics.median(w["secs"] for _, _, w in hits) if hits else None
        ),
        "median_cold_secs_hit": (
            statistics.median(w["cold_secs"] for _, _, w in hits if w["cold_secs"] is not None)
            if hits
            else None
        ),
    }
    out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print("## Kill-witness measurement (ADR-0024 step 3, no verdict uses it)\n")
    for key, value in report.items():
        print(f"- {key}: {value}")
    return 0


def shards_void(shards: list[dict[str, Any]], shard: int) -> bool:
    return any(s["shard"] == shard and s["void"] for s in shards)


def _count(values: Any) -> dict[str, int]:
    found: dict[str, int] = {}
    for v in values:
        found[str(v)] = found.get(str(v), 0) + 1
    return found


def _ts(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


MEASURE_STEPS = (
    "Fetch the plan again for the witness measurement",
    "Make the witness measurement's copy of the tree",
    "Measure the witness pass (ADR-0024 step 3)",
    "Upload the witness measurement",
)


def cmd_wall(jobs_path: Path, out: Path, measures: list[Path]) -> int:
    jobs = json.loads(jobs_path.read_text(encoding="utf-8"))["jobs"]
    by_shard = {json.loads(p.read_text(encoding="utf-8"))["shard"]: p for p in measures}
    start = min(_ts(j["started_at"]) for j in jobs)
    shard_jobs = [j for j in jobs if j["name"].startswith("Mutation sweep — shard ")]
    merge = next(j for j in jobs if j["name"].startswith("Mutation testing (mutmut) — every"))
    merge_secs = _ts(merge["completed_at"]) - _ts(merge["started_at"])
    last_shard_end = max(_ts(j["completed_at"]) for j in shard_jobs)
    queue_gap = _ts(merge["started_at"]) - last_shard_end
    rows = []
    for j in shard_jobs:
        k = int(j["name"].rsplit(" ", 1)[1])
        m = json.loads(by_shard[k].read_text(encoding="utf-8"))
        measure = sum(
            _ts(s["completed_at"]) - _ts(s["started_at"])
            for s in j["steps"]
            if s["name"] in MEASURE_STEPS and s.get("completed_at")
        )
        job_secs = _ts(j["completed_at"]) - _ts(j["started_at"])
        cold = job_secs - measure
        if m.get("witness_pass") and m.get("reduced_pass"):
            two = cold - m["cold_pass_secs"] + m["witness_pass"]["secs"] + m["reduced_pass"]["secs"]
        else:
            two = cold  # skipped: the shard's two-pass shape is its cold pass alone
        offset = _ts(j["started_at"]) - start
        rows.append(
            {
                "shard": k,
                "offset": round(offset, 1),
                "cold_job_secs": round(cold, 1),
                "two_pass_job_secs": round(two, 1),
                "cold_pass_secs": m["cold_pass_secs"],
                "witness_pass_secs": (m.get("witness_pass") or {}).get("secs"),
                "witness_setup_secs": (m.get("witness_pass") or {}).get("setup_secs"),
                "reduced_pass_secs": (m.get("reduced_pass") or {}).get("secs"),
                "void": m.get("void"),
                "skipped": m.get("skipped"),
            }
        )
    cold_sweep = max(r["offset"] + r["cold_job_secs"] for r in rows) + queue_gap + merge_secs
    two_sweep = max(r["offset"] + r["two_pass_job_secs"] for r in rows) + queue_gap + merge_secs
    result = {
        "cold_sweep_secs": round(cold_sweep, 1),
        "two_pass_sweep_secs": round(two_sweep, 1),
        "saving_secs": round(cold_sweep - two_sweep, 1),
        "merge_secs": round(merge_secs, 1),
        "queue_gap_secs": round(queue_gap, 1),
        "shards": sorted(rows, key=lambda r: r["shard"]),
    }
    out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "shards"}))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 6 and argv[0] == "shard":
        return cmd_shard(Path(argv[1]), int(argv[2]), Path(argv[3]), Path(argv[4]), Path(argv[5]))
    if len(argv) >= 3 and argv[0] == "report":
        return cmd_report(Path(argv[1]), Path(argv[2]), [Path(p) for p in argv[3:]])
    if len(argv) >= 3 and argv[0] == "wall":
        return cmd_wall(Path(argv[1]), Path(argv[2]), [Path(p) for p in argv[3:]])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
