"""Saved baselines, memory limit, resume, signals: `python measure/stops.py <group> <runner>`."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from failing import CLIMB, CLIMB_TESTS, GOOD, MIXED, SCORE
from lib import (
    STOPPED,
    WINDOWS,
    WORK,
    Verdicts,
    argv,
    case,
    check,
    env_without_summary,
    finish,
    godots,
    leftovers,
    note,
    project,
    run,
    same,
    suite,
    table,
)


def is_memory(why: str) -> bool:
    return "memory" in why.lower()


def saved(runner: str, modes: tuple[str, ...] = ("off", "per-file")) -> None:
    files = {
        "climb.gd": CLIMB,
        "score.gd": SCORE,
        "test/test_climb.gd": suite(runner, CLIMB_TESTS),
        "test/test_good.gd": suite(runner, GOOD),
        "test/test_mixed.gd": suite(runner, MIXED),
    }
    where = project("saved", runner, files)
    both = ["climb.gd", "score.gd"]
    limit = ["--timeout", "15"]

    case("7a memory limit", "endless allocation: Timeout with a memory reason; a plain loop: none")
    _, _, ref, _ = run(where, runner, both, *limit)
    table(ref)
    memory = {k for k, (s, w) in ref.items() if s == "Timeout" and is_memory(w)}
    loops = {k for k, (s, w) in ref.items() if s == "Timeout" and not is_memory(w)}
    lines = {n for n, x in enumerate(CLIMB.splitlines(), 1) if "left -= 1" in x}
    check("memory stops sit on the endless allocation", {k[1] for k in memory} == lines)
    check("three there: the swap, 1 to 0, the deletion", len(memory) == 3, sorted(memory))
    check("plain loops keep an ordinary timeout", len(loops) >= 2, sorted(loops))
    check("no Godot left", not godots(), godots())

    for mode in modes:
        cover = [*limit, "--coverage-analysis", mode]
        file = WORK / f"map-{mode}.json"
        file.unlink(missing_ok=True)
        case(f"4a saved baseline, coverage {mode}", "loaded run gives 7a's verdicts, memory too")
        code, _, _, _ = run(where, runner, both, *cover, "--save-baseline", str(file))
        check("saved", code == 0 and file.exists(), code)
        load = [*cover, "--load-baseline", str(file)]
        _, _, got, _ = run(where, runner, both, *load)
        same("loaded against reference", got, ref, loose=True)
        check("same memory stops", {k for k, (_, w) in got.items() if is_memory(w)} == memory)

        case(f"4b --jobs 2 on the saved baseline, coverage {mode}", "the same again")
        _, _, got, _ = run(where, runner, both, *load, "--jobs", "2", quiet=True)
        same("loaded, two workers", got, ref, loose=True)
        check("same memory stops", {k for k, (_, w) in got.items() if is_memory(w)} == memory)

        case(f"4c shards on the saved baseline, coverage {mode}", "the slices add up to 7a")
        parts: Verdicts = {}
        for k in ("1/2", "2/2"):
            _, _, got, _ = run(where, runner, both, *load, "--shard", k, quiet=True)
            check(f"slice {k} shares nothing", not parts.keys() & got.keys(), len(got))
            parts |= got
        same("slices against reference", parts, ref, loose=True)

        case(f"4d stop and resume, coverage {mode}", "stopped part way, then the rest; as in 7a")
        for jobs in ("1", "2"):
            journal = WORK / f"stop-{mode}-{jobs}.journal"
            journal.unlink(missing_ok=True)
            more = [*load, "--jobs", jobs, "--resume", str(journal)]
            before = {f: (where / f).read_bytes() for f in both}
            code = stopped(where, runner, both, more, Lines(journal, 7))
            check(f"jobs {jobs}: exit {STOPPED}", code == STOPPED, code)
            check("sources put back", before == {f: (where / f).read_bytes() for f in both})
            kept = journal.read_text(encoding="utf-8").splitlines()
            note(f"      {len(kept)} journal lines, the last: {kept[-1][:200]}")
            _, _, got, _ = run(where, runner, both, *more)
            same(f"jobs {jobs}: resumed", got, ref, loose=True)
            reasons = {k for k, (_, w) in got.items() if is_memory(w)}
            check("memory reasons kept", reasons == memory, len(reasons))
            _, _, got, _ = run(where, runner, both, *more, quiet=True)
            same(f"jobs {jobs}: resumed once more, nothing to run", got, ref, loose=True)
            reasons = {k for k, (_, w) in got.items() if is_memory(w)}
            check("memory reasons kept from the journal", reasons == memory, len(reasons))
    check("nothing left behind", not leftovers(), leftovers())


class Lines:
    """True once `journal` holds `wanted` lines."""

    def __init__(self, journal: Path, wanted: int) -> None:
        self.journal = journal
        self.wanted = wanted

    def __call__(self) -> bool:
        if not self.journal.exists():
            return False
        return len(self.journal.read_text(encoding="utf-8").splitlines()) >= self.wanted


def stopped(where, runner, targets, more, ready, sig=signal.SIGTERM, times=1, gap=0.01) -> int:
    """Start a run, send `sig` once `ready()` holds, and give its exit code."""
    if WINDOWS:
        return keyed(where, runner, targets, more, ready, "break", times)
    log = WORK / "stopped.log"
    with log.open("wb") as out:
        process = subprocess.Popen(
            argv(where, runner, targets, *more), stdout=out, stderr=out, cwd=where
        )
        deadline = time.monotonic() + 300
        while not ready() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        early = process.poll()
        for _ in range(times):
            process.send_signal(sig)
            time.sleep(gap)
        try:
            code = process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            check("stops within 60s", False)
            process.kill()
            code = process.wait()
    if early is not None:
        note(f"      it had already ended with {early}")
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-4:]:
        note("      > " + line[:300])
    return code


def keyed(where, runner, targets, more, ready, key, times=1) -> int:
    """Windows: start a run in a console of its own, press Ctrl-C or Ctrl-Break in that console
    once `ready()` holds, and give the run's exit code."""
    log, go, ended = (WORK / f"keyed.{end}" for end in ("log", "go", "ended"))
    go.unlink(missing_ok=True)
    ended.unlink(missing_ok=True)
    plan = {
        "argv": argv(where, runner, targets, *more),
        "cwd": str(where),
        "log": str(log),
        "go": str(go),
        "ended": str(ended),
        "key": key,
        "times": times,
    }
    (WORK / "keyed.json").write_text(json.dumps(plan), encoding="utf-8")
    script = str(Path(__file__).with_name("console.py"))
    helper = subprocess.Popen(
        [sys.executable, script, str(WORK / "keyed.json")],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )
    deadline = time.monotonic() + 300
    while not ready() and helper.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    pressed = time.monotonic()
    go.write_text("go", encoding="utf-8")
    try:
        helper.wait(timeout=90)
    except subprocess.TimeoutExpired:
        check("stops within 90s", False)
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(helper.pid)], capture_output=True)
    took = time.monotonic() - pressed
    code = int(ended.read_text(encoding="utf-8")) if ended.exists() else -1
    note(f"      ended with {code}, {took:.1f}s after the key")
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-4:]:
        note("      > " + line[:300])
    return code


