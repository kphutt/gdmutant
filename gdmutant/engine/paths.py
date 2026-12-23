"""One place that resolves a script or project path.

`Path.resolve` raises `RuntimeError` on a symlink loop on Python 3.12 (and `OSError` for some
other unreadable links), even when not strict. A run that calls it bare ends in a traceback on
such a path. Python 3.13 returns the looping path instead, which hides the loop from a caller that
must refuse it. So every call in this package goes through here. A test
(`tests/test_resolve_symlink_loop.py`) fails when a new bare `.resolve()` appears elsewhere.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

#: Windows' own code for a symlink loop (`ERROR_CANT_RESOLVE_FILENAME`), which has no errno.
_WINDOWS_LOOP = 1921


def resolve_or_none(path: str | os.PathLike[str]) -> Path | None:
    """`path` resolved as far as it exists, or None when it cannot be (a symlink loop).

    For a caller that decides whether a file may be written or deleted: a guess about where the
    path points is unsafe there, so it refuses on None instead of using a fallback."""
    try:
        return Path(path).resolve(strict=True)
    except RuntimeError:
        return None
    except OSError as failure:
        # From Python 3.13 only a strict resolve reports a loop. Any other failure, such as a file
        # that does not exist yet, is left to the resolve below.
        if failure.errno == errno.ELOOP or getattr(failure, "winerror", None) == _WINDOWS_LOOP:
            return None
    try:
        return Path(path).resolve()
    except (RuntimeError, OSError):
        return None


def resolved(path: str | os.PathLike[str]) -> Path:
    """`path` resolved, or when that is impossible (a symlink loop) its name in its resolved folder,
    or its `os.path.abspath` when the folder cannot be resolved either. For a caller that only
    names or compares a path, never one that writes or deletes."""
    found = resolve_or_none(path)
    if found is not None:
        return found
    absolute = Path(os.path.abspath(path))
    folder = resolve_or_none(absolute.parent)
    return absolute if folder is None else folder / absolute.name
