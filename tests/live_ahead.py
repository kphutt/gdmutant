"""Run the live self-test's tests ahead of their turn, side by side on worker threads.

Almost all of `tests/test_selftest_live.py`'s time is Godot starting, one process at a time, while
the runner's other cores sit idle. So a test marked with an `Ahead` (``@AHEAD``) is started on a
worker thread as soon as the session begins, with a tmp_path of its own, and at its turn it only
reports what that run returned or raised, and prints what it printed. Its body, its assertions and
the gdmutant runs it makes are the same; only when they happen changes. Everything a test starts is
still booked against that test (`launch_budget.LaunchCounter.booked_to`), so the live suite's
session-end check counts the same runs.

`Ahead.once` is the other half: work two tests share runs once a session, for whichever asks
first.

This module knows nothing about Godot, so its rules are tested in the normal gate, against fake
tests (`tests/test_live_ahead.py`).
"""

from __future__ import annotations

import builtins
import functools
import inspect
import os
import re
import threading
import warnings
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from types import ModuleType
from typing import Any

import pytest

# `evaluate_skip_marks` and `evaluate_xfail_marks` are how pytest itself decides a test's skip and
# xfail marks. Private, but this is the only way to ask the same question pytest asks.
from _pytest.skipping import evaluate_skip_marks, evaluate_xfail_marks
from launch_budget import LaunchCounter

#: Overrides the worker count; ``1`` runs every test at its own turn, one after another.
WORKERS_ENV = "GDMUTANT_LIVE_WORKERS"


def default_workers() -> int:
    """Two per core, so a core is not left idle while a Godot run waits on process start, on disk
    or on a timer a fixture awaits, and at most 8, past which runs mostly wait for each other."""
    raw = os.environ.get(WORKERS_ENV, "").strip()
    if raw:
        return max(1, int(raw))
    return min(2 * (os.cpu_count() or 4), 8)


class _Interrupt:
    """A plugin that notes a Ctrl-C, which pytest reports by this hook alone, before it tears the
    session's fixtures down."""

    seen = False

    def pytest_keyboard_interrupt(self) -> None:
        self.seen = True


