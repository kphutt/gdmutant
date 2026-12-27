"""Tests for the GdUnit4 runner (subprocess mocked — no real Godot)."""

import subprocess
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import bounded_output, patch_run

import gdmutant.adapters.gdscript.runner as runner_mod
import gdmutant.engine.runner as engine_runner
from gdmutant.adapters.gdscript.runner import GdUnit4Runner
from gdmutant.engine.runner import (
    BoundedOutput,
    CompileFailed,
    LineReaders,
    Runner,
    SuiteTimeout,
    with_filename,
)


def _report(tmp_path: Path) -> Path:
    path = tmp_path / "reports" / "report_1" / "results.xml"
    path.parent.mkdir(parents=True)
    return path


def _writes(report: Path, xml: str, stderr: str = "") -> Callable[..., subprocess.CompletedProcess]:
    """A fake `subprocess.run` that writes `xml` as this invocation's report (the `--import` warm-up
    writes nothing, as the real one doesn't) and returns a real `CompletedProcess` — the runner
    reads its captured output when a guard fires, so a stand-in that returns anything else hides
    the very branch these tests exercise."""

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text(xml, encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", stderr)

    return fake_run


def test_command_construction(tmp_path: Path) -> None:
    # command() resolves --path deliberately (see runner.py), so a hardcoded POSIX literal cannot
    # survive it on Windows: "/proj" resolves to "C:\proj" there. tmp_path is already absolute and
    # platform-native, so the flag list and its order stay pinned exactly while the path itself
    # stops being an assertion about which OS the suite happens to run on.
    proj = tmp_path / "proj"
    proj.mkdir()
    cmd = GdUnit4Runner(test_path="res://test", godot="godot4").command(str(proj))
    assert cmd == [
        "godot4",
        "--headless",
        "--path",
        str(proj),
        "-s",
        "res://addons/gdUnit4/bin/GdUnitCmdTool.gd",
        "-a",
        "res://test",
        "-rc",
        "1",  # report-count=1: overwrite one report dir (don't increment) — see runner.py
        "--ignoreHeadlessMode",  # modern GdUnit4 refuses --headless without it (verified live)
    ]


def test_command_resolves_a_relative_project_dir_to_absolute() -> None:
    # run() sets cwd=project_dir, so a relative --path would be applied twice (Godot would look for
    # 'corpus/corpus' and abort). The --path arg must be absolute so it is cwd-independent.
    cmd = GdUnit4Runner().command("corpus")
    path_arg = cmd[cmd.index("--path") + 1]
    assert Path(path_arg).is_absolute()
    assert Path(path_arg) == Path("corpus").resolve()


def test_run_parses_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = _report(tmp_path)
    xml = '<testsuite tests="4" failures="1" errors="0"/>'
    # The mock stands in for Godot writing the report this invocation.
    patch_run(monkeypatch, runner_mod, lambda *a, **k: report.write_text(xml))

    result = GdUnit4Runner().run(str(tmp_path))

    assert (result.tests, result.failures) == (4, 1)
    assert result.failed is True


def test_run_invokes_subprocess_with_the_constructed_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The subprocess seam is the tool's only bridge to real Godot. Assert run() actually USES the
    # constructed command, runs in the project dir, honors the timeout, and passes check=False
    # (GdUnit4 exits non-zero on test failures — the report decides, not the exit code). Without
    # this, a run() that shelled out to the wrong command would pass every other test.
    report = _report(tmp_path)
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def capture(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))
        report.write_text('<testsuite tests="1" failures="0"/>', encoding="utf-8")

    patch_run(monkeypatch, runner_mod, capture)
    runner = GdUnit4Runner(test_path="res://t", godot="godot4", timeout=42.0)
    runner.run(str(tmp_path))

    # run() also issues a one-time --import warm-up; assert against the *suite* call specifically.
    suite_calls = [(a, k) for (a, k) in calls if "--import" not in a[0]]
    (args, kwargs) = suite_calls[0]
    assert args[0] == runner.command(str(tmp_path))
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["timeout"] == 42.0
    assert set(kwargs) == {"cwd", "timeout"}  # through `run_bounded`, so output is bounded


def test_run_reflects_latest_report_on_repeated_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The engine calls run() many times against the same project; each run must reflect its OWN
    # result — never a stale earlier one.
    report = _report(tmp_path)
    outcomes = iter(
        [
            '<testsuite tests="3" failures="0" errors="0"/>',  # baseline: passes
            '<testsuite tests="3" failures="1" errors="0"/>',  # mutant: fails
        ]
    )

    def fake_run(*args: object, **kwargs: object) -> None:
        # The one-time --import warm-up writes no report; only suite runs advance the outcomes.
        command = args[0]
        assert isinstance(command, list)
        if "--import" in command:
            return
        report.write_text(next(outcomes), encoding="utf-8")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GdUnit4Runner()
    assert runner.run(str(tmp_path)).failed is False
    assert runner.run(str(tmp_path)).failed is True


def test_run_does_not_return_a_stale_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A previous mutant's (passing) report is on disk, and THIS invocation writes nothing (a Godot
    # crash / addon-load failure). It must raise, not silently return the stale passing verdict —
    # the tool's worst failure mode (NF-5).
    report = _report(tmp_path)
    report.write_text('<testsuite tests="9" failures="0" errors="0"/>', encoding="utf-8")
    patch_run(monkeypatch, runner_mod, lambda *a, **k: subprocess.CompletedProcess([], 1, "", ""))

    with pytest.raises(RuntimeError, match="no report"):
        GdUnit4Runner().run(str(tmp_path))


