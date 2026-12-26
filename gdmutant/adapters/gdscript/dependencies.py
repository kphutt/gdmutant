"""GDScript adapter: the scripts a script can reach, for part 4 of ADR-0027's reuse key.

The walk follows what the code could load, not what one run did load: ``preload`` and ``load``
with a literal path (``ResourceLoader.load`` too), an ``extends`` path, any name or string that
is a project ``class_name``, and every autoload in ``project.godot``. It repeats from each script
it reaches. Wherever it cannot tell from the text what gets loaded, it gives up and answers with
every project script, so a missed dependency can never keep a stale verdict. That covers a load
whose path is not one literal, a loaded or extended path that is not a ``.gd`` script, a name
that loads from a value known only at run time (`_RISKY`), and a script it cannot parse.

A string that is not a loaded or extended path can only reach a loader through a variable or a
call, and each of those falls back already, so such a string is followed only when it is a
project class name or ends in ``.gd`` (which can only add files), and falls back when it looks
like any other path. A name that is not in `_RISKY` and is not a project class cannot load
anything. `_RISKY` is the one list a missing entry would narrow, so it names every engine call
that loads a script or resource from a path or a value, or hands out an object that can.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path

from lark import Token, Tree
from lark.exceptions import LarkError

from gdmutant.adapters.gdscript import _parse

#: The calls the walk can follow, when their first argument is one string literal.
_LOADS = frozenset({"load", "preload"})

#: Names that load a script or resource from a value only known at run time, or hand out an
#: object that can. Any use of one, outside a followed ``ResourceLoader.load("...")``, falls back.
_RISKY = _LOADS | {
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
}

#: Path endings that name a scene, a resource or a script the walk cannot read.
_RESOURCES = (".tscn", ".scn", ".tres", ".res", ".gdshader", ".gdshaderinc", ".cs")

_NAME = re.compile(r"[^\W\d]\w*")

#: GDScript's one-character string escapes. Besides these only ``\uXXXX`` and ``\UXXXXXX`` are
#: read; any other escape is refused. Each of these stands for a control character, a quote or a
#: backslash, none of which a path, a scheme or a name the walk looks for can hold, so it is read
#: as a character no such text holds, rather than as itself.
_ESCAPES = frozenset({"n", "t", "r", "a", "b", "f", "v", '"', "'", "\\"})
#: An autoload's value that names a script: quoted, with ``*`` when it is enabled.
_AUTOLOAD = re.compile(r'"\*?(.*\.gd)"')
_ESCAPE = re.compile(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{6}|.)", re.DOTALL)


class _Unresolved(Exception):
    """The walk met something it cannot follow: the answer is every project script."""


class ScriptWalk:
    """The scripts reachable from a set of start files, in one project.

    `project_scripts` is every script in the project (`cli._project_scripts`): what a walk that
    gives up answers with, and where the walk looks for ``class_name`` declarations. Build one per
    run, since it parses every script once."""

    def __init__(self, project_dir: str, project_scripts: Sequence[str]) -> None:
        self._root = _absolute(project_dir)
        self._everything = tuple(project_scripts)
        self._trees: dict[Path, Tree[Token]] = {}
        self._classes: dict[str, set[Path]] = {}
        try:
            self._autoloads = _autoloads(self._root)
            for script in project_scripts:
                path = _absolute(script)
                if path.suffix == ".gd":
                    for name in _declared_classes(self._tree(path)):
                        self._classes.setdefault(name, set()).add(path)
        except _Unresolved:
            self._broken = True
        else:
            self._broken = False

    def reached(self, starts: Iterable[str]) -> list[str]:
        """Every script reachable from `starts` and the autoloads, starts included, or every
        project script when anything on the way cannot be followed."""
        if self._broken:
            return list(self._everything)
        todo = [_absolute(start) for start in starts] + self._autoloads
        seen: set[Path] = set()
        try:
            while todo:
                path = todo.pop()
                if path not in seen:
                    seen.add(path)
                    todo += self._edges(path)
        except _Unresolved:
            return list(self._everything)
        return sorted(str(path) for path in seen)

    def _tree(self, path: Path) -> Tree[Token]:
        if path not in self._trees:
            try:
                self._trees[path] = _parse(path.read_text(encoding="utf-8-sig", errors="replace"))
            except (OSError, LarkError) as error:
                raise _Unresolved from error
        return self._trees[path]

    def _edges(self, path: Path) -> set[Path]:
        """The scripts `path` names. A missing one names nothing, and its hash says it is
        missing; a file that is not GDScript cannot be read for what it names."""
        if not path.exists():
            return set()
        if path.suffix != ".gd":
            raise _Unresolved
        tree = self._tree(path)
        followed, paths = _followed_loads(tree)
        found: set[Path] = set()
        for token in tree.scan_values(lambda value: isinstance(value, Token)):
            if "STRING" in token.type:
                text, escaped = _unquote(token)
                if id(token) in paths:
                    # A path Godot loads: only an unescaped ``.gd`` path is followed.
                    if escaped or not text.endswith(".gd"):
                        raise _Unresolved
                    found |= _resolve(text, path.parent, self._root)
                    continue
                edges = self._string_edges(text, path.parent)
                if escaped and edges:  # spelled with escapes: not trusted to be read right
                    raise _Unresolved
                found |= edges
            else:
                names = set(_NAME.findall(token))
                if id(token) not in followed and names & _RISKY:
                    raise _Unresolved
                for name in names & self._classes.keys():
                    found |= self._classes[name]
        return found

    def _string_edges(self, text: str, folder: Path) -> set[Path]:
        if text in _RISKY:  # a method called by name, such as ``call("load", path)``
            raise _Unresolved
        if text in self._classes:
            return self._classes[text]
        if text.endswith(".gd"):
            return _resolve(text, folder, self._root)
        if text.startswith(("res://", "uid://", "user://")) or text.endswith(_RESOURCES):
            raise _Unresolved
        return set()


def _followed_loads(tree: Tree[Token]) -> tuple[set[int], set[int]]:
    """The ids of the name tokens of each ``load("...")``, ``preload("...")`` and
    ``ResourceLoader.load("...")`` call whose first argument is one literal, and the ids of the
    string tokens Godot reads as a path: those literals and each ``extends`` string. Every other
    use of those names falls back."""
    followed: set[int] = set()
    paths = {
        id(child.children[0])
        for statement in tree.find_pred(
            lambda node: node.data in ("extends_stmt", "classname_extends_stmt")
        )
        for child in statement.children
        if isinstance(child, Tree) and child.data == "string"  # the grammar has no raw extends
    }
    for call in tree.find_pred(lambda node: node.data in ("standalone_call", "getattr_call")):
        callee, *arguments = call.children
        names = callee.children if isinstance(callee, Tree) else [callee]
        if (
            [str(name) for name in names]
            in (["load"], ["preload"], ["ResourceLoader", ".", "load"])
            and arguments
            and isinstance(arguments[0], Tree)
            and arguments[0].data in ("string", "rstring")
        ):
            followed |= {id(name) for name in names}
            paths.add(id(arguments[0].children[0]))
    return followed, paths


def _declared_classes(tree: Tree[Token]) -> list[str]:
    return [
        str(next(c for c in statement.children if isinstance(c, Token) and c.type == "NAME"))
        for statement in tree.find_pred(
            lambda node: node.data in ("classname_stmt", "classname_extends_stmt")
        )
    ]


def _unquote(token: Token) -> tuple[str, bool]:
    """A string literal's text, without its ``r`` prefix and its quotes, with its escapes read,
    and whether it had a backslash."""
    literal = str(token)
    text = literal.lstrip("rR")
    quotes = 3 if text[:3] in ('"""', "'''") else 1
    text = text[quotes:-quotes]
    if "\\" not in text:
        return text, False
    return (text if literal[0] in "rR" else _ESCAPE.sub(_unescape, text)), True


