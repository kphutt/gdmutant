"""A run's baseline and coverage map, saved to a file once so ``--shard`` slices can load it.

Every slice of a ``--shard`` run needs the same two things before its first mutant: the unmutated
baseline (the test count and the times its budgets come from) and, with coverage analysis on, the
coverage map (which mutants no test reaches, and which test files reach the rest). Both are facts
about the project, not about a slice, so one machine can work them out and the others can load
them (docs/decisions/0029).

The file is one JSON object. Its header is the same `journal.run_identity` a ``--resume`` journal
records: a hash of each source to mutate, of every other script in the project (tests included),
and the settings that can change a verdict. A file whose header differs from the run loading it is
refused, and so is one written by another gdmutant version or format, since a baseline measured on
other code says nothing about this code.

The coverage map is saved per mutant, keyed the way the journal keys one (`journal.mutant_key`), and
it covers every mutant of the run, not one slice's, so any slice finds each of its own. A slice that
asks about a mutant the file does not hold is refused too: it was saved for other mutants. This
module never names a language: it sees counts, times, spot numbers and test file names.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gdmutant.engine.journal import identity_differences, mutant_key, run_identity
from gdmutant.engine.mutants import Mutant

#: Bumped whenever the file's shape changes, so an older file is refused rather than misread.
FORMAT = 1
_KIND = "gdmutant baseline"


class SavedBaselineRefused(Exception):
    """The saved baseline cannot be used by this run: it is missing, unreadable, not a saved
    baseline, or was saved for different code, settings, mutants or gdmutant version."""


@dataclass(frozen=True)
class Baseline:
    """What the unmutated baseline measured, which is everything a run needs from it.

    `wall` is its wall-clock, `reported_time` the test time its own report gave, and `file_times`
    that report's time per test file: the per-mutant time budget is worked out from these three.
    `tests` is how many tests it ran, which the coverage marker run must match. `uncompiled` lists
    the files, none of them a source to mutate, that did not compile, which a run warns about.
    """

    tests: int
    wall: float
    reported_time: float
    file_times: Mapping[str, float] = field(default_factory=dict)
    uncompiled: tuple[str, ...] = ()


@dataclass(frozen=True)
class MutantCoverage:
    """What coverage analysis found for one mutant.

    `spot` is the marker that covers it, or ``None`` when none can. `reached` says whether any test
    reaches it, and `files` is the test files that do when they can be trusted, or ``None`` for the
    whole suite.
    """

    spot: int | None
    reached: bool
    files: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SavedCoverage:
    """The coverage map of a whole run.

    `mode` is the ``--coverage-analysis`` value it was made under. `selecting` is false when
    per-file selection was refused for this suite (or not asked for), so every reached mutant runs
    the whole suite. `test_files` is how many test files the suite has, `order_dependent` the
    marked spots the two passes disagreed about, and `mutants` every mutant's entry by
    `journal.mutant_key`.
    """

    mode: str
    selecting: bool
    test_files: int
    order_dependent: frozenset[int]
    mutants: Mapping[str, MutantCoverage]

    def find(self, project_dir: str, mutant: Mutant) -> MutantCoverage:
        """`mutant`'s entry. Raises `SavedBaselineRefused` when there is none: a file saved for
        other mutants must never answer "run the whole suite" for one it never saw."""
        entry = self.mutants.get(mutant_key(project_dir, mutant))
        if entry is None:
            span = mutant.span
            raise SavedBaselineRefused(
                f"the saved baseline has no coverage entry for the mutant at "
                f"{Path(mutant.path).name}:{span.line}:{span.column} ({mutant.operator_id}), so it "
                "was saved for other mutants. Save it again with --save-baseline."
            )
        return entry


@dataclass(frozen=True)
class SavedBaseline:
    """A loaded file: the baseline, and the coverage map when coverage analysis was on."""

    baseline: Baseline
    coverage: SavedCoverage | None = None


def save(
    path: str,
    state: SavedBaseline,
    project_dir: str,
    sources: Mapping[str, str],
    settings: Mapping[str, str],
    version: str,
    scripts: Iterable[str],
) -> None:
    """Write `state` to `path`, with the header that ties it to this project, these settings and
    this gdmutant `version`. Written through a rename, so a kill leaves the old file or the whole
    new one, never half of it. Raises `OSError` when it cannot be written."""
    baseline = state.baseline
    data: dict[str, Any] = {
        "kind": _KIND,
        "format": FORMAT,
        "gdmutant": version,
        **run_identity(project_dir, sources, settings, scripts),
        "baseline": {
            "tests": baseline.tests,
            "wall": baseline.wall,
            "reported_time": baseline.reported_time,
            "file_times": dict(baseline.file_times),
            "uncompiled": list(baseline.uncompiled),
        },
        "coverage": None if state.coverage is None else _coverage_data(state.coverage),
    }
    target = Path(path)
    staged = target.with_name(target.name + ".new")
    with staged.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(data, indent=1, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(staged, target)


def _coverage_data(coverage: SavedCoverage) -> dict[str, Any]:
    return {
        "mode": coverage.mode,
        "selecting": coverage.selecting,
        "test_files": coverage.test_files,
        "order_dependent": sorted(coverage.order_dependent),
        "mutants": [
            {
                "mutant": json.loads(key),
                "spot": entry.spot,
                "reached": entry.reached,
                "files": None if entry.files is None else list(entry.files),
            }
            for key, entry in sorted(coverage.mutants.items())
        ],
    }


def load(
    path: str,
    project_dir: str,
    sources: Mapping[str, str],
    settings: Mapping[str, str],
    version: str,
    scripts: Iterable[str],
) -> SavedBaseline:
    """The saved baseline at `path`, checked against this run before any of it is used.

    Raises `SavedBaselineRefused`, naming every difference, when it was saved by another gdmutant
    version or format, for other sources, with a changed script, or under other settings, and
    when the file is missing or is not a saved baseline at all.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SavedBaselineRefused(f"could not read the saved baseline {path}: {error}") from None
    try:
        found = json.loads(text)
    except ValueError:
        found = None
    if not isinstance(found, dict) or found.get("kind") != _KIND:
        raise SavedBaselineRefused(f"{path} is not a gdmutant saved baseline")
    if found.get("format") != FORMAT or found.get("gdmutant") != version:
        raise SavedBaselineRefused(
            f"{path} was saved by gdmutant {found.get('gdmutant')} (format "
            f"{found.get('format')}), and this is gdmutant {version} (format {FORMAT}). Its "
            "mutants may not match this version's. Save it again with --save-baseline."
        )
    differences, _ = identity_differences(
        found, run_identity(project_dir, sources, settings, scripts)
    )
    if differences:
        raise SavedBaselineRefused(
            f"{path} was saved for a different run:\n"
            + "".join(f"  {difference}\n" for difference in differences)
            + "Save it again with --save-baseline on this checkout, with the same settings."
        )
    try:
        return SavedBaseline(
            baseline=_read_baseline(found.get("baseline")),
            coverage=_read_coverage(found.get("coverage")),
        )
    except (TypeError, ValueError, KeyError) as error:
        raise SavedBaselineRefused(f"{path} is not a gdmutant saved baseline: {error}") from None


