"""Run part 1 of docs/design/bug-finding-study.md on the pilot bugs, on GitHub's runners only.

For each bug it runs gdmutant three times on the lines the fix changed:

1. on the code before the fix, with the older tests;
2. on the code after the fix, with the older tests;
3. on the code after the fix, with the fix's own tests.

A mutant that exists in both versions, survives 1 and 2 and is caught in 3 is linked to the bug. A
second job runs gdmutant on every line of the files the fix changed, before the fix and with the
older tests, for the count of survivors a person would have to read.

This runs other projects' code, so never run it on your own machine.

Usage: python scripts/run_study_part1.py plan <pilot .csv> <project or "all"> <part or "all">
       python scripts/run_study_part1.py link <project> <commit> <godot> <clone> <work> <output>
       python scripts/run_study_part1.py file <project> <commit> <godot> <clone> <work> <output>
                                              <shard, such as 1/4>
       python scripts/run_study_part1.py lines <file naming the lines> <gdmutant's arguments>
       python scripts/run_study_part1.py tests <project> <file naming the tests>

The parts are "link" and "file". "link" runs the "lines" form to start gdmutant, and gdmutant runs
the "tests" form once for each mutant.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Sequence
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from unittest import mock

from check_study_fixes import (
    DOTNET,
    GODOT,
    RUNNERS,
    RUNS,
    BuildError,
    Outcomes,
    checkout,
    godot,
    own_tests,
    prepare,
    printed,
    steady,
    test_folders,
    whole_folders,
)
from list_study_fixes import PROJECTS, Project, git

#: How many jobs share one fix's whole files. One run of gdUnit4's tests can take over two minutes,
#: and two files of one fix have about 450 mutants, so one job would pass GitHub's time limit.
SHARDS = {"bitbrain/beehave": 1, "MikeSchulze/gdUnit4": 6, DOTNET: 3}
#: A mutant no test caught. gdmutant does not run one whose line no test reaches.
MISSED = ("Survived", "NoCoverage")
CAUGHT = ("Killed", "Timeout")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
#: A word, or one other character. White space is left out, so code that only moved still matches.
_TOKEN = re.compile(r"\w+|[^\w\s]")
#: How many lost tests `run_tests` names, and the characters their names share. gdmutant shows the
#: last 2,000 characters, so the count above the names has to fit in them too.
NAMED = 20
NAMES_LENGTH = 1800
#: gdmutant's marker run adds this folder to its copy of the project.
_MARKED = "_gdmutant"

Mutant = dict[str, Any]


class CannotRun(Exception):
    """Why a fix has no result."""


def mutate(
    project: Project,
    folder: Path,
    files: Sequence[str],
    tests: Path,
    report: Path,
    *flags: str,
    lines: Path | None = None,
) -> list[Mutant]:
    """gdmutant's mutants in these files, each with its file and its line of code. `lines` is the
    file `write_lines` made, and then only those lines are mutated."""
    command = [sys.executable, str(Path(__file__).resolve()), "tests", project.repo]
    command.append(str(tests.resolve()))
    run = [sys.executable, "-m", "gdmutant.cli"]
    if lines:
        run = [sys.executable, str(Path(__file__).resolve()), "lines", str(lines)]
    run += ["run", *(str(folder / name) for name in files)]
    run += ["--project", str(folder), "--runner", "command", "--command", shlex.join(command)]
    run += ["--json", str(report), "--progress", "plain", *flags]
    print(f"gdmutant: {folder.name} {' '.join(flags)}", flush=True)
    # Its summary explains every survivor at length. The report holds the same facts.
    done = subprocess.run(run, stdout=subprocess.DEVNULL, check=False)
    if done.returncode or not report.is_file():
        raise CannotRun(f"gdmutant stopped with exit code {done.returncode} on {folder.name}")
    mutants = []
    written = json.loads(report.read_text(encoding="utf-8"))["files"]
    for name in files:
        entry = written[(folder / name).as_posix()]
        source = entry["source"].split("\n")
        for mutant in entry["mutants"]:
            start, end = mutant["location"]["start"], mutant["location"]["end"]
            code = source[start["line"] - 1]
            mutants.append(
                {
                    "file": name,
                    "line": start["line"],
                    "start": start["column"],
                    "end": end["column"],
                    "code": code.strip(),
                    "kind": mutant["mutatorName"],
                    "original": code[start["column"] - 1 : end["column"] - 1],
                    "replacement": mutant["replacement"],
                    "status": mutant["status"],
                }
            )
    return mutants


def mutate_marked(
    project: Project,
    folder: Path,
    files: Sequence[str],
    tests: Path,
    report: Path,
    *flags: str,
    lines: Path | None = None,
) -> tuple[list[Mutant], bool]:
    """`mutate`, and whether gdmutant first found which lines the tests reach. If that step fails,
    every mutant runs, which gives the same verdicts more slowly."""
    try:
        marked = [*flags, "--coverage-analysis", "all"]
        return mutate(project, folder, files, tests, report, *marked, lines=lines), True
    except CannotRun as error:
        print(f"{error}; running again without coverage analysis", flush=True)
        return mutate(project, folder, files, tests, report, *flags, lines=lines), False


def write_lines(folder: Path, lines: dict[str, set[int]], output: Path) -> Path:
    """Write which lines of each file in `folder` gdmutant may mutate, for `gdmutant_on_lines`."""
    named = {str((folder / name).resolve()): sorted(numbers) for name, numbers in lines.items()}
    output.write_text(json.dumps(named), encoding="utf-8")
    return output


def gdmutant_on_lines(lines: Path, arguments: list[str]) -> int:
    """Run gdmutant on the lines listed in `lines`.

    gdmutant's own --since asks git for a diff. Before the fix that diff runs the other way, from
    the fixed code back, and where a line repeats git can then call another copy of it changed. So
    all three steps take their lines from one diff instead, and --since only turns the limit on.
    """
    from gdmutant import cli

    chosen = {
        name: set(numbers)
        for name, numbers in json.loads(lines.read_text(encoding="utf-8")).items()
    }
    with mock.patch.object(cli, "_changed_lines", lambda ref, files: chosen):
        return cli.main([*arguments, "--since", "HEAD"])


def run_suite(project: str, folder: Path, paths: Sequence[str]) -> Outcomes:
    """The suite's outcomes. A run that reports no test at all is run once more.

    Godot can stop without writing the report, with no mutant in the code. Read as a result, that
    would fail the bug, or count a mutant as caught. A mutant that does break the run breaks the
    second one too.
    """
    outcomes = RUNNERS[project](folder, paths)
    if not outcomes:
        print("no test reported a result; running the suite once more", flush=True)
        outcomes = RUNNERS[project](folder, paths)
    return outcomes


def run_tests(project: str, wanted: Path, here: Path) -> int:
    """Run the tests named in `wanted` on the project in the folder `here`, for gdmutant.

    It fails if any of them does not pass. A test that no longer runs counts too, or a mutant that
    stops a test file from loading would look like one no test catches. What Godot prints is kept
    back, since gdmutant reads a script error in it as a broken run, and some of these projects'
    passing tests print one on purpose.
    """
    asked = json.loads(wanted.read_text(encoding="utf-8"))
    with contextlib.redirect_stdout(io.StringIO()):
        if project == DOTNET and (here / _MARKED).is_dir():
            outcomes = run_and_quit(here)
        else:
            outcomes = run_suite(project, here, asked["paths"])
    lost = [name for name in asked["passing"] if outcomes.get(name) != "pass"]
    print(f"{len(lost)} of {len(asked['passing'])} tests did not pass")
    for name in lost[:NAMED]:
        # Escaped to one line, and never with the words gdmutant reads as a broken run.
        shown = ascii(name)[1:-1].replace("SCRIPT ERROR", "SCRIPT_ERROR")
        room = NAMES_LENGTH // min(len(lost), NAMED)
        print(f"  {shown if len(shown) <= room else shown[: room - 3] + '...'}")
    if len(lost) > NAMED:
        print(f"  and {len(lost) - NAMED} more")
    return 1 if lost or not asked["passing"] else 0


def run_and_quit(copy: Path) -> Outcomes:
    """Godot Dialogue Manager's tests, for gdmutant's marker run. Its test scene stays open when the
    tests are done, but the list of lines they reached is written only when Godot quits."""
    scene = copy / "tests/tests.gd"
    script = scene.read_text(encoding="utf-8")
    last = "\n\tvisible = true\n"
    if script.count(last) != 1:
        return {}
    scene.write_text(script.replace(last, f"{last}\tget_tree().quit()\n"), encoding="utf-8")
    return printed(godot(copy))


def passing(project: Project, folder: Path, paths: Sequence[str], output: Path) -> int:
    """Write the names of the tests that pass every time, and return how many there are."""
    runs: list[Outcomes] = []
    # A suite that reports nothing twice in a row may have hung until the time limit, and no later
    # run can change the answer, so the rest are left out.
    while len(runs) < RUNS and all(runs):
        runs.append(run_suite(project.repo, folder, paths))
    names = sorted(steady(runs, "pass"))
    if not names:
        raise CannotRun(f"no test passes every time on {folder.name}")
    output.write_text(json.dumps({"paths": list(paths), "passing": names}), encoding="utf-8")
    return len(names)


def older_folders(project: Project, clone: Path, commit: str, folder: Path) -> list[str]:
    """The project's test folders that exist before the fix."""
    names = test_folders(project, clone, f"{commit}^")
    return [name.rstrip("/") for name in names if (folder / name).is_dir()]


