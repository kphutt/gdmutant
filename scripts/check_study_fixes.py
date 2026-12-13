"""Check the listed bug fixes by running their tests, on GitHub's runners only.

It takes the fixes `list_study_fixes.py` marked "to check" and applies the rest of the rule in
docs/design/bug-finding-study.md. Each state of the project runs three times:

1. the fix's own test files, on the code after the fix;
2. the same files, on the code before the fix. At least one test must pass all three times after
   and fail all three times before. A test that does not run at all before, because its file does
   not load, has not failed, so it does not count;
3. the older tests, on the code before the fix. All must pass all three times.

This runs other projects' code, so never run it on your own machine.

Usage: python scripts/check_study_fixes.py plan <list .csv> <project or "all"> <fixes per job>
       python scripts/check_study_fixes.py check <list .csv> <project> <godot> <skip> <take>
                                                 <clone> <work folder> <output .csv>
"""

from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from itertools import groupby
from pathlib import Path
from xml.etree import ElementTree

from list_study_fixes import PROJECTS, Project, git

#: The newest patch release of each Godot version the list names.
GODOT = {
    "4.0": "4.0.4",
    "4.1": "4.1.4",
    "4.2": "4.2.2",
    "4.3": "4.3.0",
    "4.4": "4.4.1",
    "4.5": "4.5.2",
    "4.6": "4.6.3",
    "4.7": "4.7.2",
}
COLUMNS = ("project", "commit", "godot", "verdict", "reason", "fix_tests", "older_passed")
COLUMNS += ("older_failed", "older_unsteady", "seconds")
RUNS = 3
_LIMIT = 900
_EDITOR_LIMIT = 120
#: "test/unit/a.gd" is in the test folder "test", which also holds scenes the tests load.
_WHOLE_TEST_FOLDER = re.compile(r"(?:.*?/)??test[^/]*")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

#: What one run of a suite reported: each test's name and "pass", "fail" or "skip".
Outcomes = dict[str, str]


