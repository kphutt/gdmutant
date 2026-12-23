"""`scripts/compare_runs.py` compares two JSON reports mutant by mutant, on made-up reports."""

from __future__ import annotations

import importlib.util
import json
import runpy
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compare_runs.py"
SEQ = "project/addons/beehave/nodes/composites/sequence_random.gd"


@pytest.fixture(scope="module")
def cr() -> ModuleType:
    if not SCRIPT.is_file():
        pytest.skip("scripts/ is not in the sdist, so there is nothing to load")
    spec = importlib.util.spec_from_file_location("compare_runs", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _m(
    line: int, status: str, *, col: int = 1, op: str = "comparison", rep: str = "!=", i: int = 0
):
    start, end = {"line": line, "column": col}, {"line": line, "column": col + 2}
    loc = {"start": start, "end": end}
    return {"id": str(i), "mutatorName": op, "replacement": rep, "location": loc, "status": status}


def _write(tmp: Path, name: str, files: dict[str, list[dict[str, Any]]]) -> str:
    path = tmp / name
    body = {"files": {k: {"mutants": v} for k, v in files.items()}}
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def _run(
    cr: ModuleType, capsys: pytest.CaptureFixture[str], a: str, b: str
) -> tuple[int, str, str]:
    code = cr.main([a, b])
    out, err = capsys.readouterr()
    return code, out, err


def test_equal_reports_pass(cr: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed"), _m(2, "Survived", i=1)]})
    two = _write(tmp_path, "b.json", {"a.gd": [_m(2, "Survived", i=5), _m(1, "Killed", i=9)]})
    code, out, err = _run(cr, capsys, one, two)
    assert (code, err) == (0, "")
    assert out == "The reports agree on every mutant, with 0 allowed difference(s).\n"


def test_swapped_results_with_equal_totals_fail(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed"), _m(2, "Survived")]})
    two = _write(tmp_path, "b.json", {"a.gd": [_m(1, "Survived"), _m(2, "Killed")]})
    code, out, err = _run(cr, capsys, one, two)
    assert code == 1
    assert out == ""
    assert err.splitlines() == [
        "::error::changed result: a.gd:1:1-1:3 comparison -> !=: Killed -> Survived",
        "::error::changed result: a.gd:2:1-2:3 comparison -> !=: Survived -> Killed",
    ]


def test_ids_do_not_match_mutants(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed", i=1), _m(2, "Survived", i=2)]})
    two = _write(tmp_path, "b.json", {"a.gd": [_m(1, "Survived", i=2), _m(2, "Survived", i=1)]})
    assert _run(cr, capsys, one, two)[0] == 1


@pytest.mark.parametrize(
    "change", [{"col": 2}, {"op": "boolean"}, {"rep": "<"}, {"line": 3}], ids=str
)
def test_each_part_of_the_key_matters(cr, tmp_path, capsys, change):  # type: ignore[no-untyped-def]
    line = change.get("line", 1)
    other = _m(line, "Killed", col=change.get("col", 1), op=change.get("op", "comparison"))
    other["replacement"] = change.get("rep", "!=")
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed")]})
    two = _write(tmp_path, "b.json", {"a.gd": [other]})
    code, out, err = _run(cr, capsys, one, two)
    assert code == 1
    lines = err.splitlines()
    assert len(lines) == 2
    assert sum(x.startswith("::error::only in the old report: a.gd:1:1-1:3 ") for x in lines) == 1
    assert sum(x.startswith("::error::only in the new report: a.gd:") for x in lines) == 1


@pytest.mark.parametrize(("part", "value", "end"), [("column", 9, "1:9"), ("line", 2, "2:3")])
def test_the_end_position_is_part_of_the_key(cr, tmp_path, capsys, part, value, end):  # type: ignore[no-untyped-def]
    longer = _m(1, "Killed")
    longer["location"]["end"][part] = value
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed")]})
    two = _write(tmp_path, "b.json", {"a.gd": [longer]})
    code, _, err = _run(cr, capsys, one, two)
    assert code == 1
    assert err.splitlines() == [
        "::error::only in the old report: a.gd:1:1-1:3 comparison -> != (Killed)",
        f"::error::only in the new report: a.gd:1:1-{end} comparison -> != (Killed)",
    ]


def test_a_mutant_in_one_report_only_fails(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed")]})
    two = _write(tmp_path, "b.json", {"a.gd": [_m(1, "Killed")], "b.gd": [_m(4, "Survived")]})
    code, out, err = _run(cr, capsys, one, two)
    assert (code, out) == (1, "")
    assert err == "::error::only in the new report: b.gd:4:1-4:3 comparison -> != (Survived)\n"


def test_a_listed_mutant_may_move(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {SEQ: [_m(23, "Killed", col=17)]})
    two = _write(tmp_path, "b.json", {SEQ: [_m(23, "Survived", col=17)]})
    code, out, err = _run(cr, capsys, one, two)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"moved, depends on chance (it picks a new random seed; caught in run 51231767407, "
        f"survived in run 51273405665): {SEQ}:23:17-23:19 comparison -> !=: Killed -> Survived",
        "The reports agree on every mutant, with 1 allowed difference(s).",
    ]


@pytest.mark.parametrize(
    "mutant",
    [_m(24, "Survived"), _m(23, "Survived", op="boolean"), _m(23, "Survived", rep="<")],
    ids=["line", "operator", "replacement"],
)
def test_a_listing_covers_only_its_own_mutant(cr, tmp_path, capsys, mutant):  # type: ignore[no-untyped-def]
    killed = dict(mutant, status="Killed")
    one = _write(tmp_path, "a.json", {SEQ: [killed]})
    two = _write(tmp_path, "b.json", {SEQ: [mutant]})
    assert _run(cr, capsys, one, two)[0] == 1


@pytest.mark.parametrize("other", ["RuntimeError", "CompileError", "NoCoverage", "Ignored"])
def test_a_listed_mutant_may_not_move_to_anything_else(cr, tmp_path, capsys, other):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {SEQ: [_m(23, "Killed")]})
    two = _write(tmp_path, "b.json", {SEQ: [_m(23, other)]})
    assert _run(cr, capsys, one, two)[0] == 1


def test_a_listing_covers_only_its_own_file(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {"other.gd": [_m(23, "Killed")]})
    two = _write(tmp_path, "b.json", {"other.gd": [_m(23, "Survived")]})
    assert _run(cr, capsys, one, two)[0] == 1


def test_a_listed_mutant_missing_from_one_report_still_fails(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {SEQ: [_m(23, "Killed"), _m(5, "Killed")]})
    two = _write(tmp_path, "b.json", {SEQ: [_m(5, "Killed")]})
    code, _, err = _run(cr, capsys, one, two)
    assert code == 1
    assert err == f"::error::only in the old report: {SEQ}:23:1-23:3 comparison -> != (Killed)\n"


@pytest.mark.parametrize(
    "status",
    ["Killed", "Survived", "Timeout", "Ignored", "CompileError", "RuntimeError", "NoCoverage"],
)
def test_every_status_a_report_can_hold_is_known(cr, tmp_path, capsys, status):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, status)]})
    assert _run(cr, capsys, one, one)[0] == 0


