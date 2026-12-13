"""List the bug fixes the bug-finding study may use, from git history alone.

The rule, fixed before anything was run (docs/design/bug-finding-study.md):

1. A candidate is a commit, reachable from the pinned commit below and not a merge, that changes
   the add-on's own GDScript and also changes GDScript in a test folder listed below.
2. It is dropped when its title does not name a fix (`_FIX`), or when the project at that commit
   is not a Godot 4 project, the only kind gdmutant reads.
3. Every other candidate is "to check". The rest of the rule is settled on GitHub's runners, never
   here: which of GUT's test folders count, whether the fix's test fails before it and passes
   after it, and whether the older tests are steady.

Nothing is dropped by opinion, so a fix can't be left out for giving an unwelcome result. The rule
misses fixes whose title doesn't say so. The list holds the word that matched, not the title.

Usage: python scripts/list_study_fixes.py <folder of bare clones> <output .csv>
where the folder holds one `git clone --bare` of each project, named `<repo>.git`.
"""

from __future__ import annotations

import csv
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Project:
    repo: str
    pinned: str
    licence: str
    source: str
    tests: tuple[str, ...]


# The licence of each is read from its own file at the pinned commit.
PROJECTS = (
    Project(
        "bitbrain/beehave",
        "fe589153fa780a3f88989578ceb5f539afffb7c2",
        "MIT",
        "addons/beehave/",
        ("test/",),
    ),
    Project(
        "bitwes/Gut",
        "cf45f668709d988346e766afee916d4169a9283b",
        "MIT",
        "addons/gut/",
        # The last two held tests while GUT was moved to Godot 4.
        ("test/unit/", "test/integration/", "test/ported_to_4/", "tests_4_0/"),
    ),
    Project(
        "MikeSchulze/gdUnit4",
        "74af94006ed0adb2acc199031469f0b76801c851",
        "MIT",
        "addons/gdUnit4/",
        ("addons/gdUnit4/test/",),
    ),
    Project(
        "nathanhoad/godot_dialogue_manager",
        "cade9fe05256f593e0363e93650938f8f1c67964",
        "MIT",
        "addons/dialogue_manager/",
        ("tests/",),
    ),
)

COLUMNS = ("project", "commit", "date", "godot", "verdict", "reason", "fix_word")
_FIX = re.compile(r"\b(fix(es|ed|ing)?|bug(s|fix)?|regression|crash(es|ed)?)\b", re.IGNORECASE)
_LOG = ("log", "--no-merges", "--no-renames", "--format=%x1e%H%x1f%cs%x1f%s%x1f", "--name-only")


def git(clone: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "core.quotePath=false", "-C", str(clone), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed in {clone}: {done.stderr.strip()}")
    return done.stdout


def changes_source_and_tests(project: Project, files: list[str]) -> bool:
    scripts = [name for name in files if name.endswith(".gd")]
    tests = [name for name in scripts if name.startswith(project.tests)]
    return bool(tests) and any(
        name.startswith(project.source) for name in scripts if name not in tests
    )


def godot_version(project_file: str) -> str | None:
    """The Godot 4 version a `project.godot` names, or None when it is not a Godot 4 project."""
    if not re.search(r"^config_version=5\b", project_file, re.MULTILINE):
        return None
    named = re.search(r'^config/features=.*?"(4\.\d+)"', project_file, re.MULTILINE)
    return named[1] if named else "4"


def verdict(title: str, godot: str | None) -> tuple[str, str]:
    if not _FIX.search(title):
        return "dropped", "the title does not name a fix"
    if godot is None:
        return "dropped", "not a Godot 4 project at this commit"
    return "to check", ""


def candidates(project: Project, clone: Path) -> Iterator[dict[str, str]]:
    found = False
    for entry in git(clone, *_LOG, project.pinned).split("\x1e")[1:]:
        commit, date, title, files = entry.split("\x1f")
        if not changes_source_and_tests(project, files.split("\n")):
            continue
        found = True
        listed = git(clone, "ls-tree", "--name-only", commit, "project.godot")
        godot = godot_version(git(clone, "show", f"{commit}:project.godot")) if listed else None
        kept, reason = verdict(title, godot)
        word = _FIX.search(title)
        values = (project.repo, commit, date, godot or "", kept, reason, word[0] if word else "")
        yield dict(zip(COLUMNS, values, strict=True))
    if not found:
        raise SystemExit(f"{project.repo}: no candidate at all, so its folders have moved")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    clones, output = map(Path, argv)
    rows = [
        row
        for project in PROJECTS
        for row in candidates(project, clones / f"{project.repo.split('/')[1]}.git")
    ]
    with output.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    for project in PROJECTS:
        mine = [row["verdict"] for row in rows if row["project"] == project.repo]
        print(f"{project.repo}: {len(mine)} candidates, {mine.count('to check')} to check")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
