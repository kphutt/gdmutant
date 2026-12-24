"""Tests for starting and stopping a command's whole process tree, with both platforms faked.

The real-process tests, which run whichever platform this is, are in test_bounded_output.py."""

from __future__ import annotations

import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from gdmutant.engine import process_tree
from gdmutant.engine.process_tree import ProcessTree


@dataclass
class _FakeProcess:
    pid: int = 4242
    _handle: int = 77
    killed: bool = False

    def kill(self) -> None:
        self.killed = True


@dataclass
class _FakeWin32:
    """Records every Job Object call, in order."""

    job: int | None = 9
    assigns: bool = True
    terminates: bool = True
    peak: int | None = 123
    calls: list[str] = field(default_factory=list)

    def new_job(self) -> int | None:
        self.calls.append("new_job")
        return self.job

    def assign(self, job: int, process: int) -> bool:
        self.calls.append(f"assign {job} {process}")
        return self.assigns

    def resume(self, process: int) -> None:
        self.calls.append(f"resume {process}")

    def terminate(self, job: int) -> bool:
        self.calls.append(f"terminate {job}")
        return self.terminates

    def peak_memory(self, job: int) -> int | None:
        self.calls.append(f"peak_memory {job}")
        return self.peak

    def close(self, job: int) -> None:
        self.calls.append(f"close {job}")


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> _FakeWin32:
    api = _FakeWin32()
    monkeypatch.setattr(process_tree.sys, "platform", "win32")
    monkeypatch.setattr(process_tree, "_windows", lambda: api)
    return api


def _fake_popen(
    monkeypatch: pytest.MonkeyPatch, seen: dict[str, object], api: _FakeWin32 | None = None
) -> _FakeProcess:
    process = _FakeProcess()

    def popen(command: list[str], **kwargs: object) -> _FakeProcess:
        seen.update(kwargs)
        if api is not None:
            api.calls.append("popen")
        return process

    monkeypatch.setattr(process_tree.subprocess, "Popen", popen)
    return process


