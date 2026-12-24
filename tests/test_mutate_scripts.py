"""`scripts/mutate_scripts.py` and its workflow: every script is mutated once, or the run fails."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import mutate_scripts  # noqa: E402

WORKFLOWS = REPO / ".github" / "workflows"
DOC: dict[Any, Any] = yaml.safe_load((WORKFLOWS / "mutation-scripts.yml").read_text("utf-8"))
(JOB,) = DOC["jobs"].values()


class _Poodle:
    """Stands in for `subprocess.run`, and keeps each command with the config it was given."""

    def __init__(self, codes: dict[str, int]) -> None:
        self.codes = codes
        self.seen: list[tuple[str, str]] = []
        self.options: list[dict[str, Any]] = []

    def __call__(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        assert command[:2] == ["poodle", "-c"]
        assert command[3] == "--only"
        assert Path(command[2]).name == "poodle.toml"  # poodle reads the format off the name
        self.seen.append((command[4], Path(command[2]).read_text(encoding="utf-8")))
        self.options.append(options)
        return subprocess.CompletedProcess(command, self.codes.get(command[4], 0))


@pytest.mark.parametrize(
    "line",
    [
        "import speed",
        "    import speed  # noqa: E402",
        "from speed import main",
        "from scripts import speed as s",
        'load("speed")',
        'SCRIPTS / "speed.py"',
        'REPO / "scripts/speed.py"',
    ],
)
def test_a_test_that_loads_the_script_is_found(line: str) -> None:
    assert mutate_scripts.tests_for("speed", {"b": f"x = 1\n{line}\n", "a": line}) == ["a", "b"]


@pytest.mark.parametrize("line", ["import speedy", "# import speed", 'load("the speed")'])
def test_a_test_that_only_mentions_the_name_is_not(line: str) -> None:
    assert mutate_scripts.tests_for("speed", {"a": line}) == []


def test_every_script_is_mutated_once_with_its_own_tests(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GH_TOKEN", "the caller's own")
    monkeypatch.delenv("PYTHONUTF8", raising=False)  # else the inherited one would do
    poodle = _Poodle({})
    monkeypatch.setattr(mutate_scripts.subprocess, "run", poodle)
    assert [mutate_scripts.main([str(share), "4"]) for share in (1, 2, 3, 4)] == [0] * 4
    scripts = sorted(f"scripts/{path.name}" for path in (REPO / "scripts").glob("*.py"))
    assert sorted(name for name, _ in poodle.seen) == scripts
    out = capsys.readouterr().out
    for name, config in poodle.seen:
        command = config.split("command_line = ")[1].split()
        named = [word for word in command if word.startswith("tests/")]
        assert len(named) > 1 and all((REPO / test).is_file() for test in named)
        assert named.count("tests/test_script_entry_points.py") == 1
        assert not [test for test in named if f"--ignore={test}" in command]
        assert f"=== {name}, tested by {' '.join(named)}\n" in out
    config = dict(poodle.seen)["scripts/warm_test_cache.py"]
    assert "pytest -x -q tests/" in config
    assert "tests/test_warm_test_cache.py " in config
    assert "test_check_backlog.py" not in config
    for how in poodle.options:
        assert how["cwd"] == REPO
        assert how["check"] is False
        assert how["env"].get("PYTHONUTF8") == "1"
        assert how["env"].get("GH_TOKEN") == "no-github-access-in-a-mutation-trial"
        assert "PATH" in {name.upper() for name in how["env"]}
    assert "scripts scored. No score: []" in out


def test_each_share_mutates_its_own_scripts(monkeypatch: pytest.MonkeyPatch) -> None:
    poodle = _Poodle({})
    monkeypatch.setattr(mutate_scripts.subprocess, "run", poodle)
    mutate_scripts.main(["1", "4"])
    biggest = max((REPO / "scripts").glob("*.py"), key=lambda path: path.stat().st_size)
    assert poodle.seen[0][0] == f"scripts/{biggest.name}"


def test_a_script_without_a_score_fails_the_run_after_the_others(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    poodle = _Poodle({"scripts/speed.py": 3})
    monkeypatch.setattr(mutate_scripts.subprocess, "run", poodle)
    assert mutate_scripts.main(["1", "1"]) == 1
    count = len(list((REPO / "scripts").glob("*.py")))
    assert len(poodle.seen) == count
    out = capsys.readouterr().out
    assert f"{count - 1} of {count} scripts scored. No score: ['speed']" in out


def test_a_script_no_test_loads_has_no_score(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    poodle = _Poodle({})
    monkeypatch.setattr(mutate_scripts.subprocess, "run", poodle)
    assert mutate_scripts.mutate("speed", [], tmp_path) == 1
    assert poodle.seen == []
    assert capsys.readouterr().out == "speed: no test file loads it\n"


def test_a_script_only_ignored_tests_load_has_no_score(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    poodle = _Poodle({})
    monkeypatch.setattr(mutate_scripts.subprocess, "run", poodle)
    assert mutate_scripts.mutate("speed", ["tests/test_selftest_live.py"], tmp_path) == 1
    assert poodle.seen == []


def test_a_changed_test_command_stops_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "poodle.toml").write_text('command_line = "pytest -q"', encoding="utf-8")
    monkeypatch.setattr(mutate_scripts, "REPO", tmp_path)
    with pytest.raises(SystemExit, match="^poodle.toml must hold 'pytest -x -q ' exactly once$"):
        mutate_scripts.mutate("speed", ["tests/test_speed.py"], tmp_path)


def test_the_workflow_is_manual_read_only_and_runs_every_share() -> None:
    # PyYAML reads the bare key `on` as the boolean True.
    assert DOC[True] == {"workflow_dispatch": None}
    assert DOC["permissions"] == {"contents": "read"}
    assert "permissions" not in JOB
    shares = JOB["strategy"]["matrix"]["share"]
    assert shares == list(range(1, len(shares) + 1))
    assert JOB["strategy"]["fail-fast"] is False
    last = JOB["steps"][-1]
    assert last["env"]["SHARE"] == "${{ matrix.share }}"
    assert last["run"] == f'uv run python scripts/mutate_scripts.py "$SHARE" {len(shares)}'
    assert not any("continue-on-error" in step or "if" in step for step in JOB["steps"])


def test_the_workflow_uses_the_pins_mutation_yml_uses() -> None:
    sweep = yaml.safe_load((WORKFLOWS / "mutation.yml").read_text("utf-8"))
    trusted = {step.get("uses") for job in sweep["jobs"].values() for step in job["steps"]}
    assert {step["uses"] for step in JOB["steps"] if "uses" in step} <= trusted
