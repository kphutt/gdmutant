"""Tests for the bounded capture of a test run's output (`engine.runner.run_bounded`).

Most drive it through `CommandRunner`, which adds the least between a command and its result."""

import contextlib
import inspect
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import bounded_output, peak_traced_bytes

import gdmutant.engine.runner as runner_mod
from gdmutant.adapters.gdscript.runner import GdUnit4Runner, GutRunner
from gdmutant.engine import process_tree
from gdmutant.engine.loop import Baseline
from gdmutant.engine.runner import (
    CommandRunner,
    SuiteOverMemory,
    SuiteTimeout,
    script_error_excerpt,
)


def _runs(script: str) -> list[str]:
    return [sys.executable, "-c", script]


#: The most traced memory a flood test lets a run reach. Holding a bounded tail peaks far below it
#: (about 0.6 MiB), however big the flood. It is no bigger than that needs, because the short-line
#: flood below prints the bound on each stream, and each MiB of short lines read under tracemalloc
#: costs time.
_PEAK_BOUND = 2 * 1024 * 1024

#: How much the two script-error flood tests print. They stay fast at this size: one has 1 MiB
#: lines, and the other's lines are not split once its excerpt is complete.
_FLOOD_MB = 64


def test_command_runner_holds_a_bounded_tail_of_a_flooded_output(tmp_path: Path) -> None:
    # Its time is the flood being read, not a wait: the flood is the subject, sized by the pins.
    # A flooded output costs a fixed amount of memory, and the verdict and the end of the output
    # survive. Each stream prints the whole bound in short lines, so a run that held all of it
    # would peak at about four times the bound. Short lines are slow to read, so the flood is no
    # bigger than that.
    lines = _PEAK_BOUND // len(b"stdout flood line\n")
    script = (
        "import sys\n"
        f"sys.stdout.buffer.write(b'stdout flood line\\n' * {lines})\n"
        f"sys.stderr.buffer.write(b'stderr flood line\\n' * {lines})\n"
        "sys.stderr.write('the real reason\\n')\n"
        "sys.exit(1)\n"
    )
    runner = CommandRunner(_runs(script))
    result, peak = peak_traced_bytes(lambda: runner.run(str(tmp_path)))
    assert (result.failures, result.errors) == (1, 0)
    assert result.detail.endswith("stderr flood line\nthe real reason")
    assert len(result.detail) == 2000
    assert peak < _PEAK_BOUND, f"peak {peak} bytes for {2 * _PEAK_BOUND} bytes of output"


def test_command_runner_still_finds_a_script_error_after_a_flood(tmp_path: Path) -> None:
    # The marker can come after the flood, and the excerpt is still the marker line and the three
    # after it, exactly as `script_error_excerpt` gives it for the whole output.
    script = (
        "import sys\n"
        f"for _ in range({_FLOOD_MB}):\n"
        "    sys.stdout.buffer.write(b'x' * 1048576 + b'\\n')\n"
        "print('SCRIPT ERROR: Nonexistent function')\n"
        "print('   at: f (res://a.gd:3)')\n"
        "print('one')\n"
        "print('two')\n"
        "print('three')\n"
    )
    runner = CommandRunner(_runs(script))
    result, peak = peak_traced_bytes(lambda: runner.run(str(tmp_path)))
    assert (result.failures, result.errors) == (0, 1)
    assert (
        result.runtime_error
        == "SCRIPT ERROR: Nonexistent function\n   at: f (res://a.gd:3)\none\ntwo"
    )
    assert peak < _PEAK_BOUND, f"peak {peak} bytes for {_FLOOD_MB} MB of output"


def test_command_runner_keeps_the_first_script_error_through_a_runaway_error_loop(
    tmp_path: Path,
) -> None:
    # An error loop printing SCRIPT ERROR until the timeout: the excerpt is the first one, and the
    # detail still shows how the run ended.
    script = (
        "import sys\n"
        "sys.stdout.buffer.write(b'SCRIPT ERROR: first\\n   at: a.gd:1\\none\\ntwo\\n')\n"
        f"for _ in range({_FLOOD_MB}):\n"
        "    sys.stdout.buffer.write(b'SCRIPT ERROR: again\\n' * 52429)\n"
        "sys.stdout.buffer.write(b'the end')\n"
    )
    runner = CommandRunner(_runs(script))
    result, peak = peak_traced_bytes(lambda: runner.run(str(tmp_path)))
    assert (result.failures, result.errors) == (0, 1)
    assert result.runtime_error == "SCRIPT ERROR: first\n   at: a.gd:1\none\ntwo"
    assert result.detail.endswith("SCRIPT ERROR: again\nthe end")
    assert peak < _PEAK_BOUND, f"peak {peak} bytes for {_FLOOD_MB} MB of output"