def _no_taskkill(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("taskkill ran although the job stopped the tree")

    monkeypatch.setattr(process_tree.subprocess, "run", fail)


# --- Windows: a Job Object ----------------------------------------------------------------------


def test_on_windows_the_command_is_in_its_job_before_it_runs(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    seen: dict[str, object] = {}
    _fake_popen(monkeypatch, seen, windows)
    tree = process_tree.start(["x"], ".")
    # Suspended until assigned, so nothing it starts can escape the job.
    assert seen["creationflags"] == process_tree._CREATE_SUSPENDED
    assert windows.calls == ["new_job", "popen", "assign 9 77", "resume 77"]
    assert tree.job == 9
    assert (seen["stdout"], seen["stderr"]) == (subprocess.PIPE, subprocess.PIPE)


def test_on_windows_a_job_the_command_cannot_join_falls_back_to_none(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    windows.assigns = False
    _fake_popen(monkeypatch, {}, windows)
    tree = process_tree.start(["x"], ".")
    assert windows.calls == ["new_job", "popen", "assign 9 77", "close 9", "resume 77"]
    assert tree.job is None


def test_on_windows_an_interrupted_assign_stops_the_command_and_releases_the_job(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    def interrupted(job: int, process: int) -> bool:
        windows.calls.append("assign")
        raise KeyboardInterrupt

    monkeypatch.setattr(windows, "assign", interrupted)
    _no_taskkill(monkeypatch)
    process = _fake_popen(monkeypatch, {}, windows)
    with pytest.raises(KeyboardInterrupt):
        process_tree.start(["x"], ".")
    assert windows.calls == ["new_job", "popen", "assign", "terminate 9", "close 9"]
    assert process.killed


def test_on_windows_a_failed_stop_after_a_failed_start_still_releases_the_job(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    def fails(*args: object) -> None:
        raise OSError("failed")

    monkeypatch.setattr(windows, "resume", fails)
    monkeypatch.setattr(windows, "terminate", fails)
    _fake_popen(monkeypatch, {}, windows)
    with pytest.raises(OSError, match="failed"):
        process_tree.start(["x"], ".")
    assert windows.calls[-1] == "close 9"


def test_on_windows_an_interrupt_before_the_job_is_joined_stops_the_command_and_releases_it(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    # Ctrl-C right after the command starts, while it is still suspended and outside its job.
    real = process_tree.ProcessTree
    interrupts = [KeyboardInterrupt()]

    def interrupted_once(*args: object, **kwargs: object) -> ProcessTree:
        if interrupts:
            raise interrupts.pop()
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(process_tree, "ProcessTree", interrupted_once)
    _no_taskkill(monkeypatch)
    process = _fake_popen(monkeypatch, {}, windows)
    with pytest.raises(KeyboardInterrupt):
        process_tree.start(["x"], ".")
    assert windows.calls == ["new_job", "popen", "terminate 9", "close 9"]
    assert process.killed


def test_on_windows_a_command_that_cannot_resume_is_stopped(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    def fails(process: int) -> None:
        windows.calls.append("resume")
        raise OSError("could not resume the test command")

    monkeypatch.setattr(windows, "resume", fails)
    _no_taskkill(monkeypatch)
    process = _fake_popen(monkeypatch, {}, windows)
    with pytest.raises(OSError, match="resume"):
        process_tree.start(["x"], ".")
    assert windows.calls[-3:] == ["resume", "terminate 9", "close 9"]
    assert process.killed


@pytest.mark.parametrize("failure", [OSError("no kernel32"), AttributeError("NtResumeProcess")])
def test_on_windows_without_the_win32_bindings_the_command_starts_without_a_job(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    def unavailable() -> None:
        raise failure

    monkeypatch.setattr(process_tree.sys, "platform", "win32")
    monkeypatch.setattr(process_tree, "_windows", unavailable)
    seen: dict[str, object] = {}
    _fake_popen(monkeypatch, seen)
    tree = process_tree.start(["x"], ".")
    assert seen["creationflags"] == 0
    assert tree.job is None


def test_on_windows_no_job_starts_the_command_normally(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    windows.job = None
    seen: dict[str, object] = {}
    _fake_popen(monkeypatch, seen, windows)
    tree = process_tree.start(["x"], ".")
    assert seen["creationflags"] == 0
    assert windows.calls == ["new_job", "popen"]
    assert tree.job is None


@pytest.mark.parametrize(("job", "calls"), [(9, ["new_job", "close 9"]), (None, ["new_job"])])
def test_on_windows_a_command_that_cannot_start_releases_its_job(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32, job: int | None, calls: list[str]
) -> None:
    def missing(command: list[str], **kwargs: object) -> None:
        raise FileNotFoundError(command[0])

    windows.job = job
    monkeypatch.setattr(process_tree.subprocess, "Popen", missing)
    with pytest.raises(FileNotFoundError):
        process_tree.start(["x"], ".")
    assert windows.calls == calls


def test_on_windows_a_kill_terminates_the_job_then_the_command(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    _no_taskkill(monkeypatch)
    process = _FakeProcess()
    ProcessTree(process, job=9).kill()  # type: ignore[arg-type]
    assert windows.calls == ["terminate 9"]
    assert process.killed


@pytest.mark.parametrize(("job", "terminates"), [(None, True), (9, False)])
def test_on_windows_without_a_working_job_a_kill_uses_taskkill(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32, job: int | None, terminates: bool
) -> None:
    windows.terminates = terminates
    calls: list[object] = []
    process = _FakeProcess()
    monkeypatch.setattr(
        process_tree.subprocess,
        "run",
        lambda command, **kwargs: calls.append((command, kwargs["timeout"], process.killed)),
    )
    ProcessTree(process, job).kill()  # type: ignore[arg-type]
    # Before the kill: taskkill walks the tree from a process that is still alive.
    assert calls == [(["taskkill", "/T", "/F", "/PID", "4242"], 5.0, False)]
    assert process.killed


@pytest.mark.parametrize(
    "failure",
    [FileNotFoundError("taskkill"), subprocess.TimeoutExpired("taskkill", 5.0)],
    ids=["missing", "hung"],
)
def test_on_windows_a_failed_taskkill_still_kills_the_command(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32, failure: Exception
) -> None:
    def failing(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(process_tree.subprocess, "run", failing)
    process = _FakeProcess()
    ProcessTree(process).kill()  # type: ignore[arg-type]
    assert process.killed


def test_on_windows_a_ctrl_c_during_the_kill_still_kills_the_command(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    def interrupted(job: int) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(windows, "terminate", interrupted)
    process = _FakeProcess()
    with pytest.raises(KeyboardInterrupt):
        ProcessTree(process, job=9).kill()  # type: ignore[arg-type]
    assert process.killed


def test_closing_releases_the_job_once(windows: _FakeWin32) -> None:
    tree = ProcessTree(_FakeProcess(), job=9)  # type: ignore[arg-type]
    tree.close()
    tree.close()
    assert windows.calls == ["close 9"]
    assert tree.job is None


# --- elsewhere: a process group ------------------------------------------------------------------


def test_elsewhere_the_command_leads_a_process_group_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}
    monkeypatch.setattr(process_tree.sys, "platform", "linux")
    _fake_popen(monkeypatch, seen)
    tree = process_tree.start(["x"], ".")
    assert seen["start_new_session"] is True
    assert (seen["stdout"], seen["stderr"]) == (subprocess.PIPE, subprocess.PIPE)
    assert tree.job is None


@pytest.mark.parametrize(
    "failure", [None, ProcessLookupError(4242), PermissionError(1, "Operation not permitted")]
)
def test_elsewhere_a_kill_stops_the_process_group(
    monkeypatch: pytest.MonkeyPatch, failure: OSError | None
) -> None:
    # A group that already exited, or one with a member we may not signal, still kills the command.
    groups: list[tuple[int, int]] = []

    def killpg(pid: int, sig: int) -> None:
        groups.append((pid, sig))
        if failure is not None:
            raise failure

    process = _FakeProcess()
    monkeypatch.setattr(process_tree.sys, "platform", "linux")
    monkeypatch.setattr(process_tree.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(process_tree.signal, "SIGKILL", 9, raising=False)
    ProcessTree(process).kill()  # type: ignore[arg-type]
    assert groups == [(4242, 9)]
    assert process.killed


def test_on_windows_closing_waits_for_a_kill_that_is_using_the_job(
    monkeypatch: pytest.MonkeyPatch, windows: _FakeWin32
) -> None:
    # Ctrl-C can kill on the main thread while the worker closes the same tree.
    terminating = threading.Event()
    finish = threading.Event()

    def slow_terminate(job: int) -> bool:
        windows.calls.append(f"terminate {job}")
        terminating.set()
        finish.wait(10)
        windows.calls.append("terminated")
        return True

    monkeypatch.setattr(windows, "terminate", slow_terminate)
    tree = ProcessTree(_FakeProcess(), job=9)  # type: ignore[arg-type]
    killer = threading.Thread(target=tree.kill)
    killer.start()
    terminating.wait(10)
    closer = threading.Thread(target=tree.close)
    closer.start()
    closer.join(0.3)
    assert closer.is_alive(), "the job was closed while a kill was using it"
    finish.set()
    killer.join(10)
    closer.join(10)
    assert windows.calls == ["terminate 9", "terminated", "close 9"]


# --- how much memory the tree uses ---------------------------------------------------------------


@pytest.mark.parametrize("peak", [123, None])
def test_on_windows_the_memory_is_the_peak_of_the_job(
    windows: _FakeWin32, peak: int | None
) -> None:
    windows.peak = peak
    assert ProcessTree(_FakeProcess(), 9).memory() == peak  # type: ignore[arg-type]
    assert windows.calls == ["peak_memory 9"]


@pytest.mark.parametrize(("answered", "peak"), [(1, 5 << 30), (0, None)])
def test_windows_is_asked_for_the_job_s_own_peak(answered: int, peak: int | None) -> None:
    # Runs the real call on every system, against a stand-in for the Windows library.
    asked: list[tuple[object, ...]] = []

    def query(job: int, kind: int, limits: SimpleNamespace, *rest: object) -> int:
        asked.append((job, kind, *rest))
        limits.PeakJobMemoryUsed = 5 << 30
        return answered

    win32 = object.__new__(process_tree._Win32)
    win32._kernel32 = SimpleNamespace(QueryInformationJobObject=query)
    win32._ctypes = SimpleNamespace(byref=lambda limits: limits, sizeof=lambda _: 144)
    win32._limits = SimpleNamespace
    assert win32.peak_memory(9) == peak
    assert asked == [(9, process_tree._EXTENDED_LIMIT_INFORMATION, 144, None)]


def test_on_windows_the_memory_without_a_job_is_unknown(windows: _FakeWin32) -> None:
    assert ProcessTree(_FakeProcess()).memory() is None  # type: ignore[arg-type]
    assert windows.calls == []


def test_on_linux_the_memory_is_read_for_the_command_s_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_tree.sys, "platform", "linux")
    monkeypatch.setattr(process_tree, "_group_memory", lambda group: group * 2)
    assert ProcessTree(_FakeProcess()).memory() == 8484  # type: ignore[arg-type]


def test_on_other_systems_the_memory_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_tree.sys, "platform", "darwin")
    assert ProcessTree(_FakeProcess()).memory() is None  # type: ignore[arg-type]


def _stat(pid: int, name: str, group: int, pages: int) -> str:
    """One line of /proc/<pid>/stat, whose fields 5 and 24 are the group and the resident pages."""
    fields = ["0"] * 52
    fields[0], fields[1], fields[2] = str(pid), f"({name})", "S"
    fields[4], fields[23] = str(group), str(pages)
    return " ".join(fields) + "\n"


def test_a_group_s_memory_adds_up_its_members_and_no_one_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(process_tree, "_page_size", lambda: 4096)
    for pid, name, group, pages in [
        (42, "godot", 42, 10),
        (43, "a ) S 1 (b", 42, 5),  # a name may hold spaces and brackets
        (44, "other", 7, 1000),
    ]:
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(_stat(pid, name, group, pages), encoding="utf-8")
    (tmp_path / "45").mkdir()  # exited since the listing: no stat
    (tmp_path / "self").mkdir()
    assert process_tree._group_memory(42, tmp_path) == 15 * 4096


def test_reading_a_group_s_memory_shares_no_pid_string(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Python keeps shared strings in one table and rebuilds it as they come and go. In the mutation
    # sweep, where that table is large, a rebuild took 3.8 MB in the middle of a run.
    monkeypatch.setattr(process_tree, "_page_size", lambda: 4096)
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "stat").write_text(_stat(4242, "godot", 42, 3), encoding="utf-8")
    shared: list[str] = []

    def intern(text: str) -> str:
        shared.append(text)
        return text

    monkeypatch.setattr(sys, "intern", intern)
    assert process_tree._group_memory(42, tmp_path) == 3 * 4096
    assert shared == []


def test_a_group_s_memory_is_unknown_without_a_process_list(tmp_path: Path) -> None:
    assert process_tree._group_memory(42, tmp_path / "missing") is None


def test_the_page_size_is_the_system_s(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        process_tree.os, "sysconf", {"SC_PAGE_SIZE": 16384}.__getitem__, raising=False
    )
    assert process_tree._page_size() == 16384
