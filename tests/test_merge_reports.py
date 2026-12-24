"""``gdmutant merge-reports``: the n ``--shard`` slices' reports, merged into the whole run's.

The row's promise first, through the real command line with fakes (no Godot): merging the n slice
reports of a run whose slices shared one saved baseline gives, byte for byte, the report an
unsharded run of the same mutants writes, for several n, with coverage analysis on, under
``--jobs 2``, and with a ``--since`` diff that keeps only some mutants. Every slice runs from the
one project path, as a CI matrix's runners each check out to the same path. Slices checked out in
different folders are not tested: their reports name their files differently, and do not merge.
Then every way a set of reports is refused, each named, and the command line around it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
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
from gdmutant.engine.coverage import SELF_CHECK_SAMPLE
from gdmutant.engine.loop import MutationRun
from gdmutant.engine.merge import KEY, MergeRefused, merge, shard_config, summary
from gdmutant.engine.report import stryker_report
from gdmutant.engine.runner import SuiteResult
from gdmutant.engine.shard import Shard

# Kept before the `fakes` fixture swaps it out, for the test that needs the real one.
_REAL_GODOT_VERSION = cli._godot_version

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
_COMMAND = ["--runner", "command", "--command", "my-suite", "--progress", "none"]


def _two_files(root: Path) -> list[str]:
    """A project of two sources and one test script; the sources, as the command line names them."""
    (root / "f.gd").write_text(_LONGER, encoding="utf-8")
    (root / "g.gd").write_text(_OTHER, encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_f.gd").write_text("extends GdUnitTestSuite\n", encoding="utf-8")
    return [str(root / "f.gd"), str(root / "g.gd")]


def _one_lab_file(root: Path) -> list[str]:
    (root / "t.gd").write_text(_LAB_SOURCE, encoding="utf-8")
    return [str(root / "t.gd")]


def _project(tmp_path: Path) -> Path:
    """The one project every run of a test uses. The slices' machines check it out at the same
    path, as a CI matrix's runners do, so every report names its files the same way."""
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    return root


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The command line's runner and marker, swapped for in-process fakes, for the project in this
    test's own folder."""
    _install_fakes(monkeypatch, _project(tmp_path))


