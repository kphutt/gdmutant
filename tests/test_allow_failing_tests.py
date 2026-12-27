"""``--allow-failing-tests`` (docs/decisions/0032): per-test verdicts against a red baseline.

Fake runners read made-up JUnit XML through the real parser, so no Godot is needed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from gdmutant import cli
from gdmutant.adapters.gdscript import ADAPTER
from gdmutant.adapters.gdscript.runner import GdUnit4Runner
from gdmutant.cli import main
from gdmutant.engine.coverage import CoverageAnalysis
from gdmutant.engine.journal import Journal, JournalRefused
from gdmutant.engine.loop import (
    BaselineFailed,
    MutantOutcome,
    MutationRun,
    SuiteTimeout,
    TimeBudget,
    Verdict,
    _run_baseline,
)
from gdmutant.engine.loop import run as _run
from gdmutant.engine.mutants import Mutant, Span
from gdmutant.engine.report import (
    all_survived_warning,
    console_summary,
    html_report,
    job_summary_markdown,
    stryker_report,
)
from gdmutant.engine.runner import ReportedSuite, SuiteOverMemory, SuiteResult, parse_junit_xml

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
    ],
)
def test_cli_refuses_the_flag_with_what_the_adr_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    base = ["run", str(path), "--project", str(tmp_path), "--runner", "gdunit4"]
    if extra[0] == "--runner":
        base = ["run", str(path), "--project", str(tmp_path)]
    assert main([*base, *extra, "--allow-failing-tests"]) == 2
    named = {
        "--runner": "--runner command (an exit code has no per-test names)",
        "--coverage-analysis": "--coverage-analysis other than off",
    }.get(extra[0], extra[0])
    said = f"error: --allow-failing-tests cannot be combined with {named}\n"
    assert said in capsys.readouterr().err.splitlines(keepends=True)


def test_the_config_key_turns_it_on_and_the_negative_flag_turns_it_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    monkeypatch.setattr(cli, "_CONFIG_FILENAME", str(tmp_path / ".gdmutant.toml"))
    (tmp_path / ".gdmutant.toml").write_text("allow-failing-tests = true\n", encoding="utf-8")
    base = ["run", str(path), "--project", str(tmp_path), "--runner", "gdunit4"]
    assert main(base) == 0
    assert main([*base, "--no-allow-failing-tests"]) == 1


@dataclass
class Sequenced:
    """Answers the unmutated suite with `baselines` in order (the last one again after that), and
    every mutant with `mutant`. An exception in `baselines` is raised."""

    target: str
    baselines: list[str | Exception]
    mutant: str = ""
    runs: int = 0

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        if Path(self.target).read_text(encoding="utf-8") != SRC:
            return parsed(self.mutant or str(self.baselines[0]))
        answer = self.baselines[min(self.runs, len(self.baselines) - 1)]
        self.runs += 1
        if isinstance(answer, Exception):
            raise answer
        return parsed(answer)


def sequenced(
    tmp_path: Path, *baselines: str | Exception, mutant: str = "", allow: bool = True
) -> tuple[Sequenced, MutationRun]:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    runner = Sequenced(str(path), list(baselines), mutant)
    result = _run(str(tmp_path), str(path), SRC, runner, ADAPTER, allow_failing_tests=allow)
    return runner, result


def names(result: MutationRun) -> list[str]:
    return [triple[2] for triple in result.known_failing]


GREEN = xml(("a", "pass"), ("b", "pass"))
B_FAILS = xml(("a", "pass"), ("b", "fail"))


@pytest.mark.parametrize("order", [(GREEN, B_FAILS), (B_FAILS, GREEN)])
def test_a_test_that_fails_in_either_run_is_left_out(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    # Only b fails on the mutants, so they survive: b proves nothing.
    runner, result = sequenced(tmp_path, *order, mutant=B_FAILS)
    assert runner.runs == 2
    assert names(result) == ["b"]
    assert {o.verdict for o in result.outcomes} == {Verdict.SURVIVED}


@pytest.mark.parametrize("second", [xml(("a", "pass")), xml(("a", "pass"), ("c", "skip"))])
@pytest.mark.parametrize("swap", [False, True])
def test_a_test_absent_or_skipped_in_one_run_is_in_neither_set(
    tmp_path: Path, second: str, swap: bool
) -> None:
    first = xml(("a", "pass"), ("c", "pass"), ("k", "fail"))
    second = second.replace("</testsuite>", '<testcase name="k"><failure/></testcase></testsuite>')
    order = (second, first) if swap else (first, second)
    # A mutant run without c is judged: were c baseline-passing, this would be an error.
    _, result = sequenced(tmp_path, *order, mutant=xml(("a", "pass"), ("k", "fail")))
    assert names(result) == ["k"]
    assert {o.verdict for o in result.outcomes} == {Verdict.SURVIVED}


def test_without_the_flag_the_unmutated_suite_runs_once(tmp_path: Path) -> None:
    runner, _ = sequenced(tmp_path, GREEN, B_FAILS, mutant=GREEN, allow=False)
    assert runner.runs == 1


def test_a_green_baseline_runs_twice_under_the_flag(tmp_path: Path) -> None:
    runner, result = sequenced(tmp_path, GREEN, mutant=B_FAILS)
    assert runner.runs == 2
    assert result.known_failing == ()
    assert {o.verdict for o in result.outcomes} == {Verdict.KILLED}


def test_a_second_run_that_skips_every_test_is_refused(tmp_path: Path) -> None:
    skipped = xml(("a", "skip"), ("b", "skip")).replace('skipped="0"', 'skipped="2"')
    with pytest.raises(
        BaselineFailed, match=r"every test .* was skipped.* one\. This was the second run\.$"
    ):
        sequenced(tmp_path, GREEN, skipped)


@pytest.mark.parametrize(
    ("second", "why"),
    [
        (SuiteTimeout("hung", 7.0), "ran past its 7s time limit"),
        (RuntimeError("boom"), "could not run the unmutated suite.*boom"),
        (xml(), "reported 0 tests"),
        (xml(("a", "pass"), ("a", "pass")).replace('failures="0"', 'failures="1"'), "cannot tell"),
        (xml(("a", "pass")).replace('failures="0"', 'failures="1"'), "no test in its report"),
        (xml(("a", "fail"), ("b", "fail")), "no test passed"),
    ],
)
def test_a_second_run_that_cannot_be_used_is_refused(
    tmp_path: Path, second: str | Exception, why: str
) -> None:
    with pytest.raises(BaselineFailed, match=why):
        sequenced(tmp_path, B_FAILS, second)


@pytest.mark.parametrize("error", [SuiteTimeout("hung", 7.0), RuntimeError("boom")])
def test_a_refusal_from_the_second_run_says_so(tmp_path: Path, error: Exception) -> None:
    with pytest.raises(BaselineFailed, match="second run"):
        sequenced(tmp_path, GREEN, error)


def test_the_time_budget_and_test_count_come_from_the_first_run(tmp_path: Path) -> None:
    first = parsed(xml(("a", "pass")))
    second = parsed(xml(("a", "pass"), ("b", "pass")))

    @dataclass
    class Twice:
        answers: list[SuiteResult]

        def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
            return self.answers.pop(0)

    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    measured = _run_baseline(
        str(tmp_path),
        (str(path),),
        Twice([replace(first, peak_memory=5), replace(second, peak_memory=9)]),
        None,
        ADAPTER,
        isolated=False,
        allow_failing=True,
    )
    assert measured.tests == 1
    assert measured.peak_memory == 9


@pytest.mark.parametrize(
    ("failing", "passing", "warned"), [(2, 1, True), (1, 1, False), (1, 2, False)]
)
def test_it_warns_only_when_more_than_half_are_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failing: int, passing: int, warned: bool
) -> None:
    cases = [(f"f{i}", "fail") for i in range(failing)] + [
        (f"p{i}", "pass") for i in range(passing)
    ]
    _, result = sequenced(tmp_path, xml(*cases, ("s", "skip")))
    said = f"using {passing} of {failing + passing} tests"
    assert (said in capsys.readouterr().err) is warned
    assert (said in console_summary(result)) is warned


def test_the_warning_for_many_files_is_in_their_one_summary(tmp_path: Path) -> None:
    _, result = sequenced(tmp_path, xml(("p", "pass"), ("f", "fail"), ("g", "fail")))
    both = cli.aggregate_runs({"a.gd": result, "b.gd": result}, CoverageAnalysis.OFF)
    assert "using 1 of 3 tests" in console_summary(both)


HINT = "To run anyway and leave the failing tests out, pass --allow-failing-tests.\n"


@pytest.mark.parametrize("runner", ["gdunit4", "gut"])
def test_a_refused_red_baseline_names_the_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runner: str,
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    monkeypatch.setattr(cli, "GutRunner", cli.GdUnit4Runner)
    other = tmp_path / "g.gd"
    other.write_text(SRC, encoding="utf-8")
    for sources in ([str(path)], [str(path), str(other)]):
        assert main(["run", *sources, "--project", str(tmp_path), "--runner", runner]) == 1
        assert HINT in capsys.readouterr().err.splitlines(keepends=True)


@pytest.mark.parametrize(
    "extra",
    [
        ["--runner", "command", "--command", "true"],
        ["--coverage-analysis", "all"],
        ["--shard", "1/2"],
    ],
)
def test_the_flag_is_not_named_where_it_would_be_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    _cli_runner(path, monkeypatch)
    monkeypatch.setattr(cli, "CommandRunner", lambda **kwargs: cli.GdUnit4Runner())
    base = ["run", str(path), "--project", str(tmp_path)]
    if extra[0] != "--runner":
        base += ["--runner", "gdunit4"]
    assert main([*base, *extra]) == 1
    err = capsys.readouterr().err
    assert "suite failed" in err
    assert HINT not in err


def test_a_baseline_that_is_not_red_names_no_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    monkeypatch.setattr(cli, "GdUnit4Runner", lambda **kwargs: ScriptedRunner(str(path), xml()))
    assert main(["run", str(path), "--project", str(tmp_path), "--runner", "gdunit4"]) == 1
    err = capsys.readouterr().err
    assert "0 tests" in err
    assert HINT not in err


def test_the_reports_list_the_left_out_tests(tmp_path: Path) -> None:
    _, result = sequenced(tmp_path, xml(("p", "pass"), ("z&lt;", "fail"), ("b", "fail")))
    report = stryker_report(result, "f.gd", SRC, "gdscript")
    where = ["res://test/a/SuiteA.gd", "SuiteA"]
    assert report["config"] == {"knownFailingTests": [[*where, "b"], [*where, "z<"]]}
    file = "res://test/a/SuiteA.gd :: SuiteA"
    section = (
        "<details><summary>Known failing tests (2): left out of every verdict</summary>"
        f"<ul><li>{file} :: b</li><li>{file} :: z&lt;</li></ul></details>"
    )
    page = html_report(report)
    assert f'  </div>\n  {section}\n  <div class="head" id="head">' in page


def test_a_green_baseline_adds_nothing_to_the_reports(tmp_path: Path) -> None:
    _, result = sequenced(tmp_path, GREEN)
    report = stryker_report(result, "f.gd", SRC, "gdscript")
    assert "config" not in report
    assert '  </div>\n  \n  <div class="head" id="head">' in html_report(report)


def resumed(tmp_path: Path, baseline: str, allow: bool = True) -> MutationRun:
    """One run with a journal at ``j.jsonl``, resuming it if it is there."""
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    journal = Journal.open(str(tmp_path / "j.jsonl"), str(tmp_path), {str(path): SRC}, {}, "1")
    try:
        runner = Sequenced(str(path), [baseline])
        return _run(
            str(tmp_path),
            str(path),
            SRC,
            runner,
            ADAPTER,
            journal=journal,
            allow_failing_tests=allow,
        )
    finally:
        journal.close()


def journal_lines(tmp_path: Path) -> list[str]:
    return (tmp_path / "j.jsonl").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("baseline", "failing", "passing"), [(B_FAILS, ["b"], ["a"]), (GREEN, [], [])]
)
def test_the_journal_holds_the_baseline_tests_and_resumes(
    tmp_path: Path, baseline: str, failing: list[str], passing: list[str]
) -> None:
    first = resumed(tmp_path, baseline)
    line = json.loads(journal_lines(tmp_path)[1])["baseline-tests"]
    assert [test[2] for test in line["failing"]] == failing
    assert [test[2] for test in line["passing"]] == passing
    written = journal_lines(tmp_path)
    again = resumed(tmp_path, baseline)
    assert [o.verdict for o in again.outcomes] == [o.verdict for o in first.outcomes]
    assert journal_lines(tmp_path) == written


@pytest.mark.parametrize("second", [GREEN, B_FAILS.replace('name="a"', 'name="other"')])
def test_a_resume_with_other_baseline_tests_is_refused(tmp_path: Path, second: str) -> None:
    resumed(tmp_path, B_FAILS)
    with pytest.raises(JournalRefused, match="other tests failed or passed"):
        resumed(tmp_path, second)


@pytest.mark.parametrize(
    ("keep", "why"),
    [
        (lambda lines: [lines[0], *lines[2:]], "no baseline-tests line"),
        (lambda lines: [*lines, lines[1]], "more than one baseline-tests line"),
    ],
)
def test_a_journal_without_exactly_one_baseline_line_is_refused(
    tmp_path: Path, keep: Callable[[list[str]], list[str]], why: str
) -> None:
    resumed(tmp_path, B_FAILS)
    lines = keep(journal_lines(tmp_path))
    (tmp_path / "j.jsonl").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    with pytest.raises(JournalRefused, match=why):
        resumed(tmp_path, B_FAILS)


def test_without_the_flag_the_journal_has_no_baseline_line(tmp_path: Path) -> None:
    resumed(tmp_path, GREEN, allow=False)
    assert not any("baseline-tests" in line for line in journal_lines(tmp_path))


def test_cli_resumes_a_run_under_the_flag_over_two_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path, other = tmp_path / "f.gd", tmp_path / "g.gd"
    path.write_text(SRC, encoding="utf-8")
    other.write_text(SRC, encoding="utf-8")
    monkeypatch.setattr(cli, "_godot_version", lambda godot, project: "4.7")
    _cli_runner(path, monkeypatch)
    args = ["run", str(path), str(other), "--project", str(tmp_path), "--runner", "gdunit4"]
    args += ["--allow-failing-tests", "--resume", str(tmp_path / "j.jsonl")]
    assert main(args) == 0
    assert main(args) == 0
    assert "Resuming" in capsys.readouterr().err
    assert sum("baseline-tests" in line for line in journal_lines(tmp_path)) == 1
    changed = Sequenced(str(path), [GREEN])
    monkeypatch.setattr(cli, "GdUnit4Runner", lambda **kwargs: changed)
    assert main(args) == 2


def one_run(name: str = "t_pass", child: str = "") -> str:
    return (
        '<testsuites><testsuite name="SuiteA" package="res://test/a" tests="2" failures="1">'
        f'<testcase name="{name}">{child}</testcase>'
        '<testcase name="t_known"><failure/></testcase></testsuite></testsuites>'
    )


@pytest.mark.parametrize("child", ["<error/>", "<failure/><skipped/>"])
def test_an_error_or_a_failure_marked_skipped_is_failing(tmp_path: Path, child: str) -> None:
    got = verdicts(tmp_path, {GREATER_EQUAL: one_run(child=child)})
    assert got[">="] is Verdict.KILLED


def test_a_mutant_report_with_two_tests_of_one_name_is_an_error(tmp_path: Path) -> None:
    got = verdicts(tmp_path, {GREATER_EQUAL: one_run("t_known")})
    assert got[">="] is Verdict.ERROR


def test_a_test_with_no_name_cannot_be_told_apart(tmp_path: Path) -> None:
    with pytest.raises(BaselineFailed, match="cannot tell its tests apart"):
        verdicts(tmp_path, {}, xml(("", "pass"), ("t_known", "fail")))


def test_a_config_value_that_is_not_true_or_false_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_CONFIG_FILENAME", str(tmp_path / ".gdmutant.toml"))
    (tmp_path / ".gdmutant.toml").write_text('allow-failing-tests = "yes"\n', encoding="utf-8")
    assert main(["run", "f.gd"]) == 2
    where = tmp_path / ".gdmutant.toml"
    said = f"error: {where}: 'allow-failing-tests' must be true or false\n"
    assert capsys.readouterr().err == said


def test_a_second_unmutated_run_with_no_tests_is_refused(tmp_path: Path) -> None:
    with pytest.raises(BaselineFailed, match="second run"):
        sequenced(tmp_path, GREEN, xml())


def test_a_repeated_test_in_a_mutant_report_is_an_error_though_every_passer_passed(
    tmp_path: Path,
) -> None:
    repeated = xml(("t_pass", "pass"), ("t_known", "fail"), ("t_known", "fail"))
    got = verdicts(tmp_path, {GREATER_EQUAL: repeated}, one_run())
    assert got[">="] is Verdict.ERROR


def _left_out(count: int) -> MutationRun:
    survivor = Mutant("f.gd", Span(1, 1, 1, 2), "x", "a", "b")
    tests = tuple(("res://a.gd", "A", f"t{i:02}") for i in range(count))
    outcomes = (MutantOutcome(survivor, Verdict.SURVIVED),) * 2
    return MutationRun(outcomes, known_failing=tests, known_passing=100)


def test_the_summary_names_ten_left_out_tests_and_counts_the_rest() -> None:
    ten, twelve = console_summary(_left_out(10)), console_summary(_left_out(12))
    assert ten.count("  res://a.gd :: A :: t") == twelve.count("  res://a.gd :: A :: t") == 10
    assert "more. A --json" not in ten
    assert ":: t09\n  and 2 more. A --json or --html report lists them all.\n\n" in twelve
    assert "They might catch some of the survivors." in ten


def test_an_all_survived_run_blames_the_left_out_tests() -> None:
    warning = all_survived_warning(_left_out(3))
    assert warning is not None
    assert "all 2 evaluated mutants survived, and 3 failing tests were left out" in warning
    assert "check f.gd" in warning
    assert "--tests" not in warning
    assert "and 1 failing test was left out. It may be the one that checks" in str(
        all_survived_warning(_left_out(1))
    )


def test_a_run_names_the_left_out_tests_before_any_mutant(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sequenced(tmp_path, xml(("p", "pass"), ("b", "fail"), ("a", "fail")))
    where = "res://test/a/SuiteA.gd :: SuiteA"
    assert (
        f"left out, because they already fail (2): {where} :: a, {where} :: b.\n"
        in capsys.readouterr().err
    )


def errors(tmp_path: Path, on_mutant: str, baseline: str = BASELINE) -> str | None:
    """Why the ``>=`` mutant's run failed, for a runner that answers it with `on_mutant`."""
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    runner = ScriptedRunner(str(path), baseline, {GREATER_EQUAL: on_mutant})
    result = _run(str(tmp_path), str(path), SRC, runner, ADAPTER, allow_failing_tests=True)
    return next(o.error for o in result.outcomes if o.mutant.replacement == GREATER_EQUAL)