@pytest.mark.parametrize(
    ("reported", "kept"),
    [
        ("test_rows:0 (&lt;RefCounted#-922&gt;, false)", "test_rows:0"),  # GdUnit4 5 and 6
        ("test_rows:12 [1, 'a:3 b']", "test_rows:12"),  # GdUnit4 4.5
        ("test_plain", "test_plain"),
        ("test_rows:0", "test_rows:0"),
        ("a name:0 (1)", "a name:0 (1)"),
    ],
)
def test_gdunit4_names_a_row_by_its_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reported: str, kept: str
) -> None:
    xml = (
        '<testsuites><testsuite name="s" package="test" tests="1">'
        f'<testcase name="{reported}"/></testsuite></testsuites>'
    )
    patch_run(monkeypatch, runner_mod, _writes(_report(tmp_path), xml))
    result = GdUnit4Runner().run(str(tmp_path))
    assert [triple[2] for triple, _ in result.cases] == [kept]


def test_run_raises_when_no_report_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_run(monkeypatch, runner_mod, lambda *a, **k: subprocess.CompletedProcess([], 1, "", ""))
    with pytest.raises(RuntimeError, match="no report") as caught:
        GdUnit4Runner().run(str(tmp_path))
    # Project-relative, so no home directory or --jobs temporary copy reaches a shared report.
    assert str(caught.value).startswith(
        "GdUnit4 wrote no report at reports/report_1/results.xml. Godot may have failed to run"
    )


def test_run_surfaces_godot_output_when_no_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # When Godot writes no report, its captured stderr is included in the error so the failure can
    # be diagnosed instead of vanishing. Pinned as `endswith(":\n" + output)` rather than a bare
    # substring match, so the join itself is tested: a substring match still passes when the
    # separator is mangled and the output is buried mid-sentence.
    patch_run(
        monkeypatch,
        runner_mod,
        lambda *a, **k: subprocess.CompletedProcess([], 1, "", "SCRIPT ERROR: boom"),
    )
    with pytest.raises(RuntimeError) as excinfo:
        GdUnit4Runner().run(str(tmp_path))
    assert str(excinfo.value).endswith(":\nSCRIPT ERROR: boom"), excinfo.value


def test_the_no_report_error_ends_cleanly_when_godot_captured_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both of this runner's error paths append ":\n<tail of Godot's output>" only when there IS
    # output. With none, the message has to end at its own last word. This is what
    # `test_loop.py::test_baseline_failure_raises` pins for the engine's baseline message, and the
    # runner had no equivalent: a mutant that turned the empty-output fallback into junk appended
    # ":\njunk" with the whole suite still green (found by the line-scoped mutation run for this
    # change).
    patch_run(monkeypatch, runner_mod, lambda *a, **k: subprocess.CompletedProcess([], 1, "", ""))
    with pytest.raises(RuntimeError) as excinfo:
        GdUnit4Runner().run(str(tmp_path))
    assert str(excinfo.value).endswith("Godot may have failed to run"), excinfo.value


def test_the_zero_test_report_error_ends_cleanly_when_godot_captured_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The peer of the test above, for the other error path. Same empty-output branch, same
    # requirement: no dangling ":" and no junk after the last word.
    report = _report(tmp_path)
    patch_run(monkeypatch, runner_mod, _writes(report, '<testsuite tests="0" failures="0"/>'))
    with pytest.raises(RuntimeError) as excinfo:
        GdUnit4Runner().run(str(tmp_path))
    assert str(excinfo.value).endswith("off a run that never happened"), excinfo.value


def test_run_treats_a_zero_test_report_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # SuiteResult(0, 0, 0).failed is False, so a zero-test report would read as a clean pass and
    # mark the mutant SURVIVED off a run in which nothing executed — gdmutant's worst failure mode.
    # No measured GdUnit4 writes this report (it writes none at all), which is exactly why the
    # contract must not depend on that observation: GUT was assumed safe on the same evidence.
    report = _report(tmp_path)
    patch_run(
        monkeypatch,
        runner_mod,
        _writes(report, '<testsuite tests="0" failures="0" errors="0"/>'),
    )
    with pytest.raises(RuntimeError) as excinfo:
        GdUnit4Runner(test_path="res://mysuites").run(str(tmp_path))
    message = str(excinfo.value)
    assert "0 tests" in message, message
    # Names the directory it actually scanned, the way the discovery error below does. Without this
    # the message could stop identifying which path came back empty and no test would notice.
    assert "res://mysuites" in message, message


def test_run_treats_a_report_with_no_testsuite_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The other zero shape: XML that parses but describes no suite at all. parse_junit_xml raises
    # ValueError on it, which must become the same crash-safety error, never a leaked ValueError.
    report = _report(tmp_path)
    patch_run(monkeypatch, runner_mod, _writes(report, '<testsuites tests="0"/>'))
    with pytest.raises(RuntimeError, match="0 tests"):
        GdUnit4Runner().run(str(tmp_path))


def test_zero_test_report_error_surfaces_godot_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The captured output is what makes the error diagnosable rather than a bare assertion. Same
    # `endswith(":\n" + output)` shape as the no-report peer above, for the same reason.
    report = _report(tmp_path)
    patch_run(
        monkeypatch,
        runner_mod,
        _writes(report, '<testsuite tests="0" failures="0"/>', stderr="SCRIPT ERROR: boom"),
    )
    with pytest.raises(RuntimeError) as excinfo:
        GdUnit4Runner().run(str(tmp_path))
    assert str(excinfo.value).endswith(":\nSCRIPT ERROR: boom"), excinfo.value


