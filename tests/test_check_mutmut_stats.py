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
    path.write_text(json.dumps({**FAILED_BASELINE, "killed": 1, "total": 1}), encoding="utf-8")
    # The `.meta` files sit in the stats file's own directory and hold every mutant it counts.
    (tmp_path / "x.py.meta").write_text(
        json.dumps({"exit_code_by_key": {"x.x_f__mutmut_1": 1}}), encoding="utf-8"
    )
    assert stats_check.main([str(path)]) == 0
    assert "Score" in capsys.readouterr().out


def test_the_workflow_runs_this_script_and_not_an_inline_check() -> None:
    workflow = (REPO / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8")
    assert "scripts/check_mutmut_stats.py" in workflow
    assert "total == 0" not in workflow.replace("`total == 0`", "")


# --- pending (ADR-0024, rollout step 1) ----------------------------------------------------------

_shards_spec = importlib.util.spec_from_file_location(
    "mutmut_shards", REPO / "scripts" / "mutmut_shards.py"
)
assert _shards_spec and _shards_spec.loader
shards = importlib.util.module_from_spec(_shards_spec)
_shards_spec.loader.exec_module(shards)

#: The merged stats of the sweep on `main` in CI run 46432870391: every mutant has a verdict, so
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


def _sweep(root: Path, codes: dict[str, int | None], stats: dict[str, int]) -> Path:
    """A merged sweep's `mutants/`: one `.meta` file holding `codes`, and the stats file."""
    meta = root / "mutants" / "gdmutant" / "x.py.meta"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"exit_code_by_key": codes}), encoding="utf-8")
    path = root / "mutants" / "mutmut-cicd-stats.json"
    path.write_text(json.dumps(stats), encoding="utf-8")
    return path


def _codes(killed: int, survived: int, **other: int | None) -> dict[str, int | None]:
    codes: dict[str, int | None] = {f"x.x_f__mutmut_k{i}": 1 for i in range(killed)}
    codes.update({f"x.x_f__mutmut_s{i}": 0 for i in range(survived)})
    codes.update({f"x.x_f__mutmut_{name}": code for name, code in other.items()})
    return codes


def test_a_pending_survivor_lowers_the_score_as_not_killed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 90 killed, 10 survived, and one mutant with no verdict: pending. Leaving it out scores
    # 90.0%; counting it as not killed scores 90 / 101.
    stats = {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 101}
    path = _sweep(tmp_path, _codes(90, 10, held=None), stats)
    assert stats_check.main([str(path)]) == 0
    text = capsys.readouterr().out
    assert "**Score:** at least 89.1%" in text
    assert "90 killed / 101 killable or pending" in text
    assert "**1 pending** counted as not killed" in text
    left_out, _ = stats_check.summarize(stats)
    assert "**Score:** 90.0%" in left_out
    assert float(text.split("at least ")[1].split("%")[0]) < 90.0


