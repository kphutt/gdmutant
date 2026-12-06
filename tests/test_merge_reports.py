"""``gdmutant merge-reports``: the n ``--shard`` slices' reports, merged into the whole run's.

The row's promise first, through the real command line with fakes (no Godot): merging the n slice
reports of a run whose slices shared one saved baseline gives, byte for byte, the report an
unsharded run of the same mutants writes, for several n, with each slice in its own checkout.
Then every way a set of reports is refused, each named, and the command line around it.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from test_journal import _LONGER, _OTHER
from test_selection import _KILL_5, A, B, Lab
from test_selection import _SOURCE as _LAB_SOURCE

import gdmutant.cli as cli
from gdmutant import __version__
from gdmutant.cli import main
from gdmutant.engine.merge import KEY, MergeRefused, merge, shard_config, summary
from gdmutant.engine.runner import SuiteResult
from gdmutant.engine.shard import Shard

# --- a fake suite the command line runs in-process ----------------------------------------------


@dataclass
class _Catches:
    """A suite that fails whenever a file in the project holds its kill text."""

    markers: dict[str, str]

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        failures = sum(
            text in (Path(project_dir) / name).read_text(encoding="utf-8")
            for name, text in self.markers.items()
        )
        return SuiteResult(tests=3, failures=failures, errors=0)


_KILLS = {"f.gd": ">=", "g.gd": "a - 1"}
_COMMAND = ["--runner", "command", "--command", "my-suite", "--project", "."]


def _two_files(root: Path) -> list[str]:
    """A project of two sources and one test script; the sources, as the command line names them."""
    root.mkdir(parents=True)
    (root / "f.gd").write_text(_LONGER, encoding="utf-8")
    (root / "g.gd").write_text(_OTHER, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_f.gd").write_text("extends GdUnitTestSuite\n", encoding="utf-8")
    return ["f.gd", "g.gd"]


def _one_lab_file(root: Path) -> list[str]:
    root.mkdir(parents=True)
    (root / "t.gd").write_text(_LAB_SOURCE, encoding="utf-8")
    return ["t.gd"]


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command line's runner and marker, swapped for in-process fakes. Which suite runs is
    picked by what the project holds, so each checkout gets a fake of its own."""

    def runner(command: list[str], timeout: float) -> Any:
        if Path("t.gd").exists():
            # One test file reaches line 5 and catches its change, and nothing reaches line 9.
            lab = Lab(forward={A: {0}, B: set()}, killers={_KILL_5: A})
            lab.target = Path("t.gd").resolve()
            monkeypatch.setattr(cli, "GDScriptMarker", lambda godot: lab)
            return lab
        return _Catches(_KILLS)

    monkeypatch.setattr(cli, "CommandRunner", runner)
    monkeypatch.setattr(cli, "_godot_version", lambda godot, project: "Godot 9")
    # No git in a fake project: the uncommitted-change warning has nothing to say here.
    monkeypatch.setattr(cli, "_unbacked_source_problem", lambda path, require_clean: None)


def _in(folder: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    """`gdmutant <argv>` run from `folder`, as a machine that checked the project out there."""
    monkeypatch.chdir(folder)
    return main(argv)


_CASES: dict[str, tuple[Callable[[Path], list[str]], list[str]]] = {
    "two files, coverage off": (_two_files, []),
    "coverage analysis on": (_one_lab_file, ["--coverage-analysis", "all"]),
}


def _slices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, n: int, case: str = "two files, coverage off"
) -> list[Path]:
    """Save one baseline, then run each of the n slices in its own checkout loading it, each
    writing its --json report. The reports, in slice order."""
    make, extra = _CASES[case]
    save = tmp_path / f"save-{n}"
    sources = make(save)
    baseline = tmp_path / f"baseline-{n}.json"
    argv = ["run", *sources, *_COMMAND, *extra, "--progress", "none"]
    assert _in(save, monkeypatch, [*argv, "--save-baseline", str(baseline)]) == 0
    reports = []
    for k in range(1, n + 1):
        checkout = tmp_path / f"machine-{n}-{k}"
        make(checkout)
        report = tmp_path / f"shard-{n}-{k}.json"
        slice_argv = [*argv, "--shard", f"{k}/{n}", "--load-baseline", str(baseline)]
        assert _in(checkout, monkeypatch, [*slice_argv, "--json", str(report)]) == 0
        reports.append(report)
    return reports


