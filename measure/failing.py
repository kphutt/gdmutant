"""A suite that is already red, with --allow-failing-tests: `python measure/failing.py <runner>`."""

from __future__ import annotations

import sys

from lib import (
    WORK,
    case,
    check,
    count,
    env_without_summary,
    finish,
    git,
    note,
    project,
    run,
    same,
    suite,
    table,
    tabs,
)

SCORE = tabs("""
class_name Score
extends RefCounted


static func is_high(v: int) -> bool:
    return v > 10


static func bonus(v: int) -> int:
    return v + 5


static func broken(v: int) -> int:
    return v * 2


static func only_red(v: int) -> bool:
    return v > 4


static func mixed(v: int) -> int:
    return v - 1


static func unused(v: int) -> bool:
    return v < 3
""")

GOOD = {
    "test_high": "same(Score.is_high(10), false)\nsame(Score.is_high(11), true)",
    "test_bonus": "same(Score.bonus(1), 6)",
}
MIXED = {"test_mixed": "same(Score.mixed(4), 3)"}
#: broken(3) is 6, and the mutant that makes it 9 turns this red test green. The flaky one fails
#: on its first run, passes on its second, and so on.
RED = {
    "test_broken": "same(Score.broken(3), 9)",
    "test_only_red": "same(Score.only_red(5), false)",
    "test_flaky": (
        'var path := "user://turn.txt"\n'
        "var odd := FileAccess.file_exists(path)\n"
        "if odd:\n"
        "    DirAccess.remove_absolute(path)\n"
        "else:\n"
        "    FileAccess.open(path, FileAccess.WRITE).store_string(str(1))\n"
        "same(odd, true)"
    ),
}

CLIMB = tabs("""
class_name Climb
extends RefCounted


static func up(n: int) -> int:
    var i := 0
    while i < n:
        i += 1
    return i


static func fill(n: int) -> int:
    var parts: Array = []
    var left := n
    while left > 0:
        var block := PackedByteArray()
        block.resize(16 * 1048576)
        block.fill(1)
        parts.append(block)
        OS.delay_msec(10)
        left -= 1
    return parts.size()
""")
CLIMB_TESTS = {"test_up": "same(Climb.up(3), 3)", "test_fill": "same(Climb.fill(3), 3)"}
FLAG = "--allow-failing-tests"


def skipped(runner: str) -> dict[str, str]:
    if runner == "gut":
        return {"test_later": 'pending("later")'}
    return {'test_later(do_skip := true, skip_reason := "later")': "same(1, 2)"}