def test_command_runner_script_error_detail_shows_the_last_2000_characters(tmp_path: Path) -> None:
    script = "import sys; sys.stdout.write('SCRIPT ERROR: x\\n' + 'y' * 5000 + 'end')"
    detail = CommandRunner(_runs(script)).run(str(tmp_path)).detail
    assert detail.split("Output:\n", 1)[1] == "y" * 1997 + "end"


def test_command_runner_detail_falls_back_to_stdout_when_stderr_is_silent(tmp_path: Path) -> None:
    script = "import sys; print('only on stdout'); sys.exit(1)"
    assert CommandRunner(_runs(script)).run(str(tmp_path)).detail == "only on stdout"


def test_command_runner_keeps_a_character_cut_off_by_the_end_of_the_stream(
    tmp_path: Path,
) -> None:
    # The first two bytes of a three-byte UTF-8 character, and then the stream ends. The decoder
    # holds them back waiting for the third, so they must still be flushed, as a replacement
    # character, when the stream closes: dropped, a loss in the output would leave no trace.
    script = "import sys; sys.stdout.buffer.write(b'abc\\xe2\\x82'); sys.exit(1)"
    assert CommandRunner(_runs(script)).run(str(tmp_path)).detail == "abc�"


def test_command_runner_waits_for_its_readers_within_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The child can exit before its output is read to the end. That is not a timeout: the runner
    # waits for its readers, for whatever is left of the budget, and keeps what they read.
    drain = runner_mod._StreamTail.drain

    def slow_drain(self: runner_mod._StreamTail, pipe: object) -> None:
        time.sleep(0.5)
        drain(self, pipe)  # type: ignore[arg-type]

    monkeypatch.setattr(runner_mod._StreamTail, "drain", slow_drain)
    result = CommandRunner(_runs("import sys; print('late'); sys.exit(1)"), timeout=10).run(
        str(tmp_path)
    )
    assert result.detail == "late"


def test_command_runner_refuses_a_run_whose_output_could_not_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stream lost part way could have held the SCRIPT ERROR that decides the verdict, so the run
    # raises (the engine tallies `error`) rather than being scored off what was read.
    def boom(self: object, text: str) -> None:
        raise OSError("pipe broke")

    monkeypatch.setattr(runner_mod._StreamTail, "_feed", boom)
    with pytest.raises(RuntimeError, match=r"^could not read the command's output: pipe broke$"):
        CommandRunner(_runs("print('x')")).run(str(tmp_path))


@pytest.mark.parametrize("offset", range(-12, 2))
def test_command_runner_finds_a_marker_cut_by_a_long_line_piece(
    tmp_path: Path, offset: int
) -> None:
    # A line longer than the runner keeps is looked at in pieces; a marker straddling a cut must
    # still be found, wherever the cut falls in it.
    start = runner_mod._LINE_CHARS + offset
    script = f"import sys; sys.stdout.write('x' * {start} + 'SCRIPT ERROR' + 'y' * 9000)"
    result = CommandRunner(_runs(script)).run(str(tmp_path))
    assert result.errors == 1


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("a\nSCRIPT ERROR: x\n", "e1\ne2\ne3\n"),
        ("a\nSCRIPT ERROR: x", "e1\ne2\ne3\n"),
        ("SCRIPT ERROR: x\r", "e1\ne2\n"),
        ("SCRIPT ERROR: x\r\n", "e1\ne2\n"),
        ("SCRIPT ERROR: x\r\n\r\nlast\n", ""),
        ("plain\n", "w\nSCRIPT ERROR: y\r\nz\n"),
        ("", "SCRIPT ERROR: only\n\n\nafter\nmore\n"),
        # A newline straight after a break only `splitlines` knows ends an empty line of its own.
        ("SCRIPT ERROR: boom\x0b\n   at: res://a.gd:1\none\n", ""),
        ("SCRIPT ERROR: boom\n\x0c\n   at: res://a.gd:1\n", ""),
        ("", "SCRIPT ERROR: boom\u2028\n\u2029\n   at: res://a.gd:1\n"),
    ],
)
def test_command_runner_excerpt_matches_the_whole_output_one(
    tmp_path: Path, stdout: str, stderr: str
) -> None:
    # The excerpt rebuilt from both tails must equal `script_error_excerpt` of the joined output,
    # with newlines translated, including where stdout's excerpt carries on into stderr.
    script = (
        "import sys\n"
        f"sys.stdout.buffer.write({stdout.encode()!r})\n"
        f"sys.stderr.buffer.write({stderr.encode()!r})\n"
    )
    result = CommandRunner(_runs(script)).run(str(tmp_path))
    out, err = (s.replace("\r\n", "\n").replace("\r", "\n") for s in (stdout, stderr))
    assert result.runtime_error == script_error_excerpt(f"{out}\n{err}")


