#!/usr/bin/env python3
"""Build the gdUnit4 clone the dogfood test reads, from two pinned upstream tags.

``tests/test_dogfood_gdunit4.py`` reads each release it covers out of a git clone named by
``GDMUTANT_GDUNIT4_CLONE`` (``git archive`` at each tag, see ``tests/dogfood_clone.py``). This
script supplies the smallest clone that can answer: a bare repository holding exactly the two
pinned tag commits, each fetched at depth 1, and nothing else.

Two folders, so the download can be cached and the cache can be checked:

- ``--objects DIR`` holds git's object store and nothing else. When it is missing or empty, the
  objects are fetched from upstream, and each upstream tag must resolve to the commit pinned in
  ``PINS`` below, or the script fails. This is the only path that touches the network.
- ``--clone DIR`` is always built fresh from ``--objects``: a new bare repository with this
  script's own config, the tags pointed at the pinned commits, and ``git fsck --full`` over every
  object. A git object's name is the hash of its content, so a changed byte in any object fails
  ``fsck``. A cached object store gets exactly the same check as a fresh download, so a poisoned
  cache fails the way a tampered download does. Only the object store is cached, never a config
  file or a hook, so nothing a cache holds can run.

Usage::

    python scripts/fetch_gdunit4_tags.py --objects <dir> --clone <dir>
    python scripts/fetch_gdunit4_tags.py --print-cache-key

Standard library only, and git on PATH.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

UPSTREAM = "https://github.com/godot-gdunit-labs/gdUnit4"

# --- the pins -----------------------------------------------------------------------------------
# Each tag the dogfood covers, and the commit it must resolve to upstream. v6.0.0 is the floor of
# the README's "gdUnit4 6.x" claim; v6.2.3 is the release scripts/install_gdunit4.py pins (a test
# keeps the two in step). Read from the GitHub API on 2026-12-06: both are lightweight tags.
PINS = {
    "v6.0.0": "da9ab00119492b5673d13cbd959c909bde00d4b7",
    "v6.2.3": "f2e4f8679ebd28e27ef523a4fb7b09e8337bfce9",
}
# ------------------------------------------------------------------------------------------------

_FETCH_ATTEMPTS = 3

#: git exports these to point subprocesses at the invoking repository
#: (as in tests/dogfood_clone.py).
_GIT_ENV_LEAKS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


class CloneError(RuntimeError):
    """The clone could not be built, or what it was built from failed a check."""


def cache_key(pins: dict[str, str]) -> str:
    """The cache key: every pinned tag and commit, so moving any pin misses the cache."""
    return "gdunit4-tags-" + "-".join(f"{tag}-{sha}" for tag, sha in sorted(pins.items()))


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_LEAKS}
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=env,
    )


def _peeled(repo: Path, tag: str) -> str:
    """The commit ``tag`` resolves to in ``repo``, or an empty string when it does not."""
    found = _git("-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    return found.stdout.strip() if found.returncode == 0 else ""


def has_objects(objects: Path) -> bool:
    """Whether ``objects`` holds anything: a restored cache, or an earlier fetch."""
    return objects.is_dir() and any(objects.iterdir())


def fetch_objects(upstream: str, pins: dict[str, str], objects: Path) -> None:
    """Fetch each pinned tag from ``upstream`` at depth 1 into ``objects``.

    Fails, writing nothing to ``objects``, when an upstream tag is missing or resolves to any
    commit but its pin."""
    refspecs = [f"+refs/tags/{tag}:refs/tags/{tag}" for tag in sorted(pins)]
    with tempfile.TemporaryDirectory() as tmp_name:
        staging = Path(tmp_name) / "staging.git"
        init = _git("init", "--bare", "--quiet", str(staging))
        if init.returncode != 0:
            raise CloneError(f"git init failed: {init.stderr.strip()}")
        fetched = None
        for _ in range(_FETCH_ATTEMPTS):
            fetched = _git(
                "-C", str(staging), "fetch", "--depth=1", "--no-tags", upstream, *refspecs
            )
            if fetched.returncode == 0:
                break
        assert fetched is not None
        if fetched.returncode != 0:
            raise CloneError(
                f"git fetch from {upstream} failed after {_FETCH_ATTEMPTS} attempts: "
                f"{fetched.stderr.strip()}"
            )
        for tag, sha in sorted(pins.items()):
            got = _peeled(staging, tag)
            if got != sha:
                raise CloneError(
                    f"upstream tag {tag} resolves to {got or 'nothing'}, not the pinned {sha}. "
                    "If the pin moved on purpose, update PINS; if not, do not trust this download."
                )
        objects.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(staging / "objects", objects, dirs_exist_ok=True)


def assemble(objects: Path, clone: Path, pins: dict[str, str]) -> None:
    """Build a fresh bare clone at ``clone`` from ``objects`` and check every object in it.

    The same check runs whether ``objects`` came from upstream a moment ago or from a cache."""
    if clone.exists():
        raise CloneError(f"{clone} already exists; the clone is only ever built fresh")
    if (objects / "info" / "alternates").exists():
        raise CloneError(f"{objects} names other object stores (info/alternates); refusing it")
    init = _git("init", "--bare", "--quiet", str(clone))
    if init.returncode != 0:
        raise CloneError(f"git init failed: {init.stderr.strip()}")
    shutil.copytree(objects, clone / "objects", dirs_exist_ok=True)
    # Depth 1: each pinned commit is a shallow boundary, so fsck does not look for its parents.
    shallow = "".join(sha + "\n" for sha in sorted(pins.values()))
    (clone / "shallow").write_bytes(shallow.encode("ascii"))
    for tag, sha in sorted(pins.items()):
        made = _git("-C", str(clone), "update-ref", f"refs/tags/{tag}", sha)
        if made.returncode != 0:
            raise CloneError(f"the pinned commit {sha} ({tag}) is not there: {made.stderr.strip()}")
        if _peeled(clone, tag) != sha:
            raise CloneError(f"{sha} ({tag}) is not a commit")
    checked = _git("-C", str(clone), "fsck", "--full", "--no-dangling")
    if checked.returncode != 0:
        raise CloneError(
            "git fsck found objects whose content does not match their names; the download or "
            f"the cache is corrupt or tampered. Do not use it.\n{checked.stdout}{checked.stderr}"
        )


def build(upstream: str, pins: dict[str, str], objects: Path, clone: Path) -> str:
    """Fetch on a cache miss, then always assemble and check. Returns what supplied the objects."""
    source = "cache"
    if not has_objects(objects):
        fetch_objects(upstream, pins, objects)
        source = "upstream"
    assemble(objects, clone, pins)
    return source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--objects", type=Path, help="the git object store; cached in CI")
    parser.add_argument("--clone", type=Path, help="where to build the bare clone")
    parser.add_argument("--print-cache-key", action="store_true", help="print the cache key")
    args = parser.parse_args(argv)
    if args.print_cache_key:
        print(cache_key(PINS))
        return 0
    if args.objects is None or args.clone is None:
        parser.error("--objects and --clone are both required")
    try:
        source = build(UPSTREAM, PINS, args.objects, args.clone)
    except CloneError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if source == "cache":
        print(f"Cache hit: using the cached gdUnit4 objects in {args.objects}.")
    else:
        print(f"Cache miss: fetched {', '.join(sorted(PINS))} from {UPSTREAM}.")
    tags = ", ".join(f"{tag} at {sha[:12]}" for tag, sha in sorted(PINS.items()))
    print(f"Built {args.clone}: {tags}, every object checked by git fsck (verified).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