def signals(runner: str) -> None:
    slow = {**GOOD, "test_slow": "await get_tree().create_timer(1.5).timeout\nsame(1, 1)"}
    text = SCORE.replace("\n", "\r\n").replace("return v < 3\r\n", "return v < 3\n")
    source = b"\xef\xbb\xbf" + text.encode()
    where = project("signals", runner, {"score.gd": "", "test/test_good.gd": suite(runner, slow)})
    target = where / "score.gd"
    target.write_bytes(source)

    def mutated() -> bool:
        now = target.read_bytes()
        return bool(now) and now != source and bool(godots())

    def clean_after(what: str) -> None:
        check(f"{what}: source has its exact bytes", target.read_bytes() == source)
        time.sleep(1)
        check(f"{what}: no Godot left", not godots(), godots())
        check(f"{what}: nothing left behind", not leftovers(), leftovers())

    for sig, times, want in (
        (signal.SIGTERM, 1, 143),
        (signal.SIGHUP, 1, 129),
        (signal.SIGINT, 1, 130),
        (signal.SIGTERM, 5, 143),
    ):
        what = f"{sig.name} x{times}"
        case(f"7b {what} while a mutant runs", f"exit {want}, source restored, tests stopped")
        code = stopped(where, runner, ["score.gd"], [], mutated, sig, times)
        check(f"{what}: exit {want}", code == want, code)
        clean_after(what)

    case("7c SIGTERM with two workers", "exit 143, workers and their folders gone")
    journal = WORK / "sig.journal"
    journal.unlink(missing_ok=True)
    more = ["--jobs", "2", "--resume", str(journal)]
    code = stopped(where, runner, ["score.gd"], more, Lines(journal, 5))
    check("jobs 2: exit 143", code == 143, code)
    clean_after("jobs 2")
    _, _, resumed, _ = run(where, runner, ["score.gd"], *more)
    _, _, ref, _ = run(where, runner, ["score.gd"], quiet=True)
    same("resumed after the stop against a plain run", resumed, ref)
    check("mark and mixed endings survive a whole run", target.read_bytes() == source)

    case("7d SIGTERM in the baseline and in the coverage run", "exit 143, nothing left")
    code = stopped(where, runner, ["score.gd"], [], lambda: bool(godots()))
    check("baseline: exit 143", code == 143, code)
    clean_after("baseline")
    more = ["--coverage-analysis", "per-file"]
    code = stopped(
        where, runner, ["score.gd"], more, lambda: any("gdmutant-markers" in g for g in godots())
    )
    check("coverage run: exit 143", code == 143, code)
    clean_after("coverage run")

    case("7e the terminal closes", "the kernel's SIGHUP: source restored, tests stopped")
    import pty  # not on Windows

    pid, master = pty.fork()
    if pid == 0:
        os.chdir(where)
        command = argv(where, runner, ["score.gd"])
        os.execv(command[0], command)
    os.set_blocking(master, False)
    deadline = time.monotonic() + 120
    while not mutated() and time.monotonic() < deadline:
        with contextlib.suppress(OSError):  # nothing to read yet
            os.read(master, 65536)
        time.sleep(0.02)
    check("a mutant was running", mutated())
    os.close(master)
    ended = wait_for(pid, 60)
    check("closed terminal: exit 129", ended == 129, ended)
    clean_after("closed terminal")

    case("7f nohup", "SIGHUP is ignored: the run goes on to its report")
    report = WORK / "nohup.json"
    report.unlink(missing_ok=True)
    command = ["nohup", *argv(where, runner, ["score.gd"], "--json", str(report))]
    with (WORK / "nohup.log").open("wb") as out:
        process = subprocess.Popen(command, stdout=out, stderr=out, cwd=where)
        while not mutated() and process.poll() is None:
            time.sleep(0.02)
        process.send_signal(signal.SIGHUP)
        code = process.wait(timeout=600)
    check("nohup: exit 0 and a report", code == 0 and report.exists(), code)
    clean_after("nohup")

    if shutil.which("timeout") is None:
        return
    case("7g the timeout command", "exit 124 from `timeout`, source restored")
    command = ["timeout", "15", *argv(where, runner, ["score.gd"])]
    code = subprocess.run(command, cwd=where, capture_output=True).returncode
    check("timeout: exit 124", code == 124, code)
    clean_after("timeout")


def wait_for(pid: int, seconds: float) -> int | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.1)
    return None


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    env_without_summary()
    if sys.argv[1] == "saved":
        saved(sys.argv[2], tuple(sys.argv[3:]))
    else:
        signals(sys.argv[2])
    finish()