def test_command_runner_trailing_whitespace_does_not_push_out_the_detail(tmp_path: Path) -> None:
    script = "import sys; sys.stderr.write('X' * 3000 + ' ' * 3500); sys.exit(1)"
    assert CommandRunner(_runs(script)).run(str(tmp_path)).detail == "X" * 2000


@pytest.mark.parametrize("brk", ["\\n", "\\x0b"])
def test_command_runner_keeps_the_at_line_after_a_long_script_error_line(
    tmp_path: Path, brk: str
) -> None:
    # The long line arrives over several reads, so it is taken in pieces; they count as one line.
    # "\x0b" is a line break to `splitlines` only, so it ends the line inside its last piece.
    script = (
        "import sys, time\n"
        "sys.stdout.write('SCRIPT ERROR: ' + 'x' * 20000)\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.3)\n"
        f"sys.stdout.write('{brk}   at: res://player.gd:42\\n')\n"
    )
    result = CommandRunner(_runs(script)).run(str(tmp_path))
    assert result.runtime_error is not None
    assert result.runtime_error.splitlines()[1:] == ["   at: res://player.gd:42"]


def test_command_runner_finds_a_marker_late_in_a_long_line(tmp_path: Path) -> None:
    script = (
        "import sys, time\n"
        "sys.stdout.write('x' * 20000)\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.3)\n"
        "sys.stdout.write('SCRIPT ERROR: late\\n   at: res://a.gd:1\\n')\n"
    )
    result = CommandRunner(_runs(script)).run(str(tmp_path))
    assert result.runtime_error is not None
    assert result.runtime_error.endswith("SCRIPT ERROR: late\n   at: res://a.gd:1")


def test_command_runner_translates_windows_line_endings(tmp_path: Path) -> None:
    # Also a "\r\n" split across two reads, which must not turn into two line breaks.
    script = (
        "import sys, time\n"
        "sys.stderr.buffer.write(b'a\\r\\nb\\rc\\r')\n"
        "sys.stderr.flush()\n"
        "time.sleep(0.3)\n"
        "sys.stderr.buffer.write(b'\\nd')\n"
        "sys.exit(1)\n"
    )
    assert CommandRunner(_runs(script)).run(str(tmp_path)).detail == "a\nb\nc\nd"


def test_command_runner_kills_the_command_when_a_reader_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def recording_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        started.append(popen(*args, **kwargs))
        return started[-1]

    class SecondFails(threading.Thread):
        count = 0

        def start(self) -> None:
            SecondFails.count += 1
            if SecondFails.count == 2:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(runner_mod.subprocess, "Popen", recording_popen)
    monkeypatch.setattr(
        runner_mod, "threading", SimpleNamespace(Thread=SecondFails, Event=threading.Event)
    )
    began = time.monotonic()
    with pytest.raises(RuntimeError, match="can't start new thread"):
        CommandRunner(_runs("import time; time.sleep(30)")).run(str(tmp_path))
    assert started[0].poll() is not None
    assert time.monotonic() - began < 15  # killed, not waited out


def test_command_runner_detail_prefers_stderr_even_when_it_is_only_whitespace(
    tmp_path: Path,
) -> None:
    # Stderr is preferred whenever it said anything at all.
    script = "import sys; print('on stdout'); sys.stderr.write('  \\n'); sys.exit(1)"
    assert CommandRunner(_runs(script)).run(str(tmp_path)).detail == ""


@pytest.mark.parametrize(
    ("parts", "found"),
    [
        (["x" * 10 + "No test ca", "ses found", "y" * 100], {"No test cases found"}),
        (["No test", " cases", " found"], {"No test cases found"}),
        (["No test cases foun", "d"], {"No test cases found"}),
        (["No test cases", "\nfound"], set()),
        (["a!", "b"], {"!"}),
        # After the SCRIPT ERROR excerpt is complete `_feed` stops splitting lines; it must not
        # stop watching.
        (["SCRIPT ERROR: x\n1\n2\n3\n", "No test cases found"], {"No test cases found"}),
    ],
)
def test_a_watched_string_is_found_even_when_reads_cut_it(
    parts: list[str], found: set[str]
) -> None:
    tail = runner_mod._StreamTail(["No test cases found", "!"])
    for part in parts:
        tail._feed(part)
    assert tail.found == found


def test_asking_about_an_unwatched_string_is_refused() -> None:
    # It would always answer no, which is a check that passes without checking anything.
    output = bounded_output(0, "No test cases found")
    with pytest.raises(ValueError, match="'No test cases found' was not watched"):
        output.saw("No test cases found")


def test_bounded_output_of_text_reads_as_a_real_run_would() -> None:
    assert bounded_output(1).detail() == ""
    assert bounded_output(1, "a\r\nb\rc").detail() == "a\nb\nc"
    assert bounded_output(1, "out", "a\r\nb\rc").detail() == "a\nb\nc"


