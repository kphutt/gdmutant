"""tests/read_recorder.py: the record of which files each test module reads (GM-53).

The mutation cache drops a cached verdict when a file its tests read changes, so a read this
recorder misses is a stale verdict nobody notices. These tests drive the hook in this process with
synthetic audit events and a synthetic stack, the way the launch-budget tests replay theirs: a real
`sys.addaudithook` cannot be removed once added, and a fresh process per case would cost a launch
each against the suite's ratchet. Each test gets its own recorder state, swapped in and back out.
The wiring through `conftest.py` is checked where it runs for real: the mutation workflow's stage
step refuses a record that lacks the read in `mutmut_cache.READS_SENTINEL`.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest
import read_recorder as rr

ROOT_FILES = {
    "docs/a.md": "a",
    "gdmutant/lib.py": "X = 1\n",
    "scripts/helper.py": "# helper\n",
}


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tree to record under, with a fresh recorder state that is on and in a recording phase."""
    root = (tmp_path / "tree").resolve()
    for rel, text in ROOT_FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    state = rr._State()
    state.root = root
    state.root_prefix = os.path.normcase(str(root)) + os.sep
    state.installed = True
    monkeypatch.setattr(rr, "_STATE", state)
    monkeypatch.setenv("MUTANT_UNDER_TEST", "")
    return root


def _event(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    args: tuple[Any, ...],
    code: set[str],
    *,
    loading: bool = False,
) -> None:
    """Feed one audit event to the hook, as if `code` (tree paths) were on the stack."""
    monkeypatch.setattr(rr, "_stack", lambda: (loading, set(code)))
    rr._hook(event, args)


TEST_X = {"tests/test_x.py"}


def test_reads_and_listings_go_to_the_running_module_and_its_code(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, "open", (str(tree / "docs" / "a.md"), "r", 0), TEST_X)
        _event(monkeypatch, "os.listdir", (str(tree / "docs"),), TEST_X | {"scripts/helper.py"})
        _event(monkeypatch, "open", (str(tree.parent / "outside.txt"), "w", 0), TEST_X)
    got = rr.snapshot()
    assert got["modules"]["tests/test_x.py"]["reads"] == ["docs/", "docs/a.md"]
    assert got["files"]["scripts/helper.py"] == ["docs/"]
    assert got["global"] == [] and got["global_wildcard"] is False


def test_only_installed_packages_on_the_stack_is_not_a_read(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, "os.scandir", (str(tree),), set())  # pytest scanning the tree
    assert rr.snapshot()["modules"]["tests/test_x.py"]["reads"] == []


@pytest.mark.parametrize(
    ("args", "cwd", "wildcard"),
    [
        pytest.param(["python", "-c", "pass"], None, True, id="inherits-the-tree-as-cwd"),
        pytest.param(["python", "-c", "pass"], "OUTSIDE", False, id="confined-outside"),
        pytest.param(["python", "TREE/docs/a.md"], "OUTSIDE", True, id="names-a-tree-path"),
        pytest.param(["python", "../tree/docs/a.md"], "OUTSIDE", True, id="relative-into-tree"),
        pytest.param(None, "OUTSIDE", True, id="unreadable-arguments"),
    ],
)
def test_a_process_is_a_wildcard_unless_provably_outside_the_tree(
    tree: Path, monkeypatch: pytest.MonkeyPatch, args: Any, cwd: Any, wildcard: bool
) -> None:
    outside = tree.parent / "elsewhere"
    outside.mkdir()
    if args is not None:
        args = [a.replace("TREE", str(tree)) for a in args]
    cwd = str(outside) if cwd == "OUTSIDE" else cwd
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, "subprocess.Popen", ("python", args, cwd, None), TEST_X)
    assert rr.snapshot()["modules"]["tests/test_x.py"]["wildcard"] is wildcard


@pytest.mark.parametrize("event", sorted(rr._SPAWN_EVENTS))
def test_every_other_process_event_is_always_a_wildcard(
    tree: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, event, ("anything",), TEST_X)
    assert rr.snapshot()["modules"]["tests/test_x.py"]["wildcard"] is True


def test_a_process_started_inside_imported_code_marks_that_code(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, "os.system", ("git init",), TEST_X | {"tests/template_cache.py"})
    assert "tests/template_cache.py" in rr.snapshot()["wildcard_files"]


