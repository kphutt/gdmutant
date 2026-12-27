"""GDScript adapter: reading and editing a copy's ``project.godot``.

Two callers need to change a *copy* of a Godot project's settings before a run, and both must do it
without disturbing anything else in the file: the coverage marker run registers its recorder
autoload (`marker_run`), and a ``--jobs`` worker gives its copy a ``user://`` of its own
(`isolate_user_dir` below). `with_setting` is the one editor both use, so there is no second
implementation to drift.

**Why the user-dir half lives here and not in the engine.** The engine's parallel path copies the
project once per worker and asks the language adapter to give each copy whatever state it would
otherwise share (`engine.adapter.Adapter.isolate_copy`). For GDScript that state is ``user://``, and
isolating it means writing a few Godot project settings (plus, by default, turning off Godot's log
file) -- sentences the engine must never have to understand (NF-3, AGENTS.md's language-neutral
rule).
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

from gdmutant.engine.loop import warn_if_left_behind
from gdmutant.engine.paths import resolve_or_none, resolved

#: The section and keys that decide where Godot resolves ``user://``.
_APPLICATION = "application"
_USE_CUSTOM_USER_DIR = "config/use_custom_user_dir"
_CUSTOM_USER_DIR_NAME = "config/custom_user_dir_name"
_PROJECT_NAME = "config/name"

#: The key naming one more settings file, which Godot loads after every other.
_NAMES_A_FILE = "config/project_settings_override"

#: Godot's own log, ``user://logs/godot.log``. A mutant that floods it, such as endless recursion
#: printing an error each time, can fill the disk (`isolate_user_dir`'s `file_logging`).
_DEBUG = "debug"
_FILE_LOGGING = "file_logging/enable_file_logging"

#: What decides where a value ends: a quoted string, which may span lines, a comment, whose quotes
#: and brackets open nothing, an equals sign, a bracket or a line feed.
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|;[^\n]*|[][(){}=\n]', re.DOTALL)

#: Every isolated worker directory is nested under this one name inside the machine's data
#: directory, rather than scattered beside the user's own Godot projects. It is what makes the
#: leftovers of an interrupted run obvious, findable and safe to delete by hand -- and it is the
#: directory `release_user_dir` deliberately leaves behind, because its existence after a run is the
#: evidence that `godot_data_path` computed the same location Godot itself used.
_WORKER_PARENT = "gdmutant"

#: A section header, alone on its line but for a comment.
_HEADER = re.compile(r"\s*\[([^\]]*)\]\s*(?:;.*)?")

#: The start of a value that is a string with something in it, which may go on over more lines.
_NOT_EMPTY = re.compile(r'\s*&?"(?!")')

#: A value that is one string, whatever follows it, such as a comment.
_STRING = re.compile(r'\s*&?"((?:[^"\\]|\\.)*)"')

#: The file beside a worker's ``user://`` whose operating-system lock says its run is alive:
#: ``gdmutant/<token>.lock`` for ``gdmutant/<token>``. Beside it, never inside, so no test sees it.
_LOCK_SUFFIX = ".lock"

#: How often, and how far apart, `_hold` tries to lock its file while another run's sweep holds
#: it. A sweep holds a lock only for the moment it takes to find the folder gone, so this is ample.
_LOCK_TRIES = 100
_LOCK_RETRY_SECS = 0.01

#: Each token's lock file descriptor, from `isolate_user_dir` until `release_user_dir`. Guarded,
#: because the live self-test isolates copies from several threads at once.
_HELD: dict[str, int] = {}
_HELD_GUARD = threading.Lock()

#: The errors a lock attempt gives when another descriptor holds the lock: ``EWOULDBLOCK`` (the
#: same number as ``EAGAIN`` on Linux) from `fcntl.flock`, ``EACCES`` from `msvcrt.locking`. Any
#: other error means this filesystem cannot lock at all, such as ``ENOLCK`` or ``EOPNOTSUPP`` on
#: some network and FUSE mounts (`_NoLocking`).
_BUSY = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES})


class _NoLocking(Exception):
    """The filesystem holding the lock files refuses to lock them at all, as opposed to a lock
    another run holds. Not an `OSError`, so no handler meant for a busy or missing file eats it."""


def _inside_values(settings: str) -> set[int]:
    """The index of each line of `settings` that starts inside a value, such as the later lines of a
    project description or of an array. Such a line is no header or key, whatever it looks like."""
    inside: set[int] = set()
    line = depth = 0
    in_value = False  # A bracket in a key or a header opens nothing.
    for token in _TOKEN.findall(settings):
        if token == "=":
            in_value = True
        elif token == "\n" and depth <= 0:
            in_value, depth = False, 0
        elif in_value and token in ("[", "(", "{"):
            depth += 1
        elif in_value and token in ("]", ")", "}"):
            depth -= 1
        first = line + 1
        line += token.count("\n")
        if depth > 0 or token != "\n":
            inside.update(range(first, line + 1))
    return inside


def _assignments(settings: str) -> list[tuple[int, str, str]]:
    """Each line of `settings` that sets something: its index, the full name and the value.

    The full name is the section, a slash and the key, as Godot joins them. Godot drops spaces and
    quotes around a key, and lets the section hold part of it or be left out, so every spelling of
    one setting comes back under one name."""
    text = _inside_values(settings)
    section = ""
    found = []
    for index, line in enumerate(settings.split("\n")):
        if index in text:
            continue
        if header := _HEADER.fullmatch(line):
            section = header[1].strip()
            continue
        key, equals, value = line.partition("=")
        if equals:
            name = re.sub(r'[\s"]', "", key)
            found.append((index, f"{section}/{name}" if section else name, value))
    return found


def _with_overrides(settings: str, section: str, key: str) -> list[str]:
    """`key` and each feature-tag override of it (``.pc``, ``.windows``, ...) `settings` holds.
    Godot uses the first matching override and not the plain key, so a caller sets every one."""
    plain = f"{section}/{key}"
    names = {name for _, name, _ in _assignments(settings) if name.startswith(f"{plain}.")}
    return sorted({key, *(name.removeprefix(f"{section}/") for name in names)})


def with_setting(settings: str, section: str, key: str, value: str) -> str:
    """`settings` (a project.godot) with ``key=value`` set first in ``[section]``.

    First in the section, because the one caller that cares about position needs it: an autoload
    registered first is freed last. A setting the file already has is replaced where it stands,
    each time it stands there and however it is spelled (`_assignments`), because Godot uses the
    last value. A section that is not there at all is added at the end.
    """
    lines = settings.split("\n")
    places = [index for index, name, _ in _assignments(settings) if name == f"{section}/{key}"]
    for index in places:
        lines[index] = f"{lines[index].partition('=')[0].strip()}={value}"
    if places:
        return "\n".join(lines)
    text = _inside_values(settings)
    for index, line in enumerate(lines):
        header = _HEADER.fullmatch(line)
        if header and header[1].strip() == section and index not in text:
            lines.insert(index + 1, f"{key}={value}")
            return "\n".join(lines)
    return settings.rstrip("\n") + f"\n\n[{section}]\n\n{key}={value}\n"


def worker_user_dir_name(token: str) -> str:
    """The ``config/custom_user_dir_name`` an isolated copy identified by `token` gets.

    A path, not a bare name: Godot joins this onto the machine's data directory and creates it
    recursively, so every worker of every run lands under one ``gdmutant/`` parent instead of
    littering the directory that holds the user's own projects.
    """
    return f"{_WORKER_PARENT}/{token}"


def worker_user_dirs_root() -> Path:
    """The directory on this machine that every isolated worker's ``user://`` lands inside.

    Where `release_user_dir` deletes from, and what the live parallel gate watches: after a parallel
    run this directory has to *exist* (Godot put a worker's ``user://`` exactly where
    `godot_data_path` says it would) and hold nothing new (every worker's directory was released).
    Checking only the second half would pass by default if the first were wrong.
    """
    return godot_data_path() / _WORKER_PARENT


def isolate_user_dir(copy_dir: str, token: str, file_logging: bool = False) -> None:
    """Give the project copy at `copy_dir` a ``user://`` that no other copy resolves to.

    This is the GDScript half of `engine.adapter.Adapter.isolate_copy`. Godot resolves ``user://``
    from the project's *name settings*, never from the project's path, so N copies of one project
    all write to one directory on the machine -- which is a shared, mutable resource in the middle
    of a run that is supposed to be N independent runs. A suite whose tests write a fixed-name file
    under ``user://`` then corrupts itself across workers, goes red for a reason that has nothing to
    do with the mutant, and the run records a survivor as KILLED.

    Three settings, and the third is the one that is easy to miss:

    * ``config/use_custom_user_dir=true`` and ``config/custom_user_dir_name=<token>`` move
      ``user://`` to ``<data dir>/gdmutant/<token>``. Both are written unconditionally, not added
      only when absent: a project that already sets ``use_custom_user_dir=false``, or that names its
      own custom directory, would otherwise keep every worker pointed at one shared directory.
      Overwriting them in a throwaway copy costs that project nothing -- the copy exists for the
      length of one mutant and is then deleted. Every feature-tag override of either is overwritten
      too, because Godot prefers it to the plain key.
    * ``config/name``, but only when the project does not already have a non-empty one. Godot reads
      the project name *first* and ignores both custom-user-dir settings when it is empty, falling
      back to one ``app_userdata/[unnamed project]`` directory shared by every nameless project on
      the machine (verified against Godot 4.7). A nameless project would therefore look isolated and
      not be.

    Unless `file_logging` is set, it also turns off Godot's log file, ``user://logs/godot.log``:
    ``[debug] file_logging/enable_file_logging=false``, and every feature-tag override of it.

    Godot reads more settings files after ``project.godot``, so the same is written into each one
    the copy has (`_settings_files`), except a name where the file sets none.

    Before any of that, it locks ``gdmutant/<token>.lock`` and keeps the lock until
    `release_user_dir`, then deletes the folders of runs that died holding such a lock
    (`sweep_dead_user_dirs`). A killed run never reaches its release, and that lock is how the next
    run tells its folders from a live run's.

    One consequence to know about: a worker's ``user://`` starts **empty**. A suite whose tests read
    data there that no test in the run created fails in every worker, and consistently failing tests
    kill every mutant, so such a run once came back at 100% with no survivors off a baseline that
    was green in the project's own directory. That is no longer reachable: under ``--jobs N`` the
    engine runs the baseline in an isolated copy too (`engine.loop._baseline_project`), so the
    baseline is red as well and the run stops with a message instead of a score. Such a suite
    depends on state it does not set up, which is the same fault this isolation exists to stop one
    worker inflicting on another, so the answer is to make the suite create what it reads rather
    than to go back to sharing.

    A copy with no ``project.godot`` is left alone, and that is a decision rather than an oversight:
    without one there is no Godot project, so there is no ``user://`` for anything to share and
    nothing here to isolate. It is reachable: the framework-neutral command runner (ADR-0005) can
    drive a project that is not a Godot project at all, its baseline runs fine, and every worker
    then runs unisolated. That is correct for ``user://`` and is the whole of what this function
    is responsible for. Anything else such a command shares across workers is outside it.
    """
    settings = Path(copy_dir) / "project.godot"
    if not settings.is_file():
        return
    # The lock first, before anything can create the folder it guards, so there is no moment when
    # this run's folder exists and a starting run could take it for a dead one's. Then the sweep.
    _hold(token)
    sweep_dead_user_dirs()
    try:
        for file in _settings_files(Path(copy_dir)):
            _write_isolation(file, token, file_logging)
    except BaseException:
        _let_go(token, delete=True)  # the engine releases only a copy that was isolated
        raise


def _settings_files(copy: Path) -> list[Path]:
    """Each settings file Godot loads for the project copy at `copy`: ``project.godot``, then
    ``override.cfg``, then one that ``config/project_settings_override`` in either of them names.

    A named file outside the copy is the user's own, so it is not listed and must not be edited.
    The key naming it is emptied instead, or it would send every worker to one folder again. So is
    a key whose file is not found, which Godot skips anyway, in case Godot reads the path another
    way."""
    files = [file for file in (copy / "project.godot", copy / "override.cfg") if file.is_file()]
    for file in tuple(files):
        text = read_settings(file)
        naming = _with_overrides(text, _APPLICATION, _NAMES_A_FILE)
        for _, name, value in _assignments(text):
            key = name.removeprefix(f"{_APPLICATION}/")
            if key not in naming:
                continue
            # Godot takes a backslash, written twice in a string, for a slash.
            string = _STRING.match(value)
            path = string[1].replace("\\\\", "/").removeprefix("res://") if string else ""
            named = resolve_or_none(copy / path)
            if named and named.is_file() and named.is_relative_to(resolved(copy)):
                files.append(named)
            else:
                text = with_setting(text, _APPLICATION, key, '""')
        write_settings(file, text)
    return files


def read_settings(settings: Path) -> str:
    """The text of `settings`. A byte that is not UTF-8, as an older editor can leave in a comment,
    comes back unchanged from `write_settings`: Godot reads such a file, so it must not end the
    run."""
    return settings.read_text(encoding="utf-8", errors="surrogateescape")


def write_settings(settings: Path, text: str) -> None:
    """Write `text`, from `read_settings`, with line feeds only."""
    settings.write_text(text, encoding="utf-8", errors="surrogateescape", newline="")


def _write_isolation(settings: Path, token: str, file_logging: bool) -> None:
    """Write `isolate_user_dir`'s settings into the ``project.godot``, or the file loaded after
    it, at `settings`."""
    # What this pair of calls actually does, which an earlier version of this comment got
    # wrong: `read_text` reads with universal newlines, so a CRLF `project.godot` arrives here
    # as LF only, and `newline=""` on the write then puts exactly that back. The copy ends up
    # LF-only whatever the original used. `newline=""` is still what makes that true: without
    # it, `write_text` would translate every line feed to the platform's ending, which on
    # Windows turns a file this function changed two lines of into a file with every line
    # changed. Godot reads either ending and the copy is deleted when the worker finishes, so
    # LF here is a safe answer rather than a preserved one -- `scripts/rehearse_release.py` is
    # where preserving matters, because it edits the repository's own files. `marker_run.py`
    # uses the same pair, `read_settings` and `write_settings`.
    # `tests/test_project_settings.py` pins it.
    text = read_settings(settings)
    for key in _with_overrides(text, _APPLICATION, _USE_CUSTOM_USER_DIR):
        text = with_setting(text, _APPLICATION, key, "true")
    for key in _with_overrides(text, _APPLICATION, _CUSTOM_USER_DIR_NAME):
        text = with_setting(text, _APPLICATION, key, f'"{worker_user_dir_name(token)}"')
    # A later file without a name leaves the project's own name standing. An empty one clears it.
    values = {name.removeprefix(f"{_APPLICATION}/"): value for _, name, value in _assignments(text)}
    for key in _with_overrides(text, _APPLICATION, _PROJECT_NAME):
        absent = "" if settings.name == "project.godot" else '"kept"'
        if not _NOT_EMPTY.match(values.get(key, absent)):
            text = with_setting(text, _APPLICATION, key, f'"{token}"')
    if not file_logging:  # the log is deleted with the worker's user:// anyway
        for key in sorted({f"{_FILE_LOGGING}.pc", *_with_overrides(text, _DEBUG, _FILE_LOGGING)}):
            text = with_setting(text, _DEBUG, key, "false")
    write_settings(settings, text)


def release_user_dir(token: str) -> None:
    """Delete the ``user://`` directory `isolate_user_dir` gave the copy identified by `token`.

    `engine.adapter.Adapter.release_copy`: the engine deletes the project copy itself, but the
    directory Godot wrote outside it is ours to remove. Nothing reads it after the worker's last
    suite run -- it holds that framework's temporary files, and Godot's own log under
    ``--godot-file-logging`` -- and leaving it
    would grow the machine's data directory by one directory per worker per run, forever.

    Best effort on purpose, and it never raises: this runs when the mutants are already scored, so a
    directory a virus scanner still has open must not turn a finished run into a failed one. The
    path is built from the run's own token, so there is nothing else it can name.

    It then lets go of the lock `isolate_user_dir` took, and deletes the lock file only once the
    folder is gone: a folder that would not delete keeps its lock file, so the next run's sweep
    (`sweep_dead_user_dirs`) tries again.
    """
    folder = worker_user_dirs_root() / token
    shutil.rmtree(folder, ignore_errors=True)
    _let_go(token, delete=not _still_there(folder))
    warn_if_left_behind(folder)


def sweep_dead_user_dirs() -> None:
    """Delete the ``user://`` folders of every run that died without releasing them.

    A run killed outright (``kill -9``, Task Manager, a cancelled CI job) never reaches
    `release_user_dir`, so its workers' folders would stay forever. Each folder ``gdmutant/<token>``
    has a lock file beside it, ``gdmutant/<token>.lock``, that its run holds an operating-system
    lock on from before the folder exists until after it is deleted (`isolate_user_dir`). The
    operating system drops that lock when the process ends, however it ends. So a lock this
    function can take belongs to a run that is gone, and its folder is deleted; a lock it cannot
    take belongs to a run still going, and is left alone.

    Two things are never used to decide: a folder's age, and a name that merely looks like
    gdmutant's. A folder with no lock file beside it (made by a gdmutant from before these locks, or
    by a run that could not take one) is never touched, because nothing says whether its run is
    alive. A lock file with no folder, from a run that died before Godot created one, is deleted.

    Best effort and never raises, like `release_user_dir`: a folder that will not delete keeps its
    lock file, so a later run tries again.
    """
    root = worker_user_dirs_root()
    try:
        locks = sorted(root.glob(f"*{_LOCK_SUFFIX}"))
    except OSError:  # no such folder yet, or one we may not read
        return
    for lock in locks:
        name = lock.name.removesuffix(_LOCK_SUFFIX)
        if name in ("", ".", ".."):  # would name this folder or its parent: never a token's
            continue
        try:
            fd = _try_hold(lock)
        except _NoLocking:  # no lock here can say whether its run is alive
            return
        if fd is None:  # a live run's, or not ours to judge
            continue
        folder = root / name
        shutil.rmtree(folder, ignore_errors=True)
        _close(lock, fd, delete=not _still_there(folder))


def _lock_path(token: str) -> Path:
    return worker_user_dirs_root() / f"{token}{_LOCK_SUFFIX}"


def _hold(token: str) -> None:
    """Take and keep the lock on `token`'s lock file, creating the file.

    Gives up quietly, leaving the folder unlocked, when the file cannot be made or locked: the run
    is then no worse off than one from before these locks, and its own `release_user_dir` still
    deletes the folder. Giving up deletes the lock file too, since nothing would ever delete an
    unlocked one, and it happens at once on a filesystem that cannot lock at all (`_NoLocking`),
    rather than after every retry. The token is this run's alone, so the file is this call's."""
    lock = _lock_path(token)
    for _ in range(_LOCK_TRIES):
        try:
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.touch()
            fd = _try_hold(lock)
        except (OSError, _NoLocking):
            break
        if fd is not None:
            with _HELD_GUARD:
                _HELD[token] = fd
            return
        # Another run's sweep holds it for a moment, having found no folder; it then deletes the
        # file, and the next try makes a fresh one.
        time.sleep(_LOCK_RETRY_SECS)
    with suppress(OSError):
        lock.unlink()


def _let_go(token: str, delete: bool) -> None:
    """Release the lock `_hold` took for `token`, if it took one, deleting the file if `delete`."""
    with _HELD_GUARD:
        fd = _HELD.pop(token, None)
    if fd is not None:
        _close(_lock_path(token), fd, delete)


def _try_hold(lock: Path) -> int | None:
    """An open descriptor holding the lock on the file at `lock`, or None if it cannot be locked.

    None too when the file is not the one at `lock` any more. On POSIX a sweep deletes a lock file
    while holding it (`_close`), so a run that opened the file just before then gets the lock on a
    file no other run can find. Comparing the open file with the one at the path catches that,
    and `_hold` tries again with a fresh file rather than guard its folder with a lock nobody can
    see.

    Raises `_NoLocking`, having closed the file, when the filesystem cannot lock at all.
    """
    try:
        fd = os.open(lock, os.O_RDWR)
    except OSError:  # gone already, or not a file we may open
        return None
    try:
        with suppress(OSError):  # deleted between the open and the stat
            if _lock(fd):
                opened, named = os.fstat(fd), os.stat(lock)
                if (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino):
                    return fd
    except _NoLocking:
        os.close(fd)
        raise
    os.close(fd)  # which also lets go of a lock taken above
    return None


def _close(lock: Path, fd: int, delete: bool) -> None:
    """Let go of the lock held through `fd`, and delete the file at `lock` if `delete`. Never
    raises.

    The order differs by platform, and each order is the one that cannot strand another run.
    POSIX deletes the file while still holding its lock: a run that opened the file a moment
    earlier and gets the lock next then finds the file gone (`_try_hold`) and makes a fresh one.
    Deleting after letting go could instead delete it from under a run that had just locked it.
    Windows refuses to delete a file anyone has open, this process included, so it deletes after
    closing, and that refusal is what protects a run that has the file open by then."""
    posix = sys.platform != "win32"
    if delete and posix:
        with suppress(OSError):
            lock.unlink()
    _unlock(fd)
    with suppress(OSError):
        os.close(fd)
    if delete and not posix:
        with suppress(OSError):  # another run has it open this instant: it is theirs now
            lock.unlink()


def _still_there(folder: Path) -> bool:
    try:
        return folder.exists()
    except OSError:  # e.g. one Windows is still deleting
        return True


def _lock(fd: int) -> bool:
    """Take the lock on the open file `fd` without waiting: True if this process now holds it,
    False if another descriptor does. Raises `_NoLocking` if the filesystem cannot lock at all.

    `fcntl.flock` on POSIX and `msvcrt.locking` on Windows. Both conflict between two descriptors
    even inside one process, which is what lets one run's sweep skip that same run's live folders,
    and the operating system drops both when the process ends, whatever ends it."""
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in _BUSY:
            return False
        raise _NoLocking from error  # the cause carries the error itself
    return True


def _unlock(fd: int) -> None:
    """Undo `_lock`. Never raises: closing the file drops the lock in any case."""
    with suppress(OSError):
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)


def godot_data_path() -> Path:
    """Where Godot puts a project's ``user://`` directory on this machine.

    A second copy of a rule Godot owns (``OS::get_data_path``), which is worth saying out loud. It
    is used only to delete directories gdmutant asked Godot to create, this run's own or, through
    `sweep_dead_user_dirs`, a dead run's beside a lock file it can take, so the whole cost of the
    two drifting apart is a leftover directory, never a wrong verdict and never a deletion
    somewhere else. The live parallel gate checks the two still agree the only way that can be
    checked: it runs real Godot and then asserts the directory turned up here.
    """
    if sys.platform == "win32":
        # Godot falls back to the current directory when APPDATA is somehow unset, and so does this.
        return Path(os.environ.get("APPDATA") or ".")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    # Linux/BSD: XDG_DATA_HOME, which Godot uses only when it is absolute, else ~/.local/share.
    xdg = os.environ.get("XDG_DATA_HOME", "")
    return Path(xdg) if xdg.startswith("/") else Path.home() / ".local" / "share"
