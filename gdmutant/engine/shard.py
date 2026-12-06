"""``--shard k/n``: run one slice of a run's mutants, so n machines can split it with no
coordination between them.

The slices are by count. Every mutant of the run gets an id, the ids are sorted, and the mutant in
position i of that order goes to shard ``i % n + 1`` (round-robin). So every mutant is in exactly
one shard, shard sizes differ by at most one, and two machines that list the same mutants agree on
who runs which without talking. The ids name a mutant by where it is (its file relative to the
project, its span) and what it does, never by anything a machine decides (a path on disk, a
coverage verdict, a time), which is what lets the n machines agree.

The slicing is the last filter. It sees only the mutants every other filter (``--since``, a
``# gdmutant: ignore`` pragma, which still lists the mutant it suppresses) left in the run.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from gdmutant.engine.mutants import Mutant

#: The one spelling accepted: ASCII digits, a slash, ASCII digits. Anything else (a sign, a space,
#: a full-width digit, ``1/2/3``) is refused rather than read charitably.
_FORM = re.compile(r"([0-9]+)/([0-9]+)", re.ASCII)

#: What a user is told when the value is wrong, so the CLI's one message and the help text agree.
USAGE = "--shard takes k/n, two whole numbers with 1 <= k <= n, such as 2/4"


@dataclass(frozen=True)
class Shard:
    """The k-th of n slices of a run (k counts from 1)."""

    k: int
    n: int

    def __str__(self) -> str:
        return f"{self.k}/{self.n}"

    def keeps(self, position: int) -> bool:
        """Whether the mutant at `position` in the sorted order is this shard's."""
        return position % self.n == self.k - 1


def parse_shard(text: str) -> Shard | None:
    """`text` as a `Shard`, or ``None`` unless it is exactly ``k/n`` with 1 <= k <= n."""
    found = _FORM.fullmatch(text)
    if found is None:
        return None
    k, n = int(found.group(1)), int(found.group(2))
    if not 1 <= k <= n:
        return None
    return Shard(k, n)


def _sort_key(file: str, mutant: Mutant) -> tuple[str, int, int, int, int, str, str, str]:
    span = mutant.span
    return (
        file,
        span.line,
        span.column,
        span.end_line,
        span.end_column,
        mutant.operator_id,
        mutant.original,
        mutant.replacement,
    )


def positions(shard: Shard, mutants: Mapping[str, Sequence[Mutant]]) -> dict[str, list[int]]:
    """Where `shard`'s mutants sit in each file's own list: the indexes, in ascending order.

    `mutants` maps each file, named the way every machine names it (relative to the project), to
    all of that file's mutants. Every file is in the answer, with an empty list if none of its
    mutants fall in this shard. An index is the mutant's place in the whole run's list for its
    file, so it is also the id an unsharded run's report gives that mutant.
    """
    order = sorted(
        ((file, index) for file, found in mutants.items() for index in range(len(found))),
        key=lambda item: _sort_key(item[0], mutants[item[0]][item[1]]),
    )
    chosen = {entry for position, entry in enumerate(order) if shard.keeps(position)}
    return {
        file: [index for index in range(len(found)) if (file, index) in chosen]
        for file, found in mutants.items()
    }


def select(shard: Shard, mutants: Mapping[str, Sequence[Mutant]]) -> dict[str, list[Mutant]]:
    """`shard`'s mutants of every file, each file's in the order it was given (`positions`)."""
    return {
        file: [mutants[file][index] for index in kept]
        for file, kept in positions(shard, mutants).items()
    }
