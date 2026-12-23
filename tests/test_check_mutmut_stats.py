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


# Spelled out, not read from the script: these are the keys mutmut writes in its stats file.
@pytest.mark.parametrize(
    "bucket",
    [
        "killed",
        "survived",
        "no_tests",
        "skipped",
        "suspicious",
        "timeout",
        "segfault",
        "check_was_interrupted_by_user",
    ],
)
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
#: What the script prints for that sweep now. Its own summary said 8808 killable and did not name
#: the interrupted mutant.
SWEEP_46432870391_SUMMARY = (
    "## Mutation testing (mutmut) \N{EM DASH} advisory\n\n"
    "- **Score:** 88.2%  (7769 killed / 8809 killable)\n"
    "- **Survivors:** 1039 \N{EM DASH} documented equivalents in `docs/mutation-testing.md`\n"
    "- **Interrupted:** 1 mutant(s) ended with the test run interrupted (pytest exit 2), not "
    "with a failed test. The score counts each as not killed. Look into each one, since the "
    "mutant may have caused it:\n"
    "  - `x.x_f__mutmut_stopped`\n"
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
    # mutmut 3.10.0 adds a mutant its type check caught (exit 37) to `total`, but its stats file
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


def test_nothing_pending_prints_a_whole_sweeps_summary_with_no_lower_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The same counts read both ways: with every mutant judged, the summary of run 46432870391 has
    # no lower bound, and only a mutant with no verdict turns it into one.
    judged = _sweep(tmp_path / "judged", _codes(8949, 1, stopped=2), SWEEP_46432870391)
    assert stats_check.main([str(judged)]) == 0
    assert capsys.readouterr().out == SWEEP_46432870391_SUMMARY
    held = _sweep(tmp_path / "held", _codes(8950, 0, held=None), SWEEP_46432870391)
    assert stats_check.main([str(held)]) == 0
    assert "at least" in capsys.readouterr().out


def test_an_interrupted_mutant_counts_as_not_killed_and_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 90 killed, 10 survived, 2 interrupted: 90 / 102, where leaving them out would score 90.0%.
    stats = {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 102}
    stats["check_was_interrupted_by_user"] = 2
    path = _sweep(tmp_path, _codes(90, 10, zz=2, held=2), stats)
    assert stats_check.main([str(path)]) == 0  # advisory: it never fails the sweep
    assert capsys.readouterr().out == (
        "## Mutation testing (mutmut) \N{EM DASH} advisory\n\n"
        "- **Score:** 88.2%  (90 killed / 102 killable)\n"
        "- **Survivors:** 10 \N{EM DASH} documented equivalents in `docs/mutation-testing.md`\n"
        "- **Interrupted:** 2 mutant(s) ended with the test run interrupted (pytest exit 2), not "
        "with a failed test. The score counts each as not killed. Look into each one, since the "
        "mutant may have caused it:\n"
        "  - `x.x_f__mutmut_held`\n"
        "  - `x.x_f__mutmut_zz`\n"
    )


def test_an_interrupted_mutant_and_a_pending_one_both_lower_the_score() -> None:
    stats = {**FAILED_BASELINE, "killed": 90, "survived": 8, "check_was_interrupted_by_user": 1}
    text, _ = stats_check.summarize(stats, pending=1, interrupted=["x.x_f__mutmut_1"])
    assert "at least 90.0%" in text and "90 killed / 100 killable or pending" in text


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


# --- the sweep's timeout cap (GM-47) --------------------------------------------------------------

#: The 20 mutants that timed out in run 46432870391, before #452 turned most hangs into fast kills,
#: with the exit code each one's `.meta` file holds.
TIMEOUTS_46432870391 = {
    "gdmutant.engine.loop.x__join_workers__mutmut_4": 36,
    **{f"gdmutant.engine.loop.x__run_pool__mutmut_{n}": 36 for n in (4, 46, 49, 52, 59)},
    **{f"gdmutant.engine.loop.x__run_pool__mutmut_{n}": 36 for n in (124, 125, 149, 154)},
    **{f"gdmutant.engine.loop.x__run_pool__mutmut_{n}": 36 for n in (157, 158)},
    **{f"gdmutant.engine.loop.x__run_pool__mutmut_{n}": -24 for n in (156, 159, 162)},
    "gdmutant.engine.loop.x__wait_for_load_capacity__mutmut_3": -24,
    "gdmutant.engine.loop.x__wait_for_load_capacity__mutmut_4": -24,
    "gdmutant.engine.runner.x__wait_bounded__mutmut_34": 36,
    "gdmutant.engine.runner.x_run_bounded__mutmut_11": 36,
    "gdmutant.engine.runner.x\N{LATIN LETTER LATERAL CLICK}_StreamTail"
    "\N{LATIN LETTER LATERAL CLICK}_feed__mutmut_59": 36,
}
#: The `_run_pool` mutants that timed out in runs 46521594173 (the first three) and 46617833248
#: (all four), two sweeps of the same commit, 176cbd4.
_POOL = [f"gdmutant.engine.loop.x__run_pool__mutmut_{n}" for n in (149, 154, 49, 59)]


def _timed_out_sweep(root: Path, timeouts: dict[str, int]) -> Path:
    """A merged sweep of 8951 mutants, as run 46432870391 has them, but with `timeouts` as its
    timed-out mutants and every other verdict a kill or a survivor."""
    rest = 8951 - len(timeouts)
    codes = {**_codes(rest - 1039, 1039), **timeouts}
    stats = {
        **FAILED_BASELINE,
        "killed": rest - 1039,
        "survived": 1039,
        "timeout": len(timeouts),
        "total": 8951,
    }
    return _sweep(root, codes, stats)


def test_replaying_the_20_timeouts_before_452_fails_the_sweep_and_names_each(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The sweep leg's regression, through the command mutation.yml runs: run 46432870391's 20
    timeouts are over the cap, so the job fails, with the score still printed."""
    assert len(TIMEOUTS_46432870391) == 20
    assert stats_check.main([str(_timed_out_sweep(tmp_path, TIMEOUTS_46432870391))]) == 1
    out = capsys.readouterr().out
    assert out.startswith("## Mutation testing (mutmut) \N{EM DASH} TIMEOUTS OVER THE CAP\n\n")
    assert "advisory" not in out
    assert "**Score:**" in out
    assert "- **Timeouts:** 20, and the cap is 3, so this job fails." in out
    assert "adding a line to `TIMEOUTS_LOG`" in out
    for name in TIMEOUTS_46432870391:
        assert f"  - `{name}`\n" in out


def test_one_timeout_over_the_cap_fails_and_the_cap_itself_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Runs 46617833248 (4 timeouts) and 46521594173 (3), both at 176cbd4.
    assert stats_check.TIMEOUT_CAP == 3
    four = _timed_out_sweep(tmp_path / "four", dict.fromkeys(_POOL, -24))
    assert stats_check.main([str(four)]) == 1
    assert "**Timeouts:** 4, and the cap is 3, so this job fails" in capsys.readouterr().out
    three = _timed_out_sweep(tmp_path / "three", dict.fromkeys(_POOL[:3], -24))
    assert stats_check.main([str(three)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("## Mutation testing (mutmut) \N{EM DASH} advisory\n\n")
    assert "- **Timeouts:** 3, and the cap is 3:\n" in out and "fails" not in out
    assert "".join(f"  - `{n}`\n" for n in sorted(_POOL[:3])) in out


def test_a_sweep_with_no_timeouts_prints_no_timeout_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert stats_check.main([str(_timed_out_sweep(tmp_path, {}))]) == 0
    assert "Timeouts" not in capsys.readouterr().out


@pytest.mark.parametrize("code", [36, -24, 24, 152, 255])
def test_every_exit_code_mutmut_calls_a_timeout_counts(code: int) -> None:
    codes: dict[str, int | None] = {"a": code, "b": 1, "c": 0, "d": None, "e": 37, "f": 33}
    assert stats_check.timed_out(codes) == ["a"]


def test_the_cap_reads_the_exit_codes_not_the_stats_files_bucket() -> None:
    """The stats bucket can say nothing (an old or changed mutmut file without it) while the
    `.meta` files hold the timeouts; the count comes from the files, so it still fails."""
    stats = {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 104}
    del stats["timeout"]
    text, code = stats_check.summarize(stats, 0, ["a", "b", "c", "d"])
    assert code == 1 and "**Timeouts:** 4" in text


def test_meta_files_that_disagree_with_the_stats_fail_as_unverified_even_over_the_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 4 timeouts and 100 other mutants in the `.meta` files, but the stats file counts 105.
    codes = {**_codes(90, 10), **dict.fromkeys(_POOL, -24)}
    path = _sweep(tmp_path, codes, {**FAILED_BASELINE, "killed": 90, "survived": 10, "total": 105})
    assert stats_check.main([str(path)]) == 1
    out = capsys.readouterr().out
    assert "SCORE UNVERIFIED" in out and "Timeouts" not in out


def test_the_summary_step_fails_with_the_checks_status_after_writing_both_summaries() -> None:
    """The step keeps going after a failed check, to write the shard summary, so it must still
    end with the check's status, or a sweep over the timeout cap would pass."""
    import yaml

    workflow = yaml.safe_load(
        (REPO / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8")
    )
    (step,) = [
        s
        for s in workflow["jobs"]["merge"]["steps"]
        if s.get("name") == "Summarize the mutation score"
    ]
    lines = [line for line in step["run"].splitlines() if line and not line.startswith("#")]
    assert lines[-4:] == [
        "status=0",
        'uv run python scripts/check_mutmut_stats.py >> "$GITHUB_STEP_SUMMARY" || status=$?',
        'uv run python scripts/mutmut_shards.py summary plan/shards . >> "$GITHUB_STEP_SUMMARY"',
        'exit "$status"',
    ]


def test_the_cap_is_the_last_line_of_its_log() -> None:
    log = (("2026-12-04", 3, "First cap here."), ("2026-12-05", 5, "Accepted two more."))
    assert stats_check.cap_of(log) == 5
    assert stats_check.TIMEOUT_CAP == stats_check.cap_of(stats_check.TIMEOUTS_LOG) == 3


def test_a_stats_file_with_no_total_is_unverified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Outcomes, but no `total` and no `.meta` files: nothing was checked against anything.
    path = tmp_path / "stats.json"
    stats = {k: v for k, v in FAILED_BASELINE.items() if k != "total"}
    path.write_text(json.dumps({**stats, "killed": 90, "survived": 10}), encoding="utf-8")
    assert stats_check.main([str(path)]) == 1
    out = capsys.readouterr().out
    assert "SCORE UNVERIFIED" in out
    assert "mutmut's stats file has no `total`" in out and "(they hold **0**)" in out
    assert "counts **" not in out
