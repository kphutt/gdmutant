"""`tests/live_ahead.py`'s rules, against fake tests and no Godot.

The live self-test runs its tests ahead of their turn on worker threads. What that must never do
is change what a test reports: a failure must still be that test's failure, with its own
traceback and output, a skip must still be a skip, shared work must fail every test that shares
it, and a test that ran ahead but never had its turn must not vanish. Each case runs a small
pytest session in this process (`pytester`), so it starts no process of its own.
"""

from __future__ import annotations

import pytest

pytest_plugins = ["pytester"]

#: What every fake session's module starts with: an `Ahead` of its own, the turn bookkeeping the
#: suite's `conftest.py` does for the real counter, and the session fixture the live suite uses.
_HEAD = """
import sys
import threading

import pytest
from launch_budget import LaunchCounter, live_group
from live_ahead import Ahead

COUNTER = LaunchCounter()
AHEAD = Ahead(COUNTER, live_group)
SLOWEST = ()


@pytest.fixture(scope="module", autouse=True)
def _running(request, tmp_path_factory):
    with AHEAD.running(request.session, tmp_path_factory, sys.modules[__name__], SLOWEST):
        yield


@pytest.fixture(autouse=True)
def _turn(request):
    COUNTER.current = request.node.nodeid


def on_a_worker():
    return threading.current_thread().name.startswith("live-ahead")
"""


def _run(pytester: pytest.Pytester, body: str, *args: str) -> pytest.RunResult:
    pytester.makepyfile(_HEAD + body)
    # `no_reraise_ctrlc`: a fake session's Ctrl-C stays in that session.
    return pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "-rA", *args, no_reraise_ctrlc=True
    )


def test_a_failure_is_reported_at_its_own_turn_with_its_own_traceback_and_output(
    pytester: pytest.Pytester,
) -> None:
    result = _run(
        pytester,
        """
@AHEAD
def test_one():
    AHEAD.say("said by one")
    assert on_a_worker()


@AHEAD
def test_two():
    AHEAD.say("said by two")
    assert on_a_worker()
    assert 1 == 2, "two broke"


@AHEAD
def test_three():
    assert on_a_worker()
""",
    )
    result.assert_outcomes(passed=2, failed=1)
    result.stdout.fnmatch_lines(
        [
            "*_ test_two _*",
            '*assert 1 == 2, "two broke"*',
            "*two broke*",
            "*Captured stdout call*",
            "said by two",
        ]
    )
    failure = result.stdout.str().split("_ test_two _")[1].split("= PASSES =")[0]
    assert "said by one" not in failure


def test_a_skip_is_still_a_skip_and_a_skip_mark_is_never_run_ahead(
    pytester: pytest.Pytester,
) -> None:
    result = _run(
        pytester,
        """
@AHEAD
def test_skips_itself():
    pytest.skip("skipped inside")


@pytest.mark.skip(reason="marked")
@AHEAD
def test_marked_skip():
    raise AssertionError("a skipped test ran")


@pytest.mark.skipif(True, reason="condition")
@AHEAD
def test_marked_skipif():
    raise AssertionError("a skipped test ran")


@pytest.mark.skipif(False, reason="never")
@AHEAD
def test_unmet_skipif_runs():
    assert on_a_worker()


@pytest.mark.xfail(run=False, reason="not run")
@AHEAD
def test_xfail_not_run():
    raise AssertionError("an xfail(run=False) test ran")
""",
    )
    # The marked tests never ran ahead: had they, the session would also fail on their unclaimed
    # results, and the xfail would be reported as having run.
    result.assert_outcomes(passed=1, skipped=3, xfailed=1)
    result.stdout.fnmatch_lines(["*skipped inside*"])


def test_shared_work_is_made_once_and_its_error_reaches_every_test_that_shares_it(
    pytester: pytest.Pytester,
) -> None:
    result = _run(
        pytester,
        """
MADE = []


def make():
    MADE.append(1)
    raise ValueError("made once")


@AHEAD
def test_first():
    AHEAD.once(("work",), make)


@AHEAD
def test_second():
    AHEAD.once(("work",), make)


def test_after_both():
    assert MADE == [1]
""",
    )
    result.assert_outcomes(passed=1, failed=2)
    assert result.stdout.str().count("ValueError: made once") >= 2


def test_shared_work_refuses_tests_from_two_groups(pytester: pytest.Pytester) -> None:
    result = _run(
        pytester,
        """
@AHEAD
def test_rest():
    AHEAD.once(("work",), lambda: 1)


@AHEAD
def test_gut():
    AHEAD.once(("work",), lambda: 1)
""",
    )
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*shared by tests in the*groups*"])


