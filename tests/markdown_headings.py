"""Read the headings of a Markdown file the way GitHub does, for the tests that check a doc's links.

A `#` line inside a fenced code block is a comment, not a heading, so the headings are read from
`scripts/check_backlog.py`'s `outside_fences`, the repo's one fence reader. Two things it does not
handle: a `#` line inside YAML frontmatter or inside an HTML comment still reads as a heading. The
docs these tests read have neither, and a doc that gains one needs this reader taught about it.
"""

import importlib.util
import re
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_backlog.py"


def _outside_fences(text: str) -> str:
    # `scripts/` is not in the sdist, so a test run from an unpacked one cannot read headings.
    if not _SCRIPT.is_file():
        pytest.skip("scripts/ is not in the sdist, so there is no fence reader to load")
    spec = importlib.util.spec_from_file_location("check_backlog", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.outside_fences(text)


def slug(heading: str) -> str:
    # GitHub's anchor for a heading (ASCII only): lower case, punctuation dropped, spaces to
    # hyphens.
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


def headings(text: str) -> list[tuple[int, str]]:
    """Each heading of `text` in order, as (level, text), skipping fenced code blocks."""
    found = re.findall(r"^ {0,3}(#{1,6}) (.+)$", _outside_fences(text), re.M)
    return [(len(hashes), title) for hashes, title in found]


def heading_slugs(text: str) -> set[str]:
    """The anchors of the headings in `text`."""
    return {slug(title) for _, title in headings(text)}
