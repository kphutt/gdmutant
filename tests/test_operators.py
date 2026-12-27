"""Tests for the language-neutral operator catalog."""

import pytest

from gdmutant.engine.operators import (
    ARITHMETIC,
    BOOLEAN,
    CATALOG,
    COMPARISON,
    COMPOUND_ASSIGN,
    CONSTANT,
    LOGICAL_NOT,
    MODULO,
    NUMERIC,
    TableOperator,
    all_replacements,
    applies,
)

_TABLE_OPS = [op for op in CATALOG if isinstance(op, TableOperator)]
#: Operators whose swaps are a reversible pairing. `modulo` (one-directional) and `logical-not`
#: (a deletion to "") are non-involutive by design and are exercised by their own tests below.
_INVOLUTIVE_OPS = [COMPARISON, BOOLEAN, ARITHMETIC, CONSTANT, COMPOUND_ASSIGN]


def test_comparison_swaps() -> None:
    assert COMPARISON.replacements(">") == (">=",)
    assert COMPARISON.replacements(">=") == (">",)
    assert COMPARISON.replacements("==") == ("!=",)
    assert COMPARISON.replacements("!=") == ("==",)


def test_boolean_swaps() -> None:
    assert BOOLEAN.replacements("and") == ("or",)
    assert BOOLEAN.replacements("or") == ("and",)
    assert BOOLEAN.replacements("&&") == ("||",)
    assert BOOLEAN.replacements("||") == ("&&",)


def test_arithmetic_swaps() -> None:
    assert ARITHMETIC.replacements("+") == ("-",)
    assert ARITHMETIC.replacements("/") == ("*",)


def test_constant_boolean_swaps() -> None:
    assert CONSTANT.replacements("true") == ("false",)
    assert CONSTANT.replacements("false") == ("true",)


def test_compound_assignment_swaps() -> None:
    assert COMPOUND_ASSIGN.replacements("+=") == ("-=",)
    assert COMPOUND_ASSIGN.replacements("-=") == ("+=",)
    assert COMPOUND_ASSIGN.replacements("*=") == ("/=",)
    assert COMPOUND_ASSIGN.replacements("/=") == ("*=",)
    assert COMPOUND_ASSIGN.replacements("=") == ()  # plain assignment is not mutated


def test_modulo_swaps() -> None:
    # Directional (not a reversible pairing): `%` -> `*`/`/`, but `*`/`/` are left to ARITHMETIC.
    assert MODULO.replacements("%") == ("*", "/")
    assert MODULO.replacements("*") == ()
    assert MODULO.replacements("/") == ()


def test_logical_not_deletes() -> None:
    # Removing `not` is modelled as a swap to the empty string; the adapter's NF-5 re-parse guards
    # any result that wouldn't parse.
    assert LOGICAL_NOT.replacements("not") == ("",)
    assert LOGICAL_NOT.replacements("!") == ("",)
    assert applies(LOGICAL_NOT, "not") is True
    assert LOGICAL_NOT.replacements("and") == ()  # only the `not` keyword


def test_numeric_bump() -> None:
    assert NUMERIC.replacements("0") == ("1", "-1")
    assert NUMERIC.replacements("5") == ("6", "4")
    assert NUMERIC.replacements("42") == ("43", "41")


def test_numeric_bump_handles_negative_literals() -> None:
    # gdtoolkit folds the sign into the NUMBER token, so "-5" is a single token.
    assert NUMERIC.replacements("-5") == ("-4", "-6")
    assert NUMERIC.replacements("-1") == ("0", "-2")


def test_numeric_bump_moves_a_float_by_one_unit_of_its_written_precision() -> None:
    # A whole 1.0 would be the wrong size of change: a 0.016 frame delta shifted to 1.016 is a
    # mutant any test that reaches the line kills, which raises the score without measuring
    # anything. One unit of the precision the author wrote is instead the off-by-a-bit bug a tuned
    # constant plausibly has, so a survivor there is a real, unpinned value.
    assert NUMERIC.replacements("3.5") == ("3.6", "3.4")
    assert NUMERIC.replacements("0.016") == ("0.017", "0.015")
    assert NUMERIC.replacements("-3.5") == ("-3.4", "-3.6")


