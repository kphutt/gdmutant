"""Tests for ``--shard k/n``: the slices partition a run's mutants, and a slice runs like a run."""

import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import MarkerRunner
from test_journal import _LONGER, _OTHER
from test_selection import _KILL_5, A, B, Lab
from test_selection import _SOURCE as _LAB_SOURCE

import gdmutant.cli as cli
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.cli import list_mutants, main, run_mutation, run_mutation_paths
from gdmutant.engine.coverage import CoverageAnalysis
from gdmutant.engine.journal import source_key
from gdmutant.engine.loop import MutationRun, Verdict
from gdmutant.engine.loop import run as _run
from gdmutant.engine.loop import run_paths as _run_paths
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.operators import CATALOG
from gdmutant.engine.runner import SuiteResult
from gdmutant.engine.shard import USAGE, Shard, parse_shard, select
from gdmutant.engine.spans import Span

# --- reading the flag ----------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["1/1", "1/4", "2/4", "4/4", "10/12", "007/010"])
def test_a_shard_is_k_over_n_with_k_from_one_to_n(text: str) -> None:
    shard = parse_shard(text)
    assert shard is not None
    assert (shard.k, shard.n) == tuple(int(part) for part in text.split("/"))
    assert str(Shard(2, 4)) == "2/4"


@pytest.mark.parametrize(
    "text",
    [
        "0/4",  # k counts from 1
        "5/4",  # k past n
        "1/0",  # n < 1
        "0/0",
        "-1/4",
        "1/-4",
        "+1/4",
        " 1/4",
        "1/4 ",
        "1/4\n",  # `$` would let a trailing newline through
        "1 /4",
        "1/2/3",
        "1.0/4",
        "1",
        "1/",
        "/4",
        "/",
        "a/b",
        "",
        "1-4",
        "1\\4",
        "１/４",  # full-width digits, which int() would read
        "١/٤",  # Arabic-Indic digits
        "1⁄" + "4",  # fraction slash
    ],
)
def test_anything_but_exactly_k_over_n_is_refused(text: str) -> None:
    assert parse_shard(text) is None


# --- the partition -------------------------------------------------------------------------------


def _mutant(line: int, column: int = 1, operator: str = "op", replacement: str = "r") -> Mutant:
    return Mutant("f.gd", Span(line, column, line, column + 1), operator, "o", replacement)


def _ids(found: dict[str, list[Mutant]]) -> list[tuple[str, int, int]]:
    return [(f, m.span.line, m.span.column) for f, ms in found.items() for m in ms]


def test_the_slices_deal_the_sorted_mutants_round_robin() -> None:
    mutants = {"f.gd": [_mutant(line) for line in (5, 1, 4, 2, 3, 6, 7)]}  # not in sorted order
    sliced = [[m.span.line for m in select(Shard(k, 3), mutants)["f.gd"]] for k in (1, 2, 3)]
    # Sorted lines 1..7 go to shards 1, 2, 3, 1, 2, 3, 1; each shard keeps the order it was given.
    assert sliced == [[1, 4, 7], [5, 2], [3, 6]]


def test_a_slice_keeps_the_order_its_file_listed_the_mutants_in() -> None:
    mutants = {"f.gd": [_mutant(line) for line in (5, 1, 4, 2, 3, 6, 7)]}
    kept = [m.span.line for m in select(Shard(1, 1), mutants)["f.gd"]]
    assert kept == [5, 1, 4, 2, 3, 6, 7]


def test_the_slices_are_by_file_then_position_then_what_the_mutant_does() -> None:
    mutants = {
        "b.gd": [_mutant(1)],
        "a.gd": [_mutant(9), _mutant(1, 5), _mutant(1, 2, "z"), _mutant(1, 2, "a")],
    }
    order = [
        ("a.gd", 1, 2, "a"),
        ("a.gd", 1, 2, "z"),
        ("a.gd", 1, 5, "op"),
        ("a.gd", 9, 1, "op"),
        ("b.gd", 1, 1, "op"),
    ]
    for k in (1, 2):
        got = select(Shard(k, 2), mutants)
        found = {
            (f, m.span.line, m.span.column, m.operator_id) for f, ms in got.items() for m in ms
        }
        assert found == set(order[k - 1 :: 2])


def test_a_mutant_that_differs_only_in_its_replacement_has_its_own_place() -> None:
    mutants = {"f.gd": [_mutant(1, replacement="b"), _mutant(1, replacement="a")]}
    first = select(Shard(1, 2), mutants)["f.gd"]
    assert [m.replacement for m in first] == ["a"]


