"""Try #638, #640 and #631 on two installed versions. Measurement branch only, never merged.

EXPECTED, written before the first run. `twice`, `late` and `never` are functions of logic.gd.

#638  One test passes without markers and fails with them, then would reach `late`.
      0.1.12, per-file and all: exit 1, "not every test passed in the marker run", no report.
      0.1.13, per-file: exit 0, names res://test/test_style.gd, "Every mutant runs those files too",
        "no coverage: not reported" in the console and the job summary, no NoCoverage mutant,
        `twice` and `late` all Killed, `never` all Survived.
      0.1.13, all: the same verdicts, with "Every mutant runs the whole suite".
      0.1.13, off: the same verdicts, so going on changed none of them.
#640  test_a.gd calls `late` only if test_b.gd ran before it. Files run in name order (Windows).
      0.1.12, per-file: exit 0, `late` all NoCoverage.
      0.1.13, per-file: exit 0, `late` all Survived (the whole suite runs a before b, so no test
        catches them).
      Both: `twice` all Killed, `never` all NoCoverage. With all: `late` all NoCoverage.
#631  11 test files fail only with markers, and an autoload logs a script error.
      0.1.12, per-file: exit 1, names both problems, and no "Failed in:".
      0.1.13, per-file: exit 1, names both problems, and "Failed in:" with the first 10 files in
        order, then "and 1 more".

Usage: triggers.py <base project> <old gdmutant> <new gdmutant> <godot> <case>...
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

LOGIC = """class_name Logic


static func twice(n: int) -> int:
\treturn n * 2


static func late(n: int) -> int:
\treturn n + 3


static func never(n: int) -> bool:
\treturn n > 5
"""
LINES = {5: "twice", 9: "late", 13: "never"}
HEAD = "extends GdUnitTestSuite\n\n\n"
PLAIN = HEAD + "func test_twice() -> void:\n\tassert_int(Logic.twice(4)).is_equal(8)\n"
STYLE = (
    HEAD
    + """func test_no_semicolons_then_late() -> void:
\tvar source := FileAccess.get_file_as_string("res://logic.gd")
\tassert_bool(source.contains(";")).is_false()
\tif source.contains(";"):
\t\treturn
\tassert_int(Logic.late(1)).is_equal(4)
"""
)
ORDER_A = PLAIN + ('\tif Engine.has_meta("b_ran"):\n\t\tassert_int(Logic.late(1)).is_equal(4)\n')
ORDER_B = PLAIN + '\tEngine.set_meta("b_ran", true)\n'
NOISY = """extends Node


func _ready() -> void:
\tvar missing: Variant = null
\tmissing.size()
"""

base, old, new, godot = (str(Path(a).resolve()) for a in sys.argv[1:5])
VERSIONS = {"0.1.12": old, "0.1.13": new}
bad = []


def check(ok, what):
    print(("  ok    " if ok else "  WRONG ") + what)
    if not ok:
        bad.append(what)


def project(name, tests, autoload=None):
    where = Path("triggers") / name
    shutil.copytree(base, where, ignore=shutil.ignore_patterns("test", "gut_test", "harness"))
    (where / "turn_order.gd").unlink()
    files = {"logic.gd": LOGIC, **{f"test/{n}.gd": t for n, t in tests.items()}}
    if autoload:
        files["noisy.gd"] = autoload
        settings = where / "project.godot"
        text = settings.read_text(encoding="utf-8")
        settings.write_text(text + '\n[autoload]\n\nNoisy="*res://noisy.gd"\n', encoding="utf-8")
    for path, text in files.items():
        (where / path).parent.mkdir(exist_ok=True)
        (where / path).write_text(text, encoding="utf-8", newline="\n")
    return where


def run(case, version, mode, tests, autoload=None):
    """Exit code, all output, the job summary, and each function's statuses (None: no report)."""
    name = f"{case}-{version}-{mode}"
    where = project(name, tests, autoload)
    report, summary = Path("triggers") / f"{name}.json", Path("triggers") / f"{name}.md"
    done = subprocess.run(
        [
            VERSIONS[version],
            "run",
            str(where / "logic.gd"),
            *("--project", str(where), "--runner", "gdunit4", "--godot", godot),
            *("--coverage-analysis", mode, "--report", "step-summary", "--json", str(report)),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary.resolve())},
    )
    out = done.stdout + done.stderr
    print(f"\n===== {name}: exit {done.returncode}\n{out}")
    statuses = None
    if report.is_file():
        statuses = {f: [] for f in LINES.values()}
        for data in json.loads(report.read_text(encoding="utf-8"))["files"].values():
            for m in data["mutants"]:
                statuses[LINES[m["location"]["start"]["line"]]].append(m["status"])
        print("statuses:", statuses)
    return done.returncode, out, summary.read_text("utf-8") if summary.is_file() else "", statuses


