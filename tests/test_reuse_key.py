"""Tests for ADR-0027's reuse key (`engine.reuse`) and the GDScript script walk it hashes
(`adapters.gdscript.dependencies`). Nothing here runs Godot."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import gdmutant.cli as cli
from gdmutant.adapters.gdscript.dependencies import ScriptWalk
from gdmutant.engine.coverage import CoverageAnalysis
from gdmutant.engine.loop import WHOLE_SUITE, MutantPlan
from gdmutant.engine.mutants import Mutant
from gdmutant.engine.reuse import covering_test_files, reuse_key
from gdmutant.engine.spans import Span

PER_FILE = CoverageAnalysis.PER_FILE

_FILES = {
    "project.godot": (
        'config_version=5\n\n[application]\n\nconfig/name="p"\n\n[autoload]\n\nGame="*res://game.gd"\n'
    ),
    "game.gd": "extends Node\n",
    "src/calc.gd": "class_name Calc\nfunc f(a, b) -> bool:\n\treturn a > b\n",
    "tests/test_calc.gd": ('extends "helper.gd"\nfunc test_f():\n\tassert(Calc.new().f(2, 1))\n'),
    "tests/helper.gd": "extends Node\n",
    "tests/test_other.gd": "extends Node\nfunc test_g():\n\tpass\n",
    "unrelated.gd": "extends Node\n",
}


def _project(root: Path, files: dict[str, str] | None = None) -> Path:
    for name, text in (_FILES if files is None else files).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def _settings(root: Path, **changes: object) -> dict[str, str]:
    """What `cli._verdict_settings` gives for a plain run, so every name it records is tested."""
    args = SimpleNamespace(
        runner="gdunit4",
        tests="res://tests",
        godot="godot",
        resume=None,
        save_baseline=None,
        load_baseline=None,
        coverage_analysis="off",
        test_command=None,
        timeout=None,
        coverage_self_check=3,
        allow_failing_tests=False,
    )
    for name, value in changes.items():
        setattr(args, name, value)
    return cli._verdict_settings(args, None, None, str(root), [], measure_godot=False)


_SPAN = Span(3, 11, 3, 12)


def _key(
    root: Path,
    *,
    mutant: Mutant | None = None,
    settings: dict[str, str] | None = None,
    gdmutant_version: str = "1.0.0",
    godot_version: str = "4.4.1.stable",
    coverage: CoverageAnalysis = CoverageAnalysis.OFF,
    plan: MutantPlan = WHOLE_SUITE,
    set_passes: bool = True,
) -> str:
    project = str(root)
    mutated = mutant or Mutant(str(root / "src/calc.gd"), _SPAN, "comparison", ">", ">=")
    selected = [str(root / "tests/test_calc.gd"), str(root / "tests/test_other.gd")]
    walk = ScriptWalk(project, cli._project_scripts(project))
    covering = covering_test_files(coverage, plan, selected, set_passes=set_passes)
    scripts = walk.reached([mutated.path, *covering])
    return reuse_key(
        project,
        mutated,
        Path(mutated.path).read_text(encoding="utf-8"),
        coverage=coverage,
        plan=plan,
        selected=selected,
        set_passes=set_passes,
        scripts=scripts,
        settings=_settings(root) if settings is None else settings,
        gdmutant_version=gdmutant_version,
        godot_version=godot_version,
    )


def _edit(root: Path, name: str) -> None:
    path = root / name
    path.write_text(path.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")


# --- the key -----------------------------------------------------------------------------------


def test_the_key_is_equal_on_two_calls_over_an_unchanged_project(tmp_path: Path) -> None:
    root = _project(tmp_path)
    assert _key(root) == _key(root)


def test_the_key_does_not_depend_on_where_the_project_sits(tmp_path: Path) -> None:
    assert _key(_project(tmp_path / "a")) == _key(_project(tmp_path / "b"))


@pytest.mark.parametrize("left_out", ["since", "shard"])
def test_since_and_shard_leave_the_key_alone(tmp_path: Path, left_out: str) -> None:
    root = _project(tmp_path)
    settings = _settings(root)
    assert left_out in settings
    changed = {**settings, left_out: '{"src/calc.gd": [3]}'}
    assert _key(root, settings=changed) == _key(root, settings=settings)


def test_part_1_the_mutant(tmp_path: Path) -> None:
    root = _project(tmp_path)
    other = Mutant(str(root / "src/calc.gd"), _SPAN, "comparison", ">", "<")
    assert _key(root, mutant=other) != _key(root)


def test_part_2_the_mutated_files_source(tmp_path: Path) -> None:
    root = _project(tmp_path)
    before = _key(root)
    _edit(root, "src/calc.gd")
    assert _key(root) != before


def test_part_3_a_covering_test_files_content(tmp_path: Path) -> None:
    root = _project(tmp_path)
    before = _key(root)
    _edit(root, "tests/test_other.gd")  # reaches nothing; covering only under coverage off
    assert _key(root) != before


def test_part_3_which_files_cover_the_mutant(tmp_path: Path) -> None:
    root = _project(tmp_path)
    one = MutantPlan(files=(str(root / "tests/test_calc.gd"),))
    two = MutantPlan(files=(str(root / "tests/test_calc.gd"), str(root / "tests/test_other.gd")))
    per_file = CoverageAnalysis.PER_FILE
    assert _key(root, coverage=per_file, plan=one) != _key(root, coverage=per_file, plan=two)


@pytest.mark.parametrize("name", ["tests/helper.gd", "game.gd"])
def test_part_4_a_reached_script(tmp_path: Path, name: str) -> None:
    """`tests/helper.gd` is loaded only by a test file, and `game.gd` is an autoload."""
    root = _project(tmp_path)
    before = _key(root)
    _edit(root, name)
    assert _key(root) != before


def test_a_script_nothing_reaches_leaves_the_key_alone(tmp_path: Path) -> None:
    root = _project(tmp_path)
    before = _key(root)
    _edit(root, "unrelated.gd")
    assert _key(root) == before


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("runner", "gut"),
        ("tests", "res://other"),
        ("godot", "godot4"),
        ("test_command", "run-tests"),
        ("timeout", 9.0),
        ("coverage_analysis", "all"),
        ("coverage_self_check", 5),
        ("allow_failing_tests", True),
    ],
)
def test_part_5_each_setting(tmp_path: Path, setting: str, value: object) -> None:
    root = _project(tmp_path)
    assert _key(root, settings=_settings(root, **{setting: value})) != _key(root)


def test_part_5_failing_tests_is_recorded_as_true_or_false(tmp_path: Path) -> None:
    name = "allow-failing-tests"
    assert _settings(tmp_path)[name] == "false"
    assert _settings(tmp_path, allow_failing_tests=True)[name] == "true"


def test_part_5_excluded_tests(tmp_path: Path) -> None:
    root = _project(tmp_path)
    settings = {**_settings(root), "exclude-tests": '["tests/test_other.gd"]'}
    assert _key(root, settings=settings) != _key(root)


def test_part_5_every_setting_is_tested() -> None:
    """A new name in `_verdict_settings` needs a test above, or a reason to leave it out."""
    tested = {"runner", "tests", "godot", "command", "timeout", "coverage-analysis"}
    tested |= {"coverage-self-check", "exclude-tests", "since", "shard", "godot-version"}
    tested |= {"allow-failing-tests"}
    assert set(_settings(Path("."))) == tested


def test_part_5_the_gdmutant_version(tmp_path: Path) -> None:
    root = _project(tmp_path)
    assert _key(root, gdmutant_version="1.0.1") != _key(root)


def test_part_5_the_godot_version(tmp_path: Path) -> None:
    root = _project(tmp_path)
    assert _key(root, godot_version="4.5.stable") != _key(root)


def test_the_godot_version_is_the_one_passed_in_not_the_settings_one(tmp_path: Path) -> None:
    root = _project(tmp_path)
    settings = {**_settings(root), "godot-version": "something else"}
    assert _key(root, settings=settings) == _key(root)


@pytest.mark.parametrize(
    ("coverage", "plan"),
    [
        (CoverageAnalysis.OFF, WHOLE_SUITE),
        (CoverageAnalysis.ALL, WHOLE_SUITE),
        (PER_FILE, WHOLE_SUITE),
        (CoverageAnalysis.OFF, MutantPlan(files=("tests/test_calc.gd",))),
    ],
)
def test_set_passes_leaves_the_key_alone_where_it_cannot_change_the_covering_files(
    tmp_path: Path, coverage: CoverageAnalysis, plan: MutantPlan
) -> None:
    root = _project(tmp_path)
    keys = {_key(root, coverage=coverage, plan=plan, set_passes=passes) for passes in (True, False)}
    assert len(keys) == 1


def test_set_passes_changes_the_key_where_it_changes_the_covering_files(tmp_path: Path) -> None:
    root = _project(tmp_path)
    plan = MutantPlan(files=(str(root / "tests/test_calc.gd"),))
    keys = {_key(root, coverage=PER_FILE, plan=plan, set_passes=passes) for passes in (True, False)}
    assert len(keys) == 2


# --- the covering test files -------------------------------------------------------------------


def _direct_key(root: Path, scripts: list[str], **changes: object) -> str:
    """`reuse_key` called on its own, with the scripts given rather than walked."""
    arguments: dict[str, Any] = {
        "coverage": CoverageAnalysis.OFF,
        "plan": WHOLE_SUITE,
        "selected": [str(root / "tests/test_calc.gd")],
        "set_passes": True,
        "scripts": scripts,
        "settings": {},
        "gdmutant_version": "1",
        "godot_version": "4",
    } | changes
    mutant = Mutant(str(root / "src/calc.gd"), _SPAN, "comparison", ">", ">=")
    return reuse_key(str(root), mutant, "source", **arguments)


def test_part_3_counts_a_covering_test_file_the_scripts_leave_out(tmp_path: Path) -> None:
    root = _project(tmp_path)
    before = _direct_key(root, [])
    _edit(root, "tests/test_calc.gd")
    assert _direct_key(root, []) != before


def test_the_order_the_scripts_come_in_leaves_the_key_alone(tmp_path: Path) -> None:
    root = _project(tmp_path)
    scripts = [str(root / "game.gd"), str(root / "unrelated.gd")]
    assert _direct_key(root, scripts) == _direct_key(root, scripts[::-1])


def test_the_plan_counts_when_its_files_did_not_pass_on_their_own(tmp_path: Path) -> None:
    root = _project(tmp_path)
    keys = {
        _direct_key(
            root,
            [],
            coverage=PER_FILE,
            plan=MutantPlan(files=(str(root / name),)),
            set_passes=False,
        )
        for name in ("tests/test_calc.gd", "tests/test_other.gd")
    }
    assert len(keys) == 2


@pytest.mark.parametrize("coverage", [CoverageAnalysis.OFF, CoverageAnalysis.ALL])
def test_without_per_file_every_selected_test_file_covers(coverage: CoverageAnalysis) -> None:
    plan = MutantPlan(files=("tests/a.gd",))
    selected = ["tests/a.gd", "tests/b.gd"]
    assert covering_test_files(coverage, plan, selected, set_passes=True) == (
        "tests/a.gd",
        "tests/b.gd",
    )


def test_per_file_takes_the_mutants_plan() -> None:
    plan = MutantPlan(files=("tests/a.gd",))
    assert covering_test_files(PER_FILE, plan, ["tests/a.gd", "tests/b.gd"], set_passes=True) == (
        "tests/a.gd",
    )


def test_per_file_with_a_whole_suite_plan_takes_every_selected_file() -> None:
    selected = ["tests/a.gd", "tests/b.gd"]
    assert covering_test_files(PER_FILE, WHOLE_SUITE, selected, set_passes=True) == tuple(selected)


def test_per_file_takes_every_selected_file_when_the_set_fails_on_its_own() -> None:
    """The run then falls back to the whole suite (`_Trust`), so every file can decide it."""
    plan = MutantPlan(files=("tests/a.gd",))
    selected = ["tests/a.gd", "tests/b.gd"]
    assert covering_test_files(PER_FILE, plan, selected, set_passes=False) == tuple(selected)


def test_a_per_file_plan_does_not_depend_on_where_the_project_sits(tmp_path: Path) -> None:
    keys = set()
    for name in ("a", "b"):
        root = _project(tmp_path / name)
        plan = MutantPlan(files=(str(root / "tests/test_calc.gd"),))
        keys.add(_key(root, coverage=PER_FILE, plan=plan))
    assert len(keys) == 1


# --- the script walk ---------------------------------------------------------------------------


def _reached(root: Path, files: dict[str, str], start: str = "start.gd") -> set[str]:
    _project(root, files)
    project = str(root)
    walk = ScriptWalk(project, cli._project_scripts(project))
    found = walk.reached([str(root / start)])
    return {Path(p).resolve().relative_to(root.resolve()).as_posix() for p in found}


def _everything(root: Path, files: dict[str, str]) -> set[str]:
    return {name for name in files if name.endswith((".gd", ".cs", ".gdshader"))}


@pytest.mark.parametrize(
    "line",
    [
        'const A = preload("res://lib/a.gd")',
        'var a = load("res://lib/a.gd")',
        'var a = load("lib/a.gd")',
        'var a = ResourceLoader.load("res://lib/a.gd")',
        "var a: A2 = null",
        "var a := [] as Array[A2]",
        "func f():\n\treturn A2.new()",
        'var a = "A2"',
    ],
)
def test_the_walk_follows_a_literal_load_or_a_class_name(tmp_path: Path, line: str) -> None:
    files = {
        "start.gd": f"extends Node\n{line}\n",
        "lib/a.gd": "class_name A2\nextends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd", "lib/a.gd"}


def test_the_walk_reads_a_script_that_starts_with_a_byte_order_mark(tmp_path: Path) -> None:
    files = {
        "start.gd": '\ufeffextends Node\nvar a = load("res://lib/a.gd")\n',
        "lib/a.gd": "extends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd", "lib/a.gd"}


@pytest.mark.parametrize("extends", ['extends "res://lib/a.gd"', "extends A2", "extends A2.Inner"])
def test_the_walk_follows_extends(tmp_path: Path, extends: str) -> None:
    files = {
        "start.gd": f"{extends}\n",
        "lib/a.gd": "class_name A2\nextends Node\nclass Inner:\n\tpass\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd", "lib/a.gd"}


def test_the_walk_repeats_from_each_script_it_reaches(tmp_path: Path) -> None:
    files = {
        "start.gd": 'extends "a.gd"\n',
        "a.gd": "extends Node\nvar b := B2.new()\n",
        "b.gd": 'class_name B2\nextends RefCounted\nclass Inner extends "c.gd":\n\tpass\n',
        "c.gd": "extends RefCounted\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd", "a.gd", "b.gd", "c.gd"}


def test_the_walk_takes_every_autoload(tmp_path: Path) -> None:
    files = {
        "project.godot": '[autoload]\n\nOne="*res://one.gd"\nTwo="res://two.gd"\n; Off="*res://x.gd"\n',
        "start.gd": "extends Node\n",
        "one.gd": "extends Node\n",
        "two.gd": 'extends Node\nconst T = preload("res://three.gd")\n',
        "three.gd": "extends Node\n",
        "x.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd", "one.gd", "two.gd", "three.gd"}


@pytest.mark.parametrize(
    "line",
    [
        'var a = load("lib/a.gd")',  # load: from the project root
        'const A = preload("../lib/a.gd")',  # preload: from the script's folder
        "var a := \u00c92.new()",
    ],
)
def test_the_walk_follows_a_load_from_a_script_in_a_folder(tmp_path: Path, line: str) -> None:
    files = {
        "src/start.gd": f"extends Node\n{line}\n",
        "lib/a.gd": "class_name \u00c92\nextends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files, start="src/start.gd") >= {"src/start.gd", "lib/a.gd"}
    assert "other.gd" not in _reached(tmp_path, files, start="src/start.gd")


def test_a_script_that_is_missing_is_still_in_the_set(tmp_path: Path) -> None:
    """Its hash says it is missing, so it appearing later changes the key."""
    files = {"start.gd": 'extends Node\nconst A = preload("res://gone.gd")\n', "o.gd": ""}
    assert _reached(tmp_path, files) == {"start.gd", "gone.gd"}


_FALLBACKS = [
    "func f(p):\n\treturn load(p)",
    'func f(p):\n\treturn load("res://" + p)',
    "func f(p):\n\treturn ResourceLoader.load(p)",
    'func f():\n\treturn load("res://lib/a.gd".to_lower())',
    'const P = "res://lib/a.gd"\nconst A = preload(P)',
    'var s = preload("res://s.tscn")',
    'var s = load("res://r.tres")',
    'var s = load("scene.tscn")',
    'var s = load("uid://b5y2kj1x")',
    'var s = load("user://x.gd")',
    'var s = load("C:/x.gd")',
    'var s = load("../outside.gd")',
    "var f = load",
    'func f():\n\tResourceLoader.load_threaded_request("res://lib/a.gd")',
    'func f():\n\treturn ResourceLoader.exists("res://lib/a.gd")',
    'func f():\n\treturn Engine.get_singleton("ResourceLoader")',
    "func f(s):\n\treturn str_to_var(s)",
    "func f(d):\n\treturn dict_to_inst(d)",
    'func f(o):\n\treturn o.call("load", "x")',
    "func f(t):\n\tvar g = GDScript.new()\n\tg.source_code = t\n\tg.reload()",
    "func f(t):\n\tvar e = Expression.new()\n\te.parse(t)",
    'func f():\n\tget_tree().change_scene_to_file("res://s.tscn")',
    "func load(p):\n\treturn p",
    'const A = preload("res://lib/\\u0061.gd")',  # escapes: not trusted to be read right
    'const A = preload("res://lib/\\U000061.gd")',
    'const A = preload("res://lib/a\\x2egd")',
    'const A = preload(r"res://lib\\a.gd")',
    'var s = load("\\x75id://b5y2kj1x")',
]


def test_a_backslash_that_names_nothing_does_not_fall_back(tmp_path: Path) -> None:
    files = {"start.gd": 'extends Node\nvar s = "a\\tb\\n"\n', "other.gd": "extends Node\n"}
    assert _reached(tmp_path, files) == {"start.gd"}


@pytest.mark.parametrize("line", _FALLBACKS)
def test_a_load_the_walk_cannot_resolve_takes_every_script(tmp_path: Path, line: str) -> None:
    files = {
        "start.gd": f"extends Node\n{line}\n",
        "lib/a.gd": "extends Node\n",
        "other.gd": "extends Node\n",
        "shaders/s.gdshader": "shader_type canvas_item;\n",
    }
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


def test_a_fallback_anywhere_in_the_walk_takes_every_script(tmp_path: Path) -> None:
    files = {
        "start.gd": 'extends "a.gd"\n',
        "a.gd": 'extends Node\nvar s = preload("res://s.tscn")\n',
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


@pytest.mark.parametrize(
    "autoload", ['S="*res://s.tscn"', 'S="*uid://abc"', "S=*res://x.gd", 'S="*res://../x.gd"']
)
def test_an_autoload_the_walk_cannot_follow_takes_every_script(
    tmp_path: Path, autoload: str
) -> None:
    files = {
        "project.godot": f"[autoload]\n\n{autoload}\n",
        "start.gd": "extends Node\n",
        "x.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


def test_an_unreadable_project_godot_takes_every_script(tmp_path: Path) -> None:
    files = {"start.gd": "extends Node\n", "x.gd": "extends Node\n"}
    (tmp_path / "project.godot").mkdir()
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


def test_a_script_that_does_not_parse_takes_every_script(tmp_path: Path) -> None:
    """It could declare a class_name the walk then misses, wherever it sits."""
    files = {"start.gd": "extends Node\n", "x.gd": "func (:\n"}
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


def test_a_start_the_walk_cannot_parse_takes_every_script(tmp_path: Path) -> None:
    files = {"start.cs": "class X {}\n", "x.gd": "extends Node\n"}
    assert _reached(tmp_path, files, start="start.cs") == _everything(tmp_path, files)


def test_words_that_only_look_like_loads_do_not_fall_back(tmp_path: Path) -> None:
    files = {
        "start.gd": (
            "extends Node\n# load(p) in a comment\n"
            'var url = "https://example.com/a"\nvar loader = 1\nvar downloaded = "loaded"\n'
        ),
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd"}


@pytest.mark.parametrize(
    "name",
    [
        "load",
        "preload",
        "ResourceLoader",
        "load_threaded_request",
        "load_threaded_get",
        "get_singleton",
        "str_to_var",
        "bytes_to_var_with_objects",
        "base64_to_variant",
        "decode_var",
        "get_var",
        "to_native",
        "dict_to_inst",
        "GDScript",
        "Expression",
        "ConfigFile",
        "change_scene_to_file",
        "load_resource_pack",
        "load_extension",
        "add_resource_format_loader",
        "ResourceFormatLoader",
        "ClassDB",
    ],
)
def test_each_name_that_loads_at_run_time_takes_every_script(tmp_path: Path, name: str) -> None:
    files = {"start.gd": f"extends Node\nfunc f(o):\n\treturn o.{name}(1)\n", "b.gd": ""}
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


@pytest.mark.parametrize(
    "path",
    [
        "x.tscn",
        "x.scn",
        "x.tres",
        "x.res",
        "x.gdshader",
        "x.gdshaderinc",
        "x.cs",
        "res://icon.png",
        "user://save.dat",
        "uid://abc",
        "/x.gd",
        "C:/x.gd",
    ],
)
def test_each_path_the_walk_cannot_read_takes_every_script(tmp_path: Path, path: str) -> None:
    files = {"start.gd": f'extends Node\nvar s = "{path}"\n', "b.gd": ""}
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


@pytest.mark.parametrize(
    "line",
    [
        'var a = load("res://a.gd")\nvar b = preload("b.gd")',
        'var a = load("res://a.gd", "", 0)\nvar b = preload("b.gd")',
        'var a = load(r"res://a.gd")\nvar b = preload(r"b.gd")',
        "var a = load(\"\"\"res://a.gd\"\"\")\nvar b = preload('''b.gd''')",
        "var a := A.new()\nvar b := B.new()",
    ],
)
def test_the_walk_follows_every_load_in_a_script(tmp_path: Path, line: str) -> None:
    files = {
        "start.gd": f"extends Node\n{line}\n",
        "a.gd": "class_name A extends Node\n",
        "b.gd": "class_name B\nextends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd", "a.gd", "b.gd"}


def test_text_that_is_not_utf_8_does_not_stop_the_walk(tmp_path: Path) -> None:
    files = {
        "project.godot": '[autoload]\nA="*res://a.gd"\n',
        "start.gd": "extends Node\n",
        "a.gd": "extends Node\n",
        "other.gd": "extends Node\n",
    }
    _project(tmp_path, files)
    for name, comment in (("project.godot", b";"), ("start.gd", b"#")):
        (tmp_path / name).write_bytes((tmp_path / name).read_bytes() + comment + b" \xff\n")
    walk = ScriptWalk(str(tmp_path), cli._project_scripts(str(tmp_path)))
    found = walk.reached([str(tmp_path / "start.gd")])
    assert {Path(p).name for p in found} == {"start.gd", "a.gd"}


def test_settings_outside_the_autoload_section_are_not_autoloads(tmp_path: Path) -> None:
    files = {
        "project.godot": 'config_version=5\n[application]\nrun/main_scene="res://m.tscn"\n',
        "start.gd": "extends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == {"start.gd"}


@pytest.mark.parametrize(
    "literal",
    [
        r'"\n\t\r\a\b\f\v\"\'\\ \u0041 \U000041"',
        r'"lo\\ad"',  # the escape is a backslash, so this is not the name `load`
        r'r"a\qb"',  # a raw string reads no escapes, so `\q` is not refused
    ],
)
def test_escapes_that_name_nothing_do_not_fall_back(tmp_path: Path, literal: str) -> None:
    files = {"start.gd": f"extends Node\nvar s = {literal}\n", "other.gd": "extends Node\n"}
    assert _reached(tmp_path, files) == {"start.gd"}


@pytest.mark.parametrize("literal", [r'"lo\u0061d"', r'"\u30a2"', r'"\U0030a2"', r'"a\qb"'])
def test_escapes_that_spell_a_name_or_cannot_be_read_fall_back(
    tmp_path: Path, literal: str
) -> None:
    files = {
        "start.gd": f"extends Node\nvar s = {literal}\n",
        "a.gd": "class_name \u30a2\nextends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


@pytest.mark.parametrize(
    "line",
    [
        'var s = load("enemy.glb")',
        'var s = preload("skin.material")',
        'var s = load("level.TSCN")',
        'var s = load("res://enemy.glb")',
        'var s = load("lib/a.GD")',
        'var s = load("lib/a.gd.import")',
        'var s = ResourceLoader.load("data.json")',
        'var s = load("A2")',
    ],
)
def test_a_followed_load_of_anything_but_a_gd_path_takes_every_script(
    tmp_path: Path, line: str
) -> None:
    files = {
        "start.gd": f"extends Node\n{line}\n",
        "lib/a.gd": "class_name A2\nextends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == _everything(tmp_path, files)


@pytest.mark.parametrize(
    "extends",
    ['extends "lib/a.GD"', 'extends "scene.tscn"', 'class_name B extends "x.glb"', 'extends "A2"'],
)
def test_an_extends_path_that_is_not_a_gd_path_takes_every_script(
    tmp_path: Path, extends: str
) -> None:
    files = {
        "start.gd": f"{extends}\n",
        "lib/a.gd": "class_name A2\nextends Node\n",
        "other.gd": "extends Node\n",
    }
    assert _reached(tmp_path, files) == _everything(tmp_path, files)
