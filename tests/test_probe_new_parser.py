"""Never merged: what gdtoolkit 4.8.0 changes for gdmutant."""

from importlib.metadata import version

from gdtoolkit.parser import parser as gdparser

from gdmutant.adapters.gdscript import apply_mutant, generate_mutants
from gdmutant.engine.spans import text_at


def _parses(source: str) -> bool:
    try:
        gdparser.parse(source, gather_metadata=True)
    except Exception:
        return False
    return True


def test_the_new_parser_is_installed() -> None:
    assert version("gdtoolkit") == "4.8.0"


def test_unary_plus_before_a_call_now_runs() -> None:
    source = "func f(x: int) -> float:\n\treturn -float(x)\n"
    mutants = [m for m in generate_mutants("a.gd", source) if m.replacement == "+"]
    assert len(mutants) == 1
    assert apply_mutant(mutants[0], source)[1]


def test_strings_over_several_lines_give_right_mutants() -> None:
    source = (
        'var a = "one > two\n  - three # and"\n'
        "var b = 'x + y\n  z' + str(1)\n"
        "func f(x: int) -> String:\n"
        '\tprint("p\n- q")\n'
        "\tif x > 1:\n"
        '\t\treturn "a\n > b" + str(x - 2)\n'
        '\treturn ""\n'
    )
    assert _parses(source)
    mutants = list(generate_mutants("a.gd", source))
    seen = [(m.span.line, m.operator_id, text_at(source, m.span), m.replacement) for m in mutants]
    for m in mutants:
        assert text_at(source, m.span) == m.original
        assert apply_mutant(m, source)[1], m
    wanted = [(8, "comparison", ">", ">="), (10, "arithmetic", "-", "+")]
    assert [row for row in seen if row in wanted] == wanted, seen
    assert not [row for row in seen if row[0] in (1, 2, 3, 6, 7, 9)], seen
