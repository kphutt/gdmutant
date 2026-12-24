"""A run's verdicts, written to a file as each one lands, so a run that stops part way can resume.

The file is JSON Lines. The first line says what the run was: the gdmutant version, the sources it
mutates, a hash of each of them and of every other script in the project, and the settings that
can change a verdict. Each later line is one mutant's verdict, one answer to "does this set of
test files pass unmutated?" (coverage analysis's `_Trust`), or, once, which tests failed and which
passed unmutated (``--allow-failing-tests``).

A journal is resumed only by a run of the same sources, with those scripts unchanged, under the
same settings. Any difference refuses it, since a verdict recorded against other code says nothing
about this code.
The engine decides what goes in a record. This module only keeps records and matches them up.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import IO, Any

from gdmutant.engine.mutants import Mutant
from gdmutant.engine.paths import resolved

#: Bumped whenever a record's shape changes, so an older journal is refused rather than misread.
FORMAT = 1
_KIND = "gdmutant journal"
_BASELINE_TESTS = "baseline-tests"


class JournalRefused(Exception):
    """The journal cannot be used by this run: it is not a journal, was written for different
    sources or settings, or cannot be written."""


def source_key(path: str, project_dir: str) -> str:
    """`path` as the journal names it: relative to `project_dir` when inside it, so the same file
    matches however the command spelled it, else resolved. A path `Path.resolve` cannot resolve
    (a symlink loop raises `RuntimeError` on Python 3.12) keeps its name in its resolved folder."""
    full = resolved(path)
    try:
        return full.relative_to(resolved(project_dir)).as_posix()
    except ValueError:
        return full.as_posix()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_identity(
    project_dir: str,
    sources: Mapping[str, str],
    settings: Mapping[str, str],
    scripts: Iterable[str],
) -> dict[str, Any]:
    """What a run's verdicts depend on, as the ``sources``, ``scripts`` and ``settings`` of a
    header: a hash of each source to mutate, a hash of every other script in `scripts` (tests
    included), and the settings that can change a verdict.

    A journal and a saved baseline (`engine.saved_baseline`) both record this, and both compare it
    with `identity_differences`, so the two refuse a changed project for the same reasons."""
    keys = {source_key(p, project_dir) for p in sources}
    return {
        "sources": {source_key(p, project_dir): _digest(t.encode()) for p, t in sources.items()},
        "scripts": {
            key: _file_digest(file)
            for file in scripts
            if (key := source_key(file, project_dir)) not in keys
        },
        "settings": dict(settings),
    }


def identity_differences(
    found: Mapping[str, Any], expected: Mapping[str, Any]
) -> tuple[list[str], bool]:
    """Every way the `run_identity` recorded in `found` differs from `expected`, in words, and
    whether a source to mutate is among them (only that can be a mutant a killed run left behind).
    """
    sources = found.get("sources")
    recorded: dict[str, str] = sources if isinstance(sources, dict) else {}
    differences = []
    changed: list[str] = []
    if sorted(recorded) != sorted(expected["sources"]):
        differences.append(
            f"it mutated {', '.join(sorted(recorded))}, and this run mutates "
            f"{', '.join(sorted(expected['sources']))}"
        )
    else:
        changed = _file_differences(recorded, expected["sources"])
    scripts = found.get("scripts")
    differences += (
        changed
        + _file_differences(scripts if isinstance(scripts, dict) else {}, expected["scripts"])
        + _setting_differences(found.get("settings"), expected["settings"])
    )
    return differences, bool(changed)


def mutant_key(project_dir: str, mutant: Mutant) -> str:
    """`mutant` as a journal or a saved baseline names it: its file relative to `project_dir`, its
    span, and what it does. Nothing in it depends on where the project sits on disk."""
    return _mutant_key(source_key(mutant.path, project_dir), mutant)


def _mutant_key(source: str, mutant: Mutant) -> str:
    span = mutant.span
    return json.dumps(
        [
            source,
            span.line,
            span.column,
            span.end_line,
            span.end_column,
            mutant.operator_id,
            mutant.original,
            mutant.replacement,
        ]
    )


class Journal:
    """An open journal: what earlier runs recorded, and the file new records are appended to.

    `record` and `confirm` may be called from several ``--jobs`` workers at once. Each record is
    flushed to disk before the call returns, so a run killed at any moment loses at most the
    mutants that were still running.
    """

    def __init__(
        self,
        path: str,
        project_dir: str,
        handle: IO[str],
        outcomes: dict[str, dict[str, Any]],
        confirmations: dict[tuple[str, ...], bool],
        baseline_tests: list[object],
    ) -> None:
        self.path = path
        self._project_dir = project_dir
        self._handle = handle
        self._outcomes = outcomes
        self._confirmations = confirmations
        self._baseline_tests = baseline_tests
        self._lock = threading.Lock()
        self._broken = False
        #: How many verdicts earlier runs left, for the CLI to say it is resuming.
        self.resumed = len(outcomes)

    @classmethod
    def open(
        cls,
        path: str,
        project_dir: str,
        sources: Mapping[str, str],
        settings: Mapping[str, str],
        version: str,
        scripts: Iterable[str] = (),
    ) -> Journal:
        """Resume the journal at `path`, or start one there if it is missing or empty.

        `sources` maps each source to mutate to its contents, and `settings` holds whatever else
        can change a verdict, as strings. Raises `JournalRefused` if the file at `path` was written
        for anything else, or is not a gdmutant journal, and then leaves that file as it was.
        `scripts` lists the project's scripts, tests included, which must be unchanged too.
        """
        header = {
            "journal": _KIND,
            "format": FORMAT,
            "gdmutant": version,
            **run_identity(project_dir, sources, settings, scripts),
        }
        target = Path(path)
        lines, cut = _lines(target)
        outcomes: dict[str, dict[str, Any]] = {}
        confirmations: dict[tuple[str, ...], bool] = {}
        baseline_tests: list[object] = []
        if lines:
            _check_header(path, lines[0], header)
            for number, line in enumerate(lines[1:], start=2):
                _read_entry(path, number, line, outcomes, confirmations, baseline_tests)
            if len(baseline_tests) > 1:
                raise JournalRefused(f"{path} has more than one {_BASELINE_TESTS} line")
            if cut is not None:  # only once the file is known to be a journal
                with target.open("r+b") as cutting:
                    cutting.truncate(cut)
        else:
            _write_whole(target, json.dumps(header) + "\n")
        handle = target.open("a", encoding="utf-8", newline="\n")
        return cls(path, project_dir, handle, outcomes, confirmations, baseline_tests)

    def recorded(self, mutant: Mutant) -> dict[str, Any] | None:
        """What an earlier run recorded for `mutant`, or ``None``."""
        return self._outcomes.get(self._key(mutant))

    def record(self, mutant: Mutant, outcome: dict[str, Any]) -> None:
        """Record `outcome` for `mutant`, on disk before this returns."""
        key = self._key(mutant)
        with self._lock:
            self._outcomes[key] = outcome
            self._append({"mutant": json.loads(key), "outcome": outcome})

    @property
    def confirmations(self) -> dict[tuple[str, ...], bool]:
        """Every set of test files earlier runs checked unmutated, and whether it passed."""
        return dict(self._confirmations)

    def confirm(self, files: tuple[str, ...], clean: bool) -> None:
        """Record whether `files` passed on the unmutated project."""
        with self._lock:
            self._confirmations[files] = clean
            self._append({"confirmed": list(files), "clean": clean})

    def match_baseline_tests(
        self,
        failing: Iterable[tuple[str, ...]],
        passing: Iterable[tuple[str, ...]],
        unnamed: Mapping[tuple[str, str], int],
    ) -> None:
        """Record which tests failed and which passed unmutated, and how many failures named no
        test, or, on a resume, refuse a run
        where they differ: the earlier verdicts were scored against the old ones."""
        found = {
            "failing": [list(test) for test in sorted(failing)],
            "passing": [list(test) for test in sorted(passing)],
            "unnamed": [[*suite, count] for suite, count in sorted(unnamed.items())],
        }
        with self._lock:
            if not self._baseline_tests:
                if self._outcomes:
                    raise JournalRefused(
                        f"{self.path} has verdicts but no {_BASELINE_TESTS} line, so what they "
                        "were scored against is unknown. Delete it, or name a new journal."
                    )
                self._baseline_tests.append(found)
                self._append({_BASELINE_TESTS: found})
            elif self._baseline_tests[0] != found:
                raise JournalRefused(
                    f"{self.path} was written when other tests failed or passed in the unmutated "
                    "suite, so its verdicts do not hold for this run. Delete it, or name a new "
                    "journal, to start over."
                )

    def close(self) -> None:
        # A write already failed and said so; a half line left behind is dropped on open.
        with contextlib.suppress(OSError):
            self._handle.close()

    def _key(self, mutant: Mutant) -> str:
        return mutant_key(self._project_dir, mutant)

    def _append(self, entry: dict[str, Any]) -> None:
        # Once a write fails, no later one may follow it, or a half line ends up mid-file.
        if self._broken:
            raise JournalRefused(f"could not write to the journal {self.path}")
        try:
            self._handle.write(json.dumps(entry) + "\n")
            self._handle.flush()
            os.fsync(self._handle.fileno())
        except OSError as error:
            self._broken = True
            raise JournalRefused(f"could not write to the journal {self.path}: {error}") from error


def _file_digest(path: str) -> str:
    try:
        return _digest(Path(path).read_bytes())
    except OSError:
        return "unreadable"  # still a fact two runs can agree on


def _write_whole(target: Path, text: str) -> None:
    """Write `text` to a new `target` through a rename, so a kill leaves all of it or none."""
    staged = target.with_name(target.name + ".new")
    try:
        with staged.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, target)
    except OSError as error:
        raise JournalRefused(f"could not write to the journal {target}: {error}") from error


def _lines(target: Path) -> tuple[list[str], int | None]:
    """The file's complete lines, and where to cut it to drop a last line a killed run left half
    written (``None`` when there is none)."""
    try:
        data = target.read_bytes()
    except FileNotFoundError:
        return [], None
    if data and b"\n" not in data:  # every journal ends its first line
        raise JournalRefused(f"{target} is not a gdmutant journal")
    complete = data[: data.rfind(b"\n") + 1]
    try:
        lines = complete.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise JournalRefused(f"{target} is not a gdmutant journal") from None
    return lines, len(complete) if len(complete) < len(data) else None


def _parse(path: str, number: int, line: str) -> dict[str, Any]:
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        entry = None
    if not isinstance(entry, dict):
        raise JournalRefused(f"{path} is not a gdmutant journal: line {number} could not be read")
    return entry


def _check_header(path: str, line: str, expected: dict[str, Any]) -> None:
    found = _parse(path, 1, line)
    if found.get("journal") != _KIND:
        raise JournalRefused(f"{path} is not a gdmutant journal")
    if found.get("format") != FORMAT or found.get("gdmutant") != expected["gdmutant"]:
        raise JournalRefused(
            f"{path} was written by gdmutant {found.get('gdmutant')}, and this is gdmutant "
            f"{expected['gdmutant']}. Its verdicts may not match this version's. Delete it, or "
            "name a new journal, to start over."
        )
    differences, changed = identity_differences(found, expected)
    if differences:
        # Only a changed source can be a mutant a killed run left behind.
        restore = (
            "A run that was stopped while it mutated a file in place can leave a mutant in it: if "
            "so, restore that file (for example with git checkout), then run again. "
            if changed
            else ""
        )
        raise JournalRefused(
            f"{path} was written for a different run:\n"
            + "".join(f"  {difference}\n" for difference in differences)
            + restore
            + "To start over, delete the journal or name a new one."
        )


def _file_differences(recorded: dict[str, str], expected: dict[str, str]) -> list[str]:
    differences = []
    for file, digest in expected.items():
        if file not in recorded:
            differences.append(f"{file} is new since")
        elif recorded[file] != digest:
            differences.append(f"{file} has changed since")
    differences += [f"{file} is gone since" for file in recorded if file not in expected]
    return differences


def _setting_differences(found: object, expected: dict[str, str]) -> list[str]:
    recorded: dict[str, str] = found if isinstance(found, dict) else {}
    return [
        f"{name} was {recorded.get(name)!r}, and is now {value!r}"
        for name, value in expected.items()
        if recorded.get(name) != value
    ] + [
        f"{name} was {value!r}, and is now unset"
        for name, value in recorded.items()
        if name not in expected
    ]


def _read_entry(
    path: str,
    number: int,
    line: str,
    outcomes: dict[str, dict[str, Any]],
    confirmations: dict[tuple[str, ...], bool],
    baseline_tests: list[object],
) -> None:
    """Read one entry into `outcomes`, `confirmations` or `baseline_tests`."""
    entry = _parse(path, number, line)
    mutant, outcome = entry.get("mutant"), entry.get("outcome")
    files, clean = entry.get("confirmed"), entry.get("clean")
    if isinstance(mutant, list) and isinstance(outcome, dict):
        outcomes[json.dumps(mutant)] = outcome
    elif _BASELINE_TESTS in entry:
        baseline_tests.append(entry[_BASELINE_TESTS])
    elif isinstance(files, list) and isinstance(clean, bool):
        confirmations[tuple(str(file) for file in files)] = clean
    else:
        raise JournalRefused(f"{path} is not a gdmutant journal: line {number} could not be read")