def changed_files(project: Project, clone: Path, commit: str) -> list[str]:
    """The project's own scripts that the fix changes."""
    listed = git(clone, "diff", "--no-renames", "--diff-filter=M", "--name-only", f"{commit}^!")
    own = [name for name in listed.split("\n") if name.endswith(".gd")]
    return [
        name
        for name in own
        if name.startswith(project.source) and not name.startswith(project.tests)
    ]


def tokens(lines: Sequence[str], first: int, count: int) -> list[tuple[str, int, int, int]]:
    """Each word or sign on `count` lines from line `first`: text, line, start and end column."""
    return [
        (found[0], number, found.start() + 1, found.end() + 1)
        for number in range(first, first + count)
        for found in _TOKEN.finditer(lines[number - 1])
    ]


def hunks(diff: str) -> list[tuple[int, int, int, int]]:
    """Each changed block: its first line and number of lines before the fix, and after it."""
    blocks = []
    for found in _HUNK.finditer(diff):
        start, size, new_start, new_size = (
            1 if text is None else int(text) for text in found.groups()
        )
        blocks.append((start, size, new_start, new_size))
    return blocks


def kept(diff: str, before: str, after: str) -> dict[tuple[int, int], tuple[int, int]]:
    """Where each piece of code that the fix kept on its changed lines went: the line and start
    column of every word or sign before the fix, and the same after it."""
    places = {}
    old_lines, new_lines = before.split("\n"), after.split("\n")
    for start, size, new_start, new_size in hunks(diff):
        old, new = tokens(old_lines, start, size), tokens(new_lines, new_start, new_size)
        matcher = SequenceMatcher(None, [t[0] for t in old], [t[0] for t in new], autojunk=False)
        for block in matcher.get_matching_blocks():
            for offset in range(block.size):
                here, there = old[block.a + offset], new[block.b + offset]
                places[here[1], here[2]] = there[1], there[2]
    return places


