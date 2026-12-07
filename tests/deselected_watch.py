"""Fail a test the mutation sweep leaves out if any gdmutant code runs while it runs.

`pyproject.toml`'s `[tool.mutmut] pytest_add_cli_args_test_selection` leaves a few slow tests out
of mutmut's runs. That costs no kill as long as each of them runs no gdmutant code, and the reason
is how mutmut picks the tests for a mutant. mutmut writes every mutant of a function into the
copied tree at once, behind one trampoline per function, and picks the active one at run time from
the mutant's name. Its stats run files a test under a function only when that function's
trampoline runs inside the test, in the pytest process, and each mutant then runs only the tests
filed under its function. A test that runs no gdmutant code is filed under nothing, so no mutant
ever runs it, deselected or not. And a test that only reads files gets the same answer for every
mutant, because the copied tree holds the same bytes whichever mutant is active.

So this plugin measures that one condition rather than reading the tests' source for it. While a
listed test runs, from the start of its setup to the end of its teardown, Python's own
`sys.monitoring` reports every code object that starts or resumes, in any thread. If one of them
comes from the `gdmutant` package, the test's teardown is reported as an error naming it. Everything
the test runs counts: its fixtures, `conftest.py`'s autouse fixtures, and imports it triggers.

The plugin runs in every ordinary pytest run (`ci.yml`'s Verify, `scripts/verify_local.py`, a
plain `uv run pytest`), which is where the listed tests still run. Under mutmut they are
deselected, so it watches nothing there.
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from collections.abc import Generator, Iterable
from pathlib import Path
from types import CodeType
from typing import Any

import pytest

#: The one form an entry may take: a test file directly under `tests/` and a plain test function in
#: it, no class and no parameters. Anything else is refused, so no other pytest option or node-id
#: spelling can drop tests out of sight of the watch.
_NODE_ID = re.compile(r"tests/test_\w+\.py::test_\w+")

#: The tool ids `sys.monitoring` lets a tool claim, tried in this order. 0 and 1 are the ones
#: debuggers and coverage claim (`sys.monitoring.DEBUGGER_ID`, `COVERAGE_ID`), so they come last.
_TOOL_IDS = (2, 3, 4, 5, 0, 1)

#: Every way a code object starts running: a call, a generator or coroutine resumed, and an
#: exception thrown into one.
_EVENT_LIST = (
    sys.monitoring.events.PY_START,
    sys.monitoring.events.PY_RESUME,
    sys.monitoring.events.PY_THROW,
)
_EVENTS = _EVENT_LIST[0] | _EVENT_LIST[1] | _EVENT_LIST[2]

#: At most this many distinct code objects are named in a failure.
_NAMED = 10


def deselected(selection: list[str]) -> list[str]:
    """The node ids `selection` deselects, refusing anything that is not a `--deselect` pair."""
    if len(selection) % 2:
        raise ValueError(f"an odd number of arguments, so not all `--deselect` pairs: {selection}")
    ids = []
    for flag, node_id in zip(selection[::2], selection[1::2], strict=True):
        if flag != "--deselect" or _NODE_ID.fullmatch(node_id) is None:
            raise ValueError(
                f"only `--deselect tests/test_x.py::test_y` pairs belong here, not {flag} {node_id}"
            )
        ids.append(node_id)
    return ids


def deselected_in(pyproject: Path) -> list[str]:
    """The node ids `pyproject`'s `[tool.mutmut]` deselects. A missing key is an empty list."""
    with pyproject.open("rb") as f:
        mutmut = tomllib.load(f)["tool"]["mutmut"]
    return deselected(mutmut.get("pytest_add_cli_args_test_selection", []))


