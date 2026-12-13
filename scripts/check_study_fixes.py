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
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from itertools import groupby
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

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
#: Its add-on calls its own C# code whenever the project holds a C# project file, and it does.
DOTNET = "nathanhoad/godot_dialogue_manager"
COLUMNS = ("project", "commit", "godot", "verdict", "reason", "fix_tests", "older_passed")
COLUMNS += ("older_failed", "older_unsteady", "seconds")
RUNS = 3
_LIMIT = 900
_EDITOR_LIMIT = 120
#: "test/unit/a.gd" is in the test folder "test", which also holds scenes the tests load.
_WHOLE_TEST_FOLDER = re.compile(r"(?:.*?/)??test[^/]*")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
#: Characters no XML file may hold, and a message GUT wrote into its report as it stood.
_NOT_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_RAW_MESSAGE = re.compile(r'(message="(?:failed|pending)">)(.*?)(?=</(?:failure|skipped)>)', re.S)

#: Far more lines than a working run prints. A bug that printed errors in an endless loop took down
#: the runner with everything kept in memory, and the fixes after it went unchecked.
_MOST_LINES = 1_000_000


class BuildError(Exception):
    """A project's C# code did not build, so its tests would fail for that reason alone."""


#: What one run of a suite reported: each test's name and "pass", "fail" or "skip".
Outcomes = dict[str, str]