def pair(
    old: Sequence[Mutant], new: Sequence[Mutant], places: dict[tuple[int, int], tuple[int, int]]
) -> list[tuple[Mutant, Mutant | None]]:
    """Each mutant from before the fix with the same one after it, or None.

    The same means the same kind of change to the same code, where the fix moved that code to.
    """
    known = {(m["line"], m["start"], m["kind"], m["original"], m["replacement"]): m for m in new}
    pairs: list[tuple[Mutant, Mutant | None]] = []
    for mutant in old:
        place = places.get((mutant["line"], mutant["start"]), (0, 0))
        same = (*place, mutant["kind"], mutant["original"], mutant["replacement"])
        pairs.append((mutant, known.get(same)))
    return pairs


def linked(before: str, older: str | None, own: str | None) -> bool:
    """Whether a mutant pointed at the bug: the older tests miss it in both versions, and the fix's
    own tests catch it. The last two are None for a mutant the fixed code does not have."""
    return before in MISSED and older in MISSED and own in CAUGHT


def link(project: Project, commit: str, version: str, clone: Path, work: Path, out: Path) -> Mutant:
    """Steps 1 to 4 of part 1 for one fix."""
    files = changed_files(project, clone, commit)
    own = own_tests(project, clone, commit)
    before = checkout(clone, work, commit, "before", f"{commit}^")
    folders = older_folders(project, clone, commit, before)
    older = checkout(clone, work, commit, "after-older-tests", commit)
    git(
        older,
        "restore",
        "--staged",
        "--worktree",
        "--source",
        f"{commit}^",
        "--",
        *whole_folders(own),
    )
    after = checkout(clone, work, commit, "after", commit)
    diffs = {
        name: git(clone, "diff", "--unified=0", f"{commit}^", commit, "--", name) for name in files
    }
    old_lines: dict[str, set[int]] = {name: set() for name in files}
    new_lines: dict[str, set[int]] = {name: set() for name in files}
    for name, diff in diffs.items():
        for start, size, new_start, new_size in hunks(diff):
            old_lines[name].update(range(start, start + size))
            new_lines[name].update(range(new_start, new_start + new_size))
    result: Mutant = {}

    def step(
        name: str, folder: Path, paths: Sequence[str], changed: dict[str, set[int]], mark: bool
    ) -> list[Mutant]:
        prepare(project, folder, version)
        wanted = work / f"{name}-tests.json"
        result[f"{name}_tests"] = passing(project, folder, paths, wanted)
        report = out / f"{name}.json"
        lines = write_lines(folder, changed, work / f"{name}-lines.json")
        if not mark:
            return mutate(project, folder, files, wanted, report, lines=lines)
        found, result["reach_known"] = mutate_marked(
            project, folder, files, wanted, report, lines=lines
        )
        return found

    first = step("before", before, folders, old_lines, True)
    second = step("older", older, folders, new_lines, False)
    third = step("own", after, own, new_lines, False)
    rows = []
    for name, diff in diffs.items():
        texts = [(folder / name).read_text(encoding="utf-8") for folder in (before, after)]
        mine = [[m for m in found if m["file"] == name] for found in (first, second, third)]
        places = kept(diff, texts[0], texts[1])
        with_own = {(m["line"], m["start"], m["kind"], m["replacement"]): m for m in mine[2]}
        for mutant, same in pair(mine[0], mine[1], places):
            row = {**mutant, "before": mutant["status"]}
            del row["status"]
            if same:
                row |= {"line_after": same["line"], "code_after": same["code"]}
                row["older"] = same["status"]
                key = same["line"], same["start"], same["kind"], same["replacement"]
                row["own"] = with_own[key]["status"]
            row["linked"] = linked(row["before"], row.get("older"), row.get("own"))
            rows.append(row)
    result["reached"] = reached(first, result["reach_known"])
    result["in_both"] = sum("older" in row for row in rows)
    result["linked"] = sum(row["linked"] for row in rows)
    return {**result, "mutants": rows}


