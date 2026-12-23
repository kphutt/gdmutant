"""`scripts/run_study_part1.py` runs gdmutant on the study's pilot bugs, and `study-part1.yml` runs
it on other projects' code. Nothing here starts Godot or another project's code."""

from __future__ import annotations

import csv
import json
import re
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from template_cache import copy_of_template

from gdmutant.cli import main as gdmutant_main

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "run_study_part1.py").is_file():
    pytest.skip(
        "scripts/ is not in the sdist, so there is nothing to load", allow_module_level=True
    )
sys.path.insert(0, str(REPO / "scripts"))
import run_study_part1 as part1  # noqa: E402

PILOT = REPO / "docs" / "data" / "study-pilot.csv"
_WORKFLOW = (REPO / ".github/workflows/study-part1.yml").read_text(encoding="utf-8")
_JOB = yaml.safe_load(_WORKFLOW)
DOTNET = part1.DOTNET
SOURCE = "addons/dialogue_manager/a.gd"
#: The fix turns `a > 3` into `a > 3 or b`, and moves it down a line.
BEFORE = "func f(a: int, b: bool) -> bool:\n\treturn a > 3\n"
AFTER = "func f(a: int, b: bool) -> bool:\n\t# Fixed.\n\treturn a > 3 or b\n"
#: The fix changes this one too. No test reads it, and one of its mutants is gone afterwards.
OTHER = "addons/dialogue_manager/b.gd"
OTHER_BEFORE = "func g(a: int, b: bool) -> bool:\n\treturn a < 5 and b\n"
OTHER_AFTER = "func g(a: int, b: bool) -> bool:\n\treturn a < 5\n"
#: And this one, which repeats a line. Read from before to after, the fix keeps the first print(1),
#: on line 4. Git's diff the other way says line 4 changed.
TWICE = "addons/dialogue_manager/c.gd"
TWICE_BEFORE = "func h() -> void:\n\n\n\tprint(1)\n\tpass\n\tprint(2)\n\tprint(1)\n"
TWICE_AFTER = "func h() -> void:\n\tprint(1)\n\n\tpass\n"


