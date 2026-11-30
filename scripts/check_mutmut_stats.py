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
one. The count comes from the `.meta` files beside the stats file, through the same function the
merge summary uses (`mutmut_shards.pending_mutants`), and not from `total` less the buckets:
mutmut 3.8.1 adds a mutant its type check caught (exit 37) to `total` but writes no bucket for it.
Leaving pending mutants out of the score would raise it whenever they hide survivors, so the score
counts each one as not killed, killed / (killed + survived + pending), and calls it a lower
bound ("at least") with the pending count beside it. With nothing pending that is
killed / (killed + survived), printed exactly as it was before pending existed.

Usage: python scripts/check_mutmut_stats.py [mutants/mutmut-cicd-stats.json]
Prints the Markdown summary, and exits 1 when no mutant has an outcome or there is no stats file.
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


def _shards() -> ModuleType:
    """`mutmut_shards.py` beside this script, which holds the one definition of pending."""
    spec = importlib.util.spec_from_file_location(
        "mutmut_shards", Path(__file__).resolve().parent / "mutmut_shards.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pending_count(stats_path: Path) -> int:
    """How many mutants have no verdict, from the `.meta` files under the stats file's directory."""
    return len(_shards().pending_mutants(stats_path.parent.parent))


def summarize(stats: dict[str, int] | None, pending: int = 0) -> tuple[str, int]:
    """The summary text and the exit code for one stats file's contents (None: no file), with
    `pending` mutants that have no verdict (`pending_count`)."""
    stats = stats or {}
    recorded = sum(stats.get(bucket, 0) for bucket in OUTCOME_BUCKETS)
    if recorded == 0:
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
    scored = killed + survived + pending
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
    return (
        "## Mutation testing (mutmut) \N{EM DASH} advisory\n\n"
        + score_lines
        + f"- **Survivors:** {survived} \N{EM DASH} documented equivalents in "
        "`docs/mutation-testing.md`\n",
        0,
    )


def main(argv: list[str]) -> int:
    path = Path(argv[0]) if argv else DEFAULT_STATS
    stats = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    text, code = summarize(stats, pending_count(path) if stats else 0)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdout.write(text)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