@pytest.mark.parametrize(("status", "code"), [("Killed", 0), ("Survived", 1)])
def test_run_as_a_script_it_reads_the_command_line(  # type: ignore[no-untyped-def]
    cr, tmp_path, monkeypatch, status, code
):
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed")]})
    two = _write(tmp_path, "b.json", {"a.gd": [_m(1, status)]})
    monkeypatch.setattr(sys, "argv", ["compare_runs.py", one, two])
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert exited.value.code == code


@pytest.mark.parametrize(("a", "b"), [("Killed", "Timeout"), ("Timeout", "Killed")])
def test_killed_and_timed_out_may_swap(cr, tmp_path, capsys, a, b):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, a)]})
    two = _write(tmp_path, "b.json", {"a.gd": [_m(1, b)]})
    code, out, err = _run(cr, capsys, one, two)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"moved between Killed and Timeout: a.gd:1:1-1:3 comparison -> !=: {a} -> {b}",
        "The reports agree on every mutant, with 1 allowed difference(s).",
    ]


@pytest.mark.parametrize("other", ["Survived", "NoCoverage", "Ignored"])
def test_timeout_to_something_else_fails(cr, tmp_path, capsys, other):  # type: ignore[no-untyped-def]
    one = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Timeout")]})
    two = _write(tmp_path, "b.json", {"a.gd": [_m(1, other)]})
    assert _run(cr, capsys, one, two)[0] == 1


