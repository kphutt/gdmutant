"""A path that `Path.resolve` cannot resolve (a symlink loop raises `RuntimeError` on Python 3.12)
must not end a run with a traceback. One test builds a real loop; the ones that take the `loop`
fixture make `Path.resolve` raise for every path, so they run without symlink rights."""

import ast
import errno
import os
import subprocess
from pathlib import Path

import pytest
from conftest import patch_run
from test_marker_run import _registers

import gdmutant.adapters.gdscript.marker_run as marker_mod
import gdmutant.cli as cli
from gdmutant.adapters.gdscript.marker_run import GDScriptMarker
from gdmutant.adapters.gdscript.runner import GdUnit4Runner
from gdmutant.cli import main
from gdmutant.engine.htmlreport import _display_path
from gdmutant.engine.loop import SourceOutsideProject, _names, _project_relative, _relative_to
from gdmutant.engine.paths import resolve_or_none, resolved

_GD = "func f(a):\n\treturn a > 1\n"


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self: Path, strict: bool = False) -> Path:
        raise RuntimeError(f"Symlink loop from {self}")

    monkeypatch.setattr(Path, "resolve", refuse)


def _loop_only_at(monkeypatch: pytest.MonkeyPatch, only: Path) -> None:
    real_resolve = Path.resolve

    def refuse_one(self: Path, strict: bool = False) -> Path:
        if self == only:
            raise RuntimeError(f"Symlink loop from {self}")
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", refuse_one)


def test_a_real_symlink_loop_is_an_error_when_named_and_skipped_in_a_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    link = tmp_path / "loop.gd"
    try:
        link.symlink_to(link.name)
    except OSError:
        pytest.skip("this platform or account cannot create symlinks")
    (tmp_path / "ok.gd").write_text(_GD, encoding="utf-8")
    assert main(["run", str(link), "--dry-run"]) == 2
    named = capsys.readouterr()
    assert "cannot read" in named.out + named.err
    assert main(["run", str(tmp_path), "--dry-run"]) == 0
    scanned = capsys.readouterr()
    assert "skipped 1 directory file(s)" in scanned.out + scanned.err
    assert "ok.gd" in scanned.out


def test_the_cli_lists_mutants_for_a_script_in_a_loop(
    tmp_path: Path, loop: None, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "f.gd"
    script.write_text(_GD, encoding="utf-8")
    assert main(["run", str(script), "--dry-run"]) == 0
    assert "f.gd" in capsys.readouterr().out


def test_the_cli_keys_changed_lines_by_a_loop_script_s_absolute_path(
    tmp_path: Path, loop: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_git(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, "@@ -1 +2 @@\n", "")

    monkeypatch.setattr(cli.subprocess, "run", fake_git)
    script = tmp_path / "f.gd"
    assert cli._changed_lines("HEAD", [str(script)]) == {os.path.abspath(script): {2}}


def test_a_loop_file_is_shown_and_matched_by_name_in_the_loop_module(
    tmp_path: Path, loop: None
) -> None:
    here = tmp_path / "a" / "f.gd"
    assert _relative_to(str(here), str(tmp_path)) == "a/f.gd"
    assert _names((str(here),), here)
    assert not _names((str(tmp_path / "g.gd"),), here)


@pytest.mark.parametrize("looping", ["script", "project"])
def test_a_parallel_run_refuses_when_the_script_or_the_project_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, looping: str
) -> None:
    script = tmp_path / "f.gd"
    _loop_only_at(monkeypatch, script if looping == "script" else tmp_path)
    with pytest.raises(SourceOutsideProject) as refused:
        _project_relative(str(script), str(tmp_path), why="WHY", fix="FIX")
    assert str(refused.value) == (
        f"{script.as_posix()} or the project directory {tmp_path} cannot be resolved "
        "(a symlink loop), so WHY. Fix the link, or FIX."
    )


def test_the_html_report_shows_a_loop_file_relative_to_the_project(
    tmp_path: Path, loop: None
) -> None:
    assert _display_path(str(tmp_path / "a" / "f.gd"), str(tmp_path)) == "a/f.gd"


@pytest.mark.parametrize("looping", ["project", "report"])
def test_the_runner_refuses_to_delete_a_report_it_cannot_locate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, looping: str
) -> None:
    project, report = tmp_path / "game", tmp_path / "game" / "report.xml"
    _loop_only_at(monkeypatch, project if looping == "project" else report)
    with pytest.raises(SourceOutsideProject) as refused:
        GdUnit4Runner(report_path=str(report)).run(str(project))
    assert str(refused.value) == (
        f"cannot resolve the project {str(project)!r} or the report path {str(report)!r} "
        "(a symlink loop). gdmutant deletes the report file before every run, so it refuses to "
        "guess where it is. Fix the link."
    )