def verdicts(label, statuses, **expected):
    for function, status in expected.items():
        got = (statuses or {}).get(function)
        check(bool(got) and set(got) == {status}, f"{label}: {function} is all {status}, got {got}")


def case_638():
    tests = {"test_plain": PLAIN, "test_style": STYLE}
    wanted = {"twice": "Killed", "late": "Killed", "never": "Survived"}
    seen = {}
    for mode in ("per-file", "all"):
        code, out, _, statuses = run("638", "0.1.12", mode, tests)
        check(code == 1 and statuses is None, f"0.1.12 {mode}: stops with exit 1 and no report")
        check("not every test passed in the marker run" in out, f"0.1.12 {mode}: says why")
        code, out, summary, statuses = run("638", "0.1.13", mode, tests)
        flat = " ".join(out.split())
        check(code == 0, f"0.1.13 {mode}: exit 0")
        check("failed in the marker run, in res://test/test_style.gd." in flat, f"{mode}: the file")
        cost = "those files too" if mode == "per-file" else "the whole suite"
        check(f"Every mutant runs {cost}" in flat, f"0.1.13 {mode}: every mutant runs {cost}")
        check("no coverage: not reported" in out, f"0.1.13 {mode}: console says not reported")
        check("No coverage: not reported" in summary, f"0.1.13 {mode}: job summary says so too")
        verdicts(f"0.1.13 {mode}", statuses, **wanted)
        seen[mode] = statuses
    code, _, _, statuses = run("638", "0.1.13", "off", tests)
    check(code == 0, "0.1.13 off: exit 0")
    verdicts("0.1.13 off", statuses, **wanted)
    check(seen["per-file"] == seen["all"] == statuses, "0.1.13: same verdicts in all three modes")


def case_640():
    tests = {"test_a": ORDER_A, "test_b": ORDER_B}
    for version, late in (("0.1.12", "NoCoverage"), ("0.1.13", "Survived")):
        code, _, _, statuses = run("640", version, "per-file", tests)
        check(code == 0, f"{version} per-file: exit 0")
        wanted = {"twice": "Killed", "late": late, "never": "NoCoverage"}
        verdicts(f"{version} per-file", statuses, **wanted)
        code, _, _, statuses = run("640", version, "all", tests)
        check(code == 0, f"{version} all: exit 0")
        verdicts(f"{version} all", statuses, **{**wanted, "late": "NoCoverage"})


def case_631():
    tests = {f"test_s{n:02}": STYLE for n in range(1, 12)}
    listed = ", ".join(f"res://test/test_s{n:02}.gd" for n in range(1, 11))
    for version in VERSIONS:
        code, out, _, statuses = run("631", version, "per-file", tests, NOISY)
        flat = " ".join(out.split())
        check(code == 1 and statuses is None, f"{version}: stops with exit 1 and no report")
        check("not every test passed in the marker run" in flat, f"{version}: names the tests")
        check("holds a runtime error" in flat, f"{version}: names the separate problem")
        if version == "0.1.12":
            check("Failed in:" not in flat, "0.1.12: names no file")
        else:
            check(f"Failed in: {listed} and 1 more" in flat, "0.1.13: 10 files, then 1 more")


Path("triggers").mkdir()
for wanted_case in sys.argv[5:]:
    {"638": case_638, "640": case_640, "631": case_631}[wanted_case]()
print(f"\n{len(bad)} unexpected result(s)")
for what in bad:
    print("WRONG:", what)
sys.exit(bool(bad))
