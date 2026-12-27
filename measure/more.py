"""Second round: `python measure/more.py <group> <runner>`."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import stops
from failing import FLAG, GOOD, LIMITS, MIXED, RED, SCORE
from lib import (
    NAMED,
    WINDOWS,
    WORK,
    Verdicts,
    argv,
    case,
    check,
    env_without_summary,
    finish,
    git,
    godots,
    leftovers,
    note,
    project,
    run,
    same,
    suite,
    table,
    verdicts,
)

BASIC = {
    "test_over": "same(Limits.over(10), false)\nsame(Limits.over(11), true)",
    "test_add": "same(Limits.add(1), 6)",
}


def shot(where: Path, *args: str, tail: int = 8) -> tuple[int, str]:
    """Run the installed `gdmutant` as a person would, in `where`. The exit code and output."""
    tool = Path(sys.executable).with_name("gdmutant.exe" if WINDOWS else "gdmutant")
    done = subprocess.run(
        [str(tool), *args], cwd=where, capture_output=True, encoding="utf-8", errors="replace"
    )
    out = done.stdout + done.stderr
    note(f"    $ gdmutant {' '.join(args)}".replace(str(WORK), "<work>"))
    note(f"      exit {done.returncode}")
    for line in [x for x in out.splitlines() if x.strip()][-tail:]:
        note("      > " + line[:400])
    return done.returncode, out


def report(path: Path) -> Verdicts:
    return verdicts(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else {}


def console(runner: str) -> None:
    """Windows: Ctrl-C and Ctrl-Break."""
    slow = {**GOOD, "test_slow": "await get_tree().create_timer(1.5).timeout\nsame(1, 1)"}
    text = SCORE.replace("\n", "\r\n").replace("return v < 3\r\n", "return v < 3\n")
    source = b"\xef\xbb\xbf" + text.encode()
    where = project("console", runner, {"score.gd": "", "test/test_good.gd": suite(runner, slow)})
    target = where / "score.gd"
    target.write_bytes(source)

    def mutated() -> bool:
        try:
            now = target.read_bytes()
        except OSError:  # being replaced this instant
            return False
        if not now or now == source:
            return False
        time.sleep(0.8)  # let the tests start
        return True

    def clean_after(what: str) -> None:
        check(f"{what}: source has its exact bytes", target.read_bytes() == source)
        time.sleep(2)
        check(f"{what}: no Godot left", not godots(), godots())
        check(f"{what}: nothing left behind", not leftovers(), leftovers())

    def press(what, key, want, ready, more=(), times=1) -> None:
        case(f"1 {what}", f"exit {want}, source restored, tests stopped, one line and no traceback")
        code = stops.keyed(where, runner, ["score.gd"], list(more), ready, key, times)
        check(f"{what}: exit {want}", code == want, code)
        log = (WORK / "keyed.log").read_text(encoding="utf-8", errors="replace")
        check(f"{what}: says it stopped", "before it finished" in log and "Traceback" not in log)
        clean_after(what)

    press("Ctrl-C while a mutant runs", "c", 130, mutated)
    press("Ctrl-Break while a mutant runs", "break", 149, mutated)
    press("Ctrl-C held down", "c", 130, mutated, times=20)
    press("Ctrl-C in the baseline", "c", 130, lambda: bool(godots()))
    press("Ctrl-C in the coverage run", "c", 130, stops_after(6), ["--coverage-analysis", "all"])
    _, _, ref, _ = run(where, runner, ["score.gd"], quiet=True)
    for key, want in (("c", 130), ("break", 149)):
        for jobs in ("1", "2"):
            journal = WORK / f"console-{key}-{jobs}.journal"
            journal.unlink(missing_ok=True)
            more = ["--jobs", jobs, "--resume", str(journal)]
            what = f"{key} with --jobs {jobs} and a journal"
            press(what, key, want, stops.Lines(journal, 5), more)
            _, _, resumed, _ = run(where, runner, ["score.gd"], *more, quiet=True)
            same(f"{what}: resumed against a plain run", resumed, ref)
    check("mark and mixed endings survive a whole run", target.read_bytes() == source)


def held(runner: str) -> None:
    """The key pressed again and again. EXPECTED each time: 130 and an unharmed source."""
    slow = {**GOOD, "test_slow": "await get_tree().create_timer(1.5).timeout\nsame(1, 1)"}
    where = project("held", runner, {"score.gd": SCORE, "test/test_good.gd": suite(runner, slow)})
    target = where / "score.gd"
    source = target.read_bytes()

    def mutated() -> bool:
        try:
            now = target.read_bytes()
        except OSError:
            return False
        if not now or now == source:
            return False
        time.sleep(0.8)
        return True

    for times in (2, 3, 5, 10, 40):
        for jobs in ("1", "2"):
            case(f"4 Ctrl-C {times} times, --jobs {jobs}", "exit 130, source and folders clean")
            ready = mutated if jobs == "1" else stops_after(9)
            more = ["--jobs", jobs]
            if WINDOWS:
                code = stops.keyed(where, runner, ["score.gd"], more, ready, "c", times)
            else:
                code = stops.stopped(
                    where, runner, ["score.gd"], more, ready, signal.SIGINT, times, 0.03
                )
            check(f"{times} times, jobs {jobs}: exit 130", code == 130, hex(code & 0xFFFFFFFF))
            check("source has its exact bytes", target.read_bytes() == source)
            time.sleep(2)
            check("no Godot left", not godots(), godots())
            check("nothing left behind", not leftovers(), leftovers())


def litter(runner: str) -> None:
    """Stop two workers at many moments. EXPECTED: no temporary folder is ever left behind."""
    where = project("litter", runner, {"score.gd": SCORE, "test/test_a.gd": suite(runner, GOOD)})
    known: set[str] = set(leftovers())
    left = {1: 0, 5: 0}
    for index in range(50):
        times = (1, 5)[index % 2]
        ready = stops_after(6 + index * 0.13)
        more = ["--jobs", "2"]
        if WINDOWS:
            stops.keyed(where, runner, ["score.gd"], more, ready, "c", times)
        else:
            stops.stopped(where, runner, ["score.gd"], more, ready, signal.SIGINT, times, 0.03)
        new = [x for x in leftovers() if x not in known]
        known.update(new)
        for folder in new:
            left[times] += 1
            inside = [p.relative_to(folder).as_posix() for p in Path(folder).rglob("*")]
            note(f"    LEFT after {times} at {index}: {folder}: {len(inside)}: {inside[:12]}")
            note(f"      Godot now: {godots()}")
    case("5 fifty stops with two workers", "nothing left behind")
    check("nothing left", not any(left.values()), left)


def since(runner: str) -> None:
    where = project("since", runner, {"score.gd": SCORE, "test/test_a.gd": suite(runner, GOOD)})
    git(where, "init", "-q")
    git(where, "config", "core.autocrlf", "false")
    (where / ".gitignore").write_text(".godot/\naddons/\n", encoding="utf-8")
    git(where, "add", "-A")
    git(where, "commit", "-q", "-m", "one")
    text = SCORE.replace("v > 10", "v  > 10").replace("v < 3", "v  < 3").replace("v + 5", "v  + 5")
    (where / "score.gd").write_text(text, encoding="utf-8", newline="\n")
    _, _, ref, _ = run(where, runner, ["score.gd"], quiet=True)
    lines = {n for n, x in enumerate(text.splitlines(), 1) if "v  " in x}
    part = {k: v for k, v in ref.items() if k[1] in lines}
    cover = ["--coverage-analysis", "per-file"]
    head = ["--since", "HEAD"]
    case("4 --since with uncommitted edits", "the changed lines' mutants, as in a full run")
    _, _, got, whole = run(where, runner, ["score.gd"], *head, *cover, quiet=True)
    same("uncommitted, per-file", got, part, loose=True)
    git(where, "commit", "-q", "-a", "-m", "two")
    back = ["--since", "HEAD~1"]
    _, _, got, whole = run(where, runner, ["score.gd"], *back, *cover, quiet=True)
    same("committed, per-file", got, part, loose=True)

    case("4 --since, --shard, a saved map, then merge-reports", "equals the unsharded --since run")
    saved = WORK / "since-map.json"
    saved.unlink(missing_ok=True)
    run(where, runner, ["score.gd"], *back, *cover, "--save-baseline", str(saved), quiet=True)
    parts = []
    for k in ("1/3", "2/3", "3/3"):
        more = [*back, *cover, "--shard", k, "--load-baseline", str(saved)]
        code, _, some, data = run(where, runner, ["score.gd"], *more, quiet=True)
        note(f"      slice {k}: {len(some)} mutants")
        parts.append(WORK / f"since-{k[0]}.json")
        parts[-1].write_text(json.dumps(data), encoding="utf-8")
    out = WORK / "since-merged.json"
    out.unlink(missing_ok=True)
    shot(WORK, "merge-reports", *map(str, parts), "--json", str(out))
    got = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    check("merged equals the whole --since run", got == whole, first_difference(got, whole))

    case("4 --since after a rename with one edit", "at least the edited line's mutants, all right")
    (where / "score.gd").rename(where / "points.gd")
    moved = text.replace("v > 4", "v  > 4")
    (where / "points.gd").write_text(moved, encoding="utf-8", newline="\n")
    git(where, "add", "-A")
    git(where, "commit", "-q", "-m", "three")
    _, _, full, _ = run(where, runner, ["points.gd"], quiet=True)
    _, _, got, _ = run(where, runner, ["points.gd"], *back, quiet=True)
    edited = next(n for n, x in enumerate(moved.splitlines(), 1) if "v  > 4" in x)
    check("the edited line is in", edited in {k[1] for k in got}, sorted({k[1] for k in got}))
    same("renamed", got, {k: v for k, v in full.items() if k in got})
    case("4 --since with no change", "exit 0, an empty report")
    code, _, got, data = run(where, runner, ["points.gd"], *head)
    check("exit 0, nothing run", code == 0 and not got and "files" in data, code)


def stops_after(seconds: float):
    """True once the first Godot has been up for `seconds`: past a small suite's baseline."""
    seen: list[float] = []

    def ready() -> bool:
        if not seen and godots():
            seen.append(time.monotonic())
        return bool(seen) and time.monotonic() - seen[0] > seconds

    return ready


