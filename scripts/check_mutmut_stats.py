#!/usr/bin/env python3
"""Summarize the mutmut sweep for the job summary, and fail when it tested no mutants at all.

mutmut's `total` is every mutant it generated, tested or not. A mutant it never ran has exit code
`None`, which mutmut files under "not checked" and still adds to `total`. So `total == 0` is
never true after a sweep that generated mutants, even one whose baseline failed and tested none of
them. That is how the sweep went green while testing nothing from 2026-11-14 on. The right
question is how many mutants got an outcome, and the stats file spells those out one bucket at a
time. "Not checked" is the part of `total` those buckets leave over.

In a sweep that tested some mutants, a mutant with no exit code is **pending** (ADR-0024): it has
no verdict from this sweep, and no older one is shown in its place. The sharded merge fails unless
every mutant the plan scheduled has a verdict, so only a mutant the plan deferred is left without
one. The count comes from the `.meta` files under the stats file's own directory, through the
same function the merge summary uses (`mutmut_shards.pending_of`), and not from `total` less the
buckets:
mutmut 3.10.0 adds a mutant its type check caught (exit 37) to `total` but writes no bucket for it.
Leaving pending mutants out of the score would raise it whenever they hide survivors, so the score
counts each one as not killed, killed / (killed + survived + pending), and calls it a lower
bound ("at least") with the pending count beside it. With nothing pending or interrupted that is
killed / (killed + survived), printed exactly as it was before pending existed.

Those `.meta` files must hold exactly the mutants `total` counts (mutmut's `total` is the number
of mutants in them). When they are missing or hold a different number, the pending count cannot be
trusted, so no score is printed and the script fails rather than show a score that may be too high.

The sweep's speed guard (GM-47) is a count from the same `.meta` files: the mutants whose verdict is
a timeout, by the plan's one table of exit codes (`mutmut_shards.class_of`). Each one held its
runner until a time limit stopped it, so more of them means more work, and the sweep fails when
there are more than the cap, the last line of `TIMEOUTS_LOG`. The summary names each one.

A mutant whose test run was interrupted (pytest exit 2) counts as not killed too, and the summary
names it. The run stopped without an ordinary test failure, and the mutant may still have caused
that, so a named one is worth looking into. It does not fail the sweep, because which test runs
first can decide between exit 1 and exit 2 for the same mutant.

Usage: python scripts/check_mutmut_stats.py [mutants/mutmut-cicd-stats.json]
Prints the Markdown summary, and exits 1 when no mutant has an outcome, there is no stats file, the
`.meta` files beside it hold a different number of mutants than it counts, or more mutants timed
out than `TIMEOUTS_LOG` allows.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

#: The buckets in mutmut's stats file that mean "mutmut ran this mutant and recorded an outcome".
OUTCOME_BUCKETS = (
    "killed",
    "survived",
    "no_tests",
    "skipped",
    "suspicious",
    "timeout",
    "segfault",
    "check_was_interrupted_by_user",
)

DEFAULT_STATS = Path("mutants/mutmut-cicd-stats.json")

#: Every change to the sweep's timeout cap, oldest first: the date, the most timeouts a sweep may
#: have and still pass, and why. The last line is the cap. Accepting more timeouts means adding a
#: line here that says why, so the reason is recorded where the number lives.
TIMEOUTS_LOG: tuple[tuple[str, int, str], ...] = (
    (
        "2026-12-04",
        3,
        "First cap, the sweep's budget of at most 3 timeouts. Sweeps before #452 had 20 (run "
        "46432870391); after it they had 0 to 4, all _run_pool mutants, and the three sweeps "
        "since #461 had 0 (runs 47418049697, 47423729511 and 47428907839).",
    ),
)


#: The exit code mutmut calls "check was interrupted by user": pytest stopped without an ordinary
#: test failure. A `KeyboardInterrupt` a test let out does this, and so does an import error in a
#: test file under `-x`.
INTERRUPTED_CODE = 2


def cap_of(log: tuple[tuple[str, int, str], ...]) -> int:
    """The cap a timeout log sets: its last line's."""
    return log[-1][1]


TIMEOUT_CAP = cap_of(TIMEOUTS_LOG)


