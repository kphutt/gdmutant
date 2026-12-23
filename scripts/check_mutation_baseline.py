#!/usr/bin/env python3
"""Manual-stage hook: run poodle (report mode, advisory) against the .py files under gdmutant/ and
scripts/ that changed vs origin/main. Files under tests/ and the workflows are not covered.
See docs/decisions/0013-windows-local-mutation-testing.md for why this is poodle
and not mutmut (native Windows support) and why it's diff-scoped, not a full-package sweep (a
full sweep is well over an hour; this is a pre-push hook).

A surviving mutant is fine (this is advisory) -- but a baseline that won't run clean unmutated
means the score would be meaningless, so that case fails this hook instead of silently reporting
a green run.

Mutant cap. A diff-scoped run still assumes a "typical" change: a few dozen lines of real logic.
A file that is mostly string literals (long argparse help text, message prose) breaks that
assumption, because poodle's StringMutator turns every literal into its own mutant. PR #186's diff
included gdmutant/engine/survivor_reference.py, almost entirely string literals, and the resulting
run took about fifty minutes and produced no output before the environment killed it.

So before running poodle for real, this script asks poodle itself how many mutants each changed
file would produce -- mutant *generation* is cheap AST parsing, it is the per-mutant *test run*
that is slow -- and if the total is over the cap, it runs the smallest files first and drops
whatever does not fit. Every dropped file is named and its mutant count printed. Silent truncation
would read as full coverage, which is the failure mode this exists to avoid.

Changed lines. That count, the cap and the run all see only the mutants whose lines the diff
against `origin/main` adds or changes (committed, staged, unstaged and untracked together), so a
one-line edit to a large file costs a handful of mutants, not the file's whole count, and lands
under the cap wherever it sits. A change with no added line (only deletions, or a rename with no
edit) has no mutants, so it fails the zero-mutant rule below like any other run that measured
nothing. A deleted file is not in the list at all, as before.

Run it directly: `uv run python scripts/check_mutation_baseline.py`. Started by `pre-commit run`,
`--all-files` or not, it fails unless the tree still shows an unstaged change (see
`pre_commit_may_have_hidden_changes`).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

#: The folders whose changed .py files this check mutates. Every git path filter below uses this one
#: tuple, so a folder added here is covered everywhere. AGENTS.md and CONTRIBUTING.md name the same
#: folders, and a test keeps them in step. `scripts/` joined `gdmutant/` after one real change to
#: scripts/mutmut_shards.py measured 4 mutants and about 4.5 minutes on CI.
MUTATED_FOLDERS = ("gdmutant", "scripts")

#: The GH_TOKEN every trial gets. It is not a real token, so no mutant can use the caller's login.
NO_GITHUB_ACCESS = "no-github-access-in-a-mutation-trial"

#: Measured directly on a Windows dev machine (this hook's target persona -- see poodle.toml):
#: 82 mutants in gdmutant/engine/spans.py took about 497 seconds end to end, roughly 6 seconds per
#: mutant. That is slower than poodle.toml's older ~2.3s/mutant estimate, which was not measured on
#: Windows -- process-spawn overhead per mutant is well known to be higher here (it is the same
#: reason mutmut has no native Windows support at all, see docs/decisions/0013). 50 mutants is
#: therefore about 5 minutes worst case at the measured rate: inside "single-digit minutes" with
#: real margin, while still covering a normal small change in full.
DEFAULT_MAX_MUTANTS = 50

#: Overrides DEFAULT_MAX_MUTANTS. `--max-mutants` on the command line overrides this in turn.
MAX_MUTANTS_ENV_VAR = "GDMUTANT_MUTATION_BASELINE_MAX_MUTANTS"

# The two poodle-facing passes below (`--poodle-count` and `--poodle-run`) run this same file in a
# separate Python (see `_python_with_poodle`), not in this process. check_mutation_baseline.py
# itself may run under pre-commit's own minimal hook environment (see the gdmutant-mutation hook in
# .pre-commit-config.yaml), which does not have poodle installed, so poodle is imported only inside
# those two passes. The real poodle invocation shells out through `uv run` for the same reason.
# Both passes install the same line filter (`_install_line_filter`) in front of poodle's own
# mutant generation, so the count that sizes the cap and the run that follows it cannot disagree
# about which mutants exist.
_POODLE_COUNT_FLAG = "--poodle-count"
_POODLE_RUN_FLAG = "--poodle-run"

#: One file's changed lines as inclusive ``[first, last]`` pairs in the working-tree file. ``None``
#: means "could not tell which lines changed", which keeps every mutant in the file (the old
#: whole-file behaviour); an empty list means "no line of this file was added or changed".
LineRanges = list[list[int]] | None

_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def mutant_on_changed_lines(first_line: int, last_line: int, ranges: LineRanges) -> bool:
    """Whether a mutant spanning ``first_line``..``last_line`` touches any changed line.

    A mutant that spans several lines (a multi-line call whose one argument was edited) counts when
    any of them changed. ``None`` keeps everything; an empty list keeps nothing."""
    if ranges is None:
        return True
    return any(first_line <= hi and last_line >= lo for lo, hi in ranges)


def _install_line_filter(ranges_by_file: dict[str, LineRanges]) -> None:
    """Wrap poodle's per-file mutant generation so it drops mutants off the changed lines.

    poodle has no option for this, and it creates every mutant in this process before it starts
    any trial, so one wrapper on `poodle.mutate.create_mutants_for_file` covers a count and a run.
    A file with no entry keeps all its mutants."""
    import poodle.mutate

    original = poodle.mutate.create_mutants_for_file

    def filtered(work: Any, folder: Path, file: Path) -> list[Any]:
        ranges = ranges_by_file.get(file.as_posix())
        return [
            m
            for m in original(work, folder, file)
            if mutant_on_changed_lines(m.lineno, m.end_lineno, ranges)
        ]

    poodle.mutate.create_mutants_for_file = filtered


def _poodle_count_main() -> int:
    """Print ``{file: mutants on its changed lines}`` as JSON. Input on stdin is
    ``{"config": ..., "files": [...], "ranges": {...}}``."""
    import poodle.mutate
    from poodle.config import build_config
    from poodle.data_types import PoodleWork

    payload = json.loads(sys.stdin.read())
    _install_line_filter(payload["ranges"])
    config = build_config(
        cmd_sources=(),
        cmd_config_file=Path(payload["config"]),
        cmd_quiet=3,
        cmd_verbose=0,
        cmd_max_workers=None,
        cmd_excludes=(),
        cmd_only_files=tuple(payload["files"]),
        cmd_report=(),
        cmd_html=None,
        cmd_json=None,
        cmd_fail_under=None,
    )
    work = PoodleWork(config)
    work.mutators = poodle.mutate.initialize_mutators(work)

    counts: dict[str, int] = {}
    for folder, folder_files in poodle.mutate.get_target_files(work).items():
        for file in folder_files:
            key = file.as_posix()
            made = poodle.mutate.create_mutants_for_file(work, folder, file)
            counts[key] = counts.get(key, 0) + len(made)
    print(json.dumps(counts))
    return 0


def _poodle_run_main(poodle_args: list[str]) -> int:
    """Run poodle's own command line with the line filter installed. The ranges, as the same JSON
    object `_poodle_count_main` reads under "ranges", arrive on stdin."""
    import poodle.cli

    _install_line_filter(json.loads(sys.stdin.read()))
    poodle.cli.main(args=poodle_args, prog_name="poodle")  # exits through sys.exit
    return 0  # pragma: no cover


#: Environment variables that change the diff text git prints, which the hook strips from every git
#: call it makes. `GIT_DIFF_OPTS` beats `-U0` (a value like `--unified=3` widens every hunk) and
#: `GIT_EXTERNAL_DIFF` names another program to print the diff (`--no-ext-diff` overrides it too,
#: so this is a second guard). git's other variables for diffs, `GIT_DIFF_PATH_COUNTER` and
#: `GIT_DIFF_PATH_TOTAL`, are set by git for an external diff program and change nothing here.
_DIFF_ENV_VARS = ("GIT_DIFF_OPTS", "GIT_EXTERNAL_DIFF")


def _git_env() -> dict[str, str]:
    """This process's environment without the variables in `_DIFF_ENV_VARS`."""
    return {k: v for k, v in os.environ.items() if k not in _DIFF_ENV_VARS}


