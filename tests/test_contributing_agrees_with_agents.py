"""CONTRIBUTING.md links AGENTS.md for what it used to copy and states the same mutation rule."""

import importlib.util
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_CONTRIBUTING = (_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
_AGENTS = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
_README = (_ROOT / "README.md").read_text(encoding="utf-8")
_MUTATION_CMD = "uv run python scripts/check_mutation_baseline.py"

_spec = importlib.util.spec_from_file_location(
    "check_backlog", _ROOT / "scripts" / "check_backlog.py"
)
assert _spec is not None and _spec.loader is not None
_FENCES = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_FENCES)


def _slug(heading: str) -> str:
    # GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens.
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


def _heading_slugs(text: str) -> set[str]:
    """The anchors of the headings in `text`. A `#` line inside a fenced code block is a comment,
    not a heading, so the repo's own fence reader blanks those lines first."""
    found = re.findall(r"^#{1,6} (.+)$", _FENCES.outside_fences(text), re.M)
    return {_slug(heading) for heading in found}


def test_a_hash_comment_in_a_code_block_is_not_read_as_a_heading() -> None:
    text = (
        "## Real one\n\n```sh\n# Build · test\n```\n\n~~~\n# Other\n~~~\n\n### After the blocks\n"
    )
    assert _heading_slugs(text) == {"real-one", "after-the-blocks"}


def test_a_shorter_or_different_fence_line_does_not_close_a_code_block() -> None:
    longer = "## Real\n\n````md\n```\n# Inside\n````\n\n## After\n"
    assert _heading_slugs(longer) == {"real", "after"}
    other_character = "## Real\n\n```md\n~~~\n# Inside\n```\n\n## After\n"
    assert _heading_slugs(other_character) == {"real", "after"}
    longer_close = "## Real\n\n```\n# Inside\n`````\n\n## After\n"
    assert _heading_slugs(longer_close) == {"real", "after"}
    indented = "## Real\n\n```\n    ```\n# Inside\n```\n\n## After\n"
    assert _heading_slugs(indented) == {"real", "after"}


def test_it_links_the_non_goals_and_the_heading_exists() -> None:
    assert "](AGENTS.md#non-goals-v01)" in _CONTRIBUTING
    assert "non-goals-v01" in _heading_slugs(_AGENTS)


def test_it_links_build_test_and_the_heading_exists() -> None:
    assert "](AGENTS.md#build--test)" in _CONTRIBUTING
    assert "build--test" in _heading_slugs(_AGENTS)


def test_it_keeps_no_copy_of_the_non_goals_or_the_dev_loop() -> None:
    lowered = _CONTRIBUTING.lower()
    assert "coverage-gated" not in lowered
    assert "advisory" not in lowered
    assert "dev.py lint" not in lowered
    assert "verify_local.py --" not in lowered
    assert "GDMUTANT_GODOT" not in _CONTRIBUTING


def test_the_readme_does_not_say_contributing_holds_the_dev_loop() -> None:
    lines = [line for line in _README.splitlines() if "](CONTRIBUTING.md)" in line]
    assert lines
    assert not [line for line in lines if "dev.py" in line or "dev loop" in line.lower()]


def test_it_keeps_exactly_one_verify_local_command() -> None:
    assert _CONTRIBUTING.count("uv run python scripts/verify_local.py") == 1


def test_it_states_the_mutation_rule_agents_states() -> None:
    assert _MUTATION_CMD in _AGENTS
    assert _CONTRIBUTING.count(_MUTATION_CMD) == 1
    assert "any change to code lines" in _CONTRIBUTING
    assert "before you open the PR and again after each" in _CONTRIBUTING
    assert "later change to code lines" in _CONTRIBUTING
