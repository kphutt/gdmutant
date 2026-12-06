"""Read one tag of a GdUnit4 clone without touching the clone's working tree.

``GDMUTANT_GDUNIT4_CLONE`` names a checkout of GdUnit4. The dogfood tests run over more than one
release of it, so each release's files come out of the clone's git objects with ``git archive``.
Nothing is checked out, so the user's clone keeps whatever branch and files it had. This module
reads no environment variable and downloads nothing.
"""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
from pathlib import Path

#: The floor of the README's "gdUnit4 6.x" claim, and the release `scripts/install_gdunit4.py` pins.
GDUNIT4_VERSIONS = ("v6.0.0", "v6.2.3")

#: Where the addon's source sits inside a GdUnit4 checkout.
ADDON_SRC = "addons/gdUnit4/src"


#: git exports these to point subprocesses at the invoking repo (as in tests/test_cli.py).
#: Inherited, a run from inside a git hook would make git act on the hook's repo, not on the clone.
GIT_ENV_LEAKS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def git_env() -> dict[str, str]:
    """The current environment without the variables that redirect git to another repository."""
    return {k: v for k, v in os.environ.items() if k not in GIT_ENV_LEAKS}


class TagNotInClone(AssertionError):
    """The clone is there, but a tag the dogfood needs is not in it."""


def extract_addon_src(clone: Path, tag: str, dest: Path) -> Path:
    """Write ``addons/gdUnit4/src`` from ``tag`` into ``dest``; return that folder.

    This is ``git archive``'s output, so the clone's ``.gitattributes`` ``export-ignore`` rules
    apply: a file they name (v6.2.3 drops ``src/asserts/CLAUDE.md``) is not written. The ``.gd``
    files the dogfood reads are all there, but the folder is not every file at the tag.

    Raises ``TagNotInClone`` (an assertion failure, never a skip) when the clone lacks the tag or
    the path, because a gate must not pass by skipping when its input is present but wrong.
    """
    check = subprocess.run(
        [
            "git",
            "-C",
            str(clone),
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/tags/{tag}^{{commit}}",
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=git_env(),
    )
    if check.returncode != 0:
        raise TagNotInClone(
            f"tag {tag} is not in the clone at {clone} (or the path is not a git checkout). "
            f"Run `git -C <clone> fetch --tags` there and try again."
        )
    archive = subprocess.run(
        ["git", "-C", str(clone), "archive", "--format=tar", f"refs/tags/{tag}", ADDON_SRC],
        capture_output=True,
        check=False,
        env=git_env(),
    )
    if archive.returncode != 0:
        raise TagNotInClone(
            f"tag {tag} has no {ADDON_SRC} in the clone at {clone}: "
            f"{archive.stderr.decode('utf-8', 'replace').strip()}"
        )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(dest, filter="data")
    return dest / ADDON_SRC


def unparseable_in_cli_selection(src: Path) -> list[str]:
    """The files gdmutant's own directory run would report as "couldn't parse" under ``src``.

    Asks the CLI's own selection (``_expand_sources``, which leaves out test files) and its own
    parse check (``_drop_unparseable``, which also counts an undecodable file), so the answer
    cannot drift from the note the CLI prints.
    """
    from gdmutant import cli

    kept = cli._expand_sources([str(src)]) or []
    return cli._drop_unparseable(kept)[1]