def _whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> str:
    """The report text of an unsharded run of the same mutants, in a checkout of its own."""
    make, extra = _CASES[case]
    whole = tmp_path / "whole"
    sources = make(whole)
    argv = ["run", *sources, *_COMMAND, *extra, "--progress", "none", "--json", "whole.json"]
    assert _in(whole, monkeypatch, argv) == 0
    return (whole / "whole.json").read_text(encoding="utf-8")


# --- the row's promise ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", list(_CASES))
@pytest.mark.parametrize("n", [1, 2, 3, 7, 25])
@pytest.mark.usefixtures("fakes")
def test_merging_the_slices_that_shared_a_saved_baseline_gives_the_unsharded_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, n: int, case: str
) -> None:
    whole = _whole(tmp_path, monkeypatch, case)
    statuses = {m["status"] for f in json.loads(whole)["files"].values() for m in f["mutants"]}
    assert {"Killed", "Survived"} <= statuses  # a merge that mixed them up would show
    if case == "coverage analysis on":
        assert "NoCoverage" in statuses  # decided from the saved map, not by each slice
    reports = _slices(tmp_path, monkeypatch, n, case)
    sizes = [
        sum(len(f["mutants"]) for f in json.loads(r.read_text(encoding="utf-8"))["files"].values())
        for r in reports
    ]
    assert max(sizes) - min(sizes) <= 1 and sum(sizes) > 5
    if n == 25:
        assert 0 in sizes  # more slices than mutants: an empty slice is still a slice
    merged = tmp_path / "merged.json"
    argv = ["merge-reports", *map(str, reports), "--json", str(merged)]
    assert _in(tmp_path, monkeypatch, argv) == 0
    assert merged.read_text(encoding="utf-8") == whole


@pytest.mark.usefixtures("fakes")
def test_the_order_the_reports_are_given_in_does_not_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = _whole(tmp_path, monkeypatch, "two files, coverage off")
    reports = _slices(tmp_path, monkeypatch, 3)
    merged = tmp_path / "merged.json"
    argv = ["merge-reports", *map(str, reversed(reports)), "--json", str(merged)]
    assert _in(tmp_path, monkeypatch, argv) == 0
    assert merged.read_text(encoding="utf-8") == whole


# --- what a slice's report carries ---------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


@pytest.mark.usefixtures("fakes")
def test_a_slice_says_which_it_is_and_what_it_ran_under_and_a_whole_run_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (_read(r) for r in _slices(tmp_path, monkeypatch, 2))
    assert first["config"] == {
        KEY: {
            "version": __version__,
            "shard": "1/2",
            "mutants": first["config"][KEY]["mutants"],
            "settings": {
                "command": "my-suite",
                "coverage-analysis": "off",
                "coverage-self-check": str(cli.SELF_CHECK_SAMPLE),
                "exclude-tests": "[]",
                "godot": "godot",
                "runner": "command",
                "since": "null",
                "tests": "res://test",
                "timeout": "None",
            },
        }
    }
    assert second["config"][KEY]["shard"] == "2/2"
    held = [m for r in (first, second) for f in r["files"].values() for m in f["mutants"]]
    assert first["config"][KEY]["mutants"] == len(held)
    assert "config" not in json.loads(_whole(tmp_path, monkeypatch, "two files, coverage off"))


@pytest.mark.usefixtures("fakes")
def test_a_slices_mutant_keeps_the_id_the_whole_run_gives_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = json.loads(_whole(tmp_path, monkeypatch, "two files, coverage off"))
    for report in _slices(tmp_path, monkeypatch, 3):
        for name, entry in _read(report)["files"].items():
            ids = [m["id"] for m in entry["mutants"]]
            by_id = {m["id"]: m for m in whole["files"][name]["mutants"]}
            assert [by_id[i] for i in ids] == entry["mutants"]
            assert ids == sorted(ids, key=int)


