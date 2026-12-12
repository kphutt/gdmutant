"""CONTRIBUTING.md links AGENTS.md for what it used to copy and states the same mutation rule."""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_CONTRIBUTING = (_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
_AGENTS = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
_MUTATION_CMD = "uv run python scripts/check_mutation_baseline.py"


def _slug(heading: str) -> str:
    # GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens.
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


def test_it_links_the_non_goals_and_the_heading_exists() -> None:
    assert "](AGENTS.md#non-goals-v01)" in _CONTRIBUTING
    headings = re.findall(r"^#{1,6} (.+)$", _AGENTS, re.M)
    assert "non-goals-v01" in {_slug(h) for h in headings}


def test_it_links_build_test_and_the_heading_exists() -> None:
    assert "](AGENTS.md#build--test)" in _CONTRIBUTING
    headings = re.findall(r"^#{1,6} (.+)$", _AGENTS, re.M)
    assert "build--test" in {_slug(h) for h in headings}


def test_it_keeps_no_copy_of_the_non_goals_or_the_dev_loop() -> None:
    lowered = _CONTRIBUTING.lower()
    assert "coverage-gated" not in lowered
    assert "advisory" not in lowered
    assert "dev.py lint" not in lowered
    assert "verify_local.py --" not in lowered
    assert "GDMUTANT_GODOT" not in _CONTRIBUTING


def test_it_keeps_exactly_one_verify_local_command() -> None:
    assert _CONTRIBUTING.count("uv run python scripts/verify_local.py") == 1


def test_it_states_the_mutation_rule_agents_states() -> None:
    assert _MUTATION_CMD in _AGENTS
    assert _CONTRIBUTING.count(_MUTATION_CMD) == 1
    assert "any change to code lines" in _CONTRIBUTING
    assert "before you open the PR and again after each" in _CONTRIBUTING
    assert "later change to code lines" in _CONTRIBUTING
