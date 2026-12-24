"""Ending a run the clean way when the system asks it to stop."""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Iterator
from types import FrameType

#: Signals that ask a program to end, and by default end Python without running one `finally`: a
#: time limit or a stopped container, a closed terminal, and Ctrl-Break on Windows.
_STOP_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, name)
)


@contextlib.contextmanager
def stop_like_ctrl_c() -> Iterator[list[signal.Signals]]:
    """Make each of `_STOP_SIGNALS` raise `KeyboardInterrupt`, so the source file is restored and
    every running command is stopped. Yields a list that holds the signal once one has arrived.

    Only the first one raises. `timeout` sends SIGTERM twice, and the second must not cut the
    restore short. A signal the caller already handles or ignores (`nohup`) is left alone.
    """
    arrived: list[signal.Signals] = []

    def stop(number: int, _frame: FrameType | None) -> None:
        if not arrived:
            arrived.append(signal.Signals(number))
            raise KeyboardInterrupt

    taken = []
    if threading.current_thread() is threading.main_thread():  # Python allows it nowhere else
        taken = [s for s in _STOP_SIGNALS if signal.getsignal(s) is signal.SIG_DFL]
    for each in taken:
        signal.signal(each, stop)
    try:
        yield arrived
    finally:
        for each in taken:
            signal.signal(each, signal.SIG_DFL)