def test_a_test_that_ran_ahead_but_never_had_its_turn_fails_the_session(
    pytester: pytest.Pytester,
) -> None:
    result = _run(
        pytester,
        """
@pytest.fixture(autouse=True)
def _take_the_turn_away(request):
    if request.node.name == "test_never_turns":
        pytest.skip("its turn was taken away")


@AHEAD
def test_never_turns():
    raise ValueError("lost")
""",
    )
    result.assert_outcomes(skipped=1, errors=1)
    result.stdout.fnmatch_lines(
        ["*never had their turn*", "*test_never_turns: ValueError('lost')*"]
    )


def test_one_worker_runs_every_test_at_its_own_turn(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GDMUTANT_LIVE_WORKERS", "1")
    result = _run(
        pytester,
        """
@AHEAD
def test_runs_at_its_turn():
    assert not on_a_worker()
""",
    )
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*the live tests run one at a time: GDMUTANT_LIVE_WORKERS=1*"])


def test_a_slowest_name_that_is_no_test_fails_the_session(pytester: pytest.Pytester) -> None:
    result = _run(
        pytester,
        """
SLOWEST = ("test_renamed_away",)


@AHEAD
def test_here():
    pass
""",
    )
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*test_renamed_away*"])


#: Eight tests that each take a second, more than two workers get through before a Ctrl-C.
_SLOW = "".join(f"@AHEAD\ndef test_slow_{n}():\n    time.sleep(1)\n\n\n" for n in range(8))


def test_ctrl_c_cancels_the_queue_and_reports_no_lost_results(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest sets no stop flag on Ctrl-C, so the run-ahead pool must notice it itself."""
    monkeypatch.setenv("GDMUTANT_LIVE_WORKERS", "2")
    result = _run(
        pytester,
        "import time\n\n\ndef test_interrupted():\n    raise KeyboardInterrupt\n\n\n" + _SLOW,
    )
    assert result.ret == pytest.ExitCode.INTERRUPTED
    assert "never had their turn" not in result.stdout.str()
    # Waiting for the whole queue takes four seconds; stopping waits only for the two running.
    assert result.duration < 3, result.duration


def test_a_stopped_session_waits_for_the_tests_already_running(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`-x` cancels the queue, but the block must not end while a test is still running: what the
    session does after it, releasing folders and reading the counts, would race that test.

    No clock stands in for "both workers are running a test". `test_fails_first` fails only once
    both have said so, and the two running tests finish only once the two still queued are
    cancelled. So when `-x` stops the session, each worker is part-way through a test: it has taken
    one, and has not finished it. Each wait is bounded by a guard that ends only when the pool never
    gets there, and fails by name."""
    monkeypatch.setenv("GDMUTANT_LIVE_WORKERS", "2")
    body = (
        "import time\n"
        "\n"
        "DONE = []\n"
        "STARTED = threading.Semaphore(0)\n"
        "GUARD = 20\n"
        "\n"
        "\n"
        '@pytest.fixture(scope="module", autouse=True)\n'
        "def _running(request, tmp_path_factory):\n"
        "    with AHEAD.running(request.session, tmp_path_factory, sys.modules[__name__]):\n"
        "        yield\n"
        '    print(f"done at block exit: {len(DONE)}")\n'
        "\n"
        "\n"
        "def queued():\n"
        "    return [\n"
        "        run for nodeid, run in AHEAD.started.items()\n"
        '        if nodeid.endswith(("::test_slow_2", "::test_slow_3"))\n'
        "    ]\n"
        "\n"
        "\n"
        "def test_fails_first():\n"
        "    for _ in range(2):\n"
        '        assert STARTED.acquire(timeout=GUARD), "both workers never started a test"\n'
        "    assert False\n"
        "\n"
        "\n"
    ) + "".join(
        f"@AHEAD\n"
        f"def test_slow_{n}():\n"
        f"    STARTED.release()\n"
        f"    end = time.monotonic() + GUARD\n"
        f"    while not (len(queued()) == 2 and all(run.cancelled() for run in queued())):\n"
        f"        if time.monotonic() > end:\n"
        f'            print("the queued tests were never cancelled")\n'
        f"            return\n"
        f"        time.sleep(0.01)\n"
        # Still running once the queue is cancelled, so a block that did not wait for it would
        # end first and print fewer than two.
        f"    time.sleep(0.5)\n"
        f"    DONE.append({n})\n\n\n"
        for n in range(4)
    )
    result = _run(pytester, body, "-x", "-s")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    out = result.stdout.str()
    # It failed on its own `assert False`, not on its guard: both workers had started a test.
    result.stdout.fnmatch_lines(["*_ test_fails_first _*", ">       assert False"])
    assert "the queued tests were never cancelled" not in out
    # Each of the two workers had a test running when -x stopped the session. Both finished
    # before the block ended, and the two still queued were cancelled.
    result.stdout.fnmatch_lines(["*done at block exit: 2*"])
    assert "never had their turn" not in out
