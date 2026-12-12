"""The live self-test's two checks that the non-determinism canary never fired.

`GutRunner` raises its canary when a run collects more tests than the healthy baseline, which a
real mutant cannot cause. The runner reports it as a warning, so no test fails on it by itself, and
pytest hides the output of a passing test, so no CI log shows it. The live self-test calls these
two checks instead, so a run where the canary fires is a failed run.

This file needs no Godot, so `tests/test_canary_check.py` can test both checks in a plain
`uv run pytest`, which the live file (skipped without a Godot binary) cannot.
"""

from __future__ import annotations

import re

from gdmutant.engine.runner import Runner, RunWarning

#: The one line `GutRunner.run_warning` prints to stderr, matched by its opening only. Another
#: warning on stderr (the "all mutants survived" one) or any other text never matches it.
_CANARY_LINE = re.compile(r"^warning: test collection was non-deterministic.*$", re.MULTILINE)


def assert_no_canary(runner: Runner) -> None:
    """Fail with the canary's own message if `runner`, after a run in this process, reports it."""
    warning = runner.run_warning() if isinstance(runner, RunWarning) else None
    assert warning is None, f"the non-determinism canary fired in-process: {warning}"


def assert_no_canary_on_stderr(stderr: str) -> None:
    """Fail with the canary's own line if a gdmutant subprocess printed it to `stderr`."""
    found = _CANARY_LINE.search(stderr)
    assert found is None, f"the non-determinism canary fired in a subprocess: {found and found[0]}"
