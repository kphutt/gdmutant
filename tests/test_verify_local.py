"""scripts/verify_local.py exits 0 only when every step of the job passed.

The release workflow runs its last checks through this script, so a failed step that counts as a
pass could let a broken package out. No step really runs here: a stand-in returns each command's
exit code. The refusals for a missing or empty workflow are in test_gates_fail_on_empty_input.py.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "verify_local.py"
_spec = importlib.util.spec_from_file_location("verify_local", _SCRIPT)
assert _spec and _spec.loader
verify_local = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify_local)

STEPS = [
    {"name": "Lint", "run": "lint one\nlint two", "shell": None},
    {"name": "Tests", "run": "run tests", "shell": None},
]


def _main(
    monkeypatch: pytest.MonkeyPatch, *args: str, codes: dict[str, int] | None = None
) -> tuple[int, list[str], list[str]]:
    """Run main() over STEPS; return its exit code, the jobs it read and the commands it ran."""
    jobs: list[str] = []
    ran: list[str] = []

    def load_steps(job: str) -> list[dict]:
        jobs.append(job)
        return STEPS

    def run(command: str, **options: object) -> SimpleNamespace:
        assert options == {"cwd": verify_local.REPO_ROOT, "shell": True}
        ran.append(command)
        return SimpleNamespace(returncode=(codes or {}).get(command, 0))

    monkeypatch.setattr(verify_local, "load_steps", load_steps)
    monkeypatch.setattr(verify_local.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["verify_local.py", *args])
    return verify_local.main(), jobs, ran


def test_every_step_passing_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, jobs, ran = _main(monkeypatch)
    assert (code, jobs, ran) == (0, ["verify"], ["lint one\nlint two", "run tests"])
    out = capsys.readouterr().out
    assert "[1/2] Lint\n  ok\n" in out
    assert "All 2 steps of jobs.verify passed on " in out
    assert "FAILED" not in out


@pytest.mark.parametrize("exit_code", [1, 2, -1])
@pytest.mark.parametrize(
    ("command", "name"), [("lint one\nlint two", "Lint"), ("run tests", "Tests")]
)
def test_one_failed_step_exits_1_and_is_named_after_every_step_ran(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    name: str,
    exit_code: int,
) -> None:
    code, _jobs, ran = _main(monkeypatch, codes={command: exit_code})
    assert (code, len(ran)) == (1, 2)
    out = capsys.readouterr().out
    assert out.count("  FAILED: ") == 1
    assert out.endswith(f"FAILED (1/2):\n  - {name}\n")


def test_a_step_skipped_for_want_of_bash_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(verify_local.shutil, "which", lambda _name: None)
    monkeypatch.setitem(STEPS[0], "shell", "bash")
    code, _jobs, ran = _main(monkeypatch)
    assert (code, ran) == (1, ["run tests"])
    printed = capsys.readouterr()
    assert "SKIPPED" in printed.err
    assert printed.out.endswith("FAILED (1/2):\n  - Lint\n")


def test_list_shows_each_step_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, jobs, ran = _main(monkeypatch, "--job", "license-check", "--list")
    assert (code, jobs, ran) == (0, ["license-check"], [])
    listed = "1. Lint\n     lint one\n     lint two\n2. Tests\n     run tests\n"
    assert capsys.readouterr().out.endswith(listed)


@pytest.mark.parametrize(("exit_code", "passed"), [(0, True), (1, False)])
def test_a_bash_step_keeps_its_shell_and_stops_at_the_first_failed_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exit_code: int, passed: bool
) -> None:
    workflow = tmp_path / "ci.yml"
    step = "      - run: |\n          one\n          two\n        shell: bash\n"
    workflow.write_text(f"jobs:\n  verify:\n    steps:\n{step}", encoding="utf-8")
    monkeypatch.setattr(verify_local, "WORKFLOW", workflow)
    ran: list[list[str]] = []

    def run(command: list[str], **options: object) -> SimpleNamespace:
        assert options == {"cwd": verify_local.REPO_ROOT}
        ran.append(command)
        return SimpleNamespace(returncode=exit_code)

    monkeypatch.setattr(verify_local.shutil, "which", lambda name: f"/found/{name}")
    monkeypatch.setattr(verify_local.subprocess, "run", run)
    (loaded,) = verify_local.load_steps("verify")
    assert loaded["name"] == "one"
    assert verify_local.run_step(loaded) is passed
    assert ran == [["/found/bash", "-euo", "pipefail", "-c", "one\ntwo"]]
