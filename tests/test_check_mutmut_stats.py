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
    text, code = stats_check.summarize({**FAILED_BASELINE, "killed": 90, "survived": 10})
    assert code == 0
    assert "90.0%" in text
    assert "Survivors:** 10" in text


@pytest.mark.parametrize("bucket", stats_check.OUTCOME_BUCKETS)
def test_one_recorded_mutant_in_any_bucket_is_enough(bucket: str) -> None:
    assert stats_check.summarize({**FAILED_BASELINE, bucket: 1})[1] == 0


def test_a_sweep_with_nothing_scorable_has_no_score_but_is_not_a_failure() -> None:
    text, code = stats_check.summarize({**FAILED_BASELINE, "no_tests": 5})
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
