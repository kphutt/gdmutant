"""The tests the mutation sweep leaves out can kill no mutant (GM-111).

mutmut runs each mutant against only the tests its stats run saw reach the mutated function, so a
test the stats run never sees is never run against any mutant. `pyproject.toml`'s
`[tool.mutmut] pytest_add_cli_args_test_selection` leaves a few slow tests out of the sweep that
way. That is safe only while each of them calls nothing in `gdmutant`: a test that did could be
the one that kills a mutant, and leaving it out would score that mutant as a survivor, or as having
no tests at all, with nothing to say why.

So this file reads each deselected test's source and follows every function, class and
module-level name of its own module it uses. It fails when that reaches a name bound from
`gdmutant`, or from a test helper module that imports `gdmutant` itself, or an import of either
inside a function. It also accepts only `--deselect tests/test_x.py::test_y` pairs in that list,
so no other pytest option can drop tests out of sight of this check.

What it cannot see: a fixture. The deselected tests must take no arguments, so no fixture of
their own runs, but an autouse fixture in `conftest.py` runs for them too. Such a fixture runs for
every kept test as well, so a mutant it trips fails those tests the same way.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TESTS = REPO / "tests"

_NODE_ID = re.compile(r"tests/(test_\w+)\.py::(test_\w+)")


def deselected(selection: list[str]) -> list[tuple[str, str]]:
    """(module, test) for each `--deselect` pair in `selection`, refusing anything else."""
    if len(selection) % 2:
        raise ValueError(f"an odd number of arguments, so not all `--deselect` pairs: {selection}")
    pairs = []
    for flag, node_id in zip(selection[::2], selection[1::2], strict=True):
        match = _NODE_ID.fullmatch(node_id)
        if flag != "--deselect" or match is None:
            raise ValueError(
                f"only `--deselect tests/test_x.py::test_y` pairs belong here, not {flag} {node_id}"
            )
        pairs.append((match[1], match[2]))
    return pairs


def _reaches_gdmutant(module: str, helpers: Path, seen: set[str]) -> bool:
    """Whether `module` is `gdmutant`, or a helper in `helpers` that imports it, at any depth."""
    if module == "gdmutant":
        return True
    path = helpers / f"{module}.py"
    if module in seen or not path.is_file():
        return False
    seen.add(module)
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if any(_reaches_gdmutant(root, helpers, seen) for root in _imported_roots(node)):
            return True
    return False


def _imported_roots(node: ast.AST) -> set[str]:
    """The top-level module names `node` imports, if it is an import."""
    if isinstance(node, ast.Import):
        return {alias.name.split(".")[0] for alias in node.names}
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        return {node.module.split(".")[0]}
    return set()


def gdmutant_reach(source: str, test: str, helpers: Path) -> list[str]:
    """What `test` in `source` uses that leads into `gdmutant`, sorted; empty when nothing does."""
    tree = ast.parse(source)
    defs: dict[str, list[ast.AST]] = {}
    tainted: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            roots = _imported_roots(node)
            if any(_reaches_gdmutant(root, helpers, set()) for root in roots):
                tainted.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            defs.setdefault(node.name, []).append(node)
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        defs.setdefault(name.id, []).append(node)
    function = next((n for n in defs.get(test, []) if isinstance(n, ast.FunctionDef)), None)
    if function is None:
        raise LookupError(f"no test function named {test}")
    found: set[str] = set()
    seen: set[str] = set()
    todo = [test]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        if name in tainted:
            found.add(name)
            continue
        for node in defs.get(name, []):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name):
                    todo.append(sub.id)
                elif any(_reaches_gdmutant(root, helpers, set()) for root in _imported_roots(sub)):
                    found.add(f"an import in {name}")
    return sorted(found)


def arguments(source: str, test: str) -> str:
    """`test`'s argument list as written: a fixture there runs code this file cannot read."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name == test:
            return ast.unparse(node.args)
    raise LookupError(f"no test function named {test}")


def _selection() -> list[str]:
    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    selection: list[str] = config["tool"]["mutmut"]["pytest_add_cli_args_test_selection"]
    return selection


def problems(selection: list[str], tests: Path) -> dict[str, str]:
    """Each deselected test in `tests` that takes a fixture or reaches gdmutant, and why."""
    found: dict[str, str] = {}
    for module, test in deselected(selection):
        source = (tests / f"{module}.py").read_text(encoding="utf-8")
        node_id = f"tests/{module}.py::{test}"
        if written := arguments(source, test):
            found[node_id] = f"takes fixtures ({written})"
        elif reached := gdmutant_reach(source, test, tests):
            found[node_id] = f"reaches gdmutant through {', '.join(reached)}"
    return found


def test_every_test_the_sweep_leaves_out_reaches_nothing_in_gdmutant() -> None:
    found = problems(_selection(), TESTS)
    assert not found, (
        "these tests are left out of the mutation sweep (pyproject.toml, [tool.mutmut]), so a "
        f"mutant they would kill goes unscored: {found}"
    )


def test_a_deselected_test_with_a_fixture_or_a_gdmutant_call_is_named(tmp_path: Path) -> None:
    (tmp_path / "test_m.py").write_text(
        "from gdmutant import cli\n"
        "def test_calls():\n    cli.main()\n"
        "def test_fixture(tmp_path):\n    pass\n"
        "def test_clean():\n    pass\n"
        "def test_both(tmp_path):\n    cli.main()\n",
        encoding="utf-8",
    )
    names = ("test_calls", "test_fixture", "test_clean", "test_both")
    selection = [arg for name in names for arg in ("--deselect", f"tests/test_m.py::{name}")]
    assert problems(selection, tmp_path) == {
        "tests/test_m.py::test_calls": "reaches gdmutant through cli",
        "tests/test_m.py::test_fixture": "takes fixtures (tmp_path)",
        "tests/test_m.py::test_both": "takes fixtures (tmp_path)",
    }