def test_the_single_file_path_carries_the_slice_too(tmp_path: Path) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    held: list[int] = []
    for k in (1, 2):
        report = tmp_path / f"r{k}.json"
        rc = cli.run_mutation(
            str(path),
            str(tmp_path),
            _Catches({"f.gd": ">="}),
            json_path=str(report),
            shard=Shard(k, 2),
            resume_settings={"shard": f"{k}/2", "runner": "command"},
        )
        assert rc == 0
        data = _read(report)
        assert data["config"][KEY]["shard"] == f"{k}/2"
        assert data["config"][KEY]["settings"] == {"runner": "command"}
        ids = [int(m["id"]) for m in data["files"][path.as_posix()]["mutants"]]
        assert ids == sorted(ids) and ids
        held += ids
    assert sorted(held) == list(range(_read(report)["config"][KEY]["mutants"]))


def test_a_slice_run_with_no_settings_says_so_with_an_empty_map(tmp_path: Path) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    report = tmp_path / "r.json"
    assert (
        cli.run_mutation(
            str(path),
            str(tmp_path),
            _Catches({"f.gd": ">="}),
            json_path=str(report),
            shard=Shard(1, 1),
        )
        == 0
    )
    assert _read(report)["config"][KEY]["settings"] == {}


def _since_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_changed_lines", lambda since, files: {f: set() for f in files})


@pytest.mark.usefixtures("fakes")
def test_slices_of_a_run_whose_diff_touched_nothing_merge_into_its_empty_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _since_nothing(monkeypatch)
    sources = _two_files(tmp_path / "p")
    argv = ["run", *sources, *_COMMAND, "--since", "HEAD", "--json"]
    reports = [tmp_path / f"s{k}.json" for k in (1, 2)]
    for k, report in enumerate(reports, start=1):
        assert _in(tmp_path / "p", monkeypatch, [*argv, str(report), "--shard", f"{k}/2"]) == 0
    assert _read(reports[0])["config"][KEY]["mutants"] == 0
    whole = tmp_path / "whole.json"
    assert _in(tmp_path / "p", monkeypatch, [*argv, str(whole)]) == 0
    merged = tmp_path / "merged.json"
    capsys.readouterr()
    rc = _in(tmp_path, monkeypatch, ["merge-reports", *map(str, reports), "--json", str(merged)])
    assert rc == 0
    assert merged.read_text(encoding="utf-8") == whole.read_text(encoding="utf-8")
    assert "Merged 2 shard reports: 0 mutants. Mutation score: n/a (0 detected / 0)" in (
        capsys.readouterr().out
    )


# --- refusals ------------------------------------------------------------------------------------


@pytest.fixture
def three(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fakes: None) -> list[Path]:
    """The three slice reports of one run, to break in the tests below."""
    return _slices(tmp_path, monkeypatch, 3)


def _refused(paths: list[Path]) -> list[str]:
    with pytest.raises(MergeRefused) as raised:
        merge([str(p) for p in paths], __version__)
    assert str(raised.value) == "\n".join(raised.value.problems)
    return raised.value.problems