def _unescape(match: re.Match[str]) -> str:
    code = match[1]
    if len(code) > 1:
        return chr(int(code[1:], 16))
    if code not in _ESCAPES:
        raise _Unresolved
    return "\0"


def _absolute(path: str | Path) -> Path:
    """`path` made absolute without following links, so a link is kept as its own file."""
    return Path(os.path.abspath(path))


def _resolve(path: str, folder: Path, root: Path) -> set[Path]:
    """The files `path` can name: ``res://`` from the project root, and a relative path both
    from `folder` and from the root (``preload`` reads it from the script's folder, ``load`` from
    the root). Any other scheme, a path Godot reads as absolute, and a path outside the project
    cannot be followed. The parts are joined as text, so an absolute `path` is refused here and
    never joined into a different file."""
    if path.startswith("res://"):
        found = {_absolute(f"{root}/{path.removeprefix('res://')}")}
    elif path.startswith("/") or ":/" in path:
        raise _Unresolved
    else:
        found = {_absolute(f"{folder}/{path}"), _absolute(f"{root}/{path}")}
    found = {file for file in found if file.is_relative_to(root)}
    if not found:
        raise _Unresolved
    return found


def _autoloads(root: Path) -> list[Path]:
    """Every autoload script ``project.godot`` registers, enabled or not."""
    try:
        text = (root / "project.godot").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    except OSError as error:
        raise _Unresolved from error
    in_autoload = False
    found: list[Path] = []
    for line in map(str.strip, text.splitlines()):
        if line.startswith("["):
            in_autoload = line == "[autoload]"
        elif in_autoload and line and not line.startswith(";"):
            script = _AUTOLOAD.fullmatch(line.partition("=")[2].strip())
            if script is None:
                raise _Unresolved
            found += _resolve(script[1], root, root)
    return found
