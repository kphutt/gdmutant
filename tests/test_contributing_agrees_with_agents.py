"""CONTRIBUTING.md links AGENTS.md for what it used to copy and states the same mutation rule."""

import importlib.util
from pathlib import Path

import markdown_headings
import pytest
from markdown_headings import heading_slugs as _heading_slugs

_ROOT = Path(__file__).resolve().parents[1]
_CONTRIBUTING = (_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
_AGENTS = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
_README = (_ROOT / "README.md").read_text(encoding="utf-8")
_MUTATION_CMD = "uv run python scripts/check_mutation_baseline.py"
_SCRIPT = _ROOT / "scripts" / "check_mutation_baseline.py"
_spec = importlib.util.spec_from_file_location("check_mutation_baseline_docs", _SCRIPT)
assert _spec and _spec.loader
baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(baseline)


def _fenced_slugs(text: str) -> set[str]:
    # Through `headings`, which skips where there is no fence reader: these tests are about fences.
    return {markdown_headings.slug(title) for _, title in markdown_headings.headings(text)}


def test_a_hash_comment_in_a_code_block_is_not_read_as_a_heading() -> None:
    text = (
        "## Real one\n\n```sh\n# Build · test\n```\n\n~~~\n# Other\n~~~\n\n### After the blocks\n"
    )
    assert _fenced_slugs(text) == {"real-one", "after-the-blocks"}


def test_a_heading_indented_up_to_three_spaces_is_read_and_four_is_not() -> None:
    assert _heading_slugs("   ### Three\n    ### Four\n") == {"three"}


def test_headings_from_level_one_to_six_are_read_and_seven_hashes_are_not() -> None:
    assert _heading_slugs("# One\n###### Six\n####### Seven\n") == {"one", "six"}


def test_a_shorter_or_different_fence_line_does_not_close_a_code_block() -> None:
    longer = "## Real\n\n````md\n```\n# Inside\n````\n\n## After\n"
    assert _fenced_slugs(longer) == {"real", "after"}
    other_character = "## Real\n\n```md\n~~~\n# Inside\n```\n\n## After\n"
    assert _fenced_slugs(other_character) == {"real", "after"}
    longer_close = "## Real\n\n```\n# Inside\n`````\n\n## After\n"
    assert _fenced_slugs(longer_close) == {"real", "after"}
    indented = "## Real\n\n```\n    ```\n# Inside\n```\n\n## After\n"
    assert _fenced_slugs(indented) == {"real", "after"}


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


def test_without_the_fence_reader_anchors_are_still_read_and_the_exact_list_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # An unpacked sdist has no `scripts/`. A link check must still run there, so the anchors are
    # read without fence handling; a test that needs the exact heading list skips instead.
    monkeypatch.setattr(markdown_headings, "_SCRIPT", tmp_path / "absent.py")
    assert _heading_slugs("## Real\n\n```\n# Inside\n```\n") == {"real", "inside"}
    with pytest.raises(pytest.skip.Exception, match="no fence reader"):
        markdown_headings.headings("## Real\n")


def test_both_name_the_folders_the_mutation_check_covers() -> None:
    # The folders come from the script itself, so the docs cannot drift from what it mutates.
    names = " and ".join(f"`{folder}/`" for folder in baseline.MUTATED_FOLDERS)
    for text in (_AGENTS, _CONTRIBUTING):
        flat = " ".join(text.split())
        assert f"covers the `.py` files under {names}" in flat
        assert "Check changes under `tests/` and the workflows by hand" in flat