def godot(
    work: Path, *args: str, until: str | None = None, limit: float = _LIMIT, screen: bool = False
) -> str:
    """Godot's output. It is stopped at the time limit, at `_MOST_LINES`, or at a line holding
    `until`.

    With `screen` it opens a window, on the virtual screen the workflow starts this script with, and
    runs under Godot's debugger. The debugger stops at each script error and waits for a command, so
    it is always told to continue.
    """
    window = ["--display-driver", "x11", "--rendering-driver", "opengl3"]
    window += ["--audio-driver", "Dummy", "-d"]
    with tempfile.TemporaryFile() as commands:
        commands.write(b"c\n" * 100_000)
        commands.seek(0)
        process = subprocess.Popen(
            ["godot", *(window if screen else ["--headless"]), "--path", str(work), *args],
            stdin=commands if screen else subprocess.DEVNULL,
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
            if (until and until in line) or len(lines) == _MOST_LINES:
                break
    finally:
        timer.cancel()
        process.kill()
        process.wait()
    errors = [line for line in lines[:-15] if "SCRIPT ERROR" in line]
    print("".join(errors[:20] + lines[-15:]), flush=True)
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


def parse(report: str) -> ElementTree.Element:
    """The report's XML. GUT before 9.4 does not escape a message, so one that names a node, such
    as `<Node#123>`, breaks the report. So does a control character in any tool's message."""
    try:
        return ElementTree.fromstring(report)
    except ElementTree.ParseError:
        fixed = _RAW_MESSAGE.sub(lambda found: found[1] + escape(found[2]), report)
        fixed = _NOT_XML.sub("", fixed)
    try:
        return ElementTree.fromstring(fixed)
    except ElementTree.ParseError as error:
        # Not `splitlines`: a report cut off after a line break fails on the empty line after it.
        line = fixed.split("\n")[error.position[0] - 1]
        print(f"report line {error.position[0]}: {line!r}")
        raise


def merged(outcomes: Outcomes, name: str, result: str) -> str:
    """The result of a test listed more than once: a failure anywhere is a failure."""
    return "fail" if outcomes.get(name) == "fail" else result


def junit(report: Path) -> Outcomes:
    """The outcomes in a JUnit report. A test listed twice passes only if each entry did.

    gdUnit4 can retry a failed test. It lists the failure of one that then passed, but counts it as
    flaky and not as a failure, so in a suite with no counted failure every test passed.
    """
    outcomes: Outcomes = {}
    if not report.is_file():
        return outcomes
    for suite in parse(report.read_text(encoding="utf-8", errors="replace")).iter("testsuite"):
        counted = [suite.get(name) for name in ("flaky", "failures", "errors")]
        retried = counted[0] not in (None, "0") and counted[1:] == ["0", "0"]
        for case in suite.findall("testcase"):
            name = f"{suite.get('name')}::{case.get('name')}"
            failed = case.find("failure") is not None or case.find("error") is not None
            failed = failed and not retried
            result = "fail" if failed else "skip" if case.find("skipped") is not None else "pass"
            outcomes[name] = merged(outcomes, name, result)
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
    files = [f"res://{path}" for path in paths if path.endswith(".gd")]
    folders = [f"res://{path}" for path in paths if not path.endswith(".gd")]
    # Some commits between two releases ignore `-gtest`, so the settings file names the tests too.
    # The rest is GUT's own file. One of its tests waits for a click unless that says not to.
    settings = json.loads((work / ".gutconfig.json").read_text(encoding="utf-8"))
    settings |= {"tests": files, "dirs": folders, "include_subdirs": True}
    (work / "study-config.json").write_text(json.dumps(settings), encoding="utf-8")
    config = "-gconfig=res://study-config.json"
    chosen = [f"-gtest={','.join(files)}"]
    if not files:
        chosen = [f"-gdir={','.join(folders)}", "-ginclude_subdirs"]
    command = ["-s", "res://addons/gut/gut_cmdln.gd", config, *chosen, "-gexit"]
    godot(work, *command, "-gjunit_xml_file=res://study-results.xml")
    return junit(report)


def run_gdunit4(work: Path, paths: Sequence[str]) -> Outcomes:
    tool = work / "addons/gdUnit4"
    source = "".join(
        path.read_text(encoding="utf-8", errors="replace") for path in sorted(tool.rglob("*.gd"))
    )
    # Older versions find no test at all when `-a` is given twice, so each path gets its own run.
    alone = "cb_m.callv(cmd.arguments())" in source
    outcomes: Outcomes = {}
    for batch in [[path] for path in paths] if alone else [list(paths)]:
        for old in work.glob("reports/**/results.xml"):
            old.unlink()
        chosen = [flag for path in batch for flag in ("-a", f"res://{path}")]
        command = ["-s", "res://addons/gdUnit4/bin/GdUnitCmdTool.gd", *chosen, "-c", "-rc", "1"]
        # gdUnit4's own script runs the tests like this. Its tests of mouse, window and line numbers
        # fail without a screen or the debugger, and older versions refuse to run headless.
        godot(work, *command, screen=True)
        for report in work.glob("reports/**/results.xml"):
            for name, result in junit(report).items():
                outcomes[name] = merged(outcomes, name, result)
    return outcomes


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
    for name in sorted(failed | unsteady):
        print(f"older test not passing: {name}: {[run.get(name) for run in runs]}", flush=True)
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


def checkout(clone: Path, work: Path, commit: str, name: str, revision: str) -> Path:
    """A new folder holding the project at `revision`, named after the fix and the state."""
    folder = work / f"{commit[:12]}-{name}"
    git(clone, "worktree", "add", "--quiet", "--detach", str(folder.resolve()), revision)
    return folder


def prepare(project: Project, folder: Path, version: str) -> None:
    """Build what a fresh checkout lacks before its tests can run."""
    if project.repo == DOTNET:
        for code in folder.glob("*.csproj"):
            try:
                subprocess.run(["dotnet", "build", str(code)], check=True, timeout=_LIMIT)
            except subprocess.SubprocessError as error:
                raise BuildError from error
    import_project(folder, version)


def own_tests(project: Project, clone: Path, commit: str) -> list[str]:
    """The scripts in the project's test folders that the fix adds or changes."""
    listed = git(clone, "diff", "--no-renames", "--diff-filter=AM", "--name-only", f"{commit}^!")
    own = [name for name in listed.split("\n") if name.endswith(".gd")]
    return [name for name in own if name.startswith(project.tests)]


def whole_folders(own: Sequence[str]) -> list[str]:
    """The test folders that hold these test files."""
    return sorted({_WHOLE_TEST_FOLDER.match(path)[0] for path in own})  # type: ignore[index]


def check(project: Project, commit: str, version: str, clone: Path, work: Path) -> dict[str, str]:
    run = RUNNERS[project.repo]

    def repeat(folder: Path, paths: Sequence[str]) -> list[Outcomes]:
        prepare(project, folder, version)
        runs: list[Outcomes] = []
        # A run that reports no test settles it, since all three must agree. It may have hung until
        # the time limit, so it is not repeated.
        while len(runs) < RUNS and all(runs):
            runs.append(run(folder, paths))
        return runs

    own = own_tests(project, clone, commit)
    if not own:
        return {"verdict": "dropped", "reason": "the fix only deletes tests"}
    folders = test_folders(project, clone, f"{commit}^")
    own = [name for name in own if name.startswith(tuple(folders))]
    if not own:
        return {"verdict": "dropped", "reason": "the fix's tests are outside the folders GUT ran"}
    # Every file of the test folder comes along, since a new test may need a new scene.
    mixed = checkout(clone, work, commit, "before", f"{commit}^")
    git(mixed, "checkout", "--quiet", commit, "--", *whole_folders(own))

    def older() -> list[Outcomes]:
        folder = checkout(clone, work, commit, "older", f"{commit}^")
        return repeat(folder, [name.rstrip("/") for name in folders if (folder / name).is_dir()])

    after = checkout(clone, work, commit, "after", commit)
    return judge(repeat(after, own), repeat(mixed, own), older)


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
            job["dotnet"] = "true" if project == DOTNET else "false"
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
            try:
                result = check(project, row["commit"], version, clone, work)
            except ElementTree.ParseError as error:
                result = {"verdict": "dropped", "reason": f"a test report is not XML: {error}"}
            except BuildError:
                result = {"verdict": "dropped", "reason": "the C# code does not build"}
            seconds = str(round(time.monotonic() - start))
            named = {"project": repo, "commit": row["commit"], "godot": version}
            writer.writerow({**named, **result, "seconds": seconds})
            file.flush()
            print(f"{row['commit']}: {result['verdict']} {result['reason']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
