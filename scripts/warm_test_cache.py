"""Fill pytest's cache of compiled test files before the suite runs on a fresh machine.

pytest rewrites each test file's asserts and caches the result. On a fresh runner that cache is
empty, so every pytest-xdist worker rewrites every file, slowed down by the coverage tracer.
This collects the test files once, with no coverage, split over one process per core.

    uv run python scripts/warm_test_cache.py

It never fails the build: a test file that cannot be collected fails in the suite, which shows why.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
COLLECT = ("-m", "pytest", "--collect-only", "-q", "--no-cov", "-p", "no:xdist")


def shares(files: dict[str, int], count: int) -> list[list[str]]:
    """Split ``files`` (name -> size) into at most ``count`` lists of about the same total size."""
    split: list[list[str]] = [[] for _ in range(count)]
    totals = [0] * count
    for name in sorted(files, key=lambda name: (-files[name], name)):
        least = totals.index(min(totals))
        split[least].append(name)
        totals[least] += files[name]
    return [share for share in split if share]


def main() -> int:
    if sys.dont_write_bytecode:
        print("test cache: not filled, because this Python writes no bytecode")
        return 0
    files = {str(path): path.stat().st_size for path in (REPO / "tests").glob("test_*.py")}
    children = [
        subprocess.Popen([sys.executable, *COLLECT, *share], cwd=REPO, stdout=subprocess.DEVNULL)
        for share in shares(files, os.cpu_count() or 1)
    ]
    failed = sum(child.wait() != 0 for child in children)
    print(f"test cache: {len(files)} files in {len(children)} processes, {failed} failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