def test_a_kept_test_that_calls_gdmutant_is_seen() -> None:
    # Anti-vacuity on a real file: this test calls into `gdmutant.cli`, and the stats map of main
    # sweep 47819915260 ties it to four of its functions, so the check must name it.
    source = (TESTS / "test_subprocess_decoding.py").read_text(encoding="utf-8")
    assert gdmutant_reach(source, "test_the_clis_git_calls_pass_the_decode_policy", TESTS) == [
        "cli"
    ]


_CLEAN = """
import ast
from pathlib import Path
from template_cache import session_root

REPO = Path(".")

def _helper():
    return ast.parse("x"), session_root(), REPO

def test_x():
    assert _helper()
"""


def test_a_test_that_uses_no_gdmutant_name_passes() -> None:
    assert gdmutant_reach(_CLEAN, "test_x", TESTS) == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from gdmutant import cli\ndef test_x():\n    cli.main()\n", ["cli"]),
        ("from gdmutant import cli as c\ndef test_x():\n    c.main()\n", ["c"]),
        ("import gdmutant.cli\ndef test_x():\n    gdmutant.cli.main()\n", ["gdmutant"]),
        (
            "from gdmutant.cli import main\ndef _h():\n    main()\ndef test_x():\n    _h()\n",
            ["main"],
        ),
        ("from gdmutant import cli\nRUN = cli.main\ndef test_x():\n    RUN()\n", ["cli"]),
        ("from gdmutant import cli\nclass K:\n    f = cli\ndef test_x():\n    K()\n", ["cli"]),
        ("def test_x():\n    from gdmutant import cli\n", ["an import in test_x"]),
        ("def test_x():\n    import gdmutant\n", ["an import in test_x"]),
        ("from gdmutant import cli\nX: object = cli\ndef test_x():\n    X\n", ["cli"]),
        ("from gdmutant import a, b\ndef test_x():\n    a()\n    b()\n", ["a", "b"]),
    ],
)
def test_a_test_that_reaches_gdmutant_is_named(source: str, expected: list[str]) -> None:
    assert gdmutant_reach(source, "test_x", TESTS) == expected


def test_a_name_the_test_never_uses_is_not_counted() -> None:
    source = "from gdmutant import cli\ndef _unused():\n    cli.main()\ndef test_x():\n    pass\n"
    assert gdmutant_reach(source, "test_x", TESTS) == []


def test_a_helper_module_that_imports_gdmutant_counts_as_gdmutant(tmp_path: Path) -> None:
    (tmp_path / "outer.py").write_text("import inner\n", encoding="utf-8")
    (tmp_path / "inner.py").write_text("from gdmutant.cli import main\n", encoding="utf-8")
    (tmp_path / "plain.py").write_text("import outer_not_here\nimport os\n", encoding="utf-8")
    source = "from outer import thing\nimport plain\ndef test_x():\n    thing(plain)\n"
    assert gdmutant_reach(source, "test_x", tmp_path) == ["thing"]


def test_import_cycles_between_helpers_end(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("import b\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("import a\n", encoding="utf-8")
    assert gdmutant_reach("import a\ndef test_x():\n    a\n", "test_x", tmp_path) == []


def test_a_relative_import_is_not_read_as_a_helper(tmp_path: Path) -> None:
    (tmp_path / "gd.py").write_text("import gdmutant\n", encoding="utf-8")
    assert gdmutant_reach("from . import gd\ndef test_x():\n    gd\n", "test_x", tmp_path) == []
    assert gdmutant_reach("from .gd import y\ndef test_x():\n    y\n", "test_x", tmp_path) == []


def test_a_missing_test_is_an_error() -> None:
    with pytest.raises(LookupError, match="test_gone"):
        gdmutant_reach("X = 1\nclass test_gone: pass\n", "test_gone", TESTS)


def test_a_tests_fixtures_are_named() -> None:
    source = "def test_x(tmp_path, monkeypatch):\n    pass\ndef test_y():\n    pass\n"
    assert arguments(source, "test_x") == "tmp_path, monkeypatch"
    assert arguments(source, "test_y") == ""
    with pytest.raises(LookupError, match="test_z"):
        arguments(source, "test_z")


def test_the_selection_takes_only_deselect_pairs() -> None:
    assert deselected(["--deselect", "tests/test_a.py::test_b"]) == [("test_a", "test_b")]
    assert deselected([]) == []
    with pytest.raises(ValueError, match="odd number"):
        deselected(["--deselect"])
    for bad in (
        ["--ignore", "tests/test_a.py::test_b"],
        ["--deselect", "tests/test_a.py"],
        ["--deselect", "tests/test_a.py::test_b[1]"],
        ["--deselect", "tests/sub/test_a.py::test_b"],
        ["--deselect", "tests/test_a.py::Klass::test_b"],
        ["--deselect", "tests/test_a.py::test_b", "-k", "x"],
    ):
        with pytest.raises(ValueError):
            deselected(bad)


def test_the_sweep_leaves_out_the_three_tests_gm111_measured() -> None:
    # The stats map of main sweep 47819915260 ties none of these to a gdmutant function, and no
    # hang-guard line of that sweep names one; together they took 233.6 s of 336.9 s.
    assert deselected(_selection()) == [
        ("test_no_em_dashes_in_source", "test_no_em_dash_in_a_gdmutant_source_string"),
        ("test_subprocess_decoding", "test_every_capturing_subprocess_call_decodes_explicitly"),
        (
            "test_subprocess_decoding",
            "test_the_scan_reaches_the_files_that_read_external_tool_output",
        ),
    ]