def failing(runner: str) -> None:
    rest = {**MIXED, **skipped(runner)}
    files = {"score.gd": SCORE, "test/test_good.gd": suite(runner, GOOD)}
    red = project("red", runner, {**files, "test/test_red.gd": suite(runner, {**RED, **rest})})
    clean = project("clean", runner, {**files, "test/test_red.gd": suite(runner, rest)})

    case("3a red suite without the option", "exit 1, no report, names test_red.gd and the option")
    code, out, found, _ = run(red, runner, ["score.gd"])
    check("refused with exit 1", code == 1 and not found, code)
    check("names the file and the option", "test_red" in out and FLAG in out)

    case("3b reference", "the same tests less the failing ones, option off")
    _, _, ref, _ = run(clean, runner, ["score.gd"])
    table(ref)

    case("3c option on", "every verdict as in 3b; broken, only_red and flaky tests listed")
    code, _, on, data = run(red, runner, ["score.gd"], FLAG)
    table(on)
    check("exit 0", code == 0, code)
    same("option on against reference", on, ref)
    known = [str(x) for x in (data.get("config") or {}).get("knownFailingTests", [])]
    note(f"      left out: {known}")
    left = sorted(n for n in RED if any(n in k for k in known))
    check("exactly the three red tests are listed", left == sorted(RED) and len(known) == 3)

    case("3d option on, suite green", "same as without the option")
    _, _, green, _ = run(clean, runner, ["score.gd"], FLAG, quiet=True)
    same("green suite, option on", green, ref)

    case("3e option on, --jobs 2", "every verdict as in 3b")
    _, _, two, _ = run(red, runner, ["score.gd"], FLAG, "--jobs", "2")
    same("--jobs 2 against reference", two, ref)

    case("3f per-file, all, shard, saved baselines", "each refused with exit 2 and a reason")
    for more in (
        ["--coverage-analysis", "per-file"],
        ["--coverage-analysis", "all"],
        ["--shard", "1/2"],
        ["--save-baseline", str(WORK / "x.json")],
        ["--load-baseline", str(WORK / "x.json")],
    ):
        code, out, _, _ = run(red, runner, ["score.gd"], FLAG, *more)
        check(f"{more[0]} refused with exit 2", code == 2 and "cannot be combined" in out, code)

    case("3h --resume with the option", "a journal cut short is finished, and agrees with 3b")
    journal = WORK / "red.journal"
    journal.unlink(missing_ok=True)
    more = [FLAG, "--resume", str(journal)]
    run(red, runner, ["score.gd"], *more, quiet=True)
    kept = journal.read_text(encoding="utf-8").splitlines()
    note(f"      {len(kept)} journal lines, the second: {kept[1][:200]}")
    journal.write_text("\n".join(kept[: len(kept) - 6]) + "\n", encoding="utf-8", newline="\n")
    _, _, again, _ = run(red, runner, ["score.gd"], *more)
    same("resumed against reference", again, ref)

    case("3g --since", "only the changed lines' mutants, each verdict as in 3b")
    full = (red / "score.gd").read_text(encoding="utf-8")
    old = full.replace("v > 10", "v > 9").replace("v > 4", "v > 3")
    (red / "score.gd").write_text(old, encoding="utf-8", newline="\n")
    git(red, "init", "-q")
    git(red, "add", "-A")
    git(red, "commit", "-q", "-m", "one")
    (red / "score.gd").write_text(full, encoding="utf-8", newline="\n")
    git(red, "commit", "-q", "-a", "-m", "two")
    lines = {n for n, x in enumerate(full.splitlines(), 1) if "v > 10" in x or "v > 4" in x}
    part = {k: v for k, v in ref.items() if k[1] in lines}
    _, _, since, _ = run(red, runner, ["score.gd"], FLAG, "--since", "HEAD~1")
    same("--since against that part of the reference", since, part)
    _, _, since2, _ = run(red, runner, ["score.gd"], FLAG, "--since", "HEAD~1", "--jobs", "2")
    same("--since --jobs 2 against the same", since2, part)

    odd(runner)
    hang(runner)


def odd(runner: str) -> None:
    case(
        "3i tests with parameters, and a script error",
        "a red parameter row or an erroring test is left out; the rest still catch mutants",
    )
    rows = "[[10, false], [11, true]]"
    bad_rows = "[[10, true], [11, true]]"
    if runner == "gut":
        good_p = {f"test_rows(p=use_parameters({rows}))": "same(Score.is_high(p[0]), p[1])"}
        bad_p = {f"test_bad_rows(p=use_parameters({bad_rows}))": "same(Score.is_high(p[0]), p[1])"}
    else:
        sig = "(v: int, want: bool, test_parameters := {})"
        good_p = {"test_rows" + sig.format(rows): "same(Score.is_high(v), want)"}
        bad_p = {"test_bad_rows" + sig.format(bad_rows): "same(Score.is_high(v), want)"}
    error = {"test_error": "var nothing = null\nsame(nothing.missing(), Score.mixed(1))"}
    after = {"test_bonus": "same(Score.bonus(1), 6)"}
    base = {"score.gd": SCORE, "test/test_a.gd": suite(runner, {**good_p, **after})}
    clean = project("odd-clean", runner, base)
    _, _, ref, _ = run(clean, runner, ["score.gd"], quiet=True)
    for name, extra in (("rows", bad_p), ("error", error)):
        red = project(
            f"odd-{name}",
            runner,
            {**base, "test/test_b.gd": suite(runner, {**extra, "test_tail": "same(1, 1)"})},
        )
        code, _, on, data = run(red, runner, ["score.gd"], FLAG)
        note(f"      left out: {(data.get('config') or {}).get('knownFailingTests')}")
        check(f"{name}: exit 0", code == 0, code)
        same(f"{name} against reference", on, ref)