def _edit(path: Path, change: Callable[[dict[str, Any]], object]) -> Path:
    data = _read(path)
    change(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def test_the_three_untouched_reports_merge(three: list[Path]) -> None:
    merged = merge([str(p) for p in three], __version__)
    assert set(merged) == {"schemaVersion", "thresholds", "files"}


def test_a_missing_empty_unreadable_or_non_json_file_is_refused(
    tmp_path: Path, three: list[Path]
) -> None:
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe\x00")
    missing = tmp_path / "missing.json"
    problems = _refused([*three, empty, binary, missing])
    assert len(problems) == 3
    assert problems[0].startswith(f"{empty} is not JSON: Expecting value")
    assert problems[1].startswith(f"could not read {binary}: ")
    assert problems[2].startswith(f"could not read {missing}: ")


def test_a_report_of_a_whole_run_is_refused(tmp_path: Path, three: list[Path]) -> None:
    whole = tmp_path / "whole.json"
    data = _read(three[0])
    del data["config"]
    whole.write_text(json.dumps(data), encoding="utf-8")
    assert _refused([whole]) == [
        f"{whole} is not a gdmutant --shard report: it has no shard details, so it was not "
        "written by a --shard run"
    ]


def _set(path: list[str], value: object) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        target = data
        for key in path[:-1]:
            target = target[key] if not key.isdigit() else target[int(key)]  # type: ignore[index]
        last = path[-1]
        target[int(last) if isinstance(target, list) else last] = value  # type: ignore[index]

    return change


_DETAILS = "its shard details are not in the form gdmutant writes"


@pytest.mark.parametrize(
    ("where", "value", "why"),
    [
        ([], None, "it is not a JSON object"),
        (["config"], [], "it has no shard details, so it was not written by a --shard run"),
        (["config", KEY], "x", "it has no shard details, so it was not written by a --shard run"),
        (["config", KEY, "version"], 1, _DETAILS),
        (["config", KEY, "shard"], 12, _DETAILS),
        (["config", KEY, "shard"], "4/3", _DETAILS),
        (["config", KEY, "shard"], "1/3 ", _DETAILS),
        (["config", KEY, "mutants"], -1, _DETAILS),
        (["config", KEY, "mutants"], True, _DETAILS),
        (["config", KEY, "mutants"], 3.0, _DETAILS),
        (["config", KEY, "settings"], [], _DETAILS),
        (["config", KEY, "settings"], {"runner": 1}, _DETAILS),
        (["files"], [], "it has no files"),
        (["files", "f.gd"], [], "its entry for f.gd is not in the form gdmutant writes"),
        (["files", "f.gd", "language"], 1, "its entry for f.gd is not in the form gdmutant writes"),
        (
            ["files", "f.gd", "source"],
            None,
            "its entry for f.gd is not in the form gdmutant writes",
        ),
        (["files", "f.gd", "mutants"], {}, "its entry for f.gd is not in the form gdmutant writes"),
        (
            ["files", "f.gd", "mutants", "0"],
            7,
            "a mutant of f.gd is not in the form gdmutant writes",
        ),
        (
            ["files", "f.gd", "mutants", "0", "status"],
            None,
            "a mutant of f.gd is not in the form gdmutant writes",
        ),
        (["files", "f.gd", "mutants", "0", "id"], 0, "a mutant of f.gd has no whole-number id"),
        (["files", "f.gd", "mutants", "0", "id"], "-1", "a mutant of f.gd has no whole-number id"),
        (["files", "f.gd", "mutants", "0", "id"], "1 ", "a mutant of f.gd has no whole-number id"),
        (["files", "f.gd", "mutants", "0", "id"], "١", "a mutant of f.gd has no whole-number id"),
    ],
)
def test_a_report_not_in_the_form_a_slice_writes_is_refused(
    three: list[Path], where: list[str], value: object, why: str
) -> None:
    if where:
        _edit(three[0], _set(where, value))
    else:
        three[0].write_text(json.dumps(value), encoding="utf-8")
    assert _refused(three) == [f"{three[0]} is not a gdmutant --shard report: {why}"]


def test_a_slice_from_another_version_is_refused(three: list[Path]) -> None:
    _edit(three[1], _set(["config", KEY, "version"], "0.0.1"))
    assert _refused(three) == [
        f"{three[1]} was written by gdmutant 0.0.1, and this is gdmutant {__version__}"
    ]


def test_slices_of_different_splits_are_refused_and_each_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, three: list[Path]
) -> None:
    two = _slices(tmp_path, monkeypatch, 2)
    problems = _refused([three[0], two[1]])
    assert problems[0] == (
        "the reports split the run into different numbers of shards: "
        f"{three[0]} is 1/3, {two[1]} is 2/2"
    )
    # Two different splits deal the mutants out differently, so they also share some.
    assert all(p.startswith("mutant ") for p in problems[1:])


def test_a_missing_or_repeated_slice_is_refused(three: list[Path], tmp_path: Path) -> None:
    again = tmp_path / "again.json"
    shutil.copy(three[0], again)
    problems = _refused([three[0], again])
    assert problems[:3] == [
        f"shard 1/3 is given more than once: {three[0]}, {again}",
        "shard 2/3 is missing",
        "shard 3/3 is missing",
    ]
    assert problems[3:] == [
        f"mutant {m['id']} of {name} is in both {three[0]} and {again}"
        for name, entry in _read(three[0])["files"].items()
        for m in entry["mutants"]
    ]
    assert _refused(three[:2]) == ["shard 3/3 is missing"]