T_PASS = "res://test/a/SuiteA.gd :: SuiteA :: t_pass"


@pytest.mark.parametrize(
    ("on_mutant", "why"),
    [
        (xml(("t_pass", "fail"), ("t_known", "fail")), None),
        (BASELINE, None),
        (one_run("t_known"), "the report cannot be read per test"),
        (
            xml(("t_known", "fail")),
            f"a test that passed in the baseline is missing or skipped: {T_PASS}",
        ),
        ("timeout", "timed out, and a known-failing test may be the one that hung"),
        (
            xml(("t_pass", "pass"), ("t_known", "fail"), ("z", "fail"), ("new", "fail")),
            "a failing test neither passed nor failed in the baseline: "
            "res://test/a/SuiteA.gd :: SuiteA :: new",
        ),
        (xml(("t_pass", "pass"), ("t_known", "fail"), ("new", "pass"), ("n", "skip")), None),
        (xml(("t_pass", "fail"), ("t_known", "fail"), ("new", "fail")), None),
    ],
)
def test_each_verdict_gives_its_reason(tmp_path: Path, on_mutant: str, why: str | None) -> None:
    assert errors(tmp_path, on_mutant) == why


def test_a_stop_for_memory_names_the_known_failing_tests_only_when_there_are_some(
    tmp_path: Path,
) -> None:
    alone = errors(tmp_path, "memory", xml(("t_pass", "pass")))
    assert alone is not None and "of memory" in alone
    doubt = " A known-failing test may be the one that used it."
    assert errors(tmp_path, "memory") == alone + doubt