def test_command_runner_a_child_holding_its_output_open_times_out(tmp_path: Path) -> None:
    # The command exits at once, but a grandchild it started keeps the pipes open past the
    # budget: that is a timeout.
    script = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'])\n"
    )
    with pytest.raises(SuiteTimeout):
        CommandRunner(_runs(script), timeout=0.5).run(str(tmp_path))


# Every character `str.splitlines` breaks a line on, bar "\n" (the stream is cut on that) and "\r"
# (the decoder turns it into "\n" before `_StreamTail` sees any text, so it cannot get there).
_SPLITLINES_BREAKS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def _stream_tail(whole: str, cuts: tuple[int, ...]) -> runner_mod._StreamTail:
    """A `_StreamTail` after `whole` is fed in, cut into reads at `cuts`."""
    tail = runner_mod._StreamTail()
    start = 0
    for end in (*cuts, len(whole)):
        tail._feed(whole[start:end])
        start = end
    return tail


def _long_line_cases(brk: str) -> list[tuple[str, str]]:
    """Long lines with breaks around the places where they are cut into pieces."""
    size = runner_mod._LINE_CHARS
    cases = [(f"break at {n}", "y" * n + brk + "q" * 5000) for n in range(size - 30, size + 5)]
    # Two breaks in one overlap: the text between them is a line of its own, counted once.
    cases += [
        (f"two breaks at {n}", "y" * n + brk + "w" + brk + "q" * 5000)
        for n in range(size - 16, size + 2)
    ]
    # A marker that starts in the overlap, after a break in it, must still be found.
    cases += [
        (f"marker after break at {n}", "y" * n + brk + "SCRIPT ERROR" + "y" * 6000)
        for n in range(size - 22, size - 8)
    ]
    # A marker and a break both at the edge of the overlap, so the marker is in two pieces or the
    # break moves where the next piece starts. Either way each line must be counted once.
    marker = runner_mod._SCRIPT_ERROR_MARKER
    edge = size - runner_mod._LINE_OVERLAP
    for at_marker in range(edge - 3, edge + 3):
        for at_break in range(edge - 4, edge + 4):
            if at_break + 1 <= at_marker or at_break >= at_marker + len(marker):
                line = ["y"] * (size + 200)
                line[at_marker : at_marker + len(marker)] = marker
                line[at_break] = brk
                cases.append((f"marker at {at_marker}, break at {at_break}", "".join(line)))
    cases.append(("all breaks", brk * 9000))
    return cases


