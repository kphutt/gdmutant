"""Tests for `scripts/check_mutmut_progress.py` (GM-10).

Run 41665692646 counted surviving mutants as killed partway through, and reported 464 survivors
where a clean replay of the same commit (run 41710733775) found 901. The job still went green. The
check fails the sweep when the survivor count stays flat across a long stretch of mutants.

The two real runs are fixtures here, reduced to the progress lines where the survivor count changes
(see the header of each file). Their longest flat stretches, measured from the full logs, are 1611
mutants (2691 to 4302) and 320 (4910 to 5230). The limit, 640, is twice the clean run's stretch.

Loaded by path, like the other gate-script tests: scripts/ has no __init__.py.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
_SCRIPT = REPO / "scripts" / "check_mutmut_progress.py"
_spec = importlib.util.spec_from_file_location("check_mutmut_progress", _SCRIPT)
assert _spec and _spec.loader
progress = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(progress)

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_FAULTY = _FIXTURES / "mutmut_progress_faulty_run_41665692646.txt"
_CLEAN = _FIXTURES / "mutmut_progress_clean_run_41710733775.txt"

# The emoji mutmut prints: killed, no tests, timeout, suspicious, survived, skipped, mystery.
_LINE = (
    "⠙ {done}/7730  \U0001f389 {killed} \U0001fae5 1  ⏰ 0  \U0001f914 0  "
    "\U0001f641 {survived}  \U0001f507 0  \U0001f9d9 0"
)


def _fixture_points(path: Path) -> list[tuple[int, int]]:
    points = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or not line.strip():
            continue
        done, survived = line.split()
        points.append((int(done), int(survived)))
    return points


def _log(points: list[tuple[int, int]], sep: str = "\n") -> str:
    return sep.join(_LINE.format(done=d, killed=d - s, survived=s) for d, s in points) + sep


def _flat(length: int, *, before: int = 0) -> list[tuple[int, int]]:
    """Progress that gains one survivor, then none for `length` mutants, then ends."""
    return [(0, 0), (before, 1), (before + length, 1)]


# --- parse_progress ------------------------------------------------------------------------------


def test_parse_reads_done_and_survived_from_a_real_progress_line() -> None:
    line = (
        "⠙ 7730/7730  \U0001f389 7254 \U0001fae5 1  ⏰ 11  \U0001f914 0  "
        "\U0001f641 464  \U0001f507 0  \U0001f9d9 0"
    )
    assert progress.parse_progress(line) == [(7730, 464)]


def test_parse_splits_the_carriage_return_updates_mutmut_writes_to_a_pipe() -> None:
    points = [(0, 0), (1, 0), (2, 1)]
    assert progress.parse_progress(_log(points, sep="\r")) == points


def test_parse_skips_lines_that_are_not_progress() -> None:
    text = "generating mutants\n" + _log([(5, 2)]) + "done.\n"
    assert progress.parse_progress(text) == [(5, 2)]


def test_parse_of_no_progress_is_empty() -> None:
    assert progress.parse_progress("") == []


# --- longest_flat_stretch ------------------------------------------------------------------------


def test_stretch_is_measured_from_the_first_line_at_a_survivor_count() -> None:
    assert progress.longest_flat_stretch([(0, 0), (10, 0), (30, 1), (50, 1), (60, 2)]) == (
        20,
        30,
        50,
    )


def test_stretch_of_the_run_end_counts() -> None:
    assert progress.longest_flat_stretch([(0, 0), (5, 1), (905, 1)]) == (900, 5, 905)


def test_a_new_survivor_resets_the_stretch() -> None:
    # 500 flat, a survivor, then 500 flat: no stretch is longer than 500.
    points = [(0, 0), (500, 0), (501, 1), (1001, 1)]
    assert progress.longest_flat_stretch(points)[0] == 500


def test_equal_stretches_report_the_first() -> None:
    points = [(0, 0), (100, 0), (101, 1), (201, 1)]
    assert progress.longest_flat_stretch(points) == (100, 0, 100)


def test_the_first_line_is_where_the_first_stretch_starts() -> None:
    assert progress.longest_flat_stretch([(100, 0), (700, 0)]) == (600, 100, 700)


def test_stretch_of_no_points_is_zero() -> None:
    assert progress.longest_flat_stretch([])[0] == 0


def test_measured_stretches_of_the_two_real_runs() -> None:
    assert progress.longest_flat_stretch(_fixture_points(_FAULTY)) == (1611, 2691, 4302)
    assert progress.longest_flat_stretch(_fixture_points(_CLEAN)) == (320, 4910, 5230)


# --- the limit -----------------------------------------------------------------------------------


def test_limit_is_twice_the_clean_runs_longest_stretch() -> None:
    assert progress.FLAT_STRETCH_LIMIT == 2 * 320 == 640


def test_faulty_run_trips_the_check() -> None:
    assert progress.check(_log(_fixture_points(_FAULTY))) is not None


def test_clean_run_passes_the_check() -> None:
    assert progress.check(_log(_fixture_points(_CLEAN))) is None


def test_a_stretch_of_exactly_the_limit_trips() -> None:
    assert progress.check(_log(_flat(640))) is not None


def test_a_stretch_one_under_the_limit_passes() -> None:
    assert progress.check(_log(_flat(639))) is None


def test_the_message_names_the_stretch_and_the_limit() -> None:
    message = progress.check(_log(_flat(700, before=100)))
    assert message is not None
    assert "700" in message and "640" in message
    assert "100" in message and "800" in message


def test_a_flat_start_before_the_first_survivor_counts() -> None:
    # No survivor at all for 700 mutants from the first line.
    assert progress.check(_log([(0, 0), (700, 0)])) is not None


# --- main: a gate must fail on empty or missing input --------------------------------------------


def test_main_passes_on_a_clean_log(tmp_path: Path) -> None:
    log = tmp_path / "mutmut-run.log"
    log.write_text(_log(_fixture_points(_CLEAN)), encoding="utf-8")
    assert progress.main([str(log)]) == 0


def test_main_fails_on_a_faulty_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "mutmut-run.log"
    log.write_text(_log(_fixture_points(_FAULTY)), encoding="utf-8")
    assert progress.main([str(log)]) == 1
    assert "::error::" in capsys.readouterr().out


def test_main_fails_on_a_log_with_no_progress_lines(tmp_path: Path) -> None:
    log = tmp_path / "mutmut-run.log"
    log.write_text("mutmut printed nothing useful\n", encoding="utf-8")
    assert progress.main([str(log)]) == 1


def test_main_fails_on_a_missing_log(tmp_path: Path) -> None:
    assert progress.main([str(tmp_path / "absent.log")]) == 1


def test_main_fails_on_an_empty_log(tmp_path: Path) -> None:
    log = tmp_path / "mutmut-run.log"
    log.write_text("", encoding="utf-8")
    assert progress.main([str(log)]) == 1


# --- the workflow wiring -------------------------------------------------------------------------


def test_mutation_workflow_runs_the_check_right_after_mutmut_run() -> None:
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "mutation.yml").read_text("utf-8"))
    steps = workflow["jobs"]["shard"]["steps"]
    names = [step.get("name", "") for step in steps]
    run_at = next(i for i, n in enumerate(names) if n.startswith("Run mutmut"))
    check = steps[run_at + 1]
    assert "scripts/check_mutmut_progress.py --shard" in check["run"]
    assert "mutmut-run.log" in check["run"]
    assert check.get("if") == steps[run_at].get("if")  # whenever mutmut ran


def test_the_shard_limit_is_used_with_the_flag(tmp_path: Path) -> None:
    party, frown = "\U0001f389", "\U0001f641"
    stop = progress.FLAT_STRETCH_LIMIT
    lines = [f"{d}/9000  {party} 1  {frown} 0" for d in range(0, stop, 10)]
    log = tmp_path / "shard.log"
    log.write_text("\n".join(lines), encoding="utf-8")
    flat = stop - 10
    assert flat >= progress.SHARD_FLAT_STRETCH_LIMIT  # long enough to trip only the shard limit
    assert progress.main([str(log)]) == 0
    assert progress.main(["--shard", str(log)]) == 1
    assert progress.main(["--shard"]) == 2
