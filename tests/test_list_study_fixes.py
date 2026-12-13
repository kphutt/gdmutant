"""The bug-finding study's candidate list follows its rule and gives a reason for each drop."""

from __future__ import annotations

import csv
import hashlib
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from scripts import list_study_fixes as study

LIST = Path(__file__).resolve().parent.parent / "docs" / "data" / "study-fixes.csv"
VERDICTS = LIST.with_name("study-verdicts.csv")
PILOT = LIST.with_name("study-pilot.csv")
PAGE = LIST.parent.parent / "design" / "bug-finding-study.md"
DEMO = study.Project("owner/demo", "f" * 40, "MIT", "addons/demo/", ("addons/demo/test/",))
GODOT_4 = 'config_version=5\nconfig/features=PackedStringArray("4.7", "C#")\n'


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["addons/demo/a.gd", "addons/demo/test/a_test.gd"], True),
        (["addons/demo/test/a_test.gd"], False),
        (["addons/demo/a.gd"], False),
        (["addons/demo/a.gd", "addons/demo/test/a.tscn"], False),
        (["examples/a.gd", "addons/demo/test/a_test.gd"], False),
    ],
)
def test_a_candidate_changes_the_source_and_a_test(files: list[str], expected: bool) -> None:
    assert study.changes_source_and_tests(DEMO, files) is expected


@pytest.mark.parametrize("folder", ["test/unit", "test/ported_to_4/unit", "tests_4_0"])
def test_gut_tests_from_its_move_to_godot_4_count(folder: str) -> None:
    gut = next(project for project in study.PROJECTS if project.repo == "bitwes/Gut")
    files = ["addons/gut/logger.gd", f"{folder}/test_gut.gd"]
    assert study.changes_source_and_tests(gut, files)


@pytest.mark.parametrize(
    ("project_file", "expected"),
    [
        (GODOT_4, "4.7"),
        ("config_version=5\n", "4"),
        ('config_version=5\nconfig/features=PackedStringArray("1.0", "4.2")\n', "4.2"),
        ("config_version=4\n", None),
        ("", None),
    ],
)
def test_the_godot_version_comes_from_the_project_file(
    project_file: str, expected: str | None
) -> None:
    assert study.godot_version(project_file) == expected


@pytest.mark.parametrize(
    "title", ["Fix a", "Parser: Fixing a", "fixed a", "Bugfix/a", "a crash", "regression in a"]
)
def test_a_title_that_names_a_fix_is_kept(title: str) -> None:
    assert study.verdict(title, "4.7") == ("to check", "")


@pytest.mark.parametrize(
    ("title", "godot", "reason"),
    [
        ("Add a prefix", "4.7", "the title does not name a fix"),
        ("Move the fixture", "4.7", "the title does not name a fix"),
        ("Fix a", None, "not a Godot 4 project at this commit"),
    ],
)
def test_a_dropped_candidate_says_why(title: str, godot: str | None, reason: str) -> None:
    assert study.verdict(title, godot) == ("dropped", reason)


def _history(monkeypatch: pytest.MonkeyPatch, *files: str, project_file: str | None) -> None:
    def git(clone: Path, *args: str) -> str:
        if args[0] == "log":
            assert args[-1] == DEMO.pinned and {"--no-merges", "--no-renames"} <= set(args)
            return "\x1e" + "\x1f".join(
                ("a" * 40, "2026-01-02", "Fix a", "\n\n" + "\n".join(files))
            )
        if args[0] == "ls-tree":
            return "project.godot\n" if project_file is not None else ""
        assert args == ("show", f"{'a' * 40}:project.godot") and project_file is not None
        return project_file

    monkeypatch.setattr(study, "git", git)


def test_each_candidate_becomes_one_full_row(monkeypatch: pytest.MonkeyPatch) -> None:
    _history(monkeypatch, "addons/demo/a.gd", "addons/demo/test/a.gd", project_file=GODOT_4)
    assert [tuple(row.values()) for row in study.candidates(DEMO, Path("demo.git"))] == [
        ("owner/demo", "a" * 40, "2026-01-02", "4.7", "to check", "", "Fix")
    ]


def test_a_commit_with_no_project_file_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    _history(monkeypatch, "addons/demo/a.gd", "addons/demo/test/a.gd", project_file=None)
    (row,) = study.candidates(DEMO, Path("demo.git"))
    assert (row["verdict"], row["godot"]) == ("dropped", "")