def test_a_hang_with_a_green_baseline_gives_no_reason(tmp_path: Path) -> None:
    assert errors(tmp_path, "timeout", xml(("t_pass", "pass"))) is None


RED = "the unmutated test suite for {project!r} failed, "


@pytest.mark.parametrize(
    ("report", "message"),
    [
        (
            xml(("a", "pass"), ("a", "fail")),
            RED + "and --allow-failing-tests cannot tell its tests apart: its report has a test "
            "with no file, suite or name, or two tests with the same file, suite and name.",
        ),
        (
            xml(("a", "pass")).replace('failures="0"', 'failures="1"'),
            RED + "but no test in its report failed, so --allow-failing-tests cannot name what "
            "to leave out.",
        ),
        (
            xml(("a", "fail")),
            "in the unmutated test suite for {project!r} no test passed, so nothing could catch "
            "a mutant even with --allow-failing-tests.",
        ),
    ],
)
def test_a_refusal_says_exactly_why(tmp_path: Path, report: str, message: str) -> None:
    with pytest.raises(BaselineFailed) as refused:
        verdicts(tmp_path, {}, report)
    assert str(refused.value) == message.format(project=str(tmp_path))


def test_a_red_first_run_and_an_empty_second_are_refused_in_so_many_words(tmp_path: Path) -> None:
    with pytest.raises(BaselineFailed) as refused:
        sequenced(tmp_path, B_FAILS, xml())
    assert str(refused.value) == (
        RED.format(project=str(tmp_path)) + "and one of its two runs reported 0 tests."
    )


