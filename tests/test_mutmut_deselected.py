"""The tests the mutation sweep leaves out run no gdmutant code (GM-111).

`tests/deselected_watch.py` says why that is the condition that matters and how it is measured.
This file checks the measuring: the list it watches is the list `pyproject.toml` gives mutmut, that
list takes one exact form, the watch sees gdmutant code however it starts, and a listed test that
runs any fails while an unlisted one does not. The fake sessions run in this process (`pytester`),
so they start no process of their own.
"""

from __future__ import annotations

import ast
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import CodeType

import pytest
from conftest import DESELECTED_WATCH
from deselected_watch import CodeWatch, DeselectedWatch, deselected, deselected_in

import gdmutant
from gdmutant.engine.runner import script_error_excerpt

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parent.parent
PACKAGE = Path(gdmutant.__file__).parent


def _saw_the_excerpt(names: list[str]) -> bool:
    """Whether `script_error_excerpt` is among `names`. A substring, because in mutmut's copy the
    body that runs is `x_script_error_excerpt__mutmut_orig`."""
    return any("script_error_excerpt" in name for name in names)


def test_the_watch_this_session_runs_lists_exactly_what_pyproject_deselects(
    request: pytest.FixtureRequest,
) -> None:
    watch = request.config.pluginmanager.get_plugin(DESELECTED_WATCH)
    assert isinstance(watch, DeselectedWatch)
    listed = deselected_in(REPO / "pyproject.toml")
    # Not empty: a watch over nothing would pass however the list drifted.
    assert listed
    assert watch.node_ids == frozenset(listed)
    assert watch.watch.root == PACKAGE.resolve()


def test_each_listed_test_is_a_test_function_in_its_file() -> None:
    # A mistyped id deselects nothing and is watched for nothing, so it must not pass quietly.
    for node_id in deselected_in(REPO / "pyproject.toml"):
        path, name = node_id.split("::")
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        defined = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
        assert name in defined, f"{node_id} names no test function in {path}"


def test_the_list_accepts_deselect_pairs() -> None:
    assert deselected(["--deselect", "tests/test_a.py::test_b"]) == ["tests/test_a.py::test_b"]
    assert deselected([]) == []


@pytest.mark.parametrize(
    "selection",
    [
        ["--deselect"],
        ["-k", "not slow"],
        ["-k", "tests/test_a.py::test_b"],
        ["--deselect", "tests/test_a.py::TestA::test_b"],
        ["--deselect", "tests/test_a.py::test_b[1]"],
        ["--deselect", "tests/test_a.py"],
        ["--deselect", "scripts/test_a.py::test_b"],
        ["--deselect", "tests/sub/test_a.py::test_b"],
        ["--deselect=tests/test_a.py::test_b"],
        ["tests/test_a.py::test_b", "--deselect"],
    ],
)
def test_the_list_refuses_anything_else(selection: list[str]) -> None:
    with pytest.raises(ValueError, match="--deselect"):
        deselected(selection)


def test_the_watch_sees_a_gdmutant_call() -> None:
    watch = CodeWatch(PACKAGE)
    watch.start()
    script_error_excerpt("")
    ran = watch.stop()
    assert _saw_the_excerpt(ran), ran


def test_the_watch_sees_nothing_when_no_gdmutant_code_runs() -> None:
    watch = CodeWatch(PACKAGE)
    watch.start()
    ast.parse("x = 1")
    sorted([3, 1, 2], key=lambda n: -n)
    assert watch.stop() == []


def test_the_watch_sees_code_imported_through_a_linked_path(tmp_path: Path) -> None:
    # The module's `co_filename` carries the link, and the root is given through the link too,
    # while a watch that resolves only one side compares two spellings of one place.
    real = tmp_path / "real"
    (real / "pkg").mkdir(parents=True)
    (real / "pkg" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError) as err:
        pytest.skip(f"this machine will not create a symlink here: {err}")
    name = str(link / "pkg" / "mod.py")
    namespace: dict[str, object] = {}
    exec(compile((link / "pkg" / "mod.py").read_text(), name, "exec"), namespace)
    f = namespace["f"]
    assert callable(f)
    watch = CodeWatch(link / "pkg")
    watch.start()
    f()
    ran = watch.stop()
    assert any(entry.endswith(" f") for entry in ran), ran


