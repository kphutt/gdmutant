"""Repeatable dogfood harness — run gdmutant against a real, large GDScript codebase (GdUnit4).

gdmutant's own corpus is tiny and hand-built. Real adoption bugs only show up on a real tree: the
GdUnit4 dogfood immediately surfaced a whole-directory run aborting at exit 2 on
the *one* file gdtoolkit couldn't parse. This harness makes that dogfood **repeatable** so a
regression can't creep back, and is wired to run the same way locally and in CI: `ci.yml`'s
GdUnit4 self-test worker builds a clone of the two pinned tags (``scripts/fetch_gdunit4_tags.py``)
and runs this file against it.

It is **env-gated** on ``GDMUTANT_GDUNIT4_CLONE`` (the path to a GdUnit4 checkout), so a plain
``uv run pytest`` — local dev and the ``verify`` CI job — auto-skips it with zero config. Run it
with, e.g.::

    git clone https://github.com/godot-gdunit-labs/gdUnit4 ~/gdunit4-dogfood
    GDMUTANT_GDUNIT4_CLONE=~/gdunit4-dogfood uv run pytest tests/test_dogfood_gdunit4.py

Each check runs once per GdUnit4 release in ``GDUNIT4_VERSIONS`` (the floor of the README's "6.x"
claim, and the pin), one test id per version. A version's files are read from the clone's git
objects at its tag (``tests/dogfood_clone.py``), so the clone's working tree is never touched. With
the variable unset every test skips; with it set but a tag missing from that clone the tests fail,
because a gate must not pass by skipping when its input is present but wrong.

Both checks are **Godot-free** (gdtoolkit parse + the ``--dry-run`` mutant-generation path), so they
are fast (~4s) and cheap enough to gate. The *real*-Godot run of GdUnit4's own suite for survivor
evidence is a separate, much slower step, deliberately not a per-run check.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from dogfood_clone import GDUNIT4_VERSIONS, extract_addon_src, unparseable_in_cli_selection

from gdmutant.adapters.gdscript import is_valid_gdscript

_CLONE = os.environ.get("GDMUTANT_GDUNIT4_CLONE")

pytestmark = pytest.mark.skipif(
    not _CLONE, reason="set GDMUTANT_GDUNIT4_CLONE=<gdUnit4 checkout> to run the dogfood harness"
)


@pytest.fixture(scope="module", params=GDUNIT4_VERSIONS)
def src_dir(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The GdUnit4 addon source tree at one release's tag, the mutation target (its ``test/`` dirs
    are auto-skipped). A tag missing from the clone fails here, loudly, instead of skipping."""
    assert _CLONE is not None  # pytestmark guarantees this; narrows the type for mypy
    tag: str = request.param
    return extract_addon_src(Path(_CLONE).expanduser(), tag, tmp_path_factory.mktemp(tag))


# Observed 2026-07-19 on godot-gdunit-labs/gdUnit4: 232/233 .gd parse (99.57%); one file
# (doubler/GdUnitClassDoubler.gd) hits a real gdtoolkit grammar gap. The floor is set well below
# that so gdtoolkit *improving*, or one more odd file appearing, won't flake — but a real parser
# regression that silently drops a swathe of files trips it.
_MIN_PARSE_RATE = 0.99
_MIN_FILE_COUNT = 200  # sanity: we're actually pointed at the full addon, not an empty/partial tree


def test_gdunit4_src_parse_coverage_stays_high(src_dir: Path) -> None:
    """The gdtoolkit oracle must keep parsing the overwhelming majority of a real codebase. This is
    the canary for a parser regression (a gdtoolkit bump, or a construct that newly fails) that
    would otherwise quietly shrink every directory run's mutation set."""
    files = sorted(src_dir.rglob("*.gd"))
    assert len(files) >= _MIN_FILE_COUNT, (
        f"expected the full addon tree, found only {len(files)} .gd"
    )
    unparseable = [f for f in files if not is_valid_gdscript(f.read_text(encoding="utf-8"))]
    rate = 1 - len(unparseable) / len(files)
    assert rate >= _MIN_PARSE_RATE, (
        f"parse coverage dropped to {rate:.4f} ({len(unparseable)}/{len(files)} unparseable) — "
        f"below the {_MIN_PARSE_RATE:.2f} floor; likely a gdtoolkit regression. Unparseable:\n  "
        + "\n  ".join(str(f) for f in unparseable)
    )


def test_gdunit4_whole_src_dry_run_completes_over_the_unparseable_file(src_dir: Path) -> None:
    """The regression guard, against the *real* tree that surfaced it: a whole-directory
    ``--dry-run`` must complete (exit 0) and skip the odd file with a note — not abort at exit 2 on
    the first thing gdtoolkit can't parse. Godot-free, so it stays a fast per-run check."""
    src = src_dir
    completed = subprocess.run(
        [sys.executable, "-m", "gdmutant.cli", "run", str(src), "--dry-run"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    detail = (
        f"\n--- stderr ---\n{completed.stderr[-800:]}"
        f"\n--- stdout tail ---\n{completed.stdout[-400:]}"
    )
    assert completed.returncode == 0, f"whole-dir dry-run aborted (regression){detail}"
    # A file gdtoolkit can't parse must be reported as skipped, not silently missing or fatal. Which
    # release has one is read from the tree (v6.0.0 and v6.2.3 both have GdUnitClassDoubler.gd), so
    # the note is required exactly when the CLI's own file selection holds such a file.
    if unparseable_in_cli_selection(src):
        assert "gdtoolkit couldn't parse" in completed.stderr, (
            f"expected a skip note for the odd file{detail}"
        )
    # And the run must have actually produced mutants — not a no-op exit 0. Every mutated file
    # prints a "<N> mutants for <path>:" header, so sum the real counts. A bare "mutants for"
    # substring check would be a no-op: list_mutants prints that header even at N=0, so it couldn't
    # catch a regression that silently zeroes generation across the tree — the very failure class
    # this guards. Observed 2026-07-19: 10,440 mutants over 227 files; the floor leaves
    # wide headroom (new operators only ever add) while still catching a near-total collapse.
    total_mutants = sum(
        int(line.split(" ", 1)[0])
        for line in completed.stdout.splitlines()
        if " mutants for " in line
    )
    assert total_mutants > 1000, (
        f"whole-src dry-run generated only {total_mutants} mutants — near-total collapse{detail}"
    )