@pytest.mark.parametrize(
    ("baselines", "end"),
    [
        ((GREEN, xml()), "runs on its own. This was the second run."),
        ((xml(), GREEN), "runs on its own."),
        ((GREEN, RuntimeError("x")), "x This was the second run that --allow-failing-tests makes."),
    ],
)
def test_a_refusal_names_the_second_run_only_when_it_was_the_one(
    tmp_path: Path, baselines: tuple[str | Exception, ...], end: str
) -> None:
    with pytest.raises(BaselineFailed) as refused:
        sequenced(tmp_path, *baselines)
    assert str(refused.value).endswith(end)


def test_the_second_unmutated_run_is_announced(tmp_path: Path) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    said: list[str] = []
    runner = Sequenced(str(path), [GREEN])
    _run(
        str(tmp_path),
        str(path),
        SRC,
        runner,
        ADAPTER,
        progress=said.append,
        allow_failing_tests=True,
    )
    first = said.index("running the unmutated (baseline) suite ...")
    assert said[first + 1] == "running the unmutated (baseline) suite a second time ..."


def test_nothing_is_printed_where_there_is_nothing_to_warn_about(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sequenced(tmp_path, B_FAILS)
    where = "res://test/a/SuiteA.gd :: SuiteA :: b"
    assert capsys.readouterr().err == f"left out, because they already fail (1): {where}.\n"


@pytest.mark.parametrize("many", [False, True])
def test_the_flag_is_offered_only_when_the_caller_asks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], many: bool
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    runner = ScriptedRunner(str(path), BASELINE)
    if many:
        assert cli.run_mutation_paths([str(path)], str(tmp_path), runner) == 1
    else:
        assert cli.run_mutation(str(path), str(tmp_path), runner) == 1
    err = capsys.readouterr().err
    assert "suite failed" in err
    assert HINT not in err


