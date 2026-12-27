"""``--save-baseline`` and ``--load-baseline``: one saved coverage map, many slices.

The row's promises, each pinned here with fakes (no Godot): a ``--shard`` slice that loads a saved
map runs no marker pass of its own and gives the verdicts of a slice that ran it, and a map saved
before a script changed is refused. The slice still runs its own unmutated suite, and a red one, or
one that ran a different number of tests, is refused (FG-3.3). Then the file's own rules, and the
command line around it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import MarkerRunner
from test_journal import _LONGER, _OTHER
from test_selection import _KILL_5, A, B, Lab
from test_selection import _SOURCE as _LAB_SOURCE

import gdmutant.cli as cli
from gdmutant import __version__
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.cli import main, run_mutation, run_mutation_paths, save_baseline
from gdmutant.engine.coverage import CoverageAnalysis, MarkedCopy
from gdmutant.engine.journal import mutant_key
from gdmutant.engine.loop import (
    BaselineFailed,
    CoverageRunFailed,
    MutationRun,
    measure,
    run,
    run_paths,
)
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG
from gdmutant.engine.runner import SuiteResult
from gdmutant.engine.saved_baseline import (
    FORMAT,
    MutantCoverage,
    SavedBaseline,
    SavedBaselineRefused,
    SavedCoverage,
    load,
    save,
)
from gdmutant.engine.shard import Shard
from gdmutant.engine.spans import Span

# --- a slice that loads the map runs no pass of its own, and agrees ------------------------------


@dataclass
class _Counted(Lab):
    """`test_selection.Lab`, counting every suite it is asked to run: whole, selected or marked."""

    suite_runs: int = 0
    marker_runs: int = 0

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.suite_runs += 1
        return super().run(project_dir, timeout)

    def run_selected(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        self.suite_runs += 1
        return super().run_selected(project_dir, files, timeout)

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.marker_runs += 1
        return super().run_markers(project_dir, timeout)

    def run_markers_files(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        self.marker_runs += 1
        return super().run_markers_files(project_dir, files, timeout)


@dataclass
class _NoPasses(_Counted):
    """A lab for a slice that loaded the map: any attempt at a marker run fails the test."""

    def mark(self, copy_dir: str, files: Mapping[str, tuple[str, Sequence[Mutant]]]) -> MarkedCopy:
        raise AssertionError("a slice that loaded the map marked a copy")

    def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        raise AssertionError("a slice that loaded the map ran a marker pass")

    def run_markers_files(
        self, project_dir: str, files: Sequence[str], timeout: float | None = None
    ) -> SuiteResult:
        raise AssertionError("a slice that loaded the map ran a marker pass")


def _lab(kind: type[_Counted] = _Counted) -> _Counted:
    # One test file reaches line 5, nothing reaches line 9, and the selected set fails unmutated:
    # every kind of plan a mutant can get, the trust check included.
    return kind(dirty={(A,)}, forward={A: {0}, B: set()}, killers={_KILL_5: A})


def _target(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    target = root / "t.gd"
    target.write_text(_LAB_SOURCE, encoding="utf-8")
    return target


def _slice(
    root: Path, mode: CoverageAnalysis, shard: Shard, lab: _Counted, saved: SavedBaseline | None
) -> MutationRun:
    target = _target(root)
    lab.target = target
    adapter, _ = cli._shard_scoped(ADAPTER, {str(target): _LAB_SOURCE}, str(root), shard)
    return run(
        str(root),
        str(target),
        _LAB_SOURCE,
        lab,
        adapter,
        coverage=mode,
        marker=None if mode is CoverageAnalysis.OFF else lab,
        saved=saved,
    )


def _facts(result: MutationRun, root: Path) -> list[tuple[object, ...]]:
    """Everything a slice decided, per mutant, plus the run-level counts its summary prints."""
    return [
        (
            mutant_key(str(root), o.mutant),
            o.verdict,
            o.self_checked,
            o.selected,
            o.order_coupled,
            o.files,
        )
        for o in result.outcomes
    ] + [("counts", result.no_coverage, result.test_files, result.order_dependent, result.selected)]


def _saved_through_a_file(tmp_path: Path, mode: CoverageAnalysis) -> tuple[SavedBaseline, int]:
    """The save step on a checkout of its own, written to a file and read back the way another
    machine would, and how many suites (baseline and marker passes) it ran."""
    root = tmp_path / "saver"
    target = _target(root)
    lab = _lab()
    lab.target = target
    state = measure(
        str(root),
        {str(target): _LAB_SOURCE},
        lab,
        ADAPTER,
        coverage=mode,
        marker=None if mode is CoverageAnalysis.OFF else lab,
    )
    path = tmp_path / "baseline.json"
    save(str(path), state, str(root), {str(target): _LAB_SOURCE}, {}, "v", [])
    other = tmp_path / "elsewhere"
    loaded = load(str(path), str(other), {str(_target(other)): _LAB_SOURCE}, {}, "v", [])
    return loaded, lab.suite_runs + lab.marker_runs


@pytest.mark.parametrize("mode", list(CoverageAnalysis))
@pytest.mark.parametrize("n", [1, 2, 3])
def test_a_slice_given_a_saved_map_runs_no_coverage_pass_and_agrees(
    tmp_path: Path, mode: CoverageAnalysis, n: int
) -> None:
    saved, save_runs = _saved_through_a_file(tmp_path, mode)
    # The save step ran the baseline, and one marker pass per pass the mode has, and nothing else.
    passes = {CoverageAnalysis.OFF: 0, CoverageAnalysis.ALL: 1, CoverageAnalysis.PER_FILE: 2}
    assert save_runs == 1 + passes[mode]
    seen: set[object] = set()
    for k in range(1, n + 1):
        own = _lab()
        computed = _slice(tmp_path / f"own{k}", mode, Shard(k, n), own, None)
        loading = _lab(_NoPasses)
        loaded = _slice(tmp_path / f"load{k}", mode, Shard(k, n), loading, saved)
        assert _facts(loaded, tmp_path / f"load{k}") == _facts(computed, tmp_path / f"own{k}")
        # The same suites run, its own baseline included, and no marker pass at all.
        assert loading.selections == own.selections
        assert loading.suite_runs == own.suite_runs
        assert loading.marker_runs == 0
        assert own.marker_runs == passes[mode]
        seen.update(o.mutant.span for o in loaded.outcomes)
    assert len(seen) >= 3  # the slices together ran mutants on both lines, not nothing


def test_the_saved_map_holds_every_kind_of_plan_so_the_agreement_means_something(
    tmp_path: Path,
) -> None:
    saved, _ = _saved_through_a_file(tmp_path, CoverageAnalysis.PER_FILE)
    assert saved.coverage is not None
    entries = list(saved.coverage.mutants.values())
    assert len(entries) == 6
    assert {entry.reached for entry in entries} == {True, False}
    assert {entry.files for entry in entries if entry.reached} == {(A,)}
    assert {type(entry.spot) for entry in entries} == {int}  # each mutant's own marker spot
    assert saved.coverage.selecting is True
    assert saved.coverage.test_files == 2
    whole, _ = _saved_through_a_file(tmp_path / "all", CoverageAnalysis.ALL)
    assert whole.coverage is not None
    assert (whole.coverage.selecting, whole.coverage.test_files) == (False, 0)
    assert whole.coverage.order_dependent == frozenset()


def test_a_slice_that_loaded_a_per_file_map_says_what_it_selected(tmp_path: Path) -> None:
    saved, _ = _saved_through_a_file(tmp_path, CoverageAnalysis.PER_FILE)
    root = tmp_path / "slice"
    target = _target(root)
    lab = _lab(_NoPasses)
    lab.target = target
    lines: list[str] = []
    run(
        str(root),
        str(target),
        _LAB_SOURCE,
        lab,
        ADAPTER,
        progress=lines.append,
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
        saved=saved,
    )
    assert "running the unmutated (baseline) suite ..." in lines
    assert "using the saved coverage map, so the marker run does not run again ..." in lines
    summary = [line for line in lines if line.startswith("coverage: ")]
    assert len(summary) == 1
    assert " run only the test files that reach them, out of 2, and " in summary[0]


def test_several_files_load_the_map_through_run_paths_and_agree(tmp_path: Path) -> None:
    def project(root: Path) -> dict[str, str]:
        root.mkdir(parents=True)
        (root / "f.gd").write_text(_LONGER, encoding="utf-8")
        (root / "g.gd").write_text(_OTHER, encoding="utf-8")
        return {str(root / "f.gd"): _LONGER, str(root / "g.gd"): _OTHER}

    @dataclass
    class Catches:
        calls: int = 0

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            self.calls += 1
            text = (Path(project_dir) / "f.gd").read_text(encoding="utf-8")
            return SuiteResult(tests=3, failures=int(">=" in text), errors=0)

    saver = Catches()
    sources = project(tmp_path / "saver")
    state = measure(str(tmp_path / "saver"), sources, saver, ADAPTER)
    assert saver.calls == 1
    for k in (1, 2):
        own, loading = Catches(), Catches()
        runs = []
        for root, runner, saved in ((f"own{k}", own, None), (f"load{k}", loading, state)):
            here = project(tmp_path / root)
            adapter, _ = cli._shard_scoped(ADAPTER, here, str(tmp_path / root), Shard(k, 2))
            result = run_paths(str(tmp_path / root), here, runner, adapter, saved=saved)
            runs.append(
                [
                    (mutant_key(str(tmp_path / root), o.mutant), o.verdict)
                    for r in result.values()
                    for o in r.outcomes
                ]
            )
        assert runs[0] == runs[1]
        assert loading.calls == own.calls  # its own baseline included


class _Red:
    """A slice machine whose unmutated suite fails, whatever the map saved elsewhere says."""

    def __init__(self, tests: int = 4, failures: int = 1) -> None:
        self.result = SuiteResult(tests=tests, failures=failures, errors=0)
        self.calls = 0

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.calls += 1
        return self.result


def _red_slice(root: Path, saved: SavedBaseline, runner: _Red, many: bool) -> object:
    target = _target(root)
    adapter, _ = cli._shard_scoped(ADAPTER, {str(target): _LAB_SOURCE}, str(root), Shard(1, 1))
    if many:
        return run_paths(str(root), {str(target): _LAB_SOURCE}, runner, adapter, saved=saved)
    return run(str(root), str(target), _LAB_SOURCE, runner, adapter, saved=saved)


@pytest.mark.parametrize("many", [False, True], ids=["run", "run_paths"])
@pytest.mark.parametrize("mode", list(CoverageAnalysis))
def test_a_slice_whose_own_suite_is_red_is_refused_not_scored(
    tmp_path: Path, mode: CoverageAnalysis, many: bool
) -> None:
    saved, _ = _saved_through_a_file(tmp_path, mode)
    red = _Red()
    with pytest.raises(BaselineFailed, match="the unmutated test suite failed"):
        _red_slice(tmp_path / "slice", saved, red, many)
    assert red.calls == 1  # the baseline, and no mutant after it


@pytest.mark.parametrize("many", [False, True], ids=["run", "run_paths"])
def test_a_slice_whose_suite_ran_other_tests_is_refused(tmp_path: Path, many: bool) -> None:
    saved, _ = _saved_through_a_file(tmp_path, CoverageAnalysis.PER_FILE)
    green = _Red(tests=3, failures=0)  # the save machine's suite ran 4
    with pytest.raises(SavedBaselineRefused) as raised:
        _red_slice(tmp_path / "slice", saved, green, many)
    assert str(raised.value) == (
        "the unmutated suite ran 3 tests here, and 4 where the saved baseline was made, so its "
        "coverage map does not describe this suite. Check that both machines are set up the same "
        "way, then save it again with --save-baseline."
    )
    assert green.calls == 1


def test_the_save_step_runs_its_baseline_in_an_isolated_copy(tmp_path: Path) -> None:
    target = _target(tmp_path / "project")
    seen: list[str] = []

    @dataclass
    class Where:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            seen.append(project_dir)
            return SuiteResult(tests=2, failures=0, errors=0)

    measure(str(tmp_path / "project"), {str(target): _LAB_SOURCE}, Where(), ADAPTER)
    assert len(seen) == 1
    assert Path(seen[0]).resolve() != (tmp_path / "project").resolve()


def test_the_save_step_refuses_coverage_a_runner_cannot_do(tmp_path: Path) -> None:
    target = _target(tmp_path / "project")
    with pytest.raises(CoverageRunFailed, match="needs a language adapter"):
        measure(
            str(tmp_path / "project"),
            {str(target): _LAB_SOURCE},
            MarkerRunner(str(target), "@never@"),
            ADAPTER,
            coverage=CoverageAnalysis.ALL,
        )


def test_the_save_step_refuses_per_file_for_a_runner_that_cannot_select(tmp_path: Path) -> None:
    target = _target(tmp_path / "project")

    class MarksOnly:
        """Can run the marked copy, but not a named list of test files."""

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            return SuiteResult(tests=4, failures=0, errors=0)

        def run_markers(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            pytest.fail("a marker run started for a map the runner could never use")

    with pytest.raises(CoverageRunFailed, match="per-file needs a runner that can run a named"):
        measure(
            str(tmp_path / "project"),
            {str(target): _LAB_SOURCE},
            MarksOnly(),
            ADAPTER,
            coverage=CoverageAnalysis.PER_FILE,
            marker=_lab(),
        )


def test_the_save_step_says_what_it_runs(tmp_path: Path) -> None:
    target = _target(tmp_path)
    lab = _lab()
    lab.target = target
    lines: list[str] = []
    measure(
        str(tmp_path),
        {str(target): _LAB_SOURCE},
        lab,
        ADAPTER,
        progress=lines.append,
        coverage=CoverageAnalysis.ALL,
        marker=lab,
    )
    assert "running the unmutated (baseline) suite ..." in lines
    assert "running the suite once with coverage markers ..." in lines


def test_the_save_step_warns_about_the_files_that_did_not_compile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "f.gd"
    source.write_text(_LONGER, encoding="utf-8")

    class BrokenAddon:
        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            broken = str(Path(project_dir) / "addon.gd")
            return SuiteResult(tests=3, failures=0, errors=0, uncompiled=(broken,))

    state = measure(str(tmp_path), {str(source): _LONGER}, BrokenAddon(), ADAPTER)
    assert state.tests == 3
    assert "these files did not compile: addon.gd." in capsys.readouterr().err


def test_a_header_whose_sources_or_scripts_are_not_mappings_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    path = _saved_file(root)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["sources"] = "f.gd"
    data["scripts"] = "x"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SavedBaselineRefused) as raised:
        _load(root, path)
    assert str(raised.value) == (
        f"{path} was saved for a different run:\n"
        "  it mutated , and this run mutates f.gd\n"
        "  tests/test_f.gd is new since\n"
        "Save it again with --save-baseline on this checkout, with the same settings."
    )


def test_the_save_step_refuses_a_source_outside_the_project(tmp_path: Path) -> None:
    from gdmutant.engine.loop import SourceOutsideProject

    target = _target(tmp_path / "elsewhere")
    (tmp_path / "project").mkdir()
    with pytest.raises(SourceOutsideProject) as raised:
        measure(str(tmp_path / "project"), {str(target): _LAB_SOURCE}, _lab(), ADAPTER)
    assert "so --save-baseline cannot name its mutants the same way on every machine" in str(
        raised.value
    )
    assert str(raised.value).endswith("or drop --save-baseline.")


def test_a_slice_that_loads_a_map_still_prepares_and_runs_its_own_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = _target(tmp_path)
    prepared: list[str] = []

    @dataclass
    class Preparing:
        runs: int = 0

        def prepare(self, project_dir: str) -> None:
            prepared.append(project_dir)

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            self.runs += 1
            broken = str(Path(project_dir) / "x.gd")
            return SuiteResult(tests=7, failures=0, errors=0, uncompiled=(broken,))

    runner = Preparing()
    lines: list[str] = []
    adapter, _ = cli._shard_scoped(ADAPTER, {str(target): _LAB_SOURCE}, str(tmp_path), Shard(9, 9))
    run(
        str(tmp_path),
        str(target),
        _LAB_SOURCE,
        runner,
        adapter,
        progress=lines.append,
        saved=SavedBaseline(7),
    )
    assert prepared == [str(tmp_path)]
    assert runner.runs == 1  # an empty slice, so only its own baseline ran
    assert lines[:2] == [
        "preparing the project (one-time; on a fresh checkout this can take minutes)",
        "running the unmutated (baseline) suite ...",
    ]
    assert capsys.readouterr().err == (
        "warning: in the unmutated project, these files did not compile: x.gd. The tests that "
        "load them did not run, so a mutant only they would catch is reported as surviving.\n"
    )


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_the_uncompiled_warning_survives_a_stderr_that_is_gone(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    from gdmutant.engine import loop

    class Gone:
        def write(self, text: str) -> int:
            raise error("stderr is gone")

        def flush(self) -> None:
            raise error("stderr is gone")

    monkeypatch.setattr("sys.stderr", Gone())
    loop._warn_uncompiled(("x.gd",))  # says nothing, and does not stop the run


# --- the map refuses what it was not made for ----------------------------------------------------


def _key_mutant(line: int = 5) -> Mutant:
    return Mutant("t.gd", Span(line, 10, line, 11), "op", ">", ">=")


def _coverage(mode: str = "all", **entries: MutantCoverage) -> SavedCoverage:
    return SavedCoverage(
        mode=mode, selecting=False, test_files=0, order_dependent=frozenset(), mutants=entries
    )


def test_a_mutant_the_map_does_not_hold_is_refused_not_run_against_everything(
    tmp_path: Path,
) -> None:
    coverage = _coverage(**{mutant_key(str(tmp_path), _key_mutant(5)): MutantCoverage(0, True)})
    assert coverage.find(str(tmp_path), _key_mutant(5)) == MutantCoverage(0, True)
    with pytest.raises(SavedBaselineRefused) as raised:
        coverage.find(str(tmp_path), _key_mutant(9))
    assert str(raised.value) == (
        "the saved baseline has no coverage entry for the mutant at t.gd:9:10 (op), so it was "
        "saved for other mutants. Save it again with --save-baseline."
    )


@pytest.mark.parametrize(
    ("saved_mode", "asked", "said"),
    [
        (None, CoverageAnalysis.ALL, "off"),
        ("all", CoverageAnalysis.PER_FILE, "all"),
        ("per-file", CoverageAnalysis.ALL, "per-file"),
    ],
)
def test_a_map_made_under_another_coverage_mode_is_refused(
    tmp_path: Path, saved_mode: str | None, asked: CoverageAnalysis, said: str
) -> None:
    target = _target(tmp_path)
    lab = _lab(_NoPasses)
    lab.target = target
    saved = SavedBaseline(
        4,
        None if saved_mode is None else _coverage(saved_mode),
    )
    with pytest.raises(SavedBaselineRefused) as raised:
        run(str(tmp_path), str(target), _LAB_SOURCE, lab, ADAPTER, coverage=asked, saved=saved)
    assert str(raised.value) == (
        f"the saved baseline was made with --coverage-analysis {said}, and this run asks for "
        f"{asked.value}. Save it again with the same setting."
    )
    assert lab.suite_runs == 1  # its own baseline, and no mutant


def test_a_saved_map_still_needs_a_runner_that_can_select(tmp_path: Path) -> None:
    target = _target(tmp_path)
    saved = SavedBaseline(3, _coverage("per-file"))  # the count MarkerRunner's suite reports
    with pytest.raises(CoverageRunFailed, match="per-file needs a runner"):
        run(
            str(tmp_path),
            str(target),
            _LAB_SOURCE,
            MarkerRunner(str(target), "@never@"),
            ADAPTER,
            coverage=CoverageAnalysis.PER_FILE,
            saved=saved,
        )


# --- the file -------------------------------------------------------------------------------------


def _project_with_tests(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    source = root / "f.gd"
    source.write_text(_LONGER, encoding="utf-8")
    tests = root / "tests"
    tests.mkdir(exist_ok=True)
    test = tests / "test_f.gd"
    test.write_text("extends GdUnitTestSuite\n", encoding="utf-8")
    return source, test


_STATE = SavedBaseline(
    3,
    SavedCoverage(
        mode="per-file",
        selecting=True,
        test_files=2,
        order_dependent=frozenset({4}),
        mutants={
            '["f.gd", 1, 2, 1, 3, "op", ">", ">="]': MutantCoverage(4, True, (A, B)),
            '["f.gd", 2, 2, 2, 3, "op", "<", "<="]': MutantCoverage(None, True, None),
            '["f.gd", 3, 2, 3, 3, "op", "1", "2"]': MutantCoverage(5, False, None),
        },
    ),
)


def _saved_file(root: Path, settings: Mapping[str, str] | None = None) -> Path:
    source, test = _project_with_tests(root)
    path = root.parent / f"{root.name}.baseline.json"
    save(
        str(path),
        _STATE,
        str(root),
        {str(source): _LONGER},
        settings or {"runner": "gut"},
        __version__,
        [str(source), str(test)],
    )
    return path


def _load(root: Path, path: Path, settings: Mapping[str, str] | None = None) -> SavedBaseline:
    source = root / "f.gd"
    return load(
        str(path),
        str(root),
        {str(source): source.read_text(encoding="utf-8")},
        settings or {"runner": "gut"},
        __version__,
        [str(source), str(root / "tests" / "test_f.gd")],
    )


def test_a_saved_baseline_reads_back_exactly_as_it_was_written(tmp_path: Path) -> None:
    path = _saved_file(tmp_path / "p")
    assert _load(tmp_path / "p", path) == _STATE
    assert not path.with_name(path.name + ".new").exists()  # written through a rename
    raw = path.read_bytes()
    data = json.loads(raw)
    # One stable layout, so two saves of the same run are the same bytes and a diff reads well.
    assert raw == (json.dumps(data, indent=1, sort_keys=True) + "\n").encode()
    assert (data["kind"], data["format"], data["gdmutant"]) == (
        "gdmutant baseline",
        FORMAT,
        __version__,
    )
    assert data["sources"].keys() == {"f.gd"}
    assert data["scripts"].keys() == {"tests/test_f.gd"}  # the tests are hashed, and by name
    assert data["settings"] == {"runner": "gut"}


def test_a_baseline_with_no_coverage_map_reads_back_without_one(tmp_path: Path) -> None:
    source, _ = _project_with_tests(tmp_path / "p")
    path = tmp_path / "b.json"
    plain = SavedBaseline(1)
    save(str(path), plain, str(tmp_path / "p"), {str(source): _LONGER}, {}, "v", [])
    assert load(str(path), str(tmp_path / "p"), {str(source): _LONGER}, {}, "v", []) == plain


def test_a_map_whose_test_script_changed_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    path = _saved_file(root)
    (root / "tests" / "test_f.gd").write_text("extends GdUnitTestSuite\n# now\n", encoding="utf-8")
    with pytest.raises(SavedBaselineRefused) as raised:
        _load(root, path)
    assert str(raised.value) == (
        f"{path} was saved for a different run:\n"
        "  tests/test_f.gd has changed since\n"
        "Save it again with --save-baseline on this checkout, with the same settings."
    )


def test_a_map_whose_source_changed_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    path = _saved_file(root)
    (root / "f.gd").write_text(_LONGER + "\n", encoding="utf-8")
    with pytest.raises(SavedBaselineRefused, match="  f.gd has changed since\n"):
        _load(root, path)


def test_a_new_or_missing_script_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    path = _saved_file(root)
    source = root / "f.gd"
    with pytest.raises(SavedBaselineRefused) as raised:
        load(
            str(path),
            str(root),
            {str(source): _LONGER},
            {"runner": "gut"},
            __version__,
            [str(source), str(root / "tests" / "new.gd")],
        )
    assert "  tests/new.gd is new since\n  tests/test_f.gd is gone since\n" in str(raised.value)


def test_a_map_saved_under_other_settings_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    path = _saved_file(root)
    with pytest.raises(SavedBaselineRefused, match="  runner was 'gut', and is now 'gdunit4'\n"):
        _load(root, path, {"runner": "gdunit4"})


def test_a_map_the_same_project_checked_out_elsewhere_loads(tmp_path: Path) -> None:
    path = _saved_file(tmp_path / "one")
    _project_with_tests(tmp_path / "two" / "deeper")
    assert _load(tmp_path / "two" / "deeper", path) == _STATE


def _rewritten(path: Path, change: Any) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda d: d.update(gdmutant="0.0.1"), "was saved by gdmutant 0.0.1 (format 2)"),
        (lambda d: d.update(format=99), "(format 99), and this is gdmutant"),
    ],
)
def test_a_map_from_another_version_or_format_is_refused(
    tmp_path: Path, change: Any, said: str
) -> None:
    path = _saved_file(tmp_path / "p")
    _rewritten(path, change)
    with pytest.raises(SavedBaselineRefused) as raised:
        _load(tmp_path / "p", path)
    message = str(raised.value)
    assert said in message
    assert f"this is gdmutant {__version__} (format {FORMAT})" in message
    assert message.endswith(
        "Its mutants may not match this version's. Save it again with --save-baseline."
    )


def _set(*keys: str, value: object) -> Any:
    def change(data: dict[str, Any]) -> None:
        target = data
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return change


def _first_mutant(key: str, value: object) -> Any:
    def change(data: dict[str, Any]) -> None:
        data["coverage"]["mutants"][0][key] = value

    return change


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_set("tests", value=0), "its baseline ran no tests"),
        (_set("tests", value=True), "the baseline's test count is not a whole number"),
        (_set("tests", value=2.0), "the baseline's test count is not a whole number"),
        (_set("tests", value=None), "the baseline's test count is not a whole number"),
        (_set("coverage", value=[]), "its coverage map is not an object"),
        (_set("coverage", "mode", value=1), "its coverage map does not say how it was made"),
        (_set("coverage", "selecting", value=1), "its coverage map does not say how it was made"),
        (
            _set("coverage", "order_dependent", value={}),
            "its order-dependent spots are not a list",
        ),
        (_set("coverage", "order_dependent", value=["4"]), "a spot is not a whole number"),
        (
            _set("coverage", "failing", value=[4]),
            "its list of failing test files is not a list of names",
        ),
        (_set("coverage", "mutants", value={}), "its coverage map holds no list of mutants"),
        (_set("coverage", "mutants", value=[1]), "a coverage entry names no mutant"),
        (_first_mutant("mutant", "f.gd"), "a coverage entry names no mutant"),
        (_first_mutant("spot", "4"), "a spot is not a whole number"),
        (
            _first_mutant("reached", None),
            "a coverage entry does not say whether a test reaches it",
        ),
        (_first_mutant("files", "a"), "a mutant's test files is not a list of names"),
        (_set("coverage", "test_files", value=None), "the test file count is not a whole number"),
    ],
)
def test_a_malformed_file_is_refused_and_says_what_is_wrong(
    tmp_path: Path, change: Any, reason: str
) -> None:
    path = _saved_file(tmp_path / "p")
    _rewritten(path, change)
    with pytest.raises(SavedBaselineRefused) as raised:
        _load(tmp_path / "p", path)
    assert str(raised.value) == f"{path} is not a gdmutant saved baseline: {reason}"


def test_a_missing_key_is_refused(tmp_path: Path) -> None:
    path = _saved_file(tmp_path / "p")
    _rewritten(path, lambda d: d["coverage"].pop("test_files"))
    with pytest.raises(SavedBaselineRefused, match="not a gdmutant saved baseline: 'test_files'"):
        _load(tmp_path / "p", path)


@pytest.mark.parametrize("text", ["", "not json", "[]", '{"kind": "gdmutant journal"}', "{}"])
def test_a_file_that_is_not_a_saved_baseline_is_refused(tmp_path: Path, text: str) -> None:
    _project_with_tests(tmp_path / "p")
    path = tmp_path / "b.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SavedBaselineRefused) as raised:
        _load(tmp_path / "p", path)
    assert str(raised.value) == f"{path} is not a gdmutant saved baseline"


def test_a_missing_or_unreadable_file_is_refused(tmp_path: Path) -> None:
    _project_with_tests(tmp_path / "p")
    with pytest.raises(SavedBaselineRefused, match="could not read the saved baseline"):
        _load(tmp_path / "p", tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(SavedBaselineRefused, match="could not read the saved baseline"):
        _load(tmp_path / "p", bad)


def test_the_saved_spots_and_entries_are_written_in_a_stable_order(tmp_path: Path) -> None:
    path = _saved_file(tmp_path / "p")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["coverage"] == {
        "mode": "per-file",
        "selecting": True,
        "test_files": 2,
        "order_dependent": [4],
        "failing": None,
        "mutants": [
            {"mutant": ["f.gd", 1, 2, 1, 3, "op", ">", ">="], "spot": 4, "reached": True,
             "files": [A, B]},
            {"mutant": ["f.gd", 2, 2, 2, 3, "op", "<", "<="], "spot": None, "reached": True,
             "files": None},
            {"mutant": ["f.gd", 3, 2, 3, 3, "op", "1", "2"], "spot": 5, "reached": False,
             "files": None},
        ],
    }  # fmt: skip
    assert data["tests"] == 3
    assert "baseline" not in data  # the slice measures its own times, so none are saved


# --- the command line ----------------------------------------------------------------------------


def _script_project(root: Path) -> tuple[Path, Path]:
    """A project with a source and a test script, the second of which a refusal test changes."""
    return _project_with_tests(root)


def _cli_save(root: Path, path: Path, **kwargs: Any) -> int:
    source = root / "f.gd"
    return save_baseline(
        [str(source)],
        str(root),
        MarkerRunner(str(source), ">="),
        str(path),
        baseline_settings={"runner": "command"},
        **kwargs,
    )


def test_save_baseline_writes_the_file_and_says_how_to_use_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    _script_project(root)
    path = tmp_path / "b.json"
    assert _cli_save(root, path) == 0
    out = capsys.readouterr().out
    assert out == (
        f"Saved the baseline (3 tests) to {path.resolve()}. "
        f"Pass --load-baseline {path} to each --shard run.\n"
    )
    assert json.loads(path.read_text(encoding="utf-8"))["coverage"] is None


def test_save_baseline_names_the_coverage_map_when_there_is_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    root.mkdir()
    target = _target(root)
    lab = _lab()
    lab.target = target
    rc = save_baseline(
        [str(target)],
        str(root),
        lab,
        str(tmp_path / "b.json"),
        coverage=CoverageAnalysis.PER_FILE,
        marker=lab,
    )
    assert rc == 0
    assert "Saved the baseline (4 tests) and the coverage map of 6 mutants to " in (
        capsys.readouterr().out
    )


def test_a_slice_loads_what_save_baseline_wrote_and_runs_its_own_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    source, _ = _script_project(root)
    path = tmp_path / "b.json"
    assert _cli_save(root, path) == 0
    capsys.readouterr()
    runner = MarkerRunner(str(source), ">=")
    seen: list[str] = []
    original = runner.run

    def run_(project_dir: str, timeout: float | None = None) -> SuiteResult:
        seen.append(source.read_text(encoding="utf-8"))
        return original(project_dir, timeout)

    runner.run = run_  # type: ignore[method-assign]
    rc = run_mutation(
        str(source),
        str(root),
        runner,
        shard=Shard(1, 2),
        load_baseline=str(path),
        baseline_settings={"runner": "command"},
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert f"Loading the saved baseline {path}." in captured.err
    assert seen[0] == _LONGER  # its own unmutated baseline first
    assert seen.count(_LONGER) == 1  # and every other suite run was a mutant's


def test_a_slice_given_a_map_whose_test_script_changed_refuses_with_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    source, test = _script_project(root)
    path = tmp_path / "b.json"
    assert _cli_save(root, path) == 0
    capsys.readouterr()
    test.write_text("extends GdUnitTestSuite\n# changed\n", encoding="utf-8")
    runner = MarkerRunner(str(source), ">=")
    calls: list[str] = []
    runner.run = lambda *a, **k: calls.append("run")  # type: ignore[method-assign, assignment, return-value]
    for call in (run_mutation, run_mutation_paths):
        target: Any = str(source) if call is run_mutation else [str(source)]
        rc = call(
            target,
            str(root),
            runner,
            shard=Shard(2, 2),
            load_baseline=str(path),
            baseline_settings={"runner": "command"},
        )
        err = capsys.readouterr().err
        assert rc == 2
        assert err == (
            f"error: {path} was saved for a different run:\n"
            "  tests/test_f.gd has changed since\n"
            "Save it again with --save-baseline on this checkout, with the same settings.\n"
        )
    assert calls == []  # refused before anything ran


def test_a_slice_refused_mid_run_by_the_map_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    source, _ = _script_project(root)
    path = tmp_path / "b.json"
    assert _cli_save(root, path) == 0  # saved with coverage analysis off
    capsys.readouterr()
    for call in (run_mutation, run_mutation_paths):
        lab = _lab(_NoPasses)
        lab.baseline_tests = 3  # as many as the suite the file was saved from
        target: Any = str(source) if call is run_mutation else [str(source)]
        rc = call(
            target,
            str(root),
            lab,
            coverage=CoverageAnalysis.ALL,
            marker=lab,
            load_baseline=str(path),
            baseline_settings={"runner": "command"},
        )
        assert rc == 2
        assert "made with --coverage-analysis off, and this run asks for all" in (
            capsys.readouterr().err
        )


def test_a_slice_whose_own_suite_is_red_exits_one_on_both_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    source, _ = _script_project(root)
    path = tmp_path / "b.json"
    assert _cli_save(root, path) == 0  # green where it was saved
    capsys.readouterr()
    for call in (run_mutation, run_mutation_paths):
        red = MarkerRunner(str(source), "func")  # this machine's suite fails unmutated
        target: Any = str(source) if call is run_mutation else [str(source)]
        rc = call(
            target,
            str(root),
            red,
            shard=Shard(1, 2),
            load_baseline=str(path),
            baseline_settings={"runner": "command"},
        )
        assert rc == 1
        assert "the unmutated test suite failed" in capsys.readouterr().err


def test_save_baseline_reports_a_red_baseline_with_exit_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    source, _ = _script_project(root)
    rc = save_baseline(
        [str(source)], str(root), MarkerRunner(str(source), "func"), str(tmp_path / "b.json")
    )
    assert rc == 1
    assert "the unmutated test suite failed" in capsys.readouterr().err
    assert not (tmp_path / "b.json").exists()


def test_save_baseline_exits_two_on_an_unwritable_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    _script_project(root)
    not_a_dir = tmp_path / "afile"
    not_a_dir.write_text("x", encoding="utf-8")
    target = not_a_dir / "b.json"  # its parent is a file, so only the write itself fails
    assert _cli_save(root, target) == 2
    err = capsys.readouterr().err
    assert f"\nerror: cannot write the saved baseline to {target}: " in err


def test_save_baseline_refuses_stdout_before_the_baseline_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    _script_project(root)
    assert _cli_save(root, Path("-")) == 2
    assert capsys.readouterr().err == (
        "error: --save-baseline needs a file path: stdout ('-') isn't supported\n"
    )


def test_save_baseline_never_writes_over_a_script(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    source, _ = _script_project(root)
    before = source.read_bytes()
    assert _cli_save(root, source) == 2
    # Refused before the baseline runs, so the error is all there is to read.
    assert capsys.readouterr().err == (
        f"error: --save-baseline would write over the script {source}. "
        "The name right after --save-baseline is the file it writes\n"
    )
    assert source.read_bytes() == before


def test_save_baseline_exits_two_on_a_bad_source_or_project(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.gd"
    bad.write_text("func (:\n", encoding="utf-8")
    runner = MarkerRunner(str(bad), "x")
    assert save_baseline([str(bad)], str(tmp_path), runner, str(tmp_path / "b.json")) == 2
    assert "is not valid GDScript" in capsys.readouterr().err
    good = tmp_path / "f.gd"
    good.write_text(_LONGER, encoding="utf-8")
    missing = tmp_path / "missing"
    assert save_baseline([str(good)], str(missing), runner, str(tmp_path / "b.json")) == 2
    assert capsys.readouterr().err.startswith("error: ")


def test_save_baseline_exits_two_on_a_source_outside_the_project(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "proj").mkdir()
    source = tmp_path / "f.gd"
    source.write_text(_LONGER, encoding="utf-8")
    rc = save_baseline(
        [str(source)],
        str(tmp_path / "proj"),
        MarkerRunner(str(source), "x"),
        str(tmp_path / "b.json"),
    )
    assert rc == 2
    assert "so --save-baseline cannot name its mutants" in capsys.readouterr().err


def test_save_baseline_hands_since_to_the_mutants_it_maps(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    target = _target(root)
    lab = _lab()
    lab.target = target
    path = tmp_path / "b.json"
    assert (
        save_baseline(
            [str(target)],
            str(root),
            lab,
            str(path),
            changed={str(target.resolve()): {9}},
            coverage=CoverageAnalysis.ALL,
            marker=lab,
        )
        == 0
    )
    mapped = json.loads(path.read_text(encoding="utf-8"))["coverage"]["mutants"]
    assert {entry["mutant"][1] for entry in mapped} == {9}


_ARGV = ["--runner", "command", "--command", "x"]


@pytest.mark.parametrize(
    ("extra", "named"),
    [
        (["--shard", "1/2"], "--shard"),
        (["--load-baseline", "other.json"], "--load-baseline"),
        (["--resume", "j"], "--resume"),
        (["--json", "r.json"], "--json"),
        (["--html", "r.html"], "--html"),
        (["--report", "step-summary"], "--report"),
        (["--shard", "1/2", "--resume", "j"], "--shard, --resume"),
    ],
)
def test_save_baseline_refuses_flags_it_has_nothing_to_act_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], named: str
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    rc = main(["run", str(path), *_ARGV, "--save-baseline", str(tmp_path / "b.json"), *extra])
    assert rc == 2
    assert capsys.readouterr().err == (
        f"error: --save-baseline runs no mutant, so it cannot be combined with {named}\n"
    )


def test_main_hands_save_baseline_what_it_needs_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    got: dict[str, Any] = {}

    def fake_save(*args: Any, **kwargs: Any) -> int:
        got["args"] = args
        got.update(kwargs)
        return 7

    monkeypatch.setattr(cli, "save_baseline", fake_save)
    monkeypatch.setattr(cli, "run_mutation", lambda *a, **k: pytest.fail("ran mutants"))
    monkeypatch.setattr(cli, "_godot_version", lambda godot, project: "Godot 9")
    argv = ["run", str(path), "--project", str(tmp_path), *_ARGV, "--timeout", "9"]
    rc = main(
        [*argv, "--save-baseline", "b.json", "--coverage-analysis", "all", "--progress", "none"]
    )
    assert rc == 7
    assert got["args"][1:] == (str(tmp_path), got["args"][2], "b.json")
    assert got["args"][0] == [str(path)]
    assert got["coverage"] is CoverageAnalysis.ALL
    assert got["progress_style"] is cli.ProgressStyle.NONE
    assert got["changed"] is None
    assert got["godot_file_logging"] is False
    assert got["marker"] is not None
    settings = got["baseline_settings"]
    assert settings["runner"] == "command"
    assert settings["coverage-analysis"] == "all"
    assert {"shard", "timeout", "coverage-self-check"}.isdisjoint(settings)


def test_main_saves_the_exact_settings_a_slice_will_be_held_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "b.gd", tmp_path / "a.gd"
    for path in (first, second):
        path.write_text(_LONGER, encoding="utf-8")
    got: dict[str, Any] = {}
    asked: list[tuple[str, str]] = []
    # Out of order on purpose, both the files and their lines, so the saved form has to sort them.
    changed = {str(first.resolve()): {3, 1}, str(second.resolve()): {2}}

    def fake_save(*args: Any, **kwargs: Any) -> int:
        got["args"] = args
        got.update(kwargs)
        return 0

    def fake_version(godot: str, project: str) -> str:
        asked.append((godot, project))
        return "Godot 9"

    monkeypatch.setattr(cli, "save_baseline", fake_save)
    monkeypatch.setattr(cli, "_godot_version", fake_version)
    monkeypatch.setattr(cli, "_changed_lines", lambda since, files: changed)
    argv = ["run", str(first), str(second), "--project", str(tmp_path), "--runner", "gdunit4"]
    argv += ["--godot", "gd", "--command", "c", "--exclude-tests", "s:t", "--since", "main"]
    assert main([*argv, "--save-baseline", "b.json"]) == 0
    assert asked == [("gd", got["args"][1])]
    assert got["args"][2] is not None
    assert got["changed"] is changed
    assert got["baseline_settings"] == {
        "runner": "gdunit4",
        "tests": got["baseline_settings"]["tests"],
        "godot": "gd",
        "godot-version": "Godot 9",
        "command": "c",
        "coverage-analysis": "off",
        "exclude-tests": '["s:t"]',
        "allow-failing-tests": "false",
        "since": '{"a.gd": [2], "b.gd": [1, 3]}',
    }
    assert main([*argv[:-6], "--save-baseline", "b.json"]) == 0
    assert got["baseline_settings"]["command"] == ""


def test_save_baseline_hands_on_its_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "p"
    source, _ = _script_project(root)
    adapters: list[tuple[Any, bool]] = []
    real_adapter = cli._adapter

    def spy_adapter(changed: Any, godot_file_logging: bool) -> Any:
        adapters.append((changed, godot_file_logging))
        return real_adapter(changed, godot_file_logging)

    monkeypatch.setattr(cli, "_adapter", spy_adapter)
    assert _cli_save(root, tmp_path / "b.json", progress_style=cli.ProgressStyle.NONE) == 0
    assert capsys.readouterr().err == ""  # no progress at all under --progress none
    assert _cli_save(root, tmp_path / "c.json", godot_file_logging=True) == 0
    assert "running the unmutated (baseline) suite" in capsys.readouterr().err
    assert adapters == [(None, False), (None, True)]


def test_save_baseline_hands_a_failed_baseline_its_project_and_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    source, _ = _script_project(root)
    runner = MarkerRunner(str(source), "func")
    got: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        cli,
        "_report_baseline_failure",
        lambda *a: got.append(a) or 5,  # type: ignore[func-returns-value]
    )
    assert save_baseline([str(source)], str(root), runner, str(tmp_path / "b.json")) == 5
    # False: a saved baseline can't leave tests out, so the message never offers the option.
    assert got[0][1:] == (str(root), runner, False)


def test_save_baseline_names_a_missing_project(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = tmp_path / "f.gd"
    good.write_text(_LONGER, encoding="utf-8")
    missing = tmp_path / "missing"
    runner = MarkerRunner(str(good), "x")
    assert save_baseline([str(good)], str(missing), runner, str(tmp_path / "b.json")) == 2
    assert capsys.readouterr().err == f"error: project directory not found: {missing}\n"


def test_main_hands_a_slice_the_file_and_the_settings_it_must_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    got: dict[str, Any] = {}
    monkeypatch.setattr(cli, "run_mutation", lambda *a, **k: got.update(k) or 0)
    argv = ["run", str(path), "--project", str(tmp_path), *_ARGV]
    assert main([*argv, "--shard", "2/3", "--load-baseline", "b.json", "--timeout", "4"]) == 0
    assert got["load_baseline"] == "b.json"
    settings = got["baseline_settings"]
    assert settings == {
        name: value
        for name, value in got["resume_settings"].items()
        if name not in ("shard", "timeout", "coverage-self-check")
    }
    assert set(settings) == {
        "runner",
        "tests",
        "godot",
        "godot-version",
        "command",
        "coverage-analysis",
        "exclude-tests",
        "allow-failing-tests",
        "since",
    }
    assert main(argv) == 0
    assert got["load_baseline"] is None


def test_the_godot_version_is_recorded_for_a_saved_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    got: dict[str, Any] = {}
    monkeypatch.setattr(cli, "run_mutation", lambda *a, **k: got.update(k) or 0)
    monkeypatch.setattr(cli, "save_baseline", lambda *a, **k: got.update(k) or 0)
    monkeypatch.setattr(cli, "_godot_version", lambda godot, project: "Godot 9")
    argv = ["run", str(path), "--project", str(tmp_path), "--runner", "gut"]
    for flag in ("--load-baseline", "--save-baseline"):
        assert main([*argv, flag, "b.json"]) == 0
        assert got["baseline_settings"]["godot-version"] == "Godot 9"
    assert main(argv) == 0
    assert got["baseline_settings"]["godot-version"] == "not used"


@pytest.mark.parametrize("flag", ["--save-baseline", "--load-baseline"])
def test_a_source_outside_the_project_is_refused_under_either_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "f.gd"
    outside.write_text(_LONGER, encoding="utf-8")
    rc = main(["run", str(outside), "--project", str(project), *_ARGV, flag, "b.json"])
    err = capsys.readouterr().err
    assert rc == 2
    assert err.count("error:") == 1
    assert f"so {flag} cannot name it the same way on every machine" in err
    assert err.rstrip().endswith(f"or drop {flag}.")


def test_shard_still_names_itself_first_when_it_is_given_with_load_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "f.gd"
    outside.write_text(_LONGER, encoding="utf-8")
    argv = ["run", str(outside), "--project", str(project), *_ARGV]
    assert main([*argv, "--shard", "1/2", "--load-baseline", "b.json"]) == 2
    assert "or drop --shard." in capsys.readouterr().err


def test_a_dry_run_says_both_flags_are_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    assert main(["run", str(path), "--dry-run", "--load-baseline", "b.json"]) == 0
    assert "note: --dry-run runs no tests, so --load-baseline is ignored" in (
        capsys.readouterr().err
    )
    assert main(["run", str(path), "--dry-run", "--save-baseline", "b.json"]) == 0
    assert "note: --dry-run runs no tests, so --save-baseline is ignored" in (
        capsys.readouterr().err
    )
    assert not (tmp_path / "b.json").exists()


_SAVE_HELP = (
    "run the unmutated baseline, and coverage analysis's marker run when it is on, over every "
    "mutant of the run, save what they found in FILE, and stop: no mutant runs and no report is "
    "written. The baseline runs in an isolated copy of the project, as under --jobs. Cannot be "
    "combined with --shard, --load-baseline, --resume, --json, --html or --report"
)
_LOAD_HELP = (
    "take the coverage map from FILE, which --save-baseline wrote, instead of running coverage "
    "analysis's marker run, so n --shard slices pay for it once. The unmutated baseline still "
    "runs and must pass. FILE is refused (exit 2) if that baseline ran a different number of "
    "tests, or FILE was written by another gdmutant version, for different sources, with a "
    "script or shader in the project changed since (tests included; scenes, resources and "
    "project.godot are not checked), or under different --runner, --tests, --godot, --command, "
    "--coverage-analysis, --exclude-tests or --since settings, or with another Godot version"
)


@pytest.mark.parametrize(
    ("flag", "text"), [("--save-baseline", _SAVE_HELP), ("--load-baseline", _LOAD_HELP)]
)
def test_the_help_says_what_each_flag_does(flag: str, text: str) -> None:
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    action = next(a for a in sub.choices["run"]._actions if flag in a.option_strings)
    assert action.help == text
    assert action.metavar == "FILE"
    assert action.default is None


def test_the_save_step_samples_nothing_so_each_slice_samples_its_own(tmp_path: Path) -> None:
    # A whole-run sample of 1 could fall in another slice and leave this one checking nothing; a
    # slice that loads the map takes its own sample, so each slice checks at least one.
    saved, _ = _saved_through_a_file(tmp_path, CoverageAnalysis.ALL)
    for k in (1, 2):
        lab = _lab(_NoPasses)
        result = _slice(tmp_path / f"s{k}", CoverageAnalysis.ALL, Shard(k, 2), lab, saved)
        if result.no_coverage:
            assert result.self_checked >= 1


def test_a_mutant_key_does_not_depend_on_the_catalog_order(tmp_path: Path) -> None:
    target = _target(tmp_path)
    keys = [
        mutant_key(str(tmp_path), m)
        for m in ADAPTER.generate_mutants(str(target), _LAB_SOURCE, CATALOG)
    ]
    assert len(keys) == len(set(keys))  # no two mutants share an entry in the map
    # Named by the file, so two files' mutants at the same spot cannot share one either.
    assert {json.loads(key)[0] for key in keys} == {"t.gd"}
