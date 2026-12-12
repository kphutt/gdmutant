"""The README's way in for a newcomer: the stage line and the `init` link to the guide."""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_README = (_ROOT / "README.md").read_text(encoding="utf-8")
_GUIDE_ANCHOR = "docs/gdmutant-guide.md#project-config-gdmutanttoml"


def _slug(heading: str) -> str:
    # GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens.
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


def test_stage_line_with_contributing_link_sits_above_the_quickstart() -> None:
    above = _README.split("\n## Quickstart\n")[0]
    lines = [line for line in above.splitlines() if "](CONTRIBUTING.md)" in line]
    assert len(lines) == 1, "expected one line above the Quickstart that links CONTRIBUTING.md"
    assert "0.x" in lines[0]
    assert "welcome" in lines[0]


def test_init_paragraph_links_the_guides_project_config_section() -> None:
    paragraph = next(p for p in _README.split("\n\n") if p.startswith("Typing those flags"))
    assert f"]({_GUIDE_ANCHOR})" in paragraph


def test_the_guide_has_the_section_the_init_link_points_to() -> None:
    guide = (_ROOT / "docs" / "gdmutant-guide.md").read_text(encoding="utf-8")
    headings = re.findall(r"^#{1,6} (.+)$", guide, re.M)
    assert _GUIDE_ANCHOR.split("#")[1] in {_slug(h) for h in headings}
