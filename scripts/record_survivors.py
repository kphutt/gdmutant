"""Record what a commit's survivors led to, for part 3 of docs/design/bug-finding-study.md.

Run gdmutant on one file with `--json before.json`, work on the survivors, and run it again with
`--json after.json`. Then, from the folder both runs started in:

    uv run python scripts/record_survivors.py before.json after.json --minutes 25
        --project game --tests "godot --headless ..."

`--minutes` is the time spent: both runs, reading the survivors and writing tests. The script adds
one line to `gdmutant-study-log.csv` in your home folder, outside any repo, with one outcome:

- `test gap closed`: a survivor is caught now, and the new tests also pass on the old code;
- `bug`, `intended change` or `cleanup`: the code changed, and a new test fails on the old code. A
  person says which, with `--line "bug: the door opened without a key"`;
- `nothing`: anything else. It is logged too, because it is part of the cost.

A mutant no test reaches counts as a survivor. When the code changed and a survivor is gone, the
script needs `--project` and `--tests`. It copies the project to a temporary folder and runs the
tests there with the new code, then with the old code. If they pass on both, it runs them once more
with the file broken, where they must fail. Your own files are only read, so `--tests` must not
name the project by its full path.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

LOG = Path.home() / "gdmutant-study-log.csv"
COLUMNS = ("date", "file", "outcome", "survivors", "gone", "minutes", "line")
#: The word that starts `--line`, and the outcome it records.
KINDS = ("bug", "intended change", "cleanup")
ALIVE = ("Survived", "NoCoverage")
CAUGHT = ("Killed", "Timeout")
#: What the file holds when the script checks that the tests read it.
BROKEN = "this is not code\n"


class Refused(Exception):
    """The reports or the options can't give a true line, so nothing is logged."""


def load(report: Path) -> tuple[str, str, list[dict[str, Any]]]:
    """The one file in a gdmutant report: its path, its source and its mutants."""
    try:
        files = json.loads(report.read_text(encoding="utf-8"))["files"]
        found = [(name, entry["source"], entry["mutants"]) for name, entry in files.items()]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Refused(f"{report} is not a gdmutant --json report: {error!r}") from None
    if len(found) != 1:
        raise Refused(f"{report} covers {len(found)} files. Run gdmutant on one file.")
    if not found[0][2]:
        raise Refused(f"{report} has no mutants, so it shows nothing.")
    return found[0]


def key(mutant: dict[str, Any], lines: dict[int, int]) -> tuple[Any, ...] | None:
    """What names a mutant in the new code, or None when the change touched its lines."""
    start, end = mutant["location"]["start"], mutant["location"]["end"]
    moved = [lines.get(line) for line in range(start["line"], end["line"] + 1)]
    if None in moved:
        return None
    change = (mutant["mutatorName"], mutant["replacement"])
    return (moved[0], start["column"], moved[-1], end["column"], *change)


def compare(
    old: str, new: str, before: list[dict[str, Any]], after: list[dict[str, Any]]
) -> tuple[int, int, int]:
    """How many survivors there were, how many are caught now, and how many had their line changed.

    One that the second run did not test is in neither count."""
    matcher = SequenceMatcher(None, old.split("\n"), new.split("\n"), autojunk=False)
    lines = {
        block.a + step + 1: block.b + step + 1
        for block in matcher.get_matching_blocks()
        for step in range(block.size)
    }
    same = {line: line for line in range(1, new.count("\n") + 2)}
    now = {key(mutant, same): mutant["status"] for mutant in after}
    alive = [key(mutant, lines) for mutant in before if mutant["status"] in ALIVE]
    caught = sum(now.get(place) in CAUGHT for place in alive)
    return len(alive), caught, alive.count(None)


def left_out(folder: str, names: list[str]) -> set[str]:
    """What the copy leaves out: `.git`, and a link to nothing, which can't be followed. Every other
    link is followed, so the tests can't write through one to your own files."""
    return {name for name in names if name == ".git" or not (Path(folder) / name).exists()}


def fails_on_old_code(project: Path, file: Path, old: str, new: str, tests: str) -> bool:
    """Whether the project's tests fail once `file` holds the old code, run in a copy."""
    if not file.resolve().is_relative_to(project.resolve()):
        raise Refused(f"{file} is not in {project}. Run this where gdmutant ran.")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        copy = Path(folder) / "project"
        try:
            current = file.read_text(encoding="utf-8")
            shutil.copytree(project, copy, ignore=left_out)
        except (OSError, ValueError) as error:
            raise Refused(f"can't copy {project}: {error!r}") from None
        if current != new:
            raise Refused(f"{file} changed since the second report. Run gdmutant on it again.")
        target = copy / file.resolve().relative_to(project.resolve())

        def passes(code: str) -> bool:
            target.write_text(code, encoding="utf-8")
            return subprocess.run(tests, cwd=copy, shell=True).returncode == 0

        if not passes(new):
            raise Refused("the tests fail on the new code, so they can't judge the old code.")
        if not passes(old):
            return True
        if passes(BROKEN):
            raise Refused(
                f"the tests pass even when {file.name} is broken, so they can't judge the old "
                "code. Either --tests names the project by its full path and never reads the "
                "copy, or it reports success when a script does not load."
            )
        return False


def minutes(text: str) -> float:
    """A time that can be added up, so not "nan" or a negative number."""
    value = float(text)
    if not (math.isfinite(value) and value >= 0):
        raise argparse.ArgumentTypeError(f"{text} is not a number of minutes")
    return value


def record(args: argparse.Namespace) -> dict[str, object]:
    """The line to log for these two reports."""
    name, old, before = load(args.before)
    other, new, after = load(args.after)
    if name != other:
        raise Refused(f"the reports are of different files: {name} and {other}.")
    survivors, caught, rewritten = compare(old, new, before, after)
    outcome = "test gap closed" if caught else "nothing"
    line = ""
    if old != new and caught + rewritten:
        if not (args.project and args.tests):
            raise Refused("the code changed, so this needs --project and --tests.")
        if fails_on_old_code(args.project, Path(name), old, new, args.tests):
            outcome, _, line = (part.strip() for part in args.line.partition(":"))
            if outcome not in KINDS or not line:
                raise Refused(
                    "a new test fails on the old code, so this may be a bug. Say what it was: "
                    f'--line "<{", ".join(KINDS)}>: <what changed>".'
                )
    gone = caught + rewritten
    values = (date.today().isoformat(), name, outcome, survivors, gone, args.minutes, line)
    return dict(zip(COLUMNS, values, strict=True))


def main(argv: list[str], log: Path = LOG) -> int:
    parser = argparse.ArgumentParser(description="Record what a commit's survivors led to.")
    parser.add_argument("before", type=Path, help="the first --json report")
    parser.add_argument("after", type=Path, help="the second --json report, of the same file")
    parser.add_argument("--minutes", type=minutes, required=True, help="the minutes spent in all")
    parser.add_argument("--project", type=Path, help="the project's folder")
    parser.add_argument(
        "--tests", help="the command that runs its tests, with paths from that folder"
    )
    parser.add_argument("--line", default="", help='such as "bug: the door opened without a key"')
    args = parser.parse_args(argv)
    try:
        row = record(args)
    except Refused as refused:
        print(f"Not logged: {refused}", file=sys.stderr)
        return 1
    first = not log.exists()
    with log.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, COLUMNS)
        if first:
            writer.writeheader()
        writer.writerow(row)
    print(f"{row['outcome']}: {row['gone']} of {row['survivors']} survivors gone. Logged in {log}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