def test_the_watch_never_matches_a_name_that_is_not_an_absolute_path() -> None:
    # Read against the working directory (the root watched here, wherever the test runs),
    # `pyproject.toml` would be a file under the root. It and `<frozen x>` are names of
    # generated or relative code, and neither counts.
    source = "def f():\n    return 1\n"
    names = ("<frozen x>", "pyproject.toml")
    functions = []
    for name in names:
        namespace: dict[str, object] = {}
        exec(compile(source, name, "exec"), namespace)
        functions.append(namespace["f"])
    watch = CodeWatch(Path.cwd())
    watch.start()
    for f in functions:
        assert callable(f)
        f()
    ran = watch.stop()  # the watch's own code can be under the working directory too
    assert not any(entry.endswith(" f") for entry in ran), ran


def test_the_watch_matches_code_when_its_root_is_a_filesystem_root() -> None:
    # A root that already ends in a separator (`/`, `C:\`) must not get a second one, or no
    # name could ever start with the prefix.
    anchor = Path(Path.cwd().anchor)
    watch = CodeWatch(anchor)
    assert watch._prefix == os.path.normcase(str(anchor)), watch._prefix
    name = str(anchor / "somewhere" / "module.py")
    code = compile("x = 1", name, "exec")
    assert watch._under_root(code)


def test_the_watch_does_not_match_a_sibling_directory_that_shares_the_roots_name(
    tmp_path: Path,
) -> None:
    # Without the trailing separator in the prefix, `pkg_extra` would read as being under `pkg`.
    root = tmp_path / "pkg"
    root.mkdir()
    watch = CodeWatch(root)
    inside = compile("x = 1", str(root / "m.py"), "exec")
    sibling = compile("x = 1", str(tmp_path / "pkg_extra" / "m.py"), "exec")
    assert watch._under_root(inside)
    assert not watch._under_root(sibling)


def test_the_watch_sees_a_generator_started_before_it_and_resumed_during_it(
    tmp_path: Path,
) -> None:
    # A gdmutant generator created before the watch starts runs its body only when resumed.
    (tmp_path / "gen.py").write_text("def numbers():\n    yield 1\n    yield 2\n", encoding="utf-8")
    namespace: dict[str, object] = {}
    exec(compile((tmp_path / "gen.py").read_text(), str(tmp_path / "gen.py"), "exec"), namespace)
    numbers = namespace["numbers"]
    assert callable(numbers)
    started = numbers()
    next(started)  # its first run is a start; only the next one is a resume
    watch = CodeWatch(tmp_path)
    watch.start()
    next(started)
    ran = watch.stop()
    assert any(entry.endswith(" numbers") for entry in ran), ran


def test_the_watch_sees_an_exception_thrown_into_a_generator(tmp_path: Path) -> None:
    # `PY_THROW`, the one event Python will not let a callback turn off at a location.
    source = (
        "def catcher():\n"
        "    while True:\n"
        "        try:\n"
        "            yield\n"
        "        except ValueError:\n"
        "            pass\n"
    )
    (tmp_path / "gen.py").write_text(source, encoding="utf-8")
    namespace: dict[str, object] = {}
    exec(compile(source, str(tmp_path / "gen.py"), "exec"), namespace)
    catcher = namespace["catcher"]
    assert callable(catcher)
    started = catcher()
    next(started)
    # The same generator compiled from a name outside the root.
    outside: dict[str, object] = {}
    exec(compile(source, "<not under the root>", "exec"), outside)
    other = outside["catcher"]
    assert callable(other)
    unwatched = other()
    next(unwatched)
    watch = CodeWatch(tmp_path)
    watch.start()
    # A throw outside the root first: a callback that asked Python to turn `PY_THROW` off there
    # would be dropped, and the throw under the root after it would go unseen.
    unwatched.throw(ValueError())
    started.throw(ValueError())
    ran = watch.stop()
    assert any(entry.endswith(" catcher") for entry in ran), ran


def test_the_watch_looks_at_each_code_location_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # Cost, not correctness: the scan tests call small functions hundreds of thousands of times,
    # and a callback on every call made them about eight times slower (0.5 s to 4.2 s locally).
    watch = CodeWatch(PACKAGE)
    looked: list[str] = []
    under_root = watch._under_root

    def counted(code: CodeType) -> bool:
        looked.append(code.co_name)
        return under_root(code)

    monkeypatch.setattr(watch, "_under_root", counted)

    def step() -> None:
        pass

    def steps() -> Iterator[None]:
        while True:
            yield

    resumed = steps()
    next(resumed)
    watch.start()
    for _ in range(200):
        step()
        next(resumed)
    watch.stop()
    assert looked.count("step") == 1, looked
    assert looked.count("steps") == 1, looked


