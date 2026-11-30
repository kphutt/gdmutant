"""Record which repository files each test module reads, for the mutation cache (GM-53).

`.github/workflows/mutation.yml` keeps mutmut's verdicts between runs. A cached verdict may only be
reused while every test that can reach the mutant is unchanged, and a test is more than its source:
it also reads docs, the corpus, workflow files and scripts. Guessing those reads from a test's
source text is not good enough (a glob, a helper or a script can read a file the source never
names), so this module asks the running process instead. An audit hook sees every `open`,
`os.listdir` and `os.scandir` the suite makes, and every process it starts.

It is off unless `GDMUTANT_RECORD_READS` names the file to write. `tests/conftest.py` turns it on
and tells it which test module is running. Like `template_cache.py`, this is not a conftest, so
mutmut's several pytest sessions in one process all share one copy of the state below.

What gets recorded:

- per test module (`tests/test_x.py`): the files it opened and the directories it listed, as paths
  relative to the repository root (the `mutants/` copy, under mutmut; a listed directory ends in
  `/` and stands for everything under it); `wildcard`, when it started a process that is not
  provably confined outside the tree, whose reads cannot be seen from here; and `closure`, the code
  files outside `gdmutant/` it holds a reference to once collected, found by walking its globals.
- per code file (`files`): every read made while that file had a frame on the stack. A cache inside
  an imported helper is filled by its first caller only, so the second caller never shows up as
  reading anything; through `closure`, every module that imports the helper inherits its reads,
  and the planner gives every module the reads of the helpers under `tests/` (conftest and what
  it imports), which serve every module whether imported or not. `wildcard_files` names the code
  files a process was started from; every module importing one is a wildcard too.
- `global`: reads that cannot be pinned to one module: anything outside a test or a module's
  collection, inside a session- or package-scoped fixture, or a code load of a file outside
  `gdmutant/` and `tests/` while a test runs (a later importer would get it from `sys.modules`
  without a read). A change to a global read invalidates the whole cache, and so does a process
  started outside any module, or any error inside this hook (`global_wildcard`, with the first
  reasons in `global_reasons`): a recorder that fails must not fail open.

Not recorded: loading `gdmutant/` source as code (any change to a source file resets it and its
importers anyway, and reading it as text still is recorded), a test module loading itself, calls
made only by installed packages (pytest scanning `tests/` to collect it is not a test reading
data), and mutmut's own bookkeeping files. `tests/conftest.py` and the helpers it imports load
before recording starts, so `scripts/mutmut_cache.py` starts cold when any of them changes.

Recording only happens in the phases where mutmut runs the unmutated suite: collecting stats,
listing tests, and the clean run. Each mutant runs in a forked worker that inherits the hook, and
those runs are skipped, because a mutant can make a test read something it normally would not.
"""

from __future__ import annotations

import json
import os
import sys
import types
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

#: This module's own frames are on the stack of every call it sees, so they never count.
_SELF = "read_recorder.py"

#: Installed packages (pytest, mutmut, ...) are not the tree even when the virtualenv sits inside
#: it, as `.venv/` does in a local checkout.
_LIBRARY_PREFIXES = tuple(
    os.path.normcase(os.path.realpath(prefix)) + os.sep for prefix in {sys.prefix, sys.base_prefix}
)

#: mutmut's own files inside the copied tree.
_BOOKKEEPING_SUFFIXES = (".meta", ".pyc")

#: The package mutmut mutates (`[tool.mutmut] source_paths`).
SOURCE_DIR = "gdmutant/"

#: Process-starting audit events that carry no working directory: always a wildcard.
_SPAWN_EVENTS = frozenset({"os.system", "os.posix_spawn", "os.exec", "os.spawn", "os.startfile"})
_EVENTS = frozenset({"open", "os.listdir", "os.scandir", "subprocess.Popen"}) | _SPAWN_EVENTS

FORMAT_VERSION = 3


class _State:
    def __init__(self) -> None:
        self.root: Path | None = None
        self.root_prefix = ""  # normcased root plus a separator, for the stack check
        self.out: Path | None = None
        self.installed = False
        self.module: str | None = None  # the test module now running or being collected
        self.collecting = False  # whether that module is being collected (vs. running a test)
        self.global_depth = 0  # >0 inside a session- or package-scoped fixture
        self.modules: dict[str, dict[str, Any]] = {}
        self.files: dict[str, set[str]] = {}
        self.wildcard_files: set[str] = set()
        self.global_reads: set[str] = set()
        self.global_wildcard = False
        self.global_reasons: list[str] = []  # why, for the first few times, so a run can say


_STATE = _State()


def _phase() -> str:
    return os.environ.get("MUTANT_UNDER_TEST", "")


def recording() -> bool:
    return _STATE.installed and _phase() in RECORDING_PHASES