def _git_lines(args: list[str]) -> list[str]:
    result = subprocess.run(
        ["git", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        env=_git_env(),
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def changed_gdmutant_files(base_ref: str = "origin/main") -> list[str]:
    """Every Python file under `MUTATED_FOLDERS` this working tree changes relative to `base_ref`.

    Three sources, unioned, because leaving any one out makes this gate silently measure nothing:

    * ``{base_ref}...HEAD`` — what a pull request contains. This alone is what CI needs.
    * ``git diff HEAD`` — staged and unstaged edits that are not committed yet.
    * untracked files — a brand-new module is the change most worth mutating, and it appears in
      neither diff.

    The uncommitted sources are the reason this is not just the first one. Mutation testing is a
    manual definition-of-done here ("run it on changed logic before merge"), so the natural moment
    to run it locally is with the work still dirty — and a commit-range diff sees nothing then.
    That printed "nothing to mutate" and exited 0, which is indistinguishable from a real pass:
    this repo's recurring bug one, in the script hardened against exactly that shape by #260.
    Measured 2026-09-07 on three genuinely-changed files that this gate reported as no change.
    """
    committed = _git_lines(["diff", "--name-only", f"{base_ref}...HEAD", "--", *MUTATED_FOLDERS])
    uncommitted = _git_lines(["diff", "--name-only", "HEAD", "--", *MUTATED_FOLDERS])
    untracked = _git_lines(["ls-files", "--others", "--exclude-standard", "--", *MUTATED_FOLDERS])
    files = dict.fromkeys([*committed, *uncommitted, *untracked])  # de-duped, order kept
    return [f for f in files if f.endswith(".py") and Path(f).is_file()]


#: Every user setting that changes the `-U0` diff `parse_added_lines` reads is pinned by a flag, so
#: the hook reads the same thing on every machine. A flag beats the setting it names.
#:
#: * `diff.external`, `diff.<driver>.command`: `--no-ext-diff` (another program's output).
#: * `diff.<driver>.textconv`: `--no-textconv` (diffs converted text, so line numbers can differ).
#: * `diff.<driver>.binary`: `--text` (a "Binary files differ" line has no hunk at all).
#: * `color.diff`, `color.ui`: `--no-color` (escape codes inside every header).
#: * `diff.mnemonicPrefix`, `diff.noprefix`, `diff.srcPrefix`, `diff.dstPrefix`: `--src-prefix`
#:   and `--dst-prefix` (the `+++ b/` header is how the parser finds a file).
#: * `diff.interHunkContext`: `--inter-hunk-context=0` (nearby hunks fuse, and the fused header
#:   counts the unchanged lines between them as changed).
#: * `diff.relative`: `--no-relative` (paths relative to the current folder, not the repository).
#: * `diff.context`: `-U0` in the call. `diff.renames`: `-M` in the call.
#:
#: The environment variables `GIT_DIFF_OPTS` and `GIT_EXTERNAL_DIFF` are removed from the call's
#: environment instead (see `_DIFF_ENV_VARS`).
#:
#: Not pinned, with the reason: `diff.suppressBlankEmpty` (only changes context lines, and there are
#: none at `-U0`), `diff.algorithm` and `diff.indentHeuristic` (a different but valid alignment of
#: the same change), `diff.orderFile` (file order, which the parser ignores), `diff.renameLimit`
#: (past it a rename reads as a delete plus an add, which only adds lines to check),
#: `diff.ignoreSubmodules` and `diff.submodule` (the paths here are Python files), `diff.wordRegex`,
#: `diff.colorMoved*`, `diff.wsErrorHighlight`, `diff.statGraphWidth` and `diff.dirstat` (colors,
#: word diffs and stat output, none of which is read).
_DIFF_PINS = [
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-relative",
    "--text",
    "--inter-hunk-context=0",
    "--src-prefix=a/",
    "--dst-prefix=b/",
]


def _git_text(args: list[str]) -> str:
    result = subprocess.run(["git", *args], capture_output=True, check=True, env=_git_env())
    # Bytes, decoded here: text mode turns a lone CR in an added line into a newline, which
    # `parse_added_lines` would then read as the end of that line.
    return result.stdout.decode("utf-8", errors="replace")


def parse_added_lines(diff_text: str) -> dict[str, list[list[int]]] | None:
    """Added or changed line ranges per file, from `git diff -U0` output.

    Returns ``None`` when a file name is quoted (git quotes odd characters), because the name can
    no longer be matched to a path: the caller then keeps whole files rather than guess. A file
    with only deleted lines gets an empty list, which is not the same as being absent.

    A `+++ ` line only counts inside a file's header. An added line whose text starts with `++ `
    also reads `+++ ` in a hunk, and must not be mistaken for a new file."""
    result: dict[str, list[list[int]]] = {}
    current: str | None = None
    in_header = False
    for line in diff_text.split("\n"):  # not splitlines(): it also breaks on U+2028, \x0c, \x85
        if line.startswith("diff --git "):
            in_header = True
            current = None
        elif in_header and line.startswith("+++ "):
            name = line[4:].split("\t")[0]
            if name.startswith('"'):
                return None
            current = name[2:] if name.startswith("b/") else None  # "/dev/null": a deleted file
            if current is not None:
                result.setdefault(current, [])
        elif line.startswith("@@"):
            in_header = False
            hunk = _HUNK_HEADER.match(line)
            if hunk and current is not None:
                start = int(hunk.group(1))
                length = 1 if hunk.group(2) is None else int(hunk.group(2))
                if length:  # a pure deletion has length 0 and adds no line
                    result[current].append([start, start + length - 1])
    return result


def _has_lone_cr(path: str) -> bool:
    """True when the file holds a carriage return that is not half of a CRLF.

    git numbers lines by newline only, but poodle's numbers come from Python's `ast`, which also
    counts a lone CR as a line break, so below one the two disagree by a line. CRLF counts once in
    both. A file that cannot be read says nothing here: the diff decides, as before."""
    try:
        return b"\r" in Path(path).read_bytes().replace(b"\r\n", b"")
    except OSError:
        return False


def changed_line_ranges(files: list[str], base_ref: str = "origin/main") -> dict[str, LineRanges]:
    """For each file, which of its lines this working tree adds or changes relative to `base_ref`.

    The same three sources as `changed_gdmutant_files`, read as ONE diff of the working tree
    against the merge base, so a line edited after a commit is numbered once, in today's file:

    * a tracked file: its added and changed lines (rename detection on, so a renamed file only
      counts the lines edited on top of the rename, and a pure rename counts none);
    * an untracked file: all of its lines, since all of them are new;
    * a file git does not list at all: ``None``, meaning "cannot tell", so the whole file is kept.
      This never narrows a file on a guess.
    """
    untracked = set(
        _git_lines(["ls-files", "--others", "--exclude-standard", "--", *MUTATED_FOLDERS])
    )
    tracked = set(_git_lines(["ls-files", "--", *MUTATED_FOLDERS]))
    diffed: dict[str, list[list[int]]] | None = None
    diff_read = False
    ranges: dict[str, LineRanges] = {}
    for f in files:
        if _has_lone_cr(f):
            ranges[f] = None  # line numbers disagree with poodle's: keep the whole file
        elif f in untracked:
            n = len(Path(f).read_text(encoding="utf-8", errors="replace").splitlines())
            ranges[f] = [[1, max(n, 1)]]
        elif f in tracked:
            if not diff_read:
                merge_base = _git_lines(["merge-base", base_ref, "HEAD"])[0]
                diffed = parse_added_lines(
                    _git_text(
                        ["-c", "core.quotepath=off", "diff", "-U0", *_DIFF_PINS]
                        + ["-M", merge_base, "--", *MUTATED_FOLDERS]
                    )
                )
                diff_read = True
            ranges[f] = None if diffed is None else diffed.get(f, [])
        else:
            ranges[f] = None
    return ranges


def pre_commit_may_have_hidden_changes() -> bool:
    """True when pre-commit started this run and may have set unstaged changes aside first.

    `pre-commit run` without `--all-files` or `--files` saves every unstaged change to a patch,
    checks the tracked files out to match the index, runs the hooks, and then puts the changes
    back. A change that was only unstaged is then missing from the tree this script reads, which
    printed "nothing to mutate" and passed. pre-commit tells a hook neither way, but the set-aside
    always leaves the tracked files equal to the index, so an unstaged change still in the tree
    proves it did not happen. With none, the run cannot tell, and says so."""
    if not os.environ.get("PRE_COMMIT"):
        return False
    cmd = ["git", "diff", "--quiet", "--ignore-submodules", "--no-ext-diff", "--no-textconv"]
    result = subprocess.run(cmd, capture_output=True, env=_git_env())
    if result.returncode not in (0, 1):
        raise subprocess.CalledProcessError(result.returncode, cmd, result.stdout, result.stderr)
    return result.returncode == 0


def resolve_max_mutants(cmd_line_value: int | None) -> int:
    """--max-mutants overrides GDMUTANT_MUTATION_BASELINE_MAX_MUTANTS, which overrides
    DEFAULT_MAX_MUTANTS."""
    if cmd_line_value is not None:
        return cmd_line_value
    raw = os.environ.get(MAX_MUTANTS_ENV_VAR)
    if raw is None:
        return DEFAULT_MAX_MUTANTS
    try:
        return int(raw)
    except ValueError:
        print(
            f"check_mutation_baseline: ignoring invalid {MAX_MUTANTS_ENV_VAR}={raw!r} "
            f"(not an int) -- using default {DEFAULT_MAX_MUTANTS}"
        )
        return DEFAULT_MAX_MUTANTS


def _python_with_poodle() -> list[str]:
    """The command that starts a Python able to import poodle.

    This interpreter when it already can, which is true in the project's own environment and
    inside every poodle trial. `uv run python` otherwise, for pre-commit's minimal hook
    environment. Always going through `uv run` cost about 2 seconds per call inside a poodle
    trial: each trial is a fresh copy of the project with no `.venv`, so uv built a whole new
    environment every time, and the suite calls this once per surviving mutant."""
    if importlib.util.find_spec("poodle") is not None:
        return [sys.executable]
    return ["uv", "run", "python"]


def count_mutants_per_file(
    files: list[str],
    config_path: str = "poodle.toml",
    line_ranges: dict[str, LineRanges] | None = None,
) -> dict[str, int]:
    """Ask poodle how many mutants it would generate for each file, without running a single
    test. Returns a mapping from posix-style repo-relative path (matching what
    changed_gdmutant_files returns, since git always uses "/") to mutant count.

    With `line_ranges`, only the mutants on those lines are counted, which is exactly the set the
    real run keeps."""
    result = subprocess.run(
        [*_python_with_poodle(), str(Path(__file__).resolve()), _POODLE_COUNT_FLAG],
        input=json.dumps({"config": config_path, "files": files, "ranges": line_ranges or {}}),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    counts: dict[str, int] = json.loads(result.stdout)
    return counts


def select_files_within_cap(
    files: list[str], counts: dict[str, int], max_mutants: int
) -> tuple[list[str], list[tuple[str, int]]]:
    """Choose which changed files fit inside the mutant cap.

    Smallest files first, so the cap covers as many files as possible instead of being spent
    entirely on whichever file the diff happened to list first. A file that alone holds more
    mutants than the whole cap is skipped outright -- this never runs a file partially.

    Returns (included, skipped), where skipped is [(file, mutant_count), ...] in the order the
    files were dropped (largest last, since the loop hands back leftovers in ascending order).
    """
    ordered = sorted(files, key=lambda f: counts.get(f, 0))
    included: list[str] = []
    skipped: list[tuple[str, int]] = []
    total = 0
    for f in ordered:
        n = counts.get(f, 0)
        if total + n <= max_mutants:
            included.append(f)
            total += n
        else:
            skipped.append((f, n))
    return included, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-mutants",
        type=int,
        default=None,
        help=(
            f"Cap on total mutants run before files get dropped (default {DEFAULT_MAX_MUTANTS}, "
            f"or {MAX_MUTANTS_ENV_VAR} if that env var is set)."
        ),
    )
    args = parser.parse_args(argv)
    max_mutants = resolve_max_mutants(args.max_mutants)

    if pre_commit_may_have_hidden_changes():
        print(
            "check_mutation_baseline: pre-commit started this run, and the tracked files match the "
            "index. pre-commit may have set unstaged changes aside before this hook ran, so "
            "changed lines may be missing from this run, and it cannot report a pass. --all-files "
            "does not help on a tree with no unstaged change. Run it directly instead: "
            "uv run python scripts/check_mutation_baseline.py"
        )
        return 1

    files = changed_gdmutant_files()
    if not files:
        # Names all three sources this checks, not just the commit range. The message used to say
        # "vs origin/main" alone, which sent anyone debugging "why was my dirty-tree change not
        # mutated?" back to the one front that was never the problem.
        print(
            f"no {' or '.join(f + '/' for f in MUTATED_FOLDERS)} .py files changed vs origin/main, "
            "in the working tree, or untracked -- nothing to mutate"
        )
        return 0

    line_ranges = changed_line_ranges(files)
    print(
        f"check_mutation_baseline: mutating the changed lines of {len(files)} changed file(s): "
        f"{', '.join(files)}"
    )

    try:
        counts = count_mutants_per_file(files, line_ranges=line_ranges)
    except subprocess.CalledProcessError as exc:
        print(
            "check_mutation_baseline: could not count mutants per file -- aborting instead of "
            "risking an uncapped run:"
        )
        print(exc.stdout)
        print(exc.stderr)
        return 1

    total = sum(counts.get(f, 0) for f in files)
    print(
        f"check_mutation_baseline: {total} mutant(s) on the changed lines of {len(files)} file(s), "
        f"cap is {max_mutants}"
    )

    if total == 0:
        # Files changed, but poodle's own mutant generation found nothing to mutate in any of
        # them (e.g. the diff only touched blank lines, comments, or constructs no mutator
        # covers). Running poodle here would report "0 survivors out of 0 mutants" -- a passing
        # score that measured nothing, indistinguishable from a real clean run. That is exactly
        # the "gate that passes without checking anything" shape AGENTS.md calls out, so this
        # fails loud instead of falling through to the poodle run below.
        print(
            "check_mutation_baseline: 0 mutants generated on the changed lines -- nothing was "
            "actually checked, not a clean run. Failing instead of reporting a false pass."
        )
        for f in files:
            if line_ranges.get(f) == []:
                print(
                    f"  {f}: no line was added or changed (a change that only deletes lines, or "
                    "a rename with no edit), so there is nothing to mutate"
                )
        return 1

    if total > max_mutants:
        files, skipped = select_files_within_cap(files, counts, max_mutants)
        skipped_total = sum(n for _, n in skipped)
        print(
            f"check_mutation_baseline: over the cap ({total} > {max_mutants}) -- skipping "
            f"{len(skipped)} file(s), {skipped_total} mutant(s), to stay inside single-digit "
            "minutes. Raise --max-mutants (or "
            f"{MAX_MUTANTS_ENV_VAR}) to cover them too:"
        )
        for f, n in skipped:
            print(f"  SKIPPED {f} ({n} mutants)")
        if not files:
            # Same shape as the `total == 0` guard above: every changed file individually exceeds
            # the cap, poodle never runs, and nothing was actually measured. Returning 0 here would
            # be the same false "clean pass" this PR's other fix exists to close, just reached from
            # the sibling branch instead.
            print(
                "check_mutation_baseline: every changed file alone exceeds the cap -- nothing "
                "was actually checked, not a clean run. Raise --max-mutants (or "
                f"{MAX_MUTANTS_ENV_VAR}) to cover at least one, or split the diff."
            )
            return 1
        print(f"check_mutation_baseline: running poodle on the remaining {len(files)} file(s)")

    only_args: list[str] = []
    for f in files:
        only_args += ["--only", f]

    # Force UTF-8 on the poodle run. Without it, poodle evaluates every mutant correctly and then
    # dies writing its own report: `reporters/basic.py` echoes each surviving mutant's unified diff,
    # and a diff carrying any non-ASCII character raises `UnicodeEncodeError` out of `cp1252.py` on
    # a default Windows console. The mutants all ran, the summary line printed, and the exit was
    # still a traceback with no survivor list, which reads as "the sweep hangs at the end" rather
    # than as an encoding bug. AGENTS.md already names cp1252 as a Windows trap for gdmutant's own
    # output; this is the same trap, one tool over. Observed 2026-09-15 on a 278-mutant sweep: it
    # crashed at this point without these two variables, and wrote its full report with them.
    # Also neutralise the machine's global `core.hooksPath` for every git this sweep spawns.
    # Several tests build a throwaway repo in a temp directory and commit to it, and a globally set
    # hooks path makes each of those commits run the operator's own secret-scan gate against a
    # one-file scratch repo. Measured 2026-09-16 on the plain suite, same commit, alternating two
    # runs each: 66s and 63s with those hooks firing, 25s and 28s without. A sweep pays that once
    # per mutant, for a backstop that exists to guard real commits and that cannot change any
    # mutant's verdict. poodle's runner copies `os.environ` into each trial
    # (`run_env = os.environ.copy()`), so setting it here reaches every one of them.
    # The hooks path is the null device, a path that can never hold a hook, and not an empty
    # value: on Windows, Python writing an empty value back (a test's `monkeypatch` undo does)
    # deletes the variable, and git then refuses every call over the missing GIT_CONFIG_VALUE_0.
    # A mutant can drop the guard that keeps a test away from the real `gh`, and some scripts change
    # live repository settings through it. `gh` uses GH_TOKEN before any stored login, so a token
    # that is not real makes GitHub refuse every call from a trial.
    env = {
        **os.environ,
        "GH_TOKEN": NO_GITHUB_ACCESS,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": os.devnull,
    }
    # The ranges go in on stdin, as for the count: a long diff would not fit a command line.
    result = subprocess.run(
        [
            # Always `uv run`: poodle's trials run `pytest` by name from PATH, and a bare
            # interpreter without an activated venv would find some other pytest.
            "uv",
            "run",
            "python",
            str(Path(__file__).resolve()),
            _POODLE_RUN_FLAG,
            "-c",
            "poodle.toml",
            *only_args,
        ],
        input=json.dumps({f: line_ranges.get(f) for f in files}),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    print(result.stdout)
    if result.returncode != 0:
        # poodle's own fail_under is unset, so a clean run with surviving mutants still exits 0 --
        # any nonzero here means it didn't produce a meaningful score at all (clean-run failure, no
        # mutants found, a usage error, ...), not just "some mutants survived."
        print(
            f"check_mutation_baseline: poodle exited {result.returncode} -- did not produce a "
            "meaningful score (see output above)."
        )
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == _POODLE_COUNT_FLAG:
        sys.exit(_poodle_count_main())
    if len(sys.argv) > 1 and sys.argv[1] == _POODLE_RUN_FLAG:
        sys.exit(_poodle_run_main(sys.argv[2:]))
    sys.exit(main())
