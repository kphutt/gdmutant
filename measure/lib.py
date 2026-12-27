"""Helpers for the check of unreleased features: build a small project, run gdmutant, compare."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
WORK = Path(tempfile.gettempdir()) / "unreleased-check"
WINDOWS = sys.platform == "win32"
#: On Windows the `godot` the setup step puts on PATH has no .exe, so the workflow names it.
NAMED = os.environ.get("CHECK_GODOT")
GODOT = NAMED or shutil.which("godot") or "godot"
if WINDOWS:
    DATA = Path(os.environ["APPDATA"])
elif sys.platform == "darwin":
    DATA = Path.home() / "Library" / "Application Support"
else:
    DATA = Path.home() / ".local" / "share"
#: What a stopped run ends with: Ctrl-Break on Windows, SIGTERM elsewhere.
STOPPED = 149 if WINDOWS else 143
FAILED: list[str] = []
sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # only here, not in gdmutant

Verdicts = dict[tuple[str, int, int, str, str], tuple[str, str]]


def tabs(text: str) -> str:
    """`text` with each four spaces as the tab GDScript uses."""
    return text.lstrip("\n").replace("    ", "\t")


def note(text: str) -> None:
    print(text, flush=True)


def case(name: str, expected: str) -> None:
    """Open a case, with what the changelog and docs say should happen."""
    note(f"\n=== CASE {name}\n    EXPECTED: {expected}")


def check(what: str, good: bool, detail: object = "") -> None:
    note(f"    {'ok  ' if good else 'BAD '} {what}" + (f" | {detail}" if detail != "" else ""))
    if not good:
        FAILED.append(what)


def finish() -> None:
    note(f"\n##### {len(FAILED)} unexpected: {FAILED}")
    sys.exit(1 if FAILED else 0)


def suite(runner: str, tests: dict[str, str], head: str = "") -> str:
    """A test script. `same(a, b)` in a body is that framework's equality assert."""
    base = "GutTest" if runner == "gut" else "GdUnitTestSuite"
    out = [f"extends {base}\n", tabs(head)]
    if runner == "gut":
        out.append("\nfunc same(a, b) -> void:\n\tassert_eq(a, b)\n")
    else:
        out.append("\nfunc same(a, b) -> void:\n\tassert_that(a).is_equal(b)\n")
    for name, body in tests.items():
        lines = "\n".join("\t" + line for line in tabs(body).rstrip("\n").split("\n"))
        signature = name if "(" in name else f"{name}()"
        out.append(f"\n\nfunc {signature} -> void:\n{lines}\n")
    return "\n".join(out)


def project(name: str, runner: str, files: dict[str, str], settings: str = "") -> Path:
    """A fresh project folder with `files` and the runner's addon."""
    where = WORK / name
    if where.exists():
        shutil.rmtree(where)
    where.mkdir(parents=True)
    addon = "gut" if runner == "gut" else "gdUnit4"
    shutil.copytree(REPO / "corpus/addons" / addon, where / "addons" / addon)
    (where / "project.godot").write_text(
        'config_version=5\n\n[application]\n\nconfig/name="check-'
        + name
        + '"\nconfig/features=PackedStringArray("4.4")\n'
        + settings,
        encoding="utf-8",
        newline="\n",
    )
    for path, text in files.items():
        (where / path).parent.mkdir(parents=True, exist_ok=True)
        (where / path).write_text(text, encoding="utf-8", newline="\n")
    return where


def git(where: Path, *args: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", *who, *args], cwd=where, check=True, stdout=subprocess.DEVNULL)


def argv(where: Path, runner: str, targets: list[str], *more: str) -> list[str]:
    paths = [str(where / t) for t in targets]
    base = [sys.executable, "-m", "gdmutant.cli", "run", *paths, "--project", str(where)]
    base += ["--godot", NAMED] if NAMED else []
    return [*base, "--runner", runner, "--tests", "res://test", "--progress", "plain", *more]


def run(
    where: Path, runner: str, targets: list[str], *more: str, quiet: bool = False
) -> tuple[int, str, Verdicts, dict]:
    """Run gdmutant. Returns the exit code, all output, each mutant's status, and the report."""
    report = WORK / "report.json"
    report.unlink(missing_ok=True)
    extra = [] if "--save-baseline" in more else ["--json", str(report)]
    started = time.monotonic()
    done = subprocess.run(
        argv(where, runner, targets, *extra, *more),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        cwd=where,
    )
    out = done.stdout + done.stderr
    shown = " ".join(more).replace(str(WORK), "<work>")
    took = time.monotonic() - started
    note(f"    $ gdmutant run {' '.join(targets)} --runner {runner} {shown}")
    note(f"      exit {done.returncode}, {took:.0f}s")
    if not quiet or done.returncode:
        lines = [x for x in out.splitlines() if x.strip()]
        for line in lines[-14:]:
            note("      > " + line[:400])
    if not report.exists():
        return done.returncode, out, {}, {}
    data = json.loads(report.read_text(encoding="utf-8"))
    return done.returncode, out, verdicts(data), data


def verdicts(data: dict) -> Verdicts:
    found: Verdicts = {}
    for path, one in data["files"].items():
        lines = one["source"].splitlines()
        for m in one["mutants"]:
            a, b = m["location"]["start"], m["location"]["end"]
            old = lines[a["line"] - 1][a["column"] - 1 : b["column"] - 1]
            key = (Path(path).name, a["line"], a["column"], old, m["replacement"])
            found[key] = (m["status"], m.get("statusReason") or "")
    return found


def table(found: Verdicts) -> None:
    for (path, line, col, old, new), (status, why) in sorted(found.items()):
        reason = why.replace("\n", " ")[:200]
        note(f"      {path}:{line}:{col} [{old}] -> [{new}] {status} {reason}")


def same(what: str, left: Verdicts, right: Verdicts, loose: bool = False) -> None:
    """Check two runs gave every mutant one status. `loose` reads no coverage as survived."""

    def plain(found: Verdicts) -> dict:
        return {
            k: ("Survived" if loose and s == "NoCoverage" else s) for k, (s, _) in found.items()
        }

    a, b = plain(left), plain(right)
    diff = {k: (a.get(k), b.get(k)) for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    check(f"{what}: {len(a)} and {len(b)} mutants agree", bool(a) and not diff, diff or "")


def count(found: Verdicts) -> dict[str, int]:
    seen: dict[str, int] = {}
    for status, _ in found.values():
        seen[status] = seen.get(status, 0) + 1
    return dict(sorted(seen.items()))


def godots() -> list[str]:
    """Every Godot process alive now."""
    if WINDOWS:
        table = ["tasklist", "/NH", "/FO", "CSV"]
        out = subprocess.run(table, capture_output=True, text=True, errors="replace").stdout
        return [x for x in out.splitlines() if x.lower().startswith('"godot')]
    out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
    # Not gdmutant itself, whose own command line may name Godot too.
    return [x for x in out.splitlines() if "--headless" in x and "gdmutant.cli" not in x]


def leftovers() -> list[str]:
    """What a run left in the temp folder and among the workers' save folders."""
    temp = [str(p) for p in Path(tempfile.gettempdir()).glob("gdmutant-*")]
    root = DATA / "gdmutant"
    return temp + ([str(p) for p in root.iterdir()] if root.exists() else [])


def env_without_summary() -> None:
    os.environ.pop("GITHUB_STEP_SUMMARY", None)