def test_the_help_says_what_the_two_flags_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COLUMNS", "400")
    with pytest.raises(SystemExit):
        main(["run", "--help"])
    shown = " ".join(capsys.readouterr().out.split())
    assert (
        " --allow-failing-tests run even when the unmutated suite has failing tests. It runs that "
        "suite twice, and a mutant counts as caught only when a test that passed both times now "
        "fails; the failing tests are left out and listed (gdunit4 and gut only; default: refuse) "
        "--no-allow-failing-tests refuse a red unmutated suite, even if .gdmutant.toml sets "
        "allow-failing-tests --trust-config "
    ) in shown


def test_the_summary_opens_with_the_left_out_tests_then_the_survivors() -> None:
    run = replace(_left_out(2), known_passing=1)
    assert console_summary(run).startswith(
        "Known failing tests (2): These failed before any mutation and were left out of every "
        "verdict. They might catch some of the survivors.\n\n"
        "  res://a.gd :: A :: t00\n  res://a.gd :: A :: t01\n\n"
        "warning: more than half of the tests are left out because they failed: using 1 of 3 "
        "tests.\n\nSurvivors (2):\n"
    )


def test_the_summary_counts_a_single_test_past_the_tenth() -> None:
    assert "\n  and 1 more. A --json or --html report lists them all.\n" in console_summary(
        _left_out(11)
    )


