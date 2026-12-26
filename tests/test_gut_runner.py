"""Tests for the GUT runner (subprocess mocked — no real Godot).

GUT is a peer JUnit adapter to GdUnit4 over the shared `_GodotJUnitRunner` contract (ADR-0011), so
these mirror `test_gdunit_runner.py` — same behaviour, GUT's own flags — plus the one GUT-specific
hardening: the ``tests == 0 → ERROR`` crash-safety guard (a false-survivor regression test)."""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import bounded_output, patch_run
from gdtoolkit.parser import parser

import gdmutant.adapters.gdscript.runner as runner_mod
from gdmutant.adapters.gdscript.runner import GdUnit4Runner, GutRunner
from gdmutant.engine.runner import (
    CommandRunner,
    CompileFailed,
    FileSelecting,
    MarkerRunnable,
    ReportedSuite,
    Runner,
    RunWarning,
    SuiteTimeout,
)


def _report(tmp_path: Path) -> Path:
    path = tmp_path / "reports" / "gut_results"
    path.parent.mkdir(parents=True)
    return path


def test_command_construction(tmp_path: Path) -> None:
    # command() resolves --path deliberately (see runner.py), so a hardcoded POSIX literal cannot
    # survive it on Windows. tmp_path is already absolute and platform-native, so the flag list and
    # its order stay pinned exactly while the path itself stops asserting which OS the suite runs.
    proj = tmp_path / "proj"
    proj.mkdir()
    cmd = GutRunner(test_dir="res://gut_test", godot="godot4").command(str(proj))
    assert cmd == [
        "godot4",
        "--headless",
        "--path",
        str(proj),
        "-s",
        "res://addons/gut/gut_cmdln.gd",
        "-gdir=res://gut_test",  # GUT's flags are =-joined, not space-separated
        "-gjunit_xml_file=res://reports/gut_results",  # the JUnit report GUT writes
        "-gexit",  # quit when the run finishes (headless CI mode)
    ]


def test_the_report_name_gives_gut_no_extension_to_put_a_timestamp_before() -> None:
    # `junit_xml_timestamp` in a project's .gutconfig.json makes GUT write `<name>_<time>.<ext>`,
    # by replacing "." + the extension in the whole path. A path with no dot stays as it is.
    assert "." not in GutRunner().report_path


def test_command_resolves_a_relative_project_dir_to_absolute() -> None:
    # run() sets cwd=project_dir, so a relative --path would be applied twice (Godot would look for
    # 'corpus/corpus' and abort). The --path arg must be absolute so it is cwd-independent.
    cmd = GutRunner().command("corpus")
    path_arg = cmd[cmd.index("--path") + 1]
    assert Path(path_arg).is_absolute()
    assert Path(path_arg) == Path("corpus").resolve()


def test_run_parses_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = _report(tmp_path)
    # GUT wraps its suites in <testsuites>; the parser sums the child <testsuite> elements.
    xml = '<testsuites><testsuite tests="4" failures="1" errors="0"/></testsuites>'
    patch_run(monkeypatch, runner_mod, lambda *a, **k: report.write_text(xml))

    result = GutRunner().run(str(tmp_path))

    assert (result.tests, result.failures) == (4, 1)
    assert result.failed is True


def test_run_invokes_subprocess_with_the_constructed_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Assert run() actually USES the constructed command, runs in the project dir, honours the
    # timeout, and passes check=False (GUT exits non-zero on failures — the report decides).
    report = _report(tmp_path)
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def capture(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))
        report.write_text('<testsuites><testsuite tests="1" failures="0"/></testsuites>')

    patch_run(monkeypatch, runner_mod, capture)
    runner = GutRunner(test_dir="res://t", godot="godot4", timeout=42.0)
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
            '<testsuites><testsuite tests="3" failures="0"/></testsuites>',  # baseline: passes
            '<testsuites><testsuite tests="3" failures="1"/></testsuites>',  # mutant: fails
        ]
    )

    def fake_run(*args: object, **kwargs: object) -> None:
        command = args[0]
        assert isinstance(command, list)
        if "--import" in command:
            return
        report.write_text(next(outcomes), encoding="utf-8")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    assert runner.run(str(tmp_path)).failed is False
    assert runner.run(str(tmp_path)).failed is True


