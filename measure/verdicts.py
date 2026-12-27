"""Save folders, new mutants, idle test files: `python measure/verdicts.py <group> <runner>`."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

from lib import (
    DATA,
    FIXTURES,
    GODOT,
    WORK,
    Verdicts,
    case,
    check,
    count,
    env_without_summary,
    finish,
    leftovers,
    note,
    project,
    run,
    same,
    suite,
    table,
    tabs,
)

HELD = {
    "test_mine": (
        "var mine := str(OS.get_process_id())\n"
        'var out := FileAccess.open("user://owner.txt", FileAccess.WRITE)\n'
        "out.store_string(mine)\n"
        "out.close()\n"
        "OS.delay_msec(1500)\n"
        'same(FileAccess.get_file_as_string("user://owner.txt"), mine)'
    )
}
#: Nothing calls this, so every mutant must survive. A kill is one worker breaking another's test.
INERT = tabs("""
class_name Inert
extends RefCounted


static func a(x: int, y: int) -> bool:
    return x > y && y < 3


static func b(x: bool, y: bool) -> bool:
    return !x || y
""")
SHARES = tabs("""
extends SceneTree


func _initialize() -> void:
    var mine := str(OS.get_process_id())
    var out := FileAccess.open("user://owner.txt", FileAccess.WRITE)
    out.store_string(mine)
    out.close()
    OS.delay_msec(3000)
    quit(0 if FileAccess.get_file_as_string("user://owner.txt") == mine else 7)