def relative(path: object, root: Path, base: Path | None = None) -> str | None:
    """`path` (resolved against `base`, default the working directory) relative to `root` in posix
    form, or None when it is not a path inside `root`."""
    if isinstance(path, int):
        return None  # an already-open file descriptor
    try:
        raw = os.fsdecode(path)  # type: ignore[arg-type]
    except TypeError:
        return None
    if not raw:
        return None
    try:
        resolved = ((base or Path.cwd()) / raw).resolve()
        if os.path.normcase(str(resolved)).startswith(_LIBRARY_PREFIXES):
            return None  # an installed package, even inside a local checkout's .venv/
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


def is_test_module(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return rel.startswith("tests/") and name.startswith("test_") and name.endswith(".py")


def _tree_rel(filename: str) -> str | None:
    """A code file's path relative to the root when it is part of the tree (not a library, not
    this module), else None."""
    name = os.path.normcase(filename)
    if not name.startswith(_STATE.root_prefix) or name.startswith(_LIBRARY_PREFIXES):
        return None
    if filename.endswith(_SELF):
        return None
    # normcase changes only case and separators, so the lengths match; keep the real spelling.
    return filename[len(_STATE.root_prefix) :].replace(os.sep, "/")


def _stack() -> tuple[bool, set[str]]:
    """(the call is a code load, the tree code files with a frame on the stack)."""
    loading = False
    files: set[str] = set()
    frame = sys._getframe(2)
    while frame is not None:
        filename = frame.f_code.co_filename
        if filename.startswith(_CODE_LOADERS[0]) or filename.endswith(_CODE_LOADERS[1:]):
            loading = True
        rel = _tree_rel(filename)
        if rel is not None:
            files.add(rel)
        frame = frame.f_back  # type: ignore[assignment]
    return loading, files


def _entry(module: str) -> dict[str, Any]:
    return _STATE.modules.setdefault(module, {"reads": set(), "wildcard": False, "closure": set()})


def _is_global(code_files: set[str]) -> bool:
    return _STATE.module is None or bool(_STATE.global_depth)


def note(rel: str, code_files: set[str], *, directory: bool = False) -> None:
    """Record one read of `rel` against the current module and every code file on the stack, or
    globally when it cannot be pinned to one module."""
    if not is_recorded_path(rel):
        return
    key = (rel.rstrip("/") + "/") if directory else rel
    if key == "/":
        key = ""  # the root itself: a listing of the whole tree
    if _is_global(code_files):
        _STATE.global_reads.add(key)
        return
    assert _STATE.module is not None
    _entry(_STATE.module)["reads"].add(key)
    for code in code_files:
        if not code.startswith(SOURCE_DIR):
            _STATE.files.setdefault(code, set()).add(key)


def source_of(rel: str) -> str:
    """The source file a cached bytecode file was compiled from: a second load of a module reads
    `dir/__pycache__/name.cpython-312.pyc` and only stats `dir/name.py`, so the load would
    otherwise be filtered out as bytecode and never recorded."""
    head, sep, name = rel.rpartition("__pycache__/")
    if not sep or not name.endswith(".pyc"):
        return rel
    return head + name.split(".", 1)[0] + ".py"


def note_load(rel: str, code_files: set[str]) -> None:
    """Loading a file as code. `gdmutant/` source and a test module loading itself need no
    record; any other load outside a module's collection is global, because the next importer
    gets the module from `sys.modules` and reads nothing."""
    rel = source_of(rel)
    if rel.startswith(SOURCE_DIR) and rel.endswith(".py"):
        return
    if _STATE.module is None or _STATE.global_depth:
        if is_test_module(rel):
            return  # conftest's report header imports two test modules; no test depends on that
        _STATE.global_reads.add(rel)
        return
    if rel == _STATE.module:
        return
    if not _STATE.collecting and not is_test_module(rel):
        _STATE.global_reads.add(rel)
        return
    note(rel, code_files)


def _confined_outside(args: object, cwd: object) -> bool:
    """Whether a child process provably starts outside the tree and names nothing inside it."""
    root = _STATE.root
    assert root is not None
    if cwd is None:
        return False  # it inherits our working directory, the tree
    if relative(cwd, root) is not None:
        return False
    base = Path(os.fsdecode(cwd))  # type: ignore[arg-type]
    items: list[object] = []
    if isinstance(args, (str, bytes, os.PathLike)):
        items.append(args)
    elif isinstance(args, (list, tuple)):
        items.extend(args)
    else:
        return False
    root_text = str(root)
    for item in items:
        try:
            text = os.fsdecode(item)  # type: ignore[arg-type]
        except TypeError:
            return False
        if root_text in text or relative(text, root, base) is not None:
            return False
    return True


def _mark_global(reason: str) -> None:
    _STATE.global_wildcard = True
    if len(_STATE.global_reasons) < 20:
        _STATE.global_reasons.append(reason)


def note_process(code_files: set[str], args: object = None, cwd: object = None) -> None:
    """A started process reads what it likes, unless it is provably confined outside the tree."""
    if args is not None and _confined_outside(args, cwd):
        return
    if _is_global(code_files):
        _mark_global(f"process started by {sorted(code_files)} in {_STATE.module}: {args!r:.200}")
    else:
        assert _STATE.module is not None
        _entry(_STATE.module)["wildcard"] = True
        # A process started inside shared code (a template build, say) may run once for several
        # modules; every module that imports that code inherits the wildcard through `closure`.
        for code in code_files:
            if not code.startswith(SOURCE_DIR):
                _STATE.wildcard_files.add(code)


def _hook(event: str, args: tuple[Any, ...]) -> None:
    # An exception raised here would break the operation being audited, so nothing may escape; but
    # a recorder that silently missed something would let the cache reuse a stale verdict, so any
    # error marks the whole record as reading everything.
    try:
        if event not in _EVENTS or not recording():
            return
        root = _STATE.root
        assert root is not None
        loading, code_files = _stack()
        if not code_files:
            return  # only installed packages are on the stack: pytest's or mutmut's own work
        if event == "open":
            rel = relative(args[0], root)
            if rel is None:
                return
            if loading:
                note_load(rel, code_files)
            else:
                note(rel, code_files)
        elif event == "subprocess.Popen":
            note_process(code_files, args[1], args[2])  # (executable, args, cwd, env)
        elif event in _SPAWN_EVENTS:
            note_process(code_files)
        else:  # os.listdir / os.scandir
            target = args[0] if args and args[0] is not None else "."
            rel = relative(target, root)
            if rel is not None:
                note(rel, code_files, directory=True)
    except Exception as exc:  # noqa: BLE001 - see above
        _mark_global(f"recorder error on {event}: {exc!r:.200}")


def install(root: Path, out: Path) -> None:
    """Start recording reads under `root`, to be written to `out`. Safe to call once per session."""
    _STATE.root = root.resolve()
    _STATE.root_prefix = os.path.normcase(str(_STATE.root)) + os.sep
    _STATE.out = out
    if not _STATE.installed:
        sys.addaudithook(_hook)
        _STATE.installed = True


@contextmanager
def in_module(module: str | None, *, collecting: bool = False) -> Iterator[None]:
    """Attribute reads inside the block to test module `module` (a path like `tests/test_x.py`)."""
    previous = (_STATE.module, _STATE.collecting)
    _STATE.module, _STATE.collecting = module, collecting
    if module is not None and recording():
        _entry(module)  # a module that reads nothing is still recorded as present
    try:
        yield
    finally:
        _STATE.module, _STATE.collecting = previous


@contextmanager
def global_scope() -> Iterator[None]:
    """Attribute reads inside the block to every module (a session- or package-scoped fixture)."""
    _STATE.global_depth += 1
    try:
        yield
    finally:
        _STATE.global_depth -= 1


def code_closure(start: types.ModuleType) -> set[str]:
    """Tree code files outside `gdmutant/` that `start` reaches through its globals, transitively:
    modules it imported, and the modules of the classes and functions it took from them."""
    seen: set[str] = set()
    todo = [start]
    visited: set[int] = set()
    while todo:
        module = todo.pop()
        if id(module) in visited:
            continue
        visited.add(id(module))
        for value in list(vars(module).values()):
            target = value if isinstance(value, types.ModuleType) else None
            if target is None:
                name = getattr(value, "__module__", None)
                target = sys.modules.get(name) if isinstance(name, str) else None
            filename = getattr(target, "__file__", None)
            if target is None or not isinstance(filename, str):
                continue
            rel = _tree_rel(filename)
            if rel is None or rel.startswith(SOURCE_DIR):
                continue
            seen.add(rel)
            todo.append(target)
    return seen


def note_closure(module: str, obj: types.ModuleType) -> None:
    """After collecting `module`, record the code it depends on."""
    try:
        if recording():
            _entry(module)["closure"] |= code_closure(obj) - {module}
    except Exception as exc:  # noqa: BLE001 - see _hook
        _mark_global(f"closure error for {module}: {exc!r:.200}")


def snapshot() -> dict[str, Any]:
    return {
        "version": FORMAT_VERSION,
        "global": sorted(_STATE.global_reads),
        "global_wildcard": _STATE.global_wildcard,
        "global_reasons": _STATE.global_reasons,
        "modules": {
            name: {
                "reads": sorted(entry["reads"]),
                "wildcard": entry["wildcard"],
                "closure": sorted(entry["closure"]),
            }
            for name, entry in sorted(_STATE.modules.items())
        },
        "files": {name: sorted(reads) for name, reads in sorted(_STATE.files.items())},
        "wildcard_files": sorted(_STATE.wildcard_files),
    }


def write() -> None:
    """Write everything recorded so far (it accumulates across mutmut's sessions)."""
    if not recording() or _STATE.out is None:
        return
    _STATE.out.parent.mkdir(parents=True, exist_ok=True)
    _STATE.out.write_text(json.dumps(snapshot(), indent=1), encoding="utf-8")