def test_run_does_not_return_a_stale_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A previous mutant's (passing) report is on disk, and THIS invocation writes nothing (a Godot
    # crash / addon-load failure). It must raise, not silently return the stale passing verdict.
    report = _report(tmp_path)
    report.write_text('<testsuites><testsuite tests="9" failures="0"/></testsuites>', "utf-8")
    patch_run(monkeypatch, runner_mod, lambda *a, **k: subprocess.CompletedProcess([], 1, "", ""))

    with pytest.raises(RuntimeError, match="no report"):
        GutRunner().run(str(tmp_path))


def test_run_raises_when_no_report_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_run(monkeypatch, runner_mod, lambda *a, **k: subprocess.CompletedProcess([], 1, "", ""))
    with pytest.raises(RuntimeError, match="GUT wrote no report") as caught:
        GutRunner().run(str(tmp_path))
    assert str(caught.value).startswith(
        "GUT wrote no report at reports/gut_results. Godot may have failed to run"
    )


def test_run_surfaces_godot_output_when_no_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_run(
        monkeypatch,
        runner_mod,
        lambda *a, **k: subprocess.CompletedProcess([], 1, "", "SCRIPT ERROR: boom"),
    )
    with pytest.raises(RuntimeError, match="SCRIPT ERROR: boom"):
        GutRunner().run(str(tmp_path))