def paths(runner: str) -> None:
    files = {"limits.gd": LIMITS, "test/test_a.gd": suite(runner, BASIC)}
    plain = project("plain", runner, files)
    _, _, ref, _ = run(plain, runner, ["limits.gd"])
    table(ref)
    names = ["my game", "Bob's (1) & co", "\u00dcn\u00ef \u30b2\u30fc\u30e0", "100% #1", "a[b]"]
    for name in names:
        case(f"1p project folder {name!r}", "the same verdicts as in a plain folder")
        where = project(name, runner, files)
        code, _, one, _ = run(where, runner, ["limits.gd"], quiet=True)
        same(f"{name}: one worker", one, ref)
        more = ["--jobs", "2", "--coverage-analysis", "per-file"]
        code, _, two, _ = run(where, runner, ["limits.gd"], *more, quiet=True)
        same(f"{name}: two workers, per-file", two, ref, loose=True)
        saved = where / "my map.json"
        cover = ["--coverage-analysis", "per-file"]
        run(where, runner, ["limits.gd"], *cover, "--save-baseline", str(saved), quiet=True)
        load = [*cover, "--load-baseline", str(saved), "--resume", str(where / "my journal")]
        _, _, got, _ = run(where, runner, ["limits.gd"], *load, quiet=True)
        same(f"{name}: saved map and journal in it", got, ref, loose=True)
        check("nothing left behind", not leftovers(), leftovers())

    case("1q first runs, from inside the project folder", "the same verdicts, however it is named")
    where = project("first run", runner, files)
    out = where / "r.json"
    end = ["--runner", runner, "--json", "r.json", *(["--godot", NAMED] if NAMED else [])]
    dotted = ".\\limits.gd" if WINDOWS else "./limits.gd"
    round_about = "test\\..\\limits.gd" if WINDOWS else "test/../limits.gd"
    for how in (["limits.gd"], [dotted, "--jobs", "2"], ["."], [round_about], [str(where)]):
        out.unlink(missing_ok=True)
        shot(where, "run", *how, *end, tail=4)
        same(f"run {how[0] if how[0] != str(where) else '<absolute>'}", report(out), ref)
    case("1r a config file from `gdmutant init`", "init writes one; with runner set it runs")
    code, _ = shot(where, "init")
    config = where / ".gdmutant.toml"
    check("init: exit 0", code == 0 and config.exists(), code)
    text = config.read_text(encoding="utf-8")
    config.write_text(
        f'runner = "{runner}"\n'
        + "\n".join(x for x in text.splitlines() if not x.startswith("runner")),
        encoding="utf-8",
    )
    out.unlink(missing_ok=True)
    more = ["--godot", NAMED] if NAMED else []
    shot(where, "run", "limits.gd", "--json", "r.json", *more, tail=4)
    same("with the config", report(out), ref)

    case("1s a read-only source", "the same verdicts, or exit 2 that names it; the file unharmed")
    where = project("locked", runner, files)
    target = where / "limits.gd"
    before = target.read_bytes()
    target.chmod(stat.S_IREAD)
    code, out_text, got, _ = run(where, runner, ["limits.gd"])
    check("ran, or refused naming the file", bool(got) or (code == 2 and "limits.gd" in out_text))
    if got:
        same("read-only", got, ref)
    check("bytes kept", target.read_bytes() == before)
    check("still read-only", not os.stat(target).st_mode & stat.S_IWRITE)
    target.chmod(stat.S_IREAD | stat.S_IWRITE)


