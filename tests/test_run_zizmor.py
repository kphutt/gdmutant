"""Tests for `scripts/run_zizmor.py`, the wrapper that keeps a GitHub API outage from failing the
workflow-security check while a real finding still does.

The outage text is captured from a real failed run (zizmor 1.14.2, a 502 from api.github.com).
Docs for the exit codes: https://docs.zizmor.sh/usage/
"""

from __future__ import annotations

import importlib.util
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "run_zizmor.py"
_spec = importlib.util.spec_from_file_location("run_zizmor", _SCRIPT)
assert _spec and _spec.loader
run_zizmor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_zizmor)

OUTAGE = """ INFO audit: zizmor: 🌈 completed ./.github/workflows/zizmor.yml
fatal: no audit was performed
ref-version-mismatch failed on file://./action.yml

Caused by:
    0: request error while accessing GitHub API
    1: HTTP status server error (502 Bad Gateway) for url (https://api.github.com/repos/chickensoft-games/setup-godot/commits/refs/heads/v2.4.3)
"""
FINDING = """error[unpinned-uses]: unpinned action reference
  --> ./.github/workflows/ci.yml:10:9
"""
OTHER_FAILURE = (
    "fatal: no audit was performed\nCaused by:\n"
    "    0: HTTP status client error (401 Unauthorized)\n"
)

CLIENT_ERROR = (
    "fatal: no audit was performed\nCaused by:\n"
    "    0: request error while accessing GitHub API\n"
    "    1: HTTP status client error (404 Not Found) for url (https://api.github.com/repos/x/y)\n"
)

CMD = ["uvx", "zizmor@1.14.2", "--persona=pedantic", "."]


class Script:
    """A fake runner that plays back (exit code, output) pairs and records each command."""

    def __init__(self, *results: tuple[int, str]) -> None:
        self.results = list(results)
        self.commands: list[list[str]] = []
        self.sleeps: list[float] = []

    def __call__(self, command: Sequence[str]) -> tuple[int, str]:
        self.commands.append(list(command))
        return self.results.pop(0)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def test_outage_is_recognised_only_as_exit_1_with_a_5xx() -> None:
    assert run_zizmor.is_api_outage(1, OUTAGE)
    assert not run_zizmor.is_api_outage(0, OUTAGE)
    assert not run_zizmor.is_api_outage(13, OUTAGE)
    assert not run_zizmor.is_api_outage(1, OTHER_FAILURE)
    assert not run_zizmor.is_api_outage(1, CLIENT_ERROR)
    assert not run_zizmor.is_api_outage(1, "")


def test_a_clean_run_is_not_retried() -> None:
    script = Script((0, ""))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 0
    assert script.commands == [CMD]
    assert script.sleeps == []


def test_a_real_finding_still_fails_and_is_not_retried() -> None:
    script = Script((13, FINDING))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 13
    assert script.commands == [CMD]


def test_a_non_outage_error_still_fails_and_is_not_retried() -> None:
    script = Script((1, OTHER_FAILURE))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 1
    assert script.commands == [CMD]


def test_an_outage_that_clears_on_retry_passes_online(capsys: pytest.CaptureFixture[str]) -> None:
    script = Script((1, OUTAGE), (0, ""))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 0
    assert script.commands == [CMD, CMD]
    assert script.sleeps == [run_zizmor.WAIT_SECONDS]
    out = capsys.readouterr().out
    assert "zizmor: GitHub API 5xx, retry 1 of 2 in 20s" in out
    assert "::warning" not in out


def test_a_persistent_outage_falls_back_offline_and_says_so(
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = Script((1, OUTAGE), (1, OUTAGE), (1, OUTAGE), (0, ""))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 0
    assert script.commands == [CMD, CMD, CMD, [*CMD, "--offline"]]
    assert script.sleeps == [run_zizmor.WAIT_SECONDS] * run_zizmor.RETRIES
    out = capsys.readouterr().out
    assert "::warning title=zizmor online audits skipped::" in out
    assert "did NOT run" in out


def test_a_real_finding_in_the_offline_fallback_still_fails() -> None:
    script = Script((1, OUTAGE), (1, OUTAGE), (1, OUTAGE), (13, FINDING))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 13


def test_a_finding_on_a_retry_fails_without_going_offline() -> None:
    script = Script((1, OUTAGE), (14, FINDING))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 14
    assert script.commands == [CMD, CMD]


def test_main_needs_a_command_after_the_double_dash(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_zizmor.main([]) == 2
    assert run_zizmor.main(["--"]) == 2
    assert "usage" in capsys.readouterr().err


class FakeRun:
    """Stands in for `subprocess.run`, so no process starts and the suite's launch count holds."""

    def __init__(self, returncode: int, stdout: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, self.returncode, self.stdout)


def test_run_command_returns_exit_code_and_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeRun(3, "hi\n")
    monkeypatch.setattr(run_zizmor.subprocess, "run", fake)
    assert run_zizmor.run_command(CMD) == (3, "hi\n")
    assert capsys.readouterr().out == "hi\n"
    [(command, kwargs)] = fake.calls
    assert command == CMD
    assert kwargs == {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "check": False,
    }


def test_run_command_passes_a_list_even_when_given_a_tuple(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRun(0, "")
    monkeypatch.setattr(run_zizmor.subprocess, "run", fake)
    run_zizmor.run_command(tuple(CMD))
    assert isinstance(fake.calls[0][0], list)


def test_run_command_writes_utf8_when_the_console_names_no_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_zizmor.subprocess, "run", FakeRun(0, "ok \U0001f308\n"))
    written: list[str] = []

    class Console:
        encoding = None

        def write(self, text: str) -> None:
            written.append(text)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(run_zizmor.sys, "stdout", Console())
    run_zizmor.run_command(CMD)
    assert written == ["ok \U0001f308\n"]


def test_run_command_survives_a_console_that_cannot_encode_the_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_zizmor.subprocess, "run", FakeRun(0, "ok \U0001f308\n"))
    written: list[str] = []

    class Console:
        encoding = "ascii"

        def write(self, text: str) -> None:
            written.append(text)

        def flush(self) -> None:
            written.append("<flush>")

    monkeypatch.setattr(run_zizmor.sys, "stdout", Console())
    assert run_zizmor.run_command(CMD) == (0, "ok \U0001f308\n")
    assert written == ["ok ?\n", "<flush>"]


def test_main_runs_the_command_after_the_double_dash(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRun(0, "")
    monkeypatch.setattr(run_zizmor.subprocess, "run", fake)
    assert run_zizmor.main(["--", *CMD]) == 0
    assert [command for command, _ in fake.calls] == [CMD]