@pytest.mark.parametrize("n", [1, 2, 3, 4, 7, 40])
def test_the_n_slices_hold_every_mutant_once_and_differ_by_at_most_one(n: int) -> None:
    mutants = {
        "a.gd": [_mutant(line, column) for line in range(1, 6) for column in (1, 9)],
        "b.gd": [_mutant(line) for line in range(1, 8)],
        "c.gd": [],
    }
    slices = [select(Shard(k, n), mutants) for k in range(1, n + 1)]
    every = sorted(_ids(mutants))
    got = sorted(identity for part in slices for identity in _ids(part))
    assert got == every  # the union is everything, and nothing is twice
    sizes = [len(_ids(part)) for part in slices]
    assert max(sizes) - min(sizes) <= 1
    assert all(set(part) == set(mutants) for part in slices)  # every file is in every answer


def test_the_slices_do_not_depend_on_which_order_the_files_are_given() -> None:
    mutants = {"a.gd": [_mutant(1), _mutant(2)], "b.gd": [_mutant(1), _mutant(2)]}
    backwards = dict(reversed(mutants.items()))
    for k in (1, 2, 3):
        assert sorted(_ids(select(Shard(k, 3), mutants))) == sorted(
            _ids(select(Shard(k, 3), backwards))
        )


def test_nothing_in_a_run_is_no_slice_of_it() -> None:
    assert select(Shard(1, 2), {}) == {}
    assert select(Shard(2, 2), {"a.gd": []}) == {"a.gd": []}


# --- running a slice -----------------------------------------------------------------------------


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


def _project(root: Path) -> dict[str, str]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "f.gd").write_text(_LONGER, encoding="utf-8")
    (root / "g.gd").write_text(_OTHER, encoding="utf-8")
    return {str(root / "f.gd"): _LONGER, str(root / "g.gd"): _OTHER}


def _verdicts(runs: dict[str, MutationRun], root: Path) -> dict[tuple[object, ...], Verdict]:
    found = {}
    for run in runs.values():
        for o in run.outcomes:
            m = o.mutant
            identity = (
                source_key(m.path, str(root)),
                m.span.line,
                m.span.column,
                m.operator_id,
                m.replacement,
            )
            assert identity not in found  # no mutant is in two slices
            found[identity] = o.verdict
    return found


def _paths(root: Path, shard: Shard | None, base: object = ADAPTER, jobs: int = 1) -> dict:  # type: ignore[type-arg]
    sources = _project(root)
    adapter = base
    if shard is not None:
        adapter, _ = cli._shard_scoped(base, sources, str(root), shard)  # type: ignore[arg-type]
    return _run_paths(str(root), sources, _Catches(_KILLS), adapter, jobs=jobs)  # type: ignore[arg-type]


@pytest.mark.parametrize("jobs", [1, 2])
@pytest.mark.parametrize("n", [1, 2, 3, 5, 200])
def test_the_slices_of_a_run_give_the_verdicts_of_the_whole_run(
    tmp_path: Path, n: int, jobs: int
) -> None:
    whole = _verdicts(_paths(tmp_path / "whole", None, jobs=jobs), tmp_path / "whole")
    assert {Verdict.KILLED, Verdict.SURVIVED} <= set(whole.values())
    assert len(whole) > 5
    combined: dict[tuple[object, ...], Verdict] = {}
    for k in range(1, n + 1):
        root = tmp_path / f"shard{k}"
        part = _verdicts(_paths(root, Shard(k, n), jobs=jobs), root)
        assert not set(part) & set(combined)
        combined.update(part)
    assert combined == whole


def test_the_slices_are_taken_after_since_and_partition_what_since_left(tmp_path: Path) -> None:
    root = tmp_path / "whole"
    sources = _project(root)
    changed = {str(root / "f.gd"): {3, 4}, str(root / "g.gd"): {2}}
    since = cli._diff_scoped(ADAPTER, changed)
    whole = _verdicts(_run_paths(str(root), sources, _Catches(_KILLS), since), root)
    assert {identity[1] for identity in whole if identity[0] == "f.gd"} == {3, 4}
    for n in (2, 3, 4):
        combined: dict[tuple[object, ...], Verdict] = {}
        for k in range(1, n + 1):
            part_root = tmp_path / f"s{n}-{k}"
            part_sources = _project(part_root)
            part_changed = {
                str(part_root / "f.gd"): {3, 4},
                str(part_root / "g.gd"): {2},
            }
            adapter, count = cli._shard_scoped(
                cli._diff_scoped(ADAPTER, part_changed), part_sources, str(part_root), Shard(k, n)
            )
            part = _verdicts(
                _run_paths(str(part_root), part_sources, _Catches(_KILLS), adapter), part_root
            )
            assert count.total == len(whole)  # `--since` came first: the slices share its mutants
            assert count.kept == len(part)
            combined.update(part)
        assert combined == whole


