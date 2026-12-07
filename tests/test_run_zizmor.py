"""Tests for `scripts/run_zizmor.py`, the wrapper that keeps a GitHub API outage from failing the
workflow-security check while a real finding still does.

The outage text is captured from a real failed run (zizmor 1.14.2, a 502 from api.github.com).
Docs for the exit codes: https://docs.zizmor.sh/usage/
"""

from __future__ import annotations

import importlib.util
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
    assert "::warning" not in capsys.readouterr().out


def test_a_persistent_outage_falls_back_offline_and_says_so(
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = Script((1, OUTAGE), (1, OUTAGE), (1, OUTAGE), (0, ""))
    assert run_zizmor.run_with_fallback(CMD, script, script.sleep) == 0
    assert script.commands == [CMD, CMD, CMD, [*CMD, "--offline"]]
    assert script.sleeps == [run_zizmor.WAIT_SECONDS] * run_zizmor.RETRIES
    out = capsys.readouterr().out
    assert "::warning" in out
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


def test_run_command_returns_exit_code_and_output(capsys: pytest.CaptureFixture[str]) -> None:
    import sys

    code, output = run_zizmor.run_command(
        [sys.executable, "-c", "import sys; print('hi'); sys.exit(3)"]
    )
    assert code == 3
    assert output.strip() == "hi"
    assert "hi" in capsys.readouterr().out


def test_main_runs_the_command_after_the_double_dash() -> None:
    import sys

    assert run_zizmor.main(["--", sys.executable, "-c", "raise SystemExit(0)"]) == 0