def _install_fakes(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Swap the command line's runner and marker for in-process fakes. Which suite runs is picked
    by what the project at `root` holds."""
    target = root / "t.gd"

    def runner(command: list[str], timeout: float) -> Any:
        if target.exists():
            # One test file reaches line 5 and catches its change, and nothing reaches line 9.
            lab = Lab(forward={A: {0}, B: set()}, killers={_KILL_5: A})
            lab.target = target
            monkeypatch.setattr(cli, "GDScriptMarker", lambda godot: lab)
            return lab
        return _Catches(_KILLS)

    monkeypatch.setattr(cli, "CommandRunner", runner)
    monkeypatch.setattr(cli, "_godot_version", lambda godot, project: "Godot 9")
    # No git either: a `--since` diff touched lines 2 and 4 of f.gd (of its 5) and all of g.gd.
    monkeypatch.setattr(
        cli,
        "_changed_lines",
        lambda since, files: {
            str(Path(f).resolve()): {2, 4} if Path(f).name == "f.gd" else {1, 2} for f in files
        },
    )
    # No git in a fake project: the uncommitted-change warning has nothing to say here.
    monkeypatch.setattr(cli, "_unbacked_source_problem", lambda path, require_clean: None)


_CASES: dict[str, tuple[Callable[[Path], list[str]], list[str]]] = {
    "two files, coverage off": (_two_files, []),
    "coverage analysis on": (_one_lab_file, ["--coverage-analysis", "all"]),
    # Workers finish in any order, so this is where a slice's outcomes could land out of order.
    "two files, --jobs 2": (_two_files, ["--jobs", "2"]),
    # A diff keeps some mutants, so ids are positions in the kept list, not in the whole file.
    "two files, a --since diff": (_two_files, ["--since", "HEAD"]),
}


def _argv(tmp_path: Path, case: str) -> list[str]:
    make, extra = _CASES[case]
    root = _project(tmp_path)
    return ["run", *make(root), "--project", str(root), *_COMMAND, *extra]


_OFF = "two files, coverage off"


class _Runs:
    """Each case's unsharded run and its slices, each run at most once by one `_Runs`.

    Each case has a project folder of its own, because the fakes pick the suite by what the project
    holds. All the slices of a case load the one baseline that case saved, as a sharded CI run
    does."""

    def __init__(self, factory: pytest.TempPathFactory) -> None:
        self._factory = factory
        self._folders: dict[str, Path] = {}
        self._wholes: dict[str, str] = {}
        self._baselines: dict[str, Path] = {}
        self._slices: dict[tuple[str, int], list[Path]] = {}

    def _folder(self, case: str) -> Path:
        if case not in self._folders:
            self._folders[case] = self._factory.mktemp("case")
        return self._folders[case]

    def _main(self, case: str, argv: list[str]) -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            _install_fakes(monkeypatch, _project(self._folder(case)))
            assert main([*_argv(self._folder(case), case), *argv]) == 0

    def whole(self, case: str) -> str:
        """The report text of an unsharded run of the case's mutants."""
        if case not in self._wholes:
            whole = self._folder(case) / "whole.json"
            self._main(case, ["--json", str(whole)])
            self._wholes[case] = whole.read_text(encoding="utf-8")
        return self._wholes[case]

    def slices(self, case: str, n: int) -> list[Path]:
        """Run each of the n slices loading the case's one saved baseline, each writing its --json
        report. The reports, in slice order."""
        if case not in self._baselines:
            baseline = self._folder(case) / "baseline.json"
            self._main(case, ["--save-baseline", str(baseline)])
            self._baselines[case] = baseline
        if (case, n) not in self._slices:
            reports = []
            for k in range(1, n + 1):
                report = self._folder(case) / f"shard-{n}-{k}.json"
                load = ["--shard", f"{k}/{n}", "--load-baseline", str(self._baselines[case])]
                self._main(case, [*load, "--json", str(report)])
                reports.append(report)
            self._slices[case, n] = reports
        return self._slices[case, n]


@pytest.fixture
def runs(tmp_path_factory: pytest.TempPathFactory) -> _Runs:
    """Runs of this test's own, for a test whose assertions are about what the runs wrote.

    mutmut picks the tests to run against a mutant by which tests called the mutated function in its
    stats run, and a run made once and read by many tests counts only for the test that made it.
    So a test that checks a run's output makes its own runs, or a mutant there would skip it."""
    return _Runs(tmp_path_factory)


@pytest.fixture(scope="module")
def shared_runs(tmp_path_factory: pytest.TempPathFactory) -> _Runs:
    """Runs made once a module, only for the refusal tests below, which check what the merge says
    about reports and break copies of them (`_copies`), never the shared files. mutmut starts a new
    session for every mutant, so these are still made under that mutant. Making them in each of
    those tests' setup was most of the cost of every mutant in the command line's run path, and
    mutmut's cost of a test leaves its setup out, so it ran those tests first."""
    return _Runs(tmp_path_factory)


def _copies(reports: list[Path], folder: Path) -> list[Path]:
    """Copies of shared reports in a test's own folder, under the same names, to edit."""
    return [Path(shutil.copy(report, folder / report.name)) for report in reports]


# --- the row's promise ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", list(_CASES))
# 12 is one more slice than the largest case has mutants (11), so every case has an empty slice.
@pytest.mark.parametrize("n", [1, 2, 3, 7, 12])
def test_merging_the_slices_that_shared_a_saved_baseline_gives_the_unsharded_report(
    tmp_path: Path, runs: _Runs, n: int, case: str
) -> None:
    whole = runs.whole(case)
    statuses = {m["status"] for f in json.loads(whole)["files"].values() for m in f["mutants"]}
    assert {"Killed", "Survived"} <= statuses  # a merge that mixed them up would show
    if case == "coverage analysis on":
        assert "NoCoverage" in statuses  # decided from the saved map, not by each slice
    if case == "two files, a --since diff":
        files = json.loads(whole)["files"]
        kept = {
            m["location"]["start"]["line"]
            for k, f in files.items()
            if k.endswith("f.gd")
            for m in f["mutants"]
        }
        assert kept == {2, 4}  # some of f.gd's mutants, not all of them
    reports = runs.slices(case, n)
    sizes = [
        sum(len(f["mutants"]) for f in json.loads(r.read_text(encoding="utf-8"))["files"].values())
        for r in reports
    ]
    assert max(sizes) - min(sizes) <= 1 and sum(sizes) > 5
    if n == 12:
        assert 0 in sizes  # more slices than mutants: an empty slice is still a slice
    merged = tmp_path / "merged.json"
    argv = ["merge-reports", *map(str, reports), "--json", str(merged)]
    assert main(argv) == 0
    assert merged.read_text(encoding="utf-8") == whole


def test_the_order_the_reports_are_given_in_does_not_matter(tmp_path: Path, runs: _Runs) -> None:
    whole = runs.whole(_OFF)
    reports = runs.slices(_OFF, 3)
    merged = tmp_path / "merged.json"
    argv = ["merge-reports", *map(str, reversed(reports)), "--json", str(merged)]
    assert main(argv) == 0
    assert merged.read_text(encoding="utf-8") == whole


# --- what a slice's report carries ---------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def test_a_slice_says_which_it_is_and_what_it_ran_under_and_a_whole_run_does_not(
    runs: _Runs,
) -> None:
    first, second = (_read(r) for r in runs.slices(_OFF, 2))
    assert first["config"] == {
        KEY: {
            "version": __version__,
            "shard": "1/2",
            "mutants": first["config"][KEY]["mutants"],
            "settings": {
                "command": "my-suite",
                "coverage-analysis": "off",
                "coverage-self-check": str(SELF_CHECK_SAMPLE),
                "exclude-tests": "[]",
                "allow-failing-tests": "false",
                "godot": "godot",
                "runner": "command",
                "since": "null",
                "tests": "res://test",
                "timeout": "None",
            },
        }
    }
    assert second["config"][KEY]["shard"] == "2/2"
    assert {f["language"] for f in first["files"].values()} == {"gdscript"}
    held = [m for r in (first, second) for f in r["files"].values() for m in f["mutants"]]
    assert first["config"][KEY]["mutants"] == len(held)
    assert "config" not in json.loads(runs.whole(_OFF))


