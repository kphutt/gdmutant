"""On Windows, gdmutant says so when a shell would run another program for the same bare name.

`godot` typed in a shell runs a `godot.cmd` that comes first on PATH. gdmutant starts programs
without a shell, so it skips that file and runs a later `godot.exe`, maybe another version.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from gdmutant import cli


def _on_windows(monkeypatch: pytest.MonkeyPatch, root: Path, *files: str) -> None:
    """Act as Windows with `files`, each "folder/name", their folders on PATH in that order.

    The folder called "current" stands for the one the user is in, which is not on PATH."""
    for file in files:
        (root / file).parent.mkdir(exist_ok=True)
        (root / file).write_bytes(b"")
    folders = dict.fromkeys(file.split("/")[0] for file in files)
    on_path = [str(root / folder) for folder in folders if folder != "current"]
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.os, "curdir", str(root / "current"))
    monkeypatch.setenv("PATH", os.pathsep.join(on_path))
    monkeypatch.delenv("PATHEXT", raising=False)


@pytest.mark.parametrize(
    ("files", "shell", "here"),
    [
        (("shims/tool.CMD", "bin/tool.EXE"), "shims/tool.CMD", "bin/tool.EXE"),
        (("shims/tool.BAT", "bin/tool.EXE"), "shims/tool.BAT", "bin/tool.EXE"),
        (("shims/tool", "shims/tool.CMD", "bin/tool.EXE"), "shims/tool.CMD", "bin/tool.EXE"),
        # cmd.exe and PowerShell skip a Unix script, and so reach the .cmd.
        (("unix/tool", "shims/tool.CMD", "bin/tool.EXE"), "shims/tool.CMD", "bin/tool.EXE"),
        (("current/tool", "shims/tool.CMD", "bin/tool.EXE"), "shims/tool.CMD", "bin/tool.EXE"),
        (("current/tool.CMD", "bin/tool.EXE"), "current/tool.CMD", "bin/tool.EXE"),
        (("a/tool.CMD", "b/tool.CMD", "c/tool.EXE", "d/tool.EXE"), "a/tool.CMD", "c/tool.EXE"),
    ],
)
def test_a_script_ahead_of_the_exe_is_named_with_the_exe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, files: tuple[str, ...], shell: str, here: str
) -> None:
    _on_windows(monkeypatch, tmp_path, *files)
    assert cli._other_program_warning("tool", "with --godot") == (
        f"warning: your shell runs {tmp_path / shell} for `tool`, "
        f"but gdmutant runs {tmp_path / here}.\n"
        "  To choose, pass the full path of the .exe you want with --godot."
    )


@pytest.mark.parametrize(
    ("program", "files"),
    [
        ("tool", ("bin/tool.EXE", "shims/tool.CMD")),
        ("tool", ("bin/tool.EXE", "bin/tool.CMD")),
        ("tool", ("current/tool.EXE", "shims/tool.CMD")),
        ("tool", ("shims/tool.CMD",)),  # nothing starts: the "not found" error says so
        ("tool", ()),
        ("tool", ("unix/tool", "bin/tool.EXE")),
        # Windows adds no .exe to a name with a dot, so nothing starts.
        ("tool4.7", ("shims/tool4.7.CMD", "bin/tool4.7.EXE")),
    ],
)
def test_nothing_is_said_when_the_shell_agrees_or_nothing_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, program: str, files: tuple[str, ...]
) -> None:
    _on_windows(monkeypatch, tmp_path, *files)
    assert cli._other_program_warning(program, "with --godot") is None


def test_the_extensions_come_from_pathext(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _on_windows(monkeypatch, tmp_path, "shims/tool.PY", "bin/tool.exe")
    assert cli._other_program_warning("tool", "with --godot") is None
    monkeypatch.setenv("PATHEXT", ".exe;.PY")
    warning = cli._other_program_warning("tool", "with --godot")
    assert warning is not None and "tool.PY for `tool`" in warning


@pytest.mark.parametrize("pathext", ["", ".COM;.EXE;.BAT;.CMD;", ";.EXE;;.CMD"])
def test_a_blank_in_pathext_does_not_match_a_unix_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pathext: str
) -> None:
    _on_windows(monkeypatch, tmp_path, "unix/tool", "shims/tool.CMD", "bin/tool.EXE")
    monkeypatch.setenv("PATHEXT", pathext)
    warning = cli._other_program_warning("tool", "with --godot")
    assert warning is not None and f"{tmp_path / 'shims/tool.CMD'} for `tool`" in warning


def test_nothing_is_said_for_a_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _on_windows(monkeypatch, tmp_path, "shims/x", "bin/x")
    for name in ("shims/here/tool.CMD", "bin/here/tool.EXE"):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_bytes(b"")
    assert cli._other_program_warning("here/tool", "with --godot") is None


def test_nothing_is_said_off_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _on_windows(monkeypatch, tmp_path, "shims/tool.CMD", "bin/tool.EXE")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert cli._other_program_warning("tool", "with --godot") is None


@pytest.mark.parametrize(
    ("flags", "asked"),
    [
        (["--runner", "gdunit4"], [("engine", "with --godot")]),
        (["--runner", "command", "--command", "suite -x"], [("suite", "in --command")]),
        (
            ["--runner", "command", "--command", "suite -x", "--coverage-analysis", "all"],
            [("engine", "with --godot"), ("suite", "in --command")],
        ),
    ],
)
def test_a_run_checks_each_program_it_starts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    asked: list[tuple[str, str]],
) -> None:
    calls: list[tuple[str, str]] = []

    def warning(program: str, pass_it_in: str) -> str | None:
        calls.append((program, pass_it_in))
        return f"warned about {program}" if program == "engine" else None

    monkeypatch.setattr(cli, "_other_program_warning", warning)
    monkeypatch.setattr(cli, "run_mutation", lambda *_args, **_options: 0)
    source = tmp_path / "a.gd"
    source.write_text("func f(a, b):\n\treturn a < b\n", encoding="utf-8")
    assert (
        cli.main(["run", str(source), "--project", str(tmp_path), "--godot", "engine", *flags]) == 0
    )
    assert calls == asked
    err = capsys.readouterr().err
    assert ("warned about engine\n" in err) is (("engine", "with --godot") in asked)
    assert "None" not in err