def hang(runner: str) -> None:
    case(
        "3j a hang and a memory stop with a red test",
        "Timeout without a red test; an error that says a known-failing test may be to blame with",
    )
    files = {"climb.gd": CLIMB, "test/test_climb.gd": suite(runner, CLIMB_TESTS)}
    clean = project("hang-clean", runner, files)
    red = project(
        "hang-red", runner, {**files, "test/test_red.gd": suite(runner, {"test_no": "same(1, 2)"})}
    )
    _, _, ref, _ = run(clean, runner, ["climb.gd"], "--timeout", "40")
    table(ref)
    _, _, on, _ = run(red, runner, ["climb.gd"], FLAG, "--timeout", "40")
    table(on)
    timeouts = {k for k, (s, _) in ref.items() if s == "Timeout"}
    check("the reference has hangs", len(timeouts) >= 4, count(ref))
    bad = {k: on.get(k) for k in timeouts if on.get(k, ("", ""))[0] != "RuntimeError"}
    check("each is an error with the option", not bad, bad or "")
    why = [on.get(k, ("", ""))[1] for k in timeouts]
    check("each reason names the doubt", all("known-failing test may be" in w for w in why))
    same(
        "all other verdicts",
        {k: v for k, v in on.items() if k not in timeouts},
        {k: v for k, v in ref.items() if k not in timeouts},
    )


LIMITS = tabs("""
class_name Limits
extends RefCounted

static var top := 10


static func over(v: int) -> bool:
    return v > 10


static func add(v: int) -> int:
    return v + 5
""")


def names(runner: str) -> None:
    """GdUnit4 only: it puts each row's values in the test's name."""
    sig = "test_rows(v: Variant, want: bool, test_parameters := {}, seed := 1)"
    plain = {"test_add": "same(Limits.add(1), 6)"}
    red = {"test_no": "same(1, 2)"}
    head = "class Held:\n    var value: int\n\n    func _init(v: int) -> void:\n        value = v\n"
    # GdUnit4 names an inline row by its source text (that passed in the second run), and a row a
    # function or member gives by str() of its values (GdUnitTestDiscoverer.gd, line 160). So the
    # third shape should lose its rows (a caught mutant reads as survived); the second only if
    # object ids differ between two runs; the fourth should read as error, "missing".
    shapes = {
        "function, fixed rows": ("[[10, false], [11, true]]", "same(Limits.over(v), want)"),
        "function, object rows": (
            "[[Held.new(10), false], [Held.new(11), true]]",
            "same(Limits.over(v.value), want)",
        ),
        "function, rows that differ each run": (
            "[[[10, Time.get_ticks_usec()], false], [[11, Time.get_ticks_usec()], true]]",
            "same(Limits.over(v[0]), want)",
        ),
        "function, rows read from the mutated file": (
            "[[Limits.top, false], [Limits.top + 1, true]]",
            "same(Limits.over(v), want)",
        ),
    }
    for index, (what, (rows, body)) in enumerate(shapes.items()):
        case(
            f"3k {what}",
            "with a red test and the option, every verdict as without the red test; a caught "
            "mutant may read as error, never as survived",
        )
        maker = f"\n\nstatic func rows() -> Array:\n    return {rows}\n"
        call = sig.format("rows()").replace(", seed := 1", "")
        tests = {call: body, **plain}
        files = {"limits.gd": LIMITS, "test/test_a.gd": suite(runner, tests, head + maker)}
        clean = project(f"names-{index}", runner, files)
        bad = suite(runner, {**red, call: "same(1, 2)"}, head + maker)
        both = project(f"names-red-{index}", runner, {**files, "test/test_b.gd": bad})
        _, _, ref, _ = run(clean, runner, ["limits.gd"], quiet=True)
        table(ref)
        _, _, on, data = run(both, runner, ["limits.gd"], FLAG)
        note(f"      left out: {(data.get('config') or {}).get('knownFailingTests')}")
        table(on)
        lost = [k for k, (s, _) in ref.items() if s == "Killed" and on[k][0] == "Survived"]
        check(f"{what}: no caught mutant reads as survived", bool(on) and not lost, lost)
        same(f"{what}: against the reference", on, ref)


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    env_without_summary()
    (names if sys.argv[2:] else failing)(sys.argv[1])
    finish()
