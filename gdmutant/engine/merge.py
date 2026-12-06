"""``gdmutant merge-reports``: the reports of n ``--shard`` slices, merged into one.

A slice's score covers only its own mutants, so the number that means something is the score over
the whole set. The merge gives exactly the JSON report an unsharded run of the same mutants gives,
key for key: the same files in the same order, each file's mutants in the order the run made them,
with the same ids. The report carries no clock time, so there is no timing field to except.

That only works if each slice's report says which slice it is and what it ran under. A ``--shard``
run writes that in the schema's free-form top-level ``config`` object, under ``"gdmutant"``, and
gives each mutant the id the unsharded run would (its place in the whole run's list for its file).
The merge drops the ``config`` object again, since the unsharded report has none.

A merge that took a partial or mixed set would print a score for a run that never happened, so it
refuses (`MergeRefused`) unless every check below holds, and names every problem it found rather
than the first:

- every file is readable JSON in the shape a ``--shard`` run writes;
- every slice was written by this gdmutant version;
- the slices are k/n of one n, with every k from 1 to n given exactly once;
- every slice ran under the same settings, of the same sources, and counted the same mutants;
- no mutant is in two slices, and together they hold every mutant of the run.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gdmutant.engine.shard import Shard, parse_shard

#: The key under the report's ``config`` object that holds a slice's details.
KEY = "gdmutant"

#: The one spelling of a mutant id the merge accepts: ASCII digits with no leading zero, as the
#: report writes them. Only this spelling, so that two ids are the same number exactly when they
#: are the same string (the overlap check compares strings), and the merged report keeps the ids
#: as an unsharded run writes them. Used with `fullmatch`.
_ID = re.compile(r"0|[1-9][0-9]*", re.ASCII)

#: What the summary counts as caught, and as scored, by the schema's status names. The same
#: formula as `MutationRun.mutation_score`: a timeout is caught, no coverage is not.
_DETECTED = ("Killed", "Timeout")
_UNDETECTED = ("Survived", "NoCoverage")


class MergeRefused(Exception):
    """The reports cannot be merged. `problems` names each reason, one line each."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = list(problems)


def shard_config(
    shard: Shard, total: int, settings: Mapping[str, str], version: str
) -> dict[str, Any]:
    """The ``config`` object a ``--shard`` run's report carries.

    `total` is how many mutants the whole run has, over every slice. `settings` is what can change
    a verdict, the run's ``--resume`` settings less the slice itself.
    """
    return {
        KEY: {
            "version": version,
            "shard": str(shard),
            "mutants": total,
            "settings": dict(sorted(settings.items())),
        }
    }


@dataclass(frozen=True)
class _Slice:
    """One slice's report, read and checked for shape."""

    path: str
    shard: Shard
    version: str
    total: int
    settings: dict[str, str]
    report: dict[str, Any]


def _is_str_map(value: object) -> bool:
    return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())


def _shape_problem(data: object) -> str | None:
    """Why `data` is not in the shape a ``--shard`` run writes, or ``None`` when it is."""
    if not isinstance(data, dict):
        return "it is not a JSON object"
    config = data.get("config")
    meta = config.get(KEY) if isinstance(config, dict) else None
    if not isinstance(meta, dict):
        return "it has no shard details, so it was not written by a --shard run"
    shard = meta.get("shard")
    total = meta.get("mutants")
    if not (
        isinstance(meta.get("version"), str)
        and isinstance(shard, str)
        and parse_shard(shard) is not None
        and type(total) is int
        and total >= 0
        and _is_str_map(meta.get("settings"))
    ):
        return "its shard details are not in the form gdmutant writes"
    # The merged report copies these two from the first slice, so each slice must have them.
    if not isinstance(data.get("schemaVersion"), str):
        return "it has no schemaVersion"
    if not isinstance(data.get("thresholds"), dict):
        return "it has no thresholds"
    files = data.get("files")
    if not isinstance(files, dict):
        return "it has no files"
    for name, entry in files.items():
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("language"), str)
            and isinstance(entry.get("source"), str)
            and isinstance(entry.get("mutants"), list)
        ):
            return f"its entry for {name} is not in the form gdmutant writes"
        for mutant in entry["mutants"]:
            if not isinstance(mutant, dict) or not isinstance(mutant.get("status"), str):
                return f"a mutant of {name} is not in the form gdmutant writes"
            mutant_id = mutant.get("id")
            if not isinstance(mutant_id, str) or _ID.fullmatch(mutant_id) is None:
                return f"a mutant of {name} has no whole-number id"
            # `--html` draws every mutant from these, so a merged report must hold them too.
            if not isinstance(mutant.get("mutatorName"), str):
                return f"a mutant of {name} has no mutatorName"
            if not _is_location(mutant.get("location")):
                return f"a mutant of {name} has no location in the form gdmutant writes"
    return None


def _is_location(value: object) -> bool:
    """Whether `value` is a location as gdmutant writes it: a start and an end, each a whole-number
    line and column."""
    if not isinstance(value, dict):
        return False
    ends = (value.get("start"), value.get("end"))
    return all(
        isinstance(end, dict) and type(end.get("line")) is int and type(end.get("column")) is int
        for end in ends
    )