def combos(runner: str) -> None:
    rest = {**MIXED}
    files = {"score.gd": SCORE, "test/test_good.gd": suite(runner, GOOD)}
    red = project(
        "combo-red", runner, {**files, "test/test_red.gd": suite(runner, {**RED, **rest})}
    )
    clean = project("combo", runner, {**files, "test/test_red.gd": suite(runner, rest)})
    _, _, ref, _ = run(clean, runner, ["score.gd"], quiet=True)
    _, _, red_ref, _ = run(red, runner, ["score.gd"], FLAG, quiet=True)
    same("red with the option against clean", red_ref, ref)

    case("2a refusals", "exit 2 at once, naming the other option, on a red and a green suite")
    x = str(WORK / "absent.json")
    for where in (red, clean):
        for more in (
            ["--load-baseline", x],
            ["--save-baseline", x],
            ["--shard", "1/2"],
            ["--coverage-analysis", "per-file"],
            ["--coverage-analysis", "all"],
            ["--coverage-analysis", "per-file", "--shard", "1/2", "--load-baseline", x],
        ):
            code, out, _, _ = run(where, runner, ["score.gd"], FLAG, *more, quiet=True)
            named = "cannot be combined" in out and any(m in out for m in more if m[:2] == "--")
            check(f"{more[0]}: exit 2, named", code == 2 and named, out.strip()[-160:])
    check("no file written", not Path(x).exists())

    case("2b the same from a config file", "refused too; --no-allow-failing-tests turns it off")
    config = clean / ".gdmutant.toml"
    config.write_text("allow-failing-tests = true\n", encoding="utf-8")
    code, out, _, _ = run(clean, runner, ["score.gd"], "--shard", "1/2", quiet=True)
    check("config and --shard: exit 2", code == 2 and "--shard" in out, code)
    off = ["--no-allow-failing-tests", "--shard", "1/2"]
    code, out, half, _ = run(clean, runner, ["score.gd"], *off, quiet=True)
    check("turned off: exit 0 and half", code == 0 and 0 < len(half) < len(ref), len(half))
    config.unlink()

    case("2c a red suite with an option it clashes with", "exit 1, no advice that would be refused")
    for more in (["--shard", "1/2"], ["--coverage-analysis", "per-file"], ["--save-baseline", x]):
        code, out, _, _ = run(red, runner, ["score.gd"], *more, quiet=True)
        check(f"{more[0]}: exit 1", code == 1, code)
        check(f"{more[0]}: no such advice", FLAG not in out)
    check("no saved baseline from a red suite", not Path(x).exists())

    case("2d a hard kill, then --resume, with the option", "no wrong verdict; agrees with 2")
    for jobs in ("2", "1"):
        journal = WORK / f"kill-{jobs}.journal"
        journal.unlink(missing_ok=True)
        more = [FLAG, "--jobs", jobs, "--resume", str(journal)]
        source = (red / "score.gd").read_bytes()
        lines = stops.Lines(journal, 5)

        def ready(jobs=jobs, lines=lines, source=source) -> bool:
            return lines() and (jobs == "2" or (red / "score.gd").read_bytes() != source)

        killed(red, runner, more, ready)
        if (red / "score.gd").read_bytes() != source:
            note("      a mutant was left in the file, as the guide says can happen")
            code, out, _, _ = run(red, runner, ["score.gd"], *more)
            check("journal refused for the changed file, exit 2", code == 2, code)
            (red / "score.gd").write_bytes(source)
        _, _, got, _ = run(red, runner, ["score.gd"], *more)
        same(f"jobs {jobs}: resumed after a kill", got, red_ref)
    run(red, runner, ["score.gd"], FLAG, "--jobs", "2", quiet=True)
    left = [x for x in leftovers() if "gdmutant-" not in Path(x).name]
    check("the next parallel run cleared the save folders", not left, left)
    note(f"      temp folders still there: {[Path(x).name for x in leftovers()]}")

    case("2e the failing tests change between stop and resume", "refused, exit 2, saying so")
    gate = "same(FileAccess.file_exists(ProjectSettings.globalize_path('res://gate.txt')), true)"
    gated = suite(runner, {"test_gate": gate.replace("'", '"'), **rest})
    where = project("gate", runner, {**files, "test/test_red.gd": gated})
    journal = WORK / "gate.journal"
    journal.unlink(missing_ok=True)
    more = [FLAG, "--resume", str(journal)]
    run(where, runner, ["score.gd"], *more, quiet=True)
    (where / "gate.txt").write_text("open", encoding="utf-8")
    code, out, _, _ = run(where, runner, ["score.gd"], *more)
    check("exit 2", code == 2, code)

    merged(runner, clean, ref)