def test_the_watch_sees_gdmutant_code_on_another_thread() -> None:
    watch = CodeWatch(PACKAGE)
    watch.start()
    worker = threading.Thread(target=script_error_excerpt, args=("",))
    worker.start()
    worker.join()
    ran = watch.stop()
    assert _saw_the_excerpt(ran), ran


def test_the_watch_hands_its_tool_id_back_and_refuses_misuse() -> None:
    watch = CodeWatch(PACKAGE)
    with pytest.raises(RuntimeError, match="not on"):
        watch.stop()
    watch.start()
    with pytest.raises(RuntimeError, match="already on"):
        watch.start()
    watch.stop()
    # The id came back: a second watch can claim one again, as many times as there are tests.
    for _ in range(10):
        again = CodeWatch(PACKAGE)
        again.start()
        again.stop()


def test_each_watch_starts_empty_and_sees_code_an_earlier_one_saw() -> None:
    # The watch turns a location off once it has seen it. The next watch must see it again, and
    # must not report what an earlier one saw.
    watch = CodeWatch(PACKAGE)
    watch.start()
    script_error_excerpt("")
    assert watch.stop()
    watch.start()
    assert watch.stop() == []
    watch.start()
    script_error_excerpt("")
    assert _saw_the_excerpt(watch.stop())


def test_with_no_tool_id_free_the_watch_refuses_to_start() -> None:
    # A watch that could not turn its events on would see nothing and pass every test.
    taken = []
    for tool in range(6):
        if sys.monitoring.get_tool(tool) is None:
            sys.monitoring.use_tool_id(tool, "test: every id taken")
            taken.append(tool)
    try:
        with pytest.raises(RuntimeError, match="every sys.monitoring tool id is taken"):
            CodeWatch(PACKAGE).start()
    finally:
        for tool in taken:
            sys.monitoring.free_tool_id(tool)


def test_the_watch_falls_back_to_the_debugger_and_coverage_ids() -> None:
    taken = []
    for tool in (2, 3, 4, 5):
        if sys.monitoring.get_tool(tool) is None:
            sys.monitoring.use_tool_id(tool, "test: the usual ids taken")
            taken.append(tool)
    try:
        watch = CodeWatch(PACKAGE)
        if all(sys.monitoring.get_tool(tool) is not None for tool in (0, 1)):
            with pytest.raises(RuntimeError, match="every sys.monitoring tool id is taken"):
                watch.start()
        else:
            watch.start()
            script_error_excerpt("")
            assert watch.stop()
    finally:
        for tool in taken:
            sys.monitoring.free_tool_id(tool)


def _next_free_id() -> int:
    """The tool id a new watch claims: the first free one in its order."""
    return next(t for t in (2, 3, 4, 5, 0, 1) if sys.monitoring.get_tool(t) is None)


def _seen_by_a_plain_tool(tool: int) -> list[str]:
    """Claim `tool`, call into gdmutant, and return the names its `PY_START` callback saw."""
    names: list[str] = []
    sys.monitoring.use_tool_id(tool, "test: a plain tool")
    try:
        # A fresh claim of an id must carry nothing over from its last user.
        assert sys.monitoring.get_events(tool) == 0
        events = sys.monitoring.events
        for event in (events.PY_START, events.PY_RESUME, events.PY_THROW):
            assert sys.monitoring.register_callback(tool, event, None) is None
        sys.monitoring.register_callback(
            tool, events.PY_START, lambda code, offset: names.append(code.co_name)
        )
        sys.monitoring.set_events(tool, events.PY_START)
        script_error_excerpt("")
        sys.monitoring.set_events(tool, 0)
        sys.monitoring.register_callback(tool, events.PY_START, None)
    finally:
        sys.monitoring.free_tool_id(tool)
    return names


def test_the_watch_sees_code_another_tool_on_its_id_turned_off() -> None:
    # Python keeps a location turned off for an id after the tool that did it lets the id go.
    tool = _next_free_id()
    events = sys.monitoring.events
    sys.monitoring.use_tool_id(tool, "test: an earlier tool")
    sys.monitoring.register_callback(
        tool, events.PY_START, lambda code, offset: sys.monitoring.DISABLE
    )
    sys.monitoring.set_events(tool, events.PY_START)
    script_error_excerpt("")
    sys.monitoring.set_events(tool, 0)
    sys.monitoring.register_callback(tool, events.PY_START, None)
    sys.monitoring.free_tool_id(tool)
    watch = CodeWatch(PACKAGE)
    watch.start()
    script_error_excerpt("")
    assert _saw_the_excerpt(watch.stop())
    sys.monitoring.restart_events()


