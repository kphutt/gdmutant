"""On Windows, gdmutant says so when a shell would run another program for the same bare name.

`godot` typed in a shell runs a `godot.cmd` that comes first on PATH. gdmutant starts programs
without a shell, so it skips that file and runs a later `godot.exe`, maybe another version.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gdmutant import cli

_WARNING = (
    "warning: your shell runs C:\\shims\\tool.CMD for `tool`, "
    "but gdmutant runs C:\\bin\\tool.exe.\n"
    "  To choose, pass the full path of the .exe you want with --godot."
)


def _on_windows(monkeypatch: pytest.MonkeyPatch, found: dict[str, str]) -> None:
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.shutil, "which", found.get)


@pytest.mark.parametrize("extension", ["CMD", "cmd", "BAT"])
def test_a_script_ahead_of_the_exe_is_named_with_the_exe(
    monkeypatch: pytest.MonkeyPatch, extension: str
) -> None:
    script = f"C:\\shims\\tool.{extension}"
    _on_windows(monkeypatch, {"tool": script, "tool.exe": "C:\\bin\\tool.exe"})
    expected = _WARNING.replace("C:\\shims\\tool.CMD", script)
    assert cli._other_program_warning("tool", "with --godot") == expected


@pytest.mark.parametrize(
    ("program", "found"),
    [
        ("tool", {"tool": "C:\\bin\\tool.EXE", "tool.exe": "C:\\bin\\tool.exe"}),
        ("tool", {"tool": "C:\\shims\\tool.CMD"}),  # nothing starts: the "not found" error says so
        ("tool", {}),
        # A Unix script, which cmd.exe and PowerShell skip as gdmutant does.
        ("tool", {"tool": "C:\\shims\\tool", "tool.exe": "C:\\bin\\tool.exe"}),
        # Windows adds no .exe to a name with a dot, so nothing starts.
        ("tool4.7", {"tool4.7": "C:\\shims\\tool4.7.CMD", "tool4.7.exe": "C:\\bin\\tool4.7.exe"}),
        ("tool", {"tool.exe": "C:\\bin\\tool.exe"}),
        ("shims/tool", {"shims/tool": "shims\\tool.CMD", "shims/tool.exe": "shims\\tool.exe"}),
    ],
)
def test_nothing_is_said_when_the_shell_agrees_or_the_path_is_given(
    monkeypatch: pytest.MonkeyPatch, program: str, found: dict[str, str]
) -> None:
    _on_windows(monkeypatch, found)
    assert cli._other_program_warning(program, "with --godot") is None


def test_nothing_is_said_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_windows(monkeypatch, {"tool": "/shims/tool.cmd", "tool.exe": "/bin/tool.exe"})
    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert cli._other_program_warning("tool", "with --godot") is None


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows looks for .cmd files on PATH")
def test_real_files_on_a_real_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("shims/tool.cmd", "bin/tool.exe"):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_bytes(b"")
    monkeypatch.setenv("PATH", f"{tmp_path / 'shims'};{tmp_path / 'bin'}")
    warning = cli._other_program_warning("tool", "with --godot")
    assert warning is not None
    assert str(tmp_path / "shims" / "tool.cmd").lower() in warning.lower()
    assert str(tmp_path / "bin" / "tool.exe").lower() in warning.lower()
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'};{tmp_path / 'shims'}")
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