def test_a_run_with_no_left_out_tests_counts_no_passing_ones(tmp_path: Path) -> None:
    _, result = sequenced(tmp_path, GREEN)
    assert result.known_passing == 0
    assert cli.aggregate_runs({}, CoverageAnalysis.OFF).known_passing == 0


@pytest.mark.parametrize(
    ("count", "blamed"),
    [
        (1, "1 failing test was left out. It may be the one that checks f.gd. Fix it"),
        (3, "3 failing tests were left out. They may be the ones that check f.gd. Fix them"),
    ],
)
def test_the_all_survived_warning_word_for_word(count: int, blamed: str) -> None:
    assert all_survived_warning(_left_out(count)) == (
        f"warning: all 2 evaluated mutants survived, and {blamed}, or pick a script that your "
        "passing tests cover. The mutation score and exit code are unchanged."
    )


def test_the_parser_records_each_case_and_leaves_them_out_of_equality() -> None:
    result = parsed(xml(("a", "pass"), ("b", "fail"), ("c", "skip")))
    where = ("res://test/a/SuiteA.gd", "SuiteA")
    assert result.cases == (
        ((*where, "a"), "passed"),
        ((*where, "b"), "failed"),
        ((*where, "c"), "skipped"),
    )
    assert replace(result, cases=()) == result
    assert SuiteResult(tests=1, failures=0, errors=0, skipped=0).cases == ()


