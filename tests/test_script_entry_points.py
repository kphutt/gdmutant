"""Run as a program, every script in `scripts/` must exit with the code its `main` returns.

The other tests call `main` directly, so they pass even when the last lines of a script drop its
result. A release gate would then exit 0 whatever it found. This runs only those last lines, with
a stand-in `main`, so nothing touches the network and no script does its real work.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

#: Scripts this file leaves out, and why. Any other script must pass, whatever it calls.
LEFT_OUT = {
    "_addon_install.py": "the shared half of the two install scripts, never run as a program",
}

#: Scripts whose `main` takes the whole command line, program name first.
WHOLE_ARGV = {
    "check_backlog.py",
    "check_published_package.py",
    "check_readme_images.py",
    "check_release_tag.py",
    "rehearse_release.py",
}

#: Scripts whose `main` takes the command line after the program name.
ARGV_AFTER_NAME = {
    "check_mutmut_progress.py",
    "check_mutmut_stats.py",
    "check_study_fixes.py",
    "list_study_fixes.py",
    "mutate_scripts.py",
    "mutmut_shards.py",
    "record_survivors.py",
    "run_study_part1.py",
    "run_zizmor.py",
}

#: `check_mutation_baseline.py` compares its first argument with these before it calls `main`.
FLAGS = {"_POODLE_COUNT_FLAG": "--count", "_POODLE_RUN_FLAG": "--run"}

ARGV = ["the-script", "first", "second"]


def _guards(script: Path) -> list[ast.stmt]:
    """The top-level `if __name__ ...` blocks of `script`."""
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    return [
        node
        for node in tree.body
        if isinstance(node, ast.If)
        and any(isinstance(n, ast.Name) and n.id == "__name__" for n in ast.walk(node.test))
    ]


PROGRAMS = sorted(path for path in SCRIPTS.glob("*.py") if path.name not in LEFT_OUT)


def test_the_release_gates_are_among_the_scripts_checked() -> None:
    assert {"check_release_tag.py", "check_rehearsal.py", "check_readme_images.py"} <= {
        path.name for path in PROGRAMS
    }


@pytest.mark.parametrize("script", PROGRAMS, ids=lambda path: path.stem)
@pytest.mark.parametrize("code", [0, 7])
def test_a_script_exits_with_the_code_main_returns(
    script: Path, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[object, ...]] = []

    def main(*args: object) -> int:
        calls.append(args)
        return code

    monkeypatch.setattr(sys, "argv", list(ARGV))
    block = compile(ast.Module(body=_guards(script), type_ignores=[]), str(script), "exec")
    with pytest.raises(SystemExit) as stopped:
        exec(block, {"__name__": "__main__", "main": main, "sys": sys, **FLAGS})
    assert stopped.value.code == code
    if script.name in WHOLE_ARGV:
        assert calls == [(ARGV,)]
    elif script.name in ARGV_AFTER_NAME:
        assert calls == [(ARGV[1:],)]
    else:  # `main` reads the command line itself, through argparse
        assert calls == [()]