def test_a_type_check_kill_is_not_pending_and_both_summaries_agree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # mutmut 3.8.1 adds a mutant its type check caught (exit 37) to `total`, but its stats file
    # has no bucket for it. It has a verdict, so it is not pending, in either script.
    stats = {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 101}
    path = _sweep(tmp_path, _codes(90, 10, typed=37), stats)
    assert stats_check.main([str(path)]) == 0
    text = capsys.readouterr().out
    assert "pending" not in text.lower() and "at least" not in text
    assert "**Score:** 90.0%  (90 killed / 100 killable)" in text

    names = list(_codes(90, 10, typed=37))
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    plan = {
        "format": shards.PLAN_FORMAT,
        "stage": "cold",
        "source": "test",
        "deferred": [],
        "mutants": {n: {"shard": 0, "stage": "cold", "class": "new", "cost": 1.0} for n in names},
        "shards": [{"id": 0, "cost": 1.0, "mutants": len(names)}],
    }
    (plan_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    assert shards.cmd_summary(plan_dir, tmp_path) == 0
    assert "**Pending: 0**" in capsys.readouterr().out
    assert stats_check.pending_count(path) == len(shards.pending_mutants(tmp_path)) == 0


def test_a_pending_sweep_says_its_score_is_a_lower_bound_not_for_the_notes_or_a_badge() -> None:
    text, _ = stats_check.summarize({**SWEEP_46432870391, "total": 8951 + 5}, pending=5)
    assert text == (
        "## Mutation testing (mutmut) \N{EM DASH} advisory\n\n"
        "- **Score:** at least 88.2%  (7769 killed / 8813 killable or pending, with **5 pending** "
        "counted as not killed)\n"
        "- **Pending:** 5 mutant(s) have no verdict from this sweep, so the score is a lower "
        "bound. Copy no number from this sweep into the notes, the README or a badge.\n"
        "- **Survivors:** 1039 \N{EM DASH} documented equivalents in `docs/mutation-testing.md`\n"
    )


def test_nothing_pending_prints_exactly_what_the_last_sweep_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The same counts read both ways: with every mutant judged, the summary is byte for byte the
    # one run 46432870391 printed, and only a mutant with no verdict turns it into a lower bound.
    judged = _sweep(tmp_path / "judged", _codes(8950, 1), SWEEP_46432870391)
    assert stats_check.main([str(judged)]) == 0
    assert capsys.readouterr().out == SWEEP_46432870391_SUMMARY
    held = _sweep(tmp_path / "held", _codes(8950, 0, held=None), SWEEP_46432870391)
    assert stats_check.main([str(held)]) == 0
    assert "at least" in capsys.readouterr().out


def test_pending_alone_still_scores_and_a_failed_baseline_is_not_pending() -> None:
    # Only "no tests" and pending: nothing killed, so the lower bound is 0, not "n/a".
    text, code = stats_check.summarize({**FAILED_BASELINE, "no_tests": 5}, pending=2)
    assert code == 0 and "at least 0.0%" in text and "**2 pending**" in text
    # Every mutant without a verdict is a failed baseline, never a sweep that is all pending.
    text, code = stats_check.summarize(FAILED_BASELINE, pending=7730)
    assert code == 1 and "pending" not in text


def test_no_meta_files_beside_the_stats_file_prints_no_score_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Nothing to count pending from: a score here could hide pending survivors, so none is shown.
    path = tmp_path / "mutants" / "mutmut-cicd-stats.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps({**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 101}),
        encoding="utf-8",
    )
    assert stats_check.main([str(path)]) == 1
    out = capsys.readouterr().out
    assert "SCORE UNVERIFIED" in out and "**101 mutants**" in out and "hold **0**" in out
    assert "**Score:**" not in out


def test_meta_files_that_miss_a_mutant_the_stats_count_print_no_score_and_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stats = {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 101}
    path = _sweep(tmp_path, _codes(90, 10), stats)  # 100 mutants in the `.meta` files, not 101
    assert stats_check.main([str(path)]) == 1
    out = capsys.readouterr().out
    assert "SCORE UNVERIFIED" in out and "hold **100**" in out and "**Score:**" not in out


def test_meta_files_are_read_from_the_stats_files_own_directory_whatever_its_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The stats file need not sit in a directory called `mutants`: its `.meta` files are the ones
    # beside it, never `<its grandparent>/mutants`, which may be missing or another tree's.
    out_dir = tmp_path / "out"
    meta = out_dir / "gdmutant" / "x.py.meta"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"exit_code_by_key": _codes(90, 10, held=None)}), encoding="utf-8")
    path = out_dir / "stats.json"
    path.write_text(
        json.dumps({**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 101}),
        encoding="utf-8",
    )
    assert stats_check.pending_count(path) == 1
    assert stats_check.main([str(path)]) == 0
    assert "**Score:** at least 89.1%" in capsys.readouterr().out
