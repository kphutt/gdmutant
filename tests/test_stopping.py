"""A stop signal ends a run the clean way: the source restored, one line printed, 128 + signal."""

import signal
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from gdmutant import cli
from gdmutant.engine import loop, stopping
from gdmutant.engine.runner import SuiteResult

SOURCE = b"extends Node\r\n\r\nfunc f(a, b):\r\n\treturn a > b and b > 0\r\n"

USUAL = {signal.SIGINT: signal.default_int_handler} | dict.fromkeys(
    stopping._STOP_SIGNALS, signal.SIG_DFL
)


@pytest.fixture(autouse=True)
def _default_handlers() -> Iterator[None]:
    """Each test starts from Python's own handlers, even in a job a shell started in the
    background, which ignores Ctrl-C. The ones it found come back afterwards."""
    before = {each: signal.getsignal(each) for each in USUAL}
    for each, handler in USUAL.items():
        signal.signal(each, handler)
    yield
    for each, handler in before.items():
        signal.signal(each, handler)


def test_every_stop_signal_the_system_has_is_handled() -> None:
    expected = ["SIGTERM", "SIGBREAK"] if sys.platform == "win32" else ["SIGTERM", "SIGHUP"]
    assert [signal.Signals(each).name for each in stopping._STOP_SIGNALS] == expected


@dataclass
class StoppedMidSuite:
    """Passes the baseline, then receives `number` while the first mutant's suite runs."""

    number: signal.Signals
    calls: list[bytes] = field(default_factory=list)

    def run(self, project_dir: str, timeout: float | None = None) -> SuiteResult:
        self.calls.append((Path(project_dir) / "f.gd").read_bytes())
        if len(self.calls) == 2:
            signal.raise_signal(self.number)
        return SuiteResult(tests=3, failures=0, errors=0)


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: object, *more: str) -> int:
    path = tmp_path / "f.gd"
    path.write_bytes(SOURCE)
    monkeypatch.setattr(cli, "_CONFIG_FILENAME", str(tmp_path / "none.toml"))
    monkeypatch.setattr(cli, "CommandRunner", lambda **kwargs: runner)
    flags = ["--project", str(tmp_path), "--runner", "command", "--command", "x", *more]
    return cli.main(["run", str(path), *flags])


@pytest.mark.parametrize("jobs", ["1", "2"])
@pytest.mark.parametrize("number", USUAL)
def test_a_stop_signal_leaves_the_source_as_it_was(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    jobs: str,
    number: signal.Signals,
) -> None:
    runner = StoppedMidSuite(number)
    assert _run(tmp_path, monkeypatch, runner, "--jobs", jobs) == 128 + number
    assert runner.calls[1] != SOURCE  # a mutant was on disk when the signal came
    assert (tmp_path / "f.gd").read_bytes() == SOURCE
    out, err = capsys.readouterr()
    assert err.endswith(f"error: stopped by {signal.Signals(number).name} before it finished\n")
    assert "Traceback" not in out + err


@pytest.mark.parametrize("times", [1, 3])
def test_an_interrupt_inside_the_restore_still_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, times: int
) -> None:
    write, writes = loop._write_source, []

    def interrupted(target: Path, body: str, eol: str) -> None:
        writes.append(body)
        if 2 <= len(writes) < 2 + times:  # the first mutant's restore, and each new try
            raise KeyboardInterrupt
        write(target, body, eol)

    monkeypatch.setattr(loop, "_write_source", interrupted)
    runner = StoppedMidSuite(signal.SIGINT, [b"", b""])  # past the call that raises a signal
    assert _run(tmp_path, monkeypatch, runner) == 128 + signal.SIGINT
    assert len(writes) == 2 + times
    assert (tmp_path / "f.gd").read_bytes() == SOURCE


@pytest.mark.parametrize("gone", [OSError, ValueError])
def test_a_closed_terminal_does_not_change_the_exit_code(
    monkeypatch: pytest.MonkeyPatch, gone: type[Exception]
) -> None:
    class ClosedTerminal:
        def write(self, text: str) -> int:
            raise gone

    def stopped(argv: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_main", stopped)
    monkeypatch.setattr(cli.sys, "stderr", ClosedTerminal())
    assert cli.main([]) == 128 + signal.SIGINT


@pytest.mark.parametrize("number", USUAL)
def test_only_the_first_signal_interrupts(number: signal.Signals) -> None:
    with stopping.stop_like_ctrl_c() as arrived:
        assert arrived == []
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(number)
        signal.raise_signal(number)
        assert arrived == [number]
    assert signal.getsignal(number) is USUAL[number]


@pytest.mark.parametrize("number", USUAL)
def test_a_signal_the_caller_already_ignores_stays_ignored(number: signal.Signals) -> None:
    signal.signal(number, signal.SIG_IGN)  # as `nohup` does for SIGHUP
    with stopping.stop_like_ctrl_c() as arrived:
        signal.raise_signal(number)
        assert arrived == []
    assert signal.getsignal(number) is signal.SIG_IGN


def test_off_the_main_thread_no_handler_is_set() -> None:
    seen: list[object] = []

    def enter() -> None:
        with stopping.stop_like_ctrl_c() as arrived:
            seen.extend([arrived, *(signal.getsignal(each) for each in USUAL)])

    thread = threading.Thread(target=enter)
    thread.start()
    thread.join()
    assert seen == [[], *USUAL.values()]
