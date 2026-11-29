"""Record which repository files each test module reads, for the mutation cache (GM-53).

`.github/workflows/mutation.yml` keeps mutmut's verdicts between runs. A cached verdict may only be
reused while every test that can reach the mutant is unchanged, and a test is more than its source:
it also reads docs, the corpus, workflow files and so on. Guessing those reads from a test's source
text is not good enough (a glob, a helper or a script can read a file the source never names), so
this module asks the running process instead. An audit hook sees every `open`, `os.listdir` and
`os.scandir` the suite makes, and every subprocess it starts.

It is off unless `GDMUTANT_RECORD_READS` names the file to write. `tests/conftest.py` turns it on
and tells it which test module is running. Like `template_cache.py`, this is not a conftest, so
mutmut's several pytest sessions in one process all share one copy of the state below.

What gets recorded, per test module (`tests/test_x.py`):

- files it opened and directories it listed, as paths relative to the repository root (the
  `mutants/` copy, under mutmut). A listed directory ends in `/` and stands for everything under it.
- `wildcard`, when it started a subprocess that could read the repository: one whose arguments or
  working directory point inside it. What that process reads cannot be seen from here, so a
  wildcard module counts as reading every file.

Reads that cannot be pinned to one module go to `global`: anything outside a test or a module's
collection, inside a session- or package-scoped fixture, or inside `template_cache.py` (its
templates are shared across modules). A change to a global read invalidates the whole cache.

Loading code is recorded like reading data (a test that imports `scripts/x.py` depends on it), with
two exceptions whose changes are tracked another way: `gdmutant/` source, which mutmut hashes
function by function, and a test module loading itself. `tests/conftest.py` and the helpers it
imports load before recording starts, so `scripts/mutmut_cache.py` treats a change to any `.py`
under `tests/` that is not a test module as a change to everything. Not recorded at all: calls
made only by installed packages (pytest scanning `tests/` to collect it is not a test reading
data), and mutmut's own bookkeeping files.

Recording only happens in the phases where mutmut runs the unmutated suite: collecting stats,
listing tests, and the clean run. Each mutant runs in a forked worker that inherits the hook, and
those runs are skipped, because a mutant can make a test read something it normally would not.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

#: The environment variable that turns recording on, and names the file it writes.
ENV_VAR = "GDMUTANT_RECORD_READS"

#: The values of mutmut's `MUTANT_UNDER_TEST` during which the unmutated suite runs. "" is the
#: clean run (and a plain pytest run outside mutmut), "stats" the stats collection, and
#: "list_all_tests" the collect-only pass a cached run starts with.
RECORDING_PHASES = frozenset({"", "stats", "list_all_tests"})

#: Code that loads source as code rather than reading it as data. A frame from any of these on the
#: stack means the `open` is an import.
_CODE_LOADERS = (
    "<frozen importlib",
    "_pytest/assertion/rewrite.py",
    "_pytest\\assertion\\rewrite.py",
)

#: Helpers whose work is shared across test modules, so a read inside them is global.
_SHARED_HELPERS = ("template_cache.py",)

#: This module's own frames are on the stack of every call it sees, so they never count as the tree.
_SELF = ("read_recorder.py",)

#: Installed packages (pytest, mutmut, ...) are not the tree even when the virtualenv sits inside
#: it, as `.venv/` does in a local checkout.
_LIBRARY_PREFIXES = tuple(
    os.path.normcase(os.path.realpath(prefix)) + os.sep for prefix in {sys.prefix, sys.base_prefix}
)

#: mutmut's own files inside the copied tree.
_BOOKKEEPING_SUFFIXES = (".meta", ".pyc")

#: The package mutmut mutates (`[tool.mutmut] source_paths`).
SOURCE_DIR = "gdmutant/"

FORMAT_VERSION = 1


class _State:
    def __init__(self) -> None:
        self.root: Path | None = None
        self.root_prefix = ""  # normcased root plus a separator, for the stack check
        self.out: Path | None = None
        self.installed = False
        self.module: str | None = None  # the test module now running or being collected
        self.global_depth = 0  # >0 inside a session- or package-scoped fixture
        self.modules: dict[str, dict[str, Any]] = {}
        self.global_reads: set[str] = set()
        self.global_wildcard = False


_STATE = _State()


def _phase() -> str:
    return os.environ.get("MUTANT_UNDER_TEST", "")


def recording() -> bool:
    return _STATE.installed and _phase() in RECORDING_PHASES


def relative(path: object, root: Path) -> str | None:
    """`path` relative to `root` in posix form, or None when it is not a path inside `root`."""
    if isinstance(path, int):
        return None  # an already-open file descriptor
    try:
        raw = os.fsdecode(path)  # type: ignore[arg-type]
    except TypeError:
        return None
    if not raw:
        return None
    try:
        resolved = (Path.cwd() / raw).resolve()
        rel = resolved.relative_to(root)
    except (OSError, ValueError, RuntimeError):
        return None
    text = rel.as_posix()
    return "" if text == "." else text


def is_recorded_path(rel: str) -> bool:
    """Whether a read of `rel` (relative to the root) should be recorded at all."""
    if rel.startswith("mutmut-") or "__pycache__" in rel.split("/"):
        return False
    return not rel.endswith(_BOOKKEEPING_SUFFIXES)


def _stack_files() -> Iterator[str]:
    frame = sys._getframe(2)
    while frame is not None:
        yield frame.f_code.co_filename
        frame = frame.f_back  # type: ignore[assignment]


def _classify_stack(root_prefix: str) -> tuple[bool, bool, bool]:
    """(the call is a code load, it is inside a shared helper, it comes from code in the tree).

    The last one keeps pytest's and mutmut's own work out: pytest scanning `tests/` to collect it,
    or reading its configuration, is not a test reading data. Only a call with a frame from a file
    inside the tree (a test, a helper, `gdmutant/` itself) is one the suite made.
    """
    loading = shared = from_tree = False
    for filename in _stack_files():
        if filename.startswith(_CODE_LOADERS[0]) or filename.endswith(_CODE_LOADERS[1:]):
            loading = True
        if filename.endswith(_SHARED_HELPERS):
            shared = True
        name = os.path.normcase(filename)
        if (
            name.startswith(root_prefix)
            and not name.startswith(_LIBRARY_PREFIXES)
            and not filename.endswith(_SELF)
        ):
            from_tree = True
    return loading, shared, from_tree


def _is_code_tracked_elsewhere(rel: str) -> bool:
    """Loading this file as code needs no record: something else already tracks its changes.

    `gdmutant/` source is tracked function by function by mutmut. A test module loading itself is
    covered by its own change, and the load of one outside any module (conftest's report header
    imports two) is not a test depending on it.
    """
    if rel.startswith(SOURCE_DIR) and rel.endswith(".py"):
        return True
    name = rel.rsplit("/", 1)[-1]
    if rel.startswith("tests/") and name.startswith("test_") and name.endswith(".py"):
        return _STATE.module in (None, rel) or bool(_STATE.global_depth)
    return False


def _entry(module: str) -> dict[str, Any]:
    return _STATE.modules.setdefault(module, {"reads": set(), "wildcard": False})


def note(rel: str, *, directory: bool = False, shared: bool = False) -> None:
    """Record one read of `rel` against the current module, or globally."""
    if not is_recorded_path(rel):
        return
    key = (rel.rstrip("/") + "/") if directory else rel
    if key == "/":
        key = ""  # the root itself: a listing of the whole tree
    if shared or _STATE.module is None or _STATE.global_depth:
        _STATE.global_reads.add(key)
    else:
        _entry(_STATE.module)["reads"].add(key)


def note_subprocess(args: object, cwd: object) -> None:
    """A subprocess whose arguments or working directory point inside the root reads unknowably."""
    root = _STATE.root
    assert root is not None
    candidates: list[object] = []
    if isinstance(args, (str, bytes, os.PathLike)):
        candidates.append(args)
    elif isinstance(args, (list, tuple)):
        candidates.extend(args)
    # The child starts in `cwd`, or in ours when none is given, and can read relative paths there.
    inside = relative(Path.cwd() if cwd is None else cwd, root) is not None
    for item in candidates:
        rel = relative(item, root)
        # A bare word like "git" or "-c" resolves under the working directory too, so an argument
        # only counts as a path into the tree when something is really there.
        if rel and (root / rel).exists():
            inside = True
    if not inside:
        return
    if _STATE.module is None or _STATE.global_depth:
        _STATE.global_wildcard = True
    else:
        _entry(_STATE.module)["wildcard"] = True


def _hook(event: str, args: tuple[Any, ...]) -> None:
    # An exception raised here would break the operation being audited, so nothing may escape.
    try:
        if event not in _EVENTS or not recording():
            return
        root = _STATE.root
        assert root is not None
        loading, shared, from_tree = _classify_stack(_STATE.root_prefix)
        if not from_tree:
            return
        if event == "open":
            rel = relative(args[0], root)
            if rel is None or (loading and _is_code_tracked_elsewhere(rel)):
                return
            note(rel, shared=shared)
        elif event == "subprocess.Popen":
            # (executable, args, cwd, env)
            note_subprocess(args[1], args[2])
        else:  # os.listdir / os.scandir
            target = args[0] if args and args[0] is not None else "."
            rel = relative(target, root)
            if rel is not None:
                note(rel, directory=True, shared=shared)
    except Exception:  # noqa: BLE001 - see above
        pass


_EVENTS = frozenset({"open", "os.listdir", "os.scandir", "subprocess.Popen"})


def install(root: Path, out: Path) -> None:
    """Start recording reads under `root`, to be written to `out`. Safe to call once per session."""
    _STATE.root = root.resolve()
    _STATE.root_prefix = os.path.normcase(str(_STATE.root)) + os.sep
    _STATE.out = out
    if not _STATE.installed:
        sys.addaudithook(_hook)
        _STATE.installed = True


@contextmanager
def in_module(module: str | None) -> Iterator[None]:
    """Attribute reads inside the block to test module `module` (a path like `tests/test_x.py`)."""
    previous = _STATE.module
    _STATE.module = module
    if module is not None and recording():
        _entry(module)  # a module that reads nothing is still recorded as present
    try:
        yield
    finally:
        _STATE.module = previous


@contextmanager
def global_scope() -> Iterator[None]:
    """Attribute reads inside the block to every module (a session- or package-scoped fixture)."""
    _STATE.global_depth += 1
    try:
        yield
    finally:
        _STATE.global_depth -= 1


def snapshot() -> dict[str, Any]:
    return {
        "version": FORMAT_VERSION,
        "global": sorted(_STATE.global_reads),
        "global_wildcard": _STATE.global_wildcard,
        "modules": {
            name: {"reads": sorted(entry["reads"]), "wildcard": entry["wildcard"]}
            for name, entry in sorted(_STATE.modules.items())
        },
    }


def write() -> None:
    """Write everything recorded so far (it accumulates across mutmut's sessions)."""
    if not recording() or _STATE.out is None:
        return
    _STATE.out.parent.mkdir(parents=True, exist_ok=True)
    _STATE.out.write_text(json.dumps(snapshot(), indent=1), encoding="utf-8")


def reset() -> None:
    """Forget everything (for tests of this module)."""
    _STATE.module = None
    _STATE.global_depth = 0
    _STATE.modules.clear()
    _STATE.global_reads.clear()
    _STATE.global_wildcard = False
