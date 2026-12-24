"""Mutate every line of `scripts/`, one script at a time, against the tests that load it.

    uv run python scripts/mutate_scripts.py 1 4    # the first of four shares

`.github/workflows/mutation-scripts.yml` runs all four shares. Surviving mutants do not fail the
run: they are listed in its log. A script that got no score fails it. A test that reaches a script
only through another script is not run, so a mutant only that test would catch is listed too.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO / "scripts"))

import check_mutation_baseline  # noqa: E402

PYTEST = "pytest -x -q "  # how the test command in poodle.toml starts
#: Runs every script, but finds them by listing the folder, so it names only a few of them.
RUNS_EVERY_SCRIPT = "tests/test_script_entry_points.py"


def tests_for(name: str, tests: dict[str, str]) -> list[str]:
    """The test files (name -> text) that load the script ``name``, by import or by path."""
    loads = re.compile(
        rf'["/]{name}(\.py)?"|^\s*(import|from|from scripts import) {name}\b', re.MULTILINE
    )
    return sorted(test for test, text in tests.items() if loads.search(text))


def mutate(name: str, tests: list[str], folder: Path) -> int:
    """Run poodle on one script with ``tests`` and `RUNS_EVERY_SCRIPT`, and return its exit code."""
    config = (REPO / "poodle.toml").read_text(encoding="utf-8")
    # Naming a file overrides --ignore, and one ignored suite fails when named without a Godot.
    ignored = re.findall(r"--ignore=([^\s\"]+)", config)
    tests = [test for test in tests if test not in ignored]
    if not tests:
        print(f"{name}: no test file loads it", flush=True)
        return 1
    tests = sorted({*tests, RUNS_EVERY_SCRIPT})
    if config.count(PYTEST) != 1:
        raise SystemExit(f"poodle.toml must hold {PYTEST!r} exactly once")
    ours = folder / "poodle.toml"
    ours.write_text(config.replace(PYTEST, f"{PYTEST}{' '.join(tests)} "), encoding="utf-8")
    print(f"=== scripts/{name}.py, tested by {' '.join(tests)}", flush=True)
    command = ["poodle", "-c", str(ours), "--only", f"scripts/{name}.py"]
    environment = {
        **os.environ,
        # Some scripts change live repository settings. No mutant may do it with the caller's login.
        "GH_TOKEN": check_mutation_baseline.NO_GITHUB_ACCESS,
        # Without this, poodle can crash on a Windows console when it prints a non-ASCII diff.
        "PYTHONUTF8": "1",
    }
    return subprocess.run(command, cwd=REPO, env=environment, check=False).returncode


def main(argv: list[str]) -> int:
    share, count = int(argv[0]), int(argv[1])
    sizes = {path.stem: path.stat().st_size for path in (REPO / "scripts").glob("*.py")}
    names = (
        ["_addon_install", "install_gdunit4", "install_gut"]
        if share == 1 and count and sizes
        else []
    )
    tests = {
        path.relative_to(REPO).as_posix(): path.read_text(encoding="utf-8")
        for path in (REPO / "tests").glob("test_*.py")
    }
    with tempfile.TemporaryDirectory() as folder:
        failed = [name for name in names if mutate(name, tests_for(name, tests), Path(folder))]
    print(f"{len(names) - len(failed)} of {len(names)} scripts scored. No score: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