@pytest.mark.parametrize("brk", _SPLITLINES_BREAKS)
def test_stream_tail_excerpt_is_the_same_however_the_output_is_read(brk: str) -> None:
    """A line break `splitlines` knows, anywhere near where a long line is cut into pieces, must not
    change which lines the excerpt holds, wherever the reads happen to end. The cut keeps an
    overlap so a split marker is found, and a break inside it used to be counted twice."""
    size = runner_mod._LINE_CHARS
    at = "   at: res://a.gd:1"
    for name, long_line in _long_line_cases(brk):
        whole = long_line + "\n" + at + "\nB\nC\n"
        if "SCRIPT ERROR" not in long_line:
            whole = "SCRIPT ERROR: boom\n" + whole
        lines = whole.splitlines()
        first = next(i for i, line in enumerate(lines) if "SCRIPT ERROR" in line)
        wanted = lines[first : first + 4]
        for cuts in (
            (),
            (len(whole) // 2,),
            (size - 1, size, size + 1),
            tuple(range(1, len(whole), 997)),
        ):
            tail = _stream_tail(whole, cuts)
            excerpt = tail.excerpt
            where = f"{name}, break {brk!r}, cuts {cuts[:3]}"
            assert excerpt is not None, where  # the marker must be found
            # Same lines as the whole output. A long one may be kept cut short, never changed.
            assert len(excerpt) == len(wanted), where
            for number, (kept, line_of_whole) in enumerate(zip(excerpt, wanted, strict=True)):
                # The marker line may start in the overlap, so it can lose the start of its line.
                assert (kept in line_of_whole) if number == 0 else line_of_whole.startswith(kept), (
                    where
                )
            # The first lines are kept too, and count the same breaks.
            assert len(tail.head) == len(lines[:3]), where
            for kept, line_of_whole in zip(tail.head, lines[:3], strict=True):
                assert line_of_whole.startswith(kept), where


@pytest.mark.parametrize("brk", [None, *_SPLITLINES_BREAKS])
def test_stream_tail_marker_line_starts_where_the_overlap_does(brk: str | None) -> None:
    """A marker found after the first cut of a long line is kept from the start of the overlap (the
    last `_LINE_OVERLAP` characters of the piece before it), or from just after the last line
    break in them. So the overlap's width shows in the kept line: a wider or narrower one fails."""
    size = runner_mod._LINE_CHARS
    marker = runner_mod._SCRIPT_ERROR_MARKER
    overlap_start = size - runner_mod._LINE_OVERLAP
    for pos in range(overlap_start - 3, size + 3):
        line = "a" * pos + (brk or "a") + "a" * (size + 50 - pos - 1) + marker + " boom"
        starts_at = pos + 1 if brk and pos >= overlap_start else overlap_start
        for cuts in ((len(line),), (500, size - 1, size + 1, len(line))):
            excerpt = _stream_tail(line + "\n", cuts).excerpt
            where = f"break {brk!r} at {pos}, cuts {cuts}"
            assert excerpt == [line[starts_at:]], where


def test_a_line_with_no_end_is_cut_down_to_one_piece_and_never_spins() -> None:
    # Each cut of a long line must leave less of it to cut. One that kept the whole piece spun the
    # reader thread on that line for good, and every test that read a long line hung into the self
    # sweep's hang guard as a timeout (GM-51). One character past a piece takes exactly one cut, so
    # a second piece taken is the spin, stopped at once here as a failure. No thread and no wait:
    # this stays the quickest test of `_feed`, so mutmut runs it before the long-line tests.
    tail = runner_mod._StreamTail()
    pieces: list[str] = []

    def take(line: str, continued: bool, terminated: bool = False) -> None:
        pieces.append(line)
        if len(pieces) > 1:
            raise AssertionError(f"cut one long line into {len(pieces)} pieces and still going")

    tail._take = take  # type: ignore[method-assign]
    tail._feed("x" * (runner_mod._LINE_CHARS + 1))
    assert pieces == ["x" * runner_mod._LINE_CHARS]
    assert len(tail._line) <= runner_mod._LINE_CHARS


# --- a timeout stops everything the command started -------------------------------------------


@pytest.mark.parametrize(
    ("script", "timeout"), [("pass", 30.0), ("import time; time.sleep(15)", 0.3)]
)
def test_the_process_tree_is_released_however_the_command_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, script: str, timeout: float
) -> None:
    closed: list[bool] = []
    monkeypatch.setattr(process_tree.ProcessTree, "close", lambda tree: closed.append(True))
    begun = time.monotonic()
    with contextlib.suppress(subprocess.TimeoutExpired):
        runner_mod.run_bounded(_runs(script), str(tmp_path), timeout)
    assert closed == [True]
    # Stopped at its timeout, not waited out: a command that ran its whole 15 s would pass the
    # check above too, slowly (see docs/decisions/0023-a-per-test-hang-guard-for-the-self-sweep.md).
    # 15 s rather than a minute, so a wait with no timeout fails here as a kill instead of running
    # into the self sweep's hang guard as a timeout (GM-51).
    assert time.monotonic() - begun < 10


@pytest.mark.skipif(sys.platform != "win32", reason="a Job Object exists only on Windows")
def test_on_windows_a_child_left_behind_by_a_finished_command_is_stopped(tmp_path: Path) -> None:
    # The child holds no pipe, so the command finishes normally, and closing its job ends the child.
    beats = tmp_path / "beats"
    pid_file = tmp_path / "pid"
    beat = (
        "import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "while True:\n"
        f"    open({str(beats)!r}, 'a').write('.')\n"
        "    time.sleep(0.05)\n"
    )
    script = (
        "import os, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {beat!r}], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"while not os.path.exists({str(beats)!r}):\n"
        "    time.sleep(0.05)\n"
    )
    try:
        assert runner_mod.run_bounded(_runs(script), str(tmp_path), 30.0).returncode == 0
        time.sleep(0.3)
        before = beats.stat().st_size
        time.sleep(0.3)  # six beats: a child still running would have written
        assert beats.stat().st_size == before, "the command's child is still running"
    finally:
        _stop_if_still_beating(beats, pid_file)


@pytest.mark.parametrize("parent", ["waits", "exits"])
def test_a_timed_out_commands_children_are_stopped_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, parent: str
) -> None:
    # The grandchild appends to `beats` until something stops it, and holds the pipes, so a parent
    # that exits still times out. Real processes: a Job Object on Windows, killpg elsewhere.
    # The 1 s timeout is the test's subject, a real wait. Its clock starts only once the child has
    # written its first beat and said so on the pipes it holds: two Python starts on a busy runner
    # can take longer than the timeout, which then stopped the child before it ever beat (GM-90).
    beats = tmp_path / "beats"
    pid_file = tmp_path / "pid"
    beat = (
        "import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"open({str(beats)!r}, 'a').write('.')\n"
        # Said once: a child still printing after its pipes close would die of it, and pass.
        "print('beating', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
        f"    open({str(beats)!r}, 'a').write('.')\n"
    )
    script = (
        "import os, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {beat!r}])\n"
        f"while not os.path.exists({str(beats)!r}):\n"  # exit only once the child is beating
        "    time.sleep(0.05)\n"
    ) + ("time.sleep(60)\n" if parent == "waits" else "")
    beating = threading.Event()
    held = _start_the_clock_at(beating, _runs(script), monkeypatch)
    begun = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            runner_mod.run_bounded(
                _runs(script),
                str(tmp_path),
                1,
                lines=lambda: lambda line, _: line == "beating" and beating.set(),
            )
        # Stopped at its timeout: a parent that sleeps its minute out still raises the timeout
        # above, because its child holds the pipes, so only the clock tells the two apart.
        assert time.monotonic() - begun < 30, "the command was waited out, not stopped"
        # Without the hold the old race is back, so a missed match fails here, by name.
        assert held, "the start clock never held this test's command"
        assert beats.exists(), "the command's child never started"
        time.sleep(0.3)
        before = beats.stat().st_size
        time.sleep(0.3)  # six beats: a child still running would have written
        assert beats.stat().st_size == before, "the command's child is still running"
    finally:
        _stop_if_still_beating(beats, pid_file)