def reached(mutants: Sequence[Mutant], known: bool) -> str:
    """Whether the older tests run the lines the fix changed."""
    if not mutants:
        return "unknown: no mutant on these lines"
    if not known:
        return "unknown: coverage analysis failed"
    missed = sum(mutant["status"] == "NoCoverage" for mutant in mutants)
    return "yes" if not missed else "no" if missed == len(mutants) else "in part"


def whole(
    project: Project, commit: str, version: str, clone: Path, work: Path, out: Path, shard: str
) -> Mutant:
    """Step 5 of part 1 for one fix, or one job's share of it."""
    folder = checkout(clone, work, commit, "before", f"{commit}^")
    prepare(project, folder, version)
    folders = older_folders(project, clone, commit, folder)
    wanted = work / "before-tests.json"
    result: Mutant = {"before_tests": passing(project, folder, folders, wanted)}
    # GM-169 probe: only the line whose mutants loop without end while they fill an array.
    name = "addons/gdUnit4/src/core/parameters/GdCallableParameterSetResolver.gd"
    line = (folder / name).read_text(encoding="utf-8").split("\n")[96]
    if line.strip() != "i += 1":
        raise CannotRun(f"line 97 is {line!r}")
    lines = write_lines(folder, {name: {97}}, work / "lines.json")
    mutants, result["reach_known"] = mutate_marked(
        project, folder, [name], wanted, out / "file.json", lines=lines
    )
    result["mutants"] = mutants
    counts = Counter((mutant["file"], mutant["status"]) for mutant in mutants)
    result["counts"] = {f"{name} {status}": n for (name, status), n in sorted(counts.items())}
    result["survivors"] = sum(mutant["status"] in MISSED for mutant in mutants)
    return result


