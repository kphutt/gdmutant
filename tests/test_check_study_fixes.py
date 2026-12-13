"""`scripts/check_study_fixes.py` decides which bug fixes the study uses, and
`study-fixes.yml` runs other projects' code to do it. Nothing here starts Godot."""

from __future__ import annotations

import csv
import dataclasses
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "check_study_fixes.py").is_file():
    pytest.skip(
        "scripts/ is not in the sdist, so there is nothing to load", allow_module_level=True
    )
sys.path.insert(0, str(REPO / "scripts"))
import check_study_fixes as csf  # noqa: E402

LIST = REPO / "docs" / "data" / "study-fixes.csv"
_WORKFLOW = (REPO / ".github/workflows/study-fixes.yml").read_text(encoding="utf-8")
_JOB = yaml.safe_load(_WORKFLOW)
PASS, FAIL = {"new": "pass", "old": "pass"}, {"new": "fail", "old": "pass"}


def _judge(after: list[Any], before: list[Any], older: list[Any] | None = None) -> dict[str, str]:
    def run_older() -> list[Any]:
        assert older is not None, "the older tests ran for a fix that was already out"
        return older

    return csf.judge(after, before, run_older)


def test_a_fix_qualifies_when_a_steady_test_catches_it_and_the_older_tests_are_steady() -> None:
    row = _judge([PASS] * 3, [FAIL] * 3, [{"a": "pass", "b": "skip"}] * 3)
    assert row == {
        "verdict": "qualifies",
        "reason": "",
        "fix_tests": "new",
        "older_passed": "1",
        "older_failed": "0",
        "older_unsteady": "0",
    }


@pytest.mark.parametrize(
    ("after", "before", "reason"),
    [
        ([{}] * 3, [FAIL] * 3, "the fix's tests do not run after it"),
        ([FAIL, FAIL, {}], [FAIL] * 3, "no test of the fix passes after it"),
        ([PASS, PASS, {}], [FAIL] * 3, "no test of the fix passes after it"),
        ([PASS] * 3, [PASS] * 3, "no test of the fix fails before it"),
        ([PASS] * 3, [FAIL, FAIL, PASS], "no test of the fix fails before it"),
        ([PASS] * 3, [{}] * 3, "the fix's tests do not run before it"),
    ],
)
def test_a_fix_whose_own_tests_do_not_hold_up_is_dropped(
    after: list[Any], before: list[Any], reason: str
) -> None:
    assert _judge(after, before) == {"verdict": "dropped", "reason": reason}


@pytest.mark.parametrize(
    ("older", "reason", "counts"),
    [
        ([{}] * 3, "no older test runs", "000"),
        ([{"a": "pass", "b": "fail"}] * 3, "an older test fails", "110"),
        ([{"a": "pass"}, {"a": "pass", "b": "pass"}, {"a": "pass"}], "are not steady", "101"),
    ],
)
def test_older_tests_that_fail_or_change_drop_the_fix(
    older: list[Any], reason: str, counts: str, capsys: pytest.CaptureFixture[str]
) -> None:
    row = _judge([PASS] * 3, [FAIL] * 3, older)
    assert row["verdict"] == "dropped"
    assert reason in row["reason"]
    assert row["older_passed"] + row["older_failed"] + row["older_unsteady"] == counts
    named = capsys.readouterr().out.count("older test not passing: ")
    assert named == (0 if counts[0] == "0" else int(counts[1]) + int(counts[2]))


def test_a_junit_report_gives_each_test_its_worst_outcome(tmp_path: Path) -> None:
    report = tmp_path / "results.xml"
    assert csf.junit(report) == {}
    report.write_text(
        '<testsuites><testsuite name="s"><testcase name="ok"/><testcase name="twice"/>'
        '<testcase name="bad"><failure/></testcase><testcase name="worse"><error/></testcase>'
        '<testcase name="off"><skipped/></testcase><testcase name="twice"><failure/></testcase>'
        '<testcase name="twice"/></testsuite></testsuites>',
        encoding="utf-8",
    )
    assert csf.junit(report) == {
        "s::ok": "pass",
        "s::twice": "fail",
        "s::bad": "fail",
        "s::worse": "fail",
        "s::off": "skip",
    }