def test_slices_run_under_different_settings_are_refused_one_line_a_setting(
    three: list[Path],
) -> None:
    def change(data: dict[str, Any]) -> None:
        settings = data["config"][KEY]["settings"]
        settings["timeout"] = "9.0"
        del settings["runner"]
        settings["extra"] = "x"

    _edit(three[2], change)
    pair = f"{three[2]} and {three[0]}"
    assert _refused(three) == [
        f"{pair} were run with different extra: 'x' and None",
        f"{pair} were run with different runner: None and 'command'",
        f"{pair} were run with different timeout: '9.0' and 'None'",
    ]


def test_slices_of_different_runs_are_refused_on_everything_that_differs(
    three: list[Path],
) -> None:
    def change(data: dict[str, Any]) -> None:
        data["config"][KEY]["mutants"] += 1
        data["schemaVersion"] = "3"
        data["thresholds"] = {"high": 90, "low": 60}
        data["files"]["f.gd"]["source"] += "\n"
        data["files"]["g.gd"]["language"] = "python"

    _edit(three[1], change)
    pair = f"{three[1]} and {three[0]}"
    total = _read(three[0])["config"][KEY]["mutants"]
    assert _refused(three) == [
        f"{pair} disagree on how many mutants the run has: {total + 1} and {total}",
        f"{pair} have a different schemaVersion",
        f"{pair} have a different thresholds",
        f"{pair} hold a different source for f.gd",
        f"{pair} hold a different source for g.gd",
    ]


def test_slices_that_name_different_files_are_refused(three: list[Path]) -> None:
    def change(data: dict[str, Any]) -> None:
        data["files"]["h.gd"] = data["files"].pop("g.gd")

    _edit(three[1], change)
    assert _refused(three) == [
        f"{three[1]} and {three[0]} name different files: ['f.gd', 'h.gd'] and ['f.gd', 'g.gd']"
    ]


def test_the_same_files_in_another_order_are_refused(three: list[Path]) -> None:
    def change(data: dict[str, Any]) -> None:
        data["files"] = dict(reversed(data["files"].items()))

    _edit(three[1], change)
    assert _refused(three) == [
        f"{three[1]} and {three[0]} name different files: ['f.gd', 'g.gd'] and ['f.gd', 'g.gd']"
    ]


def test_a_mutant_in_two_slices_is_refused(three: list[Path]) -> None:
    stolen = _read(three[0])["files"]["f.gd"]["mutants"][0]
    _edit(three[1], lambda d: d["files"]["f.gd"]["mutants"].append(stolen))
    assert _refused(three) == [
        f"mutant {stolen['id']} of f.gd is in both {three[0]} and {three[1]}"
    ]


def test_a_slice_that_dropped_a_mutant_is_refused(three: list[Path]) -> None:
    first = _read(three[0])
    gone = first["files"]["f.gd"]["mutants"][0]
    assert gone["id"] == "0"
    total = first["config"][KEY]["mutants"]
    _edit(three[0], lambda d: d["files"]["f.gd"]["mutants"].pop(0))
    assert _refused(three) == [
        "the reports leave out some of f.gd's mutants",
        f"the reports hold {total - 1} mutants, and the run they split has {total}",
    ]


def test_a_run_that_lost_its_last_mutants_from_every_slice_is_refused(three: list[Path]) -> None:
    # Ids 0 to m-1 are all there, so only the count can tell the run had more.
    total = _read(three[0])["config"][KEY]["mutants"]
    for path in three:
        _edit(path, _set(["config", KEY, "mutants"], total + 2))
    assert _refused(three) == [
        f"the reports hold {total} mutants, and the run they split has {total + 2}"
    ]


def test_every_problem_is_named_not_only_the_first(three: list[Path]) -> None:
    _edit(three[0], _set(["config", KEY, "version"], "0.0.1"))
    _edit(three[2], _set(["config", KEY, "shard"], "2/3"))
    problems = _refused(three)
    assert problems[0].startswith(f"{three[0]} was written by gdmutant 0.0.1")
    assert "shard 2/3 is given more than once: " in problems[1]
    assert problems[2] == "shard 3/3 is missing"


# --- the pieces on their own ---------------------------------------------------------------------


def test_the_config_sorts_its_settings_so_equal_runs_write_equal_reports() -> None:
    config = shard_config(Shard(2, 5), 9, {"b": "2", "a": "1"}, "1.2.3")
    assert config == {
        KEY: {"version": "1.2.3", "shard": "2/5", "mutants": 9, "settings": {"a": "1", "b": "2"}}
    }
    assert list(config[KEY]["settings"]) == ["a", "b"]


