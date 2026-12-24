"""``--allow-failing-tests`` (docs/decisions/0032): per-test verdicts against a red baseline.

Fake runners read made-up JUnit XML through the real parser, so no Godot is needed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from gdmutant import cli
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.adapters.gdscript.runner import GdUnit4Runner
from gdmutant.cli import main
from gdmutant.engine.loop import BaselineFailed, SuiteTimeout, TimeBudget, Verdict
from gdmutant.engine.loop import run as _run
from gdmutant.engine.runner import SuiteOverMemory, SuiteResult, parse_junit_xml

SRC = "func f(a, b) -> bool:\n\treturn a > b and a < b\n"
# The three mutants of SRC, told apart by what their source holds.
GREATER_EQUAL, OR, LESS_EQUAL = ">=", " or ", "<="


def xml(*cases: tuple[str, str], suite: str = "SuiteA") -> str:
    """A GdUnit4-shaped report: each case is (name, "pass" | "fail" | "skip")."""
    body = ""
    for name, outcome in cases:
        child = {"pass": "", "fail": "<failure/>", "skip": "<skipped/>"}[outcome]
        body += f'<testcase name="{name}" classname="x">{child}</testcase>'
    failures = sum(1 for _, o in cases if o == "fail")
    return (
        f'<testsuites><testsuite name="{suite}" package="res://test/a" tests="{len(cases)}" '
        f'failures="{failures}" errors="0" skipped="0">{body}</testsuite></testsuites>'
    )


def parsed(text: str) -> SuiteResult:
    return parse_junit_xml(text, file_of=lambda name, package: f"{package}/{name}.gd")


@dataclass
class ScriptedRunner:
    """Answers with `baseline` for the unmutated file and `by_mutant[marker]` for a mutant whose
    source holds `marker`. A value of ``"timeout"`` hangs the run, and ``"memory"`` has it
    stopped for its memory."""

    target: str
    baseline: str
    by_mutant: dict[str, str] = field(default_factory=dict)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        text = Path(self.target).read_text(encoding="utf-8")
        for marker, report in self.by_mutant.items():
            if marker in text:
                if report == "timeout":
                    raise SuiteTimeout("hung", 1.0)
                if report == "memory":
                    raise SuiteOverMemory(2 << 30, 1 << 30, 1.0)
                return parsed(report)
        return parsed(self.baseline)


BASELINE = xml(("t_pass", "pass"), ("t_known", "fail"))


def verdicts(tmp_path: Path, runner_kwargs: dict[str, str], baseline: str = BASELINE) -> dict:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    runner = ScriptedRunner(str(path), baseline, runner_kwargs)
    result = _run(str(tmp_path), str(path), SRC, runner, ADAPTER, allow_failing_tests=True)
    return {m.mutant.replacement: m.verdict for m in result.outcomes}


def test_a_baseline_passing_test_failing_is_a_kill(tmp_path: Path) -> None:
    got = verdicts(tmp_path, {GREATER_EQUAL: xml(("t_pass", "fail"), ("t_known", "fail"))})
    assert got[">="] is Verdict.KILLED


def test_only_a_known_failing_test_failing_is_a_survivor(tmp_path: Path) -> None:
    got = verdicts(tmp_path, {})
    assert set(got.values()) == {Verdict.SURVIVED}


def test_a_known_failing_test_that_now_passes_changes_nothing(tmp_path: Path) -> None:
    got = verdicts(tmp_path, {GREATER_EQUAL: xml(("t_pass", "pass"), ("t_known", "pass"))})
    assert got[">="] is Verdict.SURVIVED


@pytest.mark.parametrize("second", [None, "skip"])
def test_a_baseline_passing_test_missing_or_skipped_is_an_error(
    tmp_path: Path, second: str | None
) -> None:
    cases = [("t_known", "fail")] + ([("t_pass", second)] if second else [])
    got = verdicts(tmp_path, {GREATER_EQUAL: xml(*cases)})
    assert got[">="] is Verdict.ERROR


def test_a_timeout_is_an_error_while_known_failing_tests_exist(tmp_path: Path) -> None:
    got = verdicts(tmp_path, {GREATER_EQUAL: "timeout"})
    assert got[">="] is Verdict.ERROR


@pytest.mark.parametrize(
    ("baseline", "verdict"),
    [(BASELINE, Verdict.ERROR), (xml(("t_pass", "pass")), Verdict.TIMEOUT)],
)
def test_a_stop_for_memory_is_caught_only_with_no_known_failing_test(
    tmp_path: Path, baseline: str, verdict: Verdict
) -> None:
    got = verdicts(tmp_path, {GREATER_EQUAL: "memory"}, baseline)
    assert got[">="] is verdict


def test_a_hang_that_is_stopped_for_memory_on_its_second_run_keeps_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A runner this fast earns no second run on its own.
    monkeypatch.setattr(TimeBudget, "confirmation", lambda self, files: 5.0)
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")

    @dataclass
    class HangThenMemory:
        hung: bool = False

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            if GREATER_EQUAL in path.read_text(encoding="utf-8"):
                self.hung, first = True, not self.hung
                if first:
                    raise SuiteTimeout("hung", 1.0)
                raise SuiteOverMemory(2 << 30, 1 << 30, 1.0)
            return parsed(xml(("t_pass", "pass")))

    result = _run(str(tmp_path), str(path), SRC, HangThenMemory(), ADAPTER)
    stopped = next(o for o in result.outcomes if o.mutant.replacement == GREATER_EQUAL)
    assert stopped.verdict is Verdict.TIMEOUT
    assert stopped.error is not None and "of memory" in stopped.error


def test_a_green_baseline_keeps_todays_rules(tmp_path: Path) -> None:
    green = xml(("t_pass", "pass"))
    got = verdicts(tmp_path, {GREATER_EQUAL: "timeout", OR: xml(("t_pass", "fail"))}, green)
    assert got[">="] is Verdict.TIMEOUT
    assert got["or"] is Verdict.KILLED


def test_without_the_flag_a_red_baseline_is_still_refused(tmp_path: Path) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    runner = ScriptedRunner(str(path), BASELINE)
    with pytest.raises(BaselineFailed, match="unmutated test suite failed"):
        _run(str(tmp_path), str(path), SRC, runner, ADAPTER)


@pytest.mark.parametrize(
    ("report", "why"),
    [
        (xml(("a", "pass"), ("a", "fail")), "cannot tell its tests apart"),
        (xml(("a", "pass"), ("b", "skip")).replace('failures="0"', 'failures="1"'), "no test"),
        (xml(("a", "fail"), ("b", "skip")), "no test passed"),
    ],
)
def test_a_red_baseline_that_cannot_be_split_is_refused(
    tmp_path: Path, report: str, why: str
) -> None:
    with pytest.raises(BaselineFailed, match=why):
        verdicts(tmp_path, {}, report)


def test_gdunit4_continues_past_a_failure_only_when_asked() -> None:
    off = GdUnit4Runner().command("p")
    on = GdUnit4Runner(keep_going=True).command("p")
    assert "-c" not in off
    assert "-c" in on


def _cli_runner(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = ScriptedRunner(str(path), BASELINE, {GREATER_EQUAL: xml(("t_pass", "fail"))})
    monkeypatch.setattr(cli, "GdUnit4Runner", lambda **kwargs: runner)


def test_cli_with_the_flag_prints_the_known_failing_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    args = ["run", str(path), "--project", str(tmp_path), "--runner", "gdunit4"]
    assert main([*args, "--allow-failing-tests"]) == 0
    out = capsys.readouterr().out
    assert "Known failing tests (1)" in out
    assert "  res://test/a/SuiteA.gd :: SuiteA :: t_known" in out
    assert "killed:   1" in out


def test_cli_without_the_flag_refuses_a_red_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    rc = main(["run", str(path), "--project", str(tmp_path), "--runner", "gdunit4"])
    assert rc == 1
    assert "Known failing" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "extra",
    [
        ["--runner", "command", "--command", "true"],
        ["--coverage-analysis", "all"],
        ["--shard", "1/2"],
        ["--save-baseline", "b.json"],
        ["--load-baseline", "b.json"],
        ["--resume", "j.json"],
    ],
)
def test_cli_refuses_the_flag_with_what_the_adr_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    base = ["run", str(path), "--project", str(tmp_path), "--runner", "gdunit4"]
    if extra[0] == "--runner":
        base = ["run", str(path), "--project", str(tmp_path)]
    assert main([*base, *extra, "--allow-failing-tests"]) == 2


def test_the_config_key_turns_it_on_and_the_negative_flag_turns_it_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".gdmutant.toml").write_text("allow-failing-tests = true\n", encoding="utf-8")
    base = ["run", str(path), "--project", str(tmp_path), "--runner", "gdunit4"]
    assert main(base) == 0
    assert main([*base, "--no-allow-failing-tests"]) == 1