@pytest.mark.parametrize(
    ("counts", "result"),
    [
        ('flaky="1" failures="0" errors="0"', "pass"),
        ('flaky="1" failures="1" errors="0"', "fail"),
        ('flaky="1" failures="0" errors="1"', "fail"),
        ('flaky="0" failures="0" errors="0"', "fail"),
        ('failures="0" errors="0"', "fail"),
        ('flaky="1"', "fail"),
    ],
)
def test_a_retried_test_passes_only_when_its_suite_counts_no_failure(
    counts: str, result: str, tmp_path: Path
) -> None:
    case = '<testcase name="t"><failure/></testcase>'
    (tmp_path / "r.xml").write_text(f'<testsuite name="s" {counts}>{case}</testsuite>')
    assert csf.junit(tmp_path / "r.xml") == {"s::t": result}


def test_a_report_with_raw_text_in_a_message_is_still_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "results.xml"
    report.write_bytes(
        b'<testsuite name="s"><testcase name="a"><failure message="failed">[<Node#1>] & 2\n'
        b'not [null]</failure></testcase><testcase name="b"><skipped message="pending"><C#2>'
        b'</skipped></testcase><testcase name="c"><error><![CDATA[a\x1b[0m \xff]]></error>'
        b'</testcase><testcase name="d"/></testsuite>'
    )
    assert csf.junit(report) == {"s::a": "fail", "s::b": "skip", "s::c": "fail", "s::d": "pass"}
    assert capsys.readouterr().out == ""
    report.write_text('<testsuite>\n<testcase name="<"/></testsuite>', encoding="utf-8")
    with pytest.raises(csf.ElementTree.ParseError):
        csf.junit(report)
    assert capsys.readouterr().out.startswith("report line 2: '<testcase name=")


@pytest.mark.parametrize("text", ["", "<testsuites>\n", "<testsuites><testsuite name='a'>\n"])
def test_a_report_cut_short_is_not_xml(text: str, tmp_path: Path) -> None:
    (tmp_path / "r.xml").write_text(text, encoding="utf-8")
    with pytest.raises(csf.ElementTree.ParseError):
        csf.junit(tmp_path / "r.xml")


def test_a_script_error_fails_the_test_named_after_it() -> None:
    output = "BASIC\n\to first one\nSCRIPT ERROR: Assertion failed.\n   at: x (res://t.gd:3)\n"
    output += "\to second\n\to third\n\nSTATE\n\to first one\n"
    assert csf.printed(output) == {
        "BASIC::first one": "pass",
        "BASIC::second": "fail",
        "BASIC::third": "pass",
        "STATE::first one": "pass",
    }


class _FakeGodot:
    """Stands in for the Godot process, and records what was done to it."""

    def __init__(self, *lines: str) -> None:
        self.stdout = iter(lines)
        self.calls: list[str] = []

    def kill(self) -> None:
        self.calls.append("kill")

    def wait(self) -> None:
        self.calls.append("wait")


def test_godot_is_stopped_at_the_last_line_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = _FakeGodot("\x1b[32mone\x1b[0m\n", "9 assertions in 2s\n", "after\n")
    started: list[list[str]] = []
    typed: list[bytes] = []
    limits: list[float] = []
    timer = csf.threading.Timer

    def popen(command: list[str], **kwargs: Any) -> _FakeGodot:
        started.append(command)
        asked = kwargs["stdin"]
        typed.append(b"" if asked == subprocess.DEVNULL else asked.read())
        return process

    def timed(limit: float, stop: Any) -> Any:
        limits.append(limit)
        return timer(limit, stop)

    monkeypatch.setattr(csf.subprocess, "Popen", popen)
    monkeypatch.setattr(csf.threading, "Timer", timed)
    assert csf.godot(tmp_path, until=" assertions in ") == "one\n9 assertions in 2s\n"
    assert process.calls == ["kill", "wait"]
    assert started == [["godot", "--headless", "--path", str(tmp_path)]]
    csf.godot(tmp_path, "-s", limit=5, screen=True)
    assert "--headless" not in started[1]
    assert started[1][1:3] == ["--display-driver", "x11"]
    # The debugger waits for a command at each script error, and quits when there is none.
    assert "-d" in started[1] and "-d" not in started[0]
    assert typed[0] == b"" and set(typed[1].splitlines()) == {b"c"}
    assert len(typed[1].splitlines()) == 100_000
    assert limits == [900, 5]


