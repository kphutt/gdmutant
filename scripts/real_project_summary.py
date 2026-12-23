"""GM-152 measurement, never merged: how far `ScriptWalk` gets, per start file, in three ways.

Usage: python scripts/real_project_summary.py PROJECT_DIR ADDON_FOLDER [ADDON_FOLDER ...]
"""

import sys
import time
from collections import Counter
from pathlib import Path

from lark import Token
from lark.exceptions import LarkError

from gdmutant.adapters.gdscript import _parse
from gdmutant.adapters.gdscript import dependencies as d
from gdmutant.cli import _project_scripts


class Walk(d.ScriptWalk):
    """`ScriptWalk` that says where it gave up, and can leave some folders unread."""

    def __init__(self, root: str, scripts: list[str], opaque: list[Path]) -> None:
        self.opaque = opaque
        self.stop: str | None = None
        super().__init__(root, scripts)

    def _edges(self, path: Path) -> set[Path]:
        if any(path.is_relative_to(folder) for folder in self.opaque):
            return set()
        try:
            return super()._edges(path)
        except d._Unresolved:
            self.stop = f"{path.relative_to(self._root).as_posix()}: {self._why(path)}"
            raise

    def _why(self, path: Path) -> str:
        if path.suffix != ".gd":
            return "not a .gd script"
        if path not in self._trees:
            return "does not parse"
        tree = self._trees[path]
        followed, paths = d._followed_loads(tree)
        found = set()
        for token in tree.scan_values(lambda value: isinstance(value, Token)):
            if "STRING" not in token.type:
                if id(token) not in followed:
                    found |= {f"name {n}" for n in set(d._NAME.findall(token)) & d._RISKY}
                continue
            try:
                text, escaped = d._unquote(token)
                if id(token) in paths:
                    if escaped or not text.endswith(".gd"):
                        found.add(f"loads {text[-40:]!r}")
                else:
                    self._string_edges(text, path.parent)
            except d._Unresolved:
                found.add(f"string {str(token)[:60]}")
        return ", ".join(sorted(found)[:6]) or "other"


def parses(path: str) -> bool:
    try:
        _parse(Path(path).read_text(encoding="utf-8", errors="replace"))
    except (OSError, LarkError):
        return False
    return True


def uid_autoloads(root: Path) -> list[Path]:
    """`_autoloads`, with each `uid://` value looked up in the project's `.gd.uid` files."""
    uids = {f.read_text(encoding="utf-8").strip(): f.with_suffix("") for f in root.rglob("*.uid")}
    text = (root / "project.godot").read_text(encoding="utf-8")
    section = text.partition("[autoload]")[2].partition("\n[")[0]
    found = []
    for line in filter(None, map(str.strip, section.splitlines())):
        value = line.partition("=")[2].strip('"*')
        if value.startswith("uid://"):
            found.append(uids[value])
        else:
            found += d._resolve(value, root, root)
    return found


def main() -> None:
    root = d._absolute(sys.argv[1])
    addons = [root / a for a in sys.argv[2:]]
    for a in addons:
        assert a.is_dir(), a
    began = time.monotonic()
    scripts = _project_scripts(str(root))
    broken = [s for s in scripts if s.endswith(".gd") and not parses(s)]
    own = [s for s in scripts if not any(d._absolute(s).is_relative_to(a) for a in addons)]
    print(
        f"## {root.name}\n\n{len(scripts)} scripts, {len(own)} outside {sys.argv[2:]}. "
        f"{len(broken)} do not parse ({time.monotonic() - began:.0f} s):\n"
    )
    for s in broken:
        print(f"- `{Path(s).relative_to(root).as_posix()}`")
    good = [s for s in scripts if s not in set(broken)]
    walks = {
        "today": Walk(str(root), scripts, []),
        "unparseable left out": Walk(str(root), good, []),
        "and addon not read": Walk(str(root), good, addons),
    }
    before = d._autoloads
    d._autoloads = uid_autoloads  # type: ignore[assignment]
    walks["and uid autoloads found"] = Walk(str(root), good, addons)
    d._autoloads = before
    names = list(walks)
    print("\n| Start file | " + " | ".join(names) + " | last column stops at |")
    print("|---|" + "---|" * (len(names) + 1))
    totals: Counter[str] = Counter()
    stops: Counter[str] = Counter()
    for start in own:
        cells = []
        for name, walk in walks.items():
            walk.stop = None
            reached = walk.reached([start])
            fell = walk._broken or walk.stop is not None
            totals[f"{name}: {'falls back' if fell else 'narrow'}"] += 1
            cells.append("all" if fell else str(len(reached)))
        rel = Path(start).relative_to(root).as_posix()
        print(f"| `{rel}` | {' | '.join(cells)} | {walks[names[-1]].stop or '-'} |")
        stops[walks[names[-1]].stop or "-"] += 1
    print()
    for key, count in sorted(totals.items()):
        print(f"- {key}: {count} of {len(own)}")
    print()
    for key, count in stops.most_common():
        print(f"- last column, {count} starts stop at {key}")


if __name__ == "__main__":
    main()
