#!/usr/bin/env python3
"""Compare two gdmutant JSON reports mutant by mutant, for the check before a release.

Usage: python scripts/compare_runs.py OLD_REPORT NEW_REPORT
Mutants match on file, start and end position, operator and replacement, never on id. The script
exits 1 and names each mutant when a mutant changed result (equal totals can hide a swap), is in
only one report, or a report is missing, unreadable, empty or lacks a field. It exits 0 and prints
the differences when only a mutant in `CHANCE` moved (never to or from an error), or one moved
between Killed and Timeout.
"""

import argparse
import json
import sys
from pathlib import Path

_STATUSES = frozenset(
    {"Killed", "Survived", "Timeout", "Ignored", "CompileError", "RuntimeError", "NoCoverage"}
)
_SAME = frozenset({"Killed", "Timeout"})

#: The only results a mutant in `CHANCE` may move between: chance never explains an error.
_CHANCE_MOVES = _SAME | {"Survived"}

#: Mutants whose result depends on chance, as (file, line, operator, replacement) -> why, with two
#: runs that differ on it.
CHANCE = {
    (
        "project/addons/beehave/nodes/composites/sequence_random.gd",
        23,
        "comparison",
        "!=",
    ): "it picks a new random seed; caught in run 51231767407, survived in run 51273405665",
}

Key = tuple[str, int, int, int, int, str, str]


class ReportError(Exception):
    pass


def load(path: Path) -> dict[Key, str]:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        files = report["files"].items()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ReportError(f"{path}: cannot read the report ({error!r})") from error
    found: dict[Key, str] = {}
    for name, entry in files:
        mutants = entry.get("mutants") if isinstance(entry, dict) else None
        if not isinstance(mutants, list):
            raise ReportError(f"{path}: {name} has no list of mutants")
        for mutant in mutants:
            try:
                start, end = mutant["location"]["start"], mutant["location"]["end"]
                key = (
                    name,
                    int(start["line"]),
                    int(start["column"]),
                    int(end["line"]),
                    int(end["column"]),
                    str(mutant["mutatorName"]),
                    str(mutant["replacement"]),
                )
                status = mutant["status"]
            except (KeyError, TypeError, ValueError) as error:
                raise ReportError(
                    f"{path}: a mutant in {name} lacks a field ({error!r})"
                ) from error
            if status not in _STATUSES:
                raise ReportError(f"{path}: {_label(key)} has an unexpected status {status!r}")
            if key in found:
                raise ReportError(f"{path}: {_label(key)} appears twice")
            found[key] = status
    if not found:
        raise ReportError(f"{path}: the report holds no mutants")
    return found


def _label(key: Key) -> str:
    name, line, column, end_line, end_column, operator, replacement = key
    return f"{name}:{line}:{column}-{end_line}:{end_column} {operator} -> {replacement}"


def compare(old: dict[Key, str], new: dict[Key, str]) -> tuple[list[str], list[str]]:
    """Return (failures, notes): lines that fail the check, and lines that only get printed."""
    failures, notes = [], []
    for key in sorted(old.keys() | new.keys()):
        if key not in new:
            failures.append(f"only in the old report: {_label(key)} ({old[key]})")
        elif key not in old:
            failures.append(f"only in the new report: {_label(key)} ({new[key]})")
        elif old[key] != new[key]:
            line = f"{_label(key)}: {old[key]} -> {new[key]}"
            chance = CHANCE.get((key[0], key[1], key[5], key[6]))
            if chance and {old[key], new[key]} <= _CHANCE_MOVES:
                notes.append(f"moved, depends on chance ({chance}): {line}")
            elif {old[key], new[key]} <= _SAME:
                notes.append(f"moved between Killed and Timeout: {line}")
            else:
                failures.append(f"changed result: {line}")
    return failures, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    args = parser.parse_args(argv)
    try:
        failures, notes = compare(load(args.old), load(args.new))
    except ReportError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    for note in notes:
        print(note)
    for failure in failures:
        print(f"::error::{failure}", file=sys.stderr)
    if not failures:
        print(f"The reports agree on every mutant, with {len(notes)} allowed difference(s).")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