def test_a_slices_mutant_keeps_the_id_the_whole_run_gives_it(runs: _Runs) -> None:
    whole = json.loads(runs.whole(_OFF))
    for report in runs.slices(_OFF, 3):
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
    argv = [*_argv(tmp_path, "two files, coverage off"), "--since", "HEAD", "--json"]
    reports = [tmp_path / f"s{k}.json" for k in (1, 2)]
    for k, report in enumerate(reports, start=1):
        assert main([*argv, str(report), "--shard", f"{k}/2"]) == 0
    details = _read(reports[0])["config"][KEY]
    assert details["mutants"] == 0
    # The same settings a slice that ran mutants records, so the two kinds of slice compare alike.
    assert details["settings"] == {
        "command": "my-suite",
        "coverage-analysis": "off",
        "coverage-self-check": str(SELF_CHECK_SAMPLE),
        "exclude-tests": "[]",
        "allow-failing-tests": "false",
        "godot": "godot",
        "runner": "command",
        "since": '{"f.gd": [], "g.gd": []}',
        "tests": "res://test",
        "timeout": "None",
    }
    whole = tmp_path / "whole.json"
    assert main([*argv, str(whole)]) == 0
    merged = tmp_path / "merged.json"
    capsys.readouterr()
    rc = main(["merge-reports", *map(str, reports), "--json", str(merged)])
    assert rc == 0
    assert merged.read_text(encoding="utf-8") == whole.read_text(encoding="utf-8")
    assert "Merged 2 shard reports: 0 mutants. Mutation score: n/a (0 detected / 0)" in (
        capsys.readouterr().out
    )