def killed(where: Path, runner: str, more: list[str], ready) -> None:
    with (WORK / "killed.log").open("wb") as out:
        process = subprocess.Popen(
            argv(where, runner, ["score.gd"], *more), stdout=out, stderr=out, cwd=where
        )
        deadline = time.monotonic() + 300
        while not ready() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        if WINDOWS:
            one = ["taskkill", "/F", "/PID", str(process.pid)]  # as Task Manager does
            subprocess.run(one, capture_output=True)
        else:
            process.send_signal(signal.SIGKILL)
        process.wait(60)
    time.sleep(6)
    note(f"      Godot processes 6s after the kill: {len(godots())}")


def merged(runner: str, where: Path, ref: Verdicts) -> None:
    case(
        "2f shards: loaded map, own map, a killed and resumed slice, then merge-reports",
        "the merged report equals an unsharded run's, key for key; bad sets refused with exit 2",
    )
    cover = ["--coverage-analysis", "per-file"]
    _, _, off, whole = run(where, runner, ["score.gd"], *cover, quiet=True)
    same("per-file against off", off, ref, loose=True)
    saved = WORK / "shards.json"
    saved.unlink(missing_ok=True)
    run(where, runner, ["score.gd"], *cover, "--save-baseline", str(saved), quiet=True)
    parts = []
    for k, more in (
        ("1/3", ["--load-baseline", str(saved)]),
        ("2/3", ["--jobs", "2"]),
        ("3/3", ["--load-baseline", str(saved), "--jobs", "2", "--resume", str(WORK / "s.j")]),
    ):
        if k == "3/3":
            (WORK / "s.j").unlink(missing_ok=True)
            killed(where, runner, [*cover, "--shard", k, *more], stops.Lines(WORK / "s.j", 3))
        _, _, _, data = run(where, runner, ["score.gd"], *cover, "--shard", k, *more, quiet=True)
        parts.append(WORK / f"part-{k[0]}.json")
        parts[-1].write_text(json.dumps(data), encoding="utf-8")
    full = WORK / "whole.json"
    full.write_text(json.dumps(whole), encoding="utf-8")
    out = WORK / "merged.json"
    out.unlink(missing_ok=True)
    a, b, c = map(str, parts)
    code, _ = shot(WORK, "merge-reports", c, a, b, "--json", str(out))
    check("merge: exit 0", code == 0, code)
    got = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    check("merged equals the whole run", got == whole, first_difference(got, whole))
    for what, given in (("missing", [a, b]), ("twice", [a, b, b, c]), ("whole", [str(full)])):
        bad = WORK / "bad.json"
        code, _ = shot(WORK, "merge-reports", *given, "--json", str(bad))
        check(f"{what}: exit 2, nothing written", code == 2 and not bad.exists(), code)
    run(where, runner, ["score.gd"], "--shard", "3/3", quiet=True)
    other = str(WORK / "report.json")
    code, _ = shot(WORK, "merge-reports", a, b, other, "--json", str(WORK / "bad.json"))
    check("other settings: exit 2", code == 2, code)