def test_empty_discovery_is_reported_as_discovery_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GdUnit4 exits 0 and writes NO report when discovery finds no suites under -a, printing "No
    # test cases found". The generic "Godot may have failed to run" would send the user to debug a
    # crash that is not happening and never name the flag that fixes it.
    patch_run(
        monkeypatch,
        runner_mod,
        lambda *a, **k: subprocess.CompletedProcess(
            [], 0, "No test cases found, abort test run!", ""
        ),
    )
    with pytest.raises(RuntimeError) as excinfo:
        GdUnit4Runner(test_path="res://wrong").run(str(tmp_path))
    message = str(excinfo.value)
    assert "discovered no test suites" in message
    assert "res://wrong" in message  # names the path it actually scanned
    assert "--tests" in message  # names the flag that fixes it
    # Quotes GdUnit4's own words. The whole claim "this is discovery, not a crash" rests on the
    # framework having said so, so the message has to show the evidence rather than assert it.
    assert runner_mod._GDUNIT_NO_TESTS_MARKER in message
    # Must NOT match cli._gdunit4_addon_hint's trigger: printing this marker proves the addon
    # loaded, so "install the GdUnit4 addon" would be actively wrong advice.
    assert "wrote no report" not in message


def test_empty_discovery_is_recognised_on_stderr_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The marker is looked for in stdout AND stderr, because which stream Godot lands it on is not
    # gdmutant's to decide: it moves with the build, the platform, and any console redirection.
    # v6.1.3 put it on stdout, so only that half was pinned, and the stderr half of the
    # concatenation could be deleted with the whole suite still green — caught by the line-scoped
    # mutation run for this change, which is exactly the "one path enforces less" shape.
    patch_run(
        monkeypatch,
        runner_mod,
        lambda *a, **k: subprocess.CompletedProcess(
            [], 0, "", "No test cases found, abort test run!"
        ),
    )
    with pytest.raises(RuntimeError, match="discovered no test suites"):
        GdUnit4Runner(test_path="res://wrong").run(str(tmp_path))


def test_a_no_report_run_without_the_discovery_marker_keeps_the_generic_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The discovery hint is a special case, not a replacement: a genuine crash (no marker) must
    # still raise the hedged "wrote no report" error, which is what cli._gdunit4_addon_hint keys on
    # to offer the missing-addon advice.
    patch_run(
        monkeypatch,
        runner_mod,
        lambda *a, **k: subprocess.CompletedProcess([], 1, "", "SCRIPT ERROR: crashed"),
    )
    with pytest.raises(RuntimeError, match="wrote no report"):
        GdUnit4Runner().run(str(tmp_path))


def test_run_raises_suite_timeout_on_subprocess_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A GdUnit4 run that outruns its budget surfaces as SuiteTimeout (a detection), not a leaked
    # subprocess.TimeoutExpired or a no-report RuntimeError.
    def boom(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="godot", timeout=1.0)

    patch_run(monkeypatch, runner_mod, boom)
    with pytest.raises(SuiteTimeout) as caught:
        GdUnit4Runner(timeout=1.0).run(str(tmp_path))
    assert str(caught.value) == "GdUnit4 run exceeded 1s"
    assert caught.value.seconds == 1.0  # the limit that was hit, for the message that names it


def test_run_warms_the_import_cache_once_before_the_first_suite_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On a cold checkout GdUnit4's class_name types don't resolve until Godot's --import scan writes
    # the global class cache, so the runner must warm it — once — before the very first suite run,
    # or the baseline fails to even load the tool. Assert the --import fires first, and
    # exactly once across repeated runs (the cache persists across mutants).
    report = _report(tmp_path)
    calls: list[tuple[list[str], dict[str, object]]] = []

    def capture(*args: object, **kwargs: object) -> None:
        command = args[0]
        assert isinstance(command, list)
        calls.append((command, kwargs))
        if "--import" not in command:
            report.write_text('<testsuite tests="1" failures="0"/>', encoding="utf-8")

    patch_run(monkeypatch, runner_mod, capture)
    runner = GdUnit4Runner(godot="godot4")
    runner.run(str(tmp_path))
    runner.run(str(tmp_path))  # second mutant: must NOT re-import

    commands = [c for (c, _) in calls]
    import_calls = [(c, k) for (c, k) in calls if "--import" in c]
    assert len(import_calls) == 1, f"expected exactly one --import warm-up, got {len(import_calls)}"
    # It runs before the first suite command, and targets the resolved project path.
    assert commands[0] == ["godot4", "--headless", "--path", str(tmp_path.resolve()), "--import"]
    assert "--import" not in commands[1]  # the suite run follows the warm-up
    (_, import_kwargs) = import_calls[0]
    assert import_kwargs["timeout"] == runner_mod._IMPORT_TIMEOUT