class CodeWatch:
    """The code objects under `root` that start or resume between `start` and `stop`."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._prefix = os.path.join(os.path.normcase(str(self.root)), "")
        self.seen: dict[CodeType, None] = {}
        self._tool: int | None = None

    def _under_root(self, code: CodeType) -> bool:
        """Whether `code` was compiled from a file under the root. A name that is not absolute is
        never a match: frozen and generated code carry a name such as ``<frozen ntpath>``, which
        must never be read as a file in the working directory. The name is resolved the way the
        root is, so a module imported through a symlink, a `subst` drive or an 8.3 short path
        still counts."""
        name = code.co_filename
        if not os.path.isabs(name):
            return False
        return os.path.normcase(os.path.realpath(name)).startswith(self._prefix)

    def _hit(self, code: CodeType, offset: int, *rest: Any) -> object:
        """Note `code` if it is under the root, then turn this event off at its location: one
        sighting is all a code object needs, and that is what keeps the watch cheap."""
        self._throw(code, offset)
        return sys.monitoring.DISABLE

    def _throw(self, code: CodeType, offset: int, *rest: Any) -> None:
        """Note `code` if it is under the root. `PY_THROW` cannot be turned off at a location
        (Python drops a callback that asks to), so this one never asks."""
        if self._under_root(code):
            self.seen[code] = None

    @property
    def on(self) -> bool:
        """Whether the watch holds a tool id, so its events are on."""
        return self._tool is not None

    def start(self) -> None:
        """Claim a free `sys.monitoring` tool id and turn the events on. No id free fails."""
        if self._tool is not None:
            raise RuntimeError("this watch is already on")
        for tool in _TOOL_IDS:
            if sys.monitoring.get_tool(tool) is None:
                sys.monitoring.use_tool_id(tool, "gdmutant deselected-test watch")
                break
        else:
            raise RuntimeError("every sys.monitoring tool id is taken, so nothing can be watched")
        self._tool = tool
        self.seen.clear()
        sys.monitoring.register_callback(tool, sys.monitoring.events.PY_START, self._hit)
        sys.monitoring.register_callback(tool, sys.monitoring.events.PY_RESUME, self._hit)
        sys.monitoring.register_callback(tool, sys.monitoring.events.PY_THROW, self._throw)
        sys.monitoring.set_events(tool, _EVENTS)
        sys.monitoring.restart_events()  # undo the locations an earlier watch turned off

    def stop(self) -> list[str]:
        """Turn the events off, give the tool id back, and name what ran: ``path:line name``."""
        tool, self._tool = self._tool, None
        if tool is None:
            raise RuntimeError("this watch is not on")
        sys.monitoring.set_events(tool, 0)
        for event in _EVENT_LIST:
            sys.monitoring.register_callback(tool, event, None)
        sys.monitoring.restart_events()  # leave no location turned off for the id's next user
        sys.monitoring.free_tool_id(tool)
        return [
            f"{Path(code.co_filename).as_posix()}:{code.co_firstlineno} {code.co_qualname}"
            for code in self.seen
        ]


class DeselectedWatch:
    """The pytest plugin: watch each test whose node id is in `node_ids` for code under `root`."""

    def __init__(self, node_ids: Iterable[str], root: Path) -> None:
        self.node_ids = frozenset(node_ids)
        self.watch = CodeWatch(root)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, object, object]:
        """Watch a listed test from before its setup. Its teardown report stops the watch."""
        if item.nodeid not in self.node_ids:
            return (yield)
        self.watch.start()
        try:
            return (yield)
        finally:
            if self.watch.on:  # the run stopped before the teardown report, so nothing is judged
                self.watch.stop()

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item, call: pytest.CallInfo[None]
    ) -> Generator[None, pytest.TestReport, pytest.TestReport]:
        """Stop the watch at a listed test's teardown report, and fail that report if any
        gdmutant code ran."""
        report = yield
        if item.nodeid not in self.node_ids or call.when != "teardown":
            return report
        ran = self.watch.stop()
        if ran:
            shown = "\n  ".join(ran[:_NAMED])
            more = f"\n  ... and {len(ran) - _NAMED} more" if len(ran) > _NAMED else ""
            report.outcome = "failed"
            report.longrepr = (
                f"{item.nodeid} is in pyproject.toml's [tool.mutmut] "
                "pytest_add_cli_args_test_selection, so the mutation sweep leaves it out, but "
                "gdmutant code ran while it ran, so it could be the test that kills a mutant. "
                "Take it off that list, or stop it running this code:\n  " + shown + more
            )
        return report