def test_a_slice_with_no_mutants_is_a_finished_run_with_no_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_OTHER, encoding="utf-8")
    total = len(ADAPTER.generate_mutants(str(path), _OTHER, CATALOG))
    assert 0 < total < 40
    rc = run_mutation(
        str(path), str(tmp_path), MarkerRunner(str(path), "a - 1"), shard=Shard(40, 40)
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert f"Shard 40/40: 0 of {total} mutants. Its score covers only this shard." in out
    assert "Mutation score: n/a" in out


def test_the_summary_says_what_a_slice_is_and_its_score_covers_only_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    total = len(ADAPTER.generate_mutants(str(path), _LONGER, CATALOG))
    seen = 0
    for k in (1, 2):
        rc = run_mutation(
            str(path), str(tmp_path), MarkerRunner(str(path), ">="), shard=Shard(k, 2)
        )
        out = capsys.readouterr().out
        assert rc == 0  # survivors are report output in a slice too
        first = out.splitlines()[0]
        assert first.startswith(f"Shard {k}/2: ")
        assert first.endswith(f" of {total} mutants. Its score covers only this shard.")
        seen += int(first.split(": ")[1].split(" ")[0])
    assert seen == total


def test_a_run_that_is_not_a_slice_prints_no_shard_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    run_mutation(str(path), str(tmp_path), MarkerRunner(str(path), ">="))
    assert "Shard" not in capsys.readouterr().out


def test_several_files_say_it_once_and_the_aggregate_covers_the_slice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(tmp_path)
    rc = run_mutation_paths(
        [str(tmp_path / "f.gd"), str(tmp_path / "g.gd")],
        str(tmp_path),
        _Catches(_KILLS),
        shard=Shard(2, 3),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert out.count("Shard 2/3: ") == 1
    assert out.index("Shard 2/3: ") < out.index("2 files:")


def test_the_report_holds_only_the_slices_mutants_and_the_note_goes_to_stderr_with_json_on_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    total = len(ADAPTER.generate_mutants(str(path), _LONGER, CATALOG))
    rc = run_mutation(
        str(path), str(tmp_path), MarkerRunner(str(path), ">="), json_path="-", shard=Shard(1, 3)
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "Shard 1/3: " in captured.err  # stdout stays a pure JSON document
    report = json.loads(captured.out)
    listed = sum(len(f["mutants"]) for f in report["files"].values())
    assert 0 < listed < total
    assert listed == (total + 2) // 3  # slice 1 of 3 takes positions 0, 3, 6, ...


def test_the_job_summary_names_the_slice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    run_mutation(
        str(path),
        str(tmp_path),
        MarkerRunner(str(path), ">="),
        step_summary=True,
        shard=Shard(2, 2),
    )
    out = capsys.readouterr().out
    heading = out.index("## gdmutant: mutation report")
    assert out.index("Shard 2/2: ", heading) < out.index("**Mutation score:", heading)
    run_mutation(str(path), str(tmp_path), MarkerRunner(str(path), ">="), step_summary=True)
    assert "Shard" not in capsys.readouterr().out.split("## gdmutant")[1]


# --- every coverage mode -------------------------------------------------------------------------


def _lab() -> Lab:
    return Lab(dirty={(A,)}, forward={A: {0}, B: set()}, killers={_KILL_5: A})


def _lab_verdicts(
    root: Path, mode: CoverageAnalysis, shard: Shard | None
) -> dict[tuple[object, ...], Verdict]:
    root.mkdir(parents=True, exist_ok=True)
    target = root / "t.gd"
    target.write_text(_LAB_SOURCE, encoding="utf-8")
    lab = _lab()
    lab.target = target
    adapter = ADAPTER
    if shard is not None:
        adapter, _ = cli._shard_scoped(ADAPTER, {str(target): _LAB_SOURCE}, str(root), shard)
    result = _run(
        str(root),
        str(target),
        _LAB_SOURCE,
        lab,
        adapter,
        coverage=mode,
        marker=None if mode is CoverageAnalysis.OFF else lab,
    )
    return _verdicts({"t.gd": result}, root)


@pytest.mark.parametrize("mode", list(CoverageAnalysis))
@pytest.mark.parametrize("n", [2, 3])
def test_every_coverage_mode_gives_each_mutant_the_verdict_it_gets_unsliced(
    tmp_path: Path, mode: CoverageAnalysis, n: int
) -> None:
    whole = _lab_verdicts(tmp_path / "whole", mode, None)
    assert len(whole) >= 6
    if mode is not CoverageAnalysis.OFF:
        assert Verdict.NO_COVERAGE in whole.values()  # a slice must not decide this by itself
    combined: dict[tuple[object, ...], Verdict] = {}
    for k in range(1, n + 1):
        combined.update(_lab_verdicts(tmp_path / f"s{k}", mode, Shard(k, n)))
    assert combined == whole


# --- the command line ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["0/4", "5/4", "1/0", "-1/4", "2", "2/", "a/b", "1/2/3", " 1/4", ""]
)
def test_a_bad_shard_exits_two_before_anything_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    assert main(["run", str(path), "--project", str(tmp_path), f"--shard={value}"]) == 2
    err = capsys.readouterr().err
    assert err == f"error: {USAGE}\n"


def test_a_bad_shard_is_refused_under_dry_run_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    assert main(["run", str(path), "--dry-run", "--shard", "3/2"]) == 2
    captured = capsys.readouterr()
    assert captured.err == f"error: {USAGE}\n"
    assert captured.out == ""


def test_the_shard_flag_is_in_the_help() -> None:
    parser = cli.build_parser()
    help_text = next(
        a.choices["run"].format_help()
        for a in parser._actions
        if a.__class__.__name__ == "_SubParsersAction"
    )
    assert "--shard k/n" in help_text
    assert "A --resume journal belongs to one slice" in " ".join(help_text.split())


def _listing(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("  ")]


def test_dry_run_lists_each_mutant_in_exactly_one_slice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(tmp_path)
    files = [str(tmp_path / "f.gd"), str(tmp_path / "g.gd")]
    assert main(["run", *files, "--dry-run"]) == 0
    whole = _listing(capsys.readouterr().out)
    assert len(whole) > 5
    got: list[str] = []
    for k in (1, 2, 3):
        assert main(["run", *files, "--dry-run", "--shard", f"{k}/3"]) == 0
        out = capsys.readouterr().out
        lines = _listing(out)
        assert out.rstrip().splitlines()[-1] == (
            f"Shard {k}/3: {len(lines)} of {len(whole)} mutants. Its score covers only this shard."
        )
        got += lines
    assert sorted(got) == sorted(whole)


def _since(monkeypatch: pytest.MonkeyPatch, lines: dict[str, set[int]]) -> None:
    """Make `--since` see `lines` as changed (by file name), without starting git."""
    monkeypatch.setattr(
        cli,
        "_changed_lines",
        lambda ref, files: {str(Path(f).resolve()): lines.get(Path(f).name, set()) for f in files},
    )


_TWO_LINE_SRC = "func f(x) -> bool:\n\treturn x > 0\nfunc g(x) -> bool:\n\treturn x < 0\n"


def test_dry_run_lists_a_slice_of_what_since_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = str(tmp_path / "f.gd")
    Path(path).write_text(_TWO_LINE_SRC, encoding="utf-8")
    _since(monkeypatch, {"f.gd": {2}})
    assert main(["run", path, "--dry-run", "--since", "HEAD"]) == 0
    whole = _listing(capsys.readouterr().out)
    assert whole
    got: list[str] = []
    for k in (1, 2):
        assert main(["run", path, "--dry-run", "--since", "HEAD", "--shard", f"{k}/2"]) == 0
        out = capsys.readouterr().out
        got += _listing(out)
        assert f"of {len(whole)} mutants." in out  # the count is of what `--since` left
    assert sorted(got) == sorted(whole)
    assert all("f.gd:4:" not in line for line in got)


def test_dry_run_with_a_shard_on_an_unreadable_file_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text("func (:\n", encoding="utf-8")
    assert main(["run", str(path), "--dry-run", "--shard", "1/2"]) == 2
    assert "is not valid GDScript" in capsys.readouterr().err


def test_a_no_changes_since_run_is_the_same_report_in_every_slice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = str(tmp_path / "f.gd")
    Path(path).write_text(_TWO_LINE_SRC, encoding="utf-8")
    _since(monkeypatch, {})
    assert main(["run", path, "--since", "HEAD", "--shard", "2/2", "--json", "-"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["files"]
    assert all(f["mutants"] == [] for f in report["files"].values())


def test_main_hands_the_shard_to_the_run_and_a_journal_is_for_one_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_run_mutation(*args: object, **kwargs: object) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_mutation", fake_run_mutation)
    argv = ["run", str(path), "--project", str(tmp_path), "--runner", "command", "--command", "x"]
    assert main([*argv, "--resume", "j", "--shard", "2/4"]) == 0
    assert captured["shard"] == Shard(2, 4)
    settings = captured["resume_settings"]
    assert isinstance(settings, dict)
    assert settings["shard"] == "2/4"
    assert main([*argv, "--resume", "j"]) == 0
    assert captured["shard"] is None
    settings = captured["resume_settings"]
    assert isinstance(settings, dict)
    assert settings["shard"] == "none"


def _journal_run(root: Path, journal_path: Path, shard: Shard | None) -> tuple[int, list[str]]:
    """A `--resume` run of f.gd through `run_mutation`, and every suite run it made."""
    path = root / "f.gd"
    path.write_text(_LONGER, encoding="utf-8")
    runner = MarkerRunner(str(path), ">=")
    seen: list[str] = []
    original = runner.run

    def run(project_dir: str, timeout: float | None = None) -> SuiteResult:
        seen.append(path.read_text(encoding="utf-8"))
        return original(project_dir, timeout)

    runner.run = run  # type: ignore[method-assign]
    settings = {"shard": "none" if shard is None else str(shard)}
    rc = run_mutation(
        str(path),
        str(root),
        runner,
        resume=str(journal_path),
        resume_settings=settings,
        shard=shard,
    )
    return rc, seen


def test_a_slice_resumes_its_own_journal_and_runs_only_what_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    journal = tmp_path / "run.journal"
    rc, first = _journal_run(tmp_path, journal, Shard(1, 2))
    assert rc == 0
    assert len(first) > 2  # the baseline, then the slice's mutants
    capsys.readouterr()
    rc, second = _journal_run(tmp_path, journal, Shard(1, 2))
    assert rc == 0
    assert len(second) == 1  # the baseline always runs; every verdict was in the journal


@pytest.mark.parametrize(
    ("then", "was", "is_now"),
    [(Shard(2, 2), "'1/2'", "'2/2'"), (None, "'1/2'", "'none'"), (Shard(1, 3), "'1/2'", "'1/3'")],
)
def test_another_slice_or_the_whole_run_is_refused_the_journal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    then: Shard | None,
    was: str,
    is_now: str,
) -> None:
    journal = tmp_path / "run.journal"
    assert _journal_run(tmp_path, journal, Shard(1, 2))[0] == 0
    capsys.readouterr()
    rc, seen = _journal_run(tmp_path, journal, then)
    assert rc == 2
    assert seen == []
    assert f"shard was {was}, and is now {is_now}" in capsys.readouterr().err


def test_a_whole_run_journal_is_refused_by_a_slice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    journal = tmp_path / "run.journal"
    assert _journal_run(tmp_path, journal, None)[0] == 0
    capsys.readouterr()
    rc, _ = _journal_run(tmp_path, journal, Shard(1, 2))
    assert rc == 2
    assert "shard was 'none', and is now '1/2'" in capsys.readouterr().err


def test_two_checkouts_in_different_folders_agree_on_the_slices(tmp_path: Path) -> None:
    # The ids are relative to the project, so n machines that checked it out in different places
    # still deal the same mutants to the same slice.
    kept = []
    for root in (tmp_path / "one" / "proj", tmp_path / "two" / "elsewhere"):
        sources = _project(root)
        adapter, _ = cli._shard_scoped(ADAPTER, sources, str(root), Shard(2, 3))
        kept.append(
            [
                (source_key(m.path, str(root)), m.span.line, m.span.column, m.replacement)
                for path, text in sources.items()
                for m in adapter.generate_mutants(path, text, CATALOG)
            ]
        )
    assert kept[0] == kept[1]
    assert kept[0]


def test_a_mutant_an_ignore_pragma_suppresses_is_still_dealt_to_one_slice(tmp_path: Path) -> None:
    source = (
        "func f(a, b) -> bool:" + chr(10) + chr(9) + "return a > b  # gdmutant: ignore" + chr(10)
    )
    path = tmp_path / "f.gd"
    path.write_text(source, encoding="utf-8")
    every = ADAPTER.generate_mutants(str(path), source, CATALOG)
    assert every
    assert all(m.ignore_reason is not None for m in every)
    kept = 0
    for k in (1, 2, 3):
        adapter, _ = cli._shard_scoped(ADAPTER, {str(path): source}, str(tmp_path), Shard(k, 3))
        kept += len(adapter.generate_mutants(str(path), source, CATALOG))
    assert kept == len(every)


# --- the lines a mutation sweep found nothing pinning --------------------------------------------

_SHARD_HELP = (
    "run only the k-th of n slices of the mutants (1 <= k <= n, for example 2/4), so n machines "
    "can split one run with nothing passed between them. Mutants are sorted and dealt out "
    "round-robin, after --since and every other filter, so each one is in exactly one slice, and "
    "slices differ in size by at most one. Each machine runs its own baseline, and its own "
    "coverage analysis unless it is given --load-baseline, writes its own report, and its score "
    "and counts cover only its slice. A --resume journal belongs to one slice"
)


def test_the_shard_help_says_what_the_flag_does() -> None:
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    action = next(a for a in sub.choices["run"]._actions if "--shard" in a.option_strings)
    assert action.help == _SHARD_HELP
    assert action.metavar == "k/n"


def test_a_dry_run_hands_the_adapter_the_source_it_read(tmp_path: Path) -> None:
    path = tmp_path / "f.gd"
    path.write_text(_OTHER, encoding="utf-8")
    seen: list[object] = []

    def generate(file: str, source: str, catalog: object) -> list[Mutant]:
        seen.append(source)
        return []

    adapter = cli.replace(ADAPTER, generate_mutants=generate)
    assert list_mutants(str(path), adapter=adapter) == 0
    assert seen == [_OTHER]


def test_several_files_put_the_note_on_stderr_when_json_takes_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(tmp_path)
    rc = run_mutation_paths(
        [str(tmp_path / "f.gd"), str(tmp_path / "g.gd")],
        str(tmp_path),
        _Catches(_KILLS),
        json_path="-",
        shard=Shard(1, 2),
    )
    captured = capsys.readouterr()
    assert rc == 0
    json.loads(captured.out)  # nothing but the document
    assert "Shard 1/2: " in captured.err
    assert "Shard" not in captured.out


def test_several_files_put_the_note_in_the_job_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _project(tmp_path)
    run_mutation_paths(
        [str(tmp_path / "f.gd"), str(tmp_path / "g.gd")],
        str(tmp_path),
        _Catches(_KILLS),
        step_summary=True,
        shard=Shard(2, 2),
    )
    out = capsys.readouterr().out
    heading = out.index("## gdmutant: mutation report")
    assert out[heading:].count("Shard 2/2: ") == 1


def test_the_job_summary_note_sits_between_blank_lines() -> None:
    from gdmutant.engine.report import job_summary_markdown

    lines = job_summary_markdown(MutationRun(()), note="NOTE").splitlines()
    assert lines[:5] == ["## gdmutant: mutation report", "", "NOTE", "", "**Mutation score: n/a**"]


# --- review: the project decides the slice -------------------------------------------------------


def test_a_dry_run_under_shard_does_not_call_project_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(tmp_path)
    path = str(tmp_path / "f.gd")
    assert main(["run", path, "--dry-run", "--project", str(tmp_path), "--shard", "1/2"]) == 0
    assert "ignored" not in capsys.readouterr().err
    assert main(["run", path, "--dry-run", "--project", str(tmp_path)]) == 0
    assert "--project is ignored" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_a_source_outside_the_project_is_refused_under_shard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    _project(tmp_path / "other")
    outside = tmp_path / "other" / "f.gd"
    rc = main(["run", str(outside), "--project", str(project), "--shard", "1/2", *extra])
    err = capsys.readouterr().err
    assert rc == 2
    assert err.count("error:") == 1
    assert f"{outside.as_posix()} is not inside the project directory {project}" in err
    assert "so --shard cannot name it the same way on every machine" in err
    assert err.rstrip().endswith("or drop --shard.")


def test_a_source_outside_the_project_still_runs_without_shard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    _project(tmp_path / "other")
    assert (
        main(["run", str(tmp_path / "other" / "f.gd"), "--project", str(project), "--dry-run"]) == 0
    )
    assert capsys.readouterr().out.startswith("8 mutants for")