def test_the_import_warm_up_ignores_its_exit_code_and_goes_through_run_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `run_bounded` stops a timed-out wrapper's whole tree and never prints its output. --import
    # routinely exits non-zero on benign chatter, so that exit code must not abort the run.
    report = _report(tmp_path)
    bounded: list[list[str]] = []
    limits: list[int | None] = []

    def fake_bounded(
        command: list[str],
        cwd: str,
        timeout: float,
        watch: Sequence[str] = (),
        lines: LineReaders | None = None,
        memory_limit: int | None = None,
    ) -> BoundedOutput:
        bounded.append(command)
        limits.append(memory_limit)
        if "--import" in command:
            return bounded_output(1, "import chatter", "", watch, lines)
        report.write_text('<testsuite tests="1" failures="0"/>', encoding="utf-8")
        return replace(bounded_output(0, "", "", watch, lines), peak_memory=7)

    def no_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("Godot was started without run_bounded")

    monkeypatch.setattr(runner_mod.subprocess, "run", no_run)
    monkeypatch.setattr(runner_mod, "run_bounded", fake_bounded)
    result = GdUnit4Runner(godot="godot4", memory_limit=99).run(str(tmp_path))
    assert "--import" in bounded[0]
    assert (result.tests, result.failed) == (1, False)
    assert limits == [None, 99]  # the import is the project's own work, so it has no limit
    assert result.peak_memory == 7


