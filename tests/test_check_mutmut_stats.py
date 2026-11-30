"""`scripts/check_mutmut_stats.py` fails a sweep that tested no mutants, however many it generated.

The sweep went green for two weeks while testing nothing: it checked `total == 0`, but mutmut's
`total` counts generated mutants too, and a failed baseline leaves every one of them "not checked".
"""

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_mutmut_stats", REPO / "scripts" / "check_mutmut_stats.py"
)
assert _spec and _spec.loader
stats_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stats_check)

#: What mutmut writes after a failed baseline: every generated mutant is counted, none has a result.
FAILED_BASELINE = {
    "killed": 0,
    "survived": 0,
    "total": 7730,
    "no_tests": 0,
    "skipped": 0,
    "suspicious": 0,
    "timeout": 0,
    "check_was_interrupted_by_user": 0,
    "segfault": 0,
}


def test_generated_but_untested_mutants_fail() -> None:
    text, code = stats_check.summarize(FAILED_BASELINE)
    assert code == 1
    assert "BASELINE FAILED" in text
    assert "7730 generated" in text


def test_no_stats_file_fails() -> None:
    assert stats_check.summarize(None)[1] == 1


def test_a_finished_sweep_passes_and_reports_its_score() -> None:
    # `total` counts every mutant, so a finished sweep's total is the sum of its outcomes.
    text, code = stats_check.summarize(
        {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 100}
    )
    assert code == 0
    assert "90.0%" in text and "at least" not in text
    assert "Survivors:** 10" in text


@pytest.mark.parametrize("bucket", stats_check.OUTCOME_BUCKETS)
def test_one_recorded_mutant_in_any_bucket_is_enough(bucket: str) -> None:
    assert stats_check.summarize({**FAILED_BASELINE, bucket: 1})[1] == 0


def test_a_sweep_with_nothing_scorable_has_no_score_but_is_not_a_failure() -> None:
    text, code = stats_check.summarize({**FAILED_BASELINE, "no_tests": 5, "total": 5})
    assert code == 0
    assert "n/a" in text


def test_main_reads_the_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "stats.json"
    assert stats_check.main([str(path)]) == 1  # no file
    path.write_text(json.dumps({**FAILED_BASELINE, "killed": 1}), encoding="utf-8")
    assert stats_check.main([str(path)]) == 0
    assert "Score" in capsys.readouterr().out


def test_the_workflow_runs_this_script_and_not_an_inline_check() -> None:
    workflow = (REPO / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8")
    assert "scripts/check_mutmut_stats.py" in workflow
    assert "total == 0" not in workflow.replace("`total == 0`", "")


# --- pending (ADR-0024, rollout step 1) ----------------------------------------------------------

#: The merged stats of the sweep on `main` in CI run 46432870391: every mutant has an outcome, so
#: nothing is pending, and the summary below is the one that run printed.
SWEEP_46432870391 = {
    "killed": 7769,
    "survived": 1039,
    "total": 8951,
    "no_tests": 122,
    "skipped": 0,
    "suspicious": 0,
    "timeout": 20,
    "check_was_interrupted_by_user": 1,
    "segfault": 0,
}
SWEEP_46432870391_SUMMARY = (
    "## Mutation testing (mutmut) \N{EM DASH} advisory\n\n"
    "- **Score:** 88.2%  (7769 killed / 8808 killable)\n"
    "- **Survivors:** 1039 \N{EM DASH} documented equivalents in `docs/mutation-testing.md`\n"
)


def test_a_pending_survivor_lowers_the_score_as_not_killed() -> None:
    # 90 killed, 10 survived, and one more mutant counted in `total` with no outcome: pending.
    # Leaving it out scores 90.0%; counting it as not killed scores 90 / 101.
    left_out, _ = stats_check.summarize(
        {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 100}
    )
    text, code = stats_check.summarize(
        {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 101}
    )
    assert code == 0
    assert "90.0%" in left_out
    assert "**Score:** at least 89.1%" in text
    assert "90 killed / 101 killable or pending" in text
    assert "**1 pending** counted as not killed" in text
    printed = float(text.split("at least ")[1].split("%")[0])
    assert printed < float(left_out.split("**Score:** ")[1].split("%")[0])


def test_a_pending_sweep_says_its_score_is_a_lower_bound_not_for_the_notes_or_a_badge() -> None:
    text, _ = stats_check.summarize({**SWEEP_46432870391, "total": 8951 + 5})
    assert text == (
        "## Mutation testing (mutmut) \N{EM DASH} advisory\n\n"
        "- **Score:** at least 88.2%  (7769 killed / 8813 killable or pending, with **5 pending** "
        "counted as not killed)\n"
        "- **Pending:** 5 mutant(s) have no verdict from this sweep, so the score is a lower "
        "bound. Copy no number from this sweep into the notes, the README or a badge.\n"
        "- **Survivors:** 1039 \N{EM DASH} documented equivalents in `docs/mutation-testing.md`\n"
    )


def test_nothing_pending_prints_exactly_what_the_last_sweep_printed() -> None:
    # The same counts read both ways: with nothing pending the summary is byte for byte the one
    # run 46432870391 printed, and only a pending mutant turns it into a lower bound.
    assert stats_check.summarize(SWEEP_46432870391) == (SWEEP_46432870391_SUMMARY, 0)
    pending, _ = stats_check.summarize({**SWEEP_46432870391, "total": 8951 + 1})
    assert pending != SWEEP_46432870391_SUMMARY and "at least" in pending


def test_pending_alone_still_scores_and_a_failed_baseline_is_not_pending() -> None:
    # Only "no tests" and pending: nothing killed, so the lower bound is 0, not "n/a".
    text, code = stats_check.summarize({**FAILED_BASELINE, "no_tests": 5, "total": 7})
    assert code == 0 and "at least 0.0%" in text and "**2 pending**" in text
    # Every mutant "not checked" is a failed baseline, never a sweep that is all pending.
    text, code = stats_check.summarize(FAILED_BASELINE)
    assert code == 1 and "pending" not in text
