#!/usr/bin/env python3
"""Print `real-project.yml`'s figures as Markdown, for its job summary.

Usage: python scripts/real_project_summary.py REPORT SECONDS DIRECTORY [DIRECTORY ...]
           [--max-seconds-per-mutant LIMIT]
The counts come from the JSON report's `status` fields. The parse failures come from the two
functions gdmutant uses to expand a directory, so they name the files the run skipped.
The time per mutant counts only the mutants that ran. With a limit, the script exits 1 when the run
took longer than that per mutant, so a slower gdmutant shows.
"""

import argparse
import json
import math
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from gdmutant.cli import _drop_unparseable, _gd_files_under
from gdmutant.engine.merge import _DETECTED, _UNDETECTED

#: The statuses the mutation score counts as caught, and every status it scores: gdmutant's own.
_CAUGHT = _DETECTED
_SCORED = (*_DETECTED, *_UNDETECTED)
#: The statuses of mutants no test judged, the same three `MutationRun.ran` leaves out. Counting
#: them as run would lower the time per mutant and hide a slower gdmutant.
_NOT_RUN = ("NoCoverage", "Ignored", "CompileError")


def parse_failures(directories: list[str]) -> list[str]:
    files = [path for directory in directories for path in _gd_files_under(Path(directory))[0]]
    return [Path(path).as_posix() for path in _drop_unparseable(files)[1]]


def _statuses(report: dict[str, Any]) -> Counter[str]:
    statuses = Counter(m["status"] for entry in report["files"].values() for m in entry["mutants"])
    if not statuses:
        raise ValueError("the report holds no mutants, so the run measured nothing")
    return statuses


def seconds_per_mutant(report: dict[str, Any], seconds: int) -> float:
    if seconds <= 0:
        raise ValueError(f"a run can't take {seconds} s, so its time was not measured")
    statuses = _statuses(report)
    ran = statuses.total() - sum(statuses[status] for status in _NOT_RUN)
    if not ran:
        raise ValueError("no mutant ran, so the run measured no time per mutant")
    return seconds / ran


def _limit(text: str) -> float:
    limit = float(text)
    if not (math.isfinite(limit) and limit > 0):
        raise ValueError(text)
    return limit


def summary(report: dict[str, Any], seconds: int, failures: list[str]) -> str:
    statuses = _statuses(report)
    scored = sum(statuses[status] for status in _SCORED)
    caught = sum(statuses[status] for status in _CAUGHT)
    rate = f"{caught / scored * 100:.1f}%" if scored else "n/a"
    return "\n".join(
        [
            "| Mutants | Kill rate | Wall-clock | Per mutant run | Parse failures |",
            "|---|---|---|---|---|",
            f"| {statuses.total()} | {rate} ({caught} of {scored} scored) | {seconds} s "
            f"| {seconds_per_mutant(report, seconds):.2f} s | {len(failures)} |",
            *(f"- `{path}`" for path in failures),
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("seconds", type=int)
    parser.add_argument("directories", nargs="+")
    parser.add_argument("--max-seconds-per-mutant", type=_limit, metavar="LIMIT")
    args = parser.parse_args(argv)
    report = json.loads(args.report.read_text(encoding="utf-8"))
    print(summary(report, args.seconds, parse_failures(args.directories)))
    per_mutant = seconds_per_mutant(report, args.seconds)
    limit = args.max_seconds_per_mutant
    if limit is not None and per_mutant > limit:
        print(f"\nToo slow: {per_mutant:.3f} s per mutant, and the limit is {limit} s.")
        print(f"::error::{per_mutant:.3f} s per mutant is over {limit} s", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