def test_the_parser_asks_the_runner_for_each_tests_name() -> None:
    result = parse_junit_xml(xml(("a", "pass"), ("b", "fail")), test_of=str.upper)
    assert [triple[2] for triple, _ in result.cases] == ["A", "B"]


def test_a_test_with_no_name_at_all_cannot_be_told_apart() -> None:
    nameless = parsed(xml(("a", "pass")).replace('testcase name="a"', "testcase"))
    assert [case[0][2] for case in nameless.cases] == [""]
    assert nameless.cases_unreadable


def hooked(count: int, *cases: tuple[str, str]) -> str:
    """A report whose suite counts `count` failures that no test case shows, as a hook's are."""
    named = sum(1 for _, outcome in cases if outcome == "fail")
    return xml(*cases).replace(f'failures="{named}"', f'failures="{named + count}"')


SAME = (("t_pass", "pass"), ("t_known", "fail"))
HOOK = (
    "not the same number of failures that name no test as in the baseline, maybe from a hook such "
    "as after_all(): res://test/a/SuiteA.gd :: SuiteA"
)


@pytest.mark.parametrize(
    ("baseline", "on_mutant", "verdict", "why"),
    [
        (0, hooked(1, *SAME), Verdict.ERROR, HOOK),
        (1, hooked(2, *SAME), Verdict.ERROR, HOOK),
        # An old test that now passes hides two, and the hook adds one.
        (2, hooked(1, ("t_pass", "pass"), ("t_known", "pass")), Verdict.ERROR, HOOK),
        (1, hooked(1, *SAME), Verdict.SURVIVED, None),
        (1, hooked(0, *SAME), Verdict.SURVIVED, None),
        (0, hooked(1, ("t_pass", "fail"), ("t_known", "fail")), Verdict.KILLED, None),
    ],
)
def test_a_failure_no_test_shows_is_an_error_only_when_it_is_new(
    tmp_path: Path, baseline: int, on_mutant: str, verdict: Verdict, why: str | None
) -> None:
    before = hooked(baseline, *SAME)
    assert verdicts(tmp_path, {GREATER_EQUAL: on_mutant}, before)[GREATER_EQUAL] is verdict
    assert errors(tmp_path, on_mutant, before) == why


@pytest.mark.parametrize("counts", [(0, 1), (1, 0)])
def test_the_larger_count_of_the_two_unmutated_runs_is_the_one_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], counts: tuple[int, int]
) -> None:
    first, second = (hooked(count, *SAME) for count in counts)
    _, result = sequenced(tmp_path, first, second, hooked(1, *SAME))
    assert {o.verdict for o in result.outcomes} == {Verdict.SURVIVED}
    assert (
        "these also report failures that name no test, maybe from a hook such as after_all(), and "
        "those are left out too: res://test/a/SuiteA.gd :: SuiteA.\n"
    ) in capsys.readouterr().err