def test_reads_outside_a_module_or_in_a_shared_fixture_are_global(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _event(monkeypatch, "open", (str(tree / "docs" / "a.md"), "r", 0), {"tests/conftest.py"})
    with rr.in_module("tests/test_x.py"), rr.global_scope():
        _event(monkeypatch, "os.listdir", (str(tree / "gdmutant"),), TEST_X)
        _event(monkeypatch, "os.system", ("true",), TEST_X)
    got = rr.snapshot()
    assert set(got["global"]) == {"docs/a.md", "gdmutant/"}
    assert got["modules"]["tests/test_x.py"]["reads"] == []
    assert got["global_wildcard"] is True
    assert "process started" in got["global_reasons"][0]


def test_loading_code_while_a_test_runs_is_global_but_while_collecting_it_is_not(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = str(tree / "scripts" / "helper.py")
    with rr.in_module("tests/test_x.py", collecting=True):
        _event(monkeypatch, "open", (helper, "r", 0), TEST_X, loading=True)
    with rr.in_module("tests/test_y.py"):
        _event(monkeypatch, "open", (helper, "r", 0), {"tests/test_y.py"}, loading=True)
    got = rr.snapshot()
    assert "scripts/helper.py" in got["modules"]["tests/test_x.py"]["reads"]
    assert "scripts/helper.py" in got["global"]


def test_a_load_served_from_cached_bytecode_counts_as_a_load_of_its_source(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second load of a module reads its .pyc and only stats the .py (seen on Linux CI).
    pyc = str(tree / "scripts" / "__pycache__" / "helper.cpython-312.pyc")
    with rr.in_module("tests/test_x.py", collecting=True):
        _event(monkeypatch, "open", (pyc, "rb", 0), TEST_X, loading=True)
    assert "scripts/helper.py" in rr.snapshot()["modules"]["tests/test_x.py"]["reads"]
    assert rr.source_of("__pycache__/top.cpython-312.opt-1.pyc") == "top.py"
    assert rr.source_of("docs/guide.md") == "docs/guide.md"


def test_loading_gdmutant_source_is_not_a_read_but_reading_it_is(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = str(tree / "gdmutant" / "lib.py")
    with rr.in_module("tests/test_x.py", collecting=True):
        _event(monkeypatch, "open", (lib, "r", 0), TEST_X, loading=True)
    with rr.in_module("tests/test_y.py"):
        _event(monkeypatch, "open", (lib, "r", 0), {"tests/test_y.py"})
    got = rr.snapshot()
    assert "gdmutant/lib.py" not in got["modules"]["tests/test_x.py"]["reads"]
    assert "gdmutant/lib.py" in got["modules"]["tests/test_y.py"]["reads"]


def test_an_error_inside_the_hook_marks_the_record_as_reading_everything(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(rr, "note", broken)
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, "open", (str(tree / "docs" / "a.md"), "r", 0), TEST_X)
    got = rr.snapshot()
    assert got["global_wildcard"] is True
    assert "boom" in got["global_reasons"][0]


def test_nothing_is_recorded_or_written_while_a_mutant_runs(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tree.parent / "reads.json"
    rr._STATE.out = out
    monkeypatch.setenv("MUTANT_UNDER_TEST", "gdmutant.mod.x_f__mutmut_1")
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, "open", (str(tree / "docs" / "a.md"), "r", 0), TEST_X)
    rr.write()
    assert rr.snapshot()["modules"] == {}
    assert not out.exists()


def test_write_puts_the_record_where_it_was_asked_for(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tree.parent / "work" / "reads.json"
    rr._STATE.out = out
    with rr.in_module("tests/test_x.py"):
        _event(monkeypatch, "open", (str(tree / "docs" / "a.md"), "r", 0), TEST_X)
    rr.write()
    assert '"docs/a.md"' in out.read_text(encoding="utf-8")
    assert rr.snapshot()["version"] == rr.FORMAT_VERSION == 3


def test_the_closure_follows_modules_and_imported_names_but_not_gdmutant(tree: Path) -> None:
    helper = types.ModuleType("helper_for_test")
    helper.__file__ = str(tree / "scripts" / "helper.py")
    lib = types.ModuleType("lib_for_test")
    lib.__file__ = str(tree / "gdmutant" / "lib.py")

    def imported() -> None: ...

    imported.__module__ = "helper_for_test"
    module = types.ModuleType("test_y")
    module.direct = lib  # type: ignore[attr-defined]
    module.taken = imported  # type: ignore[attr-defined]
    sys.modules["helper_for_test"] = helper
    try:
        assert rr.code_closure(module) == {"scripts/helper.py"}
        with rr.in_module("tests/test_y.py"):
            pass
        rr.note_closure("tests/test_y.py", module)
        assert rr.snapshot()["modules"]["tests/test_y.py"]["closure"] == ["scripts/helper.py"]
    finally:
        del sys.modules["helper_for_test"]


def test_every_phase_where_the_unmutated_suite_runs_is_recorded() -> None:
    assert {"", "stats", "list_all_tests"} == rr.RECORDING_PHASES


def test_bookkeeping_and_bytecode_are_not_recorded() -> None:
    assert not rr.is_recorded_path("mutmut-stats.json")
    assert not rr.is_recorded_path("gdmutant/mod.py.meta")
    assert not rr.is_recorded_path("tests/__pycache__/x.pyc")
    assert rr.is_recorded_path("docs/guide.md")


def test_relative_rejects_descriptors_and_paths_outside(tmp_path: Path) -> None:
    assert rr.relative(3, tmp_path) is None
    assert rr.relative(tmp_path.parent / "x", tmp_path.resolve()) is None
    assert rr.relative(tmp_path / "a" / "b", tmp_path.resolve()) == "a/b"
    assert rr.relative(tmp_path, tmp_path.resolve()) == ""
