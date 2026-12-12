"""The inlined operator reference must stay identical to the docs page it was taken from.

`gdmutant/engine/survivor_reference.py` ships the reference inside the wheel, because `docs/` does
not ship and the HTML report has to explain a survivor with no network. That makes two copies of
the same prose, so this test is the thing that keeps them one fact: edit
`docs/survivors/README.md` and the suite fails, pointing at the constant to update.
"""

import re
from pathlib import Path

from markdown_headings import headings

from gdmutant.adapters.gdscript import find_sites, generate_mutants
from gdmutant.engine.explain import ENUM_SECTION, context_section, doc_url
from gdmutant.engine.operators import COMPARISON, NUMERIC
from gdmutant.engine.survivor_reference import SURVIVOR_REFERENCE

PAGE = Path(__file__).resolve().parent.parent / "docs" / "survivors" / "README.md"
GUIDE = PAGE.parent.parent / "gdmutant-guide.md"


def _body(operator: str, label: str) -> str:
    """One labelled paragraph of an entry — the text a reader actually acts on."""
    return dict(SURVIVOR_REFERENCE[operator])[label]


def _sections_from_the_page() -> dict[str, list[tuple[str, str]]]:
    """Parse the docs page into ``{operator id: [(label, body), …]}``.

    The page's per-operator entries are `## Heading` sections whose body is a run of `**Label**`
    paragraphs. Parsing lives here, in the test, rather than in shipped code: a regex over prose is
    exactly the fragile thing that belongs where a failure is loud and the fix obvious.
    """
    text = re.sub(r"^---.*?---\s*", "", PAGE.read_text(encoding="utf-8"), flags=re.S)
    parts = re.split(r"^##\s+(.+)$", text, flags=re.M)
    out: dict[str, list[tuple[str, str]]] = {}
    for heading, body in zip(parts[1::2], parts[2::2], strict=True):
        # GitHub's heading slug, which is what `doc_url`'s anchor resolves against.
        slug = re.sub(r"[^a-z0-9 -]", "", heading.strip().lower()).replace(" ", "-")
        sections = []
        for line in body.splitlines():
            # A label is bold at the START of a line. Bold mid-sentence is emphasis in the body and
            # must not be mistaken for one. Trailing punctuation is optional because the labels are
            # "The change:" but also "Equivalent mutant?" — requiring a colon silently dropped the
            # equivalence section, which is the triage signal.
            match = re.match(r"^\*\*(.+?)\*\*\s*(.*)$", line.strip())
            if match:
                sections.append((match.group(1).rstrip(":"), match.group(2)))
        if sections:
            out[slug] = sections
    return out


def test_every_operator_section_matches_the_docs_page_word_for_word() -> None:
    assert {k: tuple(v) for k, v in _sections_from_the_page().items()} == SURVIVOR_REFERENCE


def test_each_key_is_the_anchor_the_more_link_points_at() -> None:
    # The report's inline expansion and the console's `more` link must resolve to the same section,
    # not two parallel contracts that can drift.
    for operator in SURVIVOR_REFERENCE:
        assert doc_url(operator).endswith(f"#{operator}")


def test_every_entry_carries_the_equivalent_mutant_triage_signal() -> None:
    # "Is this survivor legitimate?" is the question a reader has once they understand the change;
    # an entry missing it sends them to a browser tab the offline report exists to avoid.
    for operator, sections in SURVIVOR_REFERENCE.items():
        labels = [label for label, _ in sections]
        assert "Equivalent mutant?" in labels, operator
        assert all(body for _, body in sections), operator


# The tests above pin the two copies of the reference to each other. Passing them proves only that
# the page and the shipped constant say the same thing, never that the thing is true. The tests
# below check the claims themselves against the code that generates the mutants, so a wrong
# explanation cannot stay synchronised into every report.


def test_the_modulo_entry_blames_the_missing_assertion_not_a_clean_multiple() -> None:
    # The old text said a modulo mutant survives because "every test input is a clean multiple,
    # where `%`, `*`, and `/` can produce indistinguishable results". Under a clean multiple those
    # operators are as distinguishable as they ever get: 6 % 3 is 0, 6 * 3 is 18, 6 / 3 is 2. The
    # reader was told the test that works (a clean multiple plus a real assertion) cannot work.
    assert 6 % 3 != 6 * 3 and 6 % 3 != 6 / 3
    body = _body("modulo", "Why it survived")
    assert "nothing pins the exact result" in body  # arithmetic's reason, which is the real one
    assert "clean multiple" in body and "not the cause" in body  # and the old claim, retracted


def test_the_comparison_entry_covers_the_equality_swaps_it_is_used_for() -> None:
    # `==` and `!=` are exact complements, so they differ on EVERY input, not at a boundary. Both
    # are in the operator's table and `==` is named in the entry's own "The change" line, so an
    # entry that explains only `>` against `>=` misdiagnoses half of what it covers.
    assert COMPARISON.replacements("==") == ("!=",) and COMPARISON.replacements("!=") == ("==",)
    body = _body("comparison", "Why it survived")
    assert "`==`" in body and "`!=`" in body