def _git(folder: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false"]
    done = subprocess.run(
        ["git", "-C", str(folder), *who, *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(clone: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (clone / name).parent.mkdir(parents=True, exist_ok=True)
        (clone / name).write_text(text, encoding="utf-8", newline="\n")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-qm", "change")


@pytest.fixture
def fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A project with one fix, a fake suite, and gdmutant run inside this process."""
    clone, work, out = (tmp_path / name for name in ("clone", "work", "out"))
    for folder in (work, out):
        folder.mkdir()

    def build(folder: Path) -> str:
        older = {SOURCE: BEFORE, OTHER: OTHER_BEFORE, TWICE: TWICE_BEFORE}
        _git(folder, "init", "-q")
        _commit(folder, {**older, "tests/test_a.gd": "older", "project.godot": ""})
        after = {SOURCE: AFTER, OTHER: OTHER_AFTER, TWICE: TWICE_AFTER}
        _commit(folder, {**after, "tests/test_a.gd": "new"})
        return _git(folder, "rev-parse", "HEAD")

    commit = copy_of_template(clone, "test_run_study_part1 fix", build)

    def suite(folder: Path, paths: Any) -> dict[str, str]:
        # The older tests catch only a changed number. The fix's own test also catches `>=`.
        code = (folder / SOURCE).read_text(encoding="utf-8")
        new = (folder / "tests/test_a.gd").read_text(encoding="utf-8") == "new"
        outcomes = {"older": "pass" if " 3" in code else "fail"}
        return outcomes | ({"new": "pass" if "a > 3 or b" in code else "fail"} if new else {})

    monkeypatch.setitem(part1.RUNNERS, DOTNET, suite)
    monkeypatch.setattr(part1, "prepare", lambda *args: None)
    real = subprocess.run

    def run(command: list[str], **options: Any) -> Any:
        if "--coverage-analysis" in command:
            return subprocess.CompletedProcess(command, 1)
        if command[1:3] == ["-m", "gdmutant.cli"]:
            return subprocess.CompletedProcess(command, gdmutant_main(command[3:]))
        if command[1:3] == [str(Path(part1.__file__).resolve()), "lines"]:
            return subprocess.CompletedProcess(command, part1.main(command[2:]))
        return real(command, **options)

    monkeypatch.setattr(part1.subprocess, "run", run)

    def in_process(self: Any, project_dir: str, timeout: float | None = None) -> Any:
        asked = shlex.split(self.command) if isinstance(self.command, str) else list(self.command)
        assert asked[1:4] == [str(Path(part1.__file__).resolve()), "tests", DOTNET]
        failed = part1.run_tests(asked[3], Path(asked[4]), Path(project_dir))
        return SuiteResult(tests=1, failures=failed, errors=0)

    from gdmutant.engine.runner import CommandRunner, SuiteResult

    monkeypatch.setattr(CommandRunner, "run", in_process)
    return clone, work, out, commit


def _result(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    lines = capsys.readouterr().out.splitlines()
    (line,) = [line for line in lines if line.startswith("RESULT ")]
    result: dict[str, Any] = json.loads(line.removeprefix("RESULT "))
    return result


def test_a_mutant_the_fixs_own_test_catches_is_linked(
    fix: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    clone, work, out, commit = fix
    argv = ["link", DOTNET, commit, "4.3", str(clone), str(work), str(out)]
    assert part1.main(argv) == 0
    result = _result(capsys)
    assert json.loads((out / "result.json").read_text(encoding="utf-8")) == result
    assert (result["project"], result["commit"], result["part"]) == (DOTNET, commit, "link")
    assert [result[f"{name}_tests"] for name in ("before", "older", "own")] == [1, 1, 2]
    assert [(row["file"], "older" in row) for row in result["mutants"]] == [
        *[(SOURCE, True)] * 3,
        *[(OTHER, True)] * 3,
        (OTHER, False),
        *[(TWICE, False)] * 6,
    ]
    twice = Counter(row["line"] for row in result["mutants"] if row["file"] == TWICE)
    assert twice == {6: 3, 7: 3}
    # Every step keeps to the lines the fix changed, or a bug could run past the time limit.
    for name, count in {"before": 13, "older": 7, "own": 7}.items():
        files = json.loads((out / f"{name}.json").read_text(encoding="utf-8"))["files"]
        assert sum(len(entry["mutants"]) for entry in files.values()) == count
    assert (result["in_both"], result["linked"]) == (6, 1)
    paths = {"before": ["tests"], "older": ["tests"], "own": ["tests/test_a.gd"]}
    for name, wanted in paths.items():
        asked = json.loads((work / f"{name}-tests.json").read_text(encoding="utf-8"))
        assert asked["paths"] == wanted
    assert result["reached"] == "unknown: coverage analysis failed"
    (linked,) = [row for row in result["mutants"] if row["linked"]]
    assert linked == {
        "file": SOURCE,
        "line": 2,
        "start": 11,
        "end": 12,
        "code": "return a > 3",
        "kind": "comparison",
        "original": ">",
        "replacement": ">=",
        "before": "Survived",
        "line_after": 3,
        "code_after": "return a > 3 or b",
        "older": "Survived",
        "own": "Killed",
        "linked": True,
    }


def test_the_whole_file_run_counts_what_a_person_would_read(
    fix: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    clone, work, out, commit = fix
    total: Counter[str] = Counter()
    for shard in ("1/2", "2/2"):
        place = [work / shard[0], out / shard[0]]
        for folder in place:
            folder.mkdir()
        argv = ["file", DOTNET, commit, "4.3", str(clone), *map(str, place), shard]
        assert part1.main(argv) == 0
        result = _result(capsys)
        assert (result["shard"], result["before_tests"]) == (shard, 1)
        survived = [n for name, n in result["counts"].items() if name.endswith("Survived")]
        assert result["survivors"] == sum(survived)
        assert sum(result["counts"].values()) == 8
        total.update(result["counts"])
    assert total == {
        f"{SOURCE} Killed": 2,
        f"{SOURCE} Survived": 1,
        f"{OTHER} Survived": 4,
        f"{TWICE} Survived": 9,
    }


@pytest.mark.parametrize("part", ["link", "file"])
@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        (part1.CannotRun("no test passes"), "no test passes"),
        (part1.BuildError(), "the C# code does not build"),
    ],
)
def test_a_bug_that_cannot_run_keeps_its_reason(
    part: str,
    problem: Exception,
    reason: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: Any) -> None:
        raise problem

    monkeypatch.setattr(part1, "link" if part == "link" else "whole", fail)
    monkeypatch.setattr(part1, "time", SimpleNamespace(monotonic=iter([30.0, 120.0]).__next__))
    argv = [part, DOTNET, "abc", "4.3", *[str(tmp_path)] * 3, *["1/1"] * (part == "file")]
    assert part1.main(argv) == 1
    result = _result(capsys)
    assert (result["commit"], result["reason"], result["minutes"]) == ("abc", reason, 1.5)


@pytest.mark.parametrize(
    ("outcomes", "passing", "code"),
    [
        ({"a": "pass", "b": "pass", "c": "fail"}, ["a", "b"], 0),
        ({"a": "pass", "b": "fail"}, ["a", "b"], 1),
        ({"a": "pass", "b": "skip"}, ["a", "b"], 1),
        ({"a": "pass"}, ["a", "b"], 1),
        ({"a": "pass"}, [], 1),
    ],
)
def test_the_suite_fails_when_a_wanted_test_does_not_pass(
    outcomes: dict[str, str],
    passing: list[str],
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def suite(folder: Path, paths: Any) -> dict[str, str]:
        assert (folder, paths) == (tmp_path, ["tests"])
        print("SCRIPT ERROR: one of the project's tests does this on purpose")
        return outcomes

    monkeypatch.setitem(part1.RUNNERS, DOTNET, suite)
    wanted = tmp_path / "wanted.json"
    wanted.write_text(json.dumps({"paths": ["tests"], "passing": passing}), encoding="utf-8")
    assert part1.run_tests(DOTNET, wanted, tmp_path) == code
    assert "SCRIPT ERROR" not in capsys.readouterr().out


def _lost(
    names: list[str],
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> list[str]:
    """What `run_tests` prints when each of `names` is lost and one other test passes."""
    monkeypatch.setitem(part1.RUNNERS, DOTNET, lambda folder, paths: {"kept": "pass"})
    wanted = folder / "wanted.json"
    asked = {"paths": ["tests"], "passing": ["kept", *names]}
    wanted.write_text(json.dumps(asked), encoding="utf-8")
    assert part1.run_tests(DOTNET, wanted, folder) == 1
    count, *lines = capsys.readouterr().out.splitlines()
    assert count == f"{len(names)} of {len(names) + 1} tests did not pass"
    return lines


def test_each_lost_test_is_named_up_to_twenty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [f"Suite::test_{n}" for n in range(21)]
    assert _lost(names[:1], tmp_path, monkeypatch, capsys) == ["  Suite::test_0"]
    twenty = [f"  {name}" for name in names[:20]]
    assert _lost(names[:20], tmp_path, monkeypatch, capsys) == twenty
    assert _lost(names, tmp_path, monkeypatch, capsys) == [*twenty, "  and 1 more"]


def test_a_lost_tests_name_cannot_change_what_gdmutant_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """gdUnit4 puts a test's arguments in its name, so a name can hold any text."""
    (line,) = _lost(["S::t(SCRIPT ERROR\n\u00e9)"], tmp_path, monkeypatch, capsys)
    assert line == r"  S::t(SCRIPT_ERROR\n\xe9)"
    # gdmutant shows the last 2,000 characters, and the count comes first.
    long = [f"{n}" * 200 for n in range(10, 40)]
    lines = _lost(long, tmp_path, monkeypatch, capsys)
    assert len("\n".join(["1000 of 1000 tests did not pass", *lines])) < 2000


def test_lost_names_share_the_room_and_a_cut_name_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two cases of one test can differ only at the end of a long name."""
    long = [f"{n}" * 45 for n in range(10, 30)]
    assert _lost(long, tmp_path, monkeypatch, capsys) == [f"  {name}" for name in long]
    longer = [f"{name}!" for name in long]
    cut = [f"  {name[:87]}..." for name in long]
    assert _lost(longer, tmp_path, monkeypatch, capsys) == cut
    assert _lost([*longer, "x"], tmp_path, monkeypatch, capsys) == [*cut, "  and 1 more"]
    assert _lost(["y" * 1800], tmp_path, monkeypatch, capsys) == ["  " + "y" * 1800]
    assert _lost(["y" * 1801], tmp_path, monkeypatch, capsys) == ["  " + "y" * 1797 + "..."]


def test_gdmutants_command_runs_the_tests_in_the_current_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(part1, "run_tests", lambda *args: seen.append(args) or 1)
    assert part1.main(["tests", DOTNET, "wanted.json"]) == 1
    assert seen == [(DOTNET, Path("wanted.json"), Path.cwd())]


def test_only_dialogue_manager_needs_the_marker_run_to_quit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "_gdmutant").mkdir()
    monkeypatch.setitem(part1.RUNNERS, "bitbrain/beehave", lambda folder, paths: {"a": "pass"})
    wanted = tmp_path / "wanted.json"
    wanted.write_text(json.dumps({"paths": [], "passing": ["a"]}), encoding="utf-8")
    assert part1.run_tests("bitbrain/beehave", wanted, tmp_path) == 0


def test_a_test_must_pass_in_every_run_to_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = iter([{"a": "pass", "b": "pass"}, {"a": "pass", "b": "pass"}, {"a": "pass"}])
    monkeypatch.setitem(part1.RUNNERS, DOTNET, lambda folder, paths: next(runs))
    (project,) = [project for project in part1.PROJECTS if project.repo == DOTNET]
    wanted = tmp_path / "wanted.json"
    assert part1.passing(project, tmp_path, ["tests"], wanted) == 1
    asked = json.loads(wanted.read_text(encoding="utf-8"))
    assert asked == {"paths": ["tests"], "passing": ["a"]}
    monkeypatch.setitem(part1.RUNNERS, DOTNET, lambda folder, paths: {"a": "fail"})
    with pytest.raises(part1.CannotRun, match="no test passes every time"):
        part1.passing(project, tmp_path, ["tests"], wanted)


@pytest.mark.parametrize(
    ("reports", "code", "left"),
    [
        # One run wrote no report, so the second run decides, whichever way it goes.
        ([{}, {"a": "pass"}, {"a": "fail"}], 0, 1),
        ([{}, {"a": "fail"}, {"a": "pass"}], 1, 1),
        # A mutant that breaks every run is caught, and no third run is tried.
        ([{}, {}, {"a": "pass"}], 1, 1),
        # A run with any result stands.
        ([{"a": "fail"}, {"a": "pass"}], 1, 1),
    ],
)
def test_a_run_that_reports_no_test_is_run_once_more(
    reports: list[dict[str, str]],
    code: int,
    left: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(part1.RUNNERS, DOTNET, lambda folder, paths: reports.pop(0))
    wanted = tmp_path / "wanted.json"
    wanted.write_text(json.dumps({"paths": ["tests"], "passing": ["a"]}), encoding="utf-8")
    assert part1.run_tests(DOTNET, wanted, tmp_path) == code
    assert len(reports) == left


def test_one_run_with_no_report_does_not_fail_the_three_clean_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports: list[dict[str, str]] = [{"a": "pass"}, {}, {"a": "pass"}, {"a": "pass"}]
    monkeypatch.setitem(part1.RUNNERS, DOTNET, lambda folder, paths: reports.pop(0))
    (project,) = [project for project in part1.PROJECTS if project.repo == DOTNET]
    assert part1.passing(project, tmp_path, ["tests"], tmp_path / "wanted.json") == 1
    assert reports == []


def test_a_suite_that_reports_nothing_twice_is_not_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports: list[dict[str, str]] = [{"a": "pass"}, {}, {}, {"a": "pass"}]
    monkeypatch.setitem(part1.RUNNERS, DOTNET, lambda folder, paths: reports.pop(0))
    (project,) = [project for project in part1.PROJECTS if project.repo == DOTNET]
    with pytest.raises(part1.CannotRun, match="no test passes every time"):
        part1.passing(project, tmp_path, ["tests"], tmp_path / "wanted.json")
    assert reports == [{"a": "pass"}]


@pytest.mark.parametrize(("code", "written"), [(1, True), (0, False)])
def test_a_failed_run_or_a_missing_report_is_not_a_result(
    code: int, written: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "report.json"
    if written:
        report.write_text('{"files": {}}', encoding="utf-8")
    done = subprocess.CompletedProcess([], code)
    monkeypatch.setattr(part1.subprocess, "run", lambda *args, **options: done)
    with pytest.raises(part1.CannotRun, match=f"exit code {code}"):
        part1.mutate(part1.PROJECTS[0], tmp_path, [], tmp_path, report)


def test_only_the_projects_own_changed_scripts_are_mutated(tmp_path: Path) -> None:
    (project,) = [project for project in part1.PROJECTS if project.repo == "MikeSchulze/gdUnit4"]
    tool = "addons/gdUnit4/"
    changed = [f"{tool}src/a.gd", f"{tool}src/a.tscn", f"{tool}test/a_test.gd", "example/a.gd"]

    def build(folder: Path) -> None:
        _git(folder, "init", "-q")
        _commit(folder, dict.fromkeys(changed, "1"))
        _commit(folder, dict.fromkeys([*changed, f"{tool}src/new.gd"], "2"))

    copy_of_template(tmp_path, "test_run_study_part1 changed files", build)
    assert part1.changed_files(project, tmp_path, "HEAD") == [f"{tool}src/a.gd"]
    assert part1.older_folders(project, tmp_path, "HEAD", tmp_path) == [f"{tool}test"]
    assert part1.older_folders(project, tmp_path, "HEAD", tmp_path / "elsewhere") == []


@pytest.mark.parametrize("before", ["Survived", "NoCoverage", "Killed", "RuntimeError"])
@pytest.mark.parametrize("older", ["Survived", "NoCoverage", "Timeout", None])
@pytest.mark.parametrize("own", ["Killed", "Timeout", "Survived", "RuntimeError", None])
def test_a_linked_mutant_is_missed_twice_and_then_caught(
    before: str, older: str | None, own: str | None
) -> None:
    missed = {"Survived", "NoCoverage"}
    wanted = before in missed and older in missed and own in {"Killed", "Timeout"}
    assert part1.linked(before, older, own) == wanted


@pytest.mark.parametrize("ends", [1, 0, 2])
def test_the_marker_run_quits_when_the_tests_are_done(
    ends: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "_gdmutant").mkdir()
    (tmp_path / "tests").mkdir()
    scene = tmp_path / "tests/tests.gd"
    start = "func _ready() -> void:\n\tvisible = false\n"
    scene.write_text(start + "\n\tvisible = true\n" * ends, encoding="utf-8")
    monkeypatch.setattr(part1, "godot", lambda work: "SUITE\n\to a\n")
    wanted = tmp_path / "wanted.json"
    wanted.write_text(json.dumps({"paths": [], "passing": ["SUITE::a"]}), encoding="utf-8")
    # Without exactly one place to quit, Godot would wait until the time limit.
    assert part1.run_tests(DOTNET, wanted, tmp_path) == (0 if ends == 1 else 1)
    quits = scene.read_text(encoding="utf-8").endswith("\tvisible = true\n\tget_tree().quit()\n")
    assert quits == (ends == 1)


def test_a_failed_marker_run_is_repeated_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, ...]] = []

    def mutate(*args: Any, lines: Path) -> list[Any]:
        assert lines == tmp_path / "lines.json"
        seen.append(args[5:])
        if "--coverage-analysis" in args and len(seen) == 2:
            raise part1.CannotRun("stopped")
        return []

    monkeypatch.setattr(part1, "mutate", mutate)
    project = part1.PROJECTS[0]
    call = (project, tmp_path, ["a.gd"], tmp_path, tmp_path, "--shard", "1/2")
    assert part1.mutate_marked(*call, lines=tmp_path / "lines.json") == ([], True)
    assert part1.mutate_marked(*call, lines=tmp_path / "lines.json") == ([], False)
    marked = ("--shard", "1/2", "--coverage-analysis", "all")
    assert seen == [marked, marked, ("--shard", "1/2")]


def _mutant(line: int, start: int, original: str, replacement: str = "x") -> dict[str, Any]:
    place = {"line": line, "start": start, "kind": "k"}
    return {**place, "original": original, "replacement": replacement}


def test_mutants_pair_only_where_the_fix_kept_the_code() -> None:
    before = "if a > 1:\n\tkeep()\nif b > 2:\n"
    after = "new()\nif not a > 1:\n\tkeep()\nif c < 2:\n"
    diff = "@@ -1 +1,2 @@\n@@ -3 +4 @@\n"
    places = part1.kept(diff, before, after)
    assert places[1, 6] == (2, 10)
    assert places[3, 8] == (4, 8)
    assert (3, 6) not in places  # `>` became `<`.
    assert (2, 2) not in places  # Not on a changed line.
    old = [_mutant(1, 6, ">"), _mutant(3, 6, ">"), _mutant(1, 8, "1", "2")]
    new = [_mutant(2, 10, ">"), _mutant(4, 6, ">"), _mutant(2, 12, "1", "0")]
    assert part1.pair(old, new, places) == [(old[0], new[0]), (old[1], None), (old[2], None)]
    assert part1.kept("@@ -1,0 +2,3 @@\n", before, after) == {}


@pytest.mark.parametrize(
    ("statuses", "known", "answer"),
    [
        (["Killed", "Survived"], True, "yes"),
        (["NoCoverage", "NoCoverage"], True, "no"),
        (["NoCoverage", "Survived"], True, "in part"),
        (["Survived"], False, "unknown: coverage analysis failed"),
        ([], True, "unknown: no mutant on these lines"),
    ],
)
def test_the_result_says_whether_the_older_tests_reach_the_lines(
    statuses: list[str], known: bool, answer: str
) -> None:
    assert part1.reached([{"status": status} for status in statuses], known) == answer


def test_the_jobs_cover_every_pilot_bug_and_every_shard(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with PILOT.open(encoding="utf-8", newline="") as file:
        bugs = {row["commit"]: row for row in csv.DictReader(file) if not row["skipped"]}
    assert part1.main(["plan", str(PILOT), "all", "all"]) == 0
    jobs = json.loads(capsys.readouterr().out)["include"]
    assert {job["commit"] for job in jobs} == bugs.keys()
    assert len({job["name"] for job in jobs}) == len(jobs) <= 256  # GitHub's limit on a matrix.
    for commit, bug in bugs.items():
        mine = [job for job in jobs if job["commit"] == commit]
        count = part1.SHARDS[bug["project"]]
        shards = [f"{k}/{count}" for k in range(1, count + 1)]
        assert [(job["part"], job["shard"]) for job in mine] == [
            ("link", ""),
            *(("file", shard) for shard in shards),
        ]
        for job in mine:
            assert (job["project"], job["godot"]) == (bug["project"], bug["godot"])
            assert job["release"] == part1.GODOT[bug["godot"]]
            assert job["dotnet"] == ("true" if bug["project"] == DOTNET else "false")
    assert part1.main(["plan", str(PILOT), DOTNET, "link"]) == 0
    jobs = json.loads(capsys.readouterr().out)["include"]
    assert {(job["project"], job["part"]) for job in jobs} == {(DOTNET, "link")}


@pytest.mark.parametrize("argv", [[], ["link", "x"], ["file", *"abcdef"], ["tests"]])
def test_a_wrong_call_prints_the_usage(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert part1.main(argv) == 2
    assert "Usage:" in capsys.readouterr().err


def test_the_workflow_runs_only_from_its_own_branch() -> None:
    # A run from main or a tag could save a cache that CI or a release then reads. Every
    # other job waits for this one.
    refuse = _JOB["jobs"]["plan"]["steps"][0]
    assert refuse["if"] == "${{ github.ref != 'refs/heads/study-run' }}"
    assert refuse["run"].split("\n")[-2:] == ["exit 1", ""]
    assert {name: job.get("needs") for name, job in _JOB["jobs"].items()} == {
        "plan": None,
        "run": "plan",
    }


def test_the_workflow_only_reads_runs_on_demand_and_pins_what_it_runs() -> None:
    # PyYAML reads the bare `on:` key as True.
    assert list(_JOB[True]) == ["workflow_dispatch"]
    inputs = _JOB[True]["workflow_dispatch"]["inputs"]
    with PILOT.open(encoding="utf-8", newline="") as file:
        projects = {row["project"] for row in csv.DictReader(file)}
    assert set(inputs["project"]["options"]) == {"all", *projects} == {"all", *part1.SHARDS}
    assert inputs["part"]["options"] == ["all", "link", "file"]
    assert _JOB["permissions"] == {"contents": "read"}
    assert "secrets." not in _WORKFLOW
    for job in _JOB["jobs"].values():
        assert "permissions" not in job
        # setup-godot sets these for the later steps, over the job's own.
        assert not [name for name in job.get("env", {}) if name.startswith("GODOT")]
        for step in job["steps"]:
            # An expression inside a script would let its value run as shell.
            assert "${{" not in step.get("run", "")
            uses = step.get("uses", "")
            assert not uses or re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", uses)
            if uses.startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False
            if "setup-uv@" in uses:
                assert step["with"]["enable-cache"] is False
            if "setup-godot@" in uses:
                assert step["with"]["cache"] is False
                assert step["with"]["use-dotnet"] == "${{ matrix.dotnet }}"
    (command,) = re.findall(r"xvfb-run .*", _WORKFLOW)
    assert command.endswith(
        'run_study_part1.py "$PART" "$PROJECT" "$COMMIT" "$FIX_GODOT" clone.git work results '
        '${SHARD:+"$SHARD"}'
    )


RESULTS = PILOT.with_name("study-part1.csv")
MUTANTS = PILOT.with_name("study-part1-mutants.csv")
STUDY = REPO / "docs" / "design" / "bug-finding-study.md"


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8") as file:
        return list(csv.DictReader(file))


def test_the_results_have_one_row_per_pilot_bug_and_every_mutant_counted() -> None:
    """Part 1's results keep every pilot bug, each bug's mutants add up to its total, and its
    counts of mutants in both versions match the list of them."""
    results = _rows(RESULTS)
    pilot = [row["commit"] for row in _rows(PILOT) if not row["skipped"]]
    assert sorted(row["commit"] for row in results) == sorted(pilot)
    mutants = _rows(MUTANTS)
    for row in results:
        commit = row["commit"]
        # Only no_coverage may be empty, for "not known". Every other count is a number.
        parts = [int(row[name]) for name in ("killed", "timed_out", "survived", "not_run")]
        parts.append(int(row["no_coverage"] or 0))
        assert sum(parts) == int(row["file_mutants"]), commit
        own = [m for m in mutants if m["commit"] == commit]
        assert int(row["in_both"]) == sum(1 for m in own if m["older"]), commit
        assert int(row["linked"]) == sum(1 for m in own if m["linked"] == "yes"), commit
    assert {m["commit"] for m in mutants} <= set(pilot)


def test_the_study_page_states_the_results_figures() -> None:
    """The figures the study page gives are the ones the results file adds up to."""
    results = _rows(RESULTS)
    page = STUDY.read_text(encoding="utf-8")
    linked = sum(1 for row in results if int(row["linked"]))
    checked = sum(1 for row in results if int(row["in_both"]))
    read = sum(int(row["survived"]) + int(row["no_coverage"] or 0) for row in results)
    read //= sum(int(row["linked"]) for row in results)
    hours = round(sum(float(row["file_minutes"]) for row in results) / 60)
    for figure in (
        f"for {linked} of the {len(results)} bugs",
        f"Only {checked} of the {len(results)} had a mutant to check",
        f"**Survivors to read per linked mutant:** {read:,}",
        f"up to {sum(int(row['not_run']) for row in results)} in mutants that never ran",
        f"{hours} hours in the whole-file runs that finished",
    ):
        assert figure in page, figure