def test_numeric_bump_carries_a_float_across_its_own_decimal_point() -> None:
    # The bump is arithmetic on the whole number, not a digit edit, so 0.9 bumped up is 1.0 rather
    # than a rolled-over 0.0 and 1.0 bumped down is 0.9 rather than a borrowed 0.10.
    assert NUMERIC.replacements("0.9") == ("1.0", "0.8")
    assert NUMERIC.replacements("1.0") == ("1.1", "0.9")


def test_numeric_bump_keeps_a_floats_bare_or_trailing_point() -> None:
    # GDScript accepts both `.5` and `1.`, and a mutant has to stay the form it started as, or it
    # reformats the line as well as mutating it. `.9` is where that gives way: the integer digit is
    # needed to write the value at all, so it appears.
    assert NUMERIC.replacements(".5") == (".6", ".4")
    assert NUMERIC.replacements("1.") == ("2.", "0.")
    assert NUMERIC.replacements(".9") == ("1.0", ".8")


def test_numeric_bump_leaves_an_exponent_suffix_alone() -> None:
    # Bumping the mantissa bumps the value; rewriting the exponent would be a far larger, different
    # mutation. The suffix comes back exactly as written, sign and case included.
    assert NUMERIC.replacements("1.5e-3") == ("1.6e-3", "1.4e-3")
    assert NUMERIC.replacements("1.5E+10") == ("1.6E+10", "1.4E+10")
    assert NUMERIC.replacements("1e3") == ("2e3", "0e3")


def test_numeric_bump_works_in_a_hex_or_binary_literals_own_base() -> None:
    # ±1 means ±1 of the value, written back in the base the literal uses -- not ±1 on its digits.
    assert NUMERIC.replacements("0x1f") == ("0x20", "0x1e")
    assert NUMERIC.replacements("0b1010") == ("0b1011", "0b1001")
    assert NUMERIC.replacements("-0xff") == ("-0xfe", "-0x100")


def test_numeric_bump_keeps_hex_digit_case_and_written_width() -> None:
    # `0x0F` is a deliberate two-nibble constant and its mutants read as ones too. Padding only ever
    # adds, so the bump that needs a third nibble still gets it.
    assert NUMERIC.replacements("0xFF") == ("0x100", "0xFE")
    assert NUMERIC.replacements("0x0F") == ("0x10", "0x0E")


def test_a_radix_literal_is_bumped_correctly_across_zero() -> None:
    # Zero is where a radix bump has to decide its own sign, and it is reachable from both sides:
    # `0x1` down is `0x0`, and `0x0` down is `-0x1`. Getting the boundary wrong writes either a
    # non-canonical `-0x0` or a literal whose sign is silently flipped -- an off-by-one in a sign
    # test, which is the exact shape of bug this tool exists to catch in other people's code.
    assert NUMERIC.replacements("0x1") == ("0x2", "0x0")
    assert NUMERIC.replacements("0x0") == ("0x1", "-0x1")
    assert NUMERIC.replacements("0b1") == ("0b10", "0b0")
    assert NUMERIC.replacements("0b0") == ("0b1", "-0b1")


def test_numeric_bump_keeps_decimal_zero_padding() -> None:
    # `007` is written three digits wide on purpose; bumping it to `8` would reformat the line.
    # Two digits is the narrowest padding there is, so it is the boundary worth naming. The width
    # is counted in digits, so a separator sitting between them must not be counted into it.
    assert NUMERIC.replacements("007") == ("008", "006")
    assert NUMERIC.replacements("07") == ("08", "06")
    assert NUMERIC.replacements("0_007") == ("0_008", "0_006")


def test_numeric_bump_regroups_digit_separators() -> None:
    # A separated literal keeps its spacing, including through the bump that changes the digit
    # count -- `1_000_000` down is `999_999`, not `1000_000` or an unreadable `999999`.
    assert NUMERIC.replacements("1_000_000") == ("1_000_001", "999_999")
    assert NUMERIC.replacements("999_999") == ("1_000_000", "999_998")
    assert NUMERIC.replacements("0b1010_1010") == ("0b1010_1011", "0b1010_1001")
    assert NUMERIC.replacements("1_000.5") == ("1_000.6", "1_000.4")
    assert NUMERIC.replacements("0.000_001") == ("0.000_002", "0.000_000")