def _statuses(*statuses: str) -> dict[str, Any]:
    return {"files": {"f.gd": {"mutants": [{"status": s} for s in statuses]}}}


@pytest.mark.parametrize(
    ("statuses", "line"),
    [
        ((), "0 mutants. Mutation score: n/a (0 detected / 0)"),
        (
            ("Ignored", "CompileError", "RuntimeError"),
            "3 mutants. Mutation score: n/a (0 detected / 0)",
        ),
        (("Killed", "Timeout", "Survived"), "3 mutants. Mutation score: 66.7% (2 detected / 3)"),
        (("Killed", "NoCoverage", "Ignored"), "3 mutants. Mutation score: 50.0% (1 detected / 2)"),
        (("Timeout",), "1 mutants. Mutation score: 100.0% (1 detected / 1)"),
    ],
)
def test_the_summary_scores_the_merged_report_as_a_run_does(
    statuses: tuple[str, ...], line: str
) -> None:
    assert summary(_statuses(*statuses), 4) == f"Merged 4 shard reports: {line}"


# --- the command line ----------------------------------------------------------------------------


def test_the_command_prints_the_score_and_writes_both_reports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    three: list[Path],
) -> None:
    capsys.readouterr()
    merged, page = tmp_path / "m.json", tmp_path / "m.html"
    argv = ["merge-reports", *map(str, three), "--json", str(merged), "--html", str(page)]
    assert _in(tmp_path, monkeypatch, argv) == 0
    out = capsys.readouterr().out
    report = _read(merged)
    assert out.startswith(summary(report, 3) + "\n")
    assert f"Wrote report to {merged.resolve()}" in out
    assert f"Wrote HTML report to {page.resolve()}" in out
    assert page.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_json_on_stdout_keeps_the_summary_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    three: list[Path],
) -> None:
    capsys.readouterr()
    assert _in(tmp_path, monkeypatch, ["merge-reports", *map(str, three), "--json", "-"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert captured.err == summary(report, 3) + "\n"


def test_a_refused_merge_names_every_problem_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    three: list[Path],
) -> None:
    capsys.readouterr()
    merged = tmp_path / "m.json"
    argv = ["merge-reports", str(three[0]), "--json", str(merged)]
    assert _in(tmp_path, monkeypatch, argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "error: the reports cannot be merged:\n  shard 2/3 is missing\n  shard 3/3 is missing\n"
    )
    assert not merged.exists()


def test_a_merge_with_nowhere_to_write_is_refused_before_reading_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "merge", lambda *a: pytest.fail("read the reports"))
    assert _in(tmp_path, monkeypatch, ["merge-reports", "a.json"]) == 2
    assert capsys.readouterr().err == "error: merge-reports needs --json or --html, or both\n"
    argv = ["merge-reports", "a.json", "--json", str(tmp_path / "no" / "m.json")]
    assert _in(tmp_path, monkeypatch, argv) == 2
    assert capsys.readouterr().err == f"error: --json directory does not exist: {tmp_path / 'no'}\n"
    assert _in(tmp_path, monkeypatch, ["merge-reports", "a.json", "--html", "-"]) == 2
    assert capsys.readouterr().err == (
        "error: --html needs a file path: stdout ('-') isn't supported\n"
    )


def test_an_unwritable_target_exits_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, three: list[Path]
) -> None:
    target = tmp_path / "taken"
    target.mkdir()  # a folder where the file should go
    argv = ["merge-reports", *map(str, three), "--json", str(target)]
    assert _in(tmp_path, monkeypatch, argv) == 2


def test_a_broken_config_does_not_stop_a_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, three: list[Path]
) -> None:
    (tmp_path / ".gdmutant.toml").write_text("not = [toml", encoding="utf-8")
    argv = ["merge-reports", *map(str, three), "--json", str(tmp_path / "m.json")]
    assert _in(tmp_path, monkeypatch, argv) == 0


def test_the_help_says_what_the_command_needs(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["merge-reports", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "exactly one for each k from 1 to n" in text
    assert "written by this gdmutant version" in text
    assert "--json" in text and "--html" in text
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "merge-reports" in capsys.readouterr().out