def test_run_survives_a_slow_import_warm_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pathologically slow --import must not itself abort the run: the warm-up timeout is swallowed
    # and the real suite run (with its own timeout) decides. Here the import "times out" but the
    # suite writes a healthy report, so run() still returns a result.
    report = _report(tmp_path)

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" in command:
            raise subprocess.TimeoutExpired(cmd="godot", timeout=1.0)
        report.write_text('<testsuite tests="2" failures="0"/>', encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    result = GdUnit4Runner().run(str(tmp_path))
    assert (result.tests, result.failed) == (2, False)


def test_prepare_retries_after_a_non_timeout_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A non-timeout warm-up failure (a transient OSError, a permission error, …) must NOT poison the
    # warm-up on a reused runner instance: the retryable state is only marked done once the scan
    # actually completes, so a later run() (after the transient cause clears) re-attempts the
    # import rather than silently skipping it forever. A swallowed timeout, by
    # contrast, IS deliberately marked done (don't re-attempt a slow import every mutant — see the
    # slow-import test above).
    report = _report(tmp_path)
    calls: list[list[str]] = []

    def flaky(*args: object, **kwargs: object) -> None:
        command = args[0]
        assert isinstance(command, list)
        calls.append(command)
        if "--import" in command:
            if len([c for c in calls if "--import" in c]) == 1:
                raise OSError("transient failure warming up")
            return
        report.write_text('<testsuite tests="1" failures="0"/>', encoding="utf-8")

    patch_run(monkeypatch, runner_mod, flaky)
    runner = GdUnit4Runner(godot="godot4")
    with pytest.raises(OSError, match="transient"):
        runner.run(str(tmp_path))
    runner.run(str(tmp_path))  # same instance, retried after the transient cause clears

    import_calls = [c for c in calls if "--import" in c]
    assert len(import_calls) == 2  # re-attempted, not poisoned by the first failure


def test_gdunit4_runner_satisfies_the_protocol() -> None:
    assert isinstance(GdUnit4Runner(), Runner)


def test_with_filename_leaves_an_already_named_error_alone() -> None:
    # POSIX already sets .filename on a missing-executable FileNotFoundError — don't touch it.
    # (with_filename itself now lives in engine.runner — see test_runner.py for its own unit
    # tests — this just confirms the gdscript adapter still imports and uses the shared helper.)
    error = FileNotFoundError(2, "No such file or directory", "/already/set")
    assert with_filename(error, "/attempted/godot") is error


def test_with_filename_patches_a_filename_less_error() -> None:
    # Windows' CreateProcess failure leaves .filename None (verified live) — the CLI's
    # missing-executable hint needs a name to show the user, so patch one in.
    error = FileNotFoundError(2, "The system cannot find the file specified")
    assert error.filename is None
    patched = with_filename(error, "/attempted/godot")
    assert patched.filename == "/attempted/godot"
    assert patched.errno == 2


def test_prepare_names_the_attempted_godot_path_when_the_os_omits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reproduces the Windows CreateProcess behavior: FileNotFoundError with no .filename. Without
    # the fix, the CLI's missing-executable hint falls back to a generic placeholder
    # instead of naming the actual --godot path the user got wrong.
    def boom(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError(2, "The system cannot find the file specified")

    patch_run(monkeypatch, runner_mod, boom)
    runner = GdUnit4Runner(godot="/nonexistent/godot")
    with pytest.raises(FileNotFoundError) as excinfo:
        runner.run(str(tmp_path))
    assert excinfo.value.filename == "/nonexistent/godot"


def test_run_names_the_attempted_godot_path_when_the_os_omits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same as above, but for the suite invocation itself (after a successful warm-up) rather than
    # the --import warm-up.
    def flaky(*args: object, **kwargs: object) -> None:
        command = args[0]
        assert isinstance(command, list)
        if "--import" in command:
            return
        raise FileNotFoundError(2, "The system cannot find the file specified")

    patch_run(monkeypatch, runner_mod, flaky)
    runner = GdUnit4Runner(godot="/nonexistent/godot")
    with pytest.raises(FileNotFoundError) as excinfo:
        runner.run(str(tmp_path))
    assert excinfo.value.filename == "/nonexistent/godot"


# --- per-file test selection (docs/decisions/0017, step 3) ---------------------------------------


def test_a_file_list_replaces_the_test_directory_one_flag_per_file(tmp_path: Path) -> None:
    """GdUnit4 takes a chosen list as one ``-a`` per file, and runs them in the order given.

    The order is what the reverse marker pass depends on, so the flags must come out in the order
    they were handed in, not sorted or folded into a set."""
    proj = tmp_path / "proj"
    proj.mkdir()
    cmd = GdUnit4Runner(godot="godot4").command(
        str(proj), markers=True, files=["res://t/b.gd", "res://t/a.gd"]
    )
    assert cmd[cmd.index("-s") + 2 :] == [
        "-a",
        "res://t/b.gd",
        "-a",
        "res://t/a.gd",
        "-rc",
        "1",
        "--ignoreHeadlessMode",
        "-c",
    ]


def test_run_selected_passes_the_files_and_keeps_every_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _report(tmp_path)
    seen: list[list[str]] = []

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        command = args[0]
        assert isinstance(command, list)
        seen.append(command)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="2" failures="0"/></testsuites>')
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    result = GdUnit4Runner().run_selected(str(tmp_path), ["res://t/a.gd"])
    assert result.tests == 2
    last = seen[-1]
    assert last[last.index("-a") : last.index("-a") + 2] == ["-a", "res://t/a.gd"]
    # The freshness guard still applies: this run wrote the report it was read from.
    assert report.is_file()


def test_a_selected_run_that_describes_no_tests_names_the_files_not_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The zero-test guard is the same one the whole-suite path uses, so it must say which scope
    it actually measured, or it sends a reader to look in the wrong place."""
    report = _report(tmp_path)
    patch_run(
        monkeypatch,
        runner_mod,
        _writes(report, '<testsuites><testsuite tests="0" failures="0"/></testsuites>'),
    )
    with pytest.raises(RuntimeError, match="0 tests under the 2 selected test files"):
        GdUnit4Runner().run_selected(str(tmp_path), ["res://t/a.gd", "res://t/b.gd"])


def test_run_markers_files_asks_for_the_marker_variant_of_the_given_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reverse pass: the same files, in the order given, with the framework told to keep
    going after a failure so the pass shows how far the suite really got."""
    report = _report(tmp_path)
    seen: list[list[str]] = []

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        command = args[0]
        assert isinstance(command, list)
        seen.append(command)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="2" failures="0"/></testsuites>')
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    result = GdUnit4Runner().run_markers_files(str(tmp_path), ["res://t/b.gd", "res://t/a.gd"])
    assert result.tests == 2
    assert seen[-1][-1] == "-c"
    assert [flag for flag in seen[-1] if flag.startswith("res://t/")] == [
        "res://t/b.gd",
        "res://t/a.gd",
    ]


def test_install_windows_writes_a_hook_that_listens_to_gdunit4s_own_events(tmp_path: Path) -> None:
    recorder = tmp_path / "_gdmutant"
    recorder.mkdir()
    GdUnit4Runner().install_windows(str(tmp_path), "_gdmutant")
    source = (recorder / "windows.gd").read_text(encoding="utf-8")
    assert "GdUnitSignals.instance().gdunit_event.connect" in source
    assert "GdUnitEvent.TESTSUITE_BEFORE" in source
    assert "GdUnitEvent.TESTSUITE_AFTER" in source
    assert "_GdmMarks.begin_file(event.resource_path())" in source
    assert "_GdmMarks.end_file()" in source


@pytest.mark.parametrize(
    ("name", "package", "file"),
    [
        ("test_x", "test", "res://test/test_x.gd"),
        # Nested directories come through whole: GdUnit4 puts the full path below res:// in
        # `package` (verified live against v6.1.3), which is what makes this the same string the
        # TESTSUITE_BEFORE event reports as resource_path() just above.
        ("test_nested", "test/deep/inner", "res://test/deep/inner/test_nested.gd"),
        # No package, no guess. An empty answer keeps that suite out of the per-file durations and
        # falls back to the whole suite's time, which is the safe direction. A path built from the
        # name alone would look real, point nowhere, and no selection would ever ask for it, so
        # the budget would be keyed on a file that does not exist and nothing would say so.
        ("lonely", "", ""),
    ],
)
def test_which_file_a_gdunit4_report_name_belongs_to(name: str, package: str, file: str) -> None:
    """The half of the per-file time budget only the adapter can get right: the report's spelling
    of a test file has to match the one a selection uses, or every selected mutant silently falls
    back to the whole suite's time."""
    assert runner_mod._gdunit4_reported_file(name, package) == file


def test_excluded_tests_are_left_out_of_every_whole_suite_run(tmp_path: Path) -> None:
    runner = GdUnit4Runner(godot="godot4", exclude_tests=("slow_test", "res://test/full/"))
    for markers in (False, True):
        cmd = runner.command(str(tmp_path), markers=markers)
        assert cmd[cmd.index("-a") : cmd.index("-rc")] == [
            "-a",
            "res://test",
            "-i",
            "slow_test",
            "-i",
            "res://test/full/",
        ]


def test_a_chosen_file_list_carries_the_exclusions_too(tmp_path: Path) -> None:
    # A `suite:test` entry leaves its suite in the report a chosen list is built from.
    runner = GdUnit4Runner(godot="godot4", exclude_tests=("a_test:test_slow",))
    cmd = runner.command(str(tmp_path), files=["res://test/a_test.gd"])
    assert cmd[cmd.index("-a") : cmd.index("-rc")] == [
        "-a",
        "res://test/a_test.gd",
        "-i",
        "a_test:test_slow",
    ]


#: Godot's report of a script that did not compile, as it prints it.
_PARSE_ERROR = (
    'SCRIPT ERROR: Parse Error: The parameter "x" is never used. (Warning treated as error.)\n'
    "   at: GDScript::reload (res://src/a.gd:3)\n"
)
#: Enough output after an early error to push it out of the last 1,000 characters.
_LATER_OUTPUT = "later output\n" * 200


def _fails(stdout: str, stderr: str) -> Callable[..., subprocess.CompletedProcess[str]]:
    return lambda *a, **k: subprocess.CompletedProcess([], 1, stdout, stderr)


def _reports_zero_tests(
    report: Path, stdout: str, stderr: str
) -> Callable[..., subprocess.CompletedProcess[str]]:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="0"/></testsuites>', encoding="utf-8")
        return subprocess.CompletedProcess([], 0, stdout, stderr)

    return fake_run


def test_a_failed_run_quotes_an_early_script_error_however_much_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_run(monkeypatch, runner_mod, _fails("", _PARSE_ERROR + _LATER_OUTPUT))
    with pytest.raises(RuntimeError) as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert _PARSE_ERROR.strip() in str(failed.value)


def test_a_failed_run_quotes_a_script_error_on_stdout_over_other_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_run(
        monkeypatch,
        runner_mod,
        _fails("Godot Engine v4\n" + _PARSE_ERROR, "WARNING: something else\n"),
    )
    with pytest.raises(RuntimeError) as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert _PARSE_ERROR.strip() in str(failed.value)
    assert "something else" not in str(failed.value)


def test_a_failed_run_quotes_the_stderr_script_error_when_both_streams_have_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_stdout = "SCRIPT ERROR: Invalid call. Nonexistent function 'f'.\n"
    patch_run(monkeypatch, runner_mod, _fails(on_stdout, _PARSE_ERROR))
    with pytest.raises(RuntimeError) as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert _PARSE_ERROR.strip() in str(failed.value)
    assert "Nonexistent function" not in str(failed.value)


def test_a_zero_test_run_quotes_an_early_script_error_however_much_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _report(tmp_path)
    patch_run(
        monkeypatch, runner_mod, _reports_zero_tests(report, "", _PARSE_ERROR + _LATER_OUTPUT)
    )
    with pytest.raises(RuntimeError, match=r"0 tests") as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert _PARSE_ERROR.strip() in str(failed.value)


def test_a_failed_run_without_a_script_error_quotes_the_end_of_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = "".join(f"WARNING: line {n}\n" for n in range(200))
    patch_run(monkeypatch, runner_mod, _fails("Godot Engine v4\n", stderr))
    with pytest.raises(RuntimeError) as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert str(failed.value).endswith(":\n" + stderr.strip()[-1000:])


def test_a_failed_run_quotes_at_most_the_start_of_a_long_script_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = "SCRIPT ERROR: " + "x" * 3000
    patch_run(monkeypatch, runner_mod, _fails("", error + "\n"))
    with pytest.raises(RuntimeError) as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert str(failed.value).endswith(":\n" + error[:1000])


#: What Godot printed when the tests loaded a source with a type error: its own error, the test
#: script that loads it failing in turn, then a runtime error that is not a compile error.
_DID_NOT_COMPILE = (
    'SCRIPT ERROR: Parse Error: Cannot return a value of type "String" as "int".\n'
    "   at: GDScript::reload (res://src/turn_order.gd:36)\n"
    "   GDScript backtrace (most recent call first):\n"
    "SCRIPT ERROR: Compile Error: Failed to compile depended scripts.\n"
    "   at: GDScript::reload (res://test/test_turn_order.gd:0)\n"
    "SCRIPT ERROR: Invalid call. Nonexistent function 'f' in base 'GDScript'.\n"
    "   at: test_f (res://test/test_other.gd:10)\n"
)
#: Another script's compile error first, and more output after than the bounded part keeps.
_LATE_IN_A_FLOOD = (
    "SCRIPT ERROR: Parse Error: Unexpected token.\n"
    "   at: GDScript::reload (res://src/other.gd:1)\n"
    + "   GDScript backtrace (most recent call first):\n" * 3
    + _DID_NOT_COMPILE
    + "later output\n" * 1000
)


def _names(files: tuple[str, ...]) -> list[str]:
    return [Path(file).name for file in files]


def test_a_failed_run_names_the_scripts_that_did_not_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_run(monkeypatch, runner_mod, _fails("", _DID_NOT_COMPILE))
    with pytest.raises(CompileFailed, match="wrote no report") as failed:
        GdUnit4Runner().run(str(tmp_path))
    project = tmp_path.resolve()
    assert failed.value.files == (
        str(project / "src" / "turn_order.gd"),
        str(project / "test" / "test_turn_order.gd"),
    )


def test_a_failed_run_with_no_compile_error_raises_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_only = "SCRIPT ERROR: Invalid call.\n   at: f (res://src/a.gd:3)\n"
    patch_run(monkeypatch, runner_mod, _fails("", runtime_only))
    with pytest.raises(RuntimeError) as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert not isinstance(failed.value, CompileFailed)


def test_a_report_carries_the_scripts_that_did_not_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _report(tmp_path)
    xml = '<testsuites><testsuite tests="3" failures="3" errors="0"/></testsuites>'

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "--import" not in args[0]:  # type: ignore[operator]
            report.write_text(xml, encoding="utf-8")
        return subprocess.CompletedProcess([], 1, "", _DID_NOT_COMPILE)

    patch_run(monkeypatch, runner_mod, fake_run)
    result = GdUnit4Runner().run(str(tmp_path))
    assert _names(result.uncompiled) == ["turn_order.gd", "test_turn_order.gd"]
    assert result.uncompiled_reasons[result.uncompiled[0]] == (
        'Parse Error: Cannot return a value of type "String" as "int".'
    )


def test_a_compile_error_is_found_after_another_and_before_a_flood(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(_LATE_IN_A_FLOOD) - _LATE_IN_A_FLOOD.index("turn_order.gd") > 2 * 4000
    patch_run(monkeypatch, runner_mod, _fails("", _LATE_IN_A_FLOOD))
    with pytest.raises(CompileFailed) as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert _names(failed.value.files) == ["other.gd", "turn_order.gd", "test_turn_order.gd"]
    assert set(failed.value.reasons) == set(failed.value.files)
    assert all(failed.value.reasons.values())


@pytest.mark.parametrize(
    ("stdout", "stderr", "named"),
    [
        ("", "", []),
        # The same script twice, as Godot reports each error in it: named once.
        ("", _DID_NOT_COMPILE * 2, ["src/turn_order.gd", "test/test_turn_order.gd"]),
        # A warning treated as an error is a parse error too.
        (
            "",
            'SCRIPT ERROR: Parse Error: The parameter "x" is never used. (Warning treated as '
            "error.)\n   at: GDScript::reload (res://a b/c(1).gd:3)\n",
            ["a b/c(1).gd"],
        ),
        # The message with no line naming a script after it, and a lone line naming one.
        ("", "SCRIPT ERROR: Parse Error: x\n", []),
        ("", "   at: GDScript::reload (res://a.gd:3)\n", []),
        # Each stream is read on its own, stdout's scripts first.
        (
            "SCRIPT ERROR: Parse Error: x\n",
            "   at: GDScript::reload (res://a.gd:3)\n" + _DID_NOT_COMPILE,
            ["src/turn_order.gd", "test/test_turn_order.gd"],
        ),
        (
            "SCRIPT ERROR: Parse Error: x\n   at: GDScript::reload (res://b.gd:1)\n",
            "SCRIPT ERROR: Parse Error: x\n   at: GDScript::reload (res://a.gd:1)\n",
            ["b.gd", "a.gd"],
        ),
        # A message longer than one read, so it arrives in pieces.
        (
            "",
            "SCRIPT ERROR: Parse Error: "
            + "x" * 200_000
            + "\n   at: GDScript::reload (res://a.gd:3)\n",
            ["a.gd"],
        ),
        # The message far into a line longer than one read, so in a later piece.
        (
            "",
            "x" * 200_000
            + "SCRIPT ERROR: Parse Error: x\n   at: GDScript::reload (res://a.gd:3)\n",
            ["a.gd"],
        ),
        # A line longer than one read with no message in it, after one with, names no script.
        (
            "",
            "SCRIPT ERROR: Parse Error: x\n"
            + "x" * 200_000
            + "\n   at: GDScript::reload (res://a.gd:3)\n",
            [],
        ),
    ],
    ids=[
        "empty",
        "repeated",
        "warning",
        "no script",
        "no message",
        "split",
        "both",
        "long",
        "late",
        "long, no message",
    ],
)
def test_the_scripts_godot_says_did_not_compile(stdout: str, stderr: str, named: list[str]) -> None:
    project = Path("/project")
    errors = runner_mod._CompileErrors(project)
    bounded_output(1, stdout, stderr, lines=errors.stream)
    assert errors.scripts() == tuple(str(project / name) for name in named)


def test_each_script_keeps_the_first_error_godot_gave_for_it() -> None:
    project = Path("/project")
    errors = runner_mod._CompileErrors(project)
    unused = 'The local variable "x" is declared but never used. (Warning treated as error.)'
    bounded_output(
        1,
        f"SCRIPT ERROR: Parse Error: {unused}\n   at: GDScript::reload (res://a.gd:3)\n"
        "SCRIPT ERROR: Parse Error: second\n   at: GDScript::reload (res://a.gd:9)\n",
        "SCRIPT ERROR: Parse Error: " + "y" * 500 + "\n   at: GDScript::reload (res://b.gd:1)\n",
        lines=errors.stream,
    )
    reasons = errors.reasons()
    assert reasons[str(project / "a.gd")] == f"Parse Error: {unused}"
    assert reasons[str(project / "b.gd")] == "Parse Error: " + "y" * 384 + "..."
    assert len(reasons[str(project / "b.gd")]) == 400


@pytest.mark.parametrize("size", [399, 400, 401])
def test_an_error_of_exactly_the_limit_is_kept_whole(size: int) -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    text = "z" * (size - len("Parse Error: "))
    bounded_output(
        1, f"SCRIPT ERROR: Parse Error: {text}\n   at: x (res://a.gd:1)\n", "", lines=errors.stream
    )
    (reason,) = errors.reasons().values()
    assert reason == (f"Parse Error: {text}" if size <= 400 else f"Parse Error: {text[:384]}...")


def test_godots_unused_variable_message_keeps_its_cause_for_a_long_name() -> None:
    name = "selected_target_index"
    message = (
        f'Parse Error: The local variable "{name}" is declared but never used in the block. '
        f'If this is intended, prefix it with an underscore: "_{name}". '
        "(Warning treated as error.)"
    )
    errors = runner_mod._CompileErrors(Path("/p"))
    bounded_output(
        1, f"SCRIPT ERROR: {message}\n   at: x (res://a.gd:1)\n", "", lines=errors.stream
    )
    (reason,) = errors.reasons().values()
    assert reason == message
    assert reason.endswith("(Warning treated as error.)")


def test_a_message_that_quotes_the_marker_is_kept_whole() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    bounded_output(
        1,
        "SCRIPT ERROR: Parse Error: saw SCRIPT ERROR: inside\n   at: x (res://a.gd:1)\n",
        "",
        lines=errors.stream,
    )
    assert errors.reasons() == {str(Path("/p/a.gd")): "Parse Error: saw SCRIPT ERROR: inside"}


def test_a_continued_piece_error_does_not_reuse_an_earlier_scripts_message() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    read = errors.stream()
    read("SCRIPT ERROR: Parse Error: about a.gd", False)
    read("   at: x (res://a.gd:1)", False)
    read("noise", False)
    read("SCRIPT ERROR: Parse Error: cut", True)
    read("   at: x (res://b.gd:1)", False)
    assert errors.reasons()[str(Path("/p/b.gd"))] == ""


def test_a_continued_piece_that_repeats_the_marker_keeps_the_first_message() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    read = errors.stream()
    read("SCRIPT ERROR: Parse Error: first", False)
    read("SCRIPT ERROR: Parse Error: second", True)
    read("   at: x (res://a.gd:1)", False)
    assert errors.reasons()[str(Path("/p/a.gd"))] == "Parse Error: first"


def test_an_error_found_only_in_a_continued_piece_has_no_message() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    read = errors.stream()
    read("noise", False)
    read("SCRIPT ERROR: Parse Error: cut", True)
    read("   at: x (res://a.gd:1)", False)
    assert errors.reasons() == {str(Path("/p/a.gd")): ""}


def test_an_empty_first_reason_does_not_hide_a_real_one_from_the_other_stream() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    out, err = errors.stream(), errors.stream()
    out("noise", False)
    out("SCRIPT ERROR: Parse Error: cut", True)
    out("   at: x (res://a.gd:1)", False)
    err("SCRIPT ERROR: Parse Error: the real message", False)
    err("   at: x (res://a.gd:1)", False)
    assert errors.reasons() == {str(Path("/p/a.gd")): "Parse Error: the real message"}


def test_an_empty_first_reason_does_not_hide_a_real_one_in_the_same_stream() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    read = errors.stream()
    read("noise", False)
    read("SCRIPT ERROR: Parse Error: cut", True)
    read("   at: x (res://a.gd:1)", False)
    read("SCRIPT ERROR: Parse Error: the real message", False)
    read("   at: x (res://a.gd:1)", False)
    assert errors.reasons() == {str(Path("/p/a.gd")): "Parse Error: the real message"}


def test_a_later_message_keeps_the_scripts_first_place_in_the_order() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    read = errors.stream()
    read("noise", False)
    read("SCRIPT ERROR: Parse Error: cut", True)
    read("   at: x (res://a.gd:1)", False)
    read("SCRIPT ERROR: Parse Error: b", False)
    read("   at: x (res://b.gd:1)", False)
    read("SCRIPT ERROR: Parse Error: real a", False)
    read("   at: x (res://a.gd:1)", False)
    assert errors.scripts() == (str(Path("/p/a.gd")), str(Path("/p/b.gd")))


def test_a_first_real_message_is_kept_over_a_later_one_in_the_same_stream() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    read = errors.stream()
    read("SCRIPT ERROR: Parse Error: first", False)
    read("   at: x (res://a.gd:1)", False)
    read("SCRIPT ERROR: Parse Error: second", False)
    read("   at: x (res://a.gd:2)", False)
    assert errors.reasons() == {str(Path("/p/a.gd")): "Parse Error: first"}


def test_stdout_wins_when_both_streams_name_a_script() -> None:
    errors = runner_mod._CompileErrors(Path("/p"))
    where = "\n   at: x (res://a.gd:1)\n"
    bounded_output(
        1,
        "SCRIPT ERROR: Parse Error: out" + where,
        "SCRIPT ERROR: Parse Error: err" + where,
        lines=errors.stream,
    )
    assert errors.reasons() == {str(Path("/p/a.gd")): "Parse Error: out"}


def test_a_message_cut_between_two_pieces_of_a_long_line_is_found() -> None:
    message = "SCRIPT ERROR: Compile Error: x"
    assert runner_mod._COMPILE_ERROR.search(message)
    assert len(message) <= engine_runner._LINE_OVERLAP
    for start in range(engine_runner._LINE_CHARS - len(message), engine_runner._LINE_CHARS + 1):
        errors = runner_mod._CompileErrors(Path("/project"))
        tail = engine_runner._StreamTail(lines=errors.stream())
        # A read that ends mid-line, so the line is cut into pieces.
        tail._feed("x" * start + message + "x" * engine_runner._LINE_CHARS)
        tail._feed("\n   at: GDScript::reload (res://a.gd:3)\n")
        assert errors.scripts() == (str(Path("/project/a.gd")),), start


def test_a_zero_test_report_names_the_scripts_that_did_not_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _report(tmp_path)
    patch_run(monkeypatch, runner_mod, _reports_zero_tests(report, "", _DID_NOT_COMPILE))
    with pytest.raises(CompileFailed, match="0 tests") as failed:
        GdUnit4Runner().run(str(tmp_path))
    assert _names(failed.value.files) == ["turn_order.gd", "test_turn_order.gd"]