""")
ON = "config/use_custom_user_dir=true\n"


def folders(runner: str) -> None:
    app = "[application]\n\n"
    named = 'config/custom_user_dir_name="{}"\n'
    nested = "Studio One/Shared D"
    tag = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
    shapes = {
        "SharedA": ("", {"override.cfg": app + ON + named.format("SharedA")}),
        "SharedB": (
            ON + named.format("Plain"),
            {"override.cfg": app + f'config/custom_user_dir_name.{tag}="SharedB"\n'},
        ),
        "SharedC": (
            'config/project_settings_override="res://extra.cfg"\n',
            {"extra.cfg": app + ON + named.format("SharedC")},
        ),
        nested: ("", {"override.cfg": app + ON + named.format(nested)}),
        "SharedE": (
            'config/description="A game.\n[not a section]\n"\n' + ON + named.format("Plain"),
            {"override.cfg": 'application/config/custom_user_dir_name="SharedE"\n'},
        ),
    }
    for index, (folder, (settings, extra)) in enumerate(shapes.items()):
        case(
            f"6 save folder {folder!r}",
            "two workers: all survive, the project's folder untouched; one worker: the same",
        )
        files = {"inert.gd": INERT, "test/test_mine.gd": suite(runner, HELD), "shares.gd": SHARES}
        where = project(f"folder-{index}", runner, {**files, **extra}, settings)
        own = DATA / folder
        shutil.rmtree(own, ignore_errors=True)
        _, _, two, _ = run(where, runner, ["inert.gd"], "--jobs", "2")
        check("jobs 2: every mutant survives", set(count(two)) == {"Survived"}, count(two))
        check("jobs 2: the project's folder was not used", not (own / "owner.txt").exists())
        more = ["--jobs", "2", "--coverage-analysis", "per-file"]
        _, _, cover, _ = run(where, runner, ["inert.gd"], *more, quiet=True)
        same("jobs 2 per-file against jobs 2", cover, two, loose=True)
        _, _, one, _ = run(where, runner, ["inert.gd"], quiet=True)
        same("jobs 2 against jobs 1", two, one)
        check("control: jobs 1 does use it", (own / "owner.txt").exists(), own.name)
        copy = WORK / f"folder-{index}-copy"
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(where, copy)
        base = [GODOT, "--headless", "-s", "res://shares.gd", "--path"]
        first = subprocess.Popen([*base, str(where)])
        time.sleep(1)
        second = subprocess.Popen([*base, str(copy)])
        codes = first.wait(60), second.wait(60)
        check("control: two plain copies do collide", 7 in codes, codes)
        check("nothing left behind", not leftovers(), leftovers())


OPS = {
    "test_both": "same(Ops.both(true, true), true)\nsame(Ops.both(true, false), false)",
    "test_either": "same(Ops.either(false, true), true)\nsame(Ops.either(false, false), false)",
    "test_opposite": "same(Ops.opposite(true), false)",
    "test_tight": "same(Ops.tight(true, false), true)\nsame(Ops.tight(false, false), false)",
    "test_glued": "same(Ops.glued(true), false)",
    "test_nested": "same(Ops.nested(true, true, false), false)\n"
    "same(Ops.nested(true, false, false), true)\nsame(Ops.nested(true, true, true), true)",
    "test_mixed": "same(Ops.mixed(true, false, true), true)\n"
    "same(Ops.mixed(false, true, true), false)",
    "test_twice": "same(Ops.twice(true), true)",
    "test_spaced": "same(Ops.spaced(false), true)",
    "test_words": "same(Ops.words_then_mark(true), true)",
    "test_branch": "same(Ops.branch(false, true), 1)\nsame(Ops.branch(true, false), 2)\n"
    "same(Ops.branch(true, true), 3)",
    "test_pick": "same(Ops.pick(true), 20)\nsame(Ops.pick(false), 10)",
    "test_absent": "same(Ops.absent(1, [1, 2]), false)",
    "test_differs": "same(Ops.differs(1, 1), false)",
    "test_filled": 'same(Ops.filled("a"), true)',
    "test_loops": "same(Ops.loops(4), 4)",
    "test_lambda": "same(Ops.by_lambda([-1, 0, 3, 5]), 2)",
    "test_listed": "same(Ops.listed(true, false), [false, true])",
    "test_line": "same(Ops.broken_line(false, false), true)\n"
    "same(Ops.broken_line(false, true), false)",
    "test_matched": "same(Ops.matched(false, 1), 11)\nsame(Ops.matched(true, 1), 12)",
    "test_defaulted": "same(Ops.defaulted(), true)",
}
CONV = {
    "test_items": "same(Conv.no_items([1]), false)\nsame(Conv.no_items([]), true)",
    "test_count": "same(Conv.no_count(0), true)",
    "test_label": 'same(Conv.no_label(""), true)',
    "test_object": "same(Conv.no_object(null), true)",
    "test_stored": "same(Conv.stored([]), 1)",
    "test_inferred": "same(Conv.inferred([]), 1)",
    "test_guarded": "same(Conv.guarded([]), 1)\nsame(Conv.guarded([1]), 2)",
    "test_loose": "same(Conv.loose([]), 1)",
}
PROPS = {
    "test_level": "var p := Props.new()\np.watch()\np.level = 5\nsame(p.level, 5)\n"
    "same(p.moves, [5])\np.level = -2\nsame(p.level, 5)\nsame(p.writes, 1)\nsame(p.moves, [5])",
    "test_doubled": "var p := Props.new()\nsame(p.doubled, 4)\np.doubled = 60\n"
    "same(p.doubled, 100)",
    "test_free": 'var p := Props.new()\np.free_form = "x"\nsame(p.free_form, "x")\n'
    "same(p.writes, 1)",
    "test_label": 'var p := Props.new()\np.label = "z"\nsame(p.label, "L10")',
    "test_branchy": "var p := Props.new()\nsame(p.branchy, 0)\np.writes = 4\nsame(p.branchy, 1)",
    "test_routed": "var p := Props.new()\np.routed = 3\nsame(p.routed, 4)",
    "test_cached": "var p := Props.new()\nsame(p.cached.size(), 1)",
    "test_guarded": "var p := Props.new()\np.guarded_flag = true\nsame(p.writes, 0)\n"
    "p.guarded_flag = false\nsame(p.writes, 100)\nsame(p.guarded_flag, false)",
    "test_shared": "Props.shared = 4\nsame(Props.shared, 5)",
    "test_inner": "var q := Props.Inner.new()\nq.power = 20.0\nsame(q.power, 9.0)",
}


def oracle_files(target: str, tests: dict[str, str]) -> dict[str, str]:
    """The same checks as a plain script with no test framework: exit 0 all pass, 1 not, 2 the
    target does not load."""
    calls = "\n".join(f"\tif {name}() != true:\n\t\treturn 1" for name in tests)
    bodies = "\n\n".join(
        f"func {name}():\n\tgood = true\n"
        + "\n".join("\t" + line for line in body.split("\n"))
        + "\n\treturn good\n"
        for name, body in tests.items()
    )
    main = tabs("""
extends SceneTree


func _initialize() -> void:
    var script = load("res://TARGET")
    if script == null or not script.can_instantiate():
        quit(2)
        return
    var answer = load("res://oracle_checks.gd").new().all()
    quit(answer if answer is int else 1)