def test_an_irregularly_separated_literal_loses_its_spacing_not_its_mutants() -> None:
    # Separators that aren't evenly spaced describe no grouping to carry onto a different digit
    # count, so the mutant is written plain. That is not the same as dropping it: the operator used
    # to skip every separated literal outright, which is the coverage hole this all closes.
    assert NUMERIC.replacements("1_00_000") == ("100001", "99999")


def test_numeric_skips_anything_that_is_not_a_literal() -> None:
    # "-0" and "-0.0" are excluded as well: neither is a real negative literal, and their bumps
    # wouldn't round-trip. `0b1234` is shaped like a radix literal but does not fit base 2, and
    # `1__0` / `1_` put a separator where no language allows one, so none of them is a number.
    for non_literal in (
        "and",
        "",
        "-",
        ".",
        "e3",
        "-0",
        "-0.0",
        "-0x0",
        "0b1234",
        "1__0",
        "1_",
        "0X1f",
        "٣",  # noqa: RUF001 (Arabic-Indic 3: a digit, but not one any of these languages writes)
    ):
        assert NUMERIC.replacements(non_literal) == (), f"unexpectedly mutated {non_literal!r}"


def test_numeric_bump_is_reversible_across_every_literal_form() -> None:
    # n is reachable from each of its bumps, so every numeric mutation can be undone -- and for
    # each form below the *spelling* comes back too, not just the value.
    for token in (
        "0",
        "1",
        "7",
        "100",
        "-1",
        "-5",
        "007",
        "3.5",
        "-3.5",
        "0.016",
        ".5",
        "1.",
        "1.5e-3",
        "0x1f",
        "0b1010",
        "1_000_000",
        "999_999",
    ):
        for repl in NUMERIC.replacements(token):
            assert token in NUMERIC.replacements(repl), f"{token} -> {repl} is not reversible"


def test_a_bump_that_changes_the_digit_count_returns_the_value_not_the_spelling() -> None:
    # Reversibility's bounded limit, pinned as a class rather than by example, because the token
    # list above deliberately holds only forms that round-trip exactly and would otherwise make the
    # gap look narrower than it is. A literal's written shape lives in its digits, so a bump that
    # changes how many there are can erase the thing recording it. Four mechanisms, one cause.
    for original, bumped, restored in (
        ("0xFF", "0x100", "0x0ff"),  # no letters left to say it was written uppercase
        ("099", "100", "99"),  # as wide as the original, so no longer visibly zero-padded
        ("1_00", "99", "100"),  # too short to place a separator in
        (".9", "1.0", "0.9"),  # had to grow the integer digit the original left off
    ):
        assert bumped in NUMERIC.replacements(original), original
        assert original not in NUMERIC.replacements(bumped), original
        assert restored in NUMERIC.replacements(bumped), original
    # The value always does come back; it is only the spelling that does not.
    assert int("0x0ff", 16) == int("0xFF", 16)
    assert int("99") == int("099")
    assert int("100") == int("1_00")
    assert float("0.9") == float(".9")


def test_non_applicable_token_yields_nothing() -> None:
    assert COMPARISON.replacements("and") == ()
    assert applies(COMPARISON, "and") is False
    assert applies(COMPARISON, ">") is True
    assert applies(NUMERIC, "9") is True
    assert applies(NUMERIC, "x") is False


@pytest.mark.parametrize("op", _TABLE_OPS)
def test_no_table_operator_maps_a_token_to_itself(op: TableOperator) -> None:
    # A mutation must change something — a no-op "mutant" would always survive and mean nothing.
    for token, repls in op.table.items():
        assert token not in repls, f"{op.id} maps {token!r} to itself"


@pytest.mark.parametrize("op", _INVOLUTIVE_OPS)
def test_swap_operators_are_involutive(op: TableOperator) -> None:
    # The reversible-pairing operators only (see _INVOLUTIVE_OPS): every swap can be undone, so a
    # mutation is always a clean flip. `modulo` and `logical-not` are intentionally not in this set.
    for token, repls in op.table.items():
        for repl in repls:
            assert token in op.replacements(repl), f"{op.id}: {token}->{repl} is not reversible"


