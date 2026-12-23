#!/usr/bin/env python3
"""Print `real-project.yml`'s figures as Markdown, for its job summary.

Usage: python scripts/real_project_summary.py REPORT SECONDS DIRECTORY [DIRECTORY ...]
The counts come from the JSON report's `status` fields. The parse failures come from the two
functions gdmutant uses to expand a directory, so they name the files the run skipped.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from gdmutant.cli import _drop_unparseable, _gd_files_under
from gdmutant.engine.merge import _DETECTED, _UNDETECTED

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gm24_probe  # noqa: E402

#: The statuses the mutation score counts as caught, and every status it scores: gdmutant's own.
_CAUGHT = _DETECTED
_SCORED = (*_DETECTED, *_UNDETECTED)


def parse_failures(directories: list[str]) -> list[str]:
    files = [path for directory in directories for path in _gd_files_under(Path(directory))[0]]
    return [Path(path).as_posix() for path in _drop_unparseable(files)[1]]


def summary(report: dict[str, Any], seconds: int, failures: list[str]) -> str:
    statuses = Counter(m["status"] for entry in report["files"].values() for m in entry["mutants"])
    if not statuses:
        raise ValueError("the report holds no mutants, so the run measured nothing")
    scored = sum(statuses[status] for status in _SCORED)
    caught = sum(statuses[status] for status in _CAUGHT)
    rate = f"{caught / scored * 100:.1f}%" if scored else "n/a"
    return "\n".join(
        [
            "| Mutants | Kill rate | Wall-clock | Parse failures |",
            "|---|---|---|---|",
            f"| {statuses.total()} | {rate} ({caught} of {scored} scored) | {seconds} s "
            f"| {len(failures)} |",
            *(f"- `{path}`" for path in failures),
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("seconds", type=int)
    parser.add_argument("directories", nargs="+")
    args = parser.parse_args(argv)
    gm24_probe.main()  # GM-24 measurement, on this branch only
    report = json.loads(args.report.read_text(encoding="utf-8"))
    print(summary(report, args.seconds, parse_failures(args.directories)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
