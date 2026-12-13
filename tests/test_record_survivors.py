"""`scripts/record_survivors.py` logs what a commit's survivors led to. The "project" here is a
folder with one file, and its "tests" are a function that reads it, so nothing here starts a
process."""

from __future__ import annotations

import csv
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "record_survivors.py").is_file():
    pytest.skip(
        "scripts/ is not in the sdist, so there is nothing to load", allow_module_level=True
    )
sys.path.insert(0, str(REPO / "scripts"))
import record_survivors  # noqa: E402

OLD = "func f(a: int) -> bool:\n\treturn a > 3\n\nfunc g(a: int) -> bool:\n\treturn a < 5\n"
#: The fix moves everything down a line and rewrites f's check. g's line is kept.
NEW = OLD.replace("\treturn a > 3\n", "\t# Fixed.\n\treturn a >= 3\n")
#: A change that keeps every line that holds a mutant.
COMMENTED = "# A comment.\n" + OLD
#: Which code each test command passes on. "any" needs working code, and "elsewhere" never reads it.
TESTS: dict[str, Callable[[str], bool]] = {
    "any": lambda source: "func f" in source,
    "elsewhere": lambda source: True,
    "not old": lambda source: "a > 3" not in source,
    "none": lambda source: False,
}


def _mutant(line: int, status: str, end: int | None = None) -> dict[str, Any]:
    return {
        "mutatorName": "comparison",
        "replacement": "!=",
        "location": {
            "start": {"line": line, "column": 11},
            "end": {"line": end or line, "column": 12},
        },
        "status": status,
    }