def test_catalog_has_unique_ids() -> None:
    ids = [op.id for op in CATALOG]
    assert len(ids) == len(set(ids))


def test_catalog_contents() -> None:
    assert CATALOG == (
        COMPARISON,
        BOOLEAN,
        ARITHMETIC,
        CONSTANT,
        NUMERIC,
        COMPOUND_ASSIGN,
        MODULO,
        LOGICAL_NOT,
    )


def test_all_replacements_collects_across_catalog() -> None:
    assert all_replacements(">") == [("comparison", ">=")]
    assert all_replacements("and") == [("boolean", "or")]
    assert all_replacements("0") == [("numeric", "1"), ("numeric", "-1")]
    assert all_replacements("nonsense") == []


def test_all_replacements_respects_a_custom_catalog() -> None:
    only_bool = (BOOLEAN,)
    assert all_replacements(">", catalog=only_bool) == []
    assert all_replacements("or", catalog=only_bool) == [("boolean", "and")]


def test_numeric_bump_drops_a_float_mutant_the_double_cannot_represent() -> None:
    # A float literal is an IEEE-754 double, so past ~17 significant digits a +/-1 in the last
    # written place lands on the SAME double -- a mutant that is a byte-identical program. It can
    # never be killed, so it would be reported as a survivor forever, telling a reader to close a
    # gap where no bug can exist: a silently wrong survivor report, the one failure this engine
    # must not have. `0.0174532925199432957` is degrees-to-radians, a constant real Godot code
    # carries, and BOTH its bumps are unrepresentable -- so it yields no mutant at all, which is
    # correct: at that precision there is no off-by-one this file can express.
    assert NUMERIC.replacements("0.0174532925199432957") == ()
    assert float("0.0174532925199432958") == float("0.0174532925199432957")  # why: same double

    # Only the unrepresentable side is dropped, never a real one. sqrt(2)'s down-bump is a genuinely
    # different double and survives; its up-bump is not and does not.
    assert NUMERIC.replacements("1.4142135623730951") == ("1.4142135623730950",)
    assert float("1.4142135623730950") != float("1.4142135623730951")

    # An ordinary float is untouched: every bump here is exactly representable.
    assert NUMERIC.replacements("0.5") == ("0.6", "0.4")
    # An int literal is never float-tested at all -- GDScript stores it as an int, so it is exact
    # up to the 64-bit limit (see the next test).
    assert NUMERIC.replacements("9007199254740993") == ("9007199254740994", "9007199254740992")


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        # Godot stores an integer above 2**63 - 1 as 2**63 - 1, so a bump past it changes nothing.
        ("9223372036854775807", ("9223372036854775806",)),
        ("0x7fffffffffffffff", ("0x7ffffffffffffffe",)),
        ("0b" + "1" * 63, ("0b" + "1" * 62 + "0",)),
        # The sign is applied after the digits are read, so the limit is the same below zero.
        ("-9223372036854775807", ("-9223372036854775806",)),
        ("-0x7fffffffffffffff", ("-0x7ffffffffffffffe",)),
        # One short of the limit, both bumps are real.
        ("9223372036854775806", ("9223372036854775807", "9223372036854775805")),
        ("-9223372036854775806", ("-9223372036854775805", "-9223372036854775807")),
        # One past it, the only real bump would need two steps.
        ("9223372036854775808", ()),
        ("-9223372036854775808", ()),
        ("0xFFFFFFFFFFFFFFFF", ()),
    ],
)
def test_numeric_bump_drops_an_integer_past_the_64_bit_limit(
    literal: str, expected: tuple[str, ...]
) -> None:
    assert NUMERIC.replacements(literal) == expected


def test_numeric_bump_survives_an_absurdly_long_literal_instead_of_aborting_the_run() -> None:
    # Python refuses int() on a >4300-digit string, and that is a hard error, not a value. No real
    # GDScript carries such a literal, but one pathological constant must not take down a whole
    # mutation run -- the file is simply left with no mutant at that site.
    assert NUMERIC.replacements("1" * 4400) == ()
    assert NUMERIC.replacements("0" * 40 + "1") != ()  # a merely-long literal still bumps normally