""")
    return {
        "oracle.gd": main.replace("TARGET", target),
        "oracle_checks.gd": (
            "extends RefCounted\n\nvar good := true\n\n\nfunc same(a, b) -> void:\n"
            "\tif typeof(a) != typeof(b) or a != b:\n\t\tgood = false\n\n\n"
            f"func all():\n{calls}\n\treturn 0\n\n\n{bodies}"
        ),
    }


def oracle(where: Path) -> str:
    try:
        done = subprocess.run(
            [GODOT, "--headless", "-s", "res://oracle.gd", "--path", str(where)],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return "Timeout"
    names = {0: "Survived", 1: "Killed", 2: "CompileError"}
    other = f"exit {done.returncode}: {done.stderr[-300:]}"
    return names.get(done.returncode, other)


def operators(runner: str) -> None:
    for name, tests in (("ops", OPS), ("conv", CONV), ("props", PROPS)):
        case(
            f"8 {name}.gd",
            "each verdict equals running that mutant by hand with no test framework; no deleted "
            "statement fails to compile; only conv.gd may hold CompileError (a dropped ! where "
            "Array, String or Object cannot become bool)",
        )
        source = (FIXTURES / f"{name}.gd").read_text(encoding="utf-8")
        files = {f"{name}.gd": source, f"test/test_{name}.gd": suite(runner, tests)}
        where = project(name, runner, files)
        _, _, off, _ = run(where, runner, [f"{name}.gd"], "--timeout", "40")
        checks = oracle_files(f"{name}.gd", tests)
        hand = project(f"{name}-hand", runner, {f"{name}.gd": source, **checks})
        subprocess.run([GODOT, "--headless", "--import", "--path", str(hand)], capture_output=True)
        check("the unmutated file passes by hand", oracle(hand) == "Survived", oracle(hand))
        lines = source.splitlines(keepends=True)
        byhand: Verdicts = {}
        for key in off:
            _, line, col, old, new = key
            text = lines[line - 1]
            changed = text[: col - 1] + new + text[col - 1 + len(old) :]
            mutated = "".join([*lines[: line - 1], changed, *lines[line:]])
            (hand / f"{name}.gd").write_text(mutated, encoding="utf-8", newline="\n")
            byhand[key] = (oracle(hand), "")
        table(off)
        same(f"{name}: gdmutant against by hand", off, byhand)
        broken = [k for k, (s, _) in off.items() if s in ("CompileError", "RuntimeError")]
        note(f"      not scored: {broken}")
        check("no deleted statement fails to compile", not [k for k in broken if k[4] == "pass"])
        check("only conv.gd has mutants with no score", name == "conv" or not broken, broken)
        more = ["--timeout", "40", "--coverage-analysis", "per-file", "--coverage-self-check"]
        _, _, cover, _ = run(where, runner, [f"{name}.gd"], *more, "all")
        same(f"{name}: per-file against off", cover, off, loose=True)
        note(f"      off {count(off)} per-file {count(cover)}")


IDLE = tabs("""
class_name Idle
extends RefCounted


static func by_member(v: int) -> int:
    return v + 1


static func by_init(v: int) -> int:
    return v + 2


static func by_both(v: int) -> int:
    return v + 3


static func by_hook(v: int) -> int:
    return v + 4


static func by_none(v: int) -> int:
    return v + 5
""")


def files_with_no_tests(runner: str) -> None:
    case(
        "1 and 2 test files that run nothing, a pre-run hook, per-file",
        "exit 0, no errors, every verdict as with coverage off, a self-check of all passes",
    )
    reach = (
        "var seen: int = Idle.by_member(1) + Idle.by_both(1)\n\n\n"
        "func _init() -> void:\n    Idle.by_init(1)\n"
    )
    never = {"test_never": "same(Idle.by_member(1), 2)"}
    tests = {"test/test_live.gd": suite(runner, {"test_both": "same(Idle.by_both(1), 4)"})}
    if runner == "gut":
        skip = reach + '\n\nfunc should_skip_script():\n    return "not today"\n'
        tests["test/test_skips.gd"] = suite(runner, never, skip)
        tests["test/test_empty.gd"] = suite(runner, {}, reach)
        tests["test/test_pending.gd"] = suite(runner, {"test_later": 'pending("later")'}, reach)
        tests[".gutconfig.json"] = '{"pre_run_script": "res://hook.gd"}\n'
        tests["hook.gd"] = "extends GutHookScript\n\n\nfunc run() -> void:\n\tIdle.by_hook(1)\n"
    else:
        skip = 'func before(do_skip := true, skip_reason := "not today") -> void:\n    pass\n'
        tests["test/test_skips.gd"] = suite(runner, never, reach + "\n\n" + skip)
        tests["test/test_empty.gd"] = suite(runner, {}, reach)
        later = {'test_later(do_skip := true, skip_reason := "later")': "same(1, 2)"}
        tests["test/test_later.gd"] = suite(runner, later, reach)
    where = project("idle", runner, {"idle.gd": IDLE, **tests})
    _, _, off, _ = run(where, runner, ["idle.gd"])
    table(off)
    for more in (["--coverage-self-check", "0"], ["--coverage-self-check", "all"], ["--jobs", "2"]):
        code, _, got, _ = run(where, runner, ["idle.gd"], "--coverage-analysis", "per-file", *more)
        shown = " ".join(more)
        check(f"{shown}: exit 0", code == 0, code)
        same(f"per-file {shown} against off", got, off, loose=True)
        covered = {k[1] for k, (s, _) in got.items() if s != "NoCoverage"}
        note(f"      lines with coverage: {sorted(covered)}")


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    env_without_summary()
    groups = {"folders": folders, "operators": operators, "idle": files_with_no_tests}
    groups[sys.argv[1]](sys.argv[2])
    finish()