def test_a_baseline_whose_tests_show_every_failure_mentions_no_hook(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sequenced(tmp_path, BASELINE)
    assert "name no test" not in capsys.readouterr().err


def test_the_parser_counts_the_failures_no_test_case_shows() -> None:
    def suite(name: str, counts: str, *children: str) -> str:
        body = "".join(f'<testcase name="t{i}">{c}</testcase>' for i, c in enumerate(children))
        return f'<testsuite name="{name}" package="p" {counts}>{body}</testsuite>'

    result = parsed(
        "<testsuites>"
        + suite("Both", 'failures="3" errors="2"', "<failure/><failure/><error/>")
        + suite("Shown", 'failures="1" errors="1"', "<failure/>", "<error/>")
        + suite("Fewer", 'failures="0"', "<failure/>")
        + suite("Both", 'failures="1"')
        + "</testsuites>"
    )
    assert [one.unnamed for one in result.suites] == [2, 0, 0, 1]
    assert result.unnamed == {("p/Both.gd", "Both"): 3}


def test_a_suite_reports_no_unnamed_failures_unless_told_and_equality_ignores_them() -> None:
    suite = ReportedSuite(name="A", tests=1, failures=0, errors=0)
    assert suite.unnamed == 0
    assert replace(suite, unnamed=2) == suite


def test_a_resume_with_other_failures_that_name_no_test_is_refused(tmp_path: Path) -> None:
    resumed(tmp_path, hooked(2, *SAME))
    line = json.loads(journal_lines(tmp_path)[1])["baseline-tests"]
    assert line["unnamed"] == [["res://test/a/SuiteA.gd", "SuiteA", 2]]
    resumed(tmp_path, hooked(2, *SAME))
    with pytest.raises(JournalRefused, match="other tests failed or passed"):
        resumed(tmp_path, BASELINE)


def test_a_confirmed_hang_is_not_counted_as_a_run_that_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(TimeBudget, "confirmation", lambda self, files: 5.0)
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    runner = ScriptedRunner(str(path), BASELINE, {GREATER_EQUAL: "timeout"})
    result = _run(str(tmp_path), str(path), SRC, runner, ADAPTER, allow_failing_tests=True)
    assert result.errors == 1
    assert result.reprieved == 0
    assert "reprieved" not in console_summary(result)


def test_the_job_summary_lists_the_left_out_tests() -> None:
    why = (
        "These failed before any mutation and were left out of every verdict. They might catch "
        "some of the survivors."
    )
    two = job_summary_markdown(replace(_left_out(2), known_passing=1))
    assert (
        f"\n\n### Known failing tests (2)\n\n{why}\n\n- `res://a.gd :: A :: t00`\n"
        "- `res://a.gd :: A :: t01`\n\nwarning: more than half of the tests are left out because "
        "they failed: using 1 of 3 tests.\n\n### Surviving mutants (2)\n"
    ) in two
    ten, eleven = job_summary_markdown(_left_out(10)), job_summary_markdown(_left_out(11))
    assert ten.count("- `res://a.gd") == eleven.count("- `res://a.gd") == 10
    assert ":: t09`\n\n### Surviving" in ten
    assert (
        ":: t09`\n\nAnd 1 more. A --json or --html report lists them all.\n\n### Surviving"
    ) in eleven
    assert "Known failing" not in job_summary_markdown(_left_out(0))


def test_no_summary_points_at_a_setting_this_option_refuses() -> None:
    for summary in (console_summary, job_summary_markdown):
        assert "--coverage-analysis" in summary(_left_out(0))
        assert "--coverage-analysis" not in summary(_left_out(1))


@pytest.mark.parametrize(
    ("left_out", "said"),
    [(0, "every test still passed"), (1, "no test that passed before now fails")],
)
def test_a_survivor_never_claims_that_a_left_out_test_passed(
    tmp_path: Path, left_out: int, said: str
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    survivor = Mutant(str(path), Span(2, 11, 2, 12), "comparison", ">", ">=")
    run = replace(_left_out(left_out), outcomes=(MutantOutcome(survivor, Verdict.SURVIVED),))
    assert f"^  changed  >  to  >=: {said}\n" in console_summary(run)
    assert f"Changed `>` to `>=`: {said}.\n" in job_summary_markdown(run)


def test_a_dry_run_says_it_ignores_the_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    assert main(["run", str(path), "--dry-run", "--allow-failing-tests"]) == 0
    assert "so --allow-failing-tests is ignored" in capsys.readouterr().err
    assert main(["run", str(path), "--dry-run"]) == 0
    assert "ignored" not in capsys.readouterr().err


def test_a_journal_opened_once_holds_the_baseline_line_once(tmp_path: Path) -> None:
    path = tmp_path / "f.gd"
    path.write_text(SRC, encoding="utf-8")
    journal = Journal.open(str(tmp_path / "j.jsonl"), str(tmp_path), {str(path): SRC}, {}, "1")
    failing, passing = [("f", "S", "b")], [("f", "S", "a")]
    try:
        for _ in range(2):
            journal.match_baseline_tests(failing, passing, {})
    finally:
        journal.close()
    assert sum("baseline-tests" in line for line in journal_lines(tmp_path)) == 1
