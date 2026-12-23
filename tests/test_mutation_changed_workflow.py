"""mutation-changed.yml runs the local changed-line mutation check on a runner, whole and read-only.

It must stay the same check as the local one (`scripts/check_mutation_baseline.py`) with only the
cap lifted, must see `origin/main` to know which lines changed, and must fail when nothing was
tested.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
DOC: dict[Any, Any] = yaml.safe_load((WORKFLOWS / "mutation-changed.yml").read_text("utf-8"))
(JOB,) = DOC["jobs"].values()
STEPS: list[dict[str, Any]] = JOB["steps"]


def test_it_is_manual_and_read_only() -> None:
    # PyYAML reads the bare key `on` as the boolean True.
    assert DOC[True] == {"workflow_dispatch": None}
    assert DOC["permissions"] == {"contents": "read"}
    assert "permissions" not in JOB


def test_it_runs_the_local_check_uncapped_against_the_whole_history() -> None:
    (checkout,) = [s for s in STEPS if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert checkout["with"]["fetch-depth"] == 0
    (check,) = [s for s in STEPS if "check_mutation_baseline" in str(s.get("run", ""))]
    assert check["run"] == (
        "uv run python scripts/check_mutation_baseline.py --max-mutants 100000"
        " | tee mutation-changed.log"
    )
    assert check["shell"] == "bash"  # GitHub adds pipefail only when the shell is named


def test_the_time_limit_leaves_room_for_a_large_change() -> None:
    # The script prints the survivors only when poodle ends, so a run cut off by the limit lists
    # none. GitHub ends a job on its own runners at 360 minutes.
    assert JOB["timeout-minutes"] == 350


def test_a_run_that_tested_no_mutant_fails() -> None:
    assert STEPS[-1]["run"] == 'grep "Testing found" mutation-changed.log'
    assert not any("continue-on-error" in s or "if" in s for s in STEPS)


def test_its_actions_use_the_pins_mutation_yml_uses() -> None:
    sweep = yaml.safe_load((WORKFLOWS / "mutation.yml").read_text("utf-8"))
    trusted = {s.get("uses") for job in sweep["jobs"].values() for s in job["steps"]}
    assert {s["uses"] for s in STEPS if "uses" in s} <= trusted
