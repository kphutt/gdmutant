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
        import importlib.util, os, subprocess, sys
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
    (root / "tests").mkdir(parents=True, exist_ok=True)
    path = root / "tests" / "test_driver.py"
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
    (root / "scripts").mkdir()
    (root / "tests").mkdir()
    (root / "scripts" / "helper.py").write_text(
        "from pathlib import Path\n_SEEN = {}\n\n\n"
        "def guide(root):\n"
        "    if 'a' not in _SEEN:\n"
        "        _SEEN['a'] = (Path(root) / 'docs' / 'a.md').read_text()\n"
        "    return _SEEN['a']\n",
        encoding="utf-8",
    )
    return root


def _load(name: str) -> str:
    return (
        f"spec = importlib.util.spec_from_file_location({name!r}, root / 'scripts' / 'helper.py')\n"
        f"{name} = importlib.util.module_from_spec(spec)\n"
        f"spec.loader.exec_module({name})\n"
    )


def test_reads_listings_and_processes_are_attributed_to_the_running_module(
    tmp_path: Path,
) -> None:
    root = _tree(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    got = _record(
        root,
        f"""
        with rr.in_module("tests/test_x.py"):
            (root / "docs" / "a.md").read_text()
            list((root / "docs").iterdir())
            open(root.parent / "outside.txt", "w").close()
        with rr.in_module("tests/test_y.py"):
            subprocess.run([sys.executable, "-c", "pass"], check=True)  # inherits the tree as cwd
        with rr.in_module("tests/test_z.py"):
            subprocess.run([sys.executable, "-c", "pass"], cwd={str(outside)!r}, check=True)
        with rr.in_module("tests/test_w.py"):
            subprocess.run(
                [sys.executable, str(root / "docs" / "a.md")], cwd={str(outside)!r}, check=False
            )
        with rr.in_module("tests/test_v.py"):
            os.system("exit 0")
        """,
    )
    modules = got["modules"]
    assert modules["tests/test_x.py"]["reads"] == ["docs/", "docs/a.md"]
    assert modules["tests/test_x.py"]["wildcard"] is False
    assert modules["tests/test_y.py"]["wildcard"] is True  # not provably outside the tree
    assert modules["tests/test_z.py"]["wildcard"] is False  # confined outside, names nothing in it
    assert modules["tests/test_w.py"]["wildcard"] is True  # an argument points into the tree
    assert modules["tests/test_v.py"]["wildcard"] is True  # os.system: always a wildcard


def test_reads_outside_a_module_in_a_shared_fixture_or_a_tests_helper_are_global(
    tmp_path: Path,
) -> None:
    root = _tree(tmp_path)
    (root / "tests" / "shared.py").write_text(
        "from pathlib import Path\n\n\n"
        "def read(root):\n    return list((Path(root) / 'docs').iterdir())\n",
        encoding="utf-8",
    )
    got = _record(
        root,
        """
        (root / "docs" / "a.md").read_text()
        with rr.in_module("tests/test_x.py"), rr.global_scope():
            list((root / "gdmutant").iterdir())
        sys.path.insert(0, str(root / "tests"))
        import shared
        with rr.in_module("tests/test_y.py"):
            list(shared.read(root))
        """,
    )
    assert set(got["global"]) >= {"docs/a.md", "gdmutant/", "docs/"}
    assert got["modules"]["tests/test_x.py"]["reads"] == []
    assert got["modules"]["tests/test_y.py"]["reads"] == []


def test_a_read_through_a_helper_is_recorded_against_the_helper_too(tmp_path: Path) -> None:
    # The first module fills the helper's cache; the second reads nothing. The read stays recorded
    # against the helper, and the second module's closure names the helper.
    root = _tree(tmp_path)
    got = _record(
        root,
        "with rr.in_module('tests/test_x.py', collecting=True):\n    "
        + _load("first").replace("\n", "\n    ")
        + "\nwith rr.in_module('tests/test_x.py'):\n    first.guide(root)\n"
        + "import types\nsecond = types.ModuleType('second')\nsecond.helper = first\n"
        + "rr.note_closure('tests/test_y.py', second)\n",
    )
    assert "docs/a.md" in got["files"]["scripts/helper.py"]
    assert "docs/a.md" in got["modules"]["tests/test_x.py"]["reads"]
    assert got["modules"]["tests/test_y.py"]["closure"] == ["scripts/helper.py"]


def test_loading_a_helper_while_a_test_runs_is_global_but_during_collection_it_is_not(
    tmp_path: Path,
) -> None:
    root = _tree(tmp_path)
    got = _record(
        root,
        "with rr.in_module('tests/test_x.py', collecting=True):\n    "
        + _load("a").replace("\n", "\n    ")
        + "\nwith rr.in_module('tests/test_y.py'):\n    "
        + _load("b").replace("\n", "\n    "),
    )
    assert "scripts/helper.py" in got["modules"]["tests/test_x.py"]["reads"]
    assert "scripts/helper.py" in got["global"]


def test_importing_gdmutant_source_is_not_a_read_but_reading_it_is(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    got = _record(
        root,
        """
        with rr.in_module("tests/test_x.py", collecting=True):
            spec = importlib.util.spec_from_file_location("lib", root / "gdmutant" / "lib.py")
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
        with rr.in_module("tests/test_y.py"):
            (root / "gdmutant" / "lib.py").read_text()
        """,
    )
    assert "gdmutant/lib.py" not in got["modules"]["tests/test_x.py"]["reads"]
    assert "gdmutant/lib.py" in got["modules"]["tests/test_y.py"]["reads"]


def test_an_error_inside_the_hook_marks_the_record_as_reading_everything(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    got = _record(
        root,
        """
        def broken(*_):
            raise RuntimeError("boom")
        rr.note = broken
        with rr.in_module("tests/test_x.py"):
            (root / "docs" / "a.md").read_text()
        """,
    )
    assert got["global_wildcard"] is True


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


def test_shared_helpers_are_derived_from_the_path() -> None:
    assert read_recorder.is_shared_helper("tests/conftest.py")
    assert read_recorder.is_shared_helper("tests/template_cache.py")
    assert not read_recorder.is_shared_helper("tests/test_cli.py")
    assert not read_recorder.is_shared_helper("scripts/dev.py")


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
    assert got["version"] == read_recorder.FORMAT_VERSION
    baseline = got["modules"]["tests/test_mutation_baseline_inputs.py"]
    assert "pyproject.toml" in baseline["reads"]
    backlog = got["modules"]["tests/test_check_backlog.py"]
    assert "gdmutant-backlog.md" in backlog["reads"]
    assert "scripts/check_backlog.py" in backlog["closure"]  # found through its globals
    # pytest's own scan of tests/ is not a read by any test.
    assert "tests/" not in got["global"] and "" not in got["global"]


def test_a_load_from_cached_bytecode_counts_as_a_load_of_its_source() -> None:
    # A second load of a module reads its .pyc and only stats the .py (seen on Linux CI).
    assert read_recorder.source_of("scripts/__pycache__/helper.cpython-312.pyc") == (
        "scripts/helper.py"
    )
    assert read_recorder.source_of("__pycache__/top.cpython-312.opt-1.pyc") == "top.py"
    assert read_recorder.source_of("docs/guide.md") == "docs/guide.md"