def test_a_duplicate_key_in_one_report_is_an_error(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    good = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed")]})
    dup = _write(tmp_path, "b.json", {"a.gd": [_m(1, "Killed", i=1), _m(1, "Killed", i=2)]})
    code, out, err = _run(cr, capsys, good, dup)
    assert (code, out) == (1, "")
    assert err == f"::error::{dup}: a.gd:1:1-1:3 comparison -> != appears twice\n"


def test_a_missing_report_fails(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    good = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed")]})
    code, out, err = _run(cr, capsys, good, str(tmp_path / "none.json"))
    assert (code, out) == (1, "")
    assert err.startswith(
        f"::error::{tmp_path / 'none.json'}: cannot read the report (FileNotFound"
    )


@pytest.mark.parametrize("text", ["", "not json", "[]", "{}", '{"files": []}'])
def test_an_unreadable_report_fails(cr, tmp_path, capsys, text):  # type: ignore[no-untyped-def]
    good = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Killed")]})
    bad = tmp_path / "bad.json"
    bad.write_text(text, encoding="utf-8")
    code, _, err = _run(cr, capsys, good, str(bad))
    assert code == 1
    assert err.startswith(f"::error::{bad}: cannot read the report (")
    if text == "{}":
        assert err == f"::error::{bad}: cannot read the report (KeyError('files'))\n"


@pytest.mark.parametrize("files", [{}, {"a.gd": []}])
def test_a_report_without_mutants_fails_even_against_itself(cr, tmp_path, capsys, files):  # type: ignore[no-untyped-def]
    empty = _write(tmp_path, "a.json", files)
    code, out, err = _run(cr, capsys, empty, empty)
    assert (code, out) == (1, "")
    assert err == f"::error::{empty}: the report holds no mutants\n"


def test_an_unexpected_status_fails_even_when_both_agree(cr, tmp_path, capsys):  # type: ignore[no-untyped-def]
    odd = _write(tmp_path, "a.json", {"a.gd": [_m(1, "Mystery")]})
    code, out, err = _run(cr, capsys, odd, odd)
    assert (code, out) == (1, "")
    assert (
        err == f"::error::{odd}: a.gd:1:1-1:3 comparison -> != has an unexpected status 'Mystery'\n"
    )


@pytest.mark.parametrize("field", ["status", "mutatorName", "replacement", "location"])
def test_a_missing_field_fails(cr, tmp_path, capsys, field):  # type: ignore[no-untyped-def]
    mutant = _m(1, "Killed")
    del mutant[field]
    bad = _write(tmp_path, "a.json", {"a.gd": [mutant]})
    code, _, err = _run(cr, capsys, bad, bad)
    assert code == 1
    assert err == f"::error::{bad}: a mutant in a.gd lacks a field (KeyError({field!r}))\n"


@pytest.mark.parametrize("entry", [{"source": "x"}, {"mutants": {}}, []], ids=str)
def test_a_file_without_a_mutant_list_fails(cr, tmp_path, capsys, entry):  # type: ignore[no-untyped-def]
    # Another file has mutants, so counting this one as empty would pass.
    good = {"mutants": [_m(1, "Killed")]}
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"files": {"a.gd": good, "b.gd": entry}}), encoding="utf-8")
    code, _, err = _run(cr, capsys, str(bad), str(bad))
    assert code == 1
    assert err == f"::error::{bad}: b.gd has no list of mutants\n"