class Study:
    """A project folder, its two reports and the log."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.log = folder / "log.csv"
        #: For each test run whose copy has an `addons` folder, whether that is still a link.
        self.links: list[bool] = []
        (folder / "game").mkdir()

    def report(
        self, when: str, source: str, *mutants: dict[str, Any], name: str = "game/a.gd"
    ) -> None:
        files = {(self.folder / name).as_posix(): {"source": source, "mutants": list(mutants)}}
        (self.folder / f"{when}.json").write_text(json.dumps({"files": files}), encoding="utf-8")
        (self.folder / "game" / "a.gd").write_text(source, encoding="utf-8")

    def run(self, tests: str = "", line: str = "") -> int:
        arguments = [str(self.folder / name) for name in ("before.json", "after.json")]
        arguments += ["--minutes", "2.5", "--line", line]
        if tests:
            arguments += ["--project", str(self.folder / "game"), "--tests", tests]
        return record_survivors.main(arguments, self.log)

    def rows(self) -> list[dict[str, str]]:
        if not self.log.exists():
            return []
        with self.log.open(encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))


@pytest.fixture
def study(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Study:
    study = Study(tmp_path)

    def run(command: str, *, cwd: Path, shell: bool) -> SimpleNamespace:
        assert shell and (tmp_path / "game").resolve() != cwd.resolve()
        if (cwd / "addons").is_dir():
            study.links.append((cwd / "addons").is_symlink())
            with (cwd / "addons" / "seen.txt").open("a", encoding="utf-8") as handle:
                handle.write("written by a test")
        passed = TESTS[command]((cwd / "a.gd").read_text(encoding="utf-8"))
        return SimpleNamespace(returncode=0 if passed else 1)

    monkeypatch.setattr(record_survivors.subprocess, "run", run)
    return study


@pytest.mark.parametrize(
    ("first", "then", "outcome", "gone"),
    [
        ("Survived", "Killed", "test gap closed", "1"),
        ("Survived", "Timeout", "test gap closed", "1"),
        ("NoCoverage", "Killed", "test gap closed", "1"),
        ("NoCoverage", "Survived", "nothing", "0"),
        ("Survived", "Ignored", "nothing", "0"),
    ],
)
def test_unchanged_code(study: Study, first: str, then: str, outcome: str, gone: str) -> None:
    study.report("before", OLD, _mutant(2, first), _mutant(5, "Survived"), _mutant(1, "Killed"))
    study.report("after", OLD, _mutant(2, then), _mutant(5, "Survived"), _mutant(1, "Killed"))
    assert study.run() == 0
    (row,) = study.rows()
    assert list(row) == list(record_survivors.COLUMNS)
    assert (row["outcome"], row["survivors"], row["gone"]) == (outcome, "2", gone)
    assert (row["minutes"], row["line"]) == ("2.5", "")
    assert row["file"] == (study.folder / "game" / "a.gd").as_posix()


def test_a_survivor_the_second_run_did_not_test_is_not_gone(study: Study) -> None:
    study.report("before", OLD, _mutant(2, "Survived"))
    study.report("after", OLD, _mutant(5, "Killed"))
    assert study.run() == 0
    assert study.rows()[0]["outcome"] == "nothing"


@pytest.mark.parametrize("part", ["mutatorName", "replacement", "start", "end", "end line"])
def test_a_caught_neighbour_is_not_the_survivor(study: Study, part: str) -> None:
    neighbour = _mutant(4, "Killed")
    if part in ("start", "end"):
        neighbour["location"][part]["column"] = 99
    elif part == "end line":
        neighbour["location"]["end"]["line"] = 5
    else:
        neighbour[part] = "other"
    study.report("before", OLD, _mutant(4, "Survived"))
    study.report("after", OLD, _mutant(4, "Survived"), neighbour)
    assert study.run() == 0
    assert study.rows()[0]["outcome"] == "nothing"


def test_the_last_line_counts_without_a_newline_after_it(study: Study) -> None:
    study.report("before", OLD.rstrip("\n"), _mutant(5, "Survived"))
    study.report("after", OLD.rstrip("\n"), _mutant(5, "Killed"))
    assert study.run() == 0
    assert study.rows()[0]["outcome"] == "test gap closed"
    assert b"\r\r\n" not in study.log.read_bytes()


def test_a_line_that_repeats_in_a_long_file_is_still_matched() -> None:
    # difflib skips a line that fills over 1% of a file of 200 lines or more, unless told not to.
    old = "\n".join(["\tpass"] * 300)
    survivor, caught = _mutant(150, "Survived"), _mutant(150, "Killed")
    assert record_survivors.compare("a\n" + old, "b\n" + old, [survivor], [caught]) == (1, 1, 0)


@pytest.mark.parametrize("kind", record_survivors.KINDS)
def test_a_test_that_fails_on_the_old_code_needs_a_line(
    study: Study, capfd: pytest.CaptureFixture[str], kind: str
) -> None:
    study.report("before", OLD, _mutant(2, "Survived"), _mutant(5, "Survived"))
    study.report("after", NEW, _mutant(3, "Killed"), _mutant(6, "Survived"))
    for line in ("", "bug", "bug:", "a bug: 3 was left out"):
        assert study.run("not old", line) == 1
    assert "may be a bug" in capfd.readouterr().err
    assert study.rows() == []
    assert study.run("not old", f"{kind}: 3 was left out: the edge") == 0
    (row,) = study.rows()
    assert (row["outcome"], row["line"]) == (kind, "3 was left out: the edge")
    assert (row["survivors"], row["gone"]) == ("2", "1")
    assert (study.folder / "game" / "a.gd").read_text(encoding="utf-8") == NEW


def test_a_rewritten_line_no_test_notices_led_to_nothing(study: Study) -> None:
    study.report("before", OLD, _mutant(1, "Survived", end=2))
    study.report("after", NEW, _mutant(3, "Killed"))
    assert study.run("any", "bug: not used") == 0
    (row,) = study.rows()
    assert (row["outcome"], row["gone"], row["line"]) == ("nothing", "1", "")


def test_a_moved_survivor_that_is_caught_now_is_a_closed_gap(study: Study) -> None:
    study.report("before", OLD, _mutant(5, "Survived"))
    study.report("after", COMMENTED, _mutant(6, "Killed"))
    assert study.run() == 1
    assert study.run("any") == 0
    assert (study.rows()[0]["outcome"], study.rows()[0]["gone"]) == ("test gap closed", "1")


def test_changed_code_with_every_survivor_left_runs_no_test(study: Study) -> None:
    study.report("before", OLD, _mutant(5, "Survived"))
    study.report("after", NEW, _mutant(6, "Survived"))
    assert study.run() == 0
    assert study.run() == 0
    assert [row["outcome"] for row in study.rows()] == ["nothing", "nothing"]


def test_reports_of_different_files_are_refused(
    study: Study, capfd: pytest.CaptureFixture[str]
) -> None:
    study.report("before", OLD, _mutant(2, "Survived"))
    study.report("after", OLD, _mutant(2, "Killed"), name="game/b.gd")
    assert study.run() == 1
    error = capfd.readouterr().err
    assert "different files: " in error
    assert "game/a.gd and " in error
    assert "game/b.gd." in error
    assert study.rows() == []


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("not json", "is not a gdmutant --json report"),
        ("[]", "is not a gdmutant --json report"),
        ('{"files": []}', "is not a gdmutant --json report"),
        ('{"files": {}}', "covers 0 files"),
        ('{"files": {"a": {"source": "", "mutants": []}}}', "has no mutants"),
    ],
)
def test_a_report_that_shows_nothing_is_refused(
    study: Study, capfd: pytest.CaptureFixture[str], text: str, reason: str
) -> None:
    study.report("before", OLD, _mutant(2, "Survived"))
    (study.folder / "after.json").write_text(text, encoding="utf-8")
    assert study.run() == 1
    assert reason in capfd.readouterr().err
    assert study.rows() == []


def test_changed_code_is_refused_when_the_tests_cannot_judge_it(
    study: Study, capfd: pytest.CaptureFixture[str]
) -> None:
    study.report("before", OLD, _mutant(2, "Survived"))
    study.report("after", NEW, _mutant(3, "Killed"))
    assert study.run(line="bug: x") == 1
    assert "needs --project and --tests" in capfd.readouterr().err
    assert study.run("none", "bug: x") == 1
    assert "the tests fail on the new code" in capfd.readouterr().err
    (study.folder / "game" / "a.gd").write_text(OLD, encoding="utf-8")
    assert study.run("not old", "bug: x") == 1
    assert "changed since the second report" in capfd.readouterr().err
    for when, source in (("before", OLD), ("after", NEW)):
        study.report(when, source, _mutant(2, "Survived"), name="b.gd")
    assert study.run("not old", "bug: x") == 1
    assert "b.gd is not in " in capfd.readouterr().err
    assert study.rows() == []


def test_tests_that_never_read_the_copy_are_refused(
    study: Study, capfd: pytest.CaptureFixture[str]
) -> None:
    study.report("before", OLD, _mutant(5, "Survived"))
    study.report("after", COMMENTED, _mutant(6, "Killed"))
    assert study.run("elsewhere") == 1
    assert "they can't judge the old" in capfd.readouterr().err
    assert study.rows() == []


def test_a_file_that_is_gone_is_refused(study: Study, capfd: pytest.CaptureFixture[str]) -> None:
    study.report("before", OLD, _mutant(2, "Survived"))
    study.report("after", NEW, _mutant(3, "Killed"))
    (study.folder / "game" / "a.gd").unlink()
    assert study.run("any") == 1
    assert "Not logged: can't copy " in capfd.readouterr().err


@pytest.mark.parametrize("target", ["missing", "../shared", "full path"])
def test_the_copy_holds_what_a_link_points_at(study: Study, target: str) -> None:
    study.report("before", OLD, _mutant(5, "Survived"))
    study.report("after", COMMENTED, _mutant(6, "Killed"))
    shared = study.folder / "shared"
    shared.mkdir()
    (shared / "seen.txt").write_text("", encoding="utf-8")
    link = study.folder / "game" / "addons"
    try:
        to = shared if target == "full path" else Path(target)
        link.symlink_to(to, target_is_directory=True)
    except OSError:
        pytest.skip("this machine does not let the test make a link")
    assert study.run("any") == 0
    assert (shared / "seen.txt").read_text(encoding="utf-8") == ""
    assert study.links == ([] if target == "missing" else [False] * 3)


def test_the_copy_leaves_out_git(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    assert record_survivors.left_out(str(tmp_path), [".git"]) == {".git"}


@pytest.mark.parametrize("text", ["nan", "inf", "-1", "ten"])
def test_minutes_that_cannot_be_added_up_are_refused(text: str) -> None:
    with pytest.raises(SystemExit):
        record_survivors.main(["before.json", "after.json", f"--minutes={text}"])


def test_the_log_is_outside_the_repo() -> None:
    assert record_survivors.LOG.parent == Path.home()