def test_the_runner_command_names_a_loop_project_by_its_absolute_path(
    tmp_path: Path, loop: None
) -> None:
    command = GdUnit4Runner().command(str(tmp_path))
    assert str(tmp_path) in command


def test_the_marker_run_imports_a_loop_copy_by_its_absolute_path(
    tmp_path: Path, loop: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    patch_run(monkeypatch, marker_mod, _registers(calls))
    GDScriptMarker(godot="g")._register(tmp_path)
    assert calls[0][calls[0].index("--path") + 1] == os.path.abspath(tmp_path)


def test_the_helper_falls_back_to_the_folder_then_to_the_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert resolve_or_none(tmp_path) == tmp_path.resolve()
    real = tmp_path / "real"

    def folder_only(self: Path, strict: bool = False) -> Path:
        if self.name == "loop.gd":
            raise RuntimeError("Symlink loop")
        return real

    monkeypatch.setattr(Path, "resolve", folder_only)
    assert resolve_or_none(tmp_path / "loop.gd") is None
    assert resolved(tmp_path / "loop.gd") == real / "loop.gd"


def _windows_loop() -> OSError:
    failure = OSError(errno.EINVAL, "The name of the file cannot be resolved by the system")
    failure.winerror = 1921  # type: ignore[attr-defined]
    return failure


@pytest.mark.parametrize("failure", [OSError(errno.ELOOP, "loop"), _windows_loop()])
def test_a_loop_only_a_strict_resolve_reports_is_still_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: OSError
) -> None:
    """Python 3.13: a loose resolve returns a looping path, and only a strict one raises."""

    def python_313(self: Path, strict: bool = False) -> Path:
        if strict:
            raise failure
        return self

    monkeypatch.setattr(Path, "resolve", python_313)
    assert resolve_or_none(tmp_path / "loop.gd") is None


def test_a_file_that_does_not_exist_yet_still_resolves(tmp_path: Path) -> None:
    missing = tmp_path / "reports" / "report.xml"
    assert resolve_or_none(missing) == tmp_path.resolve() / "reports" / "report.xml"


def test_the_runner_leaves_a_real_looping_report_link_alone(tmp_path: Path) -> None:
    link = tmp_path / "report.xml"
    try:
        link.symlink_to(link.name)
    except OSError:
        pytest.skip("this platform or account cannot create symlinks")
    assert resolve_or_none(link / "under") is None
    with pytest.raises(SourceOutsideProject):
        GdUnit4Runner(report_path="report.xml").run(str(tmp_path))
    assert link.is_symlink()


def _bare_resolves(source: str) -> list[int]:
    """The lines that name a `resolve` attribute, whether they call it or pass it on."""
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr == "resolve"
    ]


def test_the_scanner_finds_a_bare_resolve() -> None:
    assert _bare_resolves("x = 1\ny = Path(p).resolve()\n") == [2]
    assert _bare_resolves("x = list(map(Path.resolve, ps))\n") == [1]
    assert _bare_resolves("x = sorted(ps, key=Path.resolve)\n") == [1]
    assert _bare_resolves("f = p.resolve\nf()\n") == [1]
    assert _bare_resolves("y = resolved(p)\n") == []


def test_no_module_uses_path_resolve_outside_the_helper() -> None:
    package = Path(__file__).resolve().parent.parent / "gdmutant"
    helper = package / "engine" / "paths.py"
    modules = list(package.rglob("*.py"))
    assert helper in modules, "the scan found no package to read"
    found = {
        f"{path.relative_to(package).as_posix()}:{line}"
        for path in modules
        if path != helper
        for line in _bare_resolves(path.read_text(encoding="utf-8"))
    }
    assert not found, f"use gdmutant.engine.paths.resolved or resolve_or_none instead: {found}"