# `--save-baseline` is not here: it is refused with `--shard`, before any of this.
@pytest.mark.parametrize("flag", ["--resume", "--load-baseline"])
@pytest.mark.usefixtures("fakes")
def test_a_slice_of_a_run_whose_diff_touched_nothing_starts_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    # Either flag, with coverage analysis on, is what makes a run that has mutants ask
    # Godot its version. A slice with none must not: its report leaves the version out anyway.
    _since_nothing(monkeypatch)
    monkeypatch.setattr(cli, "_godot_version", _REAL_GODOT_VERSION)
    started: list[object] = []

    def no_process(*args: object, **kwargs: object) -> object:
        started.append(args)
        raise AssertionError("a process was started")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    argv = [*_argv(tmp_path, "coverage analysis on"), "--since", "HEAD", "--shard", "1/2"]
    report = tmp_path / "s1.json"
    assert main([*argv, flag, str(tmp_path / "state.json"), "--json", str(report)]) == 0
    assert started == []
    assert _read(report)["config"][KEY]["mutants"] == 0


# --- refusals ------------------------------------------------------------------------------------


@pytest.fixture
def three(tmp_path: Path, shared_runs: _Runs) -> list[Path]:
    """Copies of the three slice reports of one run, to break in the tests below. Each report names
    its files by full path, so the files are renamed to their short names in all three alike, which
    leaves a set that still merges and messages short enough to read."""
    return [_short_names(report) for report in _copies(shared_runs.slices(_OFF, 3), tmp_path)]


def _short_names(report: Path) -> Path:
    return _edit(report, lambda d: d.update(files={Path(k).name: v for k, v in d["files"].items()}))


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
            target = target[int(key)] if isinstance(target, list) else target[key]
        last = path[-1]
        target[int(last) if isinstance(target, list) else last] = value

    return change


_DETAILS = "its shard details are not in the form gdmutant writes"
_LOCATION = "a mutant of f.gd has no location in the form gdmutant writes"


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
        # A leading zero: the same number as another id, under a spelling the report never writes.
        (["files", "f.gd", "mutants", "0", "id"], "00", "a mutant of f.gd has no whole-number id"),
        (["files", "f.gd", "mutants", "0", "id"], "04", "a mutant of f.gd has no whole-number id"),
        (["schemaVersion"], 2, "it has no schemaVersion"),
        (["thresholds"], [80, 60], "it has no thresholds"),
        (
            ["files", "f.gd", "mutants", "0", "mutatorName"],
            None,
            "a mutant of f.gd has no mutatorName",
        ),
        (["files", "f.gd", "mutants", "0", "location"], None, _LOCATION),
        (["files", "f.gd", "mutants", "0", "location", "start"], 4, _LOCATION),
        (["files", "f.gd", "mutants", "0", "location", "end"], None, _LOCATION),
        (["files", "f.gd", "mutants", "0", "location", "start", "line"], "2", _LOCATION),
        (["files", "f.gd", "mutants", "0", "location", "end", "column"], 1.5, _LOCATION),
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


def test_one_mutant_in_two_slices_under_a_zero_padded_id_is_refused(three: list[Path]) -> None:
    # "4" and "04" are one mutant. The overlap check compares the ids as written, so the padded
    # spelling has to be refused before it gets there.
    mutant = _read(three[0])["files"]["f.gd"]["mutants"][0]
    padded = {**mutant, "id": "0" + mutant["id"]}
    _edit(three[1], lambda data: data["files"]["f.gd"]["mutants"].append(padded))
    assert _refused(three) == [
        f"{three[1]} is not a gdmutant --shard report: a mutant of f.gd has no whole-number id"
    ]


def test_a_slice_from_another_version_is_refused(three: list[Path]) -> None:
    _edit(three[1], _set(["config", KEY, "version"], "0.0.1"))
    assert _refused(three) == [
        f"{three[1]} was written by gdmutant 0.0.1, and this is gdmutant {__version__}"
    ]


def test_slices_of_different_splits_are_refused_and_each_is_named(
    tmp_path: Path, three: list[Path], shared_runs: _Runs
) -> None:
    two = [_short_names(report) for report in _copies(shared_runs.slices(_OFF, 2), tmp_path)]
    problems = _refused([three[0], two[1]])
    assert problems[0] == (
        "the reports split the run into different numbers of shards: "
        f"{three[0]} is 1/3, {two[1]} is 2/2"
    )
    # Two different splits deal the mutants out differently, so they also share some.
    assert len(problems) > 1 and all(p.startswith("mutant ") for p in problems[1:])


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
    assert main(argv) == 0
    out = capsys.readouterr().out
    report = _read(merged)
    assert out.startswith(summary(report, 3) + "\n")
    assert f"Wrote report to {merged.resolve()}" in out
    assert f"Wrote HTML report to {page.resolve()}. Open it in a browser.\n" in out
    assert page.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_json_on_stdout_keeps_the_summary_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    three: list[Path],
) -> None:
    capsys.readouterr()
    assert main(["merge-reports", *map(str, three), "--json", "-"]) == 0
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
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "error: the reports cannot be merged:\n  shard 2/3 is missing\n  shard 3/3 is missing\n"
    )
    assert not merged.exists()


