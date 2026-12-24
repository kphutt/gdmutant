"""Ending a run the clean way when the system asks it to stop."""

from __future__ import annotations

import contextlib
import signal
import sys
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
    """Make each of `_STOP_SIGNALS` raise `KeyboardInterrupt`, as Ctrl-C does, so the source file is
    restored and every running command is stopped. Yields a list that holds the signal once one has
    arrived.

    Only the first one raises, Ctrl-C included. `timeout` sends SIGTERM twice, and a held key sends
    Ctrl-C many times, and none of them may cut the restore short. So a second Ctrl-C does not
    hurry a clean-up. The next one counts if Python drops the first, as it does for one that lands
    in a `__del__`. A signal the caller already handles or ignores (`nohup`) is left alone.
    """
    arrived: list[signal.Signals] = []

    def stop(number: int, _frame: FrameType | None) -> None:
        if not arrived:
            arrived.append(signal.Signals(number))
            raise KeyboardInterrupt

    usual_hook = sys.unraisablehook

    def dropped(unraisable: sys.UnraisableHookArgs) -> None:
        usual_hook(unraisable)
        if unraisable.exc_type is KeyboardInterrupt:  # last: Python drops one raised in here too
            arrived.clear()

    defaults = {signal.SIGINT: signal.default_int_handler}
    defaults |= dict.fromkeys(_STOP_SIGNALS, signal.SIG_DFL)
    taken = {}
    if threading.current_thread() is threading.main_thread():  # Python allows it nowhere else
        taken = {s: usual for s, usual in defaults.items() if signal.getsignal(s) is usual}
    for each in taken:
        signal.signal(each, stop)
    sys.unraisablehook = dropped
    try:
        yield arrived
    finally:
        sys.unraisablehook = usual_hook
        for each, usual in taken.items():
            signal.signal(each, usual)