def test_a_run_that_prints_without_end_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = _FakeGodot("1\n", "2\n", "3\n", "4\n")
    monkeypatch.setattr(csf.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(csf, "_MOST_LINES", 3)
    assert csf.godot(tmp_path) == "1\n2\n3\n"
    assert process.calls == ["kill", "wait"]


def test_the_log_shows_the_end_of_a_run_and_its_script_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = ["first\n", "SCRIPT ERROR: x\n", *["more\n"] * 14, "SCRIPT ERROR: y\n"]
    monkeypatch.setattr(csf.subprocess, "Popen", lambda *args, **kwargs: _FakeGodot(*lines))
    csf.godot(tmp_path)
    assert capsys.readouterr().out == "".join(lines[1:]) + "\n"


def test_a_run_that_writes_no_report_does_not_reuse_the_last_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(csf, "godot", lambda *args, **kwargs: "")
    (tmp_path / ".gutconfig.json").write_text("{}", encoding="utf-8")
    for name in ("study-results.xml", "reports/report_1/results.xml"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(
            '<testsuite name="s"><testcase name="t"/></testsuite>', encoding="utf-8"
        )
    assert csf.run_gut(tmp_path, ["test"]) == {}
    assert csf.run_gdunit4(tmp_path, ["test"]) == {}


def test_each_runner_asks_for_the_chosen_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    options: list[dict[str, Any]] = []

    def godot(work: Path, *args: str, until: str | None = None, **more: Any) -> str:
        calls.append(args)
        options.append(more)
        (work / "reports" / "report_1").mkdir(parents=True, exist_ok=True)
        for name in ("study-results.xml", "reports/report_1/results.xml"):
            (work / name).write_text(
                '<testsuite name="s"><testcase name="t"/></testsuite>', encoding="utf-8"
            )
        return f"SUITE\n\to t\n{until}"

    monkeypatch.setattr(csf, "godot", godot)
    tool = tmp_path / "addons" / "gdUnit4" / "bin" / "GdUnitCmdTool.gd"
    tool.parent.mkdir(parents=True)
    tool.write_text("", encoding="utf-8")
    own = {"ignore_pause": True, "dirs": ["res://test/unit/"]}
    (tmp_path / ".gutconfig.json").write_text(json.dumps(own), encoding="utf-8")
    kept = {"ignore_pause": True, "include_subdirs": True}
    assert csf.run_gut(tmp_path, ["test/a.gd", "test/b.gd"]) == {"s::t": "pass"}
    assert "-gtest=res://test/a.gd,res://test/b.gd" in calls[-1]
    settings = tmp_path / "study-config.json"
    named = {**kept, "tests": ["res://test/a.gd", "res://test/b.gd"], "dirs": []}
    assert json.loads(settings.read_text(encoding="utf-8")) == named
    csf.run_gut(tmp_path, ["test/unit", "test/integration"])
    assert {"-gdir=res://test/unit,res://test/integration", "-ginclude_subdirs"} <= set(calls[-1])
    named = {**kept, "tests": [], "dirs": ["res://test/unit", "res://test/integration"]}
    assert json.loads(settings.read_text(encoding="utf-8")) == named
    assert csf.run_gdunit4(tmp_path, ["test/a.gd", "test/b.gd"]) == {"s::t": "pass"}
    assert calls[-1][2:6] == ("-a", "res://test/a.gd", "-a", "res://test/b.gd")
    assert options[-1] == {"screen": True}
    calls.clear()
    tool.write_text("cb_m.callv(cmd.arguments())", encoding="utf-8")
    assert csf.run_gdunit4(tmp_path, ["test/a.gd", "test/b.gd"]) == {"s::t": "pass"}
    assert [call[2:5] for call in calls] == [
        ("-a", "res://test/a.gd", "-c"),
        ("-a", "res://test/b.gd", "-c"),
    ]
    assert csf.run_dialogue_manager(tmp_path, []) == {"SUITE::t": "pass"}
    csf.import_project(tmp_path, "4.1")
    csf.import_project(tmp_path, "4.2")
    assert calls[-2:] == [("--editor",), ("--import",)]
    assert options[-2:] == [{"limit": 120}, {}]


def _git(repo: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false")
    command = ["git", *who, "-C", str(repo), *args]
    done = subprocess.run(
        command, check=True, capture_output=True, encoding="utf-8", errors="replace"
    )
    return done.stdout.strip()


def test_a_failure_in_one_of_several_runs_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "addons" / "gdUnit4" / "tool.gd"
    tool.parent.mkdir(parents=True)
    tool.write_text("cb_m.callv(cmd.arguments())", encoding="utf-8")
    results = iter(["<failure/>", ""])

    def godot(work: Path, *args: str, **more: Any) -> str:
        report = work / "reports" / "report_1" / "results.xml"
        report.parent.mkdir(parents=True, exist_ok=True)
        case = f'<testcase name="t">{next(results)}</testcase>'
        report.write_text(f'<testsuite name="s">{case}</testsuite>', encoding="utf-8")
        return ""

    monkeypatch.setattr(csf, "godot", godot)
    assert csf.run_gdunit4(tmp_path, ["a.gd", "b.gd"]) == {"s::t": "fail"}


def test_the_code_before_the_fix_runs_with_the_new_tests_and_then_the_old_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    files = {"addons/beehave/a.gd": "buggy", "test/unit/a_test.gd": "old test"}
    for texts in (
        files,
        {**files, "addons/beehave/a.gd": "fixed", "test/unit/a_test.gd": "new test"},
    ):
        for name, text in {**texts, "test/scene.tscn": texts["test/unit/a_test.gd"]}.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8")
        gone = repo / "test/unit/gone_test.gd"
        if (repo / ".git").exists():
            gone.unlink()  # a test the fix deletes can't be run after it
        else:
            _git(repo, "init", "-q")
            gone.write_text("old test", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "x")
    seen = []

    def run(work: Path, paths: Any) -> dict[str, str]:
        names = ("addons/beehave/a.gd", "test/unit/a_test.gd", "test/scene.tscn")
        code, test, scene = ((work / name).read_text(encoding="utf-8") for name in names)
        assert test == scene
        seen.append((code, test, tuple(paths)))
        return {"t": "fail" if (code, test) == ("buggy", "new test") else "pass"}

    monkeypatch.setitem(csf.RUNNERS, "bitbrain/beehave", run)
    monkeypatch.setattr(csf, "import_project", lambda work, version: None)
    project = next(p for p in csf.PROJECTS if p.repo == "bitbrain/beehave")
    project = dataclasses.replace(project, tests=("test/unit/", "tests_4_0/"))
    (tmp_path / "work").mkdir()
    row = csf.check(project, _git(repo, "rev-parse", "HEAD"), "4.2", repo, tmp_path / "work")
    assert row["verdict"] == "qualifies"
    assert seen == [
        *[("fixed", "new test", ("test/unit/a_test.gd",))] * 3,
        *[("buggy", "new test", ("test/unit/a_test.gd",))] * 3,
        *[("buggy", "old test", ("test/unit",))] * 3,
    ]


@pytest.mark.parametrize(
    "error", [subprocess.CalledProcessError(1, "dotnet"), subprocess.TimeoutExpired("dotnet", 900)]
)
def test_c_sharp_code_that_does_not_build_ends_the_check(
    error: Exception, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def build(*args: Any, **kwargs: Any) -> None:
        raise error

    def git(clone: Path, *args: str) -> str:
        if args[:2] == ("worktree", "add"):
            Path(args[-2]).mkdir(parents=True)
            (Path(args[-2]) / "Game.csproj").touch()
        return "tests/test_a.gd" if args[0] == "diff" else ""

    monkeypatch.setattr(csf, "git", git)
    monkeypatch.setattr(csf.subprocess, "run", build)
    project = next(p for p in csf.PROJECTS if p.repo == csf.DOTNET)
    with pytest.raises(csf.BuildError):
        csf.check(project, "a" * 40, "4.4", tmp_path, tmp_path / "work")


def test_the_c_sharp_code_is_built_and_a_run_with_no_test_is_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[Any] = []

    def git(clone: Path, *args: str) -> str:
        if args[:2] == ("worktree", "add"):
            folder = Path(args[-2])
            folder.mkdir(parents=True)
            (folder / "The Game.csproj").touch()
        return "tests/test_a.gd\ntest/a.gd" if args[0] == "diff" else ""

    def build(command: list[str], **kwargs: Any) -> None:
        steps.append([*command[:2], Path(command[2]).name, len(command)])
        assert kwargs == {"check": True, "timeout": 900}

    monkeypatch.setattr(csf, "git", git)
    monkeypatch.setattr(csf.subprocess, "run", build)
    monkeypatch.setattr(csf, "import_project", lambda work, version: steps.append("import"))
    for repo in ("bitbrain/beehave", csf.DOTNET):
        monkeypatch.setitem(csf.RUNNERS, repo, lambda work, paths: steps.append("run") or {})
        project = next(p for p in csf.PROJECTS if p.repo == repo)
        row = csf.check(project, "a" * 40, "4.4", tmp_path, tmp_path / repo.split("/")[1])
        assert row["reason"] == "the fix's tests do not run after it"
    built = ["dotnet", "build", "The Game.csproj", 3]
    # The two states of each fix: after it, and before it with its tests.
    assert steps == [*["import", "run"] * 2, *[built, "import", "run"] * 2]


@pytest.mark.parametrize("name", ["a.gd", "test_a.gd", "test_b/test_a.gd"])
@pytest.mark.parametrize("project", csf.PROJECTS, ids=lambda project: project.repo)
def test_the_whole_test_folder_is_the_one_named_for_tests(project: Any, name: str) -> None:
    whole = {csf._WHOLE_TEST_FOLDER.match(folder + name)[0] for folder in project.tests}
    folders = {"test", "tests", "tests_4_0", "addons/gdUnit4/test"}
    assert whole <= folders and len(whole) == (2 if project.repo == "bitwes/Gut" else 1)


def test_a_fix_that_only_deletes_tests_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(csf, "git", lambda clone, *args: "addons/beehave/a.gd\ntest/a.tscn\n")
    project = next(p for p in csf.PROJECTS if p.repo == "bitbrain/beehave")
    assert csf.check(project, "abc", "4.2", tmp_path, tmp_path) == {
        "verdict": "dropped",
        "reason": "the fix only deletes tests",
    }


def test_gut_tests_count_only_in_the_folders_its_own_settings_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = '{"dirs": ["res://tests_4_0", "res://test/new/"], "_dirs": ["res://test/unit/"]}'

    def git(clone: Path, *args: str) -> str:
        if args[0] == "show":
            assert args == ("show", "abc^:.gutconfig.json")
            return settings
        assert args[0] == "diff", "a fix with no test that counts needs no checkout"
        return "addons/gut/utils.gd\ntest/unit/test_utils.gd\n"

    monkeypatch.setattr(csf, "git", git)
    gut = next(p for p in csf.PROJECTS if p.repo == "bitwes/Gut")
    assert csf.test_folders(gut, tmp_path, "abc^") == ["tests_4_0/", "test/new/"]
    assert csf.check(gut, "abc", "4.0", tmp_path, tmp_path) == {
        "verdict": "dropped",
        "reason": "the fix's tests are outside the folders GUT ran",
    }


def test_the_jobs_cover_every_listed_fix_once() -> None:
    rows = csf.to_check(LIST)
    jobs = csf.plan(rows, "all", 6)
    covered = []
    for job in jobs:
        mine = [r for r in rows if (r["project"], r["godot"]) == (job["project"], job["godot"])]
        start = int(job["skip"])
        covered += [r["commit"] for r in mine[start : start + int(job["take"])]]
    assert sorted(covered) == sorted(r["commit"] for r in rows)
    assert len({job["name"] for job in jobs}) == len(jobs) <= 256
    assert {job["project"] for job in csf.plan(rows, "bitwes/Gut", 6)} == {"bitwes/Gut"}
    dotnet = {job["project"]: job["dotnet"] for job in jobs}
    assert dotnet.pop(csf.DOTNET) == "true"
    assert set(dotnet.values()) == {"false"}


def test_the_check_command_writes_one_row_for_each_fix_it_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "fixes.csv"
    written = []

    def check(*args: Any) -> dict[str, str]:
        written.append(len(output.read_text(encoding="utf-8").splitlines()))
        return {"verdict": "dropped", "reason": "r"}

    monkeypatch.setattr(csf, "check", check)
    where = ["clone.git", str(tmp_path), str(output)]
    assert csf.main(["check", str(LIST), "bitwes/Gut", "4.0", "2", "6", *where]) == 0
    with output.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    mine = [r for r in csf.to_check(LIST) if (r["project"], r["godot"]) == ("bitwes/Gut", "4.0")]
    assert [row["commit"] for row in rows] == [row["commit"] for row in mine[2:8]]
    assert {row["reason"] for row in rows} == {"r"}
    # Each verdict is on disk before the next fix starts, so a job cut short keeps its rows.
    assert written[1:] == [2, 3, 4, 5, 6]
    assert csf.main(["check"]) == 2

    faults = [csf.ElementTree.ParseError("bad token"), csf.BuildError()] * 3

    def unusable(*args: Any) -> None:
        raise faults.pop()

    monkeypatch.setattr(csf, "check", unusable)
    assert csf.main(["check", str(LIST), "bitwes/Gut", "4.0", "2", "6", *where]) == 0
    with output.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    reasons = ["the C# code does not build", "a test report is not XML: bad token"]
    assert [row["reason"] for row in rows] == reasons * 3


@pytest.mark.parametrize(("version", "skip"), [("/home/runner/bin/godot", "0"), ("4.0", "60")])
def test_a_job_with_no_fix_to_check_fails(version: str, skip: str, tmp_path: Path) -> None:
    where = ["clone.git", str(tmp_path), str(tmp_path / "fixes.csv")]
    assert csf.main(["check", str(LIST), "bitwes/Gut", version, skip, "6", *where]) == 2


def test_the_workflow_only_reads_runs_on_demand_and_pins_what_it_runs() -> None:
    # PyYAML reads the bare `on:` key as True.
    assert list(_JOB[True]) == ["workflow_dispatch"]
    offered = _JOB[True]["workflow_dispatch"]["inputs"]["project"]["options"]
    assert offered == ["all", *(project.repo for project in csf.PROJECTS)]
    assert _JOB["permissions"] == {"contents": "read"}
    assert "secrets." not in _WORKFLOW
    for job in _JOB["jobs"].values():
        assert "permissions" not in job
        for line in str(job).split("\\n"):
            assert "check_study_fixes.py check" not in line or "xvfb-run" in line
        # setup-godot sets these for the later steps, over the job's own.
        assert not [name for name in job.get("env", {}) if name.startswith("GODOT")]
        for step in job["steps"]:
            # An expression inside a script would let its value run as shell.
            assert "${{" not in step.get("run", "")
            if "uses" in step:
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"])
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False
            if "setup-godot@" in step.get("uses", ""):
                assert step["with"]["cache"] is False
                assert step["with"]["use-dotnet"] == "${{ matrix.dotnet }}"