@pytest.mark.parametrize("key", ["schemaVersion", "thresholds"])
def test_slices_that_all_lack_a_top_level_key_are_refused_by_name_and_nothing_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], three: list[Path], key: str
) -> None:
    # Missing from every slice, the slices still agree with each other, so only the shape check
    # stands between them and a merged report that has to copy the key from the first one.
    for report in three:
        _edit(report, lambda data: data.pop(key))
    capsys.readouterr()
    merged, page = tmp_path / "m.json", tmp_path / "m.html"
    argv = ["merge-reports", *map(str, three), "--json", str(merged), "--html", str(page)]
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: the reports cannot be merged:\n" + "".join(
        f"  {report} is not a gdmutant --shard report: it has no {key}\n" for report in three
    )
    assert not merged.exists() and not page.exists()


def test_a_merge_with_nowhere_to_write_is_refused_before_reading_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "merge", lambda *a: pytest.fail("read the reports"))
    assert main(["merge-reports", "a.json"]) == 2
    assert capsys.readouterr().err == "error: merge-reports needs --json or --html, or both\n"
    argv = ["merge-reports", "a.json", "--json", str(tmp_path / "no" / "m.json")]
    assert main(argv) == 2
    assert capsys.readouterr().err == f"error: --json directory does not exist: {tmp_path / 'no'}\n"
    assert main(["merge-reports", "a.json", "--html", "-"]) == 2
    assert capsys.readouterr().err == (
        "error: --html needs a file path: stdout ('-') isn't supported\n"
    )


def test_an_unwritable_target_exits_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, three: list[Path]
) -> None:
    target = tmp_path / "taken"
    target.mkdir()  # a folder where the file should go
    argv = ["merge-reports", *map(str, three), "--json", str(target)]
    assert main(argv) == 2


def test_a_broken_config_does_not_stop_a_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, three: list[Path]
) -> None:
    broken = tmp_path / "broken.toml"
    broken.write_text("not = [toml", encoding="utf-8")
    monkeypatch.setattr(cli, "_CONFIG_FILENAME", str(broken))
    assert main(["run", "x.gd", "--dry-run"]) == 2  # the config does stop a run
    argv = ["merge-reports", *map(str, three), "--json", str(tmp_path / "m.json")]
    assert main(argv) == 0


def _words(text: str) -> str:
    return " ".join(text.split())


def test_the_help_says_what_the_command_needs(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["merge-reports", "--help"])
    text = _words(capsys.readouterr().out)
    assert "merge-reports [-h] [--json JSON_PATH] [--html HTML_PATH] report [report ...]" in text
    for line in (
        "Merge the --json reports of the n slices of one --shard run into the report an unsharded "
        "run of the same mutants gives, and print the whole run's score. The reports are refused "
        "(exit 2), with every problem named, unless there is exactly one for each k from 1 to n, "
        "all written by this gdmutant version, of the same sources, under the same settings "
        "(--shard aside), with no mutant in two of them and none missing.",
        "report the JSON report each slice's --shard run wrote with --json",
        "--json JSON_PATH write the merged mutation-testing-elements JSON report here (use - for "
        "stdout)",
        "--html HTML_PATH write the merged report as one self-contained HTML file here",
    ):
        assert line in text
    with pytest.raises(SystemExit):
        main(["--help"])
    assert (
        "merge-reports merge the JSON reports of every --shard k/n slice into the report of the "
        "whole run" in _words(capsys.readouterr().out)
    )


def test_a_report_with_ids_for_some_other_run_fails_loudly(tmp_path: Path) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    run = MutationRun(())
    with pytest.raises(ValueError, match="zip"):
        stryker_report(run, str(path), _LONGER, "gdscript", ids=[0])
