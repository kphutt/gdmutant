"""A killed ``--jobs`` run's worker ``user://`` folders are deleted by the next run (GM-4, #371).

Each isolated copy's folder ``gdmutant/<token>`` has a lock file beside it,
``gdmutant/<token>.lock``, that its process holds an operating-system lock on from
`isolate_user_dir` to `release_user_dir`.
A process that dies loses the lock, however it dies, so the next run's sweep can tell a dead run's
folders from a live one's without guessing from age or name. `conftest.py` points Godot's data
directory at a folder of each test's own, for this process and the ones it starts.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
from conftest import hold_files

from gdmutant.adapters.gdscript import project_settings
from gdmutant.adapters.gdscript.project_settings import (
    isolate_user_dir,
    release_user_dir,
    sweep_dead_user_dirs,
    worker_user_dirs_root,
)

#: A stand-in for one ``--jobs`` worker of a gdmutant run: isolate a copy (which takes the lock),
#: create the ``user://`` folder Godot would, say so, then wait on stdin. It never releases, as a
#: killed run never does.
_WORKER = """
import sys
from pathlib import Path
from gdmutant.adapters.gdscript.project_settings import isolate_user_dir, worker_user_dirs_root

token, copy = sys.argv[1], Path(sys.argv[2])
copy.mkdir()
(copy / "project.godot").write_text('[application]\\nconfig/name="probe"\\n', encoding="utf-8")
isolate_user_dir(str(copy), token)
folder = worker_user_dirs_root() / token
(folder / "logs").mkdir(parents=True)
(folder / "logs" / "godot.log").write_text("written mid-run", encoding="utf-8")
print("ready", flush=True)
sys.stdin.read()
"""

#: How long a killed process may take to lose its lock. On Windows the operating system releases a
#: dead process's locks soon after it ends, not at once.
_RELEASE_SECS = 10


def _project(where: Path) -> Path:
    where.mkdir()
    (where / "project.godot").write_text('[application]\nconfig/name="demo"\n', encoding="utf-8")
    return where


def _worker(token: str, copy: Path) -> subprocess.Popen[str]:
    child = subprocess.Popen(
        [sys.executable, "-c", _WORKER, token, str(copy)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "ready", "the worker never took its lock"
    return child


def _lock(token: str) -> Path:
    return worker_user_dirs_root() / f"{token}.lock"


def test_the_next_run_deletes_a_killed_runs_folders_and_spares_a_live_ones(tmp_path: Path) -> None:
    """The row's Done when: a child holding its lock is killed, and the next run deletes its
    folder; a child still running keeps its own. Runs on every platform CI runs (Linux, Windows)."""
    dead = _worker("dead-run-w0", tmp_path / "dead")
    live = _worker("live-run-w0", tmp_path / "live")
    try:
        root = worker_user_dirs_root()
        older = root / "older-gdmutant-w0"  # from a gdmutant before these locks: no lock file
        older.mkdir()
        dead.kill()  # SIGKILL on POSIX, TerminateProcess on Windows: no `finally` runs
        dead.wait()
        assert (root / "dead-run-w0").is_dir() and _lock("dead-run-w0").is_file()

        isolate_user_dir(str(_project(tmp_path / "next")), "next-run-w0")  # the next run
        deadline = time.monotonic() + _RELEASE_SECS
        while (root / "dead-run-w0").exists() and time.monotonic() < deadline:
            sweep_dead_user_dirs()

        assert not (root / "dead-run-w0").exists(), "the killed run's folder was left behind"
        assert not _lock("dead-run-w0").exists(), "the killed run's lock file was left behind"
        assert (root / "live-run-w0" / "logs" / "godot.log").is_file(), "a live run lost its folder"
        assert _lock("live-run-w0").is_file()
        assert older.is_dir(), "a folder with no lock file says nothing about its run"
        assert _lock("next-run-w0").is_file(), "the next run must hold a lock of its own"
    finally:
        for child in (dead, live):
            child.kill()
            child.wait()


def test_a_lock_file_whose_run_died_before_its_folder_existed_is_deleted() -> None:
    root = worker_user_dirs_root()
    root.mkdir(parents=True)
    (root / "early-w0.lock").touch()
    sweep_dead_user_dirs()
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("name", [".lock", "..lock", "...lock"])
def test_a_lock_file_whose_name_points_at_the_folder_itself_or_above_is_ignored(
    name: str,
) -> None:
    # Nothing gdmutant makes is named like this, but a suite can write beside its own user://.
    # Taken at its word, ".lock" would name the whole gdmutant folder, live runs included, and
    # "..lock" the folder itself too, and "...lock" the data folder above it.
    root = worker_user_dirs_root()
    live = root / "live-w0"
    live.mkdir(parents=True)
    (root / name).touch()
    (root / "z-dead-w0").mkdir()  # sorted after it, so the sweep must go on past it
    (root / "z-dead-w0.lock").touch()
    sweep_dead_user_dirs()
    assert live.is_dir() and root.parent.is_dir()
    assert (root / name).exists(), "a lock file this odd is left for a person to look at"
    assert not (root / "z-dead-w0").exists()


def test_isolating_a_copy_sweeps_dead_runs_and_goes_on_past_a_live_one(tmp_path: Path) -> None:
    # The sweep runs from `isolate_user_dir` itself, which is all a `--jobs` run calls. A live
    # lock sorted before a dead one must not end the sweep early.
    isolate_user_dir(str(_project(tmp_path / "a")), "a-live-w0")
    root = worker_user_dirs_root()
    (root / "a-live-w0").mkdir()
    (root / "b-dead-w0").mkdir()
    (root / "b-dead-w0.lock").touch()
    isolate_user_dir(str(_project(tmp_path / "c")), "c-next-w0")
    assert not (root / "b-dead-w0").exists() and not (root / "b-dead-w0.lock").exists()
    assert (root / "a-live-w0").is_dir() and _lock("a-live-w0").is_file()


def test_a_live_copy_in_this_same_process_is_spared(tmp_path: Path) -> None:
    # Two worker copies of one run: the second isolation sweeps, and must not take the first's
    # folder for a dead run's. Both lock calls conflict between two descriptors in one process.
    isolate_user_dir(str(_project(tmp_path / "w0")), "run-w0")
    mine = worker_user_dirs_root() / "run-w0"
    mine.mkdir()
    isolate_user_dir(str(_project(tmp_path / "w1")), "run-w1")
    assert mine.is_dir() and _lock("run-w0").is_file()
    release_user_dir("run-w0")
    assert not mine.exists() and not _lock("run-w0").exists()
    assert _lock("run-w1").is_file()


def test_releasing_lets_a_later_isolation_of_the_same_name_lock_again(tmp_path: Path) -> None:
    isolate_user_dir(str(_project(tmp_path / "a")), "run-w0")
    release_user_dir("run-w0")
    assert project_settings._HELD == {}
    isolate_user_dir(str(_project(tmp_path / "b")), "run-w0")
    assert set(project_settings._HELD) == {"run-w0"}


def test_a_folder_that_will_not_delete_keeps_its_lock_file_for_a_later_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from conftest import HELD

    isolate_user_dir(str(_project(tmp_path / "copy")), "run-w0")
    mine = worker_user_dirs_root() / "run-w0"
    (mine / "logs").mkdir(parents=True)
    (mine / "logs" / HELD).write_text("open", encoding="utf-8")
    with monkeypatch.context() as held:
        hold_files(held)
        release_user_dir("run-w0")
    assert mine.is_dir() and _lock("run-w0").is_file()
    assert project_settings._HELD == {}, "the lock itself is let go either way"
    capsys.readouterr()
    sweep_dead_user_dirs()  # the next run, once nothing holds the file
    assert not mine.exists() and not _lock("run-w0").exists()


def test_a_dead_runs_folder_that_will_not_delete_keeps_its_lock_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conftest import HELD

    root = worker_user_dirs_root()
    (root / "dead-w0" / "logs").mkdir(parents=True)
    (root / "dead-w0" / "logs" / HELD).write_text("open", encoding="utf-8")
    (root / "dead-w0.lock").touch()
    hold_files(monkeypatch)
    sweep_dead_user_dirs()
    assert (root / "dead-w0.lock").is_file()


def test_isolating_a_copy_that_fails_lets_go_of_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(project_settings, "_write_isolation", broken)
    with pytest.raises(OSError, match="disk full"):
        isolate_user_dir(str(_project(tmp_path / "copy")), "run-w0")
    assert project_settings._HELD == {}
    assert not _lock("run-w0").exists()


def test_a_copy_that_is_not_a_godot_project_takes_no_lock(tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    copy.mkdir()
    isolate_user_dir(str(copy), "run-w0")
    assert project_settings._HELD == {}
    assert not worker_user_dirs_root().exists()


def test_a_data_directory_that_cannot_hold_a_lock_file_still_isolates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A file where the folder should be: no lock file can be made, so the run goes on unlocked,
    # no worse off than a run from before these locks, and its release still runs quietly.
    blocker = tmp_path / "data"
    blocker.write_text("not a folder", encoding="utf-8")
    monkeypatch.setattr(project_settings, "godot_data_path", lambda: blocker)
    copy = _project(tmp_path / "copy")
    isolate_user_dir(str(copy), "run-w0")
    assert "custom_user_dir_name" in (copy / "project.godot").read_text(encoding="utf-8")
    assert project_settings._HELD == {}
    release_user_dir("run-w0")


def test_a_folder_whose_state_cannot_be_read_counts_as_still_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Such as one Windows is still deleting: keeping its lock file costs a retry next run, while
    # deleting it would leave the folder unguarded for good.
    def unreadable(_self: Path) -> bool:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "exists", unreadable)
    assert project_settings._still_there(tmp_path)


def test_a_sweep_of_a_folder_it_cannot_list_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(*_args: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "glob", unreadable)
    sweep_dead_user_dirs()


def test_a_lock_held_by_a_sweep_is_tried_again_and_then_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(project_settings, "_try_hold", lambda _lock: None)
    monkeypatch.setattr(project_settings.time, "sleep", slept.append)
    isolate_user_dir(str(_project(tmp_path / "copy")), "run-w0")
    assert slept == [0.01] * 100
    assert project_settings._HELD == {}
    assert not _lock("run-w0").exists(), "an unlocked lock file would never be deleted"


def _no_locking(_fd: int) -> bool:
    raise project_settings._NoLocking("Function not implemented")


def test_a_filesystem_that_cannot_lock_gives_up_at_once_and_leaves_no_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Such as ENOLCK or EOPNOTSUPP on some network and FUSE mounts. Retrying cannot help there,
    # and a lock file nothing holds would never be deleted by anything.
    slept: list[float] = []
    tried: list[int] = []

    def no_locking(fd: int) -> bool:
        tried.append(fd)
        return _no_locking(fd)

    monkeypatch.setattr(project_settings, "_lock", no_locking)
    monkeypatch.setattr(project_settings.time, "sleep", slept.append)
    copy = _project(tmp_path / "copy")
    isolate_user_dir(str(copy), "run-w0")
    assert slept == [] and len(tried) == 1, "it tried again where no try can succeed"
    assert project_settings._HELD == {}
    assert "custom_user_dir_name" in (copy / "project.godot").read_text(encoding="utf-8")
    release_user_dir("run-w0")
    assert list(worker_user_dirs_root().iterdir()) == []


def test_a_sweep_on_a_filesystem_that_cannot_lock_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = worker_user_dirs_root()
    for name in ("a-w0", "b-w0"):
        (root / name).mkdir(parents=True)
        (root / f"{name}.lock").touch()
    monkeypatch.setattr(project_settings, "_lock", _no_locking)
    sweep_dead_user_dirs()
    assert sorted(p.name for p in root.iterdir()) == ["a-w0", "a-w0.lock", "b-w0", "b-w0.lock"]


def test_a_lock_held_for_a_moment_is_taken_on_the_next_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = project_settings._try_hold
    answers = [None]
    monkeypatch.setattr(
        project_settings, "_try_hold", lambda lock: answers.pop() if answers else real(lock)
    )
    monkeypatch.setattr(project_settings.time, "sleep", lambda _secs: None)
    isolate_user_dir(str(_project(tmp_path / "copy")), "run-w0")
    assert set(project_settings._HELD) == {"run-w0"}


def test_a_lock_on_a_file_no_longer_at_its_path_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What a run sees when a sweep deleted the lock file between this run's open and its lock: it
    # holds a lock nobody else can find, so it must not count it as held.
    lock = tmp_path / "x.lock"
    lock.touch()
    other = tmp_path / "other"
    other.touch()
    real_stat = os.stat
    monkeypatch.setattr(
        project_settings.os, "stat", lambda path: real_stat(other if path == lock else path)
    )
    assert project_settings._try_hold(lock) is None
    monkeypatch.setattr(project_settings.os, "stat", real_stat)
    fd = project_settings._try_hold(lock)
    assert fd is not None, "the lock was not let go when the file did not match"
    project_settings._close(lock, fd, delete=True)


def test_a_lock_file_deleted_before_the_check_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "x.lock"
    lock.touch()
    real_stat = os.stat

    def gone(_path: object) -> os.stat_result:
        raise FileNotFoundError("gone")

    monkeypatch.setattr(project_settings.os, "stat", gone)
    assert project_settings._try_hold(lock) is None
    monkeypatch.setattr(project_settings.os, "stat", real_stat)
    fd = project_settings._try_hold(lock)
    assert fd is not None, "the lock was not let go when the file had gone"
    project_settings._close(lock, fd, delete=True)


def test_a_missing_lock_file_cannot_be_held(tmp_path: Path) -> None:
    assert project_settings._try_hold(tmp_path / "never.lock") is None


# Each platform's lock calls, through a stand-in module, so both are checked on every platform.
# The real ones are checked by the tests above, on whichever platform runs them.


class _Calls:
    def __init__(self, lock: Path, fail: int | None = None) -> None:
        self.lock, self.fail, self.seen = lock, fail, []

    def record(self, *call: object) -> None:
        # Whether the lock file still existed is how the order of unlocking and deleting shows.
        self.seen.append((*call, self.lock.exists()))
        if self.fail is not None:
            raise OSError(self.fail, os.strerror(self.fail))


def _fake_fcntl(calls: _Calls) -> types.ModuleType:
    module = types.ModuleType("fcntl")
    module.LOCK_EX, module.LOCK_NB, module.LOCK_UN = 2, 4, 8  # type: ignore[attr-defined]
    module.flock = lambda fd, op: calls.record("flock", op)  # type: ignore[attr-defined]
    return module


def _fake_msvcrt(calls: _Calls) -> types.ModuleType:
    module = types.ModuleType("msvcrt")
    module.LK_NBLCK, module.LK_UNLCK = 2, 0  # type: ignore[attr-defined]

    def locking(fd: int, mode: int, size: int) -> None:
        calls.record("locking", mode, size, os.lseek(fd, 0, os.SEEK_CUR))

    module.locking = locking  # type: ignore[attr-defined]
    return module


@pytest.fixture
def opened(tmp_path: Path) -> tuple[int, Path]:
    """A descriptor read one byte in (so a lock call must rewind it), and a separate lock file:
    deleting one that is open would fail on Windows, which would hide the order under test."""
    data = tmp_path / "data"
    data.write_bytes(b"xy")
    fd = os.open(data, os.O_RDWR)
    os.read(fd, 1)
    lock = tmp_path / "x.lock"
    lock.touch()
    return fd, lock


def test_posix_locks_with_flock_and_deletes_the_file_before_letting_go(
    opened: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fd, lock = opened
    calls = _Calls(lock)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "fcntl", _fake_fcntl(calls))
    assert project_settings._lock(fd)
    project_settings._close(lock, fd, delete=True)
    assert calls.seen == [("flock", 2 | 4, True), ("flock", 8, False)]
    assert not lock.exists()


def test_windows_locks_the_first_byte_and_deletes_the_file_after_letting_go(
    opened: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fd, lock = opened
    calls = _Calls(lock)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", _fake_msvcrt(calls))
    assert project_settings._lock(fd)
    os.read(fd, 1)
    project_settings._close(lock, fd, delete=True)
    assert calls.seen == [("locking", 2, 1, 0, True), ("locking", 0, 1, 0, True)]
    assert not lock.exists()


_FAKES = {"linux": _fake_fcntl, "win32": _fake_msvcrt}


@pytest.mark.parametrize(
    ("platform", "busy"),
    [("linux", errno.EAGAIN), ("linux", errno.EWOULDBLOCK), ("win32", errno.EACCES)],
)
def test_a_lock_someone_else_holds_is_refused_and_letting_go_never_raises(
    opened: tuple[int, Path], monkeypatch: pytest.MonkeyPatch, platform: str, busy: int
) -> None:
    fd, lock = opened
    calls = _Calls(lock, fail=busy)
    fake = _FAKES[platform](calls)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    assert project_settings._lock(fd) is False
    project_settings._close(lock, fd, delete=False)
    assert lock.exists(), "a file asked to be kept was deleted"
    assert len(calls.seen) == 2


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_a_filesystem_that_cannot_lock_is_told_apart_from_a_held_lock(
    opened: tuple[int, Path], monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    fd, lock = opened
    fake = _FAKES[platform](_Calls(lock, fail=errno.ENOLCK))
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    with pytest.raises(project_settings._NoLocking):
        project_settings._lock(fd)
    os.close(fd)


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_letting_go_never_raises_when_the_file_or_the_descriptor_is_already_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    # Another run's sweep may have deleted the lock file already, and the descriptor may already be
    # closed; `_close` runs during cleanup, where an error would end a finished run.
    lock = tmp_path / "gone.lock"
    fd = os.open(tmp_path / "data", os.O_RDWR | os.O_CREAT)
    fake = _FAKES[platform](_Calls(lock))
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    project_settings._close(lock, fd, delete=True)  # no lock file to delete, on either order
    project_settings._close(lock, fd, delete=False)  # a descriptor already closed
