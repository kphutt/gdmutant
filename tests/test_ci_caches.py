"""ci.yml's download caches, and the gdUnit4 dogfood step they feed, stay wired the safe way.

The self-test workers cache two downloads: each pinned addon archive, and the object store of the
gdUnit4 clone the dogfood reads. A cache only replaces the network: the script that reads it checks
it exactly as it checks a download (a tree hash for an addon, ``git fsck`` for the clone). So the
wiring pinned here is what keeps that true: the key comes from the script's own pins, the restore
is exact (no fallback key that could hand back another pin's files), the install or build step
always runs the check, and the save runs only on a miss and only after that check passed.

The dogfood step itself must never be skipped: it has no ``if:`` and is pointed at the clone the
build step made, so a missing clone fails the test (``tests/dogfood_clone.py``) instead of
skipping it. publish.yml, which ships, uses no cache at all.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
RESTORE = "actions/cache/restore@"
SAVE = "actions/cache/save@"


def _workflow(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return loaded


CI = _workflow("ci.yml")


def _steps(job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = CI["jobs"][job]["steps"]
    return steps


def _index(steps: list[dict[str, Any]], match: Any) -> int:
    (found,) = [i for i, step in enumerate(steps) if match(step)]
    return found


def _first_pytest(steps: list[dict[str, Any]]) -> int:
    return min(i for i, s in enumerate(steps) if "pytest" in str(s.get("run", "")))


#: (job, the command whose `--print-cache-key` names the cache, the step that checks and installs,
#: the cached folder). One row per cache.
CACHES = [
    (
        "selftest-godot-run",
        "python scripts/install_gdunit4.py",
        'python scripts/install_gdunit4.py --cache-dir "$RUNNER_TEMP/addon-cache"',
        "${{ runner.temp }}/addon-cache",
    ),
    (
        "selftest-gut-run",
        "python scripts/install_gut.py",
        'python scripts/install_gut.py --cache-dir "$RUNNER_TEMP/addon-cache"',
        "${{ runner.temp }}/addon-cache",
    ),
    (
        "selftest-godot-run",
        "python scripts/fetch_gdunit4_tags.py",
        "python scripts/fetch_gdunit4_tags.py"
        ' --objects "$RUNNER_TEMP/gdunit4-objects" --clone "$RUNNER_TEMP/gdunit4-clone"',
        "${{ runner.temp }}/gdunit4-objects",
    ),
]


@pytest.mark.parametrize(("job", "command", "check", "path"), CACHES)
def test_each_cache_is_keyed_on_the_pins_checked_on_a_hit_and_saved_only_after_the_check(
    job: str, command: str, check: str, path: str
) -> None:
    steps = _steps(job)
    key_at = _index(steps, lambda s: s.get("run", "").startswith(f'echo "key=$({command} '))
    key_step = steps[key_at]
    wanted = f'echo "key=$({command} --print-cache-key)" >> "$GITHUB_OUTPUT"'
    assert key_step["run"].strip() == wanted
    key = f"${{{{ steps.{key_step['id']}.outputs.key }}}}"

    restore_at = _index(
        steps,
        lambda s: str(s.get("uses", "")).startswith(RESTORE) and s["with"]["path"] == path,
    )
    restore = steps[restore_at]
    # Exact match only: a fallback key could restore files made for another pin.
    assert restore["with"] == {"path": path, "key": key}

    check_at = _index(steps, lambda s: s.get("run", "").strip() == check)
    assert "if" not in steps[check_at] and not steps[check_at].get("continue-on-error")

    save_at = _index(
        steps, lambda s: str(s.get("uses", "")).startswith(SAVE) and s["with"]["path"] == path
    )
    save = steps[save_at]
    assert save["with"] == {"path": path, "key": key}
    assert save["if"] == f"steps.{restore['id']}.outputs.cache-hit != 'true'"

    assert key_at < restore_at < check_at < save_at < _first_pytest(steps)


def test_the_cache_actions_use_the_one_pin_the_repo_already_trusts() -> None:
    """mutation.yml already pins actions/cache; this file must not bring a second copy of it."""
    pins = set()
    for name in ("ci.yml", "mutation.yml"):
        for job in _workflow(name)["jobs"].values():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                if uses.startswith("actions/cache"):
                    pins.add(uses.split("@", 1)[1])
    assert len(pins) == 1, pins


def test_publish_downloads_fresh_and_uses_no_cache() -> None:
    text = (WORKFLOWS / "publish.yml").read_text(encoding="utf-8")
    assert "actions/cache" not in text and "--cache-dir" not in text


def test_the_dogfood_runs_against_the_built_clone_and_cannot_be_skipped() -> None:
    steps = _steps("selftest-godot-run")
    run_at = _index(steps, lambda s: "tests/test_dogfood_gdunit4.py" in str(s.get("run", "")))
    step = steps[run_at]
    assert step["run"].strip() == "uv run pytest tests/test_dogfood_gdunit4.py -v --no-cov"
    assert step["env"] == {"GDMUTANT_GDUNIT4_CLONE": "${{ runner.temp }}/gdunit4-clone"}
    assert "if" not in step and not step.get("continue-on-error")
    build_at = _index(steps, lambda s: "fetch_gdunit4_tags.py --objects" in str(s.get("run", "")))
    assert build_at < run_at
    # No matrix cell may skip it: the job runs it in every cell, with no condition on the cell.
    assert "if" not in steps[build_at]


def test_the_path_filter_wakes_the_workers_for_every_script_they_run() -> None:
    (filter_step,) = [s for s in CI["jobs"]["secret-scan"]["steps"] if s.get("id") == "filter"]
    paths = yaml.safe_load(filter_step["with"]["filters"])["godot"]
    for script in (
        "scripts/_addon_install.py",
        "scripts/install_gdunit4.py",
        "scripts/install_gut.py",
        "scripts/fetch_gdunit4_tags.py",
    ):
        assert script in paths, script