def _start_the_clock_at(
    beating: threading.Event, own: list[str], monkeypatch: pytest.MonkeyPatch
) -> list[bool]:
    """Make the timed wait of `own`, and of no other command, start only once `beating` is set.
    Other threads may run commands meanwhile (the live tests' workers), and keep their own waits.
    The list returned gets an entry each time a timed wait of `own` is held."""
    start = process_tree.start
    held: list[bool] = []

    def start_the_clock_at_the_first_beat(command: list[str], cwd: str) -> process_tree.ProcessTree:
        tree = start(command, cwd)
        if command != own:  # another thread's run: leave its wait alone
            return tree
        timed_wait = tree.process.wait

        def wait(timeout: float | None = None) -> int:
            if timeout is not None:  # the run's timed wait, not the one after its kill
                assert beating.wait(20), "the command's child never started"
                held.append(True)
            return timed_wait(timeout)

        monkeypatch.setattr(tree.process, "wait", wait)
        return tree

    monkeypatch.setattr(process_tree, "start", start_the_clock_at_the_first_beat)
    return held


def test_the_first_beat_clock_holds_only_its_own_commands_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No process starts: a stand-in `start` hands back trees whose `wait` can be told apart.
    def original_wait(timeout: float | None = None) -> int:
        return 0

    monkeypatch.setattr(
        process_tree,
        "start",
        lambda command, cwd: SimpleNamespace(process=SimpleNamespace(wait=original_wait)),
    )
    own = _runs("print('own')")
    _start_the_clock_at(threading.Event(), own, monkeypatch)
    other = process_tree.start(_runs("print('other')"), ".")
    assert other.process.wait is original_wait
    assert process_tree.start(list(own), ".").process.wait is not original_wait


def _stop_if_still_beating(beats: Path, pid_file: Path) -> None:
    """Stop a test's grandchild only if it is still writing, so a reused process ID is never hit."""
    if not beats.exists():
        return
    size = beats.stat().st_size
    time.sleep(0.2)
    if beats.stat().st_size != size:
        with contextlib.suppress(OSError, ValueError):  # ValueError: a half-written ID
            os.kill(int(pid_file.read_text()), signal.SIGTERM)


def test_stopping_the_running_commands_reaches_one_another_thread_waits_on(
    tmp_path: Path,
) -> None:
    # Under --jobs the commands run on worker threads, and only the main thread gets Ctrl-C.
    done: list[runner_mod.BoundedOutput] = []
    waiting = threading.Thread(
        target=lambda: done.append(
            runner_mod.run_bounded(_runs("import time; time.sleep(60)"), str(tmp_path), 60.0)
        )
    )
    waiting.start()
    deadline = time.monotonic() + 30
    while not runner_mod._RUNNING and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        runner_mod.stop_running_commands()
        waiting.join(30)
    finally:
        runner_mod.allow_commands()
    assert not waiting.is_alive(), "the command is still running"
    assert done and done[0].returncode != 0
    assert not runner_mod._RUNNING


def test_a_command_asked_for_after_a_stop_never_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A worker can start another run (a confirmation, a fallback) after the stop's snapshot.
    def must_not_start(*args: object, **kwargs: object) -> None:
        raise AssertionError("a command started after the stop")

    monkeypatch.setattr(runner_mod.subprocess, "Popen", must_not_start)
    try:
        runner_mod.stop_running_commands()
        with pytest.raises(runner_mod.CommandsStopped):
            runner_mod.run_bounded(_runs("print('x')"), str(tmp_path), 60.0)
    finally:
        runner_mod.allow_commands()
    assert not runner_mod._RUNNING