def _shards() -> ModuleType:
    """`mutmut_shards.py` beside this script, which holds the one definition of pending."""
    spec = importlib.util.spec_from_file_location(
        "mutmut_shards", Path(__file__).resolve().parent / "mutmut_shards.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_codes(stats_path: Path) -> dict[str, int | None]:
    """Each mutant's exit code, from the `.meta` files under the stats file's own directory (the
    `mutants/` directory mutmut writes both into)."""
    codes: dict[str, int | None] = _shards().mutant_codes(stats_path.parent)
    return codes


def timed_out(codes: dict[str, int | None]) -> list[str]:
    """The mutants whose verdict is a timeout, by the plan's classes (`mutmut_shards.class_of`)."""
    class_of = _shards().class_of
    return sorted(n for n, c in codes.items() if class_of(c) == "timeout")


def interrupted_runs(codes: dict[str, int | None]) -> list[str]:
    """The mutants whose test run was interrupted (`INTERRUPTED_CODE`)."""
    return sorted(n for n, c in codes.items() if c == INTERRUPTED_CODE)


def recorded(stats: dict[str, int]) -> int:
    """How many mutants got an outcome, by the stats file's buckets."""
    return sum(stats.get(bucket, 0) for bucket in OUTCOME_BUCKETS)


def pending_count(stats_path: Path) -> int:
    """How many mutants have no verdict, from the `.meta` files under the stats file's directory."""
    return len(_shards().pending_of(read_codes(stats_path)))


def unverified(stats: dict[str, int], counted: int) -> tuple[str, int]:
    """The failure when the `.meta` files hold a different number of mutants than `total` counts.
    mutmut's `total` is the number of mutants in its `.meta` files, so a different count means the
    files are missing, from another tree or half written, and a pending count read from them could
    be too low. A score then could be too high, so none is printed, and the job fails."""
    if "total" in stats:
        found = (
            f"mutmut's stats file counts **{stats['total']} mutants**, but the `.meta` files "
            f"beside it hold **{counted}**"
        )
    else:
        found = (
            "mutmut's stats file has no `total`, so nothing says how many mutants the `.meta` "
            f"files beside it should hold (they hold **{counted}**)"
        )
    return (
        "## Mutation testing (mutmut) \N{EM DASH} SCORE UNVERIFIED\n\n"
        f"{found}, so the number of pending mutants cannot be known and no score is printed. This "
        "job fails: a score read from missing or mismatched results could be higher than the "
        "truth.\n",
        1,
    )


def summarize(
    stats: dict[str, int] | None,
    pending: int = 0,
    timeouts: list[str] | None = None,
    interrupted: list[str] | None = None,
) -> tuple[str, int]:
    """The summary text and the exit code for one stats file's contents (None: no file), with
    `pending` mutants that have no verdict (`pending_count`), the mutants `timeouts` names
    (`timed_out`) and the ones `interrupted` names (`interrupted_runs`)."""
    stats = stats or {}
    timeouts = timeouts or []
    interrupted = interrupted or []
    if recorded(stats) == 0:
        generated = stats.get("total", 0)
        return (
            "## Mutation testing (mutmut) \N{EM DASH} BASELINE FAILED\n\n"
            f"mutmut tested **0 mutants** ({generated} generated, none run) \N{EM DASH} the suite "
            "does not run cleanly unmutated, so no score exists. This job fails for real here, on "
            "purpose: a baseline failure means the tool produced no signal at all, which is not "
            "something to average away as an advisory score.\n",
            1,
        )
    killed, survived = stats.get("killed", 0), stats.get("survived", 0)
    scored = killed + survived + pending + len(interrupted)
    score = f"{100 * killed / scored:.1f}%" if scored else "n/a"
    if pending:
        score_lines = (
            f"- **Score:** at least {score}  ({killed} killed / {scored} killable or pending, "
            f"with **{pending} pending** counted as not killed)\n"
            f"- **Pending:** {pending} mutant(s) have no verdict from this sweep, so the score is "
            "a lower bound. Copy no number from this sweep into the notes, the README or a "
            "badge.\n"
        )
    else:
        score_lines = f"- **Score:** {score}  ({killed} killed / {scored} killable)\n"
    body = score_lines + (
        f"- **Survivors:** {survived} \N{EM DASH} documented equivalents in "
        "`docs/mutation-testing.md`\n"
    )
    if interrupted:
        body += (
            f"- **Interrupted:** {len(interrupted)} mutant(s) ended with the test run interrupted "
            f"(pytest exit {INTERRUPTED_CODE}), not with a failed test. The score counts each as "
            "not killed. Look into each one, since the mutant may have caused it:\n"
        ) + "".join(f"  - `{name}`\n" for name in interrupted)
    over = len(timeouts) > TIMEOUT_CAP
    if timeouts:
        body += f"- **Timeouts:** {len(timeouts)}, and the cap is {TIMEOUT_CAP}"
        if over:
            body += (
                ", so this job fails. Each one held its runner until a time limit stopped it. "
                "Make these mutants fail fast, or accept more by adding a line to `TIMEOUTS_LOG` "
                "in `scripts/check_mutmut_stats.py` that says why"
            )
        body += ":\n" + "".join(f"  - `{name}`\n" for name in timeouts)
    # The score is advisory, but a sweep over the timeout cap fails, so its heading says that.
    heading = "TIMEOUTS OVER THE CAP" if over else "advisory"
    return f"## Mutation testing (mutmut) \N{EM DASH} {heading}\n\n" + body, int(over)


def main(argv: list[str]) -> int:
    path = Path(argv[0]) if argv else DEFAULT_STATS
    stats = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    codes = read_codes(path) if stats else {}
    pending = len(_shards().pending_of(codes))
    text, code = summarize(stats, pending, timed_out(codes), interrupted_runs(codes))
    # A stats file with no `total` is unverified too: nothing says how many mutants to expect.
    if stats is not None and recorded(stats) and len(codes) != stats.get("total"):
        text, code = unverified(stats, len(codes))
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdout.write(text)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