def test_run_treats_zero_tests_as_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # THE GUT-specific crash-safety guard (a false-survivor regression test). On a test-file compile
    # crash GUT writes an EMPTY <testsuites tests="0"/> and exits 0. Parsed naively that is a clean
    # zero-test pass -> the responsible mutant would be marked SURVIVED (a wrong survivor — the
    # worst failure). The adapter must instead surface tests == 0 as an execution ERROR.
    report = _report(tmp_path)

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text('<testsuites tests="0"></testsuites>', encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    with pytest.raises(RuntimeError, match="no tests"):
        GutRunner().run(str(tmp_path))


def test_zero_tests_error_for_a_parseable_zero_test_suite_surfaces_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The OTHER empty-report shape: a child <testsuite tests="0"> that DOES parse (tests == 0), so
    # this exercises the non-ValueError branch of the guard — and the error tails Godot's captured
    # output so a compile crash is diagnosable.
    report = _report(tmp_path)

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="0"/></testsuites>', encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "SCRIPT ERROR: bad script")

    patch_run(monkeypatch, runner_mod, fake_run)
    # The detail is appended after a newline, so match across it ([\s\S], not . which stops at \n).
    with pytest.raises(RuntimeError, match=r"no tests[\s\S]*SCRIPT ERROR: bad script"):
        GutRunner().run(str(tmp_path))


def test_zero_tests_on_the_baseline_run_reports_discovery_not_a_compile_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Confirmed live (GUT v9.7.1 on Godot 4.7): --tests defaults to res://test, GUT's own layout
    # puts suites in test/unit/, and -gdir does NOT recurse — so a stock GUT project collects zero
    # tests on the BASELINE run, before any mutant exists. Nothing is broken, so the compile/load
    # message is wrong there: it sends the user to debug a crash that isn't happening. The baseline
    # case must name the cause (discovery) and the flag that fixes it.
    report = _report(tmp_path)

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="0"/></testsuites>', encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    with pytest.raises(RuntimeError) as excinfo:
        GutRunner().run(str(tmp_path))
    message = str(excinfo.value)
    assert "res://test/unit" in message  # the flag value that fixes the stock layout
    assert "-gdir does not search subdirectories" in message  # why the default came up empty
    assert "res://test" in message  # the directory it actually searched
    assert "compile" not in message  # NOT the mid-run diagnosis — nothing failed to load


def test_zero_tests_after_a_healthy_baseline_keeps_the_compile_crash_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The mid-run drop-to-zero: the baseline collected tests, so discovery demonstrably works and a
    # later empty report IS the compile/load skip. That message must survive the baseline-case
    # rewording above, or the false-survivor guard loses its diagnosis.
    report = _report(tmp_path)
    counts = iter(["4", "0"])

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text(
                f'<testsuites><testsuite tests="{next(counts)}" failures="0"/></testsuites>',
                encoding="utf-8",
            )
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    assert runner.run(str(tmp_path)).passed  # baseline: 4 tests — discovery works
    with pytest.raises(RuntimeError, match="GUT ran 0 tests: a test suite failed to compile/load"):
        runner.run(str(tmp_path))


def test_run_raises_suite_timeout_on_subprocess_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A GUT run that outruns its budget surfaces as SuiteTimeout (a detection), not a leaked
    # subprocess.TimeoutExpired or a no-report RuntimeError.
    def boom(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="godot", timeout=1.0)

    patch_run(monkeypatch, runner_mod, boom)
    with pytest.raises(SuiteTimeout) as caught:
        GutRunner(timeout=1.0).run(str(tmp_path))
    assert str(caught.value) == "GUT run exceeded 1s"
    assert caught.value.seconds == 1.0  # the limit that was hit, for the message that names it


def test_run_warms_the_import_cache_once_before_the_first_suite_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On a cold checkout GUT's class_names don't resolve until Godot's --import scan writes the
    # global class cache ("Some GUT class_names have not been imported"), so the runner must warm it
    # — once — before the first suite run. Assert the --import fires first, exactly once.
    report = _report(tmp_path)
    calls: list[list[str]] = []

    def capture(*args: object, **kwargs: object) -> None:
        command = args[0]
        assert isinstance(command, list)
        calls.append(command)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="1" failures="0"/></testsuites>')

    patch_run(monkeypatch, runner_mod, capture)
    runner = GutRunner(godot="godot4")
    runner.run(str(tmp_path))
    runner.run(str(tmp_path))  # second mutant: must NOT re-import

    import_calls = [c for c in calls if "--import" in c]
    assert len(import_calls) == 1, f"expected exactly one --import warm-up, got {len(import_calls)}"
    assert calls[0] == ["godot4", "--headless", "--path", str(tmp_path.resolve()), "--import"]
    assert "--import" not in calls[1]  # the suite run follows the warm-up


def test_run_errors_when_test_count_drops_below_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # THE widening the live probe proved necessary: real GUT SKIPS a suite whose source-under-test
    # won't compile and runs the rest green (tests>0, failures=0) — a false survivor the tests==0
    # guard misses. The first (baseline) run fixes the expected count; a later run with FEWER tests
    # is that skipped suite and must ERROR, never pass. Here: baseline 5 tests, then a run with 2.
    report = _report(tmp_path)
    counts = iter(["5", "2"])

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text(
                f'<testsuites><testsuite tests="{next(counts)}" failures="0"/></testsuites>',
                encoding="utf-8",
            )
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    assert runner.run(str(tmp_path)).passed  # baseline: 5 tests, all suites loaded
    with pytest.raises(RuntimeError, match="fewer than the 5 the baseline expects"):
        runner.run(str(tmp_path))  # 2 tests -> a suite was skipped -> error, not a false survivor


def test_run_does_not_error_when_test_count_holds_at_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A healthy mutant keeps every suite loadable, so the count holds at the baseline — that must
    # NOT trip the drop guard (only a real drop does). Baseline 5 pass, then 5 with a failure ->
    # killed, not error. Guards against the drop check misfiring on the common (equal-count) case.
    report = _report(tmp_path)
    reports = iter(
        [
            '<testsuites><testsuite tests="5" failures="0"/></testsuites>',  # baseline: healthy
            '<testsuites><testsuite tests="5" failures="1"/></testsuites>',  # mutant: killed
        ]
    )

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text(next(reports), encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    assert runner.run(str(tmp_path)).passed
    assert runner.run(str(tmp_path)).failed  # 5 tests, 1 failure -> killed (no false drop-error)


def test_run_creates_the_report_directory_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GUT does not create the -gjunit_xml_file parent dir; on a fresh project (no reports/ dir) it
    # runs green but fails to export, writing no report -> "wrote no report" on every run. So run()
    # must create the parent dir first. Here the reports/ dir does NOT pre-exist; the mock writes
    # the report (which only succeeds if run() already made the dir), proving the mkdir happened.
    report = tmp_path / "reports" / "gut_results"
    assert not report.parent.exists()  # precondition: the dir is missing, as on a fresh checkout

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="2" failures="0"/></testsuites>')
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    result = GutRunner().run(str(tmp_path))
    assert report.parent.is_dir()  # run() created it before invoking GUT
    assert (result.tests, result.failed) == (2, False)


def test_run_refuses_a_report_path_that_escapes_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Proof of the fix, not just its shape: a decoy file OUTSIDE the project survives run() instead
    # of being deleted. Before the containment check, `report.unlink(missing_ok=True)` ran on
    # whatever `Path(project_dir) / report_path` resolved to, with nothing stopping report_path
    # from walking out via `../..` (or, worse, an absolute path — pathlib silently discards the
    # left side of `/` when the right side is absolute, so an absolute report_path replaced
    # project_dir entirely). A `.gdmutant.toml` in a cloned project used to be able to set
    # report-path with no --trust-config needed, making this a
    # delete-anything-on-the-victim's-machine primitive on a plain `gdmutant run` with no flags at
    # all — that config key is gone now, but the containment check stays as defense in depth even
    # though nothing public can set report_path any more.
    project = tmp_path / "project"
    project.mkdir()
    decoy = tmp_path / "decoy.txt"
    decoy.write_text("precious", encoding="utf-8")

    def fail_if_called(*args: object, **kwargs: object) -> object:
        raise AssertionError("subprocess must never run once the path check refuses")

    patch_run(monkeypatch, runner_mod, fail_if_called)
    runner = GutRunner(report_path="../decoy.txt")
    with pytest.raises(runner_mod.SourceOutsideProject, match="outside the project"):
        runner.run(str(project))
    assert decoy.read_text(encoding="utf-8") == "precious"  # never touched


def test_run_refuses_an_absolute_report_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The other escape route: pathlib's `/` discards the left operand entirely when the right side
    # is absolute, so `Path(project_dir) / "/etc/passwd"`-shaped input bypassed containment even
    # though it contains no `..`.
    project = tmp_path / "project"
    project.mkdir()
    decoy = tmp_path / "decoy.txt"
    decoy.write_text("precious", encoding="utf-8")

    def fail_if_called(*args: object, **kwargs: object) -> object:
        raise AssertionError("subprocess must never run once the path check refuses")

    patch_run(monkeypatch, runner_mod, fail_if_called)
    runner = GutRunner(report_path=str(decoy))
    with pytest.raises(runner_mod.SourceOutsideProject, match="outside the project"):
        runner.run(str(project))
    assert decoy.read_text(encoding="utf-8") == "precious"


def test_run_warns_but_does_not_error_when_test_count_rises_above_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # THE non-determinism canary — symmetric to the drop guard above. A legitimate mutant can never
    # raise the collected test count ABOVE the healthy baseline (a mutation cannot add test files),
    # so a later run reporting MORE tests deterministically proves the baseline undercounted: suite
    # collection is non-deterministic. That must surface as a run-level WARNING (run_warning), NOT a
    # per-mutant error — flipping the mutant to error would false-error on benign flakiness. Here:
    # baseline 3 tests, then a run of 5. The mutant must still be a PASS, and the canary must fire.
    report = _report(tmp_path)
    counts = iter(["3", "5"])

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text(
                f'<testsuites><testsuite tests="{next(counts)}" failures="0"/></testsuites>',
                encoding="utf-8",
            )
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    assert runner.run(str(tmp_path)).passed  # baseline: 3 tests
    assert runner.run(str(tmp_path)).passed  # 5 tests -> a PASS, never an error (the key assertion)
    warning = runner.run_warning()
    assert warning is not None  # the canary fired
    assert "non-deterministic" in warning
    assert "per-suite baseline tracking" in warning  # names the deferred widening it triggers


def test_run_warning_is_silent_when_test_count_is_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stable suite never trips the canary: run_warning stays None across equal-count runs, so it
    # cannot cry wolf on a healthy environment (guards the > baseline branch from misfiring).
    report = _report(tmp_path)

    def fake_run(*args: object, **kwargs: object) -> object:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text('<testsuites><testsuite tests="4" failures="0"/></testsuites>')
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    runner.run(str(tmp_path))  # baseline: 4
    runner.run(str(tmp_path))  # 4 again -> no rise, no canary
    assert runner.run_warning() is None


def test_gut_runner_satisfies_the_protocol() -> None:
    assert isinstance(GutRunner(), Runner)


def test_which_runners_can_select_test_files_and_which_cannot() -> None:
    """The seam ``--coverage-analysis per-file`` is refused on, pinned where both sides can be seen
    at once. The exit-code runner deliberately does not satisfy it: an exit code cannot say which
    tests ran, so it gets the "no coverage" verdict and nothing more (docs/decisions/0017)."""
    assert isinstance(GutRunner(), FileSelecting)
    assert isinstance(GdUnit4Runner(), FileSelecting)
    assert not isinstance(CommandRunner(command=["true"]), FileSelecting)
    # It is still a marker runner, which is what `--coverage-analysis all` needs.
    assert isinstance(CommandRunner(command=["true"]), MarkerRunnable)


def test_gut_runner_satisfies_the_run_warning_protocol() -> None:
    # GUT surfaces the non-determinism canary via the optional RunWarning contract, so the CLI can
    # emit it generically (isinstance) without naming the framework.
    assert isinstance(GutRunner(), RunWarning)


# --- per-file test selection (docs/decisions/0017, step 3) ---------------------------------------


def test_a_file_list_replaces_gdir_one_flag_per_file(tmp_path: Path) -> None:
    """GUT takes a chosen list as one ``-gtest=`` per file, in the order given. The reverse marker
    pass depends on that order, so the flags keep it."""
    proj = tmp_path / "proj"
    proj.mkdir()
    cmd = GutRunner(godot="godot4").command(str(proj), files=["res://t/b.gd", "res://t/a.gd"])
    assert "-gdir=res://test" not in cmd
    assert cmd[cmd.index("-s") + 2 : cmd.index("-s") + 4] == [
        "-gtest=res://t/b.gd",
        "-gtest=res://t/a.gd",
    ]


def test_the_marker_run_names_the_window_hook_only_once_one_is_installed(tmp_path: Path) -> None:
    """``--coverage-analysis all`` installs no hook, and its marker run must keep the command it
    always had. Only a run that selects test files adds GUT's pre-run script."""
    proj = tmp_path / "proj"
    proj.mkdir()
    recorder = proj / "_gdmutant"
    recorder.mkdir()
    runner = GutRunner(godot="godot4")
    assert not any(flag.startswith("-gpre_run_script") for flag in runner.command(str(proj)))
    assert not any(
        flag.startswith("-gpre_run_script") for flag in runner.command(str(proj), markers=True)
    )
    runner.install_windows(str(proj), "_gdmutant")
    assert "-gpre_run_script=res://_gdmutant/gut_windows.gd" in runner.command(
        str(proj), markers=True
    )
    # A mutant run is not a marker run, so it never carries the hook.
    assert not any(flag.startswith("-gpre_run_script") for flag in runner.command(str(proj)))


def test_install_windows_writes_a_hook_that_listens_to_guts_own_signals(tmp_path: Path) -> None:
    recorder = tmp_path / "_gdmutant"
    recorder.mkdir()
    GutRunner().install_windows(str(tmp_path), "_gdmutant")
    source = (recorder / "gut_windows.gd").read_text(encoding="utf-8")
    assert source.startswith("extends GutHookScript")
    assert "gut.start_script.connect" in source
    assert "gut.end_script.connect" in source
    # `path`, not `get_full_name()`: GUT runs every inner class of a test script as a suite of its
    # own, and `get_full_name()` appends that class. The file is what a selection can hand back.
    assert "_GdmMarks.begin_file(str(script_obj.path))" in source
    assert "get_full_name()" not in source.replace("`get_full_name()`", "")  # only in the comment
    assert "_GdmMarks.end_file()" in source


def test_the_window_hook_runs_the_projects_own_pre_run_hook(tmp_path: Path) -> None:
    """The live self-test (`-k gut`) runs this hook in Godot. This pins its text where no Godot
    runs: the config file it reads, that it waits for the project's hook, and that it stops GUT,
    naming the hook, when it cannot load it or when the hook itself asked to stop."""
    recorder = tmp_path / "_gdmutant"
    recorder.mkdir()
    GutRunner().install_windows(str(tmp_path), "_gdmutant")
    source = (recorder / "gut_windows.gd").read_text(encoding="utf-8")
    assert "\tgut.end_script.connect(_on_end_script)\n\tawait _run_project_hook()\n" in source
    assert "\t_project_hook.gut = gut\n\tawait _project_hook.run()\n" in source
    # GUT gets the project's instance before the hook runs, and something else holds this one.
    assert (
        '\tgut.set_meta("_gdmutant_window_hook", self)\n'
        "\tgut._pre_run_script_instance = _project_hook\n"
        "\t_project_hook.gut = gut\n"
    ) in source
    refused, stopped = re.findall(r"\tpush_error\((.*)\)\n", source)
    assert source.count("\t\tabort()\n\t\treturn\n") == 1
    assert refused == '"gdmutant could not load the project\'s GUT pre-run hook " + path'
    assert stopped == '"the project\'s GUT pre-run hook " + path + " stopped the run"'
    assert source.count('"res://.gutconfig.json"') == 2
    assert 'config["pre_run_script"]' in source
    parser.parse(source)


def _baseline_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reports: list[str]
) -> GutRunner:
    """A GUT runner whose successive runs read `reports`, one per invocation."""
    report = _report(tmp_path)
    pending = iter(reports)

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        command = args[0]
        assert isinstance(command, list)
        if "--import" not in command:
            report.write_text(next(pending), encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    return GutRunner()


_BASELINE_XML = (
    "<testsuites>"
    '<testsuite name="test/unit/a.gd" tests="3" failures="0"/>'
    '<testsuite name="test/unit/b.gd" tests="2" failures="0"/>'
    "</testsuites>"
)


def test_the_drop_guard_measures_a_selected_run_against_the_files_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every selected run has fewer tests than the whole suite, so a guard that compared against
    the whole suite's count would error on every one of them."""
    runner = _baseline_then(
        tmp_path,
        monkeypatch,
        [_BASELINE_XML, '<testsuites><testsuite name="test/unit/a.gd" tests="3"/></testsuites>'],
    )
    assert runner.run(str(tmp_path)).tests == 5
    assert runner.run_selected(str(tmp_path), ["res://test/unit/a.gd"]).tests == 3


def test_a_skipped_suite_inside_a_selected_run_is_still_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard is rescaled, not removed: GUT skipping one of the two chosen files still shows up
    as fewer tests than those two files have between them."""
    runner = _baseline_then(
        tmp_path,
        monkeypatch,
        [_BASELINE_XML, '<testsuites><testsuite name="test/unit/a.gd" tests="3"/></testsuites>'],
    )
    runner.run(str(tmp_path))
    with pytest.raises(RuntimeError, match="fewer than the 5 the 2 test files it was given"):
        runner.run_selected(str(tmp_path), ["res://test/unit/a.gd", "res://test/unit/b.gd"])


_INNER_CLASS_XML = (
    "<testsuites>"
    '<testsuite name="test/unit/a.gd" tests="3" failures="0"/>'
    '<testsuite name="test/unit/a.gd.TestOne" tests="2" failures="0"/>'
    '<testsuite name="test/unit/a.gd.TestTwo" tests="4" failures="0"/>'
    '<testsuite name="test/unit/b.gd" tests="1" failures="0"/>'
    "</testsuites>"
)


def test_an_inner_class_suites_tests_count_toward_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GUT runs every inner class of a test script as a suite of its own, and names it
    ``file.gd.TestThing`` in the report. A selection names the file, so running that one file must
    be expected to produce all nine of its tests, not the three the plain suite has."""
    runner = _baseline_then(
        tmp_path,
        monkeypatch,
        [
            _INNER_CLASS_XML,
            "<testsuites>"
            '<testsuite name="test/unit/a.gd" tests="3"/>'
            '<testsuite name="test/unit/a.gd.TestOne" tests="2"/>'
            '<testsuite name="test/unit/a.gd.TestTwo" tests="4"/>'
            "</testsuites>",
        ],
    )
    assert runner.run(str(tmp_path)).tests == 10
    assert runner.run_selected(str(tmp_path), ["res://test/unit/a.gd"]).tests == 9


def test_a_suite_the_report_does_not_name_gets_an_empty_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nameless suite must not be read as a file called something else: the drop guard keys on
    the name, and an invented one would be a file no selection ever asks for."""
    runner = _baseline_then(
        tmp_path,
        monkeypatch,
        ['<testsuites><testsuite tests="2" failures="0"/></testsuites>'],
    )
    (suite,) = runner.run(str(tmp_path)).suites
    assert suite.name == ""


@pytest.mark.parametrize(
    ("reported", "file"),
    [
        ("test/unit/test_x.gd", "res://test/unit/test_x.gd"),
        ("test/unit/test_x.gd.TestThing", "res://test/unit/test_x.gd"),
        # Nothing a directory is called may take part in the decision. These are the shapes two
        # earlier versions of this got wrong: a directory holding `.gd`, one holding `.gd.`, and
        # one that is the only `.gd.` in the whole name because the suite has no inner class.
        ("test/v1.gd_legacy/test_x.gd", "res://test/v1.gd_legacy/test_x.gd"),
        ("test/v1.gd_legacy/test_x.gd.TestThing", "res://test/v1.gd_legacy/test_x.gd"),
        ("test/v1.gd.legacy/test_x.gd", "res://test/v1.gd.legacy/test_x.gd"),
        ("test/v1.gd.legacy/test_x.gd.TestThing", "res://test/v1.gd.legacy/test_x.gd"),
        ("test/x.gd/test_y.gd", "res://test/x.gd/test_y.gd"),
        ("test/x.gd/test_y.gd.TestThing", "res://test/x.gd/test_y.gd"),
        ("test/x.gd.old/test_y.gd.TestThing", "res://test/x.gd.old/test_y.gd"),
        # A file that really is called `x.gd.gd`, which is legal if unlikely.
        ("test/x.gd.gd", "res://test/x.gd.gd"),
        ("test/x.gd.gd.TestThing", "res://test/x.gd.gd"),
        # And a name that is no path at all keeps itself, dots included.
        ("Some Suite", "res://Some Suite"),
        ("weird.name", "res://weird.name"),
        # The case that proves only the last segment is read: a final segment with no `.gd` in it
        # at all, under a directory that has one. Reading the whole name would cut at the
        # directory's dot and answer `test/v1.gd`.
        ("test/v1.gd.legacy/Some Suite", "res://test/v1.gd.legacy/Some Suite"),
    ],
)
def test_which_file_a_report_name_belongs_to(reported: str, file: str) -> None:
    """Cutting at the first `.gd` would end a path inside a directory name, and every file under
    that directory would be filed as one no selection ever asks for, which makes the drop guard
    quietly more forgiving there rather than louder.

    GUT writes no `package` attribute, so the second argument is always the empty string here."""
    assert runner_mod._gut_reported_file(reported, "") == file


def test_a_files_suites_are_counted_together_not_overwritten() -> None:
    """A file's tests are the sum of every suite the report files under it. Keeping only the last
    one would make the drop guard expect fewer tests than the file really has, and read the rest as
    a suite GUT had skipped."""

    def suite(name: str, tests: int) -> ReportedSuite:
        # `file` is what the parser fills from `_gut_reported_file` while the report is read, so a
        # test that built it by hand here would be checking its own arithmetic rather than the
        # runner's. Route it through the same function the parser uses.
        return ReportedSuite(name, tests, file=runner_mod._gut_reported_file(name, ""))

    assert runner_mod._tests_per_file(
        [
            suite("test/unit/a.gd", 3),
            suite("test/unit/a.gd.One", 2),
            suite("test/unit/a.gd.Two", 4),
            suite("test/unit/b.gd", 1),
        ]
    ) == {"res://test/unit/a.gd": 9, "res://test/unit/b.gd": 1}


def test_a_report_name_that_is_not_a_gdscript_path_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A framework that names a suite some other way keeps that name, so the guard simply never
    matches it and stays out of the way instead of inventing a file."""
    runner = _baseline_then(
        tmp_path,
        monkeypatch,
        [
            '<testsuites><testsuite name="Some Suite" tests="4" failures="0"/></testsuites>',
            '<testsuites><testsuite name="Some Suite" tests="4" failures="0"/></testsuites>',
        ],
    )
    assert runner.run(str(tmp_path)).tests == 4
    assert runner.run_selected(str(tmp_path), ["res://Some Suite"]).tests == 4


def test_a_selected_file_the_baseline_never_reported_only_lowers_the_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown file cannot turn a healthy run into an error. It can only make the guard more
    forgiving, which fails toward slower rather than toward a lost verdict."""
    runner = _baseline_then(
        tmp_path,
        monkeypatch,
        [_BASELINE_XML, '<testsuites><testsuite name="test/unit/c.gd" tests="1"/></testsuites>'],
    )
    runner.run(str(tmp_path))
    assert runner.run_selected(str(tmp_path), ["res://test/unit/c.gd"]).tests == 1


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
        GutRunner().run(str(tmp_path))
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
        GutRunner().run(str(tmp_path))
    assert _PARSE_ERROR.strip() in str(failed.value)
    assert "something else" not in str(failed.value)


def test_a_failed_run_quotes_the_stderr_script_error_when_both_streams_have_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_stdout = "SCRIPT ERROR: Invalid call. Nonexistent function 'f'.\n"
    patch_run(monkeypatch, runner_mod, _fails(on_stdout, _PARSE_ERROR))
    with pytest.raises(RuntimeError) as failed:
        GutRunner().run(str(tmp_path))
    assert _PARSE_ERROR.strip() in str(failed.value)
    assert "Nonexistent function" not in str(failed.value)


def test_a_zero_test_run_quotes_an_early_script_error_however_much_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _report(tmp_path)
    patch_run(
        monkeypatch, runner_mod, _reports_zero_tests(report, "", _PARSE_ERROR + _LATER_OUTPUT)
    )
    with pytest.raises(RuntimeError, match=r"found no tests") as failed:
        GutRunner().run(str(tmp_path))
    assert _PARSE_ERROR.strip() in str(failed.value)


def test_a_failed_run_without_a_script_error_quotes_the_end_of_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = "".join(f"WARNING: line {n}\n" for n in range(200))
    patch_run(monkeypatch, runner_mod, _fails("Godot Engine v4\n", stderr))
    with pytest.raises(RuntimeError) as failed:
        GutRunner().run(str(tmp_path))
    assert str(failed.value).endswith(":\n" + stderr.strip()[-1000:])


def test_a_failed_run_quotes_at_most_the_start_of_a_long_script_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = "SCRIPT ERROR: " + "x" * 3000
    patch_run(monkeypatch, runner_mod, _fails("", error + "\n"))
    with pytest.raises(RuntimeError) as failed:
        GutRunner().run(str(tmp_path))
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
        GutRunner().run(str(tmp_path))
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
        GutRunner().run(str(tmp_path))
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
    result = GutRunner().run(str(tmp_path))
    assert _names(result.uncompiled) == ["turn_order.gd", "test_turn_order.gd"]


def test_a_compile_error_is_found_after_another_and_before_a_flood(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(_LATE_IN_A_FLOOD) - _LATE_IN_A_FLOOD.index("turn_order.gd") > 2 * 4000
    patch_run(monkeypatch, runner_mod, _fails("", _LATE_IN_A_FLOOD))
    with pytest.raises(CompileFailed) as failed:
        GutRunner().run(str(tmp_path))
    assert _names(failed.value.files) == ["other.gd", "turn_order.gd", "test_turn_order.gd"]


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
    ],
    ids=["empty", "repeated", "warning", "no script", "no message", "split", "both"],
)
def test_the_scripts_godot_says_did_not_compile(stdout: str, stderr: str, named: list[str]) -> None:
    project = Path("/project")
    errors = runner_mod._CompileErrors(project)
    bounded_output(1, stdout, stderr, lines=errors.stream)
    assert errors.scripts() == tuple(str(project / name) for name in named)


def test_a_drop_below_the_baseline_names_the_scripts_that_did_not_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GUT skips a test script that did not compile, and its report counts fewer tests.
    report = _report(tmp_path)
    counts = iter(["4", "2"])

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "--import" in args[0]:  # type: ignore[operator]
            return subprocess.CompletedProcess([], 0, "", "")
        report.write_text(
            f'<testsuites><testsuite tests="{next(counts)}" failures="0"/></testsuites>',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess([], 0, "", "")

    patch_run(monkeypatch, runner_mod, fake_run)
    runner = GutRunner()
    assert runner.run(str(tmp_path)).passed
    patch_run(monkeypatch, runner_mod, _with_output(fake_run, _DID_NOT_COMPILE))
    with pytest.raises(CompileFailed, match="GUT ran 2 tests") as failed:
        runner.run(str(tmp_path))
    assert _names(failed.value.files) == ["turn_order.gd", "test_turn_order.gd"]


def _with_output(
    fake: Callable[..., subprocess.CompletedProcess[str]], stderr: str
) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        done = fake(*args, **kwargs)
        return subprocess.CompletedProcess(done.args, done.returncode, done.stdout, stderr)

    return run