def test_a_project_with_no_candidate_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _history(monkeypatch, "README.md", project_file=GODOT_4)
    with pytest.raises(SystemExit, match="no candidate at all"):
        list(study.candidates(DEMO, Path("demo.git")))


def test_a_git_command_that_fails_stops_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 128, "", "not a repository")

    monkeypatch.setattr(study.subprocess, "run", run)
    with pytest.raises(SystemExit, match="not a repository"):
        study.git(Path("demo.git"), "log")
    # Without this setting git quotes a name outside ASCII, so its ending no longer matches.
    assert "core.quotePath=false" in commands[0]


def test_the_script_writes_one_row_for_each_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = dict.fromkeys(study.COLUMNS, "x")
    monkeypatch.setattr(study, "candidates", lambda project, clone: iter([row]))
    output = tmp_path / "fixes.csv"
    assert study.main(["clones", str(output)]) == 0
    with output.open(encoding="utf-8", newline="") as file:
        assert list(csv.DictReader(file)) == [row] * len(study.PROJECTS)
    assert study.main([]) == 2


def test_the_committed_list_follows_the_rule() -> None:
    with LIST.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert {row["project"] for row in rows} == {project.repo for project in study.PROJECTS}
    assert len({(row["project"], row["commit"]) for row in rows}) == len(rows)
    for row in rows:
        assert (row["verdict"], row["reason"]) == study.verdict(
            row["fix_word"], row["godot"] or None
        )


def test_every_fix_to_check_has_one_verdict_and_the_page_counts_them() -> None:
    with LIST.open(encoding="utf-8", newline="") as file:
        listed = [row for row in csv.DictReader(file) if row["verdict"] == "to check"]
    with VERDICTS.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    same = ("project", "commit", "date", "godot")
    assert [[row[name] for name in same] for row in rows] == [
        [row[name] for name in same] for row in listed
    ]
    for row in rows:
        assert row["verdict"] == ("dropped" if row["reason"] else "qualifies")

    page = PAGE.read_text(encoding="utf-8")

    def table(header: str) -> list[list[str]]:
        """Every row under the header, so a row the file doesn't back up fails too."""
        block = page.split(f"{header}\n", 1)[1].split("\n\n", 1)[0]
        return [line.strip("| ").split(" | ") for line in block.splitlines()[1:]]

    names = {
        "bitbrain/beehave": "beehave",
        "bitwes/Gut": "GUT",
        "MikeSchulze/gdUnit4": "gdUnit4",
        "nathanhoad/godot_dialogue_manager": "Godot Dialogue Manager",
    }
    checked = Counter(row["project"] for row in rows)
    qualify = Counter(row["project"] for row in rows if not row["reason"])
    assert checked.keys() == names.keys()
    assert table("| Project | Checked | Qualify |") == [
        [name, str(checked[project]), str(qualify[project])] for project, name in names.items()
    ]
    reasons = Counter(row["reason"] for row in rows if row["reason"])
    shown = table("| Why a fix dropped out | Fixes |")
    assert sorted(shown) == sorted([reason, str(count)] for reason, count in reasons.items())
    assert f"checked all {len(rows)} fixes" in page
    assert f" {sum(qualify.values())} qualify, against" in page


def test_the_pilot_bugs_are_the_first_ones_the_draw_gives() -> None:
    with VERDICTS.open(encoding="utf-8", newline="") as file:
        qualify = [row for row in csv.DictReader(file) if row["verdict"] == "qualifies"]
    with PILOT.open(encoding="utf-8", newline="") as file:
        pilot = list(csv.DictReader(file))
    qualify.sort(key=lambda row: hashlib.sha256(row["commit"].encode()).hexdigest())
    share = Counter(row["project"] for row in qualify)
    assert {row["project"] for row in pilot} == set(share)
    for project, count in share.items():
        drawn = [row for row in pilot if row["project"] == project]
        assert [(row["commit"], row["godot"]) for row in drawn] == [
            (row["commit"], row["godot"]) for row in qualify if row["project"] == project
        ][: len(drawn)]
        assert sum(not row["skipped"] for row in drawn) == round(10 * count / len(qualify))
        assert not drawn[-1]["skipped"]
    code = {"plain logic", "scene or node", "input", "timing", "drawing"}
    bug = {"wrong condition", "wrong value", "missing case", "wrong order", "wrong idea"}
    for row in pilot:
        assert row["skipped"] in {"", "its tests only call a function the fix adds"}
        if row["skipped"]:
            assert (row["code"], row["bug"]) == ("", "")
        else:
            assert row["code"] in code
            assert row["bug"] in bug