def test_the_numeric_entry_covers_every_literal_form_the_operator_mutates() -> None:
    # The entry used to tell a reader that a float, hex or separated literal produced no mutant.
    # That was true, and it is the gap that got closed, so the disclosure had to go with it: a stale
    # limitation is worse than none, because it sends someone to widen a test already covered.
    for literal in ("0.5", "2.5", "0xFF", "1_000"):
        assert NUMERIC.replacements(literal) != (), literal
    body = _body("numeric", "The change")
    assert "floats" in body and "hex" in body
    assert "no mutant" not in body


def test_the_enum_entry_is_as_wide_as_the_router_that_sends_mutants_to_it() -> None:
    # `context_section` routes any mutant whose line falls inside an `enum { }` block here, not
    # only the `numeric` ones, so an arithmetic mutant on a computed member reads this entry too.
    assert context_section("+", 2, 8, ["enum Cell {", "\tA = 1 + 0,", "}"]) == ENUM_SECTION
    assert "arithmetic" in _body("enum-member", "The change")


def test_the_compound_assign_entry_does_not_claim_a_string_line_is_untouched() -> None:
    # The compound-assign operator skips a string `+=`, but the line still gets a statement
    # deletion, so "not mutated at all" said more than was true.
    assert "not mutated at all" not in _body("compound-assign", "The change")
    assert "statement-deletion" in _body("compound-assign", "The change")


def test_the_exclusions_umbrella_describes_the_inert_shape_as_well_as_the_invalid_ones() -> None:
    # Three excluded shapes rest on `String` having no `-`, so their mutant is code GDScript
    # rejects. The fourth, a property initializer no getter can read back, is valid GDScript that
    # merely stores a value nothing reads: it parses (find_sites parses before it selects), so a
    # reader auditing the exclusions was sent looking for a syntax error that is not there.
    dead_initializer_mutant = "var m = 31 :\n\tget:\n\t\treturn 5\n"
    assert [site.token for site in find_sites(dead_initializer_mutant)] == ["5"]
    umbrella = PAGE.read_text(encoding="utf-8").split("### What is never generated")[1]
    assert "inert" in umbrella.split("\n## ")[0]


#: The lifecycle boilerplate candidates the page lists, each checked for automatic suppression.
BOILERPLATE_CANDIDATES = {
    "`_notification`",
    "`_base = null`",
    "default-parameter constants on `_init`",
    "default-parameter constants on helpers",
}
#: One small script holding every candidate shape above.
BOILERPLATE_SCRIPT = (
    "var _base = null\n"
    "func _init(size = 4):\n\t_base = size\n"
    "func _notification(what):\n\tif what == NOTIFICATION_PREDELETE:\n\t\t_base = null\n"
    "func helper(step = 1, on = true):\n\treturn step if on else 0\n"
)


def test_every_boilerplate_candidate_is_listed_and_none_is_suppressed_without_a_rule() -> None:
    # ADR-0031 section 2: a rule may suppress a mutant only with a cited documentation page, and
    # each candidate is listed either way. No rule exists, so the page must list every candidate as
    # not suppressed, with what was searched, and the generator must leave all of them in the score.
    text = PAGE.read_text(encoding="utf-8")
    # Above the first `##`, so the operator sections' parser above never reads it as one of them.
    assert text.index("### Lifecycle boilerplate") < text.index("\n## ")
    section = text.split("### Lifecycle boilerplate")[1].split("\n#")[0]
    assert "Web searches for a mutation tool" in section
    entries = re.findall(r"^- \*\*(.+?): (.+?)\.\*\*(.*?)(?=^- |\Z)", section, flags=re.M | re.S)
    assert sorted(name for _, name, _ in entries) == sorted(BOILERPLATE_CANDIDATES)
    for outcome, name, body in entries:
        assert outcome == "Not suppressed", name
        assert "Searched:" in body and "https://docs.godotengine.org/" in body, name
    mutants = generate_mutants("boilerplate.gd", BOILERPLATE_SCRIPT)
    # A mutant on each shape: `_init`'s default, `_notification`, `_base = null`, a helper default.
    made = {(m.span.line, m.operator_id, m.original) for m in mutants}
    assert made >= {
        (2, "numeric", "4"),
        (5, "comparison", "=="),
        (6, "statement-deletion", "_base = null"),
        (7, "numeric", "1"),
        (7, "constant", "true"),
    }
    assert [m for m in mutants if m.ignore_reason is not None] == []


def test_the_page_is_titled_as_the_readme_links_it() -> None:
    # The README links this page as the survivor reference three times, so a reader who follows
    # one lands on a page with that name.
    assert headings(PAGE.read_text(encoding="utf-8"))[0] == (1, "Survivor reference")


def test_the_guide_and_the_page_both_say_per_file_reports_no_coverage() -> None:
    # `--coverage-analysis per-file` skips a mutant no test reaches, the same as `all` (the guide's
    # Coverage analysis section). The guide's Output schema and this page's "The score" are twins
    # of that one claim, so each must name both settings.
    guide = " ".join(GUIDE.read_text(encoding="utf-8").split())
    page = " ".join(PAGE.read_text(encoding="utf-8").split())
    both = "`--coverage-analysis all` or `per-file`"
    assert f"only with {both}, `NoCoverage`" in guide
    assert f"No coverage appears only with {both}:" in page
