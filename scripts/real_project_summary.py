"""Probe for GM-167, never merged: which GUT 9 releases write a report gdmutant cannot read."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

GODOT_PROJECT = """config_version=5

[application]

config/name="probe"
config/features=PackedStringArray("4.4")
"""
SOURCE = (
    "class_name Probe\nextends RefCounted\n\n\n"
    "static func less(a: int, b: int) -> bool:\n\treturn a < b\n"
)
_BODY = "\tassert_true(Probe.less(1, 2), '{0}')\n\tassert_false(Probe.less(2, 2), '{0}')\n"
TESTS = {"plain": _BODY.format("one is less"), "marks": _BODY.format("a < b & c")}


def run(*command: str, cwd: Path | None = None) -> tuple[int, str]:
    # `timeout` ends the whole run when an old GUT leaves Godot open after a parse error.
    limited = ("timeout", "-k", "5", "150", *command)
    done = subprocess.run(limited, cwd=cwd, capture_output=True, text=True, errors="replace")
    return done.returncode, done.stdout + done.stderr


def main() -> None:
    root = Path("probe").resolve()
    print("| GUT | commit | message | report by itself | gdmutant exit | verdicts |")
    print("|---|---|---|---|---|---|")
    for tag in sys.argv[1:]:
        clone = root / "gut" / tag
        run(
            "git",
            "clone",
            "-q",
            "--depth",
            "1",
            "-b",
            tag,
            "https://github.com/bitwes/Gut",
            str(clone),
        )
        sha = run("git", "rev-parse", "HEAD", cwd=clone)[1].strip()[:10]
        for name, body in TESTS.items():
            work = root / tag / name
            (work / "test").mkdir(parents=True)
            (work / "addons").mkdir()
            shutil.copytree(clone / "addons" / "gut", work / "addons" / "gut")
            (work / "project.godot").write_text(GODOT_PROJECT)
            (work / "probe.gd").write_text(SOURCE)
            head = "extends GutTest\n\n\nfunc test_less() -> void:\n"
            (work / "test" / "test_probe.gd").write_text(head + body)
            run("godot", "--headless", "--path", str(work), "--import")
            # A failing run by itself: the report's text is what gdmutant would read for a kill.
            (work / "probe.gd").write_text(SOURCE.replace("a < b", "a >= b"))
            out = run(
                "godot",
                "--headless",
                "--path",
                str(work),
                "-s",
                "addons/gut/gut_cmdln.gd",
                "-gdir=res://test",
                "-gexit",
                "-gjunit_xml_file=res://alone.xml",
            )[1]
            (work / "probe.gd").write_text(SOURCE)
            report = work / "alone.xml"
            if not report.exists():
                alone = "none written"
                print(f"--- {tag} {name}\n{out[-2500:]}", file=sys.stderr)
            else:
                text = report.read_text(errors="replace")
                try:
                    ElementTree.fromstring(text)
                    alone = "valid"
                except ElementTree.ParseError as error:
                    alone = f"not valid: {error}"
                print(f"--- {tag} {name}\n{text[:1500]}", file=sys.stderr)
            code, said = run(
                "gdmutant",
                "run",
                "probe.gd",
                "--project",
                ".",
                "--runner",
                "gut",
                "--tests",
                "res://test",
                "--json",
                "out.json",
                cwd=work,
            )
            print(f"--- gdmutant {tag} {name}\n{said[-2500:]}", file=sys.stderr)
            verdicts: dict[str, int] = {}
            if (work / "out.json").exists():
                for file in json.loads((work / "out.json").read_text())["files"].values():
                    for mutant in file["mutants"]:
                        verdicts[mutant["status"]] = verdicts.get(mutant["status"], 0) + 1
            print(f"| {tag} | {sha} | {name} | {alone} | {code} | {verdicts} |", flush=True)


main()
