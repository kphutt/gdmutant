"""Where `copy_of_template` keeps what it built, in a module pytest never reloads.

This state cannot live in `conftest.py`. mutmut runs the suite in several pytest sessions inside one
process, and pytest imports `conftest.py` again for each, as a new module object. A test module
loaded during the first session stays cached and keeps the functions from the first conftest, which
read the first conftest's globals. The session fixture that points the template root at the new
session's temporary folder wrote to the new conftest, so those functions kept building templates in
the first session's folder. That broke mutmut's clean test run, and mutmut then tested no mutants.
This module is not a conftest, so every session shares one copy.
"""

import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from launch_budget import COUNTER

_TEMPLATES: dict[str, tuple[Path, Any]] = {}

#: Where `copy_of_template` builds its templates: pytest's own temporary directory for this run.
#: pytest prunes it on a later run, and a killed run's within about 3 days (its lock's timeout).
_TEMPLATE_ROOT: list[Path] = []


def start_template_session(root: Path) -> None:
    """Build templates under `root` from now on. A second pytest session in one process (mutmut
    runs several) gets a new directory, so the templates built for the last one are forgotten."""
    _TEMPLATE_ROOT[:] = [root]
    _TEMPLATES.clear()


def session_root() -> Path:
    """This pytest session's template root. It is new for every session, so a test's cache keyed
    on it lasts one session, as `_TEMPLATES` does: mutmut runs several sessions in one process, and
    a cache that outlived the first would hand later sessions, and the mutants they test, what the
    first session computed."""
    (root,) = _TEMPLATE_ROOT
    return root


def scratch_dir() -> Path:
    """A new, empty directory under this session's template root, for work done once per
    process."""
    return Path(tempfile.mkdtemp(dir=session_root()))


def copy_of_template(dest: Path, key: str, build: Callable[[Path], Any]) -> Any:
    """Fill `dest` with a copy of a directory built once per test run, and return what `build`
    returned when it built it.

    For fixtures that are slow to build and identical every time, like a git repository with a
    commit in it: each git launch costs tens of milliseconds on Windows, and a mutation sweep runs
    the whole suite once per surviving mutant. Every test still gets its own copy, so no test can
    see another test's changes. No test writes to a template after `build` returns. git's own
    background upkeep could, so `conftest.py` turns it off for every git the suite starts
    (`QUIET_GIT`), and a ``*.lock`` file, which only a git still at work leaves, is never copied.

    `build` gets an empty directory and must not return a path inside it, because the caller only
    ever sees the copy. Anything that must point between the copied files, like a git remote, has to
    be relative for the same reason."""
    if key not in _TEMPLATES:
        template = scratch_dir()
        # Built once per process, so its launches are booked as such (`launch_budget.py`).
        with COUNTER.once_per_process(f"template {key}"):
            _TEMPLATES[key] = (template, build(template))
    template, value = _TEMPLATES[key]
    shutil.copytree(template, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("*.lock"))
    return value