def first_difference(a: object, b: object, at: str = "") -> str:
    if a == b:
        return ""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in [*a, *b]:
            if a.get(key) != b.get(key):
                return first_difference(a.get(key), b.get(key), f"{at}/{key}")
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for index, (x, y) in enumerate(zip(a, b, strict=True)):
            if x != y:
                return first_difference(x, y, f"{at}/{index}")
    return f"{at}: {str(a)[:150]} != {str(b)[:150]}"


HELD = "class Held:\n    var value: int\n\n    func _init(v: int) -> void:\n        value = v\n"


def rows(runner: str) -> None:
    """Rows that change each run, or that come from a constant or a member."""
    ticks = "[[[10, Time.get_ticks_usec()], false], [[11, Time.get_ticks_usec()], true]]"
    held = "[[Held.new(10), false], [Held.new(11), true]]"
    fixed = "[[10, false], [11, true]]"
    make = "\n\nstatic func rows() -> Array:\n    return {}\n"
    shapes = [  # name, script head, what the test's rows are given as, the value checked
        ("inline, clock", "", ticks, "{}[0]"),
        ("inline, objects", "", held, "{}.value"),
        ("a function, clock", make.format(ticks), "rows()", "{}[0]"),
        ("a function, objects", make.format(held), "rows()", "{}.value"),
        ("a constant", f"\nconst ROWS := {fixed}\n", "ROWS", "{}"),
        ("a member", f"\nvar some_rows := {fixed}\n", "some_rows", "{}"),
        ("a member, clock", f"\nvar some_rows := {ticks}\n", "some_rows", "{}[0]"),
        (
            "a static member, objects",
            f"\nstatic var some_rows := {held}\n",
            "some_rows",
            "{}.value",
        ),
    ]
    base = project(
        "rows-ref", runner, {"limits.gd": LIMITS, "test/test_a.gd": suite(runner, BASIC)}
    )
    _, _, ref, _ = run(base, runner, ["limits.gd"], quiet=True)
    table(ref)
    for index, (what, head, given, value) in enumerate(shapes):
        case(f"3 {what}", "green, green per-file and red suite: all as with plain tests")
        if runner == "gut":
            name = f"test_rows(p=use_parameters({given}))"
            body = f"same(Limits.over({value.format('p[0]')}), p[1])"
        else:
            name = f"test_rows(v: Variant, want: bool, test_parameters := {given})"
            body = f"same(Limits.over({value.format('v')}), want)"
        tests = {name: body, "test_add": BASIC["test_add"]}
        files = {"limits.gd": LIMITS, "test/test_a.gd": suite(runner, tests, HELD + head)}
        green = project(f"rows-{index}", runner, files)
        bad = suite(runner, {"test_no": "same(1, 2)", name: "same(1, 2)"}, HELD + head)
        red = project(f"rows-red-{index}", runner, {**files, "test/test_b.gd": bad})
        _, _, got, _ = run(green, runner, ["limits.gd"], quiet=True)
        same(f"{what}: green", got, ref)
        more = ["--coverage-analysis", "per-file", "--jobs", "2"]
        _, _, got, _ = run(green, runner, ["limits.gd"], *more, quiet=True)
        same(f"{what}: green, per-file", got, ref, loose=True)
        _, _, got, data = run(red, runner, ["limits.gd"], FLAG, quiet=True)
        same(f"{what}: red", got, ref)
        note(f"      left out: {(data.get('config') or {}).get('knownFailingTests')}")
        journal = WORK / f"rows-{index}.journal"
        journal.unlink(missing_ok=True)
        run(red, runner, ["limits.gd"], FLAG, "--resume", str(journal), quiet=True)
        kept = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
        journal.write_text("\n".join(kept[:-3]) + "\n", encoding="utf-8", newline="\n")
        code, _, got, _ = run(red, runner, ["limits.gd"], FLAG, "--resume", str(journal))
        same(f"{what}: red, resumed", got, ref)


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    env_without_summary()
    groups = {
        "console": console,
        "paths": paths,
        "combos": combos,
        "rows": rows,
        "held": held,
        "litter": litter,
        "since": since,
    }
    groups[sys.argv[1]](sys.argv[2])
    finish()
