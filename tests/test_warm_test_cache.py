"""`scripts/warm_test_cache.py`: every test file is collected once, and nothing it meets ends CI."""

from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import warm_test_cache  # noqa: E402


class _Child:
    """Stands in for a started pytest, and keeps what it was started with."""

    started: list[tuple[list[str], dict[str, Any]]] = []
    exits: list[int] = []

    def __init__(self, command: list[str], **options: Any) -> None:
        self.started.append((command, options))

    def wait(self) -> int:
        return self.exits.pop()


@pytest.fixture
def children(monkeypatch: pytest.MonkeyPatch) -> type[_Child]:
    monkeypatch.setattr(_Child, "started", [])
    monkeypatch.setattr(_Child, "exits", [0, 2, 0])
    monkeypatch.setattr(warm_test_cache.subprocess, "Popen", _Child)
    monkeypatch.setattr(warm_test_cache.os, "cpu_count", lambda: 3)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    return _Child


def test_shares_puts_the_next_largest_file_in_the_smallest_share() -> None:
    files = {"b": 5, "a": 5, "big": 9, "small": 1}
    assert warm_test_cache.shares(files, 2) == [["big", "small"], ["a", "b"]]


def test_shares_leaves_out_an_empty_share() -> None:
    assert warm_test_cache.shares({"a": 1}, 4) == [["a"]]


def test_every_test_file_is_collected_once_and_a_failure_is_only_printed(
    children: type[_Child], capsys: pytest.CaptureFixture[str]
) -> None:
    assert warm_test_cache.main() == 0
    options = "-m pytest --collect-only -q --no-cov -p no:xdist"
    start = [sys.executable, *options.split()]
    given = [name for command, _ in children.started for name in command[len(start) :]]
    names = sorted(str(path) for path in (REPO / "tests").glob("test_*.py"))
    assert sorted(given) == names
    for command, how in children.started:
        assert command[: len(start)] == start
        assert how == {"cwd": REPO, "stdout": subprocess.DEVNULL}
    out = capsys.readouterr().out
    assert out == f"test cache: {len(names)} files in 3 processes, 1 failed\n"


def test_running_the_script_starts_the_processes_and_exits_with_zero(
    children: type[_Child],
) -> None:
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(REPO / "scripts" / "warm_test_cache.py"), run_name="__main__")
    assert stopped.value.code == 0
    assert len(children.started) == 3


def test_an_unknown_core_count_means_one_process(
    children: type[_Child], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(warm_test_cache.os, "cpu_count", lambda: None)
    assert warm_test_cache.main() == 0
    assert len(children.started) == 1


def test_nothing_starts_when_python_writes_no_bytecode(
    children: type[_Child],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    assert warm_test_cache.main() == 0
    assert children.started == []
    assert capsys.readouterr().out.startswith("test cache: not filled")
