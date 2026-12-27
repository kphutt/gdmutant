"""Tests for action.yml's "Run gdmutant" step: how the Action's inputs become gdmutant's argv.

Extracts the step's actual embedded Python script straight from action.yml (so these can never
validate a copy that's drifted from what's really shipped) and executes it in-process, with
subprocess.run monkeypatched so gdmutant is never actually invoked. Same technique as
test_action_install_step.py -- see that file's docstring for why exec()-ing the extracted source
sidesteps cross-platform subprocess/argv fragility entirely.

What this does NOT exercise: GitHub's own `${{ }}` composite-action expression evaluation -- env:
values here are plain env vars, not resolved through the Actions runner.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent

_ENV_KEYS = (
    "INPUT_PATHS",
    "INPUT_PROJECT",
    "INPUT_RUNNER",
    "INPUT_TESTS",
    "INPUT_COMMAND",
    "INPUT_SINCE",
    "INPUT_ARGS",
    "INPUT_JOB_SUMMARY",
    "REPORT_JSON",
    "GITHUB_OUTPUT",
    "GODOT",
)

_REQUIRED = {
    "INPUT_PROJECT": "./",
    "INPUT_RUNNER": "gdunit4",
    "REPORT_JSON": "/tmp/gdmutant-report.json",
}


def _run_step_python() -> str:
    """The exact Python source inside action.yml's "Run gdmutant" step's `python - <<'PY'`
    heredoc."""
    action = yaml.safe_load((REPO / "action.yml").read_text(encoding="utf-8"))
    steps = action["runs"]["steps"]
    run_step = next(step for step in steps if step["name"] == "Run gdmutant")
    run = run_step["run"]
    assert isinstance(run, str)
    match = re.search(r"<<'PY'\n(.*)\nPY", run, re.DOTALL)
    assert match, "could not find a python - <<'PY' ... PY heredoc in the run step"
    return match.group(1)


def _assemble(monkeypatch: pytest.MonkeyPatch, **env: str) -> tuple[list[str], int]:
    """Run the extracted run-step script in-process. Returns the gdmutant argv it would have
    invoked and the script's exit code (always 0 here, since subprocess.run is faked to
    succeed)."""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in {**_REQUIRED, **env}.items():
        monkeypatch.setenv(key, value)

    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as excinfo:
        exec(compile(_run_step_python(), "<run-step>", "exec"), {})
    return captured["cmd"], excinfo.value.code


def test_action_declares_the_command_input_and_wires_it_into_the_run_step() -> None:
    # The heredoc-extraction tests below only exercise the assembly script in isolation, so they'd
    # stay green even if action.yml's `command` input or its env wiring were deleted entirely (the
    # tests set INPUT_COMMAND directly, they never observe what actually populates it). This pins
    # the two halves those tests can't see, straight from the parsed action.yml.
    action = yaml.safe_load((REPO / "action.yml").read_text(encoding="utf-8"))
    declared = action["inputs"]["command"]
    assert declared["required"] is False
    assert declared["default"] == ""
    run_step = next(s for s in action["runs"]["steps"] if s["name"] == "Run gdmutant")
    assert run_step["env"]["INPUT_COMMAND"] == "${{ inputs.command }}"


def test_minimal_inputs_default_to_the_whole_project(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, code = _assemble(monkeypatch)
    assert code == 0
    assert cmd == [
        "gdmutant",
        "run",
        "./",
        "--project",
        "./",
        "--runner",
        "gdunit4",
        "--json",
        "/tmp/gdmutant-report.json",
        "--report",
        "step-summary",
    ]


@pytest.mark.parametrize("paths", ["", "  "])
def test_a_project_path_with_a_space_stays_one_target(
    monkeypatch: pytest.MonkeyPatch, paths: str
) -> None:
    cmd, _ = _assemble(monkeypatch, INPUT_PROJECT="My Game", INPUT_PATHS=paths)
    assert cmd[:5] == ["gdmutant", "run", "My Game", "--project", "My Game"]


def test_paths_are_split_on_spaces_unless_quoted(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, _ = _assemble(monkeypatch, INPUT_PROJECT="My Game", INPUT_PATHS="a.gd 'My Game/src'")
    assert cmd[:5] == ["gdmutant", "run", "a.gd", "My Game/src", "--project"]


def test_command_input_adds_the_command_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, code = _assemble(
        monkeypatch,
        INPUT_RUNNER="command",
        INPUT_COMMAND="godot --headless --script res://tests/run_tests.gd",
    )
    assert code == 0
    assert "--command" in cmd
    idx = cmd.index("--command")
    assert cmd[idx + 1] == "godot --headless --script res://tests/run_tests.gd"


def test_empty_command_input_adds_no_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, code = _assemble(monkeypatch, INPUT_COMMAND="  ")
    assert code == 0
    assert "--command" not in cmd


def test_command_input_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, code = _assemble(monkeypatch, INPUT_RUNNER="command", INPUT_COMMAND="  godot --headless  ")
    assert code == 0
    idx = cmd.index("--command")
    assert cmd[idx + 1] == "godot --headless"


def test_args_can_still_override_after_command(monkeypatch: pytest.MonkeyPatch) -> None:
    # `command` is a first-class input now, but `args` stays the raw escape hatch: it's appended
    # last, so a consumer who needs to override or extend past what `command` expresses still can.
    cmd, code = _assemble(
        monkeypatch,
        INPUT_RUNNER="command",
        INPUT_COMMAND="godot --headless",
        INPUT_ARGS='--command "godot --headless --verbose"',
    )
    assert code == 0
    positions = [i for i, part in enumerate(cmd) if part == "--command"]
    assert len(positions) == 2
    assert positions[0] < positions[1]

    # Close the loop against gdmutant's own real parser, not just argv ordering: confirm a repeated
    # --command actually resolves to the later value the way argparse's own dest-overwrite behavior
    # says it should, rather than trusting a comment about how argparse works.
    from gdmutant.cli import build_parser

    parsed = build_parser().parse_args(cmd[1:])  # drop the leading "gdmutant" program name
    assert parsed.test_command == "godot --headless --verbose"


def test_tests_and_since_still_work_alongside_command(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, code = _assemble(
        monkeypatch,
        INPUT_TESTS="res://test/unit",
        INPUT_SINCE="origin/main",
    )
    assert code == 0
    assert "--tests" in cmd
    assert cmd[cmd.index("--tests") + 1] == "res://test/unit"
    assert "--since" in cmd
    assert cmd[cmd.index("--since") + 1] == "origin/main"
    assert "--command" not in cmd


def test_job_summary_false_skips_the_report_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, code = _assemble(monkeypatch, INPUT_JOB_SUMMARY="false")
    assert code == 0
    assert "--report" not in cmd


_WINDOWS_AND_NOT = [
    ("win32", ["src\\a.gd", "my game\\b.gd"]),
    ("linux", ["srca.gd", "my game\\b.gd"]),
]


@pytest.mark.parametrize(("platform", "expected"), _WINDOWS_AND_NOT)
@pytest.mark.parametrize("key", ["INPUT_PATHS", "INPUT_ARGS"])
def test_a_backslash_separates_folders_on_windows_only(
    monkeypatch: pytest.MonkeyPatch, key: str, platform: str, expected: list[str]
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    cmd, _ = _assemble(monkeypatch, **{key: r"src\a.gd 'my game\b.gd'"})
    assert (cmd[2:4] if key == "INPUT_PATHS" else cmd[-2:]) == expected


@pytest.mark.parametrize("text", ["a#b #c", "a\n b\tc", "'a b'c", "a;b (c) d|e", r"a\ b", "''"])
def test_words_split_as_a_shell_would_off_windows(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    cmd, _ = _assemble(monkeypatch, INPUT_PATHS=text)
    assert cmd[2 : cmd.index("--project")] == shlex.split(text)


def test_on_windows_godot_gets_a_name_that_windows_can_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    godot = tmp_path / "godot"
    godot.write_text("the engine", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")
    for _ in range(2):  # a second use of the action finds the name already there
        _assemble(monkeypatch, GODOT=str(godot))
    assert os.path.samefile(godot, tmp_path / "godot.exe")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_off_windows_godot_keeps_its_one_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str
) -> None:
    godot = tmp_path / "godot"
    godot.write_text("the engine", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", platform)
    _assemble(monkeypatch, GODOT=str(godot))
    assert [each.name for each in tmp_path.iterdir()] == ["godot"]


def test_on_windows_a_missing_godot_setting_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _, code = _assemble(monkeypatch)
    assert code == 0
