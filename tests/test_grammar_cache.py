"""Two gdmutant processes starting together must not race on gdtoolkit's grammar cache folder.

gdtoolkit builds its grammars from a cache folder it makes on first use. Version 4.5.0 checks that
the folder is missing before it creates it, without ``exist_ok``. Two processes that both see it
missing both try to create it, and the second one crashes with `FileExistsError`. gdmutant now
makes that folder itself, idempotently, when the GDScript adapter is imported, so 4.5.0 always
finds it and never reaches its own create. Version 4.8.0 makes the folder with ``exist_ok`` every
time, so it is safe on its own.
"""

from __future__ import annotations

import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from gdtoolkit.parser import parser as gdparser

import gdmutant.adapters.gdscript as adapter

REPO = Path(__file__).resolve().parent.parent

#: Loaded into each child through ``PYTHONPATH`` before gdmutant starts. It holds both children at
#: two meeting points, so the race happens every run instead of by luck: once at start-up, so the
#: two really start together, and once inside gdtoolkit's own create of the cache folder, after its
#: "is it missing?" check, so both children have checked before either creates it. That is the
#: worst order the race can take. A child that waits 20 seconds at a meeting point without the
#: other arriving leaves a note, and the test fails on it, so a run where the two never met cannot
#: pass. The wrap touches only gdtoolkit's parser module, never gdmutant's own call.
#: The test's 60 s `communicate` bound is counted by the suite's `WORK_LOG` wait measure. The 20 s
#: meeting deadline here is not: that measure reads only parsed test code, and this string is never
#: parsed. Both are bounds a passing run never reaches (the two children meet within a second or
#: two of starting).
_SITECUSTOMIZE = """\
import os
import sys
import time
from pathlib import Path

_MEET = Path(os.environ["GDMUTANT_TEST_MEET"])


def _meet(point):
    (_MEET / f"{point}-{os.getpid()}").touch()
    deadline = time.monotonic() + 20
    while len(list(_MEET.glob(f"{point}-*"))) < 2:
        if time.monotonic() > deadline:
            (_MEET / f"alone-{point}-{os.getpid()}").touch()
            return
        time.sleep(0.01)


_meet("start")

import gdtoolkit.parser.parser  # noqa: E402

_module = sys.modules["gdtoolkit.parser.parser"]


class _GdtoolkitOs:
    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def makedirs(*args, **kwargs):
        _meet("makedirs")
        return os.makedirs(*args, **kwargs)


_module.os = _GdtoolkitOs()
"""