def plan(rows: list[dict[str, str]], only: str, part: str) -> list[dict[str, str]]:
    """The jobs: one per bug for the linked mutants, and one per shard of its whole files."""
    jobs = []
    for row in rows:
        project, commit = row["project"], row["commit"]
        if row["skipped"] or only not in ("all", project):
            continue
        job = {"project": project, "commit": commit, "godot": row["godot"]}
        job |= {"release": GODOT[row["godot"]], "dotnet": str(project == DOTNET).lower()}
        name = f"{project.split('/')[1]}-{commit[:10]}"
        count = SHARDS[project]
        if part in ("all", "link"):
            jobs.append({**job, "part": "link", "shard": "", "name": f"{name}-link"})
        if part in ("all", "file"):
            for k in range(1, count + 1):
                share = {"part": "file", "shard": f"{k}/{count}", "name": f"{name}-file-{k}"}
                jobs.append({**job, **share})
    return jobs


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[0] == "plan":
        with Path(argv[1]).open(encoding="utf-8", newline="") as file:
            print(json.dumps({"include": plan(list(csv.DictReader(file)), argv[2], argv[3])}))
        return 0
    if len(argv) == 3 and argv[0] == "tests":
        # gdmutant starts this in its copy of the project.
        return run_tests(argv[1], Path(argv[2]), Path.cwd())
    if len(argv) > 2 and argv[0] == "lines":
        return gdmutant_on_lines(Path(argv[1]), argv[2:])
    if (argv[:1], len(argv)) not in ((["link"], 7), (["file"], 8)):
        print(__doc__, file=sys.stderr)
        return 2
    project = next(project for project in PROJECTS if project.repo == argv[1])
    commit, version = argv[2], argv[3]
    clone, work, out = (Path(name).resolve() for name in argv[4:7])
    start = time.monotonic()
    result: Mutant = {"project": project.repo, "commit": commit, "part": argv[0]}
    try:
        if argv[0] == "link":
            result |= link(project, commit, version, clone, work, out)
        else:
            result["shard"] = argv[7]
            result |= whole(project, commit, version, clone, work, out, argv[7])
    except BuildError:
        result["reason"] = "the C# code does not build"
    except CannotRun as error:
        result["reason"] = str(error)
    result["minutes"] = round((time.monotonic() - start) / 60, 1)
    text = json.dumps(result, indent=1)
    (out / "result.json").write_text(text, encoding="utf-8")
    print(f"RESULT {json.dumps(result)}", flush=True)
    return 1 if "reason" in result else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
