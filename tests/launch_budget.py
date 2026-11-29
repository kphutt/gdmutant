"""Count the processes the test suite starts, and the gdmutant runs the live suite makes.

This is the counting half of the two work-count guards in `tests/test_speed_budget.py` and
`tests/test_selftest_live.py`. A suite that does more work shows it as more processes, and a count
does not jitter the way a timed run does, so a slowdown that comes from doing more work fails a
check instead of waiting for someone to notice a slower CI step.

Counting uses a Python audit hook (`sys.addaudithook`), not a patched `subprocess.Popen`. A test
that swaps `subprocess.Popen` or `subprocess.run` for a fake starts no process and is rightly not
counted, and no test can undo the hook by restoring what it patched.

The state lives here, not in `conftest.py` or a test module, for the reason `template_cache.py`
gives: mutmut runs several pytest sessions in one process and pytest imports `conftest.py` again
for each. This module is imported by its bare name, so the process has one counter and one hook,
and `start_session` clears the counter for each new session.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

#: The audit events that mean this process just started another one. `subprocess.Popen` is raised
#: by `run`, `call`, `check_output` and asyncio's subprocesses alike; `os.system` does not go
#: through `Popen`, so it has its own event.
LAUNCH_EVENTS = frozenset({"subprocess.Popen", "os.system"})

#: Where a launch made while no test is running is booked: collection, or a hook between tests.
OUTSIDE = "<outside any test>"

#: The test files that need a real Godot or a GdUnit4 checkout and skip without one. What they
#: start depends on the machine, so the suite's ratchet never counts them; the live suite has its
#: own guard, on gdmutant runs, in `tests/test_selftest_live.py`.
ENV_GATED = frozenset(
    {
        "test_selftest_live.py",
        "test_selftest_parallel_determinism.py",
        "test_dogfood_gdunit4.py",
    }
)


def is_gdmutant(argv: Sequence[Any]) -> bool:
    """Whether a command line runs gdmutant itself: ``python -m gdmutant...`` or the installed
    ``gdmutant`` script."""
    words = [
        os.fsdecode(word) if isinstance(word, bytes | os.PathLike) else str(word) for word in argv
    ]
    if any(
        flag == "-m" and module.split(".")[0] == "gdmutant"
        for flag, module in zip(words, words[1:], strict=False)
    ):
        return True
    # Split on both separators, so a Windows path reads the same on every platform.
    return bool(words) and re.split(r"[\\/]", words[0])[-1].lower() in ("gdmutant", "gdmutant.exe")


class LaunchCounter:
    """Processes started, and gdmutant runs made, booked against the test that was running."""

    def __init__(self) -> None:
        self.current = OUTSIDE
        self.launches: Counter[str] = Counter()
        self.gdmutant_runs: Counter[str] = Counter()

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        """The audit hook. Every audit event in the process comes through here, so the common
        case, an event that is not a launch, costs one set lookup."""
        if event not in LAUNCH_EVENTS:
            return
        self.launches[self.current] += 1
        if event == "subprocess.Popen" and is_gdmutant(_argv(args)):
            self.gdmutant_runs[self.current] += 1

    def count_gdmutant_run(self) -> None:
        """Book one in-process gdmutant run (an engine call, which starts no gdmutant process)."""
        self.gdmutant_runs[self.current] += 1

    def start_session(self) -> None:
        self.current = OUTSIDE
        self.launches.clear()
        self.gdmutant_runs.clear()

    def total(self, exclude: Iterable[str] = ENV_GATED) -> int:
        """Every launch so far, less those booked against a test in one of the `exclude` files."""
        skip = frozenset(exclude)
        return sum(n for test, n in self.launches.items() if node_file(test) not in skip)


def _argv(args: tuple[Any, ...]) -> list[str]:
    """The command line of a `subprocess.Popen` audit event: ``(executable, args, cwd, env)``.

    `args` is a list on POSIX, but on Windows the event is raised after `subprocess` has already
    joined the list into one command-line string, so a string is split back into its words."""
    command = args[1] if len(args) > 1 else ()
    if isinstance(command, bytes):
        command = os.fsdecode(command)
    if isinstance(command, str):
        try:
            return [word.strip('"') for word in shlex.split(command, posix=False)]
        except ValueError:  # an unbalanced quote: no words to trust
            return [command]
    return [
        os.fsdecode(word) if isinstance(word, bytes | os.PathLike) else str(word)
        for word in command or ()
    ]


def node_file(nodeid: str) -> str:
    """The file name a pytest node id points into (``tests/test_x.py::test_y`` -> ``test_x.py``)."""
    return Path(nodeid.split("::")[0]).name


def mutation_copy(rootdir: Path) -> bool:
    """Whether this run is in a mutation tool's copy of the tree rather than a real checkout:
    mutmut's ``mutants/`` or one of poodle's ``.poodle-temp/run-N/`` (AGENTS.md, recurring bug
    three). A mutant there that starts fewer processes, with every test still passing, would
    otherwise be killed by the ratchet instead of being reported as the survivor it is."""
    root = rootdir.resolve()
    return root.name == "mutants" or root.parent.name == ".poodle-temp"


def over_or_stale(count: int, ratchet: int, margin: int, what: str, where: str) -> str | None:
    """Why `count` breaks its `ratchet`, or None when it does not.

    Over the ratchet by any amount fails. Under it by more than `margin` fails too, because a
    ratchet left high is room for the next regression to hide in; `where` names the constant to
    lower. Under it by up to `margin` passes."""
    if count > ratchet:
        return (
            f"{what}: {count}, over the committed {ratchet} by {count - ratchet}. Something now "
            f"does more work than it did. Cut it, or, if the new work is worth its time, raise "
            f"{where} with a new log line that says why"
        )
    if count < ratchet - margin:
        return (
            f"{what}: {count}, under the committed {ratchet} by {ratchet - count}, more than the "
            f"margin of {margin}. Lower {where} to {count} with a new log line, so the saving "
            f"cannot be spent again unseen"
        )
    return None


def top(counts: Counter[str], n: int = 8) -> str:
    """The `n` tests that started the most, one per line, for a failure message."""
    return "\n".join(f"  {count:5d}  {test}" for test, count in counts.most_common(n))


COUNTER = LaunchCounter()
sys.addaudithook(COUNTER.audit)
