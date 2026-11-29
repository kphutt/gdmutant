"""tests/read_recorder.py: the record of which files each test module reads (GM-53).

The mutation cache drops a cached verdict when a file its tests read changes, so a read this
recorder misses is a stale verdict nobody notices. The tests below drive the real audit hook in a
fresh process (a hook cannot be removed once added, so it must not land in this one), then once
through pytest itself to check the conftest wiring.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import read_recorder

REPO = Path(__file__).resolve().parent.parent
TESTS = REPO / "tests"


def _record(root: Path, body: str, phase: str | None = "") -> dict:
    """Run `body` in a fresh interpreter with the recorder installed under `root`."""
    out = root.parent / "reads.json"
    script = (
        textwrap.dedent(
            f"""
        import os, subprocess, sys
        from pathlib import Path
        sys.path.insert(0, {str(TESTS)!r})
        import read_recorder as rr
        root = Path({str(root)!r})
        rr.install(root, Path({str(out)!r}))
        """
        )
        + textwrap.dedent(body)
        + "\nrr.write()\n"
    )
    # The script lives in the tree, so its frames count as the suite's own code.
    path = root / "driver.py"
    path.write_text(script, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "MUTANT_UNDER_TEST"}
    if phase is not None:
        env["MUTANT_UNDER_TEST"] = phase
    subprocess.run([sys.executable, str(path)], cwd=root, env=env, check=True)
    return json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("a", encoding="utf-8")
    (root / "gdmutant").mkdir()
    (root / "gdmutant" / "lib.py").write_text("X = 1\n", encoding="utf-8")
    return root


def test_reads_listings_and_subprocesses_are_attributed_to_the_running_module(
    tmp_path: Path,
) -> None:
    root = _tree(tmp_path)
    got = _record(
        root,
        """
        with rr.in_module("tests/test_x.py"):
            (root / "docs" / "a.md").read_text()
            list((root / "docs").iterdir())
            open(root.parent / "outside.txt", "w").close()
        with rr.in_module("tests/test_y.py"):
            subprocess.run([sys.executable, "-c", "pass"], cwd=root, check=True)
        with rr.in_module("tests/test_z.py"):
            subprocess.run([sys.executable, "-c", "pass"], cwd=root.parent, check=True)
        """,
    )
    modules = got["modules"]
    assert modules["tests/test_x.py"] == {"reads": ["docs/", "docs/a.md"], "wildcard": False}
    assert modules["tests/test_y.py"]["wildcard"] is True  # its child starts inside the tree
    assert modules["tests/test_z.py"] == {"reads": [], "wildcard": False}  # recorded, read nothing


def test_reads_outside_a_module_or_in_a_shared_fixture_are_global(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    got = _record(
        root,
        """
        (root / "docs" / "a.md").read_text()
        with rr.in_module("tests/test_x.py"), rr.global_scope():
            list((root / "docs").iterdir())
        """,
    )
    assert set(got["global"]) == {"docs/a.md", "docs/"}
    assert got["modules"]["tests/test_x.py"]["reads"] == []


def test_importing_gdmutant_source_is_not_a_read_but_reading_it_is(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    got = _record(
        root,
        """
        import importlib.util
        with rr.in_module("tests/test_x.py"):
            spec = importlib.util.spec_from_file_location("lib", root / "gdmutant" / "lib.py")
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
        with rr.in_module("tests/test_y.py"):
            (root / "gdmutant" / "lib.py").read_text()
        """,
    )
    assert "gdmutant/lib.py" not in got["modules"]["tests/test_x.py"]["reads"]
    assert "gdmutant/lib.py" in got["modules"]["tests/test_y.py"]["reads"]


def test_nothing_is_recorded_or_written_while_a_mutant_runs(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    got = _record(
        root,
        """
        with rr.in_module("tests/test_x.py"):
            (root / "docs" / "a.md").read_text()
        """,
        phase="gdmutant.mod.x_f__mutmut_1",
    )
    assert got == {}


def test_every_phase_where_the_unmutated_suite_runs_is_recorded() -> None:
    assert {"", "stats", "list_all_tests"} == read_recorder.RECORDING_PHASES


def test_bookkeeping_and_bytecode_are_not_recorded() -> None:
    assert not read_recorder.is_recorded_path("mutmut-stats.json")
    assert not read_recorder.is_recorded_path("gdmutant/mod.py.meta")
    assert not read_recorder.is_recorded_path("tests/__pycache__/x.pyc")
    assert read_recorder.is_recorded_path("docs/guide.md")


def test_relative_rejects_descriptors_and_paths_outside(tmp_path: Path) -> None:
    assert read_recorder.relative(3, tmp_path) is None
    assert read_recorder.relative(tmp_path.parent / "x", tmp_path.resolve()) is None
    assert read_recorder.relative(tmp_path / "a" / "b", tmp_path.resolve()) == "a/b"
    assert read_recorder.relative(tmp_path, tmp_path.resolve()) == ""


def test_the_suite_under_pytest_records_the_read_the_cache_trusts(tmp_path: Path) -> None:
    # The conftest wiring end to end: the module mutmut_cache.py checks for (READS_SENTINEL) must
    # come out of a real run reading pyproject.toml, or no cache can ever be saved.
    out = tmp_path / "reads.json"
    env = {k: v for k, v in os.environ.items() if k != "MUTANT_UNDER_TEST"}
    env[read_recorder.ENV_VAR] = str(out)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-cov",
            "-p",
            "no:cacheprovider",
            "tests/test_mutation_baseline_inputs.py",
            "tests/test_check_backlog.py",
        ],
        cwd=REPO,
        env=env,
        check=True,
        capture_output=True,
    )
    got = json.loads(out.read_text(encoding="utf-8"))
    baseline = got["modules"]["tests/test_mutation_baseline_inputs.py"]
    assert "pyproject.toml" in baseline["reads"]
    assert "gdmutant-backlog.md" in got["modules"]["tests/test_check_backlog.py"]["reads"]
    # pytest's own scan of tests/ is not a read by any test.
    assert "tests/" not in got["global"] and "" not in got["global"]