def test_two_processes_starting_together_with_no_grammar_cache_both_finish(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"  # the cache root gdtoolkit picks: under HOME on POSIX
    home.mkdir()
    meet = tmp_path / "meet"
    meet.mkdir()
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
    target = tmp_path / "turn_order.gd"
    target.write_text((REPO / "corpus" / "turn_order.gd").read_text(encoding="utf-8"), "utf-8")
    env = {
        **os.environ,
        "HOME": str(home),
        "LOCALAPPDATA": str(home),  # gdtoolkit's cache root on Windows
        "PYTHONPATH": os.pathsep.join(filter(None, [str(hook), os.environ.get("PYTHONPATH")])),
        "GDMUTANT_TEST_MEET": str(meet),
    }
    command = [sys.executable, "-m", "gdmutant.cli", "run", str(target), "--dry-run"]
    children = [
        subprocess.Popen(
            command,
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        )
        for _ in range(2)
    ]
    try:
        # communicate, not wait: a child whose output fills its pipe would never exit under wait.
        outputs = [child.communicate(timeout=60) for child in children]
    finally:
        for child in children:
            if child.poll() is None:  # pragma: no cover - only when a child hangs past its bound
                child.kill()
                child.communicate()
    results = [
        (child.returncode, out, err) for child, (out, err) in zip(children, outputs, strict=True)
    ]

    for code, out, err in results:
        assert code == 0, f"a gdmutant process crashed (exit {code}):\n{err[-1500:]}"
        assert "mutants for" in out, f"a gdmutant process did no work:\n{out[-800:]}"
    assert len(list(meet.glob("start-*"))) == 2, "both processes must reach the start meeting"
    assert not list(meet.glob("alone-*")), "the two processes never met, so nothing raced"
    # Both processes built their grammars in the cache under tmp_path, not the real one: a test
    # whose cache went elsewhere would find the folder already there and prove nothing.
    built = list(home.rglob(f"gdtoolkit/{version('gdtoolkit')}/*.pickle"))
    assert built, f"no grammar cache was written under {home}"


def test_the_grammar_cache_folder_is_the_one_gdtoolkit_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder gdmutant makes is exactly the one gdtoolkit looks for, so gdtoolkit never makes
    one in a way that can race: 4.5.0 skips its create, and 4.8.0 asks for the same folder with
    `exist_ok`. Checked in-process against gdtoolkit's real `_get_parser`, with the grammar build
    itself stubbed out."""
    monkeypatch.setattr(gdparser, "_cache_dirpath", str(tmp_path / "cache" / "gdtoolkit"))
    adapter.make_grammar_cache_folder()
    made = tmp_path / "cache" / "gdtoolkit" / version("gdtoolkit")
    assert made.is_dir()

    def no_create(path: str, exist_ok: bool = False) -> None:
        assert exist_ok, f"gdtoolkit tried to create its cache folder: {path}"
        assert Path(path) == made, f"gdtoolkit wants another cache folder: {path}"

    module = sys.modules["gdtoolkit.parser.parser"]
    monkeypatch.setattr(module.os, "makedirs", no_create)
    monkeypatch.setattr(module.Lark, "open", lambda *args, **kwargs: "built")
    assert gdparser._get_parser("parser") == "built"


def test_making_the_grammar_cache_folder_twice_is_fine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second call finds the folder there and makes it without any error at all, not one that
    the suppress then swallows: every process after the first on a machine takes this path, and
    the suppress is only for a folder that cannot be made."""
    monkeypatch.setattr(gdparser, "_cache_dirpath", str(tmp_path / "a" / "b"))
    adapter.make_grammar_cache_folder()
    raised: list[OSError] = []
    real_makedirs = os.makedirs

    def recording_makedirs(*args: Any, **kwargs: Any) -> None:
        try:
            real_makedirs(*args, **kwargs)
        except OSError as error:
            raised.append(error)
            raise

    monkeypatch.setattr(os, "makedirs", recording_makedirs)
    adapter.make_grammar_cache_folder()
    assert raised == []
    assert (tmp_path / "a" / "b" / version("gdtoolkit")).is_dir()


def test_a_cache_folder_that_cannot_be_made_is_left_to_gdtoolkit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Making the folder early must not add a new way to fail: a command that never parses still
    runs where the cache cannot be written, and one that parses gets gdtoolkit's own error, as
    before."""
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setattr(gdparser, "_cache_dirpath", str(blocker / "gdtoolkit"))
    adapter.make_grammar_cache_folder()  # must not raise
    assert blocker.is_file()


@pytest.mark.parametrize("change", ["missing", "not a string"])
def test_a_gdtoolkit_without_the_cache_path_gets_nothing_done_and_no_error(
    change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache path is a private gdtoolkit attribute, read when the adapter is imported, which
    every command does, `--version` and `--help` included. A later gdtoolkit 4.x that drops or
    changes it must cost only the early create, never an error at import."""
    if change == "missing":
        monkeypatch.delattr(gdparser, "_cache_dirpath")
    else:
        monkeypatch.setattr(gdparser, "_cache_dirpath", 42)
    made: list[object] = []
    monkeypatch.setattr(os, "makedirs", lambda *args, **kwargs: made.append(args))
    adapter.make_grammar_cache_folder()  # must not raise
    assert made == []


@pytest.mark.parametrize("cache_root", ["gdtoolkit", os.path.join("%LOCALAPPDATA%", "gdtoolkit")])
def test_a_relative_cache_root_leaves_no_folder_where_the_command_ran(
    cache_root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gdtoolkit's cache root is relative on a platform it does not name (``""``) and on Windows
    with ``LOCALAPPDATA`` unset (the literal ``%LOCALAPPDATA%``). Every command imports the
    adapter, so the early create must not leave a folder in whatever directory it ran from, which
    may be the user's project. Only a run that parses gets gdtoolkit's own folder there, as before.
    Recorded rather than checked on disk, since no test may change the working directory.
    """
    monkeypatch.setattr(gdparser, "_cache_dirpath", cache_root)
    made: list[object] = []
    monkeypatch.setattr(os, "makedirs", lambda *args, **kwargs: made.append(args))
    adapter.make_grammar_cache_folder()
    assert made == []