class Ahead:
    """Tests that run ahead of their turn, and the work they share.

    `counter` books what each worker thread starts; its `current` names the test whose turn it is.
    `group` names the session-end check's group a test counts toward
    (`launch_budget.live_group`)."""

    def __init__(self, counter: LaunchCounter, group: Callable[[str], str]) -> None:
        self.counter = counter
        self.group = group
        self._local = threading.local()
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        #: The run each test was started as, by node id, until its turn takes it.
        self.started: dict[str, Future[None]] = {}
        #: What each test printed while it ran ahead, by node id.
        self._printed: dict[str, list[str]] = {}
        #: Work tests share, by key, and the group of the test that first asked for it.
        self._made: dict[tuple[Any, ...], Future[Any]] = {}
        self._made_by: dict[tuple[Any, ...], str] = {}

    def __call__[T: Callable[..., None]](self, test: T) -> T:
        """Mark `test` to run ahead of its turn. It may take only `tmp_path` and its parameters."""

        @functools.wraps(test)
        def at_its_turn(*args: Any, **kwargs: Any) -> None:
            nodeid = self.counter.current
            started = self.started.pop(nodeid, None)
            if started is None:  # not started ahead, so it runs now, at its turn
                test(*args, **kwargs)
                return
            try:
                started.result()  # re-raises what the run raised: a failure, or a skip
            finally:
                for text in self._printed.pop(nodeid, []):
                    builtins.print(text)

        at_its_turn.ahead = test  # type: ignore[attr-defined]
        return at_its_turn  # type: ignore[return-value]

    def say(self, *values: Any) -> None:
        """`print`, kept with the test that said it when that test is running ahead, and printed at
        its turn, so a failing test shows its own output rather than another test's."""
        printed = getattr(self._local, "printed", None)
        if printed is None:
            builtins.print(*values)
        else:
            printed.append(" ".join(str(value) for value in values))

    def once[T](self, key: tuple[Any, ...], make: Callable[[], T], grouped: bool = True) -> T:
        """What `make` returns, made once a session however many tests ask for `key`.

        The first test to ask makes it, and its runs are booked against that test; every other one
        waits for it, and gets the same error if `make` raised. Every test that shares a key must be
        in the same group of the session-end check, so the group's count does not depend on which
        one asked first; a test from another group fails here instead. Work that makes no gdmutant
        run, such as importing a project, is not `grouped`, and any test may share it."""
        asker = self.group(self.counter.test())
        with self._lock:
            made = self._made.get(key)
            mine = made is None
            if made is None:
                made = self._made[key] = Future()
                self._made_by[key] = asker
            first = self._made_by[key]
        assert not grouped or asker == first, (
            f"{key!r} is shared by tests in the {first!r} and {asker!r} groups, so either group's "
            "count of gdmutant runs would depend on which test asked first"
        )
        if mine:
            try:
                made.set_result(make())
            except BaseException as error:
                made.set_exception(error)
                raise
        return made.result()  # type: ignore[no-any-return]

    @contextmanager
    def running(
        self,
        session: pytest.Session,
        factory: pytest.TempPathFactory,
        module: ModuleType,
        slowest: Iterable[str] = (),
        workers: int | None = None,
    ) -> Iterator[None]:
        """For the length of the block, run `module`'s marked tests ahead: `slowest` first, then the
        rest in file order. Afterwards, unless the session was cut short (``-x``, a failure limit
        or Ctrl-C), fail if any test that was started never had its turn, naming each with what
        it raised. A session cut short cancels the tests still queued, and waits only for those
        already running.
        """
        self.reset()
        workers = default_workers() if workers is None else workers
        refusal = self._refusal(session.config, workers)
        if refusal:
            warnings.warn(f"the live tests run one at a time: {refusal}", stacklevel=2)
            yield
            return
        names = {name for name, value in vars(module).items() if hasattr(value, "ahead")}
        unknown = [name for name in slowest if name not in names]
        assert not unknown, (
            f"named slowest, but not a test of {module.__name__} that runs ahead: {unknown}"
        )
        interrupt = _Interrupt()
        session.config.pluginmanager.register(interrupt)
        pool = ThreadPoolExecutor(workers, thread_name_prefix="live-ahead")
        stopped = True  # unless the block ends normally: a part-way `_start` included
        try:
            self._start(session.items, factory, pool, module, tuple(slowest))
            yield
            # pytest sets neither flag on Ctrl-C, so `_Interrupt` is what says the session stopped.
            stopped = bool(interrupt.seen or session.shouldfail or session.shouldstop)
        finally:
            session.config.pluginmanager.unregister(interrupt)
            # A stopped session cancels the queue but still waits for the tests already running, so
            # nothing after this block (releasing their folders, reading the counts) races them.
            pool.shutdown(wait=True, cancel_futures=stopped)
        if not stopped:
            self.check_claimed()

    def check_claimed(self) -> None:
        """Fail naming every test that ran ahead and never had its turn, with what it raised."""
        left = []
        for nodeid, started in sorted(self.started.items()):
            error = started.exception()
            left.append(f"  {nodeid}: {'passed' if error is None else repr(error)}")
        self.started.clear()
        if left:
            pytest.fail(
                "these tests ran ahead but never had their turn, so what they found was never "
                "reported:\n" + "\n".join(left),
                pytrace=False,
            )

    @staticmethod
    def _refusal(config: pytest.Config, workers: int) -> str:
        if workers <= 1:
            return f"{WORKERS_ENV}={workers}"
        if hasattr(config, "workerinput"):
            return "this is a pytest-xdist worker, whose tests are split across processes already"
        if config.getoption("setuponly", False) or config.getoption("setupplan", False):
            return "--setup-only and --setup-plan run no test bodies"
        return ""

    def _start(
        self,
        items: list[pytest.Item],
        factory: pytest.TempPathFactory,
        pool: ThreadPoolExecutor,
        module: ModuleType,
        slowest: tuple[str, ...],
    ) -> None:
        rank = {name: place for place, name in enumerate(slowest)}

        def place(item: pytest.Item) -> int:
            return rank.get(getattr(item, "originalname", ""), len(rank))

        for item in sorted(items, key=place):  # a stable sort: the rest keep file order
            test = getattr(getattr(item, "function", None), "ahead", None)
            if test is None or getattr(item, "module", None) is not module:
                continue
            if evaluate_skip_marks(item) is not None:
                continue  # pytest skips it at its turn, so it must not run here first
            xfail = evaluate_xfail_marks(item)
            if xfail is not None and not xfail.run:
                continue
            callspec = getattr(item, "callspec", None)
            kwargs = dict(callspec.params) if callspec else {}
            wanted = set(inspect.signature(test).parameters) - set(kwargs)
            assert wanted <= {"tmp_path"}, f"{item.nodeid} cannot run ahead: it asks for {wanted}"
            if wanted:
                kwargs["tmp_path"] = factory.mktemp(re.sub(r"\W+", "_", item.name)[:40])
            self._printed[item.nodeid] = []
            self.started[item.nodeid] = pool.submit(self._booked, item.nodeid, test, kwargs)

    def _booked(self, nodeid: str, test: Callable[..., None], kwargs: dict[str, Any]) -> None:
        self._local.printed = self._printed[nodeid]
        try:
            with self.counter.booked_to(nodeid):
                test(**kwargs)
        finally:
            self._local.printed = None