def _read(path: str) -> _Slice:
    """`path` as a `_Slice`, or `MergeRefused` naming what is wrong with it."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise MergeRefused([f"could not read {path}: {error}"]) from None
    try:
        data = json.loads(text)
    except ValueError as error:
        raise MergeRefused([f"{path} is not JSON: {error}"]) from None
    problem = _shape_problem(data)
    if problem is not None:
        raise MergeRefused([f"{path} is not a gdmutant --shard report: {problem}"])
    meta = data["config"][KEY]
    shard = parse_shard(meta["shard"])
    assert shard is not None  # `_shape_problem` checked it
    return _Slice(path, shard, meta["version"], meta["mutants"], meta["settings"], data)


def _set_problems(slices: Sequence[_Slice]) -> list[str]:
    """What stops the slices from being every slice of one run, exactly once each."""
    counts = sorted({s.shard.n for s in slices})
    if len(counts) > 1:
        named = ", ".join(f"{s.path} is {s.shard}" for s in slices)
        return [f"the reports split the run into different numbers of shards: {named}"]
    n = counts[0]
    problems = []
    for k in range(1, n + 1):
        given = [s.path for s in slices if s.shard.k == k]
        if not given:
            problems.append(f"shard {k}/{n} is missing")
        elif len(given) > 1:
            problems.append(f"shard {k}/{n} is given more than once: {', '.join(given)}")
    return problems


def _agreement_problems(first: _Slice, other: _Slice) -> list[str]:
    """Where `other` ran something different from `first`."""
    pair = f"{other.path} and {first.path}"
    problems = [
        f"{pair} were run with different {name}: {other.settings.get(name)!r} and "
        f"{first.settings.get(name)!r}"
        for name in sorted(first.settings.keys() | other.settings.keys())
        if other.settings.get(name) != first.settings.get(name)
    ]
    if other.total != first.total:
        problems.append(
            f"{pair} disagree on how many mutants the run has: {other.total} and {first.total}"
        )
    for field in ("schemaVersion", "thresholds"):
        if other.report.get(field) != first.report.get(field):
            problems.append(f"{pair} have a different {field}")
    ours, theirs = other.report["files"], first.report["files"]
    if list(ours) != list(theirs):
        problems.append(f"{pair} name different files: {sorted(ours)} and {sorted(theirs)}")
    for name in sorted(ours.keys() & theirs.keys()):
        mine, base = ours[name], theirs[name]
        if (mine["language"], mine["source"]) != (base["language"], base["source"]):
            problems.append(f"{pair} hold a different source for {name}")
    return problems


def _overlap_problems(slices: Sequence[_Slice]) -> list[str]:
    """Each mutant that two slices (or one slice twice) both hold."""
    seen: dict[tuple[str, str], str] = {}
    problems = []
    for piece in slices:
        for name, entry in piece.report["files"].items():
            for mutant in entry["mutants"]:
                key = (name, mutant["id"])
                if key in seen:
                    problems.append(
                        f"mutant {mutant['id']} of {name} is in both {seen[key]} and {piece.path}"
                    )
                else:
                    seen[key] = piece.path
    return problems


def _merged(slices: Sequence[_Slice]) -> dict[str, Any]:
    """The slices' mutants under the first slice's files, each file's sorted back by id."""
    first = slices[0].report
    files = {}
    for name, entry in first["files"].items():
        mutants = [m for piece in slices for m in piece.report["files"][name]["mutants"]]
        files[name] = {**entry, "mutants": sorted(mutants, key=lambda m: int(m["id"]))}
    return {
        "schemaVersion": first["schemaVersion"],
        "thresholds": first["thresholds"],
        "files": files,
    }


def _completeness_problems(merged: Mapping[str, Any], total: int) -> list[str]:
    """Whether the merged mutants are the whole run: `total` of them, with no id left out."""
    problems = []
    held = 0
    for name, entry in merged["files"].items():
        ids = [int(m["id"]) for m in entry["mutants"]]
        held += len(ids)
        if ids != list(range(len(ids))):
            problems.append(f"the reports leave out some of {name}'s mutants")
    if held != total:
        problems.append(f"the reports hold {held} mutants, and the run they split has {total}")
    return problems


def merge(paths: Sequence[str], version: str) -> dict[str, Any]:
    """The report an unsharded run gives, from the reports at `paths` of each of its slices.

    `version` is this gdmutant's, which every slice must have been written by. Raises
    `MergeRefused` naming every problem found.
    """
    problems: list[str] = []
    slices: list[_Slice] = []
    for path in paths:
        try:
            slices.append(_read(path))
        except MergeRefused as refused:
            problems += refused.problems
    if problems:
        raise MergeRefused(problems)
    problems = [
        f"{s.path} was written by gdmutant {s.version}, and this is gdmutant {version}"
        for s in slices
        if s.version != version
    ]
    problems += _set_problems(slices)
    for other in slices[1:]:
        problems += _agreement_problems(slices[0], other)
    problems += _overlap_problems(slices)
    if problems:
        raise MergeRefused(problems)
    merged = _merged(slices)
    problems = _completeness_problems(merged, slices[0].total)
    if problems:
        raise MergeRefused(problems)
    return merged


def summary(report: Mapping[str, Any], shards: int) -> str:
    """One line for the console: how many slices and mutants were merged, and the whole score."""
    statuses = [m["status"] for entry in report["files"].values() for m in entry["mutants"]]
    detected = sum(statuses.count(status) for status in _DETECTED)
    scored = detected + sum(statuses.count(status) for status in _UNDETECTED)
    score = "n/a" if not scored else f"{detected / scored * 100:.1f}%"
    return (
        f"Merged {shards} shard reports: {len(statuses)} mutants. Mutation score: {score} "
        f"({detected} detected / {scored})"
    )