def test_the_watch_leaves_its_id_clean_for_the_next_tool() -> None:
    # Python 3.12 keeps an id's events, callbacks and turned-off locations after `free_tool_id`.
    tool = _next_free_id()
    watch = CodeWatch(PACKAGE)
    watch.start()
    script_error_excerpt("")
    assert watch.stop()
    assert _saw_the_excerpt(_seen_by_a_plain_tool(tool))


#: The fake session's conftest: a watch over the one test named `test_listed`, for code under
#: `root` (a Python expression; `_run` fills it in).
_CONFTEST = """
from pathlib import Path

import gdmutant
from deselected_watch import DeselectedWatch


def pytest_configure(config):
    config.pluginmanager.register(
        DeselectedWatch({{"test_fake.py::test_listed"}}, {root})
    )
"""


def _run(
    pytester: pytest.Pytester,
    body: str,
    conftest_extra: str = "",
    root: str = "Path(gdmutant.__file__).parent",
) -> pytest.RunResult:
    pytester.makeconftest(_CONFTEST.format(root=root) + conftest_extra)
    pytester.makepyfile(
        test_fake="import pytest\nfrom gdmutant.engine.runner import script_error_excerpt\n" + body
    )
    return pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "--no-cov", "-rA", no_reraise_ctrlc=True
    )


def test_a_listed_test_that_calls_gdmutant_fails(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "def test_listed():\n    script_error_excerpt('')\n")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*gdmutant code ran while it ran*", "*script_error_excerpt*"])


@pytest.mark.parametrize(("helpers", "more"), [(12, 3), (9, 0)])
def test_a_failure_names_ten_code_objects_and_counts_the_rest(
    pytester: pytest.Pytester, helpers: int, more: int
) -> None:
    # Watch the fake session's own directory, so its test and its helpers are the code objects.
    defs = "".join(f"def f{n}():\n    pass\n" for n in range(helpers))
    calls = "".join(f"    f{n}()\n" for n in range(helpers))
    result = _run(pytester, defs + "def test_listed():\n" + calls, root="Path(__file__).parent")
    result.assert_outcomes(passed=1, errors=1)
    # As sets: a wide terminal prints the message again, whole, in the short summary.
    named = {
        line for line in result.stdout.lines if line.startswith(f"  {pytester.path.as_posix()}")
    }
    assert len(named) == 10, result.stdout.lines
    counted = {line for line in result.stdout.lines if line.startswith("  ... and ")}
    assert counted == ({f"  ... and {more} more"} if more else set()), result.stdout.lines


def test_a_listed_test_that_runs_no_gdmutant_code_passes(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "def test_listed():\n    assert sorted([2, 1]) == [1, 2]\n")
    result.assert_outcomes(passed=1)


def test_an_unlisted_test_may_call_gdmutant(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "def test_other():\n    script_error_excerpt('')\n")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    "fixture",
    [
        "@pytest.fixture\ndef f():\n    script_error_excerpt('')\n",
        "@pytest.fixture\ndef f():\n    yield\n    script_error_excerpt('')\n",
    ],
    ids=["setup", "teardown"],
)
def test_a_listed_tests_fixture_counts(pytester: pytest.Pytester, fixture: str) -> None:
    result = _run(pytester, fixture + "\ndef test_listed(f):\n    pass\n")
    result.assert_outcomes(passed=1, errors=1)


def test_an_autouse_fixture_in_conftest_counts(pytester: pytest.Pytester) -> None:
    autouse = (
        "\nimport pytest\nfrom gdmutant.engine.runner import script_error_excerpt\n\n\n"
        "@pytest.fixture(autouse=True)\ndef _every_test():\n    script_error_excerpt('')\n"
    )
    result = _run(pytester, "def test_listed():\n    pass\n", autouse)
    result.assert_outcomes(passed=1, errors=1)


def test_an_interrupted_listed_test_gives_its_tool_id_back(pytester: pytest.Pytester) -> None:
    # A session stopped inside a listed test never reaches its teardown report, the place the watch
    # normally stops. The id must still come back, or every later watch in this process loses one.
    free_before = [tool for tool in range(6) if sys.monitoring.get_tool(tool) is None]
    _run(pytester, "def test_listed():\n    raise KeyboardInterrupt\n")
    assert [tool for tool in range(6) if sys.monitoring.get_tool(tool) is None] == free_before
