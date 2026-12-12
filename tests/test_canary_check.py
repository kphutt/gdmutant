"""The live self-test's canary checks, driven by a stubbed GUT run (no Godot).

`tests/test_selftest_live.py` is skipped without a Godot binary, so the two checks it calls live in
`tests/canary_check.py` and are tested here, where a plain `uv run pytest` collects them."""

import subprocess
from pathlib import Path

import pytest
from canary_check import assert_no_canary, assert_no_canary_on_stderr
from conftest import patch_run

import gdmutant.adapters.gdscript.runner as runner_mod
from gdmutant import cli
from gdmutant.adapters.gdscript.runner import GutRunner


def _runner_after_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: list[str]
) -> GutRunner:
    """A `GutRunner` that has run once per entry of `counts`, each run reporting that many tests."""
    report = tmp_path / "reports" / "gut_results.xml"
    report.parent.mkdir(parents=True)
    pending = iter(counts)

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text(
                f'<testsuites><testsuite tests="{next(pending)}" failures="0"/></testsuites>',
                encoding="utf-8",
            )
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    for _ in counts:
        runner.run(str(tmp_path))
    return runner


def test_the_in_process_check_fails_with_the_canarys_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steady = _runner_after_runs(tmp_path / "steady", monkeypatch, ["3", "3"])
    assert_no_canary(steady)  # a stable run passes the check
    flaky = _runner_after_runs(tmp_path / "flaky", monkeypatch, ["3", "5"])  # more than baseline
    with pytest.raises(AssertionError, match="test collection was non-deterministic"):
        assert_no_canary(flaky)


def test_the_subprocess_check_fails_with_the_canarys_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    steady = _runner_after_runs(tmp_path / "steady", monkeypatch, ["3", "3"])
    cli._emit_runner_warning(steady)
    quiet = capsys.readouterr().err
    # Other stderr text, the "all mutants survived" warning included, is not the canary.
    assert_no_canary_on_stderr(quiet + "warning: all mutants survived\nprogress 1/3\n")
    flaky = _runner_after_runs(tmp_path / "flaky", monkeypatch, ["3", "5"])
    cli._emit_runner_warning(flaky)  # the real emitter, as the CLI subprocess runs it
    loud = capsys.readouterr().err
    with pytest.raises(AssertionError, match="test collection was non-deterministic"):
        assert_no_canary_on_stderr("progress 1/3\n" + loud)