def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} is not a number")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{what} is not a finite number of seconds")
    return float(value)


def _whole(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} is not a whole number")
    return value


def _names(value: object, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError(f"{what} is not a list of names")
    return tuple(value)


def _read_baseline(data: object) -> Baseline:
    if not isinstance(data, dict):
        raise ValueError("it holds no baseline")
    tests = _whole(data["tests"], "the baseline's test count")
    if tests < 1:
        # The same rule the engine holds a baseline it ran to: zero tests is no baseline at all,
        # and every mutant would come back SURVIVED.
        raise ValueError("its baseline ran no tests")
    times = data["file_times"]
    if not isinstance(times, dict):
        raise ValueError("the baseline's file times are not a mapping")
    return Baseline(
        tests=tests,
        wall=_number(data["wall"], "the baseline's wall-clock"),
        reported_time=_number(data["reported_time"], "the baseline's test time"),
        file_times={
            str(name): _number(secs, f"the time of {name}") for name, secs in times.items()
        },
        uncompiled=_names(data["uncompiled"], "the uncompiled files"),
    )


def _read_coverage(data: object) -> SavedCoverage | None:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("its coverage map is not an object")
    mode, selecting = data["mode"], data["selecting"]
    if not isinstance(mode, str) or not isinstance(selecting, bool):
        raise ValueError("its coverage map does not say how it was made")
    spots = data["order_dependent"]
    if not isinstance(spots, list):
        raise ValueError("its order-dependent spots are not a list")
    entries = data["mutants"]
    if not isinstance(entries, list):
        raise ValueError("its coverage map holds no list of mutants")
    mutants: dict[str, MutantCoverage] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry["mutant"], list):
            raise ValueError("a coverage entry names no mutant")
        spot = entry["spot"]
        reached = entry["reached"]
        files = entry["files"]
        if not isinstance(reached, bool):
            raise ValueError("a coverage entry does not say whether a test reaches it")
        mutants[json.dumps(entry["mutant"])] = MutantCoverage(
            spot=None if spot is None else _whole(spot, "a spot"),
            reached=reached,
            files=None if files is None else _names(files, "a mutant's test files"),
        )
    return SavedCoverage(
        mode=mode,
        selecting=selecting,
        test_files=_whole(data["test_files"], "the test file count"),
        order_dependent=frozenset(_whole(spot, "a spot") for spot in spots),
        mutants=mutants,
    )