def godot(
    work: Path, *args: str, until: str | None = None, limit: float = _LIMIT, screen: bool = False
) -> str:
    """Godot's output. It is stopped at the time limit, or at a line holding `until`.

    With `screen` it opens a window, on the virtual screen the workflow starts this script with.
    """
    window = ["--display-driver", "x11", "--rendering-driver", "opengl3"]
    window += ["--audio-driver", "Dummy"]
    process = subprocess.Popen(
        ["godot", *(window if screen else ["--headless"]), "--path", str(work), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    timer = threading.Timer(limit, process.kill)
    timer.start()
    lines = []
    try:
        assert process.stdout
        for line in process.stdout:
            lines.append(_ANSI.sub("", line))
            if until and until in line:
                break
    finally:
        timer.cancel()
        process.kill()
        process.wait()
    print("".join(lines[-15:]), flush=True)
    return "".join(lines)


def import_project(work: Path, version: str) -> None:
    """Build the class and resource cache a fresh checkout lacks.

    Godot 4.2.2 added `--import`. Before that, `--quit` stops the editor before its scan ends
    (https://github.com/godotengine/godot/issues/77508), and 4.0 has no option to wait longer. So
    the editor is stopped after a time that is ample for these small projects.
    """
    if int(version.split(".")[1]) >= 2:
        godot(work, "--import")
    else:
        godot(work, "--editor", limit=_EDITOR_LIMIT)


def junit(report: Path) -> Outcomes:
    """The outcomes in a JUnit report. A test listed twice passes only if each entry did."""
    outcomes: Outcomes = {}
    if not report.is_file():
        return outcomes
    for suite in ElementTree.fromstring(report.read_text(encoding="utf-8")).iter("testsuite"):
        for case in suite.findall("testcase"):
            name = f"{suite.get('name')}::{case.get('name')}"
            failed = case.find("failure") is not None or case.find("error") is not None
            result = "fail" if failed else "skip" if case.find("skipped") is not None else "pass"
            outcomes[name] = "fail" if outcomes.get(name) == "fail" else result
    return outcomes


def printed(output: str) -> Outcomes:
    """The outcomes of Godot Dialogue Manager's own runner, which names each test after it ran.

    It has no failed state. A failed `assert` only prints a script error, so an error since the
    last name belongs to the test named next.
    """
    outcomes: Outcomes = {}
    suite, failed = "", False
    for line in output.splitlines():
        if "SCRIPT ERROR" in line:
            failed = True
        elif line.startswith("\to "):
            outcomes[f"{suite}::{line[3:].strip()}"] = "fail" if failed else "pass"
            failed = False
        elif line.strip() and line == line.upper():
            suite = line.strip()
    return outcomes


def run_gut(work: Path, paths: Sequence[str]) -> Outcomes:
    report = work / "study-results.xml"
    report.unlink(missing_ok=True)
    # The project's own settings stay out. Older versions stop when no settings file is named.
    (work / "study-config.json").write_text("{}", encoding="utf-8")
    config = "-gconfig=res://study-config.json"
    files = ",".join(f"res://{path}" for path in paths if path.endswith(".gd"))
    folders = ",".join(f"res://{path}" for path in paths if not path.endswith(".gd"))
    chosen = [f"-gtest={files}"] if files else [f"-gdir={folders}", "-ginclude_subdirs"]
    command = ["-s", "res://addons/gut/gut_cmdln.gd", config, *chosen, "-gexit"]
    godot(work, *command, "-gjunit_xml_file=res://study-results.xml")
    return junit(report)


def run_gdunit4(work: Path, paths: Sequence[str]) -> Outcomes:
    for old in work.glob("reports/**/results.xml"):
        old.unlink()
    tool = work / "addons/gdUnit4"
    # Older versions refuse to run without a screen, and stop at an option they don't know.
    scripts = (path.read_text(encoding="utf-8", errors="replace") for path in tool.rglob("*.gd"))
    headless = any("--ignoreHeadlessMode" in script for script in scripts)
    chosen = [flag for path in paths for flag in ("-a", f"res://{path}")]
    command = ["-s", "res://addons/gdUnit4/bin/GdUnitCmdTool.gd", *chosen, "-c", "-rc", "1"]
    if headless:
        godot(work, *command, "--ignoreHeadlessMode")
    else:
        godot(work, *command, screen=True)
    return next((junit(report) for report in work.glob("reports/**/results.xml")), {})


def run_dialogue_manager(work: Path, paths: Sequence[str]) -> Outcomes:
    """Its runner is the project's main scene, which always runs every test file."""
    return printed(godot(work, until=" assertions in "))


Runner = Callable[[Path, Sequence[str]], Outcomes]
RUNNERS: dict[str, Runner] = {
    "bitbrain/beehave": run_gdunit4,
    "bitwes/Gut": run_gut,
    "MikeSchulze/gdUnit4": run_gdunit4,
    "nathanhoad/godot_dialogue_manager": run_dialogue_manager,
}


def steady(runs: Sequence[Outcomes], outcome: str) -> set[str]:
    """The tests with this outcome in every run."""
    return set.intersection(*({name for name in run if run[name] == outcome} for run in runs))


def judge(
    after: Sequence[Outcomes], before: Sequence[Outcomes], older: Callable[[], list[Outcomes]]
) -> dict[str, str]:
    """The verdict on one fix. The older tests are slow, so they run only when the fix's own
    tests hold up."""
    fixed = steady(after, "pass")
    if not fixed:
        # No test at all may mean the setup is wrong, so it reads differently.
        reason = "no test of the fix passes" if any(after) else "the fix's tests do not run"
        return {"verdict": "dropped", "reason": f"{reason} after it"}
    found = fixed & steady(before, "fail")
    if not found:
        ran = set().union(*before)
        missing = not fixed & ran
        reason = "the fix's tests do not run" if missing else "no test of the fix fails"
        return {"verdict": "dropped", "reason": f"{reason} before it"}
    runs = older()
    names = set().union(*runs)
    failed = steady(runs, "fail")
    unsteady = {name for name in names if len({run.get(name) for run in runs}) > 1}
    row = {
        "fix_tests": " | ".join(sorted(found)),
        "older_passed": str(len(steady(runs, "pass"))),
        "older_failed": str(len(failed)),
        "older_unsteady": str(len(unsteady)),
    }
    if not steady(runs, "pass"):
        return {**row, "verdict": "dropped", "reason": "no older test runs"}
    if unsteady:
        return {**row, "verdict": "dropped", "reason": "the older tests are not steady"}
    if failed:
        return {**row, "verdict": "dropped", "reason": "an older test fails"}
    return {**row, "verdict": "qualifies", "reason": ""}


def test_folders(project: Project, clone: Path, before: str) -> list[str]:
    """The folders whose tests count, each ending in "/". GUT's own settings name them, since it
    ran only some of its tests while it moved to Godot 4."""
    if project.repo == "bitwes/Gut":
        dirs = json.loads(git(clone, "show", f"{before}:.gutconfig.json"))["dirs"]
        return [name.removeprefix("res://").rstrip("/") + "/" for name in dirs]
    return list(project.tests)


def check(project: Project, commit: str, version: str, clone: Path, work: Path) -> dict[str, str]:
    run = RUNNERS[project.repo]

    def state(name: str, revision: str) -> Path:
        folder = work / f"{commit[:12]}-{name}"
        git(clone, "worktree", "add", "--quiet", "--detach", str(folder.resolve()), revision)
        return folder

    def repeat(folder: Path, paths: Sequence[str]) -> list[Outcomes]:
        import_project(folder, version)
        return [run(folder, paths) for _ in range(RUNS)]

    listed = git(clone, "diff", "--no-renames", "--diff-filter=AM", "--name-only", f"{commit}^!")
    own = [name for name in listed.split("\n") if name.endswith(".gd")]
    own = [name for name in own if name.startswith(project.tests)]
    if not own:
        return {"verdict": "dropped", "reason": "the fix only deletes tests"}
    folders = test_folders(project, clone, f"{commit}^")
    own = [name for name in own if name.startswith(tuple(folders))]
    if not own:
        return {"verdict": "dropped", "reason": "the fix's tests are outside the folders GUT ran"}
    # Every file of the test folder comes along, since a new test may need a new scene.
    mixed = state("before", f"{commit}^")
    whole = {_WHOLE_TEST_FOLDER.match(path)[0] for path in own}  # type: ignore[index]
    git(mixed, "checkout", "--quiet", commit, "--", *sorted(whole))

    def older() -> list[Outcomes]:
        folder = state("older", f"{commit}^")
        return repeat(folder, [name.rstrip("/") for name in folders if (folder / name).is_dir()])

    return judge(repeat(state("after", commit), own), repeat(mixed, own), older)


def to_check(listing: Path) -> list[dict[str, str]]:
    with listing.open(encoding="utf-8", newline="") as file:
        return [row for row in csv.DictReader(file) if row["verdict"] == "to check"]


def plan(rows: list[dict[str, str]], only: str, per_job: int) -> list[dict[str, str]]:
    """The jobs: up to `per_job` fixes each, all from one project and one Godot version."""

    def key(row: dict[str, str]) -> tuple[str, str]:
        return row["project"], row["godot"]

    jobs = []
    for (project, version), group in groupby(sorted(rows, key=key), key=key):
        if only not in ("all", project):
            continue
        for skip in range(0, len(list(group)), per_job):
            name = f"{project.split('/')[1]}-{version}-{skip}"
            job = {"project": project, "godot": version, "release": GODOT[version]}
            jobs.append({**job, "skip": str(skip), "take": str(per_job), "name": name})
    return jobs


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[0] == "plan":
        print(json.dumps({"include": plan(to_check(Path(argv[1])), argv[2], int(argv[3]))}))
        return 0
    if len(argv) != 9 or argv[0] != "check":
        print(__doc__, file=sys.stderr)
        return 2
    repo, version, skip, take = argv[2], argv[3], int(argv[4]), int(argv[5])
    clone, work, output = map(Path, argv[6:])
    project = next(project for project in PROJECTS if project.repo == repo)
    mine = [
        row for row in to_check(Path(argv[1])) if (row["project"], row["godot"]) == (repo, version)
    ][skip : skip + take]
    if not mine:
        print(f"no fix to check for {repo} on Godot {version} from {skip}", file=sys.stderr)
        return 2
    with output.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, COLUMNS, lineterminator="\n", restval="")
        writer.writeheader()
        for row in mine:
            start = time.monotonic()
            result = check(project, row["commit"], version, clone, work)
            seconds = str(round(time.monotonic() - start))
            named = {"project": repo, "commit": row["commit"], "godot": version}
            writer.writerow({**named, **result, "seconds": seconds})
            file.flush()
            print(f"{row['commit']}: {result['verdict']} {result['reason']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