@pytest.mark.skipif(sys.platform == "win32", reason="setsid: a grandchild outside the group")
def test_a_refused_command_does_not_wait_for_a_grandchild_holding_its_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The grandchild leaves the group the kill reaches, and keeps the command's pipes open.
    pid_file = tmp_path / "pid"
    grandchild = (
        "import os, time\n"
        "os.setsid()\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    script = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        "time.sleep(60)\n"
    )
    popen = subprocess.Popen
    started: list[bool] = []

    def stop_once_the_grandchild_runs(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        process = popen(*args, **kwargs)
        if not started:
            started.append(True)
            deadline = time.monotonic() + 30
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            runner_mod.stop_running_commands()  # after the check, before the command is tracked
        return process

    monkeypatch.setattr(runner_mod.subprocess, "Popen", stop_once_the_grandchild_runs)
    begun = time.monotonic()
    try:
        with pytest.raises(runner_mod.CommandsStopped):
            runner_mod.run_bounded(_runs(script), str(tmp_path), 120.0)
        assert pid_file.exists(), "the grandchild never started"
        assert time.monotonic() - begun < 30, "waited for the grandchild holding the pipes"
    finally:
        runner_mod.allow_commands()
        if pid_file.exists():  # it outlives the test by design; it is ours, so stop it
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


def test_a_command_a_stop_overtakes_while_it_starts_is_stopped_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def stop_while_starting(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        if started:  # taskkill, when Windows could not give the command a job
            return popen(*args, **kwargs)
        runner_mod.stop_running_commands()  # after the check, before the command is tracked
        started.append(popen(*args, **kwargs))
        return started[0]

    closed: list[bool] = []
    close = process_tree.ProcessTree.close
    monkeypatch.setattr(
        process_tree.ProcessTree, "close", lambda tree: (closed.append(True), close(tree))[1]
    )
    monkeypatch.setattr(runner_mod.subprocess, "Popen", stop_while_starting)
    begun = time.monotonic()
    try:
        with pytest.raises(runner_mod.CommandsStopped):
            # A refused command is never waited on, so its timeout is never reached. It is short so
            # that a command this misses as stopped times out as a failure here in 5 s, rather than
            # running the test into the self sweep's hang guard (GM-51).
            runner_mod.run_bounded(_runs("import time; time.sleep(60)"), str(tmp_path), 5.0)
    finally:
        runner_mod.allow_commands()
    # Below the command's 5 s timeout, so a refusal that only came after waiting it out fails too.
    # A refused command is stopped at once: its whole run is a start, a kill and a reap.
    assert time.monotonic() - begun < 4
    (process,) = started
    assert process.returncode is not None, "the command is still running"
    assert process.stdout is not None and process.stdout.closed
    assert closed == [True], "the refused command's job was not released"
    assert not runner_mod._RUNNING
    assert runner_mod.run_bounded(_runs("print('ok')"), str(tmp_path), 30.0).returncode == 0


def test_line_readers_see_every_line_of_each_stream_however_much_is_trimmed(
    tmp_path: Path,
) -> None:
    # Past a complete excerpt and far past the tail: what the bounded part keeps no longer says.
    count = runner_mod._TAIL_CHARS
    script = (
        "import sys\n"
        "print('SCRIPT ERROR: first')\n"
        f"for n in range({count}): print(f'line {{n}}')\n"
        "sys.stderr.write('err 1\\nerr 2')\n"
    )
    seen: list[list[str]] = []

    def reader() -> Callable[[str, bool], None]:
        lines: list[str] = []
        seen.append(lines)
        return lambda line, continued: lines.append(line)

    output = runner_mod.run_bounded(_runs(script), str(tmp_path), 30, lines=reader)
    assert seen == [
        ["SCRIPT ERROR: first", *(f"line {n}" for n in range(count))],
        ["err 1", "err 2"],
    ]
    assert "line 0" not in output.stdout.tail


def test_line_readers_are_told_which_pieces_go_on_with_a_long_line(tmp_path: Path) -> None:
    script = f"print('a' * {runner_mod._READ_BYTES * 2})\nprint('b')\n"
    seen: list[tuple[str, bool]] = []
    runner_mod.run_bounded(
        _runs(script), str(tmp_path), 30, lines=lambda: lambda *piece: seen.append(piece)
    )
    flags = [continued for _, continued in seen]
    assert flags[0] is False and all(flags[1:-1]) and len(flags) > 3
    assert seen[-1] == ("b", False)


# --- memory --------------------------------------------------------------------------------------

_MIB = 1024 * 1024


@pytest.mark.skipif(sys.platform not in ("win32", "linux"), reason="memory is not read here")
def test_a_command_over_its_memory_limit_is_stopped_long_before_its_time_limit(
    tmp_path: Path,
) -> None:
    script = "import time; held = b'x' * (200 * 1024 * 1024); time.sleep(30)"
    with pytest.raises(SuiteOverMemory, match=r"^Stopped at 0\.\d GiB .* was 0\.1 GiB") as stopped:
        CommandRunner(_runs(script), memory_limit=100 * _MIB).run(str(tmp_path))
    assert stopped.value.seconds == 600.0  # the runner's default


def _memory_reads(monkeypatch: pytest.MonkeyPatch, *reads: int | None) -> list[str]:
    """Make each read of a tree's memory give the next of `reads`, then the last one again, with
    no wait between two. Returns a list that gets "kill" when the tree is stopped."""
    left = list(reads)
    kills: list[str] = []
    kill = process_tree.ProcessTree.kill

    def recorded(tree: process_tree.ProcessTree) -> None:
        kills.append("kill")
        kill(tree)

    monkeypatch.setattr(
        process_tree.ProcessTree, "memory", lambda _: left.pop(0) if len(left) > 1 else left[0]
    )
    monkeypatch.setattr(process_tree.ProcessTree, "kill", recorded)
    monkeypatch.setattr(runner_mod, "_MEMORY_POLL_SECS", 0.0)
    return kills


class _Tree:
    """A tree whose memory reads are `reads`, for a watch run on this thread."""

    def __init__(self, *reads: int | None) -> None:
        self.reads = list(reads)
        self.kills = 0

    def memory(self) -> int | None:
        return self.reads.pop(0)

    def kill(self) -> None:
        self.kills += 1


def _watched(*reads: int | None, limit: int | None, ended: bool = False) -> tuple[Any, _Tree]:
    tree = _Tree(*reads)
    watch = runner_mod._MemoryWatch(tree, limit)  # type: ignore[arg-type]
    if ended:
        watch._ended.set()
    watch.run()
    return watch, tree


@pytest.fixture
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_mod, "_MEMORY_POLL_SECS", 0.0)


@pytest.mark.usefixtures("no_wait")
def test_memory_at_the_limit_goes_on_and_past_it_stops_the_tree() -> None:
    watch, tree = _watched(5, 10, 11, limit=10)
    assert (watch.over, watch.peak, tree.kills) == (10, 11, 1)


@pytest.mark.usefixtures("no_wait")
def test_without_a_limit_the_highest_read_is_kept_and_nothing_is_stopped() -> None:
    watch, tree = _watched(5, 99, 7, None, limit=None)
    assert (watch.over, watch.peak, tree.kills) == (None, 99, 0)


@pytest.mark.usefixtures("no_wait")
def test_memory_that_cannot_be_read_is_never_over() -> None:
    watch, tree = _watched(None, limit=0)
    assert (watch.over, watch.peak, tree.kills) == (None, 0, 0)


def test_a_command_that_ended_is_read_once_more_but_not_stopped() -> None:
    # It finished, so its result stands whatever the last read says.
    watch, tree = _watched(5, 99, limit=10, ended=True)
    assert (watch.over, watch.peak, tree.kills, tree.reads) == (None, 99, 0, [])


def test_memory_is_read_twice_a_second_by_a_thread_that_cannot_keep_gdmutant_open() -> None:
    watch = runner_mod._MemoryWatch(_Tree(5, 5, None), None)  # type: ignore[arg-type]
    waits: list[float] = []
    watch._ended = SimpleNamespace(wait=waits.append)  # type: ignore[assignment]
    watch.run()
    assert (waits, watch.daemon) == ([0.5, 0.5], True)


def test_the_result_says_the_most_memory_the_command_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kills = _memory_reads(monkeypatch, 5, 7)
    result = CommandRunner(_runs("pass")).run(str(tmp_path))
    assert (result.tests, result.peak_memory, kills) == (1, 7, [])


def test_a_stop_for_memory_says_what_it_used_and_what_it_was_allowed() -> None:
    stopped = SuiteOverMemory(3 << 30, 5 << 29, 12.0)
    assert stopped.reason == str(stopped)
    assert stopped.reason == (
        "Stopped at 3.0 GiB of memory. The limit for this run was 2.5 GiB, worked out from the "
        "unmutated suite."
    )
    assert stopped.seconds == 12.0


def test_a_command_whose_memory_watch_cannot_start_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    kills = _memory_reads(monkeypatch, 5)
    monkeypatch.setattr(runner_mod._MemoryWatch, "start", refuse)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        CommandRunner(_runs("import time; time.sleep(30)")).run(str(tmp_path))
    assert kills == ["kill"]


def test_memory_is_unlimited_and_unmeasured_until_something_sets_it() -> None:
    limits = [runner().memory_limit for runner in (GdUnit4Runner, GutRunner)]
    assert [*limits, CommandRunner(["true"]).memory_limit] == [None, None, None]
    assert inspect.signature(runner_mod.run_bounded).parameters["memory_limit"].default is None
    measured = (runner_mod.SuiteResult, runner_mod.BoundedOutput, Baseline)
    defaults = [f.default for kind in measured for f in fields(kind) if f.name == "peak_memory"]
    assert defaults == [0, 0, 0]
