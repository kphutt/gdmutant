#!/usr/bin/env python3
"""Fail the mutmut sweep when its survivor count stops moving (GM-10).

Run 41665692646 of an experiment workflow counted surviving mutants as killed partway through, and
reported 464 survivors where a clean replay of the same commit (run 41710733775) found 901. The job
still went green, so the score was wrong and nothing said so.

mutmut prints a progress line as it works, for example
``7730/7730  <killed> <no tests> <timeout> <suspicious> <survived> ...``. This script reads those
lines in order and finds the longest stretch of mutants over which the survivor count did not
change. A stretch of FLAT_STRETCH_LIMIT or more fails the check.

The limit, 640 mutants, is measured from the two public runs' progress lines: the clean run's
longest flat stretch was 320 (mutants 4910 to 5230) and the faulty run's was 1611 (mutants 2691 to
4302). 640 is twice the clean one. A suite whose mutants are all killed over a longer stretch would
trip it, and the fix then is to raise the limit with a new measurement, not to ignore the failure.

A log with no progress lines at all also fails: a check that finds nothing to check must not pass.

Usage: python scripts/check_mutmut_progress.py mutmut-run.log
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import NamedTuple

#: Twice the longest flat stretch in the clean run (320). See the module docstring.
FLAT_STRETCH_LIMIT = 640

#: The limit for one shard of a sharded sweep (`--shard`). A shard sees only a slice of the mutants,
#: so 640 would almost never trip there. Measured 2026-11-30 by replaying clean cold sweep
#: 46312995193 (8,919 mutants) in mutmut's submit order, for 8 round-robin shards of about 1,115
#: mutants each: the longest flat stretch in any shard was 104 (the whole sweep replayed gives 254,
#: where a real log gave 320, so a replay runs somewhat short). The limit is twice that. It is a
#: weaker guard than the full sweep's: the faulty run's stretch was about a fifth of its mutants,
#: which in a 1,115-mutant shard is about 230, only just over the limit. Fewer, larger shards
#: make it stronger; re-measure if the shard count or the suite changes much.
SHARD_FLAT_STRETCH_LIMIT = 208

# `<done>/<total>`, then mutmut's counters, of which the survived one follows the "slightly
# frowning face" emoji. The other counters are not needed. \U escapes keep this file ASCII.
_PROGRESS = re.compile(r"(\d+)/\d+\s.*?\U0001f641\s*(\d+)")


class Stretch(NamedTuple):
    length: int  # mutants evaluated across the stretch
    start: int  # `done` at the first progress line with this survivor count
    end: int  # `done` at the last progress line with this survivor count


def parse_progress(text: str) -> list[tuple[int, int]]:
    """Every progress line in `text`, in order, as `(mutants done, survivors)`.

    mutmut redraws one line with carriage returns, so a piped log can hold many updates on one
    "line". Both separators split here.
    """
    points = []
    for line in re.split(r"[\r\n]+", text):
        match = _PROGRESS.search(line)
        if match:
            points.append((int(match.group(1)), int(match.group(2))))
    return points


def longest_flat_stretch(points: list[tuple[int, int]]) -> Stretch:
    """The longest run of mutants over which the survivor count did not change.

    A stretch starts at the first progress line showing a survivor count and runs to the last line
    that shows the same count, so a new survivor starts the next one. A run that ends flat counts
    its final stretch.
    """
    best = Stretch(0, 0, 0)
    if not points:
        return best
    start, survived = points[0]
    for done, count in points:
        if count != survived:
            start, survived = done, count
        if done - start > best.length:
            best = Stretch(done - start, start, done)
    return best


def check(text: str, limit: int = FLAT_STRETCH_LIMIT) -> str | None:
    """None when the log passes, else the reason it fails."""
    points = parse_progress(text)
    if not points:
        return "no mutmut progress lines found, so the survivor count could not be checked"
    stretch = longest_flat_stretch(points)
    if stretch.length >= limit:
        return (
            f"the survivor count stayed flat for {stretch.length} mutants (mutants {stretch.start} "
            f"to {stretch.end}), at or over the limit of {limit}: mutmut is probably counting "
            "surviving mutants as killed, so the score is not trustworthy (or a jump in the "
            "suite's kill rate made a long run of mutants all die: re-measure before raising "
            "the limit)"
        )
    return None


def main(argv: list[str]) -> int:
    shard = argv[:1] == ["--shard"]
    if shard:
        argv = argv[1:]
    if len(argv) != 1:
        print("usage: check_mutmut_progress.py [--shard] <mutmut-run.log>", file=sys.stderr)
        return 2
    try:
        text = Path(argv[0]).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"::error::cannot read the mutmut log {argv[0]}: {exc}")
        return 1
    problem = check(text, SHARD_FLAT_STRETCH_LIMIT if shard else FLAT_STRETCH_LIMIT)
    if problem:
        print(f"::error::{problem}")
        return 1
    print("mutmut progress check passed: the survivor count kept moving.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
